"""Create whatsapp template."""

# Copyright (c) 2022, Shridhar Patil and contributors
# For license information, please see license.txt
import json
import re
import frappe
import magic
import pytz
import requests
from frappe import _
from frappe.model.document import Document
from frappe.integrations.utils import make_post_request, make_request
from frappe.utils import (
    add_days,
    add_to_date,
    cstr,
    format_datetime,
    get_datetime,
    get_system_timezone,
    now_datetime,
)
from requests.exceptions import HTTPError, RequestException

from frappe_whatsapp.utils import get_whatsapp_account


META_STORED_FIELDS = (
    "template",
    "sample_values",
    "header_type",
    "header",
    "sample",
    "footer",
    "buttons",
)

# Meta's limit for approved templates: 1 edit per 24 hours, 10 per 30 days.
META_EDITS_PER_30_DAYS = 10

class WhatsAppTemplates(Document): 
    """Create whatsapp template."""

    def before_insert(self):
        # language_code is part of the name ({template_name}-{language_code}) and
        # Frappe sets the name before validate(), so it must be filled here.
        self.set_language_code()

    def validate(self):
        self.set_whatsapp_account()
        self.validate_sample_values()
        self.validate_media_header()
        self.validate_header()
        self.validate_template_name()
        self.validate_buttons()

        if not self.language_code or self.has_value_changed("language"):
            lang_code = frappe.db.get_value("Language", self.language) or "en"
            self.language_code = lang_code.replace("-", "_")
        self.set_language_code()

        meta_changed = not self.is_new() and self._meta_fields_changed()

        # Upload the header sample to Meta only when it is actually needed
        if self.header_type in ["IMAGE", "DOCUMENT"] and self.sample:
            if self.is_new() or self.has_value_changed("sample") or (meta_changed and not self.header_media_handle):
                self.get_session_id(self.sample)
                self.get_media_id(self.sample)
                self.header_media_handle = self._media_id
            elif self.header_media_handle:
                self._media_id = self.header_media_handle

        # On update, call Meta only when a Meta-stored field changed.
        if meta_changed:
            self.update_template()

    def validate_sample_values(self):
        """Block malformed BODY sample values before they reach Meta.

        Meta builds the BODY example from a comma-separated ``sample_values`` list
        that must match the ``{{n}}`` placeholders in the body. Values on separate
        lines, a comma inside a value, or a count mismatch were previously sent as-is
        and rejected by Meta with an opaque error 
        """
        body = self.template or ""
        distinct = sorted({int(x) for x in re.findall(r"\{\{\s*(\d+)\s*\}\}", body)})
        n = len(distinct)
        example = "Ravi,10 AM,04 Oct 2026 07:24 PM"

        # Placeholders must be numbered 1..n with no gaps.
        if distinct and distinct != list(range(1, n + 1)):
            found = ", ".join("{{" + str(d) + "}}" for d in distinct)
            frappe.throw(
                _("Template variables must be numbered sequentially starting at {{1}} with no gaps.")
                + " " + _("Found: {0}").format(found)
            )

        raw = self.sample_values or ""

        # No variables -> Sample Values must be empty. Normalise whitespace-only
        # input to "" so after_insert/update_template don't treat it as truthy
        # and send an invalid BODY example.
        if n == 0:
            if raw.strip():
                frappe.throw(_("The template body has no variables, so Sample Values must be empty."))
            self.sample_values = ""
            return

        # Sample Values must be a single comma-separated line.
        if "\n" in raw or "\r" in raw:
            frappe.throw(
                _("Sample Values must be on a single line.")
                + " " + _("Write one value per variable, separated by commas. Example: {0}").format(example)
            )

        values = [v.strip() for v in raw.split(",")]

        # Count must match the number of variables, with no empty values.
        if not raw.strip() or len(values) != n or any(v == "" for v in values):
            got = len(values) if raw.strip() else 0
            frappe.throw(
                _("The template has {0} variable(s) but Sample Values has {1}.").format(n, got)
                + " " + _(
                    "Write one value per variable on one line, separated by commas "
                    "(no comma inside a value). Example: {0}"
                ).format(example)
            )

        # Trim and canonicalise so the stored value matches what is sent to Meta.
        self.sample_values = ",".join(values)

    def validate_media_header(self):
        """A DOCUMENT/IMAGE header needs a sample file.

        Meta reviews that sample and it yields the media handle used to build the
        header component. Without it ``get_header()`` raised
        ``AttributeError: ... '_media_id'``; show a clear,
        fixable message instead.
        """
        if self.header_type in ["IMAGE", "DOCUMENT"] and not self.sample:
            frappe.throw(
                _("Header Type {0} needs a sample file for Meta review. Attach one in Sample.").format(
                    self.header_type
                )
            )

    def validate_header(self):
        """A TEXT header containing a variable needs a Sample value for Meta.

        Only enforce on create or when the header actually changes. An older
        template imported before fetch() persisted the header example may have a
        {{n}} header with no sample; we must not block an unrelated edit (e.g.
        footer-only) to it. A new/changed header still requires the sample.
        """
        if not (
            self.is_new()
            or self.has_value_changed("header")
            or self.has_value_changed("header_type")
            # sample is a Meta-stored field: clearing it still triggers
            # update_template(), which would send the header without its required
            # example, so reject its removal here too (legacy unchanged headers pass).
            or self.has_value_changed("sample")
        ):
            return
        if (
            self.header_type == "TEXT"
            and self.header
            and re.search(r"\{\{\s*\d+\s*\}\}", self.header)
            and not self.sample
        ):
            frappe.throw(
                _("The Header text contains a variable, so a Sample value is required for Meta review.")
            )

    def validate_template_name(self):
        """Compute + validate the Meta template name (new docs only).

        Meta names are immutable after create and allow only lowercase letters,
        digits and underscore. Derive ``actual_name`` once, here, from the label
        so a value with spaces/caps/hyphens/trailing-space can't silently produce
        a broken name like ``order_ready_-_alert`` or ``testing_``
        """
        if not self.is_new():
            return
        actual = (self.template_name or "").strip().lower().replace(" ", "_")
        if not actual or not re.fullmatch(r"[a-z0-9_]+", actual):
            frappe.throw(
                _(
                    "Template Label can use only letters, numbers and spaces so the Meta name is "
                    "valid. Remove any other characters (e.g. hyphens or punctuation). Got: {0}"
                ).format(self.template_name or "")
            )
        self.actual_name = actual

    def validate_buttons(self):
        """Validate each button before it reaches Meta 

        Catches the Call Phone / Visit Website / Dynamic URL gaps, requires a
        created Flow for a Flow button, and enforces Meta's special-button rules
        (at most one Flow/MPM/Catalog, and Flow cannot coexist with Catalog).
        """
        specials = []
        for i, btn in enumerate(self.buttons or [], 1):
            bt = btn.button_type
            if bt == "Call Phone" and not btn.phone_number:
                frappe.throw(_("Button {0} (Call Phone): Phone Number is required.").format(i))
            elif bt == "Visit Website":
                if not btn.website_url:
                    frappe.throw(_("Button {0} (Visit Website): Website URL is required.").format(i))
                if btn.url_type == "Dynamic":
                    if not re.search(r"\{\{\s*\d+\s*\}\}", btn.website_url or ""):
                        frappe.throw(
                            _("Button {0} (Visit Website, Dynamic): the URL must contain a numbered variable placeholder.").format(i)
                        )
                    if not btn.example_url:
                        frappe.throw(
                            _("Button {0} (Visit Website, Dynamic): an Example URL is required.").format(i)
                        )
            elif bt == "Flow":
                if not btn.flow:
                    frappe.throw(_("Button {0} (Flow): select a WhatsApp Flow.").format(i))
                else:
                    flow = frappe.db.get_value(
                        "WhatsApp Flow", btn.flow, ["flow_id", "status"], as_dict=True
                    )
                    # create_on_whatsapp() assigns flow_id before publication and
                    # deprecated Flows keep theirs, so a non-empty id is not enough:
                    # Meta only attaches a *Published* Flow to a template button.
                    if not flow or not flow.flow_id:
                        frappe.throw(
                            _("Button {0} (Flow): the selected Flow has not been created on Meta yet (no flow id).").format(i)
                        )
                    if flow.status != "Published":
                        frappe.throw(
                            _("Button {0} (Flow): select a published WhatsApp Flow (current status: {1}).").format(
                                i, flow.status or _("Draft")
                            )
                        )
                specials.append("Flow")
            elif bt == "Multi-Product Message":
                specials.append("MPM")
                # Structural checks only — retailer IDs are free-form merchant SKUs and the
                # token lacks catalog_management, so Meta validates real existence at send (#131009).
                parts = (btn.product_ids or "").split(",")
                ids = [p.strip() for p in parts if p.strip()]
                if not ids:
                    frappe.throw(_("Button {0} (Multi-Product Message): add at least one Product ID "
                                   "(comma-separated retailer IDs from Commerce Manager).").format(i))
                if any(not p.strip() for p in parts):
                    frappe.throw(_("Button {0} (Multi-Product Message): remove the blank Product ID "
                                   "(no empty entries or trailing commas).").format(i))
                if len(ids) > 30:
                    frappe.throw(_("Button {0} (Multi-Product Message): up to 30 Product IDs are "
                                   "allowed (got {1}).").format(i, len(ids)))
                if not btn.thumbnail_product_retailer_id:
                    frappe.throw(_("Button {0} (Multi-Product Message): Thumbnail Product Retailer ID "
                                   "is required.").format(i))
                if btn.thumbnail_product_retailer_id.strip() not in ids:
                    frappe.throw(_("Button {0} (Multi-Product Message): the Thumbnail Product Retailer "
                                   "ID must be one of the Product IDs.").format(i))
                if btn.mpm_header and len(btn.mpm_header.strip()) > 24:
                    frappe.throw(_("Button {0} (Multi-Product Message): Product List Heading must be "
                                   "24 characters or fewer.").format(i))
            elif bt == "Catalog":
                specials.append("Catalog")
                if not btn.thumbnail_product_retailer_id:
                    frappe.throw(_("Button {0} (Catalog): Thumbnail Product Retailer ID is required.").format(i))

        for kind in ("Flow", "MPM", "Catalog"):
            if specials.count(kind) > 1:
                frappe.throw(_("A template can have only one {0} button.").format(kind))
        if "Flow" in specials and "Catalog" in specials:
            frappe.throw(_("A template cannot have both a Flow and a Catalog button."))

    def _build_buttons_component(self):
        """Build the Meta BUTTONS component (shared by create + update).

        Verified against live Meta pulls: URL / PHONE_NUMBER / QUICK_REPLY / MPM /
        CATALOG carry just type (+ text/url/phone), while FLOW carries
        ``flow_id`` + ``flow_action`` + ``navigate_screen``.
        """
        buttons = []
        for btn in self.buttons:
            b = {"type": btn.button_type, "text": btn.button_label}
            if btn.button_type == "Visit Website":
                b["type"] = "URL"
                b["url"] = btn.website_url
                if btn.url_type == "Dynamic" and btn.example_url:
                    b["example"] = btn.example_url.split(",")
            elif btn.button_type == "Call Phone":
                b["type"] = "PHONE_NUMBER"
                b["phone_number"] = btn.phone_number
            elif btn.button_type == "Quick Reply":
                b["type"] = "QUICK_REPLY"
            elif btn.button_type == "Multi-Product Message":
                b["type"] = "MPM"
            elif btn.button_type == "Catalog":
                b["type"] = "CATALOG"
            elif btn.button_type == "Flow":
                flow = frappe.get_doc("WhatsApp Flow", btn.flow)
                b["type"] = "FLOW"
                b["flow_id"] = flow.flow_id
                b["flow_action"] = btn.flow_action or "navigate"
                # Meta only permits navigate_screen with the navigate action; for
                # data_exchange it must be omitted or the create/update is rejected.
                if b["flow_action"] == "navigate":
                    screen = btn.navigate_screen or (flow.screens[0].screen_id if flow.screens else None)
                    if screen:
                        b["navigate_screen"] = screen
            buttons.append(b)
        return {"type": "BUTTONS", "buttons": buttons}

    @staticmethod
    def _button_signature(buttons):
        """Return the Meta-relevant values of each button, order-sensitive.

        ``has_value_changed`` cannot be used on the ``buttons`` child table: it
        compares freshly-loaded child Document instances by identity (no value
        ``__eq__``), so it reports a change on every save. Compare these values
        instead.
        """
        return [
            (
                b.button_type,
                b.button_label,
                b.url_type,
                b.website_url,
                b.example_url,
                b.phone_number,
                b.get("flow"),
                b.get("flow_action"),
                b.get("navigate_screen"),
            )
            for b in (buttons or [])
        ]

    def _meta_fields_changed(self):
        """True if any field Meta stores changed vs the last saved version.

        Scalar fields use ``has_value_changed``; the ``buttons`` child table is
        compared by value so a no-op or internal-only save of a template that has
        buttons does not trigger a needless Meta edit + re-review
        """
        if any(self.has_value_changed(f) for f in META_STORED_FIELDS if f != "buttons"):
            return True
        before = self.get_doc_before_save()
        before_buttons = before.buttons if before else []
        return self._button_signature(self.buttons) != self._button_signature(before_buttons)

    def _raise_meta_error(self, exc):
        """Surface Meta's real error on both create and edit; never hide it.

        A 4xx/5xx leaves the response on ``frappe.flags.integration_request`` (so we
        can read Meta's ``error_user_*``); a connection/timeout raises before the
        flag is set, so report that as an unreachable-Meta message rather than
        crashing with ``'NoneType' object has no attribute 'json'``
        """
        if isinstance(exc, HTTPError) and frappe.flags.integration_request is not None:
            try:
                res = (frappe.flags.integration_request.json() or {}).get("error", {})
            except Exception:
                res = {}
            if res:
                frappe.throw(
                    msg=res.get("error_user_msg") or res.get("message") or str(exc),
                    title=res.get("error_user_title") or _("WhatsApp Error"),
                )
        if isinstance(exc, RequestException):
            frappe.throw(_("Could not reach Meta: {0}. Nothing was saved.").format(str(exc)))
        raise exc

    def sync_meta_last_updated(self):
        """Refresh Meta's last update time before sending an edit."""
        try:
            self.get_settings()
            response = make_request(
                "GET",
                f"{self._url}/{self._version}/{self.id}",
                headers=self._headers,
                params={"fields": "last_updated_time"},
            )
        except Exception:
            # A failed read must not stop the edit itself.
            return
        if response and response.get("last_updated_time"):
            self.meta_last_updated_on = _meta_time_to_system(response["last_updated_time"])

    @frappe.whitelist()
    def get_meta_edit_warning(self):
        """Read Meta's last update time and return a warning if this save may hit Meta's edit limit."""
        self.load_doc_before_save()
        if self._meta_fields_changed():
            self.sync_meta_last_updated()
            status = self.get_meta_edit_status()
            if not status.can_edit:
                return status.message

    def onload(self):
        self.set_onload("meta_edit_status", self.get_meta_edit_status())

    def get_meta_edit_status(self):
        """Return Meta's edit-limit state for this template as a form note."""
        status = cstr(self.status).upper()
        if status in ("REJECTED", "PAUSED"):
            return frappe._dict(color="blue", can_edit=True, message=frappe._("This template can be edited any number of times."))
        if status != "APPROVED":
            return frappe._dict(
                color="orange",
                message=frappe._("Meta is reviewing this template. It cannot be edited until the review is finished."),
            )

        now = now_datetime()
        edits = sorted(
            get_datetime(e.edited_on)
            for e in self.meta_edits
            if cstr(e.status).upper() == "APPROVED" and get_datetime(e.edited_on) > add_days(now, -30)
        )
        # Meta's time also covers edits made before tracking started or in WhatsApp Manager.
        meta_time = [get_datetime(self.meta_last_updated_on)] if self.meta_last_updated_on else []
        last_edit = max(edits + meta_time, default=None)

        if len(edits) >= META_EDITS_PER_30_DAYS:
            next_allowed = max(add_days(edits[-META_EDITS_PER_30_DAYS], 30), add_to_date(last_edit, hours=24))
            message = frappe._("{0} of {0} edits used in the last 30 days. Next edit allowed after {1}.").format(
                META_EDITS_PER_30_DAYS, _user_time(next_allowed)
            )
            return frappe._dict(color="red", message=message, next_allowed=next_allowed)

        if last_edit and last_edit > add_to_date(now, hours=-24):
            next_allowed = add_to_date(last_edit, hours=24)
            message = frappe._("This template was edited at Meta on {0}. Next edit allowed after {1}.").format(
                _user_time(last_edit), _user_time(next_allowed)
            )
            return frappe._dict(color="orange", message=message, next_allowed=next_allowed)

        message = frappe._("Meta allows editing an approved template once in 24 hours and 10 times in 30 days.")
        # Edits before tracking started are unknown, so the count is shown only once history exists.
        if self.meta_edits:
            message += " " + frappe._("Edits used in the last 30 days: {0} of {1}.").format(len(edits), META_EDITS_PER_30_DAYS)
        return frappe._dict(color="blue", can_edit=True, message=message)

    def set_whatsapp_account(self):
        """Set whatsapp account to default if missing"""
        if not self.whatsapp_account:
            default_whatsapp_account = get_whatsapp_account()
            if not default_whatsapp_account:
                frappe.throw(frappe._("Please set a default outgoing WhatsApp Account or Select available WhatsApp Account"))
            else:
                self.whatsapp_account = default_whatsapp_account.name

    def set_language_code(self):
        """Set language_code (Meta's format, e.g. en_US) from the selected Language."""
        if not self.language_code or self.has_value_changed("language"):
            lang_code = frappe.db.get_value("Language", self.language) or "en"
            self.language_code = lang_code.replace("-", "_")

    def get_session_id(self, file):
        """Upload media."""
        self.get_settings()

        # Check if it's a remote file, load data accordingly
        if file.startswith(('http://', 'https://')):
            remote_file_data = self._prepare_remote_file(file)
            file_type = remote_file_data['file_type']
            file_length = remote_file_data['file_size']
        else:
            file_content = self._read_local_file(file)
            mime = magic.Magic(mime=True)
            file_type = mime.from_buffer(file_content)
            file_length = len(file_content)

        payload = {
            'file_length': file_length,
            'file_type': file_type,
            'messaging_product': 'whatsapp'
        }

        response = make_post_request(
            f"{self._url}/{self._version}/{self._app_id}/uploads",
            headers=self._headers,
            data=json.loads(json.dumps(payload))
        )
        self._session_id = response['id']

    def _prepare_remote_file(self, file_url):
        """Download and return remote file content from URL."""
        try:
            response = requests.get(file_url, timeout=30)
            response.raise_for_status()
            
            file_content = response.content
            file_size = len(file_content)
            
            # Get MIME type from Content-Type header or detect from content
            content_type = response.headers.get('Content-Type', '').split(';')[0].strip()
            if content_type:
                file_type = content_type
            else:
                # Fallback to magic detection from content
                mime = magic.Magic(mime=True)
                file_type = mime.from_buffer(file_content)
            
            return {
                'file_content': file_content,
                'file_size': file_size,
                'file_type': file_type
            }
        except Exception as e:
            frappe.throw(f"Failed to download file from URL: {str(e)}")

    def get_media_id(self, file):
        self.get_settings()

        headers = {
                "authorization": f"OAuth {self._token}"
            }
        
        # Check if it's a remote file, load data accordingly
        if file.startswith(('http://', 'https://')):
            remote_file_data = self._prepare_remote_file(file)
            file_content = remote_file_data['file_content']
        else:
            file_content = self._read_local_file(file)

        payload = file_content
        response = make_post_request(
            f"{self._url}/{self._version}/{self._session_id}",
            headers=headers,
            data=payload
        )

        self._media_id = response['h']

    def _read_local_file(self, file_url):
        # Routed through File so path resolution stays inside Frappe's
        # vetted file handling — never feed a raw URL to open().
        return frappe.get_doc("File", {"file_url": file_url}).get_content()


    def after_insert(self):  
        if not self.actual_name and self.template_name:
            self.actual_name = self.template_name.strip().lower().replace(" ", "_")  # nosemgrep: frappe-modifying-but-not-committing

        self.get_settings()
        data = {
            "name": self.actual_name,
            "language": self.language_code,
            "category": self.category,
            "components": [],
        }

        body = {
            "type": "BODY",
            "text": self.template,
        }
        if self.sample_values:
            body.update({"example": {"body_text": [self.sample_values.split(",")]}})

        data["components"].append(body)
        if self.header_type:
            data["components"].append(self.get_header())

        # add footer
        if self.footer:
            data["components"].append({"type": "FOOTER", "text": self.footer})

        # add buttons
        if self.buttons:
            data["components"].append(self._build_buttons_component())

        try:
            response = make_post_request(
                f"{self._url}/{self._version}/{self._business_id}/message_templates",
                headers=self._headers,
                data=json.dumps(data),
            )
            self.id = response["id"]  # nosemgrep: frappe-modifying-but-not-committing
            self.status = response["status"]  # nosemgrep: frappe-modifying-but-not-committing
            self.db_update()
        except Exception as e:
            self._raise_meta_error(e)

    def update_template(self):
        """Update template to meta."""
        self.get_settings()
        data = {"components": []}

        body = {
            "type": "BODY",
            "text": self.template,
        }
        if self.sample_values:
            body.update({"example": {"body_text": [self.sample_values.split(",")]}})
        data["components"].append(body)
        if self.header_type:
            data["components"].append(self.get_header())
        if self.footer:
            data["components"].append({"type": "FOOTER", "text": self.footer})
        if self.buttons:
            data["components"].append(self._build_buttons_component())

        try:
            # post template to meta for update
            make_post_request(
                f"{self._url}/{self._version}/{self.id}",
                headers=self._headers,
                data=json.dumps(data),
            )
            self.append("meta_edits", {"edited_on": now_datetime(), "status": self.status})
        except Exception as e:
            self._raise_meta_error(e)

    def get_settings(self):
        """Get whatsapp settings."""
        # Underscore-prefixed attributes below are in-memory scratch for the
        # outbound HTTP call — they are not DocType fields and must not be
        # persisted. Semgrep's static check can't tell the difference.
        settings = frappe.get_doc("WhatsApp Account", self.whatsapp_account)
        self._token = settings.get_password("token")  # nosemgrep: frappe-modifying-but-not-committing-other-method
        self._url = settings.url  # nosemgrep: frappe-modifying-but-not-committing-other-method
        self._version = settings.version  # nosemgrep: frappe-modifying-but-not-committing-other-method
        self._business_id = settings.business_id  # nosemgrep: frappe-modifying-but-not-committing-other-method
        self._app_id = settings.app_id  # nosemgrep: frappe-modifying-but-not-committing-other-method

        self._headers = {  # nosemgrep: frappe-modifying-but-not-committing-other-method
            "authorization": f"Bearer {self._token}",
            "content-type": "application/json",
        }

    def on_trash(self):
        """Block delete if any Bulk WhatsApp Message or WhatsApp Notification is still using this template."""
        bulk = frappe.get_all(
            "Bulk WhatsApp Message",
            filters={"template": self.name},
            fields=["name", "status", "recipient_count"],
        )
        blocking = []
        for b in bulk:
            if b.status != "Completed":
                blocking.append(b.name)
                continue
            dispatched = frappe.db.count("WhatsApp Message", {"bulk_message_reference": b.name})
            if dispatched < (b.recipient_count or 0):
                blocking.append(b.name)
        if blocking:
            frappe.throw(
                _(
                    "Cannot delete: {0} Bulk WhatsApp Message campaign(s) still use this "
                    "template: {1}. Complete or delete them first."
                ).format(len(blocking), ", ".join(blocking))
            )
        notifs = frappe.get_all(
            "WhatsApp Notification", filters={"template": self.name}, pluck="name"
        )
        for n in notifs:
            # Clearing template (reqd=1) requires set_value to bypass validation.
            frappe.db.set_value("WhatsApp Notification", n, {"disabled": 1, "template": ""})
        if notifs:
            self.flags.delete_notices = [
                _(
                    "Disabled {0} WhatsApp Notification(s) that used this template: {1}. "
                    "Pick a new template for them."
                ).format(len(notifs), ", ".join(notifs))
            ]

    def _flush_delete_notices(self, extra=None):
        """Emit one combined popup for everything the delete did (notifications
        unlinked + Meta status), instead of several back-to-back alerts."""
        notices = list(self.flags.get("delete_notices") or [])
        if extra:
            notices.append(extra)
        if notices:
            frappe.msgprint("<br><br>".join(notices), alert=True)

    def after_delete(self):
        if not self.actual_name or not self.id:
            self._flush_delete_notices(
                _("Template {0} had no Meta name/id; removed in Frappe only.").format(self.name)
            )
            return

        self.get_settings()
        url = (
            f"{self._url}/{self._version}/{self._business_id}"
            f"/message_templates?name={self.actual_name}&hsm_id={self.id}"
        )
        try:
            make_request("DELETE", url, headers=self._headers)
        except Exception as exc:
            req = frappe.flags.integration_request
            err = {}
            if isinstance(exc, HTTPError) and req is not None:
                try:
                    err = (req.json() or {}).get("error", {})
                except Exception:
                    err = {}
            if err.get("error_user_title") == "Message Template Not Found":
                self._flush_delete_notices(
                    _("Template was already removed on Meta; deleted in Frappe.")
                )
                return
            self._raise_meta_error(exc)
        else:
            self._flush_delete_notices()

    def get_header(self):
        """Get header format."""
        header = {"type": "header", "format": self.header_type}
        if self.header_type == "TEXT":
            header["text"] = self.header
            if self.sample:
                samples = self.sample.split(", ")
                header.update({"example": {"header_text": samples}})
        else:
            media_handle = getattr(self, "_media_id", None) or self.header_media_handle
            header.update({"example": {"header_handle": [media_handle]}})

        return header

def _user_time(value):
    """Format a system-time datetime in the user's time zone."""
    system_tz = get_system_timezone()
    user_tz = frappe.db.get_value("User", frappe.session.user, "time_zone") or system_tz
    value = pytz.timezone(system_tz).localize(get_datetime(value)).astimezone(pytz.timezone(user_tz))
    return format_datetime(value.replace(tzinfo=None), "d MMM yyyy, h:mm a")

def _meta_time_to_system(value):
    """Convert Meta's UTC timestamp to a system-time datetime."""
    if not value:
        return None
    return get_datetime(value).astimezone(pytz.timezone(get_system_timezone())).replace(tzinfo=None)

@frappe.whitelist()
def fetch():
    """Fetch templates from meta."""
    """Later improve this code to pass a whatsapp account remove the js funcation so that it is called from whatsapp account doctype """
    whatsapp_accounts = frappe.get_all('WhatsApp Account', filters={'status': 'Active'}, fields=['name', 'token', 'url', 'version', 'business_id'])

    for account in whatsapp_accounts:
        # get credentials
        token = frappe.get_doc("WhatsApp Account", account.name).get_password("token")
        url = account.url
        version = account.version
        business_id = account.business_id

        headers = {"authorization": f"Bearer {token}", "content-type": "application/json"}

        try:
            for template in get_templates_from_meta(
                f"{url}/{version}/{business_id}/message_templates", headers
            ):
                # set flag to insert or update
                flags = 1
                # Meta keeps each language of a template separately, so match on both
                template_filters = {"actual_name": template["name"], "language_code": template["language"]}
                if frappe.db.exists("WhatsApp Templates", template_filters):
                    doc = frappe.get_doc("WhatsApp Templates", template_filters)
                else:
                    flags = 0
                    doc = frappe.new_doc("WhatsApp Templates")
                    doc.template_name = template["name"]
                    doc.actual_name = template["name"]

                doc.status = template["status"]
                doc.language_code = template["language"]
                doc.category = template["category"]
                doc.id = template["id"]
                doc.meta_last_updated_on = _meta_time_to_system(template.get("last_updated_time"))
                doc.whatsapp_account = account.name

                # update components
                for component in template["components"]:

                    # update header
                    if component["type"] == "HEADER":
                        doc.header_type = component["format"]

                        # if format is text update sample text
                        if component["format"] == "TEXT":
                            doc.header = component["text"]
                            # Persist the header variable example too, else a fetched
                            # template whose TEXT header has a {{n}} lands with no sample
                            # and fails validate_header() on every later save. get_header()
                            # stores it as a ", "-joined string in `sample`.
                            header_example = (component.get("example") or {}).get("header_text")
                            if header_example:
                                doc.sample = ", ".join(header_example)
                    # Update footer text
                    elif component["type"] == "FOOTER":
                        doc.footer = component["text"]

                    # update template text
                    elif component["type"] == "BODY":
                        doc.template = component["text"]
                        if component.get("example"):
    			            # Check if 'body_text' exists before trying to access it
                            if component["example"].get("body_text"):
                                doc.sample_values = ",".join(
            	                    component["example"]["body_text"][0]
                    	        )

                    # Update buttons
                    elif component["type"] == "BUTTONS":
                        # Meta does not store the MPM/Catalog send-time fields
                        # (product_ids / thumbnail / heading), so the delete+rebuild
                        # below would wipe them — breaking the next save (validation)
                        # and any send relying on button defaults. Preserve them by
                        # type (one MPM and one Catalog button per template).
                        preserved_product_config = {
                            b.button_type: {
                                "product_ids": b.product_ids,
                                "thumbnail_product_retailer_id": b.thumbnail_product_retailer_id,
                                "mpm_header": b.mpm_header,
                            }
                            for b in (doc.get("buttons") or [])
                            if b.button_type in ("Multi-Product Message", "Catalog")
                        }
                        doc.set("buttons", [])
                        frappe.db.delete("WhatsApp Button", {"parent": doc.name, "parenttype": "WhatsApp Templates"})
                        typeMap = {
                            "URL": "Visit Website",
                            "PHONE_NUMBER": "Call Phone",
                            "QUICK_REPLY": "Quick Reply",
                            "FLOW": "Flow",
                            "MPM": "Multi-Product Message",
                            "CATALOG": "Catalog"
                        }

                        for i, button in enumerate(component.get("buttons", []), start=1):
                            btn_type_raw = button.get("type")
                            if btn_type_raw not in typeMap:
                                frappe.log_error("WhatsApp Fetch Error", f"Unknown WhatsApp Button Type: {btn_type_raw}")
                                continue

                            btn = {}
                            btn["button_type"] = typeMap[button["type"]]
                            btn["button_label"] = button.get("text")
                            btn["sequence"] = i

                            if button["type"] == "URL":
                                btn["website_url"] = button.get("url")
                                if "{{" in btn["website_url"]:
                                    btn["url_type"] = "Dynamic"
                                else:
                                    btn["url_type"] = "Static"

                                if button.get("example"):
                                    btn["example_url"] = ",".join(button["example"])
                            elif button["type"] == "PHONE_NUMBER":
                                btn["phone_number"] = button.get("phone_number")
                            elif button["type"] == "FLOW":
                                flow_id = button.get("flow_id")
                                if flow_id:
                                    local_flow = frappe.db.get_value(
                                        "WhatsApp Flow", {"flow_id": str(flow_id)}, "name"
                                    )
                                    if local_flow:
                                        btn["flow"] = local_flow
                                if button.get("flow_action"):
                                    # Meta uppercases it (NAVIGATE); our Select is lowercase.
                                    btn["flow_action"] = button["flow_action"].lower()
                                if button.get("navigate_screen"):
                                    btn["navigate_screen"] = button["navigate_screen"]
                            elif button["type"] in ("MPM", "CATALOG"):
                                # Restore the local-only send config Meta doesn't keep.
                                saved = preserved_product_config.get(typeMap[button["type"]], {})
                                btn.update({k: v for k, v in saved.items() if v})

                            doc.append("buttons", btn)

                upsert_doc_without_hooks(doc, "WhatsApp Button", "buttons")

        except Exception as e:
            # Check if frappe.flags.integration_request is set and has a .json() method
            if hasattr(frappe.flags.integration_request, 'json'):
                try:
                    res = frappe.flags.integration_request.json().get("error", {})
                    error_message = res.get("error_user_msg", res.get("message"))
                    frappe.throw(
                        msg=error_message,
                        title=res.get("error_user_title", "Error"),
                    )
                except (json.JSONDecodeError, KeyError):
                    # Handle cases where the response is not valid JSON or lacks the 'error' key
                    frappe.throw(f"An unexpected error occurred while fetching templates: {e}")
            else:
                # Handle cases where frappe.flags.integration_request doesn't exist or isn't a proper response object
                frappe.throw(f"An unexpected server error occurred: {e}")

    return "Successfully fetched templates from meta"

def get_templates_from_meta(url, headers):
    """Yield every template from Meta, following paging.next until the last page."""
    # last_updated_time is not returned by default, so all used fields are listed.
    params = {"fields": "name,status,language,category,components,id,last_updated_time"}
    while url:
        response = make_request("GET", url, headers=headers, params=params)
        yield from response["data"]
        url = response.get("paging", {}).get("next")
        # paging.next already carries the fields, so they are sent on the first call only.
        params = None

def upsert_doc_without_hooks(doc, child_dt, child_field):
    """Insert or update a parent document and its children without hooks."""
    if frappe.db.exists(doc.doctype, doc.name):
        doc.db_update()
        frappe.db.delete(child_dt, {"parent": doc.name, "parenttype": doc.doctype})
    else:
        doc.db_insert()
    for d in doc.get(child_field):
        d.parent = doc.name
        d.parenttype = doc.doctype
        d.parentfield = child_field
        d.db_insert()

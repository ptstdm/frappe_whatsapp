# Copyright (c) 2022, Shridhar Patil and Contributors
# See license.txt

import json
from unittest.mock import patch, MagicMock

import frappe
import pytz
from requests.exceptions import ConnectionError as RequestsConnectionError, HTTPError
from frappe.utils import (
    add_days,
    add_to_date,
    convert_utc_to_system_timezone,
    format_datetime,
    get_datetime,
    get_system_timezone,
    now_datetime,
)
from frappe_whatsapp.testing import IntegrationTestCase


class TestWhatsAppTemplates(IntegrationTestCase):
    """Tests for WhatsApp Templates doctype."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._ensure_test_account()
        cls._ensure_second_test_account()

    @classmethod
    def _ensure_test_account(cls):
        if not frappe.db.exists("WhatsApp Account", "Test WA Tmpl Account"):
            account = frappe.get_doc({
                "doctype": "WhatsApp Account",
                "account_name": "Test WA Tmpl Account",
                "status": "Active",
                "url": "https://graph.facebook.com",
                "version": "v17.0",
                "phone_id": "tmpl_test_phone_id",
                "business_id": "tmpl_test_business_id",
                "app_id": "tmpl_test_app_id",
                "webhook_verify_token": "tmpl_test_verify_token",
                "is_default_incoming": 1,
                "is_default_outgoing": 1,
            })
            account.insert(ignore_permissions=True)
            frappe.db.commit()  

    @classmethod
    def _ensure_second_test_account(cls):
        """A second active account on its own WhatsApp Business Account, for multi-account sync."""
        if not frappe.db.exists("WhatsApp Account", "Test WA Tmpl Account 2"):
            account = frappe.get_doc({
                "doctype": "WhatsApp Account",
                "account_name": "Test WA Tmpl Account 2",
                "status": "Active",
                "url": "https://graph.facebook.com",
                "version": "v17.0",
                "phone_id": "tmpl_test_phone_id_2",
                "business_id": "tmpl_test_business_id_2",
                "app_id": "tmpl_test_app_id_2",
                "webhook_verify_token": "tmpl_test_verify_token_2",
            })
            account.insert(ignore_permissions=True)
            frappe.db.commit()  

    def setUp(self):
        # Set password within each test's transaction scope
        from frappe.utils.password import set_encrypted_password
        set_encrypted_password("WhatsApp Account", "Test WA Tmpl Account", "test_tmpl_token", "token")
        # Clear ALL defaults then set ours (db.set_value bypasses on_update hooks)
        frappe.db.sql("UPDATE `tabWhatsApp Account` SET is_default_outgoing=0, is_default_incoming=0")
        frappe.db.set_value("WhatsApp Account", "Test WA Tmpl Account", {
            "is_default_outgoing": 1,
            "is_default_incoming": 1,
        })

    def tearDown(self):
        # Reset the request-scoped flag set by the Meta error-surfacing tests.
        frappe.flags.integration_request = None
        frappe.db.delete("WhatsApp Templates", {"template_name": ["like", "test_tmpl_%"]})
        frappe.db.delete("WhatsApp Templates", {"template_name": ["like", "test_msg_template%"]})
        frappe.db.delete("WhatsApp Button", {"parent": ["like", "test_tmpl_%"]})
        frappe.db.delete("WhatsApp Button", {"parent": ["like", "test_msg_template%"]})
        frappe.db.delete("WhatsApp Template Edit Timeline", {"parent": ["like", "test_tmpl_%"]})
        frappe.db.delete("WhatsApp Message", {"template": ["like", "test_tmpl_%"]})
        frappe.db.delete("WhatsApp Notification", {"notification_name": ["like", "Test Notif Del%"]})
        frappe.db.delete("Bulk WhatsApp Message", {"name": ["like", "BULK-WA-TEST-%"]})
        frappe.db.commit()  

    def _add_meta_edits(self, doc, *hours_ago, status="APPROVED"):
        """Insert Meta edit history rows directly in DB."""
        for hours in hours_ago:
            doc.append("meta_edits", {"edited_on": add_to_date(now_datetime(), hours=-hours), "status": status}).db_insert()
        frappe.db.commit()  
        return frappe.get_doc("WhatsApp Templates", doc.name)

    def _make_template_without_hooks(self, **kwargs):
        """Create a template directly in DB to avoid Meta API calls."""
        template_name = kwargs.get("template_name", "test_tmpl_basic")
        language_code = kwargs.get("language_code", "en")
        doc = frappe.get_doc({
            "doctype": "WhatsApp Templates",
            "template_name": template_name,
            "actual_name": template_name.lower().replace(" ", "_"),
            "template": kwargs.get("template", "Hello {{1}}"),
            "category": kwargs.get("category", "TRANSACTIONAL"),
            "language": kwargs.get("language", frappe.db.get_value("Language", {"language_code": "en"}) or "en"),
            "language_code": language_code,
            "whatsapp_account": kwargs.get("whatsapp_account", "Test WA Tmpl Account"),
            "status": kwargs.get("status", "APPROVED"),
            "id": kwargs.get("id", f"tmpl_id_{template_name}"),
            "header_type": kwargs.get("header_type", ""),
            "header": kwargs.get("header", ""),
            "footer": kwargs.get("footer", ""),
            "sample_values": kwargs.get("sample_values", ""),
        })
        doc.db_insert()
        frappe.db.commit()  
        return frappe.get_doc("WhatsApp Templates", doc.name)

    def test_template_autoname(self):
        """Test template autoname format: template_name-language_code."""
        doc = self._make_template_without_hooks(template_name="test_tmpl_autoname")
        self.assertEqual(doc.name, "test_tmpl_autoname-en")

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_language_code_set_on_validate(self, mock_post):
        """Test language_code is derived from language field on validate."""
        mock_post.return_value = {}
        # Body has one variable, so give it one sample value (validate_sample_values).
        doc = self._make_template_without_hooks(template_name="test_tmpl_langcode", sample_values="John")
        doc.language_code = ""
        doc.language = frappe.db.get_value("Language", {"language_code": "en"}) or "en"
        doc.validate()
        self.assertTrue(len(doc.language_code) > 0)

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_new_template_name_includes_language_code(self, mock_post):
        """A template saved from the form (language_code not filled yet) is named {template_name}-{language_code}."""
        mock_post.return_value = {"id": "tmpl_name_lang_id", "status": "PENDING"}

        doc = frappe.get_doc({
            "doctype": "WhatsApp Templates",
            "template_name": "test_tmpl_name_lang",
            "template": "Hello",
            "category": "UTILITY",
            "language": frappe.db.get_value("Language", {"language_code": "en"}) or "en",
            "whatsapp_account": "Test WA Tmpl Account",
        })
        doc.insert(ignore_permissions=True)

        self.assertEqual(doc.language_code, "en")
        self.assertEqual(doc.name, "test_tmpl_name_lang-en")

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_same_template_name_in_two_languages(self, mock_post):
        """The same Template Label can be created once per language."""
        mock_post.return_value = {"id": "tmpl_two_lang_id", "status": "PENDING"}

        names = []
        for code in ("en", "hi"):
            doc = frappe.get_doc({
                "doctype": "WhatsApp Templates",
                "template_name": "test_tmpl_two_lang",
                "template": "Hello",
                "category": "UTILITY",
                "language": frappe.db.get_value("Language", {"language_code": code}) or code,
                "whatsapp_account": "Test WA Tmpl Account",
            })
            doc.insert(ignore_permissions=True)
            names.append(doc.name)

        self.assertEqual(names, ["test_tmpl_two_lang-en", "test_tmpl_two_lang-hi"])
        sent = [json.loads(c.kwargs["data"]) for c in mock_post.call_args_list]
        self.assertEqual([(d["name"], d["language"]) for d in sent], [("test_tmpl_two_lang", "en"), ("test_tmpl_two_lang", "hi")])

    def test_set_whatsapp_account_default(self):
        """Test whatsapp_account is set to default if missing."""
        doc = self._make_template_without_hooks(
            template_name="test_tmpl_default_acct",
            whatsapp_account=""
        )
        doc.whatsapp_account = ""
        doc.set_whatsapp_account()
        self.assertTrue(len(doc.whatsapp_account) > 0)

    def test_read_local_file_uses_file_doctype(self):
        """_read_local_file resolves through the File doctype, not raw paths."""
        doc = self._make_template_without_hooks(template_name="test_tmpl_path")

        mock_file = MagicMock()
        mock_file.get_content.return_value = b"binary-content"
        with patch("frappe.get_doc", return_value=mock_file) as mock_get_doc:
            content = doc._read_local_file("/files/test_image.png")

        self.assertEqual(content, b"binary-content")
        mock_get_doc.assert_called_once_with("File", {"file_url": "/files/test_image.png"})

    def test_get_header_text(self):
        """Test get_header for TEXT header type."""
        doc = self._make_template_without_hooks(
            template_name="test_tmpl_hdr_text",
            header_type="TEXT",
            header="Order Update"
        )
        header = doc.get_header()
        self.assertEqual(header["type"], "header")
        self.assertEqual(header["format"], "TEXT")
        self.assertEqual(header["text"], "Order Update")

    def test_get_header_text_with_sample(self):
        """Test get_header for TEXT header with sample values."""
        doc = self._make_template_without_hooks(
            template_name="test_tmpl_hdr_sample",
            header_type="TEXT",
            header="Hello {{1}}",
            sample_values="John"
        )
        doc.sample = "John"
        header = doc.get_header()
        self.assertEqual(header["format"], "TEXT")
        self.assertIn("example", header)
        self.assertEqual(header["example"]["header_text"], ["John"])

    def test_get_settings(self):
        """Test get_settings loads WhatsApp Account credentials."""
        doc = self._make_template_without_hooks(template_name="test_tmpl_settings")
        doc.get_settings()
        self.assertEqual(doc._url, "https://graph.facebook.com")
        self.assertEqual(doc._version, "v17.0")
        self.assertEqual(doc._business_id, "tmpl_test_business_id")

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_after_insert_creates_template_on_meta(self, mock_post):
        """Test after_insert sends template to Meta API."""
        mock_post.return_value = {
            "id": "new_template_id_123",
            "status": "PENDING",
        }

        doc = frappe.get_doc({
            "doctype": "WhatsApp Templates",
            "template_name": "test_tmpl_insert",
            "template": "Test body {{1}}",
            "sample_values": "World",
            "category": "TRANSACTIONAL",
            "language": frappe.db.get_value("Language", {"language_code": "en"}) or "en",
            "language_code": "en",
            "whatsapp_account": "Test WA Tmpl Account",
        })
        doc.insert(ignore_permissions=True)

        self.assertTrue(mock_post.called)
        call_args = mock_post.call_args
        sent_data = json.loads(call_args.kwargs.get("data", call_args[1].get("data", "")))
        self.assertEqual(sent_data["name"], "test_tmpl_insert")
        self.assertEqual(sent_data["language"], "en")
        self.assertEqual(sent_data["category"], "TRANSACTIONAL")
        self.assertTrue(any(c["type"] == "BODY" for c in sent_data["components"]))

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_after_insert_with_footer(self, mock_post):
        """Test template creation includes footer in components."""
        mock_post.return_value = {"id": "tmpl_footer_id", "status": "PENDING"}

        doc = frappe.get_doc({
            "doctype": "WhatsApp Templates",
            "template_name": "test_tmpl_footer",
            "template": "Body text",
            "footer": "Reply STOP to opt out",
            "category": "MARKETING",
            "language": frappe.db.get_value("Language", {"language_code": "en"}) or "en",
            "language_code": "en",
            "whatsapp_account": "Test WA Tmpl Account",
        })
        doc.insert(ignore_permissions=True)

        call_args = mock_post.call_args
        sent_data = json.loads(call_args.kwargs.get("data", call_args[1].get("data", "")))
        footer_components = [c for c in sent_data["components"] if c["type"] == "FOOTER"]
        self.assertEqual(len(footer_components), 1)
        self.assertEqual(footer_components[0]["text"], "Reply STOP to opt out")

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_after_insert_with_buttons(self, mock_post):
        """Test template creation includes buttons."""
        mock_post.return_value = {"id": "tmpl_btn_id", "status": "PENDING"}

        doc = frappe.get_doc({
            "doctype": "WhatsApp Templates",
            "template_name": "test_tmpl_buttons",
            "template": "Click below",
            "category": "TRANSACTIONAL",
            "language": frappe.db.get_value("Language", {"language_code": "en"}) or "en",
            "language_code": "en",
            "whatsapp_account": "Test WA Tmpl Account",
        })
        doc.append("buttons", {
            "button_type": "Quick Reply",
            "button_label": "Yes",
        })
        doc.append("buttons", {
            "button_type": "Visit Website",
            "button_label": "Visit",
            "website_url": "https://example.com",
            "url_type": "Static",
        })
        doc.insert(ignore_permissions=True)

        call_args = mock_post.call_args
        sent_data = json.loads(call_args.kwargs.get("data", call_args[1].get("data", "")))
        button_components = [c for c in sent_data["components"] if c["type"] == "BUTTONS"]
        self.assertEqual(len(button_components), 1)
        buttons = button_components[0]["buttons"]
        self.assertEqual(len(buttons), 2)
        self.assertEqual(buttons[0]["type"], "QUICK_REPLY")
        self.assertEqual(buttons[1]["type"], "URL")

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_request")
    def test_on_trash_deletes_from_meta(self, mock_request, mock_post):
        """Test on_trash calls Meta API to delete template."""
        mock_post.return_value = {"id": "tmpl_trash_id", "status": "PENDING"}

        doc = frappe.get_doc({
            "doctype": "WhatsApp Templates",
            "template_name": "test_tmpl_trash",
            "template": "Delete me",
            "category": "TRANSACTIONAL",
            "language": frappe.db.get_value("Language", {"language_code": "en"}) or "en",
            "language_code": "en",
            "whatsapp_account": "Test WA Tmpl Account",
        })
        doc.insert(ignore_permissions=True)

        mock_request.return_value = {}
        doc.delete()

        # Verify DELETE was called on Meta API
        self.assertTrue(mock_request.called)
        delete_call = mock_request.call_args
        self.assertEqual(delete_call[0][0], "DELETE")
        self.assertIn("message_templates", delete_call[0][1])

    def _make_deletable_template(self, name, status="APPROVED", actual_name=None, template_id="x"):
        """db_insert a template (no Meta call, no hooks, no commit) for delete tests."""
        doc = frappe.get_doc({
            "doctype": "WhatsApp Templates", "template_name": name,
            "actual_name": name if actual_name is None else actual_name,
            "template": "Delete me", "category": "MARKETING",
            "language": frappe.db.get_value("Language", {"language_code": "en"}) or "en",
            "language_code": "en", "whatsapp_account": "Test WA Tmpl Account",
            "status": status, "id": template_id, "name": f"{name}-en",
        })
        doc.db_insert()
        return doc

    def _link_message_and_notification(self, template_full_name):
        """A WhatsApp Message (history) + a WhatsApp Notification referencing the
        template, inserted without hooks (no send / no validate / no commit)."""
        msg = frappe.get_doc({
            "doctype": "WhatsApp Message", "type": "Incoming", "from": "919900000001",
            "message": "history", "content_type": "text",
            "template": template_full_name, "whatsapp_account": "Test WA Tmpl Account",
        })
        msg.name = frappe.generate_hash(length=10)
        msg.db_insert()
        notif_name = f"Test Notif Del {frappe.generate_hash(length=6)}"
        notif = frappe.get_doc({
            "doctype": "WhatsApp Notification", "notification_name": notif_name,
            "notification_type": "DocType Event", "reference_doctype": "ToDo",
            "template": template_full_name, "disabled": 0, "name": notif_name,
        })
        notif.db_insert()
        return msg.name, notif_name

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_request")
    def test_delete_used_template_removes_both_sides(self, mock_request):
        """Case 1: a linked template deletes from Frappe + Meta; the message keeps its
        `template` reference as an audit trail; the notification is disabled and its
        template reference cleared so it doesn't block the link check."""
        mock_request.return_value = {}
        doc = self._make_deletable_template("test_tmpl_del_used", template_id="meta_del_used")
        msg_name, notif_name = self._link_message_and_notification(doc.name)
        doc.delete()
        self.assertFalse(frappe.db.exists("WhatsApp Templates", doc.name))
        self.assertTrue(frappe.db.exists("WhatsApp Message", msg_name))  # history kept
        self.assertEqual(frappe.db.get_value("WhatsApp Notification", notif_name, "disabled"), 1)
        # template reference cleared so the link check is not blocked
        self.assertFalse(frappe.db.get_value("WhatsApp Notification", notif_name, "template"))
        self.assertEqual(mock_request.call_count, 1)
        self.assertEqual(mock_request.call_args[0][0], "DELETE")

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_request")
    def test_delete_rejected_template(self, mock_request):
        """Case 2: a REJECTED template deletes cleanly and still calls Meta."""
        mock_request.return_value = {}
        doc = self._make_deletable_template("test_tmpl_del_rej", status="REJECTED", template_id="meta_del_rej")
        doc.delete()
        self.assertFalse(frappe.db.exists("WhatsApp Templates", doc.name))
        self.assertTrue(mock_request.called)

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_request")
    def test_delete_meta_error_rolls_back(self, mock_request):
        """Case 3: a real Meta error surfaces its message and leaves BOTH sides intact
        (after_delete raises, so the row delete + notification writes roll back)."""
        mock_request.side_effect = HTTPError("400 Client Error")
        frappe.flags.integration_request = MagicMock()
        frappe.flags.integration_request.json.return_value = {
            "error": {"error_user_msg": "Template is in use", "error_user_title": "Cannot delete"}
        }
        doc = self._make_deletable_template("test_tmpl_del_err", template_id="meta_del_err")
        msg_name, notif_name = self._link_message_and_notification(doc.name)
        frappe.db.savepoint("pre_delete")
        with self.assertRaises(frappe.ValidationError):
            doc.delete()
        frappe.db.rollback(save_point="pre_delete")  # what the request middleware does on the raise
        self.assertTrue(frappe.db.exists("WhatsApp Templates", doc.name))
        self.assertEqual(frappe.db.get_value("WhatsApp Notification", notif_name, "disabled"), 0)
        self.assertEqual(frappe.db.get_value("WhatsApp Notification", notif_name, "template"), doc.name)

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_request")
    def test_delete_meta_unreachable_rolls_back(self, mock_request):
        """Case 4: Meta unreachable shows a readable message (no NoneType crash) and
        leaves the template in place."""
        mock_request.side_effect = RequestsConnectionError("connection refused")
        frappe.flags.integration_request = None
        doc = self._make_deletable_template("test_tmpl_del_net", template_id="meta_del_net")
        frappe.db.savepoint("pre_delete")
        with self.assertRaises(frappe.ValidationError):
            doc.delete()
        frappe.db.rollback(save_point="pre_delete")
        self.assertTrue(frappe.db.exists("WhatsApp Templates", doc.name))

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_request")
    def test_delete_template_without_meta_name(self, mock_request):
        """Case 5: a template never created on Meta (no actual_name/id) is removed in
        Frappe only, with no Meta call."""
        doc = self._make_deletable_template("test_tmpl_del_local", actual_name="", template_id="")
        doc.delete()
        self.assertFalse(frappe.db.exists("WhatsApp Templates", doc.name))
        mock_request.assert_not_called()

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_request")
    def test_delete_scopes_to_single_language(self, mock_request):
        """Case 6: the DELETE targets one language (name + hsm_id), never all of them."""
        mock_request.return_value = {}
        doc = self._make_deletable_template("test_tmpl_del_lang", template_id="meta_del_lang")
        doc.delete()
        url = mock_request.call_args[0][1]
        self.assertIn("name=test_tmpl_del_lang", url)
        self.assertIn("hsm_id=meta_del_lang", url)

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_request")
    def test_delete_already_gone_on_meta_keeps_frappe_delete(self, mock_request):
        """Not-found on Meta is not an error: finish the Frappe delete."""
        mock_request.side_effect = HTTPError("404")
        frappe.flags.integration_request = MagicMock()
        frappe.flags.integration_request.json.return_value = {
            "error": {"error_user_title": "Message Template Not Found"}
        }
        doc = self._make_deletable_template("test_tmpl_del_gone", template_id="meta_del_gone")
        doc.delete()
        self.assertFalse(frappe.db.exists("WhatsApp Templates", doc.name))

    def _make_bulk_campaign(self, template_full_name, status, recipient_count=0):
        """db_insert a Bulk WhatsApp Message referencing the template (no hooks)."""
        name = f"BULK-WA-TEST-{frappe.generate_hash(length=6)}"
        frappe.get_doc({
            "doctype": "Bulk WhatsApp Message", "name": name,
            "whatsapp_account": "Test WA Tmpl Account", "use_template": 1,
            "template": template_full_name, "status": status, "recipient_count": recipient_count,
        }).db_insert()
        return name

    def _dispatch_bulk_message(self, bulk_name, template_full_name):
        """A WhatsApp Message row dispatched by a bulk campaign (bulk_message_reference)."""
        msg = frappe.get_doc({
            "doctype": "WhatsApp Message", "type": "Outgoing", "to": "919900000002",
            "message": "x", "content_type": "text", "template": template_full_name,
            "whatsapp_account": "Test WA Tmpl Account", "bulk_message_reference": bulk_name,
        })
        msg.name = frappe.generate_hash(length=10)
        msg.db_insert()
        return msg.name

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_request")
    def test_delete_blocked_by_active_bulk_campaign(self, mock_request):
        """An active (non-Completed) Bulk campaign still needs the template, so the
        delete is blocked and nothing is removed on either side (Finding 4)."""
        doc = self._make_deletable_template("test_tmpl_del_bulk_act", template_id="meta_bulk_act")
        self._make_bulk_campaign(doc.name, "Queued")
        with self.assertRaises(frappe.ValidationError):
            doc.delete()
        self.assertTrue(frappe.db.exists("WhatsApp Templates", doc.name))
        mock_request.assert_not_called()  # blocked before any Meta call

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_request")
    def test_delete_unlinks_completed_bulk_campaign(self, mock_request):
        """A fully-dispatched Completed Bulk campaign is history: the delete proceeds
        and the campaign keeps its `template` reference as an audit trail."""
        mock_request.return_value = {}
        doc = self._make_deletable_template("test_tmpl_del_bulk_done", template_id="meta_bulk_done")
        bulk_name = self._make_bulk_campaign(doc.name, "Completed", recipient_count=1)
        self._dispatch_bulk_message(bulk_name, doc.name)  # all recipients dispatched
        doc.delete()
        self.assertFalse(frappe.db.exists("WhatsApp Templates", doc.name))
        # template reference preserved as audit trail (not cleared)
        self.assertEqual(frappe.db.get_value("Bulk WhatsApp Message", bulk_name, "template"), doc.name)
        self.assertTrue(mock_request.called)

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_request")
    def test_delete_blocked_by_completed_bulk_with_undispatched(self, mock_request):
        """A 'Completed' campaign that still has undispatched recipients keeps the
        template: create_single_message() can flip status to Completed after an insert
        failure, and retry_failed() would recreate the missing recipient from it."""
        doc = self._make_deletable_template("test_tmpl_del_bulk_part", template_id="meta_bulk_part")
        bulk_name = self._make_bulk_campaign(doc.name, "Completed", recipient_count=2)
        self._dispatch_bulk_message(bulk_name, doc.name)  # only 1 of 2 dispatched
        with self.assertRaises(frappe.ValidationError):
            doc.delete()
        self.assertTrue(frappe.db.exists("WhatsApp Templates", doc.name))
        mock_request.assert_not_called()

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_request")
    def test_delete_unreachable_with_stale_notfound_flag_still_raises(self, mock_request):
        """A connection error must not be read as 'already gone' just because an earlier
        call left a not-found response on frappe.flags.integration_request (Finding 3)."""
        mock_request.side_effect = RequestsConnectionError("connection refused")
        frappe.flags.integration_request = MagicMock()  # stale, from a previous call
        frappe.flags.integration_request.json.return_value = {
            "error": {"error_user_title": "Message Template Not Found"}
        }
        doc = self._make_deletable_template("test_tmpl_del_stale", template_id="meta_del_stale")
        frappe.db.savepoint("pre_delete")
        with self.assertRaises(frappe.ValidationError):
            doc.delete()
        frappe.db.rollback(save_point="pre_delete")
        self.assertTrue(frappe.db.exists("WhatsApp Templates", doc.name))

    @patch("frappe.model.document.Document.get_password", return_value="mock_token")
    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_request")
    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_fetch_templates_from_meta(self, mock_post, mock_get, mock_get_password):
        """Test the fetch whitelisted function."""
        mock_get.return_value = {
            "data": [
                {
                    "name": "test_tmpl_fetched",
                    "status": "APPROVED",
                    "language": "en",
                    "category": "UTILITY",
                    "id": "fetched_tmpl_id",
                    "components": [
                        {"type": "BODY", "text": "Hello {{1}}, your order is ready"},
                        {"type": "FOOTER", "text": "Thank you"},
                    ]
                }
            ]
        }

        from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates import fetch
        result = fetch()
        self.assertEqual(result, "Successfully fetched templates from meta")

    def _templates_url(self, account_name):
        """message_templates endpoint fetch() calls for this account."""
        account = frappe.get_doc("WhatsApp Account", account_name)
        return f"{account.url}/{account.version}/{account.business_id}/message_templates"

    def _meta_template(self, name, language="en", body="Hello {{1}}", template_id=None):
        """One template in the shape Meta's message_templates API returns."""
        return {
            "name": name,
            "status": "APPROVED",
            "language": language,
            "category": "UTILITY",
            "id": template_id or f"meta_id_{name}_{language}",
            "components": [{"type": "BODY", "text": body}],
        }

    def _serve_meta_pages(self, mock_request, pages_by_url):
        """Answer each mocked GET with its page; other active accounts on the site get no templates."""
        mock_request.side_effect = lambda method, url, **kwargs: pages_by_url.get(url, {"data": []})

    @patch("frappe.model.document.Document.get_password", return_value="mock_token")
    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_request")
    def test_fetch_syncs_every_active_account(self, mock_request, mock_get_password):
        """fetch() syncs all active accounts, not only the first one."""
        from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates import fetch

        self._serve_meta_pages(mock_request, {
            self._templates_url("Test WA Tmpl Account"): {"data": [self._meta_template("test_tmpl_acct_one")]},
            self._templates_url("Test WA Tmpl Account 2"): {"data": [self._meta_template("test_tmpl_acct_two")]},
        })

        fetch()

        self.assertEqual(
            frappe.db.get_value("WhatsApp Templates", {"actual_name": "test_tmpl_acct_one"}, "whatsapp_account"),
            "Test WA Tmpl Account",
        )
        self.assertEqual(
            frappe.db.get_value("WhatsApp Templates", {"actual_name": "test_tmpl_acct_two"}, "whatsapp_account"),
            "Test WA Tmpl Account 2",
        )

    @patch("frappe.model.document.Document.get_password", return_value="mock_token")
    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_request")
    def test_fetch_follows_paging_next(self, mock_request, mock_get_password):
        """fetch() reads every page Meta returns, following paging.next until it is absent."""
        from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates import fetch

        first_page_url = self._templates_url("Test WA Tmpl Account")
        next_page_url = f"{first_page_url}?limit=1&after=cursor_page_2"
        self._serve_meta_pages(mock_request, {
            first_page_url: {
                "data": [self._meta_template("test_tmpl_page_one")],
                "paging": {"cursors": {"before": "cursor_page_1", "after": "cursor_page_2"}, "next": next_page_url},
            },
            next_page_url: {
                "data": [self._meta_template("test_tmpl_page_two")],
                "paging": {"cursors": {"before": "cursor_page_2", "after": "cursor_page_3"}},
            },
        })

        fetch()

        self.assertTrue(frappe.db.exists("WhatsApp Templates", {"actual_name": "test_tmpl_page_one"}))
        self.assertTrue(frappe.db.exists("WhatsApp Templates", {"actual_name": "test_tmpl_page_two"}))
        next_page_calls = [c for c in mock_request.call_args_list if c.args[1] == next_page_url]
        self.assertEqual(len(next_page_calls), 1)
        self.assertEqual(next_page_calls[0].kwargs["headers"]["authorization"], "Bearer mock_token")

    @patch("frappe.model.document.Document.get_password", return_value="mock_token")
    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_request")
    def test_fetch_keeps_each_language_as_its_own_record(self, mock_request, mock_get_password):
        """Two languages of one Meta template stay two records, and a re-sync updates each in place."""
        from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates import fetch

        english = self._meta_template("test_tmpl_multi_lang", language="en", body="Your order is ready")
        hindi = self._meta_template("test_tmpl_multi_lang", language="hi", body="Aapka order taiyaar hai")
        self._serve_meta_pages(mock_request, {
            self._templates_url("Test WA Tmpl Account"): {"data": [english, hindi]},
        })

        def synced_languages():
            return frappe.get_all(
                "WhatsApp Templates",
                filters={"actual_name": "test_tmpl_multi_lang"},
                fields=["name", "language_code", "id", "template"],
                order_by="language_code asc",
            )

        fetch()
        first_sync = synced_languages()
        self.assertEqual(
            [(t.name, t.language_code, t.id, t.template) for t in first_sync],
            [
                ("test_tmpl_multi_lang-en", "en", english["id"], "Your order is ready"),
                ("test_tmpl_multi_lang-hi", "hi", hindi["id"], "Aapka order taiyaar hai"),
            ],
        )

        hindi["components"][0]["text"] = "Aapka order bhej diya gaya hai"
        fetch()
        second_sync = synced_languages()
        self.assertEqual(
            [(t.name, t.template) for t in second_sync],
            [
                ("test_tmpl_multi_lang-en", "Your order is ready"),
                ("test_tmpl_multi_lang-hi", "Aapka order bhej diya gaya hai"),
            ],
        )

    def test_upsert_doc_without_hooks(self):
        """Test upsert_doc_without_hooks inserts and updates correctly."""
        from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates import upsert_doc_without_hooks

        doc = self._make_template_without_hooks(template_name="test_tmpl_upsert")

        # Update template text
        doc.template = "Updated body text"
        upsert_doc_without_hooks(doc, "WhatsApp Button", "buttons")

        doc.reload()
        self.assertEqual(doc.template, "Updated body text")

    # ------------------------------------------------------------------
    # Open Point 1 — Sample Values validation
    # ------------------------------------------------------------------
    def _new_template_doc(self, **kwargs):
        """Build (not insert) a template doc with required fields defaulted."""
        data = {
            "doctype": "WhatsApp Templates",
            "template_name": kwargs.pop("template_name", "test_tmpl_op1"),
            "template": kwargs.pop("template", "Hello {{1}}"),
            "sample_values": kwargs.pop("sample_values", ""),
            # MARKETING is valid for both the base Select and leanerp_whatsapp's
            # custom_internal_category Select on v15.localhost.
            "category": kwargs.pop("category", "MARKETING"),
            "language": frappe.db.get_value("Language", {"language_code": "en"}) or "en",
            "language_code": "en",
            "whatsapp_account": "Test WA Tmpl Account",
        }
        data.update(kwargs)
        return frappe.get_doc(data)

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_sample_values_count_mismatch_blocks(self, mock_post):
        """3 variables but 2 values -> blocked, nothing sent to Meta."""
        doc = self._new_template_doc(
            template_name="test_tmpl_op1_count",
            template="Hi {{1}} {{2}} {{3}}",
            sample_values="a,b",
        )
        with self.assertRaises(frappe.ValidationError):
            doc.insert(ignore_permissions=True)
        mock_post.assert_not_called()

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_sample_values_newline_blocks(self, mock_post):
        """Values on separate lines -> blocked."""
        doc = self._new_template_doc(
            template_name="test_tmpl_op1_nl",
            template="Hi {{1}} {{2}} {{3}}",
            sample_values="a\nb\nc",
        )
        with self.assertRaises(frappe.ValidationError):
            doc.insert(ignore_permissions=True)
        mock_post.assert_not_called()

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_sample_values_gap_blocks(self, mock_post):
        """Only {{1}} and {{3}} (gap) -> blocked."""
        doc = self._new_template_doc(
            template_name="test_tmpl_op1_gap",
            template="Hi {{1}} {{3}}",
            sample_values="a,b",
        )
        with self.assertRaises(frappe.ValidationError):
            doc.insert(ignore_permissions=True)
        mock_post.assert_not_called()

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_sample_values_empty_but_vars_blocks(self, mock_post):
        """Variables present but Sample Values empty -> blocked (timesheet_reminder case)."""
        doc = self._new_template_doc(
            template_name="test_tmpl_op1_empty",
            template="Hi {{1}} {{2}}",
            sample_values="",
        )
        with self.assertRaises(frappe.ValidationError):
            doc.insert(ignore_permissions=True)
        mock_post.assert_not_called()

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_sample_values_trimmed_on_save(self, mock_post):
        """3 variables, 3 values with extra spaces -> saves, values trimmed."""
        mock_post.return_value = {"id": "op1_ok", "status": "PENDING"}
        doc = self._new_template_doc(
            template_name="test_tmpl_op1_trim",
            template="Hi {{1}} {{2}} {{3}}",
            sample_values=" a , b , c ",
        )
        doc.insert(ignore_permissions=True)
        self.assertTrue(mock_post.called)
        self.assertEqual(doc.sample_values, "a,b,c")

 
    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_media_header_without_sample_blocks(self, mock_post):
        """DOCUMENT header without a sample -> clear message, no crash, nothing sent."""
        doc = self._new_template_doc(
            template_name="test_tmpl_media_nosample",
            template="Your document is ready",
            header_type="DOCUMENT",
            sample="",
        )
        with self.assertRaises(frappe.ValidationError):
            doc.insert(ignore_permissions=True)
        mock_post.assert_not_called()

    def test_sample_not_reuploaded_when_unchanged(self):
        """Editing a media template without touching the sample does not re-upload."""
        from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates import (
            WhatsAppTemplates,
        )

        doc = self._make_template_without_hooks(
            template_name="test_tmpl_media_gate",
            template="Your document is ready",
            category="MARKETING",
            header_type="DOCUMENT",
        )
        frappe.db.set_value(
            "WhatsApp Templates", doc.name,
            {"sample": "/files/doc.pdf", "header_media_handle": "H_OLD"},
        )
        doc.reload()

        with patch.object(WhatsAppTemplates, "get_session_id") as m_session, \
             patch.object(WhatsAppTemplates, "get_media_id") as m_media, \
             patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request") as mock_post:
            mock_post.return_value = {}
            doc.footer = "New footer"  # a Meta field changed, but the sample did not
            doc.save(ignore_permissions=True)
            m_session.assert_not_called()
            m_media.assert_not_called()
            self.assertTrue(mock_post.called)  # update ran, reusing the stored handle

    def test_sample_reuploaded_when_changed(self):
        """Changing the sample re-uploads it and refreshes the stored handle."""
        from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates import (
            WhatsAppTemplates,
        )

        doc = self._make_template_without_hooks(
            template_name="test_tmpl_media_change",
            template="Your document is ready",
            category="MARKETING",
            header_type="DOCUMENT",
        )
        frappe.db.set_value(
            "WhatsApp Templates", doc.name,
            {"sample": "/files/old.pdf", "header_media_handle": "H_OLD"},
        )
        doc.reload()

        def _fake_media(file):
            doc._media_id = "H_NEW"

        with patch.object(WhatsAppTemplates, "get_session_id") as m_session, \
             patch.object(WhatsAppTemplates, "get_media_id", side_effect=_fake_media) as m_media, \
             patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request") as mock_post:
            mock_post.return_value = {}
            doc.sample = "/files/new.pdf"
            doc.save(ignore_permissions=True)
            m_session.assert_called_once()
            m_media.assert_called_once()
        self.assertEqual(doc.header_media_handle, "H_NEW")


    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_no_meta_call_on_internal_field_change(self, mock_post):
        """Editing only an internal field (for_doctype) sends nothing to Meta."""
        doc = self._make_template_without_hooks(
            template_name="test_tmpl_internal",
            template="Order update",  # no variables
            category="MARKETING",
        )
        doc.for_doctype = "User"
        doc.save(ignore_permissions=True)
        mock_post.assert_not_called()

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_meta_call_on_body_change(self, mock_post):
        """Editing the body (a Meta-stored field) does call Meta."""
        mock_post.return_value = {}
        doc = self._make_template_without_hooks(
            template_name="test_tmpl_bodychg",
            template="Order update",
            category="MARKETING",
        )
        doc.template = "Order update v2"
        doc.save(ignore_permissions=True)
        self.assertTrue(mock_post.called)

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_edit_error_shows_meta_message(self, mock_post):
        """On an edit error, Meta's real message is surfaced (not the raw 400)."""
        from requests.exceptions import HTTPError

        doc = self._make_template_without_hooks(
            template_name="test_tmpl_err",
            template="Order update",
            category="MARKETING",
        )
        resp = MagicMock()
        resp.json.return_value = {
            "error": {"error_user_msg": "Real Meta reason", "error_user_title": "Oops"}
        }
        frappe.flags.integration_request = resp
        mock_post.side_effect = HTTPError("400 Client Error: Bad Request")

        doc.template = "Order update v2"
        with self.assertRaises(frappe.ValidationError) as cm:
            doc.save(ignore_permissions=True)
        self.assertIn("Real Meta reason", str(cm.exception))

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_network_error_shows_readable_message(self, mock_post):
        """A connection error gives a readable message, not 'NoneType ... json'."""
        from requests.exceptions import ConnectionError as ReqConnectionError

        doc = self._make_template_without_hooks(
            template_name="test_tmpl_net",
            template="Order update",
            category="MARKETING",
        )
        frappe.flags.integration_request = None
        mock_post.side_effect = ReqConnectionError("Failed to establish a new connection")

        doc.template = "Order update v2"
        with self.assertRaises(frappe.ValidationError) as cm:
            doc.save(ignore_permissions=True)
        self.assertIn("Could not reach Meta", str(cm.exception))

  
    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_no_meta_call_on_internal_change_with_buttons(self, mock_post):
        """A template WITH buttons: an internal-only edit still sends nothing to Meta.

        Guards against has_value_changed("buttons") (identity compare on fresh
        child instances) reporting a change on every save.
        """
        mock_post.return_value = {"id": "btn_gate_id", "status": "PENDING"}
        doc = self._new_template_doc(
            template_name="test_tmpl_btn_gate",
            template="Click below",  # no variables
        )
        doc.append("buttons", {"button_type": "Quick Reply", "button_label": "Yes"})
        doc.append("buttons", {
            "button_type": "Visit Website",
            "button_label": "Visit",
            "website_url": "https://example.com",
            "url_type": "Static",
        })
        doc.insert(ignore_permissions=True)
        self.assertTrue(mock_post.called)  # creation hit Meta

        mock_post.reset_mock()
        doc.reload()
        doc.for_doctype = "User"  # internal-only field
        doc.save(ignore_permissions=True)
        mock_post.assert_not_called()  # buttons unchanged -> no Meta edit

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_meta_call_on_button_value_change(self, mock_post):
        """Changing a button value is a real Meta change and does hit Meta."""
        mock_post.return_value = {"id": "btn_chg_id", "status": "PENDING"}
        doc = self._new_template_doc(
            template_name="test_tmpl_btn_chg",
            template="Click below",
        )
        doc.append("buttons", {"button_type": "Quick Reply", "button_label": "Yes"})
        doc.insert(ignore_permissions=True)

        mock_post.reset_mock()
        doc.reload()
        doc.buttons[0].button_label = "Confirm"
        doc.save(ignore_permissions=True)
        self.assertTrue(mock_post.called)

    def test_internal_edit_of_media_template_without_handle_does_not_upload(self):
        """An internal-only edit of a media template with no stored handle uploads nothing.

        Previously `not self.header_media_handle` forced an upload on any save of a
        pre-existing media template; now the upload is tied to a real Meta change.
        """
        from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates import (
            WhatsAppTemplates,
        )

        doc = self._make_template_without_hooks(
            template_name="test_tmpl_media_internal",
            template="Your document is ready",
            category="MARKETING",
            header_type="DOCUMENT",
        )
        # Media template with a sample but NO stored handle yet (pre-existing row).
        frappe.db.set_value(
            "WhatsApp Templates", doc.name,
            {"sample": "/files/doc.pdf", "header_media_handle": ""},
        )
        doc.reload()

        with patch.object(WhatsAppTemplates, "get_session_id") as m_session, \
             patch.object(WhatsAppTemplates, "get_media_id") as m_media, \
             patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request") as mock_post:
            mock_post.return_value = {}
            doc.for_doctype = "User"  # internal-only field
            doc.save(ignore_permissions=True)
            m_session.assert_not_called()
            m_media.assert_not_called()
            mock_post.assert_not_called()

    def test_blank_sample_cleared_for_variable_free_body(self):
        """A whitespace-only Sample Values on a no-variable body is normalised to ''."""
        doc = self._new_template_doc(
            template_name="test_tmpl_ws_sample",
            template="Order update",  # no variables
            sample_values="   ",
        )
        doc.validate_sample_values()
        self.assertEqual(doc.sample_values, "")

    def _ensure_test_flow(self):
        """A published WhatsApp Flow fixture with a flow_id (for Flow buttons)."""
        name = "test_tmpl_flow_fixture"
        if not frappe.db.exists("WhatsApp Flow", name):
            flow = frappe.get_doc({
                "doctype": "WhatsApp Flow",
                "flow_name": name,
                "whatsapp_account": "Test WA Tmpl Account",
                "category": "OTHER",
                "status": "Published",
                "flow_id": "flow_id_test_123",
            })
            flow.name = name
            flow.db_insert()
            frappe.db.commit()  # nosemgrep: frappe-manual-commit -- test fixture must be visible to later queries
        return name

    def _sent_buttons(self, mock_post):
        data = json.loads(mock_post.call_args.kwargs["data"])
        for c in data["components"]:
            if c["type"] == "BUTTONS":
                return c["buttons"]
        return []

    # --- case 1: template name ---
    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_template_name_with_hyphen_blocks(self, mock_post):
        """A label with a hyphen can't make a valid Meta name -> blocked."""
        doc = self._new_template_doc(
            template_name="test_tmpl_bad-name", template="Order update", sample_values="",
        )
        with self.assertRaises(frappe.ValidationError):
            doc.insert(ignore_permissions=True)
        mock_post.assert_not_called()

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_template_name_trailing_space_stripped(self, mock_post):
        """A trailing space yields a clean actual_name (not `..._`)."""
        mock_post.return_value = {"id": "nm1", "status": "PENDING"}
        doc = self._new_template_doc(
            template_name="test_tmpl_trail ", template="Order update", sample_values="",
        )
        doc.insert(ignore_permissions=True)
        self.assertEqual(doc.actual_name, "test_tmpl_trail")

    # --- cases 2-4: buttons ---
    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_call_phone_without_number_blocks(self, mock_post):
        doc = self._new_template_doc(template_name="test_tmpl_cp", template="Order update")
        doc.append("buttons", {"button_type": "Call Phone", "button_label": "Call"})
        with self.assertRaises(frappe.ValidationError):
            doc.insert(ignore_permissions=True)
        mock_post.assert_not_called()

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_visit_website_without_url_blocks(self, mock_post):
        doc = self._new_template_doc(template_name="test_tmpl_vw", template="Order update")
        doc.append("buttons", {"button_type": "Visit Website", "button_label": "Open", "url_type": "Static"})
        with self.assertRaises(frappe.ValidationError):
            doc.insert(ignore_permissions=True)
        mock_post.assert_not_called()

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_dynamic_url_without_variable_blocks(self, mock_post):
        doc = self._new_template_doc(template_name="test_tmpl_dynv", template="Order update")
        doc.append("buttons", {
            "button_type": "Visit Website", "button_label": "Open",
            "url_type": "Dynamic", "website_url": "https://x.com/view", "example_url": "https://x.com/view/1",
        })
        with self.assertRaises(frappe.ValidationError):
            doc.insert(ignore_permissions=True)
        mock_post.assert_not_called()

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_dynamic_url_without_example_blocks(self, mock_post):
        doc = self._new_template_doc(template_name="test_tmpl_dyne", template="Order update")
        doc.append("buttons", {
            "button_type": "Visit Website", "button_label": "Open",
            "url_type": "Dynamic", "website_url": "https://x.com/{{1}}",
        })
        with self.assertRaises(frappe.ValidationError):
            doc.insert(ignore_permissions=True)
        mock_post.assert_not_called()

    # --- case 5: header TEXT with a variable ---
    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_text_header_with_variable_needs_sample_blocks(self, mock_post):
        doc = self._new_template_doc(
            template_name="test_tmpl_hdrvar", template="Order update",
            header_type="TEXT", header="Hi {{1}}",
        )
        with self.assertRaises(frappe.ValidationError):
            doc.insert(ignore_permissions=True)
        mock_post.assert_not_called()

    # --- case 6: Flow/MPM/Catalog rules ---
    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_flow_button_without_flow_blocks(self, mock_post):
        doc = self._new_template_doc(template_name="test_tmpl_flow0", template="Order update")
        doc.append("buttons", {"button_type": "Flow", "button_label": "Open"})
        with self.assertRaises(frappe.ValidationError):
            doc.insert(ignore_permissions=True)
        mock_post.assert_not_called()

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_two_mpm_buttons_blocks(self, mock_post):
        doc = self._new_template_doc(template_name="test_tmpl_2mpm", template="Order update")
        doc.append("buttons", {"button_type": "Multi-Product Message", "button_label": "A"})
        doc.append("buttons", {"button_type": "Multi-Product Message", "button_label": "B"})
        with self.assertRaises(frappe.ValidationError):
            doc.insert(ignore_permissions=True)
        mock_post.assert_not_called()

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_flow_and_catalog_mix_blocks(self, mock_post):
        flow = self._ensure_test_flow()
        doc = self._new_template_doc(template_name="test_tmpl_mix", template="Order update")
        doc.append("buttons", {"button_type": "Flow", "button_label": "Open", "flow": flow})
        doc.append("buttons", {"button_type": "Catalog", "button_label": "Shop"})
        with self.assertRaises(frappe.ValidationError):
            doc.insert(ignore_permissions=True)
        mock_post.assert_not_called()

    # --- Flow / Catalog create payloads (verified shapes) ---
    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_flow_button_create_payload(self, mock_post):
        mock_post.return_value = {"id": "fl1", "status": "PENDING"}
        flow = self._ensure_test_flow()
        doc = self._new_template_doc(template_name="test_tmpl_flowok", template="Order update")
        doc.append("buttons", {
            "button_type": "Flow", "button_label": "Open form",
            "flow": flow, "navigate_screen": "WELCOME",
        })
        doc.insert(ignore_permissions=True)
        btn = self._sent_buttons(mock_post)[0]
        self.assertEqual(btn["type"], "FLOW")
        self.assertEqual(btn["flow_id"], "flow_id_test_123")
        self.assertEqual(btn["flow_action"], "navigate")
        self.assertEqual(btn["navigate_screen"], "WELCOME")

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_catalog_button_create_payload(self, mock_post):
        mock_post.return_value = {"id": "ct1", "status": "PENDING"}
        doc = self._new_template_doc(template_name="test_tmpl_catok", template="Order update")
        doc.append("buttons", {
            "button_type": "Catalog", "button_label": "View catalog",
            "thumbnail_product_retailer_id": "SKU1",
        })
        doc.insert(ignore_permissions=True)
        btn = self._sent_buttons(mock_post)[0]
        # thumbnail is a send-time field; the create payload stays catalog + text only
        self.assertEqual(btn, {"type": "CATALOG", "text": "View catalog"})

    # --- Copilot review follow-ups (findings 1-4) ---
    def _ensure_draft_flow(self):
        """A WhatsApp Flow fixture that has a flow_id but is still Draft."""
        name = "test_tmpl_draft_flow_fixture"
        if not frappe.db.exists("WhatsApp Flow", name):
            flow = frappe.get_doc({
                "doctype": "WhatsApp Flow",
                "flow_name": name,
                "whatsapp_account": "Test WA Tmpl Account",
                "category": "OTHER",
                "status": "Draft",
                "flow_id": "draft_flow_id_1",
            })
            flow.name = name
            flow.db_insert()
            frappe.db.commit()  # nosemgrep: frappe-manual-commit -- fixture visible to later queries
        return name

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_draft_flow_with_id_blocks(self, mock_post):
        """Finding 3: a Flow with a flow_id but status != Published is rejected
        (create_on_whatsapp assigns an id before publication); Meta not called."""
        flow = self._ensure_draft_flow()
        doc = self._new_template_doc(template_name="test_tmpl_draftflow", template="Order update")
        doc.append("buttons", {"button_type": "Flow", "button_label": "Open", "flow": flow})
        with self.assertRaises(frappe.ValidationError):
            doc.insert(ignore_permissions=True)
        mock_post.assert_not_called()

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_flow_data_exchange_omits_navigate_screen(self, mock_post):
        """Finding 4: flow_action=data_exchange must NOT emit navigate_screen
        (Meta only allows it with the navigate action)."""
        mock_post.return_value = {"id": "fldx", "status": "PENDING"}
        flow = self._ensure_test_flow()
        doc = self._new_template_doc(template_name="test_tmpl_flowdx", template="Order update")
        doc.append("buttons", {
            "button_type": "Flow", "button_label": "Open form",
            "flow": flow, "flow_action": "data_exchange", "navigate_screen": "WELCOME",
        })
        doc.insert(ignore_permissions=True)
        btn = self._sent_buttons(mock_post)[0]
        self.assertEqual(btn["flow_action"], "data_exchange")
        self.assertNotIn("navigate_screen", btn)

    @patch("frappe.model.document.Document.get_password", return_value="mock_token")
    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_request")
    def test_fetch_resolves_flow_link_and_keeps_navigation(self, mock_request, mock_get_password):
        """Finding 1: fetch() must map Meta's flow_id back to the local WhatsApp Flow
        and keep flow_action / navigate_screen, not clear the Flow link."""
        from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates import fetch
        flow = self._ensure_test_flow()  # Published, flow_id flow_id_test_123
        tmpl = {
            "name": "test_tmpl_fetchflow", "status": "APPROVED", "language": "en",
            "category": "UTILITY", "id": "fetched_flow_tmpl_id",
            "components": [
                {"type": "BODY", "text": "Hi {{1}}"},
                {"type": "BUTTONS", "buttons": [{
                    "type": "FLOW", "text": "Open form", "flow_id": "flow_id_test_123",
                    "flow_action": "NAVIGATE", "navigate_screen": "WELCOME",
                }]},
            ],
        }
        self._serve_meta_pages(mock_request, {
            self._templates_url("Test WA Tmpl Account"): {"data": [tmpl]},
        })
        fetch()
        name = frappe.db.get_value("WhatsApp Templates", {"actual_name": "test_tmpl_fetchflow"}, "name")
        self.assertTrue(name)
        rows = frappe.get_all(
            "WhatsApp Button", filters={"parent": name},
            fields=["button_type", "flow", "flow_action", "navigate_screen"],
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].button_type, "Flow")
        self.assertEqual(rows[0].flow, flow)
        self.assertEqual(rows[0].flow_action, "navigate")  # Meta's NAVIGATE lowercased
        self.assertEqual(rows[0].navigate_screen, "WELCOME")

    @patch("frappe.model.document.Document.get_password", return_value="mock_token")
    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_request")
    def test_fetch_imports_text_header_example(self, mock_request, mock_get_password):
        """Finding 2: a fetched TEXT header with a {{n}} must import its example into
        `sample`, else the template fails validate_header on every later save."""
        from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates import fetch
        tmpl = {
            "name": "test_tmpl_fetchhdr", "status": "APPROVED", "language": "en",
            "category": "UTILITY", "id": "fetched_hdr_tmpl_id",
            "components": [
                {"type": "HEADER", "format": "TEXT", "text": "Hi {{1}}",
                 "example": {"header_text": ["Ravi"]}},
                {"type": "BODY", "text": "Your order is ready"},
            ],
        }
        self._serve_meta_pages(mock_request, {
            self._templates_url("Test WA Tmpl Account"): {"data": [tmpl]},
        })
        fetch()
        name = frappe.db.get_value("WhatsApp Templates", {"actual_name": "test_tmpl_fetchhdr"}, "name")
        self.assertEqual(frappe.db.get_value("WhatsApp Templates", name, "sample"), "Ravi")

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_unchanged_text_header_without_sample_not_blocked(self, mock_post):
        """Finding 2: an older imported template whose TEXT header has a {{n}} but no
        sample must stay editable (footer-only change) without being blocked."""
        mock_post.return_value = {"id": "oldhdr", "status": "PENDING"}
        doc = self._make_template_without_hooks(
            template_name="test_tmpl_oldhdr", template="Your order is ready",
            category="MARKETING", header_type="TEXT", header="Hi {{1}}",
        )
        doc.footer = "New footer"
        doc.save(ignore_permissions=True)  # header unchanged -> validate_header must not block
        self.assertEqual(doc.footer, "New footer")

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_clearing_sample_on_variable_text_header_blocks(self, mock_post):
        """Finding B: removing the Sample from an existing variable TEXT header is
        rejected before the Meta call. sample is a Meta-stored field, so clearing it
        still triggers update_template() and would send an example-less header."""
        doc = self._make_template_without_hooks(
            template_name="test_tmpl_clrhdr", template="Your order is ready",
            category="MARKETING", header_type="TEXT", header="Hi {{1}}",
        )
        frappe.db.set_value("WhatsApp Templates", doc.name, "sample", "Ravi")
        doc.reload()
        doc.sample = ""
        with self.assertRaises(frappe.ValidationError):
            doc.save(ignore_permissions=True)
        mock_post.assert_not_called()

    # --- SRO-2026-10-00230 (cont.): MPM / Catalog button product-config validation ---
    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_mpm_without_products_blocks(self, mock_post):
        doc = self._new_template_doc(template_name="test_tmpl_mpmnop", template="Order update")
        doc.append("buttons", {"button_type": "Multi-Product Message", "button_label": "View"})
        with self.assertRaises(frappe.ValidationError):
            doc.insert(ignore_permissions=True)
        mock_post.assert_not_called()

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_mpm_blank_product_id_blocks(self, mock_post):
        doc = self._new_template_doc(template_name="test_tmpl_mpmblank", template="Order update")
        doc.append("buttons", {
            "button_type": "Multi-Product Message", "button_label": "View",
            "product_ids": "SKU1,,SKU2", "thumbnail_product_retailer_id": "SKU1",
        })
        with self.assertRaises(frappe.ValidationError):
            doc.insert(ignore_permissions=True)
        mock_post.assert_not_called()

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_mpm_over_30_products_blocks(self, mock_post):
        ids = ",".join(f"SKU{i}" for i in range(31))
        doc = self._new_template_doc(template_name="test_tmpl_mpm31", template="Order update")
        doc.append("buttons", {
            "button_type": "Multi-Product Message", "button_label": "View",
            "product_ids": ids, "thumbnail_product_retailer_id": "SKU0",
        })
        with self.assertRaises(frappe.ValidationError):
            doc.insert(ignore_permissions=True)
        mock_post.assert_not_called()

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_mpm_thumbnail_not_in_products_blocks(self, mock_post):
        doc = self._new_template_doc(template_name="test_tmpl_mpmthumb", template="Order update")
        doc.append("buttons", {
            "button_type": "Multi-Product Message", "button_label": "View",
            "product_ids": "SKU1,SKU2", "thumbnail_product_retailer_id": "SKU9",
        })
        with self.assertRaises(frappe.ValidationError):
            doc.insert(ignore_permissions=True)
        mock_post.assert_not_called()

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_catalog_without_thumbnail_blocks(self, mock_post):
        doc = self._new_template_doc(template_name="test_tmpl_catnop", template="Order update")
        doc.append("buttons", {"button_type": "Catalog", "button_label": "Shop"})
        with self.assertRaises(frappe.ValidationError):
            doc.insert(ignore_permissions=True)
        mock_post.assert_not_called()

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_mpm_well_formed_saves(self, mock_post):
        mock_post.return_value = {"id": "mpmok", "status": "PENDING"}
        doc = self._new_template_doc(template_name="test_tmpl_mpmok", template="Order update")
        doc.append("buttons", {
            "button_type": "Multi-Product Message", "button_label": "View",
            "product_ids": "SKU1, SKU2", "thumbnail_product_retailer_id": "SKU1", "mpm_header": "Picks",
        })
        doc.insert(ignore_permissions=True)
        self.assertTrue(mock_post.called)

    @patch("frappe.model.document.Document.get_password", return_value="mock_token")
    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_request")
    def test_fetch_preserves_mpm_send_config(self, mock_request, mock_get_password):
        """Finding 3: fetch() rebuilds buttons from Meta, which does not store the
        MPM/Catalog send-time fields — they must survive the delete+rebuild, else the
        next save fails validation and sends omit the product action."""
        from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates import fetch
        tmpl = self._make_template_without_hooks(
            template_name="test_tmpl_fetch_mpm", template="Hello", category="MARKETING",
        )
        frappe.get_doc({
            "doctype": "WhatsApp Button", "parent": tmpl.name,
            "parenttype": "WhatsApp Templates", "parentfield": "buttons", "idx": 1,
            "button_type": "Multi-Product Message", "button_label": "View",
            "product_ids": "SKU1,SKU2", "thumbnail_product_retailer_id": "SKU1", "mpm_header": "Picks",
        }).db_insert()
        frappe.db.commit()  # nosemgrep: frappe-manual-commit -- fixture must be visible to fetch()

        meta_tmpl = {
            "name": "test_tmpl_fetch_mpm", "status": "APPROVED", "language": "en",
            "category": "MARKETING", "id": tmpl.id,
            "components": [
                {"type": "BODY", "text": "Hello"},
                {"type": "BUTTONS", "buttons": [{"type": "MPM", "text": "View"}]},
            ],
        }
        self._serve_meta_pages(mock_request, {
            self._templates_url("Test WA Tmpl Account"): {"data": [meta_tmpl]},
        })
        fetch()

        rows = frappe.get_all(
            "WhatsApp Button", filters={"parent": tmpl.name},
            fields=["button_type", "product_ids", "thumbnail_product_retailer_id", "mpm_header"],
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].button_type, "Multi-Product Message")
        self.assertEqual(rows[0].product_ids, "SKU1,SKU2")
        self.assertEqual(rows[0].thumbnail_product_retailer_id, "SKU1")
        self.assertEqual(rows[0].mpm_header, "Picks")

    def test_meta_edit_status_by_status(self):
        """Rejected and paused are unlimited; statuses other than approved show the review note."""
        doc = self._make_template_without_hooks(template_name="test_tmpl_edit_status")
        for status, color in {"REJECTED": "blue", "PAUSED": "blue", "PENDING": "orange"}.items():
            doc.status = status
            self.assertEqual(doc.get_meta_edit_status().color, color, status)

        doc.status = "APPROVED"
        edit_status = doc.get_meta_edit_status()
        self.assertEqual(edit_status.color, "blue")
        self.assertNotIn("Edits used", edit_status.message)

    def test_meta_edit_count_in_30_days(self):
        """Only approved edits inside 30 days count, and the count is shown below the limit."""
        doc = self._make_template_without_hooks(template_name="test_tmpl_edit_count")
        doc = self._add_meta_edits(doc, 30, 50, 100, 31 * 24)
        doc = self._add_meta_edits(doc, 1, status="REJECTED")

        edit_status = doc.get_meta_edit_status()
        self.assertEqual(edit_status.color, "blue")
        self.assertIn("3 of 10", edit_status.message)

    def test_meta_edit_within_24_hours_shows_next_edit_time(self):
        """An approved edit in the last 24 hours shows the next edit time 24 hours after it."""
        doc = self._add_meta_edits(self._make_template_without_hooks(template_name="test_tmpl_edit_24h"), 2)

        edit_status = doc.get_meta_edit_status()
        self.assertEqual(edit_status.color, "orange")
        self.assertEqual(edit_status.next_allowed, add_to_date(get_datetime(doc.meta_edits[0].edited_on), hours=24))

    def test_meta_edit_times_in_user_time_zone(self):
        """Note times are shown in the user's time zone."""
        doc = self._make_template_without_hooks(template_name="test_tmpl_edit_user_tz")
        doc.meta_last_updated_on = get_datetime("2026-11-03 10:00:00")
        user_tz = "UTC" if get_system_timezone() != "UTC" else "Asia/Kolkata"
        old_tz = frappe.db.get_value("User", frappe.session.user, "time_zone")
        frappe.db.set_value("User", frappe.session.user, "time_zone", user_tz)
        try:
            with patch(
                "frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.now_datetime",
                return_value=get_datetime("2026-11-03 12:00:00"),
            ):
                edit_status = doc.get_meta_edit_status()
        finally:
            frappe.db.set_value("User", frappe.session.user, "time_zone", old_tz)

        user_time = pytz.timezone(get_system_timezone()).localize(doc.meta_last_updated_on).astimezone(pytz.timezone(user_tz))
        self.assertIn(format_datetime(user_time.replace(tzinfo=None), "d MMM yyyy, h:mm a"), edit_status.message)
        self.assertIn(format_datetime(add_days(user_time, 1).replace(tzinfo=None), "d MMM yyyy, h:mm a"), edit_status.message)

    def test_ten_meta_edits_in_30_days_shows_next_edit_time(self):
        """Ten approved edits in 30 days show the next edit time when the oldest leaves the window."""
        doc = self._make_template_without_hooks(template_name="test_tmpl_edit_30d")
        doc = self._add_meta_edits(doc, *range(25, 251, 25))

        edit_status = doc.get_meta_edit_status()
        oldest = min(get_datetime(e.edited_on) for e in doc.meta_edits)
        self.assertEqual(edit_status.color, "red")
        self.assertEqual(edit_status.next_allowed, add_days(oldest, 30))

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_successful_meta_edit_recorded(self, mock_post):
        """A successful edit at Meta adds a history row."""
        mock_post.return_value = {"success": True}
        doc = self._make_template_without_hooks(template_name="test_tmpl_edit_ok", template="Order update", category="UTILITY")
        doc.footer = "New footer"
        doc.save(ignore_permissions=True)

        doc.reload()
        self.assertEqual(len(doc.meta_edits), 1)
        self.assertEqual(doc.meta_edits[0].status, "APPROVED")

    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_post_request")
    def test_failed_meta_edit_not_recorded(self, mock_post):
        """A failed edit at Meta adds no history row."""
        mock_post.side_effect = Exception("400 Client Error")
        doc = self._make_template_without_hooks(template_name="test_tmpl_edit_fail", template="Order update", category="UTILITY")
        doc.footer = "New footer"

        self.assertRaises(Exception, doc.save, ignore_permissions=True)
        self.assertTrue(mock_post.called)
        doc.reload()
        self.assertEqual(len(doc.meta_edits), 0)

    @patch("frappe.model.document.Document.get_password", return_value="mock_token")
    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_request")
    def test_fetch_keeps_meta_edit_history(self, mock_get, mock_get_password):
        """Sync from Meta does not erase the edit history."""
        doc = self._add_meta_edits(self._make_template_without_hooks(template_name="test_tmpl_fetch_history"), 1)
        mock_get.return_value = {
            "data": [
                {
                    "name": doc.actual_name,
                    "status": "APPROVED",
                    "language": "en",
                    "category": "UTILITY",
                    "id": doc.id,
                    "components": [{"type": "BODY", "text": "Synced body"}],
                }
            ]
        }

        from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates import fetch
        fetch()

        doc.reload()
        self.assertEqual(len(doc.meta_edits), 1)

    def test_meta_last_updated_within_24_hours_shows_next_edit_time(self):
        """Meta's last update in the last 24 hours shows the next edit time without our own history."""
        doc = self._make_template_without_hooks(template_name="test_tmpl_edit_meta_time")
        doc.meta_last_updated_on = add_to_date(now_datetime(), hours=-2)

        edit_status = doc.get_meta_edit_status()
        self.assertEqual(edit_status.color, "orange")
        self.assertEqual(edit_status.next_allowed, add_to_date(doc.meta_last_updated_on, hours=24))

    @patch("frappe.model.document.Document.get_password", return_value="mock_token")
    @patch("frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates.make_request")
    def test_fetch_stores_meta_last_updated(self, mock_get, mock_get_password):
        """Sync from Meta asks for and stores Meta's last update time in system time."""
        doc = self._make_template_without_hooks(template_name="test_tmpl_fetch_meta_time")
        mock_get.return_value = {
            "data": [
                {
                    "name": doc.actual_name,
                    "status": "APPROVED",
                    "language": "en",
                    "category": "UTILITY",
                    "id": doc.id,
                    "last_updated_time": "2026-09-05T04:51:55+0000",
                    "components": [{"type": "BODY", "text": "Synced body"}],
                }
            ]
        }

        from frappe_whatsapp.frappe_whatsapp.doctype.whatsapp_templates.whatsapp_templates import fetch
        fetch()

        self.assertIn("last_updated_time", mock_get.call_args.kwargs["params"]["fields"])
        doc.reload()
        expected = convert_utc_to_system_timezone(get_datetime("2026-09-05 04:51:55")).replace(tzinfo=None)
        self.assertEqual(get_datetime(doc.meta_last_updated_on), expected)

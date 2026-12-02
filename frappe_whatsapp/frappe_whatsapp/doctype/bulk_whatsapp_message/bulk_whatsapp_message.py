# Bulk WhatsApp Messaging for Frappe WhatsApp
# bulk_whatsapp_messaging.py

import frappe
from frappe import _
import json
from frappe.utils import cint, get_datetime, now
from frappe.model.document import Document
from frappe.model.naming import make_autoname

from frappe_whatsapp.utils import build_mpm_action

# Add these files to your frappe_whatsapp app

# 1. First, create a new DocType for Bulk WhatsApp Messaging
# Save this as a Python file in your app's folder: 
# frappe_whatsapp/frappe_whatsapp/doctype/bulk_whatsapp_message/bulk_whatsapp_message.py

class BulkWhatsAppMessage(Document):
    def autoname(self):
        self.name = make_autoname("BULK-WA-.YYYY.-.#####")
    
    def validate(self):
        # self.validate_message()
        self.validate_recipients()
        self.validate_scheduled_time()

    def validate_scheduled_time(self):
        if self.scheduled_time and get_datetime(self.scheduled_time) <= get_datetime(now()):
            frappe.throw(_("Scheduled time must be in the future"))
    
    def validate_message(self):
        if not self.message_content:
            frappe.throw(_("Message content is required"))
    
    def validate_recipients(self):
        if not self.recipients and not self.recipient_list:
            frappe.throw(_("At least one recipient or a recipient list is required"))
        
        # If recipient list is provided, count recipients
        if self.recipient_type == 'Recipient List' and self.recipient_list:
            recipient_count = frappe.db.count("WhatsApp Recipient", {"parent": self.recipient_list})
            if recipient_count == 0:
                frappe.throw(_("Selected recipient list has no recipients"))
            self.recipient_count = recipient_count
        # If individual recipients are provided
        elif self.recipients:
            self.recipient_count = len(self.recipients)
    
    def on_submit(self):
        if self.scheduled_time and get_datetime(self.scheduled_time) > get_datetime(now()):
            self.db_set("status", "Scheduled")
        else:
            self.db_set("status", "Queued")
            self.queue_messages()
    
    def get_recipients(self):
        """Return the recipients for this campaign (from the list or the grid)."""
        if self.recipient_type == 'Recipient List' and self.recipient_list:
            return frappe.get_all(
                "WhatsApp Recipient",
                filters={"parent": self.recipient_list},
                fields=["mobile_number", "name", "recipient_name", "recipient_data"]
            )
        return self.recipients

    def queue_messages(self):
        """Enqueue a create_single_message job for each recipient without one yet.

        Idempotent and resumable: a recipient that already has a WhatsApp Message
        row for this campaign is skipped. So if a previous run died partway (e.g.
        redis was briefly unavailable, leaving the campaign Queued with only some
        recipients dispatched), re-running this — e.g. via Retry Failed Messages —
        enqueues only the missing recipients and never resends the ones already
        dispatched. The WhatsApp Message row is the durable per-recipient progress
        marker (Copilot review).
        """
        already_dispatched = set(frappe.get_all(
            "WhatsApp Message",
            filters={"bulk_message_reference": self.name},
            pluck="to",
        ))

        for recipient in self.get_recipients():
            if recipient.get("mobile_number") in already_dispatched:
                continue
            frappe.enqueue_doc(
                self.doctype, self.name,
                "create_single_message",
                "long", 4000,
                recipient=recipient
            )

    def create_single_message(self, recipient):
        """Create a single message in the queue.

        Idempotent: if a message already exists for this recipient on this
        campaign, do nothing. A create_single_message job can legitimately be
        enqueued more than once (a resumed or retried campaign), and this guard
        stops the same recipient being messaged twice (Copilot review).
        """
        to_number = recipient.get("mobile_number")
        if to_number and frappe.db.exists("WhatsApp Message", {
            "bulk_message_reference": self.name,
            "to": to_number,
        }):
            return

        # message_content = self.message_content

        # Replace variables in the message if any
        self.status == "In Progress"
        if recipient.get("recipient_data"):
            try:
                variables = json.loads(recipient.get("recipient_data", "{}"))
                # for var_name, var_value in variables.items():
                #     message_content = message_content.replace(f"{{{{{var_name}}}}}", str(var_value))
            except Exception as e:
                frappe.log_error(f"Error parsing recipient data: {str(e)}", "WhatsApp Bulk Messaging")
        
        # Create WhatsApp message
        wa_message = frappe.new_doc("WhatsApp Message")
        # wa_message.from_number = self.from_number
        wa_message.to = recipient.get("mobile_number")
        wa_message.message_type = "Text"
        # wa_message.message = message_content
        wa_message.flags.custom_ref_doc = json.loads(recipient.get("recipient_data", "{}"))
        wa_message.bulk_message_reference = self.name
        if self.whatsapp_account:
            wa_message.whatsapp_account = self.whatsapp_account
        
        # If template is being used
        if self.use_template:
            wa_message.template = self.template
            wa_message.message_type = 'Template'
            wa_message.use_template = self.use_template
            # Handle template variables if needed

            # handle MPM action JSON if product IDs and catalog ID are provided
            mpm_action = self.get_mpm_action_json()
            if mpm_action:
                # We store the action JSON so the outgoing API call can find it
                wa_message.product_catalog_json = json.dumps(mpm_action)

            if recipient.get("recipient_data") and self.variable_type=='Unique':
                wa_message.body_param = recipient.get("recipient_data")
            elif self.template_variables and self.variable_type=='Common':
                wa_message.body_param = self.template_variables
            if self.attach:
                wa_message.attach = self.attach
        
        # Set status to queued
        wa_message.status = "Queued"
        try:
            wa_message.insert(ignore_permissions=True)
        except Exception:
            self.db_set("status", "Partially Failed")
        # Update message count
        self.db_set("sent_count", cint(self.sent_count) + 1)
        if self.recipient_count == self.sent_count:
            self.db_set("status", "Completed")

    def retry_failed(self):
        """Resume incomplete recipients and re-send failed messages.

        Two things can leave a campaign incomplete:
          1. Recipients that never got a message row — stranded by a failed or
             partial enqueue (e.g. redis was down). queue_messages() is
             idempotent, so calling it here dispatches only those missing
             recipients, without touching the ones already sent.
          2. Existing Failed rows. The original send lives in
             WhatsAppMessage.before_insert, which only fires on first creation,
             so for an existing Failed row we call send_outgoing() explicitly —
             queued on the "long" worker the same way queue_messages does, so
             large batches don't block the request.
        """
        # 1) Resume any recipients that were never dispatched.
        self.queue_messages()

        # 2) Re-send existing Failed rows.
        failed_messages = frappe.get_all(
            "WhatsApp Message",
            filters={
                "bulk_message_reference": self.name,
                "status": "Failed"
            },
            fields=["name"]
        )

        for msg in failed_messages:
            frappe.enqueue_doc(
                self.doctype, self.name,
                "resend_single_message",
                "long", 4000,
                message_name=msg.name,
            )

        frappe.msgprint(
            _("{0} failed message(s) requeued; any undispatched recipients were also re-queued.").format(
                len(failed_messages)
            )
        )

    def resend_single_message(self, message_name):
        """Worker entry: re-send a single failed WhatsApp Message."""
        message_doc = frappe.get_doc("WhatsApp Message", message_name)
        # Clear the prior message_id so the template send path (which gates
        # on `not self.message_id`) runs again.
        message_doc.message_id = None
        message_doc.status = "Queued"
        message_doc.db_update()
        try:
            message_doc.send_outgoing()
            message_doc.status = "Success"
            message_doc.db_update()
        except Exception:
            message_doc.status = "Failed"
            message_doc.db_update()
            frappe.log_error(
                title=f"WhatsApp bulk retry failed: {message_doc.name}"
            )
        
    def get_progress(self):
        """Get sending progress for this bulk message"""
        total = self.recipient_count
        sent = frappe.db.count("WhatsApp Message", {
            "bulk_message_reference": self.name,
            "status": ["in", ["sent","delivered", "Success", "read"]]
        })
        failed = frappe.db.count("WhatsApp Message", {
            "bulk_message_reference": self.name,
            "status": "Failed"
        })
        queued = frappe.db.count("WhatsApp Message", {
            "bulk_message_reference": self.name,
            "status": "Queued"
        })
        
        return {
            "total": total,
            "sent": sent,
            "failed": failed,
            "queued": queued,
            "percent": (sent / total * 100) if total else 0
        }

    def get_mpm_action_json(self):
        """Constructs the Meta MPM 'action' JSON (shared builder with the single
        send path so the shape can't diverge). This bulk's own fields are an
        explicit override; when empty, fall back to the template's MPM button
        config (the canonical source)."""
        if not self.whatsapp_account:
            return None

        thumb = self.thumbnail_product_retailer_id
        product_ids = self.product_ids
        header = self.mpm_header
        if (not thumb or not product_ids or not header) and self.use_template and self.template:
            tmpl = frappe.get_doc("WhatsApp Templates", self.template)
            mpm_btn = next(
                (b for b in (tmpl.buttons or []) if b.button_type == "Multi-Product Message"), None
            )
            if mpm_btn:
                thumb = thumb or mpm_btn.thumbnail_product_retailer_id
                product_ids = product_ids or mpm_btn.product_ids
                header = header or mpm_btn.mpm_header

        if not thumb or not product_ids:
            return None

        if len({p.strip() for p in product_ids.split(",") if p.strip()}) > 30:
            frappe.msgprint(_("Note: Only the first 30 products were included due to WhatsApp limitations."),
                            indicator="orange")
        return build_mpm_action(thumb, product_ids, header)

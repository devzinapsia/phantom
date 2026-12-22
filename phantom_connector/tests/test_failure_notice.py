from unittest.mock import patch

from odoo.tests import TransactionCase, new_test_user, tagged
from odoo.tools import mute_logger

from odoo.addons.phantom_connector.models.phantom_api_client import PhantomAPIError


@tagged("post_install", "-at_install")
class TestFailureNotice(TransactionCase):

    def test_failed_automatic_import_notifies_managers(self):
        """The notice is sent, and the next companies are still imported."""
        manager = new_test_user(self.env, "phantom_admin", groups="phantom_connector.group_phantom_manager")
        companies = self.env.company | self.env["res.company"].create({"name": "Second company"})
        companies.write({
            "phantom_enabled": True,
            "phantom_processing_mode": "automatic",
            "phantom_timezone": "America/Argentina/Buenos_Aires",
            "phantom_read_hour": 0.0,
            "phantom_last_read_date": False,
        })
        with (
            patch.object(type(self.env.company), "_phantom_import_one", side_effect=PhantomAPIError("no answer")),
            patch.object(type(self.env["mail.thread"]), "message_notify") as notify,
            mute_logger("odoo.addons.phantom_connector.models.res_company"),
        ):
            companies._cron_phantom_import()
        self.assertEqual(notify.call_count, len(companies))
        self.assertIn(manager.partner_id.id, notify.call_args.kwargs["partner_ids"])
        self.assertIn("no answer", notify.call_args.kwargs["body"])

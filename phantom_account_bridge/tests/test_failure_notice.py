from unittest.mock import patch

from odoo.tests import TransactionCase, new_test_user, tagged


@tagged("post_install", "-at_install")
class TestFailureNotice(TransactionCase):

    def test_failed_automatic_creation_notifies_managers(self):
        manager = new_test_user(self.env, "phantom_admin", groups="phantom_connector.group_phantom_manager")
        with patch.object(type(self.env["mail.thread"]), "message_notify") as notify:
            self.env.company._phantom_notify_creation_failure(ValueError("no journal"))
        notify.assert_called_once()
        self.assertIn(manager.partner_id.id, notify.call_args.kwargs["partner_ids"])
        self.assertIn("no journal", notify.call_args.kwargs["body"])

from unittest.mock import patch

from odoo import fields
from odoo.tests import HttpCase, TransactionCase, new_test_user, tagged
from odoo.tools import mute_logger

from odoo.addons.phantom_connector.models.phantom_api_client import PhantomAPIError

# Runs a scenario in the page: until() waits for a condition, and any error
# is reported as a failure of the test.
BROWSER_CODE = """
(async () => {
    const until = async (check, what) => {
        for (let attempt = 0; attempt < 200; attempt++) {
            const result = check();
            if (result) {
                return result;
            }
            await new Promise((resolve) => setTimeout(resolve, 50));
        }
        throw new Error("Timeout: " + what);
    };
    const byText = (selector, text) =>
        [...document.querySelectorAll(selector)].find((el) => el.textContent.includes(text));
    try {
        %s
        console.log("test successful");
    } catch (error) {
        console.error("Dashboard scenario failed: " + error.message);
    }
})();
"""


@tagged("post_install", "-at_install")
class TestOdoo20(TransactionCase):

    def test_views_load(self):
        views = self.env["ir.ui.view"].browse(self.env["ir.model.data"].search([
            ("module", "=", "phantom_connector"), ("model", "=", "ir.ui.view"),
        ]).mapped("res_id"))
        self.assertTrue(views)
        for view in views:
            root = view.inherit_id or view
            self.env[view.model].get_view(root.id, root.type)

    def test_access_rights(self):
        user = new_test_user(self.env, "phantom_reader", groups="phantom_connector.group_phantom_user")
        manager = new_test_user(self.env, "phantom_admin", groups="phantom_connector.group_phantom_manager")
        employee = new_test_user(self.env, "phantom_none", groups="base.group_user")
        for model in ("phantom.invoice", "phantom.receipt", "phantom.invoice.line"):
            records = self.env[model]
            for operation in ("read", "write", "create", "unlink"):
                self.assertTrue(records.with_user(manager).has_access(operation))
                self.assertEqual(records.with_user(user).has_access(operation), operation == "read")
                self.assertFalse(records.with_user(employee).has_access(operation))
        wizard = self.env["phantom.settings.wizard"]
        self.assertTrue(wizard.with_user(manager).has_access("create"))
        self.assertFalse(wizard.with_user(user).has_access("create"))

    def test_failed_automatic_import_notifies_managers(self):
        manager = new_test_user(self.env, "phantom_admin", groups="phantom_connector.group_phantom_manager")
        self.env.company.write({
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
            self.env["res.company"]._cron_phantom_import()
        notify.assert_called_once()
        self.assertIn(manager.partner_id.id, notify.call_args.kwargs["partner_ids"])
        self.assertIn("no answer", notify.call_args.kwargs["body"])


@tagged("post_install", "-at_install")
class TestDashboardScreen(HttpCase):

    def test_dashboard(self):
        user = new_test_user(self.env, "phantom_reader", groups="phantom_connector.group_phantom_user")
        if "color_scheme" in user._fields:  # Enterprise only
            user.res_users_settings_id.color_scheme = "light"
        self.env["phantom.invoice"].create({
            "phantom_idt": "WEB-1",
            "comp_number": "77",
            "invoice_date": fields.Date.context_today(self.env.user),
            "amount_total": 1234.0,
            "state": "error",
        })
        scenario = """
        const card = await until(() => byText(".o_phantom_dashboard .card", "Invoices with errors"), "card");
        if (!byText(".o_phantom_dashboard", "1,234")) {
            throw new Error("the amount of the month is missing");
        }
        await until(() => byText("button", "Import now"), "import button");
        card.click();
        await until(() => byText(".o_list_view .o_data_row", "00000077") || byText(".o_list_view .o_data_row", "77"), "list");
        """
        self.browser_js(
            "/odoo/action-phantom_connector.phantom_dashboard_client_action",
            BROWSER_CODE % scenario,
            ready="!!document.querySelector('.o_phantom_dashboard')",
            login="phantom_reader",
        )

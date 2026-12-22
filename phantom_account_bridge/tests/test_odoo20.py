from odoo.tests import HttpCase, TransactionCase, new_test_user, tagged

from odoo.addons.phantom_connector.tests.test_odoo20 import BROWSER_CODE


@tagged("post_install", "-at_install")
class TestOdoo20(TransactionCase):

    def test_views_load(self):
        views = self.env["ir.ui.view"].browse(self.env["ir.model.data"].search([
            ("module", "=", "phantom_account_bridge"), ("model", "=", "ir.ui.view"),
        ]).mapped("res_id"))
        self.assertTrue(views)
        for view in views:
            root = view.inherit_id or view
            self.env[view.model].get_view(root.id, root.type)


@tagged("post_install", "-at_install")
class TestProcessButton(HttpCase):

    def test_process_now(self):
        user = new_test_user(self.env, "phantom_reader", groups="phantom_connector.group_phantom_user")
        if "color_scheme" in user._fields:  # Enterprise only
            user.res_users_settings_id.color_scheme = "light"
        self.env.company.phantom_enabled = True
        scenario = """
        const button = await until(() => byText("button", "Process now"), "process button");
        button.click();
        await until(() => byText(".o_notification", "Phantom document creation finished"), "notification");
        await until(() => !document.querySelector(".o_phantom_dashboard .progress"), "progress bar removed");
        """
        self.browser_js(
            "/odoo/action-phantom_connector.phantom_dashboard_client_action",
            BROWSER_CODE % scenario,
            ready="!!document.querySelector('.o_phantom_dashboard')",
            login="phantom_reader",
        )

import time
from datetime import date
from unittest.mock import patch

from markupsafe import Markup

from odoo import Command, fields
from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.exceptions import AccessError
from odoo.tests import new_test_user
from odoo.tools import mute_logger

SAMPLE_INVOICE_ROW = {
    "Tipo": "Factura",
    "Tipo_Comp": "A",
    "P_venta": "0001",
    "Nro_Comp": "00000123",
    "Fecha": "2026-09-01",
    "Fecha_Transaccion": "2026-09-01 10:00:00",
    "IDA": "555",
    "RS": "Acme SA",
    "Doc_Tipo": "80",
    "Documento": "30714295698",
    "Dirección": "Calle Falsa 123",
    "Ciudad": "CABA",
    "Moneda": "PES",
    "Cotización": 1.0,
    "Detalle": "1, Internet 20MB, 1000.00,21.00,1210.00;",
    "Importe_Neto": 1000.00,
    "Importe_IVA": 210.00,
    "Importe_Total": 1210.00,
    "Primer_Vto": "2026-09-15",
    "Segundo_Vto": "2026-09-30",
    "Comp_Asociado": "",
    "Suc_ID": "0",
    "CAE": "86349888860306",
    "CAE_Vto": "2026-09-11",
}

SAMPLE_RECEIPT_ROW = {
    "Nro_Comp": "REC-0001",
    "Fecha": "2026-09-01",
    "Fecha_Transaccion": "2026-09-01 11:00:00",
    "IDA": "555",
    "RS": "Acme SA",
    "Doc_Tipo": "80",
    "Documento": "30714295698",
    "Dirección": "Calle Falsa 123",
    "Ciudad": "CABA",
    "Moneda": "PES",
    "Cotización": 1.0,
    "Detalle": "",
    "Importe_Total": 1210.00,
    "Medio_Pago": "Transferencia",
    "Referencia": "REF-1",
    "Suc_ID": "0",
}


class TestPhantomAccountBridge(AccountTestInvoicingCommon):

    @classmethod
    @AccountTestInvoicingCommon.setup_chart_template("ar_ri")
    def setUpClass(cls):
        super().setUpClass()

        # The default test company's chart of accounts is not Argentine, and
        # AccountTestInvoicingCommon.setUpClass() never applies
        # cls.chart_template to it (that only happens for companies created
        # via cls._create_company(), same as l10n_ar's own test suite does
        # for its secondary companies) -- so a dedicated AR company is
        # created here instead of reusing cls.company_data['company'].
        cls.company = cls._create_company(
            name="Phantom AR Test Co",
            country_id=cls.env.ref("base.ar").id,
        )
        cls.env.user.write({
            "company_ids": [Command.link(cls.company.id)],
            "company_id": cls.company.id,
            "group_ids": [Command.link(cls.env.ref("phantom_connector.group_phantom_manager").id)],
        })
        cls.env = cls.env(context=dict(cls.env.context, allowed_company_ids=[cls.company.id]))
        cls.company_data = cls.collect_company_accounting_data(cls.company)

        cls.company.write({
            "l10n_ar_afip_start_date": time.strftime("%Y-01-01"),
        })
        cls.company.partner_id.write({
            "vat": "30111111118",
            "country_id": cls.env.ref("base.ar").id,
        })
        cls.sale_journal = cls.company_data["default_journal_sale"]
        cls.receipt_journal = cls.company_data["default_journal_bank"]
        cls.classification = cls.env["account.move.classification"].create({
            "name": "Phantom",
        })
        # sudo(): phantom_password is restricted to group_phantom_manager,
        # which this test's default company-admin user isn't a member of.
        cls.company.sudo().write({
            "phantom_enabled": True,
            "phantom_url": "http://phantom.example/api",
            "phantom_user": "api_user",
            "phantom_password": "api_pass",
            "phantom_sales_journal_id": cls.sale_journal.id,
            "phantom_receipt_journal_id": cls.receipt_journal.id,
            "phantom_default_product_id": cls.product.id,
            "phantom_classification_id": cls.classification.id,
        })

    def _create_invoice_staging(self, **overrides):
        row = dict(SAMPLE_INVOICE_ROW, **overrides)
        row.setdefault("IDT", row["Nro_Comp"])
        self.env["phantom.invoice"]._phantom_upsert([row], self.company)
        return self.env["phantom.invoice"].search([("phantom_idt", "=", row["IDT"])])

    def _create_receipt_staging(self, **overrides):
        row = dict(SAMPLE_RECEIPT_ROW, **overrides)
        row.setdefault("IDT", row["Nro_Comp"])
        self.env["phantom.receipt"]._phantom_upsert([row], self.company)
        return self.env["phantom.receipt"].search([("phantom_idt", "=", row["IDT"])])

    def _mock_message_notify(self):
        # patch.object on the *runtime* class (type(self.env["mail.thread"])),
        # not a static "odoo.addons.mail.models.mail_thread.MailThread"
        # import path -- Odoo composes a fresh class per model at registry
        # build time, so patching the raw imported class silently misses
        # the one actually used by self.env["mail.thread"].
        return patch.object(type(self.env["mail.thread"]), "message_notify")

    def test_invoice_creates_account_move(self):
        staging = self._create_invoice_staging(IDT="I1", Nro_Comp="00000123")
        self.company._phantom_create_one()
        staging.invalidate_recordset()

        self.assertEqual(staging.state, "processed")
        move = staging.account_move_id
        self.assertTrue(move)
        self.assertEqual(move.move_type, "out_invoice")
        self.assertEqual(move.state, "posted")
        self.assertEqual(move.partner_id.vat, "30714295698")
        self.assertEqual(move.classification_id, self.classification)
        self.assertAlmostEqual(move.amount_untaxed, 1000.00)
        self.assertAlmostEqual(move.amount_tax, 210.00)
        # Letter "A" -> CUIT + Responsable Inscripto.
        self.assertEqual(move.partner_id.l10n_ar_afip_code, "80")
        self.assertEqual(
            move.partner_id.l10n_ar_afip_responsibility_type_id, self.env.ref("l10n_ar.res_IVARI")
        )
        self.assertEqual(move.partner_id.state_id, self.env.ref("base.state_ar_b"))
        self.assertEqual(move.partner_id.country_id, self.env.ref("base.ar"))
        self.assertIn("555", move.partner_id.comment or "")
        # CAE, already obtained by Phantom from AFIP, recorded as-is.
        self.assertEqual(move.l10n_ar_afip_auth_code, "86349888860306")
        self.assertEqual(move.l10n_ar_afip_auth_code_due, date(2026, 9, 11))
        self.assertEqual(move.l10n_ar_afip_auth_mode, "CAE")

    def test_letter_b_sets_consumidor_final_and_dni(self):
        staging = self._create_invoice_staging(
            IDT="I9", Nro_Comp="00000131", Tipo_Comp="B", Doc_Tipo="96", Documento="12345678",
        )
        self.company._phantom_create_one()
        staging.invalidate_recordset()

        partner = staging.account_move_id.partner_id
        self.assertEqual(partner.l10n_ar_afip_code, "96")
        self.assertEqual(partner.l10n_ar_afip_responsibility_type_id, self.env.ref("l10n_ar.res_CF"))
        self.assertEqual(partner.l10n_ar_afip_id_value, "12345678")

    def test_missing_cae_leaves_afip_fields_empty(self):
        staging = self._create_invoice_staging(
            IDT="I14", Nro_Comp="00000136", CAE="", CAE_Vto="",
        )
        self.company._phantom_create_one()
        staging.invalidate_recordset()

        move = staging.account_move_id
        self.assertFalse(move.l10n_ar_afip_auth_code)
        self.assertFalse(move.l10n_ar_afip_auth_mode)

    def test_customer_matched_by_phantom_id_in_notes(self):
        staging1 = self._create_invoice_staging(IDT="I10", Nro_Comp="00000132")
        self.company._phantom_create_one()
        staging1.invalidate_recordset()
        partner = staging1.account_move_id.partner_id

        # Same Phantom customer (IDA "555", unchanged), but a different
        # document this time -- must still match the existing partner via
        # the Phantom ID note, not create a duplicate.
        staging2 = self._create_invoice_staging(
            IDT="I11", Nro_Comp="00000133", Documento="99999999999",
        )
        self.company._phantom_create_one()
        staging2.invalidate_recordset()

        self.assertEqual(staging2.account_move_id.partner_id, partner)

    def test_customer_matched_by_name_fallback(self):
        staging1 = self._create_invoice_staging(IDT="I12", Nro_Comp="00000134")
        self.company._phantom_create_one()
        staging1.invalidate_recordset()
        partner = staging1.account_move_id.partner_id

        # Different Phantom customer ID and document, but the same name
        # ("Acme SA", unchanged) -- must still match by name as a last
        # resort.
        staging2 = self._create_invoice_staging(
            IDT="I13", Nro_Comp="00000135", IDA="999", Documento="11111111111",
        )
        self.company._phantom_create_one()
        staging2.invalidate_recordset()

        self.assertEqual(staging2.account_move_id.partner_id, partner)

    def test_new_customer_created_and_reused_without_overwrite(self):
        staging1 = self._create_invoice_staging(IDT="I2", Nro_Comp="00000124")
        self.company._phantom_create_one()
        staging1.invalidate_recordset()
        partner = staging1.account_move_id.partner_id

        # Simulate a manual edit in Odoo that a later import must not undo.
        partner.write({"phone": "+54 111 000 0000"})

        staging2 = self._create_invoice_staging(
            IDT="I3", Nro_Comp="00000125", RS="Acme SA (renamed in Phantom)"
        )
        self.company._phantom_create_one()
        staging2.invalidate_recordset()

        self.assertEqual(staging2.account_move_id.partner_id, partner)
        self.assertEqual(partner.phone, "+54 111 000 0000")
        self.assertEqual(partner.name, "Acme SA")

    def test_receipt_creates_account_payment(self):
        staging = self._create_receipt_staging(IDT="R1", Nro_Comp="REC-0010")
        self.company._phantom_create_one()
        staging.invalidate_recordset()

        self.assertEqual(staging.state, "processed")
        payment = staging.account_payment_id
        self.assertTrue(payment)
        self.assertEqual(payment.move_id.state, "posted")
        self.assertAlmostEqual(payment.amount, 1210.00)

    def test_reconcile_invoice_with_already_processed_receipt(self):
        self._create_receipt_staging(IDT="R2", Nro_Comp="REC-0020")
        self.company._phantom_create_one()

        invoice_staging = self._create_invoice_staging(
            IDT="I4", Nro_Comp="00000126", Comp_Asociado="REC-0020"
        )
        self.company._phantom_create_one()
        invoice_staging.invalidate_recordset()

        self.assertFalse(invoice_staging.pending_reconciliation)
        receivable_line = invoice_staging.account_move_id.line_ids.filtered(
            lambda l: l.account_id.account_type == "asset_receivable"
        )
        self.assertTrue(receivable_line.reconciled)

    def test_invoice_with_not_yet_processed_receipt_marks_pending(self):
        invoice_staging = self._create_invoice_staging(
            IDT="I5", Nro_Comp="00000127", Comp_Asociado="REC-0030"
        )
        self.company._phantom_create_one()
        invoice_staging.invalidate_recordset()

        self.assertEqual(invoice_staging.state, "processed")
        self.assertTrue(invoice_staging.pending_reconciliation)

        self._create_receipt_staging(IDT="R3", Nro_Comp="REC-0030")
        self.company._phantom_create_one()
        invoice_staging.invalidate_recordset()

        self.assertFalse(invoice_staging.pending_reconciliation)
        receivable_line = invoice_staging.account_move_id.line_ids.filtered(
            lambda l: l.account_id.account_type == "asset_receivable"
        )
        self.assertTrue(receivable_line.reconciled)

    def test_receipt_without_invoice_left_unreconciled(self):
        staging = self._create_receipt_staging(IDT="R4", Nro_Comp="REC-0040")
        self.company._phantom_create_one()
        staging.invalidate_recordset()

        self.assertEqual(staging.state, "processed")
        receivable_line = staging.account_payment_id.move_id.line_ids.filtered(
            lambda l: l.account_id.account_type == "asset_receivable"
        )
        self.assertFalse(receivable_line.reconciled)

    @mute_logger("odoo.addons.phantom_account_bridge.models.res_company")
    def test_error_on_one_record_does_not_block_batch(self):
        bad = self._create_invoice_staging(IDT="I6", Nro_Comp="00000128", Tipo="Unknown")
        good = self._create_invoice_staging(IDT="I7", Nro_Comp="00000129")
        self.company._phantom_create_one()
        bad.invalidate_recordset()
        good.invalidate_recordset()

        self.assertEqual(bad.state, "error")
        self.assertTrue(bad.error_message)
        self.assertEqual(good.state, "processed")

    def test_smart_buttons_link_to_correct_document(self):
        staging = self._create_invoice_staging(IDT="I8", Nro_Comp="00000130")
        self.company._phantom_create_one()
        staging.invalidate_recordset()

        invoice_action = staging.action_view_account_move()
        self.assertEqual(invoice_action["res_id"], staging.account_move_id.id)

        move_action = staging.account_move_id.action_view_phantom_invoice()
        self.assertEqual(move_action["res_id"], staging.id)

    def test_group_phantom_user_can_trigger_create(self):
        """group_phantom_user has none of the real accounting/partner
        create rights _phantom_create_one actually needs, but can still
        trigger it via action_phantom_create() -- gated by an explicit
        group check rather than by direct ACLs, same pattern as
        action_phantom_import in phantom_connector.
        """
        staging = self._create_invoice_staging(IDT="I15", Nro_Comp="00000137")
        user = self.env["res.users"].with_context(no_reset_password=True).create({
            "name": "Phantom User",
            "login": "phantom_user_create_test",
            "email": "phantom_user_create_test@example.com",
            "company_ids": [Command.link(self.company.id)],
            "company_id": self.company.id,
            "group_ids": [Command.link(self.env.ref("phantom_connector.group_phantom_user").id)],
        })
        self.company.with_user(user).action_phantom_create()
        staging.invalidate_recordset()

        self.assertEqual(staging.state, "processed")
        self.assertTrue(staging.account_move_id)

    def test_user_without_phantom_group_cannot_trigger_create(self):
        user = self.env["res.users"].with_context(no_reset_password=True).create({
            "name": "No Phantom Access",
            "login": "no_phantom_access_create_test",
            "email": "no_phantom_access_create_test@example.com",
        })
        with self.assertRaises(AccessError):
            self.company.with_user(user).action_phantom_create()

    def test_batch_create_processes_in_chunks(self):
        stagings = [
            self._create_invoice_staging(IDT=f"I{100 + i}", Nro_Comp=f"0000013{8 + i}")
            for i in range(3)
        ]

        result = self.company.action_phantom_create_batch(batch_size=2)
        self.assertEqual(result["processed"], 2)
        self.assertEqual(result["remaining"], 1)
        self.assertFalse(result["done"])
        for staging in stagings:
            staging.invalidate_recordset()
        self.assertEqual(sum(1 for s in stagings if s.state == "processed"), 2)

        result = self.company.action_phantom_create_batch(batch_size=2)
        self.assertEqual(result["processed"], 1)
        self.assertEqual(result["remaining"], 0)
        self.assertTrue(result["done"])
        for staging in stagings:
            staging.invalidate_recordset()
        self.assertTrue(all(s.state == "processed" for s in stagings))

    @mute_logger("odoo.addons.phantom_account_bridge.models.res_company")
    def test_batch_create_skips_permanently_broken_record_instead_of_looping(self):
        """A record that fails again on retry stays in "error" -- still
        "retryable" per _RETRYABLE_STATES -- so without an id cursor the
        next batch call (same state-only search) would just re-select the
        same permanently-broken record forever, making zero progress
        (this is exactly what happened in production: "Process now" hung
        for minutes with the progress bar stuck at 0/0). The id cursor
        (last_invoice_id/last_receipt_id, threaded the same way as the
        *_processed/*_error counts) guarantees every record is attempted
        at most once per run, so the loop always terminates in a bounded
        number of calls regardless of how many records never succeed.
        """
        broken = self._create_invoice_staging(IDT="I200", Nro_Comp="00000200", Tipo="Unknown")
        good = self._create_invoice_staging(IDT="I201", Nro_Comp="00000201")

        result = self.company.action_phantom_create_batch(batch_size=1)
        self.assertEqual(result["processed"], 1)
        self.assertFalse(result["done"])
        broken.invalidate_recordset()
        self.assertEqual(broken.state, "error")

        # Without threading last_invoice_id back in, this second call would
        # re-select the same still-"error" broken record and make no
        # progress -- confirms the cursor, not luck, is what advances past it.
        result = self.company.action_phantom_create_batch(
            batch_size=1, last_invoice_id=result["last_invoice_id"],
        )
        self.assertEqual(result["processed"], 1)
        self.assertTrue(result["done"])
        good.invalidate_recordset()
        broken.invalidate_recordset()
        self.assertEqual(good.state, "processed")
        self.assertEqual(broken.state, "error")
        self.assertTrue(self.company.phantom_last_creation_date)

    def test_invoice_sets_afip_service_period(self):
        """Service period (first/last day of the invoice's own month) is
        set before create(), avoiding ARCA's "Debe completar el período
        correspondiente a la facturación de servicios" error -- l10n_ar's
        own auto-fill for this (account.move._set_afip_service_dates())
        only runs after action_post()'s own super() call, too late to
        avoid a validation that happens earlier in the MRO.
        """
        staging = self._create_invoice_staging(IDT="I18", Nro_Comp="00000140")
        self.company._phantom_create_one()
        staging.invalidate_recordset()

        move = staging.account_move_id
        self.assertEqual(move.l10n_ar_afip_service_start, date(2026, 9, 1))
        self.assertEqual(move.l10n_ar_afip_service_end, date(2026, 9, 30))

    @mute_logger("odoo.addons.phantom_account_bridge.models.res_company")
    def test_error_record_is_retried_on_next_run(self):
        bad = self._create_invoice_staging(IDT="I17", Nro_Comp="00000139", Tipo="Unknown")
        self.company._phantom_create_one()
        bad.invalidate_recordset()
        self.assertEqual(bad.state, "error")

        # Simulate the underlying issue being fixed (e.g. a bad Tipo, or --
        # what actually happened in production -- a missing AFIP service
        # period, now handled automatically).
        bad.doc_type = "Factura"
        self.company._phantom_create_one()
        bad.invalidate_recordset()

        self.assertEqual(bad.state, "processed")
        self.assertTrue(bad.account_move_id)

    def test_notification_summary_sent_on_success(self):
        responsible = self.env["res.users"].with_context(no_reset_password=True).create({
            "name": "Phantom Responsible",
            "login": "phantom_responsible_test",
            "email": "phantom_responsible_test@example.com",
        })
        self.company.sudo().phantom_notify_user_ids = [Command.link(responsible.id)]
        self._create_invoice_staging(IDT="I19", Nro_Comp="00000141")

        with self._mock_message_notify() as mock_notify:
            self.company._phantom_create_one()

        mock_notify.assert_called_once()
        kwargs = mock_notify.call_args.kwargs
        self.assertIn(responsible.partner_id.id, kwargs["partner_ids"])
        self.assertIn("successfully", kwargs["subject"])
        self.assertIn("Invoices processed: 1", kwargs["body"])
        # Must be real markup, not a plain str -- otherwise the <br/> tags
        # show up as literal text in the sent email instead of line
        # breaks (reported in production, 2026-10-07).
        self.assertIsInstance(kwargs["body"], Markup)
        self.assertIn("<br/>", kwargs["body"])

    @mute_logger("odoo.addons.phantom_account_bridge.models.res_company")
    def test_notification_summary_reports_errors(self):
        responsible = self.env["res.users"].with_context(no_reset_password=True).create({
            "name": "Phantom Responsible 2",
            "login": "phantom_responsible_test_2",
            "email": "phantom_responsible_test_2@example.com",
        })
        self.company.sudo().phantom_notify_user_ids = [Command.link(responsible.id)]
        self._create_invoice_staging(IDT="I21", Nro_Comp="00000143", Tipo="Unknown")

        with self._mock_message_notify() as mock_notify:
            self.company._phantom_create_one()

        mock_notify.assert_called_once()
        kwargs = mock_notify.call_args.kwargs
        self.assertIn("errors", kwargs["subject"])
        self.assertIn("errors: 1", kwargs["body"])

    def test_automatic_cron_emails_creation_summary(self):
        """End-to-end, no mocking: the automatic cron (running as root,
        like the real ir.cron) must leave a queued summary email for the
        responsible users once it finishes, with real <br/> line breaks.
        """
        responsible = self.env["res.users"].with_context(no_reset_password=True).create({
            "name": "Phantom Cron Responsible",
            "login": "phantom_cron_responsible_test",
            "email": "phantom_cron_responsible_test@example.com",
        })
        self.assertEqual(responsible.notification_type, "email")
        self.company.sudo().write({
            "phantom_notify_user_ids": [Command.link(responsible.id)],
            "phantom_processing_mode": "automatic",
            "phantom_timezone": "America/Argentina/Buenos_Aires",
            "phantom_create_hour": 0.0,
            "phantom_last_creation_run_date": False,
        })
        self._create_invoice_staging(IDT="I320", Nro_Comp="00000320")

        self.env["res.company"].sudo()._cron_phantom_create()

        mails = self.env["mail.mail"].sudo().search([
            ("recipient_ids", "in", responsible.partner_id.ids),
            ("subject", "ilike", "Phantom processing finished"),
        ])
        self.assertEqual(len(mails), 1)
        self.assertIn("Invoices processed: 1", mails.body_html)
        self.assertIn("<br", mails.body_html)
        self.assertNotIn("&lt;br", mails.body_html)

    def test_no_notification_without_responsible_users(self):
        self._create_invoice_staging(IDT="I20", Nro_Comp="00000142")
        with self._mock_message_notify() as mock_notify:
            self.company._phantom_create_one()
        mock_notify.assert_not_called()

    def test_invoice_and_receipt_log_creation_trigger_on_chatter(self):
        """Every account.move/account.payment created by Phantom gets a
        chatter note saying so, and whether this run was the automatic
        cron or a manual 'Process now' -- so anyone opening the document
        directly in Odoo (not the Phantom dashboard) can still see where
        it came from.
        """
        invoice_staging = self._create_invoice_staging(IDT="I22", Nro_Comp="00000144")
        receipt_staging = self._create_receipt_staging(IDT="I22", Nro_Comp="REC-0144")
        self.company._phantom_create_one(trigger="automatic")
        invoice_staging.invalidate_recordset()
        receipt_staging.invalidate_recordset()

        move_messages = invoice_staging.account_move_id.message_ids.mapped("body")
        self.assertTrue(any("automatic process" in body for body in move_messages))

        payment_messages = receipt_staging.account_payment_id.message_ids.mapped("body")
        self.assertTrue(any("automatic process" in body for body in payment_messages))

    def test_invoice_logs_manual_trigger_on_chatter(self):
        staging = self._create_invoice_staging(IDT="I23", Nro_Comp="00000145")
        self.company._phantom_create_one(trigger="manual")
        staging.invalidate_recordset()

        move_messages = staging.account_move_id.message_ids.mapped("body")
        self.assertTrue(any("manual process" in body for body in move_messages))

    def test_short_document_padded_to_valid_dni(self):
        """"11111" (5 digits) fails Odoo's DNI validation (needs 7 or 8) --
        right-padded with zeros to 8, not the 10 first suggested, since
        Odoo/AFIP never accept a 10-digit DNI (see stdnum.ar.dni)."""
        staging = self._create_invoice_staging(
            IDT="I300", Nro_Comp="00000300", Tipo_Comp="B", Documento="11111",
        )
        self.company._phantom_create_one()
        staging.invalidate_recordset()

        self.assertEqual(staging.state, "processed")
        partner = staging.account_move_id.partner_id
        self.assertEqual(partner.l10n_ar_afip_code, "96")
        self.assertEqual(partner.l10n_ar_afip_id_value, "11111000")

    def test_long_valid_document_reclassified_as_cuil_by_prefix(self):
        """"27256014020" is a real, valid CUIT/CUIL (11 digits, correct
        checksum) -- prefix "27" is an individuals' prefix, so it's
        relabeled CUIL instead of the DNI the invoice's own letter "B"
        would otherwise force.
        """
        staging = self._create_invoice_staging(
            IDT="I301", Nro_Comp="00000301", Tipo_Comp="B", Documento="27256014020",
        )
        self.company._phantom_create_one()
        staging.invalidate_recordset()

        self.assertEqual(staging.state, "processed")
        partner = staging.account_move_id.partner_id
        self.assertEqual(partner.l10n_ar_afip_code, "86")
        self.assertEqual(partner.l10n_ar_afip_id_value, "27256014020")

    def test_long_valid_document_reclassified_as_cuit_by_prefix(self):
        """Same as above but prefix "30" is a companies' prefix -> CUIT."""
        staging = self._create_invoice_staging(
            IDT="I302", Nro_Comp="00000302", Tipo_Comp="B", Documento="30659414615",
        )
        self.company._phantom_create_one()
        staging.invalidate_recordset()

        partner = staging.account_move_id.partner_id
        self.assertEqual(partner.l10n_ar_afip_code, "80")
        self.assertEqual(partner.vat, "30659414615")

    def test_mid_length_document_falls_back_to_foreign_id(self):
        """9 digits is too long for DNI (max 8) and too short for CUIT/CUIL
        (needs exactly 11) -- can't be corrected into either, so it's
        tagged "ID Extranjera", the only identification type with no
        format validation in l10n_ar.
        """
        staging = self._create_invoice_staging(
            IDT="I303", Nro_Comp="00000303", Tipo_Comp="B", Documento="962889963",
        )
        self.company._phantom_create_one()
        staging.invalidate_recordset()

        self.assertEqual(staging.state, "processed")
        partner = staging.account_move_id.partner_id
        self.assertEqual(partner.l10n_ar_afip_code, "91")
        self.assertEqual(partner.l10n_ar_afip_id_value, "962889963")

    def test_invalid_eleven_digit_document_falls_back_to_blank_dni(self):
        """11 digits but with a prefix ("99") that isn't a real CUIT/CUIL
        prefix -- there's no way to "fix" an invalid check digit without
        fabricating data, so the customer is saved without a document.
        """
        staging = self._create_invoice_staging(
            IDT="I304", Nro_Comp="00000304", Tipo_Comp="B", Documento="99999999999",
        )
        self.company._phantom_create_one()
        staging.invalidate_recordset()

        self.assertEqual(staging.state, "processed")
        partner = staging.account_move_id.partner_id
        self.assertFalse(partner.additional_identifiers)
        self.assertFalse(partner.vat)

    def test_non_numeric_document_uses_placeholder_dni(self):
        staging = self._create_invoice_staging(
            IDT="I305", Nro_Comp="00000305", Tipo_Comp="B", Documento="N/A",
        )
        self.company._phantom_create_one()
        staging.invalidate_recordset()

        self.assertEqual(staging.state, "processed")
        partner = staging.account_move_id.partner_id
        self.assertEqual(partner.l10n_ar_afip_code, "96")
        self.assertEqual(partner.l10n_ar_afip_id_value, "22222222")

    def test_missing_sale_tax_falls_back_to_21_percent(self):
        staging = self._create_invoice_staging(
            IDT="I306", Nro_Comp="00000306",
            Detalle="1, Internet 20MB, 1000.00,-2.00,980.00;",
        )
        self.company._phantom_create_one()
        staging.invalidate_recordset()

        self.assertEqual(staging.state, "processed")
        move = staging.account_move_id
        self.assertEqual(move.invoice_line_ids.tax_ids.amount, 21.0)

    def test_non_phantom_user_can_open_vendor_bill_sale_invoice_and_payment(self):
        """phantom_invoice_ids/phantom_receipt_ids used to be unrestricted
        fields referenced (via "invisible") by the "Phantom" stat button on
        account.move's/account.payment's shared form views -- shared across
        every move_type (account.view_move_form is one single view for
        invoices, bills, credit/debit notes alike). Since phantom.invoice/
        phantom.receipt are only readable by group_phantom_user/_manager,
        opening *any* vendor bill, sale invoice, or payment as a user
        without a Phantom group raised an AccessError on phantom.invoice,
        even though that user has nothing to do with Phantom.

        Fixed with groups="phantom_connector.group_phantom_user" on both
        buttons (so the view's compiled arch for a non-Phantom user never
        references the field at all, and the web client therefore never
        asks web_read for it) and, for defense in depth, on both fields
        too (any other view that explicitly asked for the field would get
        a clear AccessError naming the field itself instead of leaking the
        phantom.invoice/phantom.receipt ACL as an implementation detail).
        """
        billing_user = self.env["res.users"].with_context(no_reset_password=True).create({
            "name": "Billing User",
            "login": "billing_user_access_test",
            "email": "billing_user_access_test@example.com",
            "company_ids": [Command.link(self.company.id)],
            "company_id": self.company.id,
            "group_ids": [Command.link(self.env.ref("account.group_account_invoice").id)],
        })

        vendor_bill = self.env["account.move"].create({
            "move_type": "in_invoice",
            "partner_id": self.partner_a.id,
            "company_id": self.company.id,
            "invoice_date": date(2026, 9, 1),
        })
        sale_invoice = self.env["account.move"].create({
            "move_type": "out_invoice",
            "partner_id": self.partner_a.id,
            "company_id": self.company.id,
            "invoice_date": date(2026, 9, 1),
        })
        payment = self.env["account.payment"].create({
            "payment_type": "inbound",
            "partner_type": "customer",
            "partner_id": self.partner_a.id,
            "company_id": self.company.id,
            "journal_id": self.receipt_journal.id,
            "amount": 100.0,
        })

        for record, field_name in (
            (vendor_bill, "phantom_invoice_ids"),
            (sale_invoice, "phantom_invoice_ids"),
            (payment, "phantom_receipt_ids"),
        ):
            record_as_billing = record.with_user(billing_user)
            view = record_as_billing.get_view(view_type="form")
            self.assertNotIn(
                field_name, view["arch"],
                "%s must not appear in the form arch for a non-Phantom user" % field_name,
            )
            # The real web client only ever requests fields the compiled
            # view references -- with the restricted field correctly
            # pruned from the arch above, it's never part of this request
            # either, exactly like opening the record for real. (Directly
            # asking web_read for the restricted field by name is a
            # different, intentional case: Odoo raises AccessError on that
            # regardless of this fix -- see _check_field_access -- which is
            # correct and not what this test is about.)
            result = record_as_billing.web_read({"id": {}, "state": {}})
            self.assertTrue(result)

        # A Phantom user must still see the field and the button normally.
        for record, field_name in (
            (vendor_bill, "phantom_invoice_ids"),
            (sale_invoice, "phantom_invoice_ids"),
            (payment, "phantom_receipt_ids"),
        ):
            view = record.get_view(view_type="form")
            self.assertIn(field_name, view["arch"])
            result = record.web_read({field_name: {}})
            self.assertIn(field_name, result[0])

    def test_manual_create_does_not_block_automatic_cron_same_day(self):
        """phantom_last_creation_run_date is only the automatic-cron dedup
        marker (see _phantom_due_for_automatic_creation) -- a manual
        "Process now" earlier the same day must not make the automatic
        cron think it already ran and skip its own scheduled run.
        """
        self.company.write({
            "phantom_processing_mode": "automatic",
            "phantom_timezone": "America/Argentina/Buenos_Aires",
            "phantom_create_hour": 0.0,
            "phantom_last_creation_run_date": False,
        })
        self.company._phantom_create_one()  # manual, default trigger
        self.assertFalse(self.company.phantom_last_creation_run_date)

        with patch(
            "odoo.addons.phantom_account_bridge.models.res_company.ResCompany._phantom_create_one"
        ) as mock_create:
            self.env["res.company"]._cron_phantom_create()
            mock_create.assert_called_once()

    def test_automatic_create_sets_dedup_date(self):
        self._create_invoice_staging(IDT="I310", Nro_Comp="00000310")
        self.company.write({
            "phantom_processing_mode": "automatic",
            "phantom_timezone": "America/Argentina/Buenos_Aires",
            "phantom_create_hour": 0.0,
            "phantom_last_creation_run_date": False,
        })
        self.env["res.company"]._cron_phantom_create()
        self.assertEqual(
            self.company.phantom_last_creation_run_date, fields.Date.context_today(self.company)
        )

    def _partner(self, idt, **overrides):
        """Customer of a new staging invoice, matched only by its document."""
        staging = self._create_invoice_staging(
            IDT=idt, Nro_Comp=idt, IDA=idt, RS="Customer " + idt, **overrides)
        return staging._phantom_get_or_create_partner(self.company)

    def test_customer_matched_by_dni(self):
        partner = self._partner("901", Tipo_Comp="B", Documento="12345678")
        self.assertEqual(partner.additional_identifiers, {"AR_DNI": "12345678"})
        self.assertFalse(partner.vat)
        self.assertEqual(self._partner("902", Tipo_Comp="B", Documento="12.345.678"), partner)
        self.assertNotEqual(self._partner("903", Tipo_Comp="B", Documento="12345679"), partner)

    def test_customer_edited_in_odoo_is_matched(self):
        partner = self.env["res.partner"].create({
            "name": "Loaded by hand", "country_id": self.env.ref("base.ar").id})
        partner._set_additional_identifier("AR_DNI", "20123456")
        self.assertEqual(self._partner("904", Tipo_Comp="B", Documento="20123456"), partner)

    def test_person_matched_by_cuit_or_cuil(self):
        partner = self._partner("905", Tipo_Comp="B", Documento="27256014020")
        self.assertEqual(partner.additional_identifiers, {"AR_CUIL": "27256014020"})
        self.assertEqual(self._partner("906", Documento="27-25601402-0"), partner)

    def test_other_document_types(self):
        passport = self._partner("907", Tipo_Comp="C", Doc_Tipo="94", Documento="AAB12345")
        self.assertEqual(passport.l10n_ar_afip_code, "94")
        self.assertEqual(passport.l10n_ar_afip_id_value, "AAB12345")
        unidentified = self._partner("908", Tipo_Comp="C", Doc_Tipo="99", Documento="")
        self.assertFalse(unidentified.additional_identifiers)
        foreign = self._partner("909", Tipo_Comp="B", Documento="962889963")
        self.assertEqual(foreign.l10n_ar_afip_code, "91")
        self.assertFalse(foreign.is_company)
        self.assertEqual(self._partner("910", Tipo_Comp="B", Documento="962889963"), foreign)

    def test_failed_automatic_creation_notifies_managers(self):
        manager = new_test_user(self.env, "phantom_admin", groups="phantom_connector.group_phantom_manager")
        self.company.write({
            "phantom_processing_mode": "automatic",
            "phantom_timezone": "America/Argentina/Buenos_Aires",
            "phantom_create_hour": 0.0,
            "phantom_last_creation_run_date": False,
        })
        with (
            patch.object(type(self.company), "_phantom_create_one", side_effect=ValueError("no journal")),
            patch.object(type(self.env["mail.thread"]), "message_notify") as notify,
            mute_logger("odoo.addons.phantom_account_bridge.models.res_company"),
        ):
            self.env["res.company"]._cron_phantom_create()
        notify.assert_called_once()
        self.assertIn(manager.partner_id.id, notify.call_args.kwargs["partner_ids"])

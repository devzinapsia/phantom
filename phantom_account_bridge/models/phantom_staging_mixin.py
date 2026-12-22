import re

from stdnum.ar import cuit as ar_cuit, dni as ar_dni

from odoo import _, models
from odoo.addons.l10n_ar.tools.partner_identifiers import (
    AR_AFIP_CODES,
    AR_CUIT_AFIP_CODE,
    AR_FOREIGN_ID_AFIP_CODE,
    AR_STATE_TO_CI_AFIP_CODE,
)
from odoo.exceptions import UserError
from odoo.tools import SQL

# A Phantom invoice's own letter already implies the customer's AFIP
# identification type and responsibility type, per AFIP rules: letter "A" is
# only ever issued to a Responsable Inscripto (who has a CUIT), letter "B" to
# a Consumidor Final / exempt customer (who has at most a DNI). Confirmed
# against real l10n_ar data, not assumed:
# l10n_ar/tools/partner_identifiers.py (CUIT -> AFIP code 80, DNI -> AFIP
# code 96) and
# l10n_ar/data/l10n_ar_afip_responsibility_type_data.xml (res_IVARI = "IVA
# Responsable Inscripto", res_CF = "Consumidor Final"). Only phantom.invoice
# has a comp_letter field -- phantom.receipt does not, so this mapping never
# applies there, and _phantom_get_identification_code falls back to the
# Doc_Tipo-based lookup below.
_DNI_AFIP_CODE = AR_AFIP_CODES["AR_DNI"]
_CUIL_AFIP_CODE = AR_AFIP_CODES["AR_CUIL"]
_LETTER_AFIP_CODE = {
    "A": AR_CUIT_AFIP_CODE,
    "B": _DNI_AFIP_CODE,
}
_LETTER_RESPONSIBILITY_TYPE_XMLID = {
    "A": "l10n_ar.res_IVARI",
    "B": "l10n_ar.res_CF",
}

# CUIT and CUIL are numerically identical (stdnum.ar.cuit validates both --
# same 11-digit length, same prefix table, same check-digit algorithm; only
# the prefix's real-world meaning differs). AFIP convention: prefixes 20/23/
# 24/27 are issued to individuals (CUIL), 30/33/34/50/51/55 to companies/
# international entities (CUIT). Used only to *label* an already-valid
# 11-digit number correctly, confirmed with the user 2026-09-25.
_CUIL_PREFIXES = {"20", "23", "24", "27"}

# AFIP identification code -> key of res.partner.additional_identifiers. The
# CUIT is not here: it is the partner's own Tax ID (vat). "OTHER" has no format
# validation and is reported to AFIP as a foreign ID.
_IDENTIFIER_KEYS = {
    **{code: key for key, code in AR_AFIP_CODES.items()},
    **dict.fromkeys(AR_STATE_TO_CI_AFIP_CODE.values(), "AR_CI"),
    AR_FOREIGN_ID_AFIP_CODE: "OTHER",
}


class PhantomStagingMixin(models.AbstractModel):
    """Adds customer matching, shared by phantom.invoice and phantom.receipt
    (both already inherit phantom.staging.mixin from phantom_connector, and
    share the same customer fields: phantom_customer_id, partner_name,
    customer_doc_type, customer_document, address, city).

    Matching tries, in order, the most reliable identifier first: CUIT/DNI
    (res.partner.vat or additional_identifiers), then Phantom's own customer ID
    (IDA, stored as a plain marker line in res.partner.comment -- Notes --
    since res.partner is deliberately never extended with a dedicated
    Phantom-specific field), then exact customer name as a last resort.
    Whichever matches first wins; none of these overwrite an existing
    partner's data. Traceability the other way (account.move/account.payment
    -> phantom.invoice/receipt) is unaffected by this.
    """

    _inherit = "phantom.staging.mixin"

    def _phantom_get_identification_code(self):
        """AFIP code of the customer's document type, or False if unknown."""
        self.ensure_one()
        letter_code = _LETTER_AFIP_CODE.get(getattr(self, "comp_letter", False))
        if letter_code:
            return letter_code
        code = self.customer_doc_type
        if code and code != AR_CUIT_AFIP_CODE and code not in _IDENTIFIER_KEYS:
            raise UserError(
                _(
                    "No identification type found for Phantom document type code "
                    "'%(doc_type)s'.",
                    doc_type=code,
                )
            )
        return code

    def _phantom_get_responsibility_type(self):
        self.ensure_one()
        letter_xmlid = _LETTER_RESPONSIBILITY_TYPE_XMLID.get(getattr(self, "comp_letter", False))
        return self.env.ref(letter_xmlid) if letter_xmlid else self.env["l10n_ar.afip.responsibility.type"]

    def _phantom_identification_is_valid(self, afip_code, digits):
        """Same format check Odoo itself runs before saving (see
        res.partner._validate_identifier and _check_vat, backed by the
        stdnum.ar library) -- reused here as a pre-check so we only correct
        a document number when it would actually fail, never touch an
        already-valid one.
        """
        if afip_code == _DNI_AFIP_CODE:
            return ar_dni.is_valid(digits)
        if afip_code in (AR_CUIT_AFIP_CODE, _CUIL_AFIP_CODE):
            return ar_cuit.is_valid(digits)
        return True

    def _phantom_sanitize_identification(self, afip_code, vat):
        """Correct a Phantom-supplied document number that would otherwise
        fail Odoo's DNI/CUIT/CUIL format validation and block the whole
        invoice/receipt from ever being created, instead of raising --
        these documents were already fiscalized by Phantom, the data
        quality issue is only in how the raw document number was
        transcribed. A well-formed value is returned unchanged.

        User-confirmed correction rules (2026-09-25), applied by digit
        count of the document with all non-digit characters stripped:
        - 7 or 8 digits: already a valid DNI, nothing to do.
        - Fewer than 7 digits: right-pad with zeros to 8 (DNI's valid
          length) -- e.g. "11111" -> "11111000". (Not 10: Odoo/AFIP only
          accept 7 or 8 digits for DNI, see stdnum.ar.dni.)
        - Exactly 11 digits: if it passes CUIT/CUIL's checksum+prefix
          check, re-tag as CUIT or CUIL by prefix (see _CUIL_PREFIXES). If
          it fails checksum/prefix, there is no way to "fix" a bad check
          digit without fabricating data -- fall back to DNI with a blank
          value (Odoo's own identification validation only runs on a
          non-empty vat, so a blank one never raises).
        - Anything else (9-10 digits, or no digits at all after a
          non-numeric value): can't be a valid DNI (too long) or CUIT/CUIL
          (wrong length) -- tag as a foreign ID, which has no format
          validation at all -- unless there are no digits whatsoever, in
          which case use a fixed placeholder DNI instead of leaving the
          document blank.
        """
        self.ensure_one()
        if not afip_code:
            return afip_code, vat

        digits = re.sub(r"\D", "", vat or "")
        if self._phantom_identification_is_valid(afip_code, digits):
            return afip_code, vat

        if not digits:
            return _DNI_AFIP_CODE, "22222222"
        if len(digits) < 7:
            return _DNI_AFIP_CODE, digits.ljust(8, "0")
        if len(digits) == 11:
            if ar_cuit.is_valid(digits):
                return _CUIL_AFIP_CODE if digits[:2] in _CUIL_PREFIXES else AR_CUIT_AFIP_CODE, digits
            return _DNI_AFIP_CODE, False
        return AR_FOREIGN_ID_AFIP_CODE, digits

    def _phantom_identification_vals(self, afip_code, number):
        """res.partner vals holding the document, normalized as Odoo stores it."""
        if not afip_code or not number:
            return {}
        if afip_code in (AR_CUIT_AFIP_CODE, _CUIL_AFIP_CODE, _DNI_AFIP_CODE):
            number = re.sub(r"\D", "", number)
        if afip_code == AR_CUIT_AFIP_CODE:
            return {"vat": number}
        return {"additional_identifiers": {_IDENTIFIER_KEYS[afip_code]: number.strip()}}

    def _phantom_find_partner_by_identification(self, identification_vals, company_domain):
        """A person's CUIT and CUIL are the same number, and Odoo keeps the
        CUIT in vat and the CUIL in additional_identifiers: look in both.
        """
        if "vat" in identification_vals:
            key, number = "AR_CUIL", identification_vals["vat"]
        else:
            ((key, number),) = identification_vals["additional_identifiers"].items()
        partners = self.env["res.partner"]
        # additional_identifiers is a Json field: it can't be used in a domain.
        query = partners._search(company_domain, limit=1)
        condition = SQL("%s ->> %s = %s", query.table.additional_identifiers, key, number)
        if key == "AR_CUIL":
            condition = SQL("(%s OR %s = %s)", condition, query.table.vat, number)
        query.add_where(condition)
        return partners.browse(query)

    def _phantom_customer_id_note(self):
        """Not translated on purpose: this marker is written into the
        partner's Notes at creation time and searched for again on every
        later match attempt, potentially under a different language context
        (e.g. a manual run under the logged-in user's language vs. the
        automatic cron running as OdooBot) -- translating it would make a
        partner created in one language unmatchable from another.
        """
        self.ensure_one()
        if not self.phantom_customer_id:
            return False
        return "Phantom customer ID: %s" % self.phantom_customer_id

    def _phantom_get_or_create_partner(self, company):
        self.ensure_one()
        afip_code, number = self._phantom_sanitize_identification(
            self._phantom_get_identification_code(), self.customer_document or False
        )
        identification_vals = self._phantom_identification_vals(afip_code, number)
        company_domain = ["|", ("company_id", "=", False), ("company_id", "=", company.id)]

        if identification_vals:
            partner = self._phantom_find_partner_by_identification(identification_vals, company_domain)
            if partner:
                return partner

        note = self._phantom_customer_id_note()
        if note:
            partner = self.env["res.partner"].search([
                ("comment", "like", note),
                *company_domain,
            ], limit=1)
            if partner:
                return partner

        if self.partner_name:
            partner = self.env["res.partner"].search([
                ("name", "=", self.partner_name),
                *company_domain,
            ], limit=1)
            if partner:
                return partner

        return self.env["res.partner"].create({
            "name": self.partner_name or number or _("Unknown Phantom customer"),
            **identification_vals,
            "l10n_ar_afip_responsibility_type_id": self._phantom_get_responsibility_type().id or False,
            "street": self.address or False,
            "city": self.city or False,
            "state_id": self.env.ref("base.state_ar_b").id,
            "country_id": self.env.ref("base.ar").id,
            "comment": note or False,
        })

    def _phantom_creation_chatter_message(self, trigger):
        """Body posted (via message_post, not message_notify -- this is a
        permanent chatter log entry on the document itself, not a
        transient notification) on the account.move/account.payment that
        this record's own _phantom_create_document just created, so
        anyone opening it in Odoo can see at a glance it came from the
        Phantom integration and whether this particular run was the
        automatic cron or a manual 'Process now'.
        """
        self.ensure_one()
        return (
            _("Created by the Phantom integration (automatic process).")
            if trigger == "automatic"
            else _("Created by the Phantom integration (manual process).")
        )

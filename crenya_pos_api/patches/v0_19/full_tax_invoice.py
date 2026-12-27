"""The full tax invoice fields on existing sites, and the limit of the outlets whose country has one
(Oman: 500). Tills older than 0.14.2 ignore it. Runs once: an owner's later 0 is kept."""

import frappe
from frappe.utils import flt

from crenya_pos_api.setup.install import make_custom_fields
from crenya_pos_api.sync.buyer import FULL_INVOICE_FROM_FIELD, country_limit


def execute():
	make_custom_fields()
	for profile in frappe.get_all("POS Profile", fields=["name", "company", FULL_INVOICE_FROM_FIELD]):
		limit = country_limit(profile.company)
		if limit and not flt(profile.get(FULL_INVOICE_FROM_FIELD)):
			frappe.db.set_value("POS Profile", profile.name, FULL_INVOICE_FROM_FIELD, limit)

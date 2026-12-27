"""The customer details of a full tax invoice (0.19.0), and the customers' addresses.

A bill at or over the outlet's limit (POS Profile `crenya_full_invoice_from`, before VAT) needs a full
tax invoice: the customer's name, address and tax number, if they have one. The till decides, asks
and prints; the server keeps what it sent on the Sales Invoice (`BUYER_FIELDS`), with the bill or
later (`Sales Invoice Buyer`, "Add the details later"). A sale is never refused for its details.

An address typed at the till becomes an ERPNext Address of the customer, unless the customer has one.
The `customer_address` pull brings the ones ERPNext has to the tills.
"""

import frappe
from frappe.utils import cstr, flt

from crenya_pos_api.sync.errors import DEPENDENCY_MISSING, PERMISSION, SyncError
from crenya_pos_api.sync.validation import AGGREGATE_SALES_INVOICE

# POS Profile Currency: a bill of this much or more before VAT needs a full tax invoice (0: never asked)
FULL_INVOICE_FROM_FIELD = "crenya_full_invoice_from"
# Oman's VAT regulations: a simplified tax invoice is for supplies under OMR 500 before tax
COUNTRY_LIMITS = {("Oman", "OMR"): 500}

FULL_INVOICE_FIELD = "crenya_full_tax_invoice"
# the payload's `buyer` key -> the Sales Invoice field
BUYER_FIELDS = {
	"name": "crenya_buyer_name",
	"address": "crenya_buyer_address",
	"city": "crenya_buyer_city",
	"tax_id": "crenya_buyer_tax_id",
}
# the bootstrap feature a till waits for before it sends details added after the sale
FEATURE_INVOICE_BUYER = "invoice_buyer"


def country_limit(company) -> int:
	"""The limit an outlet of `company` starts with; 0 where the country has none here."""
	row = frappe.db.get_value("Company", company, ["country", "default_currency"], as_dict=True)
	return COUNTRY_LIMITS.get((row.country, row.default_currency), 0) if row else 0


def pos_profile_before_insert(doc, method=None):
	"""A new outlet starts with its country's limit."""
	if not flt(doc.get(FULL_INVOICE_FROM_FIELD)):
		doc.set(FULL_INVOICE_FROM_FIELD, country_limit(doc.company))


def pos_profile_validate(doc, method=None):
	if flt(doc.get(FULL_INVOICE_FROM_FIELD)) < 0:
		frappe.throw(frappe._("Full tax invoice from cannot be negative"))


def buyer_values(data) -> dict:
	"""The Sales Invoice fields of a payload's `full_tax_invoice` and `buyer` ({} for a plain bill)."""
	buyer = data.get("buyer")
	if not buyer and not data.get("full_tax_invoice"):
		return {}
	values = {FULL_INVOICE_FIELD: 1}
	if buyer:
		values.update({field: buyer.get(key) for key, field in BUYER_FIELDS.items()})
	return values


def invoice_buyer(name) -> dict | None:
	"""The customer details on an invoice as a payload's `buyer`; None when it has none."""
	row = frappe.db.get_value(AGGREGATE_SALES_INVOICE, name, list(BUYER_FIELDS.values()), as_dict=True)
	if not row or not row.crenya_buyer_name:
		return None
	return {key: row.get(field) or None for key, field in BUYER_FIELDS.items()}


def set_on_invoice(doc, data, original=None):
	"""Put the details on an unsaved invoice; a return without its own takes the original's."""
	if original and not data.get("buyer"):
		data = {**data, "buyer": invoice_buyer(original)}
	doc.update(buyer_values(data))


# the customers' addresses


def has_address(customer) -> bool:
	links = frappe.get_all(
		"Dynamic Link",
		filters={"parenttype": "Address", "link_doctype": "Customer", "link_name": customer},
		pluck="parent",
	)
	return bool(links and frappe.db.exists("Address", {"name": ["in", links], "disabled": 0}))


def keep_buyer_address(ctx, customer, buyer, notes):
	"""The address on a customer's own bill is theirs; one typed for another name is that bill's only."""
	name = cstr(frappe.db.get_value("Customer", customer, "customer_name")).strip().casefold()
	if name == cstr(buyer["name"]).strip().casefold():
		keep_address(ctx, customer, buyer["address"], buyer["city"], notes)


def keep_address(ctx, customer, address, city, notes):
	"""Make the address typed at the till the customer's ERPNext Address when they have none. The
	default (walk-in) customer never gets one. A site that refuses it (a mandatory field of its own)
	leaves a note: neither the customer nor the bill is refused for it."""
	if not address or not city or customer == ctx.profile.customer or has_address(customer):
		return
	frappe.db.savepoint("crenya_address")
	messages = len(frappe.local.message_log)
	try:
		doc = frappe.new_doc("Address")
		doc.update(
			{
				"address_title": frappe.db.get_value("Customer", customer, "customer_name") or customer,
				"address_type": "Billing",
				"address_line1": address,
				"city": city,
				"country": frappe.db.get_value("Company", ctx.company, "country"),
				"is_primary_address": 1,
			}
		)
		doc.append("links", {"link_doctype": "Customer", "link_name": customer})
		doc.insert(ignore_permissions=True)
		if not frappe.db.get_value("Customer", customer, "customer_primary_address"):
			frappe.db.set_value(
				"Customer", customer, "customer_primary_address", doc.name, update_modified=False
			)
	except Exception as e:
		frappe.db.rollback(save_point="crenya_address")
		del frappe.local.message_log[messages:]
		notes.append(f"The address of {customer} was not saved in ERPNext: {cstr(e)[:200]}")


def address_text(row) -> str | None:
	"""An ERPNext Address as the till's one line (its city is apart)."""
	parts = [row.address_line1, row.address_line2, row.pincode and f"PC {row.pincode}"]
	return ", ".join(" ".join(cstr(part).split()) for part in parts if part) or None


# details added after the sale


def apply_invoice_buyer(ctx, data, notes):
	invoice = frappe.db.get_value(
		AGGREGATE_SALES_INVOICE,
		{"crenya_local_id": data["invoice_local_id"]},
		["name", "docstatus", "pos_profile", "customer"],
		as_dict=True,
	)
	if not invoice or invoice.docstatus == 0:
		raise SyncError(
			DEPENDENCY_MISSING, f"Invoice with local id {data['invoice_local_id']} is not on the server yet"
		)
	if invoice.pos_profile != ctx.profile.name:
		raise SyncError(PERMISSION, f"Invoice {invoice.name} was sold at another POS Profile")
	doc = frappe.get_doc(AGGREGATE_SALES_INVOICE, invoice.name)
	# printed details only: nothing that is posted changes
	doc.db_set(buyer_values(data))
	doc.add_comment("Info", "Customer details for the full tax invoice added at the till")
	keep_buyer_address(ctx, invoice.customer, data["buyer"], notes)
	return doc

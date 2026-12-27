"""Full tax invoices (0.19.0): the limit in the bootstrap, the customer details on the invoice, with
the bill and later, and the customers' addresses both ways."""

import uuid

import frappe

from crenya_pos_api.api import device as device_api
from crenya_pos_api.api import returns as returns_api
from crenya_pos_api.api import sync as sync_api
from crenya_pos_api.sync.buyer import FULL_INVOICE_FROM_FIELD
from crenya_pos_api.tests import extension_dummy as dummy
from crenya_pos_api.tests import fixtures
from crenya_pos_api.tests.sync_case import SyncCase, new_id

BUYER = {
	"name": "Sample Trading LLC",
	"address": "Way 2134, Building 18",
	"city": "Muscat",
	"tax_id": "OM1100000000",
}
FIELDS = ["crenya_full_tax_invoice", "crenya_buyer_name", "crenya_buyer_address", "crenya_buyer_city"]


class TestFullTaxInvoice(SyncCase):
	def ok(self, payload, aggregate_type="Sales Invoice"):
		result = self.push(self.event(payload, aggregate_type))[0]
		self.assertEqual(result["status"], "ok", result)
		return result

	def fields(self, name):
		return tuple(frappe.db.get_value("Sales Invoice", name, FIELDS))

	def customer(self, **extra):
		payload = {**self.customer_payload(f"_TC Buyer {uuid.uuid4().hex[:6]}"), **extra}
		return self.ok(payload, "Customer")["name"]

	def addresses(self, customer):
		cursor, found = None, []
		while True:
			page = sync_api.pull_changes(
				device_id=self.device_id, entity="customer_address", cursor=cursor, limit=500
			)
			for row in page["records"]:
				found += [(row, c) for c in row["customers"] if c["customer"] == customer]
			cursor = page["next_cursor"]
			if not page["has_more"]:
				return found

	def test_new_outlet_in_oman_starts_with_500(self):
		doc = frappe.copy_doc(self.profile)
		doc.name = f"_TC {uuid.uuid4().hex[:6]}"
		doc.set(FULL_INVOICE_FROM_FIELD, 0)
		doc.run_method("before_insert")
		self.assertEqual(doc.get(FULL_INVOICE_FROM_FIELD), 500)

	def test_bootstrap_sends_the_limit(self):
		def limit(value):
			frappe.db.set_value("POS Profile", self.profile.name, FULL_INVOICE_FROM_FIELD, value)
			frappe.clear_document_cache("POS Profile", self.profile.name)
			return device_api.get_bootstrap(device_id=self.device_id)

		boot = limit(500)
		self.assertEqual((boot["full_invoice_from"], boot["features"]["invoice_buyer"]), ("500.000", 1))
		self.assertIsNone(limit(0)["full_invoice_from"])

	def test_a_restaurant_till_gets_the_limit_and_no_serials(self):
		device_id = new_id()
		device_api.register_device(
			device_id=device_id,
			device_name="Dining",
			pos_profile=self.profile.name,
			device_type="restaurant_pos",
		)
		frappe.db.set_value("POS Profile", self.profile.name, FULL_INVOICE_FROM_FIELD, 500)
		frappe.clear_document_cache("POS Profile", self.profile.name)
		with dummy.fake_hooks({"crenya_pos_credit_device_types": ["restaurant_pos"]}):
			boot = device_api.get_bootstrap(device_id=device_id)
		self.assertEqual((boot["full_invoice_from"], boot["features"]["invoice_buyer"]), ("500.000", 1))
		self.assertNotIn("serials", boot["features"])

	def test_a_kitchen_screen_gets_no_limit(self):
		device_id = new_id()
		device_api.register_device(
			device_id=device_id, device_name="Kitchen", pos_profile=self.profile.name, device_type="kds"
		)
		boot = device_api.get_bootstrap(device_id=device_id)
		self.assertNotIn("full_invoice_from", boot)
		self.assertNotIn("invoice_buyer", boot.get("features", {}))

	def test_details_come_with_the_bill_and_its_return(self):
		plain = self.ok(self.sale_payload())
		self.assertEqual(self.fields(plain["name"]), (0, None, None, None))
		sale = self.sale_payload(full_tax_invoice=1, buyer=BUYER)
		name = self.ok(sale)["name"]
		expected = (1, BUYER["name"], BUYER["address"], "Muscat")
		self.assertEqual(self.fields(name), expected)
		self.assertEqual(
			returns_api.get_invoice_for_return(device_id=self.device_id, invoice=name)["buyer"], BUYER
		)
		returned = self.ok(self.return_payload(sale, [(fixtures.MILK, "-1", "0.600", 1)]))
		self.assertEqual(self.fields(returned["name"]), expected)
		# the walk-in customer never gets an address
		self.assertEqual(self.addresses(self.walk_in), [])

	def test_details_added_later(self):
		sale = self.sale_payload(full_tax_invoice=1)
		later = {"local_id": new_id(), "invoice_local_id": sale["local_id"], "buyer": BUYER}
		early = self.push(self.event(later, "Sales Invoice Buyer"))[0]
		self.assertEqual(early["error"]["code"], "dependency_missing")
		name = self.ok(sale)["name"]
		self.assertEqual(self.fields(name), (1, None, None, None))
		result = self.ok(later, "Sales Invoice Buyer")
		self.assertEqual((result["doctype"], result["name"]), ("Sales Invoice", name))
		self.assertEqual(self.fields(name), (1, BUYER["name"], BUYER["address"], "Muscat"))

	def test_customer_address_reaches_erpnext_and_the_tills(self):
		customer = self.customer(address="Way 1", city="Sohar")
		((row, link),) = self.addresses(customer)
		self.assertEqual((row["address"], row["city"], link["rank"]), ("Way 1", "Sohar", 3))
		# details typed on a bill never replace the customer's own address
		self.ok(self.sale_payload(customer=customer, buyer=BUYER))
		self.assertEqual(len(self.addresses(customer)), 1)
		# an address switched off is forgotten
		doc = frappe.get_doc("Address", row["name"])
		doc.disabled = 1
		doc.save()
		frappe.db.commit()
		self.assertEqual(self.addresses(customer), [])

	def test_a_bill_gives_its_customer_the_address(self):
		customer = self.customer()
		self.assertEqual(self.addresses(customer), [])
		# another name on the bill: the address is that bill's only
		self.ok(self.sale_payload(customer=customer, buyer=BUYER))
		self.assertEqual(self.addresses(customer), [])
		name = frappe.db.get_value("Customer", customer, "customer_name")
		self.ok(self.sale_payload(customer=customer, buyer={**BUYER, "name": f" {name.upper()} "}))
		((row, _link),) = self.addresses(customer)
		self.assertEqual(row["address"], BUYER["address"])

	def test_an_address_erpnext_refuses_does_not_refuse_the_bill(self):
		customer = self.customer()
		country = frappe.db.get_value("Company", fixtures.COMPANY, "country")
		frappe.db.set_value("Company", fixtures.COMPANY, "country", "_No Country")
		frappe.clear_cache(doctype="Company")
		name = frappe.db.get_value("Customer", customer, "customer_name")
		try:
			self.ok(self.sale_payload(customer=customer, buyer={**BUYER, "name": name}))
		finally:
			frappe.db.set_value("Company", fixtures.COMPANY, "country", country)
			frappe.db.commit()
		self.assertEqual(self.addresses(customer), [])

"""Items sold by serial number against a real ERPNext site: the `serial_no` feed, a sale that names
its pieces, returns, and finding a piece or its bill.

Run with: bench --site <test-site> run-tests --app crenya_pos_api --module crenya_pos_api.tests.test_integration_serials
"""

import uuid
from unittest.mock import patch

import frappe
from frappe.model.document import Document
from frappe.utils import add_days, nowdate

from crenya_pos_api.api import device as device_api
from crenya_pos_api.api import returns as returns_api
from crenya_pos_api.api import serials as serials_api
from crenya_pos_api.api import sync as sync_api
from crenya_pos_api.api.web_admin.refused import hint_key
from crenya_pos_api.sync.bundles import bundles_posted
from crenya_pos_api.sync.context import POS_USER_ROLE
from crenya_pos_api.tests import fixtures
from crenya_pos_api.tests.test_integration_batches import TestCrenyaBatches as BatchCase
from crenya_pos_api.tests.test_integration_batches import new_id
from crenya_pos_api.tests.test_integration_device_users import ensure_user

ITEM = "_TC-PHONE-SN"
CASHIER = "till.serials@example.com"
OTHER_WAREHOUSE = "_TC Serial Branch"


class TestCrenyaSerials(BatchCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		fixtures.ensure_item(ITEM, 100.0, has_serial_no=1, warranty_period="365")
		cls.other = frappe.db.get_value(
			"Warehouse", {"warehouse_name": OTHER_WAREHOUSE, "company": fixtures.COMPANY}
		)
		if not cls.other:
			cls.other = (
				frappe.get_doc(
					{
						"doctype": "Warehouse",
						"warehouse_name": OTHER_WAREHOUSE,
						"company": fixtures.COMPANY,
						"parent_warehouse": frappe.db.get_value(
							"Warehouse", fixtures.WAREHOUSE, "parent_warehouse"
						),
					}
				)
				.insert(ignore_permissions=True)
				.name
			)
		# everything a till asks for here is asked by a cashier with no other role
		cls.cashier = ensure_user(CASHIER, [POS_USER_ROLE])
		cls.device_id = new_id()
		frappe.set_user(cls.cashier)
		cls.device = device_api.register_device(
			device_id=cls.device_id, device_name="Phone Till", pos_profile=cls.profile.name
		)
		frappe.set_user("Administrator")
		frappe.db.commit()

	def setUp(self):
		super().setUp()
		frappe.set_user(self.cashier)

	def tearDown(self):
		frappe.set_user("Administrator")
		super().tearDown()

	def receive(self, count, warehouse=None):
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		prefix = f"SN{uuid.uuid4().hex[:8].upper()}"
		serials = [f"{prefix}-{i}" for i in range(1, count + 1)]
		frappe.set_user("Administrator")
		make_stock_entry(
			item_code=ITEM,
			to_warehouse=warehouse or fixtures.WAREHOUSE,
			qty=count,
			rate=60,
			company=fixtures.COMPANY,
			serial_no="\n".join(serials),
			posting_date=add_days(nowdate(), -1),
			use_serial_batch_fields=1,
		)
		frappe.db.commit()
		frappe.set_user(self.cashier)
		return serials

	def sale_line(self, line_no, serials, qty=None, **overrides):
		values = self.line(line_no, qty or str(len(serials)), rate="100.000", item_code=ITEM)
		if serials:
			values["serial_nos"] = serials
		values.update(overrides)
		return values

	def sell(self, serials):
		payload = self.payload([self.sale_line(1, serials)])
		return payload, self.assertOk(self.push(payload))

	def refund(self, original, serials, qty=None, **overrides):
		line = self.sale_line(1, serials, qty=qty or f"-{len(serials)}", against_line_no=1)
		return self.payload([line], is_return=1, return_against=original.name, **overrides)

	def pull_serials(self, cursor=None):
		records, page = {}, None
		while page is None or page["has_more"]:
			page = sync_api.pull_changes(
				device_id=self.device_id, entity="serial_no", cursor=cursor, limit=200, serials=1
			)
			records.update({r["name"]: r for r in page["records"]})
			cursor = page["next_cursor"]
		return records, cursor

	def warehouse_of(self, serial):
		return frappe.db.get_value("Serial No", serial, "warehouse")

	def find(self, serial):
		return serials_api.find_serial(device_id=self.device_id, serial_no=serial)

	# feeds

	def test_bootstrap_and_capabilities_announce_it(self):
		self.assertEqual(device_api.get_bootstrap(device_id=self.device_id)["features"]["serials"], 1)
		self.assertEqual(sync_api.get_sync_capabilities()["features"]["serials"], 1)

	def test_only_a_till_that_asks_gets_the_item(self):
		def items(**kwargs):
			found, tombs, cursor = {}, [], kwargs.pop("cursor", None)
			while True:
				page = sync_api.pull_changes(
					device_id=self.device_id, entity="item", cursor=cursor, limit=500, **kwargs
				)
				found.update({r["item_code"]: r for r in page["records"]})
				tombs += page["tombstones"]
				cursor = page["next_cursor"]
				if not page["has_more"]:
					return found, tombs, cursor

		old, tombs, cursor = items()
		self.assertNotIn(ITEM, old)
		self.assertIn(ITEM, tombs)
		# the same till after its update: its old cursor restarts and brings the item
		new, _tombs, _cursor = items(cursor=cursor, serials=1)
		self.assertEqual((new[ITEM]["has_serial_no"], new[ITEM]["warranty_days"]), (1, 365))
		self.assertEqual(new[fixtures.BATCH_ITEM]["has_serial_no"], 0)

	def test_feed_follows_the_stock(self):
		here = self.receive(2)
		away = self.receive(1, self.other)
		records, cursor = self.pull_serials()
		self.assertEqual([records[s]["in_stock"] for s in here], [1, 1])
		self.assertEqual(records[here[0]]["item_code"], ITEM)
		self.assertNotIn(away[0], records)

		_payload, invoice = self.sell([here[1]])
		records, cursor = self.pull_serials(cursor)
		# recent movements of other pieces may come again: the cursor starts a little early
		self.assertEqual({k: v["in_stock"] for k, v in records.items() if k in here}, {here[1]: 0})

		self.assertOk(self.push(self.refund(invoice, [here[1]])))
		records, cursor = self.pull_serials(cursor)
		self.assertEqual({k: v["in_stock"] for k, v in records.items() if k in here}, {here[1]: 1})

		records, _cursor = self.pull_serials(cursor)
		self.assertEqual(records, {})

	# sales

	def test_a_sale_moves_exactly_its_pieces(self):
		serials = self.receive(3)
		_payload, invoice = self.sell([serials[2], serials[0]])
		self.assertEqual([self.warehouse_of(s) for s in serials], [None, fixtures.WAREHOUSE, None])
		self.assertEqual(
			str(frappe.db.get_value("Serial No", serials[0], "warranty_expiry_date")),
			str(add_days(invoice.posting_date, 365)),
		)

	def test_the_cashier_gets_no_right_on_bundles(self):
		"""ERPNext's bundles of a sale are made for the device; outside it the cashier has no right,
		and neither has the request once the sale is posted."""
		self.sell(self.receive(1))
		batch = self.line(1, "1", item_code=fixtures.BATCH_ITEM, batch_no=fixtures.BATCH_ONE)
		self.assertOk(self.push(self.payload([batch])))
		self.assertEqual(set(frappe.get_roles()) - {"All", "Guest", "Desk User"}, {POS_USER_ROLE})
		bundle = frappe.new_doc("Serial and Batch Bundle", voucher_type="Sales Invoice")
		for right in ("create", "write", "submit"):
			self.assertFalse(bundle.has_permission(right), right)

	def test_frappe_16_asks_again_about_the_saved_bundle(self):
		"""Frappe 16.68 also checks the document as it was before a submit, past the document's own
		`has_permission`: a sale goes through there too (0.20.2)."""
		original = Document.check_docstatus_transition
		asked = []

		def check(doc, to_docstatus):
			original(doc, to_docstatus)
			before = doc.get_doc_before_save()
			if before and doc.docstatus.is_submitted() and not doc.flags.ignore_permissions:
				asked.append(doc.doctype)
				frappe.has_permission(doc.doctype, "submit", before, throw=True)

		serials = self.receive(2)
		with patch.object(Document, "check_docstatus_transition", check):
			self.sell(serials)
		self.assertNotIn("Serial and Batch Bundle", asked)

	def test_only_the_bundles_of_a_till_sale_skip_the_rights(self):
		with bundles_posted():
			ours = frappe.new_doc("Serial and Batch Bundle", voucher_type="Sales Invoice")
			self.assertTrue(ours.has_permission("submit"))
			self.assertTrue(ours.flags.ignore_permissions)
			other = frappe.new_doc("Serial and Batch Bundle", voucher_type="Stock Entry")
			self.assertFalse(other.has_permission("submit"))
			self.assertFalse(other.flags.ignore_permissions)

	def test_a_piece_that_cannot_be_sold_is_refused_with_the_reason(self):
		mine = self.receive(1)
		_payload, sold = self.sell(mine)
		away = self.receive(1, self.other)
		for serial, reason in (
			(mine[0], f"was already sold on {sold.posting_date}, bill {sold.name}"),
			(away[0], f"is in {OTHER_WAREHOUSE}, not in this outlet"),
			("NO-SUCH-PIECE", "does not exist"),
		):
			with self.subTest(serial=serial):
				payload = self.payload([self.sale_line(1, [serial])])
				message = self.assertValidation(self.push(payload), payload)
				self.assertIn(reason, message)
				self.assertEqual(hint_key("validation", message), "serial")

	def test_wrong_counts_and_items_are_refused(self):
		serials = self.receive(2)
		payload = self.payload([self.sale_line(1, serials, qty="1")])
		self.assertIn("2 serial numbers", self.assertValidation(self.push(payload), payload))
		wrong = self.line(1, "1", item_code=fixtures.BATCH_ITEM, batch_no=fixtures.BATCH_ONE)
		wrong["serial_nos"] = [serials[0]]
		payload = self.payload([wrong])
		self.assertIn("not sold by serial", self.assertValidation(self.push(payload), payload))

	def test_a_corrected_bill_goes_through(self):
		first, second = self.receive(2)
		self.sell([first])
		payload = self.payload([self.sale_line(1, [first])])
		self.assertValidation(self.push(payload), payload)
		payload["items"][0]["serial_nos"] = [second]
		invoice = self.assertOk(self.push(payload))
		self.assertEqual(invoice.crenya_local_id, payload["local_id"])
		self.assertIsNone(self.warehouse_of(second))

	# returns

	def test_a_part_return_brings_back_the_named_piece(self):
		serials = self.receive(3)
		_payload, invoice = self.sell(serials)
		found = returns_api.get_invoice_for_return(device_id=self.device_id, invoice=invoice.name)
		self.assertEqual(found["items"][0]["serial_nos"], serials)

		self.assertOk(self.push(self.refund(invoice, [serials[1]])))
		self.assertEqual([self.warehouse_of(s) for s in serials], [None, fixtures.WAREHOUSE, None])
		found = returns_api.get_invoice_for_return(device_id=self.device_id, invoice=invoice.name)
		self.assertEqual(found["items"][0]["serial_nos"], [serials[0], serials[2]])

		again = self.refund(invoice, [serials[1]])
		self.assertIn("was already returned", self.assertValidation(self.push(again), again))
		foreign = self.refund(invoice, self.receive(1))
		self.assertIn("was not sold on this bill", self.assertValidation(self.push(foreign), foreign))

		# the rest without naming them: all that is left
		self.assertOk(self.push(self.refund(invoice, [], qty="-2")))
		self.assertEqual([self.warehouse_of(s) for s in serials], [fixtures.WAREHOUSE] * 3)

	def test_the_piece_finds_its_bill_and_can_be_sold_again(self):
		serials = self.receive(1)
		_payload, invoice = self.sell(serials)
		found = returns_api.get_invoice_for_return(device_id=self.device_id, invoice=serials[0])
		self.assertEqual(found["name"], invoice.name)
		self.assertOk(self.push(self.refund(invoice, serials)))
		_payload, second = self.sell(serials)
		found = returns_api.get_invoice_for_return(device_id=self.device_id, invoice=serials[0])
		self.assertEqual(found["name"], second.name)

	def test_a_return_without_its_bill_is_refused(self):
		frappe.db.set_value("POS Profile", self.profile.name, "crenya_allow_return_without_invoice", 1)
		frappe.db.commit()
		self.addCleanup(frappe.db.commit)
		self.addCleanup(
			frappe.db.set_value,
			"POS Profile",
			self.profile.name,
			"crenya_allow_return_without_invoice",
			0,
		)
		payload = self.payload([self.sale_line(1, [], qty="-1")], is_return=1, remarks="no bill")
		self.assertIn("returned against its bill", self.assertValidation(self.push(payload), payload))

	# lookup

	def test_find_serial(self):
		here = self.receive(1)
		self.assertEqual(self.find(here[0])["status"], "in_stock")
		away = self.find(self.receive(1, self.other)[0])
		self.assertEqual((away["status"], away["warehouse"]), ("other_warehouse", OTHER_WAREHOUSE))
		_payload, invoice = self.sell(here)
		sold = self.find(f" {here[0]} ")
		self.assertEqual(
			(sold["status"], sold["invoice"], sold["sold_on"], sold["item_code"]),
			("sold", invoice.name, str(invoice.posting_date), ITEM),
		)
		self.assertEqual(self.find("NO-SUCH-PIECE")["status"], "unknown")
		self.assertEqual(self.find(None)["status"], "unknown")


# the inherited batch tests run in their own module
for _name in [n for n in dir(BatchCase) if n.startswith("test_")]:
	setattr(TestCrenyaSerials, _name, None)
del BatchCase

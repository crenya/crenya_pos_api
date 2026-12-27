import unittest

import frappe

from crenya_pos_api.sync.buyer import address_text, buyer_values
from crenya_pos_api.sync.errors import SyncError
from crenya_pos_api.sync.validation import validate_customer_payload, validate_invoice_buyer_payload

BUYER = {"name": " Sample  Trading ", "address": "Way 2134, Building 18", "city": "Muscat", "tax_id": None}


class TestBuyer(unittest.TestCase):
	def test_details_are_cleaned_and_required(self):
		data = validate_invoice_buyer_payload({"local_id": "e", "invoice_local_id": "i", "buyer": BUYER})
		self.assertEqual(data["buyer"]["name"], "Sample Trading")
		for key in ("name", "address", "city"):
			with self.assertRaises(SyncError, msg=key):
				validate_invoice_buyer_payload(
					{"local_id": "e", "invoice_local_id": "i", "buyer": {**BUYER, key: " "}}
				)
		with self.assertRaises(SyncError):
			validate_invoice_buyer_payload({"local_id": "e", "invoice_local_id": "i"})

	def test_invoice_fields(self):
		self.assertEqual(buyer_values({}), {})
		self.assertEqual(buyer_values({"full_tax_invoice": 1, "buyer": None}), {"crenya_full_tax_invoice": 1})
		self.assertEqual(buyer_values({"buyer": BUYER})["crenya_buyer_city"], "Muscat")

	def test_customer_without_address(self):
		data = validate_customer_payload({"local_id": "c", "customer_name": "A"})
		self.assertIsNone(data["address"])
		self.assertIsNone(data["city"])

	def test_address_text(self):
		row = frappe._dict(address_line1="Way 2134", address_line2="Al Khuwair", pincode="133")
		self.assertEqual(address_text(row), "Way 2134, Al Khuwair, PC 133")
		self.assertIsNone(address_text(frappe._dict()))

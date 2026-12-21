"""`ensure_expense_doctypes` on a real site: without erptrue_app the four POS Expense doctypes exist
after it, in module Crenya Pos Api, and running it again changes nothing and keeps rows (what a
migrate of bench-0021 does). With erptrue_app installed it does nothing.

crenya_pos_api.tests.test_integration_expense_doctypes
"""

import frappe

try:
	from frappe.tests import IntegrationTestCase as FrappeTestCase
except ImportError:
	from frappe.tests.utils import FrappeTestCase

from crenya_pos_api.setup import expense_doctypes


class TestExpenseDoctypes(FrappeTestCase):
	def test_created_without_erptrue_app_and_idempotent(self):
		if not expense_doctypes.should_ship():
			self.assertEqual(expense_doctypes.ensure_expense_doctypes(), [])
			return
		expense_doctypes.ensure_expense_doctypes()
		for doctype in expense_doctypes.DOCTYPES:
			self.assertEqual(frappe.db.get_value("DocType", doctype, "module"), expense_doctypes.MODULE)
		self.assertTrue(frappe.get_meta("POS Expense").has_field("local_id"))
		name = "_Test Crenya Expense Doctype Category"
		if not frappe.db.exists("POS Expense Category", name):
			frappe.get_doc({"doctype": "POS Expense Category", "category_name": name}).insert()
		expense_doctypes.ensure_expense_doctypes()
		self.assertTrue(frappe.db.exists("POS Expense Category", name))

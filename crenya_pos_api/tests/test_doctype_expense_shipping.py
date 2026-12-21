"""Decision logic of `setup/expense_doctypes.py` (pure python, no site): the POS Expense doctypes are
created only without erptrue_app, and the shipped files are where the importer looks.

Run: `python -m unittest discover -s crenya_pos_api/tests -p 'test_doctype_*.py'`
"""

import glob
import json
import os
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.dirname(HERE)
NAMES = ("POS Expense", "POS Expense Category", "POS Expense Line", "POS Expense Log")


def _module():
	import importlib.util
	import sys

	try:
		import frappe
		import frappe.modules.import_file
	except ImportError:
		# CI's plain-python step has no frappe: stand in for the three names the module touches
		fake = mock.MagicMock()
		fake.scrub = lambda txt: txt.replace(" ", "_").replace("-", "_").lower()
		for name in ("frappe", "frappe.modules", "frappe.modules.import_file"):
			sys.modules[name] = fake if name == "frappe" else mock.MagicMock()
		sys.modules["frappe"].modules = sys.modules["frappe.modules"]
		sys.modules["frappe.modules"].import_file = sys.modules["frappe.modules.import_file"]
	# by file: the package's own imports need a site, this module needs only frappe
	spec = importlib.util.spec_from_file_location(
		"expense_doctypes_under_test", os.path.join(PKG, "setup", "expense_doctypes.py")
	)
	module = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(module)
	return module


class TestExpenseShipping(unittest.TestCase):
	def setUp(self):
		self.m = _module()

	def test_installed_means_not_shipped(self):
		self.assertFalse(self.m.should_ship(["frappe", "erpnext", "erptrue_app", "crenya_pos_api"]))
		self.assertEqual(self.m.ensure_expense_doctypes(["frappe", "erptrue_app"]), [])

	def test_absent_means_shipped(self):
		self.assertTrue(self.m.should_ship(["frappe", "erpnext", "crenya_pos_api"]))

	def test_installed_never_imports(self):
		with mock.patch("frappe.modules.import_file.import_file_by_path") as importer:
			self.m.ensure_expense_doctypes(["erptrue_app"])
		importer.assert_not_called()

	def test_absent_imports_children_first_then_the_parent(self):
		with (
			mock.patch.object(self.m.frappe, "db") as db,
			mock.patch("frappe.modules.import_file.import_file_by_path", return_value=True) as importer,
		):
			db.get_value.return_value = None
			done = self.m.ensure_expense_doctypes(["frappe"])
		self.assertEqual(done, list(self.m.DOCTYPES))
		self.assertEqual(self.m.DOCTYPES[-1], "POS Expense")
		self.assertTrue(all(c.kwargs["force"] is False for c in importer.call_args_list))

	def test_existing_doctypes_of_this_module_are_refreshed_not_dropped(self):
		# bench-0021: the doctypes exist (module Crenya Pos Api) with data; the import is the same
		# idempotent call, and an unchanged file is skipped by Frappe (returns falsy)
		with (
			mock.patch.object(self.m.frappe, "db") as db,
			mock.patch("frappe.modules.import_file.import_file_by_path", return_value=None) as importer,
		):
			db.get_value.return_value = self.m.MODULE
			self.assertEqual(self.m.ensure_expense_doctypes(["frappe"]), [])
		self.assertEqual(importer.call_count, 4)
		db.delete.assert_not_called()
		db.sql.assert_not_called()

	def test_a_doctype_owned_by_another_module_is_left_alone(self):
		with (
			mock.patch.object(self.m.frappe, "db") as db,
			mock.patch("frappe.modules.import_file.import_file_by_path") as importer,
		):
			db.get_value.return_value = "Erptrue App"
			self.assertEqual(self.m.ensure_expense_doctypes(["frappe"]), [])
		importer.assert_not_called()

	def test_files_are_shipped_outside_the_doctype_folders(self):
		for name in NAMES:
			path = self.m.json_path(name)
			self.assertTrue(os.path.exists(path), path)
			with open(path) as f:
				doc = json.load(f)
			self.assertEqual(doc["name"], name)
			self.assertEqual(doc["module"], self.m.MODULE)
		# no JSON in doctype/ for these four, or Frappe would sync them on every site
		self.assertEqual(
			glob.glob(os.path.join(PKG, "crenya_pos_api", "doctype", "pos_expense*", "*.json")), []
		)
		for name in NAMES:
			scrubbed = name.lower().replace(" ", "_")
			self.assertTrue(
				os.path.exists(os.path.join(PKG, "crenya_pos_api", "doctype", scrubbed, f"{scrubbed}.py"))
			)


if __name__ == "__main__":
	unittest.main()

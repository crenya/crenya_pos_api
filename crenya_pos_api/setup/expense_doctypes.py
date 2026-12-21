"""The POS Expense doctypes, created only on a site without erptrue_app (0.17.2).

`POS Expense`, `POS Expense Category`, `POS Expense Line` and `POS Expense Log` come from erptrue_app on
app.crenya.com sites. A plain ERPNext site has no such app, so this app can carry them, but never as
ordinary `doctype/` folders: Frappe would then sync them on every site and two apps would own one
doctype name. The JSON lives in `expense_doctypes/`, and `ensure_expense_doctypes` (after install and
every migrate) imports it only when erptrue_app is not installed. Controllers stay at the usual
`doctype/<name>/<name>.py` path, JSON-less, so a site that already owns these doctypes in module
"Crenya Pos Api" (bench-0021, from the crenya_pos_api_v16 copy) still finds them. Idempotent: the
import is skipped when the stored doctype is as new as the file, and nothing is ever dropped, so rows
that exist stay as they are.
"""

import os

import frappe

OWNER_APP = "erptrue_app"
MODULE = "Crenya Pos Api"
# Children first: POS Expense links to them.
DOCTYPES = ("POS Expense Category", "POS Expense Line", "POS Expense Log", "POS Expense")
SOURCE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "expense_doctypes")


def should_ship(installed_apps=None):
	"""Whether this app creates the doctypes here: only without erptrue_app."""
	apps = frappe.get_installed_apps() if installed_apps is None else installed_apps
	return OWNER_APP not in apps


def json_path(doctype):
	return os.path.join(SOURCE_DIR, f"{frappe.scrub(doctype)}.json")


def _owned_elsewhere(doctype):
	"""A doctype that exists in another module is someone else's: leave it alone."""
	module = frappe.db.get_value("DocType", doctype, "module")
	return bool(module) and module != MODULE


def ensure_expense_doctypes(installed_apps=None):
	"""Import the four doctypes when erptrue_app is absent. Returns the doctypes imported or
	refreshed (an empty list when erptrue_app is installed, or when nothing needed to change)."""
	if not should_ship(installed_apps):
		return []
	from frappe.modules.import_file import import_file_by_path

	done = []
	for doctype in DOCTYPES:
		if _owned_elsewhere(doctype):
			continue
		if import_file_by_path(json_path(doctype), force=False, ignore_version=True):
			done.append(doctype)
	return done

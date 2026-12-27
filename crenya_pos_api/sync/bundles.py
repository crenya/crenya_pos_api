"""The Serial and Batch Bundle of a till's invoice (0.20.1).

ERPNext moves a batch or a serial number through a Serial and Batch Bundle that it makes while the
invoice is submitted, checked against the session user's own rights: a cashier whose only role is
the till's was refused ("Not permitted"). The invoice itself is posted for the device
(sync/invoice_builder.py), so its bundles are too. The role gets no right on the DocType.

Frappe 16 asks twice when a saved document is submitted: `check_permission`, then
`frappe.has_permission` on the document as it was, unless `flags.ignore_permissions` is set. The
first question therefore also sets that flag, on this bundle only (0.20.2).
"""

from contextlib import contextmanager

import frappe

FLAG = "crenya_posts_bundles"
WRAPPED_MARK = "_crenya_bundles"
VOUCHER_TYPE = "Sales Invoice"


def _install():
	"""Wrap the bundle's permission check once; it differs only while FLAG is set."""
	from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import SerialandBatchBundle

	original = SerialandBatchBundle.has_permission
	if getattr(original, WRAPPED_MARK, False):
		return

	def has_permission(self, *args, **kwargs):
		if getattr(frappe.local, FLAG, False) and self.voucher_type == VOUCHER_TYPE:
			self.flags.ignore_permissions = True
			return True
		return original(self, *args, **kwargs)

	setattr(has_permission, WRAPPED_MARK, True)
	SerialandBatchBundle.has_permission = has_permission


@contextmanager
def bundles_posted():
	"""ERPNext makes the bundles of the invoice submitted in this block whatever the user's rights,
	for this request only: the flag lives in `frappe.local` (one request, one thread) and is cleared
	when the block ends, however it ends."""
	_install()
	before = getattr(frappe.local, FLAG, False)
	setattr(frappe.local, FLAG, True)
	try:
		yield
	finally:
		setattr(frappe.local, FLAG, before)

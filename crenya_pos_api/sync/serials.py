"""Serial numbers (0.20.0): the serials a retail till may sell, the checks of a line that names
them, and finding a bill by one.

A till that sells serials pulls `item` with `serials=1` (an item with `has_serial_no` is left out
for every other device) and the `serial_no` entity: the serials in the outlet's warehouse. Each
line of such an item names its pieces in `serial_nos`, one per stock unit; the server puts them on
the invoice row and ERPNext moves exactly those. An item tracked by batch and serial is not sold at
a till.

ERPNext keeps where a piece is on the Serial No (`warehouse`, empty once it left), written without
touching `modified`: the feed therefore follows the warehouse's stock ledger, like the batches'.
"""

import frappe
from frappe.utils import cint

from crenya_pos_api.sync.errors import VALIDATION, SyncError
from crenya_pos_api.utils.dates import format_date
from crenya_pos_api.utils.decimal import as_decimal, format_number

# bootstrap feature: the server takes `serial_nos` on a line, and offers the `serial_no` entity
FEATURE_SERIALS = "serials"
SALES_INVOICE = "Sales Invoice"
SALES_INVOICE_ITEM = "Sales Invoice Item"

IN_STOCK = "in_stock"
OTHER_WAREHOUSE = "other_warehouse"
SOLD = "sold"
NOT_IN_STOCK = "not_in_stock"
UNKNOWN = "unknown"


# pure helpers


def split_serials(text) -> list[str]:
	"""ERPNext's serial text (one per line, older data also comma separated) as a list."""
	parts = (part.strip() for part in (text or "").replace(",", "\n").split("\n"))
	return list(dict.fromkeys(part for part in parts if part))


def line_label(line) -> str:
	return f"Line {line['line_no']} ({line['item_code']})"


def check_serial_counts(lines):
	"""One serial per stock unit, and no piece twice on the invoice."""
	seen = set()
	for line in lines:
		serials = line.get("serial_nos")
		if not serials:
			continue
		units = abs(as_decimal(line["qty"]) * as_decimal(line.get("conversion_factor") or 1))
		if units != len(serials):
			raise SyncError(
				VALIDATION,
				f"{line_label(line)}: {len(serials)} serial numbers for a quantity of {format_number(units)}",
			)
		for serial in serials:
			if serial.casefold() in seen:
				raise SyncError(
					VALIDATION, f"{line_label(line)}: serial number {serial} is on the bill twice"
				)
			seen.add(serial.casefold())


# database


def serial_items(item_codes) -> set:
	"""The items among `item_codes` a till sells by serial number."""
	codes = list(dict.fromkeys(item_codes))
	if not codes:
		return set()
	return set(
		frappe.get_all(
			"Item",
			filters={"name": ["in", codes], "has_serial_no": 1, "has_batch_no": 0},
			pluck="name",
		)
	)


def serials_of_bundles(bundles) -> dict:
	"""{bundle: [serial, ...]} in the bundle's order."""
	bundles = list(dict.fromkeys(name for name in bundles or [] if name))
	if not bundles:
		return {}
	result = {}
	for row in frappe.get_all(
		"Serial and Batch Entry",
		filters={"parent": ["in", bundles], "serial_no": ["is", "set"]},
		fields=["parent", "serial_no"],
		order_by="parent asc, idx asc",
	):
		result.setdefault(row.parent, []).append(row.serial_no)
	return result


def row_serials(rows) -> dict:
	"""The serials of Sales Invoice Item rows (`name, serial_and_batch_bundle, serial_no`): {row: [...]}."""
	bundles = serials_of_bundles(row.get("serial_and_batch_bundle") for row in rows)
	return {
		row["name"]: bundles.get(row.get("serial_and_batch_bundle")) or split_serials(row.get("serial_no"))
		for row in rows
	}


def returned_serials(row_names) -> dict:
	"""The pieces submitted returns already brought back, per original row: {row: {serial, ...}}."""
	names = list(dict.fromkeys(name for name in row_names if name))
	if not names:
		return {}
	child = frappe.qb.DocType(SALES_INVOICE_ITEM)
	parent = frappe.qb.DocType(SALES_INVOICE)
	rows = (
		frappe.qb.from_(child)
		.join(parent)
		.on(parent.name == child.parent)
		.select(child.name, child.sales_invoice_item, child.serial_and_batch_bundle, child.serial_no)
		.where((parent.docstatus == 1) & (parent.is_return == 1) & child.sales_invoice_item.isin(names))
		.run(as_dict=True)
	)
	serials = row_serials(rows)
	result = {}
	for row in rows:
		result.setdefault(row.sales_invoice_item, set()).update(serials[row.name])
	return result


def _last_sale(serial_no, company=None):
	"""The newest submitted sale of the piece ({name, posting_date}), or None."""
	bundle = frappe.qb.DocType("Serial and Batch Bundle")
	entry = frappe.qb.DocType("Serial and Batch Entry")
	invoice = frappe.qb.DocType(SALES_INVOICE)
	child = frappe.qb.DocType(SALES_INVOICE_ITEM)
	query = (
		frappe.qb.from_(entry)
		.join(bundle)
		.on(bundle.name == entry.parent)
		.join(child)
		.on(child.serial_and_batch_bundle == bundle.name)
		.join(invoice)
		.on(invoice.name == child.parent)
		.select(invoice.name, invoice.posting_date)
		.where((entry.serial_no == serial_no) & (invoice.docstatus == 1) & (invoice.is_return == 0))
		.orderby(invoice.posting_date, order=frappe.qb.desc)
		.orderby(invoice.creation, order=frappe.qb.desc)
		.limit(1)
	)
	if company:
		query = query.where(invoice.company == company)
	rows = query.run(as_dict=True)
	return rows[0] if rows else None


def invoice_of_serial(serial_no, company):
	"""The name of the company's newest sale of the piece, or None."""
	sale = _last_sale(serial_no, company)
	return sale.name if sale else None


def find_serial(ctx, serial_no) -> dict:
	"""Where a scanned piece is, for a till that does not hold it. `status`: `in_stock` (here),
	`other_warehouse`, `sold` (with the bill, when it is one of the company), `not_in_stock` or
	`unknown`. Another company's piece is `unknown`."""
	text = (serial_no or "").strip() if isinstance(serial_no, str) else ""
	result = {
		"serial_no": text,
		"status": UNKNOWN,
		"item_code": None,
		"warehouse": None,
		"invoice": None,
		"sold_on": None,
	}
	row = (
		frappe.db.get_value(
			"Serial No", text, ["name", "item_code", "warehouse", "company", "creation"], as_dict=True
		)
		if text
		else None
	)
	if not row or (row.company and row.company != ctx.company):
		return result
	result.update(serial_no=row.name, item_code=row.item_code)
	if row.warehouse:
		here = row.warehouse == ctx.profile.warehouse
		result["status"] = IN_STOCK if here else OTHER_WAREHOUSE
		if not here:
			result["warehouse"] = (
				frappe.db.get_value("Warehouse", row.warehouse, "warehouse_name") or row.warehouse
			)
		return result
	sale = _last_sale(row.name, ctx.company)
	result["status"] = SOLD if sale else NOT_IN_STOCK
	if sale:
		result.update(invoice=sale.name, sold_on=format_date(sale.posting_date))
	return result


def _refuse(line, serial_no, ctx):
	"""Why the piece cannot be sold here, as the line's error."""
	found = find_serial(ctx, serial_no)
	label = f"{line_label(line)}: serial number {serial_no}"
	if found["status"] == SOLD:
		reason = f"was already sold on {found['sold_on']}, bill {found['invoice']}"
	elif found["status"] == OTHER_WAREHOUSE:
		reason = f"is in {found['warehouse']}, not in this outlet"
	elif found["status"] == UNKNOWN:
		reason = "does not exist"
	else:
		reason = "is not in stock"
	raise SyncError(VALIDATION, f"{label} {reason}")


def check_line_serials(ctx, lines, update_stock=True):
	"""A sale's serials: each belongs to its line's item and, when the sale moves stock, is in the
	outlet's warehouse."""
	named = [line for line in lines if line.get("serial_nos")]
	if not named:
		return
	check_serial_counts(named)
	tracked = serial_items(line["item_code"] for line in named)
	wanted = [serial for line in named for serial in line["serial_nos"]]
	known = {
		row.name.casefold(): row
		for row in frappe.get_all(
			"Serial No", filters={"name": ["in", wanted]}, fields=["name", "item_code", "warehouse"]
		)
	}
	for line in named:
		if line["item_code"] not in tracked:
			raise SyncError(VALIDATION, f"{line_label(line)}: the item is not sold by serial number")
		for serial in line["serial_nos"]:
			row = known.get(serial.casefold())
			if row and row.item_code != line["item_code"]:
				raise SyncError(
					VALIDATION, f"{line_label(line)}: serial number {serial} belongs to item {row.item_code}"
				)
			if not row or (update_stock and row.warehouse != ctx.profile.warehouse):
				_refuse(line, serial, ctx)


def refuse_open_return_serials(lines):
	"""A return without its bill cannot say which sale a piece came from."""
	tracked = serial_items(line["item_code"] for line in lines)
	for line in lines:
		if line["item_code"] in tracked:
			raise SyncError(
				VALIDATION, f"{line_label(line)}: an item with a serial number is returned against its bill"
			)


def plan_return_serials(lines, return_rows) -> dict:
	"""The pieces of each return line: {line_no: [serial, ...]}. A line that names none takes all
	that are left of its original row when it returns them all. Lines of items without serials are left out."""
	names = list(dict.fromkeys(return_rows[line["line_no"]] for line in lines))
	rows = frappe.get_all(
		SALES_INVOICE_ITEM,
		filters={"name": ["in", names]},
		fields=["name", "item_code", "serial_and_batch_bundle", "serial_no"],
	)
	tracked = serial_items(row.item_code for row in rows)
	rows = [row for row in rows if row.item_code in tracked]
	if not rows:
		named = next((line for line in lines if line.get("serial_nos")), None)
		if named:
			raise SyncError(VALIDATION, f"{line_label(named)}: the item is not sold by serial number")
		return {}
	sold = row_serials(rows)
	back = returned_serials(sold)
	check_serial_counts(lines)

	plan = {}
	for line in lines:
		row = return_rows[line["line_no"]]
		if not sold.get(row):
			continue
		gone = {serial.casefold() for serial in back.get(row) or ()}
		left = {serial.casefold(): serial for serial in sold[row] if serial.casefold() not in gone}
		units = abs(as_decimal(line["qty"]) * as_decimal(line.get("conversion_factor") or 1))
		wanted = line.get("serial_nos")
		if not wanted:
			if units != len(left):
				# a till older than serial numbers: ERPNext's own return handling, as before
				continue
			wanted = list(left.values())
		for serial in wanted:
			if serial.casefold() not in left:
				state = "was already returned" if serial.casefold() in gone else "was not sold on this bill"
				raise SyncError(VALIDATION, f"{line_label(line)}: serial number {serial} {state}")
		plan[line["line_no"]] = [left[serial.casefold()] for serial in wanted]
	return plan


def set_on_row(row, serials):
	"""ERPNext builds the row's Serial and Batch Bundle from these fields on submit."""
	row["serial_no"] = "\n".join(serials)
	row["use_serial_batch_fields"] = 1


def build_serial_record(row, warehouse) -> dict:
	"""Pull record of one Serial No; `in_stock` 0 tells the till to forget it."""
	return {
		"name": row["name"],
		"item_code": row["item_code"],
		"in_stock": cint(bool(warehouse) and row.get("warehouse") == warehouse),
		"since": format_date(row.get("creation")),
	}

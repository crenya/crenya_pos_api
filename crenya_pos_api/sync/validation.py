"""Structural validation of push events and payloads (no database access; the accepted
aggregate types and operations come from crenya_pos_api.sync.registry).

Everything here raises `SyncError(validation)` with a message naming the bad
field, and returns normalized values (Decimals, ints) for the builders.
"""

import json
import re
import unicodedata
from datetime import date, time
from decimal import Decimal

from crenya_pos_api.sync.credit_terms import parse_days, parse_limit
from crenya_pos_api.sync.errors import VALIDATION, SyncError
from crenya_pos_api.utils.dates import is_db_datetime, parse_iso_utc
from crenya_pos_api.utils.decimal import DecimalParseError, parse_decimal

AGGREGATE_CUSTOMER = "Customer"
AGGREGATE_SALES_INVOICE = "Sales Invoice"
AGGREGATE_SHIFT = "Crenya POS Shift"
AGGREGATE_EXPENSE = "POS Expense"
AGGREGATE_CUSTOMER_PAYMENT = "Customer Payment"
AGGREGATE_CREDIT_FACILITY = "Customer Credit Facility"
# a closed shift's store-control events, in chunks (0.17.0, retail till 0.11.0)
AGGREGATE_CONTROL_LOG = "Crenya POS Control Log"
# a posted bill's customer details, added after the sale (0.19.0)
AGGREGATE_INVOICE_BUYER = "Sales Invoice Buyer"
AGGREGATE_TYPES = (
	AGGREGATE_CUSTOMER,
	AGGREGATE_SALES_INVOICE,
	AGGREGATE_SHIFT,
	AGGREGATE_EXPENSE,
	AGGREGATE_CUSTOMER_PAYMENT,
	AGGREGATE_CREDIT_FACILITY,
	AGGREGATE_CONTROL_LOG,
	AGGREGATE_INVOICE_BUYER,
)
OPERATIONS = ("submit",)

MAX_EVENTS_PER_BATCH = 50
MAX_INVOICE_LINES = 500
MAX_LINE_SERIALS = 500
MAX_ID_LENGTH = 140
MAX_SHIFT_PAYMENT_ROWS = 50
MAX_SHIFT_INVOICE_IDS = 100000
MAX_NOTES_LENGTH = 2000
MAX_PRICING_RULES_PER_LINE = 20
MAX_LINE_NOTES_LENGTH = 500
# Sales Invoice Payment reference_no (Data)
MAX_REFERENCE_LENGTH = 140
# Customer crenya_location (0.15.0): pos-core's LOCATION_MAX
MAX_LOCATION_LENGTH = 140

_EVENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,139}$")
_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME_RE = re.compile(r"^\d{2}:\d{2}:\d{2}(\.\d{1,6})?$")


def _fail(message):
	raise SyncError(VALIDATION, message)


def _decimal(value, field, allow_none=False):
	try:
		return parse_decimal(value, field, allow_none=allow_none)
	except DecimalParseError as e:
		_fail(str(e))


def _required_str(data, key, field=None, max_length=MAX_ID_LENGTH):
	field = field or key
	value = data.get(key)
	if not isinstance(value, str) or not value.strip():
		_fail(f"{field} is required")
	value = value.strip()
	if len(value) > max_length:
		_fail(f"{field} is longer than {max_length} characters")
	return value


def _optional_str(data, key, field=None, max_length=MAX_ID_LENGTH):
	field = field or key
	value = data.get(key)
	if value is None or (isinstance(value, str) and not value.strip()):
		return None
	if not isinstance(value, str):
		_fail(f"{field} must be a string")
	value = value.strip()
	if len(value) > max_length:
		_fail(f"{field} is longer than {max_length} characters")
	return value


def _int(value, field, minimum=None, allow_none=False):
	if value is None and allow_none:
		return None
	if isinstance(value, bool) or not isinstance(value, int):
		if isinstance(value, str) and re.match(r"^-?\d+$", value.strip()):
			value = int(value.strip())
		else:
			_fail(f"{field} must be an integer")
	if minimum is not None and value < minimum:
		_fail(f"{field} must be >= {minimum}")
	return value


def _flag(value, field):
	if value in (0, 1, True, False, None):
		return 1 if value else 0
	if value in ("0", "1"):
		return int(value)
	_fail(f"{field} must be 0 or 1")


def validate_envelope(event):
	"""Validate the event envelope; returns a normalized dict."""
	if not isinstance(event, dict):
		_fail("event must be an object")

	event_id = event.get("event_id")
	if not isinstance(event_id, str) or not _EVENT_ID_RE.match(event_id):
		_fail("event_id is missing or has invalid characters")

	# built-ins (AGGREGATE_TYPES, OPERATIONS) plus the crenya_pos_aggregates hook of other apps
	from crenya_pos_api.sync.registry import aggregates

	handlers = aggregates()
	aggregate_type = event.get("aggregate_type")
	if not isinstance(aggregate_type, str) or aggregate_type not in handlers:
		_fail(f"aggregate_type must be one of {', '.join(handlers)}")

	operation = event.get("operation")
	if operation not in handlers[aggregate_type].operations:
		_fail(f"operation {operation!r} is not supported for {aggregate_type}")

	local_id = _required_str(event, "local_id")
	sequence_no = _int(event.get("sequence_no"), "sequence_no", minimum=0)

	payload_hash = event.get("payload_hash")
	if not isinstance(payload_hash, str) or not _HASH_RE.match(payload_hash.lower()):
		_fail("payload_hash must be a sha256 hex digest")

	payload = event.get("payload")
	if not isinstance(payload, dict):
		_fail("payload must be an object")

	payload_local_id = payload.get("local_id")
	if payload_local_id is not None and payload_local_id != local_id:
		_fail("payload.local_id does not match the event local_id")

	return {
		"event_id": event_id,
		"aggregate_type": aggregate_type,
		"operation": operation,
		"local_id": local_id,
		"sequence_no": sequence_no,
		"payload_hash": payload_hash.lower(),
		"payload": payload,
	}


def validate_customer_payload(payload):
	return {
		"local_id": _required_str(payload, "local_id"),
		"customer_name": _required_str(payload, "customer_name", max_length=140),
		"mobile_no": _optional_str(payload, "mobile_no", max_length=40),
		"email_id": _optional_str(payload, "email_id", max_length=140),
		"tax_id": _optional_str(payload, "tax_id", max_length=40),
		"customer_group": _optional_str(payload, "customer_group"),
		"territory": _optional_str(payload, "territory"),
		# optional (0.15.0, provider settlement NC2): one line the cashier typed, Customer
		# `crenya_location`. Absent (a retail till, a till before 0.15.0): None
		"location": clean_location(payload.get("location")),
		# optional (0.15.0, NC3/NC4): the till manager's House Account grant for this new customer.
		# Only the customer extenders read it; absent: None
		"credit_facility": _validate_credit_facility(payload.get("credit_facility")),
		# optional (0.19.0): the customer's address, for a full tax invoice. Absent: None
		"address": clean_location(payload.get("address"), "address"),
		"city": clean_location(payload.get("city"), "city"),
	}


def _validate_buyer(value):
	"""Optional `buyer` {name, address, city, tax_id}: who a full tax invoice is made out to."""
	if value is None:
		return None
	if not isinstance(value, dict):
		_fail("buyer must be an object")
	buyer = {key: clean_location(value.get(key), f"buyer.{key}") for key in ("name", "address", "city")}
	for key, text in buyer.items():
		if not text:
			_fail(f"buyer.{key} is required")
	buyer["tax_id"] = _optional_str(value, "tax_id", "buyer.tax_id", max_length=40)
	return buyer


def validate_invoice_buyer_payload(payload):
	"""A `Sales Invoice Buyer` event (0.19.0): the bill's local id and its customer details."""
	buyer = _validate_buyer(payload.get("buyer"))
	if not buyer:
		_fail("buyer is required")
	return {
		"local_id": _required_str(payload, "local_id"),
		"invoice_local_id": _required_str(payload, "invoice_local_id"),
		"buyer": buyer,
	}


def _translated(message):
	"""`frappe._` where a site is loaded (a push, a web method), the English text otherwise."""
	try:
		import frappe

		return frappe._(message)
	except Exception:
		return message


# what pos-core's one-line rule refuses besides `char::is_control`: line and paragraph separators
_LINE_SEPARATORS = frozenset({"\u2028", "\u2029"})


def clean_location(value, field="location"):
	"""A customer's location (Customer `crenya_location`): one line of at most 140 characters, the
	till's rule (pos-core LOCATION_MAX / LOCATION_ONE_LINE). Stripped, runs of spaces collapsed to
	one; a control character (a new line, a tab, NUL, ...) or a line / paragraph separator is
	refused. None or blank: None. Shared by the till's Customer payload and the web's New customer;
	raises SyncError(validation)."""
	if value is None or (isinstance(value, str) and not value.strip()):
		return None
	if not isinstance(value, str):
		_fail(_translated("{0} must be a string").format(field))
	if any(unicodedata.category(char) == "Cc" or char in _LINE_SEPARATORS for char in value):
		_fail(_translated("{0} must be one line").format(field))
	value = " ".join(value.split())
	if len(value) > MAX_LOCATION_LENGTH:
		_fail(_translated("{0} is longer than {1} characters").format(field, MAX_LOCATION_LENGTH))
	return value


def _validate_credit_facility(value):
	"""Optional `credit_facility` of a till's new customer: {approved_by, approved_at (ISO-8601
	with an offset)}, as pos-core sends it, and (0.16.0) the optional terms `credit_limit` (a
	decimal string or null) and `credit_days` (0..365 or null). Kept as that dict (any other key is
	dropped) for the customer extenders, which decide whether it switches anything on; nothing
	here grants it. Absent: None. A terms key that is absent stays absent (untouched); present
	null is cleared. `credit_limit` stays the validated decimal STRING (None allowed): the
	outlet's currency is not known here, so the shape and at most 3 decimals (the most any
	currency of the estate has) are checked; the extender re-checks at the outlet's precision
	with `extension.parse_limit(value, money_precision(ctx.currency))`."""
	if value is None:
		return None
	if not isinstance(value, dict):
		_fail("credit_facility must be an object")
	grant = {
		"approved_by": _required_str(value, "approved_by", "credit_facility.approved_by"),
		"approved_at": _required_str(value, "approved_at", "credit_facility.approved_at"),
	}
	try:
		parse_iso_utc(grant["approved_at"])
	except ValueError:
		_fail("credit_facility.approved_at must be an ISO-8601 UTC timestamp, e.g. 2026-10-26T08:15:30Z")
	if "credit_limit" in value:
		raw = value["credit_limit"]
		try:
			parse_limit(raw, 3)
		except ValueError as e:
			_fail(f"credit_facility.credit_limit: {e}")
		grant["credit_limit"] = None if raw is None or not str(raw).strip() else str(raw).strip()
	if "credit_days" in value:
		try:
			grant["credit_days"] = parse_days(value["credit_days"])
		except ValueError as e:
			_fail(f"credit_facility.credit_days: {e}")
	return grant


def _validate_date(value, field):
	if not isinstance(value, str) or not _DATE_RE.match(value):
		_fail(f"{field} must be YYYY-MM-DD")
	try:
		date.fromisoformat(value)
	except ValueError:
		_fail(f"{field} is not a valid date")
	return value


def _validate_time(value, field):
	if not isinstance(value, str) or not _TIME_RE.match(value):
		_fail(f"{field} must be HH:MM:SS")
	try:
		time.fromisoformat(value.split(".")[0])
	except ValueError:
		_fail(f"{field} is not a valid time")
	return value


def _validate_pricing_rules(value, field):
	"""Optional list of Pricing Rule names applied to a line (stored for reporting only)."""
	if value is None:
		return []
	if not isinstance(value, list):
		_fail(f"{field} must be a list")
	if len(value) > MAX_PRICING_RULES_PER_LINE:
		_fail(f"{field} may have at most {MAX_PRICING_RULES_PER_LINE} entries")
	names = []
	for index, name in enumerate(value):
		label = f"{field}[{index}]"
		if not isinstance(name, str) or not name.strip():
			_fail(f"{label} must be a non-empty string")
		name = name.strip()
		if len(name) > MAX_ID_LENGTH:
			_fail(f"{label} is longer than {MAX_ID_LENGTH} characters")
		names.append(name)
	return list(dict.fromkeys(names))


def _validate_serial_nos(value, field):
	if value in (None, []):
		return []
	if not isinstance(value, list):
		_fail(f"{field} must be a list")
	if len(value) > MAX_LINE_SERIALS:
		_fail(f"{field} may have at most {MAX_LINE_SERIALS} serial numbers")
	serials = [_required_str({"serial_no": serial}, "serial_no", field) for serial in value]
	# ERPNext keeps a row's serials as text, one per line (a comma separates them too)
	if any("\n" in serial or "," in serial for serial in serials):
		_fail(f"{field} has a serial number with a comma or a line break")
	return serials


def _validate_item(row, index, is_return):
	label = f"items[{index}]"
	if not isinstance(row, dict):
		_fail(f"{label} must be an object")

	qty = _decimal(row.get("qty"), f"{label}.qty")
	if qty == 0:
		_fail(f"{label}.qty must not be zero")
	if is_return and qty > 0:
		_fail(f"{label}.qty must be negative on a return")
	if not is_return and qty < 0:
		_fail(f"{label}.qty must be positive on a sale")

	rate = _decimal(row.get("rate"), f"{label}.rate")
	if rate < 0:
		_fail(f"{label}.rate must not be negative")

	conversion_factor = _decimal(row.get("conversion_factor"), f"{label}.conversion_factor", allow_none=True)
	if conversion_factor is None:
		conversion_factor = parse_decimal("1")
	if conversion_factor <= 0:
		_fail(f"{label}.conversion_factor must be positive")

	price_list_rate = _decimal(row.get("price_list_rate"), f"{label}.price_list_rate", allow_none=True)
	if price_list_rate is not None and price_list_rate < 0:
		_fail(f"{label}.price_list_rate must not be negative")

	discount_percentage = _decimal(
		row.get("discount_percentage"), f"{label}.discount_percentage", allow_none=True
	)
	if discount_percentage is not None and not (0 <= discount_percentage <= 100):
		_fail(f"{label}.discount_percentage must be between 0 and 100")

	amount = _decimal(row.get("amount"), f"{label}.amount", allow_none=True)

	against_line_no = _int(row.get("against_line_no"), f"{label}.against_line_no", minimum=1, allow_none=True)
	against_row_name = _optional_str(row, "against_row_name", f"{label}.against_row_name")
	if not is_return and (against_line_no or against_row_name):
		_fail(f"{label} references an original row but the invoice is not a return")

	return {
		"line_no": _int(row.get("line_no", index + 1), f"{label}.line_no", minimum=1),
		"item_code": _required_str(row, "item_code", f"{label}.item_code"),
		"item_name": _optional_str(row, "item_name", f"{label}.item_name", max_length=500),
		"qty": qty,
		"uom": _optional_str(row, "uom", f"{label}.uom"),
		"conversion_factor": conversion_factor,
		"price_list_rate": price_list_rate,
		"discount_percentage": discount_percentage,
		"rate": rate,
		"amount": amount,
		"item_tax_template": _optional_str(row, "item_tax_template", f"{label}.item_tax_template"),
		"against_line_no": against_line_no,
		"against_row_name": against_row_name,
		# optional: tills without promotions omit both keys
		"pricing_rules": _validate_pricing_rules(row.get("pricing_rules"), f"{label}.pricing_rules"),
		"is_free_item": _flag(row.get("is_free_item"), f"{label}.is_free_item"),
		# optional: tills without batch support omit it; one batch per line (the till splits lines)
		"batch_no": _optional_str(row, "batch_no", f"{label}.batch_no"),
		# optional (0.20.0): the pieces of an item sold by serial number, one per stock unit
		"serial_nos": _validate_serial_nos(row.get("serial_nos"), f"{label}.serial_nos"),
		# optional (protocol 2): free text for the line (kitchen notes, free modifiers) and the
		# line it belongs to (a priced modifier under its dish); used by invoice extenders
		"notes": _optional_str(row, "notes", f"{label}.notes", max_length=MAX_LINE_NOTES_LENGTH),
		"parent_line_no": _int(
			row.get("parent_line_no"), f"{label}.parent_line_no", minimum=1, allow_none=True
		),
	}


def _validate_payments(payments, is_return):
	if payments is None:
		payments = []
	if not isinstance(payments, list):
		_fail("payments must be a list")

	merged = {}
	references = {}
	for index, row in enumerate(payments):
		label = f"payments[{index}]"
		if not isinstance(row, dict):
			_fail(f"{label} must be an object")
		mode = _required_str(row, "mode_of_payment", f"{label}.mode_of_payment")
		amount = _decimal(row.get("amount"), f"{label}.amount")
		if is_return and amount > 0:
			_fail(f"{label}.amount must be negative on a return")
		if not is_return and amount < 0:
			_fail(f"{label}.amount must not be negative on a sale")
		# optional: terminal RRN / UTR / approval code
		reference = _optional_str(row, "reference_no", f"{label}.reference_no", MAX_REFERENCE_LENGTH)
		merged[mode] = merged.get(mode, parse_decimal("0")) + amount
		mode_references = references.setdefault(mode, [])
		if reference and reference not in mode_references:
			mode_references.append(reference)

	result = []
	for mode, amount in merged.items():
		# one ERPNext payment row per mode: several terminal payments keep all their references
		reference = ", ".join(references[mode]) or None
		if reference and len(reference) > MAX_REFERENCE_LENGTH:
			_fail(
				f"payments of {mode}: reference numbers are longer than {MAX_REFERENCE_LENGTH} "
				"characters together"
			)
		result.append({"mode_of_payment": mode, "amount": amount, "reference_no": reference})
	return result


CLIENT_TOTAL_FIELDS = (
	"net_total",
	"total_taxes",
	"grand_total",
	"rounding_adjustment",
	"rounded_total",
	"paid_amount",
)


def _validate_client_totals(totals):
	if not isinstance(totals, dict):
		_fail("client_totals is required")
	result = {}
	for field in CLIENT_TOTAL_FIELDS:
		result[field] = _decimal(
			totals.get(field), f"client_totals.{field}", allow_none=field != "grand_total"
		)
	return result


MAX_LOYALTY_POINTS = 10**9


def _validate_loyalty(value, is_return):
	"""Optional `loyalty: {points, amount}` redemption; None when absent."""
	if value is None:
		return None
	if not isinstance(value, dict):
		_fail("loyalty must be an object")
	if is_return:
		_fail("loyalty points cannot be redeemed on a return")
	points = _int(value.get("points"), "loyalty.points", minimum=1)
	if points > MAX_LOYALTY_POINTS:
		_fail(f"loyalty.points must be at most {MAX_LOYALTY_POINTS}")
	amount = _decimal(value.get("amount"), "loyalty.amount")
	if amount <= 0:
		_fail("loyalty.amount must be positive")
	return {"points": points, "amount": amount}


def _validate_on_account(value, is_return):
	"""Optional `on_account`: the unpaid part of a sale, a decimal >= 0 (its decimals are checked
	against the currency by the builder). A return carries none."""
	amount = _decimal(value, "on_account", allow_none=True)
	if amount is None:
		return Decimal(0)
	if amount < 0:
		_fail("on_account must not be negative")
	if amount and is_return:
		_fail("on_account is only allowed on a sale")
	return amount


def _validate_credit_offset(value, is_return, original):
	"""Optional `credit_offset`: the part of a return credited to the customer's account, a decimal
	>= 0 on a return of an invoice (at most the return's total, checked by the builder)."""
	amount = _decimal(value, "credit_offset", allow_none=True)
	if amount is None:
		return Decimal(0)
	if amount < 0:
		_fail("credit_offset must not be negative")
	if amount and not is_return:
		_fail("credit_offset is only allowed on a return")
	if amount and not original:
		_fail("credit_offset needs the invoice the return is against")
	return amount


def _validate_credit_customer_as_of(value, is_return):
	"""Optional `credit_customer_as_of` (0.14.0, restaurant D6, R5): on a sale, the `modified` of the
	customer's record the till pulled last, echoed as the pull sent it (the database form
	"YYYY-MM-DD HH:MM:SS.ffffff", the server's clock) or an ISO-8601 timestamp with an offset. Kept as
	the stripped string for the invoice extenders; absent: None. A value that is neither is passed on
	as None too, never refused here: the meal was eaten (C5), and the extender's rule for a missing
	as_of decides. A return carries none."""
	if value is None or (isinstance(value, str) and not value.strip()):
		return None
	if is_return:
		_fail("credit_customer_as_of is only allowed on a sale")
	if not isinstance(value, str):
		return None
	value = value.strip()
	if is_db_datetime(value):
		return value
	try:
		parse_iso_utc(value)
	except ValueError:
		return None
	return value


def _validate_approval(value, is_return):
	"""Optional `approval` (0.14.0, restaurant D8, R4): on a return, the manager's approval of it,
	{action, approved_by, approved_at (ISO-8601 with an offset)}. Kept as that dict of stripped
	strings for the invoice extenders, which decide what it allows; absent: None. A sale carries
	none."""
	if value is None:
		return None
	if not is_return:
		_fail("approval is only allowed on a return")
	if not isinstance(value, dict):
		_fail("approval must be an object")
	approval = {
		"action": _required_str(value, "action", "approval.action"),
		"approved_by": _required_str(value, "approved_by", "approval.approved_by"),
		"approved_at": _required_str(value, "approved_at", "approval.approved_at"),
	}
	try:
		parse_iso_utc(approval["approved_at"])
	except ValueError:
		_fail("approval.approved_at must be an ISO-8601 UTC timestamp, e.g. 2026-09-29T12:05:00Z")
	return approval


def _validate_parent_lines(lines):
	"""parent_line_no names another line of the invoice, and parents never loop."""
	parents = {line["line_no"]: line["parent_line_no"] for line in lines}
	for index, line in enumerate(lines):
		parent = line["parent_line_no"]
		if parent is None:
			continue
		if parent == line["line_no"]:
			_fail(f"items[{index}].parent_line_no must not be the line itself")
		if parent not in parents:
			_fail(f"items[{index}].parent_line_no {parent} is not a line_no of this invoice")
		seen = {line["line_no"]}
		while parent is not None:
			if parent in seen:
				_fail(f"items[{index}].parent_line_no forms a loop")
			seen.add(parent)
			parent = parents.get(parent)


def _validate_extensions(value):
	"""Optional `extensions: {app_name: {...}}`: data of other apps' invoice extenders.

	Core only checks that it is an object; each extender validates its own entry. It is part
	of the hashed payload, so a retried event carries exactly the same extension data."""
	if value is None:
		return {}
	if not isinstance(value, dict):
		_fail("extensions must be an object")
	return value


def is_open_return(data):
	"""A return that names no original invoice (a return without an invoice)."""
	return bool(data["is_return"]) and not (data["return_against"] or data["return_against_local_id"])


def _validate_open_return(lines, remarks):
	"""Return without an invoice: no original rows to point at, and the reason is required."""
	for index, line in enumerate(lines):
		if line["against_line_no"] or line["against_row_name"]:
			_fail(f"items[{index}] references an original row but the return names no original invoice")
	if not remarks:
		_fail("remarks (the return reason) is required on a return without an invoice")


def validate_invoice_payload(payload):
	"""Validate a Sales Invoice payload; returns a normalized dict."""
	is_return = _flag(payload.get("is_return"), "is_return")

	items = payload.get("items")
	if not isinstance(items, list) or not items:
		_fail("items must be a non-empty list")
	if len(items) > MAX_INVOICE_LINES:
		_fail(f"an invoice may have at most {MAX_INVOICE_LINES} lines")

	lines = [_validate_item(row, index, is_return) for index, row in enumerate(items)]
	line_numbers = [line["line_no"] for line in lines]
	if len(set(line_numbers)) != len(line_numbers):
		_fail("items[].line_no must be unique")
	_validate_parent_lines(lines)

	return_against = _optional_str(payload, "return_against")
	return_against_local_id = _optional_str(payload, "return_against_local_id")
	if not is_return and (return_against or return_against_local_id):
		_fail("return_against is only allowed on a return")

	remarks = _optional_str(payload, "remarks", max_length=2000)
	if is_return and not (return_against or return_against_local_id):
		_validate_open_return(lines, remarks)
	on_account = _validate_on_account(payload.get("on_account"), is_return)
	credit_offset = _validate_credit_offset(
		payload.get("credit_offset"), is_return, return_against or return_against_local_id
	)

	return {
		"local_id": _required_str(payload, "local_id"),
		"offline_number": _optional_str(payload, "offline_number"),
		"pos_profile": _required_str(payload, "pos_profile"),
		"company": _required_str(payload, "company"),
		"customer": _optional_str(payload, "customer"),
		"customer_local_id": _optional_str(payload, "customer_local_id"),
		"posting_date": _validate_date(payload.get("posting_date"), "posting_date"),
		"posting_time": _validate_time(payload.get("posting_time"), "posting_time"),
		"currency": _optional_str(payload, "currency"),
		"is_return": is_return,
		"return_against": return_against,
		"return_against_local_id": return_against_local_id,
		"taxes_and_charges": _optional_str(payload, "taxes_and_charges"),
		"buyer_vatin": _optional_str(payload, "buyer_vatin", max_length=40),
		"cashier": _optional_str(payload, "cashier"),
		"remarks": remarks,
		# optional: tills older than shift support omit the key
		"shift_local_id": _optional_str(payload, "shift_local_id"),
		"items": lines,
		"payments": _validate_payments(payload.get("payments"), is_return),
		"client_totals": _validate_client_totals(payload.get("client_totals")),
		# optional: tills without loyalty support omit the key
		"loyalty": _validate_loyalty(payload.get("loyalty"), is_return),
		# optional (0.13.0): the part of a sale left unpaid, on the customer's account; the part of
		# a return credited to the customer's account. Absent (a till before crenya pos 0.10.0): 0
		"on_account": on_account,
		"credit_offset": credit_offset,
		# optional (protocol 2): passed as is to crenya_pos_invoice_extenders
		"extensions": _validate_extensions(payload.get("extensions")),
		# optional (0.14.0), read by the invoice extenders only (crenya_restaurant's House Account
		# rules): a sale's credit_customer_as_of, a return's manager approval. Absent: None
		"credit_customer_as_of": _validate_credit_customer_as_of(
			payload.get("credit_customer_as_of"), is_return
		),
		"approval": _validate_approval(payload.get("approval"), is_return),
		# optional (0.19.0): the bill is a full tax invoice, and who it is made out to (absent until
		# the cashier adds the details)
		"full_tax_invoice": _flag(payload.get("full_tax_invoice"), "full_tax_invoice"),
		"buyer": _validate_buyer(payload.get("buyer")),
	}


def _validate_utc_datetime(value, field):
	if value is None or (isinstance(value, str) and not value.strip()):
		_fail(f"{field} is required")
	try:
		return parse_iso_utc(value)
	except ValueError:
		_fail(f"{field} must be an ISO-8601 UTC timestamp, e.g. 2026-09-29T12:05:00Z")


def _validate_shift_payments(payments):
	if payments is None:
		payments = []
	if not isinstance(payments, list):
		_fail("payments must be a list")
	if len(payments) > MAX_SHIFT_PAYMENT_ROWS:
		_fail(f"a shift may have at most {MAX_SHIFT_PAYMENT_ROWS} payment rows")

	rows = []
	seen = set()
	for index, row in enumerate(payments):
		label = f"payments[{index}]"
		if not isinstance(row, dict):
			_fail(f"{label} must be an object")
		mode = _required_str(row, "mode_of_payment", f"{label}.mode_of_payment")
		if mode in seen:
			_fail(f"{label}.mode_of_payment {mode} appears more than once")
		seen.add(mode)
		expected = _decimal(row.get("expected"), f"{label}.expected")
		counted = _decimal(row.get("counted"), f"{label}.counted")
		difference = _decimal(row.get("difference"), f"{label}.difference", allow_none=True)
		if difference is None:
			difference = counted - expected
		# optional: tills before 0.10.0 send no paid_out; cash rows of newer tills do
		paid_out = _decimal(row.get("paid_out", 0), f"{label}.paid_out", allow_none=True)
		if paid_out is None:
			paid_out = Decimal(0)
		if paid_out < 0:
			_fail(f"{label}.paid_out must not be negative")
		# optional (0.13.0): money received on account in this mode; tills before crenya pos 0.10.0 send none
		received = _decimal(row.get("received", 0), f"{label}.received", allow_none=True)
		if received is None:
			received = Decimal(0)
		if received < 0:
			_fail(f"{label}.received must not be negative")
		rows.append(
			{
				"mode_of_payment": mode,
				"expected": expected,
				"counted": counted,
				"difference": difference,
				"paid_out": paid_out,
				"received": received,
			}
		)
	return rows


def _validate_invoice_local_ids(value):
	if value is None:
		return []
	if not isinstance(value, list):
		_fail("invoice_local_ids must be a list")
	if len(value) > MAX_SHIFT_INVOICE_IDS:
		_fail(f"invoice_local_ids may have at most {MAX_SHIFT_INVOICE_IDS} entries")
	result = []
	for index, local_id in enumerate(value):
		field = f"invoice_local_ids[{index}]"
		if not isinstance(local_id, str) or not local_id.strip():
			_fail(f"{field} must be a non-empty string")
		local_id = local_id.strip()
		if len(local_id) > MAX_ID_LENGTH:
			_fail(f"{field} is longer than {MAX_ID_LENGTH} characters")
		result.append(local_id)
	return list(dict.fromkeys(result))


# the counted store controls of a shift (0.11.0): {key: amount too} in payload order
STORE_CONTROL_AMOUNTS = ("line_voids", "bill_clears")
STORE_CONTROL_COUNTS = ("no_sales", "approvals")


def validate_store_controls(value):
	"""A shift's optional `store_controls`: {line_voids: {count, amount}, bill_clears: {count,
	amount}, no_sales, approvals}. Absent (a crenya pos till before 0.9.0, e.g. 0.8.0; the key is new in this
	server's 0.11.0) or a missing key is zero. Counts
	are whole numbers >= 0, amounts decimals >= 0 (their decimals are checked against the
	currency by the shift builder)."""
	if value is None:
		value = {}
	if not isinstance(value, dict):
		_fail("store_controls must be an object")
	result = {}
	for key in STORE_CONTROL_AMOUNTS:
		row = value.get(key)
		if row is None:
			row = {}
		if not isinstance(row, dict):
			_fail(f"store_controls.{key} must be an object")
		amount = _decimal(row.get("amount", 0), f"store_controls.{key}.amount", allow_none=True) or Decimal(0)
		if amount < 0:
			_fail(f"store_controls.{key}.amount must not be negative")
		result[key] = {
			"count": _int(row.get("count", 0), f"store_controls.{key}.count", minimum=0, allow_none=True)
			or 0,
			"amount": amount,
		}
	for key in STORE_CONTROL_COUNTS:
		result[key] = _int(value.get(key, 0), f"store_controls.{key}", minimum=0, allow_none=True) or 0
	return result


ON_ACCOUNT_COUNTS = ("sales_count", "received_count")
ON_ACCOUNT_AMOUNTS = ("sales_amount", "returned_amount", "received_amount")


def validate_on_account_summary(value):
	"""A shift's optional `on_account`: {sales_count, sales_amount, returned_amount, received_count,
	received_amount}. Absent, or a missing key, is zero (a till before crenya pos 0.10.0 sends none).
	Counts are whole numbers >= 0, amounts decimals >= 0 (their decimals are checked against the
	currency by the shift builder)."""
	if value is None:
		value = {}
	if not isinstance(value, dict):
		_fail("on_account must be an object")
	result = {}
	for key in ON_ACCOUNT_COUNTS:
		result[key] = _int(value.get(key, 0), f"on_account.{key}", minimum=0, allow_none=True) or 0
	for key in ON_ACCOUNT_AMOUNTS:
		amount = _decimal(value.get(key, 0), f"on_account.{key}", allow_none=True) or Decimal(0)
		if amount < 0:
			_fail(f"on_account.{key} must not be negative")
		result[key] = amount
	return result


def validate_shift_payload(payload):
	"""Validate a closed Crenya POS Shift payload; returns a normalized dict.

	`opened_at` / `closed_at` come back as aware UTC datetimes; the builder converts
	them to the site time zone.
	"""
	opened_at = _validate_utc_datetime(payload.get("opened_at"), "opened_at")
	closed_at = _validate_utc_datetime(payload.get("closed_at"), "closed_at")
	if closed_at < opened_at:
		_fail("closed_at must not be before opened_at")

	opening_float = _decimal(payload.get("opening_float"), "opening_float")
	if opening_float < 0:
		_fail("opening_float must not be negative")

	return {
		"local_id": _required_str(payload, "local_id"),
		"shift_number": _required_str(payload, "shift_number"),
		"pos_profile": _required_str(payload, "pos_profile"),
		"company": _required_str(payload, "company"),
		"cashier": _optional_str(payload, "cashier"),
		"opened_at": opened_at,
		"closed_at": closed_at,
		"opening_float": opening_float,
		"sales_count": _int(payload.get("sales_count"), "sales_count", minimum=0),
		"returns_count": _int(payload.get("returns_count"), "returns_count", minimum=0),
		"sales_total": _decimal(payload.get("sales_total"), "sales_total"),
		"returns_total": _decimal(payload.get("returns_total"), "returns_total"),
		"net_total": _decimal(payload.get("net_total"), "net_total"),
		"tax_total": _decimal(payload.get("tax_total"), "tax_total"),
		"payments": _validate_shift_payments(payload.get("payments")),
		# optional: tills before 0.10.0 send no expense_count
		"expense_count": _int(payload.get("expense_count", 0), "expense_count", minimum=0, allow_none=True)
		or 0,
		"invoice_local_ids": _validate_invoice_local_ids(payload.get("invoice_local_ids")),
		"notes": _optional_str(payload, "notes", max_length=MAX_NOTES_LENGTH),
		# optional since 0.11.0: tills before crenya pos 0.9.0 (e.g. 0.8.0) send no store_controls (zeros)
		"store_controls": validate_store_controls(payload.get("store_controls")),
		# optional since 0.13.0: credit sales and receipts of the shift (zeros when absent)
		"on_account": validate_on_account_summary(payload.get("on_account")),
	}


# a Crenya POS Control Log chunk (0.17.0): at most this many events, each one's `detail` at most
# this many bytes as JSON (the till cuts it), and amounts at most this many decimals as written
# (OMR, KWD and BHD have 3; the currency's own precision is checked when the chunk is stored)
MAX_CONTROL_EVENTS = 200
MAX_CONTROL_DETAIL_BYTES = 2048
MAX_CONTROL_DECIMALS = 3
MAX_CONTROL_TEXT_LENGTH = 500
_CONTROL_EVENT_TYPE_RE = re.compile(r"^[a-z_]{1,40}$")


def _written_decimals(value) -> int:
	"""How many decimals a Decimal carries as written ("1.2500" -> 4, "2" -> 0)."""
	exponent = value.as_tuple().exponent
	return -exponent if isinstance(exponent, int) and exponent < 0 else 0


def _control_event(row, index):
	label = f"events[{index}]"
	if not isinstance(row, dict):
		_fail(f"{label} must be an object")
	event_type = row.get("event_type")
	if not isinstance(event_type, str) or not _CONTROL_EVENT_TYPE_RE.match(event_type):
		_fail(f"{label}.event_type must be lower case letters and _ (at most 40)")
	amount = _decimal(row.get("amount"), f"{label}.amount", allow_none=True)
	if amount is not None and _written_decimals(amount) > MAX_CONTROL_DECIMALS:
		_fail(f"{label}.amount {row.get('amount')} has more than {MAX_CONTROL_DECIMALS} decimals")
	detail = row.get("detail")
	if detail is not None and not isinstance(detail, dict):
		_fail(f"{label}.detail must be an object")
	detail_json = None
	if detail:
		detail_json = json.dumps(detail, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
		if len(detail_json.encode("utf-8")) > MAX_CONTROL_DETAIL_BYTES:
			_fail(f"{label}.detail is larger than {MAX_CONTROL_DETAIL_BYTES} bytes")
	return {
		"seq": _int(row.get("seq"), f"{label}.seq", minimum=0),
		# a type this server does not know is stored as is (never refuse what the till did)
		"event_type": event_type,
		"at": _validate_utc_datetime(row.get("at"), f"{label}.at"),
		"actor": _optional_str(row, "actor", f"{label}.actor"),
		"approver": _optional_str(row, "approver", f"{label}.approver"),
		"action": _optional_str(row, "action", f"{label}.action"),
		"subject": _optional_str(row, "subject", f"{label}.subject", max_length=MAX_CONTROL_TEXT_LENGTH),
		"amount": amount,
		"item_code": _optional_str(row, "item_code", f"{label}.item_code"),
		"line_no": _int(row.get("line_no"), f"{label}.line_no", minimum=0, allow_none=True),
		"reason": _optional_str(row, "reason", f"{label}.reason", max_length=MAX_CONTROL_TEXT_LENGTH),
		"outside_shift": _flag(row.get("outside_shift"), f"{label}.outside_shift"),
		"detail": detail_json,
	}


def validate_control_log_payload(payload):
	"""A Crenya POS Control Log chunk (pure; SyncError VALIDATION otherwise): `local_id`
	("<shift_local_id>:<chunk>"), `shift_local_id`, `pos_profile`, `chunk` of `chunks` and at most
	MAX_CONTROL_EVENTS `events` {seq, event_type, at, actor, approver, action, subject, amount,
	item_code, line_no, reason, outside_shift, detail}. Event times come back as aware UTC datetimes,
	amounts as Decimals, `detail` as compact JSON text (or None)."""
	if not isinstance(payload, dict):
		_fail("payload must be an object")
	chunk = _int(payload.get("chunk"), "chunk", minimum=1)
	chunks = _int(payload.get("chunks"), "chunks", minimum=1)
	if chunk > chunks:
		_fail("chunk must not be greater than chunks")
	events = payload.get("events")
	if events is None:
		events = []
	if not isinstance(events, list):
		_fail("events must be a list")
	if len(events) > MAX_CONTROL_EVENTS:
		_fail(f"a control log chunk may have at most {MAX_CONTROL_EVENTS} events")
	return {
		"local_id": _required_str(payload, "local_id"),
		"shift_local_id": _required_str(payload, "shift_local_id"),
		"pos_profile": _required_str(payload, "pos_profile"),
		"chunk": chunk,
		"chunks": chunks,
		"events": [_control_event(row, index) for index, row in enumerate(events)],
	}

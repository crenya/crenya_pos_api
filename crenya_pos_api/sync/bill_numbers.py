"""One bill number series per outlet (0.18.0): the number a till prints is the invoice's name.

A POS Profile's `crenya_bill_series` ("GS-") switches it on. Its bills are GS-000001, GS-000002...
whichever till makes them, and `invoice_name` names the Sales Invoice with the number printed.
Outlets that carry the same series share it. Empty: nothing changes.

**Who counts.** ERPNext's own counter of the series (`tabSeries`) is the only source, so an invoice
made at the desk with the naming series `GS-.######` is one of the same series and never a duplicate.
A number given to a till is a `Crenya Bill Number` row until its bill is posted. The row's device is
the till that holds it (a branch master, for the tills paired with it); a row without a device is free
and goes out before a new number is made, so numbers handed back leave no gap.

**`take`**, the one call. The till sends every number it holds: `free` (unused) and `busy` (on a bill
that is not posted yet, or lent to a paired till). It answers what the till holds from now on.

- The only till of a series holds a long run and uses it in order, connected or not.
- With several tills each asks for the next number at the moment of payment (`live`), so the bills
  run in one order, and keeps a short reserve for when it cannot reach the server.

A number the till does not name was lost with an unread answer, or handed back: it is given again or
freed. That needs the calls in order, so each carries a rising `rev` and one that comes late is refused
(`stale`): it must not free what a later call gave.

A disabled till's numbers are freed. A till never stops selling for want of a number: it prints its own
(OFF-D01-000001), and that too becomes the invoice's name.
"""

import re

import frappe
from frappe import _
from frappe.utils import cint, cstr

from crenya_pos_api.setup.install import BILL_SERIES_FIELD
from crenya_pos_api.sync.context import DEVICE_DOCTYPE
from crenya_pos_api.sync.errors import InvalidRequestError, raise_api_error

NUMBER_DOCTYPE = "Crenya Bill Number"
DIGITS = 6
# the longest run the only till of a series holds, and the most one of several does (a till asks
# for SHARED_HOLD; a branch master, which lends to the tills paired with it, for more)
MAX_HOLD = 500
SHARED_HOLD = 20
SHARED_MAX = 200
# a till names at most this many numbers: its run, and bills of a long time offline
MAX_NAMED = 5000
# capital letters, digits, - and /; with the digits at most 16 characters (India's GST limit)
_SERIES_RE = re.compile(r"^[A-Z0-9][A-Z0-9/-]{0,9}$")


def clean_series(value) -> str:
	"""The series as stored: "gs" -> "GS-" (pure). Raises ValueError with what is wrong. It ends in
	- or /, so "GS1" and "GS" can never make the same number."""
	series = cstr(value).strip().upper()
	if not series:
		return ""
	if series[-1] not in "-/":
		series += "-"
	if not _SERIES_RE.match(series):
		raise ValueError("use at most 9 letters or digits, with - or / between them")
	if series.startswith("OFF-"):
		raise ValueError("OFF- is the tills' own number")
	return series


def number(series, seq) -> str:
	return f"{series}{seq:0{DIGITS}d}"


def pos_profile_validate(doc, method=None):
	if not doc.meta.has_field(BILL_SERIES_FIELD):
		return
	try:
		doc.set(BILL_SERIES_FIELD, clean_series(doc.get(BILL_SERIES_FIELD)))
	except ValueError as e:
		frappe.throw(_("Bill number series: {0}").format(_(str(e))))


def _ready():
	"""False on a site whose last deploy skipped `bench migrate`."""
	return bool(
		frappe.db.table_exists(NUMBER_DOCTYPE) and frappe.get_meta(DEVICE_DOCTYPE).has_field("bill_series")
	)


def _others(series, device_id) -> bool:
	return bool(
		frappe.db.exists(DEVICE_DOCTYPE, {"bill_series": series, "enabled": 1, "name": ["!=", device_id]})
	)


def bootstrap(ctx) -> dict | None:
	series = cstr(ctx.profile.get(BILL_SERIES_FIELD))
	if not series or not _ready():
		return None
	return {"series": series, "digits": DIGITS, "shared": _others(series, ctx.device_id)}


def _named(value, label) -> set:
	value = frappe.parse_json(value) if isinstance(value, str) else value
	if value is None:
		return set()
	if (
		not isinstance(value, list)
		or len(value) > MAX_NAMED
		or not all(isinstance(seq, int) and not isinstance(seq, bool) and seq > 0 for seq in value)
	):
		raise_api_error(InvalidRequestError, f"{label} must be a list of at most {MAX_NAMED} numbers")
	return set(value)


def _lock(series):
	"""Every `take` of a series waits here. The commit first: under REPEATABLE READ the reads after
	the wait would else see the rows as they were before it."""
	frappe.db.commit()
	frappe.db.sql("insert ignore into `tabSeries` (`name`, `current`) values (%s, 0)", (series,))
	frappe.db.commit()
	return cint(
		frappe.db.sql("select `current` from `tabSeries` where `name` = %s for update", (series,))[0][0]
	)


def _held(series, device_id) -> set:
	return set(
		frappe.get_all(
			NUMBER_DOCTYPE, filters={"series": series, "device": device_id}, pluck="seq", limit_page_length=0
		)
	)


def _give(series, seqs, device_id):
	if seqs:
		frappe.db.set_value(
			NUMBER_DOCTYPE,
			{"name": ["in", [number(series, seq) for seq in seqs]]},
			"device",
			device_id,
			update_modified=False,
		)


def _free_disabled(series):
	holders = frappe.get_all(
		NUMBER_DOCTYPE,
		filters={"series": series, "device": ["is", "set"]},
		pluck="device",
		distinct=True,
		order_by=None,
	)
	gone = set(holders) - set(
		frappe.get_all(DEVICE_DOCTYPE, filters={"name": ["in", holders or [""]], "enabled": 1}, pluck="name")
	)
	for device in gone:
		_give(series, _held(series, device), None)


def _make(series, current, count, device_id) -> list:
	"""`count` new numbers after `current`, skipping a name an invoice already has."""
	made = []
	while len(made) < count:
		batch = {number(series, seq): seq for seq in range(current + 1, current + 1 + count - len(made))}
		current += len(batch)
		used = set(frappe.get_all("Sales Invoice", filters={"name": ["in", list(batch)]}, pluck="name"))
		made += [seq for name, seq in batch.items() if name not in used]
	if made:
		frappe.db.sql("update `tabSeries` set `current` = %s where `name` = %s", (current, series))
		now, user = frappe.utils.now(), frappe.session.user
		frappe.db.bulk_insert(
			NUMBER_DOCTYPE,
			["name", "number", "series", "seq", "device", "creation", "modified", "owner", "modified_by"],
			[
				(number(series, seq), number(series, seq), series, seq, device_id, now, now, user, user)
				for seq in made
			],
		)
	return made


def take(ctx, rev, series=None, free=None, busy=None, live=0, want=0) -> dict:
	"""See the module docstring. `series` is the one `free` and `busy` are of; `want` the run the till
	would hold. Answers {series, digits, shared, hold, free, busy, live}: all it holds from now on."""
	rev = cint(rev)
	if rev <= 0:
		raise_api_error(InvalidRequestError, "rev must be a positive number")
	free, busy = _named(free, "free"), _named(busy, "busy")
	own = cstr(ctx.profile.get(BILL_SERIES_FIELD))
	if not own or not _ready():
		return {"series": None}
	device_id = ctx.device_id
	if series != own:
		# the outlet's series changed: what the till holds is of the old one
		free, busy = set(), set()

	current = _lock(own)
	seen = cint(frappe.db.get_value(DEVICE_DOCTYPE, device_id, "bill_series_rev", for_update=True))
	if rev <= seen:
		return {"series": own, "stale": seen}
	frappe.db.set_value(
		DEVICE_DOCTYPE, device_id, {"bill_series": own, "bill_series_rev": rev}, update_modified=False
	)
	_free_disabled(own)

	shared = _others(own, device_id)
	hold = max(0, min(cint(want), MAX_HOLD))
	if shared:
		hold = min(hold, SHARED_MAX)
	mine = _held(own, device_id)
	free, busy = free & mine, busy & mine
	need = max(0, hold - len(free)) + (1 if cint(live) else 0)
	# given again before the free ones, these before new ones; the lowest first
	again = sorted(mine - free - busy)
	pool = again + sorted(
		frappe.get_all(
			NUMBER_DOCTYPE,
			filters={"series": own, "device": ["is", "not set"]},
			pluck="seq",
			order_by="seq asc",
			limit_page_length=need or 1,
		)
	)
	got = sorted(pool)[:need]
	_give(own, [seq for seq in got if seq not in mine], device_id)
	_give(own, [seq for seq in again if seq not in got], None)
	got += _make(own, current, need - len(got), device_id)

	next_live = got.pop(0) if cint(live) else None
	return {
		"series": own,
		"digits": DIGITS,
		"shared": shared,
		"hold": hold,
		"free": sorted(free | set(got)),
		"busy": sorted(busy),
		"live": next_live,
	}


def invoice_name(profile, data, notes) -> str | None:
	"""The Sales Invoice's name: the number on the bill, where the outlet has a series. None (ERPNext
	names it, with a note) when another invoice has that name: a bill is never refused for it."""
	printed = cstr(data.get("offline_number")).strip()
	if not printed or not cstr(profile.get(BILL_SERIES_FIELD)):
		return None
	if frappe.db.exists("Sales Invoice", printed):
		notes.append(f"Another invoice is already named {printed}: this bill has ERPNext's next number")
		return None
	return printed


def posted(name):
	"""The invoice exists: its number is no longer held."""
	if frappe.db.table_exists(NUMBER_DOCTYPE):
		frappe.db.delete(NUMBER_DOCTYPE, {"name": name})

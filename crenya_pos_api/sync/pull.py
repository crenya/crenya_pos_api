"""pull_changes: keyset-paginated change feed ordered by (modified, name).

No OFFSET paging: each page continues strictly after the last (modified, name)
delivered. Records newer than `now - lag` are held back to the next pull so a
long-running transaction that commits late cannot slip behind the cursor.

Master data is read without per-user permission checks (like ERPNext's own
POS item search); access is governed by the authorized device and its POS
Profile.
"""

import hashlib
from dataclasses import replace
from datetime import timedelta

import frappe
from frappe.utils import add_days, cint, get_datetime, getdate, now_datetime, nowdate

from crenya_pos_api.expenses import booking as expenses_booking
from crenya_pos_api.expenses.product import RETAIL, product_for
from crenya_pos_api.sync.batches import batch_quantities, batches_of_bundles, build_batch_records
from crenya_pos_api.sync.buyer import address_text
from crenya_pos_api.sync.cashier import PIN_HASH_FIELD, device_roles_of, pin_hash_for
from crenya_pos_api.sync.context import (
	EVENT_DOCTYPE,
	device_roles,
	get_pull_lag_seconds,
	money_precision,
	profile_users,
)
from crenya_pos_api.sync.credit import (
	CREDIT_ENABLED_FIELD,
	CREDIT_SALES_FIELD,
	credit_enabled_for,
	customer_credit_limits,
	is_credit_device,
	sends_credit_flag,
)
from crenya_pos_api.sync.cursor import Cursor, InvalidCursor, decode_cursor, encode_cursor
from crenya_pos_api.sync.customer import LOCATION_FIELD
from crenya_pos_api.sync.errors import InvalidRequestError, raise_api_error
from crenya_pos_api.sync.promotions import rule_is_active
from crenya_pos_api.sync.retry import ENTITY as RETRY_ENTITY
from crenya_pos_api.sync.retry import RETRY_FIELD, retry_pending
from crenya_pos_api.sync.serials import build_serial_record, serials_of_bundles, split_serials
from crenya_pos_api.sync.tax_wording import GSTIN_FIELD, item_tax_code_field, tax_id_value
from crenya_pos_api.utils.dates import format_date, format_db_datetime, utc_now_iso
from crenya_pos_api.utils.decimal import format_money, format_number

DEFAULT_LIMIT = 500
MAX_LIMIT = 1000


def _descendants(doctype, roots):
	"""Names of all nodes under the given tree roots (inclusive), via lft/rgt in one query."""
	roots = [root for root in roots if root]
	if not roots:
		return []
	table = frappe.qb.DocType(doctype)
	bounds = (
		frappe.qb.from_(table).select(table.lft, table.rgt).where(table.name.isin(roots)).run(as_dict=True)
	)
	if not bounds:
		return []
	condition = None
	for bound in bounds:
		part = (table.lft >= bound.lft) & (table.rgt <= bound.rgt)
		condition = part if condition is None else condition | part
	return frappe.qb.from_(table).select(table.name).where(condition).run(pluck=True)


def _keyset_condition(table, cursor):
	if not cursor or cursor.modified is None:
		return None
	return (table.modified > cursor.modified) | (
		(table.modified == cursor.modified) & (table.name > cursor.name)
	)


class EntitySpec:
	"""One pull entity: which DocType rows a device receives, and how they are serialized.

	Register a subclass with the `crenya_pos_pull_entities` hook. `pull_changes` pages the
	DocType by (modified, name) (keyset, never OFFSET), adds tombstones from Deleted Document,
	and calls the methods below for one page at a time:

	- `select(table)`: the pypika columns to read (default: `fields`); `modified` is added.
	- `filters(table, ctx)`: extra pypika conditions for the device (`ctx` is DeviceContext).
	- `build(rows, ctx)`: the records sent to the device (default: the rows as they are).
	- `cursor_scope(ctx)`: a short string the records depend on besides the rows themselves
	  (default None). A cursor issued under another scope restarts the records from the
	  beginning (tombstones keep their position), so the device gets every record again.
	- `excluded(row)`: True for a row the device must not hold (default never). It is sent as a
	  tombstone instead of a record, so a device that already holds it drops it.
	"""

	doctype = None
	fields = ()
	# entities whose records also change with stock movements (see BatchSpec)
	follows_stock = False

	def select(self, table):
		return [getattr(table, field) for field in self.fields]

	def filters(self, table, ctx):
		return []

	def build(self, rows, ctx):
		return rows

	def cursor_scope(self, ctx):
		return None

	def sends_tombstones(self, ctx):
		"""Whether the device is told of deleted records (default yes); an entity withheld from a
		device sends it no tombstone either."""
		return True

	def excluded(self, row):
		return False

	def excluded_for(self, row, ctx):
		"""`excluded` for this device (default: the same for every device)."""
		return self.excluded(row)


# the cursor scope of the item and price pulls since they leave out what a till cannot sell
# (0.11.0): an older cursor restarts once, so a till drops what it already held
SELLABLE_SCOPE = "sellable"
# the item pull of a till that sells by serial number (0.20.0): a till that starts to ask for them
# restarts once, so it gets the items left out until then
SERIALS_SCOPE = "sellable_serials"
# the cursor scope of the customer pull of an outlet that sells on account (0.13.0)
CREDIT_SCOPE = "credit"
# the same for a customer-flag device, whose records also carry `credit_enabled` (0.14.0): a cursor
# issued under CREDIT_SCOPE restarts once, so the device gets every customer's flag
CREDIT_FLAG_SCOPE = "credit_flag"


class ItemSpec(EntitySpec):
	doctype = "Item"
	fields = (
		"name",
		"item_code",
		"item_name",
		"item_group",
		"brand",
		"stock_uom",
		"is_stock_item",
		"has_batch_no",
		"has_expiry_date",
		"disabled",
		"has_variants",
		"has_serial_no",
		"warranty_period",
		"image",
	)

	def filters(self, table, ctx):
		return _profile_item_conditions(table, ctx)

	def excluded(self, row):
		"""A variant template is never sold itself, and the till cannot record serial numbers:
		ERPNext would refuse the sale."""
		return bool(cint(row.get("has_variants")) or cint(row.get("has_serial_no")))

	def excluded_for(self, row, ctx):
		"""A till that asks for the serial number at the counter sells those items too, but not one
		that also has batches."""
		if ctx.serials and cint(row.get("has_serial_no")) and not cint(row.get("has_batch_no")):
			return bool(cint(row.get("has_variants")))
		return self.excluded(row)

	def cursor_scope(self, ctx):
		return SERIALS_SCOPE if ctx.serials else SELLABLE_SCOPE

	def select(self, table):
		columns = super().select(table)
		meta = frappe.get_meta("Item")
		if meta.has_field("crenya_item_name_ar"):
			columns.append(table.crenya_item_name_ar)
		# India Compliance's HSN/SAC code, when the site has it
		code_field = item_tax_code_field(meta)
		if code_field:
			columns.append(getattr(table, code_field))
		return columns

	def build(self, rows, ctx):
		names = [row.name for row in rows]
		barcodes = _group_children("Item Barcode", names, ["parent", "barcode", "uom"])
		uoms = _group_children("UOM Conversion Detail", names, ["parent", "uom", "conversion_factor"])
		tax_templates = _item_tax_templates(names, ctx.company)
		code_field = item_tax_code_field(frappe.get_meta("Item"))
		records = []
		for row in rows:
			records.append(
				{
					"item_code": row.item_code or row.name,
					"item_name": row.item_name,
					"item_name_ar": row.get("crenya_item_name_ar") or None,
					"item_group": row.item_group,
					"brand": row.brand or None,
					"stock_uom": row.stock_uom,
					"is_stock_item": cint(row.is_stock_item),
					"has_batch_no": cint(row.has_batch_no),
					"has_expiry_date": cint(row.has_expiry_date),
					# 0.20.0: sold by serial number, and the days of warranty from the sale (0: none)
					"has_serial_no": cint(row.has_serial_no),
					"warranty_days": max(cint(row.warranty_period), 0),
					"disabled": cint(row.disabled),
					"item_tax_template": tax_templates.get(row.name),
					"tax_code": (row.get(code_field) or None) if code_field else None,
					# site path of the item's picture (e.g. /files/milk.png) for the till's item grid
					"image": row.get("image") or None,
					"barcodes": [
						{"barcode": child.barcode, "uom": child.uom} for child in barcodes.get(row.name, [])
					],
					"uoms": [
						{"uom": child.uom, "conversion_factor": format_number(child.conversion_factor)}
						for child in uoms.get(row.name, [])
					],
					"modified": format_db_datetime(row.modified),
				}
			)
		return records


class BatchSpec(EntitySpec):
	"""Batches of the profile's batch tracked items (never a serial-numbered one) with their stock
	in the profile warehouse.

	A batch is (re)sent when the Batch changes (keyset on Batch `modified`) and when
	its stock in the warehouse moves: a second keyset position (`sm`/`sn` in the
	cursor) walks the warehouse's Stock Ledger Entries of those items by
	(modified, name), which catches new entries as well as cancellations (ERPNext
	sets `is_cancelled` and `modified` on the cancelled entries and adds reversing
	ones). Expired and disabled batches are sent like any other.
	"""

	doctype = "Batch"
	fields = ("name", "item", "expiry_date", "manufacturing_date", "disabled")
	follows_stock = True

	def _items(self, ctx):
		item = frappe.qb.DocType("Item")
		# a serial-numbered item is never sold at a till (ItemSpec.excluded): nor are its batches
		query = (
			frappe.qb.from_(item)
			.select(item.name)
			.where((item.has_batch_no == 1) & (item.has_serial_no == 0))
		)
		for condition in _profile_item_conditions(item, ctx):
			query = query.where(condition)
		return query

	def filters(self, table, ctx):
		return [table.item.isin(self._items(ctx))]

	def fetch_stock_changes(self, ctx, position, upper, limit):
		"""Batches touched by the next `limit` Stock Ledger Entries after `position` (modified, name).

		Returns (batch rows, more entries pending, new position or None).
		"""
		entries, more = _fetch_ledger_entries(ctx, self._items(ctx), position, upper, limit)
		if not entries:
			return [], False, None

		names = {entry.batch_no for entry in entries if entry.batch_no}
		for batches in batches_of_bundles(entry.serial_and_batch_bundle for entry in entries).values():
			names.update(batches)
		rows = []
		if names:
			table = frappe.qb.DocType(self.doctype)
			query = (
				frappe.qb.from_(table)
				.select(*self.select(table), table.modified)
				.where(table.name.isin(sorted(names)))
			)
			for condition in self.filters(table, ctx):
				query = query.where(condition)
			rows = query.orderby(table.modified).orderby(table.name).run(as_dict=True)
		last = entries[-1]
		return rows, more, (format_db_datetime(get_datetime(last.modified)), last.name)

	def build(self, rows, ctx):
		quantities = batch_quantities([row.name for row in rows], ctx.profile.warehouse)
		return build_batch_records(rows, quantities, frappe.get_precision("Stock Ledger Entry", "actual_qty"))


class SerialSpec(EntitySpec):
	"""The serial numbers in the profile warehouse (0.20.0), of the profile's items a till sells by
	serial number. A piece that moved in or out since is sent again, `in_stock` 0 once it left: its
	stock movements are followed in the ledger, as `BatchSpec` does."""

	doctype = "Serial No"
	fields = ("name", "item_code", "warehouse", "creation")
	follows_stock = True

	def _items(self, ctx):
		item = frappe.qb.DocType("Item")
		query = (
			frappe.qb.from_(item)
			.select(item.name)
			.where((item.has_serial_no == 1) & (item.has_batch_no == 0) & (item.has_variants == 0))
		)
		for condition in _profile_item_conditions(item, ctx):
			query = query.where(condition)
		return query

	def filters(self, table, ctx):
		return [table.warehouse == (ctx.profile.warehouse or ""), table.item_code.isin(self._items(ctx))]

	def cursor_scope(self, ctx):
		return hashlib.sha1((ctx.profile.warehouse or "").encode()).hexdigest()[:12]

	def fetch_stock_changes(self, ctx, position, upper, limit):
		entries, more = _fetch_ledger_entries(ctx, self._items(ctx), position, upper, limit)
		if not entries:
			return [], False, None
		names = {serial for entry in entries for serial in split_serials(entry.serial_no)}
		for serials in serials_of_bundles(entry.serial_and_batch_bundle for entry in entries).values():
			names.update(serials)
		rows = []
		if names:
			table = frappe.qb.DocType(self.doctype)
			rows = (
				frappe.qb.from_(table)
				.select(*self.select(table), table.modified)
				.where(table.name.isin(sorted(names)))
				.orderby(table.name)
				.run(as_dict=True)
			)
		last = entries[-1]
		return rows, more, (format_db_datetime(get_datetime(last.modified)), last.name)

	def build(self, rows, ctx):
		return [build_serial_record(row, ctx.profile.warehouse) for row in rows]


class ItemPriceSpec(EntitySpec):
	doctype = "Item Price"
	fields = (
		"name",
		"item_code",
		"uom",
		"price_list_rate",
		"currency",
		"valid_from",
		"valid_upto",
		"customer",
		"supplier",
		"batch_no",
	)

	def filters(self, table, ctx):
		return [table.price_list == (ctx.profile.selling_price_list or "")]

	def excluded(self, row):
		"""A price for one customer, supplier or batch: the till would charge it to everyone."""
		return bool(row.get("customer") or row.get("supplier") or row.get("batch_no"))

	def cursor_scope(self, ctx):
		return SELLABLE_SCOPE

	def build(self, rows, ctx):
		precision = money_precision()
		return [
			{
				"name": row.name,
				"item_code": row.item_code,
				"uom": row.uom,
				"price_list_rate": format_money(row.price_list_rate, precision),
				"currency": row.currency,
				"valid_from": format_date(row.valid_from),
				"valid_upto": format_date(row.valid_upto),
				"modified": format_db_datetime(row.modified),
			}
			for row in rows
		]


class CustomerSpec(EntitySpec):
	doctype = "Customer"
	fields = ("name", "customer_name", "customer_group", "mobile_no", "email_id", "tax_id", "disabled")

	def filters(self, table, ctx):
		roots = [row.customer_group for row in ctx.profile.get("customer_groups") or []]
		if not roots:
			return []
		groups = _descendants("Customer Group", roots)
		return [table.customer_group.isin(groups or [""])]

	def select(self, table):
		columns = super().select(table)
		meta = frappe.get_meta("Customer")
		if meta.has_field("crenya_local_id"):
			columns.append(table.crenya_local_id)
		if meta.has_field(GSTIN_FIELD):
			columns.append(getattr(table, GSTIN_FIELD))
		if meta.has_field(CREDIT_ENABLED_FIELD):
			columns.append(getattr(table, CREDIT_ENABLED_FIELD))
		if meta.has_field(LOCATION_FIELD):
			columns.append(getattr(table, LOCATION_FIELD))
		return columns

	def build(self, rows, ctx):
		has_gstin = frappe.get_meta("Customer").has_field(GSTIN_FIELD)
		records = [
			{
				"name": row.name,
				"customer_name": row.customer_name,
				"customer_group": row.customer_group,
				"mobile_no": row.mobile_no,
				"email_id": row.email_id,
				# empty tax_id falls back to India Compliance's GSTIN
				"tax_id": tax_id_value(row, has_gstin) or row.tax_id,
				"disabled": cint(row.disabled),
				"crenya_local_id": row.get("crenya_local_id") or None,
				# 0.15.0 (provider settlement NC2), every device: the till replaces its own value
				"location": row.get(LOCATION_FIELD) or None,
				"modified": format_db_datetime(row.modified),
			}
			for row in rows
		]
		if self._sends_limit(ctx):
			# an outlet that sells on account, to a device that may take credit: the limit as ERPNext
			# reads it (null: no limit); a limit edited on the Customer bumps its `modified`, one on
			# the group or company does not (the online status corrects it at the next check)
			precision = money_precision(ctx.currency)
			limits = customer_credit_limits(rows, ctx.company)
			for record in records:
				limit = limits[record["name"]]
				record["credit_limit"] = None if limit is None else format_money(limit, precision)
		if sends_credit_flag(ctx):
			# a customer-flag device (restaurant D6): may the customer be put on a House Account. A
			# change of the flag or of `disabled` bumps the Customer's `modified`, so the record is
			# sent again; that `modified` is what the till echoes as the sale's credit_customer_as_of
			by_name = {row.name: row for row in rows}
			for record in records:
				record["credit_enabled"] = credit_enabled_for(by_name[record["name"]])
		return records

	def cursor_scope(self, ctx):
		# the records carry `credit_limit` only while the outlet sells on account: switching it on (or
		# off) sends every customer again once, so a till never keeps a customer without the limit;
		# a customer-flag device has its own scope for the same reason with `credit_enabled`
		if not self._sends_limit(ctx):
			return None
		return CREDIT_FLAG_SCOPE if sends_credit_flag(ctx) else CREDIT_SCOPE

	@staticmethod
	def _sends_limit(ctx):
		# a device that never takes credit (waiter, kds) gets today's record and cursor
		return bool(cint(ctx.profile.get(CREDIT_SALES_FIELD))) and is_credit_device(ctx.device_type)


class CustomerAddressSpec(EntitySpec):
	"""The customers' addresses (0.19.0), for a full tax invoice. `customers` are the ones of the
	device's customer groups the address belongs to; empty (disabled, another party's, the link was
	removed) tells the till to forget it."""

	doctype = "Address"
	fields = (
		"name",
		"address_type",
		"address_line1",
		"address_line2",
		"city",
		"pincode",
		"is_primary_address",
		"disabled",
	)

	def _customers(self, names, ctx):
		link = frappe.qb.DocType("Dynamic Link")
		customer = frappe.qb.DocType("Customer")
		query = (
			frappe.qb.from_(link)
			.join(customer)
			.on(customer.name == link.link_name)
			.select(link.parent, customer.name, customer.customer_primary_address)
			.where(
				(link.parenttype == "Address")
				& (link.link_doctype == "Customer")
				& link.parent.isin(names or [""])
			)
		)
		for condition in CustomerSpec().filters(customer, ctx):
			query = query.where(condition)
		linked = {}
		for row in query.run(as_dict=True):
			linked.setdefault(row.parent, {})[row.name] = row.customer_primary_address
		return linked

	def build(self, rows, ctx):
		linked = self._customers([row.name for row in rows if not cint(row.disabled)], ctx)
		return [
			{
				"name": row.name,
				"customers": [
					{
						"customer": customer,
						# the one to print first: the customer's own primary, a primary one, a billing one
						"rank": 3
						if primary == row.name
						else 2
						if cint(row.is_primary_address)
						else 1
						if row.address_type == "Billing"
						else 0,
					}
					for customer, primary in sorted(linked.get(row.name, {}).items())
				],
				"address": address_text(row) if row.name in linked else None,
				"city": row.city if row.name in linked else None,
				"modified": format_db_datetime(row.modified),
			}
			for row in rows
		]


class StockSpec(EntitySpec):
	doctype = "Bin"
	fields = ("name", "item_code", "warehouse", "actual_qty", "reserved_qty")

	def filters(self, table, ctx):
		return [table.warehouse == (ctx.profile.warehouse or "")]

	def build(self, rows, ctx):
		precision = frappe.get_precision("Bin", "actual_qty")
		return [
			{
				"name": row.name,
				"item_code": row.item_code,
				"warehouse": row.warehouse,
				"actual_qty": format_number(row.actual_qty, precision),
				"reserved_qty": format_number(row.reserved_qty, precision),
				"modified": format_db_datetime(row.modified),
			}
			for row in rows
		]


class CashierSpec(EntitySpec):
	"""Till cashiers: Users holding a role that opens the pulling device's type (Crenya POS User,
	or a role another app registers with `crenya_pos_device_roles` for every device type or for
	this one, e.g. a restaurant manager on a `restaurant_pos` device). On a retail till (type
	"till") a role scoped to other device types counts for nothing: such a user is not a
	cashier there (with a PIN: `enabled: 0`, `roles: []`).

	Users with a PIN hash are always included, so a cashier who loses every device role, is
	disabled, or is removed from the profile's Applicable for Users comes back with
	`enabled: 0` (profile changes bump `modified` of the affected users, see
	`pos_profile_on_update`). `pin_hash` is only sent for enabled cashiers.

	`roles` lists the roles of the device's type the user holds (in `device_roles()` order)
	and nothing else: a device decides with it who may approve a manager-only action. It is []
	when `enabled` is 0. Adding or removing a role saves the User, so the change is pulled.

	The cursor is scoped to the device type's role set (`cursor_scope`): when it changes (the
	device registers again with another type, or an app adds a role for the type) the next
	pull sends every cashier again with the new `enabled` / `roles`.
	"""

	doctype = "User"
	fields = ("name", "full_name", "enabled")

	def _has_pin_hash(self):
		return frappe.get_meta("User").has_field(PIN_HASH_FIELD)

	def select(self, table):
		columns = super().select(table)
		if self._has_pin_hash():
			columns.append(getattr(table, PIN_HASH_FIELD))
		return columns

	def cursor_scope(self, ctx):
		# the roles and whether the hashes come sealed: a device that starts asking for seals is
		# sent every cashier again
		roles = "\n".join(device_roles(ctx.device_type)) + ("\nsealed" if ctx.pin_seal else "")
		return hashlib.sha256(roles.encode("utf-8")).hexdigest()[:16]

	def filters(self, table, ctx):
		has_role = frappe.qb.DocType("Has Role")
		holders = (
			frappe.qb.from_(has_role)
			.select(has_role.parent)
			.where((has_role.parenttype == "User") & has_role.role.isin(list(device_roles(ctx.device_type))))
		)
		candidate = table.name.isin(holders)
		allowed = profile_users(ctx.profile)
		if allowed:
			candidate = candidate & table.name.isin(allowed)
		if self._has_pin_hash():
			pin_hash = getattr(table, PIN_HASH_FIELD)
			candidate = candidate | (pin_hash.notnull() & (pin_hash != ""))
		return [table.name != "Guest", candidate, *self._not_a_device_user(table)]

	def _not_a_device_user(self, table):
		"""The users a device signs in with are not cashiers."""
		from crenya_pos_api.sync.device_user import DEVICE_ID_FIELD, user_has_fields

		if not user_has_fields():
			return []
		column = getattr(table, DEVICE_ID_FIELD)
		return [column.isnull() | (column == "")]

	def build(self, rows, ctx):
		held = device_roles_of([row.name for row in rows], ctx.device_type)
		allowed = set(profile_users(ctx.profile))
		pin_view = pin_hash_for(ctx)

		records = []
		for row in rows:
			roles = held.get(row.name) or []
			enabled = cint(row.enabled) and roles and (not allowed or row.name in allowed)
			records.append(
				{
					"name": row.name,
					"full_name": row.full_name,
					"enabled": 1 if enabled else 0,
					"pin_hash": pin_view(row.get(PIN_HASH_FIELD)) if enabled else None,
					"roles": list(roles) if enabled else [],
					"modified": format_db_datetime(row.modified),
				}
			)
		return records


class ItemGroupSpec(EntitySpec):
	"""The whole Item Group tree (a small table): tills resolve item group promotions with it."""

	doctype = "Item Group"
	fields = ("name", "parent_item_group", "lft", "rgt")

	def select(self, table):
		columns = super().select(table)
		if frappe.get_meta("Item Group").has_field("crenya_item_group_name_ar"):
			columns.append(table.crenya_item_group_name_ar)
		return columns

	def build(self, rows, ctx):
		return [
			{
				"name": row.name,
				"item_group_name_ar": row.get("crenya_item_group_name_ar") or None,
				"parent_item_group": row.parent_item_group or None,
				"lft": cint(row.lft),
				"rgt": cint(row.rgt),
				"modified": format_db_datetime(row.modified),
			}
			for row in rows
		]


class PricingRuleSpec(EntitySpec):
	"""Promotions: Pricing Rules the till evaluates offline.

	Every changed rule is sent; rules the till cannot evaluate (see
	`promotions.rule_qualifies`), disabled rules and rules whose `valid_upto` has
	passed arrive with `disabled: 1`, so a till drops a rule that stops qualifying.
	"""

	doctype = "Pricing Rule"
	# qualification inputs, read but not sent as such
	check_fields = (
		"disable",
		"selling",
		"company",
		"currency",
		"condition",
		"coupon_code_based",
		"apply_rule_on_other",
		"margin_type",
		"margin_rate_or_amount",
		"validate_applied_rule",
	)
	fields = (
		"name",
		"title",
		"priority",
		"apply_on",
		"mixed_conditions",
		"is_cumulative",
		"applicable_for",
		"customer",
		"customer_group",
		"min_qty",
		"max_qty",
		"min_amt",
		"max_amt",
		"valid_from",
		"valid_upto",
		"price_or_product_discount",
		"rate_or_discount",
		"rate",
		"discount_percentage",
		"discount_amount",
		"apply_discount_on_rate",
		"apply_multiple_pricing_rules",
		"for_price_list",
		"warehouse",
		"threshold_percentage",
		"same_item",
		"free_item",
		"free_qty",
		"free_item_uom",
		"free_item_rate",
		"round_free_qty",
		"is_recursive",
		"recurse_for",
		"apply_recursion_over",
		"promotional_scheme",
		"rule_description",
		*check_fields,
	)
	flag_fields = (
		"mixed_conditions",
		"is_cumulative",
		"apply_discount_on_rate",
		"apply_multiple_pricing_rules",
		"same_item",
		"round_free_qty",
		"is_recursive",
	)
	money_fields = ("min_amt", "max_amt", "rate", "discount_amount", "free_item_rate")
	number_fields = (
		"min_qty",
		"max_qty",
		"discount_percentage",
		"threshold_percentage",
		"free_qty",
		"recurse_for",
		"apply_recursion_over",
	)
	link_fields = (
		"customer",
		"customer_group",
		"for_price_list",
		"warehouse",
		"free_item",
		"free_item_uom",
		"promotional_scheme",
		"rule_description",
	)

	def select(self, table):
		# only columns this ERPNext version has (v15 / v16)
		meta = frappe.get_meta(self.doctype)
		return [getattr(table, field) for field in self.fields if field == "name" or meta.has_field(field)]

	def build(self, rows, ctx):
		names = [row.name for row in rows]
		items = _group_children(
			"Pricing Rule Item Code", names, ["parent", "item_code", "uom"], "Pricing Rule"
		)
		groups = _group_children("Pricing Rule Item Group", names, ["parent", "item_group"], "Pricing Rule")
		brands = _group_children("Pricing Rule Brand", names, ["parent", "brand"], "Pricing Rule")
		today = getdate(nowdate())
		money = money_precision()
		meta = frappe.get_meta(self.doctype)
		precisions = {
			field: frappe.get_precision(self.doctype, field) if meta.has_field(field) else None
			for field in self.number_fields
		}

		records = []
		for row in rows:
			record = {
				"name": row.name,
				"title": row.get("title") or row.name,
				"disabled": 0 if rule_is_active(row, ctx.company, today, ctx.currency) else 1,
				"priority": cint(row.get("priority")),
				"apply_on": row.get("apply_on"),
				"items": [
					{"item_code": child.item_code, "uom": child.uom or None}
					for child in items.get(row.name, [])
					if child.item_code
				],
				"item_groups": [child.item_group for child in groups.get(row.name, []) if child.item_group],
				"brands": [child.brand for child in brands.get(row.name, []) if child.brand],
				"applicable_for": row.get("applicable_for") or "",
				"valid_from": format_date(row.get("valid_from")),
				"valid_upto": format_date(row.get("valid_upto")),
				"price_or_product_discount": row.get("price_or_product_discount"),
				"rate_or_discount": row.get("rate_or_discount") or None,
				"modified": format_db_datetime(row.modified),
			}
			for field in self.flag_fields:
				record[field] = cint(row.get(field))
			for field in self.money_fields:
				record[field] = format_money(row.get(field) or 0, money)
			for field in self.number_fields:
				record[field] = format_number(row.get(field) or 0, precisions[field])
			for field in self.link_fields:
				record[field] = row.get(field) or None
			records.append(record)
		return records


class UomSpec(EntitySpec):
	"""Every UOM with ERPNext's whole-number flag: tills refuse fractional quantities in such a
	UOM, as ERPNext does on submit ("Quantity cannot be a fraction")."""

	doctype = "UOM"
	fields = ("name", "must_be_whole_number")

	def build(self, rows, ctx):
		return build_uom_records(rows)


def build_uom_records(rows):
	return [
		{
			"name": row.name,
			"must_be_whole_number": bool(cint(row.must_be_whole_number)),
			"modified": format_db_datetime(row.modified),
		}
		for row in rows
	]


class SyncRetrySpec(EntitySpec):
	"""`sync_retry` (sync/retry.py): the device's own events app.crenya.com asked to be retried,
	`{event_id, retry_requested_at}`; one no longer waiting (processed since) goes as a tombstone,
	so the till drops it."""

	doctype = EVENT_DOCTYPE
	fields = ("name", "event_id", RETRY_FIELD, "processed_at")

	def filters(self, table, ctx):
		return [table.device == ctx.device_id, table[RETRY_FIELD].isnotnull()]

	def excluded(self, row):
		return not retry_pending(row.get(RETRY_FIELD), row.get("processed_at"))

	def build(self, rows, ctx):
		return [
			{
				"event_id": row.event_id or row.name,
				"retry_requested_at": format_db_datetime(row.get(RETRY_FIELD)),
				"modified": format_db_datetime(row.modified),
			}
			for row in rows
		]


# the till's expense pulls (moved down from crenya_restaurant, 0.13.0). Both refuse on a site without
# erptrue_app's POS Expense. A retail outlet whose Expenses switch is off gets none (the records come
# back, once, when it is switched on: the cursor scope changes); a restaurant outlet's pulls are what
# they were.
EXPENSE_OFF_SCOPE = "off"


def _require_expenses():
	if not expenses_booking.expenses_supported():
		frappe.throw(expenses_booking.UNSUPPORTED)


def _expenses_withheld(ctx):
	"""A device that is sent no expense record: one with no expense product (a kitchen display, a
	waiter phone), or a retail outlet that has not switched Expenses on."""
	product = product_for(ctx.device_type)
	if product is None:
		return True
	return product == RETAIL and not cint(ctx.profile.get(expenses_booking.ENABLED_FIELD))


class ExpenseCategorySpec(EntitySpec):
	"""The site's expense categories (erptrue_app POS Expense Category): {id, name, name_ar,
	active}. An inactive one stays in the pull with `active` 0 (an expense may still name it)."""

	doctype = expenses_booking.CATEGORY
	fields = ("name", "category_name", "category_name_ar", "is_active")

	def filters(self, table, ctx):
		_require_expenses()
		return [table.name == ""] if _expenses_withheld(ctx) else []

	def build(self, rows, ctx):
		return [
			{
				"id": row.name,
				"name": row.category_name or row.name,
				"name_ar": row.category_name_ar or None,
				"active": 1 if cint(row.is_active) else 0,
				"modified": format_db_datetime(row.modified),
			}
			for row in rows
		]

	def cursor_scope(self, ctx):
		return EXPENSE_OFF_SCOPE if _expenses_withheld(ctx) else None

	def sends_tombstones(self, ctx):
		return not _expenses_withheld(ctx)


class ExpenseSupplierSpec(EntitySpec):
	"""The outlet's expense suppliers: the enabled Suppliers of its supplier group, and its Cash
	Supplier: {id, name, is_cash_supplier}. When the outlet's group or Cash Supplier changes, the
	device gets every record again (`cursor_scope`)."""

	doctype = "Supplier"
	fields = ("name", "supplier_name")

	def filters(self, table, ctx):
		_require_expenses()
		if _expenses_withheld(ctx):
			return [table.name == ""]
		group = ctx.profile.get(expenses_booking.SUPPLIER_GROUP_FIELD)
		cash = ctx.profile.get(expenses_booking.CASH_SUPPLIER_FIELD) or ""
		condition = table.name == cash
		if group:
			condition = condition | (table.supplier_group == group)
		return [condition, table.disabled == 0]

	def build(self, rows, ctx):
		cash = ctx.profile.get(expenses_booking.CASH_SUPPLIER_FIELD)
		return [
			{
				"id": row.name,
				"name": row.supplier_name or row.name,
				"is_cash_supplier": 1 if row.name == cash else 0,
				"modified": format_db_datetime(row.modified),
			}
			for row in rows
		]

	def cursor_scope(self, ctx):
		key = "|".join(
			ctx.profile.get(field) or ""
			for field in (expenses_booking.SUPPLIER_GROUP_FIELD, expenses_booking.CASH_SUPPLIER_FIELD)
		)
		if _expenses_withheld(ctx):
			key = f"{EXPENSE_OFF_SCOPE}|{key}"
		return hashlib.sha256(key.encode()).hexdigest()[:12]

	def sends_tombstones(self, ctx):
		return not _expenses_withheld(ctx)


# how far back the booking pull looks (by the expense's business date): the till lists the day's
# expenses and a manager retries within days, not months
EXPENSE_BOOKING_DAYS = 62


class ExpenseBookingSpec(EntitySpec):
	"""`expense_booking` (0.13.2): what ERPNext made of the outlet's till expenses, so a booking
	made on app.crenya.com (Retry) reaches the till that still shows `Not booked`:
	`{id (the till's local_id), name (the POS Expense), status, purchase_invoice, posting_error}`.
	A POS Expense is read by its `modified`, which every booking, retry and cancel moves. It names
	only the outlet's expenses that came from a till and are recent; no tombstones (a deleted
	POS Expense names no record on the till). A retail outlet whose Expenses switch is off, and a device with no expense
	product (kds, waiter), get none. The look-back is `EXPENSE_BOOKING_DAYS` (62) days of the expense's
	business date: an older expense retried on the web is not delivered."""

	doctype = expenses_booking.EXPENSE
	fields = ("name", "local_id", "status", "purchase_invoice", "posting_error")

	def filters(self, table, ctx):
		_require_expenses()
		if _expenses_withheld(ctx):
			return [table.name == ""]
		since = add_days(nowdate(), -EXPENSE_BOOKING_DAYS)
		return [
			table.outlet == ctx.profile.name,
			table.local_id.isnotnull(),
			table.local_id != "",
			table.expense_date >= since,
		]

	def build(self, rows, ctx):
		return [
			{
				"id": row.local_id,
				"name": row.name,
				"status": row.status or None,
				"purchase_invoice": row.purchase_invoice or None,
				"posting_error": row.posting_error or None,
				"modified": format_db_datetime(row.modified),
			}
			for row in rows
		]

	def cursor_scope(self, ctx):
		return EXPENSE_OFF_SCOPE if _expenses_withheld(ctx) else None

	def sends_tombstones(self, ctx):
		return False


# built-in entities; crenya_pos_api.sync.registry.entities() adds those of other apps
ENTITIES = {
	"item": ItemSpec(),
	"item_price": ItemPriceSpec(),
	"customer": CustomerSpec(),
	"stock": StockSpec(),
	"cashier": CashierSpec(),
	"item_group": ItemGroupSpec(),
	"pricing_rule": PricingRuleSpec(),
	"batch": BatchSpec(),
	# 0.20.0: the serial numbers in stock at the outlet
	"serial_no": SerialSpec(),
	"uom": UomSpec(),
	RETRY_ENTITY: SyncRetrySpec(),
	# 0.13.0: the till's expense categories and the outlet's expense suppliers
	"expense_category": ExpenseCategorySpec(),
	"expense_supplier": ExpenseSupplierSpec(),
	# 0.13.2: the booking state of the outlet's till expenses
	"expense_booking": ExpenseBookingSpec(),
	# 0.19.0: the customers' addresses, for a full tax invoice
	"customer_address": CustomerAddressSpec(),
}


def _profile_item_conditions(table, ctx):
	"""Items a till of the profile sells: sales items of the profile's item groups (and sub-groups)."""
	conditions = [table.is_sales_item == 1]
	roots = [row.item_group for row in ctx.profile.get("item_groups") or []]
	if roots:
		groups = _descendants("Item Group", roots)
		conditions.append(table.item_group.isin(groups or [""]))
	return conditions


def _fetch_ledger_entries(ctx, items, position, upper, limit):
	"""The next `limit` Stock Ledger Entries of `items` (a query of item names) in the profile
	warehouse after `position` (modified, name), and whether more wait."""
	warehouse = ctx.profile.warehouse
	if not warehouse:
		return [], False
	sle = frappe.qb.DocType("Stock Ledger Entry")
	start_modified, start_name = position
	entries = (
		frappe.qb.from_(sle)
		.select(sle.name, sle.modified, sle.serial_and_batch_bundle, sle.batch_no, sle.serial_no)
		.where(
			(sle.warehouse == warehouse)
			& (sle.modified <= upper)
			& sle.item_code.isin(items)
			& (
				(sle.modified > start_modified)
				| ((sle.modified == start_modified) & (sle.name > (start_name or "")))
			)
		)
		.orderby(sle.modified)
		.orderby(sle.name)
		.limit(limit + 1)
		.run(as_dict=True)
	)
	return entries[:limit], len(entries) > limit


def _group_children(doctype, parents, fields, parenttype="Item"):
	"""One query for all child rows of the page, grouped by parent."""
	grouped = {}
	if not parents:
		return grouped
	rows = frappe.get_all(
		doctype,
		filters={"parent": ["in", parents], "parenttype": parenttype},
		fields=fields,
		order_by="parent asc, idx asc",
	)
	for row in rows:
		grouped.setdefault(row.parent, []).append(row)
	return grouped


def _item_tax_templates(items, company):
	"""First Item Tax row per item whose template belongs to the company (or to no company)."""
	if not items:
		return {}
	item_tax = frappe.qb.DocType("Item Tax")
	template = frappe.qb.DocType("Item Tax Template")
	rows = (
		frappe.qb.from_(item_tax)
		.join(template)
		.on(template.name == item_tax.item_tax_template)
		.select(item_tax.parent, item_tax.item_tax_template)
		.where(
			item_tax.parent.isin(items)
			& (item_tax.parenttype == "Item")
			& (template.disabled == 0)
			& ((template.company == company) | template.company.isnull() | (template.company == ""))
		)
		.orderby(item_tax.parent)
		.orderby(item_tax.idx)
		.run(as_dict=True)
	)
	result = {}
	for row in rows:
		result.setdefault(row.parent, row.item_tax_template)
	return result


def _fetch_records(spec, ctx, cursor, upper, limit):
	table = frappe.qb.DocType(spec.doctype)
	query = frappe.qb.from_(table).select(*spec.select(table), table.modified).where(table.modified <= upper)
	for condition in spec.filters(table, ctx):
		query = query.where(condition)
	keyset = _keyset_condition(table, cursor)
	if keyset is not None:
		query = query.where(keyset)
	rows = query.orderby(table.modified).orderby(table.name).limit(limit + 1).run(as_dict=True)
	return rows[:limit], len(rows) > limit


def _fetch_tombstones(doctype, cursor, upper, limit):
	deleted = frappe.qb.DocType("Deleted Document")
	query = (
		frappe.qb.from_(deleted)
		.select(deleted.name, deleted.deleted_name, deleted.creation)
		.where((deleted.deleted_doctype == doctype) & (deleted.creation <= upper) & (deleted.restored == 0))
	)
	if cursor.tomb_creation is not None:
		query = query.where(
			(deleted.creation > cursor.tomb_creation)
			| ((deleted.creation == cursor.tomb_creation) & (deleted.name > (cursor.tomb_name or "")))
		)
	rows = query.orderby(deleted.creation).orderby(deleted.name).limit(limit + 1).run(as_dict=True)
	return rows[:limit], len(rows) > limit


def _still_deleted(doctype, names):
	"""Drop tombstones for names that exist again (deleted, then re-created)."""
	if not names:
		return []
	alive = set(frappe.get_all(doctype, filters={"name": ["in", list(set(names))]}, pluck="name"))
	return [name for name in names if name not in alive]


def normalize_limit(limit):
	if limit in (None, ""):
		return DEFAULT_LIMIT
	try:
		value = int(limit)
	except (TypeError, ValueError):
		raise_api_error(InvalidRequestError, "limit must be an integer")
	return min(max(value, 1), MAX_LIMIT)


def pull_changes(ctx, entity, cursor_token=None, limit=None):
	# built-in ENTITIES first, then other apps' crenya_pos_pull_entities
	from crenya_pos_api.sync.registry import entities

	known = entities()
	spec = known.get(entity) if isinstance(entity, str) else None
	if not spec:
		raise_api_error(InvalidRequestError, f"Unknown entity {entity!r}; expected one of {', '.join(known)}")
	limit = normalize_limit(limit)

	try:
		cursor = decode_cursor(cursor_token, entity)
	except InvalidCursor as e:
		raise_api_error(InvalidRequestError, f"Invalid cursor: {e}")

	upper = format_db_datetime(now_datetime() - timedelta(seconds=get_pull_lag_seconds()))
	scope = spec.cursor_scope(ctx)
	if cursor is not None and cursor.scope != scope:
		# the records depend on something that changed since this cursor (e.g. the device's
		# type for `cashier`): send them all again, keep the tombstone / stock positions
		cursor = replace(cursor, modified=None, name=None)
	if cursor is None:
		# first pull: the snapshot replaces local data, only later deletions / stock movements matter
		cursor = Cursor(
			entity=entity,
			tomb_creation=upper,
			tomb_name="",
			stock_modified=upper if spec.follows_stock else None,
			stock_name="" if spec.follows_stock else None,
		)

	rows, records_more = _fetch_records(spec, ctx, cursor, upper, limit)
	# an entity withheld from this device (a retail outlet with Expenses off) names no deleted record
	tomb_rows, tombs_more = (
		_fetch_tombstones(spec.doctype, cursor, upper, limit) if spec.sends_tombstones(ctx) else ([], False)
	)

	stock_modified, stock_name, stock_rows, stock_more = None, None, [], False
	if spec.follows_stock:
		# a cursor without a stock position follows stock from its record position on
		stock_modified = cursor.stock_modified or cursor.modified or upper
		stock_name = cursor.stock_name if cursor.stock_modified else ""
		stock_rows, stock_more, position = spec.fetch_stock_changes(
			ctx, (stock_modified, stock_name), upper, limit
		)
		if position:
			stock_modified, stock_name = position

	modified, name = cursor.modified, cursor.name
	if rows:
		modified, name = format_db_datetime(get_datetime(rows[-1].modified)), rows[-1].name

	tomb_creation, tomb_name = cursor.tomb_creation, cursor.tomb_name
	if tomb_rows:
		tomb_creation = format_db_datetime(get_datetime(tomb_rows[-1].creation))
		tomb_name = tomb_rows[-1].name

	next_cursor = Cursor(
		entity=entity,
		scope=scope,
		modified=modified,
		name=name,
		tomb_creation=tomb_creation,
		tomb_name=tomb_name,
		stock_modified=stock_modified,
		stock_name=stock_name,
	)

	if spec.follows_stock:
		# records whose stock moved, sent again with their current quantities
		seen = {row.name for row in rows}
		rows = rows + [row for row in stock_rows if row.name not in seen]

	# rows the device must not hold go as tombstones (after the position above is taken)
	dropped = [row.name for row in rows if spec.excluded_for(row, ctx)]
	if dropped:
		rows = [row for row in rows if not spec.excluded_for(row, ctx)]

	return {
		"entity": entity,
		"records": spec.build(rows, ctx),
		"tombstones": _still_deleted(spec.doctype, [row.deleted_name for row in tomb_rows]) + dropped,
		"next_cursor": encode_cursor(next_cursor),
		"has_more": bool(records_more or tombs_more or stock_more),
		"server_time": utc_now_iso(),
	}

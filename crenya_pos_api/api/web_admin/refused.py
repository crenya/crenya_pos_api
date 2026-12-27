"""A shop's refused items on app.crenya.com (sales, returns, customer payments, expenses): what its
tills pushed and ERPNext refused (a Crenya Sync Event with status `error`), with a hint in the reader's language, and Retry, which asks the
till to send it again at its next sync (`sync/retry.py`). For the shop's managers
(`scope.manage`).

The hint is chosen by the event's error code and, for a validation error, by what the message
names (stock, a price list, an account): ERPNext raises all of those as validation errors.
"""

import re

import frappe
from frappe import _
from frappe.utils import cint, now_datetime

from crenya_pos_api.api.web_admin.scope import manage
from crenya_pos_api.sync.context import DEVICE_DOCTYPE, EVENT_DOCTYPE
from crenya_pos_api.sync.errors import (
	DEPENDENCY_MISSING,
	PAYLOAD_CONFLICT,
	PERMISSION,
	TOTAL_MISMATCH,
	UNSUPPORTED_TAX,
	VALIDATION,
)
from crenya_pos_api.sync.events import STATUS_ERROR, STATUS_OK
from crenya_pos_api.sync.retry import RETRY_FIELD, retry_pending
from crenya_pos_api.utils.dates import format_db_datetime
from crenya_pos_api.web.devices import wire

MAX_REFUSED = 200
# {hint key: (English, Arabic)}: what the owner can do about a refused item
HINTS = {
	"stock": (
		"Not enough stock in the outlet's warehouse. Receive the stock, then retry.",
		"لا يوجد مخزون كافٍ في مستودع المتجر. استلم المخزون ثم أعد المحاولة.",
	),
	"serial": (
		"A serial number on the bill cannot be sold (already sold, in another branch, or not received). Correct it on the till: Sync, then Correct serial number.",
		"لا يمكن بيع رقم تسلسلي في الفاتورة (بيع سابقاً أو في فرع آخر أو لم يُستلم). صحّحه على الجهاز: المزامنة ثم تصحيح الرقم التسلسلي.",
	),
	"price_list": (
		"A price list it needs is missing or not in the outlet's currency. Fix the outlet's price list, then retry.",
		"قائمة الأسعار المطلوبة مفقودة أو بعملة أخرى. صحّح قائمة أسعار المتجر ثم أعد المحاولة.",
	),
	"account": (
		"An account is missing for the company (a payment method, write-off or tax account). Add it, then retry.",
		"حساب مفقود للشركة (طريقة دفع أو شطب أو ضريبة). أضفه ثم أعد المحاولة.",
	),
	PERMISSION: (
		"The cashier or till may not do this. Check the cashier's privilege and outlets in People, then retry.",
		"لا يُسمح للكاشير أو الجهاز بذلك. تحقق من صلاحية الكاشير ومتاجره في الأشخاص ثم أعد المحاولة.",
	),
	TOTAL_MISMATCH: (
		"The till's total differs from ERPNext's (a price, tax or rounding setting changed). Check the outlet's settings, then retry.",
		"إجمالي الجهاز يختلف عن إجمالي النظام (تغيّر سعر أو ضريبة أو تقريب). راجع إعدادات المتجر ثم أعد المحاولة.",
	),
	DEPENDENCY_MISSING: (
		"Something it needs has not reached the server yet (a customer or the original bill). The till retries by itself.",
		"شيء تحتاجه العملية لم يصل إلى الخادم بعد (عميل أو الفاتورة الأصلية). سيعيد الجهاز المحاولة تلقائياً.",
	),
	UNSUPPORTED_TAX: (
		"The outlet's tax template has a tax a till cannot compute. Choose a template of 'On Net Total' taxes, then retry.",
		"قالب الضريبة يحتوي ضريبة لا يحسبها الجهاز. اختر قالباً بضرائب 'على صافي الإجمالي' ثم أعد المحاولة.",
	),
	PAYLOAD_CONFLICT: (
		"The till sent this twice with different contents. Contact support before retrying.",
		"أرسل الجهاز هذا الطلب مرتين بمحتوى مختلف. تواصل مع الدعم قبل إعادة المحاولة.",
	),
	"generic": (
		"Read the reason below, fix it, then retry.",
		"اقرأ السبب أدناه وصحّحه ثم أعد المحاولة.",
	),
}
# what a validation message names: (hint key, pattern), the first match wins
VALIDATION_HINTS = (
	("serial", re.compile(r"serial number", re.I)),
	("stock", re.compile(r"stock|warehouse|qty|quantity", re.I)),
	("price_list", re.compile(r"price list", re.I)),
	("account", re.compile(r"account", re.I)),
)


def hint_key(error_code, error_message) -> str:
	"""The HINTS key of a refused event (pure)."""
	if error_code == VALIDATION:
		for key, pattern in VALIDATION_HINTS:
			if pattern.search(error_message or ""):
				return key
		return "generic"
	return error_code if error_code in HINTS else "generic"


def _refused(ctx) -> dict:
	devices = dict(
		frappe.get_all(
			DEVICE_DOCTYPE,
			filters={"pos_profile": ctx.outlet},
			fields=["name", "device_name"],
			as_list=True,
		)
	)
	rows = frappe.get_all(
		EVENT_DOCTYPE,
		filters={"status": STATUS_ERROR, "device": ["in", list(devices) or [""]]},
		fields=[
			"name",
			"device",
			"aggregate_type",
			"local_id",
			"received_at",
			"attempts",
			"error_code",
			"error_message",
			RETRY_FIELD,
			"processed_at",
		],
		order_by="received_at desc",
		limit=MAX_REFUSED,
	)
	# a bill corrected at the till (0.20.0) went through under a new event: nothing left to do
	done = set(
		frappe.get_all(
			EVENT_DOCTYPE,
			filters={"status": STATUS_OK, "local_id": ["in", [row.local_id for row in rows] or [""]]},
			fields=["aggregate_type", "local_id"],
			as_list=True,
		)
	)
	out = []
	for row in rows:
		if (row.aggregate_type, row.local_id) in done:
			continue
		hint, hint_ar = HINTS[hint_key(row.error_code, row.error_message)]
		out.append(
			{
				"name": row.name,
				"device_name": devices.get(row.device) or row.device,
				"aggregate_type": row.aggregate_type,
				"local_id": row.local_id,
				"received_at": wire(row.received_at),
				"attempts": cint(row.attempts),
				"error_code": row.error_code,
				"error_message": row.error_message,
				"hint": hint,
				"hint_ar": hint_ar,
				"retry_requested_at": wire(row.get(RETRY_FIELD)),
				# asked and not processed since: the till has not sent it again yet (the rule of the
				# `sync_retry` entity); false again once a re-push is refused, so Retry comes back
				"retry_pending": retry_pending(row.get(RETRY_FIELD), row.get("processed_at")),
			}
		)
	return {"outlet": ctx.outlet, "rows": out}


@frappe.whitelist(methods=["GET", "POST"])
def refused_sales(outlet: str) -> dict:
	"""The items (sales, returns, payments, expenses) the shop's tills pushed that are still refused, newest first (at most
	MAX_REFUSED)."""
	return _refused(manage(outlet))


@frappe.whitelist(methods=["POST"])
def retry_sale(name: str) -> dict:
	"""Ask the till that pushed refused event `name` to send it again at its next sync (it pulls
	`sync_retry`); answers `refused_sales` of its shop. An event of a shop the user does not
	manage is frappe.PermissionError; one no longer refused is a validation error."""
	row = (
		frappe.db.get_value(EVENT_DOCTYPE, name, ["name", "device", "status"], as_dict=True)
		if isinstance(name, str) and name
		else None
	)
	outlet = frappe.db.get_value(DEVICE_DOCTYPE, row.device, "pos_profile") if row and row.device else None
	if not outlet:
		raise frappe.PermissionError
	ctx = manage(outlet)
	if row.status != STATUS_ERROR:
		frappe.throw(_("This is no longer refused"), frappe.ValidationError)
	doc = frappe.get_doc(EVENT_DOCTYPE, row.name)
	doc.set(RETRY_FIELD, format_db_datetime(now_datetime()))
	doc.save(ignore_permissions=True)
	ctx.log(doc)
	return _refused(ctx)

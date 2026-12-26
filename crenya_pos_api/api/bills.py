import frappe

from crenya_pos_api.sync import bill_numbers
from crenya_pos_api.sync.context import check_protocol_version, get_device_context


@frappe.whitelist(methods=["POST"])
def take_numbers(
	device_id: str | None = None,
	rev: int | str | None = None,
	series: str | None = None,
	free: list | str | None = None,
	busy: list | str | None = None,
	live: int | bool | str = 0,
	want: int | str = 0,
	protocol_version: int | str | None = None,
):
	"""The till's numbers of its outlet's bill series (0.18.0): see `sync.bill_numbers`."""
	check_protocol_version(protocol_version)
	return bill_numbers.take(get_device_context(device_id), rev, series, free, busy, live, want)

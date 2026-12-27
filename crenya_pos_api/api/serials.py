import frappe

from crenya_pos_api.sync.context import check_protocol_version, get_device_context
from crenya_pos_api.sync.serials import find_serial as _find_serial


@frappe.whitelist(methods=["POST"])
def find_serial(
	device_id: str | None = None,
	serial_no: str | None = None,
	protocol_version: int | str | None = None,
):
	"""Where a scanned serial number is, for a till that does not hold it (`sync.serials`)."""
	check_protocol_version(protocol_version)
	return _find_serial(get_device_context(device_id), serial_no)

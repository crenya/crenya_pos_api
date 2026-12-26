"""The POS Profile's `crenya_bill_series` on existing sites (0.18.0): the field exists before a till
asks for its outlet's series (after_migrate runs after the patches). It starts empty, so every
outlet keeps its invoice names until someone sets a series. Safe to run again."""

from crenya_pos_api.setup.install import make_custom_fields


def execute():
	make_custom_fields()

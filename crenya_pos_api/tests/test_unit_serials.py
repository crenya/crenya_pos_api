"""Serial numbers: the pure rules (no site data needed)."""

import unittest

from crenya_pos_api.sync.errors import SyncError
from crenya_pos_api.sync.serials import build_serial_record, check_serial_counts, split_serials
from crenya_pos_api.sync.validation import MAX_LINE_SERIALS, _validate_serial_nos


def line(qty, serials, no=1, factor="1"):
	return {
		"line_no": no,
		"item_code": "PHONE",
		"qty": qty,
		"conversion_factor": factor,
		"serial_nos": serials,
	}


class TestSerialRules(unittest.TestCase):
	def test_erpnext_serial_text(self):
		self.assertEqual(split_serials("A1\nA2, A3\n\n A1 "), ["A1", "A2", "A3"])
		self.assertEqual(split_serials(None), [])

	def test_one_serial_per_stock_unit(self):
		check_serial_counts([line("2", ["A1", "A2"]), line("1", ["A3"], no=2)])
		check_serial_counts([line("-1", ["A1"])])
		check_serial_counts([line("1", ["A1", "A2"], factor="2")])
		check_serial_counts([line("5", [])])
		with self.assertRaises(SyncError) as e:
			check_serial_counts([line("2", ["A1"])])
		self.assertIn("1 serial numbers for a quantity of 2", str(e.exception))

	def test_no_piece_twice_on_a_bill(self):
		with self.assertRaises(SyncError) as e:
			check_serial_counts([line("1", ["sn-1"]), line("1", ["SN-1"], no=2)])
		self.assertIn("on the bill twice", str(e.exception))

	def test_payload_list(self):
		self.assertEqual(_validate_serial_nos(None, "f"), [])
		self.assertEqual(_validate_serial_nos(["A1"], "f"), ["A1"])
		for bad in ("A1", [1], [""], ["A,B"], ["A\nB"], ["x"] * (MAX_LINE_SERIALS + 1)):
			with self.subTest(bad=str(bad)[:20]), self.assertRaises(SyncError):
				_validate_serial_nos(bad, "f")

	def test_record_tells_the_till_to_forget_a_piece_that_left(self):
		row = {"name": "A1", "item_code": "PHONE", "warehouse": "Shop", "creation": None}
		self.assertEqual(build_serial_record(row, "Shop")["in_stock"], 1)
		self.assertEqual(build_serial_record({**row, "warehouse": None}, "Shop")["in_stock"], 0)
		self.assertEqual(build_serial_record(row, "Other")["in_stock"], 0)

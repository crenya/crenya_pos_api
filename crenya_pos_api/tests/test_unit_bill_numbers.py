import unittest

from crenya_pos_api.sync.bill_numbers import clean_series, number


class TestSeries(unittest.TestCase):
	def test_series_is_stored_in_one_shape(self):
		for given, stored in (
			("gs", "GS-"),
			(" GS- ", "GS-"),
			("MCT/26", "MCT/26-"),
			("A/", "A/"),
			("", ""),
			(None, ""),
		):
			self.assertEqual(clean_series(given), stored)

	def test_series_refused(self):
		for given in ("OFF-", "off", "GS 1", "-GS", "ABCDEFGHIJ", "GS#"):
			with self.assertRaises(ValueError, msg=given):
				clean_series(given)

	def test_number_fits_an_indian_invoice(self):
		self.assertEqual(number("GS-", 1), "GS-000001")
		self.assertEqual(number("GS-", 1234567), "GS-1234567")
		self.assertEqual(len(number(clean_series("ABCDEFGHI"), 1)), 16)

"""One bill series per outlet: the printed number is the invoice's name, and the tills of an outlet
never get the same number."""

import uuid
from concurrent.futures import ThreadPoolExecutor

import frappe

from crenya_pos_api.api import bills
from crenya_pos_api.api import device as device_api
from crenya_pos_api.api import sync as sync_api
from crenya_pos_api.setup.install import BILL_SERIES_FIELD
from crenya_pos_api.sync.bill_numbers import NUMBER_DOCTYPE, SHARED_HOLD
from crenya_pos_api.sync.context import DEVICE_DOCTYPE
from crenya_pos_api.tests.sync_case import SyncCase, new_id


class TestBillNumbers(SyncCase):
	def setUp(self):
		super().setUp()
		self.series = f"T{uuid.uuid4().hex[:6].upper()}-"
		self.set_series(self.series)
		self.revs = {}
		self.tills = [self.device_id]

	def tearDown(self):
		self.set_series("")
		for till in self.tills:
			values = {"bill_series": None, "bill_series_rev": 0, "enabled": 1}
			frappe.db.set_value(DEVICE_DOCTYPE, till, values)
		frappe.db.commit()
		super().tearDown()

	def set_series(self, series):
		profile = frappe.get_doc("POS Profile", self.profile.name)
		profile.set(BILL_SERIES_FIELD, series)
		profile.save()
		frappe.db.commit()

	def second_till(self):
		device_id = new_id()
		device_api.register_device(device_id=device_id, device_name="Till 2", pos_profile=self.profile.name)
		frappe.db.commit()
		self.tills.append(device_id)
		return device_id

	def take(self, till=None, held=None, **kwargs):
		till = till or self.device_id
		self.revs[till] = self.revs.get(till, 0) + 1
		held = held or {}
		args = {
			"rev": self.revs[till],
			"series": self.series,
			"free": held.get("free"),
			"busy": held.get("busy"),
			**kwargs,
		}
		answer = bills.take_numbers(device_id=till, **args)
		frappe.db.commit()
		return answer

	def sell(self, printed, till=None):
		return self.sync_ok(self.sale_payload(offline_number=printed), till or self.device_id)

	def sync_ok(self, payload, till):
		from crenya_pos_api.sync.hashing import payload_hash

		event = {
			"event_id": new_id(),
			"aggregate_type": "Sales Invoice",
			"operation": "submit",
			"local_id": payload["local_id"],
			"sequence_no": 1,
			"payload_hash": payload_hash(payload),
			"payload": payload,
		}
		result = sync_api.push_batch(device_id=till, events=[event])[0]
		self.assertEqual(result["status"], "ok", result)
		return result

	def names(self, *seqs):
		return [f"{self.series}{seq:06d}" for seq in seqs]

	def test_only_till_has_a_run_and_its_bills_are_named_as_printed(self):
		self.assertEqual(
			device_api.get_bootstrap(device_id=self.device_id)["bill_series"],
			{"series": self.series, "digits": 6, "shared": False},
		)
		held = self.take(want=5)
		self.assertEqual((held["free"], held["shared"]), ([1, 2, 3, 4, 5], False))
		for name in self.names(1, 2):
			result = self.sell(name)
			invoice = frappe.db.get_value(
				"Sales Invoice", {"crenya_offline_number": name}, ["name", "docstatus"], as_dict=True
			)
			self.assertEqual((invoice.name, invoice.docstatus), (name, 1))
			self.assertIn(name, frappe.as_json(result))
		# 1 and 2 are posted; 3 is on a bill not sent yet
		held = self.take(held={"free": [4, 5], "busy": [1, 2, 3]}, want=5)
		self.assertEqual((held["free"], held["busy"]), ([4, 5, 6, 7, 8], [3]))

	def test_tills_run_in_one_order(self):
		first, second = self.device_id, self.second_till()
		a = self.take(first, live=1)
		b = self.take(second, live=1)
		c = self.take(first, held={"busy": [a["live"]]}, live=1)
		self.assertEqual([a["live"], b["live"], c["live"]], [1, 2, 3])
		self.assertTrue(b["shared"])
		self.assertTrue(device_api.get_bootstrap(device_id=first)["bill_series"]["shared"])

	def test_long_run_is_handed_back_when_a_second_till_comes(self):
		first, second = self.device_id, self.second_till()
		run = self.take(first, want=100)["free"]
		reserve = self.take(second, live=1, want=SHARED_HOLD)
		self.assertEqual(reserve["live"], 101)
		self.assertEqual(len(reserve["free"]), SHARED_HOLD)
		# the first till keeps its next 20 and names only those
		held = self.take(first, held={"free": run[:20]}, want=20)
		self.assertEqual(held["free"], run[:20])
		following = self.take(second, held=reserve, live=1, want=20)
		self.assertEqual(following["live"], 21)

	def test_unread_answer_leaves_no_gap(self):
		self.second_till()
		self.assertEqual(self.take(live=1)["live"], 1)
		# the till never read it: it names nothing
		self.assertEqual(self.take(live=1)["live"], 1)

	def test_late_request_changes_nothing(self):
		held = self.take(want=3)
		rows = frappe.get_all(NUMBER_DOCTYPE, filters={"series": self.series}, pluck="name")
		late = bills.take_numbers(device_id=self.device_id, rev=1, series=self.series, want=9)
		self.assertEqual(late["stale"], 1)
		self.assertEqual(rows, frappe.get_all(NUMBER_DOCTYPE, filters={"series": self.series}, pluck="name"))
		self.assertEqual(self.take(held=held, want=3)["free"], held["free"])

	def test_disabled_till_gives_its_numbers_back(self):
		first, second = self.device_id, self.second_till()
		self.take(second, want=3)
		frappe.db.set_value(DEVICE_DOCTYPE, second, "enabled", 0)
		frappe.db.commit()
		held = self.take(first, want=4)
		self.assertEqual((held["free"], held["shared"]), ([1, 2, 3, 4], False))

	def test_number_of_a_desk_invoice_is_skipped(self):
		self.sell(self.names(2)[0])
		self.assertEqual(self.take(want=3)["free"], [1, 3, 4])

	def test_taken_name_posts_with_a_note(self):
		name = self.names(1)[0]
		self.sell(name)
		result = self.sell(name)
		self.assertNotEqual(result["name"], name)
		note = frappe.db.get_value("Crenya Sync Event", {"result_name": result["name"]}, "note")
		self.assertIn("already named", note)

	def test_own_number_of_the_till_is_the_name_too(self):
		printed = f"OFF-{uuid.uuid4().hex[:8]}"
		self.sell(printed)
		self.assertTrue(frappe.db.exists("Sales Invoice", printed))

	def test_outlet_without_series_is_unchanged(self):
		self.set_series("")
		self.assertNotIn("bill_series", device_api.get_bootstrap(device_id=self.device_id))
		self.assertEqual(self.take(want=3), {"series": None})
		printed = f"OFF-{uuid.uuid4().hex[:8]}"
		self.sell(printed)
		self.assertFalse(frappe.db.exists("Sales Invoice", printed))

	def test_new_series_starts_again(self):
		held = self.take(want=2)
		old, self.series = self.series, f"N{uuid.uuid4().hex[:6].upper()}-"
		self.set_series(self.series)
		held = self.take(held=held, series=old, want=2)
		self.assertEqual((held["series"], held["free"]), (self.series, [1, 2]))

	def test_tills_asking_at_once_never_share_a_number(self):
		tills = [self.device_id, *(self.second_till() for _ in range(3))]
		site, user = frappe.local.site, frappe.session.user

		def ask(till):
			got = []
			frappe.init(site)
			frappe.connect()
			try:
				frappe.set_user(user)
				for rev in range(1, 9):
					answer = bills.take_numbers(device_id=till, rev=rev, series=self.series, busy=got, live=1)
					frappe.db.commit()
					got.append(answer["live"])
			finally:
				frappe.destroy()
			return got

		with ThreadPoolExecutor(len(tills)) as pool:
			taken = [seq for got in pool.map(ask, tills) for seq in got]
		self.assertEqual(sorted(taken), list(range(1, 33)))

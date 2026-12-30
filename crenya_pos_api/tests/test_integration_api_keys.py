"""The key pair devices share, on a Frappe that encrypts API secrets and on one that hashes them."""

import frappe
from frappe.utils.password import (
	get_decrypted_password,
	remove_encrypted_password,
	set_encrypted_password,
)

from crenya_pos_api import api_keys

try:
	from frappe.tests import IntegrationTestCase
except ImportError:
	from frappe.tests.utils import FrappeTestCase as IntegrationTestCase

USER = "api-keys@example.com"


class TestApiKeys(IntegrationTestCase):
	def setUp(self):
		if not frappe.db.exists("User", USER):
			frappe.get_doc(
				{"doctype": "User", "email": USER, "first_name": "Keys", "send_welcome_email": 0}
			).insert(ignore_permissions=True)

	def test_pair_is_kept(self):
		pair = api_keys.ensure_api_keys(USER)
		self.assertEqual(api_keys.ensure_api_keys(USER), pair)

	def test_pair_survives_an_edit_of_the_user(self):
		pair = api_keys.ensure_api_keys(USER)
		user = frappe.get_doc("User", USER)
		user.first_name = "Edited"
		user.save(ignore_permissions=True)
		self.assertEqual(api_keys.ensure_api_keys(USER), pair)

	def test_secret_of_before_the_update_is_remembered(self):
		frappe.db.set_value("User", USER, "api_key", "key-of-before", update_modified=False)
		remove_encrypted_password("User", USER, "api_secret")  # an earlier test may have left a hash
		set_encrypted_password("User", USER, "secret-of-before", "api_secret")
		api_keys.remember_secrets()
		self._hash_like_the_frappe_patch()
		self.assertEqual(api_keys.ensure_api_keys(USER), ("key-of-before", "secret-of-before"))

	def test_a_secret_replaced_elsewhere_is_not_handed_out(self):
		old = api_keys.ensure_api_keys(USER)
		self._store("replaced-in-the-desk")
		key, secret = api_keys.ensure_api_keys(USER)
		self.assertEqual(key, old[0])
		self.assertNotEqual(secret, old[1])

	def _store(self, secret):
		try:
			from frappe.utils.password import set_api_secret
		except ImportError:
			set_encrypted_password("User", USER, secret, "api_secret")
		else:
			set_api_secret(USER, secret)

	def _hash_like_the_frappe_patch(self):
		self._store(get_decrypted_password("User", USER, "api_secret"))

"""API key pairs that several devices of one user share.

Frappe 15.133 / 16.69 and later store a user's API secret as a hash, so the secret cannot be read back:
https://github.com/frappe/frappe (`set_api_secret`). A sign-in that must hand every device of a user the same
pair therefore keeps an encrypted copy. `remember_secrets` (a before_migrate hook) copies the secrets of
the existing users just before Frappe's patch hashes them, so nobody is signed out by the update.
"""

import frappe
from frappe.utils.password import (
	get_decrypted_password,
	remove_encrypted_password,
	set_encrypted_password,
)

# the fieldname of our copy in __Auth, not a field of User. Every crenya app uses this same name, so that two
# apps on one site hand out the same pair instead of signing out each other's devices.
COPY = "crenya_api_secret"


def get_api_secret(user):
	"""The user's current API secret, or None when it is not known (a new pair is needed then)."""
	secret = get_decrypted_password("User", user, COPY, raise_exception=False)
	if secret and _is_current(user, secret):
		return secret
	# Frappe versions that still encrypt it
	return get_decrypted_password("User", user, "api_secret", raise_exception=False) or None


def set_api_secret(user, secret):
	"""Store a new secret so that Frappe accepts it, whatever its version, and keep our copy."""
	try:
		from frappe.utils.password import set_api_secret as store
	except ImportError:
		set_encrypted_password("User", user, secret, "api_secret")
	else:
		store(user, secret)
	set_encrypted_password("User", user, secret, COPY)
	# what User.save() leaves in the field: with an empty field the next save of the user removes the secret
	frappe.db.set_value("User", user, "api_secret", "*" * len(secret), update_modified=False)
	frappe.clear_document_cache("User", user)


def ensure_api_keys(user):
	"""(api_key, api_secret) of the user. An existing pair is kept: a new one signs the other devices out."""
	api_key = frappe.db.get_value("User", user, "api_key")
	secret = api_key and get_api_secret(user)
	if api_key and secret:
		return api_key, secret
	if not api_key:
		api_key = frappe.generate_hash(length=15)
		frappe.db.set_value("User", user, "api_key", api_key, update_modified=False)
		frappe.clear_document_cache("User", user)
	secret = frappe.generate_hash(length=32)
	set_api_secret(user, secret)
	return api_key, secret


def remember_secrets():
	"""before_migrate: copy each secret that is still readable. Safe to run again."""
	users = frappe.db.sql_list(
		"select name from `__Auth` where doctype = 'User' and fieldname = 'api_secret' and encrypted = 1"
	)
	for user in users:
		secret = get_decrypted_password("User", user, "api_secret", raise_exception=False)
		if secret:
			set_encrypted_password("User", user, secret, COPY)
	# a copy that is no longer the user's secret is of no use to anyone
	for user in frappe.db.sql_list("select name from `__Auth` where doctype = 'User' and fieldname = %s", COPY):
		secret = get_decrypted_password("User", user, COPY, raise_exception=False)
		if not secret or not _is_current(user, secret):
			remove_encrypted_password("User", user, COPY)
	frappe.db.commit()  # nosemgrep: runs before the migration, outside a request


def _is_current(user, secret):
	# During a migration the new Frappe code runs while the secret is still encrypted: read it first.
	stored = get_decrypted_password("User", user, "api_secret", raise_exception=False)
	if stored:
		return secret == stored
	try:
		from frappe.utils.password import check_api_secret
	except ImportError:
		return False
	return check_api_secret(user, secret)

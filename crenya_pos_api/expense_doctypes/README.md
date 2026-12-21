The four POS Expense doctypes (module "Crenya Pos Api"), kept OUT of the `doctype/` folders on purpose.
`setup/expense_doctypes.py` syncs them in after install and every migrate, and only when erptrue_app
is not installed on the site (erptrue_app owns the same names). Their controllers sit in the usual
`crenya_pos_api/doctype/pos_expense*/` folders, without a JSON, so Frappe never syncs them by itself.

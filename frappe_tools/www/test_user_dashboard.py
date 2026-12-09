from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import frappe

from frappe_tools.www import user_dashboard

DASHBOARD = SimpleNamespace(can_view=lambda: False)


@patch.object(user_dashboard.frappe, "form_dict", frappe._dict(name="manoj-control-room"))
@patch.object(user_dashboard.frappe, "get_doc", return_value=DASHBOARD)
@patch.object(user_dashboard.frappe.db, "get_value", return_value="manoj-control-room")
class TestUserDashboardLogin(TestCase):
	def setUp(self):
		frappe.flags.redirect_location = None
		frappe.local.request = SimpleNamespace(full_path="/user-dashboard?name=manoj-control-room")
		self.addCleanup(setattr, frappe.flags, "redirect_location", None)

	def test_guest_is_sent_to_login_and_back(self, *_):
		frappe.set_user("Guest")

		with self.assertRaises(frappe.Redirect) as raised:
			user_dashboard.get_context(frappe._dict())

		self.assertEqual(raised.exception.http_status_code, 302)
		self.assertEqual(
			frappe.flags.redirect_location,
			"/login?redirect-to=" + frappe.utils.quoted("/user-dashboard?name=manoj-control-room"),
		)

	def test_logged_in_user_without_access_is_refused(self, *_):
		frappe.set_user("Administrator")

		with self.assertRaises(frappe.PermissionError):
			user_dashboard.get_context(frappe._dict())

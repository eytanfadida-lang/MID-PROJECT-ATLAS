import unittest

from atlas.core import roles


def _user(role, permissions=None):
    return {"id": 1, "username": "x", "role": role, "permissions": permissions or []}


class RoleCapabilityTests(unittest.TestCase):
    def test_owner_can_everything(self):
        owner = _user(roles.ADMIN)
        for cap in (roles.CAP_SYSTEM, roles.CAP_MARKETING, roles.CAP_BOT, roles.CAP_ALL_LEADS,
                    roles.CAP_EDIT_QUICK_REPLIES, roles.CAP_EDIT_CUSTOMERS):
            self.assertTrue(roles.can(owner, cap), cap)
        self.assertTrue(roles.has_permission(owner, "manage_users"))

    def test_manager_everything_but_system(self):
        manager = _user(roles.MANAGER)
        self.assertFalse(roles.can(manager, roles.CAP_SYSTEM))
        for cap in (roles.CAP_MARKETING, roles.CAP_BOT, roles.CAP_ALL_LEADS,
                    roles.CAP_EDIT_QUICK_REPLIES, roles.CAP_EDIT_CUSTOMERS):
            self.assertTrue(roles.can(manager, cap), cap)
        self.assertTrue(roles.has_permission(manager, "manage_leads"))
        self.assertFalse(roles.has_permission(manager, "manage_users"))

    def test_sales_leads_bot_only_and_no_deletes(self):
        sales = _user(roles.SALES)
        self.assertTrue(roles.can(sales, roles.CAP_BOT))
        self.assertTrue(roles.can(sales, roles.CAP_ALL_LEADS))
        for cap in (roles.CAP_SYSTEM, roles.CAP_MARKETING, roles.CAP_EDIT_QUICK_REPLIES, roles.CAP_EDIT_CUSTOMERS):
            self.assertFalse(roles.can(sales, cap), cap)
        for permission in ("manage_leads", "manage_appointments", "manage_customers", "manage_users"):
            self.assertFalse(roles.has_permission(sales, permission), permission)

    def test_legacy_user_keeps_old_behaviour(self):
        legacy = _user(roles.USER, ["manage_leads"])
        self.assertFalse(roles.can(legacy, roles.CAP_BOT))
        self.assertFalse(roles.can(legacy, roles.CAP_ALL_LEADS))
        self.assertTrue(roles.can(legacy, roles.CAP_EDIT_CUSTOMERS))
        self.assertTrue(roles.has_permission(legacy, "manage_leads"))
        self.assertFalse(roles.has_permission(legacy, "manage_customers"))

    def test_logged_out_and_unknown_role(self):
        self.assertFalse(roles.can(None, roles.CAP_BOT))
        self.assertFalse(roles.has_permission(None, "manage_leads"))
        self.assertFalse(roles.can(_user("superuser"), roles.CAP_BOT))

    def test_labels(self):
        self.assertEqual(roles.role_label(roles.ADMIN), "בעלים")
        self.assertEqual(roles.role_label(roles.MANAGER), "מנהל/ת")
        self.assertEqual(roles.role_label(roles.SALES), "מכירות")
        self.assertEqual(roles.ASSIGNABLE_ROLES, [roles.ADMIN, roles.MANAGER, roles.SALES])


if __name__ == "__main__":
    unittest.main()

import types
import unittest

from atlas.data.customer_bot_message_db import CustomerBotMessageDB
from atlas.data.repositories.customer_bot_message_repository import CustomerBotMessageRepository
from atlas.web.blueprints.bot_conversations import _with_names


class FakeMembers:
    def get_many_by_phone(self, phones):
        return {"0500000001": {"first_name": "דנה", "last_name": "כהן", "active": 1}}


class FakeLeads:
    def get_names_by_phones(self, phones):
        return {p: "ליד מה-CRM" for p in phones if p in ("0500000001", "0500000002")}


# שם לכל שיחה בעמוד שיחות הבוט: Arbox, ואם אין - הליד ב-CRM, ואם אין - שם פרופיל הוואטסאפ
class ConversationNamesTests(unittest.TestCase):
    def setUp(self):
        self.messages = CustomerBotMessageRepository(CustomerBotMessageDB(":memory:").conn)
        self.repos = types.SimpleNamespace(
            arbox_member_cache=FakeMembers(), leads=FakeLeads(), customer_bot_messages=self.messages,
        )

    def test_profile_name_is_saved_and_updated(self):
        self.messages.save_profile_name("0500000003", "  נועה  ")
        self.messages.save_profile_name("0500000003", "נועה לוי")
        self.messages.save_profile_name("0500000004", "")
        self.assertEqual(self.messages.get_profile_names(["0500000003", "0500000004"]), {"0500000003": "נועה לוי"})

    def test_name_priority(self):
        self.messages.save_profile_name("0500000001", "פרופיל 1")
        self.messages.save_profile_name("0500000002", "פרופיל 2")
        self.messages.save_profile_name("0500000003", "פרופיל 3")
        phones = ["0500000001", "0500000002", "0500000003", "0500000004"]
        names = {c["phone"]: c["full_name"] for c in _with_names([{"phone": p} for p in phones], self.repos)}
        self.assertEqual(names, {
            "0500000001": "דנה כהן", "0500000002": "ליד מה-CRM", "0500000003": "פרופיל 3", "0500000004": None,
        })


if __name__ == "__main__":
    unittest.main()

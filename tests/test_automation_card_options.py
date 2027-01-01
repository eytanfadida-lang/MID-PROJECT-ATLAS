import datetime
import types
import unittest
from unittest import mock

from atlas.automations import engine, presentation


# העורך בכרטיס הפתוח: שמות שדות בעברית <-> המבנה שנשמר, ובחירת נוסח רנדומלי
class EditorConversionTests(unittest.TestCase):
    def test_template_fields_become_numbered_slots_in_order(self):
        body, params, examples, error = presentation.template_from_editor(
            "היי {שם פרטי} שיעור {שיעור} ושוב {שם פרטי} נתראה", ["{first_name}"])
        self.assertIsNone(error)
        self.assertEqual(body, "היי {{1}} שיעור {{2}} ושוב {{1}} נתראה")
        self.assertEqual(params, ["{first_name}", "{class_name}"])
        self.assertEqual(len(examples), 2)

    def test_template_rejects_field_at_end_and_unknown_field(self):
        self.assertIsNotNone(presentation.template_from_editor("היי {שם פרטי}?")[3])
        self.assertIsNotNone(presentation.template_from_editor("היי {בלה} שלום")[3])

    def test_text_mode_keeps_preferred_key(self):
        text, error = presentation.text_from_editor("נתראה ב{שעה}", "השיעור ב{time}")
        self.assertIsNone(error)
        self.assertEqual(text, "נתראה ב{time}")

    def test_preview_shows_hebrew_fields(self):
        shown, filled = presentation.message_preview(
            {"mode": "template", "param_templates": ["{first_name}"]}, "היי {{1}} מה נשמע")
        self.assertEqual(shown, "היי {שם פרטי} מה נשמע")
        self.assertEqual(filled, "היי נועה מה נשמע")


class VariantPickTests(unittest.TestCase):
    def test_fixed_mode_ignores_variants(self):
        config = {"mode": "text", "text_template": "a", "variants": [{"mode": "text", "text_template": "b"}]}
        self.assertEqual(engine._pick_message_variant(config)["text_template"], "a")

    def test_random_skips_unapproved_template_and_drops_foreign_header(self):
        config = {"mode": "template", "template_name": "base", "header_media_id": "m", "header_media_type": "image",
                  "random": True, "variants": [{"mode": "template", "template_name": "v2"},
                                               {"mode": "template", "template_name": "pending"}]}
        approved = [{"name": "base", "status": "APPROVED"}, {"name": "v2", "status": "APPROVED"},
                    {"name": "pending", "status": "PENDING"}]
        with mock.patch.object(engine.whatsapp_bot, "list_message_templates_cached", return_value=approved):
            picks = {}
            for _ in range(60):
                chosen = engine._pick_message_variant(config)
                picks[chosen["template_name"]] = chosen
        self.assertEqual(set(picks), {"base", "v2"})
        self.assertNotIn("header_media_id", picks["v2"])
        self.assertEqual(picks["base"]["header_media_id"], "m")


class RecentChatTests(unittest.TestCase):
    def test_skip_only_when_enabled_and_recent(self):
        recent = (datetime.datetime.now() - datetime.timedelta(days=1)).isoformat()
        repos = types.SimpleNamespace(customer_bot_messages=types.SimpleNamespace(get_last_incoming_at=lambda phone: recent))
        self.assertTrue(engine._recently_chatted(repos, "050", {"recent_chat_skip_days": 3}))
        self.assertFalse(engine._recently_chatted(repos, "050", {}))
        old = types.SimpleNamespace(customer_bot_messages=types.SimpleNamespace(
            get_last_incoming_at=lambda phone: (datetime.datetime.now() - datetime.timedelta(days=9)).isoformat()))
        self.assertFalse(engine._recently_chatted(old, "050", {"recent_chat_skip_days": 3}))


if __name__ == "__main__":
    unittest.main()

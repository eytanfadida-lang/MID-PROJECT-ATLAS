import unittest

from atlas.integrations.whatsapp.customer_assistant import _overlapping_trial

ROWS = [
    {"phone": "0500000001", "date": "2026-12-06", "start_time": "19:00:00", "class_name": "Full Power"},
    {"phone": "0500000002", "date": "2026-12-06", "start_time": "19:00:00", "class_name": "PILATES"},
]


# הבוט לא רושם לשיעור ניסיון שני באותה שעה לאותה לקוחה (מקרה 2/12/2026: 3 שיעורים ב-19:00)
class TrialClashTests(unittest.TestCase):
    def test_same_time_same_phone_clashes(self):
        self.assertEqual(_overlapping_trial(ROWS, "0500000001", "2026-12-06", "19:00")["class_name"], "Full Power")

    def test_close_start_clashes(self):
        self.assertIsNotNone(_overlapping_trial(ROWS, "0500000001", "2026-12-06", "19:30"))

    def test_other_time_day_or_phone_is_fine(self):
        self.assertIsNone(_overlapping_trial(ROWS, "0500000001", "2026-12-06", "20:00"))
        self.assertIsNone(_overlapping_trial(ROWS, "0500000001", "2026-12-07", "19:00"))
        self.assertIsNone(_overlapping_trial(ROWS, "0500000003", "2026-12-06", "19:00"))


if __name__ == "__main__":
    unittest.main()

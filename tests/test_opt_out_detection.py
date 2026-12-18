import unittest

from atlas.web.webhooks import _is_opt_out_message


# זיהוי בקשת הסרה מרשימות תפוצה (מוסיף לרשימת ההחרגה הגלובלית)
class OptOutDetectionTests(unittest.TestCase):
    def test_exact_phrases(self):
        for text in ("הסר", "הסר.", " הסירי אותי ", "STOP"):
            self.assertTrue(_is_opt_out_message(text), text)

    def test_short_message_with_opt_out_word(self):
        self.assertTrue(_is_opt_out_message("היי לא רלוונטי \nבבקשה הסר"))
        self.assertTrue(_is_opt_out_message("תסירו אותי מהרשימה בבקשה"))

    def test_regular_messages_are_not_opt_out(self):
        for text in ("", "היי, אשמח לקבוע אימון", "מה השעות ביום שני?", "הסרטון היה מעולה"):
            self.assertFalse(_is_opt_out_message(text), text)

    def test_long_message_mentioning_the_word_is_not_opt_out(self):
        text = "רציתי לשאול לגבי המנוי שלי, ראיתי שכתוב להסרה לשלוח הסר אבל אני דווקא רוצה לחזור להתאמן אצלכם"
        self.assertFalse(_is_opt_out_message(text))


if __name__ == "__main__":
    unittest.main()

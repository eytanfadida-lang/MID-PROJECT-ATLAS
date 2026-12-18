TABLE_NAME = "arbox_entrance_counts"


class ArboxEntranceCountRepository:
    def __init__(self, conn):
        self.conn = conn

    # מוסיפה ביקור אחד (שיעור אחד שהגיעה אליו בפועל) ומחזירה את המונה המצטבר החדש. בלי
    # הגנת "כבר נספר היום" - לקוחה יכולה להגיע לכמה שיעורים באותו יום, וכל אחד נספר
    # בנפרד (ראו _resolve_attendance_milestone_recipients). ההגנה מפני ריצה כפולה של
    # ה-poller באותו יום היא ברמת האוטומציה עצמה (last_run_at/stage_instant, כמו כל
    # קהל דינמי אחר), לא כאן
    # מונה הביקורים ותאריך הביקור האחרון של לקוחה אחת (None אם עוד לא נספרה) - לחלונית פרטי הלקוחה
    def get_by_phone(self, phone):
        row = self.conn.execute(
            f"SELECT visit_count, last_counted_date FROM {TABLE_NAME} WHERE phone = ?", (phone,)
        ).fetchone()
        return {"visit_count": row[0], "last_visit": row[1]} if row else None

    # visit_key (למשל שעה+שם שיעור) מזהה את הביקור - ביקור שכבר נספר מחזיר את המונה שנשמר אז, בלי לספור שוב
    def record_visit(self, phone, full_name, visit_date, visit_key=None):
        if visit_key is not None:
            counted = self.conn.execute(
                "SELECT count_after FROM arbox_entrance_counted_visits WHERE phone = ? AND visit_date = ? AND visit_key = ?",
                (phone, visit_date, visit_key),
            ).fetchone()
            if counted:
                return counted[0]
        new_count = self._increment(phone, full_name, visit_date)
        if visit_key is not None:
            self.conn.execute(
                "INSERT OR IGNORE INTO arbox_entrance_counted_visits (phone, visit_date, visit_key, count_after) "
                "VALUES (?, ?, ?, ?)",
                (phone, visit_date, visit_key, new_count),
            )
            self.conn.commit()
        return new_count

    def _increment(self, phone, full_name, visit_date):
        row = self.conn.execute(
            f"SELECT visit_count FROM {TABLE_NAME} WHERE phone = ?", (phone,)
        ).fetchone()
        if row is None:
            self.conn.execute(
                f"INSERT INTO {TABLE_NAME} (phone, full_name, visit_count, last_counted_date) "
                "VALUES (?, ?, 1, ?)",
                (phone, full_name, visit_date),
            )
            self.conn.commit()
            return 1

        new_count = row[0] + 1
        self.conn.execute(
            f"UPDATE {TABLE_NAME} SET visit_count = ?, full_name = ?, last_counted_date = ? WHERE phone = ?",
            (new_count, full_name, visit_date, phone),
        )
        self.conn.commit()
        return new_count

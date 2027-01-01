import datetime

from atlas.services.phone_utils import normalize_phone

TABLE_NAME = "arbox_visit_cache"


# אחראית על קאש מקומי של היסטוריית ביקורים/הזמנות שיעור מ-Arbox (bookingsReport) - ראו
# arbox_visit_cache_db.py. בשימוש לתוסף ה-Chrome (extension_api.py), כדי להציג "ביקורים
# אחרונים" לפי טלפון בלי לקרוא ל-Arbox בזמן אמת (איטי, וחסום ברוב סביבות האירוח - ראו §3.8)
class ArboxVisitCacheRepository:
    def __init__(self, conn):
        self.conn = conn

    # מחליפה רק את הטווח שנשלף בפועל, לא את כל הטבלה - כמו arbox_class_cache_repository.replace_range,
    # כדי שריצות עם טווחים חופפים חלקית לא ימחקו ביקורים שסונכרנו ע"י ריצה אחרת
    def replace_range(self, from_date, to_date, bookings):
        synced_at = datetime.datetime.now().isoformat(timespec="minutes")
        rows = []
        for booking in bookings:
            phone = normalize_phone(booking.get("phone") or "")
            if not phone:
                continue
            rows.append((
                phone,
                booking.get("date") or "",
                booking.get("time") or "",
                booking.get("class_name") or "",
                booking.get("location_name") or "",
                booking.get("check_in") or "",
                synced_at,
            ))

        self.conn.execute(
            f"DELETE FROM {TABLE_NAME} WHERE visit_date >= ? AND visit_date <= ?", (from_date, to_date)
        )
        self.conn.executemany(
            f"INSERT OR REPLACE INTO {TABLE_NAME} "
            "(phone, visit_date, visit_time, class_name, location_name, check_in, synced_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        self.conn.commit()
        return len(rows)

    # הסנכרון מושך רק אתמול והיום (תקציב בקשות Arbox) והישנים נשמרים - כאן מנקים מה שעבר את
    # חלון ההיסטוריה, כדי שהטבלה לא תגדל בלי סוף
    def prune_before(self, before_date):
        cursor = self.conn.execute(f"DELETE FROM {TABLE_NAME} WHERE visit_date < ?", (before_date,))
        self.conn.commit()
        return cursor.rowcount

    # התאריך האחרון שבו כל טלפון הגיע בפועל לשיעור (check-in), לכל הטלפונים בבת אחת - לבדיקה "חזרה
    # מאז?" באוטומציות של אימוני ניסיון (ראו _resolve_trial_*_recipients ב-engine.py)
    def last_check_in_by_phone(self):
        return dict(self.conn.execute(
            f"SELECT phone, MAX(visit_date) FROM {TABLE_NAME} WHERE check_in = 'Yes' GROUP BY phone"
        ).fetchall())

    # התאריך הראשון שיש עליו נתונים בקאש - ספירת אימונים לפני התאריך הזה לא ידועה
    def earliest_date(self):
        row = self.conn.execute(f"SELECT MIN(visit_date) FROM {TABLE_NAME}").fetchone()
        return row[0] if row else None

    # כמה פעמים כל טלפון הגיע בפועל (check-in) בין שני תאריכים (כולל) - {phone: count}
    def check_in_counts(self, from_date, to_date):
        return dict(self.conn.execute(
            f"SELECT phone, COUNT(*) FROM {TABLE_NAME} WHERE check_in = 'Yes' "
            "AND visit_date >= ? AND visit_date <= ? GROUP BY phone",
            (from_date, to_date),
        ).fetchall())

    # כמה פעמים טלפון אחד הגיע בפועל בין שני תאריכים (כולל)
    def count_check_ins(self, phone, from_date, to_date):
        return self.conn.execute(
            f"SELECT COUNT(*) FROM {TABLE_NAME} WHERE phone = ? AND check_in = 'Yes' "
            "AND visit_date >= ? AND visit_date <= ?",
            (normalize_phone(phone), from_date, to_date),
        ).fetchone()[0]

    # הביקורים האחרונים של טלפון נתון, החדש ביותר קודם - לפאנל בתוסף
    def get_recent_by_phone(self, phone, limit=10):
        rows = self.conn.execute(
            f"SELECT visit_date, visit_time, class_name, location_name, check_in FROM {TABLE_NAME} "
            f"WHERE phone = ? ORDER BY visit_date DESC, visit_time DESC LIMIT ?",
            (normalize_phone(phone), limit),
        ).fetchall()
        return [
            {
                "visit_date": row[0], "visit_time": row[1], "class_name": row[2],
                "location_name": row[3], "check_in": row[4],
            }
            for row in rows
        ]

import datetime
import json


# אחראית על מנוע האוטומציות - automations/automation_steps (הגדרה), due_actions (תור ביצוע,
# גם לפעולות מיידיות וגם מושהות - ראו automation_db.py) ו-automation_executions (יומן ביקורת
# קבוע). הלוגיקה עצמה (fire_trigger/process_due_action) נמצאת ב-atlas/automations/engine.py -
# המחלקה הזו רק DB access
def _template_name_of(action_config_json):
    try:
        config = json.loads(action_config_json or "{}")
    except (ValueError, TypeError):
        return None
    return config.get("template_name") if config.get("mode") == "template" else None


class AutomationRepository:
    def __init__(self, conn):
        self.conn = conn

    # אוטומציות מופעלות התואמות סוג טריגר נתון, tenant אחד (כרגע תמיד 1) - ראו §Context
    # בתוכנית לגבי הכנה ל-multi-tenant
    def get_enabled_by_trigger(self, trigger_type, tenant_id=1):
        rows = self.conn.execute(
            "SELECT id, name, trigger_config, send_enabled FROM automations "
            "WHERE trigger_type = ? AND tenant_id = ? AND enabled = 1 AND deleted_at IS NULL",
            (trigger_type, tenant_id),
        ).fetchall()
        return [
            {"id": row[0], "name": row[1], "trigger_config": json.loads(row[2]) if row[2] else {},
             "send_enabled": bool(row[3])}
            for row in rows
        ]

    def get_step(self, step_id):
        row = self.conn.execute(
            "SELECT id, automation_id, step_order, delay_minutes, action_type, action_config "
            "FROM automation_steps WHERE id = ?",
            (step_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "id": row[0],
            "automation_id": row[1],
            "step_order": row[2],
            "delay_minutes": row[3],
            "action_type": row[4],
            "action_config": json.loads(row[5]) if row[5] else {},
        }

    # שומרת רשומת היסטוריה (automation_message_history) בכל פעם שהנוסח בפועל משתנה - לא בכל
    # שמירה (למשל שינוי רק ב-delay_minutes, או שליחת הטופס בלי שינוי בפועל, לא יוצרים רעש).
    # מאפשרת "לחזור" לנוסח קודם (ראו get_step_history + restore בבלופרינט) - שימושי בעיקר
    # לאוטומציות ששולחות תוכן משתנה מדי פעם (כמו רשימת תפוצה כללית, arbox_active_members)
    def update_step(self, step_id, text_template, delay_minutes):
        step = self.get_step(step_id)
        action_config = dict(step["action_config"]) if step else {}
        previous_text = action_config.get("text_template")
        action_config["mode"] = "text"
        action_config["text_template"] = text_template
        self.conn.execute(
            "UPDATE automation_steps SET delay_minutes = ?, action_config = ? WHERE id = ?",
            (delay_minutes, json.dumps(action_config, ensure_ascii=False), step_id),
        )
        if text_template != previous_text:
            self.conn.execute(
                "INSERT INTO automation_message_history (step_id, text_template, saved_at) VALUES (?, ?, ?)",
                (step_id, text_template, datetime.datetime.now().isoformat(timespec="seconds")),
            )
        self.conn.commit()

    # מצב "תבנית מאושרת" (ראו atlas/automations/engine.py, _send_template_action) - שולח
    # דרך תבנית קבועה שאושרה מראש ב-Meta במקום טקסט חופשי, אז עוקף את חלון 24 השעות.
    # param_templates: רשימת מחרוזות-תבנית קטנות (כל אחת מרונדרת בנפרד עם .format(**context),
    # בדיוק כמו text_template הרגיל) שממלאות את {{1}},{{2}} וכו' של התבנית המאושרת, לפי הסדר.
    # אין היסטוריית הודעות למצב הזה (התוכן קבוע מראש ב-Meta, אין "לחזור" לנוסח קודם)
    def update_step_template(self, step_id, template_name, template_language, param_templates, delay_minutes):
        step = self.get_step(step_id)
        # שומרים את שאר ההגדרות (נוסחים נוספים, מספר שולח, מדיה בכותרת אם זו אותה תבנית)
        action_config = dict(step["action_config"]) if step else {}
        if action_config.get("template_name") != template_name:
            action_config.pop("header_media_type", None)
            action_config.pop("header_media_id", None)
        action_config.pop("text_template", None)
        action_config.update({
            "mode": "template",
            "template_name": template_name,
            "template_language": template_language,
            "param_templates": param_templates,
        })
        self.conn.execute(
            "UPDATE automation_steps SET delay_minutes = ?, action_config = ? WHERE id = ?",
            (delay_minutes, json.dumps(action_config, ensure_ascii=False), step_id),
        )
        self.conn.commit()

    def get_step_history(self, step_id, limit=20):
        rows = self.conn.execute(
            "SELECT id, text_template, saved_at FROM automation_message_history "
            "WHERE step_id = ? ORDER BY id DESC LIMIT ?",
            (step_id, limit),
        ).fetchall()
        return [{"id": row[0], "text_template": row[1], "saved_at": row[2]} for row in rows]

    def get_steps(self, automation_id):
        rows = self.conn.execute(
            "SELECT id, step_order, delay_minutes, action_type, action_config FROM automation_steps "
            "WHERE automation_id = ? ORDER BY step_order",
            (automation_id,),
        ).fetchall()
        return [
            {
                "id": row[0],
                "step_order": row[1],
                "delay_minutes": row[2],
                "action_type": row[3],
                "action_config": json.loads(row[4]) if row[4] else {},
            }
            for row in rows
        ]

    def insert_due_action(self, tenant_id, automation_id, step_id, target_phone, context,
                           run_after, target_lead_id=None):
        now = datetime.datetime.now().isoformat(timespec="seconds")
        cursor = self.conn.execute(
            "INSERT INTO due_actions (tenant_id, automation_id, step_id, target_phone, "
            "target_lead_id, context, run_after, status, attempts, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?)",
            (tenant_id, automation_id, step_id, target_phone, target_lead_id,
             json.dumps(context, ensure_ascii=False), run_after, now),
        )
        self.conn.commit()
        return self.get_due_action(cursor.lastrowid)

    def get_due_action(self, due_action_id):
        row = self.conn.execute(
            "SELECT id, tenant_id, automation_id, step_id, target_phone, target_lead_id, "
            "context, run_after, status, attempts FROM due_actions WHERE id = ?",
            (due_action_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "id": row[0],
            "tenant_id": row[1],
            "automation_id": row[2],
            "step_id": row[3],
            "target_phone": row[4],
            "target_lead_id": row[5],
            "context": json.loads(row[6]) if row[6] else {},
            "run_after": row[7],
            "status": row[8],
            "attempts": row[9],
        }

    # UPDATE מותנה (WHERE status='pending') - מגן מפני ביצוע כפול אם כמה הרצות חופפות
    # (רלוונטי בעיקר ל-poller העתידי, לא בשימוש ב-MVP הנוכחי שמבצע סינכרונית)
    def claim_due_action(self, due_action_id):
        now = datetime.datetime.now().isoformat(timespec="seconds")
        cursor = self.conn.execute(
            "UPDATE due_actions SET status = 'claimed', claimed_at = ? "
            "WHERE id = ? AND status = 'pending'",
            (now, due_action_id),
        )
        self.conn.commit()
        return cursor.rowcount == 1

    def mark_sent(self, due_action_id):
        self.conn.execute("UPDATE due_actions SET status = 'sent' WHERE id = ?", (due_action_id,))
        self.conn.commit()

    # טלפונים (כמו שנשמרו ב-due_actions) שכבר נשלחה אליהם בהצלחה תבנית מסוימת דרך אוטומציה -
    # משמש את הבוט לזהות מי קיבלה הטבה בהודעה (למשל אימון רולר במתנה, ראו customer_assistant)
    def phones_sent_template(self, template_name):
        rows = self.conn.execute(
            "SELECT DISTINCT d.target_phone FROM due_actions d "
            "JOIN automation_steps s ON s.id = d.step_id "
            "WHERE d.status = 'sent' AND s.action_config LIKE ?",
            (f'%"{template_name}"%',),
        ).fetchall()
        return [row[0] for row in rows]

    def mark_failed(self, due_action_id):
        self.conn.execute(
            "UPDATE due_actions SET status = 'failed', attempts = attempts + 1 WHERE id = ?",
            (due_action_id,),
        )
        self.conn.commit()

    # נסרקת ע"י /tasks/automations-run (poller) - פעולות שהגיע זמנן ועדיין pending
    def get_due(self, limit=50):
        now = datetime.datetime.now().isoformat(timespec="seconds")
        rows = self.conn.execute(
            "SELECT id, tenant_id, automation_id, step_id, target_phone, target_lead_id, "
            "context, run_after, status, attempts FROM due_actions "
            "WHERE status = 'pending' AND run_after <= ? ORDER BY run_after LIMIT ?",
            (now, limit),
        ).fetchall()
        return [
            {
                "id": row[0], "tenant_id": row[1], "automation_id": row[2], "step_id": row[3],
                "target_phone": row[4], "target_lead_id": row[5],
                "context": json.loads(row[6]) if row[6] else {},
                "run_after": row[7], "status": row[8], "attempts": row[9],
            }
            for row in rows
        ]

    # שורות שנתפסו (claimed) ע"י הרצה שככל הנראה לא סיימה (תהליך נפל וכו') - במקום לנסות
    # שוב לנצח בלי בקרה, מסמנים כנכשל במפורש בהרצה הבאה (ראו §4 בתוכנית)
    def reclaim_stale_claims(self, stale_after_minutes=10):
        threshold = (
            datetime.datetime.now() - datetime.timedelta(minutes=stale_after_minutes)
        ).isoformat(timespec="seconds")
        rows = self.conn.execute(
            "SELECT id, automation_id, target_phone FROM due_actions "
            "WHERE status = 'claimed' AND claimed_at < ?",
            (threshold,),
        ).fetchall()
        for row in rows:
            self.mark_failed(row[0])
        return [{"id": row[0], "automation_id": row[1], "target_phone": row[2]} for row in rows]

    # wamid: מזהה ההודעה שהוחזר מוואטסאפ (רק בהצלחה) - מפתח לקישור חזרה לעדכון סטטוס משלוח
    # עתידי (webhook נפרד, ראו update_delivery_status)
    def log_execution(self, automation_id, target_phone, status, channel, detail, due_action_id=None, wamid=None):
        self.conn.execute(
            "INSERT INTO automation_executions (due_action_id, automation_id, target_phone, "
            "status, channel, detail, created_at, wamid) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (due_action_id, automation_id, target_phone, status, channel, detail,
             datetime.datetime.now().isoformat(timespec="seconds"), wamid),
        )
        self.conn.commit()

    # מעדכנת את סטטוס המשלוח (sent/delivered/read/failed) לפי wamid - ראו אותו רעיון ב-
    # customer_bot_message_repository.py.update_delivery_status
    def update_delivery_status(self, wamid, status):
        self.conn.execute(
            "UPDATE automation_executions SET delivery_status = ? WHERE wamid = ?", (status, wamid)
        )
        self.conn.commit()

    # בשימוש ע"י resolver-ים דינמיים שצריכים cooldown אנטי-ספאם (כרגע רק
    # _resolve_expiring_sessions_recipients ב-engine.py - ראו שם למה) - בודקת אם כבר נשלחה
    # בהצלחה הודעה מהאוטומציה הזו לטלפון הזה בטווח הימים האחרון
    def has_recent_execution(self, automation_id, phone, since_days, status="success"):
        cutoff = (datetime.datetime.now() - datetime.timedelta(days=since_days)).isoformat(timespec="seconds")
        row = self.conn.execute(
            "SELECT 1 FROM automation_executions WHERE automation_id = ? AND target_phone = ? "
            "AND status = ? AND created_at >= ? LIMIT 1",
            (automation_id, phone, status, cutoff),
        ).fetchone()
        return row is not None

    # הטלפונים שקיבלו בהצלחה את תבנית הוואטסאפ הזו מכל אוטומציה/קמפיין בטווח הימים האחרון - כדי
    # שאוטומציה חדשה לא תשלח שוב את אותה הודעה בדיוק למי שכבר קיבלה אותה מקמפיין ידני קודם
    def phones_sent_template_since(self, template_name, since_days):
        cutoff = (datetime.datetime.now() - datetime.timedelta(days=since_days)).isoformat(timespec="seconds")
        automation_ids = [
            row[0] for row in self.conn.execute(
                "SELECT automation_id, action_config FROM automation_steps WHERE action_type = 'send_whatsapp_message'"
            ).fetchall()
            if _template_name_of(row[1]) == template_name
        ]
        if not automation_ids:
            return set()
        placeholders = ",".join("?" * len(automation_ids))
        return {
            row[0] for row in self.conn.execute(
                f"SELECT DISTINCT target_phone FROM automation_executions WHERE status = 'success' "
                f"AND created_at >= ? AND automation_id IN ({placeholders})",
                (cutoff, *automation_ids),
            ).fetchall()
        }

    # --- קריאה/עריכה לממשק הניהול (עמוד "אוטומציות") ---

    def get_all(self, tenant_id=1):
        rows = self.conn.execute(
            "SELECT id, name, trigger_type, enabled, created_at, trigger_config FROM automations "
            "WHERE tenant_id = ? AND deleted_at IS NULL ORDER BY id",
            (tenant_id,),
        ).fetchall()
        automations = []
        for row in rows:
            automation_id = row[0]
            success_count, failed_count = self.conn.execute(
                "SELECT "
                "SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END), "
                "SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) "
                "FROM automation_executions WHERE automation_id = ?",
                (automation_id,),
            ).fetchone()
            trigger_type = row[2]
            trigger_config = json.loads(row[5]) if row[5] else {}
            # ל-audience_source דינמי (נגזר חי מ-Arbox בכל הרצה - ראו DYNAMIC_AUDIENCE_SOURCES
            # ב-atlas/automations/engine.py, מקור האמת לרשימה הזו) אין "רשימה" קבועה לספור -
            # מוצג "-" (None) בדיוק כמו אוטומציה מבוססת-אירוע. מוכפל כאן במתכוון (לא מייבאים
            # את engine.py לשכבת ה-repository) - אם מוסיפים audience_source דינמי חדש, לעדכן גם כאן
            is_manual_audience = (
                trigger_type == "scheduled"
                and trigger_config.get("audience_source") not in (
                    "arbox_birthday", "arbox_membership_expiring", "arbox_expiring_sessions",
                    "arbox_active_members", "arbox_trial_reminder", "arbox_churned", "arbox_lost_leads",
                    "arbox_converted_leads", "arbox_trial_no_show", "arbox_trial_not_returned",
                    "arbox_attendance_milestone",
                )
            )
            expected_recipient_count = None
            if is_manual_audience:
                recipients_count, blacklist_count = self.conn.execute(
                    "SELECT "
                    "(SELECT COUNT(*) FROM automation_recipients WHERE automation_id = ?), "
                    "(SELECT COUNT(*) FROM automation_recipients r "
                    " JOIN global_blacklist b ON b.phone = r.phone "
                    " WHERE r.automation_id = ? AND b.tenant_id = ?)",
                    (automation_id, automation_id, tenant_id),
                ).fetchone()
                expected_recipient_count = (recipients_count or 0) - (blacklist_count or 0)
            automations.append({
                "id": automation_id,
                "name": row[1],
                "trigger_type": trigger_type,
                "enabled": bool(row[3]),
                "created_at": row[4],
                "trigger_config": trigger_config,
                "success_count": success_count or 0,
                "failed_count": failed_count or 0,
                "expected_recipient_count": expected_recipient_count,
            })
        return automations

    def get_by_id(self, automation_id, tenant_id=1):
        row = self.conn.execute(
            "SELECT id, name, trigger_type, enabled, created_at, trigger_config, last_run_at, send_enabled "
            "FROM automations WHERE id = ? AND tenant_id = ? AND deleted_at IS NULL",
            (automation_id, tenant_id),
        ).fetchone()
        if row is None:
            return None
        return {
            "id": row[0], "name": row[1], "trigger_type": row[2],
            "enabled": bool(row[3]), "created_at": row[4],
            "trigger_config": json.loads(row[5]) if row[5] else {},
            "last_run_at": row[6],
            "send_enabled": bool(row[7]),
        }

    # --- יצירה/עריכה של אוטומציות מתוזמנות (trigger_type='scheduled') דרך הממשק ---

    def create_automation(self, name, trigger_type, trigger_config, tenant_id=1):
        now = datetime.datetime.now().isoformat(timespec="seconds")
        cursor = self.conn.execute(
            "INSERT INTO automations (tenant_id, name, trigger_type, trigger_config, enabled, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, 1, ?, ?)",
            (tenant_id, name, trigger_type, json.dumps(trigger_config, ensure_ascii=False), now, now),
        )
        self.conn.commit()
        return cursor.lastrowid

    def add_step(self, automation_id, step_order, delay_minutes, action_type, action_config):
        self.conn.execute(
            "INSERT INTO automation_steps (automation_id, step_order, delay_minutes, action_type, "
            "action_config) VALUES (?, ?, ?, ?, ?)",
            (automation_id, step_order, delay_minutes, action_type,
             json.dumps(action_config, ensure_ascii=False)),
        )
        self.conn.commit()

    def update_schedule(self, automation_id, trigger_config):
        now = datetime.datetime.now().isoformat(timespec="seconds")
        self.conn.execute(
            "UPDATE automations SET trigger_config = ?, updated_at = ? WHERE id = ?",
            (json.dumps(trigger_config, ensure_ascii=False), now, automation_id),
        )
        self.conn.commit()

    # אוטומציות מתוזמנות מופעלות (לא מבוססות-אירוע) - נסרקות ע"י process_scheduled_automations
    def get_scheduled_automations(self, tenant_id=1):
        rows = self.conn.execute(
            "SELECT id, name, trigger_config, last_run_at, send_enabled FROM automations "
            "WHERE trigger_type = 'scheduled' AND tenant_id = ? AND enabled = 1 AND deleted_at IS NULL",
            (tenant_id,),
        ).fetchall()
        return [
            {
                "id": row[0], "name": row[1],
                "trigger_config": json.loads(row[2]) if row[2] else {},
                "last_run_at": row[3],
                "send_enabled": bool(row[4]),
            }
            for row in rows
        ]

    # תופסת את ההרצה המתוזמנת בצורה אטומית (compare-and-swap על last_run_at): רק הקורא הראשון שרואה
    # את הערך הישן מצליח לעדכן אותו, וכל הרצה חופפת של ה-poller מקבלת False ולא יוצרת נמענים שוב.
    # בלי זה, שליחה ל-288 נמענות (דקות) חפפה להרצת cron נוספת, וכל אחת תזמנה את כל הרשימה מחדש
    def claim_scheduled_run(self, automation_id, previous_last_run_at, when):
        cursor = self.conn.execute(
            "UPDATE automations SET last_run_at = ? WHERE id = ? AND COALESCE(last_run_at, '') = ?",
            (when, automation_id, previous_last_run_at or ""),
        )
        self.conn.commit()
        return cursor.rowcount == 1

    def update_last_run(self, automation_id, when):
        self.conn.execute("UPDATE automations SET last_run_at = ? WHERE id = ?", (when, automation_id))
        self.conn.commit()

    # --- רשימת נמענים ידנית (לאוטומציות מתוזמנות בלבד) ---

    def add_recipient(self, automation_id, phone, full_name):
        now = datetime.datetime.now().isoformat(timespec="seconds")
        self.conn.execute(
            "INSERT INTO automation_recipients (automation_id, phone, full_name, created_at) "
            "VALUES (?, ?, ?, ?)",
            (automation_id, phone, full_name, now),
        )
        self.conn.commit()

    def remove_recipient(self, recipient_id):
        self.conn.execute("DELETE FROM automation_recipients WHERE id = ?", (recipient_id,))
        self.conn.commit()

    # first_name נגזר מ-full_name (לא עמודה נפרדת ב-DB) - כדי שתבניות/טקסטים שמשתמשים
    # ב-{first_name} (כמו שאר הקהלים הדינמיים, ראו _resolve_trial_no_show_recipients
    # ב-engine.py) יעבדו גם לרשימה ידנית, ולא רק ב-{full_name}. מאומת בפועל: שידור אמיתי
    # נכשל על כל 56 הנמענים עם "שגיאה ברינדור פרמטרי התבנית: 'first_name'" לפני התיקון הזה
    def get_recipients(self, automation_id):
        rows = self.conn.execute(
            "SELECT id, phone, full_name FROM automation_recipients WHERE automation_id = ? ORDER BY id",
            (automation_id,),
        ).fetchall()
        return [
            {
                "id": row[0], "phone": row[1], "full_name": row[2],
                "first_name": (row[2].split(maxsplit=1)[0] if row[2] else ""),
            }
            for row in rows
        ]

    # --- בלאקליסט גלובלי (משותף לכל האוטומציות המתוזמנות, לא פר-אוטומציה - ראו automation_db.py) ---

    def add_to_global_blacklist(self, phone, full_name=None, tenant_id=1):
        now = datetime.datetime.now().isoformat(timespec="seconds")
        self.conn.execute(
            "INSERT OR IGNORE INTO global_blacklist (tenant_id, phone, full_name, created_at) "
            "VALUES (?, ?, ?, ?)",
            (tenant_id, phone, full_name, now),
        )
        self.conn.commit()

    def remove_from_global_blacklist(self, blacklist_id):
        self.conn.execute("DELETE FROM global_blacklist WHERE id = ?", (blacklist_id,))
        self.conn.commit()

    def get_global_blacklist(self, tenant_id=1):
        rows = self.conn.execute(
            "SELECT id, phone, full_name FROM global_blacklist WHERE tenant_id = ? ORDER BY id",
            (tenant_id,),
        ).fetchall()
        return [{"id": row[0], "phone": row[1], "full_name": row[2]} for row in rows]

    # מחיקה רכה (ראו deleted_at ב-automation_db.py): מכבה, מסתירה מכל מקום, ומבטלת הודעות שעוד
    # ממתינות לשליחה בתור (due_actions) - כדי שאוטומציה שנמחקה לא תשלח כלום אחרי המחיקה.
    # מחזירה כמה הודעות ממתינות בוטלו
    def delete_automation(self, automation_id):
        now = datetime.datetime.now().isoformat(timespec="seconds")
        self.conn.execute(
            "UPDATE automations SET enabled = 0, deleted_at = ?, updated_at = ? WHERE id = ? AND deleted_at IS NULL",
            (now, now, automation_id),
        )
        cursor = self.conn.execute(
            "UPDATE due_actions SET status = 'cancelled' WHERE automation_id = ? AND status = 'pending'",
            (automation_id,),
        )
        self.conn.commit()
        return cursor.rowcount

    # הפסים בכרטיס הפתוח: ימי ההרצה האחרונים (יום = הרצה), מהישן לחדש
    def get_run_history(self, automation_id, limit=8):
        rows = self.conn.execute(
            "SELECT date(created_at), "
            "SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN status = 'preview' THEN 1 ELSE 0 END) "
            "FROM automation_executions WHERE automation_id = ? "
            "GROUP BY date(created_at) ORDER BY date(created_at) DESC LIMIT ?",
            (automation_id, limit),
        ).fetchall()
        return [{"date": r[0], "success": r[1] or 0, "failed": r[2] or 0, "preview": r[3] or 0} for r in reversed(rows)]

    # מתגי "הורדה" (enabled) ו"שליחה" (send_enabled): שליחה דורשת הורדה, וכיבוי הורדה מכבה גם שליחה
    def set_switches(self, automation_id, fetch=None, send=None):
        row = self.conn.execute(
            "SELECT enabled, send_enabled FROM automations WHERE id = ? AND deleted_at IS NULL", (automation_id,)
        ).fetchone()
        if row is None:
            return None
        enabled, send_enabled = bool(row[0]), bool(row[1])
        if fetch is not None:
            enabled = fetch
            if not fetch:
                send_enabled = False
        if send is not None:
            send_enabled = send
            if send:
                enabled = True
        now = datetime.datetime.now().isoformat(timespec="seconds")
        self.conn.execute(
            "UPDATE automations SET enabled = ?, send_enabled = ?, updated_at = ? WHERE id = ?",
            (int(enabled), int(send_enabled), now, automation_id),
        )
        self.conn.commit()
        return {"enabled": enabled, "send_enabled": send_enabled}

    def disable(self, automation_id):
        now = datetime.datetime.now().isoformat(timespec="seconds")
        self.conn.execute("UPDATE automations SET enabled = 0, updated_at = ? WHERE id = ?", (now, automation_id))
        self.conn.commit()

    def rename(self, automation_id, name):
        now = datetime.datetime.now().isoformat(timespec="seconds")
        self.conn.execute("UPDATE automations SET name = ?, updated_at = ? WHERE id = ?", (name, now, automation_id))
        self.conn.commit()

    # trigger_config גם לאוטומציות מיידיות (שם נשמרות רק ההגדרות: חד-פעמית, בלאקליסט זמני, עדכונים)
    def set_trigger_config(self, automation_id, trigger_config):
        now = datetime.datetime.now().isoformat(timespec="seconds")
        self.conn.execute(
            "UPDATE automations SET trigger_config = ?, updated_at = ? WHERE id = ?",
            (json.dumps(trigger_config, ensure_ascii=False), now, automation_id),
        )
        self.conn.commit()

    # מחליפה את action_config של שלב (נוסחים רנדומליים, מספר שולח וכו'). שומרת היסטוריה כמו update_step
    def set_step_action_config(self, step_id, action_config):
        self.conn.execute(
            "UPDATE automation_steps SET action_config = ? WHERE id = ?",
            (json.dumps(action_config, ensure_ascii=False), step_id),
        )
        self.conn.commit()

    # שכפול: אותו תזמון ואותם שלבים, כבויה, בלי היסטוריה
    def duplicate_automation(self, automation_id):
        row = self.conn.execute(
            "SELECT tenant_id, name, trigger_type, trigger_config FROM automations WHERE id = ?", (automation_id,),
        ).fetchone()
        if row is None:
            return None
        now = datetime.datetime.now().isoformat(timespec="seconds")
        cursor = self.conn.execute(
            "INSERT INTO automations (tenant_id, name, trigger_type, trigger_config, enabled, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 0, ?, ?)",
            (row[0], f"{row[1]} (עותק)", row[2], row[3], now, now),
        )
        new_id = cursor.lastrowid
        self.conn.execute(
            "INSERT INTO automation_steps (automation_id, step_order, delay_minutes, action_type, action_config) "
            "SELECT ?, step_order, delay_minutes, action_type, action_config FROM automation_steps "
            "WHERE automation_id = ? ORDER BY step_order",
            (new_id, automation_id),
        )
        self.conn.commit()
        return new_id

    # לעדכונים (push) אחרי סבב שליחה: כמה נשלחו/נכשלו לכל אוטומציה מאז מזהה יומן נתון
    def max_execution_id(self):
        return self.conn.execute("SELECT COALESCE(MAX(id), 0) FROM automation_executions").fetchone()[0]

    def execution_counts_since(self, execution_id):
        rows = self.conn.execute(
            "SELECT automation_id, "
            "SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) "
            "FROM automation_executions WHERE id > ? GROUP BY automation_id",
            (execution_id,),
        ).fetchall()
        return {r[0]: {"success": r[1] or 0, "failed": r[2] or 0} for r in rows}

    def toggle_enabled(self, automation_id):
        now = datetime.datetime.now().isoformat(timespec="seconds")
        self.conn.execute(
            "UPDATE automations SET enabled = 1 - enabled, updated_at = ? WHERE id = ? AND deleted_at IS NULL",
            (now, automation_id),
        )
        self.conn.commit()

    def get_recent_executions(self, automation_id, limit=50):
        rows = self.conn.execute(
            "SELECT id, target_phone, status, channel, detail, created_at, delivery_status "
            "FROM automation_executions WHERE automation_id = ? ORDER BY id DESC LIMIT ?",
            (automation_id, limit),
        ).fetchall()
        return [
            {
                "id": row[0], "target_phone": row[1], "status": row[2],
                "channel": row[3], "detail": row[4], "created_at": row[5], "delivery_status": row[6],
            }
            for row in rows
        ]

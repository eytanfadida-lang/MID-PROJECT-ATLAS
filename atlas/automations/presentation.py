# תצוגת אוטומציה בכרטיס בסגנון Upgrade360: שמות שדות בעברית ({first_name} -> {שם פרטי}), ערכי דוגמה לתצוגה
# בטלפון ולשליחת בדיקה, שורת התנאים מתחת לשם (מתי · למי) וההסבר המלא. רק טקסט - בלי גישה ל-DB או ל-Meta
import re

from atlas.automations.extra_audiences import AUDIENCE_SPECS

# שם שדה -> (תווית בעברית, ערך לדוגמה)
PARAM_LABELS = {
    "first_name": ("שם פרטי", "נועה"),
    "full_name": ("שם מלא", "נועה כהן"),
    "client_full_name": ("שם מלא לקוח", "נועה כהן"),
    "class_name": ("שיעור", "FITNESS MIX"),
    "staff_member": ("שם מדריך", "אפרת"),
    "coach": ("שם מדריך", "אפרת"),
    "start_time": ("שעה", "18:00"),
    "time": ("שעה", "18:00"),
    "date": ("תאריך", "20/12/2026"),
    "days": ("ימים", "7"),
    "days_left": ("ימים", "5"),
    "visit_count": ("מספר אימונים", "4"),
    "prev_count": ("מספר אימונים לפני שבועיים", "2"),
    "last_count": ("מספר אימונים שבוע שעבר", "3"),
    "weeks": ("מספר שבועות", "שבוע"),
    "classes_count": ("מספר שיעורים", "6"),
    "schedule_details": ("פירוט שיעורים", "ראשון 21/12 18:00 FITNESS MIX"),
    "membership": ("סוג רכישה", "מנוי חודשי"),
    "membership_type_name": ("סוג מנוי", "מנוי חודשי"),
    "end_date": ("תאריך סיום", "31/12/2026"),
    "meeting": ("פגישה", "ייעוץ תזונה"),
    "previous_coach": ("שם פרטי מאמן קודם", "שירן"),
    "location": ("סניף", "קרית מוצקין"),
    "location_name": ("סניף", "קרית מוצקין"),
    "sessions_left": ("ניקובים שנותרו", "1"),
    "price": ("מחיר", "350"),
    "leads": ("סך לידים שהתקבלו", "5"),
    "joined": ("סך לקוחות שהצטרפו", "2"),
    "left": ("סך לקוחות שעזבו", "1"),
    "lost": ("סך מתעניינים אבודים", "1"),
    "holds_started": ("סך לקוחות שנכנסו להקפאה", "1"),
    "holds_ended": ("סך לקוחות שיצאו מהקפאה", "0"),
    "trials": ("סך אימוני ניסיון שהתקיימו", "3"),
    "active": ("סך לקוחות פעילים", "180"),
}

_FIELD = re.compile(r"\{(\w+)\}")
_SLOT = re.compile(r"\{\{(\d+)\}\}")

EVENT_LABELS = {
    "trial_booked": "נקבע אימון ניסיון דרך הבוט",
    "arbox_trial_class": "נקבע אימון ניסיון ב-Arbox",
    "arbox_purchase": "בוצעה רכישה ב-Arbox",
    "arbox_membership_hold": "הוקפא מנוי ב-Arbox",
    "arbox_credit_refusal": "חיוב בהוראת קבע נכשל",
    "arbox_entry_from_waiting_list": "לקוחה נכנסה לשיעור מרשימת המתנה",
    "arbox_confirm_entry_from_waiting_list": "התפנה מקום מרשימת המתנה",
    "arbox_cancelled_membership": "בוטל מנוי ב-Arbox",
    "landing_page_lead": "נכנס ליד מדף הנחיתה",
    "arbox_lead_status_change": "עודכן סטטוס של ליד ב-Arbox",
    "arbox_lost_lead": "ליד הועבר לפנייה אבודה",
    "arbox_lead_converted": "ליד הפך ללקוחה",
    "arbox_cancelled_class": "בוטל שיעור (למתאמנות הרשומות)",
    "arbox_cancelled_class_coach": "בוטל שיעור (למאמנת)",
    "arbox_coach_change": "הוחלפה מאמנת בשיעור",
    "arbox_book_session": "נקבעה פגישה",
    "arbox_edit_session": "עודכנה פגישה",
    "arbox_cancel_session": "בוטלה פגישה",
}

WEEKDAY_NAMES = ["שני", "שלישי", "רביעי", "חמישי", "שישי", "שבת", "ראשון"]
_WEEK_ORDER = [6, 0, 1, 2, 3, 4, 5]


def field_label(key):
    return PARAM_LABELS.get(key, (key, key))[0]


def _example_context():
    return {key: example for key, (_, example) in PARAM_LABELS.items()}


class _Fallback(dict):
    def __missing__(self, key):
        return field_label(key)


# "{first_name}" -> "{שם פרטי}"
def humanize(fragment):
    return _FIELD.sub(lambda m: "{" + field_label(m.group(1)) + "}", fragment or "")


def fill_example(fragment):
    return _FIELD.sub(lambda m: _Fallback(_example_context())[m.group(1)], fragment or "")


# גוף ההודעה לתצוגה: (עם שמות שדות, עם ערכי דוגמה). body_text = גוף התבנית ממטא (עם {{1}}), או None במצב טקסט
def message_preview(action_config, body_text=None):
    if not action_config:
        return "", ""
    if action_config.get("mode") == "template":
        params = action_config.get("param_templates") or []
        if not body_text:
            name = action_config.get("template_name") or ""
            labels = " | ".join(humanize(p) for p in params)
            return f"תבנית: {name}" + (f" ({labels})" if labels else ""), ""

        def slot(index, render):
            i = int(index) - 1
            return render(params[i]) if 0 <= i < len(params) else "{{" + index + "}}"

        shown = _SLOT.sub(lambda m: slot(m.group(1), humanize), body_text)
        filled = _SLOT.sub(lambda m: slot(m.group(1), fill_example), body_text)
        return shown, filled
    text = action_config.get("text_template") or ""
    return humanize(text), fill_example(text)


def example_params(action_config):
    return [fill_example(p) for p in (action_config or {}).get("param_templates") or []]


def _days_text(n, unit="ימים"):
    n = int(n or 0)
    return "יום אחד" if n == 1 else f"{n} {unit}"


def _hour_text(tc):
    hour = int(tc.get("before_hour", 12) or 12)
    return f"{'החל מהשעה' if tc.get('time_filter') == 'after' else 'עד השעה'} {hour:02d}:00"


def _schedule_text(tc):
    kind = tc.get("schedule_type")
    if kind == "once":
        return f"חד-פעמית ב-{(tc.get('run_at') or '').replace('T', ' ')}"
    if kind == "monthly":
        return f"ב-{tc.get('day_of_month', 1)} לחודש"
    if kind == "weekly":
        days = tc.get("weekdays") or [tc.get("weekday", 0)]
        if len(days) == 7:
            return "כל יום"
        return "בימי " + ", ".join(WEEKDAY_NAMES[d] for d in _WEEK_ORDER if d in days)
    return "כל יום"


# (מתי, למי) - השורה המקווקוות מתחת לשם תת-האוטומציה
def describe(automation):
    trigger_type = automation.get("trigger_type")
    tc = automation.get("trigger_config") or {}
    if trigger_type != "scheduled":
        return f"נשלחת מיד כש{EVENT_LABELS.get(trigger_type, trigger_type)}", "ללקוחה שהאירוע שלה"

    source = tc.get("audience_source")
    when, who = _schedule_text(tc), "רשימה ידנית"
    locations = tc.get("locations") or []
    branch = ("סניף " + ", ".join(locations)) if locations else ""

    if source == "arbox_birthday":
        before = int(tc.get("days_before", 0) or 0)
        when = f"יישלח {_days_text(before)} לפני יום ההולדת" if before else "יישלח ביום ההולדת"
        who = {"active": "ללקוחות פעילים", "inactive": "ללקוחות עבר"}.get(tc.get("audience_status"), "לכל הלקוחות")
    elif source in ("arbox_trial_reminder", "arbox_lesson_reminder"):
        day = "באותו יום" if tc.get("reminder_timing") == "same_day" else "יום לפני"
        when = f"יישלח {day} עבור אימונים {_hour_text(tc)}"
        if source == "arbox_trial_reminder":
            who = "למתאמנות באימון ניסיון"
        else:
            kind = {"first": "באימון ראשון", "trial": "באימון ניסיון"}.get(tc.get("lesson_kind"), "")
            target = "למאמנת" if tc.get("send_to") == "coach" else "למתאמנות"
            classes = tc.get("class_names") or ""
            who = f"{target} {kind}".strip() + (f" ב-{classes}" if classes else " בכל סוגי האימונים")
        if branch:
            who += f" · {branch}"
    elif source == "arbox_trial_followup":
        when = f"יישלח {_days_text(tc.get('days_after', 1))} אחרי אימון הניסיון"
        who = {"converted": "למי שהגיעה ונרשמה", "not_converted": "למי שהגיעה ולא נרשמה",
               "no_show": "למי שלא הגיעה"}.get(tc.get("outcome"), "")
    elif source == "arbox_visit_number":
        when = f"יישלח אחרי האימון ה-{tc.get('visit_number')} מתחילת המנוי"
        who = "למתאמנות חדשות"
    elif source == "arbox_attendance_milestone":
        when = f"יישלח כל {tc.get('milestone_interval', 10)} אימונים"
        who = "לכל המתאמנות"
    elif source == "arbox_absence":
        when = f"מסר עבור מי שלא הייתה {_days_text(tc.get('days_absent'))} בסטודיו"
        who = {"without": "בלי שיעורים עתידיים", "with": "עם שיעורים עתידיים"}.get(tc.get("future"), "כל המנויות")
    elif source == "arbox_attendance_trend":
        weeks = max(1, int(tc.get("resend_cooldown_days", 28) or 28) // 7)
        when = f"יישלח לכל לקוחה פעם ב-{weeks} שבועות"
        who = {"up": "מספר אימונים בעלייה", "down": "מספר אימונים בירידה"}.get(tc.get("trend"), "מספר אימונים ללא שינוי")
    elif source == "arbox_hold_ending":
        when = f"יישלח {_days_text(tc.get('days_before', 1))} לפני סיום ההקפאה"
        who = {"without": "בלי שיעורים עתידיים", "with": "עם שיעורים עתידיים"}.get(tc.get("future"), "לכל המוקפאות")
    elif source == "arbox_membership_expiring":
        when = f"יישלח {_days_text(tc.get('days_before', 5))} לפני סיום המנוי"
        who = "לכל סוגי המנויים"
    elif source == "arbox_expiring_sessions":
        when = f"יישלח כשנותרו {tc.get('sessions_left', 1)} ניקובים"
        who = "לבעלות כרטיסייה"
    elif source == "arbox_leads_in_process":
        when = f"יישלח {_days_text(tc.get('days_since'))} אחרי הפנייה"
        who = "למתעניינות שעדיין בתהליך"
    elif source == "arbox_churned":
        when = f"יישלח {_days_text(tc.get('days_since'))} אחרי סיום המנוי"
        who = "ללקוחות שעזבו"
    elif source == "arbox_lost_leads":
        when = f"יישלח {_days_text(tc.get('days_since'))} אחרי שהפנייה נסגרה"
        who = "למתעניינות אבודות"
    elif source == "arbox_converted_leads":
        when = f"יישלח {_days_text(tc.get('days_since'))} אחרי ההצטרפות"
        who = "למתעניינות שהפכו ללקוחות"
    elif source in ("arbox_trial_no_show", "arbox_trial_not_returned"):
        when = f"שבועי, על אימוני ניסיון מ-{tc.get('window_days', 30)} הימים האחרונים"
        who = "למי שלא הגיעה לניסיון" if source == "arbox_trial_no_show" else "למי שהגיעה ולא המשיכה"
    elif source == "arbox_management_summary":
        when = "סיכום של אותו היום" if tc.get("period") != "monthly" else "סיכום של החודש"
        who = f"תישלח ל{tc.get('staff_name') or 'מנהלת הסטודיו'}"
    elif source == "arbox_coach_weekly_schedule":
        when = "הלו\"ז של השבוע הבא"
        who = "לכל מאמנת שיש לה שיעורים"
    elif source == "arbox_active_members":
        who = "ללקוחות פעילים"
        if tc.get("membership_types"):
            who += f" ({len(tc['membership_types'])} סוגי מנוי)"
        if branch:
            who += f" · {branch}"
    elif source in AUDIENCE_SPECS:
        who = AUDIENCE_SPECS[source]["label"]
    return when, who


def explain(automation, fetch_time=None, send_time=None):
    when, who = describe(automation)
    tc = automation.get("trigger_config") or {}
    lines = [f"מי מקבלת: {who}.", f"מתי: {when}."]
    if automation.get("trigger_type") == "scheduled":
        lines.append(f"ימים: {_schedule_text(tc)}.")
        if tc.get("schedule_type") != "once":
            if tc.get("stage_time"):
                lines.append(f"הרשימה נשלפת מ-Arbox ב-{tc['stage_time']} וההודעות יוצאות ב-{tc.get('time_of_day')}.")
            elif tc.get("time_of_day"):
                lines.append(f"הרשימה נשלפת וההודעות יוצאות ב-{tc['time_of_day']}.")
        lines.append("לקוחות שברשימת ההחרגה (בלאקליסט) לא יקבלו.")
    lines.append("הורדה דלוקה ושליחה כבויה: הרשימה נשלפת ונרשמת ב'הרצות אחרונות' בלי לשלוח, כדי לבדוק מי הייתה מקבלת.")
    return " ".join(lines)


# ---- מהעורך בחזרה למבנה ששומרים: הטקסט נערך עם שמות שדות בעברית ({שם פרטי}) ----

# לבחירה בכפתור {} בעורך: תווית אחת לכל שדה (בלי כפילויות כמו שעה/time)
def field_choices():
    seen, result = set(), []
    for key, (label, _) in PARAM_LABELS.items():
        if label not in seen:
            seen.add(label)
            result.append(label)
    return result


def _key_for_label(label, preferred_keys):
    candidates = [key for key, (lbl, _) in PARAM_LABELS.items() if lbl == label]
    for key in preferred_keys:
        if key in candidates:
            return key
    if candidates:
        return candidates[0]
    if label in PARAM_LABELS or re.fullmatch(r"\w+", label or "") and label.isascii():
        return label  # כבר שם שדה באנגלית
    return None


def _keys_in(fragments):
    keys = []
    for fragment in fragments or []:
        keys.extend(_FIELD.findall(fragment or ""))
    return keys


# טקסט חופשי: "{שם פרטי}" -> "{first_name}". מחזירה (טקסט, שגיאה)
def text_from_editor(text, current_text=""):
    preferred = _keys_in([current_text])
    unknown = []

    def sub(match):
        key = _key_for_label(match.group(1).strip(), preferred)
        if key is None:
            unknown.append(match.group(1))
            return match.group(0)
        return "{" + key + "}"

    result = re.sub(r"\{([^{}]+)\}", sub, text or "")
    if unknown:
        return None, "שדה לא מוכר: " + ", ".join("{" + u + "}" for u in unknown)
    return result, None


# תבנית מטא: "{שם פרטי}" -> {{1}} לפי סדר ההופעה (אותו שדה פעמיים = אותו מספר). מחזירה
# (גוף התבנית, param_templates, ערכי דוגמה, שגיאה)
def template_from_editor(text, current_params=()):
    preferred = _keys_in(current_params)
    order, unknown = [], []

    def sub(match):
        key = _key_for_label(match.group(1).strip(), preferred)
        if key is None:
            unknown.append(match.group(1))
            return match.group(0)
        if key not in order:
            order.append(key)
        return "{{%d}}" % (order.index(key) + 1)

    body = re.sub(r"\{([^{}]+)\}", sub, (text or "").strip())
    if unknown:
        return None, None, None, "שדה לא מוכר: " + ", ".join("{" + u + "}" for u in unknown)
    if not body:
        return None, None, None, "ההודעה ריקה."
    if len(body) > 1024:
        return None, None, None, "מטא מגבילה תבנית ל-1024 תווים."
    if re.match(r"^\s*\{\{", body) or re.search(r"\{\{\d+\}\}[\s.,!?:;)]*$", body):
        return None, None, None, "מטא לא מקבלת שדה בתחילת ההודעה או בסופה - הוסיפי מילה לפניו/אחריו."
    params = ["{" + key + "}" for key in order]
    examples = [PARAM_LABELS.get(key, (key, key))[1] for key in order]
    return body, params, examples, None

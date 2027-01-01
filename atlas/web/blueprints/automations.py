import re

from flask import Blueprint, render_template, redirect, url_for, flash, abort, request, jsonify

from atlas.data.context import get_repos
from atlas.core.auth import capability_required
from atlas.core.roles import CAP_MARKETING
from atlas.automations.engine import SCHEDULE_TYPES, DYNAMIC_AUDIENCE_SOURCES
from atlas.automations.extra_audiences import AUDIENCE_SPECS, parse_params as parse_audience_params
from atlas.automations import presentation
from atlas.integrations.whatsapp import bot as whatsapp_bot
from atlas.services.automation_recipient_bulk_import import import_recipients_from_file

# עמוד ניהול למנוע האוטומציות (ראו atlas/automations/engine.py) - טבלה אחת מאוחדת (לא
# רשימה+עמוד פרטים נפרד): כל שורה כוללת עריכת תוכן/תזמון/נמענים inline (מורחבת/מוסתרת
# ב-<details>, בלי JS מעבר לפעלה/כיבוי שדות התזמון בטופס היצירה/עריכה - ראו list.html).
# אוטומציות מבוססות-אירוע (כמו "הרשמה לשיעור ניסיון") עדיין מוגדרות בקוד בלבד (seed ב-
# atlas/data/automation_db.py). אוטומציות מתוזמנות (trigger_type="scheduled") נוצרות ונערכות
# לגמרי דרך הממשק. בלאקליסט הוא גלובלי (משותף לכל האוטומציות) - עמוד נפרד, לא פר-שורה
bp = Blueprint("automations", __name__, url_prefix="/automations")


# הקהלים הנוספים (extra_audiences.AUDIENCE_SPECS) זמינים בכל תבנית - הטופס והרשימה נבנים מהם
@bp.app_context_processor
def _inject_audience_specs():
    return {"audience_specs": AUDIENCE_SPECS}

_WEEKDAY_LABELS = ["שני", "שלישי", "רביעי", "חמישי", "שישי", "שבת", "ראשון"]

# שולפת תבניות וואטסאפ מאושרות (מ-Meta בלבד, ראו atlas/web/blueprints/whatsapp_templates.py -
# אין שמירה מקומית) לשימוש כ"תוכן הודעה" באוטומציה, במקום טקסט חופשי - עוקף את חלון 24
# השעות (ראו _send_template_action ב-engine.py). נכשלת בשקט לרשימה ריקה (לא WABA ID מוגדר,
# או שגיאת רשת) - עמוד האוטומציות לא אמור "להישבר" בגלל זה, רק לא להציג אפשרות תבנית
def _get_approved_templates():
    config = whatsapp_bot.CUSTOMER_BOT
    if not whatsapp_bot.load_waba_id(config):
        return []
    try:
        templates = whatsapp_bot.list_message_templates_cached(config)
    except Exception:
        return []
    enriched = []
    for t in templates:
        if t.get("status") != "APPROVED":
            continue
        body_text = next(
            (c.get("text", "") for c in t.get("components", []) if c.get("type") == "BODY"), ""
        )
        enriched.append({
            "name": t.get("name"), "language": t.get("language"), "body_text": body_text,
            "placeholder_count": len(set(re.findall(r"\{\{(\d+)\}\}", body_text))),
        })
    return enriched


# שני הסניפים הפיזיים היחידים של העסק (מאומת מול location_name בכל קריאות Arbox לאורך הפרויקט -
# אין endpoint ב-Arbox שמחזיר "רשימת סניפים" בפני עצמה, אז קבוע כאן בקוד). בשימוש לבחירה מרובה
# בטופס "לקוחות פעילים" (ראו _parse_schedule_form) - ואם תתווסף אוטומציה נוספת שצריכה סינון
# לפי סניף, ראוי לשלוף מכאן ולא לשכפל את הרשימה
LOCATIONS = ["קרית מוצקין", "טירת הכרמל"]

# קיבוץ אוטומציות לקטגוריות בעמוד הרשימה (כל קטגוריה היא <details> מתקפל, ראו list.html) -
# אותו רעיון כמו הקטגוריות ב-Upgrade360, לא זהה להן (שם לכל הודעה יש קטגוריה משלה ידנית,
# כאן נגזר אוטומטית מ-audience_source/trigger_type כדי שלא נצטרך לתחזק את זה ידנית בכל
# אוטומציה חדשה). סדר ה-dict קובע את סדר הקטגוריות בעמוד
_CATEGORY_LABELS = {
    "reminders": "תזכורות",
    "retention": "שימור ושיחזור לקוחות",
    "broadcast": "הודעות כלליות",
    "staff": "צוות וניהול",
    "manual": "רשימה ידנית",
    "immediate": "הודעות מיידיות (מבוססות אירוע)",
}
_REMINDER_AUDIENCE_SOURCES = (
    "arbox_birthday", "arbox_membership_expiring", "arbox_expiring_sessions", "arbox_trial_reminder",
    "arbox_attendance_milestone",
)
_RETENTION_AUDIENCE_SOURCES = (
    "arbox_churned", "arbox_lost_leads", "arbox_converted_leads", "arbox_trial_no_show",
    "arbox_trial_not_returned",
)


def _automation_category(automation):
    if automation["trigger_type"] != "scheduled":
        return "immediate"
    audience_source = automation["trigger_config"].get("audience_source")
    if audience_source in AUDIENCE_SPECS:
        return AUDIENCE_SPECS[audience_source]["category"]
    if audience_source in _REMINDER_AUDIENCE_SOURCES:
        return "reminders"
    if audience_source in _RETENTION_AUDIENCE_SOURCES:
        return "retention"
    if audience_source == "arbox_active_members":
        return "broadcast"
    return "manual"


# מקבצת אוטומציות לקטגוריות לפי _automation_category, בסדר הקבוע ב-_CATEGORY_LABELS -
# מחזירה רק קטגוריות שיש בהן בפועל אוטומציה אחת לפחות (לא מציגים קטגוריות ריקות)
def _group_by_category(automations):
    grouped = {key: [] for key in _CATEGORY_LABELS}
    for automation in automations:
        grouped[_automation_category(automation)].append(automation)
    return {
        key: {"automations": items, "count": len(items)}
        for key, items in grouped.items() if items
    }


# מחלצת את ימי השבוע הנבחרים הן מ-request.form (MultiDict, כמה ערכים תחת אותו שם שדה -
# "weekdays") והן מ-trigger_config שכבר נשמר ב-DB (dict רגיל, כבר שמור כרשימת int) - כדי
# שתיבות הסימון בטופס יוצגו נכון גם בשגיאת ולידציה (מ-request.form) וגם בעריכה (מה-DB)
def _extract_weekdays(form):
    if hasattr(form, "getlist"):
        return [int(value) for value in form.getlist("weekdays") if value.isdigit()]
    return form.get("weekdays") or []


# אותו אידיום בדיוק כמו _extract_weekdays - נחוצה כי request.form (MultiDict, מכמה checkbox-ים
# תחת אותו name) ו-trigger_config שכבר נשמר (dict רגיל, רשימה פשוטה) נקראים אחרת
def _extract_membership_types(form):
    if hasattr(form, "getlist"):
        return form.getlist("membership_types")
    return form.get("membership_types") or []


def _extract_locations(form):
    if hasattr(form, "getlist"):
        return form.getlist("locations")
    return form.get("locations") or []


def _extract_param_templates(form):
    if hasattr(form, "getlist"):
        return form.getlist("param_templates")
    return form.get("param_templates") or []


# בונה את action_config של שלב "שליחת הודעה" מהטופס - משותף ליצירה (new_automation) ועריכה
# (edit_step), כדי לא לשכפל את הלוגיקה. מחזירה (action_config, error). מצב "template" מדלג
# על ערכים ריקים ב-param_templates (לא כל תבנית משתמשת בכל 5 השדות הקבועים בטופס)
def _build_message_action_config(form):
    mode = form.get("mode", "text")
    if mode == "template":
        template_name = form.get("template_name", "").strip()
        if not template_name:
            return None, "יש לבחור תבנית מאושרת."
        template_language = form.get("template_language", "he").strip() or "he"
        param_templates = [value.strip() for value in _extract_param_templates(form) if value.strip()]
        return {
            "mode": "template", "template_name": template_name,
            "template_language": template_language, "param_templates": param_templates,
        }, None

    text_template = form.get("text_template", "").strip()
    if not text_template:
        return None, "לא ניתן לשמור הודעה ריקה."
    return {"mode": "text", "text_template": text_template}, None


# בונה trigger_config מתוך טופס לפי schedule_type שנבחר - בשימוש גם ביצירה וגם בעריכה.
# מחזירה (trigger_config, error) - error לא None אם משהו חסר/לא תקין. "הורדה" (stage) היא
# אופציונלית - שלב מוקדם שבו "נועלים" את רשימת הנמענים (אחרי סינון בלאקליסט), לפני שהשליחה
# בפועל קורית בזמן המאוחר יותר - ראו atlas/automations/engine.py §_compute_schedule_instants.
# כשלא מוגדרת, הורדה=שליחה (ברירת המחדל, שליחה מיידית בלי שלב ביניים)
def _parse_schedule_form(form):
    # הקהלים הנוספים: תזמון רגיל לבחירה + הפרמטרים של הקהל (ראו AUDIENCE_SPECS ב-extra_audiences.py)
    if form.get("audience_source") in AUDIENCE_SPECS:
        trigger_config, error = _parse_generic_schedule(form)
        if error:
            return None, error
        trigger_config["audience_source"] = form.get("audience_source")
        trigger_config.update(parse_audience_params(form.get("audience_source"), form))
        return trigger_config, None

    trigger_config, error = _parse_daily_source(form)
    if trigger_config is not None or error:
        return trigger_config, error
    return _parse_other_sources(form)


# קהלים "יומיים" ותיקים: שעה + פרמטרים. אם סומנו ימים בשבוע - נשלח רק בהם (למשל בלי שבת, כמו ב-Upgrade360)
def _parse_daily_source(form):
    trigger_config, error = _parse_daily_source_inner(form)
    if trigger_config is None or error:
        return trigger_config, error
    weekdays = sorted({int(value) for value in form.getlist("weekdays") if value.isdigit()}) if hasattr(form, "getlist") else []
    if weekdays and len(weekdays) < 7:
        trigger_config["schedule_type"] = "weekly"
        trigger_config["weekdays"] = weekdays
    return trigger_config, None


def _parse_daily_source_inner(form):
    # "יום הולדת (Arbox)" הוא תמיד תזמון יומי (בודקים כל יום מי חוגג/ת) - לא מציגים את
    # בורר schedule_type הרגיל בטופס, רק שעה + סינון קהל (פעילים/לא פעילים/הכל)
    if form.get("audience_source") == "arbox_birthday":
        time_of_day = form.get("time_of_day", "").strip() or "09:00"
        audience_status = form.get("audience_status", "all")
        if audience_status not in ("all", "active", "inactive"):
            audience_status = "all"
        try:
            days_before = min(max(int(form.get("days_before", "0")), 0), 60)
        except ValueError:
            days_before = 0
        return {
            "schedule_type": "daily", "time_of_day": time_of_day,
            "audience_source": "arbox_birthday", "audience_status": audience_status, "days_before": days_before,
        }, None

    # "סיום מנוי מתקרב (Arbox)" - גם היא תמיד תזמון יומי (בודקים כל יום מי המנוי שלה
    # מסתיים עוד X ימים), עם שעה + מספר ימים מראש במקום סינון קהל
    if form.get("audience_source") == "arbox_membership_expiring":
        time_of_day = form.get("time_of_day", "").strip() or "09:00"
        try:
            days_before = int(form.get("days_before", "5"))
        except ValueError:
            days_before = 5
        days_before = min(max(days_before, 0), 90)
        return {
            "schedule_type": "daily", "time_of_day": time_of_day,
            "audience_source": "arbox_membership_expiring", "days_before": days_before,
        }, None

    # "לקוחות שעזבו (Arbox)" - גם היא תמיד תזמון יומי (בודקים כל יום מי שהמנוי שלה פג בדיוק
    # לפני X ימים), עם שעה + מספר ימים מאז. כדי לשלוח כמה הודעות בטווחים שונים (14/35 יום
    # וכו', כמו ב-Upgrade360) - יוצרים כמה אוטומציות נפרדות עם days_since שונה
    if form.get("audience_source") == "arbox_churned":
        time_of_day = form.get("time_of_day", "").strip() or "09:00"
        try:
            days_since = int(form.get("days_since", "14"))
        except ValueError:
            days_since = 14
        days_since = min(max(days_since, 1), 365)
        return {
            "schedule_type": "daily", "time_of_day": time_of_day,
            "audience_source": "arbox_churned", "days_since": days_since,
        }, None

    # "מתעניינים אבודים (Arbox)" - גם היא תמיד תזמון יומי (בודקים כל יום מי שהליד שלה סומן
    # אבוד בדיוק לפני X ימים), עם שעה + מספר ימים מאז. כמה הודעות בטווחים שונים (7/14/21/28
    # יום כמו ב-Upgrade360) - כמה אוטומציות נפרדות, אותו דפוס כמו arbox_churned
    if form.get("audience_source") == "arbox_lost_leads":
        time_of_day = form.get("time_of_day", "").strip() or "09:00"
        try:
            days_since = int(form.get("days_since", "7"))
        except ValueError:
            days_since = 7
        days_since = min(max(days_since, 1), 365)
        return {
            "schedule_type": "daily", "time_of_day": time_of_day,
            "audience_source": "arbox_lost_leads", "days_since": days_since,
        }, None

    # "מתעניינים חדשים שהומרו (Arbox)" - גם היא תמיד תזמון יומי (בודקים כל יום מי שהליד שלה
    # הומר ללקוחה בדיוק לפני X ימים), עם שעה + מספר ימים מאז. כמה הודעות בטווחים שונים
    # (3/14 יום כמו ב-Upgrade360) - כמה אוטומציות נפרדות, אותו דפוס כמו arbox_churned
    if form.get("audience_source") == "arbox_converted_leads":
        time_of_day = form.get("time_of_day", "").strip() or "09:00"
        try:
            days_since = int(form.get("days_since", "3"))
        except ValueError:
            days_since = 3
        days_since = min(max(days_since, 1), 365)
        return {
            "schedule_type": "daily", "time_of_day": time_of_day,
            "audience_source": "arbox_converted_leads", "days_since": days_since,
        }, None

    # "נגמרת הכרטיסייה (Arbox)" - גם תמיד תזמון יומי (בודקים כל יום כמה ניקובים נותרו), עם
    # שעה + סף ניקובים + תקופת "שקט" (לא לשלוח שוב למי שכבר נשלח לה בטווח הזה - ראו
    # has_recent_execution/_resolve_expiring_sessions_recipients - sessions_left לא "מתקדם"
    # אוטומטית מיום ליום כמו תאריך, אז בלי ההגנה הזו היינו שולחים כל יום
    if form.get("audience_source") == "arbox_expiring_sessions":
        time_of_day = form.get("time_of_day", "").strip() or "09:00"
        try:
            sessions_left = int(form.get("sessions_left", "1"))
        except ValueError:
            sessions_left = 1
        sessions_left = min(max(sessions_left, 0), 20)
        try:
            resend_cooldown_days = int(form.get("resend_cooldown_days", "14"))
        except ValueError:
            resend_cooldown_days = 14
        resend_cooldown_days = min(max(resend_cooldown_days, 1), 90)
        return {
            "schedule_type": "daily", "time_of_day": time_of_day,
            "audience_source": "arbox_expiring_sessions",
            "sessions_left": sessions_left, "resend_cooldown_days": resend_cooldown_days,
        }, None

    # "תזכורת שיעור ניסיון (Arbox)" - גם תמיד תזמון יומי (בודקים כל יום את שיעורי הניסיון
    # שמתוזמנים מחר/היום). locations אופציונלי - ריק = כל הסניפים, אחרת סינון מדויק (אותו
    # LOCATIONS כמו ב-arbox_active_members, ראו _resolve_trial_reminder_recipients)
    if form.get("audience_source") == "arbox_trial_reminder":
        time_of_day = form.get("time_of_day", "").strip() or "09:00"
        reminder_timing = form.get("reminder_timing", "day_before")
        if reminder_timing not in ("day_before", "same_day"):
            reminder_timing = "day_before"
        time_filter = form.get("time_filter", "before")
        if time_filter not in ("before", "after"):
            time_filter = "before"
        try:
            before_hour = int(form.get("before_hour", "12"))
        except ValueError:
            before_hour = 12
        before_hour = min(max(before_hour, 0), 23)
        return {
            "schedule_type": "daily", "time_of_day": time_of_day,
            "audience_source": "arbox_trial_reminder", "reminder_timing": reminder_timing,
            "time_filter": time_filter, "before_hour": before_hour,
            "locations": form.getlist("locations"),
        }, None

    if form.get("audience_source") == "arbox_attendance_milestone":
        time_of_day = form.get("time_of_day", "").strip() or "09:00"
        try:
            milestone_interval = int(form.get("milestone_interval", "10"))
        except ValueError:
            milestone_interval = 10
        milestone_interval = min(max(milestone_interval, 1), 1000)
        return {
            "schedule_type": "daily", "time_of_day": time_of_day,
            "audience_source": "arbox_attendance_milestone", "milestone_interval": milestone_interval,
        }, None
    return None, None


def _parse_other_sources(form):
    # שני הקהלים של אימוני ניסיון (Arbox): "נרשמו ולא הגיעו" ו"הגיעו ולא המשיכו". תזמון רגיל לבחירה
    # (למשל שבועי, ראשון 9:00), וחלון רחב אחורה (window_days) - "לא הגיעה" הוא מצב שנשאר, לא יום מסוים.
    # min_days_ago: כמה ימים לפחות עברו מהניסיון (ב"הגיעו ולא המשיכו" - זמן להחליט לפני שפונים).
    # resend_cooldown_days: לא שולחים שוב לאותה מתעניינת (גם אם קיבלה את אותה תבנית מקמפיין אחר).
    # ראו _resolve_trial_no_show_recipients / _resolve_trial_not_returned_recipients ב-engine.py
    if form.get("audience_source") in ("arbox_trial_no_show", "arbox_trial_not_returned"):
        audience_source = form.get("audience_source")
        defaults = {"arbox_trial_no_show": (90, 1), "arbox_trial_not_returned": (30, 7)}[audience_source]
        trigger_config, error = _parse_generic_schedule(form)
        if error:
            return None, error

        def bounded(name, default, low, high):
            try:
                value = int(form.get(name, default))
            except (TypeError, ValueError):
                value = default
            return min(max(value, low), high)

        trigger_config.update({
            "audience_source": audience_source,
            "window_days": bounded("window_days", defaults[0], 1, 365),
            "min_days_ago": bounded("min_days_ago", defaults[1], 1, 90),
            "resend_cooldown_days": bounded("resend_cooldown_days", 90, 1, 365),
        })
        if trigger_config["min_days_ago"] >= trigger_config["window_days"]:
            return None, "מספר הימים המינימלי מאז הניסיון חייב להיות קטן מהחלון."
        return trigger_config, None

    trigger_config, error = _parse_generic_schedule(form)
    if error:
        return None, error

    # "לקוחות פעילים (Arbox)" - בניגוד לשלוש האוטומציות הדינמיות למעלה (שתמיד יומי), זו
    # משתמשת בתזמון הרגיל/גמיש (כבר נותח למעלה) - פשוט מוסיפים עליו audience_source וסינון
    # אופציונלי לפי סוג מנוי/סניף. ראו _resolve_active_members_recipients ב-engine.py
    if form.get("audience_source") == "arbox_active_members":
        trigger_config["audience_source"] = "arbox_active_members"
        trigger_config["membership_types"] = form.getlist("membership_types")
        trigger_config["locations"] = form.getlist("locations")

    return trigger_config, None


# תזמון "רגיל" (לא קהל דינמי שתמיד יומי) - משותף לרשימה ידנית ול"לקוחות פעילים (Arbox)"
# (ראו למעלה) - שתיהן נותנות למשתמש לבחור בעצמו חד-פעמי/יומי/שבועי/חודשי
def _parse_generic_schedule(form):
    schedule_type = form.get("schedule_type", "")
    if schedule_type not in SCHEDULE_TYPES:
        return None, "סוג תזמון לא תקין."

    if schedule_type == "once":
        run_at = form.get("run_at", "").strip()
        if not run_at:
            return None, "יש לבחור תאריך ושעה לשליחה."
        trigger_config = {"schedule_type": "once", "run_at": run_at}
        stage_at = form.get("stage_at", "").strip()
        if stage_at:
            if stage_at >= run_at:
                return None, "זמן ה'הורדה' (שלב הכנת הרשימה) חייב להיות לפני זמן השליחה."
            trigger_config["stage_at"] = stage_at
        return trigger_config, None

    time_of_day = form.get("time_of_day", "").strip() or "09:00"
    stage_time = form.get("stage_time", "").strip()
    if stage_time and stage_time >= time_of_day:
        return None, "זמן ה'הורדה' (שלב הכנת הרשימה) חייב להיות לפני זמן השליחה."

    if schedule_type == "daily":
        trigger_config = {"schedule_type": "daily", "time_of_day": time_of_day}

    elif schedule_type == "weekly":
        weekdays = [int(value) for value in form.getlist("weekdays") if value.isdigit()]
        if not weekdays:
            return None, "יש לבחור לפחות יום אחד בשבוע."
        trigger_config = {"schedule_type": "weekly", "time_of_day": time_of_day, "weekdays": weekdays}

    elif schedule_type == "monthly":
        try:
            day_of_month = int(form.get("day_of_month", "1"))
        except ValueError:
            day_of_month = 1
        day_of_month = min(max(day_of_month, 1), 31)
        trigger_config = {
            "schedule_type": "monthly", "time_of_day": time_of_day, "day_of_month": day_of_month,
        }
    else:
        return None, "סוג תזמון לא תקין."

    if stage_time:
        trigger_config["stage_time"] = stage_time
    return trigger_config, None


# עמוד יחיד מאוחד - כרטיס סיכום לכל אוטומציה. טפסי העריכה (הודעה/תזמון/נמענים/הרצות) לא נבנים
# כאן אלא נטענים ב-fetch רק כשפותחים כרטיס (card_body) - כך העמוד קל, ולא פונה למטא בשביל
# רשימת התבניות בכל טעינה
@bp.route("/")
@capability_required(CAP_MARKETING)
def list_automations():
    repos = get_repos()
    automations = repos.automations.get_all()
    for automation in automations:
        full = repos.automations.get_by_id(automation["id"])
        automation["trigger_config"] = full["trigger_config"]
        automation["last_run_at"] = full["last_run_at"]
    return render_template(
        "automations/list.html", grouped_automations=_group_by_category(automations),
        category_labels=_CATEGORY_LABELS, weekday_labels=_WEEKDAY_LABELS,
    )


# גוף כרטיס של אוטומציה אחת (כל טפסי העריכה) - נטען ב-fetch בפתיחת הכרטיס
@bp.route("/<int:automation_id>/body")
@capability_required(CAP_MARKETING)
def card_body(automation_id):
    repos = get_repos()
    automation = repos.automations.get_by_id(automation_id)
    if automation is None:
        abort(404)
    automation["steps"] = repos.automations.get_steps(automation_id)
    is_manual_audience = (
        automation["trigger_type"] == "scheduled"
        and automation["trigger_config"].get("audience_source") not in DYNAMIC_AUDIENCE_SOURCES
    )
    # הרשימה עצמה נטענת רק בפתיחת הלשונית (recipients_panel); כאן רק מסמנים שיש קהל ידני
    automation["recipients"] = [] if is_manual_audience else None
    automation["executions"] = repos.automations.get_recent_executions(automation_id, limit=30)
    automation["run_history"] = repos.automations.get_run_history(automation_id)
    automation["message_history"] = (
        repos.automations.get_step_history(automation["steps"][0]["id"]) if automation["steps"] else []
    )
    automation["when_text"], automation["who_text"] = presentation.describe(automation)
    automation["explanation"] = presentation.explain(automation)
    return render_template(
        "automations/_card_body.html", a=automation, weekday_labels=_WEEKDAY_LABELS,
        membership_types=repos.arbox_member_cache.get_distinct_membership_types(), locations=LOCATIONS,
        approved_templates=_get_approved_templates(), messages=_message_cards(automation),
        field_choices=presentation.field_choices(), sender_numbers=whatsapp_bot.CUSTOMER_BOT_NUMBER_LABELS,
        option_keys=_OPTION_KEYS,
    )


# ---- כרטיס פתוח בסגנון Upgrade360: מתגים, נוסחים (קבוע/רנדומלי), הגדרות, שכפול ושליחת בדיקה ----

# הגדרות שנשמרות בתוך trigger_config ונשמרות גם כששומרים תזמון חדש
_OPTION_KEYS = ("one_time", "recent_chat_skip_days", "notify_on_success", "notify_on_failure")


def _meta_templates(fresh=False):
    if not whatsapp_bot.load_waba_id(whatsapp_bot.CUSTOMER_BOT):
        return {}
    try:
        lister = whatsapp_bot.list_message_templates if fresh else whatsapp_bot.list_message_templates_cached
        return {t.get("name"): t for t in lister(whatsapp_bot.CUSTOMER_BOT)}
    except Exception:
        return {}


def _template_body(template):
    return next((c.get("text", "") for c in (template or {}).get("components", []) if c.get("type") == "BODY"), "")


# הנוסחים של האוטומציה: הראשי (מסר 1) ואחריו הנוספים (variants). לכל אחד: טקסט עם שמות שדות בעברית,
# טקסט עם ערכי דוגמה (תצוגה בטלפון) וסטטוס התבנית במטא
def _message_cards(automation):
    steps = automation.get("steps") or []
    if not steps or steps[0]["action_type"] != "send_whatsapp_message":
        return []
    config = steps[0]["action_config"]
    templates = _meta_templates()
    cards = []
    for index, item in enumerate([config] + list(config.get("variants") or [])):
        item = {**config, **item} if index else item
        status, body = "", None
        if item.get("mode") == "template":
            template = templates.get(item.get("template_name"))
            status = (template or {}).get("status") or ("MISSING" if templates else "")
            body = _template_body(template) if template else None
        shown, filled = presentation.message_preview(item, body)
        cards.append({
            "index": index, "mode": item.get("mode") or "text", "template_name": item.get("template_name"),
            "shown": shown, "filled": filled, "status": status, "editable": item.get("mode") != "template" or body is not None or not templates,
        })
    return cards


def _meta_error(exc):
    response = getattr(exc, "response", None)
    if response is not None:
        try:
            error = response.json().get("error", {})
            return error.get("error_user_msg") or error.get("message") or str(exc)
        except ValueError:
            pass
    return str(exc)


def _first_message_step(repos, automation_id):
    steps = repos.automations.get_steps(automation_id)
    if not steps or steps[0]["action_type"] != "send_whatsapp_message":
        abort(404)
    return steps[0]


@bp.route("/<int:automation_id>/switch", methods=["POST"])
@capability_required(CAP_MARKETING)
def set_switch(automation_id):
    which = request.form.get("which")
    value = request.form.get("value") == "1"
    if which not in ("fetch", "send"):
        abort(400)
    state = get_repos().automations.set_switches(
        automation_id, fetch=value if which == "fetch" else None, send=value if which == "send" else None,
    )
    if state is None:
        abort(404)
    return jsonify(ok=True, **state)


@bp.route("/<int:automation_id>/duplicate", methods=["POST"])
@capability_required(CAP_MARKETING)
def duplicate_automation(automation_id):
    new_id = get_repos().automations.duplicate_automation(automation_id)
    if new_id is None:
        abort(404)
    flash("נוצר עותק כבוי של האוטומציה - אפשר לערוך אותו ולהפעיל.", "success")
    return _back_to_list(new_id)


# שליחת בדיקה של נוסח אחד למספר של הסטודיו, עם ערכי דוגמה (לא נרשמת ביומן ההרצות)
@bp.route("/<int:automation_id>/send-test/<int:index>", methods=["POST"])
@capability_required(CAP_MARKETING)
def send_test(automation_id, index):
    from atlas.integrations.whatsapp.customer_assistant import OWNER_WHATSAPP_NUMBER

    config = _first_message_step(get_repos(), automation_id)["action_config"]
    variants = config.get("variants") or []
    if index > len(variants):
        abort(404)
    from atlas.automations.engine import merge_message_variant

    item = merge_message_variant(config, variants[index - 1]) if index else config
    try:
        if item.get("mode") == "template":
            header = None
            if item.get("header_media_type") and item.get("header_media_id"):
                header = {"type": item["header_media_type"], "id": item["header_media_id"]}
            whatsapp_bot.send_template_message(
                whatsapp_bot.CUSTOMER_BOT, OWNER_WHATSAPP_NUMBER, item.get("template_name"),
                item.get("template_language") or "he", body_params=presentation.example_params(item),
                header_media=header, phone_number_id=item.get("phone_number_id"),
            )
        else:
            whatsapp_bot.send_text_message(
                whatsapp_bot.CUSTOMER_BOT, OWNER_WHATSAPP_NUMBER, presentation.fill_example(item.get("text_template") or ""),
                phone_number_id=item.get("phone_number_id"),
            )
    except Exception as exc:
        return jsonify(ok=False, error=f"השליחה נכשלה: {_meta_error(exc)}"), 502
    return jsonify(ok=True)


# שמירת נוסח מהעורך (העיפרון). index 0 = הנוסח הראשי, 1.. = נוסחים נוספים, index חדש = הוספת נוסח.
# בתבנית מטא: התבנית הקיימת נערכת (וחוזרת לאישור), ונוסח חדש נוצר כתבנית חדשה שממתינה לאישור
@bp.route("/<int:automation_id>/message/<int:index>", methods=["POST"])
@capability_required(CAP_MARKETING)
def save_message(automation_id, index):
    repos = get_repos()
    step = _first_message_step(repos, automation_id)
    config = dict(step["action_config"])
    variants = [dict(v) for v in config.get("variants") or []]
    if index > len(variants) + 1:
        abort(404)
    is_new = index == len(variants) + 1
    target = config if index == 0 else ({} if is_new else variants[index - 1])
    mode = target.get("mode") or config.get("mode") or "text"
    text = request.form.get("text", "")
    notice = ""

    if mode != "template":
        new_text, error = presentation.text_from_editor(text, target.get("text_template") or "")
        if error:
            return jsonify(ok=False, error=error), 400
        if index == 0:
            repos.automations.update_step(step["id"], new_text, step["delay_minutes"])
            return jsonify(ok=True)
        target.update(mode="text", text_template=new_text)
    else:
        body, params, examples, error = presentation.template_from_editor(text, target.get("param_templates") or [])
        if error:
            return jsonify(ok=False, error=error), 400
        templates = _meta_templates(fresh=True)
        name = target.get("template_name")
        try:
            if name and name in templates:
                whatsapp_bot.edit_message_template(whatsapp_bot.CUSTOMER_BOT, templates[name]["id"], body, examples)
                notice = "הנוסח נשלח למטא לאישור מחדש - עד האישור ההודעה עלולה לא לצאת."
            else:
                base = config.get("template_name") or f"automation_{automation_id}"
                if not name:
                    n = 2
                    while f"{base}_v{n}" in templates or any(v.get("template_name") == f"{base}_v{n}" for v in variants):
                        n += 1
                    name = f"{base}_v{n}"
                category = (templates.get(config.get("template_name")) or {}).get("category") or "MARKETING"
                whatsapp_bot.create_message_template(
                    whatsapp_bot.CUSTOMER_BOT, name, category, target.get("template_language") or "he", body, examples,
                )
                notice = "התבנית נשלחה לאישור מטא - היא תישלח רק אחרי שתאושר."
        except Exception as exc:
            return jsonify(ok=False, error=f"מטא דחתה את השינוי: {_meta_error(exc)}"), 400
        target.update(mode="template", template_name=name, template_language=target.get("template_language") or "he",
                      param_templates=params)

    if index == 0:
        config = target
    elif is_new:
        variants.append(target)
    else:
        variants[index - 1] = target
    if index != 0 or variants:
        config["variants"] = variants
    repos.automations.set_step_action_config(step["id"], config)
    return jsonify(ok=True, notice=notice)


@bp.route("/<int:automation_id>/message/<int:index>/delete", methods=["POST"])
@capability_required(CAP_MARKETING)
def delete_message(automation_id, index):
    repos = get_repos()
    step = _first_message_step(repos, automation_id)
    config = dict(step["action_config"])
    variants = list(config.get("variants") or [])
    if index < 1 or index > len(variants):
        return jsonify(ok=False, error="אי אפשר למחוק את הנוסח הראשי - אפשר למחוק את כל האוטומציה."), 400
    variants.pop(index - 1)
    config["variants"] = variants
    repos.automations.set_step_action_config(step["id"], config)
    return jsonify(ok=True)


# חלון "עריכה": הודעה קבועה/רנדומלית + המספר שממנו נשלח
@bp.route("/<int:automation_id>/messages-settings", methods=["POST"])
@capability_required(CAP_MARKETING)
def save_messages_settings(automation_id):
    repos = get_repos()
    step = _first_message_step(repos, automation_id)
    config = dict(step["action_config"])
    config["random"] = request.form.get("random") == "1"
    phone_number_id = request.form.get("phone_number_id", "")
    if phone_number_id and phone_number_id in whatsapp_bot.CUSTOMER_BOT_NUMBER_LABELS:
        config["phone_number_id"] = phone_number_id
    else:
        config.pop("phone_number_id", None)
    repos.automations.set_step_action_config(step["id"], config)
    flash("ההגדרות נשמרו.", "success")
    return _back_to_list(automation_id)


# חלון "הגדרות": שם, קהל ותזמון (לאוטומציה מתוזמנת), ומתגי חד-פעמית / בלאקליסט זמני / עדכונים
@bp.route("/<int:automation_id>/settings", methods=["POST"])
@capability_required(CAP_MARKETING)
def save_settings(automation_id):
    repos = get_repos()
    automation = repos.automations.get_by_id(automation_id)
    if automation is None:
        abort(404)
    name = request.form.get("name", "").strip()
    if not name:
        flash("יש למלא שם.", "error")
        return _back_to_list(automation_id)
    trigger_config = dict(automation["trigger_config"] or {})
    if automation["trigger_type"] == "scheduled" and "audience_source" in request.form:
        parsed, error = _parse_schedule_form(request.form)
        if error:
            flash(error, "error")
            return _back_to_list(automation_id)
        trigger_config = parsed
    for key in _OPTION_KEYS:
        trigger_config.pop(key, None)
    if request.form.get("one_time"):
        trigger_config["one_time"] = True
    if request.form.get("recent_chat_skip"):
        try:
            days = int(request.form.get("recent_chat_skip_days") or 3)
        except ValueError:
            days = 3
        trigger_config["recent_chat_skip_days"] = min(max(days, 1), 90)
    if request.form.get("notify_on_success"):
        trigger_config["notify_on_success"] = True
    if request.form.get("notify_on_failure"):
        trigger_config["notify_on_failure"] = True
    if name != automation["name"]:
        repos.automations.rename(automation_id, name)
    repos.automations.set_trigger_config(automation_id, trigger_config)
    flash("ההגדרות נשמרו.", "success")
    return _back_to_list(automation_id)


# תוכן לשונית "נמענים" של אוטומציה אחת - נטען ב-fetch רק כשפותחים את הלשונית, ולא בכל טעינת עמוד
@bp.route("/<int:automation_id>/recipients-panel")
@capability_required(CAP_MARKETING)
def recipients_panel(automation_id):
    repos = get_repos()
    automation = repos.automations.get_by_id(automation_id)
    if automation is None:
        abort(404)
    automation["recipients"] = repos.automations.get_recipients(automation_id)
    return render_template("automations/_recipients_table.html", a=automation)


@bp.route("/new", methods=["GET", "POST"])
@capability_required(CAP_MARKETING)
def new_automation():
    repos = get_repos()
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        trigger_config, error = _parse_schedule_form(request.form)
        action_config, msg_error = _build_message_action_config(request.form)

        if not name:
            error = error or "יש למלא שם."
        error = error or msg_error
        if error:
            flash(error, "error")
            return render_template(
                "automations/new.html", weekday_labels=_WEEKDAY_LABELS, form=request.form,
                selected_weekdays=_extract_weekdays(request.form),
                selected_membership_types=_extract_membership_types(request.form),
                selected_locations=_extract_locations(request.form),
                param_templates_list=_extract_param_templates(request.form),
                membership_types=repos.arbox_member_cache.get_distinct_membership_types(), locations=LOCATIONS,
                approved_templates=_get_approved_templates(),
            )

        automation_id = repos.automations.create_automation(name, "scheduled", trigger_config)
        repos.automations.add_step(
            automation_id, step_order=1, delay_minutes=0, action_type="send_whatsapp_message",
            action_config=action_config,
        )
        flash(f"האוטומציה '{name}' נוצרה בהצלחה. עכשיו אפשר להוסיף נמענים.", "success")
        return redirect(url_for("automations.list_automations", _anchor=f"automation-{automation_id}"))

    return render_template(
        "automations/new.html", weekday_labels=_WEEKDAY_LABELS, form={}, selected_weekdays=[],
        selected_membership_types=[], selected_locations=[], param_templates_list=[],
        membership_types=repos.arbox_member_cache.get_distinct_membership_types(), locations=LOCATIONS,
        approved_templates=_get_approved_templates(),
    )


def _back_to_list(automation_id):
    return redirect(url_for("automations.list_automations", _anchor=f"automation-{automation_id}"))


@bp.route("/<int:automation_id>/schedule/edit", methods=["POST"])
@capability_required(CAP_MARKETING)
def edit_schedule(automation_id):
    repos = get_repos()
    automation = repos.automations.get_by_id(automation_id)
    if automation is None or automation["trigger_type"] != "scheduled":
        abort(404)

    trigger_config, error = _parse_schedule_form(request.form)
    if error:
        flash(error, "error")
        return _back_to_list(automation_id)
    for key in _OPTION_KEYS:
        if key in automation["trigger_config"]:
            trigger_config[key] = automation["trigger_config"][key]
    repos.automations.update_schedule(automation_id, trigger_config)
    flash("התזמון עודכן בהצלחה.", "success")
    return _back_to_list(automation_id)


# הפעלה/כיבוי מהירים של יום בודד ישירות מתצוגת-הסיכום בכרטיס (עיגולי הימים, ראו .auto-days
# ב-list.html - שם היא תצוגה בלבד, role="img") - בלי לפתוח את כרטיס העריכה המלא ולשלוח טופס
# שלם. קוראת fetch, מחזירה JSON. שומרת על שאר trigger_config (time_of_day וכו') כמו שהוא -
# משנה רק את weekdays/schedule_type. "daily" מטופל כ"כל 7 הימים דלוקים" (תואם את ההצגה
# ב-list.html) - הסרת יום הופכת את זה ל-weekly עם שאר הימים. לא מאפשרת להשאיר רשימה ריקה
# (אין טעם באוטומציה שלא שולחת באף יום) - הקליק האחרון שהיה מכבה את כל הימים נדחה
@bp.route("/<int:automation_id>/toggle-weekday/<int:day>", methods=["POST"])
@capability_required(CAP_MARKETING)
def toggle_weekday(automation_id, day):
    repos = get_repos()
    automation = repos.automations.get_by_id(automation_id)
    if automation is None or automation["trigger_type"] != "scheduled" or day not in range(7):
        abort(404)

    trigger_config = dict(automation["trigger_config"])
    schedule_type = trigger_config.get("schedule_type")
    if schedule_type not in ("weekly", "daily"):
        abort(404)

    if schedule_type == "daily":
        current_days = list(range(7))
    else:
        current_days = trigger_config.get("weekdays") or [trigger_config.get("weekday", 0)]
    current_days = set(current_days)

    if day in current_days:
        if len(current_days) == 1:
            return jsonify(ok=False, error="לא ניתן לכבות את היום האחרון שנשאר פעיל."), 400
        current_days.discard(day)
    else:
        current_days.add(day)

    trigger_config["schedule_type"] = "weekly"
    trigger_config["weekdays"] = sorted(current_days)
    trigger_config.pop("weekday", None)
    repos.automations.update_schedule(automation_id, trigger_config)
    return jsonify(ok=True, weekdays=sorted(current_days))


# עדכון מהיר של שעת השליחה ישירות מתיבת "שליחה HH:MM" בתצוגת-הסיכום בכרטיס - בלי לפתוח את
# כרטיס העריכה המלא. אותו עקרון כמו toggle_weekday: שומרת על שאר trigger_config כמו שהוא,
# משנה רק time_of_day. בודקת עקביות מול stage_time קיים (אם יש) - אותו כלל כמו בטופס המלא
# (_parse_schedule_form): זמן ה"הורדה" חייב להיות לפני זמן השליחה
@bp.route("/<int:automation_id>/set-time", methods=["POST"])
@capability_required(CAP_MARKETING)
def set_time(automation_id):
    repos = get_repos()
    automation = repos.automations.get_by_id(automation_id)
    if automation is None or automation["trigger_type"] != "scheduled":
        abort(404)

    trigger_config = dict(automation["trigger_config"])
    if trigger_config.get("schedule_type") not in ("weekly", "daily", "monthly"):
        abort(404)

    time_of_day = request.form.get("time_of_day", "").strip()
    if not re.fullmatch(r"\d{2}:\d{2}", time_of_day or ""):
        return jsonify(ok=False, error="פורמט שעה לא תקין."), 400

    stage_time = trigger_config.get("stage_time")
    if stage_time and stage_time >= time_of_day:
        return jsonify(ok=False, error="זמן ה'הורדה' הקיים מאוחר/שווה לשעת השליחה החדשה - יש לעדכן דרך עריכת התזמון המלאה."), 400

    trigger_config["time_of_day"] = time_of_day
    repos.automations.update_schedule(automation_id, trigger_config)
    return jsonify(ok=True, time_of_day=time_of_day)


@bp.route("/<int:automation_id>/recipients/add", methods=["POST"])
@capability_required(CAP_MARKETING)
def add_recipient(automation_id):
    repos = get_repos()
    automation = repos.automations.get_by_id(automation_id)
    if automation is None or automation["trigger_type"] != "scheduled":
        abort(404)

    phone = request.form.get("phone", "").strip()
    full_name = request.form.get("full_name", "").strip()
    if not phone:
        flash("יש להזין מספר טלפון.", "error")
        return _back_to_list(automation_id)

    repos.automations.add_recipient(automation_id, phone, full_name)
    flash("הנמען נוסף בהצלחה.", "success")
    return _back_to_list(automation_id)


# ייבוא נמענים בכמות מקובץ CSV/Excel (עמודות "שם מלא"/"טלפון", או full_name/phone) - אותו
# דפוס בדיוק כמו ייבוא לידים (leads.py), ראו atlas/services/automation_recipient_bulk_import.py
@bp.route("/<int:automation_id>/recipients/import", methods=["POST"])
@capability_required(CAP_MARKETING)
def import_recipients(automation_id):
    repos = get_repos()
    automation = repos.automations.get_by_id(automation_id)
    if automation is None or automation["trigger_type"] != "scheduled":
        abort(404)

    uploaded_file = request.files.get("file")
    if not uploaded_file or not uploaded_file.filename:
        flash("יש לבחור קובץ.", "error")
        return _back_to_list(automation_id)

    if not uploaded_file.filename.lower().endswith((".csv", ".xlsx", ".xls")):
        flash("סוג קובץ לא נתמך. יש להעלות CSV או Excel (.xlsx).", "error")
        return _back_to_list(automation_id)

    try:
        result = import_recipients_from_file(uploaded_file, repos, automation_id)
    except Exception as exc:
        flash(f"שגיאה בקריאת הקובץ: {exc}", "error")
        return _back_to_list(automation_id)

    if "error" in result:
        flash(result["error"], "error")
        return _back_to_list(automation_id)

    flash(f"יובאו {result['created']} נמענים מתוך {result['total_rows']} שורות בקובץ.", "success")
    for message in result["skipped"][:10]:
        flash(message, "error")

    return _back_to_list(automation_id)


@bp.route("/<int:automation_id>/recipients/<int:recipient_id>/delete", methods=["POST"])
@capability_required(CAP_MARKETING)
def remove_recipient(automation_id, recipient_id):
    repos = get_repos()
    automation = repos.automations.get_by_id(automation_id)
    if automation is None or automation["trigger_type"] != "scheduled":
        abort(404)
    repos.automations.remove_recipient(recipient_id)
    flash("הנמען הוסר.", "success")
    return _back_to_list(automation_id)


# בלאקליסט גלובלי - עמוד נפרד (לא פר-אוטומציה), ראו atlas/data/automation_db.py
@bp.route("/blacklist")
@capability_required(CAP_MARKETING)
def blacklist():
    entries = get_repos().automations.get_global_blacklist()
    return render_template("automations/blacklist.html", entries=entries)


@bp.route("/blacklist/add", methods=["POST"])
@capability_required(CAP_MARKETING)
def add_to_blacklist():
    phone = request.form.get("phone", "").strip()
    full_name = request.form.get("full_name", "").strip()
    if not phone:
        flash("יש להזין מספר טלפון.", "error")
        return redirect(url_for("automations.blacklist"))
    get_repos().automations.add_to_global_blacklist(phone, full_name)
    flash("המספר נוסף לבלאקליסט.", "success")
    return redirect(url_for("automations.blacklist"))


@bp.route("/blacklist/<int:blacklist_id>/delete", methods=["POST"])
@capability_required(CAP_MARKETING)
def remove_from_blacklist(blacklist_id):
    get_repos().automations.remove_from_global_blacklist(blacklist_id)
    flash("המספר הוסר מהבלאקליסט.", "success")
    return redirect(url_for("automations.blacklist"))


@bp.route("/<int:automation_id>/steps/<int:step_id>/edit", methods=["POST"])
@capability_required(CAP_MARKETING)
def edit_step(automation_id, step_id):
    repos = get_repos()
    automation = repos.automations.get_by_id(automation_id)
    if automation is None:
        abort(404)
    step = repos.automations.get_step(step_id)
    if step is None or step["automation_id"] != automation_id:
        abort(404)

    try:
        delay_minutes = int(request.form.get("delay_minutes", "0"))
    except ValueError:
        delay_minutes = 0
    delay_minutes = max(0, delay_minutes)

    action_config, error = _build_message_action_config(request.form)
    if error:
        flash(error, "error")
        return _back_to_list(automation_id)

    if action_config["mode"] == "template":
        repos.automations.update_step_template(
            step_id, action_config["template_name"], action_config["template_language"],
            action_config["param_templates"], delay_minutes,
        )
        flash("השלב עודכן בהצלחה (תבנית מאושרת).", "success")
    else:
        repos.automations.update_step(step_id, action_config["text_template"], delay_minutes)
        flash("השלב עודכן בהצלחה.", "success")
    return _back_to_list(automation_id)


@bp.route("/<int:automation_id>/delete", methods=["POST"])
@capability_required(CAP_MARKETING)
def delete_automation(automation_id):
    repos = get_repos()
    automation = repos.automations.get_by_id(automation_id)
    if automation is None:
        abort(404)
    cancelled = repos.automations.delete_automation(automation_id)
    message = f"האוטומציה '{automation['name']}' נמחקה."
    if cancelled:
        message += f" בוטלו {cancelled} הודעות שחיכו לשליחה."
    flash(message, "success")
    return redirect(url_for("automations.list_automations"))


@bp.route("/<int:automation_id>/toggle", methods=["POST"])
@capability_required(CAP_MARKETING)
def toggle_automation(automation_id):
    repos = get_repos()
    automation = repos.automations.get_by_id(automation_id)
    if automation is None:
        abort(404)
    repos.automations.toggle_enabled(automation_id)
    new_state = "כבויה" if automation["enabled"] else "פעילה"
    flash(f"האוטומציה '{automation['name']}' עכשיו {new_state}.", "success")
    return _back_to_list(automation_id)

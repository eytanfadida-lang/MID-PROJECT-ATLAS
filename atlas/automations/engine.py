import datetime
import random

from atlas.automations import extra_audiences
from atlas.integrations.arbox import client as arbox_client
from atlas.integrations.whatsapp import bot as whatsapp_bot
from atlas.integrations.whatsapp import customer_assistant
from atlas.services import time_utils
from atlas.services.phone_utils import normalize_phone, to_whatsapp_format

CHANNEL_WHATSAPP_CLOUD_API = "whatsapp_cloud_api"

# "חלון 24 השעות" של וואטסאפ: הודעת טקסט חופשית (לא תבנית מאושרת מראש) מגיעה בפועל רק אם
# הלקוחה כתבה לבוט בטווח הזה לפני כן - אחרת ה-API עדיין מחזיר 200+wamid (כאילו הצליח) אבל
# ההודעה נופלת בשקט ולא מגיעה לטלפון בפועל. מאומת בפועל: שידור אמיתי ל-62 לקוחות (כולן מחוץ
# לחלון) קיבל 200 מ-Meta לכולן, ואף אחת לא קיבלה בפועל/הגיבה. ראו _is_within_whatsapp_window
WHATSAPP_FREE_FORM_WINDOW_HOURS = 24


# נקראת מנקודת חיבור אחת (למשל book_trial_class) ברגע שאירוע עסקי קרה בפועל - אין Event
# Bus במערכת (ראו תוכנית), אז זו קריאה מפורשת, לא מנוי/פרסום. phone תמיד בפורמט מקומי
# (0501234567, כמו בכל שאר המערכת - ראו normalize_phone), לא בפורמט וואטסאפ הבינלאומי
def fire_trigger(repos, trigger_type, context, phone, lead_id=None, tenant_id=1):
    automations = repos.automations.get_enabled_by_trigger(trigger_type, tenant_id=tenant_id)
    for automation in automations:
        options = automation["trigger_config"]
        if _recently_chatted(repos, phone, options):
            _log_skip_recent_chat(repos, automation["id"], phone, options)
            continue
        if not automation.get("send_enabled", True):
            _log_preview(repos, automation["id"], phone)
            continue
        _fire_automation_steps(repos, automation["id"], context, phone, lead_id, tenant_id)
        if options.get("one_time"):
            repos.automations.disable(automation["id"])


# מתג "הורדה" דלוק ו"שליחה" כבוי (כמו ב-Upgrade360): רושמים ביומן מי הייתה מקבלת, בלי לשלוח
PREVIEW_DETAIL = "הורדה בלבד (השליחה כבויה) - ההודעה לא נשלחה"


def _log_preview(repos, automation_id, phone):
    repos.automations.log_execution(automation_id, phone, "preview", CHANNEL_WHATSAPP_CLOUD_API, PREVIEW_DETAIL)


# "בלאקליסט זמני" בהגדרות האוטומציה: לא שולחים ללקוחה שכתבה לנו בוואטסאפ ב-X הימים האחרונים
def _recently_chatted(repos, phone, options):
    days = int(options.get("recent_chat_skip_days") or 0)
    if days <= 0:
        return False
    last_incoming = repos.customer_bot_messages.get_last_incoming_at(phone)
    if not last_incoming:
        return False
    try:
        last_at = datetime.datetime.fromisoformat(last_incoming)
    except ValueError:
        return False
    return datetime.datetime.now() - last_at <= datetime.timedelta(days=days)


def _log_skip_recent_chat(repos, automation_id, phone, options):
    repos.automations.log_execution(
        automation_id, phone, "skipped", CHANNEL_WHATSAPP_CLOUD_API,
        f"בלאקליסט זמני: הלקוחה כתבה לנו ב-{options.get('recent_chat_skip_days')} הימים האחרונים",
    )


# "הודעה רנדומלית": כמה נוסחים לאותה אוטומציה, כל נמענת מקבלת אחד באקראי. נוסח בתבנית שעוד לא אושרה
# במטא לא נבחר (אחרת השליחה תיכשל); אם אי אפשר לבדוק - נשלח הנוסח הראשי
def _pick_message_variant(action_config):
    variants = action_config.get("variants") or []
    if not action_config.get("random") or not variants:
        return action_config
    base = {key: value for key, value in action_config.items() if key not in ("variants", "random")}
    options = [base]
    approved = None
    for variant in variants:
        if variant.get("mode") == "template":
            if approved is None:
                try:
                    approved = {
                        t.get("name") for t in whatsapp_bot.list_message_templates_cached(whatsapp_bot.CUSTOMER_BOT)
                        if t.get("status") == "APPROVED"
                    }
                except Exception:
                    approved = set()
            if variant.get("template_name") not in approved:
                continue
        options.append(merge_message_variant(base, variant))
    return random.choice(options)


# נוסח נוסף יורש מהראשי רק הגדרות כלליות (מספר שולח וכו') - לא מדיה בכותרת של תבנית אחרת
def merge_message_variant(base, variant):
    merged = {**base, **variant}
    if variant.get("template_name") != base.get("template_name"):
        merged.pop("header_media_type", None)
        merged.pop("header_media_id", None)
    return merged


# משותפת לשני המקורות האפשריים ליצירת due_actions: אירוע חד-פעמי (fire_trigger, נמען יחיד
# מנקודת חיבור כמו book_trial_class) ואוטומציה מתוזמנת (process_scheduled_automations, כמה
# נמענים מרשימה ידנית) - שתיהן בסופו של דבר "לכל step של האוטומציה הזו, ליצור due_action אחד".
# run_after אופציונלי: דריסה למועד שליחה מדויק (למשל שלב "הורדה" מוקדם מה"שליחה" בפועל
# באוטומציה מתוזמנת - ראו process_scheduled_automations) - כשלא מסופק, מחושב מ-delay_minutes
# של ה-step כרגיל (ברירת המחדל, בשימוש ע"י fire_trigger)
def _fire_automation_steps(repos, automation_id, context, phone, lead_id=None, tenant_id=1,
                            run_after=None, process_now=True):
    created = []
    for step in repos.automations.get_steps(automation_id):
        step_run_after = run_after or (
            datetime.datetime.now() + datetime.timedelta(minutes=step["delay_minutes"])
        ).isoformat(timespec="seconds")
        due_action = repos.automations.insert_due_action(
            tenant_id=tenant_id,
            automation_id=automation_id,
            step_id=step["id"],
            target_phone=phone,
            context=context,
            run_after=step_run_after,
            target_lead_id=lead_id,
        )
        created.append(due_action)
        if not process_now:
            continue
        # אם הגיע הזמן כבר עכשיו (המקרה הרגיל: run_after=now+0) - מבוצע מייד, סינכרונית, באותה
        # בקשה, בלי לחכות ל-poller. אם run_after בעתיד (השהייה, או שלב "שליחה" מאוחר יותר
        # מ"הורדה") - נשאר 'pending' בטבלה ל-/tasks/automations-run (process_due_actions)
        if datetime.datetime.fromisoformat(due_action["run_after"]) <= datetime.datetime.now():
            process_due_action(repos, due_action)
    return created


# בודקת אם הלקוחה בחלון 24 השעות (כתבה לבוט לאחרונה מספיק) - ראו WHATSAPP_FREE_FORM_WINDOW_HOURS.
# שני הצדדים (now וגם מה שנשמר ב-created_at) הם naive UTC עקביים (ראו atlas/services/
# time_utils.py) - אין צורך בהמרת אזור זמן כאן, רק הפרש זמן נקי
def _is_within_whatsapp_window(repos, phone, now):
    last_incoming = repos.customer_bot_messages.get_last_incoming_at(phone)
    if not last_incoming:
        return False
    try:
        last_incoming_at = datetime.datetime.fromisoformat(last_incoming)
    except ValueError:
        return False
    return (now - last_incoming_at) <= datetime.timedelta(hours=WHATSAPP_FREE_FORM_WINDOW_HOURS)


# מבצעת פעולה אחת בפועל (כרגע רק send_whatsapp_message נתמך) ומתעדת תוצאה - גם בטבלת
# automation_executions (יומן ביקורת ייעודי) וגם, בהצלחה, ב-customer_bot_messages כדי
# שההודעה תופיע בעמוד שיחות בוט הלקוחות הקיים לצד שאר ההתכתבות עם אותה לקוחה. חתימה בכוונה
# לוקחת רק (repos, due_action) - זו אותה פונקציה שגם poller עתידי יקרא לה, לא רק fire_trigger
def process_due_action(repos, due_action):
    if due_action["status"] != "pending":
        return  # כבר טופל (או נתפס ע"י הרצה אחרת) - לא לבצע פעמיים

    # claim_due_action הוא UPDATE מותנה - אם הרצה חופפת כבר תפסה את הפעולה, לא שולחים שוב
    if not repos.automations.claim_due_action(due_action["id"]):
        return

    step = repos.automations.get_step(due_action["step_id"])
    action_type = step["action_type"] if step else None
    action_config = step["action_config"] if step else {}

    if action_type == "add_to_whatsapp_group":
        _add_to_group_action(repos, due_action, action_config)
        return

    if action_type != "send_whatsapp_message":
        repos.automations.mark_failed(due_action["id"])
        repos.automations.log_execution(
            due_action["automation_id"], due_action["target_phone"], "failed",
            CHANNEL_WHATSAPP_CLOUD_API, f"סוג פעולה לא נתמך: {action_type}",
            due_action_id=due_action["id"],
        )
        return

    action_config = _pick_message_variant(action_config)
    if action_config.get("mode") == "template":
        _send_template_action(repos, due_action, action_config)
    else:
        _send_text_action(repos, due_action, action_config)


# הוספה לקבוצת הוואטסאפ של הסניף (דרך החשבון המקושר - ה-API הרשמי לא יכול להוסיף לקבוצה שנפתחה
# באפליקציה). הקבוצה לכל סניף נבחרת בעמוד האינטגרציות (linked_whatsapp_branch_groups); הסניף מגיע
# מה-webhook של Arbox (context["location"]). רכישת מוצר (membership_type_type="item") מדולגת - רק
# מנויים/כרטיסיות. הביצוע עצמו בתהליך gateway/ - התוצאה האמיתית נרשמת ביומן כשהוא מדווח
GROUP_CHANNEL = "whatsapp_linked_group"
DEFAULT_SKIP_MEMBERSHIP_TYPE_TYPES = ("item",)
DEFAULT_GROUP_INVITE_TEXT = "היי {first_name} 💖 רצינו לצרף אותך לקבוצת הוואטסאפ של הסטודיו ב{location}. להצטרפות:"


def _branch_group_for(branch_groups, location):
    location = (location or "").strip()
    if location in branch_groups:
        return branch_groups[location]
    # "טירת כרמל" / "טירת הכרמל" / "קריית מוצקין" - מתאימים לפי המילה האחרונה בשם הסניף
    for key, group in branch_groups.items():
        last_word = key.split()[-1] if key.split() else key
        if last_word.startswith("ה") and len(last_word) > 2:
            last_word = last_word[1:]  # "הכרמל" -> "כרמל"
        if last_word and last_word in location:
            return group
    return None


def _add_to_group_action(repos, due_action, action_config):
    context = due_action["context"] or {}
    phone = due_action["target_phone"]

    skip_types = action_config.get("skip_membership_type_types") or DEFAULT_SKIP_MEMBERSHIP_TYPE_TYPES
    if context.get("membership_type_type") in skip_types:
        repos.automations.mark_sent(due_action["id"])
        repos.automations.log_execution(
            due_action["automation_id"], phone, "skipped", GROUP_CHANNEL,
            f"דילוג - רכישת מוצר ולא מנוי ({context.get('membership_type') or context.get('membership_type_type')})",
            due_action_id=due_action["id"],
        )
        return

    location = context.get("location") or ""
    group = _branch_group_for(repos.linked_whatsapp.get_branch_groups(), location)
    account = repos.linked_whatsapp.get(group["account_id"]) if group else None
    if not group or account is None:
        repos.automations.mark_failed(due_action["id"])
        repos.automations.log_execution(
            due_action["automation_id"], phone, "failed", GROUP_CHANNEL,
            f"לא הוגדרה קבוצת וואטסאפ לסניף \"{location or 'לא ידוע'}\" (אינטגרציות → קבוצות לסניפים)",
            due_action_id=due_action["id"],
        )
        return

    try:
        invite_text = (action_config.get("invite_text") or DEFAULT_GROUP_INVITE_TEXT).format(
            **{"first_name": "", "location": location, **context}
        )
    except Exception:
        invite_text = DEFAULT_GROUP_INVITE_TEXT.format(first_name="", location=location)

    repos.linked_whatsapp.enqueue_group_add(
        group["account_id"], group["group_jid"], to_whatsapp_format(phone),
        invite_text=invite_text, due_action_id=due_action["id"], automation_id=due_action["automation_id"],
    )
    repos.automations.mark_sent(due_action["id"])


# מצב "טקסט חופשי" (ברירת המחדל, ראו _AUDIENCE_RESOLVERS/update_step) - כפוף לחלון 24
# השעות (ראו _is_within_whatsapp_window) כי אין תבנית מאושרת שעוקפת אותו
# רושמת את מה שבאמת נשלחה ללקוחה בזיכרון השיחה של הבוט (customer_assistant, לא רק ביומן
# automation_executions/customer_bot_messages הקיימים - שני אלה לא משפיעים על מה שה-LLM
# "זוכר") - כדי שאם הלקוחה תגיב, לבוט יהיה הקשר על מה היא בכלל מגיבה. עטופה ב-try כי זו
# תוספת "נחמד שיהיה" - כישלון כאן לא אמור להפוך שליחה שכבר הצליחה בפועל ל"נכשלה"
def _remember_outgoing_for_bot(phone, text):
    try:
        customer_assistant.append_outgoing_message(phone, text)
    except Exception as exc:
        print(f"[automations] עדכון זיכרון הבוט נכשל (לא קריטי): {exc}", flush=True)


# ממלאת את {{1}},{{2}} וכו' בגוף התבנית האמיתי (נשלף/מקושש מ-Meta, ראו whatsapp_bot.
# get_template_body_text) כדי שגם יומן ההרצות/עמוד השיחות וגם זיכרון הבוט יראו את הטקסט
# הקריא בפועל שהלקוחה קיבלה - לא רק "[תבנית: שם]" חסר משמעות. נופלת ל-fallback (הייצוג
# הישן) אם שליפת גוף התבנית נכשלה, לא קורסת
def _render_template_body_for_log(template_name, params, fallback):
    try:
        body_text = whatsapp_bot.get_template_body_text(whatsapp_bot.CUSTOMER_BOT, template_name)
    except Exception:
        body_text = None
    if not body_text:
        return fallback
    rendered = body_text
    for index, value in enumerate(params, start=1):
        rendered = rendered.replace("{{" + str(index) + "}}", value)
    return rendered


# שורת הסרה - נדרשת לפי בקשת העסק בכל הודעת אוטומציה/תפוצה (טקסט חופשי בלבד - הודעות
# תבנית מאושרות מראש ב-Meta לא ניתנות לשינוי דינמי כאן, הטקסט המאושר הוא מה שנשלח).
# "הסר" מזוהה אוטומטית בתגובה (ראו _OPT_OUT_PHRASES ב-webhooks.py) ומוסיף לבלאקליסט הגלובלי
_OPT_OUT_FOOTER = "\n\nלהסרה מרשימת התפוצה, שלחי הסר"


def _send_text_action(repos, due_action, action_config):
    try:
        body = action_config.get("text_template", "").format(**due_action["context"]) + _OPT_OUT_FOOTER
    except Exception as exc:
        repos.automations.mark_failed(due_action["id"])
        repos.automations.log_execution(
            due_action["automation_id"], due_action["target_phone"], "failed",
            CHANNEL_WHATSAPP_CLOUD_API, f"שגיאה ברינדור התבנית: {exc}",
            due_action_id=due_action["id"],
        )
        return

    if not _is_within_whatsapp_window(repos, due_action["target_phone"], datetime.datetime.now()):
        repos.automations.mark_failed(due_action["id"])
        repos.automations.log_execution(
            due_action["automation_id"], due_action["target_phone"], "failed",
            CHANNEL_WHATSAPP_CLOUD_API,
            "מחוץ לחלון 24 השעות של וואטסאפ - הודעה חופשית לא תימסר בפועל (נדרשת תבנית מאושרת מראש)",
            due_action_id=due_action["id"],
        )
        return

    whatsapp_to = to_whatsapp_format(due_action["target_phone"])
    try:
        response = whatsapp_bot.send_text_message(whatsapp_bot.CUSTOMER_BOT, whatsapp_to, body)
    except Exception as exc:
        repos.automations.mark_failed(due_action["id"])
        repos.automations.log_execution(
            due_action["automation_id"], due_action["target_phone"], "failed",
            CHANNEL_WHATSAPP_CLOUD_API, f"שליחת וואטסאפ נכשלה: {exc}",
            due_action_id=due_action["id"],
        )
        return

    wamid = whatsapp_bot.extract_wamid(response)
    repos.automations.mark_sent(due_action["id"])
    repos.automations.log_execution(
        due_action["automation_id"], due_action["target_phone"], "success",
        CHANNEL_WHATSAPP_CLOUD_API, body, due_action_id=due_action["id"], wamid=wamid,
    )
    repos.customer_bot_messages.log(due_action["target_phone"], "out", body, wamid=wamid)
    _remember_outgoing_for_bot(due_action["target_phone"], body)


# מצב "תבנית מאושרת" - ראו update_step_template ב-automation_repository.py. ללא בדיקת
# חלון 24 השעות בכוונה (זו בדיוק הסיבה להשתמש בתבנית - היא מגיעה גם מחוץ לחלון).
# param_templates מרונדרים בנפרד, כל אחד כמו text_template קטן, אותו מנגנון .format(**context)
# בדיוק - ממלאים את {{1}},{{2}} וכו' של התבנית לפי הסדר
def _send_template_action(repos, due_action, action_config):
    template_name = action_config.get("template_name")
    template_language = action_config.get("template_language") or "he"
    param_templates = action_config.get("param_templates") or []
    # מדיה בכותרת (תבנית עם HEADER מסוג VIDEO/IMAGE/DOCUMENT) - media_id יחיד שהועלה פעם
    # אחת מראש (ראו _seed_* ב-automation_db.py) ומשמש לכל הנמענות באותו שידור, לא מועלה
    # מחדש לכל due_action (בזבוז מיותר - אותו media_id תקף לכמה שליחות)
    header_media_type = action_config.get("header_media_type")
    header_media_id = action_config.get("header_media_id")
    header_media = {"type": header_media_type, "id": header_media_id} if header_media_type and header_media_id else None
    # דריסת מספר השליחה - ברירת מחדל config.phone_number_id, אבל קמפיין חד-פעמי יכול לבחור
    # לשלוח ממספר רשמי אחר באותו WABA (ראו CUSTOMER_BOT_NUMBER_LABELS ב-bot.py)
    phone_number_id = action_config.get("phone_number_id")

    try:
        params = [fragment.format(**due_action["context"]) for fragment in param_templates]
    except Exception as exc:
        repos.automations.mark_failed(due_action["id"])
        repos.automations.log_execution(
            due_action["automation_id"], due_action["target_phone"], "failed",
            CHANNEL_WHATSAPP_CLOUD_API, f"שגיאה ברינדור פרמטרי התבנית: {exc}",
            due_action_id=due_action["id"],
        )
        return

    whatsapp_to = to_whatsapp_format(due_action["target_phone"])
    try:
        response = whatsapp_bot.send_template_message(
            whatsapp_bot.CUSTOMER_BOT, whatsapp_to, template_name, template_language, body_params=params,
            header_media=header_media, phone_number_id=phone_number_id,
        )
    except Exception as exc:
        repos.automations.mark_failed(due_action["id"])
        repos.automations.log_execution(
            due_action["automation_id"], due_action["target_phone"], "failed",
            CHANNEL_WHATSAPP_CLOUD_API, f"שליחת תבנית וואטסאפ נכשלה: {exc}",
            due_action_id=due_action["id"],
        )
        return

    wamid = whatsapp_bot.extract_wamid(response)
    fallback_log_body = f"[תבנית: {template_name}] " + " | ".join(params) if params else f"[תבנית: {template_name}]"
    log_body = _render_template_body_for_log(template_name, params, fallback_log_body)
    repos.automations.mark_sent(due_action["id"])
    repos.automations.log_execution(
        due_action["automation_id"], due_action["target_phone"], "success",
        CHANNEL_WHATSAPP_CLOUD_API, log_body, due_action_id=due_action["id"], wamid=wamid,
    )
    repos.customer_bot_messages.log(due_action["target_phone"], "out", log_body, wamid=wamid)
    _remember_outgoing_for_bot(due_action["target_phone"], log_body)


# נקראת מ-/tasks/automations-run (cron חיצוני, GitHub Actions - אין thread רקע בפרודקשן,
# ראו atlas/factory.py). קודם מאפסת claimed שנתקעו (תהליך קודם שלא סיים), ואז מבצעת את כל
# הפעולות שהגיע זמנן. claim_due_action הוא UPDATE מותנה (WHERE status='pending') - אם שתי
# הרצות חופפות, השנייה פשוט לא תצליח לתפוס את מה שהראשונה כבר תפסה (idempotent)
# כל בקשה ל-Arbox מתוך ה-poller נספרת במונה תחת "automation" (ראו request_source ב-client.py)
def process_due_actions(repos, limit=50):
    with arbox_client.request_source("automation"):
        return _process_due_actions(repos, limit)


def _process_due_actions(repos, limit=50):
    stale = repos.automations.reclaim_stale_claims()
    for row in stale:
        repos.automations.log_execution(
            row["automation_id"], row["target_phone"], "failed",
            CHANNEL_WHATSAPP_CLOUD_API, "נתקע במצב 'claimed' יותר מדי זמן - סומן כנכשל",
        )

    first_execution_id = repos.automations.max_execution_id()
    due_actions = repos.automations.get_due(limit=limit)
    processed = 0
    for due_action in due_actions:
        process_due_action(repos, due_action)
        processed += 1

    scheduled_fired = process_scheduled_automations(repos)
    _notify_results(repos, first_execution_id)
    return {"processed": processed, "reclaimed_stale": len(stale), "scheduled_fired": scheduled_fired}


# "עדכון כשהודעות נשלחו / לא נשלחו" בהגדרות האוטומציה: התראת push (הפעמון) עם הספירה של הסבב הזה
def _notify_results(repos, since_execution_id):
    try:
        counts = repos.automations.execution_counts_since(since_execution_id)
        if not counts:
            return
        from atlas.services import web_push

        for automation_id, result in counts.items():
            automation = repos.automations.get_by_id(automation_id)
            if automation is None:
                continue
            options = automation["trigger_config"] or {}
            lines = []
            if options.get("notify_on_success") and result["success"]:
                lines.append(f"{result['success']} הודעות נשלחו")
            if options.get("notify_on_failure") and result["failed"]:
                lines.append(f"{result['failed']} הודעות לא נשלחו")
            if lines and web_push.is_available():
                web_push.send_to_all(repos, {
                    "title": f"אוטומציה: {automation['name']}", "body": " · ".join(lines),
                    "tag": f"automation-{automation_id}", "url": f"/automations/#automation-{automation_id}",
                })
    except Exception:
        pass  # התראה שנכשלה לא אמורה לעצור את השליחות


SCHEDULE_TYPES = ("once", "daily", "weekly", "monthly")


def _parse_time_of_day(value, default_hour=9, default_minute=0):
    try:
        hour, minute = (int(part) for part in value.split(":", 1))
        return hour, minute
    except (ValueError, AttributeError, TypeError):
        return default_hour, default_minute


# מחשבת שני מועדים ל"היום" (או ליחיד, ל-once) לפי trigger_config: stage_instant (מתי "נועלים"
# את רשימת הנמענים - שלב "הורדה", תמיד <= send) ו-send_instant (מתי בפועל נשלחת ההודעה).
# אם אין stage_time מוגדר, שני המועדים זהים (שליחה מיידית בלי שלב הורדה נפרד - ברירת המחדל).
# מחזירה (None, None) אם האוטומציה הזו בכלל לא אמורה לרוץ היום (יום בשבוע/חודש לא תואם).
#
# now מגיע naive-UTC (datetime.datetime.now() של השרת - ראו time_utils.py). כל הערכים
# שהמשתמש הזין בטופס (time_of_day/run_at/stage_at/stage_time, וגם יום-בשבוע/יום-בחודש
# שנגזרים מהתאריך "היום") מתכוונים לשעון ישראל - ממירים ל/מ-UTC naive רק כאן, כדי שהערך
# המוחזר (וכל מה שמשתמש בו בהמשך - due_actions.run_after, השוואות מול datetime.now()) יישאר
# UTC naive עקבי עם שאר המערכת, בלי לשנות שום דבר מחוץ לגבול הזה
def _compute_schedule_instants(trigger_config, now):
    now_local = time_utils.utc_now_to_israel(now)
    schedule_type = trigger_config.get("schedule_type")

    if schedule_type == "once":
        run_at = trigger_config.get("run_at")
        if not run_at:
            return None, None
        try:
            send_instant = time_utils.israel_naive_to_utc_naive(datetime.datetime.fromisoformat(run_at))
        except ValueError:
            return None, None
        stage_at = trigger_config.get("stage_at")
        if stage_at:
            try:
                stage_instant = time_utils.israel_naive_to_utc_naive(datetime.datetime.fromisoformat(stage_at))
                return stage_instant, send_instant
            except ValueError:
                pass
        return send_instant, send_instant

    if schedule_type == "weekly":
        # weekdays: רשימת ימים (0=שני...6=ראשון, תואם datetime.weekday()) - weekday יחיד
        # (ישן, לפני שדרוג לבחירה מרובה) עדיין נתמך לתאימות לאחור
        weekdays = trigger_config.get("weekdays")
        if weekdays is None:
            weekdays = [trigger_config.get("weekday", 0)]
        if now_local.weekday() not in weekdays:
            return None, None
    elif schedule_type == "monthly":
        if now_local.day != trigger_config.get("day_of_month", 1):
            return None, None
    elif schedule_type != "daily":
        return None, None

    hour, minute = _parse_time_of_day(trigger_config.get("time_of_day"))
    send_instant_local = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0, tzinfo=None)
    send_instant = time_utils.israel_naive_to_utc_naive(send_instant_local)

    stage_time = trigger_config.get("stage_time")
    if stage_time:
        s_hour, s_minute = _parse_time_of_day(stage_time, default_hour=hour, default_minute=minute)
        stage_instant_local = now_local.replace(hour=s_hour, minute=s_minute, second=0, microsecond=0, tzinfo=None)
        stage_instant = time_utils.israel_naive_to_utc_naive(stage_instant_local)
    else:
        stage_instant = send_instant

    return stage_instant, send_instant


# שולפת את מי שיום ההולדת שלו/שלה חל היום (לפי יום-בחודש, לא שנה - ראו fetch_arbox_birthdays),
# ישירות מ-Arbox בכל הרצה (לא רשימה סטטית כמו הנמענים הידניים). מחזירה (recipients, error) -
# error לא None אם שליפת Arbox נכשלה (כדי לתעד כישלון במקום לדלג בשקט). חתימה אחידה
# (repos, automation, now) לכל פונקציות ה-resolver - ראו _AUDIENCE_RESOLVERS - גם כשלא כולן
# צריכות בפועל את repos (כאן ו-ב-_resolve_membership_expiring_recipients לא בשימוש)
def _resolve_birthday_recipients(repos, automation, now):
    trigger_config = automation["trigger_config"]
    api_key = arbox_client.load_arbox_api_key()
    if not api_key:
        return [], "שגיאה טכנית בגישה ל-Arbox (אין מפתח API)"

    # days_before: לשלוח X ימים לפני יום ההולדת (0 = ביום עצמו)
    days_before = int(trigger_config.get("days_before", 0) or 0)
    target = (time_utils.utc_now_to_israel(now).date() + datetime.timedelta(days=days_before)).isoformat()
    try:
        people = arbox_client.fetch_arbox_birthdays(api_key, target, target)
    except Exception as exc:
        return [], f"שליפת ימי הולדת מ-Arbox נכשלה: {exc}"

    audience_status = trigger_config.get("audience_status", "all")
    recipients = []
    for person in people:
        if audience_status != "all" and person.get("status") != audience_status:
            continue
        phone = normalize_phone(person.get("phone"))
        if not phone:
            continue
        full_name = person.get("full_name") or person.get("first_name") or ""
        recipients.append({
            "phone": phone,
            "full_name": full_name,
            "first_name": person.get("first_name") or (full_name.split(maxsplit=1)[0] if full_name else ""),
            "age": person.get("age"),
            "days_before": days_before,
        })
    return recipients, None


# שולפת מי שהמנוי שלה עומד להסתיים בעוד trigger_config["days_before"] ימים (ברירת מחדל 5,
# תואם "הגדר שליחה עבור X ימים לפני סיום המנוי" ב-Upgrade360) - ישירות מ-Arbox בכל הרצה.
# בניגוד ל-birthdayReport, ההתאמה כאן היא לפי תאריך סיום ממשי (end_date), לא יום-בחודש חוזר.
# מדלגת על מנויים שכבר בוטלו (cancelled=yes) - אין טעם להזכיר לחדש מנוי שכבר מבוטל
def _resolve_membership_expiring_recipients(repos, automation, now):
    trigger_config = automation["trigger_config"]
    api_key = arbox_client.load_arbox_api_key()
    if not api_key:
        return [], "שגיאה טכנית בגישה ל-Arbox (אין מפתח API)"

    days_before = trigger_config.get("days_before", 5)
    target_date = (time_utils.utc_now_to_israel(now).date() + datetime.timedelta(days=days_before)).isoformat()
    try:
        memberships = arbox_client.fetch_arbox_expiring_memberships(api_key, target_date, target_date)
    except Exception as exc:
        return [], f"שליפת מנויים שעומדים להסתיים מ-Arbox נכשלה: {exc}"

    recipients = []
    for membership in memberships:
        if membership.get("cancelled") == "yes":
            continue
        phone = normalize_phone(membership.get("phone"))
        if not phone:
            continue
        recipients.append({
            "phone": phone,
            "full_name": membership.get("full_name") or membership.get("first_name") or "",
            "membership_type_name": membership.get("membership_type_name") or "",
            "end_date": membership.get("end_date") or "",
            "days_left": days_before,
        })
    return recipients, None


# שולפת את מי שנותרו לה X ניקובים בכרטיסייה (ברירת מחדל 1, תואם "הגדר שליחה עבור 1 ניקובים
# שנותרו" ב-Upgrade360, מזהה "InvalidTicketReport" שם) - ישירות מ-Arbox בכל הרצה.
# expiringSessionsReport, בניגוד לשני הדוחות למעלה, מחזיר שורות עם *כל* טווח sessions_left
# (מאומת מול ה-API) - הסינון לסף המדויק נעשה כאן, לא ע"י הדוח עצמו. בניגוד ליום-הולדת/סיום-
# מנוי (שנפתרים אוטומטית למחרת כי התאריך המתאים עבר), sessions_left יכול להישאר תקוע על 1
# ימים רבים אם הלקוחה לא מגיעה - בלי הגנה היינו שולחים לה את אותה הודעה כל יום. לכן כאן יש
# cooldown מפורש (has_recent_execution) שמדלג על מי שכבר קיבלה הודעה מהאוטומציה הזו בטווח
# הימים האחרון (resend_cooldown_days, ברירת מחדל 14) - זו הסיבה היחידה ש-resolver הזה צריך
# גם את repos (האחרים לא), ומוגדר ככה (repos, automation, now) לאחידות
def _resolve_expiring_sessions_recipients(repos, automation, now):
    trigger_config = automation["trigger_config"]
    api_key = arbox_client.load_arbox_api_key()
    if not api_key:
        return [], "שגיאה טכנית בגישה ל-Arbox (אין מפתח API)"

    sessions_left_threshold = trigger_config.get("sessions_left", 1)
    cooldown_days = trigger_config.get("resend_cooldown_days", 14)
    today = time_utils.utc_now_to_israel(now).date().isoformat()
    try:
        rows = arbox_client.fetch_arbox_expiring_sessions(api_key, today, today)
    except Exception as exc:
        return [], f"שליפת כרטיסיות שעומדות להסתיים מ-Arbox נכשלה: {exc}"

    seen_phones = set()
    recipients = []
    for row in rows:
        if row.get("sessions_left") != sessions_left_threshold:
            continue
        if row.get("cancelled") == "yes":
            continue
        phone = normalize_phone(row.get("phone"))
        if not phone or phone in seen_phones:
            continue  # אותה לקוחה יכולה להופיע כמה פעמים (כמה כרטיסיות נפרדות) - שולחים פעם אחת
        if repos.automations.has_recent_execution(automation["id"], phone, cooldown_days):
            continue
        seen_phones.add(phone)
        recipients.append({
            "phone": phone,
            "full_name": row.get("full_name") or row.get("first_name") or "",
            "membership_type_name": row.get("membership_type_name") or "",
            "sessions_left": row.get("sessions_left"),
        })
    return recipients, None


# "רשימת תפוצה כללית" ללקוחות פעילים - בניגוד לשלושת הקודמים (שתמיד תזמון יומי, בודקים תנאי
# עסקי יומיומי), זו משתמשת בתזמון הרגיל/גמיש שהמשתמש בוחר (חד-פעמי/יומי/שבועי/חודשי, בדיוק
# כמו "רשימה ידנית" - ראו _parse_schedule_form) כי היא מיועדת לשידור כללי מתוזמן (למשל כל יום
# רביעי), לא לבדיקת תנאי. סינון אופציונלי לפי סוג מנוי ו/או סניף (membership_types/locations -
# שתיהן רשימות שמות מדויקים שנבחרו בתיבת סימון מרובה בטופס, ראו _schedule_fields.html - לא
# substring, exact match על ערכי enum ידועים מראש - LOCATIONS בבלופרינט/הקאש המקומי בהתאמה).
# בניגוד ל-Upgrade360 (שם אפשר לערוך את תוכן ההודעה אד-הוק בכל הרצה, ראו צילום מסך) - כאן יש
# תבנית קבועה לאוטומציה (כמו כל אוטומציה אחרת), ניתנת לעריכה בכל עת לפני ההרצה הבאה (וגם
# לשחזור מהיסטוריה - ראו automation_message_history), לא פר-הרצה
def _resolve_active_members_recipients(repos, automation, now):
    trigger_config = automation["trigger_config"]
    api_key = arbox_client.load_arbox_api_key()
    if not api_key:
        return [], "שגיאה טכנית בגישה ל-Arbox (אין מפתח API)"

    today = time_utils.utc_now_to_israel(now).date().isoformat()
    try:
        memberships = arbox_client.fetch_arbox_active_memberships_report(api_key, today, today)
    except Exception as exc:
        return [], f"שליפת לקוחות פעילים מ-Arbox נכשלה: {exc}"

    membership_types_filter = set(trigger_config.get("membership_types") or [])
    locations_filter = set(trigger_config.get("locations") or [])

    seen_phones = set()
    recipients = []
    for membership in memberships:
        if membership_types_filter and (membership.get("membership_type_name") or "") not in membership_types_filter:
            continue
        if locations_filter and (membership.get("location_name") or "") not in locations_filter:
            continue
        phone = normalize_phone(membership.get("phone"))
        if not phone or phone in seen_phones:
            continue  # אותה לקוחה יכולה להופיע כמה פעמים (כמה מנויים פעילים בו-זמנית)
        seen_phones.add(phone)
        full_name = membership.get("full_name") or membership.get("first_name") or ""
        first_name = membership.get("first_name") or (full_name.split(maxsplit=1)[0] if full_name else "")
        recipients.append({
            "phone": phone,
            "full_name": full_name,
            "first_name": first_name,
            "membership_type_name": membership.get("membership_type_name") or "",
            "location_name": membership.get("location_name") or "",
        })
    return recipients, None


# תזכורת לשיעור ניסיון שמתוזמן מחר/היום - תואם "תזכורת יום לפני/באותו יום אימוני ניסיון"
# ב-Upgrade360. reminder_timing קובע את התאריך (day_before=מחר, same_day=היום);
# time_filter+before_hour קובעים איזה חלק מהיום (before=עד שעה X, after=החל משעה X - תואם
# "הגדר שליחה עבור אימונים עד/החל מהשעה 12:00" שם). locations אופציונלי (ריק=כל הסניפים) -
# ב-Upgrade360 כל סניף הוא הודעה נפרדת (כתובת/וויז שונים בטקסט) - כאן זה נפתר ע"י יצירת
# אוטומציה נפרדת לכל סניף עם locations=[סניף אחד], לא ע"י תמיכה מיוחדת בנוסח רב-סניפי
def _resolve_trial_reminder_recipients(repos, automation, now):
    trigger_config = automation["trigger_config"]
    api_key = arbox_client.load_arbox_api_key()
    if not api_key:
        return [], "שגיאה טכנית בגישה ל-Arbox (אין מפתח API)"

    days_ahead = 1 if trigger_config.get("reminder_timing") != "same_day" else 0
    target_date = (time_utils.utc_now_to_israel(now).date() + datetime.timedelta(days=days_ahead)).isoformat()
    try:
        classes = arbox_client.fetch_arbox_trial_classes(api_key, target_date, target_date)
    except Exception as exc:
        return [], f"שליפת שיעורי ניסיון מ-Arbox נכשלה: {exc}"

    time_filter = trigger_config.get("time_filter", "before")
    before_hour = trigger_config.get("before_hour", 12)
    locations_filter = set(trigger_config.get("locations") or [])

    seen_phones = set()
    recipients = []
    for cls in classes:
        start_time = cls.get("start_time") or ""
        try:
            start_hour = int(start_time.split(":", 1)[0])
        except (ValueError, IndexError):
            continue
        if time_filter == "after" and start_hour < before_hour:
            continue
        if time_filter != "after" and start_hour >= before_hour:
            continue
        if locations_filter and (cls.get("location_name") or "") not in locations_filter:
            continue
        phone = normalize_phone(cls.get("phone"))
        if not phone or phone in seen_phones:
            continue
        seen_phones.add(phone)
        recipients.append({
            "phone": phone,
            "full_name": cls.get("full_name") or cls.get("first_name") or "",
            "class_name": (cls.get("class_name") or "").strip(),
            "start_time": start_time[:5],
            "location_name": cls.get("location_name") or "",
        })
    return recipients, None


# שולפת מי שהמנוי שלה פג (לא חודש) בדיוק לפני trigger_config["days_since"] ימים (ברירת מחדל
# 14, תואם "מסר זה יישלח לאחר 14 ימים" ב-Upgrade360, "מסרים ללקוחות שעזבו") - ישירות מ-Arbox
# בכל הרצה. אותו דפוס בדיוק כמו _resolve_membership_expiring_recipients, רק "אחרי" במקום
# "לפני" ודוח שונה (expiredMembershipsReport - מנויים שפגו בפועל, לא מנויים שעומדים לפוג).
# כמו שם, אין צורך ב-cooldown (בניגוד ל-expiring_sessions) - ההתאמה היא לפי תאריך מדויק,
# נפתרת אוטומטית למחרת. כדי לשלוח כמה הודעות בטווחים שונים (14 יום, 35 יום וכו', כמו
# ב-Upgrade360) - יוצרים כמה אוטומציות נפרדות עם days_since שונה, לא שלב אחד עם כמה שלבים
def _resolve_churn_recipients(repos, automation, now):
    trigger_config = automation["trigger_config"]
    api_key = arbox_client.load_arbox_api_key()
    if not api_key:
        return [], "שגיאה טכנית בגישה ל-Arbox (אין מפתח API)"

    days_since = trigger_config.get("days_since", 14)
    target_date = (time_utils.utc_now_to_israel(now).date() - datetime.timedelta(days=days_since)).isoformat()
    try:
        memberships = arbox_client.fetch_arbox_expired_memberships(api_key, target_date, target_date)
    except Exception as exc:
        return [], f"שליפת מנויים שפגו מ-Arbox נכשלה: {exc}"

    seen_phones = set()
    recipients = []
    for membership in memberships:
        phone = normalize_phone(membership.get("phone"))
        if not phone or phone in seen_phones:
            continue
        seen_phones.add(phone)
        recipients.append({
            "phone": phone,
            "full_name": membership.get("full_name") or membership.get("first_name") or "",
            "membership_type_name": membership.get("membership_type_name") or "",
            "end_date": membership.get("end_date") or "",
            "days_since": days_since,
        })
    return recipients, None


# שולפת לידים שסומנו "אבודים" ב-Arbox בדיוק לפני trigger_config["days_since"] ימים (ברירת
# מחדל 7, תואם "מסר זה יישלח לאחר 7 ימים" ב-Upgrade360, "מסרים למתעניינים אבודים" - שם 4
# הודעות ב-7/14/21/28 ימים, כמה אוטומציות נפרדות כאן). ההתאמה היא לפי lost_date (לא
# created_at - מאומת מול ה-API עם דוגמה אמיתית), אותו דפוס בדיוק כמו _resolve_churn_recipients
def _resolve_lost_leads_recipients(repos, automation, now):
    trigger_config = automation["trigger_config"]
    api_key = arbox_client.load_arbox_api_key()
    if not api_key:
        return [], "שגיאה טכנית בגישה ל-Arbox (אין מפתח API)"

    days_since = trigger_config.get("days_since", 7)
    target_date = (time_utils.utc_now_to_israel(now).date() - datetime.timedelta(days=days_since)).isoformat()
    try:
        leads = arbox_client.fetch_arbox_lost_leads(api_key, target_date, target_date)
    except Exception as exc:
        return [], f"שליפת לידים אבודים מ-Arbox נכשלה: {exc}"

    seen_phones = set()
    recipients = []
    for lead in leads:
        phone = normalize_phone(lead.get("phone"))
        if not phone or phone in seen_phones:
            continue
        seen_phones.add(phone)
        recipients.append({
            "phone": phone,
            "full_name": lead.get("full_name") or lead.get("first_name") or "",
            "lost_reason_name": lead.get("lost_reason_name") or "",
            "days_since": days_since,
        })
    return recipients, None


# שולפת לידים שהומרו ללקוחות בדיוק לפני trigger_config["days_since"] ימים (ברירת מחדל 3,
# תואם "מסר זה יישלח לאחר 3 ימים" ב-Upgrade360, "מסרים למתעניינים חדשים שהומרו" - שם גם 14
# יום). ההתאמה היא לפי converted_at (לא created_at - מאומת מול ה-API), אותו דפוס בדיוק כמו
# _resolve_churn_recipients/_resolve_lost_leads_recipients
def _resolve_converted_leads_recipients(repos, automation, now):
    trigger_config = automation["trigger_config"]
    api_key = arbox_client.load_arbox_api_key()
    if not api_key:
        return [], "שגיאה טכנית בגישה ל-Arbox (אין מפתח API)"

    days_since = trigger_config.get("days_since", 3)
    target_date = (time_utils.utc_now_to_israel(now).date() - datetime.timedelta(days=days_since)).isoformat()
    try:
        leads = arbox_client.fetch_arbox_converted_leads(api_key, target_date, target_date)
    except Exception as exc:
        return [], f"שליפת לידים שהומרו מ-Arbox נכשלה: {exc}"

    seen_phones = set()
    recipients = []
    for lead in leads:
        phone = normalize_phone(lead.get("phone"))
        if not phone or phone in seen_phones:
            continue
        seen_phones.add(phone)
        recipients.append({
            "phone": phone,
            "full_name": lead.get("full_name") or lead.get("first_name") or "",
            "days_since": days_since,
        })
    return recipients, None


# אימוני הניסיון של החלון (window_days אחורה, עד min_days_ago ימים לפני היום) - רק כאלה שכבר התקיימו
# (שיעור של היום/מחר עוד מסומן check_in="No" כי טרם התקיים - בלי הסינון הזה מתעניינת הייתה מקבלת "לא
# הגעת" לפני השיעור). מחזירה (rows, error)
def _past_trial_rows(trigger_config, now, default_window, default_min_days):
    api_key = arbox_client.load_arbox_api_key()
    if not api_key:
        return None, "שגיאה טכנית בגישה ל-Arbox (אין מפתח API)"
    window_days = int(trigger_config.get("window_days", default_window))
    min_days_ago = max(int(trigger_config.get("min_days_ago", default_min_days)), 1)
    today = time_utils.utc_now_to_israel(now).date()
    from_date = today - datetime.timedelta(days=window_days)
    to_date = today - datetime.timedelta(days=min_days_ago)
    if to_date < from_date:
        return [], None
    try:
        rows = arbox_client.fetch_arbox_trial_classes_range(api_key, from_date.isoformat(), to_date.isoformat())
    except Exception as exc:
        return None, f"שליפת שיעורי ניסיון מ-Arbox נכשלה: {exc}"
    result = []
    for row in rows:
        phone = normalize_phone(row.get("phone"))
        if phone and (row.get("date") or "") <= to_date.isoformat():
            result.append({**row, "_phone": phone})
    return result, None


def _trial_recipient(phone, row):
    full_name = row.get("full_name") or row.get("first_name") or ""
    first_name = row.get("first_name") or (full_name.split(maxsplit=1)[0] if full_name else "")
    return {
        "phone": phone,
        "full_name": full_name,
        "first_name": first_name,
        "class_name": row.get("class_name") or "",
        "date": row.get("date") or "",
        "location_name": row.get("location_name") or "",
    }


# מי שכבר קיבלה בהצלחה את התבנית של האוטומציה (מכל אוטומציה/קמפיין) בתקופת ה-cooldown - לא שולחים שוב
def _already_sent_phones(repos, automation, cooldown_days):
    template_name = None
    for step in repos.automations.get_steps(automation["id"]):
        config = step.get("action_config") or {}
        if config.get("mode") == "template" and config.get("template_name"):
            template_name = config["template_name"]
            break
    return repos.automations.phones_sent_template_since(template_name, cooldown_days) if template_name else set()


# "נרשמו לניסיון ולא הגיעו": לא הגיעה לאף אחד מאימוני הניסיון שלה בחלון, לא הפכה למנויה, ולא הגיעה לשום
# שיעור מאז הניסיון שפספסה (לפי היסטוריית ההגעה שמסונכרנת מ-Arbox - arbox_visit_cache)
def _resolve_trial_no_show_recipients(repos, automation, now):
    trigger_config = automation["trigger_config"]
    rows, error = _past_trial_rows(trigger_config, now, default_window=90, default_min_days=1)
    if error:
        return [], error
    cooldown_days = trigger_config.get("resend_cooldown_days", 90)

    by_phone = {}
    for row in rows:
        by_phone.setdefault(row["_phone"], []).append(row)
    last_check_in = repos.arbox_visit_cache.last_check_in_by_phone()
    already_sent = _already_sent_phones(repos, automation, cooldown_days)

    recipients = []
    for phone, phone_rows in by_phone.items():
        if any(r.get("check_in") == "Yes" or r.get("status") == "Converted to Member" for r in phone_rows):
            continue
        first_missed = min(r.get("date") or "" for r in phone_rows)
        if (last_check_in.get(phone) or "") >= first_missed:
            continue  # הגיעה לשיעור אחר מאז
        if phone in already_sent or repos.automations.has_recent_execution(automation["id"], phone, cooldown_days):
            continue
        recipients.append(_trial_recipient(phone, max(phone_rows, key=lambda r: r.get("date") or "")))
    return recipients, None


# "הגיעו לניסיון ולא המשיכו": הגיעה לאימון ניסיון לפני לפחות min_days_ago ימים (ברירת מחדל שבוע - זמן
# להחליט), לא הפכה למנויה (לא בסטטוס של Arbox ולא מנוי פעיל בקאש), ומאז לא הגיעה לאף שיעור. ההודעה
# (trial_no_show_winback) אומרת "שמתי לב שלא המשכת איתנו למנוי" - ולכן מי שכן קנתה מנוי לא נכללת
def _resolve_trial_not_returned_recipients(repos, automation, now):
    trigger_config = automation["trigger_config"]
    rows, error = _past_trial_rows(trigger_config, now, default_window=30, default_min_days=7)
    if error:
        return [], error
    cooldown_days = trigger_config.get("resend_cooldown_days", 90)

    by_phone = {}
    for row in rows:
        by_phone.setdefault(row["_phone"], []).append(row)
    last_check_in = repos.arbox_visit_cache.last_check_in_by_phone()
    already_sent = _already_sent_phones(repos, automation, cooldown_days)

    recipients = []
    for phone, phone_rows in by_phone.items():
        came = [r for r in phone_rows if r.get("check_in") == "Yes"]
        if not came or any(r.get("status") == "Converted to Member" for r in phone_rows):
            continue
        member = repos.arbox_member_cache.get_by_phone(phone)
        if member and str(member.get("active")) in ("1", "True"):
            continue
        trial = max(came, key=lambda r: r.get("date") or "")
        if (last_check_in.get(phone) or "") > (trial.get("date") or ""):
            continue  # חזרה לשיעור אחרי הניסיון
        if phone in already_sent or repos.automations.has_recent_execution(automation["id"], phone, cooldown_days):
            continue
        recipients.append(_trial_recipient(phone, trial))
    return recipients, None


# ברכת "מילסטון" על שיעור עגול (כל milestone_interval-ית, למשל כל 10 שיעורים) - בודקת
# **אתמול** (לא היום - ההודעה מתייחסת ל"ראיתי שהיית אתמול", ורצה למחרת אחרי שהנתונים
# כבר סגורים), לפי bookingsReport (לא entranceReport - יש בה class_name/staff_member
# שאין ב-entranceReport, ומסוננת ל-check_in="Yes" כדי לספור רק מי שבאמת הגיעה, לא רק
# הוזמנה). סופרת "מעכשיו קדימה" בלבד (ראו arbox_entrance_count_db.py למה). אותה לקוחה
# יכולה להופיע כמה פעמים אם הגיעה לכמה שיעורים באותו יום - כל שיעור נספר בנפרד (ממוינים
# לפי שעה כדי לעבד בסדר האמיתי), ולכן גם יכולה תיאורטית לקבל כמה הודעות מילסטון באותה
# הרצה אם חצתה כמה ספים (נדיר, אבל לא מטופל כמקרה מיוחד - פשוט יקרה)
def _resolve_attendance_milestone_recipients(repos, automation, now):
    trigger_config = automation["trigger_config"]
    api_key = arbox_client.load_arbox_api_key()
    if not api_key:
        return [], "שגיאה טכנית בגישה ל-Arbox (אין מפתח API)"

    milestone_interval = trigger_config.get("milestone_interval", 10)
    yesterday = (time_utils.utc_now_to_israel(now).date() - datetime.timedelta(days=1)).isoformat()
    try:
        rows = arbox_client.fetch_arbox_bookings(api_key, yesterday, yesterday)
    except Exception as exc:
        return [], f"שליפת דוח הזמנות מ-Arbox נכשלה: {exc}"

    attended = [row for row in rows if row.get("check_in") == "Yes"]
    attended.sort(key=lambda row: row.get("time") or "")

    recipients = []
    for row in attended:
        phone = normalize_phone(row.get("phone"))
        if not phone:
            continue
        full_name = row.get("full_name") or row.get("first_name") or ""
        new_count = repos.arbox_entrance_counts.record_visit(
            phone, full_name, yesterday, visit_key=f"{row.get('time') or ''}|{row.get('class_name') or ''}",
        )
        if new_count % milestone_interval != 0:
            continue
        first_name = row.get("first_name") or (full_name.split(maxsplit=1)[0] if full_name else "")
        recipients.append({
            "phone": phone,
            "full_name": full_name,
            "first_name": first_name,
            "visit_count": new_count,
            "class_name": row.get("class_name") or "",
            "staff_member": row.get("staff_member") or extra_audiences.NO_STAFF,
            "location_name": row.get("location_name") or "",
        })
    return recipients, None


# מיפוי audience_source -> פונקציית שליפה - כל פונקציה מחזירה (recipients, error) כמו
# _resolve_birthday_recipients/_resolve_membership_expiring_recipients למעלה. audience_source
# שלא מופיע כאן (כולל ברירת המחדל "manual") נופל לרשימת הנמענים הידנית (automation_recipients)
_AUDIENCE_RESOLVERS = {
    "arbox_birthday": _resolve_birthday_recipients,
    "arbox_membership_expiring": _resolve_membership_expiring_recipients,
    "arbox_expiring_sessions": _resolve_expiring_sessions_recipients,
    "arbox_active_members": _resolve_active_members_recipients,
    "arbox_trial_reminder": _resolve_trial_reminder_recipients,
    "arbox_churned": _resolve_churn_recipients,
    "arbox_lost_leads": _resolve_lost_leads_recipients,
    "arbox_converted_leads": _resolve_converted_leads_recipients,
    "arbox_trial_no_show": _resolve_trial_no_show_recipients,
    "arbox_trial_not_returned": _resolve_trial_not_returned_recipients,
    "arbox_attendance_milestone": _resolve_attendance_milestone_recipients,
    **extra_audiences.RESOLVERS,
}

# נחשף כדי שקוד אחר (הבלופרינט, ה-repository) יוכל לבדוק "האם זו אוטומציה עם קהל דינמי
# מ-Arbox" בלי לשכפל את רשימת ה-audience_source הידועים בכמה מקומות - מקור אמת יחיד
DYNAMIC_AUDIENCE_SOURCES = frozenset(_AUDIENCE_RESOLVERS.keys())


# נקראת מ-process_due_actions (אותו poller, אותה תדירות) - סורקת אוטומציות מתוזמנות
# (trigger_type='scheduled'), ולכל אחת שהגיע זמן ה"הורדה" (נעילת רשימת הנמענים) שלה ועוד לא
# רצה להזדמנות הזו, יוצרת due_actions לכל הנמענים (מרשימה ידנית או מ-Arbox - ראו
# _resolve_recipients) שאינם ברשימת ההחרגה הגלובלית (global_blacklist - משותפת לכל
# האוטומציות, לא פר-אוטומציה), עם זמן שליחה = send_instant (לא בהכרח מייד - ראו
# _fire_automation_steps). לא קשורות ל-fire_trigger/אירוע בודד
def process_scheduled_automations(repos, tenant_id=1):
    now = datetime.datetime.now()
    fired = 0
    blacklisted_phones = {row["phone"] for row in repos.automations.get_global_blacklist(tenant_id=tenant_id)}
    for automation in repos.automations.get_scheduled_automations(tenant_id=tenant_id):
        stage_instant, send_instant = _compute_schedule_instants(automation["trigger_config"], now)
        if stage_instant is None or now < stage_instant:
            continue

        last_run_at = automation.get("last_run_at")
        if last_run_at:
            try:
                if datetime.datetime.fromisoformat(last_run_at) >= stage_instant:
                    continue  # כבר רץ להזדמנות הזו (לא יוצרים כפילות)
            except ValueError:
                pass

        audience_source = automation["trigger_config"].get("audience_source")
        resolver = _AUDIENCE_RESOLVERS.get(audience_source)
        if resolver:
            recipients, error = resolver(repos, automation, now)
            if error:
                repos.automations.log_execution(
                    automation["id"], "-", "failed", CHANNEL_WHATSAPP_CLOUD_API, error,
                )
                continue  # לא מעדכנים last_run_at - ננסה שוב בהרצה הבאה של ה-poller
        else:
            recipients = repos.automations.get_recipients(automation["id"])

        # תופסים את ההרצה לפני שמתזמנים/שולחים - הרצה חופפת של ה-poller תראה last_run_at מעודכן ותדלג
        if not repos.automations.claim_scheduled_run(automation["id"], last_run_at, now.isoformat(timespec="seconds")):
            continue

        # קודם יוצרים due_action לכל הנמענות ורק אחר כך שולחים: אם הבקשה נקטעת באמצע השליחה (Reload/timeout -
        # קרה ב-1.12: יצאו 2 מתוך 21 והשאר אבדו, כי last_run_at כבר סומן), מה שלא נשלח נשאר 'pending'
        # ונשלח בהרצה הבאה של process_due_actions
        send_after = send_instant.isoformat(timespec="seconds")
        created = []
        preview_only = not automation.get("send_enabled", True)
        options = automation["trigger_config"]
        for recipient in recipients:
            if recipient["phone"] in blacklisted_phones:
                continue
            if _recently_chatted(repos, recipient["phone"], options):
                _log_skip_recent_chat(repos, automation["id"], recipient["phone"], options)
                continue
            if preview_only:
                _log_preview(repos, automation["id"], recipient["phone"])
                continue
            # כל שדה חוץ מ-phone/id הופך אוטומטית לחלק מה-context (שם מלא, גיל, תאריך סיום
            # מנוי וכו' - לפי מה שהרזולבר הרלוונטי מחזיר, בלי רשימת שדות קשיחה כאן). "id" מוחרג
            # כי ב-get_recipients הוא רק המזהה הפנימי של שורת automation_recipients - לא מידע
            # רלוונטי להודעה
            context = {key: value for key, value in recipient.items() if key not in ("phone", "id")}
            # {first_name} זמין בכל קהל - גם בקהלים שמחזירים רק שם מלא
            if not context.get("first_name"):
                full_name = (context.get("full_name") or "").strip()
                context["first_name"] = full_name.split(maxsplit=1)[0] if full_name else ""
            created.extend(_fire_automation_steps(
                repos, automation["id"], context, recipient["phone"], tenant_id=tenant_id,
                run_after=send_after, process_now=False,
            ))

        repos.automations.update_last_run(automation["id"], now.isoformat(timespec="seconds"))
        if options.get("one_time") and not preview_only:
            repos.automations.disable(automation["id"])
        fired += 1
        for due_action in created:
            if datetime.datetime.fromisoformat(due_action["run_after"]) <= datetime.datetime.now():
                process_due_action(repos, repos.automations.get_due_action(due_action["id"]))
    return fired

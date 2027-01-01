import datetime
import json
import mimetypes
import re
import secrets
from pathlib import Path

from flask import Blueprint, abort, jsonify, request
from werkzeug.utils import secure_filename

from atlas.paths import secret
from atlas.data import context as db_context
from atlas.integrations.arbox.sync import sync_arbox_clients, apply_arbox_users_to_leads
from atlas.integrations.google import lead_forms as google_leads
from atlas.integrations import landing_page as landing_page_leads
from atlas.integrations.meta import lead_ads as meta_leads
import llm_client
from atlas.integrations.whatsapp import bot as whatsapp_bot
from atlas.integrations.whatsapp import admin_assistant as crm_assistant
from atlas.integrations.whatsapp import customer_assistant
from atlas.integrations.whatsapp.customer_assistant import OWNER_WHATSAPP_NUMBER, OWNER_ALERT_TEMPLATE_NAME
from atlas.automations import engine as automation_engine
from atlas.services.phone_utils import normalize_phone
from atlas.settings import CHANNELS
from atlas.web.blueprints.bot_conversations import UPLOADS_DIR

# כל נקודות הקצה החיצוניות (webhooks + cron endpoints) שאין להן session/login - כל אחת
# מאומתת בטוקן/חתימה משלה. הועברו לכאן מ-atlas/factory.py, בלי שינוי בכתובות (url_prefix
# משחזר בדיוק את אותם נתיבי /tasks/... כמו קודם)
bp = Blueprint("webhooks", __name__, url_prefix="/tasks")

# שם תבנית וואטסאפ מאושרת (נוצרת ב-WhatsApp Manager, ראו הנחיות) שמודיעה לבעלים על
# קורות חיים חדשים - חייבת תבנית ולא טקסט חופשי כי זו הודעה יזומה מהעסק, לא בהכרח
# בתוך 24 שעות מהודעה אחרונה של הבעלים לבוט הפנימי
CV_NOTIFICATION_TEMPLATE_NAME = "cv_received_notification"


# שומרת קובץ שהתקבל מהלקוח (למשל קורות חיים) תחת static/uploads, באותו מבנה תיקיות
# כמו קבצים שהבעלים מעלה ידנית מהממשק (bot_conversations.py) - כדי שגם אלה יוצגו
# בבועת הצ'אט בעמוד שיחות בוט הלקוחות, לא רק קבצים שנשלחו החוצה
def _save_incoming_document(phone, filename, file_bytes):
    phone_dir = UPLOADS_DIR / phone
    phone_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    # שמות קבצים בעברית (למשל "קורות חיים.pdf") מתאפסים לגמרי ע"י secure_filename
    # (כולל הנקודה והסיומת) - שומרים את הסיומת בנפרד כדי שהקובץ יישאר ניתן לפתיחה
    safe_name = secure_filename(filename or "")
    if not safe_name or "." not in safe_name:
        extension = re.sub(r"[^A-Za-z0-9.]", "", Path(filename or "").suffix)
        safe_name = f"attachment{extension}" if extension else (safe_name or "attachment")
    stored_name = f"{timestamp}_{safe_name}"
    (phone_dir / stored_name).write_bytes(file_bytes)
    return f"/static/uploads/{phone}/{stored_name}"


# תמונה/וידאו שמגיעים מוואטסאפ לא נושאים filename (בניגוד למסמך) - רק mime_type.
# מיפוי ידני לסוגים הנפוצים כי mimetypes.guess_extension לא תמיד עקבי בין סביבות
_MEDIA_EXTENSION_OVERRIDES = {
    "image/jpeg": ".jpg", "video/mp4": ".mp4", "video/3gpp": ".3gp",
    "audio/ogg": ".ogg", "audio/mpeg": ".mp3", "audio/aac": ".aac", "audio/amr": ".amr",
    "image/webp": ".webp",
}


def _guess_media_extension(mime_type):
    base_mime = (mime_type or "").split(";")[0].strip()
    if base_mime in _MEDIA_EXTENSION_OVERRIDES:
        return _MEDIA_EXTENSION_OVERRIDES[base_mime]
    return mimetypes.guess_extension(base_mime) or ""


# בונה (body, attachment_url) לרישום הודעה נכנסת ביומן **כשהבוט מושהה** לשיחה (ראו
# is_bot_paused/set_bot_paused) - עדיין מורידה/שומרת מדיה ומתמללת/מתארת (כדי שהרישום
# יהיה קריא לנציגה בלי לצאת מהעמוד), אבל לעולם לא שולחת שום דבר ללקוחה ולא קוראת
# ל-customer_assistant.answer_question (שיכול להפעיל כלים עם תופעות לוואי אמיתיות,
# כמו הזמנת שיעור - אסור שיקרה בזמן שנציגה מטפלת ידנית). נתיב נפרד ומבודד מהזרימה
# הרגילה למטה, בכוונה - כדי שלא יהיה סיכוי "לשכוח" לחסום שליחה באחד הענפים
def _describe_paused_incoming(bot_config, caller_phone, message_type, info):
    if message_type == "text":
        return info or "", None

    if message_type == "reaction":
        reaction_info = info or {}
        emoji = reaction_info.get("emoji") or ""
        body = "[הסירה תגובת אימוג'י]" if not emoji else f"[תגובת אימוג'י: {emoji}]"
        return body, None

    if message_type not in ("document", "image", "video", "audio", "sticker"):
        return f"[הודעה לא-טקסטואלית: {message_type}]", None

    media_info = info or {}
    attachment_url = None
    try:
        file_bytes, mime_type = whatsapp_bot.download_media(bot_config, media_info.get("media_id"))
    except Exception as exc:
        print(f"[WhatsApp customer webhook] paused {message_type} download failed: {exc}", flush=True)
        file_bytes, mime_type = None, None

    if file_bytes:
        if message_type == "document":
            attachment_url = _save_incoming_document(
                caller_phone, media_info.get("filename") or "מסמך", file_bytes
            )
        else:
            extension = _guess_media_extension(mime_type or media_info.get("mime_type")) or ""
            attachment_url = _save_incoming_document(caller_phone, f"{message_type}{extension}", file_bytes)

    if message_type == "document":
        return f"[קובץ: {media_info.get('filename') or 'מסמך'}]", attachment_url
    if message_type in ("image", "video"):
        label = "תמונה" if message_type == "image" else "סרטון"
        body = f"[{label}]"
        if media_info.get("caption"):
            body += f" {media_info['caption']}"
        return body, attachment_url
    if message_type == "audio":
        transcript = ""
        if file_bytes:
            try:
                transcript = llm_client.transcribe_audio(file_bytes, mime_type or media_info.get("mime_type")) or ""
            except Exception as exc:
                print(f"[WhatsApp customer webhook] paused audio transcribe failed: {exc}", flush=True)
        return (f"[הודעה קולית] {transcript}" if transcript else "[הודעה קולית - תמלול נכשל]"), attachment_url
    if message_type == "sticker":
        description = ""
        if file_bytes:
            try:
                description = llm_client.describe_sticker(file_bytes, mime_type or media_info.get("mime_type")) or ""
            except Exception as exc:
                print(f"[WhatsApp customer webhook] paused sticker describe failed: {exc}", flush=True)
        return (f"[סטיקר: {description}]" if description else "[סטיקר]"), attachment_url
    return f"[הודעה לא-טקסטואלית: {message_type}]", attachment_url


# בקשת הסרה מרשימות תפוצה - מזוהה ישירות (לא דרך ה-LLM) כדי שתמיד תעבוד באופן עקבי,
# בלי תלות בהבנת המודל. בכוונה התאמה מדויקת (אחרי הסרת פיסוק/רווחים) ולא "מכילה" - כדי לא
# לתפוס בטעות הודעה אמיתית שרק מזכירה את המילה בהקשר אחר
_OPT_OUT_PHRASES = {"הסר", "הסירי", "הסירי אותי", "להסיר", "stop", "unsubscribe"}
# 3/12/2026: "היי לא רלוונטי, בבקשה הסר" לא נתפס כי רק הודעה שכולה "הסר" נחשבה. עכשיו גם הודעה קצרה
# (עד 8 מילים) שאחת המילים בה היא מילת הסרה - הודעה ארוכה שרק מזכירה את המילה עדיין לא נתפסת
_OPT_OUT_WORDS = {"הסר", "הסירי", "הסירו", "תסירי", "תסירו", "להסיר", "הסרה", "stop", "unsubscribe"}
_OPT_OUT_MAX_WORDS = 8


def _is_opt_out_message(text):
    normalized = re.sub(r"[^\w\s]", " ", (text or ""), flags=re.UNICODE).casefold()
    words = normalized.split()
    if " ".join(words) in _OPT_OUT_PHRASES:
        return True
    return 0 < len(words) <= _OPT_OUT_MAX_WORDS and any(word in _OPT_OUT_WORDS for word in words)

# טוקן להפעלת סנכרון Arbox דרך HTTP (למשל משירות cron חיצוני, בסביבות אירוח בלי background thread/Scheduled Tasks)
ARBOX_SYNC_TOKEN_FILE = secret(".arbox_sync_token")


def load_arbox_sync_token():
    if not ARBOX_SYNC_TOKEN_FILE.exists():
        return None
    token = ARBOX_SYNC_TOKEN_FILE.read_text().strip()
    return token or None


# טוקן להפעלת ה-poller של מנוע האוטומציות (atlas/automations/engine.py) - אותו דפוס בדיוק
# כמו arbox-sync: אין thread רקע בפרודקשן, אז cron חיצוני (GitHub Actions) קורא לזה תדיר
AUTOMATIONS_RUN_TOKEN_FILE = secret(".automations_run_token")


def load_automations_run_token():
    if not AUTOMATIONS_RUN_TOKEN_FILE.exists():
        return None
    token = AUTOMATIONS_RUN_TOKEN_FILE.read_text().strip()
    return token or None


# טוקן להגנה על נקודת הקליטה מ-webhooks של Arbox (ראו arbox_webhook) - ל-Arbox עצמה אין
# שום מנגנון חתימה/אימות (ראו הממצא ב-/tasks/arbox-webhook-catch), אז ההגנה היחידה היא
# טוקן סודי בכתובת ה-URL, אותו דפוס בדיוק כמו arbox-sync/automations-run
ARBOX_WEBHOOK_TOKEN_FILE = secret(".arbox_webhook_token")


def load_arbox_webhook_token():
    if not ARBOX_WEBHOOK_TOKEN_FILE.exists():
        return None
    token = ARBOX_WEBHOOK_TOKEN_FILE.read_text().strip()
    return token or None


# מפעילה סנכרון Arbox דרך HTTP, מאובטחת בטוקן סודי (לא session/login) - מיועדת לשירות
# cron חיצוני שקורא לכתובת הזו על בסיס קבוע, בסביבות אירוח בלי background thread משלנו
@bp.route("/arbox-sync")
def trigger_arbox_sync():
    expected_token = load_arbox_sync_token()
    provided_token = request.args.get("token", "")
    if not expected_token or not secrets.compare_digest(provided_token, expected_token):
        abort(403)

    result = sync_arbox_clients(db_context.get_repos())
    return jsonify(result)


# מפעילה את ה-poller של מנוע האוטומציות (ביצוע פעולות מושהות שהגיע זמנן) - אותה הגנת
# טוקן בדיוק כמו arbox-sync
@bp.route("/automations-run")
def trigger_automations_run():
    expected_token = load_automations_run_token()
    provided_token = request.args.get("token", "")
    if not expected_token or not secrets.compare_digest(provided_token, expected_token):
        abort(403)

    result = automation_engine.process_due_actions(db_context.get_repos())
    return jsonify(result)


# טוקן נפרד (לא automations_run/arbox_sync - לא רוצים שאותו טוקן ששרת cron חיצוני מחזיק
# יוכל גם לשנות הגדרות) להפעלה/כיבוי אוטומציה בודדת מרחוק - נקודת קצה ממוקדת בכוונה (לא
# "הרץ כל פקודה"), כדי לאפשר תחזוקה בלי תלות בסשן דפדפן מחובר (ראו השיחה עם אפרת)
AUTOMATION_ADMIN_TOKEN_FILE = secret(".automation_admin_token")


def load_automation_admin_token():
    if not AUTOMATION_ADMIN_TOKEN_FILE.exists():
        return None
    token = AUTOMATION_ADMIN_TOKEN_FILE.read_text().strip()
    return token or None


# מהפכת enabled (פעיל/כבוי) לאוטומציה בודדת - אותה פעולה בדיוק כמו המתג בממשק הניהול
# (ראו atlas/web/blueprints/automations.py, toggle_enabled), רק נגישה דרך HTTP+טוקן
@bp.route("/automation-toggle/<int:automation_id>", methods=["POST"])
def trigger_automation_toggle(automation_id):
    expected_token = load_automation_admin_token()
    provided_token = request.args.get("token", "")
    if not expected_token or not secrets.compare_digest(provided_token, expected_token):
        abort(403)

    repos = db_context.get_repos()
    automation = repos.automations.get_by_id(automation_id)
    if not automation:
        return jsonify({"status": "not_found"}), 404

    repos.automations.toggle_enabled(automation_id)
    updated = repos.automations.get_by_id(automation_id)
    return jsonify({"status": "ok", "automation_id": automation_id, "enabled": bool(updated["enabled"])})


# כמו trigger_arbox_sync, אבל מקבלת את רשימת משתמשי Arbox כבר-מוכנה ב-body (POST),
# בלי לגשת בעצמה ל-Arbox. מיועדת לסביבות אירוח שחוסמות גישה יוצאת לדומיין של Arbox -
# GitHub Actions (או כל מקום עם גישה פתוחה) מושך מ-Arbox ודוחף לכאן
@bp.route("/arbox-sync-data", methods=["POST"])
def receive_arbox_sync_data():
    expected_token = load_arbox_sync_token()
    provided_token = request.args.get("token", "")
    if not expected_token or not secrets.compare_digest(provided_token, expected_token):
        abort(403)

    payload = request.get_json(silent=True) or {}
    if not isinstance(payload.get("users"), list):
        abort(400)
    return jsonify(apply_arbox_sync_payload(db_context.get_repos(), payload))


# מעדכנת את המסד מנתוני Arbox שכבר נמשכו (משתמשים, מנויים, לוח שיעורים, ביקורים, אנשי קשר). נקראת
# מנקודת הקצה למעלה (דחיפה מבחוץ), וגם ישירות מ-arbox_push_sync.py כשהוא רץ על אותו שרת כמו המסד - כך
# העבודה הכבדה (עד דקה) לא תופסת תהליך של האתר ולא מאטה את מי שמשתמשת בו באותו רגע
def apply_arbox_sync_payload(repos, payload):
    arbox_users = payload.get("users")
    if not isinstance(arbox_users, list):
        raise ValueError("users must be a list")

    arbox_memberships = payload.get("memberships")
    if not isinstance(arbox_memberships, list):
        arbox_memberships = None

    repos.arbox_member_cache.replace_all(arbox_users, arbox_memberships)

    schedule = payload.get("schedule")
    from_date = payload.get("schedule_from_date")
    to_date = payload.get("schedule_to_date")
    if isinstance(schedule, list) and from_date and to_date:
        repos.arbox_class_cache.replace_range(from_date, to_date, schedule)

    # ביקורים (bookingsReport, חלון נע אחורה) - לתוסף ה-Chrome (extension_api.py lookup),
    # "ביקורים אחרונים" לפי טלפון. אותו עיקרון בדיוק כמו schedule למעלה - שדות אופציונליים,
    # לא שוברים תאימות לאחור אם שולח ישן (לפני השדרוג הזה) לא מספק אותם
    bookings = payload.get("bookings")
    bookings_from_date = payload.get("bookings_from_date")
    bookings_to_date = payload.get("bookings_to_date")
    if isinstance(bookings, list) and bookings_from_date and bookings_to_date:
        repos.arbox_visit_cache.replace_range(bookings_from_date, bookings_to_date, bookings)
        # השולח מושך רק אתמול והיום (תקציב בקשות Arbox), אז ההיסטוריה נשמרת כאן ומתנקה אחרי 45 יום
        repos.arbox_visit_cache.prune_before(
            (datetime.date.today() - datetime.timedelta(days=VISIT_HISTORY_DAYS)).isoformat()
        )

    # משתמשי Arbox שאינם לקוחות (לידים/עובדות/אגרגטור) - לכרטיס איש הקשר בתוסף. אופציונלי כמו למעלה
    contacts = payload.get("contacts")
    if isinstance(contacts, list):
        repos.arbox_contact_cache.replace_all(contacts)

    result = apply_arbox_users_to_leads(repos, arbox_users)
    _alert_arbox_usage(repos)
    return result


VISIT_HISTORY_DAYS = 45


# התראת Web Push למנהלים (רק להם, לא לכל הצוות) כשמספר הבקשות ל-Arbox החודש עובר סף - כל סף
# פעם אחת בחודש. נבדק אחרי כל ריצת סנכרון, שהיא הצרכנית העיקרית של המכסה
def _alert_arbox_usage(repos):
    from atlas.core import roles
    from atlas.data.repositories.arbox_usage_repository import (
        ALERT_THRESHOLD, BRAKE_THRESHOLD, MONTHLY_LIMIT,
    )
    from atlas.services import time_utils, web_push

    try:
        month = time_utils.utc_now_to_israel(datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)).strftime("%Y-%m")
        used = repos.arbox_usage.month_total(month)
        threshold = next((t for t in (BRAKE_THRESHOLD, ALERT_THRESHOLD) if used >= t), None)
        if threshold is None or not repos.arbox_usage.claim_alert(month, threshold):
            return
        body = f"{used:,} מתוך {MONTHLY_LIMIT:,} בקשות החודש."
        if threshold == BRAKE_THRESHOLD:
            body += " הסנכרון ירד לפעמיים ביום עד סוף החודש."
        payload = {"title": "Arbox: מתקרבים למכסה", "body": body, "tag": "arbox-usage", "url": "/users/arbox-usage"}
        users = repos.users.get_all()
        admins = set(users[users["role"] == roles.ADMIN]["username"])
        for subscription in repos.push_subscriptions.get_all():
            if subscription["username"] in admins:
                web_push.send_to_subscription(subscription, payload)
    except Exception as exc:  # noqa: BLE001 - התראה לא מפילה את הסנכרון
        print(f"[arbox usage alert] failed: {exc}")


# מקבלת ליד חדש מ-Google Ads (Lead Form extension, webhook delivery). האימות הוא לפי
# google_key בתוך ה-JSON עצמו (ככה Google מגדירה את זה, לא header). מדפיסה את ה-payload
# הגולמי ללוג כדי שנוכל לוודא שהשדות באמת נשלפים נכון מול ליד-בדיקה אמיתי מגוגל
@bp.route("/google-leads-webhook", methods=["POST"])
def google_leads_webhook():
    payload = request.get_json(silent=True) or {}
    print(f"[Google leads webhook] raw payload: {payload}")

    expected_key = google_leads.load_webhook_key()
    provided_key = payload.get("google_key", "")
    if not expected_key or not secrets.compare_digest(provided_key, expected_key):
        abort(403)

    if payload.get("is_test"):
        return jsonify({"status": "test_received"})

    full_name, phone = google_leads.extract_lead_fields(payload)
    if not phone:
        print("[Google leads webhook] no phone found in payload, skipping lead creation")
        return jsonify({"status": "ignored", "reason": "no_phone"})

    repos = db_context.get_repos()
    statuses = repos.lead_statuses.get_names()
    lead = {
        "full_name": full_name or "ליד מגוגל",
        "phone": phone,
        "status": statuses[0] if statuses else "",
        "channel": "Google Ads" if "Google Ads" in CHANNELS else CHANNELS[0],
        "assigned_user": "",
        "notes": f"campaign: {payload.get('campaign_name', '')}".strip(),
    }
    lead_id = repos.leads.create(lead)
    return jsonify({"status": "created", "lead_id": lead_id})


# מקבלת ליד מטופס Elementor Pro (Actions After Submit > Webhook) בדף הנחיתה של האתר שלך.
# אימות בטוקן ב-query string (מוגדר בתוך כתובת ה-webhook עצמה בהגדרות הטופס).
# מדפיסה payload גולמי ללוג כדי שנוכל להתאים את שמות השדות לטופס האמיתי
@bp.route("/landing-page-lead", methods=["POST"])
def landing_page_lead():
    expected_token = landing_page_leads.load_token()
    provided_token = request.args.get("token", "")
    if not expected_token or not secrets.compare_digest(provided_token, expected_token):
        abort(403)

    data = request.get_json(silent=True) or request.form.to_dict() or {}
    print(f"[Landing page lead] raw payload: {data}", flush=True)
    # שומרים גם לקובץ debug מקומי - print() לא תמיד נראה מיד בלוג של WSGI (buffering),
    # קל יותר פשוט לקרוא את הקובץ הזה ישירות אחרי בדיקה
    secret(".last_landing_page_payload.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    full_name, phone, email, notes = landing_page_leads.extract_lead_fields(data)
    if not phone:
        print("[Landing page lead] no phone found in payload, skipping lead creation", flush=True)
        return jsonify({"status": "ignored", "reason": "no_phone"})

    repos = db_context.get_repos()
    statuses = repos.lead_statuses.get_names()
    combined_notes = f"{notes}\nאימייל: {email}".strip() if email else notes
    lead = {
        "full_name": full_name or "ליד מדף נחיתה",
        "phone": phone,
        "status": statuses[0] if statuses else "",
        "channel": "דף נחיתה" if "דף נחיתה" in CHANNELS else CHANNELS[0],
        "assigned_user": "",
        "notes": combined_notes,
    }
    lead_id = repos.leads.create(lead)
    # הודעה מיידית לליד מדף הנחיתה (כמו "ליד חדש שהתקבל" ב-Upgrade360) - רק אם יש אוטומציה פעילה כזו
    try:
        first_name = (full_name or "").strip().split(maxsplit=1)[0] if (full_name or "").strip() else ""
        automation_engine.fire_trigger(
            repos, "landing_page_lead", context={"first_name": first_name, "full_name": full_name or ""},
            phone=normalize_phone(phone), lead_id=lead_id,
        )
    except Exception as exc:
        print(f"[Landing page lead] automation failed: {exc}", flush=True)
    return jsonify({"status": "created", "lead_id": lead_id})


# מקבלת לידים מ-Meta (Facebook/Instagram Lead Ads). GET הוא ה-handshake לאימות ה-webhook
# מול Meta (חד-פעמי, כשמגדירים את הכתובת בפאנל שלהם). POST הוא ההתראה עצמה בכל ליד חדש -
# מכילה רק leadgen_id, אז צריך קריאה נוספת ל-Graph API כדי לקבל את הנתונים בפועל
@bp.route("/meta-leads-webhook", methods=["GET", "POST"])
def meta_leads_webhook():
    if request.method == "GET":
        mode = request.args.get("hub.mode")
        token = request.args.get("hub.verify_token", "")
        challenge = request.args.get("hub.challenge", "")
        expected_token = meta_leads.load_verify_token()
        if mode == "subscribe" and expected_token and secrets.compare_digest(token, expected_token):
            return challenge, 200
        abort(403)

    signature = request.headers.get("X-Hub-Signature-256", "")
    if not meta_leads.verify_signature(request.get_data(), signature):
        abort(403)

    payload = request.get_json(silent=True) or {}
    print(f"[Meta leads webhook] raw payload: {payload}", flush=True)
    secret(".last_meta_payload.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    repos = db_context.get_repos()
    statuses = repos.lead_statuses.get_names()
    created_count = 0
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            if change.get("field") != "leadgen":
                continue
            leadgen_id = (change.get("value") or {}).get("leadgen_id")
            if not leadgen_id:
                continue
            try:
                lead_data = meta_leads.fetch_lead_data(leadgen_id)
            except Exception as exc:
                print(f"[Meta leads webhook] failed to fetch lead {leadgen_id}: {exc}", flush=True)
                continue
            if not lead_data:
                continue

            full_name, phone, email, extra_answers = meta_leads.extract_lead_fields(lead_data)
            if not phone:
                continue

            lead = {
                "full_name": full_name or "ליד ממטא",
                "phone": phone,
                "status": statuses[0] if statuses else "",
                "channel": "פייסבוק" if "פייסבוק" in CHANNELS else CHANNELS[0],
                "assigned_user": "",
                "notes": meta_leads.build_notes(email, extra_answers),
            }
            repos.leads.create(lead)
            created_count += 1

    return jsonify({"status": "ok", "created": created_count})


# מפעילה משיכה יזומה של לידים חדשים ממטא (חלופה ל-webhook בזמן אמת, שלא סיפק לנו נתונים
# בפועל למרות שההגדרות תקינות) - מוגנת בטוקן, מיועדת להפעלה תקופתית (למשל כל 5 דקות
# דרך GitHub Actions, בדיוק כמו trigger_arbox_sync)
@bp.route("/meta-leads-poll")
def meta_leads_poll():
    expected_token = meta_leads.load_poll_token()
    provided_token = request.args.get("token", "")
    if not expected_token or not secrets.compare_digest(provided_token, expected_token):
        abort(403)

    result = meta_leads.poll_new_leads(db_context.get_repos(), CHANNELS)
    # כשל אמיתי (טוקן חסר/פג, שגיאת Graph) מחזיר 502, כדי שהריצה ב-GitHub Actions תיראה אדומה ולא "הצליחה"
    return jsonify(result), (200 if result["ok"] else 502)


# מקבלת הודעות וואטסאפ נכנסות מהבוט הפנימי (CRM WhaApp Bot). כמו ה-webhook של מטא לידים:
# GET הוא ה-handshake, POST היא ההודעה עצמה. עונה רק למספרים ברשימת המורשים (בעל העסק) -
# זה כלי פנימי לשאילת נתונים, לא בוט ללקוחות
@bp.route("/whatsapp-webhook", methods=["GET", "POST"])
def whatsapp_webhook():
    bot_config = whatsapp_bot.ADMIN_BOT

    if request.method == "GET":
        mode = request.args.get("hub.mode")
        token = request.args.get("hub.verify_token", "")
        challenge = request.args.get("hub.challenge", "")
        expected_token = whatsapp_bot.load_verify_token(bot_config)
        if mode == "subscribe" and expected_token and secrets.compare_digest(token, expected_token):
            return challenge, 200
        abort(403)

    signature = request.headers.get("X-Hub-Signature-256", "")
    if not whatsapp_bot.verify_signature(bot_config, request.get_data(), signature):
        abort(403)

    payload = request.get_json(silent=True) or {}
    print(f"[WhatsApp webhook] raw payload: {payload}", flush=True)
    secret(".last_whatsapp_payload.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    from_number, message_id, message_type, text = whatsapp_bot.extract_incoming_event(payload)
    if not from_number:
        return jsonify({"status": "ignored"})

    repos = db_context.get_repos()

    # מטא שולחת שוב את אותה הודעה אם התגובה שלנו לא הגיעה מהר מספיק - בלי הבדיקה הזו
    # היינו עלולים לענות פעמיים (ובעתיד, לקבוע תור פעמיים) לאותה הודעה בדיוק
    if message_id and repos.whatsapp_state.has_processed(message_id):
        print(f"[WhatsApp webhook] duplicate delivery ignored: {message_id}", flush=True)
        return jsonify({"status": "ignored", "reason": "duplicate"})

    allowed_numbers = whatsapp_bot.load_allowed_numbers()
    if from_number not in allowed_numbers:
        print(f"[WhatsApp webhook] ignoring message from unauthorized number: {from_number}", flush=True)
        return jsonify({"status": "ignored", "reason": "unauthorized"})

    if message_id:
        repos.whatsapp_state.mark_processed(message_id)

    if message_type != "text":
        print(f"[WhatsApp webhook] non-text message ignored ({message_type})", flush=True)
        whatsapp_bot.send_text_message(
            bot_config, from_number, "אני יכול לקרוא כרגע רק הודעות טקסט - אפשר לכתוב לי? 🙏"
        )
        return jsonify({"status": "ignored", "reason": "non_text"})

    statuses = repos.lead_statuses.get_names()
    try:
        reply_text = crm_assistant.answer_question(repos, statuses, from_number, text)
    except Exception as exc:
        print(f"[WhatsApp webhook] assistant failed: {exc}", flush=True)
        reply_text = "אירעה שגיאה בעיבוד הבקשה, נסה שוב מאוחר יותר."

    whatsapp_bot.send_text_message(bot_config, from_number, reply_text)
    return jsonify({"status": "ok"})


# מקבלת הודעות וואטסאפ נכנסות מבוט הלקוחות (מספר נפרד, אפליקציית מטא נפרדת) - כמו
# whatsapp_webhook, אבל בלי רשימת מורשים (זה בוט פונה-לקוחות, לא כלי פנימי)
@bp.route("/whatsapp-customer-webhook", methods=["GET", "POST"])
def whatsapp_customer_webhook():
    bot_config = whatsapp_bot.CUSTOMER_BOT

    if request.method == "GET":
        mode = request.args.get("hub.mode")
        token = request.args.get("hub.verify_token", "")
        challenge = request.args.get("hub.challenge", "")
        expected_token = whatsapp_bot.load_verify_token(bot_config)
        if mode == "subscribe" and expected_token and secrets.compare_digest(token, expected_token):
            return challenge, 200
        abort(403)

    signature = request.headers.get("X-Hub-Signature-256", "")
    if not whatsapp_bot.verify_signature(bot_config, request.get_data(), signature):
        abort(403)

    payload = request.get_json(silent=True) or {}
    print(f"[WhatsApp customer webhook] raw payload: {payload}", flush=True)
    secret(".last_whatsapp_customer_payload.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # עדכוני סטטוס משלוח (sent/delivered/read/failed) - אותו payload type כמו הודעות נכנסות
    # (ראו extract_status_updates), אז נבדקים קודם ומטופלים בנפרד; לא אמורים להופיע באותו
    # payload יחד עם messages בפועל (מאומת), אבל גם אם כן - אין נזק לטפל בשניהם
    status_updates = whatsapp_bot.extract_status_updates(payload)
    if status_updates:
        repos = db_context.get_repos()
        for update in status_updates:
            repos.customer_bot_messages.update_delivery_status(update["wamid"], update["status"])
            repos.automations.update_delivery_status(update["wamid"], update["status"])
            if update["status"] == "failed" and update["error_detail"]:
                print(
                    f"[WhatsApp customer webhook] משלוח נכשל (wamid={update['wamid']}): "
                    f"{update['error_detail']}", flush=True,
                )

    from_number, message_id, message_type, text = whatsapp_bot.extract_incoming_event(payload)
    if not from_number:
        return jsonify({"status": "ok" if status_updates else "ignored"})

    # לא בהכרח config.phone_number_id - כמה מספרים יכולים להיות מחוברים לאותה
    # אפליקציה/WABA, וצריך לענות מאותו מספר שהלקוח כתב אליו
    reply_phone_number_id = whatsapp_bot.extract_metadata_phone_number_id(payload) or bot_config.phone_number_id

    repos = db_context.get_repos()

    if message_id and repos.whatsapp_state.has_processed(message_id):
        print(f"[WhatsApp customer webhook] duplicate delivery ignored: {message_id}", flush=True)
        return jsonify({"status": "ignored", "reason": "duplicate"})
    if message_id:
        repos.whatsapp_state.mark_processed(message_id)

    caller_phone = normalize_phone(from_number)
    try:
        repos.customer_bot_messages.save_profile_name(caller_phone, whatsapp_bot.extract_sender_profile_name(payload))
    except Exception as exc:
        print(f"[WhatsApp customer webhook] saving profile name failed: {exc}", flush=True)
    # נשמרים עם כל הודעה נכנסת: ה-wamid שלה (כדי שאפשר יהיה להשיב לה בציטוט מהממשק), ואם הלקוחה
    # ציטטה הודעה קודמת ("השב" בוואטסאפ) - לאיזו הודעה בשיחה
    incoming_meta = {
        "wamid": message_id or None,
        "reply_to_id": repos.customer_bot_messages.find_id_by_wamid(
            caller_phone, whatsapp_bot.extract_context_message_id(payload)
        ),
    }

    # בוט מושהה לשיחה הזו (נציגה כותבת ישירות, ראו bot_conversations.toggle_bot_pause) -
    # עדיין מתעדים ביומן (כולל מדיה/תמלול, ראו _describe_paused_incoming) אבל לא שולחים
    # שום דבר ולא מפעילים כלים - נתיב מבודד לגמרי מהזרימה הרגילה למטה
    if repos.customer_bot_messages.is_bot_paused(caller_phone):
        log_body, attachment_url = _describe_paused_incoming(bot_config, caller_phone, message_type, text)
        repos.customer_bot_messages.log(
            caller_phone, "in", log_body, reply_phone_number_id, attachment_url=attachment_url, **incoming_meta
        )
        # גם כשנציגה מטפלת בשיחה, "הסר" מכניס לרשימת ההחרגה (בלי הודעת אישור - הנציגה עונה בעצמה)
        if message_type == "text" and _is_opt_out_message(text):
            repos.automations.add_to_global_blacklist(
                caller_phone, full_name=whatsapp_bot.extract_sender_profile_name(payload)
            )
        return jsonify({"status": "ignored", "reason": "bot_paused"})

    # מסמך שהתקבל (למשל קורות חיים בתגובה לפנייה בנושא משרה) - מתקבל ונשמר בנפרד
    # מההודעות הלא-טקסטואליות הכלליות למטה, כי כאן יש התנהגות ייעודית: לשמור את
    # הקובץ, להודיע לבעלים, ולהשיב ללקוחה בחום (ולא "אני יודע לקרוא רק טקסט")
    if message_type == "document":
        document_info = text or {}
        sender_name = whatsapp_bot.extract_sender_profile_name(payload)
        attachment_url = None
        try:
            file_bytes, _mime_type = whatsapp_bot.download_media(bot_config, document_info.get("media_id"))
            if file_bytes:
                attachment_url = _save_incoming_document(
                    caller_phone, document_info.get("filename") or "מסמך", file_bytes
                )
        except Exception as exc:
            print(f"[WhatsApp customer webhook] document download failed: {exc}", flush=True)

        repos.customer_bot_messages.log(
            caller_phone,
            "in",
            f"[קובץ: {document_info.get('filename') or 'מסמך'}]",
            reply_phone_number_id,
            attachment_url=attachment_url, **incoming_meta,
        )

        thank_you_text = "תודה רבה! קיבלתי את הקובץ ואחזור אלייך עם כל הפרטים בהקדם 🙏"
        thank_you_response = whatsapp_bot.send_text_message(
            bot_config, from_number, thank_you_text, phone_number_id=reply_phone_number_id
        )
        repos.customer_bot_messages.log(
            caller_phone, "out", thank_you_text, reply_phone_number_id,
            wamid=whatsapp_bot.extract_wamid(thank_you_response),
        )

        # הודעת תבנית (template) - בניגוד לטקסט חופשי, מגיעה גם אם לא כתבת לבוט הפנימי
        # ב-24 השעות האחרונות (ראו CV_NOTIFICATION_TEMPLATE_NAME). נופלת חזרה לטקסט חופשי
        # רק אם שליחת התבנית נכשלת (למשל לפני שאושרה ב-WhatsApp Manager) - עדיף ניסיון
        # שעלול להיחסם על פני ויתור מוחלט
        try:
            whatsapp_bot.send_template_message(
                whatsapp_bot.ADMIN_BOT,
                OWNER_WHATSAPP_NUMBER,
                CV_NOTIFICATION_TEMPLATE_NAME,
                "he",
                body_params=[sender_name or caller_phone, caller_phone],
            )
        except Exception as exc:
            print(f"[WhatsApp customer webhook] owner template notification failed: {exc}", flush=True)
            owner_notification = (
                f"📄 התקבלו קורות חיים מ-{sender_name or caller_phone} ({caller_phone}).\n"
                f"אפשר לצפות בשיחה בעמוד שיחות בוט הלקוחות."
            )
            try:
                whatsapp_bot.send_text_message(whatsapp_bot.ADMIN_BOT, OWNER_WHATSAPP_NUMBER, owner_notification)
            except Exception as exc2:
                print(f"[WhatsApp customer webhook] owner fallback notification failed: {exc2}", flush=True)

        return jsonify({"status": "ok", "reason": "document_received"})

    # תמונה/וידאו - נשמרים (לצפייה בעמוד שיחות בוט הלקוחות) ומעבירים לבעלים, כי
    # בניגוד לטקסט הבוט לא "רואה" את התוכן ולא יכול להגיב עליו בעצמו
    if message_type in ("image", "video"):
        media_info = text or {}
        sender_name = whatsapp_bot.extract_sender_profile_name(payload)
        kind_label = "תמונה" if message_type == "image" else "סרטון"
        attachment_url = None
        try:
            file_bytes, mime_type = whatsapp_bot.download_media(bot_config, media_info.get("media_id"))
            if file_bytes:
                extension = _guess_media_extension(mime_type or media_info.get("mime_type"))
                attachment_url = _save_incoming_document(
                    caller_phone, f"{message_type}{extension}", file_bytes
                )
        except Exception as exc:
            print(f"[WhatsApp customer webhook] {message_type} download failed: {exc}", flush=True)

        log_body = f"[{kind_label}]"
        if media_info.get("caption"):
            log_body += f" {media_info['caption']}"
        repos.customer_bot_messages.log(
            caller_phone, "in", log_body, reply_phone_number_id, attachment_url=attachment_url, **incoming_meta
        )

        thank_you_text = f"תודה! קיבלתי את ה{kind_label}, אעביר את זה הלאה ונחזור אלייך בהקדם 🙏"
        thank_you_response = whatsapp_bot.send_text_message(
            bot_config, from_number, thank_you_text, phone_number_id=reply_phone_number_id
        )
        repos.customer_bot_messages.log(
            caller_phone, "out", thank_you_text, reply_phone_number_id,
            wamid=whatsapp_bot.extract_wamid(thank_you_response),
        )

        alert_text = f"התקבל/ה {kind_label} מ-{sender_name or caller_phone} ({caller_phone}) - אפשר לצפות בעמוד שיחות בוט הלקוחות."
        try:
            whatsapp_bot.send_template_message(
                whatsapp_bot.ADMIN_BOT, OWNER_WHATSAPP_NUMBER, OWNER_ALERT_TEMPLATE_NAME, "he",
                body_params=[alert_text],
            )
        except Exception as exc:
            print(f"[WhatsApp customer webhook] owner {message_type} template alert failed: {exc}", flush=True)
            try:
                whatsapp_bot.send_text_message(whatsapp_bot.ADMIN_BOT, OWNER_WHATSAPP_NUMBER, f"📎 {alert_text}")
            except Exception as exc2:
                print(f"[WhatsApp customer webhook] owner {message_type} fallback alert failed: {exc2}", flush=True)

        return jsonify({"status": "ok", "reason": f"{message_type}_received"})

    # הודעה קולית - מורדת ונשמרת (להאזנה בעמוד שיחות בוט הלקוחות) ומתומללת (Gemini תומך
    # באודיו ישירות, ראו llm_client.transcribe_audio) - אם התמלול הצליח, ממשיכים בדיוק
    # כמו הודעת טקסט רגילה (אותו בדיקת-הסרה, אותו customer_assistant) כדי שהבוט יוכל
    # להבין ולהשיב גם להודעות קוליות, לא רק הבעלים שתאזין. incoming_attachment_url
    # מועבר הלאה לרישום ה"in" המשותף למטה כדי שגם שם יהיה קישור להאזנה
    incoming_attachment_url = None
    if message_type == "audio":
        audio_info = text or {}
        transcript = ""
        try:
            file_bytes, mime_type = whatsapp_bot.download_media(bot_config, audio_info.get("media_id"))
            if file_bytes:
                extension = _guess_media_extension(mime_type or audio_info.get("mime_type")) or ".ogg"
                incoming_attachment_url = _save_incoming_document(caller_phone, f"audio{extension}", file_bytes)
                transcript = llm_client.transcribe_audio(file_bytes, mime_type or audio_info.get("mime_type")) or ""
        except Exception as exc:
            print(f"[WhatsApp customer webhook] audio download/transcribe failed: {exc}", flush=True)

        if not transcript:
            repos.customer_bot_messages.log(
                caller_phone, "in", "[הודעה קולית - תמלול נכשל]", reply_phone_number_id,
                attachment_url=incoming_attachment_url, **incoming_meta,
            )
            fallback_text = "לא הצלחתי להבין את ההודעה הקולית - אפשר לכתוב לי? 🙏"
            fallback_response = whatsapp_bot.send_text_message(
                bot_config, from_number, fallback_text, phone_number_id=reply_phone_number_id
            )
            repos.customer_bot_messages.log(
                caller_phone, "out", fallback_text, reply_phone_number_id,
                wamid=whatsapp_bot.extract_wamid(fallback_response),
            )
            return jsonify({"status": "ok", "reason": "audio_transcribe_failed"})

        text = transcript
        message_type = "text"

    # סטיקר - מתואר ע"י Gemini (תומך בתמונות, וסטיקר הוא קובץ תמונה) ומוזן לבוט כהקשר,
    # לא כאילו הלקוחה הקלידה אותו - "[קיבלת סטיקר: ...]" כדי שיבין שזו תגובה ויזואלית,
    # לא טקסט מהלקוחה עצמה, ויוכל להגיב בהתאם (או בלי להגיב בהרחבה, לפי שיקול דעתו).
    # אם התיאור נכשל - נופלים בחזרה להתנהגות הרגילה (ה"אני יכול לקרוא רק טקסט" הכללי
    # למטה), כי בניגוד להודעה קולית, סטיקר לא-מתואר הוא לא חסימה אמיתית לתקשורת
    if message_type == "sticker":
        sticker_info = text or {}
        description = ""
        try:
            file_bytes, mime_type = whatsapp_bot.download_media(bot_config, sticker_info.get("media_id"))
            if file_bytes:
                extension = _guess_media_extension(mime_type or sticker_info.get("mime_type")) or ".webp"
                incoming_attachment_url = _save_incoming_document(caller_phone, f"sticker{extension}", file_bytes)
                description = llm_client.describe_sticker(file_bytes, mime_type or sticker_info.get("mime_type")) or ""
        except Exception as exc:
            print(f"[WhatsApp customer webhook] sticker download/describe failed: {exc}", flush=True)

        if description:
            text = f"[הלקוחה שלחה סטיקר: {description}]"
            message_type = "text"

    if message_type != "text":
        # תגובת אימוג'י (❤️/👍 וכו' על הודעה קודמת) - לא "הודעה" שדורשת מענה, רק מתעדים
        # לנראות בשיחה (כמו בוואטסאפ עצמו) ולא שולחים את הפולבק "אני לא קולטת טקסט". emoji
        # ריק פירושו שהלקוחה הסירה תגובה קודמת (לא הוסיפה אחת חדשה) - מאומת מול פורמט מטא
        if message_type == "reaction":
            reaction_info = text or {}
            emoji = reaction_info.get("emoji") or ""
            reaction_body = "[הסירה תגובת אימוג'י]" if not emoji else f"[תגובת אימוג'י: {emoji}]"
            repos.customer_bot_messages.log(caller_phone, "in", reaction_body, reply_phone_number_id, **incoming_meta)
            return jsonify({"status": "ignored", "reason": "reaction"})

        fallback_text = "אני יכול לקרוא כרגע רק הודעות טקסט - אפשר לכתוב לי? 🙏"
        repos.customer_bot_messages.log(
            caller_phone, "in", f"[הודעה לא-טקסטואלית: {message_type}]", reply_phone_number_id,
            attachment_url=incoming_attachment_url, **incoming_meta,
        )
        fallback_response = whatsapp_bot.send_text_message(
            bot_config, from_number, fallback_text, phone_number_id=reply_phone_number_id
        )
        repos.customer_bot_messages.log(
            caller_phone, "out", fallback_text, reply_phone_number_id,
            wamid=whatsapp_bot.extract_wamid(fallback_response),
        )
        return jsonify({"status": "ignored", "reason": "non_text"})

    sender_name = whatsapp_bot.extract_sender_profile_name(payload)

    # בקשת הסרה ("הסר" וכו', ראו _is_opt_out_message) - מטופלת כאן ישירות, לפני ה-LLM,
    # ומוסיפה לבלאקליסט הגלובלי (נבדק בכל שליחה מתוזמנת - ראו process_scheduled_automations
    # ב-engine.py) כדי שתפסיק לקבל הודעות תפוצה/שיווק באמת, לא רק הבטחה בטקסט ההודעה
    if _is_opt_out_message(text):
        repos.customer_bot_messages.log(
            caller_phone, "in", text, reply_phone_number_id, attachment_url=incoming_attachment_url, **incoming_meta
        )
        repos.automations.add_to_global_blacklist(caller_phone, full_name=sender_name)
        confirm_text = "בוצע - לא תקבלי יותר הודעות תפוצה/שיווק מאיתנו. אם תרצי לחזור בעתיד, פשוט תכתבי לנו 💛"
        confirm_response = whatsapp_bot.send_text_message(
            bot_config, from_number, confirm_text, phone_number_id=reply_phone_number_id
        )
        repos.customer_bot_messages.log(
            caller_phone, "out", confirm_text, reply_phone_number_id,
            wamid=whatsapp_bot.extract_wamid(confirm_response),
        )
        return jsonify({"status": "ok", "reason": "opted_out"})

    repos.customer_bot_messages.log(
        caller_phone, "in", text, reply_phone_number_id, attachment_url=incoming_attachment_url, **incoming_meta
    )
    try:
        reply_text = customer_assistant.answer_question(repos, caller_phone, text, sender_name=sender_name)
    except Exception as exc:
        print(f"[WhatsApp customer webhook] assistant failed: {exc}", flush=True)
        reply_text = "אירעה שגיאה בעיבוד הבקשה, נסה שוב מאוחר יותר."

    reply_response = whatsapp_bot.send_text_message(
        bot_config, from_number, reply_text, phone_number_id=reply_phone_number_id
    )
    repos.customer_bot_messages.log(
        caller_phone, "out", reply_text, reply_phone_number_id,
        wamid=whatsapp_bot.extract_wamid(reply_response),
    )

    # התראה לבעלים על כל שאלה ותשובה בצ'אט (לבקשתה - כדי לעקוב אחרי הבוט ולטייב את
    # התשובות שלו) - הודעת תבנית, לא טקסט חופשי, כי לא תמיד כתבה לבוט הפנימי ב-24
    # השעות האחרונות (ראו שגיאת re-engagement 131047). שורה אחת בלי \n, כמו שאר
    # השימושים ב-OWNER_ALERT_TEMPLATE_NAME, כי טמפלטים לא תומכים במעבר שורה בפרמטר
    owner_qa_text = (
        f"{sender_name or caller_phone} ({caller_phone}) | שאלה: {text} | תשובת הבוט: {reply_text}"
    ).replace("\n", " ")[:900]
    try:
        whatsapp_bot.send_template_message(
            whatsapp_bot.ADMIN_BOT, OWNER_WHATSAPP_NUMBER, OWNER_ALERT_TEMPLATE_NAME, "he",
            body_params=[owner_qa_text],
        )
    except Exception as exc:
        print(f"[WhatsApp customer webhook] owner QA notification failed: {exc}", flush=True)

    return jsonify({"status": "ok"})


# כלי אבחון זמני - לוכד את הפיילואד האמיתי של webhook מ-Arbox (ראו ממשק הניהול של Arbox,
# אינטגרציות → Webhooks - לא מתועד ב-API הציבורי) כדי לתכנן נכון את הנקודת קצה האמיתית
# לפני שבונים אותה. לא מבצע שום פעולה חוץ משמירת הפיילואד - בטוח להפעיל בלי טוקן
@bp.route("/arbox-webhook-catch", methods=["POST", "GET"])
def arbox_webhook_catch():
    payload = request.get_json(silent=True)
    if payload is None:
        payload = {"_raw_body": request.get_data(as_text=True), "_args": dict(request.args)}
    capture = {"headers": dict(request.headers), "args": dict(request.args), "body": payload}
    print(f"[Arbox webhook catch] {capture}", flush=True)
    secret(".last_arbox_webhook_payload.json").write_text(
        json.dumps(capture, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return jsonify({"status": "ok"})


# כל סוג אירוע מ-Arbox מגיע עם פורמט תאריכים שונה משלו (לדוגמה trial_class: DD/MM/YYYY
# בשדה "date"; membership_hold: YYYY-MM-DD ב-start_date/end_date - מאומת מול payloads
# אמיתיים שנתפסו) - אין פה שום דבר אחיד לנחש, אז כל אירוע מקבל המרה ייעודית לפי הצורך
# בפועל של ההודעה שלו, לא המרה גורפת לכל שדה שנגמר ב-"_date" (זה היה שובר את trial_class)
def _enrich_arbox_webhook_context(event_name, payload):
    context = dict(payload)
    if event_name == "membership_hold":
        for field in ("start_date", "end_date"):
            try:
                context[field] = datetime.datetime.strptime(payload.get(field, ""), "%Y-%m-%d").strftime("%d-%m-%Y")
            except (ValueError, TypeError):
                pass
    elif event_name in ("purchase", "credit_refusal"):
        # אין שדה first_name נפרד ב-payload (רק "name" מלא) - מאומת מול payload אמיתי לשניהם
        full_name = (payload.get("name") or "").strip()
        context["first_name"] = full_name.split(maxsplit=1)[0] if full_name else ""
    # שמות אחידים לכל אירוע (גם לאירועים שעוד לא ראינו להם payload אמיתי) - כדי שתבניות יוכלו להשתמש
    # ב-{first_name}/{class_name}/{date}/{time}/{location}/{membership}/{end_date} בלי לדעת את שמות השדות של Arbox
    aliases = {
        "first_name": ("first_name",),
        "class_name": ("class_name", "event_name", "session_name"),
        "location": ("location", "location_name"),
        "membership": ("membership_type", "membership_type_name"),
        "end_date": ("end_date", "end"),
        "coach": ("coach", "staff_member", "coach_name"),
        "previous_coach": ("previous_coach", "old_coach", "prev_coach", "original_coach", "replaced_coach"),
        "meeting": ("meeting", "session_name", "appointment_name", "service_name", "event_name"),
    }
    for target, sources in aliases.items():
        if not context.get(target):
            context[target] = next((payload.get(key) for key in sources if payload.get(key)), "") or ""
    if not context.get("first_name"):
        full_name = (payload.get("name") or payload.get("full_name") or "").strip()
        context["first_name"] = full_name.split(maxsplit=1)[0] if full_name else ""
    return context


# נקודת קליטה אמיתית ל-webhooks מ-Arbox - גנרית לכל סוגי האירועים (purchase, trial_class,
# cancelled_membership וכו', ראו ממשק האינטגרציות של Arbox). event_name מגיע מה-URL עצמו
# (לא מה-payload - הוא לא מזהה את סוג האירוע בתוכו, ראו ממצאי הלכידה), כי כל webhook
# שנרשם ב-Arbox מצביע לכתובת ייחודית אצלנו. ממפה ישירות ל-trigger_type="arbox_<event_name>"
# דרך automation_engine.fire_trigger הקיים - בלי שום שינוי במנוע/במודל הנתונים
@bp.route("/arbox-webhook/<event_name>", methods=["POST"])
def arbox_webhook(event_name):
    expected_token = load_arbox_webhook_token()
    provided_token = request.args.get("token", "")
    if not expected_token or not secrets.compare_digest(provided_token, expected_token):
        abort(403)

    payload = request.get_json(silent=True) or {}
    # לוכדת את כל ה-payload האמיתי לקובץ ייעודי לכל event_name (לא רק trial_class, כמו
    # arbox-webhook-catch הישן) - עד שנבנה resolver ממשי, fire_trigger לא עושה כלום
    # (0 אוטומציות רשומות ל-trigger_type הזה) ובלי השמירה הזו המידע האמיתי פשוט אובד
    print(f"[Arbox webhook] {event_name}: {payload}", flush=True)
    try:
        secret(f".last_arbox_webhook_{event_name}_payload.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception as exc:
        print(f"[Arbox webhook] {event_name} payload save failed: {exc}", flush=True)

    repos = db_context.get_repos()

    # Arbox לא מבטיחה משלוח פעם-אחת-בלבד - דה-דופליקציה עם whatsapp_processed_messages
    # הקיים (מפתח סינתטי "arbox:<event>:<id>", לא wamid אמיתי - אותו מנגנון, שימוש חוזר)
    event_id = payload.get("id")
    dedup_key = f"arbox:{event_name}:{event_id}" if event_id else None
    if dedup_key and repos.whatsapp_state.has_processed(dedup_key):
        return jsonify({"status": "ignored", "reason": "duplicate"})
    if dedup_key:
        repos.whatsapp_state.mark_processed(dedup_key)

    phone = normalize_phone(payload.get("phone") or payload.get("client_phone") or "")
    if not phone:
        return jsonify({"status": "ignored", "reason": "no_phone"})

    context = _enrich_arbox_webhook_context(event_name, payload)
    try:
        automation_engine.fire_trigger(repos, f"arbox_{event_name}", context=context, phone=phone)
    except Exception as exc:
        print(f"[Arbox webhook] {event_name} automation failed: {exc}", flush=True)
    return jsonify({"status": "ok"})

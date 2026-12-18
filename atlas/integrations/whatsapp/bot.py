import hashlib
import hmac
import time
from dataclasses import dataclass
from pathlib import Path

import requests

from atlas.paths import secret


# כמו raise_for_status, אבל עם ההסבר של Meta עצמה (קוד + הודעה + פירוט) בטקסט השגיאה - בלי זה ביומן
# ההרצות נשמר רק "400 Bad Request" ואי אפשר לדעת למה הודעה נכשלה (25/11/2026, מתנת הרולר)
def _raise_for_meta_error(response):
    if response.ok:
        return
    try:
        error = response.json().get("error", {})
        details = (error.get("error_data") or {}).get("details") or ""
        message = f"Meta {response.status_code} ({error.get('code')}): {error.get('message', '')} {details}".strip()
    except ValueError:
        message = f"Meta {response.status_code}: {response.text[:300]}"
    raise requests.HTTPError(message, response=response)


GRAPH_API_VERSION = "v21.0"


# תצורה של בוט וואטסאפ בודד (מספר טלפון + סט קבצי סוד משלו) - כדי שאפשר יהיה
# להריץ כמה בוטים על אותו קוד (הבוט הפנימי לבעל העסק, ובעתיד בוט ללקוחות על
# מספר נפרד), בלי לשכפל את כל הלוגיקה הזו
@dataclass(frozen=True)
class WhatsAppBotConfig:
    verify_token_file: Path
    app_secret_file: Path
    access_token_file: Path
    phone_number_id: str
    # מזהה ה-WhatsApp Business Account (WABA) - שונה מ-phone_number_id, נדרש רק לניהול
    # תבניות הודעה (יצירה/רשימה, ראו list_message_templates/create_message_template למטה) -
    # שליחה רגילה (send_text_message/send_template_message) לא צריכה אותו בכלל
    waba_id_file: Path = None


ADMIN_BOT = WhatsAppBotConfig(
    verify_token_file=secret(".whatsapp_verify_token"),
    app_secret_file=secret(".whatsapp_app_secret"),
    access_token_file=secret(".whatsapp_access_token"),
    phone_number_id="986207831253626",
)

CUSTOMER_BOT = WhatsAppBotConfig(
    verify_token_file=secret(".whatsapp_customer_verify_token"),
    app_secret_file=secret(".whatsapp_customer_app_secret"),
    access_token_file=secret(".whatsapp_customer_access_token"),
    phone_number_id="1220667597806529",
    waba_id_file=secret(".whatsapp_customer_waba_id"),
)

# כמה מספרים רשמיים יכולים לחלוק את אותה אפליקציה/WABA (ראו extract_metadata_phone_number_id) -
# המיפוי הזה הוא רק לתצוגה באדמין (עמוד שיחות בוט הלקוחות), כדי לדעת דרך איזה מספר
# התנהלה כל שיחה. לא משפיע על לוגיקת השליחה/קבלה בפועל
CUSTOMER_BOT_NUMBER_LABELS = {
    "1220667597806529": "+1 808-309-7433",
    "413443605196685": "+972 50-306-6767",
}


def describe_phone_number_id(phone_number_id):
    return CUSTOMER_BOT_NUMBER_LABELS.get(phone_number_id, phone_number_id or "לא ידוע")


def _read_local_file(path):
    if not path.exists():
        return None
    value = path.read_text().strip()
    return value or None


def load_verify_token(config):
    return _read_local_file(config.verify_token_file)


def load_app_secret(config):
    return _read_local_file(config.app_secret_file)


def load_access_token(config):
    return _read_local_file(config.access_token_file)


def load_waba_id(config):
    return _read_local_file(config.waba_id_file) if config.waba_id_file else None


def verify_signature(config, raw_body, signature_header):
    app_secret = load_app_secret(config)
    if not app_secret or not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    provided = signature_header.split("=", 1)[1]
    return hmac.compare_digest(expected, provided)


# phone_number_id אופציונלי דורס את זה שב-config - נחוץ כשלאותה אפליקציה/WABA מחוברים
# כמה מספרים (ראו extract_metadata_phone_number_id), כדי שהתגובה תישלח מאותו מספר
# שהלקוח כתב אליו, לא תמיד מהמספר ה"ברירת מחדל" שקבוע ב-config
# context_message_id: wamid של הודעה בשיחה - ההודעה תישלח כתגובה אליה (מוצגת אצל הלקוחה עם ציטוט)
def send_text_message(config, to, body, phone_number_id=None, context_message_id=None):
    access_token = load_access_token(config)
    if not access_token:
        return None
    target_phone_number_id = phone_number_id or config.phone_number_id
    payload = {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "text",
        "text": {"body": body},
    }
    if context_message_id:
        payload["context"] = {"message_id": context_message_id}
    response = requests.post(
        f"https://graph.facebook.com/{GRAPH_API_VERSION}/{target_phone_number_id}/messages",
        headers={"Authorization": f"Bearer {access_token}"},
        json=payload,
        timeout=30,
    )
    _raise_for_meta_error(response)
    return response.json()


# מעלה קובץ (תמונה/מסמך) לשרתי Meta ומחזירה media_id - שלב מקדים הכרחי לפני שליחת
# הודעת מדיה, לפי ה-Cloud API (לא ניתן לשלוח בייטים ישירות בהודעה עצמה)
def upload_media(config, file_bytes, filename, mime_type, phone_number_id=None):
    access_token = load_access_token(config)
    if not access_token:
        return None
    target_phone_number_id = phone_number_id or config.phone_number_id
    response = requests.post(
        f"https://graph.facebook.com/{GRAPH_API_VERSION}/{target_phone_number_id}/media",
        headers={"Authorization": f"Bearer {access_token}"},
        data={"messaging_product": "whatsapp"},
        files={"file": (filename, file_bytes, mime_type)},
        timeout=60,
    )
    response.raise_for_status()
    return response.json()["id"]


# שולחת הודעת מדיה (תמונה/מסמך) שכבר הועלתה (media_id מ-upload_media). media_type
# הוא "image" או "document" - קובע גם את שם המפתח בגוף הבקשה (ככה ה-API של מטא דורש)
def send_media_message(config, to, media_id, media_type, phone_number_id=None, caption=None, context_message_id=None):
    access_token = load_access_token(config)
    if not access_token:
        return None
    target_phone_number_id = phone_number_id or config.phone_number_id
    media_payload = {"id": media_id}
    if caption:
        media_payload["caption"] = caption
    payload = {
        "messaging_product": "whatsapp",
        "to": to,
        "type": media_type,
        media_type: media_payload,
    }
    if context_message_id:
        payload["context"] = {"message_id": context_message_id}
    response = requests.post(
        f"https://graph.facebook.com/{GRAPH_API_VERSION}/{target_phone_number_id}/messages",
        headers={"Authorization": f"Bearer {access_token}"},
        json=payload,
        timeout=30,
    )
    _raise_for_meta_error(response)
    return response.json()


# שולחת הודעת תבנית (template) מאושרת מראש - בניגוד להודעת טקסט חופשית, זו יכולה
# להגיע גם מחוץ לחלון 24 השעות מההודעה האחרונה של הנמען (למשל התראה יזומה לבעלים
# שלא בהכרח כתבה לבוט לאחרונה). body_params הן רשימת המחרוזות שממלאות את ה-{{1}},
# {{2}} וכו' בגוף התבנית, לפי הסדר שבו הוגדרו כשהתבנית נוצרה ב-WhatsApp Manager
# header_media: {"type": "video"/"image"/"document", "id": media_id} אופציונלי - לתבנית
# עם כותרת מדיה (ראו create_message_template עם components מסוג HEADER). ה-media_id
# מגיע מ-upload_media, מועלה פעם אחת ומשמש לכל הנמענות באותו שידור (ראו engine.py)
def send_template_message(config, to, template_name, language_code, body_params=None, phone_number_id=None, header_media=None):
    access_token = load_access_token(config)
    if not access_token:
        return None
    target_phone_number_id = phone_number_id or config.phone_number_id
    template_payload = {"name": template_name, "language": {"code": language_code}}
    components = []
    if header_media:
        components.append({
            "type": "header",
            "parameters": [{"type": header_media["type"], header_media["type"]: {"id": header_media["id"]}}],
        })
    if body_params:
        components.append({
            "type": "body",
            "parameters": [{"type": "text", "text": value} for value in body_params],
        })
    if components:
        template_payload["components"] = components
    response = requests.post(
        f"https://graph.facebook.com/{GRAPH_API_VERSION}/{target_phone_number_id}/messages",
        headers={"Authorization": f"Bearer {access_token}"},
        json={
            "messaging_product": "whatsapp",
            "to": to,
            "type": "template",
            "template": template_payload,
        },
        timeout=30,
    )
    _raise_for_meta_error(response)
    return response.json()


# מחזירה את כל תבניות ההודעה של ה-WABA (אושרו/ממתינות/נדחו) - Meta היא מקור האמת היחיד
# לסטטוס, אין שום שמירה מקומית. status אחד מ-APPROVED/PENDING/REJECTED/...
def list_message_templates(config):
    access_token = load_access_token(config)
    waba_id = load_waba_id(config)
    if not access_token or not waba_id:
        return []
    templates = []
    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{waba_id}/message_templates"
    params = {"limit": 100}
    while url:
        response = requests.get(
            url, headers={"Authorization": f"Bearer {access_token}"}, params=params, timeout=30
        )
        response.raise_for_status()
        data = response.json()
        templates.extend(data.get("data", []))
        url = (data.get("paging") or {}).get("next")
        params = None  # ה-URL הבא כבר כולל את כל הפרמטרים
    return templates


# כמו list_message_templates, עם קאש קצר בזיכרון התהליך - לעמודים שרק צריכים לבחור תבנית (עמוד
# האוטומציות). בלי זה כל טעינה חיכתה לקריאת רשת ל-Meta (שנייה ומעלה, ולפעמים הרבה יותר).
# create_message_template מנקה את הקאש, כדי שתבנית חדשה תופיע מיד
_TEMPLATE_LIST_CACHE = {}
_TEMPLATE_LIST_CACHE_TTL_SECONDS = 300


def list_message_templates_cached(config):
    key = id(config)
    cached = _TEMPLATE_LIST_CACHE.get(key)
    if cached and (time.time() - cached[1]) < _TEMPLATE_LIST_CACHE_TTL_SECONDS:
        return cached[0]
    templates = list_message_templates(config)
    _TEMPLATE_LIST_CACHE[key] = (templates, time.time())
    return templates


# יוצרת תבנית הודעה חדשה ושולחת אותה לאישור מטא - חוזרת מיד עם status="PENDING" (או
# שגיאה אם השם/המבנה לא תקינים), האישור/דחייה בפועל קורה אצל Meta באופן אסינכרוני
# (בדרך כלל דקות עד יום) - ראו list_message_templates לבדיקת סטטוס מאוחר יותר.
# body_examples: רשימת מחרוזות לדוגמה, אחת לכל {{1}},{{2}} וכו' בגוף - מטא דורשת דוגמה
# אמיתית לכל משתנה כדי לבדוק את התבנית, לא רק את התבנית עצמה
def create_message_template(config, name, category, language_code, body_text, body_examples=None, footer_text=None):
    access_token = load_access_token(config)
    waba_id = load_waba_id(config)
    if not access_token or not waba_id:
        raise RuntimeError("חסר טוקן גישה או מזהה WABA")

    components = [{"type": "BODY", "text": body_text}]
    if body_examples:
        components[0]["example"] = {"body_text": [body_examples]}
    if footer_text:
        components.append({"type": "FOOTER", "text": footer_text})

    response = requests.post(
        f"https://graph.facebook.com/{GRAPH_API_VERSION}/{waba_id}/message_templates",
        headers={"Authorization": f"Bearer {access_token}"},
        json={"name": name, "category": category, "language": language_code, "components": components},
        timeout=30,
    )
    response.raise_for_status()
    _TEMPLATE_LIST_CACHE.clear()
    return response.json()


# עריכת גוף של תבנית קיימת (לפי המזהה שלה ממטא) - התבנית חוזרת לבדיקה אצל מטא. מגבלת מטא: עריכה אחת
# ב-24 שעות לתבנית, עד 10 בחודש
def edit_message_template(config, template_id, body_text, body_examples=None):
    access_token = load_access_token(config)
    if not access_token:
        raise RuntimeError("חסר טוקן גישה")
    body = {"type": "BODY", "text": body_text}
    if body_examples:
        body["example"] = {"body_text": [body_examples]}
    response = requests.post(
        f"https://graph.facebook.com/{GRAPH_API_VERSION}/{template_id}",
        headers={"Authorization": f"Bearer {access_token}"},
        json={"components": [body]},
        timeout=30,
    )
    response.raise_for_status()
    _TEMPLATE_LIST_CACHE.clear()
    _TEMPLATE_BODY_CACHE.clear()
    return response.json()


# קאש פנים-תהליכי של גוף תבנית (name -> (body_text, נשלף-מתי)) - נדרש כי get_template_body_text
# נקראת פעם אחת לכל due_action שנשלח דרך תבנית (ראו _send_template_action ב-engine.py), ובלי
# קאש זו הייתה קריאת API חוזרת ל-Meta לכל נמענת בנפרד (62 קריאות לאותו מידע בדיוק בשידור אחד).
# TTL קצר (לא "לנצח") כי תבניות יכולות להתווסף/להשתנות; רענון אחד מרענן את כל התבניות ביחד
_TEMPLATE_BODY_CACHE = {}
_TEMPLATE_BODY_CACHE_TTL_SECONDS = 300


# מחזירה את טקסט ה-BODY הגולמי (עם {{1}},{{2}} וכו', לא מוחלף) של תבנית מאושרת לפי שם, או
# None אם לא נמצאה/קריאת Meta נכשלה (קוראים אז נופלים חזרה לייצוג פשוט יותר, לא קורסים)
def get_template_body_text(config, template_name):
    now = time.time()
    cached = _TEMPLATE_BODY_CACHE.get(template_name)
    if cached and (now - cached[1]) < _TEMPLATE_BODY_CACHE_TTL_SECONDS:
        return cached[0]
    try:
        templates = list_message_templates(config)
    except Exception:
        return cached[0] if cached else None
    refreshed_at = time.time()
    for template in templates:
        body_text = next(
            (c.get("text", "") for c in template.get("components", []) if c.get("type") == "BODY"), ""
        )
        _TEMPLATE_BODY_CACHE[template.get("name")] = (body_text, refreshed_at)
    cached = _TEMPLATE_BODY_CACHE.get(template_name)
    return cached[0] if cached else None


# שולפת את מזהה ההודעה (wamid) מתשובת API של שליחה מוצלחת - {"messages": [{"id": "wamid...."}]},
# אותה צורה לכל סוגי השליחה (טקסט/תבנית/מדיה). None אם הצורה לא כצפוי - לא קורסים על זה,
# עדיף לאבד מעקב סטטוס יחיד מאשר להפיל שליחה שכבר הצליחה בפועל (ראו קוראים ב-engine.py/
# bot_conversations.py)
def extract_wamid(response):
    try:
        return (response or {}).get("messages", [{}])[0].get("id")
    except (AttributeError, IndexError, TypeError):
        return None


# שולפת עדכוני סטטוס משלוח (sent/delivered/read/failed) מ-payload של webhook - מגיעים
# תחת אותו "field": "messages" כמו הודעות נכנסות, רק עם value.statuses במקום value.messages
# (מאומת מול payload אמיתי שנלכד בפרודקשן - ראו .last_whatsapp_customer_payload.json).
# errors מופיע רק כש-status="failed" - למשל חסימת מדיניות שיווק, לא רק כשל רשת טכני.
# בלי זה (לפני התכונה) "הצלחה" במערכת שלנו תמיד התכוונה רק ל"מטא קיבלה את הבקשה", אף פעם
# לא "אומת שהגיעה בפועל" - זה הגילוי שהוביל לבנות את זה (בדיקה אמיתית: תבנית MARKETING
# שהתקבלה ב-API בהצלחה לא הגיעה בפועל ללקוחה אמיתית)
def extract_status_updates(payload):
    updates = []
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            for status in value.get("statuses") or []:
                wamid = status.get("id")
                if not wamid:
                    continue
                errors = status.get("errors") or []
                error_detail = "; ".join(
                    f"{e.get('code')}: {e.get('title') or e.get('message') or ''}" for e in errors
                ) if errors else None
                updates.append({
                    "wamid": wamid,
                    "status": status.get("status", ""),
                    "recipient": status.get("recipient_id", ""),
                    "error_detail": error_detail,
                })
    return updates


# מפענחת הודעה נכנסת אחת מ-payload של webhook, מכל סוג (לא רק טקסט) - כדי שאפשר
# יהיה להבחין בין "אין הודעה בכלל" (למשל התראת סטטוס משלוח) לבין "הודעה שהגיעה
# אבל היא לא טקסט" (הודעה קולית/תמונה/מדבקה), ולהגיב לכל אחד מהם אחרת
# ההודעה שהלקוחה ציטטה ("השב" בוואטסאפ) - ה-wamid שלה מופיע ב-context.id של ההודעה הנכנסת. None אם אין
def extract_context_message_id(payload):
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            for message in (change.get("value") or {}).get("messages") or []:
                return (message.get("context") or {}).get("id") or None
    return None


def extract_incoming_event(payload):
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            for message in value.get("messages") or []:
                from_number = message.get("from", "")
                if not from_number:
                    continue
                message_id = message.get("id", "")
                message_type = message.get("type", "")
                if message_type == "text":
                    text = (message.get("text") or {}).get("body", "")
                    if text:
                        return from_number, message_id, "text", text
                if message_type == "document":
                    document = message.get("document") or {}
                    return from_number, message_id, "document", {
                        "media_id": document.get("id"),
                        "filename": document.get("filename") or "מסמך",
                        "mime_type": document.get("mime_type") or "application/octet-stream",
                    }
                if message_type in ("image", "video"):
                    media = message.get(message_type) or {}
                    return from_number, message_id, message_type, {
                        "media_id": media.get("id"),
                        "caption": media.get("caption") or "",
                        "mime_type": media.get("mime_type") or "application/octet-stream",
                    }
                if message_type == "audio":
                    audio = message.get("audio") or {}
                    return from_number, message_id, "audio", {
                        "media_id": audio.get("id"),
                        "mime_type": audio.get("mime_type") or "audio/ogg",
                    }
                if message_type == "sticker":
                    sticker = message.get("sticker") or {}
                    return from_number, message_id, "sticker", {
                        "media_id": sticker.get("id"),
                        "mime_type": sticker.get("mime_type") or "image/webp",
                    }
                if message_type == "reaction":
                    reaction = message.get("reaction") or {}
                    return from_number, message_id, "reaction", {
                        "emoji": reaction.get("emoji") or "",
                        "reacted_to_message_id": reaction.get("message_id"),
                    }
                return from_number, message_id, message_type or "unknown", None
    return None, None, None, None


# מחלצת את השם שהלקוח הגדיר לעצמו בוואטסאפ (שם הפרופיל שלו) - לא בהכרח שמו האמיתי,
# אבל שימושי לפנייה אישית ("הי דנה!") עוד לפני שהוא הציג את עצמו בשיחה בפועל
def extract_sender_profile_name(payload):
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            for contact in value.get("contacts") or []:
                name = (contact.get("profile") or {}).get("name")
                if name:
                    return name
    return None


# מורידה קובץ שהתקבל בהודעה נכנסת (למשל קורות חיים) - שלב כפול לפי ה-Cloud API:
# קודם שליפת כתובת זמנית לפי media_id, ואז הורדת הבייטים עצמם מאותה כתובת
def download_media(config, media_id):
    access_token = load_access_token(config)
    if not access_token:
        return None, None
    meta_response = requests.get(
        f"https://graph.facebook.com/{GRAPH_API_VERSION}/{media_id}",
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=30,
    )
    meta_response.raise_for_status()
    media_info = meta_response.json()
    file_response = requests.get(
        media_info["url"], headers={"Authorization": f"Bearer {access_token}"}, timeout=60
    )
    file_response.raise_for_status()
    return file_response.content, media_info.get("mime_type", "application/octet-stream")


# מחלצת את phone_number_id של המספר שהלקוח כתב אליו (לא ממי שהוא כתב) - כדי לתמוך
# בכמה מספרים תחת אותה אפליקציה/WABA (ראו §multi-number). נחוץ כדי לדעת מאיזה מספר
# לענות - config.phone_number_id הוא רק ברירת מחדל, לא בהכרח המספר הנכון יותר מהיום
def extract_metadata_phone_number_id(payload):
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            metadata = value.get("metadata") or {}
            phone_number_id = metadata.get("phone_number_id")
            if phone_number_id:
                return phone_number_id
    return None


# תאימות לאחור לקוד קיים שקורא רק להודעות טקסט (הבוט הפנימי) - עוטפת את
# extract_incoming_event ומתעלמת משאר סוגי ההודעות, בדיוק כמו ההתנהגות הקודמת
def extract_incoming_message(payload):
    from_number, _message_id, message_type, text = extract_incoming_event(payload)
    if message_type == "text" and from_number and text:
        return from_number, text
    return None, None


# רשימת מספרי טלפון מורשים לשוחח עם הבוט - קובץ טקסט, מספר בכל שורה (עם קידומת מדינה,
# בלי +, כמו שוואטסאפ שולחת אותם ב-webhook). אם הקובץ לא קיים/ריק, אף אחד לא מורשה
# (ברירת מחדל בטוחה - לא נענה לכל מי שכותב לעסק)
def load_allowed_numbers():
    raw = _read_local_file(secret(".whatsapp_allowed_numbers"))
    if not raw:
        return set()
    return {line.strip() for line in raw.splitlines() if line.strip()}

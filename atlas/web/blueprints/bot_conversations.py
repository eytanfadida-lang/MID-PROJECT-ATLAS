import datetime
import re
from pathlib import Path

from flask import Blueprint, current_app, render_template, redirect, url_for, request, flash, abort, jsonify
from werkzeug.utils import secure_filename

from atlas.data.context import get_repos
from atlas.core.auth import capability_required
from atlas.core.roles import CAP_BOT, CAP_EDIT_QUICK_REPLIES
from atlas.services import linked_whatsapp
from atlas.services.phone_utils import normalize_phone, to_whatsapp_format
from atlas.integrations.arbox import client as arbox_client
from atlas.services import quick_reply_images
from atlas.integrations.whatsapp import bot as whatsapp_bot
import json

from atlas.paths import PROJECT_ROOT, secret

# עמוד לצפייה בהיסטוריית השיחות של בוט הלקוחות בוואטסאפ - למנהלת העסק בלבד
# (שיחות עם לקוחות אמיתיות, מידע רגיש). נתונים מ-customer_bot_messages (ראו
# customer_bot_message_repository.py), נרשם בכל הודעה נכנסת/יוצאת ב-webhooks.py
bp = Blueprint("bot_conversations", __name__, url_prefix="/bot-conversations")

UPLOADS_DIR = PROJECT_ROOT / "atlas" / "web" / "static" / "uploads"


# שני הראוטים למטה מציגים את אותו עמוד דו-עמודות (רשימת שיחות מימין, שיחה נבחרת
# משמאל, כמו וואטסאפ עצמו) - view_conversation רק מוסיף לו את השיחה הנבחרת
def _with_number_labels(conversations, repos=None):
    labels = {}
    for conversation in conversations:
        number_id = conversation.get("bot_phone_number_id")
        if number_id not in labels:
            linked_label = linked_whatsapp.label_for(repos, number_id) if repos is not None else None
            labels[number_id] = (
                linked_label or whatsapp_bot.describe_phone_number_id(number_id),
                linked_whatsapp.account_id_of(number_id) is not None,
            )
        conversation["bot_phone_label"], conversation["is_linked"] = labels[number_id]
    return conversations


# מעשירה כל שיחה בפרטי הלקוחה מהקאש המקומי של Arbox (arbox_member_cache, ראו
# atlas/data/repositories/arbox_member_cache_repository.py - מתעדכן תדיר ע"י /tasks/arbox-sync,
# אין כאן קריאה חיה ל-Arbox בטעינת העמוד). כל השדות None אם המספר לא נמצא בקאש (למשל ליד
# שעוד לא הפך ללקוחה ב-Arbox, או מספר שגוי) - הטמפלט נופל חזרה למספר הטלפון/מסתיר את השדות.
# הקאש והשהיות הבוט נשלפים בשאילתה אחת לכל הרשימה (לא שאילתה לכל שיחה)
def _with_names(conversations, repos):
    phones = [c["phone"] for c in conversations]
    members = repos.arbox_member_cache.get_many_by_phone(phones)
    paused = repos.customer_bot_messages.paused_phones()
    # שם לשיחה גם למי שאינה ב-Arbox: שם הליד ב-CRM, ואם אין - השם מפרופיל הוואטסאפ שלה
    missing = [p for p in phones if not members.get(p)]
    lead_names = repos.leads.get_names_by_phones(missing) if missing else {}
    profile_names = repos.customer_bot_messages.get_profile_names(missing) if missing else {}
    for conversation in conversations:
        member = members.get(conversation["phone"])
        full_name = f"{member['first_name']} {member['last_name']}".strip() if member else ""
        full_name = full_name or lead_names.get(conversation["phone"]) or profile_names.get(conversation["phone"])
        conversation["full_name"] = full_name or None
        conversation["membership_type_name"] = (member or {}).get("membership_type_name") or None
        conversation["membership_start_date"] = (member or {}).get("membership_start_date") or None
        conversation["membership_end_date"] = (member or {}).get("membership_end_date") or None
        conversation["debt"] = (member or {}).get("debt") or None
        conversation["cancelled"] = bool((member or {}).get("cancelled")) if member else False
        # active=None כשאין בכלל התאמה בקאש (לא "לא פעיל") - כדי שהטמפלט יבדיל בין "לא מופיעה
        # ב-Arbox" לבין "מופיעה אבל המנוי שלה לא פעיל כרגע"
        conversation["active"] = bool(member["active"]) if member else None
        conversation["synced_at"] = (member or {}).get("synced_at") or None
        conversation["bot_paused"] = conversation["phone"] in paused
    return conversations


# המספרים (רשמי/מקושר) שבהם יש שיחות - לבורר "סנן לפי מספר" ברשימה (מוצג רק כשיש יותר ממספר אחד)
def _number_labels(conversations):
    return sorted({c["bot_phone_label"] for c in conversations})


# כמה שיחות מציגים ברשימה כברירת מחדל. עם מאות שיחות, רינדור כולן (ושליפתן מחדש בכל רענון אוטומטי)
# הכביד מאוד על הדף, במיוחד בטלפון. שיחות שלא נקראו מוצגות תמיד, בלי קשר למגבלה; חיפוש (q) נעשה בשרת
# על כל השיחות; all=1 מציג את כולן
CHAT_LIST_LIMIT = 150


# בוחרת אילו שיחות להציג ברשימה, ומחזירה גם את המונים האמיתיים (על כל השיחות) לכפתורי הסינון
# פרטי Arbox (שם, מנוי, חוב) נשלפים רק לשיחות שמוצגות בפועל - לא לכל אלף+ השיחות (היה החלק הכבד בטעינת
# הרשימה בשרת). בחיפוש - לכולן, כי מחפשים גם לפי שם
def _list_context(conversations, repos):
    total = len(conversations)
    unread = sum(1 for c in conversations if c.get("unread"))
    q = (request.args.get("q") or "").strip().lower()
    shown = conversations
    if q:
        _with_names(conversations, repos)
        digits = re.sub(r"\D", "", q)
        shown = [
            c for c in conversations
            if q in (c.get("full_name") or "").lower() or (digits and digits in re.sub(r"\D", "", c["phone"]))
        ]
    truncated = False
    if request.args.get("all") != "1" and len(shown) > CHAT_LIST_LIMIT:
        keep = {c["phone"] for c in shown[:CHAT_LIST_LIMIT]}
        shown = [c for c in shown if c["phone"] in keep or c.get("unread")]
        truncated = True
    if not q:
        _with_names(shown, repos)
    repos.customer_bot_messages.with_last_bodies(shown)
    return dict(
        # nav_unread_chats: התגית בסרגל הניווט - אותו מספר שכבר חושב כאן (חוסך שאילתה נוספת על כל ההודעות)
        conversations=shown, total_count=total, unread_count=unread, nav_unread_chats=unread, list_truncated=truncated,
        list_query=request.args.get("q") or "", number_labels=_number_labels(conversations),
    )


@bp.route("/")
@capability_required(CAP_BOT)
def list_conversations():
    repos = get_repos()
    conversations = _with_number_labels(repos.customer_bot_messages.get_conversation_summaries(), repos)
    signature = repos.customer_bot_messages.get_state_signature()
    response = current_app.make_response(render_template(
        "bot_conversations/index.html", active_phone=None, messages=None,
        active_conversation=None, signature=signature,
        **_list_context(conversations, repos),
    ))
    response.headers["X-Chat-Signature"] = signature
    return response


# חתימת המצב הנוכחית של כל השיחות - העמוד בודק אותה כל כמה שניות ורענן את עצמו רק כשהיא
# משתנה (ראו הסקריפט ב-bot_conversations/index.html). שאילתה זולה, בלי חיפוש בקאש Arbox
@bp.route("/_state")
@capability_required(CAP_BOT)
def poll_state():
    return jsonify(signature=get_repos().customer_bot_messages.get_state_signature())


# --- תגובות מהירות: הודעות שמורות שנכנסות בלחיצה לתיבת הכתיבה (לא נשלחות אוטומטית - אפשר לערוך
# לפני השליחה). החלונית בעמוד טוענת את כולן כ-JSON ומעדכנת דרך הנתיבים כאן (fetch, עם csrf_token) ---
QUICK_REPLY_TITLE_MAX = 80
QUICK_REPLY_BODY_MAX = 4000


def _quick_replies_payload(repos):
    return jsonify(replies=repos.quick_replies.get_all(), categories=repos.quick_replies.get_categories())


@bp.route("/quick-replies")
@capability_required(CAP_BOT)
def quick_replies():
    return _quick_replies_payload(get_repos())


@bp.route("/quick-replies/save", methods=["POST"])
@capability_required(CAP_EDIT_QUICK_REPLIES)
def save_quick_reply():
    repos = get_repos()
    title = (request.form.get("title") or "").strip()[:QUICK_REPLY_TITLE_MAX]
    body = (request.form.get("body") or "").strip()[:QUICK_REPLY_BODY_MAX]
    category = (request.form.get("category") or "").strip()[:QUICK_REPLY_TITLE_MAX]
    favorite = request.form.get("favorite") == "1"
    new_images = [
        (lambda f=f: quick_reply_images.save_image(f.read(), f.mimetype))
        for f in request.files.getlist("images") if f and f.filename
    ]
    ok, error = quick_reply_images.save_reply(
        repos, request.form.get("id", type=int), title, body, category, favorite,
        new_images=new_images, remove_urls=request.form.getlist("remove_image"),
    )
    if not ok:
        return jsonify(ok=False, error=error), 400
    return _quick_replies_payload(repos)


@bp.route("/quick-replies/<int:reply_id>/favorite", methods=["POST"])
@capability_required(CAP_EDIT_QUICK_REPLIES)
def favorite_quick_reply(reply_id):
    repos = get_repos()
    repos.quick_replies.set_favorite(reply_id, request.form.get("favorite") == "1")
    return _quick_replies_payload(repos)


@bp.route("/quick-replies/<int:reply_id>/delete", methods=["POST"])
@capability_required(CAP_EDIT_QUICK_REPLIES)
def delete_quick_reply(reply_id):
    repos = get_repos()
    quick_reply_images.delete_reply(repos, reply_id)
    return _quick_replies_payload(repos)


@bp.route("/quick-replies/categories", methods=["POST"])
@capability_required(CAP_EDIT_QUICK_REPLIES)
def add_quick_reply_category():
    repos = get_repos()
    name = (request.form.get("name") or "").strip()[:QUICK_REPLY_TITLE_MAX]
    if not name:
        return jsonify(ok=False, error="צריך שם לקטגוריה"), 400
    repos.quick_replies.add_category(name)
    return _quick_replies_payload(repos)


# הופכת שיחה ל"לא נקראה" (למשל כדי לחזור אליה אחר כך). נקראת גם מהרשימה (fetch, מחזירה JSON)
# וגם מכפתור בראש השיחה (טופס רגיל, חוזרת לרשימה - לא לשיחה עצמה, אחרת פתיחתה הייתה מסמנת
# אותה מיד כנקראת שוב)
@bp.route("/<phone>/mark-unread", methods=["POST"])
@capability_required(CAP_BOT)
def mark_unread(phone):
    done = get_repos().customer_bot_messages.mark_unread(phone)
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify(ok=done)
    if not done:
        flash("אי אפשר לסמן כלא נקרא - הלקוחה עוד לא כתבה בשיחה הזו.", "error")
    return redirect(url_for("bot_conversations.list_conversations"))


# מוחקת הודעה מהיומן שבממשק (מחיקה רכה, ראו delete_message בריפוזיטורי). חשוב: לא מוחקת
# אותה מוואטסאפ של הלקוחה - ל-Cloud API אין אפשרות למחוק הודעה שכבר נשלחה. נקראת ב-fetch מהעמוד
# (מחזירה כמה הודעות נשארו בשיחה, כדי שהעמוד יחזור לרשימה אם נמחקה האחרונה)
@bp.route("/<phone>/messages/<int:message_id>/delete", methods=["POST"])
@capability_required(CAP_BOT)
def delete_message(phone, message_id):
    remaining = get_repos().customer_bot_messages.delete_message(phone, message_id)
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify(ok=remaining is not None, remaining=remaining or 0)
    if remaining is None:
        flash("ההודעה לא נמצאה או שכבר נמחקה.", "error")
    elif remaining == 0:
        return redirect(url_for("bot_conversations.list_conversations"))
    return redirect(url_for("bot_conversations.view_conversation", phone=phone))


# עורכת את טקסט ההודעה ביומן בממשק (תיעוד מקומי, ראו edit_message בריפוזיטורי) - אי אפשר
# לשנות בפועל הודעה שכבר נשלחה/התקבלה בוואטסאפ (אין API למטא לכך, גם לא ל-WhatsApp Cloud API
# שהבוט שלנו משתמש בו - עריכת הודעות היא תכונה של אפליקציית הצרכנים בלבד). לכן, רק להודעות
# **יוצאות** (direction='out', מה שאנחנו שלחנו) - שולחים בנוסף הודעת "תיקון" אמיתית חדשה
# ללקוחה (בועה נפרדת, לא מחליפה את המקורית), כדי שהיא בכל זאת תראה את השינוי. להודעות
# **נכנסות** (מה שהלקוחה כתבה) אין שום שליחה - רק עריכת התיעוד אצלנו (אין טעם "לתקן" אותה)
@bp.route("/<phone>/messages/<int:message_id>/edit", methods=["POST"])
@capability_required(CAP_BOT)
def edit_message(phone, message_id):
    new_body = (request.form.get("body") or "").strip()
    repos = get_repos()
    message = repos.customer_bot_messages.get_by_id(phone, message_id)
    ok = bool(new_body) and bool(message) and repos.customer_bot_messages.edit_message(phone, message_id, new_body)

    if ok and message["direction"] == "out" and linked_whatsapp.account_id_of(message["bot_phone_number_id"]) is not None:
        # חשבון מקושר: הודעת "תיקון" נשלחת דרך התור, כמו כל הודעה יוצאת משם
        linked_whatsapp.queue_outgoing(
            repos, linked_whatsapp.account_id_of(message["bot_phone_number_id"]), phone, f"תיקון להודעה הקודמת:\n{new_body}"
        )
    elif ok and message["direction"] == "out":
        whatsapp_phone = to_whatsapp_format(phone)
        if whatsapp_phone:
            try:
                correction_text = f"תיקון להודעה הקודמת:\n{new_body}"
                response = whatsapp_bot.send_text_message(
                    whatsapp_bot.CUSTOMER_BOT, whatsapp_phone, correction_text,
                    phone_number_id=message["bot_phone_number_id"],
                )
                repos.customer_bot_messages.log(
                    phone, "out", correction_text, message["bot_phone_number_id"],
                    wamid=whatsapp_bot.extract_wamid(response),
                )
            except Exception as exc:
                print(f"[bot_conversations] edit correction send failed: {exc}", flush=True)

    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify(ok=ok)
    if not ok:
        flash("לא ניתן לערוך את ההודעה - היא לא נמצאה, כבר נמחקה, או שהטקסט ריק.", "error")
    return redirect(url_for("bot_conversations.view_conversation", phone=phone))


# משהה/מפעילה מחדש את הבוט לשיחה הזו (ראו set_bot_paused בריפוזיטורי) - כשמושהה, הבוט
# ממשיך לתעד הודעות נכנסות ביומן (כדי שהשיחה תישאר שלמה) אבל לא שולח שום תגובה אוטומטית,
# כולל לא ה-fallback הרגיל של "אני יכול לקרוא רק טקסט" (ראו whatsapp_customer_webhook)
@bp.route("/<phone>/bot-pause", methods=["POST"])
@capability_required(CAP_BOT)
def toggle_bot_pause(phone):
    repos = get_repos()
    paused = not repos.customer_bot_messages.is_bot_paused(phone)
    repos.customer_bot_messages.set_bot_paused(phone, paused)
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify(ok=True, paused=paused)
    return redirect(url_for("bot_conversations.view_conversation", phone=phone))


# שמות הסניפים לפי location_id של Arbox - הקובץ arbox_location_map.json גובר; זה גיבוי אם הוא חסר בשרת
_DEFAULT_BRANCHES = {"856": "קרית מוצקין", "857": "טירת הכרמל", "858": "טירת הכרמל"}


def _age(birthday):
    try:
        born = datetime.date.fromisoformat(str(birthday)[:10])
    except ValueError:
        return None
    today = datetime.date.today()
    return today.year - born.year - ((today.month, today.day) < (born.month, born.day))


# כל מה שידוע על הלקוחה בשיחה הפתוחה, לחלונית "פרטי לקוחה" בצד: נתוני Arbox מהקאש המקומי (מתרענן כל
# כמה דקות - אין גישה חיה ל-Arbox מהשרת), מונה הביקורים, והליד ב-CRM אם יש. None בשדה = לא ידוע
def _customer_info(repos, phone):
    member = repos.arbox_member_cache.get_details_by_phone(phone)
    info = {"phone": normalize_phone(phone) or phone, "member": member, "lead": None, "visits": None}
    if member:
        branches = {**_DEFAULT_BRANCHES, **{str(k): v for k, v in arbox_client.load_location_branch_map().items()}}
        end = member.get("membership_end_date") or ""
        info.update(
            full_name=f"{member['first_name']} {member['last_name']}".strip(),
            branch=branches.get(str(member.get("location_id") or "")),
            age=_age(member.get("birthday")) if member.get("birthday") else None,
            # Arbox שומרת להוראת קבע תאריך סיום רחוק (למשל 2036) - מציגים "מתחדש" במקום תאריך מטעה
            recurring=bool(end[:4].isdigit() and int(end[:4]) >= datetime.date.today().year + 3),
            has_debt=str(member.get("debt") or "0").strip() not in ("", "0", "0.0", "0.00"),
        )
    info["visits"] = repos.arbox_entrance_counts.get_by_phone(info["phone"])
    leads = repos.leads.get_by_phone(info["phone"])
    if not leads.empty:
        info["lead"] = leads.iloc[0].to_dict()
    return info


# כמה הודעות אחרונות מוצגות כשפותחים שיחה. שיחה ארוכה שלמה "נתקעה" בטלפון בזמן הפתיחה (הדפדפן מסדר את כל
# הבועות בבת אחת); ההודעות הקודמות נטענות בגלילה למעלה / בכפתור (full=1 - ראו loadOlder ב-index.html)
THREAD_INITIAL_MESSAGES = 40


# הקשר התבנית של פאנל השיחה הפתוחה (כותרת, הודעות, שדה תשובה) - משותף לעמוד המלא ולקטע (fragment)
def _thread_context(repos, phone, messages, active_conversation):
    older_count = 0
    if request.args.get("full") != "1" and len(messages) > THREAD_INITIAL_MESSAGES:
        older_count = len(messages) - THREAD_INITIAL_MESSAGES
        messages = messages[-THREAD_INITIAL_MESSAGES:]
    latest_number_id = repos.customer_bot_messages.get_latest_bot_phone_number_id(phone)
    active_bot_label = linked_whatsapp.label_for(repos, latest_number_id) or whatsapp_bot.describe_phone_number_id(latest_number_id)
    # שיחה דרך חשבון מקושר שלא מחובר כרגע - התבנית מציגה אזהרה במקום שדה כתיבה פעיל
    linked_id = linked_whatsapp.account_id_of(latest_number_id)
    active_linked = repos.linked_whatsapp.get(linked_id) if linked_id is not None else None
    linked_unavailable = None
    if linked_id is not None:
        if active_linked is None:
            linked_unavailable = "החשבון שדרכו התנהלה השיחה נמחק, ולכן אי אפשר לענות כאן."
        elif active_linked["status"] != "connected":
            linked_unavailable = "החשבון שדרכו התנהלה השיחה לא מחובר כרגע. אפשר לחבר אותו מחדש בעמוד האינטגרציות."
    return dict(
        active_phone=phone, messages=messages, older_count=older_count, active_bot_label=active_bot_label,
        active_conversation=active_conversation, linked_unavailable=linked_unavailable,
        customer=_customer_info(repos, phone),
    )


# קישורי "כרטיס לקוחה" במערכת הניהול של Arbox, לפי טלפון. המזהה בקישור שונה מ-user_id ולא מגיע ברשימת
# הלקוחות - רק בחיפוש לפי טלפון (profile_link), ולכן נשלף בלחיצה ונשמר כאן כדי לא לחפש שוב
ARBOX_PROFILE_LINKS_FILE = secret(".arbox_profile_links.json")
ARBOX_PROFILE_PREFIX = "https://manage.arboxapp.com/"


def _load_profile_links():
    try:
        return json.loads(ARBOX_PROFILE_LINKS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


# הקישור לכרטיס ב-Arbox לטלפון נתון, או "" אם אין. משותף לעמוד השיחות ולתוסף ה-Chrome (extension_api.py)
def get_arbox_profile_link(phone):
    key = normalize_phone(phone) or phone
    links = _load_profile_links()
    link = links.get(key)
    if not link:
        api_key = arbox_client.load_arbox_api_key()
        try:
            record = arbox_client.search_arbox_user_record_by_phone(api_key, key) if api_key else None
        except Exception as exc:  # noqa: BLE001
            print(f"[bot_conversations] arbox profile lookup failed for {key}: {exc}", flush=True)
            record = None
        link = (record or {}).get("profile_link") or ""
        if link.startswith(ARBOX_PROFILE_PREFIX):
            links[key] = link
            try:
                ARBOX_PROFILE_LINKS_FILE.write_text(json.dumps(links, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
    return link if link.startswith(ARBOX_PROFILE_PREFIX) else ""


@bp.route("/<phone>/arbox-profile")
@capability_required(CAP_BOT)
def arbox_profile(phone):
    link = get_arbox_profile_link(phone)
    if not link:
        flash("לא נמצא כרטיס ב-Arbox למספר הזה.", "error")
        return redirect(url_for("bot_conversations.view_conversation", phone=phone))
    return redirect(link)


# פאנל השיחה הפתוחה בלבד (בלי כל הרשימה) - לפתיחת שיחה, לרענון אוטומטי כשרק השיחה גלויה (בטלפון),
# ולתשובה על שליחת הודעה. החתימה הנוכחית מוחזרת בכותרת, כדי שהדף לא יצטרך בקשה נוספת כדי לדעת אותה
def _thread_fragment_response(repos, phone, messages):
    summaries = _with_names(_with_number_labels(repos.customer_bot_messages.get_conversation_summaries(phone), repos), repos)
    html = render_template(
        "bot_conversations/_thread.html",
        **_thread_context(repos, phone, messages, summaries[0] if summaries else None),
    )
    response = current_app.response_class(html, mimetype="text/html")
    response.headers["X-Chat-Signature"] = repos.customer_bot_messages.get_state_signature()
    return response


@bp.route("/<phone>")
@capability_required(CAP_BOT)
def view_conversation(phone):
    repos = get_repos()
    # לסמן כ"נקרא" לפני שמביאים את רשימת השיחות - כדי שהשיחה הנוכחית כבר תוצג כנקראת
    # ברשימה בצד, בלי לחכות לרענון הבא.
    # בקשת רענון אוטומטי (poll=1) מסמנת כנקרא רק אם הלשונית באמת גלויה (visible=1) - אחרת
    # הודעה שהגיעה בזמן שהמנהלת בלשונית אחרת הייתה מסומנת כנקראת בלי שראתה אותה
    is_poll = request.args.get("poll") == "1"
    if not is_poll or request.args.get("visible") == "1":
        repos.customer_bot_messages.mark_read(phone)
    messages = repos.customer_bot_messages.get_by_phone(phone)
    if not messages:
        abort(404)

    # fragment=1: פתיחת שיחה מתוך הרשימה בלי לטעון את כל הדף; parts=thread: רענון אוטומטי בטלפון,
    # כשהרשימה מוסתרת מאחורי השיחה - אין טעם לשלוף ולשלוח אותה
    if request.args.get("fragment") == "1" or (is_poll and request.args.get("parts") == "thread"):
        return _thread_fragment_response(repos, phone, messages)

    conversations = _with_number_labels(repos.customer_bot_messages.get_conversation_summaries(), repos)
    list_context = _list_context(conversations, repos)
    active_conversation = next((c for c in conversations if c["phone"] == phone), None)
    if active_conversation is not None and "full_name" not in active_conversation:
        _with_names([active_conversation], repos)
    signature = repos.customer_bot_messages.get_state_signature()
    response = current_app.make_response(render_template(
        "bot_conversations/index.html",
        signature=signature,
        **list_context,
        **_thread_context(repos, phone, messages, active_conversation),
    ))
    response.headers["X-Chat-Signature"] = signature
    return response


MAX_REPLY_ATTACHMENTS = 10


# שומרת את הקובץ שהועלה גם מקומית (תחת static/uploads, כדי שהתמונה/קובץ יוצגו בתוך
# בועת הצ'אט שלנו) וגם ב-Meta (media_id, דרוש כדי לשלוח את הקובץ בפועל בוואטסאפ)
def _save_upload_locally(phone, uploaded_file):
    phone_dir = UPLOADS_DIR / phone
    phone_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    # שמות קבצים בעברית מתאפסים לגמרי ע"י secure_filename (כולל הנקודה והסיומת) -
    # שומרים את הסיומת בנפרד כדי שהקובץ יישאר ניתן לפתיחה (ראו גם webhooks.py)
    safe_name = secure_filename(uploaded_file.filename or "")
    if not safe_name or "." not in safe_name:
        extension = re.sub(r"[^A-Za-z0-9.]", "", Path(uploaded_file.filename or "").suffix)
        safe_name = f"attachment{extension}" if extension else (safe_name or "attachment")
    stored_name = f"{timestamp}_{safe_name}"
    uploaded_file.save(phone_dir / stored_name)
    return f"/static/uploads/{phone}/{stored_name}"


# שולחת הודעה ידנית ללקוח ישירות מהממשק (השתלטות ידנית על שיחה, למשל אחרי
# request_human_callback) - לא עוברת דרך ה-LLM, ולכן גם לא נכנסת להיסטוריה הקצרה
# שהבוט משתמש בה (customer_assistant.py). זה בסדר - התיעוד המלא נשאר כאן, ביומן הקבוע.
# תומכת גם בצירוף תמונה/קובץ (נשלח כ-caption על גבי המדיה אם יש גם טקסט וגם קובץ)
# הממשק שולח את התשובה ברקע (fetch, ראו bot_conversations/index.html) כדי שהבועה תופיע מיד ולא
# נחכה לשרתי מטא ולטעינה מחדש של כל העמוד - אז מחזירים JSON. בלי fetch (דפדפן בלי JS) ההתנהגות
# הישנה נשמרת: הודעת flash וחזרה לשיחה
def _reply_failed(phone, message, status=400):
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify(ok=False, error=message[:300]), status
    flash(message, "error")
    return redirect(url_for("bot_conversations.view_conversation", phone=phone))


@bp.route("/<phone>/reply", methods=["POST"])
@capability_required(CAP_BOT)
def reply(phone):
    body = request.form.get("body", "").strip()
    # אפשר כמה קבצים (למשל תגובה מהירה עם כמה תמונות): כל קובץ נשלח כהודעה נפרדת, והטקסט - ככיתוב
    # של הראשון (כמו בוואטסאפ). בלי קבצים - הודעת טקסט רגילה
    uploaded_files = [f for f in request.files.getlist("attachment") if f and f.filename][:MAX_REPLY_ATTACHMENTS]
    has_attachment = bool(uploaded_files)

    if not body and not has_attachment:
        return _reply_failed(phone, "יש להזין תוכן הודעה או לצרף קובץ.")

    repos = get_repos()
    # עונה מאותו מספר שבו התנהלה השיחה עד כה - רלוונטי מרגע שכמה מספרים מחוברים
    bot_phone_number_id = repos.customer_bot_messages.get_latest_bot_phone_number_id(phone)
    # "השב" להודעה מסוימת: נשלח בוואטסאפ כתגובה עם ציטוט. רק הודעה מהשיחה הזו שיש לה wamid (אחרת אין
    # למה לצטט, וההודעה נשלחת כרגילה)
    reply_to_id = request.form.get("reply_to", type=int)
    reply_to_wamid = repos.customer_bot_messages.get_wamid(phone, reply_to_id) if reply_to_id else None
    if not reply_to_wamid:
        reply_to_id = None

    # שיחה דרך חשבון "לא רשמי" (מכשיר מקושר): ההודעה נכנסת לתור, והתהליך שמחזיק את החיבור שולח אותה
    # (עד כמה שניות). נתיב נפרד לגמרי מה-API הרשמי, כולל מספרים זרים שלא עוברים נרמול ישראלי
    linked_id = linked_whatsapp.account_id_of(bot_phone_number_id)
    if linked_id is not None:
        for uploaded_file in uploaded_files:
            if len(uploaded_file.read()) > linked_whatsapp.MAX_ATTACHMENT_BYTES:
                return _reply_failed(phone, f"הקובץ {uploaded_file.filename} גדול מדי (עד 10MB).")
            uploaded_file.seek(0)
        for index, uploaded_file in enumerate(uploaded_files or [None]):
            attachment_url = attachment_mime = attachment_name = None
            if uploaded_file is not None:
                attachment_mime = uploaded_file.content_type or "application/octet-stream"
                attachment_name = uploaded_file.filename
                attachment_url = _save_upload_locally(phone, uploaded_file)
            queued, result = linked_whatsapp.queue_outgoing(
                repos, linked_id, phone, body if index == 0 else "", attachment_url, attachment_mime, attachment_name,
                reply_to_id=reply_to_id if index == 0 else None,
            )
            if not queued:
                return _reply_failed(phone, result, status=409)
        if request.headers.get("X-Requested-With") == "fetch":
            return jsonify(ok=True)
        return redirect(url_for("bot_conversations.view_conversation", phone=phone))

    whatsapp_phone = to_whatsapp_format(phone)
    if not whatsapp_phone:
        return _reply_failed(phone, "מספר טלפון לא תקין לשליחה.")
    bot_config = whatsapp_bot.CUSTOMER_BOT

    sent = 0
    try:
        if has_attachment:
            for index, uploaded_file in enumerate(uploaded_files):
                caption = body if index == 0 else ""
                mime_type = uploaded_file.content_type or "application/octet-stream"
                file_bytes = uploaded_file.read()
                attachment_url = _save_upload_locally(phone, uploaded_file)
                media_id = whatsapp_bot.upload_media(
                    bot_config, file_bytes, uploaded_file.filename, mime_type, phone_number_id=bot_phone_number_id
                )
                media_type = "image" if mime_type.startswith("image/") else "document"
                response = whatsapp_bot.send_media_message(
                    bot_config, whatsapp_phone, media_id, media_type,
                    phone_number_id=bot_phone_number_id, caption=caption or None,
                    context_message_id=reply_to_wamid if index == 0 else None,
                )
                repos.customer_bot_messages.log(
                    phone, "out", caption or "📎 " + uploaded_file.filename, bot_phone_number_id, attachment_url,
                    wamid=whatsapp_bot.extract_wamid(response), reply_to_id=reply_to_id if index == 0 else None,
                )
                sent += 1
        else:
            response = whatsapp_bot.send_text_message(
                bot_config, whatsapp_phone, body, phone_number_id=bot_phone_number_id,
                context_message_id=reply_to_wamid,
            )
            repos.customer_bot_messages.log(
                phone, "out", body, bot_phone_number_id, None, wamid=whatsapp_bot.extract_wamid(response),
                reply_to_id=reply_to_id,
            )
    except Exception as exc:
        partial = f" (נשלחו {sent} מתוך {len(uploaded_files)} קבצים)" if sent else ""
        return _reply_failed(phone, f"שליחת ההודעה נכשלה{partial}: {exc}", status=502)
    if request.headers.get("X-Requested-With") == "fetch":
        # מחזירים מיד את השיחה המעודכנת - הדף מחליף בה את הבועה הזמנית בלי עוד סבב בקשות לשרת
        fragment = _thread_fragment_response(repos, phone, repos.customer_bot_messages.get_by_phone(phone))
        return jsonify(ok=True, fragment=fragment.get_data(as_text=True), signature=fragment.headers["X-Chat-Signature"])
    return redirect(url_for("bot_conversations.view_conversation", phone=phone))

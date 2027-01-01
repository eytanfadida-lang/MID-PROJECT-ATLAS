import datetime

from atlas.integrations.arbox import client as arbox_client
from atlas.services import time_utils
from atlas.services.phone_utils import normalize_phone

# קהלים דינמיים נוספים (16/12/2026) - כל האוטומציות של Upgrade360 שלא היו אצלנו. כל resolver מקבל
# (repos, automation, now) ומחזיר (recipients, error), בדיוק כמו ב-engine.py. AUDIENCE_SPECS מתאר לכל קהל את
# הפרמטרים שלו - ממנו נבנים גם הטופס באתר (_schedule_fields.html) וגם הקריאה מהטופס (automations.py), כך
# שקהל חדש לא דורש קוד טופס נפרד. התזמון (יומי/שבועי, שעה, ימים) הוא התזמון הרגיל של האוטומציה

ARBOX_ERROR = "שגיאה טכנית בגישה ל-Arbox (אין מפתח API)"
# כשאין שם מאמנת בנתונים - פרמטר ריק בתבנית גורם למטא לדחות את ההודעה
NO_STAFF = "הצוות שלנו"
TRIAL_MEMBERSHIP_NAME = "trialClassTitle"


def _today(now):
    return time_utils.utc_now_to_israel(now).date()


def _first_name(row, name_key="full_name"):
    first = (row.get("first_name") or "").strip()
    if first and first != "None":
        return first
    full = (row.get(name_key) or row.get("name") or "").strip()
    return full.split(maxsplit=1)[0] if full else ""


def _clean(value):
    value = "" if value is None else str(value).strip()
    return "" if value == "None" else value


def _hour_of(value):
    try:
        return int(str(value).split(":", 1)[0])
    except (ValueError, IndexError):
        return None


def _is_trial_booking(row):
    return row.get("user_role") == "lead" or row.get("membership_type_name") == TRIAL_MEMBERSHIP_NAME


def _int_param(config, name, default):
    try:
        return int(config.get(name, default))
    except (TypeError, ValueError):
        return default


def _report(api_key, name, from_date, to_date, **extra):
    rows, page = [], 1
    while True:
        response = arbox_client._get_with_retry(
            f"{arbox_client.API_BASE_URL}/reports/{name}", api_key,
            {"fromDate": from_date, "toDate": to_date, "limit": arbox_client.PAGE_LIMIT, "page": page, **extra},
        )
        page_rows = response.json().get("data", []) or []
        rows.extend(page_rows)
        if len(page_rows) < arbox_client.PAGE_LIMIT:
            return rows
        page += 1


def _is_active_member(repos, phone):
    member = repos.arbox_member_cache.get_by_phone(phone)
    return bool(member and member.get("active"))


# ---------- אחרי אימון ניסיון (יום אחרי): נרשמה / הגיעה ולא נרשמה / לא הגיעה ----------
def resolve_trial_followup(repos, automation, now):
    config = automation["trigger_config"]
    api_key = arbox_client.load_arbox_api_key()
    if not api_key:
        return [], ARBOX_ERROR
    outcome = config.get("outcome", "not_converted")
    day = (_today(now) - datetime.timedelta(days=max(_int_param(config, "days_after", 1), 1))).isoformat()
    try:
        trials = arbox_client.fetch_arbox_trial_classes(api_key, day, day)
        bookings = arbox_client.fetch_arbox_bookings(api_key, day, day) if outcome != "no_show" else []
    except Exception as exc:
        return [], f"שליפת שיעורי ניסיון מ-Arbox נכשלה: {exc}"

    staff_by_phone = {}
    for booking in bookings:
        phone = normalize_phone(booking.get("phone"))
        if phone and _is_trial_booking(booking):
            staff_by_phone.setdefault(phone, _clean(booking.get("staff_member")))

    by_phone = {}
    for row in trials:
        phone = normalize_phone(row.get("phone"))
        if phone and (row.get("date") or "") == day:
            by_phone.setdefault(phone, []).append(row)

    recipients = []
    for phone, rows in by_phone.items():
        came = [r for r in rows if r.get("check_in") == "Yes"]
        converted = any(r.get("status") == "Converted to Member" for r in rows) or _is_active_member(repos, phone)
        if outcome == "converted" and not (came and converted):
            continue
        if outcome == "not_converted" and (not came or converted):
            continue
        if outcome == "no_show" and (came or converted):
            continue
        row = (came or rows)[0]
        recipients.append({
            "phone": phone, "full_name": _clean(row.get("full_name")), "first_name": _first_name(row),
            "class_name": _clean(row.get("class_name")), "start_time": _clean(row.get("start_time"))[:5],
            "staff_member": staff_by_phone.get(phone) or NO_STAFF, "location_name": _clean(row.get("location_name")),
            "date": day,
        })
    return recipients, None


# ---------- האימון ה-N מתחילת המנוי (למשל 4) - לפי מי שהגיעה אתמול ----------
def resolve_visit_number(repos, automation, now):
    config = automation["trigger_config"]
    api_key = arbox_client.load_arbox_api_key()
    if not api_key:
        return [], ARBOX_ERROR
    target = max(_int_param(config, "visit_number", 4), 1)
    yesterday = (_today(now) - datetime.timedelta(days=1)).isoformat()
    try:
        rows = arbox_client.fetch_arbox_bookings(api_key, yesterday, yesterday)
    except Exception as exc:
        return [], f"שליפת דוח הזמנות מ-Arbox נכשלה: {exc}"
    earliest = repos.arbox_visit_cache.earliest_date() or yesterday

    attended = sorted(
        (r for r in rows if r.get("check_in") == "Yes" and not _is_trial_booking(r)),
        key=lambda r: r.get("time") or "",
    )
    recipients, seen = [], set()
    for row in attended:
        phone = normalize_phone(row.get("phone"))
        if not phone or phone in seen:
            continue
        member = repos.arbox_member_cache.get_by_phone(phone)
        start = (member or {}).get("membership_start_date") or ""
        if not start or start < earliest or start > yesterday:
            continue  # המנוי התחיל לפני שיש לנו היסטוריה - אי אפשר לדעת מה מספר האימון
        day_before = (datetime.date.fromisoformat(yesterday) - datetime.timedelta(days=1)).isoformat()
        before = repos.arbox_visit_cache.count_check_ins(phone, start, day_before)
        today_visits = [r for r in attended if normalize_phone(r.get("phone")) == phone]
        if not (before < target <= before + len(today_visits)):
            continue
        seen.add(phone)
        visit = today_visits[target - before - 1]
        recipients.append({
            "phone": phone, "full_name": _clean(visit.get("full_name")), "first_name": _first_name(visit),
            "class_name": _clean(visit.get("class_name")), "staff_member": _clean(visit.get("staff_member")) or NO_STAFF,
            "visit_count": target, "location_name": _clean(visit.get("location_name")),
        })
    return recipients, None


# ---------- אי-נוכחות: לא הגיעה בדיוק X ימים, עם/בלי שיעורים עתידיים ----------
def resolve_absence(repos, automation, now):
    config = automation["trigger_config"]
    api_key = arbox_client.load_arbox_api_key()
    if not api_key:
        return [], ARBOX_ERROR
    days = max(_int_param(config, "days_absent", 7), 1)
    future = config.get("future", "without")
    today = _today(now)
    last_seen_target = (today - datetime.timedelta(days=days)).isoformat()
    from_date = (today - datetime.timedelta(days=days - 1)).isoformat()
    try:
        rows = _report(api_key, "absenceReport", from_date, today.isoformat(), group_by="user")
    except Exception as exc:
        return [], f"שליפת דוח היעדרויות מ-Arbox נכשלה: {exc}"

    recipients, seen = [], set()
    for row in rows:
        if (row.get("last_seen") or "")[:10] != last_seen_target:
            continue
        has_future = row.get("future_registration") == "yes"
        if (future == "without" and has_future) or (future == "with" and not has_future):
            continue
        phone = normalize_phone(row.get("phone"))
        if not phone or phone in seen:
            continue
        seen.add(phone)
        recipients.append({
            "phone": phone, "full_name": _clean(row.get("full_name")), "first_name": _first_name(row),
            "days": days, "membership_type_name": _clean(row.get("membership_name")),
            "location_name": _clean(row.get("location_name")),
        })
    return recipients, None


# ---------- מגמת אימונים: שבוע שעבר מול שבוע לפניו (עלייה / ירידה / ללא שינוי) ----------
def resolve_attendance_trend(repos, automation, now):
    config = automation["trigger_config"]
    trend = config.get("trend", "up")
    cooldown = max(_int_param(config, "resend_cooldown_days", 28), 1)
    today = _today(now)
    last_week = repos.arbox_visit_cache.check_in_counts(
        (today - datetime.timedelta(days=7)).isoformat(), (today - datetime.timedelta(days=1)).isoformat())
    prev_week = repos.arbox_visit_cache.check_in_counts(
        (today - datetime.timedelta(days=14)).isoformat(), (today - datetime.timedelta(days=8)).isoformat())

    recipients = []
    for phone in sorted(set(last_week) | set(prev_week)):
        last, prev = last_week.get(phone, 0), prev_week.get(phone, 0)
        if trend == "up" and not (last > prev):
            continue
        if trend == "down" and not (prev > last):
            continue
        if trend == "even" and not (last == prev and last > 0):
            continue
        member = repos.arbox_member_cache.get_by_phone(phone)
        if not member or not member.get("active"):
            continue
        if repos.automations.has_recent_execution(automation["id"], phone, cooldown):
            continue
        full_name = f"{member.get('first_name') or ''} {member.get('last_name') or ''}".strip()
        recipients.append({
            "phone": phone, "full_name": full_name, "first_name": member.get("first_name") or "",
            "prev_count": prev, "last_count": last,
        })
    return recipients, None


# ---------- סיום הקפאה בעוד X ימים, עם/בלי שיעורים עתידיים ----------
def resolve_hold_ending(repos, automation, now):
    config = automation["trigger_config"]
    api_key = arbox_client.load_arbox_api_key()
    if not api_key:
        return [], ARBOX_ERROR
    days_before = max(_int_param(config, "days_before", 1), 0)
    future = config.get("future", "without")
    end_date = (_today(now) + datetime.timedelta(days=days_before)).isoformat()
    try:
        holds = _report(api_key, "membersOnHoldReport", end_date, end_date)
    except Exception as exc:
        return [], f"שליפת דוח הקפאות מ-Arbox נכשלה: {exc}"
    holds = [h for h in holds if (h.get("end_suspend_time") or "")[:10] == end_date and normalize_phone(h.get("phone"))]
    if not holds:
        return [], None

    next_booking = {}
    if future != "any":
        start = (datetime.date.fromisoformat(end_date) + datetime.timedelta(days=1)).isoformat()
        finish = (datetime.date.fromisoformat(end_date) + datetime.timedelta(days=7)).isoformat()
        try:
            bookings = arbox_client.fetch_arbox_bookings(api_key, start, finish)
        except Exception as exc:
            return [], f"שליפת דוח הזמנות מ-Arbox נכשלה: {exc}"
        for booking in sorted(bookings, key=lambda b: (b.get("date") or "", b.get("time") or "")):
            phone = normalize_phone(booking.get("phone"))
            if phone:
                next_booking.setdefault(phone, booking)

    recipients, seen = [], set()
    for hold in holds:
        phone = normalize_phone(hold.get("phone"))
        if phone in seen:
            continue
        booking = next_booking.get(phone)
        if (future == "without" and booking) or (future == "with" and not booking):
            continue
        seen.add(phone)
        recipients.append({
            "phone": phone, "full_name": _clean(hold.get("full_name")), "first_name": _first_name(hold),
            "days": days_before, "end_date": end_date,
            "membership_type_name": _clean(hold.get("membership_type_name")),
            "class_name": _clean((booking or {}).get("class_name")),
            "start_time": _clean((booking or {}).get("time"))[:5],
            "staff_member": _clean((booking or {}).get("staff_member")) or NO_STAFF,
        })
    return recipients, None


# ---------- תזכורות לשיעור (ללקוחה או למאמנת): ראשון / ניסיון / כל השיעורים ----------
def resolve_lesson_reminder(repos, automation, now):
    config = automation["trigger_config"]
    api_key = arbox_client.load_arbox_api_key()
    if not api_key:
        return [], ARBOX_ERROR
    days_ahead = 0 if config.get("reminder_timing") == "same_day" else 1
    day = (_today(now) + datetime.timedelta(days=days_ahead)).isoformat()
    try:
        bookings = arbox_client.fetch_arbox_bookings(api_key, day, day)
    except Exception as exc:
        return [], f"שליפת דוח הזמנות מ-Arbox נכשלה: {exc}"

    lesson_kind = config.get("lesson_kind", "first")
    send_to = config.get("send_to", "client")
    time_filter = config.get("time_filter", "all")
    hour_limit = _int_param(config, "before_hour", 12)
    class_filter = [name.strip() for name in (config.get("class_names") or "").split(",") if name.strip()]
    locations = set(config.get("locations") or [])

    recipients, seen = [], set()
    for row in sorted(bookings, key=lambda b: b.get("time") or ""):
        hour = _hour_of(row.get("time"))
        if hour is None:
            continue
        if time_filter == "before" and hour >= hour_limit:
            continue
        if time_filter == "after" and hour < hour_limit:
            continue
        trial = _is_trial_booking(row)
        if lesson_kind == "trial" and not trial:
            continue
        if lesson_kind == "first" and (trial or row.get("is_first_session") != "Yes"):
            continue
        if lesson_kind == "all" and trial:
            continue
        class_name = _clean(row.get("class_name"))
        if class_filter and not any(name in class_name for name in class_filter):
            continue
        location = _clean(row.get("schedule_location") or row.get("location_name"))
        if locations and location not in locations:
            continue
        client_phone = normalize_phone(row.get("phone"))
        client_name = _clean(row.get("full_name"))
        staff = _clean(row.get("staff_member"))
        if send_to == "coach":
            phone = normalize_phone(row.get("staff_member_phone"))
            key = (phone, client_phone, row.get("time"))
            first_name = staff.split(maxsplit=1)[0] if staff else ""
            full_name = staff
        else:
            phone = client_phone
            key = (phone, row.get("time"))
            first_name = _first_name(row)
            full_name = client_name
        if not phone or key in seen:
            continue
        seen.add(key)
        recipients.append({
            "phone": phone, "full_name": full_name, "first_name": first_name,
            "class_name": class_name, "start_time": _clean(row.get("time"))[:5], "date": day,
            "staff_member": staff or NO_STAFF, "client_full_name": client_name, "location_name": location,
        })
    return recipients, None


# ---------- לידים בתהליך: X ימים מיצירת הליד, עדיין לא הומר ולא אבוד ----------
def resolve_leads_in_process(repos, automation, now):
    config = automation["trigger_config"]
    api_key = arbox_client.load_arbox_api_key()
    if not api_key:
        return [], ARBOX_ERROR
    days = max(_int_param(config, "days_since", 7), 1)
    created = (_today(now) - datetime.timedelta(days=days)).isoformat()
    try:
        leads = _report(api_key, "leadsInProcessReport", created, created)
    except Exception as exc:
        return [], f"שליפת לידים בתהליך מ-Arbox נכשלה: {exc}"
    statuses = set(config.get("lead_statuses") or [])
    recipients, seen = [], set()
    for lead in leads:
        if (lead.get("created_at") or "")[:10] != created:
            continue
        if statuses and _clean(lead.get("lead_status")) not in statuses:
            continue
        phone = normalize_phone(lead.get("phone"))
        if not phone or phone in seen:
            continue
        seen.add(phone)
        recipients.append({
            "phone": phone, "full_name": _clean(lead.get("full_name")), "first_name": _first_name(lead),
            "days_since": days, "lead_status": _clean(lead.get("lead_status")),
            "location_name": _clean(lead.get("location_name")),
        })
    return recipients, None


# ---------- דוח ניהולי מסכם (יומי / מתחילת החודש) - נשלח לאיש צוות אחד ----------
def resolve_management_summary(repos, automation, now):
    config = automation["trigger_config"]
    api_key = arbox_client.load_arbox_api_key()
    if not api_key:
        return [], ARBOX_ERROR
    phone = normalize_phone(config.get("staff_phone") or "")
    if not phone:
        from atlas.integrations.whatsapp.customer_assistant import OWNER_WHATSAPP_NUMBER
        phone = normalize_phone(OWNER_WHATSAPP_NUMBER)
    today = _today(now)
    start = today.replace(day=1) if config.get("period") == "monthly" else today
    frm, to = start.isoformat(), today.isoformat()
    try:
        leads = _report(api_key, "allLeadsReport", frm, to)
        converted = arbox_client.fetch_arbox_converted_leads(api_key, frm, to)
        expired = arbox_client.fetch_arbox_expired_memberships(api_key, frm, to)
        lost = arbox_client.fetch_arbox_lost_leads(api_key, frm, to)
        holds = _report(api_key, "membersOnHoldReport", frm, to)
        trials = arbox_client.fetch_arbox_trial_classes(api_key, frm, to)
        active = arbox_client.fetch_arbox_active_memberships_report(api_key, to, to)
    except Exception as exc:
        return [], f"שליפת נתונים לדוח הניהולי מ-Arbox נכשלה: {exc}"

    def people(rows, condition=lambda r: True):
        return len({normalize_phone(r.get("phone")) or r.get("user_id") for r in rows if condition(r)})

    in_range = lambda value: frm <= (value or "")[:10] <= to
    return [{
        "phone": phone, "full_name": config.get("staff_name") or "", "first_name": config.get("staff_name") or "",
        "leads": people(leads, lambda r: in_range(r.get("created_at"))),
        "joined": people(converted),
        "left": people(expired),
        "lost": people(lost),
        "holds_started": people(holds, lambda r: in_range(r.get("start_suspend_time"))),
        "holds_ended": people(holds, lambda r: in_range(r.get("end_suspend_time"))),
        "trials": people(trials, lambda r: r.get("check_in") == "Yes"),
        "active": people(active),
    }], None


# ---------- לו"ז שבועי למאמנות: כמה שיעורים לכל מאמנת בשבוע הבא + פירוט ----------
_HEBREW_DAYS = ["ב", "ג", "ד", "ה", "ו", "ש", "א"]


def resolve_coach_weekly_schedule(repos, automation, now):
    api_key = arbox_client.load_arbox_api_key()
    if not api_key:
        return [], ARBOX_ERROR
    today = _today(now)
    days_to_sunday = (6 - today.weekday()) % 7 or 7
    week_start = today + datetime.timedelta(days=days_to_sunday)
    week_end = week_start + datetime.timedelta(days=6)
    try:
        sessions = arbox_client.fetch_arbox_schedule(api_key, week_start.isoformat(), week_end.isoformat())
        staff = arbox_client.fetch_arbox_users(api_key, role="staff")
    except Exception as exc:
        return [], f"שליפת מערכת השעות מ-Arbox נכשלה: {exc}"
    phone_by_id = {str(s.get("user_id")): normalize_phone(s.get("phone")) for s in staff}

    by_coach = {}
    for session in sorted(sessions, key=lambda s: (s.get("date") or "", s.get("start_time") or "")):
        for key in ("staff_member", "second_staff_member"):
            coach = session.get(key) or {}
            phone = normalize_phone(coach.get("phone")) or phone_by_id.get(str(coach.get("user_id")))
            if not phone:
                continue
            entry = by_coach.setdefault(phone, {"name": _clean(coach.get("name")), "lines": []})
            day = datetime.date.fromisoformat(session["date"])
            entry["lines"].append(
                f"{_HEBREW_DAYS[day.weekday()]}' {day.strftime('%d/%m')} {(session.get('start_time') or '')[:5]} "
                f"{_clean(session.get('session_name'))} ({_clean(session.get('location_name'))})"
            )
    return [{
        "phone": phone, "full_name": entry["name"], "first_name": entry["name"].split(maxsplit=1)[0] if entry["name"] else "",
        "weeks": "שבוע", "classes_count": len(entry["lines"]), "schedule_details": " | ".join(entry["lines"]),
    } for phone, entry in by_coach.items()], None


RESOLVERS = {
    "arbox_trial_followup": resolve_trial_followup,
    "arbox_visit_number": resolve_visit_number,
    "arbox_absence": resolve_absence,
    "arbox_attendance_trend": resolve_attendance_trend,
    "arbox_hold_ending": resolve_hold_ending,
    "arbox_lesson_reminder": resolve_lesson_reminder,
    "arbox_leads_in_process": resolve_leads_in_process,
    "arbox_management_summary": resolve_management_summary,
    "arbox_coach_weekly_schedule": resolve_coach_weekly_schedule,
}

_FUTURE_OPTIONS = [("without", "בלי שיעורים עתידיים"), ("with", "עם שיעורים עתידיים"), ("any", "לא משנה")]

# לכל קהל: שם בטופס, קטגוריה בעמוד, הפרמטרים (name, label, type, default, extra) והמשתנים שזמינים בהודעה.
# type: int (extra=(min,max)), select (extra=[(value,label)]), text, locations
AUDIENCE_SPECS = {
    "arbox_trial_followup": {
        "label": "אחרי אימון ניסיון - נרשמה / לא נרשמה / לא הגיעה (מתוך Arbox)",
        "category": "retention",
        "params": [
            ("outcome", "למי", "select", "not_converted", [
                ("converted", "הגיעה ונרשמה למנוי"), ("not_converted", "הגיעה ולא נרשמה"), ("no_show", "לא הגיעה"),
            ]),
            ("days_after", "כמה ימים אחרי הניסיון", "int", 1, (1, 30)),
        ],
        "fields": "{first_name}, {full_name}, {class_name}, {staff_member}, {start_time}, {location_name}",
    },
    "arbox_visit_number": {
        "label": "האימון ה-N מתחילת המנוי (מתוך Arbox)",
        "category": "reminders",
        "params": [("visit_number", "מספר האימון (למשל 4)", "int", 4, (1, 100))],
        "fields": "{first_name}, {full_name}, {class_name}, {staff_member}, {visit_count}",
        "hint": "בודק את מי שהגיעה אתמול. עובד רק למנויים שהתחילו בתוך 45 הימים שיש עליהם היסטוריה.",
    },
    "arbox_absence": {
        "label": "אי-נוכחות - לא הגיעה X ימים (מתוך Arbox)",
        "category": "retention",
        "params": [
            ("days_absent", "כמה ימים לא הגיעה", "int", 7, (1, 180)),
            ("future", "שיעורים עתידיים", "select", "without", _FUTURE_OPTIONS),
        ],
        "fields": "{first_name}, {full_name}, {days}, {membership_type_name}, {location_name}",
    },
    "arbox_attendance_trend": {
        "label": "מגמת אימונים - שבוע שעבר מול השבוע שלפניו",
        "category": "retention",
        "params": [
            ("trend", "מגמה", "select", "up", [("up", "עלייה"), ("down", "ירידה"), ("even", "ללא שינוי")]),
            ("resend_cooldown_days", "לא לשלוח שוב לאותה לקוחה למשך (ימים)", "int", 28, (1, 365)),
        ],
        "fields": "{first_name}, {full_name}, {prev_count}, {last_count}",
    },
    "arbox_hold_ending": {
        "label": "סיום הקפאה מתקרב (מתוך Arbox)",
        "category": "reminders",
        "params": [
            ("days_before", "כמה ימים לפני סיום ההקפאה", "int", 1, (0, 30)),
            ("future", "שיעורים עתידיים (בשבוע שאחרי)", "select", "without", _FUTURE_OPTIONS),
        ],
        "fields": "{first_name}, {full_name}, {days}, {end_date}, {class_name}, {start_time}, {staff_member}",
    },
    "arbox_lesson_reminder": {
        "label": "תזכורת לשיעור - ראשון / ניסיון / כללי, ללקוחה או למאמנת (מתוך Arbox)",
        "category": "reminders",
        "params": [
            ("reminder_timing", "מתי", "select", "day_before", [("day_before", "יום לפני השיעור"), ("same_day", "באותו יום")]),
            ("lesson_kind", "איזה שיעורים", "select", "first", [
                ("first", "אימון ראשון של מנויה"), ("trial", "אימון ניסיון"), ("all", "כל השיעורים (לא ניסיון)"),
            ]),
            ("send_to", "למי לשלוח", "select", "client", [("client", "ללקוחה"), ("coach", "למאמנת של השיעור")]),
            ("time_filter", "שעות", "select", "all", [("all", "כל היום"), ("before", "עד השעה"), ("after", "החל מהשעה")]),
            ("before_hour", "השעה (לסינון שעות)", "int", 12, (0, 23)),
            ("class_names", "רק שיעורים ששמם מכיל (מופרד בפסיקים, ריק = הכל)", "text", "", None),
            ("locations", "סניפים (ריק = הכל)", "locations", [], None),
        ],
        "fields": "{first_name}, {full_name}, {class_name}, {start_time}, {date}, {staff_member}, {client_full_name}, {location_name}",
    },
    "arbox_leads_in_process": {
        "label": "מתעניינים בתהליך - X ימים מהפנייה (מתוך Arbox)",
        "category": "retention",
        "params": [
            ("days_since", "כמה ימים מיצירת הליד", "int", 7, (1, 365)),
            ("lead_statuses", "רק בסטטוסים (מופרד בפסיקים, ריק = הכל)", "list", [], None),
        ],
        "fields": "{first_name}, {full_name}, {days_since}, {lead_status}, {location_name}",
    },
    "arbox_management_summary": {
        "label": "דוח ניהולי מסכם לאיש צוות (מתוך Arbox)",
        "category": "staff",
        "params": [
            ("period", "תקופה", "select", "daily", [("daily", "היום"), ("monthly", "מתחילת החודש")]),
            ("staff_phone", "טלפון איש הצוות (ריק = הבעלים)", "text", "", None),
            ("staff_name", "שם פרטי של איש הצוות", "text", "", None),
        ],
        "fields": "{first_name}, {leads}, {joined}, {left}, {lost}, {holds_started}, {holds_ended}, {trials}, {active}",
    },
    "arbox_coach_weekly_schedule": {
        "label": "לו\"ז שבועי למאמנות - שבוע הבא (מתוך Arbox)",
        "category": "staff",
        "params": [],
        "fields": "{first_name}, {weeks}, {classes_count}, {schedule_details}",
    },
}


# קוראת את הפרמטרים של קהל מהטופס (request.form) לפי AUDIENCE_SPECS - ערכים לא תקינים חוזרים לברירת המחדל
def parse_params(audience_source, form):
    values = {}
    for name, _label, kind, default, extra in AUDIENCE_SPECS[audience_source]["params"]:
        if kind == "int":
            try:
                value = int(form.get(name, default))
            except (TypeError, ValueError):
                value = default
            values[name] = min(max(value, extra[0]), extra[1])
        elif kind == "select":
            value = form.get(name, default)
            values[name] = value if value in [option for option, _ in extra] else default
        elif kind == "locations":
            values[name] = form.getlist(name) if hasattr(form, "getlist") else list(form.get(name) or [])
        elif kind == "list":
            raw = form.get(name, "")
            items = raw if isinstance(raw, list) else str(raw).split(",")
            values[name] = [item.strip() for item in items if item.strip()]
        else:
            values[name] = (form.get(name) or "").strip()
    return values

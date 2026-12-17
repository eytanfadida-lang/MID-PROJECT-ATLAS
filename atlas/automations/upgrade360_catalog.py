# האוטומציות של Upgrade360 שלא היו אצלנו (16/12/2026, לפי ייצוא ה-JSON מהמערכת שלהם). כל אחת נזרעת פעם
# אחת לפי השם, **כבויה** - מדליקים ידנית אחרי שהתבנית אושרה במטא ואחרי שמכבים את המקבילה ב-Upgrade360 (אחרת
# יישלחו שתי הודעות). התזמון/ימים/שעות לפי מה שהוגדר שם: send_time -> time_of_day, fetch_time -> stage_time.
# נוסחי ההודעות עצמם נמצאים בתבניות במטא (template_name), לא כאן
#
# ימים: 0=שני ... 6=ראשון (datetime.weekday)
SUN_FRI = [6, 0, 1, 2, 3, 4]
SUN_THU = [6, 0, 1, 2, 3]
MOTZKIN = "קרית מוצקין"
TIRA = "טירת הכרמל"


def _weekly(days, time_of_day, stage_time=None, **audience):
    config = {"schedule_type": "weekly", "weekdays": days, "time_of_day": time_of_day, **audience}
    if stage_time and stage_time < time_of_day:
        config["stage_time"] = stage_time
    return config


def _template(name, *params):
    return {"mode": "template", "template_name": name, "template_language": "he", "param_templates": list(params)}


# (שם, trigger_type, trigger_config, action_config)
SCHEDULED = [
    # ימי הולדת
    ("יום הולדת - 14 ימים לפני (מנויות פעילות)", _weekly(SUN_FRI, "14:00", "06:15",
        audience_source="arbox_birthday", audience_status="active", days_before=14),
     _template("birthday_14d_active", "{first_name}")),
    ("יום הולדת - לקוחות עבר - 14 ימים לפני", _weekly(SUN_FRI, "09:00", "06:00",
        audience_source="arbox_birthday", audience_status="inactive", days_before=14),
     _template("birthday_14d_past_clients", "{first_name}")),
    ("יום הולדת - לקוחות עבר - ביום ההולדת", _weekly(SUN_FRI, "09:00", "06:00",
        audience_source="arbox_birthday", audience_status="inactive", days_before=0),
     _template("birthday_day_past_clients", "{first_name}")),

    # יום אחרי אימון ניסיון
    ("אחרי אימון ניסיון - הגיעה ונרשמה (יום אחרי)", _weekly(SUN_FRI, "14:00", "06:15",
        audience_source="arbox_trial_followup", outcome="converted", days_after=1),
     _template("trial_followup_joined", "{first_name}", "{class_name}", "{staff_member}")),
    ("אחרי אימון ניסיון - הגיעה ולא נרשמה (יום אחרי)", _weekly(SUN_FRI, "14:00", "06:15",
        audience_source="arbox_trial_followup", outcome="not_converted", days_after=1),
     _template("trial_followup_not_joined", "{first_name}", "{class_name}", "{staff_member}")),
    ("אחרי אימון ניסיון - לא הגיעה (יום אחרי)", _weekly(SUN_FRI, "14:00", "06:15",
        audience_source="arbox_trial_followup", outcome="no_show", days_after=1),
     _template("trial_noshow_next_day", "{first_name}")),

    # תזכורות לאימון ניסיון (ללקוחה), לכל סניף בנפרד - כתובת וקישור וויז שונים
    ("תזכורת אימון ניסיון - יום לפני (שיעורי בוקר) - מוצקין", _weekly(SUN_THU, "20:00", "19:45",
        audience_source="arbox_trial_reminder", reminder_timing="day_before", time_filter="before",
        before_hour=12, locations=[MOTZKIN]),
     _template("trial_reminder_tomorrow_motzkin", "{first_name}", "{class_name}", "{start_time}")),
    ("תזכורת אימון ניסיון - יום לפני (שיעורי בוקר) - טירת כרמל", _weekly(SUN_THU, "20:00", "19:45",
        audience_source="arbox_trial_reminder", reminder_timing="day_before", time_filter="before",
        before_hour=12, locations=[TIRA]),
     _template("trial_reminder_tomorrow_tira", "{first_name}", "{class_name}", "{start_time}")),
    ("תזכורת אימון ניסיון - באותו יום (צהריים וערב) - מוצקין", _weekly(SUN_THU, "10:45", "06:15",
        audience_source="arbox_trial_reminder", reminder_timing="same_day", time_filter="after",
        before_hour=12, locations=[MOTZKIN]),
     _template("trial_reminder_today_motzkin", "{first_name}", "{class_name}", "{start_time}")),
    ("תזכורת אימון ניסיון - באותו יום (צהריים וערב) - טירת כרמל", _weekly(SUN_THU, "10:45", "06:15",
        audience_source="arbox_trial_reminder", reminder_timing="same_day", time_filter="after",
        before_hour=12, locations=[TIRA]),
     _template("trial_reminder_today_tira", "{first_name}", "{class_name}", "{start_time}")),

    # תזכורות לאימון ראשון / כללי (ללקוחה)
    ("תזכורת אימון ראשון - יום לפני (שיעורי בוקר)", _weekly(SUN_FRI, "20:00", "19:45",
        audience_source="arbox_lesson_reminder", reminder_timing="day_before", lesson_kind="first",
        send_to="client", time_filter="before", before_hour=12, class_names="", locations=[]),
     _template("first_lesson_tomorrow", "{first_name}", "{start_time}")),
    ("תזכורת אימון ראשון - באותו יום (צהריים וערב)", _weekly(SUN_FRI, "09:00", "08:45",
        audience_source="arbox_lesson_reminder", reminder_timing="same_day", lesson_kind="first",
        send_to="client", time_filter="after", before_hour=12, class_names="", locations=[]),
     _template("first_lesson_today", "{first_name}", "{start_time}")),
    ("תזכורת לאימון - יום לפני (שיעורי בוקר)", _weekly(SUN_FRI, "19:15", "19:00",
        audience_source="arbox_lesson_reminder", reminder_timing="day_before", lesson_kind="all",
        send_to="client", time_filter="before", before_hour=12, class_names="", locations=[]),
     _template("lesson_reminder_tomorrow", "{first_name}", "{class_name}", "{start_time}", "{staff_member}")),
    ("תזכורת לאימון - באותו יום (FITNESS MIX, צהריים וערב)", _weekly([1, 2, 3], "16:00", "15:30",
        audience_source="arbox_lesson_reminder", reminder_timing="same_day", lesson_kind="all",
        send_to="client", time_filter="after", before_hour=12, class_names="FITNESS MIX", locations=[]),
     _template("lesson_reminder_today", "{first_name}", "{class_name}", "{start_time}", "{staff_member}")),

    # נוכחות
    ("דוח נוכחות - האימון הרביעי מתחילת המנוי", _weekly(SUN_FRI, "14:00", "11:15",
        audience_source="arbox_visit_number", visit_number=4),
     _template("newbie_4th_class", "{first_name}", "{class_name}", "{staff_member}", "{visit_count}")),
    ("דוח נוכחות - איך היה באימון (כל 20 אימונים)", _weekly(SUN_FRI, "14:00", "11:15",
        audience_source="arbox_attendance_milestone", milestone_interval=20),
     _template("attendance_every_20", "{first_name}", "{class_name}", "{staff_member}")),
    ("אי נוכחות - 7 ימים בלי שיעורים עתידיים", _weekly(SUN_THU, "10:00", "08:45",
        audience_source="arbox_absence", days_absent=7, future="without"),
     _template("absence_7d", "{first_name}", "{days}")),
    ("אי נוכחות - 14 ימים בלי שיעורים עתידיים", _weekly(SUN_THU, "10:00", "08:45",
        audience_source="arbox_absence", days_absent=14, future="without"),
     _template("absence_14d", "{first_name}", "{days}")),
    ("אי נוכחות - 21 ימים בלי שיעורים עתידיים", _weekly(SUN_THU, "10:00", "08:45",
        audience_source="arbox_absence", days_absent=21, future="without"),
     _template("absence_21d", "{first_name}", "{days}")),
    ("מעקב אימונים - מגמת עלייה", _weekly([6], "14:00", "06:15",
        audience_source="arbox_attendance_trend", trend="up", resend_cooldown_days=28),
     _template("trend_up", "{first_name}", "{prev_count}", "{last_count}")),
    ("מעקב אימונים - מגמת ירידה", _weekly([6], "14:00", "06:15",
        audience_source="arbox_attendance_trend", trend="down", resend_cooldown_days=28),
     _template("trend_down", "{first_name}", "{prev_count}", "{last_count}")),
    ("מעקב אימונים - ללא שינוי", _weekly([6], "14:00", "06:15",
        audience_source="arbox_attendance_trend", trend="even", resend_cooldown_days=28),
     _template("trend_even", "{first_name}", "{last_count}", "{last_count}")),

    # הקפאה, חידוש מנוי, כרטיסייה
    ("סיום הקפאה - בלי שיעורים עתידיים", _weekly(SUN_FRI, "09:00", "06:00",
        audience_source="arbox_hold_ending", days_before=1, future="without"),
     _template("hold_ending_no_classes", "{first_name}", "{days}")),
    ("סיום הקפאה - עם שיעורים עתידיים", _weekly(SUN_FRI, "09:00", "06:00",
        audience_source="arbox_hold_ending", days_before=1, future="with"),
     _template("hold_ending_with_classes", "{first_name}", "{days}", "{class_name}", "{staff_member}")),
    ("תזכורת לחידוש מנוי - 5 ימים לפני הסיום", _weekly(SUN_FRI, "10:00", "06:15",
        audience_source="arbox_membership_expiring", days_before=5),
     _template("membership_renewal_5d", "{first_name}", "{days_left}")),
    ("תזכורת לחידוש כרטיסייה - נותר ניקוב אחד", _weekly(SUN_FRI, "10:00", "06:15",
        audience_source="arbox_expiring_sessions", sessions_left=1, resend_cooldown_days=14),
     _template("punch_card_finished", "{first_name}")),

    # מתעניינים בתהליך
    ("מתעניינים בתהליך - 7 ימים", _weekly(SUN_FRI, "09:00", "06:00",
        audience_source="arbox_leads_in_process", days_since=7, lead_statuses=[]),
     _template("open_lead_7d", "{first_name}")),
    ("מתעניינים בתהליך - 14 ימים", _weekly(SUN_FRI, "09:00", "06:00",
        audience_source="arbox_leads_in_process", days_since=14, lead_statuses=[]),
     _template("open_lead_14d", "{first_name}")),
    ("מתעניינים בתהליך - 21 ימים", _weekly(SUN_FRI, "09:00", "06:00",
        audience_source="arbox_leads_in_process", days_since=21, lead_statuses=[]),
     _template("open_lead_21d", "{first_name}")),
    ("מתעניינים בתהליך - 28 ימים", _weekly(SUN_FRI, "09:00", "06:00",
        audience_source="arbox_leads_in_process", days_since=28, lead_statuses=[]),
     _template("open_lead_28d", "{first_name}")),

    # צוות וניהול
    ("דוח ניהולי מסכם - יומי", _weekly(SUN_FRI, "20:30", "20:15",
        audience_source="arbox_management_summary", period="daily", staff_phone="", staff_name="אפרת"),
     _template("management_summary", "{first_name}", "{leads}", "{joined}", "{left}", "{lost}",
               "{holds_started}", "{holds_ended}", "{trials}", "{active}")),
    ("דוח ניהולי מסכם - חודשי (ב-30 לחודש)", {"schedule_type": "monthly", "day_of_month": 30,
        "time_of_day": "10:15", "stage_time": "10:00", "audience_source": "arbox_management_summary",
        "period": "monthly", "staff_phone": "", "staff_name": "אפרת"},
     _template("management_summary", "{first_name}", "{leads}", "{joined}", "{left}", "{lost}",
               "{holds_started}", "{holds_ended}", "{trials}", "{active}")),
    ("לו\"ז שבועי למאמנות לאישור", _weekly([2], "10:00", "06:15", audience_source="arbox_coach_weekly_schedule"),
     _template("coach_weekly_schedule", "{first_name}", "{weeks}", "{classes_count}", "{schedule_details}")),
    ("תזכורת למאמנות - אימון ניסיון מחר (שיעורי בוקר)", _weekly(SUN_FRI, "20:00", "19:45",
        audience_source="arbox_lesson_reminder", reminder_timing="day_before", lesson_kind="trial",
        send_to="coach", time_filter="before", before_hour=12, class_names="", locations=[]),
     _template("coach_trial_tomorrow", "{first_name}", "{class_name}", "{start_time}", "{client_full_name}")),
    ("תזכורת למאמנות - אימון ניסיון היום (צהריים וערב)", _weekly(SUN_FRI, "12:00", "11:45",
        audience_source="arbox_lesson_reminder", reminder_timing="same_day", lesson_kind="trial",
        send_to="coach", time_filter="after", before_hour=12, class_names="", locations=[]),
     _template("coach_trial_today", "{first_name}", "{class_name}", "{start_time}", "{client_full_name}")),
    ("תזכורת למאמנות - אימון ראשון מחר (שיעורי בוקר)", _weekly(SUN_FRI, "20:00", "19:45",
        audience_source="arbox_lesson_reminder", reminder_timing="day_before", lesson_kind="first",
        send_to="coach", time_filter="before", before_hour=12, class_names="", locations=[]),
     _template("coach_first_lesson_tomorrow", "{first_name}", "{class_name}", "{start_time}", "{client_full_name}")),
    ("תזכורת למאמנות - אימון ראשון היום (צהריים וערב)", _weekly(SUN_FRI, "12:00", "11:45",
        audience_source="arbox_lesson_reminder", reminder_timing="same_day", lesson_kind="first",
        send_to="coach", time_filter="after", before_hour=12, class_names="", locations=[]),
     _template("coach_first_lesson_today", "{first_name}", "{class_name}", "{start_time}", "{client_full_name}")),
]

# הודעות מיידיות: מופעלות מ-webhook של Arbox (כתובת /tasks/arbox-webhook/<אירוע> שצריך לרשום ב-Arbox) או מדף
# הנחיתה. השדות ב-context אחידים (ראו _enrich_arbox_webhook_context ב-webhooks.py)
INSTANT = [
    ("ביטול מנוי (Arbox webhook)", "arbox_cancelled_membership",
     _template("membership_cancelled", "{first_name}", "{membership}", "{end_date}")),
    ("ליד חדש מדף הנחיתה", "landing_page_lead", _template("new_lead_welcome", "{first_name}")),
    ("עדכון סטטוס לליד - ניסיתי להתקשר (Arbox webhook)", "arbox_lead_status_change",
     _template("lead_tried_calling", "{first_name}")),
    ("ליד הועבר לפנייה אבודה (Arbox webhook)", "arbox_lost_lead", _template("lead_closed", "{first_name}")),
    ("ליד הומר ללקוחה - ברוכה הבאה (Arbox webhook)", "arbox_lead_converted",
     _template("welcome_new_member", "{first_name}")),
    ("ביטול שיעור - הודעה למתאמנות (Arbox webhook)", "arbox_cancelled_class",
     _template("class_cancelled", "{first_name}", "{class_name}", "{date}", "{time}")),
    ("ביטול שיעור - הודעה למאמנת (Arbox webhook)", "arbox_cancelled_class_coach",
     _template("class_cancelled_coach", "{first_name}", "{class_name}", "{date}", "{time}")),
    ("החלפת מאמנת - הודעה למאמנת (Arbox webhook)", "arbox_coach_change",
     _template("coach_replacement", "{first_name}", "{date}", "{class_name}", "{time}", "{previous_coach}")),
    ("קביעת פגישה (Arbox webhook)", "arbox_book_session", _template("session_booked_v2", "{meeting}", "{date}", "{time}")),
    ("שינוי פגישה (Arbox webhook)", "arbox_edit_session", _template("session_updated", "{date}", "{time}")),
    ("ביטול פגישה (Arbox webhook)", "arbox_cancel_session", _template("session_cancelled", "{date}", "{time}")),
]

# קיבוץ לכרטיסים כמו ב-Upgrade360: אוטומציות באותה קבוצה מוצגות ככרטיס אחד, והימים ושעות ההורדה/שליחה
# משותפים לכולן (שינוי בכרטיס חל על כל הקבוצה). אוטומציה שלא מופיעה כאן היא קבוצה של עצמה
GROUPS = {
    "יום הולדת - 14 ימים לפני (מנויות פעילות)": "ברכות ימי הולדת לקוחות פעילים",
    "יום הולדת - לקוחות עבר - 14 ימים לפני": "ברכות ימי הולדת לקוחות עבר",
    "יום הולדת - לקוחות עבר - ביום ההולדת": "ברכות ימי הולדת לקוחות עבר",
    "אחרי אימון ניסיון - הגיעה ונרשמה (יום אחרי)": "יום אחרי אימון ניסיון",
    "אחרי אימון ניסיון - הגיעה ולא נרשמה (יום אחרי)": "יום אחרי אימון ניסיון",
    "אחרי אימון ניסיון - לא הגיעה (יום אחרי)": "יום אחרי אימון ניסיון",
    "תזכורת אימון ניסיון - יום לפני (שיעורי בוקר) - מוצקין": "תזכורת יום לפני אימוני ניסיון",
    "תזכורת אימון ניסיון - יום לפני (שיעורי בוקר) - טירת כרמל": "תזכורת יום לפני אימוני ניסיון",
    "תזכורת אימון ניסיון - באותו יום (צהריים וערב) - מוצקין": "תזכורת באותו יום אימוני ניסיון",
    "תזכורת אימון ניסיון - באותו יום (צהריים וערב) - טירת כרמל": "תזכורת באותו יום אימוני ניסיון",
    "דוח נוכחות - האימון הרביעי מתחילת המנוי": "דוח נוכחות",
    "דוח נוכחות - איך היה באימון (כל 20 אימונים)": "דוח נוכחות",
    "אי נוכחות - 7 ימים בלי שיעורים עתידיים": "אי נוכחות ללא שיעורים עתידיים",
    "אי נוכחות - 14 ימים בלי שיעורים עתידיים": "אי נוכחות ללא שיעורים עתידיים",
    "אי נוכחות - 21 ימים בלי שיעורים עתידיים": "אי נוכחות ללא שיעורים עתידיים",
    "מעקב אימונים - מגמת עלייה": "מעקב אימוני לקוח",
    "מעקב אימונים - מגמת ירידה": "מעקב אימוני לקוח",
    "מעקב אימונים - ללא שינוי": "מעקב אימוני לקוח",
    "סיום הקפאה - בלי שיעורים עתידיים": "סיום הקפאה",
    "סיום הקפאה - עם שיעורים עתידיים": "סיום הקפאה",
    "מתעניינים בתהליך - 7 ימים": "מסרים למתעניינים בתהליך",
    "מתעניינים בתהליך - 14 ימים": "מסרים למתעניינים בתהליך",
    "מתעניינים בתהליך - 21 ימים": "מסרים למתעניינים בתהליך",
    "מתעניינים בתהליך - 28 ימים": "מסרים למתעניינים בתהליך",
    # אוטומציות שהיו אצלנו לפני הייבוא
    "לקוחות שעזבו - 14 ימים": "מסרים ללקוחות שעזבו",
    "לקוחות שעזבו - 35 ימים": "מסרים ללקוחות שעזבו",
    "מתעניינים אבודים - 7 ימים": "מסרים למתעניינים אבודים",
    "מתעניינים אבודים - 14 ימים": "מסרים למתעניינים אבודים",
    "מתעניינים אבודים - 21 ימים": "מסרים למתעניינים אבודים",
    "מתעניינים אבודים - 28 ימים": "מסרים למתעניינים אבודים",
    "מתעניינים חדשים שהומרו - 3 ימים": "מסרים למתעניינים חדשים שהומרו",
    "מתעניינים חדשים שהומרו - 14 ימים": "מסרים למתעניינים חדשים שהומרו",
    "אימון ניסיון - לא הגיעו (שבועי)": "מעקב שבועי אחרי אימוני ניסיון",
    "אימון ניסיון - הגיעו ולא המשיכו (שבועי)": "מעקב שבועי אחרי אימוני ניסיון",
}

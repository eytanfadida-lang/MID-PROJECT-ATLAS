import json
import sqlite3

from atlas.data.db import DB_FILE
from atlas.paths import secret

# אוטומציה ראשונה שנזרעת אם הטבלה ריקה - אישור הרשמה לשיעור ניסיון. tenant_id קבוע ל-1 כרגע
# (עסק יחיד), אבל קיים בכל הטבלאות מהיום הראשון כדי שמעבר עתידי למוצר רב-עסקים לא ידרוש שינוי סכמה
_DEFAULT_TRIAL_TEXT_TEMPLATE = (
    "היי {full_name}! 🌸 שיעור הניסיון שלך ב{session_name} אושר - "
    "{date} בשעה {start_time}, {location_name}. מחכים לך!"
)

# אוטומציית webhook אמיתית מ-Arbox (ראו atlas/web/webhooks.py, arbox_webhook) - יורה על *כל*
# הזמנת שיעור ניסיון ב-Arbox בלי קשר למקור (כולל הזמנה ידנית של הצוות, לא רק מהבוט שלנו -
# בניגוד ל-trial_booked). שמות המשתנים תואמים בדיוק ל-payload האמיתי שנלכד ואומת מול Arbox:
# name, event_name, date (DD/MM/YYYY!), time, location_name, coach
_DEFAULT_ARBOX_TRIAL_CLASS_TEXT_TEMPLATE = (
    "היי {name}! 🌸 שיעור הניסיון שלך ב{event_name} אושר - "
    "{date} בשעה {time}, {location_name}. מחכים לך!"
)

# מצב תבנית מאושרת (לא טקסט חופשי) - כי האוטומציה הזו יורה גם על הזמנות שהצוות מזין ישירות
# ב-Arbox בלי שום אינטראקציה עם הבוט, כך שהלקוחה כמעט תמיד **מחוץ** לחלון 24 השעות (ראו
# _is_within_whatsapp_window) - טקסט חופשי פשוט לא היה נשלח במקרים האלה. לא קיימת תבנית
# מתאימה בין 56 התבניות הקיימות מאפגרייד (כולן שיווקיות/לא קשורות). הגרסה הראשונה
# ("trial_class_confirmed", 5 פרמטרים צמודים בלי תיוג) נדחתה ע"י מטא (INVALID_FORMAT) -
# "trial_class_confirmed_v2" (כל שדה מתויג בשורה נפרדת) הוגשה ב-2026-10-14 במקומה - האוטומציה
# נשארת כבויה עד שהיא תאושר בפועל
_DEFAULT_ARBOX_TRIAL_CLASS_ACTION_CONFIG = {
    "mode": "template",
    "template_name": "trial_class_confirmed_v2",
    "template_language": "he",
    "param_templates": ["{name}", "{event_name}", "{date}", "{time}", "{location_name}"],
}

# אוטומציית webhook אמיתית מ-Arbox להקפאת מנוי (ראו atlas/web/webhooks.py, arbox_webhook +
# _enrich_arbox_webhook_context שם ממירה start_date/end_date מ-YYYY-MM-DD ל-DD-MM-YYYY).
# שמות המשתנים תואמים בדיוק ל-payload האמיתי שנלכד ואומת מול Arbox: first_name,
# membership_type_name, start_date, end_date. מצב תבנית מאותה סיבה כמו arbox_trial_class -
# הקפאה יכולה להיעשות ע"י הצוות ישירות ב-Arbox בלי אינטראקציה עם הבוט
_ARBOX_MEMBERSHIP_HOLD_ACTION_CONFIG = {
    "mode": "template",
    "template_name": "membership_hold_confirmed",
    "template_language": "he",
    "param_templates": ["{first_name}", "{membership_type_name}", "{start_date}", "{end_date}"],
}

# אוטומציית webhook אמיתית מ-Arbox לרכישה (ראו atlas/web/webhooks.py, arbox_webhook +
# _enrich_arbox_webhook_context שם גוזרת first_name מ-"name", כי אין שדה נפרד ב-payload).
# יורה על **כל** רכישה (גם פריט קטן בקנטינה, לא רק מנוי - מאומת מול payload אמיתי: "membership_
# type_type": "item" למוצר), ולכן {membership_type} הוא שם הפריט/המנוי הספציפי שנרכש בפועל -
# זה מה ש"מבדיל" בין מנוי למוצר בהודעה (לא שדה נפרד "מנוי/מוצר"), לפי בקשת המשתמשת
_ARBOX_PURCHASE_ACTION_CONFIG = {
    "mode": "template",
    "template_name": "purchase_confirmed",
    "template_language": "he",
    "param_templates": ["{first_name}", "{membership_type}", "{price}"],
}

# אוטומציית webhook אמיתית מ-Arbox להוראת קבע שנכשלה (credit_refusal) - name הוא שם מלא
# (כמו purchase, אין first_name נפרד ב-payload - נגזר ב-_enrich_arbox_webhook_context).
# המשתמשת בחרה הודעה פשוטה עם {first_name} בלבד, למרות שה-payload האמיתי מכיל גם amount/
# card_ends/reason/transaction_attempts_failed - נשארים זמינים ב-context למקרה שתרצה להוסיף
# אותם בעתיד, פשוט לא נמצאים ב-param_templates הנוכחי
_ARBOX_CREDIT_REFUSAL_ACTION_CONFIG = {
    "mode": "template",
    "template_name": "credit_refusal_notice",
    "template_language": "he",
    "param_templates": ["{first_name}"],
}

# אוטומציות webhook אמיתיות מ-Arbox לרשימת המתנה (ראו atlas/web/webhooks.py, arbox_webhook) -
# שני אירועים נפרדים שנתפסו עם payload זהה לחלוטין (אותו id, אותה לקוחה - מעיין נוחונייב,
# Full Power 25/10 17:00) - entry_from_waiting_list כשנרשמת לרשימת ההמתנה, confirm_entry_
# from_waiting_list כשמתפנה לה מקום בפועל. שדות אמיתיים מה-payload: name, phone, event_name,
# date (DD/MM/YYYY), time, coach, time_to_approval (דדליין לאישור המקום, גם הוא DD/MM/YYYY HH:MM),
# app_link. תבניות UTILITY (כמו שאר אישורי ה-webhook) הוגשו למטא (2026-10-26)
_ARBOX_WAITING_LIST_ENTRY_ACTION_CONFIG = {
    "mode": "template",
    "template_name": "waiting_list_entry",
    "template_language": "he",
    "param_templates": ["{name}", "{event_name}", "{date}", "{time}"],
}
_ARBOX_WAITING_LIST_CONFIRMED_ACTION_CONFIG = {
    "mode": "template",
    "template_name": "waiting_list_confirmed",
    "template_language": "he",
    "param_templates": ["{name}", "{event_name}", "{date}", "{time}", "{time_to_approval}"],
}

# קמפיין חד-פעמי: הזמנת לקוחות VIP LIFESTYLE לטיפול ניסיון ב-MATRIX ROLL (ראו שיחה עם
# המשתמשת, 2026-10-18) - לא "קהל חדש" אמיתי, רק שימוש ב-arbox_active_members הקיים עם סינון
# membership_types לארבעת הווריאנטים האמיתיים של VIP LIFESTYLE (מאומת מול הקאש המקומי -
# 2 סניפים × רגיל/הוראת קבע). schedule_type="once" בלי run_at (ראו _compute_schedule_instants
# ב-engine.py) - בכוונה, כדי שלא תישלח במקרה - המשתמשת תקבע תאריך/שעה בעצמה דרך עריכת התזמון
# לפני שתפעיל, בדיוק כמו "תפריטים - שירז" שנוצרה באותו אופן דרך הממשק
_VIP_ROLLER_TRIAL_TRIGGER_CONFIG = {
    "schedule_type": "once",
    "audience_source": "arbox_active_members",
    "membership_types": [
        'VIP LIFESTYLE - טירת כרמל', 'VIP LIFESTYLE - טירת כרמל הו"ק',
        'VIP LIFESTYLE - קרית מוצקין', 'VIP LIFESTYLE - קרית מוצקין הו"ק',
    ],
    "locations": [],
}
_VIP_ROLLER_TRIAL_ACTION_CONFIG = {
    "mode": "template",
    "template_name": "vip_roller_trial_invite",
    "template_language": "he",
    "param_templates": ["{first_name}"],
}

# אוטומציית "חזרה" למתעניינות שלא הגיעו לשיעור ניסיון (ראו arbox_trial_no_show ב-engine.py) -
# נזרעת פעם אחת לבקשת המשתמשת (2026-10-14), עם הנוסח המדויק שהיא נתנה. מצב תבנית (לא טקסט)
# מאותה סיבה כמו arbox_trial_class - קהל שכמעט תמיד מחוץ לחלון 24 השעות. "trial_no_show_winback"
# הוגשה לאישור מטא (MARKETING) באותו תאריך - נזרעת כבויה עד שתאושר ותיבדק
_TRIAL_NO_SHOW_TEMPLATE_NAME = "trial_no_show_winback"
_TRIAL_NO_SHOW_ACTION_CONFIG = {
    "mode": "template",
    "template_name": _TRIAL_NO_SHOW_TEMPLATE_NAME,
    "template_language": "he",
    "param_templates": ["{first_name}"],
}

# אוטומציית "ברכת מילסטון על נוכחות" (ראו arbox_attendance_milestone ב-engine.py) - נזרעת
# פעם אחת לבקשת המשתמשת (2026-10-16), עם הנוסח המדויק שהיא נתנה. מצב תבנית מאותה סיבה כמו
# שאר האוטומציות היומיות - שולחת למחרת (לא באותו יום), אז הלקוחה כמעט תמיד מחוץ לחלון 24
# השעות. "attendance_milestone" הוגשה לאישור מטא (MARKETING) באותו תאריך - נזרעת כבויה
# עד שתאושר ותיבדק
_ATTENDANCE_MILESTONE_TEMPLATE_NAME = "attendance_milestone"
_ATTENDANCE_MILESTONE_ACTION_CONFIG = {
    "mode": "template",
    "template_name": _ATTENDANCE_MILESTONE_TEMPLATE_NAME,
    "template_language": "he",
    "param_templates": ["{first_name}", "{class_name}", "{staff_member}", "{visit_count}"],
}

# מהגרת את 8 האוטומציות שהועתקו מאפגרייד360 (לקוחות שעזבו/מתעניינים אבודים/מתעניינים
# שהומרו) ממצב טקסט למצב תבנית, אחרי שהתבניות המקבילות הוגשו ואושרו ע"י מטא (2026-10-16) -
# אותה סיבה כמו שאר המיגרציות למעלה: קהל שכמעט תמיד מחוץ לחלון 24 השעות. (old_config,
# new_config) לכל אוטומציה - התוכן המקורי הועתק *בדיוק* מה-DB עצמו (לא הוקלד מחדש) כדי
# שההשוואה בהמשך (רק אם איש לא ערך את ההודעה) תהיה מדויקת לחלוטין. churned (14/35 ימים)
# חולקות אותו נוסח בדיוק, ולכן גם אותה תבנית - שתי הכניסות הראשונות כאן
_UPGRADE360_TEXT_TO_TEMPLATE_MIGRATIONS = [
    (
        {'mode': 'text', 'text_template': 'היי {full_name} התגעגענו😊\nשמנו לב שהמנוי שלך הסתיים לפני {days_since}, ורק רציתי להזכיר לך כמה טוב הרגשת כשהיית בתוך שגרה.\nאת חוזרת לעצמך, מקבלת אנרגיה וביטחון, והגוף מגיב מהר כשנכנסים שוב למסלול.\nאנחנו יודעות, החלק הכי קשה באימון הוא לא הסט האחרון של הסקוואטים... אלא הרגע הזה שצריך להחליט ללבוש בגדי ספורט ולצאת מהבית.\nמה את אומרת , רלוונטי שנרשום אותך לאימון השבוע?'},
        {'mode': 'template', 'template_name': 'churned_winback', 'template_language': 'he', 'param_templates': ['{full_name}', '{days_since}']},
    ),
    (
        {'mode': 'text', 'text_template': 'היי {full_name} התגעגענו😊\nשמנו לב שהמנוי שלך הסתיים לפני {days_since}, ורק רציתי להזכיר לך כמה טוב הרגשת כשהיית בתוך שגרה.\nאת חוזרת לעצמך, מקבלת אנרגיה וביטחון, והגוף מגיב מהר כשנכנסים שוב למסלול.\nאנחנו יודעות, החלק הכי קשה באימון הוא לא הסט האחרון של הסקוואטים... אלא הרגע הזה שצריך להחליט ללבוש בגדי ספורט ולצאת מהבית.\nמה את אומרת , רלוונטי שנרשום אותך לאימון השבוע?'},
        {'mode': 'template', 'template_name': 'churned_winback', 'template_language': 'he', 'param_templates': ['{full_name}', '{days_since}']},
    ),
    (
        {'mode': 'text', 'text_template': 'היי {full_name}? מה שלומך ?🥰\nראינו שהתעניינת אצלנו לאחרונה בסטודיו ולא נרשמת! לכן שולחים לך במתנה 3 כללי ברזל *לבחירת הסטודיו המושלם עבורך*🤩\n*כלל ברזל 1: יחס אישי*- יש לבחור את הסטודיו שתרגישי בו בבית! זה יגרום לך להתמיד לטווח הארוך ויהפוך את חווית האימון למהנה הרבה יותר! מקום עם מעטפת שלמה גם מעבר לאימונים שיתנו לך את כל הכלים על מנת להצליח.\n*כלל ברזל 2: מקצועיות*- לבחור את הסטודיו שבו יהיו מאמנות מקצועיות עם ידע וניסיון, שידעו להתאים את רמת הקושי באימון אלייך בצורה נכונה על מנת למקסם תוצאות ובעיקר כדי להימנע מפציעות מיותרות!\n*כלל ברזל 3: המטרות שלך*- לפני שתרשמי יש לחשוב מה המטרה שלך ?! ומה את רוצה להכניס לשגרת האימונים שלך?\nיש להירשם לסטודיו שייתן מענה על הצרכים האישיים שלך מכל הבחינות! \n*לסיכום* יש המון סטודיואים, לכל אחד יש את הייחודיות שלו ויש לבחור את המקום המושלם עבורך!\n*בהצלחה*  \nנשמח לראות אותך אצלנו 💪🏾 צוות סטודיו אפרת רוזנברג 💕'},
        {'mode': 'template', 'template_name': 'lost_lead_7d', 'template_language': 'he', 'param_templates': ['{full_name}']},
    ),
    (
        {'mode': 'text', 'text_template': 'היי {full_name} מה נשמע❤️\n*כמה פעמים רצית להתחיל להתאמן וזה לא יצא לפועל?*\nמניסיון של מעל 10 שנים בתחום הכושר אנחנו יודעים כמה קשה לעשות את הצעד הראשון ולכן רוצים לתת לך *3 טיפים* להצליח להתחיל!\n💥 *טיפ 1*:*פשוט להתחיל*- בלי לחשוב פעמיים ובלי לחכות לאחרי החגים/חופש גדול או כל תירוץ אחר! הכי פשוט שיש- להרים טלפון להירשם ולהגיע!\n💥 *טיפ 2*:*להפסיק לספר לעצמך סיפורים*- אנחנו שומעים המון את האמרות הבאות: "זה לא מתאים לי ,קודם ארזה כמה קילו ואכנס לכושר ואז ארשם לסטודיו"- ההפך הוא הנכון! נרשמים לסטודיו על מנת להשיג את הדברים הללו והסטודיו ילווה אותך יד ביד בצורה איכותית נכונה ומבוקרת!\n*טיפ 3: לא לחכות לחבר/ה*- מסכימים לגמרי שיותר כיף להתאמן עם חברים! אבל אין לתלות את התחלת התהליך שלכם בחבר/ה שלכם!\nלהיפך תתחילו בלעדיהם ותראו שהם יצטרפו אליכם במהרה!\n*אז אם עדיין לא התחלת זה הזמן*❤️'},
        {'mode': 'template', 'template_name': 'lost_lead_14d', 'template_language': 'he', 'param_templates': ['{full_name}']},
    ),
    (
        {'mode': 'text', 'text_template': 'היי {full_name}❤️\n*כמה חשוב זה לעשות ספורט ולשמור על אורח חיים בריא!*\nלכן שולחים לך *3 כללי ברזל* לראיית תוצאות והתדמה באימונים💪🏻\n💥 *כלל ברזל 1*:\nיש לקבוע את האימונים מראש! \nיש לשריין לעצמך את האימונים שיש לבצע ובנוסף להגדיר אותם ביומן האישי ממש כמו פגישה שקבעת!\nלא רואים סיבה לבטל פגישה שהיא נטו השקעה בך ובגוף שלך!\n💥 *כלל ברזל 2*-\nגיוון האימונים שמבצעים!\nיש מלא סוגים שונים של אימונים וכל אימון הוא עולם ומלואו עם יתרונות שונים, שילוב נכון של סוגי אימונים ישרת אותך לתוצאות איכותיות יותר, לגיוון שיגרום לך להתמיד לאורך זמן וגם לניהול עומסים נכון שימנע לך פציעות!\n💥 *כלל ברזל 3*:\nהצבת מטרות שאותן רוצים להשיג!\nמטרות שיתנו לך דרייב ומוטיבציה להתמיד ולהגשים אותן!\nתמיד לזכור! גם מסע ארוך מתחיל בצעד אחד קטן והגשמת מטרה אחת קטנה!\n*בהצלחה* ❤️'},
        {'mode': 'template', 'template_name': 'lost_lead_21d', 'template_language': 'he', 'param_templates': ['{full_name}']},
    ),
    (
        {'mode': 'text', 'text_template': 'היי {full_name} מה נשמע❤️\nמכיוון שהתעניינת אצלנו בעבר אנחנו נותנים במתנה *ל10 הנרשמים הראשונים עד סוף החודש חודש ראשון ב50 אחוז הנחה*🥳\nנשמח לראותך אצלנו בסטודיו וביחד אתך להשיג את כל המטרות שלך💪🏻\nבמידה ורלוונטי יש לשלוח לנו הודעה למספר הזה או להתקשר❤️'},
        {'mode': 'template', 'template_name': 'lost_lead_28d', 'template_language': 'he', 'param_templates': ['{full_name}']},
    ),
    (
        {'mode': 'text', 'text_template': 'היי {full_name} ❤️ מה שלומך?\n\n*רצינו לעצור רגע ולהגיד לך שאנחנו שמחות שבחרת בעצמך והצטרפת אלינו לסטודיו.* אנחנו יודעות שהתחלות יכולות להיות מרגשות ומאתגרות, לכן חשוב לנו שתרגישי כאן בבית מהרגע הראשון.\nיש לנו 3 טיפים חשובים:\n\n🎯*רק את מול עצמך:* אל תסתכלי לצדדים. המטרה היא להיות טובה יותר מהגרסה של עצמך מאתמול.\n🔥*אל תעצרי כשקצת תפוס:* ההתחלה מאתגרת, אבל זה סימן שהגוף משתנה. עוד רגע וזה הופך להנאה.\n🗣️*דברי איתנו:* אנחנו כאן לכל שאלה, קושי או שיתוף. יחד נגיע ליעדים שלך!.\n\nמחכות לך באימון הקרוב עם המון אהבה,\nצוות סטודיו אפרת רוזנברג 💕\n\n*נשמח שתצטרפי לקבוצת העדכונים והטיפים שלנו:*\nסניף מוצקין: https://chat.whatsapp.com/IA7DoKI3dX70CLkQUP2tLQ\nסניף טירת כרמל: https://chat.whatsapp.com/3bVaTsRYw7XJYB4d0Kqyix'},
        {'mode': 'template', 'template_name': 'converted_3d', 'template_language': 'he', 'param_templates': ['{full_name}']},
    ),
    (
        {'mode': 'text', 'text_template': 'היי {full_name}❤️\nשולחים לך 3 כללי ברזל לראיית תוצאות והתמדה באימונים בסטודיו💪🏻\n💥 *כלל ברזל 1*:\nלהשתדל לקבוע את האימונים מראש!\nלוז האימונים מעודכן תמיד באפליקציה, יש לשריין לעצמך את האימונים שהכי בא לך להגיע אליהם ובנוסף להגדיר אותם ביומן האישי ממש כמו פגישה שקבעת!\nלא רואים סיבה לבטל פגישה שהיא נטו השקעה בך ובגוף שלך!\n💥 *כלל ברזל 2*-\nגיוון האימונים אליהם נרשמים!\nהסטודיו מציע סוגים שונים של אימונים שכל אחד מהם הוא עולם ומלואו עם יתרונות שונים, שילוב נכון של סוגי האימונים ישרת אותך לתוצאות איכותיות יותר, לגיוון שיגרום לך להתמיד לאורך זמן וגם לניהול עומסים נכון שימנע לך פציעות!\n💥 *כלל ברזל 3*:\nהצבת מטרות שאותן רוצים להשיג!\nמטרות שיתנו לך דרייב ומוטיבציה להתמיד ולהגשים אותן!\nתמיד לזכור! גם מסע ארוך מתחיל בצעד אחד קטן והגשמת מטרה אחת קטנה!\n*בהצלחה* ❤️'},
        {'mode': 'template', 'template_name': 'converted_14d', 'template_language': 'he', 'param_templates': ['{full_name}']},
    ),
]


# אחראית על החיבור למסד הנתונים ועל יצירת טבלאות מנוע האוטומציות - automations (הגדרת "מתי
# לעשות מה"), automation_steps (הפעולות המסודרות של כל אוטומציה, עם השהייה אופציונלית),
# due_actions (תור הפעולות הממתינות/שבוצעו - גם פעולה מיידית עוברת דרך הטבלה הזו, לא רק
# מושהות), automation_executions (יומן ביקורת קבוע, לצפייה/דיבוג - ראו customer_bot_message_db.py
# לאותו אידיום בדיוק)
class AutomationDB:
    def __init__(self, db_file=DB_FILE):
        self.db_file = db_file
        self.conn = self._connect()

    def _connect(self):
        conn = sqlite3.connect(self.db_file)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS automations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id INTEGER NOT NULL DEFAULT 1,
                name TEXT NOT NULL,
                trigger_type TEXT NOT NULL,
                trigger_config TEXT,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_automations_trigger ON automations(trigger_type, enabled)"
        )
        self._ensure_automations_columns(conn)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS automation_steps (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                automation_id INTEGER NOT NULL,
                step_order INTEGER NOT NULL,
                delay_minutes INTEGER NOT NULL DEFAULT 0,
                action_type TEXT NOT NULL,
                action_config TEXT
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_automation_steps_automation ON automation_steps(automation_id)"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS due_actions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id INTEGER NOT NULL DEFAULT 1,
                automation_id INTEGER NOT NULL,
                step_id INTEGER NOT NULL,
                target_phone TEXT NOT NULL,
                target_lead_id INTEGER,
                context TEXT,
                run_after TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                claimed_at TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_due_actions_status_run_after ON due_actions(status, run_after)"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS automation_executions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                due_action_id INTEGER,
                automation_id INTEGER NOT NULL,
                target_phone TEXT NOT NULL,
                status TEXT NOT NULL,
                channel TEXT NOT NULL,
                detail TEXT,
                created_at TEXT NOT NULL
            )
        """)
        self._ensure_execution_columns(conn)
        # רשימת נמענים ידנית - לאוטומציות מתוזמנות (trigger_type='scheduled', למשל סקר/תזכורת
        # תקופתית) שלא קשורות לאירוע ספציפי של לקוח/ליד בודד, ולכן אין להן "phone" שמגיע
        # מנקודת חיבור כמו trial_booked - מי שמקבל אותן נבחר ידנית מראש דרך הממשק
        conn.execute("""
            CREATE TABLE IF NOT EXISTS automation_recipients (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                automation_id INTEGER NOT NULL,
                phone TEXT NOT NULL,
                full_name TEXT,
                created_at TEXT NOT NULL
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_automation_recipients_automation "
            "ON automation_recipients(automation_id)"
        )
        # רשימת החרגה גלובלית (לא פר-אוטומציה - אותה רשימה משותפת לכל האוטומציות המתוזמנות
        # בחשבון, בהתאם לדפוס שראינו ב-Upgrade360) - מספרים שלעולם לא יקבלו שום הודעה
        # מתוזמנת, גם אם הם ברשימת הנמענים (automation_recipients) של אוטומציה כלשהי -
        # נבדקת ב-process_scheduled_automations בזמן ה"הורדה"/שליחה
        conn.execute("""
            CREATE TABLE IF NOT EXISTS global_blacklist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id INTEGER NOT NULL DEFAULT 1,
                phone TEXT NOT NULL,
                full_name TEXT,
                created_at TEXT NOT NULL
            )
        """)
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_global_blacklist_unique "
            "ON global_blacklist(tenant_id, phone)"
        )
        # היסטוריית תוכן הודעה פר-step - רשומה חדשה בכל שמירה בפועל (ראו update_step
        # ב-automation_repository.py), כדי שאפשר יהיה "לחזור" לנוסח שנשלח בעבר (למשל
        # ברשימת תפוצה כללית שמשתנה מדי שבוע - ראו list.html) בלי להקליד אותו מחדש
        conn.execute("""
            CREATE TABLE IF NOT EXISTS automation_message_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                step_id INTEGER NOT NULL,
                text_template TEXT NOT NULL,
                saved_at TEXT NOT NULL
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_automation_message_history_step "
            "ON automation_message_history(step_id)"
        )
        self._seed_default_automation(conn)
        self._seed_arbox_trial_class_automation(conn)
        self._seed_arbox_membership_hold_automation(conn)
        self._seed_arbox_purchase_automation(conn)
        self._seed_arbox_credit_refusal_automation(conn)
        self._seed_arbox_waiting_list_entry_automation(conn)
        self._seed_arbox_waiting_list_confirmed_automation(conn)
        self._seed_vip_roller_trial_automation(conn)
        self._seed_trial_no_show_automation(conn)
        self._seed_trial_no_show_winback_manual_campaign(conn)
        self._seed_vip_inactive_winback_manual_campaign(conn)
        self._seed_tira_koach_room_manual_campaign(conn)
        self._seed_studio_closure_manual_campaign(conn)
        self._seed_expired_membership_winback_manual_campaign(conn)
        self._seed_inactive_master_winback_manual_campaign(conn)
        self._seed_inactive_gold_motzkin_manual_campaign(conn)
        self._seed_strength_room_master_upgrade_manual_campaign(conn)
        self._seed_attendance_milestone_automation(conn)
        self._seed_branch_group_automation(conn)
        self._seed_expired_members_winback_1dec_campaign(conn)
        self._resume_expired_members_winback_1dec_campaign(conn)
        # 2.12.26: שתי רשימות ידניות של אימוני ניסיון (קבצי CSV מהמשתמש). מי שמופיעה בשתיהן נשארה רק ב"הגיעו".
        # נבדק מול Arbox באותו יום: לאף אחת משתי הרשימות אין מנוי פעיל
        self._seed_template_list_campaign(
            conn, "אימון ניסיון - לא הגיעו - 2.12.26", ".winback_trial_noshow_2dec_recipients.json",
            "trial_no_show_invite", "2026-12-02T18:00",
        )
        self._seed_template_list_campaign(
            conn, "אימון ניסיון - הגיעו ולא נרשמו - 2.12.26", ".winback_trial_came_2dec_recipients.json",
            "trial_no_show_winback", "2026-12-02T18:00",
        )
        # 17.12.26: לידים שקיבלו פרטים על הסטודיו / תוכנית VIP (ייצוא לידים מ-15.12), בלי מנויות פעילות
        self._seed_template_list_campaign(
            conn, "לידים שקיבלו פרטים - מוטיבציה - 17.12.26", ".winback_leads_details_17dec_recipients.json",
            "lead_details_motivation2", "2026-12-17T18:00",
        )
        # 17.12.26: לידים בסטטוס "היא תחזור אלינו" (ייצוא לידים מ-17.12), בלי מנויות פעילות ובלי מי שבקמפיין של 18:00
        self._seed_template_list_campaign(
            conn, "לידים שאמרו שיחזרו - תזכורת - 17.12.26", ".winback_leads_callback_recipients.json",
            "lead_said_will_return", "2026-12-17T19:30",
        )
        # 20-21.12.26: מנויות שהמנוי שלהן הסתיים בין 1.1.26 ל-1.7.26 ולא פעילות היום (564, שורה לכל טלפון),
        # בשתי מנות - הסיומים האחרונים (אפריל-יולי) היום ב-18:00, והשאר (ינואר-אפריל) מחר ב-8:30
        self._seed_template_list_campaign(
            conn, "חזרה למנויות ינואר-יולי 26 - מנה 1 - 20.12.26", ".winback_expired_h1_20dec_recipients.json",
            "member_longtime_winback", "2026-12-20T18:00",
        )
        self._seed_template_list_campaign(
            conn, "חזרה למנויות ינואר-יולי 26 - מנה 2 - 21.12.26", ".winback_expired_h1_21dec_recipients.json",
            "member_longtime_winback", "2026-12-21T08:30",
        )
        # 27.12.26: מנויות שהמנוי שלהן הסתיים בין 1.7.26 ל-1.12.26 ולא פעילות היום (365, שורה לכל טלפון),
        # בלי מי שכבר קיבלה את הקמפיין של 20-21.12. רשימת ההחרגה מסוננת בזמן השליחה
        self._seed_template_list_campaign(
            conn, "חזרה למנויות יולי-דצמבר 26 - 27.12.26", ".winback_expired_h2_27dec_recipients.json",
            "member_longtime_winback", "2026-12-27T08:30",
        )
        # 28-30.12.26: לקוחות שהמנוי האחרון שלהן הסתיים ב-2023 ולא פעילות היום (942, שורה לכל טלפון),
        # בלי מי שכבר קיבלה את הקמפיין של 21.12, בשלוש מנות. רשימת ההחרגה מסוננת בזמן השליחה
        for _day in ("28", "29", "30"):
            self._seed_template_list_campaign(
                conn, f"חזרה ללקוחות 2023 - {_day}.12.26", f".winback_2023_{_day}dec_recipients.json",
                "member_2023_winback", f"2026-12-{_day}T08:30",
            )
        # 1.1.27: הגיעו לאימון ניסיון 20.12-1.1 ולא נרשמו (18, בלי מי שקיבלה את trial_no_show_winback ב-2.12)
        self._seed_template_list_campaign(
            conn, "אימון ניסיון - הגיעו ולא נרשמו - 1.1.27", ".winback_trial_came_1jan_recipients.json",
            "trial_came_followup_v2", "2027-01-01T12:00",
        )
        self._seed_trial_followup_automations(conn)
        self._seed_upgrade360_catalog(conn)
        self._apply_blacklist_additions(conn)
        self._migrate_upgrade360_automations_to_templates(conn)
        return conn

    # מספרים שביקשו הסרה ולא נכנסו אוטומטית (למשל "בבקשה הסר" לפני שהזיהוי הורחב, 3/12/2026) - נוספים
    # לרשימת ההחרגה מקובץ מקומי שלא בגיט ([[phone, name], ...]), כי הריפו ציבורי. INSERT OR IGNORE - בטוח להריץ שוב
    @staticmethod
    def _apply_blacklist_additions(conn):
        import datetime

        try:
            additions = json.loads(secret(".winback_blacklist_additions.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        now = datetime.datetime.now().isoformat(timespec="seconds")
        conn.executemany(
            "INSERT OR IGNORE INTO global_blacklist (tenant_id, phone, full_name, created_at) VALUES (1, ?, ?, ?)",
            [(phone, name, now) for phone, name in additions],
        )
        conn.commit()

    # מיגרציה קלה: מוסיפה את last_run_at אם עוד לא קיימת - מתי לאחרונה אוטומציה מתוזמנת
    # (trigger_type='scheduled') הופעלה בפועל, כדי שלא תופעל פעמיים לאותה הזדמנות (ראו
    # atlas/automations/engine.py, process_scheduled_automations)
    @staticmethod
    def _ensure_automations_columns(conn):
        columns = {row[1] for row in conn.execute("PRAGMA table_info(automations)").fetchall()}
        if "last_run_at" not in columns:
            conn.execute("ALTER TABLE automations ADD COLUMN last_run_at TEXT")
        # מחיקה מהממשק היא "רכה" (deleted_at), לא DELETE אמיתי - פונקציות ה-_seed_* למטה זורעות
        # אוטומציה מחדש אם אין שורה עם אותו trigger_type/שם, כך שמחיקה אמיתית הייתה "חוזרת" ב-Reload
        # הבא. השורה נשארת גם כדי שהיסטוריית ההרצות (automation_executions) לא תתייתם
        if "deleted_at" not in columns:
            conn.execute("ALTER TABLE automations ADD COLUMN deleted_at TEXT")
        # מתג "שליחה" (enabled הוא מתג "הורדה"): הורדה בלי שליחה = הרשימה נשלפת ונרשמת ביומן כ-preview בלי לשלוח
        if "send_enabled" not in columns:
            conn.execute("ALTER TABLE automations ADD COLUMN send_enabled INTEGER NOT NULL DEFAULT 1")

    # wamid: מזהה ההודעה שהוחזר מוואטסאפ בזמן השליחה - מפתח לקישור חזרה לעדכוני סטטוס משלוח
    # (webhook נפרד, ראו extract_status_updates ב-whatsapp/bot.py). delivery_status:
    # sent/delivered/read/failed, מתעדכן ע"י אותו webhook - None עד עדכון ראשון/להרצות ישנות
    @staticmethod
    def _ensure_execution_columns(conn):
        columns = {row[1] for row in conn.execute("PRAGMA table_info(automation_executions)").fetchall()}
        new_columns = {"wamid": "TEXT", "delivery_status": "TEXT"}
        for name, column_type in new_columns.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE automation_executions ADD COLUMN {name} {column_type}")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_automation_executions_wamid ON automation_executions(wamid)"
        )

    # זורעת אוטומציה ברירת-מחדל אחת (אישור שיעור ניסיון) רק אם טבלת automations ריקה -
    # אותו אידיום בדיוק כמו DEFAULT_STATUSES ב-atlas/data/lead_db.py
    @staticmethod
    def _seed_default_automation(conn):
        import datetime

        has_rows = conn.execute("SELECT COUNT(*) FROM automations").fetchone()[0]
        if has_rows:
            return
        now = datetime.datetime.now().isoformat(timespec="seconds")
        cursor = conn.execute(
            "INSERT INTO automations (tenant_id, name, trigger_type, trigger_config, enabled, "
            "created_at, updated_at) VALUES (1, ?, ?, NULL, 1, ?, ?)",
            ("אישור הרשמה לשיעור ניסיון", "trial_booked", now, now),
        )
        automation_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO automation_steps (automation_id, step_order, delay_minutes, action_type, "
            "action_config) VALUES (?, 1, 0, 'send_whatsapp_message', ?)",
            (automation_id, json.dumps({"mode": "text", "text_template": _DEFAULT_TRIAL_TEXT_TEMPLATE})),
        )
        conn.commit()

    # זורעת את אוטומציית ה-webhook arbox_trial_class אם עוד לא קיימת (בדיקה לפי trigger_type
    # ספציפי, לא "הטבלה ריקה" כמו _seed_default_automation - כי trial_booked כבר קיימת אצל
    # רוב המשתמשים, אז הטבלה כבר לא ריקה). נזרעת **כבויה** (enabled=0) בכוונה - פעילה יחד
    # עם trial_booked תגרום לשתי הודעות אישור כשההזמנה דרך הבוט (ראו התוכנית/השיחה עם אפרת
    # לגבי ההחלטה אם לכבות את trial_booked הישנה) - המשתמש צריך להפעיל ידנית אחרי שמחליטים.
    # אם היא כבר קיימת - מהגרת אותה ממצב טקסט (ברירת המחדל הישנה) למצב תבנית, אבל **רק** אם
    # איש לא ערך אותה בינתיים (עדיין בדיוק הטקסט המקורי) - כדי לא לדרוס עריכה ידנית של המשתמש
    @staticmethod
    def _seed_arbox_trial_class_automation(conn):
        import datetime

        row = conn.execute(
            "SELECT id FROM automations WHERE trigger_type = 'arbox_trial_class'"
        ).fetchone()
        if row:
            automation_id = row[0]
            step_row = conn.execute(
                "SELECT id, action_config FROM automation_steps WHERE automation_id = ?",
                (automation_id,),
            ).fetchone()
            if step_row:
                step_id, action_config_json = step_row
                # משווים כ-dict מפוענח, לא כמחרוזת - ה-JSON המקורי שנשמר כאן (מהגרסה
                # הראשונה של _seed_arbox_trial_class_automation, לפני התוספת הזו) נשמר בלי
                # ensure_ascii=False (ברירת המחדל), אז מופיע ב-DB עם \uXXXX ולא עברית
                # גולמית - השוואת מחרוזות ישירה מול json.dumps(..., ensure_ascii=False) החדש
                # שלנו **אף פעם לא הייתה תואמת**, והמיגרציה לא רצה בפועל על אף התקנה קיימת
                # (התגלה אחרי שבדקנו ישירות מול פרודקשן וראינו שהיא נשארה בלי שינוי)
                try:
                    current_config = json.loads(action_config_json)
                except (ValueError, TypeError):
                    current_config = None
                unmigrated_text_default = {"mode": "text", "text_template": _DEFAULT_ARBOX_TRIAL_CLASS_TEXT_TEMPLATE}
                # "trial_class_confirmed" (בלי _v2) נדחתה ע"י מטא (INVALID_FORMAT) אחרי
                # שהמיגרציה הראשונה הזו כבר רצה על חלק מהמשתמשים - מהגרים גם אותם לגרסה
                # החדשה, שוב רק אם איש לא ערך את הפרמטרים בינתיים
                rejected_template_default = dict(
                    _DEFAULT_ARBOX_TRIAL_CLASS_ACTION_CONFIG, template_name="trial_class_confirmed"
                )
                if current_config in (unmigrated_text_default, rejected_template_default):
                    conn.execute(
                        "UPDATE automation_steps SET action_config = ? WHERE id = ?",
                        (json.dumps(_DEFAULT_ARBOX_TRIAL_CLASS_ACTION_CONFIG, ensure_ascii=False), step_id),
                    )
                    conn.commit()
            return
        now = datetime.datetime.now().isoformat(timespec="seconds")
        cursor = conn.execute(
            "INSERT INTO automations (tenant_id, name, trigger_type, trigger_config, enabled, "
            "created_at, updated_at) VALUES (1, ?, ?, NULL, 0, ?, ?)",
            ("אישור שיעור ניסיון (Arbox webhook)", "arbox_trial_class", now, now),
        )
        automation_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO automation_steps (automation_id, step_order, delay_minutes, action_type, "
            "action_config) VALUES (?, 1, 0, 'send_whatsapp_message', ?)",
            (automation_id, json.dumps(_DEFAULT_ARBOX_TRIAL_CLASS_ACTION_CONFIG, ensure_ascii=False)),
        )
        conn.commit()

    # זורעת פעם אחת את אוטומציית webhook הקפאת מנוי (ראו _ARBOX_MEMBERSHIP_HOLD_ACTION_CONFIG
    # למעלה) - אותו דפוס בדיוק כמו _seed_arbox_trial_class_automation (trigger_type ייעודי,
    # לא נבדקת/נזרעת דרך trigger_config.audience_source)
    @staticmethod
    def _seed_arbox_membership_hold_automation(conn):
        import datetime

        exists = conn.execute(
            "SELECT 1 FROM automations WHERE trigger_type = 'arbox_membership_hold'"
        ).fetchone()
        if exists:
            return
        now = datetime.datetime.now().isoformat(timespec="seconds")
        cursor = conn.execute(
            "INSERT INTO automations (tenant_id, name, trigger_type, trigger_config, enabled, "
            "created_at, updated_at) VALUES (1, ?, ?, NULL, 0, ?, ?)",
            ("אישור הקפאת מנוי (Arbox webhook)", "arbox_membership_hold", now, now),
        )
        automation_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO automation_steps (automation_id, step_order, delay_minutes, action_type, "
            "action_config) VALUES (?, 1, 0, 'send_whatsapp_message', ?)",
            (automation_id, json.dumps(_ARBOX_MEMBERSHIP_HOLD_ACTION_CONFIG, ensure_ascii=False)),
        )
        conn.commit()

    # זורעת פעם אחת את אוטומציית webhook הרכישה (ראו _ARBOX_PURCHASE_ACTION_CONFIG למעלה) -
    # אותו דפוס בדיוק כמו _seed_arbox_membership_hold_automation
    @staticmethod
    def _seed_arbox_purchase_automation(conn):
        import datetime

        exists = conn.execute(
            "SELECT 1 FROM automations WHERE trigger_type = 'arbox_purchase'"
        ).fetchone()
        if exists:
            return
        now = datetime.datetime.now().isoformat(timespec="seconds")
        cursor = conn.execute(
            "INSERT INTO automations (tenant_id, name, trigger_type, trigger_config, enabled, "
            "created_at, updated_at) VALUES (1, ?, ?, NULL, 0, ?, ?)",
            ("אישור רכישה (Arbox webhook)", "arbox_purchase", now, now),
        )
        automation_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO automation_steps (automation_id, step_order, delay_minutes, action_type, "
            "action_config) VALUES (?, 1, 0, 'send_whatsapp_message', ?)",
            (automation_id, json.dumps(_ARBOX_PURCHASE_ACTION_CONFIG, ensure_ascii=False)),
        )
        conn.commit()

    # קמפיין חד-פעמי (2026-12-01) ל-21 מנויות שהמנוי שלהן הסתיים - תבנית "member_expired1" (MARKETING,
    # מאושרת). הריפו ציבורי, אז הנמענות נטענות מקובץ מקומי שלא בגיט (.winback_*.json); בלי הקובץ - לא נזרע.
    # נוצר פעיל (המשתמש ביקש לשלוח מיד), ויוצא בהרצה הקרובה של /tasks/automations-run
    @staticmethod
    def _seed_expired_members_winback_1dec_campaign(conn):
        import datetime

        name = "חזרה למנויות שפג תוקפן - 1.12.26"
        if conn.execute("SELECT 1 FROM automations WHERE name = ?", (name,)).fetchone():
            return
        try:
            recipients = json.loads(secret(".winback_expired_1dec_recipients.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return

        action_config = {
            "mode": "template",
            "template_name": "member_expired1",
            "template_language": "he",
            "param_templates": ["{first_name}"],
        }
        now = datetime.datetime.now().isoformat(timespec="seconds")
        trigger_config = {"schedule_type": "once", "run_at": "2026-12-01T13:00"}
        cursor = conn.execute(
            "INSERT INTO automations (tenant_id, name, trigger_type, trigger_config, enabled, "
            "created_at, updated_at) VALUES (1, ?, 'scheduled', ?, 1, ?, ?)",
            (name, json.dumps(trigger_config, ensure_ascii=False), now, now),
        )
        automation_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO automation_steps (automation_id, step_order, delay_minutes, action_type, "
            "action_config) VALUES (?, 1, 0, 'send_whatsapp_message', ?)",
            (automation_id, json.dumps(action_config, ensure_ascii=False)),
        )
        for phone, full_name in recipients:
            conn.execute(
                "INSERT INTO automation_recipients (automation_id, phone, full_name, created_at) "
                "VALUES (?, ?, ?, ?)",
                (automation_id, phone, full_name, now),
            )
        conn.commit()

    # קמפיין חד-פעמי לרשימה ידנית: תבנית מאושרת עם {first_name} בלבד, נשלח ב-run_at (שעון ישראל).
    # הריפו ציבורי, אז הנמענות נטענות מקובץ מקומי שלא בגיט ([[phone, name], ...]); בלי הקובץ - לא נזרע.
    # בדיקת קיום לפי שם, אז אחרי שנזרע (וגם אם נמחק מהממשק) לא נוצר שוב
    @staticmethod
    def _seed_template_list_campaign(conn, name, recipients_file, template_name, run_at):
        import datetime

        if conn.execute("SELECT 1 FROM automations WHERE name = ?", (name,)).fetchone():
            return
        try:
            recipients = json.loads(secret(recipients_file).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return

        action_config = {
            "mode": "template",
            "template_name": template_name,
            "template_language": "he",
            "param_templates": ["{first_name}"],
        }
        now = datetime.datetime.now().isoformat(timespec="seconds")
        trigger_config = {"schedule_type": "once", "run_at": run_at}
        cursor = conn.execute(
            "INSERT INTO automations (tenant_id, name, trigger_type, trigger_config, enabled, "
            "created_at, updated_at) VALUES (1, ?, 'scheduled', ?, 1, ?, ?)",
            (name, json.dumps(trigger_config, ensure_ascii=False), now, now),
        )
        automation_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO automation_steps (automation_id, step_order, delay_minutes, action_type, "
            "action_config) VALUES (?, 1, 0, 'send_whatsapp_message', ?)",
            (automation_id, json.dumps(action_config, ensure_ascii=False)),
        )
        conn.executemany(
            "INSERT INTO automation_recipients (automation_id, phone, full_name, created_at) VALUES (?, ?, ?, ?)",
            [(automation_id, phone, full_name, now) for phone, full_name in recipients],
        )
        conn.commit()

    # השלמה חד-פעמית: הריצה של הקמפיין למעלה נקטעה ע"י Reload באמצע (1.12, יצאו 2 מתוך 21) ו-last_run_at
    # כבר סומן, אז השאר לא היו נשלחים לעולם. יוצרת due_action 'pending' רק לנמענות שאין להן עדיין due_action
    # באוטומציה הזו (מי שכבר קיבלה לא תקבל שוב) - process_due_actions שולח אותן בהרצה הבאה
    @staticmethod
    def _resume_expired_members_winback_1dec_campaign(conn):
        import datetime

        row = conn.execute(
            "SELECT id, last_run_at FROM automations WHERE name = ?", ("חזרה למנויות שפג תוקפן - 1.12.26",)
        ).fetchone()
        if not row or not row[1] or not row[1].startswith("2026-12-01"):
            return
        automation_id = row[0]
        step = conn.execute(
            "SELECT id FROM automation_steps WHERE automation_id = ? ORDER BY step_order LIMIT 1", (automation_id,)
        ).fetchone()
        if not step:
            return
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")  # שני תהליכים שעולים יחד לא ייצרו כפילות
        blacklisted = {r[0] for r in conn.execute("SELECT phone FROM global_blacklist").fetchall()}
        already = {r[0] for r in conn.execute(
            "SELECT target_phone FROM due_actions WHERE automation_id = ?", (automation_id,)
        ).fetchall()}
        now = datetime.datetime.now().isoformat(timespec="seconds")
        for phone, full_name in conn.execute(
            "SELECT phone, full_name FROM automation_recipients WHERE automation_id = ? ORDER BY id", (automation_id,)
        ).fetchall():
            if phone in already or phone in blacklisted:
                continue
            context = {"full_name": full_name, "first_name": full_name.split(maxsplit=1)[0] if full_name else ""}
            conn.execute(
                "INSERT INTO due_actions (tenant_id, automation_id, step_id, target_phone, target_lead_id, context, "
                "run_after, status, attempts, created_at) VALUES (1, ?, ?, ?, NULL, ?, ?, 'pending', 0, ?)",
                (automation_id, step[0], phone, json.dumps(context, ensure_ascii=False), now, now),
            )
        conn.commit()

    # זורעת פעם אחת (כבויה) את אוטומציית "הצטרפות לקבוצת הסניף": על כל רכישה ב-Arbox (webhook purchase),
    # מנויה/כרטיסייה נוספת לקבוצת הוואטסאפ של הסניף שלה דרך החשבון המקושר (ראו _add_to_group_action
    # ב-engine.py). הקבוצות עצמן נבחרות בעמוד האינטגרציות
    @staticmethod
    def _seed_branch_group_automation(conn):
        import datetime

        exists = conn.execute(
            "SELECT 1 FROM automation_steps WHERE action_type = 'add_to_whatsapp_group'"
        ).fetchone()
        if exists:
            return
        now = datetime.datetime.now().isoformat(timespec="seconds")
        cursor = conn.execute(
            "INSERT INTO automations (tenant_id, name, trigger_type, trigger_config, enabled, "
            "created_at, updated_at) VALUES (1, ?, ?, NULL, 0, ?, ?)",
            ("הצטרפות לקבוצת הוואטסאפ של הסניף (רכישת מנוי)", "arbox_purchase", now, now),
        )
        conn.execute(
            "INSERT INTO automation_steps (automation_id, step_order, delay_minutes, action_type, "
            "action_config) VALUES (?, 1, 0, 'add_to_whatsapp_group', ?)",
            (cursor.lastrowid, json.dumps({"skip_membership_type_types": ["item"]}, ensure_ascii=False)),
        )
        conn.commit()

    # זורעת פעם אחת את אוטומציית webhook הוראת הקבע שנכשלה (ראו _ARBOX_CREDIT_REFUSAL_ACTION_
    # CONFIG למעלה) - אותו דפוס בדיוק כמו שאר אוטומציות ה-webhook
    @staticmethod
    def _seed_arbox_credit_refusal_automation(conn):
        import datetime

        exists = conn.execute(
            "SELECT 1 FROM automations WHERE trigger_type = 'arbox_credit_refusal'"
        ).fetchone()
        if exists:
            return
        now = datetime.datetime.now().isoformat(timespec="seconds")
        cursor = conn.execute(
            "INSERT INTO automations (tenant_id, name, trigger_type, trigger_config, enabled, "
            "created_at, updated_at) VALUES (1, ?, ?, NULL, 0, ?, ?)",
            ("הודעה על הוראת קבע שנכשלה (Arbox webhook)", "arbox_credit_refusal", now, now),
        )
        automation_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO automation_steps (automation_id, step_order, delay_minutes, action_type, "
            "action_config) VALUES (?, 1, 0, 'send_whatsapp_message', ?)",
            (automation_id, json.dumps(_ARBOX_CREDIT_REFUSAL_ACTION_CONFIG, ensure_ascii=False)),
        )
        conn.commit()

    # זורעת פעם אחת את אוטומציית webhook הכניסה לרשימת המתנה (ראו _ARBOX_WAITING_LIST_ENTRY_
    # ACTION_CONFIG למעלה) - אותו דפוס בדיוק כמו שאר אוטומציות ה-webhook
    @staticmethod
    def _seed_arbox_waiting_list_entry_automation(conn):
        import datetime

        exists = conn.execute(
            "SELECT 1 FROM automations WHERE trigger_type = 'arbox_entry_from_waiting_list'"
        ).fetchone()
        if exists:
            return
        now = datetime.datetime.now().isoformat(timespec="seconds")
        cursor = conn.execute(
            "INSERT INTO automations (tenant_id, name, trigger_type, trigger_config, enabled, "
            "created_at, updated_at) VALUES (1, ?, ?, NULL, 0, ?, ?)",
            ("כניסה לרשימת המתנה (Arbox webhook)", "arbox_entry_from_waiting_list", now, now),
        )
        automation_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO automation_steps (automation_id, step_order, delay_minutes, action_type, "
            "action_config) VALUES (?, 1, 0, 'send_whatsapp_message', ?)",
            (automation_id, json.dumps(_ARBOX_WAITING_LIST_ENTRY_ACTION_CONFIG, ensure_ascii=False)),
        )
        conn.commit()

    # זורעת פעם אחת את אוטומציית webhook אישור המקום שהתפנה מרשימת המתנה (ראו _ARBOX_WAITING_
    # LIST_CONFIRMED_ACTION_CONFIG למעלה) - אותו דפוס בדיוק כמו שאר אוטומציות ה-webhook
    @staticmethod
    def _seed_arbox_waiting_list_confirmed_automation(conn):
        import datetime

        exists = conn.execute(
            "SELECT 1 FROM automations WHERE trigger_type = 'arbox_confirm_entry_from_waiting_list'"
        ).fetchone()
        if exists:
            return
        now = datetime.datetime.now().isoformat(timespec="seconds")
        cursor = conn.execute(
            "INSERT INTO automations (tenant_id, name, trigger_type, trigger_config, enabled, "
            "created_at, updated_at) VALUES (1, ?, ?, NULL, 0, ?, ?)",
            ("אישור מקום מרשימת המתנה (Arbox webhook)", "arbox_confirm_entry_from_waiting_list", now, now),
        )
        automation_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO automation_steps (automation_id, step_order, delay_minutes, action_type, "
            "action_config) VALUES (?, 1, 0, 'send_whatsapp_message', ?)",
            (automation_id, json.dumps(_ARBOX_WAITING_LIST_CONFIRMED_ACTION_CONFIG, ensure_ascii=False)),
        )
        conn.commit()

    # זורעת פעם אחת את קמפיין הפינוק ל-VIP LIFESTYLE (ראו _VIP_ROLLER_TRIAL_*_CONFIG למעלה).
    # בדיקת קיום לפי שם (לא audience_source - "arbox_active_members" כבר משותף לאוטומציות
    # אחרות, כמו "תפריטים - שירז") - קמפיין חד-פעמי, לא "קהל" כללי לזיהוי
    @staticmethod
    def _seed_vip_roller_trial_automation(conn):
        import datetime

        exists = conn.execute(
            "SELECT 1 FROM automations WHERE name = ?", ("פינוק VIP - טיפול ניסיון רולר",)
        ).fetchone()
        if exists:
            return
        now = datetime.datetime.now().isoformat(timespec="seconds")
        cursor = conn.execute(
            "INSERT INTO automations (tenant_id, name, trigger_type, trigger_config, enabled, "
            "created_at, updated_at) VALUES (1, ?, 'scheduled', ?, 0, ?, ?)",
            ("פינוק VIP - טיפול ניסיון רולר", json.dumps(_VIP_ROLLER_TRIAL_TRIGGER_CONFIG, ensure_ascii=False), now, now),
        )
        automation_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO automation_steps (automation_id, step_order, delay_minutes, action_type, "
            "action_config) VALUES (?, 1, 0, 'send_whatsapp_message', ?)",
            (automation_id, json.dumps(_VIP_ROLLER_TRIAL_ACTION_CONFIG, ensure_ascii=False)),
        )
        conn.commit()

    # 11.12.26 (לבקשת המשתמש): שתי אוטומציות קבועות לאימוני ניסיון, כל יום ראשון ב-9:00, עם התבניות
    # המאושרות שכבר נשלחו בקמפיינים הידניים של 2.12 - "לא הגיעו" (trial_no_show_invite) ו"הגיעו ולא
    # המשיכו" (trial_no_show_winback). הקהל נשלף חי מ-Arbox בכל הרצה (ראו _resolve_trial_no_show_recipients
    # ו-_resolve_trial_not_returned_recipients ב-engine.py); מי שכבר קיבלה את אותה תבנית ב-90 הימים
    # האחרונים (כולל בקמפיינים של 2.12) לא מקבלת שוב. נזרעות פעם אחת לפי השם
    @staticmethod
    def _seed_trial_followup_automations(conn):
        import datetime

        now = datetime.datetime.now().isoformat(timespec="seconds")
        for name, audience_source, min_days_ago, template_name in (
            ("אימון ניסיון - לא הגיעו (שבועי)", "arbox_trial_no_show", 1, "trial_no_show_invite"),
            ("אימון ניסיון - הגיעו ולא המשיכו (שבועי)", "arbox_trial_not_returned", 7, "trial_no_show_winback"),
        ):
            if conn.execute("SELECT 1 FROM automations WHERE name = ?", (name,)).fetchone():
                continue
            trigger_config = {
                "schedule_type": "weekly", "time_of_day": "09:00", "weekdays": [6],  # 6 = יום ראשון
                "audience_source": audience_source, "window_days": 30, "min_days_ago": min_days_ago,
                "resend_cooldown_days": 90,
            }
            action_config = {
                "mode": "template", "template_name": template_name, "template_language": "he",
                "param_templates": ["{first_name}"],
            }
            cursor = conn.execute(
                "INSERT INTO automations (tenant_id, name, trigger_type, trigger_config, enabled, "
                "created_at, updated_at) VALUES (1, ?, 'scheduled', ?, 1, ?, ?)",
                (name, json.dumps(trigger_config, ensure_ascii=False), now, now),
            )
            conn.execute(
                "INSERT INTO automation_steps (automation_id, step_order, delay_minutes, action_type, "
                "action_config) VALUES (?, 1, 0, 'send_whatsapp_message', ?)",
                (cursor.lastrowid, json.dumps(action_config, ensure_ascii=False)),
            )
        conn.commit()

    # 16.12.26: האוטומציות שהיו ב-Upgrade360 ולא היו אצלנו (ראו atlas/automations/upgrade360_catalog.py).
    # נזרעות **כבויות** - מפעילים ידנית אחרי שהתבנית אושרה במטא ואחרי שכיבו את המקבילה ב-Upgrade360.
    # בדיקה לפי שם, כולל שורות שנמחקו (deleted_at) - כדי שמחיקה מהממשק לא תחזיר אותן
    @staticmethod
    def _seed_upgrade360_catalog(conn):
        import datetime

        from atlas.automations import upgrade360_catalog

        now = datetime.datetime.now().isoformat(timespec="seconds")
        entries = [(name, "scheduled", trigger_config, action_config)
                   for name, trigger_config, action_config in upgrade360_catalog.SCHEDULED]
        entries += [(name, trigger_type, None, action_config)
                    for name, trigger_type, action_config in upgrade360_catalog.INSTANT]
        for name, trigger_type, trigger_config, action_config in entries:
            if conn.execute("SELECT 1 FROM automations WHERE name = ?", (name,)).fetchone():
                continue
            cursor = conn.execute(
                "INSERT INTO automations (tenant_id, name, trigger_type, trigger_config, enabled, "
                "created_at, updated_at) VALUES (1, ?, ?, ?, 0, ?, ?)",
                (name, trigger_type,
                 json.dumps(trigger_config, ensure_ascii=False) if trigger_config else None, now, now),
            )
            conn.execute(
                "INSERT INTO automation_steps (automation_id, step_order, delay_minutes, action_type, "
                "action_config) VALUES (?, 1, 0, 'send_whatsapp_message', ?)",
                (cursor.lastrowid, json.dumps(action_config, ensure_ascii=False)),
            )
        conn.commit()

    # זורעת פעם אחת את אוטומציית "לא הגיעו לשיעור ניסיון" (ראו _TRIAL_NO_SHOW_ACTION_CONFIG
    # למעלה) - בדיקת קיום לפי audience_source בתוך trigger_config (לא trigger_type, כי זו
    # trigger_type="scheduled" רגילה כמו כל קהל דינמי אחר, לא סוג ייעודי כמו arbox_trial_class)
    @staticmethod
    def _seed_trial_no_show_automation(conn):
        import datetime

        rows = conn.execute(
            "SELECT trigger_config FROM automations WHERE trigger_type = 'scheduled'"
        ).fetchall()
        for (trigger_config_json,) in rows:
            try:
                if json.loads(trigger_config_json or "{}").get("audience_source") == "arbox_trial_no_show":
                    return
            except (ValueError, TypeError):
                continue

        now = datetime.datetime.now().isoformat(timespec="seconds")
        trigger_config = {
            "schedule_type": "daily", "time_of_day": "09:00",
            "audience_source": "arbox_trial_no_show", "window_days": 90, "resend_cooldown_days": 90,
        }
        cursor = conn.execute(
            "INSERT INTO automations (tenant_id, name, trigger_type, trigger_config, enabled, "
            "created_at, updated_at) VALUES (1, ?, 'scheduled', ?, 0, ?, ?)",
            ("מתעניינות שלא הגיעו לניסיון - חזרה", json.dumps(trigger_config, ensure_ascii=False), now, now),
        )
        automation_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO automation_steps (automation_id, step_order, delay_minutes, action_type, "
            "action_config) VALUES (?, 1, 0, 'send_whatsapp_message', ?)",
            (automation_id, json.dumps(_TRIAL_NO_SHOW_ACTION_CONFIG, ensure_ascii=False)),
        )
        conn.commit()

    # זורעת פעם אחת קמפיין חד-פעמי (לבקשת המשתמשת, 2026-10-19) לרשימה ידנית וקבועה של 42
    # מתעניינות שלא הגיעו לשיעור/טיפול ניסיון ב-3 החודשים האחרונים (21/07-19/10), **לא**
    # כולל מי שהניסיון האחרון שלהן היה ב-3 הימים האחרונים (16-19/10, הוחרגו במפורש לבקשתה).
    # נוסח אישי משלה (לא נוסח ה-trial_no_show_winback הקיים) - הוגש כתבנית חדשה "trial_no_
    # show_invite" לאישור מטא (MARKETING) ב-19/10, ממתינה לאישור (PENDING) בזמן הזריעה הזו.
    # רשימה ידנית קפואה (automation_recipients), לא audience_source דינמי, כי זה קמפיין
    # חד-פעמי לרשימה שסוננה ידנית, לא ריצה חוזרת. בדיקת קיום לפי שם (קמפיין ספציפי, לא קהל כללי)
    @staticmethod
    def _seed_trial_no_show_winback_manual_campaign(conn):
        import datetime

        name = "חזרה לניסיון - שליחה ידנית 19.10.26"
        exists = conn.execute("SELECT 1 FROM automations WHERE name = ?", (name,)).fetchone()
        if exists:
            return

        recipients = [
            ("0542688309", "דלית אוסטר"),
            ("0533411220", "מרים עווד"),
            ("0504000741", "שילת אטיאס"),
            ("0525707812", "לירון בנטוב"),
            ("0508253813", "ליטל שני"),
            ("0508331775", "סטלה בייצר"),
            ("0542601242", "מלי שרבקוב"),
            ("0506204297", "שלומית יפתח"),
            ("0508445561", "סמדר פז"),
            ("0527333413", "ענבר"),
            ("0525833395", "לורין אלוז"),
            ("0548313830", "נטלי כהן"),
            ("0524820380", "אורלי בן אורי"),
            ("0527525782", "הדס חיה הרוש"),
            ("0547703889", "מלי יהודה"),
            ("0527220212", "מורן אסף"),
            ("0526663062", "אמה יהושוע"),
            ("0507640412", "איריס מרקוביץ"),
            ("0523060566", "שרית אלקובי"),
            ("0545601743", "אור סלמן"),
            ("0549900123", "סברינה אסאדו"),
            ("0527567672", "ליה דימטרייב"),
            ("0542685528", "שחף אוברס"),
            ("0543411068", "תהילה שושן"),
            ("0528162451", "חגית אלמליח"),
            ("0529536178", "צופית פניוילוב"),
            ("0544349755", "מישל גנרלוב"),
            ("0529579145", "אגם סוויסה"),
            ("0508789171", "אלמוג תוכמה"),
            ("0537337879", "שירן סיסו"),
            ("0528985258", "שיראל סויסה"),
            ("0525824646", "נעמי"),
            ("0584267188", "עינב שגב"),
            ("0526140219", "Maytehila"),
            ("0505802662", "עדי אליאנה גביש"),
            ("0523728558", "אתי בן שטרית"),
            ("0527365117", "מיטל בר סיני"),
            ("0542815833", "לימור אנקרי"),
            ("0526265132", "קרן לייבל"),
            ("0549912838", "לימור ברבר"),
            ("0529929199", "מאור שיטרית"),
            ("0528308846", "אורי חלי"),
        ]

        action_config = {
            "mode": "template",
            "template_name": "trial_no_show_invite",
            "template_language": "he",
            "param_templates": ["{first_name}"],
        }
        now = datetime.datetime.now().isoformat(timespec="seconds")
        trigger_config = {"schedule_type": "once", "run_at": "2026-10-19T18:40"}
        cursor = conn.execute(
            "INSERT INTO automations (tenant_id, name, trigger_type, trigger_config, enabled, "
            "created_at, updated_at) VALUES (1, ?, 'scheduled', ?, 0, ?, ?)",
            (name, json.dumps(trigger_config, ensure_ascii=False), now, now),
        )
        automation_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO automation_steps (automation_id, step_order, delay_minutes, action_type, "
            "action_config) VALUES (?, 1, 0, 'send_whatsapp_message', ?)",
            (automation_id, json.dumps(action_config, ensure_ascii=False)),
        )
        for phone, full_name in recipients:
            conn.execute(
                "INSERT INTO automation_recipients (automation_id, phone, full_name, created_at) "
                "VALUES (?, ?, ?, ?)",
                (automation_id, phone, full_name, now),
            )
        conn.commit()

    # זורעת פעם אחת קמפיין חד-פעמי (לבקשת המשתמשת, 2026-10-20) לרשימה ידנית וקבועה של 143
    # מנויות VIP LIFESTYLE שהמנוי שלהן הסתיים ב-12 החודשים האחרונים (20/10/25-20/10/26) והן
    # לא פעילות כיום (ללא חידוש/מעבר למנוי אחר - client_status="inactive" מ-Arbox). שתי
    # רשומות הוחרגו מהרשימה המקורית (146): "שקד בחובר" (אין טלפון ב-Arbox), "נופר רפאלי"
    # (טלפון בפורמט לא-ישראלי תקין, "5477007530" - לא מנחשים). נוסח אישי משלה - הוגש כתבנית
    # חדשה "vip_winback_workshop_invite_v2" לאישור מטא (MARKETING) ב-20/10, ממתינה לאישור
    # (PENDING) בזמן הזריעה הזו. ההודעה מזכירה "היום ב-20:45" - המשתמשת אישרה מפורשות לשלוח
    # עם הניסוח הזה כמות שהוא גם אם אישור מטא יגיע אחרי התאריך/שעה שבהודעה (2026-10-20,
    # לא "לנחש" ולתקן את הטקסט שלה). רשימה ידנית קפואה (automation_recipients), לא
    # audience_source דינמי - קמפיין חד-פעמי לרשימה שסוננה ידנית. בדיקת קיום לפי שם
    @staticmethod
    def _seed_vip_inactive_winback_manual_campaign(conn):
        import datetime

        name = "חזרה VIP לא פעילות - שליחה ידנית 20.10.26"
        exists = conn.execute("SELECT 1 FROM automations WHERE name = ?", (name,)).fetchone()
        if exists:
            return

        recipients = [
            ("0523087846", "רותם אלימלך"),
            ("0508953963", "רינה דדון"),
            ("0547925300", "מריאנה חורי"),
            ("0509774106", "ליאור מרקדו"),
            ("0545998522", "לירון עמר"),
            ("0535567352", "אדל בן שלוש"),
            ("0505414885", "מאי מלול"),
            ("0546412312", "עמית חיים"),
            ("0544433036", "מור לוי"),
            ("0544236665", "ליז מייזל"),
            ("0524290427", "דליה ברנט"),
            ("0547079094", "ירדנה מנשירוב"),
            ("0526137776", "אסתר אטיאס"),
            ("0524541424", "אורלי אדרי"),
            ("0537737665", "הדס שמעוני"),
            ("0547777342", "שני לוי"),
            ("0546241700", "אורלי פרץ"),
            ("0542574008", "נוי קדוש"),
            ("0525940986", "שחר סקורי"),
            ("0526991323", "נטלי נחמני"),
            ("0545503207", "שירה אלבז"),
            ("0502999841", "יאנה ניימן"),
            ("0548035003", "עדי דיין"),
            ("0559245026", "לימור בן חמו"),
            ("0509967967", "מיטל לי נדב"),
            ("0542248744", "אירית אבן צור"),
            ("0526006259", "אסנת לוי"),
            ("0547940990", "דניאלה מרין"),
            ("0545757453", "לירז צייאדה"),
            ("0523715790", "מרטה אוסיפוב"),
            ("0524242195", "טליה אוסיפוב"),
            ("0506801319", "הדס לונדון"),
            ("0526200555", "שלי בדריצקי"),
            ("0547555022", "יעל טפירו"),
            ("0522692880", "רחלי אלימלך"),
            ("0546505523", "לירז אייטק"),
            ("0542561279", "ברטה ברנר"),
            ("0507545409", "אתי דניאל"),
            ("0525323266", "שרון מלכה"),
            ("0503469667", "עירית אוחנה"),
            ("0523853522", "הילה ברנר"),
            ("0533430000", "חדווה אביגייל מנוף"),
            ("0528658683", "סיון ישראלוב"),
            ("0546670599", "יוליה קליס"),
            ("0549492264", "יוליה ספרונוב"),
            ("0585141406", "רז אלטמן"),
            ("0525353500", "עדן יוספוב"),
            ("0504814812", "זהבית יוספוב"),
            ("0524104171", "יסמין היגא"),
            ("0524772825", "חני טוריקאן"),
            ("0522627291", "אלכסנדרה ברנוב"),
            ("0533323803", "נועה לוי"),
            ("0528656494", "שירי שניר"),
            ("0522212555", "עומר חדד"),
            ("0547367242", "דבורי אורבן"),
            ("0533390221", "ליאן ארנר"),
            ("0546444645", "אגם לוי"),
            ("0526105630", "שירה אבן חיים"),
            ("0548052625", "גלית בנימינוב"),
            ("0537160065", "עינבל גוטרמן"),
            ("0525634298", "חן שינברג"),
            ("0505661462", "חן כהן"),
            ("0523487078", "עדי אלון"),
            ("0526116073", "לובה זייצב"),
            ("0535450893", "תהילה רביבו"),
            ("0503080366", "נועה רון זלצר"),
            ("0528225750", "זוהרה אזולאי"),
            ("0504274103", "עדי בוגנים"),
            ("0528012709", "שירלי יופה"),
            ("0542115825", "יובל ויסמן"),
            ("0543029269", "עומר זמיר"),
            ("0546316278", "שיר דוידוב"),
            ("0527367709", "כנרת זהבי"),
            ("0547211003", "לינוי נגר"),
            ("0535844528", "שרית פרנסיס"),
            ("0537157040", "ליאור מנחימוב"),
            ("0502888221", "ויקי וסרמן"),
            ("0556645289", "סהר קבסא"),
            ("0528343342", "ענת סגל"),
            ("0535290405", "שירה פריד"),
            ("0547050245", "דנה לוי"),
            ("0526520324", "עדי ציון"),
            ("0523686313", "מאי גבע"),
            ("0532314260", "אתי דנינו"),
            ("0538686080", "הדר מייזל"),
            ("0584260596", "הדסה פרטוש"),
            ("0544883344", "סיון באבו"),
            ("0527270095", "סימה פליבה"),
            ("0544253635", "צורית שרף"),
            ("0542123286", "דור לוי מלאך"),
            ("0542639313", "מעיין הדר"),
            ("0545972572", "דנה אוזבנזר"),
            ("0524893028", "אלה סנדרוביץ"),
            ("0502889870", "לינה לבוב"),
            ("0585846268", "אליס שנשיאשוילי"),
            ("0546050641", "זיוה נחמני"),
            ("0547336499", "בתאל כהן"),
            ("0545831909", "אלינה יופה"),
            ("0545266768", "אנה מרין"),
            ("0542584988", "מעיין צ'ודונבסקי"),
            ("0523001347", "אמילי אטיאס"),
            ("0502050035", "קורל דביר שעיה"),
            ("0509130057", "אור כהן אטיאס"),
            ("0546873674", "חיה סויסה"),
            ("0545242502", "בר כהן"),
            ("0527683381", "רונית סיידה"),
            ("0543060305", "צפנת ג'רד"),
            ("0544285408", "שירז חמו"),
            ("0539333059", "לילך יגן"),
            ("0524347110", "שירן ברנר"),
            ("0526305356", "אירמה נחום"),
            ("0526324821", "עופרי רוזנפלד"),
            ("0522325158", "שיראל חמו"),
            ("0526398800", "עדי פרץ"),
            ("0586559493", "שרית נחום"),
            ("0526535413", "ענת איליה"),
            ("0523170707", "דניאל גלטשטיין"),
            ("0526795153", "קטיה גלושקוב"),
            ("0549929925", "עדין טל"),
            ("0526462260", "קרן וילנאי"),
            ("0542210125", "דיאנה חיון"),
            ("0545881593", "רימה קוגן"),
            ("0528381484", "אלינה קמר - לוין"),
            ("0528156133", "שני רזילוב"),
            ("0523123489", "דניאלה גוטרמן"),
            ("0547471753", "ליאור לסרי"),
            ("0502383938", "אריאלה ארן"),
            ("0526630458", "מעיין תורג'מן"),
            ("0527563131", "יובל וולף"),
            ("0558913134", "לינוי חיון"),
            ("0545598613", "לי קילגור"),
            ("0583232090", "הודיה דמרי"),
            ("0526472729", "שרית ארני"),
            ("0515260900", "יהב לוי שמש"),
            ("0523488995", "יעל חלפין"),
            ("0528817188", "יעל זואשנין"),
            ("0507440500", "קרינה קולוטיי"),
            ("0548564727", "שרה גלעדי"),
            ("0509840935", "שירה גולד"),
            ("0542391011", "רעייה מישייב"),
            ("0506480407", "ליאור דואק"),
            ("0509453958", "עדן שוורץ"),
            ("0504694417", "לירז יאנוס"),
        ]

        action_config = {
            "mode": "template",
            "template_name": "vip_winback_workshop_invite_v2",
            "template_language": "he",
            "param_templates": ["{first_name}"],
        }
        now = datetime.datetime.now().isoformat(timespec="seconds")
        trigger_config = {"schedule_type": "once", "run_at": "2026-10-20T00:00"}
        cursor = conn.execute(
            "INSERT INTO automations (tenant_id, name, trigger_type, trigger_config, enabled, "
            "created_at, updated_at) VALUES (1, ?, 'scheduled', ?, 0, ?, ?)",
            (name, json.dumps(trigger_config, ensure_ascii=False), now, now),
        )
        automation_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO automation_steps (automation_id, step_order, delay_minutes, action_type, "
            "action_config) VALUES (?, 1, 0, 'send_whatsapp_message', ?)",
            (automation_id, json.dumps(action_config, ensure_ascii=False)),
        )
        for phone, full_name in recipients:
            conn.execute(
                "INSERT INTO automation_recipients (automation_id, phone, full_name, created_at) "
                "VALUES (?, ?, ?, ?)",
                (automation_id, phone, full_name, now),
            )
        conn.commit()

    # זורעת פעם אחת קמפיין חד-פעמי (לבקשת המשתמשת, 2026-10-21) לרשימה ידנית וקבועה של 193
    # מנויות עבר בטירת הכרמל (12 חודשים אחורה) שאינן פעילות כיום - הזמנה לנסות את חדר הכוח
    # המשודרג, עם סרטון בכותרת התבנית (ראו header_media_type/header_media_id). media_id
    # הועלה פעם אחת מראש (ולא מ-17MB - גרסה דחוסה שעברה אימות אמיתי: 17MB נדחתה ע"י
    # Cloud API עם "הקובץ גדול מדי", גרסה ראשונה בת 14MB נדחתה בשליחה בפועל עם שגיאה
    # 131053 "Media upload error" על מבנה ה-container, גרסה שלישית (15.7MB) עברה בדיקת
    # שליחה אמיתית בהצלחה - ראו היסטוריית הבדיקות). תבנית "tira_koach_room_invite_v2"
    # אושרה ע"י מטא (MARKETING). רשימה ידנית קפואה (automation_recipients), לא
    # audience_source דינמי - קמפיין חד-פעמי לרשימה שסוננה ידנית. בדיקת קיום לפי שם
    @staticmethod
    def _seed_tira_koach_room_manual_campaign(conn):
        import datetime

        name = "חדר כוח טירת כרמל - שליחה ידנית 21.10.26"
        exists = conn.execute("SELECT 1 FROM automations WHERE name = ?", (name,)).fetchone()
        if exists:
            return

        recipients = [
            ("0559411887", "אביגיל דוד"),
            ("0545975366", "אבישג מור"),
            ("0546444645", "אגם לוי"),
            ("0526608227", "אדיל דיאב"),
            ("0556693216", "אומרית וקנין"),
            ("0523212681", "אור רבי"),
            ("0549987863", "אורטל אנטבי"),
            ("0524567928", "אורטל ישייב"),
            ("0505217757", "אורית מימון"),
            ("0524541424", "אורלי אדרי"),
            ("0507643328", "אורלי כהן"),
            ("0549869203", "אורלי עובדיה"),
            ("0509251555", "אושר מהצרי"),
            ("0526855753", "אושרת אהרוש"),
            ("0527555338", "אושרת זנבה"),
            ("0507333323", "אושרת טולדנו"),
            ("0545884154", "אילנה בלוך"),
            ("0526599670", "אליה דיאב"),
            ("0545697010", "אלינה בלאוסוב"),
            ("0535218154", "אמי וענונו"),
            ("0506505322", "אמילי מימוני"),
            ("0533361315", "אנה רומנשקו"),
            ("0526137776", "אסתר אטיאס"),
            ("0545888384", "אסתר אלקובי"),
            ("0548431218", "אסתר יאלו"),
            ("0542438483", "אסתר מישייב"),
            ("0526267730", "אסתר רובין"),
            ("0543991714", "אפרת מור"),
            ("0502383938", "אריאלה ארן"),
            ("0529573787", "בר חנו"),
            ("0545242502", "בר כהן"),
            ("0509814141", "בתאל רותם"),
            ("0529577038", "בתיה שאער"),
            ("0527025648", "ג'ולי סלמן"),
            ("0527355000", "גילי ברוך"),
            ("0526322068", "גל זבלונוב"),
            ("0509007944", "גל מיכאלוב"),
            ("0547868401", "גל עובדיה"),
            ("0548052625", "גלית בנימינוב"),
            ("0528483330", "דורין טריגר סבג"),
            ("0536220837", "דורין משה"),
            ("0544718874", "דורין שבירו"),
            ("0544743457", "דליה לייבוביץ"),
            ("0545972572", "דנה אוזבנזר"),
            ("0547050245", "דנה לוי"),
            ("0529524775", "דניאל חיו"),
            ("0508117333", "דריה אדרעי"),
            ("0502187837", "דרינה רחמים"),
            ("0538686080", "הדר מייזל"),
            ("0549025988", "הודיה דוד"),
            ("0524313784", "הודיה סיסו"),
            ("0509307334", "הודיה עמרם"),
            ("0526220703", "הודיה תורג'מן"),
            ("0526852628", "הילה לוגסי"),
            ("0547302131", "ויקה פרס"),
            ("0524671866", "ויקטוריה משה"),
            ("0546555689", "ויקטוריה ציגלבאום"),
            ("0543133881", "ולריה בוגוסלביץ"),
            ("0527045695", "זיו מיירץ"),
            ("0523425562", "זיוה וונדמגן"),
            ("0546873674", "חיה סויסה"),
            ("0524730049", "חן אילוז"),
            ("0509030789", "חן כהן 2"),
            ("0556844574", "חנה שפר"),
            ("0524772825", "חני טוריקאן"),
            ("0522565294", "טל מעטו"),
            ("0524242195", "טליה אוסיפוב"),
            ("0535279981", "טליה אילו"),
            ("0515260900", "יהב לוי שמש"),
            ("0527563131", "יובל וולף"),
            ("0546167666", "יובל כהן"),
            ("0524007021", "יוליה וגנר"),
            ("0544494824", "ילנה שפירו כספי"),
            ("0523488995", "יעל חלפין"),
            ("0545320045", "יעל פז דרעי"),
            ("0524530204", "יערית אוחיון"),
            ("0526116073", "לובה זייצב"),
            ("0524519166", "לי בן חמו"),
            ("0545598613", "לי קילגור"),
            ("0585972881", "ליאל בונדר"),
            ("0508422441", "ליאל קמחי"),
            ("0533390221", "ליאן ארנר"),
            ("0526929863", "ליז כץ"),
            ("0559245026", "לימור בן חמו"),
            ("0542230160", "לינה סימבורסקי"),
            ("0546756677", "לינה פירוטין"),
            ("0546743662", "לירון בן סעדון"),
            ("0532270203", "לירון בן שושן"),
            ("0537751225", "לירון גוטר"),
            ("0548311083", "לירון עובדיה"),
            ("0528780414", "לירון קרפל ציון"),
            ("0528623360", "לירז חייט"),
            ("0503255003", "לירז מנדלסון"),
            ("0545757453", "לירז צייאדה"),
            ("0525375251", "לנה בראילובסקי"),
            ("0528811752", "מאור ויסר"),
            ("0523686313", "מאי גבע"),
            ("0526266131", "מאי זוהר"),
            ("0505414885", "מאי מלול"),
            ("0507794665", "מוריה אלימלך"),
            ("0537147239", "מורן מויאל"),
            ("0522964007", "מורן שרת"),
            ("0546316796", "מיטל בן שושן"),
            ("0528792287", "מיטל כהן"),
            ("0547486726", "מיטל כהן 2"),
            ("0547226881", "מיכל אספה"),
            ("0509389672", "מיכל גולן"),
            ("0544555422", "מיכל גל"),
            ("0525798228", "מיכל שטרן"),
            ("0509307334", "מירב עמרם"),
            ("0507770240", "מירי גרוס"),
            ("0542542114", "מירית הופרט"),
            ("0545657205", "מנאלו בלדה"),
            ("0542584988", "מעיין צ'ודונבסקי"),
            ("0526630458", "מעיין תורג'מן"),
            ("0523715790", "מרטה אוסיפוב"),
            ("0547925300", "מריאנה חורי"),
            ("0534333149", "מרם אבו עלי"),
            ("0539267052", "נדיה מאיר"),
            ("0522332343", "נוי עיני"),
            ("0523985925", "נוי קליימן"),
            ("0523309901", "נועה אוחנה"),
            ("0546666437", "נועה סויסה"),
            ("0503080366", "נועה רון זלצר"),
            ("0527020961", "נועה שחר"),
            ("0502691173", "נופר אביזמיל"),
            ("0525447198", "נטלי מבאריקי"),
            ("0526999482", "נייסי קיקוזאשוילי"),
            ("0528993890", "נעמי צינצלוקר"),
            ("0547320434", "סיגלית דדון"),
            ("0544883344", "סיון באבו"),
            ("0503570338", "סיון ואנונו"),
            ("0524876898", "סיון מואיל"),
            ("0523682908", "סימה בן סימון"),
            ("0522010934", "סימה הוברט"),
            ("0528634062", "ספיר אהרון"),
            ("0504274103", "עדי בוגנים"),
            ("0506803133", "עדי מתניה"),
            ("0526520324", "עדי ציון"),
            ("0508158960", "עדן יבדייב"),
            ("0509453958", "עדן שוורץ"),
            ("0543029269", "עומר זמיר"),
            ("0502960948", "עינב יהב"),
            ("0544608517", "עינב משה"),
            ("0523710050", "עליזה כהן"),
            ("0533203511", "עלמה סנבטו"),
            ("0546412312", "עמית חיים"),
            ("0506909039", "ענבל פרטוש"),
            ("0549967039", "ענת קצב"),
            ("0545996398", "ענת תורגמן"),
            ("0549076572", "עפרה גטו"),
            ("0543131677", "פאני שרביט"),
            ("0529593895", "פולי רפאלי"),
            ("0528562261", "פז כהן"),
            ("0543060305", "צפנת ג'רד"),
            ("0508499088", "קארין נידם"),
            ("0504291023", "קורל מיכאל"),
            ("0522498403", "קטיה קרבצישין"),
            ("0547555906", "קרינה תורג'מן"),
            ("0523174386", "קרן חביב"),
            ("0526099135", "קרן עדי"),
            ("0549577149", "קרסטינה סנדול"),
            ("0502233926", "רבקה וקנין"),
            ("0526987241", "רבקה פרידמן"),
            ("0584715640", "רוזלין אבשלומוב"),
            ("0542235345", "רויטל ישראל"),
            ("0527683381", "רונית סיידה"),
            ("0524453181", "רותם רחמים"),
            ("0504083930", "רחלי שרייבר"),
            ("0546558907", "רים דסקלו"),
            ("0549968442", "רינת נבכוב"),
            ("0525590907", "רנין כאביה"),
            ("0542391011", "רעייה מישייב"),
            ("0526724242", "שגית ביטון"),
            ("0545844455", "שובל מנדלסון"),
            ("0558851703", "שולמית גנזיה"),
            ("0528570141", "שושי בנימינוב"),
            ("0527833389", "שחר בני"),
            ("0522234320", "שחר צורגיל"),
            ("0526341194", "שיר אליאב"),
            ("0545530555", "שיר דניאל"),
            ("0548176408", "שיראל קופרמן"),
            ("0543434862", "שירה מנדלסון"),
            ("0535290405", "שירה פריד"),
            ("0544285408", "שירז חמו"),
            ("0542346354", "שלי מאמן"),
            ("0508422440", "שלי מור"),
            ("0543034548", "שמרית אבירם"),
            ("0545357751", "שני טולדו"),
            ("0547777342", "שני לוי"),
            ("0547305284", "שרה מקונן"),
            ("0504545384", "שרה נשיא"),
            ("0549848313", "תהילה כהן"),
        ]

        action_config = {
            "mode": "template",
            "template_name": "tira_koach_room_invite_v2",
            "template_language": "he",
            "param_templates": ["{first_name}"],
            "header_media_type": "video",
            "header_media_id": "1643037003868522",
        }
        now = datetime.datetime.now().isoformat(timespec="seconds")
        trigger_config = {"schedule_type": "once", "run_at": "2026-10-21T00:00"}
        cursor = conn.execute(
            "INSERT INTO automations (tenant_id, name, trigger_type, trigger_config, enabled, "
            "created_at, updated_at) VALUES (1, ?, 'scheduled', ?, 0, ?, ?)",
            (name, json.dumps(trigger_config, ensure_ascii=False), now, now),
        )
        automation_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO automation_steps (automation_id, step_order, delay_minutes, action_type, "
            "action_config) VALUES (?, 1, 0, 'send_whatsapp_message', ?)",
            (automation_id, json.dumps(action_config, ensure_ascii=False)),
        )
        for phone, full_name in recipients:
            conn.execute(
                "INSERT INTO automation_recipients (automation_id, phone, full_name, created_at) "
                "VALUES (?, ?, ?, ?)",
                (automation_id, phone, full_name, now),
            )
        conn.commit()

    # זורעת פעם אחת קמפיין חד-פעמי דחוף (לבקשת המשתמשת, 2026-10-27) - הודעה על סגירת
    # הסטודיו היום, ל-42 מנויות FITNESS YOUNG פעילות (מתוך 57 - 15 ללא טלפון רשום). בדקתי
    # בפועל: אף אחת מה-42 לא בתוך חלון 24 השעות כרגע (0 מתאימות לטקסט חופשי מיידי) - כולן
    # תלויות באישור התבנית "studio_closure_notice_v2" (UTILITY, הוגשה 27/10). run_at כבר
    # בעבר בכוונה - תירה בפועל ברגע שתופעל, לא משנה מתי
    @staticmethod
    def _seed_studio_closure_manual_campaign(conn):
        import datetime

        name = "סגירת סטודיו - שליחה ידנית 27.10.26"
        exists = conn.execute("SELECT 1 FROM automations WHERE name = ?", (name,)).fetchone()
        if exists:
            return

        recipients = [
            ("0525771536", "אביגיל דרי"),
            ("0546440416", "אביה אלמליח"),
            ("0547561601", "אגם פואה"),
            ("0545595888", "אדל אפרהימי"),
            ("0524716157", "אור לוטאטי"),
            ("0545508028", "אורי קוגן"),
            ("0506418048", "אמה סחנין"),
            ("0544477046", "אן שושנה"),
            ("0528388505", "גפן רוסנו"),
            ("0522604546", "דניאל מלול"),
            ("0509456767", "דניאל דשוסקי"),
            ("0546044055", "הילי שוסטרמן"),
            ("0502207307", "הלל בן חמו"),
            ("0523773456", "זוהר צור"),
            ("0526425054", "טליה דדון"),
            ("0543075772", "טליה אוראון"),
            ("0538050001", "יובל עמר 2"),
            ("0525695777", "יובל שחר"),
            ("0523434978", "יובל רום"),
            ("0542221263", "יעל פלד"),
            ("0524291639", "ירדן דקל"),
            ("0545751192", "ליאל גולדמן"),
            ("0546372922", "ליה אברהם"),
            ("0547499084", "ליה ילסקי"),
            ("0548825167", "מיה כהן"),
            ("0548044083", "מיכל אידלמן"),
            ("0526274888", "מיקה ורון"),
            ("0524043238", "נויה בייקר"),
            ("0507400515", "נויה קובליו"),
            ("0545870016", "נועה אברהם"),
            ("0544202077", "נועה שלו"),
            ("0549700559", "עומר נרזעי"),
            ("0544430717", "עופרי יסימובסקי"),
            ("0524415888", "עופרי שוורץ"),
            ("0549996457", "ענבר שם טוב"),
            ("0508117906", "פארי ביטון"),
            ("0549094627", "צליל סרג"),
            ("0553057341", "קרן ברקן שם טוב"),
            ("0526456056", "רומי פסטרנק"),
            ("0523337862", "שיר זמר"),
            ("0547467137", "תמר גנון"),
            ("0508540956", "תמר ישראל"),
        ]

        action_config = {
            "mode": "template",
            "template_name": "studio_closure_notice_v2",
            "template_language": "he",
            "param_templates": ["{first_name}"],
        }
        now = datetime.datetime.now().isoformat(timespec="seconds")
        trigger_config = {"schedule_type": "once", "run_at": "2026-10-27T00:00"}
        cursor = conn.execute(
            "INSERT INTO automations (tenant_id, name, trigger_type, trigger_config, enabled, "
            "created_at, updated_at) VALUES (1, ?, 'scheduled', ?, 0, ?, ?)",
            (name, json.dumps(trigger_config, ensure_ascii=False), now, now),
        )
        automation_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO automation_steps (automation_id, step_order, delay_minutes, action_type, "
            "action_config) VALUES (?, 1, 0, 'send_whatsapp_message', ?)",
            (automation_id, json.dumps(action_config, ensure_ascii=False)),
        )
        for phone, full_name in recipients:
            conn.execute(
                "INSERT INTO automation_recipients (automation_id, phone, full_name, created_at) "
                "VALUES (?, ?, ?, ?)",
                (automation_id, phone, full_name, now),
            )
        conn.commit()

    # זורעת פעם אחת קמפיין חד-פעמי מתוזמן (לבקשת המשתמשת, 2026-10-30) - חזרה למנויות
    # שהמנוי שלהן פג תוקף (לא בוטל!) ב-2 החודשים האחרונים. 50 נמענות (מתוך 53 - 2 ללא טלפון
    # רשום, ו"אסתר אטיאס" שהוסרה לבקשת המשתמשת). מתוזמן ליום ראשון הקרוב 1.11.26 ב-08:00.
    # תבנית "expired_membership_winback" (MARKETING) הוגשה 30/10, ממתינה לאישור
    @staticmethod
    def _seed_expired_membership_winback_manual_campaign(conn):
        import datetime

        name = "חזרה למנויות שפג תוקפן - שליחה ידנית 1.11.26"
        exists = conn.execute("SELECT 1 FROM automations WHERE name = ?", (name,)).fetchone()
        if exists:
            return

        recipients = [
            ("0524393948", "תהל גולדנברג"),
            ("0503873334", "אלמוג בן דוד2"),
            ("0545552762", "מרגלית אהרון"),
            ("0547939327", "גלית חבושה"),
            ("0507905020", "טוהר אוריאל"),
            ("0506721328", "אנה ישראל"),
            ("0549522075", "תמי קרן"),
            ("0549987742", "זוהר אזולאי"),
            ("0503596454", "עדי מלכה2"),
            ("0549259099", "שרין בר"),
            ("0526892692", "מאיה ארז"),
            ("0526775653", "מאיה מלכא"),
            ("0549953032", "לינוי טטרו"),
            ("0547492222", "שירז קראוס"),
            ("0528884877", "חנה ברוך"),
            ("0524290427", "דליה ברנט"),
            ("0508980410", "טל פוקס"),
            ("0549990091", "סיון חמו"),
            ("0524764547", "נועם גולדשטייין"),
            ("0523087846", "רותם אלימלך"),
            ("0547925300", "מריאנה חורי"),
            ("0506917717", "שחר סיני"),
            ("0542815657", "לאה רבינוביץ"),
            ("0545657205", "מנאלו בלדה"),
            ("0524772825", "חני טוריקאן"),
            ("0504725818", "מישל גלמן"),
            ("0545998522", "לירון עמר"),
            ("0547555906", "קרינה תורג'מן"),
            ("0547320434", "סיגלית דדון"),
            ("0528349480", "ירדן קורמן ברקון"),
            ("0547082096", "ליאן קסירר לוי"),
            ("0546241700", "אורלי פרץ"),
            ("0539329106", "ליאת דהן"),
            ("0542272198", "גפן קופר"),
            ("0549957589", "יסמין ישראלוב"),
            ("0535567352", "אדל בן שלוש"),
            ("0505414885", "מאי מלול"),
            ("0502999841", "יאנה ניימן"),
            ("0522155504", "חגית מלכה"),
            ("0508243818", "הילית בן סעדון"),
            ("0526991323", "נטלי נחמני"),
            ("0546412312", "עמית חיים"),
            ("0524671866", "ויקטוריה משה"),
            ("0544433036", "מור לוי"),
            ("0548035003", "עדי דיין"),
            ("0525694338", "זהבה זאודו"),
            ("0547079094", "ירדנה מנשירוב"),
            ("0544236665", "ליז מייזל"),
            ("0545831909", "אלינה יופה"),
            ("0524541424", "אורלי אדרי"),
        ]

        action_config = {
            "mode": "template",
            "template_name": "expired_membership_winback",
            "template_language": "he",
            "param_templates": ["{first_name}"],
        }
        now = datetime.datetime.now().isoformat(timespec="seconds")
        trigger_config = {"schedule_type": "once", "run_at": "2026-11-01T08:00"}
        cursor = conn.execute(
            "INSERT INTO automations (tenant_id, name, trigger_type, trigger_config, enabled, "
            "created_at, updated_at) VALUES (1, ?, 'scheduled', ?, 0, ?, ?)",
            (name, json.dumps(trigger_config, ensure_ascii=False), now, now),
        )
        automation_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO automation_steps (automation_id, step_order, delay_minutes, action_type, "
            "action_config) VALUES (?, 1, 0, 'send_whatsapp_message', ?)",
            (automation_id, json.dumps(action_config, ensure_ascii=False)),
        )
        for phone, full_name in recipients:
            conn.execute(
                "INSERT INTO automation_recipients (automation_id, phone, full_name, created_at) "
                "VALUES (?, ?, ?, ?)",
                (automation_id, phone, full_name, now),
            )
        conn.commit()

    # קמפיין חד-פעמי (2026-11-02, 18:30) ללקוחות מנוי מאסטר שאינן פעילות בשום צורה, במוצקין ובטירת
    # הכרמל - תבנית "inactive_master_doors_open" (MARKETING). הריפו ציבורי, ולכן רשימת הנמענים
    # (טלפונים ושמות) נטענת מקובץ מקומי שלא נכנס לגיט במקום להיות מוטמעת בקוד כמו בקמפיינים הקודמים;
    # אם הקובץ חסר - לא עושים כלום (ולא מסמנים כנזרע), כך שהוא יזרע ברגע שהקובץ יופיע.
    # נוצר כבוי (enabled=0) - מפעילים ידנית רק אחרי שמטא אישרה את התבנית
    @staticmethod
    def _seed_inactive_master_winback_manual_campaign(conn):
        import datetime

        name = "לקוחות מאסטר לא פעילות - שליחה ידנית 2.11.26"
        if conn.execute("SELECT 1 FROM automations WHERE name = ?", (name,)).fetchone():
            return
        recipients_file = secret(".winback_inactive_master_recipients.json")
        try:
            recipients = json.loads(recipients_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return

        action_config = {
            "mode": "template",
            "template_name": "inactive_master_doors_open",
            "template_language": "he",
            "param_templates": ["{first_name}"],
        }
        now = datetime.datetime.now().isoformat(timespec="seconds")
        trigger_config = {"schedule_type": "once", "run_at": "2026-11-02T18:30"}
        cursor = conn.execute(
            "INSERT INTO automations (tenant_id, name, trigger_type, trigger_config, enabled, "
            "created_at, updated_at) VALUES (1, ?, 'scheduled', ?, 0, ?, ?)",
            (name, json.dumps(trigger_config, ensure_ascii=False), now, now),
        )
        automation_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO automation_steps (automation_id, step_order, delay_minutes, action_type, "
            "action_config) VALUES (?, 1, 0, 'send_whatsapp_message', ?)",
            (automation_id, json.dumps(action_config, ensure_ascii=False)),
        )
        for phone, full_name in recipients:
            conn.execute(
                "INSERT INTO automation_recipients (automation_id, phone, full_name, created_at) "
                "VALUES (?, ?, ?, ?)",
                (automation_id, phone, full_name, now),
            )
        conn.commit()

    # קמפיין חד-פעמי (2026-11-16, 18:30) ללקוחות גולד במוצקין שהמנוי שלהן הסתיים ב-1.8-1.11.26 ושאינן
    # פעילות בשום צורה - תבנית "gold_inactive_doors_open" (MARKETING). כמו הקמפיין של המאסטר: הנמענים
    # נטענים מקובץ מקומי שלא נכנס לגיט (הריפו ציבורי), ואם הקובץ חסר - לא עושים כלום. נוצר כבוי
    # (enabled=0) - מפעילים ידנית רק אחרי שמטא אישרה את התבנית
    @staticmethod
    def _seed_inactive_gold_motzkin_manual_campaign(conn):
        import datetime

        name = "לקוחות גולד מוצקין לא פעילות - שליחה ידנית 16.11.26"
        if conn.execute("SELECT 1 FROM automations WHERE name = ?", (name,)).fetchone():
            return
        recipients_file = secret(".winback_gold_motzkin_recipients.json")
        try:
            recipients = json.loads(recipients_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return

        action_config = {
            "mode": "template",
            "template_name": "gold_inactive_doors_open",
            "template_language": "he",
            "param_templates": ["{first_name}"],
        }
        now = datetime.datetime.now().isoformat(timespec="seconds")
        trigger_config = {"schedule_type": "once", "run_at": "2026-11-16T18:30"}
        cursor = conn.execute(
            "INSERT INTO automations (tenant_id, name, trigger_type, trigger_config, enabled, "
            "created_at, updated_at) VALUES (1, ?, 'scheduled', ?, 0, ?, ?)",
            (name, json.dumps(trigger_config, ensure_ascii=False), now, now),
        )
        automation_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO automation_steps (automation_id, step_order, delay_minutes, action_type, "
            "action_config) VALUES (?, 1, 0, 'send_whatsapp_message', ?)",
            (automation_id, json.dumps(action_config, ensure_ascii=False)),
        )
        for phone, full_name in recipients:
            conn.execute(
                "INSERT INTO automation_recipients (automation_id, phone, full_name, created_at) "
                "VALUES (?, ?, ?, ?)",
                (automation_id, phone, full_name, now),
            )
        conn.commit()

    # קמפיין חד-פעמי (8.11.26, מיידי) למנויות שמגיעות לאימון 8:30 בטירת כרמל (לפי דוח bookingsReport
    # אמיתי, check_in="Yes", 3 שבועות אחרונים, ללא FreeFit) - עדכון על פתיחת אימוני כוח בוקר
    # ומחיר MASTER מול FITNESS. תבנית "master_upgrade_strength_room" (MARKETING) אושרה ב-Meta
    # לפני הזריעה. בניגוד לקמפיינים הקודמים - נשלח ממספר רשמי שני (ראו CUSTOMER_BOT_NUMBER_LABELS
    # ב-bot.py, "413443605196685" = +972 50-306-6767) לפי בקשה מפורשת, לא מברירת המחדל. רשימת
    # הנמענים (טלפונים ושמות) נטענת מקובץ מקומי שלא נכנס לגיט, כמו בקמפיינים הקודמים; אם הקובץ
    # חסר - לא עושים כלום. נוצר דלוק (enabled=1) כי התבנית כבר אושרה ברגע הזריעה
    @staticmethod
    def _seed_strength_room_master_upgrade_manual_campaign(conn):
        import datetime

        name = "עדכון תעריף Master - חדר כוח - שליחה ידנית 8.11.26"
        if conn.execute("SELECT 1 FROM automations WHERE name = ?", (name,)).fetchone():
            return
        recipients_file = secret(".campaign_strength_room_master_upgrade.json")
        try:
            recipients = json.loads(recipients_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return

        action_config = {
            "mode": "template",
            "template_name": "master_upgrade_strength_room",
            "template_language": "he",
            "param_templates": ["{first_name}"],
            "phone_number_id": "413443605196685",
        }
        now = datetime.datetime.now().isoformat(timespec="seconds")
        trigger_config = {"schedule_type": "once", "run_at": "2026-11-08T15:15"}
        cursor = conn.execute(
            "INSERT INTO automations (tenant_id, name, trigger_type, trigger_config, enabled, "
            "created_at, updated_at) VALUES (1, ?, 'scheduled', ?, 1, ?, ?)",
            (name, json.dumps(trigger_config, ensure_ascii=False), now, now),
        )
        automation_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO automation_steps (automation_id, step_order, delay_minutes, action_type, "
            "action_config) VALUES (?, 1, 0, 'send_whatsapp_message', ?)",
            (automation_id, json.dumps(action_config, ensure_ascii=False)),
        )
        for phone, full_name in recipients:
            conn.execute(
                "INSERT INTO automation_recipients (automation_id, phone, full_name, created_at) "
                "VALUES (?, ?, ?, ?)",
                (automation_id, phone, full_name, now),
            )
        conn.commit()

    # זורעת פעם אחת את אוטומציית "ברכת מילסטון על נוכחות" (ראו _ATTENDANCE_MILESTONE_
    # ACTION_CONFIG למעלה) - אותו דפוס בדיוק כמו _seed_trial_no_show_automation
    @staticmethod
    def _seed_attendance_milestone_automation(conn):
        import datetime

        rows = conn.execute(
            "SELECT trigger_config FROM automations WHERE trigger_type = 'scheduled'"
        ).fetchall()
        for (trigger_config_json,) in rows:
            try:
                if json.loads(trigger_config_json or "{}").get("audience_source") == "arbox_attendance_milestone":
                    return
            except (ValueError, TypeError):
                continue

        now = datetime.datetime.now().isoformat(timespec="seconds")
        trigger_config = {
            "schedule_type": "daily", "time_of_day": "09:00",
            "audience_source": "arbox_attendance_milestone", "milestone_interval": 10,
        }
        cursor = conn.execute(
            "INSERT INTO automations (tenant_id, name, trigger_type, trigger_config, enabled, "
            "created_at, updated_at) VALUES (1, ?, 'scheduled', ?, 0, ?, ?)",
            ("ברכת מילסטון על נוכחות", json.dumps(trigger_config, ensure_ascii=False), now, now),
        )
        automation_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO automation_steps (automation_id, step_order, delay_minutes, action_type, "
            "action_config) VALUES (?, 1, 0, 'send_whatsapp_message', ?)",
            (automation_id, json.dumps(_ATTENDANCE_MILESTONE_ACTION_CONFIG, ensure_ascii=False)),
        )
        conn.commit()

    # מיישמת את _UPGRADE360_TEXT_TO_TEMPLATE_MIGRATIONS - סורקת את כל האוטומציות המתוזמנות
    # הקיימות, ומחליפה action_config רק לשורה שתוכנה תואם *בדיוק* לטקסט המקורי הלא-ערוך (אותו
    # עיקרון כמו שאר המיגרציות למעלה - משווה dict מפוענח, לא מחרוזת גולמית, כדי לא להיתקע
    # שוב על ensure_ascii). לא תלויה ב-id/שם - עובדת על כל אוטומציה מתאימה שנמצא, כולל אם
    # נוספו/שוכפלו עוד כאלה בעתיד
    @staticmethod
    def _migrate_upgrade360_automations_to_templates(conn):
        rows = conn.execute(
            "SELECT s.id, s.action_config FROM automation_steps s "
            "JOIN automations a ON a.id = s.automation_id WHERE a.trigger_type = 'scheduled'"
        ).fetchall()
        for step_id, action_config_json in rows:
            try:
                current_config = json.loads(action_config_json)
            except (ValueError, TypeError):
                continue
            for old_config, new_config in _UPGRADE360_TEXT_TO_TEMPLATE_MIGRATIONS:
                if current_config == old_config:
                    conn.execute(
                        "UPDATE automation_steps SET action_config = ? WHERE id = ?",
                        (json.dumps(new_config, ensure_ascii=False), step_id),
                    )
                    conn.commit()
                    break

    def close(self):
        self.conn.close()

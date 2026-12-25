# תפקידים במערכת. הערך "admin" נשמר כמו שהוא בבסיס הנתונים (משתמשים קיימים), ומוצג כ"בעלים".
# "user" הוא התפקיד הישן (לפני 25/12/2026): מתנהג כמו קודם - רק לידים ששויכו אליו, והרשאות מסומנות ידנית
ADMIN = "admin"      # בעלים - הכל
MANAGER = "manager"  # מנהל/ת - הכל חוץ מניהול מערכת (משתמשים, חיבורים, שימוש Arbox)
SALES = "sales"      # מכירות - לידים, שיחות בוט, תורים; לקוחות לצפייה
USER = "user"

ROLE_LABELS = {ADMIN: "בעלים", MANAGER: "מנהל/ת", SALES: "מכירות", USER: "משתמש/ת"}
# התפקידים שאפשר לבחור ביצירה/עריכה של משתמש (user נשאר רק למשתמשים ותיקים)
ASSIGNABLE_ROLES = [ADMIN, MANAGER, SALES]

# יכולות (מה רואים/עושים) - נבדקות ב-capability_required (core/auth.py) ובתבניות דרך can()
CAP_SYSTEM = "system"                    # משתמשים, אינטגרציות, שימוש Arbox
CAP_MARKETING = "marketing"              # אוטומציות, קמפיינים, תבניות וואטסאפ, רשימת החרגה
CAP_BOT = "bot"                          # שיחות בוט (קריאה ומענה ללקוחות) והתראות על הודעות חדשות
CAP_ALL_LEADS = "all_leads"              # רואה את כל הלידים (לא רק ששויכו אליה)
CAP_EDIT_QUICK_REPLIES = "edit_quick_replies"  # עריכת ספריית התגובות המהירות המשותפת
CAP_EDIT_CUSTOMERS = "edit_customers"    # לקוחה חדשה, חשבונית, רכישת מנוי, קישור תור (מכירות - צפייה בלבד)

_ROLE_CAPS = {
    MANAGER: {CAP_MARKETING, CAP_BOT, CAP_ALL_LEADS, CAP_EDIT_QUICK_REPLIES, CAP_EDIT_CUSTOMERS},
    SALES: {CAP_BOT, CAP_ALL_LEADS},
    USER: {CAP_EDIT_CUSTOMERS},  # התפקיד הישן - כמו שהיה: עורכת לקוחות, בלי שיחות בוט, רק הלידים שלה
}

# ההרשאות הישנות (מחיקות, ניהול סטטוסים וכו' - ראו PERMISSION_* ב-core/auth.py) שכל תפקיד מקבל אוטומטית.
# מכירות לא מוחקת כלום: לא לידים, לא תורים ולא לקוחות
_ROLE_PERMISSIONS = {
    MANAGER: {"manage_appointments", "manage_leads", "manage_customers"},
    SALES: set(),
}


def role_label(role):
    return ROLE_LABELS.get(role, role or "")


def can(user, capability):
    if not user:
        return False
    role = user.get("role")
    if role == ADMIN:
        return True
    return capability in _ROLE_CAPS.get(role, ())


def has_permission(user, permission):
    if not user:
        return False
    role = user.get("role")
    if role == ADMIN:
        return True
    return permission in _ROLE_PERMISSIONS.get(role, ()) or permission in (user.get("permissions") or [])

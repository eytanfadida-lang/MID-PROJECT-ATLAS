import secrets
from functools import wraps

from flask import abort, request, session, redirect, url_for

from atlas.core import roles
from atlas.paths import secret

PERMISSION_MANAGE_USERS = "manage_users"
PERMISSION_MANAGE_APPOINTMENTS = "manage_appointments"
PERMISSION_MANAGE_LEADS = "manage_leads"
PERMISSION_MANAGE_CUSTOMERS = "manage_customers"

SECRET_KEY_FILE = secret(".flask_secret")


# טוענת מפתח session קבוע מקובץ מקומי (יוצרת אותו אם לא קיים), כדי שהפעלה מחדש
# של השרת לא תנתק את כל המשתמשים המחוברים ולא תפיל בקשות בגלל אי-התאמת CSRF
def load_secret_key():
    if SECRET_KEY_FILE.exists():
        return SECRET_KEY_FILE.read_text().strip()

    key = secrets.token_hex(32)
    SECRET_KEY_FILE.write_text(key)
    return key


# מחזירה את טוקן ה-CSRF של ה-session הנוכחי, ויוצרת אחד חדש אם עדיין אין
def generate_csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_hex(16)
    return session["csrf_token"]


# מריצה בכל בקשה (before_request): מוודאת שכל POST נושא טוקן CSRF תואם ל-session.
# /tasks/* מוחרג - אלה endpoints המיועדים לשירותים חיצוניים (בלי session דפדפן),
# ומאובטחים בטוקן סודי משלהם במקום
def validate_csrf():
    if request.method != "POST":
        return
    # /gateway/* - תהליך חיבור הוואטסאפ (gateway/), מוגן בטוקן משותף (services/gateway_auth.py)
    # /api/extension/* - תוסף ה-Chrome, מוגן בטוקן פר-משתמש (core/api_auth.py) - גם בלי session דפדפן
    if (
        request.path.startswith("/tasks/")
        or request.path.startswith("/gateway/")
        or request.path.startswith("/api/extension/")
    ):
        return
    token = session.get("csrf_token")
    submitted = request.form.get("csrf_token", "")
    if not token or not secrets.compare_digest(token, submitted):
        abort(400)


def current_user():
    return session.get("user")


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if current_user() is None:
            return redirect(url_for("auth.login"))
        return view(*args, **kwargs)

    return wrapped


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if user is None:
            return redirect(url_for("auth.login"))
        if user["role"] != roles.ADMIN:
            abort(403)
        return view(*args, **kwargs)

    return wrapped


def permission_required(permission):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            user = current_user()
            if user is None:
                return redirect(url_for("auth.login"))
            if not roles.has_permission(user, permission):
                abort(403)
            return view(*args, **kwargs)

        return wrapped

    return decorator


# גישה לפי יכולת של התפקיד (ראו CAP_* ב-core/roles.py) - למשל שיחות בוט למכירות ולמנהל/ת, אוטומציות רק למנהל/ת
def capability_required(capability):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            user = current_user()
            if user is None:
                return redirect(url_for("auth.login"))
            if not roles.can(user, capability):
                abort(403)
            return view(*args, **kwargs)

        return wrapped

    return decorator

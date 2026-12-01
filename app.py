import io
import os
import re
import secrets
import smtplib
import sqlite3
import time
import uuid
from functools import wraps
from datetime import datetime, date, timedelta
from pathlib import Path
import bcrypt
from email.message import EmailMessage
from flask import Flask, render_template, url_for, redirect, session, request, flash, send_file, jsonify, current_app
from authlib.integrations.flask_client import OAuth
from dotenv import load_dotenv
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.platypus import SimpleDocTemplate, Paragraph, Table, TableStyle, Spacer
from werkzeug.utils import secure_filename
from database import (get_user_by_email, get_all_events,
                      add_event, update_event, delete_event, get_donor_by_email, create_appointment,
                      get_donor_upcoming_appointments, get_bookable_events, cancel_donor_appointment, get_db_connection,
                      get_donation_history, get_user_details, init_db)
import random

load_dotenv()

# Admin login (the admin account is not stored in the users table's password column)
ADMIN_EMAIL = 'admin@bloodbank.com'
ADMIN_PASSWORD = 'Password@123'

app = Flask(__name__)
from flask.json.provider import DefaultJSONProvider

class AppJSONProvider(DefaultJSONProvider):
    def default(self, o):
        if isinstance(o, (set, frozenset)):
            return sorted(o, key=str)      # sets become sorted lists
        if isinstance(o, sqlite3.Row):
            return dict(o)                 # rows become dicts
        return super().default(o)


app.json = AppJSONProvider(app)
app.secret_key = os.getenv('FLASK_SECRET_KEY', 'a-very-secure-permanent-fallback-key')
# Absolute path, so uploads land in static/ no matter which folder the app is started from
app.config['UPLOAD_FOLDER'] = os.path.join(app.root_path, 'static', 'uploads', 'announcements')

with app.app_context():
    init_db()

oauth = OAuth(app)


# ============================================================
# Access control
# ============================================================
DASHBOARDS = {
    'admin': 'admin_dashboard',
    'hospital_staff': 'hospital_staff_dashboard',
    'blood_bank_staff': 'blood_bank_staff_dashboard',
    'donor': 'donor_dashboard',
}


def _dashboard_for(role):
    return DASHBOARDS.get(role or 'donor', 'donor_dashboard')


def _session_account_active():
    """False when the logged-in account has since been deleted or deactivated."""
    email = (session.get('user_email') or '').strip().lower()
    if not email:
        return False
    if session.get('role') == 'admin':
        return True
    conn = get_db_connection()
    try:
        row = conn.execute("SELECT status FROM users WHERE email = ?", (email,)).fetchone()
    finally:
        conn.close()
    return bool(row) and str(row['status'] or 'Active').strip().lower() != 'inactive'


def role_required(*roles, api=False):
    """Only let logged-in users with one of `roles` open the page.
    api=True answers with JSON instead of redirecting (for fetch() calls)."""
    def decorator(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            def deny(message, code):
                return jsonify(success=False, ok=False, message=message, error=message), code

            role = session.get('role')
            if not role or not session.get('user_email'):
                if api:
                    return deny("Your session has expired. Please log in again.", 401)
                next_page = request.endpoint if request.method == 'GET' and not kwargs else None
                return redirect(url_for('login', next=next_page))

            if not _session_account_active():
                session.clear()
                if api:
                    return deny("Your account has been deactivated.", 401)
                flash("Your account has been deactivated. Please contact the administrator.", "error")
                return redirect(url_for('login'))

            if session.get('force_pw_change'):
                if api:
                    return deny("Please set a new password first.", 403)
                return redirect(url_for('reset_password'))

            if roles and role not in roles:
                if api:
                    return deny("You do not have permission to do this.", 403)
                return redirect(url_for(_dashboard_for(role)))

            return view(*args, **kwargs)
        return wrapper
    return decorator


# ============================================================
# One-time passwords (stored hashed: the session cookie is readable by the browser)
# ============================================================
OTP_TTL_SECONDS = 10 * 60
OTP_MAX_ATTEMPTS = 5


def _otp_digest(otp):
    return hmac.new(app.secret_key.encode('utf-8'), otp.encode('utf-8'), 'sha256').hexdigest()


def _issue_otp():
    """Create a fresh 6-digit code, remember only its hash, return the code."""
    otp = f"{secrets.randbelow(1_000_000):06d}"
    session['pending_otp'] = _otp_digest(otp)
    session['otp_issued_at'] = time.time()
    session['otp_attempts'] = 0
    return otp


def _hash_password(plain_password):
    return bcrypt.hashpw(plain_password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def register_user(email, plain_password=None, hashed_password=None):
    email = email.strip().lower()

    if hashed_password is None:
        hashed_password = _hash_password(plain_password)

    conn = get_db_connection()

    try:
        conn.execute(
            """
            INSERT INTO users (
                full_name,
                email,
                hashed_password,
                role,
                created_at
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            (email, email, hashed_password, "donor",
             datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        )

        conn.commit()
        print("Registration successful!")
        return True

    except sqlite3.IntegrityError as e:
        print("Registration failed:", e)
        return False

    except sqlite3.Error as e:
        print("Database error:", e)
        return False

    finally:
        conn.close()


oauth.register(
    name='google',
    client_id=os.getenv('GOOGLE_CLIENT_ID'),
    client_secret=os.getenv('GOOGLE_CLIENT_SECRET'),
    server_metadata_url='https://accounts.google.com/.well-known/openid-configuration',
    client_kwargs={'scope': 'openid email profile'}
)

oauth.register(
    name='facebook',
    client_id=os.getenv('FACEBOOK_CLIENT_ID'),
    client_secret=os.getenv('FACEBOOK_CLIENT_SECRET'),
    access_token_url='https://graph.facebook.com/v18.0/oauth/access_token',
    authorize_url='https://www.facebook.com/v18.0/dialog/oauth',
    api_base_url='https://graph.facebook.com/v18.0/',
    client_kwargs={'scope': 'email public_profile'}
)

oauth.register(
    name='x',
    client_id=os.getenv('X_CLIENT_ID'),
    api_base_url='https://api.x.com/2/',
    authorize_url='https://x.com/i/oauth2/authorize',
    access_token_url='https://api.x.com/2/oauth2/token',
    client_kwargs={
        'scope': 'tweet.read users.read offline.access',
        'code_challenge_method': 'S256'
    }
)


SOCIAL_PROVIDERS = ('google', 'facebook', 'x')


@app.route('/login/<provider>')
def oauth_login(provider):
    if provider not in SOCIAL_PROVIDERS:
        return "Provider not found", 400

    client = getattr(oauth, provider)
    label = 'X' if provider == 'x' else provider.capitalize()
    if not client.client_id:
        flash(f"{label} login is not available right now. Please log in with your email.", "error")
        return redirect(url_for('login'))

    try:
        redirect_uri = url_for('oauth_authorize', provider=provider, _external=True)
        return client.authorize_redirect(redirect_uri)
    except Exception as e:
        print("OAuth start failed:", e)
        flash(f"{label} login is not available right now. Please log in with your email.", "error")
        return redirect(url_for('login'))


@app.route('/authorize/<provider>')
def oauth_authorize(provider):
    if provider not in SOCIAL_PROVIDERS:
        return "Unsupported Provider", 400

    try:
        if provider == 'google':
            token = oauth.google.authorize_access_token()
            profile = token.get('userinfo') or {}
        elif provider == 'facebook':
            oauth.facebook.authorize_access_token()
            profile = oauth.facebook.get('me?fields=id,name,email').json()
        else:
            oauth.x.authorize_access_token()
            profile = (oauth.x.get('users/me').json() or {}).get('data', {})
    except Exception as e:
        print("OAuth callback failed:", e)
        flash("Social login failed. Please try again or log in with your email.", "error")
        return redirect(url_for('login'))

    email = (profile.get('email') or '').strip().lower()
    name = (profile.get('name') or '').strip()
    if not email:
        flash("We could not get an email address from that account. "
              "Please sign up with your email instead.", "error")
        return redirect(url_for('login'))

    if email == ADMIN_EMAIL:
        flash("Please log in to the admin account with its password.", "error")
        return redirect(url_for('login'))

    user = get_user_by_email(email)
    if user is None:
        # First social login creates a donor account with an unusable random password
        if not register_user(email, secrets.token_urlsafe(24)):
            flash("Could not create your account. Please try again.", "error")
            return redirect(url_for('login'))
        if name:
            conn = get_db_connection()
            try:
                conn.execute("UPDATE users SET full_name = ? WHERE email = ?", (name, email))
                conn.commit()
            finally:
                conn.close()
        user = get_user_by_email(email)

    if str(user['status'] or 'Active').strip().lower() == 'inactive':
        flash("Your account has been deactivated. Please contact the administrator.", "error")
        return redirect(url_for('login'))

    role = str(user['role'] or 'donor').strip().lower().replace(' ', '_')
    session.clear()
    session['user_email'] = email
    session['user_name'] = user['full_name'] or name or email
    session['role'] = role
    session['organisation'] = (user['organisation'] or None) if 'organisation' in user.keys() else None
    return redirect(url_for(_dashboard_for(role)))


@app.route("/")
def index():
    events = get_bookable_events()

    conn = get_db_connection()
    try:
        stock = _current_stock(conn)
    finally:
        conn.close()

    descriptions = {
        'Critical': 'Urgently needed. Please donate if you can.',
        'Low': 'Running low. Donations are welcome.',
        'Sufficient': 'Sufficient inventory',
    }
    css_status = {'Critical': 'Critical', 'Low': 'Low', 'Sufficient': 'Stable'}
    # The homepage card shows the four blood types most in need
    most_needed = sorted(BLOOD_TYPES, key=lambda t: (stock.get(t, 0), BLOOD_TYPES.index(t)))[:4]
    blood_stock = [{
        'blood_group': t,
        'status': css_status[_stock_level(stock.get(t, 0))],
        'description': descriptions[_stock_level(stock.get(t, 0))],
    } for t in most_needed]

    return render_template("general/index.html", events=events, blood_stock=blood_stock)


@app.route("/about")
def about():
    return render_template("general/about.html")


import hmac


def _clean_next(value):
    """Only accept the name of one of our own pages that needs no arguments
    (e.g. 'rewards'); anything else, including the text 'None', is dropped."""
    value = (value or '').strip()
    rule = next((r for r in app.url_map.iter_rules() if r.endpoint == value), None)
    if rule is None or rule.arguments or 'GET' not in rule.methods:
        return None
    return value


def _start_otp_flow(email, name, role, next_page, organisation=None, must_change=False):
    """Store the pending login in the session, email the OTP, show the verify page."""
    otp = _issue_otp()

    session['pending_email'] = email
    session['pending_name'] = name
    session['pending_role'] = role
    session['next_page'] = next_page
    session['pending_organisation'] = organisation
    session['pending_must_change'] = bool(must_change)

    send_otp_email(email, otp)
    return render_template("general/verification.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    session.pop('is_reset_flow', None)
    next_page = _clean_next(request.args.get('next') or request.form.get('next'))

    if request.method == "GET":
        return render_template("general/login.html", next=next_page or '')

    email = (request.form.get("email") or "").strip().lower()
    password = (request.form.get("password") or "").strip()

    def fail(message="Invalid credentials!"):
        flash(message, "error")
        return render_template("general/login.html", next=next_page or '')

    if not email or not password:
        return fail()

    # ---------- Admin login (credentials from environment variables) ----------
    admin_email = ADMIN_EMAIL
    admin_password = ADMIN_PASSWORD

    if admin_email and email == admin_email:
        password_ok = hmac.compare_digest(
            password.encode("utf-8"), admin_password.encode("utf-8")
        )
        if not password_ok:
            return fail()

        # Make sure the admin has a row in users, so notifications work
        conn = get_db_connection()
        try:
            existing_admin = conn.execute(
                "SELECT id FROM users WHERE email = ?", (email,)
            ).fetchone()
            if not existing_admin:
                conn.execute("""
                    INSERT INTO users (full_name, email, hashed_password, role, created_at)
                    VALUES (?, ?, ?, 'admin', datetime('now', 'localtime'))
                """, ("Admin", email, "DUMMY_ADMIN_HASH"))
                conn.commit()
        finally:
            conn.close()

        return _start_otp_flow(email, "Admin", "admin", next_page, organisation=None)

    # ---------- Normal users (donor, hospital staff, blood bank staff) ----------
    user = get_user_by_email(email)
    if not user:
        return fail()

    user_keys = user.keys()
    stored_hash = user['hashed_password'] if 'hashed_password' in user_keys else None
    if not stored_hash:
        return fail()

    try:
        hashed_bytes = stored_hash.encode('utf-8') if isinstance(stored_hash, str) else stored_hash
        password_ok = bcrypt.checkpw(password.encode('utf-8'), hashed_bytes)
    except ValueError:
        # Malformed or placeholder hash
        password_ok = False

    if not password_ok:
        return fail()

    account_status = user['status'] if 'status' in user_keys else 'Active'
    if str(account_status or 'Active').strip().lower() == 'inactive':
        return fail("Your account has been deactivated. Please contact the administrator.")

    user_name = user['full_name'] if ('full_name' in user_keys and user['full_name']) else email
    role = user['role'] if ('role' in user_keys and user['role']) else 'donor'
    user_role = str(role).strip().lower().replace(' ', '_')

    # Pull the staff member's organisation (hospital / blood bank) from their user row.
    # Tries the likely column names; change the list if yours is different.
    organisation = None
    for column in ('organisation', 'organization', 'hospital_name'):
        if column in user_keys and user[column]:
            organisation = str(user[column]).strip()
            break

    must_change = bool(user['must_change_password']) if 'must_change_password' in user_keys else False

    return _start_otp_flow(email, user_name, user_role, next_page,
                           organisation=organisation, must_change=must_change)

@app.route("/check_email", methods=["GET", "POST"])
def check_email():
    if request.method == "POST":
        entered_email = (request.form.get('email') or '').strip().lower()
        user = get_user_by_email(entered_email) if entered_email else None

        admin_email = ADMIN_EMAIL

        if admin_email and entered_email == admin_email:
            return render_template("general/check_email.html",
                                   error_popup="Admin password can't be reset here! Contact IT department!")

        if not user:
            return render_template("general/check_email.html", error_popup="No email found! Please try again.")
        else:
            otp = _issue_otp()

            session['pending_email'] = entered_email
            session['is_reset_flow'] = True

            send_otp_email(entered_email, otp)

            return render_template("general/verification.html")
    return render_template("general/check_email.html")


def update_password(email, new_password):

    safe_password = (new_password or "").strip()

    hashed_password = bcrypt.hashpw(
        safe_password.encode("utf-8"),
        bcrypt.gensalt()
    ).decode("utf-8")

    conn = get_db_connection()

    try:
        cursor = conn.execute(
            """
            UPDATE users
            SET hashed_password = ?, must_change_password = 0
            WHERE email = ?
            """,
            (hashed_password, email.strip().lower())
        )

        conn.commit()

        if cursor.rowcount == 0:
            print("No account found for password update.")
    finally:
        conn.close()

@app.route("/reset_password", methods=["GET", "POST"])
def reset_password():
    if not session.get('otp_verified') or not session.get('pending_email'):
        return redirect(url_for('check_email'))

    if request.method == "POST":
        new_password = request.form.get('new_password') or ''
        confirm_password = request.form.get('confirm_new_password') or ''

        if new_password != confirm_password:
            return render_template("general/reset_password.html", error_popup="The password does not match!")

         # --- PASSWORD CONSTRAINTS VALIDATION ---
        # Example rules: Minimum 8 characters, at least one letter and one number
        if len(new_password) < 8:
            return render_template("general/reset_password.html",
                                    error_popup="Password must be at least 8 characters long!")

        if not re.search(r"[A-Za-z]", new_password) or not re.search(r"[0-9]", new_password):
            return render_template("general/reset_password.html",
                                     error_popup="Password must contain at least one letter and one number!")

        if len(new_password) > 128:
            return render_template("general/reset_password.html",
                                   error_popup="Password must be 128 characters or fewer!")

        email = session.get('pending_email')
        update_password(email, new_password)

        session.pop('pending_email', None)
        session.pop('is_reset_flow', None)
        session.pop('otp_verified', None)

        # First login with a temporary password: already logged in, go straight on
        if session.pop('force_pw_change', None):
            flash("Password successfully updated!", "success")
            return redirect(url_for(_dashboard_for(session.get('role'))))

        flash("Password successfully updated!", "success")
        return redirect(url_for('login'))

    return render_template("general/reset_password.html")


def send_otp_email(to_email, otp):
    # verification otp bypass for testing
    print(f"This is the test otp: {otp}")

    message = EmailMessage()
    message.set_content(
        f"Your verification code is: {otp} \nThis code will expire shortly. Do not share it with anyone. ")
    message['Subject'] = "Blood Bank Management System Verification Code"
    message['From'] = os.getenv('MAIL_USERNAME')
    message['To'] = to_email

    try:
        with smtplib.SMTP_SSL('smtp.gmail.com', 465, timeout=5) as server:
            server.login(os.getenv('MAIL_USERNAME'), os.getenv('MAIL_PASSWORD'))
            server.send_message(message)
        return True
    except Exception as e:
        print("SMTP error/timeout skipped: ", e)
        return False


def _signup_error(message, next_page=None):
    return render_template("general/signup.html", error_popup=message, next=next_page or '')


@app.route("/signup", methods=["GET", "POST"])
def signup():
    session.pop("is_reset_flow", None)

    next_page = _clean_next(request.args.get("next") or request.form.get("next"))

    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        confirm_password = request.form.get("confirm_password") or ""

        if not email or not password:
            return render_template(
                "general/signup.html",
                error_popup="Please enter your email and password."
            )

        if password != confirm_password:
            return render_template(
                "general/signup.html",
                error_popup="Passwords do not match!"
            )
        # --- PASSWORD CONSTRAINTS VALIDATION ---
        if not EMAIL_RE.match(email) or len(email) > 254:
            return _signup_error("Please enter a valid email address.", next_page)

        if len(password) < 8:
            return render_template(
                "general/signup.html",
                error_popup="Password must be at least 8 characters long!"
            )

        if len(password) > 128:
            return _signup_error("Password must be 128 characters or fewer!", next_page)

        if not re.search(r"[A-Za-z]", password) or not re.search(r"[0-9]", password):
            return render_template(
                "general/signup.html",
                error_popup="Password must contain at least one letter and one number!"
            )

        if get_user_by_email(email):
            return render_template(
                "general/signup.html",
                error_popup="This email is already registered. Please log in."
            )

        otp = _issue_otp()

        session.pop("is_reset_flow", None)
        session["pending_email"] = email
        # Only the bcrypt hash goes in the (browser-readable) session cookie
        session["pending_password_hash"] = _hash_password(password)

        if next_page:
            session["next_page"] = next_page

        send_otp_email(email, otp)

        return render_template("general/verification.html")

    return render_template("general/signup.html", next=next_page or '')


@app.route("/verification", methods=["POST"])
def verification():
    entered_otp = (request.form.get("otp") or "").strip()
    generated_otp = session.get("pending_otp")

    if not generated_otp:
        return render_template(
            "general/verification.html",
            error_popup="Your verification code has expired. Please go back and request a new one."
        )

    if time.time() - float(session.get("otp_issued_at") or 0) > OTP_TTL_SECONDS:
        session.pop("pending_otp", None)
        return render_template(
            "general/verification.html",
            error_popup="Your verification code has expired. Please go back and request a new one."
        )

    if not hmac.compare_digest(_otp_digest(entered_otp), generated_otp):
        attempts = int(session.get("otp_attempts") or 0) + 1
        session["otp_attempts"] = attempts
        if attempts >= OTP_MAX_ATTEMPTS:
            session.pop("pending_otp", None)
            return render_template(
                "general/verification.html",
                error_popup="Too many incorrect attempts. Please go back and request a new code."
            )
        return render_template(
            "general/verification.html",
            error_popup="Invalid OTP. Try again!"
        )

    session.pop("pending_otp", None)
    session.pop("otp_issued_at", None)
    session.pop("otp_attempts", None)

    # Password reset flow
    if session.get("is_reset_flow"):
        session["otp_verified"] = True
        return redirect(url_for("reset_password"))

    pending_password_hash = session.get("pending_password_hash")
    email = session.get("pending_email")

    # Create the account only after OTP verification
    if pending_password_hash and email:
        if not register_user(email, hashed_password=pending_password_hash):
            session.pop("pending_password_hash", None)
            session.pop("pending_email", None)
            session.pop("pending_organisation", None)

            return render_template(
                "general/signup.html",
                error_popup=(
                    "Registration failed. Please try logging in "
                    "or signing up with another email."
                )
            )

        session.pop("pending_password_hash", None)
        session.pop("pending_email", None)
        session.pop("pending_organisation", None)

        session["user_email"] = email
        session["user_name"] = "User"
        session["role"] = "donor"
        session["organisation"] = None

    else:
        # Handle other OTP flows that already have a pending user
        email = session.pop("pending_email", None)
        name = session.pop("pending_name", "User")
        role = session.pop("pending_role", "donor")
        organisation = session.pop("pending_organisation", None)
        must_change = session.pop("pending_must_change", False)

        if not email:
            return redirect(url_for("login"))

        session["user_email"] = email
        session["user_name"] = name
        session["role"] = role
        session["organisation"] = organisation

        # Staff created by the admin log in with a temporary password: make them change it
        if must_change:
            session["otp_verified"] = True
            session["pending_email"] = email
            session["force_pw_change"] = True
            session.pop("next_page", None)
            return redirect(url_for("reset_password"))

    target_page = session.pop("next_page", None)

    if not target_page or target_page == "None":
        role = session.get("role", "donor")

        if role == "admin":
            target_page = "admin_dashboard"
        elif role == "hospital_staff":
            target_page = "hospital_staff_dashboard"
        elif role == "blood_bank_staff":
            target_page = "blood_bank_staff_dashboard"
        else:
            target_page = "donor_dashboard"

    try:
        return redirect(url_for(target_page))
    except Exception:
        return redirect(url_for("donor_dashboard"))


@app.route('/quiz', methods=['GET', 'POST'])
def quiz():
    return render_template("general/quiz.html")


@app.route('/donor_quiz', methods=['GET', 'POST'])
@role_required('donor')
def donor_quiz():
    return render_template("donor/donor_quiz.html")


@app.route('/donor_faq', methods=['GET', 'POST'])
@role_required('donor')
def donor_faq():
    return render_template("donor/donor_faq.html")


from flask import request, redirect, url_for, render_template, session, flash

from flask import request, redirect, url_for, render_template, session, flash


@app.route('/announcements')
@role_required('donor')
def announcements():

    # 1. Get query parameters from URL
    search_query = request.args.get('q', '').strip()
    filter_date = request.args.get('date', '').strip()

    conn = get_db_connection()
    try:
        # 2. Base query
        sql = """
            SELECT announcement_id, title, category, message, image_filename, created_at, status
              FROM announcements
             WHERE status = 'Published'
               AND announcement_id NOT IN (
                   SELECT announcement_id FROM hidden_announcements WHERE user_id = ?)
        """
        params = [_get_user_id_from_session() or 0]

        # 3. Dynamic Keyword Search (Title, Category, or Message)
        if search_query:
            sql += " AND (title LIKE ? OR category LIKE ? OR message LIKE ?)"
            wildcard = f"%{search_query}%"
            params.extend([wildcard, wildcard, wildcard])

        # 4. Reliable SQLite Date Filter (Matches start of created_at string)
        if filter_date and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", filter_date):
            filter_date = ''
        if filter_date:
            sql += " AND created_at LIKE ?"
            params.append(f"{filter_date}%")

        sql += " ORDER BY created_at DESC"

        announcements_list = conn.execute(sql, params).fetchall()
    finally:
        conn.close()

    # 5. Pass parameters back to template so values stay in the input boxes
    return render_template(
        "donor/donor_announcement.html",
        announcements=announcements_list,
        search_query=search_query,
        filter_date=filter_date
    )



from datetime import datetime  # put with your other imports at the top


def create_notification(title, message, target_role='all', specific_user_id=None):
    conn = get_db_connection()
    conn.row_factory = sqlite3.Row

    if specific_user_id:
        conn.execute("""
            INSERT INTO notifications (user_id, title, message, created_at)
            VALUES (?, ?, ?, datetime('now', 'localtime'))
        """, (specific_user_id, title, message))
    elif target_role and target_role != 'all':
        users = conn.execute("SELECT id FROM users WHERE role = ?", (target_role,)).fetchall()
        for u in users:
            conn.execute("""
                INSERT INTO notifications (user_id, title, message, created_at)
                VALUES (?, ?, ?, datetime('now', 'localtime'))
            """, (u['id'], title, message))
    else:
        users = conn.execute("SELECT id FROM users").fetchall()
        for u in users:
            conn.execute("""
                INSERT INTO notifications (user_id, title, message, created_at)
                VALUES (?, ?, ?, datetime('now', 'localtime'))
            """, (u['id'], title, message))

    conn.commit()
    conn.close()

def _parse_dt(value):
    text = str(value or "")
    for fmt, has_time in (("%Y-%m-%d %H:%M:%S", True), ("%Y-%m-%d", False)):
        try:
            return datetime.strptime(text[:19] if has_time else text[:10], fmt), has_time
        except ValueError:
            continue
    return None, False


def _format_volume(value):
    try:
        return f"{float(value):g} ml"
    except (TypeError, ValueError):
        return "—"


@app.context_processor
def inject_notifications():
    empty = dict(unread_notifications=[], unread_count=0)

    user_id = _get_user_id_from_session()
    if not user_id:
        return empty

    conn = get_db_connection()
    conn.row_factory = sqlite3.Row
    try:
        notifications = conn.execute("""
            SELECT * FROM notifications
            WHERE user_id = ? AND is_read = 0
            ORDER BY id DESC LIMIT 5
        """, (user_id,)).fetchall()

        unread_count = conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE user_id = ? AND is_read = 0",
            (user_id,)
        ).fetchone()[0]
    except Exception:
        return empty
    finally:
        conn.close()

    return dict(unread_notifications=notifications, unread_count=unread_count)


def _get_user_id_from_session():
    """Return the logged-in user's users.id, or None."""
    email = (session.get('user_email') or "").strip().lower()
    if not email:
        return None

    conn = get_db_connection()
    conn.row_factory = sqlite3.Row
    try:
        user = conn.execute(
            "SELECT id FROM users WHERE email = ?", (email,)
        ).fetchone()
    finally:
        conn.close()
    return user['id'] if user else None

@app.route('/notifications/read/<int:notif_id>', methods=['POST'])
def mark_notification_read(notif_id):
    user_id = _get_user_id_from_session()
    if not user_id:
        return redirect(url_for('login'))

    conn = get_db_connection()
    try:
        conn.execute("""
            UPDATE notifications SET is_read = 1
            WHERE id = ? AND user_id = ?
        """, (notif_id, user_id))
        conn.commit()
    finally:
        conn.close()

    return redirect(request.referrer or url_for('index'))


@app.route('/donation_history')
@role_required('donor')
def donation_history():
    donor = get_donor_by_email(session.get("user_email"))

    if donor:
        history = get_donation_history(donor["donor_id"])
    else:
        history = {
            "records": [],
            "total_donations": 0,
            "year_donations": 0,
            "current_year": date.today().year,
            "last_donation_day": "—",
            "last_donation_year": "No donations yet",
        }

    return render_template("donor/donation_history.html", **history)


@app.route('/donor_announcement', methods=['GET', 'POST'])
def donor_announcement():
    # Old address of the donor announcements page
    return redirect(url_for('announcements'))

@app.route('/staff_report/<report_type>', methods=['GET'])
@role_required('blood_bank_staff')
def staff_report_details(report_type):
    allowed_reports = [
        'blood_stock',
        'low_stock',
        'blood_request',
        'users',
        'donations'
    ]

    if report_type not in allowed_reports:
        return "Report not found", 404

    # Same numbers as the admin report, so the two reports always agree
    report = _load_report()
    report = {k: v for k, v in report.items() if not k.startswith('_')}
    return render_template(
        "blood_bank_staff/staff_report_details.html",
        report_type=report_type,
        **report
    )


@app.route('/blood_request', methods=['GET'])
@role_required('blood_bank_staff')
def blood_request():
    # Hospitals submit requests from /hospital_staff/blood_request; staff only review them here
    conn = get_db_connection()
    try:
        requests = conn.execute("""
            SELECT
                request_id AS id,
                hospital_name,
                blood_group AS blood_type,
                units_requested AS quantity,
                request_date AS requested_date,
                reason,
                status
            FROM blood_requests
            ORDER BY request_date DESC
        """).fetchall()
    finally:
        conn.close()

    return render_template(
        "blood_bank_staff/blood_request.html",
        requests=requests
    )

@app.route('/approve_blood_request/<int:request_id>', methods=['POST'])
@role_required('blood_bank_staff')
def approve_blood_request(request_id):
    """Approve only when enough unexpired stock exists, and issue those units
    (oldest expiry first) so the inventory goes down."""
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        req = conn.execute("""
            SELECT staff_id, hospital_name, blood_group, units_requested
            FROM blood_requests
            WHERE request_id = ? AND status = 'Pending'
        """, (request_id,)).fetchone()

        if not req:
            flash("This request has already been processed.", "error")
            return redirect(url_for('blood_request'))

        needed = int(req['units_requested'] or 0)
        units = conn.execute("""
            SELECT donation_id FROM donations
            WHERE blood_group = ? AND status = 'Available'
              AND date(expiry_date) >= date(?)
            ORDER BY date(expiry_date), donation_id
            LIMIT ?
        """, (req['blood_group'], _today(), needed)).fetchall()

        if needed < 1 or len(units) < needed:
            flash(f"Not enough {req['blood_group']} stock to approve this request "
                  f"({len(units)} of {needed} unit(s) available).", "error")
            return redirect(url_for('blood_request'))

        issued_at = _now()
        conn.executemany(
            "UPDATE donations SET status = 'Issued', status_changed_at = ?, request_id = ? "
            "WHERE donation_id = ?",
            [(issued_at, request_id, u['donation_id']) for u in units])
        conn.execute("UPDATE blood_requests SET status = 'Approved' WHERE request_id = ?",
                     (request_id,))
        conn.commit()
    finally:
        if conn.in_transaction:
            conn.rollback()
        conn.close()

    _refresh_stock_alerts()          # issuing units may push this type below the minimum
    create_notification(
        "Blood Request Approved",
        f"Your request for {req['units_requested']} unit(s) of {req['blood_group']} "
        f"({req['hospital_name']}) was approved.",
        specific_user_id=req['staff_id']
    )
    flash(f"Request approved: {needed} unit(s) of {req['blood_group']} issued to {req['hospital_name']}.",
          "success")
    return redirect(url_for('blood_request'))


@app.route('/reject_blood_request/<int:request_id>', methods=['POST'])
@role_required('blood_bank_staff')
def reject_blood_request(request_id):
    conn = get_db_connection()

    try:
        req = conn.execute("""
            SELECT staff_id, hospital_name, blood_group, units_requested
            FROM blood_requests
            WHERE request_id = ? AND status = 'Pending'
        """, (request_id,)).fetchone()

        cur = conn.execute("""
            UPDATE blood_requests
            SET status = 'Rejected'
            WHERE request_id = ?
              AND status = 'Pending'
        """, (request_id,))
        conn.commit()
        changed = cur.rowcount > 0
    finally:
        conn.close()

    if changed and req:
        create_notification(
            "Blood Request Rejected",
            f"Your request for {req['units_requested']} unit(s) of {req['blood_group']} "
            f"({req['hospital_name']}) was rejected.",
            specific_user_id=req['staff_id']
        )
        flash("Request rejected.", "success")
    else:
        flash("This request has already been processed.", "error")

    return redirect(url_for('blood_request'))


@app.route('/view_blood_request', methods=['GET'])
@role_required('hospital_staff')
def view_blood_request():
    user_organisation = session.get('organisation')

    # Fallback: look it up from the logged-in user's email
    if not user_organisation:
        email = session.get('user_email')
        if not email:
            return redirect(url_for('login'))

        user = get_user_by_email(email)
        if user and 'organisation' in user.keys() and user['organisation']:
            user_organisation = str(user['organisation']).strip()
            session['organisation'] = user_organisation

    if not user_organisation:
        return render_template(
            "hospital_staff/view_blood_request.html",
            requests=[]
        )

    conn = get_db_connection()
    try:
        requests = conn.execute("""
            SELECT
                request_id AS id,
                hospital_name,
                blood_group AS blood_type,
                units_requested AS quantity,
                request_date AS requested_date,
                reason,
                status
            FROM blood_requests
            WHERE TRIM(hospital_name) = TRIM(?) COLLATE NOCASE
            ORDER BY request_date DESC
        """, (user_organisation,)).fetchall()
    finally:
        conn.close()

    return render_template(
        "hospital_staff/view_blood_request.html",
        requests=requests
    )


def send_credentials_email(to_email, full_name, temp_password):
    message = EmailMessage()
    message['Subject'] = "Blood Bank Management System - Account Creation"
    message['From'] = os.getenv('MAIL_USERNAME')
    message['To'] = to_email

    body = f"""    Hello {full_name},
    Your blood bank management system staff account has been created.

    Here are your login credentials:
    Email: {to_email}
    Temporary Password: {temp_password}

    Please log in to the system and change your password after your first log in. Thank you!
    """

    message.set_content(body)
    try:
        with smtplib.SMTP_SSL('smtp.gmail.com', 465, timeout=5) as server:
            server.login(os.getenv('MAIL_USERNAME'), os.getenv('MAIL_PASSWORD'))
            server.send_message(message)
        return True
    except Exception as e:
        print("Could not send staff credentials email:", e)
        return False


def register_staff_user(full_name, email, phone_number, role, organisation, password):
    hashed_password = bcrypt.hashpw(
        password.encode("utf-8"),
        bcrypt.gensalt()
    ).decode("utf-8")

    normalized_role = str(role).strip().lower().replace(" ", "_")
    email = email.strip().lower()
    conn = get_db_connection()

    try:
        conn.execute(
            """
            INSERT INTO users
                (full_name, email, phone_number, role, organisation, hashed_password, status,
                 created_at, must_change_password)
            VALUES (?, ?, ?, ?, ?, ?, 'Active', ?, 1)
            """,
            (
                full_name,
                email,
                phone_number,
                normalized_role,
                organisation,
                hashed_password,
                datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            )
        )
        conn.commit()
        return True, "Success"

    except sqlite3.IntegrityError as e:
        err_msg = str(e).lower()
        if "phone_number" in err_msg:
            return False, "Phone number is already registered!"
        elif "email" in err_msg:
            return False, "Email is already registered!"
        else:
            return False, "This email or phone number is already registered!"

    except sqlite3.Error as e:
        return False, f"Database error: {e}"

    finally:
        conn.close()


@app.route('/add_rewards/<int:reward_id>/toggle', methods=['POST'])
def toggle_reward_status(reward_id):
    if session.get('role') != 'admin':
        return redirect(url_for('login', next='add_rewards'))

    conn = get_db_connection()
    try:
        reward = conn.execute("SELECT * FROM rewards WHERE id = ?", (reward_id,)).fetchone()

        if reward:
            current_status = reward['status']
            new_status = 'Inactive' if current_status == 'Active' else 'Active'
            conn.execute("UPDATE rewards SET status = ? WHERE id = ?", (new_status, reward_id))
            conn.commit()
            flash(f"Reward '{reward['name']}' status updated to {new_status}.", "success")
        else:
            flash("Reward not found.", "error")
    finally:
        conn.close()
    return redirect(url_for('add_rewards'))


@app.route('/faq', methods=['GET', 'POST'])
def faq():
    return render_template("general/faq.html")


@app.route('/hospital_staff_dashboard', methods=['GET', 'POST'])
@role_required('hospital_staff')
def hospital_staff_dashboard():
    return render_template("hospital_staff/hospital_staff_dashboard.html")


# One set of stock rules for every page, the reports and the sample data
from database import (BLOOD_TYPES, MIN_THRESHOLD, DONATION_INTERVAL_DAYS,
                      stock_level as _stock_level, stock_as_of, refresh_stock_alerts)


def _today():
    return date.today().isoformat()


def _current_stock(conn):
    """{blood_group: units} on the shelf right now."""
    return stock_as_of(conn, _today())


def _refresh_stock_alerts():
    """Expire old units and raise/close low-stock alerts (notifies blood bank staff)."""
    conn = get_db_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        refresh_stock_alerts(conn, _today(), _now())
        conn.commit()
    except sqlite3.Error as e:
        print("Stock alert check failed:", e)
    finally:
        if conn.in_transaction:
            conn.rollback()
        conn.close()


@app.route('/view_blood_info', methods=['GET', 'POST'])
@role_required('admin')
def view_blood_info():
    _refresh_stock_alerts()
    conn = get_db_connection()
    try:
        rows = conn.execute("""
            SELECT blood_group,
                   COUNT(*) AS units,
                   MAX(collection_date) AS last_updated
            FROM donations
            WHERE status = 'Available'
              AND date(expiry_date) >= date(?)
            GROUP BY blood_group
        """, (_today(),)).fetchall()
    finally:
        conn.close()

    stock = {r['blood_group']: r for r in rows}

    inventory = []
    for blood_type in BLOOD_TYPES:
        row = stock.get(blood_type)
        inventory.append({
            "type": blood_type,
            "units": row['units'] if row else 0,
            "updated": (row['last_updated'] or "")[:10] if row else "No stock yet",
        })

    return render_template(
        "admin/view_blood_info.html",
        inventory=inventory,
        min_threshold=MIN_THRESHOLD,
    )


@app.route('/staff_report', methods=['GET', 'POST'])
@role_required('blood_bank_staff')
def staff_report():
    return render_template("blood_bank_staff/staff_report.html")

from datetime import datetime

@app.template_filter('fmt_date')
def fmt_date(value, fmt='%d %b %Y'):
    if not value:
        return ''
    if isinstance(value, str):
        try:
            value = datetime.strptime(value[:10], '%Y-%m-%d')
        except ValueError:
            return value
    return value.strftime(fmt)


ANNOUNCEMENT_CATEGORIES = ('Blood Donation', 'Blood Stock', 'Event', 'Urgent Notice', 'General')
ANNOUNCEMENT_TITLE_MIN, ANNOUNCEMENT_TITLE_MAX = 3, 120
ANNOUNCEMENT_MESSAGE_MIN, ANNOUNCEMENT_MESSAGE_MAX = 10, 2000
ANNOUNCEMENT_IMAGE_EXTENSIONS = {"jpg", "jpeg", "png"}


def _clean_announcement_form(form):
    """Returns ((title, category, message), None) or (None, error_message)."""
    title = ' '.join((form.get('title') or '').split())
    category = (form.get('category') or '').strip()
    message = (form.get('message') or '').strip()

    if not title or not category or not message:
        return None, 'Please fill in all required fields.'
    if not ANNOUNCEMENT_TITLE_MIN <= len(title) <= ANNOUNCEMENT_TITLE_MAX:
        return None, (f'Title must be between {ANNOUNCEMENT_TITLE_MIN} and '
                      f'{ANNOUNCEMENT_TITLE_MAX} characters.')
    if category not in ANNOUNCEMENT_CATEGORIES:
        return None, 'Please select a valid category.'
    if len(message) < ANNOUNCEMENT_MESSAGE_MIN:
        return None, f'Message must be at least {ANNOUNCEMENT_MESSAGE_MIN} characters long.'
    if len(message) > ANNOUNCEMENT_MESSAGE_MAX:
        return None, f'Message must be {ANNOUNCEMENT_MESSAGE_MAX:,} characters or fewer.'
    return (title, category, message), None


def _save_announcement_image(image):
    """Validate and save an uploaded image. Returns the new filename, or None if no image.
    Raises ValueError when the file is not a real JPG/PNG or is too big."""
    if not image or not image.filename:
        return None

    extension = _validate_image(image, ANNOUNCEMENT_IMAGE_EXTENSIONS, ('JPEG', 'PNG'),
                                'Please upload a JPG or PNG image.')
    filename = f"{uuid.uuid4().hex}.{extension}"

    os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
    image.save(os.path.join(app.config['UPLOAD_FOLDER'], filename))
    return filename


def _delete_announcement_image(filename):
    if not filename:
        return
    path = os.path.join(app.config['UPLOAD_FOLDER'], os.path.basename(filename))
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError as e:
        print("Could not remove announcement image:", e)


@app.route('/make_announcement', methods=['GET', 'POST'])
@role_required('blood_bank_staff')
def make_announcement():
    if request.method == 'POST':
        cleaned, error = _clean_announcement_form(request.form)
        if error:
            flash(error, 'error')
            return redirect(url_for('make_announcement'))
        title, category, message = cleaned

        try:
            image_filename = _save_announcement_image(request.files.get('announcement_image'))
        except ValueError as exc:
            flash(str(exc), 'error')
            return redirect(url_for('make_announcement'))

        staff_name = session.get('user_name') or 'Staff member'

        conn = get_db_connection()
        try:
            conn.execute(
                """
                INSERT INTO announcements
                    (title, category, message, image_filename, status, created_at)
                VALUES (?, ?, ?, ?, 'Published', ?)
                """,
                (title, category, message, image_filename, _now())
            )
            conn.commit()
        except Exception:
            conn.rollback()
            _delete_announcement_image(image_filename)
            flash('Unable to publish the announcement. Please try again.', 'error')
            return redirect(url_for('make_announcement'))
        finally:
            conn.close()

        flash('Announcement published successfully!', 'success')

        for role in ('donor', 'admin'):
            create_notification(
                "New Announcement Posted",
                f"{staff_name} posted a new announcement: '{title}'",
                target_role=role
            )

        return redirect(url_for('make_announcement'))

    # GET: form + list of all announcements
    conn = get_db_connection()
    try:
        announcements = conn.execute("""
            SELECT announcement_id AS id, title, category, message,
                   image_filename, status, created_at
            FROM announcements
            ORDER BY announcement_id DESC
        """).fetchall()
    finally:
        conn.close()

    return render_template(
        'blood_bank_staff/make_announcement.html',
        announcements=announcements
    )


@app.route('/edit_announcement/<int:announcement_id>', methods=['GET', 'POST'])
@role_required('blood_bank_staff')
def edit_announcement(announcement_id):
    conn = get_db_connection()
    try:
        announcement = conn.execute("""
            SELECT announcement_id AS id, title, category, message, image_filename
            FROM announcements
            WHERE announcement_id = ?
        """, (announcement_id,)).fetchone()
    finally:
        conn.close()

    if not announcement:
        flash('Announcement not found.', 'error')
        return redirect(url_for('make_announcement'))

    if request.method == 'POST':
        cleaned, error = _clean_announcement_form(request.form)
        if error:
            flash(error, 'error')
            return redirect(url_for('edit_announcement', announcement_id=announcement_id))
        title, category, message = cleaned

        try:
            new_image = _save_announcement_image(request.files.get('announcement_image'))
        except ValueError as exc:
            flash(str(exc), 'error')
            return redirect(url_for('edit_announcement', announcement_id=announcement_id))

        final_image = new_image or announcement['image_filename']

        conn = get_db_connection()
        try:
            conn.execute("""
                UPDATE announcements
                SET title = ?, category = ?, message = ?, image_filename = ?
                WHERE announcement_id = ?
            """, (title, category, message, final_image, announcement_id))
            conn.commit()
        except Exception:
            conn.rollback()
            _delete_announcement_image(new_image)
            flash('Unable to update the announcement. Please try again.', 'error')
            return redirect(url_for('edit_announcement', announcement_id=announcement_id))
        finally:
            conn.close()

        # Remove the replaced image only after the update succeeded
        if new_image:
            _delete_announcement_image(announcement['image_filename'])

        flash('Announcement updated successfully!', 'success')
        return redirect(url_for('make_announcement'))

    return render_template(
        'blood_bank_staff/edit_announcement.html',
        announcement=announcement
    )

@app.route("/donor_dashboard", methods=['GET', 'POST'])
@role_required('donor')
def donor_dashboard():
    conn = get_db_connection()
    try:
        row = conn.execute('''
            SELECT d.donor_name
              FROM donors d
              JOIN users u ON d.user_id = u.id
             WHERE u.email = ?
        ''', (session.get('user_email'),)).fetchone()
    finally:
        conn.close()

    donor_registered = row is not None
    donor_name = (row['donor_name'] or '').strip() if row else ''

    return render_template(
        "donor/donor_dashboard.html",
        donor_registered=donor_registered,
        donor_name=donor_name or 'Donor'      # falls back to "Donor"
    )

import re
from datetime import date, datetime

NAME_RE = re.compile(r"^[^\W\d_]+(?: [^\W\d_]+)*$")    # letters and single spaces only
IC_RE = re.compile(r"^\d{6}-\d{2}-\d{4}$")              # xxxxxx-xx-xxxx
# Donors may not know their blood type yet. (BLOOD_TYPES, the ordered list used by
# the stock pages and reports, is defined above and must not be overwritten here.)
DONOR_BLOOD_TYPES = set(BLOOD_TYPES) | {'Unknown'}
MIN_DONOR_AGE = 17
NAME_MAX, ADDRESS_MIN, ADDRESS_MAX = 100, 5, 255


def _phone_digits(value):
    return re.sub(r"\D", "", value or "")


def _valid_phone(value):
    digits = value.replace("-", "").replace(" ", "")
    if digits.startswith("+"):
        digits = digits[1:]
    return digits.isdigit() and 9 <= len(digits) <= 12


def _phone_taken(conn, phone, user_id):
    """True when another account already uses this phone number."""
    return conn.execute(
        "SELECT 1 FROM users WHERE phone_number = ? AND id != ?", (phone, user_id)
    ).fetchone() is not None


def validate_donor_form(form, require_ic=True):
    """Returns (clean_data, errors). errors is a list of messages."""
    data = {k: (form.get(k) or '').strip() for k in
            ['name', 'ic', 'dob', 'gender', 'blood_type',
             'phone', 'emergency_contact', 'address']}
    errors = []

    # 1. no empty fields
    required = ['name', 'dob', 'gender', 'blood_type', 'phone', 'emergency_contact', 'address']
    if require_ic:
        required.append('ic')
    if any(not data[k] for k in required):
        errors.append("Please fill in all fields.")
        return data, errors          # stop here; other checks need values

    # 2. name: letters and spaces only
    if not NAME_RE.match(data['name']):
        errors.append("Name cannot contain numbers or symbols.")
    elif len(data['name']) > NAME_MAX:
        errors.append(f"Name must be {NAME_MAX} characters or fewer.")

    # 3. IC format
    if require_ic and not IC_RE.match(data['ic']):
        errors.append("IC number must be in the format xxxxxx-xx-xxxx.")

    # 4. date of birth
    dob = None
    try:
        dob = datetime.strptime(data['dob'], "%Y-%m-%d").date()
    except ValueError:
        errors.append("Please enter a valid date of birth.")
    if dob:
        today = date.today()
        age = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
        if dob > today:
            errors.append("Date of birth cannot be in the future.")
        elif dob.year < 1900:
            errors.append("Please enter a valid date of birth.")
        elif require_ic and age < MIN_DONOR_AGE:
            errors.append(f"You must be at least {MIN_DONOR_AGE} years old to register as a donor.")
        # A Malaysian IC starts with the birth date (YYMMDD)
        elif require_ic and IC_RE.match(data['ic']) and data['ic'][:6] != dob.strftime("%y%m%d"):
            errors.append("Date of birth does not match the IC number.")

    # 5. dropdowns
    if data['gender'] not in ('Male', 'Female'):
        errors.append("Please select a valid gender.")
    if data['blood_type'] not in DONOR_BLOOD_TYPES:
        errors.append("Please select a valid blood type.")

    # 6. phone numbers
    if not _valid_phone(data['phone']):
        errors.append("Please enter a valid phone number.")
    if not _valid_phone(data['emergency_contact']):
        errors.append("Please enter a valid emergency contact number.")
    elif _phone_digits(data['emergency_contact']) == _phone_digits(data['phone']):
        errors.append("Emergency contact must be different from your own phone number.")

    # 7. address
    if not ADDRESS_MIN <= len(data['address']) <= ADDRESS_MAX:
        errors.append(f"Address must be between {ADDRESS_MIN} and {ADDRESS_MAX} characters.")

    return data, errors

@app.route("/registration", methods=['GET', 'POST'])
@role_required('donor')
def registration():
    if get_donor_by_email(session.get('user_email')):
        flash("You are already registered as a donor.", "success")
        return redirect(url_for('donor_dashboard'))

    if request.method == 'POST':
        data, errors = validate_donor_form(request.form)
        if errors:
            for e in errors:
                flash(e, "error")
            return render_template("donor/registration.html", form=request.form)

        name, ic, dob = data['name'], data['ic'], data['dob']
        gender, blood_type = data['gender'], data['blood_type']
        phone, emergency_contact = data['phone'], data['emergency_contact']
        address = data['address']

        user_email = session.get('user_email')
        conn = get_db_connection()
        user = conn.execute("SELECT id FROM users WHERE email = ?", (user_email,)).fetchone()

        if not user:
            conn.close()
            flash("User session not found. Please log in again.", "error")
            return redirect(url_for('login'))

        user_id = user['id']

        if _phone_taken(conn, phone, user_id):
            conn.close()
            flash("This phone number is already registered to another account.", "error")
            return render_template("donor/registration.html", form=request.form)

        try:
            conn.execute('''
                INSERT INTO donors (user_id, donor_name, ic, blood_type, dob, address, gender, emergency_contact, weight, height)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0.0, 0.0)
            ''', (user_id, name, ic, blood_type, dob, address, gender, emergency_contact))

            conn.execute('''
                UPDATE users SET full_name = ?, phone_number = ? WHERE id = ?
            ''', (name, phone, user_id))

            conn.commit()
            conn.close()
            session['user_name'] = name
            flash("Donor registration successful!", "success")
            return redirect(url_for('donor_dashboard'))

        except sqlite3.IntegrityError as e:
            conn.close()
            print("Registration IntegrityError:", e)
            if "donors.ic" in str(e):
                flash("This IC number is already registered to another account.", "error")
            else:
                flash("Registration failed. Please check your details and try again.", "error")
            return render_template("donor/registration.html", form=request.form)

    return render_template("donor/registration.html")

@app.route("/manage_profile", methods=['GET', 'POST'])
@role_required('donor')
def manage_profile():
    user_email = session.get('user_email')
    conn = get_db_connection()

    user = conn.execute("SELECT id FROM users WHERE email = ?", (user_email,)).fetchone()
    if not user:
        conn.close()
        return redirect(url_for('login'))

    user_id = user['id']

    donor = conn.execute('''
        SELECT d.*, u.full_name, u.phone_number
        FROM donors d
        JOIN users u ON d.user_id = u.id
        WHERE d.user_id = ?
    ''', (user_id,)).fetchone()

    user_info = conn.execute("SELECT full_name, phone_number FROM users WHERE id = ?", (user_id,)).fetchone()

    if request.method == 'POST':
        # IC is only required (and only editable) when the donor isn't registered yet
        data, errors = validate_donor_form(request.form, require_ic=donor is None)

        if errors:
            conn.close()
            for e in errors:
                flash(e, "error")
            # re-show what the user typed instead of the saved values
            donor_view = dict(donor) if donor else None
            if donor_view:
                donor_view.update({
                    'dob': data['dob'], 'gender': data['gender'],
                    'blood_type': data['blood_type'],
                    'address': data['address'],
                    'emergency_contact': data['emergency_contact'],
                    'full_name': data['name'], 'phone_number': data['phone'],
                })
            user_view = {'full_name': data['name'], 'phone_number': data['phone']}
            return render_template("donor/manage_profile.html", donor=donor_view, user=user_view)

        name, dob, gender = data['name'], data['dob'], data['gender']
        blood_type, phone = data['blood_type'], data['phone']
        emergency_contact, address = data['emergency_contact'], data['address']

        if _phone_taken(conn, phone, user_id):
            conn.close()
            flash("This phone number is already registered to another account.", "error")
            return redirect(url_for('manage_profile'))

        if donor:
            conn.execute('''
                UPDATE donors
                SET donor_name = ?, blood_type = ?, dob = ?, address = ?, gender = ?, emergency_contact = ?
                WHERE user_id = ?
            ''', (name, blood_type, dob, address, gender, emergency_contact, user_id))
            flash("Profile updated successfully!", "success")
        else:
            ic = data['ic']
            try:
                conn.execute('''
                    INSERT INTO donors (user_id, donor_name, ic, blood_type, dob, address, gender, emergency_contact, weight, height)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0.0, 0.0)
                ''', (user_id, name, ic, blood_type, dob, address, gender, emergency_contact))
                flash("Registration completed successfully!", "success")
            except sqlite3.IntegrityError:
                flash("This IC number is already registered to another account.", "error")
                conn.close()
                return redirect(url_for('manage_profile'))

        conn.execute('''
            UPDATE users SET full_name = ?, phone_number = ? WHERE id = ?
        ''', (name, phone, user_id))

        conn.commit()
        conn.close()
        session['user_name'] = name
        return redirect(url_for('manage_profile'))

    conn.close()
    # Empty columns would otherwise show the word "None" in the form
    blank = lambda row: {k: ('' if row[k] is None else row[k]) for k in row.keys()} if row else None
    return render_template("donor/manage_profile.html", donor=blank(donor), user=blank(user_info))



@app.route("/admin_dashboard")
@role_required('admin')
def admin_dashboard():
    _refresh_stock_alerts()
    return render_template("admin/admin_dashboard.html")

@app.route('/manage_users/<int:user_id>/view')
@role_required('admin', api=True)
def view_user(user_id):
    details = get_user_details(user_id)
    if details is None:
        return jsonify(ok=False, error="User not found."), 404
    return jsonify(ok=True, user=details)

@app.route("/index")
def logout():
    session.clear()
    return redirect(url_for('index'))


def _clean_event_form(form, is_new):
    """Read and validate the event form. Returns (data_tuple, error_message)."""
    title = (form.get('title') or '').strip()
    ev_date = (form.get('date') or '').strip()
    start = (form.get('start') or '').strip()
    end = (form.get('end') or '').strip()
    place = (form.get('place') or '').strip()
    address = (form.get('address') or '').strip()
    notes = (form.get('notes') or '').strip()

    if not (title and ev_date and start and end and place and address):
        return None, "Please fill in all the required fields."

    if len(title) > 120 or len(place) > 120 or len(address) > 200 or len(notes) > 500:
        return None, "One of the fields is too long."

    try:
        parsed_date = datetime.strptime(ev_date, "%Y-%m-%d").date()
        t_start = datetime.strptime(start, "%H:%M")
        t_end = datetime.strptime(end, "%H:%M")
    except ValueError:
        return None, "Invalid date or time."

    if t_end <= t_start:
        return None, "End time must be after the start time."

    if is_new and parsed_date < date.today():
        return None, "New events cannot be set in the past."

    return (title, ev_date, start, end, place, address, notes), None

from werkzeug.exceptions import RequestEntityTooLarge

ALLOWED_IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}
MAX_IMAGE_SIZE = 5 * 1024 * 1024
app.config["MAX_CONTENT_LENGTH"] = MAX_IMAGE_SIZE + 512 * 1024  # headroom for form fields


MAX_IMAGE_PIXELS_PER_SIDE = 8000

try:
    from PIL import Image as _PILImage
except ImportError:          # Pillow is optional; the byte check below still runs
    _PILImage = None


@app.errorhandler(RequestEntityTooLarge)
def handle_too_large(e):
    flash("Image size must not exceed 5 MB.", "error")
    # Send the user back to the page they were on (events or announcements)
    return redirect(request.path if request.path.startswith('/') else url_for('index'))


def _looks_like_image(header: bytes) -> bool:
    return (
        header.startswith(b"\xff\xd8\xff")                          # JPEG
        or header.startswith(b"\x89PNG\r\n\x1a\n")                  # PNG
        or (header[:4] == b"RIFF" and header[8:12] == b"WEBP")      # WebP
    )


def _validate_image(file, allowed_extensions, allowed_formats, type_message):
    """Check extension, size and the real file content. Returns the extension."""
    # Don't rely on secure_filename for the extension (it drops non-ASCII names)
    extension = Path(file.filename).suffix.lower().lstrip(".")
    if extension not in allowed_extensions:
        raise ValueError(type_message)

    file.stream.seek(0, os.SEEK_END)
    size = file.stream.tell()
    file.stream.seek(0)

    if size == 0:
        raise ValueError("The selected image is empty.")
    if size > MAX_IMAGE_SIZE:
        raise ValueError("Image size must not exceed 5 MB.")

    header = file.stream.read(12)
    file.stream.seek(0)
    if not _looks_like_image(header):
        raise ValueError("The selected file is not a valid image.")

    if _PILImage is not None:
        try:
            with _PILImage.open(file.stream) as img:
                fmt = img.format
                width, height = img.size
                img.verify()
        except Exception:
            raise ValueError("The selected file is not a valid image.")
        finally:
            file.stream.seek(0)
        if fmt not in allowed_formats:
            raise ValueError(type_message)
        if width > MAX_IMAGE_PIXELS_PER_SIDE or height > MAX_IMAGE_PIXELS_PER_SIDE:
            raise ValueError(f"Image must be at most {MAX_IMAGE_PIXELS_PER_SIDE} x "
                             f"{MAX_IMAGE_PIXELS_PER_SIDE} pixels.")
    return extension


def _event_image_path(filename):
    return Path(current_app.static_folder) / "uploads" / "events" / os.path.basename(filename)


def _delete_event_image(filename):
    if not filename:
        return
    try:
        path = _event_image_path(filename)
        if path.exists():
            path.unlink()
    except OSError as e:
        print("Could not remove event image:", e)


def save_event_image(file):
    """Save a validated event image and return its filename (or None)."""
    if not file or not file.filename:
        return None

    extension = _validate_image(file, ALLOWED_IMAGE_EXTENSIONS, ('JPEG', 'PNG', 'WEBP'),
                                "Only JPG, JPEG, PNG, and WebP images are allowed.")

    filename = f"{uuid.uuid4().hex}.{extension}"
    upload_folder = Path(current_app.static_folder) / "uploads" / "events"
    upload_folder.mkdir(parents=True, exist_ok=True)
    file.save(upload_folder / filename)

    return filename

def _event_row(event_id):
    conn = get_db_connection()
    try:
        return conn.execute("SELECT * FROM events WHERE event_id = ?", (event_id,)).fetchone()
    finally:
        conn.close()


@app.route('/manage_events', methods=['GET', 'POST'])
@role_required('admin')
def manage_events():

    if request.method == 'POST':
        action = request.form.get('action')
        event_id = request.form.get('event_id', type=int)

        if action == 'delete':
            old = _event_row(event_id) if event_id else None
            booked_users = []
            if old:
                conn = get_db_connection()
                try:
                    booked_users = [r['user_id'] for r in conn.execute("""
                        SELECT DISTINCT d.user_id FROM appointments a
                        JOIN donors d ON d.donor_id = a.donor_id
                        WHERE a.event_id = ? AND a.status = 'Booked'""", (event_id,))]
                finally:
                    conn.close()

            if old and delete_event(event_id):
                _delete_event_image(old['image'])
                for uid in booked_users:
                    create_notification(
                        "Event Cancelled",
                        f"The donation event '{old['title']}' on {old['event_date']} was cancelled, "
                        "so your appointment was cancelled too. Please book another slot.",
                        specific_user_id=uid
                    )
                flash("Event deleted.", "success")
            else:
                flash("Event not found.", "error")

        elif action in ('add', 'edit'):
            data, error = _clean_event_form(
                request.form,
                is_new=(action == 'add')
            )

            if error:
                flash(error, "error")
                return redirect(url_for('manage_events'))

            image_file = request.files.get('image')

            try:
                image_filename = save_event_image(image_file)
            except ValueError as exc:
                flash(str(exc), "error")
                return redirect(url_for('manage_events'))

            if action == 'add':
                add_event(*data, image=image_filename)
                flash("Event added.", "success")
                create_notification(
                    "New Blood Donation Event",
                    "A new donation event has been scheduled. Check the Appointment page to book a slot.",
                    target_role='donor'
                )


            elif event_id:
                old = _event_row(event_id)

                try:
                    updated = update_event(event_id, *data, image=image_filename)
                except ValueError as exc:
                    _delete_event_image(image_filename)      # don't leave an orphan upload
                    flash(str(exc), "error")
                    return redirect(url_for('manage_events'))

                if updated and image_filename and old and old['image'] != image_filename:
                    _delete_event_image(old['image'])     # replaced image
                elif not updated:
                    _delete_event_image(image_filename)

                flash("Event updated." if updated else "Event not found.",
                      "success" if updated else "error")

            else:

                flash("Event not found.", "error")

        return redirect(url_for('manage_events'))

    return render_template(
        "admin/manage_events.html",
        events=get_all_events()
    )

# ------------------------------------------------------------
# TNG phone number (Malaysian mobile). Stored as digits: 0123456789
# Accepts 012-345 6789, 0123456789, +6012 345 6789, 60123456789 ...
# ------------------------------------------------------------
def normalize_my_phone(raw):
    digits = re.sub(r"[\s\-()]", "", (raw or "").strip())
    if digits.startswith("+"):
        digits = digits[1:]
    if digits.startswith("60"):
        digits = "0" + digits[2:]
    return digits if re.fullmatch(r"01\d{8,9}", digits) else None


def format_my_phone(digits):
    digits = digits or ""
    if len(digits) == 10:
        return "%s-%s %s" % (digits[:3], digits[3:6], digits[6:])
    if len(digits) == 11:
        return "%s-%s %s" % (digits[:3], digits[3:7], digits[7:])
    return digits

def _rw_error(message, code=400):
    return jsonify(ok=False, error=message), code


def _rw_admin_denied():
    """An error response when the caller is not the admin, else None."""
    if session.get('role') != 'admin':
        return _rw_error("Your session has expired. Please log in again.", 403)
    return None


def _now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


# ------------------------------------------------------------
# Admin: validate the add / edit form
# ------------------------------------------------------------
REWARD_STATUSES = ("Active", "Inactive")


def _read_reward_form(conn, reward_id=None):
    f = request.form
    name = ' '.join((f.get("name") or "").split())
    description = ' '.join((f.get("description") or "").split())
    points_raw = (f.get("points_cost") or "").strip()
    stock_raw = (f.get("stock") or "").strip()
    status = (f.get("status") or "Active").strip()
    needs_phone = 1 if f.get("needs_phone") in ("1", "on", "true") else 0

    if not name:
        return None, "Reward name is required."
    if len(name) < 2:
        return None, "Reward name must be at least 2 characters."
    if len(name) > 80:
        return None, "Reward name must be 80 characters or fewer."
    if len(description) > 200:
        return None, "Description must be 200 characters or fewer."

    if not points_raw:
        return None, "Points cost is required."
    try:
        points = int(points_raw)
    except ValueError:
        return None, "Points cost must be a whole number."
    if not 1 <= points <= 100000:
        return None, "Points cost must be between 1 and 100,000."

    stock = None                      # blank = unlimited
    if stock_raw != "":
        try:
            stock = int(stock_raw)
        except ValueError:
            return None, "Stock must be a whole number (leave it blank for unlimited)."
        if not 0 <= stock <= 100000:
            return None, "Stock must be between 0 and 100,000."

    if status not in REWARD_STATUSES:
        return None, "Invalid status."

    duplicate = conn.execute(
        "SELECT 1 FROM rewards WHERE LOWER(name) = LOWER(?) AND id != ?",
        (name, reward_id or 0)).fetchone()
    if duplicate:
        return None, "A reward with this name already exists."

    return dict(name=name, description=description or None,
                points=points, stock=stock, status=status,
                needs_phone=needs_phone), None


@app.route('/add_rewards')
@role_required('admin')
def add_rewards():
    if session.get('role') != 'admin':
        return redirect(url_for('login', next='add_rewards'))

    conn = get_db_connection()
    try:
        reward_rows = conn.execute("""
            SELECT r.id, r.name, r.desc, r.points, r.stock,
                   r.status, r.created_at, r.needs_phone,
                   (SELECT COUNT(*) FROM reward_claims c
                     WHERE c.reward_id = r.id) AS claimed
              FROM rewards r
             ORDER BY r.id DESC
        """).fetchall()

        claim_rows = conn.execute("""
            SELECT c.created_at AS claimed_at, c.reward AS reward_name, c.points AS points_spent, c.phone,
                   COALESCE(d.donor_name, u.full_name, u.email, 'Unknown donor') AS donor,
                   u.email AS email
              FROM reward_claims c
              LEFT JOIN users  u ON u.id = c.user_id
              LEFT JOIN donors d ON d.user_id = u.id
             ORDER BY c.id DESC
             LIMIT 100
        """).fetchall()

        total_claims = conn.execute("SELECT COUNT(*) FROM reward_claims").fetchone()[0]
    finally:
        conn.close()

    rewards_list = [{
        "id": r["id"],
        "name": r["name"],
        "description": r["desc"] or "",
        "points": r["points"],
        "stock": r["stock"],
        "status": r["status"],
        "needs_phone": bool(r["needs_phone"]),
        "claimed": r["claimed"],
        "date": (r["created_at"] or "")[:10] or "-",
    } for r in reward_rows]

    claims = [{
        "date": (c["claimed_at"] or "")[:16],
        "reward": c["reward_name"],
        "points": c["points_spent"],
        "donor": c["donor"],
        "email": c["email"] or "",
        "phone": c["phone"] or "",
    } for c in claim_rows]

    return render_template(
        'admin/add_rewards.html',
        rewards=rewards_list,
        claims=claims,
        total_claims=total_claims,
        active_count=sum(1 for r in rewards_list if r["status"] == "Active"),
        inactive_count=sum(1 for r in rewards_list if r["status"] != "Active"),
    )


@app.route('/add_rewards/add', methods=['POST'])
def add_reward():
    if session.get('role') != 'admin':
        return redirect(url_for('login', next='add_rewards'))

    created = False
    conn = get_db_connection()
    try:
        data, error = _read_reward_form(conn)
        if error:
            flash(error, "error")
            return redirect(url_for('add_rewards'))

        conn.execute("""
            INSERT INTO rewards (name, desc, points, stock, status, needs_phone, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (data['name'], data['description'], data['points'], data['stock'],
              data['status'], data['needs_phone'], _now()))
        conn.commit()
        created = True
        flash(f"Reward '{data['name']}' added successfully!", "success")
    except sqlite3.Error as e:
        print("Add reward failed:", e)
        flash("Could not add the reward. Please try again.", "error")
    finally:
        conn.close()

    if created and data['status'] == 'Active':
        create_notification(
            "New Reward Available",
            f"A new reward is available: {data['name']} ({data['points']} points).",
            target_role='donor'
        )

    return redirect(url_for('add_rewards'))


@app.route('/add_rewards/<int:reward_id>/edit', methods=['POST'])
def edit_reward(reward_id):
    if session.get('role') != 'admin':
        return redirect(url_for('login', next='add_rewards'))

    conn = get_db_connection()
    try:
        if not conn.execute("SELECT 1 FROM rewards WHERE id = ?", (reward_id,)).fetchone():
            flash("Reward not found.", "error")
            return redirect(url_for('add_rewards'))

        data, error = _read_reward_form(conn, reward_id=reward_id)
        if error:
            flash(error, "error")
            return redirect(url_for('add_rewards'))

        conn.execute("""
            UPDATE rewards
            SET name = ?, desc = ?, points = ?, stock = ?, status = ?, needs_phone = ?
            WHERE id = ?
        """, (data['name'], data['description'], data['points'], data['stock'],
              data['status'], data['needs_phone'], reward_id))
        conn.commit()
        flash(f"Reward '{data['name']}' updated successfully!", "success")
    except sqlite3.Error as e:
        print("Edit reward failed:", e)
        flash("Could not update the reward. Please try again.", "error")
    finally:
        conn.close()

    return redirect(url_for('add_rewards'))


@app.route('/add_rewards/<int:reward_id>/delete', methods=['POST'])
def delete_reward(reward_id):
    if session.get('role') != 'admin':
        return redirect(url_for('login', next='add_rewards'))

    conn = get_db_connection()
    try:
        reward = conn.execute("SELECT * FROM rewards WHERE id = ?", (reward_id,)).fetchone()

        if reward:
            # Claims keep the reward's name and points, so history survives the delete
            conn.execute("UPDATE reward_claims SET reward_id = NULL WHERE reward_id = ?", (reward_id,))
            conn.execute("DELETE FROM rewards WHERE id = ?", (reward_id,))
            conn.commit()
            flash(f"Reward '{reward['name']}' deleted successfully.", "success")
        else:
            flash("Reward not found.", "error")
    finally:
        conn.close()
    return redirect(url_for('add_rewards'))

POINTS_PER_DONATION = 100

def _donor_points(conn, donor_id):
    """(donations, points_claimed, balance). A donor with no row has nothing."""
    if not donor_id:
        return 0, 0, 0
    donations = conn.execute(
        "SELECT COUNT(*) FROM donations WHERE donor_id = ?", (donor_id,)).fetchone()[0]
    # reward_claims.user_id holds users.id (see seed_users.py and the foreign key)
    spent = conn.execute(
        """SELECT COALESCE(SUM(c.points), 0) FROM reward_claims c
             JOIN donors d ON d.user_id = c.user_id
            WHERE d.donor_id = ?""",
        (donor_id,)).fetchone()[0]
    return donations, spent, (donations * POINTS_PER_DONATION) - spent


def claim_reward(donor_id, reward_id, phone_raw=None):
    """Returns (True, message) or (False, reason). Every rule is re-checked
    here inside one locked transaction, so a tampered form, a double click or
    two donors racing for the last item cannot overspend points or stock."""
    if not donor_id:
        return False, "Please complete your donor registration before claiming rewards."
    if not reward_id:
        return False, "Please choose a reward."

    conn = get_db_connection()

    try:
        conn.execute("BEGIN IMMEDIATE")

        # Fixed: reward_id -> id
        reward = conn.execute(
            "SELECT * FROM rewards WHERE id = ? AND status = 'Active'",
            (reward_id,)).fetchone()
        if not reward:
            return False, "That reward is no longer available."
        if reward["stock"] is not None and reward["stock"] <= 0:
            return False, "Sorry, this reward is out of stock."

        phone = None
        if reward["needs_phone"]:
            phone = normalize_my_phone(phone_raw)
            if not phone:
                return False, ("Please enter a valid Malaysian mobile number for your TNG "
                               "eWallet (for example 012-345 6789).")

        _, _, balance = _donor_points(conn, donor_id)
        if balance < reward["points"]:
            return False, "You do not have enough points for this reward."

        owner = conn.execute("SELECT user_id FROM donors WHERE donor_id = ?",
                             (donor_id,)).fetchone()
        if not owner:
            return False, "Please complete your donor registration before claiming rewards."

        conn.execute("""
            INSERT INTO reward_claims
                (reward_id, user_id, reward, points, created_at, phone)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (reward["id"], owner["user_id"], reward["name"],
              reward["points"], _now(), phone))

        if reward["stock"] is not None:
            # Fixed: reward_id -> id
            conn.execute("UPDATE rewards SET stock = stock - 1 WHERE id = ?",
                         (reward["id"],))
        conn.commit()
        message = 'You claimed "%s" for %d points.' % (reward["name"], reward["points"])
        if phone:
            message += " The admin will transfer it to your TNG number %s." % format_my_phone(phone)
        admin_note = 'A donor claimed "%s" (%d points).' % (reward["name"], reward["points"])
        if phone:
            admin_note += " Send it to TNG number %s." % format_my_phone(phone)
        create_notification("Reward Claimed", admin_note, target_role='admin')
        return True, message

    except sqlite3.Error as e:
        print("Claim failed:", e)
        return False, "Could not claim this reward. Please try again."
    finally:
        if conn.in_transaction:
            conn.rollback()
        conn.close()


@app.route('/rewards', methods=['GET', 'POST'])
@role_required('donor')
def rewards():
    donor = get_donor_by_email(session.get('user_email'))
    donor_id = donor['donor_id'] if donor else None

    if request.method == 'POST':
        ok, message = claim_reward(donor_id, request.form.get('reward_id', type=int),
                                   request.form.get('phone'))
        flash(message, "success" if ok else "error")
        return redirect(url_for('rewards'))

    conn = get_db_connection()
    try:
        donations, points_claimed, balance = _donor_points(conn, donor_id)

        # Using SQL aliases so dictionary keys match Python expectations
        reward_rows = conn.execute("""
            SELECT id AS reward_id, name, desc AS description, points AS points_cost, stock, needs_phone
              FROM rewards WHERE status = 'Active'
             ORDER BY points ASC, id ASC
        """).fetchall()

        history = []
        if donor_id:
            for d in conn.execute(
                    "SELECT collection_date, blood_group FROM donations WHERE donor_id = ?",
                    (donor_id,)):
                history.append({
                    "when": str(d["collection_date"] or "")[:19],
                    "activity": "Blood donation (%s)" % d["blood_group"],
                    "points": POINTS_PER_DONATION,
                })
            # Using SQL aliases for reward_claims history query
            for c in conn.execute(
                    "SELECT created_at AS claimed_at, reward AS reward_name, points AS points_spent, phone "
                    "FROM reward_claims WHERE user_id = (SELECT user_id FROM donors WHERE donor_id = ?)",
                    (donor_id,)):
                history.append({
                    "when": str(c["claimed_at"] or "")[:19],
                    "activity": "Claimed: %s%s" % (
                        c["reward_name"],
                        " (TNG %s)" % format_my_phone(c["phone"]) if c["phone"] else ""),
                    "points": -c["points_spent"],
                })
        history.sort(key=lambda h: h["when"], reverse=True)
        for h in history:
            h["date"] = h["when"][:10]
    finally:
        conn.close()

    # pre-fill the TNG box with the phone number from the donor's profile
    prefill = ""
    if donor_id:
        pconn = get_db_connection()
        try:
            row = pconn.execute(
                "SELECT phone_number FROM users WHERE email = ?",
                ((session.get('user_email') or '').lower(),)).fetchone()
        finally:
            pconn.close()
        raw = row["phone_number"] if row else ""
        prefill = format_my_phone(normalize_my_phone(raw)) or (raw or "")

    cards = []
    for r in reward_rows:
        cost = r["points_cost"]
        out_of_stock = r["stock"] is not None and r["stock"] <= 0
        cards.append({
            "id": r["reward_id"],
            "name": r["name"],
            "description": r["description"] or "",
            "cost": cost,
            "stock": r["stock"],
            "needs_phone": bool(r["needs_phone"]),
            "out_of_stock": out_of_stock,
            "can_claim": balance >= cost and not out_of_stock,
            "needed": max(cost - balance, 0),
            "percent": min(100, int(max(balance, 0) * 100 / cost)) if cost > 0 else 100,
        })

    return render_template(
        "donor/rewards.html",
        points=balance,
        total_donations=donations,
        points_claimed=points_claimed,
        phone_prefill=prefill,
        points_per_donation=POINTS_PER_DONATION,
        rewards=cards,
        history=history[:100],
    )
# ---------------------------------------------------------------
# DONOR BOOK APPOINTMENT
#

def _logged_in_donor():
    """
    Returns (donor, redirect_response).
    donor is None when the user is not a logged-in, registered donor,
    and redirect_response then says where to send them.
    """
    if session.get('role') != 'donor':
        if session.get('role'):
            return None, redirect(url_for(_dashboard_for(session.get('role'))))
        return None, redirect(url_for('login', next='make_appointment'))

    donor = get_donor_by_email(session.get('user_email'))
    if not donor:
        flash("Please complete your donor registration before booking an appointment.", "error")
        return None, redirect(url_for('registration'))

    return donor, None


@app.route('/make_appointment', methods=['GET'])
def make_appointment():
    donor, response = _logged_in_donor()
    if response:
        return response

    return render_template(
        "donor/make_appointment.html",
        events=get_bookable_events(donor['donor_id']),
        my_appointments=get_donor_upcoming_appointments(donor['donor_id'])
    )

@app.route('/book_appointment', methods=['POST'])
def book_appointment():
    donor, response = _logged_in_donor()
    if response:
        return response

    event_id = request.form.get('event_id', type=int)
    appointment_date = (request.form.get('appointment_date') or '').strip()
    appt_time = (request.form.get('appointment_time') or '').strip()
    notes = (request.form.get('notes') or '').strip()[:300]

    if not event_id or not appointment_date or not appt_time:
        flash("Please select an event, date, and time slot.", "error")
    else:
        ok, message = create_appointment(donor['donor_id'], event_id, appointment_date, appt_time, notes)
        flash(message, "success" if ok else "error")

        if ok:
            user = get_user_by_email(session.get('user_email'))
            if user:
                create_notification(
                    "Appointment Confirmed",
                    f"Your appointment on {appointment_date} at {appt_time} is booked.",
                    specific_user_id=user['id']
                )

            create_notification(
                "New Appointment Booked",
                f"A donor booked an appointment on {appointment_date} at {appt_time}.",
                target_role='blood_bank_staff'
            )

    return redirect(url_for('make_appointment'))


@app.route('/cancel_appointment', methods=['POST'])
def cancel_appointment():
    donor, response = _logged_in_donor()
    if response:
        return response

    appointment_id = request.form.get('appointment_id', type=int)

    if appointment_id and cancel_donor_appointment(appointment_id, donor['donor_id']):
        flash("Appointment cancelled.", "success")

        donor_name = donor['donor_name'] if 'donor_name' in donor.keys() else 'A donor'
        create_notification(
            "Appointment Cancelled",
            f"{donor_name} cancelled their appointment.",
            target_role='blood_bank_staff'
        )
    else:
        flash("Appointment not found.", "error")

    return redirect(url_for('make_appointment'))

# ---------- helpers ----------
def _rep_clause(column, from_date, to_date):
    """(' AND date(col) >= date(?) ...', [params]) for an optional date range."""
    sql, params = "", []
    if from_date:
        sql += f" AND date({column}) >= date(?)"
        params.append(from_date)
    if to_date:
        sql += f" AND date({column}) <= date(?)"
        params.append(to_date)
    return sql, params


def _rep_filters():
    def valid(value):
        value = (value or '').strip()
        try:
            datetime.strptime(value, '%Y-%m-%d')
            return value
        except ValueError:
            return ''

    today = date.today().isoformat()
    # Reports cannot cover days that have not happened yet
    from_date = min(valid(request.args.get('from_date')) or '', today) or ''
    to_date = min(valid(request.args.get('to_date')) or '', today) or ''
    if from_date and to_date and from_date > to_date:
        from_date, to_date = to_date, from_date      # user picked them the wrong way round
    return from_date, to_date


def _month_axis(conn, from_date, to_date):
    """Every month in the period, oldest first, so empty months show as 0
    instead of disappearing. No period: the last 6 months up to this month."""
    def add_months(year, month, n):
        total = year * 12 + (month - 1) + n
        return total // 12, total % 12 + 1

    end = datetime.strptime(to_date, '%Y-%m-%d').date() if to_date else date.today()
    end_ym = (end.year, end.month)

    if from_date:
        start = datetime.strptime(from_date, '%Y-%m-%d').date()
        start_ym = (start.year, start.month)
        # Don't draw years of empty bars before the first donation on record
        first = conn.execute("SELECT MIN(collection_date) FROM donations").fetchone()[0]
        if first:
            first_ym = (int(str(first)[:4]), int(str(first)[5:7]))
            start_ym = min(max(start_ym, first_ym), end_ym)
    else:
        start_ym = add_months(*end_ym, -5)

    months, ym = [], start_ym
    while ym <= end_ym:
        months.append("%04d-%02d" % ym)
        ym = add_months(*ym, 1)
    return months


def _rep_columns(conn, table):
    return {r['name'] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


# ---------- the one place every number is calculated ----------
def collect_report_data(conn, from_date, to_date):
    d_clause, d_params = _rep_clause('collection_date', from_date, to_date)
    r_clause, r_params = _rep_clause('request_date', from_date, to_date)

    # The report describes the period up to its end date (today when no "To" date)
    end_day = to_date or _today()

    # 1. Stock on the shelf at the end of the period
    stock = stock_as_of(conn, end_day)
    stock_units = [stock.get(t, 0) for t in BLOOD_TYPES]

    critical = [t for t in BLOOD_TYPES if _stock_level(stock.get(t, 0)) == 'Critical']
    low = [t for t in BLOOD_TYPES if _stock_level(stock.get(t, 0)) == 'Low']
    below = critical + low

    def level(t):
        return "Critical" if t in critical else ("Low" if t in low else "Sufficient")

    lowest_stock_type = min(below, key=lambda t: stock.get(t, 0)) if below else '-'

    # 2. Low stock alerts raised during the period
    a_clause, a_params = _rep_clause('created_at', from_date, to_date)
    alert_rows = conn.execute(f"""
        SELECT blood_group, level, units, staff_notified, created_at
        FROM stock_alerts WHERE 1=1 {a_clause}
        ORDER BY created_at, alert_id""", a_params).fetchall()
    alerts_by_type = {}
    for a in alert_rows:
        alerts_by_type[a['blood_group']] = alerts_by_type.get(a['blood_group'], 0) + 1
    alert_labels = [t for t in BLOOD_TYPES if t in alerts_by_type]
    alert_counts = [alerts_by_type[t] for t in alert_labels]
    # Ties go to the type with less stock at the end of the period
    most_low_type = (max(alert_labels, key=lambda t: (alerts_by_type[t], -stock.get(t, 0)))
                     if alert_labels else '-')
    alerts_notified = sum(a['staff_notified'] for a in alert_rows)

    # 3. Requests
    req = {r['status']: r['n'] for r in conn.execute(
        f"SELECT status, COUNT(*) AS n FROM blood_requests WHERE 1=1 {r_clause} GROUP BY status",
        r_params).fetchall()}
    req_by_type = conn.execute(f"""
        SELECT blood_group, COUNT(*) AS n, COALESCE(SUM(units_requested), 0) AS units
        FROM blood_requests WHERE 1=1 {r_clause}
        GROUP BY blood_group ORDER BY blood_group
    """, r_params).fetchall()

    # 5. Donations
    total_donations = conn.execute(
        f"SELECT COUNT(*) FROM donations WHERE 1=1 {d_clause}", d_params).fetchone()[0]
    # "This month" = the month the period ends in (only the part inside the period)
    month_start = end_day[:8] + '01'
    if from_date and from_date > month_start:
        month_start = from_date
    donations_this_month = conn.execute("""
        SELECT COUNT(*) FROM donations
        WHERE date(collection_date) BETWEEN date(?) AND date(?)
    """, (month_start, end_day)).fetchone()[0]
    donation_months = _month_axis(conn, from_date, to_date)
    by_month = {r['m']: r['n'] for r in conn.execute(f"""
        SELECT strftime('%Y-%m', collection_date) AS m, COUNT(*) AS n
        FROM donations WHERE 1=1 {d_clause}
        GROUP BY m
    """, d_params).fetchall()}
    type_rows = conn.execute(f"""
        SELECT blood_group, COUNT(*) AS n FROM donations
        WHERE 1=1 {d_clause} GROUP BY blood_group
    """, d_params).fetchall()
    by_type = {r['blood_group']: r['n'] for r in type_rows}
    donation_type_counts = [by_type.get(t, 0) for t in BLOOD_TYPES]
    top_donated_type = max(by_type, key=by_type.get) if by_type else '-'

    # 4. Users: donors registered by the end of the period.
    #    Inactive = an admin deactivated the donor's account
    ucols = _rep_columns(conn, 'users')
    status_expr = "LOWER(TRIM(COALESCE(u.status, '')))" if 'status' in ucols else "''"
    registered_by_end = ("(u.created_at IS NULL OR date(u.created_at) <= date(:end_day))"
                         if 'created_at' in ucols else "1=1")
    total_donors = conn.execute(f"""
        SELECT COUNT(*) FROM donors d JOIN users u ON u.id = d.user_id
        WHERE {registered_by_end}""", {"end_day": end_day}).fetchone()[0]
    inactive_users = conn.execute(f"""
        SELECT COUNT(*) FROM donors d JOIN users u ON u.id = d.user_id
        WHERE {status_expr} = 'inactive' AND {registered_by_end}
    """, {"end_day": end_day}).fetchone()[0]
    active_users = total_donors - inactive_users

    # New registrations needs users.created_at to be filled in at sign-up
    new_registrations = "N/A"
    if 'created_at' in ucols:
        has_dates = conn.execute("""
            SELECT COUNT(*) FROM donors d JOIN users u ON u.id = d.user_id
            WHERE u.created_at IS NOT NULL""").fetchone()[0]
        if has_dates:
            u_clause, u_params = _rep_clause('u.created_at', from_date, to_date)
            new_registrations = conn.execute(f"""
                SELECT COUNT(*) FROM donors d JOIN users u ON u.id = d.user_id
                WHERE u.created_at IS NOT NULL {u_clause}""", u_params).fetchone()[0]

    created_expr = "COALESCE(u.created_at, '-')" if 'created_at' in ucols else "'-'"
    status_show = "COALESCE(NULLIF(TRIM(u.status), ''), 'Active')" if 'status' in ucols else "'Active'"
    donor_list = conn.execute(f"""
        SELECT COALESCE(d.donor_name, u.full_name, '-') AS name, u.email,
               d.blood_type, {status_show} AS status, {created_expr} AS created
        FROM donors d JOIN users u ON u.id = d.user_id
        WHERE {registered_by_end}
        ORDER BY d.donor_id DESC
    """, {"end_day": end_day}).fetchall()

    return dict(
        from_date=from_date, to_date=to_date, today=_today(), end_day=end_day,
        # stock
        total_units=sum(stock_units),
        sufficient_count=len(BLOOD_TYPES) - len(below),
        low_count=len(low), critical_count=len(critical),
        stock_labels=BLOOD_TYPES, stock_units=stock_units,
        # alerts
        alerts_triggered=len(alert_rows), alerts_notified=alerts_notified,
        most_low_type=most_low_type, lowest_stock_type=lowest_stock_type,
        alert_labels=alert_labels, alert_counts=alert_counts,
        # requests
        total_requests=sum(req.values()),
        approved_requests=req.get('Approved', 0),
        rejected_requests=req.get('Rejected', 0),
        pending_requests=req.get('Pending', 0),
        auto_closed_requests=req.get('Auto-Closed', 0),
        # donations
        total_donations=total_donations,
        donations_this_month=donations_this_month,
        top_donated_type=top_donated_type,
        donation_months=donation_months,
        donation_counts=[by_month.get(m, 0) for m in donation_months],
        donation_type_labels=BLOOD_TYPES,
        donation_type_counts=donation_type_counts,
        # users
        total_donors=total_donors, new_registrations=new_registrations,
        active_users=active_users, inactive_users=inactive_users,
        # extra detail rows used only by the PDFs
        _stock_detail=[(t, stock.get(t, 0), level(t)) for t in BLOOD_TYPES],
        _alert_detail=[(str(a['created_at'])[:16], a['blood_group'], a['level'], a['units'],
                        a['staff_notified']) for a in alert_rows],
        _request_detail=[(r['blood_group'], r['n'], r['units']) for r in req_by_type],
        _donation_detail=[(t, by_type.get(t, 0)) for t in BLOOD_TYPES],
        _donor_detail=[(r['name'], r['email'], r['blood_type'], r['status'], r['created'])
                       for r in donor_list],
    )

def _load_report():
    _refresh_stock_alerts()
    from_date, to_date = _rep_filters()
    conn = get_db_connection()
    try:
        return collect_report_data(conn, from_date, to_date)
    finally:
        conn.close()


# ---------- the page ----------
@app.route('/admin_report', methods=['GET', 'POST'])
@role_required('admin')
def admin_report():
    if session.get('role') != 'admin':
        return redirect(url_for('login'))
    return render_template("admin/admin_report.html", **_load_report())


# ---------- PDF builder ----------
def _build_pdf(title, summary, headers, rows, filename, from_date='', to_date=''):
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer)
    styles = getSampleStyleSheet()
    centre = lambda name: ParagraphStyle(name, parent=styles['Normal'], alignment=TA_CENTER)
    elements = [
        Paragraph(title, ParagraphStyle(
            'ReportTitle', parent=styles['Title'], fontSize=20, leading=22,
            alignment=TA_CENTER, spaceAfter=2, textColor=colors.black)),
        Paragraph(("Period: %s to %s" % (from_date or 'start', to_date or 'today'))
                  if (from_date or to_date) else "Period: All time", centre('Period')),
        Paragraph("Generated: " + datetime.now().strftime('%Y-%m-%d %H:%M'), centre('Gen')),
        Spacer(1, 30),
    ]

    summary_table = Table([[s[0] for s in summary], [s[1] for s in summary]])
    summary_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.lightblue),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.darkblue),
        ('GRID', (0, 0), (-1, -1), 1, colors.black),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
    ]))
    elements += [summary_table, Spacer(1, 30),
                 Paragraph("Details", styles['Heading2']), Spacer(1, 10)]

    if rows:
        detail = Table([headers] + [list(r) for r in rows], repeatRows=1)
        detail.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.lightgrey),
            ('GRID', (0, 0), (-1, -1), 1, colors.black),
            ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ]))
        elements.append(detail)
    else:
        elements.append(Paragraph("No records found for this period.", styles['Normal']))

    doc.build(elements)
    buffer.seek(0)
    return send_file(buffer, as_attachment=True,
                     download_name=filename, mimetype='application/pdf')


# ---------- the five PDF exports ----------
@app.route('/download_stock_report')
@role_required('admin')
def download_stock_report():
    if session.get('role') != 'admin':
        return redirect(url_for('login'))
    d = _load_report()
    return _build_pdf(
        "Blood Stock Report",
        [("Total Units", d["total_units"]), ("Sufficient Types", d["sufficient_count"]),
         ("Low Types", d["low_count"]), ("Critical Types", d["critical_count"])],
        ["Blood Type", "Units", "Status"], d["_stock_detail"],
        "Blood_Stock_Report.pdf", d["from_date"], d["to_date"])


@app.route('/download_alert_report')
@role_required('admin')
def download_alert_report():
    if session.get('role') != 'admin':
        return redirect(url_for('login'))
    d = _load_report()
    return _build_pdf(
        "Low Stock Alert Report",
        [("Alerts Triggered", d["alerts_triggered"]),
         ("Staff Notified", d["alerts_notified"]),
         ("Most Frequent Low Type", d["most_low_type"])],
        ["Raised", "Blood Type", "Level", "Units Left", "Staff Notified"], d["_alert_detail"],
        "Low_Stock_Alert_Report.pdf", d["from_date"], d["to_date"])


@app.route('/download_request_report')
@role_required('admin')
def download_request_report():
    if session.get('role') != 'admin':
        return redirect(url_for('login'))
    d = _load_report()
    return _build_pdf(
        "Blood Request Report",
        [("Total", d["total_requests"]), ("Approved", d["approved_requests"]),
         ("Rejected", d["rejected_requests"]), ("Pending", d["pending_requests"]),
         ("Auto-Closed", d["auto_closed_requests"])],
        ["Blood Type", "Requests", "Units Requested"], d["_request_detail"],
        "Blood_Request_Report.pdf", d["from_date"], d["to_date"])


@app.route('/download_donation_report')
@role_required('admin')
def download_donation_report():
    if session.get('role') != 'admin':
        return redirect(url_for('login'))
    d = _load_report()
    return _build_pdf(
        "Donation Report",
        [("Total Donations", d["total_donations"]),
         ("This Month", d["donations_this_month"]),
         ("Top Donated Type", d["top_donated_type"])],
        ["Blood Type", "Donations"], d["_donation_detail"],
        "Donation_Report.pdf", d["from_date"], d["to_date"])


@app.route('/download_user_report')
@role_required('admin')
def download_user_report():
    if session.get('role') != 'admin':
        return redirect(url_for('login'))
    d = _load_report()
    return _build_pdf(
        "User Report",
        [("Registered Donors", d["total_donors"]),
         ("New Registrations", d["new_registrations"]),
         ("Active Users", d["active_users"]),
         ("Inactive Users", d["inactive_users"])],
        ["Name", "Email", "Blood Type", "Status", "Registered"], d["_donor_detail"],
        "User_Report.pdf", d["from_date"], d["to_date"])


STAFF_ROLES = ("Hospital Staff", "Blood Bank Staff")
# Value stored in users.role (matches your existing 'donor' / 'blood_bank_staff')
ROLE_DB = {"Hospital Staff": "hospital_staff", "Blood Bank Staff": "blood_bank_staff"}
STATUSES = ("Active", "Inactive")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PASSWORD_CHARS = "ABCDEFGHJKMNPQRSTUVWXYZabcdefghjkmnpqrstuvwxyz23456789"


# ============================================================
# Schema additions (safe to run every time)
#   users.status               'Active' / 'Inactive'  (default Active)
#   users.organisation         hospital / blood bank name (staff)
#   users.created_at           date the account was created
#   users.must_change_password 1 = must change password at next login
# ============================================================
def ensure_user_columns(conn):
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
    if "status" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN status TEXT NOT NULL DEFAULT 'Active'")
    if "organisation" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN organisation TEXT")
    if "created_at" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN created_at TEXT")
    if "must_change_password" not in cols:
        conn.execute("ALTER TABLE users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0")
    conn.commit()
    repair_user_foreign_keys(conn)


def repair_user_foreign_keys(conn):
    """
    Your Admin and Announcements tables were created with
    REFERENCES Users(user_id), but the users table's key is `id`.
    With foreign keys ON, SQLite then refuses to delete any user
    ("foreign key mismatch"). This rebuilds those two tables, once,
    pointing at users(id). Existing rows are kept.
    """

    def is_broken(table):
        for fk in conn.execute(f"PRAGMA foreign_key_list({table})").fetchall():
            if fk["table"].lower() == "users" and fk["to"] and fk["to"].lower() == "user_id":
                return True
        return False

    existing = {r["name"] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}

    jobs = {
        "Admin": """
            CREATE TABLE Admin_new (
                admin_id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL UNIQUE,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )""",
        "Announcements": """
            CREATE TABLE Announcements_new (
                announcement_id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                details TEXT NOT NULL,
                date TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id)
            )""",
    }

    todo = [t for t in jobs if t in existing and is_broken(t)]
    if not todo:
        return

    conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        for table in todo:
            conn.execute(jobs[table])
            conn.execute(f"INSERT INTO {table}_new SELECT * FROM {table}")
            conn.execute(f"DROP TABLE {table}")
            conn.execute(f"ALTER TABLE {table}_new RENAME TO {table}")
        conn.commit()
    except sqlite3.Error:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


def get_users_conn():
    conn = get_db_connection()
    ensure_user_columns(conn)
    return conn


# ============================================================
# Helpers
# ============================================================
def _norm_role(role):
    return (role or "").strip().lower().replace("_", " ")


def _display_role(role):
    n = _norm_role(role)
    return {
        "donor": "Donor",
        "hospital staff": "Hospital Staff",
        "blood bank staff": "Blood Bank Staff",
    }.get(n, (role or "").strip().title())


def _is_donor(role):
    return _norm_role(role) == "donor"


def _is_admin(role):
    return _norm_role(role) == "admin"


def _json_error(message, code=400):
    return jsonify(ok=False, error=message), code


def _admin_only_json():
    """Returns an error response if the caller is not an admin, else None."""
    if session.get('role') != 'admin':
        return _json_error("Your session has expired. Please log in again.", 403)
    return None


def get_all_users(conn):
    """Every non-admin user, shaped for the Manage Users template."""
    rows = conn.execute("""
        SELECT u.id, u.full_name, u.email, u.phone_number, u.role,
               COALESCE(u.status, 'Active') AS status,
               u.organisation, u.created_at,
               d.donor_name, d.blood_type
        FROM users u
        LEFT JOIN donors d ON d.user_id = u.id
        ORDER BY u.id DESC
    """).fetchall()

    users = []
    for r in rows:
        if _is_admin(r["role"]):
            continue
        donor = _is_donor(r["role"])
        name = (r["full_name"] or r["donor_name"] or r["email"] or "?").strip() or "?"
        users.append({
            "id": r["id"],
            "name": name,
            "email": r["email"],
            "phone": r["phone_number"] or "",
            "role": _display_role(r["role"]),
            "org": (r["blood_type"] or "-") if donor else (r["organisation"] or "-"),
            "status": r["status"] if r["status"] in STATUSES else "Active",
            "date": (r["created_at"] or "")[:10] or "-",
        })
    return users


def _get_user(conn, user_id):
    return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()


def _read_staff_form(conn, user_id=None, password_required=True):
    """Validate the add/edit form. Returns (data, error_message)."""
    f = request.form
    data = {
        "name": f.get("name", "").strip(),
        "email": f.get("email", "").strip().lower(),
        "phone": f.get("phone_number", "").strip(),
        "role": f.get("role", "").strip(),
        "org": f.get("organisation", "").strip(),
        "status": f.get("status", "Active").strip() or "Active",
        "password": f.get("password", ""),
    }

    data["name"] = ' '.join(data["name"].split())
    data["org"] = ' '.join(data["org"].split())

    if not data["name"]:
        return None, "Full name is required."
    if len(data["name"]) > 100:
        return None, "Full name must be 100 characters or fewer."
    if not EMAIL_RE.match(data["email"]) or len(data["email"]) > 254:
        return None, "Please enter a valid email address."
    if ADMIN_EMAIL == data["email"]:
        return None, "That email is already used by another account."
    if not data["phone"]:
        return None, "Phone number is required."
    if not _valid_phone(data["phone"]):
        return None, "Please enter a valid phone number."
    if data["role"] not in STAFF_ROLES:
        return None, "Please choose a valid role."
    if not data["org"]:
        return None, "Hospital / blood bank name is required."
    if len(data["org"]) > 120:
        return None, "Hospital / blood bank name must be 120 characters or fewer."
    if data["status"] not in STATUSES:
        return None, "Invalid status."

    if password_required or data["password"]:
        if len(data["password"]) < 8:
            return None, "Password must be at least 8 characters."

    dup_email = conn.execute(
        "SELECT 1 FROM users WHERE email = ? AND id != ?",
        (data["email"], user_id or 0)).fetchone()
    if dup_email:
        return None, "That email is already used by another account."

    dup_phone = conn.execute(
        "SELECT 1 FROM users WHERE phone_number = ? AND id != ?",
        (data["phone"], user_id or 0)).fetchone()
    if dup_phone:
        return None, "That phone number is already used by another account."

    return data, None


# ============================================================
# Page
# ============================================================
@app.route('/admin/manage_users')
@role_required('admin')
def manage_users():
    conn = get_db_connection()
    raw_users = conn.execute('''
        SELECT 
            u.id AS id, 
            u.full_name AS name, 
            u.email AS email, 
            u.phone_number AS phone, 
            u.role AS role, 
            u.organisation AS org, 
            u.status AS status, 
            u.created_at AS date,
            d.ic AS ic, 
            d.blood_type AS blood_type, 
            d.dob AS dob, 
            d.address AS address, 
            d.gender AS gender, 
            d.emergency_contact AS emergency_contact
        FROM users u
        LEFT JOIN donors d ON u.id = d.user_id
        WHERE LOWER(u.role) != 'admin'
        ORDER BY u.created_at DESC
    ''').fetchall()
    conn.close()

    # Normalize roles for clean template presentation
    users = []
    for u in raw_users:
        u_dict = dict(u)
        # Empty columns would otherwise print as "None" in the table and the edit form
        for key in ('name', 'phone', 'org', 'ic', 'blood_type', 'dob', 'address',
                    'gender', 'emergency_contact', 'date'):
            u_dict[key] = u_dict.get(key) or ''
        u_dict['name'] = u_dict['name'] or u_dict['email']
        u_dict['status'] = u_dict.get('status') or 'Active'
        role = (u_dict.get('role') or '').lower()
        if role == 'donor':
            u_dict['role'] = 'Donor'
        elif role in ['hospital_staff', 'hospital staff']:
            u_dict['role'] = 'Hospital Staff'
        elif role in ['blood_bank_staff', 'blood bank staff']:
            u_dict['role'] = 'Blood Bank Staff'
        users.append(u_dict)

    return render_template('admin/manage_users.html', users=users)


# ============================================================
# Add staff
# ============================================================
@app.route('/admin/manage_users/add', methods=['POST'])
def add_staff():
    if session.get('role') != 'admin':
        return redirect(url_for('login', next="manage_users"))

    conn = get_users_conn()
    try:
        data, error = _read_staff_form(conn, password_required=False)
    finally:
        conn.close()

    if error:
        flash(error, "error")
        return redirect(url_for("manage_users"))

    temporary_password = "".join(secrets.choice(PASSWORD_CHARS) for _ in range(12))

    success, message = register_staff_user(data["name"], data["email"], data["phone"],
                                           data["role"], data["org"], temporary_password)

    if not success:
        flash(message, "error")
        return redirect(url_for("manage_users"))

    email_sent = send_credentials_email(data["email"], data["name"], temporary_password)

    if email_sent:
        flash("Staff account created successfully! Login details were emailed to the staff member.",
              "success")
    else:
        # Without this the new account could never be used
        flash("Account created, but the email could not be sent. Give the staff member this "
              f"temporary password: {temporary_password}", "error")

    return redirect(url_for("manage_users"))


# ============================================================
# Edit staff
# ============================================================
@app.route('/admin/manage_users/<int:user_id>/edit', methods=['POST'])
@role_required('admin')
def admin_edit_user(user_id):
    conn = get_users_conn()
    try:
        user = _get_user(conn, user_id)
        if not user:
            flash("User not found.", "error")
            return redirect(url_for('manage_users'))
        if _is_donor(user["role"]) or _is_admin(user["role"]):
            flash("Only staff accounts can be edited here.", "error")
            return redirect(url_for('manage_users'))

        data, error = _read_staff_form(conn, user_id=user_id, password_required=False)
        if error:
            flash(error, "error")
            return redirect(url_for('manage_users'))

        # The edit form has no status field: keep the current status instead of
        # silently re-activating a deactivated account
        if not (request.form.get("status") or "").strip():
            data["status"] = user["status"] if user["status"] in STATUSES else "Active"

        conn.execute("""
            UPDATE users
               SET full_name = ?, email = ?, phone_number = ?, role = ?,
                   organisation = ?, status = ?
             WHERE id = ?
        """, (data["name"], data["email"], data["phone"], ROLE_DB[data["role"]],
              data["org"], data["status"], user_id))

        if data["password"]:
            conn.execute(
                "UPDATE users SET hashed_password = ?, must_change_password = 1 WHERE id = ?",
                (_hash_password(data["password"]), user_id))

        conn.commit()
        flash(f"{data['name']}'s account has been updated.", "success")
    except sqlite3.IntegrityError:
        flash("That email or phone number is already in use.", "error")
    finally:
        conn.close()
    return redirect(url_for('manage_users'))


# ============================================================
# Activate / deactivate (staff and donors)
# ============================================================
@app.route('/admin/manage_users/<int:user_id>/toggle', methods=['POST'])
def toggle_user_status(user_id):
    if session.get('role') != 'admin':
        return redirect(url_for('login', next='manage_users'))

    conn = get_db_connection()
    try:
        user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()

        if not user:
            flash("User not found.", "error")
        elif _is_admin(user['role']):
            flash("The admin account cannot be deactivated.", "error")
        else:
            current_status = user['status'] if user['status'] else 'Active'
            new_status = 'Inactive' if current_status == 'Active' else 'Active'

            conn.execute("UPDATE users SET status = ? WHERE id = ?", (new_status, user_id))
            conn.commit()

            name = user['full_name'] or user['email']
            verb = 'deactivated' if new_status == 'Inactive' else 'activated'
            flash(f"{name} has been {verb}.", "success")
    finally:
        conn.close()
    return redirect(url_for('manage_users'))


# ============================================================
# Reset password (staff)
# ============================================================
@app.route('/manage_users/<int:user_id>/reset-password', methods=['POST'])
def admin_reset_password(user_id):
    denied = _admin_only_json()
    if denied:
        return denied

    conn = get_users_conn()
    try:
        user = _get_user(conn, user_id)
        if not user:
            return _json_error("User not found.", 404)
        if _is_donor(user["role"]) or _is_admin(user["role"]):
            return _json_error("Only staff passwords can be reset here.", 403)

        temp = "".join(secrets.choice(PASSWORD_CHARS) for _ in range(10))
        conn.execute(
            "UPDATE users SET hashed_password = ?, must_change_password = 1 WHERE id = ?",
            (_hash_password(temp), user_id))
        conn.commit()
        return jsonify(ok=True, temp_password=temp)
    finally:
        conn.close()


# ============================================================
# Delete staff
# ============================================================
@app.route('/admin/manage_users/<int:user_id>/delete', methods=['POST'])
def admin_delete_user(user_id):
    denied = _admin_only_json()
    if denied:
        return denied

    conn = get_users_conn()
    try:
        user = _get_user(conn, user_id)
        if not user:
            return _json_error("User not found.", 404)
        if _is_donor(user["role"]) or _is_admin(user["role"]):
            return _json_error("Only staff accounts can be deleted here.", 403)
        if str(user_id) == str(session.get('user_id')):
            return _json_error("You cannot delete your own account.")

        # blood_requests.staff_id has ON DELETE CASCADE, so deleting a staff
        # member would silently wipe their requests and distort the reports.
        used = conn.execute(
            "SELECT COUNT(*) FROM blood_requests WHERE staff_id = ?", (user_id,)
        ).fetchone()[0]
        if used:
            return _json_error(
                "This staff member has %d blood request(s) on record. "
                "Deactivate the account instead to keep the history." % used)

        ann_cols = {r["name"] for r in conn.execute("PRAGMA table_info(announcements)").fetchall()}
        posted = 0
        if "user_id" in ann_cols:
            posted = conn.execute(
                "SELECT COUNT(*) FROM announcements WHERE user_id = ?", (user_id,)
            ).fetchone()[0]
        if posted:
            return _json_error(
                "This account has posted %d announcement(s). "
                "Deactivate the account instead to keep them." % posted)

        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        conn.commit()
        return jsonify(ok=True)

    except sqlite3.Error as e:
        conn.rollback()
        return _json_error("Could not delete this account: %s" % e, 500)
    finally:
        conn.close()

@app.route("/blood_bank_staff_dashboard", methods=["GET", "POST"])
@role_required('blood_bank_staff')
def blood_bank_staff_dashboard():
    _refresh_stock_alerts()

    return render_template("blood_bank_staff/blood_bank_staff_dashboard.html")

MAX_UNITS_PER_REQUEST = 50
REASON_MIN, REASON_MAX = 5, 500


@app.route('/hospital_staff/blood_request', methods=['GET', 'POST'])
@role_required('hospital_staff')
def hospital_staff_blood_request():
    if request.method == 'POST':
        def fail(message):
            flash(message, "error")
            return render_template('hospital_staff/hospital_staff_blood_request.html',
                                   error=message)

        # Requests are filed under the logged-in staff member's own hospital
        staff = get_user_by_email(session.get('user_email'))
        hospital_name = ((staff['organisation'] if staff else '') or
                         request.form.get('hospital_name', '')).strip()
        blood_group = request.form.get('blood_type', '').strip()
        quantity = request.form.get('quantity', '').strip()
        reason = ' '.join(request.form.get('reason', '').split())

        # Validate the submitted information
        if not hospital_name or not blood_group or not quantity or not reason:
            return fail("Please fill in all fields.")

        if blood_group not in BLOOD_TYPES:
            return fail("Please select a valid blood type.")

        try:
            quantity = int(quantity)
        except ValueError:
            return fail("Quantity must be a whole number.")
        if not 1 <= quantity <= MAX_UNITS_PER_REQUEST:
            return fail(f"Quantity must be between 1 and {MAX_UNITS_PER_REQUEST} units.")

        if not REASON_MIN <= len(reason) <= REASON_MAX:
            return fail(f"Reason must be between {REASON_MIN} and {REASON_MAX} characters.")

        # Who is making the request
        staff_id = staff['id'] if staff else None
        if not staff_id:
            return redirect(url_for('login'))

        conn = get_db_connection()
        try:
            conn.execute("""
                INSERT INTO blood_requests (
                    staff_id,
                    hospital_name,
                    blood_group,
                    units_requested,
                    reason,
                    status,
                    request_date
                )
                VALUES (?, ?, ?, ?, ?, 'Pending', ?)
            """, (staff_id, hospital_name, blood_group, quantity, reason, _now()))
            conn.commit()
        finally:
            conn.close()

        create_notification(
            "New Blood Request",
            f"{hospital_name} requested {quantity} unit(s) of {blood_group}.",
            target_role='blood_bank_staff'
        )

        return redirect(url_for('view_blood_request'))

    return render_template(
        'hospital_staff/hospital_staff_blood_request.html'
    )

@app.route("/manage_blood_inventory", methods=["GET"])
@role_required('blood_bank_staff')
def manage_blood_inventory():
    _refresh_stock_alerts()
    return render_template("blood_bank_staff/blood_inventory.html")

@app.route("/get_donor_by_ic", methods=["GET"])
@role_required('blood_bank_staff', api=True)
def get_donor_by_ic():
    ic = request.args.get("ic", "").strip()

    if not ic or not IC_RE.match(ic):
        return jsonify({"success": False})

    conn = get_db_connection()

    try:
        donor = conn.execute("""
            SELECT d.donor_id, d.blood_type, COALESCE(d.donor_name, u.full_name) AS full_name,
                   COALESCE(u.status, 'Active') AS status
            FROM donors d
            JOIN users u ON d.user_id = u.id
            WHERE d.ic = ?
        """, (ic,)).fetchone()

        if donor and str(donor["status"]).lower() != 'inactive':
            return jsonify({
                "success": True,
                "donor_id": donor["donor_id"],
                "full_name": donor["full_name"],
                "blood_type": donor["blood_type"]
            })

        return jsonify({"success": False})

    finally:
        conn.close()


@app.route("/get_staff_by_email", methods=["GET"])
@role_required('hospital_staff', api=True)
def get_staff_by_email():
    email = request.args.get("email", "").strip().lower()

    # Staff can only look up their own organisation
    if not email or email != (session.get('user_email') or '').strip().lower():
        return jsonify({"success": False})

    conn = get_db_connection()

    try:
        staff = conn.execute("""
            SELECT organisation AS hospital_name FROM users 
            WHERE TRIM(LOWER(email)) = TRIM(LOWER(?))
        """, (email,)).fetchone()

        if staff and staff["hospital_name"]:
            return jsonify({
                "success": True,
                "hospital_name": staff["hospital_name"]
            })

        return jsonify({"success": False})

    except Exception as e:
        print("Error in get_staff_by_email:", e)
        return jsonify({"success": False})

    finally:
        conn.close()

MIN_DONATION_ML, MAX_DONATION_ML = 100, 500
MAX_SHELF_LIFE_DAYS = 365


def _record_donation_error(message):
    flash(message, "error")
    return render_template("blood_bank_staff/record_donation.html")


@app.route("/record_donation", methods=["GET", "POST"])
@role_required('blood_bank_staff')
def record_donation():
    donor = None
    searched_ic = ""

    if request.method == "POST":
        action = request.form.get("action")

        if action == "search":
            searched_ic = request.form.get("ic", "").strip()
            conn = get_db_connection()
            # Explicitly alias columns so names don't collide or map incorrectly in row_factory
            donor = conn.execute('''
                SELECT d.donor_id AS donor_id, d.ic, d.blood_type, d.gender, d.dob, d.address, d.emergency_contact,
                       u.full_name AS name, u.email AS email, u.phone_number AS phone_number
                FROM donors d
                JOIN users u ON d.user_id = u.id
                WHERE d.ic = ?
            ''', (searched_ic,)).fetchone()
            conn.close()

            if not donor:
                return render_template("blood_bank_staff/record_donation.html", error_popup="No registered account with this IC number!")

            # Pass the retrieved donor back to the template
            return render_template("blood_bank_staff/record_donation.html", donor=donor, searched_ic=searched_ic)

        elif action == "record":
            donor_id = request.form.get("donor_id", type=int)
            blood_group = (request.form.get("blood_group") or "").strip()
            volume_raw = (request.form.get("volume_blood") or "").strip()
            expiry_raw = (request.form.get("expiry_date") or "").strip()
            status = "Available"

            if not donor_id:
                return _record_donation_error("Please verify the donor's IC number first.")
            if blood_group not in BLOOD_TYPES:
                return _record_donation_error("Please select a valid blood type.")
            try:
                volume_blood = float(volume_raw)
            except ValueError:
                return _record_donation_error("Please enter the blood volume in ml.")
            if not MIN_DONATION_ML <= volume_blood <= MAX_DONATION_ML:
                return _record_donation_error(
                    f"Blood volume must be between {MIN_DONATION_ML} and {MAX_DONATION_ML} ml.")
            try:
                expiry_date = datetime.strptime(expiry_raw, "%Y-%m-%d").date()
            except ValueError:
                return _record_donation_error("Please enter a valid expiry date.")
            if expiry_date <= date.today():
                return _record_donation_error("Expiry date must be after today.")
            if (expiry_date - date.today()).days > MAX_SHELF_LIFE_DAYS:
                return _record_donation_error("Expiry date cannot be more than one year from today.")

            conn = get_db_connection()
            try:
                donor = conn.execute('''
                    SELECT d.donor_id, d.user_id, d.blood_type, COALESCE(u.status, 'Active') AS status
                    FROM donors d JOIN users u ON u.id = d.user_id
                    WHERE d.donor_id = ?
                ''', (donor_id,)).fetchone()
                if not donor:
                    return _record_donation_error("Donor not found. Please verify the IC number again.")
                if str(donor['status']).lower() == 'inactive':
                    return _record_donation_error("This donor's account is deactivated.")

                last = conn.execute("SELECT MAX(date(collection_date)) FROM donations WHERE donor_id = ?",
                                    (donor_id,)).fetchone()[0]
                if last:
                    next_ok = (datetime.strptime(last, "%Y-%m-%d").date()
                               + timedelta(days=DONATION_INTERVAL_DAYS))
                    if date.today() < next_ok:
                        return _record_donation_error(
                            "This donor last donated on %s. The next donation is allowed from %s."
                            % (datetime.strptime(last, "%Y-%m-%d").strftime("%d %b %Y"),
                               next_ok.strftime("%d %b %Y")))

                conn.execute('''
                    INSERT INTO donations (donor_id, blood_group, volume_blood, expiry_date, status,
                                           collection_date)
                    VALUES (?, ?, ?, ?, ?, ?)
                ''', (donor_id, blood_group, volume_blood, expiry_date.isoformat(), status, _now()))

                # The lab now knows the donor's blood type
                if (donor['blood_type'] or 'Unknown') == 'Unknown':
                    conn.execute("UPDATE donors SET blood_type = ? WHERE donor_id = ?",
                                 (blood_group, donor_id))

                # Today's booking for this donor is now done
                conn.execute('''
                    UPDATE appointments SET status = 'Completed'
                    WHERE donor_id = ? AND status = 'Booked' AND appointment_date = ?
                ''', (donor_id, date.today().isoformat()))
                conn.commit()
            finally:
                conn.close()

            _refresh_stock_alerts()
            create_notification(
                "Thank You for Donating",
                f"Your {blood_group} donation has been recorded. "
                f"You earned {POINTS_PER_DONATION} reward points.",
                specific_user_id=donor['user_id']
            )
            flash("Donation record successfully recorded!", "success")
            return render_template("blood_bank_staff/record_donation.html")

    return render_template("blood_bank_staff/record_donation.html")

@app.route('/delete_announcement/<int:announcement_id>', methods=['POST'])
@role_required('blood_bank_staff', 'donor')
def delete_announcement(announcement_id):
    # Donors only hide an announcement from their own feed
    if session.get('role') == 'donor':
        user_id = _get_user_id_from_session()
        conn = get_db_connection()
        try:
            exists = conn.execute("SELECT 1 FROM announcements WHERE announcement_id = ?",
                                  (announcement_id,)).fetchone()
            if exists and user_id:
                conn.execute("""INSERT OR IGNORE INTO hidden_announcements (user_id, announcement_id)
                                VALUES (?, ?)""", (user_id, announcement_id))
                conn.commit()
                flash('Announcement hidden.', 'success')
            else:
                flash('Announcement not found.', 'error')
        finally:
            conn.close()
        return redirect(url_for('announcements'))

    conn = get_db_connection()
    try:
        announcement = conn.execute("""
            SELECT image_filename
            FROM announcements
            WHERE announcement_id = ?
        """, (announcement_id,)).fetchone()

        if not announcement:
            flash('Announcement not found.', 'error')
            return redirect(url_for('make_announcement'))

        conn.execute(
            "DELETE FROM announcements WHERE announcement_id = ?",
            (announcement_id,)
        )
        conn.commit()
    except Exception:
        conn.rollback()
        flash('Unable to delete the announcement. Please try again.', 'error')
        return redirect(url_for('make_announcement'))
    finally:
        conn.close()

    # Remove the image file only after the row is gone
    _delete_announcement_image(announcement['image_filename'])

    flash('Announcement deleted successfully.', 'success')
    return redirect(url_for('make_announcement'))

@app.route("/view_appointment")
@role_required('blood_bank_staff')
def view_appointment():
    conn = get_db_connection()

    try:
        appointments = conn.execute("""
            SELECT
                a.appointment_id,
                u.full_name AS donor_name,
                a.appointment_date,
                a.appointment_time,
                a.status
            FROM appointments a
            JOIN donors d ON a.donor_id = d.donor_id
            JOIN users u ON d.user_id = u.id
            ORDER BY a.appointment_date DESC, a.appointment_time DESC
        """).fetchall()

    finally:
        conn.close()

    return render_template(
        "blood_bank_staff/view_appointment.html",
        appointments=appointments
    )

@app.route("/api/blood_inventory", methods=["GET"])
@role_required('blood_bank_staff', 'admin', api=True)
def api_blood_inventory():
    _refresh_stock_alerts()
    conn = get_db_connection()
    try:
        rows = conn.execute("""
            SELECT blood_group AS blood_type,
                   COUNT(donation_id) AS available_units,
                   MAX(collection_date) AS last_updated
            FROM donations
            WHERE status = 'Available' AND date(expiry_date) >= date(?)
            GROUP BY blood_group
        """, (_today(),)).fetchall()
    finally:
        conn.close()

    found = {r["blood_type"]: r for r in rows}
    blood_list = []
    # Every blood type is listed, so one that has run out shows as Critical instead of vanishing
    for blood_type in BLOOD_TYPES:
        row = found.get(blood_type)
        units = row["available_units"] if row else 0
        blood_list.append({
            "blood_type": blood_type,
            "available_units": units,
            "status": _stock_level(units),
            "last_updated": (row["last_updated"] if row else None) or "N/A",
        })

    return jsonify({"success": True, "data": blood_list})


@app.route("/api/send_blood_announcement", methods=["POST"])
@role_required('blood_bank_staff', api=True)
def api_send_blood_announcement():
    data = request.get_json(silent=True) or {}
    blood_type = (data.get("blood_type") or "").strip()

    if blood_type not in BLOOD_TYPES:
        return jsonify({"success": False, "message": "Please choose a valid blood type."}), 400

    title = f"Critical Shortage: Blood Type {blood_type}"
    conn = get_db_connection()
    try:
        # One shortage alert per blood type per day is enough
        already = conn.execute("""
            SELECT 1 FROM announcements
            WHERE title = ? AND date(created_at) = date(?) AND status = 'Published'
        """, (title, _today())).fetchone()
        if already:
            return jsonify({"success": False,
                            "message": f"A shortage alert for {blood_type} was already sent today."}), 409

        conn.execute(
            """INSERT INTO announcements (title, category, message, status, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (
                title,
                "Urgent Notice",
                f"Urgent alert: Blood type {blood_type} has dropped to a critical level. Please visit the center or book an appointment to donate immediately.",
                "Published",
                _now()
            )
        )
        # Tell the donors who can actually help
        donor_users = [r["user_id"] for r in conn.execute(
            "SELECT d.user_id FROM donors d JOIN users u ON u.id = d.user_id "
            "WHERE d.blood_type = ? AND COALESCE(u.status, 'Active') != 'Inactive'",
            (blood_type,))]
        conn.commit()
    except sqlite3.Error as e:
        conn.rollback()
        print("Shortage announcement failed:", e)
        return jsonify({"success": False, "message": "Could not send the announcement."}), 500
    finally:
        conn.close()

    for uid in donor_users:
        create_notification(
            f"{blood_type} Donors Needed",
            f"Blood type {blood_type} is critically low. Please book an appointment to donate.",
            specific_user_id=uid
        )
    return jsonify({"success": True,
                    "message": f"Emergency announcement sent for blood type {blood_type}!"})

if __name__ == "__main__":
    from database import init_db, DB_PATH

    init_db()
    print("Using database:", DB_PATH)

    app.run(debug=True, port=5000)

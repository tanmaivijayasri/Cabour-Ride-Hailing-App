import os
import csv
import io
from functools import wraps
from datetime import datetime, timedelta

from flask import (
    Flask, render_template, request, redirect, url_for, session,
    flash, jsonify, send_file, abort
)
import requests

from config import Config, BASE_DIR
from demand_config import DEMAND_RATIO
from models import (
    db, Account, AllowedLocation, Ride, Feedback, OTP, DeviceToken,
    GuardianLink, UnexpectedStop, SOSAlert, EmergencyAuditLog
)
from utils import (
    haversine_km, road_distance_km, build_price_comparison, deep_link, generate_otp,
    generate_secure_otp, hash_otp, verify_hashed_otp, normalize_indian_phone,
    send_email, new_tracking_token, is_valid_indian_phone, calc_competitor_fare
)
from services.live_fare_scraper import get_live_fares
from services.fcm_service import (
    notify_ride_requested, notify_ride_accepted, notify_ride_started,
    notify_ride_completed, notify_sos_alert, notify_unexpected_stop,
    notify_need_help, notify_stop_reason, notify_sos_resolved, is_fcm_configured
)
from services.safety_service import (
    CAPTAIN_STOP_REASONS, LEGACY_STOP_REASONS, generate_guardian_link_code,
    log_emergency_action, get_authorized_guardian_emails,
    is_guardian_authorized_for_rider, is_guardian_authorized_for_ride,
    get_gps_freshness, process_location_update, resolve_stops_for_ride,
    get_safety_summary
)
from services.safety_notifications import (
    send_tracking_activation_email, send_unexpected_stop_email,
    send_stop_reason_email, send_rider_need_help_email,
    send_sos_activated_email, send_sos_resolved_email
)
from services.voice_service import (
    LOCATION_ALIASES,
    build_gemini_system_instruction,
    build_ollama_voice_reply,
    extract_ride_slots,
    get_gemini_tool_declarations,
    match_location,
    mint_gemini_ephemeral_token,
    normalize_vehicle_type,
    resolve_language,
)

app = Flask(__name__)
app.config.from_object(Config)
db.init_app(app)

VIDEO_SUBDIRS = {
    "user_profile": "videos/users",
    "captain_profile": "videos/captains",
    "ride_pre": "videos/rides",
    "captain_accept": "videos/rides",
}


# --------------------------------------------------------------------------
# Bootstrap: create tables, seed admin + sample Vijayawada pickup/drop points
# --------------------------------------------------------------------------
def run_database_migrations():
    """Safely apply additive schema migrations to SQLite without modifying or deleting existing records."""
    if not str(db.engine.url).startswith("sqlite"):
        return

    import sqlite3
    db_path = db.engine.url.database
    if not db_path or db_path == ":memory:" or not os.path.exists(db_path):
        return
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()

    account_cols = [c[1] for c in cursor.execute("PRAGMA table_info(accounts)").fetchall()]
    if "phone_verified" not in account_cols:
        cursor.execute("ALTER TABLE accounts ADD COLUMN phone_verified BOOLEAN DEFAULT 0")
        cursor.execute("UPDATE accounts SET phone_verified = 1 WHERE profile_completed = 1 OR role = 'admin'")
    if "email_verified" not in account_cols:
        cursor.execute("ALTER TABLE accounts ADD COLUMN email_verified BOOLEAN DEFAULT 0")
        cursor.execute("UPDATE accounts SET email_verified = 1 WHERE profile_completed = 1 OR role = 'admin'")
    if "guardian_link_code" not in account_cols:
        cursor.execute("ALTER TABLE accounts ADD COLUMN guardian_link_code VARCHAR(16)")

    ride_cols = [c[1] for c in cursor.execute("PRAGMA table_info(rides)").fetchall()]
    new_ride_cols = [
        ("stop_ref_lat", "FLOAT"),
        ("stop_ref_lng", "FLOAT"),
        ("stop_started_at", "DATETIME"),
        ("sos_active", "BOOLEAN DEFAULT 0"),
        ("sos_triggered_by", "VARCHAR(10)"),
        ("sos_triggered_at", "DATETIME"),
        ("sos_resolved_at", "DATETIME"),
        ("sos_notes", "VARCHAR(255)"),
    ]
    for col_name, col_type in new_ride_cols:
        if col_name not in ride_cols:
            cursor.execute(f"ALTER TABLE rides ADD COLUMN {col_name} {col_type}")

    otp_cols = [c[1] for c in cursor.execute("PRAGMA table_info(otps)").fetchall()]
    new_otp_cols = [
        ("phone", "VARCHAR(15)"),
        ("account_id", "INTEGER"),
        ("hashed_code", "VARCHAR(255)"),
        ("expires_at", "DATETIME"),
        ("sent_at", "DATETIME"),
        ("attempts", "INTEGER DEFAULT 0"),
        ("used", "BOOLEAN DEFAULT 0"),
    ]
    for col_name, col_type in new_otp_cols:
        if col_name not in otp_cols:
            cursor.execute(f"ALTER TABLE otps ADD COLUMN {col_name} {col_type}")

    conn.commit()
    conn.close()


def bootstrap():
    os.makedirs(os.path.join(BASE_DIR, "instance"), exist_ok=True)
    db.create_all()
    run_database_migrations()

    if not Account.query.filter_by(role="admin").first():
        admin_password = Config.ADMIN_PASSWORD
        if admin_password:
            admin = Account(
                role="admin",
                name="Platform Admin",
                email=Config.ADMIN_EMAIL,
                phone="9999999999",
                status="approved",
                profile_completed=True,
                phone_verified=True,
                email_verified=True,
            )
            admin.set_password(admin_password)
            db.session.add(admin)

    sample_points = [
        ("Vijayawada Railway Station", 16.5175, 80.6220),
        ("Benz Circle", 16.5062, 80.6480),
        ("PVP Square Mall", 16.5064, 80.6466),
        ("Kanaka Durga Temple", 16.5145, 80.6058),
        ("Governorpet Bus Stand", 16.5115, 80.6280),
        ("Pandit Nehru Bus Station (PNBS)", 16.5090, 80.6210),
        ("Vijayawada International Airport (Gannavaram)", 16.5304, 80.7967),
        ("SRM University AP, Andhra Pradesh", 16.4640, 80.5050),
        ("KL University (Vaddeswaram)", 16.4420, 80.6225),
        ("VR Siddhartha Engineering College (VRSEC)", 16.4862, 80.6934),
        ("PB Siddhartha College of Arts & Science", 16.5028, 80.6445),
        ("Andhra Loyola College", 16.5068, 80.6582),
        ("VIT-AP University", 16.4975, 80.4990),
        ("AIIMS Mangalagiri", 16.4410, 80.5780),
        ("Mangalagiri", 16.4300, 80.5590),
        ("Autonagar", 16.4870, 80.6760),
        ("Poranki", 16.4740, 80.6990),
        ("Patamata", 16.5040, 80.6390),
        ("Currency Nagar", 16.5065, 80.6635),
        ("Trendset Mall", 16.5035, 80.6515),
        ("Bhavani Island / Punnami Ghat", 16.5250, 80.5880),
        ("Gunadala Mary Matha Shrine", 16.5200, 80.6650),
        ("Gannavaram", 16.5410, 80.8010),
        ("Gollapudi", 16.5490, 80.5750),
        ("Enikepadu", 16.5210, 80.7020),
    ]
    for name, lat, lng in sample_points:
        if not AllowedLocation.query.filter_by(name=name).first():
            db.session.add(AllowedLocation(name=name, latitude=lat, longitude=lng))

    db.session.commit()


with app.app_context():
    bootstrap()


# --------------------------------------------------------------------------
# Auth helpers
# --------------------------------------------------------------------------
def login_required(role=None):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if "account_id" not in session:
                flash("Please log in first.", "warning")
                return redirect(url_for("login"))
            if role and session.get("role") != role:
                abort(403)
            return fn(*args, **kwargs)
        return wrapper
    return decorator


def current_account():
    if "account_id" not in session:
        return None
    return Account.query.get(session["account_id"])


@app.context_processor
def inject_globals():
    return {"current_account": current_account(), "now": datetime.utcnow()}


# --------------------------------------------------------------------------
# Public pages
# --------------------------------------------------------------------------
@app.route("/")
def landing():
    return render_template("landing.html")


@app.route("/about")
def about():
    return render_template("about.html")


@app.route("/contact")
def contact():
    return render_template("contact.html")


@app.route("/download-app")
def download_app():
    apk_path = os.path.join(app.static_folder, "downloads", "cabour.apk")
    if os.path.exists(apk_path):
        return send_file(
            apk_path,
            as_attachment=True,
            download_name="VijayawadaCabs.apk",
            mimetype="application/vnd.android.package-archive"
        )
    flash("Mobile app is currently being prepared. Please check back shortly.", "info")
    return redirect(url_for("landing"))


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        role = request.form.get("role")
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        raw_phone = request.form.get("phone", "").strip()
        phone = normalize_indian_phone(raw_phone)
        gender = request.form.get("gender") or None
        password = request.form.get("password", "")

        if role not in ("user", "captain", "guardian"):
            flash("Invalid account type.", "danger")
            return redirect(url_for("register"))
        if not name:
            flash("Full name is required.", "danger")
            return redirect(url_for("register"))
        if not email or "@" not in email:
            flash("Enter a valid email address.", "danger")
            return redirect(url_for("register"))
        if not is_valid_indian_phone(phone):
            flash("Enter a valid 10-digit Indian mobile number.", "danger")
            return redirect(url_for("register"))
        if Account.query.filter_by(email=email).first():
            flash("An account with this email already exists.", "danger")
            return redirect(url_for("register"))
        if len(password) < 6:
            flash("Password must be at least 6 characters.", "danger")
            return redirect(url_for("register"))

        is_guardian = (role == "guardian")
        acc = Account(
            role=role,
            name=name,
            email=email,
            phone=phone,
            gender=gender,
            email_verified=False,
            phone_verified=True,
            profile_completed=is_guardian,
            status="approved" if is_guardian else "pending",
            guardian_link_code=generate_guardian_link_code() if role == "user" else None,
        )
        acc.set_password(password)
        db.session.add(acc)
        db.session.commit()

        session["account_id"] = acc.id
        session["role"] = role
        flash("Account created! Please verify your email to continue.", "success")
        return redirect(url_for("verify_email"))

    return render_template("register.html")


@app.route("/guardian/register", methods=["GET", "POST"])
def guardian_register():
    """Convenience route for guardian registration."""
    if request.method == "POST":
        form_data = request.form.to_dict()
        form_data["role"] = "guardian"
        name = form_data.get("name", "").strip()
        email = form_data.get("email", "").strip().lower()
        phone = normalize_indian_phone(form_data.get("phone", "").strip())
        password = form_data.get("password", "")

        if not name or not email or "@" not in email:
            flash("Valid name and email are required.", "danger")
            return redirect(url_for("guardian_register"))
        if not is_valid_indian_phone(phone):
            flash("Enter a valid 10-digit Indian mobile number.", "danger")
            return redirect(url_for("guardian_register"))
        if Account.query.filter_by(email=email).first():
            flash("An account with this email already exists.", "danger")
            return redirect(url_for("guardian_register"))
        if len(password) < 6:
            flash("Password must be at least 6 characters.", "danger")
            return redirect(url_for("guardian_register"))

        acc = Account(
            role="guardian",
            name=name,
            email=email,
            phone=phone,
            email_verified=False,
            phone_verified=True,
            profile_completed=True,
            status="approved",
        )
        acc.set_password(password)
        db.session.add(acc)
        db.session.commit()

        session["account_id"] = acc.id
        session["role"] = "guardian"
        flash("Guardian account created! Please verify your email via OTP to access the Guardian Dashboard.", "success")
        return redirect(url_for("verify_email"))

    return render_template("register.html", default_role="guardian")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        acc = Account.query.filter_by(email=email).first()

        if not acc or not acc.check_password(password):
            flash("Incorrect email or password.", "danger")
            return redirect(url_for("login"))
        if acc.removed:
            flash("This account has been removed by the admin. Contact support.", "danger")
            return redirect(url_for("login"))

        _clear_otp_session("email_verify")
        _clear_otp_session("booking")
        session["account_id"] = acc.id
        session["role"] = acc.role

        if acc.role == "admin":
            return redirect(url_for("admin_dashboard"))

        if acc.role == "guardian":
            if not acc.email_verified:
                flash("Please verify your guardian email via OTP before accessing the dashboard.", "warning")
                return redirect(url_for("verify_email"))
            return redirect(url_for("guardian_dashboard"))

        # If email is not verified and profile not completed, redirect to email verification
        if not acc.email_verified and not acc.profile_completed:
            flash("Please verify your email to continue.", "info")
            return redirect(url_for("verify_email"))

        if not acc.profile_completed:
            flash("Please complete your profile first.", "info")
            return redirect(url_for("user_profile_setup" if acc.role == "user" else "captain_profile_setup"))

        if acc.status == "pending":
            flash("Your account is awaiting admin approval.", "warning")
        elif acc.status == "rejected":
            flash("Your account application was rejected. Contact support.", "danger")

        return redirect(url_for("user_dashboard" if acc.role == "user" else "captain_dashboard"))

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("landing"))


# --------------------------------------------------------------------------
# Unified Email OTP Service & Verification Routes
# --------------------------------------------------------------------------
def issue_email_otp(account_id, purpose="email_verify", is_resend=False):
    """
    Generate ONE secure 6-digit OTP, send it to the user's registered email,
    and if OTP_SHOW_ON_SCREEN=true, expose that same OTP for screen display
    independently of email delivery status.
    """
    acc = Account.query.get(account_id)
    if not acc:
        return False, {"ok": False, "error": "Account not found."}, 404

    if not acc.email or "@" not in acc.email:
        return False, {"ok": False, "error": "Registered email is invalid."}, 400

    show_on_screen = bool(app.config.get("OTP_SHOW_ON_SCREEN", False))
    now = datetime.utcnow()
    cooldown_seconds = app.config.get("OTP_COOLDOWN_SECONDS", 45)

    # Cooldown check: find most recent OTP sent for this account and purpose
    recent = (OTP.query.filter_by(account_id=acc.id, purpose=purpose)
              .order_by(OTP.sent_at.desc()).first())
    if recent and recent.sent_at:
        elapsed = (now - recent.sent_at).total_seconds()
        if elapsed < cooldown_seconds:
            wait_remaining = max(1, int(cooldown_seconds - elapsed))
            return False, {
                "ok": False,
                "error": f"Please wait {wait_remaining}s before requesting a new code.",
                "cooldown_remaining": wait_remaining
            }, 429

    # Invalidate all prior active OTPs for this account and purpose
    OTP.query.filter_by(account_id=acc.id, purpose=purpose, used=False).update(
        {"used": True}
    )

    # Generate single cryptographically secure 6-digit OTP
    plain_otp = generate_secure_otp()
    secret_key = app.config["SECRET_KEY"]
    hashed_code = hash_otp(plain_otp, secret_key)
    expires_at = now + timedelta(minutes=app.config.get("OTP_EXPIRY_MINUTES", 5))

    new_otp = OTP(
        account_id=acc.id,
        email=acc.email,
        phone=acc.phone,
        purpose=purpose,
        hashed_code=hashed_code,
        sent_at=now,
        expires_at=expires_at,
        attempts=0,
        used=False,
        verified=False,
        code="HMACED"  # Satisfies NOT NULL constraint on existing table; raw code is never stored in DB
    )
    db.session.add(new_otp)
    db.session.commit()

    # Send the exact same OTP via bounded-timeout HTTPS API (Resend) or SMTP
    if purpose == "booking":
        subject = "Your Vijayawada Cabs Booking Verification Code"
        heading = "Vijayawada Cabs Booking Verification"
        lead = "Your 6-digit ride booking verification code is:"
    else:
        subject = "Your Vijayawada Cabs Verification Code"
        heading = "Vijayawada Cabs Verification"
        lead = "Your 6-digit verification code is:"

    body_html = f"""
    <div style="font-family: Arial, sans-serif; max-width: 580px; margin: 0 auto; padding: 20px; border: 1px solid #e2e8f0; border-radius: 8px;">
        <h2 style="color: #0c4a6e; margin-bottom: 8px;">{heading}</h2>
        <p style="color: #475569; font-size: 15px;">Hello {acc.name},</p>
        <p style="color: #475569; font-size: 15px;">{lead}</p>
        <div style="font-size: 32px; font-weight: 800; letter-spacing: 6px; color: #0284c7; padding: 12px 0;">
            {plain_otp}
        </div>
        <p style="color: #64748b; font-size: 13px;">This code expires in 5 minutes. If you did not request this code, you can safely ignore this email.</p>
    </div>
    """
    mail_ok, mail_err = send_email(app.config, acc.email, subject, body_html)

    # If screen OTP is disabled and email failed, return a clear error response
    if not show_on_screen and not mail_ok:
        app.logger.warning(f"OTP email delivery failed for account {acc.id}: {mail_err}")
        return False, {
            "ok": False,
            "email_sent": False,
            "email_error": mail_err,
            "cooldown_seconds": cooldown_seconds,
            "error": f"Failed to deliver verification email ({mail_err}). Please check email configuration or try again."
        }, 502

    resp = {
        "ok": True,
        "email": acc.email,
        "cooldown_seconds": cooldown_seconds,
        "expires_in_seconds": app.config.get("OTP_EXPIRY_MINUTES", 5) * 60,
        "email_sent": mail_ok,
        "email_error": None if mail_ok else mail_err,
        "show_on_screen": show_on_screen,
    }

    if show_on_screen:
        resp["screen_otp"] = plain_otp
        resp["dev_otp"] = plain_otp
        if mail_ok:
            resp["message"] = f"This same OTP has also been sent to {acc.email}."
        else:
            app.logger.warning(f"OTP email delivery failed for account {acc.id} (screen OTP shown): {mail_err}")
            resp["message"] = (
                f"OTP shown on screen. Email delivery failed ({mail_err}) — "
                "you can still verify with the code on screen."
            )
    else:
        resp["message"] = f"Verification code sent to {acc.email}."

    return True, resp, 200


def verify_email_otp(account_id, candidate_code, purpose="email_verify", consume=True):
    """
    Verify candidate OTP for the authenticated account.
    - Bound to account_id and purpose
    - Checks OTP exists, not used, not expired
    - Enforces maximum 5 attempts
    - Uses constant-time HMAC comparison
    - Only marks account email_verified/phone_verified for purpose='email_verify'
    Returns (success: bool, message: str, http_status: int)
    """
    if not candidate_code or not str(candidate_code).strip():
        return False, "Please enter the 6-digit verification code.", 400

    clean_code = str(candidate_code).strip()
    if not clean_code.isdigit() or len(clean_code) != 6:
        return False, "Verification code must be exactly 6 digits.", 400

    acc = Account.query.get(account_id)
    if not acc:
        return False, "Account not found.", 404

    now = datetime.utcnow()
    otp = (OTP.query.filter_by(account_id=acc.id, purpose=purpose, used=False)
           .order_by(OTP.sent_at.desc()).first())

    if not otp:
        return False, "No active OTP request found. Please request a new code.", 404

    if otp.used:
        return False, "This verification code has already been used. Please request a new one.", 400

    if otp.attempts >= app.config.get("OTP_MAX_ATTEMPTS", 5):
        return False, "Maximum verification attempts exceeded. Please request a new code.", 429

    if otp.expires_at and now > otp.expires_at:
        return False, "This verification code has expired. Please request a new one.", 410

    # Constant-time HMAC comparison
    secret_key = app.config["SECRET_KEY"]
    if verify_hashed_otp(otp.hashed_code, clean_code, secret_key):
        if consume:
            otp.used = True
            otp.verified = True
            if purpose == "email_verify":
                acc.email_verified = True
                acc.phone_verified = True  # Unified verification completes both requirements
                if acc.role == "guardian":
                    acc.profile_completed = True
                    acc.status = "approved"
                    # Attach any pending/active rider-created GuardianLinks matching this verified email
                    matching_links = GuardianLink.query.filter(
                        db.func.lower(GuardianLink.guardian_email) == (acc.email or "").strip().lower(),
                        GuardianLink.status == "active",
                        GuardianLink.guardian_id.is_(None),
                    ).all()
                    for lnk in matching_links:
                        lnk.guardian_id = acc.id
                        if not lnk.approved_at:
                            lnk.approved_at = now
            db.session.commit()
        return True, (
            "Email verified successfully!" if purpose == "email_verify" else "OTP verified successfully!"
        ), 200
    else:
        otp.attempts += 1
        remaining = max(0, app.config.get("OTP_MAX_ATTEMPTS", 5) - otp.attempts)
        db.session.commit()
        if remaining == 0:
            return False, "Incorrect code. Maximum attempts exceeded. Please request a new code.", 403
        return False, f"Incorrect code. You have {remaining} attempt{'s' if remaining != 1 else ''} remaining.", 400


def _clear_otp_session(purpose="email_verify"):
    """Remove cached screen OTP and warning keys for the given OTP purpose."""
    if purpose == "booking":
        session.pop("booking_screen_otp", None)
        session.pop("booking_otp_account_id", None)
        session.pop("booking_email_warning", None)
    else:
        session.pop("dev_otp", None)
        session.pop("screen_otp", None)
        session.pop("screen_otp_account_id", None)
        session.pop("otp_email_warning", None)


def _store_otp_session(account_id, purpose, resp):
    """Store screen OTP (only when enabled) and email warning scoped to account_id and purpose."""
    show_on_screen = bool(app.config.get("OTP_SHOW_ON_SCREEN", False))
    otp_val = resp.get("screen_otp") or resp.get("dev_otp")
    if purpose == "booking":
        if show_on_screen and otp_val:
            session["booking_screen_otp"] = otp_val
            session["booking_otp_account_id"] = account_id
        if resp.get("email_sent"):
            session.pop("booking_email_warning", None)
        else:
            session["booking_email_warning"] = resp.get("email_error") or "Email delivery failed."
    else:
        if show_on_screen and otp_val:
            session["screen_otp"] = otp_val
            session["dev_otp"] = otp_val
            session["screen_otp_account_id"] = account_id
        if resp.get("email_sent"):
            session.pop("otp_email_warning", None)
        else:
            session["otp_email_warning"] = resp.get("email_error") or "Email delivery failed."


def _get_active_otp_state(account_id, purpose):
    """Return (active_otp, cooldown_remaining) and purge expired/foreign session OTPs."""
    now = datetime.utcnow()
    cooldown_seconds = app.config.get("OTP_COOLDOWN_SECONDS", 45)
    max_attempts = app.config.get("OTP_MAX_ATTEMPTS", 5)

    recent = (OTP.query.filter_by(account_id=account_id, purpose=purpose)
              .order_by(OTP.sent_at.desc()).first())
    cooldown_remaining = 0
    if recent and recent.sent_at:
        elapsed = (now - recent.sent_at).total_seconds()
        if elapsed < cooldown_seconds:
            cooldown_remaining = max(1, int(cooldown_seconds - elapsed))

    active_otp = (OTP.query.filter_by(account_id=account_id, purpose=purpose, used=False)
                  .filter(OTP.expires_at > now)
                  .filter(OTP.attempts < max_attempts)
                  .order_by(OTP.sent_at.desc()).first())

    owner_key = "booking_otp_account_id" if purpose == "booking" else "screen_otp_account_id"
    if not active_otp or session.get(owner_key) != account_id:
        _clear_otp_session(purpose)

    return active_otp, cooldown_remaining


@app.route("/verify-email", methods=["GET", "POST"])
def verify_email():
    if "account_id" not in session:
        flash("Please log in or register first.", "warning")
        return redirect(url_for("login"))

    acc = current_account()
    if not acc:
        session.clear()
        return redirect(url_for("login"))

    if acc.email_verified:
        flash("Your email is already verified.", "info")
        if acc.role == "guardian":
            return redirect(url_for("guardian_dashboard"))
        if not acc.profile_completed:
            return redirect(url_for("user_profile_setup" if acc.role == "user" else "captain_profile_setup"))
        return redirect(url_for("user_dashboard" if acc.role == "user" else "captain_dashboard"))

    show_on_screen = bool(app.config.get("OTP_SHOW_ON_SCREEN", False))
    dev_mode = bool(app.config.get("OTP_DEVELOPMENT_MODE", True))

    if request.method == "POST":
        code = request.form.get("code", "").strip()
        ok, msg, status_code = verify_email_otp(acc.id, code, purpose="email_verify")
        if ok:
            _clear_otp_session("email_verify")
            flash("Email verified successfully!", "success")
            if acc.role == "guardian":
                return redirect(url_for("guardian_dashboard"))
            if not acc.profile_completed:
                return redirect(url_for("user_profile_setup" if acc.role == "user" else "captain_profile_setup"))
            return redirect(url_for("user_dashboard" if acc.role == "user" else "captain_dashboard"))
        else:
            if status_code in (404, 410, 429, 403):
                _clear_otp_session("email_verify")
            flash(msg, "danger")
            return redirect(url_for("verify_email"))

    active_otp, cooldown_remaining = _get_active_otp_state(acc.id, "email_verify")
    screen_otp_display = session.get("screen_otp") or session.get("dev_otp")
    email_warning = session.get("otp_email_warning")

    # Issue a new OTP when there is no active OTP (or screen OTP is needed and missing) and cooldown allows
    should_issue = (not active_otp) or (show_on_screen and not screen_otp_display)
    if should_issue and cooldown_remaining == 0:
        ok, resp, status = issue_email_otp(acc.id, purpose="email_verify")
        if ok:
            cooldown_remaining = resp.get("cooldown_seconds", app.config.get("OTP_COOLDOWN_SECONDS", 45))
            _store_otp_session(acc.id, "email_verify", resp)
            screen_otp_display = session.get("screen_otp") if show_on_screen else None
            email_warning = session.get("otp_email_warning")
        else:
            flash(resp.get("error", "Could not send verification email."), "danger")

    return render_template(
        "verify_email.html",
        acc=acc,
        show_on_screen=show_on_screen,
        dev_mode=dev_mode,
        screen_otp=screen_otp_display if show_on_screen else None,
        dev_otp=screen_otp_display if show_on_screen else None,
        email_warning=email_warning,
        cooldown_remaining=cooldown_remaining
    )


@app.route("/verify-phone", methods=["GET", "POST"])
def verify_phone():
    # Redirect legacy or cached phone verification to unified email verification
    return redirect(url_for("verify_email"))


@app.route("/otp/request", methods=["POST"])
@app.route("/otp/resend", methods=["POST"])
def api_otp_request():
    if "account_id" not in session:
        return jsonify({"ok": False, "error": "Authentication required."}), 401

    acc = current_account()
    if not acc:
        return jsonify({"ok": False, "error": "Account not found."}), 404

    purpose = (request.get_json(silent=True) or {}).get("purpose", "email_verify")
    if purpose not in ("email_verify", "booking"):
        return jsonify({"ok": False, "error": "Unsupported OTP purpose."}), 400

    ok, resp, status_code = issue_email_otp(acc.id, purpose=purpose, is_resend=True)
    if ok:
        _store_otp_session(acc.id, purpose, resp)

    return jsonify(resp), status_code


@app.route("/otp/verify", methods=["POST"])
def api_otp_verify():
    if "account_id" not in session:
        return jsonify({"ok": False, "error": "Authentication required."}), 401

    acc = current_account()
    if not acc:
        return jsonify({"ok": False, "error": "Account not found."}), 404

    data = request.get_json(silent=True) or {}
    code = data.get("code", "")
    purpose = data.get("purpose", "email_verify")
    if purpose not in ("email_verify", "booking"):
        return jsonify({"ok": False, "error": "Unsupported OTP purpose."}), 400

    ok, msg, status_code = verify_email_otp(acc.id, code, purpose=purpose)

    if ok:
        _clear_otp_session(purpose)
        if purpose == "booking":
            return jsonify({"ok": True, "message": msg}), 200
        if acc.role == "guardian":
            next_url = url_for("guardian_dashboard")
        else:
            next_url = (url_for("user_profile_setup" if acc.role == "user" else "captain_profile_setup")
                        if not acc.profile_completed else
                        url_for("user_dashboard" if acc.role == "user" else "captain_dashboard"))
        return jsonify({"ok": True, "message": msg, "next_url": next_url}), 200
    else:
        if status_code in (404, 410, 429, 403):
            _clear_otp_session(purpose)
        return jsonify({"ok": False, "error": msg}), status_code


# --------------------------------------------------------------------------
# Video upload endpoint (shared by user profile / captain profile / ride)
# --------------------------------------------------------------------------
@app.route("/upload-video/<kind>", methods=["POST"])
def upload_video(kind):
    if "account_id" not in session:
        return jsonify({"ok": False, "error": "not logged in"}), 401
    if kind not in VIDEO_SUBDIRS:
        return jsonify({"ok": False, "error": "invalid kind"}), 400

    blob = request.files.get("video")
    if not blob:
        return jsonify({"ok": False, "error": "no video received"}), 400

    subdir = VIDEO_SUBDIRS[kind]
    folder = os.path.join(app.config["UPLOAD_FOLDER"], subdir)
    os.makedirs(folder, exist_ok=True)

    orig_name = (blob.filename or "").lower()
    mime = (blob.mimetype or "").lower()
    ext = ".mp4" if (orig_name.endswith(".mp4") or "mp4" in mime) else ".webm"

    filename = f"{kind}_{session['account_id']}_{int(datetime.utcnow().timestamp())}{ext}"
    path = os.path.join(folder, filename)
    blob.save(path)

    rel_path = f"uploads/{subdir}/{filename}"
    return jsonify({"ok": True, "path": rel_path})


# --------------------------------------------------------------------------
# USER: profile setup
# --------------------------------------------------------------------------
@app.route("/user/profile-setup", methods=["GET", "POST"])
@login_required("user")
def user_profile_setup():
    acc = current_account()
    if request.method == "POST":
        video_path = request.form.get("video_path")
        if not video_path:
            flash("Please record your verification video before submitting.", "danger")
            return redirect(url_for("user_profile_setup"))

        acc.name = request.form.get("name", acc.name)
        acc.gender = request.form.get("gender", acc.gender)
        acc.profile_video_path = video_path
        acc.profile_completed = True
        acc.status = "pending"
        db.session.commit()

        flash("Profile submitted! An admin will review and approve your account shortly.", "success")
        return redirect(url_for("user_dashboard"))

    return render_template("user/profile_setup.html", acc=acc)


@app.route("/user/dashboard")
@login_required("user")
def user_dashboard():
    acc = current_account()
    ride_count = Ride.query.filter_by(user_id=acc.id, status="completed").count()
    active_ride = Ride.query.filter(
        Ride.user_id == acc.id, Ride.status.in_(["requested", "accepted", "ongoing"])
    ).order_by(Ride.created_at.desc()).first()
    if not active_ride:
        # Keep unresolved SOS ride visible even if the ride ended
        active_ride = Ride.query.filter(
            Ride.user_id == acc.id, Ride.sos_active.is_(True)
        ).order_by(Ride.created_at.desc()).first()
    active_safety = get_safety_summary(active_ride, app.config) if active_ride else None
    return render_template(
        "user/dashboard.html",
        acc=acc,
        ride_count=ride_count,
        active_ride=active_ride,
        active_safety=active_safety,
    )


@app.route("/user/link-accounts")
@login_required("user")
def user_link_accounts():
    acc = current_account()
    return render_template("user/link_accounts.html", acc=acc)


@app.route("/user/link-provider/<provider>", methods=["POST"])
@login_required("user")
def link_provider(provider):
    acc = current_account()
    phone = request.form.get("phone", "").strip()
    otp = request.form.get("otp", "").strip()

    if not phone or not otp:
        flash("Mobile number and OTP are required.", "danger")
        return redirect(url_for("user_link_accounts"))

    # In production, verify OTP with provider API or store active session token
    # For now, simulate authenticated session generation based on OTP
    import hashlib
    session_token = f"sess_{provider}_{hashlib.sha256((phone + otp).encode()).hexdigest()[:24]}"

    if provider == "uber":
        acc.uber_phone = phone
        acc.uber_token = session_token
    elif provider == "ola":
        acc.ola_phone = phone
        acc.ola_token = session_token
    elif provider == "rapido":
        acc.rapido_phone = phone
        acc.rapido_token = session_token
    else:
        flash("Invalid provider specified.", "danger")
        return redirect(url_for("user_link_accounts"))

    db.session.commit()
    flash(f"Successfully linked your {provider.capitalize()} account ({phone})! Live fares will now be pulled using your personal account.", "success")
    return redirect(url_for("user_link_accounts"))


@app.route("/user/unlink-provider/<provider>", methods=["POST"])
@login_required("user")
def unlink_provider(provider):
    acc = current_account()
    if provider == "uber":
        acc.uber_token = None
        acc.uber_phone = None
    elif provider == "ola":
        acc.ola_token = None
        acc.ola_phone = None
    elif provider == "rapido":
        acc.rapido_token = None
        acc.rapido_phone = None

    db.session.commit()
    flash(f"Disconnected your {provider.capitalize()} account. Comparison will now use fallback algorithmic estimates.", "info")
    return redirect(url_for("user_link_accounts"))


@app.route("/user/price-compare", methods=["GET", "POST"])
@login_required("user")
def price_compare():
    locations = AllowedLocation.query.order_by(AllowedLocation.name).all()
    result = None

    if request.method == "POST":
        pickup_id = request.form.get("pickup_id", type=int)
        drop_id = request.form.get("drop_id", type=int)
        vehicle_type = request.form.get("vehicle_type", "car")

        pickup = AllowedLocation.query.get(pickup_id)
        drop = AllowedLocation.query.get(drop_id)

        if not pickup or not drop or pickup.id == drop.id:
            flash("Choose two different valid locations.", "danger")
            return redirect(url_for("price_compare"))

        distance, duration_min, distance_source = road_distance_km(
            pickup.latitude, pickup.longitude,
            drop.latitude, drop.longitude, Config,
            pickup_name=pickup.name, drop_name=drop.name)
        ours, competitors, demand_info = build_price_comparison(
            distance, vehicle_type, Config,
            pickup_location=pickup, duration_min=duration_min)

        # Collect linked provider tokens for current user
        acc = current_account()
        user_tokens = {
            "uber": acc.uber_token if acc else None,
            "ola": acc.ola_token if acc else None,
            "rapido": acc.rapido_token if acc else None
        }

        # Query live fare aggregator service with linked tokens
        def _fallback(plat):
            return calc_competitor_fare(distance, vehicle_type, plat, Config, duration_min=duration_min)

        live_results = get_live_fares(
            pickup.latitude, pickup.longitude,
            drop.latitude, drop.longitude,
            distance, duration_min, vehicle_type,
            fallback_calc_fn=_fallback,
            user_tokens=user_tokens
        )

        links = {p: deep_link(p, pickup.name, pickup.latitude, pickup.longitude,
                               drop.name, drop.latitude, drop.longitude)
                 for p in competitors}

        result = {
            "pickup": pickup.name, "drop": drop.name, "distance": distance,
            "duration_min": duration_min,
            "pickup_id": pickup.id, "drop_id": drop.id,
            "distance_source": distance_source,
            "vehicle_type": vehicle_type, "ours": ours,
            "competitors": competitors, "demand_info": demand_info,
            "live_fares": live_results,
            "links": links,
        }

    return render_template("user/price_compare.html", locations=locations, result=result)


@app.route("/api/v1/fares/compare", methods=["GET", "POST"])
def api_fare_compare():
    """Mobile API endpoint for Flutter/React Native app to fetch unified fares."""
    data = request.get_json(silent=True) or request.args
    pickup_lat = float(data.get("pickup_lat", 16.5175))
    pickup_lng = float(data.get("pickup_lng", 80.6220))
    drop_lat = float(data.get("drop_lat", 16.5062))
    drop_lng = float(data.get("drop_lng", 80.6480))
    vehicle_type = data.get("vehicle_type", "car")

    distance, duration_min, dist_src = road_distance_km(
        pickup_lat, pickup_lng, drop_lat, drop_lng, Config
    )
    ours, competitors, demand_info = build_price_comparison(
        distance, vehicle_type, Config, duration_min=duration_min
    )

    def _fallback(plat):
        return calc_competitor_fare(distance, vehicle_type, plat, Config, duration_min=duration_min)

    live_results = get_live_fares(
        pickup_lat, pickup_lng, drop_lat, drop_lng,
        distance, duration_min, vehicle_type, fallback_calc_fn=_fallback
    )

    return jsonify({
        "status": "success",
        "distance_km": distance,
        "duration_min": duration_min,
        "vehicle_type": vehicle_type,
        "cabour_fare": ours,
        "competitors": live_results
    })


# --------------------------------------------------------------------------
# FCM Device Token Management APIs
# --------------------------------------------------------------------------
@app.route("/api/v1/fcm/register", methods=["POST"])
def api_fcm_register():
    """Registers or updates an FCM device token for the currently authenticated account."""
    data = request.get_json(silent=True) or {}
    token = (data.get("token") or "").strip()
    if not token:
        return jsonify({"ok": False, "error": "FCM token is required"}), 400

    platform = data.get("platform", "android")
    device_model = data.get("device_model")
    os_version = data.get("os_version")

    account_id = session.get("account_id")
    if not account_id:
        return jsonify({
            "ok": True,
            "status": "guest_received",
            "message": "Token recorded on device; will bind to account upon user login."
        }), 200

    # Upsert token
    device_token = DeviceToken.query.filter_by(token=token).first()
    if not device_token:
        device_token = DeviceToken(
            account_id=account_id,
            token=token,
            platform=platform,
            device_model=device_model,
            os_version=os_version
        )
        db.session.add(device_token)
    else:
        device_token.account_id = account_id
        device_token.platform = platform
        device_token.device_model = device_model
        device_token.os_version = os_version
        device_token.updated_at = datetime.utcnow()

    db.session.commit()
    return jsonify({
        "ok": True,
        "status": "registered",
        "account_id": account_id
    }), 200


@app.route("/api/v1/fcm/unregister", methods=["POST"])
def api_fcm_unregister():
    """Unregisters an FCM token when a user logs out."""
    data = request.get_json(silent=True) or {}
    token = (data.get("token") or "").strip()
    if token:
        DeviceToken.query.filter_by(token=token).delete()
        db.session.commit()
    return jsonify({"ok": True, "status": "unregistered"}), 200


@app.route("/api/v1/fcm/status", methods=["GET"])
def api_fcm_status():
    """Status check for Firebase push notification readiness."""
    configured = is_fcm_configured()
    token_count = DeviceToken.query.count()
    return jsonify({
        "ok": True,
        "firebase_admin_configured": configured,
        "registered_device_count": token_count,
        "server_time": datetime.utcnow().isoformat()
    }), 200



@app.route("/user/book", methods=["GET", "POST"])
@login_required("user")
def book_cab():
    acc = current_account()
    if acc.status != "approved" or acc.removed:
        flash("Your account must be admin-approved before booking a ride.", "warning")
        return redirect(url_for("user_dashboard"))

    locations = AllowedLocation.query.order_by(AllowedLocation.name).all()
    show_on_screen = bool(app.config.get("OTP_SHOW_ON_SCREEN", False))

    if request.method == "POST":
        stage = request.form.get("stage", "book")

        if stage == "send_otp":
            ok, resp, _status = issue_email_otp(acc.id, purpose="booking")
            if ok:
                _store_otp_session(acc.id, "booking", resp)
                if resp.get("email_sent"):
                    flash("Booking OTP sent to your registered email. Enter it below to confirm your booking.", "success")
                elif show_on_screen:
                    flash(
                        f"Booking OTP shown on screen. Email delivery unavailable ({resp.get('email_error') or 'error'}).",
                        "warning",
                    )
            else:
                flash(resp.get("error", "Could not generate booking OTP."), "danger")
            return redirect(url_for("book_cab"))

        # stage == "book" -> OTP must be verified before booking
        otp_code = request.form.get("otp", "").strip()
        pickup_name = request.form.get("pickup_name", "").strip()
        drop_name = request.form.get("drop_name", "").strip()
        vehicle_type = request.form.get("vehicle_type", "car")
        guardian_email = request.form.get("guardian_email", "").strip()
        video_path = request.form.get("video_path")

        otp_ok, otp_msg, otp_status = verify_email_otp(acc.id, otp_code, purpose="booking", consume=False)
        if not otp_ok:
            if otp_status in (404, 410, 429, 403):
                _clear_otp_session("booking")
            flash(otp_msg, "danger")
            return redirect(url_for("book_cab"))

        # Text fields, but only admin-listed place names are ever accepted -
        # anything else (typos, made-up places) is rejected here.
        pickup = AllowedLocation.query.filter_by(name=pickup_name).first()
        drop = AllowedLocation.query.filter_by(name=drop_name).first()

        if not pickup or not drop or pickup.id == drop.id:
            flash("Pickup and drop must be two different locations from our admin-approved list.", "danger")
            return redirect(url_for("book_cab"))
        if not video_path:
            flash("Please record your ride-start verification video.", "danger")
            return redirect(url_for("book_cab"))

        consumed_ok, consumed_msg, _ = verify_email_otp(acc.id, otp_code, purpose="booking", consume=True)
        if not consumed_ok:
            flash(consumed_msg, "danger")
            return redirect(url_for("book_cab"))

        _clear_otp_session("booking")

        distance, duration_min, _src = road_distance_km(
            pickup.latitude, pickup.longitude,
            drop.latitude, drop.longitude, Config,
            pickup_name=pickup.name, drop_name=drop.name)
        fare, _, _ = build_price_comparison(
            distance, vehicle_type, Config,
            pickup_location=pickup, duration_min=duration_min)

        ride = Ride(
            ride_code=Ride.new_code(),
            user_id=acc.id,
            pickup=pickup.name,
            drop=drop.name,
            vehicle_type=vehicle_type,
            guardian_email=guardian_email or None,
            tracking_token=new_tracking_token(),
            pre_ride_video_path=video_path,
            fare=fare,
            status="requested",
        )
        db.session.add(ride)
        db.session.commit()

        # Push notification to eligible captains via FCM
        try:
            notify_ride_requested(ride)
        except Exception as e:
            app.logger.warning(f"FCM notify_ride_requested error: {e}")

        if guardian_email or get_authorized_guardian_emails(ride):
            tracking_url = url_for("track_ride", token=ride.tracking_token, _external=True)
            email_results = send_tracking_activation_email(
                app.config, ride, tracking_url,
                extra_recipients=[guardian_email] if guardian_email else None,
            )
            db.session.commit()
            failed = [r for r in email_results if not r["ok"]]
            if failed and guardian_email:
                flash(f"Ride booked, but the guardian email could not be sent ({failed[0]['error']}).", "warning")

        flash(f"Ride booked! Your ride ID is {ride.ride_code}. Waiting for a captain to accept.", "success")
        return redirect(url_for("user_dashboard"))

    _active_booking_otp, cooldown_remaining = _get_active_otp_state(acc.id, "booking")
    booking_otp = session.get("booking_screen_otp") if show_on_screen else None
    booking_email_warning = session.get("booking_email_warning")

    return render_template(
        "user/book_cab.html",
        acc=acc,
        locations=locations,
        show_on_screen=show_on_screen,
        booking_otp=booking_otp,
        email_warning=booking_email_warning,
        cooldown_remaining=cooldown_remaining,
    )


def _authorize_token_tracking(ride):
    """Validate tracking token access without leaking guardian info."""
    acc = current_account()
    if acc:
        if acc.role == "admin":
            return True
        if acc.role == "user" and ride.user_id == acc.id:
            return True
        if acc.role == "captain" and ride.captain_id == acc.id:
            return True
        if acc.role == "guardian":
            return is_guardian_authorized_for_ride(acc, ride)
        return False
    return True


@app.route("/track/<token>")
def track_ride(token):
    if not token or len(token.strip()) < 12:
        abort(404)
    ride = Ride.query.filter_by(tracking_token=token).first_or_404()
    if not _authorize_token_tracking(ride):
        abort(403)
    acc = current_account()
    can_trigger_sos = bool(
        acc
        and ((acc.role == "user" and ride.user_id == acc.id) or (acc.role == "captain" and ride.captain_id == acc.id))
        and ride.status in ("accepted", "ongoing")
    )
    safety = get_safety_summary(ride, app.config)
    return render_template("user/track.html", ride=ride, safety=safety, can_trigger_sos=can_trigger_sos)


def _live_payload(ride, include_safety=True):
    gps_status, gps_age = get_gps_freshness(ride, app.config)
    show = ride.live_visible_to_user and ride.status in ("accepted", "ongoing", "completed")
    if not show or ride.live_lat is None or ride.live_lng is None:
        payload = {
            "visible": False,
            "gps_status": gps_status,
            "gps_age_seconds": gps_age,
            "status": ride.status,
        }
    else:
        payload = {
            "visible": True,
            "lat": ride.live_lat,
            "lng": ride.live_lng,
            "updated_at": ride.live_updated_at.strftime("%H:%M:%S") if ride.live_updated_at else None,
            "status": ride.status,
            "gps_status": gps_status,
            "gps_age_seconds": gps_age,
        }
    if include_safety:
        payload["safety"] = get_safety_summary(ride, app.config)
    return payload


@app.route("/track/<token>/live")
def track_ride_live(token):
    if not token or len(token.strip()) < 12:
        abort(404)
    ride = Ride.query.filter_by(tracking_token=token).first_or_404()
    if not _authorize_token_tracking(ride):
        return jsonify({"ok": False, "error": "unauthorized"}), 403
    return jsonify(_live_payload(ride))


@app.route("/user/rides/<int:ride_id>/live")
@login_required("user")
def user_ride_live(ride_id):
    acc = current_account()
    ride = Ride.query.filter_by(id=ride_id, user_id=acc.id).first_or_404()
    return jsonify(_live_payload(ride))


@app.route("/user/rides/<int:ride_id>")
@login_required("user")
def user_ride_detail(ride_id):
    acc = current_account()
    ride = Ride.query.filter_by(id=ride_id, user_id=acc.id).first_or_404()
    pickup_loc = AllowedLocation.query.filter_by(name=ride.pickup).first()
    safety = get_safety_summary(ride, app.config)
    return render_template("user/ride_live.html", ride=ride, pickup_loc=pickup_loc, safety=safety)


@app.route("/user/rides/<int:ride_id>/cancel", methods=["POST"])
@login_required("user")
def user_cancel_ride(ride_id):
    acc = current_account()
    ride = Ride.query.filter_by(id=ride_id, user_id=acc.id).first_or_404()
    if ride.status not in ("requested", "accepted"):
        flash("Only requested or accepted rides can be cancelled.", "warning")
        return redirect(url_for("user_ride_detail", ride_id=ride.id))
    ride.status = "cancelled"
    resolve_stops_for_ride(ride, reason="ride_cancelled", actor=acc)
    db.session.commit()
    flash(f"Ride {ride.ride_code} has been cancelled.", "info")
    return redirect(url_for("user_dashboard"))


@app.route("/user/guardians", methods=["GET", "POST"])
@login_required("user")
def user_guardians():
    acc = current_account()
    if not acc.guardian_link_code:
        acc.guardian_link_code = generate_guardian_link_code()
        db.session.commit()

    if request.method == "POST":
        g_name = request.form.get("guardian_name", "").strip()
        g_email = request.form.get("guardian_email", "").strip().lower()
        g_phone = normalize_indian_phone(request.form.get("guardian_phone", "").strip())

        if not g_name or not g_email or "@" not in g_email:
            flash("Valid guardian name and email are required.", "danger")
            return redirect(url_for("user_guardians"))
        if not is_valid_indian_phone(g_phone):
            flash("Enter a valid 10-digit Indian mobile number for the guardian.", "danger")
            return redirect(url_for("user_guardians"))
        if g_email == (acc.email or "").strip().lower():
            flash("You cannot add your own email as your guardian.", "danger")
            return redirect(url_for("user_guardians"))

        existing = GuardianLink.query.filter(
            GuardianLink.rider_id == acc.id,
            db.func.lower(GuardianLink.guardian_email) == g_email,
        ).first()

        guardian_acc = Account.query.filter(
            Account.role == "guardian",
            db.func.lower(Account.email) == g_email,
            Account.removed.is_(False),
        ).first()

        if existing:
            existing.guardian_name = g_name
            existing.guardian_phone = g_phone
            existing.status = "active"
            existing.revoked_at = None
            existing.approved_at = datetime.utcnow()
            if guardian_acc and guardian_acc.email_verified:
                existing.guardian_id = guardian_acc.id
        else:
            lnk = GuardianLink(
                rider_id=acc.id,
                guardian_id=guardian_acc.id if (guardian_acc and guardian_acc.email_verified) else None,
                guardian_name=g_name,
                guardian_email=g_email,
                guardian_phone=g_phone,
                link_code=acc.guardian_link_code,
                status="active",
                initiated_by="rider",
                approved_at=datetime.utcnow(),
            )
            db.session.add(lnk)

        db.session.commit()
        flash(f"Guardian {g_name} ({g_email}) linked to your account.", "success")
        return redirect(url_for("user_guardians"))

    active_links = GuardianLink.query.filter_by(rider_id=acc.id, status="active").order_by(GuardianLink.created_at.desc()).all()
    pending_links = GuardianLink.query.filter_by(rider_id=acc.id, status="pending").order_by(GuardianLink.created_at.desc()).all()
    revoked_links = GuardianLink.query.filter_by(rider_id=acc.id, status="revoked").order_by(GuardianLink.created_at.desc()).all()
    return render_template(
        "user/guardians.html",
        acc=acc,
        active_links=active_links,
        pending_links=pending_links,
        revoked_links=revoked_links,
    )


@app.route("/user/guardians/<int:link_id>/approve", methods=["POST"])
@login_required("user")
def user_approve_guardian(link_id):
    acc = current_account()
    lnk = GuardianLink.query.filter_by(id=link_id, rider_id=acc.id).first_or_404()
    lnk.status = "active"
    lnk.approved_at = datetime.utcnow()
    lnk.revoked_at = None
    db.session.commit()
    flash(f"Guardian link for {lnk.guardian_email} approved.", "success")
    return redirect(url_for("user_guardians"))


@app.route("/user/guardians/<int:link_id>/revoke", methods=["POST"])
@login_required("user")
def user_revoke_guardian(link_id):
    acc = current_account()
    lnk = GuardianLink.query.filter_by(id=link_id, rider_id=acc.id).first_or_404()
    lnk.status = "revoked"
    lnk.revoked_at = datetime.utcnow()
    db.session.commit()
    flash(f"Guardian access for {lnk.guardian_email} revoked.", "info")
    return redirect(url_for("user_guardians"))


@app.route("/user/rides/<int:ride_id>/hide-location", methods=["POST"])
@login_required("user")
def user_hide_live_location(ride_id):
    """Lets the rider turn off their own visibility into the (now frozen)
    live location after the ride is completed."""
    acc = current_account()
    ride = Ride.query.filter_by(id=ride_id, user_id=acc.id).first_or_404()
    if ride.status != "completed":
        flash("Live location can only be turned off after the ride is completed.", "warning")
        return redirect(url_for("user_history"))
    ride.live_visible_to_user = False
    db.session.commit()
    flash("Live location for this ride has been hidden.", "success")
    return redirect(url_for("user_history"))


@app.route("/user/history")
@login_required("user")
def user_history():
    acc = current_account()
    rides = Ride.query.filter_by(user_id=acc.id).order_by(Ride.created_at.desc()).all()
    return render_template("user/history.html", rides=rides)


@app.route("/user/history/download")
@login_required("user")
def user_history_download():
    acc = current_account()
    rides = Ride.query.filter_by(user_id=acc.id).order_by(Ride.created_at.desc()).all()
    return _rides_to_csv(rides, f"my_ride_history_{acc.id}.csv")


@app.route("/user/feedback/<int:ride_id>", methods=["GET", "POST"])
@login_required("user")
def feedback(ride_id):
    acc = current_account()
    ride = Ride.query.filter_by(id=ride_id, user_id=acc.id).first_or_404()

    if request.method == "POST":
        rating = request.form.get("rating", type=int)
        comments = request.form.get("comments", "")

        fb = Feedback(ride_id=ride.id, user_id=acc.id, rating=rating, comments=comments)
        db.session.add(fb)
        db.session.commit()
        flash("Thanks! Your feedback has been recorded.", "success")
        return redirect(url_for("user_history"))

    return render_template("user/feedback.html", ride=ride)


# --------------------------------------------------------------------------
# CAPTAIN
# --------------------------------------------------------------------------
@app.route("/captain/profile-setup", methods=["GET", "POST"])
@login_required("captain")
def captain_profile_setup():
    acc = current_account()
    if request.method == "POST":
        video_path = request.form.get("video_path")
        if not video_path:
            flash("Please record your verification video before submitting.", "danger")
            return redirect(url_for("captain_profile_setup"))

        acc.name = request.form.get("name", acc.name)
        acc.gender = request.form.get("gender", acc.gender)
        acc.vehicle_type = request.form.get("vehicle_type")
        acc.vehicle_number = request.form.get("vehicle_number")
        acc.license_number = request.form.get("license_number")
        acc.profile_video_path = video_path
        acc.profile_completed = True
        acc.status = "pending"
        db.session.commit()

        flash("Profile submitted! An admin will review and approve your account shortly.", "success")
        return redirect(url_for("captain_dashboard"))

    return render_template("captain/profile_setup.html", acc=acc)


@app.route("/captain/dashboard")
@login_required("captain")
def captain_dashboard():
    acc = current_account()
    completed = Ride.query.filter_by(captain_id=acc.id, status="completed").count()
    my_active = Ride.query.filter(
        Ride.captain_id == acc.id, Ride.status.in_(["accepted", "ongoing"])
    ).order_by(Ride.created_at.desc()).first()
    if not my_active:
        my_active = Ride.query.filter(
            Ride.captain_id == acc.id, Ride.sos_active.is_(True)
        ).order_by(Ride.created_at.desc()).first()
    safety_summary = get_safety_summary(my_active, app.config) if my_active else None
    return render_template(
        "captain/dashboard.html",
        acc=acc,
        completed=completed,
        my_active=my_active,
        safety_summary=safety_summary,
    )


@app.route("/captain/rides")
@login_required("captain")
def captain_rides():
    acc = current_account()
    if acc.status != "approved" or acc.removed:
        flash("Your account must be admin-approved before accepting rides.", "warning")
        return redirect(url_for("captain_dashboard"))

    query = Ride.query.filter_by(status="requested", vehicle_type=acc.vehicle_type)

    # Gender-based matching only applies to bikes.
    if acc.vehicle_type == "bike":
        query = query.join(Account, Ride.user_id == Account.id).filter(Account.gender == acc.gender)

    open_rides = query.order_by(Ride.created_at.asc()).all()

    my_active = Ride.query.filter(
        Ride.captain_id == acc.id, Ride.status.in_(["accepted", "ongoing"])
    ).first()

    active_pickup_loc = None
    safety_summary = None
    if my_active:
        active_pickup_loc = AllowedLocation.query.filter_by(name=my_active.pickup).first()
        safety_summary = get_safety_summary(my_active, app.config)

    return render_template(
        "captain/ride_request.html",
        rides=open_rides,
        my_active=my_active,
        active_pickup_loc=active_pickup_loc,
        safety_summary=safety_summary,
        stop_reasons=CAPTAIN_STOP_REASONS,
        acc=acc,
    )


@app.route("/captain/rides/<int:ride_id>/accept", methods=["POST"])
@login_required("captain")
def captain_accept_ride(ride_id):
    acc = current_account()
    ride = Ride.query.get_or_404(ride_id)
    video_path = request.form.get("video_path")

    if ride.status != "requested":
        flash("This ride is no longer available.", "warning")
        return redirect(url_for("captain_rides"))
    if not video_path:
        flash("Please record your verification video before accepting.", "danger")
        return redirect(url_for("captain_rides"))
    if acc.vehicle_type == "bike" and ride.user.gender != acc.gender:
        flash("This ride is reserved for a captain matching the rider's gender.", "danger")
        return redirect(url_for("captain_rides"))

    ride.captain_id = acc.id
    ride.captain_accept_video_path = video_path
    ride.status = "accepted"
    # seed the live point at the pickup location so the tracking page has
    # something to show immediately; the captain's browser then overwrites
    # this continuously via /captain/rides/<id>/live
    pickup_loc = AllowedLocation.query.filter_by(name=ride.pickup).first()
    if pickup_loc:
        ride.live_lat, ride.live_lng = pickup_loc.latitude, pickup_loc.longitude
        ride.live_updated_at = datetime.utcnow()
    db.session.commit()

    # Push notification to rider via FCM
    try:
        notify_ride_accepted(ride)
    except Exception as e:
        app.logger.warning(f"FCM notify_ride_accepted error: {e}")

    flash(f"Ride {ride.ride_code} accepted!", "success")
    return redirect(url_for("captain_rides"))


@app.route("/captain/rides/<int:ride_id>/start", methods=["POST"])
@login_required("captain")
def captain_start_ride(ride_id):
    acc = current_account()
    ride = Ride.query.filter_by(id=ride_id, captain_id=acc.id).first_or_404()
    if ride.status != "accepted":
        flash("Ride cannot be started in its current state.", "warning")
        return redirect(url_for("captain_rides"))

    now = datetime.utcnow()
    ride.status = "ongoing"
    if not ride.tracking_token:
        ride.tracking_token = new_tracking_token()
    if ride.live_lat is not None and ride.live_lng is not None:
        ride.stop_ref_lat = ride.live_lat
        ride.stop_ref_lng = ride.live_lng
    ride.stop_started_at = now
    db.session.commit()

    try:
        notify_ride_started(ride)
    except Exception as e:
        app.logger.warning(f"FCM notify_ride_started error: {e}")

    if get_authorized_guardian_emails(ride):
        try:
            tracking_url = url_for("track_ride", token=ride.tracking_token, _external=True)
            send_tracking_activation_email(app.config, ride, tracking_url, event_time=now)
            db.session.commit()
        except Exception as e:
            app.logger.warning(f"Guardian tracking email error on start: {e}")

    return redirect(url_for("captain_rides"))


@app.route("/captain/rides/<int:ride_id>/live", methods=["POST"])
@login_required("captain")
def captain_push_live_location(ride_id):
    """Captain's browser calls this repeatedly (via geolocation.watchPosition)
    while a ride is accepted/ongoing, to keep the live tracking point fresh
    and run unexpected stop detection."""
    acc = current_account()
    ride = Ride.query.filter_by(id=ride_id, captain_id=acc.id).first_or_404()
    if ride.status not in ("accepted", "ongoing"):
        return jsonify({"ok": False, "error": "ride not active"}), 400

    data = request.get_json(silent=True) or {}
    lat = data.get("lat")
    lng = data.get("lng")
    if lat is None or lng is None:
        return jsonify({"ok": False, "error": "lat/lng required"}), 400

    result = process_location_update(ride, float(lat), float(lng), app.config)

    if result.get("status") == "unexpected_stop_detected" and result.get("event") is not None:
        stop_event = result["event"]
        if not ride.tracking_token:
            ride.tracking_token = new_tracking_token()
        tracking_url = url_for("track_ride", token=ride.tracking_token, _external=True)
        try:
            send_unexpected_stop_email(app.config, ride, stop_event, tracking_url)
        except Exception as e:
            app.logger.warning(f"Unexpected stop email error: {e}")
        try:
            notify_unexpected_stop(ride, stop_event)
        except Exception as e:
            app.logger.warning(f"FCM notify_unexpected_stop error: {e}")

    db.session.commit()
    summary = get_safety_summary(ride, app.config)
    return jsonify({"ok": True, "result": result.get("status"), "safety": summary})


@app.route("/captain/rides/<int:ride_id>/complete", methods=["POST"])
@login_required("captain")
def captain_complete_ride(ride_id):
    acc = current_account()
    ride = Ride.query.filter_by(id=ride_id, captain_id=acc.id).first_or_404()
    ride.payment_method = request.form.get("payment_method", "cash")
    ride.payment_done = True
    ride.status = "completed"
    ride.completed_at = datetime.utcnow()
    resolve_stops_for_ride(ride, reason="ride_completed", actor=acc, now=ride.completed_at)
    db.session.commit()

    try:
        notify_ride_completed(ride)
    except Exception as e:
        app.logger.warning(f"FCM notify_ride_completed error: {e}")
    flash(f"Ride {ride.ride_code} completed. Payment marked as {ride.payment_method.upper()}.", "success")
    return redirect(url_for("captain_dashboard"))


@app.route("/captain/history")
@login_required("captain")
def captain_history():
    acc = current_account()
    rides = Ride.query.filter_by(captain_id=acc.id).order_by(Ride.created_at.desc()).all()
    return render_template("captain/history.html", rides=rides)


@app.route("/captain/history/download")
@login_required("captain")
def captain_history_download():
    acc = current_account()
    rides = Ride.query.filter_by(captain_id=acc.id).order_by(Ride.created_at.desc()).all()
    return _rides_to_csv(rides, f"my_captain_history_{acc.id}.csv")


# --------------------------------------------------------------------------
# GUARDIAN DASHBOARD & AUTHORIZED TRACKING
# --------------------------------------------------------------------------
def _require_verified_guardian(is_api=False):
    if "account_id" not in session:
        if is_api:
            return None, (jsonify({"ok": False, "error": "Authentication required."}), 401)
        flash("Please log in first.", "warning")
        return None, redirect(url_for("login"))

    acc = current_account()
    if not acc or acc.removed:
        session.clear()
        if is_api:
            return None, (jsonify({"ok": False, "error": "Account unavailable."}), 403)
        return None, redirect(url_for("login"))

    if acc.role != "guardian":
        if is_api:
            return None, (jsonify({"ok": False, "error": "Guardian access required."}), 403)
        abort(403)

    if not acc.email_verified:
        if is_api:
            return None, (jsonify({"ok": False, "error": "Guardian email must be verified via OTP."}), 403)
        flash("Please verify your email via OTP before accessing the Guardian Dashboard.", "warning")
        return None, redirect(url_for("verify_email"))

    return acc, None


def _guardian_authorized_rides_query(acc):
    email_lower = (acc.email or "").strip().lower()
    active_links = GuardianLink.query.filter(
        GuardianLink.status == "active",
        db.or_(
            GuardianLink.guardian_id == acc.id,
            db.func.lower(GuardianLink.guardian_email) == email_lower,
        ),
    ).all()
    linked_rider_ids = [lnk.rider_id for lnk in active_links]

    revoked_rider_ids = {
        lnk.rider_id
        for lnk in GuardianLink.query.filter(
            GuardianLink.status == "revoked",
            db.or_(
                GuardianLink.guardian_id == acc.id,
                db.func.lower(GuardianLink.guardian_email) == email_lower,
            ),
        ).all()
    }

    conds = [db.func.lower(Ride.guardian_email) == email_lower]
    if linked_rider_ids:
        conds.append(Ride.user_id.in_(linked_rider_ids))

    query = Ride.query.filter(db.or_(*conds))
    if revoked_rider_ids:
        # Revoked riders remain excluded unless re-linked via an active link
        excluded_ids = [rid for rid in revoked_rider_ids if rid not in linked_rider_ids]
        if excluded_ids:
            query = query.filter(~Ride.user_id.in_(excluded_ids))
    return query, active_links


@app.route("/guardian/dashboard")
def guardian_dashboard():
    acc, err_resp = _require_verified_guardian(is_api=False)
    if err_resp:
        return err_resp

    rides_query, active_links = _guardian_authorized_rides_query(acc)
    linked_riders = []
    seen_rider_ids = set()
    for lnk in active_links:
        if lnk.rider and lnk.rider.id not in seen_rider_ids:
            seen_rider_ids.add(lnk.rider.id)
            linked_riders.append(lnk.rider)

    email_lower = (acc.email or "").strip().lower()
    pending_links = GuardianLink.query.filter(
        GuardianLink.status == "pending",
        db.or_(
            GuardianLink.guardian_id == acc.id,
            db.func.lower(GuardianLink.guardian_email) == email_lower,
        ),
    ).order_by(GuardianLink.created_at.desc()).all()

    active_rides = rides_query.filter(
        db.or_(
            Ride.status.in_(["requested", "accepted", "ongoing"]),
            Ride.sos_active.is_(True),
        )
    ).order_by(Ride.created_at.desc()).all()

    past_rides = rides_query.filter(
        Ride.status.in_(["completed", "cancelled"]),
        Ride.sos_active.is_(False),
    ).order_by(Ride.created_at.desc()).limit(25).all()

    all_authorized_ride_ids = [r.id for r in rides_query.all()]
    sos_history = []
    stop_history = []
    if all_authorized_ride_ids:
        sos_history = SOSAlert.query.filter(
            SOSAlert.ride_id.in_(all_authorized_ride_ids)
        ).order_by(SOSAlert.created_at.desc()).limit(30).all()
        stop_history = UnexpectedStop.query.filter(
            UnexpectedStop.ride_id.in_(all_authorized_ride_ids)
        ).order_by(UnexpectedStop.detected_at.desc()).limit(30).all()

    safety_summaries = {r.id: get_safety_summary(r, app.config) for r in active_rides}

    return render_template(
        "guardian/dashboard.html",
        acc=acc,
        linked_riders=linked_riders,
        pending_links=pending_links,
        active_rides=active_rides,
        past_rides=past_rides,
        safety_summaries=safety_summaries,
        sos_history=sos_history,
        stop_history=stop_history,
    )


@app.route("/guardian/link-rider", methods=["POST"])
def guardian_link_rider():
    acc, err_resp = _require_verified_guardian(is_api=False)
    if err_resp:
        return err_resp

    rider_email = request.form.get("rider_email", "").strip().lower()
    link_code = request.form.get("link_code", "").strip().upper()
    if not rider_email:
        flash("Please enter the rider's registered email.", "danger")
        return redirect(url_for("guardian_dashboard"))

    rider = Account.query.filter(
        Account.role == "user",
        db.func.lower(Account.email) == rider_email,
        Account.removed.is_(False),
    ).first()
    if not rider:
        flash("No active rider account found for that email.", "danger")
        return redirect(url_for("guardian_dashboard"))

    existing = GuardianLink.query.filter(
        GuardianLink.rider_id == rider.id,
        db.func.lower(GuardianLink.guardian_email) == (acc.email or "").strip().lower(),
    ).first()

    code_matched = bool(link_code and rider.guardian_link_code and link_code == rider.guardian_link_code.upper())
    now = datetime.utcnow()

    if existing:
        existing.guardian_id = acc.id
        existing.guardian_name = acc.name
        existing.guardian_phone = acc.phone
        if code_matched or existing.status == "active":
            existing.status = "active"
            existing.approved_at = existing.approved_at or now
            existing.revoked_at = None
            flash(f"Linked securely to rider {rider.name}!", "success")
        else:
            existing.status = "pending"
            existing.initiated_by = "guardian"
            flash(f"Link request sent to {rider.name}. Waiting for rider approval.", "info")
    else:
        lnk = GuardianLink(
            rider_id=rider.id,
            guardian_id=acc.id,
            guardian_name=acc.name,
            guardian_email=(acc.email or "").strip().lower(),
            guardian_phone=acc.phone,
            link_code=link_code or None,
            status="active" if code_matched else "pending",
            initiated_by="guardian",
            approved_at=now if code_matched else None,
        )
        db.session.add(lnk)
        if code_matched:
            flash(f"Verified link code! You are now linked to rider {rider.name}.", "success")
        else:
            flash(f"Link request sent to {rider.name}. The rider must approve your request before you can monitor their rides.", "info")

    db.session.commit()
    return redirect(url_for("guardian_dashboard"))


@app.route("/guardian/rides/<int:ride_id>/track")
def guardian_track_ride(ride_id):
    acc, err_resp = _require_verified_guardian(is_api=False)
    if err_resp:
        return err_resp

    ride = Ride.query.get_or_404(ride_id)
    if not is_guardian_authorized_for_ride(acc, ride):
        abort(403)

    safety = get_safety_summary(ride, app.config)
    stop_events = UnexpectedStop.query.filter_by(ride_id=ride.id).order_by(UnexpectedStop.detected_at.desc()).all()
    sos_events = SOSAlert.query.filter_by(ride_id=ride.id).order_by(SOSAlert.created_at.desc()).all()
    return render_template(
        "guardian/track.html",
        acc=acc,
        ride=ride,
        safety=safety,
        stop_events=stop_events,
        sos_events=sos_events,
    )


@app.route("/guardian/rides/<int:ride_id>/live")
def guardian_ride_live(ride_id):
    acc, err_resp = _require_verified_guardian(is_api=True)
    if err_resp:
        return err_resp

    ride = Ride.query.get_or_404(ride_id)
    if not is_guardian_authorized_for_ride(acc, ride):
        return jsonify({"ok": False, "error": "forbidden"}), 403
    return jsonify(_live_payload(ride))


@app.route("/api/guardian/dashboard-data")
def api_guardian_dashboard_data():
    acc, err_resp = _require_verified_guardian(is_api=True)
    if err_resp:
        return err_resp

    rides_query, _links = _guardian_authorized_rides_query(acc)
    active_rides = rides_query.filter(
        Ride.status.in_(["requested", "accepted", "ongoing"])
    ).order_by(Ride.created_at.desc()).all()

    return jsonify({
        "ok": True,
        "rides": [
            {
                "id": r.id,
                "ride_code": r.ride_code,
                "pickup": r.pickup,
                "drop": r.drop,
                "status": r.status,
                "safety": get_safety_summary(r, app.config),
            }
            for r in active_rides
        ],
    })


# --------------------------------------------------------------------------
# SAFETY APIs: SOS, UNEXPECTED STOP, GPS & AUDIT
# --------------------------------------------------------------------------
def _authorize_safety_reader(ride, token=None):
    acc = current_account()
    if acc:
        if acc.role == "admin":
            return True
        if acc.role == "user" and ride.user_id == acc.id:
            return True
        if acc.role == "captain" and ride.captain_id == acc.id:
            return True
        if acc.role == "guardian" and is_guardian_authorized_for_ride(acc, ride):
            return True
    if token and ride.tracking_token and token == ride.tracking_token:
        return True
    return False


@app.route("/api/rides/<int:ride_id>/safety-status")
def ride_safety_status(ride_id):
    ride = Ride.query.get_or_404(ride_id)
    token = request.args.get("token")
    if not _authorize_safety_reader(ride, token=token):
        return jsonify({"ok": False, "error": "unauthorized"}), 403
    summary = get_safety_summary(ride, app.config)
    return jsonify({"ok": True, "safety": summary})


@app.route("/api/rides/<int:ride_id>/sos", methods=["POST"])
def trigger_sos(ride_id):
    """Activate Emergency SOS for an active ride (Rider or Captain)."""
    if "account_id" not in session:
        return jsonify({"ok": False, "error": "not logged in"}), 401
    acc = current_account()
    if not acc or acc.removed:
        return jsonify({"ok": False, "error": "account unavailable"}), 403

    ride = Ride.query.get_or_404(ride_id)
    is_rider = (acc.role == "user" and ride.user_id == acc.id)
    is_captain = (acc.role == "captain" and ride.captain_id == acc.id)

    if not (is_rider or is_captain):
        return jsonify({"ok": False, "error": "forbidden: not authorized for this ride"}), 403

    if ride.status not in ("accepted", "ongoing"):
        return jsonify({"ok": False, "error": "SOS can only be activated for an active ride"}), 400

    # Prevent duplicate active/acknowledged SOS alerts on the same ride
    existing_active = SOSAlert.query.filter(
        SOSAlert.ride_id == ride.id,
        SOSAlert.status.in_(["active", "acknowledged"]),
    ).first()
    if existing_active or ride.sos_active:
        summary = get_safety_summary(ride, app.config)
        return jsonify({
            "ok": True,
            "already_active": True,
            "message": "SOS alert is already active for this ride.",
            "safety": summary,
        }), 200

    data = request.get_json(silent=True) or request.form
    lat_raw = data.get("lat")
    lng_raw = data.get("lng")
    triggered_by = "rider" if is_rider else "captain"
    notes = (data.get("notes") or f"SOS triggered by {triggered_by.capitalize()} ({acc.name})").strip()[:255]

    now = datetime.utcnow()
    if lat_raw is not None and lng_raw is not None and str(lat_raw) != "" and str(lng_raw) != "":
        ride.live_lat = float(lat_raw)
        ride.live_lng = float(lng_raw)
        ride.live_updated_at = now

    if not ride.tracking_token:
        ride.tracking_token = new_tracking_token()

    ride.sos_active = True
    ride.sos_triggered_by = triggered_by
    ride.sos_triggered_at = now
    ride.sos_resolved_at = None
    ride.sos_notes = notes

    sos_alert = SOSAlert(
        ride_id=ride.id,
        triggered_by=triggered_by,
        account_id=acc.id,
        latitude=ride.live_lat,
        longitude=ride.live_lng,
        status="active",
        source="sos_button",
        created_at=now,
        notes=notes,
    )
    db.session.add(sos_alert)
    db.session.flush()

    log_emergency_action(
        ride_id=ride.id,
        action="SOS_TRIGGERED",
        actor=acc,
        actor_role=triggered_by,
        sos_alert_id=sos_alert.id,
        details=notes,
        lat=ride.live_lat,
        lng=ride.live_lng,
        now=now,
    )

    tracking_url = url_for("track_ride", token=ride.tracking_token, _external=True)
    email_results = []
    email_exception = None
    try:
        email_results = send_sos_activated_email(app.config, ride, sos_alert, tracking_url, event_time=now) or []
    except Exception as e:
        email_exception = str(e)
        app.logger.warning(f"Guardian SOS email error: {e}")

    db.session.commit()

    try:
        notify_sos_alert(ride, triggered_by, notes, sos_alert=sos_alert)
    except Exception as e:
        app.logger.warning(f"FCM notify_sos_alert error: {e}")

    sent_emails = [r["email"] for r in email_results if r.get("ok")]
    failed_emails = [r for r in email_results if not r.get("ok")]
    email_warning = None
    if email_exception:
        email_warning = f"Guardian email failed: {email_exception}"
    elif failed_emails and not sent_emails:
        email_warning = f"Guardian email could not be sent ({failed_emails[0].get('error') or 'delivery error'})."
    elif not email_results:
        email_warning = "No guardian email is linked to this ride."

    summary = get_safety_summary(ride, app.config)
    resp_message = f"🚨 SOS Emergency Activated by {triggered_by.capitalize()}!"
    if sent_emails:
        resp_message += f" Guardian alerted ({', '.join(sent_emails)})."
    elif email_warning:
        resp_message += f" Note: {email_warning}"

    return jsonify({
        "ok": True,
        "already_active": False,
        "sos_alert_id": sos_alert.id,
        "email_sent": bool(sent_emails),
        "email_recipients": sent_emails,
        "email_errors": [r.get("error") for r in failed_emails if r.get("error")],
        "email_warning": email_warning,
        "message": resp_message,
        "safety": summary,
    })


@app.route("/api/rides/<int:ride_id>/sos/cancel-countdown", methods=["POST"])
def cancel_sos_countdown(ride_id):
    """Audit accidental SOS trigger cancelled during the 5-second countdown."""
    if "account_id" not in session:
        return jsonify({"ok": False, "error": "not logged in"}), 401
    acc = current_account()
    ride = Ride.query.get_or_404(ride_id)

    is_rider = (acc.role == "user" and ride.user_id == acc.id)
    is_captain = (acc.role == "captain" and ride.captain_id == acc.id)
    if not (is_rider or is_captain):
        return jsonify({"ok": False, "error": "forbidden"}), 403

    log_emergency_action(
        ride_id=ride.id,
        action="SOS_COUNTDOWN_CANCELLED",
        actor=acc,
        actor_role="rider" if is_rider else "captain",
        details="User cancelled SOS during the 5-second countdown.",
        lat=ride.live_lat,
        lng=ride.live_lng,
    )
    db.session.commit()
    return jsonify({"ok": True, "message": "SOS countdown cancelled."})


@app.route("/api/rides/<int:ride_id>/sos/acknowledge", methods=["POST"])
def acknowledge_sos(ride_id):
    """Acknowledge an active SOS alert (administrator only)."""
    if "account_id" not in session:
        return jsonify({"ok": False, "error": "not logged in"}), 401
    acc = current_account()
    if not acc or acc.role != "admin":
        return jsonify({"ok": False, "error": "admin authorization required"}), 403
    ride = Ride.query.get_or_404(ride_id)

    active_alerts = SOSAlert.query.filter_by(ride_id=ride.id, status="active").all()
    if not active_alerts:
        return jsonify({"ok": False, "error": "No unacknowledged active SOS alert found."}), 404

    now = datetime.utcnow()
    for a in active_alerts:
        a.status = "acknowledged"
    log_emergency_action(
        ride_id=ride.id,
        action="SOS_ACKNOWLEDGED",
        actor=acc,
        actor_role="admin",
        sos_alert_id=active_alerts[0].id,
        details=f"SOS acknowledged by administrator {acc.name}.",
        lat=ride.live_lat,
        lng=ride.live_lng,
        now=now,
    )
    db.session.commit()
    summary = get_safety_summary(ride, app.config)
    return jsonify({"ok": True, "message": "SOS alert marked as acknowledged.", "safety": summary})


@app.route("/api/rides/<int:ride_id>/sos/resolve", methods=["POST"])
def resolve_sos(ride_id):
    """Resolve active or acknowledged SOS alert (authorized rider, assigned captain, or admin)."""
    if "account_id" not in session:
        return jsonify({"ok": False, "error": "not logged in"}), 401
    acc = current_account()
    ride = Ride.query.get_or_404(ride_id)

    is_rider = (acc.role == "user" and ride.user_id == acc.id)
    is_captain = (acc.role == "captain" and ride.captain_id == acc.id)
    is_admin = (acc.role == "admin")
    if not (is_rider or is_captain or is_admin):
        return jsonify({"ok": False, "error": "forbidden"}), 403

    data = request.get_json(silent=True) or request.form
    resolution_note = (data.get("resolution_note") or data.get("note") or "Situation verified and resolved.").strip()

    now = datetime.utcnow()
    ride.sos_active = False
    ride.sos_resolved_at = now

    active_alerts = SOSAlert.query.filter(
        SOSAlert.ride_id == ride.id,
        SOSAlert.status.in_(["active", "acknowledged"]),
    ).all()
    if not active_alerts:
        return jsonify({"ok": False, "error": "No active SOS alert found for this ride."}), 404

    for a in active_alerts:
        a.status = "resolved"
        a.resolved_at = now
        a.resolved_by_id = acc.id
        a.resolution_note = resolution_note

    last_alert = active_alerts[0]
    log_emergency_action(
        ride_id=ride.id,
        action="SOS_RESOLVED",
        actor=acc,
        actor_role=acc.role,
        sos_alert_id=last_alert.id,
        details=f"Resolved by {acc.name} ({acc.role}): {resolution_note}",
        lat=ride.live_lat,
        lng=ride.live_lng,
        now=now,
    )

    if not ride.tracking_token:
        ride.tracking_token = new_tracking_token()
    tracking_url = url_for("track_ride", token=ride.tracking_token, _external=True)
    try:
        send_sos_resolved_email(
            app.config,
            ride,
            last_alert,
            tracking_url,
            resolved_by_name=f"{acc.name} ({acc.role.capitalize()})",
            resolution_note=resolution_note,
            event_time=now,
        )
    except Exception as e:
        app.logger.warning(f"Guardian SOS resolved email error: {e}")

    db.session.commit()

    try:
        notify_sos_resolved(ride, resolved_by_role=acc.role)
    except Exception as e:
        app.logger.warning(f"FCM notify_sos_resolved error: {e}")

    summary = get_safety_summary(ride, app.config)
    return jsonify({"ok": True, "message": "SOS alert has been resolved.", "safety": summary})


@app.route("/api/rides/<int:ride_id>/unexpected-stop/<int:event_id>/response", methods=["POST"])
def rider_stop_response(ride_id, event_id):
    """Handle rider's response to unexpected stop alert: safe, need_help, or sos."""
    if "account_id" not in session:
        return jsonify({"ok": False, "error": "not logged in"}), 401
    acc = current_account()
    ride = Ride.query.get_or_404(ride_id)
    if acc.role != "user" or ride.user_id != acc.id:
        return jsonify({"ok": False, "error": "forbidden"}), 403

    event = UnexpectedStop.query.filter_by(id=event_id, ride_id=ride.id).first_or_404()
    data = request.get_json(silent=True) or request.form
    resp_choice = (data.get("response") or "").strip().lower()

    if resp_choice not in ("safe", "need_help", "sos"):
        return jsonify({"ok": False, "error": "invalid response choice"}), 400

    now = datetime.utcnow()
    event.rider_response = resp_choice
    event.rider_response_at = now
    if not ride.tracking_token:
        ride.tracking_token = new_tracking_token()
    tracking_url = url_for("track_ride", token=ride.tracking_token, _external=True)

    if resp_choice == "safe":
        event.status = "ACKNOWLEDGED"
        msg = "Thank you for confirming you are safe. Continuous monitoring remains active."
        log_emergency_action(
            ride_id=ride.id,
            action="STOP_RIDER_SAFE",
            actor=acc,
            actor_role="rider",
            unexpected_stop_id=event.id,
            details="Rider selected I'M SAFE.",
            lat=ride.live_lat,
            lng=ride.live_lng,
            now=now,
        )
    elif resp_choice == "need_help":
        event.status = "NEED_HELP"
        msg = "Guardian and Cabour Administrator have been notified that you need help."
        log_emergency_action(
            ride_id=ride.id,
            action="STOP_RIDER_NEED_HELP",
            actor=acc,
            actor_role="rider",
            unexpected_stop_id=event.id,
            details="Rider selected NEED HELP during unexpected stop.",
            lat=ride.live_lat,
            lng=ride.live_lng,
            now=now,
        )
        try:
            send_rider_need_help_email(app.config, ride, event, tracking_url, event_time=now)
        except Exception as e:
            app.logger.warning(f"Guardian NEED HELP email error: {e}")
    else:  # sos
        event.status = "ESCALATED_TO_SOS"
        msg = "Emergency SOS activated! Guardian, captain, and administrator alerted."
        log_emergency_action(
            ride_id=ride.id,
            action="STOP_ESCALATED_TO_SOS",
            actor=acc,
            actor_role="rider",
            unexpected_stop_id=event.id,
            details="Rider selected SOS from unexpected stop alert.",
            lat=ride.live_lat,
            lng=ride.live_lng,
            now=now,
        )
        existing_sos = SOSAlert.query.filter_by(ride_id=ride.id, status="active").first()
        if not existing_sos:
            ride.sos_active = True
            ride.sos_triggered_by = "rider"
            ride.sos_triggered_at = now
            ride.sos_resolved_at = None
            ride.sos_notes = "Escalated from Unexpected Stop alert"
            sos = SOSAlert(
                ride_id=ride.id,
                triggered_by="rider",
                account_id=acc.id,
                latitude=ride.live_lat,
                longitude=ride.live_lng,
                status="active",
                source="stop_escalation",
                created_at=now,
                notes="Escalated from Unexpected Stop alert",
            )
            db.session.add(sos)
            db.session.flush()
            try:
                send_sos_activated_email(app.config, ride, sos, tracking_url, event_time=now)
            except Exception as e:
                app.logger.warning(f"Guardian SOS escalation email error: {e}")
        else:
            sos = existing_sos

    db.session.commit()

    if resp_choice == "need_help":
        try:
            notify_need_help(ride, event)
        except Exception as e:
            app.logger.warning(f"FCM notify_need_help error: {e}")
    elif resp_choice == "sos":
        try:
            notify_sos_alert(ride, "rider", "Escalated from Unexpected Stop alert", sos_alert=sos)
        except Exception as e:
            app.logger.warning(f"FCM notify_sos_alert error: {e}")

    summary = get_safety_summary(ride, app.config)
    return jsonify({"ok": True, "message": msg, "safety": summary})


@app.route("/api/rides/<int:ride_id>/unexpected-stop/<int:event_id>/reason", methods=["POST"])
def captain_stop_reason(ride_id, event_id):
    """Allow captain to submit a stop reason and additional details."""
    if "account_id" not in session:
        return jsonify({"ok": False, "error": "not logged in"}), 401
    acc = current_account()
    ride = Ride.query.get_or_404(ride_id)
    if acc.role != "captain" or ride.captain_id != acc.id:
        return jsonify({"ok": False, "error": "forbidden"}), 403

    event = UnexpectedStop.query.filter_by(id=event_id, ride_id=ride.id).first_or_404()
    data = request.get_json(silent=True) or request.form
    reason = (data.get("reason") or "").strip()
    details = (data.get("details") or data.get("additional_details") or "").strip()

    allowed = set(CAPTAIN_STOP_REASONS) | LEGACY_STOP_REASONS
    if not (reason in allowed or reason.startswith("Other")):
        return jsonify({"ok": False, "error": "invalid reason"}), 400

    now = datetime.utcnow()
    event.captain_reason = reason
    event.captain_reason_details = details or None
    event.captain_reason_at = now

    log_emergency_action(
        ride_id=ride.id,
        action="STOP_CAPTAIN_REASON",
        actor=acc,
        actor_role="captain",
        unexpected_stop_id=event.id,
        details=f"Reason: {reason}" + (f" | Details: {details}" if details else ""),
        lat=ride.live_lat,
        lng=ride.live_lng,
        now=now,
    )

    if not ride.tracking_token:
        ride.tracking_token = new_tracking_token()
    tracking_url = url_for("track_ride", token=ride.tracking_token, _external=True)
    try:
        send_stop_reason_email(app.config, ride, event, tracking_url, event_time=now)
    except Exception as e:
        app.logger.warning(f"Guardian stop reason email error: {e}")

    db.session.commit()

    try:
        notify_stop_reason(ride, event)
    except Exception as e:
        app.logger.warning(f"FCM notify_stop_reason error: {e}")

    summary = get_safety_summary(ride, app.config)
    return jsonify({
        "ok": True,
        "captain_reason": event.captain_reason,
        "captain_reason_details": event.captain_reason_details,
        "message": "Stop reason recorded and shared with rider and guardian.",
        "safety": summary,
    })


# --------------------------------------------------------------------------
# ADMIN
# --------------------------------------------------------------------------
@app.route("/admin/dashboard")
@login_required("admin")
def admin_dashboard():
    total_rides = Ride.query.count()
    completed_rides = Ride.query.filter_by(status="completed").count()
    today = datetime.utcnow().date()
    rides_today = Ride.query.filter(
        db.func.date(Ride.created_at) == str(today), Ride.status == "completed"
    ).count()
    revenue_total = db.session.query(db.func.coalesce(db.func.sum(Ride.fare), 0)).filter(
        Ride.status == "completed"
    ).scalar()

    pending_users = Account.query.filter_by(role="user", status="pending", profile_completed=True).count()
    pending_captains = Account.query.filter_by(role="captain", status="pending", profile_completed=True).count()

    total_sos_alerts = SOSAlert.query.count()
    active_sos_alerts = SOSAlert.query.filter(SOSAlert.status.in_(["active", "acknowledged"])).count()
    resolved_sos_alerts = SOSAlert.query.filter_by(status="resolved").count()
    unexpected_stops_count = UnexpectedStop.query.count()
    need_help_count = UnexpectedStop.query.filter(
        db.or_(UnexpectedStop.status == "NEED_HELP", UnexpectedStop.rider_response == "need_help")
    ).count()

    return render_template(
        "admin/dashboard.html",
        total_rides=total_rides, completed_rides=completed_rides,
        rides_today=rides_today, revenue_total=round(revenue_total, 2),
        pending_users=pending_users, pending_captains=pending_captains,
        total_sos_alerts=total_sos_alerts,
        active_sos_alerts=active_sos_alerts,
        resolved_sos_alerts=resolved_sos_alerts,
        unexpected_stops_count=unexpected_stops_count,
        need_help_count=need_help_count,
    )


@app.route("/admin/safety")
@login_required("admin")
def admin_safety_dashboard():
    total_sos_alerts = SOSAlert.query.count()
    active_sos_alerts = SOSAlert.query.filter(SOSAlert.status.in_(["active", "acknowledged"])).count()
    resolved_sos_alerts = SOSAlert.query.filter_by(status="resolved").count()
    unexpected_stops_count = UnexpectedStop.query.count()
    need_help_count = UnexpectedStop.query.filter(
        db.or_(UnexpectedStop.status == "NEED_HELP", UnexpectedStop.rider_response == "need_help")
    ).count()

    # Current emergency rides: active/acknowledged SOS, NEED_HELP, or unresolved unexpected stop on active rides
    open_stop_ride_ids = {
        s.ride_id
        for s in UnexpectedStop.query.filter(
            UnexpectedStop.resolved_at.is_(None),
            UnexpectedStop.status.in_(["DETECTED", "NEED_HELP", "ESCALATED_TO_SOS"]),
        ).all()
    }
    active_sos_ride_ids = {
        a.ride_id for a in SOSAlert.query.filter(SOSAlert.status.in_(["active", "acknowledged"])).all()
    }
    emergency_ride_ids = open_stop_ride_ids | active_sos_ride_ids

    current_emergency_rides = []
    if emergency_ride_ids:
        current_emergency_rides = Ride.query.filter(
            Ride.id.in_(list(emergency_ride_ids))
        ).order_by(Ride.created_at.desc()).all()

    safety_summaries = {r.id: get_safety_summary(r, app.config) for r in current_emergency_rides}

    sos_alerts = SOSAlert.query.order_by(SOSAlert.created_at.desc()).limit(50).all()
    unexpected_stops = UnexpectedStop.query.order_by(UnexpectedStop.detected_at.desc()).limit(50).all()
    audit_logs = EmergencyAuditLog.query.order_by(EmergencyAuditLog.created_at.desc()).limit(60).all()

    focus_ride_id = request.args.get("ride_id", type=int)

    return render_template(
        "admin/safety.html",
        total_sos_alerts=total_sos_alerts,
        active_sos_alerts=active_sos_alerts,
        resolved_sos_alerts=resolved_sos_alerts,
        unexpected_stops_count=unexpected_stops_count,
        need_help_count=need_help_count,
        current_emergency_rides=current_emergency_rides,
        safety_summaries=safety_summaries,
        sos_alerts=sos_alerts,
        unexpected_stops=unexpected_stops,
        audit_logs=audit_logs,
        focus_ride_id=focus_ride_id,
    )


@app.route("/admin/safety/rides/<int:ride_id>")
@login_required("admin")
def admin_safety_ride_detail(ride_id):
    ride = Ride.query.get_or_404(ride_id)
    safety = get_safety_summary(ride, app.config)
    sos_alerts = SOSAlert.query.filter_by(ride_id=ride.id).order_by(SOSAlert.created_at.desc()).all()
    unexpected_stops = UnexpectedStop.query.filter_by(ride_id=ride.id).order_by(UnexpectedStop.detected_at.desc()).all()
    audit_logs = EmergencyAuditLog.query.filter_by(ride_id=ride.id).order_by(EmergencyAuditLog.created_at.desc()).all()
    return render_template(
        "admin/safety_ride_detail.html",
        ride=ride,
        safety=safety,
        sos_alerts=sos_alerts,
        unexpected_stops=unexpected_stops,
        audit_logs=audit_logs,
    )


@app.route("/admin/safety/rides/<int:ride_id>/live")
@login_required("admin")
def admin_safety_ride_live(ride_id):
    ride = Ride.query.get_or_404(ride_id)
    return jsonify(_live_payload(ride))


@app.route("/admin/safety/sos/<int:ride_id>/acknowledge", methods=["POST"])
@login_required("admin")
def admin_acknowledge_sos(ride_id):
    acc = current_account()
    ride = Ride.query.get_or_404(ride_id)
    now = datetime.utcnow()
    active_alerts = SOSAlert.query.filter_by(ride_id=ride.id, status="active").all()
    for a in active_alerts:
        a.status = "acknowledged"
    if active_alerts:
        log_emergency_action(
            ride_id=ride.id,
            action="SOS_ACKNOWLEDGED",
            actor=acc,
            actor_role="admin",
            sos_alert_id=active_alerts[0].id,
            details=f"Admin acknowledged SOS: {acc.name}",
            lat=ride.live_lat,
            lng=ride.live_lng,
            now=now,
        )
        db.session.commit()
        flash(f"SOS alert for ride {ride.ride_code} acknowledged.", "info")
    next_target = request.form.get("next") or url_for("admin_safety_dashboard")
    return redirect(next_target)


@app.route("/admin/safety/sos/<int:ride_id>/resolve", methods=["POST"])
@login_required("admin")
def admin_resolve_sos(ride_id):
    acc = current_account()
    ride = Ride.query.get_or_404(ride_id)
    resolution_note = (request.form.get("resolution_note") or "").strip()
    if not resolution_note:
        resolution_note = "Resolved by Cabour Administrator."

    now = datetime.utcnow()
    ride.sos_active = False
    ride.sos_resolved_at = now

    active_alerts = SOSAlert.query.filter(
        SOSAlert.ride_id == ride.id,
        SOSAlert.status.in_(["active", "acknowledged"]),
    ).all()
    for a in active_alerts:
        a.status = "resolved"
        a.resolved_at = now
        a.resolved_by_id = acc.id
        a.resolution_note = resolution_note

    last_alert = active_alerts[0] if active_alerts else None
    log_emergency_action(
        ride_id=ride.id,
        action="SOS_RESOLVED",
        actor=acc,
        actor_role="admin",
        sos_alert_id=last_alert.id if last_alert else None,
        details=f"Admin resolved SOS: {resolution_note}",
        lat=ride.live_lat,
        lng=ride.live_lng,
        now=now,
    )

    if not ride.tracking_token:
        ride.tracking_token = new_tracking_token()
    tracking_url = url_for("track_ride", token=ride.tracking_token, _external=True)
    try:
        send_sos_resolved_email(
            app.config,
            ride,
            last_alert,
            tracking_url,
            resolved_by_name=f"{acc.name} (Administrator)",
            resolution_note=resolution_note,
            event_time=now,
        )
    except Exception as e:
        app.logger.warning(f"Guardian SOS resolved email error: {e}")

    db.session.commit()

    try:
        notify_sos_resolved(ride, resolved_by_role="administrator")
    except Exception as e:
        app.logger.warning(f"FCM notify_sos_resolved error: {e}")

    flash(f"SOS alert for ride {ride.ride_code} resolved.", "success")
    next_target = request.form.get("next") or url_for("admin_safety_dashboard")
    return redirect(next_target)


@app.route("/admin/approvals")
@login_required("admin")
def admin_approvals():
    users = Account.query.filter_by(role="user", profile_completed=True).order_by(Account.created_at.desc()).all()
    captains = Account.query.filter_by(role="captain", profile_completed=True).order_by(Account.created_at.desc()).all()
    return render_template("admin/approvals.html", users=users, captains=captains)


@app.route("/admin/accounts/<int:account_id>/restore", methods=["POST"])
@login_required("admin")
def admin_restore_account(account_id):
    """Undo an accidental removal — flips `removed` back off."""
    acc = Account.query.get_or_404(account_id)
    acc.removed = False
    db.session.commit()
    flash(f"{acc.name}'s account was restored.", "success")
    return redirect(url_for("admin_approvals"))


@app.route("/admin/approvals/<int:account_id>/<action>", methods=["POST"])
@login_required("admin")
def admin_set_status(account_id, action):
    acc = Account.query.get_or_404(account_id)
    if action not in ("approve", "reject"):
        abort(400)
    acc.status = "approved" if action == "approve" else "rejected"
    db.session.commit()
    flash(f"{acc.name}'s account was {acc.status}.", "success")
    return redirect(url_for("admin_approvals"))


@app.route("/admin/accounts/<int:account_id>/remove", methods=["POST"])
@login_required("admin")
def admin_remove_account(account_id):
    """Removes an approved user/captain from the active list. Ride history
    is kept intact (foreign keys aren't touched) — the account is just
    flagged removed and can no longer log in or be matched to new rides."""
    acc = Account.query.get_or_404(account_id)
    if acc.role not in ("user", "captain"):
        abort(400)
    if acc.status != "approved":
        flash("Only approved accounts can be removed this way.", "warning")
        return redirect(url_for("admin_approvals"))

    acc.removed = True
    db.session.commit()
    flash(f"{acc.name}'s account has been removed. Their ride history is kept.", "success")
    return redirect(url_for("admin_approvals"))


@app.route("/admin/rides")
@login_required("admin")
def admin_rides():
    rides = Ride.query.order_by(Ride.created_at.desc()).all()
    safety_summaries = {r.id: get_safety_summary(r, app.config) for r in rides}
    return render_template("admin/rides.html", rides=rides, safety_summaries=safety_summaries)


@app.route("/admin/rides/download")
@login_required("admin")
def admin_rides_download():
    rides = Ride.query.order_by(Ride.created_at.desc()).all()
    return _rides_to_csv(rides, "all_rides_history.csv")


@app.route("/admin/locations", methods=["GET", "POST"])
@login_required("admin")
def admin_locations():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        lat = request.form.get("latitude", type=float)
        lng = request.form.get("longitude", type=float)
        price_bike = request.form.get("price_bike", type=float)
        price_auto = request.form.get("price_auto", type=float)
        price_car = request.form.get("price_car", type=float)
        if name and lat is not None and lng is not None:
            db.session.add(AllowedLocation(
                name=name, latitude=lat, longitude=lng,
                price_bike=price_bike, price_auto=price_auto, price_car=price_car,
            ))
            db.session.commit()
            flash("Pickup/drop point added.", "success")
        return redirect(url_for("admin_locations"))

    locations = AllowedLocation.query.order_by(AllowedLocation.name).all()
    return render_template("admin/locations.html", locations=locations, defaults=Config.PER_KM_RATE)


@app.route("/admin/locations/<int:location_id>/price", methods=["POST"])
@login_required("admin")
def admin_update_location_price(location_id):
    loc = AllowedLocation.query.get_or_404(location_id)
    loc.price_bike = request.form.get("price_bike", type=float)
    loc.price_auto = request.form.get("price_auto", type=float)
    loc.price_car = request.form.get("price_car", type=float)
    db.session.commit()
    flash(f"Per-km rates updated for {loc.name}.", "success")
    return redirect(url_for("admin_locations"))


def _rides_to_csv(rides, filename):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Ride ID", "Date", "User", "Captain", "Pickup", "Drop",
                      "Vehicle", "Fare (INR)", "Payment", "Status", "SOS Active"])
    for r in rides:
        writer.writerow([
            r.ride_code, r.created_at.strftime("%Y-%m-%d %H:%M"),
            r.user.name if r.user else "", r.captain.name if r.captain else "-",
            r.pickup, r.drop, r.vehicle_type, r.fare,
            (r.payment_method or "-").upper(), r.status,
            "YES" if r.sos_active else "NO",
        ])
    mem = io.BytesIO(buf.getvalue().encode("utf-8"))
    return send_file(mem, mimetype="text/csv", as_attachment=True, download_name=filename)


# --------------------------------------------------------------------------
# Chatbot (Ollama / llama3.2, running locally) + Voice Ride-Booking APIs
# --------------------------------------------------------------------------
SYSTEM_PROMPT = (
    "You are the in-app help assistant for 'Vijayawada Cabs', a cab-booking web app "
    "for Vijayawada, Andhra Pradesh, India. Help users, captains (drivers) and admins "
    "with how to register, complete profile verification, get approved, book rides, "
    "compare prices with Ola/Uber/Rapido, and understand the app. Keep answers short, "
    "friendly and in simple English."
)


def _voice_eligibility(acc):
    """Return (logged_in, approved_rider, reason_or_none)."""
    if not acc:
        return False, False, "Please log in first to use voice ride booking."
    if acc.removed or acc.role != "user" or acc.status != "approved":
        return (
            True,
            False,
            "Only admin-approved rider accounts can use live voice ride booking.",
        )
    return True, True, None


def _validate_pre_ride_video_path(account_id, raw_path):
    """Safely verify an uploaded ride_pre video path belongs to this rider and exists."""
    if not raw_path or not isinstance(raw_path, str):
        return None, "Please record and attach your short pre-ride verification video."
    norm = raw_path.strip().replace("\\", "/")
    if ".." in norm or norm.startswith("/") or ":" in norm:
        return None, "Invalid pre-ride verification video path."
    expected_prefix = f"uploads/videos/rides/ride_pre_{account_id}_"
    if not norm.startswith(expected_prefix) or not (norm.endswith(".webm") or norm.endswith(".mp4")):
        return None, "Pre-ride verification video must be uploaded from your account first."

    rel_under_uploads = norm[len("uploads/"):]
    rides_dir = os.path.realpath(os.path.join(app.config["UPLOAD_FOLDER"], "videos", "rides"))
    full_path = os.path.realpath(os.path.join(app.config["UPLOAD_FOLDER"], rel_under_uploads))
    if not full_path.startswith(rides_dir + os.sep):
        return None, "Invalid pre-ride verification video location."
    if not os.path.isfile(full_path) or os.path.getsize(full_path) <= 0:
        return None, "Pre-ride verification video file was not found. Please record again."
    return norm, None


def _compute_voice_quote(pickup_loc, drop_loc, vehicle_type="car"):
    """Compute distance, duration, fare, and competitor comparison for two AllowedLocation rows."""
    vtype = normalize_vehicle_type(vehicle_type, default="car")
    distance, duration_min, distance_source = road_distance_km(
        pickup_loc.latitude,
        pickup_loc.longitude,
        drop_loc.latitude,
        drop_loc.longitude,
        Config,
        pickup_name=pickup_loc.name,
        drop_name=drop_loc.name,
    )
    ours, competitors, _demand_info = build_price_comparison(
        distance,
        vtype,
        Config,
        pickup_location=pickup_loc,
        duration_min=duration_min,
    )
    all_fares = {}
    for vt in ("bike", "auto", "car"):
        vt_fare, _, _ = build_price_comparison(
            distance,
            vt,
            Config,
            pickup_location=pickup_loc,
            duration_min=duration_min,
        )
        all_fares[vt] = vt_fare
    return {
        "pickup": pickup_loc.name,
        "drop": drop_loc.name,
        "pickup_id": pickup_loc.id,
        "drop_id": drop_loc.id,
        "vehicle_type": vtype,
        "distance_km": distance,
        "duration_min": duration_min,
        "distance_source": distance_source,
        "fare": ours,
        "all_fares": all_fares,
        "competitors": competitors,
    }


@app.route("/chat", methods=["POST"])
def chat():
    data = request.get_json(silent=True) or {}
    message = (data.get("message") or "").strip()
    preferred_lang = (data.get("language") or "auto").strip().lower()
    lang = resolve_language(message, preferred_lang)

    if not message:
        return jsonify({
            "reply": "దయచేసి మీ ప్రశ్నను టైప్ చేయండి." if lang == "te" else "Please type a question.",
            "language": lang,
        })

    if lang == "te":
        sys_prompt = (
            f"{SYSTEM_PROMPT} IMPORTANT: Reply ONLY in clear, natural Telugu (తెలుగు) script."
        )
    else:
        sys_prompt = SYSTEM_PROMPT

    try:
        resp = requests.post(
            Config.OLLAMA_URL,
            json={
                "model": Config.OLLAMA_MODEL,
                "prompt": f"{sys_prompt}\n\nUser: {message}\nAssistant:",
                "stream": False,
            },
            timeout=30,
        )
        resp.raise_for_status()
        reply = resp.json().get("response", "").strip()
        fallback_empty = "క్షమించండి, ప్రస్తుతం సమాధానం ఇవ్వలేకపోయాను." if lang == "te" else "Sorry, I couldn't come up with a reply."
        return jsonify({"reply": reply or fallback_empty, "language": lang})
    except requests.exceptions.ConnectionError:
        offline_msg = (
            "హెల్ప్ అసిస్టెంట్ ప్రస్తుతం ఆఫ్‌లైన్‌లో ఉంది. లోకల్‌గా `ollama run llama3.2` నడుపుతున్నారని నిర్ధారించుకోండి."
            if lang == "te"
            else "The help assistant is offline right now. Make sure Ollama is running locally with `ollama run llama3.2` and try again."
        )
        return jsonify({"reply": offline_msg, "language": lang})
    except Exception as exc:
        return jsonify({"reply": f"The help assistant hit an error: {exc}", "language": lang})


@app.route("/api/voice/config", methods=["GET"])
def api_voice_config():
    """Return login/approval status, Gemini readiness, and approved Vijayawada locations."""
    acc = current_account()
    logged_in, approved_rider, reason = _voice_eligibility(acc)
    locations = AllowedLocation.query.order_by(AllowedLocation.name).all()
    gemini_configured = bool((Config.GEMINI_API_KEY or "").strip())
    show_on_screen = bool(app.config.get("OTP_SHOW_ON_SCREEN", False))
    booking_otp = session.get("booking_screen_otp") if (approved_rider and show_on_screen) else None

    return jsonify({
        "ok": True,
        "logged_in": logged_in,
        "approved": approved_rider,
        "eligible_for_live_voice": bool(logged_in and approved_rider),
        "ineligible_reason": reason,
        "role": acc.role if acc else None,
        "account_status": acc.status if acc else None,
        "user": {
            "id": acc.id,
            "name": acc.name,
            "email": acc.email,
            "status": acc.status,
        } if acc else None,
        "gemini_configured": gemini_configured,
        "gemini_model": Config.GEMINI_LIVE_MODEL,
        "ollama_model": Config.OLLAMA_MODEL,
        "otp_show_on_screen": show_on_screen,
        "booking_screen_otp": booking_otp,
        "vehicles": [
            {"id": "bike", "label": "Bike", "telugu": "బైక్"},
            {"id": "auto", "label": "Auto", "telugu": "ఆటో"},
            {"id": "car", "label": "Car", "telugu": "కారు"},
        ],
        "locations": [
            {
                "id": loc.id,
                "name": loc.name,
                "latitude": loc.latitude,
                "longitude": loc.longitude,
                "aliases": [
                    a for a in LOCATION_ALIASES.get(loc.name, ())
                    if any("\u0C00" <= ch <= "\u0C7F" for ch in a)
                ][:3],
            }
            for loc in locations
        ],
    }), 200


@app.route("/api/voice/token", methods=["POST"])
def api_voice_token():
    """Mint a short-lived single-use Gemini Live ephemeral token for approved logged-in riders."""
    acc = current_account()
    logged_in, approved_rider, reason = _voice_eligibility(acc)
    if not logged_in:
        return jsonify({
            "ok": False,
            "eligible": False,
            "fallback": "ollama",
            "error": reason,
        }), 401
    if not approved_rider:
        return jsonify({
            "ok": False,
            "eligible": False,
            "fallback": "ollama",
            "error": reason,
        }), 403

    data = request.get_json(silent=True) or {}
    preferred_lang = (data.get("language") or "auto").strip().lower()
    if preferred_lang not in ("auto", "en", "te"):
        preferred_lang = "auto"

    api_key = (os.environ.get("GEMINI_API_KEY") or Config.GEMINI_API_KEY or "").strip()
    model = (Config.GEMINI_LIVE_MODEL or "gemini-2.5-flash-native-audio-preview-12-2025").strip()

    ok, result, status_code = mint_gemini_ephemeral_token(
        api_key=api_key,
        model=model,
        ttl_minutes=Config.GEMINI_EPHEMERAL_TTL_MINUTES,
        new_session_ttl_minutes=Config.GEMINI_NEW_SESSION_TTL_MINUTES,
    )
    if not ok:
        return jsonify(result), status_code

    locations = AllowedLocation.query.order_by(AllowedLocation.name).all()
    result["system_instruction"] = build_gemini_system_instruction(locations, preferred_lang=preferred_lang)
    result["tools"] = get_gemini_tool_declarations()
    result["language"] = preferred_lang
    return jsonify(result), 200


@app.route("/api/voice/quote", methods=["POST"])
def api_voice_quote():
    """Fuzzy-match English/Telugu pickup & drop against AllowedLocation and calculate road fare."""
    data = request.get_json(silent=True) or {}
    pickup_raw = (data.get("pickup") or data.get("pickup_name") or "").strip()
    drop_raw = (data.get("drop") or data.get("drop_name") or "").strip()
    vehicle_raw = (data.get("vehicle_type") or "car").strip()

    locations = AllowedLocation.query.order_by(AllowedLocation.name).all()
    pickup_loc, p_sugg = match_location(pickup_raw, locations)
    drop_loc, d_sugg = match_location(drop_raw, locations)

    if not pickup_loc:
        return jsonify({
            "ok": False,
            "field": "pickup",
            "error": f"Could not match pickup '{pickup_raw}' to an approved Vijayawada location.",
            "suggestions": p_sugg,
        }), 400
    if not drop_loc:
        return jsonify({
            "ok": False,
            "field": "drop",
            "error": f"Could not match drop '{drop_raw}' to an approved Vijayawada location.",
            "suggestions": d_sugg,
        }), 400
    if pickup_loc.id == drop_loc.id:
        return jsonify({
            "ok": False,
            "error": "Pickup and drop must be two different approved locations.",
        }), 400

    quote = _compute_voice_quote(pickup_loc, drop_loc, vehicle_raw)
    quote["ok"] = True
    return jsonify(quote), 200


@app.route("/api/voice/send-otp", methods=["POST"])
def api_voice_send_otp():
    """Send 6-digit booking OTP to the logged-in approved rider's registered email."""
    acc = current_account()
    logged_in, approved_rider, reason = _voice_eligibility(acc)
    if not logged_in:
        return jsonify({"ok": False, "error": reason}), 401
    if not approved_rider:
        return jsonify({"ok": False, "error": reason}), 403

    ok, resp, status_code = issue_email_otp(acc.id, purpose="booking", is_resend=True)
    if ok:
        _store_otp_session(acc.id, "booking", resp)
    return jsonify(resp), status_code


@app.route("/api/voice/book", methods=["POST"])
def api_voice_book():
    """Verify OTP, approved pickup/drop, vehicle type, and pre-ride video before creating a ride."""
    acc = current_account()
    logged_in, approved_rider, reason = _voice_eligibility(acc)
    if not logged_in:
        return jsonify({"ok": False, "error": reason}), 401
    if not approved_rider:
        return jsonify({"ok": False, "error": reason}), 403

    data = request.get_json(silent=True) or {}
    pickup_raw = (data.get("pickup") or data.get("pickup_name") or "").strip()
    drop_raw = (data.get("drop") or data.get("drop_name") or "").strip()
    raw_vehicle = (data.get("vehicle_type") or "").strip()
    if not raw_vehicle:
        return jsonify({
            "ok": False,
            "error": "Please choose a vehicle type: Bike, Auto, or Car.",
        }), 400
    vehicle_type = normalize_vehicle_type(raw_vehicle, default="")
    if vehicle_type not in ("bike", "auto", "car"):
        return jsonify({
            "ok": False,
            "error": "Invalid vehicle type. Choose Bike, Auto, or Car.",
        }), 400
    otp_code = "".join(ch for ch in str(data.get("otp") or "") if ch.isdigit())
    video_path_raw = data.get("video_path") or ""
    guardian_email = (data.get("guardian_email") or "").strip()

    locations = AllowedLocation.query.order_by(AllowedLocation.name).all()
    pickup_loc, p_sugg = match_location(pickup_raw, locations)
    drop_loc, d_sugg = match_location(drop_raw, locations)

    if not pickup_loc or not drop_loc or pickup_loc.id == drop_loc.id:
        return jsonify({
            "ok": False,
            "error": "Pickup and drop must be two different admin-approved Vijayawada locations.",
            "pickup_suggestions": p_sugg if not pickup_loc else [],
            "drop_suggestions": d_sugg if not drop_loc else [],
        }), 400

    safe_video_path, video_err = _validate_pre_ride_video_path(acc.id, video_path_raw)
    if video_err:
        return jsonify({"ok": False, "error": video_err, "needs_video": True}), 400

    otp_ok, otp_msg, otp_status = verify_email_otp(acc.id, otp_code, purpose="booking", consume=False)
    if not otp_ok:
        if otp_status in (404, 410, 429, 403):
            _clear_otp_session("booking")
        return jsonify({"ok": False, "error": otp_msg}), otp_status

    consumed_ok, consumed_msg, consumed_status = verify_email_otp(
        acc.id, otp_code, purpose="booking", consume=True
    )
    if not consumed_ok:
        return jsonify({"ok": False, "error": consumed_msg}), consumed_status

    _clear_otp_session("booking")

    quote = _compute_voice_quote(pickup_loc, drop_loc, vehicle_type)
    ride = Ride(
        ride_code=Ride.new_code(),
        user_id=acc.id,
        pickup=pickup_loc.name,
        drop=drop_loc.name,
        vehicle_type=vehicle_type,
        guardian_email=guardian_email or None,
        tracking_token=new_tracking_token(),
        pre_ride_video_path=safe_video_path,
        fare=quote["fare"],
        status="requested",
    )
    db.session.add(ride)
    db.session.commit()

    try:
        notify_ride_requested(ride)
    except Exception as exc:
        app.logger.warning(f"FCM notify_ride_requested error (voice book): {exc}")

    guardian_warning = None
    if guardian_email or get_authorized_guardian_emails(ride):
        tracking_url = url_for("track_ride", token=ride.tracking_token, _external=True)
        email_results = send_tracking_activation_email(
            app.config, ride, tracking_url,
            extra_recipients=[guardian_email] if guardian_email else None,
        )
        db.session.commit()
        failed = [r for r in email_results if not r["ok"]]
        if failed and guardian_email:
            guardian_warning = failed[0]["error"]

    return jsonify({
        "ok": True,
        "ride_id": ride.id,
        "ride_code": ride.ride_code,
        "pickup": ride.pickup,
        "drop": ride.drop,
        "vehicle_type": ride.vehicle_type,
        "fare": ride.fare,
        "distance_km": quote["distance_km"],
        "duration_min": quote["duration_min"],
        "status": ride.status,
        "tracking_url": url_for("user_ride_detail", ride_id=ride.id),
        "guardian_warning": guardian_warning,
        "message": f"Ride booked! Ride ID {ride.ride_code} — waiting for a captain to accept.",
    }), 201


@app.route("/api/voice/ollama-assist", methods=["POST"])
def api_voice_ollama_assist():
    """Fallback voice assistant: deterministic EN/TE slot extraction + quoting + Ollama reply."""
    data = request.get_json(silent=True) or {}
    message = (data.get("message") or "").strip()
    preferred_lang = (data.get("language") or "auto").strip().lower()
    if preferred_lang not in ("auto", "en", "te"):
        preferred_lang = "auto"

    lang = resolve_language(message, preferred_lang)
    if not message:
        return jsonify({
            "ok": False,
            "language": lang,
            "tts_lang": "te-IN" if lang == "te" else "en-IN",
            "error": "Please speak or type a message.",
        }), 400

    locations = AllowedLocation.query.order_by(AllowedLocation.name).all()
    current_draft = data.get("draft") if isinstance(data.get("draft"), dict) else {}
    slots = extract_ride_slots(message, locations, current_draft=current_draft)

    quote_data = None
    if slots.get("pickup") and slots.get("drop") and slots["pickup"] != slots["drop"]:
        p_loc, _ = match_location(slots["pickup"], locations)
        d_loc, _ = match_location(slots["drop"], locations)
        if p_loc and d_loc and p_loc.id != d_loc.id:
            quote_data = _compute_voice_quote(p_loc, d_loc, slots.get("vehicle_type") or "car")

    suggested_action = None
    if slots["intent"] in ("get_locations", "send_otp", "open_video_recorder", "confirm_booking"):
        suggested_action = slots["intent"]

    reply = build_ollama_voice_reply(
        message=message,
        lang=lang,
        slots=slots,
        quote_data=quote_data,
        suggested_action=suggested_action,
        locations=locations,
        ollama_url=Config.OLLAMA_URL,
        ollama_model=Config.OLLAMA_MODEL,
    )

    draft_out = {
        "pickup": slots.get("pickup"),
        "drop": slots.get("drop"),
        "vehicle_type": slots.get("vehicle_type") or "",
        "otp": slots.get("otp"),
        "fare": (quote_data["fare"] if (quote_data and slots.get("vehicle_type")) else current_draft.get("fare")),
        "distance_km": quote_data["distance_km"] if quote_data else current_draft.get("distance_km"),
        "duration_min": quote_data["duration_min"] if quote_data else current_draft.get("duration_min"),
    }

    return jsonify({
        "ok": True,
        "language": lang,
        "tts_lang": "te-IN" if lang == "te" else "en-IN",
        "reply": reply,
        "draft": draft_out,
        "quote": quote_data,
        "suggested_action": suggested_action,
        "locations": [loc.name for loc in locations] if suggested_action == "get_locations" else None,
    }), 200


if __name__ == "__main__":
    app.run(debug=True, host="0.0.0.0", port=5000)

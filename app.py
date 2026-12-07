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
from models import db, Account, AllowedLocation, Ride, Feedback, OTP, DeviceToken
from utils import (
    haversine_km, road_distance_km, build_price_comparison, deep_link, generate_otp,
    generate_secure_otp, hash_otp, verify_hashed_otp, normalize_indian_phone,
    send_email, new_tracking_token, is_valid_indian_phone, calc_competitor_fare
)
from services.live_fare_scraper import get_live_fares
from services.fcm_service import (
    notify_ride_requested, notify_ride_accepted, notify_ride_started,
    notify_ride_completed, notify_sos_alert, is_fcm_configured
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
    """Safely apply schema migrations to SQLite without modifying or deleting existing records."""
    if not str(db.engine.url).startswith("sqlite"):
        return

    import sqlite3
    db_path = os.path.join(BASE_DIR, "instance", "cabapp.db")
    if not os.path.exists(db_path):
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
        gender = request.form.get("gender")
        password = request.form.get("password", "")

        if role not in ("user", "captain"):
            flash("Invalid account type.", "danger")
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

        acc = Account(
            role=role, name=name, email=email, phone=phone, gender=gender,
            email_verified=False, phone_verified=True
        )
        acc.set_password(password)
        db.session.add(acc)
        db.session.commit()

        session["account_id"] = acc.id
        session["role"] = role
        flash("Account created! Please verify your email to continue.", "success")
        return redirect(url_for("verify_email"))

    return render_template("register.html")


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
    return render_template("user/dashboard.html", acc=acc, ride_count=ride_count, active_ride=active_ride)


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

        if guardian_email:
            tracking_url = url_for("track_ride", token=ride.tracking_token, _external=True)
            body = f"""
            <p>Hello,</p>
            <p>{acc.name} has started a cab ride booked through Vijayawada Cabs.</p>
            <p><b>Pickup:</b> {pickup.name}<br><b>Drop:</b> {drop.name}<br>
               <b>Ride ID:</b> {ride.ride_code}</p>
            <p>Track the ride live here: <a href="{tracking_url}">{tracking_url}</a></p>
            """
            ok, err = send_email(Config, guardian_email, "Live tracking link for a Vijayawada Cabs ride", body)
            if not ok:
                flash(f"Ride booked, but the guardian email could not be sent ({err}). "
                      f"Check the SMTP settings in config.py.", "warning")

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


@app.route("/track/<token>")
def track_ride(token):
    ride = Ride.query.filter_by(tracking_token=token).first_or_404()
    return render_template("user/track.html", ride=ride)


def _live_payload(ride):
    show = ride.live_visible_to_user and ride.status in ("accepted", "ongoing", "completed")
    if not show or ride.live_lat is None:
        return {"visible": False}
    return {
        "visible": True,
        "lat": ride.live_lat,
        "lng": ride.live_lng,
        "updated_at": ride.live_updated_at.strftime("%H:%M:%S") if ride.live_updated_at else None,
        "status": ride.status,
    }


@app.route("/track/<token>/live")
def track_ride_live(token):
    ride = Ride.query.filter_by(tracking_token=token).first_or_404()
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
    return render_template("user/ride_live.html", ride=ride, pickup_loc=pickup_loc)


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
    return render_template("captain/dashboard.html", acc=acc, completed=completed)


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
    if my_active:
        active_pickup_loc = AllowedLocation.query.filter_by(name=my_active.pickup).first()

    return render_template("captain/ride_request.html", rides=open_rides, my_active=my_active,
                            active_pickup_loc=active_pickup_loc, acc=acc)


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
    ride.status = "ongoing"
    db.session.commit()

    try:
        notify_ride_started(ride)
    except Exception as e:
        app.logger.warning(f"FCM notify_ride_started error: {e}")
    return redirect(url_for("captain_rides"))


@app.route("/captain/rides/<int:ride_id>/live", methods=["POST"])
@login_required("captain")
def captain_push_live_location(ride_id):
    """Captain's browser calls this repeatedly (via geolocation.watchPosition)
    while a ride is accepted/ongoing, to keep the live tracking point fresh."""
    acc = current_account()
    ride = Ride.query.filter_by(id=ride_id, captain_id=acc.id).first_or_404()
    if ride.status not in ("accepted", "ongoing"):
        return jsonify({"ok": False, "error": "ride not active"}), 400

    lat = request.json.get("lat")
    lng = request.json.get("lng")
    if lat is None or lng is None:
        return jsonify({"ok": False, "error": "lat/lng required"}), 400

    ride.live_lat = float(lat)
    ride.live_lng = float(lng)
    ride.live_updated_at = datetime.utcnow()
    db.session.commit()
    return jsonify({"ok": True})


@app.route("/captain/rides/<int:ride_id>/complete", methods=["POST"])
@login_required("captain")
def captain_complete_ride(ride_id):
    acc = current_account()
    ride = Ride.query.filter_by(id=ride_id, captain_id=acc.id).first_or_404()
    ride.payment_method = request.form.get("payment_method", "cash")
    ride.payment_done = True
    ride.status = "completed"
    ride.completed_at = datetime.utcnow()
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

    return render_template(
        "admin/dashboard.html",
        total_rides=total_rides, completed_rides=completed_rides,
        rides_today=rides_today, revenue_total=round(revenue_total, 2),
        pending_users=pending_users, pending_captains=pending_captains,
    )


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
    return render_template("admin/rides.html", rides=rides)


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
                      "Vehicle", "Fare (INR)", "Payment", "Status"])
    for r in rides:
        writer.writerow([
            r.ride_code, r.created_at.strftime("%Y-%m-%d %H:%M"),
            r.user.name if r.user else "", r.captain.name if r.captain else "-",
            r.pickup, r.drop, r.vehicle_type, r.fare,
            (r.payment_method or "-").upper(), r.status,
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
    if guardian_email:
        tracking_url = url_for("track_ride", token=ride.tracking_token, _external=True)
        body = f"""
        <p>Hello,</p>
        <p>{acc.name} has started a cab ride booked through Vijayawada Cabs.</p>
        <p><b>Pickup:</b> {pickup_loc.name}<br><b>Drop:</b> {drop_loc.name}<br>
           <b>Ride ID:</b> {ride.ride_code}</p>
        <p>Track the ride live here: <a href="{tracking_url}">{tracking_url}</a></p>
        """
        mail_ok, mail_err = send_email(
            Config, guardian_email, "Live tracking link for a Vijayawada Cabs ride", body
        )
        if not mail_ok:
            guardian_warning = mail_err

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

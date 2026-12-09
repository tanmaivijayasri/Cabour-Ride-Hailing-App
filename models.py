from datetime import datetime
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash
import secrets

db = SQLAlchemy()


class Account(db.Model):
    """Single accounts table for user / captain / guardian / admin, distinguished by `role`."""
    __tablename__ = "accounts"

    id = db.Column(db.Integer, primary_key=True)
    role = db.Column(db.String(10), nullable=False)  # 'user' | 'captain' | 'guardian' | 'admin'
    name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(150), unique=True, nullable=False)
    phone = db.Column(db.String(15), nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    gender = db.Column(db.String(10))  # male / female / other
    phone_verified = db.Column(db.Boolean, default=False)
    email_verified = db.Column(db.Boolean, default=False)

    # profile completion + admin approval workflow
    profile_completed = db.Column(db.Boolean, default=False)
    profile_video_path = db.Column(db.String(255))
    status = db.Column(db.String(15), default="pending")  # pending / approved / rejected
    removed = db.Column(db.Boolean, default=False)  # admin removed from active list; login blocked

    # captain-only fields
    vehicle_type = db.Column(db.String(10))  # bike / auto / car
    vehicle_number = db.Column(db.String(20))
    license_number = db.Column(db.String(30))

    # Linked Provider Accounts (for personalized live fare extraction)
    uber_token = db.Column(db.String(500))
    uber_phone = db.Column(db.String(15))
    ola_token = db.Column(db.String(500))
    ola_phone = db.Column(db.String(15))
    rapido_token = db.Column(db.String(500))
    rapido_phone = db.Column(db.String(15))

    # Secure rider-guardian linking code
    guardian_link_code = db.Column(db.String(16))

    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def set_password(self, raw):
        self.password_hash = generate_password_hash(raw)

    def check_password(self, raw):
        return check_password_hash(self.password_hash, raw)


class AllowedLocation(db.Model):
    """Admin controlled pickup/drop points. Booking form only accepts these."""
    __tablename__ = "allowed_locations"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), unique=True, nullable=False)
    latitude = db.Column(db.Float, nullable=False)
    longitude = db.Column(db.Float, nullable=False)

    # Per-location fare overrides used when this point is the PICKUP.
    # Any left null falls back to the global Config.BASE_FARE / PER_KM_RATE.
    base_fare = db.Column(db.Float)
    price_bike = db.Column(db.Float)
    price_auto = db.Column(db.Float)
    price_car = db.Column(db.Float)


class Ride(db.Model):
    __tablename__ = "rides"

    id = db.Column(db.Integer, primary_key=True)
    ride_code = db.Column(db.String(20), unique=True, nullable=False)

    user_id = db.Column(db.Integer, db.ForeignKey("accounts.id"), nullable=False)
    captain_id = db.Column(db.Integer, db.ForeignKey("accounts.id"))

    pickup = db.Column(db.String(150), nullable=False)
    drop = db.Column(db.String(150), nullable=False)
    vehicle_type = db.Column(db.String(10), nullable=False)

    guardian_email = db.Column(db.String(150))
    tracking_token = db.Column(db.String(40))

    pre_ride_video_path = db.Column(db.String(255))     # user's video before booking
    captain_accept_video_path = db.Column(db.String(255))  # captain's video before accepting

    # Live GPS pushed by the captain's browser. Populated once accepted,
    # frozen (last known point) once completed, and can be hidden from the
    # rider on request via live_visible_to_user.
    live_lat = db.Column(db.Float)
    live_lng = db.Column(db.Float)
    live_updated_at = db.Column(db.DateTime)
    live_visible_to_user = db.Column(db.Boolean, default=True)

    # Unexpected Stop Detection tracking fields
    stop_ref_lat = db.Column(db.Float)
    stop_ref_lng = db.Column(db.Float)
    stop_started_at = db.Column(db.DateTime)

    # SOS Emergency fields (for BOTH rider and captain)
    sos_active = db.Column(db.Boolean, default=False)
    sos_triggered_by = db.Column(db.String(10))  # 'rider' | 'captain'
    sos_triggered_at = db.Column(db.DateTime)
    sos_resolved_at = db.Column(db.DateTime)
    sos_notes = db.Column(db.String(255))

    fare = db.Column(db.Float, nullable=False)
    payment_method = db.Column(db.String(10))  # cash / qr
    payment_done = db.Column(db.Boolean, default=False)

    status = db.Column(db.String(15), default="requested")
    # requested -> accepted -> ongoing -> completed / cancelled

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    completed_at = db.Column(db.DateTime)

    user = db.relationship("Account", foreign_keys=[user_id])
    captain = db.relationship("Account", foreign_keys=[captain_id])

    @staticmethod
    def new_code():
        return "VJA-" + secrets.token_hex(4).upper()


# Added SavedPlace model for Easy Way feature
class SavedPlace(db.Model):
    __tablename__ = "saved_places"
    id = db.Column(db.Integer, primary_key=True)
    guardian_id = db.Column(db.Integer, db.ForeignKey('accounts.id'), nullable=False)
    rider_id = db.Column(db.Integer, db.ForeignKey('accounts.id'), nullable=False)
    place_name = db.Column(db.String(150), nullable=False)
    address = db.Column(db.String(250), nullable=False)
    latitude = db.Column(db.Float, nullable=False)
    longitude = db.Column(db.Float, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    guardian = db.relationship('Account', foreign_keys=[guardian_id])
    rider = db.relationship('Account', foreign_keys=[rider_id])


class Feedback(db.Model):
    __tablename__ = "feedback"

    id = db.Column(db.Integer, primary_key=True)
    ride_id = db.Column(db.Integer, db.ForeignKey("rides.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("accounts.id"), nullable=False)
    rating = db.Column(db.Integer, nullable=False)
    comments = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class OTP(db.Model):
    __tablename__ = "otps"

    id = db.Column(db.Integer, primary_key=True)
    # Existing fields for backward compatibility with email OTP (e.g. booking OTP)
    email = db.Column(db.String(150), nullable=True)
    code = db.Column(db.String(6), nullable=True)
    purpose = db.Column(db.String(30), nullable=False)  # 'booking', 'phone_verify', etc.
    verified = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    # Phone OTP fields
    phone = db.Column(db.String(15), nullable=True)
    account_id = db.Column(db.Integer, db.ForeignKey("accounts.id"), nullable=True)
    hashed_code = db.Column(db.String(255), nullable=True)
    expires_at = db.Column(db.DateTime, nullable=True)
    sent_at = db.Column(db.DateTime, nullable=True)
    attempts = db.Column(db.Integer, default=0)
    used = db.Column(db.Boolean, default=False)

    account = db.relationship("Account", foreign_keys=[account_id])


class DeviceToken(db.Model):
    """Stores mobile/FCM device tokens mapped to registered user/captain accounts."""
    __tablename__ = "device_tokens"

    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.Integer, db.ForeignKey("accounts.id"), nullable=False)
    token = db.Column(db.String(500), unique=True, nullable=False)
    platform = db.Column(db.String(20), default="android")
    device_model = db.Column(db.String(100))
    os_version = db.Column(db.String(50))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    account = db.relationship("Account", backref=db.backref("device_tokens", lazy="dynamic", cascade="all, delete-orphan"))


class GuardianLink(db.Model):
    """Secure authorized link between a verified guardian and a rider account."""
    __tablename__ = "guardian_links"

    id = db.Column(db.Integer, primary_key=True)
    rider_id = db.Column(db.Integer, db.ForeignKey("accounts.id"), nullable=False)
    guardian_id = db.Column(db.Integer, db.ForeignKey("accounts.id"), nullable=True)

    guardian_name = db.Column(db.String(120), nullable=False)
    guardian_email = db.Column(db.String(150), nullable=False)
    guardian_phone = db.Column(db.String(15), nullable=False)
    link_code = db.Column(db.String(20))

    # Status: 'pending' | 'active' | 'revoked'
    status = db.Column(db.String(20), default="active", nullable=False)
    initiated_by = db.Column(db.String(15), default="rider")  # 'rider' | 'guardian'

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    approved_at = db.Column(db.DateTime)
    revoked_at = db.Column(db.DateTime)

    rider = db.relationship("Account", foreign_keys=[rider_id], backref=db.backref("guardian_links", lazy="dynamic"))
    guardian = db.relationship("Account", foreign_keys=[guardian_id], backref=db.backref("monitored_rider_links", lazy="dynamic"))


class UnexpectedStop(db.Model):
    """Records stationary episodes that meet or exceed the unexpected stop threshold."""
    __tablename__ = "unexpected_stops"

    id = db.Column(db.Integer, primary_key=True)
    ride_id = db.Column(db.Integer, db.ForeignKey("rides.id"), nullable=False)
    rider_id = db.Column(db.Integer, db.ForeignKey("accounts.id"), nullable=False)
    captain_id = db.Column(db.Integer, db.ForeignKey("accounts.id"), nullable=True)

    latitude = db.Column(db.Float, nullable=False)
    longitude = db.Column(db.Float, nullable=False)
    stop_started_at = db.Column(db.DateTime, nullable=False)
    detected_at = db.Column(db.DateTime, default=datetime.utcnow)
    duration_seconds = db.Column(db.Integer, default=0)
    threshold_seconds = db.Column(db.Integer, default=900)

    # Status: 'DETECTED', 'ACKNOWLEDGED', 'NEED_HELP', 'ESCALATED_TO_SOS', 'RESOLVED'
    status = db.Column(db.String(30), default="DETECTED", nullable=False)

    # Rider response: 'safe', 'need_help', 'sos'
    rider_response = db.Column(db.String(20))
    rider_response_at = db.Column(db.DateTime)

    # Captain explanation
    captain_reason = db.Column(db.String(100))
    captain_reason_details = db.Column(db.Text)
    captain_reason_at = db.Column(db.DateTime)

    resolved_at = db.Column(db.DateTime)
    resolution_reason = db.Column(db.String(100))

    ride = db.relationship("Ride", backref=db.backref("unexpected_stops", lazy=True, order_by="desc(UnexpectedStop.detected_at)"))
    rider = db.relationship("Account", foreign_keys=[rider_id])
    captain = db.relationship("Account", foreign_keys=[captain_id])


class SOSAlert(db.Model):
    """Emergency SOS records triggered by either rider or captain."""
    __tablename__ = "sos_alerts"

    id = db.Column(db.Integer, primary_key=True)
    ride_id = db.Column(db.Integer, db.ForeignKey("rides.id"), nullable=False)
    triggered_by = db.Column(db.String(10), nullable=False)  # 'rider' | 'captain'
    account_id = db.Column(db.Integer, db.ForeignKey("accounts.id"), nullable=False)

    latitude = db.Column(db.Float)
    longitude = db.Column(db.Float)

    # Status: 'active', 'resolved', 'cancelled'
    status = db.Column(db.String(15), default="active", nullable=False)
    source = db.Column(db.String(30), default="sos_button")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    resolved_at = db.Column(db.DateTime)
    resolved_by_id = db.Column(db.Integer, db.ForeignKey("accounts.id"), nullable=True)
    resolution_note = db.Column(db.Text)
    notes = db.Column(db.String(255))

    ride = db.relationship("Ride", backref=db.backref("sos_alerts", lazy=True, order_by="desc(SOSAlert.created_at)"))
    account = db.relationship("Account", foreign_keys=[account_id])
    resolved_by = db.relationship("Account", foreign_keys=[resolved_by_id])


class EmergencyAuditLog(db.Model):
    """Immutable audit log of emergency responses, notifications, and resolutions."""
    __tablename__ = "emergency_audit_logs"

    id = db.Column(db.Integer, primary_key=True)
    ride_id = db.Column(db.Integer, db.ForeignKey("rides.id"), nullable=False)
    sos_alert_id = db.Column(db.Integer, db.ForeignKey("sos_alerts.id"), nullable=True)
    unexpected_stop_id = db.Column(db.Integer, db.ForeignKey("unexpected_stops.id"), nullable=True)
    actor_id = db.Column(db.Integer, db.ForeignKey("accounts.id"), nullable=True)
    actor_role = db.Column(db.String(20))

    action = db.Column(db.String(50), nullable=False)
    details = db.Column(db.Text)
    latitude = db.Column(db.Float)
    longitude = db.Column(db.Float)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    ride = db.relationship("Ride", backref=db.backref("audit_logs", lazy=True, order_by="desc(EmergencyAuditLog.created_at)"))
    actor = db.relationship("Account", foreign_keys=[actor_id])
    sos_alert = db.relationship("SOSAlert", foreign_keys=[sos_alert_id])
    unexpected_stop = db.relationship("UnexpectedStop", foreign_keys=[unexpected_stop_id])


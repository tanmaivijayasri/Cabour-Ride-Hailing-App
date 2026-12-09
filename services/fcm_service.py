import os
import logging
from datetime import datetime

logger = logging.getLogger("cabour.fcm")

FIREBASE_ADMIN_AVAILABLE = False
_firebase_app = None

try:
    import firebase_admin
    from firebase_admin import credentials, messaging
    from firebase_admin.exceptions import FirebaseError
    FIREBASE_ADMIN_AVAILABLE = True
except ImportError:
    logger.warning("firebase-admin package is not installed. Run 'pip install firebase-admin' to enable FCM push notifications.")

DEFAULT_CREDENTIAL_PATHS = [
    os.environ.get("FIREBASE_CREDENTIALS_PATH"),
    os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"),
    os.path.join(os.path.dirname(os.path.dirname(__file__)), "instance", "firebase-service-account.json"),
    os.path.join(os.path.dirname(os.path.dirname(__file__)), "firebase-service-account.json"),
    os.path.join(os.getcwd(), "honneybunny", "cabour", "instance", "firebase-service-account.json"),
    os.path.join(os.getcwd(), "cabour", "instance", "firebase-service-account.json"),
    os.path.join(os.getcwd(), "instance", "firebase-service-account.json"),
]


def init_firebase_admin():
    """
    Initializes the Firebase Admin SDK using service account credentials.
    Returns (True, None) on success, or (False, error_reason) on failure.
    """
    global _firebase_app, FIREBASE_ADMIN_AVAILABLE

    if not FIREBASE_ADMIN_AVAILABLE:
        return False, "Python package 'firebase-admin' is not installed."

    if _firebase_app is not None or len(firebase_admin._apps) > 0:
        return True, "Firebase Admin is already initialized."

    # 1. Check if raw JSON credentials provided in environment variable (Render / Cloud deployment)
    raw_json = os.environ.get("FIREBASE_CREDENTIALS_JSON") or os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON")
    if raw_json and raw_json.strip():
        try:
            import json
            cred_dict = json.loads(raw_json.strip())
            cred = credentials.Certificate(cred_dict)
            _firebase_app = firebase_admin.initialize_app(cred)
            logger.info("Firebase Admin SDK initialized successfully from environment variable JSON.")
            return True, "Initialized"
        except Exception as e:
            logger.error(f"Failed to initialize Firebase Admin SDK from environment variable JSON: {e}")

    # 2. Look for service account credentials file
    cred_path = None
    for path in DEFAULT_CREDENTIAL_PATHS:
        if path and os.path.isfile(path):
            cred_path = path
            break

    if not cred_path:
        reason = (
            "Firebase service account JSON file not found. "
            "Please download your service account key from Firebase Console -> Project Settings -> "
            "Service Accounts -> Generate New Private Key, place it in 'instance/firebase-service-account.json', "
            "or set the FIREBASE_CREDENTIALS_PATH environment variable."
        )
        logger.warning(reason)
        return False, reason

    try:
        cred = credentials.Certificate(cred_path)
        _firebase_app = firebase_admin.initialize_app(cred)
        logger.info(f"Firebase Admin SDK initialized successfully using: {cred_path}")
        return True, "Initialized"
    except Exception as e:
        err = f"Failed to initialize Firebase Admin SDK: {e}"
        logger.error(err)
        return False, err


def is_fcm_configured():
    """Checks if Firebase Admin is ready to send notifications."""
    if not FIREBASE_ADMIN_AVAILABLE:
        return False
    ok, _ = init_firebase_admin()
    return ok


def send_fcm_to_token(token, title, body, data=None, channel_id="channel_rides"):
    """
    Sends a push notification to a single FCM device token.
    Returns (True, message_id) on success, or (False, error_str) on failure.
    """
    if not FIREBASE_ADMIN_AVAILABLE:
        return False, "firebase-admin not installed"

    ok, err = init_firebase_admin()
    if not ok:
        return False, err

    data_payload = {}
    if data:
        for k, v in data.items():
            data_payload[str(k)] = str(v) if v is not None else ""

    # Ensure title and body are available in data payload for custom client handling
    data_payload.setdefault("title", title)
    data_payload.setdefault("body", body)
    data_payload.setdefault("channel_id", channel_id)

    try:
        android_notification = messaging.AndroidNotification(
            channel_id=channel_id,
            sound="default",
            click_action="FLUTTER_NOTIFICATION_CLICK"
        )
        android_config = messaging.AndroidConfig(
            priority="high",
            notification=android_notification
        )

        message = messaging.Message(
            notification=messaging.Notification(
                title=title,
                body=body
            ),
            data=data_payload,
            android=android_config,
            token=token
        )

        response = messaging.send(message)
        logger.info(f"Successfully sent FCM notification to token {token[:12]}...: {response}")
        return True, response
    except Exception as e:
        logger.error(f"Error sending FCM message to token: {e}")
        return False, str(e)


def send_fcm_to_account(account_id, title, body, data=None, channel_id="channel_rides"):
    """
    Sends FCM notification to all registered devices of an account.
    """
    from models import db, DeviceToken

    tokens = DeviceToken.query.filter_by(account_id=account_id).all()
    if not tokens:
        logger.debug(f"No FCM tokens found for account_id {account_id}")
        return 0

    success_count = 0
    stale_tokens = []

    for dt in tokens:
        ok, res = send_fcm_to_token(dt.token, title, body, data, channel_id)
        if ok:
            success_count += 1
        elif "registration-token-not-registered" in str(res).lower() or "not registered" in str(res).lower():
            stale_tokens.append(dt)

    if stale_tokens:
        for st in stale_tokens:
            db.session.delete(st)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()

    return success_count


def notify_ride_requested(ride):
    """
    Notifies eligible captains when a new ride is requested.
    Respects vehicle type and gender matching constraints.
    """
    from models import Account, DeviceToken

    query = Account.query.filter_by(role="captain", status="approved", removed=False)
    if ride.vehicle_type == "bike":
        # Gender matching constraint for bike
        query = query.filter_by(vehicle_type="bike", gender=ride.user.gender)

    captains = query.all()
    captain_ids = [c.id for c in captains]

    tokens = DeviceToken.query.filter(DeviceToken.account_id.in_(captain_ids)).all() if captain_ids else []

    title = "🚖 New Ride Request!"
    body = f"{ride.pickup} ➔ {ride.drop} ({ride.vehicle_type.upper()}) • ₹{ride.fare:.0f}"
    data = {
        "type": "ride_requested",
        "ride_id": ride.id,
        "ride_code": ride.ride_code,
        "url": "/captain/rides",
        "channel_id": "channel_rides"
    }

    count = 0
    for dt in tokens:
        ok, _ = send_fcm_to_token(dt.token, title, body, data, channel_id="channel_rides")
        if ok: count += 1
    return count


def notify_ride_accepted(ride):
    """
    Notifies rider when a captain accepts their ride.
    """
    captain_name = ride.captain.name if ride.captain else "A captain"
    vehicle_info = f"{ride.captain.vehicle_type.capitalize()}" if ride.captain else ""
    if ride.captain and ride.captain.vehicle_number:
        vehicle_info += f" ({ride.captain.vehicle_number})"

    title = "✅ Ride Accepted!"
    body = f"{captain_name} accepted your ride {ride.ride_code}. Vehicle: {vehicle_info}."
    data = {
        "type": "ride_accepted",
        "ride_id": ride.id,
        "ride_code": ride.ride_code,
        "url": f"/user/history",
        "channel_id": "channel_rides"
    }
    return send_fcm_to_account(ride.user_id, title, body, data, channel_id="channel_rides")


def notify_ride_started(ride):
    """
    Notifies rider when the ride is started (ongoing).
    """
    title = "🚀 Ride Started"
    body = f"Your ride {ride.ride_code} to {ride.drop} is now in progress. Have a safe journey!"
    data = {
        "type": "ride_started",
        "ride_id": ride.id,
        "ride_code": ride.ride_code,
        "url": f"/user/history",
        "channel_id": "channel_rides"
    }
    return send_fcm_to_account(ride.user_id, title, body, data, channel_id="channel_rides")


def notify_ride_completed(ride):
    """
    Notifies rider when the ride is completed.
    """
    title = "🎉 Ride Completed"
    body = f"You have reached {ride.drop}. Total fare: ₹{ride.fare:.0f}. Thank you for riding with Vijayawada Cabs!"
    data = {
        "type": "ride_completed",
        "ride_id": ride.id,
        "ride_code": ride.ride_code,
        "url": f"/user/history",
        "channel_id": "channel_rides"
    }
    return send_fcm_to_account(ride.user_id, title, body, data, channel_id="channel_rides")


def notify_sos_alert(ride, triggered_by, alert_notes="", sos_alert=None):
    """
    Sends high-priority emergency notifications on SOS trigger via channel_sos.
    Notifies Cabour admins, the other ride participant, and linked verified guardians.
    """
    from models import Account
    from services.safety_service import get_authorized_guardian_accounts

    title = "🚨 EMERGENCY SOS ALERT!"
    has_coords = ride.live_lat is not None and ride.live_lng is not None
    if has_coords:
        coords = f" Location: {ride.live_lat:.5f}, {ride.live_lng:.5f} (https://www.google.com/maps?q={ride.live_lat},{ride.live_lng})."
    else:
        coords = " Location unavailable."
    body = f"SOS triggered by {triggered_by.capitalize()} on Ride {ride.ride_code} ({ride.pickup} -> {ride.drop}).{coords} {alert_notes}".strip()

    base_data = {
        "type": "sos_alert",
        "ride_id": ride.id,
        "ride_code": ride.ride_code,
        "triggered_by": triggered_by,
        "sos_alert_id": sos_alert.id if sos_alert else "",
        "google_maps_url": f"https://www.google.com/maps?q={ride.live_lat},{ride.live_lng}" if has_coords else "",
        "channel_id": "channel_sos",
    }

    total_sent = 0

    # 1. Notify all active admins -> opens Admin Safety Dashboard
    admins = Account.query.filter_by(role="admin", removed=False).all()
    for admin in admins:
        admin_data = {**base_data, "url": f"/admin/safety?ride_id={ride.id}"}
        total_sent += send_fcm_to_account(admin.id, title, body, admin_data, channel_id="channel_sos")

    # 2. Notify the other ride participant -> opens their active ride screen
    if triggered_by == "rider" and ride.captain_id:
        cap_data = {**base_data, "url": "/captain/rides"}
        total_sent += send_fcm_to_account(ride.captain_id, title, body, cap_data, channel_id="channel_sos")
    elif triggered_by == "captain" and ride.user_id:
        rider_data = {**base_data, "url": f"/user/rides/{ride.id}"}
        total_sent += send_fcm_to_account(ride.user_id, title, body, rider_data, channel_id="channel_sos")

    # 3. Notify linked verified guardians -> opens Guardian live tracking
    for guardian in get_authorized_guardian_accounts(ride):
        g_data = {**base_data, "url": f"/guardian/rides/{ride.id}/track"}
        total_sent += send_fcm_to_account(guardian.id, title, body, g_data, channel_id="channel_sos")

    return total_sent


def notify_unexpected_stop(ride, stop_event):
    """Notifies rider, captain, and linked verified guardians of an unexpected stop via channel_sos."""
    from services.safety_service import get_authorized_guardian_accounts

    mins = (stop_event.duration_seconds or 0) // 60
    dur_str = f"{mins}m" if mins > 0 else f"{stop_event.duration_seconds or 0}s"
    title = "⚠️ Unexpected Stop Detected"
    body = f"Ride {ride.ride_code} ({ride.pickup} -> {ride.drop}) has been stationary for {dur_str}. Please confirm safety."
    base_data = {
        "type": "unexpected_stop",
        "ride_id": ride.id,
        "ride_code": ride.ride_code,
        "stop_id": stop_event.id,
        "channel_id": "channel_sos",
    }

    total_sent = 0
    if ride.user_id:
        total_sent += send_fcm_to_account(
            ride.user_id, title, body, {**base_data, "url": f"/user/rides/{ride.id}"}, channel_id="channel_sos"
        )
    if ride.captain_id:
        total_sent += send_fcm_to_account(
            ride.captain_id,
            title,
            f"Vehicle stationary for {dur_str} on Ride {ride.ride_code}. Please select a stop reason.",
            {**base_data, "url": "/captain/rides"},
            channel_id="channel_sos",
        )
    for guardian in get_authorized_guardian_accounts(ride):
        total_sent += send_fcm_to_account(
            guardian.id, title, body, {**base_data, "url": f"/guardian/rides/{ride.id}/track"}, channel_id="channel_sos"
        )
    return total_sent


def notify_need_help(ride, stop_event):
    """Notifies guardians, admins, and captain when rider selects NEED HELP via channel_sos."""
    from models import Account
    from services.safety_service import get_authorized_guardian_accounts

    title = "⚠️ RIDER NEEDS HELP!"
    body = f"{ride.user.name} selected NEED HELP during an unexpected stop on Ride {ride.ride_code}."
    base_data = {
        "type": "need_help",
        "ride_id": ride.id,
        "ride_code": ride.ride_code,
        "stop_id": stop_event.id,
        "channel_id": "channel_sos",
    }

    total_sent = 0
    for admin in Account.query.filter_by(role="admin", removed=False).all():
        total_sent += send_fcm_to_account(
            admin.id, title, body, {**base_data, "url": f"/admin/safety?ride_id={ride.id}"}, channel_id="channel_sos"
        )
    for guardian in get_authorized_guardian_accounts(ride):
        total_sent += send_fcm_to_account(
            guardian.id, title, body, {**base_data, "url": f"/guardian/rides/{ride.id}/track"}, channel_id="channel_sos"
        )
    if ride.captain_id:
        total_sent += send_fcm_to_account(
            ride.captain_id, title, body, {**base_data, "url": "/captain/rides"}, channel_id="channel_sos"
        )
    return total_sent


def notify_stop_reason(ride, stop_event):
    """Notifies rider and linked verified guardians when captain submits a stop reason."""
    from services.safety_service import get_authorized_guardian_accounts

    reason = stop_event.captain_reason or "Update"
    title = "ℹ️ Captain Stop Reason Update"
    body = f"Ride {ride.ride_code}: Captain reported stop reason '{reason}'."
    if stop_event.captain_reason_details:
        body += f" ({stop_event.captain_reason_details})"
    base_data = {
        "type": "stop_reason",
        "ride_id": ride.id,
        "ride_code": ride.ride_code,
        "stop_id": stop_event.id,
        "channel_id": "channel_rides",
    }

    total_sent = 0
    if ride.user_id:
        total_sent += send_fcm_to_account(
            ride.user_id, title, body, {**base_data, "url": f"/user/rides/{ride.id}"}, channel_id="channel_rides"
        )
    for guardian in get_authorized_guardian_accounts(ride):
        total_sent += send_fcm_to_account(
            guardian.id, title, body, {**base_data, "url": f"/guardian/rides/{ride.id}/track"}, channel_id="channel_rides"
        )
    return total_sent


def notify_sos_resolved(ride, resolved_by_role="admin"):
    """Notifies rider, captain, admins, and guardians that an SOS alert was resolved."""
    from models import Account
    from services.safety_service import get_authorized_guardian_accounts

    title = "✅ SOS Alert Resolved"
    body = f"The SOS alert for Ride {ride.ride_code} was marked resolved by {resolved_by_role}."
    base_data = {
        "type": "sos_resolved",
        "ride_id": ride.id,
        "ride_code": ride.ride_code,
        "channel_id": "channel_sos",
    }

    total_sent = 0
    if ride.user_id:
        total_sent += send_fcm_to_account(
            ride.user_id, title, body, {**base_data, "url": f"/user/rides/{ride.id}"}, channel_id="channel_sos"
        )
    if ride.captain_id:
        total_sent += send_fcm_to_account(
            ride.captain_id, title, body, {**base_data, "url": "/captain/rides"}, channel_id="channel_sos"
        )
    for guardian in get_authorized_guardian_accounts(ride):
        total_sent += send_fcm_to_account(
            guardian.id, title, body, {**base_data, "url": f"/guardian/rides/{ride.id}/track"}, channel_id="channel_sos"
        )
    for admin in Account.query.filter_by(role="admin", removed=False).all():
        total_sent += send_fcm_to_account(
            admin.id, title, body, {**base_data, "url": f"/admin/safety?ride_id={ride.id}"}, channel_id="channel_sos"
        )
    return total_sent

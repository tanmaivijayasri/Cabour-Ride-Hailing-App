from datetime import datetime
import math
import secrets
from sqlalchemy import func
from models import db, Account, GuardianLink, UnexpectedStop, SOSAlert, EmergencyAuditLog


CAPTAIN_STOP_REASONS = [
    "Traffic congestion",
    "Vehicle breakdown",
    "Fuel requirement",
    "Medical emergency",
    "Police or road restriction",
    "Passenger request",
    "Other reason",
]

# Legacy aliases accepted for backwards compatibility
LEGACY_STOP_REASONS = {
    "Traffic",
    "Railway crossing",
    "Passenger requested a stop",
    "Vehicle problem",
    "Road blocked",
    "Emergency",
    "Other",
}


def _cfg_get(config, key, default):
    if config is None:
        return default
    if isinstance(config, dict):
        return config.get(key, default)
    return getattr(config, key, default)


def haversine_distance_meters(lat1, lon1, lat2, lon2):
    """Calculate great-circle distance between two GPS points in meters."""
    if lat1 is None or lon1 is None or lat2 is None or lon2 is None:
        return 0.0
    r = 6371000.0
    p1, p2 = math.radians(float(lat1)), math.radians(float(lat2))
    dphi = math.radians(float(lat2) - float(lat1))
    dlambda = math.radians(float(lon2) - float(lon1))
    a = math.sin(dphi / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlambda / 2.0) ** 2
    return 2.0 * r * math.asin(math.sqrt(min(1.0, a)))


def generate_guardian_link_code():
    """Generate a short uppercase alphanumeric link code for secure rider-guardian linking."""
    return "VCG-" + secrets.token_hex(3).upper()


def log_emergency_action(
    ride_id,
    action,
    actor=None,
    actor_role=None,
    details=None,
    sos_alert_id=None,
    unexpected_stop_id=None,
    lat=None,
    lng=None,
    now=None,
):
    """Record an emergency action in the immutable audit history."""
    entry = EmergencyAuditLog(
        ride_id=ride_id,
        sos_alert_id=sos_alert_id,
        unexpected_stop_id=unexpected_stop_id,
        actor_id=actor.id if actor else None,
        actor_role=actor_role or (actor.role if actor else "system"),
        action=action,
        details=details,
        latitude=lat,
        longitude=lng,
        created_at=now or datetime.utcnow(),
    )
    db.session.add(entry)
    return entry


def get_authorized_guardian_links(rider_id):
    """Return active GuardianLink records for a rider."""
    return GuardianLink.query.filter_by(rider_id=rider_id, status="active").all()


def get_authorized_guardian_emails(ride):
    """Return deduplicated list of guardian emails authorized for this ride."""
    emails = []
    seen = set()

    revoked_emails = {
        (lnk.guardian_email or "").strip().lower()
        for lnk in GuardianLink.query.filter_by(rider_id=ride.user_id, status="revoked").all()
        if lnk.guardian_email
    }

    if ride.guardian_email:
        e = ride.guardian_email.strip().lower()
        if e and e not in revoked_emails and e not in seen:
            seen.add(e)
            emails.append(e)

    for lnk in get_authorized_guardian_links(ride.user_id):
        e = (lnk.guardian_email or "").strip().lower()
        if e and e not in seen:
            seen.add(e)
            emails.append(e)

    return emails


def get_authorized_guardian_accounts(ride):
    """Return verified, active guardian Account objects authorized for this ride."""
    emails = get_authorized_guardian_emails(ride)
    accounts = []
    seen_ids = set()

    for lnk in get_authorized_guardian_links(ride.user_id):
        if lnk.guardian_id:
            acc = Account.query.get(lnk.guardian_id)
            if acc and acc.role == "guardian" and acc.email_verified and not acc.removed and acc.id not in seen_ids:
                seen_ids.add(acc.id)
                accounts.append(acc)

    if emails:
        matched = Account.query.filter(
            Account.role == "guardian",
            Account.email_verified.is_(True),
            Account.removed.is_(False),
            func.lower(Account.email).in_(emails),
        ).all()
        for acc in matched:
            if acc.id not in seen_ids:
                seen_ids.add(acc.id)
                accounts.append(acc)

    return accounts


def is_guardian_authorized_for_rider(guardian_account, rider_id):
    """Check whether a verified guardian is actively linked to a given rider."""
    if (
        not guardian_account
        or guardian_account.role != "guardian"
        or not guardian_account.email_verified
        or guardian_account.removed
    ):
        return False

    email_lower = (guardian_account.email or "").strip().lower()
    link = GuardianLink.query.filter(
        GuardianLink.rider_id == rider_id,
        GuardianLink.status == "active",
        db.or_(
            GuardianLink.guardian_id == guardian_account.id,
            func.lower(GuardianLink.guardian_email) == email_lower,
        ),
    ).first()
    return link is not None


def is_guardian_authorized_for_ride(guardian_account, ride):
    """Check whether a verified guardian is authorized to view a specific ride."""
    if not ride or not guardian_account:
        return False
    if (
        guardian_account.role != "guardian"
        or not guardian_account.email_verified
        or guardian_account.removed
    ):
        return False

    if is_guardian_authorized_for_rider(guardian_account, ride.user_id):
        return True

    email_lower = (guardian_account.email or "").strip().lower()
    if ride.guardian_email and ride.guardian_email.strip().lower() == email_lower:
        revoked = GuardianLink.query.filter(
            GuardianLink.rider_id == ride.user_id,
            GuardianLink.status == "revoked",
            func.lower(GuardianLink.guardian_email) == email_lower,
        ).first()
        return revoked is None

    return False


def get_gps_freshness(ride, config=None, now=None):
    """Evaluate GPS freshness: 'active', 'stale', or 'unavailable'."""
    if now is None:
        now = datetime.utcnow()

    stale_timeout = int(_cfg_get(config, "STALE_GPS_TIMEOUT_SECONDS", 180))
    if ride.live_lat is None or ride.live_lng is None or ride.live_updated_at is None:
        return "unavailable", None

    age_seconds = max(0, int((now - ride.live_updated_at).total_seconds()))
    status = "stale" if age_seconds > stale_timeout else "active"
    return status, age_seconds


def process_location_update(ride, lat, lng, config=None, now=None):
    """
    Core engine for Unexpected Stop Detection.
    - Only monitors active rides; completed/cancelled rides never generate alerts.
    - Tracks stationary episodes within STOP_RADIUS_METERS (default 50m).
    - Triggers ONE UnexpectedStop after STOP_THRESHOLD_MINUTES (default 15m).
    - Auto-resolves open stop events when vehicle moves beyond STOP_RADIUS_METERS.
    """
    if now is None:
        now = datetime.utcnow()

    if ride.status not in ("accepted", "ongoing"):
        return {"status": "not_monitored", "event": None}

    lat = float(lat)
    lng = float(lng)
    ride.live_lat = lat
    ride.live_lng = lng
    ride.live_updated_at = now

    if ride.status != "ongoing":
        return {"status": "accepted_gps_updated", "event": None}

    radius_m = float(_cfg_get(config, "STOP_RADIUS_METERS", 50.0))
    threshold_minutes = float(_cfg_get(config, "STOP_THRESHOLD_MINUTES", 15.0))
    threshold_seconds = threshold_minutes * 60.0

    if ride.stop_ref_lat is None or ride.stop_ref_lng is None or ride.stop_started_at is None:
        ride.stop_ref_lat = lat
        ride.stop_ref_lng = lng
        ride.stop_started_at = now
        return {"status": "tracking_initialized", "event": None}

    dist_m = haversine_distance_meters(ride.stop_ref_lat, ride.stop_ref_lng, lat, lng)

    if dist_m > radius_m:
        ride.stop_ref_lat = lat
        ride.stop_ref_lng = lng
        ride.stop_started_at = now

        open_stops = UnexpectedStop.query.filter(
            UnexpectedStop.ride_id == ride.id,
            UnexpectedStop.resolved_at.is_(None),
            UnexpectedStop.status != "RESOLVED",
        ).all()

        for stop in open_stops:
            stop.status = "RESOLVED"
            stop.resolved_at = now
            stop.resolution_reason = "vehicle_moved"
            log_emergency_action(
                ride_id=ride.id,
                action="STOP_AUTO_RESOLVED",
                actor_role="system",
                unexpected_stop_id=stop.id,
                details=f"Vehicle moved {dist_m:.1f}m beyond {radius_m:.0f}m stop radius.",
                lat=lat,
                lng=lng,
                now=now,
            )

        return {
            "status": "moving",
            "distance_from_ref_m": round(dist_m, 2),
            "resolved_count": len(open_stops),
            "event": None,
        }

    elapsed_seconds = max(0.0, (now - ride.stop_started_at).total_seconds())
    if elapsed_seconds >= threshold_seconds:
        existing_event = UnexpectedStop.query.filter(
            UnexpectedStop.ride_id == ride.id,
            UnexpectedStop.resolved_at.is_(None),
            UnexpectedStop.status.in_(["DETECTED", "ACKNOWLEDGED", "NEED_HELP", "ESCALATED_TO_SOS"]),
        ).order_by(UnexpectedStop.detected_at.desc()).first()

        if existing_event:
            existing_event.duration_seconds = int(elapsed_seconds)
            return {
                "status": "stationary_alert_active",
                "elapsed_seconds": elapsed_seconds,
                "event": existing_event,
            }

        # Guard against creating a second event for the exact same stop_started_at episode
        same_episode = UnexpectedStop.query.filter_by(
            ride_id=ride.id,
            stop_started_at=ride.stop_started_at,
        ).first()
        if same_episode:
            return {
                "status": "stationary_alert_active",
                "elapsed_seconds": elapsed_seconds,
                "event": same_episode,
            }

        new_event = UnexpectedStop(
            ride_id=ride.id,
            rider_id=ride.user_id,
            captain_id=ride.captain_id,
            latitude=lat,
            longitude=lng,
            stop_started_at=ride.stop_started_at,
            detected_at=now,
            duration_seconds=int(elapsed_seconds),
            threshold_seconds=int(threshold_seconds),
            status="DETECTED",
        )
        db.session.add(new_event)
        db.session.flush()
        log_emergency_action(
            ride_id=ride.id,
            action="STOP_DETECTED",
            actor_role="system",
            unexpected_stop_id=new_event.id,
            details=f"Vehicle stationary within {radius_m:.0f}m for {int(elapsed_seconds)}s.",
            lat=lat,
            lng=lng,
            now=now,
        )
        return {
            "status": "unexpected_stop_detected",
            "elapsed_seconds": elapsed_seconds,
            "event": new_event,
        }

    return {
        "status": "stationary_below_threshold",
        "elapsed_seconds": elapsed_seconds,
        "threshold_seconds": threshold_seconds,
        "event": None,
    }


def resolve_stops_for_ride(ride, reason="ride_completed", actor=None, now=None):
    """Resolve any outstanding unexpected stop events when a ride ends or is cancelled."""
    if now is None:
        now = datetime.utcnow()

    open_stops = UnexpectedStop.query.filter(
        UnexpectedStop.ride_id == ride.id,
        UnexpectedStop.resolved_at.is_(None),
        UnexpectedStop.status != "RESOLVED",
    ).all()

    for stop in open_stops:
        stop.status = "RESOLVED"
        stop.resolved_at = now
        stop.resolution_reason = reason
        log_emergency_action(
            ride_id=ride.id,
            action="STOP_RESOLVED_ON_RIDE_END",
            actor=actor,
            actor_role=actor.role if actor else "system",
            unexpected_stop_id=stop.id,
            details=f"Outstanding unexpected stop resolved due to {reason}.",
            lat=ride.live_lat,
            lng=ride.live_lng,
            now=now,
        )

    return len(open_stops)


def get_safety_summary(ride, config=None, now=None):
    """Build consolidated safety, GPS freshness, stop, and SOS metadata for a ride."""
    if now is None:
        now = datetime.utcnow()

    gps_status, gps_age_seconds = get_gps_freshness(ride, config, now=now)
    stale_timeout = int(_cfg_get(config, "STALE_GPS_TIMEOUT_SECONDS", 180))
    gps_label_map = {
        "active": "GPS Active",
        "stale": "GPS Stale",
        "unavailable": "GPS Unavailable",
    }

    active_stop = UnexpectedStop.query.filter(
        UnexpectedStop.ride_id == ride.id,
        UnexpectedStop.resolved_at.is_(None),
        UnexpectedStop.status.in_(["DETECTED", "ACKNOWLEDGED", "NEED_HELP", "ESCALATED_TO_SOS"]),
    ).order_by(UnexpectedStop.detected_at.desc()).first()

    active_sos = SOSAlert.query.filter(
        SOSAlert.ride_id == ride.id,
        SOSAlert.status.in_(["active", "acknowledged"]),
    ).order_by(SOSAlert.created_at.desc()).first()

    latest_sos = active_sos or SOSAlert.query.filter_by(ride_id=ride.id).order_by(SOSAlert.created_at.desc()).first()

    if active_sos and active_sos.status == "acknowledged":
        sos_status = "acknowledged"
        safety_code = "SOS_ACKNOWLEDGED"
        safety_label = "🟠 SOS ACKNOWLEDGED"
        badge_class = "sos-active"
    elif ride.sos_active or active_sos:
        sos_status = "active"
        safety_code = "SOS_ACTIVE"
        safety_label = "🔴 SOS ACTIVE"
        badge_class = "sos-active"
    elif active_stop and active_stop.status == "NEED_HELP":
        sos_status = "resolved" if (latest_sos and latest_sos.status == "resolved") else "none"
        safety_code = "NEED_HELP"
        safety_label = "⚠️ RIDER NEEDS HELP"
        badge_class = "need-help"
    elif active_stop and active_stop.status == "ACKNOWLEDGED" and active_stop.rider_response == "safe":
        sos_status = "resolved" if (latest_sos and latest_sos.status == "resolved") else "none"
        safety_code = "PASSENGER_CONFIRMED_SAFE"
        safety_label = "✅ RIDER CONFIRMED SAFE"
        badge_class = "confirmed-safe"
    elif active_stop and active_stop.status == "DETECTED":
        sos_status = "resolved" if (latest_sos and latest_sos.status == "resolved") else "none"
        safety_code = "UNEXPECTED_STOP"
        safety_label = "🟡 UNEXPECTED STOP"
        badge_class = "unexpected-stop"
    elif ride.status == "ongoing":
        sos_status = "resolved" if (latest_sos and latest_sos.status == "resolved") else "none"
        safety_code = "RIDE_IN_PROGRESS"
        safety_label = "🟢 RIDE IN PROGRESS"
        badge_class = "in-progress"
    elif ride.status == "accepted":
        sos_status = "resolved" if (latest_sos and latest_sos.status == "resolved") else "none"
        safety_code = "CAPTAIN_ASSIGNED"
        safety_label = "🟡 CAPTAIN ASSIGNED"
        badge_class = "accepted"
    else:
        sos_status = "resolved" if (latest_sos and latest_sos.status == "resolved") else "none"
        safety_code = (ride.status or "unknown").upper()
        safety_label = (ride.status or "Unknown").capitalize()
        badge_class = ride.status or "unknown"

    stop_duration_str = None
    if active_stop and active_stop.duration_seconds is not None:
        mins = active_stop.duration_seconds // 60
        secs = active_stop.duration_seconds % 60
        stop_duration_str = f"{mins}m {secs}s" if mins > 0 else f"{secs}s"

    has_coords = ride.live_lat is not None and ride.live_lng is not None
    google_maps_url = (
        f"https://www.google.com/maps?q={ride.live_lat},{ride.live_lng}" if has_coords else None
    )
    location_display = (
        f"{ride.live_lat:.6f}, {ride.live_lng:.6f}" if has_coords else "Location unavailable"
    )

    return {
        "ride_id": ride.id,
        "ride_code": ride.ride_code,
        "ride_status": ride.status,
        "safety_code": safety_code,
        "safety_label": safety_label,
        "badge_class": badge_class,
        "gps_status": gps_status,
        "gps_label": gps_label_map.get(gps_status, "GPS Unknown"),
        "gps_age_seconds": gps_age_seconds,
        "stale_timeout_seconds": stale_timeout,
        "live_lat": ride.live_lat,
        "live_lng": ride.live_lng,
        "google_maps_url": google_maps_url,
        "location_display": location_display,
        "live_updated_at": ride.live_updated_at.strftime("%H:%M:%S") if ride.live_updated_at else None,
        "live_updated_iso": ride.live_updated_at.isoformat() if ride.live_updated_at else None,
        "sos_active": bool(ride.sos_active or active_sos is not None),
        "sos_status": sos_status,
        "sos_triggered_by": ride.sos_triggered_by or (active_sos.triggered_by if active_sos else None),
        "sos_triggered_at": (
            ride.sos_triggered_at.strftime("%Y-%m-%d %H:%M:%S UTC")
            if ride.sos_triggered_at
            else (active_sos.created_at.strftime("%Y-%m-%d %H:%M:%S UTC") if active_sos else None)
        ),
        "sos_resolved_at": ride.sos_resolved_at.strftime("%Y-%m-%d %H:%M:%S UTC") if ride.sos_resolved_at else None,
        "sos_alert": {
            "id": active_sos.id,
            "triggered_by": active_sos.triggered_by,
            "status": active_sos.status,
            "latitude": active_sos.latitude,
            "longitude": active_sos.longitude,
            "google_maps_url": (
                f"https://www.google.com/maps?q={active_sos.latitude},{active_sos.longitude}"
                if active_sos.latitude is not None and active_sos.longitude is not None
                else None
            ),
            "created_at": active_sos.created_at.strftime("%Y-%m-%d %H:%M:%S UTC"),
            "notes": active_sos.notes,
        } if active_sos else None,
        "active_stop": {
            "id": active_stop.id,
            "status": active_stop.status,
            "duration_seconds": active_stop.duration_seconds,
            "duration_formatted": stop_duration_str,
            "detected_at": active_stop.detected_at.strftime("%H:%M:%S") if active_stop.detected_at else None,
            "rider_response": active_stop.rider_response,
            "rider_response_at": active_stop.rider_response_at.strftime("%H:%M:%S") if active_stop.rider_response_at else None,
            "captain_reason": active_stop.captain_reason,
            "captain_reason_details": active_stop.captain_reason_details,
            "captain_reason_at": active_stop.captain_reason_at.strftime("%H:%M:%S") if active_stop.captain_reason_at else None,
            "latitude": active_stop.latitude,
            "longitude": active_stop.longitude,
        } if active_stop else None,
    }

from datetime import datetime
from html import escape
from utils import send_email
from services.safety_service import get_authorized_guardian_emails, log_emergency_action


def _format_captain_block(ride):
    if not ride.captain:
        return "<p><b>Driver / Captain:</b> Not assigned yet</p>"
    c = ride.captain
    vtype = (c.vehicle_type or ride.vehicle_type or "N/A").capitalize()
    vnum = c.vehicle_number or "N/A"
    phone = c.phone or "N/A"
    phone_html = f"<a href='tel:{escape(phone)}'>{escape(phone)}</a>" if c.phone else "N/A"
    return (
        f"<p><b>Driver / Captain Name:</b> {escape(c.name)}<br>"
        f"<b>Driver Phone Number:</b> {phone_html}<br>"
        f"<b>Vehicle Type:</b> {escape(vtype)}<br>"
        f"<b>Vehicle Number:</b> {escape(vnum)}</p>"
    )


def _format_location_block(ride, lat=None, lng=None):
    use_lat = lat if lat is not None else ride.live_lat
    use_lng = lng if lng is not None else ride.live_lng
    if use_lat is None or use_lng is None:
        return "<p><b>Location:</b> Location unavailable (GPS coordinates were not available)</p>"
    gmaps_url = f"https://www.google.com/maps?q={use_lat},{use_lng}"
    osm_url = f"https://www.openstreetmap.org/?mlat={use_lat}&mlon={use_lng}#map=16/{use_lat}/{use_lng}"
    updated = ride.live_updated_at.strftime("%Y-%m-%d %H:%M:%S UTC") if ride.live_updated_at else "Just now"
    return (
        f"<p><b>Latest Available Location:</b> {use_lat:.6f}, {use_lng:.6f} (Updated: {updated})<br>"
        f"<a href='{gmaps_url}'>Open in Google Maps</a> &nbsp;|&nbsp; "
        f"<a href='{osm_url}'>Open in OpenStreetMap</a></p>"
    )


def _build_safety_email_html(
    ride,
    emergency_type,
    heading,
    summary_text,
    tracking_url,
    event_time=None,
    accent_color="#b71c1c",
    extra_html="",
    lat=None,
    lng=None,
):
    event_time_str = (event_time or datetime.utcnow()).strftime("%Y-%m-%d %H:%M:%S UTC")
    rider_name = escape(ride.user.name) if ride.user else "Rider"
    rider_phone = escape(ride.user.phone) if ride.user and ride.user.phone else "N/A"
    captain_block = _format_captain_block(ride)
    location_block = _format_location_block(ride, lat=lat, lng=lng)

    return f"""
    <div style="font-family: Arial, sans-serif; max-width: 620px; margin: 0 auto; border: 1px solid #e2e8f0; border-radius: 10px; overflow: hidden;">
      <div style="background: {accent_color}; color: #ffffff; padding: 16px 20px;">
        <h2 style="margin: 0; font-size: 20px;">{escape(heading)}</h2>
        <div style="font-size: 13px; opacity: 0.92; margin-top: 4px;">Cabour / Vijayawada Cabs Safety System</div>
      </div>
      <div style="padding: 20px; color: #1e293b; font-size: 14px; line-height: 1.55;">
        <p style="margin-top: 0;">{summary_text}</p>

        <div style="background: #f8fafc; border: 1px solid #cbd5e1; border-radius: 8px; padding: 14px; margin: 14px 0;">
          <p style="margin: 0 0 8px;"><b>Emergency Type:</b> {escape(emergency_type)}<br>
             <b>Time of Event:</b> {event_time_str}</p>
          <p style="margin: 0 0 8px;"><b>Rider Name:</b> {rider_name} (<a href="tel:{rider_phone}">{rider_phone}</a>)<br>
             <b>Ride ID:</b> {escape(ride.ride_code)}<br>
             <b>Route:</b> {escape(ride.pickup)} &rarr; {escape(ride.drop)}<br>
             <b>Vehicle Type:</b> {escape((ride.vehicle_type or '').capitalize())} &middot; <b>Ride Status:</b> {escape((ride.status or '').capitalize())}</p>
          {captain_block}
          {location_block}
        </div>

        {extra_html}

        <div style="margin: 18px 0;">
          <a href="{escape(tracking_url)}" style="display: inline-block; background: #0f1626; color: #ffc53d; text-decoration: none; font-weight: bold; padding: 11px 18px; border-radius: 8px;">
            Open Secure Live Tracking Map
          </a>
          <div style="font-size: 12px; color: #64748b; margin-top: 6px; word-break: break-all;">
            Tracking Link: <a href="{escape(tracking_url)}">{escape(tracking_url)}</a>
          </div>
        </div>

        <div style="background: #fff1f2; border: 1px solid #fecdd3; border-radius: 8px; padding: 12px; margin-top: 16px;">
          <strong style="color: #9f1239;">Emergency Helplines (India):</strong><br>
          <span>National Emergency (112): <a href="tel:112" style="color: #9f1239; font-weight: bold;">112</a></span> &nbsp;|&nbsp;
          <span>Police Emergency (100): <a href="tel:100" style="color: #9f1239; font-weight: bold;">100</a></span> &nbsp;|&nbsp;
          <span>Women Helpline: <a href="tel:1091" style="color: #9f1239; font-weight: bold;">1091</a></span>
        </div>
      </div>
    </div>
    """


def _dispatch_to_recipients(config, recipients, subject, html, ride, action_tag, event_time=None, sos_alert_id=None, stop_id=None):
    results = []
    for email in recipients:
        ok, err = send_email(config, email, subject, html)
        results.append({"email": email, "ok": ok, "error": err})
        log_emergency_action(
            ride_id=ride.id,
            action=action_tag,
            actor_role="system",
            sos_alert_id=sos_alert_id,
            unexpected_stop_id=stop_id,
            details=f"Email to {email} ({'sent' if ok else 'failed: ' + str(err)})",
            lat=ride.live_lat,
            lng=ride.live_lng,
            now=event_time,
        )
    return results


def send_tracking_activation_email(config, ride, tracking_url, extra_recipients=None, event_time=None):
    recipients = get_authorized_guardian_emails(ride)
    if extra_recipients:
        for e in extra_recipients:
            e_clean = (e or "").strip().lower()
            if e_clean and e_clean not in recipients:
                recipients.append(e_clean)
    if not recipients:
        return []

    subject = f"[Cabour Safety] Live Ride Tracking Activated — {ride.ride_code}"
    html = _build_safety_email_html(
        ride=ride,
        emergency_type="Ride Tracking Activation",
        heading="Live Ride Tracking Activated",
        summary_text=(
            f"<b>{escape(ride.user.name)}</b> has enabled live safety tracking for Cabour ride "
            f"<b>{escape(ride.ride_code)}</b>."
        ),
        tracking_url=tracking_url,
        event_time=event_time,
        accent_color="#0f1626",
    )
    return _dispatch_to_recipients(config, recipients, subject, html, ride, "EMAIL_TRACKING_ACTIVATED", event_time=event_time)


def send_unexpected_stop_email(config, ride, stop_event, tracking_url, event_time=None):
    recipients = get_authorized_guardian_emails(ride)
    if not recipients:
        return []

    mins = (stop_event.duration_seconds or 0) // 60
    dur_label = f"{mins} minutes" if mins > 0 else f"{stop_event.duration_seconds or 0} seconds"
    subject = f"[Cabour Alert] Unexpected Stop Detected — Ride {ride.ride_code}"
    extra = (
        f"<p><b>Stop Duration:</b> {escape(dur_label)}<br>"
        f"The rider has been prompted on their screen to confirm whether they are safe.</p>"
    )
    html = _build_safety_email_html(
        ride=ride,
        emergency_type="Unexpected Stop Detected",
        heading="Unexpected Vehicle Stop Detected",
        summary_text=(
            f"The vehicle carrying <b>{escape(ride.user.name)}</b> has remained stationary within a 50m radius "
            f"for <b>{escape(dur_label)}</b>."
        ),
        tracking_url=tracking_url,
        event_time=event_time or stop_event.detected_at,
        accent_color="#d97706",
        extra_html=extra,
        lat=stop_event.latitude,
        lng=stop_event.longitude,
    )
    return _dispatch_to_recipients(config, recipients, subject, html, ride, "EMAIL_UNEXPECTED_STOP", event_time=event_time, stop_id=stop_event.id)


def send_stop_reason_email(config, ride, stop_event, tracking_url, event_time=None):
    recipients = get_authorized_guardian_emails(ride)
    if not recipients:
        return []

    reason = stop_event.captain_reason or "Unspecified"
    details = stop_event.captain_reason_details or ""
    subject = f"[Cabour Update] Captain Stop Reason Reported — Ride {ride.ride_code}"
    extra = (
        f"<p><b>Captain Reported Stop Reason:</b> {escape(reason)}<br>"
        + (f"<b>Additional Details:</b> {escape(details)}</p>" if details else "</p>")
    )
    html = _build_safety_email_html(
        ride=ride,
        emergency_type="Captain Stop Reason Update",
        heading="Captain Reported Stop Reason",
        summary_text=f"Captain has submitted a reason for the unexpected stop on ride <b>{escape(ride.ride_code)}</b>.",
        tracking_url=tracking_url,
        event_time=event_time or stop_event.captain_reason_at,
        accent_color="#0284c7",
        extra_html=extra,
        lat=stop_event.latitude,
        lng=stop_event.longitude,
    )
    return _dispatch_to_recipients(config, recipients, subject, html, ride, "EMAIL_STOP_REASON", event_time=event_time, stop_id=stop_event.id)


def send_rider_need_help_email(config, ride, stop_event, tracking_url, event_time=None):
    recipients = get_authorized_guardian_emails(ride)
    if not recipients:
        return []

    subject = f"[URGENT] Rider Requests Help — Ride {ride.ride_code}"
    html = _build_safety_email_html(
        ride=ride,
        emergency_type="Rider Requests Help (NEED HELP)",
        heading="URGENT: Rider Requested Assistance",
        summary_text=(
            f"<b>{escape(ride.user.name)}</b> selected <b>NEED HELP</b> during an unexpected stop on ride "
            f"<b>{escape(ride.ride_code)}</b>. Please contact the rider immediately or call emergency services."
        ),
        tracking_url=tracking_url,
        event_time=event_time or stop_event.rider_response_at,
        accent_color="#ea580c",
        lat=stop_event.latitude,
        lng=stop_event.longitude,
    )
    return _dispatch_to_recipients(config, recipients, subject, html, ride, "EMAIL_NEED_HELP", event_time=event_time, stop_id=stop_event.id)


def send_sos_activated_email(config, ride, sos_alert, tracking_url, event_time=None):
    recipients = get_authorized_guardian_emails(ride)
    if not recipients:
        return []

    triggered_label = (sos_alert.triggered_by or "rider").capitalize()
    trigger_person = ride.user.name if sos_alert.triggered_by == "rider" else (ride.captain.name if ride.captain else "Captain")
    subject = f"[EMERGENCY SOS] Immediate Attention Required — Ride {ride.ride_code}"
    extra = (
        f"<p><b>SOS Triggered By:</b> {escape(triggered_label)} ({escape(trigger_person)})<br>"
        f"<b>Notes:</b> {escape(sos_alert.notes or 'Emergency SOS activated')}</p>"
    )
    html = _build_safety_email_html(
        ride=ride,
        emergency_type=f"SOS Activated ({triggered_label})",
        heading="EMERGENCY SOS ACTIVATED",
        summary_text=(
            f"An <b>Emergency SOS</b> alert was activated by the <b>{escape(triggered_label)}</b> on ride "
            f"<b>{escape(ride.ride_code)}</b>. Immediate assistance may be required."
        ),
        tracking_url=tracking_url,
        event_time=event_time or sos_alert.created_at,
        accent_color="#b91c1c",
        extra_html=extra,
        lat=sos_alert.latitude,
        lng=sos_alert.longitude,
    )
    return _dispatch_to_recipients(config, recipients, subject, html, ride, "EMAIL_SOS_ACTIVATED", event_time=event_time, sos_alert_id=sos_alert.id)


def send_sos_resolved_email(config, ride, sos_alert, tracking_url, resolved_by_name="", resolution_note="", event_time=None):
    recipients = get_authorized_guardian_emails(ride)
    if not recipients:
        return []

    subject = f"[Cabour Resolved] SOS Alert Resolved — Ride {ride.ride_code}"
    extra = (
        f"<p><b>Resolved By:</b> {escape(resolved_by_name or 'Authorized User')}<br>"
        f"<b>Resolution Note:</b> {escape(resolution_note or 'Situation handled and SOS resolved.')}</p>"
    )
    html = _build_safety_email_html(
        ride=ride,
        emergency_type="SOS Resolved",
        heading="Emergency SOS Alert Resolved",
        summary_text=(
            f"The active SOS emergency alert for ride <b>{escape(ride.ride_code)}</b> has been marked as <b>RESOLVED</b>."
        ),
        tracking_url=tracking_url,
        event_time=event_time or (sos_alert.resolved_at if sos_alert else None),
        accent_color="#15803d",
        extra_html=extra,
    )
    return _dispatch_to_recipients(
        config,
        recipients,
        subject,
        html,
        ride,
        "EMAIL_SOS_RESOLVED",
        event_time=event_time,
        sos_alert_id=sos_alert.id if sos_alert else None,
    )

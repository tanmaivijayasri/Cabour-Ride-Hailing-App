import math
import random
import smtplib
import secrets
import hmac
import hashlib
import requests
from email.mime.text import MIMEText
from datetime import datetime


def haversine_km(lat1, lon1, lat2, lon2):
    """Great-circle (straight-line) distance in km — used only as a fallback
    when the real road-routing lookup below is unreachable."""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlambda / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


import re


def _normalize_location_name(name):
    """Normalize place name for fuzzy constant route matching."""
    if not name:
        return ""
    cleaned = re.sub(r"[^a-zA-Z0-9\s]", " ", name.lower())
    return " ".join(cleaned.split())


def get_standard_route(pickup_name, drop_name, config=None):
    """Check if a known pair of landmarks / colleges has a fixed standard distance & duration."""
    if not config or not hasattr(config, "STANDARD_ROUTE_DISTANCES"):
        return None
    routes = config.STANDARD_ROUTE_DISTANCES
    p_norm = _normalize_location_name(pickup_name)
    d_norm = _normalize_location_name(drop_name)

    if not p_norm or not d_norm or p_norm == d_norm:
        return None

    # 1. Exact normalized bidirectional match
    for (k1, k2), val in routes.items():
        k1_norm = _normalize_location_name(k1)
        k2_norm = _normalize_location_name(k2)
        if (p_norm == k1_norm and d_norm == k2_norm) or (p_norm == k2_norm and d_norm == k1_norm):
            return val

    # 2. Substring / alias match
    for (k1, k2), val in routes.items():
        k1_norm = _normalize_location_name(k1)
        k2_norm = _normalize_location_name(k2)
        match_fwd = (k1_norm in p_norm or p_norm in k1_norm) and (k2_norm in d_norm or d_norm in k2_norm)
        match_rev = (k2_norm in p_norm or p_norm in k2_norm) and (k1_norm in d_norm or d_norm in k1_norm)
        if match_fwd or match_rev:
            return val

    return None


def road_distance_km(lat1, lon1, lat2, lon2, config=None, pickup_name=None, drop_name=None):
    """Real driving-route distance in km and duration in minutes.
    1. Checks predefined constant route table for main places and colleges.
    2. Uses OpenRouteService API (with API key) for accurate Indian road routing.
    3. Falls back to OSRM demo server, and finally to Haversine straight-line calculation.
    Returns (distance_km, duration_min, source) where source is 'road' or 'straight_line'.
    """
    # 0. Check constant / standard route table for key places & colleges
    if pickup_name and drop_name and config:
        std_route = get_standard_route(pickup_name, drop_name, config)
        if std_route:
            return round(std_route[0], 2), round(std_route[1], 2), "road"

    # 1. Try OpenRouteService if API key is configured
    ors_key = getattr(config, "OPENROUTESERVICE_API_KEY", None) if config else None
    if ors_key:
        try:
            ors_url = "https://api.openrouteservice.org/v2/directions/driving-car"
            headers = {
                "Authorization": ors_key,
                "Content-Type": "application/json; charset=utf-8",
            }
            body = {
                "coordinates": [[lon1, lat1], [lon2, lat2]]
            }
            resp = requests.post(ors_url, json=body, headers=headers, timeout=6)
            if resp.status_code == 200:
                data = resp.json()
                if data.get("routes"):
                    summary = data["routes"][0].get("summary", {})
                    meters = summary.get("distance", 0)
                    seconds = summary.get("duration", 0)
                    return (
                        round(meters / 1000.0, 2),
                        round(seconds / 60.0, 2),
                        "road",
                    )
        except Exception:
            pass

    # 2. Fallback to OSRM public routing API
    base_url = (config.OSRM_URL if config else None) or "https://router.project-osrm.org"
    url = f"{base_url}/route/v1/driving/{lon1},{lat1};{lon2},{lat2}"
    try:
        resp = requests.get(url, params={"overview": "false"}, timeout=6)
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") == "Ok" and data.get("routes"):
            meters = data["routes"][0]["distance"]
            seconds = data["routes"][0].get("duration", 0)
            return (round(meters / 1000.0, 2),
                    round(seconds / 60.0, 2),
                    "road")
    except Exception:
        pass

    # 3. Fallback to straight-line haversine calculation
    dist = round(haversine_km(lat1, lon1, lat2, lon2), 2)
    duration = round(dist / 25 * 60, 2)   # estimate ~25 km/h avg city speed
    return dist, duration, "straight_line"


def calc_our_fare(distance_km, vehicle_type, config, pickup_location=None):
    """Uses the admin's per-location base fare / rate for this pickup point +
    vehicle type when set; otherwise falls back to the config default."""
    base = config.BASE_FARE
    rate = None
    if pickup_location is not None:
        if pickup_location.base_fare is not None:
            base = pickup_location.base_fare
        rate = getattr(pickup_location, f"price_{vehicle_type}", None)
    if rate is None:
        rate = config.PER_KM_RATE.get(vehicle_type, 10)
    fare = base + distance_km * rate
    return round(fare, 2)


def _surge_multiplier(platform, now=None):
    """Simulate time-of-day / day-of-week surge pricing for a competitor
    platform.  Each platform gets its own small random jitter so they
    don't all show exactly the same multiplier.

    Peak hours (8-9 AM, 6-8 PM)  → higher multiplier
    Early morning / late night    → moderate bump
    Weekend evenings              → extra bump on top
    """
    if now is None:
        now = datetime.now()

    hour = now.hour
    is_weekend = now.weekday() >= 5          # Saturday=5, Sunday=6

    # --- base surge by time-of-day ---
    if hour in (8,) or 18 <= hour < 20:      # morning-rush 8-9, evening-rush 6-8 PM
        base = 1.35
    elif hour < 6 or hour >= 22:             # early morning / late night
        base = 1.15
    elif 9 <= hour < 11:                     # post-morning-rush shoulder
        base = 1.10
    else:                                    # midday / normal hours
        base = 1.00

    # --- weekend evening bump ---
    if is_weekend and 17 <= hour < 23:
        base += 0.15

    # --- per-platform independent random jitter (±5 %) ---
    jitter = 1.0 + random.uniform(-0.05, 0.05)

    multiplier = round(base * jitter, 2)
    return max(multiplier, 1.0)              # never go below 1×


def calc_competitor_fare(distance_km, vehicle_type, platform, config,
                         duration_min=0, toll=0):
    """Return *(fare, demand_ratio, demand_increase_percent)* for a
    competitor platform using the RideAssist prototype fare service.

    These are prototype parameters only and do NOT represent the actual
    pricing of the providers.
    """
    from services.fare_service import calculate_fare

    # Map app-internal lowercase names → fare-service keys
    _provider = {"ola": "Ola", "uber": "Uber", "rapido": "Rapido"}
    _vehicle = {"bike": "Bike", "auto": "Auto", "car": "Cab"}

    provider = _provider.get(platform, platform.capitalize())
    vtype = _vehicle.get(vehicle_type, vehicle_type.capitalize())

    # Ensure a positive duration for the fare formula
    if duration_min <= 0:
        duration_min = max(round(distance_km / 25 * 60, 2), 1)

    result = calculate_fare(provider, vtype, distance_km, duration_min, toll)
    return (result["estimatedFare"],
            result["demandRatio"],
            result["demandIncreasePercent"])


def build_price_comparison(distance_km, vehicle_type, config,
                           pickup_location=None, duration_min=0):
    """Always guarantees our platform is cheapest by nudging our fare below
    the lowest competitor estimate, while staying close to our real formula.
    pickup_location, if given, lets an admin-set per-location rate apply.

    Returns *(our_fare, competitors_dict, demand_info_dict)* where
    ``competitors_dict`` maps platform → fare and ``demand_info_dict``
    maps platform → {"ratio": float, "percent": float}.
    """
    ours = calc_our_fare(distance_km, vehicle_type, config, pickup_location)
    competitors = {}
    demand_info = {}
    for platform in config.COMPETITOR_PER_KM:
        fare, ratio, percent = calc_competitor_fare(
            distance_km, vehicle_type, platform, config,
            duration_min=duration_min)
        competitors[platform] = fare
        demand_info[platform] = {"ratio": ratio, "percent": percent}

    cheapest_competitor = min(competitors.values())
    if ours >= cheapest_competitor:
        ours = round(cheapest_competitor * 0.88, 2)  # keep us ~12% below cheapest rival

    return ours, competitors, demand_info


def deep_link(platform, pickup_name, pickup_lat, pickup_lng, drop_name, drop_lat, drop_lng):
    """Best-effort deep links into the competitor apps/websites with the
    pickup & drop pre-filled where each platform's URL scheme allows it."""
    if platform == "uber":
        return (
            "https://m.uber.com/ul/?action=setPickup"
            f"&pickup[latitude]={pickup_lat}&pickup[longitude]={pickup_lng}"
            f"&pickup[nickname]={pickup_name}"
            f"&dropoff[latitude]={drop_lat}&dropoff[longitude]={drop_lng}"
            f"&dropoff[nickname]={drop_name}"
        )
    if platform == "ola":
        return (
            f"https://book.olacabs.com/?serviceType=p2p"
            f"&lat={pickup_lat}&lng={pickup_lng}"
            f"&drop_lat={drop_lat}&drop_lng={drop_lng}"
        )
    if platform == "rapido":
        return "https://www.rapido.bike/"
    return "#"


def generate_secure_otp() -> str:
    """Generate a cryptographically secure 6-digit OTP (100000 - 999999) using secrets."""
    return f"{secrets.randbelow(900000) + 100000:06d}"


def generate_otp() -> str:
    """Alias for backwards compatibility."""
    return generate_secure_otp()


def hash_otp(otp_code: str, secret_key: str) -> str:
    """Keyed HMAC-SHA256 hash for short 6-digit OTPs preventing rainbow-table precomputation."""
    if not secret_key:
        secret_key = "default-otp-secret-key"
    return hmac.new(secret_key.encode("utf-8"), otp_code.strip().encode("utf-8"), hashlib.sha256).hexdigest()


def verify_hashed_otp(stored_hash: str, candidate_code: str, secret_key: str) -> bool:
    """Constant-time verification of candidate OTP against stored HMAC hash."""
    if not stored_hash or not candidate_code:
        return False
    candidate_hash = hash_otp(candidate_code.strip(), secret_key)
    return hmac.compare_digest(stored_hash, candidate_hash)


def _cfg_get(config, key, default=""):
    """Read a setting from either a Flask app.config mapping or a Config class."""
    if isinstance(config, dict):
        return config.get(key, default)
    return getattr(config, key, default)


def _send_via_resend(config, to_email, subject, body_html, api_key):
    """Send an HTML email via Resend's HTTPS API with a strict timeout."""
    sender_name = str(_cfg_get(config, "MAIL_SENDER_NAME", "Vijayawada Cabs") or "Vijayawada Cabs").strip()
    from_email = str(
        _cfg_get(config, "RESEND_FROM_EMAIL", "")
        or _cfg_get(config, "MAIL_USERNAME", "")
        or "onboarding@resend.dev"
    ).strip()
    from_header = from_email if "<" in from_email else f"{sender_name} <{from_email}>"
    timeout = float(_cfg_get(config, "EMAIL_REQUEST_TIMEOUT", 6) or 6)

    try:
        resp = requests.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "from": from_header,
                "to": [to_email],
                "subject": subject,
                "html": body_html,
            },
            timeout=timeout,
        )
        if 200 <= resp.status_code < 300:
            return True, None
        try:
            err_payload = resp.json()
            err_msg = err_payload.get("message") or err_payload.get("error") or resp.text
        except Exception:
            err_msg = resp.text or f"HTTP {resp.status_code}"
        return False, f"Resend API error ({resp.status_code}): {err_msg}"
    except requests.Timeout:
        return False, f"Resend API request timed out after {timeout:.0f}s."
    except requests.RequestException as exc:
        return False, f"Resend API request failed: {exc}"


def _send_via_smtp(config, to_email, subject, body_html):
    """Send an HTML email via SMTP with a strict socket timeout (for local testing)."""
    mail_server = str(_cfg_get(config, "MAIL_SERVER", "") or "").strip()
    mail_port = int(_cfg_get(config, "MAIL_PORT", 587) or 587)
    mail_user = str(_cfg_get(config, "MAIL_USERNAME", "") or "").strip()
    mail_password = str(_cfg_get(config, "MAIL_PASSWORD", "") or "").strip()
    sender_name = str(_cfg_get(config, "MAIL_SENDER_NAME", "Vijayawada Cabs") or "Vijayawada Cabs").strip()
    use_tls = bool(_cfg_get(config, "MAIL_USE_TLS", True))
    use_ssl = bool(_cfg_get(config, "MAIL_USE_SSL", False)) or mail_port == 465
    timeout = float(_cfg_get(config, "SMTP_TIMEOUT_SECONDS", 6) or 6)

    if not mail_server or not mail_user or not mail_password:
        return False, "Email delivery is not configured (set RESEND_API_KEY or MAIL_USERNAME/MAIL_PASSWORD)."

    try:
        msg = MIMEText(body_html, "html")
        msg["Subject"] = subject
        msg["From"] = f"{sender_name} <{mail_user}>"
        msg["To"] = to_email

        if use_ssl:
            with smtplib.SMTP_SSL(mail_server, mail_port, timeout=timeout) as server:
                server.ehlo()
                server.login(mail_user, mail_password)
                server.sendmail(mail_user, [to_email], msg.as_string())
        else:
            with smtplib.SMTP(mail_server, mail_port, timeout=timeout) as server:
                server.ehlo()
                if use_tls:
                    server.starttls()
                    server.ehlo()
                server.login(mail_user, mail_password)
                server.sendmail(mail_user, [to_email], msg.as_string())
        return True, None
    except TimeoutError:
        return False, f"SMTP connection timed out after {timeout:.0f}s."
    except Exception as exc:
        return False, str(exc)


def send_email(config, to_email, subject, body_html):
    """Send an HTML email via Resend HTTPS API (when configured), falling back to SMTP if configured.
    Returns (ok: bool, error: str|None)."""
    resend_api_key = str(_cfg_get(config, "RESEND_API_KEY", "") or "").strip()
    if resend_api_key:
        ok, resend_err = _send_via_resend(config, to_email, subject, body_html, resend_api_key)
        if ok:
            return True, None
        mail_user = str(_cfg_get(config, "MAIL_USERNAME", "") or "").strip()
        mail_password = str(_cfg_get(config, "MAIL_PASSWORD", "") or "").strip()
        if mail_user and mail_password:
            smtp_ok, smtp_err = _send_via_smtp(config, to_email, subject, body_html)
            if smtp_ok:
                return True, None
            return False, f"{resend_err} | SMTP fallback: {smtp_err}"
        return False, resend_err
    return _send_via_smtp(config, to_email, subject, body_html)


def new_tracking_token():
    return secrets.token_urlsafe(24)


def normalize_indian_phone(phone: str) -> str:
    """Normalize Indian phone number to 10-digit format."""
    if not phone:
        return ""
    cleaned = re.sub(r"[\s\-\(\)\+]", "", str(phone).strip())
    if cleaned.startswith("91") and len(cleaned) == 12:
        cleaned = cleaned[2:]
    elif cleaned.startswith("0") and len(cleaned) == 11:
        cleaned = cleaned[1:]
    return cleaned


def is_valid_indian_phone(phone: str) -> bool:
    """Check if normalized phone number is a valid 10-digit Indian mobile number."""
    normalized = normalize_indian_phone(phone)
    if not normalized.isdigit():
        return False
    if len(normalized) != 10:
        return False
    return normalized[0] in "6789"

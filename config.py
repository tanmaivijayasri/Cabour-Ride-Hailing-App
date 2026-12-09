import os

BASE_DIR = os.path.abspath(os.path.dirname(__file__))


def normalize_database_url(raw_url: str | None) -> str:
    """Normalize DATABASE_URL so PostgreSQL explicitly uses the psycopg2 driver."""
    if not raw_url or not str(raw_url).strip():
        return "sqlite:///" + os.path.join(BASE_DIR, "instance", "cabapp.db")

    url = str(raw_url).strip()
    if url.startswith("postgresql+psycopg2://"):
        return url
    if url.startswith("postgres+psycopg2://"):
        return url.replace("postgres+psycopg2://", "postgresql+psycopg2://", 1)
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql+psycopg2://", 1)
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+psycopg2://", 1)
    return url


class Config:
    SECRET_KEY = os.environ.get("SECRET_KEY", "change-this-secret-key-in-production")

    # Database: Use DATABASE_URL from Render/PostgreSQL if provided; fallback to local SQLite
    SQLALCHEMY_DATABASE_URI = normalize_database_url(os.environ.get("DATABASE_URL"))
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    UPLOAD_FOLDER = os.path.join(BASE_DIR, "static", "uploads")
    MAX_CONTENT_LENGTH = 60 * 1024 * 1024  # 60 MB, videos are heavy

    # ---- Mobile / Email OTP configuration ----
    # OTP_SHOW_ON_SCREEN controls whether the generated 6-digit OTP is shown
    # directly on the verification screen, independent of email delivery.
    OTP_SHOW_ON_SCREEN = os.environ.get("OTP_SHOW_ON_SCREEN", "false").strip().lower() in ("true", "1", "yes")
    # Set OTP_DEVELOPMENT_MODE=true in dev; in production set to false.
    OTP_DEVELOPMENT_MODE = os.environ.get("OTP_DEVELOPMENT_MODE", "true").strip().lower() in ("true", "1", "yes")
    OTP_EXPIRY_MINUTES = 5
    OTP_MAX_ATTEMPTS = 5
    OTP_COOLDOWN_SECONDS = 45
    # In production, specify a valid SMS provider name. If unset or empty, fails safely.
    SMS_PROVIDER = os.environ.get("SMS_PROVIDER", "").strip().lower()

    # ---- Email delivery settings (Resend HTTPS API for Render + SMTP for local) ----
    # On Render Free, outbound SMTP ports are often blocked/stalled; set RESEND_API_KEY
    # to send via HTTPS (port 443). When RESEND_API_KEY is empty, SMTP is used.
    RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "").strip()
    RESEND_FROM_EMAIL = os.environ.get("RESEND_FROM_EMAIL", "onboarding@resend.dev").strip()
    EMAIL_REQUEST_TIMEOUT = float(os.environ.get("EMAIL_REQUEST_TIMEOUT", "6"))
    SMTP_TIMEOUT_SECONDS = float(os.environ.get("SMTP_TIMEOUT_SECONDS", "6"))

    # ---- SMTP settings for local OTP / guardian tracking mails ----
    # For Gmail: turn on 2FA and create an "App Password" - normal password will not work.
    MAIL_SERVER = os.environ.get("MAIL_SERVER", "smtp.gmail.com").strip()
    MAIL_PORT = int(os.environ.get("MAIL_PORT", 587))
    MAIL_USE_TLS = os.environ.get("MAIL_USE_TLS", "true").strip().lower() in ("true", "1", "yes")
    MAIL_USE_SSL = os.environ.get("MAIL_USE_SSL", "false").strip().lower() in ("true", "1", "yes")
    MAIL_USERNAME = os.environ.get("MAIL_USERNAME", "").strip()
    MAIL_PASSWORD = os.environ.get("MAIL_PASSWORD", "").strip()
    MAIL_SENDER_NAME = os.environ.get("MAIL_SENDER_NAME", "Vijayawada Cabs").strip()

    # ---- Ollama local LLM chatbot ----
    OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434/api/generate")
    OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3.2")

    # ---- Google Gemini Live API (Realtime Voice) ----
    # Strictly backend-only: never hardcode or send this key to any client.
    GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
    GEMINI_LIVE_MODEL = os.environ.get(
        "GEMINI_LIVE_MODEL", "gemini-2.5-flash-native-audio-preview-12-2025"
    ).strip()
    GEMINI_EPHEMERAL_TTL_MINUTES = int(os.environ.get("GEMINI_EPHEMERAL_TTL_MINUTES", 30))
    GEMINI_NEW_SESSION_TTL_MINUTES = int(os.environ.get("GEMINI_NEW_SESSION_TTL_MINUTES", 2))

    # ---- OpenRouteService (Accurate road routing + distance) ----
    OPENROUTESERVICE_API_KEY = os.environ.get("OPENROUTESERVICE_API_KEY", "")

    # ---- Road-distance routing (OSRM fallback) ----
    # Free, no-API-key routing service used as fallback when ORS is unreachable.
    OSRM_URL = os.environ.get("OSRM_URL", "https://router.project-osrm.org")

    # ---- Constant / Standard Routes for Main Places and Colleges (km, min) ----
    # Predefined accurate road distances between prominent Vijayawada hubs & colleges.
    # When either direction is selected, these constant values are used.
    STANDARD_ROUTE_DISTANCES = {
        # --- From Kanaka Durga Temple ---
        ("Kanaka Durga Temple", "Benz Circle"): (7.0, 18.0),
        ("Kanaka Durga Temple", "PVP Square Mall"): (6.8, 17.0),
        ("Kanaka Durga Temple", "Vijayawada Railway Station"): (3.5, 10.0),
        ("Kanaka Durga Temple", "Governorpet Bus Stand"): (3.8, 10.0),
        ("Kanaka Durga Temple", "Pandit Nehru Bus Station (PNBS)"): (3.8, 10.0),
        ("Kanaka Durga Temple", "Vijayawada International Airport (Gannavaram)"): (23.0, 42.0),
        ("Kanaka Durga Temple", "SRM University AP, Andhra Pradesh"): (26.0, 48.0),
        ("Kanaka Durga Temple", "KL University (Vaddeswaram)"): (15.0, 28.0),
        ("Kanaka Durga Temple", "VR Siddhartha Engineering College (VRSEC)"): (13.0, 30.0),
        ("Kanaka Durga Temple", "PB Siddhartha College of Arts & Science"): (6.5, 16.0),
        ("Kanaka Durga Temple", "Andhra Loyola College"): (8.5, 20.0),
        ("Kanaka Durga Temple", "VIT-AP University"): (28.0, 50.0),
        ("Kanaka Durga Temple", "AIIMS Mangalagiri"): (16.0, 28.0),
        ("Kanaka Durga Temple", "Mangalagiri"): (13.5, 25.0),
        ("Kanaka Durga Temple", "Autonagar"): (9.5, 22.0),
        ("Kanaka Durga Temple", "Patamata"): (8.0, 20.0),
        ("Kanaka Durga Temple", "Poranki"): (14.0, 32.0),
        ("Kanaka Durga Temple", "Currency Nagar"): (8.5, 20.0),
        ("Kanaka Durga Temple", "Trendset Mall"): (7.2, 18.0),
        ("Kanaka Durga Temple", "Bhavani Island / Punnami Ghat"): (3.0, 8.0),
        ("Kanaka Durga Temple", "Gunadala Mary Matha Shrine"): (9.0, 22.0),
        ("Kanaka Durga Temple", "Gannavaram"): (24.0, 44.0),
        ("Kanaka Durga Temple", "Gollapudi"): (6.5, 15.0),
        ("Kanaka Durga Temple", "Enikepadu"): (12.5, 26.0),

        # --- From Vijayawada Railway Station ---
        ("Vijayawada Railway Station", "Benz Circle"): (4.5, 12.0),
        ("Vijayawada Railway Station", "PVP Square Mall"): (4.2, 11.0),
        ("Vijayawada Railway Station", "Governorpet Bus Stand"): (2.0, 6.0),
        ("Vijayawada Railway Station", "Pandit Nehru Bus Station (PNBS)"): (2.0, 6.0),
        ("Vijayawada Railway Station", "Vijayawada International Airport (Gannavaram)"): (20.0, 35.0),
        ("Vijayawada Railway Station", "SRM University AP, Andhra Pradesh"): (25.0, 45.0),
        ("Vijayawada Railway Station", "KL University (Vaddeswaram)"): (14.0, 26.0),
        ("Vijayawada Railway Station", "VR Siddhartha Engineering College (VRSEC)"): (11.5, 25.0),
        ("Vijayawada Railway Station", "PB Siddhartha College of Arts & Science"): (4.8, 12.0),
        ("Vijayawada Railway Station", "Andhra Loyola College"): (6.2, 15.0),
        ("Vijayawada Railway Station", "VIT-AP University"): (27.0, 48.0),
        ("Vijayawada Railway Station", "AIIMS Mangalagiri"): (15.0, 27.0),
        ("Vijayawada Railway Station", "Mangalagiri"): (14.0, 26.0),
        ("Vijayawada Railway Station", "Autonagar"): (7.5, 18.0),
        ("Vijayawada Railway Station", "Patamata"): (5.5, 14.0),
        ("Vijayawada Railway Station", "Poranki"): (12.0, 28.0),
        ("Vijayawada Railway Station", "Currency Nagar"): (6.5, 15.0),
        ("Vijayawada Railway Station", "Trendset Mall"): (5.0, 13.0),
        ("Vijayawada Railway Station", "Bhavani Island / Punnami Ghat"): (5.5, 14.0),
        ("Vijayawada Railway Station", "Gunadala Mary Matha Shrine"): (6.0, 15.0),
        ("Vijayawada Railway Station", "Gannavaram"): (21.0, 38.0),
        ("Vijayawada Railway Station", "Gollapudi"): (7.0, 16.0),
        ("Vijayawada Railway Station", "Enikepadu"): (9.5, 20.0),

        # --- From Benz Circle ---
        ("Benz Circle", "PVP Square Mall"): (0.6, 2.0),
        ("Benz Circle", "Governorpet Bus Stand"): (3.8, 10.0),
        ("Benz Circle", "Pandit Nehru Bus Station (PNBS)"): (3.8, 10.0),
        ("Benz Circle", "Vijayawada International Airport (Gannavaram)"): (18.5, 30.0),
        ("Benz Circle", "SRM University AP, Andhra Pradesh"): (22.0, 40.0),
        ("Benz Circle", "KL University (Vaddeswaram)"): (11.0, 20.0),
        ("Benz Circle", "VR Siddhartha Engineering College (VRSEC)"): (5.7, 12.0),
        ("Benz Circle", "PB Siddhartha College of Arts & Science"): (1.2, 4.0),
        ("Benz Circle", "Andhra Loyola College"): (2.0, 5.0),
        ("Benz Circle", "VIT-AP University"): (24.0, 42.0),
        ("Benz Circle", "AIIMS Mangalagiri"): (12.0, 22.0),
        ("Benz Circle", "Mangalagiri"): (11.0, 20.0),
        ("Benz Circle", "Autonagar"): (3.2, 8.0),
        ("Benz Circle", "Patamata"): (1.8, 5.0),
        ("Benz Circle", "Poranki"): (6.5, 15.0),
        ("Benz Circle", "Currency Nagar"): (2.5, 6.0),
        ("Benz Circle", "Trendset Mall"): (0.8, 3.0),
        ("Benz Circle", "Bhavani Island / Punnami Ghat"): (8.5, 22.0),
        ("Benz Circle", "Gunadala Mary Matha Shrine"): (4.5, 12.0),
        ("Benz Circle", "Gannavaram"): (19.5, 32.0),
        ("Benz Circle", "Gollapudi"): (11.5, 26.0),
        ("Benz Circle", "Enikepadu"): (6.5, 14.0),

        # --- From Pandit Nehru Bus Station / Governorpet ---
        ("Governorpet Bus Stand", "PVP Square Mall"): (3.5, 9.0),
        ("Governorpet Bus Stand", "Vijayawada International Airport (Gannavaram)"): (19.5, 34.0),
        ("Governorpet Bus Stand", "SRM University AP, Andhra Pradesh"): (24.0, 44.0),
        ("Governorpet Bus Stand", "KL University (Vaddeswaram)"): (12.5, 22.0),
        ("Governorpet Bus Stand", "VR Siddhartha Engineering College (VRSEC)"): (10.5, 24.0),
        ("Governorpet Bus Stand", "PB Siddhartha College of Arts & Science"): (4.0, 10.0),
        ("Governorpet Bus Stand", "Andhra Loyola College"): (5.5, 14.0),
        ("Governorpet Bus Stand", "VIT-AP University"): (26.0, 46.0),
        ("Governorpet Bus Stand", "AIIMS Mangalagiri"): (13.5, 24.0),
        ("Governorpet Bus Stand", "Mangalagiri"): (13.0, 24.0),
        ("Governorpet Bus Stand", "Autonagar"): (6.5, 16.0),
        ("Governorpet Bus Stand", "Patamata"): (4.8, 12.0),
        ("Governorpet Bus Stand", "Poranki"): (11.0, 25.0),
        ("Governorpet Bus Stand", "Currency Nagar"): (5.5, 14.0),
        ("Governorpet Bus Stand", "Trendset Mall"): (4.2, 11.0),
        ("Governorpet Bus Stand", "Bhavani Island / Punnami Ghat"): (5.0, 12.0),
        ("Governorpet Bus Stand", "Gunadala Mary Matha Shrine"): (6.5, 16.0),

        # --- From PVP Square Mall ---
        ("PVP Square Mall", "Vijayawada International Airport (Gannavaram)"): (18.0, 29.0),
        ("PVP Square Mall", "SRM University AP, Andhra Pradesh"): (22.5, 40.0),
        ("PVP Square Mall", "KL University (Vaddeswaram)"): (11.5, 21.0),
        ("PVP Square Mall", "VR Siddhartha Engineering College (VRSEC)"): (8.0, 17.0),
        ("PVP Square Mall", "PB Siddhartha College of Arts & Science"): (1.0, 3.0),
        ("PVP Square Mall", "Andhra Loyola College"): (2.2, 6.0),
        ("PVP Square Mall", "Mangalagiri"): (11.5, 21.0),
        ("PVP Square Mall", "Autonagar"): (3.5, 9.0),
        ("PVP Square Mall", "Patamata"): (2.0, 5.0),
        ("PVP Square Mall", "Poranki"): (7.0, 16.0),

        # --- From Vijayawada International Airport (Gannavaram) ---
        ("Vijayawada International Airport (Gannavaram)", "SRM University AP, Andhra Pradesh"): (38.0, 55.0),
        ("Vijayawada International Airport (Gannavaram)", "KL University (Vaddeswaram)"): (29.0, 45.0),
        ("Vijayawada International Airport (Gannavaram)", "VR Siddhartha Engineering College (VRSEC)"): (14.0, 22.0),
        ("Vijayawada International Airport (Gannavaram)", "PB Siddhartha College of Arts & Science"): (19.0, 32.0),
        ("Vijayawada International Airport (Gannavaram)", "Andhra Loyola College"): (17.5, 28.0),
        ("Vijayawada International Airport (Gannavaram)", "VIT-AP University"): (42.0, 60.0),
        ("Vijayawada International Airport (Gannavaram)", "AIIMS Mangalagiri"): (30.0, 46.0),
        ("Vijayawada International Airport (Gannavaram)", "Mangalagiri"): (28.0, 45.0),
        ("Vijayawada International Airport (Gannavaram)", "Autonagar"): (15.5, 25.0),
        ("Vijayawada International Airport (Gannavaram)", "Patamata"): (18.0, 30.0),
        ("Vijayawada International Airport (Gannavaram)", "Poranki"): (17.0, 28.0),
        ("Vijayawada International Airport (Gannavaram)", "Currency Nagar"): (16.5, 26.0),
        ("Vijayawada International Airport (Gannavaram)", "Gannavaram"): (2.0, 5.0),
        ("Vijayawada International Airport (Gannavaram)", "Enikepadu"): (12.0, 20.0),

        # --- Inter-Colleges and Other Key Hubs ---
        ("SRM University AP, Andhra Pradesh", "VIT-AP University"): (8.5, 15.0),
        ("SRM University AP, Andhra Pradesh", "AIIMS Mangalagiri"): (14.0, 25.0),
        ("SRM University AP, Andhra Pradesh", "Mangalagiri"): (16.0, 30.0),
        ("SRM University AP, Andhra Pradesh", "KL University (Vaddeswaram)"): (18.0, 32.0),
        ("SRM University AP, Andhra Pradesh", "VR Siddhartha Engineering College (VRSEC)"): (28.0, 50.0),
        ("SRM University AP, Andhra Pradesh", "Autonagar"): (24.0, 42.0),
        ("SRM University AP, Andhra Pradesh", "Poranki"): (26.0, 46.0),

        ("KL University (Vaddeswaram)", "AIIMS Mangalagiri"): (6.5, 12.0),
        ("KL University (Vaddeswaram)", "Mangalagiri"): (5.0, 10.0),
        ("KL University (Vaddeswaram)", "VR Siddhartha Engineering College (VRSEC)"): (15.0, 30.0),
        ("KL University (Vaddeswaram)", "Autonagar"): (12.0, 22.0),
        ("KL University (Vaddeswaram)", "Patamata"): (10.0, 18.0),

        ("VR Siddhartha Engineering College (VRSEC)", "Poranki"): (2.5, 6.0),
        ("VR Siddhartha Engineering College (VRSEC)", "Autonagar"): (4.5, 10.0),
        ("VR Siddhartha Engineering College (VRSEC)", "Andhra Loyola College"): (6.0, 14.0),
        ("VR Siddhartha Engineering College (VRSEC)", "PB Siddhartha College of Arts & Science"): (6.8, 15.0),
        ("VR Siddhartha Engineering College (VRSEC)", "Patamata"): (6.0, 12.0),

        ("Andhra Loyola College", "PB Siddhartha College of Arts & Science"): (2.5, 7.0),
        ("Andhra Loyola College", "Gunadala Mary Matha Shrine"): (3.0, 8.0),
        ("Andhra Loyola College", "Autonagar"): (4.0, 10.0),
        ("Andhra Loyola College", "Patamata"): (2.5, 6.0),

        ("AIIMS Mangalagiri", "Mangalagiri"): (2.5, 5.0),
        ("Bhavani Island / Punnami Ghat", "Gollapudi"): (4.5, 10.0),
    }

    # ---- Google Maps (accurate distance + live-location maps) ----
    # Get a key at https://console.cloud.google.com/google/maps-apis with the
    # "Distance Matrix API" and "Maps Embed API" enabled for the project.
    # Leaving this blank makes the app fall back to straight-line (haversine)
    # distance and free OpenStreetMap embeds — everything still works without
    # a key, just less precise on real road distance.
    GOOGLE_MAPS_API_KEY = os.environ.get("GOOGLE_MAPS_API_KEY", "")

    # ---- Ride pricing ----
    # These are OUR platform's base rates (kept lower than the competition on purpose).
    BASE_FARE = 25          # flat pickup charge in INR
    PER_KM_RATE = {"bike": 6, "auto": 9, "car": 12}

    # Sample / estimated per-km rates used ONLY when live competitor prices
    # cannot be fetched (Ola / Uber / Rapido do not expose a public pricing
    # API, so this app always shows clearly-labelled ESTIMATED figures for
    # them, and computes our own price from the real formula above).
    COMPETITOR_PER_KM = {
        "ola":    {"bike": 7.5, "auto": 11.5, "car": 15.0},
        "uber":   {"bike": 8.0, "auto": 12.0, "car": 16.0},
        "rapido": {"bike": 6.8, "auto": 10.5, "car": 14.0},
    }
    COMPETITOR_BASE = {"ola": 30, "uber": 35, "rapido": 20}

    ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "admin@vijayawadacabs.local")
    ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")

    # ---- Safety, SOS & Unexpected Stop Detection ----
    STOP_RADIUS_METERS = float(os.environ.get("STOP_RADIUS_METERS", "50.0"))
    STOP_THRESHOLD_MINUTES = float(os.environ.get("STOP_THRESHOLD_MINUTES", "15.0"))
    STALE_GPS_TIMEOUT_SECONDS = int(os.environ.get("STALE_GPS_TIMEOUT_SECONDS", "180"))
    SOS_COUNTDOWN_SECONDS = int(os.environ.get("SOS_COUNTDOWN_SECONDS", "5"))

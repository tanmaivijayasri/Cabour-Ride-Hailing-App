"""Voice Ride-Booking Assistant helpers for Vijayawada Cabs.

Provides:
- English + Telugu language detection and normalization
- Fuzzy English + Telugu location and vehicle-type matching against AllowedLocation
- Deterministic English + Telugu slot extraction for fallback & quoting
- Google Gemini Live API ephemeral token minting (v1alpha/auth_tokens)
- Gemini Live tool declarations & system instructions
- Ollama voice fallback response generation
"""

from __future__ import annotations

import difflib
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import requests


TELUGU_CHAR_RE = re.compile(r"[\u0C00-\u0C7F]")

ROMANIZED_TELUGU_MARKERS = {
    "kavali",
    "kaavali",
    "vellali",
    "nundi",
    "nunchi",
    "varaku",
    "entha",
    "cheyandi",
    "cheyyi",
    "chey",
    "naku",
    "naaku",
    "pampandi",
    "telugu",
    "ikkada",
    "akkada",
    "bava",
    "anna",
    "bandi",
}

VEHICLE_ALIASES: dict[str, tuple[str, ...]] = {
    "bike": (
        "bike",
        "bikes",
        "two wheeler",
        "2 wheeler",
        "scooter",
        "scooty",
        "moto",
        "motorcycle",
        "బైక్",
        "బైకు",
        "బైక్ కావాలి",
        "మోటార్ సైకిల్",
        "స్కూటర్",
        "స్కూటీ",
    ),
    "auto": (
        "auto",
        "autos",
        "autorickshaw",
        "auto rickshaw",
        "rickshaw",
        "tuk tuk",
        "ఆటో",
        "ఆటో రిక్షా",
        "ఆటోరిక్షా",
    ),
    "car": (
        "car",
        "cars",
        "cab",
        "cabs",
        "taxi",
        "sedan",
        "mini",
        "suv",
        "కారు",
        "కార్",
        "క్యాబ్",
        "టాక్సీ",
    ),
}

# Canonical AllowedLocation.name -> English & Telugu aliases
LOCATION_ALIASES: dict[str, tuple[str, ...]] = {
    "Vijayawada Railway Station": (
        "vijayawada railway station",
        "railway station",
        "vijayawada station",
        "vja railway station",
        "vja station",
        "rail station",
        "train station",
        "station",
        "విజయవాడ రైల్వే స్టేషన్",
        "రైల్వే స్టేషన్",
        "స్టేషన్",
    ),
    "Benz Circle": (
        "benz circle",
        "benz",
        "benez circle",
        "benz circle center",
        "బెంజ్ సర్కిల్",
        "బెంజ్",
        "బెంజ్ సెంటర్",
    ),
    "PVP Square Mall": (
        "pvp square mall",
        "pvp square",
        "pvp mall",
        "pvp",
        "పివిపి స్క్వేర్ మాల్",
        "పివిపి మాల్",
        "పివిపి",
    ),
    "Kanaka Durga Temple": (
        "kanaka durga temple",
        "kanakadurga temple",
        "kanaka durga",
        "kanakadurga",
        "durga temple",
        "indrakeeladri",
        "temple",
        "కనకదుర్గ గుడి",
        "కనకదుర్గమ్మ గుడి",
        "కనక దుర్గ ఆలయం",
        "దుర్గ గుడి",
        "దుర్గమ్మ గుడి",
        "గుడి",
    ),
    "Governorpet Bus Stand": (
        "governorpet bus stand",
        "governorpet",
        "governor pet",
        "governor pet bus stand",
        "గవర్నర్పేట బస్టాండ్",
        "గవర్నర్పేట",
        "గవర్నర్ పేట",
    ),
    "Pandit Nehru Bus Station (PNBS)": (
        "pandit nehru bus station (pnbs)",
        "pandit nehru bus station",
        "pandit nehru",
        "pnbs",
        "nehru bus stand",
        "vijayawada bus stand",
        "bus station",
        "bus stand",
        "పండిట్ నెహ్రూ బస్ స్టేషన్",
        "పిఎన్బిఎస్",
        "బస్ స్టేషన్",
        "బస్టాండ్",
        "నెహ్రూ బస్ స్టేషన్",
    ),
    "Vijayawada International Airport (Gannavaram)": (
        "vijayawada international airport (gannavaram)",
        "vijayawada international airport",
        "vijayawada airport",
        "gannavaram airport",
        "airport",
        "విజయవాడ విమానాశ్రయం",
        "విజయవాడ ఎయిర్‌పోర్ట్",
        "విజయవాడ ఎయిర్పోర్ట్",
        "విజయవాడ ఎయిర్ పోర్ట్",
        "గన్నవరం ఎయిర్‌పోర్ట్",
        "గన్నవరం ఎయిర్పోర్ట్",
        "గన్నవరం ఎయిర్ పోర్ట్",
        "విమానాశ్రయం",
        "ఎయిర్‌పోర్ట్",
        "ఎయిర్పోర్ట్",
        "ఎయిర్ పోర్ట్",
    ),
    "SRM University AP, Andhra Pradesh": (
        "srm university ap, andhra pradesh",
        "srm university ap",
        "srm university",
        "srm ap",
        "srm",
        "ఎస్ఆర్ఎం యూనివర్సిటీ",
        "ఎస్ఆర్ఎం ఏపీ",
        "ఎస్ఆర్ఎం కాలేజీ",
        "ఎస్ఆర్ఎం",
    ),
    "KL University (Vaddeswaram)": (
        "kl university (vaddeswaram)",
        "kl university",
        "klu",
        "kl",
        "vaddeswaram",
        "కెఎల్ యూనివర్సిటీ",
        "కెఎల్ యు",
        "కెఎల్",
        "వడ్డేశ్వరం",
    ),
    "VR Siddhartha Engineering College (VRSEC)": (
        "vr siddhartha engineering college (vrsec)",
        "vr siddhartha engineering college",
        "vr siddhartha",
        "vrsec",
        "siddhartha engineering",
        "kanuru siddhartha",
        "విఆర్ సిద్ధార్థ",
        "విఆర్ఎస్ఈసి",
        "సిద్ధార్థ ఇంజనీరింగ్ కాలేజీ",
        "సిద్ధార్థ కాలేజీ",
    ),
    "PB Siddhartha College of Arts & Science": (
        "pb siddhartha college of arts & science",
        "pb siddhartha",
        "siddhartha arts",
        "పిబి సిద్ధార్థ",
        "పిబి సిద్ధార్థ కాలేజీ",
    ),
    "Andhra Loyola College": (
        "andhra loyola college",
        "andhra loyola",
        "loyola college",
        "loyola",
        "ఆంధ్ర లయోలా",
        "లయోలా కాలేజీ",
        "లయోలా",
    ),
    "VIT-AP University": (
        "vit-ap university",
        "vit ap university",
        "vit-ap",
        "vit ap",
        "vit university",
        "vit",
        "విఐటి ఏపీ",
        "విఐటి",
        "విట్ ఏపీ",
        "విట్",
    ),
    "AIIMS Mangalagiri": (
        "aiims mangalagiri",
        "aiims",
        "ఎయిమ్స్ మంగళగిరి",
        "ఎయిమ్స్",
    ),
    "Mangalagiri": (
        "mangalagiri",
        "మంగళగిరి",
    ),
    "Autonagar": (
        "autonagar",
        "auto nagar",
        "ఆటోనగర్",
        "ఆటో నగర్",
    ),
    "Poranki": (
        "poranki",
        "పోరంకి",
    ),
    "Patamata": (
        "patamata",
        "పటమట",
    ),
    "Currency Nagar": (
        "currency nagar",
        "కరెన్సీ నగర్",
    ),
    "Trendset Mall": (
        "trendset mall",
        "trendset",
        "ట్రెండ్‌సెట్ మాల్",
        "ట్రెండ్ సెట్ మాల్",
        "ట్రెండ్ సెట్",
    ),
    "Bhavani Island / Punnami Ghat": (
        "bhavani island / punnami ghat",
        "bhavani island",
        "punnami ghat",
        "bhavani",
        "ghat",
        "భవానీ ద్వీపం",
        "భవానీ ఐలాండ్",
        "పున్నమి ఘాట్",
        "భవానీ",
    ),
    "Gunadala Mary Matha Shrine": (
        "gunadala mary matha shrine",
        "gunadala church",
        "mary matha",
        "gunadala",
        "గుణదల మేరీ మాత",
        "గుణదల చర్చి",
        "మేరీ మాత",
        "గుణదల",
    ),
    "Gannavaram": (
        "gannavaram",
        "గన్నవరం",
    ),
    "Gollapudi": (
        "gollapudi",
        "గొల్లపూడి",
    ),
    "Enikepadu": (
        "enikepadu",
        "ఎనికేపాడు",
    ),
}


def resolve_language(text: str | None, preferred: str | None = "auto") -> str:
    """Resolve effective response language ('en' or 'te')."""
    pref = (preferred or "auto").strip().lower()
    if pref in ("en", "te"):
        return pref

    raw = (text or "").strip()
    if not raw:
        return "en"

    if TELUGU_CHAR_RE.search(raw):
        return "te"

    low = raw.lower()
    if "in telugu" in low or "telugu lo" in low or "speak telugu" in low:
        return "te"

    tokens = set(re.findall(r"[a-z]+", low))
    if tokens & ROMANIZED_TELUGU_MARKERS:
        return "te"

    return "en"


def _normalize_text(text: str | None) -> str:
    """Lowercase and normalize whitespace/punctuation while preserving Telugu script."""
    if not text:
        return ""
    s = str(text).replace("\u200c", "").replace("\u200d", "").lower()
    cleaned = re.sub(r"[^\w\s\u0C00-\u0C7F]", " ", s)
    return " ".join(cleaned.split())


def _strip_telugu_case_suffix(word_or_phrase: str) -> str:
    """Strip common attached Telugu postpositions (కి, కు, లో, నుండి, నుంచి, వరకు)."""
    if not word_or_phrase:
        return ""
    return re.sub(r"(?:నుండి|నుంచి|వరకు|కి|కు|లో)$", "", word_or_phrase).strip()


def normalize_vehicle_type(raw: str | None, default: str = "car") -> str:
    """Normalize English or Telugu vehicle name to 'bike', 'auto', or 'car'."""
    norm = _normalize_text(raw)
    if not norm:
        return default
    for canonical, aliases in VEHICLE_ALIASES.items():
        for alias in aliases:
            alias_norm = _normalize_text(alias)
            if norm == alias_norm or re.search(rf"(?<!\w){re.escape(alias_norm)}(?!\w)", norm):
                return canonical
    return default


def extract_vehicle_from_text(text: str | None) -> str | None:
    """Extract vehicle type from free text if explicitly mentioned, else None."""
    norm = _normalize_text(text)
    if not norm:
        return None
    # Check longest aliases first so 'auto nagar' isn't misread as 'auto'
    cleaned = norm
    for aut_alias in ("auto nagar", "autonagar", "ఆటోనగర్", "ఆటో నగర్"):
        cleaned = cleaned.replace(_normalize_text(aut_alias), " ")

    candidates: list[tuple[int, str, str]] = []
    for canonical, aliases in VEHICLE_ALIASES.items():
        for alias in aliases:
            alias_norm = _normalize_text(alias)
            if alias_norm:
                candidates.append((len(alias_norm), canonical, alias_norm))
    candidates.sort(reverse=True)

    for _length, canonical, alias_norm in candidates:
        if re.search(rf"(?<!\w){re.escape(alias_norm)}(?!\w)", cleaned) or (
            TELUGU_CHAR_RE.search(alias_norm) and alias_norm in cleaned
        ):
            return canonical
    return None


def _build_location_index(locations: list[Any]) -> list[tuple[Any, str, list[str]]]:
    """Build [(loc_obj, normalized_name, [normalized_aliases...])] sorted thoughtfully."""
    indexed = []
    for loc in locations:
        aliases = list(LOCATION_ALIASES.get(loc.name, ()))
        aliases.insert(0, loc.name)
        norm_aliases = []
        seen = set()
        for a in aliases:
            na = _normalize_text(a)
            if na and na not in seen:
                seen.add(na)
                norm_aliases.append(na)
        indexed.append((loc, _normalize_text(loc.name), norm_aliases))
    return indexed


def match_location(query: str | None, locations: list[Any]) -> tuple[Any | None, list[str]]:
    """Fuzzy match English or Telugu place string against AllowedLocation records."""
    norm_q = _normalize_text(query)
    if not norm_q or not locations:
        return None, [l.name for l in locations[:5]]

    stripped_q = _strip_telugu_case_suffix(norm_q)
    queries = [norm_q] if stripped_q == norm_q or not stripped_q else [norm_q, stripped_q]

    indexed = _build_location_index(locations)

    # 1. Exact match on canonical name or any alias
    for q in queries:
        for loc, norm_name, norm_aliases in indexed:
            if q == norm_name or q in norm_aliases:
                return loc, []

    # 2. Substring / contained alias match (longest alias wins)
    best_sub = None
    best_sub_len = 0
    for q in queries:
        for loc, _norm_name, norm_aliases in indexed:
            for alias in norm_aliases:
                if len(alias) >= 2 and (alias in q or (len(q) >= 3 and q in alias)):
                    score_len = len(alias) if alias in q else len(q)
                    if score_len > best_sub_len:
                        best_sub_len = score_len
                        best_sub = loc
    if best_sub is not None:
        return best_sub, []

    # 3. Fuzzy similarity via difflib across canonical names & aliases
    scored: list[tuple[float, Any]] = []
    for loc, _norm_name, norm_aliases in indexed:
        best_ratio = 0.0
        for q in queries:
            for alias in norm_aliases:
                ratio = difflib.SequenceMatcher(None, q, alias).ratio()
                if ratio > best_ratio:
                    best_ratio = ratio
        scored.append((best_ratio, loc))

    scored.sort(key=lambda item: item[0], reverse=True)
    top_ratio, top_loc = scored[0]
    if top_ratio >= 0.65:
        return top_loc, []

    suggestions = [loc.name for _, loc in scored[:4]]
    return None, suggestions


def find_locations_in_text(text: str | None, locations: list[Any]) -> list[tuple[int, Any]]:
    """Find ordered occurrences of approved locations inside free English/Telugu text."""
    norm_text = _normalize_text(text)
    if not norm_text or not locations:
        return []

    indexed = _build_location_index(locations)
    # Build (alias_len, alias, loc) sorted longest first to prevent partial shadowing
    alias_entries: list[tuple[int, str, Any]] = []
    for loc, _norm_name, norm_aliases in indexed:
        for alias in norm_aliases:
            if len(alias) >= 2:
                alias_entries.append((len(alias), alias, loc))
    alias_entries.sort(key=lambda item: item[0], reverse=True)

    matches: list[tuple[int, int, Any]] = []
    used_spans: list[tuple[int, int]] = []
    seen_loc_ids: set[int] = set()

    for _length, alias, loc in alias_entries:
        if TELUGU_CHAR_RE.search(alias):
            pattern = re.escape(alias)
        else:
            pattern = rf"(?<!\w){re.escape(alias)}(?!\w)"
        for m in re.finditer(pattern, norm_text):
            start, end = m.span()
            if any(not (end <= s or start >= e) for s, e in used_spans):
                continue
            used_spans.append((start, end))
            if loc.id not in seen_loc_ids:
                seen_loc_ids.add(loc.id)
                matches.append((start, end, loc))

    matches.sort(key=lambda item: item[0])
    return [(start, loc) for start, _end, loc in matches]


def extract_ride_slots(
    text: str | None,
    locations: list[Any],
    current_draft: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministically extract pickup, drop, vehicle_type, otp, and intent from EN/TE text."""
    draft = dict(current_draft or {})
    raw = (text or "").strip()
    low = raw.lower()
    norm = _normalize_text(raw)

    pickup_name = draft.get("pickup")
    drop_name = draft.get("drop")
    raw_draft_vehicle = (draft.get("vehicle_type") or "").strip()
    vehicle_type = normalize_vehicle_type(raw_draft_vehicle, default="") if raw_draft_vehicle else ""

    # Extract explicit vehicle mention
    mentioned_vehicle = extract_vehicle_from_text(raw)
    if mentioned_vehicle:
        vehicle_type = mentioned_vehicle

    # Extract 6-digit OTP if present
    otp_match = re.search(r"\b(\d{6})\b", raw)
    extracted_otp = otp_match.group(1) if otp_match else draft.get("otp")

    # Try directional patterns in English & Telugu first
    directional_patterns = [
        # English: from X to Y
        r"(?:from|pickup(?:\s+at|\s+from)?)\s+(.+?)\s+(?:to|drop(?:\s+at)?|till)\s+(.+)",
        # Telugu: X నుండి/నుంచి Y వరకు/కి/కు/టు
        r"(.+?)\s+(?:నుండి|నుంచి|nundi|nunchi)\s+(.+?)\s+(?:వరకు|కు|కి|టు|varaku|ki|ku|to)(?:\s|$)",
        r"(.+?)\s+(?:నుండి|నుంచి|nundi|nunchi)\s+(.+)",
        # Generic X to Y
        r"(.+?)\s+(?:to|టు)\s+(.+)",
    ]

    dir_matched = False
    for pat in directional_patterns:
        m = re.search(pat, norm)
        if m:
            p_cand, _ = match_location(m.group(1), locations)
            d_cand, _ = match_location(m.group(2), locations)
            if p_cand and d_cand and p_cand.id != d_cand.id:
                pickup_name = p_cand.name
                drop_name = d_cand.name
                dir_matched = True
                break

    if not dir_matched:
        ordered = find_locations_in_text(raw, locations)
        if len(ordered) >= 2:
            pickup_name = ordered[0][1].name
            for _pos, cand in ordered[1:]:
                if cand.name != pickup_name:
                    drop_name = cand.name
                    break
        elif len(ordered) == 1:
            loc_obj = ordered[0][1]
            # Check explicit drop/pickup markers around single mention
            is_drop_cue = any(
                k in norm
                for k in ("drop", "to ", "వరకు", "కి వెళ్ళ", "కు వెళ్ళ", "వెళ్ళాలి", "vellali", "destination")
            )
            is_pickup_cue = any(
                k in norm
                for k in ("pickup", "from ", "నుండి", "నుంచి", "nundi", "nunchi")
            )
            if is_drop_cue and not is_pickup_cue:
                if loc_obj.name != pickup_name:
                    drop_name = loc_obj.name
            elif is_pickup_cue and not is_drop_cue:
                pickup_name = loc_obj.name
            else:
                if not pickup_name:
                    pickup_name = loc_obj.name
                elif not drop_name and loc_obj.name != pickup_name:
                    drop_name = loc_obj.name
                elif pickup_name and drop_name and loc_obj.name != pickup_name:
                    drop_name = loc_obj.name

    # Intent classification
    intent = "chat"
    if any(k in low or k in raw for k in ("locations", "places", "where can", "స్థలాలు", "ప్రాంతాలు", "లొకేషన్లు")):
        intent = "get_locations"
    elif any(k in low or k in raw for k in ("send otp", "otp send", "request otp", "ఓటీపీ పంప", "ఓటిపి పంప", "otp పంప")):
        intent = "send_otp"
    elif any(k in low or k in raw for k in ("record video", "camera", "video", "వీడియో", "కెమెరా")):
        intent = "open_video_recorder"
    elif any(
        k in low or k in raw
        for k in ("confirm booking", "confirm ride", "book now", "confirm", "బుక్ చేయ", "కన్ఫర్మ్", "నిర్ధారించ")
    ):
        intent = "confirm_booking"
    elif pickup_name and drop_name:
        intent = "quote_ride"
    elif any(
        k in low or k in raw
        for k in ("book", "ride", "cab", "fare", "price", "quote", "రైడ్", "క్యాబ్", "బుక్", "ధర", "ఛార్జీ")
    ):
        intent = "quote_ride"

    return {
        "pickup": pickup_name,
        "drop": drop_name,
        "vehicle_type": vehicle_type,
        "otp": extracted_otp,
        "intent": intent,
    }


def get_gemini_tool_declarations() -> list[dict[str, Any]]:
    """Return Gemini Live function declarations for ride booking."""
    return [
        {
            "functionDeclarations": [
                {
                    "name": "get_locations",
                    "description": (
                        "Fetch the admin-approved Vijayawada pickup and drop locations "
                        "and check login/approval status."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {},
                    },
                },
                {
                    "name": "quote_ride",
                    "description": (
                        "Calculate road distance, ETA, and fare for a Vijayawada Cabs ride "
                        "between two approved locations. If the rider has NOT specified a vehicle type yet, "
                        "ask whether they want Bike, Auto, or Car (బైక్, ఆటో, లేదా కారు) BEFORE calling this tool. "
                        "Always pass English location names and vehicle_type as 'bike', 'auto', or 'car'."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "pickup": {
                                "type": "STRING",
                                "description": "Approved Vijayawada pickup location name in English.",
                            },
                            "drop": {
                                "type": "STRING",
                                "description": "Approved Vijayawada drop location name in English.",
                            },
                            "vehicle_type": {
                                "type": "STRING",
                                "description": "Vehicle type in English: 'bike', 'auto', or 'car'.",
                            },
                        },
                        "required": ["pickup", "drop", "vehicle_type"],
                    },
                },
                {
                    "name": "send_booking_otp",
                    "description": (
                        "Send a 6-digit ride booking OTP to the logged-in rider's registered email."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {},
                    },
                },
                {
                    "name": "open_video_recorder",
                    "description": (
                        "Open the inline short pre-ride verification camera recorder in the assistant."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {},
                    },
                },
                {
                    "name": "confirm_ride_booking",
                    "description": (
                        "Create and confirm the ride booking after verifying OTP, approved pickup/drop, "
                        "vehicle type, and uploaded pre-ride verification video."
                    ),
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {
                            "pickup": {
                                "type": "STRING",
                                "description": "Approved English pickup location name.",
                            },
                            "drop": {
                                "type": "STRING",
                                "description": "Approved English drop location name.",
                            },
                            "vehicle_type": {
                                "type": "STRING",
                                "description": "Vehicle type: 'bike', 'auto', or 'car'.",
                            },
                            "otp": {
                                "type": "STRING",
                                "description": "6-digit booking OTP entered or spoken by the rider.",
                            },
                        },
                        "required": ["pickup", "drop", "vehicle_type", "otp"],
                    },
                },
            ]
        }
    ]


def build_gemini_system_instruction(locations: list[Any], preferred_lang: str = "auto") -> str:
    """Build bilingual English + Telugu system instructions for Gemini Live."""
    loc_names = ", ".join(loc.name for loc in locations)
    if preferred_lang == "te":
        lang_rule = (
            "Always reply in natural, polite spoken Telugu (తెలుగు). "
            "Even when speaking Telugu, ALWAYS pass exact English location names and English "
            "vehicle_type ('bike', 'auto', 'car') to function tool calls."
        )
    elif preferred_lang == "en":
        lang_rule = (
            "Always reply in clear, concise spoken English suitable for Indian riders."
        )
    else:
        lang_rule = (
            "Auto-detect language: reply in English when the user speaks English, and reply in "
            "natural spoken Telugu (తెలుగు) when the user speaks Telugu. "
            "Regardless of spoken language, ALWAYS pass exact English location names and English "
            "vehicle_type ('bike', 'auto', 'car') to function tool calls."
        )

    return (
        "You are the realtime voice ride-booking assistant for Vijayawada Cabs (Vijayawada, Andhra Pradesh).\n"
        f"Language policy: {lang_rule}\n"
        "Approved Vijayawada locations: "
        f"{loc_names}.\n"
        "Vehicle types: bike (బైక్), auto (ఆటో), car (కారు).\n"
        "Booking workflow (always book directly inside this app using the tools):\n"
        "1. When the rider wants to book a ride or asks in Telugu/English, gather two different approved locations AND always ask which vehicle type they prefer — Bike (బైక్), Auto (ఆటో), or Car (కారు) — if they have not chosen one yet; then call `quote_ride` (this updates the Ride Draft card in the app).\n"
        "2. When ready to book, call `send_booking_otp` (if `show_on_screen` is true and `screen_otp` is returned, you may read or mention that the 6-digit OTP is shown on screen).\n"
        "3. Call `open_video_recorder` so the rider can capture their short pre-ride verification video, and ask for their 6-digit OTP.\n"
        "4. Once OTP and pre-ride video are ready, call `confirm_ride_booking` to complete the booking in the app.\n"
        "Keep replies short (1-3 sentences), friendly, and accurate. Never invent fares, OTPs, or ride IDs."
    )


def mint_gemini_ephemeral_token(
    api_key: str,
    model: str,
    ttl_minutes: int = 30,
    new_session_ttl_minutes: int = 2,
) -> tuple[bool, dict[str, Any], int]:
    """Mint a single-use short-lived Gemini Live ephemeral token via v1alpha/auth_tokens.

    GEMINI_API_KEY stays strictly on the backend.
    """
    if not api_key:
        return (
            False,
            {
                "ok": False,
                "gemini_configured": False,
                "fallback": "ollama",
                "error": "GEMINI_API_KEY is not configured on the server.",
            },
            503,
        )

    now = datetime.now(timezone.utc)
    expire_time = (now + timedelta(minutes=max(1, ttl_minutes))).strftime("%Y-%m-%dT%H:%M:%SZ")
    new_session_expire_time = (now + timedelta(minutes=max(1, new_session_ttl_minutes))).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    model_resource = model if model.startswith("models/") else f"models/{model}"

    payload = {
        "uses": 1,
        "expireTime": expire_time,
        "newSessionExpireTime": new_session_expire_time,
        "bidiGenerateContentSetup": {
            "model": model_resource,
            "generationConfig": {
                "responseModalities": ["AUDIO"],
            },
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
        },
    }

    try:
        resp = requests.post(
            "https://generativelanguage.googleapis.com/v1alpha/auth_tokens",
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": api_key,
            },
            json=payload,
            timeout=10,
        )
    except requests.RequestException:
        return (
            False,
            {
                "ok": False,
                "gemini_configured": True,
                "fallback": "ollama",
                "error": "Could not reach Gemini Live token service. Falling back to Ollama voice.",
            },
            502,
        )

    if resp.status_code == 429:
        return (
            False,
            {
                "ok": False,
                "gemini_configured": True,
                "rate_limited": True,
                "fallback": "ollama",
                "error": "Gemini Live rate limit reached (429). Falling back to Ollama voice.",
            },
            429,
        )

    if not (200 <= resp.status_code < 300):
        detail = ""
        try:
            err_json = resp.json()
            detail = err_json.get("error", {}).get("message", "")
        except Exception:
            detail = ""
        return (
            False,
            {
                "ok": False,
                "gemini_configured": True,
                "fallback": "ollama",
                "error": detail or f"Failed to create ephemeral voice token (HTTP {resp.status_code}).",
            },
            502,
        )

    data = resp.json()
    token_name = (data.get("name") or "").strip()
    if not token_name:
        return (
            False,
            {
                "ok": False,
                "gemini_configured": True,
                "fallback": "ollama",
                "error": "Gemini token response did not include an auth token.",
            },
            502,
        )

    ws_url = (
        "wss://generativelanguage.googleapis.com/ws/"
        "google.ai.generativelanguage.v1alpha.GenerativeService.BidiGenerateContentConstrained"
        f"?access_token={token_name}"
    )

    return (
        True,
        {
            "ok": True,
            "token": token_name,
            "ws_url": ws_url,
            "model": model,
            "expires_at": expire_time,
        },
        200,
    )


def _deterministic_fallback_reply(
    lang: str,
    slots: dict[str, Any],
    quote_data: dict[str, Any] | None,
    suggested_action: str | None,
) -> str:
    """Create a reliable spoken reply in English or Telugu when Ollama is unavailable."""
    pickup = slots.get("pickup")
    drop = slots.get("drop")
    vtype = (slots.get("vehicle_type") or "").strip()
    v_te = {"bike": "బైక్", "auto": "ఆటో", "car": "కారు"}.get(vtype, "")

    if suggested_action == "send_otp":
        if lang == "te":
            return "మీ రైడ్ బుకింగ్ కోసం 6-అంకెల ఓటీపీ పంపడానికి డ్రాఫ్ట్ కార్డ్‌లో Send OTP నొక్కండి."
        return "Tap Send OTP on the Ride Draft card to receive your 6-digit booking OTP by email."

    if suggested_action == "open_video_recorder":
        if lang == "te":
            return "దయచేసి రైడ్‌కు ముందు చిన్న సెల్ఫీ వీడియో రికార్డ్ చేసి జత చేయండి."
        return "Please record and attach your short pre-ride verification video in the Ride Draft card."

    if suggested_action == "confirm_booking":
        if not vtype:
            if lang == "te":
                return "దయచేసి ముందు వాహనం ఎంచుకోండి — బైక్, ఆటో, లేదా కారు?"
            return "Please choose your vehicle first — Bike, Auto, or Car?"
        if lang == "te":
            return "ఓటీపీ మరియు వీడియో సిద్ధంగా ఉంటే డ్రాఫ్ట్ కార్డ్‌లో Confirm Booking నొక్కండి."
        return "Once your 6-digit OTP and pre-ride video are attached, tap Confirm Booking."

    if quote_data and not vtype:
        dist = quote_data["distance_km"]
        fares = quote_data.get("all_fares") or {}
        b_fare = fares.get("bike", quote_data["fare"])
        a_fare = fares.get("auto", quote_data["fare"])
        c_fare = fares.get("car", quote_data["fare"])
        if lang == "te":
            return (
                f"{pickup} నుండి {drop} వరకు ({dist} కి.మీ): "
                f"బైక్ ₹{b_fare}, ఆటో ₹{a_fare}, కారు ₹{c_fare}. "
                "మీకు ఏ వాహనం కావాలి — బైక్, ఆటో, లేదా కారు?"
            )
        return (
            f"From {pickup} to {drop} ({dist} km): Bike ₹{b_fare}, Auto ₹{a_fare}, Car ₹{c_fare}. "
            "Which vehicle would you like — Bike, Auto, or Car?"
        )

    if quote_data:
        fare = quote_data["fare"]
        dist = quote_data["distance_km"]
        if lang == "te":
            return (
                f"{pickup} నుండి {drop} వరకు ({dist} కి.మీ) {v_te} ఛార్జీ ₹{fare}. "
                "బుక్ చేయాలంటే Send OTP నొక్కి ఓటీపీ మరియు ప్రీ-రైడ్ వీడియో ఇవ్వండి."
            )
        return (
            f"A {vtype} from {pickup} to {drop} ({dist} km) costs ₹{fare}. "
            "Tap Send OTP, enter the code, and record your short pre-ride video to confirm."
        )

    if pickup and not drop:
        if lang == "te":
            return f"పికప్ {pickup} సెట్ చేశాను. మీరు ఎక్కడికి వెళ్ళాలో (డ్రాప్) మరియు ఏ వాహనం కావాలో (బైక్, ఆటో, కారు) చెప్పండి."
        return f"Pickup is set to {pickup}. Where would you like to be dropped, and which vehicle (Bike, Auto, or Car)?"

    if drop and not pickup:
        if lang == "te":
            return f"డ్రాప్ {drop} సెట్ చేశాను. పికప్ లొకేషన్ చెప్పండి."
        return f"Drop is set to {drop}. Where should we pick you up?"

    if lang == "te":
        return "నమస్కారం! విజయవాడ క్యాబ్స్ వాయిస్ అసిస్టెంట్ సిద్ధంగా ఉంది. మీ పికప్, డ్రాప్ స్థలాలు మరియు వాహనం (బైక్, ఆటో, లేదా కారు) చెప్పండి."
    return "Hi! Tell me your Vijayawada pickup and drop locations and which vehicle you want (Bike, Auto, or Car)."


def build_ollama_voice_reply(
    message: str,
    lang: str,
    slots: dict[str, Any],
    quote_data: dict[str, Any] | None,
    suggested_action: str | None,
    locations: list[Any],
    ollama_url: str,
    ollama_model: str,
) -> str:
    """Generate a concise spoken-style reply via Ollama, with deterministic fallback."""
    loc_preview = ", ".join(loc.name for loc in locations[:15])
    lang_instr = (
        "Reply ONLY in natural, simple Telugu (తెలుగు script) in 1-2 short sentences."
        if lang == "te"
        else "Reply in clear, simple English in 1-2 short sentences."
    )
    vehicle_selected = bool((slots.get("vehicle_type") or "").strip())
    context_lines = [
        f"Pickup: {slots.get('pickup') or 'not set'}",
        f"Drop: {slots.get('drop') or 'not set'}",
        f"Vehicle: {slots.get('vehicle_type') if vehicle_selected else 'NOT SELECTED YET — ask the user to choose Bike, Auto, or Car'}",
    ]
    if quote_data:
        if vehicle_selected:
            context_lines.append(
                f"Quote: distance={quote_data['distance_km']} km, fare=₹{quote_data['fare']}, eta={quote_data['duration_min']} min"
            )
        else:
            fares = quote_data.get("all_fares") or {}
            context_lines.append(
                f"All fares ({quote_data['distance_km']} km): Bike ₹{fares.get('bike')}, Auto ₹{fares.get('auto')}, Car ₹{fares.get('car')}"
            )
    if suggested_action:
        context_lines.append(f"Next action: {suggested_action}")

    prompt = (
        "You are the Vijayawada Cabs voice ride-booking assistant.\n"
        f"{lang_instr}\n"
        f"Sample approved locations: {loc_preview}.\n"
        f"Current Ride Draft state: {'; '.join(context_lines)}.\n"
        "Never invent a fare or distance; use the Quote above if provided.\n\n"
        f"User said: {message}\nAssistant:"
    )

    try:
        resp = requests.post(
            ollama_url,
            json={"model": ollama_model, "prompt": prompt, "stream": False},
            timeout=15,
        )
        resp.raise_for_status()
        reply = (resp.json().get("response") or "").strip()
        if reply:
            return reply
    except Exception:
        pass

    return _deterministic_fallback_reply(lang, slots, quote_data, suggested_action)

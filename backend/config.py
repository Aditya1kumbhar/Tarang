from dataclasses import dataclass
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"

# Automatically load .env if present (Zero-dependency standard library)
_ENV_FILE = BASE_DIR.parent / ".env"
if _ENV_FILE.exists():
    try:
        with open(_ENV_FILE, "r", encoding="utf-8") as _f:
            for _line in _f:
                _line = _line.strip()
                if _line and not _line.startswith("#") and "=" in _line:
                    _k, _v = _line.split("=", 1)
                    _k = _k.strip()
                    _v = _v.strip().strip("'\"")
                    if _k not in os.environ:
                        os.environ[_k] = _v
    except Exception:
        pass

@dataclass
class VesselThresholds:
    max_wave_height_amber: float
    max_wave_height_red: float
    max_wind_speed_amber: float
    max_wind_speed_red: float
    max_wind_gusts_red: float
    max_cape_red: float
    max_swell_period_red: float

# Safety Limits for Indian Vessel Types
VESSEL_SAFETY_MATRIX = {
    "country_craft": VesselThresholds(
        max_wave_height_amber=1.2,
        max_wave_height_red=1.8,
        max_wind_speed_amber=25.0,
        max_wind_speed_red=35.0,
        max_wind_gusts_red=50.0,
        max_cape_red=1500.0,
        max_swell_period_red=13.0,  # Kallakkadal surge vulnerability
    ),
    "mechanized_trawler": VesselThresholds(
        max_wave_height_amber=2.0,
        max_wave_height_red=2.8,
        max_wind_speed_amber=35.0,
        max_wind_speed_red=45.0,
        max_wind_gusts_red=60.0,
        max_cape_red=2000.0,
        max_swell_period_red=16.0,
    ),
}

# Geofence Distance Thresholds in Nautical Miles & Metres (1 NM = 1852 m)
NM_TO_KM = 1.852
NM_TO_M = 1852.0
GEOFENCE_WARNING_NM = 5.0
GEOFENCE_CRITICAL_NM = 1.5

# Fishermen Sea-Venture Safety Index (0-100) Parameters
RISK_TIER_LOW = 25        # 0-25: Safe
RISK_TIER_MODERATE = 50   # 26-50: Moderate / Caution
RISK_TIER_HIGH = 75       # 51-75: High Risk
# 76-100: Extreme Risk (Hard safety floor triggered)


# Potential Fishing Zone (PFZ) Parameters
PFZ_SST_MIN_OPTIMAL = 25.5
PFZ_SST_MAX_OPTIMAL = 29.2
PFZ_SST_MIN_TOLERANCE = 23.0
PFZ_SST_MAX_TOLERANCE = 31.5
PFZ_FRONT_GRADIENT_THRESHOLD = 0.15  # deg C/km
PFZ_CHLA_MIN_OPTIMAL = 0.4  # mg/m3
PFZ_CHLA_MAX_OPTIMAL = 3.0  # mg/m3
PFZ_HAB_EUTROPHICATION_CHLA = 5.5  # mg/m3 - sign of harmful algal bloom/hypoxia
PFZ_THERMAL_ANOMALY_HEATWAVE = 1.8  # deg C above baseline indicates marine heatwave

# External Data APIs & Resilience Timeouts
OPEN_METEO_MARINE_URL = "https://marine-api.open-meteo.com/v1/marine"
OPEN_METEO_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
API_TIMEOUT_SECONDS = 8.0

# Paths
HARBOURS_FILE = DATA_DIR / "harbours_india.json"
IMBL_FILE = DATA_DIR / "geofences" / "imbl_lines.geojson"
MPA_FILE = DATA_DIR / "geofences" / "mpa_zones.geojson"
FALLBACK_GRID_FILE = DATA_DIR / "fallback" / "indian_ocean_grid.json"

# API Keys & LLM settings
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "").strip() or "gemini-3.6-flash"
GEMINI_HEDGE_MODEL = os.getenv("GEMINI_HEDGE_MODEL", "").strip() or "gemini-3.5-flash-lite"
NUGEN_API_KEY = os.getenv("NUGEN_API_KEY", "").strip()
NUGEN_MODEL_ID = (
    os.getenv("NUGEN_MODEL_ID", "").strip()
    or os.getenv("NUGEN_DEFAULT_MODEL", "").strip()
)
NUGEN_BASE_URL = (
    os.getenv("NUGEN_BASE_URL", "").strip()
    or "https://api.nugen.in/api/v3/inference/chat/completions"
)
NUGEN_SYNTHESIS_BUDGET_SECONDS = float(os.getenv("NUGEN_SYNTHESIS_BUDGET_SECONDS", "8.0"))
DEFAULT_HARBOUR_ID = "rameswaram"
AI_TIMEOUT_SECONDS = float(os.getenv("AI_TIMEOUT_SECONDS", "45.0"))
GEMINI_SYNTHESIS_BUDGET_SECONDS = float(os.getenv("GEMINI_SYNTHESIS_BUDGET_SECONDS", "8.0"))
SYNTHESIS_HEDGE_DELAY_SECONDS = float(os.getenv("SYNTHESIS_HEDGE_DELAY_SECONDS", "1.5"))
DASHBOARD_TIMEOUT_SECONDS = float(os.getenv("DASHBOARD_TIMEOUT_SECONDS", "25.0"))
AI_DAILY_BUDGET = int(os.getenv("AI_DAILY_BUDGET", "500"))
AI_CACHE_TTL_SECONDS = int(os.getenv("AI_CACHE_TTL_SECONDS", "300"))

# Google OAuth 2.0 & Authentication Secrets
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", os.getenv("VITE_GOOGLE_CLIENT_ID", "")).strip()
AUTH_SECRET = os.getenv("AUTH_SECRET", "orca_maritime_national_security_auth_secret_2026").strip()
AUTHORIZED_EMAILS = os.getenv("AUTHORIZED_EMAILS", "").strip()

# Security & Environment Configuration
# Controlled by ENVIRONMENT (or legacy ENV) with production-safe defaults
ENVIRONMENT = os.getenv("ENVIRONMENT", os.getenv("ENV", "production")).strip().lower()
IS_PRODUCTION = ENVIRONMENT == "production"

# Dev Login Policy:
# Dev-login may exist ONLY in local development, and ONLY when BOTH conditions hold:
# ENVIRONMENT is not production AND DEV_LOGIN_ENABLED=true is set explicitly.
DEV_LOGIN_ENABLED = os.getenv("DEV_LOGIN_ENABLED", "false").strip().lower() in ("true", "1", "yes")
ALLOW_DEV_LOGIN = (not IS_PRODUCTION) and DEV_LOGIN_ENABLED

# Strict CORS Allowlist (CORS Requirement)
# Never reflect arbitrary Origin; load from ALLOWED_ORIGINS env var
_raw_origins = os.getenv("ALLOWED_ORIGINS", "").strip()
if _raw_origins:
    ALLOWED_ORIGINS = [orig.strip() for orig in _raw_origins.split(",") if orig.strip()]
elif IS_PRODUCTION:
    ALLOWED_ORIGINS = [
        "https://tarang-0v0t.onrender.com",
    ]
else:
    ALLOWED_ORIGINS = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
    ]


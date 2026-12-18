"""
Weather & Marine Hazard Assessment Tool for ORCA.
Integrates live Open-Meteo Marine & Forecast APIs with sub-4.0s resilience timeout,
deterministic offline climatological fallback, and strict Indian vessel safety thresholds.
"""

import asyncio
from datetime import datetime, timezone
import logging
import time
from typing import Any, Dict, Optional, Tuple

import httpx

from backend.config import (
    API_TIMEOUT_SECONDS,
    OPEN_METEO_FORECAST_URL,
    OPEN_METEO_MARINE_URL,
    VESSEL_SAFETY_MATRIX,
)
from backend.schemas.models import (
    EvidenceLedgerEntry,
    ProvenanceMetadata,
    SafetyLevel,
    VesselType,
    WeatherHazardReport,
)

from backend.tools.cache_utils import BoundedTTLCache

logger = logging.getLogger(__name__)


def get_fallback_marine_and_weather(lat: float, lon: float) -> Dict[str, Any]:
    """
    Deterministic coastal ocean-weather baseline for offline resilience and network drops.
    Values represent benign post-monsoon Indian coastal waters with safe sea state.
    """
    # Deterministic modulation based on coordinates to avoid identical synthetic values across regions
    lat_mod = (abs(lat) * 13.7) % 0.3
    lon_mod = (abs(lon) * 7.1) % 0.3

    return {
        "wave_height_m": round(1.05 + lat_mod, 2),
        "wave_direction_deg": round(195.0 + (lon_mod * 40.0), 1),
        "wave_period_s": round(6.5 + lat_mod, 1),
        "swell_wave_height_m": round(0.75 + (lat_mod * 0.5), 2),
        "swell_wave_period_s": round(7.8 + (lon_mod * 2.0), 1),
        "ocean_current_velocity_ms": round(0.32 + (lat_mod * 0.2), 2),
        "wind_speed_kmh": round(16.5 + (lon_mod * 8.0), 1),
        "wind_gusts_kmh": round(22.0 + (lon_mod * 10.0), 1),
        "cape_j_kg": round(320.0 + (lat_mod * 200.0), 1),
        "temperature_2m_c": round(28.4 + lat_mod, 1),
        "weather_code": 1,  # Mainly clear
        "source": "Deterministic Climatological Fallback (Indian Ocean Baseline)",
        "is_fallback": True,
    }


# Bounded In-Memory Marine & Weather Cache (maxsize=64, 90s TTL to eliminate redundant external roundtrips)
_WEATHER_CACHE_TTL = 90.0
_HOURLY_48H_CACHE_TTL = 1800.0
_HOURLY_48H_CACHE: BoundedTTLCache = BoundedTTLCache(maxsize=16, ttl_seconds=_HOURLY_48H_CACHE_TTL)
_WEATHER_CACHE: BoundedTTLCache = BoundedTTLCache(
    maxsize=64,
    ttl_seconds=_WEATHER_CACHE_TTL,
    on_clear=_HOURLY_48H_CACHE.clear,
)

# Cooldown after Open-Meteo Forecast HTTP 429 to avoid hammering rate-limited endpoint
_FORECAST_COOLDOWN_UNTIL: float = 0.0
_FORECAST_COOLDOWN_SECONDS: float = 300.0


def _extract_valid_hourly(resp_or_exc: Any, *, is_forecast: bool = False) -> Tuple[Optional[Dict[str, Any]], Optional[Exception]]:
    """
    Validates an Open-Meteo HTTP response or captured exception independently.
    Sets a 300s Forecast cooldown when Open-Meteo Forecast returns HTTP 429.
    """
    global _FORECAST_COOLDOWN_UNTIL
    if isinstance(resp_or_exc, BaseException):
        if (
            is_forecast
            and isinstance(resp_or_exc, httpx.HTTPStatusError)
            and resp_or_exc.response is not None
            and resp_or_exc.response.status_code == 429
        ):
            _FORECAST_COOLDOWN_UNTIL = time.monotonic() + _FORECAST_COOLDOWN_SECONDS
            logger.warning("Open-Meteo Forecast returned HTTP 429; activating %.0fs cooldown.", _FORECAST_COOLDOWN_SECONDS)
        return None, resp_or_exc if isinstance(resp_or_exc, Exception) else Exception(str(resp_or_exc))

    try:
        status_code = getattr(resp_or_exc, "status_code", 200)
        if is_forecast and status_code == 429:
            _FORECAST_COOLDOWN_UNTIL = time.monotonic() + _FORECAST_COOLDOWN_SECONDS
            logger.warning("Open-Meteo Forecast returned HTTP 429; activating %.0fs cooldown.", _FORECAST_COOLDOWN_SECONDS)
            return None, httpx.HTTPStatusError(
                "429 Too Many Requests",
                request=getattr(resp_or_exc, "request", None),
                response=resp_or_exc,
            )
        resp_or_exc.raise_for_status()
        payload = resp_or_exc.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("hourly"), dict):
            return None, ValueError("Missing hourly payload in Open-Meteo response")
        return payload, None
    except httpx.HTTPStatusError as exc:
        if is_forecast and exc.response is not None and exc.response.status_code == 429:
            _FORECAST_COOLDOWN_UNTIL = time.monotonic() + _FORECAST_COOLDOWN_SECONDS
            logger.warning("Open-Meteo Forecast returned HTTP 429; activating %.0fs cooldown.", _FORECAST_COOLDOWN_SECONDS)
        return None, exc
    except Exception as exc:
        return None, exc


def get_cached_hourly_48h(lat: float, lon: float) -> Optional[Dict[str, Any]]:
    """Return cached 48h Open-Meteo Marine + Forecast hourly payload if fresh."""
    entry = _HOURLY_48H_CACHE.get((round(lat, 3), round(lon, 3)))
    if isinstance(entry, tuple) and len(entry) == 2:
        return entry[1]
    return entry if isinstance(entry, dict) else None


def evaluate_cached_hourly_forecast(
    hourly_bundle: Optional[Dict[str, Any]],
    lat: float,
    lon: float,
    target_dt: datetime,
    forecast_err: Optional[Exception] = None,
    require_coverage: bool = True,
) -> Optional[Dict[str, Any]]:
    """
    Evaluate a stored 48h Open-Meteo Marine + Forecast response for `target_dt`
    offline in <1ms without making external HTTP calls.
    Returns None if `hourly_bundle` is missing/empty, or when `require_coverage=True`
    and the stored time array does not cover `target_dt`.
    """
    if not isinstance(hourly_bundle, dict):
        return None
    marine_data = hourly_bundle.get("marine")
    forecast_data = hourly_bundle.get("forecast")
    if marine_data is None and forecast_data is None:
        return None

    if target_dt.tzinfo is None:
        target_dt = target_dt.replace(tzinfo=timezone.utc)

    m_hourly = marine_data.get("hourly", {}) if marine_data else {}
    f_hourly = forecast_data.get("hourly", {}) if forecast_data else {}

    times = m_hourly.get("time") or f_hourly.get("time") or []
    if require_coverage and not times:
        return None

    selected_idx = 0
    best_diff = float("inf")
    max_dt: Optional[datetime] = None
    for idx, t_str in enumerate(times):
        try:
            t_dt = datetime.fromisoformat(t_str)
            if t_dt.tzinfo is None:
                t_dt = t_dt.replace(tzinfo=timezone.utc)
            if max_dt is None or t_dt > max_dt:
                max_dt = t_dt
            diff = abs((t_dt - target_dt).total_seconds())
            if diff < best_diff:
                best_diff = diff
                selected_idx = idx
        except Exception:
            continue

    if require_coverage and max_dt is not None and (target_dt - max_dt).total_seconds() > 7200.0:
        return None

    def _extract(arr: Optional[list], default_val: Any) -> Any:
        if not arr:
            return default_val
        if selected_idx < len(arr) and arr[selected_idx] is not None:
            return arr[selected_idx]
        if len(arr) > 0 and arr[0] is not None:
            return arr[0]
        return default_val

    fb = get_fallback_marine_and_weather(lat, lon) if (marine_data is None or forecast_data is None) else None

    if marine_data is not None:
        wave_height = _extract(m_hourly.get("wave_height"), 1.1)
        wave_dir = _extract(m_hourly.get("wave_direction"), 190.0)
        wave_period = _extract(m_hourly.get("wave_period"), 6.5)
        swell_height = _extract(m_hourly.get("swell_wave_height"), 0.8)
        swell_period = _extract(m_hourly.get("swell_wave_period"), 7.5)
        current_vel = _extract(m_hourly.get("ocean_current_velocity"), 0.3)
    else:
        assert fb is not None
        wave_height = fb["wave_height_m"]
        wave_dir = fb["wave_direction_deg"]
        wave_period = fb["wave_period_s"]
        swell_height = fb["swell_wave_height_m"]
        swell_period = fb["swell_wave_period_s"]
        current_vel = fb["ocean_current_velocity_ms"]

    if forecast_data is not None:
        temp_2m = _extract(f_hourly.get("temperature_2m"), 28.5)
        wind_speed = _extract(f_hourly.get("wind_speed_10m"), 18.0)
        wind_gusts = _extract(f_hourly.get("wind_gusts_10m"), 24.0)
        cape = _extract(f_hourly.get("cape"), 300.0)
        weather_code = _extract(f_hourly.get("weather_code"), 1)
    else:
        assert fb is not None
        if forecast_err is not None:
            logger.warning(
                "Open-Meteo Forecast unavailable (%s); retaining live Marine telemetry with Forecast climatology fallback.",
                forecast_err,
            )
        temp_2m = fb["temperature_2m_c"]
        wind_speed = fb["wind_speed_kmh"]
        wind_gusts = fb["wind_gusts_kmh"]
        cape = fb["cape_j_kg"]
        weather_code = fb["weather_code"]

    selected_time_str = times[selected_idx] if selected_idx < len(times) else target_dt.isoformat()

    marine_is_live = marine_data is not None
    forecast_is_live = forecast_data is not None
    if marine_is_live and forecast_is_live:
        data_mode = "LIVE"
        source_label = "Live Open-Meteo Marine & Forecast API"
        confidence = 0.95
    elif marine_is_live:
        data_mode = "PARTIAL_LIVE"
        source_label = "Partial Live: Open-Meteo Marine (Live) + Forecast Climatological Fallback"
        confidence = 0.88
    else:
        data_mode = "PARTIAL_LIVE"
        source_label = "Partial Live: Marine Climatological Fallback + Open-Meteo Forecast (Live)"
        confidence = 0.88

    return {
        "wave_height_m": float(wave_height),
        "wave_direction_deg": float(wave_dir),
        "wave_period_s": float(wave_period),
        "swell_wave_height_m": float(swell_height),
        "swell_wave_period_s": float(swell_period),
        "ocean_current_velocity_ms": float(current_vel),
        "wind_speed_kmh": float(wind_speed),
        "wind_gusts_kmh": float(wind_gusts),
        "cape_j_kg": float(cape),
        "temperature_2m_c": float(temp_2m),
        "weather_code": int(weather_code),
        "timestamp_utc": selected_time_str,
        "selected_hour_index": selected_idx,
        "source": source_label,
        "data_mode": data_mode,
        "marine_is_live": marine_is_live,
        "forecast_is_fallback": not forecast_is_live,
        "is_fallback": False,
        "confidence_score": confidence,
    }


async def fetch_live_marine_and_weather(
    lat: float,
    lon: float,
    target_dt: Optional[datetime] = None,
    client: Optional[httpx.AsyncClient] = None,
    timeout: float = API_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    """
    Queries Open-Meteo Marine and Weather APIs concurrently with strict async timeout.
    Handles Marine and Forecast responses independently: if Marine returns 200 while
    Forecast returns 429 (or fails / is in 300s cooldown), live Marine wave/swell
    data is retained and only Forecast fields fall back to climatology.
    Selects, for every variable, the hourly entry whose timestamp in the API time array
    is closest to a target datetime passed into the function (default: current UTC hour).
    """
    if target_dt is None:
        target_dt = datetime.now(timezone.utc)
    elif target_dt.tzinfo is None:
        target_dt = target_dt.replace(tzinfo=timezone.utc)

    target_hour_str = target_dt.strftime("%Y-%m-%d-%H")
    coord_key = (round(lat, 3), round(lon, 3))
    cache_key = (coord_key[0], coord_key[1], target_hour_str)
    now = time.time()
    cached = _WEATHER_CACHE.get(cache_key)
    if cached is not None and (now - cached[0]) < _WEATHER_CACHE_TTL:
        return dict(cached[1])

    # Reuse cached 48h Open-Meteo hourly bundle when available (e.g. tomorrow queries)
    cached_48h = get_cached_hourly_48h(lat, lon)
    if cached_48h is not None:
        offline_metrics = evaluate_cached_hourly_forecast(cached_48h, lat, lon, target_dt)
        if offline_metrics is not None:
            _WEATHER_CACHE[cache_key] = (now, dict(offline_metrics))
            return offline_metrics

    marine_params = {
        "latitude": lat,
        "longitude": lon,
        "hourly": "wave_height,wave_direction,wave_period,swell_wave_height,swell_wave_period,ocean_current_velocity",
        "forecast_days": 2,
        "timezone": "UTC",
    }
    forecast_params = {
        "latitude": lat,
        "longitude": lon,
        "hourly": "temperature_2m,wind_speed_10m,wind_gusts_10m,cape,weather_code",
        "forecast_days": 2,
        "timezone": "UTC",
    }

    forecast_in_cooldown = time.monotonic() < _FORECAST_COOLDOWN_UNTIL

    async def _fetch() -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], Optional[Exception], Optional[Exception]]:
        should_close = False
        active_client = client
        if active_client is None:
            active_client = httpx.AsyncClient(timeout=timeout)
            should_close = True

        try:
            marine_task = active_client.get(OPEN_METEO_MARINE_URL, params=marine_params)
            if forecast_in_cooldown:
                marine_res_list = await asyncio.gather(marine_task, return_exceptions=True)
                m_data, m_err = _extract_valid_hourly(marine_res_list[0], is_forecast=False)
                return m_data, None, m_err, RuntimeError("Open-Meteo Forecast skipped during 300s 429 cooldown")

            forecast_task = active_client.get(OPEN_METEO_FORECAST_URL, params=forecast_params)
            marine_res, forecast_res = await asyncio.gather(
                marine_task, forecast_task, return_exceptions=True
            )
            m_data, m_err = _extract_valid_hourly(marine_res, is_forecast=False)
            f_data, f_err = _extract_valid_hourly(forecast_res, is_forecast=True)
            return m_data, f_data, m_err, f_err
        finally:
            if should_close:
                await active_client.aclose()

    marine_data, forecast_data, marine_err, forecast_err = await _fetch()

    if marine_data is None and forecast_data is None:
        raise marine_err or forecast_err or RuntimeError("Both Open-Meteo Marine and Forecast requests failed")

    hourly_bundle = {"marine": marine_data, "forecast": forecast_data}
    _HOURLY_48H_CACHE[coord_key] = (now, hourly_bundle)

    res_dict = evaluate_cached_hourly_forecast(
        hourly_bundle,
        lat,
        lon,
        target_dt,
        forecast_err=forecast_err,
        require_coverage=False,
    )
    if res_dict is None:
        raise RuntimeError("Missing time series in Open-Meteo hourly response")

    _WEATHER_CACHE[cache_key] = (now, dict(res_dict))
    return res_dict


def calculate_sea_venture_safety_index(
    metrics: Dict[str, Any],
    vessel_type: VesselType,
) -> Tuple[int, str]:
    """
    Computes a deterministic 0-100 Fishermen Sea-Venture Safety Index with hard safety floors.
    0-25: LOW risk (Safe to venture)
    26-50: MODERATE risk (Caution advised)
    51-75: HIGH risk (Severe sea conditions, small crafts stay ashore)
    76-100: EXTREME risk (Squall / Cyclone / Kallakkadal swell surge / Total venture ban)
    """
    thresholds = VESSEL_SAFETY_MATRIX.get(vessel_type.value)
    if not thresholds:
        thresholds = VESSEL_SAFETY_MATRIX["country_craft"]

    wave_h = float(metrics.get("wave_height_m", 0.0))
    wind_spd = float(metrics.get("wind_speed_kmh", 0.0))
    gusts = float(metrics.get("wind_gusts_kmh", 0.0))
    cape = float(metrics.get("cape_j_kg", 0.0))
    swell_period = float(metrics.get("swell_wave_period_s", 0.0))

    # 1. Wave contribution (up to 35 pts)
    wave_ratio = wave_h / thresholds.max_wave_height_red
    wave_pts = min(35.0, wave_ratio * 35.0)

    # 2. Wind & Gust contribution (up to 25 pts)
    wind_ratio = max(wind_spd / thresholds.max_wind_speed_red, gusts / thresholds.max_wind_gusts_red)
    wind_pts = min(25.0, wind_ratio * 25.0)

    # 3. Swell period contribution (up to 20 pts)
    swell_ratio = swell_period / thresholds.max_swell_period_red
    swell_pts = min(20.0, swell_ratio * 20.0)

    # 4. CAPE lightning contribution (up to 20 pts)
    cape_ratio = cape / thresholds.max_cape_red
    cape_pts = min(20.0, cape_ratio * 20.0)

    raw_score = wave_pts + wind_pts + swell_pts + cape_pts

    # Hard safety floors:
    # If any single parameter exceeds red threshold, clamp to at least 76 (EXTREME)
    if (
        wave_h >= thresholds.max_wave_height_red
        or wind_spd >= thresholds.max_wind_speed_red
        or gusts >= thresholds.max_wind_gusts_red
        or cape >= thresholds.max_cape_red
        or swell_period >= thresholds.max_swell_period_red
    ):
        score = max(76, int(round(raw_score)))
    # If any parameter exceeds amber threshold, clamp to at least 30 (MODERATE)
    elif (
        wave_h >= thresholds.max_wave_height_amber
        or wind_spd >= thresholds.max_wind_speed_amber
    ):
        score = max(30, int(round(raw_score)))
    else:
        score = int(round(raw_score))

    score = min(100, max(0, score))

    if score >= 76:
        verdict = "EXTREME"
    elif score >= 51:
        verdict = "HIGH"
    elif score >= 26:
        verdict = "MODERATE"
    else:
        verdict = "LOW"

    return score, verdict


def assess_vessel_safety(
    metrics: Dict[str, Any],
    vessel_type: VesselType,
) -> Tuple[SafetyLevel, str, bool, bool, bool]:
    """
    Evaluates wave height, wind, gusts, CAPE, and swell against deterministic thresholds.
    Returns:
        (safety_status, advisory_message, is_kallakkadal_risk, is_lightning_risk, circuit_breaker_triggered)
    """
    thresholds = VESSEL_SAFETY_MATRIX.get(vessel_type.value)
    if not thresholds:
        thresholds = VESSEL_SAFETY_MATRIX["country_craft"]

    wave_h = metrics["wave_height_m"]
    wind_spd = metrics["wind_speed_kmh"]
    gusts = metrics["wind_gusts_kmh"]
    cape = metrics["cape_j_kg"]
    swell_period = metrics["swell_wave_period_s"]

    is_kallakkadal = swell_period >= thresholds.max_swell_period_red
    is_lightning = cape >= thresholds.max_cape_red

    # RED ALERT triggers
    red_reasons = []
    if wave_h >= thresholds.max_wave_height_red:
        red_reasons.append(f"Wave height ({wave_h:.1f}m >= {thresholds.max_wave_height_red:.1f}m threshold)")
    if wind_spd >= thresholds.max_wind_speed_red:
        red_reasons.append(f"Sustained wind ({wind_spd:.1f} km/h >= {thresholds.max_wind_speed_red:.1f} km/h threshold)")
    if gusts >= thresholds.max_wind_gusts_red:
        red_reasons.append(f"Wind gusts ({gusts:.1f} km/h >= {thresholds.max_wind_gusts_red:.1f} km/h threshold)")
    if is_lightning:
        red_reasons.append(f"Severe squall/lightning risk (CAPE {cape:.0f} J/kg >= {thresholds.max_cape_red:.0f} J/kg)")
    if is_kallakkadal:
        red_reasons.append(f"Kallakkadal swell surge risk (Swell period {swell_period:.1f}s >= {thresholds.max_swell_period_red:.1f}s)")

    if red_reasons:
        msg = f"RED ALERT (DO NOT VENTURE): Unsafe for {vessel_type.value}. Triggered by: " + "; ".join(red_reasons)
        return SafetyLevel.RED_ALERT, msg, is_kallakkadal, is_lightning, True

    safety_index, risk_verdict = calculate_sea_venture_safety_index(metrics, vessel_type)

    if risk_verdict == "EXTREME":
        msg = (
            f"RED ALERT (DO NOT VENTURE): Unsafe for {vessel_type.value}. "
            f"Triggered by: Composite Sea-Venture Safety Index {safety_index}/100 (EXTREME risk)"
        )
        return SafetyLevel.RED_ALERT, msg, is_kallakkadal, is_lightning, True

    # AMBER CAUTION triggers
    amber_reasons = []
    if wave_h >= thresholds.max_wave_height_amber:
        amber_reasons.append(f"Moderate waves ({wave_h:.1f}m >= {thresholds.max_wave_height_amber:.1f}m)")
    if wind_spd >= thresholds.max_wind_speed_amber:
        amber_reasons.append(f"Breezy winds ({wind_spd:.1f} km/h >= {thresholds.max_wind_speed_amber:.1f} km/h)")

    if amber_reasons:
        msg = f"AMBER ADVISORY (CAUTION): Heightened sea state for {vessel_type.value}. " + "; ".join(amber_reasons)
        return SafetyLevel.AMBER, msg, is_kallakkadal, is_lightning, False

    if risk_verdict == "HIGH":
        msg = (
            f"AMBER ADVISORY (CAUTION): Heightened composite sea state for {vessel_type.value} "
            f"(Safety Index {safety_index}/100, HIGH risk; Wave {wave_h:.1f}m, Wind {wind_spd:.1f} km/h)."
        )
        return SafetyLevel.AMBER, msg, is_kallakkadal, is_lightning, False

    # GREEN SAFE (only LOW or MODERATE risk)
    msg = f"GREEN (SAFE): Ocean & atmospheric conditions optimal for {vessel_type.value} operations (Wave {wave_h:.1f}m, Wind {wind_spd:.1f} km/h)."
    return SafetyLevel.GREEN, msg, False, False, False


async def get_weather_marine_report(
    lat: float,
    lon: float,
    harbour_id: str = "rameswaram",
    harbour_name: str = "Rameswaram Fishing Jetty",
    vessel_type: VesselType = VesselType.COUNTRY_CRAFT,
    mock_metrics: Optional[Dict[str, Any]] = None,
    target_dt: Optional[datetime] = None,
    client: Optional[httpx.AsyncClient] = None,
) -> WeatherHazardReport:
    """
    Main entry point for WeatherHazardReport generation.
    Supports live API with graceful timeout fallback and unit-test metric overrides.
    """
    if mock_metrics is not None:
        metrics = dict(mock_metrics)
        source = metrics.get("source", "Simulated Maritime Test Rig")
        is_fallback = metrics.get("is_fallback", False)
        data_mode = metrics.get("data_mode", "FALLBACK_SNAPSHOT" if is_fallback else "LIVE")
        confidence = float(metrics.get("confidence_score", 1.0))
    else:
        try:
            metrics = await fetch_live_marine_and_weather(lat, lon, target_dt=target_dt, client=client)
            source = metrics["source"]
            is_fallback = bool(metrics.get("is_fallback", False))
            data_mode = metrics.get("data_mode", "LIVE")
            confidence = 0.88 if data_mode == "PARTIAL_LIVE" else 0.95
        except Exception as e:
            logger.warning("Live weather API failed (%s), switching to fallback climatology for (%s, %s)", e, lat, lon)
            metrics = get_fallback_marine_and_weather(lat, lon)
            source = metrics["source"]
            is_fallback = True
            data_mode = "FALLBACK_SNAPSHOT"
            confidence = 0.82

    safety_status, advisory, is_kallakkadal, is_lightning, cb_triggered = assess_vessel_safety(
        metrics, vessel_type
    )
    safety_index, risk_verdict = calculate_sea_venture_safety_index(metrics, vessel_type)

    if data_mode == "PARTIAL_LIVE":
        marine_live = metrics.get("marine_is_live", True)
        forecast_fb = metrics.get("forecast_is_fallback", True)
        if marine_live and forecast_fb:
            source_sensor = "Live Open-Meteo Marine + Climatological Wind/CAPE Baseline"
            anomaly_note = (
                "Open-Meteo Marine live wave/swell telemetry active; "
                "Forecast wind/gusts/CAPE/temp fell back to climatological baseline"
            )
        else:
            source_sensor = "Climatological Marine Baseline + Live Open-Meteo Forecast"
            anomaly_note = (
                "Open-Meteo Forecast live wind/CAPE active; "
                "Marine wave/swell fell back to climatological baseline"
            )
        confidence_tier = "Medium"
    elif is_fallback:
        source_sensor = "Climatological Regional Baseline"
        anomaly_note = "Deterministic vessel safety engine evaluated without generative extrapolation"
        confidence_tier = "Medium"
    else:
        source_sensor = "Live Open-Meteo GFS/ECMWF"
        anomaly_note = "Deterministic vessel safety engine evaluated without generative extrapolation"
        confidence_tier = "Higher"

    evidence_entry = EvidenceLedgerEntry(
        parameter_name="Significant Wave Height & Coastal Surface Wind",
        source_sensor=source_sensor,
        platform_mission="Open-Meteo Marine & Forecast APIs",
        timestamp_utc=metrics.get("timestamp_utc", datetime.now(timezone.utc).isoformat()),
        spatial_resolution="5.0 km coastal grid",
        confidence_tier=confidence_tier,
        data_mode=data_mode,
        freshness_age_minutes=0.0 if not is_fallback else 120.0,
        station_id=f"IN-{harbour_id.upper()[:4]}-MET",
        anomaly_note=anomaly_note,
    )

    provenance = ProvenanceMetadata(
        source_dataset=source,
        timestamp_utc=datetime.now(timezone.utc).isoformat(),
        coordinates=[lat, lon],
        metrics={
            "wave_height_m": metrics["wave_height_m"],
            "wave_period_s": metrics["wave_period_s"],
            "swell_wave_height_m": metrics["swell_wave_height_m"],
            "swell_wave_period_s": metrics["swell_wave_period_s"],
            "wind_speed_kmh": metrics["wind_speed_kmh"],
            "wind_gusts_kmh": metrics["wind_gusts_kmh"],
            "cape_j_kg": metrics["cape_j_kg"],
            "ocean_current_velocity_ms": metrics["ocean_current_velocity_ms"],
            "is_fallback": is_fallback,
            "data_mode": data_mode,
            "marine_is_live": metrics.get("marine_is_live", not is_fallback),
            "forecast_is_fallback": metrics.get("forecast_is_fallback", is_fallback),
            "sea_venture_safety_index": safety_index,
            "risk_verdict": risk_verdict,
        },
        reasoning_trace=(
            f"Evaluated physical thresholds against {vessel_type.value} safety matrix. "
            f"Wave Height: {metrics['wave_height_m']}m, Wind: {metrics['wind_speed_kmh']} km/h, "
            f"Gusts: {metrics['wind_gusts_kmh']} km/h, CAPE: {metrics['cape_j_kg']} J/kg, "
            f"Swell Period: {metrics['swell_wave_period_s']}s -> Result: {safety_status.value} "
            f"(Safety Index: {safety_index}/100, Verdict: {risk_verdict})."
        ),
        confidence_score=confidence,
    )

    return WeatherHazardReport(
        harbour_id=harbour_id,
        harbour_name=harbour_name,
        latitude=lat,
        longitude=lon,
        vessel_type=vessel_type,
        safety_status=safety_status,
        sea_venture_safety_index=safety_index,
        risk_verdict=risk_verdict,
        wave_height_m=metrics["wave_height_m"],
        wave_direction_deg=metrics["wave_direction_deg"],
        wave_period_s=metrics["wave_period_s"],
        swell_wave_height_m=metrics["swell_wave_height_m"],
        swell_wave_period_s=metrics["swell_wave_period_s"],
        wind_speed_kmh=metrics["wind_speed_kmh"],
        wind_gusts_kmh=metrics["wind_gusts_kmh"],
        cape_j_kg=metrics["cape_j_kg"],
        ocean_current_velocity_ms=metrics["ocean_current_velocity_ms"],
        weather_code=metrics["weather_code"],
        advisory_message=advisory,
        is_kallakkadal_risk=is_kallakkadal,
        is_lightning_risk=is_lightning,
        circuit_breaker_triggered=cb_triggered,
        provenance=provenance,
        evidence_ledger_entry=evidence_entry,
    )

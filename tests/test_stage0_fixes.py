"""
Stage 0 Correctness and Safety-Honesty Regression Tests.

Covers:
1. Unified safety_status, risk_verdict, safety_index, and multilingual template text
   (GREEN never with HIGH/EXTREME, ALL CLEAR never above MODERATE, te/mr AMBER wording,
   localized fallback provenance notes across all template languages).
2. Malvan and Rameswaram geometry & origin-aware PFZ geofencing
   (Malvan harbour not permanently RED_ALERT 92 while offshore MPA remains strict;
   Rameswaram fallback PFZs on Indian side of IMBL; ocean_pfz_tool & marine_cache pass
   harbour origin to check_geofence so top_recommendation never crosses IMBL).
3. Frontend App.jsx cross-harbour live summary leak guard.
4. Decoupled Open-Meteo Marine (200) and Forecast (429) handling with 300s cooldown
   and forecast_days=2.
"""

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from shapely.geometry import LineString, Point, shape
from starlette.testclient import TestClient

from backend import main as main_mod
from backend.agents import orchestrator
from backend.agents.orchestrator import enforce_safety_circuit_breaker, synthesize_response
from backend.agents.state import OrchestratorState
from backend.auth import create_session_token
from backend.main import app
from backend.rate_limiter import limiter
from backend.schemas.models import HarbourInfo, PFZReport, SafetyLevel, VesselType
from backend.tools import marine_cache as marine_cache_mod
from backend.tools import ocean_pfz_tool, weather_marine_tool
from backend.tools.geospatial_tool import (
    check_geofence,
    compute_safe_route,
    load_imbl_features,
    load_mpa_features,
)
from backend.tools.marine_cache import compute_pfz_zones_sync_fallback
from backend.tools.ocean_pfz_tool import compute_pfz_zones, load_harbours_dict
from backend.tools.weather_marine_tool import (
    assess_vessel_safety,
    calculate_sea_venture_safety_index,
    fetch_live_marine_and_weather,
    get_fallback_marine_and_weather,
    get_weather_marine_report,
)

TEST_TOKEN = create_session_token(
    {"email": "stage0.tester@nic.in", "name": "Stage0 Tester", "sub": "stage0_001"}
)
client = TestClient(
    app,
    cookies={"orca_session": TEST_TOKEN},
    headers={"Authorization": f"Bearer {TEST_TOKEN}"},
)


@pytest.fixture(autouse=True)
def _reset_weather_state():
    weather_marine_tool._WEATHER_CACHE.clear()
    weather_marine_tool._FORECAST_COOLDOWN_UNTIL = 0.0
    main_mod._CHAT_CACHE.clear()
    limiter._storage.reset()
    yield
    weather_marine_tool._WEATHER_CACHE.clear()
    weather_marine_tool._FORECAST_COOLDOWN_UNTIL = 0.0
    main_mod._CHAT_CACHE.clear()
    limiter._storage.reset()


# ==============================================================================
# 1. UNIFIED SAFETY STATUS, VERDICT & TEMPLATE TEXT
# ==============================================================================


def test_green_never_appears_with_high_or_extreme_across_all_harbours():
    """All 12 harbours in fallback mode never pair GREEN with HIGH or EXTREME."""
    harbours = load_harbours_dict()
    for vessel in (VesselType.COUNTRY_CRAFT, VesselType.MECHANIZED_TRAWLER):
        for hid, h in harbours.items():
            metrics = get_fallback_marine_and_weather(h.lat, h.lon)
            status, advisory, _, _, _ = assess_vessel_safety(metrics, vessel)
            idx, verdict = calculate_sea_venture_safety_index(metrics, vessel)
            if verdict in ("HIGH", "EXTREME"):
                assert status != SafetyLevel.GREEN, (
                    f"{hid} ({vessel.value}) returned GREEN alongside {verdict} ({idx})"
                )
                assert not advisory.startswith("GREEN (SAFE)"), (
                    f"{hid} ({vessel.value}) advisory started with GREEN (SAFE) for {verdict}"
                )
            if verdict == "EXTREME":
                assert status == SafetyLevel.RED_ALERT


def test_assess_vessel_safety_escalates_composite_high_and_extreme():
    """Composite HIGH (51-75) without single-threshold breach escalates GREEN -> AMBER."""
    # Chennai-like fallback metrics: wave=1.17 (<1.2), wind=17.4 (<25), swell=8.0 (<13), cape=350 (<1500)
    # Index = ~52 (HIGH)
    metrics_high = {
        "wave_height_m": 1.17,
        "wind_speed_kmh": 17.4,
        "wind_gusts_kmh": 23.0,
        "cape_j_kg": 350.0,
        "swell_wave_period_s": 8.0,
    }
    idx, verdict = calculate_sea_venture_safety_index(metrics_high, VesselType.COUNTRY_CRAFT)
    assert verdict == "HIGH"
    assert 51 <= idx <= 75

    status, advisory, _, _, cb = assess_vessel_safety(metrics_high, VesselType.COUNTRY_CRAFT)
    assert status == SafetyLevel.AMBER
    assert cb is False
    assert "CAUTION" in advisory
    assert "GREEN" not in advisory

    # Composite EXTREME (>=76) without single red threshold exceeded escalates to RED_ALERT
    metrics_extreme_composite = {
        "wave_height_m": 1.75,   # < 1.8 red
        "wind_speed_kmh": 34.0,  # < 35 red
        "wind_gusts_kmh": 48.0,  # < 50 red
        "cape_j_kg": 1400.0,     # < 1500 red
        "swell_wave_period_s": 12.5,  # < 13 red
    }
    idx_ext, verdict_ext = calculate_sea_venture_safety_index(
        metrics_extreme_composite, VesselType.COUNTRY_CRAFT
    )
    assert verdict_ext == "EXTREME"
    assert idx_ext >= 76
    status_ext, _, _, _, cb_ext = assess_vessel_safety(
        metrics_extreme_composite, VesselType.COUNTRY_CRAFT
    )
    assert status_ext == SafetyLevel.RED_ALERT
    assert cb_ext is True


@pytest.mark.asyncio
async def test_all_clear_never_appears_above_moderate_and_te_mr_amber_not_safe(monkeypatch):
    """
    Verifies:
    - ALL CLEAR text never appears when risk_verdict is HIGH or EXTREME (even if state.safety_status was GREEN).
    - Telugu (te) and Marathi (mr) AMBER templates do NOT output 'Safe' wording.
    - Every template language (en, ta, ml, te, mr, hi) appends a fallback provenance note.
    """
    monkeypatch.setattr(orchestrator, "NUGEN_API_KEY", "")
    monkeypatch.setattr(orchestrator, "GEMINI_API_KEY", "")

    harbour = load_harbours_dict()["kakinada"]
    fallback_weather = await get_weather_marine_report(
        lat=harbour.lat,
        lon=harbour.lon,
        harbour_id=harbour.id,
        harbour_name=harbour.name,
        vessel_type=VesselType.COUNTRY_CRAFT,
        mock_metrics=get_fallback_marine_and_weather(harbour.lat, harbour.lon),
    )

    # Force English state with GREEN + HIGH directly to verify template guard
    state_en_high = OrchestratorState(
        query="Is it safe today?",
        harbour=harbour,
        vessel_type=VesselType.COUNTRY_CRAFT,
        detected_language="en",
        weather_report=fallback_weather,
        safety_status=SafetyLevel.GREEN,
        sea_venture_safety_index=54,
        risk_verdict="HIGH",
    )
    await synthesize_response(state_en_high)
    assert "ALL CLEAR" not in state_en_high.recommendation
    assert "MARITIME CAUTION" in state_en_high.recommendation
    assert "offline snapshot" in state_en_high.recommendation.lower()

    # Telugu AMBER must NOT say సురక్షితం (Safe) and must include fallback provenance
    state_te = OrchestratorState(
        query="సముద్రం ఎలా ఉంది?",
        harbour=harbour,
        vessel_type=VesselType.COUNTRY_CRAFT,
        detected_language="te",
        weather_report=fallback_weather,
    )
    enforce_safety_circuit_breaker(state_te)
    assert state_te.safety_status == SafetyLevel.AMBER
    await synthesize_response(state_te)
    assert "సురక్షితం" not in state_te.recommendation
    assert "జాగ్రత్త" in state_te.recommendation
    assert "FALLBACK_SNAPSHOT" in state_te.recommendation

    # Marathi AMBER must NOT say सुरक्षित (Safe) and must include fallback provenance
    mumbai = load_harbours_dict()["mumbai"]
    mumbai_weather = await get_weather_marine_report(
        lat=mumbai.lat,
        lon=mumbai.lon,
        harbour_id=mumbai.id,
        harbour_name=mumbai.name,
        vessel_type=VesselType.COUNTRY_CRAFT,
        mock_metrics=get_fallback_marine_and_weather(mumbai.lat, mumbai.lon),
    )
    state_mr = OrchestratorState(
        query="आज समुद्रात जावे का?",
        harbour=mumbai,
        vessel_type=VesselType.COUNTRY_CRAFT,
        detected_language="mr",
        weather_report=mumbai_weather,
    )
    enforce_safety_circuit_breaker(state_mr)
    assert state_mr.safety_status == SafetyLevel.AMBER
    await synthesize_response(state_mr)
    assert "सुरक्षित:" not in state_mr.recommendation
    assert "सावधानता" in state_mr.recommendation
    assert "FALLBACK_SNAPSHOT" in state_mr.recommendation

    # Tamil, Malayalam, Hindi fallback notes must all be present
    for lang_code in ("ta", "ml", "hi"):
        st = OrchestratorState(
            query="weather check",
            harbour=harbour,
            vessel_type=VesselType.COUNTRY_CRAFT,
            detected_language=lang_code,
            weather_report=fallback_weather,
            safety_status=SafetyLevel.AMBER,
            sea_venture_safety_index=54,
            risk_verdict="HIGH",
        )
        await synthesize_response(st)
        assert "FALLBACK_SNAPSHOT" in st.recommendation


# ==============================================================================
# 2. MALVAN & RAMESWARAM GEOMETRY + ORIGIN-AWARE PFZ GEOFENCING
# ==============================================================================


def test_malvan_harbour_not_permanent_red_alert_across_all_surfaces(monkeypatch):
    """
    Malvan harbour uses its real jetty coordinates (16.0617, 73.4667) inside Malvan
    Marine Sanctuary and exempts ONLY the harbour mooring point itself from permanent
    RED_ALERT 92 across check_geofence, dashboard summary, district board, chat, and
    safe-route origin handling.
    """
    malvan = load_harbours_dict()["malvan"]
    assert malvan.lat == pytest.approx(16.0617, abs=1e-6)
    assert malvan.lon == pytest.approx(73.4667, abs=1e-6)

    # 1. Harbour mooring geofence check issues WARNING advisory, never CRITICAL
    harbour_geo = check_geofence(malvan.lon, malvan.lat, is_harbour_mooring=True)
    assert harbour_geo.is_violation is False
    assert harbour_geo.alert_level == "WARNING"
    assert "Malvan Marine Sanctuary" in (harbour_geo.boundary_name or "")

    # 2. Dashboard summary banner must not lock Malvan in RED_ALERT
    async def _fallback_refresh(harbour, max_refresh_timeout=12.0):
        return marine_cache_mod.marine_cache.create_fallback_entry(harbour)

    monkeypatch.setattr(marine_cache_mod.marine_cache, "get_or_refresh_harbour", _fallback_refresh)
    for vt in ("country_craft", "mechanized_trawler"):
        dash_resp = client.get(f"/api/v1/dashboard-summary?harbour_id=malvan&vessel_type={vt}")
        assert dash_resp.status_code == 200
        dash = dash_resp.json()
        assert dash["harbour"]["lat"] == pytest.approx(16.0617, abs=1e-6)
        assert dash["harbour"]["lon"] == pytest.approx(73.4667, abs=1e-6)
        assert dash["geofence"]["is_violation"] is False
        assert dash["geofence"]["alert_level"] == "WARNING"
        assert dash["weather"]["safety_status"] != "RED_ALERT"
        if dash["safety_override_banner"]:
            assert "CRITICAL MARITIME SAFETY OVERRIDE" not in dash["safety_override_banner"]

    # 3. District board must report real coordinates and not lock Malvan in RED_ALERT 92
    resp = client.get("/api/v1/district-board?vessel_type=country_craft")
    assert resp.status_code == 200
    malvan_row = next(h for h in resp.json()["harbours"] if h["harbour_id"] == "malvan")
    assert malvan_row["lat"] == pytest.approx(16.0617, abs=1e-6)
    assert malvan_row["lon"] == pytest.approx(73.4667, abs=1e-6)
    assert malvan_row["safety_status"] != "RED_ALERT"
    assert malvan_row["safety_index"] < 92
    assert malvan_row["circuit_breaker_triggered"] is False

    # 4. Chat harbour geofence check (with calm weather) must return AMBER/WARNING, not RED_ALERT 92
    monkeypatch.setattr(orchestrator, "NUGEN_API_KEY", "")
    monkeypatch.setattr(orchestrator, "GEMINI_API_KEY", "")

    async def _calm_weather(*args, **kwargs):
        calm_metrics = {
            "wave_height_m": 0.6,
            "wind_speed_kmh": 10.0,
            "wind_gusts_kmh": 14.0,
            "wave_direction_deg": 270.0,
            "wave_period_s": 7.0,
            "swell_wave_height_m": 0.4,
            "swell_wave_period_s": 7.5,
            "ocean_current_velocity_ms": 0.3,
            "cape_j_kg": 180.0,
            "weather_code": 1,
            "temperature_2m_c": 27.5,
            "source": "Calm Mock Telemetry",
            "is_fallback": False,
            "data_mode": "LIVE",
        }
        return await weather_marine_tool.get_weather_marine_report(
            lat=malvan.lat,
            lon=malvan.lon,
            harbour_id=malvan.id,
            harbour_name=malvan.name,
            vessel_type=kwargs.get("vessel_type", VesselType.COUNTRY_CRAFT),
            mock_metrics=calm_metrics,
        )

    monkeypatch.setattr(orchestrator, "get_weather_marine_report", _calm_weather)
    chat_resp = client.post(
        "/api/v1/chat",
        json={
            "message": "Is it safe to venture out from Malvan jetty tomorrow morning?",
            "harbour_id": "malvan",
            "vessel_type": "country_craft",
        },
    )
    assert chat_resp.status_code == 200
    chat_data = chat_resp.json()
    assert chat_data["safety_status"] == "AMBER"
    assert chat_data["sea_venture_safety_index"] < 92
    assert "CRITICAL MARITIME SAFETY OVERRIDE" not in (chat_data["safety_override_banner"] or "")
    cb_trace = next(t for t in chat_data["agent_traces"] if t["agent_name"] == "SafetyCircuitBreaker")
    assert cb_trace["status"] == "CLEARED"

    # 5. Safe-route origin handling exits Malvan MPA cleanly while keeping offshore legs clear
    mpa_polys = [shape(f["geometry"]) for f in load_mpa_features()]
    imbl_lines = [shape(f["geometry"]) for f in load_imbl_features()]
    for tgt_lat, tgt_lon in [(16.08, 73.25), (15.95, 73.46)]:
        route = compute_safe_route(
            start_lat=malvan.lat,
            start_lon=malvan.lon,
            target_lat=tgt_lat,
            target_lon=tgt_lon,
            harbour_id="malvan",
            destination_name="Offshore Sector",
        )
        assert route.is_safe is True
        assert len(route.waypoints) >= 3
        coords = [(wp.longitude, wp.latitude) for wp in route.waypoints]
        # Every waypoint after the mooring origin itself must be outside all MPAs
        for wx, wy in coords[1:]:
            pt = Point(wx, wy)
            assert all(not poly.contains(pt) for poly in mpa_polys)
        # Every offshore route segment after the initial harbour departure leg must be clear
        for idx in range(1, len(coords) - 1):
            seg = LineString([coords[idx], coords[idx + 1]])
            assert all(not poly.intersects(seg) for poly in mpa_polys)
            assert all(not line.intersects(seg) for line in imbl_lines)


def test_malvan_offshore_mpa_point_still_triggers_critical_red(monkeypatch):
    """
    Offshore protection inside Malvan Marine Sanctuary remains strictly CRITICAL/RED_ALERT
    for arbitrary check_geofence calls, chat user targets, and safe-route destinations.
    """
    malvan = load_harbours_dict()["malvan"]

    # Arbitrary point inside Malvan MPA (both offshore point and unflagged jetty coord) stays CRITICAL
    offshore_inside = check_geofence(73.455, 16.055)
    assert offshore_inside.is_violation is True
    assert offshore_inside.alert_level == "CRITICAL"
    assert "Malvan Marine Sanctuary" in (offshore_inside.boundary_name or "")

    unflagged_coord = check_geofence(malvan.lon, malvan.lat)
    assert unflagged_coord.is_violation is True
    assert unflagged_coord.alert_level == "CRITICAL"

    # Origin-aware check to offshore MPA point remains CRITICAL
    origin_to_mpa = check_geofence(73.455, 16.055, origin_lon=malvan.lon, origin_lat=malvan.lat)
    assert origin_to_mpa.is_violation is True
    assert origin_to_mpa.alert_level == "CRITICAL"

    # Safe route targeting an offshore point inside Malvan MPA must be marked unsafe
    unsafe_route = compute_safe_route(
        start_lat=malvan.lat,
        start_lon=malvan.lon,
        target_lat=16.055,
        target_lon=73.455,
        harbour_id="malvan",
        destination_name="Inside Malvan MPA",
    )
    assert unsafe_route.is_safe is False
    assert unsafe_route.geojson_linestring["properties"]["is_safe"] is False

    # Chat user query targeting inside Malvan MPA must trigger RED_ALERT >= 92
    monkeypatch.setattr(orchestrator, "NUGEN_API_KEY", "")
    monkeypatch.setattr(orchestrator, "GEMINI_API_KEY", "")
    chat_resp = client.post(
        "/api/v1/chat",
        json={
            "message": "Can I fish 1 NM W from Malvan harbour inside the marine sanctuary?",
            "harbour_id": "malvan",
            "vessel_type": "country_craft",
        },
    )
    assert chat_resp.status_code == 200
    chat_data = chat_resp.json()
    assert chat_data["safety_status"] == "RED_ALERT"
    assert chat_data["sea_venture_safety_index"] >= 92
    assert chat_data["risk_verdict"] == "EXTREME"
    assert "CRITICAL MARITIME SAFETY OVERRIDE" in (chat_data["safety_override_banner"] or "")
    cb_trace = next(t for t in chat_data["agent_traces"] if t["agent_name"] == "SafetyCircuitBreaker")
    assert cb_trace["status"] == "TRIGGERED"


@pytest.mark.asyncio
async def test_rameswaram_fallback_pfz_does_not_cross_imbl_and_passes_origin(monkeypatch):
    """Rameswaram fallback PFZ top_recommendation sits on Indian side and never crosses IMBL."""
    rameswaram = load_harbours_dict()["rameswaram"]

    # Force ERDDAP fallback
    async def _fail_erddap(*args, **kwargs):
        raise RuntimeError("ERDDAP offline")

    monkeypatch.setattr(ocean_pfz_tool, "fetch_sst_grid", _fail_erddap)
    report: PFZReport = await compute_pfz_zones("rameswaram", max_candidates=3)
    assert report.data_mode == "FALLBACK_SNAPSHOT"
    assert report.top_recommendation is not None
    top = report.top_recommendation
    assert top.is_geofence_safe is True

    geo = check_geofence(
        top.longitude,
        top.latitude,
        origin_lon=rameswaram.lon,
        origin_lat=rameswaram.lat,
    )
    assert geo.is_violation is False
    assert geo.alert_level != "CRITICAL"

    # Sync fallback in marine_cache must match
    sync_report = compute_pfz_zones_sync_fallback(rameswaram)
    assert sync_report.top_recommendation is not None
    sync_top = sync_report.top_recommendation
    assert sync_top.is_geofence_safe is True
    sync_geo = check_geofence(
        sync_top.longitude,
        sync_top.latitude,
        origin_lon=rameswaram.lon,
        origin_lat=rameswaram.lat,
    )
    assert sync_geo.is_violation is False

    # Inject a high-scoring grid point across IMBL (9.18, 79.38) alongside a safe Indian point (9.48, 79.36):
    # passing origin must quarantine the cross-IMBL point!
    custom_points = [
        {
            "sector": "cross_imbl_high_score",
            "lat": 9.18,
            "lon": 79.38,
            "sst_c": 27.6,
            "chla_mg_m3": 2.3,
            "sst_gradient_c_per_km": 0.28,
            "depth_m": 25.0,
        },
        {
            "sector": "indian_palk_bay_safe",
            "lat": 9.48,
            "lon": 79.36,
            "sst_c": 28.0,
            "chla_mg_m3": 1.6,
            "sst_gradient_c_per_km": 0.20,
            "depth_m": 20.0,
        },
    ]
    custom_report = await compute_pfz_zones(
        "rameswaram", max_candidates=3, custom_points=custom_points
    )
    cross_cand = next(c for c in custom_report.candidates if c.zone_id == "cross_imbl_high_score")
    assert cross_cand.is_geofence_safe is False
    assert custom_report.top_recommendation is not None
    assert custom_report.top_recommendation.zone_id == "indian_palk_bay_safe"

    # Also verify marine_cache.compute_pfz_zones_sync_fallback quarantines cross-IMBL points
    monkeypatch.setattr(
        ocean_pfz_tool,
        "load_ocean_grid",
        lambda: {"points": custom_points},
    )
    sync_custom = marine_cache_mod.compute_pfz_zones_sync_fallback(rameswaram)
    assert sync_custom.top_recommendation is not None
    assert sync_custom.top_recommendation.zone_id == "indian_palk_bay_safe"


# ==============================================================================
# 3. APP.JSX CROSS-HARBOUR LIVE SUMMARY LEAK GUARD
# ==============================================================================


def test_app_jsx_keys_last_live_summary_by_harbour_and_vessel():
    """Verify frontend/src/App.jsx keys lastLiveSummaryRef by harbourId and vessel."""
    app_jsx = Path("frontend/src/App.jsx").read_text(encoding="utf-8")
    assert "const summaryKey = `${harbourId}|${vessel}`;" in app_jsx
    assert "lastLiveSummaryRef.current[summaryKey]" in app_jsx
    assert "activeSummaryKeyRef.current" in app_jsx


# ==============================================================================
# 4. DECOUPLED OPEN-METEO MARINE (200) + FORECAST (429) & COOLDOWN
# ==============================================================================


@pytest.mark.asyncio
async def test_marine_200_plus_forecast_429_retains_marine_and_activates_cooldown(monkeypatch):
    """
    When Open-Meteo Marine returns 200 and Forecast returns 429:
    - Live Marine wave/swell/period/current fields are retained
    - Only Forecast fields (wind, gusts, CAPE, temp) fall back to climatology
    - Provenance is labeled PARTIAL_LIVE honestly
    - Both requests include forecast_days=2
    - Subsequent call within 300s skips Forecast HTTP call due to cooldown
    """
    now_utc = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    hour_str = now_utc.strftime("%Y-%m-%dT%H:00")

    marine_payload = {
        "hourly": {
            "time": [hour_str],
            "wave_height": [1.73],
            "wave_direction": [212.0],
            "wave_period": [8.4],
            "swell_wave_height": [1.31],
            "swell_wave_period": [10.6],
            "ocean_current_velocity": [0.64],
        }
    }

    calls = {"marine": 0, "forecast": 0, "params": []}

    class _MockResp:
        def __init__(self, status_code, data=None):
            self.status_code = status_code
            self._data = data or {}
            self.request = httpx.Request("GET", "https://example.invalid")

        def raise_for_status(self):
            if self.status_code >= 400:
                raise httpx.HTTPStatusError(
                    f"HTTP {self.status_code}", request=self.request, response=self
                )

        def json(self):
            return self._data

    class _MockClient:
        def __init__(self, *args, **kwargs):
            pass

        async def get(self, url, params=None):
            calls["params"].append((str(url), dict(params or {})))
            if "marine" in str(url):
                calls["marine"] += 1
                return _MockResp(200, marine_payload)
            calls["forecast"] += 1
            return _MockResp(429, {"error": True, "reason": "Rate limit exceeded"})

        async def aclose(self):
            pass

    monkeypatch.setattr(weather_marine_tool.httpx, "AsyncClient", _MockClient)

    # First call: Marine 200, Forecast 429
    res = await fetch_live_marine_and_weather(lat=9.2876, lon=79.3129, target_dt=now_utc)

    assert calls["marine"] == 1
    assert calls["forecast"] == 1
    assert all(p.get("forecast_days") == 2 for _, p in calls["params"])

    # Live marine fields retained
    assert res["wave_height_m"] == 1.73
    assert res["wave_direction_deg"] == 212.0
    assert res["wave_period_s"] == 8.4
    assert res["swell_wave_height_m"] == 1.31
    assert res["swell_wave_period_s"] == 10.6
    assert res["ocean_current_velocity_ms"] == 0.64

    # Forecast fields fell back to climatological baseline
    fb = get_fallback_marine_and_weather(9.2876, 79.3129)
    assert res["wind_speed_kmh"] == fb["wind_speed_kmh"]
    assert res["wind_gusts_kmh"] == fb["wind_gusts_kmh"]
    assert res["cape_j_kg"] == fb["cape_j_kg"]
    assert res["temperature_2m_c"] == fb["temperature_2m_c"]

    # Honest provenance
    assert res["data_mode"] == "PARTIAL_LIVE"
    assert res["marine_is_live"] is True
    assert res["forecast_is_fallback"] is True
    assert res["is_fallback"] is False
    assert "Partial Live" in res["source"]

    # WeatherHazardReport preserves PARTIAL_LIVE provenance
    weather_marine_tool._WEATHER_CACHE.clear()
    # Second call within 300s cooldown must NOT hit Forecast URL again
    report = await get_weather_marine_report(
        lat=9.2876,
        lon=79.3129,
        harbour_id="rameswaram",
        harbour_name="Rameswaram Fishing Jetty",
        vessel_type=VesselType.COUNTRY_CRAFT,
        target_dt=now_utc,
    )
    assert calls["marine"] == 2
    assert calls["forecast"] == 1, "Forecast endpoint must be skipped during 300s 429 cooldown"
    assert report.wave_height_m == 1.73
    assert report.swell_wave_period_s == 10.6
    assert report.evidence_ledger_entry is not None
    assert report.evidence_ledger_entry.data_mode == "PARTIAL_LIVE"
    assert report.provenance.metrics["forecast_is_fallback"] is True
    assert report.provenance.metrics["marine_is_live"] is True

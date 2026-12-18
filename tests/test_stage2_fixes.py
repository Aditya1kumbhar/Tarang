"""
Stage 2 Regression Tests — Memory Bounding, Tomorrow 48h Cache Reuse,
Bearing Regex, Productivity & PFZ Honesty, Geofence Caching, GZip, and UI Honesty.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import time
from unittest.mock import MagicMock

import httpx
import pytest
from starlette.testclient import TestClient

from backend import main as main_mod
from backend.agents import orchestrator
from backend.agents.state import OrchestratorState
from backend.auth import UserSession, get_current_user
from backend.schemas.models import (
    ChatRequest,
    HarbourID,
    HarbourInfo,
    PFZReport,
    VesselType,
)
from backend.tools import ocean_pfz_tool, satellite_erddap, weather_marine_tool
from backend.tools.cache_utils import BoundedTTLCache
from backend.tools.marine_cache import (
    HarbourCacheEntry,
    MarineDataCache,
    compute_pfz_zones_sync_fallback,
)


@pytest.fixture(autouse=True)
def _reset_stage2_state():
    main_mod._CHAT_CACHE.clear()
    main_mod._CHAT_INFLIGHT.clear()
    weather_marine_tool._WEATHER_CACHE.clear()
    satellite_erddap.clear_raw_grid_caches()
    main_mod._load_geofence_geojson.cache_clear()
    orchestrator._GEMINI_MODEL_COOLDOWNS.clear()
    orchestrator._NUGEN_COOLDOWN_UNTIL = 0.0
    yield
    main_mod._CHAT_CACHE.clear()
    main_mod._CHAT_INFLIGHT.clear()
    weather_marine_tool._WEATHER_CACHE.clear()
    satellite_erddap.clear_raw_grid_caches()


# ==============================================================================
# 1. BOUNDED LRU + TTL CACHES & SINGLE-FLIGHT COALESCING
# ==============================================================================


def test_chat_and_weather_caches_enforce_lru_bounds_and_ttl():
    assert isinstance(main_mod._CHAT_CACHE, BoundedTTLCache)
    assert main_mod._CHAT_CACHE.maxsize == 128

    assert isinstance(weather_marine_tool._WEATHER_CACHE, BoundedTTLCache)
    assert weather_marine_tool._WEATHER_CACHE.maxsize == 64

    now = time.time()
    # Fill _CHAT_CACHE beyond maxsize=128 and touch key_0 to verify LRU (not FIFO)
    main_mod._CHAT_CACHE["key_0"] = (now, "val_0")
    for i in range(1, 128):
        main_mod._CHAT_CACHE[f"key_{i}"] = (now, f"val_{i}")
    # Touch key_0 so key_1 becomes least-recently-used
    assert main_mod._CHAT_CACHE.get("key_0") == (now, "val_0")
    for i in range(128, 140):
        main_mod._CHAT_CACHE[f"key_{i}"] = (now, f"val_{i}")

    assert len(main_mod._CHAT_CACHE) == 128
    assert "key_0" in main_mod._CHAT_CACHE
    assert "key_1" not in main_mod._CHAT_CACHE

    # Fill _WEATHER_CACHE beyond maxsize=64
    for i in range(80):
        weather_marine_tool._WEATHER_CACHE[(9.0, 79.0, f"h_{i}")] = (now, {"idx": i})
    assert len(weather_marine_tool._WEATHER_CACHE) == 64

    # Verify TTL pruning removes expired entries
    ttl_cache = BoundedTTLCache(maxsize=4, ttl_seconds=10.0)
    ttl_cache["stale"] = (now - 20.0, "old")
    ttl_cache["fresh"] = (now, "new")
    assert "stale" not in ttl_cache
    assert ttl_cache.get("stale") is None
    assert ttl_cache.get("fresh") == (now, "new")


def _test_user(name: str = "Stage2 Test") -> UserSession:
    now = int(time.time())
    return UserSession(
        sub="stage2-test-sub",
        email="fisher@orca.test",
        name=name,
        issued_at=now,
        expires_at=now + 3600,
    )


@pytest.mark.asyncio
async def test_chat_cache_miss_single_flight_coalescing(monkeypatch):
    main_mod.app.dependency_overrides[get_current_user] = lambda: _test_user("Coalesce Test")
    calls = {"count": 0}
    started = asyncio.Event()
    release = asyncio.Event()

    async def _fake_orchestrator(req: ChatRequest):
        calls["count"] += 1
        started.set()
        await release.wait()
        return main_mod.ChatResponse(
            recommendation="Coalesced advisory",
            safety_status=main_mod.SafetyLevel.GREEN,
            sea_venture_safety_index=18,
            risk_verdict="LOW",
            evidence_and_reasoning=["Weather & Marine: Wave 0.9m"],
            detected_language="en",
            harbour=ocean_pfz_tool.load_harbours_dict()["rameswaram"],
            vessel_type=VesselType.COUNTRY_CRAFT,
            weather_data_mode="LIVE",
            pfz_data_mode="FALLBACK_SNAPSHOT",
            synthesis_mode="template_fallback",
        )

    monkeypatch.setattr(main_mod, "run_orchestrator", _fake_orchestrator)

    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    budget_key = f"AI_DAILY_BUDGET:{today_utc}"
    before_budget = main_mod.limiter._storage.get(budget_key)

    payload = {
        "message": "Coalesce concurrent test query off Rameswaram",
        "harbour_id": "rameswaram",
        "vessel_type": "country_craft",
        "language": "en",
    }

    try:
        transport = httpx.ASGITransport(app=main_mod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            leader_task = asyncio.create_task(client.post("/api/v1/chat", json=payload))
            await started.wait()
            waiter_tasks = [
                asyncio.create_task(client.post("/api/v1/chat", json=payload))
                for _ in range(4)
            ]
            # Yield control so waiters enter inflight.event.wait()
            await asyncio.sleep(0.05)
            release.set()
            responses = await asyncio.gather(leader_task, *waiter_tasks)

        assert calls["count"] == 1
        assert all(r.status_code == 200 for r in responses)
        assert all(r.json()["recommendation"] == "Coalesced advisory" for r in responses)
        after_budget = main_mod.limiter._storage.get(budget_key)
        assert after_budget == before_budget + 1
    finally:
        main_mod.app.dependency_overrides.clear()


# ==============================================================================
# 2. PFZ MEMORY SHRINK & RAW SST/CHL CACHE CLEAR/SHRINK
# ==============================================================================


def test_pfz_build_evaluates_geofence_and_models_for_top_candidates_only(monkeypatch):
    harbour = ocean_pfz_tool.load_harbours_dict()["kochi"]
    # Build 50 offshore points between ~15 km and ~70 km west of Kochi
    grid_points = [
        {
            "sector": f"pt_{i}",
            "lat": 9.93 + (i % 5) * 0.03,
            "lon": 76.00 - (i // 5) * 0.04,
            "sst_c": 27.5 + (i % 4) * 0.2,
            "chla_mg_m3": 0.5 + (i % 10) * 0.15,
            "sst_gradient_c_per_km": 0.10 + (i % 6) * 0.03,
        }
        for i in range(50)
    ]

    geo_calls = {"count": 0}
    orig_check = ocean_pfz_tool.check_geofence

    def _counting_check(*args, **kwargs):
        geo_calls["count"] += 1
        return orig_check(*args, **kwargs)

    monkeypatch.setattr(ocean_pfz_tool, "check_geofence", _counting_check)

    report = ocean_pfz_tool._build_pfz_report_sync(
        harbour=harbour,
        harbour_id="kochi",
        max_candidates=3,
        grid_points=grid_points,
        dataset_name="Test Grid",
        data_mode="LIVE_SATELLITE",
        satellite_timestamp="2026-12-18T00:00:00Z",
        is_custom=False,
    )

    assert len(report.candidates) == 3
    assert report.provenance.metrics["evaluated_candidate_count"] == 50
    # Top 3 are offshore/safe, so geofence & PFZCandidate build runs only 3 times (not 50!)
    assert geo_calls["count"] == 3


@pytest.mark.asyncio
async def test_compute_pfz_zones_clears_raw_sst_chl_caches_after_build(monkeypatch):
    assert isinstance(satellite_erddap._SST_CACHE, BoundedTTLCache)
    assert isinstance(satellite_erddap._CHL_CACHE, BoundedTTLCache)
    assert satellite_erddap._CACHE_TTL_SECONDS <= 300

    # Populate raw caches before calling compute_pfz_zones
    satellite_erddap._SST_CACHE[(8.0, 11.0, 75.0, 78.0)] = (time.time(), [{"lat": 9.9, "lon": 76.0, "sst_c": 28.1}])
    satellite_erddap._CHL_CACHE[(8.0, 11.0, 75.0, 78.0)] = (time.time(), [{"lat": 9.9, "lon": 76.0, "chla_mg_m3": 1.2}])

    mock_sst = satellite_erddap.SatelliteGridResult(
        [
            {"lat": 9.90, "lon": 76.00, "sst_c": 28.2, "timestamp": "2026-12-18T12:00:00Z"},
            {"lat": 9.95, "lon": 76.00, "sst_c": 28.6, "timestamp": "2026-12-18T12:00:00Z"},
            {"lat": 9.90, "lon": 75.95, "sst_c": 28.4, "timestamp": "2026-12-18T12:00:00Z"},
            {"lat": 9.95, "lon": 75.95, "sst_c": 28.9, "timestamp": "2026-12-18T12:00:00Z"},
        ],
        "2026-12-18T12:00:00Z",
    )
    mock_chl = satellite_erddap.SatelliteGridResult(
        [
            {"lat": 9.91, "lon": 75.99, "chla_mg_m3": 1.5, "timestamp": "2026-12-18T12:00:00Z"},
            {"lat": 9.94, "lon": 75.96, "chla_mg_m3": 1.9, "timestamp": "2026-12-18T12:00:00Z"},
        ],
        "2026-12-18T12:00:00Z",
    )

    async def _mock_sst(*args, **kwargs):
        return mock_sst

    async def _mock_chl(*args, **kwargs):
        return mock_chl

    monkeypatch.setattr(ocean_pfz_tool, "fetch_sst_grid", _mock_sst)
    monkeypatch.setattr(ocean_pfz_tool, "fetch_chl_grid", _mock_chl)

    report = await ocean_pfz_tool.compute_pfz_zones("kochi", max_candidates=3)
    assert report.data_mode == "LIVE_SATELLITE"
    assert len(satellite_erddap._SST_CACHE) == 0
    assert len(satellite_erddap._CHL_CACHE) == 0


# ==============================================================================
# 3. REUSE CACHED 48H FORECAST FOR TOMORROW QUERIES OFFLINE
# ==============================================================================


@pytest.mark.asyncio
async def test_tomorrow_query_reuses_cached_48h_forecast_offline(monkeypatch):
    cache = MarineDataCache()
    monkeypatch.setattr(orchestrator, "marine_cache", cache)

    now_utc = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    ist_tz = timezone(timedelta(hours=5, minutes=30))
    tomorrow_ist_date = (now_utc.astimezone(ist_tz) + timedelta(days=1)).date()
    tomorrow_1800_utc = datetime.combine(
        tomorrow_ist_date, datetime.min.time().replace(hour=18), tzinfo=ist_tz
    ).astimezone(timezone.utc)

    base_dt = now_utc - timedelta(hours=2)
    times = [(base_dt + timedelta(hours=h)).strftime("%Y-%m-%dT%H:00") for h in range(48)]
    waves = [0.85 for _ in range(48)]
    winds = [14.0 for _ in range(48)]
    gusts = [19.0 for _ in range(48)]
    capes = [250.0 for _ in range(48)]
    for idx, t_str in enumerate(times):
        t_dt = datetime.fromisoformat(t_str).replace(tzinfo=timezone.utc)
        if abs((t_dt - tomorrow_1800_utc).total_seconds()) <= 1800:
            waves[idx] = 2.45
            winds[idx] = 36.0
            gusts[idx] = 48.0
            capes[idx] = 950.0

    marine_payload = {
        "hourly": {
            "time": times,
            "wave_height": waves,
            "wave_direction": [205.0] * 48,
            "wave_period": [7.2] * 48,
            "swell_wave_height": [0.9] * 48,
            "swell_wave_period": [8.1] * 48,
            "ocean_current_velocity": [0.35] * 48,
        }
    }
    forecast_payload = {
        "hourly": {
            "time": times,
            "temperature_2m": [28.4] * 48,
            "wind_speed_10m": winds,
            "wind_gusts_10m": gusts,
            "cape": capes,
            "weather_code": [1] * 48,
        }
    }

    class _MockResp:
        def __init__(self, data):
            self.status_code = 200
            self._data = data

        def raise_for_status(self):
            pass

        def json(self):
            return self._data

    http_calls = {"count": 0}

    class _WarmClient:
        def __init__(self, *args, **kwargs):
            pass

        async def get(self, url, params=None):
            http_calls["count"] += 1
            return _MockResp(marine_payload if "marine" in str(url) else forecast_payload)

        async def aclose(self):
            pass

    monkeypatch.setattr(weather_marine_tool.httpx, "AsyncClient", _WarmClient)

    kochi = ocean_pfz_tool.load_harbours_dict()["kochi"]
    monkeypatch.setattr(
        "backend.tools.marine_cache.compute_pfz_zones",
        lambda **kwargs: asyncio.sleep(0, result=compute_pfz_zones_sync_fallback(kochi)),
    )

    entry = await cache.warm_harbour(kochi, timeout=5.0)
    assert entry.weather_data_mode == "LIVE"
    assert entry.hourly_forecast_48h is not None
    assert http_calls["count"] == 2

    # Clear _WEATHER_CACHE and forbid ANY network calls during tomorrow query
    weather_marine_tool._WEATHER_CACHE.clear()

    class _FailIfNetworkClient:
        def __init__(self, *args, **kwargs):
            pass

        async def get(self, *args, **kwargs):
            raise AssertionError("Tomorrow query must evaluate offline from HarbourCacheEntry.hourly_forecast_48h")

        async def aclose(self):
            pass

    monkeypatch.setattr(weather_marine_tool.httpx, "AsyncClient", _FailIfNetworkClient)

    state = OrchestratorState(query="Is it safe off Kochi tomorrow evening?")
    orchestrator.plan_execution(
        ChatRequest(message="Is it safe off Kochi tomorrow evening?", harbour_id=HarbourID.KOCHI),
        state,
    )
    assert state.target_dt is not None
    await orchestrator.run_weather_hazard_agent(state)

    assert state.weather_report is not None
    assert state.weather_report.wave_height_m == 2.45
    assert state.weather_report.wind_speed_kmh == 36.0
    assert state.weather_report.safety_status.value == "RED_ALERT"
    assert state.weather_report.evidence_ledger_entry.data_mode == "LIVE"


# ==============================================================================
# 4. CARDINAL BEARING REGEX (NO "nautical" -> "N" FALSE MATCH)
# ==============================================================================


def test_cardinal_bearing_word_boundary_prevents_nautical_false_match():
    # "nautical" must NOT match "N" (0.0 deg) when no compass direction is given
    s_none = OrchestratorState(query="Are there hazards 12 nautical miles offshore from Kochi?")
    orchestrator.plan_execution(
        ChatRequest(message=s_none.query, harbour_id=HarbourID.KOCHI),
        s_none,
    )
    assert s_none.target_distance_nm == 12.0
    assert s_none.target_bearing_deg is None
    assert s_none.target_coordinates is None

    # "SW" must match 225.0 deg instead of "N" inside "nautical"
    s_sw = OrchestratorState(query="Find fishing coordinates 12 nautical miles SW of Kochi")
    orchestrator.plan_execution(
        ChatRequest(message=s_sw.query, harbour_id=HarbourID.KOCHI),
        s_sw,
    )
    assert s_sw.target_bearing_deg == 225.0

    # Longest key first: "WNW" -> 292.5 deg (not W=270 or N=0)
    s_wnw = OrchestratorState(query="Navigate 15 nautical miles WNW from Mumbai")
    orchestrator.plan_execution(
        ChatRequest(message=s_wnw.query, harbour_id=HarbourID.MUMBAI),
        s_wnw,
    )
    assert s_wnw.target_bearing_deg == 292.5

    # Explicit "N" with word boundary still resolves to 0.0 deg
    s_n = OrchestratorState(query="Check 10 nautical miles N of Chennai")
    orchestrator.plan_execution(
        ChatRequest(message=s_n.query, harbour_id=HarbourID.CHENNAI),
        s_n,
    )
    assert s_n.target_bearing_deg == 0.0


# ==============================================================================
# 5. PRODUCTIVITY DIAGNOSTIC & PFZ DATA MODE HONESTY
# ==============================================================================


@pytest.mark.asyncio
async def test_productivity_diagnostic_labels_simulated_baseline_honestly(monkeypatch):
    cache = MarineDataCache()
    monkeypatch.setattr(orchestrator, "marine_cache", cache)
    monkeypatch.setattr(orchestrator, "NUGEN_API_KEY", "")
    monkeypatch.setattr(orchestrator, "GEMINI_API_KEY", "")

    resp = await orchestrator.run_orchestrator(
        ChatRequest(
            message="Why has fish catch productivity dropped near Mangaluru?",
            harbour_id=HarbourID.MANGALURU,
            vessel_type=VesselType.COUNTRY_CRAFT,
        )
    )

    diag_entries = [e for e in resp.evidence_ledger if e.station_id.startswith("DIAG-")]
    assert len(diag_entries) == 1
    assert diag_entries[0].data_mode == "FALLBACK_SNAPSHOT"
    assert diag_entries[0].freshness_age_minutes == 120.0
    assert "Simulated Diagnostic Baseline" in diag_entries[0].source_sensor
    assert resp.pfz_data_mode == "FALLBACK_SNAPSHOT"


@pytest.mark.asyncio
async def test_productivity_diagnostic_uses_cached_live_satellite_when_available(monkeypatch):
    cache = MarineDataCache()
    mangaluru = ocean_pfz_tool.load_harbours_dict()["mangaluru"]
    live_pfz = ocean_pfz_tool._build_pfz_report_sync(
        harbour=mangaluru,
        harbour_id="mangaluru",
        max_candidates=3,
        grid_points=[
            {
                "sector": "sat_live_1",
                "lat": 12.85,
                "lon": 74.60,
                "sst_c": 30.2,
                "chla_mg_m3": 0.14,
                "sst_gradient_c_per_km": 0.19,
            }
        ],
        dataset_name="NOAA CoastWatch ERDDAP (CRW SST + VIIRS Chl-a)",
        data_mode="LIVE_SATELLITE",
        satellite_timestamp="2026-12-18T12:00:00Z",
        is_custom=False,
    )
    fallback_entry = cache.create_fallback_entry(mangaluru)
    cache.set_entry(
        HarbourCacheEntry(
            harbour_id="mangaluru",
            harbour=mangaluru,
            weather_by_vessel=fallback_entry.weather_by_vessel,
            pfz_report=live_pfz,
            geofence=fallback_entry.geofence,
            weather_data_mode="FALLBACK_SNAPSHOT",
            pfz_data_mode="LIVE_SATELLITE",
            satellite_timestamp="2026-12-18T12:00:00Z",
            pfz_computed_at=datetime.now(timezone.utc),
        )
    )
    monkeypatch.setattr(orchestrator, "marine_cache", cache)

    state = OrchestratorState(query="Why has fish productivity declined?")
    orchestrator.plan_execution(
        ChatRequest(message=state.query, harbour_id=HarbourID.MANGALURU),
        state,
    )
    await orchestrator.run_productivity_diagnostic_agent(state)
    orchestrator.enforce_safety_circuit_breaker(state)

    assert state.productivity_diagnosis is not None
    assert state.productivity_diagnosis.sst_anomaly_c == 2.2
    assert state.productivity_diagnosis.chla_current_mg_m3 == 0.14
    diag_entries = [e for e in state.evidence_ledger if e.station_id.startswith("DIAG-")]
    assert len(diag_entries) == 1
    assert diag_entries[0].data_mode == "LIVE_SATELLITE"


@pytest.mark.asyncio
async def test_pfz_data_mode_not_faked_live_when_ocean_agent_skipped(monkeypatch):
    cache = MarineDataCache()
    monkeypatch.setattr(orchestrator, "marine_cache", cache)
    monkeypatch.setattr(orchestrator, "NUGEN_API_KEY", "")
    monkeypatch.setattr(orchestrator, "GEMINI_API_KEY", "")

    # Weather-only query skips OceanAnalyticsAgent (state.pfz_report is None)
    resp = await orchestrator.run_orchestrator(
        ChatRequest(
            message="What is the wave height near Chennai?",
            harbour_id=HarbourID.CHENNAI,
            vessel_type=VesselType.COUNTRY_CRAFT,
        )
    )
    assert resp.pfz_data_mode == "FALLBACK_SNAPSHOT"


# ==============================================================================
# 6. GEOFENCE CACHE, GZIP MIDDLEWARE & FRONTEND HONESTY / KEEP-MOUNTED CHECKS
# ==============================================================================


def test_geofence_endpoints_cached_and_gzip_enabled():
    main_mod.app.dependency_overrides[get_current_user] = lambda: _test_user("Geofence Cache Test")
    try:
        client = TestClient(main_mod.app)
        r1 = client.get("/api/v1/geofences/imbl", headers={"Accept-Encoding": "gzip"})
        r2 = client.get("/api/v1/geofences/imbl", headers={"Accept-Encoding": "gzip"})
        r3 = client.get("/api/v1/geofences/mpa", headers={"Accept-Encoding": "gzip"})
        r4 = client.get("/api/v1/geofences/mpa", headers={"Accept-Encoding": "gzip"})

        assert r1.status_code == 200 and r2.status_code == 200
        assert r3.status_code == 200 and r4.status_code == 200
        assert r1.headers.get("content-encoding") == "gzip"
        assert r3.headers.get("content-encoding") == "gzip"
        info = main_mod._load_geofence_geojson.cache_info()
        assert info.currsize == 2
        assert info.hits >= 2
    finally:
        main_mod.app.dependency_overrides.clear()


def test_frontend_stage2_honesty_map_persistence_and_local_leaflet_css():
    repo_root = Path(__file__).resolve().parent.parent
    app_src = (repo_root / "frontend/src/App.jsx").read_text(encoding="utf-8")
    chat_src = (repo_root / "frontend/src/components/ChatPanel.jsx").read_text(encoding="utf-8")
    main_src = (repo_root / "frontend/src/main.jsx").read_text(encoding="utf-8")

    # 1. Local leaflet.css import in main.jsx
    assert "leaflet/dist/leaflet.css" in main_src

    # 2. App.jsx passes synthesis_mode and keeps MarineMap mounted across personaMode toggles
    assert "synthesis_mode: data.synthesis_mode" in app_src
    assert "personaMode === 'district' ? 'hidden' : 'flex'" in app_src

    # 3. ChatPanel.jsx renders AI Synthesized vs Deterministic Template badge & honest pfz fallback
    assert "AI Synthesized" in chat_src
    assert "Deterministic Template" in chat_src
    assert "provenanceInfo?.pfz_data_mode || 'FALLBACK_SNAPSHOT'" in chat_src

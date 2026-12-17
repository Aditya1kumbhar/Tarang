"""Stage 1 stability, concurrency, event-loop unblocking, and resilience tests.

All external API calls (Open-Meteo, NOAA ERDDAP, Nugen, Gemini) are mocked;
zero live network requests are made.
"""

from __future__ import annotations

import asyncio
import importlib
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from limits.storage.memory import MemoryStorage

import backend.config as config
import backend.rate_limiter as rate_limiter
from backend.agents import orchestrator
from backend.agents.orchestrator import run_orchestrator
from backend.agents.state import OrchestratorState
from backend.schemas.models import (
    ChatRequest,
    HarbourID,
    HarbourInfo,
    PFZCandidate,
    PFZReport,
    SafetyLevel,
    VesselType,
    WeatherHazardReport,
)
from backend.tools import marine_cache as mc
from backend.tools.marine_cache import MarineDataCache, REQUESTED_HARBOUR_TTL_SECONDS


def _make_harbour(hid: str = "rameswaram", lat: float = 9.2881, lon: float = 79.3129) -> HarbourInfo:
    return HarbourInfo(
        id=hid,
        name=f"Harbour {hid}",
        local_name=f"Local {hid}",
        state="Tamil Nadu",
        lat=lat,
        lon=lon,
        primary_language="ta",
    )


def _make_live_pfz(harbour: HarbourInfo, zone_id: str = "live_zone_1") -> PFZReport:
    cand = PFZCandidate(
        zone_id=zone_id,
        latitude=harbour.lat + 0.12,
        longitude=harbour.lon + 0.12,
        distance_km=18.5,
        distance_nm=10.0,
        bearing_deg=45.0,
        bearing_cardinal="NE",
        sst_c=27.5,
        chla_mg_m3=1.2,
        sst_gradient_c_per_km=0.22,
        depth_m=30.0,
        pfz_score=88.5,
        is_geofence_safe=True,
        biological_rationale="Live satellite thermal front [Clear of maritime geofences]",
        evidence_ledger_entry={
            "parameter_name": "Chlorophyll-a & SST Co-location (PFZ)",
            "source_sensor": "NOAA CoastWatch ERDDAP",
            "platform_mission": "GOES / MODIS",
            "timestamp_utc": "2026-12-17T06:00:00Z",
            "spatial_resolution": "4 km",
            "confidence_tier": "High",
            "data_mode": "LIVE_SATELLITE",
            "freshness_age_minutes": 15.0,
            "station_id": f"ERDDAP-{harbour.id.upper()}",
            "anomaly_note": "Live satellite grid",
        },
    )
    return PFZReport(
        harbour_id=harbour.id,
        harbour_name=harbour.name,
        candidates=[cand],
        top_recommendation=cand,
        data_mode="LIVE_SATELLITE",
        satellite_timestamp="2026-12-17T06:00:00Z",
        provenance={
            "source_dataset": "NOAA CoastWatch ERDDAP",
            "timestamp_utc": "2026-12-17T06:00:00Z",
            "coordinates": [harbour.lat, harbour.lon],
            "confidence_score": 0.94,
            "data_mode": "LIVE_SATELLITE",
            "reasoning_trace": "Live ERDDAP satellite merge",
        },
    )


def _make_live_weather(harbour: HarbourInfo, vt: VesselType) -> WeatherHazardReport:
    fb = MarineDataCache().create_fallback_entry(harbour).weather_by_vessel[vt.value]
    data = fb.model_dump()
    data["evidence_ledger_entry"]["data_mode"] = "LIVE"
    data["evidence_ledger_entry"]["source_sensor"] = "Live Open-Meteo GFS/ECMWF"
    data["evidence_ledger_entry"]["timestamp_utc"] = "2026-12-17T09:00:00Z"
    data["provenance"]["metrics"]["is_fallback"] = False
    data["provenance"]["metrics"]["data_mode"] = "LIVE"
    return WeatherHazardReport(**data)


@pytest.fixture(autouse=True)
def _reset_orchestrator_cooldowns():
    orchestrator._NUGEN_COOLDOWN_UNTIL = 0.0
    orchestrator._GEMINI_MODEL_COOLDOWNS.clear()
    yield
    orchestrator._NUGEN_COOLDOWN_UNTIL = 0.0
    orchestrator._GEMINI_MODEL_COOLDOWNS.clear()


# ---------------------------------------------------------------------------
# 1. PFZ self-healing & live-overwrite protection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_failed_pfz_does_not_stamp_pfz_computed_at_and_self_heals(monkeypatch):
    """FALLBACK_SNAPSHOT PFZ must leave pfz_computed_at=None so next warm retries and heals."""
    harbour = _make_harbour("kochi", lat=9.9312, lon=76.2673)
    cache = MarineDataCache()
    calls = {"pfz": 0}

    async def mock_weather(**kwargs):
        return _make_live_weather(harbour, kwargs["vessel_type"])

    async def mock_pfz(**kwargs):
        calls["pfz"] += 1
        if calls["pfz"] == 1:
            return mc.compute_pfz_zones_sync_fallback(harbour)
        return _make_live_pfz(harbour)

    monkeypatch.setattr(mc, "get_weather_marine_report", mock_weather)
    monkeypatch.setattr(mc, "compute_pfz_zones", mock_pfz)

    # First warm: PFZ fails into FALLBACK_SNAPSHOT -> pfz_computed_at must remain None
    entry1 = await cache.warm_harbour(harbour, timeout=5.0)
    assert entry1.pfz_data_mode == "FALLBACK_SNAPSHOT"
    assert entry1.pfz_computed_at is None
    assert entry1.weather_data_mode == "LIVE"

    # Second warm: because pfz_computed_at is None, compute_pfz_zones IS retried and heals
    entry2 = await cache.warm_harbour(harbour, timeout=5.0)
    assert calls["pfz"] == 2
    assert entry2.pfz_data_mode == "LIVE_SATELLITE"
    assert entry2.pfz_computed_at is not None


@pytest.mark.asyncio
async def test_fallback_never_overwrites_existing_live_weather_or_live_pfz(monkeypatch):
    """Existing LIVE weather and LIVE_SATELLITE PFZ must survive transient fallback returns."""
    harbour = _make_harbour("paradip", lat=20.2653, lon=86.6742)
    cache = MarineDataCache()
    live_pfz = _make_live_pfz(harbour, zone_id="live_paradip_zone")
    live_cc = _make_live_weather(harbour, VesselType.COUNTRY_CRAFT)
    live_tr = _make_live_weather(harbour, VesselType.MECHANIZED_TRAWLER)

    # Seed existing entry with LIVE weather and expired (>6h) LIVE_SATELLITE PFZ
    old_pfz_time = datetime.now(timezone.utc) - timedelta(hours=7)
    seed_entry = cache.create_fallback_entry(harbour)
    seed_entry.weather_by_vessel = {
        VesselType.COUNTRY_CRAFT.value: live_cc,
        VesselType.MECHANIZED_TRAWLER.value: live_tr,
    }
    seed_entry.weather_data_mode = "LIVE"
    seed_entry.weather_timestamp = "2026-12-17T09:00:00Z"
    seed_entry.pfz_report = live_pfz
    seed_entry.pfz_data_mode = "LIVE_SATELLITE"
    seed_entry.satellite_timestamp = "2026-12-17T06:00:00Z"
    seed_entry.pfz_computed_at = old_pfz_time
    cache.set_entry(seed_entry)

    # Return FALLBACK_SNAPSHOT reports from both weather and PFZ functions
    async def fallback_weather(**kwargs):
        fb = cache.create_fallback_entry(harbour)
        return fb.weather_by_vessel[kwargs["vessel_type"].value]

    async def fallback_pfz(**kwargs):
        return mc.compute_pfz_zones_sync_fallback(harbour)

    monkeypatch.setattr(mc, "get_weather_marine_report", fallback_weather)
    monkeypatch.setattr(mc, "compute_pfz_zones", fallback_pfz)

    updated = await cache.warm_harbour(harbour, timeout=5.0)
    assert updated.weather_data_mode == "LIVE"
    assert updated.weather_by_vessel[VesselType.COUNTRY_CRAFT.value] is live_cc
    assert updated.weather_by_vessel[VesselType.MECHANIZED_TRAWLER.value] is live_tr
    assert updated.pfz_data_mode == "LIVE_SATELLITE"
    assert updated.pfz_report is live_pfz
    assert updated.pfz_computed_at == old_pfz_time


# ---------------------------------------------------------------------------
# 2. Global Semaphore(1), startup _refresh_inflight, 2h inactivity eviction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_background_warms_serialise_max_concurrency_one(monkeypatch):
    """Concurrent cold-harbour misses must serialize behind global Semaphore(1)."""
    cache = MarineDataCache()
    harbours = [
        _make_harbour("kochi", lat=9.93, lon=76.26),
        _make_harbour("chennai", lat=13.12, lon=80.29),
        _make_harbour("paradip", lat=20.26, lon=86.67),
        _make_harbour("veraval", lat=20.90, lon=70.37),
    ]
    tracker = {"active": 0, "max_active": 0, "warmed": []}

    async def tracked_warm(h, timeout=20.0):
        tracker["active"] += 1
        tracker["max_active"] = max(tracker["max_active"], tracker["active"])
        try:
            await asyncio.sleep(0.03)
            tracker["warmed"].append(h.id)
            return cache.create_fallback_entry(h)
        finally:
            tracker["active"] -= 1

    monkeypatch.setattr(cache, "warm_harbour", tracked_warm)

    # Fire 4 cold harbour requests simultaneously
    await asyncio.gather(*(cache.get_or_refresh_harbour(h) for h in harbours))
    # Allow background tasks to drain
    for _ in range(40):
        if len(tracker["warmed"]) == len(harbours):
            break
        await asyncio.sleep(0.02)

    assert len(tracker["warmed"]) == len(harbours)
    assert tracker["max_active"] == 1


@pytest.mark.asyncio
async def test_startup_vip_warm_registers_inflight_no_duplicate_rameswaram_warm(monkeypatch):
    """Incoming Rameswaram request during warm_vip_harbours must not start a duplicate warm."""
    cache = MarineDataCache()
    rameswaram = _make_harbour("rameswaram", lat=9.2881, lon=79.3129)
    monkeypatch.setattr(mc, "load_harbours_dict", lambda: {"rameswaram": rameswaram})

    warm_started = asyncio.Event()
    release_warm = asyncio.Event()
    warm_calls = {"count": 0}

    async def slow_vip_warm(h, timeout=12.0):
        warm_calls["count"] += 1
        warm_started.set()
        await release_warm.wait()
        return cache.create_fallback_entry(h)

    monkeypatch.setattr(cache, "warm_harbour", slow_vip_warm)

    vip_task = asyncio.create_task(cache.warm_vip_harbours())
    await warm_started.wait()
    assert "rameswaram" in cache._refresh_inflight

    # Concurrent user request while VIP warm is still in flight
    entry = await cache.get_or_refresh_harbour(rameswaram)
    assert entry is not None

    release_warm.set()
    await vip_task
    await asyncio.sleep(0.05)

    assert warm_calls["count"] == 1
    assert "rameswaram" not in cache._refresh_inflight


@pytest.mark.asyncio
async def test_evict_inactive_requested_harbours_after_two_hours():
    """Harbours inactive for >= 2h are evicted from _requested_harbour_ids."""
    cache = MarineDataCache()
    kochi = _make_harbour("kochi", lat=9.93, lon=76.26)
    chennai = _make_harbour("chennai", lat=13.12, lon=80.29)

    cache.set_entry(cache.create_fallback_entry(kochi))
    cache.set_entry(cache.create_fallback_entry(chennai))

    await cache.get_or_refresh_harbour(kochi)
    await cache.get_or_refresh_harbour(chennai)
    assert {"kochi", "chennai"}.issubset(cache._requested_harbour_ids)

    # Age kochi past 2 hours; keep chennai recent
    cache._requested_harbour_last_seen["kochi"] = datetime.now(timezone.utc) - timedelta(
        seconds=REQUESTED_HARBOUR_TTL_SECONDS + 10
    )
    evicted = cache.evict_inactive_requested_harbours()

    assert "kochi" in evicted
    assert "kochi" not in cache._requested_harbour_ids
    assert "chennai" in cache._requested_harbour_ids


# ---------------------------------------------------------------------------
# 3. Single-worker in-memory rate limiter & AI daily budget storage
# ---------------------------------------------------------------------------


def test_in_memory_limiter_selected_for_single_worker(monkeypatch, tmp_path):
    """When WEB_CONCURRENCY=1 (or unset) and REDIS_URL unset, MemoryStorage is selected."""
    db_file = tmp_path / "should_not_exist.db"
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("RATE_LIMIT_REDIS_URL", raising=False)
    monkeypatch.setenv("RATE_LIMIT_DB_PATH", str(db_file))

    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    lim_default = rate_limiter.create_rate_limiter()
    assert isinstance(lim_default._storage, MemoryStorage)
    assert not db_file.exists()

    monkeypatch.setenv("WEB_CONCURRENCY", "1")
    lim_single = rate_limiter.create_rate_limiter()
    assert isinstance(lim_single._storage, MemoryStorage)
    assert not db_file.exists()

    # Daily AI budget counter works purely in-memory
    assert lim_single._storage.incr("AI_DAILY_BUDGET:2026-12-17", expiry=172800) == 1
    assert lim_single._storage.get("AI_DAILY_BUDGET:2026-12-17") == 1

    # Multi-worker without Redis keeps SQLiteSharedStorage
    monkeypatch.setenv("WEB_CONCURRENCY", "2")
    lim_multi = rate_limiter.create_rate_limiter()
    assert isinstance(lim_multi._storage, rate_limiter.SQLiteSharedStorage)
    assert db_file.exists()


# ---------------------------------------------------------------------------
# 4. Map payload on synthesis timeout, AI_TIMEOUT_SECONDS wiring, Nugen cooldown & leakage guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_map_payload_and_trace_present_when_synthesis_times_out(monkeypatch):
    """When LLM synthesis times out, run_orchestrator still returns populated map_payload & trace."""
    harbour = _make_harbour("rameswaram", lat=9.2881, lon=79.3129)
    cache = MarineDataCache()
    cache.set_entry(cache.create_fallback_entry(harbour))
    monkeypatch.setattr(orchestrator, "marine_cache", cache)

    async def slow_nugen(*args, **kwargs):
        await asyncio.sleep(5.0)
        return "Should not finish"

    monkeypatch.setattr(orchestrator, "NUGEN_API_KEY", "test-nugen-key")
    monkeypatch.setattr(orchestrator, "NUGEN_MODEL_ID", "model_test")
    monkeypatch.setattr(orchestrator, "GEMINI_API_KEY", "")
    monkeypatch.setattr(orchestrator, "_call_nugen_synthesis", slow_nugen)
    monkeypatch.setattr(orchestrator, "SYNTHESIS_STAGE_BUDGET_SECONDS", 0.25)
    monkeypatch.setattr(orchestrator, "NUGEN_SYNTHESIS_BUDGET_SECONDS", 5.0)

    req = ChatRequest(
        message="Where is the nearest Potential Fishing Zone today?",
        harbour_id=HarbourID.RAMESWARAM,
        vessel_type=VesselType.COUNTRY_CRAFT,
    )
    res = await run_orchestrator(req)

    assert res.synthesis_mode == "template_fallback"
    assert len(res.recommendation) > 0
    assert res.map_payload["type"] == "FeatureCollection"
    entities = [f["properties"].get("entity") for f in res.map_payload["features"]]
    assert "harbour" in entities
    assert "pfz_zone" in entities
    assert any(t.agent_name == "SynthesisExplainabilityAgent" for t in res.agent_traces)


def test_orchestrator_wires_ai_timeout_seconds_from_config(monkeypatch):
    """GLOBAL_CHAT_DEADLINE_SECONDS tracks config.AI_TIMEOUT_SECONDS instead of hardcoded 45.0."""
    try:
        monkeypatch.setenv("AI_TIMEOUT_SECONDS", "32.5")
        importlib.reload(config)
        reloaded_orch = importlib.reload(orchestrator)
        assert reloaded_orch.GLOBAL_CHAT_DEADLINE_SECONDS == 32.5
    finally:
        monkeypatch.undo()
        importlib.reload(config)
        importlib.reload(orchestrator)


@pytest.mark.asyncio
async def test_nugen_cooldown_skips_second_call_after_failure(monkeypatch):
    """After a mocked Nugen failure (429 / 5xx / timeout), second call within 120s skips HTTP."""
    harbour = _make_harbour("rameswaram", lat=9.2881, lon=79.3129)
    state = OrchestratorState(
        query="Sea status off Rameswaram?",
        vessel_type=VesselType.COUNTRY_CRAFT,
        detected_language="en",
        harbour=harbour,
        safety_status=SafetyLevel.GREEN,
        sea_venture_safety_index=20,
        risk_verdict="LOW",
    )

    resp_429 = MagicMock(spec=httpx.Response)
    resp_429.status_code = 429
    resp_429.text = "Too Many Requests"

    mock_client = AsyncMock()
    mock_client.post = AsyncMock(return_value=resp_429)

    monkeypatch.setattr(orchestrator, "NUGEN_API_KEY", "mock-nugen-key")
    monkeypatch.setattr(orchestrator, "NUGEN_MODEL_ID", "mock-nugen-model")
    monkeypatch.setattr(orchestrator, "_get_nugen_client", lambda: mock_client)

    first = await orchestrator._call_nugen_synthesis(state, ["Evidence 1"])
    second = await orchestrator._call_nugen_synthesis(state, ["Evidence 1"])

    assert first is None
    assert second is None
    assert mock_client.post.call_count == 1
    assert orchestrator._NUGEN_COOLDOWN_UNTIL > 0.0


@pytest.mark.asyncio
async def test_nugen_leakage_scan_blocks_credential_and_prompt_markers(monkeypatch):
    """Nugen leakage scan rejects responses containing API keys or system prompt markers."""
    harbour = _make_harbour("rameswaram", lat=9.2881, lon=79.3129)
    state = OrchestratorState(
        query="Sea status?",
        vessel_type=VesselType.COUNTRY_CRAFT,
        detected_language="en",
        harbour=harbour,
        safety_status=SafetyLevel.GREEN,
        sea_venture_safety_index=20,
        risk_verdict="LOW",
    )

    leak_resp = MagicMock(spec=httpx.Response)
    leak_resp.status_code = 200
    leak_resp.json.return_value = {
        "choices": [{"message": {"content": "Here is OPERATIONAL GUIDELINES and sk-abcdefghijklmnopqrstuvwx"}}]
    }

    mock_client = AsyncMock()
    mock_client.post = AsyncMock(return_value=leak_resp)

    monkeypatch.setattr(orchestrator, "NUGEN_API_KEY", "mock-nugen-key")
    monkeypatch.setattr(orchestrator, "NUGEN_MODEL_ID", "mock-nugen-model")
    monkeypatch.setattr(orchestrator, "_get_nugen_client", lambda: mock_client)

    res = await orchestrator._call_nugen_synthesis(state, ["Evidence 1"])
    assert res is None
    assert state.synthesis_model is None

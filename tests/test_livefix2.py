"""Regression tests for Livefix 2 (4s attempt caps + lite reserve, index consistency, and evening time parsing).

All external calls (Open-Meteo, NOAA ERDDAP, Nugen, Gemini) are mocked; zero network requests are made.
"""

from __future__ import annotations

from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from starlette.testclient import TestClient

from backend import main as main_mod
from backend.agents import orchestrator
from backend.agents.orchestrator import (
    _IST_TZ,
    _build_synthesis_prompts,
    _parse_tomorrow_target_dt,
    _verdict_guard_ok,
    enforce_safety_circuit_breaker,
    plan_execution,
    synthesize_response,
)
from backend.agents.state import OrchestratorState
from backend.auth import create_session_token
from backend.rate_limiter import limiter
from backend.schemas.models import ChatRequest, HarbourID, SafetyLevel, VesselType
from backend.tools import marine_cache as mc
from backend.tools import weather_marine_tool as wmt
from backend.tools.geospatial_tool import check_geofence
from backend.tools.ocean_pfz_tool import load_harbours_dict
from backend.tools.weather_marine_tool import get_weather_marine_report

TEST_TOKEN = create_session_token(
    {"email": "livefix2.tester@nic.in", "name": "Livefix2 Tester", "sub": "livefix2_001"}
)
def _get_client() -> TestClient:
    return TestClient(
        main_mod.app,
        cookies={"orca_session": TEST_TOKEN},
        headers={"Authorization": f"Bearer {TEST_TOKEN}"},
    )


@pytest.fixture(autouse=True)
def _reset_state():
    main_mod._CHAT_CACHE.clear()
    main_mod._LAST_DASHBOARD_SUMMARIES.clear()
    limiter._storage.reset()
    orchestrator._NUGEN_COOLDOWN_UNTIL = 0.0
    orchestrator._GEMINI_MODEL_COOLDOWNS.clear()
    wmt._WEATHER_CACHE.clear()
    yield
    main_mod._CHAT_CACHE.clear()
    main_mod._LAST_DASHBOARD_SUMMARIES.clear()
    limiter._storage.reset()
    orchestrator._NUGEN_COOLDOWN_UNTIL = 0.0
    orchestrator._GEMINI_MODEL_COOLDOWNS.clear()
    wmt._WEATHER_CACHE.clear()


def _mock_response(status_code: int, json_body=None, text: str = "") -> MagicMock:
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    resp.text = text
    if json_body is not None:
        resp.json.return_value = json_body
    return resp


def _make_state(harbour_id: str = "kochi", query: str = "Is it safe today?") -> OrchestratorState:
    harbour = load_harbours_dict()[harbour_id]
    return OrchestratorState(
        query=query,
        vessel_type=VesselType.COUNTRY_CRAFT,
        detected_language="en",
        harbour_id=harbour.id,
        harbour=harbour,
        safety_status=SafetyLevel.GREEN,
        sea_venture_safety_index=44,
        risk_verdict="MODERATE",
    )


# ---------------------------------------------------------------------------
# 1. Attempt caps (4s Nugen, 4s Gemini primary, >=4s reserved for lite in 14s)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_attempt_caps_4s_nugen_4s_primary_reserves_at_least_4s_for_lite():
    """When Nugen (4s) and Gemini primary (4s) both time out, >=4s (6s) remains for lite and lite succeeds."""
    perf_now = [100.0]
    clock = [5000.0]
    nugen_timeouts = []
    gemini_attempts = []

    async def timeout_nugen_post(url, **kwargs):
        nugen_timeouts.append(kwargs.get("timeout"))
        perf_now[0] += kwargs["timeout"]
        raise httpx.ReadTimeout("Nugen read timeout")

    async def mock_gemini_post(url, **kwargs):
        gemini_attempts.append((url, kwargs.get("timeout")))
        if "gemini-3.6-flash" in url:
            perf_now[0] += kwargs["timeout"]
            raise httpx.ReadTimeout("Gemini primary read timeout")
        perf_now[0] += 0.8
        return _mock_response(
            200,
            json_body={
                "candidates": [
                    {"content": {"parts": [{"text": "MODERATE Risk conditions off Kochi; proceed with caution."}]}}
                ]
            },
        )

    nugen_client = AsyncMock()
    nugen_client.post = AsyncMock(side_effect=timeout_nugen_post)
    gemini_client = AsyncMock()
    gemini_client.post = AsyncMock(side_effect=mock_gemini_post)

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", "mock-nugen-key"), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", "mock-nugen-model"), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", "mock-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._get_nugen_client", return_value=nugen_client), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=gemini_client), \
         patch("backend.agents.orchestrator.time.perf_counter", side_effect=lambda: perf_now[0]), \
         patch("backend.agents.orchestrator.time.time", side_effect=lambda: clock[0]):
        state = _make_state("kochi")
        await synthesize_response(state)

    assert nugen_timeouts == [pytest.approx(4.0, abs=0.05)]
    assert len(gemini_attempts) == 2
    assert "gemini-3.6-flash" in gemini_attempts[0][0]
    assert gemini_attempts[0][1] == pytest.approx(4.0, abs=0.05)
    assert "gemini-3.5-flash-lite" in gemini_attempts[1][0]
    assert gemini_attempts[1][1] >= 4.0
    assert gemini_attempts[1][1] == pytest.approx(6.0, abs=0.1)

    assert state.models_attempted == ["mock-nugen-model", "gemini-3.6-flash", "gemini-3.5-flash-lite"]
    assert state.synthesis_mode == "gemini"
    assert state.synthesis_model == "gemini-3.5-flash-lite"

    # Cooldowns unchanged: Nugen 120s, Gemini per-model 300s
    assert orchestrator._NUGEN_COOLDOWN_UNTIL == pytest.approx(5120.0)
    assert orchestrator._GEMINI_MODEL_COOLDOWNS["gemini-3.6-flash"] == pytest.approx(5300.0)
    assert "gemini-3.5-flash-lite" not in orchestrator._GEMINI_MODEL_COOLDOWNS


@pytest.mark.asyncio
async def test_tight_10s_stage_budget_still_reserves_4s_for_lite():
    """Even under a tighter 10s synthesis budget, Nugen (4s) + primary (2s) reserves 4s for lite."""
    perf_now = [200.0]
    gemini_attempts = []

    async def timeout_nugen_post(url, **kwargs):
        perf_now[0] += kwargs["timeout"]
        raise httpx.ReadTimeout("Nugen read timeout")

    async def mock_gemini_post(url, **kwargs):
        gemini_attempts.append((url, kwargs.get("timeout")))
        if "gemini-3.6-flash" in url:
            perf_now[0] += kwargs["timeout"]
            return _mock_response(503, text="Service Unavailable")
        perf_now[0] += 1.0
        return _mock_response(
            200,
            json_body={"candidates": [{"content": {"parts": [{"text": "MODERATE Risk off Kochi via lite."}]}}]},
        )

    nugen_client = AsyncMock()
    nugen_client.post = AsyncMock(side_effect=timeout_nugen_post)
    gemini_client = AsyncMock()
    gemini_client.post = AsyncMock(side_effect=mock_gemini_post)

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", "mock-nugen-key"), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", "mock-nugen-model"), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", "mock-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._get_nugen_client", return_value=nugen_client), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=gemini_client), \
         patch("backend.agents.orchestrator.time.perf_counter", side_effect=lambda: perf_now[0]):
        state = _make_state("kochi")
        await synthesize_response(state, max_budget=10.0)

    assert state.models_attempted == ["mock-nugen-model", "gemini-3.6-flash", "gemini-3.5-flash-lite"]
    assert state.synthesis_model == "gemini-3.5-flash-lite"
    assert gemini_attempts[0][1] == pytest.approx(2.0, abs=0.05)
    assert gemini_attempts[1][1] >= 4.0


# ---------------------------------------------------------------------------
# 2. Current index consistency & ALL CLEAR guard & Frontend breaker sync
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_kochi_and_rameswaram_current_index_consistent_across_dashboard_and_chat(monkeypatch):
    """Dashboard summary index equals chat current harbour index (including geofence floor)."""
    harbours = load_harbours_dict()
    kochi = harbours["kochi"]
    rameswaram = harbours["rameswaram"]

    async def _mock_no_refresh(harbour, max_refresh_timeout=12.0):
        return mc.marine_cache.get_entry(harbour.id) or mc.marine_cache.create_fallback_entry(harbour)

    monkeypatch.setattr(mc.marine_cache, "get_or_refresh_harbour", _mock_no_refresh)
    monkeypatch.setattr(orchestrator, "NUGEN_API_KEY", "")
    monkeypatch.setattr(orchestrator, "GEMINI_API_KEY", "")

    # 1. Kochi: current cache is 44 MODERATE GREEN, tomorrow evening forecast is 45 MODERATE GREEN
    #    (Chosen metrics: wave 0.9m, wind 21.0 km/h -> deterministic score 44)
    kochi_now_metrics = {
        "wave_height_m": 0.9,
        "wind_speed_kmh": 21.0,
        "wind_gusts_kmh": 27.0,
        "wave_direction_deg": 210.0,
        "wave_period_s": 6.5,
        "swell_wave_height_m": 0.6,
        "swell_wave_period_s": 7.5,
        "ocean_current_velocity_ms": 0.3,
        "cape_j_kg": 420.0,
        "weather_code": 1,
        "temperature_2m_c": 28.5,
        "source": "Mocked Live Open-Meteo",
        "is_fallback": False,
        "data_mode": "LIVE",
    }
    kochi_tomorrow_metrics = dict(kochi_now_metrics, wave_height_m=0.95, cape_j_kg=430.0)

    kochi_now_cc = await get_weather_marine_report(
        kochi.lat, kochi.lon, kochi.id, kochi.name, VesselType.COUNTRY_CRAFT, mock_metrics=kochi_now_metrics
    )
    kochi_entry = mc.marine_cache.create_fallback_entry(kochi)
    kochi_entry.weather_by_vessel[VesselType.COUNTRY_CRAFT.value] = kochi_now_cc
    kochi_entry.weather_data_mode = "LIVE"
    monkeypatch.setitem(mc.marine_cache._entries, "kochi", kochi_entry)

    async def _mock_future_kochi(
        lat, lon, harbour_id="kochi", harbour_name="Kochi",
        vessel_type=VesselType.COUNTRY_CRAFT, mock_metrics=None, target_dt=None, client=None,
    ):
        assert target_dt is not None
        return await get_weather_marine_report(
            lat, lon, harbour_id, harbour_name, vessel_type, mock_metrics=kochi_tomorrow_metrics
        )

    monkeypatch.setattr(orchestrator, "get_weather_marine_report", _mock_future_kochi)

    test_client = _get_client()
    dash_kochi = test_client.get("/api/v1/dashboard-summary?harbour_id=kochi&vessel_type=country_craft").json()
    chat_kochi_now = test_client.post(
        "/api/v1/chat",
        json={"message": "What are the sea conditions off Kochi right now?", "harbour_id": "kochi", "vessel_type": "country_craft"},
    ).json()
    assert dash_kochi["weather"]["sea_venture_safety_index"] == chat_kochi_now["sea_venture_safety_index"]

    main_mod._CHAT_CACHE.clear()
    chat_kochi_tmrw = test_client.post(
        "/api/v1/chat",
        json={"message": "Is it safe to venture off Kochi tomorrow evening?", "harbour_id": "kochi", "vessel_type": "country_craft"},
    ).json()
    dash_idx = dash_kochi["weather"]["sea_venture_safety_index"]
    assert chat_kochi_tmrw["sea_venture_safety_index"] != dash_idx
    assert f"current harbour index: {dash_idx}/100" in chat_kochi_tmrw["recommendation"]

    # 2. Rameswaram: raw weather < 35 (e.g. 20), geofence WARNING escalates dashboard to 35.
    #    Tomorrow forecast at 42 must report "(current harbour index: 35/100)", NEVER raw 20.
    calm_metrics = {
        "wave_height_m": 0.4,
        "wind_speed_kmh": 7.0,
        "wind_gusts_kmh": 10.0,
        "wave_direction_deg": 180.0,
        "wave_period_s": 5.5,
        "swell_wave_height_m": 0.3,
        "swell_wave_period_s": 4.0,
        "ocean_current_velocity_ms": 0.2,
        "cape_j_kg": 100.0,
        "weather_code": 1,
        "temperature_2m_c": 27.5,
        "source": "Mocked Calm Open-Meteo",
        "is_fallback": False,
        "data_mode": "LIVE",
    }
    ram_now_cc = await get_weather_marine_report(
        rameswaram.lat, rameswaram.lon, rameswaram.id, rameswaram.name, VesselType.COUNTRY_CRAFT, mock_metrics=calm_metrics
    )
    assert ram_now_cc.sea_venture_safety_index < 35
    ram_entry = mc.marine_cache.create_fallback_entry(rameswaram)
    ram_entry.weather_by_vessel[VesselType.COUNTRY_CRAFT.value] = ram_now_cc
    ram_entry.weather_data_mode = "LIVE"
    monkeypatch.setitem(mc.marine_cache._entries, "rameswaram", ram_entry)

    async def _mock_future_ram(
        lat, lon, harbour_id="rameswaram", harbour_name="Rameswaram",
        vessel_type=VesselType.COUNTRY_CRAFT, mock_metrics=None, target_dt=None, client=None,
    ):
        return await get_weather_marine_report(
            lat, lon, harbour_id, harbour_name, vessel_type, mock_metrics=kochi_now_metrics
        )

    monkeypatch.setattr(orchestrator, "get_weather_marine_report", _mock_future_ram)
    dash_ram = test_client.get("/api/v1/dashboard-summary?harbour_id=rameswaram&vessel_type=country_craft").json()
    assert dash_ram["weather"]["sea_venture_safety_index"] == 35

    main_mod._CHAT_CACHE.clear()
    chat_ram_tmrw = test_client.post(
        "/api/v1/chat",
        json={"message": "Is it safe to venture off Rameswaram tomorrow evening?", "harbour_id": "rameswaram", "vessel_type": "country_craft"},
    ).json()
    assert "(current harbour index: 35/100)" in chat_ram_tmrw["recommendation"]
    assert f"({ram_now_cc.sea_venture_safety_index}/100)" not in chat_ram_tmrw["recommendation"]


@pytest.mark.asyncio
async def test_all_clear_only_when_green_and_moderate_or_lower(monkeypatch):
    """ALL CLEAR is emitted ONLY when safety_status == GREEN and index <= 50 (MODERATE or LOW)."""
    monkeypatch.setattr(orchestrator, "NUGEN_API_KEY", "")
    monkeypatch.setattr(orchestrator, "GEMINI_API_KEY", "")
    kochi = load_harbours_dict()["kochi"]

    # 1. GREEN + MODERATE (45) -> ALL CLEAR allowed
    st_green_mod = OrchestratorState(
        query="Is it safe at Kochi?",
        harbour=kochi,
        vessel_type=VesselType.COUNTRY_CRAFT,
        safety_status=SafetyLevel.GREEN,
        sea_venture_safety_index=45,
        risk_verdict="MODERATE",
    )
    await synthesize_response(st_green_mod)
    assert "ALL CLEAR" in st_green_mod.recommendation

    # 2. AMBER + MODERATE (35) -> MARITIME CAUTION, no ALL CLEAR
    st_amber_mod = OrchestratorState(
        query="Is it safe at Kochi?",
        harbour=kochi,
        vessel_type=VesselType.COUNTRY_CRAFT,
        safety_status=SafetyLevel.AMBER,
        sea_venture_safety_index=35,
        risk_verdict="MODERATE",
    )
    await synthesize_response(st_amber_mod)
    assert "ALL CLEAR" not in st_amber_mod.recommendation
    assert "MARITIME CAUTION" in st_amber_mod.recommendation

    # 3. HIGH (55) even if initial state was GREEN -> circuit breaker locks AMBER/HIGH, no ALL CLEAR
    st_high = OrchestratorState(
        query="Is it safe at Kochi?",
        harbour=kochi,
        vessel_type=VesselType.COUNTRY_CRAFT,
        weather_report=mc.marine_cache.create_fallback_entry(kochi).weather_by_vessel[VesselType.COUNTRY_CRAFT.value],
        geofence_assessment=check_geofence(kochi.lon, kochi.lat, is_harbour_mooring=True),
    )
    enforce_safety_circuit_breaker(st_high)
    await synthesize_response(st_high)
    assert st_high.safety_status == SafetyLevel.AMBER
    assert st_high.risk_verdict == "HIGH"
    assert "ALL CLEAR" not in st_high.recommendation

    # 4. Verdict guard rejects LLM text containing ALL CLEAR when status is AMBER/RED_ALERT or HIGH/EXTREME
    assert _verdict_guard_ok("ALL CLEAR: Safe to sail. HIGH Risk.", "HIGH", SafetyLevel.AMBER) is False
    assert _verdict_guard_ok("ALL CLEAR: Safe to sail. EXTREME Risk.", "EXTREME", SafetyLevel.RED_ALERT) is False
    assert _verdict_guard_ok("ALL CLEAR: Favorable sea state. MODERATE Risk.", "MODERATE", SafetyLevel.GREEN) is True


def test_frontend_header_breaker_derives_from_gauge_and_preserves_status_on_tomorrow_chat():
    """Verify frontend App.jsx binds header breaker to gaugeSafetyStatus and guards tomorrow chat updates."""
    app_jsx = (Path(__file__).resolve().parent.parent / "frontend" / "src" / "App.jsx").read_text(encoding="utf-8")
    assert "const gaugeSafetyStatus = liveWeather?.safety_status || safetyStatus;" in app_jsx
    assert "Breaker: {gaugeSafetyStatus.replace('_', ' ')}" in app_jsx
    assert "if (!isTomorrowChat)" in app_jsx
    assert "fallbackRetryTimerRef" in app_jsx


# ---------------------------------------------------------------------------
# 3. Time parsing: tomorrow evening -> 18:00 IST, morning -> 06:00 IST, daily honesty
# ---------------------------------------------------------------------------


def test_time_parsing_evening_morning_and_multilingual():
    """tomorrow evening maps to tomorrow 18:00 IST; tomorrow morning / bare tomorrow maps to 06:00 IST."""
    ref_utc = datetime(2026, 12, 17, 11, 20, tzinfo=timezone.utc)  # 16:50 IST on Dec 17

    eve_dt = _parse_tomorrow_target_dt("is it safe for a small boat off kochi tomorrow evening?", now_utc=ref_utc)
    assert eve_dt is not None
    eve_ist = eve_dt.astimezone(_IST_TZ)
    assert eve_ist.date().isoformat() == "2026-12-18"
    assert (eve_ist.hour, eve_ist.minute) == (18, 0)
    assert (eve_dt.hour, eve_dt.minute) == (12, 30)

    morn_dt = _parse_tomorrow_target_dt("is it safe tomorrow morning?", now_utc=ref_utc)
    assert morn_dt is not None
    morn_ist = morn_dt.astimezone(_IST_TZ)
    assert morn_ist.date().isoformat() == "2026-12-18"
    assert (morn_ist.hour, morn_ist.minute) == (6, 0)
    assert (morn_dt.hour, morn_dt.minute) == (0, 30)

    bare_dt = _parse_tomorrow_target_dt("can we fish tomorrow?", now_utc=ref_utc)
    assert bare_dt == morn_dt

    # Multilingual evening keywords -> 18:00 IST
    for q in ("நாளை மாலை கடலுக்கு செல்லலாமா?", "നാളെ വൈകുന്നേരം സുരക്ഷിതമാണോ?", "कल शाम समुद्र सुरक्षित है?"):
        dt = _parse_tomorrow_target_dt(q.lower(), now_utc=ref_utc)
        assert dt is not None
        assert dt.astimezone(_IST_TZ).hour == 18

    # plan_execution populates state.target_dt at 18:00 IST for tomorrow evening
    state = OrchestratorState(query="Is it safe off Kochi tomorrow evening?")
    plan_execution(
        ChatRequest(message="Is it safe off Kochi tomorrow evening?", harbour_id=HarbourID.KOCHI),
        state,
    )
    assert state.target_dt is not None
    assert state.target_dt.astimezone(_IST_TZ).hour == 18


@pytest.mark.asyncio
async def test_tomorrow_evening_chat_selects_1800_ist_and_labels_correctly(monkeypatch):
    """End-to-end mocked Open-Meteo hourly response selects 18:00 IST (12:30 UTC) and labels 18:00 IST."""
    kochi = load_harbours_dict()["kochi"]
    kochi_entry = mc.marine_cache.create_fallback_entry(kochi)
    # Seed current cache index = 55 (fallback) or 44 (live)
    monkeypatch.setitem(mc.marine_cache._entries, "kochi", kochi_entry)
    monkeypatch.setattr(orchestrator, "NUGEN_API_KEY", "")
    monkeypatch.setattr(orchestrator, "GEMINI_API_KEY", "")

    now_utc = datetime.now(timezone.utc)
    tomorrow_1800_ist = datetime.combine(
        (now_utc.astimezone(_IST_TZ) + timedelta(days=1)).date(),
        dt_time(18, 0),
        tzinfo=_IST_TZ,
    ).astimezone(timezone.utc)
    # Build 48 hourly UTC slots starting from today 00:00 UTC so tomorrow 12:30 UTC is covered
    base_utc = datetime.combine(now_utc.date(), dt_time(0, 0), tzinfo=timezone.utc)
    times = [(base_utc + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M") for h in range(48)]
    # Make morning (00:00/01:00 UTC tomorrow = 05:30/06:30 IST) rough (RED_ALERT) and evening (12:00/13:00 UTC = 17:30/18:30 IST) calm!
    wave_heights = [2.2] * 48
    wind_speeds = [38.0] * 48
    wind_gusts = [48.0] * 48
    for idx, t_str in enumerate(times):
        t_dt = datetime.fromisoformat(t_str).replace(tzinfo=timezone.utc)
        if abs((t_dt - tomorrow_1800_ist).total_seconds()) <= 3600:
            wave_heights[idx] = 0.7
            wind_speeds[idx] = 12.0
            wind_gusts[idx] = 16.0

    async def mock_open_meteo_get(url, params=None, **kwargs):
        if "marine-api" in url:
            return _mock_response(
                200,
                json_body={
                    "hourly": {
                        "time": times,
                        "wave_height": wave_heights,
                        "wave_direction": [200.0] * 48,
                        "wave_period": [6.0] * 48,
                        "swell_wave_height": [0.5] * 48,
                        "swell_wave_period": [6.5] * 48,
                        "ocean_current_velocity": [0.25] * 48,
                    }
                },
            )
        return _mock_response(
            200,
            json_body={
                "hourly": {
                    "time": times,
                    "temperature_2m": [28.0] * 48,
                    "wind_speed_10m": wind_speeds,
                    "wind_gusts_10m": wind_gusts,
                    "cape": [200.0] * 48,
                    "weather_code": [1] * 48,
                }
            },
        )

    mock_http_client = AsyncMock()
    mock_http_client.get = AsyncMock(side_effect=mock_open_meteo_get)
    mock_http_client.aclose = AsyncMock()

    with patch("backend.tools.weather_marine_tool.httpx.AsyncClient", return_value=mock_http_client):
        resp = _get_client().post(
            "/api/v1/chat",
            json={
                "message": "Is it safe to venture into the sea off Kochi tomorrow evening?",
                "harbour_id": "kochi",
                "vessel_type": "country_craft",
            },
        )

    assert resp.status_code == 200
    data = resp.json()
    # Selected evening 18:00 IST calm slot (NOT rough 06:00 IST morning slot)
    assert data["safety_status"] == "GREEN"
    assert "ALL CLEAR" in data["recommendation"]
    assert "Tomorrow 18:00 IST Forecast Safety Index" in data["recommendation"]
    assert "tomorrow evening (18:00 IST)" in data["recommendation"]
    assert "06:00 IST" not in data["recommendation"]
    assert any("Tomorrow 18:00 IST Forecast" in e for e in data["evidence_and_reasoning"])


@pytest.mark.asyncio
async def test_tomorrow_evening_daily_or_fallback_granularity_honest_labelling(monkeypatch):
    """When forecast data is fallback baseline or bounded/daily, answer labels the limitation honestly."""
    kochi = load_harbours_dict()["kochi"]
    kochi_entry = mc.marine_cache.create_fallback_entry(kochi)
    monkeypatch.setitem(mc.marine_cache._entries, "kochi", kochi_entry)
    monkeypatch.setattr(orchestrator, "NUGEN_API_KEY", "")
    monkeypatch.setattr(orchestrator, "GEMINI_API_KEY", "")

    # Case A: Live Open-Meteo fails -> fallback baseline only -> honest baseline/daily caveat
    async def _raise_weather(*args, **kwargs):
        raise httpx.ConnectTimeout("Offline")

    test_client = _get_client()
    with patch("backend.tools.weather_marine_tool.fetch_live_marine_and_weather", side_effect=_raise_weather):
        resp_fb = test_client.post(
            "/api/v1/chat",
            json={
                "message": "Is it safe off Kochi tomorrow evening?",
                "harbour_id": "kochi",
                "vessel_type": "country_craft",
            },
        )
    assert resp_fb.status_code == 200
    data_fb = resp_fb.json()
    assert "Tomorrow 18:00 IST" in data_fb["recommendation"]
    assert "daily/regional offline climatological baseline only" in data_fb["recommendation"]
    assert "06:00 IST" not in data_fb["recommendation"]

    # Case B: Forecast feed stops > 2h before requested 18:00 IST (e.g. daily/bounded range)
    main_mod._CHAT_CACHE.clear()
    now_utc = datetime.now(timezone.utc)
    tomorrow_1800_ist = datetime.combine(
        (now_utc.astimezone(_IST_TZ) + timedelta(days=1)).date(),
        dt_time(18, 0),
        tzinfo=_IST_TZ,
    ).astimezone(timezone.utc)
    bounded_utc = tomorrow_1800_ist - timedelta(hours=8)

    async def _bounded_report(
        lat, lon, harbour_id="kochi", harbour_name="Kochi",
        vessel_type=VesselType.COUNTRY_CRAFT, mock_metrics=None, target_dt=None, client=None,
    ):
        report = await get_weather_marine_report(
            lat,
            lon,
            harbour_id,
            harbour_name,
            vessel_type,
            mock_metrics={
                "wave_height_m": 0.8,
                "wind_speed_kmh": 14.0,
                "wind_gusts_kmh": 18.0,
                "wave_direction_deg": 200.0,
                "wave_period_s": 6.0,
                "swell_wave_height_m": 0.5,
                "swell_wave_period_s": 6.5,
                "ocean_current_velocity_ms": 0.25,
                "cape_j_kg": 200.0,
                "weather_code": 1,
                "temperature_2m_c": 28.0,
                "timestamp_utc": bounded_utc.isoformat(),
                "source": "Live Open-Meteo Daily Bounded",
                "is_fallback": False,
                "data_mode": "LIVE",
            },
        )
        return report

    monkeypatch.setattr(orchestrator, "get_weather_marine_report", _bounded_report)
    resp_daily = test_client.post(
        "/api/v1/chat",
        json={
            "message": "Is it safe off Kochi tomorrow evening?",
            "harbour_id": "kochi",
            "vessel_type": "country_craft",
        },
    )
    assert resp_daily.status_code == 200
    data_daily = resp_daily.json()
    assert "daily/bounded granularity" in data_daily["recommendation"]
    assert any("Forecast Granularity Note:" in e for e in data_daily["evidence_and_reasoning"])

    # Prompt also carries the horizon and granularity note
    state = OrchestratorState(
        query="Is it safe off Kochi tomorrow evening?",
        harbour=kochi,
        vessel_type=VesselType.COUNTRY_CRAFT,
        target_dt=tomorrow_1800_ist,
        weather_report=await _bounded_report(kochi.lat, kochi.lon),
    )
    enforce_safety_circuit_breaker(state)
    await synthesize_response(state)
    _, user_prompt = _build_synthesis_prompts(state, state.evidence_and_reasoning)
    assert "Tomorrow 18:00 IST" in user_prompt
    assert "Forecast Granularity Note:" in user_prompt

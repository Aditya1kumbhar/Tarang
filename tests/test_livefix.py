"""Regression tests for live production defects (Malvan evidence leak, verdict guard, index consistency & tomorrow labelling).

All external calls (Open-Meteo, NOAA ERDDAP, Nugen, Gemini) are mocked; zero network requests are made.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from starlette.testclient import TestClient

from backend import main as main_mod
from backend.agents import orchestrator
from backend.agents.orchestrator import (
    _build_synthesis_prompts,
    _verdict_guard_ok,
    enforce_safety_circuit_breaker,
    synthesize_response,
)
from backend.agents.state import OrchestratorState
from backend.auth import create_session_token
from backend.main import _CHAT_CACHE, _LAST_DASHBOARD_SUMMARIES, app
from backend.rate_limiter import limiter
from backend.schemas.models import HarbourInfo, SafetyLevel, VesselType
from backend.tools import marine_cache as mc
from backend.tools.geospatial_tool import check_geofence
from backend.tools.ocean_pfz_tool import load_harbours_dict
from backend.tools.weather_marine_tool import get_weather_marine_report

TEST_TOKEN = create_session_token(
    {"email": "livefix.tester@nic.in", "name": "Livefix Tester", "sub": "livefix_001"}
)
client = TestClient(
    app,
    cookies={"orca_session": TEST_TOKEN},
    headers={"Authorization": f"Bearer {TEST_TOKEN}"},
)


@pytest.fixture(autouse=True)
def _reset_state():
    _CHAT_CACHE.clear()
    _LAST_DASHBOARD_SUMMARIES.clear()
    limiter._storage.reset()
    orchestrator._NUGEN_COOLDOWN_UNTIL = 0.0
    orchestrator._GEMINI_MODEL_COOLDOWNS.clear()
    yield
    _CHAT_CACHE.clear()
    _LAST_DASHBOARD_SUMMARIES.clear()
    limiter._storage.reset()
    orchestrator._NUGEN_COOLDOWN_UNTIL = 0.0
    orchestrator._GEMINI_MODEL_COOLDOWNS.clear()


@pytest.mark.asyncio
async def test_malvan_mooring_evidence_and_prompt_no_violation_wording(monkeypatch):
    """Malvan mooring evaluation must state sanctuary adjacent / mooring exempt / caution, never violation."""
    malvan = load_harbours_dict()["malvan"]
    fb_entry = mc.marine_cache.create_fallback_entry(malvan)
    monkeypatch.setitem(mc.marine_cache._entries, "malvan", fb_entry)
    monkeypatch.setattr(orchestrator, "NUGEN_API_KEY", "")
    monkeypatch.setattr(orchestrator, "GEMINI_API_KEY", "")

    resp = client.post(
        "/api/v1/chat",
        json={
            "message": "What are the sea conditions at Malvan harbour today?",
            "harbour_id": "malvan",
            "vessel_type": "country_craft",
        },
    )
    assert resp.status_code == 200
    data = resp.json()

    assert data["safety_status"] == "AMBER"
    assert "CRITICAL MARITIME SAFETY OVERRIDE" not in (data["safety_override_banner"] or "")
    assert "DO NOT VENTURE" not in data["recommendation"].upper()

    geo_evidence = [e for e in data["evidence_and_reasoning"] if "Geospatial Boundary Status" in e]
    assert len(geo_evidence) == 1
    ev_lower = geo_evidence[0].lower()
    assert "sanctuary adjacent" in ev_lower
    assert "mooring exempt" in ev_lower
    assert "caution" in ev_lower
    assert "violation" not in ev_lower
    assert "0.00 nm" not in ev_lower

    geo_ledger = [e for e in data["evidence_ledger"] if "Geofence" in e["parameter_name"]]
    assert len(geo_ledger) == 1
    note_lower = (geo_ledger[0]["anomaly_note"] or "").lower()
    assert "sanctuary-adjacent" in note_lower
    assert "mooring-exempt" in note_lower
    assert "violation" not in note_lower

    # Verify synthesis prompt built from the same state has no violation or 0.00 NM leak
    geo = check_geofence(malvan.lon, malvan.lat, malvan.lon, malvan.lat, is_harbour_mooring=True)
    state = OrchestratorState(
        query="Is it safe at Malvan jetty today?",
        harbour=malvan,
        vessel_type=VesselType.COUNTRY_CRAFT,
        weather_report=fb_entry.weather_by_vessel[VesselType.COUNTRY_CRAFT.value],
        geofence_assessment=geo,
    )
    enforce_safety_circuit_breaker(state)
    await synthesize_response(state)
    sys_inst, user_prompt = _build_synthesis_prompts(state, state.evidence_and_reasoning)
    assert "Safety Status: CAUTION" in user_prompt
    assert "RED_ALERT" in sys_inst
    assert "violation" not in user_prompt.lower()
    assert "0.00 nm" not in user_prompt.lower()
    assert "sanctuary adjacent" in user_prompt.lower()
    assert "mooring exempt" in user_prompt.lower()


def test_offshore_mpa_target_still_violation_and_red_alert(monkeypatch):
    """Offshore target inside Malvan Marine Sanctuary must still produce violation evidence and RED_ALERT."""
    malvan = load_harbours_dict()["malvan"]
    fb_entry = mc.marine_cache.create_fallback_entry(malvan)
    monkeypatch.setitem(mc.marine_cache._entries, "malvan", fb_entry)
    monkeypatch.setattr(orchestrator, "NUGEN_API_KEY", "")
    monkeypatch.setattr(orchestrator, "GEMINI_API_KEY", "")

    offshore_geo = check_geofence(73.4600, 16.0500, is_harbour_mooring=False)
    assert offshore_geo.is_violation is True
    assert offshore_geo.alert_level == "CRITICAL"

    resp = client.post(
        "/api/v1/chat",
        json={
            "message": "Can we drop nets inside the Malvan Marine Sanctuary today?",
            "harbour_id": "malvan",
            "vessel_type": "country_craft",
        },
    )
    assert resp.status_code == 200
    data = resp.json()

    assert data["safety_status"] == "RED_ALERT"
    assert data["risk_verdict"] == "EXTREME"
    assert data["sea_venture_safety_index"] >= 92
    assert "CRITICAL MARITIME SAFETY OVERRIDE" in (data["safety_override_banner"] or "")
    assert "DO NOT VENTURE" in data["recommendation"]

    geo_evidence = [e for e in data["evidence_and_reasoning"] if "Geospatial Boundary Status" in e]
    assert len(geo_evidence) == 1
    assert "VIOLATION" in geo_evidence[0]


@pytest.mark.asyncio
async def test_verdict_guard_rejects_do_not_venture_under_amber_and_preserves_marine_terms():
    """Guard rejects DO NOT VENTURE / CRITICAL directive under AMBER/GREEN, allows RED_ALERT, spares marine terms."""
    assert _verdict_guard_ok(
        "CRITICAL MARITIME DIRECTIVE: DO NOT VENTURE out from Malvan Marine Sanctuary.",
        "HIGH",
        SafetyLevel.AMBER,
    ) is False
    assert _verdict_guard_ok(
        "DO NOT VENTURE into the sea today.",
        "MODERATE",
        SafetyLevel.AMBER,
    ) is False
    assert _verdict_guard_ok(
        "CRITICAL DIRECTIVE: Remain ashore due to boundary.",
        "LOW",
        SafetyLevel.GREEN,
    ) is False
    assert _verdict_guard_ok(
        "CRITICAL MARITIME DIRECTIVE: DO NOT VENTURE out; EXTREME Risk conditions.",
        "EXTREME",
        SafetyLevel.RED_ALERT,
    ) is True

    # False-positive care for marine terms
    assert _verdict_guard_ok(
        "Critical habitat for green turtles and red snapper; avoid red tide zones. HIGH Risk caution.",
        "HIGH",
        SafetyLevel.AMBER,
    ) is True
    assert _verdict_guard_ok(
        "Amberjack schools and green algae are common near offshore reefs (MODERATE Risk).",
        "MODERATE",
        SafetyLevel.AMBER,
    ) is True

    # End-to-end: Gemini emitting DO NOT VENTURE under AMBER is rejected and falls back to template
    malvan = load_harbours_dict()["malvan"]
    fb_entry = mc.marine_cache.create_fallback_entry(malvan)
    geo = check_geofence(malvan.lon, malvan.lat, malvan.lon, malvan.lat, is_harbour_mooring=True)
    state = OrchestratorState(
        query="Is it safe at Malvan today?",
        harbour=malvan,
        vessel_type=VesselType.COUNTRY_CRAFT,
        weather_report=fb_entry.weather_by_vessel[VesselType.COUNTRY_CRAFT.value],
        geofence_assessment=geo,
    )
    enforce_safety_circuit_breaker(state)
    assert state.safety_status == SafetyLevel.AMBER

    bad_resp = MagicMock(spec=httpx.Response)
    bad_resp.status_code = 200
    bad_resp.json.return_value = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {
                            "text": "CRITICAL MARITIME DIRECTIVE: DO NOT VENTURE out from Malvan due to 0.00 NM sanctuary violation."
                        }
                    ]
                }
            }
        ]
    }
    mock_client = AsyncMock()
    mock_client.post = AsyncMock(return_value=bad_resp)

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", ""), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", ""), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", "mock-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.5-flash-lite"), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=mock_client):
        await synthesize_response(state)

    assert state.synthesis_mode == "template_fallback"
    assert state.synthesis_model is None
    assert "DO NOT VENTURE" not in state.recommendation.upper()
    assert "MARITIME CAUTION" in state.recommendation


@pytest.mark.asyncio
async def test_dashboard_and_chat_index_consistency_same_cached_entry(monkeypatch):
    """Dashboard summary, district board, and same-day chat return identical safety index & status."""
    rameswaram = load_harbours_dict()["rameswaram"]

    async def _make_entry(wave_h: float, wind_spd: float, swell_p: float, cape: float):
        metrics = {
            "wave_height_m": wave_h,
            "wind_speed_kmh": wind_spd,
            "wind_gusts_kmh": round(wind_spd * 1.25, 1),
            "wave_direction_deg": 180.0,
            "wave_period_s": 6.5,
            "swell_wave_height_m": round(wave_h * 0.7, 2),
            "swell_wave_period_s": swell_p,
            "ocean_current_velocity_ms": 0.3,
            "cape_j_kg": cape,
            "weather_code": 1,
            "temperature_2m_c": 28.0,
            "source": "Mocked Live Open-Meteo",
            "is_fallback": False,
            "data_mode": "LIVE",
        }
        cc = await get_weather_marine_report(
            rameswaram.lat,
            rameswaram.lon,
            rameswaram.id,
            rameswaram.name,
            VesselType.COUNTRY_CRAFT,
            mock_metrics=metrics,
        )
        tr = await get_weather_marine_report(
            rameswaram.lat,
            rameswaram.lon,
            rameswaram.id,
            rameswaram.name,
            VesselType.MECHANIZED_TRAWLER,
            mock_metrics=metrics,
        )
        entry = mc.marine_cache.create_fallback_entry(rameswaram)
        entry.weather_by_vessel = {
            VesselType.COUNTRY_CRAFT.value: cc,
            VesselType.MECHANIZED_TRAWLER.value: tr,
        }
        entry.weather_data_mode = "LIVE"
        return entry

    # Case 1: Calm weather (<35) + Rameswaram MPA proximity WARNING -> both escalate to 35 MODERATE AMBER
    calm_entry = await _make_entry(wave_h=0.5, wind_spd=8.0, swell_p=4.0, cape=100.0)
    assert calm_entry.weather_by_vessel[VesselType.COUNTRY_CRAFT.value].sea_venture_safety_index < 35
    monkeypatch.setitem(mc.marine_cache._entries, "rameswaram", calm_entry)

    async def _no_bg_refresh(harbour, max_refresh_timeout=12.0):
        return mc.marine_cache.get_entry(harbour.id) or mc.marine_cache.create_fallback_entry(harbour)

    monkeypatch.setattr(mc.marine_cache, "get_or_refresh_harbour", _no_bg_refresh)
    monkeypatch.setattr(orchestrator, "NUGEN_API_KEY", "")
    monkeypatch.setattr(orchestrator, "GEMINI_API_KEY", "")

    dash_calm = client.get("/api/v1/dashboard-summary?harbour_id=rameswaram&vessel_type=country_craft").json()
    board_calm = client.get("/api/v1/district-board?vessel_type=country_craft").json()
    ram_board = next(h for h in board_calm["harbours"] if h["harbour_id"] == "rameswaram")
    chat_calm = client.post(
        "/api/v1/chat",
        json={
            "message": "What are the sea conditions near Rameswaram today?",
            "harbour_id": "rameswaram",
            "vessel_type": "country_craft",
        },
    ).json()

    assert dash_calm["weather"]["sea_venture_safety_index"] == 35
    assert chat_calm["sea_venture_safety_index"] == 35
    assert ram_board["safety_index"] == 35
    assert dash_calm["weather"]["safety_status"] == chat_calm["safety_status"] == "AMBER"
    assert dash_calm["weather"]["risk_verdict"] == chat_calm["risk_verdict"] == "MODERATE"
    # Cached entry itself must remain unmutated
    assert calm_entry.weather_by_vessel[VesselType.COUNTRY_CRAFT.value].sea_venture_safety_index < 35

    # Case 2: 46 MODERATE weather + Rameswaram WARNING -> both report 46 MODERATE AMBER
    mod_entry = await _make_entry(wave_h=1.05, wind_spd=16.5, swell_p=7.2, cape=310.0)
    mod_idx = mod_entry.weather_by_vessel[VesselType.COUNTRY_CRAFT.value].sea_venture_safety_index
    assert 36 <= mod_idx <= 50
    monkeypatch.setitem(mc.marine_cache._entries, "rameswaram", mod_entry)
    _CHAT_CACHE.clear()

    dash_mod = client.get("/api/v1/dashboard-summary?harbour_id=rameswaram&vessel_type=country_craft").json()
    chat_mod = client.post(
        "/api/v1/chat",
        json={
            "message": "What are the sea conditions near Rameswaram right now?",
            "harbour_id": "rameswaram",
            "vessel_type": "country_craft",
        },
    ).json()
    assert dash_mod["weather"]["sea_venture_safety_index"] == chat_mod["sea_venture_safety_index"] == mod_idx
    assert dash_mod["weather"]["safety_status"] == chat_mod["safety_status"] == "AMBER"


@pytest.mark.asyncio
async def test_tomorrow_query_recompute_labels_tomorrow_index_clearly(monkeypatch):
    """When a tomorrow query recomputes target_dt and yields a different index (38 vs 46), answer labels it clearly."""
    rameswaram = load_harbours_dict()["rameswaram"]
    current_metrics = {
        "wave_height_m": 1.05,
        "wind_speed_kmh": 16.5,
        "wind_gusts_kmh": 21.0,
        "wave_direction_deg": 180.0,
        "wave_period_s": 6.5,
        "swell_wave_height_m": 0.75,
        "swell_wave_period_s": 7.5,
        "ocean_current_velocity_ms": 0.3,
        "cape_j_kg": 310.0,
        "weather_code": 1,
        "temperature_2m_c": 28.0,
        "source": "Mocked Current Open-Meteo",
        "is_fallback": False,
        "data_mode": "LIVE",
    }
    tomorrow_metrics = {
        "wave_height_m": 0.85,
        "wind_speed_kmh": 14.0,
        "wind_gusts_kmh": 18.0,
        "wave_direction_deg": 180.0,
        "wave_period_s": 6.0,
        "swell_wave_height_m": 0.6,
        "swell_wave_period_s": 6.5,
        "ocean_current_velocity_ms": 0.25,
        "cape_j_kg": 220.0,
        "weather_code": 1,
        "temperature_2m_c": 27.5,
        "source": "Mocked Tomorrow Open-Meteo",
        "is_fallback": False,
        "data_mode": "LIVE",
    }

    current_cc = await get_weather_marine_report(
        rameswaram.lat,
        rameswaram.lon,
        rameswaram.id,
        rameswaram.name,
        VesselType.COUNTRY_CRAFT,
        mock_metrics=current_metrics,
    )
    entry = mc.marine_cache.create_fallback_entry(rameswaram)
    entry.weather_by_vessel[VesselType.COUNTRY_CRAFT.value] = current_cc
    entry.weather_data_mode = "LIVE"
    monkeypatch.setitem(mc.marine_cache._entries, "rameswaram", entry)

    async def _mock_tomorrow_weather(
        lat, lon, harbour_id="rameswaram", harbour_name="Rameswaram",
        vessel_type=VesselType.COUNTRY_CRAFT, mock_metrics=None, target_dt=None, client=None,
    ):
        assert target_dt is not None
        return await get_weather_marine_report(
            lat, lon, harbour_id, harbour_name, vessel_type, mock_metrics=tomorrow_metrics
        )

    monkeypatch.setattr(orchestrator, "get_weather_marine_report", _mock_tomorrow_weather)
    monkeypatch.setattr(orchestrator, "NUGEN_API_KEY", "")
    monkeypatch.setattr(orchestrator, "GEMINI_API_KEY", "")

    dash = client.get("/api/v1/dashboard-summary?harbour_id=rameswaram&vessel_type=country_craft").json()
    chat = client.post(
        "/api/v1/chat",
        json={
            "message": "Is it safe to venture into the sea tomorrow morning?",
            "harbour_id": "rameswaram",
            "vessel_type": "country_craft",
        },
    ).json()

    current_idx = dash["weather"]["sea_venture_safety_index"]
    tomorrow_idx = chat["sea_venture_safety_index"]
    assert tomorrow_idx != current_idx
    assert f"Tomorrow 06:00 IST Forecast Safety Index: {tomorrow_idx}/100" in chat["recommendation"]
    assert f"current harbour index: {current_idx}/100" in chat["recommendation"]
    assert any("Tomorrow 06:00 IST Forecast" in e for e in chat["evidence_and_reasoning"])

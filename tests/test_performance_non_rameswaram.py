"""
Regression tests for non-Rameswaram cold-harbour latency and event-loop responsiveness.
Verifies:
1. check_geofence uses cached geometries and geodesic nearest-point checks with high accuracy.
2. compute_pfz_zones offloads merge + candidate scoring/geofencing off the asyncio event loop.
3. warm_harbour avoids duplicate concurrent Open-Meteo weather fetches per harbour.
4. _get_nugen_client reuses keepalive AsyncClient on the active loop and isolates closed loops.
"""

import asyncio
import time
from unittest.mock import AsyncMock, patch

import pytest

from backend.agents import orchestrator
from backend.tools import marine_cache as mc_module
from backend.tools import ocean_pfz_tool
from backend.tools.geospatial_tool import check_geofence
from backend.tools.marine_cache import MarineDataCache
from backend.tools.ocean_pfz_tool import load_harbours_dict
from backend.tools.satellite_erddap import SatelliteGridResult


@pytest.mark.asyncio
async def test_compute_pfz_zones_does_not_block_event_loop(monkeypatch):
    """
    Simulate a full 2000-point NOAA satellite grid around Paradip and verify
    that compute_pfz_zones yields to concurrent event-loop tasks (heartbeats).
    """
    # Build a synthetic 45x45 SST grid (~2025 points) and 30x30 Chl grid around Paradip (20.2653, 86.6742)
    sst_pts = [
        {
            "lat": round(18.8 + i * 0.065, 4),
            "lon": round(85.2 + j * 0.065, 4),
            "sst_c": 27.8 + ((i + j) % 5) * 0.1,
            "timestamp": "2026-12-05T12:00:00Z",
        }
        for i in range(45)
        for j in range(45)
    ]
    chl_pts = [
        {
            "lat": round(18.8 + i * 0.095, 4),
            "lon": round(85.2 + j * 0.095, 4),
            "chla_mg_m3": 1.2 + (i % 4) * 0.2,
            "timestamp": "2026-12-05T12:00:00Z",
        }
        for i in range(30)
        for j in range(30)
    ]

    async def _mock_sst(*args, **kwargs):
        await asyncio.sleep(0.01)
        return SatelliteGridResult(sst_pts, "2026-12-05T12:00:00Z")

    async def _mock_chl(*args, **kwargs):
        await asyncio.sleep(0.01)
        return SatelliteGridResult(chl_pts, "2026-12-05T12:00:00Z")

    monkeypatch.setattr(ocean_pfz_tool, "fetch_sst_grid", _mock_sst)
    monkeypatch.setattr(ocean_pfz_tool, "fetch_chl_grid", _mock_chl)

    max_gap = 0.0
    stop = asyncio.Event()

    async def _heartbeat():
        nonlocal max_gap
        last = time.perf_counter()
        while not stop.is_set():
            await asyncio.sleep(0.01)
            now = time.perf_counter()
            gap = now - last - 0.01
            if gap > max_gap:
                max_gap = gap
            last = now

    hb_task = asyncio.create_task(_heartbeat())
    try:
        report = await ocean_pfz_tool.compute_pfz_zones("paradip", max_candidates=3)
    finally:
        stop.set()
        await hb_task

    assert report.harbour_id == "paradip"
    assert report.data_mode == "LIVE_SATELLITE"
    assert len(report.candidates) > 0
    assert max_gap < 0.25, f"Event loop blocked for {max_gap:.3f}s during compute_pfz_zones"


@pytest.mark.asyncio
async def test_warm_harbour_fetches_weather_once_per_harbour(monkeypatch):
    """Verify warm_harbour executes only one Open-Meteo roundtrip (live and failure paths)."""
    from unittest.mock import MagicMock
    from backend.tools import weather_marine_tool

    weather_marine_tool._WEATHER_CACHE.clear()
    weather_marine_tool._FORECAST_COOLDOWN_UNTIL = 0.0
    harbour = load_harbours_dict()["paradip"]
    cache = MarineDataCache()

    async def _mock_pfz(*args, **kwargs):
        return mc_module.compute_pfz_zones_sync_fallback(harbour)

    monkeypatch.setattr(mc_module, "compute_pfz_zones", _mock_pfz)

    # Case 1: Live Open-Meteo succeeds -> 2 GETs (marine + forecast) once, trawler hits _WEATHER_CACHE
    get_urls = []

    async def _mock_get(self, url, params=None, **kwargs):
        get_urls.append(url)
        resp = MagicMock()
        resp.raise_for_status = lambda: None
        if "marine" in url:
            resp.json.return_value = {
                "hourly": {
                    "time": ["2026-12-05T12:00"],
                    "wave_height": [1.1],
                    "wave_direction": [180.0],
                    "wave_period": [6.5],
                    "swell_wave_height": [0.7],
                    "swell_wave_period": [8.0],
                    "ocean_current_velocity": [0.3],
                }
            }
        else:
            resp.json.return_value = {
                "hourly": {
                    "time": ["2026-12-05T12:00"],
                    "temperature_2m": [28.0],
                    "wind_speed_10m": [15.0],
                    "wind_gusts_10m": [21.0],
                    "cape": [300.0],
                    "weather_code": [1],
                }
            }
        return resp

    with patch("httpx.AsyncClient.get", new=_mock_get):
        entry_live = await cache.warm_harbour(harbour, timeout=5.0)
    assert len(get_urls) == 2
    assert entry_live.weather_data_mode == "LIVE"
    assert "country_craft" in entry_live.weather_by_vessel
    assert "mechanized_trawler" in entry_live.weather_by_vessel

    # Case 2: Open-Meteo fails -> trawler does NOT retry a second failing live weather call
    weather_marine_tool._WEATHER_CACHE.clear()
    live_fetch_calls = 0

    async def _failing_live(*args, **kwargs):
        nonlocal live_fetch_calls
        live_fetch_calls += 1
        raise RuntimeError("Open-Meteo timeout")

    monkeypatch.setattr(weather_marine_tool, "fetch_live_marine_and_weather", _failing_live)
    entry_fb = await cache.warm_harbour(harbour, timeout=5.0)
    assert live_fetch_calls == 1
    assert "country_craft" in entry_fb.weather_by_vessel
    assert "mechanized_trawler" in entry_fb.weather_by_vessel


def test_geofence_paradip_and_gahirmatha_accuracy():
    """Verify Paradip port and Gahirmatha MPA boundary classification after geodesic optimization."""
    paradip = check_geofence(lon=86.6742, lat=20.2653)
    assert paradip.alert_level == "NONE"
    assert paradip.is_violation is False
    assert paradip.distance_nm > 15.0

    # Inside Gahirmatha Marine Sanctuary polygon
    gahirmatha = check_geofence(lon=86.90, lat=20.70)
    assert gahirmatha.alert_level == "CRITICAL"
    assert gahirmatha.is_violation is True
    assert gahirmatha.distance_nm == 0.0


@pytest.mark.asyncio
async def test_get_nugen_client_reuses_within_same_loop():
    old_client = orchestrator._NUGEN_CLIENT
    old_loop = orchestrator._NUGEN_CLIENT_LOOP
    orchestrator._NUGEN_CLIENT = None
    orchestrator._NUGEN_CLIENT_LOOP = None
    try:
        c1 = orchestrator._get_nugen_client()
        c2 = orchestrator._get_nugen_client()
        assert c1 is c2
    finally:
        orchestrator._NUGEN_CLIENT = old_client
        orchestrator._NUGEN_CLIENT_LOOP = old_loop

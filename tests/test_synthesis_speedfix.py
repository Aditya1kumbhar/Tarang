"""Regression tests for synthesis speed fixes (per-model Gemini cooldown & budget allocation).

Covers:
1. Per-model 300s Gemini cooldown on HTTP 429 and 503, skipping cooled-down model on later chats.
2. Cooldown expiry after 300s and clearing of cooldown on model success.
3. Budget allocation: 6s cap on Nugen and first Gemini model when fallback models remain,
   ensuring gemini-3.5-flash-lite is attempted after Nugen 429 + primary 503 within budget.
4. Immediate template fallback when remaining budget after a failure is under 2s.
5. Unchanged provider order, Nugen 120s 429 cooldown, and verdict guard enforcement.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from backend.agents import orchestrator
from backend.agents.state import OrchestratorState
from backend.schemas.models import HarbourInfo, SafetyLevel, VesselType


def _make_state(harbour_id: str = "malvan") -> OrchestratorState:
    return OrchestratorState(
        query=f"Is it safe to fish near {harbour_id} today?",
        vessel_type=VesselType.COUNTRY_CRAFT,
        detected_language="en",
        harbour=HarbourInfo(
            id=harbour_id,
            name=f"{harbour_id.title()} Harbour",
            local_name=harbour_id.title(),
            lat=16.0600,
            lon=73.4600,
            state="Maharashtra",
            primary_language="mr",
        ),
        safety_status=SafetyLevel.GREEN,
        sea_venture_safety_index=20,
        risk_verdict="LOW",
    )


def _mock_response(status_code: int, json_body=None, text: str = "") -> MagicMock:
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    resp.text = text
    if json_body is not None:
        resp.json.return_value = json_body
    return resp


@pytest.fixture(autouse=True)
def _reset_cooldowns():
    orchestrator._NUGEN_COOLDOWN_UNTIL = 0.0
    orchestrator._GEMINI_MODEL_COOLDOWNS.clear()
    yield
    orchestrator._NUGEN_COOLDOWN_UNTIL = 0.0
    orchestrator._GEMINI_MODEL_COOLDOWNS.clear()


@pytest.mark.asyncio
async def test_503_model_skipped_on_next_chat_and_goes_straight_to_lite():
    """HTTP 503 on gemini-3.6-flash engages 300s per-model cooldown; next chat skips it and calls lite directly."""
    gemini_calls = []

    async def mock_gemini_post(url, **kwargs):
        gemini_calls.append((url, kwargs.get("timeout")))
        if "gemini-3.6-flash" in url:
            return _mock_response(503, text="Service Unavailable")
        return _mock_response(
            200,
            json_body={"candidates": [{"content": {"parts": [{"text": "LOW Risk calm seas near Malvan."}]}}]},
        )

    mock_client = AsyncMock()
    mock_client.post = AsyncMock(side_effect=mock_gemini_post)

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", ""), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", ""), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", "mock-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=mock_client):
        state1 = _make_state("malvan")
        await orchestrator.synthesize_response(state1)

        assert state1.synthesis_mode == "gemini"
        assert state1.synthesis_model == "gemini-3.5-flash-lite"
        assert state1.models_attempted == ["gemini-3.6-flash", "gemini-3.5-flash-lite"]
        assert "gemini-3.6-flash" in orchestrator._GEMINI_MODEL_COOLDOWNS
        assert "gemini-3.5-flash-lite" not in orchestrator._GEMINI_MODEL_COOLDOWNS

        # Chat 2 within 300s: must skip gemini-3.6-flash completely and call lite directly
        gemini_calls.clear()
        state2 = _make_state("rameswaram")
        await orchestrator.synthesize_response(state2)

        assert state2.synthesis_mode == "gemini"
        assert state2.synthesis_model == "gemini-3.5-flash-lite"
        assert state2.models_attempted == ["gemini-3.5-flash-lite"]
        assert len(gemini_calls) == 1
        assert "gemini-3.5-flash-lite:generateContent" in gemini_calls[0][0]
        # Lite model receives its reserved budget (>= 4.0s, capped at GEMINI_LITE_ATTEMPT_CAP_SECONDS 6.0s)
        assert gemini_calls[0][1] == pytest.approx(orchestrator.GEMINI_LITE_ATTEMPT_CAP_SECONDS, abs=0.2)


@pytest.mark.asyncio
async def test_429_engages_per_model_cooldown_and_immediately_tries_lite():
    """HTTP 429 on gemini-3.6-flash cools down only that model for 300s and falls straight through to lite."""
    gemini_calls = []

    async def mock_gemini_post(url, **kwargs):
        gemini_calls.append(url)
        if "gemini-3.6-flash" in url:
            return _mock_response(429, text="Resource exhausted")
        return _mock_response(
            200,
            json_body={"candidates": [{"content": {"parts": [{"text": "LOW Risk conditions verified."}]}}]},
        )

    mock_client = AsyncMock()
    mock_client.post = AsyncMock(side_effect=mock_gemini_post)

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", ""), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", ""), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", "mock-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=mock_client):
        state1 = _make_state()
        await orchestrator.synthesize_response(state1)

        assert state1.synthesis_mode == "gemini"
        assert state1.synthesis_model == "gemini-3.5-flash-lite"
        assert state1.models_attempted == ["gemini-3.6-flash", "gemini-3.5-flash-lite"]

        gemini_calls.clear()
        state2 = _make_state()
        await orchestrator.synthesize_response(state2)

        assert state2.models_attempted == ["gemini-3.5-flash-lite"]
        assert len(gemini_calls) == 1
        assert "gemini-3.5-flash-lite:generateContent" in gemini_calls[0]


@pytest.mark.asyncio
async def test_lite_attempted_after_nugen_429_plus_primary_503_within_budget():
    """Nugen (capped 6s) -> 429, Gemini primary (capped 6s) -> 503, Gemini lite -> 200 within 20s stage budget."""
    nugen_timeouts = []
    gemini_attempts = []

    async def mock_nugen_post(url, **kwargs):
        nugen_timeouts.append(kwargs.get("timeout"))
        return _mock_response(429, text="Rate limited")

    async def mock_gemini_post(url, **kwargs):
        gemini_attempts.append((url, kwargs.get("timeout")))
        if "gemini-3.6-flash" in url:
            return _mock_response(503, text="Upstream overloaded")
        return _mock_response(
            200,
            json_body={"candidates": [{"content": {"parts": [{"text": "LOW Risk fishing conditions near Malvan."}]}}]},
        )

    nugen_client = AsyncMock()
    nugen_client.post = AsyncMock(side_effect=mock_nugen_post)
    gemini_client = AsyncMock()
    gemini_client.post = AsyncMock(side_effect=mock_gemini_post)

    clock = [5000.0]

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", "mock-nugen-key"), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", "mock-nugen-model"), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", "mock-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._get_nugen_client", return_value=nugen_client), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=gemini_client), \
         patch("backend.agents.orchestrator.time.time", side_effect=lambda: clock[0]):
        state = _make_state("malvan")
        await orchestrator.synthesize_response(state)

    # Provider order preserved: Nugen -> Gemini primary -> Gemini lite
    assert state.models_attempted == ["mock-nugen-model", "gemini-3.6-flash", "gemini-3.5-flash-lite"]
    assert state.synthesis_mode == "gemini"
    assert state.synthesis_model == "gemini-3.5-flash-lite"

    # Nugen and Gemini primary are each capped at 4.0s, reserving >= 4.0s (up to 6.0s) for lite within 14s
    assert nugen_timeouts == [pytest.approx(4.0, abs=0.2)]
    assert "gemini-3.6-flash" in gemini_attempts[0][0]
    assert gemini_attempts[0][1] == pytest.approx(4.0, abs=0.2)
    assert "gemini-3.5-flash-lite" in gemini_attempts[1][0]
    assert gemini_attempts[1][1] == pytest.approx(6.0, abs=0.2)

    # Nugen 429 cooldown remains 120s; Gemini primary cooldown is 300s
    assert orchestrator._NUGEN_COOLDOWN_UNTIL == pytest.approx(5120.0)
    assert orchestrator._GEMINI_MODEL_COOLDOWNS["gemini-3.6-flash"] == pytest.approx(5300.0)


@pytest.mark.asyncio
async def test_lite_still_gets_full_chance_when_nugen_and_primary_consume_their_6s_caps():
    """Within 14s stage hard cap, Nugen (4s) + primary (4s) leaves 6s (>=4s) for lite."""
    lite_timeouts = []
    perf_now = [100.0]

    async def slow_nugen_fail(*args, **kwargs):
        perf_now[0] += kwargs["max_synthesis_budget"]
        return None

    async def mock_gemini_post(url, **kwargs):
        if "gemini-3.6-flash" in url:
            perf_now[0] += kwargs["timeout"]
            return _mock_response(503, text="Slow 503")
        lite_timeouts.append(kwargs["timeout"])
        perf_now[0] += 1.8
        return _mock_response(
            200,
            json_body={"candidates": [{"content": {"parts": [{"text": "LOW Risk calm waters."}]}}]},
        )

    gemini_client = AsyncMock()
    gemini_client.post = AsyncMock(side_effect=mock_gemini_post)

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", "mock-nugen-key"), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", "mock-nugen-model"), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", "mock-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._call_nugen_synthesis", side_effect=slow_nugen_fail), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=gemini_client), \
         patch("backend.agents.orchestrator.time.perf_counter", side_effect=lambda: perf_now[0]):
        state = _make_state()
        await orchestrator.synthesize_response(state)

    assert state.synthesis_mode == "gemini"
    assert state.synthesis_model == "gemini-3.5-flash-lite"
    assert state.models_attempted == ["gemini-3.6-flash", "gemini-3.5-flash-lite"]
    assert lite_timeouts == [pytest.approx(6.0, abs=0.1)]


@pytest.mark.asyncio
async def test_cooldown_expiry_retries_model_and_success_clears_cooldown():
    """After 300s cooldown expires, model is retried and verified 200 success clears its cooldown entry."""
    clock = [1000.0]
    mode = {"primary_status": 503}

    async def mock_gemini_post(url, **kwargs):
        if "gemini-3.6-flash" in url:
            if mode["primary_status"] == 503:
                return _mock_response(503, text="Overloaded")
            return _mock_response(
                200,
                json_body={"candidates": [{"content": {"parts": [{"text": "LOW Risk advisory from primary."}]}}]},
            )
        return _mock_response(
            200,
            json_body={"candidates": [{"content": {"parts": [{"text": "LOW Risk advisory from lite."}]}}]},
        )

    mock_client = AsyncMock()
    mock_client.post = AsyncMock(side_effect=mock_gemini_post)

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", ""), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", ""), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", "mock-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=mock_client), \
         patch("backend.agents.orchestrator.time.time", side_effect=lambda: clock[0]):
        # t=1000: primary returns 503 -> cooldown until 1300
        s1 = _make_state()
        await orchestrator.synthesize_response(s1)
        assert s1.synthesis_model == "gemini-3.5-flash-lite"
        assert orchestrator._GEMINI_MODEL_COOLDOWNS["gemini-3.6-flash"] == pytest.approx(1300.0)

        # t=1299: still inside 300s cooldown -> primary skipped
        clock[0] = 1299.0
        s2 = _make_state()
        await orchestrator.synthesize_response(s2)
        assert s2.models_attempted == ["gemini-3.5-flash-lite"]

        # t=1301: cooldown expired -> primary retried, succeeds, cooldown cleared
        clock[0] = 1301.0
        mode["primary_status"] = 200
        s3 = _make_state()
        await orchestrator.synthesize_response(s3)
        assert s3.synthesis_mode == "gemini"
        assert s3.synthesis_model == "gemini-3.6-flash"
        assert s3.models_attempted == ["gemini-3.6-flash"]
        assert "gemini-3.6-flash" not in orchestrator._GEMINI_MODEL_COOLDOWNS


@pytest.mark.asyncio
async def test_remaining_budget_under_2s_after_failure_templates_immediately():
    """If remaining budget after a provider or primary model failure is <2s, template immediately."""
    gemini_client = AsyncMock()
    gemini_client.post = AsyncMock(
        return_value=_mock_response(503, text="Overloaded")
    )

    # Case 1: Nugen fails leaving < 2.0s in stage budget -> Gemini skipped completely
    perf_now = [10.0]

    async def slow_nugen(*args, **kwargs):
        perf_now[0] += 0.6
        return None

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", "mock-nugen-key"), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", "mock-nugen-model"), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", "mock-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._call_nugen_synthesis", side_effect=slow_nugen), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=gemini_client), \
         patch("backend.agents.orchestrator.time.perf_counter", side_effect=lambda: perf_now[0]):
        s1 = _make_state()
        await orchestrator.synthesize_response(s1, max_budget=2.5)

    assert s1.synthesis_mode == "template_fallback"
    assert gemini_client.post.call_count == 0

    # Case 2: Gemini primary fails leaving < 2.0s -> lite skipped, template immediately
    perf_now2 = [20.0]

    async def slow_primary_503(url, **kwargs):
        perf_now2[0] += 0.7
        return _mock_response(503, text="Overloaded")

    gemini_client2 = AsyncMock()
    gemini_client2.post = AsyncMock(side_effect=slow_primary_503)

    with patch("backend.agents.orchestrator.GEMINI_API_KEY", "mock-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=gemini_client2), \
         patch("backend.agents.orchestrator.time.perf_counter", side_effect=lambda: perf_now2[0]):
        s2 = _make_state()
        res = await orchestrator._call_gemini_synthesis(s2, ["Evidence 1"], max_synthesis_budget=2.5)

    assert res is None
    assert s2.synthesis_mode == "template_fallback"
    assert s2.models_attempted == ["gemini-3.6-flash"]
    assert gemini_client2.post.call_count == 1


@pytest.mark.asyncio
async def test_nugen_capped_when_no_gemini_fallback_and_verdict_guard_preserved():
    """Even when no Gemini fallback remains, Nugen is capped at 6s; verdict guard still rejects bad text."""
    nugen_timeouts = []

    async def mock_nugen_post(url, **kwargs):
        nugen_timeouts.append(kwargs.get("timeout"))
        return _mock_response(
            200,
            json_body={"choices": [{"message": {"content": "Overall verdict: GREEN today."}}]},
        )

    nugen_client = AsyncMock()
    nugen_client.post = AsyncMock(side_effect=mock_nugen_post)

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", "mock-nugen-key"), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", "mock-nugen-model"), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", ""), \
         patch("backend.agents.orchestrator._get_nugen_client", return_value=nugen_client):
        state = _make_state()
        await orchestrator.synthesize_response(state)

    assert nugen_timeouts == [pytest.approx(orchestrator.SYNTHESIS_ATTEMPT_CAP_SECONDS, abs=0.2)]
    assert state.synthesis_mode == "template_fallback"
    assert state.synthesis_model is None


@pytest.mark.asyncio
async def test_sleeping_nugen_aborts_at_cap_triggers_cooldown_and_falls_back_to_gemini(monkeypatch):
    """Nugen sleeping past attempt cap aborts via asyncio.wait_for near cap, sets 120s cooldown, and Gemini runs."""
    import time as _time

    monkeypatch.setattr(orchestrator, "SYNTHESIS_ATTEMPT_CAP_SECONDS", 0.15)
    monkeypatch.setattr(orchestrator, "SYNTHESIS_STAGE_BUDGET_SECONDS", 1.0)
    monkeypatch.setattr(orchestrator, "MIN_SYNTHESIS_RETRY_BUDGET_SECONDS", 0.05)

    async def sleeping_nugen_post(url, **kwargs):
        await asyncio.sleep(5.0)
        return _mock_response(200, json_body={"choices": [{"message": {"content": "Too late"}}]})

    async def fast_gemini_post(url, **kwargs):
        return _mock_response(
            200,
            json_body={"candidates": [{"content": {"parts": [{"text": "LOW Risk Malvan advisory via Gemini."}]}}]},
        )

    nugen_client = AsyncMock()
    nugen_client.post = AsyncMock(side_effect=sleeping_nugen_post)
    gemini_client = AsyncMock()
    gemini_client.post = AsyncMock(side_effect=fast_gemini_post)

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", "mock-nugen-key"), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", "mock-nugen-model"), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", "mock-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._get_nugen_client", return_value=nugen_client), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=gemini_client):
        t0 = _time.perf_counter()
        state = _make_state("malvan")
        await orchestrator.synthesize_response(state)
        elapsed = _time.perf_counter() - t0

        assert elapsed < 0.5
        assert state.models_attempted == ["mock-nugen-model", "gemini-3.6-flash"]
        assert state.synthesis_mode == "gemini"
        assert state.synthesis_model == "gemini-3.6-flash"
        assert orchestrator._NUGEN_COOLDOWN_UNTIL > _time.time()

        # Next chat skips Nugen immediately because timeout engaged its cooldown
        state2 = _make_state("malvan")
        await orchestrator.synthesize_response(state2)
        assert nugen_client.post.call_count == 1
        assert state2.models_attempted == ["gemini-3.6-flash"]


@pytest.mark.asyncio
async def test_sleeping_gemini_primary_aborts_at_cap_triggers_cooldown_and_lite_runs(monkeypatch):
    """Gemini primary sleeping past cap aborts near cap, engages 300s cooldown, and lite answers immediately."""
    import time as _time

    monkeypatch.setattr(orchestrator, "SYNTHESIS_ATTEMPT_CAP_SECONDS", 0.15)
    monkeypatch.setattr(orchestrator, "SYNTHESIS_STAGE_BUDGET_SECONDS", 1.0)
    monkeypatch.setattr(orchestrator, "MIN_SYNTHESIS_RETRY_BUDGET_SECONDS", 0.05)

    async def mock_gemini_post(url, **kwargs):
        if "gemini-3.6-flash" in url:
            await asyncio.sleep(5.0)
        return _mock_response(
            200,
            json_body={"candidates": [{"content": {"parts": [{"text": "LOW Risk Malvan advisory via lite."}]}}]},
        )

    gemini_client = AsyncMock()
    gemini_client.post = AsyncMock(side_effect=mock_gemini_post)

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", ""), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", ""), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", "mock-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=gemini_client):
        t0 = _time.perf_counter()
        state = _make_state("malvan")
        await orchestrator.synthesize_response(state)
        elapsed = _time.perf_counter() - t0

        assert elapsed < 0.5
        assert state.models_attempted == ["gemini-3.6-flash", "gemini-3.5-flash-lite"]
        assert state.synthesis_mode == "gemini"
        assert state.synthesis_model == "gemini-3.5-flash-lite"
        assert "gemini-3.6-flash" in orchestrator._GEMINI_MODEL_COOLDOWNS
        assert "gemini-3.5-flash-lite" not in orchestrator._GEMINI_MODEL_COOLDOWNS

        # Next chat within cooldown skips gemini-3.6-flash and goes straight to lite
        state2 = _make_state("malvan")
        await orchestrator.synthesize_response(state2)
        assert state2.models_attempted == ["gemini-3.5-flash-lite"]
        assert state2.synthesis_model == "gemini-3.5-flash-lite"


@pytest.mark.asyncio
async def test_all_providers_sleep_past_cap_bounded_by_total_hard_cap_then_template(monkeypatch):
    """When Nugen, Gemini primary, and Gemini lite all sleep past caps, total synthesis aborts within stage cap -> template."""
    import time as _time

    monkeypatch.setattr(orchestrator, "SYNTHESIS_ATTEMPT_CAP_SECONDS", 0.15)
    monkeypatch.setattr(orchestrator, "SYNTHESIS_STAGE_BUDGET_SECONDS", 0.40)
    monkeypatch.setattr(orchestrator, "MIN_SYNTHESIS_RETRY_BUDGET_SECONDS", 0.05)

    async def sleeping_post(*args, **kwargs):
        await asyncio.sleep(5.0)
        return _mock_response(200)

    nugen_client = AsyncMock()
    nugen_client.post = AsyncMock(side_effect=sleeping_post)
    gemini_client = AsyncMock()
    gemini_client.post = AsyncMock(side_effect=sleeping_post)

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", "mock-nugen-key"), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", "mock-nugen-model"), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", "mock-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._get_nugen_client", return_value=nugen_client), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=gemini_client):
        t0 = _time.perf_counter()
        state = _make_state("malvan")
        await orchestrator.synthesize_response(state)
        elapsed = _time.perf_counter() - t0

        assert elapsed < 0.75
        assert state.synthesis_mode == "template_fallback"
        assert state.synthesis_model is None
        assert "Malvan" in state.recommendation
        assert state.models_attempted == [
            "mock-nugen-model",
            "gemini-3.6-flash",
            "gemini-3.5-flash-lite",
        ]
        assert orchestrator._NUGEN_COOLDOWN_UNTIL > _time.time()
        assert "gemini-3.6-flash" in orchestrator._GEMINI_MODEL_COOLDOWNS
        assert "gemini-3.5-flash-lite" in orchestrator._GEMINI_MODEL_COOLDOWNS


@pytest.mark.asyncio
async def test_gemini_400_retry_cannot_exceed_per_model_wait_for_cap(monkeypatch):
    """HTTP 400 retry inside Gemini attempt is bounded by the same per-model asyncio.wait_for cap."""
    import time as _time

    monkeypatch.setattr(orchestrator, "SYNTHESIS_ATTEMPT_CAP_SECONDS", 0.15)
    monkeypatch.setattr(orchestrator, "SYNTHESIS_STAGE_BUDGET_SECONDS", 1.0)
    monkeypatch.setattr(orchestrator, "MIN_SYNTHESIS_RETRY_BUDGET_SECONDS", 0.05)

    async def mock_gemini_post(url, **kwargs):
        if "gemini-3.6-flash" in url:
            payload = kwargs.get("json", {})
            if "thinkingConfig" in payload.get("generationConfig", {}):
                await asyncio.sleep(0.10)
                return _mock_response(400, text="thinkingConfig unsupported")
            # Retry hangs well past remaining 0.05s budget
            await asyncio.sleep(5.0)
        return _mock_response(
            200,
            json_body={"candidates": [{"content": {"parts": [{"text": "LOW Risk fallback lite response."}]}}]},
        )

    gemini_client = AsyncMock()
    gemini_client.post = AsyncMock(side_effect=mock_gemini_post)

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", ""), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", ""), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", "mock-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=gemini_client):
        t0 = _time.perf_counter()
        state = _make_state("malvan")
        await orchestrator.synthesize_response(state)
        elapsed = _time.perf_counter() - t0

        assert elapsed < 0.5
        assert state.synthesis_mode == "gemini"
        assert state.synthesis_model == "gemini-3.5-flash-lite"
        assert state.models_attempted == ["gemini-3.6-flash", "gemini-3.5-flash-lite"]
        assert "gemini-3.6-flash" in orchestrator._GEMINI_MODEL_COOLDOWNS


@pytest.mark.asyncio
async def test_run_orchestrator_total_synthesis_bounded_when_providers_sleep(monkeypatch):
    """End-to-end run_orchestrator bounds synthesis at short stage cap and returns template_fallback."""
    import time as _time
    from backend.schemas.models import ChatRequest, HarbourID
    from backend.tools.marine_cache import marine_cache
    from backend.tools.ocean_pfz_tool import load_harbours_dict

    malvan = load_harbours_dict()["malvan"]
    marine_cache.set_entry(marine_cache.create_fallback_entry(malvan))

    monkeypatch.setattr(orchestrator, "SYNTHESIS_ATTEMPT_CAP_SECONDS", 0.15)
    monkeypatch.setattr(orchestrator, "SYNTHESIS_STAGE_BUDGET_SECONDS", 0.35)
    monkeypatch.setattr(orchestrator, "MIN_SYNTHESIS_RETRY_BUDGET_SECONDS", 0.05)

    async def sleeping_post(*args, **kwargs):
        await asyncio.sleep(5.0)
        return _mock_response(200)

    nugen_client = AsyncMock()
    nugen_client.post = AsyncMock(side_effect=sleeping_post)
    gemini_client = AsyncMock()
    gemini_client.post = AsyncMock(side_effect=sleeping_post)

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", "mock-nugen-key"), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", "mock-nugen-model"), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", "mock-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._get_nugen_client", return_value=nugen_client), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=gemini_client):
        t0 = _time.perf_counter()
        res = await orchestrator.run_orchestrator(
            ChatRequest(
                message="Is it safe at Malvan today?",
                harbour_id=HarbourID.MALVAN,
                vessel_type=VesselType.COUNTRY_CRAFT,
            )
        )
        elapsed = _time.perf_counter() - t0

    assert elapsed < 1.5
    assert res.synthesis_mode == "template_fallback"
    assert "Malvan" in res.recommendation
    assert res.map_payload["type"] == "FeatureCollection"

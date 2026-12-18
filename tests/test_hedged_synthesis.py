"""
Hedged synthesis tests (1.5s hedge delay -> parallel gemini-3.5-flash-lite).

All providers are mocked (no network calls, no real API keys, no auth env deps).
Verifies:
1. Default hedge constants (1.5s hedge delay, gemini-3.5-flash-lite hedge model, 8s stage hard cap, max 4s per attempt).
2. Slow primary (Nugen or gemini-3.6-flash) triggers hedge after delay; fast lite wins and cancels losers.
3. Fast primary inside hedge window wins without starting hedge (no extra quota burn, order preference kept).
4. Guard-invalid hedged answer is rejected without cancelling slow primary; valid primary wins.
5. Cooldowns respected for Nugen, Gemini primary, and Gemini hedge model (cooled providers skipped).
6. Stage hard cap (8s) and deterministic template_fallback behavior preserved when all fail/hang.
"""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import backend.config as config
from backend.agents import orchestrator
from backend.agents.state import OrchestratorState
from backend.schemas.models import HarbourInfo, SafetyLevel, VesselType


def _make_state(
    harbour_id: str = "rameswaram",
    safety_status: SafetyLevel = SafetyLevel.GREEN,
    risk_verdict: str = "LOW",
) -> OrchestratorState:
    return OrchestratorState(
        query=f"Is it safe to venture out from {harbour_id} today?",
        vessel_type=VesselType.COUNTRY_CRAFT,
        detected_language="en",
        harbour_id=harbour_id,
        harbour=HarbourInfo(
            id=harbour_id,
            name=f"{harbour_id.title()} Harbour",
            local_name=harbour_id.title(),
            lat=9.2881,
            lon=79.3129,
            state="Tamil Nadu",
            primary_language="ta",
        ),
        safety_status=safety_status,
        sea_venture_safety_index=20 if safety_status == SafetyLevel.GREEN else 45,
        risk_verdict=risk_verdict,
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


def test_hedged_synthesis_defaults_and_8s_hard_cap():
    """Verify 1.5s hedge delay, gemini-3.5-flash-lite hedge model, 4s attempt caps, and 8s stage hard cap."""
    assert config.SYNTHESIS_HEDGE_DELAY_SECONDS == 1.5
    assert config.GEMINI_HEDGE_MODEL == "gemini-3.5-flash-lite"
    assert orchestrator.SYNTHESIS_HEDGE_DELAY_SECONDS == 1.5
    assert orchestrator.GEMINI_HEDGE_MODEL == "gemini-3.5-flash-lite"
    assert orchestrator.SYNTHESIS_STAGE_BUDGET_SECONDS == 8.0
    assert orchestrator.SYNTHESIS_ATTEMPT_CAP_SECONDS == 4.0
    assert orchestrator.NUGEN_ATTEMPT_CAP_SECONDS == 4.0
    assert orchestrator.GEMINI_PRIMARY_ATTEMPT_CAP_SECONDS == 4.0
    assert orchestrator.GEMINI_LITE_ATTEMPT_CAP_SECONDS == 4.0


@pytest.mark.asyncio
async def test_hedge_wins_over_slow_nugen_and_cancels_loser(monkeypatch):
    """When Nugen exceeds hedge delay, gemini-3.5-flash-lite starts in parallel, wins, and cancels Nugen."""
    monkeypatch.setattr(orchestrator, "SYNTHESIS_HEDGE_DELAY_SECONDS", 0.10)

    nugen_cancelled = asyncio.Event()
    call_times = {}
    t0 = time.perf_counter()

    async def slow_nugen_post(url, **kwargs):
        call_times["nugen_start"] = time.perf_counter() - t0
        try:
            await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            nugen_cancelled.set()
            raise
        return _mock_response(200, json_body={"choices": [{"message": {"content": "Too late"}}]})

    async def fast_lite_gemini_post(url, **kwargs):
        call_times["gemini_url"] = url
        call_times["lite_start"] = time.perf_counter() - t0
        await asyncio.sleep(0.02)
        return _mock_response(
            200,
            json_body={"candidates": [{"content": {"parts": [{"text": "LOW Risk calm seas near Rameswaram."}]}}]},
        )

    nugen_client = AsyncMock()
    nugen_client.post = AsyncMock(side_effect=slow_nugen_post)
    gemini_client = AsyncMock()
    gemini_client.post = AsyncMock(side_effect=fast_lite_gemini_post)

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", "mock-nugen-key"), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", "mock-nugen-model"), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", "mock-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._get_nugen_client", return_value=nugen_client), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=gemini_client):
        state = _make_state("rameswaram")
        await orchestrator.synthesize_response(state)

    elapsed = time.perf_counter() - t0
    assert elapsed < 0.6
    assert call_times["lite_start"] >= 0.09
    assert "gemini-3.5-flash-lite:generateContent" in call_times["gemini_url"]
    assert nugen_cancelled.is_set()
    assert state.synthesis_mode == "gemini"
    assert state.synthesis_model == "gemini-3.5-flash-lite"
    assert state.models_attempted == ["mock-nugen-model", "gemini-3.5-flash-lite"]
    assert state.recommendation == "LOW Risk calm seas near Rameswaram."
    assert gemini_client.post.call_count == 1
    # Race loser cancellation must not engage cooldown on Nugen
    assert orchestrator._NUGEN_COOLDOWN_UNTIL == 0.0
    synth_trace = next(t for t in state.agent_traces if t.agent_name == "SynthesisExplainabilityAgent")
    assert synth_trace.input_payload["model"] == "gemini-3.5-flash-lite"


@pytest.mark.asyncio
async def test_hedge_wins_over_slow_gemini_primary_and_cancels_loser(monkeypatch):
    """When gemini-3.6-flash exceeds hedge delay, hedged lite answers first and cancels 3.6-flash."""
    monkeypatch.setattr(orchestrator, "SYNTHESIS_HEDGE_DELAY_SECONDS", 0.08)

    primary_cancelled = asyncio.Event()

    async def mock_gemini_post(url, **kwargs):
        if "gemini-3.6-flash" in url:
            try:
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                primary_cancelled.set()
                raise
        await asyncio.sleep(0.02)
        return _mock_response(
            200,
            json_body={"candidates": [{"content": {"parts": [{"text": "LOW Risk waters clear near Rameswaram."}]}}]},
        )

    gemini_client = AsyncMock()
    gemini_client.post = AsyncMock(side_effect=mock_gemini_post)

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", ""), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", ""), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", "mock-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=gemini_client):
        state = _make_state("rameswaram")
        await orchestrator.synthesize_response(state)

    assert primary_cancelled.is_set()
    assert state.synthesis_mode == "gemini"
    assert state.synthesis_model == "gemini-3.5-flash-lite"
    assert state.models_attempted == ["gemini-3.6-flash", "gemini-3.5-flash-lite"]
    assert "gemini-3.6-flash" not in orchestrator._GEMINI_MODEL_COOLDOWNS


@pytest.mark.asyncio
async def test_fast_primary_never_launches_hedge_no_extra_quota_burn(monkeypatch):
    """Fast primary answering within hedge delay skips gemini-3.5-flash-lite completely."""
    monkeypatch.setattr(orchestrator, "SYNTHESIS_HEDGE_DELAY_SECONDS", 0.25)

    # Case 1: Fast Nugen -> Gemini never called
    async def fast_nugen_post(url, **kwargs):
        await asyncio.sleep(0.01)
        return _mock_response(
            200,
            json_body={"choices": [{"message": {"content": "LOW Risk advisory from fast Nugen."}}]},
        )

    nugen_client = AsyncMock()
    nugen_client.post = AsyncMock(side_effect=fast_nugen_post)
    gemini_client = AsyncMock()
    gemini_client.post = AsyncMock()

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", "mock-nugen-key"), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", "mock-nugen-model"), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", "mock-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._get_nugen_client", return_value=nugen_client), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=gemini_client):
        s_nugen = _make_state("rameswaram")
        await orchestrator.synthesize_response(s_nugen)

    assert s_nugen.synthesis_mode == "nugen"
    assert s_nugen.synthesis_model == "mock-nugen-model"
    assert s_nugen.models_attempted == ["mock-nugen-model"]
    assert gemini_client.post.call_count == 0

    # Case 2: Fast Gemini 3.6-flash -> lite never called
    called_models = []

    async def fast_primary_gemini(url, **kwargs):
        called_models.append(url)
        await asyncio.sleep(0.01)
        return _mock_response(
            200,
            json_body={"candidates": [{"content": {"parts": [{"text": "LOW Risk advisory from fast 3.6."}]}}]},
        )

    gemini_client2 = AsyncMock()
    gemini_client2.post = AsyncMock(side_effect=fast_primary_gemini)

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", ""), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", ""), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", "mock-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=gemini_client2):
        s_gem = _make_state("rameswaram")
        await orchestrator.synthesize_response(s_gem)

    assert s_gem.synthesis_mode == "gemini"
    assert s_gem.synthesis_model == "gemini-3.6-flash"
    assert s_gem.models_attempted == ["gemini-3.6-flash"]
    assert len(called_models) == 1
    assert "gemini-3.5-flash-lite" not in called_models[0]


@pytest.mark.asyncio
async def test_order_preference_preserved_when_primary_and_hedge_race_tie(monkeypatch):
    """If primary and hedge both complete together, primary order preference wins."""
    monkeypatch.setattr(orchestrator, "SYNTHESIS_HEDGE_DELAY_SECONDS", 0.0)

    async def fast_nugen_post(url, **kwargs):
        return _mock_response(
            200,
            json_body={"choices": [{"message": {"content": "LOW Risk Nugen wins order preference."}}]},
        )

    async def fast_gemini_post(url, **kwargs):
        return _mock_response(
            200,
            json_body={"candidates": [{"content": {"parts": [{"text": "LOW Risk Gemini lite tie response."}]}}]},
        )

    nugen_client = AsyncMock()
    nugen_client.post = AsyncMock(side_effect=fast_nugen_post)
    gemini_client = AsyncMock()
    gemini_client.post = AsyncMock(side_effect=fast_gemini_post)

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", "mock-nugen-key"), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", "mock-nugen-model"), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", "mock-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._get_nugen_client", return_value=nugen_client), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=gemini_client):
        state = _make_state("rameswaram")
        await orchestrator.synthesize_response(state)

    assert state.synthesis_mode == "nugen"
    assert state.synthesis_model == "mock-nugen-model"
    assert state.recommendation == "LOW Risk Nugen wins order preference."


@pytest.mark.asyncio
async def test_guard_invalid_hedged_answer_rejected_and_slow_primary_wins(monkeypatch):
    """Verdict-guard-invalid hedged lite response is rejected; slow primary finishes validly and wins."""
    monkeypatch.setattr(orchestrator, "SYNTHESIS_HEDGE_DELAY_SECONDS", 0.06)

    async def mock_gemini_post(url, **kwargs):
        if "gemini-3.6-flash" in url:
            await asyncio.sleep(0.18)
            return _mock_response(
                200,
                json_body={"candidates": [{"content": {"parts": [{"text": "LOW Risk calm seas off Rameswaram."}]}}]},
            )
        # Hedged lite answers quickly, but fails _verdict_guard_ok (colour word GREEN)
        await asyncio.sleep(0.01)
        return _mock_response(
            200,
            json_body={"candidates": [{"content": {"parts": [{"text": "Overall verdict: GREEN today."}]}}]},
        )

    gemini_client = AsyncMock()
    gemini_client.post = AsyncMock(side_effect=mock_gemini_post)

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", ""), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", ""), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", "mock-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=gemini_client):
        state = _make_state("rameswaram", SafetyLevel.GREEN, "LOW")
        await orchestrator.synthesize_response(state)

    assert state.synthesis_mode == "gemini"
    assert state.synthesis_model == "gemini-3.6-flash"
    assert state.recommendation == "LOW Risk calm seas off Rameswaram."
    assert state.models_attempted == ["gemini-3.6-flash", "gemini-3.5-flash-lite"]


@pytest.mark.asyncio
async def test_cooldowns_respected_for_nugen_primary_and_hedge_lite(monkeypatch):
    """Cooled providers are skipped: cooled Nugen, cooled 3.6-flash, and cooled hedge lite."""
    monkeypatch.setattr(orchestrator, "SYNTHESIS_HEDGE_DELAY_SECONDS", 0.05)

    # 1. Cooled Nugen skipped; cooled 3.6-flash skipped -> lite runs directly without self-hedge
    nugen_client = AsyncMock()
    nugen_client.post = AsyncMock()
    gemini_calls = []

    async def mock_gemini_post(url, **kwargs):
        gemini_calls.append(url)
        return _mock_response(
            200,
            json_body={"candidates": [{"content": {"parts": [{"text": "LOW Risk direct lite advisory."}]}}]},
        )

    gemini_client = AsyncMock()
    gemini_client.post = AsyncMock(side_effect=mock_gemini_post)

    orchestrator._NUGEN_COOLDOWN_UNTIL = time.time() + 120.0
    orchestrator._GEMINI_MODEL_COOLDOWNS["gemini-3.6-flash"] = time.time() + 300.0

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", "mock-nugen-key"), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", "mock-nugen-model"), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", "mock-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._get_nugen_client", return_value=nugen_client), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=gemini_client):
        s1 = _make_state("rameswaram")
        await orchestrator.synthesize_response(s1)

    assert nugen_client.post.call_count == 0
    assert len(gemini_calls) == 1
    assert "gemini-3.5-flash-lite" in gemini_calls[0]
    assert s1.models_attempted == ["gemini-3.5-flash-lite"]
    assert s1.synthesis_model == "gemini-3.5-flash-lite"

    # 2. Cooled gemini-3.5-flash-lite must NOT be hedge-started even if primary exceeds hedge delay
    orchestrator._NUGEN_COOLDOWN_UNTIL = time.time() + 120.0
    orchestrator._GEMINI_MODEL_COOLDOWNS.clear()
    orchestrator._GEMINI_MODEL_COOLDOWNS["gemini-3.5-flash-lite"] = time.time() + 300.0
    gemini_calls.clear()

    async def slow_primary_post(url, **kwargs):
        gemini_calls.append(url)
        await asyncio.sleep(0.12)
        return _mock_response(
            200,
            json_body={"candidates": [{"content": {"parts": [{"text": "LOW Risk primary without cooled hedge."}]}}]},
        )

    gemini_client2 = AsyncMock()
    gemini_client2.post = AsyncMock(side_effect=slow_primary_post)

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", "mock-nugen-key"), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", "mock-nugen-model"), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", "mock-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._get_nugen_client", return_value=nugen_client), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=gemini_client2):
        s2 = _make_state("rameswaram")
        await orchestrator.synthesize_response(s2)

    assert len(gemini_calls) == 1
    assert "gemini-3.6-flash" in gemini_calls[0]
    assert s2.models_attempted == ["gemini-3.6-flash"]
    assert s2.synthesis_model == "gemini-3.6-flash"


@pytest.mark.asyncio
async def test_all_hedged_providers_hang_or_invalid_falls_back_to_template_within_cap(monkeypatch):
    """When primary and hedged lite both hang past stage budget, deterministic template_fallback returns."""
    monkeypatch.setattr(orchestrator, "SYNTHESIS_HEDGE_DELAY_SECONDS", 0.05)
    monkeypatch.setattr(orchestrator, "SYNTHESIS_STAGE_BUDGET_SECONDS", 0.30)
    monkeypatch.setattr(orchestrator, "SYNTHESIS_ATTEMPT_CAP_SECONDS", 0.25)
    monkeypatch.setattr(orchestrator, "MIN_SYNTHESIS_RETRY_BUDGET_SECONDS", 0.05)

    async def hanging_post(*args, **kwargs):
        await asyncio.sleep(5.0)
        return _mock_response(200)

    nugen_client = AsyncMock()
    nugen_client.post = AsyncMock(side_effect=hanging_post)
    gemini_client = AsyncMock()
    gemini_client.post = AsyncMock(side_effect=hanging_post)

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", "mock-nugen-key"), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", "mock-nugen-model"), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", "mock-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._get_nugen_client", return_value=nugen_client), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=gemini_client):
        t0 = time.perf_counter()
        state = _make_state("rameswaram")
        await orchestrator.synthesize_response(state)
        elapsed = time.perf_counter() - t0

    assert elapsed < 0.75
    assert state.synthesis_mode == "template_fallback"
    assert state.synthesis_model is None
    assert "Rameswaram" in state.recommendation
    assert "mock-nugen-model" in state.models_attempted
    assert "gemini-3.5-flash-lite" in state.models_attempted
    synth_trace = next(t for t in state.agent_traces if t.agent_name == "SynthesisExplainabilityAgent")
    assert synth_trace.input_payload["model"] == "deterministic_engine"


@pytest.mark.asyncio
async def test_worst_case_all_providers_slow_completes_within_8_2s_template():
    """With default 8s stage cap, 4s attempt caps, and 1.5s hedge delay, all-slow providers template in <=8.2s."""
    nugen_timeouts = []
    gemini_calls = []
    cancelled_count = 0

    async def slow_post(*args, **kwargs):
        nonlocal cancelled_count
        try:
            await asyncio.sleep(12.0)
        except asyncio.CancelledError:
            cancelled_count += 1
            raise
        return _mock_response(200)

    async def slow_nugen_post(url, **kwargs):
        nugen_timeouts.append(kwargs.get("timeout"))
        return await slow_post(url, **kwargs)

    async def slow_gemini_post(url, **kwargs):
        gemini_calls.append((url, kwargs.get("timeout")))
        return await slow_post(url, **kwargs)

    nugen_client = AsyncMock()
    nugen_client.post = AsyncMock(side_effect=slow_nugen_post)
    gemini_client = AsyncMock()
    gemini_client.post = AsyncMock(side_effect=slow_gemini_post)

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", "mock-nugen-key"), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", "mock-nugen-model"), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", "mock-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._get_nugen_client", return_value=nugen_client), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=gemini_client):
        t0 = time.perf_counter()
        state = _make_state("rameswaram")
        await orchestrator.synthesize_response(state)
        elapsed = time.perf_counter() - t0

    assert elapsed <= 8.2, f"Expected worst-case template fallback <=8.2s, took {elapsed:.2f}s"
    assert state.synthesis_mode == "template_fallback"
    assert state.synthesis_model is None
    assert "Rameswaram" in state.recommendation
    # Nugen (4s cap) + hedged lite at 1.5s (4s cap); no sequential 3rd attempt (gemini-3.6-flash) after hedge timeout
    assert nugen_timeouts == [pytest.approx(4.0, abs=0.05)]
    assert len(gemini_calls) == 1
    assert "gemini-3.5-flash-lite" in gemini_calls[0][0]
    assert gemini_calls[0][1] <= 4.0
    assert state.models_attempted == ["mock-nugen-model", "gemini-3.5-flash-lite"]
    assert cancelled_count == 2
    assert orchestrator._NUGEN_COOLDOWN_UNTIL > time.time()
    assert "gemini-3.5-flash-lite" in orchestrator._GEMINI_MODEL_COOLDOWNS
    synth_trace = next(t for t in state.agent_traces if t.agent_name == "SynthesisExplainabilityAgent")
    assert synth_trace.input_payload["model"] == "deterministic_engine"

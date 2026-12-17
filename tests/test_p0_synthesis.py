"""
P0 Synthesis Unblock Tests (Nugen & Gemini).
Verifies:
1. config.py defaults and fallbacks (NUGEN_MODEL_ID -> NUGEN_DEFAULT_MODEL, NUGEN_BASE_URL, GEMINI_MODEL='gemini-3.6-flash').
2. _call_nugen_synthesis uses NUGEN_BASE_URL, sets state.synthesis_model, logs non-200 bodies (<=200 chars) and timeouts/errors at WARNING.
3. _get_gemini_client timeout (GEMINI_SYNTHESIS_BUDGET_SECONDS, connect=6.0) and explicit timeout=per_model_timeout without 14s clamp.
4. _call_gemini_synthesis deduplicates [GEMINI_MODEL, 'gemini-3.5-flash-lite', 'gemini-3-flash-preview'] (max 2), uses x-goog-api-key header (no ?key= query param), records the answering model on state and in SynthesisExplainabilityAgent trace, and logs errors/timeouts/non-200 bodies at WARNING.
5. main.py sets the httpx logger level to WARNING.
"""

import asyncio
import importlib
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import backend.config as config
import backend.main  # noqa: F401 - ensures logging config runs
from backend.agents import orchestrator
from backend.agents.state import OrchestratorState
from backend.schemas.models import HarbourInfo, SafetyLevel, VesselType


def _make_state() -> OrchestratorState:
    return OrchestratorState(
        query="Where is the nearest PFZ near Rameswaram?",
        vessel_type=VesselType.COUNTRY_CRAFT,
        detected_language="en",
        harbour=HarbourInfo(
            id="rameswaram",
            name="Rameswaram Fishing Port",
            local_name="ராமேஸ்வரம்",
            lat=9.2881,
            lon=79.3129,
            state="Tamil Nadu",
            primary_language="ta",
        ),
        safety_status=SafetyLevel.GREEN,
        sea_venture_safety_index=18,
        risk_verdict="LOW",
    )


@pytest.fixture(autouse=True)
def reset_gemini_cooldown():
    orchestrator._GEMINI_MODEL_COOLDOWNS.clear()
    orchestrator._NUGEN_COOLDOWN_UNTIL = 0.0
    yield
    orchestrator._GEMINI_MODEL_COOLDOWNS.clear()
    orchestrator._NUGEN_COOLDOWN_UNTIL = 0.0


def test_config_nugen_fallback_base_url_and_gemini_default(monkeypatch):
    """Verify config fallbacks when reloaded with blank/overridden env values."""
    try:
        monkeypatch.setenv("NUGEN_MODEL_ID", "")
        monkeypatch.setenv("NUGEN_DEFAULT_MODEL", "aligned-fallback-model")
        monkeypatch.setenv("NUGEN_BASE_URL", "")
        monkeypatch.setenv("GEMINI_MODEL", "")
        reloaded = importlib.reload(config)

        assert reloaded.NUGEN_MODEL_ID == "aligned-fallback-model"
        assert reloaded.NUGEN_BASE_URL == "https://api.nugen.in/api/v3/inference/chat/completions"
        assert reloaded.GEMINI_MODEL == "gemini-3.6-flash"

        monkeypatch.setenv("NUGEN_MODEL_ID", "explicit-nugen-model")
        monkeypatch.setenv("NUGEN_BASE_URL", "https://custom.nugen.example/v3/chat")
        reloaded = importlib.reload(config)

        assert reloaded.NUGEN_MODEL_ID == "explicit-nugen-model"
        assert reloaded.NUGEN_BASE_URL == "https://custom.nugen.example/v3/chat"
    finally:
        monkeypatch.undo()
        importlib.reload(config)


def test_httpx_logger_set_to_warning():
    """Verify backend.main sets httpx logger to WARNING so URLs are not logged."""
    assert logging.getLogger("httpx").level == logging.WARNING


def test_get_gemini_client_timeout_configuration():
    """Verify _get_gemini_client uses GEMINI_SYNTHESIS_BUDGET_SECONDS and connect=6.0."""
    old_client = orchestrator._GEMINI_CLIENT
    orchestrator._GEMINI_CLIENT = None
    try:
        client = orchestrator._get_gemini_client()
        assert client.timeout.connect == 6.0
        assert client.timeout.read == orchestrator.GEMINI_SYNTHESIS_BUDGET_SECONDS
    finally:
        orchestrator._GEMINI_CLIENT = old_client


@pytest.mark.asyncio
async def test_nugen_uses_base_url_and_sets_synthesis_model(caplog):
    state = _make_state()
    mock_resp = MagicMock(spec=httpx.Response)
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "choices": [{"message": {"content": "Calm LOW Risk conditions off Rameswaram."}}],
        "confidence_score": 0.94,
    }

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", "test-nugen-key"), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", "model_aligned_test"), \
         patch("backend.agents.orchestrator.NUGEN_BASE_URL", "https://nugen.custom.endpoint/v3/chat"), \
         patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post, \
         caplog.at_level(logging.INFO):
        mock_post.return_value = mock_resp
        result = await orchestrator._call_nugen_synthesis(state, ["Evidence 1"])

    assert result == "Calm LOW Risk conditions off Rameswaram."
    assert state.synthesis_model == "model_aligned_test"
    assert mock_post.call_args.args[0] == "https://nugen.custom.endpoint/v3/chat"


@pytest.mark.asyncio
async def test_nugen_logs_non_200_and_httpx_timeout_at_warning(caplog):
    state = _make_state()
    long_body = "E" * 350
    mock_resp = MagicMock(spec=httpx.Response)
    mock_resp.status_code = 502
    mock_resp.text = long_body

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", "test-nugen-key"), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", "model_aligned_test"), \
         patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post, \
         caplog.at_level(logging.WARNING):
        mock_post.return_value = mock_resp
        res_502 = await orchestrator._call_nugen_synthesis(state, ["Evidence 1"])

        assert res_502 is None
        warn_msgs = [r.message for r in caplog.records if r.levelno == logging.WARNING]
        assert any("502" in m and ("E" * 200) in m and ("E" * 201) not in m for m in warn_msgs)

        caplog.clear()
        orchestrator._NUGEN_COOLDOWN_UNTIL = 0.0
        mock_post.side_effect = httpx.ReadTimeout("read timed out")
        res_to = await orchestrator._call_nugen_synthesis(state, ["Evidence 1"])
        assert res_to is None
        assert any(r.levelno == logging.WARNING and "timed out" in r.message for r in caplog.records)

        caplog.clear()
        orchestrator._NUGEN_COOLDOWN_UNTIL = 0.0
        mock_post.side_effect = RuntimeError("unexpected connection reset")
        res_err = await orchestrator._call_nugen_synthesis(state, ["Evidence 1"])
        assert res_err is None
        assert any(r.levelno == logging.WARNING and "unexpected connection reset" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_gemini_uses_header_deduplicates_models_no_14s_clamp_and_records_answering_model():
    state = _make_state()

    resp_404 = MagicMock(spec=httpx.Response)
    resp_404.status_code = 404
    resp_404.text = "Model not found"

    resp_200 = MagicMock(spec=httpx.Response)
    resp_200.status_code = 200
    resp_200.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": "Sea state is LOW Risk near Rameswaram."}]}}]
    }

    mock_client = AsyncMock()
    mock_client.post = AsyncMock(side_effect=[resp_404, resp_200])

    with patch("backend.agents.orchestrator.GEMINI_API_KEY", "secret-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=mock_client):
        result = await orchestrator._call_gemini_synthesis(state, ["Evidence 1"], max_synthesis_budget=20.0)

    assert result == "Sea state is LOW Risk near Rameswaram."
    assert state.synthesis_mode == "gemini"
    assert state.models_attempted == ["gemini-3.6-flash", "gemini-3.5-flash-lite"]
    assert state.synthesis_model == "gemini-3.5-flash-lite"

    # First call verifies no ?key= in URL, header auth, and 6.0s cap when fallback remains
    first_call = mock_client.post.call_args_list[0]
    assert "?key=" not in first_call.args[0]
    assert "gemini-3.6-flash:generateContent" in first_call.args[0]
    assert first_call.kwargs["headers"]["x-goog-api-key"] == "secret-gemini-key"
    assert first_call.kwargs["timeout"] == pytest.approx(6.0, abs=0.2)

    # Second call verifies fallback model is also hard-capped at 6.0s (no >6s hang)
    second_call = mock_client.post.call_args_list[1]
    assert "?key=" not in second_call.args[0]
    assert "gemini-3.5-flash-lite:generateContent" in second_call.args[0]
    assert second_call.kwargs["headers"]["x-goog-api-key"] == "secret-gemini-key"
    assert second_call.kwargs["timeout"] == pytest.approx(6.0, abs=0.2)


@pytest.mark.asyncio
async def test_gemini_deduplicates_when_gemini_model_is_flash_lite():
    state = _make_state()
    resp_404 = MagicMock(spec=httpx.Response)
    resp_404.status_code = 404
    resp_404.text = "Not found"

    resp_200 = MagicMock(spec=httpx.Response)
    resp_200.status_code = 200
    resp_200.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": "Advisory from preview model."}]}}]
    }

    mock_client = AsyncMock()
    mock_client.post = AsyncMock(side_effect=[resp_404, resp_200])

    with patch("backend.agents.orchestrator.GEMINI_API_KEY", "secret-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.5-flash-lite"), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=mock_client):
        result = await orchestrator._call_gemini_synthesis(state, ["Evidence 1"], max_synthesis_budget=8.0)

    assert result == "Advisory from preview model."
    assert state.models_attempted == ["gemini-3.5-flash-lite", "gemini-3-flash-preview"]
    assert state.synthesis_model == "gemini-3-flash-preview"


@pytest.mark.asyncio
async def test_synthesize_response_trace_records_actual_gemini_answering_model():
    state = _make_state()

    resp_404 = MagicMock(spec=httpx.Response)
    resp_404.status_code = 404
    resp_404.text = "Not found"

    resp_200 = MagicMock(spec=httpx.Response)
    resp_200.status_code = 200
    resp_200.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": "Safe LOW Risk fishing conditions."}]}}]
    }

    mock_client = AsyncMock()
    mock_client.post = AsyncMock(side_effect=[resp_404, resp_200])

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", ""), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", ""), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", "secret-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=mock_client):
        await orchestrator.synthesize_response(state)

    assert state.synthesis_mode == "gemini"
    assert state.synthesis_model == "gemini-3.5-flash-lite"
    synth_traces = [t for t in state.agent_traces if t.agent_name == "SynthesisExplainabilityAgent"]
    assert len(synth_traces) == 1
    assert synth_traces[0].input_payload["model"] == "gemini-3.5-flash-lite"
    assert "gemini-3.5-flash-lite" in synth_traces[0].output_summary
    assert "gemini-3.6-flash" not in synth_traces[0].output_summary


@pytest.mark.asyncio
async def test_gemini_logs_non_200_and_httpx_timeout_at_warning(caplog):
    state = _make_state()
    long_err = "G" * 350
    resp_503 = MagicMock(spec=httpx.Response)
    resp_503.status_code = 503
    resp_503.text = long_err

    mock_client = AsyncMock()
    mock_client.post = AsyncMock(side_effect=[resp_503, httpx.ConnectTimeout("connect timed out")])

    with patch("backend.agents.orchestrator.GEMINI_API_KEY", "secret-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=mock_client), \
         caplog.at_level(logging.WARNING):
        result = await orchestrator._call_gemini_synthesis(state, ["Evidence 1"], max_synthesis_budget=8.0)

    assert result is None
    assert state.synthesis_mode == "template_fallback"
    assert state.synthesis_model is None
    warn_msgs = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert any("503" in m and ("G" * 200) in m and ("G" * 201) not in m for m in warn_msgs)
    assert any("timed out" in m for m in warn_msgs)
    assert not any("secret-gemini-key" in m for m in warn_msgs)


@pytest.mark.asyncio
async def test_gemini_400_retry_preserves_header_and_timeout():
    state = _make_state()

    resp_400 = MagicMock(spec=httpx.Response)
    resp_400.status_code = 400
    resp_400.text = "thinkingConfig unsupported"

    resp_200 = MagicMock(spec=httpx.Response)
    resp_200.status_code = 200
    resp_200.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": "Safe LOW Risk retry result."}]}}]
    }

    mock_client = AsyncMock()
    mock_client.post = AsyncMock(side_effect=[resp_400, resp_200])

    with patch("backend.agents.orchestrator.GEMINI_API_KEY", "secret-gemini-key"), \
         patch("backend.agents.orchestrator.GEMINI_MODEL", "gemini-3.6-flash"), \
         patch("backend.agents.orchestrator._get_gemini_client", return_value=mock_client):
        result = await orchestrator._call_gemini_synthesis(state, ["Evidence 1"], max_synthesis_budget=8.0)

    assert result == "Safe LOW Risk retry result."
    assert state.synthesis_model == "gemini-3.6-flash"
    assert mock_client.post.call_count == 2
    retry_call = mock_client.post.call_args_list[1]
    assert "?key=" not in retry_call.args[0]
    assert retry_call.kwargs["headers"]["x-goog-api-key"] == "secret-gemini-key"
    assert "timeout" in retry_call.kwargs
    assert "thinkingConfig" not in retry_call.kwargs["json"]["generationConfig"]


@pytest.mark.asyncio
async def test_synthesize_response_clears_synthesis_model_when_verdict_guard_rejects():
    state = _make_state()

    # Nugen returns colour word "GREEN" which _verdict_guard_ok rejects
    nugen_resp = MagicMock(spec=httpx.Response)
    nugen_resp.status_code = 200
    nugen_resp.json.return_value = {
        "choices": [{"message": {"content": "Overall verdict: GREEN today."}}]
    }

    with patch("backend.agents.orchestrator.NUGEN_API_KEY", "test-nugen-key"), \
         patch("backend.agents.orchestrator.NUGEN_MODEL_ID", "model_aligned_test"), \
         patch("backend.agents.orchestrator.GEMINI_API_KEY", ""), \
         patch("httpx.AsyncClient.post", new_callable=AsyncMock, return_value=nugen_resp):
        await orchestrator.synthesize_response(state)

    assert state.synthesis_mode == "template_fallback"
    assert state.synthesis_model is None
    synth_traces = [t for t in state.agent_traces if t.agent_name == "SynthesisExplainabilityAgent"]
    assert synth_traces[0].input_payload["model"] == "deterministic_engine"


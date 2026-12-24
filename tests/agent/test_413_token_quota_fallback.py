"""A provider's per-minute token quota sent as HTTP 413 (Groq TPM) must reach the fallback chain.

The limit belongs to that provider, not to the model's window. A fresh turn (a cron job) has nothing
to compact, so overflow recovery alone ended it as failed while later providers had headroom.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from run_agent import AIAgent

_TPM_413 = (
    "Request too large for model `openai/gpt-oss-120b` in organization `org_123` service tier "
    "`on_demand` on tokens per minute (TPM): Limit 8000, Requested 16885, please reduce your "
    "message size and try again."
)
_FALLBACK = {"provider": "zai", "model": "glm-4.7", "base_url": "https://open.bigmodel.cn/api/coding/paas/v4"}


class _TokenQuota413(Exception):
    status_code = 413

    def __init__(self):
        super().__init__(_TPM_413)
        self.response = SimpleNamespace(headers={})
        self.body = {"error": {"message": _TPM_413, "type": "tokens", "code": "rate_limit_exceeded"}}


def _agent(chain):
    with (
        patch("tools.schemas.get_tool_definitions", return_value=[]),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI", return_value=MagicMock()),
    ):
        agent = AIAgent(
            api_key="primary-key-abcdef12", base_url="https://api.groq.com/openai/v1", provider="custom",
            model="openai/gpt-oss-120b", quiet_mode=True, skip_context_files=True, skip_memory=True,
            fallback_model=chain,
        )
    agent.client = MagicMock()
    return agent


def _run(agent, *, compacted, history=None):
    """One turn whose Groq calls 413 until the request is compacted; returns (result, models, compactions)."""
    models, compactions = [], []

    def api_call(_kwargs):
        models.append(agent.model)
        if agent.model == "openai/gpt-oss-120b" and not (compactions and compacted):
            raise _TokenQuota413()
        message = SimpleNamespace(content="done", tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")],
                               model=agent.model, usage=None)

    def compress(messages, system, **kwargs):
        compactions.append(kwargs.get("trigger"))
        return (messages[-1:] if compacted else messages), system

    client = MagicMock(api_key="fallback-key-abcdef12", base_url=_FALLBACK["base_url"],
                       _custom_headers=None, default_headers=None)
    with (
        patch.object(agent, "_interruptible_api_call", side_effect=api_call),
        patch.object(agent, "_compress_context", side_effect=compress),
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
        patch("agent.process_bootstrap.OpenAI", return_value=MagicMock()),
        patch("agent.turn_interrupt_exit.COMPRESSION_RETRY_PAUSE_S", 0),
        patch("agent.auxiliary_client.resolve_provider_client", return_value=(client, _FALLBACK["model"])),
        patch("hermes_cli.model_normalize.normalize_model_for_provider", side_effect=lambda m, p: m),
        patch("agent.model_metadata.get_model_context_length", return_value=200_000),
    ):
        result = agent.run_conversation("daily digest", conversation_history=history)
    return result, models, compactions


@pytest.mark.parametrize("compression_enabled", [True, False])
def test_fresh_turn_moves_to_the_next_provider(compression_enabled):
    agent = _agent([_FALLBACK])
    agent.compression_enabled = compression_enabled

    result, models, compactions = _run(agent, compacted=False)

    assert result["completed"] is True and result["final_response"] == "done"
    assert models == ["openai/gpt-oss-120b", "glm-4.7"]
    assert compactions == []


def test_without_a_fallback_the_history_is_still_compacted():
    agent = _agent([])
    agent.compression_enabled = True
    history = [{"role": "user", "content": "q" * 400}, {"role": "assistant", "content": "a" * 400}]

    result, models, compactions = _run(agent, compacted=True, history=history)

    assert result["completed"] is True and result["final_response"] == "done"
    assert models == ["openai/gpt-oss-120b"] * 2
    assert compactions == ["overflow"]

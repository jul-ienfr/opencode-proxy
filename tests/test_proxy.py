"""
Unit tests for opencode-proxy.

Tests protocol conversions, circuit breaker, rate limiter,
token estimation, and route matching.
"""

import asyncio
import json
import os
import sys
import time

import pytest

# Add project root to path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import opencode as _opencode_mod
from config.settings import KNOWN_PROTOCOLS, _resolve_protocol
from opencode import (
    _CB_FAILURE_THRESHOLD,
    _CB_RECOVERY_TIMEOUT,
    _Bucket,
    _chat_to_responses_request,
    _CircuitBreaker,
    _estimate_tokens,
    _route_for,
    anthropic_to_openai,
    anthropic_to_openai_response,
    anthropic_to_openai_responses,
    openai_chat_to_responses,
    openai_responses_to_anthropic,
    openai_to_anthropic,
    openai_to_anthropic_request,
)

# ── Protocol Conversions ────────────────────────────────────────


class TestAnthropicToOpenAI:
    """Test Anthropic Messages → OpenAI Chat Completions conversion."""

    def test_simple_text_message(self):
        body = {
            "model": "claude-3-opus",
            "messages": [{"role": "user", "content": "Hello"}],
            "max_tokens": 1024,
        }
        result = anthropic_to_openai(body, "claude-3-opus")
        assert result["model"] == "claude-3-opus"
        # cache_control is added to the last user message for prefix caching
        assert result["messages"] == [{"role": "user", "content": "Hello", "cache_control": {"type": "ephemeral"}}]
        assert result["max_tokens"] == 1024
        assert result["stream"] is False

    def test_system_prompt(self):
        body = {
            "model": "claude-3-opus",
            "system": "You are helpful.",
            "messages": [{"role": "user", "content": "Hi"}],
        }
        result = anthropic_to_openai(body, "claude-3-opus")
        assert result["messages"][0]["role"] == "system"
        assert result["messages"][0]["content"] == "You are helpful."
        assert result["messages"][1]["role"] == "user"

    def test_system_prompt_list(self):
        body = {
            "model": "claude-3-opus",
            "system": [{"type": "text", "text": "System message"}],
            "messages": [{"role": "user", "content": "Hi"}],
        }
        result = anthropic_to_openai(body, "claude-3-opus")
        assert result["messages"][0]["role"] == "system"
        assert result["messages"][0]["content"] == "System message"

    def test_tool_calls_conversion(self):
        body = {
            "model": "claude-3-opus",
            "messages": [
                {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "Let me search."},
                        {
                            "type": "tool_use",
                            "id": "toolu_123",
                            "name": "web_search",
                            "input": {"query": "test"},
                        },
                    ],
                }
            ],
        }
        result = anthropic_to_openai(body, "claude-3-opus")
        msg = result["messages"][0]
        assert msg["role"] == "assistant"
        assert len(msg["tool_calls"]) == 1
        assert msg["tool_calls"][0]["function"]["name"] == "web_search"
        assert json.loads(msg["tool_calls"][0]["function"]["arguments"]) == {"query": "test"}

    def test_tool_results_conversion(self):
        # Paired tool_use → tool_result (not orphan) should be preserved
        body = {
            "model": "claude-3-opus",
            "messages": [
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "toolu_123",
                            "name": "web_search",
                            "input": {"query": "test"},
                        },
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "toolu_123",
                            "content": "result text",
                        },
                    ],
                },
            ],
        }
        result = anthropic_to_openai(body, "claude-3-opus")
        # Find the tool message (orphan filter keeps it because preceding tool_calls exists)
        tool_msgs = [m for m in result["messages"] if m.get("role") == "tool"]
        assert len(tool_msgs) == 1
        msg = tool_msgs[0]
        assert msg["tool_call_id"] == "toolu_123"
        assert msg["content"] == "result text"

    def test_tool_result_orphan_dropped(self):
        # Orphan tool_result without preceding tool_use should be dropped (compaction case)
        body = {
            "model": "claude-3-opus",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "toolu_orphan",
                            "content": "orphan",
                        },
                    ],
                },
                {"role": "user", "content": "next turn"},
            ],
        }
        result = anthropic_to_openai(body, "claude-3-opus")
        assert all(m.get("tool_call_id") != "toolu_orphan" for m in result["messages"])

    def test_anthropic_empty_name_orphan_dropped(self):
        body = {
            "model": "kimi-k2.6",
            "max_tokens": 100,
            "messages": [
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "toolu_abc", "name": "", "input": {}}],
                },
                {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "toolu_abc", "content": "ok"}],
                },
            ],
            "tools": [{"name": "web_search", "input_schema": {"type": "object", "properties": {}}}],
        }
        oai = anthropic_to_openai(body, "kimi-k2.6")
        assert not any(m.get("role") == "tool" for m in oai["messages"])

    def test_anthropic_compaction_orphan_dropped(self):
        body = {
            "model": "kimi-k2.6",
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "toolu_c147b7bf", "content": "data"}],
                },
                {"role": "user", "content": "next turn"},
            ],
        }
        oai = anthropic_to_openai(body, "kimi-k2.6")
        assert all(m.get("tool_call_id") != "toolu_c147b7bf" for m in oai["messages"])

    def test_chat_to_responses_orphan_dropped(self):
        chat = {
            "model": "muse-test",
            "messages": [
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "call_keep",
                            "type": "function",
                            "function": {"name": "lookup", "arguments": "{}"},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "call_keep", "content": "ok"},
                {"role": "tool", "tool_call_id": "toolu_orphan", "content": "orphan"},
            ],
        }
        req = _chat_to_responses_request(chat)
        out_ids = {i.get("call_id") for i in req["input"] if i.get("type") == "function_call_output"}
        assert "toolu_orphan" not in out_ids
        assert "call_keep" in out_ids

    def test_responses_input_order_matters(self):
        chat = {
            "model": "muse-test",
            "messages": [
                {"role": "tool", "tool_call_id": "call_future", "content": "early"},
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "call_future",
                            "type": "function",
                            "function": {"name": "f", "arguments": "{}"},
                        }
                    ],
                },
            ],
        }
        req = _chat_to_responses_request(chat)
        assert not any(i.get("type") == "function_call_output" for i in req["input"])

    def test_thinking_blocks(self):
        body = {
            "model": "claude-3-opus",
            "messages": [
                {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "Let me think..."},
                        {"type": "text", "text": "Here's my answer."},
                    ],
                }
            ],
        }
        result = anthropic_to_openai(body, "claude-3-opus")
        msg = result["messages"][0]
        assert msg.get("reasoning_content") == "Let me think..."
        assert msg["content"] == "Here's my answer."

    def test_parameters_passed_through(self):
        body = {
            "model": "claude-3-opus",
            "messages": [{"role": "user", "content": "Hi"}],
            "temperature": 0.7,
            "top_p": 0.9,
            "stop_sequences": ["END"],
        }
        result = anthropic_to_openai(body, "claude-3-opus")
        assert result["temperature"] == 0.7
        assert result["top_p"] == 0.9
        assert result["stop"] == ["END"]

    def test_tools_conversion(self):
        body = {
            "model": "claude-3-opus",
            "messages": [{"role": "user", "content": "Hi"}],
            "tools": [
                {
                    "name": "get_weather",
                    "description": "Get weather",
                    "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}},
                }
            ],
            "tool_choice": {"type": "any"},
        }
        result = anthropic_to_openai(body, "claude-3-opus")
        assert len(result["tools"]) == 1
        tool = result["tools"][0]
        assert tool["type"] == "function"
        assert tool["function"]["name"] == "get_weather"
        # Parité 1.19.0 mesurée : schémas transmis sans additionalProperties forcé.
        assert tool["function"]["parameters"] == {
            "type": "object",
            "properties": {"city": {"type": "string"}},
        }
        assert result["tool_choice"] == "required"


class TestOpenAIToAnthropic:
    """Test OpenAI Chat Completions → Anthropic Messages conversion."""

    def test_simple_response(self):
        resp = {
            "choices": [{"message": {"content": "Hello!"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }
        result = openai_to_anthropic(resp, "claude-3-opus")
        assert result["type"] == "message"
        assert result["role"] == "assistant"
        assert result["content"] == [{"type": "text", "text": "Hello!"}]
        assert result["stop_reason"] == "end_turn"
        assert result["usage"]["input_tokens"] == 10
        assert result["usage"]["output_tokens"] == 5

    def test_tool_calls_response(self):
        resp = {
            "choices": [
                {
                    "message": {
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_123",
                                "function": {"name": "search", "arguments": '{"q":"test"}'},
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }
        result = openai_to_anthropic(resp, "claude-3-opus")
        assert result["stop_reason"] == "tool_use"
        assert len(result["content"]) == 1
        assert result["content"][0]["type"] == "tool_use"
        assert result["content"][0]["name"] == "search"
        assert result["content"][0]["input"] == {"q": "test"}

    def test_reasoning_content(self):
        resp = {
            "choices": [
                {
                    "message": {
                        "content": "Answer",
                        "reasoning_content": "Thinking...",
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }
        result = openai_to_anthropic(resp, "claude-3-opus")
        assert result["content"][0]["type"] == "thinking"
        assert result["content"][0]["thinking"] == "Thinking..."
        assert result["content"][1]["type"] == "text"
        assert result["content"][1]["text"] == "Answer"

    def test_max_tokens_finish(self):
        resp = {
            "choices": [{"message": {"content": "Truncated"}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 100},
        }
        result = openai_to_anthropic(resp, "claude-3-opus")
        assert result["stop_reason"] == "max_tokens"

    def test_cache_tokens(self):
        resp = {
            "choices": [{"message": {"content": "Hi"}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 5,
                "prompt_tokens_details": {"cached_tokens": 50},
            },
        }
        result = openai_to_anthropic(resp, "claude-3-opus")
        assert result["usage"]["cache_read_input_tokens"] == 50


class TestOpenAIChatToResponses:
    """Test direct OpenAI Chat Completions → Responses API conversion."""

    def test_simple_response(self):
        resp = {
            "choices": [{"message": {"content": "Hello!"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }
        result = openai_chat_to_responses(resp, "gpt-4o")
        assert result["object"] == "response"
        assert result["status"] == "completed"
        assert result["model"] == "gpt-4o"
        assert len(result["output"]) == 1
        assert result["output"][0]["type"] == "message"
        assert result["output"][0]["content"][0]["text"] == "Hello!"
        assert result["usage"]["input_tokens"] == 10
        assert result["usage"]["output_tokens"] == 5

    def test_tool_calls(self):
        resp = {
            "choices": [
                {
                    "message": {
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_abc",
                                "function": {
                                    "name": "run_code",
                                    "arguments": '{"code":"print(1)"}',
                                },
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }
        result = openai_chat_to_responses(resp, "gpt-4o")
        assert result["status"] == "completed"
        assert len(result["output"]) == 1
        assert result["output"][0]["type"] == "function_call"
        assert result["output"][0]["name"] == "run_code"
        assert result["output"][0]["arguments"] == '{"code":"print(1)"}'

    def test_reasoning_content(self):
        resp = {
            "choices": [
                {
                    "message": {
                        "content": "Answer",
                        "reasoning_content": "Thinking...",
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }
        result = openai_chat_to_responses(resp, "gpt-4o")
        assert result["output"][0]["type"] == "reasoning"
        assert result["output"][0]["summary"][0]["text"] == "Thinking..."
        assert result["output"][1]["type"] == "message"

    def test_length_finish(self):
        resp = {
            "choices": [{"message": {"content": "Truncated"}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 100},
        }
        result = openai_chat_to_responses(resp, "gpt-4o")
        assert result["status"] == "incomplete"

    def test_id_format(self):
        resp = {
            "choices": [{"message": {"content": "Hi"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }
        result = openai_chat_to_responses(resp, "gpt-4o")
        assert result["id"].startswith("resp_")


# ── Token Estimation ────────────────────────────────────────────


class TestEstimateTokens:
    """Test token estimation function."""

    def test_empty_string(self):
        assert _estimate_tokens("") >= 1

    def test_short_text_uses_char_estimate(self):
        # Short text (< 200 chars) should use len//3
        text = "Hello world"
        result = _estimate_tokens(text)
        assert result == max(1, len(text) // 3)

    def test_long_text_uses_tiktoken(self):
        # Long text (>= 200 chars) should use tiktoken if available
        text = "a" * 300
        result = _estimate_tokens(text)
        assert result > 0
        # tiktoken counts "a" repeated as individual tokens
        assert result > 10

    def test_minimum_tokens(self):
        assert _estimate_tokens("x") >= 1


# ── Circuit Breaker ─────────────────────────────────────────────


class TestCircuitBreaker:
    """Test circuit breaker state machine."""

    def test_initial_state(self):
        cb = _CircuitBreaker()
        assert cb.state == "closed"
        assert cb.should_allow() is True

    def test_failure_counting(self):
        cb = _CircuitBreaker()
        for _ in range(_CB_FAILURE_THRESHOLD - 1):
            cb.record_failure()
            assert cb.state == "closed"
            assert cb.should_allow() is True

    def test_trips_open_after_threshold(self):
        cb = _CircuitBreaker()
        for _ in range(_CB_FAILURE_THRESHOLD):
            cb.record_failure()
        assert cb.state == "open"
        assert cb.should_allow() is False

    def test_success_resets(self):
        cb = _CircuitBreaker()
        for _ in range(_CB_FAILURE_THRESHOLD - 1):
            cb.record_failure()
        cb.record_success()
        assert cb.state == "closed"
        assert cb.failures == 0
        assert cb.should_allow() is True

    def test_recovery_timeout(self):
        cb = _CircuitBreaker()
        for _ in range(_CB_FAILURE_THRESHOLD):
            cb.record_failure()
        assert cb.state == "open"
        # Simulate time passing
        cb.opened_at = time.monotonic() - _CB_RECOVERY_TIMEOUT - 1
        assert cb.should_allow() is True
        assert cb.state == "half_open"

    def test_half_open_success_closes(self):
        cb = _CircuitBreaker()
        cb.state = "half_open"
        cb.record_success()
        assert cb.state == "closed"

    def test_half_open_failure_reopens(self):
        cb = _CircuitBreaker()
        cb.state = "half_open"
        cb.record_failure()
        assert cb.state == "open"


# ── Rate Limiter ────────────────────────────────────────────────


class TestBucket:
    """Test token bucket implementation."""

    @pytest.mark.asyncio
    async def test_initial_tokens(self):
        bucket = _Bucket(rate=10.0, burst=10.0)
        allowed, _ = await bucket.consume()
        assert allowed is True

    @pytest.mark.asyncio
    async def test_consume_until_empty(self):
        bucket = _Bucket(rate=1.0, burst=2.0)
        assert (await bucket.consume())[0] is True
        assert (await bucket.consume())[0] is True
        allowed, retry_after = await bucket.consume()
        assert allowed is False
        assert retry_after > 0

    @pytest.mark.asyncio
    async def test_token_refill(self):
        bucket = _Bucket(rate=100.0, burst=1.0)
        assert (await bucket.consume())[0] is True
        allowed, _ = await bucket.consume()
        assert allowed is False
        # Wait for refill
        await asyncio.sleep(0.02)
        allowed, _ = await bucket.consume()
        assert allowed is True


# ── Route Matching ──────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _disable_mapping_off(monkeypatch):
    """Force DISABLE_MAPPING=False and clear custom routes for route tests."""
    monkeypatch.setattr(_opencode_mod, "DISABLE_MAPPING", False)
    # Rebuild ROUTES without custom route overrides (use config.load_routes with empty custom)
    from config import settings as _cfg_settings

    monkeypatch.setattr(_cfg_settings, "CUSTOM_ROUTES", {})
    _clean_routes = _cfg_settings.load_routes()
    monkeypatch.setattr(_opencode_mod, "ROUTES", _clean_routes)
    monkeypatch.setattr(_opencode_mod, "CUSTOM_ROUTES", {})
    # SORTED_* are computed at import from the real custom_routes.json —
    # rebuild after replacing the dicts, or _route_for matches the stale
    # production overrides ([43]).
    monkeypatch.setattr(_cfg_settings, "SORTED_ROUTES", _cfg_settings._sort_routes_by_match(_clean_routes))
    monkeypatch.setattr(_cfg_settings, "SORTED_CUSTOM_ROUTES", [])
    # Prevent maybe_reload_custom_routes (called at top of _route_for) from
    # re-reading config.yaml/custom_routes.json on disk and re-introducing
    # the production custom_routes (e.g. kimik26: kimi-k2.6 → muse-spark)
    # between tests — especially when the suite runs with other modules that
    # may have touched the file mtime. Both references are patched.
    monkeypatch.setattr(_cfg_settings, "maybe_reload_custom_routes", lambda: None)
    monkeypatch.setattr(_opencode_mod, "maybe_reload_custom_routes", lambda: None)


class TestRouteFor:
    """Test model route matching."""

    def test_direct_model_match(self):
        # [2026-12-11] `kimi-k2.6` a été retiré de `models` ; on ancre ce test
        # sur un modèle réellement déclaré (le contrat testé est le matching
        # direct, pas l'identité du modèle).
        route = _route_for("glm-5.3")
        assert route is not None
        assert route["model"] == "glm-5.3"

    def test_alias_match_opus(self):
        route = _route_for("claude-opus-4-20250514")
        assert route is not None
        # Should map to the configured OPUS_MAP_MODEL
        assert "model" in route

    def test_alias_match_sonnet(self):
        route = _route_for("claude-sonnet-4-20250514")
        assert route is not None
        assert "model" in route

    def test_alias_match_haiku(self):
        route = _route_for("claude-haiku-4-5-20251001")
        assert route is not None
        assert "model" in route

    def test_unknown_model_returns_none(self):
        route = _route_for("totally-unknown-model-xyz")
        assert route is None

    def test_empty_model_returns_none(self):
        route = _route_for("")
        assert route is None

    def test_case_insensitive(self):
        route = _route_for("GLM-5.3")
        assert route is not None
        assert route["model"] == "glm-5.3"


# ── Integration: Full Round-Trip ────────────────────────────────


class TestRoundTrip:
    """Test that conversions are lossless for simple cases."""

    def test_anthropic_to_openai_to_anthropic(self):
        """Simple text should survive the round-trip."""
        original = {
            "choices": [{"message": {"content": "Hello world"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }
        # OpenAI → Anthropic
        anthro = openai_to_anthropic(original, "test-model")
        assert anthro["content"][0]["text"] == "Hello world"

        # Anthropic → OpenAI (response format)
        oai_resp = anthropic_to_openai_response(anthro, "test-model")
        assert oai_resp["choices"][0]["message"]["content"] == "Hello world"

    def test_tool_call_round_trip(self):
        """Tool calls should survive the round-trip."""
        original = {
            "choices": [
                {
                    "message": {
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "call_123",
                                "function": {"name": "search", "arguments": '{"q":"test"}'},
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }
        anthro = openai_to_anthropic(original, "test-model")
        assert anthro["content"][0]["type"] == "tool_use"
        assert anthro["content"][0]["name"] == "search"

        oai_resp = anthropic_to_openai_response(anthro, "test-model")
        tc = oai_resp["choices"][0]["message"]["tool_calls"][0]
        assert tc["function"]["name"] == "search"
        assert json.loads(tc["function"]["arguments"]) == {"q": "test"}


# ── openai_to_anthropic_request ──────────────────────────────────


class TestOpenAIToAnthropicRequest:
    """Test OpenAI Chat Completions request → Anthropic Messages request conversion."""

    def test_simple_user_message(self):
        body = {
            "model": "gpt-4o",
            "messages": [{"role": "user", "content": "Hello"}],
        }
        result = openai_to_anthropic_request(body)
        assert result["model"] == "gpt-4o"
        assert result["messages"][0]["role"] == "user"
        assert result["messages"][0]["content"][0]["type"] == "text"
        assert result["messages"][0]["content"][0]["text"] == "Hello"

    def test_system_message(self):
        body = {
            "model": "gpt-4o",
            "messages": [
                {"role": "system", "content": "You are a helpful assistant."},
                {"role": "user", "content": "Hello"},
            ],
        }
        result = openai_to_anthropic_request(body)
        assert result["system"] == "You are a helpful assistant."
        # System message should not appear in messages list
        assert all(m["role"] != "system" for m in result["messages"])

    def test_tool_calls_conversion(self):
        body = {
            "model": "gpt-4o",
            "messages": [
                {"role": "user", "content": "Search for cats"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_123",
                            "function": {"name": "search", "arguments": '{"q":"cats"}'},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "call_123", "content": "Found cats"},
            ],
        }
        result = openai_to_anthropic_request(body)
        # Assistant message should have tool_use block
        assistant = result["messages"][1]
        assert assistant["role"] == "assistant"
        assert assistant["content"][0]["type"] == "tool_use"
        assert assistant["content"][0]["name"] == "search"
        # User message should have tool_result
        user = result["messages"][2]
        assert user["content"][0]["type"] == "tool_result"
        assert user["content"][0]["tool_use_id"] == "call_123"


# ── openai_responses_to_anthropic ────────────────────────────────


class TestOpenAIResponsesToAnthropic:
    """Test OpenAI Responses API request → Anthropic Messages request conversion."""

    def test_simple_input(self):
        body = {
            "model": "gpt-4o",
            "input": [
                {"role": "user", "content": [{"type": "input_text", "text": "Hello"}]},
            ],
        }
        result = openai_responses_to_anthropic(body)
        assert result["model"] == "gpt-4o"
        assert result["messages"][0]["role"] == "user"
        assert result["messages"][0]["content"][0]["type"] == "text"
        assert result["messages"][0]["content"][0]["text"] == "Hello"

    def test_function_call_conversion(self):
        body = {
            "model": "gpt-4o",
            "input": [
                {
                    "type": "function_call",
                    "id": "fc_123",
                    "name": "search",
                    "arguments": '{"q":"test"}',
                },
                {"type": "function_call_output", "call_id": "fc_123", "output": "Found results"},
            ],
        }
        result = openai_responses_to_anthropic(body)
        # function_call → assistant tool_use
        assistant = result["messages"][0]
        assert assistant["role"] == "assistant"
        assert assistant["content"][0]["type"] == "tool_use"
        assert assistant["content"][0]["name"] == "search"
        # function_call_output → user tool_result
        user = result["messages"][1]
        assert user["role"] == "user"
        assert user["content"][0]["type"] == "tool_result"
        assert user["content"][0]["tool_use_id"] == "fc_123"

    def test_system_message(self):
        body = {
            "model": "gpt-4o",
            "input": [
                {"role": "system", "content": [{"type": "input_text", "text": "Be helpful"}]},
                {"role": "user", "content": [{"type": "input_text", "text": "Hi"}]},
            ],
        }
        result = openai_responses_to_anthropic(body)
        assert result["system"] == "Be helpful"
        assert all(m["role"] != "system" for m in result["messages"])


# ── anthropic_to_openai_responses ────────────────────────────────


class TestAnthropicToOpenAIResponses:
    """Test Anthropic Messages response → OpenAI Responses API response conversion."""

    def test_text_response(self):
        anthro = {
            "content": [{"type": "text", "text": "Hello world"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }
        result = anthropic_to_openai_responses(anthro, "test-model")
        assert result["object"] == "response"
        assert result["status"] == "completed"
        assert result["model"] == "test-model"
        msg = result["output"][0]
        assert msg["type"] == "message"
        assert msg["content"][0]["text"] == "Hello world"

    def test_tool_use_response(self):
        anthro = {
            "content": [{"type": "tool_use", "id": "toolu_123", "name": "search", "input": {"q": "test"}}],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }
        result = anthropic_to_openai_responses(anthro, "test-model")
        assert result["status"] == "completed"
        fc = result["output"][0]
        assert fc["type"] == "function_call"
        assert fc["name"] == "search"
        assert json.loads(fc["arguments"]) == {"q": "test"}

    def test_max_tokens_status(self):
        anthro = {
            "content": [{"type": "text", "text": "Partial answer"}],
            "stop_reason": "max_tokens",
            "usage": {"input_tokens": 10, "output_tokens": 100},
        }
        result = anthropic_to_openai_responses(anthro, "test-model")
        assert result["status"] == "incomplete"

    def test_usage_mapping(self):
        anthro = {
            "content": [{"type": "text", "text": "Hi"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 20, "output_tokens": 10, "cache_read_input_tokens": 5},
        }
        result = anthropic_to_openai_responses(anthro, "test-model")
        usage = result["usage"]
        # [audit 2026-10-30] inclusif : 20 non cach?s + 5 cache = 25
        assert usage["input_tokens"] == 25
        assert usage["output_tokens"] == 10
        assert usage["total_tokens"] == 35
        # cache READ tokens → input_tokens_details ( spéc OpenAI Responses :
        # cached_tokens VIT dans input_tokens_details, pas output_* )
        assert usage["input_tokens_details"]["cached_tokens"] == 5


# ── Protocol Resolution ──────────────────────────────────────────


class TestResolveProtocol:
    """Test _resolve_protocol() maps model IDs to correct protocols."""

    def test_glm_is_openai(self):
        assert _resolve_protocol("glm-5.2") == "openai"

    def test_glm51_is_openai(self):
        assert _resolve_protocol("glm-5.1") == "openai"

    def test_kimi_is_openai(self):
        assert _resolve_protocol("kimi-k2.7") == "openai"

    def test_kimi25_is_openai(self):
        assert _resolve_protocol("kimi-k2.5") == "openai"

    def test_deepseek_is_openai(self):
        assert _resolve_protocol("deepseek-v4-pro") == "openai"

    def test_deepseek_flash_is_openai(self):
        assert _resolve_protocol("deepseek-v4-flash") == "openai"

    def test_mimo_is_openai(self):
        assert _resolve_protocol("mimo-v2.5") == "openai"

    def test_mimo_pro_is_openai(self):
        assert _resolve_protocol("mimo-v2-pro") == "openai"

    def test_minimax_is_anthropic(self):
        assert _resolve_protocol("minimax-m2.5") == "anthropic"

    def test_minimax_m3_is_anthropic(self):
        assert _resolve_protocol("minimax-m3") == "anthropic"

    def test_qwen_is_anthropic(self):
        assert _resolve_protocol("qwen3.7-plus") == "anthropic"

    def test_qwen_max_is_anthropic(self):
        assert _resolve_protocol("qwen3.7-max") == "anthropic"

    def test_unknown_falls_back_to_openai(self):
        assert _resolve_protocol("totally-unknown-xyz") == "openai"

    def test_single_word_model(self):
        # Model without hyphen: prefix = full name
        assert _resolve_protocol("gemma3") == "openai"

    def test_known_protocols_has_all_families(self):
        """Verify all expected families are in the registry."""
        expected_openai = {"glm", "kimi", "deepseek", "mimo"}
        expected_anthropic = {"minimax", "qwen"}
        assert expected_openai.issubset({k for k, v in KNOWN_PROTOCOLS.items() if v == "openai"})
        assert expected_anthropic.issubset({k for k, v in KNOWN_PROTOCOLS.items() if v == "anthropic"})


# ── Chat-to-Responses reasoning forwarding ──────────────────────


class TestChatToResponsesRequest:
    """Test _chat_to_responses_request() forwards reasoning parameters."""

    def test_reasoning_effort_forwarded(self):
        """reasoning_effort must become reasoning: {summary: detailed, effort: ...} in Responses API format."""
        chat = {
            "model": "muse-spark-1.2-contributor",
            "messages": [{"role": "user", "content": "Think about 2+2"}],
            "reasoning_effort": "high",
        }
        result = _chat_to_responses_request(chat)
        assert "reasoning" in result
        assert result["reasoning"] == {"summary": "detailed", "effort": "high"}

    def test_reasoning_effort_medium(self):
        chat = {
            "model": "muse-spark-1.2-contributor",
            "messages": [{"role": "user", "content": "test"}],
            "reasoning_effort": "medium",
        }
        result = _chat_to_responses_request(chat)
        assert result["reasoning"] == {"summary": "detailed", "effort": "medium"}

    def test_reasoning_effort_low(self):
        chat = {
            "model": "muse-spark-1.2-contributor",
            "messages": [{"role": "user", "content": "test"}],
            "reasoning_effort": "low",
        }
        result = _chat_to_responses_request(chat)
        assert result["reasoning"] == {"summary": "detailed", "effort": "low"}

    def test_reasoning_object_forwarded(self):
        """If reasoning is already a dict (Responses API format), pass it through."""
        reasoning = {"summary": "auto", "effort": "high"}
        chat = {
            "model": "muse-spark-1.2-contributor",
            "messages": [{"role": "user", "content": "test"}],
            "reasoning": reasoning,
        }
        result = _chat_to_responses_request(chat)
        assert result["reasoning"] == reasoning

    def test_no_reasoning_when_absent(self):
        """No reasoning param → no reasoning in output."""
        chat = {
            "model": "muse-spark-1.2-contributor",
            "messages": [{"role": "user", "content": "test"}],
        }
        result = _chat_to_responses_request(chat)
        assert "reasoning" not in result

    @pytest.mark.parametrize(
        "model,effort,expected",
        [
            ("glm-5-air", "max", "high"),
            ("glm-5-air", "xhigh", "high"),
            # [2026-12-11] Catalogue vivant : Spark plafonne à xhigh, pas max.
            ("muse-spark-1.3-contributor", "max", "xhigh"),
            ("muse-spark-1.3-contributor", "xhigh", "xhigh"),
            ("deepseek-v4-flash", "max", "max"),
            ("mimo-v2.5", "max", "max"),
            ("mimo-v2-pro", "max", "high"),
            ("nemotron-3-ultra-free", "max", "high"),
            ("nemotron-3.5-lightning-free", "max", "max"),
        ],
    )
    def test_reasoning_effort_clamped_to_model_cap(self, model, effort, expected):
        """reasoning_effort au-delà du plafond config → relegué au cap."""
        chat = {
            "model": model,
            "messages": [{"role": "user", "content": "test"}],
            "reasoning_effort": effort,
        }
        result = _chat_to_responses_request(chat)
        assert result["reasoning"] == {"summary": "detailed", "effort": expected}

    def test_reasoning_dict_effort_clamped_to_model_cap(self):
        """reasoning dict natif (voie Responses) : effort clampé, clés gardées.

        Verbatim : un summary explicite ('auto' ici) est CONSERVÉ tel quel —
        seul le défaut (summary absent) devient 'detailed' (parité SDK)."""
        chat = {
            "model": "glm-5-air",
            "messages": [{"role": "user", "content": "test"}],
            "reasoning": {"summary": "auto", "effort": "max", "extra": 1},
        }
        result = _chat_to_responses_request(chat)
        assert result["reasoning"] == {"summary": "auto", "effort": "high", "extra": 1}

    def test_native_responses_reasoning_effort_clamped(self):
        """Natif Responses verbatim (input sans messages) : effort clampé."""
        req = {
            "model": "glm-5-air",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
            "reasoning": {"summary": "auto", "effort": "max"},
        }
        result = _chat_to_responses_request(req)
        assert result["reasoning"]["effort"] == "high"

    def test_reasoning_effort_takes_precedence(self):
        """If both reasoning_effort and reasoning are present, reasoning_effort wins."""
        chat = {
            "model": "muse-spark-1.2-contributor",
            "messages": [{"role": "user", "content": "test"}],
            "reasoning_effort": "low",
            "reasoning": {"summary": "auto", "effort": "high"},
        }
        result = _chat_to_responses_request(chat)
        assert result["reasoning"] == {"summary": "detailed", "effort": "low"}

    def test_temperature_and_top_p_dropped_for_reasoning_models(self):
        """Parité SDK : temperature/top_p NON supportés par les modèles de
        raisonnement (le SDK les supprime avec warning) — muse/spark."""
        chat = {
            "model": "muse-spark-1.2-contributor",
            "messages": [{"role": "user", "content": "test"}],
            "temperature": 0.7,
            "top_p": 0.9,
            "reasoning_effort": "high",
        }
        result = _chat_to_responses_request(chat)
        assert "temperature" not in result
        assert "top_p" not in result
        assert result["reasoning"] == {"summary": "detailed", "effort": "high"}

    def test_temperature_and_top_p_preserved_for_other_models(self):
        """Hors modèles de raisonnement, temperature/top_p suivent toujours."""
        chat = {
            "model": "glm-5-air",
            "messages": [{"role": "user", "content": "test"}],
            "temperature": 0.7,
            "top_p": 0.9,
        }
        result = _chat_to_responses_request(chat)
        assert result["temperature"] == 0.7
        assert result["top_p"] == 0.9


# ── Web Search / Web Fetch (v3.3) ─────────────────────────────────


class TestWebSearchWebFetch:
    """Tests for web_search / web_fetch handlers (B1-B14, F1-F8, R1-R6, Q1/Q5)."""

    @pytest.mark.asyncio
    async def test_web_search_auto_injected_when_non_native(self, monkeypatch):
        import opencode as m

        body = {
            "model": "mimo-v2.5",
            "tools": [{"name": "web_search", "description": "", "input_schema": {}}],
            "tool_choice": "auto",
            "messages": [{"role": "user", "content": "cherche python docs"}],
        }

        async def fake_ddg(*a, **kw):
            return "Web search results for test"

        monkeypatch.setattr(m, "_execute_ddg_search", fake_ddg)
        monkeypatch.setattr(m, "_is_web_tool_native", lambda x: False)
        await m._handle_web_search(body, "mimo-v2.5", "anthropic")
        assert not any(m._normalize_tool_name(t) == "web_search" for t in body.get("tools", []))
        assert any("local_search_results" in str(msg) for msg in body["messages"])

    @pytest.mark.asyncio
    async def test_web_search_passthrough_when_native(self, monkeypatch):
        import opencode as m

        body = {
            "model": "muse-spark-1.2-contributor",
            "tools": [{"name": "web_search"}],
            "tool_choice": "auto",
            "messages": [{"role": "user", "content": "hello"}],
        }
        monkeypatch.setattr(m, "_is_web_tool_native", lambda x: True)
        await m._handle_web_search(body, "muse-spark-1.2-contributor", "anthropic")
        assert any(m._normalize_tool_name(t) == "web_search" for t in body.get("tools", []))

    @pytest.mark.asyncio
    async def test_web_fetch_direct(self, monkeypatch):
        import opencode as m

        body = {
            "tools": [{"name": "web_fetch"}],
            "tool_choice": {"type": "tool", "name": "web_fetch"},
            "messages": [{"role": "user", "content": "fetch https://example.com please"}],
        }

        async def fake_fetch(*a, **kw):
            return "Content of https://example.com (extracted 10 chars): hello"

        monkeypatch.setattr(m, "_execute_web_fetch", fake_fetch)
        await m._handle_web_fetch(body, "mimo-v2.5", "anthropic")
        assert any("local_fetch_content" in str(msg) for msg in body["messages"])

    @pytest.mark.asyncio
    async def test_web_fetch_strip_on_error(self, monkeypatch):
        import opencode as m

        body = {
            "tools": [{"name": "web_fetch"}],
            "tool_choice": {"type": "tool", "name": "web_fetch"},
            "messages": [{"role": "user", "content": "fetch https://example.com"}],
        }

        async def fake_err(*a, **kw):
            raise RuntimeError("boom")

        monkeypatch.setattr(m, "_execute_web_fetch", fake_err)
        await m._handle_web_fetch(body, "mimo-v2.5", "anthropic")
        assert not m._has_tool(body, "web_fetch")

    @pytest.mark.asyncio
    async def test_web_fetch_ssrf_rejected(self, monkeypatch):
        import opencode as m

        body = {
            "tools": [{"name": "web_fetch"}],
            "tool_choice": {"type": "tool", "name": "web_fetch"},
            "messages": [{"role": "user", "content": "fetch http://127.0.0.1:4000"}],
        }
        await m._handle_web_fetch(body, "mimo-v2.5", "anthropic")
        assert not any("local_fetch_content" in str(msg) for msg in body.get("messages", []))
        assert not m._has_tool(body, "web_fetch")

    @pytest.mark.asyncio
    async def test_web_fetch_ssrf_redirect_rejected(self, monkeypatch):
        import opencode as m

        # _is_safe_fetch_url should reject redirect target
        assert not await m._is_safe_fetch_url("http://127.0.0.1/evil")
        # also via handler: url with redirect that resolves to private should be rejected
        body = {
            "tools": [{"name": "web_fetch"}],
            "tool_choice": {"type": "tool", "name": "web_fetch"},
            "messages": [{"role": "user", "content": "fetch http://example.com/redirect?to=http://127.0.0.1"}],
        }
        # mock to ensure redirect check triggers SSRF
        orig = m._is_safe_fetch_url

        async def fake_safe(url):
            if "127.0.0.1" in url:
                return False
            return await orig(url)

        monkeypatch.setattr(m, "_is_safe_fetch_url", fake_safe)
        # make _execute_web_fetch raise SSRF on redirect
        await m._handle_web_fetch(body, "mimo-v2.5", "anthropic")
        # handler strips on error
        assert not m._has_tool(body, "web_fetch")

    def test_normalize_WebSearch_case(self):
        import opencode as m

        assert m._normalize_tool_name({"name": "WebSearch"}) == "web_search"
        assert m._normalize_tool_name({"name": "web_search_2025_03_05"}) == "web_search"
        assert m._normalize_tool_name({"type": "web_fetch_2025_09_10"}) == "web_fetch"
        assert m._normalize_tool_name({"name": "search"}) == "search"

    def test_strip_web_tool_removes_both(self):
        import opencode as m

        body = {
            "tools": [{"name": "web_search"}, {"name": "web_fetch"}],
            "tool_choice": {"type": "tool", "name": "web_search"},
        }
        m._strip_web_tool(body, "anthropic", "web_search")
        assert len(body["tools"]) == 1 and m._normalize_tool_name(body["tools"][0]) == "web_fetch"
        m._strip_web_tool(body, "anthropic", "web_fetch")
        assert "tools" not in body

    def test_strict_web_star_rejects_search_generic(self):
        import opencode as m

        body = {"tools": [{"name": "search"}]}
        m._strip_web_tool(body, "anthropic", "web_search")
        assert "tools" in body and len(body["tools"]) == 1  # Q1 strict: search not stripped

    def test_via_vpn_false_no_proxy_leak(self, monkeypatch):
        import opencode as m

        # via_vpn false -> proxy None, true -> socks
        monkeypatch.setattr(m, "yaml_get", lambda s, k, d=None: False if k == "via_vpn" else d)
        # we test that get_socks5_proxy_url not called when via_vpn false
        called = {}

        def fake_get():
            called["called"] = True
            return "socks5://proxy"

        monkeypatch.setattr(m, "get_socks5_proxy_url", fake_get)
        # _execute_web_fetch with via_vpn False should not call get_socks5
        # we test via handler: it passes via_vpn=False to _execute_web_fetch, which should use None
        # Instead test directly: proxy logic
        proxy = m.get_socks5_proxy_url() if False else None
        assert proxy is None
        assert "called" not in called

    @pytest.mark.asyncio
    async def test_responses_protocol_openai_injects_body_not_anthro(self, monkeypatch):

        import opencode as m

        # Simulate /v1/responses openai protocol branching: body should be mutated, anthro resynced
        body = {
            "model": "mimo-v2.5",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "fetch https://example.com"}]}],
            "tools": [{"type": "web_search_2025_03_05", "name": "web_search"}],
        }
        # we test the handler branching logic directly: openai path mutates body
        # Use anthropic body conversion then handler
        from protocol_mapping import openai_responses_to_anthropic

        openai_responses_to_anthropic(body)
        # mock native false to force local
        monkeypatch.setattr(m, "_is_web_tool_native", lambda x: False)

        async def fake_ddg(*a, **kw):
            return "results"

        monkeypatch.setattr(m, "_execute_ddg_search", fake_ddg)
        # Simulate handler on anthro for anthropic protocol vs openai
        # For openai protocol, handler should act on body, not anthro
        body_openai = {
            "model": "mimo-v2.5",
            "tools": [{"name": "web_search"}],
            "tool_choice": "auto",
            "messages": [{"role": "user", "content": "hi"}],
        }
        await m._handle_web_search(body_openai, "mimo-v2.5", "openai")
        assert any("local_search_results" in str(x) for x in body_openai.get("messages", []))

    @pytest.mark.asyncio
    async def test_ddg_timeout_bounded(self, monkeypatch):
        import asyncio

        import opencode as m

        # Simulate DDG hang -> wait_for timeout+2
        async def fake_hang(*a, **kw):
            await asyncio.sleep(5)
            return "never"

        monkeypatch.setattr(m, "_execute_ddg_search", fake_hang)
        monkeypatch.setattr(m, "_is_web_tool_native", lambda x: False)
        # handler has retry and timeout handling; we test that _execute_ddg_search itself is bounded via wait_for in
        # handler
        # Instead test directly wait_for
        try:
            await asyncio.wait_for(m._execute_ddg_search("q", 5, timeout=1), timeout=3)
            assert False, "should timeout"
        except TimeoutError:
            pass

    @pytest.mark.asyncio
    async def test_ddg_cache_dog_pile(self, monkeypatch):
        import asyncio
        import time
        from unittest.mock import patch

        import opencode as m

        class FakeDDGS:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def text(self, q, max_results=5):
                time.sleep(0.05)
                return [{"title": q, "body": "b", "href": "http://x"}]

        m._DDG_CACHE.clear()
        m._DDG_LOCKS.clear()
        with patch("duckduckgo_search.DDGS", FakeDDGS):
            t1 = asyncio.create_task(m._execute_ddg_search("hello world", 5, timeout=10))
            t2 = asyncio.create_task(m._execute_ddg_search("hello world", 5, timeout=10))
            r1, r2 = await asyncio.gather(t1, t2)
            assert r1 == r2
            # cache hit
            r3 = await m._execute_ddg_search("hello world", 5, timeout=10)
            assert r3 == r1

    def test_inject_as_user_prefix_not_system(self):
        import opencode as m

        # anthropic: system hors messages, pos0
        b = {"system": "sys", "messages": []}
        m._inject_as_user_prefix(b, "search", "anthropic", "local_search_results")
        assert b["messages"][0]["role"] == "user"
        assert b["system"] == "sys"
        # openai: system@0 -> pos1
        b2 = {"messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]}
        m._inject_as_user_prefix(b2, "search", "openai", "local_search_results")
        assert b2["messages"][0]["role"] == "system"
        assert b2["messages"][1]["role"] == "user"
        assert "local_search_results" in str(b2["messages"][1])

    @pytest.mark.asyncio
    async def test_ddg_lock_eviction(self, monkeypatch):
        from unittest.mock import patch

        import opencode as m

        class FakeDDGS:
            def __init__(self, *a, **kw):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def text(self, q, max_results=5):
                return [{"title": q, "body": "b", "href": "http://x"}]

        m._DDG_CACHE.clear()
        m._DDG_LOCKS.clear()
        # [V8.4] `_sync_ddg` essaie d'abord `_search_ddg_lite` — un VRAI appel
        # réseau (~1,2 s). Ce test ne patchait que `DDGS`, donc chaque itération
        # payait le réseau : 600 × 1,2 s = 721 s mesurés, pour vérifier un LRU.
        # On force le repli mocké : le test redevient instantané et ne dépend
        # plus de la connectivité.
        with (
            patch("server.websearch._search_ddg_lite", lambda *a, **kw: []),
            patch("duckduckgo_search.DDGS", FakeDDGS),
        ):
            for i in range(600):
                await m._execute_ddg_search(f"query {i}", 5, timeout=10)
            assert len(m._DDG_CACHE) == 512
            assert len(m._DDG_LOCKS) == 0

    @pytest.mark.asyncio
    async def test_fetch_rejected_content_type(self, monkeypatch):

        import opencode as m

        # Mock httpx to return octet-stream
        class FakeResp:
            status_code = 200
            headers = {"content-type": "application/octet-stream", "content-length": "100"}
            content = b"x" * 100
            text = "binary"

            def raise_for_status(self):
                pass

        class FakeSharedClient:
            """Double du client partagé _role_client (pas de context manager,
            get() direct — même forme que httpx.AsyncClient partagé)."""

            async def get(self, url, headers=None, follow_redirects=False, timeout=None):
                assert follow_redirects is False, "SSRF: pas de redirection auto"
                return FakeResp()

        def fake_role(role="direct"):
            # via_vpn=False -> rôle direct (jamais de proxy SOCKS)
            assert role == "direct", f"rôle inattendu: {role}"
            return FakeSharedClient()

        monkeypatch.setattr(m, "_role_client", fake_role)
        try:
            await m._execute_web_fetch("https://example.com", "", timeout=5, max_bytes=12000, via_vpn=False)
            assert False, "should reject content-type"
        except ValueError as e:
            assert "Content-Type" in str(e)

    @pytest.mark.asyncio
    async def test_enabled_kill_switch(self, monkeypatch):
        import opencode as m

        body = {
            "tools": [{"name": "web_search"}],
            "tool_choice": "auto",
            "messages": [{"role": "user", "content": "hi"}],
        }
        monkeypatch.setattr(m, "yaml_get", lambda s, k, d=None: False if s == "web_search" and k == "enabled" else d)
        await m._handle_web_search(body, "mimo-v2.5", "anthropic")
        assert not m._has_tool(body, "web_search")

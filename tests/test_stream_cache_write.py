"""[T014] `_finalize_stream_tokens` doit retourner `final_cache_write`."""

from __future__ import annotations

import threading

import opencode as oc


def test_finalize_stream_tokens_returns_cache_write():
    token_usage = {"m": {"input": 0, "output": 0, "cache": 0}}
    usage = {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "prompt_tokens_details": {
            "cached_tokens": 3,
            "cache_creation_tokens": 7,
        },
    }
    result = oc._finalize_stream_tokens(
        "m", 10, None, 5, 0, usage, token_usage, threading.Lock()
    )
    assert len(result) == 5
    final_in, final_out, final_cache, final_cache_write, _log_tag = result
    assert (final_in, final_out, final_cache, final_cache_write) == (10, 5, 3, 7)
    assert token_usage["m"]["cache_write"] == 7


def test_finalize_stream_tokens_without_usage_returns_zero_cache_write():
    token_usage = {"m": {"input": 0, "output": 0, "cache": 0}}
    result = oc._finalize_stream_tokens(
        "m", 10, None, 5, 0, None, token_usage, threading.Lock()
    )
    assert result[3] == 0

"""One usage frame per stream, including tool-call turns."""

from __future__ import annotations

import opencode as oc


USAGE = {"prompt_tokens": 11, "completion_tokens": 22, "total_tokens": 33}


def test_usage_chunk_is_detected_after_tool_call_stream():
    emitted = [
        {"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0}]}}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
        {"choices": [], "usage": USAGE},
    ]
    assert oc._forwarded_usage(emitted) is True
    assert oc._forwarded_usage(emitted[:2]) is False
    assert oc._forwarded_usage([]) is False


def test_non_usage_chunks_do_not_suppress_the_final_frame():
    emitted = [{"choices": [{"index": 0, "delta": {"content": "hi"}}]}]
    assert oc._forwarded_usage(emitted) is False

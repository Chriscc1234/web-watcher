"""The local model must be able to READ its prompt.

Found 2026-12-06 in Ollama's own log: the Watcher's chat prompt is ~10,000 tokens, no window
was requested, and Ollama cut it to its last 4,095 tokens (2,050 after the 0.40 update). The
instructions at the top were the part thrown away. These pin the fix."""

from __future__ import annotations

import logging
import pathlib

from web_watcher import llm

SRC = pathlib.Path(__file__).resolve().parent.parent / "web_watcher"


def test_one_window_for_every_text_caller():
    """Ollama reloads a model whenever the window changes, so the agent and the chat must
    ask for the same one."""
    from web_watcher import agent
    assert agent._AGENT_NUM_CTX == llm.LOCAL_NUM_CTX
    assert llm.LOCAL_NUM_CTX >= 16_384


def test_the_chat_prompt_fits_the_window_with_room_to_spare():
    """The fixed part of the Watcher's chat prompt (before watches, feed and history) has to
    leave room for those. If this fails the prompt grew: trim it or raise LOCAL_NUM_CTX."""
    from web_watcher.dashboard import server as S
    fixed = S._WATCHER_SYSTEM + S._CHAT_SYSTEM_BASE + S._CONVERSE_OVERRIDE
    assert len(fixed) // 4 < llm.LOCAL_NUM_CTX * 0.7
    assert len(S._EXTRACT_SYSTEM) // 4 < llm.LOCAL_NUM_CTX * 0.5


def test_no_direct_ollama_call_leaves_the_window_to_the_default():
    """Every module that posts to /api/chat itself must name a window."""
    for path in SRC.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "/api/chat" not in text or path.name == "gpu_detect.py":   # install-time probe
            continue
        assert "num_ctx" in text or "NUM_CTX" in text, f"{path.name} posts to Ollama with no window"


def test_ollama_is_addressed_by_ip_not_name():
    """'localhost' costs 2.1 s per new connection from Python on Windows (measured)."""
    for path in SRC.rglob("*.py"):
        assert "localhost:11434" not in path.read_text(encoding="utf-8"), path.name
    assert "127.0.0.1" in llm.OLLAMA_BASE


def test_a_truncated_prompt_is_reported_in_our_own_log(caplog):
    msgs = [{"role": "system", "content": "x" * 60_000}]          # ~15,000 tokens sent
    llm._ctx_warned_at.clear()
    with caplog.at_level(logging.WARNING, logger="web_watcher.llm"):
        llm._note_context_pressure("m1", msgs, fed=8_196, num_ctx=16_384)   # Ollama read half
    assert "dropped the START" in caplog.text
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="web_watcher.llm"):
        llm._note_context_pressure("m1", msgs, fed=8_196, num_ctx=16_384)   # not every call
        llm._note_context_pressure("m2", [{"role": "user", "content": "hi"}], fed=12,
                                   num_ctx=16_384)                            # a small prompt
    assert caplog.text == ""


def test_the_slow_audit_waits_for_a_quiet_chat(monkeypatch):
    """An 813-hour-overdue 72b review started mid-conversation and a chat message waited two
    minutes behind it. Chat activity is recorded, and the scheduler checks it BEFORE the
    overdue override can wave the review through."""
    import inspect as _stdlib_inspect
    from web_watcher import services
    monkeypatch.setattr(llm, "_last_chat_at", float("-inf"))    # restored after the test
    assert llm.seconds_since_chat() > 10 ** 6            # nobody has chatted: never blocks
    llm.note_chat_activity()
    assert llm.seconds_since_chat() < 5
    with llm.gpu_slot(priority=True):                    # a chat reply counts as activity too
        pass
    assert llm.seconds_since_chat() < 5
    src = _stdlib_inspect.getsource(services.ServiceManager._review_scheduler)
    assert src.index("seconds_since_chat") < src.index("overdue_by")
    assert services._REVIEW_CHAT_QUIET_S >= 600

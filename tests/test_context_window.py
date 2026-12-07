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


def test_an_offer_or_a_how_to_is_not_a_promise():
    """With its whole prompt in view the model explains and offers; the promise checks read
    that as 'creating a watch right now', escalated a no-op turn to two paid cloud calls and
    replaced a good answer with 'I meant to do that just now'. Real replies from 2026-12-06."""
    from web_watcher.dashboard import server as S
    offers = [
        "I'm here and ready to help. To set up a new watch, just tell me what you want to "
        "watch for and on which site. For example, 'watch for 4x4 trucks under $10k on "
        "Craigslist Seattle'. Then I'll create the watch for you.",
        "You're welcome! If you need any help setting up watches or have any questions, "
        "feel free to ask. I'm here to help.",
        "Would you like me to set up a watch for that?",
    ]
    for reply in offers:
        assert not S._promises_action(reply, S._COMMIT_RE), reply
        assert not S._promises_action(reply, S._CLAIMS_SETUP_NOW_RE), reply
    promises = [
        "Sure, I'll set up a watch for vehicles priced under $10,000 near Burlington.",
        "Setting up a Miata watch under $8k near Anacortes now.",
        "Got it. I'll set up the watch to use a logged-in Facebook account. Sound good?",
    ]
    for reply in promises:
        assert S._promises_action(reply, S._COMMIT_RE), reply
    assert S._promises_action("Sure thing! I'm setting up that watch on Craigslist now.",
                              S._CLAIMS_SETUP_NOW_RE)


def test_the_agents_own_prompt_is_budgeted_below_the_window():
    """Found in Ollama's log by the local-AI session: agent prompts on Facebook reached
    16,001 tokens of a 16,384 window - one step more and only the last half would be kept.
    Every link carried its full address; Facebook's are ~150 characters of tracking each."""
    from web_watcher import agent
    assert agent._AGENT_PROMPT_BUDGET < agent._AGENT_NUM_CTX * 0.8
    fb = ("https://www.facebook.com/marketplace/item/1046492681300682/?ref=search&referral_code"
          "=null&referral_story_type=post&tracking=browse_serp%3A7f2c1c2e-6f7b-4b1e-9a0d")
    assert agent._short_href(fb) == "facebook.com/marketplace/item/1046492681300682/"
    assert agent._short_href("https://skagit.craigslist.org/search/boo?query=macgregor") == \
        "skagit.craigslist.org/search/boo?query=macgregor"          # a short query is kept
    assert agent._short_href("") == ""

    links = [{"index": i, "tag": "a", "type": "", "label": f"2009 Honda Civic number {i}, $4,500",
              "href": fb, "inViewport": i < 12, "value": "", "focused": False} for i in range(60)]
    text = agent._elements_text(links)
    assert "referral_code" not in text
    assert agent._est_tokens(text) < 3_500               # sixty links used to be ~9,000 tokens
    assert "[59] LINK" in text                           # indexes are untouched


# ── sharing the graphics card ───────────────────────────────────────────────────────────

def test_every_ollama_call_lets_go_of_the_card_quickly():
    """Ollama keeps a model 5 minutes after each use unless told otherwise; with a watch
    checking every 5 minutes that meant always. An explicit keep_alive sticks to the LOADED
    model (later calls without one inherit it - measured on 0.40.21 by the local-AI
    session), but the 5-minute default returns whenever a call WITHOUT one is the call that
    loads the model: first use, or a reload after an eviction or a window change. Any of
    our calls can be that call, so every one of them sends it."""
    import re
    assert llm.LOCAL_KEEP_ALIVE == "60s"
    for path in SRC.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if path.name in ("gpu_detect.py",):            # install-time probe
            continue
        for m in re.finditer(r'"stream":\s*False', text):
            window = text[m.start():m.start() + 200]
            assert "keep_alive" in window, f"{path.name}: an Ollama payload has no keep_alive"
        for value in re.findall(r'"keep_alive":\s*"([^"]+)"', text):
            assert value == llm.LOCAL_KEEP_ALIVE, f"{path.name}: keep_alive {value!r} disagrees"


class _Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_a_background_check_waits_while_someone_else_is_using_the_card():
    c = _Clock()
    # Another project's model is used again every poll for 2 minutes, then goes quiet.
    def theirs():
        stamp = int(min(c.t, 120) // 15)
        return {"gemma4:12b": f"exp-{stamp}"}
    waited = llm.yield_gpu({"qwen2.5:14b"}, sleep=c.sleep, clock=c.now, foreign=theirs,
                           other_mb=lambda: 900)
    assert 170 <= waited <= 200          # ~2 min of their work + 60 s of quiet, then we go


def test_nobody_else_means_no_wait_and_a_wait_is_always_bounded():
    c = _Clock()
    assert llm.yield_gpu({"qwen2.5:14b"}, sleep=c.sleep, clock=c.now, foreign=lambda: {},
                         other_mb=lambda: 1200) == 0
    # A model that is loaded but untouched is idle: one minute of looking, then go.
    c = _Clock()
    assert llm.yield_gpu({"qwen2.5:14b"}, sleep=c.sleep, clock=c.now,
                         foreign=lambda: {"bge-m3": "same"}, other_mb=lambda: 0) <= 75
    # Someone who never stops does not starve the watch.
    c = _Clock()
    busy = lambda: {"gemma4:12b": f"exp-{c.t}"}
    assert llm.yield_gpu({"qwen2.5:14b"}, sleep=c.sleep, clock=c.now, foreign=busy,
                         other_mb=lambda: 0) <= llm._COURTESY_MAX_S + 15
    # A game or speech-to-text holding the card (not Ollama) is waited for too, a bit longer.
    c = _Clock()
    assert llm._COURTESY_MAX_S < llm.yield_gpu(
        {"qwen2.5:14b"}, sleep=c.sleep, clock=c.now, foreign=lambda: {},
        other_mb=lambda: 9000) <= llm._OTHER_PROGRAM_MAX_S + 15


def test_our_own_models_are_not_someone_else():
    from web_watcher.config import AppConfig
    cfg = AppConfig()
    cfg.models.text_model, cfg.models.vision_model = "qwen2.5:14b", "qwen2.5vl:7b"
    own = llm.own_local_models(cfg)
    assert {"qwen2.5:14b", "qwen2.5vl:7b", "qwen3:14b", "qwen2.5:72b"} <= own
    assert "gemma4:12b" not in own and "bge-m3" not in own


def test_a_parked_model_costs_one_minute_once_not_before_every_check():
    """Another project keeps its models loaded for 24 hours. Their expiry never moves, so
    they are idle - but the check re-learned that for a full minute before EVERY check."""
    memory = {}
    parked = lambda: {"gemma4:12b": "2026-12-07T19:00:00", "bge-m3": "2026-12-07T19:00:00"}
    c = _Clock()
    first = llm.yield_gpu({"qwen2.5:14b"}, sleep=c.sleep, clock=c.now, foreign=parked,
                          other_mb=lambda: 0, memory=memory)
    assert 60 <= first <= 75                       # the first time: watch it for a minute
    c.sleep(300)                                   # ...five minutes later, the next check
    assert llm.yield_gpu({"qwen2.5:14b"}, sleep=c.sleep, clock=c.now, foreign=parked,
                         other_mb=lambda: 0, memory=memory) == 0
    # The moment it is used again, the courtesy is back.
    used = lambda: {"gemma4:12b": f"moving-{int(c.t // 15)}", "bge-m3": "2026-12-07T19:00:00"}
    assert llm.yield_gpu({"qwen2.5:14b"}, sleep=c.sleep, clock=c.now, foreign=used,
                         other_mb=lambda: 0, memory=memory) >= 60


def test_a_halved_prompt_is_recognised_exactly(caplog):
    """Ollama 0.40.21 feeds a cut prompt exactly half the window plus 2 tokens."""
    msgs = [{"role": "system", "content": "x" * 44_000}]          # ~11,000 tokens sent
    llm._ctx_warned_at.clear()
    with caplog.at_level(logging.WARNING, logger="web_watcher.llm"):
        llm._note_context_pressure("m9", msgs, fed=16_384 // 2 + 2, num_ctx=16_384)
    assert "dropped the START" in caplog.text

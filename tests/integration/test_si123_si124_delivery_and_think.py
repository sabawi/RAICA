#!/usr/bin/env python3
"""Regression tests for SI-123 (sandboxed_executor placeholder false positive) and
SI-124 (OllamaProvider.generate_stream <think> leak, concurrent state race, param_map
think levels, extract_json_object defense-in-depth, and coding_agent SDK think coercion).

Run:  venv/bin/python3 tests/integration/test_si123_si124_delivery_and_think.py
"""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if REPO not in sys.path:
    sys.path.insert(0, REPO)


def _async_iter(lines):
    async def gen():
        for ln in lines:
            yield ln
    return gen()


def _fake_ollama_session(ndjson_lines, captured_payloads=None):
    resp = MagicMock()
    resp.status = 200
    resp.content = _async_iter([json.dumps(x).encode("utf-8") + b"\n" for x in ndjson_lines])
    resp.__aenter__ = AsyncMock(return_value=resp)
    resp.__aexit__ = AsyncMock(return_value=False)

    session = MagicMock()

    def _post(url, json=None, headers=None):
        if captured_payloads is not None:
            captured_payloads.append((url, json))
        return resp

    session.post = MagicMock(side_effect=_post)
    return session


async def test_si123_real_report_with_citations_never_treated_as_placeholder():
    """Prevents SI-123: a 115KB Deep Research Markdown report containing `[Title](URL)`
    citations that mention 'comprehensive' and 'report' on one line previously matched
    greedy `r'\\[.*comprehensive.*report.*\\]'`, silently skipping .html creation (deferred)
    and replacing the .pdf with canned 'Comprehensive Stock Analysis Report' boilerplate."""
    from user_tools.sandboxed_executor import SandboxedExecutorTool

    tool = SandboxedExecutorTool()
    with tempfile.TemporaryDirectory() as tmp:
        working = Path(tmp)
        real_report = (
            "# The History of Jazz in America\n\n"
            "Scholarly histories including [NEA Research Report 31](https://example.org/nea) "
            "offer a comprehensive historical report on jazz, as noted in "
            "[Oxford Companion](https://example.org/ox).\n\n"
            + ("Paragraph about Louis Armstrong, Duke Ellington, and Miles Davis. " * 25)
        )
        # 1. Without _authoritative_content, a real >500-char document must NOT trip smart detection.
        res_html = await tool._smart_report_detection(
            {"action": "create_file", "filename": "jazz_report.html", "content": real_report},
            working,
        )
        assert res_html is None, f"Real report falsely matched placeholder detection: {res_html}"

        res_pdf = await tool._smart_report_detection(
            {"action": "create_file", "filename": "jazz_report.pdf", "content": real_report},
            working,
        )
        assert res_pdf is None, f"Real PDF report falsely matched placeholder detection: {res_pdf}"

        # 2. Even a short real report (<500 chars) with two citations + prose must NOT match.
        short_real = (
            "See [Report A](https://a.example) for a comprehensive summary and "
            "[Report B](https://b.example) for the full report."
        )
        res_short = await tool._smart_report_detection(
            {"action": "create_file", "filename": "brief.html", "content": short_real},
            working,
        )
        assert res_short is None, f"Short prose with two links falsely matched placeholder: {res_short}"

        # 3. Authoritative post-LLM delivery content must NEVER trigger smart detection even if stub-like.
        res_auth = await tool._smart_report_detection(
            {
                "action": "create_file",
                "filename": "auth.html",
                "content": "[Comprehensive report]",
                "_authoritative_content": True,
            },
            working,
        )
        assert res_auth is None, f"Authoritative delivery content was intercepted: {res_auth}"

        # 4. A genuine whole-body placeholder stub (without _authoritative_content) still triggers.
        res_stub = await tool._smart_report_detection(
            {
                "action": "create_file",
                "filename": "stub.html",
                "content": "[Complete HTML formatted content here]",
            },
            working,
        )
        assert res_stub is not None and res_stub.get("deferred") is True, (
            f"Genuine placeholder stub was not deferred: {res_stub}"
        )


async def test_si124_ollama_stream_excludes_thinking_and_is_concurrency_safe():
    """Prevents SI-124: OllamaProvider.generate_stream must NEVER re-inline Ollama's
    `thinking` field as `<think>...</think>` into RAICA's response stream or context,
    must honor `max_tokens`, normalize `think='xhigh' -> 'max'`, and stay safe under
    concurrent streams (no shared self._thinking_started state)."""
    from llm_providers.ollama import OllamaProvider

    provider = OllamaProvider({
        "model": "deepseek-v4.1-flash:1214-cloud",
        "base_url": "http://127.0.0.1:11434",
        "think": "xhigh",
        "max_tokens": 16384,
        "context_window_size": 200000,
    })
    assert not hasattr(provider, "_thinking_started")

    captured = []
    ndjson = [
        {"thinking": "Let me reason about { \"wrong\": 1 } first...", "done": False},
        {"thinking": " More hidden reasoning.", "done": False},
        {"response": "{\"deliverable\": ", "done": False},
        {"response": "\"pdf\"}", "done": False},
        {"response": "", "done": True, "done_reason": "stop"},
    ]

    with patch.object(provider, "_get_session", new=AsyncMock(return_value=_fake_ollama_session(ndjson, captured))):
        chunks = [c async for c in provider.generate_stream("Return JSON", "deepseek-v4.1-flash:1214-cloud", max_tokens=4000)]

    out = "".join(chunks)
    assert out == '{"deliverable": "pdf"}', f"Unexpected stream output: {out!r}"
    assert "<think>" not in out and "</think>" not in out
    assert not hasattr(provider, "_thinking_started")
    assert len(captured) == 1
    url, payload = captured[0]
    assert url.endswith("/api/generate")
    assert payload["think"] == "max", f"Expected xhigh -> max, got {payload['think']!r}"
    assert payload["options"]["num_predict"] == 4000, f"max_tokens dropped: {payload['options']}"

    # Concurrent think=True test on ONE shared OllamaProvider instance (interleaved streams,
    # proving zero shared _thinking_started race and zero <think> leak with think=True ON).
    shared = OllamaProvider({
        "model": "deepseek-v4.1-flash:1214-cloud",
        "base_url": "http://127.0.0.1:11434",
        "think": True,
        "max_tokens": 16384,
        "context_window_size": 200000,
    })
    assert not hasattr(shared, "_thinking_started")
    concurrent_payloads = []
    stream_a = [
        {"thinking": "Stream A secret thought {\"bogus\": true}", "done": False},
        {"response": "{\"stream\": \"A\", \"ok\": true}", "done": False},
        {"response": "", "done": True, "done_reason": "stop"},
    ]
    stream_b = [
        {"thinking": "Stream B secret thought [1, 2, 3]", "done": False},
        {"response": "Clean answer B", "done": False},
        {"response": "", "done": True, "done_reason": "stop"},
    ]

    def _delayed_session():
        idx = {"n": 0}
        streams = [stream_a, stream_b]

        class _MultiResp:
            status = 200
            def __init__(self, lines):
                self._lines = lines
                async def _gen():
                    for item in lines:
                        await asyncio.sleep(0.01)
                        yield (json.dumps(item) + "\n").encode("utf-8")
                self.content = _gen()
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False

        class _MultiSess:
            def post(self, url, json=None, headers=None, timeout=None):
                concurrent_payloads.append((url, json))
                lines = streams[idx["n"]]
                idx["n"] += 1
                return _MultiResp(lines)

        return _MultiSess()

    async def _collect(prompt_text):
        return "".join([c async for c in shared.generate_stream(prompt_text, "deepseek-v4.1-flash:1214-cloud", max_tokens=2000)])

    with patch.object(shared, "_get_session", new=AsyncMock(return_value=_delayed_session())):
        out_a, out_b = await asyncio.gather(_collect("Return JSON A"), _collect("Return text B"))

    assert out_a == '{"stream": "A", "ok": true}', f"Stream A polluted: {out_a!r}"
    assert out_b == "Clean answer B", f"Stream B polluted: {out_b!r}"
    assert "<think>" not in out_a and "</think>" not in out_a
    assert "<think>" not in out_b and "</think>" not in out_b
    assert json.loads(out_a) == {"stream": "A", "ok": True}
    assert not hasattr(shared, "_thinking_started")
    assert len(concurrent_payloads) == 2
    assert all(p["think"] is True for _, p in concurrent_payloads), f"Expected think=True on wire: {concurrent_payloads}"


def test_si124_param_map_and_extract_json_defense():
    """Prevents SI-124 regressions in param_map think normalization and extract_json_object
    when inline <think> tags contain curly braces."""
    from llm_providers import param_map
    from research.engine import extract_json_object

    for raw, expected in [
        (False, False),
        (True, True),
        ("false", False),
        ("off", False),
        ("none", False),
        ("disable", False),
        ("low", "low"),
        ("medium", "medium"),
        ("high", "high"),
        ("max", "max"),
        ("xhigh", "max"),
    ]:
        payload = {}
        param_map.apply_to_payload("ollama", payload, {"think": raw}, where="test")
        assert payload["think"] == expected, f"think={raw!r} -> {payload['think']!r} != {expected!r}"

    # Inline <think> containing misleading braces before real JSON must not break extraction.
    polluted = '<think>\nThe schema expects {"foo": "bar"} so I will output valid JSON.\n</think>\n{"deliverable": "html", "ok": true}'
    parsed = extract_json_object(polluted)
    assert parsed == {"deliverable": "html", "ok": True}, f"Bad parse: {parsed}"

    # Unclosed truncated <think> containing braces must fail cleanly rather than parsing thought braces.
    truncated = '<think>\nMaybe {"fake": true} ...'
    raised = False
    try:
        extract_json_object(truncated)
    except Exception:
        raised = True
    assert raised, "Unclosed <think> should not have yielded inner fake JSON"


def test_si124_coding_agent_think_bool_coercion():
    """Prevents SI-124: agents/coding_agent/llm_client.py must coerce string think levels
    ('max', 'high', 'false', 'off') to bool before calling ollama.Client.chat()."""
    from agents.coding_agent.llm_client import CodeGenLLMClient

    client_obj = object.__new__(CodeGenLLMClient)
    client_obj._format_thinking = lambda content, reasoning, start_time: content

    seen_think = []

    class FakeOllamaClient:
        def chat(self, **kwargs):
            seen_think.append(kwargs.get("think"))
            return {"message": {"content": "print(1)"}, "done_reason": "stop"}

    for raw_val, expected_bool in [("max", True), ("high", True), ("false", False), ("off", False), (False, False)]:
        res = client_obj._call_ollama(
            FakeOllamaClient(),
            "write print(1)",
            {"model": "deepseek-v4.1-flash:1214-cloud", "think": raw_val},
        )
        assert res.success, f"Failed for think={raw_val!r}: {res.error}"
        assert seen_think[-1] is expected_bool, f"Expected bool {expected_bool!r} for {raw_val!r}, got {seen_think[-1]!r}"


async def test_arbitrator_and_tool_calling_wire_num_ctx_not_8192():
    """Producer-consumer wire check: OllamaProvider built from real config sends configured
    options.num_ctx (>= 65536) on both arbitrator (generate_stream) and tool_calling (generate_tools)."""
    import yaml
    from llm_providers.ollama import OllamaProvider

    with open(os.path.join(REPO, "config", "llm_config.yaml")) as fh:
        cfg = yaml.safe_load(fh)

    arb_cfg = dict(cfg["arbitrator"]["config"])
    tool_cfg = dict(cfg["llm"]["tool_calling"]["config"])
    assert arb_cfg.get("context_window_size", 0) >= 65536, f"Bad arbitrator context_window_size: {arb_cfg}"
    assert tool_cfg.get("context_window_size", 0) >= 65536, f"Bad tool_calling context_window_size: {tool_cfg}"

    # Verify arbitrator wire payload via generate_stream
    arb_provider = OllamaProvider(arb_cfg)
    arb_captured = []
    arb_ndjson = [{"response": '{"tasks": []}', "done": True, "done_reason": "stop"}]
    with patch.object(arb_provider, "_get_session", new=AsyncMock(return_value=_fake_ollama_session(arb_ndjson, arb_captured))):
        out = "".join([c async for c in arb_provider.generate_stream("validate", arb_cfg["model"], max_tokens=4096)])
    assert out == '{"tasks": []}'
    assert arb_captured[0][1]["options"]["num_ctx"] == arb_cfg["context_window_size"]
    assert arb_captured[0][1]["options"]["num_ctx"] != 8192

    # Verify tool_calling wire payload via generate_tools
    tool_provider = OllamaProvider(tool_cfg)
    tool_captured = []

    class FakeChatResp:
        status = 200
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def json(self):
            return {"message": {"role": "assistant", "content": "", "tool_calls": []}, "done": True, "done_reason": "stop"}

    class FakeChatSession:
        def post(self, url, json=None, headers=None, timeout=None):
            tool_captured.append((url, json))
            return FakeChatResp()

    with patch.object(tool_provider, "_get_session", new=AsyncMock(return_value=FakeChatSession())):
        await tool_provider.generate_tools("hi", tool_cfg["model"], tools=[])
    assert tool_captured[0][1]["options"]["num_ctx"] == tool_cfg["context_window_size"]
    assert tool_captured[0][1]["options"]["num_ctx"] != 8192


def test_si125_meta_task_detection_and_pre_dr_gate_ordering():
    """Prevents SI-125: OpenWebUI title/tag/follow-up meta-tasks wrapping a deep-research
    prompt inside <chat_history> must be detected BEFORE the Deep Research gate."""
    import fastapi_server_complete as srv

    title_task = (
        "### Task:\nGenerate a concise title summarizing the chat history.\n"
        "### Chat History:\n<chat_history>\n"
        "USER: Do a deep research, including published papers, on whether the US is in a recession?\n"
        "ASSISTANT: \n</chat_history>"
    )
    tag_task = (
        "### Task:\nGenerate 1-3 broad tags categorizing the main themes of the chat history.\n"
        "<chat_history>\nUSER: deep dive into general relativity and quantum mechanics\n</chat_history>"
    )
    followup_task = (
        "### Task:\nSuggest 3-5 relevant follow-up questions.\n"
        "<chat_history>\nUSER: Do a deep research on antibiotics.\n</chat_history>"
    )
    real_dr_prompt = (
        "Do a deep research, including published papers, on whether the US is now in a recession?"
    )
    markdown_user_prompt = (
        "### Task: Write a comprehensive deep dive on solid-state batteries with citations."
    )

    assert srv._is_openwebui_meta_task(title_task) is True
    assert srv._is_openwebui_meta_task(tag_task) is True
    assert srv._is_openwebui_meta_task(followup_task) is True
    assert srv._is_openwebui_meta_task(real_dr_prompt) is False
    assert srv._is_openwebui_meta_task(markdown_user_prompt) is False

    # Structural check: meta-task evaluation must precede deep_research_gate in llama_stream
    src = Path(REPO, "fastapi_server_complete.py").read_text()
    idx_meta = src.index("is_meta_task = _is_openwebui_meta_task(actual_user_prompt)")
    idx_dr_on = src.index("_dr_on = (tools_in_use and not is_meta_task")
    idx_gate = src.index("await deep_research_gate(")
    assert idx_meta < idx_dr_on < idx_gate, (
        f"Pre-DR meta-task ordering violated: meta={idx_meta}, dr_on={idx_dr_on}, gate={idx_gate}"
    )


async def test_si126_single_flight_paper_judge_and_news_category_concurrency():
    """Prevents SI-126: 16 concurrent published_papers_search tasks must trigger ONLY 1
    domain-judge LLM call, and concurrent _select_news_categories_llm calls must dedup
    identical keys and bound concurrency (<= 2) with think=False."""
    import fastapi_server_complete as srv

    # 1. Single-flight paper corpora judge under 16-way concurrency
    judge_calls = []

    async def fake_gen(prompt, **kwargs):
        judge_calls.append(kwargs)
        await asyncio.sleep(0.05)
        yield "DOMAIN: STEM\n"

    judge = srv._SingleFlightPaperJudge("Reconciling general relativity and quantum mechanics", fake_gen)
    results = await asyncio.gather(*[judge.get_sources() for _ in range(16)])
    assert len(judge_calls) == 1, f"Expected 1 single-flight judge call, got {len(judge_calls)}"
    assert judge_calls[0].get("think") is False, f"Expected think=False on micro-cap judge, got {judge_calls[0]}"
    assert all(r == results[0] and "arxiv" in r for r in results), f"Inconsistent sources: {results[:2]}"

    # 2. News category selection single-flight + semaphore (<= 2 concurrent)
    srv._news_category_cache.clear()
    active = 0
    peak_active = 0
    news_calls = []

    class FakeMgr:
        async def generate_stream(self, prompt, **kwargs):
            nonlocal active, peak_active
            active += 1
            peak_active = max(peak_active, active)
            news_calls.append((prompt, kwargs))
            try:
                await asyncio.sleep(0.05)
                yield '["economy", "business"]'
            finally:
                active -= 1

    cats = ["economy", "business", "world", "science"]
    with patch.object(srv, "llm_manager", FakeMgr()):
        # 4 identical + 3 distinct queries launched simultaneously
        queries = [
            "us recession outlook", "us recession outlook", "us recession outlook", "us recession outlook",
            "fed interest rate cut", "inflation cpi report", "labor market payrolls",
        ]
        news_res = await asyncio.gather(*[srv._select_news_categories_llm(q, cats) for q in queries])

    assert len(news_calls) == 4, f"Expected 4 unique LLM calls (4 identical deduped to 1), got {len(news_calls)}"
    assert peak_active <= 2, f"Concurrency cap violated: peak_active={peak_active} > 2"
    assert all(kw.get("think") is False for _, kw in news_calls)
    assert all(r == ["economy", "business"] for r in news_res)


def test_verification_cap_and_paper_concurrency_config():
    """Verify verification.max_tokens=65536 and loop.paper_search_max_concurrent are configured."""
    import yaml
    for rel in ("config/llm_config.defaults.yaml", "config/llm_config.yaml"):
        cfg = yaml.safe_load(Path(REPO, rel).read_text())
        eng = cfg["deep_research"]["engine"]
        assert int(eng["verification"]["max_tokens"]) >= 65536, f"{rel}: verification.max_tokens too low"
        assert int(eng["loop"]["paper_search_max_concurrent"]) >= 1, f"{rel}: paper_search_max_concurrent missing"


def main():
    asyncio.run(test_si123_real_report_with_citations_never_treated_as_placeholder())
    print("PASS: SI-123 sandboxed_executor placeholder false-positive guard")
    asyncio.run(test_si124_ollama_stream_excludes_thinking_and_is_concurrency_safe())
    print("PASS: SI-124 OllamaProvider.generate_stream de-inlining & concurrency safety")
    test_si124_param_map_and_extract_json_defense()
    print("PASS: SI-124 param_map think normalization & extract_json_object defense")
    test_si124_coding_agent_think_bool_coercion()
    print("PASS: SI-124 coding_agent ollama SDK think bool coercion")
    asyncio.run(test_arbitrator_and_tool_calling_wire_num_ctx_not_8192())
    print("PASS: Arbitrator & tool_calling Ollama wire num_ctx honors configured context_window_size")
    test_si125_meta_task_detection_and_pre_dr_gate_ordering()
    print("PASS: SI-125 OpenWebUI meta-task bypass precedes Deep Research gate")
    asyncio.run(test_si126_single_flight_paper_judge_and_news_category_concurrency())
    print("PASS: SI-126 single-flight paper judge & bounded news-category concurrency")
    test_verification_cap_and_paper_concurrency_config()
    print("PASS: verification.max_tokens>=65536 & paper_search_max_concurrent config")
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    main()

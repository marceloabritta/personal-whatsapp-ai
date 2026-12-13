"""The Claude Code stand-in (app/reasoning/claude_code.py): live checks on the Mac, on the
subscription, through `claude -p`.

A fake `claude` (a small script named by CLAUDE_CODE_BIN) records each run's command line, stdin
and environment and answers from a script. No network, no key, no real Claude Code.

    cd "Lisa flow" && python tests/run_claude_code.py
Exits non-zero if any check fails.

Covers: the refusal without LISA_KEY_ROLE=tests; the factory and build_reasoner; the command line
(model, effort, system prompt, schema, no tools; web tools only for web server tools); that no API
key reaches the child; a plain JSON answer through the reasoner; the fallback to `result`; a
failed run; and a tool-call round trip through the history agent, tool_choice "none" included."""
from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import Settings  # noqa: E402
from app.history.agent import run_history_agent  # noqa: E402
from app.history.fake import FakeHistoryMedia, FakeHistoryStore, ts_of  # noqa: E402
from app.history.prompt import OUTPUT_SCHEMA  # noqa: E402
from app.reasoning import build_reasoner  # noqa: E402
from app.reasoning.anthropic import AnthropicReasoner  # noqa: E402
from app.reasoning.claude_code import ClaudeCodeClient, build_command  # noqa: E402
from app.reasoning.client import make_client  # noqa: E402

_checks = {"pass": 0, "fail": 0}
TMP = tempfile.mkdtemp(prefix="cc-test-")
LOG = os.path.join(TMP, "calls.jsonl")
REPLIES = os.path.join(TMP, "replies.json")

FAKE = f"""#!/usr/bin/env python3
import json, os, sys
stdin = sys.stdin.read()
with open({LOG!r}, "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "stdin": stdin, "cwd": os.getcwd(),
                        "keys": sorted(k for k in os.environ if "ANTHROPIC" in k)}}) + "\\n")
with open({REPLIES!r}) as f:
    replies = json.load(f)
reply = replies.pop(0) if replies else {{"type": "result", "subtype": "success", "is_error": False,
                                          "result": "", "structured_output": {{}}}}
with open({REPLIES!r}, "w") as f:
    json.dump(replies, f)
print(json.dumps(reply))
"""


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))
    _checks["pass" if cond else "fail"] += 1


def script(*outs) -> None:
    """The fake's next answers: each a structured_output, or a full CLI reply (a dict with 'type')."""
    replies = []
    for o in outs:
        if isinstance(o, dict) and o.get("type") == "result":
            replies.append(o)
        else:
            replies.append({"type": "result", "subtype": "success", "is_error": False,
                            "result": json.dumps(o), "structured_output": o, "session_id": "sess-1",
                            "usage": {"input_tokens": 10, "output_tokens": 5,
                                      "cache_read_input_tokens": 100,
                                      "cache_creation_input_tokens": 0}})
    with open(REPLIES, "w") as f:
        json.dump(replies, f)
    open(LOG, "w").close()


def calls() -> list[dict]:
    with open(LOG) as f:
        return [json.loads(line) for line in f if line.strip()]


def arg(argv: list[str], flag: str):
    return argv[argv.index(flag) + 1] if flag in argv else None


def settings(**over) -> Settings:
    base = dict(evolution_apikey="x", anthropic_api_key="", database_url=None, redis_url=None,
                llm_provider="claude-code", owner_name="Owner",
                owner_jid="5511900000000@s.whatsapp.net", calendar_timezone="America/Sao_Paulo",
                history_enabled=True)
    return Settings(**{**base, **over})


SCHEMA = {"type": "object", "properties": {"state": {"type": "string"},
                                           "message": {"type": "string"}},
          "required": ["state", "message"]}


async def p1_refusal() -> None:
    print("1. it never runs outside the tests role")
    os.environ.pop("LISA_KEY_ROLE", None)
    for name, build in (("ClaudeCodeClient()", lambda: ClaudeCodeClient()),
                        ("make_client(claude-code)", lambda: make_client(settings()))):
        try:
            build()
            check(f"{name} refuses without LISA_KEY_ROLE=tests", False, "it was built")
        except RuntimeError:
            check(f"{name} refuses without LISA_KEY_ROLE=tests", True)
    os.environ["LISA_KEY_ROLE"] = "production"
    try:
        ClaudeCodeClient()
        check("…and with any other role", False)
    except RuntimeError:
        check("…and with any other role", True)
    os.environ["LISA_KEY_ROLE"] = "tests"
    check("with the tests role it is built", isinstance(make_client(settings()), ClaudeCodeClient))
    check("build_reasoner(claude-code) is the Anthropic reasoner",
          isinstance(build_reasoner(settings()), AnthropicReasoner))
    import anthropic
    check("any other provider still gets AsyncAnthropic",
          isinstance(make_client(settings(llm_provider="anthropic"), api_key="k"), anthropic.AsyncAnthropic))


async def p2_reasoner() -> None:
    print("2. a plain JSON answer through the reasoner")
    script({"state": "awaiting_answer", "message": "Marco para terça?", "lang": "pt"})
    r = AnthropicReasoner(settings(claude_model="claude-opus-4-8", claude_effort="high"),
                          output_schema=SCHEMA)
    res = await r.respond(system="You are Lisa.", messages=[{"role": "user", "content": "@lisa marca terça"}])
    check("the answer is read back", res["state"] == "awaiting_answer" and res["message"] == "Marco para terça?",
          f"{res}")
    check("usage comes from the CLI", res["usage"]["input"] == 110 and res["usage"]["cache_read"] == 100,
          f"{res["usage"]}")
    c = calls()[0]
    argv = c["argv"]
    check("-p with JSON output, no session kept", "-p" in argv and arg(argv, "--output-format") == "json"
          and "--no-session-persistence" in argv)
    check("--model is the request's", arg(argv, "--model") == "claude-opus-4-8")
    check("--effort is the request's", arg(argv, "--effort") == "high")
    check("--system-prompt is the system text", arg(argv, "--system-prompt") == "You are Lisa.")
    check("--json-schema is the enforced schema", json.loads(arg(argv, "--json-schema")) == SCHEMA)
    check("no Claude Code tools", arg(argv, "--tools") == "")
    check("no MCP servers, no settings", "--strict-mcp-config" in argv and arg(argv, "--setting-sources") == "")
    check("the conversation is on stdin", "@lisa marca terça" in c["stdin"])
    check("the child sees no API key", c["keys"] == [], f"{c['keys']}")
    check("it runs outside the repo (no project CLAUDE.md)", "lisa-cc-" in c["cwd"])

    print("   system blocks, web tools, classify")
    script({"state": "keep_listening", "message": "ok"})
    blocks = [{"type": "text", "text": "Stable part. ", "cache_control": {"type": "ephemeral"}},
              {"type": "text", "text": "Turn part."}]
    await r.respond(system="x", messages=[{"role": "user", "content": "hi"}])
    argv, _, _ = build_command("claude", {"model": "m", "system": blocks, "messages": [],
                                          "output_config": {"format": {"schema": SCHEMA}}})
    check("system blocks are joined byte for byte", arg(argv, "--system-prompt") == "Stable part. Turn part.")
    argv, _, wrapped = build_command("claude", {
        "model": "m", "system": "s", "messages": [],
        "tools": [{"type": "web_search_20250305", "name": "web_search"},
                  {"type": "web_fetch_20250910", "name": "web_fetch"}],
        "output_config": {"format": {"schema": SCHEMA}}})
    check("web server tools → WebSearch and WebFetch, allowed", arg(argv, "--tools") == "WebSearch,WebFetch"
          and arg(argv, "--allowedTools") == "WebSearch,WebFetch" and not wrapped)
    script({"domain": "calendar"})
    out = await r.classify(system="route", messages=[{"role": "user", "content": "x"}],
                           schema={"type": "object"}, model="claude-haiku-5-5")
    check("classify works through it too", out == {"domain": "calendar"}
          and arg(calls()[0]["argv"], "--model") == "claude-haiku-5-5")

    print("   fallbacks and failures")
    script({"type": "result", "subtype": "success", "is_error": False,
            "result": 'Here: {"state": "close", "message": "Feito."}'})
    res = await r.respond(system="s", messages=[{"role": "user", "content": "x"}])
    check("no structured_output → the JSON in `result`", res["state"] == "close" and res["message"] == "Feito.")
    script({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "boom"})
    res = await r.respond(system="s", messages=[{"role": "user", "content": "x"}])
    check("a failed run → provider error, silent", res["error_category"] == "provider" and res["message"] is None)


async def p3_history() -> None:
    print("3. a tool-call round trip through the history agent")
    answer = {"reasoning": "t", "state": "keep_listening", "message": "Achei a família.", "lang": "pt",
              "files": [], "notes": {"looking_for": "x", "established": "", "candidates": [],
                                     "files": [], "searched": [], "open_question": ""}}
    script({"tool_calls": [{"name": "list_chats", "input": {"name": "familia"}}], "answer": None},
           {"tool_calls": [], "answer": answer})
    store = FakeHistoryStore("Owner")
    res = await run_history_agent(
        convo=[{"role": "user", "content": "@lisa qual o grupo da família?"}], store=store,
        media=FakeHistoryMedia(store), settings=settings(), now_ts=ts_of("2026-11-16 12:00"))
    check("the answer comes back", res.get("message") == "Achei a família." and res.get("error_category") == "none",
          f"{res.get('error_category')} {res.get('message')}")
    check("the tool was run once", len(res.get("tool_calls") or []) == 1, f"{res.get('tool_calls')}")
    first, second = calls()
    wrapped = json.loads(arg(first["argv"], "--json-schema"))
    check("client tools wrap the schema: tool_calls + answer",
          wrapped["properties"]["answer"]["anyOf"][0] == OUTPUT_SCHEMA
          and "list_chats" in wrapped["properties"]["tool_calls"]["items"]["properties"]["name"]["enum"])
    check("the tools are listed in the prompt", "list_chats" in first["stdin"] and "input schema" in first["stdin"])
    check("no Claude Code tools for client tools", arg(first["argv"], "--tools") == "")
    check("the second run carries the call and its result",
          "[called tool list_chats" in second["stdin"] and "[result of tool call toolu_cc_" in second["stdin"]
          and "120363000000000002@g.us" in second["stdin"])
    check("history runs on its own model", arg(first["argv"], "--model") == "claude-sonnet-5-5")

    argv, stdin, wrapped_ = build_command("claude", {
        "model": "m", "system": "s", "tool_choice": {"type": "none"},
        "tools": [{"name": "list_chats", "input_schema": {"type": "object"}}],
        "messages": [{"role": "user", "content": "q"}],
        "output_config": {"format": {"schema": OUTPUT_SCHEMA}}})
    check("tool_choice none → the plain answer schema, tools not offered",
          not wrapped_ and json.loads(arg(argv, "--json-schema")) == OUTPUT_SCHEMA
          and "no longer available" in stdin)


async def main() -> int:
    fake = os.path.join(TMP, "claude")
    with open(fake, "w") as f:
        f.write(FAKE)
    os.chmod(fake, os.stat(fake).st_mode | stat.S_IEXEC)
    os.environ["CLAUDE_CODE_BIN"] = fake
    os.environ["ANTHROPIC_API_KEY"] = "sk-should-never-reach-the-child"
    for part in (p1_refusal, p2_reasoner, p3_history):
        await part()
        print()
    print(f"{_checks['pass']} passed, {_checks['fail']} failed")
    return 1 if _checks["fail"] else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

"""A stand-in for anthropic.AsyncAnthropic that runs each request through Claude Code on the Mac
(`claude -p`), on the owner's Claude subscription instead of an API key. For the live checks only.

Development happens at the Mac with Claude Code open, so the live checks (`tests/live_*.py`) can
run there too and spend nothing on the API. This client covers only the slice of the SDK that Lisa
uses: `messages.create(**kw)`, `beta.messages.create(**kw, betas=..., fallbacks=...)` (the extras
are ignored) and `close()`.

One request is one `claude -p` run:
  - `--model` from the request, `--system-prompt` the request's system text, `--effort` from
    `output_config.effort`, `--json-schema` the enforced-JSON schema from `output_config.format`.
  - The conversation goes on stdin as plain text: text, tool_use and tool_result blocks, as SDK
    objects or dicts.
  - No Claude Code tools (`--tools ""`), except WebSearch/WebFetch when the request carries the
    web_search/web_fetch server tools.
  - Client tools (dicts with an `input_schema`, the history agent's) are listed in the prompt and
    the schema is wrapped as {tool_calls: [{name, input}], answer: <schema> | null}. Tool calls
    come back as tool_use blocks with stop_reason "tool_use"; an answer as one text block holding
    its JSON, with stop_reason "end_turn". With tool_choice "none" the tools are not offered.
  - The child process never sees an API key, so it cannot bill one: it runs on the subscription.

It REFUSES to be built unless LISA_KEY_ROLE=tests, so production can never run on it.
The binary is $CLAUDE_CODE_BIN, `claude` by default."""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import uuid
from types import SimpleNamespace
from typing import Any, Optional

_KEY_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
             "REVIEW_ANTHROPIC_API_KEY")
_EFFORTS = ("low", "medium", "high", "xhigh", "max")
_WEB = (("web_search", "WebSearch"), ("web_fetch", "WebFetch"))


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _text_of(content: Any) -> str:
    """Plain text of a system prompt or a tool result: a str, or a list of blocks."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, str):
                parts.append(b)
            elif _get(b, "type") == "text":
                parts.append(str(_get(b, "text") or ""))
            else:
                parts.append(f"[{_get(b, 'type') or 'block'} omitted]")
        return "".join(parts) if all(_get(b, "type") == "text" for b in content
                                     if not isinstance(b, str)) else "\n".join(parts)
    return str(content)


def _render_block(b: Any) -> str:
    kind = _get(b, "type")
    if isinstance(b, str):
        return b
    if kind == "text":
        return str(_get(b, "text") or "")
    if kind == "tool_use":
        return (f"[called tool {_get(b, 'name')} (id {_get(b, 'id')}) with input "
                f"{json.dumps(_get(b, 'input') or {}, ensure_ascii=False)}]")
    if kind == "tool_result":
        err = " (error)" if _get(b, "is_error") else ""
        return (f"[result of tool call {_get(b, 'tool_use_id')}{err}]\n"
                f"{_text_of(_get(b, 'content'))}\n[end of result]")
    if kind in ("thinking", "redacted_thinking"):
        return ""
    return f"[{kind or 'block'} omitted]"


def render_conversation(messages: list) -> str:
    lines = []
    for m in messages or []:
        role = _get(m, "role") or "user"
        content = _get(m, "content")
        blocks = [content] if isinstance(content, str) else list(content or [])
        body = "\n".join(t for t in (_render_block(b) for b in blocks) if t)
        lines.append(f"<{role}>\n{body}\n</{role}>")
    return "\n\n".join(lines)


def _client_tools(tools: Any) -> list[dict]:
    return [t for t in (tools or []) if isinstance(t, dict) and "input_schema" in t]


def _web_tools(tools: Any) -> list[str]:
    out = []
    for t in tools or []:
        kind = str(_get(t, "type") or "")
        for prefix, name in _WEB:
            if kind.startswith(prefix) and name not in out:
                out.append(name)
    return out


def wrap_schema(schema: dict, tools: list[dict]) -> dict:
    return {
        "type": "object",
        "properties": {
            "tool_calls": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "enum": [t["name"] for t in tools]},
                        "input": {"type": "object"},
                    },
                    "required": ["name", "input"],
                },
            },
            "answer": {"anyOf": [schema, {"type": "null"}]},
        },
        "required": ["tool_calls", "answer"],
    }


def _tools_note(tools: list[dict]) -> str:
    listed = "\n".join(
        f"- {t['name']}: {t.get('description', '').strip()}\n  input schema: "
        f"{json.dumps(t['input_schema'], ensure_ascii=False)}" for t in tools)
    return ("You can call these tools. To call one or more, put them in `tool_calls` (each with "
            "its `name` and an `input` that matches its schema) and set `answer` to null; their "
            "results will come back in the next turn. When you have what you need, leave "
            "`tool_calls` empty and put your reply in `answer`.\n\n" + listed)


def build_command(binary: str, kw: dict) -> tuple[list[str], str, bool]:
    """(argv, stdin text, whether the schema was wrapped for client tools)."""
    model = kw.get("model")
    oc = kw.get("output_config") or {}
    schema = (oc.get("format") or {}).get("schema") or {"type": "object"}
    effort = oc.get("effort")
    tools = kw.get("tools") or []
    client = _client_tools(tools)
    choice = _get(kw.get("tool_choice"), "type")
    wrapped = bool(client) and choice != "none"
    web = _web_tools(tools)

    argv = [binary, "-p", "--output-format", "json", "--no-session-persistence",
            "--strict-mcp-config", "--setting-sources", ""]
    if model:
        argv += ["--model", str(model)]
    if effort in _EFFORTS:
        argv += ["--effort", effort]
    argv += ["--system-prompt", _text_of(kw.get("system")) or "You are a helpful assistant."]
    argv += ["--json-schema", json.dumps(wrap_schema(schema, client) if wrapped else schema)]
    if web:
        argv += ["--tools", ",".join(web), "--allowedTools", ",".join(web)]
    else:
        argv += ["--tools", ""]

    parts = ["Below is the conversation so far. Write the assistant's next turn as the "
             "structured output.", "<conversation>\n" + render_conversation(kw.get("messages"))
             + "\n</conversation>"]
    if wrapped:
        parts.append(_tools_note(client))
    elif client:
        parts.append("Tools are no longer available: answer now with what you have.")
    return argv, "\n\n".join(parts), wrapped


def _parse_output(stdout: str) -> dict:
    data = json.loads(stdout)
    if not isinstance(data, dict):
        raise RuntimeError("claude -p gave no JSON object")
    if data.get("is_error") or data.get("subtype") not in (None, "success"):
        raise RuntimeError(f"claude -p failed: {str(data.get('result') or data.get('subtype'))[:300]}")
    return data


def _structured(data: dict) -> Any:
    out = data.get("structured_output")
    if out is not None:
        return out
    text = str(data.get("result") or "").strip()
    try:
        return json.loads(text)
    except ValueError:
        start = text.find("{")
        if start < 0:
            raise RuntimeError("claude -p returned no structured output")
        obj, _ = json.JSONDecoder().raw_decode(text[start:])
        return obj


def _usage(data: dict) -> SimpleNamespace:
    u = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    return SimpleNamespace(
        input_tokens=int(u.get("input_tokens") or 0),
        output_tokens=int(u.get("output_tokens") or 0),
        cache_read_input_tokens=int(u.get("cache_read_input_tokens") or 0),
        cache_creation_input_tokens=int(u.get("cache_creation_input_tokens") or 0),
    )


def to_response(data: dict, *, model: Optional[str], wrapped: bool) -> SimpleNamespace:
    out = _structured(data)
    content: list = []
    stop = "end_turn"
    if wrapped and isinstance(out, dict):
        calls = [c for c in (out.get("tool_calls") or []) if isinstance(c, dict) and c.get("name")]
        if calls:
            content = [SimpleNamespace(type="tool_use", id=f"toolu_cc_{uuid.uuid4().hex[:20]}",
                                       name=c["name"], input=c.get("input") or {})
                       for c in calls]
            stop = "tool_use"
        else:
            out = out.get("answer")
    if not content:
        content = [SimpleNamespace(type="text", text=json.dumps(out, ensure_ascii=False))]
    resp = SimpleNamespace(content=content, stop_reason=stop, usage=_usage(data),
                           model=model, stop_details=None)
    resp._request_id = data.get("session_id")
    return resp


class _Messages:
    def __init__(self, owner: "ClaudeCodeClient") -> None:
        self._owner = owner

    async def create(self, **kw: Any) -> SimpleNamespace:
        for extra in ("betas", "fallbacks", "mcp_servers"):
            kw.pop(extra, None)
        return await self._owner._run(kw)


class ClaudeCodeClient:
    """messages.create / beta.messages.create / close, run through `claude -p`."""

    def __init__(self, binary: Optional[str] = None, timeout: float = 900.0) -> None:
        if os.environ.get("LISA_KEY_ROLE") != "tests":
            raise RuntimeError("LLM_PROVIDER=claude-code is for the live checks only: it needs "
                               "LISA_KEY_ROLE=tests and never runs in production")
        self.binary = binary or os.environ.get("CLAUDE_CODE_BIN") or "claude"
        self.timeout = timeout
        self.messages = _Messages(self)
        self.beta = SimpleNamespace(messages=_Messages(self))
        self.calls = 0

    async def close(self) -> None:
        return None

    async def _run(self, kw: dict) -> SimpleNamespace:
        argv, prompt, wrapped = build_command(self.binary, kw)
        env = {k: v for k, v in os.environ.items() if k not in _KEY_VARS}
        self.calls += 1
        with tempfile.TemporaryDirectory(prefix="lisa-cc-") as cwd:  # no project CLAUDE.md
            proc = await asyncio.create_subprocess_exec(
                *argv, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            try:
                out, err = await asyncio.wait_for(proc.communicate(prompt.encode()), self.timeout)
            except BaseException:  # timeout or the caller's own wait_for cancelling us
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
                raise
        if proc.returncode != 0 and not out.strip():
            raise RuntimeError(f"claude -p exited {proc.returncode}: {err.decode()[-300:]}")
        data = _parse_output(out.decode())
        return to_response(data, model=kw.get("model"), wrapped=wrapped)

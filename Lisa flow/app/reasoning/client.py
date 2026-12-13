"""The one place a model client is made. LLM_PROVIDER=claude-code gives the Claude Code stand-in
(the live checks on the Mac, on the subscription; it refuses to exist outside LISA_KEY_ROLE=tests);
anything else gives anthropic.AsyncAnthropic."""
from __future__ import annotations

from typing import Any


def is_claude_code(settings: Any) -> bool:
    return str(getattr(settings, "llm_provider", None) or "").lower() == "claude-code"


def make_client(settings: Any, api_key: Any = None) -> Any:
    if is_claude_code(settings):
        from .claude_code import ClaudeCodeClient

        return ClaudeCodeClient()
    import anthropic

    return anthropic.AsyncAnthropic(api_key=api_key)

"""One turn in, one verdict out. The only place the review layer spends tokens.

Deliberately its OWN Anthropic call rather than a detour through the graph's reasoner: the
reasoner parses the reply-path contract (state/message/actions) and is tuned for the reply path.
Keeping the judge separate means nothing here can ever change how Lisa answers.

The judge model defaults to a DIFFERENT model from the one being graded — a model judging its own
output favours it. Never raises: a failure comes back as a verdict of "error" so the turn is
recorded as unjudged rather than silently skipped."""
from __future__ import annotations

import json
import logging
from typing import Any, Optional

from .prompt import (build_judge_prompt, build_turn_message, format_when,
                     render_transcript)
from .taxonomy import judge_schema, normalise

log = logging.getLogger("mary.review.judge")


class Judge:
    def __init__(self, settings: Any) -> None:
        self.s = settings
        self._client = None  # lazy — importing this module never needs a key
        self._schema = judge_schema()
        self._system = build_judge_prompt(
            owner_name=settings.owner_name, tag=settings.primary_tag,
            contacts_skill=bool(getattr(settings, "contacts_crud_on", False)),
            busy_check=bool(getattr(settings, "busy_check_enabled", False)),
            history=bool(getattr(settings, "history_enabled", False)),
            pay=bool(getattr(settings, "pay_on", False)),
        )

    def _client_or_make(self):
        if self._client is None:
            import anthropic

            key = getattr(self.s, "review_anthropic_api_key", "") or ""
            if not key:
                log.warning("REVIEW_ANTHROPIC_API_KEY is not set: the judge bills to "
                            "ANTHROPIC_API_KEY, production's key")
            self._client = anthropic.AsyncAnthropic(
                api_key=key or self.s.anthropic_api_key)
        return self._client

    @property
    def system_prompt(self) -> str:
        return self._system

    def turn_content(self, *, lines: list[dict], reply_text: Optional[str], turn_ts=None,
                     files: Optional[list[str]] = None) -> str:
        """The user message for one turn: exactly what the judge reads, wherever it runs."""
        tz_name = getattr(self.s, "calendar_timezone", "America/Sao_Paulo")
        transcript = render_transcript(lines, max_lines=self.s.review_max_context_lines,
                                       tz_name=tz_name)
        when = format_when(turn_ts, tz_name)
        return build_turn_message(transcript, reply_text, when, files)

    async def judge(self, *, lines: list[dict], reply_text: Optional[str], turn_ts=None,
                    files: Optional[list[str]] = None, seq=None) -> dict:
        """Grade one turn from the transcript alone.

        `lines` is every transcript line before this turn, oldest first. `reply_text` is what she
        sent, or None when she stayed silent — silence is a decision and is judged too. `turn_ts`
        is when the turn was taken: the judge needs a date to resolve "amanhã" and to check a
        weekday, and without one it filed wrong_details against dates that were right. `files`
        are the lines for the files she sent on this turn, shown under her message."""
        content = self.turn_content(lines=lines, reply_text=reply_text, turn_ts=turn_ts,
                                    files=files)

        # The judge's instructions are the same for every turn it grades, and a loop's turns are
        # graded together, so all but the first read them back from Anthropic's prompt cache
        # (reasoning/anthropic.py has the rules). The turn itself is new every time: not marked.
        system: Any = self._system
        if getattr(self.s, "prompt_cache_enabled", False):
            system = [{"type": "text", "text": self._system,
                       "cache_control": {"type": "ephemeral"}}]

        try:
            client = self._client_or_make()
            resp = await client.messages.create(
                model=self.s.review_model,
                max_tokens=self.s.review_max_tokens,
                system=system,
                messages=[{"role": "user", "content": content}],
                thinking={"type": "disabled"},
                output_config={
                    "effort": self.s.review_effort,
                    "format": {"type": "json_schema", "schema": self._schema},
                },
            )
        except Exception as exc:  # transport, auth, rate limit — record it, never raise
            log.warning("judge call failed: %s", exc)
            return _error(str(exc)[:400])

        text = "".join(
            getattr(b, "text", "") for b in resp.content if getattr(b, "type", None) == "text"
        )
        try:
            raw = json.loads(text)
        except (ValueError, TypeError):
            log.error("judge returned unparseable JSON: %r", text[:300])
            return _error("unparseable json")

        out = normalise(raw, silent=reply_text is None)
        usage = getattr(resp, "usage", None)
        out["error"] = None
        out["judge_model"] = self.s.review_model
        # Everything it was sent: with caching on, the API's own input_tokens leaves out what was
        # read from the cache or written to it.
        out["input_tokens"] = sum(
            getattr(usage, f, 0) or 0
            for f in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        out["output_tokens"] = getattr(usage, "output_tokens", 0) or 0
        return out


def _error(msg: str) -> dict:
    return {
        "verdict": "error", "confidence": "low", "rationale": "", "task_class": None,
        "gaps": [], "proposed_gap": "", "error": msg,
        "judge_model": None, "input_tokens": 0, "output_tokens": 0,
    }


class PresetJudge:
    """Verdicts written elsewhere, handed in by turn sequence number.

    REVIEW_MODE=deferred: the droplet makes no judge call. Once a day the Claude Code session on
    his Mac (fixer/judge-prompt.md, on the Claude subscription) reads the same system prompt and
    the same turn messages Judge would send, and hands its verdicts in through `app.review.cli`.
    This stands in for Judge so the rest of the review (timing, storage, the fix loop) is the code
    the API path runs. A turn with no verdict is recorded as unjudged, never skipped."""

    def __init__(self, verdicts: dict, model: str = "claude-code") -> None:
        self._verdicts = {str(k): v for k, v in (verdicts or {}).items()}
        self._model = model

    async def judge(self, *, lines: list[dict], reply_text: Optional[str], turn_ts=None,
                    files: Optional[list[str]] = None, seq=None) -> dict:
        raw = self._verdicts.get(str(seq))
        if not isinstance(raw, dict):
            return _error("no verdict handed in for this turn")
        try:
            out = normalise(raw, silent=reply_text is None)
        except Exception as exc:  # a malformed verdict is an unjudged turn, not a crash
            return _error(f"bad verdict: {exc}"[:400])
        out.update(error=None, judge_model=self._model, input_tokens=0, output_tokens=0)
        return out

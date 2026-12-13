"""Deferred review, as the daily session on his Mac reaches it.

With REVIEW_MODE=deferred the droplet makes no judge call. Once a day `fixer/run.py` runs these
over SSH, inside the running container, and the Claude Code session there does the grading on
the Claude subscription:

    docker exec -i lisa_brain python -m app.review.cli pending [max_loops]
    docker exec -i lisa_brain python -m app.review.cli submit  < {"loop_id": ..., "verdicts": {seq: verdict}}

`pending` hands out the judge's system prompt, its JSON schema and, for each closed session not
yet graded under the current judge version, the message Judge would send for each turn: the same
text, built by the same code, so a verdict means the same thing whichever side wrote it.
`submit` runs the ordinary Reviewer over one session with those verdicts in place of API calls:
timing, storage and the fix loop's case are the code the API path runs.

Each prints one JSON object on stdout and exits 0; anything else is a failure."""
from __future__ import annotations

import asyncio
import json
import sys

from ..config import load_settings
from .judge import Judge, PresetJudge
from .store import ReviewStore
from .taxonomy import judge_schema


def _stdin_json() -> dict:
    raw = sys.stdin.read() if not sys.stdin.isatty() else ""
    return json.loads(raw) if raw.strip() else {}


async def _pending(s, store: ReviewStore, max_loops: int) -> dict:
    judge = Judge(s)
    loops = await store.pending_loops(
        judge_version=s.review_judge_version,
        settle_seconds=s.review_settle_window,
        batch=max_loops,
        scope_version=s.review_scope_version or None,
        hold_bookings=bool(getattr(s, "booking_enabled", False)),
    )
    out = []
    empty = 0
    for loop_id in loops:
        turns = await store.load_turns(loop_id)
        if not turns:
            # Long past the settle window by the time the daily run asks: its events will not
            # land now. Marked done so it cannot be handed out on every run forever.
            await store.mark_done(loop_id, judge_version=s.review_judge_version, turns=0, bad=0)
            empty += 1
            continue
        out.append({
            "loop_id": loop_id,
            "turns": [{
                "seq": t["seq"],
                "silent": t["reply_text"] is None,
                "content": judge.turn_content(lines=t["lines"], reply_text=t["reply_text"],
                                              turn_ts=t["ts"], files=t.get("files")),
            } for t in turns],
        })
    return {"ok": True, "enabled": bool(s.review_enabled), "mode": s.review_mode,
            "judge_version": s.review_judge_version, "system": judge.system_prompt,
            "schema": judge_schema(), "loops": out, "marked_empty": empty}


async def _submit(s, store: ReviewStore, body: dict) -> dict:
    from . import Reviewer

    loop_id = str(body.get("loop_id") or "")
    verdicts = body.get("verdicts") or {}
    if not loop_id or not isinstance(verdicts, dict):
        return {"ok": False, "error": "need loop_id and verdicts {seq: verdict}"}
    reviewer = Reviewer(s, store, judge=PresetJudge(verdicts, str(body.get("model") or "claude-code")))
    fstore = None
    if s.fix_loop_enabled:
        from ..fixdesk import FixDesk, FixStore

        fstore = FixStore(s.database_url, schema=s.log_schema)
        await fstore.open()
        reviewer.on_graded = FixDesk(fstore, None, s).note_graded
    try:
        result = await reviewer.review_loop(loop_id)
    finally:
        if fstore is not None:
            await fstore.aclose()
    return {"ok": bool(result.get("turns")), **result}


async def _run(argv: list[str]) -> dict:
    if not argv:
        return {"ok": False, "error": "usage: cli pending [max_loops] | submit"}
    s = load_settings()
    if not s.review_enabled:
        return {"ok": True, "enabled": False, "loops": []}
    store = ReviewStore(s.database_url, schema=s.log_schema)
    await store.open()
    try:
        if argv[0] == "pending":
            return await _pending(s, store, int(argv[1]) if len(argv) > 1 else 20)
        if argv[0] == "submit":
            return await _submit(s, store, _stdin_json())
        return {"ok": False, "error": f"unknown command {argv[0]}"}
    finally:
        await store.aclose()


def main() -> int:
    try:
        out = asyncio.run(_run(sys.argv[1:]))
    except Exception as exc:
        out = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:500]}
    print(json.dumps(out, default=str))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())

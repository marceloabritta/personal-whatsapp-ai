"""Bookings — the record of each booking she is arranging, and the log of why she chose each time.

A booking outlives everything Lisa keeps per conversation: the checkpointed thread is wiped by
his next tag in that chat, a deploy restarts her, and the answer may come two days later. So a
booking is its own record, keyed by the chat (both of its ids: a one-to-one arrives under its
phone id and its hidden @lid id), and it is the source of truth for what she offered, read back
into her prompt on every turn of that booking.

Two tiers, like the presets and the roster:
  1. memory — what every read consults, pure and synchronous (the gate, the act node and the
     prompt block read it inside the reply path);
  2. Postgres (`<log_schema>.booking_threads`, `.booking_decisions`) when there is a database, so
     a booking survives a restart. Every database write is best-effort: memory is updated first,
     and a write that fails is logged, never raised into a turn.

`booking_decisions` is the reasoning log: one row per time she offered, per time she looked at and
passed over, and per time booked that she had not offered, each with her own `why`, facts that
code works out from his calendar (`features`: the gaps around it, whether the neighbours are in
person, how full the day is...), and the OUTCOME once known (picked, not picked, turned down,
expired, dropped, booked anyway). The outcomes are what make the reasons worth reading later: a
rule she follows that keeps being turned down shows up there."""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from datetime import datetime
from typing import Any, Awaitable, Callable, Optional

from .hold import NoHold

log = logging.getLogger("mary.booking")

OPEN = "offered"
CLOSED = ("booked", "expired", "dropped")


def _ts(iso: str | None) -> float | None:
    try:
        return datetime.fromisoformat(iso).timestamp() if iso else None
    except (TypeError, ValueError):
        return None


def same_instant(a: str | None, b: str | None) -> bool:
    ta, tb = _ts(a), _ts(b)
    return ta is not None and tb is not None and abs(ta - tb) < 60


class Bookings:
    """Every booking, in memory, with an optional durable tier and the dispatcher's hold."""

    def __init__(self, settings, *, db: "BookingDB | None" = None, hold=None,
                 clock: Callable[[], float] = time.time) -> None:
        self.s = settings
        self.db = db
        self.hold = hold or NoHold()
        self.clock = clock
        self._threads: dict[str, dict] = {}
        self.decisions: list[dict] = []        # memory's copy of the reasoning log (tests, dev)
        # async fn(thread) -> None: tells him a booking closed with no answer (set at startup).
        self.on_expired: Optional[Callable[[dict], Awaitable[None]]] = None
        self._task: asyncio.Task | None = None

    # --- reads (pure, no I/O) ------------------------------------------------------------------
    def open_for(self, *keys: str | None) -> dict | None:
        """The open booking in this chat, by either of its ids, or None. A booking past its time
        is not open, even before the sweeper has closed it."""
        want = {k for k in keys if k}
        if not want:
            return None
        now = self.clock()
        best = None
        for t in self._threads.values():
            if t.get("status") != OPEN or float(t.get("expires_at") or 0) <= now:
                continue
            if want & {t.get("chat_key"), t.get("alt_key")}:
                if best is None or t["updated_at"] > best["updated_at"]:
                    best = t
        return json.loads(json.dumps(best)) if best else None

    def get(self, thread_id: str | None) -> dict | None:
        t = self._threads.get(thread_id or "")
        return json.loads(json.dumps(t)) if t else None

    def open_threads(self) -> list[dict]:
        return [dict(t) for t in self._threads.values() if t.get("status") == OPEN]

    # --- writes --------------------------------------------------------------------------------
    def _expires(self, opened_at: float, slots: list[dict]) -> float:
        """Her wait ends this many hours after the first offer, or when the last time she offered
        starts, whichever is first."""
        limit = opened_at + max(1, int(self.s.booking_window_hours)) * 3600
        starts = [t for t in (_ts(s.get("start")) for s in slots) if t is not None]
        return min(limit, max(starts)) if starts else limit

    async def offer(self, *, chat: dict, slots: list[dict], passed_over: list[dict],
                    minutes: int, fmt: str, counterpart_tz: str | None, by: str,
                    loop_id: str | None, called_for: str | None, lang: str | None,
                    counterpart: str | None, look: dict | None) -> dict:
        """Open a booking in this chat, or add a new round of times to the one already open.
        `chat` is {jid, alt_jid, key, alt_key, kind}. Returns the booking as it now stands."""
        now = self.clock()
        thread = self.open_for(chat.get("key"), chat.get("alt_key"))
        if thread is None:
            thread = {
                "thread_id": uuid.uuid4().hex, "status": OPEN, "round": 0,
                "chat_jid": chat.get("jid"), "alt_jid": chat.get("alt_jid"),
                "chat_key": chat.get("key"), "alt_key": chat.get("alt_key"),
                "chat_kind": chat.get("kind"), "opened_at": now, "loop_ids": [],
                "called_for": called_for, "lang": lang, "counterpart": counterpart,
            }
        else:
            self._settle_rounds(thread["thread_id"], "turned_down", by)
        thread["round"] = int(thread.get("round") or 0) + 1
        thread["slots"] = [{"n": i + 1, "start": s["start"], "end": s["end"]}
                           for i, s in enumerate(slots)]
        thread.update({
            "minutes": int(minutes), "format": fmt, "counterpart_tz": counterpart_tz,
            "offered_at": now, "updated_at": now,
            "expires_at": self._expires(float(thread["opened_at"]), slots),
            "look": {"from": (look or {}).get("from"), "to": (look or {}).get("to")},
            "lang": lang or thread.get("lang"), "counterpart": counterpart or thread.get("counterpart"),
        })
        if loop_id and loop_id not in thread["loop_ids"]:
            thread["loop_ids"] = [*thread["loop_ids"], loop_id][-20:]
        thread["loop_id"] = loop_id or thread.get("loop_id")
        self._threads[thread["thread_id"]] = thread

        rows = []
        for i, s in enumerate(slots):
            rows.append(self._row(thread, "offered", s, n=i + 1))
        for p in passed_over:
            rows.append(self._row(thread, "passed_over", p))
        await self._save(thread)
        await self._log(rows)
        await self.hold.hold(self._jids(thread), int(thread["expires_at"] - now))
        return self.get(thread["thread_id"])

    async def booked(self, thread_id: str | None, *, start: str, end: str, event_id: str | None,
                     why: str | None, features: dict | None, by: str, delegated: bool) -> None:
        """The meeting is on his calendar: the booking closes, its times get their outcomes and
        the chat is let go."""
        thread = self._threads.get(thread_id or "")
        if thread is None:
            return
        offered = [r for r in self._rows_of(thread_id) if r["kind"] == "offered" and r["outcome"] is None]
        hit = next((r for r in offered if same_instant(r["start"], start)), None)
        for r in offered:
            self._set_outcome(r, "picked" if r is hit else "not_picked", by)
        for r in self._rows_of(thread_id):
            if r["kind"] == "passed_over" and same_instant(r["start"], start) and r["outcome"] is None:
                self._set_outcome(r, "booked_anyway", by)
        if hit is None:
            row = self._row(thread, "booked", {"start": start, "end": end, "why": why,
                                               "features": features})
            row.update(outcome="booked_other", outcome_by=by, outcome_at=self.clock())
            await self._log([row])
        await self._close(thread, "booked", reason="delegated" if delegated else "owner_yes",
                          event_id=event_id, booked_start=start)

    async def close(self, thread_id: str | None, status: str, *, reason: str | None,
                    by: str = "system") -> dict | None:
        thread = self._threads.get(thread_id or "")
        if thread is None or thread.get("status") != OPEN:
            return None
        self._settle_rounds(thread["thread_id"], status, by)
        await self._close(thread, status, reason=reason)
        return self.get(thread["thread_id"])

    async def _close(self, thread: dict, status: str, *, reason: str | None,
                     event_id: str | None = None, booked_start: str | None = None) -> None:
        thread.update(status=status, closed_at=self.clock(), updated_at=self.clock(),
                      close_reason=reason)
        if event_id:
            thread["event_id"] = event_id
        if booked_start:
            thread["booked_start"] = booked_start
        await self._save(thread)
        await self._flush_outcomes(thread["thread_id"])
        await self.hold.release(self._jids(thread))

    # --- the reasoning log ---------------------------------------------------------------------
    def _row(self, thread: dict, kind: str, item: dict, n: int | None = None) -> dict:
        return {
            "thread_id": thread["thread_id"], "loop_id": thread.get("loop_id"),
            "round": int(thread.get("round") or 0), "kind": kind, "n": n,
            "start": item.get("start"), "end": item.get("end"),
            "why": (item.get("why") or "").strip() or None,
            "features": item.get("features") or {},
            "outcome": None, "outcome_by": None, "outcome_at": None,
            "created_at": self.clock(), "dirty": True,
        }

    def _rows_of(self, thread_id: str | None) -> list[dict]:
        return [r for r in self.decisions if r["thread_id"] == thread_id]

    def _set_outcome(self, row: dict, outcome: str, by: str) -> None:
        row.update(outcome=outcome, outcome_by=by, outcome_at=self.clock(), dirty=True)

    def _settle_rounds(self, thread_id: str, outcome: str, by: str) -> None:
        """Every time she offered that is still waiting gets this outcome: a new round means the
        last one was turned down; a close means they expired or were dropped."""
        for r in self._rows_of(thread_id):
            if r["kind"] == "offered" and r["outcome"] is None:
                self._set_outcome(r, outcome, by)

    async def _log(self, rows: list[dict]) -> None:
        self.decisions.extend(rows)
        if self.db is not None and rows:
            try:
                await self.db.insert_decisions(rows)
                for r in rows:
                    r["dirty"] = False
            except Exception as exc:
                log.warning("booking decisions not saved: %s", exc)

    async def _flush_outcomes(self, thread_id: str) -> None:
        if self.db is None:
            return
        rows = [r for r in self._rows_of(thread_id) if r.get("dirty") and r.get("id")]
        try:
            await self.db.update_outcomes(rows)
            for r in rows:
                r["dirty"] = False
        except Exception as exc:
            log.warning("booking outcomes not saved: %s", exc)

    # --- persistence ---------------------------------------------------------------------------
    @staticmethod
    def _jids(thread: dict) -> list[str]:
        return [j for j in (thread.get("chat_jid"), thread.get("alt_jid")) if j]

    async def _save(self, thread: dict) -> None:
        if self.db is None:
            return
        try:
            await self.db.upsert_thread(thread)
        except Exception as exc:
            log.warning("booking %s not saved: %s", thread.get("thread_id"), exc)

    async def load(self) -> None:
        """At boot: the bookings still open, and their decisions, back into memory."""
        if self.db is None:
            return
        threads, rows = await self.db.load_open()
        for t in threads:
            self._threads[t["thread_id"]] = t
        self.decisions.extend(rows)

    # --- the sweeper ---------------------------------------------------------------------------
    async def sweep_once(self) -> list[dict]:
        """Close the bookings whose wait is over (he is told), and hold the chats of the rest
        again, so a dispatcher that restarted without its Redis still forwards their answers."""
        now = self.clock()
        expired = []
        for t in list(self._threads.values()):
            if t.get("status") != OPEN:
                continue
            if float(t.get("expires_at") or 0) <= now:
                closed = await self.close(t["thread_id"], "expired", reason="no_answer")
                if closed is not None:
                    expired.append(closed)
                    if self.on_expired is not None:
                        try:
                            await self.on_expired(closed)
                        except Exception as exc:  # telling him must never break the sweep
                            log.warning("booking expiry note failed: %s", exc)
            else:
                await self.hold.hold(self._jids(t), int(float(t["expires_at"]) - now))
        # Closed bookings stay in memory a day, for a late "lisa, e aí?" to be read against.
        for tid, t in list(self._threads.items()):
            if t.get("status") != OPEN and now - float(t.get("closed_at") or now) > 86400:
                self._threads.pop(tid, None)
                self.decisions = [r for r in self.decisions if r["thread_id"] != tid]
        return expired

    def start(self) -> None:
        if self._task is not None:
            return

        async def _loop() -> None:
            while True:
                try:
                    await asyncio.sleep(max(30, int(self.s.booking_sweep_seconds)))
                    await self.sweep_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # a broken sweep must never end the task
                    log.warning("booking sweep failed: %s", exc)

        self._task = asyncio.get_running_loop().create_task(_loop())

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        if self.db is not None:
            await self.db.aclose()


class BookingDB:
    """The durable tier, in Postgres, in the log schema."""

    def __init__(self, dsn: str, *, schema: str = "mary_log") -> None:
        self.dsn = dsn
        self.schema = schema
        self._pool: Any = None

    async def open(self) -> None:
        from psycopg_pool import AsyncConnectionPool

        self._pool = AsyncConnectionPool(self.dsn, min_size=1, max_size=2, open=False)
        await self._pool.open()
        async with self._pool.connection() as conn:
            await conn.execute(self.ddl(self.schema))

    async def aclose(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    @staticmethod
    def ddl(s: str) -> str:
        return f"""
        CREATE SCHEMA IF NOT EXISTS {s};
        CREATE TABLE IF NOT EXISTS {s}.booking_threads (
            thread_id  text PRIMARY KEY,
            chat_key   text NOT NULL,
            alt_key    text,
            status     text NOT NULL,
            loop_ids   text[] NOT NULL DEFAULT '{{}}',
            expires_at timestamptz NOT NULL,
            data       jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX IF NOT EXISTS booking_threads_open
            ON {s}.booking_threads (status) WHERE status = 'offered';
        CREATE TABLE IF NOT EXISTS {s}.booking_decisions (
            id          bigserial PRIMARY KEY,
            thread_id   text NOT NULL,
            loop_id     text,
            round       int NOT NULL,
            kind        text NOT NULL,
            n           int,
            start_at    timestamptz,
            end_at      timestamptz,
            why         text,
            features    jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            outcome     text,
            outcome_by  text,
            outcome_at  timestamptz,
            created_at  timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX IF NOT EXISTS booking_decisions_thread ON {s}.booking_decisions (thread_id);
        """

    async def upsert_thread(self, t: dict) -> None:
        s = self.schema
        async with self._pool.connection() as conn:
            await conn.execute(
                f"""INSERT INTO {s}.booking_threads
                        (thread_id, chat_key, alt_key, status, loop_ids, expires_at, data)
                    VALUES (%s, %s, %s, %s, %s, to_timestamp(%s), %s::jsonb)
                    ON CONFLICT (thread_id) DO UPDATE SET
                        status = EXCLUDED.status, loop_ids = EXCLUDED.loop_ids,
                        expires_at = EXCLUDED.expires_at, data = EXCLUDED.data,
                        updated_at = now()""",
                (t["thread_id"], t.get("chat_key") or "", t.get("alt_key"), t["status"],
                 list(t.get("loop_ids") or []), float(t["expires_at"]), json.dumps(t)),
            )

    async def insert_decisions(self, rows: list[dict]) -> None:
        s = self.schema
        async with self._pool.connection() as conn:
            async with conn.cursor() as cur:
                for r in rows:
                    await cur.execute(
                        f"""INSERT INTO {s}.booking_decisions
                                (thread_id, loop_id, round, kind, n, start_at, end_at, why,
                                 features, outcome, outcome_by, outcome_at)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s,
                                    CASE WHEN %s::float IS NULL THEN NULL
                                         ELSE to_timestamp(%s::float) END)
                            RETURNING id""",
                        (r["thread_id"], r.get("loop_id"), r["round"], r["kind"], r.get("n"),
                         r.get("start"), r.get("end"), r.get("why"),
                         json.dumps(r.get("features") or {}), r.get("outcome"), r.get("outcome_by"),
                         r.get("outcome_at"), r.get("outcome_at")),
                    )
                    r["id"] = (await cur.fetchone())[0]

    async def update_outcomes(self, rows: list[dict]) -> None:
        if not rows:
            return
        s = self.schema
        async with self._pool.connection() as conn:
            async with conn.cursor() as cur:
                for r in rows:
                    await cur.execute(
                        f"""UPDATE {s}.booking_decisions
                               SET outcome = %s, outcome_by = %s, outcome_at = to_timestamp(%s)
                             WHERE id = %s""",
                        (r["outcome"], r.get("outcome_by"), float(r.get("outcome_at") or time.time()),
                         r["id"]),
                    )

    async def load_open(self) -> tuple[list[dict], list[dict]]:
        s = self.schema
        async with self._pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(f"SELECT data FROM {s}.booking_threads WHERE status = %s", (OPEN,))
                threads = [r[0] if isinstance(r[0], dict) else json.loads(r[0])
                           for r in await cur.fetchall()]
                ids = [t["thread_id"] for t in threads]
                rows: list[dict] = []
                if ids:
                    await cur.execute(
                        f"""SELECT id, thread_id, loop_id, round, kind, n, start_at, end_at, why,
                                   features, outcome, outcome_by
                              FROM {s}.booking_decisions WHERE thread_id = ANY(%s)""", (ids,))
                    for (id_, tid, loop_id, rnd, kind, n, st, en, why, feats, outcome,
                         by) in await cur.fetchall():
                        rows.append({"id": id_, "thread_id": tid, "loop_id": loop_id,
                                     "round": rnd, "kind": kind, "n": n,
                                     "start": st.isoformat() if st else None,
                                     "end": en.isoformat() if en else None, "why": why,
                                     "features": feats or {}, "outcome": outcome,
                                     "outcome_by": by, "outcome_at": None, "dirty": False})
        return threads, rows

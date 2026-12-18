"""Payments — the record of each payment she is handling.

A payment crosses three chats (the one he called her in, the bank's, his own) and can wait on him
for minutes, so it cannot live in any one chat's thread. Each is its own record:

    asking     she needs something from him first, and asked in his chat with himself
    requested  the bank was asked; waiting on his Confirmar there, then on the receipt
    done       the receipt came and was forwarded to the chat he called her in
    expired    nobody answered in time          dropped   he called it off, or a newer ask replaced it
    failed     the bank could not be reached

Two tiers, like bookings: memory is what every read consults (pure, no I/O), and Postgres
(`<log_schema>.pay_requests`) keeps the records across a restart, best-effort.

While a payment is `asking`, the dispatcher holds his own chat for her, and while one is
`requested` it holds the bank's chat: neither has a tag or a window to forward by."""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Any, Awaitable, Callable, Optional

from ..booking.hold import NoHold

log = logging.getLogger("mary.pay")

ASKING = "asking"
REQUESTED = "requested"
OPEN = (ASKING, REQUESTED)
KEPT_DAYS = 180  # how long a finished payment stays, so its key is known the next time


class Payments:
    def __init__(self, settings, *, db: "PayDB | None" = None, hold=None,
                 clock: Callable[[], float] = time.time) -> None:
        self.s = settings
        self.db = db
        self.hold = hold or NoHold()
        self.clock = clock
        self._items: dict[str, dict] = {}
        # The chats the dispatcher holds for her: his own (both of its ids) while she waits on his
        # answer, the bank's while she waits on its receipt. Filled in by the desk.
        self.self_jids: list[str] = []
        self.bank_jids: list[str] = []
        # async fn(record) -> None: tells him a payment closed with nothing done (set at startup).
        self.on_expired: Optional[Callable[[dict], Awaitable[None]]] = None
        # async fn() -> None, run at the end of every sweep: the desk's own catching up (a key not
        # yet on its contact card).
        self.on_sweep: Optional[Callable[[], Awaitable[None]]] = None
        self._task: asyncio.Task | None = None

    # --- reads (pure, no I/O) ------------------------------------------------------------------
    def _live(self, status: str) -> list[dict]:
        now = self.clock()
        rows = [p for p in self._items.values()
                if p.get("status") == status and float(p.get("expires_at") or 0) > now]
        return sorted(rows, key=lambda p: p.get("created_at") or 0)

    def asking(self) -> dict | None:
        """The payment waiting on his answer, or None. There is only ever one: his chat with
        himself is one chat, and an answer there has to mean one thing."""
        rows = self._live(ASKING)
        return json.loads(json.dumps(rows[-1])) if rows else None

    def requested(self) -> list[dict]:
        """The payments the bank was asked for and has not sent a receipt for, oldest first."""
        return json.loads(json.dumps(self._live(REQUESTED)))

    def get(self, pay_id: str | None) -> dict | None:
        p = self._items.get(pay_id or "")
        return json.loads(json.dumps(p)) if p else None

    def known_keys(self, *chat_keys: str | None, limit: int = 3) -> list[dict]:
        """The keys he has paid from this chat before, newest first: [{pix_key, payee, amount,
        at}]. Only payments whose receipt came, so a key the bank refused is never offered."""
        want = {k for k in chat_keys if k}
        out: list[dict] = []
        seen: set[str] = set()
        rows = sorted(self._items.values(), key=lambda p: p.get("closed_at") or 0, reverse=True)
        for p in rows:
            o = p.get("origin") or {}
            if p.get("status") != "done" or not (want & {o.get("key"), o.get("alt_key")}):
                continue
            key = p.get("pix_key") or ""
            if not key or key in seen:
                continue
            seen.add(key)
            out.append({"pix_key": key, "payee": p.get("bank_payee") or p.get("payee"),
                        "amount": p.get("amount"), "at": p.get("closed_at")})
            if len(out) >= limit:
                break
        return out

    def done_since(self, since: float) -> list[dict]:
        """The payments whose receipt came after `since`, oldest first."""
        rows = [p for p in self._items.values()
                if p.get("status") == "done" and float(p.get("closed_at") or 0) >= since]
        return json.loads(json.dumps(sorted(rows, key=lambda p: p.get("closed_at") or 0)))

    def recent_twin(self, origin: dict, pix_key: str, amount: int | None,
                    within: float = 90.0) -> dict | None:
        """The same payment, asked of the bank a moment ago and still waiting: one message read
        twice must not ask the bank twice."""
        now = self.clock()
        for p in self._live(REQUESTED):
            if ((p.get("origin") or {}).get("key") == origin.get("key")
                    and p.get("pix_key") == pix_key and p.get("amount") == amount
                    and now - float(p.get("requested_at") or 0) <= within):
                return p
        return None

    # --- writes --------------------------------------------------------------------------------
    def _new(self, origin: dict, **fields) -> dict:
        now = self.clock()
        return {"pay_id": uuid.uuid4().hex, "origin": dict(origin or {}), "created_at": now,
                "updated_at": now, **fields}

    async def ask(self, *, origin: dict, question: str, amount: int | None, pix_key: str | None,
                  payee: str | None, why: str | None, excerpt: str | None,
                  loop_id: str | None, lang: str | None, record: dict | None = None) -> dict:
        """She needs his answer: open an asking payment (or ask again on the one already open).
        A new one replaces whatever was asking before."""
        now = self.clock()
        if record is not None and self._items.get(record["pay_id"], {}).get("status") == ASKING:
            p = self._items[record["pay_id"]]
        else:
            for old in self._live(ASKING):
                await self._close(self._items[old["pay_id"]], "dropped", reason="superseded")
            p = self._new(origin, excerpt=(excerpt or "")[-3000:], origin_lang=lang)
        p.update(status=ASKING, question=question, amount=amount, pix_key=pix_key or None,
                 payee=payee or None, why=why or None, lang=lang or p.get("lang"),
                 loop_id=loop_id or p.get("loop_id"), updated_at=now,
                 expires_at=now + max(1, int(self.s.pay_ask_minutes)) * 60)
        self._items[p["pay_id"]] = p
        await self._save(p)
        await self.hold.hold(self.self_jids, int(p["expires_at"] - now))
        return self.get(p["pay_id"])

    async def request(self, *, origin: dict, amount: int | None, pix_key: str, payee: str | None,
                      why: str | None, loop_id: str | None, lang: str | None,
                      bank_msg_id: str | None, text: str, record: dict | None = None,
                      note: str | None = None) -> dict:
        """The bank was asked. From an asking payment when `record` is one, else a new one."""
        now = self.clock()
        was_asking = record is not None and record["pay_id"] in self._items
        p = self._items[record["pay_id"]] if was_asking else self._new(origin, origin_lang=lang)
        p["note"] = note or None
        p.update(status=REQUESTED, amount=amount, pix_key=pix_key, payee=payee or p.get("payee"),
                 why=why or p.get("why"), lang=lang or p.get("lang"),
                 loop_id=loop_id or p.get("loop_id"), bank_msg_id=bank_msg_id, bank_text=text,
                 requested_at=now, updated_at=now, question=None,
                 expires_at=now + max(1, int(self.s.pay_wait_minutes)) * 60)
        self._items[p["pay_id"]] = p
        await self._save(p)
        await self.hold.hold(self.bank_jids, int(p["expires_at"] - now))
        if was_asking:
            await self._release_idle()
        return self.get(p["pay_id"])

    async def update(self, pay_id: str | None, **fields) -> dict | None:
        p = self._items.get(pay_id or "")
        if p is None:
            return None
        p.update(fields, updated_at=self.clock())
        await self._save(p)
        return self.get(pay_id)

    async def close(self, pay_id: str | None, status: str, *, reason: str | None = None,
                    **fields) -> dict | None:
        p = self._items.get(pay_id or "")
        if p is None or p.get("status") not in OPEN:
            return None
        p.update(fields)
        await self._close(p, status, reason=reason)
        return self.get(pay_id)

    async def _close(self, p: dict, status: str, *, reason: str | None) -> None:
        now = self.clock()
        p.update(status=status, closed_at=now, updated_at=now, close_reason=reason)
        await self._save(p)
        await self._release_idle()

    async def _release_idle(self) -> None:
        """Let go of a chat nothing is waiting in any more."""
        if not self._live(ASKING):
            await self.hold.release(self.self_jids)
        if not self._live(REQUESTED):
            await self.hold.release(self.bank_jids)

    # --- persistence ---------------------------------------------------------------------------
    async def _save(self, p: dict) -> None:
        if self.db is None:
            return
        try:
            await self.db.upsert(p)
        except Exception as exc:
            log.warning("payment %s not saved: %s", p.get("pay_id"), exc)

    async def load(self) -> None:
        if self.db is None:
            return
        for p in await self.db.load(since=self.clock() - KEPT_DAYS * 86400):
            self._items[p["pay_id"]] = p

    # --- the sweeper ---------------------------------------------------------------------------
    async def sweep_once(self) -> list[dict]:
        """Close what ran out of time (he is told), hold the chats of what still waits again, so
        a dispatcher that restarted without its Redis keeps forwarding, and forget the old."""
        now = self.clock()
        expired = []
        for p in list(self._items.values()):
            if p.get("status") in OPEN and float(p.get("expires_at") or 0) <= now:
                was = p["status"]
                await self._close(p, "expired", reason=f"no_answer_{was}")
                closed = {**self.get(p["pay_id"]), "was": was}
                expired.append(closed)
                if self.on_expired is not None:
                    try:
                        await self.on_expired(closed)
                    except Exception as exc:  # telling him must never break the sweep
                        log.warning("payment expiry note failed: %s", exc)
        asking, requested = self._live(ASKING), self._live(REQUESTED)
        if asking:
            await self.hold.hold(self.self_jids, int(max(p["expires_at"] for p in asking) - now))
        if requested:
            await self.hold.hold(self.bank_jids,
                                 int(max(p["expires_at"] for p in requested) - now))
        if self.on_sweep is not None:
            try:
                await self.on_sweep()
            except Exception as exc:
                log.warning("payment sweep hook failed: %s", exc)
        for pid, p in list(self._items.items()):
            if p.get("status") not in OPEN and \
                    now - float(p.get("closed_at") or now) > KEPT_DAYS * 86400:
                self._items.pop(pid, None)
        return expired

    def start(self) -> None:
        if self._task is not None:
            return

        async def _loop() -> None:
            while True:
                try:
                    await asyncio.sleep(max(15, int(self.s.pay_sweep_seconds)))
                    await self.sweep_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # a broken sweep must never end the task
                    log.warning("payment sweep failed: %s", exc)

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


class PayDB:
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
        CREATE TABLE IF NOT EXISTS {s}.pay_requests (
            pay_id     text PRIMARY KEY,
            status     text NOT NULL,
            origin_key text,
            loop_id    text,
            data       jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now()
        );
        CREATE INDEX IF NOT EXISTS pay_requests_status ON {s}.pay_requests (status);
        """

    async def upsert(self, p: dict) -> None:
        s = self.schema
        async with self._pool.connection() as conn:
            await conn.execute(
                f"""INSERT INTO {s}.pay_requests (pay_id, status, origin_key, loop_id, data)
                    VALUES (%s, %s, %s, %s, %s::jsonb)
                    ON CONFLICT (pay_id) DO UPDATE SET
                        status = EXCLUDED.status, loop_id = EXCLUDED.loop_id,
                        data = EXCLUDED.data, updated_at = now()""",
                (p["pay_id"], p["status"], (p.get("origin") or {}).get("key"), p.get("loop_id"),
                 json.dumps(p)),
            )

    async def load(self, *, since: float) -> list[dict]:
        """The payments still open, and the finished ones recent enough to remember a key by."""
        s = self.schema
        async with self._pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    f"""SELECT data FROM {s}.pay_requests
                         WHERE status = ANY(%s) OR updated_at > to_timestamp(%s)""",
                    (list(OPEN), float(since)))
                return [r[0] if isinstance(r[0], dict) else json.loads(r[0])
                        for r in await cur.fetchall()]

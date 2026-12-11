"""Sending for the WhatsApp MCP server: one text, from the owner's own account, to one chat.

A send goes out only after every step below, in this order:
  1. the switch: MCP_SEND_ENABLED is "true";
  2. the recipient: a chat the index holds, a group WhatsApp says he is in, or a phone number
     WhatsApp says is on it; a reply quotes a message of that same chat;
  3. the text: not empty, at most MAX_CHARS;
  4. the record: a row in mcp_log.sends, written BEFORE the send ("sending"); no row, no send.
Then Evolution sends it and the row says how it ended.

What stops a send he did not want is Claude Code's `ask` permission rule on this tool, which
shows him every send and waits. There is no cap on how many: his choice (2026-12-10).

Lisa does not see these sends as they happen. Evolution posts no webhook for a message it sends
itself (checked live on 2026-12-11: two sends, no MESSAGES_UPSERT), which is also why her own
replies never reach the dispatcher. So a text opening with @lisa does not summon her, and nothing
sent here answers her open windows or the fix desk. It is stored like any message of his, so she
reads it in the chat's history the next time he tags her. The owner said she may act on these
sends (2026-12-11); making her do so would need the dispatcher to be handed them."""
from __future__ import annotations

import logging
import re
import time
from typing import Any, Optional

from ..clients.evolution import send_target
from ..history.index_text import bare_jid
from ..history.sql_schema import ident
from ..history.tools import fmt_ts
from .reader import ReadError, Reader, _digits, e164_digits

log = logging.getLogger("mary.mcp.send")

MAX_CHARS = 4000


class SendRefused(ReadError):
    """A send that did not go out, and why. Raised before anything left the server."""

    def __init__(self, rule: str, message: str) -> None:
        super().__init__(message)
        self.rule = rule


# --- the record -------------------------------------------------------------------------------

class SendLog:
    """mcp_log.sends: one row per attempt. The role whatsapp_mcp owns the schema; nothing else
    writes here. A connection per call: sends are rare, and the reads keep their own pool."""

    def __init__(self, dsn: str, *, schema: str = "mcp_log", tz: str = "America/Sao_Paulo") -> None:
        self.dsn = dsn
        self.schema = ident(schema)
        self.tz = tz
        self.ready = False

    async def _exec(self, sql: str, params: Any = None, *, fetch: bool = False):
        import psycopg

        async with await psycopg.AsyncConnection.connect(
                self.dsn, autocommit=True, application_name="whatsapp_mcp_send",
                connect_timeout=5) as conn:
            cur = await conn.execute(sql, params)
            return await cur.fetchall() if fetch else None

    async def open(self) -> None:
        s = self.schema
        await self._exec(f"""
            CREATE TABLE IF NOT EXISTS {s}.sends (
                id             bigserial PRIMARY KEY,
                ts             timestamptz NOT NULL DEFAULT now(),
                chat           text,
                target         text,
                text           text NOT NULL,
                reply_to       text,
                wa_message_id  text,
                outcome        text NOT NULL,  -- sending | sent | failed | refused
                rule           text,           -- refused: the rule; failed: what failed
                client         text            -- which app asked (from the MCP handshake)
            )""")
        self.ready = True

    async def start(self, *, chat: str, target: str, text: str, reply_to: Optional[str],
                    client: Optional[str]) -> int:
        rows = await self._exec(
            f"INSERT INTO {self.schema}.sends (chat, target, text, reply_to, outcome, client) "
            f"VALUES (%s, %s, %s, %s, 'sending', %s) RETURNING id",
            (chat, target, text, reply_to, client), fetch=True)
        return int(rows[0][0])

    async def finish(self, row_id: int, outcome: str, *, wa_id: Optional[str] = None,
                     rule: Optional[str] = None) -> None:
        await self._exec(f"UPDATE {self.schema}.sends SET outcome = %s, wa_message_id = %s, "
                         f"rule = %s WHERE id = %s", (outcome, wa_id or None, rule, row_id))

    async def refused(self, *, chat: Optional[str], text: str, rule: str,
                      client: Optional[str]) -> None:
        await self._exec(f"INSERT INTO {self.schema}.sends (chat, text, outcome, rule, client) "
                         f"VALUES (%s, %s, 'refused', %s, %s)", (chat, text or "", rule, client))

    async def sent_today(self) -> int:
        rows = await self._exec(
            f"SELECT count(*) FROM {self.schema}.sends WHERE outcome = 'sent' "
            f"AND ts >= (date_trunc('day', now() AT TIME ZONE %s) AT TIME ZONE %s)",
            (self.tz, self.tz), fetch=True)
        return int(rows[0][0])


# --- the sender -------------------------------------------------------------------------------

class Sender:
    def __init__(self, reader: Reader, *, enabled: bool, log_store: Any, clock=time.time) -> None:
        self.reader = reader
        self.enabled = enabled
        self.log = log_store
        self.clock = clock

    async def state(self) -> str:
        if not self.enabled:
            return "off (MCP_SEND_ENABLED is not true)."
        if self.log is None or not getattr(self.log, "ready", False):
            return "on, but not ready: its record (mcp_log.sends) cannot be reached, so it refuses."
        try:
            n = await self.log.sent_today()
            today = f" {n} sent today."
        except Exception:
            today = ""
        return f"on. Every send waits for the owner's yes in Claude Code.{today}"

    async def _refuse(self, rule: str, message: str, *, chat: Optional[str], text: str,
                      client: Optional[str]) -> SendRefused:
        if self.log is not None and getattr(self.log, "ready", False):
            try:
                await self.log.refused(chat=chat, text=text, rule=rule, client=client)
            except Exception as exc:
                log.warning("send refusal not recorded: %s", exc)
        return SendRefused(rule, message)

    @staticmethod
    def _check_text(body: str) -> Optional[tuple[str, str]]:
        if not body:
            return "empty", "The text is empty. Nothing was sent."
        if len(body) > MAX_CHARS:
            return "too_long", (f"The text has {len(body)} characters; at most {MAX_CHARS} go in "
                                f"one message. Nothing was sent.")
        return None

    async def _recipient(self, chat: str) -> tuple[str, str, str]:
        """(chat key, what Evolution sends to, a label for the answer). Raises SendRefused for
        a recipient the rules leave out, ReadError for a name."""
        r = self.reader
        raw = str(chat or "").strip()
        if "@" not in raw and len(_digits(raw)) >= 8 and not re.search(r"[^\d\s()+.-]", raw):
            raw = f"{e164_digits(raw)}@s.whatsapp.net"   # a typed number, national or not
        key = await r._chat_key(r.box(), raw)            # a name is refused with its keys
        sums = await r.store.chat_summaries([key]) or {}
        summary = sums.get(key)
        if summary is None and key.endswith("@lid"):     # an @lid whose chat is keyed by phone
            canon = next((p.get("canonical") for p in await r._people()
                          if bare_jid(p.get("jid")) == key and p.get("canonical")), None)
            if canon and canon != key:
                summary = (await r.store.chat_summaries([canon]) or {}).get(canon)
                key = canon if summary else key
        if summary:
            label = r.box().chat_label(key, summary.get("name"))
            return key, send_target(key, summary.get("phone")), label
        if key.endswith("@g.us"):
            info = await r.evo.group_info(key)
            if not info:
                raise SendRefused("unknown_group", f"{key} is not a group the owner is in, as far "
                                                   f"as WhatsApp says. Nothing was sent.")
            return key, key, f"{info.get('subject') or 'group'} ({key})"
        if key.endswith("@s.whatsapp.net"):
            digits = key.split("@")[0]
            check = await r.evo.whatsapp_numbers([digits])
            if check is None:
                raise SendRefused("check_failed", f"WhatsApp could not be asked whether +{digits} "
                                                  f"is on it. Nothing was sent.")
            row = next((x for x in check if _digits(x.get("number")) == digits), check[0] if check else {})
            if not row.get("exists"):
                raise SendRefused("not_on_whatsapp", f"+{digits} is not on WhatsApp. Nothing was sent.")
            return key, digits, f"+{digits} (no chat yet)"
        raise SendRefused("unknown_chat", f"The owner has no chat with {key}. Use the person's "
                                          f"phone number, or find their key with find_contact. "
                                          f"Nothing was sent.")

    async def send(self, *, chat: str, text: str, reply_to_msg_id: Optional[str] = None,
                   client: Optional[str] = None) -> str:
        if not self.enabled:
            raise SendRefused("off", "Sending is switched off on the server (MCP_SEND_ENABLED). "
                                     "Nothing was sent.")
        body = (text or "").strip()
        try:
            key, target, label = await self._recipient(chat)
        except SendRefused as e:
            raise await self._refuse(e.rule, str(e), chat=str(chat), text=body,
                                     client=client) from None
        except ReadError as e:
            raise await self._refuse("unknown_chat", f"{e} Nothing was sent.", chat=str(chat),
                                     text=body, client=client) from None
        bad = self._check_text(body)
        if bad:
            raise await self._refuse(bad[0], bad[1], chat=key, text=body, client=client)

        quoted = None
        reply_to = (reply_to_msg_id or "").strip()[:100] or None
        if reply_to:
            hit = await self.reader.store.get_message(reply_to)
            if not hit:  # from the last minute, not indexed yet: among WhatsApp's newest
                rec = next((r for r in await self.reader._recent(key) if r.get("id") == reply_to),
                           None)
                hit = {"chat": key, "from_me": bool(rec.get("from_me"))} if rec else None
            if not hit or hit.get("chat") != key:
                raise await self._refuse("reply_elsewhere", f"{reply_to} is not a message of "
                                         f"{label}, so it cannot be replied to there. Nothing "
                                         f"was sent.", chat=key, text=body, client=client)
            quoted = {"remoteJid": key, "fromMe": bool(hit.get("from_me")), "id": reply_to}

        if self.log is None or not getattr(self.log, "ready", False):
            raise SendRefused("no_record", "The send record (mcp_log.sends) cannot be reached, "
                                           "so nothing was sent.")
        try:
            row = await self.log.start(chat=key, target=target, text=body, reply_to=reply_to,
                                       client=client)
        except Exception as exc:
            log.warning("send record failed: %s", exc)
            raise SendRefused("no_record", "The send could not be recorded, so nothing was "
                                           "sent.") from None

        wa_id = await self.reader.evo.send_text(target, body, quoted=quoted)
        if wa_id is None:
            await self._finish(row, "failed", rule="evolution")
            raise SendRefused("send_failed", "Evolution did not send it (see status). It may be "
                              "safe to try again; nothing went out as far as Evolution says.")
        await self._finish(row, "sent", wa_id=wa_id)
        when = fmt_ts(int(self.clock()), self.reader.tz)
        what = f"message {wa_id}" if wa_id else "WhatsApp returned no id"
        return (f"Sent to {label} at {when} ({what}). It went out as {self.reader.owner}'s own "
                f"message.")

    async def _finish(self, row: int, outcome: str, **kw) -> None:
        try:
            await self.log.finish(row, outcome, **kw)
        except Exception as exc:
            log.warning("send record not updated (row %s → %s): %s", row, outcome, exc)

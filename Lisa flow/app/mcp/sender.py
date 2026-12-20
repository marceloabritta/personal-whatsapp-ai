"""Sending for the WhatsApp MCP server: one text, picture or file, from the owner's own account,
to one chat.

A send goes out only after every step below, in this order:
  1. the switch: MCP_SEND_ENABLED is "true";
  2. the recipient: a chat the index holds, a group WhatsApp says he is in, or a phone number
     WhatsApp says is on it; a reply quotes a message of that same chat;
  3. the text: not empty, at most MAX_CHARS; with a file it is the caption, which may be empty
     and holds at most MAX_CAPTION;
  4. the file, when there is one (outfile.py): downloaded from a link, re-downloaded from a
     message of his WhatsApp, or written from text; at most MAX_FILE_BYTES. It is held in memory
     only: nothing is written to the droplet's disk, so there is nothing to clean up after;
  5. the record: a row in mcp_log.sends, written BEFORE the send ("sending"); no row, no send.
Then Evolution sends it, the dispatcher is handed it (see Handoff), and the row says how it ended.

What stops a send he did not want is Claude Code's `ask` permission rule on this tool, which
shows him every send and waits. There is no cap on how many: his choice (2026-12-10).

Lisa takes each send as a message he typed. Evolution posts no webhook for a message it sends
itself (checked live on 2026-12-11), so the server hands every send to the dispatcher, shaped as
the webhook Evolution posts for his typing. A text opening with @lisa summons her, one in a chat
where she waits on his answer answers her, and "fix it" in his chat with himself answers the fix
desk. The owner chose that (2026-12-11): a message that comes from here is one he approved."""
from __future__ import annotations

import base64
import logging
import re
import time
from typing import Any, Optional

from ..clients.evolution import send_target
from ..history.index_text import bare_jid
from ..history.sql_schema import ident
from ..history.tools import fmt_ts
from . import outfile
from .outfile import FileRefused, Outgoing
from .reader import ReadError, Reader, _digits, e164_digits

log = logging.getLogger("mary.mcp.send")

MAX_CHARS = 4000
MAX_CAPTION = 1024


class SendRefused(ReadError):
    """A send that did not go out, and why. Raised before anything left the server."""

    def __init__(self, rule: str, message: str) -> None:
        super().__init__(message)
        self.rule = rule


# --- the record -------------------------------------------------------------------------------

class SendLog:
    """The server's record, in the schema the role whatsapp_mcp owns (nothing else writes there):
    mcp_log.sends, one row per send attempt, and mcp_log.transcriptions, one per paid
    transcription. A connection per call: both are rare, and the reads keep their own pool."""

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
            );
            ALTER TABLE {s}.sends ADD COLUMN IF NOT EXISTS file_source text;  -- link | msg id | text
            ALTER TABLE {s}.sends ADD COLUMN IF NOT EXISTS file_name   text;
            ALTER TABLE {s}.sends ADD COLUMN IF NOT EXISTS file_type   text;
            ALTER TABLE {s}.sends ADD COLUMN IF NOT EXISTS file_bytes  integer;
            CREATE TABLE IF NOT EXISTS {s}.transcriptions (
                id       bigserial PRIMARY KEY,
                ts       timestamptz NOT NULL DEFAULT now(),
                msg_id   text NOT NULL,
                seconds  integer,
                outcome  text NOT NULL,  -- done | empty | expired | failed
                client   text
            )""")
        self.ready = True

    async def start(self, *, chat: str, target: str, text: str, reply_to: Optional[str],
                    client: Optional[str], file: Optional[dict] = None) -> int:
        f = file or {}
        rows = await self._exec(
            f"INSERT INTO {self.schema}.sends (chat, target, text, reply_to, outcome, client, "
            f"file_source, file_name, file_type, file_bytes) "
            f"VALUES (%s, %s, %s, %s, 'sending', %s, %s, %s, %s, %s) RETURNING id",
            (chat, target, text, reply_to, client, f.get("source"), f.get("name"),
             f.get("type"), f.get("bytes")), fetch=True)
        return int(rows[0][0])

    async def finish(self, row_id: int, outcome: str, *, wa_id: Optional[str] = None,
                     rule: Optional[str] = None) -> None:
        await self._exec(f"UPDATE {self.schema}.sends SET outcome = %s, wa_message_id = %s, "
                         f"rule = %s WHERE id = %s", (outcome, wa_id or None, rule, row_id))

    async def refused(self, *, chat: Optional[str], text: str, rule: str,
                      client: Optional[str], file_source: Optional[str] = None) -> None:
        await self._exec(f"INSERT INTO {self.schema}.sends (chat, text, outcome, rule, client, "
                         f"file_source) VALUES (%s, %s, 'refused', %s, %s, %s)",
                         (chat, text or "", rule, client, file_source))

    async def transcription(self, *, msg_id: str, seconds: int, outcome: str,
                            client: Optional[str]) -> None:
        await self._exec(f"INSERT INTO {self.schema}.transcriptions (msg_id, seconds, outcome, "
                         f"client) VALUES (%s, %s, %s, %s)", (msg_id, seconds, outcome, client))

    async def transcribed_today(self) -> int:
        rows = await self._exec(
            f"SELECT count(*) FROM {self.schema}.transcriptions WHERE outcome = 'done' "
            f"AND ts >= (date_trunc('day', now() AT TIME ZONE %s) AT TIME ZONE %s)",
            (self.tz, self.tz), fetch=True)
        return int(rows[0][0])

    async def sent_today(self) -> int:
        rows = await self._exec(
            f"SELECT count(*) FROM {self.schema}.sends WHERE outcome = 'sent' "
            f"AND ts >= (date_trunc('day', now() AT TIME ZONE %s) AT TIME ZONE %s)",
            (self.tz, self.tz), fetch=True)
        return int(rows[0][0])


# --- the handoff ------------------------------------------------------------------------------

def upsert_payload(record: dict, *, text: str, target: str, wa_id: str, instance: str,
                   push_name: str, now: int) -> dict:
    """A sent message as the MESSAGES_UPSERT webhook Evolution posts for what he types, built from
    Evolution's own record of the send (its key, message, contextInfo and time), so the dispatcher
    and Lisa read it exactly as they read his typing."""
    data = dict(record or {})
    key = dict(data.get("key") or {})
    if not key.get("remoteJid"):
        key["remoteJid"] = target if "@" in target else f"{target}@s.whatsapp.net"
    key["fromMe"] = True
    key["id"] = key.get("id") or wa_id
    data["key"] = key
    if not data.get("message"):
        data["message"] = {"conversation": text}
    if not data.get("messageTimestamp"):
        data["messageTimestamp"] = now
    if not data.get("pushName"):
        data["pushName"] = push_name
    return {"event": "messages.upsert", "instance": instance, "data": data,
            "origin": "whatsapp_mcp"}


class Handoff:
    """Posts a send to the dispatcher's webhook (DISPATCHER_URL), where it is routed like a message
    he typed. Returns None when the dispatcher took it, else why not."""

    def __init__(self, url: str, *, timeout: float = 5.0) -> None:
        self.url = url
        self.timeout = timeout

    async def hand(self, body: dict) -> Optional[str]:
        import httpx

        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(self.url, json=body)
        except httpx.HTTPError as exc:
            return f"the dispatcher could not be reached ({type(exc).__name__})"
        return None if resp.status_code < 300 else f"the dispatcher answered {resp.status_code}"


# --- the sender -------------------------------------------------------------------------------

class Sender:
    def __init__(self, reader: Reader, *, enabled: bool, log_store: Any, handoff: Any = None,
                 instance: str = "secretaria", clock=time.time, media: Any = None,
                 fetch_url: Any = None, max_file_bytes: int = outfile.MAX_FILE_BYTES) -> None:
        self.media = media              # Lisa's media seam: a file of his WhatsApp, by message id
        self.fetch_url = fetch_url or outfile.fetch_url
        self.max_file_bytes = max_file_bytes
        self.reader = reader
        self.enabled = enabled
        self.log = log_store
        self.handoff = handoff
        self.instance = instance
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
        lisa = ("Lisa gets each send as his own message" if self.handoff is not None
                else "Lisa is not told of sends (no DISPATCHER_URL)")
        return (f"on: text, and pictures or files from a link, a WhatsApp message or text (up to "
                f"{outfile.mb(self.max_file_bytes)}). Every send waits for the owner's yes in "
                f"Claude Code; {lisa}.{today}")

    async def _refuse(self, rule: str, message: str, *, chat: Optional[str], text: str,
                      client: Optional[str], file_source: Optional[str] = None) -> SendRefused:
        if self.log is not None and getattr(self.log, "ready", False):
            try:
                await self.log.refused(chat=chat, text=text, rule=rule, client=client,
                                       **({"file_source": file_source} if file_source else {}))
            except Exception as exc:
                log.warning("send refusal not recorded: %s", exc)
        return SendRefused(rule, message)

    @staticmethod
    def _check_text(body: str, *, caption: bool = False) -> Optional[tuple[str, str]]:
        if caption:
            if len(body) > MAX_CAPTION:
                return "too_long", (f"The caption has {len(body)} characters; at most "
                                    f"{MAX_CAPTION} go with a file. Send the long text as its own "
                                    f"message. Nothing was sent.")
            return None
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

    async def _file(self, *, url: Optional[str], msg_id: Optional[str], text: Optional[str],
                    name: Optional[str], as_document: bool) -> Outgoing:
        """The file to send, from the one source given. Raises FileRefused."""
        cap = self.max_file_bytes
        if url:
            got = await self.fetch_url(url, max_bytes=cap)
        elif msg_id:
            if self.media is None:
                raise FileRefused("no_media", "This server cannot re-download files from "
                                              "WhatsApp. Nothing was sent.")
            res = await self.media.fetch(msg_id, max_bytes=cap) or {}
            if not res.get("ok") or not res.get("base64"):
                err = res.get("error") or "failed"
                why = {"expired": "WhatsApp no longer serves that file (it keeps files about 17 "
                                  "days)",
                       "too_large": f"it is larger than {outfile.mb(cap)}, the most this server "
                                    f"sends",
                       "not_media": "that message holds no file"}.get(err, "the download failed")
                raise FileRefused(f"source_{err}", f"{msg_id}: {why}. Nothing was sent.")
            got = outfile.Fetched(base64.b64decode(res["base64"]),
                                  (res.get("mimetype") or "").split(";")[0].strip().lower(),
                                  outfile.clean_name(res.get("file_name")))
        else:
            got = outfile.from_text(text or "", name or "")
        out = outfile.prepare(got, name=name, as_document=as_document, from_link=bool(url))
        if len(out.data) > cap:
            raise FileRefused("too_large", f"The file is {outfile.mb(len(out.data))}; at most "
                                           f"{outfile.mb(cap)} goes in one send. Nothing was sent.")
        return out

    async def send(self, *, chat: str, text: str = "", reply_to_msg_id: Optional[str] = None,
                   client: Optional[str] = None, file_url: Optional[str] = None,
                   file_msg_id: Optional[str] = None, file_text: Optional[str] = None,
                   file_name: Optional[str] = None, as_document: bool = False) -> str:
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
        file_url = (file_url or "").strip() or None
        file_msg_id = (file_msg_id or "").strip()[:100] or None
        file_text = file_text if (file_text or "").strip() else None
        sources = [x for x in (file_url, file_msg_id, file_text) if x]
        source = (file_url[:500] if file_url else file_msg_id if file_msg_id
                  else "text" if file_text else None)
        if len(sources) > 1:
            raise await self._refuse("bad_file", "Give one of file_url, file_msg_id or file_text, "
                                     "not several: one file goes in a message. Nothing was sent.",
                                     chat=key, text=body, client=client, file_source=source)
        if not sources and ((file_name or "").strip() or as_document):
            raise await self._refuse("bad_file", "file_name and as_document go with a file: give "
                                     "file_url, file_msg_id or file_text. Nothing was sent.",
                                     chat=key, text=body, client=client)
        bad = self._check_text(body, caption=bool(sources))
        if bad:
            raise await self._refuse(bad[0], bad[1], chat=key, text=body, client=client,
                                     file_source=source)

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

        out: Optional[Outgoing] = None
        if sources:
            if self.log is None or not getattr(self.log, "ready", False):  # before any download
                raise SendRefused("no_record", "The send record (mcp_log.sends) cannot be "
                                               "reached, so nothing was sent.")
            try:
                out = await self._file(url=file_url, msg_id=file_msg_id, text=file_text,
                                       name=file_name, as_document=bool(as_document))
            except FileRefused as e:
                raise await self._refuse(e.rule, str(e), chat=key, text=body, client=client,
                                         file_source=source) from None

        if self.log is None or not getattr(self.log, "ready", False):
            raise SendRefused("no_record", "The send record (mcp_log.sends) cannot be reached, "
                                           "so nothing was sent.")
        try:
            row = await self.log.start(
                chat=key, target=target, text=body, reply_to=reply_to, client=client,
                **({"file": {"source": source, "name": out.name, "type": out.mimetype,
                             "bytes": len(out.data)}} if out else {}))
        except Exception as exc:
            log.warning("send record failed: %s", exc)
            raise SendRefused("no_record", "The send could not be recorded, so nothing was "
                                           "sent.") from None

        if out is None:
            record = await self.reader.evo.send_text_record(target, body, quoted=quoted)
        else:
            record = await self.reader.evo.send_media_record(
                target, mediatype=out.mediatype, mimetype=out.mimetype,
                media_b64=base64.b64encode(out.data).decode(), filename=out.name, caption=body,
                quoted=quoted)
        if record is None:
            await self._finish(row, "failed", rule="evolution")
            raise SendRefused("send_failed", "Evolution did not send it (see status). It may be "
                              "safe to try again; nothing went out as far as Evolution says.")
        wa_id = (record.get("key") or {}).get("id") or ""
        not_told = await self._hand_to_lisa(record, body=body, target=target, wa_id=wa_id)
        await self._finish(row, "sent", wa_id=wa_id,
                           rule=f"not_handed: {not_told}"[:200] if not_told else None)
        when = fmt_ts(int(self.clock()), self.reader.tz)
        what = f"message {wa_id}" if wa_id else "WhatsApp returned no id"
        lisa = (f" Lisa was not told: {not_told}." if not_told
                else " Lisa got it as his, as if he had typed it.")
        if out is None:
            return (f"Sent to {label} at {when} ({what}). It went out as {self.reader.owner}'s "
                    f"own message.{lisa}")
        note = f"; {out.note}" if out.note else ""
        cap = " with the caption" if body else ""
        return (f"Sent the {out.what} {out.name} ({out.mimetype}, {outfile.mb(len(out.data))}"
                f"{note}){cap} to {label} at {when} ({what}). It went out as "
                f"{self.reader.owner}'s own message.{lisa}")

    async def _hand_to_lisa(self, record: dict, *, body: str, target: str,
                            wa_id: str) -> Optional[str]:
        """None once the dispatcher has the send; otherwise why Lisa was not told. The message
        has gone out either way."""
        if self.handoff is None:
            return "this server has no DISPATCHER_URL"
        if not wa_id:
            return "WhatsApp returned no id for it"
        payload = upsert_payload(record, text=body, target=target, wa_id=wa_id,
                                 instance=self.instance, push_name=self.reader.owner,
                                 now=int(self.clock()))
        try:
            return await self.handoff.hand(payload)
        except Exception as exc:
            log.warning("handoff failed: %s", exc)
            return f"the handoff failed ({type(exc).__name__})"

    async def _finish(self, row: int, outcome: str, **kw) -> None:
        try:
            await self.log.finish(row, outcome, **kw)
        except Exception as exc:
            log.warning("send record not updated (row %s → %s): %s", row, outcome, exc)

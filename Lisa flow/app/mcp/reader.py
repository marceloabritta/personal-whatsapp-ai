"""What a Claude session can look up in the owner's WhatsApp, rendered as text.

Search, read and get reuse the history skill's renderers (app/history/tools.py) over the same
lisa_search index, so a line here is the line Lisa's history agent sees:

    3EB0A1 | Tue 2026-10-21 14:03 | Bruno: [voice 1:24] Vi o deck …

The index syncs from Evolution every minute; a chat's latest page also asks Evolution for what the
index has not caught up with yet. Contacts, groups and the connection come from Evolution.

Nothing in this module writes or sends. Every refusal is a ReadError whose message says what to
try instead."""
from __future__ import annotations

import asyncio
import re
import time
from datetime import tzinfo
from typing import Any, Callable, Optional

from ..history.index_text import bare_jid
from ..history.tools import (READ_CHARS, READ_RESULT_CHARS, ToolBox, ToolError, _fit, _iso,
                             _range, fmt_day, fmt_ts, fold)
from ..identity import is_own_message

LIVE_TAIL = 20          # newest messages asked of Evolution on a chat's latest page
CACHE_SECONDS = 300.0   # names and Evolution's contact list are re-read at most this often
DESC_CHARS = 600

_LIVE_KINDS = {"audio": "voice", "image": "image", "video": "video", "document": "document"}
_ADMIN_ORDER = {"superadmin": 0, "admin": 1}


class ReadError(Exception):
    """A lookup that cannot be answered; the message says why and what to try."""


async def _nothing(value: Any = None) -> Any:
    """An awaitable that is already done, for a gather slot with nothing to ask."""
    return [] if value is None else value


def _digits(value: Any) -> str:
    return re.sub(r"\D", "", str(value or ""))


def _usable_name(name: Any) -> Optional[str]:
    """A name worth showing: not empty, not a raw WhatsApp id, not just digits."""
    s = str(name or "").strip()
    if not s or "@" in s or not re.search(r"[^\d\s+().-]", s):
        return None
    return s


def e164_digits(raw: str, region: str = "BR") -> str:
    """A phone number as digits with its country code. A number written with + is read as given;
    10 or 11 bare digits are a number in `region` (the owner's); anything else is taken to already
    start with its country code."""
    s = str(raw or "").strip()
    digits = _digits(s)
    try:
        import phonenumbers

        if s.startswith("+"):
            n = phonenumbers.parse(s, None)
        elif len(digits) in (10, 11):
            n = phonenumbers.parse(digits, region)
        else:
            return digits
        return f"{n.country_code}{n.national_number}"
    except Exception:
        return digits


def _phone_of(jids: list[str]) -> Optional[str]:
    for j in jids:
        if (j or "").endswith("@s.whatsapp.net"):
            return j.split("@")[0].split(":")[0]
    return None


class Reader:
    def __init__(self, store: Any, evolution: Any, *, tz: tzinfo, owner_name: str,
                 clock: Callable[[], float] = time.time) -> None:
        self.store = store
        self.evo = evolution
        self.tz = tz
        self.owner = owner_name
        self.clock = clock
        self._people_cache: tuple[float, list] = (0.0, [])
        self._contacts_cache: tuple[float, list] = (0.0, [])
        self._owner_jid: Optional[str] = None

    # --- shared ---------------------------------------------------------------------------------

    def box(self) -> ToolBox:
        """The history skill's toolbox, for one call: its renderers and argument checks."""
        return ToolBox(self.store, None, tz=self.tz, owner_name=self.owner)

    async def _via_toolbox(self, name: str, args: dict) -> str:
        out = await self.box().run(name, {k: v for k, v in args.items() if v is not None})
        if out.error:
            raise ReadError(out.content)
        return out.content

    async def _chat_key(self, tb: ToolBox, raw: Any) -> str:
        try:
            return await tb.chat_key(raw)
        except ToolError as e:
            raise ReadError(e.message) from None

    def _dates(self, args: dict, lo_key: str = "after", hi_key: str = "before"):
        try:
            return _range({k: v for k, v in args.items() if v}, self.tz, lo_key, hi_key)
        except ToolError as e:
            raise ReadError(e.message) from None

    async def _people(self) -> list[dict]:
        at, rows = self._people_cache
        if not rows or self.clock() - at > CACHE_SECONDS:
            getter = getattr(self.store, "people", None)
            rows = list(await getter() or []) if getter else []
            self._people_cache = (self.clock(), rows)
        return rows

    async def _contacts(self) -> list[dict]:
        at, rows = self._contacts_cache
        if self.evo is not None and (not rows or self.clock() - at > CACHE_SECONDS):
            fresh = list(await self.evo.find_contacts() or [])
            if fresh:  # a failed read keeps the last good list
                rows = fresh
                self._contacts_cache = (self.clock(), rows)
        return rows

    async def _names(self) -> dict[str, str]:
        """jid → the best name known for it: the index's names first, then WhatsApp's push names."""
        out: dict[str, str] = {}
        people, contacts = await asyncio.gather(self._people(), self._contacts())
        for p in people:
            name = next((n for n in (_usable_name(p.get(k)) for k in
                                     ("name", "contact_name", "chat_name", "push_name")) if n), None)
            if not name:
                continue
            for j in (p.get("jid"), p.get("canonical")):
                if j:
                    out.setdefault(bare_jid(j), name)
        for c in contacts:
            j, name = bare_jid(c.get("remoteJid")), _usable_name(c.get("pushName"))
            if j and name:
                out.setdefault(j, name)
        return out

    async def _owner(self) -> Optional[str]:
        if self._owner_jid is None and self.evo is not None:
            self._owner_jid = bare_jid(await self.evo.fetch_owner_jid() or "") or ""
        return self._owner_jid or None

    # --- chats ----------------------------------------------------------------------------------

    async def list_chats(self, *, name: Optional[str] = None, kind: Optional[str] = None,
                         active_after: Optional[str] = None, active_before: Optional[str] = None,
                         limit: int = 30) -> str:
        if kind not in (None, "contact", "group", "self"):
            raise ReadError('kind must be "contact", "group" or "self".')
        lo, hi = self._dates({"active_after": active_after, "active_before": active_before},
                             "active_after", "active_before")
        limit = max(1, min(int(limit or 30), 100))
        name = (name or "").strip()[:80] or None
        rows = list(await self.store.list_chats(name=name, kind=kind, active_after=lo,
                                                active_before=hi, limit=limit) or [])
        noun = "group" if kind == "group" else "chat"
        if not rows:
            return f"No {noun} matches." + (" Try part of the name, or another spelling."
                                            if name else "")
        tb = self.box()
        return _fit(f"{len(rows)} {noun}{'s' if len(rows) != 1 else ''}, most recent first:",
                    [tb.chat_summary(c) for c in rows])

    async def list_groups(self, *, name: Optional[str] = None, limit: int = 30) -> str:
        return await self.list_chats(name=name, kind="group", limit=limit)

    async def read_chat(self, *, chat: str, around_msg_id: Optional[str] = None,
                        after: Optional[str] = None, before: Optional[str] = None,
                        limit: int = 40) -> str:
        tb = self.box()
        key = await self._chat_key(tb, chat)
        lo, hi = self._dates({"after": after, "before": before})
        limit = max(5, min(int(limit or 40), 80))
        around = (around_msg_id or "").strip()[:100] or None
        latest = around is None and lo is None and hi is None
        # The latest page asks Evolution at the same time as the index: it is the slow half.
        res, recent = await asyncio.gather(
            self.store.read_chat(chat=key, around_msg_id=around, after=lo, before=hi, limit=limit),
            self._recent(key) if latest else _nothing())
        res = res or {}
        c = dict(res.get("chat") or {})
        canon = c.get("chat") or key
        msgs = list(res.get("messages") or [])
        more_before = bool(res.get("more_before"))
        live = self._live_tail(canon, msgs, recent)
        if live and len(msgs) + len(live) > limit:
            drop = len(msgs) + len(live) - limit
            msgs, more_before = msgs[drop:], True
        if not msgs and not live:
            if around:
                raise ReadError(f"No message {around} in {canon}, or no such chat.")
            if not c.get("n_messages"):
                raise ReadError(f"No chat with the key {key}. Find the key with list_chats or "
                                f"find_contact.")
            return tb.chat_summary({**c, "chat": canon}) + "\nNo messages in that window."
        if c.get("n_messages"):
            head = tb.chat_summary({**c, "chat": canon})
        else:
            head = f"{tb.chat_label(canon)} — not indexed yet"
        shown = len(msgs) + len(live)
        per = max(200, min(READ_CHARS, READ_RESULT_CHARS // max(1, shown)))
        lines = []
        if more_before and msgs:
            lines.append(f"(earlier messages exist: read with before={_iso(msgs[0].get('ts'), self.tz)})")
        lines += [tb.line(h, chat=False, cap=per) for h in msgs]
        if live:
            lines.append("(newer than the index, read live from WhatsApp:)")
            lines += [tb.line(h, chat=False, cap=per) for h in live]
        if res.get("more_after") and not latest and msgs:
            lines.append(f"(later messages exist: read with after={_iso(msgs[-1].get('ts'), self.tz)})")
        return _fit(head, lines, cap=READ_RESULT_CHARS)

    async def _recent(self, chat: str) -> list[dict]:
        """Evolution's newest messages for this chat; [] when it cannot be asked, so the indexed
        page still stands on its own."""
        if self.evo is None:
            return []
        try:
            return list(await self.evo.recent_messages(chat, LIVE_TAIL) or [])
        except Exception:
            return []

    def _live_tail(self, chat: str, indexed: list[dict], recs: list[dict]) -> list[dict]:
        """Of Evolution's newest messages, the ones the index has not caught up with yet."""
        seen = {h.get("msg_id") for h in indexed}
        last = max((int(h.get("ts") or 0) for h in indexed), default=0)
        out: list[dict] = []
        for r in recs or []:
            rid = r.get("id")
            if not rid or rid in seen or int(r.get("ts") or 0) < last:
                continue
            kind = _LIVE_KINDS.get(r.get("media_type") or "", "text")
            text = (r.get("text") or "").strip()
            if kind == "text" and not text:
                continue  # reactions, deletes, edits and other protocol rows: not messages
            from_me = bool(r.get("from_me"))
            out.append({
                "msg_id": rid, "chat": chat, "ts": int(r.get("ts") or 0), "from_me": from_me,
                "by_lisa": from_me and is_own_message(text, self.owner),
                "sender": None if from_me else _usable_name(r.get("push_name")),
                "kind": kind, "text": text, "file_name": r.get("media_filename"),
                "mimetype": r.get("media_mimetype"),
                "transcript": "pending" if kind == "voice" else None,
            })
        return out

    # --- messages -------------------------------------------------------------------------------

    async def search_messages(self, **args: Any) -> str:
        return await self._via_toolbox("search_messages", args)

    async def get_message(self, msg_id: str) -> str:
        return await self._via_toolbox("get_message", {"msg_id": msg_id})

    # --- people ---------------------------------------------------------------------------------

    async def find_contact(self, query: str, limit: int = 10) -> str:
        q = (query or "").strip()[:80]
        if not q:
            raise ReadError("query is empty: give part of a name, or a phone number.")
        limit = max(1, min(int(limit or 10), 30))
        people, contacts = await asyncio.gather(self._people(), self._contacts())
        canon_of ={bare_jid(p["jid"]): p.get("canonical") or p["jid"] for p in people if p.get("jid")}
        found: dict[str, dict] = {}

        def add(canon: str, names=(), jid: Optional[str] = None) -> None:
            canon = bare_jid(canon)
            if not canon or canon.endswith("@g.us"):
                return
            e = found.setdefault(canon, {"names": [], "jids": {canon}})
            for n in names:
                n = _usable_name(n)
                if n and n not in e["names"]:
                    e["names"].append(n)
            if jid:
                e["jids"].add(bare_jid(jid))

        def names_of(p: dict) -> list:
            return [p.get("name"), p.get("contact_name"), p.get("chat_name"), p.get("push_name")]

        notes: list[str] = []
        phone_mode = len(_digits(q)) >= 8 and not re.search(r"[^\d\s()+.-]", q)
        if phone_mode:
            # Only a phone jid's digits are a phone number: an @lid's are WhatsApp's hidden id.
            want = e164_digits(q)
            phone_jid = f"{want}@s.whatsapp.net"
            for p in people:
                if phone_jid in (bare_jid(p["jid"]), bare_jid(p.get("canonical"))):
                    add(p.get("canonical") or p["jid"], names_of(p), p["jid"])
            for c in contacts:
                j = bare_jid(c.get("remoteJid"))
                if j == phone_jid:
                    add(canon_of.get(j, j), [c.get("pushName")], j)
            if not found:  # nobody the owner knows: ask WhatsApp whether the number is on it
                check = await self.evo.whatsapp_numbers([want]) if self.evo is not None else None
                row = (check or [{}])[0] if check is not None else None
                if row is None:
                    notes.append(f"No contact has +{want}, and WhatsApp could not be asked "
                                 f"whether the number is on it.")
                elif not row.get("exists"):
                    notes.append(f"+{want} is not on WhatsApp.")
                else:
                    jid = bare_jid(row.get("jid") or f"{want}@s.whatsapp.net")
                    notes.append(f"+{want} is on WhatsApp as {jid}; the owner has no chat with "
                                 f"it yet.")
        else:
            words = fold(q).split()

            def hit(names) -> bool:
                return any(all(w in fold(n) for w in words)
                           for n in (_usable_name(x) for x in names) if n)

            for p in people:
                if hit(names_of(p)):
                    add(p.get("canonical") or p["jid"], names_of(p), p["jid"])
            for c in contacts:
                if hit([c.get("pushName")]):
                    j = bare_jid(c.get("remoteJid"))
                    add(canon_of.get(j, j), [c.get("pushName")], j)
            for ch in await self.store.list_chats(name=q, kind="contact", limit=limit) or []:
                add(ch["chat"], [ch.get("name")])

        if not found:
            if notes:
                return "\n".join(notes)
            return (f'No contact matches "{q}". Try part of the name, another spelling, or the '
                    f"phone number.")
        summaries = {}
        getter = getattr(self.store, "chat_summaries", None)
        if getter:
            summaries = await getter(list(found)) or {}

        def order(item):
            canon, _ = item
            s = summaries.get(canon) or {}
            return (0 if s.get("n_messages") else 1, -(s.get("last_ts") or 0), canon)

        lines = []
        for canon, e in sorted(found.items(), key=order)[:limit]:
            s = summaries.get(canon) or {}
            names = list(e["names"])
            if s.get("name") and _usable_name(s["name"]) and s["name"] not in names:
                names.insert(0, s["name"])
            label = names[0] if names else "(no name)"
            if len(names) > 1:
                label += f" (also: {', '.join(names[1:4])})"
            phone = _phone_of([canon, *sorted(e["jids"])])
            bits = [label, canon, f"+{phone}" if phone else "number hidden by WhatsApp"]
            if s.get("n_messages"):
                bits.append(f"chat: {s['n_messages']} messages, last {fmt_day(s.get('last_ts'), self.tz)}")
            else:
                bits.append("no chat yet")
            lines.append(" | ".join(bits))
        more = len(found) - len(lines)
        head = f"{len(found)} contact{'s' if len(found) != 1 else ''} match"
        head += f", showing {len(lines)}:" if more > 0 else ":"
        return _fit(head, lines + notes)

    async def group_info(self, chat: str) -> str:
        tb = self.box()
        key = await self._chat_key(tb, chat)
        if not key.endswith("@g.us"):
            raise ReadError(f"{key} is not a group. Group keys end in @g.us; find one with "
                            f"list_groups.")
        if self.evo is None:
            raise ReadError("Evolution is not configured, so groups cannot be read.")
        getter = getattr(self.store, "chat_summaries", None)
        info, names, me, sums = await asyncio.gather(
            self.evo.group_info(key), self._names(), self._owner(),
            getter([key]) if getter else _nothing({}))
        if not info:
            raise ReadError(f"WhatsApp did not return {key}: the owner may have left it, or "
                            f"WhatsApp is not connected (see status).")
        summary = (sums or {}).get(key) or {}

        members = []
        for p in info.get("participants") or []:
            ids = [bare_jid(x) for x in (p.get("id"), p.get("phoneNumber"), p.get("jid"),
                                         p.get("lid")) if x]
            is_me = bool(me) and me in ids
            name = f"{self.owner} (you)" if is_me else next(
                (names[i] for i in ids if names.get(i)), None)
            phone = _phone_of(ids)
            admin = p.get("admin") or None
            members.append((_ADMIN_ORDER.get(admin, 2), 0 if name else 1, fold(name or ""),
                            " | ".join([name or "(no name)", f"+{phone}" if phone else
                                        (ids[0] if ids else "?"), *([admin] if admin else [])])))
        members.sort()

        subject = info.get("subject") or summary.get("name") or "(no subject)"
        lines = [f"{subject} ({key})"]
        facts = [f"{info.get('size') or len(members)} members"]
        if info.get("creation"):
            facts.append(f"created {fmt_day(info['creation'], self.tz)}")
        owner = bare_jid(info.get("owner") or "")
        if owner:
            facts.append(f"by {f'{self.owner} (you)' if owner == me else names.get(owner) or owner}")
        lines.append(", ".join(facts))
        if info.get("announce"):
            lines.append("Only admins can send messages.")
        if info.get("restrict"):
            lines.append("Only admins can edit the group's info.")
        if info.get("isCommunity"):
            lines.append("This is a community.")
        if summary.get("n_messages"):
            lines.append(f"Index: {summary['n_messages']} messages, "
                         f"{fmt_day(summary.get('first_ts'), self.tz)} to "
                         f"{fmt_day(summary.get('last_ts'), self.tz)}.")
        desc = (info.get("desc") or "").strip()
        if desc:
            lines.append("Description (written by members): " +
                         (desc if len(desc) <= DESC_CHARS else desc[:DESC_CHARS] + " …"))
        lines.append("Members (name | number | role):")
        return _fit("\n".join(lines), [m[3] for m in members])

    # --- state ----------------------------------------------------------------------------------

    async def status(self, *, sending: str, files: Optional[str] = None) -> str:
        state = await self.evo.connection_state() if self.evo is not None else None
        cov = await self.store.coverage() or {}
        lines = []
        if state == "open":
            lines.append("WhatsApp: linked and connected.")
        elif state is None:
            lines.append("WhatsApp: Evolution could not be reached.")
        else:
            lines.append(f"WhatsApp: not connected (Evolution says {state!r}).")
        if cov.get("n_messages"):
            last = int(cov.get("last_ts") or 0)
            ago = max(0, int(self.clock()) - last)
            age = (f"{ago // 60} min" if ago < 7200 else f"{ago // 3600} h" if ago < 172800
                   else f"{ago // 86400} days")
            lines.append(
                f"Index: {int(cov['n_messages']):,} messages in {int(cov.get('n_chats') or 0):,} "
                f"chats, {fmt_day(cov.get('first_ts'), self.tz)} to {fmt_ts(last, self.tz)} (the "
                f"newest is {age} old). It syncs every minute; a chat's latest page also reads "
                f"WhatsApp live.")
            if cov.get("voice_total"):
                lines.append(f"Voice notes: {int(cov.get('voice_transcribed') or 0):,} of "
                             f"{int(cov['voice_total']):,} transcribed.")
        else:
            lines.append("Index: not readable right now.")
        if files:
            lines.append(f"Files and voice notes: {files}")
        lines.append(f"Sending: {sending}")
        return "\n".join(lines)

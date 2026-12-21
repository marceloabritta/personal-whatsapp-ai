"""Google Calendar tool — the owner's own calendar over the Calendar API v3.

Auth: an OAuth2 refresh-token client on the owner's account (google.oauth2.credentials) —
no service account, no key file. The googleapis client is synchronous, so every call runs in
a thread via asyncio.to_thread; imports of the google libs are lazy so this module loads
without them present (tests inject a fake service).

Times: written as {dateTime, timeZone} in settings.calendar_timezone. timeMin/timeMax are
always sent tz-aware (RFC 3339 with offset) — a tz-naive bound is a Google 400. The model
resolves relative dates itself; Python does no natural-language date parsing.

`run` never raises into the graph: every failure comes back as an ActionResult the reasoner
reads back and reports honestly."""
from __future__ import annotations

import asyncio
import difflib
import logging
import re
import socket
import threading
import uuid
from datetime import date, datetime, timedelta, timezone

from ..zones import is_nobodys_clock, zone_key, zone_of

from .base import ActionResult

log = logging.getLogger("mary.tools.calendar")

_SCOPES = ["https://www.googleapis.com/auth/calendar"]

# Transport failures where the request never reached Google, so replaying it is safe. A broken
# pipe is the one that mattered: the client used to cache its httplib2 connection for the life of
# the container, Google closed the idle socket, and the next write died on it — 10 of 26 creates.
# Deliberately NOT here: any 4xx (Google answered), which a replay would only repeat.
_TRANSIENT_EXC = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError,
                  socket.timeout, TimeoutError)
_TRANSIENT_STATUS = {500, 502, 503, 504}
_MAX_ATTEMPTS = 3
_BACKOFF_BASE = 0.25  # 0.25s, then 0.5s

# What the busy check asks Google for: when each event is, and whether it takes up his time.
# No title, no place, no guest's address. What was never fetched cannot reach a prompt, a log
# line or the chat, which is the whole promise of "you are busy then" with nothing more said.
_BUSY_FIELDS = ("items(id,status,transparency,eventType,start,end,"
                "attendees(self,responseStatus))")

# Fuzzy-fallback relevance floor: how close a windowed candidate must be to the query before
# `find` will surface it, so "no match" returns empty instead of the whole calendar.
_MATCH_THRESHOLD = 0.6

# --- one presence rule, one change-set -----------------------------------------------------
#
# Optional fields are omitted from the schema's `required` rather than wrapped as anyOf:[T,null]
# (the union cap), so the handler reads them with .get(). That made `false`, `""` and `[]` look
# exactly like "not sent" to any truthiness test — and they are the opposite: they are the
# instructions "turn this off", "clear this", "remove them all".
#
# The damage came from having TWO implementations of "what is changing" — the body builder here
# and the confirmation composer in skills/calendar_format.py — each with its own presence rule.
# They disagreed in both directions: `virtual: false` built an EMPTY patch that silently did
# nothing, while `attendees: []` built a patch that silently removed every guest from an event
# after a confirmation that mentioned no change at all.
#
# So presence is decided in exactly one place, and the change-set is computed once and consumed
# by both layers.

CHANGE_FIELDS = ("title", "start", "end", "all_day", "virtual", "location", "attendees")


def provided(inp: dict, key: str) -> bool:
    """Did the model actually send this field? false / "" / [] / 0 all count as SENT."""
    return isinstance(inp, dict) and key in inp and inp[key] is not None


def guest_key(email) -> str:
    """An address as Google compares it: case does not matter. Google stores what it is sent in
    lower case, so "Ana@acme.com" sent comes back "ana@acme.com". Compared as written, an update
    that added the guest read as "not applied", and the next card listed the same person both as
    the final guest and as "Removed"."""
    return (email or "").strip().lower()


def guest_set(emails) -> set[str]:
    return {guest_key(e) for e in emails or [] if guest_key(e)}


# --- one kind, decided once ----------------------------------------------------------------
#
# Google models the two kinds with different wire fields: a timed event carries
# {dateTime, timeZone}; an all-day event carries {date: "YYYY-MM-DD"} — and its end.date is
# EXCLUSIVE, the day AFTER the last day. Both facts stay sealed in this module. Above the
# handler an event is `all_day` plus an INCLUSIVE last day, which is what a person means when
# they say "I'm away the 14th to the 16th".


def is_date_only(iso: str | None) -> bool:
    """Is this the all-day SPELLING? A bare YYYY-MM-DD, no time part."""
    return bool(iso) and "T" not in iso


def resolve_kind(inp: dict, prev: dict | None = None) -> bool:
    """Is this write all-day? THE decision, made in exactly one place.

    The explicit flag wins when the model sent it — including `all_day: false`, which is the
    instruction "give this a time", not an absence (see `provided`). With no flag the spelling
    of the new start decides; with neither, the event being patched keeps its kind. Callers must
    COERCE the values to this answer rather than re-deriving it, so the flag and the value can
    never disagree — two implementations of one fact is the bug this module already paid for."""
    if provided(inp, "all_day"):
        return bool(inp["all_day"])
    ref = inp.get("start") or inp.get("end")
    if ref:
        return is_date_only(ref)
    return bool((prev or {}).get("all_day"))


def as_day(iso: str) -> str:
    """Coerce any ISO value to its date part. This is what makes the flag authoritative:
    `all_day: true` carrying a full datetime becomes the right whole day, not a midnight
    meeting."""
    return iso[:10]


def _shift(day: str, n: int) -> str:
    return (date.fromisoformat(day) + timedelta(days=n)).isoformat()


def to_wire_end(last_day: str) -> str:
    """Inclusive last day -> Google's exclusive end.date. The ONLY place +1 appears."""
    return _shift(last_day, 1)


def from_wire_end(end_date: str) -> str:
    """Google's exclusive end.date -> the inclusive last day. The ONLY place -1 appears."""
    return _shift(end_date, -1)


def span_days(first_day: str, last_day: str) -> int:
    """How many days an all-day event covers, inclusive. 1 for a single day."""
    return (date.fromisoformat(last_day) - date.fromisoformat(first_day)).days + 1


# --- one "where", decided once -------------------------------------------------------------


def resolve_virtual(inp: dict) -> bool:
    """Does this NEW event get a Google Meet link? THE decision, made in exactly one place.

    The explicit flag wins when the model sent it — including `virtual: false`, which is the
    instruction "no video call", not an absence (see `provided`). With no flag, a MEETING WITH
    NOWHERE TO GO is a video call: nobody names a place for a call, so a timed event with no
    location gets a Meet link rather than being filed with no "where" at all. An all-day thing
    — a birthday, a trip, time off — is not a meeting and never gets one, and an empty
    `location: ""` is the instruction "no place", which is a place-less meeting like any other.

    CREATE ONLY, and that is the whole point of it being a separate resolver from the body
    builder: on a patch an absent location means "I did not touch the location", so defaulting
    there would bolt a Meet link onto every reschedule.

    The confirmation composer calls this too, so the card and the event can never disagree about
    the "where" — the two-implementations bug this module already paid for once."""
    if provided(inp, "virtual"):
        return bool(inp["virtual"])
    if resolve_kind(inp):
        return False
    return not str(inp.get("location") or "").strip()


# --- the owner's presets, written into the write once ---------------------------------------


def apply_presets(action: dict, presets) -> dict:
    """The owner's meeting presets, written INTO a calendar write before its card is composed.

    Called by the confirm node on a write that is about to be held for his yes. Everything the
    presets decide becomes an explicit field of the action itself, so the card (composed from the
    action) and the event (built from the same action) read one value and cannot disagree — and
    a preset changed between the card and the yes cannot change what he approved, because the
    held action already carries the value the card showed.

    Fills only what the model left out; anything it sent was an instruction ("make it a call",
    "send the invite") and stands. With every preset at its default this changes nothing a
    reader could see: the defaults ARE today's behaviour.

      length       a timed create with no end gets `duration_min` = his standard length
      video call   off → a timed create with no place and no flag gets `virtual: false`
      guest emails off → a create/update/delete with no flag gets `send_invites: false`
      places       a `location` that IS a saved place's name becomes that place's address"""
    if presets is None or not isinstance(action, dict):
        return action
    verb = (action.get("task") or "").partition(".")[2]
    if verb not in ("create", "update", "delete"):
        return action
    out = dict(action)

    # A place first: whether a meeting has somewhere to go decides the video call below.
    if verb in ("create", "update") and provided(out, "location"):
        place = presets.place(out["location"])
        if place:
            out["location"] = place["address"]

    if verb == "create":
        if not resolve_kind(out) and not provided(out, "end") and not out.get("duration_min"):
            out["duration_min"] = presets.meeting_minutes()
        # resolve_virtual is the ONE place "does this get a Meet" is decided; asking it here keeps
        # the rule there. Only its default is being overridden, never an explicit flag.
        if not provided(out, "virtual") and not presets.video_call() and resolve_virtual(out):
            out["virtual"] = False

    if not provided(out, "send_invites") and not presets.notify_guests():
        out["send_invites"] = False
    return out


def _same_dt(a: str | None, b: str | None) -> bool:
    """Compare two ISO instants by value, not by spelling — Google echoes its own offset format,
    so a string compare reports a time change that isn't one."""
    if a == b:
        return True
    if not a or not b:
        return False
    # A naive date and a naive midnight datetime compare EQUAL, which would let a
    # timed<->all-day conversion vanish from the change-set and report "nothing to change".
    if is_date_only(a) != is_date_only(b):
        return False
    try:
        return datetime.fromisoformat(a) == datetime.fromisoformat(b)
    except ValueError:
        return False


def changes(action: dict, before: dict | None = None) -> list[dict]:
    """Every field this action actually changes: [{field, kind, new, old}].

    `kind` is "set" for a new value, "clear" for removing one ("", [], virtual:false). When
    `before` (a cached event view) is given, fields whose new value equals the current one are
    dropped, so a confirmation never lists a change that isn't one. This is THE definition of
    the change-set — the body builder and the confirmation composer both read it."""
    before = before or {}
    out: list[dict] = []
    for f in CHANGE_FIELDS:
        if not provided(action, f):
            continue
        new = action[f]
        old = before.get(f)
        if f == "virtual":
            # There is no "virtual" on a stored event; a Meet link is the observable form.
            has_meet = bool(before.get("meet_link")) if "meet_link" in before else None
            if has_meet is not None and bool(new) == has_meet:
                continue
            out.append({"field": f, "kind": "set" if new else "clear", "new": bool(new), "old": has_meet})
            continue
        if f == "all_day":
            # A conversion is a change the owner must see named. Compare against the cached
            # view's own kind; equal means nothing is converting.
            if old is not None and bool(new) == bool(old):
                continue
            out.append({"field": f, "kind": "set" if new else "clear",
                        "new": bool(new), "old": old})
            continue
        if f in ("start", "end"):
            if _same_dt(new, old):
                continue
        elif f == "attendees":
            if guest_set(new) == guest_set(old):
                continue
        elif new == old:
            continue
        out.append({"field": f, "kind": "clear" if new in ("", []) else "set",
                    "new": new, "old": old})
    return out


# --- one length, decided once ---------------------------------------------------------------
#
# When a timed write ends is worked out HERE and nowhere else. The body builder reads it to write
# the event; the busy check reads it to know which stretch of his calendar to look at. Two
# answers to "until when?" would have her tell him he is busy for a meeting that does not
# overlap anything, or stay quiet about one that does.


def keep_length(inp: dict, prev: dict | None) -> dict:
    """A timed event moved with only a new start keeps its length, as `duration_min`.

    An all-day event keeps its span in days instead, which rides on `_default_last_day`."""
    prev = prev or {}
    if not provided(inp, "start") or provided(inp, "end") or inp.get("duration_min"):
        return inp
    if resolve_kind(inp, prev):
        return inp
    try:
        mins = int((datetime.fromisoformat(prev["end"])
                    - datetime.fromisoformat(prev["start"])).total_seconds() // 60)
    except (KeyError, TypeError, ValueError):
        return inp
    return {**inp, "duration_min": mins}


def timed_span(inp: dict, prev: dict | None, default_minutes: int,
               default_start_hour: str) -> tuple[str, str]:
    """(start, end) of a TIMED write, ISO, exactly as it will be stored.

    Raises ValueError when there is no start to anchor on; callers that only want to look
    (the busy check) treat that as "cannot tell"."""
    prev = prev or {}
    start = (inp["start"] if provided(inp, "start") else None) or prev.get("start") or ""
    if is_date_only(start):   # all-day -> timed, and no hour was given
        start = f"{start}T{default_start_hour}"
    new_end = inp["end"] if provided(inp, "end") else None
    if new_end and not is_date_only(new_end):
        return start, new_end
    dur = inp.get("duration_min") or default_minutes
    return start, (datetime.fromisoformat(start) + timedelta(minutes=dur)).isoformat()


def free_windows(busy: list, lo: datetime, hi: datetime, need: timedelta) -> list:
    """The gaps between `lo` and `hi` that no busy stretch touches and that are at least `need`
    long. `busy` is [(start, end)] in any order, overlapping or not."""
    out: list = []
    cur = lo
    for s, e in sorted(busy):
        if e <= cur:
            continue
        if s >= hi:
            break
        if s > cur and s - cur >= need:
            out.append((cur, s))
        cur = max(cur, e)
    if hi > cur and hi - cur >= need:
        out.append((cur, hi))
    return out

# Fixed English labels for the agenda layout, so a listing reads the same regardless of the
# container's locale (strftime("%A"/"%b") would follow the server locale).
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
_WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

def _other_clock(view: dict) -> str:
    """' (08:00 in America/Los_Angeles, the zone it was booked in)' for an event stored on another
    clock than his, as the MODEL reads it: a new time for that event is said on that clock."""
    zone = zone_of(view.get("timezone"))
    if zone is None:
        return ""
    try:
        there = datetime.fromisoformat(view["start"]).astimezone(zone)
    except (KeyError, TypeError, ValueError):
        return ""
    return f" ({there:%a %H:%M} in {view['timezone']}, the zone it was booked in)"


DESCRIBE = (
    "Create, find, reschedule or cancel events on {owner_name}'s Google Calendar."
)

# Per-task guidance, appended to the system prompt by the calendar skill (skills/calendar.py).
# Templated with {owner_name}. Co-located with the handler so prompt and behaviour never drift.
GUIDANCE = """Calendar — you manage {owner_name}'s Google Calendar: create an event, list the agenda, find an event, reschedule it (update), or cancel it (delete).

HOW YOU WORK HERE — you do NOT write the confirmation, the result, or the agenda. You emit the structured action; the SYSTEM composes and sends every calendar message. So on a calendar turn set "message" to null, UNLESS you genuinely need to ask a clarifying question or explain something the tools cannot do (e.g. a recurring event). Never write a "Scheduled:"/"Confirming:" text yourself.

ALWAYS
- Resolve every relative time yourself into a full ISO 8601 datetime WITH the offset ("next Friday 3pm" -> 2026-08-07T15:00:00-03:00) — never pass a vague phrase. Read it from the day of the message that says it: every line carries the time it was sent, and the date rule at the end of these instructions applies here too.
- Every create and update carries "weekday": the weekday of the event's day, in English. Take the date and its weekday together from the table of the days around today; never count days yourself. When someone named a weekday ("quinta", "Thursday"), that weekday is the day they mean. The system checks "weekday" against "start" and sends you back when they disagree. Whenever you write a weekday next to a date in a message, the same rule holds.
- To create, change or cancel anything, just emit the action and leave "message" null. The system shows {owner_name} a confirmation and runs it for you when he agrees — you never mark anything approved, and you never re-send an action you already sent. Only `list` and `find` run without asking.
- Every create and update carries "timezone": the IANA name of the time zone the time was said in. {owner_name}'s own clock is {owner_tz}, and that is the answer unless the conversation puts the time on another clock: someone names a zone or a place for it ("8am PT", "10h no horário de Lisboa", "hora local de San Francisco"), he tells you to mind the time zone, or it is an in-person meeting at a place that is plainly somewhere else (a coffee in San Francisco is at San Francisco's time). Then "timezone" is that zone ("America/Los_Angeles" for Pacific time, "America/New_York" for Eastern) and "start" is the clock time they said, with THAT zone's offset on that date, which daylight saving changes: 8am Pacific on 9 December is "start": "2026-12-09T08:00:00-08:00", "timezone": "America/Los_Angeles". Never convert the hour to {owner_name}'s clock yourself: the system checks the offset against the zone, and the card it sends shows the time on both clocks. A new time for an event that was booked in another zone (the search result says which) is on that zone's clock too, unless they say otherwise.
- When a time in this conversation is on another clock than {owner_name}'s, every hour you write in a message says which clock it is on ("8:30 PT funciona para vocês?"). The times the system gives you, such as his free times, are on his own clock: convert before you offer one.
- Two kinds of event. Set "all_day": true for whole-day things — birthdays, holidays, travel and trips, time off, a deadline with no hour, "block Thursday". Leave it out for anything with an hour.
- On an all-day event write "start" as a bare date, "2026-09-14". On a timed one write a full ISO datetime with offset, "2026-09-14T15:00:00-03:00".
- "end" on an all-day event is the LAST DAY, INCLUSIVE. Away the 14th through the 16th is start "2026-09-14", end "2026-09-16". A single day needs no "end" at all. Never add a day to the end yourself — the system handles how Google stores it.
- To convert an event, send "all_day" with the new value and nothing else. The system rewrites both ends of the event for you.
- "attendees" is ALWAYS THE COMPLETE FINAL GUEST LIST, never just the people being added. Google replaces the whole list, so anyone you leave out is uninvited and emailed a cancellation. To add Carla to an event that already has Ana and Rafael, send all three. To remove someone, send everyone except them. If you do not know the current list, `find` the event first and read it.
- Guests work the same on an all-day event as on a timed one, and they are invited by default. "send_invites": false adds or removes them without sending any email — use it on create, update AND delete when {owner_name} asks you to do something quietly. An all-day event has no timezone, so every guest sees it on the same calendar day wherever they are.
- You still cannot make recurring/repeating events. If asked for one, say so briefly in "message" and offer a single event instead.

CREATE — you only need a title and a start; do not interrogate {owner_name} for details he did not give.
- Title is what the event is ABOUT — a short topic ("Budget review"). If you can't resolve the topic, use the format Name & Name for the people, starting with {owner_name}.
- WHO it is with: in a one-to-one chat, a meeting {owner_name} asks for is with the person he is talking to, even when he names nobody ("agendar amanhã 13h"). A line starting "This chat is one-to-one", after these instructions, tells you that you are in one and who that person is. Treat them as a guest he named: their address goes in "attendees" under the same rules as any other guest's, and with no topic the title is {owner_name} & their name, never {owner_name} alone. With no address for them on file{found_by_contacts}, ask for it before any card, as for any guest he named, calling them by name ("I don't have Ana's email for the invite. What is it?"): they read this chat too, so either of them may answer, and an address either writes here is the one to use. Book it with their name in the title and no guest only when he says to go ahead without it. Leave them out only when what was said shows the event is not with them: it is plainly his own (the dentist, the gym, a flight, a payment, a reminder, a block of his time), he says who it is with and that is someone else ("reunião com o Felipe" said in Ana's chat is with Felipe), or he says to leave them out. An all-day event gets no guest unless he names one. In a small group, a line starting "This chat is a group" tells you so and lists the people who have written in it. A meeting he asks for there without naming who it is with ("agendar google meet", after they agreed a time) is with the people of the chat who are arranging it with him: treat each as a guest he named. Their cards are the lines marked IN THIS CHAT, and the transcript labels their messages with the names that line gives. In a group, one of them with no address on file{found_by_contacts}: ask him for it before any card, as for any guest he named. Someone the line lists as WhatsApp hiding their number is one of them all the same, with no address on file: when the line gives no name, it gives the id the transcript labels them with ('the person writing as "…@lid"'), and his @-mentions of them carry its digits; ask him for that person's email, calling them by what the chat says about them (who brought them in, where they are from) or, failing that, as the person who proposed the time. Never leave someone out because they have no name or no card. Leave someone out only when what was said shows they are not part of it. With neither line (a big group, his chat with himself, or a person nothing identifies yet) none of this applies: the only guests are the people he names, and you never ask him who a meeting is with.
- No end -> defaults to 45 minutes. Add "attendees" emails for the people the event is with (invited by default; "send_invites": false to suppress).
- WHERE it happens: set "location" when he says a real-world place ("at the office", "Starbucks Faria Lima", "his apartment"). If he names no place, DO NOT ASK and do not send "virtual" — a timed event with no location automatically gets a Google Meet link, and the confirmation shows him "Video call" so he can correct it. "virtual": true is only worth sending when he explicitly asks for a call/Meet/Zoom.
- Send "virtual": false for the timed things that are not a call he would dial into and that have no address worth writing: the dentist, the gym, a haircut, a flight, or a block of his own time (focus, lunch, commute). No place named and no Meet either.
- Vague about the hour? Assume a sensible default (morning ~09:00, lunch ~12:00, afternoon ~14:00, evening ~19:00) — the confirmation shows it so he can fix it.
- Emit: {{"task": "calendar.create", "title": ..., "start": ..., "weekday": ..., "timezone": ...}} with "message": null.

LIST — read-only, no confirmation. Resolve the window from his question (default: what is coming up). Emit `calendar.list` with time_min/time_max; the system formats and sends the agenda.
- The agenda shows only each event's hour and title, and the system builds it from the calendar without you seeing the events: where each one is, who is in it and everything else on it stay off the agenda and out of this chat. He asks about something the agenda does not show ("onde são?", "em que cidades?", "quem vai?") -> do not answer from the agenda: emit `calendar.find` with the same time_min/time_max and no query. Its result comes to you with each event's place (after "@") and guests on its line, and you answer him from those lines. An event whose line has no place has none on the calendar: say so. Never work out a place or a city from a title or from the agenda. When the result says it shows only the first events of the window, tell him which days your answer covers.
- He asks about certain hours across several days ("o que tenho entre 17 e 18h todos os dias dessa semana?") -> send the days as time_min/time_max and the hours as "hours": "17:00-18:00", on the clock of time_min's offset. The system then shows only what falls inside those hours on each day, or says they are free. Leave "hours" out of every other read.

FIND — the resolver. Search by title words ("query"), the person ("attendee"), and/or a time window. Emit `calendar.find`.
- To answer "when is X", just emit the find; the system replies.
- To CANCEL an event, emit the find AND set "workflow" to {{"task": "calendar.delete"}} — when the search hits a single event the system asks to cancel it directly. If several match, the system lists them and you pick one next turn.

UPDATE (reschedule / edit) — `find` first to resolve the event; once you see the match, emit `calendar.update` with its "event_id" and ONLY the fields that change (any of: title, start, end, all_day, location, virtual, attendees) and "message": null — but remember "attendees", when you send it at all, is the complete final list. A new start keeps the original length unless you also give an end. An update never adds or removes a video call on its own: send "virtual": true to put a Meet on an existing event, false to take one off. (The system shows {owner_name} exactly what changes and asks before applying — you don't write that.)

DELETE (cancel) — `find` first to resolve the event, then emit `calendar.delete` with the "event_id" and "message": null.
"""

# Appended to GUIDANCE only when contacts are ENABLED. With the feature off the model must not
# be told it keeps an address book "listed above" — the block is never injected, so it would be
# reasoning against a phantom section: reading the absent listing as "NONE on file", emitting
# remembers that are stripped and vanish, and switching guest lines to a model-invented name.
CONTACTS_GUIDANCE = """ADDRESS BOOK — you keep {owner_name}'s contacts. The people this conversation mentions are listed above under "Address book", with exactly what is on file for each.
- NEVER invent an email address. If it is not listed above and not written in this chat, ask for it.
- ONE address on file -> use it, silently. Do not ask; the confirmation card names the person and the address, and that is {owner_name}'s chance to correct it.
- TWO OR MORE on file, one marked "USED LAST TIME" -> use that one, silently, as if it were the only one. It is the address {owner_name} chose the last time he invited this person. Do not ask, and do not mention the others: the confirmation card names the address, and if he asks for another one there, use that instead.
- TWO OR MORE on file, none marked -> do NOT choose. Put the question in "message", listing them numbered, emit no action that turn, and use his answer next turn.
- A line marked "identity not confirmed" means the person was matched by name alone. Confirm it is the right person before you use their address.
- A line saying a name "fits more than one person" is a QUESTION, not a record. If you need that person for what he asked, ask which of them he means, listing them, and emit no action that turn — never pick one yourself, and use no address for any of them until he answers. If that person is not part of what he asked for, the name was said in passing: ignore the line and say nothing about it.
- The address book works the same in a group as in a one-to-one. A person named in a group chat is looked up exactly as he would be in a direct chat.
- NONE on file and an address appears in this chat -> use it for the invite AND emit calendar.remember for it, in the same turn.
- He gives an address that differs from the one on file -> his wins, always. Use it for the invite; do NOT emit calendar.remember for it (he is correcting you, not adding a second address).
- calendar.remember is silent bookkeeping. It needs no confirmation, produces no reply, and you never mention it — do not tell him you saved anything, and never read the address book out loud.
- Emit: {{"task": "calendar.remember", "name": "Ana Silva", "email": "ana@acme.com"}}"""

# Appended only when the contacts skill is on, for the same reason as the block above.
CONTACTS_CALL_GUIDANCE = """THE CONTACTS SKILL — the list above only holds people this conversation clearly points at, so a name missing from it may still be in {owner_name}'s contacts.
- He names someone for an event, no address is listed, and none is written in this chat -> before you ask him, call the contacts skill: {{"skill": "contacts", "request": "Find Felipe's email, for an invite"}}. You come back here with what it found, and the rules above apply to it: one address, use it; several, the one used last time, or ask which when none is marked; none, ask him. The person a one-to-one chat is with is no exception: with no address found for them, ask (WHO it is with).
- Naming who a meeting is with ("reunião com o Testolini") IS naming a guest, even when he says nothing about invites. Do not book it with only their name in the title and no guest: call first. Book without a guest only once the contacts skill has found no address, or when he says not to invite them.
- He asks to change, save or delete a contact as part of this ("her email changed to x, update it and invite her") -> call the contacts skill for that part first, with the new value in the request. It asks him on its own card, and you come back here after his yes to do the calendar part.
- A card of yours still standing is withdrawn when you call. When you come back, propose it again if it still applies.
- A plain correction to an address on an invite is not a contact change: his address wins for the invite, as above, and nothing is called."""

# Appended only when the meeting presets are on. Without it, "from now on don't email the guests"
# reached here got "Combinado, a partir de agora não envio" — a promise with nowhere to keep it.
DEFAULTS_GUIDANCE = """HIS DEFAULTS — his standard meeting length, whether meetings get a video call, whether guests are emailed, and his saved places are changed in setup, never here.
- He asks to change one of them from now on ("não manda mais e-mail pros convidados", "minhas reuniões são de 30 min", "salva o endereço do escritório") rather than for one event -> emit no action, and do not say it is done or that you will remember it: you cannot change a default. Tell him in one line to tag you with the word setup followed by what he wants, in his chat with himself.
- The same thing for one event ("não manda convite nessa") is an ordinary field on that event, as above."""


# Appended only when the busy check is on. Off, no "not proposed" note is ever written, and a
# model told to expect one would be reasoning about a step that does not exist.
#
# The note carries the day's free times and this text does not: it is the same on every call,
# so it sits in the part of the prompt that is read back from the cache.
BUSY_GUIDANCE = """WHEN HE IS NOT FREE — before a card is shown, the system looks at {owner_name}'s calendar for the time you sent. You never check it yourself: do not run list or find to see whether he is free, and do not ask him. When something is already there, no card goes out. You get a "not proposed" note instead, with the times he is free that day. The note does not say what the other thing is, and neither do you: never name it, guess at it or look it up.
- Tell him in "message", the way a discreet assistant would, and say nothing else about it: "{owner_name}, você já tem outro compromisso nesse horário." / "{owner_name}, there is another event conflicting with that time slot." Not what it is, not who it is with, not when it starts or ends.
- Then, in the same message, offer ONE other time, and only when the conversation gives you something to choose by: when the other person said they can or cannot, the part of the day they were aiming for. Take it from the free times in the note, as close as possible to what they had agreed, and put it as a question to the people in the chat ("12:30 funciona para vocês?"). One time. Never two, never a list, never his free or busy hours.
- Nothing in the conversation to choose by, or no free time that fits -> that one sentence is the whole message. No other time, no "quer que eu agende em outro horário?", no question of any kind: he will say what he wants next.
- Emit no action with that message. Set "state" to "awaiting_answer", and keep the booking in "workflow" (title, place, guests, length) with the time as the open question.
- From then on you may talk with anyone in the chat to settle a new time, the other person as much as {owner_name}: an answer to your question is for you, whoever gives it. While they are still working it out between themselves, stay silent and keep listening.
- A new time is settled (one of them gives you one, or accepts the one you offered) -> emit the booking again with that time and the same details, "message" null. The system checks that time too and shows {owner_name} the card; only his yes books it. A time they settle on is theirs to choose even when it is not among the free times in the note: emit it and let the system check.
- The time that clashed was one YOU picked inside a looser window they gave ("quinta à tarde", "depois do almoço") -> do not announce it. Emit the booking again at a free time inside that same window.
- {owner_name} says to book it anyway ("marca assim mesmo", "pode marcar por cima") -> emit the same action again, unchanged, and the card goes out.
- {owner_name} himself asks what the other thing is -> that is an ordinary find, like any question of his about his calendar.
- All of this holds for an update that moves an event to a time he is not free."""



class GoogleCalendarService:
    """Local tool handler for the `calendar` domain. Instantiated once in deps with settings."""

    def __init__(self, settings) -> None:
        self.s = settings
        # Attached in deps, the way the setup handler gets its roster. None = contacts off.
        self.directory = None
        # The owner's meeting presets, attached in deps. None = presets off. A create carries its
        # length already (apply_presets); this only covers the handler's own fallback.
        self.presets = None
        # The event-link shortener (tools/shortlink.py), attached in deps. None = the card carries
        # Google's own long link, as it did before; the selftests leave it None, so no test
        # reaches the network.
        self.shortlinks = None
        self._svc = None  # test seam ONLY: a fake service injected by the selftests
        self._creds = None
        self._creds_lock = threading.Lock()

    # ---- service / helpers -------------------------------------------------------------

    def _credentials(self):
        """Built once and shared. Credentials caches the access token, so rebuilding the client
        per call costs no extra OAuth round-trip — but its refresh is not thread-safe and we are
        called from arbitrary to_thread workers, so the construction is guarded."""
        with self._creds_lock:
            if self._creds is None:
                from google.oauth2.credentials import Credentials

                self._creds = Credentials(
                    token=None,
                    refresh_token=self.s.google_refresh_token,
                    client_id=self.s.google_client_id,
                    client_secret=self.s.google_client_secret,
                    token_uri="https://oauth2.googleapis.com/token",
                    scopes=_SCOPES,
                )
            return self._creds

    def _service(self):
        """A FRESH client — and so a fresh httplib2 connection — for every call.

        This used to memoise the built client on `self._svc` for the life of the container
        (five weeks in production). googleapiclient rides httplib2, which holds one keep-alive
        socket per host; Google drops it long before Lisa's next calendar call, and the following
        write landed on a dead socket: `[Errno 32] Broken pipe` on 10 of 26 creates. That one
        object was also shared across `asyncio.to_thread` workers, and httplib2 is not
        thread-safe. Building per call kills both.

        The cost is nothing: `calendar.v3` ships inside googleapiclient, so with static discovery
        `build()` never touches the network — ~1.8ms, against a p50 turn of 7.3 seconds.

        `self._svc` survives as a test seam: the selftests inject a fake and it wins."""
        if self._svc is not None:
            return self._svc
        from googleapiclient.discovery import build

        return build("calendar", "v3", credentials=self._credentials(),
                     cache_discovery=False, static_discovery=True)

    def _cal(self) -> str:
        return self.s.google_calendar_id or "primary"

    # ---- two calendars -----------------------------------------------------------------
    #
    # GOOGLE_CREATE_CALENDAR_ID names a second calendar the same account may write to. New
    # events go there, so he is their organiser under that address, while the events already on
    # GOOGLE_CALENDAR_ID stay where they are: every read covers both, and a change or a
    # cancellation acts on the calendar that holds the event. Unset, there is one calendar and
    # each call below is the single request it always was.

    def _create_cal(self) -> str:
        return (getattr(self.s, "google_create_calendar_id", "") or "").strip() or self._cal()

    def _cals(self) -> list[str]:
        first, second = self._create_cal(), self._cal()
        return [first] if first == second else [first, second]

    @staticmethod
    def _declined(e: dict) -> bool:
        return any(a.get("self") and a.get("responseStatus") == "declined"
                   for a in e.get("attendees") or [])

    def _start_key(self, e: dict) -> datetime:
        st = e.get("start") or {}
        try:
            if st.get("dateTime"):
                return self._aware(st["dateTime"])
            return self._aware(st["date"] + "T00:00:00")
        except (KeyError, TypeError, ValueError):
            return datetime.max.replace(tzinfo=timezone.utc)

    def _list_events(self, **params) -> list[dict]:
        """events().list over every calendar he has, as one list in start order.

        An event he was invited to under both addresses is on both calendars with one id; it is
        kept once, and the copy he did not decline wins, so a meeting he accepted on either
        calendar still takes his time."""
        cals = self._cals()
        svc = self._service()
        if len(cals) == 1:
            return svc.events().list(calendarId=cals[0], **params).execute().get("items", [])
        seen: dict = {}
        loose: list = []
        for cal in cals:
            for e in svc.events().list(calendarId=cal, **params).execute().get("items", []):
                eid = e.get("id")
                if not eid:
                    loose.append(e)
                elif eid not in seen or (self._declined(seen[eid]) and not self._declined(e)):
                    seen[eid] = e
        items = sorted([*seen.values(), *loose], key=self._start_key)
        cap = params.get("maxResults")
        return items[:cap] if cap else items

    def _locate(self, eid: str) -> tuple[str, dict]:
        """(calendar, event) for an event id. On both calendars, the copy he organises is the
        one a change must be made on; a guest's copy cannot move the meeting."""
        cals = self._cals()
        svc = self._service()
        if len(cals) == 1:
            return cals[0], svc.events().get(calendarId=cals[0], eventId=eid).execute()
        found: list = []
        missing = None
        for cal in cals:
            try:
                found.append((cal, svc.events().get(calendarId=cal, eventId=eid).execute()))
            except Exception as exc:
                if getattr(getattr(exc, "resp", None), "status", None) != 404:
                    raise
                missing = exc
        if not found:
            raise missing
        for cal, ev in found:
            if (ev.get("organizer") or {}).get("self"):
                return cal, ev
        return found[0]

    def _default_minutes(self) -> int:
        """His standard meeting length when presets are on, else the configured default."""
        if self.presets is not None:
            return self.presets.meeting_minutes()
        return self.s.default_meeting_minutes

    def _now_iso(self) -> str:
        # tz-aware RFC 3339 — never send a naive timeMin (Google 400).
        try:
            from zoneinfo import ZoneInfo

            return datetime.now(ZoneInfo(self.s.calendar_timezone)).isoformat()
        except Exception:
            return datetime.now().astimezone().isoformat()

    @staticmethod
    def _fmt(iso: str | None) -> str:
        if not iso:
            return "?"
        try:
            return datetime.fromisoformat(iso).strftime("%a %d %b %H:%M")
        except ValueError:
            return iso

    def _on_his_clock(self, iso: str | None) -> str | None:
        """Google writes an event's times on the clock of the CALENDAR it is read from, not on
        the event's own. His first calendar is set to his zone, so nothing moved; a second one
        left on UTC handed back 07:00Z for a 04:00 meeting, and the card would have said 07:00."""
        if not iso:
            return iso
        try:
            dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        except ValueError:
            return iso
        if dt.tzinfo is None:
            return iso
        return dt.astimezone(self._zone()).isoformat()

    def _event_view(self, e: dict) -> dict:
        start = e.get("start") or {}
        end = e.get("end") or {}
        all_day = bool(start.get("date"))
        s_iso = start.get("dateTime") or start.get("date")
        e_iso = end.get("dateTime") or end.get("date")
        if all_day and e_iso:
            # Google's exclusive boundary stops here and goes no further. Above the handler an
            # all-day event ends on its LAST DAY, which is what a person means by "through the 16th".
            e_iso = from_wire_end(e_iso)
        if not all_day:
            s_iso, e_iso = self._on_his_clock(s_iso), self._on_his_clock(e_iso)
        view = self._view(e, all_day, s_iso, e_iso)
        # The zone the event is stored in, when it is another than his. That is the clock its
        # time was agreed on, and the cards show it beside his own. Absent on every event of his
        # own zone, so those read exactly as they always did; and UTC is what a booking tool
        # stamps on an event, not anybody's clock.
        zone = zone_key(start.get("timeZone")) if not all_day else None
        if zone and zone != zone_key(self.s.calendar_timezone) and not is_nobodys_clock(zone):
            view["timezone"] = zone
        return view

    @staticmethod
    def _view(e: dict, all_day: bool, s_iso, e_iso) -> dict:
        return {
            "event_id": e.get("id"),
            "title": e.get("summary") or "(no title)",
            "start": s_iso,
            "end": e_iso,
            "all_day": all_day,
            "days": span_days(s_iso, e_iso) if (all_day and s_iso and e_iso) else None,
            "attendees": [a.get("email") for a in e.get("attendees") or [] if a.get("email")],
            # Who has actually accepted. Carried now so a future card can show it without
            # needing another round-trip; nothing renders it yet.
            "attendee_status": {a["email"]: a.get("responseStatus")
                                for a in e.get("attendees") or [] if a.get("email")},
            "location": e.get("location"),
            "html_link": e.get("htmlLink"),
        }

    @staticmethod
    def _meet_link(e: dict) -> str | None:
        if e.get("hangoutLink"):
            return e["hangoutLink"]
        for ep in (e.get("conferenceData") or {}).get("entryPoints") or []:
            if ep.get("entryPointType") == "video" and ep.get("uri"):
                return ep["uri"]
        return None

    @classmethod
    def _fmt_when(cls, v: dict) -> str:
        """When an event happens, as the MODEL reads it.

        This string has to carry enough to tell two same-named events apart, because the model
        never sees the structured view — `execute` appends only a result's `summary`. A
        date-only value pushed through `_fmt` renders as "00:00", so two all-day events with
        the same title produced byte-identical candidate lines and the model had nothing to
        choose between, nor anything to describe back when asked which was which."""
        start, end = v.get("start"), v.get("end")
        if not start:
            return "?"
        if not v.get("all_day", is_date_only(start)):
            return cls._fmt(start) + _other_clock(v)
        try:
            first = as_day(start)
            last = as_day(end or start)
            n = span_days(first, last)
            day = lambda d: datetime.fromisoformat(d).strftime("%a %d %b")
            if n <= 1:
                return f"{day(first)}, all day"
            return f"{day(first)} \u2192 {day(last)}, all day ({n} days)"
        except (TypeError, ValueError):
            return f"{start}, all day"

    @classmethod
    def _lines(cls, views: list[dict]) -> str:
        """Candidate lines for `find` — numbered, id-bearing, so the model can pick one to act
        on. Everything that distinguishes two events must be ON this line; nothing else reaches
        the model."""
        out = []
        for i, v in enumerate(views):
            line = f"{i + 1}. {v['title']} — {cls._fmt_when(v)}"
            if v.get("location"):
                line += f" @ {v['location']}"
            guests = v.get("attendees") or []
            if guests:
                line += f" (with {', '.join(guests)})"
            out.append(line + f" [id={v['event_id']}]")
        return "\n".join(out)

    @staticmethod
    def _agenda(views: list[dict], window_start: date | None = None) -> str:
        """The owner's agenda layout for `list` — start-sorted events grouped by local day:
            DD/MMM - Weekday
            HH:MM - Title
        one blank line between days; an all-day event shows 'All day - Title'."""
        days: list[tuple] = []  # (date, [lines])
        for v in views:
            iso = v.get("start")
            if not iso:
                continue
            try:
                dt = datetime.fromisoformat(iso)
            except ValueError:
                continue
            all_day = v.get("all_day", is_date_only(iso))
            # An in-progress MULTI-DAY ALL-DAY event starts before the window; group it under
            # the window's first day so "what's on this week" never opens with last Thursday.
            # Narrow on purpose: a single-day or timed event keeps its own date, always.
            day = dt.date()
            if (window_start and all_day and (v.get("days") or 1) > 1
                    and day < window_start):
                day = window_start
            if not days or days[-1][0] != day:
                header = f"{day.day:02d}/{_MONTHS[day.month - 1]} - {_WEEKDAYS[day.weekday()]}"
                days.append((day, [header]))
            if all_day:
                n = v.get("days") or 1
                if n <= 1:
                    time_str = "All day"
                elif day == dt.date():
                    time_str = f"All day ({n} days, through {v.get('end')})"
                else:
                    time_str = f"All day (day {(day - dt.date()).days + 1} of {n})"
            else:
                time_str = dt.strftime("%H:%M")
            days[-1][1].append(f"{time_str} - {v.get('title') or '(no title)'}")
        return "\n\n".join("\n".join(lines) for _, lines in days)

    @staticmethod
    def _default_last_day(first: str, prev: dict) -> str:
        """No end given on an all-day write: keep the event's current span (a move), else one
        day (a create). Moving a 3-day trip must not silently shrink it to a single day."""
        if prev.get("all_day") and prev.get("start") and prev.get("end"):
            return _shift(first, span_days(prev["start"], prev["end"]) - 1)
        return first

    def _body_from(self, inp: dict, base: dict | None = None,
                   existing: dict | None = None) -> tuple[dict, str | None]:
        """Build (event body, conference intent). Only fields present in `inp` are set, so the
        same builder serves create (full) and update (partial patch).

        The KIND is resolved once by `resolve_kind` and the values are then COERCED to match it
        — an `all_day: true` carrying a full datetime becomes the right whole day rather than a
        midnight meeting. Both sides are always written together, because Google rejects a mixed
        body ("start and end must both be date or both be dateTime"), so a patch that flips the
        kind must carry both even when only one of them changed."""
        body = dict(base or {})
        tz = self.s.calendar_timezone
        if provided(inp, "title"):
            body["summary"] = inp["title"]

        prev = existing or {}
        new_start = inp["start"] if provided(inp, "start") else None
        new_end = inp["end"] if provided(inp, "end") else None
        all_day = resolve_kind(inp, prev)
        # Write the dates when either side moved, or when the kind itself is flipping.
        flips = provided(inp, "all_day") and all_day != bool(prev.get("all_day"))
        if new_start or new_end or flips:
            # events.patch MERGES nested objects: writing {dateTime} over a stored {date}
            # leaves BOTH set and Google answers 400 "Invalid start time". So a kind flip has
            # to null the field it is replacing. Only on a patch — an insert has nothing to
            # merge with, and nulls there are noise.
            clear = {"dateTime": None, "timeZone": None} if existing is not None else {}
            clear_date = {"date": None} if existing is not None else {}
            if all_day:
                first = as_day(new_start or prev.get("start") or "")
                if first:   # nothing to anchor on (a flip against an event we never read) —
                    last = as_day(new_end) if new_end else self._default_last_day(first, prev)
                    if last < first:
                        last = first    # a backwards span is a typo, not a zero-day event
                    body["start"] = {"date": first, **clear}       # no timeZone — an all-day
                    body["end"] = {"date": to_wire_end(last), **clear}  # has no zone at all
            else:
                start, end = timed_span(inp, prev, self._default_minutes(),
                                        self.s.default_start_hour)
                # A time said on another clock is stored in that zone, so Google shows it there
                # and the next read of this event knows which clock it was agreed on. The field
                # only reaches here when it names another clock than his (timezone_check.settle).
                tz = zone_key(inp.get("timezone")) or tz
                body["start"] = {"dateTime": start, "timeZone": tz, **clear_date}
                body["end"] = {"dateTime": end, "timeZone": tz, **clear_date}

        # Conference INTENT, not a "want a meet" boolean. Removing a Meet is a real instruction
        # with its own wire form (conferenceData: null), and BOTH forms are ignored by Google
        # unless conferenceDataVersion=1 rides with the request — which used to be attached only
        # when creating one, so a removal was dropped on the floor even once it was built.
        conference: str | None = None
        if provided(inp, "virtual") and inp["virtual"]:
            body["location"] = None  # video wins over a place
            conference = "create"
            body["conferenceData"] = {"createRequest": {
                "requestId": uuid.uuid4().hex,
                "conferenceSolutionKey": {"type": "hangoutsMeet"},
            }}
        else:
            if provided(inp, "virtual"):   # explicitly false → drop the video call
                body["conferenceData"] = None
                conference = "remove"
            if provided(inp, "location"):
                body["location"] = inp["location"]
        if provided(inp, "attendees"):
            body["attendees"] = [{"email": e} for e in inp["attendees"]]
        # A few lines on what the meeting is about. Only the booking skill sends one (the
        # calendar's own schema sits at the 24-optional cap). The guests see it on their invite.
        if provided(inp, "description"):
            body["description"] = inp["description"]
        return body, conference

    @staticmethod
    def _send_updates(inp: dict) -> str:
        return "none" if inp.get("send_invites") is False else "all"

    # ---- verbs (synchronous; run in a thread) ------------------------------------------

    def _create(self, inp: dict) -> ActionResult:
        if not inp.get("title") or not inp.get("start"):
            return {"ok": False, "error": "validation",
                    "summary": "create needs a title and a start time."}
        if resolve_kind(inp) and inp.get("end") and as_day(inp["end"]) < as_day(inp["start"]):
            return {"ok": False, "error": "validation",
                    "summary": "the last day of an all-day event cannot be before its first."}
        # A meeting with nowhere to go is a video call. Resolved here rather than inside the
        # body builder, which also serves the patch path, where a missing location means
        # "unchanged" instead of "nowhere".
        if resolve_virtual(inp):
            inp = {**inp, "virtual": True}
        body, conference = self._body_from(inp)
        want_meet = conference == "create"
        kw = dict(calendarId=self._create_cal(), body=body,
                  sendUpdates=self._send_updates(inp))
        if conference:
            kw["conferenceDataVersion"] = 1
        # Idempotency across the retry in `run`. The key is minted ONCE PER run() call, so a
        # replayed insert reuses it and Google rejects the duplicate (409) instead of
        # double-booking — while a genuinely new request to book the same slot again gets a fresh
        # key and succeeds. Deriving the key from the event's content instead would wrongly
        # collapse that second, deliberate booking into the first.
        key = inp.get("_idempotency_key")
        if key:
            body["id"] = key
        try:
            ev = self._service().events().insert(**kw).execute()
        except Exception as exc:
            if key and self._is_duplicate(exc):
                # The insert DID land before the transport died; the retry is the duplicate.
                # Return the event we already created rather than reporting a failure.
                ev = self._service().events().get(
                    calendarId=self._create_cal(), eventId=key).execute()
            else:
                raise
        view = self._event_view(ev)
        meet = self._meet_link(ev)
        # The read-back summary carries what the model needs to render the "Scheduled:" message:
        # the ISO start (it formats date/time), where (Video call vs a place — NOT the Meet URL,
        # per the message spec), guest count, and the EVENT link.
        # Describe what Google RETURNED, never what we asked for. Conference creation is async
        # and can fail, and this used to read `want_meet` — so a create whose Meet never
        # materialised still reported "Video call (Google Meet)".
        if meet:
            where = "Video call (Google Meet)"
        elif want_meet:
            where = "video call REQUESTED BUT NOT CREATED"
        else:
            where = view["location"] or "no location"
        parts = [f"Created '{view['title']}'", f"start {view['start']}", where]
        if view.get("all_day"):
            parts.append(f"all day ({view.get('days') or 1} day(s), through {view['end']})")
        # Count the guests GOOGLE returned, not the ones we asked for — same rule the Meet
        # read-back already follows — and say honestly whether they were emailed.
        notified = self._send_updates(inp) != "none"
        n = len(view.get("attendees") or [])
        if n:
            parts.append(f"{n} guest(s) {'invited' if notified else 'added without notice'}")
        if view["html_link"]:
            parts.append(f"event link: {view['html_link']}")
        # Full view in data so the skill can render the "Scheduled" card programmatically.
        return {"ok": True, "summary": " · ".join(parts),
                "data": {**view, "meet_link": meet, "notified": notified}}

    # How many events one agenda shows. A read with an end named ("this week") asks for one more
    # than that, so that a longer list is cut knowingly; an hour range is looked for across the
    # whole window first.
    _LIST_SHOWN = 50
    _LIST_SCANNED = 250

    @staticmethod
    def _hours(raw) -> tuple | None:
        """'17:00-18:00' -> (1020, 1080) in minutes of the day, or None when it is not that.
        '17-18' and '17h-18h' are read too: the same range, written shorter."""
        m = re.fullmatch(r"\s*(\d{1,2})(?::(\d{2}))?h?\s*-\s*(\d{1,2})(?::(\d{2}))?h?\s*",
                         str(raw or ""), re.IGNORECASE)
        if not m:
            return None
        h1, m1, h2, m2 = (int(x or 0) for x in m.groups())
        if h1 > 24 or h2 > 24 or m1 > 59 or m2 > 59:
            return None
        lo, hi = h1 * 60 + m1, h2 * 60 + m2
        return (lo, hi) if lo != hi and lo < 1440 and hi <= 1440 else None

    @staticmethod
    def _in_hours(view: dict, lo: int, hi: int, clock) -> bool:
        """Does this event overlap [lo, hi) on any day, read on `clock`? An all-day event never
        does: a hotel stay is not what he has at 17h."""
        if view.get("all_day"):
            return False
        try:
            start = datetime.fromisoformat(view.get("start") or "")
            end = datetime.fromisoformat(view.get("end") or view.get("start") or "")
        except ValueError:
            return False
        if start.tzinfo is None or end.tzinfo is None:
            return False
        if clock is not None:
            start, end = start.astimezone(clock), end.astimezone(clock)
        if end <= start:
            end = start + timedelta(minutes=1)
        span = hi - lo if hi > lo else hi - lo + 1440    # "22:00-02:00" runs past midnight
        day = start.date() - timedelta(days=1)
        while day <= end.date():
            opens = datetime.combine(day, datetime.min.time(), start.tzinfo) + timedelta(minutes=lo)
            if start < opens + timedelta(minutes=span) and end > opens:
                return True
            day += timedelta(days=1)
        return False

    def _list(self, inp: dict) -> ActionResult:
        hours = self._hours(inp.get("hours"))
        # With no end named it is "what is coming up": the next ten, as it always was. With one,
        # the read stopped at ten too and nothing said so: a week's agenda ended on Wednesday
        # night and read as if Thursday to Sunday were empty.
        if hours:
            wanted = self._LIST_SCANNED
        elif inp.get("time_max"):
            wanted = self._LIST_SHOWN + 1
        else:
            wanted = 10
        params = dict(singleEvents=True, orderBy="startTime",
                      maxResults=wanted, timeMin=inp.get("time_min") or self._now_iso())
        if inp.get("time_max"):
            params["timeMax"] = inp["time_max"]
        items = self._list_events(**params)
        views = [self._event_view(e) for e in items]
        try:
            window = datetime.fromisoformat(params["timeMin"])
            window_start = window.date()
        except (KeyError, ValueError):
            window, window_start = None, None
        data: dict = {}
        if hours:
            # The hours are on the clock time_min is written in, which is the one he asked on.
            clock = window.tzinfo if window is not None else None
            views = [v for v in views if self._in_hours(v, *hours, clock)]
            data["hours"] = [f"{m // 60:02d}:{m % 60:02d}" for m in hours]
        if inp.get("time_min") and inp.get("time_max"):
            # The days he asked about, for the agenda: a day with nothing on it gets its line too.
            data["window"] = {"time_min": inp["time_min"], "time_max": inp["time_max"]}
        cut = wanted != 10 and len(views) > self._LIST_SHOWN
        if cut:
            views = views[:self._LIST_SHOWN]
            data["cut"] = True
        if hours and not views:
            summary = f"Nothing between {data['hours'][0]} and {data['hours'][1]} on those days."
        else:
            summary = self._agenda(views, window_start) or "No upcoming events."
        if cut:
            summary += f"\n\nOnly the first {self._LIST_SHOWN} events are shown; there are more after these."
        return {"ok": True, "summary": summary, "data": {"items": views, **data}}

    def _find(self, inp: dict) -> ActionResult:
        """Robust prose->event resolver. Full-text pass first (Google `q` matches summary,
        description, location and attendees); if that finds nothing, scan the window and rank
        client-side by fuzzy similarity to the query/title/attendee, so a slightly-off phrasing
        still surfaces the event. Returns ranked candidates each carrying its id."""
        query = inp.get("query")
        attendee = inp.get("attendee")
        title_contains = inp.get("title_contains")
        params = dict(singleEvents=True, orderBy="startTime",
                      maxResults=25, timeMin=inp.get("time_min") or self._now_iso())
        if inp.get("time_max"):
            params["timeMax"] = inp["time_max"]

        terms = " ".join(t for t in (query, attendee, title_contains) if t)
        signal = any((query, attendee, title_contains))
        items: list[dict] = []
        used_fuzzy = False
        if terms:
            items = self._list_events(q=terms, **params)
        if not items:  # nothing via full-text — pull the window and rank ourselves
            used_fuzzy = True
            items = self._list_events(**params)

        views = [self._event_view(e) for e in items]
        ranked = self._rank(views, query=query, attendee=attendee, title_contains=title_contains)
        # The full-text pass already matched, so keep those. The fuzzy fallback pulled the whole
        # window, so drop candidates that don't plausibly match the query (else "no match" would
        # return everything). No text signal (time-only find) → keep the window chronologically.
        if used_fuzzy and signal:
            ranked = [v for v in ranked
                      if self._relevance(v, query, attendee, title_contains) >= _MATCH_THRESHOLD]
        if not ranked:
            return {"ok": True, "summary": "No matching events found.", "data": {"items": []}}
        head = "Best matches (use the id to act):\n" if len(ranked) > 1 else "Found:\n"
        summary = head + self._lines(ranked)
        # A time-only find is how she reads a window's events for what the agenda leaves out
        # (place, guests). Google stops at maxResults, so a full page may not be the whole window,
        # and she must not answer for days she was not given.
        if not signal and len(items) >= params["maxResults"]:
            summary += (f"\n(Only the first {params['maxResults']} events of this window are "
                        "shown; there may be more after the last one.)")
        return {"ok": True, "summary": summary, "data": {"items": ranked}}

    @staticmethod
    def _score(view: dict, needle: str | None) -> float:
        if not needle:
            return 0.0
        hay = " ".join([view.get("title") or "", view.get("location") or "",
                        " ".join(view.get("attendees") or [])]).lower()
        n = needle.lower()
        if n in hay:
            return 1.0
        best = 0.0
        for word in hay.split():
            best = max(best, difflib.SequenceMatcher(None, n, word).ratio())
        return best

    def _relevance(self, view: dict, query, attendee, title_contains) -> float:
        return (max(self._score(view, query), self._score(view, title_contains))
                + 0.5 * self._score(view, attendee))

    def _rank(self, views: list[dict], *, query, attendee, title_contains) -> list[dict]:
        if not any((query, attendee, title_contains)):
            return views  # no signal — keep chronological order
        return sorted(
            views, key=lambda v: self._relevance(v, query, attendee, title_contains),
            reverse=True,
        )

    def _update(self, inp: dict) -> ActionResult:
        eid = inp.get("event_id")
        if not eid:
            return {"ok": False, "error": "validation", "summary": "update needs an event_id."}
        cal, found = self._locate(eid)
        prev = self._event_view(found)
        if (resolve_kind(inp, prev) and provided(inp, "start") and provided(inp, "end")
                and as_day(inp["end"]) < as_day(inp["start"])):
            return {"ok": False, "error": "validation",
                    "summary": "the last day of an all-day event cannot be before its first."}
        # Rescheduling with only a new start keeps the event's length. For a timed event that
        # is its duration in minutes; for an all-day event it is its span in DAYS — which the
        # old code could not express, so it fell through to the default meeting length and
        # collapsed a week-long trip into a 45-minute block at midnight.
        inp = keep_length(inp, prev)
        # all-day spans ride on _default_last_day, off `prev` — no guess needed here.
        body, conference = self._body_from(inp, existing=prev)
        if not body:
            # An empty patch is a guaranteed lie: Google returns 200 and the unchanged event, and
            # we would report "Updated". This is exactly how `virtual: false` used to behave.
            return {"ok": False, "error": "no_change",
                    "summary": "update had nothing to change — say what should be different."}

        kw = dict(calendarId=cal, eventId=eid, body=body,
                  sendUpdates=self._send_updates(inp))
        if conference:
            kw["conferenceDataVersion"] = 1
        ev = self._service().events().patch(**kw).execute()
        view = self._event_view(ev)
        meet = self._meet_link(ev)

        # Verify against the RESPONSE. A 200 only says Google accepted the request, not that it
        # did what was asked — the removal of a Meet came back 200 with the Meet still attached.
        missed = self._unapplied(inp, view, meet)
        if missed:
            return {"ok": False, "error": "not_applied",
                    "summary": f"Google accepted the change but did not apply: {', '.join(missed)}.",
                    "data": {**view, "meet_link": meet}}

        # `notified` rides on the result as it does for create and delete: without it the change
        # card always said "the guests won't be notified", even when Google had just emailed them.
        return {"ok": True, "summary": f"Updated '{view['title']}' → {self._fmt_when(view)}",
                "data": {**view, "meet_link": meet,
                         "notified": self._send_updates(inp) != "none"}}

    @staticmethod
    def _unapplied(inp: dict, view: dict, meet: str | None) -> list[str]:
        """Which requested changes are NOT visible in the event Google returned."""
        missed: list[str] = []
        if provided(inp, "virtual"):
            if inp["virtual"] and not meet:
                missed.append("video call not created")
            elif not inp["virtual"] and meet:
                missed.append("video call still attached")
        if provided(inp, "title") and (view.get("title") or "") != inp["title"]:
            missed.append("title")
        if provided(inp, "location") and not inp.get("virtual"):
            if (view.get("location") or "") != inp["location"]:
                missed.append("location")
        if (provided(inp, "attendees")
                and guest_set(view.get("attendees")) != guest_set(inp["attendees"])):
            missed.append("guests")
        if provided(inp, "all_day") and bool(view.get("all_day")) != bool(inp["all_day"]):
            missed.append("all-day setting")
        if provided(inp, "start"):
            want = as_day(inp["start"]) if view.get("all_day") else inp["start"]
            if not _same_dt(view.get("start"), want):
                missed.append("start time")
        # An all-day span is only half-verified by the start; a wrong end is a wrong event.
        if view.get("all_day") and provided(inp, "end") and view.get("end") != as_day(inp["end"]):
            missed.append("last day")
        return missed

    def _delete(self, inp: dict) -> ActionResult:
        eid = inp.get("event_id")
        if not eid:
            return {"ok": False, "error": "validation", "summary": "delete needs an event_id."}
        # Fetch the event first, so the cancellation card can show its title/time and whether it
        # had guests (the delete itself is what matters — best-effort).
        view: dict = {}
        cal = self._cals()[-1]
        try:
            cal, ev = self._locate(eid)
            view = self._event_view(ev)
        except Exception:
            pass
        notified = self._send_updates(inp) != "none"
        self._service().events().delete(
            calendarId=cal, eventId=eid,
            sendUpdates=self._send_updates(inp)).execute()
        label = f" '{view['title']}'" if view.get("title") else ""
        return {"ok": True, "summary": f"Cancelled{label}.",
                "data": {"event_id": eid, "title": view.get("title"), "start": view.get("start"),
                         "end": view.get("end"), "all_day": view.get("all_day"),
                         "timezone": view.get("timezone"),
                         "days": view.get("days"), "attendees": view.get("attendees"),
                         "had_attendees": bool(view.get("attendees")), "notified": notified}}

    # ---- is he free then? --------------------------------------------------------------

    def _zone(self):
        try:
            from zoneinfo import ZoneInfo

            return ZoneInfo(self.s.calendar_timezone)
        except Exception:
            return timezone.utc

    def _now(self) -> datetime:
        return datetime.now(self._zone())

    def _aware(self, iso: str) -> datetime:
        """An instant we can compare. A time with no offset is on his clock."""
        dt = datetime.fromisoformat(iso)
        return dt if dt.tzinfo else dt.replace(tzinfo=self._zone())

    @staticmethod
    def _takes_his_time(e: dict, skip_id: str | None) -> bool:
        """Is he really somewhere else during this event?

        Not when it is the event being moved, was cancelled, is marked "free", is where he is
        working from that day, or is an invitation he declined. And not when it is all-day: a
        birthday, a holiday or a trip sits over the whole day and would make every hour of it
        "busy", so a meeting could never be booked on one."""
        if skip_id and e.get("id") == skip_id:
            return False
        if e.get("status") == "cancelled" or e.get("transparency") == "transparent":
            return False
        if e.get("eventType") == "workingLocation":
            return False
        if not (e.get("start") or {}).get("dateTime") or not (e.get("end") or {}).get("dateTime"):
            return False
        return not GoogleCalendarService._declined(e)

    def _busy(self, inp: dict) -> ActionResult:
        """Is he free for this write? Asked before its card is shown (skills/calendar.py).

        `inp` is {"verb", "write", "prev"}: the create or update as it will run, and for an update
        the event as it stands. The answer is times only, {"conflict", "start", "end", "minutes",
        "free": [{start, end}]}, where `free` is the rest of that day he could take a meeting of
        this length. Nothing in it says what the other event is; it was never read (_BUSY_FIELDS).

        Not checked, and so never a conflict: an all-day write, an update that moves nothing, a
        time that cannot be parsed. The card then goes out as it always did."""
        verb = inp.get("verb")
        write = dict(inp.get("write") or {})
        unchecked: ActionResult = {"ok": True, "summary": "not checked",
                                   "data": {"checked": False}}
        prev = None
        skip_id = None
        if verb == "update":
            if not any(provided(write, f) for f in ("start", "end", "all_day")):
                return unchecked
            skip_id = write.get("event_id")
            prev = inp.get("prev") or None
            if prev is None and skip_id:
                prev = self._event_view(self._locate(skip_id)[1])
            write = keep_length(write, prev)
        elif verb != "create":
            return unchecked
        if resolve_kind(write, prev):
            return unchecked
        try:
            start_iso, end_iso = timed_span(write, prev, self._default_minutes(),
                                            self.s.default_start_hour)
            start, end = self._aware(start_iso), self._aware(end_iso)
        except (TypeError, ValueError):
            return unchecked
        if end <= start:
            return unchecked

        # The part of that day worth offering, widened to hold the meeting itself.
        zone = self._zone()
        midnight = start.astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0)
        lo = min(midnight + timedelta(hours=getattr(self.s, "free_day_from_hour", 8)), start)
        hi = max(midnight + timedelta(hours=getattr(self.s, "free_day_until_hour", 20)), end)
        items = self._list_events(
            timeMin=lo.isoformat(), timeMax=hi.isoformat(),
            singleEvents=True, orderBy="startTime", maxResults=250, fields=_BUSY_FIELDS)
        busy: list = []
        for e in items:
            if not self._takes_his_time(e, skip_id):
                continue
            try:
                s, en = self._aware(e["start"]["dateTime"]), self._aware(e["end"]["dateTime"])
            except (TypeError, ValueError):
                continue
            if en > s:
                busy.append((s, en))

        data = {"checked": True, "start": start.astimezone(zone).isoformat(),
                "end": end.astimezone(zone).isoformat(),
                "minutes": int((end - start).total_seconds() // 60)}
        # Touching is not overlapping: a meeting that ends at 11:00 leaves 11:00 free.
        if not any(s < end and en > start for s, en in busy):
            return {"ok": True, "summary": "free", "data": {**data, "conflict": False}}

        # What is left of the day starts now, on the next quarter hour.
        now = self._now().replace(second=0, microsecond=0)
        now += timedelta(minutes=(-now.minute) % 15)
        free = free_windows(busy, max(lo, now), hi, end - start)
        return {"ok": True, "summary": "busy", "data": {
            **data, "conflict": True,
            "free": [{"start": a.astimezone(zone).isoformat(),
                      "end": b.astimezone(zone).isoformat()} for a, b in free]}}

    # ---- dispatch ----------------------------------------------------------------------

    # `busy` is the system's own read, made before a card. It is in no schema the model sees.
    _VERBS = {"create": "_create", "list": "_list", "find": "_find",
              "update": "_update", "delete": "_delete", "busy": "_busy"}

    async def _remember(self, inputs: dict) -> ActionResult:
        """The address-book write. Runs OUT OF BAND — stripped at the confirm node, dispatched
        detached, never rendered. It touches Google only through the Directory's durable outbox,
        so nothing in the reply path can be delayed or failed by it."""
        if self.directory is None:
            return {"ok": True, "summary": "contacts off", "data": {}}
        name = (inputs.get("name") or "").strip()
        email = (inputs.get("email") or "").strip()
        if not email:
            return {"ok": False, "error": "validation", "summary": "remember needs an email."}
        await self.directory.remember(name, email, phone=inputs.get("_phone"))
        return {"ok": True, "summary": f"noted {name}".strip(), "data": {"email": email}}

    def _attempts_for(self, verb: str, inputs: dict) -> int:
        """How many times this verb may be replayed.

        `create` is protected by its idempotency key: a replayed insert collides with 409 and we
        re-fetch, so guests are invited exactly once. `update` and `delete` have no such shield —
        Calendar v3 exposes no idempotency parameter on patch or delete, so there is no token to
        mint — and they default to notifying every guest. A broken pipe is genuinely ambiguous
        about whether Google received the write, so replaying one can email everybody a second
        time about a single change. Replay them only when no notification can go out."""
        if verb in ("update", "delete") and self._send_updates(inputs) != "none":
            return 1
        return _MAX_ATTEMPTS

    @staticmethod
    def _is_duplicate(exc: Exception) -> bool:
        """Google's "that identifier already exists" — our own retry landing twice."""
        return getattr(getattr(exc, "resp", None), "status", None) == 409

    @staticmethod
    def _is_transient(exc: Exception) -> bool:
        """Did the request fail before Google could answer? Only then is a replay safe."""
        if isinstance(exc, _TRANSIENT_EXC):
            return True
        status = getattr(getattr(exc, "resp", None), "status", None)
        return status in _TRANSIENT_STATUS

    async def run(self, verb: str, inputs: dict) -> ActionResult:
        """Run one verb, retrying only what is safe to replay.

        A fresh connection per call (see `_service`) removes the cause of the broken pipes; this
        removes the class. Both are wanted — the next transient error will not be this one."""
        if verb == "remember":
            # Async and local: no Google call, no thread, no retry ladder.
            try:
                return await self._remember(inputs)
            except Exception as exc:  # never raise into the graph
                log.warning("calendar.remember failed: %s", exc)
                return {"ok": False, "error": str(exc), "summary": "remember failed"}

        method = self._VERBS.get(verb)
        if not method:
            return {"ok": False, "error": "unknown_verb",
                    "summary": f"no calendar verb {verb!r}"}

        # One key for this whole run, retries included. Only `create` reads it; a custom event
        # id must be base32hex (0-9, a-v), which uuid4().hex satisfies.
        if verb == "create":
            inputs = {**inputs, "_idempotency_key": uuid.uuid4().hex}

        attempts = self._attempts_for(verb, inputs)
        # Which addresses this write actually put on an invite — recorded after success so the
        # address book learns the owner's real preference and, when the guest list proves it,
        # who the chat is. This is the only producer of contact_links rows. The list goes over
        # WHOLE: who else is on the invite is the evidence, and one call per guest bound the
        # chat to whichever guest came last.
        used = list(inputs.get("attendees") or []) if verb in ("create", "update") else []

        last: Exception | None = None
        for attempt in range(attempts):
            try:
                res = await asyncio.to_thread(getattr(self, method), inputs)
                if res.get("ok") and verb in ("create", "update"):
                    res = await self._short_link(res)
                if res.get("ok") and used and self.directory is not None:
                    try:
                        await self.directory.note_used(used, phone=inputs.get("_phone"))
                    except Exception as exc:  # bookkeeping must never fail a calendar write
                        log.warning("note_used failed for %s: %s", used, exc)
                return res
            except Exception as exc:  # never raise into the graph
                last = exc
                if not self._is_transient(exc) or attempt == attempts - 1:
                    break
                log.warning("calendar.%s transient (%s); retry %d/%d",
                            verb, exc, attempt + 1, attempts - 1)
                await asyncio.sleep(_BACKOFF_BASE * (2 ** attempt))
        return self._on_error(last, verb)

    async def _short_link(self, res: ActionResult) -> ActionResult:
        """The card's event link, shortened after the write has landed. Outside the retry
        ladder on purpose: the shortener can only ever hand back the long link, never fail a
        booking or replay one."""
        data = res.get("data") or {}
        long = data.get("html_link")
        if self.shortlinks is None or not long:
            return res
        short = await self.shortlinks.shorten(long)
        if not short or short == long:
            return res
        return {**res, "summary": (res.get("summary") or "").replace(long, short),
                "data": {**data, "html_link": short}}

    def _on_error(self, exc: Exception, verb: str) -> ActionResult:
        status = getattr(getattr(exc, "resp", None), "status", None)
        if status in (401, 403):
            err = "auth"
        elif status == 404:
            err = "not_found"
        elif self._is_transient(exc):
            # Named, so the confirm/respond path can tell "the network hiccuped" from "Google
            # said no" and report it honestly instead of silently asking the same question again.
            err = "transient"
        else:
            err = str(exc)
        log.exception("calendar.%s failed: %s", verb, err)
        return {"ok": False, "error": err, "summary": f"calendar.{verb} failed: {err}"}

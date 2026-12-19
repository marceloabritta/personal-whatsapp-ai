"""The booking skill — "@lisa find a time for me and Felipe to talk".

She arranges a meeting the way a secretary would: reads his calendar (`look`), chooses three times
herself and offers them in the chat (`offer`), waits — days if need be — for the answer, settles
what is missing (call or in person, the place, the guest's email), and books it (`book`). Or lets
it go (`drop`).

Who decides what:
  - CHOOSING the times is hers. Too many things make a time good (travel across town, a breather
    between calls, lunch, how full the day is, the other person's clock, what he likes) to write
    them all down as rules. She says why for every time she offers and every one she passed over,
    and that is logged with the outcome (booking/store.py), so what keeps recurring can become code.
  - Code keeps the HARD lines (`booking_recheck`): she has read the days she offers, nothing
    overlaps what is already there, nothing is in the past, the weekdays and clocks are right, and
    no message of hers carries anything from his calendar (the leak guard).
  - PERMISSION is code's (`BookingConfirm`). His tag is his permission to book a time she offered,
    or one she checked and found free, when the other person picks it: no card. A time she did not
    look at, a weekend, a guest who is not in the chat, or her own doubt (`ask_owner`) gets his card.

The offer message and the booked note are written in code (skills/booking_format.py), so what the
other person reads is exactly what was checked."""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from ..intent import classify_confirmation
from ..presets import fold
from ..state import APPROVED_BY, HANDOFF_MARK, OWNER_YES
from ..zones import zone_of
from .base import Skill
from .booking_format import (
    calendar_shape, compose_book, fmt_booked, fmt_dropped, fmt_failure, fmt_offer,
)
from .calendar import _normalize, calendar_busy_check, calendar_context
from .confirm import FlagConfirm
from .render import LLMReadback, Programmatic

# --- the router matcher -------------------------------------------------------------------
#
# Phrases, not words: "horário" and "reunião" alone are the calendar's ("marca reunião amanhã 15h"
# has its time). What only this skill does is FIND the time, so the matcher looks for that ask.

_PHRASES = (
    # pt
    "acha um horario", "achar um horario", "ache um horario", "acha horario", "acha uma hora",
    "encontra um horario", "encontrar um horario", "encontre um horario",
    "ve um horario", "ver um horario", "veja um horario", "ve uma data", "ver uma data",
    "procura um horario", "procurar um horario", "procure um horario",
    "sugere horarios", "sugerir horarios", "sugira horarios", "sugere uns horarios",
    "sugere alguns horarios", "propoe horarios", "propor horarios", "proponha horarios",
    "oferece horarios", "oferecer horarios", "manda uns horarios", "manda alguns horarios",
    "manda horarios", "acha uma data", "achar uma data", "encontra uma data",
    "ve quando ele pode", "ve quando ela pode", "ve quando eles podem", "ver quando ele pode",
    "achar um tempo", "acha um tempo", "marca um horario com", "marcar um horario com",
    "acha um horario", "combina um horario", "combinar um horario", "combine um horario",
    # en
    "find a time", "find time", "find some time", "find a slot", "find us a time",
    "suggest times", "suggest a few times", "suggest some times", "propose times",
    "propose a few times", "offer times", "offer some times", "set up a time", "find a date",
    "send some times", "send a few times", "work out a time", "sort out a time",
    # es
    "busca un horario", "buscar un horario", "encuentra un horario", "encontrar un horario",
    "sugiere horarios", "sugerir horarios", "propon horarios", "proponer horarios",
    "busca una hora", "buscar una hora", "coordina un horario", "coordinar un horario",
)
_PHRASES_N = tuple(f" {p} " for p in _PHRASES)


def booking_matcher(text: str) -> str:
    """"yes" | "no" — is he asking her to find a time? (programmatic, no model call)."""
    norm = f" {_normalize(text)} "
    return "yes" if any(p in norm for p in _PHRASES_N) else "no"


# --- schemas ------------------------------------------------------------------------------
#
# Its own schema, apart from the calendar's (which sits at Anthropic's 24-optional cap). Fields are
# required wherever the model always has an answer, so they cost nothing against that cap.

_STR = {"type": "string"}
_INT = {"type": "integer"}
_BOOL = {"type": "boolean"}
_WEEKDAY = {"type": "string", "enum": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
                                       "Saturday", "Sunday"]}
_SLOT = {"type": "object", "additionalProperties": False,
         "required": ["start", "end", "weekday", "why"],
         "properties": {"start": _STR, "end": _STR, "weekday": _WEEKDAY, "why": _STR}}
_PASSED = {"type": "object", "additionalProperties": False, "required": ["start", "why"],
           "properties": {"start": _STR, "why": _STR}}

BOOKING_TASK_SCHEMAS = {
    "look": {"required": [], "properties": {"time_min": _STR, "time_max": _STR}},
    "offer": {
        "required": ["slots", "passed_over", "format", "minutes", "counterpart_timezone"],
        "properties": {
            "slots": {"type": "array", "items": _SLOT},
            "passed_over": {"type": "array", "items": _PASSED},
            "format": {"type": "string", "enum": ["call", "in_person", "ask"]},
            "minutes": _INT,
            "counterpart_timezone": _STR,
        },
    },
    "book": {
        "required": ["title", "start", "end", "weekday", "timezone", "format", "attendees",
                     "description", "why", "ask_owner"],
        "properties": {
            "title": _STR, "start": _STR, "end": _STR, "weekday": _WEEKDAY, "timezone": _STR,
            "format": {"type": "string", "enum": ["call", "in_person"]},
            "attendees": {"type": "array", "items": _STR},
            "description": _STR, "why": _STR, "ask_owner": _BOOL,
            "location": _STR, "send_invites": _BOOL,
        },
    },
    "drop": {"required": ["reason"], "properties": {"reason": _STR}},
}

DESCRIBE = ("Arrange a meeting for {owner_name}: find good times on his Google Calendar, offer them "
            "in this chat, and book the one the other person picks.")

GUIDANCE = """Booking — {owner_name} asked you to arrange a meeting with the person (or people) of this chat: find good times on his calendar, offer them here, listen for the answer, settle what is missing, and book it. You are his secretary for this one meeting.

WHERE — only in the chat with the person he is meeting: a one-to-one chat, or a small group. The lines after these instructions say which. In his chat with himself, or when the person he names is not in this chat, emit nothing and tell him in one line to tag you in the chat with that person.

1. LOOK FIRST — emit `booking.look` with "time_min" and "time_max" for the days his request points to, "message" null. With nothing said, leave both out: the system reads the next {look_days} days. "semana que vem" is Monday to Friday of next week; "essa semana", the rest of this week. At most {look_max_days} days. The result is his calendar for those days, with titles, places and calls. Never offer a time from a day you have not looked at in this conversation, and look again before a new round when your last look is from another day.

2. CHOOSE — you choose, the way a thoughtful secretary who knows him would. No rule picks the times for you; weigh everything:
- His working day: about 09:00 to 18:30, Monday to Friday, unless his notes below say otherwise. Evenings and weekends only when he or the other person asks for them.
- Travel. An in-person meeting needs time to get there and back, whatever is next to it. Next to anything in person at another place, leave a generous gap on both sides (in a city like São Paulo, 45 to 60 minutes, more across town or at rush hour). After a call or anything else, still at least 30 minutes: he has to get there. A call right after an in-person meeting elsewhere needs the same 30 minutes for him to get back. Two things at the same place need little gap.
- Calls need a short breather between them (10 to 15 minutes). Avoid a third call back to back.
- Lunch, around 12:00 to 14:00, stays free unless the meeting is a lunch.
- A day of travel (an all-day trip, a flight) is not a day for meetings unless he says so; neither is the morning after a late event.
- How full each day already is. Spread the three: different days when you can, a morning and an afternoon, the soonest good ones first.
- The other person: their clock when they are elsewhere (their number's country, what they said) — the time must suit their working day too — and anything they said they prefer.
- What he asked for: the length, the days, the part of the day, a call or in person.
- His booking notes, when the lines after these instructions have them, win over all of the above.

3. OFFER — emit `booking.offer`, "message" null, "state" "awaiting_answer". The system writes and sends the offer itself, listing the times; never list times in "message".
- "slots": three times (fewer only when there are not three you would stand behind), each with "start" and "end" as full ISO datetimes on {owner_name}'s clock ({owner_tz}, with its offset), "weekday" from the table of days, and "why": one plain line on what makes it a good time ("free morning, nothing in person before it").
- "passed_over": the times that looked possible and you turned down, with "why" ("14:00 Tue: only 20 min after an in-person lunch across town"). Two to five of the most telling. This is how he learns how you choose, so be specific.
- "minutes": the length (what was asked, else his standard length below). "format": "call" when he asked for a call or Meet, or the person is in another city; "in_person" when he asked for in person or a place; "ask" when nobody said, and the offer asks them. "counterpart_timezone": the other person's IANA zone when you know they are on another clock, else {owner_tz}.

4. LISTEN — once the offer is out, you are in this chat for this booking and nothing else, and you are strict about it. Speak only when a message plainly does one of these: picks a time, turns them down, proposes another time, answers how or where, gives an email, calls it off, or asks you about it. Everything else gets "message" null and "state" "awaiting_answer": the two of them talking about other things, thanks, a joke, a sticker, him chatting with the person. When they are working it out between themselves, stay silent until they land on something.

5. SETTLE — when a time is chosen, see what is still missing and ask for all of it in ONE short message, written in "message" with no action (the one step where you write the message yourself), "state" "awaiting_answer": how ("Google Meet ou presencial?") when the offer asked and nobody answered; where, for in person (one of his saved places, a place they name); and the email of each guest with no address in the address book above or in this chat ("Qual o seu e-mail para o convite?"): the invite goes to them for a call and for a meeting in person alike, so ask for it together with the rest, not after. Ask them, not him.

6. BOOK — emit `booking.book`, "message" null:
- "start" and "end": the chosen time exactly as offered, or as agreed. "weekday", and "timezone": the zone the time is on ({owner_tz} for the times you offered).
- "title": what the meeting is about, short; with no topic, "{owner_name} & <their name>".
- "format" and, in person, "location" (a saved place's name is fine; the system writes its address).
- "attendees": the complete list of guest emails: the person (or people) of this chat he is meeting.
- "description": two to four short lines for the invite, which the guests will read: what it is about, from the conversation, and a last line that it was arranged by {owner_name}'s assistant on WhatsApp ("Agendado pela assistente do {owner_name} via WhatsApp."), in the chat's language. Nothing private, nothing about his other commitments.
- "why": one line on why this time.
- "ask_owner": true when he should approve it himself: a time nobody offered that you would not have chosen (outside his working day, a weekend, a tight gap), a guest he did not mention, anything unusual. Otherwise false.
The system books it and confirms in the chat. When "ask_owner" is true, or the time is not one you looked at, it shows {owner_name} a card first, and only his yes books it.

THEY PROPOSE ANOTHER TIME — when your look covers that day, judge it as you would your own choice: good → book it ("ask_owner" false); not good → say kindly it does not work for him (never why) and offer close alternatives with `booking.offer`. Not covered → look first.
NONE OF THEM WORKS — they turn the times down with nothing else: look again if needed and offer a new round with `booking.offer`.
IT IS OFF — {owner_name} calls it off ("deixa", "esquece", "eu marco com ele") or the person declines the meeting → emit `booking.drop` with a short "reason", and in "message" one short line, or null.
ALREADY BOOKED — no booking is open here and {owner_name} asks to cancel or move a meeting that is already booked → do not emit `booking.drop` (it lets go only of a booking still being arranged); hand it to the calendar skill with "call", which shows him a card before it changes anything.
NOT FREE ANY MORE — a result saying a time is no longer free: tell them that time is no longer available, nothing more, and offer the nearest good alternatives with `booking.offer`.
A "not proposed" note before his card means he is not free then: say only that he has another commitment then, and offer other times.

PRIVACY — you read his calendar to choose. Never write anything from it in a message: no title, no place, no person, no hour of something else he has, not even the reason a time does not work. "Ele já tem um compromisso nesse horário" is the most you ever say. The system checks every message you write for these.

When the meeting is booked or dropped, set "state" to "close"."""


# --- the per-turn prompt block ------------------------------------------------------------

_WD = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _when(iso: str | None, zone) -> str:
    try:
        dt = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return str(iso)
    if zone is not None and dt.tzinfo is not None:
        dt = dt.astimezone(zone)
    return f"{_WD[dt.weekday()]} {dt:%Y-%m-%d %H:%M}"


def thread_block(thread: dict | None, settings) -> str:
    """What is open in this chat, read back from the booking's own record."""
    if not thread:
        return ""
    zone = zone_of(settings.calendar_timezone)
    lines = [f"\n\nA booking is open in this chat (round {thread.get('round') or 1}). You offered "
             f"these times, on {settings.owner_name}'s clock:"]
    for s in thread.get("slots") or []:
        end = _when(s.get("end"), zone)[-5:]
        lines.append(f"  {s['n']}. {_when(s.get('start'), zone)}-{end} [{s.get('start')}/{s.get('end')}]")
    how = {"call": "a call (Google Meet)", "in_person": "in person",
           "ask": "not settled yet: you asked"}.get(thread.get("format") or "ask", "not settled yet")
    lines.append(f"How: {how}. Length: {thread.get('minutes') or '?'} min.")
    if thread.get("counterpart_tz"):
        lines.append(f"The other person is on another clock: {thread['counterpart_tz']}.")
    lines.append(f"It closes {_when(datetime.fromtimestamp(float(thread.get('expires_at') or 0), zone).isoformat(), zone)} "
                 f"if nobody answers. Any of these times can be booked when they pick it.")
    return "\n".join(lines)


def booking_context(state: dict, ctx: dict):
    """The calendar's own block (his presets, who this chat is with, the address book), then his
    booking notes, the standard length, and what is open in this chat."""
    settings = ctx.get("settings")
    owner = getattr(settings, "owner_name", "the owner")
    base = calendar_context(state, ctx)
    if isinstance(base, dict):
        block, patch = base.get("block") or "", dict(base.get("state") or {})
    else:
        block, patch = base or "", {}
    presets = ctx.get("presets")
    extra = ""
    if state.get("is_self_chat"):
        extra += f"\n\nThis is {owner}'s chat with himself: nobody else reads it."
    minutes = presets.meeting_minutes() if presets is not None else getattr(
        settings, "default_meeting_minutes", 45)
    extra += f"\n\n{owner}'s standard meeting length: {minutes} minutes."
    notes = presets.booking_notes() if presets is not None and hasattr(presets, "booking_notes") else None
    if notes:
        extra += (f"\n\n{owner}'s booking notes, in his own words — they win over the defaults in "
                  f"the instructions:\n{notes}")
    thread = state.get("booking_thread")
    extra += thread_block(thread, settings) if thread else "\n\nNo booking is open in this chat yet."
    return {"block": block + extra, "state": patch}


# --- what the model said: the hard lines --------------------------------------------------

# Words that are a title or a place for many people: saying them gives nothing away.
_GENERIC = {
    "almoco", "lunch", "almuerzo", "jantar", "dinner", "cena", "cafe", "coffee", "reuniao",
    "meeting", "reunion", "call", "ligacao", "focus", "foco", "bloqueado", "blocked", "busy",
    "ocupado", "google meet", "meet", "zoom", "teams", "microsoft teams", "online", "remoto",
    "remote", "escritorio", "office", "oficina", "casa", "home", "academia", "gym", "pessoal",
    "personal", "trabalho", "work", "evento", "event", "compromisso", "viagem", "trip", "voo",
    "flight",
}
_OBSERVATION = re.compile(r"^\[(booking|calendar|contacts|setup)\.[a-z_]+ (result|not proposed|not run)\]")


def _said_text(state: dict) -> str:
    """What the people in this chat have written this loop — not her, not the system's results."""
    parts = [state.get("turn_text") or ""]
    for m in state.get("messages") or []:
        if isinstance(m, dict):
            role, content = m.get("role"), m.get("content")
        else:
            role = "assistant" if getattr(m, "type", "") == "ai" else "user"
            content = getattr(m, "content", "")
        if role == "assistant":
            continue
        if isinstance(content, list):
            content = " ".join(b.get("text", "") for b in content if isinstance(b, dict))
        if not isinstance(content, str) or content.startswith(HANDOFF_MARK) \
                or content.startswith("[System check") or _OBSERVATION.match(content):
            continue
        parts.append(content)
    return "\n".join(parts)


def _private(agenda: dict | None, owner: str) -> list[tuple[str, str]]:
    """[(folded, as written)] — the titles and places of his calendar she was shown."""
    out: dict = {}
    owner_f = fold(owner)
    for e in (agenda or {}).get("events") or []:
        for raw in (e.get("title"), e.get("location")):
            text = (raw or "").strip()
            f = fold(text)
            if len(f) < 5 or f in _GENERIC or f == owner_f or "://" in f:
                continue
            out.setdefault(f, text)
            if raw is e.get("location") and "," in text:
                head = fold(text.split(",")[0])
                if len(head) >= 8 and head not in _GENERIC:
                    out.setdefault(head, text.split(",")[0].strip())
    return list(out.items())


def leaks(message: str | None, state: dict, owner: str) -> list[str]:
    """The titles and places of his calendar this message gives away, when nobody in the chat had
    already said them. Her own words only: the offer and the booked note are written in code."""
    if not message or state.get("is_self_chat"):
        return []
    msg = fold(message)
    said = fold(_said_text(state))
    hits = []
    for f, raw in _private(state.get("booking_agenda"), owner):
        if f in said:
            continue
        if re.search(r"(?<![\w])" + re.escape(f) + r"(?![\w])", msg):
            hits.append(raw)
    return hits


def _parse(iso) -> datetime | None:
    try:
        return datetime.fromisoformat(iso) if iso else None
    except (TypeError, ValueError):
        return None


def _busy_spans(agenda: dict | None, zone) -> list:
    from ..booking.features import timed_busy

    return [(s, e) for s, e, _ in timed_busy(agenda, zone)]


def _hm(dt: datetime, zone) -> str:
    return dt.astimezone(zone).strftime("%a %Y-%m-%d %H:%M") if zone else dt.isoformat()


def offer_problems(action: dict, state: dict, settings, now: datetime) -> list[str]:
    """What is wrong with an offer that code can tell for certain."""
    zone = zone_of(settings.calendar_timezone)
    agenda = state.get("booking_agenda")
    if not agenda:
        return ["You have not looked at his calendar in this conversation. Emit booking.look for "
                "the days you mean first, and offer only after you have read them."]
    lo, hi = _parse(agenda.get("from")), _parse(agenda.get("to"))
    slots = [s for s in action.get("slots") or [] if isinstance(s, dict)]
    out: list[str] = []
    if not slots:
        return ["An offer needs at least one time in \"slots\"."]
    if len(slots) > 3:
        out.append("Offer three times at most.")
    busy = _busy_spans(agenda, zone)
    starts: list[datetime] = []
    for i, s in enumerate(slots, 1):
        st, en = _parse(s.get("start")), _parse(s.get("end"))
        if st is None or en is None:
            out.append(f"Time {i}: \"start\" and \"end\" must be full ISO datetimes.")
            continue
        if st.tzinfo is None or en.tzinfo is None:
            out.append(f"Time {i}: write the offset ({settings.calendar_timezone}) on start and end.")
            continue
        if en <= st:
            out.append(f"Time {i}: it ends before it starts.")
            continue
        if st < now + timedelta(minutes=15):
            out.append(f"Time {i} ({_hm(st, zone)}) has already passed or is too soon.")
        if lo and hi and (st < lo or en > hi):
            out.append(f"Time {i} ({_hm(st, zone)}) is outside the days you looked at "
                       f"({_hm(lo, zone)} to {_hm(hi, zone)}). Look at those days first.")
        clash = next(((a, b) for a, b in busy if a < en and b > st), None)
        if clash:
            out.append(f"Time {i} ({_hm(st, zone)}-{en.astimezone(zone):%H:%M}) overlaps something "
                       f"already on his calendar ({clash[0].astimezone(zone):%H:%M}-"
                       f"{clash[1].astimezone(zone):%H:%M}).")
        if zone is not None and st.utcoffset() != st.astimezone(zone).utcoffset():
            out.append(f"Time {i}: write it on his clock, {settings.calendar_timezone}, with that "
                       f"zone's offset.")
        if any(abs((st - o).total_seconds()) < 60 for o in starts):
            out.append(f"Time {i} is the same as another one.")
        starts.append(st)
        minutes = action.get("minutes")
        if isinstance(minutes, int) and abs((en - st).total_seconds() / 60 - minutes) > 1:
            out.append(f"Time {i} lasts {int((en - st).total_seconds() // 60)} min, but \"minutes\" "
                       f"says {minutes}.")
    return out


def _as_calendar(result: dict) -> dict:
    """The offer's times and the booking, as calendar creates, for the weekday and clock checks."""
    actions = []
    for a in result.get("actions") or []:
        if not isinstance(a, dict):
            continue
        if a.get("task") == "booking.offer":
            for s in a.get("slots") or []:
                if isinstance(s, dict):
                    actions.append({"task": "calendar.create", "start": s.get("start"),
                                    "weekday": s.get("weekday")})
        elif a.get("task") == "booking.book":
            actions.append({"task": "calendar.create", "start": a.get("start"), "end": a.get("end"),
                            "weekday": a.get("weekday"), "timezone": a.get("timezone")})
    return {"actions": actions, "message": result.get("message")}


def booking_recheck(result: dict, state: dict, settings):
    """(result, note). Code's look at a booking pass: the weekdays and clocks, the offer's hard
    lines, and nothing from his calendar in her message. A note sends her back once."""
    from datetime import date

    from ..prompt import today_in
    from . import timezone_check, weekday_check

    home = settings.calendar_timezone
    now = datetime.now(zone_of(home))
    notes: list[str] = []
    probe = _as_calendar(result)
    days = weekday_check.mismatches(probe, date.fromisoformat(today_in(home)))
    if days:
        notes.append(weekday_check.correction(days))
    zones = timezone_check.mismatches(probe)
    if zones:
        notes.append(timezone_check.correction(zones))
    problems: list[str] = []
    for a in result.get("actions") or []:
        if not isinstance(a, dict):
            continue
        if a.get("task") == "booking.offer":
            problems += offer_problems(a, state, settings, now)
        elif a.get("task") == "booking.book":
            st = _parse(a.get("start"))
            if st is None or st.tzinfo is None:
                problems.append("The booking's \"start\" must be a full ISO datetime with its offset.")
            elif st < now:
                problems.append("The booking's time has already passed.")
    if problems:
        notes.append("[System check, not from anyone in the chat] Your last answer was not sent, "
                     "because:\n" + "\n".join(f"- {p}" for p in problems) +
                     "\nFix it and answer again in full.")
    leaked = leaks(result.get("message"), state, settings.owner_name)
    if leaked:
        notes.append("[System check, not from anyone in the chat] Your message was not sent: it "
                     "names something from his calendar that nobody here has said (" +
                     "; ".join(f'"{x}"' for x in leaked) + "). Never write what else he has, "
                     "where, or with whom. Write it again without it.")

    # Clean up: the book's zone stays only when it is another clock than his.
    actions = []
    for a in result.get("actions") or []:
        if isinstance(a, dict) and a.get("task") == "booking.book":
            a = {k: v for k, v in a.items() if k != "weekday"}
            settled = timezone_check.settle({"actions": [{**a, "task": "calendar.create"}]}, home)
            b = settled["actions"][0]
            a = {**{k: v for k, v in a.items() if k != "timezone"},
                 **({"timezone": b["timezone"]} if "timezone" in b else {}),
                 "start": b.get("start", a.get("start")), "end": b.get("end", a.get("end"))}
        actions.append(a)
    cleaned = {**result, "actions": actions} if result.get("actions") else result
    return cleaned, ("\n\n".join(notes) if notes else None)


# --- permission ---------------------------------------------------------------------------

def _guest_grounded(email: str, state: dict, said: str) -> bool:
    """A guest is someone of this chat: their address was written here, or their card in the
    address book is one of the people in this chat."""
    e = (email or "").strip().lower()
    if not e:
        return False
    if e in said.lower():
        return True
    seen = (state.get("seen_contacts") or {}).get(e) or {}
    return bool(seen.get("chat_name"))


def delegation_refused(action: dict, state: dict, settings) -> str | None:
    """None when his tag already covers this booking; otherwise why it needs his card."""
    if not getattr(settings, "booking_delegated", False):
        return "delegation_off"
    if action.get("ask_owner"):
        return "she_asked"
    thread = state.get("booking_thread")
    if not thread:
        return "no_booking"
    zone = zone_of(settings.calendar_timezone)
    st, en = _parse(action.get("start")), _parse(action.get("end"))
    if st is None or en is None or st.tzinfo is None or en <= st:
        return "unparsed"
    if st <= datetime.now(zone):
        return "past"
    from ..booking.store import same_instant

    offered = any(same_instant(s.get("start"), action.get("start"))
                  and same_instant(s.get("end"), action.get("end"))
                  for s in thread.get("slots") or [])
    if not offered:
        agenda = state.get("booking_agenda")
        if not agenda:
            return "not_looked"
        lo, hi = _parse(agenda.get("from")), _parse(agenda.get("to"))
        if not lo or not hi or st < lo or en > hi:
            return "outside_look"
        if any(a < en and b > st for a, b in _busy_spans(agenda, zone)):
            return "busy"
        if st.astimezone(zone).weekday() >= 5:
            return "weekend"
    said = _said_text(state)
    for g in action.get("attendees") or []:
        if not _guest_grounded(g, state, said):
            return "other_guest"
    return None


def _prepare_book(action: dict, presets) -> dict:
    """His card shows what will be booked: the guest-email preset, a saved place's address."""
    out = dict(action)
    if presets is None:
        return out
    if "send_invites" not in out and not presets.notify_guests():
        out["send_invites"] = False
    if out.get("format") == "in_person" and out.get("location"):
        place = presets.place(out["location"])
        if place:
            out["location"] = place["address"]
    return out


async def _precheck_book(action: dict, state: dict, deps) -> dict | None:
    """Before his card: is he free then? The calendar's own look, on the booking as a create."""
    return await calendar_busy_check(calendar_shape(action), state, deps)


class BookingConfirm(FlagConfirm):
    """`book` runs on his yes to a card, as every write does, or with no card when his tag already
    covers it (`delegation_refused`). Decided in code from the booking's record and what she read,
    never from anything the model can set to say yes: `ask_owner` can only ask for MORE."""

    def __init__(self) -> None:
        super().__init__({"book"}, compose_map={"book": compose_book}, prepare=_prepare_book,
                         precheck=_precheck_book)

    def detect(self, text: str, action=None) -> str:
        return classify_confirmation(text, "create")

    async def confirm(self, *, action: dict, state: dict, deps) -> dict:
        if action.get(APPROVED_BY) == OWNER_YES:
            return {"ok": True, "reason": OWNER_YES}
        why = delegation_refused(action, state, (deps or {}).get("settings"))
        if why is None:
            return {"ok": True, "reason": "delegated"}
        return {"ok": False, "reason": why}


# --- what each run needs from the chat ----------------------------------------------------

def _counterpart(state: dict) -> str | None:
    if state.get("chat_kind") == "group":
        return None
    return state.get("partner_name") or None


def booking_resolve_gate(verb: str, inputs: dict, state: dict):
    """(inputs with the chat's facts, error). The handler is built from settings alone, so the
    chat, the loop, what she read and whose turn it is ride in on underscore keys."""
    thread = state.get("booking_thread") or {}
    by = "owner" if (state.get("from_me") or state.get("owner_replies")) else "other"
    common = {"_by": by, "_agenda": state.get("booking_agenda"),
              "_lang": state.get("session_lang") or state.get("lang"),
              "_counterpart": _counterpart(state)}
    if verb == "offer":
        if state.get("is_self_chat"):
            return None, {"error": "not_here",
                          "summary": "Times are offered in the chat with the person he is meeting, "
                                     "never in his chat with himself. Tell him to tag you there."}
        if not state.get("booking_agenda"):
            return None, {"error": "no_look", "summary": "Look at his calendar first (booking.look)."}
        chat = {"jid": state.get("remote_jid"), "alt_jid": state.get("alt_jid"),
                "key": state.get("chat_key"), "alt_key": state.get("alt_key"),
                "kind": state.get("chat_kind")}
        return {**inputs, **common, "_chat": chat, "_loop_id": state.get("loop_id"),
                "_called_for": thread.get("called_for") or state.get("called_for")}, None
    if verb == "book":
        owner_yes = any(isinstance(a, dict) and a.get("task") == "booking.book"
                        and a.get(APPROVED_BY) == OWNER_YES for a in state.get("actions") or [])
        return {**inputs, **common, "_thread_id": thread.get("thread_id"),
                "_delegated": not owner_yes}, None
    if verb == "drop":
        return {**inputs, **common, "_thread_id": thread.get("thread_id")}, None
    return inputs, None


BOOKING = Skill(
    name="booking",
    kind="local",
    describe=DESCRIBE,
    guidance=GUIDANCE,
    verbs=["look", "offer", "book", "drop"],
    schemas=BOOKING_TASK_SCHEMAS,
    handler_cls=None,  # set below, to keep the tools import out of the registry's import cycle
    confirm=BookingConfirm(),
    render={
        "look": LLMReadback(),
        "offer": Programmatic(fmt_offer, on_failure=fmt_failure),
        "book": Programmatic(fmt_booked, on_failure=fmt_failure),
        "drop": Programmatic(fmt_dropped),
    },
    matcher=booking_matcher,
    resolve_gate=booking_resolve_gate,
    context_provider=booking_context,
    calls={"contacts", "calendar"},
    recheck=booking_recheck,
    enabled_by="booking_enabled",
    # Only his own message brings a turn here; once here, the other person's answers stay here
    # ("pode agendar na quarta" is the calendar's vocabulary, and this booking's answer).
    owner_only=True,
    holds_loop=True,
    # Choosing three good times is the judgment this skill is for: thinking on.
    model="claude-sonnet-5",
    effort="medium",
    think=True,
)

from ..tools.booking import BookingService  # noqa: E402

BOOKING.handler_cls = BookingService

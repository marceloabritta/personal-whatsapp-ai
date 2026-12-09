"""The calendar skill — the local-action domain: create / list / find / update / delete.

Assembles the domain policy around the infra client: the prose (DESCRIBE/GUIDANCE) and the
per-verb input schemas stay co-located with the Google handler in tools/calendar.py and
tools/schemas.py (so prompt and behaviour never drift), and this module bundles them into the
Skill together with the confirm/render policies and the router matcher."""
from __future__ import annotations

import difflib
import unicodedata
from datetime import datetime

from ..presets import MEETING_MINUTES
from ..state import HANDOFF_MARK
from ..tools.calendar import (
    BUSY_GUIDANCE, CONTACTS_CALL_GUIDANCE, CONTACTS_GUIDANCE, DEFAULTS_GUIDANCE, DESCRIBE,
    GUIDANCE, GoogleCalendarService, apply_presets,
)
from ..tools.schemas import CALENDAR_TASK_SCHEMAS
from .base import Skill
from .calendar_format import (
    busy_line, compose_create, compose_delete, compose_update,
    fmt_create, fmt_delete, fmt_failure, fmt_list, fmt_update,
)
from .confirm import FlagConfirm
from .render import LLMReadback, Programmatic


# --- the router matcher -------------------------------------------------------------------
#
# Reuses the intent.py idea (normalise → lexicon → difflib fuzzy) to give the router a cheap,
# programmatic read of whether a turn is calendar work — WITHOUT a model call:
#
#   "yes"      strong scheduling signal          → route to calendar, no LLM
#   "no"       no calendar signal at all          → the router falls back to web (default)
#   "maybe"    a weak/time-only signal            → the router escalates to the LLM classifier
#
# Kept deliberately conservative: unusual phrasings land in "maybe" and the classifier decides,
# rather than being force-routed here. Thresholds are meant to be tuned from real traces.

# Unambiguous scheduling words (EN / PT / ES). Any hit → "yes".
_STRONG = {
    "schedule", "reschedule", "meeting", "appointment", "calendar", "agenda", "remind",
    "reminder", "invite", "invitee", "event", "attendee", "attendees", "guest", "guests",
    "agendar", "reagendar", "reagende", "reuniao", "compromisso", "marcar", "remarcar",
    "remarque", "lembrete", "convite", "convidado", "convidados", "convidar", "evento",
    "calendario",
    "agenda", "reunion", "cita", "recordatorio", "agendame", "invitado", "invitados",
    "birthday", "aniversario", "cumpleanos", "holiday", "feriado",
    "vacation", "ferias", "vacaciones", "pto",
}

# Weak / time-ish words that MIGHT be scheduling but often are not ("cancel my sub", "monday
# news"). Present without a strong word → "maybe".
_WEAK = {
    "cancel", "move", "book", "tomorrow", "today", "tonight", "morning", "afternoon", "evening",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "am", "pm",
    "cancelar", "mover", "amanha", "hoje", "manha", "tarde", "noite",
    "segunda", "terca", "quarta", "quinta", "sexta", "sabado", "domingo",
    "manana", "hoy", "lunes", "martes", "miercoles", "jueves", "viernes", "sabado", "domingo",
    "trip", "viagem", "viaje", "folga", "block", "bloquear", "inteiro",
}


def _normalize(s: str) -> str:
    """Casefold + strip accents/punctuation → space-separated tokens (same as intent._normalize)."""
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = "".join(c if (c.isalnum() or c.isspace()) else " " for c in s.lower())
    return " ".join(s.split())


def _hits(tokens: list[str], lexicon: set[str], threshold: float) -> bool:
    for tok in tokens:
        if tok in lexicon:
            return True
        if len(tok) >= 6 and any(
            difflib.SequenceMatcher(None, tok, w).ratio() >= threshold
            for w in lexicon if len(w) >= 6
        ):
            return True
    return False


# Multi-word signals the token lexicon structurally cannot see: _normalize splits on
# whitespace, so "all day" and "dia inteiro" are two tokens each and no single-token entry can
# ever match them — while "dia" alone is far too common to put in _WEAK.
_STRONG_PHRASES = ("all day", "dia inteiro", "todo el dia", "day off", "dia de folga")


def calendar_matcher(text: str, *, threshold: float = 0.86) -> str:
    """"yes" | "no" | "maybe" — is this turn calendar work? (programmatic, no model call)."""
    norm = _normalize(text)
    if any(p in norm for p in _STRONG_PHRASES):
        return "yes"
    tokens = norm.split()
    if not tokens:
        return "no"
    if _hits(tokens, _STRONG, threshold):
        return "yes"
    if _hits(tokens, _WEAK, threshold):
        return "maybe"
    return "no"


def presets_block(presets, owner: str) -> str | None:
    """The owner's presets, as the model reads them — only what differs from the calendar
    instructions' own defaults, plus the saved places. None when nothing does, so with nothing
    set the prompt is byte-for-byte the pre-presets one.

    The system applies the length, the video call and the guest emails itself (apply_presets);
    the model is told them so that what it says and the explicit flags it sends agree with them.
    The places are the part it must USE: "at my house" has to become an address, and only the
    model can tell that "minha casa" means the place he saved as "casa"."""
    if presets is None:
        return None
    lines: list[str] = []
    if presets.is_set(MEETING_MINUTES):
        lines.append(f"- Standard meeting length: {presets.meeting_minutes()} minutes — this "
                     f"replaces the default length above. Leave \"end\" out unless he gives one.")
    if not presets.video_call():
        lines.append("- Video call: OFF by default. A timed event with no place gets NO Meet "
                     "link. Send \"virtual\": true only when he asks for a call, a Meet or a "
                     "video meeting.")
    if not presets.notify_guests():
        lines.append("- Guest emails: OFF by default. Guests are added to the event without "
                     "being emailed. Send \"send_invites\": true only when he asks for the guests "
                     "to be invited by email or notified.")
    places = presets.places()
    if places:
        lines.append("- Saved places. When he says one of these is where the meeting happens — "
                     "by its name or in his own words for it (\"minha casa\" for casa) — set "
                     "\"location\" to its address, copied exactly. A place not listed here is "
                     "written the way he said it, as before:")
        lines.extend(f"  - {p['name']}: {p['address']}" for p in places)
    if not lines:
        return None
    head = (f"\n\n{owner}'s presets — he set these himself in setup, and they replace the "
            f"matching defaults in the calendar instructions above. The system applies them to "
            f"every booking; never ask him about them.")
    return head + "\n" + "\n".join(lines)


# A one-to-one chat's JID. A group is @g.us; a status or a broadcast list is nobody to meet.
_ONE_TO_ONE = ("@s.whatsapp.net", "@lid")


def one_to_one(state: dict, settings) -> bool:
    """Is this a chat between the owner and exactly one other person?

    Not a group, and not his chat with himself. The second test reads the number as well as the
    flag: under LID addressing his own chat can arrive with an opaque id, and only its phone twin
    says whose it is."""
    if not str(state.get("remote_jid") or "").endswith(_ONE_TO_ONE):
        return False
    if state.get("is_self_chat"):
        return False
    owner_key = getattr(settings, "owner_key", "") or ""
    return not (owner_key and state.get("phone") == owner_key)


def chat_line(owner: str, partner: dict | None, name: str | None, *,
              book_ready: bool, phone) -> str | None:
    """The line that tells the model it is in a one-to-one chat, and who with. None when nothing
    says who the other person is.

    The calendar instructions make the person he is talking to a guest of any meeting he asks for
    there (GUIDANCE, "WHO it is with"). That rule needs two facts the transcript does not state:
    that this is a one-to-one chat at all, and which card is the other person's. Without them,
    "@lisa agendar amanha 13hrs" in his wife's chat was booked as an event titled "Marcelo" with
    nobody on it, her address sitting two lines above in the address book.

    `partner` is their card and `name` what WhatsApp calls them. With neither, there is no line:
    told only that somebody was there, the model made a name up ("Find Lívia's email") or asked
    him who he was talking to."""
    if partner is None and not name:
        return None
    who = f'"{name}", the other speaker in the transcript' if name else "one other person"
    line = f"\n\nThis chat is one-to-one: {owner} and {who}."
    if partner is not None:
        card = partner.get("name") or "(unnamed)"
        return line + (f" In {owner}'s address book that person is \"{card}\", the line marked "
                       f"THIS CHAT below.")
    if book_ready and phone:
        return line + f" No card in {owner}'s contacts has this chat's number."
    return line


def group_room(state: dict, settings, d) -> list:
    """[(participant, card or None)] for a small group, or [] when this is not one.

    A group counts as small while at most `group_guests_max` people besides the owner have written
    in it. Past that, "the people here" is not a guest list, and only the people he names are."""
    if state.get("chat_kind") != "group" or d is None or not getattr(d, "ready", False):
        return []
    people = list(state.get("participants") or [])
    if not people or len(people) > getattr(settings, "group_guests_max", 6):
        return []
    return d.room(people)


def group_line(owner: str, room: list) -> str | None:
    """The line that tells the model it is in a small group, and who is in it. None for no room.

    The calendar instructions make the people of a small group the guests of a meeting he asks for
    there without naming anyone (GUIDANCE, "WHO it is with"). In a group where he and two others
    agreed "15h30" and he said "@lisa agendar google meet", neither of them was named in
    the text: their names were only the transcript's speaker labels, he called one of them by a
    nickname and the other by an @-mention. She had both addresses and asked him for them."""
    if not room:
        return None
    parts = []
    for p, card in room:
        if p.get("name"):
            who = f'"{p.get("name")}"'
        elif p.get("phone"):
            who = f"the person writing from {p.get('phone')}"
        else:
            # The transcript labels them with this id, and his @-mentions of them carry its digits.
            who = f'the person writing as "{p.get("lid")}"'
        if card is None and not p.get("phone"):
            parts.append(f"{who} (WhatsApp hides their number, so no card in {owner}'s contacts "
                         f"is theirs)")
        elif card is None:
            parts.append(f"{who} (no card in {owner}'s contacts has their number)")
        else:
            parts.append(f'{who} (in the address book: "{card.get("name") or "(unnamed)"}", the line '
                         f"marked IN THIS CHAT below)")
    others = len(room)
    return (f"\n\nThis chat is a group of {others + 1}: {owner} and the {others} "
            f"{'person' if others == 1 else 'people'} who have written in it: "
            + "; ".join(parts) + ".")


def calendar_context(state: dict, ctx: dict):
    """The prompt blocks for this turn — the owner's presets, who a one-to-one chat is with, and
    the address book — plus what the address book surfaced.

    Pure and synchronous — it runs inside the reply path. All of the work is exact dictionary
    lookups against the in-process snapshots (measured at 0.3 ms over 2,000 contacts); the fuzzy
    matching this codebase uses elsewhere was measured at 5 s over the same book, as blocking CPU
    inside an async node, which stalls every chat rather than just this one."""
    settings = ctx.get("settings")
    owner = getattr(settings, "owner_name", "the owner")
    d = ctx.get("directory")
    ready = d is not None and getattr(d, "ready", False)
    pblock = presets_block(ctx.get("presets"), owner) or ""

    partner = None
    room: list = []
    if one_to_one(state, settings):
        partner = d.chat_partner(state.get("phone")) if ready else None
        pblock += chat_line(owner, partner, state.get("partner_name"),
                            book_ready=ready, phone=state.get("phone")) or ""
    else:
        room = group_room(state, settings, d)
        pblock += group_line(owner, room) or ""

    book = _address_book_context(state, ctx, partner, room)
    if book is None:
        return pblock or None
    return {"block": pblock + book["block"], "state": book["state"]}


def _address_book_context(state: dict, ctx: dict, partner: dict | None = None,
                          room: list | None = None):
    """The address-book block and the contacts it surfaced, or None. `partner` is the card of the
    person a one-to-one chat is with: always listed, and marked as such. `room` is `group_room`'s:
    the cards of a small group's people, listed first and marked IN THIS CHAT."""
    d = ctx.get("directory")
    settings = ctx.get("settings")
    if d is None or not getattr(d, "ready", False):
        return None                      # fails open: no block, and Lisa asks as she does today
    text = state.get("turn_text") or state.get("text") or ""
    found = d.mentions(
        text,
        phone=state.get("phone"),
        # The room. In a group `phone` is None, so this is the only identity evidence there is.
        phones=state.get("participant_phones"),
        limit=getattr(settings, "contacts_max_in_prompt", 5),
    )
    partner_rn = (partner or {}).get("resource_name")
    if partner_rn and all(c.get("resource_name") != partner_rn for c, _why in found):
        # `mentions` lists the chat's own card unless stronger hits filled the limit. The person
        # the meeting is with by default is the last one to cut.
        found = [(partner, "phone"), *found]
    here = {card["resource_name"]: p.get("name") or "" for p, card in room or [] if card is not None}
    if here:
        # The people in the room come first, whatever else the scan surfaced: they are who a
        # meeting arranged here is with. One of them it found as an ambiguous name is theirs now.
        members = [(card, "member") for p, card in room if card is not None]
        found = members + [(c, why) for c, why in found if c.get("resource_name") not in here]
    if not found:
        return None
    # What the chat itself calls the people in it: the name each writes under. The card puts it
    # before a different saved name, which is the owner's own and not for the chat to read.
    said = dict(here)
    if partner_rn and state.get("partner_name"):
        said[partner_rn] = state["partner_name"]
    seen = {}
    for c, why in found:
        if why == "name?":
            continue  # ambiguous: no address is attributable to it, so none is remembered
        for e in c.get("emails") or []:
            seen[e.lower()] = {"name": c.get("name") or "",
                               "resource_name": c.get("resource_name") or "",
                               "n_emails": len(c.get("emails") or [])}
            if said.get(c.get("resource_name")):
                seen[e.lower()]["chat_name"] = said[c["resource_name"]]
    block = d.block(found, settings.owner_name, partner=partner_rn, room=here or None)
    if not block.strip():
        return None
    return {"block": block, "state": {"seen_contacts": seen}}


def _contacts_heard(state: dict) -> bool:
    """The contacts skill already answered somewhere in this loop."""
    for m in state.get("messages") or []:
        content = m.get("content") if isinstance(m, dict) else getattr(m, "content", "")
        if isinstance(content, str) and content.startswith(HANDOFF_MARK) \
                and content[len(HANDOFF_MARK):].startswith("The contacts skill"):
            return True
    return False


def _guest_in_title(title: str, owner_name: str) -> str | None:
    """The other side of a "Marcelo & Felipe" title, the form the calendar prompt gives a meeting
    whose topic it could not tell. None for any other title."""
    left, sep, right = (title or "").partition("&")
    owner = _normalize(owner_name).split()[:1]
    if not sep or not right.strip() or _normalize(left).split() != owner:
        return None
    return right.strip()


# --- when he is not free ------------------------------------------------------------------
#
# On 2026-11-10 he tagged "@lisa agendar aqui em casa, 11 as 12:30" in a chat with a partner and
# got a card for a time he already had a meeting in. Nothing had looked. Now the system looks
# before every card, and what a held-back booking leaves behind is a note for the model, not a
# message for the chat: she says he is not free, as a secretary would, and settles another time
# with the people in the conversation.
#
# What she can let slip is bounded by what she is given, so she is given times and nothing else.
# The handler does not even fetch the other event's title (tools/calendar.py, _BUSY_FIELDS).

_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

# How the confirm node opens the note: "[calendar.create not proposed] …".
NOT_PROPOSED = " not proposed] "


def _role_text(m) -> tuple[str, str]:
    """(role, text) of a checkpointed message, whichever shape it came back in."""
    if isinstance(m, dict):
        role, content = m.get("role", "user"), m.get("content")
    else:
        role = "assistant" if getattr(m, "type", "") == "ai" else "user"
        content = getattr(m, "content", "")
    return role, content if isinstance(content, str) else ""


def _is_busy_note(text: str) -> bool:
    return text.startswith("[calendar.") and NOT_PROPOSED in text[:48]


def _hhmm(iso: str) -> str:
    return datetime.fromisoformat(iso).strftime("%H:%M")


def busy_note(owner: str, data: dict) -> str:
    """What the model is told when a booking is held back: that he is not free then, and when
    he is. Built from the handler's times-only answer, so there is no title here to repeat."""
    start, end = data["start"], data["end"]
    d = datetime.fromisoformat(start)
    minutes = data.get("minutes")
    free = data.get("free") or []
    if free:
        windows = ", ".join(f"{_hhmm(w['start'])} to {_hhmm(w['end'])}" for w in free)
        rest = (f"The times he is free that day, each long enough for the {minutes} minutes "
                f"this takes: {windows}. They are for you to choose from, never to read out.")
    else:
        rest = (f"He has no other free time that day long enough for the {minutes} minutes "
                f"this takes.")
    return (f"{owner} is not free then: something else is already on his calendar during "
            f"{_WEEKDAYS[d.weekday()]}, {d:%Y-%m-%d}, {_hhmm(start)} to {_hhmm(end)} "
            f"[slot {start}/{end}]. No card was shown, and you are not told what the other "
            f"thing is. {rest} Now follow WHEN HE IS NOT FREE.")


def _told_and_answered(state: dict, slot: str) -> bool:
    """She has already said he is not free at this very time, and he is the one speaking now.

    That is the only way the same time comes back to be proposed for a reason: he heard it and
    said to book it anyway. Read off the thread: the note for this slot, then a message of hers
    after it (the note alone means nobody was told yet, and the model is merely insisting).
    Someone else speaking is not him deciding to double-book himself."""
    if not (state.get("from_me") or state.get("owner_replies")):
        return False
    noted = False
    for m in state.get("messages") or []:
        role, text = _role_text(m)
        if role == "assistant":
            if noted:
                return True
        elif _is_busy_note(text) and f"[slot {slot}]" in text:
            noted = True
    return False


async def calendar_busy_check(action: dict, state: dict, ctx: dict) -> dict | None:
    """Before a booking's card: is he free then? (FlagConfirm.precheck)

    None when there is nothing to look at. Otherwise {"hold", "trace"}, and when `hold` is true
    also "note" (for the model) and "say" (the line the code sends if the model cannot be asked).

    A read that fails holds nothing back. The card going out for a time he is busy is yesterday's
    behaviour; no card at all because Google hiccuped would be a booking lost."""
    settings = ctx.get("settings")
    if not getattr(settings, "busy_check_enabled", False):
        return None
    verb = (action.get("task") or "").partition(".")[2]
    handler = ctx.get("handler")
    if verb not in ("create", "update") or handler is None:
        return None
    write = {k: v for k, v in action.items() if k != "task" and not k.startswith("_")}
    prev = (state.get("seen_events") or {}).get(action.get("event_id")) if verb == "update" else None
    res = await handler.run("busy", {"verb": verb, "write": write, "prev": prev}) or {}
    data = res.get("data") or {}
    if not res.get("ok"):
        return {"hold": False, "trace": {"read": "failed", "error": res.get("error")}}
    if not data.get("checked"):
        return {"hold": False, "trace": {"read": "skipped"}}
    trace = {"read": "ok", "start": data.get("start"), "end": data.get("end"),
             "conflict": bool(data.get("conflict"))}
    if not data.get("conflict"):
        return {"hold": False, "trace": trace}
    slot = f"{data['start']}/{data['end']}"
    if _told_and_answered(state, slot):
        return {"hold": False, "trace": {**trace, "anyway": True}}
    owner = getattr(settings, "owner_name", "the owner")
    lang = state.get("session_lang") or state.get("lang")
    return {"hold": True, "note": busy_note(owner, data), "say": busy_line(owner, lang),
            "trace": {**trace, "free": len(data.get("free") or [])}}


def _busy_unanswered(state: dict) -> bool:
    """A "not proposed" note is the last word in the thread: she has not spoken since."""
    for m in reversed(state.get("messages") or []):
        role, text = _role_text(m)
        if role == "assistant":
            return False
        if _is_busy_note(text):
            return True
    return False


def _say_he_is_busy(result: dict, state: dict, settings) -> dict:
    """Told he is not free, the model said nothing and did nothing → the line is said for it.

    Whether to offer another time is hers to judge. That he hears his booking did not go ahead is
    not: silence here leaves him waiting for a card that will never come."""
    if not getattr(settings, "busy_check_enabled", False):
        return result
    if result.get("message") or result.get("actions") or result.get("call"):
        return result
    if not _busy_unanswered(state):
        return result
    lang = state.get("session_lang") or result.get("lang")
    return {**result, "state": "awaiting_answer",
            "message": busy_line(getattr(settings, "owner_name", "the owner"), lang)}


def calendar_revise(result: dict, state: dict, settings) -> dict:
    """Code's second look at a calendar pass (Skill.revise): the two steps the prompt asks for
    and the model now and then skips."""
    said = _say_he_is_busy(result, state, settings)
    if said is not result:
        return said
    return _contacts_first(result, state, settings)


def _contacts_first(result: dict, state: dict, settings) -> dict:
    """A booking for someone with no address, made before asking the contacts skill → ask it first.

    The prompt already says to (CONTACTS_CALL_GUIDANCE), and most passes do. Live, some still put up
    "Marcelo & Testolini" with no guests, reasoning that he had not asked for an invite, so the card
    went out naming a person who would never hear of the meeting while his address sat in the book.
    The sign is in the output itself: a create titled with him and a guest, and no guest on it.

    Only once per loop, and only when nothing else explains the empty guest list: the person is not
    in the address block (that line is the model's to weigh), he did not ask for a quiet event, and
    contacts has not answered yet. Contacts that finds nobody hands back, and the booking then goes
    out as the model wrote it."""
    if not getattr(settings, "contacts_crud_on", False):
        return result
    if result.get("call") or state.get("skill_stack") or int(state.get("skill_calls") or 0):
        return result
    if not (state.get("from_me") or state.get("owner_replies")):
        return result                      # contacts is his alone; the call would only be refused
    actions = result.get("actions") or []
    if len(actions) != 1 or actions[0].get("task") != "calendar.create":
        return result
    create = actions[0]
    if create.get("attendees") or create.get("send_invites") is False:
        return result
    guest = _guest_in_title(create.get("title") or "", getattr(settings, "owner_name", ""))
    if not guest:
        return result
    guest_toks = set(_normalize(guest).split())
    for seen in (state.get("seen_contacts") or {}).values():
        if guest_toks & set(_normalize(seen.get("name") or "").split()):
            return result                  # listed above: the model saw what is on file
    if _contacts_heard(state):
        return result

    known = [{"field": k, "value": str(v).lower() if isinstance(v, bool) else str(v)}
             for k, v in create.items() if k != "task" and v not in (None, "", [])]
    request = f"Find {guest}'s email, for an invite"
    return {**result, "actions": [], "message": None, "call": {"skill": "contacts", "request": request},
            "workflow": {"task": "calendar.create", "known_inputs": known,
                         "open_questions": [{"field": "attendees",
                                             "reason": f"need {guest}'s email"}]}}


def calendar_recheck(result: dict, state: dict, settings):
    """Every weekday she wrote must be its date's (skills/weekday_check.py), and every time zone
    she named must be the one its time is written in (skills/timezone_check.py). Returns the
    result without the check-only `weekday` field and with `timezone` left only where the time is
    on another clock than his, and the note that sends her back when either check fails."""
    from datetime import date

    from ..prompt import today_in
    from . import timezone_check, weekday_check

    home = getattr(settings, "calendar_timezone", "UTC")
    today = date.fromisoformat(today_in(home))
    notes = []
    days = weekday_check.mismatches(result, today)
    if days:
        notes.append(weekday_check.correction(days))
    zones = timezone_check.mismatches(result)
    if zones:
        notes.append(timezone_check.correction(zones))
    cleaned = timezone_check.settle(weekday_check.strip_weekday(result), home)
    return cleaned, ("\n\n".join(notes) if notes else None)


def calendar_resolve_gate(verb: str, inputs: dict, state: dict):
    """(patched_inputs, error) — update/delete must target an event surfaced by a prior search
    in THIS loop. Moved verbatim out of the execute node, which used to hardcode it; behaviour
    is unchanged, the rule simply belongs to the skill that owns it."""
    if verb in ("update", "delete") and inputs.get("event_id") not in (state.get("seen_event_ids") or []):
        return None, {"error": "unresolved_id",
                      "summary": f"Cannot {verb}: that event was not found via a prior search — "
                                 f"run find first, then {verb} the id it returns."}
    return inputs, None


CALENDAR = Skill(
    name="calendar",
    kind="local",
    describe=DESCRIBE,
    guidance=GUIDANCE,
    verbs=["create", "list", "find", "update", "delete", "remember"],
    schemas=CALENDAR_TASK_SCHEMAS,
    handler_cls=GoogleCalendarService,
    # The confirm policy composes the confirmation prompt per verb (no LLM writes it) and detects
    # the owner's "yes" in code (skills.confirm.FlagConfirm.detect).
    confirm=FlagConfirm(
        {"create", "update", "delete"},
        compose_map={"create": compose_create, "update": compose_update, "delete": compose_delete},
        # His presets (length, video call, guest emails, places) are written into the held write
        # before its card is composed — one value for the card and the event both.
        prepare=apply_presets,
        # And his calendar is read for that time before the card is shown at all.
        precheck=calendar_busy_check,
    ),
    # Render is PER VERB: writes + list render programmatically from the result; find keeps the
    # model (judgment / "which one?"). respond falls back to the model on failure or an
    # unsupported language.
    # A transient failure is reported in code too (fmt_failure) — never handed back to the
    # model, which would answer by silently re-proposing the action.
    render={
        "create": Programmatic(fmt_create, on_failure=fmt_failure),
        "update": Programmatic(fmt_update, on_failure=fmt_failure),
        "delete": Programmatic(fmt_delete, on_failure=fmt_failure),
        "list": Programmatic(fmt_list, on_failure=fmt_failure),
        "find": LLMReadback(),
    },
    matcher=calendar_matcher,
    resolve_gate=calendar_resolve_gate,
    # `remember` never enters the action loop: stripped at the confirm node, gated there against
    # the turn's text, dispatched detached, never rendered.
    side_effects={"remember"},
    context_provider=calendar_context,
    # With contacts off, the verb leaves the schema and the address-book rules leave the prompt,
    # so the build is the pre-feature one rather than one that merely never injects the block.
    gated_verbs={"remember": "contacts_enabled"},
    gated_guidance=[("contacts_enabled", CONTACTS_GUIDANCE),
                    ("contacts_crud_on", CONTACTS_CALL_GUIDANCE),
                    ("presets_enabled", DEFAULTS_GUIDANCE),
                    ("busy_check_enabled", BUSY_GUIDANCE)],
    calls={"contacts"},
    revise=calendar_revise,
    recheck=calendar_recheck,
    # Local, short, no live-web hops → the fast lane: Sonnet, medium effort, no thinking.
    model="claude-sonnet-5",
    effort="medium",
    think=False,
)

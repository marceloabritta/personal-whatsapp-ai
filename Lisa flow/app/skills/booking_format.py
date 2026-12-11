"""The booking messages code writes: the offer, the booked note, and his card.

The OFFER is written here, not by the model, so the times the other person reads are exactly the
times that were checked and recorded, each with its weekday from the calendar and, when they are
on another clock, both clocks. She chose the times; code only puts them on the page.

Localised like the calendar cards (pt / en / es); another language falls back to the model."""
from __future__ import annotations

from .calendar_format import (
    LANGS, _L as _CAL, _dt, _joined, _lang, _today, _two_clocks, compose_create, fmt_failure,
)

__all__ = ["fmt_offer", "fmt_booked", "fmt_dropped", "compose_book", "fmt_failure", "LANGS",
           "calendar_shape"]

_B = {
    "pt": {
        "hi": "Oi, {name}!", "hi_all": "Oi, pessoal!", "hi_anon": "Oi!",
        "intro": "O {owner} pediu para eu achar um horário para vocês conversarem ({minutes} min). "
                 "Ele pode em:",
        "again": "Então, que tal um destes ({minutes} min)?",
        "pick_one": "Qual fica melhor para você?", "pick_all": "Qual fica melhor para vocês?",
        "ask_format": "E prefere por Google Meet ou presencial?",
        "ask_format_all": "E preferem por Google Meet ou presencial?",
        "call": "Seria por Google Meet.", "in_person": "Seria presencial.",
        "booked": "Pronto, está marcado:", "meet": "Google Meet", "meet_link": "Link do Meet",
        "invited": "Enviei o convite para {who}.", "silent": "Não enviei convite por e-mail.",
        "description": "Descrição",
    },
    "en": {
        "hi": "Hi {name}!", "hi_all": "Hi all!", "hi_anon": "Hi!",
        "intro": "{owner} asked me to find a time for you two to talk ({minutes} min). He can do:",
        "again": "How about one of these, then ({minutes} min)?",
        "pick_one": "Which works best for you?", "pick_all": "Which works best for you all?",
        "ask_format": "And would you rather do it on Google Meet or in person?",
        "ask_format_all": "And would you rather do it on Google Meet or in person?",
        "call": "It would be on Google Meet.", "in_person": "It would be in person.",
        "booked": "All set, it's booked:", "meet": "Google Meet", "meet_link": "Meet link",
        "invited": "I've sent the invite to {who}.", "silent": "I didn't email an invite.",
        "description": "Description",
    },
    "es": {
        "hi": "¡Hola, {name}!", "hi_all": "¡Hola a todos!", "hi_anon": "¡Hola!",
        "intro": "{owner} me pidió buscar un horario para que hablen ({minutes} min). Él puede:",
        "again": "Entonces, ¿qué tal uno de estos ({minutes} min)?",
        "pick_one": "¿Cuál te queda mejor?", "pick_all": "¿Cuál les queda mejor?",
        "ask_format": "¿Y prefieres por Google Meet o en persona?",
        "ask_format_all": "¿Y prefieren por Google Meet o en persona?",
        "call": "Sería por Google Meet.", "in_person": "Sería en persona.",
        "booked": "Listo, quedó agendado:", "meet": "Google Meet", "meet_link": "Link de Meet",
        "invited": "Le envié la invitación a {who}.", "silent": "No envié invitación por correo.",
        "description": "Descripción",
    },
}


def _first_name(name: str | None) -> str | None:
    parts = (name or "").replace('"', "").split()
    return parts[0] if parts else None


def _slot_line(n: int, slot: dict, lang: str, today, home_tz: str | None,
               other_tz: str | None) -> str:
    """'1. 16/dez - Terça, 10:00 AM', or on two clocks when they are elsewhere:
    '1. 16/dez - Terça, 08:00 AM ET (Nova York) / 10:00 AM BRT (Brasília)'."""
    if other_tz:
        both = _two_clocks({"start": slot["start"], "timezone": other_tz}, lang, today, home_tz)
        if both:
            return f"{n}. {both[0]} / {both[1]}"
    return f"{n}. {_dt(slot['start'], lang, today)}"


def fmt_offer(results: list, state: dict) -> str:
    lang = _lang(state)
    L = _B[lang]
    data = results[0].get("data") or {}
    thread = data.get("thread") or {}
    owner = data.get("owner") or "Marcelo"
    group = (thread.get("chat_kind") or state.get("chat_kind")) == "group"
    minutes = thread.get("minutes") or 45
    lines: list = []
    if int(thread.get("round") or 1) > 1:
        lines.append(L["again"].format(minutes=minutes))
    else:
        name = _first_name(thread.get("counterpart"))
        hello = L["hi_all"] if group else (L["hi"].format(name=name) if name else L["hi_anon"])
        lines.append(f"{hello} {L['intro'].format(owner=owner, minutes=minutes)}")
    lines.append("")
    today = _today(state)
    for s in thread.get("slots") or []:
        lines.append(_slot_line(s["n"], s, lang, today, state.get("owner_tz"),
                                thread.get("counterpart_tz")))
    lines.append("")
    ask = L["pick_all"] if group else L["pick_one"]
    fmt = thread.get("format") or "ask"
    if fmt == "ask":
        ask = f"{ask} {L['ask_format_all'] if group else L['ask_format']}"
    elif fmt in ("call", "in_person"):
        ask = f"{L[fmt]} {ask}"
    lines.append(ask)
    return _joined(lines)


def fmt_booked(results: list, state: dict) -> str:
    """What the chat reads once it is on his calendar: when, how or where, and who was invited.
    His event link is his own (a guest cannot open it), so it is not here; a Meet link is."""
    lang = _lang(state)
    L, C = _B[lang], _CAL[lang]
    d = results[0].get("data") or {}
    when = _two_clocks(d, lang, _today(state), state.get("owner_tz"))
    when_text = " / ".join(when) if when else _dt(d.get("start"), lang, _today(state))
    if d.get("meet_link"):
        where = L["meet"]
    else:
        where = d.get("location") or (L["meet"] if d.get("format") == "call" else None)
    lines = [L["booked"], "", d.get("title") or C["event"], when_text]
    if where:
        lines.append(where)
    guests = d.get("attendees") or []
    if guests:
        lines += ["", L["invited"].format(who=", ".join(guests)) if d.get("notified", True)
                  else L["silent"]]
    if d.get("meet_link"):
        lines += ["", f"{L['meet_link']}: {d['meet_link']}"]
    return _joined(lines)


def fmt_dropped(results: list, state: dict) -> str:
    """Dropping says nothing of its own: whatever the model wrote with the drop is the message."""
    return state.get("reply_body") or ""


def calendar_shape(action: dict) -> dict:
    """A booking.book as the calendar's create, for the card and the busy look before it."""
    out = {"task": "calendar.create"}
    for k in ("title", "start", "end", "timezone", "attendees", "send_invites", "description"):
        if action.get(k) not in (None, ""):
            out[k] = action[k]
    if action.get("format") == "in_person":
        out["virtual"] = False
        if action.get("location"):
            out["location"] = action["location"]
    else:
        out["virtual"] = True
    return out


def compose_book(action: dict, state: dict) -> str | None:
    """His card for a booking he has to approve: the calendar's own create card, with the
    description under it, so he sees what the guests will read."""
    card = compose_create(calendar_shape(action), state)
    if not card or not action.get("description"):
        return card
    lines = card.split("\n")
    L = _B[_lang(state)]
    desc = [f"{L['description']}:", *[x for x in action["description"].splitlines() if x.strip()]]
    # The card ends with a blank line and its question; the description goes just above them.
    return "\n".join([*lines[:-2], "", *desc, *lines[-2:]])

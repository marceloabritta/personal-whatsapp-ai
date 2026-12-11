"""Calendar message composition — every user-facing calendar message, built in code.

Three families, all localized to the locked session language (pt / en / es):

  compose_*   the CONFIRMATION prompt before a write (create/update/delete)   → confirm policy
  fmt_*       the SUCCESS card after a write (create/update/delete)           → render policy
  fmt_list    the AGENDA for a read (list)                                     → render policy

The model composes none of these — it only emits the structured action; on the calendar domain
its `message` is null. Confirmations read from the action (create) or the cached found event
(update/delete, via state["seen_events"]); success cards + the agenda read from the handler's
`ActionResult.data`. Unsupported languages fall back to the model (see LANGS + the respond node)."""
from __future__ import annotations

from ..directory import _name_tokens
from ..tools.calendar import changes, guest_key, guest_set, is_date_only, resolve_virtual, span_days
from ..zones import zone_label, zone_of

import zlib
from datetime import date, datetime, timedelta

LANGS = {"pt", "en", "es"}

# The owner's relative name for an event's day, appended to the date on every card. A date and a
# weekday alone did not catch a booking made a day late: he approved "20/out - Terça" when he
# meant that same Monday. "Terça (amanhã)" says it in the words he was thinking in.
_RELATIVE = {
    "pt": {-1: "ontem", 0: "hoje", 1: "amanhã"},
    "en": {-1: "yesterday", 0: "today", 1: "tomorrow"},
    "es": {-1: "ayer", 0: "hoy", 1: "mañana"},
}

_MONTHS = {
    "pt": ["jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez"],
    "en": ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
    "es": ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"],
}
_WEEKDAYS = {
    # PT weekdays without the "-feira" suffix — shorter and cleaner ("segunda", not "segunda-feira").
    "pt": ["Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado", "Domingo"],
    "en": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
    "es": ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"],
}
_L = {
    "pt": {
        "confirm_create": "Confirmando", "confirm_update": "Confirmando alteração",
        "confirm_delete": "Confirmando cancelamento",
        "ask_create": "Posso agendar?", "ask_update": "Posso alterar?", "ask_delete": "Cancelar?",
        "created": "Agendado", "updated": "Alterado", "cancelled": "Cancelado",
        "video": "Chamada de vídeo", "participants": "Participantes", "event_link": "Link do evento",
        "guests_will": "Os convidados serão avisados.", "guests_did": "Os convidados foram avisados.",
        "empty": "Nada na agenda.", "all_day": "Dia inteiro", "untitled": "(sem título)",
        "event": "(evento)",
        "failed_transient": "Não consegui falar com o Google agora. Quer que eu tente de novo?",
        "u_title": "Novo título", "u_time": "Novo horário", "u_where": "Novo local",
        "days": "dias", "u_date": "Nova data", "u_all_day": "Passar para dia inteiro",
        "u_timed": "Passar para horário",
        "guests_silent": "Os convidados não serão avisados.",
        "guests_full": "Participantes (lista final)", "guests_dropped": "Removidos",
        "u_video_off": "Remover chamada de vídeo", "u_where_off": "Remover local",
        "u_guests_off": "Remover todos os convidados", "u_title_off": "Remover título",
        "busy": "{owner}, você já tem outro compromisso nesse horário.",
        "free_hours": "Nada na agenda entre {a} e {b} nesses dias.",
        "day_free": "Nada marcado.",
        "list_cut": "Mostrei só os primeiros {n} eventos; há mais depois destes.",
    },
    "en": {
        "confirm_create": "Confirming", "confirm_update": "Confirming this change",
        "confirm_delete": "Confirming this cancellation",
        "ask_create": "Shall I schedule it?", "ask_update": "Shall I change it?",
        "ask_delete": "Cancel this one?",
        "created": "Scheduled", "updated": "Updated", "cancelled": "Cancelled",
        "video": "Video call", "participants": "Guests", "event_link": "Event link",
        "guests_will": "The guests will be notified.", "guests_did": "The guests were notified.",
        "empty": "Nothing on your calendar.", "all_day": "All day", "untitled": "(no title)",
        "event": "(event)",
        "failed_transient": "I couldn't reach Google just now. Want me to try again?",
        "u_title": "New title", "u_time": "New time", "u_where": "New location",
        "days": "days", "u_date": "New date", "u_all_day": "Make it all-day",
        "u_timed": "Give it a time",
        "guests_silent": "The guests won't be notified.",
        "guests_full": "Guests (final list)", "guests_dropped": "Removed",
        "u_video_off": "Remove video call", "u_where_off": "Remove location",
        "u_guests_off": "Remove all guests", "u_title_off": "Remove title",
        "busy": "{owner}, there is another event conflicting with that time slot.",
        "free_hours": "Nothing on your calendar between {a} and {b} on those days.",
        "day_free": "Nothing booked.",
        "list_cut": "These are only the first {n} events; there are more after them.",
    },
    "es": {
        "confirm_create": "Confirmando", "confirm_update": "Confirmando el cambio",
        "confirm_delete": "Confirmando la cancelación",
        "ask_create": "¿Lo agendo?", "ask_update": "¿Lo cambio?", "ask_delete": "¿Lo cancelo?",
        "created": "Agendado", "updated": "Actualizado", "cancelled": "Cancelado",
        "video": "Videollamada", "participants": "Invitados", "event_link": "Enlace del evento",
        "guests_will": "Se avisará a los invitados.", "guests_did": "Se avisó a los invitados.",
        "empty": "Nada en la agenda.", "all_day": "Todo el día", "untitled": "(sin título)",
        "event": "(evento)",
        "failed_transient": "No pude conectar con Google ahora. ¿Lo intento de nuevo?",
        "u_title": "Nuevo título", "u_time": "Nueva hora", "u_where": "Nueva ubicación",
        "days": "días", "u_date": "Nueva fecha", "u_all_day": "Pasar a todo el día",
        "u_timed": "Poner hora",
        "guests_silent": "No se avisará a los invitados.",
        "guests_full": "Invitados (lista final)", "guests_dropped": "Quitados",
        "u_video_off": "Quitar videollamada", "u_where_off": "Quitar ubicación",
        "u_guests_off": "Quitar todos los invitados", "u_title_off": "Quitar título",
        "busy": "{owner}, ya tienes otro compromiso a esa hora.",
        "free_hours": "Nada en la agenda entre las {a} y las {b} esos días.",
        "day_free": "Nada agendado.",
        "list_cut": "Mostré solo los primeros {n} eventos; hay más después de estos.",
    },
}


def _chat_name(saved: str | None, said: str | None) -> str | None:
    """The name to print for a guest where other people read the card: `saved` is the name on
    the owner's card, `said` the name the chat itself has for that person.

    His saved name is his own: in a group, a card listed one of its people under the pet name
    he keeps her under. So the chat's name wins when the two are different names. When they
    start with the same first name the saved one is that person's fuller name, and it stays."""
    if not said:
        return saved
    if not saved:
        return said
    a, b = _name_tokens(saved), _name_tokens(said)
    return saved if a and b and a[0] == b[0] else said


def _guest_names(state: dict) -> dict:
    """{address: name} for this turn — the address book's contribution to a confirmation.

    The sources, merged: `seen_contacts`, written by the reason node from the injected block and
    merged across the loop; and the {name, email} pairs the confirm node stripped THIS turn and
    handed in on a patched state, so a person Lisa has only just learned about is still named on
    the very card that proposes the meeting with them.

    In a chat other people read, the chat's own name for a guest goes before a different saved
    one (`_chat_name`). The chat's name is the one they write under (`chat_name`, set by the
    calendar's block for the people of the chat) or the one sent with their address earlier in
    this loop (`remembered_names`): the card is often composed on a later pass than the one that
    sent it. In his chat with himself the saved names stay as they are."""
    out: dict = {}
    for email, info in (state.get("seen_contacts") or {}).items():
        name = _chat_name((info or {}).get("name"), (info or {}).get("chat_name"))
        if name:
            out[email.lower()] = name
    # Someone the contacts skill looked up for this booking.
    for person in (state.get("seen_people") or {}).values():
        for email in (person or {}).get("emails") or []:
            if person.get("name"):
                out.setdefault(email.lower(), person["name"])
    if not state.get("is_self_chat"):
        for email, name in (state.get("remembered_names") or {}).items():
            named = _chat_name(out.get(email.lower()), name)
            if named:
                out[email.lower()] = named
    for a in state.get("side_effects") or []:
        email = (a or {}).get("email")
        name = (a or {}).get("name")
        if email and name:
            out[email.lower()] = name
    return out


def _guest_line(email: str, names: dict) -> str:
    """'Ana Silva — ana@acme.com' when we know who that is, else the bare address."""
    name = names.get((email or "").lower())
    return f"{name} — {email}" if name else email


def _lang(state: dict) -> str:
    code = (state.get("session_lang") or state.get("lang") or "en")[:2].lower()
    return code if code in _L else "en"


def _today(state: dict) -> date | None:
    """The owner's date when the card is composed. The confirm and respond nodes put it on the
    state they hand the composers; without it the cards simply carry no relative day."""
    raw = state.get("owner_today")
    try:
        return date.fromisoformat(raw) if raw else None
    except (TypeError, ValueError):
        return None


def fmt_date(iso: str, lang: str, today: date | None = None) -> str:
    """'04/ago - Terça', and '04/ago - Terça (amanhã)' when `today` makes it yesterday, today or
    tomorrow. The event's own offset is the owner's, so its calendar day is his."""
    d = datetime.fromisoformat(iso)
    out = f"{d.day:02d}/{_MONTHS[lang][d.month - 1]} - {_WEEKDAYS[lang][d.weekday()]}"
    rel = _RELATIVE[lang].get((d.date() - today).days) if today else None
    return f"{out} ({rel})" if rel else out


def fmt_time(iso: str, lang: str) -> str:
    """Morning → 12-hour with AM ('09:00 AM'); afternoon/evening → 24-hour ('16:00')."""
    d = datetime.fromisoformat(iso)
    return d.strftime("%I:%M %p") if d.hour < 12 else d.strftime("%H:%M")


def _dt(iso: str, lang: str, today: date | None = None) -> str:
    return f"{fmt_date(iso, lang, today)}, {fmt_time(iso, lang)}"


def _home(state: dict) -> str | None:
    """The owner's time zone, by name. The confirm and respond nodes put it on the state they
    hand the composers, beside his date; without it a card shows one clock, as it always did."""
    return state.get("owner_tz") or None


def _two_clocks(ev: dict, lang: str, today: date | None, home_tz: str | None) -> list | None:
    """A timed event that is on another clock than the owner's, as two lines: the time where it
    was agreed, then the same moment on his own clock. None when there is one clock to show.

        02/dez - Quarta, 10:00 AM PT (Pacífico)
        15:00 BRT (Brasília)

    The other clock is the zone the event carries (`timezone`: what she named on a booking, what
    Google stores on an event read back). With no zone named, the offset written in "start" is
    still a clock: a start ending in -08:00 read "10:00 AM" on a card with nothing to say whose
    ten o'clock that was. Both lines are worked out from the one moment, so they cannot disagree
    with each other or with the event. His line repeats the date only when it is another day
    there."""
    home = zone_of(home_tz)
    if home is None:
        return None
    try:
        moment = datetime.fromisoformat(ev["start"])
    except (KeyError, TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        return None                 # no offset written: his own clock
    zone = zone_of(ev.get("timezone"))
    there = moment.astimezone(zone) if zone is not None else moment
    here = moment.astimezone(home)
    if there.utcoffset() == here.utcoffset():
        return None                 # the same clock, whatever it is called
    first = f"{_dt(there.isoformat(), lang, today)} {zone_label(ev.get('timezone'), there, lang)}"
    his = fmt_time(here.isoformat(), lang) if here.date() == there.date() \
        else _dt(here.isoformat(), lang, today)
    return [first, f"{his} {zone_label(home_tz, here, lang)}"]


def _when(ev: dict, lang: str, today: date | None = None, home_tz: str | None = None) -> list:
    """The date/time line(s) for any event, either kind — THE one renderer.

    Returns a list because an all-day event reads as two lines (the day, then "Dia inteiro")
    while a timed one reads as one, or as two when it is on another clock than the owner's
    (_two_clocks). Never route a date-only ISO through _dt: fmt_time would turn it into midnight
    and print "12:00 AM" on a whole-day event."""
    L = _L[lang]
    iso = ev.get("start")
    if not iso:
        return []
    all_day = ev.get("all_day", is_date_only(iso))
    if not all_day:
        return _two_clocks(ev, lang, today, home_tz) or [_dt(iso, lang, today)]
    iso = iso[:10]                      # coerce, exactly as the handler does
    last = (ev.get("end") or iso)[:10]
    try:
        n = span_days(iso, last)
        if n <= 1:
            return [fmt_date(iso, lang, today), L["all_day"]]
        return [f"{fmt_date(iso, lang, today)} \u2192 {fmt_date(last, lang, today)}",
                f"{L['all_day']} \u00b7 {n} {L['days']}"]
    except ValueError:
        # A date we cannot parse is a model typo, not a reason to drop the whole card —
        # show it raw so the owner can see what it is about to approve and correct it.
        return [iso, L["all_day"]]


def _guest_note(action: dict, L: dict) -> str:
    """Whether the guests are about to be emailed. `send_invites` is a query parameter, not an
    event field, so it never appears in the change-set — the owner would otherwise approve a
    write with no idea that eight invitations ride on it."""
    return L["guests_silent"] if action.get("send_invites") is False else L["guests_will"]


def _cap(line: str) -> str:
    # Capitalize the first character of a line when it's a letter (so a name-email "ana@x.com" →
    # "Ana@x.com"); lines starting with a digit or symbol (dates "05/ago", the "*bold*" header) are
    # left untouched.
    return line[0].upper() + line[1:] if line and line[0].islower() else line


def _joined(lines: list) -> str:
    # Keep intentional blank lines ("" separators between sections); drop only absent fields (None).
    # The formatters never append "" for a missing field — they skip it — so nothing collapses.
    return "\n".join(_cap(x) for x in lines if x is not None)


# --- confirmation prompts (before a write) ------------------------------------------------

def compose_create(action: dict, state: dict) -> str | None:
    lang = _lang(state); L = _L[lang]
    if not action.get("start"):
        return None
    lines = [f"{L['confirm_create']}:", "", action.get("title") or L["event"],
             *_when(action, lang, _today(state), _home(state))]
    # NOT `action.get("virtual")`: the video call is often the DEFAULT rather than something the
    # model asked for (a timed event with no place), and this card is the only place the owner
    # gets to see that before it happens. Same resolver the handler builds the body from.
    if resolve_virtual(action):
        lines.append(L["video"])
    elif action.get("location"):
        lines.append(action["location"])
    ask = L["ask_create"]
    if action.get("attendees"):
        names = _guest_names(state)
        lines.append(L["participants"])
        lines.extend(_guest_line(e, names) for e in action["attendees"])
        ask = f"{ask} {_guest_note(action, L)}"
    lines += ["", ask]
    return _joined(lines)


def compose_update(action: dict, state: dict) -> str | None:
    """Identify the event (its CURRENT title + time) and list WHAT is changing, so the owner can
    tell exactly what he's approving.

    The change-set is NOT recomputed here. It comes from tools.calendar.changes — the same
    function the body builder's presence rule is built on — because this file having its own
    idea of "what is changing" is precisely what broke: it tested truthiness, so `virtual: false`,
    `location: ""` and `attendees: []` all read as "not sent" and were silently left out. The
    worst of those still patched Google, so the owner approved an unnamed change that removed
    every guest from the meeting."""
    lang = _lang(state); L = _L[lang]
    ev = (state.get("seen_events") or {}).get(action.get("event_id")) or {}
    header = ev.get("title") or action.get("title")
    if not (header or ev.get("start")):
        return None  # nothing to identify the event by → let the model phrase it

    lines = [f"{L['confirm_update']}:", "", header or L["event"]]
    if ev.get("start"):
        lines.extend(_when(ev, lang, _today(state), _home(state)))

    described: list[str] = []
    chs = changes(action, ev)
    by = {c["field"]: c for c in chs}
    # start / end / all_day describe ONE thing — when the event happens. Emitted per field they
    # produced two contradictory "Novo horário" lines on any multi-day or converting update.
    if {"start", "end", "all_day"} & set(by):
        after = {
            "start": by["start"]["new"] if "start" in by else ev.get("start"),
            "end": by["end"]["new"] if "end" in by else ev.get("end"),
            "all_day": by["all_day"]["new"] if "all_day" in by else ev.get("all_day"),
            # A new start is on the clock she named for it (none named: his own). An event whose
            # start stays put keeps the clock it was booked on.
            "timezone": action.get("timezone") if "start" in by else ev.get("timezone"),
        }
        if "all_day" in by:
            described.append(L["u_all_day"] if after["all_day"] else L["u_timed"])
        when = _when(after, lang, _today(state), _home(state))
        if when:
            described.append(f"{(L['u_date'] if after['all_day'] else L['u_time'])}: {when[0]}")
            described.extend(when[1:])
    names = _guest_names(state)
    for ch in chs:
        if ch["field"] in ("start", "end", "all_day"):
            continue
        described.extend(_describe_change(ch, L, lang, names, _today(state)))

    if not described:
        # Nothing identifiable is changing. Saying "Posso alterar?" over an empty list asks the
        # owner to approve a blank; let the model explain instead.
        return None

    ask = L["ask_update"]
    if action.get("attendees") or ev.get("attendees"):
        ask = f"{ask} {_guest_note(action, L)}"
    lines += [""] + described + ["", ask]
    return _joined(lines)


def _describe_change(ch: dict, L: dict, lang: str, names: dict | None = None,
                     today: date | None = None) -> list[str]:
    """One change-set entry → the line(s) the owner reads. Removals get their own words."""
    f, kind, new = ch["field"], ch["kind"], ch["new"]
    if f == "virtual":
        return [L["video"] if new else L["u_video_off"]]
    if f == "title":
        return [L["u_title_off"]] if kind == "clear" else [f"{L['u_title']}: {new}"]
    if f == "location":
        return [L["u_where_off"]] if kind == "clear" else [f"{L['u_where']}: {new}"]
    if f in ("start", "end"):
        return [f"{L['u_time']}: {_dt(new, lang, today)}"]
    if f == "attendees":
        if kind == "clear":
            return [L["u_guests_off"]]
        # Google's patch REPLACES the attendee array, so this list is the final roster, not an
        # addition. Naming it "Participantes" read as "these are being added" — and anyone the
        # model left out was silently uninvited AND mailed a cancellation.
        out = [L["guests_full"], *(_guest_line(e, names or {}) for e in new)]
        kept = guest_set(new)
        dropped = sorted({e for e in ch.get("old") or [] if guest_key(e) not in kept})
        if dropped:
            out.append(f"{L['guests_dropped']}: {', '.join(dropped)}")
        return out
    return []


def compose_delete(action: dict, state: dict) -> str | None:
    lang = _lang(state); L = _L[lang]
    ev = (state.get("seen_events") or {}).get(action.get("event_id")) or {}
    if not ev:  # need the event's details to confirm a cancellation
        return None
    lines = [f"{L['confirm_delete']}:", "", ev.get("title") or L["event"]]
    if ev.get("start"):
        lines.extend(_when(ev, lang, _today(state), _home(state)))
    if ev.get("attendees"):
        names = _guest_names(state)
        lines.append(L["participants"])
        lines.extend(_guest_line(e, names) for e in ev["attendees"])
    ask = L["ask_delete"] + (f" {_guest_note(action, L)}" if ev.get("attendees") else "")
    lines += ["", ask]
    return _joined(lines)


# --- success cards (after a write) --------------------------------------------------------

# What she says once a booking has gone through: that it is booked, whether the guests were
# invited, and the link. Nothing else. The card used to repeat the title, the date and the guests,
# all of which were on the confirmation he had just said yes to. Each entry is one way of saying
# it: (no guests, guests invited, guests added without an invite). The three words of one entry
# are said together, so the wording always matches.
_BOOKED = {
    "pt": [
        ("Agendado.", "Agendado. Já mandei os convites para os convidados.",
         "Agendado. Os convidados não receberam convite."),
        ("Pronto, está agendado.", "Pronto, está agendado. Os convidados já receberam o convite.",
         "Pronto, está agendado. Não mandei convite aos convidados."),
        ("Feito, já está na agenda.", "Feito, já está na agenda. Enviei os convites aos convidados.",
         "Feito, já está na agenda. Os convidados não foram avisados."),
    ],
    "en": [
        ("Booked.", "Booked. I've sent invites out to the guests.",
         "Booked. The guests didn't get an invite."),
        ("Done, it's booked.", "Done, it's booked. The guests have their invites.",
         "Done, it's booked. I didn't send the guests an invite."),
        ("All set, it's on the calendar.",
         "All set, it's on the calendar. Invites are out to the guests.",
         "All set, it's on the calendar. The guests weren't notified."),
    ],
    "es": [
        ("Agendado.", "Agendado. Ya les envié las invitaciones a los invitados.",
         "Agendado. Los invitados no recibieron invitación."),
        ("Listo, quedó agendado.", "Listo, quedó agendado. Los invitados ya tienen su invitación.",
         "Listo, quedó agendado. No les envié invitación a los invitados."),
        ("Hecho, ya está en la agenda.",
         "Hecho, ya está en la agenda. Envié las invitaciones a los invitados.",
         "Hecho, ya está en la agenda. No se avisó a los invitados."),
    ],
}


def _pick(options: list, key: str | None):
    """One of the ways of saying it, chosen by the event, so the wording varies from booking to
    booking but a given booking always reads the same (a replay, a test, the log)."""
    return options[zlib.crc32((key or "").encode()) % len(options)]


# The same for a change: that it is changed, whether the guests were told, and the link. The
# changes themselves were listed on the confirmation just above, and so were the title and date.
_CHANGED = {
    "pt": [
        ("Alterado.", "Alterado. Os convidados foram avisados.",
         "Alterado. Os convidados não foram avisados."),
        ("Pronto, está alterado.", "Pronto, está alterado. Já avisei os convidados.",
         "Pronto, está alterado. Não avisei os convidados."),
        ("Feito, já mudei na agenda.",
         "Feito, já mudei na agenda. Os convidados receberam a atualização.",
         "Feito, já mudei na agenda. Os convidados não foram avisados."),
    ],
    "en": [
        ("Updated.", "Updated. The guests have been told about the change.",
         "Updated. The guests weren't notified."),
        ("Done, it's changed.", "Done, it's changed. I've let the guests know.",
         "Done, it's changed. I didn't notify the guests."),
        ("All set, the event is updated.",
         "All set, the event is updated. The guests got the update.",
         "All set, the event is updated. The guests weren't told."),
    ],
    "es": [
        ("Actualizado.", "Actualizado. Se avisó a los invitados.",
         "Actualizado. No se avisó a los invitados."),
        ("Listo, quedó cambiado.", "Listo, quedó cambiado. Ya les avisé a los invitados.",
         "Listo, quedó cambiado. No les avisé a los invitados."),
        ("Hecho, ya lo cambié en la agenda.",
         "Hecho, ya lo cambié en la agenda. Los invitados recibieron la actualización.",
         "Hecho, ya lo cambié en la agenda. No se avisó a los invitados."),
    ],
}


def _done_card(table: dict, results: list, state: dict) -> str:
    lang = _lang(state); L = _L[lang]
    d = (results[0].get("data") or {})
    bare, told, silent = _pick(table[lang], d.get("event_id") or d.get("html_link"))
    if not d.get("attendees"):
        lines = [bare]
    else:
        lines = [told if d.get("notified") else silent]
    if d.get("html_link"):
        lines += ["", f"{L['event_link']}: {d['html_link']}"]
    return _joined(lines)


def fmt_create(results: list, state: dict) -> str:
    return _done_card(_BOOKED, results, state)


def fmt_update(results: list, state: dict) -> str:
    return _done_card(_CHANGED, results, state)


# The same for a cancellation: that it is cancelled and, when the event had guests, whether they
# were emailed, in a paragraph of its own. The card used to say "Cancelado:", the title and the
# date, all of which were on the confirmation he had just said yes to. Each entry: (opening,
# guests emailed, guests not told). There is no link: the event is gone.
_CANCELLED = {
    "pt": [
        ("OK, cancelado.", "Já avisei os convidados por email.",
         "Os convidados não foram avisados."),
        ("Pronto, cancelei.", "Os convidados receberam o aviso por email.",
         "Não avisei os convidados."),
        ("Feito, tirei da agenda.", "Mandei um email avisando os convidados.",
         "Os convidados não receberam aviso."),
    ],
    "en": [
        ("OK, cancelled.", "I've let the guests know by email.",
         "The guests weren't notified."),
        ("Done, it's cancelled.", "The guests got an email about it.",
         "I didn't notify the guests."),
        ("All set, it's off the calendar.", "I emailed the guests to let them know.",
         "The guests weren't told."),
    ],
    "es": [
        ("OK, cancelado.", "Ya les avisé a los invitados por correo.",
         "No se avisó a los invitados."),
        ("Listo, lo cancelé.", "Los invitados recibieron el aviso por correo.",
         "No les avisé a los invitados."),
        ("Hecho, lo saqué de la agenda.", "Les mandé un correo a los invitados para avisarles.",
         "Los invitados no recibieron aviso."),
    ],
}


def fmt_delete(results: list, state: dict) -> str:
    d = (results[0].get("data") or {})
    opening, told, silent = _pick(_CANCELLED[_lang(state)], d.get("event_id"))
    if not d.get("had_attendees"):
        return opening
    return _joined([opening, "", told if d.get("notified", True) else silent])


# --- he is not free then ------------------------------------------------------------------

def busy_line(owner: str, lang: str | None) -> str:
    """That he is not free at that time, and nothing else. What goes out when the model, asked
    to say it, says nothing: the least a person who asked for a booking must hear back."""
    code = (lang or "en")[:2].lower()
    return _L[code if code in _L else "en"]["busy"].format(owner=owner)


# --- the agenda (a read) ------------------------------------------------------------------

def fmt_failure(results: list, state: dict) -> str:
    """What we say when the tool call failed.

    Success has always been composed in code; failure was the one case left to the model, and
    the model's calendar guidance tells it to keep `message` null and re-emit the action — so a
    failed write came back as the SAME confirmation question, with no hint anything had gone
    wrong. This is the missing half: short, honest, in the session language."""
    lang = _lang(state)
    return _L[lang]["failed_transient"]


def _asked_days(data: dict) -> list:
    """The days of the window he asked about, as ISO dates, when he asked about specific days:
    a start and an end, at most a week of them. [] for anything else.

    The agenda printed only the days that had something on them. Asked "e quinta e sexta?" with
    a free Friday, it showed Thursday alone, and he could not tell a free day from one she had
    not read. Not for a list that was cut (the days past the cut are unread, not free), nor for
    an hour range, where a day with nothing in those hours is not a day with nothing booked."""
    window = data.get("window") or {}
    if data.get("cut") or data.get("hours"):
        return []
    try:
        first = datetime.fromisoformat(window["time_min"])
        last = datetime.fromisoformat(window["time_max"])
        if last <= first:
            return []
    except (KeyError, TypeError, ValueError):
        return []
    # The end is exclusive: a window that ends at midnight does not reach into that day.
    n = ((last - timedelta(microseconds=1)).date() - first.date()).days + 1
    if not 1 <= n <= 7:
        return []
    return [(first.date() + timedelta(days=i)).isoformat() for i in range(n)]


def fmt_list(results: list, state: dict) -> str:
    lang = _lang(state); L = _L[lang]
    data = results[0].get("data") or {}
    items = data.get("items") or []
    if not items:
        # He asked about certain hours: "nothing on your calendar" would say the days are empty.
        hours = data.get("hours")
        return L["free_hours"].format(a=hours[0], b=hours[1]) if hours else L["empty"]
    order: list[str] = []
    by_day: dict[str, list] = {}
    for e in sorted(items, key=lambda e: e.get("start") or ""):
        iso = e.get("start")
        if not iso:
            continue
        day = iso[:10]
        if day not in by_day:
            by_day[day] = []
            order.append(iso)
        if e.get("all_day", "T" not in iso):
            n = e.get("days") or 1
            t = L["all_day"] if n <= 1 else f"{L['all_day']} \u00b7 {n} {L['days']}"
        else:
            t = fmt_time(iso, lang)
        by_day[day].append(f"{t} - {e.get('title') or L['untitled']}")
    # The day header is bold (WhatsApp *…* — it has no underline) so each day stands out.
    for day in _asked_days(data):
        if day not in by_day:
            by_day[day] = [L["day_free"]]
            order.append(day)
    # By day: an asked day with nothing on it goes where it falls. Days with events were already
    # in this order.
    order.sort(key=lambda iso: iso[:10])
    today = _today(state)
    out = "\n\n".join(f"*{fmt_date(iso, lang, today)}*\n" + "\n".join(by_day[iso[:10]])
                      for iso in order)
    if data.get("cut"):
        # The read stopped before the end of what he asked for. Unsaid, the days after the last
        # one shown read as empty.
        out += "\n\n" + L["list_cut"].format(n=len(items))
    return out

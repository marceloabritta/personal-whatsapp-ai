"""Setup's programmatic prose — the confirmations it asks and the results it reports.

Every sentence here is built in CODE, which is the point: the words the owner approves and the
row that gets written come from the same place, so they cannot disagree. The model chooses a
verb; it never writes a confirmation and never reports a change.

Only two languages render programmatically (en/pt), matching the calendar formatter; anything
else falls back to the model (see nodes/respond.py)."""
from __future__ import annotations

import unicodedata

from ..presets import BOOKING_NOTES, MEETING_MINUTES, NOTIFY_GUESTS, VIDEO_CALL
from ..presets import fold as fold_name
from ..roster import (
    ALL_CONTACTS, ALL_GROUPS, BOTH, DIRECTION_CHOICES, EXCEPTIONS, INBOUND, NEVER, NEVER_INBOUND,
    NEVER_OUTBOUND, OUTBOUND, SCOPE_KIND, is_exception, overlaps, scope_for_kind, sections,
)

LANGS = ("en", "pt")

# The direction labels. Fixed words, never translated: they are labels, so the list column reads
# the same every time. "both" is the one value whose label differs from its stored key.
LABEL = {INBOUND: "inbound", OUTBOUND: "outbound", BOTH: "in & out",
         NEVER: "never", NEVER_INBOUND: "never inbound", NEVER_OUTBOUND: "never outbound"}


def label_of(direction: str | None) -> str:
    return LABEL.get(direction or "", direction or "?")


# Blanket rules read as plain English rows, not as keys.
SCOPE_LABEL = {
    "en": {ALL_CONTACTS: "All contacts", ALL_GROUPS: "All groups"},
    "pt": {ALL_CONTACTS: "Todos os contatos", ALL_GROUPS: "Todos os grupos"},
}


def scope_label(key: str, lang: str = "en") -> str:
    table = SCOPE_LABEL["pt" if (lang or "en").startswith("pt") else "en"]
    return table.get(key, key)


def row_label(rule: dict, lang: str = "en") -> str:
    """What a row is called in the list and in a confirmation."""
    if rule.get("kind") == SCOPE_KIND:
        return scope_label(rule["chat_key"], lang)
    return rule.get("label") or rule.get("chat_key") or "?"


def _blanket_name(kind: str | None, lang: str) -> str:
    """The blanket rule a chat of this kind sits under, by name."""
    return scope_label(scope_for_kind(kind or "contact"), lang)


def exception_gloss(direction: str, kind: str | None, lang: str = "en") -> str:
    """What an exception means, in one sentence — said on every card that creates one, because
    "never" on its own does not say that it outranks the blanket rule."""
    pt = (lang or "en").startswith("pt")
    group = kind == "group"
    blanket = _blanket_name(kind, "pt" if pt else "en")
    if pt:
        what = {NEVER: "nenhum áudio dessa conversa",
                NEVER_INBOUND: ("os áudios que os outros enviam ali" if group
                                else "os áudios que a pessoa envia"),
                NEVER_OUTBOUND: "os áudios que você envia ali"}[direction]
        return f"Não transcrevo automaticamente {what}, mesmo com *{blanket}* ligado."
    what = {NEVER: "any audio in this chat",
            NEVER_INBOUND: ("the audio other people send there" if group
                            else "the audio the other person sends"),
            NEVER_OUTBOUND: "the audio you send there"}[direction]
    return f"I won't auto-transcribe {what}, even with *{blanket}* on."


def blanket_note(data: dict, lang: str = "en") -> str:
    """One sentence for the receipt when a chat's setting changes nothing TODAY, because of the
    blanket rule for its kind. Empty when the setting bites, and when the result does not say
    what the blanket rule is.

    Two ways to change nothing. An exception with nothing to be left out of: the blanket rule is
    off, or covers only the other direction. And the trap the other way round — a chat set to
    "outbound" under "all contacts: in & out", meant as "only mine with her": the two add up, so
    her audio is transcribed exactly as before. He approved a card that could not have known
    that, so the receipt says it and names the setting that does what he meant."""
    direction = data.get("to") or data.get("direction")
    if "scope_direction" not in data or data.get("kind") == SCOPE_KIND:
        return ""
    blanket = data.get("scope_direction")
    pt = (lang or "en").startswith("pt")
    name = scope_label(data.get("scope_key") or scope_for_kind(data.get("kind") or "contact"),
                       "pt" if pt else "en")
    if not is_exception(direction):
        if blanket != BOTH and blanket != direction:
            return ""  # the chat's own rule adds a side the blanket rule lacks (or there is none)
        return (f"*{name}* já está em {label_of(blanket)}, então isso não muda nada. Para deixar "
                f'um lado de fora nessa conversa: "never inbound" ou "never outbound".' if pt else
                f"*{name}* is already {label_of(blanket)}, so this changes nothing. To leave a "
                f'side out for this chat: "never inbound" or "never outbound".')
    if overlaps(EXCEPTIONS[direction], blanket):
        return ""
    if not blanket:
        return (f"*{name}* está desligado, então nada muda até você ligar." if pt else
                f"*{name}* is off, so nothing changes until you turn it on.")
    return (f"*{name}* está só em {label_of(blanket)}, então nada muda por enquanto." if pt else
            f"*{name}* is {label_of(blanket)} only, so nothing changes for now.")


def _lang(state: dict) -> str:
    return (state.get("session_lang") or state.get("lang") or "en")[:2].lower()


def _name(view: dict | None, key: str) -> str:
    return (view or {}).get("label") or key


def _view(state: dict, key: str) -> dict:
    return (state.get("seen_chats") or {}).get(key) or {}


def fold(text: str) -> str:
    """Casefold + strip accents, for comparing a label the model echoed back against the one it
    was given ("Família Silva" vs "familia silva")."""
    text = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in text if not unicodedata.combining(c)).casefold().strip()


def resolve_target(action: dict, state: dict) -> tuple[str, str | None]:
    """(chat_key, ambiguous_label) — which chat this action targets.

    Three ways in, in priority order, and NONE of them require the model to carry an opaque id:
      1. `ordinal`   — the number printed on the last list or resolve;
      2. `chat_key`  — a key already surfaced this loop (a parsed card, a resolved group);
      3. a LABEL where a key was expected — resolved against the chats surfaced this loop.

    (3) exists because asking a model to copy "5511900000600-1363000001" across turns is the one
    place this design still did that, and it sent the group's NAME instead. The name is
    resolvable, so it is resolved — but only when it matches exactly one surfaced chat. Two
    chats with the same name come back as ambiguous rather than a coin toss.

    Used by BOTH the execute gate and the confirmation composer, so the chat named in the
    question is always the chat that gets written."""
    ordinal = (action or {}).get("ordinal")
    if ordinal is not None:
        return (state.get("listed_chats") or {}).get(str(ordinal)) or "", None

    seen_keys = state.get("seen_chat_keys") or []
    seen_chats = state.get("seen_chats") or {}

    key = ((action or {}).get("chat_key") or "").strip()
    if key and key in seen_keys:
        return key, None

    # Fall back to the NAME — from chat_key when a label was put there, or from the `label`
    # field, which the model often fills correctly even when it fumbles the key.
    for candidate in (key, ((action or {}).get("label") or "").strip()):
        wanted = fold(candidate)
        if not wanted:
            continue
        hits = [k for k, v in seen_chats.items()
                if fold((v or {}).get("label") or "") == wanted]
        if len(hits) == 1:
            return hits[0], None
        if len(hits) > 1:
            return "", candidate

    return key, None  # nothing resolved; the gate reports it


def target_key(action: dict, state: dict) -> str:
    """The chat this action targets, resolved the same way the execute gate will.

    The gate runs at EXECUTE, after the confirmation is composed — so without resolving here too,
    the question would be written before the number had been resolved and would name no one."""
    key, _ = resolve_target(action, state)
    return key


# --- confirmations (composed by the confirm node, before anything is written) ---------------

def compose_enroll(action: dict, state: dict) -> str:
    key = target_key(action, state)
    lang = _lang(state)
    if key in (ALL_CONTACTS, ALL_GROUPS):
        name = scope_label(key, lang)
        d = label_of(action.get("direction"))
        if lang == "pt":
            return (f"Confirmar — *{name}*: transcrever *{d}* em todas essas conversas, "
                    f"inclusive as que não estão na lista. Aplico?")
        return (f"Confirm — *{name}*: auto-transcribe *{d}* across all of them, including chats "
                f"not on the list. Apply it?")
    view = _view(state, key)
    name = action.get("label") or _name(view, key)
    kind = view.get("kind") or "contact"
    d = label_of(action.get("direction"))
    existing = (state.get("seen_chats") or {}).get(key, {}).get("direction")
    tail = " (group)" if kind == "group" else ""
    if is_exception(action.get("direction")):
        gloss = exception_gloss(action["direction"], kind, lang)
        if lang == "pt":
            if existing:
                return (f"Confirmar — *{name}*{tail}: mudar {label_of(existing)} → *{d}*?\n"
                        f"{gloss}")
            return f"Confirmar — *{name}*{tail}: exceção, *{d}*.\n{gloss} Salvo?"
        if existing:
            return f"Confirm — *{name}*{tail}: change {label_of(existing)} → *{d}*?\n{gloss}"
        return f"Confirm — *{name}*{tail}: an exception, *{d}*.\n{gloss} Save it?"
    if _lang(state) == "pt":
        if existing:
            return f"Confirmar — *{name}*{tail}: mudar {label_of(existing)} → *{d}*?"
        return f"Confirmar — *{name}*{tail}: transcrever automaticamente os áudios *{d}*. Registro?"
    if existing:
        return f"Confirm — *{name}*{tail}: change {label_of(existing)} → *{d}*?"
    return f"Confirm — *{name}*{tail}: auto-transcribe *{d}* audio. Register it?"


def compose_update(action: dict, state: dict) -> str:
    key = target_key(action, state)
    view = _view(state, key)
    name = _name(view, key)
    n = _ordinal_of(state, key, action)
    head = f"{n}. {name}" if n else name
    kind = view.get("kind") or "contact"
    tail = " (group)" if kind == "group" else ""
    before = label_of(view.get("direction")) if view.get("direction") else None
    d = label_of(action.get("direction"))
    # Turning a listed chat into an exception says what that means, on the card he approves.
    gloss = ("\n" + exception_gloss(action["direction"], kind, _lang(state))
             if is_exception(action.get("direction")) else "")
    if _lang(state) == "pt":
        return (f"Confirmar — *{head}*{tail}: mudar {before} → *{d}*?{gloss}" if before
                else f"Confirmar — *{head}*{tail}: mudar para *{d}*?{gloss}")
    return (f"Confirm — *{head}*{tail}: change {before} → *{d}*?{gloss}" if before
            else f"Confirm — *{head}*{tail}: change to *{d}*?{gloss}")


def compose_remove(action: dict, state: dict) -> str:
    key = target_key(action, state)
    if key in (ALL_CONTACTS, ALL_GROUPS):
        name = scope_label(key, _lang(state))
        return (f"Limpar *{name}*? Só as conversas listadas continuam."
                if _lang(state) == "pt" else
                f"Clear *{name}*? Only the chats on the list keep being transcribed.")
    view = _view(state, key)
    name = _name(view, key)
    n = _ordinal_of(state, key, action)
    head = f"{n}. {name}" if n else name
    tail = " (group)" if (view.get("kind") == "group") else ""
    if is_exception(view.get("direction")):
        # The opposite of removing an enrolled chat: this one STARTS being transcribed again.
        blanket = _blanket_name(view.get("kind"), _lang(state))
        if _lang(state) == "pt":
            return (f"Remover a exceção de *{head}*{tail}? Volta a seguir *{blanket}*.")
        return f"Remove the exception for *{head}*{tail}? It goes back to following *{blanket}*."
    if _lang(state) == "pt":
        return (f"Remover *{head}*{tail}? Para de ser transcrito e sai da lista.")
    return f"Remove *{head}*{tail}? It stops being transcribed and drops off the list."


def _ordinal_of(state: dict, key: str, action: dict | None = None) -> str:
    """The number to echo back. What the owner typed when he used one; otherwise the number this
    chat carried on the last list."""
    if action is not None and action.get("ordinal") is not None:
        return str(action["ordinal"])
    return _ordinal_lookup(state, key)


def _ordinal_lookup(state: dict, key: str) -> str:
    """The number this chat was printed against in the last list, so the confirmation can echo
    it back — the cheapest way to catch a stale or misremembered number."""
    for n, k in (state.get("listed_chats") or {}).items():
        if k == key:
            return str(n)
    return ""


# --- result rendering -----------------------------------------------------------------------

def fmt_list(results: list, state: dict) -> str:
    """What is configured: the transcription list, then the meeting presets when the result
    carries them — or the presets alone, when that is what was asked for."""
    data = (results[0].get("data") or {}) if results else {}
    pt = _lang(state) == "pt"
    if data.get("item") == "meetings":
        return fmt_presets(data.get("presets") or {}, pt)
    text = _fmt_transcription(data, state)
    if data.get("presets"):
        text = f"{text}\n\n{fmt_presets(data['presets'], pt)}"
    return text


def _fmt_transcription(data: dict, state: dict) -> str:
    """The transcription list.

    The blanket rules sit ABOVE the list as two plain lines, each shown only when it is set,
    because they are not chats and numbering them would push the chats off 1. The chats are then
    numbered in one sequence across Contacts, Groups and Exceptions, so any row can be edited or
    removed by its number; a blanket rule is edited by name ("all contacts inbound"), which is
    already the shortest way to say it.

    Exceptions get a section of their own, last: they are the chats NOT transcribed, and mixed
    into Contacts they would read as one more enrolled chat with an odd direction."""
    scopes = data.get("scopes") or []
    contacts = data.get("contacts") or []
    groups = data.get("groups") or []
    exceptions = data.get("exceptions") or []
    pt = _lang(state) == "pt"
    lang = "pt" if pt else "en"
    if not scopes and not contacts and not groups and not exceptions:
        return ("Transcrição — nada configurado ainda.\n\n"
                "Para adicionar um contato, me encaminhe o cartão dele. "
                "Para um grupo, é só dizer o nome.\n"
                'Ou ligue para todos de uma vez: "todos os contatos, outbound".' if pt else
                "Transcription — nothing configured yet.\n\n"
                "To add a contact, forward me their contact card. "
                "To add a group, just tell me its name.\n"
                'Or set them all at once: "all contacts, outbound".')

    lines = ["*Transcrição*" if pt else "*Transcription*"]

    # The blanket rules, one line each, only when set.
    if scopes:
        lines.append("")
        for rule in scopes:
            lines.append(f"{scope_label(rule['chat_key'], lang)} - {label_of(rule.get('direction'))}")

    def name_of(r: dict) -> str:
        # The Exceptions section holds both kinds, so a group says that it is one there.
        mark = (" (grupo)" if pt else " (group)") \
            if is_exception(r.get("direction")) and r.get("kind") == "group" else ""
        return row_label(r, lang) + mark

    width = max((len(name_of(r)) for r in contacts + groups + exceptions), default=0)
    for title, bucket in ((("Contatos" if pt else "Contacts"), contacts),
                          (("Grupos" if pt else "Groups"), groups),
                          (("Exceções" if pt else "Exceptions"), exceptions)):
        if not bucket:
            continue  # an empty section is omitted, not printed empty
        lines.append("")
        lines.append(f"*{title}*")
        for r in bucket:
            lines.append(f"{r['n']:>2}. {name_of(r).ljust(width)}   "
                         f"{label_of(r.get('direction'))}")

    lines.append("")
    lines.append('Diga "edita 1 pra in & out", "remove 2", ou "todos os contatos inbound".' if pt
                 else 'Say "edit 1 to in & out", "remove 2", or "all contacts inbound".')
    if scopes:
        # Only worth saying once there is a blanket rule to be left out of.
        lines.append('Para deixar uma conversa de fora: encaminhe o cartão e diga "exceção", '
                     'ou "edita 1 pra never".' if pt else
                     'To leave a chat out: forward its card and say "exception", '
                     'or "edit 1 to never".')
    return "\n".join(lines)


def fmt_help(results: list, state: dict) -> str:
    """The whole how-to, in ONE message.

    Written in code rather than left to the model, because "how do I add something" has exactly
    one correct answer and it should not be re-improvised — half of it, differently worded, on
    each attempt. Covers all three ways in, because the blanket rules are invisible otherwise:
    nothing about the chat list hints that "all contacts" is a thing you can say."""
    pt = _lang(state) == "pt"
    if pt:
        return "\n".join([
            "Como adicionar:", "",
            "*Um contato*",
            "Me encaminhe o cartão de contato dele. Eu leio o número do cartão.", "",
            "*Um grupo*",
            'Me diga o nome — por exemplo "grupo Família Silva".',
            "Se houver mais de um parecido, eu listo numerado e você escolhe o número.", "",
            "*Todos de uma vez*",
            'Diga "todos os contatos" ou "todos os grupos" com a direção —',
            'por exemplo "todos os contatos outbound".',
            "Vale para toda conversa daquele tipo, somando com o que você já configurou",
            "para uma conversa específica.", "",
            "*Exceções*",
            'Com "todos os contatos" ou "todos os grupos" ligado, dá para deixar uma conversa',
            'de fora: encaminhe o cartão (ou diga o nome do grupo) e diga "exceção".',
            'Ela fica em *never* — ou "never inbound" / "never outbound" para um lado só.',
            'Para uma conversa que já está na lista: "edita 3 pra never".', "",
            "*A direção é sempre uma destas:*",
            direction_choices("pt"), "",
            'Para mudar ou remover depois, diga "lista" e use o número da linha.',
        ])
    return "\n".join([
        "How to add:", "",
        "*A contact*",
        "Forward me their contact card. I read the number straight off the card.", "",
        "*A group*",
        'Just tell me the name — e.g. "group Família Silva".',
        "If more than one matches, I list them numbered and you pick the number.", "",
        "*Everyone at once*",
        'Say "all contacts" or "all groups" with a direction —',
        'e.g. "all contacts outbound".',
        "That covers every chat of that kind, on top of anything you set for an",
        "individual chat.", "",
        "*Exceptions*",
        'With "all contacts" or "all groups" on, you can leave a chat out: forward its',
        'card (or name the group) and say "exception".',
        'It is set to *never* — or "never inbound" / "never outbound" for one side only.',
        'For a chat already on the list: "edit 3 to never".', "",
        "*Direction is always one of:*",
        direction_choices("en"), "",
        'To change or remove later, say "list" and use the number on the row.',
    ])


def fmt_menu(results: list, state: dict) -> str:
    """The menu. Every word localised — an English "Setup." bolted onto a Portuguese sentence is
    what made the opening message change language halfway through."""
    data = (results[0].get("data") or {}) if results else {}
    items = data.get("items") or []
    pt = _lang(state) == "pt"
    if len(items) > 1:
        head = ("Configuração. O que dá para ajustar — diga o número:" if pt
                else "Setup. What you can configure — say the number:")
    else:
        head = ("Configuração. Um item disponível hoje:" if pt
                else "Setup. One thing is configurable today:")
    lines = [head, ""]
    for i, item in enumerate(items, 1):
        lines.append(f"{i}. *{item['title']}* — {item['summary']}")
    return "\n".join(lines)


def direction_choices(lang: str = "en") -> str:
    """The three directions as a numbered list, always in the same order, so a reply of "1" is
    unambiguous. The direction WORDS never translate — they are labels (see LABEL)."""
    pt = (lang or "en").lower().startswith("pt")
    gloss = {
        INBOUND: "áudio que a outra pessoa envia" if pt else "audio the other person sends",
        OUTBOUND: "áudio que você envia" if pt else "audio you send",
        BOTH: "os dois" if pt else "both",
    }
    return "\n".join(f"{n}. *{label_of(d)}* — {gloss[d]}" for n, d in DIRECTION_CHOICES)


def fmt_enroll(results: list, state: dict) -> str:
    data = (results[0].get("data") or {}) if results else {}
    name = row_label(data, _lang(state)) if data.get("chat_key") else "?"
    d = label_of(data.get("direction"))
    pt = _lang(state) == "pt"
    note = blanket_note(data, _lang(state))
    return (f"Pronto. {name} → {d}." if pt else f"Done. {name} → {d}.") + (f" {note}" if note else "")


def fmt_update(results: list, state: dict) -> str:
    data = (results[0].get("data") or {}) if results else {}
    name = row_label(data, _lang(state)) if data.get("chat_key") else "?"
    d = label_of(data.get("to") or data.get("direction"))
    pt = _lang(state) == "pt"
    note = blanket_note(data, _lang(state))
    return (f"Pronto. {name} → {d}." if pt else f"Done. {name} → {d}.") + (f" {note}" if note else "")


def fmt_remove(results: list, state: dict) -> str:
    """A delete reports what went, then re-lists — the receipt, and the new numbering."""
    data = (results[0].get("data") or {}) if results else {}
    name = row_label(data, _lang(state)) if data.get("chat_key") else "?"
    pt = _lang(state) == "pt"
    if is_exception(data.get("direction")) and data.get("kind") != SCOPE_KIND:
        head = (f"Removido. {name} não é mais exceção." if pt else
                f"Removed. {name} is no longer an exception.")
    else:
        head = (f"Removido. {name} saiu da lista." if pt else
                f"Removed. {name} is off the list.")
    remaining = data.get("remaining") or []
    scopes = data.get("scopes") or []
    if not remaining and not scopes:
        return head
    # Numbered exactly as `setup.list` numbers them — same buckets, same order.
    buckets, n = ([], [], []), 0
    for bucket, out in zip(sections(remaining), buckets):
        for rule in bucket:
            n += 1
            out.append({**rule, "n": n})
    relist = fmt_list([{"data": {"scopes": scopes, "contacts": buckets[0],
                                 "groups": buckets[1], "exceptions": buckets[2]}}], state)
    return f"{head}\n\n{relist}"


# --- meeting presets ------------------------------------------------------------------------
#
# Places are listed by name and never numbered: the numbers on the list belong to the chats, so
# a numbered place would make "remove 2" mean two different things on one screen.

_PRESET_LABEL = {
    "en": {MEETING_MINUTES: "Standard length", VIDEO_CALL: "Video call",
           NOTIFY_GUESTS: "Guest emails"},
    "pt": {MEETING_MINUTES: "Duração padrão", VIDEO_CALL: "Chamada de vídeo",
           NOTIFY_GUESTS: "E-mail aos convidados"},
}
# On/off in each language. Portuguese agrees with the noun: a chamada is "ligada", an e-mail
# "ligado".
_ON_OFF = {
    "en": {VIDEO_CALL: ("on", "off"), NOTIFY_GUESTS: ("on", "off")},
    "pt": {VIDEO_CALL: ("ligada", "desligada"), NOTIFY_GUESTS: ("ligado", "desligado")},
}
_GLOSS = {
    "en": {(VIDEO_CALL, True): "a meeting with no place gets a Google Meet",
           (VIDEO_CALL, False): "a Meet only when you ask for one",
           (NOTIFY_GUESTS, True): "guests get the invite by email",
           (NOTIFY_GUESTS, False): "guests are added without an email"},
    "pt": {(VIDEO_CALL, True): "reunião sem local ganha um Google Meet",
           (VIDEO_CALL, False): "Meet só quando você pedir",
           (NOTIFY_GUESTS, True): "os convidados recebem o convite por e-mail",
           (NOTIFY_GUESTS, False): "os convidados entram sem e-mail"},
}


def preset_value(key: str, value, pt: bool) -> str:
    """One preset's value in words: "30 min", "on", "desligada"."""
    lang = "pt" if pt else "en"
    if key == MEETING_MINUTES:
        return f"{value} min"
    on, off = _ON_OFF[lang][key]
    return on if value else off


def _place_named(snap: dict, name: str) -> dict | None:
    wanted = fold_name(name)  # the store's own folding, so the card finds what the write will
    for p in (snap or {}).get("places") or []:
        if fold_name(p.get("name")) == wanted:
            return p
    return None


def _clean(text) -> str:
    return " ".join(str(text or "").split())


def fmt_presets(snap: dict, pt: bool) -> str:
    """The Meetings section: the three settings, then the saved places, then how to change them."""
    lang = "pt" if pt else "en"
    labels = _PRESET_LABEL[lang]
    lines = ["*Reuniões*" if pt else "*Meetings*", ""]
    lines.append(f"{labels[MEETING_MINUTES]} - "
                 f"{preset_value(MEETING_MINUTES, snap.get(MEETING_MINUTES), pt)}")
    for key in (VIDEO_CALL, NOTIFY_GUESTS):
        value = bool(snap.get(key, True))
        lines.append(f"{labels[key]} - {preset_value(key, value, pt)} "
                     f"({_GLOSS[lang][(key, value)]})")
    if snap.get(BOOKING_NOTES):
        lines += ["", "*Notas de agendamento*" if pt else "*Booking notes*", snap[BOOKING_NOTES]]
    lines += ["", "*Locais*" if pt else "*Places*"]
    places = snap.get("places") or []
    if places:
        lines.extend(f"{p['name']} - {p['address']}" for p in places)
    else:
        lines.append("Nenhum local salvo ainda." if pt else "No places saved yet.")
    lines.append("")
    lines.append('Diga "reuniões de 30 min", "vídeo desligado", "sem e-mail aos convidados", ou '
                 '"salva o local escritório: Av. Paulista 1000".' if pt else
                 'Say "meetings of 30 min", "video off", "guest emails off", or '
                 '"save place office: Av. Paulista 1000".')
    return "\n".join(lines)


def compose_set_presets(action: dict, state: dict) -> str | None:
    """Each setting being changed, old → new. A setting already at the asked value is still
    named, so the card always says everything the action carries."""
    snap = state.get("presets") or {}
    pt = _lang(state) == "pt"
    labels = _PRESET_LABEL["pt" if pt else "en"]
    lines = ["Confirmar — reuniões:" if pt else "Confirm — meetings:"]
    for key in (MEETING_MINUTES, VIDEO_CALL, NOTIFY_GUESTS):
        if action.get(key) is None:
            continue
        new = preset_value(key, action[key], pt)
        old = snap.get(key)
        if old is None or old == action[key]:
            lines.append(f"{labels[key]}: *{new}*")
        else:
            lines.append(f"{labels[key]}: {preset_value(key, old, pt)} → *{new}*")
    if len(lines) == 1:
        return None  # nothing to change — the model explains rather than asking about a blank
    lines.append("Salvo?" if pt else "Save it?")
    return "\n".join(lines)


def compose_set_booking_notes(action: dict, state: dict) -> str:
    """The notes as they will stand, and what they replace."""
    notes = _clean(action.get("notes"))
    before = (state.get("presets") or {}).get(BOOKING_NOTES)
    pt = _lang(state) == "pt"
    if not notes:
        return "Apagar suas notas de agendamento?" if pt else "Clear your booking notes?"
    head = "Confirmar — notas de agendamento:" if pt else "Confirm — booking notes:"
    lines = [head, f"*{notes}*"]
    if before and before != notes:
        lines += ["", ("No lugar de: " if pt else "Replacing: ") + before]
    lines.append("Salvo?" if pt else "Save it?")
    return "\n".join(lines)


def compose_save_place(action: dict, state: dict) -> str:
    name, address = _clean(action.get("name")), _clean(action.get("address"))
    before = _place_named(state.get("presets") or {}, name)
    pt = _lang(state) == "pt"
    if before and before.get("address") != address:
        return (f"Confirmar — *{name}*: mudar {before['address']} → *{address}*?" if pt else
                f"Confirm — *{name}*: change {before['address']} → *{address}*?")
    return (f"Confirmar — salvar o local *{name}*: {address}?" if pt else
            f"Confirm — save the place *{name}*: {address}?")


def compose_remove_place(action: dict, state: dict) -> str:
    name = _clean(action.get("name"))
    place = _place_named(state.get("presets") or {}, name)
    pt = _lang(state) == "pt"
    if place:
        return (f"Remover o local *{place['name']}* ({place['address']})?" if pt else
                f"Remove the place *{place['name']}* ({place['address']})?")
    return f"Remover o local *{name}*?" if pt else f"Remove the place *{name}*?"


def fmt_set_presets(results: list, state: dict) -> str:
    data = (results[0].get("data") or {}) if results else {}
    pt = _lang(state) == "pt"
    labels = _PRESET_LABEL["pt" if pt else "en"]
    parts = [f"{labels[k]} → {preset_value(k, c['to'], pt)}"
             for k, c in (data.get("changed") or {}).items() if k in labels]
    head = "Pronto." if pt else "Done."
    return f"{head} {'; '.join(parts)}." if parts else head


def fmt_set_booking_notes(results: list, state: dict) -> str:
    data = (results[0].get("data") or {}) if results else {}
    pt = _lang(state) == "pt"
    if not data.get("notes"):
        return "Pronto. Apaguei suas notas de agendamento." if pt else "Done. Your booking notes are cleared."
    return ("Pronto. Vou seguir essas notas quando achar horários para você." if pt else
            "Done. I'll follow these notes when I find times for you.")


def fmt_save_place(results: list, state: dict) -> str:
    data = (results[0].get("data") or {}) if results else {}
    place = data.get("place") or {}
    pt = _lang(state) == "pt"
    head = "Pronto." if pt else "Done."
    return f"{head} {place.get('name', '?')} → {place.get('address', '?')}."


def fmt_remove_place(results: list, state: dict) -> str:
    data = (results[0].get("data") or {}) if results else {}
    name = (data.get("place") or {}).get("name") or "?"
    pt = _lang(state) == "pt"
    return (f"Removido. {name} saiu dos seus locais." if pt else
            f"Removed. {name} is off your places.")


def fmt_failure(results: list, state: dict) -> str:
    """An honest line when a setup action failed, in code — never handed back to the model,
    which would answer by silently re-proposing the same change."""
    first = next((r for r in results if not r.get("ok")), {})
    detail = first.get("summary") or ""
    pt = _lang(state) == "pt"
    head = ("Não consegui salvar essa mudança agora." if pt else
            "I couldn't save that change just now.")
    return f"{head}\n\n{detail}".strip()

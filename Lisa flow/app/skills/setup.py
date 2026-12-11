"""The setup skill — self-chat configuration of the auto-transcription roster.

Assembles the domain policy around `tools/setup.py`: the prose and per-verb schemas live with
the handler, and this module bundles them into the Skill with the confirm policy, the per-verb
render policies, the router matcher, and the resolve gate.

Two things are structural here, not prompt-deep:

  only_self_chat  — the router will not route a turn to this skill outside the owner's chat with
                    himself, and the resolve gate refuses every setup action there regardless of
                    how it arrived. Configuration is not something a contact can talk Lisa into.
  resolve_gate    — a write only runs against a chat surfaced THIS loop: a forwarded contact
                    card, a group the resolver returned, or a row of the last list. The gate is
                    also where "edit 5" becomes a chat key, so the model never handles an id.
"""
from __future__ import annotations

import difflib
import unicodedata

from ..roster import (
    BOTH, EXCEPTIONS, INBOUND, OUTBOUND, is_exception, normalize_direction, normalize_scope,
    scope_for_kind,
)
from ..tools.setup import (
    BOOKING_NOTES_GUIDANCE, DESCRIBE, GUIDANCE, PRESETS_GUIDANCE, RosterService,
)
from ..tools.setup_schemas import SETUP_TASK_SCHEMAS
from .base import Skill
from .confirm import FlagConfirm
from .render import LLMReadback, Programmatic
from .setup_format import (
    label_of, scope_label, target_key,
    compose_enroll, compose_remove, compose_remove_place, compose_save_place,
    compose_set_booking_notes, compose_set_presets, compose_update, resolve_target,
    fmt_enroll, fmt_failure, fmt_help, fmt_list, fmt_menu, fmt_remove, fmt_remove_place,
    fmt_save_place, fmt_set_booking_notes, fmt_set_presets, fmt_update,
)

# Explicit configuration words only. Deliberately narrow: "transcreve esse áudio" is a
# transcription REQUEST, not a request to configure transcription, and must not land here.
# Equally, "reunião de 30 minutos" is a booking, not a preset: the presets are reached through
# setup (or by the word "presets"), never by meeting vocabulary, which belongs to the calendar.
_SETUP_WORDS = {
    "setup", "settings", "configure", "configuration", "preferences",
    "configurar", "configuracao", "configuracoes", "config", "ajustes", "ajuste",
    "preferencias", "configura",
    "configuracion", "ajustar",
    "presets", "preset", "defaults",
}


def _normalize(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = "".join(c if (c.isalnum() or c.isspace()) else " " for c in s.lower())
    return " ".join(s.split())


# What setup is CALLED, as nouns. A message that opens with one of these right after the tag —
# "@lisa setup …", "@lisa configurações …" — is asking for setup by name, whatever follows it:
# "@lisa setup não quero e-mail pros convidados" is a preset even though "convidados" is calendar
# vocabulary. Verbs stay out ("ajuste a reunião", "configura o servidor amanhã" are requests to do
# something else), and so does any setup word later in the sentence: that is setup_matcher's job,
# which runs after the other skills' matchers.
_SETUP_NAMES = {
    "setup", "settings", "config", "configuracao", "configuracoes", "configuracion",
    "preferences", "preferencias", "ajustes", "presets", "preset", "defaults",
}


def setup_invoked(text: str) -> bool:
    """Does this message open with setup's own name? Only the first word after any @tags counts,
    and only an exact name: an explicit call, not a guess."""
    words = [w for w in (text or "").split() if not w.startswith("@")]
    first = _normalize(words[0]).split() if words else []
    return bool(first) and first[0] in _SETUP_NAMES


def setup_matcher(text: str, *, threshold: float = 0.86) -> str:
    """"yes" | "no" — is this turn asking to configure the assistant? (no model call).

    Never returns "maybe": either an explicit setup word is present or the classifier can decide.
    The router additionally refuses this skill outside the self-chat, so a "yes" here is not
    enough on its own to route."""
    tokens = _normalize(text).split()
    for tok in tokens:
        if tok in _SETUP_WORDS:
            return "yes"
        if len(tok) >= 6 and any(
            difflib.SequenceMatcher(None, tok, w).ratio() >= threshold
            for w in _SETUP_WORDS if len(w) >= 6
        ):
            return "yes"
    return "no"


_WRITE_VERBS = {"enroll", "update", "remove"}
# The presets' writes name no chat, so the chat-resolution half of the gate does not apply to
# them — only the self-chat half does, and that one runs for every verb.
_PRESET_WRITES = {"set_presets", "save_place", "remove_place"}
_NOTES_WRITES = {"set_booking_notes"}


def setup_resolve_gate(verb: str, inputs: dict, state: dict):
    """(patched_inputs, error) — may this setup action run, and against which chat?

    Refuses outside the self-chat; resolves an `ordinal` from the last list into a chat key;
    refuses any key that was not surfaced this loop; and enriches the inputs with the jid, label
    and kind already known for that chat, so the handler never has to guess them."""
    if not state.get("is_self_chat"):
        return None, {"error": "not_self_chat",
                      "summary": "Setup only runs in your own chat with yourself."}
    if verb not in _WRITE_VERBS:
        return inputs, None

    # A blanket rule names no chat, so there is nothing to have surfaced: "all contacts" is
    # always a valid target. Normalised here so the handler sees the canonical key.
    scope = normalize_scope(inputs.get("chat_key"))
    if scope and inputs.get("ordinal") is None:
        return {**{k: v for k, v in inputs.items() if k != "ordinal"}, "chat_key": scope}, None

    seen_keys = state.get("seen_chat_keys") or []
    seen_chats = state.get("seen_chats") or {}

    key, ambiguous = resolve_target(inputs, state)
    if ambiguous:
        return None, {"error": "unresolved_id",
                      "summary": f"More than one chat here is called {ambiguous!r} — say its "
                                 f"number from the list instead."}
    if inputs.get("ordinal") is not None and not key:
        return None, {"error": "unresolved_id",
                      "summary": f"There is no {inputs['ordinal']} on the current list — "
                                 f"show the list again, then use the number it prints."}
    if not key:
        return None, {"error": "unresolved_id",
                      "summary": "No chat named. Forward a contact card, name a group, or use "
                                 "the number from the list."}
    if key not in seen_keys:
        return None, {"error": "unresolved_id",
                      "summary": "That chat was not found in this conversation — forward the "
                                 "contact card, or list/name the group first."}

    view = seen_chats.get(key) or {}
    patched = {k: v for k, v in inputs.items() if k != "ordinal"}
    patched["chat_key"] = key
    if view.get("chat_jid"):
        patched.setdefault("chat_jid", view["chat_jid"])
    if view.get("kind"):
        patched.setdefault("kind", view["kind"])
    if view.get("label") and not patched.get("label"):
        patched["label"] = view["label"]
    return patched, None


# --- the look before a card: would this change anything? --------------------------------------
#
# A chat's own direction ADDS to the blanket rule for its kind. So under "all contacts: in & out",
# setting one contact to "outbound" changes nothing at all — yet it is exactly what "with her, only
# my audio" sounds like, and the live model sent it for that sentence in one run out of five, to a
# card he would have approved and a chat that went on being transcribed both ways. The guidance
# says which value means it; this is the part that does not depend on the guidance being read.

NO_EFFECT = "changes nothing"


def _sides(direction: str | None) -> set:
    return {INBOUND, OUTBOUND} if direction == BOTH else ({direction} if direction else set())


def _transcribed(rule: str | None, blanket: str | None) -> set:
    """The sides of a chat that get transcribed, given its own setting and the blanket rule."""
    if is_exception(rule):
        return _sides(blanket) - _sides(EXCEPTIONS[rule])
    return _sides(blanket) | _sides(rule)


def _role_text(m) -> tuple[str, str]:
    if isinstance(m, dict):
        role, content = m.get("role", "user"), m.get("content")
    else:
        role = "assistant" if getattr(m, "type", "") == "ai" else "user"
        content = getattr(m, "content", "")
    return role, content if isinstance(content, str) else ""


def _told_and_answered(state: dict, tag: str) -> bool:
    """She was held back on this very write, has spoken since, and it is proposed again: he was
    told it changes nothing and wants the chat listed all the same."""
    noted = False
    for m in state.get("messages") or []:
        role, text = _role_text(m)
        if role == "assistant":
            if noted:
                return True
        elif text.startswith("[setup.") and tag in text:
            noted = True
    return False


async def setup_no_effect_check(action: dict, state: dict, ctx: dict) -> dict | None:
    """Before an enrol/update card: does the blanket rule already cover all of it?
    (FlagConfirm.precheck — None when there is nothing to look at.)

    Held back only when the write would leave the chat transcribed exactly as it is now AND the
    blanket rule alone accounts for that. Anything that moves a side — an exception, a direction
    the blanket rule lacks, an exception being lifted — goes to its card as before."""
    verb = (action.get("task") or "").partition(".")[2]
    roster = getattr(ctx.get("handler"), "roster", None)
    direction = normalize_direction(action.get("direction"))
    if verb not in ("enroll", "update") or roster is None or direction is None \
            or is_exception(direction):
        return None
    key = target_key(action, state)
    if not key or normalize_scope(key):
        return None
    view = (state.get("seen_chats") or {}).get(key) or {}
    current = roster.get(key) or {}
    kind = current.get("kind") or view.get("kind") or "contact"
    scope_key = scope_for_kind(kind)
    blanket = (roster.get(scope_key) or {}).get("direction")
    if not blanket or not _sides(direction) <= _sides(blanket):
        return None
    if _transcribed(direction, blanket) != _transcribed(current.get("direction"), blanket):
        return None
    tag = f"[no-effect {key} {direction}]"
    trace = {"blanket": blanket, "direction": direction}
    if _told_and_answered(state, tag):
        return {"hold": False, "trace": {**trace, "anyway": True}}

    name = action.get("label") or current.get("label") or view.get("label") or key
    owner = getattr(ctx.get("settings"), "owner_name", "the owner")
    pt = (state.get("session_lang") or state.get("lang") or "en")[:2].lower() == "pt"
    scope_en = scope_label(scope_key, "en")
    d, b = label_of(direction), label_of(blanket)
    note = (
        f"{tag} This {NO_EFFECT}. {scope_en} is already {b}, and a chat's own direction only "
        f"ADDS to that — so with {name} set to {d}, both sides of that chat would be transcribed "
        f"exactly as they are now. If {owner} wants only ONE side transcribed there, that is an "
        f'exception: emit the same action NOW with direction "never_inbound" (the other side\'s '
        f'audio is left out, his own is kept) or "never_outbound" (his own is left out, theirs '
        f"is kept), and say nothing — the system shows him the card and asks. "
        f"If he only wants the chat listed in its own right, tell him in one line that it "
        f"{NO_EFFECT} while {scope_en} is on and ask whether to add it anyway; when he says yes, "
        f"emit this same action again."
    )
    scope_own = scope_label(scope_key, "pt" if pt else "en")
    say = (f"*{scope_own}* já está em {b}, então colocar {name} em {d} não muda nada. Para "
           f'deixar um lado de fora nessa conversa, diga "never inbound" ou "never outbound".'
           if pt else
           f"*{scope_own}* is already {b}, so setting {name} to {d} changes nothing. To leave a "
           f'side out for this chat, say "never inbound" or "never outbound".')
    return {"hold": True, "note": note, "say": say, "trace": trace}


SETUP = Skill(
    name="setup",
    kind="local",
    describe=DESCRIBE,
    guidance=GUIDANCE,
    verbs=["menu", "help", "list", "resolve", "enroll", "update", "remove",
           "set_presets", "save_place", "remove_place", "set_booking_notes"],
    schemas=SETUP_TASK_SCHEMAS,
    handler_cls=RosterService,
    # Every write waits for the owner's go-ahead, and the question he answers is composed in
    # code — so the sentence approved and the row written are the same thing.
    confirm=FlagConfirm(
        _WRITE_VERBS | _PRESET_WRITES | _NOTES_WRITES,
        compose_map={"enroll": compose_enroll, "update": compose_update,
                     "remove": compose_remove, "set_presets": compose_set_presets,
                     "save_place": compose_save_place, "remove_place": compose_remove_place,
                     "set_booking_notes": compose_set_booking_notes},
        precheck=setup_no_effect_check,
    ),
    # Everything renders programmatically except `resolve`: "which of these two groups?" is
    # judgment, so that one keeps the model.
    render={
        "menu": Programmatic(fmt_menu, on_failure=fmt_failure),
        "help": Programmatic(fmt_help, on_failure=fmt_failure),
        "list": Programmatic(fmt_list, on_failure=fmt_failure),
        "enroll": Programmatic(fmt_enroll, on_failure=fmt_failure),
        "update": Programmatic(fmt_update, on_failure=fmt_failure),
        "remove": Programmatic(fmt_remove, on_failure=fmt_failure),
        "set_presets": Programmatic(fmt_set_presets, on_failure=fmt_failure),
        "save_place": Programmatic(fmt_save_place, on_failure=fmt_failure),
        "remove_place": Programmatic(fmt_remove_place, on_failure=fmt_failure),
        "set_booking_notes": Programmatic(fmt_set_booking_notes, on_failure=fmt_failure),
        "resolve": LLMReadback(),
    },
    matcher=setup_matcher,
    # Called by name, setup wins over every other skill's matcher (see _SETUP_NAMES).
    invoked_by=setup_invoked,
    only_self_chat=True,
    resolve_gate=setup_resolve_gate,
    # A setup loop keeps its untagged follow-ups. Its subject now overlaps the calendar's
    # vocabulary — "meetings of 30 minutes", "don't send the invite" — and the calendar matcher
    # would otherwise pull every such answer out of setup into a booking. A fresh tag still
    # re-decides, so "@lisa marca reunião amanhã" from inside setup is a booking.
    holds_loop=True,
    # The presets exist only when they are switched on: off, their verbs leave the schema and
    # their section leaves the prompt, so the build is the pre-feature one.
    gated_verbs={**{v: "presets_enabled" for v in _PRESET_WRITES},
                 **{v: "booking_notes_on" for v in _NOTES_WRITES}},
    gated_guidance=[("presets_enabled", PRESETS_GUIDANCE),
                    ("booking_notes_on", BOOKING_NOTES_GUIDANCE)],
    # Local, short, no live-web hops — the fast lane, same as calendar.
    model="claude-sonnet-5",
    effort="medium",
    think=False,
)

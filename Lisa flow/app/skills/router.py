"""The domain router — programmatic-first, an LLM classifier only when it can't be sure.

Decides the domain in CODE where possible:
  1. an obvious matcher "yes" (a clear calendar word) wins with no model call;
  2. a continuation of an already-open loop STICKS to that loop's domain (no model call) — so a
     keyword-less reply like "sim, crie" stays in the calendar conversation it belongs to;
  3. otherwise a cheap classifier decides, reading the RECENT CONVERSATION (not just the last
     line) plus a short preamble about how the assistant works;
  4. no reasoner / classifier error → `settings.default_domain` (web, the read-only general skill)."""
from __future__ import annotations

import logging

log = logging.getLogger("mary.router")


def _classify_schema(domains: list[str]) -> dict:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["domain"],
        "properties": {"domain": {"type": "string", "enum": domains}},
    }


# Preamble + domain rules. The classifier reads the RECENT CONVERSATION (passed as messages), not
# just the last line, so a short follow-up ("sim, crie", "adicione a Ana", "muda pra 16h") is
# judged in context. Owner name is substituted (no str.format, to keep the JSON braces literal).
_CLASSIFY_SYSTEM = (
    "You are the routing step of {owner}'s WhatsApp assistant. The assistant takes part in "
    "{owner}'s conversations: it reads the recent messages (below, in order; the assistant's own "
    "past replies were sent on {owner}'s behalf under a header like \"[{owner}'s AI Assistant]:\") "
    "and acts on the LATEST thing {owner} is now asking it to do.\n\n"
    "Classify that latest request into exactly one domain:\n"
    '- "calendar": anything about events on {owner}\'s Google Calendar — creating, listing, '
    "finding, rescheduling, cancelling, or editing an event (its title, time, location, or "
    "guests/attendees; adding or removing a guest; adding a video call). A short follow-up that "
    "acts on an event just discussed in the conversation — \"add Ana as a guest and rename it\", "
    "\"sim, crie\", \"muda pra 16h\" — is calendar.\n"
    '- "setup": {owner} configuring the assistant itself — which chats have their voice notes '
    "transcribed automatically, and in which direction; listing, changing or removing those "
    'chats. Only ever offered in {owner}\'s chat with himself.\n'
    '{contacts_rule}'
    '{history_rule}'
    '{booking_rule}'
    '{pay_rule}'
    '- "web": anything else — general questions, chit-chat, or looking something up online.\n'
    'Respond ONLY as JSON, e.g. {"domain": "calendar"}.'
)
_CONTACTS_RULE = (
    '- "contacts": {owner}\'s address book, Google Contacts — looking up someone\'s number or '
    "email, saving a new person, or changing or deleting what is on a card. \"atualiza o email do "
    "Felipe\", \"salva esse número\", \"qual o telefone da Ana?\", \"apaga esse contato\" are "
    "contacts. Saving or changing someone's pix key (\"o pix da Ana agora é ...\", \"salva o pix "
    "dela\") is contacts too. Putting a person on an event as a guest is calendar, even when it "
    "takes their email.\n"
)

# Only where the history skill can be routed to: his own chat with himself, on his own message, with
# HISTORY_ENABLED on. A bare search there ("busca Zentara") is his chats, not the web: the matcher
# leaves "busca"/"procura"/"search" with nothing after them that says which, and this is what
# settles it.
_HISTORY_RULE = (
    '- "history": searching {owner}\'s own WhatsApp conversations — who said or sent something, '
    "when, and in which chat or group; finding a past message, voice note, file, photo or link "
    "someone sent. \"com quem eu falei sobre…\", \"quem me mandou o pdf…\", \"acha aquela "
    "conversa…\", \"what did Ana send me?\" are history, and so is a follow-up about what a search "
    "found. In {owner}'s chat with himself, a bare search for a name or a subject with nothing "
    "that points to the internet (\"busca Zentara\", \"procura a feira de Lisboa\") is history. "
    "Looking something up on the internet — news, prices, facts, places — is web. Only ever "
    "offered in {owner}'s chat with himself.\n"
)

_BOOKING_RULE = (
    '- "booking": {owner} asks the assistant to find or propose times for a meeting with someone '
    "and arrange it with them, with no time fixed yet (\"acha um horário pra mim e o Felipe\", "
    "\"find a time for me and Ana to talk\", \"vê quando ele pode\", \"manda uns horários pra "
    "ele\"); or anything about a meeting the assistant is already arranging in this chat: the "
    "times it offered, an answer to them, calling it off. A meeting asked for at a set time "
    "(\"agendar amanhã 15h\") is calendar.\n"
)

_PAY_RULE = (
    '- "pay": {owner} tells the assistant to pay someone or to make a pix or a transfer ("paga '
    "isso\", \"pay this\", \"faz o pix pra ela\", \"manda os 800\"), or answers a question the "
    "assistant asked him about a payment it is handling (a pix key, an amount, \"sim, essa "
    "chave\", \"cancela o pagamento\"). Asking what a pix is, booking a meeting about a "
    "payment, or saving or changing someone's pix key with no payment asked for, is not pay.\n"
)

# Added to the setup line only when presets are on, so with them off the classifier is not told
# about a setting the setup skill cannot change.
_PRESETS_CLAUSE = (
    "chats. Also {owner}'s meeting presets — the standard meeting length, whether meetings get a "
    "video call, whether guests are emailed, and his saved places (\"casa\", \"the office\") — "
    "setting them, not booking with them. "
)


def _classify_system(owner: str, domains: list[str] | None = None,
                     presets: bool = False) -> str:
    # The rule only exists when the domain does: told about an option its schema then refuses, the
    # classifier has to land a contacts request somewhere it never would otherwise.
    rule = _CONTACTS_RULE if domains and "contacts" in domains else ""
    history = _HISTORY_RULE if domains and "history" in domains else ""
    booking = _BOOKING_RULE if domains and "booking" in domains else ""
    pay = _PAY_RULE if domains and "pay" in domains else ""
    text = _CLASSIFY_SYSTEM
    if presets:
        text = text.replace("chats. Only ever offered", _PRESETS_CLAUSE + "Only ever offered", 1)
    return (text.replace("{contacts_rule}", rule).replace("{history_rule}", history)
            .replace("{booking_rule}", booking).replace("{pay_rule}", pay)
            .replace("{owner}", owner or "the owner"))


def _neutral(messages: list) -> list[dict]:
    """The checkpointed thread as a neutral [{role, content}] conversation (same shape reason uses)."""
    out: list[dict] = []
    for m in messages or []:
        if isinstance(m, dict):
            out.append({"role": m.get("role", "user"), "content": m.get("content", "")})
        else:  # a langchain BaseMessage restored from the checkpoint
            role = "assistant" if getattr(m, "type", "") == "ai" else "user"
            out.append({"role": role, "content": getattr(m, "content", "")})
    return out


async def classify_domain(state: dict, domains: list[str], reasoner, settings) -> str:
    """One cheap enforced-JSON call over the recent conversation → a domain in `domains`. Raises on
    any failure so the caller can fall back to the default."""
    n = getattr(settings, "context_window_messages", 30) or 30
    convo = _neutral(state.get("messages"))[-n:]
    if not convo:  # no thread yet (e.g. a unit test) → fall back to the bare text
        convo = [{"role": "user", "content": state.get("text") or ""}]
    data = await reasoner.classify(
        system=_classify_system(settings.owner_name, domains,
                                presets=bool(getattr(settings, "presets_enabled", False))),
        messages=convo,
        schema=_classify_schema(domains),
        max_tokens=32,
        effort=getattr(settings, "router_effort", "low"),
    )
    domain = (data or {}).get("domain")
    if domain not in domains:
        raise ValueError(f"classifier returned {domain!r}, not in {domains}")
    return domain


async def route_domain(state: dict, settings, *, reasoner=None) -> tuple[str, str]:
    """Return (domain, how) where `how` is "matcher" | "classifier" | "default" — for the trace.

    Only an OBVIOUS calendar signal (a matcher "yes") skips the model. Anything the matcher can't
    affirmatively place — a keyword-less edit, a cancel, a bare confirmation like "sim, crie" — goes
    to the cheap classifier, NOT silently to web. Web is only the fallback when there's no reasoner
    or the classifier errors. (Earlier, a matcher "no" defaulted straight to web, which stranded
    every calendar request the lexicon didn't recognise on the general skill.)

    Imported lazily so this module has no import cycle with the skills registry."""
    from . import SKILLS, routable

    text = state.get("text") or ""
    # Skills that only exist in the owner's chat with himself are invisible elsewhere — checked
    # before anything else, so neither a matcher nor the classifier can reach them.
    allowed = routable(state, SKILLS, settings)
    # An `owner_only` skill is not somewhere anybody else can send a turn. It stays in `allowed`
    # for step 2, so a loop already there is not knocked out of it by what someone else says.
    from_owner = bool(state.get("from_me"))
    entry = [n for n in allowed if from_owner or not SKILLS[n].owner_only]
    loop_domain = state.get("loop_domain")

    # His answer, in his own chat, to a question she asked about a payment (nodes/gate.py): the
    # gate woke her for that and nothing else, so no matcher or classifier re-decides it.
    if state.get("trigger") == "pay" and "pay" in entry:
        return "pay", "pay_answer"

    # 0. A loop whose skill HOLDS it keeps its untagged follow-ups, before any matcher runs.
    #    Setup is a mode: "reuniões de 30 min" inside it is a preset, not a booking.
    if (loop_domain and loop_domain in allowed and not state.get("loop_opened")
            and SKILLS[loop_domain].holds_loop):
        return loop_domain, "loop"

    # 1a. A skill called by name wins over every matcher — "@lisa setup … convidados …" is setup,
    #     though "convidados" is calendar's word.
    for name in entry:
        invoked = SKILLS[name].invoked_by
        if invoked is not None and invoked(text):
            return name, "invoked"

    # 1. An explicit matcher signal always wins — even to switch domain mid-loop.
    for name in entry:
        skill = SKILLS[name]
        if skill.matcher is not None and skill.matcher(text) == "yes":
            return name, "matcher"

    # 2. A continuation of an already-open loop STICKS to that loop's domain — deterministically,
    #    no model call. A reply like "sim, crie" or a keyword-less follow-up edit stays in the
    #    conversation it belongs to instead of being re-decided from scratch. A fresh @mary tag
    #    opens a new loop (loop_domain was cleared on the reset), so it re-decides below.
    if loop_domain and loop_domain in allowed and not state.get("loop_opened"):
        return loop_domain, "loop"

    # 3. Not obviously calendar and not inside a loop → ask the cheap classifier.
    if reasoner is None:
        return settings.default_domain, "default"
    try:
        return await classify_domain(state, entry, reasoner, settings), "classifier"
    except Exception as exc:  # any classifier/transport error → safe default
        log.warning("domain classifier failed (%s); defaulting to %s", exc, settings.default_domain)
        return settings.default_domain, "default"

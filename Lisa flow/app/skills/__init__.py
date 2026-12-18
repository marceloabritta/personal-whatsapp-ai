"""The skills registry — one dict, fanned out into every seam.

Register a skill here and everything downstream follows: the per-domain enforced-JSON schema,
the per-domain system prompt, the local handlers, the confirm/render policies, and the native
server tools. The graph never imports a concrete skill — only these fan-out functions and the
router (skills.router). This replaces the old tools/registry.py; each domain now gets its OWN
schema and prompt instead of one merged contract."""
from __future__ import annotations

from typing import Any

from .base import Skill, count_optionals, count_unions
from .booking import BOOKING
from .calendar import CALENDAR
from .confirm import ConfirmPolicy
from .contacts import CONTACTS
from .history import HISTORY
from .pay import PAY
from .render import LLMReadback, Programmatic
from .setup import SETUP
from .web import WEB

# Order matters: the router asks each matcher in turn. History goes first: its matcher fires only on
# recall PHRASES ("com quem eu falei…", "quem me mandou o pdf…", "acha aquela conversa…"), which say
# more than any one word of the others' — "quem me mandou o contato do encanador?" is a search of his
# chats, not the address book, and "com quem eu falei sobre a reunião de sexta?" is not a booking.
# It routes only in his chat with himself, on his own message, with HISTORY_ENABLED on. Contacts goes
# before calendar because calendar claims the bare word "agenda", which in Brazil is the address book
# as often as the calendar.
SKILLS: dict[str, Skill] = {
    "history": HISTORY,
    # Booking matches only on the ask to FIND a time ("acha um horário pra mim e o Felipe"), which
    # says more than any single word the address book or the calendar claim ("agenda", "reunião").
    "booking": BOOKING,
    # Pay matches only on the ORDER to pay ("paga isso", "faz o pix"), ahead of the calendar and
    # the address book, whose words ("reunião", "contato") a request for money often carries.
    "pay": PAY,
    "contacts": CONTACTS,
    "calendar": CALENDAR,
    "setup": SETUP,
    "web": WEB,
}

# Persistent gather memory (only meaningful for local-action skills). Cleared on every tag-reset
# so it can never leak across loops. Same shape the old registry used.
_WORKFLOW_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["task"],
    "properties": {
        "task": {"type": "string"},
        "known_inputs": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["field", "value"],
                "properties": {"field": {"type": "string"}, "value": {"type": "string"}},
            },
        },
        "open_questions": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["field", "reason"],
                "properties": {"field": {"type": "string"}, "reason": {"type": "string"}},
            },
        },
    },
}


# --- which skills exist right now, and which can reach which -----------------------------

def skill_enabled(skill: Skill, settings=None) -> bool:
    """Fails closed: a gated skill is off when there are no settings to say otherwise."""
    if not skill.enabled_by:
        return True
    return settings is not None and bool(getattr(settings, skill.enabled_by, False))


def callable_skills(domain: str, settings=None, skills: dict = SKILLS) -> list[str]:
    """The skills `domain` may call right now, sorted so the schema is stable across calls."""
    return sorted(t for t in skills[domain].calls
                  if t in skills and skill_enabled(skills[t], settings))


# --- enforced-JSON output schema, per domain --------------------------------------------

def output_schema_for(domain: str, skills: dict = SKILLS, settings=None) -> dict:
    """The enforced-JSON contract for ONE skill. Local skills (with verbs) get `actions` +
    `workflow`, where `actions.items` is an anyOf over just this domain's verbs; native skills
    (web) get the lean base — reasoning/state/message/lang, no actions. An agent skill (history)
    gets the lean base too, though no reason call uses it: its agent has its own contract."""
    skill = skills[domain]
    props: dict[str, Any] = {
        "reasoning": {"type": "string"},
        "state": {"type": "string", "enum": ["keep_listening", "awaiting_answer", "close"]},
        "message": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        "lang": {"type": "string"},
    }
    required = ["reasoning", "state", "message", "lang"]

    verbs = skill.enabled_verbs(settings)
    if verbs:
        branches: list[dict] = []
        for verb in verbs:
            vs = skill.schemas[verb]
            p = {"task": {"const": f"{skill.name}.{verb}"}}
            p.update(vs["properties"])
            branches.append({
                "type": "object",
                "additionalProperties": False,
                "required": ["task", *vs["required"]],
                "properties": p,
            })
        props["actions"] = {"type": "array", "items": {"anyOf": branches}}
        props["workflow"] = {"anyOf": [_WORKFLOW_SCHEMA, {"type": "null"}]}
        required += ["actions", "workflow"]

    # Required and nullable, so it spends one union and no optional. Absent when there is nobody to
    # call, which keeps a skill's contract exactly the pre-feature one while the feature is off.
    targets = callable_skills(domain, settings, skills)
    if targets:
        props["call"] = {"anyOf": [{"type": "null"}, {
            "type": "object",
            "additionalProperties": False,
            "required": ["skill", "request"],
            "properties": {"skill": {"type": "string", "enum": targets},
                           "request": {"type": "string"}},
        }]}
        required.append("call")

    return {
        "type": "object",
        "additionalProperties": False,
        "required": required,
        "properties": props,
    }


def has_actions(domain: str, skills: dict = SKILLS, settings=None) -> bool:
    return bool(skills[domain].enabled_verbs(settings))


# --- per-domain system prompt -----------------------------------------------------------

def system_prompt_for(domain: str, settings, session_lang: str | None = None,
                      skills: dict = SKILLS, context_block: str | None = None,
                      called_by: dict | None = None, called_for: str | None = None) -> str:
    """Render the domain-scoped system prompt: the shared base + this skill's block. The
    actions/workflow JSON-contract section is included only for local skills. `called_by` is the
    frame of the skill that brought this one in, when one did. `called_for` is the tagged message
    that opened the conversation: what she is there for.

    Returned as it was built (a prompt.SystemPrompt): a str that also says where its reusable
    prefixes end. Hand it to the reasoner as is, or that is lost and nothing is cached."""
    from ..prompt import build_system_prompt, called_by_block

    skill = skills[domain]
    owner = settings.owner_name
    guidance = skill.guidance
    for attr, extra in skill.gated_guidance:
        if getattr(settings, attr, False):
            guidance = guidance + "\n" + extra
    if called_by:
        context_block = (context_block or "") + called_by_block(owner, called_by)
    targets = callable_skills(domain, settings, skills)
    return build_system_prompt(
        owner, settings.primary_tag,
        # A guidance line that leans on another skill names it only when this one can call it.
        guidance=guidance.format(
            owner_name=owner,
            owner_tz=getattr(settings, "calendar_timezone", "UTC"),
            found_by_contacts=" and none found by the contacts skill" if "contacts" in targets else "",
            look_days=getattr(settings, "booking_look_days", 7),
            look_max_days=getattr(settings, "booking_look_max_days", 14)),
        describe=skill.describe.format(owner_name=owner),
        has_actions=bool(skill.enabled_verbs(settings)),
        session_lang=session_lang,
        context_block=context_block,
        tz_name=getattr(settings, "calendar_timezone", "UTC"),
        call_targets=[(t, skills[t].describe.format(owner_name=owner)) for t in targets],
        sees_media=bool(getattr(settings, "media_enabled", False)),
        called_for=called_for,
    )


# --- runtime fan-out --------------------------------------------------------------------

def handlers(settings, skills: dict = SKILLS) -> dict[str, Any]:
    """{domain: handler_instance} for every local skill that has a handler (for execute). Native and
    agent skills have none: nothing of theirs runs through execute."""
    out: dict[str, Any] = {}
    for name, skill in skills.items():
        if skill.kind == "local" and skill.handler_cls is not None:
            out[name] = skill.handler_cls(settings)
    return out


def confirm_policies(skills: dict = SKILLS) -> dict[str, Any]:
    """{domain: ConfirmPolicy|None} — consulted by the confirm node."""
    return {name: skill.confirm for name, skill in skills.items()}


def render_policies(skills: dict = SKILLS) -> dict[str, Any]:
    """{domain: RenderPolicy|None} — consulted by the respond node."""
    return {name: skill.render for name, skill in skills.items()}


def side_effect_verbs(skills: dict = SKILLS) -> dict[str, set]:
    """{domain: {verb, ...}} — the confirm node's strip list.

    Fanned out here rather than read off the Skill, because confirm_node only ever receives the
    per-domain policy dicts (graph.py builds it with confirm_policies=...), so it has no route to a
    Skill object at all."""
    return {name: set(skill.side_effects or ()) for name, skill in skills.items()}


def context_block_for(domain: str, state: dict, ctx: dict,
                      skills: dict = SKILLS) -> tuple[str | None, dict]:
    """(block, state_patch) for this skill's per-turn prompt block.

    A provider returns either a bare string (block only) or {"block": str, "state": dict} when it
    also needs to record what it surfaced — the calendar one does, so the confirmation composer can
    name a contact two nodes later without reaching back into the Directory. Pure and synchronous;
    see Skill.context_provider."""
    provider = skills[domain].context_provider
    if provider is None:
        return None, {}
    try:
        out = provider(state, ctx)
    except Exception:  # a context block must never break a turn
        import logging

        logging.getLogger("mary.skills").exception("context_provider failed for %s", domain)
        return None, {}
    if isinstance(out, dict):
        return out.get("block") or None, dict(out.get("state") or {})
    return out or None, {}


def resolve_gates(skills: dict = SKILLS) -> dict[str, Any]:
    """{domain: gate|None} — the execute node's tool-safety rule, owned per skill."""
    return {name: skill.resolve_gate for name, skill in skills.items()
            if skill.resolve_gate is not None}


def routable(state: dict, skills: dict = SKILLS, settings=None) -> list[str]:
    """The domains this turn may be routed to. A `only_self_chat` skill is invisible everywhere
    but the owner's chat with himself — so a classifier miss can never land a configuration turn
    in a contact's conversation. A skill that is switched off is invisible everywhere."""
    self_chat = bool(state.get("is_self_chat"))
    return [n for n, sk in skills.items()
            if (self_chat or not sk.only_self_chat) and skill_enabled(sk, settings)]


def server_tools_for(domain: str, settings, skills: dict = SKILLS):
    """The native Anthropic tool defs for a domain, or None. Resolves a builder(settings)."""
    st = skills[domain].server_tools
    if st is None:
        return None
    return st(settings) if callable(st) else st


def reason_runtime_for(domain: str, settings, skills: dict = SKILLS) -> dict:
    """The resolved reason-call runtime for a domain — {model, effort, think}. model/effort are the
    skill's override when set, else the settings default; think is the skill's adaptive-thinking
    flag (off by default)."""
    skill = skills[domain]
    return {
        "model": skill.model or settings.claude_model,
        "effort": skill.effort or settings.claude_effort,
        "think": bool(skill.think),
    }


__all__ = [
    "SKILLS", "Skill", "ConfirmPolicy", "LLMReadback", "Programmatic",
    "count_unions", "count_optionals",
    "output_schema_for", "has_actions", "system_prompt_for",
    "handlers", "confirm_policies", "render_policies", "resolve_gates", "routable",
    "side_effect_verbs", "context_block_for", "skill_enabled", "callable_skills",
    "server_tools_for",
    "reason_runtime_for",
]

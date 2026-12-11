"""booking_gate — while a booking waits for an answer, she wakes only for messages about it.

A booking keeps a chat open for days (skills/booking.py), and in that time the two people will talk
about everything else too. Each message is read first by a cheap model (BOOKING_GATE_MODEL) that is
told what she offered and asked one thing: is this message about arranging the meeting? Only a
clear "yes" goes on to her. "no" and "unsure" end the turn here: nothing is said, no other model
runs, and the booking keeps waiting. That is the strictness he asked for: she stays out unless the
message certainly involves the booking.

Not read here, because it is not hers to filter:
  - a fresh tag: he is calling her, and the router decides what for (the booking may be it);
  - a card of hers waiting on his yes: `resolve_pending` reads that answer as it always does.

When the gate cannot be asked (the call fails), the message goes on to her: deafness for days would
be the worse mistake, and her own prompt tells her to stay silent off the subject.

Runs on every activation after `context`; with no booking open in the chat it only records that."""
from __future__ import annotations

import inspect
import logging
from datetime import datetime

from ..state import MessageState
from ..trace import Trace
from ..zones import zone_of

log = logging.getLogger("mary.booking_gate")

_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["about_booking", "why"],
    "properties": {
        "about_booking": {"type": "string", "enum": ["yes", "no", "unsure"]},
        "why": {"type": "string"},
    },
}

_SYSTEM = (
    "You watch a WhatsApp chat for {owner}'s assistant. {owner} asked it to arrange a meeting with "
    "the other person (or people) in this chat, and it offered them times. It is waiting for the "
    "answer, and it must stay out of everything else that is said here.\n\n"
    "Question: is the NEW message about THIS meeting? The subject of the meeting is: its day or "
    "time (picking, turning down or proposing one), whether it is a call or in person, where it "
    "happens, the email for the invite, whether it happens at all (calling it off, leaving it to "
    "someone else to arrange, putting it on hold), and any question to the assistant about it. A "
    "message on that subject is about the meeting even when it settles nothing else: \"melhor "
    "presencial\", an email on its own, \"deixa que eu marco com ele\" are all about it.\n"
    '- "yes": the message is about this meeting.\n'
    '- "no": it is about something else: another subject, small talk, thanks or a greeting on its '
    "own, a joke, a reaction, a day or a time for something that is not this meeting (a party, a "
    "delivery, a game).\n"
    '- "unsure": only when you truly cannot tell which. Reply only as JSON, with a one-line "why".'
)


def _last_assistant(messages: list) -> str | None:
    for m in reversed(messages or []):
        if isinstance(m, dict):
            role, content = m.get("role"), m.get("content")
        else:
            role = "assistant" if getattr(m, "type", "") == "ai" else "user"
            content = getattr(m, "content", "")
        if role == "assistant" and isinstance(content, str) and content.strip():
            return content.strip()
    return None


def _offer_text(thread: dict, tz: str) -> str:
    zone = zone_of(tz)
    parts = []
    for s in thread.get("slots") or []:
        try:
            dt = datetime.fromisoformat(s["start"])
            dt = dt.astimezone(zone) if zone else dt
            parts.append(f"{s['n']}. {dt:%a %d/%m %H:%M}")
        except (KeyError, TypeError, ValueError):
            continue
    how = {"call": "a call", "in_person": "in person"}.get(thread.get("format") or "", "not settled")
    return f"Times offered: {'; '.join(parts) or '(none)'}. How: {how}."


async def about_booking(state: dict, thread: dict, reasoner, settings) -> tuple[str, str]:
    """("yes" | "no" | "unsure", why). A failure reads as "yes": she decides, not silence."""
    new = (state.get("turn_text") or state.get("text") or "").strip()
    if not new:
        return "no", "nothing to read"
    last = _last_assistant(state.get("messages") or [])
    body = [_offer_text(thread, settings.calendar_timezone)]
    if last:
        body.append(f"The assistant's last message in the chat:\n{last[:800]}")
    body.append(f"NEW messages:\n{new[-2000:]}")
    kw = dict(system=_SYSTEM.replace("{owner}", settings.owner_name),
              messages=[{"role": "user", "content": "\n\n".join(body)}],
              schema=_SCHEMA, max_tokens=200, effort="low")
    try:
        if "model" in inspect.signature(reasoner.classify).parameters:
            kw["model"] = settings.booking_gate_model
    except (TypeError, ValueError):
        pass
    try:
        data = await reasoner.classify(**kw) or {}
    except Exception as exc:
        log.warning("booking gate failed (%s); letting the message through", type(exc).__name__)
        return "yes", f"gate failed: {type(exc).__name__}"
    verdict = data.get("about_booking")
    if verdict not in ("yes", "no", "unsure"):
        return "yes", "gate gave no verdict"
    return verdict, str(data.get("why") or "")[:200]


async def booking_gate_node(state: MessageState, *, bookings, reasoner, settings,
                            trace: Trace) -> dict:
    tid = state["trace_id"]
    if bookings is None or not getattr(settings, "booking_enabled", False):
        return {"booking_route": "resolve", "booking_thread": None, "booking_heard": None}
    thread = bookings.open_for(state.get("chat_key"), state.get("alt_key"))
    base = {"booking_thread": thread, "booking_heard": None}
    if thread is None or state.get("trigger") == "tag" or state.get("pending_action"):
        return {**base, "booking_route": "resolve"}

    verdict, why = await about_booking(state, thread, reasoner, settings)
    heard = {"verdict": verdict, "why": why}
    trace.code(tid, node="booking_gate", loop_id=state.get("loop_id"),
               thread=thread.get("thread_id"), verdict=verdict, why=why,
               trigger=state.get("trigger"), from_me=bool(state.get("from_me")))
    if verdict == "yes":
        # The rest of the turn is the booking's: its skill, and the request it was opened for.
        return {**base, "booking_heard": heard, "booking_route": "resolve",
                "loop_domain": "booking",
                "called_for": thread.get("called_for") or state.get("called_for")}
    if state.get("trigger") == "window" and state.get("loop_domain") not in (None, "booking"):
        # He tagged her about something else in this chat and that conversation is still going.
        # Not the booking, so it carries on as that conversation would have.
        return {**base, "booking_heard": heard, "booking_route": "resolve"}
    # Not about the booking: say nothing, call nothing. The per-turn fields `act` reads are
    # cleared, as for a message with nothing new, so nothing from an earlier turn is sent again.
    return {**base, "booking_heard": heard, "booking_route": "hold",
            "reply_body": None, "llm_state": "awaiting_answer", "usage": None,
            "latency_ms": None, "provider_request_id": None, "stop_reason": None,
            "tool_calls": [], "error_category": "none", "history_files": []}


def route_after_booking_gate(state: MessageState) -> str:
    return state.get("booking_route") or "resolve"

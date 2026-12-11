"""parse — normalise the Evolution MESSAGES_UPSERT payload.

Returns only the fields it sets (partial update) — never the whole state — so the
`messages` add_messages channel isn't re-appended each node."""
from __future__ import annotations

from ..identity import is_own_message, matched_tag
from ..intent import classify_transcribe
from ..state import MessageState
from ..trace import Trace
from ..whatsapp import (
    audio_seconds, chat_key, chat_kind, contact_cards, extract_text, get_quoted,
    is_audio_message,
)


def parse_node(
    state: MessageState, *, trace: Trace, tags: list[str], owner_name: str, settings
) -> dict:
    raw = state.get("raw") or {}
    data = raw.get("data", raw)
    key = data.get("key") or {}

    from_me = bool(key.get("fromMe"))
    remote_jid = key.get("remoteJid") or ""
    text = extract_text(data.get("message")).strip()
    number = remote_jid.split("@")[0]

    tid = trace.start(number)
    tag = matched_tag(text, tags) if from_me else None

    # Voice-note reply? Capture the quoted audio id, and (when the owner tagged it) decide
    # whether this is a pure transcribe request — the fast lane — with NO model call.
    quoted = get_quoted(data)
    quoted_audio_id = quoted["id"] if (quoted and quoted["has_audio"]) else None
    # A reply to a TEXT message: the context node looks it up for its sender and send time.
    quoted_text_id = (quoted["id"] if (quoted and not quoted["has_audio"] and quoted["text"])
                      else None)
    transcribe_only = False
    if (
        from_me and tag and quoted_audio_id and settings.transcription_enabled
    ):
        transcribe_only = classify_transcribe(
            text, tags, quoted.get("text"),
            threshold=settings.transcribe_fuzzy_threshold,
            on_empty=settings.transcribe_on_empty_reply,
        ) == "transcribe"

    # This message's OWN audio and chat identity — what the automatic path is gated on.
    # `alt_key` is the @lid/phone twin: a 1:1 persists inbound under one JID and outbound under
    # the other, so a rule has to be matchable by either.
    message = data.get("message")
    is_audio = is_audio_message(message)
    ckey = chat_key(remote_jid)
    alt_jid = key.get("remoteJidAlt") or ""
    alt = chat_key(alt_jid)
    cards = contact_cards(message)

    # The chat's PHONE NUMBER, or None — the only identity signal the address book may use.
    # `number` above is a raw JID local part and is NOT a phone: it is the group id in a group, and
    # an opaque @lid under LID addressing (a long digit string whose tail looks enough like a local
    # number to bind a stranger confidently, and then write a learned address onto their card).
    # Only a real @s.whatsapp.net JID qualifies; chat_key strips the :NN device suffix, which the
    # raw split does not. Groups and LID-only chats resolve to None, and None means "ask".
    phone = None
    if remote_jid.endswith("@s.whatsapp.net"):
        phone = ckey
    elif alt_jid.endswith("@s.whatsapp.net"):
        phone = alt

    trace.code(
        tid, node="parse", chat=remote_jid, from_me=from_me,
        is_own=is_own_message(text, owner_name), tag=tag, text_preview=text[:80],
        quoted_audio=bool(quoted_audio_id), quoted_text=bool(quoted_text_id),
        transcribe_only=transcribe_only,
        is_audio=is_audio, cards=len(cards),
    )

    return {
        "trace_id": tid,
        "from_me": from_me,
        "remote_jid": remote_jid,
        "msg_id": key.get("id"),
        "text": text,
        "push_name": data.get("pushName"),
        "number": number,
        "phone": phone,
        "ts": int(data.get("messageTimestamp") or 0),
        "is_own": is_own_message(text, owner_name),
        "tag": tag,
        "quoted_audio_id": quoted_audio_id,
        "quoted_text_id": quoted_text_id,
        "quoted_text": quoted["text"] if quoted_text_id else None,
        "transcribe_only": transcribe_only,
        "is_audio": is_audio,
        "audio_seconds": audio_seconds(message),
        "chat_key": ckey,
        "alt_key": alt or None,
        "alt_jid": alt_jid or None,
        "chat_kind": chat_kind(remote_jid),
        "is_self_chat": bool(settings.owner_key) and ckey == settings.owner_key,
        "contact_cards": cards,
        "error_category": "none",
    }

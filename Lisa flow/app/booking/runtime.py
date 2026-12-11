"""What a booking does outside a turn: tell him, in his chat with himself, when nobody answered.

One line, once, when the sweeper closes a booking whose wait ran out (booking/store.py). She never
writes to the other person again on her own: chasing is his call."""
from __future__ import annotations

import logging
from datetime import datetime

from ..clients.evolution import send_target
from ..identity import frame
from ..zones import zone_of

log = logging.getLogger("mary.booking")

_NOTE = {
    "pt": "Sobre a reunião com {who}: não tive resposta aos horários que ofereci em {when}, então "
          "encerrei o pedido. Se quiser, me chame de novo naquela conversa.",
    "en": "About the meeting with {who}: I had no answer to the times I offered on {when}, so I "
          "closed the request. Tag me in that chat again if you want.",
    "es": "Sobre la reunión con {who}: no tuve respuesta a los horarios que ofrecí el {when}, así "
          "que cerré el pedido. Si quieres, llámame de nuevo en esa conversación.",
}
_GROUP = {"pt": "o grupo", "en": "the group", "es": "el grupo"}
_SOMEONE = {"pt": "a outra pessoa", "en": "the other person", "es": "la otra persona"}


def expiry_note(thread: dict, settings) -> tuple[str, str]:
    """(text, lang) of the line he gets."""
    lang = (thread.get("lang") or "pt")[:2].lower()
    if lang not in _NOTE:
        lang = "en"
    who = thread.get("counterpart") or (
        _GROUP[lang] if thread.get("chat_kind") == "group" else _SOMEONE[lang])
    zone = zone_of(settings.calendar_timezone)
    when = datetime.fromtimestamp(float(thread.get("offered_at") or thread.get("opened_at") or 0),
                                  zone)
    return _NOTE[lang].format(who=who, when=f"{when:%d/%m}"), lang


def owner_note_sender(deps):
    """async fn(thread) for Bookings.on_expired: the line, framed as hers, into his own chat."""
    async def send(thread: dict) -> None:
        s = deps.settings
        owner_jid = s.owner_jid
        if not owner_jid:
            log.warning("booking expired with no owner jid to tell")
            return
        text, lang = expiry_note(thread, s)
        sent_id = await deps.evolution.send_text(send_target(owner_jid), frame(text, s.owner_name, lang))
        if sent_id and deps.echoes is not None:
            deps.echoes.record(owner_jid, sent_id)  # never read back as his own message
        log.info('{"booking":"expired_note","thread":"%s","sent":%s}',
                 thread.get("thread_id"), "true" if sent_id else "false")
    return send

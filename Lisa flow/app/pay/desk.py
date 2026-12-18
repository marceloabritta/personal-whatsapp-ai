"""The payments desk — everything a payment does outside a turn. No model is called here.

  - sends the request to the bank's chat, as his own message (the bank's bot reads it);
  - reads what the bank answers, while the dispatcher holds that chat for her:
      its summary    checked against what she asked. A different amount or key, and he is warned
                     in his own chat before he presses Confirmar.
      "informe o valor" / "informe a chave"   answered with the amount or the key, once each.
      a refusal      (over the channel's limit, cancelled by him) closes the payment, quietly:
                     the bank has just told him so itself.
      the receipt    its image forwarded to the chat he called her in, under her own header and
                     line, with her short account of how the amount was reached.
  - writes to him, in his chat with himself, when she needs an answer or something went wrong;
  - closes what ran out of time.

What it never does: press the bank's Confirmar, or touch its password prompt. Those are his, and
they are the reason she may ask the bank at all without a card of her own first.

A receipt is forwarded only when its amount is the one she asked for. A pix he makes himself while
she waits on another is his own business, and must not land in someone's chat."""
from __future__ import annotations

import asyncio
import logging

from ..clients.evolution import send_target
from ..identity import frame, is_own_message
from ..whatsapp import chat_key
from . import bank

log = logging.getLogger("mary.pay.desk")


def _lang(code: str | None) -> str:
    return "pt" if (code or "pt").lower().startswith("pt") else "en"


_T = {
    "from_chat": {"pt": "Pagamento pedido na conversa com {who}:", "en": "Payment asked in the chat with {who}:"},
    "from_group": {"pt": "Pagamento pedido em um grupo:", "en": "Payment asked in a group:"},
    "mismatch_amount": {
        "pt": "Atenção: pedi ao banco {asked} e ele entendeu {got}. Não confirme: cancele lá e me chame de novo.",
        "en": "Careful: I asked the bank for {asked} and it understood {got}. Do not confirm: cancel there and call me again."},
    "mismatch_key": {
        "pt": "Atenção: o banco mostra a chave {got}, e eu pedi {asked}. Não confirme: cancele lá e me chame de novo.",
        "en": "Careful: the bank shows the key {got}, and I asked for {asked}. Do not confirm: cancel there and call me again."},
    "odd_receipt": {
        "pt": "Chegou um comprovante de {got}, mas o pagamento que pedi era de {asked}. Não encaminhei.",
        "en": "A receipt for {got} arrived, but the payment I asked for was {asked}. I did not forward it."},
    "forward_failed": {
        "pt": "O pix de {asked} saiu, mas não consegui encaminhar o comprovante{to}. Encaminhe você, por favor.",
        "en": "The {asked} pix went through, but I could not forward the receipt{to}. Please forward it yourself."},
    "bank_failed": {
        "pt": "Não consegui mandar o pedido de pix de {asked} ao banco. Nada foi feito.",
        "en": "I could not send the {asked} pix request to the bank. Nothing was done."},
    "expired_requested": {
        "pt": "O pedido de pix de {asked}{to} ficou sem comprovante e eu parei de esperar. Se você pagar depois, encaminhe o comprovante você.",
        "en": "The {asked} pix request{to} got no receipt and I stopped waiting. If you pay later, forward the receipt yourself."},
    "expired_asking": {
        "pt": "Fiquei sem a sua resposta sobre o pagamento{to} e encerrei o pedido. Me chame de novo naquela conversa.",
        "en": "I had no answer from you about the payment{to}, so I closed the request. Call me again in that chat."},
    "to": {"pt": " para {who}", "en": " to {who}"},
}
# The line over a forwarded receipt, in the language of the chat it goes to.
_RECEIPT = {"pt": "Aqui está o comprovante do pix.", "en": "Here is the pix receipt.",
            "es": "Aquí está el comprobante del pix.",
}


def card_for(directory, origin: dict, key: str | None, payee: str | None) -> dict | None:
    """The contact card a pix key belongs on, or None.

    Only the person of a one-to-one chat, and only when the name the money goes to (the bank's,
    once it has said; the conversation's before that) starts like theirs: he also pays other people
    from a chat (the supplier his wife sent a quote from), and their key must not land on her card.
    A copia-e-cola is a one-time code, never a key to keep."""
    o = origin or {}
    if directory is None or o.get("self") or o.get("kind") == "group" or not o.get("phone"):
        return None
    if not key or bank.key_kind(key) in (None, "copy_paste"):
        return None
    card = directory.chat_partner(o["phone"])
    if card is None:
        return None
    paid = bank.first_name(payee)
    theirs = {bank.first_name(n) for n in (card.get("name"), o.get("name"),
                                           *(card.get("nicknames") or []))}
    return card if paid and paid in theirs - {""} else None


class PayDesk:
    def __init__(self, payments, evolution, echoes, settings) -> None:
        self.payments = payments
        self.evolution = evolution
        self.echoes = echoes
        self.s = settings
        self._lock = asyncio.Lock()
        self.retry_pause = 1.5  # seconds before a receipt's download is tried again
        self._seen: list[str] = []
        self._lids_asked = False
        self.directory = None  # the address book (app/directory.py), attached in deps when on
        self._bank_keys = {chat_key(settings.pay_bank_jid)} - {""}
        if settings.pay_bank_lid:
            self._bank_keys.add(chat_key(settings.pay_bank_lid))
        self._sync_jids()

    # --- who is who ----------------------------------------------------------------------------
    def _sync_jids(self, owner_lid: str | None = None) -> None:
        s = self.s
        bank = [s.pay_bank_jid] + [f"{k}@lid" for k in sorted(self._bank_keys)
                                   if k != chat_key(s.pay_bank_jid)]
        # His own id may only be known after boot (settings.owner_jid is filled in the lifespan),
        # so this is read again every time rather than once at construction.
        mine = [s.owner_jid] + ([f"{owner_lid}@lid"] if owner_lid else [])
        self.payments.bank_jids = [j for j in dict.fromkeys(bank) if j]
        self.payments.self_jids = [j for j in dict.fromkeys(
            [*mine, *self.payments.self_jids]) if j]

    async def learn_lids(self) -> None:
        """The hidden ids (@lid) of the bank's chat and of his own. WhatsApp delivers both chats
        under them, and the dispatcher holds a chat by the id a message arrives with. Asked of
        Evolution once; a miss is asked again on the next payment."""
        self._sync_jids()
        if self._lids_asked:
            return
        try:
            bank_lid = None
            if len(self._bank_keys) < 2:
                bank_lid = await self.evolution.lid_twin(self.s.pay_bank_jid)
                if bank_lid:
                    self._bank_keys.add(bank_lid)
            owner_lid = await self.evolution.lid_twin(self.s.owner_jid) if self.s.owner_jid else None
            self._sync_jids(owner_lid)
            self._lids_asked = len(self._bank_keys) >= 2 and bool(owner_lid)
        except Exception as exc:  # an id not learned costs a held chat, never the turn
            log.warning("pay: could not learn hidden ids (%s)", type(exc).__name__)

    def is_bank_chat(self, key: dict | None) -> bool:
        k = key or {}
        return bool(self._bank_keys & {chat_key(k.get("remoteJid")), chat_key(k.get("remoteJidAlt"))})

    def is_self_chat(self, key: dict | None) -> bool:
        k = key or {}
        owner = self.s.owner_key
        return bool(owner) and owner in {chat_key(k.get("remoteJid")), chat_key(k.get("remoteJidAlt"))}

    # --- sending -------------------------------------------------------------------------------
    def _echo(self, jids: list, sent_id: str | None) -> None:
        if sent_id and self.echoes is not None:
            for j in dict.fromkeys(j for j in jids if j):
                self.echoes.record(j, sent_id)

    async def send_to_bank(self, text: str) -> str | None:
        """One message into the bank's chat, raw: its bot reads it as his. The id on success, ""
        when sent with no id back, None on failure."""
        await self.learn_lids()
        sent_id = await self.evolution.send_text(send_target(self.s.pay_bank_jid), text)
        self._echo(self.payments.bank_jids, sent_id)
        return sent_id

    async def note(self, text: str, lang: str | None = None) -> bool:
        """One message to him, in his chat with himself, under her header."""
        owner_jid = self.s.owner_jid
        if not owner_jid:
            log.warning("pay: no owner jid to write to")
            return False
        sent_id = await self.evolution.send_text(
            send_target(owner_jid), frame(text, self.s.owner_name, _lang(lang)))
        self._echo(self.payments.self_jids or [owner_jid], sent_id)
        return sent_id is not None

    def where(self, record: dict) -> str:
        """The line that says which chat a payment was asked in, or "" for his own chat."""
        o, lang = record.get("origin") or {}, _lang(record.get("lang"))
        if o.get("self"):
            return ""
        if o.get("kind") == "group":
            return _T["from_group"][lang]
        return _T["from_chat"][lang].format(who=o["name"]) if o.get("name") else ""

    def _to(self, record: dict) -> str:
        o, lang = record.get("origin") or {}, _lang(record.get("lang"))
        return _T["to"][lang].format(who=o["name"]) if o.get("name") and not o.get("self") else ""

    async def say(self, record: dict, which: str, **kw) -> bool:
        lang = _lang(record.get("lang"))
        text = _T[which][lang].format(asked=bank.fmt_brl(record.get("amount")),
                                      to=self._to(record), **kw)
        return await self.note(text, lang)

    async def ask_owner(self, record: dict) -> bool:
        """Her question, with the chat it is about on the line above it."""
        head = self.where(record)
        text = f"{head}\n{record.get('question') or ''}".strip()
        return await self.note(text, record.get("lang"))

    # --- the bank's chat -----------------------------------------------------------------------
    async def handle_bank(self, body: dict) -> str:
        """One message from the bank's chat. Returns what was done with it, for the log and the
        tests. Never raises."""
        try:
            async with self._lock:
                out = await self._handle(body)
        except Exception as exc:
            log.warning("pay: bank message failed: %s", exc)
            out = "error"
        log.info('{"pay":"bank_message","did":"%s"}', out)
        return out

    async def _handle(self, body: dict) -> str:
        data = body.get("data") or body
        key = data.get("key") or {}
        if key.get("fromMe"):
            return "own"  # his Confirmar, his password, her own request coming back
        msg_id = key.get("id")
        if msg_id:
            if msg_id in self._seen:
                return "seen"
            self._seen = [*self._seen, msg_id][-200:]
        waiting = self.payments.requested()
        if not waiting:
            return "nothing_waiting"
        read = bank.read_bank(data.get("message"))
        if is_own_message(read["text"], self.s.owner_name):
            return "own"
        if read["kind"] == "card":
            return await self._card(read, waiting)
        if read["kind"] == "ask_amount":
            return await self._ask_amount(waiting)
        if read["kind"] == "ask_key":
            return await self._ask_key(waiting)
        if read["kind"] == "refused":
            await self.payments.close(waiting[-1]["pay_id"], "failed", reason="bank_refused",
                                      bank_said=read["text"][:300])
            return "refused"
        if read["kind"] == "receipt":
            return await self._receipt(read, msg_id, data.get("message") or {}, waiting)
        return "other"

    async def _card(self, read: dict, waiting: list[dict]) -> str:
        """The bank's summary of what it is about to do. It answers her newest request that has
        no summary yet."""
        p = next((w for w in reversed(waiting) if not w.get("card_amount")), None)
        if p is None:
            # A second summary for a request that already has one: he changed something in the
            # bank's chat himself ("altere o valor para 800"). When that puts right what she had
            # warned him about, the warning is over and the receipt will be forwarded.
            last = waiting[-1]
            if (last.get("mismatch") and read["amount"] == last.get("amount")
                    and bank.same_key(read["key"], last.get("pix_key")) is not False):
                await self.payments.update(last["pay_id"], mismatch=None,
                                           card_amount=read["amount"], bank_payee=read["payee"])
                return "card_corrected"
            return "card_unasked"
        fields = {"card_amount": read["amount"], "bank_payee": read["payee"]}
        keys_match = bank.same_key(read["key"], p.get("pix_key"))
        if p.get("amount") is None and keys_match is not False:
            # A code that carries no amount: the bank's reading of it is the amount.
            fields["amount"] = read["amount"]
        await self.payments.update(p["pay_id"], **fields)
        if p.get("amount") is not None and read["amount"] != p["amount"]:
            await self.payments.update(p["pay_id"], mismatch="amount")
            await self.say(p, "mismatch_amount", got=bank.fmt_brl(read["amount"]))
            return "card_mismatch_amount"
        if keys_match is False:
            await self.payments.update(p["pay_id"], mismatch="key")
            lang = _lang(p.get("lang"))
            await self.note(_T["mismatch_key"][lang].format(got=read["key"], asked=p.get("pix_key")),
                            lang)
            return "card_mismatch_key"
        return "card_ok"

    async def _ask_amount(self, waiting: list[dict]) -> str:
        p = next((w for w in reversed(waiting)
                  if w.get("amount") is not None and not w.get("amount_sent")), None)
        if p is None:
            return "ask_amount_unanswered"
        sent = await self.send_to_bank(bank.bank_amount(p["amount"]))
        await self.payments.update(p["pay_id"], amount_sent=True)
        return "amount_sent" if sent is not None else "amount_failed"

    async def _ask_key(self, waiting: list[dict]) -> str:
        p = next((w for w in reversed(waiting) if w.get("pix_key") and not w.get("key_sent")), None)
        if p is None:
            return "ask_key_unanswered"
        sent = await self.send_to_bank(bank.clean_key(p["pix_key"]))
        await self.payments.update(p["pay_id"], key_sent=True)
        return "key_sent" if sent is not None else "key_failed"

    async def _receipt(self, read: dict, msg_id: str | None, message: dict,
                       waiting: list[dict]) -> str:
        """The receipt: to the chat he called her in, when it is for the amount she asked."""
        amount = read["amount"]
        p = next((w for w in waiting if amount is not None and w.get("amount") == amount
                  and w.get("mismatch") is None), None)
        if p is None:
            if len(waiting) == 1 and waiting[0].get("card_amount") and not waiting[0].get("odd_told"):
                await self.payments.update(waiting[0]["pay_id"], odd_told=True)
                await self.say(waiting[0], "odd_receipt", got=bank.fmt_brl(amount))
                return "receipt_other_amount"
            return "receipt_unmatched"
        origin = p.get("origin") or {}
        ok = await self._forward(msg_id, message, self.receipt_caption(p), origin)
        await self.payments.close(p["pay_id"], "done", reason="receipt",
                                  bank_payee=read["payee"] or p.get("bank_payee"),
                                  receipt_id=msg_id, forwarded=ok)
        await self.save_keys()
        if not ok:
            await self.say(p, "forward_failed")
            return "receipt_not_forwarded"
        return "receipt_forwarded"

    def receipt_caption(self, p: dict) -> str:
        """What goes under the receipt in the chat he called her in: her header, one plain line,
        and her short account of how the amount was reached when there was one to give. Not the
        bank's own caption: that is written to him, not to the person he paid."""
        code = (p.get("origin_lang") or p.get("lang") or "pt")[:2].lower()
        line = _RECEIPT.get(code, _RECEIPT["en"])
        note = (p.get("note") or "").strip()
        return frame(f"{line}\n{note}" if note else line, self.s.owner_name, code)

    async def _forward(self, msg_id: str | None, message: dict, caption: str,
                       origin: dict) -> bool:
        """The bank's image into the chat he asked in, under `caption`."""
        if not msg_id or not origin.get("jid"):
            return False
        node = message.get("imageMessage") or message.get("documentMessage") or {}
        is_image = "imageMessage" in message
        for attempt in (1, 2):
            media = await self.evolution.get_media_base64(msg_id)
            if media and media.get("base64"):
                break
            await asyncio.sleep(self.retry_pause * attempt)
        else:
            return False
        mime = node.get("mimetype") or media.get("mimetype") or "image/jpeg"
        sent_id = await self.evolution.send_media_id(
            send_target(origin["jid"], origin.get("phone")),
            mediatype="image" if is_image else "document", mimetype=mime,
            media_b64=media["base64"],
            filename=node.get("fileName") or ("comprovante.jpg" if is_image else "comprovante.pdf"),
            caption=caption)
        self._echo([origin.get("jid"), origin.get("alt_jid")], sent_id)
        return sent_id is not None

    # --- the key, on the payee's contact card ---------------------------------------------------
    def card_for(self, p: dict) -> dict | None:
        return card_for(self.directory, p.get("origin") or {}, p.get("pix_key"),
                        p.get("bank_payee") or p.get("payee"))

    async def save_keys(self) -> None:
        """Every paid key not yet settled goes on its person's card (or is marked as nobody's).
        Run after a receipt and on every sweep, so a card that was not readable then (the address
        book still loading, Google away) gets its key on a later pass. A week, then it is left."""
        d = self.directory
        if d is None or not d.ready:
            return
        for p in self.payments.done_since(self.payments.clock() - 7 * 86400):
            if p.get("card_saved") is not None:
                continue
            card = self.card_for(p)
            if card is None:
                await self.payments.update(p["pay_id"], card_saved="nobody")
                continue
            try:
                did = await d.remember_pix(card["resource_name"], p["pix_key"])
            except Exception as exc:
                log.warning("pay: pix key not saved on the card (%s)", type(exc).__name__)
                tries = int(p.get("card_tries") or 0) + 1
                await self.payments.update(p["pay_id"], card_tries=tries,
                                           **({"card_saved": "failed"} if tries >= 5 else {}))
                continue
            await self.payments.update(p["pay_id"], card_saved={
                "saved": "yes", "same": "yes", "kept": "kept"}.get(did, "failed"))
            log.info('{"pay":"key_on_card","did":"%s"}', did)

    # --- the sweeper's note --------------------------------------------------------------------
    async def on_expired(self, record: dict) -> None:
        which = "expired_asking" if record.get("was") == "asking" else "expired_requested"
        await self.say(record, which)

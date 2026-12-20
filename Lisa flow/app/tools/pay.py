"""The pay skill's handler: ask the bank for a pix, ask him what is missing, or let a request go.

Built from settings alone like every handler; deps attaches the payments record (`payments`) and
the desk that writes to the bank and to him (`desk`).

The model says what it worked out. Code decides whether that is enough to ask the bank:

  - the key must be a pix key at all, and must be WRITTEN in what she read (the chat, his answer),
    or be on that person's contact card, or be a key he has paid from that chat before, or be
    the phone number of the one-to-one chat he called her in ("o pix dele é esse número"), or
    the phone number of the person the payment names, off their contact card or the group. A key
    she saw only in a picture, or half remembered, becomes a question to him instead of a
    request to the bank.
  - the amount must be plain digits, unless a copia-e-cola code carries its own.

Anything short of that turns `send` into `ask`, here, in code. Every result is ok: nothing this
skill does is ever said in the chat he called her in, so there is nothing for a read-back to
tell the people there."""
from __future__ import annotations

import logging

from ..pay import bank
from ..pay.desk import card_for
from .base import ActionResult

log = logging.getLogger("mary.pay.tool")

_Q = {
    "no_key": {"pt": "Qual é a chave pix para esse pagamento{of}?",
               "en": "What is the pix key for this payment{of}?"},
    "bad_key": {"pt": "\"{key}\" não parece uma chave pix (CPF, CNPJ, telefone, e-mail, chave "
                      "aleatória ou copia e cola). Qual é a chave{of}?",
                "en": "\"{key}\" does not look like a pix key (CPF, CNPJ, phone, email, random "
                      "key or a copy-and-paste code). What is the key{of}?"},
    "no_amount": {"pt": "Qual o valor do pix para a chave {key}?",
                  "en": "How much is the pix to the key {key}?"},
    "confirm_key": {"pt": "Entendi a chave pix {key}{of}, mas ela não está escrita na conversa. "
                          "Está certa? Responda \"sim\" ou me mande a chave.",
                    "en": "I read the pix key {key}{of}, but it is not written in the chat. Is it "
                          "right? Answer \"yes\" or send me the key."},
    "what": {"pt": "O que devo pagar: qual o valor e qual a chave pix?",
             "en": "What should I pay: how much, and to which pix key?"},
    "of": {"pt": " de {amount}", "en": " of {amount}"},
}


def _lang(code: str | None) -> str:
    return "pt" if (code or "pt").lower().startswith("pt") else "en"


def _ok(summary: str, **data) -> ActionResult:
    return {"ok": True, "summary": summary, "data": data or {}}


def card_keys(directory, origin: dict) -> list:
    """The pix keys on the contact card of the person a one-to-one chat is with."""
    if directory is None or not origin or origin.get("self") or origin.get("kind") == "group" \
            or not origin.get("phone"):
        return []
    card = directory.chat_partner(origin["phone"])
    return list((card or {}).get("pix") or [])


def chat_phone_key(origin: dict | None) -> str | None:
    """The phone number of the person a one-to-one chat is with, as a pix key. None in a group,
    in his own chat, and for a chat known only by a hidden id."""
    o = origin or {}
    if o.get("self") or o.get("kind") == "group":
        return None
    return bank.phone_key(o.get("phone"))


def named_phone_key(directory, origin: dict | None, key: str, payee: str | None) -> str | None:
    """`key` in the bank's form, when it is the phone number of the person `payee` names: someone
    who writes in the group he called her in under that name, or the one contact card that has
    the number and answers to the name. None otherwise: a number alone proves nothing."""
    want = bank.phone_key(key)
    # The first real word of the name: a shared surname is not the same person, and "o Caio"
    # is Caio.
    first = next((w for w in bank._fold(payee).replace(".", " ").split()
                  if len(w) >= 3 and w.isalnum()), "")
    if want is None or not first:
        return None
    for p in (origin or {}).get("people") or []:
        if bank.phone_key(p.get("phone")) == want and first in bank.name_words(p.get("name")):
            return want
    if directory is not None and directory.phone_owner("+55" + want, payee) is not None:
        return want
    return None


class PayService:
    """Local tool handler for the `pay` domain."""

    def __init__(self, settings) -> None:
        self.s = settings
        self.payments = None   # pay.store.Payments, attached in deps
        self.desk = None       # pay.desk.PayDesk, attached in deps
        self.directory = None  # the address book, attached in deps when contacts are on

    async def run(self, verb: str, inputs: dict) -> ActionResult:
        if self.payments is None or self.desk is None:
            return {"ok": False, "error": "unavailable", "summary": "Payments are not set up."}
        if not inputs.get("_owner"):
            # Only his own message asks for a payment. Someone else speaking while a window is
            # open changes nothing and is told nothing.
            return _ok("Ignored: only his own message can ask for a payment.")
        try:
            if verb == "send":
                return await self._send(inputs)
            if verb == "ask":
                return await self._ask_verb(inputs)
            if verb == "drop":
                return await self._drop(inputs)
        except Exception as exc:  # never raise into the graph
            log.exception("pay.%s failed", verb)
            return {"ok": False, "error": "internal", "summary": f"pay.{verb} failed: {type(exc).__name__}"}
        return {"ok": False, "error": "validation", "summary": f"Unknown pay verb: {verb}."}

    # --- shared --------------------------------------------------------------------------------
    def _origin(self, inputs: dict) -> dict:
        chat = dict(inputs.get("_chat") or {})
        owner = self.s.owner_key
        chat["self"] = bool(owner) and owner in (chat.get("key"), chat.get("alt_key"))
        return chat

    def _record(self, inputs: dict, origin: dict) -> dict | None:
        """The open request this turn answers: only in his own chat, and only when the model
        says this turn is that answer."""
        if inputs.get("open_request") and origin.get("self"):
            return self.payments.asking()
        return None

    async def _ask(self, inputs: dict, origin: dict, record: dict | None, question: str, *,
                   amount: int | None, key: str | None, payee: str | None, why: str | None) -> ActionResult:
        await self.desk.learn_lids()
        rec = await self.payments.ask(
            origin=(record or {}).get("origin") or origin, question=question, amount=amount,
            pix_key=key, payee=payee, why=why, excerpt=inputs.get("_said"),
            loop_id=inputs.get("_loop_id"), lang=inputs.get("_lang"), record=record)
        sent = await self.desk.ask_owner(rec)
        return _ok("Asked him in his chat with himself; waiting for his answer there."
                   if sent else "Could not reach his chat with himself to ask.",
                   pay_id=rec["pay_id"], asked=True)

    def _code_question(self, which: str, lang: str | None, *, key: str = "",
                       amount: int | None = None) -> str:
        lg = _lang(lang)
        of = _Q["of"][lg].format(amount=bank.fmt_brl(amount)) if amount is not None else ""
        return _Q[which][lg].format(key=key, of=of)

    async def _learn(self, origin: dict, key: str | None, payee: str | None, said: str) -> str | None:
        """A key the conversation gave for the person of the chat goes on their contact card, as
        an email would: only when it is written in what was said (theirs, or his answer), and only
        when the card has none yet. Best-effort and never in the way of the payment."""
        if not key or not bank.key_in_text(key, said):
            return None
        card = card_for(self.directory, origin, key, payee)
        if card is None:
            return None
        try:
            did = await self.directory.remember_pix(card["resource_name"], bank.clean_key(key))
        except Exception as exc:
            log.warning("pay: key not learned (%s)", type(exc).__name__)
            return "failed"
        log.info('{"pay":"key_learned","did":"%s"}', did)
        return did

    # --- send ----------------------------------------------------------------------------------
    async def _send(self, inputs: dict) -> ActionResult:
        p, desk = self.payments, self.desk
        origin = self._origin(inputs)
        record = self._record(inputs, origin)
        if record is not None:
            origin = record.get("origin") or origin
        lang = inputs.get("_lang") or (record or {}).get("lang")
        payee = (inputs.get("payee") or "").strip() or (record or {}).get("payee")
        why = (inputs.get("why") or "").strip() or None
        raw_key = (inputs.get("pix_key") or "").strip() or (record or {}).get("pix_key") or ""
        amount = bank.parse_amount(inputs.get("amount"))
        if amount is None and record is not None:
            amount = record.get("amount")

        async def ask(which: str, key: str | None = raw_key or None) -> ActionResult:
            return await self._ask(
                inputs, origin, record,
                self._code_question(which, lang, key=key or "", amount=amount),
                amount=amount, key=key, payee=payee, why=why)

        kind = bank.key_kind(raw_key)
        if not raw_key:
            return await ask("no_key")
        if kind is None:
            return await ask("bad_key")
        key = bank.clean_key(raw_key)
        if kind == "copy_paste":
            amount = bank.emv_amount(key) or amount  # what the code carries is what will be paid
        elif amount is None:
            return await ask("no_amount", key)

        said = "\n".join(t for t in (inputs.get("_said"), (record or {}).get("excerpt")) if t)
        known = [k["pix_key"] for k in p.known_keys(origin.get("key"), origin.get("alt_key"))]
        known += card_keys(self.directory, origin)
        # "O pix dele é esse número": the number of a one-to-one chat is written nowhere in it,
        # and it is the one number code knows for certain is that person's. It goes to the bank
        # in the form the bank reads, whatever spelling she gave it.
        chat_phone = chat_phone_key(origin)
        if chat_phone and kind in ("cpf_or_phone", "phone") and bank.is_phone_key(key, chat_phone):
            key = chat_phone
        # "O pix do Caio é o celular dele", in a group or in his own chat: the number of the
        # person the payment names, off their contact card or off the group they write in.
        named = None
        if kind in ("cpf_or_phone", "phone") and key != chat_phone:
            named = named_phone_key(self.directory, origin, key, payee)
            key = named or key
        grounded = (bank.key_in_text(key, said)
                    or (chat_phone is not None and key == chat_phone)
                    or named is not None
                    or any(bank.same_key(key, k) for k in known)
                    # The key her own question showed him, on the turn he answers it.
                    or (record is not None and bank.same_key(key, record.get("pix_key")) is True))
        if not grounded:
            return await ask("confirm_key", key)

        learned = await self._learn(origin, key, payee, said)

        if p.recent_twin(origin, key, amount) is not None:
            return _ok("The bank was already asked for this a moment ago; nothing more was sent.")

        text = bank.request_text(key, amount)
        sent_id = await desk.send_to_bank(text)
        if sent_id is None:
            if record is not None:
                await p.close(record["pay_id"], "failed", reason="bank_unreachable")
            await desk.say({"origin": origin, "amount": amount, "lang": lang}, "bank_failed")
            return _ok("The bank's chat could not be reached; he was told, nothing was done.")
        rec = await p.request(origin=origin, amount=amount, pix_key=key, payee=payee, why=why,
                              note=bank.clean_note(inputs.get("note"), key),
                              loop_id=inputs.get("_loop_id"), lang=lang,
                              bank_msg_id=sent_id or None, text=text, record=record)
        if learned == "saved":
            await p.update(rec["pay_id"], card_saved="yes")
        return _ok(f"Asked the bank for a pix of {bank.fmt_brl(amount)}. He confirms it in the "
                   f"bank's chat; the receipt is forwarded when it comes.",
                   pay_id=rec["pay_id"], requested=True, learned=learned)

    # --- ask -----------------------------------------------------------------------------------
    async def _ask_verb(self, inputs: dict) -> ActionResult:
        origin = self._origin(inputs)
        record = self._record(inputs, origin)
        question = " ".join((inputs.get("question") or "").split()) \
            or self._code_question("what", inputs.get("_lang"))
        amount = bank.parse_amount(inputs.get("amount"))
        if amount is None and record is not None:
            amount = record.get("amount")
        key = (inputs.get("pix_key") or "").strip() or (record or {}).get("pix_key")
        payee = (inputs.get("payee") or "").strip() or (record or {}).get("payee")
        if key and bank.key_kind(key) not in (None, "copy_paste"):
            said = "\n".join(t for t in (inputs.get("_said"), (record or {}).get("excerpt")) if t)
            await self._learn((record or {}).get("origin") or origin, key, payee, said)
        return await self._ask(inputs, origin, record, question[:600], amount=amount, key=key,
                               payee=payee, why=(inputs.get("why") or "").strip() or None)

    # --- drop ----------------------------------------------------------------------------------
    async def _drop(self, inputs: dict) -> ActionResult:
        origin = self._origin(inputs)
        record = self._record(inputs, origin)
        if record is None:
            return _ok("There was no open payment request to drop.")
        await self.payments.close(record["pay_id"], "dropped",
                                  reason=(inputs.get("reason") or "owner")[:200])
        return _ok("The payment request was dropped.", dropped=True)

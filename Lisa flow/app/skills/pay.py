"""The pay skill — "@lisa pay this".

He is asked for money in a chat and tags her there. She reads the conversation and works out two
things: how much, and the pix key it goes to. Then:

  sure of both   `pay.send`: the system asks his bank's WhatsApp assistant to start the pix. The
                 bank shows him its own summary; he presses Confirmar and types his password. The
                 receipt the bank sends is forwarded to the chat he tagged her in.
  not sure       `pay.ask`: her question goes to his chat with himself, never to the chat he
                 called her in. His answer there finishes the request (`open_request`).

Who decides what:
  - WORKING OUT the amount and the key is hers: "send half today" under a list of expenses is
    arithmetic and reading, and no rule writes that down.
  - Code keeps the hard lines (tools/pay.py): a key must be written in what she read, an amount
    must be plain, and anything less becomes a question to him.
  - PERMISSION is the bank's own step. She can ask the bank for a pix; only he can confirm one.

She never speaks about a payment in a chat with other people: `pay_revise` turns anything she
would have said there into a question in his own chat."""
from __future__ import annotations

import re
from datetime import datetime

from ..pay import bank
from ..state import HANDOFF_MARK
from ..zones import zone_of
from .base import Skill
from .calendar import _normalize
from .render import Programmatic

# --- routing ------------------------------------------------------------------------------
#
# Phrases, not words: "pagamento" and "pix" turn up in meetings to be booked and questions to be
# looked up ("quanto paga o INSS?"). What routes here with no model call is the plain ORDER to
# pay; anything looser ("paga os 800 da Bia") is the classifier's to place (skills/router.py).
_PHRASES = (
    # en
    "pay this", "pay that", "pay it", "pay him", "pay her", "pay them",
    "make the payment", "make this payment", "make a payment", "send the pix", "send a pix",
    "send this pix", "do the pix", "make the pix", "wire this", "transfer this",
    # pt
    "paga isso", "paga isto", "paga esse", "paga essa", "paga este", "paga esta", "paga ele",
    "paga ela", "paga ai", "pague isso", "pague esse", "pague essa", "pagar isso", "pagar esse",
    "pagar essa", "pode pagar",
    "faz o pix", "faz um pix", "faz esse pix", "faca o pix", "faca um pix", "fazer o pix",
    "fazer um pix", "manda o pix", "manda um pix", "manda esse pix", "mande o pix", "mande um pix",
    "envia o pix", "envia um pix", "envie o pix", "faz o pagamento", "faz esse pagamento",
    "faca o pagamento", "fazer o pagamento", "fazer esse pagamento", "transfere isso",
    "faz a transferencia", "faz essa transferencia",
    # es
    "paga esto", "paga eso", "haz el pago", "hacer el pago", "haz el pix", "envia el pix",
)
_PHRASES_N = tuple(f" {p} " for p in _PHRASES)


def pay_matcher(text: str) -> str:
    """"yes" | "no" — is he telling her to pay? (programmatic, no model call)."""
    norm = f" {_normalize(text)} "
    return "yes" if any(p in norm for p in _PHRASES_N) else "no"


# --- schemas ------------------------------------------------------------------------------

_STR = {"type": "string"}
_BOOL = {"type": "boolean"}

PAY_TASK_SCHEMAS = {
    "send": {"required": ["amount", "pix_key", "payee", "why", "note", "open_request"],
             "properties": {"amount": _STR, "pix_key": _STR, "payee": _STR, "why": _STR,
                            "note": _STR, "open_request": _BOOL}},
    "ask": {"required": ["question", "amount", "pix_key", "payee", "why", "open_request"],
            "properties": {"question": _STR, "amount": _STR, "pix_key": _STR, "payee": _STR,
                           "why": _STR, "open_request": _BOOL}},
    "drop": {"required": ["reason", "open_request"],
             "properties": {"reason": _STR, "open_request": _BOOL}},
}

DESCRIBE = ("Make a payment for {owner_name}: work out the amount and the pix key from this "
            "conversation, and have his bank's WhatsApp assistant start the pix for him to confirm.")

GUIDANCE = """Paying — {owner_name} told you to make a payment ("pay this", "paga isso", "faz o pix"). You work out exactly two things from the conversation: HOW MUCH, and the PIX KEY it goes to. The system then asks his bank's WhatsApp assistant to start that pix. {owner_name} confirms it there himself, with his password, and the system forwards the bank's receipt to this chat. You cannot move money, and you do not need to check with him before `pay.send`: the bank shows him the amount and who receives it, and nothing is paid until he confirms there.

SILENCE — you never write about a payment in this chat. "message" is null on every turn of this skill: the people here must not read your questions about {owner_name}'s money. Anything you need from him goes in `pay.ask`, which the system delivers to his chat with himself.

1. WHAT TO PAY — the request he is pointing at: the message he replied to, when he replied to one; otherwise the most recent thing in the chat that asks him for money, or what his own words describe ("paga os 800 da Bia", "pay the two lists she sent"). One request, one payment. Images and PDFs are attached after the transcript, but each belongs where its "(image)" or "(PDF)" line sits in it, at the time shown there: a picture from hours or days before is not "this" when something more recent in the chat asks him for money. When the most recent request is followed by another one he has not agreed to, do not add it in on your own: pay what he agreed to, or ask.

2. THE AMOUNT — in reais.
- Written there: use it.
- Arithmetic the conversation leaves no doubt about is yours to do: "manda 50% hoje" under a total of R$ 12.345,60 is 6172.80; two items he was asked for are their sum. Say how you got it in "why".
- HIS SHARE, not everyone's. Money asked of a group is usually split: a price per person ("56,00 pra cada", "R$ 80 por cabeça"), a list of names with what each one owes, a total "dividido por 6". {owner_name} pays his own part: the price for one person, or the line that is his, or the total divided as stated. Never the price times the number of names, never the list's total, unless he says he is paying for everyone or for named others ("paga o meu e o da Ana"). He may be on the list under a nickname you cannot tell apart; that does not change his share. Ask only when the conversation says he owes more than one share and does not say how many.
- When it could be more than one number (two totals, a range, "o resto", another currency, a total and a part and it is unclear which), do not pick: ask.
- Write "amount" as plain digits with a dot and two decimals, no "R$" and no thousands separator: "6172.80", "800.00".

3. THE PIX KEY — a CPF, a CNPJ, a phone number, an email, a random key (like 1b9d6bcd-bbfd-4b2d-9b5d-ab8dfbbd4bed), or a "copia e cola" code (a long string that starts with 000201).
- It must be WRITTEN in this conversation, and it must be plain that it is the key for this payment (the person asking gave it, or said "meu pix é..."). Copy it character for character.
- Or it is listed after these instructions: the key saved on this person's contact card, when the payment is to this person; or a key paid before from this chat, when this payment is plainly to that same payee. With such a key you do not ask for one.
- Or it is the person's own phone number, which is written nowhere in the conversation. The lines after these instructions give the numbers you can know: the number of the chat, in a one-to-one; and the number of anyone {owner_name} named in his message whom this chat or his contacts can place. A number is the key ONLY when {owner_name} or that person says their pix is their phone ("o pix dele é esse número", "meu pix é meu celular", "pix is her number"). Then use it exactly as listed and do not ask for it. When nobody says so, it is not a key: a number being known does not make it one. When the lines give no number for that person, or more than one, or say the name fits several people, ask: say what you found, so his answer is one word.
- A key written in this conversation for this payment wins over a saved one: they may have told him a new one.
- A key the conversation gives for the person of this chat is saved on their contact card by the system, the first time; {owner_name} changes a saved one by asking you for it. Put the key in "pix_key" whenever you have it, in `pay.ask` too.
- A bank account (agência e conta) with no key, a boleto line, a key you only see in a picture and cannot read with certainty, a key from memory: none of these is a key. Ask.
- For a copia e cola code, the code is the key. "amount" is what the conversation says, or "" when it says nothing: the code carries its own.

4. DECIDE
- Sure of both → `pay.send` with "amount", "pix_key", "payee" (who receives it, as the conversation names them), "why" (one line for {owner_name}'s records: where the amount and the key came from) and "note".
- "note" is the one thing of yours the people in the chat he called you in will read: the system sends it under the bank's receipt, after its own line saying the receipt is there. Write how the amount was reached, briefly, one short line per part ("Extras: R$ 9.000,00 (50% de R$ 18.000,00)"), using only figures the people of that chat wrote or that follow from them. In the language of THAT chat. No pix key, nothing {owner_name} told you in private, no greeting, no sign-off. When the amount is simply the one that was asked for, "note" is "".
- Anything missing or in doubt → `pay.ask`. "question": one short message to {owner_name}, in his language, that says what you already have and asks only for what is missing ("O valor é R$ 6.172,80 (50% de R$ 12.345,60). Qual é a chave pix da Ana?"). Put what you do know in "amount", "pix_key" and "payee", and "" where you do not know.
- Never both, and never two payments in one turn.

5. HIS ANSWER — when the lines after these instructions show an OPEN REQUEST, you asked {owner_name} something and are in his chat with himself. If his new message answers it, emit `pay.send` with the complete payment (what was already known plus what he just gave) and "open_request": true; if it still leaves a doubt, `pay.ask` again with "open_request": true; if he calls it off ("deixa", "esquece", "cancela"), `pay.drop` with "open_request": true. A message of his that is not about that payment at all: no action, "message" null. "open_request" is false on every other turn, including a new payment he asks for.

NOT A PAYMENT — when his message is not telling you to pay anything (a question about a payment, a remark), emit no action and keep "message" null.

Set "state" to "close" whenever you emit an action."""


# --- what she read ------------------------------------------------------------------------

_OBSERVATION = re.compile(r"^\[[a-z_]+\.[a-z_]+ (result|not proposed)\]")


def said_text(state: dict) -> str:
    """What the people in this chat wrote this loop: not her own lines' results, not the
    system's. A pix key has to be found in here to be sent to the bank."""
    parts = [state.get("turn_text") or ""]
    for m in state.get("messages") or []:
        if isinstance(m, dict):
            role, content = m.get("role"), m.get("content")
        else:
            role = "assistant" if getattr(m, "type", "") == "ai" else "user"
            content = getattr(m, "content", "")
        if role == "assistant":
            continue
        if isinstance(content, list):
            content = " ".join(b.get("text", "") for b in content if isinstance(b, dict))
        if not isinstance(content, str) or content.startswith(HANDOFF_MARK) \
                or content.startswith("[System check") or _OBSERVATION.match(content):
            continue
        parts.append(content)
    return "\n".join(p for p in parts if p)


def _is_self(state: dict, settings) -> bool:
    """His chat with himself, under either of its ids (it arrives under a hidden one too)."""
    owner = getattr(settings, "owner_key", "") if settings is not None else ""
    return bool(state.get("is_self_chat")) or (
        bool(owner) and owner in (state.get("chat_key"), state.get("alt_key")))


# --- whose number she can know -------------------------------------------------------------

def named_people(text: str, directory, *, phone: str | None = None, people: list | None = None,
                 skip: str | None = None) -> tuple:
    """(found, unsure) for the people `text` names.

    found   [{"name", "where", "keys"}]: someone the room or his contacts can place, with their
            phone number(s) as pix keys. `where` is "chat" (writes in this chat) or "contacts".
    unsure  names that fit more than one person: hers to ask about, never to pick from.

    "O pix do Caio é o celular dele", said in a group or in his own chat, points at a number that
    is in no message. The room is asked first, as everywhere else a name is read: someone who
    writes in this chat under that name, then the address book. `people` is the room
    ([{"phone", "name"}]); `skip` is a key already shown (the one-to-one chat's own number)."""
    words = set(_normalize(text or "").split())
    room = [p for p in (people or []) if (p or {}).get("phone")]
    here = ({bank.phone_key(p["phone"]) for p in room} | {bank.phone_key(phone)}) - {None}
    found: list = []
    unsure: list = []
    taken: set = {skip} if skip else set()

    def add(name, where, keys) -> None:
        keys = [k for k in dict.fromkeys(keys) if k and k not in taken]
        if name and keys:
            taken.update(keys)
            found.append({"name": name, "where": where, "keys": keys})

    if directory is not None:
        for card, why in directory.mentions(text or "", phone=phone,
                                            phones=[p["phone"] for p in room]):
            if why == "name?":
                unsure.append(card.get("name") or "")
            elif why in ("name", "phone+name"):
                keys = [bank.phone_key(n) for n in card.get("phones") or []]
                mine = [k for k in keys if k in here]  # the number they write from, when here
                add(card.get("name"), "chat" if mine else "contacts", mine or keys)

    # People of the room with no card: the name they write under on WhatsApp is all there is.
    by_first: dict = {}
    for p in room:
        first = bank.first_name(p.get("name"))
        if len(first) >= 3 and first in words:
            by_first.setdefault(first, []).append(p)
    for first, same in by_first.items():
        keys = [bank.phone_key(p["phone"]) for p in same]
        if any(k in taken for k in keys):
            continue  # a card already answered for this person
        if len(same) == 1:
            add(same[0].get("name"), "chat", keys)
        else:
            unsure.extend(p.get("name") or "" for p in same)
    return found, [n for n in dict.fromkeys(unsure) if n]


def _people_lines(found: list, unsure: list, owner: str) -> list:
    lines: list = []
    if found:
        lines.append(f"Phone numbers of people {owner} named (a pix key only when the conversation "
                     f"says that person's pix is their phone number):")
        for f in found:
            where = "writes in this chat" if f["where"] == "chat" else f"in {owner}'s contacts"
            more = "" if len(f["keys"]) == 1 else " (more than one number: ask which)"
            lines.append(f"- {f['name']} ({where}): {' or '.join(f['keys'])}{more}")
    if unsure:
        lines.append("A name he used fits more than one person, so their numbers are not "
                     "listed: " + ", ".join(unsure) + ". Ask which one he means.")
    return lines


# --- the per-turn prompt block ------------------------------------------------------------

def _day(ts, zone) -> str:
    try:
        return f"{datetime.fromtimestamp(float(ts), zone):%d/%m/%Y}"
    except (TypeError, ValueError, OSError):
        return "?"


def pay_context(state: dict, ctx: dict):
    """Where she is, the keys he has paid from this chat before, and the request waiting on his
    answer. Pure and synchronous: reads memory only."""
    settings, payments = ctx.get("settings"), ctx.get("payments")
    owner = settings.owner_name
    zone = zone_of(settings.calendar_timezone)
    here_self = _is_self(state, settings)
    if here_self:
        lines = [f"This is {owner}'s chat with himself."]
    elif state.get("chat_kind") == "group":
        lines = ["This chat is a group."]
    else:
        who = state.get("partner_name")
        lines = [f"This chat is one-to-one, between {owner} and {who or 'one other person'}."]
        number = bank.phone_key(state.get("phone"))
        if number:
            lines.append(f"{who or 'This person'}'s phone number (the number of this chat): "
                         f"{number}. A pix key only when the conversation says their pix is "
                         f"their phone number.")
    directory = ctx.get("directory")
    chat_number = None if here_self or state.get("chat_kind") == "group" \
        else bank.phone_key(state.get("phone"))
    tag = getattr(settings, "mary_trigger_tag", "") or ""
    said = state.get("text") or ""
    lines += _people_lines(*named_people(
        said.replace(tag, " ") if tag else said, directory, phone=None if here_self else state.get("phone"),
        people=state.get("participants"), skip=chat_number), owner)
    if payments is None:
        return "\n\n" + "\n".join(lines)

    carded = None
    if directory is not None and not here_self and state.get("chat_kind") != "group":
        card = directory.chat_partner(state.get("phone")) if state.get("phone") else None
        if card and card.get("pix"):
            lines.append(f"Pix key saved on {card.get('name') or 'this person'}'s contact card "
                         f"(the one to use for a payment to this person): "
                         + ", ".join(card["pix"]) + ".")
            carded = card

    known = payments.known_keys(state.get("chat_key"), state.get("alt_key"))
    if carded is not None:
        # The card says which key is this person's. An older key paid to them from this chat is
        # no longer offered beside it; keys paid to OTHER people from here still are.
        theirs = {bank.first_name(n) for n in (carded.get("name"), state.get("partner_name"),
                                               *(carded.get("nicknames") or []))} - {""}
        known = [k for k in known if bank.first_name(k.get("payee")) not in theirs]
    if known and not here_self:
        # The payee on record is the bank's name for the account holder: a full legal name that
        # rarely matches the name of the chat. Left bare, "Ana Paula Teste" read to her as someone
        # other than "Ana Teste" and she asked for a key she already had. Code says when it is
        # the person of this chat.
        who = state.get("partner_name") if state.get("chat_kind") != "group" else None
        lines.append(f"Pix keys {owner} has paid from this chat before:")
        for k in known:
            payee = k.get("payee") or "payee not recorded"
            if who and bank.first_name(payee) == bank.first_name(who):
                payee = f"{who}, the person of this chat (the bank's name for them: {payee})"
            lines.append(f"- {payee}: {k['pix_key']} (last paid {bank.fmt_brl(k.get('amount'))} "
                         f"on {_day(k.get('at'), zone)})")

    ask = payments.asking() if here_self else None
    if ask:
        o = ask.get("origin") or {}
        where = ("his chat with himself" if o.get("self") else
                 "a group" if o.get("kind") == "group" else
                 f"his chat with {o.get('name') or 'another person'}")
        have = [f"amount {bank.fmt_brl(ask['amount'])}" if ask.get("amount") is not None
                else "amount not known",
                f"pix key {ask['pix_key']}" if ask.get("pix_key") else "pix key not known",
                f"payee {ask['payee']}" if ask.get("payee") else "payee not named"]
        lines.append(
            f"OPEN REQUEST — {owner} asked you for a payment in {where}, and you asked him: "
            f"\"{ask.get('question')}\". So far: {'; '.join(have)}.")
        back = [k["pix_key"] for k in payments.known_keys(o.get("key"), o.get("alt_key"))]
        if directory is not None and o.get("phone") and o.get("kind") != "group" and not o.get("self"):
            card = directory.chat_partner(o["phone"])
            back = list(dict.fromkeys([*((card or {}).get("pix") or []), *back]))
        if back:
            lines.append("Keys saved for, or paid before from, that chat: " + ", ".join(back) + ".")
        number = None if o.get("self") or o.get("kind") == "group" else bank.phone_key(o.get("phone"))
        if number:
            lines.append(f"{o.get('name') or 'That person'}'s phone number (the number of that "
                         f"chat): {number}. A pix key only when {owner} or they say their pix is "
                         f"their phone number.")
        # The person that request is for, placed by that chat's room or his contacts: his
        # answer here ("é o celular dele") rarely repeats the name.
        already = {k for ln in lines for k in re.findall(r"\b\d{11}\b", ln)}
        found, unsure = named_people(
            " ".join(t for t in (ask.get("payee"), ask.get("question")) if t), directory,
            phone=None if o.get("self") or o.get("kind") == "group" else o.get("phone"),
            people=o.get("people"), skip=number)
        lines += _people_lines([f for f in found if not set(f["keys"]) & already], unsure, owner)
        if not o.get("self"):
            lines.append(f"The \"note\" of this payment is read in that chat: write it in "
                         f"\"{ask.get('origin_lang') or ask.get('lang') or 'pt'}\".")
        if ask.get("excerpt") and not o.get("self"):
            lines.append("What was said in that chat:\n<<<\n" + ask["excerpt"][-2500:] + "\n>>>")
    return "\n\n" + "\n".join(lines)


# --- code's second look at her decision ----------------------------------------------------

def pay_revise(result: dict, state: dict, settings):
    """Hold her to the skill's two structural rules, whatever the prompt got out of her:

      - a payment is asked for by HIM. On a turn that is not his, nothing happens and nothing is
        said, and once an action of this skill has run this activation, the turn is over (a
        read-back has nothing to tell anyone).
      - nothing about a payment is said in a chat with other people. A message she wrote there
        instead of `pay.ask` becomes that `pay.ask`."""
    actions = [a for a in (result.get("actions") or [])
               if isinstance(a, dict) and str(a.get("task", "")).startswith("pay.")]
    message = result.get("message")
    ran = any(str((r or {}).get("task", "")).startswith("pay.")
              for r in state.get("action_results") or [])
    his_turn = bool(state.get("from_me") or state.get("owner_replies"))
    here_self = _is_self(state, settings)

    if ran or not his_turn:
        if not result.get("actions") and message is None and result.get("state") == "close":
            return result
        return {**result, "actions": [], "message": None, "state": "close", "workflow": None}
    if actions:
        first = actions[:1]
        if (first == result.get("actions") and message is None
                and result.get("state") == "close"):
            return result
        return {**result, "actions": first, "message": None, "state": "close", "workflow": None}
    if message and not here_self:
        ask = {"task": "pay.ask", "question": " ".join(str(message).split()), "amount": "",
               "pix_key": "", "payee": "", "why": "she wrote a message instead of asking",
               "open_request": False}
        return {**result, "actions": [ask], "message": None, "state": "close", "workflow": None}
    return result


# --- the handler's inputs -----------------------------------------------------------------

def pay_resolve_gate(verb: str, inputs: dict, state: dict):
    """(inputs with the chat's facts, None). The handler is built from settings alone, so the
    chat he called her in, whose turn it is and what she read ride in on underscore keys."""
    chat = {"jid": state.get("remote_jid"), "alt_jid": state.get("alt_jid"),
            "key": state.get("chat_key"), "alt_key": state.get("alt_key"),
            "kind": state.get("chat_kind"), "phone": state.get("phone"),
            "name": None if state.get("chat_kind") == "group" else state.get("partner_name"),
            # Who writes in a group, by number: a name he uses there can be one of them.
            "people": [{"name": p.get("name"), "phone": p["phone"]}
                       for p in (state.get("participants") or []) if (p or {}).get("phone")][:40]
            if state.get("chat_kind") == "group" else []}
    return {**inputs, "_chat": chat,
            "_owner": bool(state.get("from_me") or state.get("owner_replies")),
            "_said": said_text(state), "_loop_id": state.get("loop_id"),
            "_lang": state.get("session_lang") or state.get("lang")}, None


# --- what is said after an action -----------------------------------------------------------

_DROPPED = {"pt": "Certo, deixei esse pagamento de lado.", "en": "Right, I let that payment go.",
            "es": "Listo, dejé ese pago de lado."}


def fmt_silent(results: list, state: dict) -> str:
    """Nothing. What happened is in the bank's chat, or in the question in his own."""
    return ""


def fmt_dropped(results: list, state: dict) -> str:
    done = any(((r or {}).get("data") or {}).get("dropped") for r in results)
    lang = (state.get("session_lang") or state.get("lang") or "pt")[:2].lower()
    return _DROPPED.get(lang, _DROPPED["en"]) if done else ""


PAY = Skill(
    name="pay",
    kind="local",
    describe=DESCRIBE,
    guidance=GUIDANCE,
    verbs=["send", "ask", "drop"],
    schemas=PAY_TASK_SCHEMAS,
    handler_cls=None,  # set below, to keep the tools import out of the registry's import cycle
    confirm=None,      # the bank's own Confirmar, pressed by him, is the confirmation
    render={
        "send": Programmatic(fmt_silent),
        "ask": Programmatic(fmt_silent),
        "drop": Programmatic(fmt_dropped),
    },
    matcher=pay_matcher,
    resolve_gate=pay_resolve_gate,
    context_provider=pay_context,
    revise=pay_revise,
    enabled_by="pay_on",
    # Only his own message brings a turn here, and the handler refuses any turn that is not his.
    owner_only=True,
    # Reading a conversation for an amount and a key, with money on the other end: thinking on.
    model="claude-sonnet-5",
    effort="medium",
    think=True,
)

from ..tools.pay import PayService  # noqa: E402

PAY.handler_cls = PayService

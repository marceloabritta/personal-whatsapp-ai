"""Reading and writing the bank assistant's chat. Pure functions, no I/O.

The bank's assistant is a WhatsApp bot. What it reads from him, as four months of his own
messages to it show (measured on 2026-12-18):

    <amount> para <pix key>         his usual way: 25 times, and it read the amount and the key
                                    right every time the key was a real one. The amount goes
                                    the Brazilian way ("12.345,60"), which it also reads right
    <copia-e-cola code>             starts the payment the code describes

and what it writes back:

    a summary with Confirmar / Cancelar   "Recebemos sua solicitação de transação *Pix* no valor de
                                           *R$ 800,00* para *Fulano*. ... *Chave*: ..."
                                           (for a bill: "Você confirma o *Pagamento* no valor de...")
    a question                            "Por favor, informe o valor que você deseja transferir"
                                           "Por favor, me informe a chave Pix do destinatário"
    a refusal                             "O valor do Pix excede o limite permitido para este canal"
    the receipt, an image                 "Esse é o comprovante de transferência no valor de
                                           *R$ 800,00* para *Fulano*"

A sentence is not safe to send it: on 2026-12-15 it read one, with a count and a price in it, as
twice the amount. So the request is always the terse form above, and its summary is checked
against what was asked."""
from __future__ import annotations

import re
import unicodedata

_EMAIL = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_NUMERIC = re.compile(r"^\+?[\d\s.\-/()]+$")
_MODEL_AMOUNT = re.compile(r"^\d+(?:\.\d{1,2})?$")
_BRL = re.compile(r"R\$\s*([\d.]+,\d{2})")


def _fold(text: str | None) -> str:
    t = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in t if not unicodedata.combining(c)).lower()


def clean_note(note: str | None, key: str | None = None) -> str:
    """Her explanation of the amount, as it may go under a receipt in someone's chat: a few short
    lines at most, and never with the pix key in it. Anything else comes back empty, and the
    receipt goes with its plain line alone."""
    lines = [" ".join(ln.split()) for ln in str(note or "").splitlines()]
    text = "\n".join(ln for ln in lines if ln)[:500]
    if not text or len(text.splitlines()) > 6 or (key and key_in_text(key, text)):
        return ""
    return text


def first_name(name: str | None) -> str:
    """The first word of a name, folded: "Laura Penelope ..." and "Láura T." are both "laura"."""
    words = re.findall(r"[a-z0-9]+", _fold(name))
    return words[0] if words else ""


def name_words(name: str | None) -> set:
    """The words of a name worth matching on, folded: "Caio Teste Jr." -> {"caio", "teste"}."""
    return {w for w in re.findall(r"[a-z0-9]+", _fold(name)) if len(w) >= 3}


# --- amounts ------------------------------------------------------------------------------

def parse_amount(raw) -> int | None:
    """The model's amount ("6172.80", "800") as cents, or None. Only plain digits with a dot for
    the cents are read: "6.172" could be nine reais or nine thousand, and a guess here is money."""
    t = str(raw if raw is not None else "").replace("R$", "").strip()
    if not _MODEL_AMOUNT.match(t):
        return None
    whole, _, frac = t.partition(".")
    cents = int(whole) * 100 + int((frac + "00")[:2])
    return cents if cents > 0 else None


def parse_brl(text: str | None) -> int | None:
    """The first "R$ 1.600,00" in a text of the bank's, as cents."""
    m = _BRL.search(text or "")
    if not m:
        return None
    whole, _, frac = m.group(1).replace(".", "").partition(",")
    return int(whole) * 100 + int(frac)


def fmt_brl(cents: int | None) -> str:
    if cents is None:
        return "R$ ?"
    whole = f"{cents // 100:,}".replace(",", ".")
    return f"R$ {whole},{cents % 100:02d}"


def bank_amount(cents: int) -> str:
    """The amount as it is written in Brazil, which is how he reads it in the bank's chat:
    "12.345,60", "800,00". The bot reads that form right (his own messages to it, 2026-07 to 2026-11). The first payment went out as "12345.60": understood by
    the bank, and hard for him to check at a glance."""
    whole = f"{cents // 100:,}".replace(",", ".")
    return f"{whole},{cents % 100:02d}"


# --- pix keys -----------------------------------------------------------------------------

def key_kind(key: str | None) -> str | None:
    """"copy_paste" | "email" | "random" | "cnpj" | "cpf_or_phone" | "phone", or None when the
    text is no pix key at all (a bank account, a name, a boleto line)."""
    k = (key or "").strip()
    if not k:
        return None
    compact = re.sub(r"\s+", "", k)
    if compact.startswith("000201") and len(compact) >= 50:
        return "copy_paste"
    if _EMAIL.match(k):
        return "email"
    if _UUID.match(k):
        return "random"
    if _NUMERIC.match(k):
        n = len(re.sub(r"\D", "", k))
        if n == 14:
            return "cnpj"
        if n == 11 and not k.startswith("+"):
            return "cpf_or_phone"
        if n in (10, 11, 12, 13):
            return "phone"
    return None


def clean_key(key: str | None) -> str:
    """The key as it is sent to the bank: no punctuation on a document or a phone, a code whole."""
    k = (key or "").strip()
    kind = key_kind(k)
    if kind == "copy_paste":
        # Only line breaks go: a code has spaces of its own ("SAO PAULO"), and its checksum
        # covers them.
        return re.sub(r"[\r\n\t]+", "", k)
    if kind in ("email", "random"):
        return k.lower()
    if kind in ("cnpj", "cpf_or_phone", "phone"):
        return ("+" if k.startswith("+") else "") + re.sub(r"\D", "", k)
    return k


def _bare(key: str | None) -> str:
    return re.sub(r"[\s.\-/()+]", "", key or "").lower()


def key_in_text(key: str | None, text: str | None) -> bool:
    """Is this key written in the text? Spacing and a document's punctuation aside, so
    "11.222.333/0001-81" in a message grounds "11222333000181", and a copia-e-cola broken over
    two lines grounds the code."""
    needle = _bare(key)
    return len(needle) >= 6 and needle in _bare(text)


def same_key(a: str | None, b: str | None) -> bool | None:
    """Do two spellings name one key? None when either is masked and cannot be compared."""
    if "*" in (a or "") or "*" in (b or ""):
        return None
    x, y = _bare(a), _bare(b)
    if not x or not y:
        return None
    return x == y


def phone_key(phone: str | None) -> str | None:
    """The pix key a Brazilian WhatsApp number makes, in the form the bank's bot has read right
    from him: area code and number, eleven digits ("5512900000500" -> "12900000500"). WhatsApp
    still files some older accounts without the ninth digit ("551280000500"); the pix key has it.
    None for a number from another country (a pix phone key is a Brazilian mobile) or anything
    that is not a mobile number."""
    d = re.sub(r"\D", "", phone or "")
    if len(d) in (12, 13) and d.startswith("55"):
        d = d[2:]
    if len(d) == 10 and d[2] in "6789":  # an old mobile; 2 to 5 there is a landline
        d = d[:2] + "9" + d[2:]
    if len(d) != 11 or d[0] == "0" or d[2] != "9":
        return None
    return d


def is_phone_key(key: str | None, phone: str | None) -> bool:
    """Is this key that WhatsApp number, however either is spelled ("+55 12 90000-0500")?"""
    want = phone_key(phone)
    return want is not None and "@" not in (key or "") and phone_key(key) == want


def emv_amount(code: str | None) -> int | None:
    """The amount a copia-e-cola code carries (EMV field 54), as cents; None when it carries none
    (the bank then reads it from the payee, or asks)."""
    data = re.sub(r"[\r\n\t]+", "", (code or "").strip())
    i = 0
    while i + 4 <= len(data):
        tag, size = data[i:i + 2], data[i + 2:i + 4]
        if not size.isdigit():
            return None
        value = data[i + 4:i + 4 + int(size)]
        if tag == "54":
            m = re.match(r"^(\d+)(?:\.(\d{1,2}))?$", value)
            if not m:
                return None
            cents = int(m.group(1)) * 100 + int(((m.group(2) or "") + "00")[:2])
            return cents or None
        i += 4 + int(size)
    return None


def request_text(key: str, cents: int | None) -> str:
    """The one message that asks the bank for this pix."""
    if key_kind(key) == "copy_paste" or cents is None:
        return clean_key(key)
    return f"{bank_amount(cents)} para {clean_key(key)}"


# --- the bank's messages --------------------------------------------------------------------

def bank_text(message: dict | None) -> str:
    """The text of one of the bank's messages, whichever shape it came in: plain, a template
    with buttons (its summary), a flow prompt (the password), or an image's caption."""
    m = message or {}
    tpl = m.get("templateMessage") or {}
    return (
        m.get("conversation")
        or (m.get("extendedTextMessage") or {}).get("text")
        or (tpl.get("hydratedTemplate") or {}).get("hydratedContentText")
        or (tpl.get("hydratedFourRowTemplate") or {}).get("hydratedContentText")
        or ((tpl.get("interactiveMessageTemplate") or {}).get("body") or {}).get("text")
        or (m.get("imageMessage") or {}).get("caption")
        or (m.get("documentMessage") or {}).get("caption")
        or ""
    )


def _payee(text: str) -> str | None:
    m = (re.search(r"\bpara\s+\*([^*\n]+)\*", text) or re.search(r"\*Nome\*\s*:\s*([^\n]+)", text)
         or re.search(r"\bpara\s+([^\n.]+)", text))
    return m.group(1).strip() if m else None


# What the bank says when a request is over with no pix: refused, cancelled by him, or lapsed.
_REFUSALS = ("excede o limite", "nao e possivel concluir", "foi cancelado", "desistiu de realizar",
             "nao foi possivel completar", "nao e valido", "confirmacao ja expirou")


def read_bank(message: dict | None) -> dict:
    """What one of the bank's messages is: {"kind", "amount", "payee", "key", "text"}.

    "receipt"     an image (or a file) whose caption calls itself a comprovante
    "card"        its summary of a request, waiting on his Confirmar
    "ask_amount"  it wants to know how much        "ask_key"  it wants the pix key
    "refused"     the request is over with no pix: over the limit, cancelled, lapsed
    "other"       anything else: the password prompt, "aguarde"""
    m = message or {}
    text = bank_text(m)
    low = _fold(text)
    out = {"kind": "other", "amount": parse_brl(text), "payee": None, "key": None, "text": text}
    is_file = "imageMessage" in m or "documentMessage" in m
    if is_file and "comprovante" in low:
        out.update(kind="receipt", payee=_payee(text))
    elif is_file:
        pass
    elif ("solicita" in low or "voce confirma" in low) and out["amount"] is not None:
        key = re.search(r"\*?Chave\*?\s*:\s*(\S[^\n]*)", text)
        out.update(kind="card", payee=_payee(text), key=key.group(1).strip() if key else None)
    elif any(r in low for r in _REFUSALS):
        out["kind"] = "refused"
    elif "chave pix" in low and ("informe" in low or "forneca" in low):
        out["kind"] = "ask_key"
    elif "qual o valor" in low or "informe o valor" in low:
        out["kind"] = "ask_amount"
    return out

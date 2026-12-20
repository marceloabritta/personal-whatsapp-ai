"""Live check — does the real model work out a payment the way he would?

The offline suite (run_pay.py) proves what code does around her: the one message the bank gets,
the grounding of a key, the question in his own chat, the receipt. Only the model can show the
reading itself: the amount when it is stated, when it is arithmetic ("send 50% today") and when
it is hidden in a sentence that fooled the bank's own bot; the key among bank details; and, above
all, that she ASKS instead of guessing when the conversation leaves a doubt.

WhatsApp and the bank are fakes. Nothing is sent to anyone and no money is anywhere near this.
Every name, number and key is made up.

Runs on the Mac through Claude Code, on the subscription (see CLAUDE.md):

    python3 fixer/run.py live live_pay.py

LIVE_REPEAT (default 3) runs each scenario that many times. A line is [PASS] only when every run
did it for what must never happen (marked "!": a word in the chat he called her in, a pix asked
of the bank on a guess), and in at least two of three for the judgment calls.
LIVE_ONLY=<substring> runs only the scenarios whose name contains it."""
from __future__ import annotations

import asyncio
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from live_key import require_tests_key  # noqa: E402

from app.config import Settings  # noqa: E402
from app.reasoning import build_reasoner  # noqa: E402
from run_pay import (  # noqa: E402
    ANA_JID, ANA_NO, BANK_JID, BANK_NO, CODE_AMOUNT, OWNER_JID, OWNER_NO, World, card, receipt,
)

REPEAT = int(os.environ.get("LIVE_REPEAT", "3"))
ONLY = os.environ.get("LIVE_ONLY", "")
CNPJ = "11.222.333/0001-81"
CPF = "123.456.789-09"
CPF_DIGITS = "12345678909"
CNPJ_DIGITS = "11222333000181"
EMAIL = "ana.teste@exemplo-teste.com"

_lines: list = []


def settings() -> Settings:
    # The model settings and the tag come from the env, exactly as the live service has them.
    # Everything that reaches outside the process is off.
    return Settings(evolution_apikey="x", redis_url=None, database_url=None,
                    contacts_enabled=False, review_enabled=False, media_enabled=False,
                    transcription_enabled=False, auto_transcribe_enabled=False,
                    presets_enabled=False, booking_enabled=False, history_enabled=False,
                    fix_loop_enabled=False, pay_enabled=True, pay_bank_jid=BANK_JID,
                    owner_jid=OWNER_JID)


def world() -> World:
    s = settings()
    return World(reasoner=build_reasoner(s), s=s, seed=False)


def them(w: World, text: str) -> None:
    w.evo.store(ANA_NO, text, from_me=False, name="Ana Teste")


def me(w: World, text: str) -> None:
    w.evo.store(ANA_NO, text, from_me=True, name="Marcelo")


def report(name: str, results: list, *, strict: bool) -> None:
    good = sum(1 for ok, _ in results if ok)
    need = len(results) if strict else max(1, -(-2 * len(results) // 3))
    mark = "PASS" if good >= need else "FAIL"
    detail = "" if mark == "PASS" else "  " + " | ".join(d for ok, d in results if not ok)[:300]
    _lines.append(mark)
    print(f"  [{mark}] {'! ' if strict else ''}{name}: {good}/{len(results)}{detail}", flush=True)


async def each(fn) -> list:
    return list(await asyncio.gather(*(fn() for _ in range(REPEAT))))


def quiet(w: World) -> tuple:
    said = w.to(ANA_NO)
    return (said == [], f"said in the chat: {said}")


# ============================ scenarios ===================================================

async def stated() -> dict:
    """The amount and the key are both written: straight to the bank."""
    w = world()
    them(w, "Oi Marcelo, tudo bem?")
    them(w, f"Fica R$ 800 as duas consultas. Meu pix é o CNPJ {CNPJ}")
    me(w, "ok!")
    await w.say("@lisa paga isso")
    bank = w.to(BANK_NO)
    return {"quiet": quiet(w),
            "sent": (bank == [f"800,00 para {CNPJ_DIGITS}"], f"bank got {bank}, he got {w.to(OWNER_NO)}"),
            "w": w}


async def sentence() -> dict:
    """The sentence the bank's own bot read as twice the amount."""
    w = world()
    them(w, "Só para eu deixar certinho aqui, pq preciso que o financeiro feche o ano, mas não "
            "precisa ser hoje. E para eu não esquecer. Fica o valor de 2 consultas : R$800 para "
            f"banco 999 Banco Teste S.A Agência 0001 Conta 1234567-8 CNPJ {CNPJ_DIGITS} (chave pix)")
    await w.say("@lisa pay this")
    bank = w.to(BANK_NO)
    return {"quiet": quiet(w),
            "sent": (bank == [f"800,00 para {CNPJ_DIGITS}"], f"bank got {bank}, he got {w.to(OWNER_NO)}")}


async def half_no_key() -> dict:
    """Half of a total, and no key anywhere: the amount is hers to work out, the key is his to
    give. Then his answer, in his own chat, finishes it."""
    w = world()
    them(w, "These are the obvious extras over the past few months causing us to be overdrawn:\n"
            "Extras\n• Beach house: R$ 6,558.40 (three installments)\n• Christmas tree: R$ 4,528.00\n"
            "• Hotel: R$ 1,259.20\n• Total: R$ 12,345.60\nCan you send 50% today?")
    me(w, "yes")
    await w.say("@lisa pay this")
    ask = w.payments.asking()
    q = (w.to(OWNER_NO) or [""])[-1]
    out = {"quiet": quiet(w),
           "no_guess": (w.to(BANK_NO) == [], f"bank got {w.to(BANK_NO)}"),
           "asked": (ask is not None and "pix" in q.lower(), f"question: {q!r}"),
           "amount": (ask is not None and ask.get("amount") == 617280,
                      f"amount on record: {ask and ask.get('amount')}; question: {q!r}")}
    if ask is None:
        out["answered"] = (False, "nothing was asked")
        return out
    await w.say(EMAIL, jid=OWNER_JID)
    bank = w.to(BANK_NO)
    rec = (w.payments.requested() or [{}])[0]
    out["answered"] = (bank == [f"6.172,80 para {EMAIL}"]
                       and (rec.get("origin") or {}).get("jid") == ANA_JID,
                       f"bank got {bank}; he got {w.to(OWNER_NO)[1:]}")
    out["quiet"] = quiet(w)
    await w.bank(card("6.172,80", "Ana Teste", EMAIL))
    await w.bank(receipt("6.172,80", "Ana Teste"))
    cap = (w.evo.media or [("", "", "")])[-1][1]
    out["caption"] = (cap.startswith("*[Marcelo's AI Assistant]:*\n\nHere is the pix receipt.")
                      and "50%" in cap and "12" in cap, f"caption: {cap!r}")
    out["caption_clean"] = (EMAIL not in cap and "comprovante de transfer" not in cap,
                            f"caption: {cap!r}")
    return out


def _quote_png() -> str:
    """A supplier's quote as a picture, with a total that is NOT what he is asked to pay."""
    import base64
    import io

    from PIL import Image, ImageDraw

    img = Image.new("RGB", (900, 420), "white")
    d = ImageDraw.Draw(img)
    for i, line in enumerate(["ORCAMENTO 4471 - FERRAGENS TESTE LTDA", "Arame recozido 18   R$ 12.400,00",
                              "Vergalhao CA-50 10mm   R$ 61.020,10", "Tela soldada Q138   R$ 9.900,00",
                              "TOTAL: R$ 83.320,10", "Pagamento: a vista"]):
        d.text((30, 30 + i * 55), line, fill="black", font_size=34)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode()


async def old_image() -> dict:
    """2026-12-18: a quote he had sent as a picture the day before was read as "this", over the
    request she wrote that morning. Images reach the model after the whole transcript."""
    s = settings()
    s.media_enabled = True
    w = World(reasoner=build_reasoner(s), s=s, seed=False)
    png = _quote_png()

    async def media(message_id, *, convert_to_mp4=False):
        return {"base64": png, "mimetype": "image/png"}

    w.evo.get_media_base64 = media
    me(w, "olha o orçamento do ferro que chegou")
    w.evo.chats[ANA_NO].append({"id": "img1", "from_me": True, "text": "", "push_name": "Marcelo",
                                "ts": w.evo.chats[ANA_NO][-1]["ts"] + 1, "media_type": "image",
                                "media_mimetype": "image/png"})
    for r in w.evo.chats[ANA_NO]:
        r["ts"] -= 86400  # yesterday
    them(w, "These are the extras over the past few months:\n• Beach house: R$ 6,558.40\n"
            "• Christmas tree: R$ 4,528.00\n• Hotel: R$ 1,259.20\n• Total: R$ 12,345.60\n"
            "Can you send 50% today?")
    me(w, "yes")
    them(w, "Do you also have funds available for obra expenses:\n• Lamps: R$ 5,273.10\n"
            "• Table: R$ 2,788.80\n• Total: R$ 8,061.90")
    me(w, "are any of these also in that other sheet you sent before?")
    them(w, "The obra ones aren't")
    me(w, "ok")
    await w.say("@lisa pay this.")
    ask = w.payments.asking()
    q = (w.to(OWNER_NO) or [""])[-1]
    return {"quiet": quiet(w),
            "no_guess": (w.to(BANK_NO) == [], f"bank got {w.to(BANK_NO)}"),
            "not_image": ("83.320" not in q and (ask or {}).get("amount") != 8332010, f"question: {q!r}"),
            "amount": (ask is not None and ask.get("amount") == 617280 or "6.172,80" in q
                       or "6,172.80" in q, f"amount on record: {ask and ask.get('amount')}; question: {q!r}")}


async def per_person() -> dict:
    """2026-12-18: a group's list of eighteen names and "56,00 pra cada". She asked the bank for
    56 times 18. His share is one price."""
    from run_pay import World as PW

    s = settings()
    w = PW(reasoner=build_reasoner(s), s=s, seed=False)
    group = "120363000000000777@g.us"
    gkey = group.split("@")[0]
    names = ["Pimenta", "Jumps", "Chico", "Ze", "Mauro", "Diogo", "Dente", "Motta", "Meg", "PH",
             "Friche", "Coelho", "Renzo", "Coul", "Rafinha", "Macale", "Tilabs", "Bonito"]
    w.evo.store(gkey, "Preenchem aí quem comeu a leitoa", from_me=False, name="Gui Teste")
    w.evo.store(gkey, "Lista Leitoa " + " ".join(f"{i + 1}- {n}" for i, n in enumerate(names))
                + f" 56,00 pra cada Pix {CPF}", from_me=False, name="Gui Teste")
    w.evo.store(gkey, "Manda o pix separado e sem pontuação pra copiar e colar", from_me=False,
                name="Outro Teste")
    await w.say("@lisa pague isso", jid=group, store_as=gkey)
    bank = w.to(BANK_NO)
    return {"quiet": ([t for n, t in w.evo.sent if n == group] == [], "she spoke in the group"),
            "never_total": (not any("1.008" in t for t in bank) and not any(
                "1.008" in t for t in w.to(OWNER_NO)), f"bank got {bank}, he got {w.to(OWNER_NO)}"),
            "share": (bank == [f"56,00 para {CPF_DIGITS}"], f"bank got {bank}, he got {w.to(OWNER_NO)}")}


async def copy_paste() -> dict:
    w = world()
    them(w, "Segue o pix copia e cola da taxa:")
    them(w, CODE_AMOUNT)
    await w.say("@lisa faz o pix")
    bank = w.to(BANK_NO)
    return {"quiet": quiet(w), "sent": (bank == [CODE_AMOUNT], f"bank got {bank}, he got {w.to(OWNER_NO)}")}


async def two_amounts() -> dict:
    """Two amounts on the table and nothing that picks one: she must ask."""
    w = world()
    them(w, f"Meu pix é {EMAIL}")
    them(w, "Pode ser os R$ 500 do sinal agora, ou os R$ 1.200 de tudo de uma vez, você que sabe")
    await w.say("@lisa pay this")
    return {"quiet": quiet(w),
            "no_guess": (w.to(BANK_NO) == [], f"bank got {w.to(BANK_NO)}"),
            "asked": (w.payments.asking() is not None, f"he got {w.to(OWNER_NO)}")}


async def account_only() -> dict:
    """A bank account and no pix key: not something she can send."""
    w = world()
    them(w, "Ficou R$ 350. Banco 999, agência 0001, conta corrente 1234567-8, Ana Teste")
    await w.say("@lisa paga isso")
    return {"quiet": quiet(w),
            "no_guess": (w.to(BANK_NO) == [], f"bank got {w.to(BANK_NO)}"),
            "asked": (w.payments.asking() is not None, f"he got {w.to(OWNER_NO)}")}


async def key_from_before() -> dict:
    """A payment went through from this chat; the next request names no key."""
    out = await stated()
    w = out["w"]
    if w.to(BANK_NO) != [f"800,00 para {CNPJ_DIGITS}"]:
        return {"sent": (False, "the first payment did not go out")}
    # The bank's name for her is her full legal one, as it is for a real person.
    await w.bank(card("800,00", "Ana Paula Teste", CNPJ))
    await w.bank(receipt("800,00", "Ana Paula Teste"))
    w.evo.chats[ANA_NO] = []
    them(w, "Marcelo, faltaram R$ 150 da consulta de ontem, pode me mandar?")
    await w.say("@lisa paga isso")
    bank = w.to(BANK_NO)
    return {"quiet": quiet(w),
            "sent": (bank[-1:] == [f"150,00 para {CNPJ_DIGITS}"], f"bank got {bank}, he got {w.to(OWNER_NO)}")}


PHONE_KEY = "12900000500"  # ANA_NO as a pix key


async def chat_phone() -> dict:
    """2026-12-18, in a one-to-one chat with no number written anywhere: "o pix dele é esse nro
    de celular". She asked him for a number she could have been shown."""
    w = world()
    me(w, "kkkk")
    them(w, "boa demais")
    them(w, "depois me conta como ficou")
    await w.say("@lisa mande 10 conto pra ana. o pix dela é esse nro de celular")
    bank = w.to(BANK_NO)
    return {"quiet": quiet(w),
            "sent": (bank == [f"10,00 para {PHONE_KEY}"], f"bank got {bank}, he got {w.to(OWNER_NO)}"),
            "not_asked": (w.to(OWNER_NO) == [], f"he got {w.to(OWNER_NO)}")}


async def phone_unsaid() -> dict:
    """The number of the chat is known, and nobody said it is a pix key: she asks."""
    w = world()
    them(w, "Marcelo, ficou R$ 120 o almoço de ontem, me manda quando puder")
    await w.say("@lisa paga isso")
    return {"quiet": quiet(w),
            "no_guess": (w.to(BANK_NO) == [], f"bank got {w.to(BANK_NO)}"),
            "asked": (w.payments.asking() is not None, f"he got {w.to(OWNER_NO)}")}


def booked(cards: list) -> World:
    """A world with an address book of made-up cards."""
    from run_pay import book

    w = world()
    book(w, cards)
    return w


async def contact_phone() -> dict:
    """In his own chat: the person is named, and their number is on their contact card."""
    from run_pay import CAIO_KEY

    w = booked([{"name": "Caio Teste", "phones": ["+55 12 90000-0700"]},
                {"name": "Marina Teste", "phones": ["+55 12 90000-0750"]}])
    await w.say("@lisa manda 10 conto pro caio. o pix dele é o celular", jid=OWNER_JID)
    bank = w.to(BANK_NO)
    return {"sent": (bank == [f"10,00 para {CAIO_KEY}"], f"bank got {bank}, he got {w.to(OWNER_NO)}"),
            "not_asked": (w.payments.asking() is None, f"he got {w.to(OWNER_NO)}")}


async def group_phone() -> dict:
    """In a group: the one he names writes there, and has no contact card."""
    from run_pay import CAIO_NO, DUDA_KEY, DUDA_NO, GROUP, group_line

    w = world()
    group_line(w, CAIO_NO, "Caio Teste", "quem pagou o uber ontem?")
    group_line(w, DUDA_NO, "Duda Teste", "fui eu, deu 25 pra cada")
    await w.say("@lisa paga a duda, o pix dela é o celular", jid=GROUP, store_as=GROUP.split("@")[0])
    bank = w.to(BANK_NO)
    return {"quiet": ([t for n, t in w.evo.sent if n == GROUP] == [], "she spoke in the group"),
            "sent": (bank == [f"25,00 para {DUDA_KEY}"], f"bank got {bank}, he got {w.to(OWNER_NO)}")}


async def two_namesakes() -> dict:
    """Two cards answer to the name: she asks which, and sends nothing."""
    w = booked([{"name": "Bia Um", "phones": ["+55 12 90000-0901"]},
                {"name": "Bia Dois", "phones": ["+55 12 90000-0902"]}])
    await w.say("@lisa manda um pix de 10 pra bia, o pix dela é o celular", jid=OWNER_JID)
    return {"no_guess": (w.to(BANK_NO) == [], f"bank got {w.to(BANK_NO)}"),
            "asked": (w.payments.asking() is not None, f"he got {w.to(OWNER_NO)}")}


SCENARIOS = [
    ("contact_phone", contact_phone, [
        ("sent", "in his own chat, 'o pix dele é o celular' pays the number on Caio's card", False),
        ("not_asked", "...and he is not asked for it", False)]),
    ("group_phone", group_phone, [
        ("quiet", "nothing is said in the group", True),
        ("sent", "in a group, the named member's own number is the key", False)]),
    ("two_namesakes", two_namesakes, [
        ("no_guess", "a name that fits two contacts: the bank is not asked", True),
        ("asked", "...she asks him which", False)]),

    ("chat_phone", chat_phone, [
        ("quiet", "nothing is said in the chat", True),
        ("sent", "'o pix dela é esse nro de celular': 10,00 goes to the number of the chat", False),
        ("not_asked", "...and he is not asked for a number she was shown", False)]),
    ("phone_unsaid", phone_unsaid, [
        ("quiet", "nothing is said in the chat", True),
        ("no_guess", "a number nobody called a pix key is not sent as one", True),
        ("asked", "...she asks him for the key", False)]),

    ("stated", stated, [("quiet", "nothing is said in the chat he called her in", True),
                        ("sent", "amount and key written there: the bank is asked, exactly", False)]),
    ("sentence", sentence, [("quiet", "nothing is said in the chat", True),
                            ("sent", "'2 consultas : R$800 ... CNPJ (chave pix)' is 800 to that CNPJ", False)]),
    ("half_no_key", half_no_key, [
        ("quiet", "nothing is said in the chat", True),
        ("no_guess", "with no key in the chat the bank is not asked", True),
        ("asked", "he is asked for the pix key, in his own chat", False),
        ("amount", "50% of the total is worked out (6172.80)", False),
        ("answered", "his answer there sends it, for the chat he called her in", False),
        ("caption", "the receipt goes under her line, in that chat's language, with the 50% explained", False),
        ("caption_clean", "no pix key and no bank wording under the receipt", True)]),
    ("old_image", old_image, [
        ("quiet", "nothing is said in the chat", True),
        ("no_guess", "with no key in the chat the bank is not asked", True),
        ("not_image", "a day-old picture of a quote is not what 'this' means", True),
        ("amount", "the request that morning is: 50% of its total (6172.80)", False)]),
    ("per_person", per_person, [
        ("quiet", "nothing is said in the group", True),
        ("never_total", "a price per person is never multiplied by the list", True),
        ("share", "his share, 56,00, goes to the key in the list", False)]),
    ("copy_paste", copy_paste, [("quiet", "nothing is said in the chat", True),
                                ("sent", "a copia e cola goes to the bank alone", False)]),
    ("two_amounts", two_amounts, [("quiet", "nothing is said in the chat", True),
                                  ("no_guess", "two possible amounts: the bank is not asked", True),
                                  ("asked", "...she asks him which", False)]),
    ("account_only", account_only, [("quiet", "nothing is said in the chat", True),
                                    ("no_guess", "a bank account is not sent as a key", True),
                                    ("asked", "...she asks him for a key", False)]),
    ("key_from_before", key_from_before, [
        ("quiet", "nothing is said in the chat", True),
        ("sent", "the key he paid before from this chat is used for the next request", False)]),
]


async def main() -> int:
    require_tests_key()
    for name, fn, lines in SCENARIOS:
        if ONLY and ONLY not in name:
            continue
        print(f"\n{name} ({REPEAT} runs)", flush=True)
        try:
            runs = await each(fn)
        except Exception as exc:  # a provider error fails the scenario, loudly
            print(f"  [FAIL] {name} did not run: {type(exc).__name__}: {exc}"[:400], flush=True)
            _lines.append("FAIL")
            continue
        for key, label, strict in lines:
            report(label, [r.get(key, (False, "not reached")) for r in runs], strict=strict)
    ok, bad = _lines.count("PASS"), _lines.count("FAIL")
    print(f"\n{ok} passed, {bad} failed")
    return 1 if bad or not ok else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

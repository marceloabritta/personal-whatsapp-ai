"""End-to-end verification for payments: "@lisa pay this".

Drives the REAL compiled graph with an in-memory checkpointer, a fake Evolution, the real pay
handler, record and desk, and a scripted reasoner. No network, no Postgres, no Anthropic key, no
bank. The scripted model stands in for what she works out; what is under test is everything code
does around it: routing, her silence in the chat he called her in, the grounding of a key, the
question in his own chat and his answer there, the one message the bank gets, the check of the
bank's summary, the receipt forwarded (and the ones that must not be), the holds, the sweeper,
and PAY_ENABLED=false as the pre-feature build.

    cd "Lisa flow" && .venv/bin/python tests/run_pay.py
Exits non-zero if any check fails."""
from __future__ import annotations

import asyncio
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from langgraph.checkpoint.memory import MemorySaver  # noqa: E402

from app.booking.hold import NoHold  # noqa: E402
from app.config import Settings  # noqa: E402
from app.deps import Deps  # noqa: E402
from app.echoes import InMemoryEchoes  # noqa: E402
from app.graph import build_graph  # noqa: E402
from app.pay import bank  # noqa: E402
from app.pay.desk import PayDesk  # noqa: E402
from app.pay.store import Payments  # noqa: E402
from app.sessions import InMemorySessions  # noqa: E402
from app.skills import (  # noqa: E402
    SKILLS, confirm_policies, count_optionals, count_unions, output_schema_for, render_policies,
    resolve_gates, routable, system_prompt_for,
)
from app.skills.pay import pay_matcher, pay_revise  # noqa: E402
from app.skills.router import _classify_system, route_domain  # noqa: E402
from app.threads import make_thread_id  # noqa: E402
from app.tools.pay import PayService  # noqa: E402
from app.trace import build_trace  # noqa: E402
from run_step3 import StubReasoner  # noqa: E402

# Every number, name and key here is made up.
OWNER_JID = "5511900000001@s.whatsapp.net"
OWNER_LID = "70000000000001@lid"
ANA_JID = "5512900000500@s.whatsapp.net"
ANA_LID = "80000000000500@lid"
BANK_JID = "5511900000777@s.whatsapp.net"
BANK_LID = "90000000000777@lid"
BANK_NO, ANA_NO, OWNER_NO = "5511900000777", "5512900000500", "5511900000001"
EMAIL_KEY = "ana.teste@exemplo-teste.com"
UUID_KEY = "1b9d6bcd-bbfd-4b2d-9b5d-ab8dfbbd4bed"
CNPJ_KEY = "11.222.333/0001-81"
# A copia-e-cola with the amount in it (field 54 = 10.53), and one with none.
CODE_AMOUNT = ("00020126580014br.gov.bcb.pix0136" + UUID_KEY
               + "520400005303986540510.535802BR5909LOJA TESTE6009SAO PAULO62070503***6304ABCD")
CODE_BARE = ("00020126580014br.gov.bcb.pix0136" + UUID_KEY
             + "5204000053039865802BR5909LOJA TESTE6009SAO PAULO62070503***6304ABCD")

_checks = {"pass": 0, "fail": 0}


def check(name: str, cond: bool, detail: str = "") -> None:
    tail = f"  ({detail})" if detail and not cond else ""
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}{tail}")
    _checks["pass" if cond else "fail"] += 1


# ============================ the bank's messages, as Evolution delivers them ================

def card(amount: str, payee: str, key: str) -> dict:
    text = (f"Recebemos sua solicitação de transação *Pix* no valor de *R$ {amount}* para "
            f"*{payee}*.\n\n*Documento*: 11.222.333/0001-81\n*Instituição*: Banco Teste S.A.\n"
            f"*Chave*: {key}\n*Data da transação*: 18/12/2026\n\nConfirme abaixo para que "
            f"possamos concluir a operação com segurança.")
    return {"templateMessage": {"hydratedTemplate": {
        "hydratedContentText": text, "hydratedButtons": [
            {"index": 0, "quickReplyButton": {"id": "APPROVED", "displayText": "Confirmar"}},
            {"index": 1, "quickReplyButton": {"id": "DISAPPROVED", "displayText": "Cancelar"}}]}}}


def receipt(amount: str, payee: str, word: str = "transferência") -> dict:
    return {"imageMessage": {"mimetype": "image/jpeg", "caption":
            f"Esse é o comprovante de {word} no valor de *R$ {amount}* para *{payee}*"}}


PASSWORD = {"templateMessage": {"interactiveMessageTemplate": {
    "body": {"text": "Informe a senha do cartão para autorizar a transação"}}}}
ASK_AMOUNT = {"conversation": "Qual o valor que deseja transferir?"}
ASK_KEY = {"conversation": "Por favor, me informe a chave Pix do destinatário para que eu possa "
                           "realizar a transação de R$ 800,00."}
OVER_LIMIT = {"conversation": "O valor do Pix excede o limite permitido para este canal. A operação "
                              "pode ser realizada apenas pelo aplicativo."}
WAIT = {"conversation": "Aguarde um momento enquanto faço seu Pix."}


# ============================ the harness ================================================

class PayEvolution:
    """A fake Evolution that keeps each chat's history, so what she sends is there to be read on
    the next turn, as it is in production."""
    instance = "secretaria"

    def __init__(self) -> None:
        self.sent: list = []       # (number, text)
        self.media: list = []      # (number, caption, mediatype)
        self.chats: dict = {}      # number -> [history records]
        self.fail_numbers: set = set()
        self.media_ok = True
        self.lids = {BANK_JID: "90000000000777", OWNER_JID: "70000000000001"}
        self.n = 0

    def store(self, number: str, text: str, *, from_me: bool, name: str = "Tester",
              mid: str | None = None) -> str:
        self.n += 1
        mid = mid or f"h{self.n}"
        self.chats.setdefault(number, []).append(
            {"id": mid, "from_me": from_me, "text": text, "push_name": name,
             "ts": int(time.time()) - 600 + self.n})
        return mid

    async def send_text(self, number, text, *, quoted=None):
        if number in self.fail_numbers:
            return None
        self.sent.append((number, text))
        return self.store(number, text, from_me=True, name="Marcelo")

    async def send_media_id(self, number, *, mediatype, mimetype, media_b64, filename, caption=""):
        self.media.append((number, caption, mediatype))
        return f"media{len(self.media)}"

    async def get_media_base64(self, message_id, *, convert_to_mp4=False):
        return {"base64": "QUJD", "mimetype": "image/jpeg"} if self.media_ok else None

    async def lid_twin(self, phone_jid):
        return self.lids.get(phone_jid)

    async def fetch_history(self, jid):
        return list(self.chats.get(jid.split("@")[0], []))

    def to(self, number: str) -> list:
        return [t for n, t in self.sent if n == number]


def settings(**over) -> Settings:
    base = dict(evolution_apikey="x", pay_enabled=True, pay_bank_jid=BANK_JID,
                owner_jid=OWNER_JID, owner_name="Marcelo", mary_trigger_tag="@lisa")
    base.update(over)
    return Settings(**base)


class World:
    def __init__(self, *, reasoner=None, s: Settings | None = None, seed: bool = True,
                 **over) -> None:
        self.s = s or settings(**over)
        self.now = [time.time()]
        self.hold = NoHold()
        self.evo = PayEvolution()
        self.echoes = InMemoryEchoes(ttl=3600)
        self.payments = self.desk = None
        tools = {}
        if self.s.pay_enabled and self.s.pay_bank_jid:
            self.payments = Payments(self.s, hold=self.hold, clock=lambda: self.now[0])
            self.desk = PayDesk(self.payments, self.evo, self.echoes, self.s)
            self.desk.retry_pause = 0
            self.payments.on_expired = self.desk.on_expired
            tool = PayService(self.s)
            tool.payments, tool.desk = self.payments, self.desk
            tools["pay"] = tool
        self.stub = reasoner or StubReasoner(classify_domain="web")
        self.sessions = InMemorySessions(ttl=60)
        self.deps = Deps(settings=self.s, evolution=self.evo, sessions=self.sessions,
                         echoes=self.echoes, trace=build_trace(), reasoner=self.stub, redis=None,
                         tools=tools, confirm_policies=confirm_policies(),
                         render_policies=render_policies(), resolve_gates=resolve_gates(),
                         payments=self.payments, paydesk=self.desk)
        self.graph = build_graph(self.deps, MemorySaver())
        self.n = 0
        if seed:
            self.evo.store(ANA_NO, f"Oi! Fica R$ 800 as duas consultas. Meu pix é {EMAIL_KEY}",
                           from_me=False, name="Ana Teste")

    async def say(self, text: str, *, jid: str = ANA_JID, mine: bool = True, alt: str | None = None,
                  store_as: str | None = None) -> dict:
        self.n += 1
        mid = f"m{self.n}"
        number = store_as or (alt or jid).split("@")[0]
        self.evo.store(number, text, from_me=mine, name="Marcelo" if mine else "Ana Teste", mid=mid)
        key = {"remoteJid": jid, "fromMe": mine, "id": mid}
        if alt:
            key["remoteJidAlt"] = alt
        raw = {"data": {"key": key, "message": {"conversation": text},
                        "messageTimestamp": int(time.time()),
                        "pushName": "Marcelo" if mine else "Ana Teste"}}
        config = {"configurable": {"thread_id": make_thread_id("secretaria", jid)}}
        return await self.graph.ainvoke({"raw": raw}, config=config)

    async def bank(self, message: dict, *, mine: bool = False) -> str:
        """One message in the bank's chat, delivered under its hidden id as in production."""
        self.n += 1
        return await self.desk.handle_bank({"data": {
            "key": {"remoteJid": BANK_LID, "remoteJidAlt": BANK_JID, "fromMe": mine,
                    "id": f"b{self.n}"},
            "message": message, "messageTimestamp": int(time.time())}})

    def send(self, amount="800.00", key=EMAIL_KEY, payee="Ana Teste", open_request=False,
             note="") -> dict:
        return {"actions": [{"task": "pay.send", "amount": amount, "pix_key": key, "payee": payee,
                             "why": "scripted", "note": note, "open_request": open_request}],
                "state": "close", "lang": "pt"}

    def ask(self, question, amount="", key="", open_request=False) -> dict:
        return {"actions": [{"task": "pay.ask", "question": question, "amount": amount,
                             "pix_key": key, "payee": "Ana Teste", "why": "scripted",
                             "open_request": open_request}], "state": "close", "lang": "pt"}

    def to(self, number: str) -> list:
        return self.evo.to(number)

    def held(self) -> dict:
        """jid -> ttl of every hold still standing, by replaying the calls."""
        out: dict = {}
        for kind, jids, ttl in self.hold.calls:
            for j in jids:
                if kind == "hold":
                    out[j] = ttl
                else:
                    out.pop(j, None)
        return out


# ============================ unit checks ================================================

def unit_checks() -> None:
    print("\nRouting: only the ORDER to pay is pay")
    for text in ("@lisa pay this", "@lisa paga isso", "@lisa faz o pix pra ela",
                 "@lisa pode pagar", "@lisa manda o pix", "@lisa faz o pagamento", "@lisa pay him"):
        check(f"yes: {text!r}", pay_matcher(text) == "yes")
    for text in ("@lisa marca uma reunião sobre o pagamento", "@lisa o que é pix?",
                 "@lisa quanto paga o INSS?", "@lisa quem paga a conta do jantar?",
                 "@lisa qual o telefone da Ana?", "@lisa agenda amanhã 15h"):
        check(f"no: {text!r}", pay_matcher(text) == "no")

    print("\nAmounts")
    check("'800.00' is 80000 cents", bank.parse_amount("800.00") == 80000)
    check("'6172.8' is 617280 cents", bank.parse_amount("6172.8") == 617280)
    check("'800' is 80000 cents", bank.parse_amount("800") == 80000)
    for bad in ("6.172", "6,172.80", "1.600,00", "", "0", "0.00", "oitocentos", "-5", None):
        check(f"{bad!r} is not an amount she may send", bank.parse_amount(bad) is None)
    check("the bank's 'R$ 1.600,00' reads as 160000", bank.parse_brl("valor de *R$ 1.600,00* para") == 160000)
    check("617280 prints as R$ 6.172,80", bank.fmt_brl(617280) == "R$ 6.172,80")
    check("amounts go to the bank the Brazilian way", bank.bank_amount(1234560) == "12.345,60")
    check("...round ones too", bank.bank_amount(50000) == "500,00" and bank.bank_amount(100000) == "1.000,00")

    print("\nPix keys")
    for key, kind in ((EMAIL_KEY, "email"), (UUID_KEY, "random"), (CNPJ_KEY, "cnpj"),
                      ("11222333000181", "cnpj"), ("123.456.789-09", "cpf_or_phone"),
                      ("+55 11 90000-0500", "phone"), ("(11) 90000-0500", "cpf_or_phone"),
                      (CODE_AMOUNT, "copy_paste")):
        check(f"{key[:24]!r} is {kind}", bank.key_kind(key) == kind, str(bank.key_kind(key)))
    for bad in ("banco 260 agência 0001 conta 12345-6", "Ana Teste", "", "12345",
                "34191.79001 01043.510047 91020.150008 1 90000000080000"):
        check(f"{bad[:24]!r} is no pix key", bank.key_kind(bad) is None, str(bank.key_kind(bad)))
    check("a CNPJ goes to the bank as digits", bank.clean_key(CNPJ_KEY) == "11222333000181")
    check("a key is found in a text that punctuates it",
          bank.key_in_text("11222333000181", f"CNPJ {CNPJ_KEY} (chave pix)"))
    check("...and a code broken over two lines",
          bank.key_in_text(CODE_AMOUNT, CODE_AMOUNT[:40] + "\n" + CODE_AMOUNT[40:]))
    check("a key that is not there is not found", not bank.key_in_text(UUID_KEY, "meu pix é outro"))
    check("two spellings of one key match", bank.same_key(CNPJ_KEY, "11222333000181") is True)
    check("a masked key cannot be compared", bank.same_key("***.456.789-**", "12345678909") is None)
    check("a code's own amount is read", bank.emv_amount(CODE_AMOUNT) == 1053)
    check("a code with no amount has none", bank.emv_amount(CODE_BARE) is None)

    print("\nWhat the bank is sent")
    check("a key and an amount: '<amount> para <key>'",
          bank.request_text(EMAIL_KEY, 80000) == f"800,00 para {EMAIL_KEY}")
    check("a copia-e-cola goes alone", bank.request_text(CODE_AMOUNT, 1053) == CODE_AMOUNT)

    print("\nHer note under a receipt")
    check("a short account is kept", bank.clean_note(" Extras: R$ 10,00 \n\n Obra:  R$ 5,00 ", EMAIL_KEY)
          == "Extras: R$ 10,00\nObra: R$ 5,00")
    check("one with the pix key in it is dropped", bank.clean_note(f"pix {EMAIL_KEY}", EMAIL_KEY) == "")
    check("a long one is dropped", bank.clean_note("\n".join(["x"] * 9), EMAIL_KEY) == "")

    print("\nWhat the bank says")
    c = bank.read_bank(card("1.600,00", "Ana Teste Advocacia", CNPJ_KEY))
    check("its summary is read: amount, payee, key",
          (c["kind"], c["amount"], c["payee"], c["key"]) ==
          ("card", 160000, "Ana Teste Advocacia", CNPJ_KEY), str(c))
    r = bank.read_bank(receipt("800,00", "Ana Teste"))
    check("its receipt is read", (r["kind"], r["amount"], r["payee"]) == ("receipt", 80000, "Ana Teste"))
    check("...also when it calls it a pagamento",
          bank.read_bank(receipt("10,53", "Tribunal Teste", "pagamento"))["kind"] == "receipt")
    check("'qual o valor' is a question", bank.read_bank(ASK_AMOUNT)["kind"] == "ask_amount")
    check("...and so is 'informe o valor'", bank.read_bank({"conversation":
          "Por favor, informe o valor que você deseja transferir para que eu possa realizar a "
          "transação."})["kind"] == "ask_amount")
    check("'informe a chave Pix' asks for the key", bank.read_bank(ASK_KEY)["kind"] == "ask_key")
    check("...also when it names the amount", bank.read_bank({"conversation":
          "Para que eu possa realizar a transação Pix de R$ 300,00, por favor, me forneça a "
          "chave Pix do destinatário."})["kind"] == "ask_key")
    check("over the channel's limit is a refusal", bank.read_bank(OVER_LIMIT)["kind"] == "refused")
    check("...and so is his own Cancelar", bank.read_bank({"conversation":
          "Seu pix foi cancelado. Caso precise de ajuda, estou à disposição."})["kind"] == "refused")
    bill = bank.read_bank({"templateMessage": {"hydratedTemplate": {"hydratedContentText":
           "Você confirma o *Pagamento* no valor de *R$ 320,15*?\n\n*Nome*: BANCO TESTE S.A\n"
           "*Documento*: 11.222.333/0001-81"}}})
    check("a bill's summary is a summary too",
          (bill["kind"], bill["amount"], bill["payee"]) == ("card", 32015, "BANCO TESTE S.A"), str(bill))
    check("the password prompt is nothing of hers", bank.read_bank(PASSWORD)["kind"] == "other")
    check("'aguarde' is nothing of hers", bank.read_bank(WAIT)["kind"] == "other")
    check("a text that only mentions a comprovante is no receipt",
          bank.read_bank({"conversation": "Segue o comprovante de R$ 800,00"})["kind"] == "other")

    print("\nThe contract")
    s = settings()
    sch = output_schema_for("pay", settings=s)
    check("the schema fits Anthropic's caps",
          count_unions(sch) <= 16 and count_optionals(sch) <= 24,
          f"{count_unions(sch)} unions, {count_optionals(sch)} optionals")
    prompt = system_prompt_for("pay", s)
    check("the prompt tells her never to write in the chat", "\"message\" is null on every turn" in prompt)
    check("pay is reachable from any chat, on his message",
          "pay" in routable({"is_self_chat": False}, SKILLS, s) and SKILLS["pay"].owner_only)
    check("the classifier is told about pay", "\"pay\"" in _classify_system("Marcelo", ["pay", "web"]))

    print("\nOff is the pre-feature build")
    off = settings(pay_enabled=False)
    check("PAY_ENABLED=false: not routable", "pay" not in routable({"is_self_chat": False}, SKILLS, off))
    check("...and no bank chat configured is off too",
          not settings(pay_bank_jid="").pay_on and "pay" not in
          routable({"is_self_chat": False}, SKILLS, settings(pay_bank_jid="")))
    check("...and the classifier is not told", "\"pay\"" not in _classify_system("Marcelo", ["web"]))
    check("...and no other skill's prompt mentions it",
          "pay.send" not in system_prompt_for("calendar", off)
          and "pay.send" not in system_prompt_for("web", off))

    print("\nCode's second look (pay_revise)")
    his = {"from_me": True, "chat_key": ANA_NO, "action_results": []}
    send = {"task": "pay.send", "amount": "800.00", "pix_key": EMAIL_KEY, "payee": "Ana",
            "why": "x", "open_request": False}
    out = pay_revise({"actions": [send], "message": "Vou pagar!", "state": "keep_listening"}, his, s)
    check("an action goes out with no message, and the window closes",
          out["message"] is None and out["state"] == "close" and out["actions"] == [send])
    out = pay_revise({"actions": [send, {**send, "amount": "900.00"}], "message": None,
                      "state": "close"}, his, s)
    check("two payments in one turn are one", out["actions"] == [send])
    out = pay_revise({"actions": [], "message": "Qual a chave pix?", "state": "awaiting_answer"}, his, s)
    check("a message in someone's chat becomes a question in his own",
          out["message"] is None and out["actions"][0]["task"] == "pay.ask"
          and out["actions"][0]["question"] == "Qual a chave pix?")
    mine = {**his, "chat_key": OWNER_NO}
    res = {"actions": [], "message": "Só faço pix.", "state": "close"}
    check("in his own chat she may answer him", pay_revise(res, mine, s) is res)
    out = pay_revise({"actions": [send], "message": None, "state": "close"},
                     {**his, "from_me": False}, s)
    check("someone else's turn: nothing happens", out["actions"] == [] and out["message"] is None)
    out = pay_revise({"actions": [], "message": "Feito!", "state": "close"},
                     {**his, "action_results": [{"task": "pay.send", "ok": True}]}, s)
    check("after an action ran, a read-back says nothing", out["message"] is None and out["actions"] == [])


# ============================ graph checks ===============================================

async def graph_checks() -> None:
    print("\nSure of both: one message to the bank, silence in the chat")
    w = World()
    w.stub.script = [w.send()]
    st = await w.say("@lisa pay this")
    check("routed to pay by the matcher", st.get("domain") == "pay")
    check("the bank got exactly '800,00 para <key>'", w.to(BANK_NO) == [f"800,00 para {EMAIL_KEY}"],
          str(w.evo.sent))
    check("nothing was said in the chat he called her in", w.to(ANA_NO) == [])
    check("nothing was said to him either", w.to(OWNER_NO) == [])
    check("her window in that chat is closed", not w.sessions.is_open(ANA_JID))
    rec = (w.payments.requested() or [None])[0]
    check("the payment is on record, waiting on the bank",
          rec is not None and rec["amount"] == 80000 and rec["pix_key"] == EMAIL_KEY
          and rec["origin"]["jid"] == ANA_JID and rec["origin"]["name"] == "Ana Teste", str(rec))
    check("the bank's chat is held under both of its ids",
          set(w.held()) == {BANK_JID, BANK_LID}, str(w.held()))
    check("the hold lasts the wait", all(1700 <= t <= 1800 for t in w.held().values()))
    check("only one model call was made", len(w.stub.calls) == 1)

    print("\nThe bank's chat, read with no model")
    calls = len(w.stub.calls)
    check("her own request coming back is ignored",
          await w.bank({"conversation": f"800,00 para {EMAIL_KEY}"}, mine=True) == "own")
    check("a summary that matches is let pass", await w.bank(card("800,00", "Ana Teste", EMAIL_KEY)) == "card_ok")
    check("...in silence", w.to(OWNER_NO) == [] and w.to(BANK_NO) == [f"800,00 para {EMAIL_KEY}"])
    check("his Confirmar is his", await w.bank({"templateButtonReplyMessage": {"selectedId": "APPROVED"}}, mine=True) == "own")
    check("the password prompt is not hers", await w.bank(PASSWORD) == "other")
    check("'aguarde' is not hers", await w.bank(WAIT) == "other")
    did = await w.bank(receipt("800,00", "Ana Teste"))
    check("the receipt is forwarded", did == "receipt_forwarded", did)
    check("...to the chat he called her in, as an image, under her header and her own line",
          w.evo.media == [(ANA_NO, "*[Assistente IA do Marcelo]:*\n\nAqui está o comprovante do "
                                   "pix.", "image")], str(w.evo.media))
    check("...not the bank's own caption", "Esse é o comprovante" not in w.evo.media[0][1])
    check("...and it will not wake her as his own message", w.echoes.is_ours(ANA_JID, "media1"))
    check("the payment is done", w.payments.requested() == []
          and w.payments.get(rec["pay_id"])["status"] == "done")
    check("the bank's chat is let go", w.held() == {}, str(w.held()))
    check("no model was called for any of it", len(w.stub.calls) == calls)
    check("a second receipt goes nowhere",
          await w.bank(receipt("800,00", "Ana Teste")) == "nothing_waiting" and len(w.evo.media) == 1)

    print("\nA key paid before from this chat")
    w.evo.chats[ANA_NO] = []
    w.evo.store(ANA_NO, "Faltaram R$ 150 da consulta de hoje", from_me=False, name="Ana Teste")
    w.stub.script = [w.send(amount="150.00")]
    await w.say("@lisa paga isso")
    check("the prompt lists the key he paid before", EMAIL_KEY in w.stub.calls[-1]["system"]
          and "paid before" in w.stub.calls[-1]["system"])
    check("...and it may be used though the chat no longer shows it",
          w.to(BANK_NO)[-1] == f"150,00 para {EMAIL_KEY}")

    print("\nThe bank understood something else")
    w = World()
    w.stub.script = [w.send()]
    await w.say("@lisa pay this")
    did = await w.bank(card("1.600,00", "Ana Teste", EMAIL_KEY))
    check("a summary with another amount is caught", did == "card_mismatch_amount", did)
    note = (w.to(OWNER_NO) or [""])[-1]
    check("he is warned in his own chat, with both amounts, before he confirms",
          "R$ 800,00" in note and "R$ 1.600,00" in note and "Não confirme" in note, note)
    check("...under her header", note.startswith("*[Assistente IA do Marcelo]:*"))
    did = await w.bank(receipt("1.600,00", "Ana Teste"))
    check("a receipt for the wrong amount is not forwarded", did != "receipt_forwarded" and w.evo.media == [], did)
    check("he corrects it in the bank's chat: the new summary clears the warning",
          await w.bank(card("800,00", "Ana Teste", EMAIL_KEY)) == "card_corrected")
    check("...and the right receipt is forwarded",
          await w.bank(receipt("800,00", "Ana Teste")) == "receipt_forwarded" and len(w.evo.media) == 1)

    w = World()
    w.stub.script = [w.send()]
    await w.say("@lisa pay this")
    did = await w.bank(card("800,00", "Outra Pessoa", "outra.pessoa@exemplo-teste.com"))
    check("a summary with another key is caught", did == "card_mismatch_key", did)
    check("...and he is told which", "outra.pessoa@exemplo-teste.com" in (w.to(OWNER_NO) or [""])[-1])

    print("\nA pix of his own while she waits is his business")
    w = World()
    w.stub.script = [w.send()]
    await w.say("@lisa pay this")
    did = await w.bank(receipt("250,00", "Encanador Teste"))
    check("a receipt for another amount is not forwarded", w.evo.media == [], did)
    check("...and the payment still waits", len(w.payments.requested()) == 1)

    print("\nNot sure: she asks him, in his own chat")
    w = World()
    w.evo.chats[ANA_NO] = []
    w.evo.store(ANA_NO, "Total: R$ 12.345,60. Can you send 50% today?", from_me=False, name="Ana Teste")
    w.stub.script = [{**w.ask("O valor é R$ 6.172,80 (50% de R$ 12.345,60). Qual é a chave pix da "
                              "Ana?", amount="6172.80"), "lang": "en"}]
    await w.say("@lisa pay this")
    check("nothing is said in the chat he called her in", w.to(ANA_NO) == [])
    check("nothing is sent to the bank", w.to(BANK_NO) == [])
    q = (w.to(OWNER_NO) or [""])[-1]
    check("the question reaches his own chat, saying which chat it is about",
          "Payment asked in the chat with Ana Teste:" in q and "Qual é a chave pix da Ana?" in q, q)
    ask = w.payments.asking()
    check("the request is on record, asking", ask is not None and ask["amount"] == 617280
          and ask["origin"]["jid"] == ANA_JID)
    check("his own chat is held under both of its ids", set(w.held()) == {OWNER_JID, OWNER_LID}, str(w.held()))

    w.stub.script = [{"actions": [], "message": None, "state": "keep_listening", "lang": "pt"}]
    st = await w.say("comprar pão", jid=OWNER_LID, alt=OWNER_JID)
    check("a note to himself wakes her (under the chat's hidden id too), and she lets it pass",
          st.get("trigger") == "pay" and w.to(OWNER_NO)[-1] == q and w.payments.asking() is not None)
    w.sessions.close(OWNER_LID)

    w.stub.script = [{**w.send(amount="6172.80", key="12.345.678/0001-95", open_request=True,
                               note="Extras: R$ 6.172,80 (50% of R$ 12.345,60)"), "lang": "pt"}]
    st = await w.say("a chave é o CNPJ 12.345.678/0001-95", jid=OWNER_JID)
    check("his plain answer there wakes her, with no tag and no window",
          st.get("trigger") == "pay" and st.get("domain") == "pay", f"{st.get('trigger')} {st.get('domain')}")
    seen = w.stub.calls[-1]
    check("she is shown the open request, and what was said in the other chat",
          "OPEN REQUEST" in seen["system"] and "Can you send 50% today?" in seen["system"])
    check("...and her own question, in the chat", "Qual é a chave pix da Ana?" in str(seen["messages"]))
    check("the bank is asked with his key and the amount she had",
          w.to(BANK_NO) == ["6.172,80 para 12345678000195"], str(w.to(BANK_NO)))
    rec = (w.payments.requested() or [{}])[0]
    check("the payment still belongs to the chat he called her in",
          (rec.get("origin") or {}).get("jid") == ANA_JID and w.payments.asking() is None)
    check("his own chat is let go, the bank's is held", set(w.held()) == {BANK_JID, BANK_LID}, str(w.held()))
    await w.bank(card("6.172,80", "Ana Teste Ltda", "12.345.678/0001-95"))
    check("the bank's punctuation of the key is no mismatch", len(w.to(OWNER_NO)) == 1)
    check("the receipt goes to that chat",
          await w.bank(receipt("6.172,80", "Ana Teste Ltda")) == "receipt_forwarded"
          and w.evo.media[-1][0] == ANA_NO)
    check("...with how the amount was reached under her line, in that chat's language",
          w.evo.media[-1][1] == "*[Marcelo's AI Assistant]:*\n\nHere is the pix receipt.\n"
                                "Extras: R$ 6.172,80 (50% of R$ 12.345,60)", w.evo.media[-1][1])
    check("she was told which language that chat reads", 'write it in "en"' in seen["system"])
    st = await w.say("comprar leite", jid=OWNER_JID)
    check("with nothing asking, his own chat is his again", st.get("decision") == "stop")

    print("\nA key she did not read in the chat is asked about, not sent")
    w = World()
    w.stub.script = [w.send(key=UUID_KEY)]
    await w.say("@lisa pay this")
    q = (w.to(OWNER_NO) or [""])[-1]
    check("the bank is not asked", w.to(BANK_NO) == [])
    check("he is asked to confirm the key she came up with", UUID_KEY in q and "não está escrita" in q, q)
    w.stub.script = [w.send(key=UUID_KEY, open_request=True)]
    await w.say("sim", jid=OWNER_JID)
    check("his yes sends it", w.to(BANK_NO) == [f"800,00 para {UUID_KEY}"], str(w.to(BANK_NO)))

    for label, key in (("a bank account", "banco 260 ag 0001 conta 12345-6"), ("no key", "")):
        w = World()
        w.stub.script = [w.send(key=key)]
        await w.say("@lisa pay this")
        check(f"{label} is never sent to the bank: she asks for the key",
              w.to(BANK_NO) == [] and "chave" in (w.to(OWNER_NO) or [""])[-1].lower())
    w = World()
    w.stub.script = [w.send(amount="1.600,00")]
    await w.say("@lisa pay this")
    check("an amount she cannot be held to is asked about",
          w.to(BANK_NO) == [] and "Qual o valor" in (w.to(OWNER_NO) or [""])[-1])

    print("\nShe writes a message instead of asking")
    w = World()
    w.stub.script = [{"actions": [], "message": "Qual a chave pix?", "state": "awaiting_answer", "lang": "pt"}]
    await w.say("@lisa pay this")
    check("it goes to his own chat, not to the chat with Ana",
          w.to(ANA_NO) == [] and "Qual a chave pix?" in (w.to(OWNER_NO) or [""])[-1])

    print("\nHe calls it off")
    w.stub.script = [{"actions": [{"task": "pay.drop", "reason": "he said so", "open_request": True}],
                      "state": "close", "lang": "pt"}]
    await w.say("deixa, eu mesmo pago", jid=OWNER_JID)
    check("the request is dropped and he is told", w.payments.asking() is None
          and "deixei esse pagamento" in w.to(OWNER_NO)[-1] and w.to(BANK_NO) == [])
    check("his own chat is let go", w.held() == {}, str(w.held()))

    print("\nCopia e cola")
    w = World()
    w.evo.store(ANA_NO, CODE_AMOUNT, from_me=False, name="Ana Teste")
    w.stub.script = [w.send(amount="", key=CODE_AMOUNT)]
    await w.say("@lisa pay this")
    check("the code goes to the bank alone", w.to(BANK_NO) == [CODE_AMOUNT])
    check("the amount is the code's own", w.payments.requested()[0]["amount"] == 1053)
    w = World()
    w.evo.store(ANA_NO, CODE_BARE, from_me=False, name="Ana Teste")
    w.stub.script = [w.send(amount="", key=CODE_BARE)]
    await w.say("@lisa pay this")
    check("a code with no amount is sent, amount unknown",
          w.to(BANK_NO) == [CODE_BARE] and w.payments.requested()[0]["amount"] is None)
    await w.bank(card("42,00", "Loja Teste", CODE_BARE))
    check("the bank's summary gives the amount", w.payments.requested()[0]["amount"] == 4200)
    check("...and its receipt is forwarded",
          await w.bank(receipt("42,00", "Loja Teste", "pagamento")) == "receipt_forwarded")

    print("\nThe bank asks how much")
    w = World()
    w.stub.script = [w.send()]
    await w.say("@lisa pay this")
    check("she answers with the amount", await w.bank(ASK_AMOUNT) == "amount_sent"
          and w.to(BANK_NO)[-1] == "800,00")
    check("...once", await w.bank(ASK_AMOUNT) == "ask_amount_unanswered" and len(w.to(BANK_NO)) == 2)

    check("it asks for the key: she answers with the key, once",
          await w.bank(ASK_KEY) == "key_sent" and w.to(BANK_NO)[-1] == EMAIL_KEY
          and await w.bank(ASK_KEY) == "ask_key_unanswered")

    print("\nThe bank refuses")
    w = World()
    w.stub.script = [w.send()]
    await w.say("@lisa pay this")
    did = await w.bank(OVER_LIMIT)
    check("the payment is closed, quietly: the bank has told him itself",
          did == "refused" and w.payments.requested() == [] and w.to(OWNER_NO) == [] and w.held() == {},
          f"{did} {w.to(OWNER_NO)} {w.held()}")
    w.now[0] += 40 * 60
    await w.payments.sweep_once()
    check("...and no note about waiting follows", w.to(OWNER_NO) == [])

    print("\nOne request, one message to the bank")
    w = World()
    w.stub.script = [w.send(), w.send()]
    await w.say("@lisa pay this")
    await w.say("@lisa pay this")
    check("the same payment asked twice in a row reaches the bank once", len(w.to(BANK_NO)) == 1)

    print("\nOnly he can ask")
    w = World()
    w.sessions.open(ANA_JID)
    w.stub.script = [w.send()]
    await w.say("@lisa pay this", mine=False)
    check("her name in someone else's message does nothing", w.to(BANK_NO) == [] and w.to(OWNER_NO) == [])
    tool = w.deps.tools["pay"]
    res = await tool.run("send", {"amount": "800.00", "pix_key": EMAIL_KEY, "payee": "x", "why": "x",
                                  "open_request": False, "_owner": False, "_said": EMAIL_KEY,
                                  "_chat": {"jid": ANA_JID, "key": ANA_NO}})
    check("the handler itself refuses a turn that is not his", w.to(BANK_NO) == [] and res["ok"])

    print("\nThe bank cannot be reached")
    w = World()
    w.evo.fail_numbers.add(BANK_NO)
    w.stub.script = [w.send()]
    await w.say("@lisa pay this")
    check("he is told, and nothing waits", "Nada foi feito" in (w.to(OWNER_NO) or [""])[-1]
          and w.payments.requested() == [])

    print("\nThe receipt cannot be fetched")
    w = World()
    w.stub.script = [w.send()]
    await w.say("@lisa pay this")
    w.evo.media_ok = False
    did = await w.bank(receipt("800,00", "Ana Teste"))
    check("he is told to forward it himself", did == "receipt_not_forwarded"
          and "Encaminhe você" in (w.to(OWNER_NO) or [""])[-1])

    print("\nRunning out of time")
    w = World()
    w.stub.script = [w.send()]
    await w.say("@lisa pay this")
    w.now[0] += 20 * 60
    check("inside the wait nothing expires", await w.payments.sweep_once() == [])
    w.now[0] += 15 * 60
    gone = await w.payments.sweep_once()
    check("past it the payment is closed", len(gone) == 1 and gone[0]["status"] == "expired")
    check("...he is told", "parei de esperar" in (w.to(OWNER_NO) or [""])[-1])
    check("...and the bank's chat is let go", w.held() == {})
    check("a receipt after that is not forwarded",
          await w.bank(receipt("800,00", "Ana Teste")) == "nothing_waiting" and w.evo.media == [])
    w = World()
    w.stub.script = [w.ask("Qual a chave?")]
    await w.say("@lisa pay this")
    w.now[0] += 31 * 60
    await w.payments.sweep_once()
    check("a question he never answered is closed, and he is told",
          w.payments.asking() is None and "encerrei o pedido" in w.to(OWNER_NO)[-1] and w.held() == {})

    print("\nA new question replaces the one before")
    w = World()
    w.stub.script = [w.ask("Qual a chave da Ana?"), w.ask("Qual a chave do grupo?")]
    await w.say("@lisa pay this")
    first = w.payments.asking()["pay_id"]
    await w.say("@lisa pay this", jid="120363000000000001@g.us")
    now = w.payments.asking()
    check("only the newest asks", now["pay_id"] != first and w.payments.get(first)["status"] == "dropped")
    check("a group is named as a group", "Pagamento pedido em um grupo:" in w.to(OWNER_NO)[-1])

    print("\nThe paid key goes on the person's contact card, and is read from it")
    from app.directory import Directory
    from app.tools.people import pix_of, view

    check("a card's custom field labelled Pix is its pix key",
          pix_of({"userDefined": [{"key": "Site", "value": "x.com"}, {"key": "pix", "value": EMAIL_KEY},
                                  {"key": "Chave  PIX", "value": "11222333000181"}]})
          == [EMAIL_KEY, "11222333000181"])
    check("...and is part of what the address book keeps", view({"resourceName": "people/a",
          "userDefined": [{"key": "Pix", "value": EMAIL_KEY}]})["pix"] == [EMAIL_KEY])

    class PixPeople:
        """Google's side of a card's custom fields."""

        def __init__(self) -> None:
            self.fields = {"people/ana": [{"key": "Site", "value": "ana.example"}]}
            self.calls: list = []
            self.fail = False

        def _person(self, rn):
            return {"resourceName": rn, "etag": "e", "names": [{"displayName": "Bibi"}],
                    "phoneNumbers": [{"value": f"+{ANA_NO}", "canonicalForm": f"+{ANA_NO}"}],
                    "userDefined": list(self.fields[rn]), "metadata": {"sources": [{"etag": "s"}]}}

        def add_pix(self, rn, key):
            self.calls.append(("add", rn, key))
            if self.fail:
                raise RuntimeError("google is away")
            if key not in [u["value"] for u in self.fields[rn] if u["key"] == "Pix"]:
                self.fields[rn].append({"key": "Pix", "value": key})
            return self._person(rn)

        def set_pix(self, rn, key):
            self.calls.append(("set", rn, key))
            self.fields[rn] = [u for u in self.fields[rn] if u["key"] != "Pix"] + [
                {"key": "Pix", "value": key}]
            return self._person(rn)

    def with_book(w: World, ready: bool = True):
        people = PixPeople()
        d = Directory(w.s, people=people)
        # Saved under what he calls her, which is not the name WhatsApp or the bank shows.
        d.load([view(people._person("people/ana"))], ready=ready)
        w.desk.directory = w.deps.tools["pay"].directory = w.deps.directory = d
        w.payments.on_sweep = w.desk.save_keys
        return d, people

    w = World()
    d, people = with_book(w)
    w.graph = build_graph(w.deps, MemorySaver())
    w.stub.script = [w.send()]
    await w.say("@lisa pay this")
    await w.bank(card("800,00", "Ana Paula Teste", EMAIL_KEY))
    await w.bank(receipt("800,00", "Ana Paula Teste"))
    check("after the receipt, the key is written on her card",
          people.calls == [("add", "people/ana", EMAIL_KEY)], str(people.calls))
    check("...beside what the card already had", {"key": "Site", "value": "ana.example"} in people.fields["people/ana"])
    check("...and the address book holds it at once", d.chat_partner(ANA_NO)["pix"] == [EMAIL_KEY])
    await w.payments.sweep_once()
    check("it is written once", len(people.calls) == 1)

    w.evo.chats[ANA_NO] = []
    w.evo.store(ANA_NO, "Faltaram R$ 150 de ontem", from_me=False, name="Ana Teste")
    w.stub.script = [w.send(amount="150.00")]
    await w.say("@lisa paga isso")
    seen = w.stub.calls[-1]["system"]
    check("the next time, she is shown the key on the card", f"contact card (the one to use for a "
          f"payment to this person): {EMAIL_KEY}" in seen, seen[-600:])
    check("...and not the same key again as 'paid before'", "has paid from this chat before" not in seen)
    check("...and may send to it with no key in the chat", w.to(BANK_NO)[-1] == f"150,00 para {EMAIL_KEY}")

    ok = await d.set_pix("people/ana", "11900000500")
    check("he names another key: it becomes the card's only one",
          ok and d.chat_partner(ANA_NO)["pix"] == ["11900000500"]
          and [u for u in people.fields["people/ana"] if u["key"] == "Pix"]
          == [{"key": "Pix", "value": "11900000500"}])
    w.evo.chats[ANA_NO] = []
    w.evo.store(ANA_NO, "E mais R$ 90 do táxi", from_me=False, name="Ana Teste")
    w.stub.script = [w.send(amount="90.00", key="11900000500")]
    await w.say("@lisa paga isso")
    seen = w.stub.calls[-1]["system"]
    check("the new key is the one she is shown, and the old one is not",
          "11900000500" in seen and EMAIL_KEY not in seen)
    check("...and the one that goes to the bank", w.to(BANK_NO)[-1] == "90,00 para 11900000500")

    w = World(seed=False)
    d, people = with_book(w)
    w.graph = build_graph(w.deps, MemorySaver())
    w.evo.store(ANA_NO, f"Orçamento da Loja Teste: R$ 800. O pix da loja é {EMAIL_KEY}",
                from_me=False, name="Ana Teste")
    w.stub.script = [w.send(payee="Loja Teste Ltda")]
    await w.say("@lisa pay this")
    await w.bank(card("800,00", "Loja Teste Ltda", EMAIL_KEY))
    await w.bank(receipt("800,00", "Loja Teste Ltda"))
    check("a key paid to someone else from her chat does not go on her card",
          people.calls == [] and w.payments.done_since(0)[0]["card_saved"] == "nobody")

    print("\nA key learned as it comes up in the conversation")
    w = World(seed=False)
    d, people = with_book(w)
    w.graph = build_graph(w.deps, MemorySaver())
    w.evo.store(ANA_NO, f"Meu pix é {EMAIL_KEY}. Te passo o valor depois", from_me=False, name="Ana Teste")
    w.stub.script = [w.ask("Qual o valor?", key=EMAIL_KEY)]
    await w.say("@lisa paga a Ana")
    check("she wrote her key: it is on her card before anything is paid",
          d.chat_partner(ANA_NO)["pix"] == [EMAIL_KEY] and w.to(BANK_NO) == [], str(people.calls))
    w.stub.script = [w.send(amount="300.00", key=EMAIL_KEY, open_request=True)]
    await w.say("300", jid=OWNER_JID)
    check("...and the payment goes on as before", w.to(BANK_NO) == [f"300,00 para {EMAIL_KEY}"])

    w = World(seed=False)
    d, people = with_book(w)
    w.graph = build_graph(w.deps, MemorySaver())
    w.evo.store(ANA_NO, f"Pode mandar R$ 120. O pix dela é {EMAIL_KEY}", from_me=False, name="Ana Teste")
    w.stub.script = [w.ask("Qual a chave?")]
    await w.say("@lisa paga isso")
    w.stub.script = [w.send(amount="120.00", key="11900000500", open_request=True)]
    await w.say("a chave dela é 11900000500", jid=OWNER_JID)
    check("his answer with her key, in his own chat, is learned for her card too",
          d.chat_partner(ANA_NO)["pix"] == ["11900000500"], str(people.calls))

    w = World(seed=False)
    d, people = with_book(w)
    people.fields["people/ana"].append({"key": "Pix", "value": UUID_KEY})
    d.load([view(people._person("people/ana"))])
    w.graph = build_graph(w.deps, MemorySaver())
    w.evo.store(ANA_NO, f"Mudei de banco, meu pix agora é {EMAIL_KEY}. São R$ 50", from_me=False,
                name="Ana Teste")
    w.stub.script = [w.send(amount="50.00", key=EMAIL_KEY)]
    await w.say("@lisa paga isso")
    check("a new key written in the chat is the one paid", w.to(BANK_NO) == [f"50,00 para {EMAIL_KEY}"])
    check("...but the card keeps the key it had: changing it is his to ask",
          d.chat_partner(ANA_NO)["pix"] == [UUID_KEY] and people.calls == [], str(people.calls))

    w = World()
    d, people = with_book(w)
    w.graph = build_graph(w.deps, MemorySaver())
    w.evo.store(ANA_NO, CODE_AMOUNT, from_me=False, name="Ana Teste")
    w.stub.script = [w.send(amount="", key=CODE_AMOUNT)]
    await w.say("@lisa pay this")
    await w.bank(receipt("10,53", "Ana Teste", "pagamento"))
    check("a copia-e-cola is never kept as her key", people.calls == [])

    w = World()
    d, people = with_book(w, ready=False)
    w.graph = build_graph(w.deps, MemorySaver())
    w.stub.script = [w.send()]
    await w.say("@lisa pay this")
    await w.bank(receipt("800,00", "Ana Teste"))
    check("with the address book not loaded yet, nothing is written", people.calls == [])
    d._ready = True
    people.fail = True
    await w.payments.sweep_once()
    check("...Google away: tried, not saved, the payment itself untouched",
          len(people.calls) == 1 and w.payments.done_since(0)[0].get("card_saved") is None)
    people.fail = False
    await w.payments.sweep_once()
    check("...and the next sweep puts it there", d.chat_partner(ANA_NO)["pix"] == [EMAIL_KEY]
          and w.payments.done_since(0)[0]["card_saved"] == "yes")

    print("\nHis own id is learned after boot, as in production")
    from app.deps import build_deps

    late = settings(owner_jid="", anthropic_api_key="sk-ant-test-x")
    deps = build_deps(late)
    check("payments are built before his id is known",
          deps.payments is not None and deps.paydesk is not None
          and deps.tools["pay"].payments is deps.payments and deps.tools["pay"].desk is deps.paydesk)
    check("...and the skill stays out of reach until it is", not late.pay_on
          and "pay" not in routable({"is_self_chat": False}, SKILLS, late))
    w = World(owner_jid="")
    w.s.owner_jid = OWNER_JID   # what the lifespan does once Evolution answers
    w.stub.script = [w.ask("Qual a chave?")]
    await w.say("@lisa pay this")
    check("once it is, a question reaches his own chat and that chat is held",
          "Qual a chave?" in (w.to(OWNER_NO) or [""])[-1] and set(w.held()) == {OWNER_JID, OWNER_LID},
          f"{w.to(OWNER_NO)} {w.held()}")
    w.stub.script = [w.send(open_request=True)]
    st = await w.say(EMAIL_KEY, jid=OWNER_JID)
    check("...and his answer there is heard", st.get("trigger") == "pay"
          and w.to(BANK_NO) == [f"800,00 para {EMAIL_KEY}"], f"{st.get('trigger')} {w.to(BANK_NO)}")

    print("\nAt the door (app/main.py): the bank's chat never reaches the graph")
    from types import SimpleNamespace

    from fastapi import BackgroundTasks

    from app import main

    class FixDesk:
        async def handle_reply(self, body):
            return "ok"

    async def door(w, key: dict, text: str) -> str:
        """Which of the three takes this message: the pay desk, the fix desk or the graph."""
        door.n += 1
        body = {"data": {"key": {**key, "id": f"door{door.n}"}, "message": {"conversation": text}}}

        class Req:
            app = SimpleNamespace(state=SimpleNamespace(deps=w.deps, fixdesk=fix))

            async def json(self):
                return body

        bg = BackgroundTasks()
        await main.webhook(Req(), bg)
        fn = bg.tasks[0].func
        return {w.desk.handle_bank if w.desk else None: "pay_desk", fix.handle_reply: "fix_desk",
                main._run: "graph"}.get(fn, "?")

    door.n = 0
    fix = FixDesk()
    w = World()
    bank_key = {"remoteJid": BANK_LID, "remoteJidAlt": BANK_JID, "fromMe": False}
    check("a message from the bank goes to the desk", await door(w, bank_key, "Aguarde") == "pay_desk")
    check("...under its phone id too",
          await door(w, {"remoteJid": BANK_JID, "fromMe": False}, "Aguarde") == "pay_desk")
    check("...and so does his own untagged message there",
          await door(w, {**bank_key, "fromMe": True}, "Confirmar") == "pay_desk")
    check("his tagged message there is still his call to her",
          await door(w, {**bank_key, "fromMe": True}, "@lisa quanto eu paguei?") == "graph")
    check("any other chat goes to the graph",
          await door(w, {"remoteJid": ANA_JID, "fromMe": False}, "oi") == "graph")
    mine = {"remoteJid": OWNER_JID, "fromMe": True}
    check("his 'fix it' with no payment asking goes to the graph, as before",
          await door(w, mine, "fix it") == "graph")
    w.stub.script = [w.ask("Qual a chave?")]
    await w.say("@lisa pay this")
    check("while she waits on his answer, his 'fix it' is handed back to the fix desk",
          await door(w, mine, "fix it") == "fix_desk")
    check("...and anything else of his goes to the graph, for the payment",
          await door(w, mine, "a chave é essa") == "graph")
    off = World(pay_enabled=False)
    check("with payments off, the bank's chat is a chat like any other",
          await door(off, bank_key, "Aguarde") == "graph")

    print("\nPAY_ENABLED=false")
    w = World(pay_enabled=False)
    w.stub.script = [{"message": "ok", "lang": "pt"}]
    st = await w.say("@lisa pay this")
    check("the turn is the pre-feature one", st.get("domain") != "pay" and w.to(BANK_NO) == [])
    domain, how = await route_domain({"text": "@lisa pay this", "from_me": True}, w.s, reasoner=None)
    check("the router does not know pay", domain != "pay", f"{domain} via {how}")


async def chat_phone_checks() -> None:
    """"O pix dele é esse número": the number of a one-to-one chat is a key she is shown and
    may send, though it is written nowhere in the chat."""
    key = "12900000500"  # ANA_NO as the bank reads it
    print("\nThe chat's own number as a pix key")
    check("a WhatsApp number becomes area code + number", bank.phone_key(ANA_NO) == key)
    check("...with the ninth digit an old account lacks", bank.phone_key("551280000500") == "12980000500")
    check("...from a jid-less spelling too", bank.phone_key("+55 (12) 90000-0500") == key)
    for bad in ("14155550100", "351912345678", "551233334444", "", None, "5512300005000"):
        check(f"{bad!r} makes no pix key", bank.phone_key(bad) is None, str(bank.phone_key(bad)))
    check("spellings of the number are that number",
          bank.is_phone_key("+55 12 90000-0500", ANA_NO) and bank.is_phone_key(key, ANA_NO))
    check("another number is not", not bank.is_phone_key("12900000501", ANA_NO))

    w = World(seed=False)
    w.evo.store(ANA_NO, "boa demais", from_me=False, name="Ana Teste")
    w.stub.script = [w.send(amount="10.00", key=key)]
    await w.say("@lisa manda um pix de 10 pra ana. o pix dela é esse nro de celular")
    system = w.stub.calls[-1].get("system") if isinstance(w.stub.calls[-1], dict) else str(w.stub.calls[-1])
    check("she is shown the number of the chat", key in str(system) or key in str(w.stub.calls[-1]),
          str(w.stub.calls[-1])[-400:])
    check("the bank is asked with the chat's number", w.to(BANK_NO) == [f"10,00 para {key}"],
          f"bank {w.to(BANK_NO)}, he {w.to(OWNER_NO)}")
    check("...and he is asked nothing", w.to(OWNER_NO) == [] and w.to(ANA_NO) == [])

    w = World(seed=False)
    w.stub.script = [w.send(amount="10.00", key="+55 12 90000-0500")]
    await w.say("@lisa manda um pix de 10 pra ana, pix é o celular")
    check("any spelling of it goes to the bank in the bank's form",
          w.to(BANK_NO) == [f"10,00 para {key}"], str(w.to(BANK_NO)))

    w = World(seed=False)
    w.stub.script = [w.send(amount="10.00", key="12900000501")]
    await w.say("@lisa manda um pix de 10 pra ana, pix é o celular")
    check("a number that is not this chat's is still checked with him",
          w.to(BANK_NO) == [] and w.payments.asking() is not None, str(w.to(BANK_NO)))

    w = World(seed=False)
    w.stub.script = [w.ask("Qual é o número?", amount="10.00"),
                     w.send(amount="10.00", key=key, open_request=True)]
    await w.say("@lisa manda um pix de 10 pra ana")
    await w.say("o pix é o celular dela", jid=OWNER_JID)
    check("from his own chat, the number of the chat he called her in is good too",
          w.to(BANK_NO) == [f"10,00 para {key}"], f"bank {w.to(BANK_NO)}, he {w.to(OWNER_NO)}")


CAIO_NO, DUDA_NO, GROUP = "5512900000700", "5512900000800", "120363000000000002@g.us"
CAIO_KEY, DUDA_KEY = "12900000700", "12900000800"


def book(w: World, cards: list) -> None:
    """An address book of made-up cards, wired where production wires it."""
    from app.directory import Directory

    d = Directory(w.s)
    d.load([{"resource_name": f"people/{i}", "emails": [], "nicknames": [], "pix": [],
             "source": "google", **c} for i, c in enumerate(cards)])
    w.desk.directory = w.deps.tools["pay"].directory = w.deps.directory = d
    w.graph = build_graph(w.deps, MemorySaver())


def group_line(w: World, number: str, name: str, text: str) -> None:
    w.evo.n += 1
    w.evo.chats.setdefault(GROUP.split("@")[0], []).append(
        {"id": f"g{w.evo.n}", "from_me": False, "text": text, "push_name": name,
         "participant": f"{number}@s.whatsapp.net", "ts": int(time.time()) - 600 + w.evo.n})


async def contact_phone_checks() -> None:
    """"O pix do Caio é o celular dele", where no chat number answers it: his own chat and a
    group. The number comes off the contact card, or off the group the person writes in."""
    caio = {"name": "Caio Teste", "phones": ["+55 12 90000-0700"]}
    ask_caio = "@lisa manda um pix de 10 pro Caio, o pix dele é o celular"

    print("\nA named person's number, from his contacts")
    w = World(seed=False)
    book(w, [caio])
    w.stub.script = [w.send(amount="10.00", key=CAIO_KEY, payee="Caio")]
    await w.say(ask_caio, jid=OWNER_JID)
    seen = w.stub.calls[-1]["system"]
    check("in his own chat she is shown the number on the card",
          f"- Caio Teste (in Marcelo's contacts): {CAIO_KEY}" in seen, seen[-500:])
    check("...and the bank is asked with it", w.to(BANK_NO) == [f"10,00 para {CAIO_KEY}"],
          f"bank {w.to(BANK_NO)}, he {w.to(OWNER_NO)}")

    w = World(seed=False)
    book(w, [caio])
    w.stub.script = [w.send(amount="10.00", key=CAIO_KEY, payee="Pedro Teste")]
    await w.say("@lisa manda um pix de 10 pro Pedro, o pix dele é o celular", jid=OWNER_JID)
    check("a card's number for somebody of another name is checked with him",
          w.to(BANK_NO) == [] and w.payments.asking() is not None, str(w.to(BANK_NO)))

    w = World(seed=False)
    book(w, [caio])
    w.stub.script = [w.send(amount="10.00", key="12900000701", payee="Caio")]
    await w.say(ask_caio, jid=OWNER_JID)
    check("a number that is on no card of that name is checked with him",
          w.to(BANK_NO) == [] and w.payments.asking() is not None, str(w.to(BANK_NO)))

    w = World(seed=False)
    book(w, [{"name": "Bia Um", "phones": ["+55 12 90000-0901"]},
             {"name": "Bia Dois", "phones": ["+55 12 90000-0902"]}])
    w.stub.script = [w.ask("Qual Bia?", amount="10.00")]
    await w.say("@lisa manda um pix de 10 pra Bia, o pix dela é o celular", jid=OWNER_JID)
    seen = w.stub.calls[-1]["system"]
    check("a name that fits two cards is a question, with no number shown",
          "fits more than one person" in seen and "Bia Um" in seen and "129000009" not in seen,
          seen[-500:])

    w = World(seed=False)
    book(w, [{"name": "Caio Teste", "phones": ["+55 12 90000-0700", "+55 12 90000-0710"]}])
    w.stub.script = [w.ask("Qual número?", amount="10.00")]
    await w.say(ask_caio, jid=OWNER_JID)
    check("a card with two numbers says so", "(more than one number: ask which)"
          in w.stub.calls[-1]["system"])

    w = World(seed=False)
    book(w, [caio])
    w.stub.script = [w.send(amount="10.00", key=EMAIL_KEY)]
    w.evo.store(ANA_NO, f"Meu pix é {EMAIL_KEY}", from_me=False, name="Ana Teste")
    await w.say("@lisa pay this")
    check("a turn that names nobody lists nobody",
          "Phone numbers of people" not in w.stub.calls[-1]["system"])

    print("\nA named person's number, from the group they write in")
    gkey = GROUP.split("@")[0]
    w = World(seed=False)
    group_line(w, DUDA_NO, "Duda Teste", "bora")
    group_line(w, CAIO_NO, "Caio Teste", "fechou")
    w.stub.script = [w.send(amount="25.00", key=DUDA_KEY, payee="Duda")]
    await w.say("@lisa manda um pix de 25 pra Duda, o pix dela é o celular", jid=GROUP, store_as=gkey)
    seen = w.stub.calls[-1]["system"]
    check("she is shown the number of the one he named, and only theirs",
          f"- Duda Teste (writes in this chat): {DUDA_KEY}" in seen and CAIO_KEY not in seen, seen[-500:])
    check("...and the bank is asked with it, with no address book at all",
          w.to(BANK_NO) == [f"25,00 para {DUDA_KEY}"], f"bank {w.to(BANK_NO)}, he {w.to(OWNER_NO)}")
    check("...in silence in the group", [t for n, t in w.evo.sent if n == GROUP] == [])

    w = World(seed=False)
    group_line(w, DUDA_NO, "Duda Teste", "bora")
    group_line(w, CAIO_NO, "Caio Teste", "fechou")
    w.stub.script = [w.send(amount="25.00", key=CAIO_KEY, payee="Duda")]
    await w.say("@lisa manda um pix de 25 pra Duda, o pix dela é o celular", jid=GROUP, store_as=gkey)
    check("another member's number is not hers", w.to(BANK_NO) == [], str(w.to(BANK_NO)))

    w = World(seed=False)
    group_line(w, DUDA_NO, "Duda Teste", "bora")
    w.stub.script = [w.ask("Qual a chave da Duda?", amount="25.00"),
                     w.send(amount="25.00", key=DUDA_KEY, payee="Duda", open_request=True)]
    await w.say("@lisa manda um pix de 25 pra Duda", jid=GROUP, store_as=gkey)
    await w.say("é o celular dela", jid=OWNER_JID)
    seen = w.stub.calls[-1]["system"]
    check("answering in his own chat, she is shown the number from that group",
          f"- Duda Teste (writes in this chat): {DUDA_KEY}" in seen, seen[-700:])
    check("...and it is good for the bank", w.to(BANK_NO) == [f"25,00 para {DUDA_KEY}"],
          f"bank {w.to(BANK_NO)}, he {w.to(OWNER_NO)}")


def main() -> int:
    unit_checks()
    asyncio.run(graph_checks())
    asyncio.run(chat_phone_checks())
    asyncio.run(contact_phone_checks())
    print(f"\n{_checks['pass']} passed, {_checks['fail']} failed")
    return 1 if _checks["fail"] else 0


if __name__ == "__main__":
    sys.exit(main())

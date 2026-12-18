"""FastAPI entry — the webhook Evolution POSTs every message to.

Replies 200 immediately, then runs the graph in the background, scoped to the chat's
checkpoint thread. Correctness rails: message-id idempotency + a per-thread lock so
two fast messages in one chat can't race the checkpoint or the window.

STOPPING. A turn accepted here is finished before the process exits. On SIGTERM uvicorn
closes its listener at once, so a webhook sent from then on is refused and the dispatcher
sends it again to the container that replaces this one. It then waits for the turns in
flight, which are the background tasks below, and only after them runs the teardown at the
bottom of `lifespan`. How long it may wait is set in two places that have to agree:
`--timeout-graceful-shutdown` in the Dockerfile, and a longer `stop_grace_period` on the
service in compose. Without the second, Docker kills the container ten seconds after asking
it to stop: on 2026-11-11 that cut a web answer he had asked for one second into a deploy."""
from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, FastAPI, Request, Response

from .deps import build_deps
from .fixdesk.text import parse_command
from .graph import build_graph
from .identity import matched_tag
from .threads import make_thread_id
from .whatsapp import extract_text

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger("mary.webhook")


@asynccontextmanager
async def lifespan(app: FastAPI):
    deps = build_deps()
    cp_cm = None
    if deps.settings.database_url:
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

        cp_cm = AsyncPostgresSaver.from_conn_string(deps.settings.database_url)
        checkpointer = await cp_cm.__aenter__()
        await checkpointer.setup()  # idempotent; creates the checkpoint tables
        log.info("%s", '{"boot":"postgres-checkpointer"}')
    else:
        from langgraph.checkpoint.memory import MemorySaver

        checkpointer = MemorySaver()
        log.info("%s", '{"boot":"in-memory-checkpointer"}')

    # Durable loop log — shares DATABASE_URL, isolated in its own schema. Best-effort:
    # if it can't open, the reply path runs exactly as before (stdout + ring only).
    store = None
    s = deps.settings
    if s.database_url and s.log_enabled:
        from .logstore import LogStore

        store = LogStore(
            s.database_url, schema=s.log_schema, queue_max=s.log_queue_max,
            retention_events_days=s.log_retention_events_days,
            retention_loops_days=s.log_retention_loops_days,
        )
        try:
            await store.open()
            store.start()
            deps.trace.attach_sink(store)
            log.info("%s", '{"boot":"loop-logstore"}')
        except Exception as exc:  # logging must never block startup
            log.warning("loop-logstore disabled: %s", exc)
            store = None

    # Durable transcript cache — shares DATABASE_URL, isolated in the log schema. Best-effort:
    # if it can't open, the in-process LRU is the whole cache and the reply path is unchanged.
    tstore = None
    if s.database_url and s.transcription_enabled:
        from .cache import TranscriptStore

        tstore = TranscriptStore(s.database_url, schema=s.log_schema)
        try:
            await tstore.open()
            if deps.transcription is not None:
                deps.transcription.store = tstore
            log.info("%s", '{"boot":"transcript-cache"}')
        except Exception as exc:  # cache must never block startup
            log.warning("transcript-cache disabled: %s", exc)
            tstore = None

    # Auto-transcription roster — the rules the gate reads on every voice note. Durable tier
    # when a DB is present; otherwise the in-memory roster stands alone (dev/tests). Best-effort:
    # a roster that cannot load matches nothing, so the feature is simply inert.
    rstore = None
    if s.database_url and s.auto_transcribe_enabled:
        from .roster import RosterStore

        rstore = RosterStore(s.database_url, schema=s.log_schema)
        try:
            await rstore.open()
            deps.roster.store = rstore
            await deps.roster.refresh(force=True)
            deps.roster.start()
            log.info("%s", '{"boot":"transcribe-roster"}')
        except Exception as exc:  # the roster must never block startup
            log.warning("transcribe-roster disabled: %s", exc)
            rstore = None

    # Meeting presets — durable tier when a DB is present, in-memory otherwise. Best-effort: a
    # store that cannot open or load leaves every preset reading as today's default, which is
    # exactly how Lisa booked before presets existed.
    pstore = None
    if s.database_url and deps.presets is not None:
        from .presets import PresetStore

        pstore = PresetStore(s.database_url, schema=s.log_schema)
        try:
            await pstore.open()
            deps.presets.store = pstore
            await deps.presets.refresh(force=True)
            deps.presets.start()
            log.info("%s", '{"boot":"meeting-presets"}')
        except Exception as exc:  # presets must never block startup
            log.warning("meeting-presets durable tier disabled: %s", exc)
            deps.presets.store = None
            pstore = None

    # The owner's own JID, for recognising his chat with himself (where setup runs). Configured
    # explicitly, or asked of Evolution once at boot so a fresh deployment needs no hand-copied
    # phone number. Unknown → no chat is the self-chat and setup is simply unreachable.
    if (s.setup_enabled or s.pay_enabled) and not s.owner_jid:
        try:
            owner_jid = await deps.evolution.fetch_owner_jid()
            if owner_jid:
                deps.settings.owner_jid = owner_jid
                log.info('{"boot":"owner-jid","source":"evolution"}')
            else:
                log.warning("owner jid unknown — setup and payments stay unreachable until "
                            "OWNER_JID is set")
        except Exception as exc:
            log.warning("owner jid lookup failed: %s", exc)

    # Contact memory — the address book the calendar skill reads. Best-effort in every direction:
    # a scope that was not granted, a store that will not open, or a first sync that fails all leave
    # the directory cold, and a cold directory serves no block AND refuses every write, so Lisa
    # behaves exactly as she does today rather than re-creating people she already has.
    cstore = None
    if deps.directory is not None:
        ok, detail = await asyncio.to_thread(deps.directory.people.check_scopes)
        if not ok:
            log.warning("contacts disabled: %s", detail)
            deps.directory = None
            for name in ("calendar", "contacts", "pay"):
                tool = (deps.tools or {}).get(name)
                if tool is not None:
                    tool.directory = None
            if deps.paydesk is not None:
                deps.paydesk.directory = None
        else:
            if s.database_url:
                from .contactstore import ContactStore

                cstore = ContactStore(s.database_url, schema=s.log_schema)
                try:
                    await cstore.open()
                    snap = await cstore.load()
                    if snap is None:
                        # The read failed — distinct from "the mirror is empty". Proceeding would
                        # let the first full sync reap the mirror against an empty snapshot and
                        # delete every learned address and identity link. Drop the store for this
                        # boot: the directory still syncs from Google and serves reads.
                        log.warning("contacts mirror unreadable; running without the durable tier")
                        cstore = None
                    else:
                        deps.directory.load(snap["contacts"], snap["links"],
                                            snap["sync_token"], ready=bool(snap["contacts"]))
                    if cstore is not None:
                        deps.directory.store = cstore
                        log.info("%s", '{"boot":"contacts-store"}')
                except Exception as exc:
                    log.warning("contacts store disabled: %s", exc)
                    cstore = None
            else:
                # No durable tier means no outbox, and a write with no record is not worth
                # making — the directory still serves reads once it has synced.
                log.info("%s", '{"boot":"contacts-memory-only"}')
            deps.directory.start()
            log.info("%s", '{"boot":"contacts-directory"}')

    # Session review — grades each turn once a session closes (app/review/). Best-effort and
    # strictly downstream: it reads the log, writes only its own tables, and nothing in the reply
    # path ever awaits it. Off unless REVIEW_ENABLED, so it ships inert to a flow that hasn't
    # opted in.
    # `store` is the LogStore: review READS its loops/events tables, so without it there is
    # nothing to review and pending_loops would query a table that does not exist.
    reviewer = reaper = None
    if store is not None and s.review_enabled and s.review_mode == "deferred":
        # No judge call here: his Mac grades what is pending once a day (app/review/cli.py), and
        # the fix loop's cases are opened there, as each session is handed in.
        log.info("%s", '{"boot":"session-review-deferred"}')
    elif store is not None and s.review_enabled:
        from .review import ReviewStore, Reviewer
        from .review.reaper import Reaper

        rstore = ReviewStore(s.database_url, schema=s.log_schema)
        try:
            await rstore.open()
            reviewer = Reviewer(s, rstore)
            reaper = Reaper(reviewer, s)
            reaper.start()
            log.info("%s", '{"boot":"session-review"}')
        except Exception as exc:  # review must never block startup
            log.warning("session-review disabled: %s", exc)
            reviewer = reaper = None

    # The fix loop's desk (app/fixdesk/): opens a case for each graded session with a mistake in
    # it, sends him the plans his Mac writes, and reads his "fix it". Best-effort like the review
    # it listens to, and it calls no model. Off unless FIX_LOOP_ENABLED.
    fixdesk = None
    if store is not None and s.fix_loop_enabled:
        from .fixdesk import FixDesk, FixStore

        fstore = FixStore(s.database_url, schema=s.log_schema)
        try:
            await fstore.open()
            fixdesk = FixDesk(fstore, deps.evolution, s)
            fixdesk.start()
            if reviewer is not None:
                reviewer.on_graded = fixdesk.note_graded
            log.info('{"boot":"fix-desk","cases_from_review":%s}',
                     "true" if reviewer is not None else "false")
        except Exception as exc:  # the desk must never block startup
            log.warning("fix desk disabled: %s", exc)
            fixdesk = None

    # Bookings — the durable tier, the bookings still open at the last stop, and the sweeper that
    # closes the ones nobody answered (telling him in his chat with himself). Best-effort: with no
    # database the bookings live in memory, and a restart forgets the ones still waiting.
    if deps.bookings is not None:
        from .booking.runtime import owner_note_sender
        from .booking.store import BookingDB

        if s.database_url:
            bdb = BookingDB(s.database_url, schema=s.log_schema)
            try:
                await bdb.open()
                deps.bookings.db = bdb
                await deps.bookings.load()
                log.info('{"boot":"bookings","open":%d}', len(deps.bookings.open_threads()))
            except Exception as exc:  # bookings must never block startup
                log.warning("bookings durable tier disabled: %s", exc)
                deps.bookings.db = None
        deps.bookings.on_expired = owner_note_sender(deps)
        deps.bookings.start()

    # Payments — the durable tier, what was still open at the last stop, and the sweeper that
    # closes what ran out of time (telling him). Best-effort: with no database the payments live
    # in memory, and a restart forgets the ones still waiting.
    if deps.payments is not None:
        from .pay.store import PayDB

        if s.database_url:
            pdb = PayDB(s.database_url, schema=s.log_schema)
            try:
                await pdb.open()
                deps.payments.db = pdb
                await deps.payments.load()
                log.info('{"boot":"payments","open":%d}',
                         len(deps.payments.requested()) + (1 if deps.payments.asking() else 0))
            except Exception as exc:  # payments must never block startup
                log.warning("payments durable tier disabled: %s", exc)
                deps.payments.db = None
        deps.payments.on_expired = deps.paydesk.on_expired
        deps.payments.start()

    # History search — the index, the voice-note capture and the skill's store (app/history/).
    # Each part is switched on by its own HISTORY_* setting and is best-effort.
    from .history import runtime as history_runtime

    history_closers = await history_runtime.start(deps)

    app.state.deps = deps
    app.state.logstore = store
    app.state.reaper = reaper
    app.state.fixdesk = fixdesk
    deps.reaper = reaper  # act_node offers closed loops here; None is a no-op
    app.state.graph = build_graph(deps, checkpointer)
    try:
        yield
    finally:
        # Reached only after uvicorn has waited for the turns in flight (see STOPPING above).
        # A turn it gave up on logs its own "turn_cut" line, possibly after this one.
        log.info('{"shutdown":"teardown"}')
        await history_runtime.stop(history_closers)
        if deps.directory is not None:
            await deps.directory.aclose()
        if cstore is not None:
            await cstore.aclose()
        if fixdesk is not None:
            await fixdesk.aclose()
            await fixdesk.store.aclose()
        if reaper is not None:
            await reaper.aclose()
            await reviewer.store.aclose()
        if deps.bookings is not None:
            await deps.bookings.aclose()
        if deps.payments is not None:
            await deps.payments.aclose()
        await deps.roster.aclose()
        if deps.presets is not None:
            await deps.presets.aclose()
        if pstore is not None:
            await pstore.aclose()
        if rstore is not None:
            await rstore.aclose()
        if tstore is not None:
            await tstore.aclose()
        if store is not None:
            await store.aclose()
        if cp_cm is not None:
            await cp_cm.__aexit__(None, None, None)


app = FastAPI(title="Mary brain", version="0.2.0", lifespan=lifespan)

# Message-id idempotency (webhook retries). Bounded LRU, per process.
_seen: "OrderedDict[str, None]" = OrderedDict()
_SEEN_MAX = 2000
# Per-thread serialization so activations in one chat never race.
_locks: dict[str, asyncio.Lock] = {}


def _already_seen(msg_id: str | None) -> bool:
    if not msg_id:
        return False
    if msg_id in _seen:
        return True
    _seen[msg_id] = None
    if len(_seen) > _SEEN_MAX:
        _seen.popitem(last=False)
    return False


@app.get("/")
async def health(request: Request) -> dict:
    deps = request.app.state.deps
    return {
        "ok": True,
        "service": "mary-brain",
        "version": "0.2.0",
        "tags": deps.settings.tags,
        "model": deps.settings.claude_model,
    }


@app.post("/webhook")
async def webhook(request: Request, background: BackgroundTasks) -> Response:
    body = await request.json()
    data = body.get("data") or {}
    key = data.get("key") or {}
    msg_id = key.get("id")

    if _already_seen(msg_id):
        return Response(status_code=200)

    chat_jid = key.get("remoteJid") or ""
    deps = request.app.state.deps

    desk = deps.paydesk
    if desk is not None:
        text = extract_text(data.get("message")).strip()
        mine = bool(key.get("fromMe"))
        # The bank's chat is never a conversation with her: the desk reads it with no model
        # (app/pay/desk.py). The one exception is his own tagged message there.
        if desk.is_bank_chat(key) and not (mine and matched_tag(text, deps.settings.tags)):
            background.add_task(desk.handle_bank, body)
            return Response(status_code=200)
        # While she waits on his answer about a payment, the dispatcher sends her everything from
        # his own chat, and that takes his "fix it" away from the fix desk's route. Hand it back.
        fixdesk = getattr(request.app.state, "fixdesk", None)
        if (fixdesk is not None and mine and desk.is_self_chat(key)
                and parse_command(text) is not None and deps.payments.asking() is not None
                and not deps.sessions.is_open(chat_jid)):
            background.add_task(fixdesk.handle_reply, body)
            return Response(status_code=200)
    thread_id = make_thread_id(deps.settings.evolution_instance, chat_jid)
    background.add_task(_run, request.app, body, thread_id)
    return Response(status_code=200)


@app.post("/fix/reply")
async def fix_reply(request: Request, background: BackgroundTasks) -> Response:
    """His answer to a fix plan ("fix it", "skip"), forwarded by the dispatcher. Never the
    graph: the desk reads it with no model, and drops anything that is not his own answer in
    his chat with himself. With the fix loop off this answers 200 and does nothing."""
    body = await request.json()
    desk = getattr(request.app.state, "fixdesk", None)
    if desk is not None:
        background.add_task(desk.handle_reply, body)
    return Response(status_code=200)


async def _run(app: FastAPI, body: dict, thread_id: str) -> None:
    lock = _locks.setdefault(thread_id, asyncio.Lock())
    try:
        async with lock:
            try:
                config = {"configurable": {"thread_id": thread_id}}
                await app.state.graph.ainvoke({"raw": body}, config=config)
            except Exception:  # a bad payload must never crash the worker
                log.exception("graph run failed")
    except asyncio.CancelledError:
        # Nothing cancels a turn but a shutdown that ran out of time (see STOPPING above). He
        # gets no reply to this message, so it must not pass unseen.
        log.error('{"shutdown":"turn_cut","thread":"%s"}', thread_id)
        raise

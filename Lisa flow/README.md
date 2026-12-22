# Lisa's brain

The service that reads a WhatsApp conversation, decides what to do and replies. It uses LangGraph (the
open-source library, not the platform) and FastAPI, and calls Evolution's HTTP API through one client.

For what Lisa does and how to deploy her, see the [main README](../README.md). Some module names and
settings still say `mary`, her earlier name.

## How a message is handled

```mermaid
flowchart LR
    parse --> gate
    gate -->|"not for her"| stop([stop])
    gate -->|voice note| transcribe
    gate --> context --> route --> reason
    reason -->|has actions| confirm --> execute --> respond --> act
    reason -->|just a reply| act
```

This is the main path; `app/graph.py` describes all of it.

- **gate** lets a message through when the owner tagged it, or when that chat's window is open.
- **context** loads the recent messages, with voice notes transcribed and files attached.
- **route** picks the skill in code, and asks the model only when the words do not settle it.
- **reason** is the model call. It returns JSON checked against that skill's schema.
- **confirm** shows the owner a card, for actions that need a yes.
- **act** sends the reply and decides whether the window stays open.

The webhook answers 200 at once and the graph runs in the background, one turn at a time per chat.

## Layout

| Path | What is in it |
|---|---|
| `app/main.py` | The FastAPI app: `/webhook`, `/fix/reply`, and `/` for health |
| `app/graph.py`, `app/nodes/` | The graph and its steps |
| `app/skills/` | One module per skill: prompt, routing, confirmation, reply |
| `app/tools/` | What the skills call: Google Calendar, Google Contacts, setup, payments |
| `app/reasoning/`, `app/transcription/` | The model and transcription providers |
| `app/booking/`, `app/pay/` | Work that outlives one conversation |
| `app/history/` | The message index and the search agent |
| `app/mcp/` | The WhatsApp MCP server for Claude sessions |
| `app/review/`, `app/fixdesk/` | Grading past sessions, and the queue of fixes ([`fixer/`](../fixer/README.md)) |
| `app/config.py` | Every setting, with its default |

## Run it locally

You need Python 3.11 or later and a reachable Evolution API.

```bash
cd "Lisa flow"
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
uvicorn app.main:app --port 8000
```

In `.env`, set `EVOLUTION_URL`, `EVOLUTION_APIKEY`, `ANTHROPIC_API_KEY` and `MARY_TRIGGER_TAG=@lisa`
(the default is still `@mary`). Without `REDIS_URL` and `DATABASE_URL` she keeps her state in memory
and loses it on restart.

`.env.example` has the common settings. Most features are off in the code; the values used in
production are in `../evolution/docker-compose.yml`.

## Tests

The offline tests use no network services or API keys, and cost nothing. Each file runs on its own:

```bash
pip install -r requirements-mcp.txt    # for the run_mcp_* tests
python tests/run_step3.py
for t in tests/run_*.py; do python "$t" || echo "FAILED: $t"; done
```

The database part of `run_history_store.py` needs Docker, or a Postgres in
`HISTORY_TEST_DATABASE_URL`. Without either, it is skipped.

The `tests/live_*.py` checks call a real model. Run one only for the area you changed, after the
offline tests pass. [`CLAUDE.md`](../CLAUDE.md) explains how to run them without using the API key.

## Add a skill

1. Create `app/skills/<name>.py` with a `Skill`: its description, guidance, verbs and schemas. See
   `app/skills/base.py` for the fields.
2. Put the code that does the work in `app/tools/`, and wire it in `app/deps.py`.
3. Register the skill in `SKILLS`, in `app/skills/__init__.py`. Order matters: earlier skills get the
   first chance to claim a message.
4. Put it behind a switch in `app/config.py` that is off by default (`enabled_by`).
5. Add an offline test, `tests/run_<name>.py`.

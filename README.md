# Lisa: a personal AI assistant for WhatsApp

Write **`@lisa`** in any of your WhatsApp chats and she reads the conversation, does what you asked
and replies there. She books meetings, transcribes voice notes, reads PDFs and images, looks things
up on the web, and more.

Lisa runs on your own server, with your own API keys. She is built with
[LangGraph](https://github.com/langchain-ai/langgraph), FastAPI and Claude, and reaches WhatsApp
through [Evolution API](https://github.com/EvolutionAPI/evolution-api).

> [!NOTE]
> This is a personal project, built for one owner and one WhatsApp number. Evolution connects through
> an unofficial WhatsApp client (Baileys), so use it at your own risk.

## What she can do

| | Example | Switch |
|---|---|---|
| **Calendar** | `@lisa book lunch with Ana on Friday at 1pm` | Google credentials |
| **Find a time** | `@lisa find a time for me and Felipe` | `BOOKING_ENABLED` |
| **Transcription** | Reply to a voice note with `@lisa transcribe` | AssemblyAI key |
| **Automatic transcription** | `@lisa setup`, then choose the chats | `AUTO_TRANSCRIBE_ENABLED` |
| **PDFs and images** | `@lisa what does this contract say about the deadline?` | `MEDIA_ENABLED` |
| **Web search** | `@lisa is there a flight to Recife tonight?` | always on |
| **Contacts** | `@lisa save this number as João, the plumber` | `CONTACTS_ENABLED`, `CONTACTS_CRUD_ENABLED` |
| **History search** | `@lisa who sent me the kitchen quote?` | `HISTORY_ENABLED`, `HISTORY_INDEX_ENABLED` |
| **Pix payments** | `@lisa pay this` | `PAY_ENABLED`, `PAY_BANK_JID` |

History search and `@lisa setup` work only in your chat with yourself. [Features in detail](docs/features.md)
covers the rules and settings of each one.

### Who is in control

- Only **you** can call her. Someone else typing `@lisa` does nothing, though they can reply while a
  conversation with her is open.
- Calendar, contact and setup changes are shown to you first and wait for your yes. The exception is
  *find a time*: your request lets her book a time she offered. `BOOKING_DELEGATED=false` changes that.
- With `CONTACTS_ENABLED`, she also saves email addresses she learns while booking, without asking.
- She can ask your bank to start a pix, but only you can confirm it, in the bank's chat.
- Her replies go out from your own number, under the header **[_Your name_'s AI Assistant]:**.

## How it works

```mermaid
flowchart LR
    W[WhatsApp] <--> E[Evolution API]
    E -- every message --> D[Dispatcher]
    D -- "@lisa, or an open conversation" --> L[Lisa]
    L -- reply --> E
    L <--> S[Claude, Google, AssemblyAI]
    L <--> P[(Postgres and Redis)]
```

1. Evolution sends every message to the **dispatcher**, which passes on only what is meant for Lisa.
2. **Lisa** reads the recent messages, picks a skill (calendar, contacts, web…) and runs it.
3. The conversation stays open for a minute, or five while she waits for an answer, so you can carry
   on without repeating `@lisa`.

| Folder | What is in it |
|---|---|
| [`Lisa flow/`](Lisa%20flow/README.md) | Lisa herself, plus the WhatsApp MCP server for Claude sessions |
| `dispatcher/` | The single webhook that routes each message |
| `evolution/` | The Docker Compose stack and the WhatsApp gateway's settings |
| [`fixer/`](fixer/README.md) | Daily review of Lisa's mistakes, and the fixes for them |
| [`AI Coding-kanban/`](AI%20Coding-kanban/README.md) | The board used to plan and build features |

## Set it up

You need a server with Docker, a WhatsApp number, and an [Anthropic API key](https://console.anthropic.com/).
An [AssemblyAI](https://www.assemblyai.com/) key (voice notes) and Google OAuth credentials (calendar
and contacts) are optional.

**1. Configure**

```bash
git clone https://github.com/marceloabritta/personal-whatsapp-ai.git
cd personal-whatsapp-ai/evolution
cp .env.example .env
```

Fill in `.env`. The database password goes in two places: `POSTGRES_PASSWORD` and
`DATABASE_CONNECTION_URI`.

Then edit `docker-compose.yml`, which holds the original owner's settings:

- `OWNER_NAME`: your name, in every service that has it. The dispatcher and Lisa must match.
- `CALENDAR_TIMEZONE` and `CONTACTS_DEFAULT_REGION`: yours.
- The feature switches in the table above: most are on. `HISTORY_VOICE_CAPTURE_ENABLED` transcribes
  the voice notes of **every** chat, so decide whether you want it.
- `AUTO_TRANSCRIBE_URL: http://lisa:8000/webhook` on the `dispatcher` service: add it if you want
  automatic transcription.

> [!WARNING]
> The stack publishes Evolution's port 8080 on all interfaces, and that API controls your WhatsApp.
> Restrict it with a firewall and use a strong `AUTHENTICATION_API_KEY`.

**2. Start**

```bash
docker compose up -d --build api redis postgres lisa dispatcher
```

This leaves out `whatsapp_mcp`, which needs a database login of its own
([details](docs/features.md#whatsapp-for-claude-sessions-mcp)).

**3. Connect WhatsApp**

In Evolution's manager (`http://YOUR_SERVER:8080/manager`), create an instance named `secretaria`,
the name the compose file expects, and scan the QR code with your phone.

**4. Point Evolution at the dispatcher**

```bash
curl -X POST http://localhost:8080/webhook/set/secretaria \
  -H "apikey: YOUR_AUTHENTICATION_API_KEY" -H "Content-Type: application/json" \
  -d '{"webhook": {"enabled": true, "url": "http://dispatcher:8090/webhook", "events": ["MESSAGES_UPSERT"]}}'
```

**5. Try it**

Send `@lisa hello` in your chat with yourself. If nothing comes back, look at
`docker compose logs -f dispatcher lisa`.

### Google Calendar and Contacts

Create an OAuth client in Google Cloud with the Calendar and People APIs enabled, and put its ID and
secret in `.env`. Calendar and Contacts use separate refresh tokens:

- **Calendar**: `GOOGLE_REFRESH_TOKEN`, with the `https://www.googleapis.com/auth/calendar` scope.
- **Contacts**: `GOOGLE_CONTACTS_REFRESH_TOKEN`. `Lisa flow/scripts/mint_contacts_token.py` creates it;
  run it on your computer, because it opens a browser.

## Where your data goes

Messages, transcripts and logs are stored in the Postgres on your server. To do her work, Lisa also
sends data to other services: conversation text, images and PDFs to **Anthropic**, voice notes to
**AssemblyAI**, and events and contacts to **Google**. Event links are shortened with **TinyURL**
unless you set `SHORT_LINKS_ENABLED=false`.

## Development

[`Lisa flow/README.md`](Lisa%20flow/README.md) covers the code, the tests and how to add a skill.

To try something without touching Lisa, run it as a separate service with its own tag: add a
`(tags, url)` route in `dispatcher/app.py` and the matching variables in the compose file.

The earlier Node.js version is on the `archive/secretary-v1` branch.

## License

[MIT](LICENSE)

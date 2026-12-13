# Telegram File Bot (Python)

An asynchronous Telegram file and batch-delivery bot built with **Python 3.12**, **aiogram 3**, **aiohttp**, **Pydantic Settings**, and **MongoDB** using PyMongo's asynchronous client.

The application entry point is `main.py`. Telegram updates are handled by routers in `app/handlers/`; MongoDB persistence and background delivery logic live in `app/database/` and `app/services/`.

## Contents

- [Features](#features)
- [How delivery works](#how-delivery-works)
- [Requirements](#requirements)
- [Configuration](#configuration)
- [Run locally](#run-locally)
- [Docker](#docker)
- [Run as a systemd service](#run-as-a-systemd-service)
- [Render and multi-process deployment](#render-and-multi-process-deployment)
- [Telegram commands](#telegram-commands)
- [Permissions and Telegram setup](#permissions-and-telegram-setup)
- [MongoDB and background workers](#mongodb-and-background-workers)
- [Health checks and logging](#health-checks-and-logging)
- [Tests and CI](#tests-and-ci)
- [Repository layout](#repository-layout)
- [Operational limitations](#operational-limitations)
- [Troubleshooting](#troubleshooting)

## Features

- **Single-file links:** collect up to 50 source messages in the `/file` workflow and generate a compact Telegram deep link.
- **Batch links:** generate one deep link for an ordered range of source-channel messages using `/batch`.
- **Anime episode links:** generate an individual link for each collected episode in upload order using `/anime`; the workflow includes retry/pause handling.
- **Deep-link delivery:** resolve saved references from a `/start` payload and copy the corresponding source message(s) to the user.
- **Force Subscribe / Force Join:** configure required channels, membership checks, join-request handling, invite-link repair/check actions, and optional gate media/animation.
- **Auto Delete:** schedule delivered messages for deletion after the configured interval and show the configured notice.
- **After Delete:** optionally send a follow-up message and button after the delivered messages have been deleted. This setting depends on Auto Delete being enabled.
- **Custom presentation:** configure start/about/invalid-post text, media, buttons, and formatting through the settings interface.
- **URL shortener:** validate and use a configured shortener provider for generated links or manual `/shortener` requests.
- **Broadcasts:** create confirmed broadcasts from a replied-to message, with queued per-recipient progress, retry handling, and restart recovery.
- **Administration:** owner/moderator permissions, user ban controls, moderator management, statistics, and database/file exports.
- **Durable background processing:** MongoDB-backed delivery and broadcast queues, idempotency records, interrupted-work recovery, and supervised workers.
- **Multi-process roles:** run polling and background workers in separate processes using `SERVICE_ROLE`.
- **Health endpoint:** readiness-aware HTTP endpoints for hosting-platform health checks.
- **Deployment support:** Dockerfile, systemd example, and GitHub Actions CI.

## How delivery works

1. An owner or moderator starts a `/file`, `/batch`, or `/anime` collection workflow and supplies source-channel messages or a message range.
2. The bot stores the source chat/message references and creates a compact deep-link token in MongoDB.
3. The bot returns a Telegram deep link. If `DEEPLINK_CHANNEL` is configured, the workflow can also mirror the generated link/caption to that channel.
4. A user opens the link. Telegram starts the bot with the payload, and the bot looks up the corresponding saved record.
5. If Force Join is enabled, the bot checks the required channel memberships and prompts the user to join before delivery.
6. The bot copies the referenced source message(s) to the user.
7. If Auto Delete is enabled, the delivery worker schedules and deletes the delivered messages according to the saved settings. The optional After Delete response is sent after deletion.

MongoDB stores references and delivery state; the source Telegram channel stores the actual messages.

## Requirements

- Python **3.12**.
- A Telegram bot token created with [@BotFather](https://t.me/BotFather).
- MongoDB connection string and a database. The code uses PyMongo's asynchronous MongoDB client.
- A source channel containing the messages to be delivered. Add the bot with the permissions required to access those messages.
- Network access from the host to Telegram and MongoDB.
- For multi-process deployments, all processes for one bot instance must use the same MongoDB database.

## Configuration

Create a private `.env` file based on the checked-in example:

```sh
cp .env.example .env
```

Configure these variables:

| Variable | Required | Description |
|---|---:|---|
| `BOT_TOKEN` | Yes | Telegram bot token for this instance. |
| `OWNER_ID` | Yes* | Positive numeric Telegram owner ID; accepts a comma-separated list. |
| `OWNER_IDS` | Yes* | Alternative comma-separated owner list. |
| `OWNER_ID_2`, `OWNER_ID_3`, … | No | Additional owners, read from process environment in numeric suffix order. |
| `MONGODB_URI` | Yes | MongoDB connection URI. |
| `MONGODB_DB_NAME` | Yes | Explicit database name. There is no implicit database-name default. |
| `SERVICE_ROLE` | No | Process role: `all` (default), `polling`, or `worker`. |
| `SOURCE_CHANNEL_ID` | No | Private source channel ID used by workflows that need the configured source channel. |
| `DB_CHANNEL_ID` | No | Legacy alias for `SOURCE_CHANNEL_ID`. |
| `DEEPLINK_CHANNEL` | No | Optional channel where generated deep links/captions can be mirrored. |
| `FORCE_JOIN_CHANNELS` | No | Comma-separated channel usernames or numeric channel IDs used as the configured required-channel list. |
| `LOG_LEVEL` | No | Logging level; defaults to `INFO`. |
| `PORT` | No | HTTP health-check port; defaults to `10000`. |

`OWNER_ID` and `OWNER_IDS` are both accepted. The configuration combines their values, merges numbered `OWNER_ID_N` variables found in the process environment, removes duplicates, and requires at least one positive owner ID. All configured owners receive the same owner-level permissions; the first owner remains available through the legacy `settings.owner_id` property.

`SOURCE_CHANNEL_ID` takes precedence over the legacy `DB_CHANNEL_ID` alias. `DEEPLINK_CHANNEL` is optional and is read by the relevant link-generation workflows; the bot must be able to post there.

For separate bot instances, use a separate service/process and a distinct `BOT_TOKEN` for each. Use distinct `MONGODB_DB_NAME` values when their users, settings, saved links, and queues must remain isolated. Sharing a database means sharing that persisted bot state and should only be intentional.

**Secrets:** never commit a real `.env`, bot token, MongoDB credential, or shortener API token.

## Run locally

Create and activate a virtual environment, install dependencies, and start the application:

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
cp .env.example .env
# Edit .env and supply the required values.
python main.py
```

The application starts the HTTP health listener, validates configuration, connects to MongoDB, configures Telegram commands, starts the required background workers, and starts long polling according to `SERVICE_ROLE`.

MongoDB connection failures are retried with bounded exponential backoff: the delay starts at 5 seconds and increases up to 60 seconds.

## Docker

Build and run the image from the repository root:

```sh
docker build -t telegram-file-bot .
docker run --rm --env-file .env -p 10000:10000 telegram-file-bot
```

The Dockerfile uses Python 3.12 slim, installs `requirements.txt`, copies `app/` and `main.py`, and runs as a non-root application user. The container exposes port 10000; set `PORT` if your host provides a different port.

## Run as a systemd service

An example unit is available at `deploy/file-bot.service.example`. Copy it to `/etc/systemd/system/file-bot.service` and edit the service user, working directory, and Python executable path to match the host. Provide the required environment variables through the service environment or a protected `.env` file in the working directory.

After adapting the unit:

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now file-bot
sudo systemctl status file-bot
sudo journalctl -u file-bot -f
```

## Render and multi-process deployment

The application can run as a Render Web Service. Typical settings are:

| Setting | Value |
|---|---|
| Runtime | Python |
| Build command | `pip install -r requirements.txt` |
| Start command | `python main.py` |
| Health check path | `/health` |

Set `BOT_TOKEN`, `OWNER_ID` (or `OWNER_IDS`), `MONGODB_URI`, and `MONGODB_DB_NAME` in the service environment. Add any optional channel/force-join settings required by the deployment. Render provides `PORT` to web services.

### SERVICE_ROLE

The `SERVICE_ROLE` variable selects which parts of the application a process runs:

| Value | Behavior |
|---|---|
| `all` | Default single-service mode: Telegram polling and background workers run in the same process. |
| `polling` | Configures Telegram commands and runs update polling; does not start delivery/broadcast/cleanup workers or perform worker-side schema recovery. |
| `worker` | Runs background workers and legacy database cleanup; does not start Telegram update polling. |

For a split deployment, run one polling service with `SERVICE_ROLE=polling` and one worker service with `SERVICE_ROLE=worker`. Both must use the same bot token and the same `MONGODB_DB_NAME` so they coordinate through the same database and queue records. The worker role runs delivery-task processing, broadcast processing, daily retention cleanup, and legacy database cleanup. Avoid starting multiple independent polling services for the same bot/database unless the polling lease behavior and hosting topology are deliberately accounted for.

## Telegram commands

Commands are role-restricted. Owners and moderators can use operational workflows; owner-only commands are reserved for configured owners.

### Users

| Command | Description |
|---|---|
| `/start` | Start the bot, resolve a deep-link payload, pass the Force Join gate if enabled, and receive the saved file/batch. |

### Owners and moderators

| Command | Description |
|---|---|
| `/settings` | Open the interactive settings panel. |
| `/file` | Collect source messages and generate one file/collection deep link. |
| `/batch` | Create a deep link for an ordered range of source-channel messages. |
| `/anime` | Collect episode messages and generate individual links in upload order. |
| `/shortener` | Shorten a URL using the configured shortener. |
| `/broadcast` | Start a broadcast from the message being replied to; review and confirm the recipient count. |
| `/stats` | View bot statistics. |
| `/ban <telegram-user-id>` | Ban a Telegram user from using the bot. |
| `/unban <telegram-user-id>` | Remove a user's ban. |
| `/cancel` | Cancel the current interactive operation. |
| `/setstart <text>` | Set the start message. |
| `/setstarttext <text>` | Set the start message text. |
| `/setinvalid <text>` | Set the invalid-post response. |
| `/setinvalidtext <text>` | Set the invalid-post response text. |
| `/setautodelete on\|off` | Enable or disable Auto Delete. |
| `/setautodeletemin <minutes>` | Set the Auto Delete interval. |
| `/setnotice <text>` | Set the Auto Delete notice. |
| `/setafterdelete on\|off` | Enable or disable the After Delete response. |
| `/setafterdeletetext <text>` | Set the After Delete response text. |
| `/setafterdeletebutton <text>` | Set the After Delete button text. |
| `/setshortener <api-url> <api-token>` | Validate and save the shortener configuration. |

### Owner only

| Command | Description |
|---|---|
| `/addmod <telegram-user-id>` | Add a moderator. |
| `/delmod <telegram-user-id>` | Remove a moderator. |
| `/export` | Export database collections. |
| `/exportfiles` | Export saved file records. |

The settings panel also exposes configuration pages for Force Join channels and related gate behavior, start/about/invalid responses, media and animation, custom buttons, Auto Delete/After Delete, shortener, and moderator management.

**Broadcast workflow:** reply to the message to distribute with `/broadcast`, review the confirmation prompt, and confirm using the inline controls. The implementation queues recipient work and records individual delivery outcomes. The Python bot exposes `/broadcast`; it does not register a `/pbroadcast` command.

## Permissions and Telegram setup

- Configure at least one owner numeric Telegram ID. Owners can manage moderators and use owner-only export/administration commands.
- Moderators are stored in MongoDB and can use the owner/moderator workflows, but do not receive owner-only permissions.
- Add the bot to the source channel and grant the channel access needed to copy the stored source messages.
- If the bot must manage join requests, create or repair invite links, or publish generated links to `DEEPLINK_CHANNEL`, grant the corresponding channel permissions.
- Configure Force Join channels through `FORCE_JOIN_CHANNELS` and/or the settings interface. Verify the bot can check membership and perform the required invite/join-request operations for each channel.
- Users are registered when they interact with the bot; broadcast recipients are selected from the stored active-user records.

## MongoDB and background workers

The database name is explicitly configured with `MONGODB_DB_NAME`. MongoDB stores user state, settings, moderator records, saved source-message references, delivery requests/tasks, and broadcast job/recipient state. The application initializes indexes and performs user-storage migration during startup.

The background worker set includes:

- **Delivery task worker:** watches and processes scheduled delivery/deletion tasks.
- **Broadcast worker:** watches queued broadcast jobs, delivers to eligible recipients, applies retry delays, and persists recipient progress.
- **Daily cleanup worker:** runs retention cleanup at 04:00 Asia/Kolkata, including completed transient records, old draft broadcasts, and expired pending join requests.

Workers are supervised and restarted after unexpected exits. MongoDB change streams are used by the queue workers, so the MongoDB deployment must support change streams (for example, a replica set or sharded cluster; MongoDB Atlas supports this).

The polling process uses a MongoDB lease to coordinate update polling for the configured bot/database. In split mode, polling and worker processes must point to the same database.

## Health checks and logging

The HTTP server listens on `0.0.0.0:$PORT`; the default port is `10000`. Both `/` and `/health` expose the readiness response.

- Before startup completes: HTTP **503**, JSON status `starting`.
- After startup initialization: HTTP **200**, JSON status `ok`.

The process writes logs to standard output. Set `LOG_LEVEL` to adjust verbosity (default `INFO`). MongoDB connection retries and worker failures are logged.

## Tests and CI

Install the dependencies and run the full test suite:

```sh
pip install -r requirements.txt
PYTHONPATH=. pytest -q
```

Compile all application and test Python files:

```sh
python -m compileall -q app main.py tests
```

GitHub Actions workflow `.github/workflows/ci.yml` runs on pushes and pull requests targeting `main`. It sets up Python 3.12, installs the requirements, compiles the Python files, and runs `pytest -q`.

A passing CI run verifies the automated checks in that workflow; it does not replace live smoke tests against Telegram, MongoDB Atlas, or the production hosting environment.

## Repository layout

```text
.
├── app/
│   ├── config.py                 # Validated environment configuration
│   ├── database/                 # MongoDB connection, file/user storage, cleanup
│   ├── handlers/                 # Telegram commands, callbacks, and workflows
│   ├── middlewares/              # Middleware package
│   └── services/                 # Delivery, links, permissions, polling, formatting
├── deploy/
│   └── file-bot.service.example  # Example systemd unit
├── tests/                        # Pytest regression and behavior tests
├── .github/workflows/ci.yml      # Python compile and test workflow
├── .env.example                  # Environment-variable template
├── Dockerfile
├── main.py                       # Application lifecycle and entry point
└── requirements.txt              # Runtime and test dependencies
```

## Operational limitations

- The source channel contains the actual Telegram posts; MongoDB stores references. A source post that has been deleted or become inaccessible cannot be reconstructed from the database reference.
- Telegram Bot API does not provide a general history-reading method for arbitrary channel posts. Batch caption/entity recovery therefore depends on the bot being able to access the referenced post; protected content may prevent recovery/copying.
- Exactly-once delivery cannot be guaranteed across a crash after Telegram accepts a send but before MongoDB records the result. The implementation tracks ambiguous/in-flight outcomes to avoid blindly assuming delivery succeeded or failed.
- Telegram generally does not allow a bot to delete user-authored messages in private chats. A deletion operation is successful only when Telegram confirms it.
- A passing unit/regression test suite does not prove live Telegram permissions, MongoDB change streams, Render configuration, or external shortener API behavior. Test those integrations in the target environment.

## Troubleshooting

- **Configuration fails at startup:** verify `BOT_TOKEN`, `MONGODB_URI`, `MONGODB_DB_NAME`, and at least one positive owner ID.
- **MongoDB keeps retrying:** check the connection URI, credentials, network/IP allow-list, TLS settings, database availability, and change-stream support.
- **Generated deep link cannot be resolved:** verify that the record exists in the same `MONGODB_DB_NAME` used by the bot and that the complete Telegram start payload was copied.
- **A source message cannot be copied:** confirm that the bot can access the source channel/message and that the source post still exists or is not protected against copying.
- **Force Join does not complete:** check channel usernames/IDs, bot membership and administrator permissions, invite-link validity, and join-request handling.
- **Broadcasts remain pending:** inspect worker logs, MongoDB change-stream availability, recipient state, and whether a process with `SERVICE_ROLE=all` or `SERVICE_ROLE=worker` is running.
- **Health check remains 503:** the service has not completed startup initialization; inspect logs for configuration or MongoDB errors.

---

Keep production credentials in the hosting provider's secret/environment settings or a protected local `.env` file. Do not commit secrets to Git.

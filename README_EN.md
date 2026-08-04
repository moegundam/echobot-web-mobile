<div align="center">

<img src="./assets/banner.jpg" width="100%" alt="EchoBot Banner" />

</div>

# EchoBot Web Mobile Management Edition

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

> Traditional Chinese version: [README.md](./README.md)

`moegundam/echobot-web-mobile` is a Web/Mobile management edition rebuilt on top of [KdaiP/EchoBot](https://github.com/KdaiP/EchoBot). This is not only a visual reskin: this fork turns the original mostly single `/web` operation surface into a local-development, mobile-testing, 10-user private-test, Stage, Messenger, Console, and Admin management build.

## How Much This Fork Changes

Based on the currently verifiable pages, APIs, tests, documentation, and smoke scripts, this fork adds or refactors **13 feature groups** compared with the original EchoBot, and fixes or tightens **9 categories of public-readiness issues**. This is counted by feature group, not by commit count, line diff, or individual button count.

### 13 Added Or Refactored Feature Groups

| # | Feature group | Description |
|---:|---|---|
| 1 | Stage frontend | `/stage` is now the formal interaction display for character, subtitles, TTS, Live2D, and stage state |
| 2 | Messenger entry | `/messenger` is an internal Web Chat that continues a Session without requiring manual bot/session text entry |
| 3 | Console operations | `/console` is the operator workbench, with `/web` compatibility and cross-page navigation |
| 4 | Admin backend | `/admin` now links guide, structure, deployment, models, voice, Live2D, characters, channels, and other setup pages |
| 5 | Session-centered runtime | Session drives character, model, voice, Live2D, channel entry, and conversation state resolution |
| 6 | Three-language i18n | English, Traditional Chinese, and Simplified Chinese switching for the main static and dynamic UI |
| 7 | Device/display modes | Auto, mobile, tablet, and desktop/dense modes for usable layouts across screen sizes |
| 8 | Trusted-user / Session security | Cloudflare Access namespaces, durable Session Privacy Mode, and fail-closed speech/schedule/MCP/Gateway policy |
| 9 | Stage Event Broker | user/session scoped SSE broker for subtitles, emotion, expression, motion, and Stage replay |
| 10 | Runtime profiles | LLM, Voice, and Live2D Admin pages; characters bind a full interaction config and support package import/export |
| 11 | Channel gateways | Telegram/Discord setup, smoke checks, stage target projection, and deterministic `/ping` verification |
| 12 | Open WebUI / deployment / CI | Narrow OpenAPI bridge, Docker package, deployment readiness, public safety scan, browser smoke, and CI verification |
| 13 | Session Memory v2 | SQLite user/session/character scopes, bulk lifecycle, durable Session/Character deletion journals, ReMe LRU, provenance, TTL, review, audit, and Privacy Mode isolation |

### 9 Fixed Or Tightened Issue Categories

| # | Category | What changed |
|---:|---|---|
| 1 | Public information leakage | `/api/health` no longer exposes local absolute paths, and README avoids private hosts or tokens |
| 2 | Secret display and storage | API keys, bot tokens, bridge tokens, and webhook secrets expose configured status only; channel credentials are no longer stored in `channels.json` |
| 3 | Console/Admin responsibility split | Admin owns persistent setup; Console owns testing and temporary runtime overrides that can apply to Stage |
| 4 | Mixed model settings | `/admin/models` is LLM-only; Voice and Live2D moved to dedicated pages |
| 5 | Hardcoded language text | Main buttons, placeholders, status text, and dynamic copy moved into i18n |
| 6 | Session/platform confusion | Users primarily select Sessions; Channel is an entry point and metadata, not the core logic |
| 7 | Mobile/desktop layout issues | 360/390/430/768 viewports and desktop split operations were tightened |
| 8 | Unstable gateway tests | `/ping` / `/smoke` deterministic commands avoid relying on exact LLM output for E2E checks |
| 9 | Weak public-readiness verification | Added public safety scan, browser smoke, targeted tests, and GitHub Actions status checks |

## Screenshots

| Admin backend | Site structure |
|---|---|
| ![Admin overview](./docs/assets/screenshots/admin-overview.png) | ![Site structure](./docs/assets/screenshots/site-structure.png) |
| Operation guide | Mobile Stage |
| ![Operation guide](./docs/assets/screenshots/operation-guide.png) | ![Mobile Stage](./docs/assets/screenshots/stage-mobile.png) |

## Integration Scope, Sources, And Acknowledgements

The table below separates code and dependencies actually included in this repository from design references and external services connected through APIs or configuration. This prevents a reference project from being mistaken for an imported backend.

| Category | Project or service | Included in this repo | Actual relationship in this edition |
|---|---|---:|---|
| Implementation base | [KdaiP/EchoBot](https://github.com/KdaiP/EchoBot) | Yes | This repository extends EchoBot and preserves its Python/FastAPI, Agent, Web, Live2D, ASR/TTS, and Channel foundation. |
| Interaction reference | [Open-LLM-VTuber/Open-LLM-VTuber](https://github.com/Open-LLM-VTuber/Open-LLM-VTuber) | No | Reference for Live2D, voice interaction, ASR/TTS, and VTuber UX; its backend, tests, and assets are not merged. |
| Architecture reference | [tinyhumansai/openhuman](https://github.com/tinyhumansai/openhuman) | No | Reference for durable runs, scoped memory, model routing, MCP, privacy mode, and approval workflows; no source, tests, assets, submodule, or runtime dependency is added. OpenHuman currently uses GPL-3.0, so this repository keeps an explicit reference-only boundary while remaining MIT. |
| Actual runtime dependency | [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) | Yes | The native MCP client uses the official `mcp==2.0.0` package. EchoBot owns the profile, discovery, allowlist, secret-reference, policy, and approval boundaries. |
| Operator tool entry | [Open WebUI](https://github.com/open-webui/open-webui) | No | Connected through EchoBot's narrow OpenAPI bridge; Open WebUI is not vendored and does not replace EchoBot Stage, Console, Admin, or Channel gateways. |
| Deployment and login | [Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/) / Access | No | Connected through HTTPS, trusted-user headers, and Access policy; Cloudflare runtime is not bundled in this repository. |
| External messaging | Telegram / Discord | No | Connected through bot APIs and gateway adapters; tokens remain in local secrets or environment configuration and never enter Git. |
| Model services | LiteLLM / Ollama / vLLM / OpenAI-compatible APIs | No | Connected through provider endpoints and model profiles; model weights and provider services are not bundled in the EchoBot image. |

### What This Edition Actually Adds

- Stage, Messenger, Console, and Admin entrances, while preserving `/web` as a compatibility entry.
- A Session-centered runtime connecting Character, LLM, Voice, Live2D, Channel entry, and conversation state.
- Three-language i18n, mobile/tablet/desktop display modes, the Stage Event Broker, Telegram/Discord smoke checks, and the Open WebUI narrow bridge.
- LLM, Voice, Live2D, Character package, Session Memory v2, Privacy Mode, Tool Policy, Durable Run, and native MCP management capabilities.
- Deployment, architecture, API, operation, troubleshooting, public-safety, and CI documentation so current behavior and unfinished boundaries remain reviewable.

### Explicitly Not Included

- No second Open-LLM-VTuber or OpenHuman backend is created.
- No OpenHuman GPL-3.0 source, tests, assets, or generated code are copied or adapted into this MIT repository.
- Bot tokens, API keys, Cloudflare tokens, Open WebUI tokens, model weights, and local `.echobot/` data are not committed to Git.
- Live2D assets, model weights, voice providers, messaging platforms, and external services have their own licenses or terms; this repository's MIT license does not grant rights to those third-party materials or services.

### Acknowledgements

Thank you to the maintainers and contributors of the following projects, which helped this EchoBot Web/Mobile edition improve on a proven foundation:

- [KdaiP/EchoBot](https://github.com/KdaiP/EchoBot) for the main architecture and original MIT-licensed foundation.
- [Open-LLM-VTuber](https://github.com/Open-LLM-VTuber/Open-LLM-VTuber) for Live2D and voice-interaction design references.
- [OpenHuman](https://github.com/tinyhumansai/openhuman) for architectural inspiration around durable runs, MCP, memory, and privacy workflows. This is a reference-only acknowledgement and does not imply code integration or endorsement.
- The upstream EchoBot README also acknowledges [nanobot](https://github.com/HKUDS/nanobot), [CoPaw](https://github.com/agentscope-ai/CoPaw), and [AstrBot](https://github.com/AstrBotDevs/AstrBot). This fork preserves that upstream provenance; the classifications in this README and the documentation define what this fork actually includes.

When a new third-party project, model, asset, or document is referenced, record its source, license, and purpose in the README, relevant documentation, or asset directory. These acknowledgements do not imply endorsement by third parties and do not replace their individual license terms.

## Feature Details

### 1. Layered Web Product Entrances

Original EchoBot mainly used `/web` as the operation page. This edition adds and organizes multiple product entrances:

| Page | Path | Purpose |
|---|---|---|
| Stage | `/stage?session_name=<name>` | Display-only character view, subtitles, TTS, and Live2D lip sync; can select a configured messaging target |
| Messenger | `/messenger` | Lightweight chat entry, defaulting to `chat_only`; can select configured Telegram/Discord targets instead of typing a session |
| Console | `/console` | Operator workbench, carrying the original `/web` control surface |
| Compatible Web | `/web` | Preserved legacy entry, mapped to Console |
| Admin | `/admin` | Admin index, health, API docs, jobs, and management pages |
| Operation Guide | `/guide` | Role-aware usage, expected outcomes, and troubleshooting |
| Admin Operation Guide | `/admin/guide` | Full Admin setup and deployment guidance, sharing role-filtered content with `/guide` |
| Site Structure | `/admin/structure` | Route map, Console sections, and API namespace boundaries |
| Sessions | `/admin/sessions` | Create, inspect, and maintain Sessions; Session is the core entity for character, model, channel entry, and conversation state |
| Characters | `/admin/characters` | Manage role prompts, LLM / Voice / Live2D bindings, emotion maps, and character package import/export |
| LLM Models | `/admin/models` | Manage LLM provider, model, base URL, API key, and inference parameters |
| Voice Models | `/admin/voice-models` | Manage STT/TTS provider, voice, language, and voice profiles |
| Live2D | `/admin/live2d` | Manage Live2D selection, asset catalog, and visual profiles |
| Channels | `/admin/channels` | Telegram / Discord setup and smoke checks, plus QQ/LINE/WhatsApp gateway management entry |
| Open WebUI Bridge | `/admin/openwebui` | Narrow OpenAPI bridge instructions for Open WebUI |
| Deployment | `/admin/deployment` | Readiness checks for local service, Cloudflare, GitHub Actions, and the Open WebUI bridge |

### 2. Mobile And Desktop Display Modes

This edition adds consistent language and display controls:

- Languages: English, Traditional Chinese, Simplified Chinese.
- Display modes: Auto, Mobile, Tablet, Desktop / Dense.
- Console, Stage, Messenger, and Admin pages share the same switching pattern.
- `/console` adapts its operation layout based on device and selected display mode.
- Stage full screen and automatic control-bar hiding support presentation use. Mouse-wheel, touch zoom, and reset controls share one character-view state.
- Console includes model and voice search. After `Apply to Stage`, the `Applied to Stage` status means the change is temporary for the selected Session and does not overwrite an Admin profile.

### 3. Sitewide Language Switching

The original static DOM translation approach has been expanded to dynamic modules:

- ASR, TTS, sessions, roles, Live2D, traces, attachments, and messages refresh when the language changes.
- Most dynamic buttons, placeholders, titles, aria labels, status text, and error messages now use the shared i18n layer. New UI should follow the same pattern.
- The default language is English, with Traditional Chinese and Simplified Chinese available.

### 4. Cloudflare Local Tunnel Testing Deployment

A Local Tunnel profile was added for private testing: EchoBot runs locally or on a Mac host, while Cloudflare Tunnel + Access provides HTTPS and login.

Related files:

- [`docs/deployment/local-tunnel.md`](./docs/deployment/local-tunnel.md)
- [`docs/deployment/docker.md`](./docs/deployment/docker.md)
- [`docs/deployment/openwebui-stable-entry.md`](./docs/deployment/openwebui-stable-entry.md)
- [`docs/deployment/cloudflared-local-tunnel.example.yml`](./docs/deployment/cloudflared-local-tunnel.example.yml)
- [`.env.local-tunnel.example`](./.env.local-tunnel.example)

Recommended Local Tunnel command:

```shell
python -m echobot app --host 127.0.0.1 --port 8000
```

For local development, use another port when needed:

```shell
python -m echobot app --host 127.0.0.1 --port 8001
```

### 5. Cloudflare Access Trusted-User Boundary

This edition adds trusted-header support so private-test data can be isolated by logged-in identity:

- Default trusted user header: `Cf-Access-Authenticated-User-Email`
- Tunnel/production profiles also require `Cf-Access-Jwt-Assertion`; after `cloudflared` validates the JWT, EchoBot compares its email claim with the trusted user header.
- When enabled, protected pages, API docs, `/api/*`, and the ASR WebSocket require a trusted user id.
- Sessions, history, jobs, attachments, and settings are stored under `.echobot/users/<user_id>/...`.
- Different users should not see each other's sessions, history, jobs, attachments, or Stage events.
- `ECHOBOT_ADMIN_ALLOWLIST` names administrators who may enter `/admin*` and manage secrets, providers, channels, deployment, and persistent configuration.
- `ECHOBOT_OPERATOR_ALLOWLIST` may separately name operators who can enter `/web` and `/console`, operate their own sessions, and apply temporary Stage/runtime overrides without overwriting Admin profiles.
- Operators cannot enter `/admin*`, read owner-global status, upload persistent assets, change provider endpoints, or use `auto` / `force_agent` Agent routes. Regular testers continue to use only `/messenger` and `/stage`.
- Web config, Session runtime-context, and health responses redact provider endpoints, API-key status, local resource paths, Channel/bus status, and global runtime settings for non-Admin callers.

### 6. Stage Event Broker

A user/session scoped Stage event flow was added:

- `GET /api/stage/events?session_name=<name>`: subscribe to Stage events over SSE.
- `POST /api/stage/events`: publish subtitles and stage events.
- The current app runtime defaults to a bounded in-memory broker keyed by trusted user plus session, with `Last-Event-ID` cursor replay.
- A Redis Streams adapter foundation is available. It uses one hashed key, retention limit, and TTL per user/session; it is not the default runtime and has not yet passed a real Redis cross-process acceptance test.
- Stage updates subtitles on `assistant_delta` and performs final subtitle/TTS behavior on `assistant_final`.
- Stage events can carry `emotion`, `expression`, and `motion`; `character_state` can update Live2D expression/motion without changing subtitles.
- `/admin/characters` can maintain an emotion map per character; when an event only provides `emotion` and the session has a bound role, the backend fills the mapped Live2D `expression` / `motion`.

### 7. Open WebUI Bridge Interface

The EchoBot-side narrow bridge and local smoke path are implemented. External Open WebUI usage still needs a bridge token and a trusted network entrypoint:

- `GET /api/openwebui/tools/openapi.json`
- `GET /api/openwebui/sessions`
- `POST /api/openwebui/stage/events`
- `POST /api/openwebui/chat`

Security design:

- The bridge uses a server-to-server Bearer token.
- The full site `/openapi.json` is not exposed to Open WebUI.
- By default, bridge calls require `target_user_id` or `ECHOBOT_OPENWEBUI_BRIDGE_USER_ID` so they do not write into the shared root runtime.
- `ECHOBOT_OPENWEBUI_ALLOWED_TARGET_USERS` must explicitly list every user namespace the bridge may target; an empty allowlist fails closed and denies all named targets.
- The default route mode is `chat_only`.
- Operator-agent mode must be explicitly enabled before higher-risk routing is allowed.

### 8. Runtime Profiles: LLM, Voice, And Live2D Pages

Runtime model configuration is split across three Admin pages so model, voice, and visual settings do not get mixed into one confusing profile:

- `/admin/models`: manages only LLM / chat model provider, model, base URL, API key, and inference parameters.
- `/admin/voice-models`: manages STT/TTS provider, model, voice, language, base URL, and API key.
- `/admin/live2d`: manages Live2D selection, available catalog entries, and visual profiles.
- `/admin/characters`: binds LLM, Voice, and Live2D into a complete character interaction unit.
- `/console`: can make temporary runtime overrides for the selected session. Console changes do not overwrite Admin profiles, but they can be applied to Stage.

### 9. Character Packages

`/admin/characters` can export and import one character package:

- Exports include the role prompt, LLM / Voice / Live2D bindings, emotion map, and a non-sensitive model settings snapshot.
- Exports do not include API keys, bot tokens, Cloudflare/Open WebUI tokens, or `.echobot/` secrets.
- Imports can use a new character name or overwrite an existing character.
- v1 uses JSON packages and does not bundle Live2D asset files; model API keys are still filled from `/admin/models`.

### 10. Session Memory v2

Session Memory v2 is a local-first, Session-centered memory layer:

- SQLite is authoritative for the `user`, `session`, and `character` scopes; review, expiry, revision, provenance, and audit are explicit state.
- Session deletion uses a four-stage durable journal and fail-closed tombstone. Startup reconciliation resumes incomplete cleanup, while corrupt or pending state blocks recreating the same Session name.
- Character deletion uses a durable `role_deleted -> memory_deleted -> settings_deleted` journal. The Role is removed first and referencing Sessions are reset. A failure keeps the Character name reserved, and the next startup finishes memory and settings cleanup before activation.
- ReMe is optional and non-authoritative. ReMe scopes use an LRU with a default maximum of 8, configurable with `ECHOBOT_MEMORY_REME_MAX_SCOPES` from 1 to 64; it contributes compressed summaries only, while original history remains the fallback.
- `ECHOBOT_MEMORY_RETENTION_DAYS` defaults to 90 for physically purging expired or deleted memory. Only audit rows belonging to physically purged memory are removed in the same transaction; audit trails for active memory remain.
- Scope rename, delete, restore, and related audit writes use bulk SQLite operations to reduce per-entry work.
- Persisted provider and secret-like values pass through a bounded sanitizer; API keys, bot tokens, credentials, URL userinfo, escaped assignments, and private keys are redacted while approved secret references can remain.
- Memory is untrusted historical data. Data envelopes, policy checks, and permission boundaries reduce prompt-injection risk; memory does not grant tools, approvals, or Privacy Mode changes, and the system does not claim that a model can never execute an embedded request.

### 11. Channels Admin Page

`/admin/channels` has been upgraded from a read-only planning page into a messaging-platform setup entry:

- Telegram can store enabled state, allow list, bot token, proxy, reply-to-message behavior, and whether pending updates are dropped on startup.
- Discord can store enabled state, allow list, bot token, webhook URL, webhook secret, application/guild/channel ids. It currently supports the secret-protected `POST /api/channels/discord/webhook` inbound bridge, outbound webhook delivery, and native Discord bot events after `discord.py` is installed and Message Content Intent is enabled.
- Secret fields expose configured status only in the API and UI. Telegram, Discord, and QQ credentials are stored outside the repository in `.echobot/channel_secrets.json` with mode `0600`; legacy inline secrets are migrated on the next save.
- Saving an enabled channel waits for the adapter to report ready. Activation failure returns a sanitized `409`, does not replace the persisted configuration, and restores the previously working runtime.
- `POST /api/channels/{channel}/smoke` provides safe local readiness checks without echoing tokens in responses.
- `scripts/telegram_gateway_smoke.py` and `scripts/discord_gateway_smoke.py` rerun gateway checks. Plain text validates session history, while deterministic `/ping` / `/smoke` commands validate Stage replay because those commands do not write normal conversation history.
- `GET /api/channels/stage-targets` exposes a secret-free messaging target list so `/stage` and `/messenger` can select the Stage session bound to a configured platform.
- Telegram Bot API `getMe`, poller startup, Bot API outbound, session binding, and Stage target projection have a repeatable smoke path. Real bot tokens must stay in repo-external ignored runtime config.
- Production messaging gateways can set `mirror_to_stage` and `stage_session_name`; the maintainer environment has verified Telegram `/ping TG_OK` inbound reply and `/stage` mirroring.
- The Discord webhook bridge can receive secret-protected local or reverse-proxy inbound requests. The native Discord bot events adapter is implemented, and the maintainer environment has verified Discord `/ping DISCORD_OK` gateway reply and `/stage` mirroring. Production still requires a repo-external bot token, Discord Developer Portal Message Content Intent, and an EchoBot restart.
- Messaging gateways include deterministic `/ping <text>` / `/smoke <text>` smoke commands so platform E2E tests do not depend on LLM exact-output obedience.
- External runtime owner ids are platform-prefixed (for example, `telegram:123` and `discord:123`), so equal numeric ids cannot share Sessions, memory, or attachments across platforms.

### 12. Deployment And Architecture Documentation

This edition adds planning, site structure, and reference documents:

- [`docs/README.md`](./docs/README.md): complete documentation entrypoint grouped into current operation, reference/planning, and historical records.
- [`docs/implementation/echobot-web-mobile-integration-plan.md`](./docs/implementation/echobot-web-mobile-integration-plan.md)
- [`docs/implementation/echobot-web-page-links.md`](./docs/implementation/echobot-web-page-links.md)
- [`docs/implementation/echobot-web-site-structure.md`](./docs/implementation/echobot-web-site-structure.md)
- [`docs/implementation/open-llm-vtuber-reference-gap.md`](./docs/implementation/open-llm-vtuber-reference-gap.md)
- [`docs/architecture/modular-runtime-foundation-2026-07-20.md`](./docs/architecture/modular-runtime-foundation-2026-07-20.md)
- [`docs/architecture/modular-api-review-2026-07-20.md`](./docs/architecture/modular-api-review-2026-07-20.md)
- [`docs/architecture/stage-event-broker.md`](./docs/architecture/stage-event-broker.md)
- [`docs/database/session-store-backends.md`](./docs/database/session-store-backends.md)
- [`docs/implementation/privacy-speech-mcp-gateway-pr4-2-2026-08-03.md`](./docs/implementation/privacy-speech-mcp-gateway-pr4-2-2026-08-03.md)
- [`docs/implementation/secret-references-pr4-3-2026-08-03.md`](./docs/implementation/secret-references-pr4-3-2026-08-03.md)

The runtime foundation now includes bounded user runtimes and caches, revisioned runtime context with `ETag`/`304`, JSONL/SQLite Session repositories, and explicit migration/export. The memory Stage broker is single-worker only; multi-worker deployments must select Redis explicitly and never silently fall back to memory.

## Current Status And Public-Repo Notes

Completed so far:

- The EchoBot base has been organized into a Web/Mobile management edition while preserving the compatible `/web` entry.
- `/stage`, `/messenger`, `/console`, `/admin`, and the Admin guide/structure/models/Open WebUI/channels pages have been added.
- English, Traditional Chinese, and Simplified Chinese switching is applied to static pages and the main dynamic UI.
- Mobile/tablet/desktop display modes have been added, with 360x800, 390x844, 430x932, and 768x1024 viewport checks expected to avoid horizontal overflow.
- First-version interfaces and documentation exist for Cloudflare Local Tunnel, trusted-user isolation, Stage Event Broker, Open WebUI bridge APIs, LLM / Voice / Live2D profiles, Character Packages, and Channels setup/smoke checks.
- Telegram/Discord and Open WebUI have historical maintainer-environment evidence, while Voice TTS/ASR has local smoke evidence. A new deployment must still rerun fresh platform, Stage, permission, and device acceptance.
- Console/Admin UX has been tightened: route mode no longer shows raw enum values, Messenger uses the Session route mode, Stage/Messenger include cross-surface navigation, and Open WebUI/Channels show repeatable entrypoint and verified-platform status.
- The public-facing safety default is now `ECHOBOT_SHELL_SAFETY_MODE=workspace-write`.
- Session Privacy Mode now covers ASR/TTS/VAD, cron/heartbeat, Open WebUI, and external Gateway delivery. Outbound is checked before queueing and immediately before platform adapter `send()`; MCP maintenance and speech-model downloads are disabled by default.
- Compose uses a loopback Nginx ingress while the app port remains internal. Ingress enforces request-size, rate, and stream-connection limits, dynamically re-resolves the app through Docker DNS, and uses an HTTP live healthcheck against the serving path.
- Runtime/dev dependencies use hash-enforced locks. CI records separate SBOM/Trivy evidence for Python dependencies, the EchoBot app image, and the Nginx ingress image, then creates provenance/attestation for the app image. Publication completion is determined by the current GitHub Actions run.

Not finished or still planned:

- LINE and WhatsApp production runtime adapters remain planned; the QQ adapter still has a built-in entry but has not had a long-running real-platform check.
- The EchoBot-side narrow Open WebUI bridge API, documentation page, and local smoke script exist. Historical reverse-tunnel evidence is retained, but each new deployment must rerun tool-spec, Stage, chat, and permission E2E. Cloudflare Tunnel / Access remains the formal HTTPS entrypoint.
- `/admin` v1 is mostly an index, guide, and status surface. It is not a complete production SaaS admin console.
- Stage / Live2D / ASR / TTS have v1 integration and local smoke coverage. Real-device microphone and long-running voice interaction checks still need HTTPS plus real-device validation.
- Multi-user private testing should use Cloudflare Access or a trusted reverse proxy. Do not expose the local service anonymously to the public internet.

A public repository means the code and documentation are browseable. It does not mean this system is safe to deploy anonymously. Before internet deployment, read [`SECURITY.md`](./SECURITY.md) and enable the trusted-user security boundary.

## Quick Start

### 1. Install Dependencies

Python 3.11 or newer is recommended.

```shell
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Create Configuration

```shell
cp .env.example .env
```

Common OpenAI-compatible configuration:

```text
LLM_API_KEY=your_api_key_here
LLM_MODEL=your-model-name
LLM_BASE_URL=https://your-provider.example/v1
```

Automatic speech-model download is disabled by default, so a first text-only startup does not fetch Kokoro, SenseVoice, or Silero:

```text
ECHOBOT_TTS_KOKORO_AUTO_DOWNLOAD=false
ECHOBOT_ASR_SHERPA_AUTO_DOWNLOAD=false
ECHOBOT_VAD_SILERO_AUTO_DOWNLOAD=false
```

When local assets are required, preferably preload them during a maintenance window using the SHA-256 values in `.env.example`. If download is explicitly enabled, allow time and disk space. These flags do not disable an external OpenAI-compatible speech provider.

Configure local models, remote private model services, and API keys in your own `.env` file or secret manager. Do not put real hosts, tailnet IPs, model inventories, or keys into a public repository.

MCP `secret_ref` accepts legacy `ENV_NAME`, `env:ENV_NAME`, and `keyring:account`; `file:` references are rejected. Containers should use environment variables or mounted `_FILE` secrets instead of the host keychain. See [`docs/implementation/secret-references-pr4-3-2026-08-03.md`](./docs/implementation/secret-references-pr4-3-2026-08-03.md).

### Model And CUDA Deployment Strategy

The EchoBot Docker image is a lightweight app runtime by default. It does not bundle LLM weights or a CUDA runtime. For GB10, LiteLLM, Ollama, vLLM, or another GPU provider, run that provider separately and connect EchoBot through an OpenAI-compatible endpoint. EchoBot should focus on sessions, characters, Stage, Messenger, Console, Admin, and channel gateways.

### 3. Start The Local Server

```shell
python -m echobot app --host 127.0.0.1 --port 8000
```

If port 8000 is already in use:

```shell
python -m echobot app --host 127.0.0.1 --port 8001
```

### Docker / Compose Startup

This edition provides an `Nginx ingress + EchoBot app` Compose package. Run it on the designated Docker host (the maintainer workflow uses an external Mac mini Docker server); a normal workstation does not need a local Docker daemon:

```shell
cp docker.env.example docker.env.local
docker compose build
docker compose up -d
curl -fsS http://127.0.0.1:8080/healthz
```

The app container's port `8000` is visible only inside the Compose network. Browsers, Cloudflare Tunnel, and health smoke use the loopback ingress at `127.0.0.1:8080`.

Production deployments should use a digest-qualified GitHub Container Registry image:

```text
ghcr.io/moegundam/echobot-web-mobile@sha256:<digest>
```

See [`docs/deployment/docker.md`](./docs/deployment/docker.md), [`docs/security/secret-storage.md`](./docs/security/secret-storage.md), and [`docs/architecture/stage-event-broker.md`](./docs/architecture/stage-event-broker.md).

### 4. Open The Pages

```text
http://127.0.0.1:8000/console
http://127.0.0.1:8000/stage?session_name=demo
http://127.0.0.1:8000/messenger
http://127.0.0.1:8000/admin
```

### 5. First Success In 10–15 Minutes

1. As an Admin, open `/admin/models`, create or select an LLM profile, save it, and press Test connection. The UI reports a ready connection only after the real smoke succeeds.
2. Open `/admin/characters`, create a character, and bind that LLM profile. Voice and Live2D can remain unset for the first text-only test.
3. Open `/admin/sessions`, create a Session named `demo`, and select the character.
4. As an Operator or Admin, open `/console`, select `demo`, and send one message. Console edits are temporary for the selected Session and do not overwrite Admin profiles.
5. Open `/stage?session_name=demo` in another tab and confirm the same final reply appears as a subtitle. If it does not, first verify that Console and Stage use the same Session, then follow `/guide` troubleshooting.

The first-success criterion is: model connection smoke passes, Console receives a reply, and Stage displays the final subtitle for the same Session. Voice and Live2D do not block this initial text path.

## Tests

```shell
python -m pytest
```

This branch has repeatable verification for:

- Browser smoke for the main routes across mobile/tablet/desktop viewports.
- i18n key coverage and HTML translatable attribute checks.
- API route/auth tests.
- Browser smoke: `scripts/browser_smoke.py --base-url http://127.0.0.1:8001`.
- Public safety scan: `scripts/check_public_safety.py`.
- Full pytest / CI: use the current GitHub Actions and release evidence; the README does not pin a test count that will become stale.

## Project Rules

1. Preserve the upstream EchoBot MIT License and copyright.
2. Any third-party source used by README, docs, assets, models, or code must state its source, license, and purpose.
3. Secrets must not be committed, including LLM keys, Cloudflare tokens, Open WebUI bridge tokens, and chat platform bot tokens.
4. Private testing should use Cloudflare Access or a trusted reverse proxy first; do not expose the system anonymously by default.
5. `/messenger` and external chat gateways default to `chat_only`; tool-capable Agent behavior needs a separate approval gate.
6. User data is stored under `.echobot/users/<user_id>/...` by default and must not be mixed across users.
7. New pages must support English, Traditional Chinese, and Simplified Chinese.
8. Major features need documentation and tests, with at least one rerunnable minimum verification path.

## License

This project follows the MIT License. See [`LICENSE`](./LICENSE). The upstream EchoBot copyright remains KdaiP's, and this fork's additional modifications are marked under `moegundam` in the same MIT license file.

License notices:

```text
Copyright (c) 2026 KdaiP
Additional modifications Copyright (c) 2026 moegundam
```

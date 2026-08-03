# EchoBot Integrations And Acknowledgements - 2026-08-04

## 中文版

### 文件目的

本文件是公開 repo 的來源與整合邊界說明。它回答三個問題：哪些專案真的進入 EchoBot、哪些只提供設計參考、哪些是透過 API 或設定接上的外部服務。

### 來源與整合矩陣

| 分類 | 專案或服務 | 是否進入本 repo | 用途與邊界 |
|---|---|---:|---|
| 實作基底 | [KdaiP/EchoBot](https://github.com/KdaiP/EchoBot) | 是 | 本 repo 的 fork/base；保留 Python/FastAPI、Agent、Web、Live2D、ASR/TTS、Channel 與 MIT provenance。 |
| 互動參考 | [Open-LLM-VTuber/Open-LLM-VTuber](https://github.com/Open-LLM-VTuber/Open-LLM-VTuber) | 否 | 參考 Live2D、語音互動、ASR/TTS 與 VTuber UX；不合併 backend、測試或素材。 |
| 架構參考 | [tinyhumansai/openhuman](https://github.com/tinyhumansai/openhuman) | 否 | 參考 durable runs、scoped memory、MCP、model routing、privacy mode 與 approval workflow；不加入 source、測試、資產、submodule 或 runtime dependency。上游目前標示 GPL-3.0，因此本 repo 僅採 reference-only 邊界。 |
| 實際 runtime dependency | [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) | 是 | requirements 使用官方 `mcp==2.0.0`；EchoBot 自己實作 MCP profile、discovery、allowlist、secret reference、policy 與 approval。 |
| 操作員工具入口 | [Open WebUI](https://github.com/open-webui/open-webui) | 否 | EchoBot 提供 narrow OpenAPI bridge；Open WebUI 是外部工作台，不是 EchoBot 的替代 backend。 |
| 部署與登入 | [Cloudflare Tunnel / Access](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/) | 否 | 透過 HTTPS、trusted-user header 與 Access policy 接入；Cloudflare runtime 不 vendored。 |
| 外部通訊 | Telegram / Discord | 否 | 透過 bot API 與 gateway adapter 接入；token 僅放在本機 secret 或 process environment。 |
| 模型服務 | LiteLLM / Ollama / vLLM / OpenAI-compatible API | 否 | 以 endpoint、model profile 與 provider 設定接入；模型權重與服務不打包進 EchoBot image。 |

### 本版本已實作的整合與新增能力

1. **產品入口**：`/stage`、`/messenger`、`/console`、`/admin`，並保留 `/web` 相容入口。
2. **Session runtime**：Session 解析 Character、LLM、Voice、Live2D、Channel entry 與 conversation state。
3. **操作與管理**：LLM、Voice、Live2D、Characters、Sessions、Channels、Open WebUI、部署檢查與操作說明頁。
4. **前台與語音**：Stage Event Broker、SSE replay、字幕、emotion/expression/motion、TTS/ASR 與 Live2D 狀態同步。
5. **Agent 能力**：Tool Policy、Durable Run、approval/resume、Session Memory v2、Privacy Mode 與原生 MCP client。
6. **通訊與工作台**：Telegram/Discord smoke 與 gateway routing；Open WebUI narrow bridge；provider 可接 LiteLLM、Ollama、vLLM 或其他 OpenAI-compatible API。
7. **公開品質**：三語文件、API/架構/部署說明、public safety scan、browser smoke、targeted tests 與 GitHub Actions。

### 明確未整合的內容

- 沒有把 Open-LLM-VTuber 或 OpenHuman 當成第二個 implementation base。
- 沒有複製或改寫 OpenHuman 的 GPL-3.0 source、測試、資產或 generated code。
- 沒有加入 OpenHuman submodule、vendor copy 或直接 runtime dependency。
- 沒有把 bot token、API key、Cloudflare token、Open WebUI token、模型權重或 `.echobot/` 本機資料放進 Git。
- Live2D 素材、模型權重、語音 provider、Telegram/Discord 平台與其他外部服務各自有授權或服務條款，不能只看本 repo 的 MIT License。

### 授權與致謝

- 本 repo 保留上游 EchoBot 的 MIT License 與原始 copyright notice；本 fork 的新增修改由 `moegundam` 維護。
- 感謝 [KdaiP/EchoBot](https://github.com/KdaiP/EchoBot) 提供主體架構與起點。
- 感謝 [Open-LLM-VTuber](https://github.com/Open-LLM-VTuber/Open-LLM-VTuber) 提供 Live2D、ASR/TTS 與 VTuber 互動設計參考。
- 感謝 [OpenHuman](https://github.com/tinyhumansai/openhuman) 提供 durable runs、MCP、memory 與 privacy workflow 的架構啟發；這是 reference-only 致謝，不表示程式碼整合或專案背書。
- EchoBot 上游 README 另致謝 [nanobot](https://github.com/HKUDS/nanobot)、[CoPaw](https://github.com/agentscope-ai/CoPaw) 與 [AstrBot](https://github.com/AstrBotDevs/AstrBot)；本 fork 保留該 provenance。

第三方專案、模型、素材與服務的來源、授權與用途，應以各自官方文件為準。本文件不改變任何第三方授權條款。

## English version

### Purpose

This document defines the public provenance and integration boundaries. It answers three questions: which projects are actually present in EchoBot, which projects are design references only, and which services are connected through APIs or configuration.

### Source And Integration Matrix

| Category | Project or service | Included in this repo | Purpose and boundary |
|---|---|---:|---|
| Implementation base | [KdaiP/EchoBot](https://github.com/KdaiP/EchoBot) | Yes | The fork/base for this repository; preserves the Python/FastAPI, Agent, Web, Live2D, ASR/TTS, Channel, and MIT provenance. |
| Interaction reference | [Open-LLM-VTuber/Open-LLM-VTuber](https://github.com/Open-LLM-VTuber/Open-LLM-VTuber) | No | Reference for Live2D, voice interaction, ASR/TTS, and VTuber UX; its backend, tests, and assets are not merged. |
| Architecture reference | [tinyhumansai/openhuman](https://github.com/tinyhumansai/openhuman) | No | Reference for durable runs, scoped memory, MCP, model routing, privacy mode, and approval workflows; no source, tests, assets, submodule, or runtime dependency is added. The upstream currently identifies as GPL-3.0, so this repository keeps a reference-only boundary. |
| Actual runtime dependency | [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) | Yes | `requirements` uses the official `mcp==2.0.0` package; EchoBot independently implements MCP profiles, discovery, allowlisting, secret references, policy, and approval. |
| Operator tool entry | [Open WebUI](https://github.com/open-webui/open-webui) | No | EchoBot exposes a narrow OpenAPI bridge; Open WebUI is an external workbench, not a replacement backend. |
| Deployment and login | [Cloudflare Tunnel / Access](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/) | No | Connected through HTTPS, trusted-user headers, and Access policy; Cloudflare runtime is not vendored. |
| External messaging | Telegram / Discord | No | Connected through bot APIs and gateway adapters; tokens remain in local secrets or the process environment. |
| Model services | LiteLLM / Ollama / vLLM / OpenAI-compatible APIs | No | Connected through endpoints, model profiles, and provider settings; model weights and services are not bundled in the EchoBot image. |

### Implemented Integration And Added Capability

1. **Product entrances**: `/stage`, `/messenger`, `/console`, and `/admin`, with `/web` retained for compatibility.
2. **Session runtime**: Session resolves Character, LLM, Voice, Live2D, Channel entry, and conversation state.
3. **Operations and administration**: LLM, Voice, Live2D, Characters, Sessions, Channels, Open WebUI, deployment checks, and operation guides.
4. **Stage and voice**: Stage Event Broker, SSE replay, subtitles, emotion/expression/motion, TTS/ASR, and Live2D state synchronization.
5. **Agent capability**: Tool Policy, Durable Run, approval/resume, Session Memory v2, Privacy Mode, and a native MCP client.
6. **Messaging and workbench**: Telegram/Discord smoke and gateway routing, Open WebUI narrow bridge, and provider connections for LiteLLM, Ollama, vLLM, or other OpenAI-compatible APIs.
7. **Public quality**: Three-language documentation, API/architecture/deployment guides, public-safety scans, browser smoke, targeted tests, and GitHub Actions.

### Explicitly Not Integrated

- Open-LLM-VTuber and OpenHuman are not second implementation bases.
- OpenHuman GPL-3.0 source, tests, assets, and generated code are not copied or adapted into this repository.
- No OpenHuman submodule, vendor copy, or direct runtime dependency is included.
- Bot tokens, API keys, Cloudflare tokens, Open WebUI tokens, model weights, and local `.echobot/` data are not committed to Git.
- Live2D assets, model weights, voice providers, Telegram/Discord, and other external services have their own licenses or terms; the repository MIT License does not cover them automatically.

### License And Acknowledgements

- This repository preserves EchoBot's MIT License and original copyright notice; additional fork changes are maintained by `moegundam`.
- Thank you to [KdaiP/EchoBot](https://github.com/KdaiP/EchoBot) for the main architecture and starting point.
- Thank you to [Open-LLM-VTuber](https://github.com/Open-LLM-VTuber/Open-LLM-VTuber) for Live2D, ASR/TTS, and VTuber interaction design references.
- Thank you to [OpenHuman](https://github.com/tinyhumansai/openhuman) for architectural inspiration around durable runs, MCP, memory, and privacy workflows. This is a reference-only acknowledgement and does not imply code integration or endorsement.
- The upstream EchoBot README also acknowledges [nanobot](https://github.com/HKUDS/nanobot), [CoPaw](https://github.com/agentscope-ai/CoPaw), and [AstrBot](https://github.com/AstrBotDevs/AstrBot); this fork preserves that provenance.

Use each third-party project's official documentation for its source, license, and service terms. This document does not change any third-party license.

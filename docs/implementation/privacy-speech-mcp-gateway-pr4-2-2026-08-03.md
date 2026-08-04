# Session Privacy Enforcement PR4.2

## 中文版

### 狀態與範圍

本文件記錄 PR4.2 的 runtime 強制邊界。PR4.1 建立持久化的 Session Privacy Mode；PR4.2 將同一份 policy 延伸到語音、排程、Gateway、Open WebUI 與 Admin MCP maintenance。

本階段不包含 OS keyring、複合 secret reference 或完整 trace sanitizer；這些仍屬 PR4.3。

### 核心規則

| 路徑 | 強制規則 |
|---|---|
| ASR / TTS / VAD | 每次請求綁定目前 Session policy；Privacy Mode 只接受明確標記的本地 provider，或可強制 private-network-only 的 provider；即時 ASR 每個 frame 檢查 policy revision 與 Session lifecycle generation，變更、刪除或同名重建時丟棄緩衝並要求重連 |
| 語音模型下載 | 預設不自動下載；Privacy Mode 下禁止下載；新下載使用 streaming SHA-256 驗證，失敗會刪除不完整檔案 |
| OpenAI-compatible speech | private 模式驗證 DNS、實際 TCP 位址及 redirect 同源；TTS voice list 限制 1 MiB 與 1000 筆 |
| Cron / heartbeat | 執行前解析 Session runtime；job snapshot 與目前 policy 取較嚴格者；解析失敗時視為 Private |
| Gateway outbound | 進 queue 前檢查並寫入 policy snapshot 與 Session lifecycle generation；平台 adapter `send()` 前重新解析；缺證明、解析錯誤、生命週期改變或變成 Private 時拒絕 |
| Shared Session routing | 外部 metadata 只有 `session_name` 不足以切入 shared runtime；必須由 server-authenticated route 加入 internal trusted marker |
| Open WebUI | Bridge chat 與 Stage 路徑使用 target user / Session policy；Privacy Mode 不能由 tool payload 或 prompt 關閉 |
| MCP Admin maintenance | discovery 與 live health 預設關閉；HTTP private/public scope 與 stdio maintenance 另行明確啟用；非法設定 fail closed |

### 資料流

```mermaid
flowchart LR
  Session["Selected Session"] --> Policy["Durable SessionExecutionPolicy"]
  Policy --> Speech["ASR / TTS / VAD request context"]
  Policy --> Schedule["Cron / heartbeat runtime"]
  Policy --> Bridge["Open WebUI bridge"]
  Policy --> Queue["Gateway queue policy snapshot"]
  Queue --> Guard["Dispatch-time policy recheck"]
  Guard --> Adapter["Telegram / Discord / QQ adapter"]

  Admin["Admin MCP maintenance request"] --> Maintenance["MCPMaintenancePolicy"]
  Maintenance --> Transport["Private HTTP / public HTTP / allowlisted stdio"]
```

### 語音資產設定

程式內建官方 artifact URL 與 SHA-256。若改用自建 mirror，必須同時設定 mirror URL 與該 artifact 的實際 digest。

```text
ECHOBOT_TTS_KOKORO_AUTO_DOWNLOAD=false
ECHOBOT_TTS_KOKORO_SHA256=a3f4c73d043860e3fd2e5b06f36795eb81de0fc8e8de6df703245edddd87dbad
ECHOBOT_ASR_SHERPA_AUTO_DOWNLOAD=false
ECHOBOT_ASR_SHERPA_MODEL_SHA256=7305f7905bfcf77fa0b39388a313f3da35c68d971661a65475b56fb2162c8e63
ECHOBOT_VAD_SILERO_AUTO_DOWNLOAD=false
ECHOBOT_VAD_SILERO_MODEL_SHA256=9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6
```

建議在 maintenance window 預載模型，再保持 `AUTO_DOWNLOAD=false`。已存在的舊模型檔不會因本階段自動重新下載；部署者仍應用來源清單或 image/volume 驗證管理既有資產。

### MCP maintenance 設定

```text
ECHOBOT_MCP_MAINTENANCE_ENABLED=false
ECHOBOT_MCP_MAINTENANCE_HTTP_SCOPE=private
ECHOBOT_MCP_MAINTENANCE_STDIO_ENABLED=false
```

- `ENABLED=false`：Admin discovery 與 live health 不建立連線。
- `HTTP_SCOPE=private`：只允許經 DNS 與實際 connect 驗證的 loopback/RFC1918/IPv6 ULA endpoint。
- `HTTP_SCOPE=public`：只允許 public endpoint，並拒絕解析到 private/link-local/metadata 位址。
- `STDIO_ENABLED=true` 仍必須同時通過 `ECHOBOT_MCP_STDIO_ALLOWED_COMMANDS` 絕對路徑 allowlist。
- 非法布林值或未知 scope 不會放寬權限。

### Gateway 外送保證與限制

1. 所有 production outbound 都由 `GatewayRuntime` 在獨立的 internal `delivery_policy` 欄位加上 Session、scope、policy snapshot 與 lifecycle generation；這些控制資料不混入 Telegram/Discord/QQ platform metadata。
2. `ChannelManager` 沒有 guard 時預設拒絕，不直接呼叫平台 adapter。
3. Dispatch guard 使用 queue snapshot 與目前 Session policy 中較嚴格者，並要求 Session lifecycle generation 完全相同；刪除後同名重建不會接收舊 queue 訊息。
4. 使用者 A 的 scoped outbound 只會解析使用者 A 的 runtime，不會改查 shared root 或使用者 B。
5. 平台網路請求一旦已開始就無法撤回；切換 Privacy Mode 會阻止尚未進入 adapter `send()` 的 queued message，但不宣稱可以取消已在傳輸中的請求。

### 驗證紀錄

本階段已執行：

- MCP、語音、排程、Gateway、Open WebUI 與 Session policy 聚焦回歸：`332 passed, 14 subtests passed`。
- Gateway/shared-scope 安全修正後 API 回歸：`205 passed`。
- 文件、部署與靜態契約：`55 passed, 5 subtests passed`。
- 完整 regression：`969 passed, 99 subtests passed, 2 warnings`。
- Public safety、documentation validation、Python compile 與 `git diff --check`：passed。
- 兩個 warning 是既有 Discord `audioop` 與 httpx2 raw-content upload 棄用警告。
- 限時唯讀 security diff review 未發現 P1/P2；主流程另修正 realtime ASR 與 Gateway queue 的 Session 刪除/同名重建生命週期問題，並重新執行完整回歸。

```shell
.venv/bin/python -m pytest -q \
  tests/test_gateway_privacy_egress.py \
  tests/test_mcp_api.py tests/test_mcp_client.py tests/test_mcp_manager_tools.py \
  tests/test_speech_assets.py tests/test_speech_policy_api.py \
  tests/test_speech_session_policy.py tests/test_scheduled_session_policy.py \
  tests/test_openwebui_policy.py
.venv/bin/python -m pytest
.venv/bin/python scripts/check_public_safety.py
.venv/bin/python scripts/validate_documentation.py --repo-docs docs --check
python -m compileall -q echobot tests
git diff --check
```

## English version

### Status And Scope

This document records the PR4.2 runtime enforcement boundary. PR4.1 introduced durable Session Privacy Mode. PR4.2 applies that same policy to speech, schedules, Gateway delivery, Open WebUI, and Admin MCP maintenance.

OS keyring integration, composite secret references, and the complete trace sanitizer remain PR4.3 work.

### Core Rules

| Path | Enforced rule |
|---|---|
| ASR / TTS / VAD | Every request binds the current Session policy. Privacy Mode accepts only explicitly marked local providers or providers that can enforce private-network-only transport. Realtime ASR checks both policy revision and Session lifecycle generation per frame, discarding buffered audio after a policy change, deletion, or same-name recreation |
| Speech model downloads | Automatic download is off by default and forbidden in Privacy Mode. New downloads use streaming SHA-256 verification and remove incomplete files on failure |
| OpenAI-compatible speech | Private mode verifies DNS, actual TCP addresses, and same-origin redirects. TTS voice discovery is bounded to 1 MiB and 1000 entries |
| Cron / heartbeat | Resolve the Session runtime before execution; use the stricter saved snapshot and current policy; resolution failure is Private |
| Gateway outbound | Check and stamp policy plus Session lifecycle generation before queueing, then resolve both immediately before adapter `send()`; missing proof, errors, lifecycle changes, or a new Private policy deny delivery |
| Shared Session routing | A caller-supplied `session_name` alone cannot select the shared runtime. Only a server-authenticated route can add the internal trusted marker |
| Open WebUI | Bridge chat and Stage paths use the target user and Session policy. Tool payloads and prompts cannot disable Privacy Mode |
| MCP Admin maintenance | Discovery and live health are disabled by default. Private/public HTTP scope and stdio maintenance require separate explicit enablement; invalid configuration fails closed |

### Data Flow

The diagram in the Chinese section is normative for both languages: one durable Session policy feeds speech, schedules, Open WebUI, and the two-stage Gateway delivery check. MCP maintenance uses a separate Admin-only transport policy.

### Speech Asset Configuration

The environment variables and official digests are listed in the Chinese section and in the maintained env templates. When using a private mirror, set both the mirror URL and its actual digest. Preload assets during a maintenance window and keep automatic download disabled. Existing legacy files are not automatically re-downloaded by this phase; deployment asset provenance remains an operator responsibility.

### MCP Maintenance Configuration

Use the three `ECHOBOT_MCP_MAINTENANCE_*` variables shown above. Disabled maintenance creates no discovery or live-health connection. Private HTTP scope accepts only verified loopback, RFC1918, or IPv6 ULA targets. Public scope rejects private, link-local, and metadata addresses. Stdio also requires the existing absolute executable allowlist. Invalid values never broaden access.

### Gateway Guarantees And Limit

1. Production outbound messages carry Session, scope, policy snapshot, and lifecycle generation in a separate internal `delivery_policy` field, not in platform metadata.
2. A `ChannelManager` without a guard denies delivery by default.
3. Dispatch uses the stricter queue snapshot and current Session policy, and requires the exact lifecycle generation so a recreated same-name Session cannot receive stale queued work.
4. User-scoped outbound resolves only that user's runtime.
5. A network request already started by an adapter cannot be recalled. Enabling Privacy Mode blocks queued work that has not entered adapter `send()`, but does not claim to cancel in-flight transport.

### Verification Record

The targeted PR4.2 regression passed `332 tests and 14 subtests`. The post-review Gateway/shared-scope API regression passed `205 tests`; documentation/deployment contracts passed `55 tests and 5 subtests`. The final lifecycle-hardening rerun passed `969 tests and 99 subtests` with `2 existing deprecation warnings`. Public safety, documentation validation, Python compile, and `git diff --check` passed. A time-boxed read-only security diff review reported no P1/P2 findings; main-flow review additionally fixed realtime-ASR and Gateway-queue deletion/recreation lifecycle gaps. The commands in the Chinese section are the canonical reproducible checks.

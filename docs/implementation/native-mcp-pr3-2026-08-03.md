# Native MCP Integration PR3 - 2026-08-03

## 中文版

### 目的與狀態

本階段在 EchoBot 既有 Python/FastAPI 架構內獨立加入原生 MCP client。實作使用官方 `mcp==2.0.0` SDK，不搬入 OpenHuman 的 GPL-3.0 程式碼、測試或資產。

目前已完成：

- owner-scoped MCP server profile 儲存。
- Streamable HTTP 與 stdio transport。
- tool discovery、health check、明確 allowlist。
- MCP tool 動態掛入 EchoBot Agent registry。
- 既有 Tool Policy、Operator/Admin RBAC、approval 與 durable resume 流程整合。
- secret 遮罩、SSRF/stdio 邊界、timeout、schema、arguments 與 output 限制。

目前沒有 MCP 管理頁面；PR3 先提供受保護的 Admin REST API。設定異動是後台永久設定，不是 Console 的 Session 暫時 override。

### 架構

```mermaid
flowchart LR
  Admin["Admin"] --> API["/api/mcp/servers"]
  API --> Manager["MCPRuntimeManager"]
  Manager --> Repo["Owner-scoped profile repository"]
  Manager --> Secrets["EnvironmentSecretStore"]
  Manager --> Client["Official MCP SDK v2 adapter"]
  Client --> HTTP["Streamable HTTP server"]
  Client --> Stdio["Allowlisted stdio server"]

  Session["Session Agent run"] --> Registry["Dynamic ToolRegistry"]
  Repo --> Registry
  Registry --> Policy["Tool Policy"]
  Policy --> Approval["Operator/Admin approval"]
  Approval --> Manager
  Manager --> Result["Bounded untrusted result"]
  Result --> Session
```

資料範圍：

```text
User runtime
  -> mcp/servers.json
      -> profile metadata
      -> discovered tool schemas
      -> explicit allowed tools
      -> secret_ref name only
```

Trusted-user 模式下，每個使用者 runtime 使用自己的儲存根目錄。API 不回傳 `secret_ref` 或 secret value，只回傳 `secret_configured` 與安全化的 health 狀態。

### API

所有端點都需要 Admin 權限。

| Method | Path | 用途 |
|---|---|---|
| `GET` | `/api/mcp/servers` | 列出目前 owner 的 profiles |
| `POST` | `/api/mcp/servers` | 建立停用狀態的 profile |
| `GET` | `/api/mcp/servers/{profile_id}` | 讀取單一 profile |
| `PATCH` | `/api/mcp/servers/{profile_id}` | 更新 profile、revision 或 tool allowlist |
| `DELETE` | `/api/mcp/servers/{profile_id}` | 刪除 profile |
| `POST` | `/api/mcp/servers/{profile_id}/discover` | 連線並刷新 tool discovery |
| `POST` | `/api/mcp/servers/{profile_id}/health` | 執行即時 health check |
| `GET` | `/api/mcp/servers/{profile_id}/health` | 讀取本 process 最近一次 health snapshot |

Profile mutation 使用 `expected_revision` 做 optimistic concurrency。revision 不符回 `409`；不存在回 `404`；不安全或非法 profile 回 `400/422`；連線與 discovery 失敗只回傳穩定錯誤代碼，不回顯 URL、command arguments、provider response 或 secret。

### Streamable HTTP 設定

1. 將 token 放在 runtime 環境，不放入 JSON 或 repo：

```shell
export ECHOBOT_MCP_REFERENCE_TOKEN='<secret>'
```

2. 建立預設停用的 profile：

```shell
curl -X POST \
  -H 'Content-Type: application/json' \
  -d '{
    "name":"Reference MCP",
    "transport":"streamable_http",
    "url":"https://mcp.example.invalid/mcp",
    "secret_ref":"ECHOBOT_MCP_REFERENCE_TOKEN"
  }' \
  'https://<echo-host>/api/mcp/servers'
```

3. 設定 `enabled=true` 後執行 discovery。檢查回傳的 `discovered_tools`，再用 `PATCH` 明確填入 `allowed_tools`。HTTP MCP tool 可分類為 `external` 或 `system`；系統會自動加入 `call_mcp` permission。

HTTP client 不跟隨 redirect、不讀 proxy environment，並在實際 TCP connect 時重新解析與檢查 IP。`ECHOBOT_WEB_PRIVATE_NETWORK_ENABLED=false` 時，非 global IP 一律拒絕。

### stdio 設定

stdio 預設沒有可執行程式。必須先在 runtime 環境列出已審核的絕對路徑：

```shell
ECHOBOT_MCP_STDIO_ALLOWED_COMMANDS=/absolute/path/to/approved-mcp-server
```

Profile 必須使用相同 executable 的絕對路徑。`cwd` 必須位於 EchoBot tool workspace 內；不經 shell 啟動；arguments 數量與長度有界，且拒絕將 token、password、authorization 或 secret 直接寫在 argument。子程序 stderr 不會轉送到 EchoBot log，避免環境 secret 被 server 回顯；診斷請使用 EchoBot 的穩定錯誤碼。stdio tool 一律使用 `system` risk，只能由 Admin 在 system-tools runtime gate 開啟時核准。若 stdio server 需要 secret，使用：

```json
{
  "secret_ref": "ECHOBOT_MCP_REFERENCE_TOKEN",
  "secret_env_name": "MCP_SERVER_TOKEN"
}
```

EchoBot 只把解析後的 value 以指定 env name 傳給該 child process。API 與 profile state 都不保存明文 value。

### 執行與核准流程

1. Profile 必須啟用、完成目前 endpoint identity 的 discovery，且 tool 必須在明確 allowlist。
2. Session 必須走 Agent route；`chat_only` 永遠不能呼叫工具。
3. 一般 user 不能執行工具；Operator 可處理 `external` MCP tool；`system` tool 只允許 Admin 且 runtime 明確允許 system tools。
4. 每次 MCP tool call 都進入現有 approval，核准綁定 owner、Session、run、step 與 arguments digest。
5. 執行前會重新讀取 profile，已停用、被移除或不再 allowlist 的 tool 立即拒絕。
6. Privacy Mode 會阻止所有 MCP connection，即使 profile 沒有另外宣告 network permission。
7. 回傳內容標記為 `source=mcp` 與 `untrusted=true`，不能改寫 policy、allowlist 或權限。

### 固定限制

| 邊界 | PR3 限制 |
|---|---:|
| Profiles / owner | 64 |
| Discovered tools / profile | 100 |
| Tool schema | 32 KiB、depth 16、nodes 2048、禁止 `$ref` |
| Tool call arguments | 64 KiB、depth 32、nodes 10000 |
| Tool output | profile 可設 1 KiB 至 256 KiB，預設 32 KiB |
| HTTP response / stdio JSON-RPC line | decode 前 1 MiB hard cap |
| Request timeout | 1 至 120 秒，預設 15 秒 |
| Profile state | 1 MiB、regular file、`0600`、atomic replace |

PR3 只接受 text 與 JSON structured output。image、audio、resource 或其他 content block 會 fail closed，避免未審核的資產下載與 context 擴張。HTTP body 由 bounded byte stream 在 SDK decode 前限制；stdio 由獨立 guard process 驗證每一行後才轉交 SDK。

### 故障排除

| 現象 / code | 檢查方式 |
|---|---|
| `secret_not_configured` | 確認 `secret_ref` 指向的環境變數存在於 EchoBot process，不是只存在目前 shell |
| `http_url_rejected` | 檢查 URL、credentials、DNS 結果與 private-network policy |
| `stdio_command_rejected` | 使用絕對 executable path，並加入 `ECHOBOT_MCP_STDIO_ALLOWED_COMMANDS` |
| `stdio_cwd_rejected` | 將 `cwd` 放在 tool workspace 內，避免 symlink/outside path |
| `discovery_invalid` | Server tool 名稱、JSON schema、重複名稱或 pagination response 不符合界線 |
| `tool_not_allowed` | 重新 discovery，確認 endpoint/secret 沒變更，再更新 allowlist |
| `request_timeout` | 檢查 server health；只在確認服務正常後調高 profile timeout |
| `output_too_large` | 降低 server output，或在風險評估後提高 profile limit |

Endpoint、transport、stdio path 或 secret identity 變更時，EchoBot 會清除舊 discovery 與 allowlist。這是預期的 fail-closed 行為，必須重新 discovery 與核准。

### 驗證

```shell
.venv/bin/python -m pytest tests/test_mcp_*.py tests/test_tool_policy.py -q
.venv/bin/python -m pytest
.venv/bin/python scripts/check_public_safety.py
.venv/bin/python scripts/validate_documentation.py --repo-docs docs --check
git diff --check
```

本階段驗證涵蓋 profile/RBAC/user scope、SSRF 與 stdio 邊界、secret redaction、discovery/allowlist、Privacy Mode、approval policy、runtime registry、timeout、schema/arguments/output limits、正式 `create_app()` 路由註冊與既有 regression。

2026-08-03 本地結果：

- MCP/Tool Policy 聚焦回歸：`82 passed, 15 subtests passed`。
- 完整 pytest：`878 passed, 2 warnings, 91 subtests passed`。
- hash-lock dry run：95 packages，無需變更。
- `pip-audit`：no known vulnerabilities found。
- public safety、documentation validation、Python compile 與 `git diff --check`：passed。
- warnings：Discord `audioop` 與 httpx2 raw-content upload 的既有棄用警告。

### 尚未完成

Admin discovery/live-health transport policy 已在 [Session Privacy Enforcement PR4.2](./privacy-speech-mcp-gateway-pr4-2-2026-08-03.md) 實作；本文件仍是 native MCP 執行契約的 PR3 紀錄。

- Admin MCP profile 管理 UI。
- OAuth/dynamic client registration；PR3 HTTP auth 只支援由 `secret_ref` 解析的 Bearer token。
- MCP resources、prompts、sampling、roots、image/audio content。
- 多 process 同時寫入相同 profile JSON；目前 production 仍建議單一 EchoBot worker，後續持久層再升級。
- PR4.3 OS keyring、secret reference 與 trace sanitizer。

## English version

### Purpose And Status

This phase independently adds a native MCP client to EchoBot's existing Python/FastAPI architecture. It uses the official `mcp==2.0.0` SDK and imports no GPL-3.0 source, tests, or assets from OpenHuman.

Completed in PR3:

- Owner-scoped MCP server profile persistence.
- Streamable HTTP and stdio transports.
- Tool discovery, health checks, and an explicit allowlist.
- Dynamic MCP tool registration in the EchoBot Agent registry.
- Integration with the existing Tool Policy, Operator/Admin RBAC, approval, and durable-resume flow.
- Secret redaction, SSRF/stdio controls, timeout, schema, argument, and output bounds.

There is no MCP administration page yet. PR3 exposes a protected Admin REST API first. These mutations are persistent Admin configuration, not Console Session overrides.

### Architecture

```mermaid
flowchart LR
  Admin["Admin"] --> API["/api/mcp/servers"]
  API --> Manager["MCPRuntimeManager"]
  Manager --> Repo["Owner-scoped profile repository"]
  Manager --> Secrets["EnvironmentSecretStore"]
  Manager --> Client["Official MCP SDK v2 adapter"]
  Client --> HTTP["Streamable HTTP server"]
  Client --> Stdio["Allowlisted stdio server"]

  Session["Session Agent run"] --> Registry["Dynamic ToolRegistry"]
  Repo --> Registry
  Registry --> Policy["Tool Policy"]
  Policy --> Approval["Operator/Admin approval"]
  Approval --> Manager
  Manager --> Result["Bounded untrusted result"]
  Result --> Session
```

In trusted-user mode, each user runtime has its own storage root. The API returns neither `secret_ref` nor secret values; it exposes only `secret_configured` and sanitized health state.

### API

Every endpoint requires the Admin role.

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/mcp/servers` | List profiles for the current owner |
| `POST` | `/api/mcp/servers` | Create a disabled profile |
| `GET` | `/api/mcp/servers/{profile_id}` | Read one profile |
| `PATCH` | `/api/mcp/servers/{profile_id}` | Update profile revision or tool allowlist |
| `DELETE` | `/api/mcp/servers/{profile_id}` | Delete a profile |
| `POST` | `/api/mcp/servers/{profile_id}/discover` | Connect and refresh tool discovery |
| `POST` | `/api/mcp/servers/{profile_id}/health` | Run an immediate health check |
| `GET` | `/api/mcp/servers/{profile_id}/health` | Read the latest in-process health snapshot |

Mutations support optimistic concurrency through `expected_revision`. A mismatch returns `409`; missing profiles return `404`; unsafe or invalid profiles return `400/422`. Connection and discovery failures expose only stable error codes, never URLs, command arguments, provider responses, or secrets.

### HTTP And stdio Configuration

For Streamable HTTP, place the token in the runtime environment and pass only its environment variable name as `secret_ref`. The client does not follow redirects or inherit proxy environment. It resolves and checks the destination again at the actual TCP connection. Non-global addresses are rejected while `ECHOBOT_WEB_PRIVATE_NETWORK_ENABLED=false`.

stdio starts with no permitted executable. Configure reviewed absolute paths only:

```shell
ECHOBOT_MCP_STDIO_ALLOWED_COMMANDS=/absolute/path/to/approved-mcp-server
```

The profile command must resolve to that executable. Its `cwd` must remain inside the EchoBot tool workspace, no shell is used, and inline credentials in arguments are rejected. Child stderr is not forwarded to EchoBot logs so a server cannot echo an environment secret into them; diagnose failures through EchoBot's stable error codes. stdio tools always require `system` risk, Admin approval, and the system-tools runtime gate. Use `secret_ref` plus `secret_env_name` to provide a secret to the child process without persisting its value.

### Runtime And Approval Rules

1. A profile must be enabled, discovered for its current endpoint identity, and the tool must be explicitly allowlisted.
2. The Session must use an Agent route; `chat_only` can never execute tools.
3. Regular users cannot execute tools. Operators can approve `external` MCP tools; `system` tools require Admin plus explicit system-tool runtime enablement.
4. Approval remains bound to owner, Session, run, step, and argument digest.
5. The profile is reloaded before every call, so disabling or removing an allowed tool takes effect immediately.
6. Privacy Mode blocks every MCP connection, even when no separate network permission was declared.
7. Results are marked `source=mcp` and `untrusted=true`; they cannot modify policy, allowlists, or roles.

### Fixed Limits

| Boundary | PR3 limit |
|---|---:|
| Profiles per owner | 64 |
| Discovered tools per profile | 100 |
| Tool schema | 32 KiB, depth 16, 2048 nodes, no `$ref` |
| Tool-call arguments | 64 KiB, depth 32, 10000 nodes |
| Tool output | 1 KiB to 256 KiB per profile; 32 KiB default |
| HTTP response / stdio JSON-RPC line | 1 MiB hard cap before decode |
| Request timeout | 1 to 120 seconds; 15 seconds default |
| Profile state | 1 MiB, regular file, `0600`, atomic replace |

PR3 accepts text and JSON structured output only. Image, audio, resource, or other content blocks fail closed. HTTP uses a bounded byte stream before SDK decoding, and stdio uses an isolated guard process that validates each line before forwarding it to the SDK.

Changing the endpoint, transport, stdio path, or secret identity clears previous discovery and the allowlist. Rediscovery and explicit approval are required by design.

### Verification

```shell
.venv/bin/python -m pytest tests/test_mcp_*.py tests/test_tool_policy.py -q
.venv/bin/python -m pytest
.venv/bin/python scripts/check_public_safety.py
.venv/bin/python scripts/validate_documentation.py --repo-docs docs --check
git diff --check
```

Coverage includes profile/RBAC/owner scope, SSRF and stdio boundaries, secret redaction, discovery/allowlisting, Privacy Mode, approval policy, runtime registration, timeout, schema/argument/output bounds, formal `create_app()` route registration, and existing regression.

Local results on 2026-08-03:

- Focused MCP/Tool Policy regression: `82 passed, 15 subtests passed`.
- Full pytest: `878 passed, 2 warnings, 91 subtests passed`.
- Hash-lock dry run: 95 packages with no changes required.
- `pip-audit`: no known vulnerabilities found.
- Public safety, documentation validation, Python compile, and `git diff --check`: passed.
- Warnings: existing Discord `audioop` and httpx2 raw-content upload deprecations.

### Not Yet Implemented

The Admin discovery/live-health transport policy is implemented in [Session Privacy Enforcement PR4.2](./privacy-speech-mcp-gateway-pr4-2-2026-08-03.md). This document remains the PR3 native MCP execution contract.

- Admin MCP profile management UI.
- OAuth or dynamic client registration; PR3 HTTP auth supports Bearer tokens resolved through `secret_ref` only.
- MCP resources, prompts, sampling, roots, or image/audio content.
- Multi-process writes to one profile JSON file; production remains single-worker until the persistence layer is upgraded.
- PR4.3 OS keyring, secret references, and trace sanitization.

References: [official MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk), [MCP package](https://pypi.org/project/mcp/).

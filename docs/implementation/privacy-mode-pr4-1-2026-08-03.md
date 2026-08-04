# Session Privacy Mode PR4.1

## 中文版

### 狀態與邊界

本文件記錄 PR4.1 已實作的 Session Privacy Mode 核心。它只涵蓋 Session 對話 LLM、Agent tool context、持久 job、重試、等待使用者續答與工具核准續跑。

下列項目不屬於 PR4.1 完成範圍：

- PR4.2：ASR/TTS、排程、Gateway outbound、MCP maintenance 與 Open WebUI 強制邊界已另記錄於 [Session Privacy Enforcement PR4.2](./privacy-speech-mcp-gateway-pr4-2-2026-08-03.md)。
- PR4.3：OS keyring、secret reference 遷移與 trace sanitizer。

### 使用方式

1. 在 `/console` 選取 Session。
2. 展開「進階現場覆寫」。
3. 開啟「隱私模式（僅地端）」。
4. 按「套用到前台」。

Privacy Mode 會另存於 user/session scoped security policy，重新啟動後仍維持；模型、角色、語音、Live2D 與舞台等其他 Console 覆寫仍只存在目前 process。兩者都不會修改 `/admin/models` 或其他 Admin catalog。

Trusted-user runtime 的 policy 檔位於 `.echobot/users/<user-storage-key>/session_runtime/policies.json`；本機單使用者 runtime 使用 `.echobot/session_runtime/policies.json`。檔案權限為 `0600`，只含 Session 名稱與布林 policy snapshot，不含 prompt 或 secret。

### 執行規則

| 路徑 | 規則 |
|---|---|
| Decision / Roleplay / Agent LLM | 必須使用可強制 private-network-only 的 provider；否則拒絕執行 |
| HTTP redirect / DNS / TCP connect | 每一個實際解析位址都必須是 loopback、RFC1918 IPv4 或 IPv6 ULA；metadata、link-local 與混合 public/private DNS 會在建 socket 前拒絕 |
| Agent tools | `ToolExecutionContext.privacy_mode=true`；network 與 MCP 權限由 ToolPolicy 阻擋 |
| 新 Agent job | 寫入 versioned policy snapshot |
| Retry | 使用目前 Session policy 與原 job snapshot 中較嚴格者 |
| Waiting for input | 續答沿用等待中 job 與目前 Session policy 中較嚴格者 |
| Approval resume | provider 與 tool context 都沿用目前 policy 與原 job snapshot 中較嚴格者 |
| Session rename | policy 隨 Session 名稱移動；policy 寫入失敗時回滾 Session rename |
| Session delete | 成功刪除後清除 policy，日後建立同名 Session 不會繼承舊設定 |
| 舊 job 缺 snapshot | fail-closed，視為 Privacy Mode 開啟 |

### 資料流

```mermaid
flowchart LR
  C["Console Session override"] --> P["SessionExecutionPolicy"]
  P --> R["ConversationTurnRuntime"]
  R --> D["Decision provider"]
  R --> L["Roleplay provider"]
  R --> A["Agent provider"]
  P --> J["Versioned job policy snapshot"]
  J --> X["Retry / input continuation / approval resume"]
  R --> T["ToolExecutionContext"]
  D --> N["Private-only HTTP guard"]
  L --> N
  A --> N
  T --> G["ToolPolicy network and MCP block"]
```

### 安全性質

- Prompt、模型輸出與 tool arguments 不能關閉 Privacy Mode。
- Console 操作員可調整目前 Session 的暫時 policy，但不能藉此寫入 Admin catalog。
- Durable continuation 不允許把 private job 降級成 public job。
- Policy snapshot 不包含 API key、token 或其他 secret。
- Job API 不回傳 internal policy snapshot。

### 驗證命令

```shell
.venv/bin/python -m pytest \
  tests/test_session_policy.py \
  tests/test_private_provider_policy.py \
  tests/test_session_turn_runtime_policy.py \
  tests/test_session_policy_durability.py \
  tests/test_session_policy_api.py \
  tests/test_tool_policy.py \
  tests/test_coordinator.py \
  tests/test_approval_resume.py \
  tests/test_approval_resume_hardening.py \
  tests/test_web_static.py -q
node --check echobot/app/web/app.js
node --check echobot/app/web/bootstrap/wire-events.js
python -m compileall -q echobot tests
python -m pytest
```

## English version

### Status And Boundary

This document records the implemented PR4.1 Session Privacy Mode core. It covers Session conversation LLMs, Agent tool context, durable jobs, retries, user-input continuation, and tool-approval resume.

The following work is outside PR4.1:

- PR4.2 speech, schedule, Gateway, MCP-maintenance, and Open WebUI enforcement is recorded separately in [Session Privacy Enforcement PR4.2](./privacy-speech-mcp-gateway-pr4-2-2026-08-03.md).
- PR4.3: OS keyring, secret-reference migration, and trace sanitization.

### Usage

1. Select a Session in `/console`.
2. Open **Advanced live overrides**.
3. Enable **Privacy mode (local-only)**.
4. Select **Apply to Stage**.

Privacy Mode is stored separately as a user/session-scoped security policy and survives process restarts. Other Console model, Character, Voice, Live2D, and Stage overrides remain process-only. Neither path modifies `/admin/models` or another Admin catalog.

The trusted-user policy file is `.echobot/users/<user-storage-key>/session_runtime/policies.json`; the local single-user runtime uses `.echobot/session_runtime/policies.json`. The file mode is `0600` and it contains only Session names and boolean policy snapshots, never prompts or secrets.

### Enforcement Rules

| Path | Rule |
|---|---|
| Decision / Roleplay / Agent LLM | The provider must support enforced private-network-only transport, otherwise execution is rejected |
| HTTP redirect / DNS / TCP connect | Every resolved address must be loopback, RFC1918 IPv4, or IPv6 ULA; metadata, link-local, and mixed public/private DNS targets are rejected before socket creation |
| Agent tools | `ToolExecutionContext.privacy_mode=true`; ToolPolicy blocks network and MCP permissions |
| New Agent job | Stores a versioned policy snapshot |
| Retry | Uses the stricter of the current Session policy and saved job snapshot |
| Waiting for input | Continuation uses the stricter waiting-job and current Session policy |
| Approval resume | Provider and tool context use the stricter current policy and saved job snapshot |
| Session rename | Policy follows the Session name; a policy-write failure rolls back the Session rename |
| Session delete | Successful deletion removes the policy, so a later same-name Session does not inherit it |
| Legacy job without snapshot | Fails closed and is treated as Privacy Mode enabled |

### Data Flow

```mermaid
flowchart LR
  C["Console Session override"] --> P["SessionExecutionPolicy"]
  P --> R["ConversationTurnRuntime"]
  R --> D["Decision provider"]
  R --> L["Roleplay provider"]
  R --> A["Agent provider"]
  P --> J["Versioned job policy snapshot"]
  J --> X["Retry / input continuation / approval resume"]
  R --> T["ToolExecutionContext"]
  D --> N["Private-only HTTP guard"]
  L --> N
  A --> N
  T --> G["ToolPolicy network and MCP block"]
```

### Security Properties

- Prompts, model output, and tool arguments cannot disable Privacy Mode.
- A Console operator may change the selected Session's temporary policy but cannot write the Admin catalog through this control.
- Durable continuation cannot downgrade a private job to a public job.
- Policy snapshots contain no API keys, tokens, or other secrets.
- Job APIs do not expose the internal policy snapshot.

### Verification Commands

```shell
.venv/bin/python -m pytest \
  tests/test_session_policy.py \
  tests/test_private_provider_policy.py \
  tests/test_session_turn_runtime_policy.py \
  tests/test_session_policy_durability.py \
  tests/test_session_policy_api.py \
  tests/test_tool_policy.py \
  tests/test_coordinator.py \
  tests/test_approval_resume.py \
  tests/test_approval_resume_hardening.py \
  tests/test_web_static.py -q
node --check echobot/app/web/app.js
node --check echobot/app/web/bootstrap/wire-events.js
python -m compileall -q echobot tests
python -m pytest
```

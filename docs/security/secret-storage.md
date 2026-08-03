# EchoBot Secret Storage

## 中文版

### 能力矩陣

| 類型 | 目前來源 | 明文是否回傳 API | 寫入方式 | 現況 |
|---|---|---:|---|---|
| Open WebUI bridge token | `ECHOBOT_OPENWEBUI_BRIDGE_TOKEN` 或同名 `_FILE` | 否 | deployment environment / mounted file | `Done`；兩個來源同時存在會 fail closed |
| Telegram bot token | `.echobot/channel_secrets.json` | 否 | 原子 replace、mode `0600` | `Done (local store)`；尚未遷移到 shared contract |
| Discord bot/webhook credentials | `.echobot/channel_secrets.json` | 否 | 原子 replace、mode `0600` | `Done (local store)`；尚未遷移到 shared contract |
| QQ client secret | `.echobot/channel_secrets.json` | 否 | 原子 replace、mode `0600` | `Done (local store)`；尚未遷移到 shared contract |
| LLM / Voice profile API key | per-user `*_secrets.json` | 否 | local restricted file | `Partial`；尚未全部改用共用 SecretStore adapter |
| MCP `secret_ref` | legacy `ENV_NAME`, `env:ENV_NAME`, `keyring:account` | 否；不回傳 raw reference | environment store / OS keyring | `Done`；`file:` rejected |
| External Vault/KMS | 尚未選定 | 不適用 | 尚未實作 | `Planned` |

### Channel credential 相容路徑

既有 `channels.json` / `channel_secrets.json` 行為仍是相容路徑；本 PR4.3 文件不宣稱 channel secrets 已遷移到 MCP `secret_ref` contract。舊版 inline secret、原子 `0600` snapshot 與衝突時 fail closed 的規則，仍以目前 channel 實作與其驗證為準。

### MCP secret references

- `ENV_NAME`、`env:ENV_NAME` 與 `keyring:account` 可用於 MCP profile 的 `secret_ref`。
- `file:` reference 會被拒絕；`_FILE` 仍由 environment store 處理。
- macOS 在 OS keyring 可用時使用 OS Keychain。`ECHOBOT_KEYRING_SERVICE` 變更 service name，owner user id namespace account。
- Container 應使用 environment 或 mounted `_FILE`，不要依賴 host keychain。
- 公開 API 不回傳 raw `secret_ref`、value、service 或 account。
- `keyring:` backend 不可用或查詢失敗時會 fail closed，不會自動退回同名環境變數。

### Trace 與錯誤

Agent trace、durable run checkpoint/result/error、CLI tool trace 與 provider streaming error 都會在 persistence/輸出邊界去敏感。舊 trace 在讀取時也會再過濾一次。這不是聊天內容的全面刪除器：正常對話保持原樣，只有 secret-bearing key、raw reference（API-visible trace）或可辨識 credential pattern 會被遮蔽。

### 操作規則

- 不提交 `.env`、`.echobot/`、`channel_secrets.json`、bot token、API key 或 bridge token。
- Container secret 優先使用 mounted file 與 `_FILE` 變數；不要把值寫進 image layer 或 Compose YAML。
- API/UI 只顯示 `*_configured`、來源類型或版本等非敏感 metadata。
- Character package 與 PostgreSQL migration seed 不包含 secret value。
- Secret 被貼到聊天、log、issue 或 Git history 時，刪檔不等於撤銷；必須向 provider 旋轉/重發。

### 尚未完成

- 尚未選定 production Vault/KMS provider。
- 尚未實作 provider-neutral rotation/revocation workflow。
- Channel secrets 與 LLM/Voice profile secrets 尚待遷移到同一個 SecretStore contract；本文件不宣稱已完成。
- 尚未完成 backup/restore 時 secret reference 與 provider version 的一致性驗收。

## English version

### Capability Matrix

| Secret type | Current source | Returned by API | Write path | Status |
|---|---|---:|---|---|
| Open WebUI bridge token | `ECHOBOT_OPENWEBUI_BRIDGE_TOKEN` or matching `_FILE` | No | deployment environment / mounted file | `Done`; dual sources fail closed |
| Telegram bot token | `.echobot/channel_secrets.json` | No | atomic replace, mode `0600` | `Done (local store)`; not migrated to the shared contract |
| Discord bot/webhook credentials | `.echobot/channel_secrets.json` | No | atomic replace, mode `0600` | `Done (local store)`; not migrated to the shared contract |
| QQ client secret | `.echobot/channel_secrets.json` | No | atomic replace, mode `0600` | `Done (local store)`; not migrated to the shared contract |
| LLM / Voice profile API key | per-user `*_secrets.json` | No | restricted local file | `Partial`; not all paths use the shared SecretStore adapter |
| MCP `secret_ref` | legacy `ENV_NAME`, `env:ENV_NAME`, `keyring:account` | No; raw reference is not returned | environment store / OS keyring | `Done`; `file:` rejected |
| External Vault/KMS | not selected | Not applicable | not implemented | `Planned` |

### Channel Credential Compatibility Path

The existing `channels.json` / `channel_secrets.json` behavior remains a compatibility path; this PR4.3 document does not claim that channel secrets migrated to the MCP `secret_ref` contract. Legacy inline-secret handling, atomic `0600` snapshots, and conflict fail-closed behavior remain governed by the current channel implementation and its tests.

### MCP Secret References

- MCP profiles accept `ENV_NAME`, `env:ENV_NAME`, and `keyring:account` in `secret_ref`.
- `file:` references are rejected; `_FILE` remains an environment-store convention.
- macOS uses the OS Keychain when the OS keyring is available. `ECHOBOT_KEYRING_SERVICE` changes the service name, and the owner user id namespaces the account.
- Containers should use environment variables or mounted `_FILE` secrets rather than the host keychain.
- Public APIs do not return raw `secret_ref`, value, service, or account.
- An unavailable or failing `keyring:` backend fails closed and never falls back to an environment variable with the same name.

### Traces And Errors

Agent traces, durable-run checkpoints/results/errors, CLI tool traces, and provider streaming errors are sanitized at persistence or output boundaries. Legacy traces are filtered again when read. This is not a blanket conversation scrubber: normal prose remains intact, while secret-bearing keys, raw references in API-visible traces, and recognized credential patterns are redacted.

### Operating Rules

- Never commit `.env`, `.echobot/`, `channel_secrets.json`, bot tokens, API keys, or bridge tokens.
- Prefer mounted files plus `_FILE` variables for container secrets; never bake values into image layers or Compose YAML.
- APIs and UI expose configured state and non-sensitive metadata only.
- Character packages and PostgreSQL migration seeds never contain secret values.
- A value exposed to chat, logs, issues, or Git history must be rotated at the provider; deleting a file does not revoke it.

### Remaining Work

Select a production Vault/KMS provider, implement provider-neutral rotation/revocation, migrate channel and LLM/Voice profile secrets behind the shared contract, and prove backup/restore parity for secret references and provider versions.

# Secret References PR4.3

## 中文版

### 已實作範圍

MCP profile 的 `secret_ref` 現在支援下列格式：

| 格式 | 解析結果 |
|---|---|
| `ENV_NAME` | 相容格式，視為 `env:ENV_NAME` |
| `env:ENV_NAME` | 從環境變數 store 讀取 |
| `keyring:account` | 從 OS keyring 讀取指定 account |

`file:` reference 不是支援格式，會被拒絕。`_FILE` 仍由 environment store 依既有環境變數約定處理；它不是 MCP `secret_ref` 的另一種 scheme。

在 macOS 上，OS keyring 可用時使用系統 OS Keychain。`ECHOBOT_KEYRING_SERVICE` 可變更 keyring service name；owner user id 會作為 account namespace 的一部分，避免不同 owner 共用同一個 account。Container 不應依賴 host keychain，應使用環境變數或 `_FILE` mounted secret。

公開 API 不回傳 raw `secret_ref`、secret `value`、keyring `service` 或 `account`；只可回傳設定狀態等非敏感 metadata。

### Trace 與錯誤去敏感

- Agent trace 在寫入 JSONL 前去敏感，讀取舊 trace 時再做一次防禦性去敏感。
- Durable run 的 checkpoint、step result 與 error 在 SQLite 寫入前去敏感。
- CLI tool trace 與 OpenAI-compatible streaming error 會移除已知 credential pattern 並限制長度。
- 一般對話文字不會因為出現 `secret`、`token budget` 或 `password prompt` 等普通詞彙而被刪除；只有 secret-bearing key 或可辨識 credential pattern 會被遮蔽。
- 可由 API 讀取的 trace 不保留 `*_ref`；一般非 API persistence metadata 可依契約保留 configured/digest/reference 狀態。

驗證：

```text
.venv/bin/python -m pytest -q tests/test_sensitive_sanitizer.py tests/test_agent_traces.py tests/test_chat_agent.py tests/test_durable_run_hardening.py
# 39 passed, 10 subtests passed

.venv/bin/python -m pytest -q tests/test_secret_references.py tests/test_mcp_models.py tests/test_mcp_client.py tests/test_mcp_api.py tests/test_mcp_runtime_wiring.py
# 55 passed, 35 subtests passed

.venv/bin/python -m pytest -q
# 999 passed, 127 subtests passed
```

### 邊界與剩餘工作

- 這次變更完成 MCP secret reference 解析、environment/OS keyring adapter wiring，以及 trace/durable/CLI/provider error 去敏感。
- Channel file-store 的既有保護仍有效，但尚未宣稱已遷移到 shared SecretStore contract。
- LLM/Voice profile secrets 尚未宣稱已遷移到此 contract。
- production Vault/KMS provider、rotation/revocation 與 backup/restore parity 仍待後續工作。

## English version

### Implemented Scope

MCP profile `secret_ref` accepts these forms:

| Form | Resolution |
|---|---|
| `ENV_NAME` | Compatibility form, treated as `env:ENV_NAME` |
| `env:ENV_NAME` | Reads from the environment store |
| `keyring:account` | Reads the named account from the OS keyring |

`file:` references are rejected. `_FILE` remains supported by the environment store through the existing environment-variable convention; it is not another MCP `secret_ref` scheme.

On macOS, the active OS Keychain is used when the OS keyring is available. `ECHOBOT_KEYRING_SERVICE` changes the keyring service name. The owner user id forms part of the account namespace so different owners do not share the same account. Containers should not depend on the host keychain; use environment variables or mounted `_FILE` secrets instead.

Public APIs do not return the raw `secret_ref`, secret `value`, keyring `service`, or `account`; they may return non-sensitive metadata such as configured state.

### Trace And Error Sanitization

- Agent traces are sanitized before JSONL writes and defensively sanitized again when legacy traces are read.
- Durable-run checkpoints, step results, and errors are sanitized before SQLite persistence.
- CLI tool traces and OpenAI-compatible streaming errors remove recognized credential patterns and enforce bounds.
- Ordinary prose is preserved when it merely mentions words such as `secret`, `token budget`, or `password prompt`; redaction applies to secret-bearing keys and recognized credential patterns.
- API-visible traces do not preserve `*_ref`; non-API persistence metadata may preserve configured, digest, and reference state according to its contract.

Verification:

```text
.venv/bin/python -m pytest -q tests/test_sensitive_sanitizer.py tests/test_agent_traces.py tests/test_chat_agent.py tests/test_durable_run_hardening.py
# 39 passed, 10 subtests passed

.venv/bin/python -m pytest -q tests/test_secret_references.py tests/test_mcp_models.py tests/test_mcp_client.py tests/test_mcp_api.py tests/test_mcp_runtime_wiring.py
# 55 passed, 35 subtests passed

.venv/bin/python -m pytest -q
# 999 passed, 127 subtests passed
```

### Boundaries And Remaining Work

- This change implements MCP secret-reference parsing, environment/OS-keyring adapter wiring, and trace/durable/CLI/provider-error sanitization.
- Existing channel file-store protections remain active, but channel secrets are not claimed as migrated to the shared SecretStore contract.
- LLM/Voice profile secrets are not claimed as migrated to this contract.
- A production Vault/KMS provider, rotation/revocation, and backup/restore parity remain future work.

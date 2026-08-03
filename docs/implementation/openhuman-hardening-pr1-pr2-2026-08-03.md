# OpenHuman-Inspired Hardening PR1/PR2 Record - 2026-08-03

## 中文版

### 紀錄範圍

本文件是日期型工程紀錄，記錄 EchoBot 依既有 Python/FastAPI 架構獨立完成的 Tool Policy 與 Durable Run 基礎。OpenHuman 仍只作概念參考；本次沒有搬入 GPL-3.0 程式碼、測試或資產。

### 已完成

| 階段 | 交付內容 | 狀態 |
|---|---|---|
| PR1 | Tool descriptor、risk/permission policy、execution context、一次性 approval scope、arguments SHA-256 | 已完成 |
| PR2-A | SQLite durable run、owner scope、step envelope digest、revision、lease/heartbeat、checkpoint、idempotency、retention | 已完成 |
| PR2-B | 外部副作用 dispatch intent、crash 後 `unconfirmed`、人工 reconcile result/retry | 已完成 |
| PR2-C | Conversation job 的 `waiting_for_approval` 與 `pending_approval` 狀態傳遞 | 已完成 |
| PR2-D | 正式 approve/reject/resume HTTP API 與 Agent tool-call 原地恢復 | 尚未接線 |

### 模組邊界

```mermaid
flowchart LR
  Policy["Tool Policy"] --> Approval["Approval Store"]
  Job["Conversation Job"] --> Run["Durable Run Engine"]
  Run --> Store["Durable Run Store"]
  Store --> SQLite[("SQLite WAL")]
  Run --> Executor["Step Executor"]
  Executor --> Policy
  Run --> Reconcile["Explicit Reconciliation"]
  Job --> API["Chat Job API"]
```

| 模組 | 責任 |
|---|---|
| `durable_run_models.py` | Immutable step envelope、digest、size/secret validation、domain models |
| `durable_run_sqlite.py` | SQLite transaction、WAL/FULL sync、schema gate、0600 permissions |
| `durable_run_operations.py` | Owner-scoped run query、lease、recovery、retention、reconciliation |
| `durable_run_step_operations.py` | Step transition、checkpoint、dispatch/result persistence |
| `durable_run_store.py` | Async facade；所有 blocking SQLite work 送入 thread |
| `durable_run_engine.py` | Claim、heartbeat、execute、resume、idempotency、unconfirmed guard |
| `jobs.py` / `coordinator.py` | 將 approval wait 與 user-input wait 分開保存與回報 |
| `schemas.py` / `routers/chat.py` | 只公開 `approval_id` 與 `tool_name`，不回傳任意 approval metadata |

### 固定安全與正確性條件

1. 所有 public durable-run read/mutation 都必須提供 `owner_user_id`。
2. 每個 step envelope digest 涵蓋 step id、kind、payload、idempotency key、approval id、approval requirement 與 side-effect flag。
3. 未知 step kind 預設視為 side effect；中斷後不得自動重送。
4. side effect 在執行前先持久化 `in_flight`；結果不明時改為 `unconfirmed`，只能明確 reconcile。
5. lease 過期即失效；相同 token 也不能在過期後直接續租或重播。
6. metadata/payload 拒絕 raw prompt、API key、token、authorization、password、secret 與 cookie 類欄位，只允許 digest/ref/configured 狀態。
7. `waiting_for_input` 與 `waiting_for_approval` 互斥，兩者都不是 terminal state，`finished_at` 保持空值。
8. Chat job API 的 approval descriptor 使用 allowlist schema；額外欄位會被忽略，不會被序列化到 response。

### 驗證證據

```shell
.venv/bin/python -m pytest
.venv/bin/python scripts/check_public_safety.py
.venv/bin/python scripts/validate_documentation.py --repo-docs docs --check
git diff --check
```

2026-08-03 本地結果：

- pytest：`763 passed, 3 warnings`。
- warnings：Discord `audioop`、Starlette TestClient/httpx、httpx raw content upload 的既有棄用警告。
- public safety：passed。
- documentation：`markdown_files=25`，local links、index、owner checks 全部通過（加入本文件後重新驗證）。
- diff check：passed。

### 尚未完成邊界

- `ApprovalRequestStore` 目前仍是既有 JSON persistence；正式 runtime 接線前要改成 transactional store。
- ToolPolicy 尚未在所有 production runtime factory 預設啟用，避免 approval/resume API 未完成時造成無法恢復的半接線狀態。
- 尚未提供 operator approve/reject、run list/detail/resume/reconcile API。
- 尚未把原始 tool call 以相同 arguments digest 原地恢復；不得以重新詢問模型取代 resume。
- MCP、Privacy Mode/Keyring、Memory v2、Model Router/Journal 與 Admin/Console 管理介面仍屬後續階段。

## English version

### Scope

This dated engineering record covers the Tool Policy and Durable Run foundation independently implemented in EchoBot's existing Python/FastAPI architecture. OpenHuman remains a concept-only reference; no GPL-3.0 source, tests, or assets were imported.

### Completed Work

| Phase | Deliverable | Status |
|---|---|---|
| PR1 | Tool descriptors, risk/permission policy, execution context, one-shot approval scope, argument SHA-256 | Completed |
| PR2-A | SQLite durable runs, owner scope, step envelope digests, revisions, leases/heartbeats, checkpoints, idempotency, retention | Completed |
| PR2-B | Side-effect dispatch intent, crash-to-`unconfirmed`, explicit result/retry reconciliation | Completed |
| PR2-C | Conversation job `waiting_for_approval` and `pending_approval` propagation | Completed |
| PR2-D | Production approve/reject/resume HTTP APIs and in-place Agent tool-call resume | Not wired yet |

### Module Boundaries

```mermaid
flowchart LR
  Policy["Tool Policy"] --> Approval["Approval Store"]
  Job["Conversation Job"] --> Run["Durable Run Engine"]
  Run --> Store["Durable Run Store"]
  Store --> SQLite[("SQLite WAL")]
  Run --> Executor["Step Executor"]
  Executor --> Policy
  Run --> Reconcile["Explicit Reconciliation"]
  Job --> API["Chat Job API"]
```

| Module | Responsibility |
|---|---|
| `durable_run_models.py` | Immutable step envelope, digest, size/secret validation, and domain models |
| `durable_run_sqlite.py` | SQLite transactions, WAL/FULL sync, schema gate, and 0600 permissions |
| `durable_run_operations.py` | Owner-scoped queries, leases, recovery, retention, and reconciliation |
| `durable_run_step_operations.py` | Step transitions, checkpoints, and dispatch/result persistence |
| `durable_run_store.py` | Async facade that moves blocking SQLite work to a worker thread |
| `durable_run_engine.py` | Claim, heartbeat, execute, resume, idempotency, and unconfirmed guards |
| `jobs.py` / `coordinator.py` | Persist and report approval waits separately from user-input waits |
| `schemas.py` / `routers/chat.py` | Expose only `approval_id` and `tool_name`, never arbitrary approval metadata |

### Fixed Security And Correctness Invariants

1. Every public durable-run read or mutation requires `owner_user_id`.
2. The step envelope digest covers the step id, kind, payload, idempotency key, approval id, approval requirement, and side-effect flag.
3. Unknown step kinds default to side effects and are never automatically replayed after interruption.
4. Side effects persist `in_flight` before execution. Unknown outcomes become `unconfirmed` and require explicit reconciliation.
5. An expired lease is invalid; even the same token cannot renew or replay it after expiry.
6. Metadata and payload reject raw prompts, API keys, tokens, authorization, passwords, secrets, and cookies. Only digest/ref/configured state is allowed.
7. `waiting_for_input` and `waiting_for_approval` are mutually exclusive, non-terminal states with an empty `finished_at`.
8. The chat-job approval descriptor uses an allowlist schema; extra fields are ignored and never serialized into the response.

### Verification Evidence

```shell
.venv/bin/python -m pytest
.venv/bin/python scripts/check_public_safety.py
.venv/bin/python scripts/validate_documentation.py --repo-docs docs --check
git diff --check
```

Local results on 2026-08-03:

- pytest: `763 passed, 3 warnings`.
- Warnings: existing deprecations from Discord `audioop`, Starlette TestClient/httpx, and httpx raw content upload.
- Public safety: passed.
- Documentation: `markdown_files=25`; local links, index coverage, and owner checks passed after adding this record.
- Diff check: passed.

### Remaining Boundary

- `ApprovalRequestStore` still uses its existing JSON persistence and must become transactional before production runtime wiring.
- ToolPolicy is not yet enabled by default in every production runtime factory, avoiding a half-wired state before approval/resume APIs exist.
- Operator approve/reject and run list/detail/resume/reconcile APIs are not implemented yet.
- The original tool call is not yet resumed in place with the same arguments digest; asking the model again is not an acceptable substitute.
- MCP, Privacy Mode/Keyring, Memory v2, Model Router/Journal, and Admin/Console management surfaces remain later phases.

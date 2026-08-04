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
| PR2-D | Transactional approval store、approve/reject/resume/reconcile API、Agent tool-call 原地恢復與 restart-safe continuation | 已完成 |

### 模組邊界

```mermaid
flowchart LR
  Policy["Tool Policy"] --> Approval["Approval Store (SQLite WAL)"]
  Job["Conversation Job"] --> Run["Durable Run Engine"]
  Run --> Store["Durable Run Store"]
  Store --> SQLite[("SQLite WAL")]
  Run --> Executor["Step Executor"]
  Executor --> Policy
  Run --> Reconcile["Explicit Reconciliation"]
  Approval --> Resume["Approval Resume Service"]
  Resume --> Executor
  Resume --> Continue["Agent Continuation Run"]
  Job --> API["Chat Job / Approval API"]
```

| 模組 | 責任 |
|---|---|
| `durable_run_models.py` | Immutable step envelope、digest、size/secret validation、domain models |
| `durable_run_sqlite.py` | SQLite transaction、WAL/FULL sync、schema gate、0600 permissions |
| `durable_run_operations.py` | Owner-scoped run query、lease、recovery、retention、reconciliation |
| `durable_run_step_operations.py` | Step transition、checkpoint、dispatch/result persistence |
| `durable_run_store.py` | Async facade；所有 blocking SQLite work 送入 thread |
| `durable_run_engine.py` | Claim、heartbeat、execute、resume、idempotency、unconfirmed guard |
| `tools/approvals.py` | Owner-scoped transactional approval、TTL、actor role、one-shot consume、0600 SQLite/WAL files |
| `approval_resume.py` | 核對原始 tool call 與 digest、執行 durable side effect、處理明確人工對帳、恢復後續模型 continuation |
| `session_runner.py` | 從 session history 找回原始 tool call、依序處理 sibling calls、寫入並驗證不重播工具的人工對帳 receipt |
| `jobs.py` / `coordinator.py` | 將 approval wait 與 user-input wait 分開保存與回報 |
| `schemas.py` / `routers/tool_approvals.py` | Operator/admin list、approve、reject、resume、tool-result reconciliation 與 continuation retry API；response 只使用 allowlist schema |

### 固定安全與正確性條件

1. 所有 public durable-run read/mutation 都必須提供 `owner_user_id`。
2. 每個 step envelope digest 涵蓋 step id、kind、payload、idempotency key、approval id、approval requirement 與 side-effect flag。
3. 未知 step kind 預設視為 side effect；中斷後不得自動重送。
4. side effect 在執行前先持久化 `in_flight`；結果不明時改為 `unconfirmed`，只能明確 reconcile。
5. lease 過期即失效；相同 token 也不能在過期後直接續租或重播。
6. metadata/payload 拒絕 raw prompt、API key、token、authorization、password、secret 與 cookie 類欄位，只允許 digest/ref/configured 狀態。
7. `waiting_for_input` 與 `waiting_for_approval` 互斥，兩者都不是 terminal state，`finished_at` 保持空值。
8. Chat job API 的 approval descriptor 使用 allowlist schema；額外欄位會被忽略，不會被序列化到 response。
9. Approval public reads 必須提供 owner；不同 owner 對相同 approval id 只會得到 not found。
10. Approve/reject 是 transactional one-winner transition；approval consume 只能成功一次。
11. Resume 執行持久化的原始 tool name/call id/arguments digest，不會重新詢問模型產生另一個 tool call。
12. 同一 assistant turn 的 sibling tool calls 依原順序處理；遇到下一個 approval/input control 即再次暫停。
13. Tool side effect 與模型 continuation 使用分離的 durable run；模型 continuation receipt 綁定 owner、session、job、approval、step、tool call、arguments digest、response index 與 response digest，重啟後只接受完整驗證的 receipt，不重跑工具或模型。
14. Gateway 一律使用 `user` actor role；Open WebUI 只有明確 operator-agent mode 才能使用 operator role。
15. Job 中非法或缺失的 persisted actor role 一律降級為 `user`。
16. Approve/reject/resume mutation 只接受 `application/json`，降低跨站表單觸發狀態變更的風險。
17. Approval 到期會在 read/list/resume 路徑原子改為 `expired`，對應 job 轉為 cancelled，不會永久鎖住 Session。
18. Session 名稱先正規化再取得 lock 與查詢 active job；大小寫、空白或別名不能繞過同 Session 的單一 active Agent job 限制。
19. Job JSON、Session JSONL 與 current-session index 使用同目錄 temporary file、file fsync、atomic replace、`0600` 與 directory fsync；替換失敗保留舊檔並清理 temporary file。
20. Approval resume/reject 的可見 assistant message 與 receipt 在同一次 Session save 寫入；job 最終狀態更新失敗後重試不會重複顯示訊息。
21. 若 provider 已收到模型請求，但 process 在本地 receipt 落盤前死亡，EchoBot 無法單靠本地儲存證明 provider 結果；此狀態維持 fail-closed，除非 Operator 明確授權 retry 或 provider 提供可驗證的 idempotency contract。
22. 未寫入 Agent Session history 的 pending/approved approval 若所屬 job 已失敗，會以 `system:orphaned-session` 標記轉為 rejected；它不能再被 approve、consume 或 resume。
23. Continuation retry 必須先呼叫獨立 reconcile endpoint 並送出 literal `true` acknowledgement；reconcile 本身不呼叫 provider，也不重播 approved tool。
24. Reconcile 只接受 owner-scoped、consumed approval、已完成且 receipt 相符的 approved-tool run、缺少 continuation receipt、以及唯一 `continue-model` step 為 `unconfirmed` 的精確狀態。
25. Conversation job 對外回傳使用深拷貝；呼叫端改動 attachment、message content、pending input 或 approval 的巢狀值，不會直接改到 store 內部狀態。
26. Agent job 必須先持久化，再寫入可見 Session turn，最後才啟動背景工作；job create 失敗不留下孤立 prompt，Session save 失敗則留下可追查的 failed job。
27. current-session 指標刪除使用 unlink 後 directory fsync；若 unlink 已完成但 fsync 失敗，回報 commit-uncertain，重試仍具冪等性。
28. Approved tool 已 consume 但 receipt 未落盤時，禁止自動重跑。只有 Operator/admin 可在外部查證實際結果後，用 literal `true` acknowledgement 補登不超過 16 KiB 的 result；同批 sibling tool outcome 一律標為 unknown 且不重播。
29. 人工 tool-result receipt 另外保存 scope、approved-tool receipt、result 與 marker digest。重複補登只接受完全相同結果；natural receipt、continuation run/receipt、跨 owner/session/job 或任何 digest 不符都 fail-closed。
30. FastAPI validation error 會移除原始 `input`，避免超長或非法的人工工具結果被 422 response 回顯到 client、proxy 或瀏覽器診斷紀錄。

### Unreceipted approved-tool result 故障恢復

只有在 approved tool 可能已執行、approval 已是 `consumed`、durable step 為 `unconfirmed`，而且本地沒有 approved-tool receipt 或 continuation run 時，Operator 才能先從實際系統查證結果，再執行：

```shell
curl -X POST \
  -H 'Content-Type: application/json' \
  -d '{"acknowledge_tool_result_is_verified":true,"result_content":"<externally verified result>"}' \
  'https://<echo-host>/api/tool-approvals/<approval-id>/tool/reconcile-result'

curl -X POST \
  -H 'Content-Type: application/json' \
  'https://<echo-host>/api/tool-approvals/<approval-id>/resume'
```

第一個 request 不呼叫 provider、approved tool 或 sibling tools，只建立具完整性驗證的人工 receipt。第二個 request 才把該 receipt 交給模型繼續。result 會存入該使用者的 Agent Session 並送給模型，不應填入 API key、token 或其他不需要的 secret。若無法在外部確認真實結果，維持 `unconfirmed`，不要猜測或授權重跑。

### Unreceipted continuation 故障恢復

只有在 job 錯誤明確表示 continuation 為 `unconfirmed`，且 Operator 接受前一次 provider 呼叫可能已產生結果或計費時，才能執行：

```shell
curl -X POST \
  -H 'Content-Type: application/json' \
  -d '{"acknowledge_unreceipted_continuation":true}' \
  'https://<echo-host>/api/tool-approvals/<approval-id>/continuation/reconcile-retry'

curl -X POST \
  -H 'Content-Type: application/json' \
  'https://<echo-host>/api/tool-approvals/<approval-id>/resume'
```

第一個 request 只把 continuation step 從 `unconfirmed` 轉為可重試；第二個 request 才重新呼叫模型。approved tool 不會再次執行。若第一個 request 回 409，不可繞過 receipt、scope 或 lease 檢查。

### 驗證證據

```shell
.venv/bin/python -m pytest
.venv/bin/python scripts/check_public_safety.py
.venv/bin/python scripts/validate_documentation.py --repo-docs docs --check
git diff --check
```

2026-08-03 本地結果：

- pytest：`824 passed, 3 warnings, 76 subtests passed`。
- PR2 聚焦回歸：`187 passed, 1 warning`。
- 人工對帳聚焦驗收：`6 passed`；涵蓋 exact result receipt、marker tamper rejection、approved tool 與 sibling tools 零重播、重複相同結果冪等、不同結果拒絕，以及 continuation 只執行一次。
- atomic persistence：Session 與 job store 的 replace failure、舊資料保留、temporary file cleanup 與 `0600` 權限測試通過。
- warnings：Discord `audioop`、Starlette TestClient/httpx、httpx raw content upload 的既有棄用警告。
- public safety：passed。
- documentation：`markdown_files=25`，local links、index、owner checks 全部通過（加入本文件後重新驗證）。
- diff check：passed。

### 尚未完成邊界

- 本紀錄完成當時 PR3 尚未實作；後續完成狀態與邊界見 `native-mcp-pr3-2026-08-03.md`。
- Privacy Mode/Keyring、Memory v2 與 retention 管理尚未實作。
- Model Router、provider health/fallback、operation journal 尚未實作。
- Admin/Console 尚未提供 approval queue、MCP profile、privacy/memory 與 provider health 管理介面。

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
| PR2-D | Transactional approval store, approve/reject/resume/reconcile APIs, in-place tool-call resume, and restart-safe continuation | Completed |

### Module Boundaries

```mermaid
flowchart LR
  Policy["Tool Policy"] --> Approval["Approval Store (SQLite WAL)"]
  Job["Conversation Job"] --> Run["Durable Run Engine"]
  Run --> Store["Durable Run Store"]
  Store --> SQLite[("SQLite WAL")]
  Run --> Executor["Step Executor"]
  Executor --> Policy
  Run --> Reconcile["Explicit Reconciliation"]
  Approval --> Resume["Approval Resume Service"]
  Resume --> Executor
  Resume --> Continue["Agent Continuation Run"]
  Job --> API["Chat Job / Approval API"]
```

| Module | Responsibility |
|---|---|
| `durable_run_models.py` | Immutable step envelope, digest, size/secret validation, and domain models |
| `durable_run_sqlite.py` | SQLite transactions, WAL/FULL sync, schema gate, and 0600 permissions |
| `durable_run_operations.py` | Owner-scoped queries, leases, recovery, retention, and reconciliation |
| `durable_run_step_operations.py` | Step transitions, checkpoints, and dispatch/result persistence |
| `durable_run_store.py` | Async facade that moves blocking SQLite work to a worker thread |
| `durable_run_engine.py` | Claim, heartbeat, execute, resume, idempotency, and unconfirmed guards |
| `tools/approvals.py` | Owner-scoped transactional approvals, TTL, actor roles, one-shot consume, and private SQLite/WAL files |
| `approval_resume.py` | Verify the original tool call and digest, execute the durable side effect, handle explicit manual reconciliation, and resume model continuation |
| `session_runner.py` | Recover the original tool call from history, process sibling calls in order, and write and verify execution-free manual-reconciliation receipts |
| `jobs.py` / `coordinator.py` | Persist and report approval waits separately from user-input waits |
| `schemas.py` / `routers/tool_approvals.py` | Operator/admin list, approve, reject, resume, tool-result reconciliation, and continuation-retry APIs with allowlisted responses |

### Fixed Security And Correctness Invariants

1. Every public durable-run read or mutation requires `owner_user_id`.
2. The step envelope digest covers the step id, kind, payload, idempotency key, approval id, approval requirement, and side-effect flag.
3. Unknown step kinds default to side effects and are never automatically replayed after interruption.
4. Side effects persist `in_flight` before execution. Unknown outcomes become `unconfirmed` and require explicit reconciliation.
5. An expired lease is invalid; even the same token cannot renew or replay it after expiry.
6. Metadata and payload reject raw prompts, API keys, tokens, authorization, passwords, secrets, and cookies. Only digest/ref/configured state is allowed.
7. `waiting_for_input` and `waiting_for_approval` are mutually exclusive, non-terminal states with an empty `finished_at`.
8. The chat-job approval descriptor uses an allowlist schema; extra fields are ignored and never serialized into the response.
9. Public approval reads require an owner; another owner sees the same approval id as not found.
10. Approve/reject is a transactional one-winner transition, and approval consume can succeed only once.
11. Resume executes the persisted original tool name, call id, and argument digest; it never asks the model to invent another tool call.
12. Sibling tool calls from the same assistant turn run in their original order and pause again at the next approval/input control.
13. Tool side effects and model continuation use separate durable runs. A continuation receipt binds the owner, session, job, approval, step, tool call, argument digest, response index, and response digest; restart recovery accepts only a fully validated receipt and does not rerun the tool or model.
14. Gateways always use the `user` actor role; Open WebUI receives `operator` only in explicit operator-agent mode.
15. Invalid or missing persisted job actor roles always downgrade to `user`.
16. Approve/reject/resume mutations require `application/json`, reducing cross-site form submission risk.
17. Due approvals transition atomically to `expired` on read/list/resume paths, and their jobs are cancelled so they cannot lock a Session indefinitely.
18. Session names are normalized before lock acquisition and active-job lookup; casing, whitespace, or aliases cannot bypass the single-active-Agent-job rule for a Session.
19. Job JSON, Session JSONL, and the current-session index use same-directory temporary files, file fsync, atomic replace, `0600`, and directory fsync. A failed replace preserves the previous file and removes the temporary file.
20. Visible assistant messages and receipts for approval resume/reject are written in the same Session save; retrying after a failed final job update does not duplicate the visible message.
21. If a provider receives a model request but the process dies before the local receipt is persisted, local storage alone cannot prove the provider outcome. EchoBot keeps this state fail-closed unless an Operator explicitly authorizes a retry or the provider offers a verifiable idempotency contract.
22. A pending/approved approval absent from Agent Session history is rejected with the `system:orphaned-session` marker once its job has failed. It cannot then be approved, consumed, or resumed.
23. Continuation retry requires a separate reconciliation request with a literal `true` acknowledgement. Reconciliation itself calls neither the provider nor the approved tool.
24. Reconciliation accepts only an owner-scoped consumed approval, a completed approved-tool run matching its receipt, no continuation receipt, and exactly one `continue-model` step in the `unconfirmed` state.
25. Conversation jobs are returned as deep copies. Mutating nested attachments, message content, pending input, or approval data cannot modify the store without persistence.
26. An Agent job is persisted before the visible Session turn, and background execution starts only after both writes. A failed job create leaves no orphan prompt; a failed Session save leaves a traceable failed job.
27. Clearing the current-session pointer performs a directory fsync after unlink. A post-unlink fsync failure is reported as commit-uncertain, and retry remains idempotent.
28. A consumed approved tool with no local receipt is never replayed automatically. Only an Operator/admin may externally verify the real outcome and submit a literal `true` acknowledgement with a result no larger than 16 KiB. Sibling outcomes remain unknown and sibling calls are not replayed.
29. Manual tool-result provenance separately binds the scope, approved-tool receipt, result, and marker digests. Repeated reconciliation accepts only the identical result. A natural receipt, continuation run/receipt, owner/session/job mismatch, or digest mismatch fails closed.
30. FastAPI validation responses remove raw `input`, preventing oversized or invalid manual tool results from being reflected into client, proxy, or browser diagnostics.

### Unreceipted Approved-Tool Result Recovery

Use this only when the approved tool may already have executed, its approval is `consumed`, the durable step is `unconfirmed`, and no approved-tool receipt or continuation run exists. The Operator must verify the real outcome in the affected system first:

```shell
curl -X POST \
  -H 'Content-Type: application/json' \
  -d '{"acknowledge_tool_result_is_verified":true,"result_content":"<externally verified result>"}' \
  'https://<echo-host>/api/tool-approvals/<approval-id>/tool/reconcile-result'

curl -X POST \
  -H 'Content-Type: application/json' \
  'https://<echo-host>/api/tool-approvals/<approval-id>/resume'
```

The first request calls neither the provider, the approved tool, nor sibling tools. It only creates an integrity-checked manual receipt. The second request supplies that receipt to the model continuation. The result is stored in the user's Agent Session and sent to the model, so it must not include API keys, tokens, or unnecessary secrets. If the real outcome cannot be verified externally, keep the step `unconfirmed`; do not guess or authorize a replay.

### Unreceipted Continuation Recovery

Use this only when the job error explicitly reports an `unconfirmed` continuation and the Operator accepts that the previous provider call may already have produced a response or incurred billing:

```shell
curl -X POST \
  -H 'Content-Type: application/json' \
  -d '{"acknowledge_unreceipted_continuation":true}' \
  'https://<echo-host>/api/tool-approvals/<approval-id>/continuation/reconcile-retry'

curl -X POST \
  -H 'Content-Type: application/json' \
  'https://<echo-host>/api/tool-approvals/<approval-id>/resume'
```

The first request only moves the continuation step from `unconfirmed` to retryable. The second request performs the new model continuation. The approved tool is not executed again. A 409 from the first request must not be bypassed because it represents a receipt, scope, state, or lease mismatch.

### Verification Evidence

```shell
.venv/bin/python -m pytest
.venv/bin/python scripts/check_public_safety.py
.venv/bin/python scripts/validate_documentation.py --repo-docs docs --check
git diff --check
```

Local results on 2026-08-03:

- pytest: `824 passed, 3 warnings, 76 subtests passed`.
- Focused PR2 regression: `187 passed, 1 warning`.
- Focused manual-reconciliation acceptance: `6 passed`, covering exact result receipts, marker-tamper rejection, zero approved/sibling tool replay, idempotent repeated identical results, rejection of changed results, and exactly one continuation.
- Atomic persistence: Session and job-store replace failure, previous-data preservation, temporary-file cleanup, and `0600` permission tests passed.
- Warnings: existing deprecations from Discord `audioop`, Starlette TestClient/httpx, and httpx raw content upload.
- Public safety: passed.
- Documentation: `markdown_files=25`; local links, index coverage, and owner checks passed after adding this record.
- Diff check: passed.

### Remaining Boundary

- PR3 was not implemented when this snapshot was recorded; see `native-mcp-pr3-2026-08-03.md` for the later completed scope and boundaries.
- Privacy Mode/Keyring, Memory v2, and retention controls are not implemented yet.
- Model Router, provider health/fallback, and the operation journal are not implemented yet.
- Admin/Console do not yet expose approval queues, MCP profiles, privacy/memory controls, or provider health management.

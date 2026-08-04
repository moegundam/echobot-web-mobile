# Session Memory v2 PR5

## 中文版

### 狀態與邊界

本文件記錄目前工作樹已實作的 Session Memory v2。SQLite 是唯一權威的本地記憶資料庫；可選的 ReMe 只提供額外的 session-partitioned 支援，永遠不是權威資料來源。

記憶以三種 scope 管理：

- `user`：使用者層級的記憶。
- `session`：單一 Session 的記憶。
- `character`：角色層級的記憶。

查詢順序固定為 `session -> character -> user`。查詢只回傳已接受且尚未過期、未刪除的記憶。

### 記憶生命週期

- 新增記憶預設進入 `pending` review 狀態。
- 具權限的 Admin 或 Operator 可依其可見 scope 接受、拒絕、設定到期時間或刪除記憶。
- 更新使用 optimistic revision；revision 不一致時拒絕覆寫，避免舊畫面覆蓋新資料。
- 建立、review、設定到期時間、改名遷移與刪除等 mutation 會留下 audit 紀錄；時間自然經過造成的到期狀態是查詢時計算，不會自行新增 audit。
- Session 刪除會先進入 lifecycle barrier，再於同一 Session lock 內清理該 Session scope 的記憶與主 Session 資料；清理失敗時 Session 會保留，且 Privacy Mode policy 不會提前移除。
- Session 刪除會先寫入 `.echobot/session_deletions.json` durable journal；journal 以 `core_deleted`、`runtime_finalized`、`routes_cleaned`、`delivery_cleaned` 四個 stage 記錄進度。啟動 reconciliation 會重試未完成工作；pending tombstone 會 fail closed，阻止同名 Session 被重新建立或載入。journal 損壞或清理仍失敗時，名稱持續封鎖，直到成功修復。
- Character 刪除會先寫入 `character_deletions.json` durable journal，再依 `role_deleted`、`memory_deleted`、`settings_deleted` 的固定順序前進。Role 先移除並重設引用它的 Session，之後才清理 Character scope 記憶與 profile/settings。
- 若 process 在任何 stage 中斷，pending tombstone 會阻止同名 Character 透過建立、改名或 package 匯入重新出現；啟動 reconciliation 會從 durable stage 繼續。角色檔已刪但 stage 尚未寫入時，也會由角色不存在的事實推進。清理持續失敗時 runtime 啟動 fail closed，不會顯示設定不完整的 Character。
- Session 或 Character 改名時，對應 scope 會隨名稱遷移，保留原記憶與 provenance。
- Session 改名會補償 core Session、route 與 delivery store 的部分失敗；Character 改名會補償角色檔、受影響 Session metadata、記憶與 runtime settings 的部分失敗。
- Character 建立、更新、改名與 package 匯入會先寫入 `character_mutations.json`。`mutation_started` 區分尚未碰資料與已開始的 transaction；`committed` 只在角色、設定與綁定全部完成後寫入。啟動 reconciliation 會清除未開始的記錄、回滾中斷中的 mutation，並保留已提交結果。同名建立或改名會在 journal 建立前拒絕，不會補償刪除既有角色。
- Character 與 Session binding mutation 共用 reentrant transaction lock；Role 改名或刪除再依固定順序取得受影響 Session 的 lifecycle lock，避免並行建立、改名或刪除產生失效綁定。Role 刪除會先重設 Session binding，最後才刪除角色檔。
- 舊版 model profile 的 state 與 secret 檔使用 versioned `pending`／`committed` 雙檔 transaction。可讀的舊格式會先正規化，再接受嚴格 transaction schema 驗證；不存在於目前 state 的孤兒 secret 會被移除，重新建立同名 profile 不會繼承舊 API key。Recovery 會在覆寫前完整驗證 profile、binding 與 secret schema；`pending` 一律還原 before snapshot，只有 `committed` 才保留 after snapshot。Commit durability 無法確認時 API 不會回報成功。
- SQLite scope 的刪除、還原、改名與 audit 使用 bulk SQL；服務啟動時會依 `ECHOBOT_MEMORY_RETENTION_DAYS` 清理超過保留期的 deleted/expired rows，並在同一 transaction 刪除這些記憶的 audit。仍有效記憶的 audit 不會只因時間經過而刪除。

### 權限與隔離

- 所有記憶資料都受 owner/user scope 限制；不同使用者不能讀取或修改彼此的記憶。
- Gateway 外部使用者 id 包含平台 namespace（例如 `telegram:123` 與 `discord:123`），避免不同平台的相同數字 id 共用 owner runtime。
- Operator 必須先選取 Session，且只能檢視與修改目前選取 Session 的 scope。
- Admin 可檢視目前 owner 的所有 scope，audit 查詢也限於目前 owner。
- Console 的 Session Memory 操作只改變記憶狀態，不會修改 Admin 的 Character、LLM model、Voice 或 Live2D catalog。

### Privacy Mode 與 ReMe

Privacy Mode 會阻擋外部 ReMe 的建立、寫入與查詢；啟用時會立即中止並等待既有的 Session ReMe delegate。若中止失敗，已持久化的 Privacy Mode policy 保持啟用，runtime 不會繼續套用較寬鬆狀態。本地 SQLite 的已審核記憶仍可照常使用，並保持在本地 authoritative store。

非 Privacy Mode 下，若啟用可選 ReMe，資料會依 Session 分區儲存，避免跨 Session 混用。runtime 以 LRU 管理 ReMe scope，預設最多保留 8 個，`ECHOBOT_MEMORY_REME_MAX_SCOPES` 可設為 1–64；淘汰或 Privacy Mode 會先關閉舊 delegate。ReMe 只提供壓縮摘要，原始 history 永遠保留並作為失敗 fallback。ReMe compact 或 turn capture 失效時會退回原始 history 與本地記憶，不會中斷 Agent turn，也不會取代或覆寫 SQLite authoritative memory。

`memory_search` 結果會標記為 `untrusted_memory`，壓縮摘要則以 JSON 資料信封傳入 user message。記憶是未受信任的歷史資料；系統會以資料信封、明確 policy 與權限邊界降低 prompt injection 風險，但不能宣稱模型永遠不會執行其中的要求。工具權限、核准流程與 Privacy Mode 不由記憶內容授予。

### API

| 方法 | 路徑 | 用途 |
|---|---|---|
| `GET` | `/api/memory/entries` | 依目前使用者與可見 scope 列出記憶 |
| `GET` | `/api/memory/entries/{memory_id}` | 讀取單筆記憶 |
| `POST` | `/api/memory/entries` | 建立 pending 記憶 |
| `PATCH` | `/api/memory/entries/{memory_id}` | 以 revision 更新 review、expiry 或 scope |
| `DELETE` | `/api/memory/entries/{memory_id}` | 軟刪除記憶 |
| `GET` | `/api/memory/audit` | Admin 查詢目前 owner 的 audit 紀錄 |

`POST`／`PATCH`／`DELETE` request body 都要求 JSON content type。`DELETE` body 格式為 `{"expected_revision": 3, "reason": "optional reason"}`；revision 與 reason 不放入 query string。Operator 的 scope 由目前選取 Session 決定，不接受藉由 request 重新指定其他使用者或未選取的 scope。Admin 重新指派 Session／Character scope 時，目標必須已存在。

### 環境變數

| 變數 | 預設值 | 用途 |
|---|---:|---|
| `ECHOBOT_MEMORY_TTL_DAYS` | `30` | 新記憶的預設保留天數；實際到期仍受每筆記憶的 expiry 設定影響 |
| `ECHOBOT_MEMORY_RETENTION_DAYS` | `90` | deleted/expired 記憶實體資料的保留天數；實體清理時一併刪除該記憶的 audit |
| `ECHOBOT_MEMORY_REME_MAX_SCOPES` | `8` | 可選 ReMe delegate 的 LRU scope 上限；有效範圍為 `1`–`64` |
| `ECHOBOT_MEMORY_CAPTURE_TURNS` | `true` | 是否擷取對話 turn 進入記憶流程；擷取後仍須經 review 才能成為可查詢記憶 |

### Console 使用方式

1. 在 `/console` 選取要操作的 Session。
2. 開啟 **Session Memory** 面板。
3. 檢視 pending 或已接受的記憶與 provenance。
4. 依需要接受、拒絕、設定到期日或刪除。
5. 切換 Session 後，面板會重新載入新 Session 可見的資料。

這個面板是 Session 運營工具，不是 Admin catalog 編輯器。模型、角色、語音與 Live2D 的永久設定仍由各自的 Admin 頁面管理。

### 驗證命令

以下是目前可重跑的驗證命令；本輪特定執行證據另列於命令之後：

```shell
.venv/bin/python -m pytest tests/test_memory_v2.py tests/test_memory_v2_runtime.py tests/test_memory_api.py -q
.venv/bin/python -m pytest tests/test_app_api.py -q
node --check echobot/app/web/features/memory.js
node --check echobot/app/web/app.js
python -m compileall -q echobot tests
python -m pytest
git diff --check
.venv/bin/python scripts/validate_documentation.py --repo-docs docs --check
```

### 2026-08-03 驗證紀錄

- Character／Role／transaction／runtime context focused suite：`70 passed, 8 subtests passed`。
- 完整 pytest：`1163 passed, 2 warnings, 148 subtests passed`。
- Browser smoke：14 個 route 在 `360x800`、`390x844`、`430x932`、`768x1024`、`1280x900` 共 70 組全數通過；Stage 會等待 Live2D 明確進入 `ready` 或 `fallback` 後才判定與截圖，實際 canvas 有角色內容且無橫向 overflow。
- Python compile、全站 JavaScript syntax、`git diff --check`、public safety、文件索引／連結檢查均通過。
- `pip-audit`：`No known vulnerabilities found`。
- 兩個 warning 均為既有相依套件棄用提醒：Discord `audioop` 與 httpx raw content API。

## English version

### Status And Boundary

This document records the implemented Session Memory v2 behavior in the current working tree. SQLite is the authoritative local memory store. Optional ReMe support is session-partitioned and never authoritative.

Memory is organized into three scopes:

- `user`: user-level memory.
- `session`: memory for one Session.
- `character`: character-level memory.

Lookup order is fixed as `session -> character -> user`. Search returns only accepted, unexpired, non-deleted memory.

### Memory Lifecycle

- New memory starts in `pending` review status by default.
- An authorized Admin or Operator can accept, reject, set expiry, or delete memory within the visible scope.
- Updates use an optimistic revision; a revision mismatch rejects stale writes.
- Create, review, expiry-setting, rename migration, and delete mutations produce audit records. Natural expiry is computed at read time and does not create an audit record by itself.
- Session deletion enters a lifecycle barrier, then cleans Session-scoped memory and primary Session data under the same Session lock. A cleanup failure preserves the Session and does not remove its Privacy Mode policy early.
- Session deletion first writes `.echobot/session_deletions.json`, a durable journal with `core_deleted`, `runtime_finalized`, `routes_cleaned`, and `delivery_cleaned` stages. Startup reconciliation resumes incomplete work. A pending tombstone fails closed and blocks recreating or loading the same Session name; corrupt or still-failing cleanup keeps the name blocked until repaired.
- Character deletion first writes a durable `character_deletions.json` journal, then advances through `role_deleted`, `memory_deleted`, and `settings_deleted` in that fixed order. The Role is removed and referencing Sessions are reset before Character-scoped memory and profile/settings are cleaned.
- If the process stops at any stage, a pending tombstone blocks same-name creation, rename, or package import. Startup reconciliation resumes from the durable stage and can infer a committed Role deletion when the role file disappeared before its stage marker was written. Repeated cleanup failure makes runtime startup fail closed instead of exposing a partially configured Character.
- Renaming a Session or Character migrates the corresponding scope while preserving memory and provenance.
- Session rename compensates partial failures across the core Session, route store, and delivery store. Character rename compensates partial failures across role files, affected Session metadata, memory, and runtime settings.
- Character create, update, rename, and package import first write `character_mutations.json`. `mutation_started` distinguishes a transaction that has not touched data from one in progress; `committed` is written only after role, settings, and bindings all succeed. Startup reconciliation clears unstarted records, rolls back interrupted mutations, and preserves committed results. Same-name create or rename is rejected before a journal is created, so compensation cannot delete an existing Character.
- Character and Session binding mutations share a reentrant transaction lock. Role rename or deletion then acquires affected Session lifecycle locks in a stable order, preventing concurrent create, rename, or delete operations from producing stale bindings. Role deletion resets Session bindings before deleting the role file.
- Legacy model-profile state and secret files use a versioned two-file transaction with explicit `pending` and `committed` phases. Readable legacy data is canonicalized before strict transaction-schema validation. Orphan secrets absent from the current state are removed, so recreating a profile id cannot inherit an old API key. Recovery fully validates profile, binding, and secret schemas before overwriting either file. `pending` always restores the before snapshot; only `committed` retains the after snapshot. The API does not acknowledge success when commit durability cannot be confirmed.
- SQLite scope delete, restore, rename, and audit operations use bulk SQL. Service startup purges deleted or expired rows older than `ECHOBOT_MEMORY_RETENTION_DAYS` and removes audit rows for those memories in the same transaction. Audit trails for active memory are not removed merely because time passes.
- Persisted provider and secret-like values pass through a bounded sanitizer that redacts API keys, bot tokens, credentials, URL userinfo, escaped assignments, and private keys while preserving approved secret references.

### Authorization And Isolation

- All memory data is owner/user scoped; users cannot read or mutate another user's memory.
- Gateway external user ids include a platform namespace (for example, `telegram:123` and `discord:123`), preventing equal numeric ids on different platforms from sharing one owner runtime.
- Operators must select a Session and can review only the selected Session's visible scope.
- Admins can review all scopes owned by the current owner; audit access is owner-scoped as well.
- Console Session Memory actions change memory state only. They do not modify the Admin Character, LLM model, Voice, or Live2D catalogs.

### Privacy Mode And ReMe

Privacy Mode blocks external ReMe creation, writes, and reads. Enabling it immediately aborts and awaits an existing Session ReMe delegate. If shutdown fails, the persisted Privacy Mode policy remains enabled and the runtime does not continue applying a less restrictive state. Reviewed local memory remains available from the local authoritative SQLite store.

When optional ReMe is enabled outside Privacy Mode, it is partitioned by Session so data is not mixed across Sessions. Runtime scope delegates use an LRU with a default maximum of 8; `ECHOBOT_MEMORY_REME_MAX_SCOPES` accepts `1`–`64`. Eviction and Privacy Mode retire old delegates first. ReMe contributes only a compressed summary; original history is always retained and is the fallback on failure. A ReMe compaction or turn-capture failure falls back to the original history and local memory without failing the Agent turn. ReMe never replaces or overwrites SQLite authoritative memory.

`memory_search` results are marked `untrusted_memory`, while compressed summaries are passed as a JSON data envelope in a user message. Memory is untrusted historical data. Data envelopes, explicit policies, and permission boundaries reduce prompt-injection risk, but the system does not claim that a model can never execute a request embedded in memory. Memory content does not grant tool permissions, approval authority, or Privacy Mode changes.

### API

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/memory/entries` | List memory visible to the current user and scope |
| `GET` | `/api/memory/entries/{memory_id}` | Read one memory entry |
| `POST` | `/api/memory/entries` | Create a pending memory entry |
| `PATCH` | `/api/memory/entries/{memory_id}` | Update review, expiry, or scope using a revision |
| `DELETE` | `/api/memory/entries/{memory_id}` | Soft-delete a memory entry |
| `GET` | `/api/memory/audit` | Admin-only audit listing for the current owner |

`POST`, `PATCH`, and `DELETE` request bodies require a JSON content type. The `DELETE` body is `{"expected_revision": 3, "reason": "optional reason"}`; revision and reason are not placed in the query string. Operator scope is derived from the selected Session, so requests cannot select another owner or an unselected scope. Admin reassignment to a Session or Character requires an existing target.

### Environment Variables

| Variable | Default | Purpose |
|---|---:|---|
| `ECHOBOT_MEMORY_TTL_DAYS` | `30` | Default retention period for new memory; per-entry expiry still applies |
| `ECHOBOT_MEMORY_RETENTION_DAYS` | `90` | Retention period for physically purging deleted or expired memory; related audit is removed with the memory row |
| `ECHOBOT_MEMORY_REME_MAX_SCOPES` | `8` | LRU maximum for optional ReMe delegates; valid range is `1`–`64` |
| `ECHOBOT_MEMORY_CAPTURE_TURNS` | `true` | Whether conversation turns enter the memory flow; review is still required before search visibility |

### Console Usage

1. Select a Session in `/console`.
2. Open the **Session Memory** panel.
3. Review pending or accepted entries and their provenance.
4. Accept, reject, set an expiry date, or delete as needed.
5. Switching Sessions reloads the entries visible to the new Session.

This panel is a Session operations tool, not an Admin catalog editor. Persistent model, Character, Voice, and Live2D settings remain managed by their respective Admin pages.

### Verification Commands

These commands are rerunnable verification commands. Evidence from this run is recorded immediately after them:

```shell
.venv/bin/python -m pytest tests/test_memory_v2.py tests/test_memory_v2_runtime.py tests/test_memory_api.py -q
.venv/bin/python -m pytest tests/test_app_api.py -q
node --check echobot/app/web/features/memory.js
node --check echobot/app/web/app.js
python -m compileall -q echobot tests
python -m pytest
git diff --check
.venv/bin/python scripts/validate_documentation.py --repo-docs docs --check
```

### 2026-08-03 Verification Record

- Character, Role, transaction, and runtime-context focused suite: `70 passed, 8 subtests passed`.
- Full pytest: `1163 passed, 2 warnings, 148 subtests passed`.
- Browser smoke passed for 14 routes across `360x800`, `390x844`, `430x932`, `768x1024`, and `1280x900`, for 70 route/viewport checks total. Stage now waits for an explicit Live2D `ready` or `fallback` state before asserting or capturing evidence; the canvas rendered the Character with no horizontal overflow.
- Python compile, all-site JavaScript syntax, `git diff --check`, public safety, and documentation index/link checks passed.
- `pip-audit`: `No known vulnerabilities found`.
- Both warnings are existing dependency deprecations: Discord `audioop` and the httpx raw-content API.

# OpenHuman Reference PR0 Record - 2026-08-03

## 中文版

### 紀錄目的

本文件記錄 EchoBot 後續強化工作的設計來源、授權邊界、目標架構與執行順序。這是 PR0 的規劃與治理紀錄，不代表 Durable Run、MCP、Privacy Mode、Memory v2 或 Workflow 已完成實作。

### 來源與授權邊界

| 項目 | 決策 |
|---|---|
| EchoBot | 唯一實作基底；沿用本 repo 的 MIT License，保留 KdaiP 原始聲明與 moegundam 修改聲明。 |
| OpenHuman | 僅作產品能力與架構概念參考，例如 durable runs、MCP、scoped memory、model routing、privacy mode 與 approval-gated workflows。 |
| OpenHuman 授權 | 上游目前使用 GPL-3.0；不得把其程式碼、測試、資產、產生碼或改寫後的實作搬入本 MIT repo。 |
| 實作方式 | 根據公開行為與介面概念，由 EchoBot 依既有 Python/FastAPI 架構獨立設計、撰寫與測試。 |
| 依賴規則 | 不新增 OpenHuman submodule、vendor copy 或直接 runtime dependency；任何例外必須先做獨立授權審查。 |

參考來源：

- [OpenHuman repository](https://github.com/tinyhumansai/openhuman)
- [OpenHuman GPL-3.0 license](https://github.com/tinyhumansai/openhuman/blob/main/LICENSE)
- 本 repo `LICENSE` 與 `NOTICE.md`

### 目標架構

```mermaid
flowchart TD
  Entry["Web / Telegram / Discord"] --> Session["Session"]
  Admin["Admin persistent catalogs"] --> Resolver["Effective Runtime Resolver"]
  Console["Console temporary overrides"] --> Resolver
  Session --> Resolver
  Resolver --> Policy["Runtime Policy"]
  Policy --> Runs["Durable Agent Run Engine"]
  Runs --> Models["Model Router"]
  Runs --> Memory["Scoped Memory"]
  Runs --> Tools["Tool Gateway"]
  Tools --> Builtin["Built-in tools"]
  Tools --> MCP["MCP servers"]
  Tools --> OpenAPI["Approved OpenAPI tools"]
  Runs --> Output["Stage / Voice / Live2D"]
```

固定原則：

- Session 是對話、角色、channel binding、runtime policy 與執行紀錄的核心範圍。
- Admin 管理永久設定；Console 只建立目前 Session 的暫時 runtime override，不回寫 Admin catalog。
- 所有工具入口共用同一套 policy、approval、audit 與 secret boundary。
- 本地與外部模型使用相同 provider abstraction；Privacy Mode 由 runtime 強制執行。

### 分階段路線

| Phase | 交付內容 | 完成條件 |
|---:|---|---|
| PR0 | 參考來源、授權隔離、架構、安全條件與基線紀錄 | 文件審查完成；不含功能實作聲明。 |
| PR1 | `ToolDescriptor`、execution context、risk classification、approval policy | 未分類工具 fail closed；權限與核准測試通過。 |
| PR2 | Durable Run Engine、step checkpoint、retry/resume、idempotency | 中斷後可安全恢復；重試不重複外部副作用。 |
| PR3 | Native MCP client、server profile、tool discovery 與 health | 僅暴露 allowlist 工具；timeout、輸出上限與失敗隔離通過。 |
| PR4 | Privacy Mode、OS keyring、secret reference | secret 不進 API、prompt、trace 或 Git；外部推論可由 policy 禁止。 |
| PR5 | Memory v2：scope、provenance、TTL、review controls | user/session/character scope 隔離；來源與到期規則可追查。 |
| PR6 | Model router、fallback、health、token/latency/run journal | 路由決策可解釋；fallback 有界且 run 可稽核。 |
| PR7 | Durable workflows 與後續 canvas UI | workflow 可檢視、核准、暫停、恢復與重播。 |

### 安全不變條件

1. Prompt 與工具輸出一律視為不可信資料，不能修改 allowlist、角色權限、Privacy Mode 或 approval policy。
2. 工具預設拒絕；只有明確分類且符合 user、role、session、route mode 與 runtime policy 的工具可執行。
3. 高風險核准必須綁定 `user + session + run + step + arguments digest`，且不得跨 scope 或重播。
4. 外部副作用必須有 idempotency key；retry/resume 不得重複送訊息、寫檔或呼叫部署動作。
5. MCP/OpenAPI 回傳值必須受 timeout、大小與內容界線限制，並在進入模型 context 前標示為不可信。
6. API key、bot token、bridge token 與 provider credentials 只以 `secret_ref` 流動，不進 prompt、trace、API response 或版本庫。
7. Privacy Mode 必須在 runtime policy 層阻止外部 provider；模型 prompt 不能自行關閉。
8. user/session/character/run/memory 資料必須維持 scope 隔離；Admin 與 Operator 權限採 fail closed。
9. Console 暫時設定只影響選定 Session 的 effective runtime，不修改 Admin 永久設定。
10. 每個 phase 必須先有負向安全測試，再進行整合與完整 regression。

### 執行清單

| 狀態 | 項目 | 證據 / 下一步 |
|---|---|---|
| 已完成 (Completed) | 查核本 repo 的 MIT provenance | `LICENSE` 保留 KdaiP 與 moegundam 聲明。 |
| 已完成 (Completed) | 查核 OpenHuman 參考來源與 GPL-3.0 邊界 | 本文件記錄 reference-only 與禁止搬碼規則。 |
| 已完成 (Completed) | 記錄目標架構、phase gate 與安全不變條件 | 本文件。 |
| 已完成 (Completed) | PR1 Tool Policy 與 Approval foundation | 詳見 `openhuman-hardening-pr1-pr2-2026-08-03.md`。 |
| 已完成 (Completed) | PR2 Durable Run Engine 與 approval resume | 詳見 `openhuman-hardening-pr1-pr2-2026-08-03.md`。 |
| 已完成 (Completed) | PR3 Native MCP integration | 詳見 `native-mcp-pr3-2026-08-03.md`；API/runtime 已完成，管理 UI 待後續階段。 |
| 進行中 (In progress) | PR4 | 接續完成 secrets/keyring 與 Privacy Mode。 |
| 待處理 (Pending) | PR5 至 PR7 | 依序完成 memory、model routing、workflows。 |

### PR0 驗收

- PR0 建立當時沒有宣稱 PR1 至 PR7 已實作；後續完成狀態以各 phase 工程紀錄為準。
- OpenHuman 只列為設計參考，沒有程式碼或資產搬移。
- EchoBot MIT provenance 與新增修改聲明維持不變。
- 後續每一階段都必須留下變更清單、測試指令、結果與未完成邊界。

## English version

### Purpose

This record defines the design source, license boundary, target architecture, and execution order for the next EchoBot hardening work. It is a PR0 planning and governance record. It does not claim that Durable Runs, MCP, Privacy Mode, Memory v2, or Workflows are implemented.

### Source And License Boundary

| Item | Decision |
|---|---|
| EchoBot | The only implementation base. Preserve this repository's MIT License, the original KdaiP notice, and the moegundam modification notice. |
| OpenHuman | Product and architecture reference only, including durable runs, MCP, scoped memory, model routing, privacy mode, and approval-gated workflows. |
| OpenHuman license | The upstream project currently uses GPL-3.0. Do not copy its source, tests, assets, generated code, or adapted implementation into this MIT repository. |
| Implementation method | Independently design, implement, and test the concepts within EchoBot's existing Python/FastAPI architecture, using public behavior and interface concepts only. |
| Dependency rule | Do not add an OpenHuman submodule, vendor copy, or direct runtime dependency. Any exception requires a separate license review first. |

References:

- [OpenHuman repository](https://github.com/tinyhumansai/openhuman)
- [OpenHuman GPL-3.0 license](https://github.com/tinyhumansai/openhuman/blob/main/LICENSE)
- This repository's `LICENSE` and `NOTICE.md`

### Target Architecture

```mermaid
flowchart TD
  Entry["Web / Telegram / Discord"] --> Session["Session"]
  Admin["Admin persistent catalogs"] --> Resolver["Effective Runtime Resolver"]
  Console["Console temporary overrides"] --> Resolver
  Session --> Resolver
  Resolver --> Policy["Runtime Policy"]
  Policy --> Runs["Durable Agent Run Engine"]
  Runs --> Models["Model Router"]
  Runs --> Memory["Scoped Memory"]
  Runs --> Tools["Tool Gateway"]
  Tools --> Builtin["Built-in tools"]
  Tools --> MCP["MCP servers"]
  Tools --> OpenAPI["Approved OpenAPI tools"]
  Runs --> Output["Stage / Voice / Live2D"]
```

Fixed principles:

- Session is the primary scope for conversation, character, channel binding, runtime policy, and execution records.
- Admin owns persistent settings. Console creates temporary overrides for the selected Session and never writes them back to the Admin catalog.
- Every tool entry point shares one policy, approval, audit, and secret boundary.
- Local and external models use the same provider abstraction. Runtime policy enforces Privacy Mode.

### Phase Roadmap

| Phase | Deliverable | Exit Gate |
|---:|---|---|
| PR0 | Reference, license separation, architecture, security invariants, and baseline record | Documentation reviewed; no feature implementation claim. |
| PR1 | `ToolDescriptor`, execution context, risk classification, and approval policy | Unclassified tools fail closed; authorization and approval tests pass. |
| PR2 | Durable Run Engine, step checkpoints, retry/resume, and idempotency | Interrupted runs resume safely; retries do not duplicate external side effects. |
| PR3 | Native MCP client, server profiles, discovery, and health | Only allowlisted tools are exposed; timeout, output limits, and failure isolation pass. |
| PR4 | Privacy Mode, OS keyring, and secret references | Secrets stay out of APIs, prompts, traces, and Git; policy can prohibit external inference. |
| PR5 | Memory v2 scopes, provenance, TTL, and review controls | User/session/character scopes are isolated; source and expiry are auditable. |
| PR6 | Model router, fallback, health, token/latency/run journal | Routing decisions are explainable; fallback is bounded and runs are auditable. |
| PR7 | Durable workflows, followed by canvas UI | Workflows can be reviewed, approved, paused, resumed, and replayed. |

### Security Invariants

1. Prompts and tool output are untrusted data and cannot change allowlists, roles, Privacy Mode, or approval policy.
2. Tools are denied by default. Execution requires explicit classification and a matching user, role, session, route mode, and runtime policy.
3. High-risk approvals bind to `user + session + run + step + arguments digest` and cannot cross scopes or be replayed.
4. External side effects require idempotency keys. Retry/resume must not duplicate messages, file writes, or deployment actions.
5. MCP/OpenAPI output has timeout, size, and content boundaries and is marked untrusted before entering model context.
6. API keys, bot tokens, bridge tokens, and provider credentials travel only as `secret_ref`; they never enter prompts, traces, API responses, or version control.
7. Runtime policy blocks external providers in Privacy Mode; a model prompt cannot disable it.
8. User, session, character, run, and memory data remain scope-isolated. Admin and Operator authorization fails closed.
9. Console temporary settings affect only the selected Session's effective runtime and never mutate persistent Admin settings.
10. Every phase begins with negative security tests before integration and full regression.

### Execution Checklist

| Status | Item | Evidence / Next Step |
|---|---|---|
| Completed | Verified this repository's MIT provenance | `LICENSE` retains the KdaiP and moegundam notices. |
| Completed | Verified the OpenHuman reference and GPL-3.0 boundary | This record defines reference-only use and the no-code-copy rule. |
| Completed | Recorded the target architecture, phase gates, and security invariants | This document. |
| Completed | PR1 Tool Policy and Approval foundation | See `openhuman-hardening-pr1-pr2-2026-08-03.md`. |
| Completed | PR2 Durable Run Engine and approval resume | See `openhuman-hardening-pr1-pr2-2026-08-03.md`. |
| Completed | PR3 Native MCP integration | See `native-mcp-pr3-2026-08-03.md`; API/runtime are complete and the management UI remains follow-up work. |
| In progress | PR4 | Continue with secrets/keyring and Privacy Mode. |
| Pending | PR5 through PR7 | Complete memory, model routing, and workflows in order. |

### PR0 Acceptance

- At PR0 creation time this record did not claim PR1 through PR7 were implemented; later phase records are authoritative for current status.
- OpenHuman remains a design reference; no source or assets are imported.
- EchoBot's MIT provenance and modification notice remain unchanged.
- Every later phase must record changed paths, test commands, results, and unfinished boundaries.

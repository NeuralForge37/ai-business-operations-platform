# AI Business Operations Platform

A security-focused, human-in-the-loop business operations platform built with **FastAPI**, **SQLAlchemy 2.0**, **Alembic**, and **React 19 + TypeScript**. It combines deterministic financial and HR policy enforcement, multi-stage approvals, operational task tracking, tamper-evident SHA-256 audit logging, and an isolated advisory AI document-analysis pipeline.

> **Project Scope Notice:** This repository was developed as a technical portfolio and systems-engineering learning project. While it implements strict security boundaries, transactional integrity, and automated unit/integration tests, it has documented single-process and infrastructure limitations (see [Known Limitations](#11-known-limitations) and [Safe Usage & Production Readiness Notes](#12-safe-usage--production-readiness-notes)) and is **not** packaged as a turnkey multi-tenant production deployment.

---

## Table of Contents

1. [Operational Problems Addressed](#1-operational-problems-addressed)
2. [Core Features](#2-core-features)
3. [Architecture & Tech Stack](#3-architecture--tech-stack)
4. [Project Structure](#4-project-structure)
5. [User Roles & Least-Privilege Access Model](#5-user-roles--least-privilege-access-model)
6. [Security Design](#6-security-design)
7. [Advisory AI Architecture](#7-advisory-ai-architecture)
8. [Local Setup & Running (Windows PowerShell)](#8-local-setup--running-windows-powershell)
9. [Test & Quality Control Commands](#9-test--quality-control-commands)
10. [Last Verified Test & Static Analysis Results](#10-last-verified-test--static-analysis-results)
11. [Known Limitations](#11-known-limitations)
12. [Safe Usage & Production Readiness Notes](#12-safe-usage--production-readiness-notes)
13. [License](#13-license)

---

## 1. Operational Problems Addressed

Internal company operations frequently break down across spreadsheets, email threads, and ad-hoc approvals:

- **Uncontrolled procurement spend:** Requests submitted without verified quotes, vendor status checks, FX conversion consistency, or real-time budget availability.
- **Weak approval governance:** Approvers approving their own requests, inconsistent escalation thresholds, and double-reserved budgets under concurrent clicks.
- **Fragmented operational handoffs:** Approval tasks, department handoffs, and leave approvals living in separate tools with no shared audit trail.
- **Manual HR & leave balance errors:** Ad-hoc working-day counting around holidays/weekends and mutable balance fields without a ledger history.
- **Unsafe AI adoption:** Allowing LLMs to make binding financial/approval decisions, leak PII/secrets, or serve stale extraction results after a document is edited.
- **Untrustworthy audit logs:** Application logs that can be silently edited or fail to persist security denials (`401`/`403`/`429`) when a request rolls back.

---

## 2. Core Features

### Procurement & Reference Data Management
- Purchase request lifecycle (`DRAFT` → `SUBMITTED` → `IN_REVIEW` / `NEEDS_REVISION` → `APPROVED` / `REJECTED` / `CANCELLED`) with gapless `PR-YYYY-NNNNNN` numbering and multi-line item calculation using exact Python `Decimal` math.
- Deterministic rule evaluation engine (`R001`–`R008`) covering line-item arithmetic (`R001`), FX rate staleness (`R002`), read-only budget availability (`R003`), vendor approval/block status (`R004`), tiered quote count and quote validity (`R005`), declared document-amount comparison (`R006`), scoped duplicate hash/invoice detection (`R007`), and split-purchase detection (`R008`).
- Document attachment workflow (PDF/PNG/JPEG upload, metadata updates, deactivation, authenticated binary download) plus vendor registry, quarterly department budgets (TRY), and FX rate management.

### Multi-Stage Approval Workflows
- Tiered human approval chains (`<= 25,000 TRY`, `25,000–100,000 TRY`, `> 100,000 TRY`) with automatic risk/finding escalation and Separation of Duties (SoD) escalation.
- Atomic budget reservation (`committed_amount`) executed only on the final required `APPROVE` step, with finance-controlled release via `POST /api/v1/requests/{id}/cancel-approved`.
- Immutable `approval_decisions` and `approval_events` tables protected by database `BEFORE UPDATE`/`BEFORE DELETE` triggers, supporting revision cycles (`cycle_no`) and full approval history inspection.

### Operational Tasks & In-App Notifications
- Unified task queue combining manual operational tasks (`OPEN`, `IN_PROGRESS`, `BLOCKED`, `COMPLETED`, `CANCELLED`) with system-managed approval projections (`PROCUREMENT_APPROVAL`, `LEAVE_APPROVAL`).
- Self-claim, intra-department assignment, cross-department handoff, immutable task event history, and database-backed in-app notifications (`GET /api/v1/notifications`, `POST /api/v1/notifications/{id}/read`).

### HR & Leave Management
- Employee directory and profile management with restricted manager view vs. full `hr_officer` management.
- Configurable work calendars, public holidays (full/half-day), leave types, and versioned leave policies (`ANNUAL_GRANT` / `MONTHLY_PRORATA`).
- Server-side working-day preview (`POST /api/v1/hr/working-days/preview`), separate `DRAFT` creation and submission, two-stage manager/HR approval workflow, and an append-only leave balance ledger (`ACCRUAL_GRANT`, `CARRYOVER_IN`, `HR_ADJUSTMENT`, `RESERVE_PENDING`, `COMMIT_USED`, `RELEASE_PENDING`, `REFUND_USED`).

### Advisory AI Document Analysis & Summaries
- Asynchronous document extraction (`POST /api/v1/requests/{id}/documents/{doc_id}/ai-analysis`) and policy-cited request summary generation (`POST /api/v1/requests/{id}/ai-summary`) processed by a standalone worker (`python -m app.worker`).
- Evidence quotes with page numbers, financial normalization, discrepancy flagging against `USER_DECLARED` document metadata, prompt-injection signal flagging, stale-result rejection (`404 AI_ANALYSIS_STALE` / `AI_SUMMARY_STALE`), and a read-only pending human reviews queue (`GET /api/v1/ai/reviews/pending`).
- Optional `POL-AI-PRECHECK` policy gate (disabled by default) that requires current completed AI analyses on configured document types before submitting requests above a threshold.

### Audit Logs, Policy Rules & Storage Diagnostics
- Append-only SHA-256 hash-chained audit ledger (`GET /api/v1/audit/logs`) with role-based category, IP, and payload projection, plus on-demand full-chain integrity verification (`GET /api/v1/audit/verify`).
- Policy rule listing (`GET /api/v1/policy-rules`) and `system_admin` version-locked updates (`PATCH /api/v1/policy-rules/{rule_code}`) with mandatory change reasons and strict `AI_PRECHECK_GATE` schema validation.
- Read-only storage reconciliation diagnostics (`GET /api/v1/documents/reconcile`) for `system_admin` to detect stale `.tmp/*.part` uploads, orphan disk files, and missing database-referenced files.

---

## 3. Architecture & Tech Stack

```
┌─────────────────────────────────────────────────────────────────────────┐
│  React 19 + TypeScript + Vite SPA (http://localhost:5173)               │
│  In-memory Access JWT · HttpOnly Refresh Cookie + X-CSRF-Token          │
│  TanStack Query & Table · React Hook Form + Zod · Tailwind CSS v4       │
└───────────────────────────────┬─────────────────────────────────────────┘
                                │ /api/v1/* (Vite proxy in dev)
┌───────────────────────────────▼─────────────────────────────────────────┐
│  FastAPI Application (backend/app/main.py)                              │
│  16 Versioned Routers · RBAC/SoD PDP · ExactDecimal Rule Engine         │
│  In-Memory Rate Limiter · Security Headers · Structured Redacted Logs   │
└───────────────┬─────────────────────────────────┬───────────────────────┘
                │ SQLAlchemy 2.0 + Alembic        │ Isolated Local Storage
                │ (Locked Atomic Transactions)    │ (UPLOAD_STORAGE_DIR)
┌───────────────▼─────────────────────────┐       │
│  SQLite (WAL + FK + FTS5 + Triggers)    │       │
│  PostgreSQL-compatible DDL & SQL        │       │
└───────────────▲─────────────────────────┘       │
                │ Leases · Heartbeats · Fencing   │
┌───────────────┴─────────────────────────────────▼───────────────────────┐
│  Standalone AI Worker (python -m app.worker)                            │
│  Subprocess PDF/OCR Isolation · Prompt Security · Extraction Reconciler │
│  AIProvider: mock | openai_compatible (DNS-pinned SSRF guard) | disabled│
└─────────────────────────────────────────────────────────────────────────┘
```

| Layer | Technologies |
|---|---|
| **Backend API** | Python 3.11+, FastAPI, Uvicorn, Pydantic v2 (`pydantic-settings`), SQLAlchemy 2.0, Alembic (7 migrations up to `0007_phase6_hr_leave`) |
| **Security & Document Processing** | `argon2-cffi` (Argon2id), `PyJWT`, `pypdf`, `Pillow`, isolated subprocesses for PDF inspection and optional Tesseract OCR |
| **Database** | SQLite (default; WAL mode, `PRAGMA foreign_keys=ON`, `BEGIN IMMEDIATE`, FTS5, immutability triggers); PostgreSQL-compatible SQL/DDL (`FOR UPDATE`, `NUMERIC`, `tsvector`) with optional `psycopg[binary]` extra (`pip install -e ".[postgres]"`, live PostgreSQL server verification pending) |
| **Frontend** | React 19, TypeScript 5.8, Vite 6, React Router v7, TanStack Query v5, TanStack Table v8, React Hook Form + Zod, Tailwind CSS v4, Lucide React |
| **Testing & Static Analysis** | Pytest, Ruff, Mypy (`--strict`), Bandit, Vitest, React Testing Library, JSDOM, MSW v2 |

---

## 4. Project Structure

```text
AI-Business-Operations-Copilot/
├── .env.example                          # Environment variable template (never commit real .env)
├── .github/
│   └── workflows/
│       └── ci.yml                        # Backend CI workflow (SQLite + PostgreSQL 16; pending first GitHub Actions run)
├── .gitignore
├── README.md
├── backend/
│   ├── alembic.ini
│   ├── pyproject.toml                    # Dependencies, pytest, ruff, mypy --strict, bandit config
│   ├── alembic/
│   │   ├── env.py
│   │   └── versions/
│   │       ├── 0001_phase2_core_auth_audit.py
│   │       ├── 0002_phase3_procurement_docs_rules.py
│   │       ├── 0003_phase4_approvals_and_budget_reservation.py
│   │       ├── 0004_phase5_ai_analysis_and_policy_search.py
│   │       ├── 0005_phase5_policy_department_scope.py
│   │       ├── 0006_phase6_operational_tasks_and_notifications.py
│   │       └── 0007_phase6_hr_leave.py
│   ├── app/
│   │   ├── main.py                       # FastAPI factory, middleware, error handlers, DI container
│   │   ├── worker.py                     # Standalone AI worker runner & CLI
│   │   ├── ai/                           # DocumentProcessor, OCR/PDF subprocess isolation, SSRF HTTP client, providers, reconciler
│   │   ├── api/
│   │   │   ├── deps.py                   # JWT/DB verification, Origin/JSON guard, AI rate limiter
│   │   │   └── v1/                       # 16 routers: ai, approvals, audit, auth, budgets, departments, documents, fx_rates, health, hr, notifications, policy_rules, requests, tasks, users, vendors
│   │   ├── core/                         # authorization (RBAC/SoD), config, database, file_validation, logging, login_throttle, password_policy, pdf_inspector, rate_limit, security, storage
│   │   ├── models/                       # SQLAlchemy ORM models & dialect-specific DDL triggers
│   │   ├── rules/                        # Deterministic procurement rule engine (R001–R008)
│   │   ├── schemas/                      # Strict Pydantic v2 request/response DTOs
│   │   ├── seeds/
│   │   │   └── demo_seed.py              # Synthetic demo users, departments, and Phase 3 reference data
│   │   └── services/                     # Domain services (auth, request, document, evaluation, approval, task, notification, hr/leave, ai_job_queue, ai_result_publisher, ai_analysis, policy, precheck_gate, audit, reference, user)
│   └── tests/
│       ├── unit/                         # 24 unit test modules
│       └── integration/                  # End-to-end API, RBAC/IDOR, concurrency, migrations, workflow & worker tests
└── frontend/
    ├── index.html
    ├── package.json
    ├── vite.config.ts                    # Dev proxy (/api -> http://127.0.0.1:8000) & manual vendor chunking
    └── src/
        ├── App.tsx                       # Lazy-loaded routes with RequireAuth & RequireRole guards
        ├── context/AuthContext.tsx       # Session bootstrap, silent refresh, logout cache cleanup
        ├── types/api.ts                  # TypeScript contracts mirroring backend Pydantic schemas
        ├── lib/                          # apiClient.ts, formatters.ts, navigation.ts, authApi.ts, tasksApi.ts, approvalsApi.ts, hrApi.ts, procurementApi.ts, aiApi.ts, auditApi.ts
        ├── components/                   # AppShell, NotificationsDrawer, ui/, ai/, audit/, hr/, procurement/
        ├── pages/                        # Login, Overview, Tasks, TaskDetail, Approvals, ApprovalDetail, LeaveManagement, LeaveRequestDetail, HrManagement, Procurement, ProcurementDetail, AiAnalysis, AuditReports, Settings, ModuleScope
        └── test/                         # 10 Vitest + RTL + MSW suites + shared handlers.ts
```

---

## 5. User Roles & Least-Privilege Access Model

Authorization is enforced server-side in `backend/app/core/authorization.py` (frontend route/menu guards in `navigation.ts` and `App.tsx` are strictly UX affordances).

| Role | Procurement & AI | Approvals | Tasks & Own Leave | HR Directory & Leave Admin | Audit, Policy Rules & Storage |
|---|---|---|---|---|---|
| **`employee`** | Own purchase requests, attachments & advisory AI | None | Own/assigned tasks; own leave requests & balances | None | Read `GET /policy-rules` only (`/reports` blocked) |
| **`department_manager`** | Own & department purchase requests, budgets (read), advisory AI | Department-scoped procurement & leave approvals | Department tasks & handoffs; own leave | Restricted department employee view | Read `GET /policy-rules` only (`/reports` blocked) |
| **`procurement_officer`** | Cross-department procurement, vendor management, advisory AI | Procurement approval steps | Assigned/department tasks; own leave | None | Read `GET /policy-rules` only (`/reports` blocked) |
| **`finance_officer`** | Cross-department procurement, budgets & FX management, approved-request cancel, advisory AI | Financial approval steps | Assigned/department tasks; own leave | None | Audit (`BUSINESS_OPERATIONS`, `IDENTITY_ADMIN`; `ip_address` hidden), `GET /audit/verify`, read-only policy rules (no storage reconcile) |
| **`hr_officer`** | None | HR leave approval steps | Assigned/department tasks; own leave | Full employee profiles, calendars, holidays, leave types, policies, accrual & balance adjustments | Read `GET /policy-rules` only (`/reports` blocked) |
| **`system_admin`** | **Blocked** from commercial purchase requests, document downloads, and AI results | **Blocked** (`ADMIN_APPROVAL_PROHIBITED`) | **Blocked** from operational tasks & HR/leave (`ADMIN_TASK_ACCESS_PROHIBITED`, `ADMIN_HR_ACCESS_PROHIBITED`) | **Blocked** from HR profiles & leave | Full audit (3 categories + IP; `BUSINESS_OPERATIONS` payload redacted to `{summary_only, field_count}`), `GET /audit/verify`, `PATCH /policy-rules/{rule_code}`, `GET /documents/reconcile`, user/department administration |

---

## 6. Security Design

- **RBAC & Department Scoping (IDOR Prevention):** Every read and write endpoint verifies role and ownership/department scope on the server. Restricted findings such as `R007_DUPLICATE` hide out-of-scope match details and counts from unauthorized roles.
- **Separation of Duties (SoD):** Requesters cannot approve their own purchase or leave requests (`requester != approver`). Same-actor duplicate decisions across steps within an approval cycle are blocked both in service logic and by DB unique constraint (`uq_approval_decisions_workflow_actor`). `system_admin` cannot self-modify roles, self-deactivate, deactivate the last active admin, or perform financial/HR approvals.
- **Authentication, CSRF & Token Safety:**
  - Passwords hashed with Argon2id (`19 MiB`, `t=3`, `p=1`) guarded by a concurrency semaphore (`ARGON2_MAX_CONCURRENT`) and constant-work dummy verification on missing/inactive accounts, plus account lockout (`LOGIN_LOCKOUT_THRESHOLD=5`) and offline common-password checks.
  - Short-lived Access JWTs (`PyJWT`, `HS256`, default 15 min) are checked against live DB `is_active`, `token_version`, `role`, and `department_id` on every request, and stored **strictly in JS module memory** on the frontend (zero `localStorage`/`sessionStorage` usage).
  - Refresh tokens are opaque 256-bit tokens stored hashed in DB and delivered via `HttpOnly` cookies (`Path=/api/v1/auth`) with family rotation, reuse detection/revocation, Double-Submit `X-CSRF-Token`, `Origin` allowlist checks, and single-flight frontend refresh deduplication.
- **File Upload & Download Hardening:** 64 KiB streaming reads with a 10 MiB cap, magic-byte + extension verification, Pillow pixel/dimension limits, SHA-256 deduplication, and killable subprocess PDF inspection blocking encrypted files and active PDF objects (`/JavaScript`, `/Launch`, `/OpenAction`, `/AA`, `/EmbeddedFiles`, `/RichMedia`, `/XFA`, etc.). Files are written to `.tmp` outside the web root, moved atomically via `os.replace`, cleaned up on DB rollback, checked against symlinks/path traversal, and downloaded with `Content-Disposition: attachment` and `X-Content-Type-Options: nosniff`.
- **AI SSRF Protection & Redaction:** External LLM requests (`openai_compatible`) validate `AI_ALLOWED_HOSTS`, enforce HTTPS and TLS 1.2+ in production, resolve DNS once and pin the TCP connection to a verified public IP (`PinnedHTTPSConnection`), block HTTP 3xx redirects and private/loopback/link-local/CGNAT IPs, and cap response size (64 KiB). Prompt payloads apply regex-based PII/secret redaction (`AI_REDACT_PII_BEFORE_EXTERNAL_LLM=true`) and flag prompt-injection signals; structured logs and audit payloads pass through centralized secret/PII sanitization.
- **Tamper-Evident Audit Hash Chain:** Two-channel auditing writes business events atomically inside the domain transaction (`record_in_tx`) and security denials (`401`/`403`/`429`) in isolated transactions (`record_security_event`) so rollbacks never erase security trails. `audit_logs` is protected by DB `BEFORE UPDATE`/`BEFORE DELETE` triggers and linked via SHA-256 over canonical JSON; `/api/v1/audit/verify` checks continuity, linkage, hashes, and tail state. *Limitation:* A hash chain is tamper-evident for normal application flows, but alone does not prevent a privileged DBA from dropping triggers and rewriting the chain; no external WORM/HSM/TSA anchor is present.
- **Atomic Transactions, Idempotency & Optimistic Locking:** Financial calculations use `ExactDecimal` / Python `Decimal` (JSON floats rejected). Write endpoints use locked atomic transactions (`BEGIN IMMEDIATE` on SQLite, `SELECT ... FOR UPDATE` on PostgreSQL), `Idempotency-Key` replay/conflict protection, and `expected_version` optimistic locking (`409 VERSION_CONFLICT`).

---

## 7. Advisory AI Architecture

- **Strictly Advisory Output:** AI outputs carry `advisory_only: true` and `is_binding_decision: false`. AI services have no write paths to purchase request status, approval decisions, or budget reservation tables.
- **Deterministic Business Authority:** All calculations, quote thresholds, vendor block checks, budget reservations, leave working-day counts, and approval transitions are executed by deterministic Python code and human decisions.
- **Provider Options (`AI_PROVIDER`):**
  - `mock` (default): Offline deterministic regex/pattern extraction over verified document text — requires no external API keys or internet access.
  - `openai_compatible`: Strict JSON-schema extraction (`temperature=0`, tool calls forbidden) via the SSRF-hardened DNS-pinned client.
  - `disabled`: AI enqueue endpoints return `503 AI_PROVIDER_DISABLED` and the worker exits cleanly with code `0`, while all core procurement, approval, task, HR, and audit workflows continue uninterrupted.
- **Standalone Worker Process:** Queued AI jobs (`202 Accepted`) are **not** executed inside the FastAPI web process. Run `python -m app.worker` as a separate process; it claims jobs with monotonic `lease_generation` fencing tokens, sends background heartbeats, reaps expired leases, isolates PDF/OCR parsing in resource-bounded subprocesses, and publishes results only if document SHA-256 and `metadata_version` still match (otherwise marking the job `STALE`).
- **Request Summaries Implementation Note:** `REQUEST_SUMMARY` jobs (`_execute_request_summary_job` in `backend/app/services/ai_analysis_service.py`) currently assemble a deterministic Turkish executive summary template from the request, rule evaluation, latest document analyses, and full-text `PolicyService` policy citations — they do **not** call an external LLM.

---

## 8. Local Setup & Running (Windows PowerShell)

### Prerequisites
- **Python 3.11+** (tested with Python 3.11 in `backend\.venv`)
- **Node.js 20+** and **npm** (used by `frontend/`)
- *(Optional)* Tesseract OCR installed on `PATH` if testing OCR on scanned PDFs/images (`OCR_BACKEND=auto` degrades gracefully when absent)

### 1. Environment Configuration

Copy `.env.example` to `backend\.env` (Pydantic `Settings` reads `.env` from the working directory where backend commands run). **Never commit `.env`, real secrets, or local `.db` files to GitHub** (`.gitignore` already excludes `.env`, `.env.*`, and `*.db`).

```powershell
Copy-Item .env.example backend\.env

# Generate a strong random JWT_SECRET_KEY (>= 32 bytes, no placeholder words)
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Open `backend\.env`, replace `JWT_SECRET_KEY` with the generated value, and keep `COOKIE_SECURE=false` for local `http://localhost` development.

#### Key Environment Variables (from `.env.example`)

| Variable | Default / Example | Purpose |
|---|---|---|
| `APP_ENV` | `development` | `development \| demo \| test \| production` (production enforces `COOKIE_SECURE=true`, HTTPS AI URLs, and disables `/docs`) |
| `DATABASE_URL` | `sqlite:///./copilot_dev.db` | SQLAlchemy database URL |
| `JWT_SECRET_KEY` | *(required, >= 32 bytes)* | Secret key for HS256 access tokens (weak/placeholder values fail fast at startup) |
| `COOKIE_SECURE` | `false` (local) / `true` (prod) | `Secure` flag for refresh & CSRF cookies |
| `ALLOWED_ORIGINS` | `["http://localhost:5173","http://127.0.0.1:5173"]` | Strict CORS and CSRF `Origin` allowlist (wildcard `*` forbidden) |
| `UPLOAD_STORAGE_DIR` | `./var/storage/uploads` | Local directory outside web root for uploaded documents |
| `AI_PROVIDER` | `mock` | `mock \| openai_compatible \| disabled` |
| `AI_BASE_URL` / `AI_API_KEY` / `AI_ALLOWED_HOSTS` | empty | Required only when `AI_PROVIDER=openai_compatible` |
| `AI_PRECHECK_GATE_DEFAULT_ACTIVE` | `false` | Must remain `false` in env; manage `POL-AI-PRECHECK` via `PATCH /api/v1/policy-rules/POL-AI-PRECHECK` |

### 2. Backend Setup, Migration, Optional Demo Seed & API Server

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"

# Apply all Alembic migrations (head: 0007_phase6_hr_leave)
.\.venv\Scripts\python.exe -m alembic upgrade head

# Optional (development/demo only): seed synthetic departments, users, and Phase 3 reference data
# Prints one-time generated demo credentials to stdout (not written to logs)
.\.venv\Scripts\python.exe -m app.seeds.demo_seed

# Start FastAPI server on http://127.0.0.1:8000
.\.venv\Scripts\python.exe -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000 --reload
```

### 3. Standalone AI Worker (Second PowerShell Window)

Required to process queued `DOCUMENT_ANALYSIS` and `REQUEST_SUMMARY` jobs:

```powershell
cd backend

# Process at most one queued job (plus expired-lease reap) and exit
.\.venv\Scripts\python.exe -m app.worker --once --worker-id local-worker-1

# Or run continuously with graceful Ctrl+C shutdown
.\.venv\Scripts\python.exe -m app.worker --worker-id local-worker-1 --poll-interval 1.0
```

### 4. Frontend Setup & Development Server (Third PowerShell Window)

Vite proxies `/api/*` requests to `http://127.0.0.1:8000` (configurable via `VITE_BACKEND_URL` in `frontend/vite.config.ts`):

```powershell
cd frontend
npm.cmd install
npm.cmd run dev
```

Open `http://localhost:5173` in your browser.

---

## 9. Test & Quality Control Commands

### Backend (from `backend/`)

```powershell
# Full backend unit + integration test suite
.\.venv\Scripts\pytest.exe tests -q

# SQLite in-process and multi-process audit concurrency test
.\.venv\Scripts\pytest.exe -v tests/integration/test_audit_concurrency_sqlite.py

# Lint, strict static typing, security scan, and migration head check
.\.venv\Scripts\ruff.exe check app tests alembic
.\.venv\Scripts\mypy.exe --config-file pyproject.toml --strict app
.\.venv\Scripts\bandit.exe -r app -q
.\.venv\Scripts\alembic.exe heads
```

### Frontend (from `frontend/`)

```powershell
npm.cmd run test        # Vitest + React Testing Library + MSW suites
npm.cmd run typecheck   # tsc -b --noEmit
npm.cmd run build       # tsc -b && vite build
```

---

## 10. Last Verified Test & Static Analysis Results

The backend figures below reflect the latest local verification on SQLite (with no live PostgreSQL server configured); the frontend figures reflect the last verified release-audit run:

| Check | Scope | Last Verified Result |
|---|---|---|
| Backend `pytest` | `backend/tests` (unit + integration on SQLite) | **278 passed, 6 skipped** (0 failed) — includes **4 PostgreSQL dialect/compatibility unit tests** passing locally; **6 live PostgreSQL integration tests** (`tests/integration/test_postgresql_live.py`) have **not yet been executed** against a real PostgreSQL server |
| Backend `ruff check` | `backend/app`, `backend/tests`, and `backend/alembic` | **0 issues** (`All checks passed!`) |
| Backend `mypy --strict` | `backend/app` (110 source files) + `tests/integration/test_postgresql_live.py` | **0 issues** |
| Backend `bandit` | `backend/app` | **0 findings** |
| Backend `alembic heads` | `backend/alembic/versions` | Single head: `0007_phase6_hr_leave` |
| GitHub Actions CI | `.github/workflows/ci.yml` (SQLite + PostgreSQL 16) | **Prepared, not yet executed** on GitHub Actions |
| Frontend `vitest run` | `frontend/src/test` (10 test files, JSDOM + MSW) | **105 passed** (0 failed) |
| Frontend `tsc -b --noEmit` | `frontend/` | **0 errors** |
| Frontend `vite build` | Production bundle | **Succeeded** |

---

## 11. Known Limitations

- **SQLite default & single-process constraints:** SQLite remains the default database (`DATABASE_URL=sqlite:///./copilot_dev.db`) with an in-process `RLock` (`_sqlite_locks_by_target`) and `BEGIN IMMEDIATE`, which is suitable only for single-host/single-process operation.
- **PostgreSQL live verification still pending:** An optional PostgreSQL driver (`psycopg[binary]`, installable via `pip install -e ".[postgres]"`), 6 live PostgreSQL integration tests (`backend/tests/integration/test_postgresql_live.py`), and a GitHub Actions PostgreSQL 16 workflow (`.github/workflows/ci.yml`) have been prepared, **but none of the 6 live PostgreSQL tests or the GitHub Actions workflow have been executed against a real PostgreSQL server yet**. Only the 4 PostgreSQL dialect/compatibility unit tests (`tests/unit/test_database_postgresql_compat.py`) have been verified locally; PostgreSQL support is therefore **not yet end-to-end verified or production-ready**.
- **Single-process rate limiter:** `InMemorySlidingWindowStore` is process-local. Multi-worker/multi-replica API deployments require implementing the `RateLimitStore` protocol on Redis.
- **Manual AI worker startup:** `python -m app.worker` must be started and monitored manually; no systemd unit, container orchestration, or dead-letter alerting is included.
- **No real-browser E2E tests:** Frontend suites run in JSDOM with MSW mocks (including simulated 375px/390px/1280px viewport checks). Playwright/Cypress tests against a live backend have not been executed.
- **Single-tenant architecture:** Data isolation is organized by `Department` within one company; there is no `tenant_id` / multi-tenant separation.
- **No external business-system integrations:** There are no ERP/PO posting integrations (`spent_amount` settlement), payroll connectors, SMTP/email dispatchers, SSO/OIDC providers, or live antivirus engines (`MalwareScanner` is interface-level only).
- **Incomplete AI review & policy-document HTTP APIs:**
  - `GET /api/v1/ai/reviews/pending` is read-only; no HTTP endpoint currently writes `DocumentExtractionReview` human confirmation/correction/rejection decisions.
  - `PolicyService` supports full-text policy documents and chunks in the database, but no `/api/v1/policy-documents` HTTP CRUD router is exposed.
  - `POST /api/v1/policy-rules` does not exist; only persisted policy rules can be updated via `PATCH /api/v1/policy-rules/{rule_code}`.
  - Analytical `/api/v1/reports/*` aggregation and CSV/PDF export endpoints do not exist; `/reports` serves audit logs, hash verification, policy rules, and storage reconciliation.

---

## 12. Safe Usage & Production Readiness Notes

Before running this codebase in a real organizational environment, the following operational work is required:

1. **Live PostgreSQL 16 Validation:** Execute the prepared GitHub Actions PostgreSQL 16 workflow (`.github/workflows/ci.yml`) and verify all 6 live PostgreSQL integration tests (Alembic migrations, `ExactDecimal`, `FOR UPDATE` concurrency, append-only triggers, and AI job queue) against a running PostgreSQL server before treating PostgreSQL support as verified.
2. **Distributed Rate Limiting:** Replace `InMemorySlidingWindowStore` with a Redis-backed `RateLimitStore` before scaling beyond one API worker process.
3. **TLS, Reverse Proxy & Security Headers:** Deploy behind HTTPS termination with `APP_ENV=production`, `COOKIE_SECURE=true`, `Strict-Transport-Security` (HSTS), a strict `Content-Security-Policy` (CSP), and `Cache-Control: private, no-store` across all sensitive endpoints.
4. **Process Supervision & Backups:** Containerize or supervise both the API and `app.worker` processes with health checks, structured log aggregation, and synchronized backup/restore procedures covering both the database and `UPLOAD_STORAGE_DIR` (plus external WORM archiving for audit logs).
5. **Malware Scanning & Browser E2E:** Integrate an external antivirus/EDR scanner on document uploads and add real-browser E2E tests (e.g., Playwright) across all 6 roles.
6. **Secret Hygiene:** Keep `.env`, database files, and uploaded files strictly out of version control; manage `JWT_SECRET_KEY` and `AI_API_KEY` via a secret manager in deployed environments.

---

## 13. License

**No license is currently defined in this repository.** No `LICENSE` file or package license metadata exists in `backend/pyproject.toml` or `frontend/package.json`. Unless a license is explicitly added by the repository owner, all rights remain reserved.

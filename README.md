<p align="center">
  <img src="docs/hero.svg" width="100%" alt="PQ Platform backend: the API behind tickets, errors, projects and the team's day">
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Django-6-092E20?style=for-the-badge&logo=django&logoColor=white" alt="Django 6">
  <img src="https://img.shields.io/badge/DRF-API-A30000?style=for-the-badge" alt="Django REST Framework">
  <img src="https://img.shields.io/badge/Channels-Daphne-0C4B33?style=for-the-badge" alt="Channels and Daphne">
  <img src="https://img.shields.io/badge/SQLite%20%7C%20PostgreSQL-336791?style=for-the-badge&logo=postgresql&logoColor=white" alt="SQLite or PostgreSQL">
  <img src="https://img.shields.io/badge/Docker-ready-2496ED?style=for-the-badge&logo=docker&logoColor=white" alt="Docker ready">
</p>

<p align="center">
  <a href="#-what-it-is">What it is</a> ·
  <a href="#-how-it-fits-together">How it fits</a> ·
  <a href="#-quick-start">Quick start</a> ·
  <a href="#-who-is-online">Who is online</a> ·
  <a href="#-ingestion-api-reference">Ingestion API</a> ·
  <a href="#-documentation">Docs</a>
</p>

# ⚡ PQ Platform: backend

> **Since 2.1.0 this server is API only.** The old Django pages are gone (the last version is on branch `backup/html-ui`). The web app is a separate React repository, [product-quality-platform-fe](https://github.com/RandomKid24/product-quality-platform-fe). Every other address shows a small "we moved" page that points to `NEW_APP_URL`.

## 🌟 What it is

One workspace for the whole team, with one set of rules for who may see what:

| | |
| --- | --- |
| 🎯 **Tickets** | Boards and lists, assignees, comments, keys like `AUM-014` |
| 💥 **Errors** | SDK captures dedupe into error groups. Rules turn noisy ones into tickets |
| ⏱️ **DSR** | Resolving a ticket logs the time into the daily status report |
| 💬 **Customer success** | Surveys, CSAT and NPS, feedback that becomes tickets |
| 🕒 **People** | Attendance, leave with paid and unpaid splits, payroll cycles and payslips |
| 🧭 **Projects and products** | Versions, milestones, API keys, access per person |
| 🔔 **Alerts** | In-app notifications, web push, Discord, reminders |
| 👥 **Who is online** | A light heartbeat, see [below](#-who-is-online) |

Two layers guard every request: **company isolation** (a person only sees their company) and **per-product access** (inside a company, only the products they were given).

## 🧩 How it fits together

```mermaid
flowchart LR
    subgraph Clients
      W["React web app<br/>/api/web/v1"]
      S["SDKs<br/>/api/v1 (API key)"]
      O["Serop desktop app<br/>/api/serop, /ws/inbox/"]
    end
    N["nginx<br/>HTTPS"] --> D["Daphne (ASGI)<br/>Django 6 + DRF + Channels"]
    W --> N
    S --> N
    O --> N
    D --> DB[("SQLite or<br/>PostgreSQL")]
    D -. "more than one process" .-> R[("Redis<br/>channel layer")]
    C["cron<br/>send_reminders, evaluate_rules"] --> D
```

| Address | Who uses it | Sign-in |
| --- | --- | --- |
| `/api/web/v1/` | The React app | Session cookie and CSRF token |
| `/api/v1/` | Your apps, through the SDKs | Per-product API key (`Authorization: Bearer`) |
| `/api/serop/`, `/ws/inbox/` | Server Operator desktop app | Bearer token |
| `/ws/presence/` | Optional live socket (the app uses the heartbeat instead) | Session cookie |
| `/admin/` | Django admin | Staff login |

## 🚀 Quick start

```bash
git clone https://github.com/Everest1508/product-quality-platform.git
cd product-quality-platform
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
./bootstrap.sh                      # migrate, demo workspace, superuser
python manage.py runserver 8010     # daphne serves HTTP and WebSockets
```

Then run the React app next to it ([its README](https://github.com/RandomKid24/product-quality-platform-fe)) and sign in as `owner` / `testpass123`.

**Docker:** `docker-compose up --build` serves on <http://localhost:8011> with Redis. In production the container runs `daphne -b 0.0.0.0 -p 8011 core.asgi:application`.

Everything else, settings, scheduled jobs, deploying and troubleshooting, is in [docs/running-the-project.md](docs/running-the-project.md).

**Send errors from your own app:** `pip install pq-befu` (import `pq_sdk`) or `npm install pq-befu`. Not `pq-sdk`. Guide: [docs/guides/using-the-sdk.md](docs/guides/using-the-sdk.md).

## 👥 Who is online

The web app asks `POST /api/web/v1/presence/beat/` about every 45 seconds while a tab is in use and every 60 while it is hidden or idle, and shows the list that comes back. No WebSocket is needed, so it works behind any proxy. A tab that stays silent for 75 seconds drops off the list. Details, numbers and the before and after: [docs/live-presence.md](docs/live-presence.md).

---

## 🙂 Demo Accounts & Personas

The `seed_data` management command wipes and initializes a complete demo workspace (**Acme Corp**) with 3 active products (*Checkout API*, *Mobile App*, *Billing Portal*), error logs, tickets, surveys, and timesheets.

All demo accounts share the password: `testpass123`

| Username | Role | Permissions & Recommended Testing Flow |
| :--- | :--- | :--- |
| **`owner`** | **Owner** | Full workspace access. Can invite members, view company-wide audit logs, manage company settings, and oversee all DSR timesheets. |
| **`admin`** | **Admin** | Manages products, automations, API keys, team memberships, and team DSR summaries. |
| **`dev1`** | **Developer** | Assigned to Checkout API and Mobile App. Tests Kanban boards, moves tickets to Resolved (triggers auto-DSR), and edits DSR sheets. |
| **`dev2`** | **Developer** | Assigned to Mobile App and Billing Portal. Test product isolation boundaries. |
| **`support`**| **Support** | Triages CS Hub feedback, converts customer complaints into tickets, tests support workflows. |
| **`viewer`** | **Viewer** | Read-only stakeholder view for executives and external auditors. |

---

## 🔌 Ingestion API Reference

External services, backend workers, and client applications authenticate using product-scoped API keys passed in the `Authorization` header:

```http
Authorization: Bearer <YOUR_PRODUCT_API_KEY>
```

### 1. Ingest Error Occurrence
Capture unhandled exceptions and runtime errors from your backend or frontend apps.

```bash
curl -X POST http://localhost:8010/api/v1/errors/capture/ \
  -H "Authorization: Bearer <API_KEY>" \
  -H "Content-Type: application/json" \
  -d '{
    "message": "PaymentIntent requires_payment_method: Customer card was declined",
    "error_type": "StripePaymentError",
    "severity": "critical",
    "stack_trace": "File \"/app/services/billing.py\", line 142, in process_charge\n  raise StripePaymentError(\"Card declined\")",
    "culprit": "services/billing.py:142",
    "environment": "production",
    "release": "1.4.0",
    "metadata": {
      "user_id": "usr_9912",
      "cart_total": 84.50
    }
  }'
```

### 2. Submit Customer Feedback / Survey
Ingest CSAT ratings, NPS responses, or bug reports directly into the CS Hub.

```bash
curl -X POST http://localhost:8010/api/v1/feedback/ \
  -H "Authorization: Bearer <API_KEY>" \
  -H "Content-Type: application/json" \
  -d '{
    "customer_email": "jane.doe@example.com",
    "rating": 2,
    "category": "bug",
    "comment": "The checkout page gave me an error after entering my billing address."
  }'
```

### 3. Create a Ticket Programmatically
Create a tracked engineering issue from third-party systems (e.g. CI/CD pipelines, monitoring alerts).

```bash
curl -X POST http://localhost:8010/api/v1/tickets/ \
  -H "Authorization: Bearer <API_KEY>" \
  -H "Content-Type: application/json" \
  -d '{
    "title": "Database connection pool exhausted during nightly sync",
    "ticket_type": "bug",
    "priority": "high",
    "description": "Connection pool reached maximum threshold of 50 connections."
  }'
```

### 4. Update Ticket Status
Update progress or close out tickets from automated deployment pipelines.

```bash
curl -X PATCH http://localhost:8010/api/v1/tickets/42/status/ \
  -H "Authorization: Bearer <API_KEY>" \
  -H "Content-Type: application/json" \
  -d '{
    "status": "resolved"
  }'
```

---

## ⚙️ Management Commands

### `evaluate_rules`
Evaluates configured threshold rules against recent `ErrorGroup` frequency to automatically file tickets. Designed to be run periodically via cron (e.g. every 5 minutes):

```bash
# Execute evaluation and create tickets
python manage.py evaluate_rules

# Dry-run mode: prints evaluations without modifying data
python manage.py evaluate_rules --dry-run
```

### `send_attendance_reminders`
Reminds people to check in (a few minutes after their shift starts) and to check out (after it ends). Only people who punched in the last 30 days are nudged, never on weekends, holidays or approved leave, and each person gets each reminder at most once a day. People can switch either kind off under Profile → Notifications. Run it from cron every 5 to 10 minutes:

```bash
python manage.py send_attendance_reminders [--dry-run]
```

### `notify_todos`, `fix_dsr_hours`
`notify_todos` sends one reminder a day about overdue to-dos (run it every morning). `fix_dsr_hours [--dry-run]` caps old auto-logged DSR rows that show more than one working day of hours.

### `seed_data`
Resets the database and populates high-fidelity sample data across all entities:

```bash
python manage.py seed_data
```

---

## 🧪 Testing

```bash
python manage.py test apps            # whole suite, about 3.5 minutes
python manage.py test apps.tickets    # one app
python manage.py check                # expect only staticfiles.W004
```

One test (`test_signup_creates_user`) fails on a clean checkout because self-serve signup does not exist. It is not a regression.

## 📁 Repository layout

```text
apps/        accounts, tickets, errors, products, dsr, feedback, automation, ingestion,
             attendance, leave, payroll, notifications, presence, dashboards, webapi, serop, core
core/        settings, urls, asgi (HTTP + WebSockets), wsgi
docs/        running the project, feature guide, how-tos, live presence
CHANGELOG.md the in-app "What's new" reads this file
```

## 📚 Documentation

| Where | What |
| :--- | :--- |
| [docs/running-the-project.md](docs/running-the-project.md) | Install, run, configure, schedule jobs, Docker, deploy, troubleshoot |
| [docs/live-presence.md](docs/live-presence.md) | Who is online: the heartbeat, its cost, the optional socket |
| [docs/feature-guide.md](docs/feature-guide.md) | What was added, when and why |
| [docs/guides/](docs/guides/README.md) | How-tos for the people using the app |
| [crm_api.md](crm_api.md) | The web API plan |
| [CHANGELOG.md](CHANGELOG.md) | Every release; also feeds the in-app **What's new** |
| [CLAUDE.md](CLAUDE.md), [AGENTS.md](AGENTS.md) | How the code is organised and its rules |

## 📄 License

MIT. Use, change and share it.

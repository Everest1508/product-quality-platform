# CRM API plan (for a separate React frontend)

Status: **sign-in (1.90.0), tickets (1.91.0 read, 1.92.0 changes) home, products, errors, search and notifications (1.93.0), team, profile, to-dos and reports (1.94.0), and leads, surveys, automation rules and costing (1.95.0) are built in `apps/webapi/`; the rest is a plan.** This file is the contract we build the backend to. `API.md` documents the CardSnap
mobile API that already exists; this one is about the team web app.

## Where we are

- The CRM is server-rendered Django. About **330 routes** serve HTML or redirects (forms, htmx fragments). Only about
  **35** return JSON: ingestion (`/api/v1/errors|feedback|tickets`), DSR (`/api/v1/dsr/...`), Serop (`/api/serop/...`),
  CardSnap (`/api/app-auth/...`), `version`, `changelog`.
- None of those JSON APIs suit a React app. Each uses a different credential: a per-product API key, a DSR token, a
  Serop bearer token, or the CardSnap app JWT. Team members sign in with a **session cookie** and CSRF.
- The rules that matter live in two places and must not be copied into React:
  - **Access:** `apps/products/access.py` (`accessible_products`, `require_*_access`) and `CompanyMemberRequiredMixin` /
    `CompanyAdminRequiredMixin`.
  - **Business logic:** each app's `service.py` (attendance, leave, payroll, expenses, leads, costing, dsr,
    notifications, dashboards). Several apps still keep logic in views, and those parts need extracting first.

## Recommendation

1. **Keep Django as the backend and add a new versioned API at `/api/web/v1/`.** Do not touch the existing `/api/v1`
   (SDKs depend on it). Build it with DRF, which is already installed.
2. **Migrate module by module (strangler).** The server-rendered pages keep working while React takes over one area
   at a time. Do not freeze the old UI waiting for a big bang.
3. **A thin API layer over services, never a copy.** Each endpoint calls the same `service.py` function and the same
   `accessible_*` / `require_*` helpers as the HTML view. Where a view holds logic, move it into `service.py` in the same
   change, so HTML and API share one code path. This is what keeps the two layers from drifting apart.
4. **Sign-in: same parent domain + session cookie.** Example: `app.example.com` (React) and `api.example.com` (Django),
   `SESSION_COOKIE_DOMAIN=.example.com`, `SameSite=Lax`, CSRF token header. This is the simplest and safest, and keeps
   the middleware that sets `request.company` working unchanged. If they must be on different sites, use short-lived access
   JWT plus refresh (the CardSnap pattern in `apps/appauth/service.py`) and send the active company in a header.
5. **Generate the contract.** Add `drf-spectacular` for OpenAPI and generate the TypeScript client from it
   (`openapi-typescript` + `TanStack Query`). Then this file is the plan and the schema is the truth.
6. **Start with the read-heavy modules** (dashboard, tickets, products, errors). Payroll and attendance come last: they have
   the most rules and the highest cost of a mistake.

Not recommended: GraphQL (a lot of new machinery for no gain here), or rewriting the logic in Node.

## Conventions (every endpoint)

- **Base:** `/api/web/v1/`, JSON in and out, snake_case, ids are the database id (ticket also has `key` like `AUM-014`).
- **Auth:** session cookie (or bearer, see above). `401` signed out; `403` signed in but not allowed; `404` (not 403)
  where the web UI already hides existence (e.g. someone else's payslip, a product you cannot access).
- **Company:** the active company comes from the session, as today. `POST /session/company/` switches it. Every query
  filters by company.
- **Errors:** `{"code": "snake_case", "message": "plain words"}`, same shape as `API.md`. Validation errors add
  `"fields": {"name": ["..."]}`. No stack traces.
- **Lists:** `?page=` and `?per_page=` (10, 20, 50, 100, same as the UI), returns
  `{"results": [...], "count": n, "page": n, "pages": n}`. Counts follow the existing "open" rules in `CLAUDE.md`.
- **Filters and sort:** query params named as the HTML filters are today: `?sort=-created` (not `ordering`).
- **Mutations:** `POST` create, `PATCH` update, `DELETE` remove, `POST .../<action>/` for state changes (as the web
  routes do). Each mutation still calls `log_activity`, the Discord notify helpers and `notifications.service.notify`
  exactly as the view does. The API must not skip side effects.
- **Dates:** ISO 8601 with offset. Day boundaries use `Asia/Kolkata` on the server, never the browser clock.
- **Money:** decimals as **strings** (`"1234.50"`), never floats.
- **Rate limits:** `anon` 20/min, `user` 600/min, writes 120/min (DRF throttles).
- **CORS:** only the React origin, with credentials. Never `*` with credentials.
- **Files:** uploads go through `multipart/form-data`. Downloads (CSV, Excel, PDF) stay as plain GET links.
- **Realtime:** `/ws/presence/` and `/ws/inbox/` already exist. Cookie sockets only work on the same parent domain; for
  other origins, accept `?token=` as `/ws/inbox/` does.

## As built (sign-in)

- Signed out is `401 not_authenticated` (`no_workspace` for someone just removed from every team). `403 csrf_failed` means reload
  the token and retry; it is not "no access". Every write needs `X-CSRFToken`; the token **changes at login**, so read the cookie each time.
- `GET /session/` sets the `csrftoken` cookie even on 401. Call it before the first login.
- Failed login is never 401/403: `400 invalid_credentials`, `400 no_workspace`, `400 invalid` (+ `fields`),
  `429 too_many_attempts`. The general limit answers `429 rate_limited` with `Retry-After`.
- Signed-out limits count by `REMOTE_ADDR` (never `X-Forwarded-For`).
- With no company chosen, the active one is the most recently joined.
- Nothing under `/api/web/` redirects or answers HTML, including unknown paths and a missing final slash (404).

## As built (tickets)

- List filters: `q`, `status`, `priority`, `type`, `product` (id), `assigned` (`me`, `unassigned`, user id), `overdue`
  (any non-empty value is on), `sort` (`created|updated|priority|status|title`, `-` reverses; default `-created`),
  `page`, `per_page` (10, 20, 50, 100; default 20). The rules are `apps/tickets/queries.py`, shared with the HTML pages.
- Wrong values never fail: unknown status/priority/type/product/assignee match nothing; unknown sort or page size use the
  default; a non-numeric page is page 1, one out of range is the last.
- `q` matches part of the title, or a key: `AUM-014`/`aum14`/`aum 14` (that ticket only), `AUM` (the product's tickets),
  `#12` (a ticket with no product). `AUM-` and `014` are title text only.
- Priority sorts by rank, status by workflow order, `-id` breaks ties.
- `GET /tickets/<id>/` marks the ticket read (as the HTML page does). The list and comments do not.
- `linked_error_group` and `milestone` are `null` when their product is not one the person can open.
- `tickets/filters/` assignees: people who can open a product the viewer can open, plus assignees of visible tickets.
- Descriptions and comments are plain text. Mentions are `@username` in the body, listed in `mentions`.
- Comments are paged, 100 a page. A signed-in person with no company gets `403 no_company`.

**Changes (1.92.0).** The side effects live in `apps/tickets/service.py`, shared with the HTML pages.
- `POST /tickets/` `{title, description?, type=bug, priority=medium, product?, assignees?, deadline?}` -> 201 ticket + `warning`
  (company members who cannot open the product are left out and named there, as on the HTML form).
- `PATCH /tickets/<id>/` any of `title, description, type, priority, assignees, deadline`. `status` and `product` are refused:
  status has its own endpoint (so its side effects always run) and a ticket cannot change product.
- `POST .../status/ {status}`, `/priority/ {priority}`, `/assign/ {assignees}`, `/deadline/ {deadline|null}`: sending the
  current value does nothing. A bad status is `400 invalid_status`. These and PATCH answer the list item + `warning`.
- `/assign/` and PATCH accept only people who can open the ticket, plus current assignees. `/assign/` also moves
  open -> assigned and back; PATCH does not (as the HTML edit page).
- `POST .../follow/ {following}` (not a toggle), `POST .../comments/ {body}` -> 201 comment.
- `DELETE /tickets/<id>/` 204; `POST /tickets/bulk-delete/ {ids}` (max 100) -> `{deleted}`. Owners and admins, or the
  creator (`can_delete` on the detail).
- `GET /tickets/people/?product=<id>` who can be assigned or mentioned.
- **Any role that can open a ticket, viewers included, can change it** (today's rule). Deadlines: years 1970 to 9000.

## As built (home, products, errors, search, notifications)

All of these need a company (`403 no_company`). Anything in a product you cannot open, or another company's, is `404`.
`meta/` also returns `error_statuses`, `error_severities` and `notification_kinds`.

- **`GET home/`** is what the HTML Home shows. `admin` is `null` unless you are an owner or admin. **No pay is sent.**
  Not here yet: to-dos (batch 5), DSR entry (7), punching in and approving (7 and 8). Like the page, opening it can add
  a once-a-day reminder to the bell.
- **`GET products/`** (`q`, `sort` = `name|created|versions` with `-`, `page`, `per_page`) rows with health, counts and a
  7-day error series; `summary` covers every product you can open. **`GET products/<id>/`** adds versions, milestones,
  stage, dates, lead. Never sent: API keys, Discord webhook, hosting, who has access. **Read only.**
- **`GET errors/`** (`q`, `status`, `severity`, `product`, `regressed=1`, `sort` = `last_seen|severity|count|title` with
  `-`, default `-last_seen`; plain `severity` is worst first). A product's errors are `?product=`. Rules are
  `apps/errors/queries.py`, shared with the HTML pages. Wrong values match nothing.
- **`GET errors/<id>/`** marks it read (do not prefetch). `daily` is 30 days here, 14 in lists.
  **`GET errors/<id>/occurrences/`** 50 a page, newest first; stack traces are plain text. Raw payloads are never sent.
- **Error changes** (`apps/errors/service.py`, shared with the HTML pages): `POST .../status/ {status}`
  (`400 invalid_status`), `.../resolve/`, `.../ignore/` answer the list item; repeating one does nothing. Resolve and
  ignore write their own history events, so use them for those buttons. `.../convert-to-ticket/` -> `201` ticket, a
  **new one every call**. `DELETE errors/<id>/` 204, owners and admins only. Any role that can open an error, viewers
  included, can change its status or convert it (today's rule).
- **`GET search/?q=`** is the top bar's search. Each group has `kind`; each item has `id` (`null` for pages). `url` is
  the current website's path, so React should route by `kind` + `id` (pages: map the `url`). Tickets are not offered
  (as on the website); use `tickets/?q=`.
- **Notifications:** `GET notifications/` (`filter=unread`, `kind`, `page`, `per_page`) with `unread`;
  `POST notifications/<id>/read/` and `read-all/` -> `{unread}`. `url` is a current-website path.
- **Not built:** creating or editing products (and versions, access, API keys, milestones), creating an error by hand,
  browser push sign-up, and the sidebar's unread ticket and error counts.

## As built (team, profile, to-dos, reports)

All need a company. `403 forbidden` means your role may not do it; the `message` says why.

- **Team.** `GET team/` (`q`, `role`, `sort` = `name|role|joined` with `-`, default `-role` = owner first; paged) with
  `role_counts` and `can_manage`. `id` is the **membership id** (paths); `user_id` is for assignees. `email` and
  `discord_id` are `null` unless you are an owner, admin or that person; only owners and admins can search by email.
  `GET team/<id>/` adds their open tickets **that you can open** and counts.
- **Team changes, owners and admins:** `POST team/` `{username, email, password, role, first_name?, last_name?}` -> 201;
  `PATCH team/<id>/` (only what changes: names, email, discord_id, role, is_leave_approver, late_exempt);
  `DELETE team/<id>/` 204 (open tickets lose them, off payroll from today). **The owner cannot be edited or removed
  here**, nobody removes themselves, and the owner role cannot be given. Field errors are the website's, in `fields`.
  There is no password reset or change endpoint (the website has none).
- **Profile.** `GET/PATCH profile/` (names, email, discord_id; never the username). An email another account uses is
  refused. `GET profile/notifications/`, `POST {kind, enabled}` -> the full list. `GET profile/apps/`,
  `DELETE profile/apps/<id>/` signs that app out.
- **To-dos** are private to you, from every workspace, as on Home. `GET todos/` (already sorted), `POST todos/`
  `{text, priority? 1-3, due?}`, `POST todos/<id>/done/` `{done, hours?}` (**sets, not a toggle**; `hours` like
  `1h 30m`, 0 to 24, goes on today's DSR in the current workspace; the current state again changes nothing; reopening removes only today's DSR row, and earlier days' rows never change),
  `DELETE todos/<id>/`, `POST todos/clear-done/` -> `{deleted}`.
- **Reports, owners and admins.** `GET reports/` catalogue, groups, periods. `GET reports/<key>/` (`period` or
  `start`+`end`, `product`, `person`): `columns`, `rows` of ready-to-show text (first 500; `total` is all),
  `numeric_columns`, `kpis`, filter choices. Wrong filter values are ignored, as on the website. Downloads:
  `?export=csv|xlsx` (not `format`) as a plain link.
- **Not built:** creating a company, the SDK guide text, the activity summary and audit log pages (the audit log is
  also a report), dashboards per product.

## As built (leads, surveys, automation rules, costing)

All need a company. `meta/` also has `lead_statuses`, `survey_types`, `survey_statuses`, `rule_triggers`,
`rule_actions` (rule severities are `error_severities` plus blank for any). Money is decimal text.

- **Leads, owners and admins.** `GET leads/` = `{columns: [{value, label, count, total}], leads}`; `POST leads/`
  `{full_name, details, ...}` 201; `GET leads/<id>/` = `{lead, logs, log_kinds}`; `DELETE` 204.
  `POST .../status/` `{status, reason, amount?}` (reason always; amount for `quote_sent` and `won`),
  `.../log/` `{kind, title, text}` (answers the detail), `.../convert/` (won, once), `.../promote/` (form post to board).
  `409 conflict` when the lead's state does not allow it. `GET leads/website/` is the paged list of every lead and
  form post with the secret `webhook_url`; `POST leads/rotate/` replaces it. Opening the board or that list marks
  new-lead notifications read. There is no lead edit (the website has none).
- **Surveys** (products you can open; others are 404). `GET/POST feedback/` (`q`, `status`, `type`, `sort`, paged),
  `GET/DELETE feedback/<id>/` (`average`, `nps`, `distribution`, newest 50 `responses`),
  `POST feedback/<id>/status/` `{status}` (**not** `toggle/`), `GET feedback/cs-hub/`. `public_url` is the website's
  answer page (active surveys only); **there is no public JSON answer endpoint**. No survey edit.
- **Rules** (products you can open). `GET/POST automation/rules/` (`q`, `trigger`, `active`, `sort`, paged, with
  `recent_logs`), `GET/PATCH/DELETE automation/rules/<id>/`, `POST .../toggle/` `{is_active}` (**sets**).
  `product: null` (every product) is for owners and admins only. `window_minutes` 1 to 525600.
- **Costing, owners and admins.** `GET/POST costing/`, `GET/PATCH/DELETE costing/<id>/` = `{id, inputs, result}`,
  `POST costing/calc/` (result only, nothing saved), `POST costing/<id>/duplicate/`, `GET costing/<id>/quote/`
  (the only client-safe view). Inputs outside 0.01 to 10,000,000,000 count as 0; day counts are whole, 0 to 36500.

## As built (DSR, leave, expenses)

All need a company. `meta/` also has `dsr_categories`, `dsr_statuses`, `leave_statuses`, `expense_categories`.
Hours, days and money are decimal text.

- **DSR.** `GET dsr/?date=&user_id=` = `{date, person, can_edit, locked_reason, entries, total_hours, today_work, team}`;
  `POST dsr/` `{task_name, hours: "1h 30m", product?, category?, status?, notes?, date?, user_id?}` 201;
  `PATCH` (only what changes) / `DELETE dsr/<id>/`. Use each entry's `can_edit`. `GET dsr/log/` (`range` today,
  yesterday, 7d, 30d, or `date`, or `from`/`to` up to a year; `user_id` an id or `all`; `q`; `export=csv`; 500 rows).
  `GET dsr/suggestions/?date=`, `POST .../add/` `{ticket_id, hours}`, `POST .../add-all/` (today).
  `user_id` and `team` are for owners and admins. Today is open to all, earlier days to owners and admins, future
  days to nobody (403).
- **Leave.** `GET leave/?year=` = `{year, can_approve, balances, requests}` (the balances list is also the leave
  types to apply for); `POST leave/` and `POST leave/preview/` `{policy_id, start_date, end_date, is_half_day,
  reason}`; `POST leave/<id>/cancel/` (own, pending). Approvers: `GET leave/approvals/?status=` (paged, `auto` split
  and clash), `POST leave/<id>/approve/` (all optional; `split_mode: "manual"` with `paid_days`, `unpaid_days`),
  `POST .../reject/` `{note}`. An already decided request is `409 conflict`. `GET leave/calendar/?month=` (everyone;
  `policy` blank unless approver). Owners and admins: `GET/POST leave/policies/`, `PATCH leave/policies/<id>/`
  (there is no delete, as on the website).
- **Expenses, owners and admins.** `GET expenses/?month=&category=&paid_by=&q=` (`month` is a pay cycle or `all`;
  with `results` at most 200, totals, `to_pay`, `months`, `people`); `POST` 201; `GET expenses/<id>/` =
  `{expense, comments}`; `PATCH`, `DELETE`; `POST .../salary/` `{to_salary}` and `.../repaid/` `{repaid}` (**set**);
  `POST .../comments/` `{body}` (answers the detail), `DELETE .../comments/<cid>/` (own only);
  `POST expenses/salary-all/` `{paid_by, mode: salary|direct, month?, category?, q?}` = `{count}`;
  `GET expenses/export/` (**not** `export.csv`). A row on a payslip is frozen (409).

## As built (attendance, payroll)

All need a company. `meta/` also has `correction_statuses`. Money and pay day counts are decimal text.
Datetimes come back as ISO; **send** them as `YYYY-MM-DDTHH:MM` office time.

- **My attendance.** `GET attendance/me/?month=` (`user_id` for owners and admins; read only then) = `{month, person,
  shift, today, can_punch, is_off_today, day_ends_at, missing_checkouts, records, summary, week, week_total,
  corrections}`. `POST attendance/punch/` `{notes?}` = `{action, message, today}`.
- **Team, owners and admins.** `GET attendance/team/?date=`, `GET attendance/team/week/?date=`,
  `GET attendance/timesheet/?month=` (`export=csv`), `GET attendance/timesheet/<user>/?month=`,
  `PUT attendance/weekly-off/` `{days}`. `POST attendance/records/` `{user_id, date, check_in, check_out?, notes}`
  201 (`notes` required; a day that has a record is `409`), `GET/PATCH attendance/records/<id>/` (only what is sent
  changes; a blank time clears it).
- **Corrections.** `GET attendance/corrections/` = `{can_review, max_age_days, mine, pending, decided}`;
  `POST` `{date, check_in: "HH:MM", check_out, out_next_day, reason}`; `.../<id>/cancel/` (own);
  `.../approve|reject/` `{note?}` (owners and admins; your own is `403` while another can decide; a decided one `409`).
- **Payroll, owners and admins.** `GET payroll/runs/` (with `cycles`), `GET payroll/preview/?month=` (saves nothing),
  **`POST payroll/runs/` `{month}`** creates or replaces payslips (not `POST preview/`; future cycles refused, locked
  `409`), `GET payroll/runs/<id>/` (`export=csv`; `stale` per slip), `POST .../lock/` `{locked}` (**sets**),
  `GET/DELETE payroll/payslips/<id>/` (delete: open runs only), `GET/POST payroll/holidays/`,
  `DELETE payroll/holidays/<id>/`, `GET payroll/profiles/`, **`POST payroll/profiles/`** `{user_id, ...}` (not
  PATCH; what is left out keeps its value; same `effective_from` edits, a new one is a raise).
- **Everyone.** `GET payroll/me/`, `GET payroll/me/<id>/` (`404` for anyone else's).

## As built (settings, servers, CardSnap admin)

- **Main company only** (`app-users/…`, `settings/email/…`): owners and admins of the company in `PLATFORM_COMPANY_ID`. With it unset: superusers, plus owners and admins while there is only one company. Everyone else gets 403, other companies' owners too (there is no per-company data, so no 404). `session/` has `platform_admin`: show those screens only when true. Every response is `Cache-Control: no-store`.
- `app-users/`: `{results, stats, count, page, pages}`. `app-users/<uuid>/`: `{user, sessions, events, card_count}`. `POST app-users/<uuid>/<action>/` (revoke takes `reason`) returns the user; purge is 204; revoke, restore or delete on a deleted user is 409. CSV at `app-users/export/`.
- `app-users/cards/`: one shape for both views (`view`, `users`, `cards`, `stats`, `sort`, `owners`, `exhibitions`, paging). `cards/<uuid>/` is flat, with `notes` and `other_cards`. List, search, detail and export each write an access-log row.
- `app-users/scan-quality/`: `view` is `one` (`rows`, `scans`, `rate`, `per_version`) or `compare` (`compare_rows`, `a_*`, `b_*`). `confidence` is 0 to 1.
- `settings/email/`: GET, PUT, DELETE. `api_key` is never returned. Blank keeps the saved key only while `api_url` is unchanged. `POST settings/email/test/` mails the signed-in person; failure is 400 `test_failed` with the reason.
- `servers/`: owners and admins of the current company (any company). `password` is write-only; only `has_password` comes back.

## As built (products, projects, dashboards, setup)

- **Products:** `POST products/`, `PATCH|DELETE products/<id>/`, `GET products/<id>/settings/` (the edit form, with the webhook), `products/key-suggestion/`: owners and admins. `meta/` has `product_icons`, `product_environments`, `project_stages`. Milestone fields are `name` and `target_date`.
- **Anyone who can open the product:** `versions/` and `milestones/` (as on the website, viewers included).
- **`access/`** (owners, admins): GET, `POST {user_id}`, `DELETE access/<user_id>/`. **`hosting/`** (owners, admins): GET, PATCH `{server_id, server_path}`; null clears.
- **`api-keys/`** (owners, admins, developers): the raw `key` is in the create and rotate answers only; these responses are `no-store`. Rotating a key that no longer works is 409. The website also shows key names to other roles; the API does not.
- **Projects:** `projects/` (board; `POST` for owners and admins), `products/<id>/lifecycle/`, `stage/`, `project/` (GET, PATCH keeps what is not sent), `log/`, `crunch/`, `POST crunch/<id>/done/`. Reading needs the product; changing needs `can_work` (lead, Pod, owner, admin), else 403.
- `dashboards/product/<id>/`, `dashboards/summary/` (own activity for non-admins; dates are kept between 2000 and a year ahead), `audit/` (owners, admins).
- `POST errors/`: 201 for a new group, 200 when it joined one.
- `POST companies/` (signed in, no company yet; else 409) answers the session. `notifications/push/` (GET the key; `subscribe/`, `unsubscribe/` are 204), `presence/beat/`, `version/`, `changelog/`.

## As built (permissions and the last gaps, 1.100.0)

Found by comparing the website with this API, which the endpoint map had not covered.

- **Permissions:** `session/` has `permissions` (company-wide flags, null with no company) next to `platform_admin`; `products/<id>/` has `permissions {can_manage, can_manage_keys, can_work}`. Per-item rights stay on the item (`can_edit`, `can_delete`, `can_decide`...). A test checks the website and API admit the same roles, and that each flag matches what the server allows.
- `badges/` (the sidebar counts), `POST notifications/mark-read/ {kind: ticket|error, ids}` (at most 500), `is_unread` on ticket list rows.
- `products/<id>/api-docs/` (anyone with the product; key names are only in `api-keys/`), `profile/sdk-guide/`.
- `?product=<id>` on `feedback/` and `automation/rules/`.
- `home/` has `quote` and `greetings`; `home/quote/?current=`. `dsr/` and `dsr/log/` have `summary_text`.
- Still on the website only: answering a public survey.

## Production settings the React app needs

**Recommended: one origin.** The web server serves React at `/` and forwards `/api/` to Django. No CORS, no shared cookies,
the same shape as the Vite proxy. Set: `DJANGO_ALLOWED_HOSTS` (add the host, and the proxy must pass `Host` through),
`CSRF_TRUSTED_ORIGINS` (add `https://<host>`), `DJANGO_BEHIND_HTTPS_PROXY=1`, `DJANGO_DEBUG=False` with real secret keys, and
secure cookies (`SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE`: not set in settings today).

**Two hosts under one parent domain** needs the above plus `SESSION_COOKIE_DOMAIN` and `CSRF_COOKIE_DOMAIN`
(`.example.com`, which shares the cookies with every subdomain), the React origin in `CSRF_TRUSTED_ORIGINS`, and **code**:
today's CORS settings allow any origin without cookies for the Serop and lead paths, and the web API needs exactly one origin
with cookies; the two cannot both be expressed in those settings.

**Either way:** behind a proxy `REMOTE_ADDR` is the proxy, so every visitor shares one signed-out allowance (20/min) and one
login-failure allowance (30 per 15 min). The server must be given the real client address by a proxy it trusts before going live.
Throttle counts are per process; use a shared cache with more than one worker.

## Endpoint map

"From" is the existing web route the endpoint replaces. Everything here is **to build** unless marked *exists*.

### Session and team (`apps/accounts`)
| Endpoint | From |
|---|---|
| *exists* `GET /session/` `{user, company, companies}` (no feature flags yet; `company` is `null` for staff with no company), `POST /session/login/` `{username, password}`, `POST /session/logout/` (204) | `login/`, `logout/` |
| *exists* `POST /session/company/` `{company_id}` | `company/switch/` |
| *exists* `GET /schema/` OpenAPI (signed in), or `manage.py spectacular --file schema.yml` | |
| *exists* `POST /companies/` create (first-run setup) | `company/setup/` |
| *exists* `GET/POST /team/`, `GET/PATCH/DELETE /team/<id>/` (no separate invite path) | `team/...` |
| *exists* `GET/PATCH /profile/`, `GET/POST /profile/notifications/`, `GET /profile/apps/`, `DELETE /profile/apps/<id>/` | `profile/...` |

### Home and reports (`apps/dashboards`, `apps/reports`)
| Endpoint | From |
|---|---|
| *exists* `GET /home/` personal dashboard (`get_personal_dashboard_data`) | `dashboards/` |
| *exists* `GET /dashboards/product/<id>/`, `GET /dashboards/summary/` | `dashboards/product/...`, `reports/` |
| *exists* `GET /audit/` (owners and admins) | `dashboards/audit/` |
| *exists* `GET/POST /todos/`, `POST /todos/<id>/done/`, `DELETE /todos/<id>/`, `POST /todos/clear-done/` | `dashboards/todos/...` |
| *exists* `GET /reports/`, `GET /reports/<key>/` (+ `?export=csv\|xlsx` download) | `reports/...` |
| *exists* `GET /search/?q=` (already scoped by access) | `search/` |

### Products (`apps/products`)
| Endpoint | From |
|---|---|
| *exists* `GET /products/`, `GET /products/<id>/`; *exists* `POST /products/`, `PATCH/DELETE /products/<id>/`, `GET /products/<id>/settings/`, `GET /products/key-suggestion/?name=` | `products/...` |
| *exists* `POST /products/<id>/lifecycle/`, `.../stage/`, `.../project/` | same names |
| *exists* `GET/POST /products/<id>/versions/`, `DELETE .../versions/<v>/` | `versions/...` |
| *exists* `GET/POST/DELETE /products/<id>/access/` (who can see this product) | `access/...` |
| *exists* `GET/POST /products/<id>/api-keys/`, `POST /api-keys/<id>/rotate/`, `POST /api-keys/<id>/revoke/` (raw key shown **once**) | `api-keys/...` |
| *exists* `GET/PATCH /products/<id>/hosting/`, `GET/POST /products/<id>/log/`, `GET/POST /products/<id>/crunch/`, `POST /crunch/<id>/done/` | same names |
| *exists* `GET/POST /products/<id>/milestones/`, `POST /milestones/<id>/toggle/`, `DELETE /milestones/<id>/` | `milestones/...` |
| *exists* `GET/POST /projects/` (project list and mapping) | `products/projects/...` |

### Tickets (`apps/tickets`; the product-scoped lists are the same endpoint with `?product=`)
| Endpoint | From |
|---|---|
| *exists* `GET/POST /tickets/`, `GET /tickets/filters/`, `GET /tickets/people/` | `tickets/`, `list/`, `create/` |
| *exists* `GET/PATCH/DELETE /tickets/<id>/` | `<id>/`, `edit/`, `delete/` |
| *exists* `POST /tickets/<id>/status/`, `/priority/`, `/assign/`, `/deadline/`, `/follow/` | same names |
| *exists* `GET/POST /tickets/<id>/comments/` | `comment/` |
| *exists* `POST /tickets/bulk-delete/` | `bulk-delete/` |
| no board endpoint: the React board asks `GET /tickets/?status=` once per column | `kanban/` |

Rule: every ticket query goes through `accessible_tickets`; every object through `require_ticket_access`. Status changes
call `Ticket.transition_to()` (this also writes the DSR entry).

### Errors, automation, feedback, leads
| Endpoint | From |
|---|---|
| *exists* `GET /errors/`, `GET/DELETE /errors/<id>/`, `GET .../occurrences/`, `POST /errors/<id>/status\|ignore\|resolve\|convert-to-ticket/`; *exists* `POST /errors/` | `errors/...`, `products/<id>/errors/...` |
| *exists* `GET/POST /automation/rules/`, `GET/PATCH/DELETE /automation/rules/<id>/`, `POST .../toggle/` | `automation/...` |
| *exists* `GET/POST /feedback/`, `GET/DELETE /feedback/<id>/`, `POST /feedback/<id>/status/`, `GET /feedback/cs-hub/` | `feedback/...` |
| *not built* public `POST /feedback/respond/<id>/` (the website page `public_url` is used) | `feedback/respond/<id>/` |
| *exists* `GET/POST /leads/`, `GET/DELETE /leads/<id>/`, `POST /leads/<id>/log\|status\|convert\|promote/`, `GET /leads/website/`, `POST /leads/rotate/` | `leads/...` |

### People and time (`attendance`, `leave`, `dsr`, `payroll`, `expenses`)
| Endpoint | From |
|---|---|
| *exists* `GET /attendance/me/`, `POST /attendance/punch/`, `GET /attendance/team/`, `GET /attendance/timesheet/<user>/`, `PUT /attendance/weekly-off/` | `attendance/...` |
| *exists* `GET/POST /attendance/corrections/`, `POST .../<id>/cancel\|approve\|reject/` | `attendance/corrections/...` |
| *exists* `POST /attendance/records/` (add a day), `PATCH /attendance/records/<id>/` | `add/`, `<id>/edit/` |
| *exists* `GET/POST /leave/`, `GET /leave/approvals/`, `POST /leave/preview/`, `POST /leave/<id>/cancel\|approve\|reject/`, `GET /leave/calendar/`, `GET/POST/PATCH /leave/policies/` | `leave/...` |
| *exists* `GET /dsr/?date=`, `POST /dsr/`, `PATCH/DELETE /dsr/<id>/`, `GET /dsr/log/`, `GET /dsr/suggestions/`, `POST /dsr/suggestions/add\|add-all/` | `dsr/...` |
| *exists* `GET/POST /payroll/runs/`, `GET /payroll/preview/`, `GET /payroll/runs/<id>/`, `POST .../lock/`, `GET/DELETE /payroll/payslips/<id>/`, `GET/POST /payroll/holidays/`, `GET/POST /payroll/profiles/` (admin) | `payroll/...` |
| *exists* `GET /payroll/me/`, `GET /payroll/me/<id>/` (member only, **404** for someone else's slip) | `payroll/me/...` |
| *exists* `GET/POST /expenses/`, `POST /expenses/salary-all/`, `GET/PATCH/DELETE /expenses/<id>/`, `POST .../salary\|repaid/`, `GET/POST .../comments/`, `DELETE .../comments/<id>/`, `GET /expenses/export/` | `expenses/...` |

### Costing, notifications, presence, settings
| Endpoint | From |
|---|---|
| *exists* `GET/POST /costing/`, `GET/PATCH/DELETE /costing/<id>/`, `POST .../duplicate/`, `POST /costing/calc/`, `GET .../quote/` | `costing/...` |
| *exists* `GET /notifications/`, `POST /notifications/<id>/read/`, `POST /notifications/read-all/`; *exists* `GET /notifications/push/`, `POST /notifications/push/subscribe\|unsubscribe/` | `notifications/...` |
| *exists* `POST /presence/beat/` (polling fallback) | `presence/beat/` |
| `GET/PUT /settings/email/` (owners and admins; the key is write-only) *exists* | `settings/email/` |
| `GET/POST /servers/`, `DELETE /servers/<id>/` *exists* | `servers/...` |
| `GET /app-users/`, `GET /app-users/<id>/`, `POST .../<id>/revoke\ *exists* |restore\|logout\|delete\|purge/`, `GET /app-users/export/` | `app-users/...` |
| `GET /app-users/cards/` as two views: `?view=users` (one row per person: backup on/off, card count, last backup) and `?view=cards` (filters `user`, `exhibition`, `from`, `to`, `multi=1` for scanned more than once, `q`; `sort` = `-updated` default, `name`, `company`, `owner`, each with `-`; plus the stat tiles `total`, `users_on`, `week`; and the owner and exhibition choices for the filter bar) *exists* | `app-users/cards/` |
| `GET /app-users/scan-quality/` (overview: `version`, `from`, `to`, `mode`, `parser`; compare: `view=compare&a=&b=`; returns tiles, per-field rows with fix rate and average confidence, version choices), `GET /app-users/scan-quality/export/` (CSV of the same view) *exists* | `app-users/scan-quality/` |
| `GET /app-users/cards/<id>/` (card, owner, owner's other card count), `GET /app-users/cards/export/` (CSV of the same filters) *exists* | `app-users/cards/<id>/`, `cards/export.csv` |

The three card endpoints (list, detail and CSV export) each write an `AppCardAccessLog` row (who, whose cards, when, filters). The scan-quality endpoints do not: they return counts only, no card text. The React app must call them like any other: **never cache them client-side across visits**, or the access log undercounts. Cards waiting for erasure (`deletion_requested_at` set) never appear: read through `AppCard.objects.live()`. The card payload carries `scan_count` and `exhibition_name`; the "Merged" badge is `scan_count > 1`.
| *exists* `GET /meta/` ticket statuses, priorities, types and roles. *exists* `GET /version/`, `GET /changelog/` | `api/v1/version\|changelog/` |

Left as they are: `/api/v1/*` (SDK ingestion), `/api/serop/*`, `/oauth/*`, `/api/app-auth/*`, the lead webhook, and the
public CardSnap pages.

## Build order

1. **Foundation:** DRF settings for the web API, session auth + CSRF, CORS, error handler, pagination, throttles,
   `drf-spectacular`, `GET /session/`, `GET /meta/`. One tested example module (tickets read) to fix the pattern.
2. **Core read screens:** home, products, tickets, errors, search, notifications.
3. **Writes for those:** ticket create/edit/status/comment, error actions, product edit, team.
4. **Work modules:** leads, feedback, automation, DSR, leave, expenses, costing.
5. **Money and time last:** attendance, payroll (admin and self-service), app-users, settings.
6. When a module is done in React, the matching HTML routes redirect to it. Delete the old templates only after.

## Tests and safety (required per module)

- A test per endpoint for: signed out (401), wrong role (403), **a user without access to the product cannot read or
  change its tickets/errors/surveys/rules** (the rule in `CLAUDE.md`), another company's ids (404), and the happy path.
- A test that the API and the HTML view produce the same result for the same action (status change, leave split,
  payslip numbers), so a rule change cannot land in only one.
- Mutations must still write the activity log and notifications. Test that the row is written.
- A test fails if a serializer field has no description (the same rule
  `apps/ingestion/docs.py` already enforces).

## Open questions

1. Same parent domain for React and Django (cookie sign-in), or different sites (JWT)? This decides the auth work.
2. Do we keep `htmx` pages alive while React grows, or flip each module and redirect?
3. Is the React app only for the team, or will customers or CardSnap users also use it? That changes which of the
   permission classes we need.
4. Should realtime (inbox, presence, live ticket updates) move to one socket with the same auth as the API?

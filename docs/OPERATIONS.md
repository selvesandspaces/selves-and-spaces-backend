# Operations runbook

Everything needed to deploy, check, monitor and recover the backend.

## 1. Before every launch

```bash
uv run pytest                      # unit + workflow + security tests (no network needed)
uv run python -m scripts.preflight # reads settings and the database; exits 1 on anything that blocks launch
```

`preflight` is read-only. It reports settings that would break a feature (dummy Razorpay,
missing publishable key, empty CORS) and names the SQL file to run for any missing table, column or function.

## 2. Database migrations

Run in the Supabase SQL editor, in order. Every file is safe to re-run.

| File | Adds |
|---|---|
| 001_products.sql | products, images, storage bucket |
| 002_orders.sql | orders, checkouts, delivery status |
| 003_checkout_status.sql | one payment attempt per checkout |
| 004_audit_log.sql | append-only audit trail |
| 005_crm.sql | leads, contacts, therapist assignments, `convert_lead` |
| 006_profiles.sql | client intake fields, staff profiles |
| 007_scheduling.sql | working hours, blocked time, appointments (double-booking constraint) |
| 008_therapy.sql | consultations, assessments, sessions, append-only notes |
| 009_billing.sql | services, invoices, payments, webhook + email logs, invoice functions |
| 010_cases.sql | cases (client journey), consultation recommendation columns, therapy origin tag, `open_case` function |
| 011_case_payments_and_slots.sql | per-step payment (`case_steps`), case therapist and close fields, assessment recommendations, one open case per client and pathway, client double-booking constraint |
| 012_invoice_case_link.sql | an invoice names its case; settle by hand (`pay_invoice_manually`, `waive_invoice`) |
| 013_entitlements.sql | paid = bookable: invoice lines carry category and units, `case_capacity`, booking guard |
| 014_prescriptions.sql | prescriptions and their medicines under a consultation (admin and consultants only) |
| 015_assessment_plan.sql | `cases.assessment_count` (default 3, plus the review), `is_review`, one-unit assessment services, plan-based `case_capacity` and booking guard |
| 016_tasks.sql | staff tasks (own tasks, admin can assign) |
| 017_retention.sql | deletes `audit_log` and `webhook_events` rows older than 90 days (daily `pg_cron` jobs; audit rows still can't be edited or deleted before then) |
| 018_roles_assessments_buffer.sql | renames staff roles (admin, coordinator, consultant, specialist, fellow) in auth app_metadata; assessment coordinator on cases; per-service calendar buffer. Users must sign in again after it runs |
| 019_invoice_counter.sql | invoice numbers restart every year (`INV-<year>-000001`, year in Asia/Kolkata) from a per-year counter instead of one global sequence |
| 020_indexes.sql | indexes on foreign keys and report filters |

**Deploy order:** run 010 and 011 in Supabase **before** deploying the code that uses them. 011 stops with `client_double_bookings_exist` if any client has overlapping appointments; fix those first (the query is at the top of the file).

`supabase/` is listed in `.gitignore`, so these files are **not tracked by git**. Keep a copy somewhere durable.

## 3. Environment variables

| Variable | Required | Notes |
|---|---|---|
| `SUPABASE_URL`, `SUPABASE_SECRET_KEY` | yes | Project Settings > API Keys. The secret key never leaves the server. |
| `SUPABASE_PUBLISHABLE_KEY` | yes | `sb_publishable_...`; used only to verify the current password on a password change. |
| `ENVIRONMENT` | yes | `production` hides the API docs, enforces CORS, adds HSTS, and refuses dummy Razorpay. |
| `CORS_ORIGINS` | production | Comma-separated frontend origins. `*` is rejected. |
| `BUSINESS_TIMEZONE` | no | IANA name, default `Asia/Kolkata`. Working hours and "today" use it; storage is UTC. |
| `BUSINESS_NAME` | no | Printed on invoices and prescriptions. |
| `RAZORPAY_MODE` | yes | `test` or `live`. |
| `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET` | yes | Must match the mode (`rzp_test_` / `rzp_live_`). |
| `RAZORPAY_WEBHOOK_SECRET` | yes | Same string as in Razorpay > Webhooks. |
| `INVOICE_DUE_DAYS` | no | Default 14. |
| `INVOICE_ALLOW_PARTIAL_PAYMENTS` | no | Default true. |
| `REQUIRE_CONFIRMED_EMAIL` | no | Default true. Turn off only while Supabase's "Confirm email" is also off. |
| `LOG_LEVEL`, `LOG_DIR` | no | `LOG_DIR=""` logs to the console only (use this where the disk is ephemeral). |

## 4. Razorpay

- Webhook URL: `https://<host>/webhooks/razorpay`.
- Active events: `payment.captured`, `order.paid`, `payment.failed` (shop checkout only). Razorpay is **not** used for
  service invoices: they are downloaded as a PDF and paid by hand (mark paid / waive). Remove the `payment_link.*`
  events from the webhook in the Razorpay dashboard; the API ignores them.
- Test and live mode have separate keys, webhooks and secrets.

## 5. Health checks

- `GET /healthz`: liveness (no database call). Use it as the host's health-check path.
- `GET /readyz`: readiness; `503` if the database can't be reached. Reveals nothing else.

## 6. Logs and audit

- Console always; with `LOG_DIR` set also `app.log`, `error.log` and `audit.log` (JSON lines, rotated).
- The `audit_log` table is the durable trail: user management, role changes, assignments, appointments,
  session status, clinical notes, invoices and payments. It is append-only (a database trigger blocks edits and deletes).
  Entries hold ids, field names and invoice totals, never clinical text.
- Admin reads of clinical records are recorded as `clinical.read`.
- Query: `GET /admin/audit-log?entity_type=invoice&entity_id=<id>` gives the full history of one record.
- **Not in the table:** shop order and delivery-status changes are written to `audit.log` (the file) only.

## 7. Backups and recovery

- **Database:** use Supabase's backups. Daily backups come with paid plans; point-in-time recovery is an add-on. This is
  the only copy of clinical and financial history, so enable PITR before going live.
- **Files:** product images live in Supabase Storage. Database backups cover the rows that point at the files, not the files
  themselves; back the `product-images` bucket up separately if the images matter.
- **Restore drill:** restore a backup into a scratch project once, point a staging copy of the app at it, and run
  `uv run python -m scripts.preflight`. An untested backup is a hope, not a backup.
- **Secrets:** rotate `SUPABASE_SECRET_KEY`, `RAZORPAY_KEY_SECRET`, `RAZORPAY_WEBHOOK_SECRET` if any
  is ever pasted into chat, a ticket or a log.

## 8. Security posture (what the tests enforce)

- `tests/unit/test_security_matrix.py` walks **every route**: anything not on the short public list must reject a missing or
  invalid token, and the role walls are asserted (admin-only, clinical/billing, intake). Adding a route without auth fails it.
- Authorization is re-read from Supabase on every privileged call, so a deactivated user or revoked role is locked out at once.
- Responses to signed-in users carry `Cache-Control: no-store`; all responses carry `nosniff` / `DENY` / `no-referrer`;
  production adds HSTS.
- There is exactly one admin (the former super admin) (`scripts/create_super_admin.py`). To replace the admin, delete the old auth user, then run the script with the new email; to change only the email, the admin calls `PATCH /users/me` with `email` and `current_password`. Invitations and role changes can never grant it.

## 9. Known limits (decide before relying on them)

- Invoices are not emailed by the app (the `email_status` column is unused); staff download the PDF.
- No rate limiting on the API. Put the host's or a CDN's rate limiting in front of login-adjacent routes.
- No refund endpoint (`refunded` exists as an invoice status only).
- Appointment confirmation / reminder emails are not built yet (there is no email sender in the app).
- Data-protection review (consent records, retention periods, subject access/erasure) for the Digital Personal Data
  Protection Act is a business/legal task, not something the code settles.

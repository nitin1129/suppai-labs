# SuppAI Labs API

Backend for how diagnostic labs join SuppAI, get approved, run their orders, and how members book, pay for and track tests.
Built from *SuppAI Labs Flow v1 (29 Sep 2026)*. FastAPI + MongoDB.

## Run locally

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env            # fill in MONGO_URI, JWT_SECRET, MEMBER_JWT_SECRET at least
python -m scripts.create_admin admin@suppai.in
python -m scripts.seed_catalog
uvicorn app.main:app --reload
```

Interactive docs: http://localhost:8000/docs · Tests (in-memory Mongo, no server needed): `pytest`

## Deploy (VPS with Docker, e.g. Hostinger)

1. **MongoDB:** create an Atlas cluster (it has the replica set that transactions need) and allow the server's IP.
2. **Code and settings** on the server:
   ```bash
   git clone https://github.com/nitin1129/suppai-labs.git && cd suppai-labs
   cp .env.example .env && nano .env
   ```
   Generate each secret with `python3 -c "import secrets; print(secrets.token_urlsafe(48))"`.
   `MEMBER_JWT_SECRET` must be the secret the main SuppAI app signs member tokens with.
   The app refuses to start if either secret is missing or shorter than 32 characters.
3. **Start:** `docker compose up -d --build`, then check `curl localhost:8000/health`.
4. **First-time data:**
   ```bash
   docker compose run --rm api python -m scripts.create_admin admin@suppai.in
   docker compose run --rm api python -m scripts.seed_catalog
   ```
   If this database already ran the earlier version, also run `python -m scripts.upgrade_existing_data` once.
5. **HTTPS:** copy `deploy/nginx.conf` to Nginx, then `certbot --nginx -d labs-api.suppai.in`.
6. **Razorpay webhook:** Dashboard → Webhooks → `https://labs-api.suppai.in/payments/razorpay/webhook`,
   events `payment.captured`, `order.paid`, `refund.processed`, `refund.failed`, secret = `RAZORPAY_WEBHOOK_SECRET`.
7. **Updates:** `git pull && docker compose up -d --build`.

Without Docker: `pip install -r requirements.txt` and run
`uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 2 --proxy-headers` under systemd or supervisor.

## The flow

| Step | Who | Endpoints |
|---|---|---|
| 1. Apply (6-step form, saved as draft) | Lab | `POST /labs/applications` → `PATCH /labs/applications/{id}` → `POST …/documents` → `POST …/submit` |
| 2. Review | Admin | `GET /admin/labs/applications?status=` · `GET …/{id}` · `POST …/{id}/review` · `POST …/{id}/hold` |
| 3. Accept | Admin | `POST /admin/labs/applications/{id}/accept` · `POST …/{id}/resend-invite` |
| 4. Sign in | Lab | `POST /auth/lab/set-password` · `POST /auth/lab/login` |
| 4. Run orders | Lab | `/lab/today` · `/lab/orders?status=&date=&q=` · `PATCH /lab/orders/{id}/status` · `POST /lab/orders/{id}/report` · `POST /lab/orders/{id}/cash-refunded` · `/lab/calendar?month=` · `/lab/leave` · `/lab/reports/summary` |
| 4. Tests & prices | Lab | `GET · POST /lab/tests` · `PATCH /lab/tests/{id}` · `POST /lab/tests/import-catalog` |
| 4. Service settings | Lab | `GET · PATCH /lab/settings` · `PUT /lab/service-areas` · `PUT /lab/opening-hours` |
| 5. Book and pay | Member | `GET /tests?pincode=&date=` · `GET /labs/{id}/slots?date=` · `POST /orders` · `GET /orders/{id}/checkout` · `POST /orders/{id}/payment/verify` |
| 5. Track | Member | `GET /orders` · `GET /orders/{id}` · `GET /orders/{id}/report` · `POST /orders/{id}/cancel` |
| Admin | Admin | `GET /admin/labs` · `POST /admin/labs/{id}/suspend` · `…/activate` · `GET /admin/orders?refund_status=` · `POST /admin/orders/{id}/refund` |
| Payments | Razorpay | `POST /payments/razorpay/webhook` |

### Application statuses

`draft → submitted → under_review → active`, with `on_hold` (lab fixes and resubmits, same reference) and `rejected` (final).
Drafts untouched for 30 days are deleted with their files.

### Order statuses

`received → confirmed → sample_collected → in_lab → result_published`, one step at a time. `cancelled` from any stage before the result.

| Lab moves to | Member sees | Backend also does |
|---|---|---|
| received | Booking placed | Notifies the lab (cash at once; online once paid) |
| confirmed | Booking confirmed | Online orders must be paid first |
| sample_collected | Sample collected | Records collector and time; cash marked paid |
| in_lab | Processing in lab | Starts turnaround clock |
| result_published | Report published | Needs report PDF uploaded first; a published report can be replaced (member is told) |
| cancelled | Cancelled | Frees the slot; paid online → Razorpay refund; paid cash → lab marks the cash refunded |

Every move is written to `order_events` (time + who) and notifies the member.

### Tests & prices

Each lab sells its own tests (`lab_tests`) at its own price. A newly accepted lab starts with the SuppAI catalogue
(`catalog_tests`) and edits prices, switches tests off, or adds its own. Members see each test with every nearby lab
that sells it, cheapest first; use the catalogue codes so the same test lines up across labs.

### Payments

`POST /orders` with `payment_method: online` returns `checkout` options for Razorpay Checkout. After payment the frontend
calls `/orders/{id}/payment/verify`; the webhook confirms it independently. Unpaid online orders are cancelled after
`PAYMENT_WINDOW_MINUTES` and the slot is freed; a payment that arrives after that is refunded automatically.

### Notifications

Queued in `notifications` and sent by a background job in the app by email (SMTP), SMS (MSG91) and WhatsApp (Meta Cloud API).
Unconfigured channels are skipped; failures are retried with backoff. One-time set-password links are removed from the database once sent.

### Slots

Built from the lab's opening hours in 30-minute steps (`SLOT_MINUTES`), up to 60 days ahead, skipping paused dates.
Each slot takes `slot_capacity` bookings (default 5, set by the lab).

## Where this differs from the flow doc

- **No temporary passwords.** Accept creates the login and emails a one-time set-password link (24 h). "New password" is `resend-invite`.
- **Aadhaar:** only the last 4 digits are accepted and stored.
- **Pausing a date** that already has active bookings is refused (409) with the list of those orders.
- **Members can cancel** online only before the sample is collected.
- **Login by email** works only when that email belongs to a single lab login; lab chains sharing an email use usernames.

## Security notes

- Admin and lab tokens are signed with `JWT_SECRET` and this API's issuer; member tokens are verified with `MEMBER_JWT_SECRET`
  and are only ever accepted as members. Tokens without an expiry are refused. Suspended labs lose access immediately.
- Lab APIs take `lab_id` from the token only. Members only see their own orders.
- Logins lock for 15 minutes after 5 wrong passwords (admin and lab), and logins, applications, uploads and bookings are rate-limited per IP.
- Uploads are checked by content (PDF/JPEG/PNG), capped at 10 MB, 15 documents per application and 5 "other" documents.
- KYC files and reports are stored in MongoDB GridFS and open only through signed links that expire in 5 minutes
  (signed with a key derived from, not equal to, `JWT_SECRET`), served with `nosniff`.
- Admin actions, lab setting/price changes, document views and report downloads go to `audit_log`.
- Accept runs in one MongoDB transaction and is guarded against double clicks.

# Run the Fresh Produce API locally

This guide starts the FastAPI service and its planning worker against PostgreSQL with PostGIS. The API needs a database; it does not start with an in-memory/demo database.

## 1. Prerequisites

- Python 3.11 or newer
- PostgreSQL with the PostGIS extension installed
- `psql`
- Optional for shared caching: Redis 7+

On Ubuntu, install the server, client, and PostGIS package with:

```bash
sudo apt update
sudo apt install postgresql postgresql-client postgresql-18-postgis-3
```

The package version above matches Ubuntu 26.04. On another Ubuntu release,
check its PostgreSQL major version with `apt-cache policy postgresql` and install
the matching `postgresql-<version>-postgis-3` package. Confirm the server is
running with `pg_lsclusters` (start it with `sudo pg_ctlcluster <version> main
start` if needed), and verify the client with `psql --version`.

Create a database and user if you do not already have them. For example, from a PostgreSQL administrator session:

```sql
CREATE USER produce WITH PASSWORD 'change-me';
CREATE DATABASE produce OWNER produce;
```

Connect to the new database as a user allowed to install PostGIS, then enable the extension:

```sql
CREATE EXTENSION postgis;
```

## 2. Create the schema

From the project directory, apply the checked-in base schema and the platform operations migration:

```bash
psql "postgresql://produce:change-me@localhost:5432/produce" -f schema.sql
psql "postgresql://produce:change-me@localhost:5432/produce" -f migrations/003_platform_operations.sql
psql "postgresql://produce:change-me@localhost:5432/produce" -f migrations/004_frontend_accounts.sql
psql "postgresql://produce:change-me@localhost:5432/produce" -f migrations/005_customer_address_and_flexible_delivery.sql
psql "postgresql://produce:change-me@localhost:5432/produce" -f migrations/006_automatic_fulfillment.sql
psql "postgresql://produce:change-me@localhost:5432/produce" -f migrations/007_vendor_role_constraint.sql
psql "postgresql://produce:change-me@localhost:5432/produce" -f migrations/008_customer_checkout_fees_and_cod.sql
psql "postgresql://produce:change-me@localhost:5432/produce" -f migrations/009_payments_tracking_notifications.sql
```

`schema.sql` is the current full base schema, including the route-planning and pay/allocation tables. For a database created from an older version of this project, follow the migration sequence in [README.md](README.md), including migrations 001 and 002 as applicable.

If the database already exists, apply the address/order update after loading the environment:

```bash
set -a
source .env
set +a
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f migrations/005_customer_address_and_flexible_delivery.sql
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f migrations/006_automatic_fulfillment.sql
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f migrations/007_vendor_role_constraint.sql
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f migrations/008_customer_checkout_fees_and_cod.sql
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f migrations/009_payments_tracking_notifications.sql
```

## 3. Configure and install

Create a virtual environment, install dependencies, and configure the connection settings:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
test -f .env || cp .env.example .env
```

Edit `.env` and set `DATABASE_URL` and a private `API_KEY`. Load those values in the current shell before starting the app:

```bash
set -a
source .env
set +a
```

The API reads environment variables directly; it does not automatically load `.env` files. The local session key stays stable across `uvicorn --reload`; use a private `SESSION_SECRET` in production.

## 4. Start the app and set up its first owner

Start the API and planning worker in separate terminals:

```bash
uvicorn app.main:app --reload
python -m app.worker
```

Open <http://127.0.0.1:8000/ui>. Customers can browse without signing in, then create an account or sign in with email and phone to place an order. In local development, the one-time sign-in code is printed in the API terminal.

Open <http://127.0.0.1:8000/ui/setup> once to create the first platform owner. In production, set a private `OWNER_SETUP_KEY` in the environment before opening setup; the first owner must enter it. After setup, this page redirects to sign-in and cannot create another owner. The operations dashboard can create farms and team accounts. Farmers and vendors manage their own available stock and prices from the farm dashboard. Checkout reserves matching stock from the database and confirms the supply automatically; vendors do not need to approve each order. The route worker plans delivery and sends an accept/decline offer to the selected driver. If that driver declines, the app automatically tries another active driver. Keep the API and worker running for the full flow.

Customers can type an address and choose **Find address**, or share a browser location pin. The checkout now shows a specific error when lookup fails and updates the cost/ETA estimate after it finds a point. Browser GPS requires the customer to allow location and the page to be served over HTTPS; `http://localhost` is allowed for local development. For a public site, configure TLS at the reverse proxy/load balancer and set `APP_ENV=production`.

Address lookup is disabled until an operator configures a provider in `.env`. The adapter supports common response shapes from Nominatim/GeoJSON and Google Geocoding. Set `GEOCODER_URL`, `GEOCODER_USER_AGENT`, and, as needed, `GEOCODER_QUERY_PARAM`, `GEOCODER_API_KEY`, `GEOCODER_API_KEY_PARAM`, `GEOCODER_API_KEY_HEADER`, `GEOCODER_COUNTRY_CODE`, and the format/limit parameter overrides documented in `.env.example`. For reverse lookup, set `GEOCODER_REVERSE_URL` if the provider has a separate endpoint; for example, Nominatim uses `/reverse` while `/search` is used for address lookup. Restart the API after editing `.env`. For a local experiment, you can use the public OpenStreetMap Nominatim endpoints with a truthful identifying User-Agent and contact address, but its public server limits the whole app to at most one request per second and disallows autocomplete; it is not suitable for a large multi-user production site. Choose a paid/managed geocoder or host one for production. The API caches successful lookups in-process for 24 hours; that reduces repeated lookups within a process but is not a shared cache across multiple API workers.

For Google Geocoding v3, configure `GEOCODER_URL=https://maps.googleapis.com/maps/api/geocode/json`, `GEOCODER_QUERY_PARAM=address`, `GEOCODER_FORMAT_PARAM=`, `GEOCODER_LIMIT_PARAM=`, `GEOCODER_REVERSE_QUERY_PARAM=latlng`, `GEOCODER_API_KEY_PARAM=key`, and put the key in `GEOCODER_API_KEY`. Keep that key in the server `.env`, restrict it to the needed API, and do not put it in browser code. Google requires billing and an API key for Geocoding requests. For Mapbox Geocoding v5, use `GEOCODER_URL=https://api.mapbox.com/geocoding/v5/mapbox.places/{address}.json`, `GEOCODER_REVERSE_URL=https://api.mapbox.com/geocoding/v5/mapbox.places/{longitude},{latitude}.json`, `GEOCODER_API_KEY_PARAM=access_token`, and `GEOCODER_API_KEY=...`.

For real road-based ETA and route planning, configure `ROUTING_BASE_URL` to an OSRM-compatible service that returns duration and distance matrices. Without it, the app labels its straight-line estimate as a development estimate; do not present that as a production delivery promise. The driver pay offer uses the configured route rate card, not a trained acceptance model. Set `DRIVER_PAY_BASE_CENTS`, `DRIVER_PAY_PER_KM_CENTS`, and `DRIVER_PAY_PER_MINUTE_CENTS` for your market.

Checkout itemizes the produce subtotal, platform fee, and customer delivery/driver fee. Configure `PLATFORM_FEE_FIXED_PAISE` and `PLATFORM_FEE_BPS` (basis points: `100` = 1%) for the platform fee; configure `DELIVERY_BASE_FEE_PAISE` and `DELIVERY_PER_KM_PAISE` for the delivery fee. Defaults keep the platform fee at zero and use the existing delivery rate card. These are INR paise in this UI. The delivery fee is the customer-facing charge; driver compensation is a separately configured operational payout and is not necessarily equal to that charge. Cash on delivery works without a gateway; operations confirms collection after delivery. Online Razorpay checkout appears once matching stock is reserved when `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`, and `RAZORPAY_WEBHOOK_SECRET` are configured. Create Razorpay webhooks for `payment.captured`, `payment.failed`, and `refund.processed` at `https://your-domain/v1/payments/razorpay/webhook`. Start with test keys. A payment is marked paid only after a verified checkout callback or signed webhook reports a captured amount matching the order. Refund status webhooks are recorded; refund initiation and automated cancellation refunds still need an operations workflow.

For shared caching across API processes, run Redis and set `REDIS_URL` (for example `redis://localhost:6379/0`). Redis is optional; the app falls back to PostgreSQL if it is missing or unavailable. Catalog pages and geocoder results use shared cache entries, while order availability and checkout totals continue to read PostgreSQL. Drivers can explicitly start location sharing from an accepted job; customers see recent updates on their own active order page, which polls every 10 seconds. Serve the pages over HTTPS. Keep the planning/notification worker running to process route jobs and queued email/SMS status notifications. Configure SMTP and/or Twilio for delivery; failed notifications retry with backoff.

For a database created from an older schema, apply migrations 005 and 006 after migrations 003 and 004.

For local development, the one-time code is printed in the API terminal. When both providers are configured, the same short-lived code is sent to the registered email and phone. For real delivery, set `APP_ENV=production`, generate a separate `SESSION_SECRET` with `python3 -c 'import secrets; print(secrets.token_urlsafe(48))'`, and configure `SMTP_HOST`, `SMTP_PORT`, `SMTP_FROM`, optional `SMTP_USERNAME`/`SMTP_PASSWORD`, plus `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, and `TWILIO_FROM`. Phone numbers must use international format, e.g. `+911234567890`. Production also requires HTTPS so the session cookie is secure. Do not use development console codes for a public deployment.

If the worker logs a notification delivery failure, the message now includes a safe provider reason (without recipient addresses or credentials). Check the latest delivery attempts in PostgreSQL:

```sql
SELECT id, channel, status, attempts, next_attempt_at, last_error
FROM notification_deliveries
ORDER BY id DESC
LIMIT 20;
```

Common causes are an incorrect SMTP host/port or app password, sender address not verified by the email provider, an invalid customer/vendor phone number, or Twilio trial restrictions. Restart the worker after changing `.env`. Failed deliveries retry automatically with backoff and stop after eight attempts; already failed records need an operator retry process.

If `POST /ui/login` fails with `socket.gaierror` or `No address associated with hostname`, the configured `SMTP_HOST` does not resolve in DNS. Set it to the exact SMTP server hostname from your email provider (for example `smtp.gmail.com` for Gmail), without `https://`, a path, or a placeholder such as `smtp.example.com`; confirm the provider's SMTP port and restart the API. In development, a mail/SMS outage now falls back to printing a one-time code in the API terminal instead of returning a server error. Production sign-in still requires functioning email and SMS delivery.

## 5. Check service health

The API and worker should still be running in the two terminals started above. Open <http://127.0.0.1:8000/docs> for the interactive API, or check database health:

```bash
curl http://127.0.0.1:8000/health
```

The worker is required to process submitted planning jobs. The customer storefront is at <http://127.0.0.1:8000/ui>.

## 6. Try the platform operations endpoints

Set the API key in your shell (replace the example value):

```bash
export API_KEY='replace-with-your-configured-key'
```

Generate reproducible demo farms and offers (products must exist first):

```bash
curl -X POST "http://127.0.0.1:8000/v1/operations/simulations?farms=5&offers_per_farm=3&seed=42" \
  -H "X-API-Key: $API_KEY"
```

Read platform demand and logistics summaries:

```bash
curl "http://127.0.0.1:8000/v1/operations/insights?days=28" \
  -H "X-API-Key: $API_KEY"
```

The simulation route creates data; call it again to create another batch. The insights demand value is a historical baseline, not a trained seasonal forecast. Quality-check, order lifecycle, and photo routes are documented in `/docs` and in [README.md](README.md).

## Troubleshooting

- **Database connection refused:** confirm PostgreSQL is running, the database exists, and `DATABASE_URL` uses the right host/port/user.
- **PostGIS extension missing:** install the PostGIS package for your PostgreSQL version and run `CREATE EXTENSION postgis;` in the target database.
- **API says `API_KEY is not configured`:** load `.env` in that terminal; `.env` is not loaded automatically.
- **Simulator says to add active products:** run the sample `INSERT` above or add products through your database process.
- **Photo form route fails to parse:** reinstall dependencies from `requirements.txt`; it includes `python-multipart`.

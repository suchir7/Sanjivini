# Sanjivini – Geoapify + National Hospital Directory

## Facility lookup architecture

When a patient shares a Telegram location:

1. Sanjivini tries **Geoapify Places first** for live nearby hospitals and clinics.
2. It then queries the imported **National Hospital Directory** in Supabase, including a wider government/public radius.
3. Successful Geoapify results and official-directory results are **merged and deduplicated**.
4. If Geoapify returns zero results or fails, the official directory is used as the fallback.
5. Geoapify results are cached best-effort; cache failures never block the patient response.

This means a facility such as a large private hospital can come from Geoapify when present, while government/PHC/CHC facilities from the official directory are still included.

## Required setup

### Backend `.env`

```env
SUPABASE_URL=...
SUPABASE_ANON_KEY=...
SUPABASE_SERVICE_ROLE_KEY=...
TELEGRAM_BOT_TOKEN=...
GROQ_API_KEY=...
GEMINI_API_KEY=...
GEOAPIFY_API_KEY=...

NEARBY_FACILITY_RADIUS_KM=25
GOVERNMENT_FACILITY_RADIUS_KM=50
GEOAPIFY_PLACES_LIMIT=40
GEOAPIFY_TIMEOUT_SECONDS=10
```

OGD/NHP API credentials are no longer required for runtime facility discovery.

### Supabase

Run the latest facility schema/migration SQL in `supabase/`, including the `ranking_score` column and `nearby_facilities_geo` function.

### Import the official directory

From `backend`:

```powershell
python scripts/import_hospital_directory.py ..\data\hospital_directory.csv --dry-run
python scripts/import_hospital_directory.py ..\data\hospital_directory.csv
```

Expected dry-run count for the supplied directory: **10,843 geocoded records from 30,273 CSV rows**.

### Start backend

```powershell
cd backend
.venv\Scripts\activate
uvicorn app.main:app --reload --port 8000
```

### Start frontend

```powershell
cd frontend
npm install
npm run dev
```

## Geoapify direct diagnostic

```powershell
python -c "import os,requests; from dotenv import load_dotenv; load_dotenv(); k=os.getenv('GEOAPIFY_API_KEY'); url='https://api.geoapify.com/v2/places'; params={'categories':'healthcare.hospital,healthcare.clinic_or_praxis','filter':'circle:78.4867,17.3850,25000','limit':10,'apiKey':k}; r=requests.get(url,params=params,timeout=15); print('STATUS:',r.status_code); print(r.text[:5000])"
```

A `200` with `features` confirms the API key and Places endpoint are working.

## Telegram location test

Send **Share My Location**. The backend should log lines similar to:

```text
Geoapify: HTTP 200, radius=25km
Geoapify: N hospitals/clinics discovered
Facility discovery: Geoapify=OK (N usable)
```

If Geoapify returns nothing/fails:

```text
Facility discovery: Geoapify=EMPTY/FAILED (0 usable)
Facility discovery: using official directory as fallback for Geoapify
```

The Telegram response should contain a combined list with source labels such as `Geoapify live` and `Official directory`.


## WhatsApp / Kapso

Sanjivini now supports WhatsApp as a **transport adapter**, while Telegram and WhatsApp share the same patient, AI, triage, facility, referral and follow-up core.

### Environment

Add these to `backend/.env`:

```env
KAPSO_API_KEY=
KAPSO_PHONE_NUMBER_ID=
KAPSO_WEBHOOK_SECRET=
KAPSO_BASE_URL=https://api.kapso.ai/meta/whatsapp
```

Never expose these values in the frontend or commit `.env`.

### Database migration

Run the additive `supabase/schema.sql` changes in the Supabase SQL Editor. The WhatsApp integration uses:

- `patient_channel_identities` — maps WhatsApp identities to one Sanjivini patient.
- `webhook_events` — idempotency protection for retried webhook deliveries.

Existing tables and data are preserved.

### Run locally

```bash
cd backend
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

Expose the backend through an HTTPS tunnel for local webhook testing (Cloudflare Tunnel is recommended):

```bash
cloudflared tunnel --url http://localhost:8000
```

Register the resulting HTTPS URL in Kapso as:

```text
POST https://YOUR-HOST/api/webhook/whatsapp
```

Subscribe to `whatsapp.message.received`. Kapso v2 webhooks are expected and the parser also tolerates legacy v1 payloads.

### Kapso setup

1. Create/claim the Kapso WhatsApp sandbox or connect a Kapso-managed WhatsApp number.
2. Copy the Kapso API key and WhatsApp Phone Number ID into `.env`.
3. Create a WhatsApp webhook for the phone number.
4. Use `https://YOUR-HOST/api/webhook/whatsapp`.
5. Configure the webhook secret as `KAPSO_WEBHOOK_SECRET`.
6. Subscribe to `whatsapp.message.received`.
7. Send `Hi` from a test WhatsApp account.
8. Verify FastAPI logs and the `patients`, `patient_channel_identities`, `messages` and `webhook_events` records.

Kapso currently documents the default Kapso webhook format as v2 and requires HMAC-SHA256 signature verification; the webhook must acknowledge quickly, so expensive work is scheduled after acknowledgement.

### Supported WhatsApp flows

- Text conversation and shared AI triage
- Age + gender onboarding
- Voice notes → existing Whisper pipeline
- Medical image/PDF → existing multimodal/report pipeline
- Location → existing National Hospital Directory + Geoapify facility engine
- Government/private/unknown facility grouping
- Emergency/high-risk escalation and dashboard alerts
- Patient profile/history
- Referrals, appointments and follow-ups
- Shared patient timeline with Telegram
- Duplicate webhook/event protection
- Private Supabase medical storage
- Graceful provider failures

### Important architecture rule

```text
Telegram ──┐
           ├──> Sanjivini Core ──> Groq/Gemini/Supabase/Geoapify
WhatsApp ──┘
```

Do not put healthcare/business logic in the WhatsApp adapter.

### Testing

Syntax check:

```bash
python -m compileall -q backend
```

Facility regression smoke test:

```bash
cd backend
python scripts/test_facility_pipeline.py
```

For live WhatsApp testing, verify the complete acceptance path: onboarding → text → voice → report → location → emergency escalation → referral/follow-up → return through WhatsApp → same patient in the dashboard.

## Operations upgrade (September 2026)

This build adds an incremental PHC/district operations layer without replacing the working Telegram, WhatsApp/Kapso, AI, facility, Supabase or React functionality.

### New operational capabilities
- Patient 360 timeline with messages, consultations, reports, alerts, risk changes and assignments.
- Server-side patient search endpoint with risk/age/gender/active filters and pagination.
- ASHA worker registry, worker channels, assignment/reassignment history and assignment recommendations.
- Inventory transaction/audit trail and low-stock/out-of-stock/expiry states.
- Diagnostics and facility-contact metadata with source/verification fields.
- Global authorized search across patients, workers, facilities, referrals, appointments and alerts.
- Notification center and audit-log endpoints.
- Optional backend-enforced JWT authentication/RBAC for dashboard/API routes.
- Request IDs and conservative API rate limiting.
- Safer medical upload validation and non-predictable private storage paths.
- Grounded facility/contact responses so the AI does not invent hospital numbers or facility facts.
- Native WhatsApp reply buttons with numbered/text fallback.
- Duplicate high-risk escalation suppression and risk-event history.

### Database migration order
For an existing working deployment, run the migrations in this order:
1. `supabase/migration_facility_network.sql` if not already applied.
2. `supabase/migration_whatsapp_kapso.sql` if not already applied.
3. `supabase/migration_operations_upgrade.sql`.

Do not delete or reset existing tables/data.

### Dashboard security
Authentication is enabled by default. For local development only, `AUTH_ENABLED=false` may be used when `APP_ENV=development`; the backend rejects disabled authentication for staging and production. Before deployment, configure a strong `JWT_SECRET` (32+ characters) and replace the dashboard admin credentials in the backend environment. Service-role credentials remain backend-only.

### Verification performed
- Backend Python compilation.
- WhatsApp parser smoke test.
- Kapso webhook HMAC verification test.
- Facility Geoapify + official-directory merge/deduplication test.
- Upload content validation regression test.
- Auth/RBAC contract test.
- Application route contract audit.
- Hospital-directory importer dry-run against the bundled CSV.
- Frontend JSX/JavaScript syntax/type parse with the installed TypeScript compiler.

The local environment used for this build did not have network access, so a fresh `npm install`/Vite production build and live provider calls could not be repeated here. Those are environment-dependent and should be rerun in the deployment machine/CI where dependencies and credentials are available.

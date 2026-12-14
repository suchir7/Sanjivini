# Sanjivini Backend

FastAPI backend for the SIH prototype. It supports patient records, PHC/facility operations, referrals, appointments, follow-ups, medicine inventory, alerts, Telegram, Groq text/vision/speech and lab/document analysis.

## Run

```bash
cd backend
python -m venv .venv
# Windows: .venv\\Scripts\\activate
# Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env  # Windows
# cp .env.example .env # Linux/macOS
uvicorn app.main:app --reload --port 8000
```

API docs: http://localhost:8000/docs

Add `GROQ_API_KEY` to `.env` for AI.

Telegram local prototype: set `TELEGRAM_MODE=polling`. The backend automatically starts polling; no webhook is required. The webhook endpoint `POST /api/telegram/webhook` remains available for later deployment.

Supabase is the only persistence layer. Run `../supabase/schema.sql` in Supabase SQL Editor. No seed/mock data is bundled.

## Healthcare facility providers

Sanjivini uses **Geoapify as the live healthcare POI provider** and the imported **National Hospital Directory CSV as the official facility cache**. No OSM/Overpass runtime dependency is used for location lookup. Geoapify's Places API requires an API key and its free plan currently includes 3,000 credits/day. The Places API supports `healthcare.hospital` and `healthcare.clinic_or_praxis`. See the official docs: https://apidocs.geoapify.com/docs/places/

### Required environment values

```env
GEOAPIFY_API_KEY=your_geoapify_key
GEOAPIFY_PLACES_LIMIT=40

```

The included National Hospital Directory CSV is the official government hospital source used for the local cache. It contains hospital names, locations, categories and contact information and has a geocoded National Hospital Directory resource. The CSV is already included in this release; no OGD API key or resource ID is needed at runtime.

### Import government facilities

From `backend/`:

```powershell
python scripts/import_hospital_directory.py ../data/hospital_directory.csv
```

The importer stores normalized government facilities in Supabase. Runtime location lookup then uses the cached government facilities plus a live Geoapify search for nearby hospitals/clinics, so the patient does not wait for a government-data HTTP request.


## WhatsApp/Kapso

The WhatsApp adapter is mounted at `POST /api/webhook/whatsapp`. Configure `KAPSO_API_KEY`, `KAPSO_PHONE_NUMBER_ID`, `KAPSO_WEBHOOK_SECRET`, and `KAPSO_BASE_URL` in `.env`. Apply `../supabase/migration_whatsapp_kapso.sql` to an existing database. The adapter reuses `app.services.core.process_patient_text` and the existing AI/facility/report services; Telegram remains unchanged as a transport.

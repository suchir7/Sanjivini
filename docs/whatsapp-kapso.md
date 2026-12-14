# Sanjivini WhatsApp / Kapso Integration

## Architecture

```text
WhatsApp patient
      |
    Kapso
      |
POST /api/webhook/whatsapp
      |
      +--> signature verification
      +--> idempotency claim
      +--> v2/batched payload parser
      |
Background processing
      |
WhatsApp adapter
      |
Sanjivini Core
  |      |       |
 AI   Supabase  Facilities
  |               |
Groq/Gemini   Geoapify + National Hospital Directory
```

Kapso is only the WhatsApp transport. Healthcare logic remains in `app/services/core.py`.

## Files

- `backend/app/integrations/whatsapp/parser.py` — validates/normalizes Kapso v2 and batched events.
- `backend/app/integrations/whatsapp/sender.py` — authenticated Kapso REST calls and media downloads.
- `backend/app/integrations/whatsapp/adapter.py` — WhatsApp-specific UX, onboarding and media routing.
- `backend/app/integrations/whatsapp/webhook.py` — signature verification, event filtering and idempotency.
- `backend/app/services/core.py` — shared patient identity, AI/triage and persistence logic.
- `supabase/schema.sql` — additive identity/idempotency tables.

## Security

- API key stays server-side.
- HMAC-SHA256 webhook signature is checked against the raw request body.
- Production rejects unsigned webhooks when no secret is configured.
- Duplicate event/message IDs are ignored.
- Media is downloaded through Kapso's authenticated media endpoint and stored in private Supabase buckets.
- Patient-facing errors do not expose stack traces, provider credentials or database internals.

## Kapso API assumptions

The integration targets Kapso's documented REST proxy:

`https://api.kapso.ai/meta/whatsapp/v24.0/{phone_number_id}/messages`

Inbound handling targets the current v2 Kapso webhook format. The parser also tolerates v1 message fields for migration compatibility.

## Deployment checklist

1. Apply `supabase/schema.sql`.
2. Set Kapso credentials in backend `.env`.
3. Deploy backend over HTTPS.
4. Register `POST /api/webhook/whatsapp` for `whatsapp.message.received`.
5. Set the same webhook secret in Kapso and `KAPSO_WEBHOOK_SECRET`.
6. Test `Hi`, age, gender, text, voice, image/PDF and location.
7. Verify the same patient is visible in the dashboard.
8. Verify duplicate webhook delivery does not create a second response.

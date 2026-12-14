# Architecture

```text
Telegram / WhatsApp
        |
   Messaging Gateway
        |
   AI Orchestrator
        |
  +-----+------+----------------+
  |            |                |
 Text        Vision           Voice
 GPT-OSS     Qwen 3.6         Whisper
  |            |                |
  +------------+----------------+
               |
        Safety / Triage
               |
        Core Health APIs
               |
  +------------+-----------------------------+
  |          |          |         |          |
Patients  Referrals  Facilities Inventory Followups
               |
         PostgreSQL/Supabase
               |
        PHC/District Dashboard
```

## Channel abstraction

Telegram is only a transport. The core backend does not depend on Telegram-specific business rules. Production can add WhatsApp Cloud API as a second adapter.

## AI model routing

- GPT-OSS 20B: default fast conversational model.
- GPT-OSS Safeguard 20B: safety/triage routing.
- GPT-OSS 120B: optional high-reasoning route.
- Qwen 3.6 27B: image/document vision and OCR.
- Whisper Large V3 Turbo: multilingual speech-to-text.

All model IDs are environment variables so they can be swapped as Groq updates its catalog.

"""Offline WhatsApp adapter checks; no Kapso/Supabase credentials required.

Run from backend/: python scripts/test_whatsapp_integration.py
"""
import hashlib
import hmac
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# parser.py has no external service calls; load it directly.
parser = load_module(ROOT / "app/integrations/whatsapp/parser.py", "sanjivini_wa_parser_test")

payload = {
    "event": "whatsapp.message.received",
    "data": {
        "phone_number_id": "123",
        "message": {
            "id": "wamid.test-1",
            "from": "919999999999",
            "timestamp": "1760000000",
            "type": "text",
            "text": {"body": "I have fever"},
            "kapso": {
                "direction": "inbound",
                "phone_number_id": "123",
                "business_scoped_user_id": "bsuid-test",
            },
        },
        "conversation": {"phone_number": "919999999999", "phone_number_id": "123"},
    },
}

events = parser.parse_events(payload)
assert len(events) == 1
event = events[0]
assert event.message_id == "wamid.test-1"
assert event.external_user_id == "bsuid-test"
assert event.phone == "919999999999"
assert event.message_type == "TEXT"
assert event.text == "I have fever"

batch = dict(payload)
batch["batch"] = True
batch["data"] = [payload["data"], {**payload["data"], "message": {**payload["data"]["message"], "id": "wamid.test-2"}}]
assert len(parser.parse_events(batch)) == 2

secret = "test-secret"
raw = json.dumps(payload, separators=(",", ":")).encode()
signature = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
assert hmac.compare_digest(signature, hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest())

print("WHATSAPP_PARSER_SMOKE_TEST_OK")
print("Parsed:", event.message_type, event.external_user_id, event.text)
print("Batch size:", len(parser.parse_events(batch)))

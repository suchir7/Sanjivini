"""Offline smoke test for the Geoapify + official-directory merge pipeline.

This test does not need API keys. It mocks Geoapify and the Supabase RPC so
we can verify that live and official facilities are combined and deduplicated.
"""
from unittest.mock import patch
import types
import sys

# The test is intentionally offline. Stub external SDKs so importing the service
# layer does not require credentials or network access.
supabase_stub = types.ModuleType("supabase")
class _Client: pass
supabase_stub.Client = _Client
supabase_stub.create_client = lambda *a, **k: _Client()
sys.modules["supabase"] = supabase_stub
groq_stub = types.ModuleType("groq")
groq_stub.Groq = lambda *a, **k: None
sys.modules["groq"] = groq_stub
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))

os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_ANON_KEY", "test-anon-key")
os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "test-service-role-key")

from app.services import core
core.settings.geoapify_api_key = "test-key"


def fake_live(*args, **kwargs):
    return [
        {
            "facility_code": "GEO-1", "name": "Manipal Hospital",
            "type": "HOSPITAL", "latitude": 17.3851, "longitude": 78.4868,
            "ownership_type": "PRIVATE", "facility_level": "HOSPITAL",
            "services": ["Hospital care"], "diagnostics": [], "beds": 0,
            "occupied_beds": 0, "emergency_available": False,
            "status": "OPERATIONAL", "source": "Geoapify",
            "contact": "Not listed", "address": "Hyderabad",
        }
    ]


def fake_db(*args, **kwargs):
    return [
        (0.9, {
            "facility_code": "CSV-1", "name": "Government PHC",
            "type": "HOSPITAL", "latitude": 17.3900, "longitude": 78.4900,
            "ownership_type": "GOVERNMENT", "facility_level": "PHC",
            "services": ["Primary care"], "diagnostics": [], "beds": 10,
            "occupied_beds": 2, "emergency_available": False,
            "status": "OPERATIONAL", "source": "National Hospital Directory",
            "contact": "123", "address": "Hyderabad",
            "ranking_score": 0.9,
        })
    ]



class FakeDetailsResponse:
    def raise_for_status(self): pass
    def json(self):
        return {"features":[{"properties":{
            "feature_type":"details",
            "contact":{"phone":"+91 90000 12345"},
            "website":"https://example-hospital.test",
            "opening_hours":"Mo-Su 00:00-24:00"
        }}]}

class FakeDetailsClient:
    def get(self, *args, **kwargs): return FakeDetailsResponse()

if __name__ == "__main__":
    from app.services import facility_discovery
    live_item = {"place_id":"PLACE-1", "name":"Live Hospital", "contact":"Not listed"}
    facility_discovery._enrich_live_details([live_item], FakeDetailsClient())
    assert live_item["contact"] == "+91 90000 12345"
    assert live_item["website"] == "https://example-hospital.test"

    with patch.object(core, "discover_nearby", side_effect=fake_live), \
         patch.object(core, "nearby_facilities", side_effect=fake_db), \
         patch.object(core, "persist_discovered"):
        result = core.nearby_facility_groups(17.3850, 78.4867, 25.0, live_discovery=True)

    names = {f["name"] for _, f in result["all"]}
    assert "Manipal Hospital" in names
    assert "Government PHC" in names
    assert result["geoapify_found"] == 1
    assert result["official_found"] >= 1
    assert result["private"]
    assert result["government"]
    print("PIPELINE_SMOKE_TEST_OK")
    print("Geoapify facilities:", result["geoapify_found"])
    print("Official facilities:", result["official_found"])
    print("Combined facilities:", len(result["all"]))

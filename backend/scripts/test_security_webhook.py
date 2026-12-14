"""Offline security/idempotency primitives test; no external credentials or network."""
import hashlib,hmac,json,os,sys,types
from pathlib import Path

# Stub optional SDKs used at import time.
sup=types.ModuleType('supabase')
class Client: pass
sup.Client=Client; sup.create_client=lambda *a,**k: Client(); sys.modules['supabase']=sup
groq=types.ModuleType('groq'); groq.Groq=lambda *a,**k: None; sys.modules['groq']=groq
tg=types.ModuleType('telegram'); sys.modules['telegram']=tg
# telegram submodules are not imported by webhook adapter; only needed if app is imported.
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
os.environ.setdefault('SUPABASE_URL','https://example.supabase.co')
os.environ.setdefault('SUPABASE_ANON_KEY','anon')
os.environ.setdefault('SUPABASE_SERVICE_ROLE_KEY','service')
from app.core.config import settings
from app.integrations.whatsapp.webhook import _verify
secret='webhook-secret'; body=json.dumps({'event':'whatsapp.message.received','data':{}}).encode()
sig=hmac.new(secret.encode(),body,hashlib.sha256).hexdigest()
settings.kapso_webhook_secret=secret; settings.environment='production'
assert _verify(body,sig)
assert _verify(body,'sha256='+sig)
assert not _verify(body,sig[:-1]+'0')
assert not _verify(body,None)
print('WEBHOOK_SECURITY_SMOKE_TEST_OK')

"""Offline RBAC/auth contract test. External database and AI SDKs are stubbed."""
import os,sys,types
sup=types.ModuleType('supabase')
class Client: pass
sup.Client=Client; sup.create_client=lambda *a,**k: Client(); sys.modules['supabase']=sup
groq=types.ModuleType('groq'); groq.Groq=lambda *a,**k:None; sys.modules['groq']=groq
sys.path.insert(0,os.path.dirname(os.path.dirname(__file__)))
os.environ.setdefault('SUPABASE_URL','https://example.supabase.co');os.environ.setdefault('SUPABASE_ANON_KEY','anon');os.environ.setdefault('SUPABASE_SERVICE_ROLE_KEY','service')
from fastapi.testclient import TestClient
from app.main import app
from pydantic import ValidationError
from app.core.config import Settings, settings

default_settings = Settings(
    _env_file=None,
    supabase_url="https://example.supabase.co",
    supabase_anon_key="anon",
    supabase_service_role_key="service",
)
assert default_settings.auth_enabled is True
try:
    Settings(
        _env_file=None,
        APP_ENV="production",
        auth_enabled=False,
        supabase_url="https://example.supabase.co",
        supabase_anon_key="anon",
        supabase_service_role_key="service",
    )
except ValidationError:
    pass
else:
    raise AssertionError("Authentication must not be disabled outside development")

settings.auth_enabled=True;settings.dashboard_admin_email='admin@test.local';settings.dashboard_admin_password='correct-password';settings.jwt_secret='test-secret-0123456789-abcdefghijklmnopqrstuvwxyz'
with TestClient(app) as c:
    assert c.get('/api/auth/status').json()['auth_enabled'] is True
    assert c.get('/api/health').status_code == 401
    bad=c.post('/api/auth/login',json={'email':'admin@test.local','password':'bad'}); assert bad.status_code==401
    good=c.post('/api/auth/login',json={'email':'admin@test.local','password':'correct-password'}); assert good.status_code==200
    token=good.json()['access_token']
    assert c.get('/api/health',headers={'Authorization':f'Bearer {token}'}).status_code==200
print('AUTH_RBAC_CONTRACT_OK')

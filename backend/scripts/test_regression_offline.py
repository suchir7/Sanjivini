"""Offline regression tests for pure validation/ranking helpers."""
import os,sys,types
from pathlib import Path
sup=types.ModuleType('supabase')
class Client: pass
sup.Client=Client; sup.create_client=lambda *a,**k: Client();sys.modules['supabase']=sup
groq=types.ModuleType('groq');groq.Groq=lambda *a,**k:None;sys.modules['groq']=groq
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
os.environ.setdefault('SUPABASE_URL','https://example.supabase.co');os.environ.setdefault('SUPABASE_ANON_KEY','anon');os.environ.setdefault('SUPABASE_SERVICE_ROLE_KEY','service')
from app.services.core import haversine_km,_merge_facilities,_facility_ownership,_service_match
from app.api.routes import validate_upload
assert 110 < haversine_km(0,0,1,0) < 112
primary=[(1.0,{'name':'A','latitude':1,'longitude':1})]
extra=[(2.0,{'name':'A','latitude':1.0001,'longitude':1.0001}),(3.0,{'name':'B','latitude':2,'longitude':2})]
assert len(_merge_facilities(primary,extra))==2
assert _facility_ownership({'ownership_type':'GOVERNMENT'})=='GOVERNMENT'
assert _service_match({'services':['X-Ray']},'x-ray')
assert validate_upload('x.pdf','application/pdf',b'%PDF-1.7 test',{'application/pdf'})[0]=='application/pdf'
try: validate_upload('x.jpg','image/jpeg',b'not-an-image',{'image/jpeg'})
except Exception: pass
else: raise AssertionError('malformed image accepted')
print('OFFLINE_REGRESSION_OK')

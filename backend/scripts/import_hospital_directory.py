"""Import the official National Hospital Directory CSV into Sanjivini Supabase.
Run from backend/: python scripts/import_hospital_directory.py [csv_path]
"""
from __future__ import annotations
import csv, hashlib, math, os, re, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))

DEFAULT = Path(__file__).resolve().parents[2] / "data" / "hospital_directory.csv"

def clean(v):
    v = "" if v is None else str(v).strip()
    return "" if v.lower() in {"0", "nan", "none", "null"} else v

def coords(v):
    try:
        a,b=[float(x.strip()) for x in str(v).split(",",1)]
        if -90<=a<=90 and -180<=b<=180 and not (a==0 and b==0): return a,b
    except Exception: pass
    return None

def ownership(name, category, care):
    hay=f"{name} {category} {care}".lower()
    if category.lower() in {"public/ government","government","public"} or re.search(r"\b(govt|government|phc|primary health|chc|community health|district hospital|rural hospital|area hospital|civil hospital|sub centre|sub-centre)\b",hay): return "GOVERNMENT"
    if category.lower()=="private" or re.search(r"\b(private|nursing home|corporate)\b",hay): return "PRIVATE"
    return "UNKNOWN"

def level(name, care):
    h=f"{name} {care}".upper()
    for token,out in [("DISTRICT HOSPITAL","DISTRICT_HOSPITAL"),("RURAL HOSPITAL","RURAL_HOSPITAL"),("AREA HOSPITAL","AREA_HOSPITAL"),("COMMUNITY HEALTH CENTRE","CHC"),("PRIMARY HEALTH CENTRE","PHC"),("PHC","PHC"),("CHC","CHC"),("CLINIC","CLINIC"),("HOSPITAL","HOSPITAL")]:
        if token in h:return out
    return "HEALTHCARE_FACILITY"

def as_int(v, max_value=100000):
    """Safely parse numeric CSV fields that map to PostgreSQL integer columns.

    The NHP export occasionally contains malformed values (for example a
    phone number in Total_Num_Beds). Never allow those values to overflow an
    integer column or poison the whole batch.
    """
    try:
        raw = clean(v)
        if not raw:
            return 0
        value = int(float(raw))
        if value < 0 or value > max_value:
            return 0
        return value
    except (TypeError, ValueError, OverflowError):
        return 0

def make(row):
    c=coords(row.get("Location_Coordinates"))
    name=clean(row.get("Hospital_Name"))
    if not c or not name:return None
    lat,lon=c; cat=clean(row.get("Hospital_Category")); care=clean(row.get("Hospital_Care_Type")); own=ownership(name,cat,care)
    seed=f"NHP|{row.get('Sr_No')}|{name}|{lat:.6f}|{lon:.6f}"
    phone=next((clean(row.get(k)) for k in ("Telephone","Mobile_Number","Emergency_Num") if clean(row.get(k))),"Not listed")
    return {"facility_code":"NHP-"+hashlib.sha1(seed.encode()).hexdigest()[:20],"name":name[:180],"type":"HOSPITAL" if "hospital" in care.lower() or "hospital" in name.lower() else "CLINIC" if "clinic" in care.lower() else "HEALTHCARE","district":clean(row.get("District")) or "Unknown","state":clean(row.get("State")) or "Unknown","mandal":clean(row.get("Subdistrict")) or None,"village":clean(row.get("Village")) or clean(row.get("Town")) or None,"latitude":lat,"longitude":lon,"contact":phone[:120],"services":[clean(row.get("Discipline_Systems_of_Medicine")) or "General healthcare"],"diagnostics":[],"beds":as_int(row.get("Total_Num_Beds"), max_value=100000),"occupied_beds":0,"staff_count":as_int(row.get("Number_Doctor"), max_value=100000),"emergency_available":clean(row.get("Emergency_Services")).lower() in {"yes","true","1","available"},"status":"OPERATIONAL","ownership_type":own,"facility_level":level(name,care),"source":"India NHP Hospital Directory","address":clean(row.get("Address_Original_First_Line"))[:300]}

def main():
    dry_run = "--dry-run" in sys.argv
    args = [a for a in sys.argv[1:] if a != "--dry-run"]
    path=Path(args[0]) if args else DEFAULT
    if not path.exists(): raise SystemExit(f"CSV not found: {path}")
    batch=[]; total=valid=0
    table = None
    if not dry_run:
        from app.core.supabase import table as _table
        table = _table
    with path.open("r",encoding="utf-8-sig",newline="",errors="replace") as f:
        reader=csv.DictReader(f)
        for row in reader:
            total+=1; item=make(row)
            if not item:continue
            valid+=1; batch.append(item)
            if len(batch)>=250:
                if not dry_run: table("facilities").upsert(batch,on_conflict="facility_code").execute()
                batch=[]
        if batch and not dry_run: table("facilities").upsert(batch,on_conflict="facility_code").execute()
    print(f"{"Dry-run: would import" if dry_run else "Imported/upserted"} {valid} geocoded facilities from {total} CSV rows.")

if __name__=="__main__": main()

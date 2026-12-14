from __future__ import annotations
from datetime import date, datetime, timezone
from typing import Any
from app.core.supabase import insert_one, table, update_one


def rows(resp): return resp.data or []

def audit(actor: dict | None, action: str, entity_type: str, entity_id: Any = None, before=None, after=None, metadata=None):
    try:
        return insert_one("audit_logs", {
            "actor": (actor or {}).get("sub", "system"),
            "actor_role": (actor or {}).get("role", "SYSTEM"),
            "action": action, "entity_type": entity_type,
            "entity_id": str(entity_id) if entity_id is not None else None,
            "before_state": before, "after_state": after,
            "metadata": metadata or {},
        })
    except Exception as exc:
        print(f"Audit log unavailable: {type(exc).__name__}: {exc}")
        return None


def workers(q: str = "", status: str | None = None):
    query = table("health_workers").select("*").order("updated_at", desc=True)
    if q:
        p = f"%{q}%"
        query = query.or_(f"full_name.ilike.{p},worker_code.ilike.{p},phone.ilike.{p},village.ilike.{p},district.ilike.{p}")
    if status: query = query.eq("status", status)
    data = rows(query.execute())
    for w in data:
        assigned = rows(table("patient_assignments").select("id,patient_id,status").eq("assignee_id", w["id"]).eq("status", "ACTIVE").execute())
        w["assigned_patients"] = len(assigned)
        ids = [x["patient_id"] for x in assigned]
        w["high_risk_patients"] = 0
        if ids:
            ps = rows(table("patients").select("id,risk_level").in_("id", ids).execute())
            w["high_risk_patients"] = sum(p.get("risk_level") in {"HIGH","EMERGENCY"} for p in ps)
    return data


def create_worker(payload: dict, actor=None):
    worker = insert_one("health_workers", payload)
    audit(actor, "CREATE", "health_worker", worker.get("id"), after=worker)
    return worker


def update_worker(worker_id: int, payload: dict, actor=None):
    before = rows(table("health_workers").select("*").eq("id", worker_id).limit(1).execute())
    if not before: return None
    worker = update_one("health_workers", worker_id, payload)
    audit(actor, "UPDATE", "health_worker", worker_id, before=before[0], after=worker)
    return worker


def assignments(patient_id: int | None = None, worker_id: int | None = None, active_only: bool = False):
    q = table("patient_assignments").select("*").order("assigned_at", desc=True)
    if patient_id is not None: q = q.eq("patient_id", patient_id)
    if worker_id is not None: q = q.eq("assignee_id", worker_id)
    if active_only: q = q.eq("status", "ACTIVE")
    result = rows(q.execute())
    for a in result:
        p = rows(table("patients").select("patient_code,name,risk_level,village").eq("id", a["patient_id"]).limit(1).execute())
        w = rows(table("health_workers").select("worker_code,full_name").eq("id", a["assignee_id"]).limit(1).execute()) if a.get("assignee_id") else []
        a["patient"] = p[0] if p else None
        a["worker"] = w[0] if w else None
    return result


def assign_patient(patient_id: int, worker_id: int | None, assigned_by: str, reason: str = "", actor=None):
    p = rows(table("patients").select("*").eq("id", patient_id).limit(1).execute())
    if not p: raise ValueError("Patient not found")
    current = rows(table("patient_assignments").select("*").eq("patient_id", patient_id).eq("status", "ACTIVE").limit(1).execute())
    previous = current[0] if current else None
    if previous and previous.get("assignee_id") == worker_id:
        return previous
    if previous:
        table("patient_assignments").update({"status":"REASSIGNED"}).eq("id", previous["id"]).execute()
    assignment = insert_one("patient_assignments", {
        "patient_id": patient_id, "assignee_id": worker_id, "assigned_by": assigned_by,
        "reason": reason, "status": "ACTIVE", "previous_assignee": previous.get("assignee_id") if previous else None,
    })
    audit(actor, "ASSIGN" if worker_id else "UNASSIGN", "patient", patient_id, before=previous, after=assignment)
    if worker_id:
        try:
            insert_one("notifications", {"channel":"IN_APP","recipient":str(worker_id),"event_type":"ASSIGNMENT","entity_type":"patient","entity_id":patient_id,"priority":"HIGH" if p[0].get("risk_level") in {"HIGH","EMERGENCY"} else "NORMAL","dedupe_key":f"assignment:{assignment['id']}","status":"PENDING","message":f"Patient {p[0].get('patient_code')} assigned to you."})
        except Exception: pass
    return assignment


def inventory():
    items = rows(table("medicines").select("*").order("name").execute())
    for m in items:
        q = int(m.get("quantity") or 0); threshold = int(m.get("minimum_threshold") or 0)
        reorder = int(m.get("reorder_level") or threshold)
        expiry = m.get("expiry_date")
        status = "OUT_OF_STOCK" if q == 0 else "LOW_STOCK" if q <= threshold else "AVAILABLE"
        if expiry:
            try:
                days=(date.fromisoformat(str(expiry)[:10])-date.today()).days
                if days < 0: status="EXPIRED"
                elif days <= 60 and q > 0: status="EXPIRING_SOON"
            except ValueError: pass
        f = rows(table("facilities").select("name").eq("id", m.get("facility_id")).limit(1).execute())
        m.update({"facility": f[0]["name"] if f else None, "status":status, "threshold":threshold, "reorder_level":reorder, "category": m.get("category") or "MEDICINE"})
    return items


def change_inventory(medicine_id: int, delta: int, transaction_type: str, actor: str, reference: str = ""):
    items=rows(table("medicines").select("*").eq("id", medicine_id).limit(1).execute())
    if not items: raise ValueError("Medicine not found")
    m=items[0]; before=int(m.get("quantity") or 0); after=before+delta
    if after < 0: raise ValueError("Insufficient stock")
    updated=update_one("medicines", medicine_id, {"quantity":after})
    tx=insert_one("inventory_transactions", {"medicine_id":medicine_id,"facility_id":m["facility_id"],"transaction_type":transaction_type,"quantity_delta":delta,"quantity_after":after,"batch_number":m.get("batch_number"),"reference":reference,"actor":actor})
    audit({"sub":actor,"role":"STAFF"}, "INVENTORY_TRANSACTION", "medicine", medicine_id, before={"quantity":before}, after={"quantity":after}, metadata={"transaction_id":tx.get("id")})
    return updated, tx


def diagnostics(q: str = ""):
    query=table("diagnostics").select("*").order("test_name")
    if q: query=query.ilike("test_name", f"%{q}%")
    result=rows(query.execute())
    for d in result:
        f=rows(table("facilities").select("name,ownership_type,address,district,state").eq("id",d["facility_id"]).limit(1).execute())
        d["facility"]=f[0] if f else None
    return result


def notification_list(status: str | None = None):
    q=table("notifications").select("*").order("created_at",desc=True).limit(100)
    if status: q=q.eq("status",status)
    return rows(q.execute())


def mark_notification(notification_id: int, status: str, actor=None):
    before=rows(table("notifications").select("*").eq("id",notification_id).limit(1).execute())
    if not before: return None
    payload={"status":status}
    if status=="SENT": payload["sent_at"]=datetime.now(timezone.utc).isoformat()
    out=update_one("notifications",notification_id,payload)
    audit(actor,"NOTIFICATION_STATUS","notification",notification_id,before=before[0],after=out)
    return out


def audit_list(limit: int=100):
    return rows(table("audit_logs").select("*").order("created_at",desc=True).limit(min(limit,500)).execute())


def assignment_recommendations(patient_id: int, limit: int = 5):
    patients_rows=rows(table("patients").select("*").eq("id",patient_id).limit(1).execute())
    if not patients_rows: raise ValueError("Patient not found")
    p=patients_rows[0]; workers_rows=workers(status="ACTIVE")
    from app.services.core import haversine_km
    out=[]
    for w in workers_rows:
        score=0.0; reasons=[]
        if p.get("phc_id") and w.get("phc_id") == p.get("phc_id"): score+=35; reasons.append("same PHC")
        if p.get("village") and w.get("village") and str(p["village"]).strip().lower()==str(w["village"]).strip().lower(): score+=30; reasons.append("same village")
        if p.get("latitude") is not None and p.get("longitude") is not None and w.get("id"):
            try:
                cov=rows(table("worker_coverage_areas").select("*").eq("worker_id",w["id"]).execute())
                for c in cov:
                    if c.get("latitude") is not None and c.get("longitude") is not None:
                        d=haversine_km(float(p["latitude"]),float(p["longitude"]),float(c["latitude"]),float(c["longitude"]))
                        if c.get("radius_km") and d <= float(c["radius_km"]): score+=25; reasons.append("within coverage area"); break
            except Exception: pass
        workload=int(w.get("assigned_patients") or 0); score+=max(0,20-min(workload,20))
        if p.get("risk_level") in {"HIGH","EMERGENCY"} and w.get("high_risk_patients",0) < 5: score+=10; reasons.append("high-risk capacity")
        out.append({"worker":w,"score":round(score,1),"reasons":reasons or ["active worker with available workload"]})
    return sorted(out,key=lambda x:x["score"],reverse=True)[:max(1,min(limit,20))]

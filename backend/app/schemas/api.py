from datetime import datetime, date
from pydantic import BaseModel, Field
from typing import Any

class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=10000)
    patient_code: str | None = None
    language: str = "en"

class ChatResponse(BaseModel):
    reply: str
    intent: str
    risk_level: str
    patient_code: str | None = None
    actions: list[dict[str, Any]] = []

class ReferralCreate(BaseModel):
    patient_id: int
    source_facility_id: int | None = None
    destination_facility_id: int | None = None
    reason: str
    required_service: str = "General consultation"
    priority: str = "NORMAL"
    notes: str = ""

class ReferralUpdate(BaseModel):
    status: str
    notes: str | None = None

class AppointmentCreate(BaseModel):
    patient_id: int
    facility_id: int | None = None
    scheduled_at: datetime
    appointment_type: str = "General"
    notes: str = ""

class FollowUpCreate(BaseModel):
    patient_id: int
    due_date: date
    reason: str
    assigned_to: str = "PHC Team"

class PatientCreate(BaseModel):
    name: str
    age: int = Field(ge=0, le=120)
    gender: str
    language: str = "en"
    phone: str | None = None
    telegram_id: str | None = None
    village: str = "Unknown"
    phc_id: int | None = None
    conditions: list[str] = []
    allergies: list[str] = []
    medications: list[str] = []

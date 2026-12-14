from datetime import date, datetime
from pydantic import BaseModel, Field

class LoginRequest(BaseModel):
    email: str
    password: str

class WorkerCreate(BaseModel):
    worker_code: str = Field(min_length=2, max_length=80)
    full_name: str = Field(min_length=2, max_length=180)
    phone: str | None = None
    telegram_id: str | None = None
    whatsapp_identifier: str | None = None
    village: str | None = None
    coverage_area: str | None = None
    phc_id: int | None = None
    district: str | None = None
    languages: list[str] = []
    status: str = "ACTIVE"

class WorkerUpdate(BaseModel):
    full_name: str | None = None
    phone: str | None = None
    telegram_id: str | None = None
    whatsapp_identifier: str | None = None
    village: str | None = None
    coverage_area: str | None = None
    phc_id: int | None = None
    district: str | None = None
    languages: list[str] | None = None
    status: str | None = None

class AssignmentCreate(BaseModel):
    patient_id: int
    worker_id: int | None = None
    reason: str = ""

class InventoryTransaction(BaseModel):
    medicine_id: int
    delta: int
    transaction_type: str = "ADJUSTMENT"
    reference: str = ""

class DiagnosticCreate(BaseModel):
    facility_id: int
    test_name: str
    available: bool = False
    operating_hours: str | None = None
    contact: str | None = None
    source: str | None = None
    verified_at: datetime | None = None


class MedicineCreate(BaseModel):
    facility_id: int
    name: str = Field(min_length=2, max_length=180)
    generic_name: str | None = None
    category: str = 'MEDICINE'
    form: str | None = None
    strength: str | None = None
    unit: str = 'units'
    quantity: int = Field(default=0, ge=0)
    minimum_threshold: int = Field(default=20, ge=0)
    reorder_level: int = Field(default=20, ge=0)
    expiry_date: date | None = None
    batch_number: str | None = None
    manufacturer: str | None = None
    supplier: str | None = None
    storage_location: str | None = None
    notes: str | None = None

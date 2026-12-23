"""Pydantic request and response schemas for PrintHub API."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from pydantic import BaseModel, Field

from app.models import CameraProtocol, JobStatus, UserRole


# ---- Auth & Users ----
class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=256)


class ProfileUpdateRequest(BaseModel):
    display_name: str | None = Field(None, min_length=1, max_length=120)


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(..., min_length=1)
    new_password: str = Field(..., min_length=8, max_length=256)


class UserCreateRequest(BaseModel):
    username: str = Field(..., min_length=2, max_length=64, pattern=r"^[a-zA-Z0-9._-]+$")
    display_name: str = Field(..., min_length=1, max_length=120)
    password: str = Field(..., min_length=8, max_length=256)
    role: UserRole = UserRole.USER


class UserUpdateRequest(BaseModel):
    display_name: str | None = Field(None, min_length=1, max_length=120)
    role: UserRole | None = None
    is_active: bool | None = None


class UserResetPasswordRequest(BaseModel):
    new_password: str = Field(..., min_length=8, max_length=256)


class UserOut(BaseModel):
    id: int
    username: str
    display_name: str
    role: str
    avatar_path: str | None = None
    is_active: bool
    created_at: datetime
    last_login_at: datetime | None = None


# ---- Setup Wizard ----
class SetupAdminRequest(BaseModel):
    setup_code: str = Field(..., min_length=4, max_length=64)
    username: str = Field(..., min_length=2, max_length=64, pattern=r"^[a-zA-Z0-9._-]+$")
    display_name: str = Field(..., min_length=1, max_length=120)
    password: str = Field(..., min_length=8, max_length=256)
    password_confirm: str = Field(..., min_length=8, max_length=256)


class SetupGeneralRequest(BaseModel):
    instance_name: str = Field("PrintHub", min_length=1, max_length=100)
    currency: str = Field("CHF", min_length=3, max_length=8)
    timezone: str = Field("Europe/Zurich", min_length=2, max_length=64)
    language: str = Field("de-CH", min_length=2, max_length=16)
    theme: str = Field("dark", pattern=r"^(dark|light)$")


class SetupCompleteRequest(BaseModel):
    pass


# ---- Printers ----
class PrinterCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    model: str = Field(..., min_length=1, max_length=100)
    model_code: str = Field("generic", max_length=40)
    ip_address: str = Field(..., min_length=1, max_length=255)
    serial_number: str = Field(..., min_length=1, max_length=120)
    access_code: str = Field(..., min_length=1, max_length=120)
    mqtt_port: int = Field(8883, ge=1, le=65535)
    tls_verify: bool = False
    tls_cert_pem: str | None = None
    camera_enabled: bool = True
    camera_protocol: CameraProtocol = CameraProtocol.AUTO
    camera_port: int | None = Field(None, ge=1, le=65535)
    camera_custom_url: str | None = None
    has_ams: bool = False
    ams_type: str | None = None
    ams_slots_count: int = Field(0, ge=0, le=16)
    is_enabled: bool = True
    notes: str | None = None


class PrinterUpdateRequest(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=120)
    model: str | None = Field(None, min_length=1, max_length=100)
    model_code: str | None = Field(None, max_length=40)
    ip_address: str | None = Field(None, min_length=1, max_length=255)
    serial_number: str | None = None
    access_code: str | None = None
    mqtt_port: int | None = Field(None, ge=1, le=65535)
    tls_verify: bool | None = None
    tls_cert_pem: str | None = None
    camera_enabled: bool | None = None
    camera_protocol: CameraProtocol | None = None
    camera_port: int | None = Field(None, ge=1, le=65535)
    camera_custom_url: str | None = None
    has_ams: bool | None = None
    ams_type: str | None = None
    ams_slots_count: int | None = Field(None, ge=0, le=16)
    is_enabled: bool | None = None
    sort_order: int | None = None
    notes: str | None = None


class PrinterTestRequest(BaseModel):
    ip_address: str
    serial_number: str
    access_code: str
    mqtt_port: int = 8883
    tls_verify: bool = False
    tls_cert_pem: str | None = None
    model_code: str = "generic"
    camera_protocol: CameraProtocol = CameraProtocol.AUTO
    camera_port: int | None = None


# ---- Filament ----
class FilamentCreateRequest(BaseModel):
    manufacturer: str = Field(..., min_length=1, max_length=80)
    product_series: str = Field(..., min_length=1, max_length=120)
    material_type: str = Field(..., min_length=1, max_length=60)
    color_name: str = Field(..., min_length=1, max_length=80)
    color_hex: str = Field("#111111", pattern=r"^#[0-9A-Fa-f]{6}$")
    image_url: str | None = None
    price_per_kg_chf: float = Field(..., ge=0, le=10000)
    initial_weight_g: float = Field(1000.0, gt=0, le=50000)
    remaining_weight_g: float = Field(..., ge=0, le=50000)
    warn_threshold_g: float = Field(150.0, ge=0, le=10000)
    storage_location: str | None = None
    printer_id: int | None = None
    ams_unit: str | None = None
    ams_slot: int | None = Field(None, ge=0, le=16)
    rfid_tag: str | None = None
    purchase_date: date | None = None
    notes: str | None = None
    is_default: bool = False


class FilamentUpdateRequest(BaseModel):
    manufacturer: str | None = None
    product_series: str | None = None
    material_type: str | None = None
    color_name: str | None = None
    color_hex: str | None = Field(None, pattern=r"^#[0-9A-Fa-f]{6}$")
    image_url: str | None = None
    price_per_kg_chf: float | None = Field(None, ge=0, le=10000)
    initial_weight_g: float | None = Field(None, gt=0, le=50000)
    warn_threshold_g: float | None = Field(None, ge=0, le=10000)
    storage_location: str | None = None
    printer_id: int | None = None
    ams_unit: str | None = None
    ams_slot: int | None = Field(None, ge=0, le=16)
    rfid_tag: str | None = None
    purchase_date: date | None = None
    notes: str | None = None
    is_empty: bool | None = None
    is_archived: bool | None = None
    is_default: bool | None = None


class FilamentAdjustRequest(BaseModel):
    new_remaining_weight_g: float = Field(..., ge=0, le=50000)
    reason: str = Field("Manuelle Bestandskorrektur", min_length=1, max_length=255)


class MaterialCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=60)
    default_warn_threshold_g: float = Field(150.0, ge=0)
    requires_enclosure: bool = False
    risk_modifier: int = Field(0, ge=-30, le=20)


class ManufacturerCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    website: str | None = None


# ---- MakerWorld ----
class MakerWorldParseRequest(BaseModel):
    url: str = Field(..., min_length=5, max_length=600)
    force_refresh: bool = False


class MakerWorldAccountRequest(BaseModel):
    access_token: str | None = None
    session_cookie: str | None = None


# ---- Print Jobs (Explicitly NO priority field!) ----
class FilamentAssignmentInput(BaseModel):
    slot_index: int = 0
    spool_id: int | None = None
    material: str | None = None
    color_name: str | None = None
    color_hex: str = "#333333"
    grams_per_unit: float = Field(0.0, ge=0)
    support_grams_per_unit: float | None = None
    purge_grams_per_unit: float | None = None
    breakdown_already_included: bool = True


class JobEstimateRequest(BaseModel):
    makerworld_url: str
    makerworld_model_id: str | None = None
    profile_id: str | None = None
    selected_plates: list[dict[str, Any]] = Field(default_factory=list)
    print_all_plates: bool = False
    quantity: int = Field(1, ge=1, le=500)
    filament_assignments: list[FilamentAssignmentInput] = Field(default_factory=list)
    duration_seconds: int | None = None
    model_rating: float | None = None
    model_rating_count: int | None = None
    profile_rating: float | None = None
    profile_rating_count: int | None = None
    downloads_count: int | None = None
    print_count: int | None = None
    filament_changes: int | None = None
    uses_supports: bool | None = None
    compatible_printers: list[str] = Field(default_factory=list)


class JobCreateRequest(BaseModel):
    makerworld_url: str = Field(..., min_length=5, max_length=600)
    makerworld_model_id: str | None = None
    makerworld_profile_id: str | None = None
    model_name: str = Field(..., min_length=1, max_length=250)
    model_image_url: str | None = None
    model_description: str | None = None
    model_creator: str | None = None
    model_snapshot: dict[str, Any] | None = None
    profile_name: str | None = None
    selected_plates: list[dict[str, Any]] = Field(default_factory=list)
    print_all_plates: bool = False
    quantity: int = Field(1, ge=1, le=500)
    filament_assignments: list[FilamentAssignmentInput] = Field(default_factory=list)
    estimated_duration_seconds: int | None = Field(None, ge=0)
    desired_by: date | None = None  # Strictly OPTIONAL!
    user_note: str | None = Field(None, max_length=2000)


class JobUpdateRequest(BaseModel):
    model_name: str | None = Field(None, min_length=1, max_length=250)
    profile_name: str | None = None
    quantity: int | None = Field(None, ge=1, le=500)
    required_runs: int | None = Field(None, ge=1, le=500)
    completed_runs: int | None = Field(None, ge=0, le=500)
    desired_by: date | None = None
    user_note: str | None = None
    admin_note: str | None = None
    status: JobStatus | None = None
    status_comment: str | None = None
    estimated_weight_g: float | None = Field(None, ge=0)
    actual_weight_g: float | None = Field(None, ge=0)
    estimated_duration_seconds: int | None = Field(None, ge=0)
    actual_duration_seconds: int | None = Field(None, ge=0)
    planned_printer_id: int | None = None
    planned_start: datetime | None = None
    planned_end: datetime | None = None
    filament_assignments: list[FilamentAssignmentInput] | None = None
    filament_warning_override: bool | None = None


class JobScheduleRequest(BaseModel):
    planned_printer_id: int | None = None
    planned_start: datetime | None = None
    planned_end: datetime | None = None
    reserve_filament: bool = True
    allow_filament_override: bool = False


class UnknownPrintResolveRequest(BaseModel):
    action: str = Field(..., pattern=r"^(link|external|ignore)$")
    job_id: int | None = None


# ---- Settings & Backups & Updates ----
class SettingsUpdateRequest(BaseModel):
    settings: dict[str, Any]


class GitHubTokenRequest(BaseModel):
    github_token: str | None = None


class BackupCreateRequest(BaseModel):
    notes: str | None = None
    include_uploads: bool = True


class BackupRestoreRequest(BaseModel):
    confirm: bool = False


class UpdateInstallRequest(BaseModel):
    target_version: str
    force_during_print: bool = False

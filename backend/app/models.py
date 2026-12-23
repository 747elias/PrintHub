"""SQLAlchemy ORM models for PrintHub."""

from __future__ import annotations

import enum
from datetime import UTC, date, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


def utcnow() -> datetime:
    return datetime.now(UTC)


class UserRole(enum.StrEnum):
    ADMIN = "admin"
    USER = "user"


class PrinterState(enum.StrEnum):
    OFFLINE = "offline"
    CONNECTING = "connecting"
    READY = "ready"
    PREPARING = "preparing"
    HEATING = "heating"
    CALIBRATING = "calibrating"
    PRINTING = "printing"
    PAUSED = "paused"
    FINISHED = "finished"
    ERROR = "error"
    UNKNOWN = "unknown"


class CameraProtocol(enum.StrEnum):
    AUTO = "auto"
    RTSPS_322 = "rtsps_322"      # P2S, X1, X1C, H2 series
    CHAMBER_6000 = "chamber_6000"  # A1, A1 mini, P1P, P1S
    NONE = "none"


class JobStatus(enum.StrEnum):
    SUBMITTED = "neu_eingereicht"
    IN_REVIEW = "in_bearbeitung"
    APPROVED = "angenommen"
    SCHEDULED = "geplant"
    PREPARING = "wird_vorbereitet"
    PRINTING = "im_druck"
    PAUSED = "pausiert"
    PARTIALLY_COMPLETED = "teilweise_abgeschlossen"
    FINISHED = "fertig"
    PICKED_UP = "abgeholt"
    FAILED = "fehlgeschlagen"
    CANCELLED = "abgebrochen"
    REJECTED = "abgelehnt"


class PrintRunStatus(enum.StrEnum):
    PREPARING = "preparing"
    PRINTING = "printing"
    PAUSED = "paused"
    FINISHED = "finished"
    FAILED = "failed"
    CANCELLED = "cancelled"


class FilamentTxType(enum.StrEnum):
    INITIAL = "initial"
    CONSUMPTION = "consumption"
    ADJUSTMENT = "adjustment"
    RESTOCK = "restock"
    CORRECTION = "correction"
    REVERSAL = "reversal"


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String(120), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[UserRole] = mapped_column(Enum(UserRole, values_callable=lambda x: [e.value for e in x]), default=UserRole.USER, nullable=False)
    avatar_path: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    sessions: Mapped[list[UserSession]] = relationship(back_populates="user", cascade="all, delete-orphan")


class UserSession(Base):
    __tablename__ = "user_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    csrf_token: Mapped[str] = mapped_column(String(64), nullable=False)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    user: Mapped[User] = relationship(back_populates="sessions")


class SetupState(Base):
    __tablename__ = "setup_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    admin_created: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    completed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    current_step: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class SystemSetting(Base):
    __tablename__ = "system_settings"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[dict | list | str | int | float | bool | None] = mapped_column(JSON, nullable=True)
    encrypted_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_secret: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class Printer(Base):
    __tablename__ = "printers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    model: Mapped[str] = mapped_column(String(100), nullable=False)  # e.g., "Bambu Lab P2S Combo", "Bambu Lab A1"
    model_code: Mapped[str] = mapped_column(String(40), default="generic", nullable=False)  # "p2s", "a1", "a1_mini", "p1s", "p1p", "x1c", "h2d", etc.
    ip_address: Mapped[str] = mapped_column(String(255), nullable=False)
    serial_number_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    serial_number_masked: Mapped[str | None] = mapped_column(String(64), nullable=True)
    serial_hash: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    access_code_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    mqtt_port: Mapped[int] = mapped_column(Integer, default=8883, nullable=False)
    tls_verify: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    tls_cert_pem: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Camera settings
    camera_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    camera_protocol: Mapped[CameraProtocol] = mapped_column(
        Enum(CameraProtocol, values_callable=lambda x: [e.value for e in x]),
        default=CameraProtocol.AUTO,
        nullable=False,
    )
    camera_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    camera_custom_url_enc: Mapped[str | None] = mapped_column(Text, nullable=True)

    # AMS configuration
    has_ams: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    ams_type: Mapped[str | None] = mapped_column(String(60), nullable=True)  # "AMS", "AMS 2 Pro", "AMS Lite", etc.
    ams_slots_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    image_path: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Live telemetry snapshot (non-secret)
    is_online: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    state: Mapped[PrinterState] = mapped_column(
        Enum(PrinterState, values_callable=lambda x: [e.value for e in x]),
        default=PrinterState.OFFLINE,
        nullable=False,
    )
    telemetry_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)

    spools: Mapped[list[FilamentSpool]] = relationship(back_populates="printer")
    print_runs: Mapped[list[PrintRun]] = relationship(back_populates="printer")


class FilamentMaterial(Base):
    __tablename__ = "filament_materials"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(60), unique=True, nullable=False)
    default_warn_threshold_g: Mapped[float] = mapped_column(Float, default=150.0, nullable=False)
    requires_enclosure: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    risk_modifier: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # heuristic modifier (-20 to +10)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class FilamentManufacturer(Base):
    __tablename__ = "filament_manufacturers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    website: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)


class FilamentSpool(Base):
    __tablename__ = "filament_spools"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    spool_code: Mapped[str] = mapped_column(String(32), unique=True, index=True, nullable=False)  # e.g., SP-0001
    manufacturer: Mapped[str] = mapped_column(String(80), nullable=False)
    product_series: Mapped[str] = mapped_column(String(120), nullable=False)
    material_type: Mapped[str] = mapped_column(String(60), index=True, nullable=False)
    color_name: Mapped[str] = mapped_column(String(80), nullable=False)
    color_hex: Mapped[str] = mapped_column(String(16), default="#333333", nullable=False)
    image_path: Mapped[str | None] = mapped_column(String(255), nullable=True)
    image_url: Mapped[str | None] = mapped_column(String(500), nullable=True)

    price_per_kg_chf: Mapped[float] = mapped_column(Float, nullable=False)
    initial_weight_g: Mapped[float] = mapped_column(Float, default=1000.0, nullable=False)
    remaining_weight_g: Mapped[float] = mapped_column(Float, default=1000.0, nullable=False)
    reserved_weight_g: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    warn_threshold_g: Mapped[float] = mapped_column(Float, default=150.0, nullable=False)

    storage_location: Mapped[str | None] = mapped_column(String(120), nullable=True)
    printer_id: Mapped[int | None] = mapped_column(ForeignKey("printers.id", ondelete="SET NULL"), nullable=True)
    ams_unit: Mapped[str | None] = mapped_column(String(40), nullable=True)
    ams_slot: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rfid_tag: Mapped[str | None] = mapped_column(String(64), nullable=True)

    purchase_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_empty: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)

    printer: Mapped[Printer | None] = relationship(back_populates="spools")
    transactions: Mapped[list[FilamentTransaction]] = relationship(back_populates="spool", cascade="all, delete-orphan")


class MakerWorldCache(Base):
    __tablename__ = "makerworld_cache"

    model_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    source_url: Mapped[str] = mapped_column(String(500), nullable=False)
    data_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    fetch_status: Mapped[str] = mapped_column(String(40), default="ok", nullable=False)


class PrintJob(Base):
    """Represents a user print request / order. Explicitly NO priority field."""

    __tablename__ = "print_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_number: Mapped[str] = mapped_column(String(32), unique=True, index=True, nullable=False)  # PH-0001
    submitted_by_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True)

    # MakerWorld snapshot (persists even if original model changes/is removed)
    makerworld_url: Mapped[str] = mapped_column(String(600), nullable=False)
    makerworld_model_id: Mapped[str | None] = mapped_column(String(40), index=True, nullable=True)
    makerworld_profile_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    model_name: Mapped[str] = mapped_column(String(250), nullable=False)
    model_image_url: Mapped[str | None] = mapped_column(String(600), nullable=True)
    model_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    model_creator: Mapped[str | None] = mapped_column(String(120), nullable=True)
    model_snapshot_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # Selected print configuration
    profile_name: Mapped[str | None] = mapped_column(String(250), nullable=True)
    selected_plates_json: Mapped[list | None] = mapped_column(JSON, nullable=True)  # [{"index": 1, "name": "...", "weight_g": ..., "duration_s": ...}]
    print_all_plates: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    required_runs: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    completed_runs: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    # Filament selection snapshot (supports multi-color)
    material_summary: Mapped[str | None] = mapped_column(String(160), nullable=True)
    color_summary: Mapped[str | None] = mapped_column(String(200), nullable=True)
    filament_assignments_json: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # Each entry: {"slot_index": 0, "spool_id": 1, "color_name": "Schwarz", "color_hex": "#111111", "material": "PLA Basic", "grams_per_unit": 120.0, "total_grams": 240.0, "price_per_kg_chf": 22.0, "cost_chf": 5.28, "includes_purge": true}

    # Quantities & material-only cost snapshot
    estimated_weight_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    actual_weight_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    weight_source: Mapped[str] = mapped_column(String(40), default="unknown", nullable=False)  # measured | sliced | profile | manual | unknown
    estimated_duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actual_duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    estimated_cost_chf: Mapped[float | None] = mapped_column(Float, nullable=True)
    actual_cost_chf: Mapped[float | None] = mapped_column(Float, nullable=True)
    currency: Mapped[str] = mapped_column(String(8), default="CHF", nullable=False)

    # Heuristic success / risk score
    risk_score: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 0-100
    risk_level: Mapped[str | None] = mapped_column(String(32), nullable=True)  # gering | mittel | erhoeht | hoch
    risk_confidence: Mapped[str | None] = mapped_column(String(32), nullable=True)  # gering | mittel | hoch
    risk_details_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # Dates (desired_by is strictly OPTIONAL; NO priority field!)
    desired_by: Mapped[date | None] = mapped_column(Date, nullable=True)
    planned_printer_id: Mapped[int | None] = mapped_column(ForeignKey("printers.id", ondelete="SET NULL"), nullable=True, index=True)
    planned_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    planned_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    # Notes
    user_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    admin_note: Mapped[str | None] = mapped_column(Text, nullable=True)  # Admin-only! NEVER returned to normal users

    # Status & workflow
    status: Mapped[JobStatus] = mapped_column(
        Enum(JobStatus, values_callable=lambda x: [e.value for e in x]),
        default=JobStatus.SUBMITTED,
        index=True,
        nullable=False,
    )
    is_read_by_admin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    filament_warning_override: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # Bambu Studio preparation tracking
    prepared_file_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    prepared_filename: Mapped[str | None] = mapped_column(String(255), nullable=True)
    prepared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    prepared_printer_id: Mapped[int | None] = mapped_column(ForeignKey("printers.id", ondelete="SET NULL"), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    submitted_by: Mapped[User] = relationship(foreign_keys=[submitted_by_id])
    planned_printer: Mapped[Printer | None] = relationship(foreign_keys=[planned_printer_id])
    status_history: Mapped[list[PrintJobStatusHistory]] = relationship(
        back_populates="job", cascade="all, delete-orphan", order_by="PrintJobStatusHistory.created_at"
    )
    print_runs: Mapped[list[PrintRun]] = relationship(back_populates="job")
    reservations: Mapped[list[FilamentReservation]] = relationship(back_populates="job", cascade="all, delete-orphan")


class PrintJobStatusHistory(Base):
    __tablename__ = "print_job_status_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("print_jobs.id", ondelete="CASCADE"), nullable=False, index=True)
    from_status: Mapped[str | None] = mapped_column(String(40), nullable=True)
    to_status: Mapped[str] = mapped_column(String(40), nullable=False)
    changed_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    trigger: Mapped[str] = mapped_column(String(60), default="manual", nullable=False)  # manual | auto_open | mqtt_start | mqtt_finish | bambu_studio | system
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    job: Mapped[PrintJob] = relationship(back_populates="status_history")
    changed_by: Mapped[User | None] = relationship(foreign_keys=[changed_by_id])


class PrintRun(Base):
    """Represents a single physical print execution on a printer."""

    __tablename__ = "print_runs"
    __table_args__ = (
        Index("ix_print_runs_printer_status", "printer_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[int | None] = mapped_column(ForeignKey("print_jobs.id", ondelete="SET NULL"), nullable=True, index=True)
    printer_id: Mapped[int] = mapped_column(ForeignKey("printers.id", ondelete="CASCADE"), nullable=False, index=True)
    is_external: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    # Matching metadata from Bambu MQTT
    printer_job_id: Mapped[str | None] = mapped_column(String(120), index=True, nullable=True)
    subtask_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    gcode_file: Mapped[str | None] = mapped_column(String(255), nullable=True)
    plate_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    matched_by: Mapped[str | None] = mapped_column(String(60), nullable=True)  # job_number | filename | prepared_window | manual | external

    status: Mapped[PrintRunStatus] = mapped_column(
        Enum(PrintRunStatus, values_callable=lambda x: [e.value for e in x]),
        default=PrintRunStatus.PRINTING,
        nullable=False,
    )
    progress_percent: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Material tracking & idempotency guard
    estimated_weight_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    actual_weight_g: Mapped[float | None] = mapped_column(Float, nullable=True)
    weight_source: Mapped[str] = mapped_column(String(40), default="profile", nullable=False)
    filament_usage_json: Mapped[list | None] = mapped_column(JSON, nullable=True)
    completion_processed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    filament_deducted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_manual_cancel: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)

    job: Mapped[PrintJob | None] = relationship(back_populates="print_runs")
    printer: Mapped[Printer] = relationship(back_populates="print_runs")


class UnknownPrintEvent(Base):
    """Stores active prints detected via MQTT that could not be unambiguously matched to a PrintJob."""

    __tablename__ = "unknown_print_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    printer_id: Mapped[int] = mapped_column(ForeignKey("printers.id", ondelete="CASCADE"), nullable=False, index=True)
    printer_job_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    subtask_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    gcode_file: Mapped[str | None] = mapped_column(String(255), nullable=True)
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    resolution: Mapped[str] = mapped_column(String(32), default="pending", nullable=False)  # pending | linked | external | ignored
    resolved_job_id: Mapped[int | None] = mapped_column(ForeignKey("print_jobs.id", ondelete="SET NULL"), nullable=True)
    resolved_run_id: Mapped[int | None] = mapped_column(ForeignKey("print_runs.id", ondelete="SET NULL"), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    printer: Mapped[Printer] = relationship(foreign_keys=[printer_id])


class FilamentReservation(Base):
    __tablename__ = "filament_reservations"
    __table_args__ = (
        UniqueConstraint("job_id", "spool_id", name="uq_reservation_job_spool"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("print_jobs.id", ondelete="CASCADE"), nullable=False, index=True)
    spool_id: Mapped[int] = mapped_column(ForeignKey("filament_spools.id", ondelete="CASCADE"), nullable=False, index=True)
    reserved_grams: Mapped[float] = mapped_column(Float, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    job: Mapped[PrintJob] = relationship(back_populates="reservations")
    spool: Mapped[FilamentSpool] = relationship(foreign_keys=[spool_id])


class FilamentTransaction(Base):
    __tablename__ = "filament_transactions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    spool_id: Mapped[int] = mapped_column(ForeignKey("filament_spools.id", ondelete="CASCADE"), nullable=False, index=True)
    job_id: Mapped[int | None] = mapped_column(ForeignKey("print_jobs.id", ondelete="SET NULL"), nullable=True, index=True)
    print_run_id: Mapped[int | None] = mapped_column(ForeignKey("print_runs.id", ondelete="SET NULL"), nullable=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    tx_type: Mapped[FilamentTxType] = mapped_column(
        Enum(FilamentTxType, values_callable=lambda x: [e.value for e in x]),
        nullable=False,
    )
    previous_weight_g: Mapped[float] = mapped_column(Float, nullable=False)
    delta_weight_g: Mapped[float] = mapped_column(Float, nullable=False)  # negative for consumption
    new_weight_g: Mapped[float] = mapped_column(Float, nullable=False)
    reason: Mapped[str] = mapped_column(String(255), nullable=False)
    data_source: Mapped[str] = mapped_column(String(40), default="manual", nullable=False)  # measured | sliced | profile | manual
    is_automatic: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), unique=True, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)

    spool: Mapped[FilamentSpool] = relationship(back_populates="transactions")
    job: Mapped[PrintJob | None] = relationship(foreign_keys=[job_id])
    user: Mapped[User | None] = relationship(foreign_keys=[user_id])


class BackupRecord(Base):
    __tablename__ = "backup_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    filename: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    file_path: Mapped[str] = mapped_column(String(500), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    sha256_checksum: Mapped[str] = mapped_column(String(64), nullable=False)
    backup_type: Mapped[str] = mapped_column(String(32), default="manual", nullable=False)  # manual | pre_update | scheduled
    includes_uploads: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_encrypted_secrets: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    app_version: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="completed", nullable=False)
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class UpdateRecord(Base):
    __tablename__ = "update_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    from_version: Mapped[str] = mapped_column(String(32), nullable=False)
    to_version: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(40), default="pending", nullable=False)
    # pending | waiting_for_prints | backing_up | downloading | verifying | updating | migrating | healthcheck | completed | rolled_back | failed
    progress_percent: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    current_step: Mapped[str | None] = mapped_column(String(200), nullable=True)
    release_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    backup_id: Mapped[int | None] = mapped_column(ForeignKey("backup_records.id", ondelete="SET NULL"), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    log_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    triggered_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    category: Mapped[str] = mapped_column(String(40), index=True, nullable=False)  # auth | printer | job | filament | setup | backup | update | system | integration
    level: Mapped[str] = mapped_column(String(16), default="info", nullable=False)  # info | warning | error
    message: Mapped[str] = mapped_column(Text, nullable=False)
    details_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True, nullable=False)

    user: Mapped[User | None] = relationship(foreign_keys=[user_id])

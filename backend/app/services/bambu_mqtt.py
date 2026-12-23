"""Bambu Lab local LAN MQTT manager (read-only monitoring, auto-reconnect, telemetry parser).

Architecture:
- Exactly ONE backend MQTT connection per configured printer (never exposed to browsers).
- Connects via TLS on port 8883 using username 'bblp' and the decrypted LAN Access Code.
- Never sends print-start, stop, or control commands. Only publishes 'pushall' for status refresh.
- Detects genuine printer state transitions so persisted gcode_file/subtask_name fields after
  idle/reboot never trigger false job matches.
"""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import paho.mqtt.client as mqtt

from app.core.security import decrypt_secret
from app.models import CameraProtocol, Printer, PrinterState

logger = logging.getLogger("printhub.bambu_mqtt")

# Extensible catalog of Bambu Lab printer models
PRINTER_MODELS: list[dict[str, Any]] = [
    {
        "code": "p2s",
        "name": "Bambu Lab P2S Combo",
        "has_enclosure": True,
        "default_camera_protocol": "rtsps_322",
        "default_camera_port": 322,
        "default_ams_type": "AMS 2 Pro",
        "default_ams_slots": 4,
        "notes": "Unterstützt RTSPS-Kamera (Port 322) bei aktiviertem LAN Mode Liveview sowie AMS-Telemetrie (inkl. Luftfeuchtigkeit/Temperatur).",
    },
    {
        "code": "a1",
        "name": "Bambu Lab A1",
        "has_enclosure": False,
        "default_camera_protocol": "chamber_6000",
        "default_camera_port": 6000,
        "default_ams_type": "AMS Lite",
        "default_ams_slots": 4,
        "notes": "Verwendet das Chamber-Image-Protokoll über TLS (Port 6000, kein RTSP auf Port 322).",
    },
    {
        "code": "a1_mini",
        "name": "Bambu Lab A1 mini",
        "has_enclosure": False,
        "default_camera_protocol": "chamber_6000",
        "default_camera_port": 6000,
        "default_ams_type": "AMS Lite",
        "default_ams_slots": 4,
        "notes": "Verwendet das Chamber-Image-Protokoll über TLS (Port 6000).",
    },
    {
        "code": "p1s",
        "name": "Bambu Lab P1S",
        "has_enclosure": True,
        "default_camera_protocol": "chamber_6000",
        "default_camera_port": 6000,
        "default_ams_type": "AMS",
        "default_ams_slots": 4,
        "notes": "Verwendet das Chamber-Image-Protokoll über TLS (Port 6000).",
    },
    {
        "code": "p1p",
        "name": "Bambu Lab P1P",
        "has_enclosure": False,
        "default_camera_protocol": "chamber_6000",
        "default_camera_port": 6000,
        "default_ams_type": "AMS",
        "default_ams_slots": 4,
        "notes": "Kamera optional nachgerüstet (Port 6000).",
    },
    {
        "code": "x1c",
        "name": "Bambu Lab X1 Carbon",
        "has_enclosure": True,
        "default_camera_protocol": "rtsps_322",
        "default_camera_port": 322,
        "default_ams_type": "AMS",
        "default_ams_slots": 4,
        "notes": "Unterstützt RTSPS-Kamera (Port 322) bei aktiviertem LAN Mode Liveview.",
    },
    {
        "code": "h2d",
        "name": "Bambu Lab H2D",
        "has_enclosure": True,
        "default_camera_protocol": "rtsps_322",
        "default_camera_port": 322,
        "default_ams_type": "AMS 2 Pro",
        "default_ams_slots": 4,
        "notes": "Unterstützt RTSPS-Kamera (Port 322) und erweiterte AMS-Telemetrie.",
    },
    {
        "code": "generic",
        "name": "Anderes Bambu-Lab-Modell",
        "has_enclosure": True,
        "default_camera_protocol": "auto",
        "default_camera_port": None,
        "default_ams_type": None,
        "default_ams_slots": 0,
        "notes": "Generisches Profil für weitere Bambu-Lab-Drucker.",
    },
]

_MODEL_MAP = {m["code"]: m for m in PRINTER_MODELS}


def resolve_camera_protocol(model_code: str, configured: CameraProtocol) -> tuple[str, int | None]:
    if configured != CameraProtocol.AUTO:
        port = 322 if configured == CameraProtocol.RTSPS_322 else (6000 if configured == CameraProtocol.CHAMBER_6000 else None)
        return configured.value, port
    meta = _MODEL_MAP.get(model_code.lower(), _MODEL_MAP["generic"])
    proto = meta["default_camera_protocol"]
    if proto == "auto":
        return "rtsps_322", 322
    return proto, meta["default_camera_port"]


def map_gcode_state(gcode_state: str | None, stg_cur: int | None = None) -> PrinterState:
    """Map Bambu Lab MQTT gcode_state / stg_cur fields into PrintHub's PrinterState."""
    if not gcode_state:
        return PrinterState.UNKNOWN
    gs = gcode_state.strip().upper()
    if gs == "RUNNING":
        if stg_cur in {1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14}:
            if stg_cur in {2, 3, 7}:
                return PrinterState.HEATING
            if stg_cur in {1, 4, 5, 6, 8, 12, 13, 14}:
                return PrinterState.CALIBRATING
        return PrinterState.PRINTING
    if gs == "PREPARE":
        return PrinterState.PREPARING
    if gs == "PAUSE":
        return PrinterState.PAUSED
    if gs == "FINISH":
        return PrinterState.FINISHED
    if gs == "FAILED":
        return PrinterState.ERROR
    if gs == "IDLE":
        return PrinterState.READY
    return PrinterState.UNKNOWN


def _clean_hex(color: str | None) -> str | None:
    if not color:
        return None
    c = color.strip().lstrip("#")
    if len(c) == 8:
        c = c[:6]
    if len(c) == 6 and all(ch in "0123456789abcdefABCDEF" for ch in c):
        return "#" + c.upper()
    return None


def parse_bambu_telemetry(payload: dict[str, Any], previous: dict[str, Any] | None = None) -> dict[str, Any]:
    """Merge a partial or full Bambu MQTT 'print' report into a clean, normalized telemetry dict.

    Preserves only fields actually reported by the printer model (never invents missing values).
    """
    prev = dict(previous or {})
    print_data = payload.get("print") if isinstance(payload.get("print"), dict) else payload
    if not isinstance(print_data, dict):
        return prev

    # Scalar fields
    def _take(src_key: str, dst_key: str, cast=None):
        if src_key in print_data and print_data[src_key] is not None:
            val = print_data[src_key]
            try:
                prev[dst_key] = cast(val) if cast else val
            except (ValueError, TypeError):
                pass

    _take("gcode_state", "gcode_state", str)
    _take("stg_cur", "stg_cur", int)
    _take("mc_percent", "progress_percent", lambda x: max(0, min(100, int(x))))
    _take("mc_remaining_time", "remaining_minutes", lambda x: max(0, int(x)))
    _take("layer_num", "current_layer", lambda x: max(0, int(x)))
    _take("total_layer_num", "total_layers", lambda x: max(0, int(x)))
    _take("nozzle_temper", "nozzle_temp", lambda x: round(float(x), 1))
    _take("nozzle_target_temper", "nozzle_target_temp", lambda x: round(float(x), 1))
    _take("bed_temper", "bed_temp", lambda x: round(float(x), 1))
    _take("bed_target_temper", "bed_target_temp", lambda x: round(float(x), 1))
    _take("chamber_temper", "chamber_temp", lambda x: round(float(x), 1))
    _take("subtask_name", "subtask_name", str)
    _take("gcode_file", "gcode_file", str)
    _take("job_id", "printer_job_id", str)
    _take("subtask_id", "subtask_id", str)
    _take("wifi_signal", "wifi_signal", str)
    _take("spd_lvl", "speed_level", int)
    _take("print_error", "print_error", int)
    _take("mc_print_stage", "mc_print_stage", str)
    _take("mc_print_sub_stage", "mc_print_sub_stage", int)

    # Elapsed / estimated finish time
    if "remaining_minutes" in prev and prev.get("gcode_state") in {"RUNNING", "PREPARE", "PAUSE"}:
        rem = prev["remaining_minutes"]
        finish_dt = datetime.now(UTC).timestamp() + rem * 60
        prev["estimated_finish_at"] = datetime.fromtimestamp(finish_dt, tz=UTC).isoformat()
    elif prev.get("gcode_state") in {"IDLE", "FINISH", "FAILED"}:
        prev["estimated_finish_at"] = None

    # Active filament / vt_tray
    if isinstance(print_data.get("vt_tray"), dict):
        vt = print_data["vt_tray"]
        prev["external_spool"] = {
            "material": vt.get("tray_type") or None,
            "color_hex": _clean_hex(vt.get("tray_color")),
            "remain_percent": vt.get("remain") if isinstance(vt.get("remain"), (int, float)) and vt["remain"] >= 0 else None,
            "sub_brand": vt.get("tray_sub_brands") or None,
        }

    # AMS units & trays
    if isinstance(print_data.get("ams"), dict):
        ams_obj = print_data["ams"]
        if "tray_now" in ams_obj:
            prev["active_tray_id"] = str(ams_obj["tray_now"])
        if isinstance(ams_obj.get("ams"), list):
            units: list[dict[str, Any]] = []
            for unit in ams_obj["ams"]:
                if not isinstance(unit, dict):
                    continue
                unit_id = str(unit.get("id", "0"))
                # Distinguish humidity_raw (% RH) vs humidity (1-5 level) honestly!
                humidity_raw = unit.get("humidity_raw")
                humidity_level = unit.get("humidity")
                temp_raw = unit.get("temp")
                dry_time = unit.get("dry_time")
                trays: list[dict[str, Any]] = []
                for tray in unit.get("tray") or []:
                    if not isinstance(tray, dict):
                        continue
                    slot_id = int(tray.get("id", 0))
                    remain = tray.get("remain")
                    trays.append(
                        {
                            "slot": slot_id,
                            "material": tray.get("tray_type") or None,
                            "sub_brand": tray.get("tray_sub_brands") or None,
                            "color_hex": _clean_hex(tray.get("tray_color")),
                            "remain_percent": int(remain) if isinstance(remain, (int, float)) and 0 <= remain <= 100 else None,
                            "empty": not bool(tray.get("tray_type")),
                            "tag_uid": tray.get("tag_uid") or None,
                        }
                    )
                units.append(
                    {
                        "id": unit_id,
                        "humidity_percent": float(humidity_raw) if humidity_raw is not None and str(humidity_raw) != "" else None,
                        "humidity_level": int(humidity_level) if humidity_level is not None and str(humidity_level) != "" else None,
                        "temp_c": float(temp_raw) if temp_raw is not None and str(temp_raw) != "" else None,
                        "dry_time_minutes": int(dry_time) if dry_time is not None and int(dry_time) > 0 else None,
                        "trays": trays,
                    }
                )
            prev["ams_units"] = units

    # Parse actual filament usage if reported by newer firmware fields
    for k in ("filament_used_g", "print_weight", "mc_weight"):
        if k in print_data and isinstance(print_data[k], (int, float)) and float(print_data[k]) > 0:
            prev["reported_filament_g"] = round(float(print_data[k]), 1)

    # Error / HMS messages
    hms_list = print_data.get("hms")
    if isinstance(hms_list, list):
        errors: list[str] = []
        for item in hms_list[:10]:
            if isinstance(item, dict) and item.get("attr") is not None:
                errors.append(f"HMS {item.get('attr')}:{item.get('code', 0)}")
        prev["hms_errors"] = errors

    # Determine normalized state
    new_state = map_gcode_state(prev.get("gcode_state"), prev.get("stg_cur"))
    prev["state"] = new_state.value
    prev["updated_at"] = datetime.now(UTC).isoformat()
    return prev


def build_mqtt_ssl_context(tls_verify: bool = False, tls_cert_pem: str | None = None) -> tuple[ssl.SSLContext, str | None]:
    """Create TLS context for Bambu LAN MQTT (self-signed printer cert support + optional pinning)."""
    temp_cert_path: str | None = None
    ctx = ssl.create_default_context()
    if tls_cert_pem and tls_cert_pem.strip():
        tf = tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False)
        tf.write(tls_cert_pem.strip())
        tf.close()
        temp_cert_path = tf.name
        ctx.load_verify_locations(cafile=temp_cert_path)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_REQUIRED
    elif tls_verify:
        ctx.verify_mode = ssl.CERT_REQUIRED
    else:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx, temp_cert_path


TelemetryCallback = Callable[[int, dict[str, Any], PrinterState, str | None], Awaitable[None]]


class _PrinterMQTTWorker:
    """Manages one dedicated Paho MQTT client thread for a single Bambu printer."""

    def __init__(
        self,
        printer_id: int,
        name: str,
        ip: str,
        port: int,
        serial: str,
        access_code: str,
        tls_verify: bool,
        tls_cert_pem: str | None,
        loop: asyncio.AbstractEventLoop,
        on_telemetry: TelemetryCallback,
    ) -> None:
        self.printer_id = printer_id
        self.name = name
        self.ip = ip
        self.port = port
        self.serial = serial
        self.access_code = access_code
        self.tls_verify = tls_verify
        self.tls_cert_pem = tls_cert_pem
        self.loop = loop
        self.on_telemetry = on_telemetry

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._client: mqtt.Client | None = None
        self._telemetry: dict[str, Any] = {}
        self._temp_cert_path: str | None = None
        self.connected = False
        self.last_error: str | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name=f"mqtt-printer-{self.printer_id}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._client:
            try:
                self._client.disconnect()
                self._client.loop_stop()
            except Exception:
                pass
        if self._temp_cert_path:
            try:
                Path(self._temp_cert_path).unlink(missing_ok=True)
            except OSError:
                pass

    def _dispatch(self, telemetry: dict[str, Any], state: PrinterState, error: str | None = None) -> None:
        coro = self.on_telemetry(self.printer_id, telemetry, state, error)
        asyncio.run_coroutine_threadsafe(coro, self.loop)

    def _run(self) -> None:
        backoff = 2.0
        while not self._stop_event.is_set():
            try:
                client = mqtt.Client(
                    callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                    client_id=f"printhub-{self.printer_id}-{int(time.time())}",
                )
                client.username_pw_set("bblp", self.access_code)
                ctx, self._temp_cert_path = build_mqtt_ssl_context(self.tls_verify, self.tls_cert_pem)
                client.tls_set_context(ctx)

                def _on_connect(cli, _userdata, _flags, reason_code, _props=None):
                    if reason_code == 0:
                        self.connected = True
                        self.last_error = None
                        cli.subscribe(f"device/{self.serial}/report")
                        # Read-only status push request
                        cli.publish(
                            f"device/{self.serial}/request",
                            json.dumps({"pushing": {"sequence_id": "0", "command": "pushall"}}),
                        )
                        self._dispatch(self._telemetry, PrinterState.READY, None)
                    else:
                        self.connected = False
                        self.last_error = f"MQTT-Verbindung abgelehnt: {reason_code}"
                        self._dispatch(self._telemetry, PrinterState.OFFLINE, self.last_error)

                def _on_disconnect(_cli, _userdata, _flags, _reason_code, _props=None):
                    self.connected = False
                    if not self._stop_event.is_set():
                        self._dispatch(self._telemetry, PrinterState.OFFLINE, "Verbindung zum Drucker getrennt")

                def _on_message(_cli, _userdata, msg):
                    try:
                        data = json.loads(msg.payload.decode("utf-8"))
                        self._telemetry = parse_bambu_telemetry(data, self._telemetry)
                        state = PrinterState(self._telemetry.get("state", PrinterState.UNKNOWN.value))
                        self._dispatch(self._telemetry, state, None)
                    except Exception as exc:
                        logger.debug("Telemetry parse error for printer %s: %s", self.printer_id, exc)

                client.on_connect = _on_connect
                client.on_disconnect = _on_disconnect
                client.on_message = _on_message
                self._client = client

                client.connect(self.ip, self.port, keepalive=30)
                client.loop_start()
                backoff = 2.0

                while not self._stop_event.is_set() and client.is_connected():
                    self._stop_event.wait(2.0)

                client.loop_stop()
                client.disconnect()
            except Exception as exc:
                self.connected = False
                self.last_error = f"Verbindungsfehler: {type(exc).__name__}"
                self._dispatch(self._telemetry, PrinterState.OFFLINE, self.last_error)
            finally:
                if self._temp_cert_path:
                    try:
                        Path(self._temp_cert_path).unlink(missing_ok=True)
                    except OSError:
                        pass
                    self._temp_cert_path = None

            if not self._stop_event.is_set():
                self._stop_event.wait(backoff)
                backoff = min(60.0, backoff * 1.6)


class BambuMQTTManager:
    """Coordinates one MQTT worker per enabled printer across the entire PrintHub backend."""

    def __init__(self) -> None:
        self._workers: dict[int, _PrinterMQTTWorker] = {}
        self._on_telemetry: TelemetryCallback | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def configure(self, loop: asyncio.AbstractEventLoop, on_telemetry: TelemetryCallback) -> None:
        self._loop = loop
        self._on_telemetry = on_telemetry

    def start_printer(self, printer: Printer) -> None:
        self.stop_printer(printer.id)
        if not printer.is_enabled or not self._loop or not self._on_telemetry:
            return
        serial = decrypt_secret(printer.serial_number_enc)
        access_code = decrypt_secret(printer.access_code_enc)
        if not serial or not access_code or not printer.ip_address:
            return
        worker = _PrinterMQTTWorker(
            printer_id=printer.id,
            name=printer.name,
            ip=printer.ip_address,
            port=printer.mqtt_port or 8883,
            serial=serial,
            access_code=access_code,
            tls_verify=printer.tls_verify,
            tls_cert_pem=printer.tls_cert_pem,
            loop=self._loop,
            on_telemetry=self._on_telemetry,
        )
        self._workers[printer.id] = worker
        worker.start()

    def stop_printer(self, printer_id: int) -> None:
        worker = self._workers.pop(printer_id, None)
        if worker:
            worker.stop()

    def stop_all(self) -> None:
        for pid in list(self._workers.keys()):
            self.stop_printer(pid)

    def get_status(self, printer_id: int) -> dict[str, Any]:
        w = self._workers.get(printer_id)
        if not w:
            return {"worker_active": False, "connected": False, "last_error": None}
        return {"worker_active": True, "connected": w.connected, "last_error": w.last_error}


def test_mqtt_connection_sync(
    ip: str,
    port: int,
    serial: str,
    access_code: str,
    tls_verify: bool = False,
    tls_cert_pem: str | None = None,
    timeout: float = 6.0,
) -> dict[str, Any]:
    """Perform a single, bounded read-only MQTT connection test for the Setup Wizard / Admin UI."""
    connected_evt = threading.Event()
    result: dict[str, Any] = {"ok": False, "message": "Zeitüberschreitung bei der MQTT-Verbindung."}
    temp_cert: str | None = None
    try:
        cli = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"printhub-test-{int(time.time())}",
        )
        cli.username_pw_set("bblp", access_code)
        ctx, temp_cert = build_mqtt_ssl_context(tls_verify, tls_cert_pem)
        cli.tls_set_context(ctx)

        def _on_connect(c, _u, _f, rc, _p=None):
            if rc == 0:
                result["ok"] = True
                result["message"] = "MQTT-Verbindung erfolgreich hergestellt."
                c.subscribe(f"device/{serial}/report")
            else:
                result["ok"] = False
                result["message"] = f"Drucker hat die MQTT-Anmeldung abgelehnt (Code: {rc}). Bitte LAN Access Code und Developer Mode prüfen."
            connected_evt.set()

        cli.on_connect = _on_connect
        cli.connect(ip, port, keepalive=15)
        cli.loop_start()
        connected_evt.wait(timeout)
        cli.loop_stop()
        cli.disconnect()
    except OSError as exc:
        result["ok"] = False
        result["message"] = f"Drucker unter {ip}:{port} nicht erreichbar ({exc.strerror or type(exc).__name__})."
    except Exception as exc:
        result["ok"] = False
        result["message"] = f"MQTT-Test fehlgeschlagen: {type(exc).__name__}"
    finally:
        if temp_cert:
            try:
                Path(temp_cert).unlink(missing_ok=True)
            except OSError:
                pass
    return result


mqtt_manager = BambuMQTTManager()

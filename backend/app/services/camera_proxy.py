"""Centralized single-connection camera proxy for Bambu Lab printers.

Why single connection:
Most Bambu Lab printers accept only ONE concurrent camera stream (port 6000 TLS chamber-image
for A1/P1, or port 322 RTSPS for P2S/X1/H2). PrintHub maintains one upstream connection per
printer only while at least one viewer is watching, fans out JPEG frames as MJPEG/snapshot
to browsers, and closes cleanly after an idle timeout. Credentials NEVER reach the browser.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import socket
import ssl
import struct
import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field

from app.core.security import decrypt_secret
from app.models import CameraProtocol, Printer
from app.services.bambu_mqtt import resolve_camera_protocol

logger = logging.getLogger("printhub.camera")

JPEG_START = b"\xff\xd8"
JPEG_END = b"\xff\xd9"


def _build_bambu_cam_auth_packet(access_code: str) -> bytes:
    """Build Bambu port 6000 TLS chamber-image authentication packet (username 'bblp')."""
    buf = bytearray()
    buf += struct.pack("<I", 0x40)  # payload size
    buf += struct.pack("<I", 0x3000)  # command
    buf += struct.pack("<I", 0)
    buf += struct.pack("<I", 0)
    username = b"bblp".ljust(32, b"\x00")[:32]
    password = access_code.encode("utf-8").ljust(32, b"\x00")[:32]
    buf += username
    buf += password
    return bytes(buf)


@dataclass
class _CameraStreamHub:
    printer_id: int
    ip: str
    protocol: str
    port: int
    access_code: str
    custom_url: str | None = None
    idle_timeout: int = 30

    latest_frame: bytes | None = None
    last_frame_ts: float = 0.0
    last_viewer_ts: float = field(default_factory=time.monotonic)
    active_viewers: int = 0
    last_error: str | None = None
    task: asyncio.Task | None = None
    stop_flag: bool = False
    frame_event: asyncio.Event = field(default_factory=asyncio.Event)

    def ensure_running(self) -> None:
        self.last_viewer_ts = time.monotonic()
        if self.task is None or self.task.done():
            self.stop_flag = False
            self.task = asyncio.create_task(self._run_loop(), name=f"cam-proxy-{self.printer_id}")

    async def _run_loop(self) -> None:
        backoff = 2.0
        while not self.stop_flag:
            if self.active_viewers <= 0 and (time.monotonic() - self.last_viewer_ts) > self.idle_timeout:
                logger.debug("Camera %s idle timeout reached, releasing upstream.", self.printer_id)
                break
            try:
                if self.protocol == "chamber_6000":
                    await self._stream_chamber_6000()
                else:
                    await self._stream_rtsps_ffmpeg()
                backoff = 2.0
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.last_error = str(exc)
                logger.debug("Camera %s error: %s", self.printer_id, exc)
            if self.stop_flag:
                break
            await asyncio.sleep(backoff)
            backoff = min(30.0, backoff * 1.5)

    async def _stream_chamber_6000(self) -> None:
        """Read TLS JPEG frames from Bambu A1/A1 mini/P1P/P1S camera socket on port 6000."""
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE

        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.ip, self.port, ssl=ssl_ctx),
            timeout=8.0,
        )
        try:
            writer.write(_build_bambu_cam_auth_packet(self.access_code))
            await writer.drain()
            self.last_error = None

            while not self.stop_flag:
                if self.active_viewers <= 0 and (time.monotonic() - self.last_viewer_ts) > self.idle_timeout:
                    break
                header = await asyncio.wait_for(reader.readexactly(16), timeout=15.0)
                payload_size = struct.unpack("<I", header[0:4])[0]
                if payload_size <= 0 or payload_size > 10 * 1024 * 1024:
                    continue
                frame = await asyncio.wait_for(reader.readexactly(payload_size), timeout=15.0)
                if frame.startswith(JPEG_START):
                    self.latest_frame = frame
                    self.last_frame_ts = time.monotonic()
                    self.frame_event.set()
                    self.frame_event.clear()
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def _stream_rtsps_ffmpeg(self) -> None:
        """Pull RTSPS stream (port 322 on P2S/X1/H2) via ffmpeg and emit MJPEG frames."""
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            raise RuntimeError("FFmpeg ist im Backend-Container nicht verfügbar (erforderlich für RTSPS-Streams).")

        stream_url = self.custom_url or f"rtsps://bblp:{self.access_code}@{self.ip}:{self.port}/streaming/live/1"
        cmd = [
            ffmpeg_bin,
            "-loglevel", "error",
            "-rtsp_transport", "tcp",
            "-i", stream_url,
            "-vf", "scale='min(1280,iw)':-1",
            "-r", "10",
            "-q:v", "6",
            "-f", "image2pipe",
            "-vcodec", "mjpeg",
            "pipe:1",
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self.last_error = None
        buf = bytearray()
        try:
            assert proc.stdout is not None
            while not self.stop_flag:
                if self.active_viewers <= 0 and (time.monotonic() - self.last_viewer_ts) > self.idle_timeout:
                    break
                chunk = await asyncio.wait_for(proc.stdout.read(32768), timeout=15.0)
                if not chunk:
                    raise RuntimeError("Kamerastream wurde vom Drucker beendet (LAN Mode Liveview aktiv?).")
                buf.extend(chunk)
                while True:
                    start = buf.find(JPEG_START)
                    if start == -1:
                        buf.clear()
                        break
                    end = buf.find(JPEG_END, start + 2)
                    if end == -1:
                        break
                    frame = bytes(buf[start : end + 2])
                    del buf[: end + 2]
                    self.latest_frame = frame
                    self.last_frame_ts = time.monotonic()
                    self.frame_event.set()
                    self.frame_event.clear()
        finally:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except TimeoutError:
                    proc.kill()

    def stop(self) -> None:
        self.stop_flag = True
        if self.task and not self.task.done():
            self.task.cancel()


class CameraProxyManager:
    def __init__(self) -> None:
        self._hubs: dict[int, _CameraStreamHub] = {}

    def _get_or_create_hub(self, printer: Printer) -> _CameraStreamHub:
        protocol, default_port = resolve_camera_protocol(printer.model_code, printer.camera_protocol)
        port = printer.camera_port or default_port or (322 if protocol == "rtsps_322" else 6000)
        access_code = decrypt_secret(printer.access_code_enc) or ""
        custom_url = decrypt_secret(printer.camera_custom_url_enc)

        existing = self._hubs.get(printer.id)
        if existing and (
            existing.ip != printer.ip_address
            or existing.port != port
            or existing.protocol != protocol
            or existing.access_code != access_code
            or existing.custom_url != custom_url
        ):
            existing.stop()
            existing = None

        if existing is None:
            existing = _CameraStreamHub(
                printer_id=printer.id,
                ip=printer.ip_address,
                protocol=protocol,
                port=port,
                access_code=access_code,
                custom_url=custom_url,
            )
            self._hubs[printer.id] = existing
        return existing

    async def stream_mjpeg(self, printer: Printer) -> AsyncGenerator[bytes, None]:
        hub = self._get_or_create_hub(printer)
        hub.active_viewers += 1
        hub.ensure_running()
        try:
            if hub.latest_frame:
                yield (
                    b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                    + str(len(hub.latest_frame)).encode()
                    + b"\r\n\r\n"
                    + hub.latest_frame
                    + b"\r\n"
                )
            while True:
                hub.last_viewer_ts = time.monotonic()
                try:
                    await asyncio.wait_for(hub.frame_event.wait(), timeout=5.0)
                except TimeoutError:
                    continue
                if hub.latest_frame:
                    yield (
                        b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                        + str(len(hub.latest_frame)).encode()
                        + b"\r\n\r\n"
                        + hub.latest_frame
                        + b"\r\n"
                    )
        finally:
            hub.active_viewers = max(0, hub.active_viewers - 1)
            hub.last_viewer_ts = time.monotonic()

    async def get_snapshot(self, printer: Printer, wait_seconds: float = 4.0) -> bytes | None:
        hub = self._get_or_create_hub(printer)
        hub.ensure_running()
        if hub.latest_frame and (time.monotonic() - hub.last_frame_ts) < 5.0:
            return hub.latest_frame
        try:
            await asyncio.wait_for(hub.frame_event.wait(), timeout=wait_seconds)
        except TimeoutError:
            pass
        return hub.latest_frame

    def get_camera_status(self, printer_id: int) -> dict:
        hub = self._hubs.get(printer_id)
        if not hub:
            return {"active": False, "viewers": 0, "has_frame": False, "last_error": None}
        return {
            "active": hub.task is not None and not hub.task.done(),
            "viewers": hub.active_viewers,
            "has_frame": hub.latest_frame is not None,
            "last_error": hub.last_error,
        }

    def stop_printer(self, printer_id: int) -> None:
        hub = self._hubs.pop(printer_id, None)
        if hub:
            hub.stop()

    def stop_all(self) -> None:
        for pid in list(self._hubs.keys()):
            self.stop_printer(pid)


def test_camera_socket_sync(ip: str, model_code: str, camera_protocol: CameraProtocol, camera_port: int | None = None, timeout: float = 4.0) -> dict:
    """Quick TCP reachability check for printer camera port without stealing active stream."""
    proto, default_port = resolve_camera_protocol(model_code, camera_protocol)
    if proto == "none":
        return {"ok": False, "protocol": "none", "port": None, "message": "Kamera ist deaktiviert."}
    port = camera_port or default_port or (322 if proto == "rtsps_322" else 6000)
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            pass
        ffmpeg_ok = True if proto == "chamber_6000" else (shutil.which("ffmpeg") is not None)
        if not ffmpeg_ok:
            return {
                "ok": False,
                "protocol": proto,
                "port": port,
                "message": f"Kamera-Port {port} ist erreichbar, aber FFmpeg fehlt im Backend für RTSPS.",
            }
        return {
            "ok": True,
            "protocol": proto,
            "port": port,
            "message": f"Kamera-Port {ip}:{port} ({proto}) ist erreichbar.",
        }
    except OSError as exc:
        hint = (
            "Bitte stelle sicher, dass auf dem Drucker «LAN Mode Liveview» aktiviert ist."
            if proto == "rtsps_322"
            else "Bitte prüfe unter Einstellungen -> Kameraoptionen, ob die Kamera aktiviert ist."
        )
        return {
            "ok": False,
            "protocol": proto,
            "port": port,
            "message": f"Kamera-Port {ip}:{port} nicht erreichbar ({exc.strerror or type(exc).__name__}). {hint}",
        }


camera_proxy = CameraProxyManager()

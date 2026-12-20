#!/usr/bin/env python3
"""
boAt Nirvana Space Laptop Control - Complete Single-File Script
Includes real BLE GATT (bleak) & Classic RFCOMM (socket) transports,
endpoint probing, and the source-grounded Airoha protocol layer.

Usage:
  python3 nirvana_space_ctl.py scan
  python3 nirvana_space_ctl.py probe-ble <MAC_ADDRESS>
  python3 nirvana_space_ctl.py probe-rfcomm <MAC_ADDRESS>
  python3 nirvana_space_ctl.py spatial-read-ble <MAC> <WRITE_UUID> <NOTIFY_UUID>
  python3 nirvana_space_ctl.py spatial-set-ble <MAC> <WRITE_UUID> <NOTIFY_UUID> <on|off>
  python3 nirvana_space_ctl.py spatial-read-rfcomm <MAC> <CHANNEL>
  python3 nirvana_space_ctl.py eq-info [PRESET_NAME]
"""

from __future__ import annotations

import argparse
import asyncio
import enum
import socket
import sys
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Callable, Dict, Generic, List, Optional, Tuple, TypeVar

try:
    from bleak import BleakClient, BleakScanner
    HAS_BLEAK = True
except ImportError:
    BleakClient = None  # type: ignore
    BleakScanner = None  # type: ignore
    HAS_BLEAK = False

T = TypeVar("T")


# =============================================================================
# 1. Core State & Result Models
# =============================================================================

class Outcome(enum.Enum):
    OK = "ok"
    UNSUPPORTED = "unsupported"
    NOT_CONNECTED = "not-connected"
    TIMEOUT = "timeout"
    MALFORMED_RESPONSE = "malformed-response"
    ERROR = "error"


class StateKind(enum.Enum):
    KNOWN = "known"
    UNKNOWN = "unknown"
    STALE = "stale"


@dataclass
class DeviceValue(Generic[T]):
    kind: StateKind
    value: Optional[T] = None
    updated_at: Optional[float] = None
    raw: Any = None

    @classmethod
    def known(cls, value: T, raw: Any = None) -> DeviceValue[T]:
        return cls(StateKind.KNOWN, value=value, updated_at=time.time(), raw=raw)

    @classmethod
    def unknown(cls, raw: Any = None) -> DeviceValue[T]:
        return cls(StateKind.UNKNOWN, value=None, updated_at=None, raw=raw)


@dataclass
class Result(Generic[T]):
    outcome: Outcome
    data: Optional[T] = None
    error: Optional[str] = None
    raw: Any = None


# =============================================================================
# 2. Protocol Constants & Encoders (Source-Grounded for Nirvana Space)
# =============================================================================

# Spatial Audio (Airoha Custom Command, response type 0x5B / decimal 91)
SPATIAL_CMD_READ = bytes.fromhex("05 5A 03 00 23 03 08")
SPATIAL_CMD_SET_ON = bytes.fromhex("05 5A 04 00 22 03 08 01")
SPATIAL_CMD_SET_OFF = bytes.fromhex("05 5A 04 00 22 03 08 00")

SPATIAL_RESP_ON = bytes.fromhex("05 5B 04 00 23 03 08 01")
SPATIAL_RESP_OFF = bytes.fromhex("05 5B 04 00 23 03 08 00")


def parse_spatial_response(data: bytes) -> DeviceValue[bool]:
    if data == SPATIAL_RESP_ON:
        return DeviceValue.known(True, raw=data)
    if data == SPATIAL_RESP_OFF:
        return DeviceValue.known(False, raw=data)
    return DeviceValue.unknown(raw=data)


# ANC / Normal / SpeakThru (AirohaAncSettings.UI_ANC_FILTER)
class AirohaAncFilter(enum.IntEnum):
    OFF = 0
    ANC1 = 1
    ANC2 = 2
    ANC3 = 3
    PASS_THROUGH1 = 4
    PASS_THROUGH2 = 5
    PASS_THROUGH3 = 6
    ANC4 = 7


class AncUiMode(enum.Enum):
    DEFAULT = "default"       # ancMode=0, filter=OFF(0), gain=0
    ANC = "anc"               # ancMode=1, filter=ANC3(3), gain=0
    SPEAK_THRU = "speak_thru" # ancMode=1, filter=PassThrough2(5), gain=0
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class AncSetting:
    anc_mode: int
    anc_filter: int
    gain: float = 0.0

    def to_ui_mode(self) -> AncUiMode:
        if self.anc_filter == AirohaAncFilter.OFF and self.anc_mode == 0:
            return AncUiMode.DEFAULT
        if self.anc_filter == AirohaAncFilter.ANC3 and self.anc_mode == 1:
            return AncUiMode.ANC
        if self.anc_filter == AirohaAncFilter.PASS_THROUGH2 and self.anc_mode == 1:
            return AncUiMode.SPEAK_THRU
        return AncUiMode.UNKNOWN


ANC_UI_MAP: Dict[AncUiMode, AncSetting] = {
    AncUiMode.DEFAULT: AncSetting(anc_mode=0, anc_filter=AirohaAncFilter.OFF, gain=0.0),
    AncUiMode.ANC: AncSetting(anc_mode=1, anc_filter=AirohaAncFilter.ANC3, gain=0.0),
    AncUiMode.SPEAK_THRU: AncSetting(anc_mode=1, anc_filter=AirohaAncFilter.PASS_THROUGH2, gain=0.0),
}


# Gestures (IDs 3, 4, 7, 8)
class GestureId(enum.IntEnum):
    LEFT_DOUBLE_TAP = 3
    RIGHT_DOUBLE_TAP = 4
    LEFT_TRIPLE_TAP = 7
    RIGHT_TRIPLE_TAP = 8


class GestureActionId(enum.IntEnum):
    DISABLE = 0
    VOLUME_UP = 1
    VOLUME_DOWN = 2
    ANC_CONTROL = 3  # Excluded from Nirvana Space picker
    NEXT = 6
    PREVIOUS = 7
    PLAY_PAUSE = 8
    DEFAULT = 209


PICKER_ALLOWED_ACTIONS = {
    GestureActionId.DEFAULT,
    GestureActionId.DISABLE,
    GestureActionId.PLAY_PAUSE,
    GestureActionId.NEXT,
    GestureActionId.PREVIOUS,
    GestureActionId.VOLUME_UP,
    GestureActionId.VOLUME_DOWN,
}


# 7-Band EQ (Family 1 / C6355pc)
EQ_CENTERS_HZ: Tuple[int, ...] = (60, 120, 250, 750, 2000, 6000, 15000)
EQ_SAMPLE_RATE_HZ = 44100
EQ_BAND_TYPE = 2
EQ_CATEGORY_DEFAULT = 1
EQ_CATEGORY_CUSTOM = 101
EQ_CUSTOM_Q = 2.0


@dataclass(frozen=True)
class EqBand:
    frequency_hz: int
    gain_db: float
    q: float
    band_type: int = EQ_BAND_TYPE
    sample_rate_hz: int = EQ_SAMPLE_RATE_HZ


@dataclass(frozen=True)
class EqPreset:
    name: str
    gains_db: Tuple[float, ...]
    q_values: Tuple[float, ...]


EQ_PRESETS: Dict[str, EqPreset] = {
    "DEFAULT": EqPreset("DEFAULT", (0, 0, 0, 0, 0, 0, 0), (2, 2, 2, 2, 2, 2, 2)),
    "BALANCED": EqPreset("BALANCED", (-2, -1, 1, 1, 1, -2, -2), (1, 4, 2, 1.5, 2, 0.8, 0.8)),
    "POP": EqPreset("POP", (0, 2.5, 2.5, 0, -4.5, -3, -3), (1, 4, 2, 2, 2, 0.2, 0.2)),
    "ROCK": EqPreset("ROCK", (3, 2.5, -0.5, 3, -3.5, -3, -2), (1, 4, 2, 1.5, 2, 0.8, 0.8)),
    "JAZZ": EqPreset("JAZZ", (0.5, 1.5, 0, 0, 0, 2, 2), (0.3, 0.3, 2, 1.5, 0.5, 0.3, 0.3)),
    "COUNTRY": EqPreset("COUNTRY", (2, 3, 0, 0, 2, 2, 2.5), (0.2, 3, 2, 1.5, 0.5, 0.3, 0.3)),
}


def progress_to_gain_db(progress: int) -> float:
    clamped = max(0, min(1000, int(progress)))
    return round(-5.0 + 0.01 * clamped, 2)


def gain_db_to_progress(gain_db: float) -> int:
    return max(0, min(1000, int(round((gain_db + 5.0) / 0.01))))


def build_eq_payload(preset_name: str) -> Tuple[int, Optional[List[EqBand]]]:
    key = preset_name.upper()
    if key not in EQ_PRESETS:
        raise ValueError(f"Unknown preset '{preset_name}'. Valid: {', '.join(EQ_PRESETS)}")
    if key == "DEFAULT":
        return EQ_CATEGORY_DEFAULT, None
    preset = EQ_PRESETS[key]
    bands = [
        EqBand(EQ_CENTERS_HZ[i], float(preset.gains_db[i]), float(preset.q_values[i]))
        for i in range(len(EQ_CENTERS_HZ))
    ]
    return EQ_CATEGORY_CUSTOM, bands


# Battery Android display quirk (Constants.m12342I)
def android_battery_display_round(pct: int) -> int:
    if pct <= 0:
        return 0
    if pct >= 100:
        return 100
    return min(100, ((pct // 10) + 1) * 10)


# =============================================================================
# 3. Transports: Real BLE GATT (bleak) & Classic RFCOMM (socket)
# =============================================================================

class ByteTransport(ABC):
    @abstractmethod
    async def connect(self) -> None: ...

    @abstractmethod
    async def disconnect(self) -> None: ...

    @abstractmethod
    async def send(self, payload: bytes) -> None: ...

    @abstractmethod
    def set_notify_handler(self, cb: Optional[Callable[[bytes], None]]) -> None: ...


class BleGattTransport(ByteTransport):
    def __init__(self, address: str, write_uuid: str, notify_uuid: str, timeout_s: float = 10.0) -> None:
        if not HAS_BLEAK:
            raise RuntimeError("bleak is not installed. Run: pip install bleak")
        self.address = address
        self.write_uuid = write_uuid
        self.notify_uuid = notify_uuid
        self.timeout_s = timeout_s
        self._client: Optional[BleakClient] = None
        self._on_notify: Optional[Callable[[bytes], None]] = None

    def set_notify_handler(self, cb: Optional[Callable[[bytes], None]]) -> None:
        self._on_notify = cb

    def _handle_notify(self, _sender: Any, data: bytearray) -> None:
        if self._on_notify:
            self._on_notify(bytes(data))

    async def connect(self) -> None:
        self._client = BleakClient(self.address, timeout=self.timeout_s)
        await self._client.connect()
        await self._client.start_notify(self.notify_uuid, self._handle_notify)

    async def disconnect(self) -> None:
        if self._client and self._client.is_connected:
            try:
                await self._client.stop_notify(self.notify_uuid)
            finally:
                await self._client.disconnect()
        self._client = None

    async def send(self, payload: bytes, response: bool = False) -> None:
        if not self._client or not self._client.is_connected:
            raise RuntimeError("BLE GATT transport is not connected")
        await self._client.write_gatt_char(self.write_uuid, payload, response=response)


class RfcommTransport(ByteTransport):
    def __init__(self, mac_address: str, channel: int, timeout_s: float = 5.0) -> None:
        if not hasattr(socket, "AF_BLUETOOTH"):
            raise RuntimeError("This Python build does not support AF_BLUETOOTH / RFCOMM.")
        self.mac_address = mac_address
        self.channel = channel
        self.timeout_s = timeout_s
        self._sock: Optional[socket.socket] = None
        self._on_notify: Optional[Callable[[bytes], None]] = None
        self._reader_task: Optional[asyncio.Task[None]] = None

    def set_notify_handler(self, cb: Optional[Callable[[bytes], None]]) -> None:
        self._on_notify = cb

    async def connect(self) -> None:
        s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
        s.settimeout(self.timeout_s)
        await asyncio.get_running_loop().run_in_executor(None, s.connect, (self.mac_address, self.channel))
        s.setblocking(False)
        self._sock = s
        self._reader_task = asyncio.create_task(self._read_loop())

    async def _read_loop(self) -> None:
        loop = asyncio.get_running_loop()
        while self._sock is not None:
            try:
                data = await loop.sock_recv(self._sock, 1024)
                if not data:
                    break
                if self._on_notify:
                    self._on_notify(data)
            except asyncio.CancelledError:
                break
            except OSError:
                break

    async def disconnect(self) -> None:
        if self._reader_task:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except asyncio.CancelledError:
                pass
            self._reader_task = None
        if self._sock:
            self._sock.close()
            self._sock = None

    async def send(self, payload: bytes) -> None:
        if not self._sock:
            raise RuntimeError("RFCOMM transport is not connected")
        await asyncio.get_running_loop().sock_sendall(self._sock, payload)


# =============================================================================
# 4. Raw Custom-Command Session (Spatial Audio read/write + readback)
# =============================================================================

class NirvanaCustomSession:
    def __init__(self, transport: ByteTransport, timeout_s: float = 5.0) -> None:
        self.transport = transport
        self.timeout_s = timeout_s
        self._lock = asyncio.Lock()
        self._pending: Optional[asyncio.Future[bytes]] = None
        self.transport.set_notify_handler(self._on_rx)

    def _on_rx(self, data: bytes) -> None:
        print(f"  [RX] {data.hex(' ')}")
        if self._pending and not self._pending.done():
            self._pending.set_result(data)

    async def connect(self) -> None:
        await self.transport.connect()

    async def disconnect(self) -> None:
        if self._pending and not self._pending.done():
            self._pending.cancel()
        self.transport.set_notify_handler(None)
        await self.transport.disconnect()

    async def _send_and_wait(self, payload: bytes) -> Result[bytes]:
        loop = asyncio.get_running_loop()
        self._pending = loop.create_future()
        try:
            print(f"  [TX] {payload.hex(' ')}")
            await self.transport.send(payload)
            resp = await asyncio.wait_for(self._pending, timeout=self.timeout_s)
            return Result(Outcome.OK, data=resp, raw=resp)
        except asyncio.TimeoutError:
            return Result(Outcome.TIMEOUT, error="No response before timeout")
        except Exception as exc:
            return Result(Outcome.ERROR, error=str(exc))
        finally:
            self._pending = None

    async def read_spatial_audio(self) -> Result[DeviceValue[bool]]:
        async with self._lock:
            res = await self._send_and_wait(SPATIAL_CMD_READ)
            if res.outcome != Outcome.OK or res.data is None:
                return Result(res.outcome, data=DeviceValue.unknown(), error=res.error)
            dv = parse_spatial_response(res.data)
            if dv.kind == StateKind.UNKNOWN:
                return Result(Outcome.MALFORMED_RESPONSE, data=dv, error="Unrecognized spatial response", raw=res.data)
            return Result(Outcome.OK, data=dv, raw=res.data)

    async def set_spatial_audio(self, enabled: bool) -> Result[DeviceValue[bool]]:
        cmd = SPATIAL_CMD_SET_ON if enabled else SPATIAL_CMD_SET_OFF
        async with self._lock:
            print(f"  [TX] {cmd.hex(' ')}")
            await self.transport.send(cmd)
            await asyncio.sleep(0.15)
            # App's onChanged handler is empty -> always re-read to confirm
            res = await self._send_and_wait(SPATIAL_CMD_READ)
            if res.outcome != Outcome.OK or res.data is None:
                return Result(res.outcome, data=DeviceValue.unknown(), error=res.error)
            dv = parse_spatial_response(res.data)
            if dv.kind == StateKind.UNKNOWN:
                return Result(Outcome.MALFORMED_RESPONSE, data=dv, error="Unrecognized spatial readback", raw=res.data)
            return Result(Outcome.OK, data=dv, raw=res.data)


# =============================================================================
# 5. Discovery & Probing Helpers
# =============================================================================

async def cmd_scan(timeout_s: float = 6.0) -> None:
    if not HAS_BLEAK:
        print("Error: bleak is not installed. Run: pip install bleak", file=sys.stderr)
        sys.exit(1)
    print(f"Scanning BLE devices ({timeout_s}s)...")
    devices = await BleakScanner.discover(timeout=timeout_s)
    if not devices:
        print("No BLE devices found.")
        return
    for d in devices:
        name = d.name or "(unnamed)"
        marker = "  <-- MATCH" if "nirvana" in name.lower() or "boat" in name.lower() else ""
        print(f"  {d.address:20s}  {name}{marker}")


async def cmd_probe_ble(address: str) -> None:
    if not HAS_BLEAK:
        print("Error: bleak is not installed. Run: pip install bleak", file=sys.stderr)
        sys.exit(1)
    print(f"Connecting to {address} to enumerate GATT services...")
    async with BleakClient(address, timeout=12.0) as client:
        print(f"Connected: {client.is_connected}")
        for svc in client.services:
            print(f"\nService: {svc.uuid} ({svc.description})")
            for ch in svc.characteristics:
                props = ",".join(ch.properties)
                print(f"  Char: {ch.uuid}  [{props}]")


def cmd_probe_rfcomm(mac_address: str) -> None:
    if not hasattr(socket, "AF_BLUETOOTH"):
        print("Error: Python build lacks AF_BLUETOOTH / RFCOMM support.", file=sys.stderr)
        sys.exit(1)
    print(f"Probing RFCOMM channels 1..30 on {mac_address}...")
    open_channels: List[int] = []
    for ch in range(1, 31):
        s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
        s.settimeout(1.5)
        try:
            s.connect((mac_address, ch))
            print(f"  [OPEN] channel {ch}")
            open_channels.append(ch)
        except OSError:
            pass
        finally:
            s.close()
    if not open_channels:
        print("No open RFCOMM channels found.")


# =============================================================================
# 6. CLI Entrypoint
# =============================================================================

async def _run_spatial(transport: ByteTransport, set_value: Optional[bool]) -> None:
    session = NirvanaCustomSession(transport)
    await session.connect()
    try:
        if set_value is None:
            res = await session.read_spatial_audio()
        else:
            res = await session.set_spatial_audio(set_value)
        print(f"Outcome: {res.outcome.value}")
        if res.data is not None:
            print(f"State:   {res.data.kind.value} value={res.data.value}")
        if res.error:
            print(f"Error:   {res.error}")
    finally:
        await session.disconnect()


def main() -> None:
    parser = argparse.ArgumentParser(description="boAt Nirvana Space Laptop Control")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan", help="Scan nearby BLE devices")
    p_scan.add_argument("--timeout", type=float, default=6.0)

    p_pble = sub.add_parser("probe-ble", help="Dump BLE GATT services & characteristics")
    p_pble.add_argument("mac")

    p_prf = sub.add_parser("probe-rfcomm", help="Probe Classic Bluetooth RFCOMM channels 1..30")
    p_prf.add_argument("mac")

    p_srb = sub.add_parser("spatial-read-ble", help="Read Spatial Audio state over BLE GATT")
    p_srb.add_argument("mac")
    p_srb.add_argument("write_uuid")
    p_srb.add_argument("notify_uuid")

    p_ssb = sub.add_parser("spatial-set-ble", help="Set Spatial Audio on/off over BLE GATT")
    p_ssb.add_argument("mac")
    p_ssb.add_argument("write_uuid")
    p_ssb.add_argument("notify_uuid")
    p_ssb.add_argument("state", choices=["on", "off"])

    p_srr = sub.add_parser("spatial-read-rfcomm", help="Read Spatial Audio state over RFCOMM")
    p_srr.add_argument("mac")
    p_srr.add_argument("channel", type=int)

    p_eq = sub.add_parser("eq-info", help="Print Nirvana Space 7-band EQ preset payload")
    p_eq.add_argument("preset", nargs="?", default="BALANCED")

    args = parser.parse_args()

    if args.cmd == "scan":
        asyncio.run(cmd_scan(args.timeout))
    elif args.cmd == "probe-ble":
        asyncio.run(cmd_probe_ble(args.mac))
    elif args.cmd == "probe-rfcomm":
        cmd_probe_rfcomm(args.mac)
    elif args.cmd == "spatial-read-ble":
        tx = BleGattTransport(args.mac, args.write_uuid, args.notify_uuid)
        asyncio.run(_run_spatial(tx, None))
    elif args.cmd == "spatial-set-ble":
        tx = BleGattTransport(args.mac, args.write_uuid, args.notify_uuid)
        asyncio.run(_run_spatial(tx, args.state == "on"))
    elif args.cmd == "spatial-read-rfcomm":
        tx = RfcommTransport(args.mac, args.channel)
        asyncio.run(_run_spatial(tx, None))
    elif args.cmd == "eq-info":
        cat, bands = build_eq_payload(args.preset)
        print(f"Preset: {args.preset.upper()} -> category={cat}")
        if bands is None:
            print("  Custom payload: None (resets to DEFAULT)")
        else:
            for b in bands:
                print(
                    f"  {b.frequency_hz:5d} Hz | gain={b.gain_db:+5.1f} dB "
                    f"(slider={gain_db_to_progress(b.gain_db):4d}) | Q={b.q:.1f} | "
                    f"type={b.band_type} | sr={b.sample_rate_hz}"
                )


if __name__ == "__main__":
    main()

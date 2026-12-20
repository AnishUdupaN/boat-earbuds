#!/usr/bin/env python3
"""
boAt Nirvana Space - Zero-Dependency RFCOMM Backend & Web Server
Uses ONLY Python stdlib (socket, http.server, json, threading).
Must be run with a Python build that supports AF_BLUETOOTH (e.g. system python3 on Fedora).

Default target (verified on hardware):
  MAC:     90:A0:BE:BA:88:89
  Channel: 3
"""

from __future__ import annotations

import json
import os
import socket
import struct
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Deque, Dict, List, Optional, Tuple
from urllib.parse import urlparse

DEFAULT_MAC = os.environ.get("BOAT_MAC", "90:A0:BE:BA:88:89")
DEFAULT_CHANNEL = int(os.environ.get("BOAT_CHANNEL", "3"))
DEFAULT_HOST = os.environ.get("BOAT_HOST", "127.0.0.1")
DEFAULT_PORT = int(os.environ.get("BOAT_PORT", "8765"))

# =============================================================================
# Verified Airoha AB1562E Commands (05 5A TX / 05 5B RX / 05 5D Push)
# =============================================================================

SPATIAL_CMD_READ = bytes.fromhex("05 5A 03 00 23 03 08")
SPATIAL_CMD_SET_ON = bytes.fromhex("05 5A 04 00 22 03 08 01")
SPATIAL_CMD_SET_OFF = bytes.fromhex("05 5A 04 00 22 03 08 00")
SPATIAL_RESP_ON = bytes.fromhex("05 5B 04 00 23 03 08 01")
SPATIAL_RESP_OFF = bytes.fromhex("05 5B 04 00 23 03 08 00")

CMD_BUILD_VERSION = bytes.fromhex("05 5A 02 00 08 1E")

CMD_ANC_READ = bytes.fromhex("05 5A 04 00 01 09 05 00")
CMD_ANC_SET_OFF = bytes.fromhex("05 5A 05 00 06 0E 00 0B 01")
CMD_ANC_SET_ANC3 = bytes.fromhex("05 5A 07 00 06 0E 00 0A 03 01 01")
CMD_ANC_SET_PT2 = bytes.fromhex("05 5A 07 00 06 0E 00 0A 0A 04 01")
CMD_ANC_GAIN_ZERO = bytes.fromhex("05 5A 07 00 06 0E 00 0F 00 00 01")

ANC_SELECTOR_NAMES: Dict[int, str] = {
    0x00: "OFF",
    0x01: "ANC1",
    0x02: "ANC2",
    0x03: "ANC3",
    0x04: "ANC4",
    0x09: "PassThrough1",
    0x0A: "PassThrough2",
    0x0B: "PassThrough3",
}

CMD_BATTERY_AGENT = bytes.fromhex("05 5A 03 00 D6 0C 00")

CMD_AUTO_PLAY_READ = bytes.fromhex("05 5A 02 00 11 2C")
CMD_AUTO_PLAY_ON = bytes.fromhex("05 5A 03 00 10 2C 01")
CMD_AUTO_PLAY_OFF = bytes.fromhex("05 5A 03 00 10 2C 00")

CMD_EQ_GROUP_READ = bytes.fromhex("05 5A 04 00 01 09 00 00")

CMD_GESTURE_READ = bytes.fromhex("05 5A 02 00 0B 0A")

GESTURE_KEY_NAMES: Dict[int, str] = {
    0x05: "Double-Tap (L2/R2)",
    0x06: "Triple-Tap (L3/R3)",
}

# Exact action short (LE16) + 32-bit mask (LE) from hy5.m30116c()
GESTURE_ACTIONS: Dict[str, Dict[str, Any]] = {
    "disable":    {"name": "Disable / None",          "short": 0x0000, "mask": "FF FF FF FF"},
    "play_pause": {"name": "Play / Pause",            "short": 0x0053, "mask": "08 00 00 00"},
    "next":       {"name": "Next Track",              "short": 0x005A, "mask": "08 00 00 00"},
    "prev":       {"name": "Previous Track",          "short": 0x005B, "mask": "08 00 00 00"},
    "vol_up":     {"name": "Volume Up",               "short": 0x000A, "mask": "78 07 01 01"},
    "vol_down":   {"name": "Volume Down",             "short": 0x000B, "mask": "78 07 01 01"},
    "anc":        {"name": "ANC",                     "short": 0x0094, "mask": "FE 07 00 00"},
    "pt":         {"name": "PassThrough",             "short": 0x008B, "mask": "FE 07 00 00"},
    "anc_pt":     {"name": "ANC / PassThrough Toggle","short": 0x00BD, "mask": "FE 07 00 00"},
    "siri":       {"name": "Siri / Assistant",        "short": 0x0033, "mask": "08 00 00 00"},
    "eq":         {"name": "EQ Switch",               "short": 0x0061, "mask": "08 00 00 00"},
}

GESTURE_ACTION_BY_SHORT: Dict[int, str] = {v["short"]: v["name"] for v in GESTURE_ACTIONS.values()}

EQ_CENTERS_HZ = [60, 120, 250, 750, 2000, 6000, 15000]
EQ_PRESETS: Dict[str, Dict[str, Any]] = {
    "DEFAULT":  {"group": 0, "gains": [0, 0, 0, 0, 0, 0, 0],           "q": [2, 2, 2, 2, 2, 2, 2]},
    "BALANCED": {"group": 1, "gains": [-2, -1, 1, 1, 1, -2, -2],       "q": [1, 4, 2, 1.5, 2, 0.8, 0.8]},
    "POP":      {"group": 2, "gains": [0, 2.5, 2.5, 0, -4.5, -3, -3],  "q": [1, 4, 2, 2, 2, 0.2, 0.2]},
    "ROCK":     {"group": 3, "gains": [3, 2.5, -0.5, 3, -3.5, -3, -2], "q": [1, 4, 2, 1.5, 2, 0.8, 0.8]},
    "JAZZ":     {"group": 4, "gains": [0.5, 1.5, 0, 0, 0, 2, 2],       "q": [0.3, 0.3, 2, 1.5, 0.5, 0.3, 0.3]},
    "COUNTRY":  {"group": 5, "gains": [2, 3, 0, 0, 2, 2, 2.5],         "q": [0.2, 3, 2, 1.5, 0.5, 0.3, 0.3]},
}


# =============================================================================
# Frame Parser
# =============================================================================

def parse_frames(data: bytes) -> List[Tuple[int, int, bytes, bytes]]:
    frames: List[Tuple[int, int, bytes, bytes]] = []
    i = 0
    n = len(data)
    while i + 6 <= n:
        if data[i] != 0x05 or data[i + 1] not in (0x5A, 0x5B, 0x5D):
            i += 1
            continue
        length = int.from_bytes(data[i + 2 : i + 4], "little")
        total = 4 + length
        if length < 2 or i + total > n:
            break
        msg_type = data[i + 1]
        opcode = int.from_bytes(data[i + 4 : i + 6], "little")
        payload = data[i + 6 : i + total]
        raw = data[i : i + total]
        frames.append((msg_type, opcode, payload, raw))
        i += total
    return frames


# =============================================================================
# RFCOMM Controller
# =============================================================================

class NirvanaRfcommController:
    def __init__(self, mac: str, channel: int, timeout_s: float = 2.5) -> None:
        self.mac = mac
        self.channel = channel
        self.timeout_s = timeout_s
        self._lock = threading.Lock()
        self._sock: Optional[socket.socket] = None
        self.connected = False

        self.firmware: Dict[str, Any] = {"version": None, "build_date": None, "raw": None}
        self.spatial_state: Dict[str, Any] = {"kind": "unknown", "value": None, "updated_at": None, "raw": None}
        self.anc_state: Dict[str, Any] = {"kind": "unknown", "selector": None, "label": "unknown", "gain": None, "updated_at": None, "raw": None}
        self.battery: Dict[str, Any] = {"agent": None, "partner": None, "box": None, "updated_at": None}
        self.auto_play: Dict[str, Any] = {"kind": "unknown", "value": None, "updated_at": None, "raw": None}
        self.eq_group: Dict[str, Any] = {"kind": "unknown", "index": None, "updated_at": None, "raw": None}
        self.gestures: List[Dict[str, Any]] = []
        self.last_error: Optional[str] = None
        self.logs: Deque[Dict[str, Any]] = deque(maxlen=150)

    def _log(self, direction: str, message: str) -> None:
        self.logs.append({"ts": time.strftime("%H:%M:%S"), "dir": direction, "msg": message})

    def _handle_frame_locked(self, msg_type: int, opcode: int, payload: bytes, raw: bytes) -> None:
        now = time.time()

        if msg_type == 0x5D and opcode == 0x0004 and len(payload) == 4 and payload[:3] == b"\x01\x00\x01":
            val = payload[3]
            if val in (0, 1):
                self.spatial_state = {"kind": "known", "value": bool(val), "updated_at": now, "raw": raw.hex(" ")}
                self._log("EVT", f"Spatial -> {'ON' if val else 'OFF'}")
            return

        if opcode == 0x0CD6 and len(payload) >= 3 and payload[0] == 0x00:
            pct = payload[2]
            if 0 <= pct <= 100:
                self.battery["agent"] = pct
                self.battery["updated_at"] = now
                self._log("EVT", f"Battery (agent) -> {pct}%")
            return

        if opcode == 0x0901 and len(payload) >= 4:
            module = int.from_bytes(payload[0:2], "little")
            if payload[2] != 0x00:
                return
            if module == 0x0005:
                sel = payload[3]
                gain = struct.unpack_from("<h", payload, 4)[0] / 100.0 if len(payload) >= 6 else None
                label = ANC_SELECTOR_NAMES.get(sel, f"Unknown(0x{sel:02X})")
                self.anc_state = {"kind": "known", "selector": sel, "label": label, "gain": gain, "updated_at": now, "raw": raw.hex(" ")}
                self._log("EVT", f"ANC -> {label}" + (f" (gain={gain:.2f})" if gain is not None else ""))
            elif module == 0x0000:
                self.eq_group = {"kind": "known", "index": payload[3], "updated_at": now, "raw": raw.hex(" ")}
                self._log("EVT", f"EQ Group -> {payload[3]}")
            elif module == 0x0065 and 0 <= payload[3] <= 100:
                self.battery["agent"] = payload[3]
                self.battery["updated_at"] = now
            elif module == 0x0066 and 0 <= payload[3] <= 100:
                self.battery["partner"] = payload[3]
                self.battery["updated_at"] = now
            elif module == 0x0067 and 0 <= payload[3] <= 100:
                self.battery["box"] = payload[3]
                self.battery["updated_at"] = now
            return

        if opcode == 0x0A0B:
            parsed: List[Dict[str, Any]] = []
            offset = 0
            while offset + 8 <= len(payload):
                rec = payload[offset : offset + 8]
                key_code = rec[0]
                action_short = int.from_bytes(rec[2:4], "little")
                parsed.append({
                    "key_code": f"0x{key_code:02X}",
                    "key_name": GESTURE_KEY_NAMES.get(key_code, f"Key 0x{key_code:02X}"),
                    "action_short": f"0x{action_short:04X}",
                    "action_name": GESTURE_ACTION_BY_SHORT.get(action_short, f"Unknown(0x{action_short:04X})"),
                    "mask": rec[4:8].hex(" "),
                })
                offset += 8
            self.gestures = parsed
            self._log("EVT", f"Gestures map read: {len(parsed)} record(s)")

    def _drain_locked(self) -> None:
        if self._sock is None:
            return
        self._sock.setblocking(False)
        try:
            while True:
                stale = self._sock.recv(2048)
                if not stale:
                    break
                self._log("RX*", stale.hex(" "))
                for f in parse_frames(stale):
                    self._handle_frame_locked(*f)
        except (BlockingIOError, OSError):
            pass
        finally:
            self._sock.setblocking(True)
            self._sock.settimeout(self.timeout_s)

    def _ensure_socket_locked(self) -> socket.socket:
        if not hasattr(socket, "AF_BLUETOOTH"):
            raise RuntimeError("This Python build lacks AF_BLUETOOTH. Run with system python3.")
        if self._sock is None:
            s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
            s.settimeout(self.timeout_s)
            s.connect((self.mac, self.channel))
            self._sock = s
            self.connected = True
            self._log("SYS", f"Connected RFCOMM {self.mac} ch {self.channel}")
        return self._sock

    def _close_socket_locked(self, mark_stale: bool = True) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self.connected = False
        if mark_stale:
            if self.spatial_state["kind"] == "known":
                self.spatial_state["kind"] = "stale"
            if self.anc_state["kind"] == "known":
                self.anc_state["kind"] = "stale"
        self._log("SYS", "Disconnected")

    def _txrx_locked(self, payload: bytes, wait_reply: bool = True) -> Optional[bytes]:
        s = self._ensure_socket_locked()
        self._drain_locked()
        self._log("TX", payload.hex(" "))
        s.sendall(payload)
        if not wait_reply:
            return None
        try:
            resp = s.recv(2048)
            if not resp:
                self._close_socket_locked()
                raise RuntimeError("RFCOMM connection closed by earbuds")
            self._log("RX", resp.hex(" "))
            for f in parse_frames(resp):
                self._handle_frame_locked(*f)
            return resp
        except socket.timeout:
            self._log("ERR", "Timeout waiting for response")
            return None

    def connect(self) -> Dict[str, Any]:
        with self._lock:
            try:
                self._ensure_socket_locked()
                self.last_error = None
            except Exception as exc:
                self._close_socket_locked()
                self.last_error = str(exc)
            return self._snapshot_locked()

    def disconnect(self) -> Dict[str, Any]:
        with self._lock:
            self._close_socket_locked(mark_stale=True)
            self.last_error = None
            return self._snapshot_locked()

    def read_firmware(self) -> Dict[str, Any]:
        with self._lock:
            try:
                resp = self._txrx_locked(CMD_BUILD_VERSION, wait_reply=True)
                if resp:
                    strings = [s.decode("ascii", errors="ignore") for s in resp[6:].split(b"\x00") if len(s) >= 6]
                    self.firmware = {
                        "version": strings[0] if len(strings) >= 1 else None,
                        "build_date": strings[1] if len(strings) >= 2 else None,
                        "raw": resp.hex(" "),
                    }
                    self.last_error = None
            except Exception as exc:
                self._close_socket_locked()
                self.last_error = str(exc)
            return self._snapshot_locked()

    def read_battery(self) -> Dict[str, Any]:
        with self._lock:
            try:
                self._txrx_locked(CMD_BATTERY_AGENT, wait_reply=True)
                self.last_error = None
            except Exception as exc:
                self._close_socket_locked()
                self.last_error = str(exc)
            return self._snapshot_locked()

    def read_anc(self) -> Dict[str, Any]:
        with self._lock:
            try:
                self._txrx_locked(CMD_ANC_READ, wait_reply=True)
                self.last_error = None
            except Exception as exc:
                self._close_socket_locked()
                self.last_error = str(exc)
            return self._snapshot_locked()

    def set_anc(self, mode: str) -> Dict[str, Any]:
        cmd = {"off": CMD_ANC_SET_OFF, "anc3": CMD_ANC_SET_ANC3, "pt2": CMD_ANC_SET_PT2}.get(mode.lower())
        if cmd is None:
            with self._lock:
                self.last_error = f"Unknown ANC mode: {mode}"
                return self._snapshot_locked()
        with self._lock:
            try:
                self._txrx_locked(cmd, wait_reply=True)
                time.sleep(0.08)
                self._txrx_locked(CMD_ANC_GAIN_ZERO, wait_reply=True)
                time.sleep(0.12)
                self._txrx_locked(CMD_ANC_READ, wait_reply=True)
                self.last_error = None
            except Exception as exc:
                self._close_socket_locked()
                self.last_error = str(exc)
            return self._snapshot_locked()

    def read_spatial(self) -> Dict[str, Any]:
        with self._lock:
            try:
                resp = self._txrx_locked(SPATIAL_CMD_READ, wait_reply=True)
                if resp == SPATIAL_RESP_ON:
                    self.spatial_state = {"kind": "known", "value": True, "updated_at": time.time(), "raw": resp.hex(" ")}
                    self.last_error = None
                elif resp == SPATIAL_RESP_OFF:
                    self.spatial_state = {"kind": "known", "value": False, "updated_at": time.time(), "raw": resp.hex(" ")}
                    self.last_error = None
                elif resp is None:
                    self.last_error = "Timeout reading spatial audio"
            except Exception as exc:
                self._close_socket_locked()
                self.last_error = str(exc)
            return self._snapshot_locked()

    def set_spatial(self, enabled: bool) -> Dict[str, Any]:
        cmd = SPATIAL_CMD_SET_ON if enabled else SPATIAL_CMD_SET_OFF
        with self._lock:
            try:
                self._txrx_locked(cmd, wait_reply=False)
                time.sleep(0.18)
                resp = self._txrx_locked(SPATIAL_CMD_READ, wait_reply=True)
                if resp == SPATIAL_RESP_ON:
                    self.spatial_state = {"kind": "known", "value": True, "updated_at": time.time(), "raw": resp.hex(" ")}
                    self.last_error = None
                elif resp == SPATIAL_RESP_OFF:
                    self.spatial_state = {"kind": "known", "value": False, "updated_at": time.time(), "raw": resp.hex(" ")}
                    self.last_error = None
            except Exception as exc:
                self._close_socket_locked()
                self.last_error = str(exc)
            return self._snapshot_locked()

    def read_auto_play(self) -> Dict[str, Any]:
        with self._lock:
            try:
                resp = self._txrx_locked(CMD_AUTO_PLAY_READ, wait_reply=True)
                if resp and len(resp) >= 7 and resp[4:6] == b"\x11\x2c":
                    self.auto_play = {"kind": "known", "value": bool(resp[6]), "updated_at": time.time(), "raw": resp.hex(" ")}
                    self.last_error = None
            except Exception as exc:
                self._close_socket_locked()
                self.last_error = str(exc)
            return self._snapshot_locked()

    def set_auto_play(self, enabled: bool) -> Dict[str, Any]:
        cmd = CMD_AUTO_PLAY_ON if enabled else CMD_AUTO_PLAY_OFF
        with self._lock:
            try:
                self._txrx_locked(cmd, wait_reply=True)
                time.sleep(0.1)
                resp = self._txrx_locked(CMD_AUTO_PLAY_READ, wait_reply=True)
                if resp and len(resp) >= 7 and resp[4:6] == b"\x11\x2c":
                    self.auto_play = {"kind": "known", "value": bool(resp[6]), "updated_at": time.time(), "raw": resp.hex(" ")}
                    self.last_error = None
            except Exception as exc:
                self._close_socket_locked()
                self.last_error = str(exc)
            return self._snapshot_locked()

    def read_eq_group(self) -> Dict[str, Any]:
        with self._lock:
            try:
                self._txrx_locked(CMD_EQ_GROUP_READ, wait_reply=True)
                self.last_error = None
            except Exception as exc:
                self._close_socket_locked()
                self.last_error = str(exc)
            return self._snapshot_locked()

    def set_eq_group(self, index: int) -> Dict[str, Any]:
        idx = max(0, min(255, int(index)))
        cmd = bytes([0x05, 0x5A, 0x05, 0x00, 0x00, 0x09, 0x00, 0x00, idx])
        with self._lock:
            try:
                self._txrx_locked(cmd, wait_reply=True)
                time.sleep(0.1)
                self._txrx_locked(CMD_EQ_GROUP_READ, wait_reply=True)
                self.last_error = None
            except Exception as exc:
                self._close_socket_locked()
                self.last_error = str(exc)
            return self._snapshot_locked()

    def read_gestures(self) -> Dict[str, Any]:
        with self._lock:
            try:
                self._txrx_locked(CMD_GESTURE_READ, wait_reply=True)
                self.last_error = None
            except Exception as exc:
                self._close_socket_locked()
                self.last_error = str(exc)
            return self._snapshot_locked()

    def set_gesture(self, key_code_hex: str, action_key: str) -> Dict[str, Any]:
        action = GESTURE_ACTIONS.get(action_key)
        if not action:
            with self._lock:
                self.last_error = f"Unknown gesture action: {action_key}"
                return self._snapshot_locked()
        try:
            key_code = int(key_code_hex, 16)
        except ValueError:
            with self._lock:
                self.last_error = f"Invalid key code: {key_code_hex}"
                return self._snapshot_locked()

        act_lo, act_hi = action["short"] & 0xFF, (action["short"] >> 8) & 0xFF
        mask_bytes = bytes.fromhex(action["mask"])
        # 05 5A 0A 00 0A 0A <keyCode> 00 <actLo> <actHi> <mask32LE>
        cmd = bytes([0x05, 0x5A, 0x0A, 0x00, 0x0A, 0x0A, key_code, 0x00, act_lo, act_hi]) + mask_bytes

        with self._lock:
            try:
                self._txrx_locked(cmd, wait_reply=True)
                time.sleep(0.12)
                self._txrx_locked(CMD_GESTURE_READ, wait_reply=True)
                self.last_error = None
            except Exception as exc:
                self._close_socket_locked()
                self.last_error = str(exc)
            return self._snapshot_locked()

    def refresh_all(self) -> Dict[str, Any]:
        self.read_firmware()
        self.read_battery()
        self.read_anc()
        self.read_spatial()
        self.read_eq_group()
        self.read_gestures()
        return self.snapshot()

    def send_raw(self, hex_str: str) -> Dict[str, Any]:
        cleaned = hex_str.replace(" ", "").replace(":", "").strip()
        if not cleaned or len(cleaned) % 2 != 0:
            return {"ok": False, "error": "Provide an even number of hex digits."}
        try:
            payload = bytes.fromhex(cleaned)
        except ValueError:
            return {"ok": False, "error": "Invalid hex string."}

        with self._lock:
            try:
                resp = self._txrx_locked(payload, wait_reply=True)
                self.last_error = None
                return {
                    "ok": True,
                    "tx": payload.hex(" "),
                    "rx": resp.hex(" ") if resp is not None else None,
                    "state": self._snapshot_locked(),
                }
            except Exception as exc:
                self._close_socket_locked()
                self.last_error = str(exc)
                return {"ok": False, "error": str(exc), "state": self._snapshot_locked()}

    def clear_logs(self) -> Dict[str, Any]:
        with self._lock:
            self.logs.clear()
            return self._snapshot_locked()

    def _snapshot_locked(self) -> Dict[str, Any]:
        return {
            "mac": self.mac,
            "channel": self.channel,
            "connected": self.connected,
            "firmware": self.firmware,
            "spatial": self.spatial_state,
            "anc": self.anc_state,
            "battery": self.battery,
            "auto_play": self.auto_play,
            "eq_group": self.eq_group,
            "gestures": self.gestures,
            "last_error": self.last_error,
            "logs": list(self.logs),
        }

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            self._drain_locked()
            return self._snapshot_locked()


# =============================================================================
# Embedded Zero-Dependency Web UI
# =============================================================================

INDEX_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>boAt Nirvana Space Control</title>
<style>
  :root {
    --bg: #0f1115; --card: #171a21; --border: #262b36;
    --text: #e6e9ef; --muted: #8b94a5; --accent: #3b82f6;
    --ok: #22c55e; --warn: #eab308; --err: #ef4444;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; font-family: system-ui, -apple-system, sans-serif;
    background: var(--bg); color: var(--text); line-height: 1.4;
    padding: 20px; max-width: 1020px; margin-inline: auto;
  }
  header {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 12px; padding-bottom: 16px; border-bottom: 1px solid var(--border); margin-bottom: 20px;
  }
  h1 { margin: 0; font-size: 1.25rem; font-weight: 600; }
  .sub { font-size: 0.85rem; color: var(--muted); font-family: monospace; }
  .badge {
    display: inline-block; padding: 3px 9px; border-radius: 999px;
    font-size: 0.72rem; font-weight: 600; text-transform: uppercase;
    border: 1px solid var(--border); background: #1e232d; color: var(--muted);
  }
  .badge.ok { color: var(--ok); border-color: rgba(34,197,94,.4); background: rgba(34,197,94,.1); }
  .badge.stale { color: var(--warn); border-color: rgba(234,179,8,.4); background: rgba(234,179,8,.1); }
  .badge.err { color: var(--err); border-color: rgba(239,68,68,.4); background: rgba(239,68,68,.1); }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 16px; }
  .card {
    background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 16px;
  }
  .card h2 {
    margin: 0 0 12px; font-size: 0.95rem; font-weight: 600;
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
  }
  .row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  button {
    cursor: pointer; border: 1px solid var(--border); background: #222733; color: var(--text);
    padding: 7px 13px; border-radius: 7px; font-size: 0.83rem; font-weight: 500;
  }
  button:hover:not(:disabled) { background: #2c3342; }
  button.active { background: var(--accent); border-color: var(--accent); color: #fff; }
  button.active:hover:not(:disabled) { background: #2563eb; }
  select, input[type=text], input[type=number] {
    background: #0f1115; color: var(--text);
    border: 1px solid var(--border); border-radius: 7px; padding: 7px 10px;
    font-size: 0.83rem;
  }
  input[type=text] { flex: 1; min-width: 170px; font-family: monospace; }
  .note { font-size: 0.78rem; color: var(--muted); margin-top: 8px; }
  .errbox {
    margin-bottom: 16px; padding: 10px 12px; border-radius: 8px; font-size: 0.82rem;
    color: #fca5a5; background: rgba(239,68,68,.12); border: 1px solid rgba(239,68,68,.3);
    display: none;
  }
  pre.log {
    margin: 0; max-height: 240px; overflow-y: auto; background: #0b0d11;
    border: 1px solid var(--border); border-radius: 7px; padding: 10px;
    font-family: monospace; font-size: 0.78rem; color: #cbd5e1; white-space: pre-wrap;
  }
  .kv { display: grid; grid-template-columns: auto 1fr; gap: 6px 12px; font-size: 0.82rem; }
  .kv div:nth-child(odd) { color: var(--muted); }
  .kv div:nth-child(even) { font-family: monospace; }
  .eq-grid { display: grid; grid-template-columns: repeat(7, 1fr); gap: 8px; margin-top: 10px; text-align: center; }
  .eq-band { display: flex; flex-direction: column; align-items: center; gap: 4px; font-size: 0.75rem; color: var(--muted); }
  .eq-band input[type=range] { writing-mode: vertical-lr; direction: rtl; height: 96px; width: 22px; }
  table { width: 100%; border-collapse: collapse; font-size: 0.8rem; }
  th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--border); }
  th { color: var(--muted); font-weight: 500; }
</style>
</head>
<body>
<header>
  <div>
    <h1>boAt Nirvana Space Control</h1>
    <div class="sub" id="targetInfo">RFCOMM --</div>
  </div>
  <div class="row">
    <span id="connBadge" class="badge">disconnected</span>
    <button onclick="apiPost('/api/connect')">Connect</button>
    <button class="active" onclick="apiPost('/api/refresh')">Refresh All</button>
    <button onclick="apiPost('/api/disconnect')">Disconnect</button>
  </div>
</header>

<div id="errBox" class="errbox"></div>

<div class="grid">
  <!-- ANC / SpeakThru -->
  <div class="card">
    <h2>
      <span>ANC / SpeakThru</span>
      <span id="ancBadge" class="badge">unknown</span>
    </h2>
    <div class="row">
      <button id="btnAncOff" onclick="apiPost('/api/anc', {mode: 'off'})">Off</button>
      <button id="btnAncOn" onclick="apiPost('/api/anc', {mode: 'anc3'})">Active ANC</button>
      <button id="btnAncPt" onclick="apiPost('/api/anc', {mode: 'pt2'})">SpeakThru</button>
      <button onclick="apiPost('/api/anc/read')">Read</button>
    </div>
    <div class="note">Button highlights dynamically from the earbud's reported state.</div>
  </div>

  <!-- 360 Spatial Audio -->
  <div class="card">
    <h2>
      <span>boAt 360 Spatial Audio</span>
      <span id="spatialBadge" class="badge">unknown</span>
    </h2>
    <div class="row">
      <button id="btnSpatialOn" onclick="apiPost('/api/spatial', {enabled: true})">Turn On</button>
      <button id="btnSpatialOff" onclick="apiPost('/api/spatial', {enabled: false})">Turn Off</button>
      <button onclick="apiPost('/api/spatial/read')">Read Back</button>
    </div>
    <div class="note">Verified <code>22 03 08 01/00</code> with readback <code>23 03 08</code>.</div>
  </div>

  <!-- Battery & Firmware -->
  <div class="card">
    <h2>
      <span>Device Info &amp; Battery</span>
      <button onclick="apiPost('/api/battery/read')" style="padding:3px 9px;font-size:0.74rem">Poll Battery</button>
    </h2>
    <div class="kv">
      <div>Firmware</div><div id="fwVer">--</div>
      <div>Build Date</div><div id="fwDate">--</div>
      <div>Agent Batt</div><div id="batAgent">--</div>
      <div>Partner Batt</div><div id="batPartner">--</div>
      <div>Case Batt</div><div id="batBox">--</div>
    </div>
  </div>

  <!-- Auto-Play / In-Ear -->
  <div class="card">
    <h2>
      <span>In-Ear / Auto-Play (Exp.)</span>
      <span id="apBadge" class="badge">unknown</span>
    </h2>
    <div class="row">
      <button id="btnApOn" onclick="apiPost('/api/autoplay', {enabled: true})">On</button>
      <button id="btnApOff" onclick="apiPost('/api/autoplay', {enabled: false})">Off</button>
      <button onclick="apiPost('/api/autoplay/read')">Read</button>
    </div>
    <div class="note">Opcode <code>0x2C10/2C11</code>. Experimental on Nirvana Space.</div>
  </div>
</div>

<!-- EQ Preset Dropdown & Manual 7-Band EQ -->
<div class="card" style="margin-top:16px">
  <h2>
    <span>Equalizer (Presets &amp; 7-Band Manual)</span>
    <span id="eqBadge" class="badge">group ?</span>
  </h2>
  <div class="row">
    <label for="eqPresetSelect" class="sub">Preset:</label>
    <select id="eqPresetSelect" onchange="onEqPresetChange()">
      <option value="DEFAULT">Default (Group 0)</option>
      <option value="BALANCED">Balanced (Group 1)</option>
      <option value="POP">Pop (Group 2)</option>
      <option value="ROCK">Rock (Group 3)</option>
      <option value="JAZZ">Jazz (Group 4)</option>
      <option value="COUNTRY">Country (Group 5)</option>
    </select>
    <button onclick="applyEqPreset()">Apply Preset Group</button>
    <button onclick="apiPost('/api/eq/read')">Read Active Group</button>
  </div>
  <div class="eq-grid" id="eqSliders"></div>
  <div class="note">
    Preset dropdown switches the active hardware group via <code>0x0900</code>. Manual slider values update locally as a 7-band preview (hardware <code>0x0E03</code> coefficient writes require the native <code>NativePeq</code> .so library).
  </div>
</div>

<!-- Touch Gestures Reader & Setter -->
<div class="card" style="margin-top:16px">
  <h2>
    <span>Touch Gestures (Stored Key Map — Agent)</span>
    <button onclick="apiPost('/api/gestures/read')" style="padding:4px 10px;font-size:0.75rem">Read Key Map</button>
  </h2>
  <div class="row" style="margin-bottom:10px">
    <select id="gestKey">
      <option value="05">Double-Tap (L2/R2)</option>
      <option value="06">Triple-Tap (L3/R3)</option>
    </select>
    <select id="gestAction"></select>
    <button class="active" onclick="setGesture()">Save Action</button>
  </div>
  <table>
    <thead><tr><th>Key Code</th><th>Gesture</th><th>Assigned Action</th><th>Raw Short</th></tr></thead>
    <tbody id="gestureRows"><tr><td colspan="4" style="color:var(--muted)">Click Read Key Map to inspect current bindings.</td></tr></tbody>
  </table>
  <div class="note">Writes directly via <code>05 5A 0A 00 0A 0A</code> (agent bud) and reads back the stored map.</div>
</div>

<!-- Raw Hex Sender -->
<div class="card" style="margin-top:16px">
  <h2><span>Raw Hex Sender (ch 3)</span></h2>
  <div class="row">
    <input id="rawHex" type="text" value="05 5A 03 00 D6 0C 00" placeholder="05 5A ...">
    <button onclick="sendRaw()">Send</button>
  </div>
  <div id="rawResult" class="note" style="font-family:monospace"></div>
</div>

<!-- Protocol Log -->
<div class="card" style="margin-top:16px">
  <h2>
    <span>Protocol Log (TX / RX / EVT)</span>
    <button onclick="apiPost('/api/logs/clear')" style="padding:4px 10px;font-size:0.75rem">Clear</button>
  </h2>
  <pre id="logBox" class="log">Waiting for activity...</pre>
</div>

<script>
const EQ_CENTERS = __EQ_CENTERS__;
const EQ_PRESETS = __EQ_PRESETS__;
const GESTURE_ACTIONS = __GESTURE_ACTIONS__;

function initControls() {
  const sliders = document.getElementById("eqSliders");
  sliders.innerHTML = EQ_CENTERS.map((hz, i) => `
    <div class="eq-band">
      <span id="eqVal${i}">0.0</span>
      <input id="eqBand${i}" type="range" min="-12" max="12" step="0.5" value="0"
        oninput="document.getElementById('eqVal${i}').textContent = Number(this.value).toFixed(1)">
      <span>${hz >= 1000 ? (hz/1000)+'k' : hz}Hz</span>
    </div>
  `).join("");

  const actSel = document.getElementById("gestAction");
  actSel.innerHTML = Object.entries(GESTURE_ACTIONS)
    .map(([k, v]) => `<option value="${k}">${v.name}</option>`)
    .join("");
}

function onEqPresetChange() {
  const name = document.getElementById("eqPresetSelect").value;
  const preset = EQ_PRESETS[name];
  if (!preset) return;
  preset.gains.forEach((g, i) => {
    document.getElementById(`eqBand${i}`).value = g;
    document.getElementById(`eqVal${i}`).textContent = Number(g).toFixed(1);
  });
}

function applyEqPreset() {
  const name = document.getElementById("eqPresetSelect").value;
  const preset = EQ_PRESETS[name];
  if (preset) apiPost("/api/eq/group", {index: preset.group});
}

function setGesture() {
  const key_code = document.getElementById("gestKey").value;
  const action = document.getElementById("gestAction").value;
  apiPost("/api/gestures/set", {key_code, action});
}

function setBadge(el, text, cls) {
  el.textContent = text;
  el.className = "badge" + (cls ? " " + cls : "");
}

function applyState(s) {
  document.getElementById("targetInfo").textContent = `RFCOMM ${s.mac} ch ${s.channel}`;
  setBadge(document.getElementById("connBadge"), s.connected ? "connected" : "disconnected", s.connected ? "ok" : "");

  // ANC badge + dynamic button active state
  const ab = document.getElementById("ancBadge");
  const ancLabel = s.anc.kind === "known" ? s.anc.label : null;
  if (s.anc.kind === "known") setBadge(ab, s.anc.label, s.anc.label === "OFF" ? "" : "ok");
  else if (s.anc.kind === "stale") setBadge(ab, `stale (${s.anc.label})`, "stale");
  else setBadge(ab, "unknown", "err");
  document.getElementById("btnAncOff").classList.toggle("active", ancLabel === "OFF");
  document.getElementById("btnAncOn").classList.toggle("active", ancLabel && ancLabel.startsWith("ANC"));
  document.getElementById("btnAncPt").classList.toggle("active", ancLabel && ancLabel.startsWith("PassThrough"));

  // Spatial badge + dynamic button active state
  const sb = document.getElementById("spatialBadge");
  const spKnown = s.spatial.kind === "known";
  if (spKnown) setBadge(sb, s.spatial.value ? "on" : "off", s.spatial.value ? "ok" : "");
  else if (s.spatial.kind === "stale") setBadge(sb, `stale (${s.spatial.value ? "on" : "off"})`, "stale");
  else setBadge(sb, "unknown", "err");
  document.getElementById("btnSpatialOn").classList.toggle("active", spKnown && s.spatial.value === true);
  document.getElementById("btnSpatialOff").classList.toggle("active", spKnown && s.spatial.value === false);

  // Auto-play badge + dynamic button active state
  const apb = document.getElementById("apBadge");
  const apKnown = s.auto_play.kind === "known";
  if (apKnown) setBadge(apb, s.auto_play.value ? "on" : "off", s.auto_play.value ? "ok" : "");
  else setBadge(apb, "unknown", "");
  document.getElementById("btnApOn").classList.toggle("active", apKnown && s.auto_play.value === true);
  document.getElementById("btnApOff").classList.toggle("active", apKnown && s.auto_play.value === false);

  document.getElementById("fwVer").textContent = s.firmware.version ?? "--";
  document.getElementById("fwDate").textContent = s.firmware.build_date ?? "--";
  document.getElementById("batAgent").textContent = s.battery.agent !== null ? `${s.battery.agent}%` : "--";
  document.getElementById("batPartner").textContent = s.battery.partner !== null ? `${s.battery.partner}%` : "--";
  document.getElementById("batBox").textContent = s.battery.box !== null ? `${s.battery.box}%` : "--";

  const eqb = document.getElementById("eqBadge");
  if (s.eq_group.kind === "known") setBadge(eqb, `group ${s.eq_group.index}`, "ok");
  else setBadge(eqb, "group ?", "");

  const gr = document.getElementById("gestureRows");
  if (s.gestures && s.gestures.length) {
    gr.innerHTML = s.gestures.map(g =>
      `<tr><td><code>${g.key_code}</code></td><td>${g.key_name}</td><td>${g.action_name}</td><td><code>${g.action_short}</code></td></tr>`
    ).join("");
  } else {
    gr.innerHTML = `<tr><td colspan="4" style="color:var(--muted)">No gesture records read yet.</td></tr>`;
  }

  const errBox = document.getElementById("errBox");
  if (s.last_error) {
    errBox.textContent = s.last_error;
    errBox.style.display = "block";
  } else {
    errBox.style.display = "none";
  }

  const logBox = document.getElementById("logBox");
  if (s.logs && s.logs.length) {
    logBox.textContent = s.logs.map(l => `[${l.ts}] ${l.dir.padEnd(4)} ${l.msg}`).join("\n");
    logBox.scrollTop = logBox.scrollHeight;
  } else {
    logBox.textContent = "No packets logged yet.";
  }
}

async function apiGet(path) {
  const r = await fetch(path);
  applyState(await r.json());
}

async function apiPost(path, body = {}) {
  const r = await fetch(path, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body),
  });
  applyState(await r.json());
}

async function sendRaw() {
  const hex = document.getElementById("rawHex").value;
  const r = await fetch("/api/raw", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({hex}),
  });
  const data = await r.json();
  if (data.state) applyState(data.state);
  document.getElementById("rawResult").textContent = data.ok
    ? `TX: ${data.tx}  |  RX: ${data.rx ?? "(timeout)"}`
    : `Error: ${data.error}`;
}

initControls();
apiGet("/api/state");
</script>
</body>
</html>
""".replace("__EQ_CENTERS__", json.dumps(EQ_CENTERS_HZ)) \
   .replace("__EQ_PRESETS__", json.dumps(EQ_PRESETS)) \
   .replace("__GESTURE_ACTIONS__", json.dumps(GESTURE_ACTIONS))


# =============================================================================
# HTTP Server
# =============================================================================

CONTROLLER = NirvanaRfcommController(DEFAULT_MAC, DEFAULT_CHANNEL)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, payload: Dict[str, Any], status: int = 200) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            raw = INDEX_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if path == "/api/state":
            self._send_json(CONTROLLER.snapshot())
            return
        self._send_json({"error": "Not found"}, status=404)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            body = self._read_json()
        except Exception:
            self._send_json({"error": "Invalid JSON"}, status=400)
            return

        if path == "/api/connect":
            self._send_json(CONTROLLER.connect())
        elif path == "/api/disconnect":
            self._send_json(CONTROLLER.disconnect())
        elif path == "/api/refresh":
            self._send_json(CONTROLLER.refresh_all())
        elif path == "/api/anc/read":
            self._send_json(CONTROLLER.read_anc())
        elif path == "/api/anc":
            self._send_json(CONTROLLER.set_anc(str(body.get("mode", "off"))))
        elif path == "/api/spatial/read":
            self._send_json(CONTROLLER.read_spatial())
        elif path == "/api/spatial":
            self._send_json(CONTROLLER.set_spatial(bool(body.get("enabled", False))))
        elif path == "/api/battery/read":
            self._send_json(CONTROLLER.read_battery())
        elif path == "/api/eq/read":
            self._send_json(CONTROLLER.read_eq_group())
        elif path == "/api/eq/group":
            self._send_json(CONTROLLER.set_eq_group(int(body.get("index", 0))))
        elif path == "/api/autoplay/read":
            self._send_json(CONTROLLER.read_auto_play())
        elif path == "/api/autoplay":
            self._send_json(CONTROLLER.set_auto_play(bool(body.get("enabled", False))))
        elif path == "/api/gestures/read":
            self._send_json(CONTROLLER.read_gestures())
        elif path == "/api/gestures/set":
            self._send_json(CONTROLLER.set_gesture(str(body.get("key_code", "05")), str(body.get("action", "play_pause"))))
        elif path == "/api/raw":
            self._send_json(CONTROLLER.send_raw(str(body.get("hex", ""))))
        elif path == "/api/logs/clear":
            self._send_json(CONTROLLER.clear_logs())
        else:
            self._send_json({"error": "Not found"}, status=404)


def main() -> None:
    server = ThreadingHTTPServer((DEFAULT_HOST, DEFAULT_PORT), Handler)
    print(f"boAt Nirvana Space Control running at http://{DEFAULT_HOST}:{DEFAULT_PORT}")
    print(f"Target RFCOMM: {DEFAULT_MAC} channel {DEFAULT_CHANNEL}")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
        CONTROLLER.disconnect()
        server.server_close()


if __name__ == "__main__":
    main()

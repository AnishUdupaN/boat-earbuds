#!/usr/bin/env python3
"""
boAt Nirvana Space - Interactive RFCOMM Feature Probe
Target: 90:A0:BE:BA:88:89, RFCOMM channel 3 (Airoha RACE / custom 05 5A ... / 05 5B ...)

For each test:
  - Sends TX hex over RFCOMM ch 3
  - Prints exact RX hex (or timeout)
  - For write tests, asks you to enter: 1 = worked, 0 = did not work, s = skip
Prints a compact JSON summary at the end to paste back for full integration.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import time
from typing import Any, Dict, List, Optional

MAC = os.environ.get("BOAT_MAC", "90:A0:BE:BA:88:89")
CHANNEL = int(os.environ.get("BOAT_CHANNEL", "3"))
TIMEOUT_S = 2.5


class RfcommProbe:
    def __init__(self, mac: str, channel: int, timeout_s: float = TIMEOUT_S) -> None:
        self.mac = mac
        self.channel = channel
        self.timeout_s = timeout_s
        self.sock: Optional[socket.socket] = None

    def connect(self) -> None:
        if not hasattr(socket, "AF_BLUETOOTH"):
            print("ERROR: This Python build lacks AF_BLUETOOTH. Use system python3.", file=sys.stderr)
            sys.exit(1)
        s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
        s.settimeout(5.0)
        print(f"Connecting to {self.mac} RFCOMM channel {self.channel}...")
        s.connect((self.mac, self.channel))
        s.settimeout(self.timeout_s)
        self.sock = s
        print("Connected.\n")

    def close(self) -> None:
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def _drain(self) -> List[str]:
        assert self.sock is not None
        drained: List[str] = []
        self.sock.setblocking(False)
        try:
            while True:
                data = self.sock.recv(1024)
                if not data:
                    break
                drained.append(data.hex(" "))
        except (BlockingIOError, OSError):
            pass
        finally:
            self.sock.setblocking(True)
            self.sock.settimeout(self.timeout_s)
        return drained

    def txrx(self, hex_cmd: str, wait_reply: bool = True) -> Optional[str]:
        assert self.sock is not None
        stale = self._drain()
        for s in stale:
            print(f"  [RX* stale] {s}")

        payload = bytes.fromhex(hex_cmd)
        print(f"  [TX] {payload.hex(' ')}")
        self.sock.sendall(payload)
        if not wait_reply:
            return None

        try:
            resp = self.sock.recv(1024)
            rx_hex = resp.hex(" ") if resp else ""
            print(f"  [RX] {rx_hex or '(empty)'}")
            return rx_hex
        except socket.timeout:
            print("  [RX] (timeout)")
            return None


def ask_worked(prompt_text: str) -> str:
    while True:
        ans = input(f"  >> {prompt_text} [1=worked, 0=no work, s=skip]: ").strip().lower()
        if ans in ("0", "1", "s"):
            return ans
        print("     Enter 1, 0, or s.")


def main() -> None:
    probe = RfcommProbe(MAC, CHANNEL)
    probe.connect()

    results: List[Dict[str, Any]] = []

    def run_read(name: str, tx_hex: str) -> None:
        print(f"--- READ: {name} ---")
        rx = probe.txrx(tx_hex, wait_reply=True)
        results.append({"type": "read", "name": name, "tx": tx_hex, "rx": rx})
        print()

    def run_write(name: str, tx_hex: str, readback_hex: Optional[str] = None, verify_hint: str = "") -> None:
        print(f"--- WRITE: {name} ---")
        if verify_hint:
            print(f"  ({verify_hint})")
        rx = probe.txrx(tx_hex, wait_reply=True)
        rb = None
        if readback_hex:
            time.sleep(0.2)
            print("  Readback:")
            rb = probe.txrx(readback_hex, wait_reply=True)
        verdict = ask_worked("Did this work?")
        results.append({
            "type": "write",
            "name": name,
            "tx": tx_hex,
            "rx": rx,
            "readback_tx": readback_hex,
            "readback_rx": rb,
            "worked": verdict,
        })
        print()

    try:
        # 1. Verified Spatial Audio (Read -> On -> Off)
        run_read("spatial_read_initial", "05 5A 03 00 23 03 08")
        run_write(
            "spatial_set_on",
            "05 5A 04 00 22 03 08 01",
            readback_hex="05 5A 03 00 23 03 08",
            verify_hint="Listen for 360 Spatial Audio turning ON",
        )
        run_write(
            "spatial_set_off",
            "05 5A 04 00 22 03 08 00",
            readback_hex="05 5A 03 00 23 03 08",
            verify_hint="Listen for 360 Spatial Audio turning OFF",
        )

        # 2. Standard Airoha RACE Read-Only Info Queries
        run_read("race_build_version", "05 5A 02 00 08 1E")
        run_read("race_bd_addr", "05 5A 02 00 D5 0C")
        run_read("race_sdk_info", "05 5A 02 00 0A 1E")

        # 3. Candidate ANC / Ambient / Battery / Gesture / EQ reads
        #    (Safe read-only probes for common Airoha RACE / MMI opcodes)
        candidate_reads = [
            ("cand_battery_0CD6", "05 5A 02 00 D6 0C"),
            ("cand_battery_0C00", "05 5A 02 00 00 0C"),
            ("cand_anc_0E00",     "05 5A 02 00 00 0E"),
            ("cand_anc_0E06",     "05 5A 02 00 06 0E"),
            ("cand_anc_23_01",    "05 5A 03 00 23 01 08"),
            ("cand_anc_23_02",    "05 5A 03 00 23 02 08"),
            ("cand_anc_23_04",    "05 5A 03 00 23 04 08"),
            ("cand_mmi_0900",     "05 5A 02 00 00 09"),
            ("cand_eq_0E01",      "05 5A 02 00 01 0E"),
            ("cand_eq_0E02",      "05 5A 02 00 02 0E"),
        ]
        for name, cmd in candidate_reads:
            run_read(name, cmd)

        # 4. Passive notification capture (press ANC / touch controls on buds)
        print("--- PASSIVE CAPTURE (optional) ---")
        print("  Press Enter, then quickly press ANC / volume / tap on your earbuds.")
        input("  Press Enter to listen for 5 seconds (or Ctrl+C to skip)... ")
        deadline = time.time() + 5.0
        captured: List[str] = []
        assert probe.sock is not None
        probe.sock.settimeout(0.5)
        while time.time() < deadline:
            try:
                data = probe.sock.recv(1024)
                if data:
                    hx = data.hex(" ")
                    print(f"  [PUSH] {hx}")
                    captured.append(hx)
            except socket.timeout:
                pass
        probe.sock.settimeout(TIMEOUT_S)
        results.append({"type": "passive", "name": "bud_button_press", "captured": captured})
        print()

    except KeyboardInterrupt:
        print("\nInterrupted by user.")
    finally:
        probe.close()

    print("=== PASTE EVERYTHING BELOW THIS LINE ===")
    print(json.dumps({"mac": MAC, "channel": CHANNEL, "results": results}, indent=2))
    print("=== END SUMMARY ===")


if __name__ == "__main__":
    main()

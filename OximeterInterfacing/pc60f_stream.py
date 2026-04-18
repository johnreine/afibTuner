#!/usr/bin/env python3
"""
KS-60FW / PC-60F Pulse Oximeter BLE Streamer
----------------------------------------------
Connects to a Viatom/Wellue KS-60FW (and compatible) over BLE using the
Nordic UART Service, parses the actual multi-byte packet stream, and writes
timestamped SpO2, HR, and PPG waveform values to stdout and a log file.

Actual packet format (reversed from raw BLE dumps):

  Sync header:  AA 55  (2 bytes, all packets)
  Byte 2:       0F = data packet  |  F0 = status heartbeat

  Type 07  (11 bytes) — PPG waveform, 5 samples per notification:
    AA 55 0F 07 02  [w0 w1 w2 w3 w4]  [cs]
    w0-w4 = PPG amplitude 0-255 (bit 7 set = pulse-detected marker)

  Type 08  (12 bytes) — SpO2 + HR reading, ~1 Hz:
    AA 55 0F 08 01  [spo2]  [hr_raw]  00  [?]  00  C0  [cs]
    spo2   = byte 5, integer percent (e.g. 0x61 = 97%)
    hr_raw = byte 6 (relationship to displayed BPM TBD; approx value)

  Type 06  (10 bytes) — status / signal quality:
    AA 55 0F 06  [data…]  [cs]

  Type F0  (7 bytes)  — periodic device heartbeat:
    AA 55 F0 03 03 03  [cs]

Requirements:
    pip install bleak

Usage:
    python pc60f_stream.py                        # auto-scan and connect
    python pc60f_stream.py --address <UUID>       # connect directly
    python pc60f_stream.py --scan                 # list BLE devices and exit
    python pc60f_stream.py --csv out.csv          # also write CSV
"""

import asyncio
import argparse
import csv
import os
import sys
from datetime import datetime
from typing import Optional

from bleak import BleakClient, BleakScanner

# ── Nordic UART Service UUIDs ──────────────────────────────────────────────────
NUS_SERVICE_UUID = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
NUS_TX_CHAR_UUID = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"  # device → host
NUS_RX_CHAR_UUID = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"  # host → device

KNOWN_NAMES = {"ks-60", "pc-60f", "pc60f", "viatom", "wellue", "o2ring", "berrymed"}

# Packet layout constants
SYNC0, SYNC1 = 0xAA, 0x55
TYPE_WAVE   = 0x07   # 5 PPG samples per notification
TYPE_MEAS   = 0x08   # SpO2 + HR
TYPE_STATUS = 0x06   # signal quality / status
TYPE_BEAT   = 0xF0   # device heartbeat (byte 2 = F0 instead of 0F)


# ── Packet parser ─────────────────────────────────────────────────────────────
class PacketParser:
    """
    Parses the KS-60FW binary stream.

    Each BLE notification is a complete, self-contained packet. We handle it
    directly without reassembly since packets don't span notifications.

    Yields one dict per logical event:
      waveform:    {type:'wave',  samples:[int,…], raw:str}
      measurement: {type:'meas',  spo2:int, hr_raw:int, raw:str}
      status:      {type:'status', raw:str}
    """

    def parse(self, data: bytes):
        if len(data) < 4:
            return None
        if data[0] != SYNC0 or data[1] != SYNC1:
            return None

        raw = data.hex(' ')

        # Status heartbeat: AA 55 F0 ...
        if data[2] == TYPE_BEAT:
            return {"type": "status", "raw": raw}

        if data[2] != 0x0F:
            return {"type": "unknown", "raw": raw}

        ptype = data[3]

        if ptype == TYPE_WAVE and len(data) >= 11:
            # bytes 5-9 are 5 PPG samples; bit 7 = pulse-detect marker
            samples = [b & 0x7F for b in data[5:10]]
            markers = [bool(b & 0x80) for b in data[5:10]]
            return {"type": "wave", "samples": samples, "markers": markers, "raw": raw}

        if ptype == TYPE_MEAS and len(data) >= 8:
            spo2   = data[5]
            hr_raw = data[6]
            return {"type": "meas", "spo2": spo2, "hr_raw": hr_raw, "raw": raw}

        if ptype == TYPE_STATUS:
            return {"type": "status", "raw": raw}

        return {"type": "unknown", "raw": raw}


# ── BLE scan helpers ──────────────────────────────────────────────────────────
async def find_device(timeout=12.0):
    print(f"Scanning {timeout}s for oximeter…")
    found_addr = None
    found_name = None

    def callback(device, adv):
        nonlocal found_addr, found_name
        name  = (device.name or "").strip()
        uuids = [str(u).lower() for u in (adv.service_uuids or [])]
        has_nus  = NUS_SERVICE_UUID in uuids
        has_name = any(k in name.lower() for k in KNOWN_NAMES)
        if (has_nus or has_name) and found_addr is None:
            found_addr = device.address
            found_name = name

    scanner = BleakScanner(callback)
    await scanner.start()
    await asyncio.sleep(timeout)
    await scanner.stop()

    if found_addr:
        print(f"Found: {found_name or found_addr}  ({found_addr})")
    return found_addr


async def list_all_devices(timeout=10.0):
    print(f"BLE scan ({timeout}s):\n")
    devices = await BleakScanner.discover(timeout=timeout, return_adv=True)
    for dev, adv in sorted(devices.values(), key=lambda x: x[0].name or ""):
        name  = (dev.name or "(unnamed)").strip()
        uuids = ", ".join(str(u) for u in (adv.service_uuids or []))
        print(f"  {dev.address:40s}  {name}")
        if uuids:
            print(f"    services: {uuids}")
    print(f"\n{len(devices)} device(s) found.")


# ── Main streaming loop ───────────────────────────────────────────────────────
async def stream(address: str, log_path: str, csv_path: Optional[str]):
    parser   = PacketParser()
    log_file = open(log_path, "w")
    csv_file = None
    writer   = None

    # Last known SpO2/HR so we can annotate waveform lines
    last_spo2   = None
    last_hr_raw = None

    if csv_path:
        csv_file = open(csv_path, "w", newline="")
        writer = csv.writer(csv_file)
        writer.writerow(["timestamp", "type", "spo2", "hr_raw",
                         "w0", "w1", "w2", "w3", "w4", "raw_hex"])
        print(f"CSV → {csv_path}")

    def emit(line):
        print(line)
        log_file.write(line + "\n")
        log_file.flush()

    def on_notify(_handle, data: bytearray):
        nonlocal last_spo2, last_hr_raw
        ts  = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        rec = parser.parse(bytes(data))
        if rec is None:
            return

        if rec["type"] == "wave":
            samples = rec["samples"]
            markers = rec["markers"]
            bar     = ""
            for i, s in enumerate(samples):
                bar += ("*" if markers[i] else "·") + f"{s:3d}"
            spo2_tag = f" SpO2={last_spo2}%" if last_spo2 else ""
            hr_tag   = f" HR~{last_hr_raw}"  if last_hr_raw else ""
            emit(f"{ts}  PPG  {bar}{spo2_tag}{hr_tag}  raw={rec['raw']}")
            if writer:
                writer.writerow([ts, "wave",
                                 last_spo2, last_hr_raw,
                                 *samples, rec["raw"]])
                csv_file.flush()

        elif rec["type"] == "meas":
            last_spo2   = rec["spo2"]
            last_hr_raw = rec["hr_raw"]
            emit(f"{ts}  MEAS  SpO2={rec['spo2']}%  hr_raw={rec['hr_raw']}  raw={rec['raw']}")
            if writer:
                writer.writerow([ts, "meas",
                                 rec["spo2"], rec["hr_raw"],
                                 "", "", "", "", "", rec["raw"]])
                csv_file.flush()

        else:
            emit(f"{ts}  {rec['type'].upper():8s}  raw={rec['raw']}")

    # ── header ────────────────────────────────────────────────────────────────
    header = (f"# Session start : {datetime.now().isoformat()}\n"
              f"# Device address: {address}\n"
              f"# Log file      : {log_path}\n"
              f"# PPG columns   : type · w0·w1·w2·w3·w4 (5 samples per notification ~60 Hz)\n"
              f"# MEAS columns  : SpO2%, hr_raw (raw byte from device)\n")
    emit(header)

    print(f"Connecting to {address}…")
    async with BleakClient(address) as client:
        print("Connected. Streaming — Ctrl-C to stop.\n")
        await client.start_notify(NUS_TX_CHAR_UUID, on_notify)
        try:
            while client.is_connected:
                await asyncio.sleep(0.1)
        except KeyboardInterrupt:
            pass
        finally:
            await client.stop_notify(NUS_TX_CHAR_UUID)

    emit(f"\n# Session end: {datetime.now().isoformat()}")
    log_file.close()
    if csv_file:
        csv_file.close()
    print(f"\nLog saved → {log_path}")


# ── CLI ───────────────────────────────────────────────────────────────────────
async def main():
    ap = argparse.ArgumentParser(description="Stream KS-60FW / PC-60F pulse oximeter data")
    ap.add_argument("--address", help="BLE address/UUID (skips scan)")
    ap.add_argument("--scan",    action="store_true", help="List BLE devices and exit")
    ap.add_argument("--csv",     metavar="FILE",      help="Also write CSV")
    ap.add_argument("--timeout", type=float, default=12.0)
    args = ap.parse_args()

    if args.scan:
        await list_all_devices(args.timeout)
        return

    address = args.address
    if not address:
        address = await find_device(args.timeout)
        if not address:
            print("Device not found. Make sure it is powered on.")
            sys.exit(1)

    log_dir  = os.path.join(os.path.dirname(__file__), "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir,
                            datetime.now().strftime("%Y-%m-%d_%H-%M-%S") + "_oximeter.log")

    await stream(address, log_path, args.csv)


if __name__ == "__main__":
    asyncio.run(main())

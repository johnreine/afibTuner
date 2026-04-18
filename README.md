# afibTuner

Real-time pulse oximeter monitoring tools for the **Viatom/Wellue KS-60FW** (PC-60F family) finger clip oximeter. Built to stream, visualise, and log raw PPG waveform data at ~60 Hz over Bluetooth LE.

Developed for Ted Brainard, 94, to enable high-resolution pulse monitoring.

---

## What's here

### `OximeterInterfacing/` — Python desktop tools

| File | Purpose |
|------|---------|
| `pc60f_stream.py` | BLE stream → terminal logger. Auto-scans, connects, parses packets, writes timestamped log files. |
| `graph.py` | Real-time matplotlib waveform graph. Scrolling PPG at 60 Hz, trough markers, SpO₂/HR header. Always logs. |
| `monitor.py` | VT100 curses terminal monitor (prototype — superseded by `graph.py`). |

**Run:**
```bash
pip install bleak matplotlib
python3 graph.py              # auto-scan and connect
python3 graph.py --window 10  # 10-second scrolling window
python3 graph.py --no-log     # skip log file
```

### `oximeter_monitor/` — Flutter iOS app

Real-time waveform app for iPhone. Same BLE protocol and trough detection algorithm as the Python tools.

**Build & run:**
```bash
cd oximeter_monitor
flutter pub get
flutter run --release          # USB-connected iPhone
```

Requires Xcode signing: open `ios/Runner.xcworkspace`, set your Apple ID team under *Signing & Capabilities*.

---

## Device protocol

The **KS-60FW 2460** (Viatom/Wellue family) uses the **Nordic UART Service** over BLE:

| UUID | Role |
|------|------|
| `6e400001-b5a3-f393-e0a9-e50e24dcca9e` | NUS Service |
| `6e400003-b5a3-f393-e0a9-e50e24dcca9e` | TX (device → host, notify) |

**Packet format** (reversed from raw captures):

```
Type 07  (11 bytes) — PPG waveform, 5 samples per notification:
  AA 55 0F 07 02  [w0 w1 w2 w3 w4]  [cs]
  w0-w4 = PPG amplitude 0–127 (bit 7 = device beat-detect flag)
  → ~60 Hz effective sample rate

Type 08  (12 bytes) — SpO2 + HR, ~1 Hz:
  AA 55 0F 08 01  [spo2%]  [hr_raw]  00 [?] 00 C0  [cs]

Type F0  (7 bytes) — device heartbeat, ignored.
```

---

## Pulse detection

Pulse rate is measured **trough-to-trough** — the diastolic minimum just before each systolic rise — rather than from the device's own beat flag.

Algorithm (`trough_detector.dart` / `graph.py`):
1. 5-sample moving-average smoothing to suppress noise
2. Local minimum check: candidate must be ≤ all neighbours within ±12 samples (±200 ms)
3. Refractory period: 350 ms minimum between troughs
4. BPM = 60 / median of last 8 inter-trough intervals

---

## Logging

Every session auto-creates a timestamped log file:

- **Python:** `OximeterInterfacing/logs/YYYY-MM-DD_HH-MM-SS_graph.log`
- **iOS app:** app Documents folder, accessible via Files app

Log format:
```
HH:MM:SS.mmm  PPG  ·w0 ·w1 ·w2 *w3 ·w4  SpO2=96%  bpm=78.4
HH:MM:SS.mmm  MEAS  SpO2=96%  hr_raw=80  measured_bpm=78.4
```
(`*` = device beat marker on that sample)

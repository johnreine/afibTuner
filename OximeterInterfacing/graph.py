#!/usr/bin/env python3
"""
Real-time PPG waveform graph for KS-60FW pulse oximeter.

Runs BLE streaming in a background thread and plots the live waveform.
Pulse rate is measured from trough-to-trough intervals (the diastolic
minimum just before each systolic rise) — more direct than the device's
own beat flag.

Usage:
    python3.10 graph.py
    python3.10 graph.py --address D8030750-B492-BC79-889C-42858076BA11
    python3.10 graph.py --window 8      # seconds of history (default 6)
    python3.10 graph.py --no-log        # disable auto-logging
"""

import argparse
import asyncio
import collections
import os
import statistics
import sys
import threading
import time
from datetime import datetime
from typing import Optional

import matplotlib
matplotlib.use("MacOSX")
import matplotlib.pyplot as plt
import matplotlib.animation as animation
import matplotlib.gridspec as gridspec

sys.path.insert(0, os.path.dirname(__file__))
from pc60f_stream import PacketParser, NUS_TX_CHAR_UUID, NUS_SERVICE_UUID
from bleak import BleakClient, BleakScanner


# ── Constants ─────────────────────────────────────────────────────────────────
SAMPLE_RATE_EST   = 60    # Hz (used to size buffers)
MAX_WINDOW_SEC    = 12    # seconds of samples kept in memory
TROUGH_HALF_WIN   = 12    # samples each side for local-min test (~200 ms at 60 Hz)
TROUGH_SMOOTH_N   = 5     # moving-average smoothing before min check
TROUGH_REFRACTORY = 0.35  # seconds minimum between troughs (~171 bpm max)
BPM_HISTORY       = 8     # trough intervals averaged for displayed BPM


# ── Shared state ──────────────────────────────────────────────────────────────
class State:
    def __init__(self):
        maxlen = SAMPLE_RATE_EST * MAX_WINDOW_SEC
        self.values    = collections.deque(maxlen=maxlen)
        self.times     = collections.deque(maxlen=maxlen)   # monotonic float
        self.beat_mask = collections.deque(maxlen=maxlen)   # device beat flag

        # Trough detection results
        self.trough_times = collections.deque(maxlen=40)    # monotonic float
        self.trough_vals  = collections.deque(maxlen=40)    # amplitude at trough
        self.bpm_intervals= collections.deque(maxlen=BPM_HISTORY)  # seconds between troughs
        self.measured_bpm: Optional[float] = None           # computed from troughs

        self.spo2:    Optional[int] = None
        self.hr_raw:  Optional[int] = None
        self.tick_times = collections.deque(maxlen=300)
        self.connected  = False
        self.status     = "Scanning…"
        self.total      = 0
        self.last_line  = ""

state = State()


# ── Trough detection ──────────────────────────────────────────────────────────
def _moving_avg(values, n):
    """Simple centered moving average over a list."""
    half = n // 2
    out  = []
    ln   = len(values)
    for i in range(ln):
        lo = max(0, i - half)
        hi = min(ln, i + half + 1)
        out.append(sum(values[lo:hi]) / (hi - lo))
    return out


def check_for_new_troughs(batch_size=5):
    """
    Called after each notification batch (batch_size new samples).
    Checks ALL samples in the new batch as trough candidates — not just one —
    so no sample is skipped.

    Detection uses a smoothed copy of the signal to suppress noise, but
    records the original timestamp and amplitude.
    """
    v_list = list(state.values)
    t_list = list(state.times)
    n      = len(v_list)
    hw     = TROUGH_HALF_WIN

    if n < 2 * hw + 1:
        return

    # Smooth full buffer once per call
    smoothed = _moving_avg(v_list, TROUGH_SMOOTH_N)

    # The newest 'batch_size' samples just arrived.  The candidates we can
    # now fully evaluate (enough right-context) are at indices
    #   [n - hw - batch_size, …, n - hw - 1]
    first_new = max(hw, n - hw - batch_size)
    last_new  = n - hw - 1

    for ci in range(first_new, last_new + 1):
        center_s = smoothed[ci]
        left_s   = smoothed[ci - hw : ci]
        right_s  = smoothed[ci + 1 : ci + hw + 1]

        # Local minimum in smoothed signal
        if center_s > min(left_s) or center_s > min(right_s):
            continue

        t_candidate = t_list[ci]

        # Refractory period
        if state.trough_times and (t_candidate - state.trough_times[-1]) < TROUGH_REFRACTORY:
            continue

        # Accept — record using original (unsmoothed) value
        state.trough_times.append(t_candidate)
        state.trough_vals.append(v_list[ci])

        # BPM from inter-trough interval
        if len(state.trough_times) >= 2:
            interval = state.trough_times[-1] - state.trough_times[-2]
            if 0.3 < interval < 2.0:
                state.bpm_intervals.append(interval)

        if state.bpm_intervals:
            state.measured_bpm = 60.0 / statistics.median(state.bpm_intervals)


# ── BLE loop (background thread) ─────────────────────────────────────────────
def ble_thread(address, log_file):
    asyncio.run(_ble_main(address, log_file))


async def find_device(timeout=12.0):
    addr = None
    def cb(dev, adv):
        nonlocal addr
        if addr: return
        uuids = [str(u).lower() for u in (adv.service_uuids or [])]
        n = (dev.name or "").strip()
        if NUS_SERVICE_UUID in uuids or "ks-60" in n.lower():
            addr = dev.address
            state.status = f"Found {n} — connecting…"
    scanner = BleakScanner(cb)
    await scanner.start()
    for _ in range(int(timeout * 10)):
        await asyncio.sleep(0.1)
        if addr: break
    await scanner.stop()
    return addr


async def _ble_main(address, log_file):
    parser = PacketParser()
    t0 = time.monotonic()

    def on_notify(_handle, data: bytearray):
        rec = parser.parse(bytes(data))
        if not rec: return
        now_ts = time.monotonic() - t0
        wall   = datetime.now()

        if rec["type"] == "wave":
            n = len(rec["samples"])
            for i, v in enumerate(rec["samples"]):
                t = now_ts - (n - 1 - i) / SAMPLE_RATE_EST
                state.values.append(v)
                state.times.append(t)
                state.beat_mask.append(rec["markers"][i])
                state.tick_times.append(time.monotonic())
                state.total += 1

            # Check all samples in this batch as trough candidates
            check_for_new_troughs(batch_size=len(rec["samples"]))

            spo2_tag = f"  SpO2={state.spo2}%" if state.spo2 else ""
            bpm_tag  = f"  bpm={state.measured_bpm:.1f}" if state.measured_bpm else ""
            state.last_line = (
                wall.strftime("%H:%M:%S.%f")[:-3] + "  PPG  " +
                " ".join(("*" if rec["markers"][i] else "·") +
                         f"{rec['samples'][i]:3d}" for i in range(5)) +
                spo2_tag + bpm_tag
            )
            if log_file:
                log_file.write(state.last_line + "\n")
                log_file.flush()

        elif rec["type"] == "meas":
            state.spo2   = rec["spo2"]
            state.hr_raw = rec["hr_raw"]
            bpm_tag = f"  measured_bpm={state.measured_bpm:.1f}" if state.measured_bpm else ""
            line = (wall.strftime("%H:%M:%S.%f")[:-3] +
                    f"  MEAS  SpO2={rec['spo2']}%  hr_raw={rec['hr_raw']}{bpm_tag}")
            state.last_line = line
            if log_file:
                log_file.write(line + f"  raw={rec['raw']}\n")
                log_file.flush()

    while True:
        state.connected = False
        if not address:
            state.status = "Scanning for KS-60FW…"
            address = await find_device(12.0)
            if not address:
                state.status = "Not found — press button on oximeter"
                await asyncio.sleep(3)
                continue

        state.status = "Connecting…"
        try:
            async with BleakClient(address, timeout=10.0) as client:
                state.connected = True
                state.status = "Live"
                await client.start_notify(NUS_TX_CHAR_UUID, on_notify)
                while client.is_connected:
                    await asyncio.sleep(0.5)
                await client.stop_notify(NUS_TX_CHAR_UUID)
        except Exception as e:
            state.status = f"Error: {e}"
        state.connected = False
        address = None
        await asyncio.sleep(2)


# ── Figure ────────────────────────────────────────────────────────────────────
def build_figure(window_sec):
    plt.style.use("dark_background")
    fig = plt.figure(figsize=(14, 6), facecolor="#0a0a0a")
    fig.canvas.manager.set_window_title("Pulse Oximeter — KS-60FW")

    gs = gridspec.GridSpec(2, 1, height_ratios=[6, 1],
                           hspace=0.08,
                           top=0.88, bottom=0.08, left=0.07, right=0.97)

    # Waveform axes
    ax = fig.add_subplot(gs[0])
    ax.set_facecolor("#0d0d1a")
    ax.tick_params(colors="#555577", labelcolor="#888899", labelsize=8)
    ax.set_ylabel("PPG amplitude", color="#888899", fontsize=9)
    ax.set_xlabel("time (s)", color="#888899", fontsize=9)
    ax.set_xlim(0, window_sec)
    ax.set_ylim(0, 140)
    for spine in ax.spines.values():
        spine.set_edgecolor("#222233")
    ax.grid(True, color="#1a1a2e", linewidth=0.6, linestyle="--")

    line_wave, = ax.plot([], [], color="#00e5ff", linewidth=1.4,
                          alpha=0.9, label="PPG")

    # Trough markers — green upward triangles at diastolic minima
    scat_trough = ax.scatter([], [], color="#00ff88", s=55, zorder=6,
                              marker="^", label="trough (measured pulse)")

    ax.legend(loc="upper left", fontsize=8, framealpha=0.25, labelcolor="white")

    # Status bar
    ax_st = fig.add_subplot(gs[1])
    ax_st.set_facecolor("#0a0a0a")
    ax_st.axis("off")
    txt_status = ax_st.text(0.01, 0.5, "", transform=ax_st.transAxes,
                             fontsize=9, color="#aaaacc", va="center",
                             fontfamily="monospace")

    # Header: SpO2 | measured BPM (trough) | sample rate | connection
    spo2_txt = fig.text(0.18, 0.94, "SpO₂  ---",
                         fontsize=20, fontweight="bold",
                         color="#00e5ff", ha="center", va="top")

    bpm_txt  = fig.text(0.46, 0.94, "Pulse  --- bpm",
                         fontsize=20, fontweight="bold",
                         color="#00ff88", ha="center", va="top")

    hz_txt   = fig.text(0.72, 0.94, "--- Hz",
                         fontsize=13, fontweight="bold",
                         color="#b0ff80", ha="center", va="top")

    conn_txt = fig.text(0.97, 0.94, "○ Scanning…",
                         fontsize=11, color="#ff8844",
                         ha="right", va="top")

    fig.text(0.02, 0.94, "KS-60FW", fontsize=10, color="#444466",
             ha="left", va="top")

    return fig, ax, line_wave, scat_trough, txt_status, spo2_txt, bpm_txt, hz_txt, conn_txt


# ── Animation update ──────────────────────────────────────────────────────────
def calc_hz():
    t = state.tick_times
    if len(t) < 2: return 0.0
    e = t[-1] - t[0]
    return 0.0 if e <= 0 else (len(t) - 1) / e


def make_updater(ax, line_wave, scat_trough, txt_status,
                 spo2_txt, bpm_txt, hz_txt, conn_txt, window_sec):

    def update(_frame):
        vals  = list(state.values)
        times = list(state.times)

        if not vals:
            return line_wave, scat_trough

        t_end   = times[-1]
        t_start = t_end - window_sec

        # Waveform within window
        x, y = [], []
        for t, v in zip(times, vals):
            if t >= t_start:
                x.append(t - t_start)
                y.append(v)

        line_wave.set_data(x, y)

        # Trough markers within window
        t_times = list(state.trough_times)
        t_vals  = list(state.trough_vals)
        tx, ty  = [], []
        for tt, tv in zip(t_times, t_vals):
            if tt >= t_start:
                tx.append(tt - t_start)
                ty.append(tv)
        scat_trough.set_offsets(list(zip(tx, ty)) if tx else [[]])

        ax.set_ylim(0, 140)

        # SpO2
        if state.spo2:
            col = "#00e5ff" if state.spo2 >= 95 else ("#ffcc00" if state.spo2 >= 90 else "#ff4444")
            spo2_txt.set_text(f"SpO₂  {state.spo2}%")
            spo2_txt.set_color(col)
        else:
            spo2_txt.set_text("SpO₂  ---")

        # Measured BPM from troughs
        if state.measured_bpm:
            bpm_txt.set_text(f"Pulse  {state.measured_bpm:.1f} bpm")
        else:
            bpm_txt.set_text("Pulse  --- bpm")

        # Hz / total
        hz = calc_hz()
        hz_txt.set_text(f"{hz:.1f} Hz  ·  {state.total:,} pts")

        # Connection status
        if state.connected:
            conn_txt.set_text("● LIVE")
            conn_txt.set_color("#00ff88")
        else:
            conn_txt.set_text(f"○ {state.status}")
            conn_txt.set_color("#ff6644")

        txt_status.set_text(state.last_line)
        return line_wave, scat_trough

    return update


# ── Entry point ───────────────────────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--address", default=None)
    ap.add_argument("--window",  type=float, default=6.0,
                    help="Seconds of PPG history shown (default 6)")
    ap.add_argument("--no-log",  action="store_true", help="Disable auto-logging")
    args = ap.parse_args()

    log_file = None
    if not args.no_log:
        log_dir  = os.path.join(os.path.dirname(__file__), "logs")
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(
            log_dir, datetime.now().strftime("%Y-%m-%d_%H-%M-%S") + "_graph.log")
        log_file = open(log_path, "w")
        log_file.write(f"# Session start: {datetime.now().isoformat()}\n"
                       f"# Pulse measured trough-to-trough (diastolic minima)\n"
                       f"# TROUGH_HALF_WIN={TROUGH_HALF_WIN} samples  "
                       f"REFRACTORY={TROUGH_REFRACTORY}s  "
                       f"BPM_HISTORY={BPM_HISTORY} intervals\n\n")
        print(f"Logging → {log_path}")

    t = threading.Thread(target=ble_thread, args=(args.address, log_file), daemon=True)
    t.start()

    (fig, ax, line_wave, scat_trough, txt_status,
     spo2_txt, bpm_txt, hz_txt, conn_txt) = build_figure(args.window)

    updater = make_updater(ax, line_wave, scat_trough, txt_status,
                           spo2_txt, bpm_txt, hz_txt, conn_txt, args.window)

    ani = animation.FuncAnimation(fig, updater, interval=50,
                                   blit=False, cache_frame_data=False)

    plt.show()

    if log_file:
        log_file.write(f"\n# Session end: {datetime.now().isoformat()}\n")
        log_file.close()


if __name__ == "__main__":
    main()

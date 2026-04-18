#!/usr/bin/env python3
"""
Real-time pulse oximeter terminal monitor.
VT100/curses display: scrolling PPG waveform, SpO2, HR, sample rate.

Usage:
    python monitor.py
    python monitor.py --address D8030750-B492-BC79-889C-42858076BA11
    python monitor.py --log                  # also write timestamped log
"""

import asyncio
import collections
import curses
import os
import sys
import time
import argparse
from datetime import datetime
from typing import Optional

sys.path.insert(0, os.path.dirname(__file__))
from pc60f_stream import PacketParser, NUS_TX_CHAR_UUID, NUS_SERVICE_UUID
from bleak import BleakClient, BleakScanner

# ── Shared state (written by BLE callback, read by display loop) ──────────────
class State:
    def __init__(self, max_samples=2000):
        self.samples      = collections.deque(maxlen=max_samples)
        self.beat_flags   = collections.deque(maxlen=max_samples)  # True = beat marker
        self.tick_times   = collections.deque(maxlen=300)          # monotonic, for Hz
        self.spo2         = None
        self.hr_raw       = None
        self.last_ts      = ""
        self.last_raw     = ""
        self.connected    = False
        self.status       = "Scanning…"
        self.total_samples = 0

state = State()


# ── BLE connection ─────────────────────────────────────────────────────────────
async def find_device(timeout=12.0):
    addr = None
    name = None
    def cb(dev, adv):
        nonlocal addr, name
        if addr: return
        uuids = [str(u).lower() for u in (adv.service_uuids or [])]
        n = (dev.name or "").strip()
        if NUS_SERVICE_UUID in uuids or "ks-60" in n.lower():
            addr, name = dev.address, n
    scanner = BleakScanner(cb)
    await scanner.start()
    for _ in range(int(timeout * 10)):
        await asyncio.sleep(0.1)
        if addr: break
    await scanner.stop()
    return addr, name or addr


async def ble_task(address, log_file=None):
    parser = PacketParser()

    def on_notify(_handle, data: bytearray):
        rec = parser.parse(bytes(data))
        if not rec: return
        now = datetime.now()
        ts  = now.strftime("%H:%M:%S.%f")[:-3]

        if rec["type"] == "wave":
            for i, v in enumerate(rec["samples"]):
                state.samples.append(v)
                state.beat_flags.append(rec["markers"][i])
                state.tick_times.append(time.monotonic())
                state.total_samples += 1
            state.last_ts  = ts
            state.last_raw = "PPG " + " ".join(
                ("*" if rec["markers"][i] else "·") + f"{rec['samples'][i]:3d}"
                for i in range(5)
            )
            if log_file:
                spo2_tag = f"  SpO2={state.spo2}%" if state.spo2 else ""
                log_file.write(f"{now.strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]}  "
                               f"{state.last_raw}{spo2_tag}\n")
                log_file.flush()

        elif rec["type"] == "meas":
            state.spo2   = rec["spo2"]
            state.hr_raw = rec["hr_raw"]
            state.last_ts  = ts
            state.last_raw = f"MEAS SpO2={rec['spo2']}%  HR~{rec['hr_raw']}"
            if log_file:
                log_file.write(f"{now.strftime('%Y-%m-%d %H:%M:%S.%f')[:-3]}  "
                               f"MEAS SpO2={rec['spo2']}% hr_raw={rec['hr_raw']}  raw={rec['raw']}\n")
                log_file.flush()

    # Keep reconnecting if dropped
    while True:
        state.status = "Scanning…"
        state.connected = False
        if not address:
            state.status = "Scanning for KS-60FW…"
            address, _ = await find_device(12.0)
            if not address:
                state.status = "Not found — press button on oximeter"
                await asyncio.sleep(3)
                continue

        state.status = f"Connecting to {address}…"
        try:
            async with BleakClient(address, timeout=10.0) as client:
                state.connected = True
                state.status = "Connected"
                await client.start_notify(NUS_TX_CHAR_UUID, on_notify)
                while client.is_connected:
                    await asyncio.sleep(0.5)
                await client.stop_notify(NUS_TX_CHAR_UUID)
        except Exception as e:
            state.status = f"Error: {e}"
        state.connected = False
        await asyncio.sleep(2)
        address = None   # rescan on reconnect


# ── Drawing ───────────────────────────────────────────────────────────────────
def sample_rate():
    t = state.tick_times
    if len(t) < 2: return 0.0
    elapsed = t[-1] - t[0]
    return 0.0 if elapsed <= 0 else (len(t) - 1) / elapsed


def draw(scr, flash_state: list):
    try:
        scr.erase()
        h, w = scr.getmaxyx()

        GRAPH_H   = max(6, h - 7)   # rows for waveform
        GRAPH_TOP = 1
        GRAPH_W   = w - 6            # columns for waveform (leave left gutter)
        X_OFF     = 5                # left gutter width
        STATS_ROW = GRAPH_TOP + GRAPH_H + 1
        FLASH_ROW = STATS_ROW + 2

        C_BORDER = curses.color_pair(2)
        C_WAVE   = curses.color_pair(1)
        C_BEAT   = curses.color_pair(4)
        C_STATS  = curses.color_pair(3)
        C_FLASH0 = curses.color_pair(5)
        C_FLASH1 = curses.color_pair(6)
        C_DIM    = curses.color_pair(2) | curses.A_DIM

        # ── Title bar ─────────────────────────────────────────────────
        title = " KS-60FW Pulse Monitor "
        scr.addstr(0, 0, "━" * (w - 1), C_BORDER | curses.A_BOLD)
        scr.addstr(0, max(0, (w - len(title)) // 2), title,
                   C_BORDER | curses.A_BOLD | curses.A_REVERSE)

        # ── Waveform ──────────────────────────────────────────────────
        samples   = list(state.samples)
        beats     = list(state.beat_flags)

        if samples:
            # Use last GRAPH_W samples (newest on right)
            n       = min(len(samples), GRAPH_W)
            sl      = samples[-n:]
            bl      = beats[-n:]
            vmin    = max(0, min(sl) - 2)
            vmax    = max(vmin + 1, max(sl) + 2)
            vrange  = vmax - vmin

            # Y-axis labels
            scr.addstr(GRAPH_TOP,              0, f"{vmax:4d}", C_DIM)
            scr.addstr(GRAPH_TOP + GRAPH_H//2, 0, f"{(vmax+vmin)//2:4d}", C_DIM)
            scr.addstr(GRAPH_TOP + GRAPH_H - 1,0, f"{vmin:4d}", C_DIM)

            # Left border
            for row in range(GRAPH_TOP, GRAPH_TOP + GRAPH_H):
                scr.addstr(row, X_OFF - 1, "│", C_DIM)

            # Plot: for each x column, draw the sample at correct height
            prev_plot_y = None
            for i, (v, beat) in enumerate(zip(sl, bl)):
                x = X_OFF + i
                if x >= w - 1: break

                norm   = (v - vmin) / vrange
                plot_y = GRAPH_TOP + GRAPH_H - 1 - int(norm * (GRAPH_H - 1))
                plot_y = max(GRAPH_TOP, min(GRAPH_TOP + GRAPH_H - 1, plot_y))

                ch   = "▮" if beat else "█"
                attr = (C_BEAT | curses.A_BOLD) if beat else (C_WAVE | curses.A_BOLD)

                # Draw vertical connector if jump > 1 row
                if prev_plot_y is not None and abs(plot_y - prev_plot_y) > 1:
                    lo = min(plot_y, prev_plot_y)
                    hi = max(plot_y, prev_plot_y)
                    for fy in range(lo + 1, hi):
                        if GRAPH_TOP <= fy < GRAPH_TOP + GRAPH_H:
                            try:
                                scr.addstr(fy, x, "│", C_WAVE)
                            except curses.error:
                                pass

                try:
                    scr.addstr(plot_y, x, ch, attr)
                except curses.error:
                    pass
                prev_plot_y = plot_y

            # Midline
            mid_y = GRAPH_TOP + GRAPH_H // 2
            for x in range(X_OFF, min(X_OFF + GRAPH_W, w - 1)):
                try:
                    ch = scr.inch(mid_y, x)
                    if ch & 0xFF == ord(' '):
                        scr.addstr(mid_y, x, "╌", C_DIM)
                except curses.error:
                    pass

        else:
            msg = "── waiting for signal ──"
            scr.addstr(GRAPH_TOP + GRAPH_H // 2,
                       max(X_OFF, (w - len(msg)) // 2),
                       msg, C_DIM)

        # Graph bottom border
        if GRAPH_TOP + GRAPH_H < h - 1:
            scr.addstr(GRAPH_TOP + GRAPH_H, 0,
                       "━" * (w - 1), C_DIM)

        # ── Stats bar ─────────────────────────────────────────────────
        if STATS_ROW < h - 1:
            hz     = sample_rate()
            spo2_s = f"SpO₂ {state.spo2:3d}%" if state.spo2 else "SpO₂  ---%"
            hr_s   = f"HR {state.hr_raw:3d}" if state.hr_raw else "HR  ---"
            hz_s   = f"{hz:5.1f} Hz"
            tot_s  = f"{state.total_samples:,} samples"
            conn_s = ("● LIVE" if state.connected
                      else f"○ {state.status}")

            # Colour SpO2 by value
            spo2_c = C_STATS
            if state.spo2:
                if state.spo2 >= 95: spo2_c = curses.color_pair(1) | curses.A_BOLD
                elif state.spo2 >= 90: spo2_c = curses.color_pair(3) | curses.A_BOLD
                else: spo2_c = curses.color_pair(4) | curses.A_BOLD

            col = 2
            def stat(label, val, color):
                nonlocal col
                try:
                    scr.addstr(STATS_ROW, col, label + " ", C_DIM)
                    col += len(label) + 1
                    scr.addstr(STATS_ROW, col, val, color)
                    col += len(val) + 3
                except curses.error:
                    pass

            stat("SpO₂", f"{state.spo2:3d}%" if state.spo2 else " ---%", spo2_c)
            stat("HR",   f"{state.hr_raw:3d} bpm" if state.hr_raw else "--- bpm", C_STATS | curses.A_BOLD)
            stat("Rate", hz_s, C_STATS)
            stat("Total", tot_s, C_DIM)
            try:
                conn_color = (curses.color_pair(1) | curses.A_BOLD if state.connected
                              else curses.color_pair(4))
                scr.addstr(STATS_ROW, w - len(conn_s) - 2, conn_s, conn_color)
            except curses.error:
                pass

        # ── Flash line ────────────────────────────────────────────────
        if FLASH_ROW < h - 1 and state.last_raw:
            flash_on = flash_state[0]
            ts_part  = state.last_ts
            raw_part = state.last_raw
            line     = f"  ▶  {ts_part}  {raw_part}"
            attr     = (C_FLASH1 | curses.A_BOLD) if flash_on else C_FLASH0
            try:
                scr.addstr(FLASH_ROW, 0, line[:w - 1].ljust(w - 1), attr)
            except curses.error:
                pass

        # ── Bottom border ─────────────────────────────────────────────
        try:
            scr.addstr(h - 1, 0, "━" * (w - 1), C_BORDER)
            help_s = " q=quit "
            scr.addstr(h - 1, w - len(help_s) - 1, help_s, C_DIM)
        except curses.error:
            pass

        scr.refresh()
    except curses.error:
        pass   # terminal too small — skip frame


# ── Main curses + asyncio entrypoint ──────────────────────────────────────────
async def ui_loop(scr):
    flash_state = [False]
    last_flash  = time.monotonic()

    while True:
        now = time.monotonic()
        if now - last_flash > 0.4:          # toggle flash every 400 ms
            flash_state[0] = not flash_state[0]
            last_flash = now

        draw(scr, flash_state)

        # Non-blocking key check
        key = scr.getch()
        if key in (ord('q'), ord('Q'), 27):
            return

        await asyncio.sleep(0.05)            # ~20 fps


async def run_all(address, do_log):
    log_file = None
    if do_log:
        log_dir = os.path.join(os.path.dirname(__file__), "logs")
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir,
                                datetime.now().strftime("%Y-%m-%d_%H-%M-%S") + "_monitor.log")
        log_file = open(log_path, "w")
        log_file.write(f"# Monitor session start: {datetime.now().isoformat()}\n\n")

    await asyncio.gather(
        ble_task(address, log_file),
        ui_loop(_scr_ref[0]),
    )

    if log_file:
        log_file.write(f"\n# Session end: {datetime.now().isoformat()}\n")
        log_file.close()


_scr_ref = [None]

def curses_main(stdscr):
    _scr_ref[0] = stdscr

    curses.curs_set(0)
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(1, curses.COLOR_GREEN,   -1)   # good / waveform
    curses.init_pair(2, curses.COLOR_CYAN,    -1)   # border / labels
    curses.init_pair(3, curses.COLOR_YELLOW,  -1)   # stats
    curses.init_pair(4, curses.COLOR_RED,     -1)   # beat marker / alert
    curses.init_pair(5, curses.COLOR_WHITE,   -1)   # flash off
    curses.init_pair(6, curses.COLOR_BLACK,   curses.COLOR_GREEN)  # flash on
    stdscr.nodelay(True)

    asyncio.run(run_all(_args.address, _args.log))


_args = None

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Real-time pulse oximeter terminal monitor")
    ap.add_argument("--address", default=None, help="BLE address/UUID (skips scan)")
    ap.add_argument("--log",     action="store_true", help="Write timestamped log file")
    _args = ap.parse_args()

    try:
        curses.wrapper(curses_main)
    except KeyboardInterrupt:
        pass

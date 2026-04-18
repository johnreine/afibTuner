import 'dart:typed_data';

// ── Parsed packet types ───────────────────────────────────────────────────────

class WavePacket {
  final List<int> samples;   // PPG amplitudes, 0–127
  final List<bool> markers;  // device beat-detection flags
  final DateTime timestamp;

  WavePacket({
    required this.samples,
    required this.markers,
    required this.timestamp,
  });
}

class MeasPacket {
  final int spo2;    // SpO2 %
  final int hrRaw;   // raw HR byte from device
  final DateTime timestamp;

  MeasPacket({
    required this.spo2,
    required this.hrRaw,
    required this.timestamp,
  });
}

// ── Packet parser ─────────────────────────────────────────────────────────────
//
// KS-60FW / PC-60F BLE packet format (Nordic UART Service, TX characteristic):
//
//   Type 07  (11 bytes) — PPG waveform, 5 samples per notification:
//     AA 55 0F 07 02  [w0 w1 w2 w3 w4]  [cs]
//     w0-w4 = PPG amplitude 0-127 (bit 7 = pulse-detect marker)
//
//   Type 08  (12 bytes) — SpO2 + HR reading, ~1 Hz:
//     AA 55 0F 08 01  [spo2]  [hr_raw]  00 [?] 00 C0  [cs]
//
//   Type F0  (7 bytes)  — device heartbeat, ignored.

class PacketParser {
  static dynamic parse(Uint8List data) {
    if (data.length < 4) return null;
    if (data[0] != 0xAA || data[1] != 0x55) return null;
    if (data[2] == 0xF0) return null; // heartbeat — ignore
    if (data[2] != 0x0F) return null;

    final ptype = data[3];
    final now = DateTime.now();

    if (ptype == 0x07 && data.length >= 11) {
      return WavePacket(
        samples: List.generate(5, (i) => data[5 + i] & 0x7F),
        markers: List.generate(5, (i) => (data[5 + i] & 0x80) != 0),
        timestamp: now,
      );
    }

    if (ptype == 0x08 && data.length >= 8) {
      return MeasPacket(spo2: data[5], hrRaw: data[6], timestamp: now);
    }

    return null;
  }
}

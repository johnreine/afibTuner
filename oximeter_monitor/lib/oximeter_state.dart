import 'dart:collection';
import 'dart:io';
import 'package:intl/intl.dart';
import 'package:path_provider/path_provider.dart';
import 'packet_parser.dart';
import 'trough_detector.dart';

// ── Sample point for chart ────────────────────────────────────────────────────
class Sample {
  final double time;  // seconds since session start
  final int value;
  Sample(this.time, this.value);
}

// ── Shared observable state ───────────────────────────────────────────────────
class OximeterState {
  static const int maxSamples   = 60 * 12;  // 12 seconds at 60 Hz
  static const double sampleHz  = 60.0;

  final _samples   = ListQueue<Sample>();
  final _detector  = TroughDetector();

  int?    spo2;
  int?    hrRaw;
  double? measuredBpm;
  double  sampleRate  = 0.0;
  int     totalSamples = 0;
  String  lastLine    = '';

  // Sample-rate tracking
  final _tickTimes = ListQueue<DateTime>();

  // For trough detection we keep plain lists in sync
  final _vList = ListQueue<int>();
  final _tList = ListQueue<double>();

  final DateTime _sessionStart = DateTime.now();
  double _t0 = 0;
  bool _t0Set = false;

  // Logging
  IOSink? _logSink;

  List<Sample>  get samples  => _samples.toList();
  List<TroughPoint> get troughs => _detector.troughs;

  // ── Initialise log file ───────────────────────────────────────────────────
  Future<String> initLog() async {
    final dir  = await getApplicationDocumentsDirectory();
    final name = 'oximeter_${DateFormat('yyyy-MM-dd_HH-mm-ss').format(_sessionStart)}.log';
    final file = File('${dir.path}/$name');
    _logSink   = file.openWrite();
    _logSink!.writeln('# Session start: ${_sessionStart.toIso8601String()}');
    _logSink!.writeln('# Pulse measured trough-to-trough (diastolic minima)\n');
    return file.path;
  }

  void closeLog() {
    _logSink?.close();
    _logSink = null;
  }

  // ── Ingest wave packet ────────────────────────────────────────────────────
  void addWave(WavePacket pkt) {
    final now = DateTime.now();
    final wallMs = now.millisecondsSinceEpoch / 1000.0;

    if (!_t0Set) { _t0 = wallMs; _t0Set = true; }

    final batchSize = pkt.samples.length;

    for (var i = 0; i < batchSize; i++) {
      final v = pkt.samples[i];
      final t = (wallMs - _t0) - (batchSize - 1 - i) / sampleHz;

      _samples.add(Sample(t, v));
      _vList.add(v);
      _tList.add(t);
      _tickTimes.add(now);
      totalSamples++;

      while (_samples.length > maxSamples) {
        _samples.removeFirst(); _vList.removeFirst(); _tList.removeFirst();
      }
      while (_tickTimes.length > 300) { _tickTimes.removeFirst(); }
    }

    // Trough detection
    _detector.process(_vList.toList(), _tList.toList(), batchSize);
    measuredBpm = _detector.measuredBpm;

    // Sample rate
    if (_tickTimes.length >= 2) {
      final elapsed = _tickTimes.last.difference(_tickTimes.first).inMicroseconds / 1e6;
      sampleRate = elapsed > 0 ? (_tickTimes.length - 1) / elapsed : 0;
    }

    // Log line
    final ts = DateFormat('HH:mm:ss.SSS').format(now);
    final ppg = List.generate(batchSize, (i) =>
      '${pkt.markers[i] ? "*" : "·"}${pkt.samples[i].toString().padLeft(3)}').join(' ');
    final spo2tag = spo2 != null ? '  SpO2=$spo2%' : '';
    final bpmtag  = measuredBpm != null ? '  bpm=${measuredBpm!.toStringAsFixed(1)}' : '';
    lastLine = '$ts  PPG  $ppg$spo2tag$bpmtag';
    _logSink?.writeln(lastLine);
  }

  // ── Ingest meas packet ────────────────────────────────────────────────────
  void addMeas(MeasPacket pkt) {
    spo2   = pkt.spo2;
    hrRaw  = pkt.hrRaw;
    final ts = DateFormat('HH:mm:ss.SSS').format(pkt.timestamp);
    final bpmtag = measuredBpm != null ? '  measured_bpm=${measuredBpm!.toStringAsFixed(1)}' : '';
    lastLine = '$ts  MEAS  SpO2=${pkt.spo2}%  hr_raw=${pkt.hrRaw}$bpmtag';
    _logSink?.writeln(lastLine);
  }

  void reset() {
    _samples.clear(); _vList.clear(); _tList.clear(); _tickTimes.clear();
    spo2 = hrRaw = null; measuredBpm = null;
    sampleRate = 0; totalSamples = 0; lastLine = ''; _t0Set = false;
  }
}

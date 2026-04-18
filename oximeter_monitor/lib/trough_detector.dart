import 'dart:collection';
import 'dart:math' as math;

// ── Trough detector ───────────────────────────────────────────────────────────
//
// Detects diastolic minima (troughs) in the PPG waveform and derives
// pulse rate from inter-trough intervals.
//
// Algorithm (ported from Python graph.py):
//   1. Smooth signal with a short moving average to suppress noise
//   2. For each new candidate (every sample in the incoming batch),
//      check whether it is a local minimum within ±HALF_WIN samples
//   3. Apply a refractory period to prevent double-detection
//   4. BPM = 60 / median(last BPM_HISTORY intervals)

const int _halfWin    = 12;    // ±12 samples = ±200 ms at 60 Hz
const int _smoothN    = 5;     // moving-average kernel width
const double _refractorySec = 0.35; // min seconds between troughs
const int _bpmHistory = 8;     // intervals kept for median BPM

class TroughPoint {
  final double time;  // monotonic seconds from session start
  final int value;    // raw PPG amplitude
  TroughPoint(this.time, this.value);
}

class TroughDetector {
  final Queue<TroughPoint> _troughs = Queue();
  final Queue<double> _intervals = Queue(); // inter-trough intervals (s)

  double? measuredBpm;

  // Called once per notification batch.
  // vList / tList are the full rolling buffers (as plain Lists).
  void process(List<int> vList, List<double> tList, int batchSize) {
    final n  = vList.length;
    final hw = _halfWin;

    if (n < 2 * hw + 1) return;

    final smoothed = _movingAvg(vList, _smoothN);

    // Check every sample in the newly arrived batch that now has full context
    final firstNew = math.max(hw, n - hw - batchSize);
    final lastNew  = n - hw - 1;

    for (var ci = firstNew; ci <= lastNew; ci++) {
      final centerS = smoothed[ci];

      // Minimum over left and right windows
      double minLeft  = double.infinity;
      double minRight = double.infinity;
      for (var j = ci - hw; j < ci; j++) {
        if (smoothed[j] < minLeft) minLeft = smoothed[j];
      }
      for (var j = ci + 1; j <= ci + hw; j++) {
        if (smoothed[j] < minRight) minRight = smoothed[j];
      }

      if (centerS > minLeft || centerS > minRight) continue;

      final tCandidate = tList[ci];

      // Refractory period
      if (_troughs.isNotEmpty &&
          (tCandidate - _troughs.last.time) < _refractorySec) {
        continue;
      }

      // Accept trough
      _troughs.add(TroughPoint(tCandidate, vList[ci]));
      while (_troughs.length > 60) { _troughs.removeFirst(); }

      // Inter-trough interval
      if (_troughs.length >= 2) {
        final interval =
            _troughs.last.time - _troughs.elementAt(_troughs.length - 2).time;
        if (interval > 0.3 && interval < 2.0) {
          _intervals.add(interval);
          while (_intervals.length > _bpmHistory) { _intervals.removeFirst(); }
        }
      }

      if (_intervals.isNotEmpty) {
        final sorted = _intervals.toList()..sort();
        final median = sorted[sorted.length ~/ 2];
        measuredBpm  = 60.0 / median;
      }
    }
  }

  List<TroughPoint> get troughs => _troughs.toList();

  // Simple centered moving average
  static List<double> _movingAvg(List<int> values, int n) {
    final half   = n ~/ 2;
    final length = values.length;
    return List.generate(length, (i) {
      final lo  = math.max(0, i - half);
      final hi  = math.min(length, i + half + 1);
      var   sum = 0.0;
      for (var j = lo; j < hi; j++) { sum += values[j]; }
      return sum / (hi - lo);
    });
  }
}

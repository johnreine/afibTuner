import 'dart:async';
import 'package:flutter/material.dart';
import 'package:fl_chart/fl_chart.dart';
import 'ble_service.dart';
import 'oximeter_state.dart';
import 'packet_parser.dart';

const double _windowSec = 6.0;   // seconds of waveform visible
const double _yMin      = 0.0;
const double _yMax      = 140.0;

class HomeScreen extends StatefulWidget {
  const HomeScreen({super.key});
  @override
  State<HomeScreen> createState() => _HomeScreenState();
}

class _HomeScreenState extends State<HomeScreen> {
  final _ble   = BleService();
  final _state = OximeterState();

  BleState _bleState = BleState(BleStatus.idle, 'Starting…');
  Timer?   _uiTimer;
  String?  _logPath;

  // ── Subscriptions ──────────────────────────────────────────────────────────
  StreamSubscription<BleState>?   _stateSub;
  StreamSubscription<WavePacket>? _waveSub;
  StreamSubscription<MeasPacket>? _measSub;

  @override
  void initState() {
    super.initState();
    _init();
  }

  Future<void> _init() async {
    _logPath = await _state.initLog();

    _stateSub = _ble.stateStream.listen((s) {
      if (mounted) setState(() => _bleState = s);
    });

    _waveSub = _ble.waveStream.listen((pkt) => _state.addWave(pkt));
    _measSub = _ble.measStream.listen((pkt) => _state.addMeas(pkt));

    // Refresh chart at 20 fps
    _uiTimer = Timer.periodic(const Duration(milliseconds: 50), (_) {
      if (mounted) setState(() {});
    });

    _ble.start();
  }

  @override
  void dispose() {
    _uiTimer?.cancel();
    _stateSub?.cancel();
    _waveSub?.cancel();
    _measSub?.cancel();
    _ble.dispose();
    _state.closeLog();
    super.dispose();
  }

  // ── Build chart data ───────────────────────────────────────────────────────
  List<FlSpot> _waveSpots() {
    final samples = _state.samples;
    if (samples.isEmpty) return [];
    final tEnd = samples.last.time;
    final tStart = tEnd - _windowSec;
    return samples
        .where((s) => s.time >= tStart)
        .map((s) => FlSpot(s.time - tStart, s.value.toDouble()))
        .toList();
  }

  List<FlSpot> _troughSpots() {
    final samples = _state.samples;
    if (samples.isEmpty) return [];
    final tEnd   = samples.last.time;
    final tStart = tEnd - _windowSec;
    return _state.troughs
        .where((t) => t.time >= tStart)
        .map((t) => FlSpot(t.time - tStart, t.value.toDouble()))
        .toList();
  }

  // ── Colours ────────────────────────────────────────────────────────────────
  Color _spo2Color() {
    final v = _state.spo2;
    if (v == null) return Colors.white54;
    if (v >= 95) return const Color(0xFF00E5FF);
    if (v >= 90) return Colors.amber;
    return Colors.red;
  }

  Color _connColor() {
    switch (_bleState.status) {
      case BleStatus.connected: return const Color(0xFF00FF88);
      case BleStatus.scanning:
      case BleStatus.connecting: return Colors.amber;
      default: return Colors.red;
    }
  }

  String _connIcon() =>
      _bleState.status == BleStatus.connected ? '● LIVE' : '○ ${_bleState.message}';

  // ── UI ─────────────────────────────────────────────────────────────────────
  @override
  Widget build(BuildContext context) {
    return Scaffold(
      backgroundColor: const Color(0xFF0A0A0A),
      body: SafeArea(
        child: Column(
          children: [
            _buildHeader(),
            Expanded(child: _buildChart()),
            _buildStatusBar(),
          ],
        ),
      ),
    );
  }

  // ── Header row: SpO2 | Pulse | Rate | Connection ──────────────────────────
  Widget _buildHeader() {
    final bpm = _state.measuredBpm;
    final hz  = _state.sampleRate;
    final pts = _state.totalSamples;

    return Container(
      color: const Color(0xFF0D0D1A),
      padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
      child: Row(
        mainAxisAlignment: MainAxisAlignment.spaceBetween,
        children: [
          // SpO2
          _statBlock(
            label: 'SpO₂',
            value: _state.spo2 != null ? '${_state.spo2}%' : '---',
            color: _spo2Color(),
            large: true,
          ),
          // Pulse (trough-measured)
          _statBlock(
            label: 'Pulse',
            value: bpm != null ? '${bpm.toStringAsFixed(1)} bpm' : '---',
            color: const Color(0xFF00FF88),
            large: true,
          ),
          // Sample rate + total
          Column(
            crossAxisAlignment: CrossAxisAlignment.end,
            children: [
              Text('${hz.toStringAsFixed(1)} Hz',
                  style: const TextStyle(color: Color(0xFFB0FF80),
                      fontSize: 14, fontWeight: FontWeight.bold)),
              Text('${_fmt(pts)} pts',
                  style: const TextStyle(color: Colors.white38, fontSize: 10)),
            ],
          ),
          // Connection
          Text(_connIcon(),
              style: TextStyle(color: _connColor(), fontSize: 11,
                  fontWeight: FontWeight.bold)),
        ],
      ),
    );
  }

  Widget _statBlock({
    required String label,
    required String value,
    required Color color,
    bool large = false,
  }) {
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(label,
            style: const TextStyle(color: Colors.white38, fontSize: 10)),
        Text(value,
            style: TextStyle(
                color: color,
                fontSize: large ? 22 : 16,
                fontWeight: FontWeight.bold,
                fontFamily: 'monospace')),
      ],
    );
  }

  // ── Waveform chart ─────────────────────────────────────────────────────────
  Widget _buildChart() {
    final waveSpots   = _waveSpots();
    final troughSpots = _troughSpots();

    return Padding(
      padding: const EdgeInsets.fromLTRB(4, 8, 8, 4),
      child: LineChart(
        duration: Duration.zero,        // no animation — real-time
        LineChartData(
          minX: 0, maxX: _windowSec,
          minY: _yMin, maxY: _yMax,
          clipData: const FlClipData.all(),
          backgroundColor: const Color(0xFF0D0D1A),
          gridData: FlGridData(
            show: true,
            drawVerticalLine: true,
            horizontalInterval: 20,
            verticalInterval: 1,
            getDrawingHorizontalLine: (_) => const FlLine(
                color: Color(0xFF1A1A2E), strokeWidth: 0.6),
            getDrawingVerticalLine: (_) => const FlLine(
                color: Color(0xFF1A1A2E), strokeWidth: 0.6),
          ),
          titlesData: FlTitlesData(
            leftTitles: AxisTitles(
              sideTitles: SideTitles(
                showTitles: true,
                reservedSize: 36,
                interval: 20,
                getTitlesWidget: (v, _) => Text(
                  v.toInt().toString(),
                  style: const TextStyle(color: Color(0xFF555577), fontSize: 9),
                ),
              ),
            ),
            bottomTitles: AxisTitles(
              sideTitles: SideTitles(
                showTitles: true,
                reservedSize: 18,
                interval: 1,
                getTitlesWidget: (v, _) => Text(
                  '${v.toInt()}s',
                  style: const TextStyle(color: Color(0xFF555577), fontSize: 9),
                ),
              ),
            ),
            topTitles:   const AxisTitles(sideTitles: SideTitles(showTitles: false)),
            rightTitles: const AxisTitles(sideTitles: SideTitles(showTitles: false)),
          ),
          borderData: FlBorderData(
            show: true,
            border: Border.all(color: const Color(0xFF222233), width: 1),
          ),
          lineBarsData: [
            // ── PPG waveform ──────────────────────────────────────────────
            LineChartBarData(
              spots: waveSpots,
              isCurved: false,
              color: const Color(0xFF00E5FF),
              barWidth: 1.5,
              isStrokeCapRound: false,
              dotData: const FlDotData(show: false),
              belowBarData: BarAreaData(
                show: true,
                color: const Color(0xFF00E5FF).withValues(alpha: 0.06),
              ),
            ),
            // ── Trough markers (green ▲) ──────────────────────────────────
            LineChartBarData(
              spots: troughSpots,
              isCurved: false,
              color: Colors.transparent,
              barWidth: 0,
              dotData: FlDotData(
                show: true,
                getDotPainter: (spot, pct, bar, idx) =>
                    FlDotCirclePainter(
                      radius: 5,
                      color: const Color(0xFF00FF88),
                      strokeWidth: 0,
                      strokeColor: Colors.transparent,
                    ),
              ),
            ),
          ],
          lineTouchData: const LineTouchData(enabled: false),
        ),
      ),
    );
  }

  // ── Status bar ─────────────────────────────────────────────────────────────
  Widget _buildStatusBar() {
    return Container(
      width: double.infinity,
      color: const Color(0xFF0D0D1A),
      padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 6),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(
            _state.lastLine,
            style: const TextStyle(
                color: Color(0xFFAAAACC), fontSize: 9,
                fontFamily: 'monospace'),
            maxLines: 1,
            overflow: TextOverflow.ellipsis,
          ),
          if (_logPath != null)
            Text(
              '▸ $_logPath',
              style: const TextStyle(color: Colors.white24, fontSize: 8),
              maxLines: 1,
              overflow: TextOverflow.ellipsis,
            ),
        ],
      ),
    );
  }

  String _fmt(int n) {
    if (n >= 1000000) return '${(n / 1000000).toStringAsFixed(1)}M';
    if (n >= 1000)    return '${(n / 1000).toStringAsFixed(1)}k';
    return n.toString();
  }
}

import 'dart:async';
import 'dart:typed_data';
import 'package:flutter_blue_plus/flutter_blue_plus.dart';
import 'packet_parser.dart';

// ── NUS UUIDs ─────────────────────────────────────────────────────────────────
const String _nusSvcUuid = '6e400001-b5a3-f393-e0a9-e50e24dcca9e';
const String _nusTxUuid  = '6e400003-b5a3-f393-e0a9-e50e24dcca9e'; // notify

// ── Connection state ──────────────────────────────────────────────────────────
enum BleStatus { idle, scanning, connecting, connected, error }

class BleState {
  final BleStatus status;
  final String    message;
  BleState(this.status, this.message);
}

// ── BLE service ───────────────────────────────────────────────────────────────
class BleService {
  final _stateCtrl  = StreamController<BleState>.broadcast();
  final _waveCtrl   = StreamController<WavePacket>.broadcast();
  final _measCtrl   = StreamController<MeasPacket>.broadcast();

  Stream<BleState>   get stateStream => _stateCtrl.stream;
  Stream<WavePacket> get waveStream  => _waveCtrl.stream;
  Stream<MeasPacket> get measStream  => _measCtrl.stream;

  BluetoothDevice? _device;
  StreamSubscription<List<ScanResult>>? _scanSub;
  StreamSubscription<BluetoothConnectionState>? _connSub;
  StreamSubscription<List<int>>? _notifySub;
  bool _running = false;

  void _emit(BleStatus s, String msg) => _stateCtrl.add(BleState(s, msg));

  // ── Start: scan → connect → notify loop ───────────────────────────────────
  Future<void> start() async {
    _running = true;
    while (_running) {
      await _scanAndConnect();
      if (_running) await Future.delayed(const Duration(seconds: 3));
    }
  }

  void stop() {
    _running = false;
    _scanSub?.cancel();
    _connSub?.cancel();
    _notifySub?.cancel();
    _device?.disconnect();
  }

  Future<void> _scanAndConnect() async {
    // ── Scan ────────────────────────────────────────────────────────────────
    _emit(BleStatus.scanning, 'Scanning for KS-60FW…');
    BluetoothDevice? found;

    final completer = Completer<BluetoothDevice>();

    await FlutterBluePlus.startScan(
      withServices: [Guid(_nusSvcUuid)],
      timeout: const Duration(seconds: 15),
    );

    _scanSub = FlutterBluePlus.scanResults.listen((results) {
      for (final r in results) {
        if (!completer.isCompleted) {
          completer.complete(r.device);
        }
      }
    });

    try {
      found = await completer.future
          .timeout(const Duration(seconds: 16));
    } catch (_) {
      _emit(BleStatus.idle, 'Not found — press button on oximeter');
      await FlutterBluePlus.stopScan();
      _scanSub?.cancel();
      return;
    }

    await FlutterBluePlus.stopScan();
    _scanSub?.cancel();

    // ── Connect ─────────────────────────────────────────────────────────────
    _device = found;
    _emit(BleStatus.connecting, 'Connecting to ${found.platformName}…');

    try {
      await found.connect(timeout: const Duration(seconds: 10));
    } catch (e) {
      _emit(BleStatus.error, 'Connect failed: $e');
      return;
    }

    _connSub = found.connectionState.listen((cs) {
      if (cs == BluetoothConnectionState.disconnected) {
        _emit(BleStatus.idle, 'Disconnected — reconnecting…');
        _notifySub?.cancel();
      }
    });

    // ── Discover services → enable notify ───────────────────────────────────
    List<BluetoothService> services;
    try {
      services = await found.discoverServices();
    } catch (e) {
      _emit(BleStatus.error, 'Service discovery failed: $e');
      return;
    }

    BluetoothCharacteristic? txChar;
    for (final svc in services) {
      if (svc.uuid.toString().toLowerCase() == _nusSvcUuid) {
        for (final c in svc.characteristics) {
          if (c.uuid.toString().toLowerCase() == _nusTxUuid) {
            txChar = c;
            break;
          }
        }
      }
    }

    if (txChar == null) {
      _emit(BleStatus.error, 'NUS TX characteristic not found');
      return;
    }

    await txChar.setNotifyValue(true);
    _emit(BleStatus.connected, 'Live — ${found.platformName}');

    _notifySub = txChar.onValueReceived.listen((raw) {
      final packet = PacketParser.parse(Uint8List.fromList(raw));
      if (packet is WavePacket) _waveCtrl.add(packet);
      if (packet is MeasPacket) _measCtrl.add(packet);
    });

    // ── Wait until disconnected ──────────────────────────────────────────────
    await found.connectionState
        .where((s) => s == BluetoothConnectionState.disconnected)
        .first;
  }

  void dispose() {
    stop();
    _stateCtrl.close();
    _waveCtrl.close();
    _measCtrl.close();
  }
}

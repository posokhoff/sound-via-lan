"""PySide6 GUI for the LAN audio transmitter (window + system tray)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QTimer, Signal, Slot
from PySide6.QtGui import QAction, QCloseEvent
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QSystemTrayIcon,
    QMenu,
    QVBoxLayout,
    QWidget,
)

from shared.audio_devices import list_devices, platform_loopback_hint
from shared.config import save_config, validate_config
from shared.tray_icon import make_app_icon, make_status_icon
from transmitter.app import build_capture
from transmitter.capture import AudioCapture

# source_mode -> (source, label, hint)
SOURCE_MODES: list[tuple[str, str, str, str]] = [
    (
        "system",
        "loopback",
        "All system sound",
        "Captures everything playing on the default (or selected) output — browser, players, calls.",
    ),
    (
        "output",
        "loopback",
        "Specific playback device",
        "Loopback of one output device. Point a browser/app at that device (or a Virtual Cable) to isolate it.",
    ),
    (
        "browser",
        "loopback",
        "Browser / single app (via Virtual Cable)",
        "Windows cannot capture one app natively here. Route the browser to a Virtual Audio Cable, then pick that cable below.",
    ),
    (
        "microphone",
        "device",
        "Microphone / line input",
        "Captures a physical or virtual input device.",
    ),
]


class StatusBridge(QObject):
    message = Signal(str)
    error = Signal(str)


class TransmitterWindow(QMainWindow):
    def __init__(self, cfg: dict[str, Any], config_path: Path | None = None) -> None:
        super().__init__()
        self.setWindowTitle("LAN Audio Transmitter")
        self.resize(560, 520)
        self.setWindowIcon(make_app_icon())
        self.cfg = dict(cfg)
        self.config_path = config_path
        self.capture: AudioCapture | None = None
        self._force_quit = False
        self.bridge = StatusBridge()
        self.bridge.message.connect(self._on_status)
        self.bridge.error.connect(self._on_error)

        root = QWidget()
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)

        form_box = QGroupBox("Settings")
        form = QFormLayout(form_box)

        self.host_edit = QLineEdit(str(self.cfg.get("receiver_host", "")))
        self.port_spin = QSpinBox()
        self.port_spin.setRange(1, 65535)
        self.port_spin.setValue(int(self.cfg.get("receiver_port", 5005)))

        self.source_combo = QComboBox()
        for mode, _src, label, _hint in SOURCE_MODES:
            self.source_combo.addItem(label, mode)
        mode = str(self.cfg.get("source_mode") or "system")
        idx = self.source_combo.findData(mode)
        self.source_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.source_combo.currentIndexChanged.connect(self._on_source_changed)

        self.device_combo = QComboBox()
        self.refresh_btn = QPushButton("Refresh devices")
        self.refresh_btn.clicked.connect(self.refresh_devices)
        device_row = QHBoxLayout()
        device_row.addWidget(self.device_combo, stretch=1)
        device_row.addWidget(self.refresh_btn)

        self.rate_spin = QSpinBox()
        self.rate_spin.setRange(8000, 192000)
        self.rate_spin.setSingleStep(1000)
        self.rate_spin.setValue(int(self.cfg.get("sample_rate", 48000)))

        self.channels_spin = QSpinBox()
        self.channels_spin.setRange(1, 8)
        self.channels_spin.setValue(int(self.cfg.get("channels", 2)))

        self.block_spin = QSpinBox()
        self.block_spin.setRange(64, 8192)
        self.block_spin.setValue(int(self.cfg.get("blocksize", 960)))
        self.block_spin.setToolTip("960 ≈ 20 ms at 48 kHz. Larger = fewer glitches, more latency.")

        self.bind_edit = QLineEdit(str(self.cfg.get("bind_local_ip") or ""))

        form.addRow("Receiver IP", self.host_edit)
        form.addRow("Receiver port", self.port_spin)
        form.addRow("Sound source", self.source_combo)
        form.addRow("Device", device_row)
        form.addRow("Sample rate", self.rate_spin)
        form.addRow("Channels", self.channels_spin)
        form.addRow("Block size", self.block_spin)
        form.addRow("Bind local IP", self.bind_edit)
        layout.addWidget(form_box)

        self.hint_label = QLabel()
        self.hint_label.setWordWrap(True)
        layout.addWidget(self.hint_label)

        link_row = QHBoxLayout()
        self.link_dot = QLabel("●")
        self.link_dot.setStyleSheet("color: #757575; font-size: 18px;")
        self.link_label = QLabel("Receiver: idle")
        link_row.addWidget(self.link_dot)
        link_row.addWidget(self.link_label, stretch=1)
        layout.addLayout(link_row)

        btns = QHBoxLayout()
        self.start_btn = QPushButton("Start")
        self.stop_btn = QPushButton("Stop")
        self.save_btn = QPushButton("Save config")
        self.stop_btn.setEnabled(False)
        self.start_btn.clicked.connect(self.start_stream)
        self.stop_btn.clicked.connect(self.stop_stream)
        self.save_btn.clicked.connect(self.save_config_dialog)
        btns.addWidget(self.start_btn)
        btns.addWidget(self.stop_btn)
        btns.addWidget(self.save_btn)
        layout.addLayout(btns)

        self.status_label = QLabel("Ready — close window to keep running in tray")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        self.stats_label = QLabel("")
        layout.addWidget(self.stats_label)
        layout.addStretch(1)

        self.timer = QTimer(self)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self._update_stats)

        self._setup_tray()
        self._on_source_changed()
        self._select_device_from_cfg()

    def _setup_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = None
            return
        self.tray = QSystemTrayIcon(make_status_icon(None), self)
        self.tray.setToolTip("LAN Audio Transmitter")
        menu = QMenu()
        act_show = QAction("Open settings", self)
        act_show.triggered.connect(self._show_from_tray)
        act_start = QAction("Start", self)
        act_start.triggered.connect(self.start_stream)
        act_stop = QAction("Stop", self)
        act_stop.triggered.connect(self.stop_stream)
        act_quit = QAction("Quit", self)
        act_quit.triggered.connect(self._quit_app)
        menu.addAction(act_show)
        menu.addSeparator()
        menu.addAction(act_start)
        menu.addAction(act_stop)
        menu.addSeparator()
        menu.addAction(act_quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _mode_meta(self) -> tuple[str, str, str, str]:
        mode = self.source_combo.currentData()
        for item in SOURCE_MODES:
            if item[0] == mode:
                return item
        return SOURCE_MODES[0]

    @Slot()
    def _on_source_changed(self) -> None:
        mode, _src, _label, hint = self._mode_meta()
        self.hint_label.setText(f"{hint}\n{platform_loopback_hint()}")
        self.refresh_devices()

    def refresh_devices(self) -> None:
        current = self.device_combo.currentData()
        self.device_combo.clear()
        mode = self.source_combo.currentData()
        self.device_combo.addItem("(default)", None)

        if mode in ("system", "output", "browser"):
            for d in list_devices("loopback"):
                self.device_combo.addItem(d.name, d.index if d.soundcard_id is None else d.index)
            for d in list_devices("output"):
                self.device_combo.addItem(f"[{d.index}] {d.name} (output loopback)", d.index)
        else:
            for d in list_devices("input"):
                if d.is_loopback and d.backend == "soundcard":
                    continue
                label = f"[{d.index}] {d.name}"
                if d.is_loopback:
                    label += " [loopback]"
                self.device_combo.addItem(label, d.index)

        if current is not None:
            idx = self.device_combo.findData(current)
            if idx >= 0:
                self.device_combo.setCurrentIndex(idx)

    def _select_device_from_cfg(self) -> None:
        device_id = self.cfg.get("device_id")
        if device_id is None:
            self.device_combo.setCurrentIndex(0)
            return
        idx = self.device_combo.findData(device_id)
        if idx >= 0:
            self.device_combo.setCurrentIndex(idx)
            return
        for i in range(self.device_combo.count()):
            if str(device_id).lower() in self.device_combo.itemText(i).lower():
                self.device_combo.setCurrentIndex(i)
                break

    def _collect_cfg(self) -> dict[str, Any]:
        mode, source, _label, _hint = self._mode_meta()
        cfg = {
            "receiver_host": self.host_edit.text().strip(),
            "receiver_port": int(self.port_spin.value()),
            "source": source,
            "source_mode": mode,
            "device_id": self.device_combo.currentData(),
            "sample_rate": int(self.rate_spin.value()),
            "channels": int(self.channels_spin.value()),
            "blocksize": int(self.block_spin.value()),
            "bind_local_ip": self.bind_edit.text().strip(),
        }
        validate_config(cfg, "transmitter")
        return cfg

    @Slot()
    def start_stream(self) -> None:
        if self.capture is not None:
            return
        try:
            cfg = self._collect_cfg()
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid settings", str(exc))
            return
        self.cfg = cfg
        try:
            self.capture = build_capture(
                cfg,
                on_status=lambda m: self.bridge.message.emit(m),
                on_error=lambda m: self.bridge.error.emit(m),
            )
            self.capture.start()
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Start failed", str(exc))
            self.capture = None
            return
        self._set_running(True)
        if self.tray:
            self.tray.showMessage(
                "LAN Audio Transmitter",
                f"Streaming to {cfg['receiver_host']}:{cfg['receiver_port']}",
                QSystemTrayIcon.MessageIcon.Information,
                2500,
            )

    @Slot()
    def stop_stream(self) -> None:
        if self.capture is not None:
            self.capture.stop()
            self.capture = None
        self._set_running(False)
        self.status_label.setText("Stopped")
        self._set_link_ui("idle")

    def _set_running(self, running: bool) -> None:
        self.start_btn.setEnabled(not running)
        self.stop_btn.setEnabled(running)
        self.save_btn.setEnabled(not running)
        for w in (
            self.host_edit,
            self.port_spin,
            self.source_combo,
            self.device_combo,
            self.refresh_btn,
            self.rate_spin,
            self.channels_spin,
            self.block_spin,
            self.bind_edit,
        ):
            w.setEnabled(not running)
        if running:
            self.timer.start()
        else:
            self.timer.stop()
            self.stats_label.setText("")

    @Slot()
    def save_config_dialog(self) -> None:
        try:
            cfg = self._collect_cfg()
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid settings", str(exc))
            return
        path = self.config_path
        if path is None:
            chosen, _ = QFileDialog.getSaveFileName(
                self, "Save transmitter config", "transmitter.json", "JSON (*.json)"
            )
            if not chosen:
                return
            path = Path(chosen)
        try:
            save_config(path, cfg, "transmitter")
            self.config_path = path
            self.cfg = cfg
            self.status_label.setText(f"Saved {path}")
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Save failed", str(exc))

    @Slot(str)
    def _on_status(self, msg: str) -> None:
        self.status_label.setText(msg)

    @Slot(str)
    def _on_error(self, msg: str) -> None:
        self.status_label.setText(msg)

    def _set_link_ui(self, state: str) -> None:
        colors = {
            "idle": ("#757575", "Receiver: idle"),
            "connecting": ("#F9A825", "Receiver: connecting…"),
            "connected": ("#2E7D32", "Receiver: connected"),
            "lost": ("#C62828", "Receiver: no response"),
        }
        color, text = colors.get(state, colors["idle"])
        self.link_dot.setStyleSheet(f"color: {color}; font-size: 18px;")
        self.link_label.setText(text)
        if self.tray:
            connected = True if state == "connected" else False if state in ("lost", "connecting") else None
            if state == "idle":
                connected = None
            self.tray.setIcon(make_status_icon(connected if state != "connecting" else False))
            self.tray.setToolTip(f"LAN Audio Transmitter — {text}")

    @Slot()
    def _update_stats(self) -> None:
        if self.capture is None:
            return
        s = self.capture.sender
        self._set_link_ui(s.link_state)
        self.stats_label.setText(
            f"packets={s.packets_sent}  bytes={s.bytes_sent}  seq={s.seq}  link={s.link_state}"
        )

    def _show_from_tray(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    @Slot()
    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self._show_from_tray()

    def _quit_app(self) -> None:
        self._force_quit = True
        self.stop_stream()
        if self.tray:
            self.tray.hide()
        QApplication.instance().quit()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        if self._force_quit or self.tray is None:
            self.stop_stream()
            event.accept()
            return
        event.ignore()
        self.hide()
        if self.tray:
            self.tray.showMessage(
                "LAN Audio Transmitter",
                "Still running in the tray. Right-click the icon to Quit.",
                QSystemTrayIcon.MessageIcon.Information,
                2500,
            )


def run_gui(cfg: dict[str, Any], config_path: Path | None = None) -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setWindowIcon(make_app_icon())
    win = TransmitterWindow(cfg, config_path=config_path)
    win.show()
    return app.exec()

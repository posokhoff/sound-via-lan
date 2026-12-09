"""PySide6 GUI for the LAN audio receiver (window + system tray)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QTimer, Signal, Slot
from PySide6.QtGui import QAction, QCloseEvent
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from shared.audio_devices import list_devices
from shared.config import save_config, validate_config
from shared.tray_icon import make_app_icon, make_status_icon
from receiver.app import ReceiverService


class StatusBridge(QObject):
    message = Signal(str)
    error = Signal(str)


class ReceiverWindow(QMainWindow):
    def __init__(self, cfg: dict[str, Any], config_path: Path | None = None) -> None:
        super().__init__()
        self.setWindowTitle("LAN Audio Receiver")
        self.resize(540, 480)
        self.setWindowIcon(make_app_icon("#00897B"))
        self.cfg = dict(cfg)
        self.config_path = config_path
        self.service: ReceiverService | None = None
        self._force_quit = False
        self.bridge = StatusBridge()
        self.bridge.message.connect(self._on_status)
        self.bridge.error.connect(self._on_error)

        root = QWidget()
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)

        form_box = QGroupBox("Settings")
        form = QFormLayout(form_box)

        self.listen_host = QLineEdit(str(self.cfg.get("listen_host", "0.0.0.0")))
        self.listen_port = QSpinBox()
        self.listen_port.setRange(1, 65535)
        self.listen_port.setValue(int(self.cfg.get("listen_port", 5005)))

        self.tx_host = QLineEdit(str(self.cfg.get("transmitter_host") or ""))
        self.tx_host.setPlaceholderText("empty = accept any")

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

        self.jitter_spin = QSpinBox()
        self.jitter_spin.setRange(0, 1000)
        self.jitter_spin.setValue(int(self.cfg.get("jitter_ms", 100)))
        self.jitter_spin.setToolTip(
            "Pre-buffer before playback. 80–120 ms is a good balance for video/livestreams; "
            "raise to 150–200 ms if you hear dropouts on a busy LAN."
        )

        self.volume_spin = QDoubleSpinBox()
        self.volume_spin.setRange(0.0, 2.0)
        self.volume_spin.setSingleStep(0.05)
        self.volume_spin.setValue(float(self.cfg.get("volume", 1.0)))
        self.volume_spin.valueChanged.connect(self._on_volume_changed)

        form.addRow("Listen IP", self.listen_host)
        form.addRow("Listen port", self.listen_port)
        form.addRow("Transmitter IP", self.tx_host)
        form.addRow("Output device", device_row)
        form.addRow("Sample rate", self.rate_spin)
        form.addRow("Channels", self.channels_spin)
        form.addRow("Jitter buffer (ms)", self.jitter_spin)
        form.addRow("Volume", self.volume_spin)
        layout.addWidget(form_box)

        hint = QLabel(
            "Jitter buffer hides short network/CPU stalls. Default 100 ms stays comfortable for video."
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)

        link_row = QHBoxLayout()
        self.link_dot = QLabel("●")
        self.link_dot.setStyleSheet("color: #757575; font-size: 18px;")
        self.link_label = QLabel("Transmitter: idle")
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
        self.refresh_devices()
        self._select_device_from_cfg()

    def _setup_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = None
            return
        self.tray = QSystemTrayIcon(make_status_icon(None), self)
        self.tray.setToolTip("LAN Audio Receiver")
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

    def refresh_devices(self) -> None:
        current = self.device_combo.currentData()
        self.device_combo.clear()
        self.device_combo.addItem("(default)", None)
        for d in list_devices("output"):
            self.device_combo.addItem(f"[{d.index}] {d.name}", d.index)
        if current is not None:
            idx = self.device_combo.findData(current)
            if idx >= 0:
                self.device_combo.setCurrentIndex(idx)

    def _select_device_from_cfg(self) -> None:
        device_id = self.cfg.get("output_device_id")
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
        cfg = {
            "listen_host": self.listen_host.text().strip() or "0.0.0.0",
            "listen_port": int(self.listen_port.value()),
            "transmitter_host": self.tx_host.text().strip(),
            "output_device_id": self.device_combo.currentData(),
            "sample_rate": int(self.rate_spin.value()),
            "channels": int(self.channels_spin.value()),
            "jitter_ms": int(self.jitter_spin.value()),
            "volume": float(self.volume_spin.value()),
        }
        validate_config(cfg, "receiver")
        return cfg

    @Slot()
    def start_stream(self) -> None:
        if self.service is not None:
            return
        try:
            cfg = self._collect_cfg()
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid settings", str(exc))
            return
        self.cfg = cfg
        try:
            self.service = ReceiverService(
                cfg,
                on_status=lambda m: self.bridge.message.emit(m),
                on_error=lambda m: self.bridge.error.emit(m),
            )
            self.service.start()
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, "Start failed", str(exc))
            self.service = None
            return
        self._set_running(True)
        if self.tray:
            self.tray.showMessage(
                "LAN Audio Receiver",
                f"Listening on {cfg['listen_host']}:{cfg['listen_port']}",
                QSystemTrayIcon.MessageIcon.Information,
                2500,
            )

    @Slot()
    def stop_stream(self) -> None:
        if self.service is not None:
            self.service.stop()
            self.service = None
        self._set_running(False)
        self.status_label.setText("Stopped")
        self._set_link_ui(False)

    def _set_running(self, running: bool) -> None:
        self.start_btn.setEnabled(not running)
        self.stop_btn.setEnabled(running)
        self.save_btn.setEnabled(not running)
        for w in (
            self.listen_host,
            self.listen_port,
            self.tx_host,
            self.device_combo,
            self.refresh_btn,
            self.rate_spin,
            self.channels_spin,
            self.jitter_spin,
        ):
            w.setEnabled(not running)
        if running:
            self.timer.start()
        else:
            self.timer.stop()
            self.stats_label.setText("")
            if self.tray:
                self.tray.setIcon(make_status_icon(None))

    def _set_link_ui(self, active: bool) -> None:
        if active:
            self.link_dot.setStyleSheet("color: #2E7D32; font-size: 18px;")
            self.link_label.setText("Transmitter: receiving")
            if self.tray:
                self.tray.setIcon(make_status_icon(True))
                self.tray.setToolTip("LAN Audio Receiver — receiving")
        else:
            self.link_dot.setStyleSheet("color: #757575; font-size: 18px;")
            self.link_label.setText("Transmitter: idle")
            if self.tray and self.service is not None:
                self.tray.setIcon(make_status_icon(False))
                self.tray.setToolTip("LAN Audio Receiver — waiting")

    @Slot(float)
    def _on_volume_changed(self, value: float) -> None:
        if self.service is not None:
            self.service.apply_volume(value)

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
                self, "Save receiver config", "receiver.json", "JSON (*.json)"
            )
            if not chosen:
                return
            path = Path(chosen)
        try:
            save_config(path, cfg, "receiver")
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

    @Slot()
    def _update_stats(self) -> None:
        if self.service is None:
            return
        lis = self.service.listener
        buf = self.service.player.buffer
        addr = lis.last_addr
        from_s = f"{addr[0]}:{addr[1]}" if addr else "-"
        active = lis.packets_received > 0 or lis.pings_answered > 0
        self._set_link_ui(active)
        self.stats_label.setText(
            f"from={from_s}  pkts={lis.packets_received}  pings={lis.pings_answered}  "
            f"bytes={lis.bytes_received}  depth={buf.depth}  underruns={buf.underruns}  "
            f"late={buf.late_drops}  filtered={lis.packets_dropped_filter}"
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
                "LAN Audio Receiver",
                "Still running in the tray. Right-click the icon to Quit.",
                QSystemTrayIcon.MessageIcon.Information,
                2500,
            )


def run_gui(cfg: dict[str, Any], config_path: Path | None = None) -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setWindowIcon(make_app_icon("#00897B"))
    win = ReceiverWindow(cfg, config_path=config_path)
    win.show()
    return app.exec()

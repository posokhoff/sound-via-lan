"""UDP packet sender for PCM frames, with keepalive / link status."""

from __future__ import annotations

import select
import socket
import threading
import time
from typing import Callable

from shared.protocol import FLAG_PING, FLAG_PONG, pack_packet, unpack_packet


class UdpSender:
    def __init__(
        self,
        host: str,
        port: int,
        bind_local_ip: str = "",
        on_error: Callable[[str], None] | None = None,
        keepalive_interval: float = 1.0,
        link_timeout: float = 3.0,
    ) -> None:
        self.host = host
        self.port = port
        self.bind_local_ip = (bind_local_ip or "").strip()
        self.on_error = on_error
        self.keepalive_interval = keepalive_interval
        self.link_timeout = link_timeout
        self._sock: socket.socket | None = None
        self._seq = 0
        self.bytes_sent = 0
        self.packets_sent = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._keepalive_thread: threading.Thread | None = None
        self._last_pong = 0.0
        self._pong_seen = False
        self.link_state = "idle"  # idle | connecting | connected | lost

    def open(self) -> None:
        self.close()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)
        except OSError:
            pass
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 16)
        except OSError:
            pass
        if self.bind_local_ip:
            sock.bind((self.bind_local_ip, 0))
        sock.setblocking(False)
        self._sock = sock
        self._seq = 0
        self.bytes_sent = 0
        self.packets_sent = 0
        self._last_pong = 0.0
        self._pong_seen = False
        self.link_state = "connecting"
        self._stop.clear()
        self._keepalive_thread = threading.Thread(
            target=self._keepalive_loop, name="udp-keepalive", daemon=True
        )
        self._keepalive_thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._keepalive_thread and self._keepalive_thread.is_alive():
            self._keepalive_thread.join(timeout=1.5)
        self._keepalive_thread = None
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self.link_state = "idle"

    @property
    def seq(self) -> int:
        return self._seq

    @property
    def link_connected(self) -> bool | None:
        if self.link_state == "connected":
            return True
        if self.link_state == "lost":
            return False
        if self.link_state == "connecting":
            return False
        return None

    def send_pcm(self, sample_rate: int, channels: int, pcm: bytes) -> None:
        self._send_packet(sample_rate, channels, pcm, flags=0)

    def _send_packet(self, sample_rate: int, channels: int, pcm: bytes, flags: int) -> None:
        with self._lock:
            sock = self._sock
            if sock is None:
                raise RuntimeError("UDP sender is not open")
            seq = self._seq
            packet = pack_packet(seq, sample_rate, channels, pcm, flags=flags)
            try:
                sock.sendto(packet, (self.host, self.port))
                self._seq = (self._seq + 1) & 0xFFFFFFFF
                self.bytes_sent += len(packet)
                self.packets_sent += 1
            except OSError as exc:
                if self.on_error:
                    self.on_error(f"UDP send error: {exc}")
                else:
                    raise

    def _keepalive_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._send_packet(48000, 2, b"", flags=FLAG_PING)
            except Exception:  # noqa: BLE001
                pass
            self._drain_pong()
            now = time.monotonic()
            if self._pong_seen and (now - self._last_pong) <= self.link_timeout:
                self.link_state = "connected"
            elif self._pong_seen:
                self.link_state = "lost"
            else:
                self.link_state = "connecting"
            self._stop.wait(self.keepalive_interval)

    def _drain_pong(self) -> None:
        sock = self._sock
        if sock is None:
            return
        deadline = time.monotonic() + 0.05
        while time.monotonic() < deadline and not self._stop.is_set():
            try:
                ready, _, _ = select.select([sock], [], [], 0.02)
            except (OSError, ValueError):
                return
            if not ready:
                return
            try:
                data, _addr = sock.recvfrom(2048)
            except (BlockingIOError, OSError):
                return
            parsed = unpack_packet(data)
            if parsed is None:
                continue
            header, _payload = parsed
            if header.flags & FLAG_PONG:
                self._last_pong = time.monotonic()
                self._pong_seen = True

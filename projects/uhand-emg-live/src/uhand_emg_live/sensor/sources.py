"""Where bytes come from. The Link reads any ByteSource the same way; the serial
port, the synthetic demo device and another PC's armband relayed over TCP are implementations."""
from __future__ import annotations

import socket
import time
from typing import Protocol

from .protocol import BAUD


class SourceError(Exception):
    """Opening or reading failed; the message is shown to the user as is."""


class ByteSource(Protocol):
    name: str

    def open(self) -> None: ...

    def read(self) -> bytes:
        """Return what is available (may be b""); block at most a few tens of ms."""
        ...

    def close(self) -> None: ...


class SerialSource:
    def __init__(self, port: str) -> None:
        self.name = port
        self._ser = None

    def open(self) -> None:
        import serial
        try:
            self._ser = serial.Serial(self.name, BAUD, timeout=0.05)
        except (OSError, serial.SerialException) as e:
            text = str(e)
            if "PermissionError" in text or "Access is denied" in text or "거부" in text:
                raise SourceError("다른 프로그램이 포트를 사용 중입니다 (벤더 뷰어, sscom, 다른 EMG Studio 등). "
                                  "그 프로그램을 닫고 다시 연결하세요.") from e
            raise SourceError(text) from e

    def read(self) -> bytes:
        import serial
        try:
            # read what is waiting; a large blocking read returns in ~1 s bursts on Windows
            return self._ser.read(max(1, self._ser.in_waiting))
        except (OSError, serial.SerialException) as e:
            raise SourceError(str(e)) from e

    def close(self) -> None:
        if self._ser is not None:
            self._ser.close()
            self._ser = None


def split_address(text: str) -> tuple[str, int]:
    """'host:port' -> (host, port). ValueError, with a message for the screen, when it is not one."""
    host, _, port = text.strip().rpartition(":")
    if not host or not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError(f"원격 주소는 '주소:포트' 형식이어야 합니다 (예: 127.0.0.1:7700): {text!r}")
    return host, int(port)


class TcpSource:
    """The armband of another PC: tools/emg_relay.py there serves the bytes its USB receiver
    gets, unchanged, and this end reads them from `address` (the relay itself, or this PC's end
    of a tunnel to it). The bytes then pass the same parsers as a local band, and their device
    timestamps put the samples on this PC's clock whatever the network's jitter.

    A wrong address fails at once. A connection lost later is made again by itself: a tunnel may
    drop for a moment, and nobody is at this PC's screen to press the button. Meanwhile read()
    returns nothing, which the health check reports as a lost signal."""

    RETRY_S = 1.0           # between attempts to connect again
    SILENT_S = 3.0          # the band sends 50 frames a second: silence this long is a dead connection

    def __init__(self, address: str) -> None:
        self.host, self.port = split_address(address)
        self.name = f"원격 {self.host}:{self.port}"
        self.reconnects = 0
        self._sock: socket.socket | None = None
        self._retry_at = 0.0
        self._heard = 0.0

    def _connect(self, timeout: float) -> None:
        sock = socket.create_connection((self.host, self.port), timeout=timeout)
        sock.settimeout(0.05)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        self._sock, self._heard = sock, time.monotonic()

    def open(self) -> None:
        try:
            self._connect(3.0)
        except OSError as e:
            raise SourceError(f"원격 암밴드({self.host}:{self.port})에 연결하지 못했습니다. 상대 PC의 중계 프로그램과 "
                              f"터널이 켜져 있는지 확인하세요. ({e})") from e

    def read(self) -> bytes:
        if self._sock is None:
            wait = self._retry_at - time.monotonic()
            if wait > 0:
                time.sleep(min(wait, 0.05))
                return b""
            try:
                self._connect(1.0)
                self.reconnects += 1
            except OSError:
                self._retry_at = time.monotonic() + self.RETRY_S
                return b""
        try:
            data = self._sock.recv(65536)
        except TimeoutError:
            if time.monotonic() - self._heard > self.SILENT_S:
                self._drop()
            return b""
        except OSError:
            data = b""
        if not data:                         # closed by the other end (or by a tunnel with nothing behind it)
            self._drop()
            return b""
        self._heard = time.monotonic()
        return data

    def _drop(self) -> None:
        self.close()
        self._retry_at = time.monotonic() + self.RETRY_S

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None


def find_ch340() -> list[str]:
    """COM ports of the armband's USB dongle (CH340, VID 1A86 / PID 7523)."""
    from serial.tools import list_ports
    return [p.device for p in list_ports.comports() if (p.vid, p.pid) == (0x1A86, 0x7523)]


def list_ports() -> list[tuple[str, str]]:
    from serial.tools import list_ports as lp
    return [(p.device, p.description) for p in lp.comports()]

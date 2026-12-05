"""Where bytes come from. The Link reads any ByteSource the same way; the serial
port, the synthetic demo device and another PC's armband (relayed over TCP, or through a
Cloudflare Tunnel's WebSocket) are implementations."""
from __future__ import annotations

import base64
import hashlib
import os
import socket
import ssl
import struct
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
        raise ValueError("원격 주소는 '주소:포트'(예: 127.0.0.1:7700) 또는 터널 이름(예: emg.example.com)이어야 합니다: "
                         f"{text!r}")
    return host, int(port)


def remote_source(address: str) -> "TcpSource":
    """The source for what was typed as the address of a relayed armband:
      host:port                        the relay's TCP port itself (or a tunnel's end on this PC)
      emg.example.com, wss://host...   a Cloudflare Tunnel hostname that publishes the relay
    ValueError, with a message for the screen, when it is neither."""
    text = address.strip()
    scheme, sep, rest = text.partition("://")
    if sep:
        if scheme.lower() not in TunnelSource.SCHEMES or not rest.strip("/"):
            raise ValueError(f"원격 주소의 형식을 모르겠습니다: {address!r}")
        return TunnelSource(text)
    name = text.rstrip("/")
    if ":" not in name and "." in name and any(c.isalpha() for c in name) and " " not in name:
        return TunnelSource("wss://" + name)         # a host name alone: a tunnel
    return TcpSource(text)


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
        self._ready(sock)

    def _ready(self, sock: socket.socket) -> None:
        sock.settimeout(0.05)
        self._sock, self._heard = sock, time.monotonic()

    def _payload(self, data: bytes) -> bytes:
        """The armband's bytes in what was received."""
        return data

    def open(self) -> None:
        try:
            self._connect(3.0)
        except NotServing:                   # the way is there, the other end is not sending yet: wait for it
            self._retry_at = time.monotonic() + self.RETRY_S
        except OSError as e:
            raise SourceError(f"원격 암밴드({self.name[3:]})에 연결하지 못했습니다. 상대 PC의 중계 프로그램과 "
                              f"터널이 켜져 있는지 확인하세요. ({e})") from e

    def read(self) -> bytes:
        if self._sock is None:
            wait = self._retry_at - time.monotonic()
            if wait > 0:
                time.sleep(min(wait, 0.05))
                return b""
            try:
                self._connect(1.5)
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
        try:
            data = self._payload(data)
        except OSError:                      # the other end said goodbye, or sent what is not the protocol
            self._drop()
            return b""
        if data:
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


class NotServing(OSError):
    """The address answers, but the armband is not being relayed through it right now."""


class TunnelSource(TcpSource):
    """The relayed armband behind a Cloudflare Tunnel hostname, read without any other program on
    this PC. A tunnel that publishes a TCP service carries it as a WebSocket on its https
    hostname, each binary message a piece of the byte stream (what `cloudflared access tcp`
    turns back into a local port); this is that client. ws:// is the same without TLS.

    While the relay is off the tunnel answers 502: that is waited out like a dropped connection,
    so this PC may be started first. A hostname that is no tunnel at all fails at once."""

    SCHEMES = {"wss": (True, 443), "https": (True, 443), "ws": (False, 80), "http": (False, 80)}
    GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
    WAIT_FOR = (502, 503, 504, 521, 522, 523, 530)      # the tunnel or what is behind it is not up (yet)

    def __init__(self, url: str) -> None:
        scheme, _, rest = url.strip().partition("://")
        self.tls, default = self.SCHEMES[scheme.lower()]
        where, _, path = rest.partition("/")
        if ":" in where:
            self.host, self.port = split_address(where)
        else:
            self.host, self.port = where, default
        self.path = "/" + path
        self.name = f"원격 {self.host}" + (f":{self.port}" if self.port != default else "")
        self.reconnects = 0
        self._sock = None
        self._retry_at = self._heard = 0.0
        self._buf = bytearray()

    def _connect(self, timeout: float) -> None:
        sock = socket.create_connection((self.host, self.port), timeout=timeout)
        try:
            if self.tls:
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=self.host)
            key = base64.b64encode(os.urandom(16)).decode()
            sock.sendall((f"GET {self.path} HTTP/1.1\r\nHost: {self.host}\r\nUpgrade: websocket\r\n"
                          f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
                          "User-Agent: uHandEmgLive\r\n\r\n").encode())
            head = bytearray()
            while b"\r\n\r\n" not in head:
                more = sock.recv(4096)
                if not more or len(head) > 16384:
                    raise OSError("터널이 응답하지 않고 연결을 닫았습니다")
                head += more
            head, _, rest = bytes(head).partition(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            status = lines[0].split(" ", 2)
            code = int(status[1]) if len(status) > 1 and status[1].isdigit() else 0
            if code in self.WAIT_FOR:
                raise NotServing(f"HTTP {code}")
            fields = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:])}
            accept = base64.b64encode(hashlib.sha1((key + self.GUID).encode()).digest()).decode()
            if code != 101 or fields.get("sec-websocket-accept") != accept:
                raise OSError(f"이 주소는 암밴드 터널이 아닙니다 (응답: {lines[0][:60]})")
        except BaseException:
            sock.close()
            raise
        self._buf = bytearray(rest)
        self._ready(sock)

    def _payload(self, data: bytes) -> bytes:
        """WebSocket frames -> the bytes of their data messages. Pings are answered here."""
        self._buf += data
        buf, out = self._buf, bytearray()
        while len(buf) >= 2:
            op, n, at = buf[0] & 0x0F, buf[1] & 0x7F, 2
            if n == 126:
                if len(buf) < 4:
                    break
                n, at = struct.unpack(">H", buf[2:4])[0], 4
            elif n == 127:
                if len(buf) < 10:
                    break
                n, at = struct.unpack(">Q", buf[2:10])[0], 10
            mask = None
            if buf[1] & 0x80:                        # a server does not mask, but the frame says how to read it
                if len(buf) < at + 4:
                    break
                mask, at = bytes(buf[at:at + 4]), at + 4
            if len(buf) < at + n:
                break
            body = bytes(buf[at:at + n])
            del buf[:at + n]
            if mask:
                body = bytes(b ^ mask[i % 4] for i, b in enumerate(body))
            if op in (0, 1, 2):                      # data, whole or continued
                out += body
            elif op == 9:                            # ping -> pong
                self._send(0xA, body)
            elif op == 8:                            # close
                raise OSError("closed")
        return bytes(out)

    def _send(self, op: int, body: bytes) -> None:
        body = body[:125]
        mask = os.urandom(4)                         # a client must mask what it sends
        frame = bytes([0x80 | op, 0x80 | len(body)]) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(body))
        self._sock.settimeout(1.0)
        try:
            self._sock.sendall(frame)
        finally:
            self._sock.settimeout(0.05)


def find_ch340() -> list[str]:
    """COM ports of the armband's USB dongle (CH340, VID 1A86 / PID 7523)."""
    from serial.tools import list_ports
    return [p.device for p in list_ports.comports() if (p.vid, p.pid) == (0x1A86, 0x7523)]


def list_ports() -> list[tuple[str, str]]:
    from serial.tools import list_ports as lp
    return [(p.device, p.description) for p in lp.comports()]

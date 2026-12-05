"""Relay an armband to other PCs.

The armband's USB receiver can be read by one program on one PC. This program reads it and
serves the bytes, unchanged, to every TCP client, so uHandEmgLive on another PC (input
"원격 암밴드") gets the band as if it were plugged in there. Run it on the PC with the receiver,
and connect the other PC to its port, directly or through a tunnel (README: 원격 암밴드).

    python emg_relay.py                          # the CH340 receiver, served on 127.0.0.1:7700
    python emg_relay.py --port COM4
    python emg_relay.py --listen 0.0.0.0:7700    # reachable from the network, not only from this PC
    python emg_relay.py --demo                   # no armband: the synthetic signal
    python emg_relay.py --replay <session folder>

For a real armband it needs only Python 3.9+ and pyserial, so this one file can be copied to the
PC with the band. --demo and --replay use the uhand_emg_live package.

It only sends: nothing a client sends is read. There is no password and no encryption, which is
why it serves this PC alone unless --listen says otherwise.
"""
from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import time

BAUD = 115200
HEX_BPS = 4900              # what the band sends in its normal (HEX) mode: 50 frames of 98 bytes a second
DEFAULT_LISTEN = "127.0.0.1:7700"
BACKLOG_BYTES = 16384       # about 3 s; a client further behind than this is given the newest bytes instead
RETRY_S = 2.0


class Relay:
    """A TCP server that hands every published chunk to all connected clients."""

    def __init__(self, host: str, port: int, report=print) -> None:
        self.report = report
        self._server = socket.create_server((host, port))
        self._server.settimeout(0.2)
        self.host, self.port = self._server.getsockname()[:2]
        self._clients: list[list] = []          # [socket, peer text, bytes not sent yet]
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._accept, name="relay-accept", daemon=True)
        self._thread.start()

    @property
    def clients(self) -> int:
        with self._lock:
            return len(self._clients)

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                sock, addr = self._server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            sock.setblocking(False)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)       # a frame leaves as soon as it is read
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, BACKLOG_BYTES)
            peer = f"{addr[0]}:{addr[1]}"
            with self._lock:
                self._clients.append([sock, peer, bytearray()])
            self.report(f"받는 쪽 연결됨: {peer}")

    def publish(self, data: bytes) -> None:
        with self._lock:
            clients = list(self._clients)
        for client in clients:
            sock, peer, pending = client
            if len(pending) + len(data) > BACKLOG_BYTES:
                pending.clear()                 # too far behind: old signal is of no use to a live hand
            pending += data
            try:
                sent = sock.send(pending)
                del pending[:sent]
            except BlockingIOError:
                pass
            except OSError:
                self._drop(client)

    def _drop(self, client: list) -> None:
        with self._lock:
            if client in self._clients:
                self._clients.remove(client)
        try:
            client[0].close()
        except OSError:
            pass
        self.report(f"받는 쪽 연결 끊김: {client[1]}")

    def close(self) -> None:
        self._stop.set()
        self._server.close()
        self._thread.join(timeout=2)
        with self._lock:
            clients, self._clients = self._clients, []
        for sock, _, _ in clients:
            try:
                sock.close()
            except OSError:
                pass


class SerialBand:
    """The armband's USB receiver."""

    def __init__(self, port: str) -> None:
        self.name = f"암밴드 {port}"
        self.port = port
        self._ser = None

    def open(self) -> None:
        import serial
        self._ser = serial.Serial(self.port, BAUD, timeout=0.05)

    def read(self) -> bytes:
        return self._ser.read(max(1, self._ser.in_waiting))

    def close(self) -> None:
        if self._ser is not None:
            try:
                self._ser.close()
            except OSError:
                pass
            self._ser = None


def find_receiver() -> tuple[str | None, str]:
    """-> (the receiver's port, or None with the reason)."""
    from serial.tools import list_ports
    ports = list(list_ports.comports())
    found = [p.device for p in ports if (p.vid, p.pid) == (0x1A86, 0x7523)]       # CH340
    if len(found) == 1:
        return found[0], ""
    listed = ", ".join(f"{p.device} ({p.description})" for p in ports) or "없음"
    if found:
        return None, f"수신기가 여러 개입니다. --port 로 하나를 고르세요: {', '.join(found)}"
    return None, f"암밴드 USB 수신기(CH340)를 찾지 못했습니다. --port 로 지정하세요. 지금 있는 포트: {listed}"


def split_address(text: str) -> tuple[str, int]:
    host, _, port = text.strip().rpartition(":")
    if not host or not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError(f"'주소:포트' 형식이어야 합니다 (예: {DEFAULT_LISTEN}): {text!r}")
    return host, int(port)


def pump(source, relay: Relay, stop: threading.Event, report=print, status=None) -> None:
    """Read `source` and publish what it gives until `stop`. A source that fails is opened again
    every RETRY_S; clients stay connected meanwhile. status(bytes per second, clients), once a second."""
    opened, count, since = False, 0, time.monotonic()
    while not stop.is_set():
        try:
            if not opened:
                source.open()
                opened = True
                report(f"입력 열림: {source.name}")
            data = source.read()
        except Exception as e:                   # noqa: BLE001 - any failure of the port: say so and try again
            report(f"입력 오류 ({source.name}): {e}  → {RETRY_S:g}초 뒤 다시 시도")
            source.close()
            opened = False
            stop.wait(RETRY_S)
            count, since = 0, time.monotonic()
            continue
        if data:
            relay.publish(data)
            count += len(data)
        now = time.monotonic()
        if now - since >= 1.0:
            if status is not None:
                status(count / (now - since), relay.clients)
            count, since = 0, now
    source.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Relay an EMG armband's bytes to uHandEmgLive on other PCs")
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--port", help="the receiver's serial port, e.g. COM4 (default: the CH340 receiver)")
    src.add_argument("--demo", action="store_true", help="synthetic signal instead of an armband")
    src.add_argument("--replay", metavar="FOLDER", help="a recorded session instead of an armband")
    ap.add_argument("--listen", default=DEFAULT_LISTEN, metavar="HOST:PORT",
                    help=f"where to serve (default {DEFAULT_LISTEN}: this PC only, for a tunnel)")
    a = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")

    try:
        host, port = split_address(a.listen)
    except ValueError as e:
        print(f"--listen: {e}", file=sys.stderr)
        return 2
    if a.demo or a.replay:
        src_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
        if os.path.isdir(src_dir):
            sys.path.insert(0, src_dir)
        try:
            if a.demo:
                from uhand_emg_live.sensor.demo import DemoSource
                source = DemoSource("hex")
            else:
                from uhand_emg_live.sensor.replay import ReplaySource
                source = ReplaySource(os.path.abspath(a.replay))
        except ImportError as e:
            print(f"--demo 와 --replay 는 uhand_emg_live 패키지가 있어야 합니다: {e}", file=sys.stderr)
            return 2
    else:
        try:
            import serial  # noqa: F401
        except ImportError:
            print("pyserial 이 필요합니다:  python -m pip install pyserial", file=sys.stderr)
            return 2
        name = a.port
        if name is None:
            name, why = find_receiver()
            if name is None:
                print(why, file=sys.stderr)
                return 2
        source = SerialBand(name)

    try:
        relay = Relay(host, port)
    except OSError as e:
        print(f"{a.listen} 에서 받을 수 없습니다: {e}", file=sys.stderr)
        return 2
    print(f"중계 시작: {relay.host}:{relay.port}   (끝내려면 Ctrl+C)")
    if relay.host in ("127.0.0.1", "::1", "localhost"):
        print("  이 PC 안에서만 접속됩니다. 다른 PC는 이 포트로 이은 터널을 거쳐 받습니다.")
    else:
        print("  주의: 이 네트워크의 누구나 접속해 신호를 받을 수 있습니다 (비밀번호·암호화 없음).")
    print("  받는 PC: uHandEmgLive 의 입력에서 '원격 암밴드'를 고르고 이 주소(터널이면 그쪽 끝)를 넣습니다.")

    live = sys.stdout.isatty()

    def status(bps: float, clients: int) -> None:
        text = f"밴드 {bps:5.0f} B/s (HEX 정상 {HEX_BPS}) · 받는 쪽 {clients}대"
        if bps == 0:
            text += " · 밴드에서 오는 신호가 없습니다"
        if live:
            print("\r" + text + "   ", end="", flush=True)
        else:
            print(text, flush=True)

    def report(text: str) -> None:
        print(("\n" if live else "") + text, flush=True)

    relay.report = report
    stop = threading.Event()
    try:
        pump(source, relay, stop, report, status)
    except KeyboardInterrupt:
        print("\n중계를 끝냅니다.")
    finally:
        stop.set()
        source.close()
        relay.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

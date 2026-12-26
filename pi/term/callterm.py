#!/usr/bin/env python3
"""callterm — веб-терминал для звонка через Pi (микрофон и динамик — браузер на Mac).

Зачем: Bluetooth-микрофон гарнитуры (SCO uplink) давал провалы (mSBC decode failed),
шум в CVSD и в итоге ронял прошивку контроллера Pi. Здесь Pi — HFP-гарнитура только
для ТЕЛЕФОНА (один SCO-линк, mSBC 16 кГц), а микрофон/динамик — браузер (страница
отдаётся этим же сервером, звук идёт по WebSocket: PCM s16le 48 кГц моно, 20 мс кадры).

Маршруты:
  микрофон браузера -> aplay в ALSA Loopback (hw:0,0,5) -> recorderd пишет near
                       с hw:0,1,5 (NEAR_DEV в /etc/pi-headset/recorder.conf)
  микрофон браузера -> pw-cat --playback в bluez_output.<PHONE>.1 (в линию абоненту)
  bluez_input.<PHONE>.0 (голос абонента) -> pw-record -> WebSocket -> браузер
"""
from __future__ import annotations

import asyncio
import json
import queue
import ssl
import subprocess
import threading
import time
from pathlib import Path

from websockets.asyncio.server import serve
from websockets.datastructures import Headers
from websockets.http11 import Response

CONF = Path("/etc/pi-headset/recorder.conf")
HERE = Path(__file__).resolve().parent
PAGE = HERE / "callterm.html"
CERT = Path("/etc/pi-headset/term.crt")
KEY = Path("/etc/pi-headset/term.key")

SR = 48000
CHUNK = 960                     # 20 мс @ 48 кГц
LOOPBACK_DEV = "hw:0,0,5"       # playback-сабдевайс snd-aloop (capture — hw:0,1,5)
PORT = 8443


def conf() -> dict:
    d: dict = {}
    try:
        for ln in CONF.read_text(encoding="utf-8").splitlines():
            ln = ln.strip()
            if ln and not ln.startswith("#") and "=" in ln:
                k, v = ln.split("=", 1)
                d[k.strip()] = v.strip()
    except OSError:
        pass
    return d


class Hub:
    def __init__(self) -> None:
        c = conf()
        mac = c.get("PHONE_MAC", "").replace(":", "_")
        self.src = f"bluez_input.{mac}.0"     # голос абонента (SCO-источник телефона)
        self.sink = f"bluez_output.{mac}.1"   # что играем в телефон (SCO-приёмник)
        self.audio_q: "queue.Queue[bytes]" = queue.Queue(maxsize=60)
        self.ws = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.aplay: subprocess.Popen | None = None
        self.up: subprocess.Popen | None = None
        self.mic_on = False

    @staticmethod
    def _write(proc: subprocess.Popen | None, data: bytes) -> bool:
        if proc is None or proc.poll() is not None:
            return False
        try:
            assert proc.stdin is not None
            proc.stdin.write(data)
            proc.stdin.flush()
            return True
        except (BrokenPipeError, OSError, ValueError):
            return False

    # ---------------- микрофон браузера -> loopback (+ в линию телефона) ----------------
    def feeder(self) -> None:
        zero = bytes(CHUNK * 2)
        up_dead_until = 0.0
        while True:
            try:
                chunk = self.audio_q.get(timeout=0.02)
            except queue.Empty:
                chunk = zero
            if self.aplay is None or self.aplay.poll() is not None:
                self.aplay = subprocess.Popen(
                    ["aplay", "-q", "-D", LOOPBACK_DEV, "-f", "S16_LE", "-c", "1",
                     "-r", str(SR), "-t", "raw", "-"],
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self._write(self.aplay, chunk)
            # живая линия: SCO-узел телефона есть только во время звонка
            if (self.up is None or self.up.poll() is not None) and time.time() >= up_dead_until:
                self.up = subprocess.Popen(
                    ["pw-cat", "--playback", "--target", self.sink, "--rate", str(SR),
                     "--channels", "1", "--format", "s16", "-"],
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                up_dead_until = time.time() + 1.0
            if not self._write(self.up, chunk):
                if self.up is not None:
                    try:
                        self.up.kill()
                    except Exception:
                        pass
                self.up = None
                up_dead_until = time.time() + 1.0

    # ---------------- голос абонента: pw-record -> websocket ----------------
    def far_pump(self) -> None:
        while True:
            p = subprocess.Popen(
                ["pw-record", "--target", self.src, "--rate", str(SR), "--channels", "1",
                 "--format", "s16", "-"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            assert p.stdout is not None
            while True:
                data = p.stdout.read(CHUNK * 2)
                if not data:
                    break
                ws = self.ws
                if ws is not None and self.loop is not None:
                    try:
                        asyncio.run_coroutine_threadsafe(ws.send(data), self.loop)
                    except RuntimeError:
                        pass
            try:
                p.wait(timeout=2)
            except Exception:
                p.kill()
            time.sleep(0.5)


HUB = Hub()


async def handler(ws, path=None):
    hub = HUB
    hub.ws = ws
    try:
        await ws.send(json.dumps({"t": "hello", "src": hub.src, "sink": hub.sink}))
        async for msg in ws:
            if isinstance(msg, (bytes, bytearray)):
                try:
                    hub.audio_q.put_nowait(bytes(msg))
                except queue.Full:
                    try:
                        hub.audio_q.get_nowait()
                        hub.audio_q.put_nowait(bytes(msg))
                    except queue.Empty:
                        pass
    except Exception:
        pass
    finally:
        if hub.ws is ws:
            hub.ws = None


async def process_request(connection, request):
    path = request.path.split("?", 1)[0]
    if path in ("/", "/index.html"):
        body = PAGE.read_bytes()
        hdrs = Headers([("Content-Type", "text/html; charset=utf-8"),
                        ("Content-Length", str(len(body))),
                        ("Cache-Control", "no-store")])
        return Response(200, "OK", hdrs, body)
    if path == "/healthz":
        return Response(200, "OK", Headers([("Content-Type", "text/plain")]), b"ok\n")
    return None


async def main() -> None:
    HUB.loop = asyncio.get_running_loop()
    threading.Thread(target=HUB.feeder, daemon=True).start()
    threading.Thread(target=HUB.far_pump, daemon=True).start()
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(CERT, KEY)
    async with serve(handler, "0.0.0.0", PORT, ssl=ctx, process_request=process_request,
                     max_size=1 << 20):
        print(f"callterm on :{PORT} (wss), phone src={HUB.src} sink={HUB.sink}", flush=True)
        await asyncio.Future()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass

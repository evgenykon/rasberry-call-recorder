#!/usr/bin/env python3
"""recorderd — HTTP-пульт записи телефонного разговора через Pi-гарнитуру.

Пишет одновременно два потока ALSA:
  * FAR  (UAC2-гаджет, capture) — голос собеседника из звонка;
  * NEAR (микрофон гарнитуры)    — ваш голос.
По остановке сводит их в стерео-WAV (L = собеседник, R = вы) через ffmpeg.

Только стандартная библиотека Python 3.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse, unquote

# --------------------------------------------------------------------------- config

DEFAULTS = {
    "PORT": "8081",
    "RECORDS_DIR": os.path.expanduser("~/records"),
    "FAR_DEV": "hw:CARD=UAC2Gadget,DEV=0",
    "FAR_CHANNELS": "2",
    "NEAR_DEV": "default",
    "NEAR_CHANNELS": "1",
    "SAMPLE_RATE": "48000",
    "UDC": "fe980000.usb",
}
CONF_PATH = os.environ.get("RECORDER_CONF", "/etc/pi-headset/recorder.conf")
CFG: dict[str, str] = dict(DEFAULTS)


def load_config(path: str = CONF_PATH) -> None:
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                CFG[k.strip().upper()] = v.strip()
    except FileNotFoundError:
        pass
    for k in ("PORT", "SAMPLE_RATE", "FAR_CHANNELS", "NEAR_CHANNELS"):
        CFG[k] = str(int(CFG[k]))
    CFG["RECORDS_DIR"] = os.path.expanduser(CFG["RECORDS_DIR"])
    os.makedirs(CFG["RECORDS_DIR"], exist_ok=True)


# --------------------------------------------------------------------------- state

SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}\.wav$")
L = threading.Lock()
STATE: dict = {"recording": False, "file": None, "started": None, "tmpdir": None,
               "procs": [], "error": None}


def gadget_attached() -> bool:
    try:
        with open(f"/sys/class/udc/{CFG['UDC']}/state", encoding="utf-8") as fh:
            st = fh.read().strip()
        return st not in ("not attached", "")
    except OSError:
        return False


def wav_duration(path: str) -> float | None:
    try:
        with wave.open(path, "rb") as w:
            return w.getnframes() / float(w.getframerate() or 1)
    except Exception:
        return None


def _arecord(dev: str, channels: int, out: str) -> subprocess.Popen:
    cmd = ["arecord", "-q", "-D", dev, "-f", "S16_LE", "-c", str(channels),
           "-r", CFG["SAMPLE_RATE"], "-t", "wav", out]
    return subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def start_recording(name: str | None = None) -> dict:
    with L:
        if STATE["recording"]:
            return {"ok": False, "error": "already recording"}
        ts = time.strftime("%Y%m%d-%H%M%S")
        if not name:
            name = f"rec-{ts}.wav"
        if not name.endswith(".wav"):
            name += ".wav"
        if not SAFE_NAME.match(name):
            return {"ok": False, "error": "bad name"}
        tmp = os.path.join(CFG["RECORDS_DIR"], f".tmp-{ts}")
        os.makedirs(tmp, exist_ok=True)
        far = os.path.join(tmp, "far.wav")
        near = os.path.join(tmp, "near.wav")
        procs = []
        p_far = _arecord(CFG["FAR_DEV"], int(CFG["FAR_CHANNELS"]), far)
        procs.append(("far", p_far))
        if CFG["NEAR_DEV"]:
            p_near = _arecord(CFG["NEAR_DEV"], int(CFG["NEAR_CHANNELS"]), near)
            procs.append(("near", p_near))
        time.sleep(0.4)
        for tag, p in procs:
            if p.poll() is not None:
                err = p.stderr.read().decode("utf-8", "replace").strip() if p.stderr else ""
                for _, q in procs:
                    q.kill()
                shutil.rmtree(tmp, ignore_errors=True)
                STATE["error"] = f"{tag}: {err or 'arecord exited'}"
                return {"ok": False, "error": STATE["error"]}
        STATE.update(recording=True, file=name, started=time.time(), tmpdir=tmp,
                     procs=procs, error=None)
        return {"ok": True, "file": name}


def _stop_procs(procs) -> None:
    for _, p in procs:
        if p.poll() is None:
            try:
                p.send_signal(signal.SIGINT)  # arecord корректно дописывает WAV-заголовок
            except OSError:
                pass
    deadline = time.time() + 3
    for _, p in procs:
        try:
            p.wait(timeout=max(0.1, deadline - time.time()))
        except subprocess.TimeoutExpired:
            p.kill()


def stop_recording() -> dict:
    with L:
        if not STATE["recording"]:
            return {"ok": False, "error": "not recording"}
        procs = STATE["procs"]
        tmp = STATE["tmpdir"]
        name = STATE["file"]
        _stop_procs(procs)
        STATE.update(recording=False, procs=[])
        out = os.path.join(CFG["RECORDS_DIR"], name)
        far = os.path.join(tmp, "far.wav")
        near = os.path.join(tmp, "near.wav")
        have_far = os.path.getsize(far) > 44 if os.path.exists(far) else False
        have_near = os.path.getsize(near) > 44 if os.path.exists(near) else False
        if have_far and have_near:
            vf = ("[0:a]pan=mono|c0=c0[l];[1:a]pan=mono|c0=c0[r];"
                  "[l][r]amerge=inputs=2[a]")
            cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-y",
                   "-i", far, "-i", near, "-filter_complex", vf, "-map", "[a]",
                   "-ar", CFG["SAMPLE_RATE"], "-c:a", "pcm_s16le", out]
        elif have_far:
            cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", far,
                   "-ac", "2", "-ar", CFG["SAMPLE_RATE"], "-c:a", "pcm_s16le", out]
        else:
            shutil.rmtree(tmp, ignore_errors=True)
            STATE.update(file=None, started=None, tmpdir=None)
            return {"ok": False, "error": "no audio captured"}
        r = subprocess.run(cmd, capture_output=True, text=True)
        shutil.rmtree(tmp, ignore_errors=True)
        STATE.update(file=None, started=None, tmpdir=None)
        if r.returncode != 0:
            return {"ok": False, "error": r.stderr.strip() or "ffmpeg failed"}
        return {"ok": True, "file": name, "duration": wav_duration(out),
                "url": "/recordings/" + name}


def status() -> dict:
    with L:
        return {
            "recording": STATE["recording"],
            "file": STATE["file"],
            "duration": round(time.time() - STATE["started"], 1) if STATE["started"] else None,
            "started": STATE["started"],
            "gadget_attached": gadget_attached(),
            "sources": {"far": CFG["FAR_DEV"], "near": CFG["NEAR_DEV"]},
            "records_dir": CFG["RECORDS_DIR"],
            "error": STATE["error"],
        }


def list_recordings() -> list[dict]:
    out = []
    for fn in sorted(os.listdir(CFG["RECORDS_DIR"]), reverse=True):
        if not fn.endswith(".wav"):
            continue
        p = os.path.join(CFG["RECORDS_DIR"], fn)
        if not os.path.isfile(p):
            continue
        st = os.stat(p)
        out.append({"name": fn, "size": st.st_size, "mtime": int(st.st_mtime),
                    "duration": wav_duration(p), "url": "/recordings/" + fn})
    return out


# --------------------------------------------------------------------------- ui

PAGE = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Pi Headset Recorder</title><style>
:root{color-scheme:dark}body{font:16px/1.4 system-ui,sans-serif;margin:0;padding:16px;
background:#111;color:#eee;max-width:560px;margin:auto}h1{font-size:20px;margin:4px 0 12px}
.row{display:flex;gap:8px;margin:8px 0}.btn{flex:1;padding:16px;border:0;border-radius:10px;
font-size:17px;font-weight:600;cursor:pointer;background:#2a2a2a;color:#eee}
.rec{background:#c62828}.stop{background:#37474f}.on{background:#c62828;animation:p 1s infinite}
@keyframes p{50%{opacity:.6}}#st{margin:10px 0;color:#9e9e9e;font-size:14px}
input{flex:1;padding:12px;border-radius:10px;border:1px solid #333;background:#1b1b1b;color:#eee;font-size:16px}
li{display:flex;justify-content:space-between;padding:10px 0;border-bottom:1px solid #222;align-items:center}
a{color:#8ab4f8;text-decoration:none}.muted{color:#777;font-size:13px}</style></head>
<body><h1>Pi Headset Recorder</h1><div id="st">…</div>
<div class="row"><input id="num" type="tel" placeholder="номер для звонка" inputmode="tel">
<button class="btn" onclick="dial()">Позвонить</button></div>
<div class="row"><button id="rec" class="btn rec" onclick="toggle()">● Запись</button>
<button class="btn" onclick="load()">Обновить</button></div>
<ul id="list"></ul><script>
let rec=false,started=null,tick=null;
async function api(u,m){const r=await fetch(u,{method:m||'GET'});return r.json()}
function fmt(t){if(!t)return '';t=Math.round(t);return (t/60|0)+':'+String(t%60).padStart(2,'0')}
async function refresh(){try{const s=await api('/status');rec=s.recording;started=s.started;
document.getElementById('st').textContent=(rec?'● ЗАПИСЬ '+(s.duration?fmt(s.duration):''):'не пишет')+
' · телефон '+(s.gadget_attached?'подключён':'не подключён')+(s.error?' · ошибка: '+s.error:'');
const b=document.getElementById('rec');b.textContent=rec?'■ Стоп':'● Запись';b.className='btn '+(rec?'on':'rec');
if(rec&&!tick)tick=setInterval(refresh,1000);if(!rec&&tick){clearInterval(tick);tick=null}
}catch(e){document.getElementById('st').textContent='нет связи с Pi: '+e}}
async function toggle(){const r=rec?await api('/record/stop','POST'):await api('/record/start','POST');
if(!r.ok&&r.error)alert(r.error);await refresh();if(!rec)load()}
function dial(){const n=document.getElementById('num').value.trim();if(n)location.href='tel:'+n}
async function load(){const l=await (await fetch('/recordings')).json();
document.getElementById('list').innerHTML=l.map(x=>'<li><span>'+x.name+'<br><span class="muted">'+
fmt(x.duration)+' · '+(x.size/1048576).toFixed(1)+' МБ</span></span><span><a href="'+x.url+'">▶</a> '+
'<a href="'+x.url+'" download>⭳</a></span></li>').join('')||'<li class="muted">записей нет</li>'}
refresh();load();setInterval(refresh,2000);</script></body></html>
"""


# --------------------------------------------------------------------------- http

class Handler(BaseHTTPRequestHandler):
    server_version = "recorderd/1.0"

    def log_message(self, format, *args):  # noqa: A002 - имя из базового класса
        print("%s %s" % (self.address_string(), format % args), flush=True)

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def _file(self, name: str) -> None:
        if not SAFE_NAME.match(name):
            return self._json({"ok": False, "error": "bad name"}, 400)
        path = os.path.join(CFG["RECORDS_DIR"], name)
        if not os.path.isfile(path):
            return self._json({"ok": False, "error": "not found"}, 404)
        size = os.path.getsize(path)
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        code = 200
        if rng and rng.startswith("bytes="):
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
                code = 206
        length = max(0, end - start + 1)
        self.send_response(code)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(path, "rb") as fh:
            fh.seek(start)
            left = length
            while left > 0:
                chunk = fh.read(min(65536, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def do_GET(self):  # noqa: N802
        u = urlparse(self.path)
        p = u.path
        if p == "/":
            return self._send(200, PAGE.encode(), "text/html; charset=utf-8")
        if p == "/status":
            return self._json(status())
        if p == "/recordings":
            return self._json(list_recordings())
        if p.startswith("/recordings/"):
            return self._file(unquote(p[len("/recordings/"):]))
        return self._json({"ok": False, "error": "not found"}, 404)

    do_HEAD = do_GET

    def do_POST(self):  # noqa: N802
        u = urlparse(self.path)
        if u.path == "/record/start":
            name = parse_qs(u.query).get("name", [None])[0]
            r = start_recording(name)
            return self._json(r, 200 if r["ok"] else 409)
        if u.path == "/record/stop":
            r = stop_recording()
            return self._json(r, 200 if r["ok"] else 409)
        return self._json({"ok": False, "error": "not found"}, 404)

    def do_DELETE(self):  # noqa: N802
        u = urlparse(self.path)
        if u.path.startswith("/recordings/"):
            name = unquote(u.path[len("/recordings/"):])
            if not SAFE_NAME.match(name):
                return self._json({"ok": False, "error": "bad name"}, 400)
            path = os.path.join(CFG["RECORDS_DIR"], name)
            if not os.path.isfile(path):
                return self._json({"ok": False, "error": "not found"}, 404)
            if STATE["recording"] and STATE["file"] == name:
                return self._json({"ok": False, "error": "recording in progress"}, 409)
            os.remove(path)
            return self._json({"ok": True})
        return self._json({"ok": False, "error": "not found"}, 404)


def main() -> None:
    load_config()
    srv = ThreadingHTTPServer(("0.0.0.0", int(CFG["PORT"])), Handler)
    srv.daemon_threads = True
    print(f"recorderd listening on :{CFG['PORT']} records={CFG['RECORDS_DIR']}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if STATE["recording"]:
            stop_recording()


if __name__ == "__main__":
    main()

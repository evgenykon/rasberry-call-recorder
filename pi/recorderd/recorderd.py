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
import shutil
import struct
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
    "APK_PATH": os.path.expanduser("~/apk-staging/app-debug.apk"),   # раздаётся страницей как /apk
    # Bluetooth-режим: FAR_DEV=pw:<MAC телефона>, NEAR_DEV=pw:<MAC наушников>
    "PW_WAIT": "8",          # сколько ждать появления SCO-узла звонка, с
    "PW_LATENCY": "20ms",
    # усиление каналов при сведении (микрофон наушников обычно тихий)
    # после перехода на CVSD (8 кГц) уровни микрофона/линии упали на ~20 дБ;
    # near дополнительно нормализуется dynaudnorm после усиления
    "FAR_GAIN": "4",
    "NEAR_GAIN": "1",
    # длинные записи: сегмент (сек), авто-перезапуск захвата при обрыве SCO, выравнивание дрейфа
    "SEGMENT_SECONDS": "600",
    "DRIFT_FIX": "1",
    "DRIFT_MIN_SECONDS": "120",   # короче — разница длительностей это просто разный старт захвата
    # Bluetooth (управление со стороны приложения)
    "PHONE_MAC": "",
    "HEADSET_MAC": "",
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
               "procs": {}, "recs": {"far": [], "near": []}, "seg": 0, "seg_started": 0.0,
               "drift": None, "error": None,
               "base": None, "part": 0, "number": None}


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


def _pw_dump() -> list:
    try:
        raw = subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=5).stdout
        return json.loads(raw) if raw.strip() else []
    except Exception:
        return []


def _resolve_pw_source(mac: str, timeout: float) -> str | None:
    """SCO-source (api.bluez5.sco.source) для Bluetooth-адреса; ждёт появления узла."""
    deadline = time.time() + timeout
    while True:
        for o in _pw_dump():
            if o.get("type") != "PipeWire:Interface:Node":
                continue
            props = (o.get("info") or {}).get("props") or {}
            if (props.get("api.bluez5.address") or "").upper() == mac.upper() \
                    and props.get("factory.name") == "api.bluez5.sco.source":
                return props.get("node.name")
        if time.time() >= deadline:
            return None
        time.sleep(0.5)


def _capture(dev: str, channels: int, out: str, wait: float | None = None) -> subprocess.Popen:
    """Захват из ALSA-устройства или из PipeWire-узла: dev = ALSA-имя | pw:<MAC>."""
    if dev.startswith("pw:"):
        node = _resolve_pw_source(dev[3:], float(CFG["PW_WAIT"]) if wait is None else wait)
        if not node:
            raise RuntimeError(
                f"PipeWire-источник для {dev[3:]} не найден — нет активного звонка?")
        cmd = ["pw-record", "--target", node, "--rate", CFG["SAMPLE_RATE"],
               "--channels", str(channels), "--format", "s16",
               "--latency", CFG["PW_LATENCY"], out]
    else:
        cmd = ["arecord", "-q", "-D", dev, "-f", "S16_LE", "-c", str(channels),
               "-r", CFG["SAMPLE_RATE"], "-t", "wav", out]
    # stderr НЕ в PIPE: его никто не читает, и при большом объёме логов pw-record
    # блокируется на записи в переполненный канал (захват «замирает» молча)
    return subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _channels(kind: str) -> int:
    return int(CFG["FAR_CHANNELS"] if kind == "far" else CFG["NEAR_CHANNELS"])


def _spec(kind: str) -> str:
    return CFG["FAR_DEV"] if kind == "far" else CFG["NEAR_DEV"]


def _spawn(kind: str, wait: float | None = None) -> bool:
    """(Пере)запуск захвата канала в новый файл текущего сегмента."""
    spec = _spec(kind)
    if not spec or not STATE["tmpdir"]:
        return False
    path = os.path.join(STATE["tmpdir"],
                        f"s{STATE['seg']:03d}-{kind}-{len(STATE['recs'][kind]):02d}.wav")
    try:
        proc = _capture(spec, _channels(kind), path, wait)
    except RuntimeError as e:
        STATE["error"] = str(e)
        return False
    STATE["procs"][kind] = proc
    STATE["recs"][kind].append(path)
    STATE.setdefault("progress", {})[kind] = [0, time.time()]
    return True


def _stop_channel(kind: str) -> None:
    """SIGINT -> процесс корректно дописывает WAV-заголовок; ждём завершения."""
    proc = STATE["procs"].get(kind)
    if proc is not None and proc.poll() is None:
        try:
            proc.send_signal(signal.SIGINT)
        except OSError:
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
    STATE["procs"][kind] = None


def _watchdog() -> None:
    """Следит за захватом: ротация сегмента по SEGMENT_SECONDS и перезапуск
    канала, если его процесс умер (например, при обрыве/пересоздании SCO-узла)."""
    while True:
        time.sleep(1.0)
        with L:
            if not STATE["recording"]:
                return
            try:
                seg_len = float(CFG["SEGMENT_SECONDS"])
                if seg_len > 0 and time.time() - STATE["seg_started"] >= seg_len:
                    for kind in ("far", "near"):
                        if STATE["procs"].get(kind) is not None:
                            _stop_channel(kind)
                            _spawn(kind, wait=0)
                    STATE["seg"] += 1
                    STATE["seg_started"] = time.time()
                    print(f"watchdog: new segment #{STATE['seg']}", flush=True)
                    continue
                for kind in ("far", "near"):
                    if not _spec(kind):
                        continue
                    proc = STATE["procs"].get(kind)
                    if proc is not None and proc.poll() is None:
                        # жив, но файл не растёт >5 с — завис (например, на переполненном
                        # stderr или заклинившем потоке) -> перезапускаем канал
                        try:
                            last = STATE["recs"][kind][-1]
                            size = os.path.getsize(last)
                        except Exception:  # noqa: BLE001
                            size = 0
                        prog = STATE.setdefault("progress", {}).setdefault(kind, [0, time.time()])
                        if size == prog[0]:
                            if time.time() - prog[1] > 5.0:
                                print(f"watchdog: {kind} capture stalled ({size} B), restarting", flush=True)
                                STATE["error"] = f"{kind} capture stalled, restarting"
                                _stop_channel(kind)
                                _spawn(kind, wait=0)
                                continue
                        else:
                            prog[0], prog[1] = size, time.time()
                        continue
                    if proc is not None:
                        STATE["procs"][kind] = None
                        STATE["error"] = f"{kind} capture stopped, restarting"
                        print(f"watchdog: {kind} capture died, restarting", flush=True)
                    if _spawn(kind, wait=0):
                        STATE["error"] = None
            except Exception as e:  # noqa: BLE001 — сторож не должен падать
                print("watchdog error:", e, flush=True)


def _clean_number(number: str | None) -> str:
    """Номер абонента для имени файла: только цифры (и ведущая 7/8/...), не длиннее 20 знаков."""
    return re.sub(r"\D", "", number or "")[:20]


def start_recording(name: str | None = None, number: str | None = None,
                    base: str | None = None, part: int = 0) -> dict:
    """start: без name — имя генерируется: rec-<дата-время>[-<номер>][-pN].wav.
    base/part/number используются при разделении, чтобы продолжение шло под тем же
    именем с номером части: rec-...-p1.wav, rec-...-p2.wav ..."""
    with L:
        if STATE["recording"]:
            return {"ok": False, "error": "already recording"}
        ts = time.strftime("%Y%m%d-%H%M%S")
        num = _clean_number(number)
        if not name:
            if not base:
                base = f"rec-{ts}" + (f"-{num}" if num else "")
            part = int(part or 0)
            name = base + (f"-p{part}" if part else "") + ".wav"
        else:
            if not name.endswith(".wav"):
                name += ".wav"
            base = name[:-4]
            part = 0
            num = num or ""
        if not name.endswith(".wav"):
            name += ".wav"
        if not SAFE_NAME.match(name):
            return {"ok": False, "error": "bad name"}
        if not CFG["FAR_DEV"]:
            return {"ok": False, "error": "FAR_DEV не задан в /etc/pi-headset/recorder.conf"}
        tmp = os.path.join(CFG["RECORDS_DIR"], f".tmp-{ts}")
        os.makedirs(tmp, exist_ok=True)
        STATE.update(recording=True, file=name, started=time.time(), tmpdir=tmp,
                     procs={"far": None, "near": None}, recs={"far": [], "near": []},
                     seg=0, seg_started=time.time(), drift=None, error=None,
                     base=base, part=part, number=num or None)
        if not _spawn("far", wait=float(CFG["PW_WAIT"])):
            err = STATE["error"] or "far capture failed"
            STATE.update(recording=False, tmpdir=None, procs={"far": None, "near": None})
            shutil.rmtree(tmp, ignore_errors=True)
            return {"ok": False, "error": err}
        if CFG["NEAR_DEV"]:
            _spawn("near", wait=float(CFG["PW_WAIT"]))   # не вышло — сторож подхватит
        time.sleep(0.4)
        p_far = STATE["procs"].get("far")
        if p_far is not None and p_far.poll() is not None:
            err = ""
            for kind in ("far", "near"):
                _stop_channel(kind)
            shutil.rmtree(tmp, ignore_errors=True)
            STATE.update(recording=False, tmpdir=None, procs={"far": None, "near": None})
            STATE["error"] = "far: " + (err or "capture exited")
            return {"ok": False, "error": STATE["error"]}
        threading.Thread(target=_watchdog, daemon=True).start()
        return {"ok": True, "file": name}


def _concat_wavs(files: list[str], out: str) -> bool:
    """Склеивает WAV-сегменты одного канала в один файл (через stdlib wave)."""
    files = [f for f in files if os.path.exists(f) and os.path.getsize(f) > 44]
    if not files:
        return False
    if len(files) == 1:
        try:
            shutil.copyfile(files[0], out)
            return True
        except OSError:
            return False
    try:
        params = None
        with wave.open(out, "wb") as wout:
            for f in files:
                try:
                    with wave.open(f, "rb") as w:
                        cur = (w.getnchannels(), w.getsampwidth(), w.getframerate())
                        if params is None:
                            params = cur
                            wout.setnchannels(cur[0])
                            wout.setsampwidth(cur[1])
                            wout.setframerate(cur[2])
                        elif cur != params:
                            print(f"concat: skip {f} (format {cur} != {params})", flush=True)
                            continue
                        while True:
                            chunk = w.readframes(65536)
                            if not chunk:
                                break
                            wout.writeframes(chunk)
                except Exception as e:  # noqa: BLE001 — битый сегмент пропускаем
                    print("concat error:", f, e, flush=True)
        return os.path.getsize(out) > 44
    except Exception as e:  # noqa: BLE001
        print("concat failed:", e, flush=True)
        return False


def stop_recording() -> dict:
    with L:
        if not STATE["recording"]:
            return {"ok": False, "error": "not recording"}
        tmp = STATE["tmpdir"]
        name = STATE["file"]
        STATE["recording"] = False           # сторож выйдет на следующем тике
        for kind in ("far", "near"):
            _stop_channel(kind)
        out = os.path.join(CFG["RECORDS_DIR"], name)
        far = os.path.join(tmp, "far.wav")
        near = os.path.join(tmp, "near.wav")
        have_far = _concat_wavs(list(STATE["recs"]["far"]), far)
        have_near = _concat_wavs(list(STATE["recs"]["near"]), near)
        far_gain = float(CFG["FAR_GAIN"]) * float(SETTINGS.get("far_rec", 1.0))
        near_gain = float(CFG["NEAR_GAIN"]) * float(SETTINGS.get("near_rec", 1.0))
        parts_near: list[str] = []
        parts_far: list[str] = []
        if SETTINGS.get("f_highpass", True):
            parts_far.append("highpass=f=90")
            parts_near.append("highpass=f=90")
        # шумодав — ПОСЛЕ усиления: на сыром CVSD-сигнале (~ -44 дБ) afftdn с nf=-40
        # принимает речь за шум и вырезает её в тишину
        noise_part = "afftdn=nr=12:nf=-40," if SETTINGS.get("f_noise", True) else ""
        # выравнивание громкости — ПОСЛЕ усиления (иначе dynaudnorm нормализует, а
        # следующий за ним множитель загоняет сигнал в клип -> треск)
        dyn_part = "dynaudnorm=f=250:g=5," if SETTINGS.get("f_level", True) else ""
        far_chain = ",".join(parts_far) if parts_far else "anull"
        near_chain = ",".join(parts_near) if parts_near else "anull"
        lim = "alimiter=limit=0.97:attack=5:release=50:level=disabled"
        drift = None
        if have_far and have_near and CFG["DRIFT_FIX"] not in ("0", "false", "off"):
            df, dn = wav_duration(far) or 0, wav_duration(near) or 0
            drift_min = float(CFG.get("DRIFT_MIN_SECONDS", "120"))
            if df > 0 and dn > 0 and max(df, dn) >= drift_min and abs(df - dn) > 0.05:
                if df > dn:
                    far_chain = f"atempo={df / dn:.6f}," + far_chain
                    drift = round(df - dn, 3)
                else:
                    near_chain = f"atempo={dn / df:.6f}," + near_chain
                    drift = round(dn - df, 3)
                print(f"drift fix: far={df:.3f}s near={dn:.3f}s diff={drift}s", flush=True)
        if have_far and have_near:
            vf = (f"[0:a]pan=mono|c0=c0,{far_chain},volume={far_gain:.2f},{lim}[l];"
                  f"[1:a]pan=mono|c0=c0,{near_chain},volume={near_gain:.2f},{noise_part}{dyn_part}{lim}[r];"
                  "[l][r]amerge=inputs=2[a]")
            cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-y",
                   "-i", far, "-i", near, "-filter_complex", vf, "-map", "[a]",
                   "-ar", CFG["SAMPLE_RATE"], "-c:a", "pcm_s16le", out]
        elif have_far:
            cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", far,
                   "-af", f"volume={far_gain:.2f},{lim}",
                   "-ac", "2", "-ar", CFG["SAMPLE_RATE"], "-c:a", "pcm_s16le", out]
        else:
            shutil.rmtree(tmp, ignore_errors=True)
            STATE.update(file=None, started=None, tmpdir=None, procs={"far": None, "near": None},
                         recs={"far": [], "near": []})
            return {"ok": False, "error": "no audio captured"}
        r = subprocess.run(cmd, capture_output=True, text=True)
        shutil.rmtree(tmp, ignore_errors=True)
        STATE.update(file=None, started=None, tmpdir=None, procs={"far": None, "near": None},
                     recs={"far": [], "near": []}, drift=drift)
        if r.returncode != 0:
            return {"ok": False, "error": r.stderr.strip() or "ffmpeg failed"}
        return {"ok": True, "file": name, "duration": wav_duration(out),
                "drift": drift, "url": "/recordings/" + name}


def levels() -> dict:
    """Пиковые уровни каналов (0..1) для индикаторов в приложении.
    Считаются по хвосту текущих сегментов записи — никакого трафика через Bluetooth."""
    out: dict = {"far": 0.0, "near": 0.0, "recording": bool(STATE["recording"])}
    if not STATE["recording"]:
        return out
    with L:
        recs = STATE["recs"]
        gains = {"far": float(CFG["FAR_GAIN"]) * float(SETTINGS.get("far_rec", 1.0)),
                 "near": float(CFG["NEAR_GAIN"]) * float(SETTINGS.get("near_rec", 1.0))}
        for kind in ("far", "near"):
            files = recs.get(kind) or []
            if not files:
                continue
            path = files[-1]
            try:
                sz = os.path.getsize(path)
                if sz <= 44:
                    continue
                n = min(sz - 44, 19200)          # ~0.2 c при 48 кГц mono s16
                with open(path, "rb") as fh:
                    fh.seek(sz - n)
                    data = fh.read(n)
                cnt = len(data) // 2
                if cnt <= 0:
                    continue
                samples = struct.unpack("<%dh" % cnt, data[:cnt * 2])
                peak = max(abs(v) for v in samples) / 32768.0
                out[kind] = round(min(1.0, peak * gains[kind]), 3)
            except Exception:  # noqa: BLE001 — файл может исчезнуть в момент чтения
                pass
    return out


def split_recording() -> dict:
    """Принудительное разделение: текущий файл сохраняется, запись продолжается в новый.

    Имя сессии: rec-<дата-время>[-<номер>]; части: -p1, -p2, ... (без разделения — без -pN)."""
    with L:
        if not STATE["recording"]:
            return {"ok": False, "error": "not recording"}
        base, part, number = STATE.get("base"), int(STATE.get("part") or 0), STATE.get("number")
    r = stop_recording()
    if not r.get("ok"):
        return {"ok": False, "error": r.get("error", "finalize failed")}
    saved = r.get("file") or ""
    new_part = 0
    if base:
        rec_dir = CFG["RECORDS_DIR"]
        if part == 0:
            p1 = f"{base}-p1.wav"
            try:
                if saved and saved != p1:
                    os.replace(os.path.join(rec_dir, saved), os.path.join(rec_dir, p1))
                    saved = p1
            except OSError as e:
                print("split rename failed:", e, flush=True)
            new_part = 2
        else:
            new_part = part + 1
    s = start_recording(None, number=number, base=base, part=new_part)
    return {"ok": bool(s.get("ok")), "saved": saved, "new": s.get("file"),
            "duration": r.get("duration"), "error": s.get("error")}


def disk_info() -> dict:
    """Свободное место под записи и оценка, сколько часов стерео-WAV ещё влезет."""
    try:
        du = shutil.disk_usage(CFG["RECORDS_DIR"])
    except OSError as e:
        return {"error": str(e)}
    bps = int(CFG["SAMPLE_RATE"]) * 2 * 2  # 2 канала, 16 бит
    return {"free": du.free, "total": du.total, "used": du.used,
            "bytes_per_hour": bps * 3600,
            "hours": round(du.free / float(bps * 3600), 1)}


def status() -> dict:
    with L:
        return {
            "recording": STATE["recording"],
            "file": STATE["file"],
            "part": STATE.get("part") or 0,
            "number": STATE.get("number"),
            "duration": round(time.time() - STATE["started"], 1) if STATE["started"] else None,
            "started": STATE["started"],
            "gadget_attached": gadget_attached(),
            "sources": {"far": CFG["FAR_DEV"], "near": CFG["NEAR_DEV"]},
            "records_dir": CFG["RECORDS_DIR"],
            "disk": disk_info(),
            "segment": STATE["seg"],
            "drift": STATE["drift"],
            "error": STATE["error"],
        }


def logs_tail(lines: int = 150) -> str:
    """Последние строки журнала сервисов Pi для страницы/приложения."""
    try:
        r = subprocess.run(
            ["journalctl", "-n", str(lines), "--no-pager", "-o", "short-iso",
             "-u", "recorderd", "-u", "bt-bridge", "-u", "bt-agent", "-u", "bluetooth"],
            capture_output=True, text=True, timeout=8)
        return r.stdout or r.stderr or ""
    except Exception as e:  # noqa: BLE001
        return "log error: " + str(e)


SETTINGS_PATH = os.path.expanduser("~/.pi-headset/settings.json")
SETTINGS: dict = {"far": 1.0, "near": 1.0, "far_rec": 1.0, "near_rec": 1.0,
                  "f_highpass": True, "f_noise": True, "f_level": True}


def load_settings() -> None:
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as fh:
            d = json.load(fh)
        if isinstance(d, dict):
            SETTINGS.update({k: d[k] for k in SETTINGS if k in d})
    except Exception:  # noqa: BLE001 — файла ещё нет
        pass


def save_settings() -> None:
    try:
        os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
        with open(SETTINGS_PATH, "w", encoding="utf-8") as fh:
            json.dump(SETTINGS, fh)
    except Exception as e:  # noqa: BLE001
        print("settings save error:", e, flush=True)


def _audio_node(kind: str) -> dict | None:
    """PipeWire-узел для регулировки: far -> наушники (sco.sink наушников),
    near -> усиление в звонок (sco.sink телефона). Возвращает {"id", "name"}."""
    mac = (CFG["HEADSET_MAC"] if kind == "far" else CFG["PHONE_MAC"]).upper()
    for o in _pw_dump():
        if o.get("type") != "PipeWire:Interface:Node":
            continue
        pr = (o.get("info") or {}).get("props") or {}
        if (pr.get("api.bluez5.address") or "").upper() == mac \
                and pr.get("factory.name") == "api.bluez5.sco.sink":
            return {"id": o.get("id"), "name": pr.get("node.name")}
    return None


def set_volume(kind: str, value: float) -> dict:
    """kind: far|near — живая громкость (наушники|в звонок), far_rec|near_rec — усиление канала в записи."""
    value = max(0.0, min(2.0, float(value)))
    SETTINGS[kind] = value
    save_settings()
    if kind in ("far_rec", "near_rec"):
        return {"ok": True, "side": kind, "value": value, "applied": True, "node": None, "error": None}
    node = _audio_node(kind)
    applied = False
    err = None
    if node and node.get("id") is not None:
        try:
            r = subprocess.run(["wpctl", "set-volume", str(node["id"]), f"{value:.2f}"],
                               capture_output=True, text=True, timeout=5)
            applied = r.returncode == 0
            err = None if applied else (r.stderr.strip() or "wpctl failed")
        except Exception as e:  # noqa: BLE001
            err = str(e)
    return {"ok": True, "side": kind, "value": value, "applied": applied,
            "node": node.get("name") if node else None, "error": err}


def audio_status() -> dict:
    f, n = _audio_node("far"), _audio_node("near")
    return {"far": SETTINGS["far"], "near": SETTINGS["near"],
            "far_rec": SETTINGS.get("far_rec", 1.0), "near_rec": SETTINGS.get("near_rec", 1.0),
            "filters": {"highpass": bool(SETTINGS.get("f_highpass", True)),
                        "noise": bool(SETTINGS.get("f_noise", True)),
                        "level": bool(SETTINGS.get("f_level", True))},
            "nodes": {"far": f["name"] if f else None, "near": n["name"] if n else None}}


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


# --------------------------------------------------------------------------- bluetooth

BT: dict = {"scanning": False, "found": [], "error": None}


def _bt(*args: str, timeout: float = 10) -> subprocess.CompletedProcess:
    return subprocess.run(["bluetoothctl", *args], capture_output=True, text=True,
                          timeout=timeout)


def bt_devices() -> list[dict]:
    """Сопряжённые/известные устройства с их состоянием; role = phone|headset|''."""
    out: list[dict] = []
    try:
        for line in _bt("devices").stdout.splitlines():
            parts = line.split(" ", 2)
            if len(parts) < 3 or parts[0] != "Device":
                continue
            mac, name = parts[1], parts[2]
            info = _bt("info", mac).stdout
            extra = ""
            for ln in info.splitlines():
                ln = ln.strip()
                if ln.startswith("Icon:"):
                    extra = ln.split(":", 1)[1].strip()
            role = ""
            if mac.upper() == CFG["PHONE_MAC"].upper():
                role = "phone"
            elif mac.upper() == CFG["HEADSET_MAC"].upper():
                role = "headset"
            out.append({"mac": mac, "name": name, "role": role, "icon": extra,
                        "paired": "Paired: yes" in info,
                        "connected": "Connected: yes" in info,
                        "trusted": "Trusted: yes" in info})
    except Exception as e:  # noqa: BLE001
        BT["error"] = str(e)
    return out


def bt_powered() -> bool:
    try:
        return "Powered: yes" in _bt("show", timeout=5).stdout
    except Exception:  # noqa: BLE001
        return False


def bt_power(on: bool) -> dict:
    try:
        r = _bt("power", "on" if on else "off", timeout=10)
        out = (r.stdout + r.stderr).strip()
        time.sleep(0.5)
        pwr = bt_powered()
        return {"ok": pwr == bool(on), "powered": pwr, "output": out}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}


def bt_status() -> dict:
    devs = bt_devices()
    cur = {d["mac"]: d for d in devs}
    phone = next((d for d in devs if d["mac"].upper() == CFG["PHONE_MAC"].upper()), None)
    headset = next((d for d in devs if d["mac"].upper() == CFG["HEADSET_MAC"].upper()), None)
    return {
        "powered": bt_powered(),
        "phone": {"mac": CFG["PHONE_MAC"],
                  "name": phone["name"] if phone else "",
                  "connected": bool(phone and phone["connected"]),
                  "paired": bool(phone and phone["paired"])},
        "headset": {"mac": CFG["HEADSET_MAC"],
                    "name": headset["name"] if headset else "",
                    "connected": bool(headset and headset["connected"]),
                    "paired": bool(headset and headset["paired"])},
        "devices": devs,
        "scanning": BT["scanning"],
        # найденные при скане записи могли устареть — подменяем актуальным состоянием
        "found": [cur.get(f.get("mac"), f) for f in BT["found"]],
        "error": BT["error"],
    }


def bt_scan_start(seconds: int = 10) -> dict:
    if BT["scanning"]:
        return {"ok": True, "scanning": True}
    BT.update(scanning=True, found=[], error=None)

    def job() -> None:
        try:
            _bt("--timeout", str(seconds), "scan", "on", timeout=seconds + 10)
            BT["found"] = bt_devices()
        except Exception as e:  # noqa: BLE001
            BT["error"] = str(e)
        finally:
            BT["scanning"] = False

    threading.Thread(target=job, daemon=True).start()
    return {"ok": True, "scanning": True}


def bt_connect(mac: str) -> dict:
    """pair (если ещё не сопряжено) → trust → connect."""
    if not re.match(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$", mac):
        return {"ok": False, "error": "bad mac"}
    log: list[str] = []
    try:
        info = _bt("info", mac).stdout
        if "Paired: yes" not in info:
            r = _bt("pair", mac, timeout=25)
            log.append(r.stdout.strip() + " " + r.stderr.strip())
        _bt("trust", mac)
        r = _bt("connect", mac, timeout=25)
        log.append(r.stdout.strip() + " " + r.stderr.strip())
        time.sleep(1.5)
        ok = "Connected: yes" in _bt("info", mac).stdout
        return {"ok": ok, "output": " ".join(x for x in log if x).strip(),
                "error": None if ok else (" ".join(log).strip() or "connect failed")}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}


def bt_disconnect(mac: str) -> dict:
    if not re.match(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$", mac):
        return {"ok": False, "error": "bad mac"}
    try:
        r = _bt("disconnect", mac, timeout=15)
        return {"ok": "Connected: no" in _bt("info", mac).stdout,
                "output": (r.stdout + r.stderr).strip()}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}


def bt_forget(mac: str) -> dict:
    if not re.match(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$", mac):
        return {"ok": False, "error": "bad mac"}
    try:
        _bt("remove", mac, timeout=15)
        return {"ok": True}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}


# --------------------------------------------------------------------------- ui

PAGE = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Pi Headset</title><style>
*{box-sizing:border-box}body{font:15px/1.45 system-ui,sans-serif;margin:0;padding:16px;
background:#0e0e10;color:#eaeaea;max-width:560px;margin:auto}
h1{font-size:18px;letter-spacing:.14em;margin:2px 0 10px;text-transform:uppercase}
h2{font-size:12px;letter-spacing:.12em;color:#8b8b90;margin:16px 2px 6px;text-transform:uppercase}
.card{background:#17171a;border:1px solid #2a2a30;border-radius:16px;padding:14px;margin:8px 0}
#state{font-size:19px;font-weight:700;color:#b6ff1a;text-align:center}
#state.rec{color:#ff5252}
.sub{color:#8b8b90;font-size:12px}
.row{display:flex;gap:8px;margin-top:8px}
.btn{flex:1;padding:13px;border:1px solid #2e2e34;border-radius:22px;font-size:14px;font-weight:600;
cursor:pointer;background:#1f1f23;color:#b6ff1a}
.btn.red{color:#ff5252}.btn.dim{color:#8b8b90}
input{flex:1;min-width:0;padding:13px;border-radius:12px;border:1px solid #2a2a30;background:#17171a;
color:#eaeaea;font-size:15px}
.item{display:flex;justify-content:space-between;align-items:center;gap:8px;padding:10px 2px;
border-bottom:1px solid #1f1f23}.item:last-child{border-bottom:0}
.chip{padding:8px 14px;border-radius:18px;border:1px solid #2e2e34;background:#1f1f23;
color:#b6ff1a;font-size:13px;cursor:pointer;white-space:nowrap}
.chip.off{color:#8b8b90}.chip.red{color:#ff5252}
a{color:#b6ff1a;text-decoration:none}.dot{display:inline-block;width:8px;height:8px;border-radius:50%;
background:#3a3a40;margin-right:6px}.dot.on{background:#b6ff1a}.dot.rec{background:#ff5252}
</style></head><body>
<h1>Pi Headset</h1>
<div class="card"><div id="state">…</div><div id="st" class="sub" style="text-align:center;margin-top:6px"></div>
<div class="row"><button class="btn" onclick="toggle()" id="rec">● Запись</button>
<button class="btn" onclick="splitRec()" title="сохранить текущий файл и продолжить в новый">✂</button>
<button class="btn dim" onclick="load()">↻</button></div></div>

<h2>Bluetooth</h2>
<div class="card"><div id="bt" class="sub">…</div>
<div class="row"><button class="btn" id="power" onclick="powerToggle()">…</button>
<button class="btn" onclick="scan()">🔍 Поиск</button></div>
<div id="devs"></div></div>

<h2 style="display:flex;justify-content:space-between;align-items:center">Записи
<span class="chip" onclick="load()" style="letter-spacing:0;font-weight:600">↻ обновить</span></h2>
<div class="card"><ul id="list" style="list-style:none;margin:0;padding:0"></ul></div>

<h2>Логи Pi</h2>
<div class="card"><div class="row" style="margin-top:0"><button class="btn" onclick="showLogs()">📜 Показать логи</button></div>
<pre id="logs" style="display:none;white-space:pre-wrap;font-size:11px;color:#a8a8ae;max-height:320px;overflow:auto;margin:10px 0 0"></pre></div>

<h2>Приложение</h2>
<div class="card"><div class="row" style="margin-top:0"><a class="btn" style="text-align:center;text-decoration:none" href="/apk">⬇ Скачать Pi Headset (APK)</a></div>
<div class="sub" style="margin-top:8px">последняя версия для телефона; после скачивания разреши установку из браузера</div></div>

<h2>Позвонить</h2>
<div class="card"><div class="row" style="margin-top:0"><input id="num" type="tel"
placeholder="номер" inputmode="tel"><button class="btn" onclick="dial()">Набрать</button></div></div>

<script>
let rec=false, powered=false, scanning=false;
async function api(u,m){const r=await fetch(u,{method:m||'GET'});return r.json()}
function fmt(t){if(!t)return '';t=Math.round(t);return (t/60|0)+':'+String(t%60).padStart(2,'0')}
async function refresh(){
 try{
  const s=await api('/status');
  rec=s.recording;
  const el=document.getElementById('state');
  el.textContent=rec?('● ЗАПИСЬ '+(s.duration?fmt(s.duration):'')):'ОЖИДАНИЕ ЗВОНКА';
  el.className=rec?'rec':'';
  document.getElementById('st').textContent=(s.error?'ошибка: '+s.error:'');
  const b=document.getElementById('rec');b.textContent=rec?'■ Стоп':'● Запись';b.className='btn'+(rec?' red':'');
  if(!rec&&document.activeElement!==document.getElementById('num')) load();
 }catch(e){document.getElementById('state').textContent='НЕТ СВЯЗИ С Pi';document.getElementById('state').className='rec'}
 btRefresh();
}
async function btRefresh(){
 try{
  const b=await api('/bt/status');
  powered=b.powered; scanning=b.scanning;
  document.getElementById('bt').innerHTML='<span class="dot'+(powered?' on':'')+'"></span> адаптер '+(powered?'включён':'ВЫКЛЮЧЕН')+
   ' · тел: '+(b.phone.connected?'подключён':(b.phone.paired?'отключён':'нет'))+
   ' · науш: '+(b.headset.connected?'подключены':(b.headset.paired?'отключены':'нет'))+(scanning?' · идёт поиск…':'');
  document.getElementById('power').textContent=powered?'Выключить BT':'Включить BT';
  document.getElementById('power').className='btn'+(powered?' red':'');
  const seen={}; let h='';
  for (const arr of [b.devices||[], b.found||[]]) for (const d of arr) {
    if (seen[d.mac]) continue; seen[d.mac]=1;
    const tag=d.role==='phone'?'телефон':(d.role==='headset'?'наушники':'');
    h+='<div class="item"><span>'+d.name+(tag?' <span class="sub">['+tag+']</span>':'')+'</span>'+
       '<button class="chip'+(d.connected?' red':'')+'" onclick="devAction(\\''+d.mac+'\\','+(d.connected?1:0)+')">'+
       (d.connected?'отключить':(d.paired?'подключить':'подключить (новое)'))+'</button></div>';
  }
  document.getElementById('devs').innerHTML=h||'<div class="sub" style="padding-top:8px">устройств нет — нажми «Поиск»</div>';
 }catch(e){document.getElementById('bt').textContent='нет связи с Pi'}
}
async function toggle(){const r=rec?await api('/record/stop','POST'):await api('/record/start','POST');
 if(!r.ok&&r.error)alert(r.error); await refresh()}
async function splitRec(){if(!rec){alert('запись не идёт');return}
 if(!confirm('Разделить запись? Текущий файл сохранится, запись продолжится в новый.'))return;
 const r=await api('/record/split','POST'); if(!r.ok&&r.error)alert(r.error); refresh(); load()}
async function powerToggle(){ if(powered && !confirm('Выключить Bluetooth-адаптер? Звонки через Pi работать не будут.')) return;
 const r=await api('/bt/power?on='+(powered?0:1),'POST'); if(r.error) alert(r.error); btRefresh()}
async function scan(){await api('/bt/scan','POST'); btRefresh()}
async function devAction(mac,conn){const r=await api('/bt/'+(conn?'disconnect':'connect')+'?mac='+encodeURIComponent(mac),'POST');
 if(!r.ok&&r.error) alert(r.error||r.output||'не удалось'); btRefresh()}
function dial(){const n=document.getElementById('num').value.trim();if(n)location.href='tel:'+n}
async function load(){try{const l=await (await fetch('/recordings')).json();
 document.getElementById('list').innerHTML=l.map(x=>'<li class="item"><span>'+x.name+
 '<br><span class="sub">'+fmt(x.duration)+' · '+(x.size/1048576).toFixed(1)+' МБ</span></span>'+
 '<span><a href="'+x.url+'">▶</a> &nbsp; <a href="'+x.url+'" download>⭳</a> &nbsp; '+
 '<a href="#" onclick="del(\\''+x.name+'\\');return false" style="color:#8b8b90">🗑</a></span></li>').join('')||
 '<li class="sub">записей нет</li>'}catch(e){}}
async function showLogs(){const el=document.getElementById('logs');
 if(el.style.display==='block'){el.style.display='none';return}
 const t=await (await fetch('/log?lines=200')).text(); el.style.display='block'; el.textContent=t}
async function del(n){if(!confirm('Удалить '+n+'?'))return; await fetch('/recordings/'+encodeURIComponent(n),{method:'DELETE'}); load()}
refresh(); load(); setInterval(refresh,2000);
</script></body></html>"""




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
        if p == "/bt/status":
            return self._json(bt_status())
        if p == "/audio":
            return self._json(audio_status())
        if p == "/levels":
            return self._json(levels())
        if p == "/log":
            try:
                n = int(parse_qs(u.query).get("lines", ["150"])[0])
            except ValueError:
                n = 150
            return self._send(200, logs_tail(max(10, min(n, 2000))).encode("utf-8", "replace"),
                              "text/plain; charset=utf-8")
        if p == "/apk":
            path = CFG["APK_PATH"]
            if not os.path.isfile(path):
                return self._json({"ok": False, "error": "apk not found on Pi"}, 404)
            size = os.path.getsize(path)
            with open(path, "rb") as fh:
                data = fh.read()
            return self._send(200, data, "application/vnd.android.package-archive", {
                "Content-Disposition": 'attachment; filename="pi-headset.apk"'})
        if p == "/recordings":
            return self._json(list_recordings())
        if p.startswith("/recordings/"):
            return self._file(unquote(p[len("/recordings/"):]))
        return self._json({"ok": False, "error": "not found"}, 404)

    do_HEAD = do_GET

    def do_POST(self):  # noqa: N802
        u = urlparse(self.path)
        if u.path == "/record/start":
            qs = parse_qs(u.query)
            r = start_recording(qs.get("name", [None])[0], number=qs.get("number", [None])[0])
            return self._json(r, 200 if r["ok"] else 409)
        if u.path == "/record/stop":
            r = stop_recording()
            return self._json(r, 200 if r["ok"] else 409)
        if u.path == "/record/split":
            r = split_recording()
            return self._json(r, 200 if r["ok"] else 409)
        q = parse_qs(u.query)
        if u.path == "/audio/set":
            side = q.get("side", [""])[0]
            if side not in ("far", "near", "far_rec", "near_rec"):
                return self._json({"ok": False, "error": "side must be far|near|far_rec|near_rec"}, 400)
            try:
                val = float(q.get("value", ["1.0"])[0])
            except ValueError:
                return self._json({"ok": False, "error": "bad value"}, 400)
            return self._json(set_volume(side, val))
        if u.path == "/audio/filter":
            name = q.get("name", [""])[0]
            key = {"highpass": "f_highpass", "noise": "f_noise", "level": "f_level"}.get(name)
            if not key:
                return self._json({"ok": False, "error": "name must be highpass|noise|level"}, 400)
            on = q.get("on", ["1"])[0] not in ("0", "false", "off")
            SETTINGS[key] = bool(on)
            save_settings()
            return self._json({"ok": True, "filters": audio_status()["filters"]})
        mac = q.get("mac", [""])[0]
        if u.path == "/bt/power":
            on = q.get("on", ["1"])[0] not in ("0", "false", "off")
            r = bt_power(on)
            return self._json(r, 200 if r.get("ok") else 502)
        if u.path == "/bt/scan":
            return self._json(bt_scan_start())
        if u.path == "/bt/connect":
            r = bt_connect(mac)
            return self._json(r, 200 if r["ok"] else 502)
        if u.path == "/bt/disconnect":
            r = bt_disconnect(mac)
            return self._json(r, 200 if r["ok"] else 502)
        if u.path == "/bt/forget":
            r = bt_forget(mac)
            return self._json(r, 200 if r["ok"] else 502)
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
    load_settings()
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

#!/usr/bin/env python3
"""bt-bridge — мост между двумя Bluetooth HFP-соединениями на Pi.

    телефон (AG)  ──SCO──► Pit (HF)  ──► bluez_input.<phone>  ──► bluez_output.<headset> (наушники)
    наушники (HF) ──SCO──► Pi (AG)   ──► bluez_input.<headset> ──► bluez_output.<phone>  (в звонок)

Пока идёт звонок, PipeWire создаёт SCO-узлы для телефонной линии
(factory api.bluez5.sco.source / api.bluez5.sco.sink, адрес — MAC телефона).
Скрипт раз в секунду смотрит pw-dump и, как только узлы появились, соединяет их
с SCO-узлами наушников через pw-link.  Только stdlib + pw-dump/pw-link.
"""
from __future__ import annotations

import json
import os
import subprocess
import time

CONF = os.environ.get("RECORDER_CONF", "/etc/pi-headset/recorder.conf")
_vol_applied = None


def conf() -> dict[str, str]:
    out = {"PHONE_MAC": "", "HEADSET_MAC": "", "BRIDGE_POLL": "1"}
    try:
        with open(CONF, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                if k.strip().upper() in out:
                    out[k.strip().upper()] = v.strip().upper() if "MAC" in k else v.strip()
    except FileNotFoundError:
        pass
    return out


def sco_nodes() -> dict[str, dict[str, str]]:
    """{mac: {'src': node.name, 'sink': node.name}} по данным pw-dump."""
    res: dict[str, dict[str, str]] = {}
    try:
        raw = subprocess.run(["pw-dump"], capture_output=True, text=True, timeout=5).stdout
        dump = json.loads(raw) if raw.strip() else []
    except Exception:
        return res
    for o in dump:
        if o.get("type") != "PipeWire:Interface:Node":
            continue
        p = (o.get("info") or {}).get("props") or {}
        mac = p.get("api.bluez5.address")
        fac = p.get("factory.name")
        name = p.get("node.name")
        if not mac or not name:
            continue
        d = res.setdefault(mac.upper(), {})
        nid = str(o.get("id") or "")
        if fac == "api.bluez5.sco.source":
            d["src"] = name
            d["src_id"] = nid
        elif fac == "api.bluez5.sco.sink":
            d["sink"] = name
            d["sink_id"] = nid
    return res


def ports(node: str, direction: str) -> list[str]:
    """Список порт-имён узла: direction = 'out' (источник) | 'in' (приёмник)."""
    flag = "-o" if direction == "out" else "-i"
    try:
        raw = subprocess.run(["pw-link", flag], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return []
    out = []
    for line in raw.splitlines():
        line = line.strip()
        if line.startswith(node + ":"):
            out.append(line)
    return out


def connected_links() -> set[tuple[str, str]]:
    try:
        raw = subprocess.run(["pw-link", "-l"], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return set()
    links: set[tuple[str, str]] = set()
    cur = None
    for line in raw.splitlines():
        s = line.strip()
        if s.startswith("|->"):
            if cur:
                links.add((cur, s.split()[-1]))
        elif s and not s.startswith("|<-") and ":" in s:
            cur = s
    return links


def link(src_node: str, dst_node: str, existing: set[tuple[str, str]]) -> None:
    for op in ports(src_node, "out"):
        for ip in ports(dst_node, "in"):
            if (op, ip) in existing:
                continue
            r = subprocess.run(["pw-link", op, ip], capture_output=True, text=True, timeout=5)
            print(f"link {op} -> {ip}: {'ok' if r.returncode == 0 else r.stderr.strip()}", flush=True)


SETTINGS_PATH = os.path.expanduser("~/.pi-headset/settings.json")


def apply_volumes(phone: str, headset: str) -> None:
    """Применить сохранённые в приложении громкости к SCO-узлам (far=наушники, near=усиление в звонок)."""
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as fh:
            st = json.load(fh)
    except Exception:  # noqa: BLE001
        return
    # wpctl по числовому id узла: по имени pactl/wpctl не видит SCO-узел телефона
    targets = [("far", headset, st.get("far", 1.0)), ("near", phone, st.get("near", 1.0))]
    for kind, nid, val in targets:
        if not nid:
            print(f"volume {kind}: node id не найден", flush=True)
            continue
        try:
            r = subprocess.run(["wpctl", "set-volume", str(nid), f"{float(val):.2f}"],
                               capture_output=True, text=True, timeout=5)
            msg = (r.stderr or r.stdout).strip()
            print(f"volume {kind} id={nid} -> {val}: {'ok' if r.returncode == 0 else msg}", flush=True)
        except Exception as e:  # noqa: BLE001
            print("volume error:", e, flush=True)


def main() -> None:
    global _vol_applied
    c = conf()
    phone, headset = c["PHONE_MAC"], c["HEADSET_MAC"]
    poll = float(c["BRIDGE_POLL"] or 1)
    print(f"bt-bridge: phone={phone or '?'} headset={headset or '?'}", flush=True)
    if not phone or not headset:
        print("bt-bridge: PHONE_MAC / HEADSET_MAC не заданы в конфиге — выхожу", flush=True)
        return
    while True:
        try:
            nodes = sco_nodes()
            p, h = nodes.get(phone, {}), nodes.get(headset, {})
            if p.get("src") and h.get("sink"):
                ex = connected_links()
                link(p["src"], h["sink"], ex)   # голос собеседника -> наушники
                link(h["src"], p["sink"], ex)   # микрофон наушников -> в звонок
                key = (p.get("sink_id"), h.get("sink_id"))
                if key != _vol_applied:
                    apply_volumes(p.get("sink_id", ""), h.get("sink_id", ""))
                    _vol_applied = key
            else:
                _vol_applied = None
        except Exception as e:  # noqa: BLE001 — мост не должен падать
            print("bt-bridge error:", e, flush=True)
        time.sleep(poll)


if __name__ == "__main__":
    main()

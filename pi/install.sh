#!/usr/bin/env bash
# Установка Pi-части raspberry-call-recorder. Запускать от root: sudo ./pi/install.sh
set -euo pipefail

[ "$(id -u)" = 0 ] || { echo "run as root: sudo $0" >&2; exit 1; }
HERE=$(cd "$(dirname "$0")" && pwd)
TARGET_USER=${SUDO_USER:-$(id -un)}
TARGET_HOME=$(getent passwd "$TARGET_USER" | cut -d: -f6)
BOOTCFG=/boot/firmware/config.txt

echo "== user: $TARGET_USER ($TARGET_HOME)"

echo "== packages"
NEED=()
command -v arecord >/dev/null || NEED+=(alsa-utils)
command -v ffmpeg  >/dev/null || NEED+=(ffmpeg)
command -v python3 >/dev/null || NEED+=(python3)
command -v rfkill  >/dev/null || NEED+=(rfkill)
command -v adb     >/dev/null || NEED+=(android-tools-adb)
# Bluetooth-режим: PipeWire + WirePlumber + bluez5 SPA-плагин + bt-agent (агент BlueZ)
command -v pw-record >/dev/null || NEED+=(pipewire pipewire-bin pipewire-pulse pulseaudio-utils)
command -v wireplumber >/dev/null || NEED+=(wireplumber)
[ -d /usr/lib/aarch64-linux-gnu/spa-0.2/bluez5 ] || NEED+=(libspa-0.2-bluetooth)
command -v bt-agent >/dev/null || NEED+=(bluez-tools)
if [ ${#NEED[@]} -gt 0 ]; then
  apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${NEED[@]}"
fi

echo "== USB gadget"
install -m 755 "$HERE/gadget/usb-headset-gadget.sh" /usr/local/bin/usb-headset-gadget.sh
install -m 644 "$HERE/systemd/usb-headset-gadget.service" /etc/systemd/system/usb-headset-gadget.service

echo "== recorderd"
mkdir -p /opt/pi-headset
install -m 755 "$HERE/recorderd/recorderd.py" /opt/pi-headset/recorderd.py
mkdir -p /etc/pi-headset
if [ ! -f /etc/pi-headset/recorder.conf ]; then
  sed "s|@USER@|$TARGET_USER|g" "$HERE/recorder.conf.example" > /etc/pi-headset/recorder.conf
  chmod 644 /etc/pi-headset/recorder.conf
  echo "   wrote /etc/pi-headset/recorder.conf"
fi
TARGET_UID=$(id -u "$TARGET_USER")
sed -e "s|@USER@|$TARGET_USER|g" -e "s|@UID@|$TARGET_UID|g" "$HERE/systemd/recorderd.service.in" > /etc/systemd/system/recorderd.service
chmod 644 /etc/systemd/system/recorderd.service
mkdir -p "$TARGET_HOME/records"
chown "$TARGET_USER:$TARGET_USER" "$TARGET_HOME/records"

echo "== bt bridge + agent"
install -m 755 "$HERE/bridge/bt-bridge.py" /opt/pi-headset/bt-bridge.py
sed -e "s|@USER@|$TARGET_USER|g" -e "s|@UID@|$TARGET_UID|g" "$HERE/systemd/bt-bridge.service.in" > /etc/systemd/system/bt-bridge.service
install -m 644 "$HERE/systemd/bt-agent.service" /etc/systemd/system/bt-agent.service
# WirePlumber: монитор BlueZ должен работать на headless Pi (seat никогда не "active")
WPDIR="$TARGET_HOME/.config/wireplumber/wireplumber.conf.d"
install -d -o "$TARGET_USER" -g "$TARGET_USER" "$WPDIR"
install -o "$TARGET_USER" -g "$TARGET_USER" -m 644 "$HERE/wireplumber/51-bt-hf.conf" "$WPDIR/51-bt-hf.conf"
# linger: PipeWire/WirePlumber должны жить без открытой сессии
# PipeWire clock под BT SCO: граф 16 кГц и квант 10 мс — иначе 16k<->48k ресемплинг
# с квантом 21 мс роняет пакеты SCO и в микрофоне (uplink) появляются провалы тишины.
UDIR="$TARGET_HOME/.config/systemd/user"
install -d -o "$TARGET_USER" -g "$TARGET_USER" "$UDIR"
install -o "$TARGET_USER" -g "$TARGET_USER" -m 644 "$HERE/systemd/pipewire-sco-tune.service" "$UDIR/pipewire-sco-tune.service"
sudo -u "$TARGET_USER" XDG_RUNTIME_DIR="/run/user/$(id -u "$TARGET_USER")" systemctl --user daemon-reload 2>/dev/null || true
sudo -u "$TARGET_USER" XDG_RUNTIME_DIR="/run/user/$(id -u "$TARGET_USER")" systemctl --user enable pipewire-sco-tune.service 2>/dev/null || true
loginctl enable-linger "$TARGET_USER" || true
sudo -u "$TARGET_USER" XDG_RUNTIME_DIR="/run/user/$(id -u "$TARGET_USER")" \
  systemctl --user enable --now pipewire pipewire-pulse wireplumber 2>/dev/null || true

echo "== веб-терминал callterm (микрофон/динамик в браузере, wss://<pi>:8443)"
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-websockets
install -m 755 "$HERE/term/callterm.py" /opt/pi-headset/callterm.py
install -m 644 "$HERE/term/callterm.html" /opt/pi-headset/callterm.html
if [ ! -f /etc/pi-headset/term.crt ]; then
  IP=$(hostname -I | awk '{print $1}')
  openssl req -x509 -newkey rsa:2048 -nodes -keyout /etc/pi-headset/term.key \
    -out /etc/pi-headset/term.crt -days 3650 -subj "/CN=pi-headset" \
    -addext "subjectAltName=IP:$IP,DNS:localhost" >/dev/null 2>&1
  chmod 600 /etc/pi-headset/term.key
  chown "$TARGET_USER:$TARGET_USER" /etc/pi-headset/term.key /etc/pi-headset/term.crt
fi
sed -e "s|@USER@|$TARGET_USER|g" -e "s|@UID@|$TARGET_UID|g" "$HERE/systemd/callterm.service.in" > /etc/systemd/system/callterm.service
chmod 644 /etc/systemd/system/callterm.service
systemctl enable callterm.service
systemctl restart callterm.service

echo "== boot config (dwc2 OTG peripheral)"
if ! grep -q "^dtoverlay=dwc2,dr_mode=peripheral" "$BOOTCFG"; then
  cp "$BOOTCFG" "$BOOTCFG.bak.$(date +%s)"
  printf '\n# USB gadget (OTG peripheral on USB-C) for UAC2 headset\ndtoverlay=dwc2,dr_mode=peripheral\n' >> "$BOOTCFG"
  echo "   added dtoverlay=dwc2,dr_mode=peripheral (backup made) — REBOOT REQUIRED"
  REBOOT=1
else
  echo "   already present"
  REBOOT=0
fi

echo "== services"
systemctl daemon-reload
systemctl enable usb-headset-gadget.service recorderd.service bt-bridge.service bt-agent.service
if [ "$REBOOT" = 0 ]; then
  systemctl restart usb-headset-gadget.service
fi
systemctl restart bt-agent.service bt-bridge.service recorderd.service

echo
echo "== done"
echo "   gadget:  $(systemctl is-active usb-headset-gadget.service || true)  (UDC: $(ls /sys/class/udc 2>/dev/null | tr '\n' ' '))"
echo "   recorderd: $(systemctl is-active recorderd.service || true)  port $(grep -E '^PORT=' /etc/pi-headset/recorder.conf | cut -d= -f2)"
echo "   bt-agent:  $(systemctl is-active bt-agent.service || true)"
echo "   bt-bridge: $(systemctl is-active bt-bridge.service || true)"
grep -q '^PHONE_MAC=.' /etc/pi-headset/recorder.conf && grep -q '^HEADSET_MAC=.' /etc/pi-headset/recorder.conf || \
  echo "   >>> впишите PHONE_MAC / HEADSET_MAC и FAR_DEV=pw:<MAC> / NEAR_DEV=pw:<MAC> в /etc/pi-headset/recorder.conf"
[ "$REBOOT" = 1 ] && echo "   >>> reboot the Pi to activate the USB-C OTG peripheral mode"

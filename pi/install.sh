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
sed "s|@USER@|$TARGET_USER|g" "$HERE/systemd/recorderd.service.in" > /etc/systemd/system/recorderd.service
chmod 644 /etc/systemd/system/recorderd.service
mkdir -p "$TARGET_HOME/records"
chown "$TARGET_USER:$TARGET_USER" "$TARGET_HOME/records"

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
systemctl enable usb-headset-gadget.service recorderd.service
if [ "$REBOOT" = 0 ]; then
  systemctl restart usb-headset-gadget.service
fi
systemctl restart recorderd.service

echo
echo "== done"
echo "   gadget:  $(systemctl is-active usb-headset-gadget.service || true)  (UDC: $(ls /sys/class/udc 2>/dev/null | tr '\n' ' '))"
echo "   recorderd: $(systemctl is-active recorderd.service || true)  port $(grep -E '^PORT=' /etc/pi-headset/recorder.conf | cut -d= -f2)"
[ "$REBOOT" = 1 ] && echo "   >>> reboot the Pi to activate the USB-C OTG peripheral mode"

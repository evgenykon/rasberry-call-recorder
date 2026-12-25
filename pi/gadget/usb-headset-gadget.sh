#!/bin/bash
# Pi 4B as a USB Audio Class 2 headset (UAC2 gadget) on the USB-C OTG port.
# Result on the phone: a normal "USB headset" with microphone + speakers.
set -euo pipefail

GADGET=/sys/kernel/config/usb_gadget/pi_headset
NAME=uac2.usb0
UDC=/sys/class/udc/fe980000.usb

stop_gadget() {
  if [ -e "$GADGET/UDC" ]; then
    echo "" > "$GADGET/UDC" 2>/dev/null || true
  fi
  if [ -d "$GADGET" ]; then
    find "$GADGET/configs" -maxdepth 2 -type l -delete 2>/dev/null || true
    rmdir "$GADGET"/configs/*/strings/* "$GADGET"/configs/* 2>/dev/null || true
    rmdir "$GADGET"/functions/* "$GADGET"/strings/* "$GADGET" 2>/dev/null || true
  fi
}

start_gadget() {
  modprobe libcomposite
  mountpoint -q /sys/kernel/config || mount -t configfs none /sys/kernel/config
  stop_gadget
  cd /sys/kernel/config/usb_gadget
  mkdir -p "$GADGET"
  cd "$GADGET"
  echo 0x1d6b > idVendor            # Linux Foundation
  echo 0x0104 > idProduct           # Multifunction Composite Gadget
  echo 0x0100 > bcdDevice
  echo 0x0200 > bcdUSB
  echo 0xef > bDeviceClass
  echo 0x02 > bDeviceSubClass
  echo 0x01 > bDeviceProtocol

  mkdir -p strings/0x409
  echo "EvgenyKon" > strings/0x409/manufacturer
  echo "Pi4 Call Recorder Headset" > strings/0x409/product
  echo "piheadset0001" > strings/0x409/serialnumber

  mkdir -p configs/c.1/strings/0x409
  echo "UAC2 Headset" > configs/c.1/strings/0x409/configuration
  echo 250 > configs/c.1/MaxPower

  mkdir -p "functions/$NAME"
  # p_* = what the phone plays  -> arrives into our ALSA capture (far-end voice)
  # c_* = what we send to phone -> our ALSA playback (microphone / uplink)
  echo 0x3   > "functions/$NAME/p_chmask"
  echo 48000 > "functions/$NAME/p_srate"
  echo 2     > "functions/$NAME/p_ssize"   # 16-bit
  echo 0x3   > "functions/$NAME/c_chmask"
  echo 48000 > "functions/$NAME/c_srate"
  echo 2     > "functions/$NAME/c_ssize"
  echo 4     > "functions/$NAME/req_number"

  ln -s "functions/$NAME" configs/c.1/

  if [ ! -e "$UDC" ]; then
    echo "UDC not found at $UDC; available:" >&2
    ls /sys/class/udc >&2 || true
    exit 1
  fi
  echo "$(basename "$UDC")" > UDC
  echo "gadget bound to $(basename "$UDC")"
}

case "${1:-start}" in
  start) start_gadget ;;
  stop)  stop_gadget ;;
  restart) stop_gadget; start_gadget ;;
  *) echo "usage: $0 start|stop|restart" >&2; exit 2 ;;
esac

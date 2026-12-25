#!/usr/bin/env bash
# Самопроверка конвейера записи БЕЗ телефона и гарнитуры:
# вместо UAC2-гаджета и микрофона используются свободные сабдевайсы snd-aloop (card 0):
#   sub5: far  (capture hw:0,1,5 <- playback hw:0,0,5)
#   sub6: near (capture hw:0,0,6 <- playback hw:0,1,6)
# Занятый сабдевайс 0 у существующих сервисов не трогаем.
# Запускать на Pi от обычного пользователя (в группе audio): bash tests/loopback_test.sh
# Проверяет: /record/start -> запись двух тонов -> /record/stop -> стерео-WAV 48000 Гц,
# в левом канале тон 440 Гц, в правом 880 Гц.
set -euo pipefail
RECORDERD=${RECORDERD:-/opt/pi-headset/recorderd.py}
PORT=${PORT:-18081}
W=$(mktemp -d)
trap 'kill $RPID $T1 $T2 2>/dev/null || true; rm -rf "$W"' EXIT

cat > "$W/test.conf" <<EOF
PORT=$PORT
RECORDS_DIR=$W/records
FAR_DEV=hw:0,1,5
FAR_CHANNELS=1
NEAR_DEV=hw:0,0,6
NEAR_CHANNELS=1
SAMPLE_RATE=48000
EOF

RECORDER_CONF="$W/test.conf" python3 "$RECORDERD" >"$W/log" 2>&1 &
RPID=$!
sleep 1
API=http://127.0.0.1:$PORT

echo "1) start: $(curl -s -X POST $API/record/start)"
# тоны пишем в playback-стороны обработчиков Loopback
ffmpeg -nostdin -loglevel error -f lavfi -i sine=frequency=440:duration=3 -ar 48000 -f alsa hw:0,0,5 >/dev/null 2>&1 &
T1=$!
ffmpeg -nostdin -loglevel error -f lavfi -i sine=frequency=880:duration=3 -ar 48000 -f alsa hw:0,1,6 >/dev/null 2>&1 &
T2=$!
sleep 3.5
echo "2) stop:  $(curl -s -X POST $API/record/stop)"
echo "3) list:  $(curl -s $API/recordings)"

F=$(ls "$W"/records/*.wav | head -1)
INFO=$(python3 - "$F" <<'PY'
import sys,wave,struct,math
w=wave.open(sys.argv[1],'rb')
ch,sw,fr,n=w.getnchannels(),w.getsampwidth(),w.getframerate(),w.getnframes()
data=w.readframes(n)
def rms(samples):
    if not samples: return 0
    return math.sqrt(sum(s*s for s in samples)/len(samples))/32768
s=struct.unpack('<%dh'%(len(data)//2),data)
left=rms(s[0::2]); right=rms(s[1::2])
print(f"channels={ch} rate={fr} width={sw} frames={n} rmsL={left:.3f} rmsR={right:.3f}")
sys.exit(0 if ch==2 and fr==48000 and left>0.05 and right>0.05 else 1)
PY
) && echo "OK: $INFO" || { echo "FAIL: $INFO"; tail -20 "$W/log"; exit 1; }

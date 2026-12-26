# Почему разработка остановлена (итог 2026-12-26)

Проект **rasberry-call-recorder**: Raspberry Pi 4B в роли Bluetooth-гарнитуры (HFP Hands-Free)
для телефона POCO X4 Pro 5G, со второй Bluetooth-гарнитурой MAJOR IV (Pi как AG-шлюз) —
звонок проходит через Pi, Pi пишет разговор в стерео-WAV (L — абонент, R — владелец),
управление — Android-приложением «Pi Headset» и веб-пультом (HTTP :8081).

**Статус: остановлено.** Схема «телефон + наушники одновременно через один встроенный
Bluetooth-контроллер BCM43455» на этом железе нерабочая — ниже все полученные данные,
чтобы не повторять этот путь.

## Что работает

- Pi = HFP Hands-Free для телефона: сопряжение, `bt-agent -c NoInputNoOutput`,
  полный SLC (AT+BRSF → +CIND → +CMER → +CLIP → +CLCC → …), SCO/eSCO поднимается.
- Pi = AG для гарнитуры MAJOR IV (WirePlumber `api.bluez5.ag`/`hfp_ag`, роли hfp_ag/hfp_hf),
  узлы `bluez_input.<MAC>.0` / `bluez_output.<MAC>.1` появляются при звонке.
- Мост SCO↔SCO (`pi/bridge/bt-bridge.py`, `pw-link`), авто-запись по звонку (приложение
  слушает call state и шлёт `/record/start|stop`), `/record/split` (части `-p1/-p2/…`),
  имя файла с номером абонента (`READ_CALL_LOG`, `PhoneStateListener`);
- `recorderd` (HTTP :8081): `/status`, `/recordings`, `/record/start|stop|split`,
  `/audio/set?side=far|near|far_rec|near_rec`, `/audio/filter?name=highpass|noise|level`,
  `/levels`, `/log`, `/bt/*`, веб-пульт, раздача APK (`:8090`, `/apk`).
- Android-приложение 1.14 (versionCode 15): 4 ползунка, индикаторы, фильтры, список записей
  со скачиванием, «разделить», Bluetooth-диалог, топ-панель статуса.
- Запись в норме: стерео 48 кГц/16 бит, `dynaudnorm` после усиления, `alimiter`,
  сторожевая ротация сегментов и перезапуск зависшего канала.

## Что упирается в железо (причины)

### 1. Два SCO-линка на BCM43455 — ломается mSBC-декодер (SPA)
Симптом: в канале микрофона (R) короткие (30–400 мс) провалы **цифровой тишины** тянутся
сериями; абонент слышит прерывистую речь. При этом `btmon`: SCO Data RX приходят ровно
(132.6 пакета/с, dlen 60, потерь нет), а `dmesg` чист. В журнале WirePlumber:

```
spa.bluez5.source.sco: decode failed: -3     # в плохом звонке 217 раз за 73 с; в чистом 2–6
```

Это «bursty SCO RX» (kernel bugzilla 221598): ядро отдаёт SCO-пакеты пачками, декодер
mSBC на пересинхронизации срывается, каждый срыв = выпавший кусок. Для обратного направления
(абонент → Pi) у mSBC-потока проблем не было — L всегда чист (0 провалов в 2–3-минутных
записях).

Что пробовали и что дало:
- граф 16 кГц + квант 160 (10 мс) вместо 48 кГц/1024 (реземплинг 16k→48k→16k — сэмплы
  терялись на этом пути): `pw-metadata -n settings 0 clock.force-rate 16000`, `clock.force-quantum 160`
  (user-юнит `pipewire-sco-tune.service`; drop-in в `/etc/pipewire/pipewire.conf.d` не применился).
  Помогло части звонков (0 провалов в тесте), но `decode failed` в журнале остались — не вылечило.
- блютус-мультипоинт/«забыть наушники на всех устройствах» — не помогло.
- прямой захват `pw-record` с `bluez_input.<гарнитуры>.0` (без звонка) воспроизводил паузы →
  проблема не в бридже/recorderd, а в самом SCO-uplink.

### 2. CVSD (8 кГц) — стабильно, но громкость и шум
Выключение mSBC (`bluez5.enable-msbc = false`) убрало срывы декодера (`decode failed` = 0),
но:
- уровень микрофона упал ~на 20 дБ (R rms 0.2 → 0.012; сырой ~0.006, ≈ −44 dBFS);
- при движении/шорохе в CVSD-потоке появляется шум/треск (CVSD без коррекции ошибок);
- усиление ×20 дало клиппинг (624 клипнутых сэмпла) → «треск»; шумодав `afftdn` до усиления
  вырезал речь в тишину; `dynaudnorm` до множителя давал клип.
- порядок, который даёт разумный результат: `highpass → volume → afftdn(nr=12:nf=-40) →
  dynaudnorm → alimiter`, `NEAR_GAIN 3–8`. Но «треск при движении» в CVSD остаётся.

### 3. Крах прошивки контроллера
После множества SCO-сессий: `dmesg: Bluetooth: hci0: hardware error 0x00`,
`Opcode 0x0c03 failed: -110`, `Powered: no`, `Failed to set power on: org.bluez.Error.Failed`.
Лечится только перезагрузкой. После ребута адаптер может остаться `Powered: no` —
в `bt-agent.service` добавлен `ExecStartPre=-/usr/bin/bluetoothctl power on`.

### 4. Попытка обойти Bluetooth-микрофон — «веб-терминал» (callterm) — не пошла
`pi/term/callterm.py`: TLS-сервер `:8443`, страница `/` (`getUserMedia` + ScriptProcessor),
WebSocket `/ws` (PCM s16le 48 кГц моно, 20 мс), из браузера Mac: микрофон → `aplay` в ALSA
Loopback `hw:0,0,5` (recorderd читает `NEAR_DEV=hw:0,1,5`) + `pw-cat --playback` в
`bluez_output.<телефон>.1`; голос абонента — `pw-record` с `bluez_input.<телефон>.0` → WSS.
Сервер и loopback проверены (hello, 20 мс-кадр, 48000 кадров/с), но в реальном использовании
с Mac схема не заработала — итог: **нерабочая**.

### 5. Проводная USB-звуковая карта — не вариант
При подключении звуковой карты к Pi **проседает питание и Raspberry выключается**
(недостаточный/слабый БП). Заменить микрофон проводным USB-звуком на этом экземпляре нельзя
без нормального питания (5 В 3 А) или USB-хаба с собственным питанием.

## Что осталось включённым на Pi (состояние на момент остановки)

- `recorderd.service` — активен, `:8081`; `/etc/pi-headset/recorder.conf`: `FAR_DEV=pw:<PHONE>`,
  `NEAR_DEV=hw:0,1,5` (loopback от callterm).
- `bt-agent.service` — активен (с `bluetoothctl power on` перед стартом).
- `bt-bridge.service` — **выключен** (`disable --now`).
- `callterm.service` — активен, `wss://<ip>:8443` (сертификат `/etc/pi-headset/term.{crt,key}`).
- WirePlumber `~/.config/wireplumber/wireplumber.conf.d/51-bt-hf.conf`: `bluez5.enable-msbc = true`,
  роли `hfp_ag hfp_hf hsp_ag hsp_hs a2dp_sink`, `bluez5.hfphsp-backend = native`.
- `pipewire-sco-tune.service`: `clock.force-rate 16000`, `clock.force-quantum 160`.
- Записи: `/home/effus/records/rec-<YYYYMMDD-HHMMSS>-<номер>[-pN].wav`.
- APK 1.14 — на Pi `/apk` (и в `apk-staging`).

## Как вернуться к теме (варианты, требующие другого железа/подхода)

- **USB-звук с нормальным питанием** (БП 5 В 3 А или powered USB-хаб): Pi как HF для телефона
  (один SCO-линк, mSBC 16 кГц — far чист), микрофон и наушники — проводные через USB-карту.
  Никакого второго SCO-линка, CVSD и шума. Технически — `NEAR_DEV` = ALSA-устройство карты,
  бридж не нужен.
- **Внешний USB Bluetooth-адаптер (BT 5.x, желательно с поддержкой mSBC/eSCO)** под наушники —
  разгрузить BCM43455 (один SCO на чип).
- **Схема без Pi в тракте**: запись на телефоне (требует root/спец-приложения) либо
  SIP/софтфон.
- Довести **веб-терминал** (callterm) на другом клиенте/браузере — если Mac-браузер
  принципиален: отладить по журналу `journalctl -u callterm`, `journalctl --user -u pipewire`,
  проверить, что микрофон мака действительно доходит до loopback (`arecord -D hw:0,1,5`),
  а `pw-cat --playback --target bluez_output.<PHONE>.1` пишет (узел существует только в звонке).

## Ключевые команды диагностики (пригодятся)

```bash
# громкости/кодеки узлов и параметры графа
pw-dump | grep -E 'node.name.*bluez_|api.bluez5.codec'
pw-metadata -n settings | grep -E 'clock|force'
pw-top -b -n 2 | grep -E 'bluez_(input|output)|pw-record'
# срывы декодера mSBC (должно быть 0 в CVSD)
journalctl -u user@1000 | grep -c 'decode failed'
# поломки контроллера
dmesg | grep -E 'hci0.*(hardware error|failed)'
# провалы тишины в записи (>=20 мс подряд точных нулей)
python3 - <<'PY'  # ... см. историю; считает zero-run'ы в каналах WAV
PY
```

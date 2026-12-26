# raspberry-call-recorder

> **⚠️ Разработка остановлена (декабрь 2026).** Схема с двумя SCO-линками через встроенный
> Bluetooth Pi 4B (BCM43455) на этом железе оказалась нерабочей: срывы mSBC-декодера
> (`spa.bluez5.source.sco: decode failed: -3`), шум и тишина в CVSD, в пределе — крах прошивки
> контроллера (`hci0: hardware error 0x00`). Замена микрофона на браузер Mac (`callterm`) тоже
> не заработала; проводная USB-звуковая карта просаживает питание Pi.
> **Весь разбор, замеры, состояние Pi и варианты продолжения — [docs/WHY-STOPPED.md](docs/WHY-STOPPED.md).**

Запись телефонного разговора через Raspberry Pi: Pi притворяется **Bluetooth-гарнитурой
(HFP Hands-Free)** для Android-телефона, вторая гарнитура подключается к Pi по Bluetooth
(Pi = AG-шлюз), а звук звонка в обе стороны пишется в стерео-WAV: слева — собеседник,
справа — вы. (Первоначальный план с USB-C UAC2-гаджетом не использовался.)

```
Телефон (POCO) ──Bluetooth HFP (Pi = Hands-Free)──► Raspberry Pi 4B (BCM43455)
                                                       │
   bluez_input.<PHONE>.0  = голос абонента (SCO) ──────┤
   bluez_output.<PHONE>.1 = ваш голос в линию (SCO) ───┤
                                                       │
   ├── bt-bridge (pw-link): SCO телефона ↔ SCO наушников MAJOR IV (Pi = AG)   [выключен на момент остановки]
   ├── callterm (wss://<ip>:8443): попытка заменить наушники браузером Mac    [не заработала]
   └── recorderd (HTTP :8081) ──► /home/effus/records/rec-<время>-<номер>[-pN].wav
                                          ▲
                        Android-приложение «Pi Headset» (пульт, HTTP :8081)
```

## Состав

| Каталог | Что |
|---|---|
| `pi/gadget/` | скрипт и systemd-юнит USB UAC2-гаджета (первый план, не использовался) |
| `pi/bridge/` | `bt-bridge.py` — мост SCO-узлов телефона и гарнитуры (`pw-link`), громкости через `wpctl` |
| `pi/term/` | `callterm.py` + `callterm.html` — веб-терминал (браузер как микрофон/динамик), не заработал |
| `pi/wireplumber/` | `51-bt-hf.conf` — роли HFP AG/HF, `bluez5.enable-msbc` |
| `pi/recorderd/` | HTTP-сервис записи (Python 3, только stdlib) + встроенная веб-страница |
| `pi/systemd/` | systemd-юниты |
| `pi/install.sh` | установка всего на Pi (idempotent) |
| `android/` | приложение-пульт (Java, без внешних зависимостей кроме android.jar) |

## Длинные записи (часовой разговор)

- **Сегментация**: запись идёт кусками по `SEGMENT_SECONDS` (по умолчанию 600 с) в отдельные файлы
  на канал; при остановке они склеиваются в один стерео-WAV. Обрыв питания/перезагрузка теряет
  максимум текущий сегмент, а не весь разговор.
- **Watchdog**: раз в секунду проверяет оба захвата (`far`/`near`). Если процесс захвата умер
  (обрыв SCO, пересоздание PipeWire-узла) — перезапускает его в новый файл сегмента; при возврате
  Bluetooth-соединения мост `bt-bridge` заново связывает SCO-узлы (см. `journalctl -u bt-bridge`).
- **Дрейф часов**: SCO-линии телефона и наушников тактуются каждый своим кварцем (~50–100 ppm →
  0.2–0.4 с за час). При остановке `recorderd` сравнивает длительности каналов и подтягивает
  более длинный `atempo` (шаг в `/status` → `drift`), но только для записей длиннее
  `DRIFT_MIN_SECONDS` (120 с) — короче разница длительностей это просто разный момент старта.
- Объём: стерео 48 кГц 16 бит = 691 МБ/час; свободное место и оценка часов — `/status` → `disk`.

## Требования к железу

- Raspberry Pi 4B (OTG-контроллер висит на порту USB-C).
- Питание Pi — **не через USB-C**: 5 В на GPIO (пины 2/4 = +5 В, 6 = GND),
  PoE или USB-C-сплиттер power+data. USB-C уходит в телефон.
- Кабель USB-C ↔ USB-C (телефон — host).
- Гарнитура с микрофоном:
  - Bluetooth (Pi — HFP audio gateway), либо
  - проводная в USB-звуковую карту (у Pi 4 на 3.5-мм джеке микрофонного входа нет).
- На телефоне: Android с поддержкой USB Audio Class 2 (Android 5+).

## Установка на Pi

```bash
git clone <repo> && cd raspberry-call-recorder
sudo ./pi/install.sh            # gadget + recorderd + systemd
```

`install.sh` дописывает `dtoverlay=dwc2,dr_mode=peripheral` в `config.txt`
(с бэкапом) и требует перезагрузки.

## Настройка

`/etc/pi-headset/recorder.conf`:

```ini
PORT=8081
RECORDS_DIR=/home/<user>/records
FAR_DEV=hw:CARD=UAC2Gadget,DEV=0
FAR_CHANNELS=2
NEAR_DEV=default
NEAR_CHANNELS=1
SAMPLE_RATE=48000
```

- `FAR_DEV` — устройство ALSA, куда телефон отдаёт голос собеседника
  (capture-сторона UAC2-гаджета).
- `NEAR_DEV` — микрофон гарнитуры (ALSA-узлы PipeWire видны как
  `plughw:CARD=...` или через `default`; можно указать `pw:`-источник).

## Веб-пульт (одна страница на Pi)

`recorderd` поднимается при загрузке (`recorderd.service` enabled) и отдаёт на `http://<pi>:8081/`
одну страницу: состояние (ожидание звонка / идёт запись), кнопки записи, **блок Bluetooth**
(индикатор адаптера, «Включить/Выключить BT», «Поиск», список устройств с кнопками
подключить/отключить), список записей (▶ / ⭳ / 🗑) и набор номера.

Bluetooth **не включается сам при загрузке**: в `/etc/bluetooth/main.conf` ставится
`[Policy] AutoEnable=false`; адаптер поднимается кнопкой на странице (или `POST /bt/power?on=1`).

## API recorderd

| Метод | Путь | Описание |
|---|---|---|
| GET | `/` | веб-пульт (работает из браузера телефона) |
| GET | `/status` | `{recording, file, duration, gadget_attached, sources}` |
| POST | `/record/start?name=&number=` | начать запись; без `name` файл зовётся `rec-<YYYYMMDD-HHMMSS>[-<номер>].wav` (номер — только цифры из `number`), при разделении части получают `-p1`, `-p2`, … |
| POST | `/record/stop` | остановить и свести два канала в стерео-WAV |
| POST | `/record/split` | принудительно разделить: текущий файл сохраняется (сводится) и получает суффикс `-p1` (первый раз), запись продолжается в `-p2` (потом `-p3` …), номер и базовое имя те же |
| GET | `/bt/status` | Bluetooth: телефон/наушники (connected, paired), список устройств, результат скана |
| POST | `/bt/power?on=1\|0` | включить/выключить Bluetooth-адаптер (`bluetoothctl power`) |
| POST | `/bt/scan` | поиск устройств (~10 с), результат в `/bt/status` → `found` |
| POST | `/bt/connect?mac=` | pair (если не сопряжено) → trust → connect |
| POST | `/bt/disconnect?mac=` | отключить устройство |
| POST | `/bt/forget?mac=` | удалить сопряжение |
| GET | `/audio` | громкости `far`/`near`, флаг `filters`, найденные PipeWire-узлы |
| POST | `/audio/set?side=far\|near\|far_rec\|near_rec&value=0..2` | `far`/`near` — живая громкость (наушники / в звонок, `wpctl` по id узла), `far_rec`/`near_rec` — усиление каналов в записи |
| GET | `/audio` | `filters: {highpass, noise, level}` — какие фильтры включены |
| POST | `/audio/filter?name=highpass\|noise\|level&on=0\|1` | фильтры при сведении: срез низа (highpass 90 Гц), шумоподавление (afftdn), выравнивание громкости (dynaudnorm) |
| GET | `/levels` | пиковые уровни каналов 0..1 (`far`, `near`) для индикаторов — считаются по хвосту файлов записи, идут по Wi-Fi, Bluetooth не нагружают |
| GET | `/log?lines=150` | последние строки журнала сервисов (recorderd, bt-bridge, bt-agent, bluetooth) |
| GET | `/recordings` | список файлов |
| GET | `/recordings/<file>` | отдать WAV (поддерживает Range) |
| DELETE | `/recordings/<file>` | удалить запись |

Секретов в репозитории нет; адрес Pi задаётся в приложении в его настройках.

## Android-приложение «Pi Headset»

Пульт к `recorderd` — записывает не телефон, а Pi:

- адрес Pi вводится в приложении и хранится в его SharedPreferences (в репозиторий не попадает);
- кнопка **Bluetooth**: строка статуса «Тел: … ✓/— · Науш: … ✓/—» и диалог со списком устройств —
  «Поиск устройств» и тап по устройству (подключить = pair+trust+connect, либо отключить);
- кнопка **● Запись / ■ Стоп**, индикатор «пишет / не пишет», подключён ли телефон как USB-гарнитура;
- **автозапись по звонку**: слушает состояние звонка (OFFHOOK) и сам стартует/останавливает запись;
- набор номера (`ACTION_CALL`), список записей (тап — прослушать в браузере, долгий тап — удалить).

Сборка (нужны JDK 17, Android SDK с `platforms;android-35` и `build-tools;35.0.0`):

```bash
export JAVA_HOME=/path/to/jdk-17
export ANDROID_HOME=/path/to/android-sdk
cd android && gradle :app:assembleDebug
adb install -r app/build/outputs/apk/debug/app-debug.apk
```

`android/local.properties` (путь к SDK) — локальный, в репозиторий не входит (`.gitignore`).

## Терминал в браузере (MacBook вместо Bluetooth-гарнитуры) — рабочая схема

Два SCO-линка на одном контроллере Pi (телефон + наушники) оказались нежизнеспособны:
SPA-декодер mSBC срывается (`decode failed: -3` → провалы), CVSD шумит и тише на 20 дБ,
а в пределе контроллер BCM43455 падает с `hardware error 0x00` и адаптер выключается.

Поэтому микрофон и динамик — это браузер (Mac), а Pi держит **один** SCO-линк — с телефоном
(mSBC 16 кГц, канал абонента чист):

```
микрофон браузера --wss--> callterm --aplay--> ALSA Loopback hw:0,0,5 --arecord(recorderd, NEAR_DEV=hw:0,1,5)--> near-канал
микрофон браузера --wss--> callterm --pw-cat --playback--> bluez_output.<PHONE>.1 (в линию абоненту)
bluez_input.<PHONE>.0 --pw-record--> callterm --wss--> динамики браузера
```

- `pi/term/callterm.py` + `callterm.html` — TLS-сервер на `:8443` (самоподписанный сертификат
  `/etc/pi-headset/term.{crt,key}`), страница на `/`, аудио — WebSocket `/ws` (PCM s16le 48 кГц моно, 20 мс).
- systemd: `callterm.service` (от пользователя, с `XDG_RUNTIME_DIR`), `bt-bridge.service` отключается —
  наушники по Bluetooth больше не участвуют.
- `/etc/pi-headset/recorder.conf`: `NEAR_DEV=hw:0,1,5`, `FAR_DEV=pw:<PHONE_MAC>`.
- WirePlumber: `bluez5.enable-msbc = true`, `pipewire-sco-tune.service`: 16000 / квант 160.

Использование: открыть в Chrome/Safari `https://<ip-pi>:8443/`, принять предупреждение
о самоподписанном сертификате, нажать «▶ Включить микрофон» и разрешить доступ к микрофону.
Лучше в наушниках (или с echoCancellation, который включён в getUserMedia). Звонок — как обычно,
Pi уже HF-гарнитура телефона; запись/разделение/номер — как раньше.

## Прерывистый голос в микрофоне (провалы тишины в near-канале)

> Итоговое решение: **mSBC отключён (`bluez5.enable-msbc = false`) — линки идут в CVSD 8 кГц**,
> граф PipeWire — 8 кГц / квант 80 (10 мс). Звук узкополосный, зато стабильный: у CVSD нет
> декодера, который срывается (см. ниже `decode failed: -3`).

Симптом: абонент слышит вас обрывисто, и в записи в канале «я» (R) видны короткие (30–400 мс)
провалы **цифровой тишины**; в канале абонента (L) их нет.

Причина: граф PipeWire работал на 48 кГц с квантом 1024 (≈21 мс) и ресемплировал SCO 16 кГц
туда-обратно (`bluez_input` 16k → 48k → `pw-record` 16k); на этом пути терялись сэмплы.
`btmon` при этом показывает ровные SCO-пакеты (132.6/с, потерь нет) — теряет не радио, а
пользовательский конвейер.

Главная причина провалов — **срыв mSBC-декодера** в SPA-плагине:
`wireplumber: spa.bluez5.source.sco: decode failed: -3` (в плохом звонке 217 сообщений за 73 с,
в чистом 2–6). Это известная проблема «bursty SCO RX» (kernel bugzilla 221598). Пока линк на
mSBC, провалы возвращаются в части звонков; перевод линков на CVSD (8 кГц) убирает декодер
целиком. Проверка: `journalctl -u user@$(id -u) | grep -c "decode failed"` — должно быть 0
после звонка в CVSD.

Лечение (ставится `pi/install.sh`, `pi/systemd/pipewire-sco-tune.service`):

```bash
pw-metadata -n settings 0 clock.force-rate 16000
pw-metadata -n settings 0 clock.force-quantum 160      # 160 / 16 кГц = 10 мс
```

Проверка в `pw-top` во время записи: у `bluez_input.*` должно быть `QUANT 160 RATE 16000`.
Проверка на записи: в near-канале не должно быть провалов ≥30 мс с точными нулями
(`python3 -c` скрипт в разделе тестов). Важно: после `systemctl --user restart pipewire wireplumber`
наушники/телефон могут переподключиться в **CVSD (8 кГц)** — переподключить заново
(`bluetoothctl disconnect …; bluetoothctl connect …`), в `pw-dump` должно быть `"api.bluez5.codec": "msbc"`.

## Самопроверка без телефона и гарнитуры

`tests/loopback_test.sh` прогоняет весь конвейер на свободных сабдевайсах ALSA Loopback:
два тона (440 и 880 Гц) → `recorderd` → стерео-WAV 48 кГц, проверяет RMS в каналах.


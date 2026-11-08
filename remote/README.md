# DSP 리모컨 (NiceMCU-32S-DEV 2.8" IPS)

Pi 5의 `spdif-pipeline` 웹 API(`pi_pipeline/web.py`)를 공유기 Wi‑Fi로 조작하는 터치 리모컨 펌웨어입니다.
보드는 [NiceMCU-32S-DEV_2.8IPS](https://github.com/NiceMCU-01/NiceMCU-32S-DEV_2.8IPS)(ESP32, 240×320 IPS, 정전식 터치)입니다.

```
[LiPo] → [TP4056 충전/보호] → [Pololu 푸시버튼 스위치 LV] → 보드 VIN
                                         ↑ OFF ← GPIO(설정값)
보드 ── Wi‑Fi(공유기) ── Pi 5 :8080  GET /api/status, POST /api/volume …
                     └── Home Assistant :8123  (선택) 씬·조명·TV 버튼, 지금 재생 중
```

> **검증 상태:** 실제 보드 없이 작성했습니다. 확인한 것은 ① ESP-IDF 빌드가 경고 0개로 통과, ② JSON 파싱 호스트 테스트 통과, ③ 실제 Pi의 `/api/status` 응답을 같은 코드로 해석한 결과까지입니다.
> 화면·터치·Wi‑Fi·전원 차단 같은 하드웨어 동작은 **하나도 실측하지 않았습니다**. 아래 [검증 안 된 부분](#검증-안-된-부분)을 보세요.

## 빌드 방식: ESP-IDF를 고른 이유

- **빠른 시작을 직접 제어할 수 있음.** 부트로더 로그 끄기, 전원 인가 시 이미지 재검증 생략, RF 보정값 NVS 저장, UI 태스크와 Wi‑Fi 태스크를 서로 다른 코어에서 병렬 초기화하는 것까지 모두 `sdkconfig`로 설정합니다. Arduino(PlatformIO) 코어는 이런 설정이 미리 빌드된 라이브러리에 묶여 있어 바꾸기 어렵습니다.
- **Wi‑Fi 저수준 API.** 저장된 채널과 BSSID로 스캔 없이 붙기, 정적 IP, 실패 시 전체 스캔 전환을 `esp_wifi`로 바로 다룹니다.
- **보드 제조사 예제와 같은 드라이버.** 제조사 예제(PlatformIO + Arduino)도 화면은 ESP-IDF의 `esp_lcd` ST7789 드라이버를 씁니다. 여기서는 그것을 그대로 쓰고, LVGL 9.5.0(제조사와 같은 버전)을 IDF 컴포넌트 매니저로 받습니다.
- 이 Mac에는 ESP-IDF v5.3.2(`~/esp/esp-idf`)가 이미 설치돼 있습니다.

## 보드 핀맵 (제조사 저장소 `board_config.h`와 회로도 V2.0에서 확인)

| 기능 | 핀 | 비고 |
|---|---|---|
| ST7789 화면 MOSI / CLK / CS / DC | 13 / 14 / 15 / 12 | SPI2의 IO_MUX 핀이라 80 MHz로 구동(제조사 예제는 SPI3 24 MHz), 색 반전 켬 |
| 화면·터치 공용 리셋 | 2 | |
| 백라이트 | 25 | PWM, 높을수록 밝음 |
| CST816D 터치 SDA / SCL / INT | 33 / 32 / 36 | I2C 주소 0x15 |
| RGB LED R / G / B | 4 / 16 / 17 | 3.3V에서 1kΩ을 거쳐 연결, LOW일 때 켜짐. 펌웨어는 모두 끈 상태로 둡니다 |
| BOOT 버튼 | 0 | 10kΩ 풀업. **보드에서 쓸 수 있는 사용자 버튼은 이것 하나입니다** |
| 광센서 | 34 | `3.3V ─ 1MΩ ─ IO34 ─ (1MΩ ∥ 광저항 GT36516) ─ GND`. 밝을수록 전압이 낮아짐. **배터리 입력이 아님** |
| 3핀 헤더 (GND / 신호 / 3.3V) | 35, 39 | 입력 전용 핀. 비어 있음 |
| SPI 헤더 | 23, 19, 18, 27 | 18/19/23은 TF 카드와 공유. 27은 비어 있음 |
| I2C 헤더 | 21, 22 | 비어 있음 |
| 스피커 앰프 입력 | 26 | |
| 전원 헤더 VIN | (4번 핀) | AO3401 P-MOSFET을 거쳐 5V 레일로 들어감 |
| USB-C | CH340C | 시리얼(플래시용), VBUS는 다이오드를 거쳐 5V 레일로 |

제조사 공장 UI에는 "Key GPIO35"와 "VBAT GPIO34"라고 적혀 있지만 둘 다 틀립니다. 회로도에서 IO35는 버튼이 아니라 헤더 핀이고, IO34는 광저항이 달린 **광센서**입니다. 실측으로도 확인했습니다. 밝은 방에서 ADC가 약 0.14V를 읽었고(분압비 ×2를 곱해 화면에 "0.28 V"로 표시), 보드를 손으로 가리면 값이 올라갔습니다. 그래서 펌웨어 기본값은 **키 = IO0**, **배터리 표시 = 끔**으로 두었습니다. 배터리 전압을 보려면 아래처럼 IO39에 분압기를 따로 연결하세요.

## 배선

### 전원과 배터리

보드에는 **배터리 커넥터도 충전 회로도 없습니다.** 전원 흐름은 `5V 레일 → LDO 2개(MCU용, 화면용, 5핀 SOT-23-5 LDO) → 3.3V`입니다.

1. **LiPo(1000–2000 mAh, 보호회로 포함 셀 권장) → TP4056 모듈**(DW01 보호회로가 있는 "03962A" 계열)의 B+/B−.
2. TP4056의 OUT+/OUT− → **Pololu Mini Pushbutton Power Switch LV**의 VIN/GND.
3. Pololu VOUT → 보드 전원 헤더의 **VIN(4번 핀)**, GND → 헤더 GND.
4. Pololu **OFF** → 보드 **IO27**(SPI 헤더 1번 핀). 그런 다음 `CONFIG_REMOTE_OFF_GPIO=27`로 설정합니다.

LDO가 AMS1117이 아니라 드롭아웃이 작은 SOT-23-5 LDO라서, 셀 전압이 약 3.5V 이상이면 3.3V가 유지되고 그보다 낮아지면 3.3V가 셀 전압을 따라 내려갑니다. LDO 품번이 회로도에 없어서 정확한 한계는 실측해야 합니다. ESP32는 3.0V 근처까지는 대체로 동작하므로, 이전에 권한 3.3V 벅부스트는 이 보드에서는 **필수가 아니고 선택**입니다. 끝까지 쓰고 싶다면 벅부스트 출력을 VIN에 넣으면 됩니다.

> ⚠️ **배터리를 연결한 채로 USB를 꽂지 마세요.** 회로도상 VIN 쪽 AO3401은 게이트가 GND에 묶인 역전압 보호 구조로 보입니다. 이 구조는 켜지면 양방향으로 전류가 흐르므로, USB 5V가 VIN 쪽으로 거꾸로 흘러 LiPo에 직접 걸릴 수 있습니다(심볼만 보고 판단했고 실측하지 않았습니다). 플래시할 때는 배터리 쪽(Pololu)을 빼 두세요. USB와 배터리를 동시에 쓰려면 VIN 앞에 쇼트키 다이오드를 넣으세요(약 0.3V 손실).

### 배터리 전압 측정 (선택, 권장)

Pololu **출력(VIN)** 쪽에서 분압해야 전원이 꺼져 있을 때 분압기로 새는 전류가 없습니다.

```
VIN ── 1MΩ ──┬── IO39 (3핀 헤더 가운데)
             ├── 100nF ── GND
GND ── 1MΩ ──┘
```

설정: `CONFIG_REMOTE_BAT_GPIO=39`, `CONFIG_REMOTE_BAT_DIVIDER_X100=200`. 표시값이 실제와 다르면 멀티미터 값에 맞춰 비율을 조정하세요.

### 로터리 엔코더 (선택)

A → IO21, B → IO22, 공통(C) → GND(I2C 헤더). 펌웨어가 내부 풀업을 켭니다. 설정은 `CONFIG_REMOTE_ENC_A_GPIO=21`, `CONFIG_REMOTE_ENC_B_GPIO=22`입니다. 돌리는 방향이 반대면 A와 B를 바꾸세요. 헤더 핀 순서는 보드 실크 인쇄로 확인하세요(회로도에서 순서를 확정하지 못했습니다).

## 설정

비밀값과 집 네트워크 값은 저장소에 넣지 않습니다. 예시 파일을 복사해서 채우세요.

```bash
cp sdkconfig.secrets.example sdkconfig.secrets
```

`sdkconfig.secrets`와 생성되는 `sdkconfig`는 `.gitignore`에 들어 있습니다. 실제 SSID/비밀번호는 **`sdkconfig.secrets`에만** 쓰세요. `sdkconfig.secrets.example`은 저장소에 올라가는 파일입니다. `sdkconfig.defaults`/`sdkconfig.secrets`는 **`sdkconfig`가 새로 만들어질 때만** 읽히므로, 값을 바꾼 뒤에는 `sdkconfig`를 지우고 다시 빌드하세요(또는 `idf.py menuconfig` → "DSP remote"에서 직접 수정).

| 항목 | 기본값 | 설명 |
|---|---|---|
| `REMOTE_WIFI_SSID` / `_PASSWORD` | 빈 값 | 비어 있으면 화면에 "Not configured"가 뜹니다 |
| `REMOTE_PI_HOST` / `_PORT` | 빈 값 / 8080 | Pi 주소. IP를 쓰면 DNS 조회를 건너뜁니다 |
| `REMOTE_STATIC_IP` / `_NETMASK` / `_GATEWAY` | 빈 값(DHCP) | 정적 IP를 쓰면 깨어날 때마다 DHCP(0.1–1초)를 생략합니다. 공유기 DHCP 범위 밖의 주소를 쓰세요 |
| `REMOTE_FAST_CONNECT_TIMEOUT_MS` | 1500 | 저장된 채널/BSSID로 연결을 시도하는 시간. 넘으면 전체 스캔으로 전환 |
| `REMOTE_POLL_MS` | 500 | 화면이 켜져 있을 때 상태를 가져오는 주기 |
| `REMOTE_SCREEN_OFF_S` | 20 | 입력 없이 이 시간이 지나면 화면을 끕니다 |
| `REMOTE_POWER_OFF_S` | 60 | 입력 없이 이 시간이 지나면 전원을 끕니다(0 = 끄지 않음) |
| `REMOTE_OFF_GPIO` | -1 | Pololu OFF 핀. -1이면 딥슬립으로 대신합니다 |
| `REMOTE_BACKLIGHT_PCT` | 70 | 백라이트 밝기(자동 밝기일 때는 최대값) |
| `REMOTE_AUTO_BRIGHTNESS` | y | 광센서로 자동 밝기 |
| `REMOTE_BACKLIGHT_MIN_PCT` | 15 | 어두운 방에서의 밝기 |
| `REMOTE_LDR_BRIGHT_MV` / `_DARK_MV` | 300 / 1200 | 최대/최소 밝기가 되는 센서 전압 |
| `REMOTE_BAT_GPIO` / `_DIVIDER_X100` / `_LOW_MV` | -1 / 200 / 3500 | 배터리 측정 핀(-1 = 표시 안 함), 분압비×100, 이 값보다 낮으면 빨간색 표시 |
| `REMOTE_KEY_GPIO` | 0 | 물리 키(BOOT 버튼) |
| `REMOTE_ENC_A_GPIO` / `_B_GPIO` | -1 | 엔코더. 둘 다 0 이상일 때만 켜집니다 |
| `REMOTE_ENC_STEPS_PER_DETENT` / `_DB_X10` | 4 / 10 | 엔코더 한 칸당 카운트 수, 한 칸당 볼륨 변화 dB×10 |
| `REMOTE_VOL_STEP_X10` | 10 | −/+ 한 번 누를 때 볼륨 변화 dB×10 |
| `REMOTE_TRIM_STEP_X10` | 5 | 채널 페이지에서 한 번 누를 때 트림 변화 dB×10 |
| `REMOTE_HA_URL` | 빈 값 | Home Assistant 주소(예: `http://192.168.0.10:8123`). 비어 있으면 HA 페이지가 없습니다. https는 지원하지 않습니다 |
| `REMOTE_HA_TOKEN` | 빈 값 | HA 장기 액세스 토큰. **`sdkconfig.secrets`에만** 쓰세요 |
| `REMOTE_HA_BUTTONS` | 빈 값 | `이름=엔티티`를 쉼표로 구분, 최대 6개. 아래 [3페이지](#3페이지-home-assistant) 참고 |
| `REMOTE_HA_MEDIA` | 빈 값 | 지금 재생 중을 보여 줄 `media_player` 엔티티 |
| `REMOTE_HA_SENSORS` | 빈 값 | `이름=센서`를 쉼표로 구분, 최대 3개. HA 페이지에 값이 한 줄로 나옵니다 |
| `REMOTE_HA_POLL_MS` | 2000 | HA 페이지가 보일 때 상태를 가져오는 주기 |
| `REMOTE_LCD_SPI_HZ` | 80000000 | 화면 SPI 클럭. 화면에 노이즈나 색 깨짐이 보이면 40000000으로 |
| `REMOTE_PERF_LOG` | n | 전체 화면 다시 그리기 시간, 터치 → 화면 갱신 시간을 로그로 출력(튜닝용) |

## 빌드와 플래시

```bash
. ~/esp/esp-idf/export.sh
```

```bash
cd remote && idf.py set-target esp32 && idf.py build
```

`set-target`은 처음 한 번만 실행하면 됩니다. LVGL은 첫 빌드 때 컴포넌트 레지스트리에서 받아 `managed_components/`에 저장됩니다(버전은 `dependencies.lock`에 고정).

USB-C를 연결하면 CH340C 시리얼 포트가 `/dev/cu.usbserial-*` 또는 `/dev/cu.wchusbserial-*`로 나타납니다(보이지 않으면 WCH CH34x 드라이버를 설치하세요).

```bash
idf.py -p /dev/cu.usbserial-XXXX flash monitor
```

### 하드웨어 없이 하는 테스트

Pi API 응답 해석(`main/api_parse.c`)은 Mac에서 바로 테스트할 수 있습니다. 실제 Pi 응답 파일을 인자로 주면 리모컨 화면에 표시될 값도 출력합니다.

```bash
curl -s http://192.168.0.50:8080/api/status > /tmp/status.json && ./test/run_host_test.sh /tmp/status.json
```

## 화면

240×320 세로 화면입니다. 위에 상태줄이 있고, 그 아래는 **좌우로 스와이프하는 페이지**(메인, 채널, HA를 설정했으면 Home Assistant)입니다. 맨 아래 점이 현재 페이지를 표시합니다.

### 1페이지: 메인

```
● Online                3.92 V   ⚙   ← Wi‑Fi/Pi 상태, 배터리, 설정
┌──────────────────────────────────┐
│        Dolby Digital 5.1         │   ← 포맷 배지(색: DD 파랑, DTS 주황, PCM 초록)
└──────────────────────────────────┘
        640 kbps  |  47 ms              ← 비트레이트, 파이프라인 지연
┌────┐                        ┌────┐
│ −  │        -23.5           │ +  │   ← 볼륨(dB). 뮤트면 빨간색 + "MUTED"
└────┘          dB            └────┘
┌───────────────┐┌───────────────┐
│     MUTE      ││     NIGHT     │     ← 켜지면 색이 채워짐(뮤트 빨강, 나머지 파랑)
└───────────────┘└───────────────┘
┌───────────────┐┌───────────────┐
│   5.1 / 2.0   ││    UP-MIX     │     ← 현재 출력 모드 표시, 누르면 전환
└───────────────┘└───────────────┘       Up-MixWow: 소스가 이미 멀티채널이면 "bypass",
                                           2.0 모드에서는 "needs 5.1" 표시
```

- **상태 표시**: `Wi-Fi...`(연결 중), `Pi...`(IP는 받았고 Pi 응답 대기), `Online`, `Pi offline`, `Not configured`, `AP not found`. 연결 전에 누른 조작이 남아 있으면 `(queued)`가 붙습니다.
- **`AP not found`**: 설정한 SSID가 2.4 GHz에서 보이지 않는다는 뜻입니다(ESP32는 5 GHz를 쓸 수 없음). 이때 보드가 보이는 2.4 GHz 네트워크 목록을 시리얼 로그에 한 번 출력합니다. 대소문자만 다르면 `<- differs only in case`로 표시됩니다.
- **포맷 배지**: Pi의 `pipeline.format`("Dolby Digital 5.1 · 640 kbps")을 이름과 비트레이트로 나눠 표시합니다. 신호가 없으면 회색 배지에 링크 상태(`no signal` 등)를 보여 줍니다.
- **−/+**: 한 번 누를 때마다 1 dB, 길게 누르면 반복됩니다.
- −/+는 **손을 뗄 때** 한 단계 움직입니다(길게 누르면 반복). 버튼 위에서 시작한 스와이프가 볼륨을 바꾸지 않게 하려는 것입니다.
- 메인/채널/설정 화면 글자는 영어(Montserrat)입니다. HA 페이지만 한글 폰트(Noto Sans KR)를 씁니다. 버튼 이름과 곡 제목에 한글이 많기 때문입니다.

### 2페이지: 채널 레벨

메인 화면에서 왼쪽으로 스와이프하면 나옵니다.

```
CHANNEL TRIM   (tap name = mute)
[ FL ] [ − ]  +0.0  [ + ]
[ FR ] [ − ]  -2.0  [ + ]
[ FC ] [ − ]  +2.0  [ + ]      ← 대사가 작으면 FC를 올림
[ LFE] [ − ]  +2.0  [ + ]      ← 저음이 과하면 LFE를 내림
[ RL ] [ − ]  +6.0  [ + ]
[ RR ] [ − ]  +4.0  [ + ]
```

- 채널별 트림(dB)을 `/api/channel {"channel": "FC", "delta": 0.5}`로 바꿉니다. 한 번 누를 때 0.5 dB(`REMOTE_TRIM_STEP_X10`)이고, Pi가 −30…+12 dB로 제한합니다.
- **채널 이름을 누르면 그 채널만 뮤트**됩니다(이름 칸이 빨갛게, 값이 회색으로 바뀜). 다시 누르면 해제됩니다.
- 볼륨과 마찬가지로 연결 전에 누른 값은 모았다가 보냅니다. 같은 채널의 트림과 뮤트는 요청 하나로 묶어서 보냅니다.
- 웹 페이지의 "채널 레벨"과 같은 값이라서 어느 쪽에서 바꿔도 서로 반영됩니다(리모컨은 0.5초마다 갱신).

### 3페이지: Home Assistant

`REMOTE_HA_URL`과 `REMOTE_HA_TOKEN`, 그리고 버튼이나 미디어 플레이어를 하나 이상 설정하면 채널 페이지 오른쪽에 생깁니다.

```
[ ▶ 곡 제목 (두 줄까지)      ]  ← REMOTE_HA_MEDIA: 제목/아티스트, 누르면 재생/일시정지
[   아티스트                ]
[ 온도   | 습도 | 이슬점  ]     ← REMOTE_HA_SENSORS, 최대 3개
[ 22.5°C | 39%  | 7.8°C   ]
[ 거실     ] [ 부엌     ]       ← REMOTE_HA_BUTTONS, 2열 × 최대 3줄
[ 블라인드 ]                      파랑 = 켜짐/열림, 회색 글자 = 상태 모름
```

설정 예(`sdkconfig.secrets`):

```
CONFIG_REMOTE_HA_URL="http://192.168.0.10:8123"
CONFIG_REMOTE_HA_TOKEN="..."
CONFIG_REMOTE_HA_BUTTONS="거실=switch.living_1,블라인드=cover.blind_1+cover.blind_2@33,TV=media_player.tv"
CONFIG_REMOTE_HA_MEDIA="media_player.living_room"
CONFIG_REMOTE_HA_SENSORS="온도=sensor.living_temperature,습도=sensor.living_humidity,이슬점=sensor.living_dew_point"
```

- 토큰은 HA에서 프로필 → 보안 → 장기 액세스 토큰 → 토큰 만들기로 발급합니다.
- 엔티티 종류에 따라 누를 때 하는 일이 다릅니다.

  | 도메인 | 누르면 | 상태 표시 |
  |---|---|---|
  | `scene`, `script` | `turn_on` | 없음(보내는 동안 어두워짐) |
  | `button`, `input_button` | `press` | 없음 |
  | `automation` | `trigger` | 없음 |
  | `light`, `switch`, `fan`, `input_boolean`, `media_player` | 화면에 보이는 상태의 반대로 `turn_on`/`turn_off` | 켜짐이면 파랑 |
  | `cover` (블라인드) | `@닫힘위치`가 있으면 `set_cover_position` 100 / 닫힘위치, 없으면 `open_cover`/`close_cover` | 열림 쪽에 가까우면 파랑 |
  | 그 밖 | `homeassistant/toggle` | 없음 |

- 토글은 Pi 버튼과 마찬가지로 `toggle` 대신 **화면에 보인 상태의 반대 값**을 보냅니다. 상태를 아직 모를 때만 `toggle`을 씁니다(블라인드는 모르면 엽니다).
- **블라인드:** `블라인드=cover.a+cover.b@33`처럼 `+`로 여러 개를 묶고, `@33`으로 "닫힘" 위치를 정합니다(열림은 100). 블라인드는 끝까지 가는 데 약 45초가 걸리고 위치를 10초마다만 알려 줍니다. 그래서 누른 뒤에는 HA가 그 방향에 도착했다고 알릴 때까지(최대 90초) **누른 방향을 계속 보여 줍니다.** 움직이는 도중에 다시 누르면 바로 반대 방향으로 바뀝니다.
  - HA의 "열었다 닫기" 스크립트(현재 위치가 90 미만이면 열기)를 버튼에 걸면, 열리는 도중에 누른 것도 "아직 90 미만"이라 다시 열기가 됩니다. 실제로 이 문제가 있어서 블라인드를 직접 연결하는 방식으로 바꿨습니다.
- 누른 즉시 화면이 바뀌고, 전송은 별도 작업(`ha.c`)에서 합니다. HA가 느리거나 꺼져 있어도 Pi 조작은 영향을 받지 않습니다. 응답이 없으면 1초마다 다시 보내고, HA가 거부하면(토큰 오류, 없는 엔티티) 버립니다.
- 상태와 센서 값은 **HA 페이지가 보이는 동안에만** 2초마다(`REMOTE_HA_POLL_MS`) 가져옵니다. 센서 값은 HA 상태에 단위를 붙여 그대로 보여 주고, 아직 못 읽었으면 `...`, 센서가 꺼져 있으면 `-`입니다. 버튼을 누른 뒤에는 0.4초 뒤에 한 번 더 확인합니다.
- 페이지 아래에 `HA: waiting for Wi-Fi` / `HA not reachable` / `HA token rejected`가 뜨면 각각 Wi‑Fi 연결 전, 주소 오류나 HA 꺼짐, 토큰 오류입니다.
- **한글이 됩니다.** 버튼 이름(최대 7글자)과 곡 제목/아티스트를 Noto Sans KR로 그립니다. `이름=` 없이 쓰면 엔티티 이름을 대문자로 씁니다(`light.living_room` → `LIVING ROOM`).
- 한글 폰트는 KS X 1001의 2,350자와 자모, ASCII만 들어 있습니다. 그 밖의 글자(이모지, 드문 한자)는 빠집니다. 긴 제목은 글자 중간이 아니라 글자 단위로 잘린 뒤 `...`로 줄여 보입니다.
- 폰트 때문에 펌웨어가 1.4 MB → 2.0 MB가 되어, 앱 파티션을 4 MB 플래시 끝까지(`partitions.csv`, 3.9 MB) 늘렸습니다. NVS 위치는 그대로라 저장된 AP와 상태는 유지됩니다.

#### 한글 폰트 다시 만들기

`main/fonts/font_kr_{14,18}.{c,bin}`은 생성된 파일입니다. 글자 집합이나 크기를 바꾸려면 [Noto Sans KR](https://github.com/notofonts/noto-cjk)(`Sans/SubsetOTF/KR/NotoSansKR-Regular.otf`)을 받아서 다시 만드세요. `freetype-py`가 필요합니다.

```bash
python3 tools/make_kr_font.py ~/Downloads/NotoSansKR-Regular.otf
```

폰트 라이선스는 SIL OFL 1.1이고 `main/fonts/OFL.txt`에 있습니다.

### 자동 밝기

보드의 광센서(IO34)로 방 밝기를 읽어서 백라이트를 조절합니다. 밝을수록 센서 전압이 낮아집니다.

- 센서 값이 `REMOTE_LDR_BRIGHT_MV`(300 mV) 이하이면 최대 밝기(`REMOTE_BACKLIGHT_PCT`, 70%), `REMOTE_LDR_DARK_MV`(1200 mV) 이상이면 최소 밝기(`REMOTE_BACKLIGHT_MIN_PCT`, 15%)이고, 그 사이는 직선으로 이어집니다.
- 켤 때는 백라이트를 켜기 전에 센서를 읽어 바로 그 밝기로 시작합니다. 켜진 뒤에는 0.1초마다 읽어서 한 번에 최대 2%씩 천천히 따라갑니다(그림자가 지나갈 때 깜빡이지 않게).
- 설정 화면의 `Light` 줄에 현재 센서 값(mV)과 선택된 밝기(%)가 나옵니다. 밝은 사무실에서 약 140 mV를 읽었습니다. 집 거실과 어두운 방에서 이 값을 보고 두 기준값을 조정하세요.
- 끄려면 `CONFIG_REMOTE_AUTO_BRIGHTNESS=n`(항상 `REMOTE_BACKLIGHT_PCT`)으로 설정합니다.

### 설정 화면 (⚙)

상태줄 오른쪽의 톱니바퀴를 누르면 열립니다.

```
⚙  SETTINGS
Wi-Fi     Redmi_xxxx
IP        192.168.0.60
Signal    -55 dBm, ch 6
Pi        192.168.0.50:8080
Battery   3.92 V
Light     140 mV -> 70%
Firmware  <git 버전>
Built     <빌드 날짜/시각>

RESET forgets the saved Wi-Fi AP
and the last Pi state.
[ RESTART ]  [  RESET  ]
[        ◀  BACK       ]
```

- **RESTART**: 마지막 상태를 저장하고 재부팅합니다.
- **RESET**: 한 번 누르면 빨간 `TAP AGAIN`으로 바뀌고, 3초 안에 한 번 더 누르면 실행됩니다. NVS에 저장된 **AP(채널/BSSID)와 마지막 Pi 상태**를 지우고 재부팅합니다. 공유기를 바꿨거나 빠른 연결이 계속 실패할 때 씁니다. 다음 부팅은 전체 스캔으로 연결하므로 평소보다 조금 늦습니다.
- RESET은 펌웨어에 빌드된 SSID/비밀번호/Pi 주소는 지우지 않습니다. 그 값을 바꾸려면 `sdkconfig.secrets`를 고치고 다시 빌드하세요.
- 화면 글자는 영어 폰트라서 SSID에 한글이 있으면 네모로 보입니다.

### 물리 입력

- **BOOT 키(IO0)**: 짧게 누르면 뮤트 전환(화면이 꺼져 있으면 켜기만 함), **1.5초 길게 누르면 전원 끄기**. 전원을 넣는 순간 이 키를 누르고 있으면 ESP32가 다운로드 모드로 들어가니 주의하세요.
- **엔코더**(선택): 한 칸에 1 dB. 화면이 꺼져 있을 때 첫 회전은 화면만 켭니다.
- 꺼진 화면을 터치하면 화면만 켜지고, 그 터치는 버튼으로 처리되지 않습니다.

## 동작 방식

### 화면 속도

같은 화면을 더 빨리 그리도록 다음을 조정했습니다. 전체 화면을 다시 그리는 시간(스와이프 한 프레임에 해당)은 실기에서 `REMOTE_PERF_LOG`로 쟀습니다.

| 단계 | 전체 화면 다시 그리기 |
|---|---|
| 처음(SPI3 24 MHz, 그리기 버퍼 40줄, 플래시 DIO) | 54 ms (약 18 fps) |
| SPI2 IO_MUX 핀 + 80 MHz | 35 ms |
| 그리기 버퍼 80줄 × 2 (38 KB씩) | 28 ms |
| 플래시 QIO | **22 ms (약 45 fps)** |

- 이제는 SPI 전송(80 MHz에서 16 ms)보다 CPU가 그리는 시간이 병목입니다.
- 80 MHz는 ST7789 사양(약 62 MHz)보다 높지만, 이 보드에서는 스와이프할 때를 포함해 화면이 깨끗하게 나오는 것을 눈으로 확인했습니다. 다른 보드에서 노이즈가 보이면 40 MHz로 낮추세요.
- LVGL 화면 갱신과 터치 읽기 주기를 33 ms에서 **16 ms**로 줄였습니다(`CONFIG_LV_DEF_REFR_PERIOD`). 버튼을 누르면 다음 갱신 주기를 기다리지 않고 바로 다시 그립니다.
- LVGL 그리기 코드를 IRAM에 두는 옵션은 ESP32의 IRAM(128 KB)을 76 KB 넘겨서 쓰지 않았습니다.
- 버퍼를 늘린 뒤에도 내부 힙은 약 112 KB(가장 큰 블록 73 KB) 남습니다.

### 빠른 시작

1. NVS에서 **마지막으로 받은 상태**를 읽습니다.
2. Wi‑Fi를 코어 0에서 백그라운드로 시작합니다. 저장된 **채널과 BSSID로 스캔 없이** 연결하고, **정적 IP**면 DHCP를 기다리지 않습니다.
3. 그동안 코어 1에서 화면을 초기화하고, 마지막 상태로 첫 프레임을 그린 **뒤에** 백라이트를 켭니다(초기화 중 깨진 화면이 보이지 않게).
4. 연결 전에 누른 조작은 대기열에 모았다가 Pi가 응답하면 보냅니다. 화면에는 누른 결과가 즉시 반영됩니다.
5. 저장된 AP로 1.5초 안에 연결되지 않으면(공유기 채널 변경 등) 전체 스캔으로 다시 연결하고, 새 채널/BSSID를 저장합니다.

목표는 버튼을 누른 뒤 0.6–1초 안에 조작 가능한 상태입니다. 전원 인가부터 첫 화면까지 걸린 시간은 시리얼 로그의 `screen up at … ms`에, Wi‑Fi 연결 시간은 `got IP … after … ms`(DHCP일 때)에 찍힙니다. 실기에서 `screen up`은 앱 시작 후 약 0.3–0.4초였습니다(속도 개선 후 349 ms). 부트로더를 포함한 전원 인가부터의 시간과 Wi‑Fi 연결 시간은 아직 재지 않았습니다.

### 대기열과 전송

- 볼륨은 **변화량을 합산**해서 `{"delta": …}`로 보냅니다(오프라인일 때 +3을 눌렀다면 실제 볼륨에서 +3).
- 뮤트·나이트·5.1/2.0·Up-MixWow는 `"toggle"` 대신 **화면에서 누른 결과 값**(`{"mute": true}` 등)을 보냅니다. 캐시된 상태가 실제와 달랐거나 응답 전에 두 번 눌렀더라도, 결과가 화면에 보인 대로 됩니다. `web.py`의 `/api/mute`와 `/api/upmix`는 `"toggle"`과 true/false를 모두 받고, `/api/night`는 원래 true/false만 받습니다.
- 사용하는 API: `GET /api/status`, `POST /api/volume`, `/api/mute`, `/api/night`, `/api/config {"output_mode"}`, `/api/upmix {"enabled"}`, `/api/channel {"channel", "delta", "mute"}`.
- 전송이 실패하면(Pi 꺼짐 등) 대기열에 다시 넣고 0.5초 뒤 재시도합니다. Pi가 4xx로 거부한 요청은 버립니다.

### 자동 꺼짐

- 입력 없이 `SCREEN_OFF_S`가 지나면 → 상태를 NVS에 저장하고, 백라이트를 끄고, 패널을 슬립시키고, 상태 폴링을 멈춥니다(Wi‑Fi 연결은 유지).
- 입력 없이 `POWER_OFF_S`가 지나거나 키를 길게 누르면 → 남은 조작을 최대 3초 동안 마저 보내고, 상태를 저장한 뒤 **OFF 핀을 HIGH**로 올려 Pololu 스위치가 전원을 끊게 합니다.
  - 0.5초 뒤에도 살아 있으면(USB 전원이거나 스위치가 없는 경우) OFF 핀을 다시 LOW로 내리고 **딥슬립**에 들어갑니다. 키(IO0)로 깨어나고, 터치 INT 선이 HIGH로 대기 중이면 터치로도 깨어납니다.
- NVS 쓰기는 값이 바뀌었을 때만 합니다(전원을 끌 때마다 플래시를 쓰지 않음).

## 검증 안 된 부분

실제 보드가 없어서 아래는 모두 **추정이거나 제조사 예제를 따른 것**입니다. 처음 플래시할 때 확인할 순서이기도 합니다.

1. 화면 초기화(ST7789, 색 반전, RGB 순서, 24 MHz) — 제조사 예제와 같은 설정이지만 IDF에서 직접 돌려 보지 않았습니다.
2. 터치 좌표 — 방향은 실기에서 맞았습니다. 다만 화면 좌우 끝 근처를 누르면 x가 0–5 / 238로 읽혀서 가장자리 버튼(볼륨 −/+, 채널 이름, 채널 +) 바로 바깥에 떨어졌습니다. 그래서 그 버튼들은 모양은 그대로 두고 터치 영역만 화면 끝까지(6–8 px) 넓혔습니다.
3. 시작 시간(목표 0.6–1초)과 저장된 채널/BSSID로 빠르게 연결되는지.
4. Pololu OFF 동작, USB와 배터리를 함께 연결했을 때의 역류(위 경고).
5. 딥슬립 중 CST816D 터치로 깨어나는지(컨트롤러가 자체 절전에 들어가면 INT를 내지 않을 수 있음). 키(IO0)로 깨어나는 것은 ESP32 사양상 가능합니다.
6. IO39 분압기를 달았을 때의 배터리 ADC 값(분압비, ADC 보정).
7. 엔코더 방향과 한 칸당 카운트 수.
8. 자동 밝기 기준값(사무실에서 140 mV만 측정). 스와이프 페이지 전환, 채널 페이지, 손으로 가렸을 때 밝기가 줄어드는 것, 설정 화면 터치와 RESET은 실기에서 확인했습니다.
9. 실제 Wi‑Fi에서 Pi로 보내는 POST(볼륨/뮤트 등). 요청 본문은 `web.py` 코드와 대조했고, 실행 중인 Pi에는 상태 GET만 했습니다(라이브 설정은 바꾸지 않음).
10. Home Assistant: 실제 집 HA로 확인한 것은 블라인드 열기/닫기(움직이는 중 방향 전환 포함, 로그와 HA 기록), 재생/일시정지 카드 탭(로그 HTTP 200), 지금 재생 중 한글 제목 표시와 거실 온도·습도·이슬점 줄(화면)입니다. 스위치 토글은 화면으로만 확인했고 로그로는 확인하지 않았습니다.

## 나중에 붙일 것: 지금 재생 중(Spotify/AirPlay)

지금 구조는 Pi 상태 하나(`remote_state_t`)를 받아 그리는 방식입니다. 소스/지금 재생 중을 붙이려면:

- Pi 쪽에 `/api/nowplaying` 같은 엔드포인트(소스 이름, 제목/아티스트, 재생/일시정지)를 추가하거나 `/api/status`에 `source` 객체를 넣습니다.
- 리모컨은 `api_parse.c`에서 그 필드를 읽어 `remote_state_t`에 추가하고, 포맷 배지 아래 줄(지금은 비트레이트/지연)을 제목 표시로 바꾸거나 좌우로 넘기는 두 번째 화면을 만듭니다.
- 재생/다음 곡 버튼은 지금의 대기열 구조(`net.c`의 `actions_t`)에 항목을 하나 추가하면 됩니다.

## 파일

| 파일 | 내용 |
|---|---|
| `main/main.c` | 시작 순서, 자동 꺼짐, 키·엔코더, 배터리, 자동 밝기 |
| `main/display.c` | ST7789 + CST816D + LVGL 연결 |
| `main/ui.c` | 화면 구성과 갱신, 스와이프 페이지(메인/채널/HA), 설정 화면(RESTART/RESET) |
| `main/net.c` | Wi‑Fi 빠른 연결, HTTP, 대기열, NVS 캐시 |
| `main/api_parse.c` | Pi API JSON 해석(호스트 테스트 대상) |
| `main/ha.c` | Home Assistant 서비스 호출과 상태 폴링(별도 작업) |
| `main/ha_parse.c` | HA 버튼 설정·상태 JSON 해석(호스트 테스트 대상) |
| `main/fonts/` | HA 페이지용 한글 폰트(생성 파일)와 OFL 라이선스 |
| `tools/make_kr_font.py` | 한글 폰트 생성기(freetype → LVGL 형식) |
| `partitions.csv` | 앱 파티션 3.9 MB(한글 폰트 때문) |
| `main/board.h` | 보드에 고정된 핀 |
| `main/Kconfig.projbuild` | 설정 항목(`idf.py menuconfig` → DSP remote) |
| `test/` | 호스트 테스트 |

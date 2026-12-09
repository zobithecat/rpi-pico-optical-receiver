# Software-Defined AV Receiver

> 광 입력과 앰프를 빼면 신호 해석, 디코드, EQ, 업믹스, 룸 코렉션까지 전부 소프트웨어로 하는 AV 리시버

TV의 광출력(S/PDIF)을 받아 **Dolby Digital, DTS, PCM을 디코드하고 6채널로 내보내는 DIY 5.1 홈시어터 프로세서**입니다. 광 신호는 Raspberry Pi Pico 2가 PIO로 직접 풀거나, 6채널 DAC인 ESI MAYA U5의 광입력으로 받습니다. Raspberry Pi 5가 디코드와 DSP, 클록 드리프트 보정, 휴대폰 마이크 룸 코렉션을 맡습니다. 조작은 휴대폰 웹 화면으로 합니다.

<p align="center">
  <img src="docs/images/dashboard.png" width="32%" alt="컨트롤 화면: 입력 포맷, 마스터 볼륨, Up-MixWow">
  <img src="docs/images/report.png" width="32%" alt="녹음 분석 보고서: 6채널 응답 비교">
  <img src="docs/images/room-align.png" width="32%" alt="스피커 정렬: 도착 시간, 극성, 서브 위상">
</p>

## 무엇을 하나요

- **광입력 수신:** 두 가지 중 하나로 받습니다.
  - **MAYA U5 광입력:** 사운드카드가 받은 S/PDIF를 ALSA 캡처로 그대로 읽습니다. 추가 부품이 없습니다.
  - **Pico 2 + TORX147L:** Pico 2가 수광 모듈의 BMC 신호를 PIO와 DMA로 직접 디코드해 USB로 보냅니다. S/PDIF 수신 칩이 없습니다.
- **디코드:** Pi 5가 IEC 61937 버스트를 찾아 Dolby Digital(AC-3)과 DTS를 풀고, 일반 PCM 2.0은 그대로 통과시킵니다. 포맷이 바뀌면 자동으로 따라갑니다.
- **클록 드리프트 보정:** TV와 사운드카드의 클록 차이를 FIFO 수위로 재서 가변 비율 리샘플러로 맞춥니다. 끊김이나 늘어짐 없이 계속 재생됩니다.
- **6채널 DSP:** 베이스 매니지먼트, 채널별 레벨·딜레이·극성·PEQ, 20밴드 GEQ, 마스터 볼륨, 리미터가 들어 있습니다.
- **Up-MixWow:** 스테레오 음악을 5개 스피커로 펼치는 업믹서입니다. 진짜 5.1 소스가 들어오면 자동으로 비켜 줍니다.
- **룸 코렉션:** 휴대폰 브라우저 마이크로 스피커 정렬(도착 시간, 극성, 서브 위상)과 주파수 응답을 재고, 채널별 PEQ를 제안해 버튼으로 적용합니다.
- **웹 제어:** 휴대폰에 맞춘 컨트롤 화면과 JSON API를 제공합니다. Home Assistant 같은 도구에서도 부를 수 있습니다.

## 신호 흐름

```mermaid
flowchart TB
  ATV[Apple TV] -->|HDMI| TV
  TV -->|광 S/PDIF| MAYAIN["MAYA U5 광입력<br/>ALSA 캡처"]
  MAYAIN -->|"USB 오디오<br/>16비트 워드"| PARSE
  TV -.->|"또는 광 S/PDIF"| TORX[TORX147L]
  TORX -.-> PICO["Pico 2<br/>PIO + DMA BMC 디코드"]
  PICO -.->|"USB CDC<br/>IEC 60958 워드"| PARSE
  subgraph PI[Raspberry Pi 5]
    PARSE["IEC 61937 파서<br/>AC-3 / DTS / PCM"] --> DEC["PyAV 디코드"]
    DEC --> FIFO["FIFO + 드리프트 보정<br/>가변 비율 리샘플러"]
    FIFO --> DSP["DSP<br/>Up-MixWow → 베이스 매니지먼트<br/>→ 레벨·딜레이·PEQ → GEQ<br/>→ 볼륨 → 리미터"]
  end
  DSP -->|"USB 오디오<br/>6ch 24-bit"| MAYA["ESI MAYA U5<br/>6채널 DAC"]
  MAYA --> AMP["TPA3116 6채널<br/>클래스 D 앰프"]
  AMP --> SPK["5.1 스피커"]
  PHONE["휴대폰 브라우저"] <-->|"HTTP 8080 / HTTPS 8443"| DSP
```

## 하드웨어

| 부품 | 역할 | 비고 |
|---|---|---|
| Toshiba TORX147L | 광 수신 모듈 (Pico 입력을 쓸 때) | 3.3 V 구동. 데이터시트 권장 디커플링(VCC 직렬 47 µH, 0.1 µF)은 아직 미장착 |
| Raspberry Pi Pico 2 (RP2350) | S/PDIF 디코드, USB 전송 (선택) | `clk_sys` 200 MHz, 펌웨어 v3.1 |
| Raspberry Pi 5 (1 GB) | 디코드, DSP, 웹 서버 | Debian 13, Python 3.13. 5 V 5 A 전원 권장 |
| ESI MAYA U5 | USB 6채널 DAC, 광입력 | ALSA `hw:CARD=U5`, 출력 S24_3LE 48 kHz, 광입력 캡처 S16_LE 2채널 |
| TPA3116 6채널 보드 | 파워 앰프 | 24 V, 입력은 10핀 헤더 |
| Yamaha TSS-10 | 5.1 스피커 | 위성 5개 + 우퍼 |

**TORX147L → Pico 2 배선**

| TORX147L | Pico 2 |
|---|---|
| 핀 1 Output | GP2 (물리 핀 4) |
| 핀 2 GND | GND (물리 핀 38) |
| 핀 3 VCC | 3V3(OUT) (물리 핀 36) |

Pico와 MAYA는 Pi 5의 서로 다른 USB 컨트롤러에 꽂습니다. 이렇게 하면 6채널 재생 중에도 Pico의 CDC 대역폭이 약 1 MB/s로 유지됩니다. Pi 3 A+에서는 허브를 공유해 174–192 KB/s에 막혔고, 그래서 Pi 5로 바꿨습니다.

## 기능 자세히

### 1. 광입력 수신

`--input` 옵션으로 고릅니다. 기본값 `auto`는 Pico가 꽂혀 있으면 Pico를, 없으면 MAYA 광입력을 씁니다. 컨트롤 화면 입력 카드에 지금 쓰는 입력이 나옵니다.

**MAYA U5 광입력 (`--input spdif`)**

MAYA의 녹음 입력을 `Spdif Rx`로 맞추고 2채널 16비트로 캡처합니다. 들어오는 데이터는 Pico가 보내던 것과 같은 형식이라 파서부터 뒤는 그대로 씁니다.

- **비트 투명성 실측:** Apple TV의 Dolby Digital 5.1(640 kbps)을 60초 캡처해 AC-3 프레임 1874개의 CRC를 직접 검사했고, 모두 맞았습니다. 24비트로 받아도 아래 8비트는 0이었습니다.
- **클록:** MAYA 캡처가 들어오는 S/PDIF 클록을 따라가서 샘플 빠짐이나 겹침이 없었습니다. 측정한 입력 속도가 44.1 kHz에 가까우면 그 속도로 다시 엽니다.
- **설정:** 캡처 장치는 `--capture-device`, 믹서 값은 `--capture-source`로 바꿉니다.

**Pico 2 + TORX147L (`--input pico`)**

TORX147L 출력을 GP2로 받아, PIO 프로그램이 BMC 셀의 길이(1T/2T/3T)를 재서 DMA 링에 넣습니다. core1이 프리앰블(B/M/W), 패리티, 192프레임 블록을 검사하며 서브프레임을 복원하고, core0이 USB CDC로 보냅니다.

- **비트 단위 검증:** AC-3와 DTS 스트림을 광으로 돌려 받은 결과가 원본과 비트 단위로 같았습니다.
- **진단 모드:** 신호가 없을 때나 모듈이 발진할 때의 상태를 구분해 보여 줍니다.

자세한 내용은 [`pico2_torx147l_diagnostic/README.md`](pico2_torx147l_diagnostic/README.md)에 있습니다.

### 2. 디코드와 드리프트 보정 (Pi 5)

- **파서:** IEC 61937 버스트(Pa/Pb 싱크, 데이터 타입, 길이)를 찾아 AC-3와 DTS를 꺼내고, 버스트가 없으면 PCM으로 판단합니다. 버스트를 본 뒤에는 두 주기(AC-3 기준 64 ms)만 비어도 PCM으로 넘어가서 전환이 빠릅니다.
- **드리프트 보정:** FIFO 목표 25 ms를 PI 제어기로 유지합니다. 64탭 Kaiser sinc 리샘플러가 비율을 매 블록 바꿉니다. 실제 TV에서 보정값은 수십~150 ppm 정도였고, ±300 ppm을 일부러 넣은 시험도 통과했습니다.
- **전환 잡음 처리:** 소리가 멈출 때 남은 프레임은 바로 페이드아웃합니다. 다시 시작할 때는 디코더를 새로 만들고, Apple TV → TV 경로의 인코더가 붙잡아 두었다가 내보내는 이전 영상의 끝 프레임을 버립니다. 그래서 영상을 바꿀 때 이전 소리가 "틱" 하고 끼어들지 않습니다.
- **지연:** Pi 안에서 약 47 ms입니다(FIFO 25 ms, ALSA 5 ms × 4).

### 3. DSP

처리 순서는 다음과 같습니다.

1. **Up-MixWow** (선택, 아래 참고)
2. **베이스 매니지먼트:** 위성 채널은 LR4 하이패스, 저역 합과 LFE는 서브로 보냅니다. 크로스오버 합은 평탄합니다(단위 테스트에서 편차 0.000 dB).
3. **채널별 보정:** 레벨, 극성 반전, 딜레이(0–50 ms), PEQ(peak, shelf, low/high-pass)
4. **20밴드 그래픽 EQ:** 반옥타브 간격 25 Hz–18 kHz, 모든 채널 공용
5. **마스터 볼륨, 뮤트:** 50 ms 램프로 지퍼 잡음이 없습니다.
6. **리미터:** 채널별 피크 리미터(−1 dBFS)와 최종 클리핑 방지

그 밖에 2채널 앰프용 다운믹스 모드, AC-3 나이트 모드(다이내믹 레인지 압축), 채널별 핑크 노이즈 테스트가 있습니다. 설정은 `~/.config/spdif-pipeline/dsp.json`에 저장되고, 파일을 직접 고쳐도 1초 안에 반영됩니다.

### 4. Up-MixWow

스테레오를 미드와 사이드로 나눠 다섯 스피커로 펼칩니다. SRS WOW와 비슷한 느낌을 낸 자체 구현입니다.

| 조절 | 하는 일 |
|---|---|
| 넓이 | 사이드 성분과 고역 공간감을 키워 앞쪽 스테레오를 넓힙니다 |
| 센터 포커스 | L/R 상관도만큼 보컬 대역을 센터로 모읍니다. 한쪽으로 몰린 소리는 옮기지 않습니다 |
| 베이스 | 40–110 Hz의 배음을 만들어 작은 스피커에서도 저음이 느껴지게 합니다 |
| 리어 지연·레벨 | 사이드 성분을 리어로 보냅니다. 지연 0–50 ms, RR은 2.3 ms 더 늦고 극성이 반대라 소리가 퍼집니다 |

센터나 리어 채널에 −70 dBFS를 넘는 소리가 있으면 진짜 5.1 소스로 보고 0.2초 안에 원본으로 돌아갑니다.

### 5. 웹 제어

<p align="center">
  <img src="docs/images/dashboard.png" width="45%" alt="컨트롤 화면 위쪽">
  <img src="docs/images/dashboard-eq.png" width="45%" alt="그래픽 EQ와 스피커 설정">
</p>

`http://<Pi 주소>:8080`에서 열립니다. 입력 포맷 배지(Dolby Digital 5.1 / DTS / PCM 2.0), 지연, 버퍼, 드리프트 보정값을 실시간으로 보여 주고, 아래 기능을 조작할 수 있습니다.

- 볼륨, 뮤트, 나이트 모드, 5.1/2.0 전환
- Up-MixWow
- 채널 레벨, 20밴드 GEQ
- 크로스오버, 딜레이, 테스트 노이즈
- 출력 레벨: MAYA 아날로그 볼륨(−30..0 dB). 앰프에 맞춰 한 번 정해 두는 최대 출력입니다
- JSON 직접 편집

API 목록은 [`pi_pipeline/web.py`](pi_pipeline/web.py) 머리말에 있습니다. **인증이 없으니** 집 네트워크나 Tailscale 안에서만 쓰세요.

### 6. 룸 코렉션 (휴대폰 마이크)

<p align="center">
  <img src="docs/images/room-align.png" width="45%" alt="스피커 정렬 결과">
  <img src="docs/images/report-channel.png" width="45%" alt="채널별 분석과 제안 PEQ">
</p>

브라우저는 https에서만 마이크를 허용합니다. 그래서 처음 실행할 때 자체 서명 인증서를 만들어 `https://<Pi 주소>:8443/room`을 엽니다. 처음 한 번은 인증서 경고를 넘겨야 합니다.

| 측정 | 방법 | 결과 |
|---|---|---|
| **스피커 정렬** | 스피커마다 스윕을 샘플 단위로 정확한 간격으로 틀고, 폰의 원시 녹음과 상호상관합니다. 처음과 끝의 FL 신호로 폰과 사운드카드의 클록 차이를 보정합니다 | 도착 시간(ms, cm), 맞추는 딜레이, 극성(다수결), 크로스오버에서 서브와 메인의 위상차 |
| **주파수 응답** | 채널마다 핑크 노이즈를 틀고 20밴드로 잽니다 | 채널 레벨과 공용 GEQ 제안 |
| **채널별 직접 녹음** | 재생 채널과 폰 위치를 골라 녹음합니다. 원시 녹음이 Pi에 남습니다 | 240포인트 응답 그래프, −6 dB 대역, 피크와 딥, 채널별 PEQ 제안 |

- **보수적인 보정:** 폰 마이크는 측정용이 아니라 저역을 낮게 잽니다. 그래서 1/3옥타브로 부드럽게 한 큰 흐름만 고칩니다. 부스트는 +3 dB(100 Hz 아래 +2 dB)까지만 하고, 좁은 딥은 채우지 않습니다.
- **손댄 값 유지:** 손으로 넣은 PEQ와 채널 레벨은 건드리지 않습니다.
- **적용과 되돌리기:** 제안은 버튼을 눌러야 적용되고, 바로 전 값으로 한 번 되돌릴 수 있습니다.

## 실측 결과

| 항목 | 결과 |
|---|---|
| 광 라운드트립 (AC-3, DTS) | 원본과 비트 단위 일치 |
| MAYA 광입력 캡처 (Dolby Digital 5.1, 60초) | AC-3 프레임 1874개 모두 CRC 일치, 실사용 1분간 언더런·디코드 오류 0, 지연 약 47 ms |
| Pico → Pi 5 USB CDC | 약 1024 KB/s (MAYA 6채널 재생 중에도 유지) |
| 실시간 시험, 드리프트 ±300 ppm 주입 | 보정값이 주입값을 따라가고, 드롭아웃·xrun 0 |
| Pi 내부 지연 | 약 47 ms |
| DSP 부하 (Pi 5) | 전체 체인과 채널당 PEQ 5개 기준 실시간의 6배 이상, Up-MixWow 포함 약 5배 |
| 실제 사용 | Apple TV → TV 광출력으로 Dolby Digital 5.1 640 kbps와 PCM 2.0 재생 |

전체 시험 기록은 [`pico2_torx147l_diagnostic/records/VERIFICATION.md`](pico2_torx147l_diagnostic/records/VERIFICATION.md)에 있습니다.

## 설치

### Pico 2 펌웨어

Pico SDK 2.2.0과 Arm GNU Toolchain으로 빌드합니다.

```bash
cd pico2_torx147l_diagnostic
cmake -S . -B build -G Ninja -DPICO_BOARD=pico2
ninja -C build
picotool load -v -x -f build/pico2_torx147l_diagnostic.uf2
```

빌드된 펌웨어는 `pico2_torx147l_diagnostic/firmware/`에도 있습니다. BOOTSEL을 누른 채 USB를 꽂고 UF2를 복사해도 됩니다.

### Raspberry Pi 5

Debian 13 (trixie) 기준입니다.

```bash
sudo apt install python3-numpy python3-scipy python3-av python3-alsaaudio
scp -r pi_pipeline pi@<Pi 주소>:~/
```

Pi에서 실행합니다.

```bash
mkdir -p ~/.config/wireplumber/wireplumber.conf.d
cp ~/pi_pipeline/deploy/51-disable-maya.conf ~/.config/wireplumber/wireplumber.conf.d/
sudo sh ~/pi_pipeline/deploy/install.sh
```

- **PipeWire 제외:** WirePlumber 규칙이 MAYA를 PipeWire에서 빼서, 파이프라인이 단독으로 쓰게 합니다.
- **서비스:** `install.sh`가 `spdif-pipeline` 서비스를 실시간 우선순위(SCHED_FIFO 40)로 등록하고, 부팅 때 자동으로 실행합니다.
- **sudoers (선택):** `deploy/sudoers-spdif-pipeline`을 넣으면 비밀번호 없이 이 서비스만 시작, 정지, 재시작할 수 있습니다.

운영과 옵션은 [`pi_pipeline/README.md`](pi_pipeline/README.md)를 보세요.

### 시험

```bash
cd pi_pipeline
python3 tests/test_dsp.py
python3 tests/test_room.py
python3 tests/test_resampler.py
python3 tests/test_decoder_gap.py   # Pi에서 (PyAV, pyalsaaudio 필요)
python3 tests/test_capture_input.py # Pi에서 (PyAV 필요, 가짜 캡처 장치 사용)
```

## 폴더 구조

```text
.
├── pico2_torx147l_diagnostic/   Pico 2 펌웨어 (PIO BMC 디코더, USB 스트리머, 진단)
│   ├── src/                     main.c, bmc_runlen.pio, spdif_stream.c, spdif_analyze.c
│   ├── firmware/                빌드된 UF2
│   ├── tools/                   라운드트립, USB 처리량, 시리얼 도구
│   └── records/                 시험 기록
├── pi_pipeline/                 Pi 5 데몬
│   ├── pipeline.py              입력, 디코드, 드리프트 보정, ALSA 출력
│   ├── iec61937.py              버스트 파서
│   ├── resampler.py, drift.py   가변 비율 리샘플러, PI 제어기
│   ├── dsp.py                   DSP 체인, Up-MixWow
│   ├── web.py                   컨트롤 화면과 API
│   ├── room.py, room_report.py  룸 코렉션과 분석 보고서
│   ├── deploy/                  systemd, WirePlumber, sudoers
│   └── tests/
└── docs/images/                 README 화면
```

## 한계와 주의

- **포맷:** 광 S/PDIF는 Dolby TrueHD, Atmos, DTS-HD MA를 실어 나르지 못합니다. Dolby Digital 5.1과 DTS 코어까지이고, PCM은 2채널까지입니다.
- **AV 싱크:** Pi 지연 약 47 ms에 TV 쪽 지연이 더해져, 측정상 소리가 화면보다 약 150 ms 늦었습니다. HDMI 오디오 추출기로 TV를 건너뛰는 방법을 검토 중입니다.
- **MAYA 광입력:** DTS는 아직 MAYA 입력으로 재 보지 않았습니다. 광케이블이 빠졌을 때 MAYA가 무엇을 보내는지 확인하지 않아서, 이 입력에서는 "신호 없음" 표시가 나오지 않습니다.
- **TORX147L 디커플링:** 데이터시트 권장 부품(47 µH, 0.1 µF)을 달지 않았습니다. 무신호일 때 발진한 기록이 있으니 다는 걸 권합니다.
- **보안:** 웹 API에 인증이 없습니다. 신뢰하는 네트워크에서만 여세요.
- **룸 코렉션:** 폰 마이크로 재기 때문에 한 지점의 대략적인 보정입니다. 측정용 USB 마이크(예: miniDSP UMIK-1) 지원은 아직 없습니다.

# Pico 2 + TORX147L 광입력 진단 및 S/PDIF 스트리머 (v3)

Raspberry Pi Pico 2(RP2350)에 연결한 Toshiba TORX147L 광수신 모듈의 출력을 다루는 펌웨어입니다. 두 가지 모드가 있습니다.

- **진단 모드(기본):** 고정 샘플링으로 신호를 수집해, 그 신호가 실제 S/PDIF인지 구조적으로 검증합니다.
- **스트림 모드(`s`):** S/PDIF를 연속으로 디코드해 USB로 원본 16비트 워드를 보냅니다. 최종 목표는 Dolby Digital 5.1 / DTS 광입력을 Raspberry Pi 3로 넘겨 디코드하는 파이프라인입니다.

버전 이력:
- **v1(GPIO IRQ 카운트):** 초당 약 41만 콜백에서 포화돼, 케이블이 없을 때의 활동과 실제 S/PDIF를 구분할 수 없었습니다.
- **v2:** PIO + DMA 스냅샷 진단으로 바꿨습니다.
- **v3:** 연속 스트림 모드를 추가했습니다.

## 배선 (TORX147L 신호명 기준)

| TORX147L | Pico 2 |
|---|---|
| Pin 1 Output | GP2 (물리 핀 4) |
| Pin 2 GND | GND (물리 핀 38) |
| Pin 3 VCC | 3V3(OUT) (물리 핀 36) |

데이터시트(Toshiba TORX147L(F,T), 2005-06-20판)에서 확인한 내용:
- **VCC:** 권장 2.7 / 3.0 / 3.6 V(최소/표준/최대), 절대 최대 4.5 V. 3.3 V는 사양 안입니다.
- **핀 번호:** 1 = Output, 2 = GND, 3 = Vcc. 바닥면에서 보고 광커넥터 삽입구를 위로 두면 왼쪽부터 3, 2, 1 순서이고 간격은 2.54 mm입니다.
- **권장 회로:** VCC에 47 µH 직렬 인덕터, pin 3–pin 2 사이 0.1 µF를 핀에서 7 mm 이내에 배치. 현재 보드에는 **둘 다 미장착**입니다(2026-10-22 확인). 장착을 권장합니다.
- **전송 속도:** 0.1–15 Mb/s NRZ, 바이페이즈 최대 7.5 Mb/s. 48 kHz S/PDIF(AC-3/DTS 포함)는 6.144 Mbaud이므로 범위 안이고, 96 kHz(12.288 Mbaud)는 사양 밖입니다.
- **무신호 출력:** "non-modulated signal(all high/low)이 입력되면 출력이 불안정"하다고 명시돼 있습니다. 빛이 없거나 변조되지 않은 빛에서 출력이 정의되지 않습니다.
- **출력 단락 주의:** Low일 때 VCC로, High일 때 GND로 단락하면 내부 IC가 손상될 수 있습니다. 배선을 바꿀 때는 USB 전원을 먼저 끄세요.

## 클록

clk_sys는 **200 MHz**입니다(`SYS_CLOCK_KHZ`). 150 MHz에서는 AC-3 스트림을 디코드할 때 core1이 88% 바빠서 DTS를 감당할 여유가 없었습니다. USB는 별도 PLL을 쓰므로 영향이 없습니다.

## 진단 모드

1. **수집:** PIO가 `in pins, 1` 한 명령으로 GP2를 clk_sys마다 샘플링합니다(200 MHz, **5 ns 분해능**). 32샘플마다 autopush하고, DMA가 2,097,152샘플(**10.49 ms 연속 창**, 256 KiB)을 RAM에 저장합니다.
2. **overflow 감지:** PIO `FDEBUG.RXSTALL`로 RX FIFO가 가득 차 샘플이 밀렸는지 확인합니다. 발생하면 `CAPTURE OVERFLOW`로 표시하고 판정하지 않습니다.
3. **분석:** 1초마다 한 번 수집하고, 창 하나를 다음 순서로 분석합니다.
   - **런 길이 히스토그램:** 에지 사이 간격의 분포를 만듭니다.
   - **BMC 셀 길이 T 추정:** p99 런 길이를 3T 클러스터로 보고 T를 정한 뒤, 1T/2T/3T로 분류된 모든 런으로 T를 다시 계산합니다.
   - **서브프레임 디코드:** 프리앰블 B(3,1,1,3), M(3,3,1,1), W(3,2,1,2)를 찾고, 데이터 28비트를 읽고, 짝수 패리티를 검사합니다. 동기를 잡기 전의 프리앰블 불일치는 정렬 과정이므로 오류로 세지 않습니다.
   - **구조 검사:** (B|M) → W 교대 순서와 B 간격 192프레임을 확인하고, 채널 A의 채널 상태 192비트를 수집합니다.
   - **오디오 레벨:** 채널별 24비트 피크(dBFS)와 V 비트를 기록합니다.
4. **판정:**

   | 표시 | 조건 |
   |---|---|
   | `NO SIGNAL` | 창 안에 에지 0 (HIGH 고정 또는 LOW 고정 표시) |
   | `INPUT ACTIVITY` | 에지는 있지만 S/PDIF로 해석되지 않음 (이유 표시) |
   | `S/PDIF WITH ERRORS` | S/PDIF 구조는 있으나 동기 이후 오류가 있음 |
   | `VALID S/PDIF` | 표준 fs ±2% 이내, 동기 이후 패리티·비트·프리앰블·순서 오류 0, 커버리지 ≥ 95%, B ≥ 2개, 192프레임 블록 확인 |
   | `CAPTURE OVERFLOW` | 수집이 연속적이지 않음 |

   v1의 `SPDIF ACTIVITY` 문구는 더 이상 없습니다. 단순 에지 활동은 `INPUT ACTIVITY`로만 표시합니다.

5. **멈춤 진단:**
   - 하드웨어 워치독(4 s)이 걸려 있습니다. 메인 루프가 멈추면 칩이 재부팅되고, 다음 부팅 때 `!! WATCHDOG RESET: ... stage '...'`를 출력합니다.
   - 온보드 LED가 캡처마다 토글됩니다.

### 해상도와 한계

- **시간 분해능:** 1샘플 = 5 ns이고, 에지 위치 양자화 오차는 ±1샘플입니다. PIO 입력 동기화기(2 클록)는 고정 지연이라 간격에는 영향이 없습니다.
- **짧은 펄스:** 1샘플보다 짧은 펄스는 놓칠 수 있습니다. 매우 빠른 진동은 엘리어싱될 수 있어서, 표시되는 주파수는 하한으로만 읽어야 합니다.
- **분석 범위:** 창은 1초 중 약 1%입니다. 창과 창 사이 구간은 보지 않습니다. 연속 검증은 스트림 모드에서 합니다.
- **32 kHz:** 10.49 ms 창에는 B가 2개 들어오지 않을 수 있어서, 블록이 있어도 `VALID` 대신 `WITH ERRORS (no complete block)`로 표시될 수 있습니다.
- **채널 상태 fs 코드:** IEC 60958-3 consumer 표(bit 24–27)에 따라 해석합니다. 1차 판정 근거는 측정한 타이밍입니다.

## 스트림 모드 (v3)

```
TORX147L → GP2 → PIO bmc_runlen (런마다 5비트 길이 코드)
         → DMA 32 KiB 링 (자기 재트리거, 랩 IRQ로 누적 위치 계산)
         → core1: spdif_stream 디코더 → 프레임 링 (16384 프레임, 약 341 ms)
         → core0: USB CDC로 raw s16le 스테레오 (프레임당 uint32 = 워드 A | 워드 B << 16)
```

1. **시작(`s`):** 진단 캡처로 셀 길이 T를 잰 뒤, PIO 클록을 **셀 하나 = 8 PIO 사이클**이 되도록 맞춥니다(48 kHz에서 clkdiv 4.07). S/PDIF를 찾지 못하면 `STREAM FAIL: ...`을 출력합니다.
2. **런 측정(`src/bmc_runlen.pio`, 11명령):** 레벨이 유지되는 동안 2사이클 루프로 X를 줄이고, 에지에서 남은 값을 push합니다. 실제 에지마다 다시 동기화하므로 오차가 누적되지 않습니다. 1T/2T/3T는 각각 반복 2–3 / 6–7 / 10–11회이고, 분류 경계가 그 중간이라 약 ±0.5셀까지 허용합니다.
3. **디코드(`src/spdif_stream.c`, SRAM에서 실행):** 런마다 셀 단위 전이 비트를 64비트 누산기에 넣습니다(`acc = acc << k | 1`). 64셀이 모이면 다음을 한 번에 처리합니다.
   - 프리앰블 8비트 패턴 비교: B=0x39, M=0x27, W=0x2d
   - 비트 경계 전이 검사
   - 데이터 28비트 압축과 RBIT
   - 패리티 검사
   - A/W 페어링 후 출력: 슬롯 12–27, 즉 24비트 슬롯의 상위 16비트를 내보냅니다. IEC 61937과 16비트 PCM이 이 위치에 있습니다.
4. **전송:** `tud_cdc_write_available()` 안에서만 쓰므로 부분 기록으로 정렬이 깨지지 않습니다. CDC 버퍼는 TX 8 KiB, RX 1 KiB, EP 512 B입니다(RX ≥ EP여야 OUT이 동작합니다).
5. **종료(`x`):** 다음 통계를 한 줄로 출력합니다.
   ```
   STREAM END ... frames parity_err bit_err pre_err sync_loss seq_err frame_overruns run_overruns pio_rxstall core1_busy
   ```
   `run_overruns`는 core1이 DMA 링에 따라잡힌 횟수이고, 그 경우 재동기화합니다. `frame_overruns`는 USB가 프레임 링을 비우지 못해 버린 프레임 수입니다.

스트림 출력은 `ffmpeg -f spdif -i capture.raw ...`로 바로 풀 수 있습니다. ffmpeg의 IEC 61937 디먹서가 AC-3/DTS 등을 꺼냅니다.

## AC-3 / DTS 라운드트립

```bash
tools/make_test_streams.sh                                   # 5.1 소스 → orig.ac3 / orig.dts → IEC 61937 wrap
python3 tools/roundtrip.py --play roundtrip/ac3_spdif.raw --orig roundtrip/orig.ac3 --seconds 10 --out roundtrip/cap_ac3.raw
python3 tools/roundtrip.py --play roundtrip/dts_spdif.raw --orig roundtrip/orig.dts --seconds 10 --out roundtrip/cap_dts.raw
ffmpeg -f spdif -i roundtrip/cap_ac3.raw -c:a pcm_s16le dec_ac3.wav   # 5.1 디코드 (RPi3에서 할 일)
```

`roundtrip.py`는 macOS 오디오 장치(기본 `MAYA`)로 재생하면서 Pico 스트림을 받고, 두 가지를 비교합니다.
- **워드 단위:** 캡처를 재생 파일의 연속 구간과 1:1로 비교합니다.
- **코덱 단위:** `framemd5`로 다시 푼 패킷을 원본 패킷 순서와 비교합니다.

macOS에서 MAYA U5의 볼륨 슬라이더는 광출력 데이터에 영향을 주지 않았습니다(0 dB와 −9 dB에서 동일). 그래도 IEC 61937을 재생하면 아날로그 출력에서는 큰 노이즈가 나오므로, 테스트 중에는 볼륨을 최소로 두세요.

## USB 시리얼

| 명령 | 동작 |
|---|---|
| `h` | 마지막 진단 캡처의 런 길이 히스토그램 |
| `p` | 주기적 진단 캡처 일시정지 / 재개 |
| `s` | 스트림 시작 (`STREAM START ...\n` 다음부터 바이너리) |
| `x` | 스트림 종료 (`\nSTREAM END ...\n`) |

진단 출력 예 (재생 중):

```
#171 VALID S/PDIF | BMC 1T/2T/3T, B/M/W preambles, parity, 192-frame blocks OK
  bmc: T=162.75 ns -> fs=48001.9 Hz (std 48000, +41 ppm) | 1T=44.9% 2T=51.4% 3T=3.7% bad=0.00% marginal(>0.25T)=0.00%
  frames: subframes=1341 B=3 M=668 W=670 coverage=99.9% | parity_err=0 bit_err=0 pre_err=0 sync_loss=0 seq_err=0 block192 ok=2 bad=0
  audio: peakA=-51.0 dBFS peakB=-51.0 dBFS nonzeroA=643 nonzeroB=642 V=1:0
  chstat(A): consumer PCM fs_code=48000 bytes0-4=00 00 00 02 00
```

## 빌드 / 업로드 / 테스트

검증한 환경: Pico SDK 2.2.0, Arm GNU Toolchain 14.2.Rel1, picotool 2.3.0, macOS, ffmpeg 8.1.1.

```bash
export PICO_SDK_PATH=~/.pico-sdk/sdk/2.2.0
export PICO_TOOLCHAIN_PATH=~/.pico-sdk/toolchain/14_2_Rel1
cmake -S . -B build -G Ninja -DPICO_BOARD=pico2
ninja -C build
picotool load -v -x -f build/pico2_torx147l_diagnostic.uf2
```

미리 빌드된 UF2는 `firmware/pico2_torx147l_diagnostic_v3.uf2`입니다(v2.1 진단 전용 빌드도 함께 들어 있습니다).

```bash
# 진단 분석기: 합성 S/PDIF·노이즈 13 케이스
cc -O2 -I src tools/host_test.c src/spdif_analyze.c -lm -o host_test && ./host_test
# 스트림 디코더: IEC 61937 파일 → PIO 사이클 모델(지터 ±N 사이클) → 디코드 → 비트 비교
cc -O2 -I src tools/stream_test.c src/spdif_stream.c -o stream_test && ./stream_test roundtrip/ac3_spdif.raw 2
# 시리얼
python3 tools/read_serial.py --seconds 10
python3 tools/monitor.py --seconds 600     # 캡처당 1줄, USB 재연결 자동 처리, records/monitor_log.txt
```

## 파일

| 경로 | 내용 |
|---|---|
| `src/main.c` | 진단 수집, 스트림 모드(DMA 링, core1, USB), 워치독 |
| `src/sampler.pio` | 진단용 1비트 샘플러 |
| `src/bmc_runlen.pio` | 스트림용 BMC 런 길이 카운터 |
| `src/spdif_analyze.[ch]` | 진단 분석기 (SDK 의존 없음) |
| `src/spdif_stream.[ch]` | 연속 디코더 (SDK 의존 없음) |
| `tools/host_test.c`, `tools/stream_test.c` | 호스트 테스트 |
| `tools/roundtrip.py`, `tools/make_test_streams.sh` | 광 라운드트립 |
| `tools/read_serial.py`, `tools/monitor.py` | 시리얼 수집 |
| `roundtrip/` | 원본 orig.ac3 / orig.dts, 캡처 cap_*.raw, 결과 result_*.txt |
| `records/VERIFICATION.md` | 검증 기록 (사실 / 추정 / 미검증) |
| `records/monitor_log.txt`, `records/serial_log.txt` | 실측 로그 |
| `backup/flash_before_v2_irq_firmware.bin` | v2 플래시 전 보드 전체 플래시 4 MB (v1 IRQ 펌웨어) |

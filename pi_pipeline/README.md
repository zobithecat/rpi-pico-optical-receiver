# Pi 실시간 S/PDIF 파이프라인 (Pico 2 → AC-3/DTS/PCM → 6채널)

Raspberry Pi 5에서 Pico 2의 S/PDIF 스트림을 받아 실시간으로 처리하는 데몬입니다.

1. IEC 61937 비트스트림이면 AC-3 / DTS를 디코드하고, 비트스트림이 아니면 PCM 2.0을 그대로 통과시킵니다.
2. 소스와 출력 사이의 클록 드리프트를 보정합니다.
3. MAYA(USB 6채널, ALSA 순서 FL FR FC LFE RL RR)로 출력합니다.

```
Pico 2 (USB CDC, 프레임당 uint32 = 16비트 워드 A | B<<16)
  └─ PicoReader 스레드: 's'로 스트림 시작, 신호 끊김이나 샘플레이트 변경 시 자동 재시작
       └─ Iec61937Parser: Pa/Pb 동기 → Pc 타입(AC-3 = 1, DTS = 11/12/13) → 페이로드 바이트 스왑
            ├─ 버스트 → PyAV(libavcodec) ac3 / dca 디코드 → 채널 이름으로 6채널 배치
            └─ 버스트가 4096프레임 동안 없음 → PCM 2.0 → FL/FR (나머지 채널 0)
  └─ FIFO
  └─ 출력 루프 (메인 스레드, 블로킹 ALSA 쓰기로 페이싱)
       ├─ VarResampler: 64탭 Kaiser sinc, 512위상 + 선형 보간, 비율을 주기마다 변경 가능
       │    (48 kHz: 1 ± 수백 ppm,  44.1 kHz 소스: 0.91875 × 보정)
       ├─ DriftController: FIFO 수위 → 320 ms 이동평균 → 3 s 저역통과 → PI 제어
       │    (ωn 0.05 rad/s, ζ 1, 한계 ±1000 ppm, 포화 시 적분 정지)
       ├─ DSP (dsp.py): 베이스 매니지먼트 → 레벨/딜레이/PEQ → 마스터 볼륨 → 리미터
       └─ ALSA 6채널 출력 (기본 S24_3LE, 240프레임 × 6주기 = 30 ms)
```

## DSP (`dsp.py`)

리샘플러 뒤, 48 kHz float에서 다음 순서로 처리합니다. 출력 순서는 MAYA의 FL FR FC LFE(=서브) RL RR입니다.

- **Up-MixWow (선택, 5.1 모드):** 스테레오 소스를 다섯 스피커로 펼칩니다. 기본은 꺼짐이고, 웹 화면의 Up-MixWow 카드에서 켭니다. SRS WOW와 비슷한 느낌을 낸 자체 구현입니다.
   - **넓이(`width`):** 사이드 성분을 키우고 고역을 강조해 앞쪽 스테레오를 넓힙니다.
   - **센터 포커스(`focus`):** 180 Hz–7 kHz 미드 성분을 L/R 상관도만큼 FC로 옮기고 FL/FR에서는 그만큼 뺍니다. 한쪽으로 몰린 소리는 센터로 가지 않습니다.
   - **베이스(`bass`):** 40–110 Hz의 배음을 만들어 작은 스피커에서도 저음이 느껴지게 합니다. 입력 크기와 무관하게 비율이 일정합니다.
   - **리어(`rear_delay_ms`, `rear_db`):** 사이드 성분(150 Hz–8 kHz)에 미드를 조금 섞어 RL/RR로 보냅니다. 지연은 0..50 ms이고, RR은 2.3 ms 더 늦고 극성이 반대라 소리가 퍼집니다.
   - **자동 비켜남:** FC, RL, RR 중 하나라도 −70 dBFS를 넘으면 진짜 5.1 소스로 보고 0.2초에 걸쳐 원본으로 돌아갑니다. 세 채널이 5초 동안 조용해야 다시 적용합니다.
   - **적용 위치:** 베이스 매니지먼트 앞이라 크로스오버, 레벨, EQ, 리미터가 그대로 적용됩니다. 켜고 끄거나 슬라이더를 움직여도 다른 필터는 초기화되지 않습니다.
0. **출력 모드:** `output_mode`로 고릅니다. 웹 화면 볼륨 카드의 "5.1채널 / 2채널 (다운믹스)" 버튼과 같습니다.
   - `"5.1"`: 6채널 출력과 아래 베이스 매니지먼트를 씁니다.
   - `"stereo"`: FL/FR에 연결한 2채널 앰프용입니다.
     - Lo = FL + c·FC + s·RL + l·LFE, Ro = FR + c·FC + s·RR + l·LFE (`downmix`의 c, s, l 기본값은 모두 −3 dB)
     - 전대역으로 내보내며 베이스 매니지먼트는 쓰지 않습니다.
     - FC, LFE, RL, RR 출력은 무음입니다.
     - 레벨을 자동으로 정규화하지 않으므로, 피크는 볼륨 헤드룸과 리미터가 처리합니다.
     - 테스트 노이즈는 다운믹스 없이 해당 채널로만 나갑니다.
1. **베이스 매니지먼트 (5.1 모드):**
   - 소형으로 지정한 채널(기본 FL FR FC RL RR)은 LR4 하이패스(기본 80 Hz)로 저역을 자릅니다.
   - 서브 출력 = 그 채널들의 합에 같은 주파수 LR4 로우패스를 건 것 + LFE(+10 dB, LR4 120 Hz)
   - LR4 쌍은 합치면 전대역 통과 특성이라 크로스오버 지점에서 응답이 평탄합니다(단위 테스트에서 편차 0.000 dB).
2. **채널별 보정:** 레벨 트림(−30..+12 dB), 딜레이(0..50 ms, 샘플 단위), PEQ(peak, lowshelf, highshelf, lowpass, highpass)
3. **마스터 볼륨:** −90..0 dB, 기본 −10 dB(베이스 합산과 LFE +10 dB를 위한 헤드룸). 바꿀 때 50 ms 램프가 걸리고, 뮤트도 있습니다.
4. **리미터:** 채널마다 피크 리미터(−1 dBFS, 릴리스 150 ms)를 걸고, 최종 출력은 0 dBFS를 넘지 않게 자릅니다.
5. **나이트 모드:** AC-3 디코더의 `drc_scale`을 1로 바꿉니다. 일반 모드는 0(압축 없음)입니다. libavcodec 기본값이 1이라 일부러 꺼 둡니다.
6. **테스트 노이즈:** 채널별 핑크 노이즈(약 −20 dBFS RMS, 볼륨 적용 전 기준)를 내보냅니다. SPL 측정기로 레벨을 맞출 때 씁니다.

**설정 파일:** `~/.config/spdif-pipeline/dsp.json`
- 없으면 기본값으로 만듭니다.
- 직접 고치면 1초 안에 반영됩니다.
- 잘못된 값은 거부하고, 상태 API의 `config_error`에 이유를 표시합니다.
- 필터 계수가 바뀔 때(크로스오버, PEQ, 딜레이 등) 필터 상태가 초기화되므로 아주 짧게 튈 수 있습니다. 볼륨과 뮤트는 그렇지 않습니다.
- scipy가 없으면 DSP와 웹을 끄고 그대로 통과시키며 경고를 남깁니다.

## 제어: 모바일 웹 / API (`web.py`, 기본 `0.0.0.0:8080`, `--http off`로 끔)

`http://<pi>:8080`에서 다음을 할 수 있습니다.
- 입력 상태 확인: 링크, 포맷, 버퍼, 드리프트 보정값
- 볼륨 슬라이더와 ±1 dB, 뮤트, 나이트 모드
- 크로스오버 주파수, 채널별 레벨·딜레이·테스트 버튼
- 고급 설정 JSON 편집(PEQ 등)

인증이 없으므로 집 네트워크에서만 쓰세요.

| API | 요청 본문 |
|---|---|
| `GET /api/status` | 응답: `{"pipeline": {...}, "dsp": {"config": {...}, ...}}` |
| `POST /api/volume` | `{"db": -20}` 또는 `{"delta": 1}` |
| `POST /api/mute` | `{"mute": true / false / "toggle"}` |
| `POST /api/night` | `{"on": true}` |
| `POST /api/upmix` | `{"enabled": true / false / "toggle"}`, `rear_delay_ms`, `rear_db`, `width`, `focus`, `bass` 중 일부 |
| `POST /api/config` | 설정 일부, 예: `{"channels": {"FC": {"trim_db": 2, "peq": [...]}}}` |
| `POST /api/test` | `{"channel": "RL", "seconds": 5}` |

**Home Assistant 연결 방법:**
- **REST로 바로 연결:** `rest_command`로 볼륨, 뮤트, 나이트 모드를 보내고, `rest` 센서로 `/api/status`를 읽습니다.
- **엔티티로 쓰고 싶다면:** MQTT 연동(자동 등록)을 추가할 예정입니다(미구현).

## 드리프트 보정

- **입력이 끊길 때:** 남은 소리를 다음 소리 앞에 틀지 않습니다. 버퍼가 비면 남은 프레임을 바로 페이드아웃하고, 재생 시작 전에 50 ms 동안 입력이 없으면 대기 중인 조각을 버립니다. 버스트 간격이 100 ms를 넘으면 디코더도 새로 만듭니다.
- **재생 재개 때의 이전 소리:** Apple TV→TV 경로의 AC-3 인코더는 소리가 멈출 때 마지막 프레임을 붙잡아 두었다가 다음 재생 맨 앞에 내보냅니다. 유튜브 영상 전환 때 입력에서 이전 영상 소리가 약 2.5프레임(80 ms) 재현되어, 공백 뒤 첫 3프레임(96 ms)은 디코드만 하고 버린 뒤 5 ms 페이드인합니다.
- **클록 관계:** 출력 클록은 MAYA의 adaptive USB 엔드포인트라 Pi를 따릅니다. 입력 클록은 TV나 플레이어의 수정 발진기입니다.
- **원리:** 두 클록 차이가 FIFO 수위에 쌓이므로, 수위를 목표(기본 40 ms)로 유지하도록 리샘플 비율을 조정합니다. 수렴한 보정값이 곧 드리프트(ppm)입니다.
- **수위 필터링:** 입력이 블록 단위로 들어와 수위가 톱니파를 그립니다(AC-3 1536프레임 = 32 ms, DTS 512프레임).
  - 320 ms 이동평균(AC-3 10주기, DTS 30주기)으로 톱니를 정확히 상쇄합니다.
  - 그 위에 3초 저역통과를 걸어 USB/스레드 타이밍 잡음을 줄입니다.
  - 필터가 없을 때는 비율이 ±30 ppm씩 흔들려 위상 변조 측파대(약 −60 dB)가 측정됐습니다.
- **시작 처리:**
  1. 목표 + 블록/2까지 채운 뒤 재생합니다. 톱니의 평균이 목표에 오도록 하기 위해서입니다.
  2. 2초 뒤 1회 정착: 실제 평균이 목표보다 높으면 초과분을 버립니다.
  3. 이동평균 창이 다 찰 때까지는 제어를 시작하지 않습니다.
- **이상 상황:** 걸러진 수위가 목표보다 30 ms 이상 높으면 즉시 재정렬합니다(입력 폐기, 필터 상태는 함께 이동). 입력이 부족하면 무음을 내고 다시 채웁니다.

## 운영 설정 (Pi 5, 2026-10-27 적용)

| 항목 | 방법 | 파일 |
|---|---|---|
| PipeWire가 MAYA를 잡지 않게 | WirePlumber 사용자 규칙 `device.disabled = true` (sudo 불필요) | `deploy/51-disable-maya.conf` → `~/.config/wireplumber/wireplumber.conf.d/` |
| 실시간 우선순위 | systemd: `CPUSchedulingPolicy=fifo`, 우선순위 40, `LimitRTPRIO=95` (모든 스레드 SCHED_FIFO) | `deploy/spdif-pipeline.service` |
| 자동 실행 | `systemctl enable` (multi-user.target), `Restart=always`, `StartLimitIntervalSec=0` | 같은 파일 |
| 의존 패키지 | `python3-alsaaudio` (apt) | `deploy/install.sh` (sudo로 실행) |

```bash
sudo sh ~/pi_pipeline/deploy/install.sh          # 처음 한 번
systemctl status spdif-pipeline                  # 상태 확인
journalctl -u spdif-pipeline -f                  # 로그 (상태 줄은 30초마다)
sudo systemctl restart spdif-pipeline            # 코드를 바꾼 뒤
sudo systemctl stop spdif-pipeline               # 시험(live_loopback.sh 등)으로 MAYA를 쓰기 전
```

주의할 점:
- 서비스가 MAYA 재생 장치를 단독으로 씁니다. 시험할 때는 먼저 서비스를 멈추세요.
- **MAYA 광출력 → TORX 루프백 상태로 서비스를 켜면 안 됩니다.** MAYA 광출력은 FL/FR을 그대로 내보내므로, 출력한 FL/FR이 약 80 ms 지연으로 계속 되먹임됩니다. 운용 중 TORX는 TV 광출력에 연결합니다.
- `~/.asoundrc`의 `pcm.mayamix`(dmix)는 루프백 시험 전용입니다.

## 수동 실행

```bash
python3 ~/pi_pipeline/pipeline.py --device hw:CARD=U5,DEV=0      # MAYA 6채널 직접 출력
```

주요 옵션:

| 옵션 | 기본값 | 설명 |
|---|---|---|
| `--format` | `S24_3LE` | 출력 포맷. `S16_LE`, `S32_LE`도 가능 |
| `--target-ms` | 40 | FIFO 목표 수위 |
| `--period` / `--periods` | 240 / 6 | ALSA 주기 크기와 주기 수 |
| `--dsp-config` | `~/.config/spdif-pipeline/dsp.json` | DSP 설정 파일 |
| `--http` | `0.0.0.0:8080` | 제어 페이지/API 주소 (`off`로 끔) |
| `--analog-db` | `-3` | 장치를 열 때마다 MAYA 아날로그 볼륨을 이 값으로 설정 |
| `--mute-out` / `--tap-post` / `--open-timeout` | | 시험용: 출력 채널 뮤트, DSP 뒤 신호 탭 저장, 장치 열기 포기 시간 |
| `--sim-drift-ppm` | | 인공 소스 드리프트 주입 (시험용) |
| `--tap` | | 출력을 float32 파일로도 기록 |
| `--seconds` | | 지정 시간 후 종료 |
| `--recenter-ms` | 30 | 이 이상 수위가 높으면 즉시 재정렬 |

2초마다 상태 줄을 출력합니다: link, mode, codec, fs_in, in_rate, level, corr(ppm), bursts, underruns, overflows, recenters, settle, decode_err, xruns.

## 시험

| 파일 | 내용 |
|---|---|
| `tests/test_iec61937.py` | 버스트를 이어 붙이면 원본 .ac3/.dts와 바이트 단위로 같은지, 디코드되는지, PCM→AC-3→PCM 전환이 되는지, PCM이 비트 그대로 통과하는지 |
| `tests/test_resampler.py` | 48→48, 44.1→48 kHz, 비율 ±500 ppm 흔들림에서 SNR 88–122 dB인지 |
| `tests/sim_drift.py` | 폐루프 시뮬레이션: −800 ~ +500 ppm, AC-3/DTS/PCM 블록 크기, 언더런 0 |
| `tests/live_loopback.sh` | 실기 시험 (아래 참고) |
| `tests/analyze_tap.py` | 0.25 s 창마다 주파수와 SINAD(가우스-뉴턴 사인 적합) 측정, 원본 디코드와 비교, 파일 이음매 제외 |

**실기 시험 구성 (`tests/live_loopback.sh`):** MAYA 하나를 dmix(`~/.asoundrc`의 `pcm.mayamix`)로 공유합니다.
- 소스: FL/FR에 IEC 61937을 실어 재생 → MAYA 광출력 → TORX → Pico
- 파이프라인: 출력 FL/FR을 뮤트해서 비트스트림을 보호하고, 탭 파일로 6채널을 검증합니다.

## 실측 (2026-10-27, Pi 5, MAYA, `live_loopback.sh`)

| 시험 | 결과 |
|---|---|
| DTS 5.1, 드리프트 0, 90 s | PASS. SINAD p50이 원본 디코드 대비 −0.3 dB 이내. 드롭아웃·언더런·xrun 0 |
| AC-3 5.1, 드리프트 0, 90 s | PASS. SINAD −0.5 dB 이내, 최악 0.25 s 창 33 ppm. 보정값은 ±10 ppm 안에서 유지 |
| AC-3 5.1, **+300 ppm 주입**, 150 s | PASS. 보정값 +284 ~ +297 ppm, 수위 40.0 ms, 톤 주파수 원본과 동일, 드롭아웃 0 |
| AC-3 5.1, **−300 ppm 주입**, 180 s | PASS. 보정값 −286 ~ −310 ppm, SINAD −0.5 dB 이내 |
| PCM 2.0, 30 s | 모드 자동 판별, FL/FR 톤 정상, FC/LFE/RL/RR은 정확히 0 |
| 부하 (DTS 디코드 중) | 코어 하나의 33%(4코어 전체의 약 8%), RSS 86 MB |
| **DSP 포함**, AC-3, 75 s (2026-10-27 15:55) | 디코드 PASS. DSP 뒤 레벨: 메인 −10.00~−10.05 dB(기대 −10), 서브 −0.55 dB(계산 −0.53). 메인 SINAD는 DSP 전과 같음. 서브 SINAD 67.3 dB는 베이스 매니지먼트로 메인 저역이 섞이기 때문(정상). 일반 우선순위에서 xrun 1회 |
| DSP 단위 테스트 (Pi 5) | 15/15 PASS. 크로스오버 합 편차 0.000 dB. PEQ 5개/채널 포함 실시간의 8배 |

참고: DTS LFE는 원본 DTS 디코드에서도 사인파가 아니라서(ffmpeg dca 인코더 특성) 판정에서 제외했습니다.

## 미검증 / 남은 일

- **실제 소스:** Apple TV → TV 광출력으로는 시험하지 않았습니다. 실제 드리프트 크기, TV가 포맷을 바꿀 때 PCM과 AC-3가 전환되는 동작, 신호 끊김 후 재시작이 남아 있습니다.
- **MAYA 직접 출력:** `hw:` 장치로 직접 출력하는 장시간 운용은 하지 않았습니다. 시험은 dmix를 거쳤고, 소스도 같은 MAYA였기 때문입니다.
- **종단 지연:** 측정하지 않았습니다. 추정치는 약 80 ms입니다.
  - Pico/USB 수 ms
  - AC-3 버스트 수신 약 9 ms
  - FIFO 40 ms
  - ALSA 30 ms
- **재부팅 후 자동 시작:** 실제로 재부팅해서 확인하지는 않았습니다. 유닛은 enabled 상태입니다.
- **DSP 실청취:** 스피커 거리와 레벨 보정은 아직 측정하지 않았습니다(테스트 노이즈와 SPL 측정기로 맞출 예정). 룸 보정(FIR)과 Home Assistant MQTT 연동도 아직입니다.
- **xrun:** 일반 우선순위로 돌린 DSP 루프백 시험에서 출력 루프가 30 ms 멈춰 xrun이 1회 났습니다. 서비스(SCHED_FIFO)에서 장시간 운용하며 확인해야 합니다.

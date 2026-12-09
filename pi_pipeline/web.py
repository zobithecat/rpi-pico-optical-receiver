"""Small HTTP control server: a mobile web page and a JSON API (also usable from
Home Assistant's REST integrations).

  GET  /                 mobile control page
  GET  /api/status       pipeline status + DSP config
  POST /api/volume       {"db": -20} or {"delta": 1}
  POST /api/mute         {"mute": true | false | "toggle"}
  POST /api/channel      {"channel": "FC", "db": 2} or {"channel": "FC", "delta": 0.5}
                         or {"channel": "LFE", "mute": true | false | "toggle"}
  POST /api/night        {"on": true | false}
  POST /api/geq          {"band": 10, "db": 3} or {"gains_db": [20 values]} or {"enabled": false} or {"flat": true}
  POST /api/upmix        {"enabled": true | false | "toggle"} and/or rear_delay_ms, rear_db, width, focus, bass
  POST /api/config       partial DSP config, e.g. {"channels": {"FC": {"trim_db": 2}}}
                         or {"analog_db": -6}: the interface's output level (-30..0, 1 dB steps)
  POST /api/test         {"channel": "RL", "seconds": 5}   pink noise for level calibration
  GET  /room             room correction page (browsers allow the microphone over https only)
  POST /api/room/preview {"meas": {"FL": [20 band dB], ...}, "floor": [20 band dB]}
  POST /api/room/seq     plays the alignment sequence; {"seconds": length}
  POST /api/room/align?rate=48000   raw float32 mono recording of the sequence -> {"align": ...}
  POST /api/room/apply   any of {"gains_db": [20 values], "trims": {"FL": 0, ...}, "delays": {...}, "inverts": {"RR": true, ...}}
  POST /api/room/undo    back to the values before the last apply
  POST /api/room/rec?channel=FL&at=seat&rate=48000   raw float32 mono recording, kept on the Pi
  GET  /api/room/recs    list of those recordings with their levels
  GET  /room/report      report page; GET /api/room/report is its data
  POST /api/room/rec/apply  {"keys": ["FL@seat", ...]}   per-channel PEQ fitted to those recordings

The same page and API are also served over https with a self-signed certificate.
No authentication: bind it to a trusted network only.
"""

import json
import os
import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import numpy as np

import room
import room_report

HTTPS_PORT = 8443

PAGE = r"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="theme-color" content="#111">
<title>S/PDIF DSP</title>
<style>
:root{--bg:#f4f4f6;--card:#fff;--fg:#111;--mut:#667;--acc:#0a7cff;--bad:#d33;--ok:#1a9e55;--line:#ddd}
@media (prefers-color-scheme:dark){:root{--bg:#0d0d10;--card:#1a1a1f;--fg:#eee;--mut:#99a;--line:#333}}
*{box-sizing:border-box}body{margin:0;font:16px/1.4 -apple-system,system-ui,sans-serif;background:var(--bg);color:var(--fg)}
main{max-width:560px;margin:0 auto;padding:16px}
.card{background:var(--card);border-radius:14px;padding:16px;margin-bottom:14px}
h2{font-size:13px;letter-spacing:.06em;text-transform:uppercase;color:var(--mut);margin:0 0 10px}
.status{display:flex;flex-wrap:wrap;gap:6px 14px;font-size:14px}.status b{font-weight:600}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:6px;background:var(--bad)}
.dot.on{background:var(--ok)}
.vol{font-size:44px;font-weight:700;text-align:center;font-variant-numeric:tabular-nums}
input[type=range]{width:100%;height:36px;accent-color:var(--acc)}
.row{display:flex;gap:10px;align-items:center}.row>*{flex:1}
button{font:inherit;border:0;border-radius:10px;padding:12px;background:var(--line);color:var(--fg);touch-action:manipulation}
button.pri{background:var(--acc);color:#fff}button.act{background:var(--bad);color:#fff}
.ch{display:grid;grid-template-columns:64px 1fr 62px;grid-template-rows:auto auto;gap:2px 8px;align-items:center;
 padding:8px 0;border-top:1px solid var(--line)}.ch:first-of-type{border-top:0}
.ch .nm{font-size:14px}.ch .v{text-align:right;font-variant-numeric:tabular-nums;font-size:15px}
.ch .bt{grid-column:2/4;display:flex;gap:6px}.ch .bt button{flex:1;padding:8px}
.ch.muted input[type=range]{opacity:.35}
table{width:100%;border-collapse:collapse;font-size:14px}td,th{padding:6px 4px;text-align:left}
th{color:var(--mut);font-weight:500}td input,.num{width:76px;font:inherit;padding:6px;border:1px solid var(--line);
border-radius:8px;background:transparent;color:var(--fg)}td button{padding:6px 10px}
textarea{width:100%;min-height:220px;font:12px ui-monospace,monospace;background:transparent;color:var(--fg);
border:1px solid var(--line);border-radius:8px;padding:8px}
.fmt{font-size:24px;font-weight:700;margin:2px 0 8px}.fmt.off{color:var(--mut)}
.geq{display:flex;gap:2px;overflow-x:auto;padding-bottom:6px;-webkit-overflow-scrolling:touch}
.band{flex:0 0 34px;display:flex;flex-direction:column;align-items:center;font-size:11px;font-variant-numeric:tabular-nums}
.band input{writing-mode:vertical-lr;direction:rtl;width:30px;height:150px;margin:4px 0}
.band .g{color:var(--fg);height:14px}.band .f{color:var(--mut)}
.um{display:grid;grid-template-columns:86px 1fr 62px;gap:8px;align-items:center;font-size:14px}
.um span{text-align:right;font-variant-numeric:tabular-nums}
.msg{font-size:13px;color:var(--mut);min-height:1.2em;padding:0 4px}
</style></head><body><main>
<div class="card"><h2>입력</h2><div class="fmt" id="fmt">–</div><div class="status" id="st">연결 중…</div></div>
<div class="card"><h2>마스터 볼륨</h2>
 <div class="vol" id="vol">–</div>
 <input type="range" id="vr" min="-60" max="0" step="0.5">
 <div class="row"><button id="vm">－1</button><button id="mute">뮤트</button><button id="vp">＋1</button></div>
 <div class="row" style="margin-top:10px"><button id="night">나이트 모드</button></div>
 <div class="row" style="margin-top:10px"><span style="flex:0 0 auto;color:var(--mut);font-size:14px">출력</span>
  <button id="m51">5.1채널</button><button id="m20">2채널 (다운믹스)</button></div>
</div>
<div class="card"><h2>Up-MixWow</h2>
 <div class="row"><button id="umon">Up-MixWow 꺼짐</button></div>
 <div class="msg" id="umst" style="padding:8px 2px 0"></div>
 <div class="um"><label for="um-rear_delay_ms">리어 지연</label><input type="range" id="um-rear_delay_ms" data-u="rear_delay_ms" data-s=" ms" min="0" max="50" step="1"><span id="uv-rear_delay_ms"></span></div>
 <div class="um"><label for="um-rear_db">리어 레벨</label><input type="range" id="um-rear_db" data-u="rear_db" data-s=" dB" min="-30" max="6" step="0.5"><span id="uv-rear_db"></span></div>
 <div class="um"><label for="um-width">넓이</label><input type="range" id="um-width" data-u="width" data-s=" %" min="0" max="100" step="5"><span id="uv-width"></span></div>
 <div class="um"><label for="um-focus">센터 포커스</label><input type="range" id="um-focus" data-u="focus" data-s=" %" min="0" max="100" step="5"><span id="uv-focus"></span></div>
 <div class="um"><label for="um-bass">베이스</label><input type="range" id="um-bass" data-u="bass" data-s=" %" min="0" max="100" step="5"><span id="uv-bass"></span></div>
</div>
<div class="card"><h2>채널 레벨</h2><div id="chs"></div></div>
<div class="card"><h2>그래픽 EQ (20밴드, 전체 채널)</h2>
 <div class="geq" id="geq"></div>
 <div class="row" style="margin-top:10px"><button id="geqon">EQ 켜짐</button><button id="geqflat">평탄하게</button></div>
</div>
<div class="card"><h2>스피커 설정</h2>
 <div class="row" style="margin-bottom:8px"><span>크로스오버</span>
  <input class="num" id="xo" type="number" min="30" max="250" step="5" style="flex:0 0 90px"><span style="flex:0">Hz</span></div>
 <table><thead><tr><th>채널</th><th>딜레이 ms</th><th>테스트 노이즈</th></tr></thead><tbody id="spk"></tbody></table>
 <div class="row" style="margin-top:10px"><button class="pri" id="savespk">저장</button></div>
 <div class="um" style="margin-top:16px"><label for="an">출력 레벨</label><input type="range" id="an" min="-30" max="0" step="1"><span id="anv"></span></div>
 <div class="msg" style="padding:4px 2px 0">MAYA 아날로그 출력 (최대 0 dB). 앰프가 찢어지지 않게 한 번 맞춰 두는 값이고, 평소 소리 크기는 마스터 볼륨으로 조절하세요.</div>
</div>
<div class="card"><h2>룸 코렉션</h2><a id="roomlink" style="color:var(--acc)">폰 마이크로 측정하기</a></div>
<div class="card"><h2>고급 설정 (JSON: PEQ 등)</h2>
 <textarea id="js" spellcheck="false"></textarea>
 <div class="row"><button id="loadjs">현재 값 불러오기</button><button id="savejs">JSON 저장</button></div>
</div>
<div class="msg" id="msg"></div>
</main><script>
const CH=["FL","FR","FC","LFE","RL","RR"],NAME={FL:"앞 왼쪽",FR:"앞 오른쪽",FC:"센터",LFE:"서브",RL:"뒤 왼쪽",RR:"뒤 오른쪽"};
let cfg=null;const busy=new Set();
const $=id=>document.getElementById(id),msg=t=>{$("msg").textContent=t};
async function api(p,b){const r=await fetch(p,b===undefined?{cache:"no-store"}:{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(b)});
 const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);return j}
const fmt=v=>(v>0?"+":"")+(+v).toFixed(1)+" dB";
// build the static parts once; polling only updates values that are not being touched
$("chs").innerHTML=CH.map(c=>`<div class="ch" id="ch-${c}"><span class="nm">${NAME[c]}</span>`+
 `<input type="range" min="-30" max="12" step="0.5" data-c="${c}"><span class="v" id="v-${c}">–</span>`+
 `<div class="bt"><button data-d="-0.5" data-c="${c}">－0.5</button><button data-m="${c}">뮤트</button>`+
 `<button data-d="0.5" data-c="${c}">＋0.5</button></div></div>`).join("");
const GF=[25,35,50,71,100,140,200,280,400,560,800,"1.1k","1.6k","2.3k","3.2k","4.5k","6.4k","9k","13k","18k"];
$("geq").innerHTML=GF.map((f,i)=>`<div class="band"><span class="g" id="gv${i}">0</span>`+
 `<input type="range" min="-12" max="12" step="0.5" data-b="${i}"><span class="f">${f}</span></div>`).join("");
$("spk").innerHTML=CH.map(c=>`<tr><td>${NAME[c]}</td><td><input data-c="${c}" type="number" step="0.1" min="0" max="50"></td>`+
 `<td><button data-t="${c}">5초</button></td></tr>`).join("");
document.querySelectorAll("input,textarea").forEach(el=>{ /* touched controls are not overwritten by polling */
 el.addEventListener("focus",()=>busy.add(el));el.addEventListener("blur",()=>busy.delete(el));
 el.addEventListener("pointerdown",()=>busy.add(el));el.addEventListener("pointerup",()=>setTimeout(()=>busy.delete(el),300))});
function render(s){
 const p=s.pipeline,d=s.dsp;cfg=d.config;
 const on=p.link==="streaming";
 $("fmt").textContent=on?(p.format||"판별 중…"):(p.link==="no signal"?"신호 없음":p.link);$("fmt").className="fmt"+(on?"":" off");
 $("st").innerHTML=`<span><span class="dot ${on?"on":""}"></span><b>${p.link}</b></span>`+
  `<span>${{pico:"Pico 광입력",spdif:"MAYA 광입력"}[p.input]||"입력 –"}</span><span>${p.mode} · ${p.codec}</span>`+
  `<span>${p.fs_in||"–"} Hz</span><span>지연 ${p.latency_ms?(+p.latency_ms).toFixed(0)+" ms":"–"}</span>`+
  `<span>버퍼 ${(+p.level_ms).toFixed(1)} ms</span><span>보정 ${(+p.corr_ppm).toFixed(0)} ppm</span>`+
  (p.xruns?`<span>xrun ${p.xruns}</span>`:"")+(d.config_error?`<span style="color:var(--bad)">설정 오류: ${d.config_error}</span>`:"");
 if(!busy.has($("vr")))$("vr").value=cfg.volume_db;
 $("vol").textContent=cfg.mute?"뮤트":fmt(cfg.volume_db);
 $("mute").className=cfg.mute?"act":"";$("night").className=cfg.night_mode?"pri":"";
 $("m51").className=cfg.output_mode==="5.1"?"pri":"";$("m20").className=cfg.output_mode==="stereo"?"pri":"";
 for(const c of CH){const v=cfg.channels[c],sl=document.querySelector(`#ch-${c} input`);
  if(!busy.has(sl))sl.value=v.trim_db;$("v-"+c).textContent=v.mute?"뮤트":fmt(v.trim_db);
  $("ch-"+c).classList.toggle("muted",v.mute);document.querySelector(`[data-m="${c}"]`).className=v.mute?"act":"";
  const dl=document.querySelector(`#spk input[data-c="${c}"]`);if(!busy.has(dl))dl.value=v.delay_ms}
 if(!busy.has($("xo")))$("xo").value=cfg.bass_management.crossover_hz;
 if(!busy.has($("an"))){$("an").value=cfg.analog_db;$("anv").textContent=(+cfg.analog_db).toFixed(0)+" dB"}
 cfg.geq.gains_db.forEach((g,i)=>{const sl=document.querySelector(`[data-b="${i}"]`);if(!busy.has(sl))sl.value=g;
  $("gv"+i).textContent=(g>0?"+":"")+(+g).toFixed(1).replace(".0","")});
 $("geqon").textContent=cfg.geq.enabled?"EQ 켜짐":"EQ 꺼짐";$("geqon").className=cfg.geq.enabled?"pri":"";
 const um=cfg.upmix;$("umon").textContent="Up-MixWow "+(um.enabled?"켜짐":"꺼짐");$("umon").className=um.enabled?"pri":"";
 if(d.upmix_state)$("umst").textContent=cfg.output_mode!=="5.1"?"5.1채널 출력에서만 동작합니다":
  {off:"",on:"스테레오 소스에 적용 중",bypass:"5.1 소스 감지: 원본 그대로 재생 중"}[d.upmix_state];
 document.querySelectorAll("[data-u]").forEach(el=>{const k=el.dataset.u;if(!busy.has(el))el.value=um[k];
  $("uv-"+k).textContent=(+um[k]).toFixed(k==="rear_db"?1:0)+el.dataset.s});
 if(!$("js").value)$("js").value=JSON.stringify(cfg,null,2);
}
async function poll(){try{render(await api("/api/status"));if($("msg").textContent.startsWith("연결"))msg("")}catch(e){msg("연결 끊김: "+e.message)}}
async function act(p,b){try{render({pipeline:(await api("/api/status")).pipeline,dsp:{config:(await api(p,b)).config}})}catch(e){msg("오류: "+e.message)}}
// master volume: live while dragging (throttled), final value on release
let tm=null;
$("vr").oninput=e=>{$("vol").textContent=fmt(e.target.value);clearTimeout(tm);tm=setTimeout(()=>api("/api/volume",{db:+e.target.value}),120)};
$("vr").onchange=e=>act("/api/volume",{db:+e.target.value});
$("vm").onclick=()=>act("/api/volume",{delta:-1});$("vp").onclick=()=>act("/api/volume",{delta:1});
$("mute").onclick=()=>act("/api/mute",{mute:"toggle"});
$("night").onclick=()=>act("/api/night",{on:!cfg.night_mode});
$("m51").onclick=()=>act("/api/config",{output_mode:"5.1"});$("m20").onclick=()=>act("/api/config",{output_mode:"stereo"});
const ct={};
$("chs").addEventListener("input",e=>{const c=e.target.dataset.c;if(!c)return;$("v-"+c).textContent=fmt(e.target.value);
 clearTimeout(ct[c]);ct[c]=setTimeout(()=>api("/api/channel",{channel:c,db:+e.target.value}),120)});
$("chs").addEventListener("change",e=>{const c=e.target.dataset.c;if(c&&e.target.type==="range")act("/api/channel",{channel:c,db:+e.target.value})});
$("chs").addEventListener("click",e=>{const b=e.target;if(b.dataset.d)act("/api/channel",{channel:b.dataset.c,delta:+b.dataset.d});
 if(b.dataset.m)act("/api/channel",{channel:b.dataset.m,mute:"toggle"})});
$("spk").addEventListener("click",async e=>{const c=e.target.dataset.t;if(c){await api("/api/test",{channel:c,seconds:5});msg(`${NAME[c]} 테스트 노이즈 5초`)}});
$("an").oninput=e=>{$("anv").textContent=(+e.target.value).toFixed(0)+" dB"};
$("an").onchange=e=>act("/api/config",{analog_db:+e.target.value});
$("savespk").onclick=async()=>{const ch={};document.querySelectorAll("#spk input").forEach(i=>{ch[i.dataset.c]={delay_ms:+i.value}});
 await act("/api/config",{channels:ch,bass_management:{crossover_hz:+$("xo").value}});msg("저장했습니다")};
$("roomlink").href="https://"+location.hostname+":"+HTTPS_PORT+"/room";
$("umon").onclick=()=>act("/api/upmix",{enabled:"toggle"});
const ut={};
document.querySelectorAll("[data-u]").forEach(el=>{el.oninput=()=>{const k=el.dataset.u;
 $("uv-"+k).textContent=(+el.value).toFixed(k==="rear_db"?1:0)+el.dataset.s;
 clearTimeout(ut[k]);ut[k]=setTimeout(()=>api("/api/upmix",{[k]:+el.value}),120)}});
const gt={};
$("geq").addEventListener("input",e=>{const b=e.target.dataset.b;if(b===undefined)return;const v=+e.target.value;
 $("gv"+b).textContent=(v>0?"+":"")+v.toFixed(1).replace(".0","");clearTimeout(gt[b]);gt[b]=setTimeout(()=>api("/api/geq",{band:+b,db:v}),120)});
$("geq").addEventListener("change",e=>{const b=e.target.dataset.b;if(b!==undefined)act("/api/geq",{band:+b,db:+e.target.value})});
$("geqon").onclick=()=>act("/api/geq",{enabled:!cfg.geq.enabled});
$("geqflat").onclick=()=>act("/api/geq",{flat:true});
$("loadjs").onclick=()=>{$("js").value=JSON.stringify(cfg,null,2)};
$("savejs").onclick=async()=>{try{await act("/api/config",JSON.parse($("js").value));msg("저장했습니다")}catch(e){msg("오류: "+e.message)}};
poll();setInterval(poll,2000);
</script></body></html>
"""


class TlsServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass                                 # the certificate warning shows up as failed handshakes


def tls_context(directory):
    """Self-signed certificate, made on first use."""
    crt, key = os.path.join(directory, "https.crt"), os.path.join(directory, "https.key")
    if not (os.path.exists(crt) and os.path.exists(key)):
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                        "-nodes", "-days", "3650", "-subj", "/CN=spdif-dsp", "-keyout", key, "-out", crt],
                       check=True, capture_output=True, timeout=30)
        os.chmod(key, 0o600)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(crt, key)
    return ctx


def start(dsp, stats, host="0.0.0.0", port=8080, on_night=None, https_port=HTTPS_PORT):
    """Run the control server in daemon threads. `stats` is the pipeline's live dict."""

    class H(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code, obj, ctype="application/json"):
            body = obj.encode() if isinstance(obj, str) else json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                return self._send(200, PAGE.replace("HTTPS_PORT", str(https_port)), "text/html")
            if self.path == "/room":
                return self._send(200, room.PAGE, "text/html")
            if self.path == "/room/report":
                return self._send(200, room_report.PAGE, "text/html")
            if self.path == "/api/room/report":
                return self._send(200, room_report.report(dsp))
            if self.path == "/api/room/recs":
                return self._send(200, {"ok": True, "recs": room.recs(dsp)})
            if self.path == "/api/status":
                keys = ("input", "link", "mode", "codec", "format", "latency_ms", "latency_out_ms", "fs_in", "in_rate", "level_ms", "corr_ppm", "underruns",
                        "overflows", "recenters", "decode_err", "xruns", "in_xruns", "bursts")
                return self._send(200, {"pipeline": {k: stats.get(k, 0) for k in keys}, "dsp": dsp.status()})
            self._send(404, {"error": "not found"})

        def do_POST(self):
            try:
                n = int(self.headers.get("Content-Length") or 0)
                cfg = dsp.cfg
                if self.path.startswith("/api/room/rec?"):
                    if n > 64_000_000:
                        raise ValueError("recording too long")
                    q = parse_qs(urlsplit(self.path).query)
                    rec = np.frombuffer(self.rfile.read(n), dtype="<f4")
                    index = room.save_rec(dsp, q["channel"][0], q["at"][0], float(q["rate"][0]), rec)
                    print(f"room rec: {q['channel'][0]} at {q['at'][0]}", flush=True)
                    return self._send(200, {"ok": True, "recs": index})
                if self.path.startswith("/api/room/align?rate="):
                    if n > 64_000_000:
                        raise ValueError("recording too long")
                    rate = float(self.path.split("=", 1)[1])
                    if not 8000 <= rate <= 192000:
                        raise ValueError("bad rate")
                    rec = np.frombuffer(self.rfile.read(n), dtype="<f4")
                    try:
                        out = room.align(rec, rate, cfg)
                    except ValueError as e:
                        room.save_last(dsp, "align", {"rate": rate, "frames": len(rec), "error": str(e)}, rec)
                        print(f"room align failed: {e}", flush=True)
                        raise
                    room.save_last(dsp, "align", {"rate": rate, "frames": len(rec), "result": out}, rec)
                    print(f"room align: spread {out['spread_ms']} ms, sub {out['sub_phase_deg']} deg, clock "
                          f"{out['clock_ppm']} ppm, {len(out['warnings'])} warnings", flush=True)
                    return self._send(200, {"ok": True, "align": out})
                body = json.loads(self.rfile.read(n) or b"{}")
                if self.path == "/api/volume":
                    v = float(body["db"]) if "db" in body else float(cfg["volume_db"]) + float(body.get("delta", 0))
                    out = dsp.update({"volume_db": max(-90.0, min(0.0, v))})
                elif self.path == "/api/mute":
                    m = body.get("mute", "toggle")
                    out = dsp.update({"mute": (not cfg["mute"]) if m == "toggle" else bool(m)})
                elif self.path == "/api/channel":
                    c = body["channel"]
                    if c not in cfg["channels"]:
                        raise ValueError(f"unknown channel {c}")
                    ch = {}
                    if "db" in body or "delta" in body:
                        v = float(body["db"]) if "db" in body else float(cfg["channels"][c]["trim_db"]) + float(body["delta"])
                        ch["trim_db"] = max(-30.0, min(12.0, v))
                    if "mute" in body:
                        m = body["mute"]
                        ch["mute"] = (not cfg["channels"][c]["mute"]) if m == "toggle" else bool(m)
                    out = dsp.update({"channels": {c: ch}})
                elif self.path == "/api/geq":
                    geq = dict(cfg["geq"])
                    gains = list(geq["gains_db"])
                    if body.get("flat"):
                        gains = [0.0] * len(gains)
                    if "gains_db" in body:
                        gains = [float(v) for v in body["gains_db"]]
                    if "band" in body:
                        gains[int(body["band"])] = max(-12.0, min(12.0, float(body["db"])))
                    if "enabled" in body:
                        geq["enabled"] = bool(body["enabled"])
                    geq["gains_db"] = gains
                    out = dsp.update({"geq": geq})
                elif self.path == "/api/upmix":
                    um = {k: v for k, v in body.items() if k in cfg["upmix"]}
                    if um.get("enabled") == "toggle":
                        um["enabled"] = not cfg["upmix"]["enabled"]
                    out = dsp.update({"upmix": um})
                elif self.path == "/api/night":
                    out = dsp.update({"night_mode": bool(body.get("on"))})
                    if on_night:
                        on_night()
                elif self.path == "/api/config":
                    out = dsp.update(body)
                    if on_night and "night_mode" in body:
                        on_night()
                elif self.path == "/api/room/preview":
                    data = {"meas": body["meas"], "floor": body["floor"]}
                    try:
                        out = room.correct(body["meas"], body["floor"], cfg)
                    except ValueError as e:
                        room.save_last(dsp, "response", {**data, "error": str(e)})
                        print(f"room response failed: {e}", flush=True)
                        raise
                    room.save_last(dsp, "response", {**data, "result": out})
                    print(f"room response: {len(out['warnings'])} warnings", flush=True)
                    return self._send(200, {"ok": True, "room": out})
                elif self.path == "/api/room/apply":
                    out = room.apply(dsp, body.get("gains_db"), body.get("trims"), body.get("delays"), body.get("inverts"))
                elif self.path == "/api/room/rec/apply":
                    out, done = room_report.apply(dsp, body["keys"])
                    print(f"room rec apply: {done}", flush=True)
                    return self._send(200, {"ok": True, "config": out, "channels": done})
                elif self.path == "/api/room/seq":
                    slots, length = room.sequence(dsp.fs)
                    dsp.start_sequence(slots, length)
                    return self._send(200, {"ok": True, "seconds": length / dsp.fs})
                elif self.path == "/api/room/undo":
                    out = room.undo(dsp)
                elif self.path == "/api/test":
                    dsp.start_test(body.get("channel", "FL"), float(body.get("seconds", 5)))
                    out = dsp.cfg
                else:
                    return self._send(404, {"error": "not found"})
                self._send(200, {"ok": True, "config": out})
            except (ValueError, KeyError, json.JSONDecodeError) as e:
                self._send(400, {"error": str(e)})

    srv = ThreadingHTTPServer((host, port), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    if https_port:
        try:
            tls = TlsServer((host, https_port), H)
            tls.socket = tls_context(os.path.dirname(dsp.path)).wrap_socket(tls.socket, server_side=True,
                                                                           do_handshake_on_connect=False)
            threading.Thread(target=tls.serve_forever, daemon=True).start()
        except (OSError, subprocess.SubprocessError, ssl.SSLError) as e:
            print(f"https control disabled: {e}", flush=True)
    return srv

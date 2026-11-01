"""Analysis of the hand-made recordings of room.py: a spectrum per recording, per-channel
PEQ filters that bring it to the target, and the report page.

The graphic EQ is shared by all outputs; the PEQ is per channel, so this fixes what is
particular to each speaker. Fitted filters carry "auto": true. Filters set by hand stay,
and channel levels are left alone. The noise skips the crossover, so mains are corrected
above it and the subwoofer below it. Recordings hold whatever filters were active when
they were made: those are taken back out first, so that fitting again replaces them.
"""

import math
import os

import numpy as np
from scipy.signal import sosfreqz, welch

import room
from dsp import biquad

GRID = 20.0 * 2 ** (np.arange(240) / 24)        # 1/24 octave, 20 Hz .. 19.9 kHz
# a single spot in a room is full of narrow ripple that moves with the head: only the
# broad shape is worth correcting, the fine curve is for looking at
FINE_OCT, SMOOTH_OCT = 1 / 12, 1 / 3
MAX_FILTERS = 5
MIN_ERROR = 2.0                 # dB left alone
MAX_CUT, MAX_BOOST, LOW_BOOST = -9.0, 3.0, 2.0
NARROW_DIP_OCT = 1 / 3          # a narrow dip is a null at this spot: boosting it only adds strain
Q_MIN, Q_MAX = 0.7, 2.5
MIN_GAIN = 0.2                  # dB of flatness a filter must buy
EDGE_DROP = 6.0                 # the usable range ends this far below the mids
SNR_MIN = 10.0


def per_octave(x, rate, width):
    """dB of the power per octave around each GRID frequency; pink noise is flat here."""
    f, p = welch(x, rate, nperseg=min(16384, len(x)))
    cum = np.concatenate([[0.0], np.cumsum(p) * (f[1] - f[0])])
    edge = f - (f[1] - f[0]) / 2
    a = np.searchsorted(edge, GRID * 2 ** (-width / 2))
    b = np.maximum(a + 1, np.searchsorted(edge, GRID * 2 ** (width / 2)))
    b = np.minimum(b, len(cum) - 1)
    a = np.minimum(a, b - 1)
    return 10 * np.log10((cum[b] - cum[a]) / width + 1e-20)


def response(filters, fs):
    if not filters:
        return np.zeros(len(GRID))
    sos = np.array([biquad(p["type"], float(p["freq"]), fs, float(p.get("q", 0.7071)), float(p.get("gain_db", 0)))
                    for p in filters])
    return 20 * np.log10(np.abs(sosfreqz(sos, worN=2 * np.pi * GRID / fs)[1]) + 1e-12)


def fit(error, usable, fs):
    """Greedy: the largest deviation left gets a peak filter as wide as it is, as long as
    that makes the curve flatter."""
    filters = []
    scored = usable.copy()
    usable = usable.copy()
    err = error.copy()
    rms = lambda v: float(np.sqrt(np.mean(v[scored] ** 2)))
    while len(filters) < MAX_FILTERS and usable.any():
        i = int(np.argmax(np.abs(err) * usable))
        e = float(err[i])
        if abs(e) < MIN_ERROR:
            break
        lo, hi = i, i
        while lo > 0 and usable[lo - 1] and err[lo - 1] * e > 0 and abs(err[lo - 1]) >= abs(e) / 2:
            lo -= 1
        while hi < len(err) - 1 and usable[hi + 1] and err[hi + 1] * e > 0 and abs(err[hi + 1]) >= abs(e) / 2:
            hi += 1
        width = max((hi - lo + 1) / 24, 1 / 12)
        if e > 0 and width < NARROW_DIP_OCT:
            usable[lo:hi + 1] = False
            continue
        q = float(np.clip(math.sqrt(2 ** width) / (2 ** width - 1), Q_MIN, Q_MAX))
        top = LOW_BOOST if GRID[i] < 100 else MAX_BOOST
        gain = round(float(np.clip(e, MAX_CUT, top)) * 2) / 2
        if gain == 0:
            usable[lo:hi + 1] = False
            continue
        f = {"type": "peak", "freq": round(float(GRID[i])), "q": round(q, 2), "gain_db": gain, "auto": True}
        usable[max(0, i - 6):i + 7] = False       # nothing else within a quarter octave
        rest = err - response([f], fs)
        if rms(err) - rms(rest) >= MIN_GAIN:
            filters.append(f)
            err = rest
    return sorted(filters, key=lambda p: p["freq"])


def _band_edge(curve, ref, order):
    """Walking in from one end: where the curve first stays within reach of the mids."""
    run = 0
    for i in order:
        run = run + 1 if curve[i] >= ref - EDGE_DROP else 0
        if run == 6:
            return round(float(GRID[i]))
    return None


def detail(dsp, key, meta):
    cfg = dsp.cfg
    path = os.path.join(room.rec_dir(dsp), f"{key}.f32")
    rec = np.fromfile(path, dtype=np.float32).astype(np.float64)
    rate = float(meta["rate"])
    noise = rec[int((room.REC_NOISE_AT + 1) * rate):int((room.REC_NOISE_AT + room.REC_NOISE_S) * rate)]
    quiet = rec[int(0.1 * rate):int(0.9 * rate)]
    fine, smooth = per_octave(noise, rate, FINE_OCT), per_octave(noise, rate, SMOOTH_OCT)
    floor = per_octave(quiet, rate, SMOOTH_OCT)

    channel = meta["channel"]
    xo = float(cfg["bass_management"]["crossover_hz"]) if cfg["bass_management"]["enabled"] else 0.0
    if channel == "LFE":
        band, mid = (40.0, max(xo * 0.9, 100.0)), (50.0, max(xo * 0.9, 100.0))
    else:
        band, mid = (max(xo * 1.1, 150.0), room.F_MAX), (300.0, 4000.0)
    fs = dsp.fs
    was = meta.get("auto_peq", [])
    base = smooth - response(was, fs)
    target = np.array([room.target_db(f) for f in GRID])
    clean = smooth - floor >= SNR_MIN
    usable = (GRID >= band[0]) & (GRID <= band[1]) & clean
    inmid = usable & (GRID >= mid[0]) & (GRID <= mid[1])
    warnings = []
    if meta["at"] != "seat":
        warnings.append("듣는 자리에서 녹음한 것이 아니라 보정에는 쓰지 않습니다")
    if inmid.sum() < 12:
        return {"key": key, **{k: meta[k] for k in ("channel", "at", "time", "noise_db", "room_db")},
                "ok": False, "warnings": ["노이즈가 주변 소음에 묻혀 분석할 수 없습니다. 볼륨을 올려 다시 녹음하세요"]}
    offset = float(np.mean((base - target)[inmid]))
    error = target + offset - base
    filters = fit(error, usable, fs) if meta["at"] == "seat" else []
    after = base + response(filters, fs)
    rms = lambda v: round(float(np.sqrt(np.mean(v[usable] ** 2))), 1)
    if "geq" in meta and meta["geq"] != cfg["geq"]["gains_db"]:
        warnings.append("녹음한 뒤에 그래픽 EQ가 바뀌었습니다. 다시 녹음하는 편이 정확합니다")

    dev = -error
    picks = []
    for i in range(1, len(GRID) - 1):
        if usable[i] and abs(dev[i]) >= 3 and abs(dev[i]) >= abs(dev[i - 1]) and abs(dev[i]) > abs(dev[i + 1]):
            picks.append((abs(dev[i]), round(float(GRID[i])), round(float(dev[i]), 1)))
    picks.sort(reverse=True)
    show = lambda v: [round(float(x - offset), 1) for x in v]
    return {
        "key": key, "channel": channel, "at": meta["at"], "time": meta["time"], "ok": True,
        "noise_db": meta["noise_db"], "room_db": meta["room_db"],
        "level_db": round(offset, 1), "band": band,
        "fine": show(fine), "smooth": show(base), "after": show(after), "floor": show(floor),
        "target": [round(float(v), 1) for v in target], "usable": [bool(u) for u in usable],
        "filters": filters, "rms_before": rms(error), "rms_after": rms(target + offset - after),
        "low_edge": _band_edge(base, offset, range(len(GRID))),
        "high_edge": None if channel == "LFE" else _band_edge(base, offset, range(len(GRID) - 1, -1, -1)),
        "extremes": [{"freq": f, "db": d} for _, f, d in picks[:6]],
        "warnings": warnings,
    }


def report(dsp):
    index = room.recs(dsp)
    order = {c: i for i, c in enumerate(room.SEATS)}
    keys = sorted(index, key=lambda k: (order[index[k]["at"]], room.CH.index(index[k]["channel"])))
    return {"grid": [round(float(f), 1) for f in GRID], "recs": [detail(dsp, k, index[k]) for k in keys],
            "crossover_hz": dsp.cfg["bass_management"]["crossover_hz"]}


def apply(dsp, keys):
    """Replaces the fitted filters of the channels recorded in `keys`; hand-set ones stay."""
    index = room.recs(dsp)
    peqs, done = {}, []
    for key in keys:
        if key not in index:
            raise ValueError(f"녹음이 없습니다: {key}")
        d = detail(dsp, key, index[key])
        if not d["ok"] or index[key]["at"] != "seat":
            continue
        c = d["channel"]
        peqs[c] = [p for p in dsp.cfg["channels"][c]["peq"] if not p.get("auto")] + d["filters"]
        done.append(c)
    if not peqs:
        raise ValueError("적용할 수 있는 녹음이 없습니다. 듣는 자리에서 녹음하세요")
    was = dsp.cfg["mute"]
    try:
        dsp.update({"mute": True})                 # new filters restart from silence: no click
        room.sleep(0.12)
        out = room.apply(dsp, peqs=peqs)
        room.sleep(0.12)
    finally:
        out = dsp.update({"mute": was})
    return out, done


PAGE = r"""<!doctype html>
<html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#111">
<title>녹음 분석 보고서</title>
<style>
:root{--bg:#f4f4f6;--card:#fff;--fg:#111;--mut:#667;--acc:#0a7cff;--bad:#d33;--ok:#1a9e55;--line:#e3e3e8;--grid:#ececf1;
 --c1:#0a7cff;--c2:#e0457b;--c3:#e08a00;--c4:#7a4dd8;--c5:#0aa58a;--c6:#c2410c}
@media (prefers-color-scheme:dark){:root{--bg:#0d0d10;--card:#1a1a1f;--fg:#eee;--mut:#99a;--line:#33333a;--grid:#2a2a31;
 --c1:#5aa9ff;--c2:#ff7aa8;--c3:#ffb347;--c4:#b08cff;--c5:#45d6b5;--c6:#ff8f5e}}
*{box-sizing:border-box}body{margin:0;font:16px/1.5 -apple-system,system-ui,sans-serif;background:var(--bg);color:var(--fg)}
main{max-width:760px;margin:0 auto;padding:16px}
.card{background:var(--card);border-radius:14px;padding:16px;margin-bottom:14px;scroll-margin-top:12px}
h1{font-size:22px;margin:4px 4px 14px}h2{font-size:17px;margin:0 0 2px}.sub{font-size:13px;color:var(--mut);margin-bottom:10px}
button{font:inherit;border:0;border-radius:10px;padding:11px 14px;background:var(--line);color:var(--fg);touch-action:manipulation}
button.pri{background:var(--acc);color:#fff}button:disabled{opacity:.45}
.row{display:flex;gap:8px;margin-top:10px}.row>*{flex:1}
canvas{width:100%;height:280px;display:block;touch-action:pan-y}
.lg{font-size:13px;color:var(--mut);display:flex;gap:12px;flex-wrap:wrap;margin-top:6px}.lg i{display:inline-block;width:14px;height:3px;margin-right:4px;vertical-align:middle;border-radius:2px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(104px,1fr));gap:8px;margin:12px 0}
.tile{background:var(--bg);border-radius:10px;padding:8px 10px;font-size:12px;color:var(--mut)}.tile b{display:block;font-size:18px;color:var(--fg);font-variant-numeric:tabular-nums}
.wrap{overflow-x:auto}table{width:100%;border-collapse:collapse;font-size:13px;font-variant-numeric:tabular-nums}
td,th{padding:5px 4px;text-align:right;white-space:nowrap;border-top:1px solid var(--line)}th{color:var(--mut);font-weight:500;border-top:0}
th:first-child,td:first-child{text-align:left}a{color:var(--acc)}
h3{font-size:13px;color:var(--mut);margin:14px 0 4px;font-weight:600}
ul{margin:8px 0 0;padding-left:18px;font-size:14px;color:var(--bad)}.msg{min-height:1.5em;font-size:14px;margin-top:8px}.ok{color:var(--ok)}.bad{color:var(--bad)}
</style></head><body><main>
<h1>녹음 분석 보고서</h1>
<div class="card"><h2>채널 비교</h2><div class="sub">중역을 맞춘 뒤 비교한 응답입니다. 그래프를 누르면 값이 나옵니다. 저역과 고역은 −6 dB 지점입니다.</div>
 <canvas id="all"></canvas><div class="lg" id="alllg"></div>
 <div class="wrap" style="margin-top:12px"><table id="sum"></table></div>
 <div class="row"><button class="pri" id="applyall">듣는 자리 녹음 전부 적용</button><button id="undo">되돌리기</button></div>
 <div class="msg" id="m"></div></div>
<div id="cards"></div>
<a id="back" href="/room">측정 화면으로</a>
</main><script>
const NAME={FL:"앞 왼쪽",FR:"앞 오른쪽",FC:"센터",LFE:"서브",RL:"뒤 왼쪽",RR:"뒤 오른쪽",seat:"듣는 자리"};
const COL={FL:"--c1",FR:"--c2",FC:"--c3",LFE:"--c4",RL:"--c5",RR:"--c6"};
const $=id=>document.getElementById(id),css=n=>getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const LO=20,HI=20000,YMIN=-24,YMAX=15;let grid=[];
const hz=f=>f>=1000?(f/1000).toFixed(f>=10000?0:1).replace(".0","")+"k":Math.round(f)+"";
async function api(p,b){const r=await fetch(p,b===undefined?{cache:"no-store"}:{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(b)});
 const j=await r.json();if(!r.ok)throw new Error(j.error||r.status);return j}
function plot(c,series,opt={}){
 const dpr=window.devicePixelRatio||1,W=c.clientWidth,H=c.clientHeight;c.width=W*dpr;c.height=H*dpr;
 const g=c.getContext("2d");g.scale(dpr,dpr);const L=34,R=8,T=8,B=22;
 const x=f=>L+(W-L-R)*Math.log(f/LO)/Math.log(HI/LO),y=d=>T+(H-T-B)*(YMAX-Math.max(YMIN,Math.min(YMAX,d)))/(YMAX-YMIN);
 g.font="11px -apple-system,system-ui,sans-serif";g.textBaseline="middle";
 if(opt.band){g.fillStyle=css("--acc")+"14";g.fillRect(x(opt.band[0]),T,x(opt.band[1])-x(opt.band[0]),H-T-B)}
 g.lineWidth=1;g.strokeStyle=css("--grid");g.fillStyle=css("--mut");
 for(let d=-24;d<=15;d+=6){g.beginPath();g.moveTo(L,y(d));g.lineTo(W-R,y(d));g.stroke();g.textAlign="right";g.fillText((d>0?"+":"")+d,L-5,y(d))}
 g.textAlign="center";for(const f of[20,50,100,200,500,1000,2000,5000,10000,20000]){g.beginPath();g.moveTo(x(f),T);g.lineTo(x(f),H-B);g.stroke();
  if(W>420||![50,500,5000,20000].includes(f))g.fillText(hz(f),Math.min(x(f),W-R-10),H-B/2)}
 for(const s of series){const pts=s.v.map((d,i)=>d===null?null:[x(grid[i]),y(d)]);
  if(s.fill){const top=T,grad=g.createLinearGradient(0,top,0,H-B);grad.addColorStop(0,s.color+"55");grad.addColorStop(1,s.color+"05");g.fillStyle=grad;
   g.beginPath();pts.forEach(p=>p&&g.lineTo(p[0],p[1]));g.lineTo(x(grid[grid.length-1]),H-B);g.lineTo(x(grid[0]),H-B);g.closePath();g.fill()}
  g.strokeStyle=s.color;g.lineWidth=s.w||2;g.lineJoin="round";g.setLineDash(s.dash||[]);g.beginPath();let on=false;
  pts.forEach(p=>{if(!p){on=false;return}on?g.lineTo(p[0],p[1]):g.moveTo(p[0],p[1]);on=true});g.stroke();g.setLineDash([])}
 for(const f of opt.marks||[]){g.fillStyle=f.gain_db<0?css("--bad"):css("--ok");const X=x(f.freq);g.beginPath();g.moveTo(X-4,T+1);g.lineTo(X+4,T+1);g.lineTo(X,T+8);g.fill()}
 c._hit=e=>{const b=c.getBoundingClientRect(),f=LO*(HI/LO)**Math.max(0,Math.min(1,(e.clientX-b.left-L)/(W-L-R)));
  let i=0;for(let k=0;k<grid.length;k++)if(Math.abs(grid[k]-f)<Math.abs(grid[i]-f))i=k;
  plot(c,series,opt);const G=c.getContext("2d");G.strokeStyle=css("--fg");G.lineWidth=1;G.beginPath();G.moveTo(x(grid[i]),T);G.lineTo(x(grid[i]),H-B);G.stroke();
  const rows=series.filter(s=>s.label&&s.v[i]!==null).map(s=>[s.label,s.v[i],s.color]);G.font="12px -apple-system,system-ui,sans-serif";
  const bw=118,bh=20+rows.length*16,bx=x(grid[i])+bw+14>W?x(grid[i])-bw-8:x(grid[i])+8;G.fillStyle=css("--card");G.strokeStyle=css("--line");G.beginPath();G.roundRect(bx,T+6,bw,bh,8);G.fill();G.stroke();
  G.textBaseline="middle";G.textAlign="left";G.fillStyle=css("--fg");G.fillText(hz(grid[i])+" Hz",bx+8,T+17);
  rows.forEach((r,k)=>{G.fillStyle=r[2];G.fillText(r[0],bx+8,T+33+k*16);G.textAlign="right";G.fillStyle=css("--fg");G.fillText((r[1]>0?"+":"")+r[1].toFixed(1),bx+bw-8,T+33+k*16);G.textAlign="left"})};
 c.onpointerdown=c.onpointermove=e=>{if(e.pointerType==="mouse"||e.buttons||e.type==="pointerdown")c._hit(e)};}
const ed=f=>f?hz(f)+" Hz":"–";
const only=(v,u)=>v.map((d,i)=>u[i]?d:null);
function render(d){grid=d.grid;const recs=d.recs.filter(r=>r.ok),seat=recs.filter(r=>r.at==="seat");
 const show=seat.length?seat:recs;
 const draw=()=>{plot($("all"),show.map(r=>({v:r.smooth,color:css(COL[r.channel]),w:2,label:NAME[r.channel]})).concat([{v:show[0]?show[0].target:[],color:css("--mut"),w:1.5,dash:[6,4]}]));
  for(const r of recs)card(r)};
 $("alllg").innerHTML=show.map(r=>`<span><i style="background:${css(COL[r.channel])}"></i>${NAME[r.channel]}</span>`).join("")+`<span><i style="background:${css("--mut")}"></i>목표</span>`;
 $("sum").innerHTML="<tr><th>녹음</th><th>저역</th><th>고역</th><th>평탄도</th><th>보정 후</th></tr>"+d.recs.map(r=>r.ok?
  `<tr><td><a href="#${r.key}">${NAME[r.channel]}${r.at==="seat"?"":" @ "+NAME[r.at]}</a></td><td>${ed(r.low_edge)}</td><td>${ed(r.high_edge)}</td><td>±${r.rms_before}</td><td>±${r.rms_after}</td></tr>`:
  `<tr><td>${NAME[r.channel]}</td><td colspan="4">분석 불가</td></tr>`).join("");
 $("cards").innerHTML=d.recs.map(r=>`<div class="card" id="${r.key}"><h2>${NAME[r.channel]}</h2><div class="sub">폰 위치 ${NAME[r.at]} · ${r.time} · 노이즈 ${r.noise_db} dB, 방 소음 ${r.room_db} dB</div>`+
  (r.ok?`<canvas data-k="${r.key}"></canvas><div class="lg"><span><i style="background:${css(COL[r.channel])}"></i>측정</span><span><i style="background:${css("--ok")}"></i>적용 후 예상</span><span><i style="background:${css("--mut")}"></i>목표</span><span>▼ 필터</span></div>
  <div class="tiles"><div class="tile"><b>${ed(r.low_edge)}</b>저역 −6 dB</div><div class="tile"><b>${ed(r.high_edge)}</b>고역 −6 dB</div><div class="tile"><b>±${r.rms_before}</b>평탄도 dB</div><div class="tile"><b>±${r.rms_after}</b>보정 후 dB</div></div>
  <h3>피크와 딥</h3><div class="wrap"><table>${r.extremes.length?"<tr><th>주파수</th><th>목표 대비</th></tr>"+r.extremes.map(e=>`<tr><td>${hz(e.freq)} Hz</td><td>${e.db>0?"+":""}${e.db} dB</td></tr>`).join(""):"<tr><td>3 dB 넘는 곳이 없습니다</td></tr>"}</table></div>
  <h3>제안 PEQ</h3><div class="wrap"><table>${r.filters.length?"<tr><th>주파수</th><th>게인</th><th>Q</th></tr>"+r.filters.map(f=>`<tr><td>${hz(f.freq)} Hz</td><td>${f.gain_db>0?"+":""}${f.gain_db} dB</td><td>${f.q}</td></tr>`).join(""):"<tr><td>필요 없음</td></tr>"}</table></div>`:"")+
  `<ul>${r.warnings.map(w=>`<li></li>`).join("")}</ul>`+(r.ok&&r.at==="seat"?`<div class="row"><button class="pri" data-apply="${r.key}">이 채널에 적용</button></div>`:"")+`</div>`).join("");
 d.recs.forEach(r=>{[...$(r.key).querySelectorAll("li")].forEach((li,i)=>li.textContent=r.warnings[i])});
 draw();if(location.hash){const el=document.getElementById(decodeURIComponent(location.hash.slice(1)));if(el)el.scrollIntoView()}
 addEventListener("resize",draw);$("applyall").disabled=!seat.length;$("applyall").onclick=()=>doApply(seat.map(r=>r.key))}
function card(r){const c=document.querySelector(`canvas[data-k="${r.key}"]`);if(!c)return;const col=css(COL[r.channel]);
 plot(c,[{v:r.floor,color:css("--mut"),w:1,label:"방 소음"},{v:r.fine,color:col,w:1.75,fill:true,label:"측정"},{v:only(r.after,r.usable),color:css("--ok"),w:2,label:"예상"},{v:r.target,color:css("--mut"),w:1.5,dash:[6,4],label:"목표"}],{band:r.band,marks:r.filters})}
const say=(t,k)=>{$("m").textContent=t;$("m").className="msg "+k};
async function doApply(keys){try{const j=await api("/api/room/rec/apply",{keys});say(`적용했습니다: ${j.channels.map(c=>NAME[c]).join(", ")}. 다시 녹음하면 결과를 확인할 수 있습니다.`,"ok");$("m").scrollIntoView({block:"center"})}catch(e){say("오류: "+e.message,"bad")}}
document.addEventListener("click",e=>{const k=e.target.dataset&&e.target.dataset.apply;if(k)doApply([k])});
$("undo").onclick=async()=>{try{await api("/api/room/undo",{});say("이전 값으로 되돌렸습니다.","ok")}catch(e){say(e.message,"bad")}};
api("/api/room/report").then(render).catch(e=>say("오류: "+e.message,"bad"));
</script></body></html>
"""

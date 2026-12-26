#!/usr/bin/env python3
"""
Fetch ASTR (Astra Space, delisted 2024) daily history from Kibot's free guest
account and render a self-contained local HTML chart.

The output is a LOCAL file on purpose. Kibot's licence forbids sending price
data to visitors or app users, so this is not published anywhere.
"""

import csv
import io
import json
import math
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime

# ---------------------------------------------------------------- config ---
TICKER = "ASTR"
LAST_TRADE_EXPECTED = "2024-07-17"   # taken private / delisted July 2024

API = "https://api.kibot.com/"
USER, PASSWORD = "guest", "guest"
START = "01/01/1900"
REQUEST_PAUSE = 2.0
TIMEOUT = 120
OUT_DIR = "data"
CHART_PATH = "astr_chart.html"


def api_get(**params):
    url = API + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "kibot-astr-chart/1.0"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return r.read().decode("utf-8", errors="replace")


def fetch(symbol, unadjusted=False):
    p = {"action": "history", "symbol": symbol, "interval": "daily",
         "startdate": START, "user": USER, "password": PASSWORD}
    if unadjusted:
        p["unadjusted"] = "1"
    body = api_get(**p)
    head = body.lstrip()[:3]
    if head.isdigit() and head != "200":
        raise RuntimeError(f"{symbol}: Kibot returned: {body.strip()[:200]}")
    return body


def parse(body):
    rows = []
    for rec in csv.reader(io.StringIO(body)):
        if len(rec) < 6:
            continue
        try:
            d = datetime.strptime(rec[0], "%m/%d/%Y").date()
            rows.append({"date": d, "open": float(rec[1]), "high": float(rec[2]),
                         "low": float(rec[3]), "close": float(rec[4]),
                         "volume": float(rec[5] or 0)})
        except ValueError:
            continue
    rows.sort(key=lambda r: r["date"])
    return rows


def write_csv(rows, path):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "open", "high", "low", "close", "volume"])
        for r in rows:
            w.writerow([r["date"].isoformat(), r["open"], r["high"],
                        r["low"], r["close"], r["volume"]])


def find_split(adj, raw):
    """Derive the split from the adjusted/unadjusted ratio, not from the price
    jump: the ratio is the cumulative adjustment factor, so it steps to 1.00 on
    the effective date. Reading the overnight price jump instead understates the
    factor, because the stock also moves on that day."""
    ru = {r["date"]: r["close"] for r in raw}
    ratios = [(r["date"], r["close"] / ru[r["date"]])
              for r in adj if r["date"] in ru and ru[r["date"]] > 0]
    prev = None
    for d, ratio in ratios:
        if prev and prev[1] > 1.05 and ratio < 1.05:
            return d, prev[1]          # effective date, factor applied before it
        prev = (d, ratio)
    return None, None


# ------------------------------------------------------------------ chart ---
def render(rows, split_at, meta, path):
    # Kibot adjusts volume by the split ratio too, which divides every pre-split
    # day by 15 and flattens the panel. Plot actual shares traded instead.
    pts = [{"d": r["date"].isoformat(), "o": r["open"], "h": r["high"],
            "l": r["low"], "c": r["close"],
            "v": meta.get(r["date"], r["volume"]) if meta else r["volume"]}
           for r in rows]

    html = """<!DOCTYPE html>
<meta charset="utf-8">
<title>ASTR daily close - Kibot</title>
<style>
  .viz-root {
    color-scheme: light;
    --surface-1: #ffffff; --text-primary: #191919; --text-secondary: #666666;
    --series-1: #257de0; --grid: #e6e6e6; --vol: #c9c9c9;
    background: var(--surface-1); color: var(--text-primary);
    font: 14px/1.5 ui-sans-serif, system-ui, -apple-system, sans-serif;
    padding: 28px 32px 32px; margin: 0;
  }
  @media (prefers-color-scheme: dark) {
    :root:where(:not([data-theme="light"])) .viz-root {
      color-scheme: dark;
      --surface-1: #191919; --text-primary: #efefef; --text-secondary: #9c9c9c;
      --series-1: #338ced; --grid: #333333; --vol: #4a4a4a;
    }
  }
  :root[data-theme="dark"] .viz-root {
    color-scheme: dark;
    --surface-1: #191919; --text-primary: #efefef; --text-secondary: #9c9c9c;
    --series-1: #338ced; --grid: #333333; --vol: #4a4a4a;
  }
  h1 { font-size: 19px; font-weight: 600; margin: 0 0 4px; letter-spacing: -0.01em; }
  .sub { color: var(--text-secondary); font-size: 13px; margin: 0 0 18px; }
  .hero { display: flex; gap: 36px; margin: 0 0 20px; flex-wrap: wrap; }
  .hero div { display: flex; flex-direction: column; gap: 2px; }
  .hero .k { font-size: 11px; text-transform: uppercase; letter-spacing: .06em;
             color: var(--text-secondary); }
  .hero .v { font-size: 22px; font-weight: 600; font-variant-numeric: tabular-nums; }
  .controls { display: flex; gap: 8px; align-items: center; margin: 0 0 14px; }
  button { font: inherit; font-size: 13px; padding: 5px 12px; cursor: pointer;
    border: 1px solid var(--grid); background: transparent;
    color: var(--text-primary); border-radius: 7px; }
  button[aria-pressed="true"] { border-color: var(--series-1); color: var(--series-1); }
  svg { display: block; width: 100%; height: auto; overflow: visible; }
  .gl { stroke: var(--grid); stroke-width: 1; }
  .al { fill: var(--text-secondary); font-size: 11px; font-variant-numeric: tabular-nums; }
  .line { fill: none; stroke: var(--series-1); stroke-width: 2;
          stroke-linejoin: round; stroke-linecap: round; }
  .vbar { fill: var(--vol); }
  .ann { stroke: var(--text-secondary); stroke-width: 1; stroke-dasharray: 3 3; }
  .annt { fill: var(--text-secondary); font-size: 10.5px; }
  .cross { stroke: var(--text-secondary); stroke-width: 1; }
  .dot { fill: var(--series-1); stroke: var(--surface-1); stroke-width: 2; }
  .tip { position: fixed; pointer-events: none; z-index: 9;
    background: var(--surface-1); color: var(--text-primary);
    border: 1px solid var(--grid); border-radius: 9px; padding: 9px 11px;
    font-size: 12.5px; font-variant-numeric: tabular-nums;
    box-shadow: 0 6px 22px rgba(0,0,0,.14); opacity: 0; transition: opacity .1s; }
  .tip b { display: block; margin-bottom: 5px; font-size: 12px; }
  .tip s { display: block; text-decoration: none; color: var(--text-secondary); }
  details { margin-top: 24px; }
  summary { cursor: pointer; color: var(--text-secondary); font-size: 13px; }
  table { border-collapse: collapse; margin-top: 12px; font-size: 12.5px;
          font-variant-numeric: tabular-nums; }
  th, td { text-align: right; padding: 4px 12px 4px 0; }
  th { color: var(--text-secondary); font-weight: 500;
       border-bottom: 1px solid var(--grid); }
  td:first-child, th:first-child { text-align: left; }
  .note { color: var(--text-secondary); font-size: 12px; margin-top: 18px;
          max-width: 70ch; }
</style>
<body class="viz-root">
<h1>Astra Space (ASTR) - daily close</h1>
<p class="sub">__SUB__</p>

<div class="hero">
  <div><span class="k">First close</span><span class="v">$__FIRSTC__</span></div>
  <div><span class="k">Peak close</span><span class="v">$__PEAKC__</span></div>
  <div><span class="k">Final close</span><span class="v">$__LASTC__</span></div>
  <div><span class="k">Peak to final</span><span class="v">__DRAW__</span></div>
</div>

<div class="controls">
  <button id="bLog" aria-pressed="true">Log scale</button>
  <button id="bLin" aria-pressed="false">Linear</button>
</div>

<svg id="c" viewBox="0 0 980 470" role="img"
     aria-label="ASTR daily closing price, July 2021 to July 2024, log scale"></svg>
<div class="tip" id="tip"></div>

<details>
  <summary>View as table (first and last 10 rows)</summary>
  <table><thead><tr><th>Date</th><th>Open</th><th>High</th><th>Low</th>
  <th>Close</th><th>Volume</th></tr></thead><tbody id="tb"></tbody></table>
</details>

<p class="note">__NOTE__</p>

<script>
const DATA = __DATA__, SPLIT = __SPLIT__;
const W=980,H=470, M={t:14,r:16,b:26,l:52}, VH=78, GAP=30;
const PH = H-M.t-M.b-VH-GAP;
const svg=document.getElementById('c'), tip=document.getElementById('tip');
let logMode=true;

const t0=new Date(DATA[0].d).getTime(), t1=new Date(DATA[DATA.length-1].d).getTime();
const X=d=>M.l+((new Date(d).getTime()-t0)/(t1-t0))*(W-M.l-M.r);
const closes=DATA.map(p=>p.c), vmax=Math.max(...DATA.map(p=>p.v));
const lo=Math.min(...closes), hi=Math.max(...closes);

function Y(v){
  if(logMode){
    const a=Math.log10(lo*0.75), b=Math.log10(hi*1.3);
    return M.t+PH-((Math.log10(Math.max(v,1e-6))-a)/(b-a))*PH;
  }
  return M.t+PH-((v-0)/(hi*1.05))*PH;
}
const VY=v=>M.t+PH+GAP+VH-(v/vmax)*VH;

const esc=s=>String(s).replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
const fmt=v=>v>=100?v.toFixed(0):v>=1?v.toFixed(2):v.toFixed(4);
const fmtV=v=>v>=1e6?(v/1e6).toFixed(2)+'M':v>=1e3?(v/1e3).toFixed(0)+'k':String(v);
const day=d=>new Date(d+'T00:00:00').toLocaleDateString('en-US',
  {year:'numeric',month:'short',day:'numeric'});

function draw(){
  const yt = logMode ? [0.3,1,3,10,30,100,300].filter(v=>v>=lo*0.7&&v<=hi*1.4)
                     : [0,50,100,150,200];
  let s='';
  for(const v of yt){
    s+=`<line class="gl" x1="${M.l}" y1="${Y(v).toFixed(1)}" x2="${W-M.r}" y2="${Y(v).toFixed(1)}"/>`
     +`<text class="al" x="${M.l-9}" y="${(Y(v)+3.5).toFixed(1)}" text-anchor="end">$${fmt(v)}</text>`;
  }
  for(const yr of [2022,2023,2024]){
    const x=X(yr+'-01-01');
    s+=`<text class="al" x="${x.toFixed(1)}" y="${H-6}" text-anchor="middle">${yr}</text>`;
  }
  // volume panel, sharing the x axis - a separate chart, never a second y-axis
  const bw=Math.max(1,(W-M.l-M.r)/DATA.length-0.6);
  for(const p of DATA){
    const h=M.t+PH+GAP+VH-VY(p.v);
    if(h>0.2) s+=`<rect class="vbar" x="${(X(p.d)-bw/2).toFixed(2)}" y="${VY(p.v).toFixed(2)}" width="${bw.toFixed(2)}" height="${h.toFixed(2)}" rx="1"/>`;
  }
  s+=`<text class="al" x="${M.l-9}" y="${(M.t+PH+GAP+10).toFixed(1)}" text-anchor="end">Vol</text>`;
  // price line
  s+='<path class="line" d="'+DATA.map((p,i)=>(i?'L':'M')+X(p.d).toFixed(2)+' '+Y(p.c).toFixed(2)).join(' ')+'"/>';
  // annotations
  if(SPLIT){
    const x=X(SPLIT);
    s+=`<line class="ann" x1="${x.toFixed(1)}" y1="${M.t}" x2="${x.toFixed(1)}" y2="${M.t+PH}"/>`
     +`<text class="annt" x="${(x-6).toFixed(1)}" y="${M.t+12}" text-anchor="end">1-for-15 reverse split</text>`;
  }
  const xl=X(DATA[DATA.length-1].d);
  s+=`<line class="ann" x1="${xl.toFixed(1)}" y1="${M.t}" x2="${xl.toFixed(1)}" y2="${M.t+PH}"/>`
   +`<text class="annt" x="${(xl-6).toFixed(1)}" y="${(M.t+PH-6).toFixed(1)}" text-anchor="end">last trade - delisted</text>`;
  s+='<g id="hov"></g>';
  svg.innerHTML=s;
}

function nearest(cx){
  let best=0,bd=1e9;
  DATA.forEach((p,i)=>{const d=Math.abs(X(p.d)-cx); if(d<bd){bd=d;best=i;}});
  return DATA[best];
}
svg.addEventListener('pointermove',e=>{
  const r=svg.getBoundingClientRect(), cx=(e.clientX-r.left)/r.width*W;
  const p=nearest(cx), x=X(p.d), y=Y(p.c);
  document.getElementById('hov').innerHTML=
    `<line class="cross" x1="${x.toFixed(1)}" y1="${M.t}" x2="${x.toFixed(1)}" y2="${M.t+PH}"/>`
   +`<circle class="dot" cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="5"/>`;
  tip.innerHTML=`<b>${esc(day(p.d))}</b>`
    +`<s>O ${fmt(p.o)} &nbsp; H ${fmt(p.h)}</s>`
    +`<s>L ${fmt(p.l)} &nbsp; C ${fmt(p.c)}</s>`
    +`<s>Vol ${fmtV(p.v)}</s>`;
  tip.style.opacity=1;
  tip.style.left=Math.min(e.clientX+16,innerWidth-170)+'px';
  tip.style.top=(e.clientY-12)+'px';
});
svg.addEventListener('pointerleave',()=>{
  tip.style.opacity=0; document.getElementById('hov').innerHTML='';
});
document.getElementById('bLog').onclick=()=>{logMode=true;sync();};
document.getElementById('bLin').onclick=()=>{logMode=false;sync();};
function sync(){
  bLog.setAttribute('aria-pressed',logMode); bLin.setAttribute('aria-pressed',!logMode);
  draw();
}
const head=DATA.slice(0,10), tail=DATA.slice(-10);
document.getElementById('tb').innerHTML=[...head,...tail].map(p=>
  `<tr><td>${esc(p.d)}</td><td>${fmt(p.o)}</td><td>${fmt(p.h)}</td>`
 +`<td>${fmt(p.l)}</td><td>${fmt(p.c)}</td><td>${fmtV(p.v)}</td></tr>`).join('');
draw();
</script>
"""

    first, last = rows[0], rows[-1]
    peak = max(rows, key=lambda r: r["close"])
    draw_pct = (last["close"] / peak["close"] - 1) * 100

    sub = (f'{len(rows)} daily bars &middot; {first["date"]} to {last["date"]} '
           f'&middot; split &amp; dividend adjusted &middot; source: Kibot guest API')
    note = (
        "Prices are Kibot's default fully adjusted series, so every value before the "
        "1-for-15 reverse split of 14 Sep 2023 is restated at 15x what actually traded: "
        "ASTR opened at $12.30, not $184.50. Volume is actual shares traded (Kibot's "
        "adjusted feed divides pre-split volume by 15 as well). Hover any point for its "
        "OHLC bar; volume shares the x axis as its own panel, not a second y axis. "
        "This file is local and is not published: Kibot's licence does not permit "
        "sending their price data to other people."
    )

    out = (html
           .replace("__DATA__", json.dumps(pts, separators=(",", ":")))
           .replace("__SPLIT__", json.dumps(split_at.isoformat() if split_at else None))
           .replace("__SUB__", sub)
           .replace("__FIRSTC__", f'{first["close"]:,.2f}')
           .replace("__PEAKC__", f'{peak["close"]:,.2f}')
           .replace("__LASTC__", f'{last["close"]:.4f}')
           .replace("__DRAW__", f"{draw_pct:.1f}%")
           .replace("__NOTE__", note))
    with open(path, "w") as f:
        f.write(out)


# ------------------------------------------------------------------- main ---
def main():
    os.makedirs(OUT_DIR, exist_ok=True)

    body = api_get(action="login", user=USER, password=PASSWORD)
    # 407 means a session from a previous run is still live (20-min idle
    # timeout); that session is usable, so it is not an error.
    if not body.lstrip().startswith(("200", "407")):
        raise SystemExit(f"Kibot login failed:\n{body}")
    print(body.strip().splitlines()[0])

    print(f"Fetching {TICKER} (adjusted)...")
    adj = parse(fetch(TICKER))
    if not adj:
        raise SystemExit(f"{TICKER}: no rows returned - ticker may be unavailable to guest")
    time.sleep(REQUEST_PAUSE)

    print(f"Fetching {TICKER} (unadjusted)...")
    raw = parse(fetch(TICKER, unadjusted=True))

    write_csv(adj, os.path.join(OUT_DIR, f"{TICKER}.csv"))
    write_csv(raw, os.path.join(OUT_DIR, f"{TICKER}_unadjusted.csv"))

    split_at, ratio = find_split(adj, raw)

    peak = max(adj, key=lambda r: r["close"])
    dates = [r["date"] for r in adj]
    dupes = {d for d in dates if dates.count(d) > 1}
    zero = [r for r in adj if min(r["open"], r["high"], r["low"], r["close"]) <= 0]
    zvol = [r for r in adj if r["volume"] == 0]
    worst, worst_at = 0, None
    for a, b in zip(dates, dates[1:]):
        if (b - a).days > worst:
            worst, worst_at = (b - a).days, a

    print(f"\n{'':<22}{'ADJUSTED':<26}{'UNADJUSTED':<26}")
    print("-" * 74)
    print(f"{'rows':<22}{len(adj):<26}{len(raw):<26}")
    print(f"{'first date':<22}{str(adj[0]['date']):<26}{str(raw[0]['date']):<26}")
    print(f"{'last date':<22}{str(adj[-1]['date']):<26}{str(raw[-1]['date']):<26}")
    print(f"{'first close':<22}{adj[0]['close']:<26.4f}{raw[0]['close']:<26.4f}")
    print(f"{'last close':<22}{adj[-1]['close']:<26.4f}{raw[-1]['close']:<26.4f}")
    print(f"\npeak close       {peak['close']:.2f} on {peak['date']}")
    print(f"final close      {adj[-1]['close']:.4f} on {adj[-1]['date']}")
    print(f"peak to final    {(adj[-1]['close']/peak['close']-1)*100:.2f}%")
    if split_at:
        print(f"reverse split    detected {split_at}, ratio 1-for-{ratio:.4g}")
    print(f"expected last    {LAST_TRADE_EXPECTED} "
          f"({'match' if str(adj[-1]['date']) == LAST_TRADE_EXPECTED else 'MISMATCH'})")

    print("\nquality flags")
    flags = []
    if dupes:
        flags.append(f"{len(dupes)} duplicate date(s)")
    if zero:
        flags.append(f"{len(zero)} zero/negative price row(s)")
    if zvol:
        flags.append(f"{len(zvol)} zero-volume row(s)")
    if worst > 10:
        flags.append(f"largest gap {worst} calendar days after {worst_at}")
    print("  " + ("; ".join(flags) if flags else
                  "no duplicates, no zero/missing prices, no unexpected gaps"))

    raw_vol = {r["date"]: r["volume"] for r in raw}
    render(adj, split_at, raw_vol, CHART_PATH)
    print(f"\nchart -> {CHART_PATH}")
    api_get(action="logout")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Option Chain Lab — personal analysis server."""
from __future__ import annotations
import json, math, os, threading, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
IST = timezone(timedelta(hours=5, minutes=30))
NT_BASE = "https://webapi.niftytrader.in/webapi"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
SYMBOLS = {"NIFTY": {"lot": 65, "step": 50, "exchange": "NSE"}, "BANKNIFTY": {"lot": 15, "step": 100, "exchange": "NSE"}, "SENSEX": {"lot": 20, "step": 100, "exchange": "BSE"}}
CACHE_LOCK = threading.Lock()
MEMO = {}

def now_ist():
    return datetime.now(IST)

def market_state(ts=None):
    t = ts or now_ist()
    open_t = t.replace(hour=9, minute=15, second=0, microsecond=0)
    close_t = t.replace(hour=15, minute=30, second=0, microsecond=0)
    open_now = t.weekday() < 5 and open_t <= t <= close_t
    return {"open": open_now, "label": "MARKET OPEN" if open_now else "MARKET CLOSED", "ist": t.strftime("%d %b %Y, %I:%M:%S %p IST"), "weekday": t.weekday()}

def http_json(url, timeout=18):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json", "Origin": "https://www.niftytrader.in", "Referer": "https://www.niftytrader.in/"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))

def snapshot_path(symbol, expiry):
    safe = f"{symbol}_{expiry or 'latest'}".replace(":", "-").replace("/", "-")
    return DATA / f"{safe}.json"

def save_snap(symbol, expiry, payload):
    snapshot_path(symbol, expiry).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    (DATA / f"{symbol}_LAST.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

def load_snap(symbol, expiry):
    for path in (snapshot_path(symbol, expiry), DATA / f"{symbol}_LAST.json"):
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
    return None

def nt_get(path, params=None):
    q = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v not in (None, "")})
    url = f"{NT_BASE}/{path}" + (f"?{q}" if q else "")
    data = http_json(url)
    if not isinstance(data, dict):
        raise RuntimeError("bad payload")
    return data

def parse_expiry_list(raw):
    out = []
    for item in raw or []:
        if isinstance(item, str):
            out.append(item[:10])
        elif isinstance(item, dict):
            for k in ("expiry", "expiry_date", "End_TimeStamp"):
                if item.get(k):
                    out.append(str(item[k])[:10])
                    break
    seen, uniq = set(), []
    for e in out:
        if e not in seen:
            seen.add(e); uniq.append(e)
    return uniq

def fetch_expiries(symbol):
    return parse_expiry_list(nt_get("symbol/symbol-expiry-list", {"symbol": symbol}).get("resultData"))

def num(v, default=0.0):
    try:
        if v is None or v == "":
            return default
        return float(v)
    except (TypeError, ValueError):
        return default

def fetch_spot(symbol):
    rd = nt_get("symbol/today-spot-data", {"symbol": symbol}).get("resultData") or {}
    ltp, prev = num(rd.get("last_trade_price")), num(rd.get("close"))
    chg, chg_pct = num(rd.get("change_value")), num(rd.get("change_per"))
    if chg == 0 and prev and ltp:
        chg = ltp - prev
        chg_pct = (chg / prev) * 100 if prev else 0
    return {"ltp": ltp, "open": num(rd.get("open")), "high": num(rd.get("high")), "low": num(rd.get("low")), "prev_close": prev, "change": chg, "change_pct": chg_pct, "as_of": rd.get("created_at")}

def fetch_futures(symbol):
    rows = nt_get("symbol/future-expiry-data", {"symbol": symbol}).get("resultData") or []
    out = []
    for r in rows:
        out.append({"symbol": r.get("trading_symbol"), "expiry": str(r.get("expiry") or "")[:10], "ltp": num(r.get("last_price")), "prev_close": num(r.get("prev_close")), "oi": num(r.get("oi")), "prev_oi": num(r.get("prev_oi")), "volume": num(r.get("valume") or r.get("volume")), "high": num(r.get("high")), "low": num(r.get("low"))})
    return out

def fetch_chain(symbol, expiry):
    params = {"symbol": symbol}
    if expiry:
        params["expiryDate"] = expiry if "T" in expiry else f"{expiry}T00:00:00"
    rd = nt_get("option/option-chain-data", params).get("resultData") or {}
    return rd.get("opDatas") or [], rd.get("opTotals") or {}

def erf(x):
    sign = 1 if x >= 0 else -1
    x = abs(x)
    a1, a2, a3, a4, a5, p = 0.254829592, -0.284496736, 1.421413741, -1.453152027, 1.061405429, 0.3275911
    t = 1.0 / (1.0 + p * x)
    y = 1.0 - (((((a5 * t + a4) * t) + a3) * t + a2) * t + a1) * t * math.exp(-x * x)
    return sign * y

def norm_cdf(x):
    return 0.5 * (1.0 + erf(x / math.sqrt(2.0)))

def prob_inside(width, sigma):
    if sigma <= 0 or width <= 0:
        return 0.0
    return max(0.0, min(1.0, 2 * norm_cdf(width / sigma) - 1))

def max_pain(rows):
    strikes = [r["strike"] for r in rows]
    best_k, best_p, curve = None, None, {}
    for k in strikes:
        pain = 0.0
        for r in rows:
            s = r["strike"]
            if s < k: pain += (k - s) * r["ce_oi"]
            elif s > k: pain += (s - k) * r["pe_oi"]
        curve[k] = pain
        if best_p is None or pain < best_p:
            best_p, best_k = pain, k
    return best_k or 0.0, curve

def dte_parts(expiry):
    t = now_ist()
    try:
        exp_day = datetime.strptime(expiry[:10], "%Y-%m-%d").replace(tzinfo=IST)
    except ValueError:
        exp_day = t
    exp_close = exp_day.replace(hour=15, minute=30, second=0, microsecond=0)
    today_close = t.replace(hour=15, minute=30, second=0, microsecond=0)
    if t > today_close:
        today_close = today_close + timedelta(days=1)
        while today_close.weekday() >= 5:
            today_close += timedelta(days=1)
    sec_exp = max((exp_close - t).total_seconds(), 60.0)
    sec_today = max(min((today_close - t).total_seconds(), sec_exp), 60.0)
    return {"seconds_to_expiry": sec_exp, "seconds_today": sec_today, "days_to_expiry": sec_exp / 86400.0}

def analyze_rows(rows_raw, spot):
    rows = []
    for r in rows_raw:
        strike = num(r.get("strike_price"))
        if strike <= 0:
            continue
        rows.append({"strike": strike, "ce_ltp": num(r.get("calls_ltp")), "pe_ltp": num(r.get("puts_ltp")), "ce_oi": num(r.get("calls_oi")), "pe_oi": num(r.get("puts_oi")), "ce_chg_oi": num(r.get("calls_change_oi")), "pe_chg_oi": num(r.get("puts_change_oi")), "ce_vol": num(r.get("calls_volume")), "pe_vol": num(r.get("puts_volume")), "ce_iv": num(r.get("calls_iv")), "pe_iv": num(r.get("puts_iv"))})
    rows.sort(key=lambda x: x["strike"])
    if not rows:
        return {"rows": [], "error": "empty chain"}
    atm = min(rows, key=lambda x: abs(x["strike"] - spot))
    idx = [r["strike"] for r in rows].index(atm["strike"])
    window = rows[max(0, idx-10): min(len(rows), idx+11)]
    ce_oi = sum(r["ce_oi"] for r in rows); pe_oi = sum(r["pe_oi"] for r in rows)
    ce_vol = sum(r["ce_vol"] for r in rows); pe_vol = sum(r["pe_vol"] for r in rows)
    ce_chg = sum(r["ce_chg_oi"] for r in rows); pe_chg = sum(r["pe_chg_oi"] for r in rows)
    return {"atm": atm["strike"], "straddle": atm["ce_ltp"]+atm["pe_ltp"], "window": window, "pcr_oi": (pe_oi/ce_oi) if ce_oi else 0.0, "pcr_vol": (pe_vol/ce_vol) if ce_vol else 0.0, "ce_oi": ce_oi, "pe_oi": pe_oi, "ce_chg": ce_chg, "pe_chg": pe_chg, "call_wall": max(rows, key=lambda x: x["ce_oi"]), "put_wall": max(rows, key=lambda x: x["pe_oi"]), "max_pain": max_pain(rows)[0], "row_count": len(rows)}

def wall_score(spot, a):
    put_k, call_k = a["put_wall"]["strike"], a["call_wall"]["strike"]
    span = max(abs(call_k - put_k), 1.0)
    pos = max(0.0, min(1.0, (spot - min(put_k, call_k)) / span))
    proximity = (0.5 - pos) * 200.0
    pcr_s = math.tanh((a["pcr_oi"] - 1.0) * 1.6) * 50.0
    flow_den = abs(a["pe_chg"]) + abs(a["ce_chg"]) + 1.0
    flow = ((a["pe_chg"] - a["ce_chg"]) / flow_den) * 40.0
    score = max(-100.0, min(100.0, proximity * 0.45 + pcr_s * 0.30 + flow * 0.25))
    if score >= 35: bias, note = "BULLISH WALLS", "Put wall heavier."
    elif score <= -35: bias, note = "BEARISH WALLS", "Call wall heavier."
    else: bias, note = "BALANCED", "Range more likely until a wall is eaten."
    p_break_down = 100 * (1 / (1 + math.exp(-((put_k + 0.15 * span - spot) / (0.25 * span)))))
    p_break_up = 100 * (1 / (1 + math.exp(-((spot - (call_k - 0.15 * span)) / (0.25 * span)))))
    ratio = (a["call_wall"]["ce_oi"]+1) / (a["put_wall"]["pe_oi"]+1)
    p_break_up *= min(1.2, 0.7 + 0.3 / max(ratio, 0.2))
    p_break_down *= min(1.2, 0.7 + 0.3 * min(ratio, 5) / 5)
    return {"score": round(score,1), "bias": bias, "note": note, "put_wall": put_k, "call_wall": call_k, "p_break_up": round(max(5,min(70,p_break_up)),1), "p_break_down": round(max(5,min(70,p_break_down)),1), "p_hold_range": round(max(20,min(90,100-0.55*(p_break_up+p_break_down))),1)}

def ranges(spot, straddle, expiry):
    tinfo = dte_parts(expiry)
    sigma_exp = straddle / 0.80 if straddle > 0 else 0.0
    scale = math.sqrt(tinfo["seconds_today"] / tinfo["seconds_to_expiry"]) if tinfo["seconds_to_expiry"] else 1
    em_exp, em_today = straddle, straddle * scale
    return {**tinfo, "today": {"low": round(spot-em_today,2), "high": round(spot+em_today,2), "move": round(em_today,2), "p_inside": round(100*prob_inside(em_today, sigma_exp*scale or 1),1)}, "expiry": {"low": round(spot-em_exp,2), "high": round(spot+em_exp,2), "move": round(em_exp,2), "p_inside": round(100*prob_inside(em_exp, sigma_exp or 1),1)}}

def market_view(analysis):
    if not analysis or not analysis.get("window"):
        return None
    ce, pe = analysis.get("ce_oi") or 0.0, analysis.get("pe_oi") or 0.0
    tot = ce + pe
    put_pct = (100.0 * pe / tot) if tot else 0.0
    call_pct = (100.0 * ce / tot) if tot else 0.0
    pcr = analysis.get("pcr_oi") or 0.0
    if pcr >= 1.15: label, tone, blurb = "PUT HEAVY", "bull", "Puts dominate OI. Support bids look stronger."
    elif pcr <= 0.75: label, tone, blurb = "CALL HEAVY", "bear", "Calls dominate OI. Upside meets thicker resistance."
    else: label, tone, blurb = "BALANCED BOOK", "mid", "Put and call books are close. Range is the base case."
    return {"pcr_oi": round(pcr,2), "pcr_vol": round(analysis.get("pcr_vol") or 0.0,2), "put_pct": round(put_pct,1), "call_pct": round(call_pct,1), "label": label, "tone": tone, "blurb": blurb}

def futures_view(spot_ltp, futures):
    if not futures or not spot_ltp:
        return None
    near = futures[0]; nxt = futures[1] if len(futures) > 1 else None
    prem = near["ltp"] - spot_ltp
    view = {"near": near, "next": nxt, "premium": round(prem,2), "premium_pct": round((prem/spot_ltp)*100,3), "stance": "PREMIUM" if prem >= 0 else "DISCOUNT", "oi": near.get("oi"), "volume": near.get("volume")}
    if nxt and near["ltp"]:
        view["spread_near_next"] = round(nxt["ltp"] - near["ltp"], 2)
    return view

def compose_report(symbol, spot, basis, fview, mview, walls, rng, analysis):
    bits = [f"{symbol} spot {spot.get('ltp')} ({(spot.get('change_pct') or 0):+.2f}%). Session range {spot.get('low')}–{spot.get('high')}."]
    if fview:
        bits.append(f"Near future {fview['near'].get('symbol')} at {fview['near'].get('ltp')} is at a {fview['stance'].lower()} of {fview['premium']} ({fview['premium_pct']}%) vs spot.")
        if fview.get("spread_near_next") is not None:
            bits.append(f"Near–next future spread {fview['spread_near_next']}.")
    if mview:
        bits.append(f"Option book {mview['label']}: puts {mview['put_pct']}% / calls {mview['call_pct']}% (PCR {mview['pcr_oi']}). {mview['blurb']}")
    if walls:
        bits.append(f"Support {walls['put_wall']}, resistance {walls['call_wall']}. Bias {walls['score']} {walls['bias']}. Hold ~{walls['p_hold_range']}%.")
    if analysis and analysis.get("max_pain"):
        bits.append(f"Max pain {analysis['max_pain']}.")
    if rng:
        bits.append(f"Today {rng['today']['low']}–{rng['today']['high']}. Expiry {rng['expiry']['low']}–{rng['expiry']['high']}.")
    bits.append("Heuristic snapshot only. Not a trade signal.")
    return " ".join(bits)

def build_report(symbol, expiry):
    symbol = symbol.upper().strip().replace(" ", "")
    if not symbol or len(symbol) > 24:
        raise ValueError("bad symbol")
    meta = SYMBOLS.get(symbol, {"lot": None, "step": None, "exchange": "NSE"})
    spot = fetch_spot(symbol)
    expiries = fetch_expiries(symbol)
    futures = fetch_futures(symbol)
    if not expiry:
        expiry = expiries[0] if expiries else None
    rows_raw, chain_error = [], None
    if expiry:
        try:
            rows_raw, _ = fetch_chain(symbol, expiry)
            if not rows_raw:
                chain_error = "No option-chain rows for this symbol/expiry."
        except Exception as e:
            chain_error = str(e)
    else:
        chain_error = "No expiries published for this symbol."
    spot_ltp = spot["ltp"] or 0.0
    analysis = analyze_rows(rows_raw, spot_ltp) if rows_raw else {"rows": [], "error": chain_error}
    walls = wall_score(spot_ltp, analysis) if analysis.get("window") else None
    rng = ranges(spot_ltp, analysis.get("straddle") or 0.0, expiry or now_ist().strftime("%Y-%m-%d")) if analysis.get("window") else None
    fview = futures_view(spot_ltp, futures)
    mview = market_view(analysis if analysis.get("window") else {})
    near_fut = futures[0] if futures else None
    basis = None
    if near_fut and spot_ltp:
        basis = {"future": near_fut["symbol"], "fut_ltp": near_fut["ltp"], "fut_expiry": near_fut["expiry"], "premium": round(near_fut["ltp"]-spot_ltp,2), "premium_pct": round(((near_fut["ltp"]-spot_ltp)/spot_ltp)*100,3) if spot_ltp else 0, "oi": near_fut["oi"], "volume": near_fut["volume"]}
    return {"ok": True, "symbol": symbol, "meta": meta, "provider": "dhan" if os.environ.get("DHAN_ACCESS_TOKEN") else "public", "market": market_state(), "spot": spot, "expiries": expiries, "expiry": expiry, "futures": futures, "futures_view": fview, "market_view": mview, "narrative": compose_report(symbol, spot, basis, fview, mview, walls, rng, analysis if analysis.get("window") else {}), "basis": basis, "analysis": {"atm": analysis.get("atm"), "straddle": analysis.get("straddle"), "pcr_oi": analysis.get("pcr_oi"), "pcr_vol": analysis.get("pcr_vol"), "ce_oi": analysis.get("ce_oi"), "pe_oi": analysis.get("pe_oi"), "ce_chg": analysis.get("ce_chg"), "pe_chg": analysis.get("pe_chg"), "max_pain": analysis.get("max_pain"), "call_wall": analysis.get("call_wall"), "put_wall": analysis.get("put_wall"), "row_count": analysis.get("row_count")} if analysis.get("window") else None, "walls": walls, "ranges": rng, "chain_error": chain_error if not analysis.get("window") else None, "source": "Public web snapshot feed.", "disclaimer": "Personal analysis only. Not investment advice.", "fetched_at": now_ist().isoformat(), "live": True}

def get_report(symbol, expiry, force=False):
    key = f"{symbol}|{expiry or ''}"
    ms = market_state()
    with CACHE_LOCK:
        cached = MEMO.get(key)
        if cached and not force and time.time() - cached["t"] < 8:
            return cached["data"]
    try:
        report = build_report(symbol, expiry)
        with CACHE_LOCK:
            MEMO[key] = {"t": time.time(), "data": report}
        save_snap(symbol, report.get("expiry") or "latest", report)
        return report
    except Exception as e:
        snap = load_snap(symbol, expiry or "latest")
        if snap:
            snap = dict(snap); snap.update({"live": False, "ok": True, "stale": True, "fetch_error": str(e), "market": ms})
            return snap
        return {"ok": False, "error": str(e), "market": ms, "symbol": symbol}

class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(STATIC), **kwargs)
    def log_message(self, fmt, *args):
        print(f"[{now_ist().strftime('%H:%M:%S')}] " + fmt % args)
    def _json(self, obj, code=200):
        raw = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers(); self.wfile.write(raw)
    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.end_headers()
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        if parsed.path == "/api/health":
            return self._json({"ok": True, "market": market_state(), "dhan": bool(os.environ.get("DHAN_ACCESS_TOKEN"))})
        if parsed.path == "/api/lookup":
            q = (qs.get("q") or [""])[0].upper().strip().replace(" ", "")
            if not q:
                return self._json({"ok": False, "error": "empty"}, 400)
            try:
                spot = fetch_spot(q)
                if not spot.get("ltp"):
                    return self._json({"ok": False, "error": "not found", "symbol": q})
                return self._json({"ok": True, "symbol": q, "spot": spot})
            except Exception as e:
                return self._json({"ok": False, "error": str(e), "symbol": q}, 502)
        if parsed.path == "/api/expiries":
            symbol = (qs.get("symbol") or ["NIFTY"])[0].upper()
            try:
                return self._json({"ok": True, "symbol": symbol, "expiries": fetch_expiries(symbol)})
            except Exception as e:
                return self._json({"ok": False, "error": str(e)}, 502)
        if parsed.path in ("/api/analyze", "/api/refresh"):
            symbol = (qs.get("symbol") or ["NIFTY"])[0].upper()
            expiry = (qs.get("expiry") or [None])[0]
            force = parsed.path == "/api/refresh" or (qs.get("force") or ["0"])[0] == "1"
            report = get_report(symbol, expiry, force=force)
            return self._json(report, 200 if report.get("ok") else 502)
        if parsed.path == "/":
            self.path = "/index.html"
        return super().do_GET()

def main():
    port = int(os.environ.get("PORT", "8787"))
    httpd = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"OC Lab -> http://127.0.0.1:{port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("bye")

if __name__ == "__main__":
    main()

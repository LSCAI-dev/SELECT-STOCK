"""Daily scan log for the SGX Select app (Setups A, B, C, D and F).

Reads data.json + config.json, applies the same trading rules as index.html,
and maintains:
  scans.json     - permanent scan history (one record per bank per trading day)
  scan_log.csv   - flat copy of scans.json for Excel (fully regenerated each run)

No repeat saving:
  * A scan is keyed by (date, symbol). If the key already exists it is never
    re-saved or overwritten.
  * The next-day O/H/L/C is filled in once, only while it is still empty.
  * A bar is only scanned / used as next-day data once it is final
    (an earlier date, or today after 17:30 SGT).

Usage:
  python scripts/scan.py                 # normal daily run (GitHub Actions)
  python scripts/scan.py --backfill 60   # also rebuild the last 60 trading days
"""
import argparse
import csv
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA, CONFIG = ROOT / "data.json", ROOT / "config.json"
SCANS, CSV_OUT = ROOT / "scans.json", ROOT / "scan_log.csv"
SGT = timezone(timedelta(hours=8))
FINAL_AFTER = (17, 30)  # SGX closes 17:00; bars after 17:30 SGT are treated as final


def r2(x):
    """Round half up to 2 dp (matches JavaScript Math.round(x*100)/100)."""
    return math.floor(x * 100 + 0.5) / 100


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).date().isoformat()


# ---------- indicators (identical to index.html) ----------
def ema(a, n):
    k, out, e = 2 / (n + 1), [], None
    for i, v in enumerate(a):
        e = v if i == 0 else v * k + e * (1 - k)
        out.append(e)
    return out


def sma(a, n):
    out = []
    for i in range(len(a)):
        w = a[i - n + 1:i + 1] if i >= n - 1 else None
        out.append(None if w is None or any(x is None for x in w) else sum(w) / n)
    return out


def indicators(B):
    c = [b["close"] for b in B]
    e12, e26 = ema(c, 12), ema(c, 26)
    m = [a - b for a, b in zip(e12, e26)]
    sg = ema(m, 9)
    M = [None if i < 25 else {"m": m[i], "s": sg[i], "h": m[i] - sg[i]} for i in range(len(B))]
    raw = []
    for i in range(len(B)):
        if i < 13:
            raw.append(None)
            continue
        hh = max(b["high"] for b in B[i - 13:i + 1])
        ll = min(b["low"] for b in B[i - 13:i + 1])
        raw.append(50.0 if hh == ll else 100 * (B[i]["close"] - ll) / (hh - ll))
    k = sma(raw, 3)
    d = sma(k, 3)
    return {"M": M, "K": k, "D": d, "e12": e12, "e26": e26, "sg": sg}


def avwap(B, anchor):
    pv = v = pv2 = 0.0
    out = []
    for b in B:
        if b["time"] < anchor:
            out.append(None)
            continue
        tp = (b["high"] + b["low"] + b["close"]) / 3
        pv += tp * b["volume"]; v += b["volume"]; pv2 += tp * tp * b["volume"]
        vw = pv / v
        out.append({"vw": vw, "sd": math.sqrt(max(pv2 / v - vw * vw, 0))})
    return out


# ---------- rules (identical to evalRules in index.html) ----------
def evaluate(B, I, A, i):
    L, a, m, mp = B[i], A[i], I["M"][i], I["M"][i - 1]
    k, d = I["K"][i], I["D"][i]
    if a is None or m is None or mp is None or k is None or d is None:
        return None
    first = next(j for j, x in enumerate(A) if x)
    n_anc = i - first + 1
    sw = B[max(0, i - 14):i + 1]
    sw_low, sw_high = min(b["low"] for b in sw), max(b["high"] for b in sw)
    k12, k26 = 2 / 13, 2 / 27
    cx = (I["sg"][i] - I["e12"][i] * (1 - k12) + I["e26"][i] * (1 - k26)) / (k12 - k26)
    kmin = min((x if x is not None else 0) for x in I["K"][i - 4:i + 1])
    vw, sd = a["vw"], a["sd"]
    c1 = L["close"] > vw
    c2 = m["h"] > 0 and m["h"] > mp["h"]
    c3 = k > d and k < 80 and kmin < 50
    buf = lambda p: max(0.01, r2(p * 0.003))
    status = "ENTRY" if (c1 and c2 and c3) else ("STAND ASIDE" if (not c1 and m["h"] < 0) else "WAIT")

    setups = []
    # Setup A - trend (AVWAP)
    entry = L["high"] if c1 else vw
    imm = n_anc < 10
    sup = ([sw_low] if imm else [vw - sd, sw_low]) + ([vw] if c1 and not imm else [])
    sup = [x for x in sup if x < entry] or [sw_low]
    ns = max(sup)
    stop = ns - buf(ns)
    t1, t2 = vw + sd, vw + 2 * sd
    if t1 <= entry:
        t1 = t2; t2 = max(sw_high, t1)
    if t2 <= t1:
        t2 = max(sw_high, t1)
    if imm:
        t2 = max(t2, sw_high)
    setups.append({"id": "A", "trigger": "break_high" if c1 else "close_above",
                   "entry": entry, "stop": stop, "t1": t1, "t2": t2})
    # Setup B - mean reversion (only at/below -1 sigma)
    if L["close"] <= vw - sd:
        setups.append({"id": "B", "trigger": "macd_confirm", "entry": L["close"],
                       "stop": sw_low - buf(sw_low), "t1": vw - sd, "t2": vw, "inval": sw_low})
    for s in setups:
        s["risk"] = s["entry"] - s["stop"]
        s["r1"] = (s["t1"] - s["entry"]) / s["risk"] if s["risk"] > 0 else None
        s["r2"] = (s["t2"] - s["entry"]) / s["risk"] if s["risk"] > 0 else None
        for key in ("entry", "stop", "t1", "t2", "risk", "inval"):
            if key in s:
                s[key] = r2(s[key])
        for key in ("r1", "r2"):
            if s[key] is not None:
                s[key] = round(s[key], 2)

    return {
        "status": status, "c1": c1, "c2": c2, "c3": c3,
        "close": r2(L["close"]), "open": r2(L["open"]), "high": r2(L["high"]), "low": r2(L["low"]),
        "volume": L["volume"],
        "avwap": r2(vw), "sd": round(sd, 4),
        "bands": {"m2": r2(vw - 2 * sd), "m1": r2(vw - sd), "p1": r2(vw + sd), "p2": r2(vw + 2 * sd)}, "dist_pct": round((L["close"] / vw - 1) * 100, 2),
        "macd": round(m["m"], 4), "signal": round(m["s"], 4), "hist": round(m["h"], 4),
        "k": round(k, 2), "d": round(d, 2), "macd_cross_close": r2(cx),
        "swing_low": r2(sw_low), "swing_high": r2(sw_high), "bars_since_anchor": n_anc,
        "setups": setups,
    }


# ---------- Setup C "Claude for SGX banks" (identical to setupC / setupCTrades in index.html) ----------
def sma_run(a, n):
    out, t = [], 0.0
    for i, v in enumerate(a):
        t += v
        if i >= n:
            t -= a[i - n]
        out.append(t / n if i >= n - 1 else None)
    return out


def adx14(B, n=14):
    L = len(B)
    pdi, mdi, adx = [None] * L, [None] * L, [None] * L
    sTR = sP = sM = 0.0
    dxs, a = [], None
    for i in range(1, L):
        h, l, pc = B[i]["high"], B[i]["low"], B[i - 1]["close"]
        up, dn = h - B[i - 1]["high"], B[i - 1]["low"] - l
        tr = max(h - l, abs(h - pc), abs(l - pc))
        pdm = up if up > dn and up > 0 else 0
        mdm = dn if dn > up and dn > 0 else 0
        if i <= n:
            sTR += tr; sP += pdm; sM += mdm
            if i < n:
                continue
        else:
            sTR = sTR - sTR / n + tr; sP = sP - sP / n + pdm; sM = sM - sM / n + mdm
        P = 100 * sP / sTR if sTR else 0
        M = 100 * sM / sTR if sTR else 0
        dx = 100 * abs(P - M) / (P + M) if (P + M) else 0
        pdi[i], mdi[i] = P, M
        if a is None:
            dxs.append(dx)
            if len(dxs) == n:
                a = sum(dxs) / n; adx[i] = a
        else:
            a = (a * (n - 1) + dx) / n; adx[i] = a
    return adx, pdi, mdi


def atr14(B, n=14):
    out, v, s_ = [None] * len(B), None, 0.0
    for i in range(1, len(B)):
        tr = max(B[i]["high"] - B[i]["low"], abs(B[i]["high"] - B[i - 1]["close"]), abs(B[i]["low"] - B[i - 1]["close"]))
        if i <= n:
            s_ += tr
            if i == n:
                v = s_ / n; out[i] = v
        else:
            v = (v * (n - 1) + tr) / n; out[i] = v
    return out


def setup_c(B, I):
    c = [b["close"] for b in B]; v = [b["volume"] for b in B]; L = len(B)
    e8, e21 = ema(c, 8), ema(c, 21)
    v5, v20 = sma_run(v, 5), sma_run(v, 20)
    adx, pdi, mdi = adx14(B)
    obv = [0.0]
    for i in range(1, L):
        obv.append(obv[-1] + (v[i] if c[i] > c[i - 1] else -v[i] if c[i] < c[i - 1] else 0))
    obv_hi = [max(obv[i - 20:i]) if i >= 20 else None for i in range(L)]
    udr = []
    for i in range(L):
        if i < 20:
            udr.append(None); continue
        u = d = 0.0
        for j in range(i - 19, i + 1):
            if c[j] > c[j - 1]: u += v[j]
            elif c[j] < c[j - 1]: d += v[j]
        udr.append(u / d if d else (99 if u else 1))
    atr = atr14(B)
    hst = [m["h"] if m else None for m in I["M"]]

    def at(i):
        k = {"adx_ok": adx[i] is not None and adx[i] > 20 and pdi[i] > mdi[i],
             "ema_ok": e8[i] > e21[i],
             "vol_ok": v5[i] is not None and v20[i] is not None and v5[i] > v20[i],
             "udr_ok": udr[i] is not None and udr[i] > 1.3,
             "obv_ok": obv_hi[i] is not None and obv[i] >= obv_hi[i]}
        k["n"] = sum(1 for x in k.values() if x)
        k["long"] = k["n"] == 5
        return k

    def down3(i):
        return i >= 3 and all(hst[i - k] is not None and hst[i - k - 1] is not None and hst[i - k] < hst[i - k - 1] for k in range(3))

    # walk-forward position (entry at signal close; exits: EMA 8 half, EMA 21 all, 1.5 ATR stop -> 2 ATR trail, MACD tighten)
    state = [None] * L
    hold, hh, tr, mult, entry = 0, 0.0, 0.0, 2, None
    for i in range(21, L):
        r = B[i]; ev = []
        if not hold:
            if atr[i] is not None and at(i)["long"]:
                hold, hh, mult = 100, r["high"], 2
                tr = r["close"] - 1.5 * atr[i]; entry = {"i": i, "px": r["close"], "stop": tr}
                ev.append({"t": "buy", "px": r2(r["close"]), "why": "Setup C LONG"})
        elif r["low"] <= tr:
            ev.append({"t": "exit", "px": r2(min(r["open"], tr)), "why": "Initial 1.5 x ATR stop hit" if tr == entry["stop"] else f"{mult} x ATR trail hit"})
            hold = 0
        elif r["close"] < e21[i]:
            ev.append({"t": "exit", "px": r2(r["close"]), "why": "Close < EMA 21"}); hold = 0
        else:
            if hold == 100 and r["close"] < e8[i]:
                hold = 50; ev.append({"t": "half", "px": r2(r["close"]), "why": "Close < EMA 8"})
            if mult == 2 and down3(i):
                mult = 1; ev.append({"t": "tighten", "px": None, "why": "MACD histogram down 3 bars"})
            hh = max(hh, r["high"]); tr = max(tr, hh - mult * atr[i])
        state[i] = {"hold": hold, "stop": r2(tr) if hold else None, "mult": mult if hold else None,
                    "entry_date": B[entry["i"]]["time"] if hold and entry else None, "events": ev}

    def snap(i):
        k = at(i)
        cross = None
        if i >= 1:
            a_, b_ = e8[i] - e21[i], e8[i - 1] - e21[i - 1]
            cross = "bull" if a_ > 0 and b_ <= 0 else "bear" if a_ < 0 and b_ >= 0 else None
        rnd = lambda x, d=2: None if x is None else round(x, d)
        return {**k, "adx": rnd(adx[i]), "pdi": rnd(pdi[i]), "mdi": rnd(mdi[i]), "e8": rnd(e8[i], 3), "e21": rnd(e21[i], 3),
                "v5": None if v5[i] is None else int(v5[i]), "v20": None if v20[i] is None else int(v20[i]),
                "udr": rnd(udr[i]), "obv": int(obv[i]), "obv_hi": None if obv_hi[i] is None else int(obv_hi[i]),
                "atr": rnd(atr[i], 3), "cross": cross, "pos": state[i]}
    return snap


# ---------- Setup D "AVWAP vs Channels" (identical to levelReport in index.html) ----------
from datetime import date as _date


def _days(t):
    return _date.fromisoformat(t).toordinal()


def reg_channel(B, years):
    """Log-linear regression channel over the last `years` of B (B ends at the scan bar)."""
    if not B:
        return None
    last = _days(B[-1]["time"]); frm = last - years * 365.25
    i0 = next((i for i, b in enumerate(B) if _days(b["time"]) >= frm), 0)
    R = B[i0:]; n = len(R)
    if n < 30:
        return None
    t0 = _days(R[0]["time"])
    x = [_days(r["time"]) - t0 for r in R]; y = [math.log10(r["close"]) for r in R]
    mx, my = sum(x) / n, sum(y) / n
    sxy = sum((a - mx) * (b - my) for a, b in zip(x, y)); sxx = sum((a - mx) ** 2 for a in x); syy = sum((b - my) ** 2 for b in y)
    b = sxy / sxx; a = my - b * mx; fit = [a + b * v for v in x]
    up = max(math.log10(r["high"]) - f for r, f in zip(R, fit)); dn = min(math.log10(r["low"]) - f for r, f in zip(R, fit))
    lines = {100: up, 75: up / 2, 50: 0, 25: dn / 2, 0: dn}
    L = n - 1; dev = math.log10(R[L]["close"]) - fit[L]
    pos = 50 + 50 * dev / up if dev >= 0 else 50 - 50 * dev / dn
    res = sum((v - f) ** 2 for v, f in zip(y, fit))
    return {"fit": fit, "lines": lines, "L": L, "pos": pos, "r2": 1 - res / syy if syy else 0,
            "growth": (10 ** (b * 365.25) - 1) * 100, "mo": (10 ** (b * 365.25 / 12) - 1) * 100,
            "lv": lambda k: 10 ** (fit[L] + lines[k])}


D_STOP_ATR, D_MIN_RR, D_MAX_DAYS = 1.5, 1.5, 20


def d_context(B, I):
    """Per-bar inputs for Setup D v2 and the E-alignment tag."""
    c = [b["close"] for b in B]
    return {"e8": ema(c, 8), "e21": ema(c, 21), "e50": ema(c, 50), "atr": atr14(B),
            "h": [m["h"] if m else None for m in I["M"]]}


def setup_d(B, A, i, X):
    """Setup D v2 — AVWAP vs Channels level ladder (identical to setupD2 in index.html), data up to bar i only.
    BUY when close > EMA21, a support zone sits below, and the first resistance zone gives >= 1.5R
    with stop = support-zone low - 1.5 x ATR. Entry at the close."""
    Bi = B[:i + 1]; L = Bi[-1]["close"]; a = A[i]
    G6, G4 = reg_channel(Bi, 0.5), reg_channel(Bi, 4)
    e8, e21, e50, h = X["e8"], X["e21"], X["e50"], X["h"]
    if a is None or G6 is None or G4 is None or i < 5:
        return None
    at = X["atr"][i] or L * 0.02
    lv = [(a["vw"] + k * a["sd"], t) for k, t in ((2, "AVWAP +2σ"), (1, "AVWAP +1σ"), (0, "AVWAP"), (-1, "AVWAP −1σ"), (-2, "AVWAP −2σ"))]
    nm = {100: "peak", 75: "upper", 50: "trend line", 25: "lower", 0: "trough"}
    for G, t in ((G6, "6-mo"), (G4, "4-yr")):
        for k in (100, 75, 50, 25, 0):
            lv.append((G["lv"](k), f"{t} {k}% ({nm[k]})"))
    lv.sort(key=lambda x: -x[0])
    zones = []
    for v, t in lv:
        if zones and zones[-1]["lo"] / v - 1 <= 0.01:
            zones[-1]["lo"] = v; zones[-1]["lab"].append(t)
        else:
            zones.append({"hi": v, "lo": v, "lab": [t]})
    inZ = next((z for z in zones if z["lo"] * 0.997 <= L <= z["hi"] * 1.003), None)
    sup = sorted([z for z in zones if z["hi"] < L * 0.997 or z is inZ], key=lambda z: -z["hi"])
    res = sorted([z for z in zones if z["lo"] > L * 1.003 and z is not inZ], key=lambda z: z["lo"])
    hup = h[i] is not None and h[i - 1] is not None and h[i] > h[i - 1]
    ech = {"stack": e8[i] > e21[i] > e50[i], "e8_up": e8[i] > e8[i - 1], "e21_up": e21[i] > e21[i - 1],
           "e50_up": e50[i] > e50[i - 5], "above_e8": L > e8[i], "macd_up": hup}
    out = {"v": 2, "above_e21": L > e21[i], "e21": r2(e21[i]), "e_aligned": all(ech.values()), "e": ech,
           "m6": round(G6["mo"], 2), "m4": round(G4["mo"], 2), "pos6": round(G6["pos"], 1), "pos4": round(G4["pos"], 1),
           "atr": round(at, 3), "s1": r2(sup[0]["lo"]) if sup else None, "s1_lab": " + ".join(sup[0]["lab"]) if sup else None,
           "r1": r2(res[0]["lo"]) if res else None}
    plan = None
    if sup:
        stop = sup[0]["lo"] - D_STOP_ATR * at
        if stop < L:
            rk = L - stop
            T1 = res[0]["lo"] if res else L + 2 * rk
            T2 = res[1]["lo"] if len(res) > 1 else (None if res else L + 3 * rk)
            plan = {"entry": r2(L), "stop": r2(stop), "t1": r2(T1), "t2": r2(T2) if T2 else None,
                    "t1_lab": " + ".join(res[0]["lab"]) if res else "2R (no level above)",
                    "rr1": round((T1 - L) / rk, 2), "rr2": round((T2 - L) / rk, 2) if T2 else None, "risk_pct": round(rk / L * 100, 2)}
    out.update(plan or {})
    if not out["above_e21"]:
        out["status"] = "AVOID"; out["why"] = "Close below EMA21 — wait for the turn"
    elif not plan:
        out["status"] = "WAIT"; out["why"] = "No support zone below price"
    elif plan["rr1"] < D_MIN_RR:
        out["status"] = "WAIT"; out["why"] = f"Reward:risk {plan['rr1']:.1f}R < 1.5R to first resistance"
    else:
        out["status"] = "BUY"; out["why"] = "Above EMA21, support below, ≥1.5R to first resistance"
    return out


def d_result(B, i, d):
    """BUY at the scan close; exit at stop (gap: open), T1 (gap: open) or the close after 20 sessions.
    Stop is assumed hit first when stop and T1 are touched on the same day (conservative). No costs."""
    if not d or d.get("status") != "BUY":
        return None
    E, S, T = d["entry"], d["stop"], d["t1"]; rk = E - S
    if rk <= 0:
        return None
    for j in range(i + 1, min(len(B), i + 1 + D_MAX_DAYS)):
        b = B[j]
        if b["low"] <= S:
            px = min(S, b["open"]); return {"res": "stopped", "r": round((px - E) / rk, 2), "days": j - i, "date": b["time"], "exit": r2(px)}
        if b["high"] >= T:
            px = max(T, b["open"]); return {"res": "T1 hit", "r": round((px - E) / rk, 2), "days": j - i, "date": b["time"], "exit": r2(px)}
    if len(B) - 1 - i >= D_MAX_DAYS:
        b = B[i + D_MAX_DAYS]; return {"res": "time exit", "r": round((b["close"] - E) / rk, 2), "days": D_MAX_DAYS, "date": b["time"], "exit": r2(b["close"])}
    return {"res": "open", "r": round((B[-1]["close"] - E) / rk, 2), "days": len(B) - 1 - i}


# ---------- Setup F "6-month channel swing" (identical to setupF in index.html) ----------
F_STOP_ATR, F_MAX_DAYS, F_MIN_BARS = 1.0, 60, 100


def f_channels(B):
    out = [None] * len(B)
    for i in range(len(B)):
        g = reg_channel(B[:i + 1], 0.5)
        if g and len(g["fit"]) >= F_MIN_BARS:
            out[i] = {"mo": g["mo"], "pos": g["pos"], **{k: g["lv"](k) for k in (0, 25, 50, 75, 100)}}
    return out


def f_walk(B, ch, atr):
    """Walk forward: when the 6-mo gradient > 0 and close > trough line, rest a buy at today's 25% line for the next session
    (fills at the open if it gaps below). Stop = trough line at signal - 1 x ATR (fixed). Sell half at the 50% line,
    the rest at the 75% line (yesterday's lines as resting orders). Time exit after 60 sessions. Stop checked first."""
    n = len(B); trades = []; state = [None] * n; i = 0
    while i < n - 1:
        c = ch[i]
        if not c or c["mo"] <= 0 or B[i]["close"] <= c[0]:
            i += 1; continue
        lim, j = c[25], i + 1; b = B[j]
        stop = c[0] - F_STOP_ATR * (atr[i] or 0)
        if b["low"] > lim or b["open"] <= stop:
            i += 1; continue
        E = min(b["open"], lim); pos, pnl, half, ex, why = 1.0, 0.0, False, None, None
        if b["low"] <= stop:
            pnl, pos, ex, why = (stop - E) / E, 0, j, "stop"
        state[j] = {"in": pos > 0, "entry": r2(E), "stop": r2(stop), "half": half, "since": B[j]["time"]}
        k = j + 1
        while pos > 0 and k < n:
            bb, y = B[k], ch[k - 1]
            if bb["low"] <= stop:
                px = min(bb["open"], stop); pnl += pos * (px - E) / E; pos, ex, why = 0, k, "stop"; break
            if not half and bb["high"] >= y[50]:
                px = max(bb["open"], y[50]); pnl += 0.5 * (px - E) / E; pos, half = 0.5, True
            if half and bb["high"] >= y[75]:
                px = max(bb["open"], y[75]); pnl += pos * (px - E) / E; pos, ex, why = 0, k, "75% line"; break
            if k - j >= F_MAX_DAYS:
                pnl += pos * (bb["close"] - E) / E; pos, ex, why = 0, k, "time"; break
            state[k] = {"in": True, "entry": r2(E), "stop": r2(stop), "half": half, "since": B[j]["time"]}
            k += 1
        if pos > 0:  # still open at the last bar
            trades.append({"signal": B[i]["time"], "entry_date": B[j]["time"], "entry": r2(E), "stop": r2(stop), "half": half,
                           "open": True, "pct": round((pnl + pos * (B[-1]["close"] - E) / E) * 100, 2)})
            break
        state[ex] = {"in": False, "exit": why, "since": B[j]["time"]}
        trades.append({"signal": B[i]["time"], "entry_date": B[j]["time"], "entry": r2(E), "stop": r2(stop), "half": half,
                       "exit_date": B[ex]["time"], "why": why, "pct": round(pnl * 100, 2),
                       "r": round(pnl * E / (E - stop), 2) if E > stop else None, "days": ex - j})
        i = ex + 1
    return trades, state


def setup_f_snap(B, ch, atr, state, i):
    c = ch[i]
    if not c:
        return None
    s = state[i] or {}
    o = {"mo": round(c["mo"], 2), "pos6": round(c["pos"], 1), "l0": r2(c[0]), "l25": r2(c[25]), "l50": r2(c[50]), "l75": r2(c[75]),
         "stop": r2(c[0] - F_STOP_ATR * (atr[i] or 0))}
    if s.get("in"):
        o.update(status="HOLD", entry=s["entry"], stop=s["stop"], half=s["half"], since=s["since"])
    elif c["mo"] <= 0:
        o["status"] = "NO TRADE"
    elif B[i]["close"] <= c[0]:
        o["status"] = "NO TRADE"
    else:
        o["status"] = "BUY LIMIT"
    return o


def outcome(scan, nb):
    """Grade a scan against the next day's bar (no look-ahead beyond that day)."""
    res = {}
    for s in scan["setups"]:
        o = {}
        if s["trigger"] in ("break_high", "close_above"):
            o["triggered"] = nb["high"] > s["entry"] if s["trigger"] == "break_high" else nb["close"] > s["entry"]
            if o["triggered"]:  # stop / target only matter once the trade is on
                o["stop_touched"] = nb["low"] <= s["stop"]
                o["t1_touched"] = nb["high"] >= s["t1"]
        else:  # Setup B: entry needs MACD confirmation; record invalidation and what a close entry would have seen
            o["invalidated"] = nb["close"] < s["inval"]
            o["stop_touched"] = nb["low"] <= s["stop"]
            o["t1_touched"] = nb["high"] >= s["t1"]
        res[s["id"]] = o
    return res


# ---------- main ----------
def bar_is_final(date_str, now_sgt):
    today = now_sgt.date().isoformat()
    return date_str < today or (date_str == today and (now_sgt.hour, now_sgt.minute) >= FINAL_AFTER)


def anchor_for(anchors, date_str):
    past = [a for a in anchors if a["date"] <= date_str]
    return past[-1] if past else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--backfill", type=int, default=0, help="rebuild the last N trading days (existing records are kept)")
    args = ap.parse_args()

    now = datetime.now(SGT)
    data = json.loads(DATA.read_text())["symbols"]
    cfg = json.loads(CONFIG.read_text())["banks"]
    log = json.loads(SCANS.read_text()) if SCANS.exists() else {"scans": []}
    by_key = {(s["date"], s["sym"]): s for s in log["scans"]}
    added = filled = c_added = 0

    for bank in cfg:
        sym = bank["sym"]
        if sym not in data:
            continue
        B = [{"time": iso(r[0]), "open": r[1], "high": r[2], "low": r[3], "close": r[4], "volume": r[5]} for r in data[sym]]
        I = indicators(B)
        snapC = setup_c(B, I)
        XD = d_context(B, I)
        av_all = {}
        snapD = lambda i, anc_date: setup_d(B, av_all.setdefault(anc_date, avwap(B, anc_date)), i, XD)
        FCH = f_channels(B); FTR, FST = f_walk(B, FCH, XD["atr"])
        log.setdefault("f_trades", {})[sym] = FTR
        snapF = lambda i: setup_f_snap(B, FCH, XD["atr"], FST, i)
        final_idx = [i for i, b in enumerate(B) if bar_is_final(b["time"], now)]
        if not final_idx:
            continue
        last = final_idx[-1]
        # normal run: catch up on any of the last 5 final bars missing from the log (e.g. a missed run)
        have = sum(1 for (_, s_sym) in by_key if s_sym == sym)
        span = args.backfill if args.backfill else (250 if have < 60 else 5)  # first run for a new stock: build ~1 year of history
        targets = range(max(30, last - span + 1), last + 1)
        av_cache = {}

        # 1) add new scans (never re-save an existing date)
        for i in targets:
            key = (B[i]["time"], sym)
            if key in by_key:
                continue
            anc = anchor_for(bank["anchors"], B[i]["time"])
            if not anc:
                continue
            A = av_cache.setdefault(anc["date"], avwap(B, anc["date"]))
            ev = evaluate(B, I, A, i)
            if not ev:
                continue
            rec = {"date": B[i]["time"], "sym": sym, "nm": bank["nm"], "anchor": anc["date"],
                   "source": "backfill" if args.backfill else ("live" if i == last else "catch-up"),
                   "scanned_at": now.strftime("%Y-%m-%d %H:%M SGT"), **ev, "c": snapC(i), "d2": snapD(i, anc["date"]), "f": snapF(i),
                   "next": None, "outcome": None}
            log["scans"].append(rec); by_key[key] = rec; added += 1

        # 2) fill next-day prices once (only empty slots, only final bars)
        idx = {b["time"]: i for i, b in enumerate(B)}
        # 2b) Setup C added once to older records that pre-date it (no other field is touched)
        for (date, s_sym), rec in by_key.items():
            if s_sym == sym and "c" not in rec and date in idx:
                rec["c"] = snapC(idx[date]); c_added += 1
            rec.pop("dset", None); rec.pop("dset_res", None)  # Setup D v1 retired
            if s_sym == sym and "d2" not in rec and date in idx and rec.get("anchor"):
                rec["d2"] = snapD(idx[date], rec["anchor"]); c_added += 1
            if s_sym == sym and date in idx:
                rec["f"] = snapF(idx[date])  # Setup F state is path-dependent, so it is refreshed every run
        finB = [b for b in B if bar_is_final(b["time"], now)]
        # 2c) Setup D trade result (derived from later bars; refreshed every run until closed)
        for (date, s_sym), rec in by_key.items():
            if s_sym == sym and rec.get("d2") and date in idx:
                rec["d2_res"] = d_result(finB, idx[date], rec["d2"]) if idx[date] < len(finB) else None
        for (date, s_sym), rec in by_key.items():
            if s_sym != sym or rec.get("next") or date not in idx:
                continue
            j = idx[date] + 1
            if j < len(B) and bar_is_final(B[j]["time"], now):
                nb = B[j]
                rec["next"] = {"date": nb["time"], "open": r2(nb["open"]), "high": r2(nb["high"]),
                               "low": r2(nb["low"]), "close": r2(nb["close"]), "volume": nb["volume"],
                               "chg_pct": round((nb["close"] / rec["close"] - 1) * 100, 2)}
                rec["outcome"] = outcome(rec, nb)
                filled += 1

    log["scans"].sort(key=lambda s: (s["date"], s["sym"]))
    log["updated"] = now.strftime("%Y-%m-%dT%H:%M:%S+08:00")
    SCANS.write_text(json.dumps(log, separators=(",", ":")))
    write_csv(log["scans"])
    print(f"scans.json: {len(log['scans'])} records ({added} added, {filled} next-day fills, {c_added} Setup C/D fills)")


def c_cols(c):
    if not c:
        return [""] * 17
    p = c.get("pos") or {}
    evs = "; ".join(f"{e['t']}{' @' + str(e['px']) if e.get('px') is not None else ''} ({e['why']})" for e in p.get("events", []))
    return [f"{c['n']}/5", "Y" if c["long"] else "N", c["adx"], c["pdi"], c["mdi"], c["e8"], c["e21"], c["v5"], c["v20"],
            c["udr"], c["obv"], c["obv_hi"], c["atr"], c["cross"] or "", p.get("hold", 0) if p else 0, p.get("stop") or "", evs]


def d_cols(d, r):
    if not d:
        return [""] * 13
    r = r or {}
    g = lambda k: "" if d.get(k) is None else d.get(k)
    return [d["status"], "Y" if d.get("e_aligned") else "N", g("e21"), d["m6"], d["m4"], g("entry"), g("stop"), g("t1"), g("rr1"),
            r.get("res", ""), "" if r.get("r") is None else r.get("r"), "" if r.get("days") is None else r.get("days"), d.get("why", "")]


def f_cols(f):
    if not f:
        return [""] * 10
    return [f["status"], f["mo"], f["pos6"], f["l0"], f["l25"], f["l50"], f["l75"], f["stop"], f.get("entry", ""),
            "" if "half" not in f else ("Y" if f["half"] else "N")]


def write_csv(scans):
    cols = ["date", "nm", "sym", "status", "location_avwap", "momentum_macd", "timing_stoch", "close", "avwap", "dist_pct",
            "minus1sd", "minus2sd", "plus1sd", "plus2sd", "macd_hist", "k", "d", "macd_cross_close", "swing_low", "swing_high",
            "anchor", "A_entry", "A_stop", "A_t1", "A_r1", "A_t2", "A_r2", "B_entry", "B_stop", "B_t1", "B_r1", "B_t2", "B_r2",
            "next_date", "next_open", "next_high", "next_low", "next_close", "next_chg_pct",
            "A_triggered", "A_stop_touched", "A_t1_touched", "B_invalidated", "B_stop_touched", "B_t1_touched",
            "C_score", "C_long", "C_adx", "C_pdi", "C_mdi", "C_ema8", "C_ema21", "C_vol5", "C_vol20", "C_updown", "C_obv",
            "C_obv_prev20_high", "C_atr", "C_cross", "C_holding_pct", "C_stop", "C_events",
            "D2_status", "D2_E_aligned", "D2_ema21", "D2_6mo_pct_month", "D2_4yr_pct_month", "D2_entry", "D2_stop", "D2_t1", "D2_rr1",
            "D2_result", "D2_result_R", "D2_result_days", "D2_reason",
            "F_status", "F_6mo_pct_month", "F_6mo_pos", "F_trough0", "F_buy25", "F_half50", "F_full75", "F_stop", "F_entry", "F_half_done", "source"]
    with CSV_OUT.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for s in sorted(scans, key=lambda x: (x["date"], x["sym"]), reverse=True):
            st = {x["id"]: x for x in s["setups"]}
            nx, oc = s.get("next") or {}, s.get("outcome") or {}
            g = lambda sid, k: st.get(sid, {}).get(k, "")
            o = lambda sid, k: "" if sid not in oc or k not in oc[sid] else ("Y" if oc[sid][k] else "N")
            w.writerow([s["date"], s["nm"], s["sym"], s["status"], "Y" if s["c1"] else "N", "Y" if s["c2"] else "N",
                        "Y" if s["c3"] else "N", s["close"], s["avwap"], s["dist_pct"],
                        s["bands"]["m1"], s["bands"]["m2"], s["bands"]["p1"], s["bands"]["p2"],
                        s["hist"], s["k"], s["d"], s["macd_cross_close"], s["swing_low"], s["swing_high"], s["anchor"],
                        g("A", "entry"), g("A", "stop"), g("A", "t1"), g("A", "r1"), g("A", "t2"), g("A", "r2"),
                        g("B", "entry"), g("B", "stop"), g("B", "t1"), g("B", "r1"), g("B", "t2"), g("B", "r2"),
                        nx.get("date", ""), nx.get("open", ""), nx.get("high", ""), nx.get("low", ""), nx.get("close", ""),
                        nx.get("chg_pct", ""), o("A", "triggered"), o("A", "stop_touched"), o("A", "t1_touched"),
                        o("B", "invalidated"), o("B", "stop_touched"), o("B", "t1_touched"),
                        *c_cols(s.get("c")), *d_cols(s.get("d2"), s.get("d2_res")), *f_cols(s.get("f")), s["source"]])


if __name__ == "__main__":
    main()

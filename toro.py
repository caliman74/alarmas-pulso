"""ToroX: backtest de estrategias de scalping e intradía para oro, petróleo, Nasdaq y S&P.

Estrategias (aprendidas de los talleres de XTB Latam):
  1. "4 criterios" (Alejandro de Luis): EMA 50 + RSI 7 (30/70) + Bandas de Bollinger 20,2 + ruptura de la vela anterior.
  2. "Índices" (Alejandro de Luis): contexto 15m (MACD, retroceso >= 38,2 %, RSI 2) + gatillo 5m (envolvente).
  3. "5-20-50" (Kathy Lien): cruce SMA 5 / EMA 20 a favor de la SMA 50, entrada límite en la SMA 5.
Datos: futuros de Yahoo Finance (base de los CFD de XTB). Costos: spread medio de XTB por operación.
"""
import json, math, sys, time, urllib.parse

import alarma as A  # reutiliza descargas, indicadores y envío por ntfy

CFG = A.CFG.get("torox", {})
NAME = CFG.get("nombre", "ToroX")
MIL = CFG.get("tono", "militar").lower() == "militar"
ACTIVOS = CFG.get("activos", {"ORO": "GC=F", "PETROLEO": "CL=F", "NASDAQ": "NQ=F", "SP500": "ES=F"})
SPREAD = CFG.get("spreads", {"ORO": 0.34, "PETROLEO": 0.035, "NASDAQ": 1.3, "SP500": 0.51})
MS = {"1m": 60000, "5m": 300000, "15m": 900000, "1h": 3600000, "4h": 14400000, "1d": 86400000}


# ---------------------------------------------------------------- datos
def yahoo(ticker, interval, **params):
    q = "&".join(f"{k}={v}" for k, v in params.items())
    err = None
    for h in A.YAHOO_HOSTS:
        try:
            d = A.get(f"{h}/v8/finance/chart/{urllib.parse.quote(ticker)}?interval={interval}&includePrePost=false&{q}")
            r = d["chart"]["result"][0]
            qq = r["indicators"]["quote"][0]
            rows = []
            for j, t in enumerate(r.get("timestamp") or []):
                o, hi, lo, c, v = (qq[k][j] for k in ("open", "high", "low", "close", "volume"))
                if None in (o, hi, lo, c):
                    continue
                rows.append({"t": t * 1000, "o": o, "h": hi, "l": lo, "c": c, "v": v or 0})
            return rows
        except Exception as e:
            err = e
    raise err


def history(ticker, tf):
    """Velas cerradas de la mayor historia que permite Yahoo para cada temporalidad."""
    now = int(time.time())
    if tf == "1m":  # Yahoo da 1m solo de los últimos ~30 días, en bloques de 7
        rows = []
        for k in range(4, -1, -1):
            p2 = now - k * 7 * 86400
            p1 = max(now - 29 * 86400, p2 - 7 * 86400)
            if p1 >= p2:
                continue
            try:
                rows += yahoo(ticker, "1m", period1=p1, period2=p2)
            except Exception as e:
                print(ticker, "1m bloque sin datos:", e)
    elif tf in ("5m", "15m"):
        rows = yahoo(ticker, tf, range="60d")
    elif tf in ("1h", "4h"):
        rows = yahoo(ticker, "60m", range="2y")
        if tf == "4h":
            agg = {}
            for x in rows:
                k0 = x["t"] // MS["4h"] * MS["4h"]
                g = agg.get(k0)
                if g is None:
                    agg[k0] = dict(x, t=k0)
                else:
                    g["h"], g["l"], g["c"], g["v"] = max(g["h"], x["h"]), min(g["l"], x["l"]), x["c"], g["v"] + x["v"]
            rows = [agg[k] for k in sorted(agg)]
    else:
        rows = yahoo(ticker, "1d", range="10y")
    seen, out = set(), []
    for x in sorted(rows, key=lambda r: r["t"]):
        if x["t"] not in seen:
            seen.add(x["t"])
            out.append(x)
    step = MS[tf]
    return [x for x in out if x["t"] + step <= now * 1000]  # solo velas cerradas


# ---------------------------------------------------------------- indicadores
def bollinger(c, n=20, k=2.0):
    m, s = A.sma(c, n), A.stdev(c, n)
    return ([None if m[i] is None else m[i] + k * s[i] for i in range(len(c))],
            [None if m[i] is None else m[i] - k * s[i] for i in range(len(c))])


def macd(c):
    e12, e26 = A.ema(c, 12), A.ema(c, 26)
    line = [None if a is None or b is None else a - b for a, b in zip(e12, e26)]
    return line, A.ema(line, 9)


def atr(b, n=14):
    return A.ema(A.true_range(b), n, 1 / n)


# ---------------------------------------------------------------- simulación
def run_trade(b, j, up, entry, stop, target, horizon, cost, manage=None, exit_rule=None):
    """Recorre las velas desde j+1. Devuelve el resultado en R (riesgo inicial = 1R), ya con el spread."""
    risk = abs(entry - stop)
    if risk <= 0:
        return None
    rr = abs(target - entry) / risk
    cost_r = cost / risk
    banked, size, cur_stop = 0.0, 1.0, stop
    for f in b[j + 1:j + 1 + horizon]:
        hit_stop = f["l"] <= cur_stop if up else f["h"] >= cur_stop
        if hit_stop:
            return banked + size * ((cur_stop - entry) if up else (entry - cur_stop)) / risk - cost_r
        if manage == "mitad_1r" and size == 1.0:
            one_r = entry + risk if up else entry - risk
            if (f["h"] >= one_r) if up else (f["l"] <= one_r):
                banked, size, cur_stop = 0.5, 0.5, entry  # mitad a 1:1 y el resto a break-even
        if (f["h"] >= target) if up else (f["l"] <= target):
            return banked + size * rr - cost_r
        if exit_rule and exit_rule(f, up):
            return banked + size * ((f["c"] - entry) if up else (entry - f["c"])) / risk - cost_r
    last = b[min(len(b) - 1, j + horizon)]["c"]
    return banked + size * max(-1.0, min(rr, ((last - entry) if up else (entry - last)) / risk)) - cost_r


def estrategia_4c(b, cost, horizon):
    """EMA50 + RSI7 30/70 + Bollinger 20,2 + ruptura de la vela anterior; objetivo >= 1,5x el stop."""
    c = [x["c"] for x in b]
    e50, r7 = A.ema(c, 50), A.rsi(c, 7)
    up_b, lo_b = bollinger(c)
    out, k, n = [], 60, len(b)
    while k < n - horizon - 5:
        x = b[k]
        if None in (e50[k], r7[k], up_b[k], lo_b[k]):
            k += 1
            continue
        traded = False
        for up in (True, False):
            if traded:
                break
            setup = (x["c"] > e50[k] and r7[k] <= 30 and x["l"] <= lo_b[k]) if up else \
                    (x["c"] < e50[k] and r7[k] >= 70 and x["h"] >= up_b[k])
            if not setup:
                continue
            for j in range(k + 1, min(k + 4, n - horizon - 1)):
                trig = b[j]["h"] > b[j - 1]["h"] if up else b[j]["l"] < b[j - 1]["l"]
                if not trig:
                    continue
                entry = b[j - 1]["h"] if up else b[j - 1]["l"]
                swing = b[max(0, k - 4):j + 1]
                stop = min(s["l"] for s in swing) if up else max(s["h"] for s in swing)
                prev = b[max(0, k - 30):k]
                target = max(s["h"] for s in prev) if up else min(s["l"] for s in prev)
                risk, reward = abs(entry - stop), (target - entry) if up else (entry - target)
                if risk <= 0 or reward < 1.5 * risk:
                    break  # el curso: solo si el objetivo está al menos a 1,5 veces el stop
                res = run_trade(b, j, up, entry, stop, target, horizon, cost)
                if res is not None:
                    out.append((b[j]["t"], up, res))
                k = j + 3
                traded = True
                break
        k += 1
    return out


def estrategia_indices(b5, b15, cost, horizon=36):
    """15m: MACD a favor, retroceso >= 38,2 % del último impulso, RSI 2 en extremo. 5m: envolvente o ruptura."""
    c15 = [x["c"] for x in b15]
    ml, ms = macd(c15)
    r2 = A.rsi(c15, 2)
    ctx = {}
    for i in range(60, len(b15)):
        if None in (ml[i], ms[i], r2[i]):
            continue
        seg = b15[i - 40:i + 1]
        hi_j = max(range(len(seg)), key=lambda z: seg[z]["h"])
        lo_j = min(range(len(seg)), key=lambda z: seg[z]["l"])
        hi, lo, p = seg[hi_j]["h"], seg[lo_j]["l"], b15[i]["c"]
        if hi <= lo:
            continue
        if ml[i] < ms[i] and hi_j < lo_j and (p - lo) / (hi - lo) >= 0.382 and r2[i] >= 70:
            ctx[b15[i]["t"] + MS["15m"]] = (False, lo)  # vender: impulso bajista que retrocede
        elif ml[i] > ms[i] and lo_j < hi_j and (hi - p) / (hi - lo) >= 0.382 and r2[i] <= 30:
            ctx[b15[i]["t"] + MS["15m"]] = (True, hi)
    keys = sorted(ctx)
    out, last_t, ki = [], 0, 0
    for j in range(2, len(b5) - horizon - 1):
        t_close = b5[j]["t"] + MS["5m"]
        while ki + 1 < len(keys) and keys[ki + 1] <= t_close:
            ki += 1
        if not keys or keys[ki] > t_close or t_close - keys[ki] > 2 * MS["15m"] or t_close - last_t < 6 * MS["5m"]:
            continue
        up, target = ctx[keys[ki]]
        x, pv = b5[j], b5[j - 1]
        engulf = (x["c"] > x["o"] and pv["c"] < pv["o"] and x["c"] >= pv["o"] and x["o"] <= pv["c"]) if up else \
                 (x["c"] < x["o"] and pv["c"] > pv["o"] and x["c"] <= pv["o"] and x["o"] >= pv["c"])
        brk = x["c"] > pv["h"] if up else x["c"] < pv["l"]
        if not (engulf or brk):
            continue
        entry = x["c"]
        stop = min(x["l"], pv["l"]) if up else max(x["h"], pv["h"])
        if abs(entry - stop) <= 0 or abs(target - entry) <= abs(entry - stop) or (target - entry > 0) != up:
            continue  # el stop debe quedar más cerca que el objetivo
        res = run_trade(b5, j, up, entry, stop, target, horizon, cost)
        if res is not None:
            out.append((x["t"], up, res))
            last_t = t_close
    return out


def estrategia_5_20_50(b, cost, horizon, manage):
    """Cruce SMA5/EMA20 a favor de la SMA50; orden límite en la SMA5; stop 2 ATR, objetivo 5 ATR (≈150/400 pips)."""
    c = [x["c"] for x in b]
    s5, e20, s50, at = A.sma(c, 5), A.ema(c, 20), A.sma(c, 50), atr(b)
    out, n, k = [], len(b), 60
    while k < n - horizon - 12:
        if None in (s5[k], e20[k], s50[k], s5[k - 1], e20[k - 1], at[k]):
            k += 1
            continue
        up = s5[k] > e20[k] and s5[k - 1] <= e20[k - 1] and c[k] > s50[k]
        dn = s5[k] < e20[k] and s5[k - 1] >= e20[k - 1] and c[k] < s50[k]
        if not (up or dn):
            k += 1
            continue
        entry = s5[k]
        filled = None
        for j in range(k + 1, min(k + 11, n - horizon - 1)):
            if (b[j]["l"] <= entry) if up else (b[j]["h"] >= entry):
                filled = j
                break
        if filled is None:
            k += 1
            continue
        stop = entry - 2 * at[k] if up else entry + 2 * at[k]
        target = entry + 5 * at[k] if up else entry - 5 * at[k]
        idx = {x["t"]: i for i, x in enumerate(b)}

        def exit50(f, u, _idx=idx):
            i = _idx[f["t"]]
            return s50[i] is not None and ((f["c"] < s50[i]) if u else (f["c"] > s50[i]))
        res = run_trade(b, filled, up, entry, stop, target, horizon, cost, manage, exit50)
        if res is not None:
            out.append((b[filled]["t"], up, res))
        k = filled + 5
    return out


# ---------------------------------------------------------------- prueba
def stats(r):
    if not r:
        return 0, 0, 0.0, 0.0
    m = sum(r) / len(r)
    sd = (sum((v - m) ** 2 for v in r) / max(1, len(r) - 1)) ** 0.5
    return len(r), sum(1 for v in r if v > 0) * 100 // len(r), sum(r), (m / (sd / len(r) ** 0.5) if sd > 0 else 0.0)


def main():
    plan = [("4 criterios", "1m", 60), ("4 criterios", "5m", 48),
            ("5-20-50 mitad a 1:1", "1h", 120), ("5-20-50 objetivo fijo", "1h", 120),
            ("5-20-50 mitad a 1:1", "4h", 60), ("5-20-50 objetivo fijo", "4h", 60),
            ("5-20-50 mitad a 1:1", "1d", 40), ("5-20-50 objetivo fijo", "1d", 40)]
    res = {}  # (estrategia, tf) -> {activo: [(t, up, R)]}
    for activo, tk in ACTIVOS.items():
        cost = float(SPREAD.get(activo, 0))
        data = {}
        for tf in ("1m", "5m", "15m", "1h", "4h", "1d"):
            try:
                data[tf] = history(tk, tf)
                print(f"{activo} {tf}: {len(data[tf])} velas")
            except Exception as e:
                print(f"{activo} {tf}: sin datos ({e})")
                data[tf] = []
        for name, tf, hz in plan:
            b = data.get(tf, [])
            if len(b) < 300:
                continue
            if name == "4 criterios":
                tr = estrategia_4c(b, cost, hz)
            else:
                tr = estrategia_5_20_50(b, cost, hz, "mitad_1r" if "mitad" in name else None)
            res.setdefault((name, tf), {})[activo] = tr
        if len(data.get("5m", [])) > 300 and len(data.get("15m", [])) > 100:
            res.setdefault(("índices 15m→5m", "5m"), {})[activo] = estrategia_indices(data["5m"], data["15m"], cost)
    lines = ["Backtest de estrategias · spread de XTB incluido · elegir con 2/3, validar con el último tercio.",
             "✅ = gana en entreno Y en validación. t ≥ 2 = poco probable que sea suerte.", ""]
    best = []
    for (name, tf), per in res.items():
        allt = sorted((t, r) for tr in per.values() for t, _, r in tr)
        if len(allt) < 20:
            lines.append(f"· {name} {tf}: solo {len(allt)} operaciones (poca historia)")
            continue
        cut = allt[0][0] + (allt[-1][0] - allt[0][0]) * 2 / 3
        e = stats([r for t, r in allt if t < cut])
        v = stats([r for t, r in allt if t >= cut])
        ok = "✅" if e[2] > 0 and v[2] > 0 and v[0] >= 15 else "❌"
        lines.append(f"{ok} {name} {tf}: entreno {e[0]} · {e[1]} % · {e[2]:+.1f}R (t {e[3]:.1f}) → valid. {v[0]} · {v[1]} % · {v[2]:+.1f}R (t {v[3]:.1f})")
        best.append(((v[2] / v[0]) if v[0] else -9, name, tf, per))
    if best:
        best.sort(key=lambda x: -x[0])
        _, name, tf, per = best[0]
        lines += ["", f"Por activo en la mejor ({name} {tf}):"]
        for activo, tr in per.items():
            n_, w_, s_, _ = stats([r for _, _, r in tr])
            lines.append(f"  {'✅' if s_ > 0 else '❌'} {activo}: {n_} op · {w_} % · {s_:+.1f}R")
    report = "\n".join(lines)
    print(report)
    A.send(f"{NAME} · Backtest de estrategias", report + (f"\n{NAME}, cambio y fuera." if MIL else ""), True, 3)


# ================================================================ ronda 2: Elder, John y sentimiento de Kathy
def weekly(daily):
    agg = {}
    for x in daily:
        k0 = x["t"] - ((x["t"] // 86400000 + 3) % 7) * 86400000  # lunes de esa semana
        k0 = k0 // 86400000 * 86400000
        g = agg.get(k0)
        if g is None:
            agg[k0] = dict(x, t=k0)
        else:
            g["h"], g["l"], g["c"], g["v"] = max(g["h"], x["h"]), min(g["l"], x["l"]), x["c"], g["v"] + x["v"]
    return [agg[k] for k in sorted(agg)]


def close_times(b, step):
    return [x["t"] + step for x in b]


def asof(times, vals, t):
    """Último valor cuya vela ya cerró en el momento t."""
    import bisect
    k = bisect.bisect_right(times, t) - 1
    return vals[k] if k >= 0 else None


def impulse(b):
    """Sistema de Impulso de Elder: +1 verde (EMA13 y histograma MACD suben), -1 rojo, 0 azul."""
    c = [x["c"] for x in b]
    e13 = A.ema(c, 13)
    ml, ms = macd(c)
    h = [None if a is None or s_ is None else a - s_ for a, s_ in zip(ml, ms)]
    out = []
    for i in range(len(b)):
        if i == 0 or None in (e13[i], e13[i - 1], h[i], h[i - 1]):
            out.append(None)
            continue
        up, dn = e13[i] > e13[i - 1] and h[i] > h[i - 1], e13[i] < e13[i - 1] and h[i] < h[i - 1]
        out.append(1 if up else -1 if dn else 0)
    return out


def elder_valor(b, cost, horizon):
    """Retroceso a la zona de valor (entre EMA 13 y EMA 26) a favor de la EMA 26; objetivo: canal superior (EMA26 + 2 ATR)."""
    c = [x["c"] for x in b]
    e13, e26, at = A.ema(c, 13), A.ema(c, 26), atr(b)
    out, k, n = [], 40, len(b)
    while k < n - horizon - 1:
        if None in (e13[k], e26[k], e26[k - 3], at[k]):
            k += 1
            continue
        x = b[k]
        up_tr, dn_tr = e26[k] > e26[k - 3] and e13[k] > e26[k], e26[k] < e26[k - 3] and e13[k] < e26[k]
        sig = None
        if up_tr and x["l"] <= e13[k] and x["c"] >= e26[k]:
            sig = True
        elif dn_tr and x["h"] >= e13[k] and x["c"] <= e26[k]:
            sig = False
        if sig is None:
            k += 1
            continue
        entry = x["c"]
        sw = b[max(0, k - 5):k + 1]
        stop = min(min(s["l"] for s in sw), e26[k] - at[k]) if sig else max(max(s["h"] for s in sw), e26[k] + at[k])
        target = e26[k] + 2 * at[k] if sig else e26[k] - 2 * at[k]
        if abs(target - entry) < abs(entry - stop):
            k += 1
            continue
        r = run_trade(b, k, sig, entry, stop, target, horizon, cost)
        if r is not None:
            out.append((x["t"], sig, r))
        k += 5
    return out


def div_signals(b, until=None):
    """Señales de divergencia del histograma MACD con cruce de cero entre los dos extremos
    ('romperle la espalda al oso'). Devuelve [(i, up, entrada, stop, objetivo)]."""
    c = [x["c"] for x in b]
    ml, ms = macd(c)
    h = [None if a is None or s_ is None else a - s_ for a, s_ in zip(ml, ms)]
    e26, at = A.ema(c, 26), atr(b)
    out, n = [], len(b)
    last = -99
    for i in range(60, until if until is not None else n):
        if None in (h[i], h[i - 1], h[i - 2], e26[i], at[i]) or i - last < 10:
            continue
        for up in (True, False):
            turn = (h[i - 1] < 0 and h[i] > h[i - 1] and h[i - 1] <= h[i - 2]) if up else \
                   (h[i - 1] > 0 and h[i] < h[i - 1] and h[i - 1] >= h[i - 2])
            if not turn:
                continue
            j2 = i - 1
            k = j2 - 1
            while k > j2 - 60 and h[k] is not None and ((h[k] < 0) if up else (h[k] > 0)):
                k -= 1
            crossed = k
            while k > j2 - 60 and h[k] is not None and ((h[k] >= 0) if up else (h[k] <= 0)):
                k -= 1
            if k <= j2 - 60 or h[k] is None or crossed == k:
                continue
            seg = range(max(0, k - 25), k + 1)
            j1 = min(seg, key=lambda z: h[z] if h[z] is not None else 9e9) if up else max(seg, key=lambda z: h[z] if h[z] is not None else -9e9)
            p1 = min(b[z]["l"] for z in range(max(0, j1 - 2), j1 + 3)) if up else max(b[z]["h"] for z in range(max(0, j1 - 2), j1 + 3))
            p2 = min(b[z]["l"] for z in range(crossed + 1, i + 1)) if up else max(b[z]["h"] for z in range(crossed + 1, i + 1))
            div = (p2 < p1 and h[j2] > h[j1]) if up else (p2 > p1 and h[j2] < h[j1])
            if not div:
                continue
            entry = b[i]["c"]
            stop = p2 - 0.25 * at[i] if up else p2 + 0.25 * at[i]
            target = e26[i] + 2 * at[i] if up else e26[i] - 2 * at[i]
            if (target - entry > 0) != up or abs(target - entry) < abs(entry - stop):
                continue
            out.append((i, up, entry, stop, target))
            last = i
            break
    return out


def elder_divergencia(b, cost, horizon):
    out = []
    for i, up, entry, stop, target in div_signals(b, len(b) - horizon - 1):
        r = run_trade(b, i, up, entry, stop, target, horizon, cost)
        if r is not None:
            out.append((b[i]["t"], up, r))
    return out


def hull_mayor(b, hb, step, hstep, cost, horizon):
    """Disparador actual de Fenix: giro del Hull 55 a favor del Hull 55 de la temporalidad mayor; objetivo 1:2."""
    c = [x["c"] for x in b]
    hu = A.hma(c, 55)
    d = [None if i < 2 or hu[i] is None or hu[i - 2] is None else hu[i] > hu[i - 2] for i in range(len(b))]
    hc = [x["c"] for x in hb]
    hh = A.hma(hc, 55)
    hd = [None if i < 2 or hh[i] is None or hh[i - 2] is None else hh[i] > hh[i - 2] for i in range(len(hb))]
    ht = close_times(hb, hstep)
    at = atr(b)
    out = []
    for i in range(60, len(b) - horizon - 1):
        if d[i] is None or d[i - 1] is None or d[i] == d[i - 1]:
            continue
        up = d[i]
        if asof(ht, hd, b[i]["t"] + step) != up:
            continue
        w = b[max(0, i - 9):i + 1]
        a = at[i] or 0
        stop = min(min(x["l"] for x in w), b[i]["c"] - 0.5 * a) if up else max(max(x["h"] for x in w), b[i]["c"] + 0.5 * a)
        entry = b[i]["c"]
        target = entry + 2 * abs(entry - stop) if up else entry - 2 * abs(entry - stop)
        r = run_trade(b, i, up, entry, stop, target, horizon, cost)
        if r is not None:
            out.append((b[i]["t"], up, r))
    return out


def ronda2():
    tfs = {"4h": ("1d", 30), "1d": ("1w", 20)}
    # datos de contexto
    ctx = {}
    for tk in ("ES=F", "DX-Y.NYB"):
        try:
            ctx[tk] = {"1h": history(tk, "1h"), "1d": history(tk, "1d")}
            print(tk, "contexto:", len(ctx[tk]["1h"]), "velas 1h,", len(ctx[tk]["1d"]), "diarias")
        except Exception as e:
            print(tk, "sin datos de contexto:", e)
            ctx[tk] = {"1h": [], "1d": []}
    es_d = ctx["ES=F"]["1d"]
    es_c = [x["c"] for x in es_d]
    s60, s250 = A.sma(es_c, 60), A.sma(es_c, 250)
    reg_t = close_times(es_d, MS["1d"])
    regime = [None if a is None or b_ is None else a > b_ for a, b_ in zip(s60, s250)]  # John: True = alcista

    def change24(tk, t):
        rows = ctx[tk]["1h"]
        if not rows:
            return None
        times = close_times(rows, MS["1h"])
        import bisect
        k = bisect.bisect_right(times, t) - 1
        if k < 24:
            return None
        return rows[k]["c"] - rows[k - 24]["c"]

    def sentiment_ok(activo, up, t):
        """Kathy Lien: seguir el flujo. Índices y petróleo con las bolsas; oro en contra del dólar."""
        if activo == "ORO":
            dx = change24("DX-Y.NYB", t)
            return None if dx is None else ((dx < 0) == up)
        es = change24("ES=F", t)
        return None if es is None else ((es > 0) == up)

    recs = []  # (estrategia, tf, activo, t, up, R, flags)
    for activo, tk in ACTIVOS.items():
        cost = float(SPREAD.get(activo, 0))
        try:
            daily = history(tk, "1d")
            h4 = history(tk, "4h")
        except Exception as e:
            print(activo, "sin datos:", e)
            continue
        wk = weekly(daily)
        data = {"4h": h4, "1d": daily, "1w": wk}
        steps = {"4h": MS["4h"], "1d": MS["1d"], "1w": 7 * MS["1d"]}
        for tf, (htf, hz) in tfs.items():
            b, hb = data[tf], data[htf]
            if len(b) < 300 or len(hb) < 60:
                print(activo, tf, "historia insuficiente")
                continue
            imp = impulse(hb)
            imp_t = close_times(hb, steps[htf])
            sets = {"Zona de valor (Elder)": elder_valor(b, cost, hz),
                    "Divergencia MACD (Elder)": elder_divergencia(b, cost, hz),
                    "5-20-50 (Kathy)": estrategia_5_20_50(b, cost, hz, None),
                    "Hull + mayor (Fenix)": hull_mayor(b, hb, steps[tf], steps[htf], cost, hz)}
            for name, trades in sets.items():
                for t, up, r in trades:
                    tc = t + steps[tf]
                    im = asof(imp_t, imp, tc)
                    rg = asof(reg_t, regime, tc)
                    flags = {"impulso": None if im is None else (im == 0 or (im == 1) == up),
                             "regimen": True if activo not in ("NASDAQ", "SP500") or rg is None else (rg == up),
                             "sentimiento": sentiment_ok(activo, up, tc)}
                    recs.append((name, tf, activo, t, up, r, flags))
            print(activo, tf, {k: len(v) for k, v in sets.items()})
    variants = [("", ()), (" + Impulso", ("impulso",)), (" + Régimen", ("regimen",)),
                (" + Sentimiento", ("sentimiento",)), (" + los 3 filtros", ("impulso", "regimen", "sentimiento"))]
    rows = []
    for name in sorted({x[0] for x in recs}):
        for tf in tfs:
            base = [x for x in recs if x[0] == name and x[1] == tf]
            if not base:
                continue
            for vname, keys in variants:
                sel = [x for x in base if all(x[6][k] for k in keys)]
                if len(sel) < 20:
                    continue
                ts = sorted(x[3] for x in sel)
                cut = ts[0] + (ts[-1] - ts[0]) * 2 / 3
                e = stats([x[5] for x in sel if x[3] < cut])
                v = stats([x[5] for x in sel if x[3] >= cut])
                rows.append((name + vname, tf, e, v, sel))
    rows.sort(key=lambda r: (r[3][0] < 15, -(r[3][2] / r[3][0] if r[3][0] else -9)))  # primero las de muestra suficiente
    lines = ["Ronda 2 · Elder, John y Kathy · spread XTB · elegir con 2/3, validar con el último tercio.",
             "✅ = gana en entreno Y en validación (15+ op). t ≥ 2 = poco probable que sea suerte.", ""]
    for name, tf, e, v, _ in rows[:10]:
        ok = "✅" if e[2] > 0 and v[2] > 0 and v[0] >= 15 else "❌"
        lines.append(f"{ok} {name} {tf}: entreno {e[0]} · {e[1]} % · {e[2]:+.1f}R (t {e[3]:.1f}) → valid. {v[0]} · {v[1]} % · {v[2]:+.1f}R (t {v[3]:.1f})")
    if rows:
        name, tf, e, v, sel = rows[0]
        lines += ["", f"Por activo en la mejor ({name} {tf}):"]
        for activo in ACTIVOS:
            r = [x[5] for x in sel if x[2] == activo]
            if r:
                n_, w_, s_, _ = stats(r)
                lines.append(f"  {'✅' if s_ > 0 else '❌'} {activo}: {n_} op · {w_} % · {s_:+.1f}R")
    report = "\n".join(lines)
    print(report)
    print("\nTodas las variantes:")
    for name, tf, e, v, _ in rows:
        print(f"  {name} {tf}: entreno {e} → validación {v}")
    A.send(f"{NAME} · Ronda 2 de estrategias", report + (f"\n{NAME}, cambio y fuera." if MIL else ""), True, 3)


# ================================================================ ToroX en vivo (prueba en papel)
STATE = "toro_state.json"


def load():
    try:
        st = json.load(open(STATE, encoding="utf-8"))
    except Exception:
        st = {}
    for k in ("keys", "trades"):
        st.setdefault(k, [])
    return st


def save(st):
    st["keys"] = st["keys"][-300:]
    json.dump(st, open(STATE, "w", encoding="utf-8"), ensure_ascii=False)


def light_4h(tk):
    rows = yahoo(tk, "60m", range="3mo")
    agg = {}
    for x in rows:
        k0 = x["t"] // MS["4h"] * MS["4h"]
        g = agg.get(k0)
        if g is None:
            agg[k0] = dict(x, t=k0)
        else:
            g["h"], g["l"], g["c"], g["v"] = max(g["h"], x["h"]), min(g["l"], x["l"]), x["c"], g["v"] + x["v"]
    now = time.time() * 1000
    return [agg[k] for k in sorted(agg) if k + MS["4h"] <= now]  # solo velas de 4h cerradas


def change_24h(tk):
    rows = yahoo(tk, "60m", range="5d")
    return rows[-1]["c"] - rows[-25]["c"] if len(rows) > 25 else None


def stats_toro(st):
    cl = [t for t in st["trades"] if t["estado"] != "abierta"]
    ab = sum(1 for t in st["trades"] if t["estado"] == "abierta")
    if not cl:
        return f"0 cerradas, {ab} abiertas."
    w = sum(1 for t in cl if t["r"] > 0)
    out = f"{len(cl)} cerradas · {w * 100 // len(cl)} % aciertos · {sum(t['r'] for t in cl):+.1f}R · {ab} abiertas."
    for lab, val in (("sentimiento ✅", True), ("sentimiento ❌", False)):
        sub = [t for t in cl if t.get("sentimiento") is val]
        if sub:
            out += f" | {lab}: {len(sub)} · {sum(t['r'] for t in sub):+.1f}R"
    return out


def vivo():
    st = load()
    seen = set(st["keys"])
    try:
        es, dx = change_24h("ES=F"), change_24h("DX-Y.NYB")
    except Exception as e:
        print("Sin datos de sentimiento:", e)
        es = dx = None
    bars_cache = {}
    now = time.time() * 1000
    for activo, tk in ACTIVOS.items():
        try:
            b = light_4h(tk)
        except Exception as e:
            print(activo, "sin datos 4h:", e)
            continue
        bars_cache[activo] = b
        if len(b) < 120:
            continue
        for i, up, entry, stop, target in div_signals(b):
            if i < len(b) - 2 or b[i]["t"] + MS["4h"] < now - 2 * MS["4h"]:
                continue  # solo las dos últimas velas cerradas y recientes
            key = f"{tk}|{b[i]['t']}"
            if key in seen:
                continue
            seen.add(key)
            st["keys"].append(key)
            if activo == "ORO":
                sent = None if dx is None else ((dx < 0) == up)
                why = "dólar " + ("bajando" if dx is not None and dx < 0 else "subiendo") + " en 24 h"
            else:
                sent = None if es is None else ((es > 0) == up)
                why = "bolsas " + ("subiendo" if es is not None and es > 0 else "bajando") + " en 24 h"
            risk = abs(entry - stop)
            rr = abs(target - entry) / risk if risk else 0
            st["trades"].append({"id": key, "activo": activo, "tk": tk, "up": up, "t": b[i]["t"], "entrada": entry,
                                 "inval": stop, "objetivo": target, "sentimiento": sent, "estado": "abierta"})
            tag = "✅ a favor" if sent else "❌ en contra" if sent is False else "sin dato"
            head = ("Divergencia alcista confirmada: el precio marcó un mínimo más bajo y el MACD no lo confirmó."
                    if up else "Divergencia bajista confirmada: el precio marcó un máximo más alto y el MACD no lo confirmó.")
            body = (f"{head}\nSentimiento: {tag} ({why}).\n"
                    f"Entrada {A.fmt(entry)} · Invalidación {A.fmt(stop)} · Objetivo {A.fmt(target)} (1:{rr:.1f}).\n"
                    f"Prueba en vivo: {stats_toro(st)}" + (f"\n{NAME}, cambio y fuera." if MIL else ""))
            A.send(f"{NAME} · " + ("▲ COMPRA " if up else "▼ VENTA ") + f"{activo} 4h · Divergencia MACD", body, up, 4)
            print("Señal ToroX:", key, "COMPRA" if up else "VENTA", "sentimiento", sent)
    # seguimiento de operaciones abiertas
    for tr in st["trades"]:
        if tr["estado"] != "abierta":
            continue
        b = bars_cache.get(tr["activo"])
        if not b:
            continue
        after = [x for x in b if x["t"] > tr["t"]]
        risk = abs(tr["entrada"] - tr["inval"])
        if not risk:
            continue
        rr = abs(tr["objetivo"] - tr["entrada"]) / risk
        cost_r = float(SPREAD.get(tr["activo"], 0)) / risk
        res = est = None
        for f in after[:30]:
            if (f["l"] <= tr["inval"]) if tr["up"] else (f["h"] >= tr["inval"]):
                res, est = -1.0, "invalidada"
                break
            if (f["h"] >= tr["objetivo"]) if tr["up"] else (f["l"] <= tr["objetivo"]):
                res, est = rr, "objetivo"
                break
        if res is None and len(after) >= 30:
            last = after[29]["c"]
            res = max(-1.0, min(rr, ((last - tr["entrada"]) if tr["up"] else (tr["entrada"] - last)) / risk))
            est = "vencida"
        if res is None:
            continue
        tr["estado"], tr["r"] = est, round(res - cost_r, 2)
        icon = "✅" if tr["r"] > 0 else "❌"
        txt = {"objetivo": "llegó al objetivo", "invalidada": "tocó la invalidación", "vencida": "venció sin resolverse"}[est]
        A.send(f"{NAME} · Resultado {icon} {tr['activo']} 4h {tr['r']:+.2f}R",
               f"{'▲ COMPRA' if tr['up'] else '▼ VENTA'} {tr['activo']} desde {A.fmt(tr['entrada'])}: {txt}.\n"
               f"Prueba en vivo: {stats_toro(st)}" + (f"\n{NAME}, cambio y fuera." if MIL else ""), tr["r"] > 0, 3)
        print("Operación ToroX cerrada:", tr["id"], est, tr["r"])
    save(st)


if __name__ == "__main__":
    if not A.TOPIC:
        sys.exit("Falta el secreto NTFY_TOPIC.")
    if len(sys.argv) > 1 and sys.argv[1] == "ronda2":
        ronda2()
    elif len(sys.argv) > 1 and sys.argv[1] == "vivo":
        if CFG.get("activo_en_vivo", True):
            vivo()
    else:
        main()

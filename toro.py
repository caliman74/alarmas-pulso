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


if __name__ == "__main__":
    if not A.TOPIC:
        sys.exit("Falta el secreto NTFY_TOPIC.")
    main()

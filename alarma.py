"""Fenix: alarmas Pulso 24/7 con asistente y parte diario.

Cada triángulo del Pulso se analiza antes de llegar al celular:
1. Reglas: puntaje de confluencia 0-100 (tendencia en varias temporalidades, Squeeze,
   Order Blocks, perfil de volumen, flujo, volumen y BTC).
2. Claude (API de Anthropic) redacta el análisis de las señales MEDIA y ALTA.
3. Las señales débiles también llegan, marcadas como DÉBIL y con prioridad baja.
"""
import json, math, os, sys, time, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
API_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
CFG = json.load(open("config.json", encoding="utf-8"))
STATE_FILE = "state.json"
HOSTS = ["https://data-api.binance.vision", "https://api.binance.com"]
HIGHER = {"5m": ["15m", "1h"], "15m": ["1h", "4h"], "30m": ["2h", "4h"], "1h": ["4h", "1d"],
          "2h": ["4h", "1d"], "4h": ["1d", "1w"], "1d": ["1w"]}
_cache = {}
AS = CFG.get("asistente", {})
NAME = AS.get("nombre", "Fenix")
TONO = AS.get("tono", "militar")
MIL = TONO.lower() == "militar"
TONOS = {"militar": "Hablas como un oficial dando un parte militar: frases cortas y directas, vocabulario táctico "
                    "(objetivo, posición, línea de invalidación, confirmado, en observación, proceder con cautela). "
                    f"Terminas siempre con la firma: '{NAME}, cambio y fuera.'"}
TONE_TXT = TONOS.get(TONO.lower(), f"Usa este tono: {TONO}. Firma al final como {NAME}.")
SAL = CFG.get("saludo_diario", {})
METODO = CFG.get("metodo", {})
BACKTEST = False
try:
    MANUAL = open("manual_estrategia.md", encoding="utf-8").read().strip()
except Exception:
    MANUAL = ""
OFFSET = float(SAL.get("utc_offset", -5))


# ---------------------------------------------------------------- datos
def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "alarmas-pulso"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


YAHOO_HOSTS = ["https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com"]
YAHOO = {k.upper(): v for k, v in CFG.get("yahoo", {}).items()}
TF_MS = {"5m": 300000, "15m": 900000, "30m": 1800000, "1h": 3600000, "2h": 7200000, "4h": 14400000,
         "1d": 86400000, "1w": 604800000}
Y_PARAMS = {"5m": ("5m", "5d"), "15m": ("15m", "5d"), "30m": ("30m", "1mo"), "1h": ("60m", "1mo"),
            "2h": ("60m", "3mo"), "4h": ("60m", "3mo"), "1d": ("1d", "1y"), "1w": ("1wk", "5y")}


def symbol_of(asset):
    """Binance: HYPE -> HYPEUSDT. Yahoo: ORO -> Y:GC=F (según config.json)."""
    a = asset.upper()
    return "Y:" + YAHOO[a] if a in YAHOO else a + "USDT"


def is_crypto(asset):
    return asset.upper() not in YAHOO


def yahoo_klines(ticker, tf, rng=None, limit=200):
    interval, rng0 = Y_PARAMS[tf]
    rng = rng or rng0
    err = None
    for h in YAHOO_HOSTS:
        try:
            d = get(f"{h}/v8/finance/chart/{urllib.parse.quote(ticker)}?interval={interval}&range={rng}&includePrePost=false")
            r = d["chart"]["result"][0]
            q = r["indicators"]["quote"][0]
            step = TF_MS["1h"] if interval == "60m" else TF_MS[tf]
            rows = []
            for j, t in enumerate(r.get("timestamp") or []):
                o, hi, lo, c, v = (q[k][j] for k in ("open", "high", "low", "close", "volume"))
                if None in (o, hi, lo, c):
                    continue
                v = v or 1.0  # forex no trae volumen: se usa 1 para que el Pulso funcione
                rows.append([t * 1000, o, hi, lo, c, v, t * 1000 + step - 1, 0, 0, v / 2])
            if tf in ("2h", "4h"):  # Yahoo no tiene 4h: se arman agrupando velas de 1h
                size, agg = TF_MS[tf], {}
                for x in rows:
                    k0 = x[0] // size * size
                    g = agg.get(k0)
                    if g is None:
                        agg[k0] = [k0, x[1], x[2], x[3], x[4], x[5], k0 + size - 1, 0, 0, x[9]]
                    else:
                        g[2], g[3], g[4] = max(g[2], x[2]), min(g[3], x[3]), x[4]
                        g[5] += x[5]
                        g[9] += x[9]
                rows = [agg[k] for k in sorted(agg)]
            if not rows:
                raise ValueError("sin velas")
            return rows[-limit:] if limit else rows
        except Exception as e:
            err = e
    raise err


def klines(sym, tf):
    key = (sym, tf)
    if key in _cache:
        return _cache[key]
    if sym.startswith("Y:"):
        _cache[key] = yahoo_klines(sym[2:], tf)
        return _cache[key]
    err = None
    for h in HOSTS:
        try:
            _cache[key] = get(f"{h}/api/v3/klines?symbol={sym}&interval={tf}&limit=200")
            return _cache[key]
        except Exception as e:  # prueba el siguiente servidor
            err = e
    raise err


def to_bars(k):
    return [{"t": x[0], "o": float(x[1]), "h": float(x[2]), "l": float(x[3]), "c": float(x[4]),
             "v": float(x[5]), "bv": float(x[9]) if len(x) > 9 else float(x[5]) / 2} for x in k]


# ---------------------------------------------------------------- indicadores
def sma(a, n):
    o = [None] * len(a)
    for i in range(n - 1, len(a)):
        w = a[i - n + 1:i + 1]
        if None not in w:
            o[i] = sum(w) / n
    return o


def ema(a, n, alpha=None):
    o, k, p, seed = [None] * len(a), alpha or 2 / (n + 1), None, []
    for i, v in enumerate(a):
        if v is None:
            continue
        if p is None:
            seed.append(v)
            if len(seed) == n:
                p = sum(seed) / n
                o[i] = p
        else:
            p = v * k + p * (1 - k)
            o[i] = p
    return o


def wma(a, n):
    o, d = [None] * len(a), n * (n + 1) / 2
    for i in range(n - 1, len(a)):
        w = a[i - n + 1:i + 1]
        if None not in w:
            o[i] = sum(v * (j + 1) for j, v in enumerate(w)) / d
    return o


def hma(a, n):
    half, full = wma(a, n // 2), wma(a, n)
    return wma([None if x is None or y is None else 2 * x - y for x, y in zip(half, full)], int(math.sqrt(n)))


def stdev(a, n):
    m = sma(a, n)
    return [None if m[i] is None else math.sqrt(sum((a[i - j] - m[i]) ** 2 for j in range(n)) / n) for i in range(len(a))]


def linreg(a, n):
    o, sx, sxx = [None] * len(a), n * (n - 1) / 2, (n - 1) * n * (2 * n - 1) / 6
    for i in range(n - 1, len(a)):
        w = a[i - n + 1:i + 1]
        if None in w:
            continue
        sy, sxy = sum(w), sum(j * v for j, v in enumerate(w))
        sl = (n * sxy - sx * sy) / (n * sxx - sx * sx)
        o[i] = (sy - sl * sx) / n + sl * (n - 1)
    return o


def true_range(b):
    return [x["h"] - x["l"] if i == 0 else max(x["h"] - x["l"], abs(x["h"] - b[i - 1]["c"]), abs(x["l"] - b[i - 1]["c"]))
            for i, x in enumerate(b)]


def rsi(c, n=14):
    o, g, l = [None] * len(c), 0.0, 0.0
    for i in range(1, len(c)):
        d = c[i] - c[i - 1]
        u, w = max(d, 0), max(-d, 0)
        if i <= n:
            g += u
            l += w
            if i == n:
                g /= n
                l /= n
                o[i] = 100 if l == 0 else 100 - 100 / (1 + g / l)
        else:
            g = (g * (n - 1) + u) / n
            l = (l * (n - 1) + w) / n
            o[i] = 100 if l == 0 else 100 - 100 / (1 + g / l)
    return o


def mfi(b, n=14):
    tp = [(x["h"] + x["l"] + x["c"]) / 3 for x in b]
    o = [None] * len(b)
    for i in range(n, len(b)):
        p = m = 0.0
        for j in range(i - n + 1, i + 1):
            f = tp[j] * b[j]["v"]
            if tp[j] > tp[j - 1]:
                p += f
            elif tp[j] < tp[j - 1]:
                m += f
        o[i] = 100 if m == 0 else 100 - 100 / (1 + p / m)
    return o


def pulse(b, umbral=30):
    """Pulso = promedio de RSI, MFI, Estocástico y CCI en escala -100..100. Igual que en la terminal."""
    c = [x["c"] for x in b]
    h = [x["h"] for x in b]
    l = [x["l"] for x in b]
    h14 = [None if i < 13 else max(h[i - 13:i + 1]) for i in range(len(b))]
    l14 = [None if i < 13 else min(l[i - 13:i + 1]) for i in range(len(b))]
    kraw = [None if h14[i] is None else 50 if h14[i] == l14[i] else 100 * (c[i] - l14[i]) / (h14[i] - l14[i]) for i in range(len(b))]
    K = sma(kraw, 3)
    tp = [(x["h"] + x["l"] + x["c"]) / 3 for x in b]
    tps = sma(tp, 20)
    cci = []
    for i, x in enumerate(tp):
        if tps[i] is None:
            cci.append(None)
            continue
        md = sum(abs(tp[i - j] - tps[i]) for j in range(20)) / 20
        cci.append(0 if md == 0 else (x - tps[i]) / (0.015 * md))
    R, M = rsi(c), mfi(b)
    comps = [[None if v is None else (v - 50) * 2 for v in R],
             [None if v is None else (v - 50) * 2 for v in M],
             [None if v is None else (v - 50) * 2 for v in K],
             [None if v is None else max(-100, min(100, v / 2)) for v in cci]]
    raw = [None if any(a[i] is None for a in comps) else sum(a[i] for a in comps) / 4 for i in range(len(b))]
    osc = ema(raw, 3)
    sig = ema(osc, 9)
    ps = []
    for i in range(1, len(b) - 1):
        a, s_, pa, pb = osc[i], sig[i], osc[i - 1], sig[i - 1]
        if None in (a, s_, pa, pb):
            continue
        if pa <= pb and a > s_ and a < -umbral:
            ps.append((i, True))
        elif pa >= pb and a < s_ and a > umbral:
            ps.append((i, False))
    return osc, ps


def hull_dir(c, i, n=55):
    h = hma(c[:i + 1], n)
    if len(h) < 3 or h[-1] is None or h[-3] is None:
        return None
    return h[-1] > h[-3]


def squeeze(b, i):
    c = [x["c"] for x in b[:i + 1]]
    basis, dev, rm = sma(c, 20), stdev(c, 20), sma(true_range(b[:i + 1]), 20)
    hh = [None if j < 19 else max(x["h"] for x in b[j - 19:j + 1]) for j in range(len(c))]
    ll = [None if j < 19 else min(x["l"] for x in b[j - 19:j + 1]) for j in range(len(c))]
    val = linreg([None if hh[j] is None or basis[j] is None else c[j] - ((hh[j] + ll[j]) / 2 + basis[j]) / 2 for j in range(len(c))], 20)
    on = basis[-1] is not None and basis[-1] - 2 * dev[-1] > basis[-1] - 1.5 * rm[-1] and basis[-1] + 2 * dev[-1] < basis[-1] + 1.5 * rm[-1]
    return val[-1], val[-2], on


def order_blocks(b, i):
    b = b[:i + 1]
    atr = ema(true_range(b), 14, 1 / 14)
    z, L = [], 10
    for k in range(L + 1, len(b)):
        x = b[k]
        if atr[k] is None or abs(x["c"] - x["o"]) < atr[k]:
            continue
        hh = max(y["h"] for y in b[k - L:k])
        ll = min(y["l"] for y in b[k - L:k])
        if x["c"] > x["o"] and x["c"] > hh:
            for j in range(k - 1, k - L - 1, -1):
                if b[j]["c"] < b[j]["o"]:
                    z.append(("bull", j, b[j]["h"], b[j]["l"]))
                    break
        elif x["c"] < x["o"] and x["c"] < ll:
            for j in range(k - 1, k - L - 1, -1):
                if b[j]["c"] > b[j]["o"]:
                    z.append(("bear", j, b[j]["h"], b[j]["l"]))
                    break
    live = []
    for t, j, top, bot in z:
        dead = any((t == "bull" and y["c"] < bot) or (t == "bear" and y["c"] > top) for y in b[j + 2:])
        if not dead:
            live.append((t, top, bot))
    return live, atr[-1]


def volume_profile(b, i, n=100, bins=40):
    w = b[max(0, i - n + 1):i + 1]
    lo, hi = min(x["l"] for x in w), max(x["h"] for x in w)
    st = (hi - lo) / bins or 1
    tot = [0.0] * bins
    for x in w:
        a, z = min(bins - 1, int((x["l"] - lo) / st)), min(bins - 1, int((x["h"] - lo) / st))
        for j in range(a, z + 1):
            tot[j] += x["v"] / (z - a + 1)
    poc = tot.index(max(tot))
    up = dn = poc
    acc, allv = tot[poc], sum(tot)
    while acc < allv * 0.7 and (up < bins - 1 or dn > 0):
        nu = tot[up + 1] if up < bins - 1 else -1
        nd = tot[dn - 1] if dn > 0 else -1
        if nu >= nd:
            up += 1
            acc += nu
        else:
            dn -= 1
            acc += nd
    return lo + (poc + 0.5) * st, lo + (up + 1) * st, lo + dn * st


# ---------------------------------------------------------------- asistente: reglas
def analyze(coin, sym, tf, bars, i, up, osc_val):
    """Reúne el contexto de la señal y calcula un puntaje 0-100 a favor de la dirección del triángulo."""
    d = 1 if up else -1
    price = bars[i]["c"]
    c = [x["c"] for x in bars]
    score, favor, contra = 50, [], []

    def add(pts, ok, txt_ok, txt_bad):
        nonlocal score
        if ok is None:
            return
        score += pts if ok else -pts
        (favor if ok else contra).append(txt_ok if ok else txt_bad)

    ctx = {"moneda": coin, "par": sym.replace("Y:", ""), "mercado": "cripto" if is_crypto(coin) else "tradicional (Yahoo Finance)", "temporalidad": tf, "senal": "COMPRA" if up else "VENTA",
           "precio_cierre": price, "pulso": round(osc_val, 1)}

    # Tendencia Hull en la misma temporalidad y en las mayores
    hd = hull_dir(c, i)
    ctx["hull_" + tf] = None if hd is None else ("alcista" if hd else "bajista")
    add(10, None if hd is None else hd == up, f"Hull {tf} a favor", f"Hull {tf} en contra")
    for htf, pts in zip(HIGHER.get(tf, []), (12, 10)):
        try:
            hb = to_bars(klines(sym, htf))[:-1]
            hdir = hull_dir([x["c"] for x in hb], len(hb) - 1)
        except Exception:
            hdir = None
        ctx["hull_" + htf] = None if hdir is None else ("alcista" if hdir else "bajista")
        add(pts, None if hdir is None else hdir == up, f"Hull {htf} a favor", f"Hull {htf} en contra")

    # Squeeze Momentum
    sv, sp, son = squeeze(bars, i)
    if sv is not None and sp is not None:
        rising = sv > sp
        ctx["squeeze"] = {"valor": round(sv, 6), "subiendo": rising, "comprimido": son}
        add(8, rising == up, "Squeeze girando a favor", "Squeeze empujando en contra")
        if son:
            favor.append("Squeeze comprimido (posible arranque fuerte)")
            score += 3

    # Order Blocks
    obs, atr = order_blocks(bars, i)
    sup = max((z for z in obs if z[0] == "bull" and z[2] <= price * 1.002), key=lambda z: z[1], default=None)
    res = min((z for z in obs if z[0] == "bear" and z[2] >= price * 0.998), key=lambda z: z[2], default=None)
    ctx["ob_soporte"] = None if not sup else [round(sup[2], 8), round(sup[1], 8)]
    ctx["ob_resistencia"] = None if not res else [round(res[2], 8), round(res[1], 8)]
    near_sup = sup is not None and atr and price - sup[1] <= atr
    near_res = res is not None and atr and res[2] - price <= atr
    if up:
        if near_sup:
            score += 10
            favor.append("Rebote cerca de un OB de soporte")
        if near_res:
            score -= 8
            contra.append("OB de resistencia muy cerca arriba")
    else:
        if near_res:
            score += 10
            favor.append("Rechazo cerca de un OB de resistencia")
        if near_sup:
            score -= 8
            contra.append("OB de soporte muy cerca abajo")

    # Perfil de volumen
    poc, vah, val = volume_profile(bars, i)
    ctx["perfil"] = {"poc": poc, "vah": vah, "val": val}
    if up:
        if price <= val * 1.003:
            score += 6
            favor.append("Precio en la parte baja del perfil (VAL)")
        elif price >= vah:
            score -= 4
            contra.append("Precio ya arriba del VAH")
    else:
        if price >= vah * 0.997:
            score += 6
            favor.append("Precio en la parte alta del perfil (VAH)")
        elif price <= val:
            score -= 4
            contra.append("Precio ya debajo del VAL")

    # Flujo comprador/vendedor y volumen
    w = bars[max(0, i - 13):i + 1]
    vol = sum(x["v"] for x in w)
    flow = sum(x["bv"] for x in w) / vol * 100 if vol else 50
    ctx["flujo_comprador_pct"] = round(flow, 1) if is_crypto(coin) else None
    if is_crypto(coin) and (flow >= 55 or flow <= 45):
        add(6, (flow >= 55) == up, f"Flujo {'comprador' if flow >= 55 else 'vendedor'} {flow:.0f} %",
            f"Flujo {'comprador' if flow >= 55 else 'vendedor'} {flow:.0f} % (en contra)")
    avg = sum(x["v"] for x in bars[max(0, i - 20):i]) / max(1, min(20, i))
    if avg <= 1.0:  # sin datos de volumen (forex)
        avg = 0
    ctx["volumen_relativo"] = round(bars[i]["v"] / avg, 2) if avg else None
    if avg and bars[i]["v"] > 1.3 * avg:
        score += 4
        favor.append(f"Volumen {bars[i]['v'] / avg:.1f}x sobre el promedio")

    # Pulso extremo
    if abs(osc_val) > 60:
        score += 5
        favor.append("Pulso en zona extrema")

    # ---- Método aprendido (Bull Army, directo 07/12): área de valor, Fibonacci, barridos, estructura, volumen
    if METODO.get("volumen_bajo", True) and avg and bars[i]["v"] < 0.6 * avg:
        score -= 3
        contra.append("Volumen bajo (poca convicción)")
    W = max(24, round(86400000 / TF_MS.get(tf, 900000)))  # velas de un día
    if METODO.get("area_valor", True) and i >= 2 * W:
        cp, ch, cl = volume_profile(bars, i, W)
        pp, ph, pl = volume_profile(bars, i - W, W)
        mig = "subiendo" if cp > pp and cl > pl else "bajando" if cp < pp and ch < ph else "superpuesta"
        ctx["area_valor"] = {"migracion": mig, "poc_actual": cp, "poc_anterior": pp}
        if mig != "superpuesta":
            ok = (mig == "subiendo") == up
            add(6, ok, f"Área de valor {mig} (a favor)", f"Área de valor {mig}: el valor se mueve en contra")
    if METODO.get("fibonacci", True):
        w0 = max(0, i - 79)
        seg = bars[w0:i + 1]
        hi_j = max(range(len(seg)), key=lambda j: seg[j]["h"])
        lo_j = min(range(len(seg)), key=lambda j: seg[j]["l"])
        hi, lo = seg[hi_j]["h"], seg[lo_j]["l"]
        if hi > lo:
            imp_up = lo_j < hi_j
            retr = (hi - price) / (hi - lo) if imp_up else (price - lo) / (hi - lo)
            ctx["fibo"] = {"impulso": "alcista" if imp_up else "bajista", "retroceso": round(retr, 3), "max": hi, "min": lo}
            if imp_up == up:
                if 0.6 <= retr <= 0.75:
                    score += 8
                    favor.append("Retroceso a la zona Fibo 0,618–0,714 del impulso")
                elif 0.18 <= retr <= 0.3:
                    score += 5
                    favor.append("Reacción en Fibo 0,23: tendencia fuerte")
    if METODO.get("barridos", True) and i >= 35:
        prev = bars[i - 32:i - 2]
        rec = bars[i - 2:i + 1]
        if up:
            pmin = min(x["l"] for x in prev)
            if min(x["l"] for x in rec) < pmin and price > pmin:
                score += 7
                favor.append("Barrió mínimos previos y recuperó")
        else:
            pmax = max(x["h"] for x in prev)
            if max(x["h"] for x in rec) > pmax and price < pmax:
                score += 7
                favor.append("Barrió máximos previos y perdió")
    if METODO.get("estructura", True) and i >= 70:
        seg = bars[i - 59:i + 1]
        if up:
            L = min(range(len(seg)), key=lambda j: seg[j]["l"])
            before = seg[max(0, L - 25):L]
            if L >= 5 and before:
                ref = max(x["h"] for x in before)
                ok = any(x["h"] > ref for x in seg[L + 1:])
                add(5 if ok else 4, ok, "Estructura: ya hizo un máximo más alto", "Rebote sin máximo más alto (estructura débil)")
        else:
            H = max(range(len(seg)), key=lambda j: seg[j]["h"])
            before = seg[max(0, H - 25):H]
            if H >= 5 and before:
                ref = min(x["l"] for x in before)
                ok = any(x["l"] < ref for x in seg[H + 1:])
                add(5 if ok else 4, ok, "Estructura: ya hizo un mínimo más bajo", "Caída sin mínimo más bajo (estructura débil)")

    # ---- Niveles clave por activo (de los análisis que le enseñas a Fenix) y eventos macro
    if not BACKTEST:
        lvl = CFG.get("niveles", {}).get(coin.upper())
        hoy = local_now().strftime("%Y-%m-%d")
        if lvl and hoy <= lvl.get("vence", "9999-12-31"):
            src = lvl.get("fuente", "tu análisis")
            ctx["niveles_clave"] = lvl
            a = lvl.get("alcista_sobre")
            if a is not None:
                if up:
                    add(8 if price < a else 6, price >= a, f"Sobre el nivel clave {lv(a)} ({src})", f"Debajo de {lv(a)}: aún no confirma alza ({src})")
                else:
                    add(4 if price < a else 6, price < a, f"Debajo del nivel clave {lv(a)} ({src})", f"Sobre {lv(a)}: el nivel alcista está ganado ({src})")
            b_ = lvl.get("bajista_bajo")
            if b_ is not None and price < b_:
                add(6 if not up else 4, not up, f"Perdió el nivel {lv(b_)} ({src})", f"Precio bajo {lv(b_)}: zona débil ({src})")
            for key, is_buy_zone in (("zona_compras", True), ("zona_cortos", False)):
                z = lvl.get(key)
                if z and min(z) * 0.997 <= price <= max(z) * 1.003:
                    add(8 if up == is_buy_zone else 6, up == is_buy_zone,
                        f"En la {'zona de compras' if is_buy_zone else 'zona de cortos'} {lv(min(z))}–{lv(max(z))} ({src})",
                        f"Choca con la {'zona de compras' if is_buy_zone else 'zona de cortos'} {lv(min(z))}–{lv(max(z))} ({src})")
        for ev in CFG.get("eventos", []):
            if ev.get("fecha") == hoy:
                score -= 3
                contra.append(f"Hoy: {ev.get('nombre', 'evento macro')} (alta volatilidad)")
                ctx["evento_hoy"] = ev.get("nombre")

    # Contexto de BTC
    if coin.upper() != "BTC" and is_crypto(coin):
        try:
            bb = to_bars(klines("BTCUSDT", HIGHER.get(tf, [tf])[0]))[:-1]
            bdir = hull_dir([x["c"] for x in bb], len(bb) - 1)
        except Exception:
            bdir = None
        ctx["btc_hull"] = None if bdir is None else ("alcista" if bdir else "bajista")
        add(8, None if bdir is None else bdir == up, "BTC acompaña", "BTC va en contra")

    # Invalidación: mínimo/máximo reciente u OB
    lows, highs = [x["l"] for x in bars[max(0, i - 10):i + 1]], [x["h"] for x in bars[max(0, i - 10):i + 1]]
    inval = min(lows + ([sup[2]] if near_sup else [])) if up else max(highs + ([res[1]] if near_res else []))
    ctx["invalidacion"] = inval
    rr = float(CFG.get("objetivo_rr", 2))
    ctx["objetivo_rr"] = rr
    ctx["objetivo"] = price + rr * abs(price - inval) if up else price - rr * abs(price - inval)

    score = max(0, min(100, round(score)))
    level = "ALTA" if score >= 65 else "MEDIA" if score >= 45 else "DÉBIL"
    ctx.update({"puntaje": score, "calidad": level, "a_favor": favor, "en_contra": contra})
    return ctx


# ---------------------------------------------------------------- asistente: Claude
SYSTEM = (
    f"Eres {NAME}, el asistente de trading personal del usuario. {TONE_TXT} "
    "Recibes en JSON una señal del indicador Pulso (triángulo de compra o venta) con su contexto técnico y un puntaje calculado por reglas. "
    "Escribe en español un análisis breve para una notificación del celular: máximo 5 líneas cortas, texto plano, sin markdown ni emojis. "
    "Línea 1: veredicto en una frase (por qué la señal es fuerte o floja). "
    "Línea 2: 'A favor:' los 2-3 puntos más importantes. "
    "Línea 3: 'En contra:' los 1-2 riesgos principales (o 'nada relevante'). "
    "Línea 4: 'Invalida si:' el nivel de invalidación y 'Objetivo 1:N:' el precio objetivo del JSON. "
    "Línea 5: la firma. "
    "Usa solo los datos del JSON, no inventes niveles ni noticias, y no prometas resultados."
    + (" Aplica además este manual de estrategia que aprendiste del usuario:\n" + MANUAL if MANUAL else "")
)

SYSTEM_PARTE = (
    f"Eres {NAME}, el asistente de trading personal del usuario. {TONE_TXT} "
    "Recibes en JSON el estado del mercado de sus monedas (últimas 24 h y tendencia diaria del Hull) y las señales del día anterior. "
    "Escribe en español el parte diario de la mañana para una notificación del celular: máximo 10 líneas, texto plano, sin markdown ni emojis. "
    "Incluye: situación general (BTC y ETH), mayores movimientos, cuántas monedas están en tendencia diaria alcista, "
    "las señales importantes de ayer (ALTA y MEDIA) con moneda, dirección y puntaje, y cuántas fueron débiles. "
    "Incluye una línea con el estado de la prueba en vivo de Fenix (campo prueba_en_vivo) y otra de ToroX (campo torox_prueba_en_vivo), si existe. "
    "Si no hubo señales, dilo. Usa solo los datos del JSON, no inventes noticias ni predicciones. Termina con la firma."
)


def claude(system, data, max_tokens=300):
    if not API_KEY:
        return None
    body = {"model": CFG.get("modelo_ia", "claude-haiku-5-5"), "max_tokens": max_tokens, "system": system,
            "messages": [{"role": "user", "content": json.dumps(data, ensure_ascii=False)}]}
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=json.dumps(body).encode(),
                                 headers={"x-api-key": API_KEY, "anthropic-version": "2023-06-01",
                                          "content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=45) as r:
        d = json.loads(r.read())
    return "".join(b.get("text", "") for b in d.get("content", []) if b.get("type") == "text").strip() or None


def ask_claude(ctx):
    return claude(SYSTEM, ctx)


def rules_text(ctx):
    first = lambda xs: sorted(xs, key=lambda x: 0 if ("nivel" in x or "zona de" in x or "Hoy:" in x) else 1)
    f = ", ".join(first(ctx["a_favor"])[:4]) or "nada destacado"
    c = ", ".join(first(ctx["en_contra"])[:4]) or "nada relevante"
    inv = fmt(ctx["invalidacion"])
    if ctx.get("disparador"):
        head = (f"Disparador activado. Contexto {ctx['calidad'].lower()} ({ctx['puntaje']}/100)." if MIL
                else f"Disparador activado · contexto {ctx['calidad'].lower()} ({ctx['puntaje']}/100).")
        if MIL:
            return f"{head}\nA favor: {f}.\nEn contra: {c}.\nLínea de invalidación: {inv} · Objetivo 1:{ctx['objetivo_rr']:g}: {fmt(ctx['objetivo'])}.\n{NAME}, cambio y fuera."
    if MIL:
        head = {"ALTA": "Señal confirmada. Alta confluencia.", "MEDIA": "Señal en observación. Confluencia parcial.",
                "DÉBIL": "Señal débil, no confirmada. Proceder con cautela."}[ctx["calidad"]]
        return f"{head}\nA favor: {f}.\nEn contra: {c}.\nLínea de invalidación: {inv} · Objetivo 1:{ctx['objetivo_rr']:g}: {fmt(ctx['objetivo'])}.\n{NAME}, cambio y fuera."
    return f"A favor: {f}.\nEn contra: {c}.\nInvalida si: {inv} · Objetivo 1:{ctx['objetivo_rr']:g}: {fmt(ctx['objetivo'])}.\n— {NAME}"


# ---------------------------------------------------------------- envío
def lv(p):
    return f"{int(p):,}".replace(",", ".") if float(p).is_integer() else fmt(p)


def fmt(p):
    d = 2 if p >= 1000 else 3 if p >= 10 else 4 if p >= 1 else 5 if p >= 0.01 else 8
    return f"{p:,.{d}f}".replace(",", "X").replace(".", ",").replace("X", ".")


def send(title, msg, buy, priority=4):
    body = json.dumps({"topic": TOPIC, "title": title, "message": msg, "priority": priority,
                       "tags": ["green_circle" if buy else "red_circle"]}).encode()
    req = urllib.request.Request("https://ntfy.sh/", data=body, headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=20).read()


def handle_signal(coin, sym, tf, bars, i, up, osc_val, hull_mode=False, state=None):
    ctx = analyze(coin, sym, tf, bars, i, up, osc_val)
    if hull_mode:  # mismas reglas de stop y objetivo que en la prueba validada
        atr = ema(true_range(bars[:i + 1]), 14, 1 / 14)
        inval = stop_level(bars, i, up, atr)
        rr = float(CFG.get("objetivo_rr", 2))
        ctx["invalidacion"] = inval
        ctx["objetivo"] = bars[i]["c"] + rr * abs(bars[i]["c"] - inval) if up else bars[i]["c"] - rr * abs(bars[i]["c"] - inval)
        ctx["disparador"] = f"Giro del Hull {tf} con el Hull diario a favor"
        if state is not None:
            state.setdefault("trades", []).append({
                "id": f"{sym}|{tf}|{bars[i]['t']}", "activo": coin.upper(), "sym": sym, "tf": tf, "up": up,
                "t": bars[i]["t"], "entrada": bars[i]["c"], "inval": inval, "objetivo": ctx["objetivo"],
                "puntaje": ctx["puntaje"], "estado": "abierta"})
    weak = ctx["calidad"] == "DÉBIL"
    text = None
    if not weak or hull_mode:
        try:
            text = ask_claude(ctx)
        except Exception as e:
            print("Claude no respondió:", e)
    body = (text or rules_text(ctx)) + f"\nCierre: {fmt(ctx['precio_cierre'])} · Pulso: " + ("%.1f" % osc_val).replace(".", ",")
    ctx["texto"] = body
    title = f"{NAME} · " + ("▲ COMPRA " if up else "▼ VENTA ") + f"{coin.upper()} {tf} · {ctx['calidad']} {ctx['puntaje']}/100"
    if hull_mode:
        title = f"{NAME} · " + ("▲ COMPRA " if up else "▼ VENTA ") + f"{coin.upper()} {tf} · Hull + diario · contexto {ctx['puntaje']}/100"
        body = f"{ctx['disparador']} (prueba en vivo).\n" + body
    prio = 2 if weak else 5 if ctx["calidad"] == "ALTA" else 4
    modo = CFG.get("debiles", "no_enviar")
    minimo = float(CFG.get("aviso_minimo", 0))
    if hull_mode:
        send(title, body, up, 4)
    elif ctx["puntaje"] < minimo:
        print(f"Señal bajo el mínimo de aviso ({minimo:g}) registrada sin notificar:", title)
    elif weak and modo == "no_enviar":
        print("Señal débil registrada sin notificar:", title)
    else:
        send(title, body, up, 1 if weak and modo == "silencio" else prio)
    return ctx


# ---------------------------------------------------------------- disparador Hull + prueba en vivo
def live_hull_signals(sym, tf, bars):
    """Giros del Hull en las últimas velas cerradas, solo si el Hull de la temporalidad mayor va a favor."""
    higher = {"15m": "1h", "1h": "4h", "4h": "1d", "1d": "1w"}.get(tf, "1d")
    c = [x["c"] for x in bars]
    hu = hma(c, 55)
    d = [None if j < 2 or hu[j] is None or hu[j - 2] is None else hu[j] > hu[j - 2] for j in range(len(bars))]
    try:
        hk = klines(sym, higher)
        hb = to_bars(hk)
        if hk[-1][6] >= time.time() * 1000:
            hb = hb[:-1]  # solo velas cerradas de la temporalidad mayor
        hdir = hull_dir([x["c"] for x in hb], len(hb) - 1)
    except Exception as e:
        print(f"{sym} {higher}: sin tendencia mayor ({e})")
        return []
    out = []
    for j in range(3, len(bars) - 1):
        if d[j] is not None and d[j - 1] is not None and d[j] != d[j - 1] and hdir is not None and d[j] == hdir:
            out.append((j, d[j]))
    return out


def track_trades(state):
    """Cierra las operaciones simuladas que tocaron objetivo o invalidación y avisa el resultado."""
    vmax = int(CFG.get("prueba_en_vivo", {}).get("velas_max", 30))
    fee = float(CFG.get("comision_pct", 0.05)) / 100
    closed = []
    for tr in state.get("trades", []):
        if tr["estado"] != "abierta":
            continue
        try:
            k = klines(tr["sym"], tr["tf"])
        except Exception as e:
            print("Seguimiento sin datos:", tr["id"], e)
            continue
        now = time.time() * 1000
        after = [b for b, kk in zip(to_bars(k), k) if kk[0] > tr["t"] and kk[6] < now]  # velas cerradas posteriores
        risk = abs(tr["entrada"] - tr["inval"])
        rr = abs(tr["objetivo"] - tr["entrada"]) / risk if risk else 0
        fee_r = 2 * fee * tr["entrada"] / risk if risk else 0
        res = None
        for f in after[:vmax]:
            if (f["l"] <= tr["inval"]) if tr["up"] else (f["h"] >= tr["inval"]):
                res, est = -1.0, "invalidada"
                break
            if (f["h"] >= tr["objetivo"]) if tr["up"] else (f["l"] <= tr["objetivo"]):
                res, est = rr, "objetivo"
                break
        if res is None and len(after) >= vmax:
            last = after[vmax - 1]["c"]
            res = max(-1.0, min(rr, ((last - tr["entrada"]) if tr["up"] else (tr["entrada"] - last)) / risk))
            est = "vencida"
        if res is not None:
            tr["estado"], tr["r"] = est, round(res - fee_r, 2)
            tr["cierre"] = local_now().strftime("%Y-%m-%d")
            closed.append(tr)
    for tr in closed:
        icon = "✅" if tr["r"] > 0 else "❌"
        txt = {"objetivo": "llegó al objetivo", "invalidada": "tocó la invalidación", "vencida": "venció sin resolverse"}[tr["estado"]]
        s_ = stats_trades(state)
        send(f"{NAME} · Resultado {icon} {tr['activo']} {tr['tf']} {tr['r']:+.2f}R",
             f"{'▲ COMPRA' if tr['up'] else '▼ VENTA'} {tr['activo']} desde {fmt(tr['entrada'])}: {txt}.\n"
             f"Prueba en vivo: {s_}" + (f"\n{NAME}, cambio y fuera." if MIL else ""), tr["r"] > 0, 3)
        print("Operación cerrada:", tr["id"], tr["estado"], tr["r"])


def toro_resumen():
    """Resumen de la prueba en vivo de ToroX (si existe toro_state.json)."""
    try:
        st = json.load(open("toro_state.json", encoding="utf-8"))
    except Exception:
        return ""
    cl = [t for t in st.get("trades", []) if t["estado"] != "abierta"]
    ab = sum(1 for t in st.get("trades", []) if t["estado"] == "abierta")
    if not cl:
        return f"0 cerradas, {ab} abiertas."
    w = sum(1 for t in cl if t["r"] > 0)
    return f"{len(cl)} cerradas · {w * 100 // len(cl)} % aciertos · {sum(t['r'] for t in cl):+.1f}R · {ab} abiertas."


def stats_trades(state):
    tr = [t for t in state.get("trades", []) if t["estado"] != "abierta"]
    abiertas = sum(1 for t in state.get("trades", []) if t["estado"] == "abierta")
    if not tr:
        return f"0 cerradas, {abiertas} abiertas."
    w = sum(1 for t in tr if t["r"] > 0)
    return f"{len(tr)} cerradas · {w * 100 // len(tr)} % aciertos · {sum(t['r'] for t in tr):+.1f}R · {abiertas} abiertas."


# ---------------------------------------------------------------- parte diario
def local_now():
    return datetime.now(timezone.utc) + timedelta(hours=OFFSET)


def assets():
    return CFG.get("activos") or CFG.get("monedas", [])


def parte_diario(state, forced=False):
    now = local_now()
    hoy = now.strftime("%Y-%m-%d")
    hh, mm = [int(x) for x in str(SAL.get("hora", "07:00")).split(":")]
    if not forced:
        if not SAL.get("activo", True) or state["saludos"] and state["saludos"][-1] == hoy:
            return False
        if (now.hour, now.minute) < (hh, mm):
            return False
    mercado = []
    for c in [a.upper() for a in assets()]:
        try:
            k = klines(symbol_of(c), "1d")
            allb = to_bars(k)
            still_open = k[-1][6] >= time.time() * 1000
            closed = allb[:-1] if still_open else allb
            last = allb[-1]["c"]
            prev = closed[-1]["c"] if still_open else closed[-2]["c"]
            hd = hull_dir([x["c"] for x in closed], len(closed) - 1)
        except Exception as e:
            print(f"{c}: sin datos diarios ({e})")
            continue
        mercado.append({"activo": c, "moneda": c, "precio": last, "cambio_24h_pct": round((last - prev) / prev * 100, 2),
                        "hull_diario": None if hd is None else ("alcista" if hd else "bajista")})
    ayer = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    senales = [x for x in state["log"] if x["dia"] == ayer]
    imp = sorted([x for x in senales if x["calidad"] != "DÉBIL"], key=lambda x: -x["puntaje"])
    data = {"fecha": hoy, "ayer": ayer, "mercado": mercado, "senales_importantes_ayer": imp[:10],
            "senales_debiles_ayer": len(senales) - len(imp), "prueba_en_vivo": stats_trades(state),
            "torox_prueba_en_vivo": toro_resumen()}
    text = None
    try:
        text = claude(SYSTEM_PARTE, data, 500)
    except Exception as e:
        print("Claude no respondió (parte diario):", e)
    if not text:
        text = parte_reglas(data)
    send(f"{NAME} · Parte diario {now.strftime('%d/%m')}", text, True, 3)
    if not forced:
        state["saludos"].append(hoy)
    print("Parte diario enviado")
    return True


def parte_reglas(d):
    m = {x["moneda"]: x for x in d["mercado"]}
    pc = lambda v: ("+" if v >= 0 else "") + ("%.1f" % v).replace(".", ",") + " %"
    lines = ["Parte diario. Situación del frente:" if MIL else "Resumen del mercado:"]
    top = " · ".join(f"{c} {fmt(m[c]['precio'])} ({pc(m[c]['cambio_24h_pct'])})" for c in ("BTC", "ETH") if c in m)
    if top:
        lines.append(top)
    if d["mercado"]:
        best = max(d["mercado"], key=lambda x: x["cambio_24h_pct"])
        worst = min(d["mercado"], key=lambda x: x["cambio_24h_pct"])
        lines.append(f"Mayor avance: {best['moneda']} {pc(best['cambio_24h_pct'])} · Mayor retroceso: {worst['moneda']} {pc(worst['cambio_24h_pct'])}")
        al = sum(1 for x in d["mercado"] if x["hull_diario"] == "alcista")
        lines.append(f"Tendencia diaria (Hull 1d): {al} de {len(d['mercado'])} en avance.")
    imp = d["senales_importantes_ayer"]
    if imp or d["senales_debiles_ayer"]:
        lines.append(f"Señales de ayer: {len(imp)} importante(s), {d['senales_debiles_ayer']} débil(es).")
        for x in imp[:6]:
            lines.append(f"{'▲' if x['senal'] == 'COMPRA' else '▼'} {x['moneda']} {x['tf']} {x['calidad']} {x['puntaje']} ({fmt(x['precio'])})")
    else:
        lines.append("Sin señales ayer. Sector tranquilo." if MIL else "No hubo señales ayer.")
    lines.append("Prueba en vivo Fenix: " + d.get("prueba_en_vivo", ""))
    if d.get("torox_prueba_en_vivo"):
        lines.append("Prueba en vivo ToroX: " + d["torox_prueba_en_vivo"])
    lines.append(f"{NAME}, cambio y fuera." if MIL else f"— {NAME}")
    return "\n".join(lines)


def load_state():
    try:
        st = json.load(open(STATE_FILE, encoding="utf-8"))
    except Exception:
        st = {}
    if isinstance(st, list):  # formato anterior
        st = {"keys": st}
    for k in ("keys", "log", "saludos", "trades"):
        st.setdefault(k, [])
    return st


def save_state(st):
    lim = (local_now() - timedelta(days=8)).strftime("%Y-%m-%d")
    st["keys"] = st["keys"][-500:]
    st["log"] = [x for x in st["log"] if x["dia"] >= lim]
    st["saludos"] = st["saludos"][-30:]
    json.dump(st, open(STATE_FILE, "w", encoding="utf-8"), ensure_ascii=False)


# ---------------------------------------------------------------- backtest
_hist = {}


def history(sym, tf, days):
    """Velas históricas: Binance (paginando hacia atrás) o Yahoo."""
    key = (sym, tf, days)
    if key in _hist:
        return _hist[key]
    if sym.startswith("Y:"):
        if TF_MS[tf] < 3600000:
            rng = "1mo"
        elif TF_MS[tf] < 86400000:
            rng = "6mo" if days <= 180 else "1y" if days <= 365 else "2y"
        else:
            rng = "5y" if tf == "1d" else "10y"
        rows = yahoo_klines(sym[2:], tf, rng, None)
    else:
        need = int(days * 86400000 / TF_MS[tf]) + 5
        rows, end = [], None
        while len(rows) < need:
            q = f"symbol={sym}&interval={tf}&limit=1000" + (f"&endTime={end}" if end else "")
            chunk = None
            for h in HOSTS:
                try:
                    chunk = get(f"{h}/api/v3/klines?{q}")
                    break
                except Exception:
                    continue
            if not chunk:
                break
            rows = chunk + rows
            end = chunk[0][0] - 1
            if len(chunk) < 1000:
                break
    _hist[key] = rows
    return rows


def backtest(days=30, horizon=None):
    horizon = horizon or int(CFG.get("backtest_velas", 96))
    global BACKTEST
    BACKTEST = True
    tf = CFG["temporalidades"][0]
    step = TF_MS[tf]
    res = {"viejo": {}, "nuevo": {}}
    detail = []
    risks = []
    orig_klines = globals()["klines"]
    for coin in assets():
        sym = symbol_of(coin)
        try:
            base = history(sym, tf, days)
        except Exception as e:
            print(f"{coin}: sin historia ({e})")
            continue
        if len(base) < 400:
            print(f"{coin}: historia insuficiente ({len(base)} velas)")
            continue
        htf_rows = {}
        for htf in HIGHER.get(tf, []) + ["1d"]:
            try:
                htf_rows[htf] = history(sym, htf, days + 90)
            except Exception:
                htf_rows[htf] = []
        btc_rows = {}
        if is_crypto(coin) and coin.upper() != "BTC":
            for htf in HIGHER.get(tf, [tf])[:1]:
                try:
                    btc_rows[htf] = history("BTCUSDT", htf, days + 90)
                except Exception:
                    btc_rows[htf] = []
        bars = to_bars(base)
        osc, ps = pulse(bars + [dict(bars[-1])], float(CFG.get("umbral_pulso", 30)))
        n = len(bars)
        for i, up in ps:
            if i < 300 or i > n - horizon - 1:
                continue
            t_now = bars[i]["t"] + step

            def fake_klines(s_, t_, _t=t_now):
                src = btc_rows.get(t_) if s_ == "BTCUSDT" and sym != "BTCUSDT" else htf_rows.get(t_, [])
                rows = [r for r in (src or []) if r[0] < _t]
                return rows[-250:] + [rows[-1]] if rows else rows  # la última se trata como vela abierta

            globals()["klines"] = fake_klines
            win = bars[i - 299:i + 1]
            out = {}
            for mode in ("viejo", "nuevo"):
                for k in ("area_valor", "fibonacci", "barridos", "estructura", "volumen_bajo"):
                    METODO[k] = mode == "nuevo"
                try:
                    out[mode] = analyze(coin, sym, tf, win, 299, up, osc[i])
                except Exception as e:
                    out[mode] = None
                    print("error analizando", coin, e)
            globals()["klines"] = orig_klines
            if not out.get("nuevo"):
                continue
            entry = bars[i]["c"]
            inval = out["nuevo"]["invalidacion"]
            risk = abs(entry - inval)
            if risk <= 0 or risk / entry > 0.08:
                continue
            rr = float(CFG.get("objetivo_rr", 2))
            target = entry + rr * risk if up else entry - rr * risk
            fee_r = 2 * float(CFG.get("comision_pct", 0.05)) / 100 * entry / risk  # entrada + salida, en R
            result = 0.0
            for f in bars[i + 1:i + 1 + horizon]:
                hit_stop = f["l"] <= inval if up else f["h"] >= inval
                hit_tp = f["h"] >= target if up else f["l"] <= target
                if hit_stop:
                    result = -1.0
                    break
                if hit_tp:
                    result = rr
                    break
            else:
                last = bars[min(n - 1, i + horizon)]["c"]
                result = max(-1.0, min(rr, ((last - entry) if up else (entry - last)) / risk))
            result -= fee_r
            risks.append(risk / entry * 100)
            for mode in ("viejo", "nuevo"):
                c = out.get(mode)
                if not c:
                    continue
                q = c["calidad"]
                r = res[mode].setdefault(q, [])
                r.append(result)
            detail.append((coin, out["viejo"]["calidad"] if out.get("viejo") else "-", out["nuevo"]["calidad"], result))
    for k in ("area_valor", "fibonacci", "barridos", "estructura", "volumen_bajo"):
        METODO[k] = CFG.get("metodo", {}).get(k, True)
    BACKTEST = False

    rr = float(CFG.get("objetivo_rr", 2))
    fee = float(CFG.get("comision_pct", 0.05))

    def stats(r):
        wins = sum(1 for x in r if x > 0)
        return f"{len(r)} señales · aciertos {wins * 100 // len(r)} % · {sum(r):+.1f}R" if r else "0 señales"

    def block(name, d):
        lines = [f"  {q}: {stats(d.get(q, []))}" for q in ("ALTA", "MEDIA", "DÉBIL")]
        lines.append(f"  ALTA+MEDIA: {stats(d.get('ALTA', []) + d.get('MEDIA', []))}")
        return name + "\n" + "\n".join(lines)

    total = sum(len(v) for v in res["nuevo"].values())
    avg_risk = sum(risks) / len(risks) if risks else 0
    head = (f"Backtest {days} días · {tf} · {total} triángulos\n"
            f"Objetivo 1:{rr:g}, máx. {horizon} velas, comisión {fee:g} % por lado (riesgo medio {avg_risk:.2f} % del precio).\n"
            f"Con 1:{rr:g} se gana con más de {100 / (1 + rr):.0f} % de aciertos.")
    report = head + "\n" + block("SIN método nuevo:", res["viejo"]) + "\n" + block("CON método nuevo:", res["nuevo"])
    by = {}
    for coin, _, q, r in detail:
        if q != "DÉBIL":
            by.setdefault(coin, []).append(r)
    ranking = sorted(by.items(), key=lambda kv: -sum(kv[1]))
    per = "Por activo (ALTA+MEDIA, método nuevo):\n" + "\n".join(
        f"  {'✅' if sum(r) > 0 else '❌'} {c}: {len(r)} · {sum(1 for x in r if x > 0) * 100 // len(r)} % · {sum(r):+.1f}R" for c, r in ranking)
    print(report + "\n\n" + per)
    send(f"{NAME} · Backtest {days} días", report + "\n" + per + (f"\n{NAME}, cambio y fuera." if MIL else ""), True, 3)
    return res


# ---------------------------------------------------------------- prueba comparativa
def simulate(bars, i, up, inval, rr, horizon):
    entry = bars[i]["c"]
    risk = abs(entry - inval)
    if risk <= 0 or risk / entry > 0.15:
        return None
    target = entry + rr * risk if up else entry - rr * risk
    fee_r = 2 * float(CFG.get("comision_pct", 0.05)) / 100 * entry / risk
    for f in bars[i + 1:i + 1 + horizon]:
        if (f["l"] <= inval) if up else (f["h"] >= inval):
            return -1.0 - fee_r
        if (f["h"] >= target) if up else (f["l"] <= target):
            return rr - fee_r
    last = bars[min(len(bars) - 1, i + horizon)]["c"]
    return max(-1.0, min(rr, ((last - entry) if up else (entry - last)) / risk)) - fee_r


def comparar():
    """Prueba todas las combinaciones de temporalidad, objetivo y puntaje mínimo.
    Elige con los primeros 2/3 de la historia y valida con el último tercio."""
    global BACKTEST
    BACKTEST = True
    plan = CFG.get("comparar", {})
    tfs = plan.get("temporalidades", {"15m": 30, "1h": 120, "4h": 365})
    rrs = plan.get("objetivos", [1, 1.5, 2])
    mins = plan.get("puntajes", [45, 55, 65, 75])
    horizons = plan.get("velas", {"15m": 96, "1h": 48, "4h": 30})
    recs = []  # (activo, tf, entrenamiento/validación, puntaje, {rr: R})
    orig_klines = globals()["klines"]
    for tf, days in tfs.items():
        step = TF_MS[tf]
        for coin in assets():
            sym = symbol_of(coin)
            try:
                base = history(sym, tf, days)
            except Exception as e:
                print(f"{coin} {tf}: sin historia ({e})")
                continue
            if len(base) < 400:
                print(f"{coin} {tf}: historia insuficiente ({len(base)} velas)")
                continue
            htf_rows = {}
            for htf in HIGHER.get(tf, []):
                try:
                    htf_rows[htf] = history(sym, htf, days + 120)
                except Exception:
                    htf_rows[htf] = []
            btc_rows = {}
            first_htf = HIGHER.get(tf, [tf])[0]
            if is_crypto(coin) and coin.upper() != "BTC":
                try:
                    btc_rows[first_htf] = history("BTCUSDT", first_htf, days + 120)
                except Exception:
                    btc_rows[first_htf] = []
            bars = to_bars(base)
            osc, ps = pulse(bars + [dict(bars[-1])], float(CFG.get("umbral_pulso", 30)))
            n = len(bars)
            hz = int(horizons.get(tf, 48))
            t0, t1 = bars[300]["t"], bars[n - hz - 1]["t"]
            cut = t0 + (t1 - t0) * 2 / 3
            for i, up in ps:
                if i < 300 or i > n - hz - 1:
                    continue
                t_now = bars[i]["t"] + step

                def fake_klines(s_, t_, _t=t_now):
                    src = btc_rows.get(t_) if s_ == "BTCUSDT" and sym != "BTCUSDT" else htf_rows.get(t_, [])
                    rows = [r for r in (src or []) if r[0] < _t]
                    return rows[-250:] + [rows[-1]] if rows else rows

                globals()["klines"] = fake_klines
                try:
                    ctx = analyze(coin, sym, tf, bars[i - 299:i + 1], 299, up, osc[i])
                except Exception as e:
                    print("error analizando", coin, tf, e)
                    ctx = None
                globals()["klines"] = orig_klines
                if not ctx:
                    continue
                inval = ctx["invalidacion"]
                outs = {rr: simulate(bars, i, up, inval, rr, hz) for rr in rrs}
                if None in outs.values():
                    continue
                recs.append((coin.upper(), tf, "E" if bars[i]["t"] < cut else "V", ctx["puntaje"], outs))
            print(f"{coin} {tf}: {sum(1 for r in recs if r[0] == coin.upper() and r[1] == tf)} señales analizadas")
    BACKTEST = False

    def agg(sel, rr):
        r = [x[4][rr] for x in sel]
        return len(r), (sum(1 for v in r if v > 0) * 100 // len(r)) if r else 0, sum(r)

    combos = []
    for tf in tfs:
        for rr in rrs:
            for m in mins:
                tr = [x for x in recs if x[1] == tf and x[2] == "E" and x[3] >= m]
                va = [x for x in recs if x[1] == tf and x[2] == "V" and x[3] >= m]
                if len(tr) < 30:
                    continue
                combos.append((tf, rr, m, agg(tr, rr), agg(va, rr)))
    combos.sort(key=lambda c: -(c[3][2] / c[3][0]))
    lines = ["Mejores combinaciones (elegidas con 2/3 de la historia → validadas con el último tercio).",
             "✅ = gana en entreno Y en validación:"]
    for tf, rr, m, (n1, w1, r1), (n2, w2, r2) in combos[:6]:
        ok = "✅" if r1 > 0 and r2 > 0 and n2 >= 10 else "❌"
        lines.append(f"{ok} {tf} · 1:{rr:g} · puntaje ≥{m}: entreno {n1} · {w1} % · {r1:+.1f}R → validación {n2} · {w2} % · {r2:+.1f}R")
    # por activo
    lines.append("")
    lines.append("Por activo (mejor combinación en entreno → validación):")
    for coin in sorted({x[0] for x in recs}):
        best = None
        for tf in tfs:
            for rr in rrs:
                for m in mins:
                    tr = [x for x in recs if x[0] == coin and x[1] == tf and x[2] == "E" and x[3] >= m]
                    if len(tr) < 8:
                        continue
                    a = agg(tr, rr)
                    if best is None or a[2] / a[0] > best[3][2] / best[3][0]:
                        va = [x for x in recs if x[0] == coin and x[1] == tf and x[2] == "V" and x[3] >= m]
                        best = (tf, rr, m, a, agg(va, rr))
        if best:
            tf, rr, m, (n1, w1, r1), (n2, w2, r2) = best
            ok = "✅" if r1 > 0 and r2 > 0 and n2 >= 4 else "❌"
            lines.append(f"{ok} {coin}: {tf} · 1:{rr:g} · ≥{m} | {n1} · {r1:+.1f}R → {n2} · {r2:+.1f}R")
    report = "\n".join(lines)
    print(report)
    print("\nDetalle de todas las combinaciones:")
    for tf, rr, m, a, b in combos:
        print(f"  {tf} 1:{rr:g} ≥{m}: entreno {a} validación {b}")
    send(f"{NAME} · Prueba comparativa", report + (f"\n{NAME}, cambio y fuera." if MIL else ""), True, 3)


# ---------------------------------------------------------------- prueba de señales de entrada
def series_signals(bars):
    """Calcula en toda la serie las distintas señales de entrada. Devuelve {tipo: [(i, up)]}."""
    import bisect  # noqa: F401
    n = len(bars)
    c = [x["c"] for x in bars]
    h = [x["h"] for x in bars]
    l = [x["l"] for x in bars]
    hu = hma(c, 55)
    hdir = [None if i < 2 or hu[i] is None or hu[i - 2] is None else hu[i] > hu[i - 2] for i in range(n)]
    basis, dev, rm = sma(c, 20), stdev(c, 20), sma(true_range(bars), 20)
    hh = [None if i < 19 else max(h[i - 19:i + 1]) for i in range(n)]
    ll = [None if i < 19 else min(l[i - 19:i + 1]) for i in range(n)]
    val = linreg([None if hh[i] is None or basis[i] is None else c[i] - ((hh[i] + ll[i]) / 2 + basis[i]) / 2 for i in range(n)], 20)
    on = [basis[i] is not None and rm[i] is not None and basis[i] - 2 * dev[i] > basis[i] - 1.5 * rm[i]
          and basis[i] + 2 * dev[i] < basis[i] + 1.5 * rm[i] for i in range(n)]
    _, ps = pulse(bars + [dict(bars[-1])], float(CFG.get("umbral_pulso", 30)))
    sweep = [None] * n
    for i in range(31, n):
        pmin, pmax = min(l[i - 30:i]), max(h[i - 30:i])
        if l[i] < pmin and c[i] > pmin:
            sweep[i] = True
        elif h[i] > pmax and c[i] < pmax:
            sweep[i] = False
    sig = {"pulso": [(i, up) for i, up in ps if i < n],
           "hull": [(i, hdir[i]) for i in range(3, n) if hdir[i] is not None and hdir[i - 1] is not None and hdir[i] != hdir[i - 1]],
           "squeeze": [(i, val[i] > 0) for i in range(21, n) if on[i - 1] and not on[i] and val[i] is not None and val[i] != 0],
           "barrido": [(i, sweep[i]) for i in range(n) if sweep[i] is not None]}
    sig["pulso+barrido"] = [(i, up) for i, up in sig["pulso"] if any(sweep[j] == up for j in range(max(0, i - 4), i + 1))]
    sig["hull+squeeze"] = [(i, up) for i, up in sig["hull"]
                           if val[i] is not None and val[i - 1] is not None and (val[i] > 0) == up and (val[i] > val[i - 1]) == up]
    return sig


def stop_level(bars, i, up, atr):
    w = bars[max(0, i - 9):i + 1]
    a = atr[i] or 0
    if up:
        return min(min(x["l"] for x in w), bars[i]["c"] - 0.5 * a)
    return max(max(x["h"] for x in w), bars[i]["c"] + 0.5 * a)


def htf_dirs(rows):
    """Dirección del Hull en la temporalidad mayor, con el tiempo de cierre de cada vela."""
    import bisect
    b = to_bars(rows)
    c = [x["c"] for x in b]
    hu = hma(c, 55)
    closes = [r[6] for r in rows]
    dirs = [None if i < 2 or hu[i] is None or hu[i - 2] is None else hu[i] > hu[i - 2] for i in range(len(b))]

    def at(t):
        k = bisect.bisect_right(closes, t) - 1
        return dirs[k] if k >= 0 else None
    return at


def probar_senales():
    plan = CFG.get("senales", {})
    tfs = plan.get("temporalidades", {"1h": 365, "4h": 1095})
    rrs = plan.get("objetivos", [1, 1.5, 2])
    horizons = plan.get("velas", {"1h": 48, "4h": 30})
    higher = {"15m": "1h", "1h": "4h", "4h": "1d", "1d": "1w"}
    recs = []  # (tipo, tf, filtro_ok, E/V, {rr: R}, activo)
    for tf, days in tfs.items():
        for coin in assets():
            sym = symbol_of(coin)
            try:
                rows = history(sym, tf, days)
            except Exception as e:
                print(f"{coin} {tf}: sin historia ({e})")
                continue
            if len(rows) < 500:
                print(f"{coin} {tf}: historia insuficiente ({len(rows)} velas)")
                continue
            try:
                hd = htf_dirs(history(sym, higher[tf], days + 200))
            except Exception:
                hd = lambda t: None
            bars = to_bars(rows)
            atr = ema(true_range(bars), 14, 1 / 14)
            n = len(bars)
            hz = int(horizons.get(tf, 48))
            t0, t1 = bars[100]["t"], bars[n - hz - 1]["t"]
            cut = t0 + (t1 - t0) * 2 / 3
            sigs = series_signals(bars)
            cnt = 0
            for tipo, lst in sigs.items():
                for i, up in lst:
                    if i < 100 or i > n - hz - 1:
                        continue
                    inval = stop_level(bars, i, up, atr)
                    outs = {rr: simulate(bars, i, up, inval, rr, hz) for rr in rrs}
                    if None in outs.values():
                        continue
                    d = hd(rows[i][6])
                    recs.append((tipo, tf, d is not None and d == up, "E" if bars[i]["t"] < cut else "V", outs, coin.upper()))
                    cnt += 1
            print(f"{coin} {tf}: {cnt} señales")

    def agg(sel, rr):
        r = [x[4][rr] for x in sel]
        if not r:
            return 0, 0, 0.0, 0.0
        m = sum(r) / len(r)
        sd = (sum((v - m) ** 2 for v in r) / max(1, len(r) - 1)) ** 0.5
        t = m / (sd / len(r) ** 0.5) if sd > 0 else 0.0
        return len(r), sum(1 for v in r if v > 0) * 100 // len(r), sum(r), t

    combos = []
    tipos = sorted({x[0] for x in recs})
    for tipo in tipos:
        for tf in tfs:
            for filt in (False, True):
                base = [x for x in recs if x[0] == tipo and x[1] == tf and (x[2] or not filt)]
                for rr in rrs:
                    tr = agg([x for x in base if x[3] == "E"], rr)
                    va = agg([x for x in base if x[3] == "V"], rr)
                    if tr[0] >= 50:
                        combos.append((tipo, tf, filt, rr, tr, va))
    combos.sort(key=lambda c: -(c[4][2] / c[4][0]))
    out = ["Señales de entrada · elegidas con 2/3 de la historia → validadas con el último tercio.",
           "✅ = gana en las dos partes con 30+ operaciones en validación. t ≥ 2 = poco probable que sea suerte.", ""]
    for tipo, tf, filt, rr, (n1, w1, r1, t1_), (n2, w2, r2, t2_) in combos[:8]:
        ok = "✅" if r1 > 0 and r2 > 0 and n2 >= 30 else "❌"
        f = " + Hull mayor" if filt else ""
        out.append(f"{ok} {tipo}{f} · {tf} · 1:{rr:g}: entreno {n1} · {w1} % · {r1:+.1f}R (t {t1_:.1f}) → valid. {n2} · {w2} % · {r2:+.1f}R (t {t2_:.1f})")
    out.append("")
    out.append("Mejor variante de cada señal (validación):")
    for tipo in tipos:
        cs = [c for c in combos if c[0] == tipo]
        if cs:
            tipo_, tf, filt, rr, a, b = cs[0]
            out.append(f"  {tipo}{' + Hull mayor' if filt else ''} {tf} 1:{rr:g}: {b[0]} op · {b[2]:+.1f}R ({b[2] / b[0] if b[0] else 0:+.2f}R por op)")
    report = "\n".join(out)
    print(report)
    print("\nTodas las combinaciones:")
    for c in combos:
        print("  ", c[0], c[1], "filtro" if c[2] else "-", c[3], "E", c[4], "V", c[5])
    send(f"{NAME} · Prueba de señales", report + (f"\n{NAME}, cambio y fuera." if MIL else ""), True, 3)



# ---------------------------------------------------------------- ronda de mejoras (21/12)
def sim_salida(bars, i, up, inval, hz, salida, hdir, rr=2.0):
    """Simula un trade con distintas salidas. Devuelve (R neto, vela de salida) o None."""
    n = len(bars)
    entry = bars[i]["c"]
    risk = abs(entry - inval)
    if risk <= 0 or risk / entry > 0.15:
        return None
    fee_r = 2 * float(CFG.get("comision_pct", 0.05)) / 100 * entry / risk
    sgn = 1 if up else -1
    target, one = entry + sgn * rr * risk, entry + sgn * risk
    if salida == "hull":
        hz = hz * 2
    half, stop = False, inval
    last_k = min(n - 1, i + hz)
    for k in range(i + 1, last_k + 1):
        f = bars[k]
        hit = (f["l"] <= stop) if up else (f["h"] >= stop)
        if salida == "parcial":
            if hit:
                return (0.5 if half else -1.0) - fee_r, k
            if not half and ((f["h"] >= one) if up else (f["l"] <= one)):
                half, stop = True, entry
            if half and ((f["h"] >= target) if up else (f["l"] <= target)):
                return 0.5 + 0.5 * rr - fee_r, k
        elif salida == "hull":
            if hit:
                return -1.0 - fee_r, k
            if hdir[k] is not None and hdir[k] != up:
                return sgn * (f["c"] - entry) / risk - fee_r, k
        else:
            if hit:
                return -1.0 - fee_r, k
            if (f["h"] >= target) if up else (f["l"] <= target):
                return rr - fee_r, k
    x = sgn * (bars[last_k]["c"] - entry) / risk
    if salida == "parcial":
        res = 0.5 + 0.5 * max(0.0, min(rr, x)) if half else max(-1.0, min(rr, x))
    elif salida == "hull":
        res = x
    else:
        res = max(-1.0, min(rr, x))
    return res - fee_r, last_k


def probar_mejoras():
    """Prueba las mejoras propuestas sobre la señal actual de Fenix (Hull 4h + Hull diario a favor)."""
    plan = CFG.get("mejoras", {})
    tf = plan.get("temporalidad", "4h")
    days = int(plan.get("dias", 1095))
    hz = int(CFG.get("prueba_en_vivo", {}).get("velas_max", 30))
    stop_max = float(plan.get("stop_max_pct", 6)) / 100
    pausa = int(plan.get("pausa_velas", 6))
    rango_n = int(plan.get("rango_velas", 120))
    zona = plan.get("rango_medio", [0.3, 0.7])
    higher = {"15m": "1h", "1h": "4h", "4h": "1d", "1d": "1w"}[tf]
    variantes = [
        ("Fenix actual", "fija", False, False, False),
        ("1. Parcial en 1R + stop a entrada", "parcial", False, False, False),
        ("1b. Salida cuando gira el Hull", "hull", False, False, False),
        ("2. Stop máximo 6 %", "fija", True, False, False),
        ("3. Pausa tras un stop", "fija", False, True, False),
        ("4. Filtro de rango", "fija", False, False, True),
        ("1 + 2", "parcial", True, False, False),
        ("1 + 2 + 3", "parcial", True, True, False),
        ("Todas (1 + 2 + 3 + 4)", "parcial", True, True, True),
        ("Todas con salida Hull", "hull", True, True, True),
    ]
    recs = {v[0]: [] for v in variantes}  # (E/V, R, activo)
    for coin in assets():
        sym = symbol_of(coin)
        try:
            rows = history(sym, tf, days)
        except Exception as e:
            print(f"{coin}: sin historia ({e})")
            continue
        if len(rows) < 500:
            print(f"{coin}: historia insuficiente ({len(rows)} velas)")
            continue
        try:
            hd = htf_dirs(history(sym, higher, days + 200))
        except Exception:
            print(f"{coin}: sin temporalidad mayor")
            continue
        bars = to_bars(rows)
        n = len(bars)
        c = [x["c"] for x in bars]
        hu = hma(c, 55)
        hdir = [None if j < 2 or hu[j] is None or hu[j - 2] is None else hu[j] > hu[j - 2] for j in range(n)]
        atr = ema(true_range(bars), 14, 1 / 14)
        t0, t1 = bars[100]["t"], bars[n - hz - 1]["t"]
        cut = t0 + (t1 - t0) * 2 / 3
        sigs = [(j, hdir[j]) for j in range(100, n - hz - 1)
                if hdir[j] is not None and hdir[j - 1] is not None and hdir[j] != hdir[j - 1] and hd(rows[j][6]) == hdir[j]]
        for nombre, salida, smax, pau, rng in variantes:
            bloqueo = -1
            for j, up in sigs:
                if pau and j <= bloqueo:
                    continue
                inval = stop_level(bars, j, up, atr)
                if smax and abs(c[j] - inval) / c[j] > stop_max:
                    continue
                if rng:
                    w = bars[max(0, j - rango_n):j + 1]
                    hi, lo = max(x["h"] for x in w), min(x["l"] for x in w)
                    pos = (c[j] - lo) / (hi - lo) if hi > lo else 0.5
                    if zona[0] < pos < zona[1]:
                        continue
                out = sim_salida(bars, j, up, inval, hz, salida, hdir)
                if out is None:
                    continue
                r, k = out
                if r < 0:
                    bloqueo = k + pausa
                recs[nombre].append(("E" if bars[j]["t"] < cut else "V", r, coin.upper()))
        print(f"{coin}: {len(sigs)} señales Hull 4h con el diario a favor")

    def agg(lst):
        r = [x[1] for x in lst]
        if not r:
            return 0, 0, 0.0, 0.0, 0.0
        m = sum(r) / len(r)
        sd = (sum((v - m) ** 2 for v in r) / max(1, len(r) - 1)) ** 0.5
        t = m / (sd / len(r) ** 0.5) if sd > 0 else 0.0
        return len(r), round(100 * sum(1 for v in r if v > 0) / len(r)), sum(r), m, t

    base_e = agg([x for x in recs["Fenix actual"] if x[0] == "E"])
    base_v = agg([x for x in recs["Fenix actual"] if x[0] == "V"])
    out = [f"Ronda de mejoras · Hull {tf} + diario · {days} días · entreno 2/3 → validación 1/3.",
           "Formato: operaciones · % aciertos · R total (R por operación).",
           "✅ = mejora a Fenix actual en las dos partes y gana en validación.", ""]
    for nombre, *_ in variantes:
        e = agg([x for x in recs[nombre] if x[0] == "E"])
        v = agg([x for x in recs[nombre] if x[0] == "V"])
        if nombre == "Fenix actual":
            ok = "📍"
        else:
            ok = "✅" if e[3] > base_e[3] and v[3] > base_v[3] and v[2] > 0 and v[0] >= 30 else "❌"
        out.append(f"{ok} {nombre}: E {e[0]} · {e[1]} % · {e[2]:+.1f}R ({e[3]:+.2f}) → V {v[0]} · {v[1]} % · {v[2]:+.1f}R ({v[3]:+.2f}, t {v[4]:.1f})")
    mejores = sorted(variantes[1:], key=lambda vv: -agg([x for x in recs[vv[0]] if x[0] == "V"])[3])[0][0]
    out.append("")
    out.append(f"Por activo en validación ({mejores}):")
    por = {}
    for x in recs[mejores]:
        if x[0] == "V":
            por.setdefault(x[2], []).append(x[1])
    out.append("  " + " · ".join(f"{a} {sum(r):+.1f}R/{len(r)}" for a, r in sorted(por.items(), key=lambda kv: -sum(kv[1]))))
    report = "\n".join(out)
    print(report)
    send(f"{NAME} · Ronda de mejoras", report + (f"\n{NAME}, cambio y fuera." if MIL else ""), True, 3)


# ---------------------------------------------------------------- principal
def main():
    if not TOPIC:
        sys.exit("Falta el secreto NTFY_TOPIC en GitHub (Settings > Secrets and variables > Actions).")
    if len(sys.argv) > 1 and sys.argv[1] == "prueba":
        ia = "IA: sin clave (las señales llegarán con análisis por reglas)."
        if API_KEY:
            try:
                r = claude(f"Eres {NAME}. {TONE_TXT}", {"prueba": "Preséntate en una frase y confirma que estás en línea."}, 100)
                ia = "IA: conectada. " + (r or "")
            except Exception as e:
                ia = f"IA: error al conectar con Claude ({e})."
        ok, bad = [], []
        for c in assets():
            try:
                klines(symbol_of(c), CFG["temporalidades"][0])
                ok.append(c.upper())
            except Exception as e:
                bad.append(c.upper())
                print(f"{c}: {e}")
        datos = f"Datos OK: {len(ok)} de {len(ok) + len(bad)}." + (f" Sin datos: {', '.join(bad)}." if bad else "")
        intro = (f"{NAME} reportándose. Puesto de vigilancia activo." if MIL else f"Hola, soy {NAME}. Ya estoy vigilando tus activos.") + "\n" + datos
        send(f"{NAME} · Prueba alarmas 24/7", intro + "\n" + ia, True)
        print("Prueba enviada.", ia)
        return
    state = load_state()
    if len(sys.argv) > 1 and sys.argv[1] == "senales":
        probar_senales()
        return
    if len(sys.argv) > 1 and sys.argv[1] == "mejoras":
        probar_mejoras()
        return
    if len(sys.argv) > 1 and sys.argv[1] == "comparar":
        comparar()
        return
    if len(sys.argv) > 1 and sys.argv[1] == "backtest":
        backtest(int(CFG.get("backtest_dias", 30)))
        return
    if len(sys.argv) > 1 and sys.argv[1] == "saludo":
        parte_diario(state, forced=True)
        return
    seen = set(state["keys"])
    umbral = float(CFG.get("umbral_pulso", 30))
    now = time.time() * 1000
    sent = 0
    for tf in CFG["temporalidades"]:
        for coin in assets():
            sym = symbol_of(coin)
            try:
                k = klines(sym, tf)
            except Exception as e:
                print(f"{sym} {tf}: sin datos ({e})")
                continue
            bars = to_bars(k)
            if bars and k[-1][6] < now:  # si la última vela ya cerró, añade una ficticia para tratarlas igual
                bars.append(dict(bars[-1]))
            osc, ps = pulse(bars, umbral)
            last_closed = len(bars) - 2
            hull_mode = CFG.get("senal_entrada", "pulso") == "hull_mayor"
            if hull_mode:
                ps = live_hull_signals(sym, tf, bars)
            for i, up in ps:
                if i < last_closed - 2:  # solo las últimas 3 velas cerradas
                    continue
                if bars[i]["t"] + TF_MS.get(tf, 0) < now - 4 * TF_MS.get(tf, 0):  # mercado cerrado: señal vieja
                    continue
                key = f"{'H' if hull_mode else 'P'}|{sym}|{tf}|{bars[i]['t']}"
                if key in seen:
                    continue
                try:
                    ctx = handle_signal(coin, sym, tf, bars, i, up, osc[i] if osc[i] is not None else 0.0, hull_mode, state)
                except Exception as e:
                    print(f"{key}: error al analizar/enviar ({e})")
                    continue
                seen.add(key)
                state["keys"].append(key)
                state["log"].append({"dia": (datetime.fromtimestamp(bars[i]["t"] / 1000, timezone.utc) + timedelta(hours=OFFSET)).strftime("%Y-%m-%d"),
                                     "moneda": coin.upper(), "tf": tf, "senal": ctx["senal"], "calidad": ctx["calidad"],
                                     "puntaje": ctx["puntaje"], "precio": ctx["precio_cierre"]})
                sent += 1
                print("Alarma:", key, ctx["senal"], ctx["calidad"], ctx["puntaje"])
    try:
        track_trades(state)
    except Exception as e:
        print("Seguimiento falló:", e)
    try:
        parte_diario(state)
    except Exception as e:
        print("Parte diario falló:", e)
    save_state(state)
    print(f"Revisión terminada: {sent} alarma(s) enviada(s)")


if __name__ == "__main__":
    main()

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


def yahoo_klines(ticker, tf):
    interval, rng = Y_PARAMS[tf]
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
            return rows[-200:]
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
    "Línea 4: 'Invalida si:' el nivel de precio de invalidación. "
    "Línea 5: la firma. "
    "Usa solo los datos del JSON, no inventes niveles ni noticias, y no prometas resultados."
)

SYSTEM_PARTE = (
    f"Eres {NAME}, el asistente de trading personal del usuario. {TONE_TXT} "
    "Recibes en JSON el estado del mercado de sus monedas (últimas 24 h y tendencia diaria del Hull) y las señales del día anterior. "
    "Escribe en español el parte diario de la mañana para una notificación del celular: máximo 10 líneas, texto plano, sin markdown ni emojis. "
    "Incluye: situación general (BTC y ETH), mayores movimientos, cuántas monedas están en tendencia diaria alcista, "
    "las señales importantes de ayer (ALTA y MEDIA) con moneda, dirección y puntaje, y cuántas fueron débiles. "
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
    f = ", ".join(ctx["a_favor"][:3]) or "nada destacado"
    c = ", ".join(ctx["en_contra"][:3]) or "nada relevante"
    inv = fmt(ctx["invalidacion"])
    if MIL:
        head = {"ALTA": "Señal confirmada. Alta confluencia.", "MEDIA": "Señal en observación. Confluencia parcial.",
                "DÉBIL": "Señal débil, no confirmada. Proceder con cautela."}[ctx["calidad"]]
        return f"{head}\nA favor: {f}.\nEn contra: {c}.\nLínea de invalidación: {inv}.\n{NAME}, cambio y fuera."
    return f"A favor: {f}.\nEn contra: {c}.\nInvalida si: {inv}.\n— {NAME}"


# ---------------------------------------------------------------- envío
def fmt(p):
    d = 2 if p >= 1000 else 3 if p >= 10 else 4 if p >= 1 else 5 if p >= 0.01 else 8
    return f"{p:,.{d}f}".replace(",", "X").replace(".", ",").replace("X", ".")


def send(title, msg, buy, priority=4):
    body = json.dumps({"topic": TOPIC, "title": title, "message": msg, "priority": priority,
                       "tags": ["green_circle" if buy else "red_circle"]}).encode()
    req = urllib.request.Request("https://ntfy.sh/", data=body, headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=20).read()


def handle_signal(coin, sym, tf, bars, i, up, osc_val):
    ctx = analyze(coin, sym, tf, bars, i, up, osc_val)
    weak = ctx["calidad"] == "DÉBIL"
    text = None
    if not weak:
        try:
            text = ask_claude(ctx)
        except Exception as e:
            print("Claude no respondió:", e)
    body = (text or rules_text(ctx)) + f"\nCierre: {fmt(ctx['precio_cierre'])} · Pulso: " + ("%.1f" % osc_val).replace(".", ",")
    ctx["texto"] = body
    title = f"{NAME} · " + ("▲ COMPRA " if up else "▼ VENTA ") + f"{coin.upper()} {tf} · {ctx['calidad']} {ctx['puntaje']}/100"
    prio = 2 if weak else 5 if ctx["calidad"] == "ALTA" else 4
    send(title, body, up, prio)
    return ctx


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
            "senales_debiles_ayer": len(senales) - len(imp)}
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
    lines.append(f"{NAME}, cambio y fuera." if MIL else f"— {NAME}")
    return "\n".join(lines)


def load_state():
    try:
        st = json.load(open(STATE_FILE, encoding="utf-8"))
    except Exception:
        st = {}
    if isinstance(st, list):  # formato anterior
        st = {"keys": st}
    for k in ("keys", "log", "saludos"):
        st.setdefault(k, [])
    return st


def save_state(st):
    lim = (local_now() - timedelta(days=8)).strftime("%Y-%m-%d")
    st["keys"] = st["keys"][-500:]
    st["log"] = [x for x in st["log"] if x["dia"] >= lim]
    st["saludos"] = st["saludos"][-30:]
    json.dump(st, open(STATE_FILE, "w", encoding="utf-8"), ensure_ascii=False)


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
            for i, up in ps:
                if i < last_closed - 2:  # solo las últimas 3 velas cerradas
                    continue
                if bars[i]["t"] + TF_MS.get(tf, 0) < now - 4 * TF_MS.get(tf, 0):  # mercado cerrado: señal vieja
                    continue
                key = f"P|{sym}|{tf}|{bars[i]['t']}"
                if key in seen:
                    continue
                try:
                    ctx = handle_signal(coin, sym, tf, bars, i, up, osc[i])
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
        parte_diario(state)
    except Exception as e:
        print("Parte diario falló:", e)
    save_state(state)
    print(f"Revisión terminada: {sent} alarma(s) enviada(s)")


if __name__ == "__main__":
    main()

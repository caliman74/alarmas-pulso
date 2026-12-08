"""Alarmas Pulso 24/7: avisa al celular por ntfy cada vez que el Pulso marca un triángulo."""
import json, math, os, sys, time, urllib.request

TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
CFG = json.load(open("config.json", encoding="utf-8"))
STATE_FILE = "state.json"
HOSTS = ["https://data-api.binance.vision", "https://api.binance.com"]


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "alarmas-hull"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def klines(sym, tf):
    err = None
    for h in HOSTS:
        try:
            return get(f"{h}/api/v3/klines?symbol={sym}&interval={tf}&limit=200")
        except Exception as e:  # prueba el siguiente servidor
            err = e
    raise err


def sma(a, n):
    o = [None] * len(a)
    for i in range(n - 1, len(a)):
        w = a[i - n + 1:i + 1]
        if None not in w:
            o[i] = sum(w) / n
    return o


def ema(a, n):
    o, k, p, seed = [None] * len(a), 2 / (n + 1), None, []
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
    """Pulso = promedio de RSI, MFI, Estocástico y CCI en escala -100..100. Devuelve osc y triángulos."""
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


def fmt(p):
    d = 2 if p >= 1000 else 3 if p >= 10 else 4 if p >= 1 else 5 if p >= 0.01 else 8
    return f"{p:,.{d}f}".replace(",", "X").replace(".", ",").replace("X", ".")


def send(title, msg, buy):
    body = json.dumps({"topic": TOPIC, "title": title, "message": msg,
                       "tags": ["green_circle" if buy else "red_circle"], "priority": 4}).encode()
    req = urllib.request.Request("https://ntfy.sh/", data=body, headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=20).read()


def main():
    if not TOPIC:
        sys.exit("Falta el secreto NTFY_TOPIC en GitHub (Settings > Secrets and variables > Actions).")
    if len(sys.argv) > 1 and sys.argv[1] == "prueba":
        send("Prueba alarmas 24/7", "Si ves esto, GitHub ya puede enviarte las alarmas del Pulso.", True)
        print("Prueba enviada")
        return
    try:
        state = json.load(open(STATE_FILE, encoding="utf-8"))
    except Exception:
        state = []
    seen = set(state)
    umbral = float(CFG.get("umbral_pulso", 30))
    now = time.time() * 1000
    sent = 0
    for tf in CFG["temporalidades"]:
        for coin in CFG["monedas"]:
            sym = coin.upper() + "USDT"
            try:
                k = klines(sym, tf)
            except Exception as e:
                print(f"{sym} {tf}: sin datos ({e})")
                continue
            bars = [{"t": x[0], "h": float(x[2]), "l": float(x[3]), "c": float(x[4]), "v": float(x[5])} for x in k]
            if bars and k[-1][6] < now:  # si la última vela ya cerró, añade una ficticia para tratarlas igual
                bars.append(dict(bars[-1]))
            osc, ps = pulse(bars, umbral)
            last_closed = len(bars) - 2
            for i, up in ps:
                if i < last_closed - 2:  # solo las últimas 3 velas cerradas
                    continue
                key = f"P|{sym}|{tf}|{bars[i]['t']}"
                if key in seen:
                    continue
                send(("▲ COMPRA " if up else "▼ VENTA ") + f"{coin.upper()} {tf}",
                     f"Pulso marcó triángulo {'alcista (giro desde zona baja)' if up else 'bajista (giro desde zona alta)'} en {sym}. "
                     "Pulso: " + ("%.1f" % osc[i]).replace(".", ",") + f" · Cierre: {fmt(bars[i]['c'])}", up)
                seen.add(key)
                state.append(key)
                sent += 1
                print("Alarma:", key, "COMPRA" if up else "VENTA")
    json.dump(state[-500:], open(STATE_FILE, "w", encoding="utf-8"))
    print(f"Revisión terminada: {sent} alarma(s) enviada(s)")


if __name__ == "__main__":
    main()

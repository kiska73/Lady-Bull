"""Lady Bull -> Render -> Hyperliquid. Sicurezza prima di tutto.

Regole di Gianluca (2026-12-27):
- la leva dentro Hyperliquid NON si modifica mai (qui non esiste nessuna chiamata leva)
- entrata stop a mercato per tutte (Gianluca 2026-12-28), uscita TP limit, SL trigger a mercato
- size massima 100 USDC di NOZIONALE (da confermare: nozionale o margine?)
- se saldo/posizione risultano diversi per modifiche manuali sue: non e' un errore,
  si continua a gestire lo SL / si cancella se non piu' idoneo

Default sicuri: TESTNET, ordini reali DISATTIVATI (LIVE_ENABLED=0).
La chiave privata agent vive SOLO nella variabile ambiente su Render. Mai in chat.
"""
import json, math, os, secrets, threading, time, urllib.error
from decimal import Decimal, ROUND_DOWN
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen

NETWORK = os.environ.get("HL_NETWORK", "testnet").lower()          # testnet | mainnet
LIVE_ENABLED = os.environ.get("LIVE_ENABLED", "0") == "1"           # solo mainnet
MAX_NOTIONAL = float(os.environ.get("MAX_NOTIONAL_USDC", "100"))    # tetto duro
MASTER = os.environ.get("HL_MASTER_ADDRESS", "")                    # indirizzo pubblico
AGENT_KEY = os.environ.get("HL_AGENT_PRIVATE_KEY", "")              # SOLO env Render
PING_TOKEN = os.environ.get("PING_TOKEN", "")                       # token per Lady Bull
BASE = "https://api.hyperliquid.xyz" if NETWORK == "mainnet" else "https://api.hyperliquid-testnet.xyz"

_INFO_LOCK = threading.Lock()
_INFO_CACHE = {}
_INFO_LAST = 0.0

def info(payload):
    """Una chiamata alla volta, minimo 1,2s tra chiamate, cache meta 1h e
    stato 5s, backoff su 429. Evita raffiche che fanno scattare il limite."""
    global _INFO_LAST
    key = json.dumps(payload, sort_keys=True)
    ttl = 3600 if payload.get("type") == "meta" else 5
    with _INFO_LOCK:
        hit = _INFO_CACHE.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        for attempt in range(5):
            wait = 1.2 - (time.time() - _INFO_LAST)
            if wait > 0:
                time.sleep(wait)
            req = Request(BASE + "/info", data=json.dumps(payload).encode(),
                          headers={"Content-Type": "application/json"})
            try:
                with urlopen(req, timeout=20) as r:
                    data = json.loads(r.read())
                _INFO_LAST = time.time()
                _INFO_CACHE[key] = (_INFO_LAST, data)
                return data
            except urllib.error.HTTPError as e:
                _INFO_LAST = time.time()
                if e.code != 429 or attempt == 4:
                    raise
                time.sleep(5 * (attempt + 1))

def meta_coin(coin):
    for c in info({"type": "meta"})["universe"]:
        if c["name"] == coin and not c.get("isDelisted"):
            return c
    raise ValueError(f"coin {coin} non trovato o delisted su {NETWORK}")

def round_px(px, sz_decimals):
    """Hyperliquid perps: max 5 cifre significative, max 6-szDecimals decimali."""
    px = float(px)
    if px <= 0:
        raise ValueError("prezzo <= 0")
    dec = max(0, 6 - sz_decimals)
    sig = 5 - 1 - int(math.floor(math.log10(px)))
    d = min(dec, max(0, sig))
    return float(f"{px:.{d}f}")

def plan(coin, side, trigger_px):
    """Calcola quantita' e prezzi con decimali giusti. Nessun ordine."""
    if side not in ("long", "short"):
        raise ValueError("side deve essere long o short")
    m = meta_coin(coin)
    szd = int(m["szDecimals"])
    trig = round_px(float(trigger_px), szd)
    # stop a mercato: prezzo di protezione 10% oltre trigger, qty sul trigger
    limit = round_px(trig * (1.10 if side == "long" else 0.90), szd)
    qty = (Decimal(str(MAX_NOTIONAL)) / Decimal(str(trig))).quantize(
        Decimal(1).scaleb(-szd), rounding=ROUND_DOWN)
    if qty <= 0 or float(qty) * limit < 10:
        raise ValueError("nozionale sotto il minimo Hyperliquid (10 USDC)")
    return {"coin": coin, "side": side, "trigger_px": trig, "limit_px": limit,
            "qty": float(qty), "sz_decimals": szd,
            "notional_usdc": round(float(qty) * trig, 2), "network": NETWORK}

def exchange():
    if not MASTER or not AGENT_KEY:
        raise ValueError("mancano HL_MASTER_ADDRESS / HL_AGENT_PRIVATE_KEY su Render")
    import eth_account
    from hyperliquid.exchange import Exchange
    from hyperliquid.utils import constants
    wallet = eth_account.Account.from_key(AGENT_KEY)
    url = constants.MAINNET_API_URL if NETWORK == "mainnet" else constants.TESTNET_API_URL
    return Exchange(wallet, url, account_address=MASTER)

def guard_live(body):
    if NETWORK == "mainnet":
        if not LIVE_ENABLED:
            raise PermissionError("mainnet ma LIVE_ENABLED=0: nessun ordine reale")
        if body.get("confirm") != "LIVE 100":
            raise PermissionError('serve confirm="LIVE 100"')
    elif body.get("confirm") != "TESTNET":
        raise PermissionError('serve confirm="TESTNET"')

def status():
    if not MASTER:
        raise ValueError("manca HL_MASTER_ADDRESS")
    st = info({"type": "clearinghouseState", "user": MASTER})
    spot = info({"type": "spotClearinghouseState", "user": MASTER}) or {}
    usdc = next((b for b in spot.get("balances", []) if b.get("coin") == "USDC"), {})
    orders = info({"type": "openOrders", "user": MASTER})
    return {"network": NETWORK, "live_enabled": LIVE_ENABLED,
            "account_value": usdc.get("total", st.get("marginSummary", {}).get("accountValue")),
            "withdrawable": usdc.get("total", st.get("withdrawable")),
            "usdc_hold": usdc.get("hold"),
            "positions": [p["position"] for p in st.get("assetPositions", [])
                          if float(p["position"].get("szi", 0)) != 0],
            "open_orders": orders}

def place_entry(body):
    guard_live(body)
    p = plan(body["coin"], body["side"], body["trigger_px"])
    st = status()
    if any(x["coin"] == p["coin"] for x in st["positions"]):
        raise ValueError("posizione gia' aperta su questa coin: niente doppia entrata")
    if any(o["coin"] == p["coin"] for o in st["open_orders"]):
        raise ValueError("ordine gia' aperto su questa coin: niente doppia entrata")
    from hyperliquid.utils.types import Cloid
    cloid = Cloid.from_str("0x" + secrets.token_hex(16))
    # Entrata stop a mercato: trigger sul mark, esecuzione a mercato. tpsl='sl' e' il tipo
    # trigger di Hyperliquid anche per un breakout long (da provare in testnet).
    res = exchange().order(
        p["coin"], p["side"] == "long", p["qty"], p["limit_px"],
        {"trigger": {"triggerPx": p["trigger_px"], "isMarket": True, "tpsl": "sl"}},
        reduce_only=False, cloid=cloid)
    return {"plan": p, "cloid": str(cloid), "result": res}

def place_protect(body):
    """Dopo il fill: TP limit reduce-only + SL trigger mercato reduce-only.
    ATTENZIONE: non sono OCO garantiti tra loro: quando uno fill-a, Lady Bull
    deve cancellare subito l'altro (endpoint /cancel)."""
    guard_live(body)
    coin, side = body["coin"], body["side"]
    m = meta_coin(coin); szd = int(m["szDecimals"])
    pos = [x for x in status()["positions"] if x["coin"] == coin]
    if not pos:
        raise ValueError("nessuna posizione aperta: niente TP/SL da mettere")
    qty = abs(float(pos[0]["szi"]))
    close_buy = side == "short"
    tp = round_px(float(body["tp_px"]), szd)
    sl = round_px(float(body["sl_px"]), szd)
    ex = exchange()
    tp_res = ex.order(coin, close_buy, qty, tp, {"limit": {"tif": "Gtc"}}, reduce_only=True)
    # SL a mercato: prezzo limite di protezione 10% oltre il trigger
    sl_limit = round_px(sl * (1.10 if close_buy else 0.90), szd)
    sl_res = ex.order(coin, close_buy, qty, sl_limit,
                      {"trigger": {"triggerPx": sl, "isMarket": True, "tpsl": "sl"}},
                      reduce_only=True)
    return {"coin": coin, "qty": qty, "tp_px": tp, "sl_trigger_px": sl,
            "tp_result": tp_res, "sl_result": sl_res}

def cancel(body):
    guard_live(body)
    return exchange().cancel(body["coin"], int(body["oid"]))

ROUTES = {"/dry-run": lambda b: plan(b["coin"], b["side"], b["trigger_px"]),
          "/entry": place_entry, "/protect": place_protect, "/cancel": cancel}

class H(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers(); self.wfile.write(data)

    def _auth(self):
        return PING_TOKEN and secrets.compare_digest(
            self.headers.get("Authorization", ""), "Bearer " + PING_TOKEN)

    def do_GET(self):
        try:
            if self.path == "/health":
                self._send(200, {"ok": True, "network": NETWORK, "live_enabled": LIVE_ENABLED})
            elif self.path == "/status" and self._auth():
                self._send(200, status())
            else:
                self._send(404, {"error": "not found or unauthorized"})
        except Exception as e:
            self._send(400, {"error": str(e)})

    def do_POST(self):
        try:
            if self.path not in ROUTES or not self._auth():
                return self._send(404, {"error": "not found or unauthorized"})
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            self._send(200, ROUTES[self.path](body))
        except PermissionError as e:
            self._send(403, {"error": str(e)})
        except Exception as e:
            self._send(400, {"error": str(e)})

    def log_message(self, *a):  # niente log con dati sensibili
        pass

if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "10000"))), H).serve_forever()

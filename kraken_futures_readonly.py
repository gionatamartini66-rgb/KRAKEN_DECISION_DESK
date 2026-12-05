"""KDD-28: private Derivatives GET-only observations. No enrollment on import.

Protocol: https://docs.kraken.com/exchange/guides/futures/rest
Schema sources: Kraken Developers /api-reference/account-information/get-wallets,
get-open-positions, /multi-collateral/get-leverage-settings, get-pnl-currency-preferences,
 /account-history/get-account-log and /historical-data/get-your-fills.
"""
from __future__ import annotations
import base64
import datetime as dt
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import stat
from decimal import Decimal
import urllib.parse
import urllib.request
import urllib.error

HOST = "https://futures.kraken.com"
AUTH = Path.home() / ".config" / "kraken-decision-desk" / "futures_readonly.json"
UTC = dt.timezone.utc
SCHEMA = "kdd_futures_account_v001"
CORE = ("accounts", "openpositions", "openorders", "leveragepreferences", "pnlpreferences")
PATHS = {k: ("/derivatives/api/v3/" + k, "/api/v3/" + k) for k in (*CORE, "fills")}
PATHS["account-log"] = ("/api/history/v3/account-log", "/api/history/v3/account-log")
FIELDS = {"accounts": "accounts", "openpositions": "openPositions",
          "openorders": "openOrders", "leveragepreferences": "leveragePreferences",
          "pnlpreferences": "preferences", "fills": "fills", "account-log": "logs"}
SYMBOL = re.compile(r"[A-Z0-9_]{1,48}")
WALLET_NUM = ("balanceValue", "portfolioValue", "collateralValue", "initialMargin",
              "initialMarginWithOrders", "maintenanceMargin", "pnl", "unrealizedFunding",
              "totalUnrealized", "totalUnrealizedAsMargin", "marginEquity", "availableMargin")
def moment(s):
    if not isinstance(s, (str, dt.datetime)):
        raise ValueError("timestamp non valido")
    t = dt.datetime.fromisoformat(s.replace("Z", "+00:00")) if isinstance(s, str) else s
    if t.utcoffset() is None:
        raise ValueError("timestamp senza fuso")
    return t.astimezone(UTC)

def number(v, *, positive=False, nonnegative=False):
    if v is None or isinstance(v, bool):
        raise ValueError("numero non disponibile")
    n = Decimal(str(v))
    if not n.is_finite() or (positive and n <= 0) or (nonnegative and n < 0):
        raise ValueError("numero non valido")
    return n

def optional(v):
    return None if v is None else str(number(v))

def symbol(v):
    if not isinstance(v, str) or not SYMBOL.fullmatch(v):
        raise ValueError("simbolo non valido")
    return v

def json_safe(obj):
    if isinstance(obj, Decimal):
        return str(number(obj))
    if isinstance(obj, dict):
        return {k: json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [json_safe(v) for v in obj]
    if isinstance(obj, float):
        return str(number(obj))
    return obj

def read_credentials(path=AUTH):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "r", encoding="utf-8") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("permessi credenziali Futures")
        if info.st_size > 8192:
            raise ValueError("file credenziali non valido")
        creds = json.load(f)
    if not isinstance(creds, dict) or set(creds) != {"api_key", "api_secret"}:
        raise ValueError("formato credenziali Futures")
    return creds

def _params(endpoint, params):
    if endpoint not in PATHS:
        raise ValueError("endpoint Futures non autorizzato")
    params = {} if params is None else params
    if not isinstance(params, dict):
        raise ValueError("parametri non validi")
    allowed = {"since", "before", "from", "to", "sort"} if endpoint == "account-log" else (
        {"lastFillTime"} if endpoint == "fills" else set())
    if not set(params) <= allowed:
        raise ValueError("parametri non autorizzati")
    for k, v in params.items():
        if k == "sort":
            if v not in ("asc", "desc"): raise ValueError("ordinamento non valido")
        elif k == "lastFillTime":
            moment(v)
        elif type(v) is not int or v < 0:
            raise ValueError("limite non valido")
    return urllib.parse.urlencode(sorted(params.items()), quote_via=urllib.parse.quote)

def sign(endpoint, query, secret):
    path = PATHS[endpoint][1]
    raw = hashlib.sha256((query + path).encode()).digest()  # nonce optional, omitted
    return base64.b64encode(hmac.new(base64.b64decode(secret, validate=True), raw, hashlib.sha512).digest()).decode()

def query_only(endpoint, creds, *, params=None, opener=None):
    query = _params(endpoint, params)
    path = PATHS[endpoint][0]
    req = urllib.request.Request(HOST + path + ("?" + query if query else ""), method="GET")
    # Never forward private headers on redirects. Reject redirected responses.
    req.add_unredirected_header("APIKey", creds["api_key"])
    req.add_unredirected_header("Authent", sign(endpoint, query, creds["api_secret"]))
    with (opener or urllib.request.urlopen)(req, timeout=15) as response:
        if response.geturl() != req.full_url:
            raise ValueError("redirect Futures")
        return json.load(response, parse_float=Decimal)

def _validate_response(endpoint, raw, received):
    if not isinstance(raw, dict):
        raise ValueError("risposta non strutturata")
    if raw.get("result") != "success" and endpoint != "account-log":
        raise ValueError("risposta non riuscita")
    payload = raw.get(FIELDS[endpoint])
    if not isinstance(payload, dict if endpoint == "accounts" else list):
        raise ValueError("campo risposta assente")
    server = moment(raw["serverTime"]) if endpoint != "account-log" else (
        moment(raw["serverTime"]) if raw.get("serverTime") is not None else None)
    if server is not None and server > received + dt.timedelta(seconds=5):
        raise ValueError("orologio server futuro")
    return {"stato": "OSSERVATO", "fonte": HOST + PATHS[endpoint][0],
            "ricevuto_utc": received.isoformat(),
            "server_utc": server.isoformat() if server is not None else None,
            "dati": json_safe(payload)}

def capture(*, authorized=False, fetch=None, clock=None, history_params=None, authorization=None):
    """No private request, credential read or file write without separate opt-in.
    A supplied fetch is a synthetic dependency, not an authorization to contact Kraken.
    History is sampled only on explicit request; absence of pagination is not full coverage.
    """
    now = clock or (lambda: dt.datetime.now(UTC))
    result = {"schema": SCHEMA, "stato": "NON_ACQUISITO", "fonti": {}, "nessun_ordine": True}
    if authorized is not True or (authorization is not None and authorization() is not True):
        return result
    if fetch is None:
        try:
            creds = read_credentials()
        except FileNotFoundError:
            result["motivo"] = "CREDENZIALI_NON_CONFIGURATE"
            return result
        except (OSError, ValueError):
            result["motivo"] = "CREDENZIALI_NON_UTILIZZABILI"
            return result
        fetch = lambda endpoint, params: query_only(endpoint, creds, params=params)
    endpoints = CORE + (("fills", "account-log") if history_params is not None else ())
    result["iniziato_utc"] = moment(now()).isoformat()
    for endpoint in endpoints:
        params = history_params if endpoint == "account-log" else None
        try:
            if authorization is not None and authorization() is not True:
                raise PermissionError("Autorizzazione Futures scaduta")
            raw = fetch(endpoint, params)
            received = moment(now())
            if isinstance(raw, dict) and raw.get("error") == "accountInactive":
                result["fonti"][endpoint] = {"stato": "NON_ABILITATO",
                    "fonte": HOST + PATHS[endpoint][0], "ricevuto_utc": received.isoformat()}
                continue
            result["fonti"][endpoint] = _validate_response(endpoint, raw, received)
        except (OSError, ValueError, TypeError, KeyError, ArithmeticError, RuntimeError) as exc:
            result["fonti"][endpoint] = {"stato": "NON_DISPONIBILE",
                "fonte": HOST + PATHS[endpoint][0], "ricevuto_utc": moment(now()).isoformat(),
                "motivo": type(exc).__name__}
    result["acquisito_utc"] = moment(now()).isoformat()
    result["stato"] = "OSSERVATO" if all(result["fonti"][k]["stato"] == "OSSERVATO" for k in CORE) else (
        "NON_ABILITATO" if result["fonti"]["accounts"]["stato"] == "NON_ABILITATO" else
        "PARZIALE" if any(v["stato"] == "OSSERVATO" for v in result["fonti"].values()) else "NON_DISPONIBILE")
    return result

def at_read(source, now, *, ttl_s=900):
    """Reconstruct typed account from original endpoint observations; never turn a gap into zero."""
    now = moment(now)
    out = {"schema": SCHEMA, "stato": "NON_ACQUISITO", "wallet": [], "posizioni": [],
           "ordini": None, "storico": {}, "fonti": {}, "topologia_wallet": "NON_ATTESTATA",
           "nessun_ordine": True}
    if not isinstance(source, dict) or source.get("schema") != SCHEMA or source.get("nessun_ordine") is not True:
        return out
    observed = {}
    if not isinstance(source.get("fonti"), dict):
        out["stato"] = "NON_VERIFICATO"
        return out
    for endpoint, row in source["fonti"].items():
        if endpoint not in PATHS or not isinstance(row, dict):
            continue
        state = row.get("stato")
        try:
            received = moment(row["ricevuto_utc"])
            server = moment(row["server_utc"]) if row.get("server_utc") is not None else None
            if row["fonte"] != HOST + PATHS[endpoint][0] or received > now + dt.timedelta(seconds=5):
                raise ValueError("fonte/orologio")
            if state == "OSSERVATO":
                if endpoint != "account-log" and server is None:
                    raise ValueError("timestamp server mancante")
                if server is not None and server > received + dt.timedelta(seconds=5):
                    raise ValueError("orologio server")
                data = row["dati"]
                if not isinstance(data, dict if endpoint == "accounts" else list):
                    raise ValueError("tipo")
                age = (now - min(received, server or received)).total_seconds()
                state = "RECENTE" if -5 <= age <= ttl_s else "STORICO"
                observed[endpoint] = data
            elif state not in ("NON_ABILITATO", "NON_DISPONIBILE"):
                raise ValueError("stato")
            out["fonti"][endpoint] = {"stato": state, "fonte": row["fonte"],
                                       "ricevuto_utc": received.isoformat(),
                                       "server_utc": server.isoformat() if server else None}
        except (ValueError, KeyError, TypeError, ArithmeticError):
            out["fonti"][endpoint] = {"stato": "NON_VERIFICATO"}
    try:
        for ident, raw in observed.get("accounts", {}).items():
            if not isinstance(ident, str) or not isinstance(raw, dict) or not isinstance(raw.get("type"), str):
                raise ValueError("wallet")
            item = {"id": ident, "tipo": raw["type"], "valuta_valorizzazione": None,
                    "saldi": [], "valori": {}, "stato": "OSSERVATO"}
            if raw["type"] == "multiCollateralMarginAccount":
                item["valuta_valorizzazione"] = "USD"
                item["valori"] = {k: optional(raw.get(k)) for k in WALLET_NUM}
                if not isinstance(raw.get("currencies"), dict): raise ValueError("collaterale")
                for asset, c in raw["currencies"].items():
                    item["saldi"].append({"asset": symbol(asset.upper()), **{
                        k: optional(c.get(k)) for k in ("quantity", "value", "collateral", "available")}})
            else:
                balances = raw.get("balances")
                if not isinstance(balances, dict): raise ValueError("saldi")
                item["saldi"] = [{"asset": symbol(k.upper()), "quantity": optional(v)} for k,v in balances.items()]
                item["stato"] = "NON_NORMALIZZATO_MULTI_COLLATERAL" if raw["type"] != "cashAccount" else "OSSERVATO"
            out["wallet"].append(item)
        prefs = {}
        for p in observed.get("leveragepreferences", []):
            s = symbol(p["symbol"])
            if s in prefs: raise ValueError("preferenze duplicate")
            prefs[s] = p
        seen = set()
        for p in observed.get("openpositions", []):
            s = symbol(p["symbol"])
            if s in seen or p["side"] not in ("long", "short"): raise ValueError("posizione")
            seen.add(s)
            pref = prefs.get(s, {})
            mode = pref.get("marginMode")
            if mode not in ("cross","isolated"): mode = None
            out["posizioni"].append({"contratto": s, "direzione": p["side"],
                 "size": str(number(p["size"], positive=True)), "prezzo_ingresso": str(number(p["price"], positive=True)),
                 "pnl_non_realizzato": optional(p.get("unrealizedPnl")), "funding_non_realizzato": optional(p.get("unrealizedFunding")),
                 "valuta_pnl": p.get("pnlCurrency"), "modalita_margine_preferenza": mode,
                 "leva_massima_preferenza": optional(pref.get("maxLeverage")),
                 "leva_massima_posizione": optional(p.get("maxFixedLeverage")),
                 "prezzo_liquidazione_osservato": None})
        out["ordini"] = observed.get("openorders")
        out["preferenze_pnl"] = observed.get("pnlpreferences")
        for endpoint in ("fills", "account-log"):
            if endpoint in observed:
                out["storico"][endpoint] = {"dati": observed[endpoint], "copertura": "CAMPIONE_NON_COMPLETO"}
    except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError):
        out["stato"] = "NON_VERIFICATO"
        return out
    core = [out["fonti"].get(k, {}).get("stato") for k in CORE]
    if all(v == "RECENTE" for v in core):
        # Empty positions alone does not mean an empty wallet.
        out["stato"] = "RECENTE"
        out["posizioni_stato"] = "NESSUNA_POSIZIONE" if not out["posizioni"] else "POSIZIONI_OSSERVATE"
    elif all(v in ("RECENTE", "STORICO") for v in core):
        out["stato"] = "STORICO"
    elif core[0] == "NON_ABILITATO":
        out["stato"] = "NON_ABILITATO"
    elif any(v in ("RECENTE", "STORICO") for v in core):
        out["stato"] = "PARZIALE"
    elif any(v is not None for v in core):
        out["stato"] = "NON_DISPONIBILE"
    return out


def capture_history(*, authorized=False, fetch=None, clock=None, after_id=None):
    """Bounded two-source historical sample. Cursor advances only across contiguous log IDs."""
    out={"schema":"kdd_futures_account_history_v001","stato":"NON_ACQUISITO",
         "nessun_ordine":True,"fonti":{},"last_log_id":after_id}
    if authorized is not True:return out
    now=clock or (lambda:dt.datetime.now(UTC))
    if after_id is not None and (type(after_id) is not int or after_id<0):
        raise ValueError("cursore non valido")
    if fetch is None:
        try:creds=read_credentials()
        except (OSError,ValueError):return out
        fetch=lambda endpoint,params:query_only(endpoint,creds,params=params)
    params={"sort":"asc","from":(after_id or 0)+1,"to":(after_id or 0)+100}
    for endpoint,p in (("fills",None),("account-log",params)):
        try:
            raw=fetch(endpoint,p)
            out["fonti"][endpoint]=_validate_response(endpoint,raw,moment(now()))
        except (OSError,ValueError,TypeError,KeyError,ArithmeticError,RuntimeError) as exc:
            out["fonti"][endpoint]={"stato":"NON_DISPONIBILE","motivo":type(exc).__name__}
    logs=out["fonti"]["account-log"].get("dati")
    if isinstance(logs,list):
        ids=[r.get("id") for r in logs if isinstance(r,dict)]
        if len(ids)==len(logs) and all(type(i) is int for i in ids) and ids==list(range((after_id or 0)+1,(after_id or 0)+1+len(ids))):
            if ids:out["last_log_id"]=ids[-1]
            out["copertura_log"]="INTERVALLO_ID_OSSERVATO_NON_STORICO_INTEGRALE"
        else:out["copertura_log"]="GAP_NON_AVANZARE_CURSORE"
    out["stato"]="OSSERVATO" if all(v["stato"]=="OSSERVATO" for v in out["fonti"].values()) else "PARZIALE" if any(v["stato"]=="OSSERVATO" for v in out["fonti"].values()) else "NON_DISPONIBILE"
    out["acquisito_utc"]=moment(now()).isoformat()
    return out

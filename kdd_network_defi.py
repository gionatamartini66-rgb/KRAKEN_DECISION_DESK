"""KDD-16/17/19: bounded PUBLIC network/DeFi observations for the existing GPT dossier.

The network name is not proof that a private holding sits on that chain.
P08/P09: endpoint URL, HTTPS and a packet digest do NOT authenticate upstream.
No keys, addresses, transactions, wallet balances, attribution or orders.
"""
from __future__ import annotations
import datetime as dt
from decimal import Decimal, InvalidOperation
import json
import re
import threading
import time
import urllib.request

UTC = dt.timezone.utc
SCHEMA = "kdd_network_defi_v001"
SUI_URL = "https://graphql.mainnet.sui.io/graphql"
SOL_URL = "https://api.mainnet-beta.solana.com"
CHAIN_URL = "https://api.llama.fi/v2/chains"
DEX_URL = ("https://api.llama.fi/overview/dexs/Sui"
           "?excludeTotalDataChart=true&excludeTotalDataChartBreakdown=true")
SUI_QUERY = ("query { checkpoint { sequenceNumber networkTotalTransactions timestamp } "
             "epoch { epochId referenceGasPrice } }")
SOURCES = {"sui": SUI_URL, "solana": SOL_URL, "chain_tvl": CHAIN_URL,
           "dex_sui": DEX_URL}
KEYS = ("sui", "solana", "chain_tvl", "dex_sui")
SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9._-]{0,19}\Z")
MAX_RESPONSE = 2_000_000
# RpcNode public Ethereum: 1 request/second/IP, shared best-effort service.
# https://rpcnode.dev/public-nodes (no API key; HTTP 429 on excess)
ETH_PUBLIC_RPC = "https://public-ethereum-mainnet.rpcnode.dev"
_ETH_RPC_LOCK = threading.Lock()
_ETH_RPC_NEXT_AT = 0.0
# Routescan public keyless tier: 2 rps; process-wide 0.55s between calls.
_ROUTESCAN_LOCK = threading.Lock()
_ROUTESCAN_NEXT_AT = 0.0


def _now(value):
    if not isinstance(value, dt.datetime) or value.tzinfo is None:
        raise ValueError("UTC timestamp missing")
    return value.astimezone(UTC)


def _timestamp(value):
    if not isinstance(value, str):
        raise ValueError("source timestamp absent")
    stamp = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("source timestamp naive")
    return stamp.astimezone(UTC)


def _integer(value):
    if isinstance(value, bool) or not (type(value) is int or
            isinstance(value, str) and re.fullmatch(r"[0-9]{1,25}", value)):
        raise ValueError("unsigned on-chain integer required")
    n = int(value)
    if not 0 <= n <= 10**23:
        raise ValueError("on-chain integer outside bound")
    return n


def _number(value):
    if isinstance(value, bool) or type(value) not in (int, float, str):
        raise ValueError("invalid economic quantity")
    try:
        n = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError("invalid decimal") from None
    if not n.is_finite() or n < 0 or n > Decimal("1e18"):
        raise ValueError("invalid or absurd quantity")
    return n


def _http(url, payload=None):
    """Only exact literal public endpoints supplied by the caller, bounded response."""
    request = urllib.request.Request(
        url, data=(json.dumps(payload).encode("utf-8") if payload is not None else None),
        headers={"Accept": "application/json", "Content-Type": "application/json"},
        method="POST" if payload is not None else "GET")
    if url == ETH_PUBLIC_RPC:
        # Enforce public-provider fair use across native and ERC-20 calls in
        # this process. Another process/IP user may still trigger HTTP 429;
        # preserve fail-closed errors rather than retrying or hiding them.
        global _ETH_RPC_NEXT_AT
        with _ETH_RPC_LOCK:
            pause = _ETH_RPC_NEXT_AT - time.monotonic()
            if pause > 0:
                time.sleep(pause)
            _ETH_RPC_NEXT_AT = time.monotonic() + 1.05
    if url.startswith("https://api.routescan.io/v2/network/mainnet/evm/"):
        global _ROUTESCAN_NEXT_AT
        with _ROUTESCAN_LOCK:
            pause = _ROUTESCAN_NEXT_AT-time.monotonic()
            if pause>0:
                time.sleep(pause)
            _ROUTESCAN_NEXT_AT=time.monotonic()+0.55
    with urllib.request.urlopen(request, timeout=9) as response:
        if response.geturl() != url:
            raise ValueError("public source redirect rejected")
        limit=3_000_000 if payload is None and url in {"https://api.llama.fi/protocol/"+d["slug"] for d in _protocol_descriptors().values()} else MAX_RESPONSE
        raw = response.read(limit+1)
    if len(raw) > limit:
        raise ValueError("response exceeds bound")
    return json.loads(raw.decode("utf-8"))


def _roster(positions, *, candidate=False):
    if not isinstance(positions, list) or len(positions) > 200:
        raise ValueError("roster malformed")
    rows = []
    for row in positions:
        if not isinstance(row, dict):
            raise ValueError("row malformed")
        symbol = row.get("token")
        if not isinstance(symbol, str) or not SYMBOL.fullmatch(symbol):
            # Invalid identities remain a missing row, not an invented chain.
            symbol = None
        entry = {"token": symbol}
        if candidate:
            pair = row.get("coppia_analisi", row.get("coppia"))
            entry["coppia_analisi"] = pair if isinstance(pair, str) else None
        rows.append(entry)
    return rows


def collect(now, positions, candidates, *, fetch=None):
    """Bounded public acquisitions; independent source failure never drops an asset."""
    instant = _now(now)
    fetch = fetch or _http
    owned = _roster(positions)
    external = _roster(candidates, candidate=True)
    relevant = {x["token"] for x in owned + external}
    sources = {}
    for key, url in SOURCES.items():
        needed = (("SUI" in relevant) if key in ("sui", "dex_sui")
                  else ("SOL" in relevant) if key == "solana"
                  else bool(relevant & {"SUI", "SOL"}))
        source = {"fonte": url, "stato": "NON_ACQUISITO",
                  "osservato_utc": None, "valori": None, "motivo": "ASSET_NON_PRESENTE"}
        if not needed:
            sources[key] = source
            continue
        try:
            if key == "sui":
                response = fetch(url, {"query": SUI_QUERY})
                if (not isinstance(response, dict) or response.get("errors")
                        or not isinstance(response.get("data"), dict)):
                    raise ValueError("Sui GraphQL errors")
                checkpoint = response["data"].get("checkpoint")
                epoch = response["data"].get("epoch")
                if not isinstance(checkpoint, dict) or not isinstance(epoch, dict):
                    raise ValueError("Sui checkpoint/epoch absent")
                observed = _timestamp(checkpoint.get("timestamp"))
                if observed > instant + dt.timedelta(minutes=2):
                    raise ValueError("future checkpoint")
                values = {"checkpoint": _integer(checkpoint.get("sequenceNumber")),
                          "transazioni_cumulative": _integer(
                              checkpoint.get("networkTotalTransactions")),
                          "epoch": _integer(epoch.get("epochId")),
                          "gas_price_mist": _integer(epoch.get("referenceGasPrice"))}
                source.update(stato="OSSERVATO", osservato_utc=observed.isoformat(),
                              valori=values, motivo=None)
            elif key == "solana":
                response = fetch(url, {"jsonrpc": "2.0", "id": 1,
                                       "method": "getSupply",
                                       "params": [{"commitment": "finalized",
                                                   "excludeNonCirculatingAccountsList": True}]})
                if (not isinstance(response, dict) or response.get("error")
                        or response.get("id") != 1):
                    raise ValueError("Solana RPC error")
                result = response.get("result")
                if not isinstance(result, dict) or not isinstance(result.get("value"), dict):
                    raise ValueError("Solana supply absent")
                value = result["value"]
                total = _integer(value.get("total"))
                circulating = _integer(value.get("circulating"))
                noncirc = _integer(value.get("nonCirculating"))
                if not total or circulating+noncirc != total:
                    raise ValueError("Solana supply inconsistent")
                source.update(stato="OSSERVATO", valori={
                    "slot_finalized": _integer(result.get("context", {}).get("slot")),
                    "totale_sol": str(Decimal(total)/Decimal(10**9)),
                    "circolante_sol": str(Decimal(circulating)/Decimal(10**9)),
                    "non_circolante_sol": str(Decimal(noncirc)/Decimal(10**9))},
                    motivo=None)
            elif key == "chain_tvl":
                response = fetch(url)
                if not isinstance(response, list) or len(response)>1000:
                    raise ValueError("DefiLlama chain list invalid")
                values = {}
                for row in response:
                    if isinstance(row, dict) and row.get("name") in ("Sui", "Solana"):
                        if row["name"] in values:
                            raise ValueError("duplicate DefiLlama chain")
                        values[row["name"]] = str(_number(row.get("tvl")))
                if not values:
                    raise ValueError("no target chains in DefiLlama")
                source.update(stato="OSSERVATO", valori=values, motivo=None)
            else:
                response = fetch(url)
                if not isinstance(response, dict) or (response.get("chain") not in (None, "Sui")):
                    raise ValueError("Sui DEX family not attributable")
                source.update(stato="OSSERVATO", valori={
                    "volume_dex_24h_usd": str(_number(response.get("total24h"))),
                    "volume_dex_7d_usd": str(_number(response.get("total7d")))},
                    motivo=None)
        except (OSError, ValueError, TypeError, KeyError, OverflowError,
                UnicodeError, json.JSONDecodeError) as exc:
            source.update(stato="NON_DISPONIBILE", valori=None,
                          motivo=type(exc).__name__)
        sources[key] = source
    return {"schema": SCHEMA, "acquisito_utc": instant.isoformat(timespec="seconds"),
            "roster_posizioni": owned, "roster_candidati": external,
            "fonti": sources, "nessuna_attribuzione_wallet": True,
            "limite_provenienza": "P08/P09: URL/TLS e SHA del pacchetto non autenticano l'upstream."}


def _read_source(key, row, acquired, now):
    if not isinstance(row, dict) or row.get("fonte") != SOURCES[key]:
        raise ValueError("source URL mismatched")
    state = row.get("stato")
    if state not in ("OSSERVATO", "NON_DISPONIBILE", "NON_ACQUISITO"):
        raise ValueError("unknown source state")
    stamp = row.get("osservato_utc")
    observed = _timestamp(stamp) if stamp is not None else None
    if observed and observed > acquired + dt.timedelta(minutes=2):
        raise ValueError("source time after collection")
    values = row.get("valori")
    if state != "OSSERVATO":
        if values is not None or observed is not None:
            raise ValueError("unavailable source carries invented values")
        return {"stato": state, "fonte": SOURCES[key], "valori": None,
                "osservato_utc": None, "motivo": row.get("motivo")}
    if not isinstance(values, dict):
        raise ValueError("source metrics absent")
    if key == "sui":
        if set(values) != {"checkpoint","transazioni_cumulative","epoch","gas_price_mist"} or not observed:
            raise ValueError("Sui schema invalid")
        metrics = {x: _integer(y) for x,y in values.items()}
        fresh = dt.timedelta(minutes=-2) <= now-observed <= dt.timedelta(minutes=30)
    elif key == "solana":
        if set(values) != {"slot_finalized","totale_sol","circolante_sol","non_circolante_sol"} or observed:
            raise ValueError("Solana schema invalid")
        metrics = {"slot_finalized": _integer(values["slot_finalized"])}
        for x in ("totale_sol","circolante_sol","non_circolante_sol"):
            metrics[x] = str(_number(values[x]))
        if (Decimal(metrics["circolante_sol"])+Decimal(metrics["non_circolante_sol"])
                != Decimal(metrics["totale_sol"]) or Decimal(metrics["totale_sol"])<=0):
            raise ValueError("Solana supply incoherent")
        fresh = dt.timedelta(minutes=-2)<=now-acquired<=dt.timedelta(minutes=30)
    elif key == "chain_tvl":
        if not values or set(values)-{"Sui","Solana"} or observed:
            raise ValueError("chain/TVL source malformed")
        metrics = {name: str(_number(value)) for name,value in values.items()}
        fresh = dt.timedelta(minutes=-2)<=now-acquired<=dt.timedelta(minutes=30)
    else:
        if set(values)!={"volume_dex_24h_usd","volume_dex_7d_usd"} or observed:
            raise ValueError("DEX schema invalid")
        metrics = {x: str(_number(v)) for x,v in values.items()}
        fresh = dt.timedelta(minutes=-2)<=now-acquired<=dt.timedelta(minutes=30)
    return {"stato": "OSSERVATO_CON_LIMITI" if fresh else "SCADUTO",
            "fonte": SOURCES[key], "valori": metrics if fresh else None,
            "osservato_utc": observed.isoformat() if observed else None,
            "motivo": None if fresh else "MISURA_NON_PIU_RECENTE"}


def _economic_row(row, sources, acquired):
    token = row["token"]
    on_key = "sui" if token == "SUI" else "solana" if token == "SOL" else None
    chain = "Sui" if token == "SUI" else "Solana" if token == "SOL" else None
    if on_key is None:
        return dict(row, onchain={"stato": "NON_COPERTO", "valori": None,
                                 "limite": "Nessuna identita blockchain attribuita al token"},
                    defi={"stato":"NON_COPERTO","valori":None,
                          "limite":"Nessuna chain DeFi attribuita al token"})
    on = dict(sources[on_key],
              copertura=("Checkpoint e transazioni cumulative Sui mainnet (NON wallet/whale)"
                         if token == "SUI" else
                         "Supply SOL su mainnet RPC, NON importi Kraken o staking attestato"),
              limite="Osservazione della rete; nessun address label, wallet o vendita attribuiti.",
              ipotesi="L'attivita della rete e la supply possono cambiare la valutazione del rischio.",
              controipotesi="Aumento dei contatori di rete non prova domanda del token, ne domanda istituzionale.",
              condizione_riesame="Confrontare due rilevazioni datate e verificare reti e partecipazione.")
    defi = sources["chain_tvl"]
    tvl = defi["valori"].get(chain) if defi["valori"] else None
    defi_values = {"tvl_chain_usd": tvl,
                   "volume_dex_24h_sui_usd": sources["dex_sui"]["valori"].get("volume_dex_24h_usd")
                   if token == "SUI" and sources["dex_sui"]["valori"] else None}
    defi_state = ("OSSERVATO_CON_LIMITI" if tvl is not None else
                  defi["stato"] if defi["stato"] != "OSSERVATO_CON_LIMITI" else
                  "NON_DISPONIBILE")
    comparison = None
    if token=="SUI" and tvl is not None and defi_values["volume_dex_24h_sui_usd"] is not None and Decimal(tvl)>0:
        comparison = str((Decimal(defi_values["volume_dex_24h_sui_usd"])/
                          Decimal(tvl)*100).quantize(Decimal("0.001")))
    return dict(row, onchain=on,
                defi={"stato": defi_state, "fonte": CHAIN_URL,
                      "fonte_dex": DEX_URL if token == "SUI" else None,
                      "acquisito_utc": acquired.isoformat(),
                      "timestamp_upstream_utc": None,
                      "valori": defi_values if tvl is not None else None,
                      "volume_dex24h_su_tvl_chain_pct": comparison,
                      "copertura": "TVL aggregato della chain; NON TVL di protocollo, prezzo o market cap del token",
                      "ipotesi": "Variazioni nel tempo di TVL/volumi DEX potrebbero modificare la tesi di adozione.",
                      "controipotesi": "TVL in USD varia con i prezzi e non equivale a domanda netta del token.",
                      "condizione_riesame": "Verificare serie storiche, timestamp a monte, protocolli e liquidita DEX.",
                      "limite": "DefiLlama aggregatore senza timestamp upstream per questa risposta; "
                                "il rapporto DEX/TVL confronta grandezze non omogenee, NON un segnale."})


def at_read(source, positions, candidates, now):
    """Revalidate source semantics and time, preserve ALL rows in packet/bridge."""
    moment = _now(now)
    owned, external = _roster(positions), _roster(candidates,candidate=True)
    if source is None or (isinstance(source, dict) and
                           source.get("schema")==SCHEMA and
                           source.get("stato")=="NON_ACQUISITO" and
                           "sorgente" not in source):
        return {"schema": SCHEMA, "stato":"NON_ACQUISITO",
                "posizioni":[_economic_row(x, {k:{"stato":"NON_ACQUISITO",
                          "valori":None,"fonte":SOURCES[k]} for k in KEYS},moment) for x in owned],
                "candidati":[_economic_row(x, {k:{"stato":"NON_ACQUISITO",
                          "valori":None,"fonte":SOURCES[k]} for k in KEYS},moment) for x in external],
                "limite":"Evidenza rete/DeFi non presente nel dossier legacy"}
    raw = source.get("sorgente") if isinstance(source,dict) and "sorgente" in source else source
    if not isinstance(raw,dict) or raw.get("schema")!=SCHEMA or raw.get("nessuna_attribuzione_wallet") is not True:
        raise ValueError("network/DeFi source schema or privacy attribution")
    if raw.get("limite_provenienza") != "P08/P09: URL/TLS e SHA del pacchetto non autenticano l'upstream.":
        raise ValueError("upstream trust claim altered")
    acquired = _timestamp(raw.get("acquisito_utc"))
    if acquired > moment + dt.timedelta(minutes=2):
        raise ValueError("network acquisition in future")
    if raw.get("roster_posizioni") != owned or raw.get("roster_candidati") != external:
        raise ValueError("network roster does not match packet")
    if not isinstance(raw.get("fonti"),dict) or set(raw["fonti"])!=set(KEYS):
        raise ValueError("network sources incomplete")
    sources={key:_read_source(key,raw["fonti"][key],acquired,moment) for key in KEYS}
    return {"schema":SCHEMA,"stato":"EVIDENZE_CON_LIMITI",
            "acquisito_utc":raw["acquisito_utc"],
            "sorgente":raw,
            "posizioni":[_economic_row(x,sources,acquired) for x in owned],
            "candidati":[_economic_row(x,sources,acquired) for x in external],
            "limite":"Reti/TVL pubblici, nessuna attribuzione al portafoglio privato; "
                     "provenienza P08/P09 non autenticata e metriche da confrontare nel tempo."}


# KDD-17 G2/1: project-bound native chain and contract probes.
# CoinGecko metadata is an attributed INDEX, not proof of origin or custody.
# A network RPC can observe a contract, but cannot prove Kraken's custody chain.
ASSET_SCHEMA = "kdd-asset-network-v001"
NATIVE_IDS = {
    "bitcoin": ("BTC", "bitcoin"), "ethereum": ("ETH", "ethereum"),
    "binancecoin": ("BNB", "bsc"), "near": ("NEAR", "near"),
    "ripple": ("XRP", "xrpl"), "solana": ("SOL", "solana"),
    "sui": ("SUI", "sui"), "avalanche-2": ("AVAX", "avalanche"),
}
PLATFORM_CHAINS = {"ethereum": "ethereum", "binance-smart-chain": "bsc",
                   "solana": "solana", "avalanche": "avalanche",
                   "optimistic-ethereum": "optimism"}
# Avalanche token index is acquired by a verified free Routescan page;
# no Avalanche RPC contract supply probe is implied or required.
# Public endpoint/reference specifications (responses never authenticated by TLS alone):
# BTC: https://github.com/Blockstream/esplora/blob/master/API.md
# BSC: https://docs.bnbchain.org/bnb-smart-chain/developers/json_rpc/json-rpc-endpoint/
# Solana SPL: https://solana.com/docs/rpc/http/gettokensupply
# XRPL: https://xrpl.org/docs/references/http-websocket-apis/public-api-methods/ledger-methods/ledger
# Ethereum JSON-RPC: https://ethereum.org/en/developers/docs/apis/json-rpc/
# NEAR: https://docs.near.org/api/rpc/block
NATIVE_ENDPOINTS = {
    "bitcoin": "https://blockstream.info/api/blocks",
    "ethereum": ETH_PUBLIC_RPC,
    "bsc": "https://bsc-dataseed.bnbchain.org",
    "avalanche": "https://api.avax.network/ext/bc/C/rpc",
    "near": "https://rpc.mainnet.near.org",
    "xrpl": "https://s1.ripple.com:51234",
}
CONTRACT_ENDPOINTS = {"ethereum": NATIVE_ENDPOINTS["ethereum"],
                      "bsc": NATIVE_ENDPOINTS["bsc"], "solana": SOL_URL,
                      "optimism": "https://mainnet.optimism.io"}
EVM_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}\Z")
SOL_MINT = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}\Z")
CG_DETAILS = "https://api.coingecko.com/api/v3/coins/"
MAX_CONTRACT_PROBES = 2
MAX_NATIVE_SOURCES = 5


def _qualified(identity, token):
    """Economic identity (Kraken exact pair -> project ID), not ticker alone."""
    return bool(isinstance(identity, dict)
                and identity.get("stato") == "IDENTITA_VERIFICATA_DA_CATALOGO"
                and identity.get("token") == token
                and isinstance(identity.get("coingecko_id"), str)
                and re.fullmatch(r"[a-z0-9-]{2,120}", identity["coingecko_id"])
                and isinstance(identity.get("coppia"), str)
                and isinstance(identity.get("pair_key"), str)
                and identity.get("fonte_identita"))


def _supply_integer(value):
    if isinstance(value, bool) or not (type(value) is int or
            isinstance(value, str) and re.fullmatch(r"[0-9]{1,46}", value)):
        raise ValueError("contract supply integer required")
    n = int(value)
    if not 0 <= n <= 10**45:
        raise ValueError("contract supply outside bound")
    return n


def _contract_address(chain, address):
    return (isinstance(address, str) and
            bool((EVM_ADDRESS if chain in ("ethereum", "bsc", "avalanche", "optimism")
                  else SOL_MINT if chain == "solana"
                  else re.compile(r"(?!)")).fullmatch(address)))


def coin_network_metadata(identity, payload, now):
    """Extract bounded, untrusted network INDEX from an already-paid-for /coins ID fetch.

    No extra CoinGecko query. Only an economically resolved Kraken project ID may
    consume a matching CoinGecko /coins response. Missing/malformed data stays missing.
    """
    token = identity.get("token") if isinstance(identity, dict) else None
    if not _qualified(identity, token) or not isinstance(payload, dict):
        return None
    import kdd_economics
    if (payload.get("id") != identity["coingecko_id"]
            or not isinstance(payload.get("symbol"), str)
            or payload["symbol"].upper() != kdd_economics.canonical_token(token)
            or payload.get("name") != identity.get("progetto")):
        return None
    platforms = payload.get("platforms")
    if not isinstance(platforms, dict) or len(platforms) > 40:
        return None
    contracts = []
    for platform, address in sorted(platforms.items()):
        chain = PLATFORM_CHAINS.get(platform)
        if chain and _contract_address(chain, address):
            contracts.append({"rete": chain, "platform_id": platform,
                              "contratto": address})
    if len(contracts) > 12:
        return None
    # Preserve other named CoinGecko platforms rather than presenting an
    # unsupported on-chain asset as one with no known possible network.
    unserved=sorted({platform for platform,address in platforms.items()
                     if platform not in PLATFORM_CHAINS
                     and isinstance(platform,str)
                     and re.fullmatch(r"[a-z0-9-]{2,80}",platform)
                     and isinstance(address,str) and bool(address)})[:40]
    return {"stato": "INDICE_COIN_GECKO", "token": token,
            "coingecko_id": identity["coingecko_id"],
            "coppia": identity["coppia"], "pair_key": identity["pair_key"],
            "fonte": CG_DETAILS + identity["coingecko_id"],
            "acquisito_utc": _now(now).isoformat(timespec="seconds"),
            "contratti": contracts, "piattaforme_dichiarate": len(platforms),
            "piattaforme_senza_fonte": unserved,
            "limite": "Indici CoinGecko, non attestazione primaria di contratto, bridge o rete di deposito Kraken"}


def _metadata_valid(metadata, identity, acquired):
    if not isinstance(metadata, dict) or not _qualified(identity, metadata.get("token")):
        return False
    if (metadata.get("stato") != "INDICE_COIN_GECKO"
            or metadata.get("coingecko_id") != identity["coingecko_id"]
            or metadata.get("coppia") != identity.get("coppia")
            or metadata.get("pair_key") != identity.get("pair_key")
            or metadata.get("fonte") != CG_DETAILS + identity["coingecko_id"]):
        return False
    try:
        stamp = _timestamp(metadata.get("acquisito_utc"))
    except (ValueError, TypeError):
        return False
    if not dt.timedelta(0) <= acquired-stamp <= dt.timedelta(days=1):
        return False
    contracts = metadata.get("contratti")
    return (isinstance(contracts, list) and len(contracts) <= 12
            and type(metadata.get("piattaforme_dichiarate")) is int
            and 0 <= metadata["piattaforme_dichiarate"] <= 40
            and isinstance(metadata.get("piattaforme_senza_fonte",[]),list)
            and len(metadata.get("piattaforme_senza_fonte",[]))<=40
            and all(isinstance(p,str) and re.fullmatch(r"[a-z0-9-]{2,80}",p)
                    and p not in PLATFORM_CHAINS
                    for p in metadata.get("piattaforme_senza_fonte",[]))
            and all(isinstance(c, dict) and
                    c.get("rete") == PLATFORM_CHAINS.get(c.get("platform_id"))
                    and _contract_address(c.get("rete"), c.get("contratto"))
                    for c in contracts)
            and len({(c["rete"], c["contratto"]) for c in contracts}) == len(contracts))


def _asset_roster(economics, positions, candidates, moment):
    if not isinstance(economics, dict):
        raise ValueError("economic identity binding absent")
    rows = {}
    for name, source, expected in (("posizioni", economics.get("posizioni"), positions),
                                   ("candidati", economics.get("candidati"), candidates)):
        if not isinstance(source, list) or len(source) != len(expected):
            raise ValueError("economic roster differs from asset roster")
        values = []
        for i, (row, basis) in enumerate(zip(source, expected)):
            if not isinstance(row, dict) or row.get("token") != basis["token"] or row.get("indice") != i:
                raise ValueError("economic binding different from roster")
            if name == "candidati" and row.get("coppia_analisi") != basis["coppia_analisi"]:
                raise ValueError("candidate pair differs")
            identity = row.get("identita")
            qualified = _qualified(identity, basis["token"])
            profile = row.get("network_metadata")
            if profile is not None and (not qualified or not _metadata_valid(profile, identity, moment)):
                raise ValueError("unattributable contract metadata")
            native = NATIVE_IDS.get(identity.get("coingecko_id")) if qualified else None
            if native and native[0] != basis["token"]:
                native = None
            contracts = list(profile["contratti"]) if qualified and profile else []
            other_networks=list(profile.get("piattaforme_senza_fonte",[])) if qualified and profile else []
            networks = sorted({x["rete"] for x in contracts} | ({native[1]} if native else set()))
            values.append({"token": basis["token"],
                           "coppia_analisi": basis.get("coppia_analisi") if name == "candidati" else None,
                           "progetto_id": identity["coingecko_id"] if qualified else None,
                           "fonte_identita": identity["fonte_identita"] if qualified else None,
                           "coppia_identita": identity["coppia"] if qualified else None,
                           "tipo": ("NON_VERIFICATO" if not qualified else
                                    "MULTICHAIN" if len(networks) > 1 else
                                    "NATIVO" if native and not contracts else
                                    "TOKEN_CON_CONTRATTO" if contracts else
                           "PIATTAFORMA_INDICIZZATA_SENZA_FONTE" if other_networks
                           else "RETE_NON_DOCUMENTATA"),
                           "reti_possibili": networks,
                           **({"piattaforme_senza_fonte":other_networks} if other_networks else {}),
                           "contratti_indicizzati": contracts,
                           # CoinGecko is a candidate locator. An RPC response
                           # cannot certify project ownership of the address.
                           "ufficialita_contratto": "NON_ATTESTATA",
                           "verifica_contratto_fonte_primaria": "NON_ESEGUITA",
                           "rete_deposito_kraken": "NON_ATTESTATA",
                           "fonte_contratti": profile["fonte"] if profile else None,
                           "acquisito_metadati_utc": profile["acquisito_utc"] if profile else None,
                           "limite": ("Indici CoinGecko di reti/contratti POSSIBILI. "
                                      "La presenza di bytecode/supply su RPC NON certifica "
                                      "che il contratto sia ufficiale del progetto, "
                                      "ne attesta la rete di custodia Kraken.")})
        rows[name] = values
    return rows


def _native_observe(chain, fetch, now):
    url = NATIVE_ENDPOINTS[chain]
    try:
        if chain == "bitcoin":
            response = fetch(url)
            if not isinstance(response, list) or not response or not isinstance(response[0], dict):
                raise ValueError("BTC blocks invalid")
            block = response[0]
            height, count = _integer(block.get("height")), _integer(block.get("tx_count"))
            ts = dt.datetime.fromtimestamp(_integer(block.get("timestamp")), UTC)
            if not re.fullmatch(r"[0-9a-f]{64}", str(block.get("id"))):
                raise ValueError("BTC block hash invalid")
            values = {"altezza_blocco": height, "transazioni_blocco": count,
                      "blocco_hash": block["id"]}
            unit = "altezza, numero transazioni nel solo blocco"
        elif chain in ("ethereum", "bsc", "avalanche"):
            response = fetch(url, {"jsonrpc": "2.0", "id": 1, "method": "eth_getBlockByNumber",
                                   "params": ["latest", False]})
            block = response.get("result") if isinstance(response, dict) and response.get("id") == 1 and not response.get("error") else None
            if not isinstance(block, dict):
                raise ValueError("EVM latest block invalid")
            height = int(block["number"], 16)
            ts = dt.datetime.fromtimestamp(int(block["timestamp"], 16), UTC)
            if not re.fullmatch(r"0x[0-9a-fA-F]{64}", str(block.get("hash"))):
                raise ValueError("EVM hash invalid")
            values = {"altezza_blocco": _integer(height), "blocco_hash": block["hash"]}
            unit = "altezza del blocco, non transazioni di wallet"
        elif chain == "near":
            response = fetch(url, {"jsonrpc": "2.0", "id": 1, "method": "block",
                                   "params": {"finality": "final"}})
            header = (response.get("result") or {}).get("header") if isinstance(response, dict) and response.get("id") == 1 and not response.get("error") else None
            if not isinstance(header, dict) or not isinstance(header.get("hash"), str) or len(header["hash"]) < 25:
                raise ValueError("NEAR final header invalid")
            height = _integer(header.get("height"))
            ts = dt.datetime.fromtimestamp(_integer(header.get("timestamp_nanosec")) / 10**9, UTC)
            values = {"altezza_blocco": height, "blocco_hash": header["hash"][:100]}
            unit = "altezza del blocco finalizzato"
        else:
            response = fetch(url, {"jsonrpc": "2.0", "id": 1, "method": "ledger",
                                   "params": [{"ledger_index": "validated", "transactions": False}]})
            # XRPL HTTP JSON-RPC can omit the response id; if supplied it
            # must still match our request. A successful result is not proof
            # of finality unless the server explicitly marks it validated.
            result = (response.get("result") if isinstance(response, dict)
                      and response.get("id", 1) == 1 and not response.get("error")
                      else None)
            ledger = result.get("ledger") if isinstance(result, dict) else None
            if (not isinstance(ledger, dict) or result.get("validated") is not True
                    or ledger.get("closed") is False
                    or response.get("status") not in (None, "success")
                    or result.get("status") not in (None, "success")
                    or not (response.get("status") == "success"
                            or result.get("status") == "success")):
                raise ValueError("XRP validated ledger invalid")
            index = _integer(result.get("ledger_index"))
            if (ledger.get("ledger_index") is not None
                    and _integer(ledger["ledger_index"]) != index):
                raise ValueError("XRP ledger index mismatch")
            ledger_hash = ledger.get("ledger_hash")
            if not isinstance(ledger_hash, str) or not re.fullmatch(r"[A-F0-9]{64}", ledger_hash):
                raise ValueError("XRP ledger hash invalid")
            if result.get("ledger_hash") is not None and result["ledger_hash"] != ledger_hash:
                raise ValueError("XRP ledger hash mismatch")
            ts = _timestamp(ledger.get("close_time_iso"))
            values = {"indice_ledger": index, "ledger_hash": ledger_hash}
            unit = "indice di ledger validato"
        if ts > now + dt.timedelta(minutes=2):
            raise ValueError("future block/ledger")
        return {"stato": "OSSERVATO", "fonte": url, "osservato_utc": ts.isoformat(),
                "valori": values, "unita": unit, "copertura": chain + " mainnet",
                "motivo": None}
    except (ValueError, KeyError, TypeError, OSError, OverflowError, UnicodeError) as exc:
        return {"stato": "NON_DISPONIBILE", "fonte": url, "osservato_utc": None,
                "valori": None, "unita": None, "copertura": chain + " mainnet",
                "motivo": type(exc).__name__}


def _probe_contract(chain, address, fetch, now):
    url = CONTRACT_ENDPOINTS[chain]
    blank = {"rete": chain, "contratto": address, "fonte": url,
             "osservato_utc": None, "acquisito_utc": now.isoformat(timespec="seconds"),
             "stato": "NON_DISPONIBILE", "valori": None, "motivo": None,
             "copertura": "Contratto/mint pubblico; NON movimenti, wallet o depositi Kraken",
             "ufficialita_contratto": "NON_ATTESTATA",
             "verifica_contratto_fonte_primaria": "NON_ESEGUITA"}
    try:
        if chain == "solana":
            response = fetch(url, {"jsonrpc": "2.0", "id": 1, "method": "getTokenSupply",
                                   "params": [address, {"commitment": "finalized"}]})
            if not isinstance(response, dict) or response.get("id") != 1 or response.get("error"):
                raise ValueError("SPL RPC error")
            result = response.get("result")
            value = result.get("value") if isinstance(result, dict) else None
            if not isinstance(value, dict) or type(value.get("decimals")) is not int or not 0 <= value["decimals"] <= 18:
                raise ValueError("SPL supply schema")
            values = {"slot_finalized": _integer(result.get("context", {}).get("slot")),
                      "supply_unita_minima": str(_supply_integer(value.get("amount"))),
                      "decimali": value["decimals"], "unita": "mint SPL base units"}
        else:
            response = fetch(url, {"jsonrpc": "2.0", "id": 1,
                                   "method": "eth_getCode", "params": [address, "latest"]})
            code = response.get("result") if isinstance(response, dict) and response.get("id") == 1 and not response.get("error") else None
            if not isinstance(code, str) or code == "0x" or not re.fullmatch(r"0x(?:[0-9a-fA-F]{2})+", code):
                raise ValueError("EVM contract code missing")
            response = fetch(url, {"jsonrpc": "2.0", "id": 1,
                                   "method": "eth_call",
                                   "params": [{"to": address, "data": "0x18160ddd"}, "latest"]})
            quantity = response.get("result") if isinstance(response, dict) and response.get("id") == 1 and not response.get("error") else None
            if not isinstance(quantity, str) or not re.fullmatch(r"0x[0-9a-fA-F]{1,64}", quantity):
                raise ValueError("ERC20 totalSupply unavailable")
            values = {"supply_unita_minima": str(_supply_integer(int(quantity, 16))),
                      "unita": "ERC20 contract base units; decimals not established"}
        return dict(blank, stato="OSSERVATO", valori=values)
    except (ValueError, KeyError, TypeError, OSError, OverflowError, UnicodeError) as exc:
        return dict(blank, motivo=type(exc).__name__)


def _collect_assets(now, positions, candidates, economic, previous, fetch):
    rows = _asset_roster(economic, positions, candidates, now)
    native = sorted({NATIVE_IDS[r["progetto_id"]][1] for family in rows.values()
                     for r in family if r["progetto_id"] in NATIVE_IDS
                     and NATIVE_IDS[r["progetto_id"]][0] == r["token"]
                     and NATIVE_IDS[r["progetto_id"]][1] in NATIVE_ENDPOINTS})
    # Native sources rotate as well: otherwise six networks permanently starve
    # the sixth because the old implementation always chose the first five.
    cursor = previous.get("prossima_rete_nativa") if isinstance(previous, dict) else None
    offset = next((i for i,name in enumerate(native)
                   if isinstance(cursor,str) and name>=cursor),0)
    scheduled = [native[(offset+i)%len(native)]
                 for i in range(min(MAX_NATIVE_SOURCES,len(native)))]
    sources = {chain: _native_observe(chain, fetch, now) for chain in scheduled}
    contracts = sorted({(c["rete"], c["contratto"])
                        for family in rows.values() for r in family
                        for c in r["contratti_indicizzati"]
                        if c["rete"] in CONTRACT_ENDPOINTS})
    prior_cursor = previous.get("prossimo_contratto") if isinstance(previous, dict) else None
    start = next((i for i,x in enumerate(contracts) if "|".join(x) >= prior_cursor),
                 0) if isinstance(prior_cursor, str) else 0
    selected = [contracts[(start+i) % len(contracts)]
                for i in range(min(MAX_CONTRACT_PROBES, len(contracts)))]
    probes = [_probe_contract(chain, address, fetch, now) for chain, address in selected]
    return {"schema": ASSET_SCHEMA, "acquisito_utc": now.isoformat(timespec="seconds"),
            "posizioni": rows["posizioni"], "candidati": rows["candidati"],
            "fonti_native": sources,
            "prossima_rete_nativa": (native[(offset+len(scheduled))%len(native)]
                                    if native else None), "sonde_contratto": probes,
            "contratti_indicizzati_totali": len(contracts),
            "contratti_esaminati": len(probes),
            "prossimo_contratto": ("|".join(contracts[(start+len(selected)) % len(contracts)])
                                  if contracts else None),
            "limite": ("Contratti possibili da aggregatore e risposte RPC pubbliche; "
                       "nessuna attestazione primaria di contratto ufficiale o rete di custodia Kraken")}


def _read_assets(raw, owned, candidates, economic, now):
    if not isinstance(raw, dict) or raw.get("schema") != ASSET_SCHEMA:
        raise ValueError("unknown asset-network evidence schema")
    acquired = _timestamp(raw.get("acquisito_utc"))
    if acquired > now + dt.timedelta(minutes=2):
        raise ValueError("future asset-network evidence")
    expected = _asset_roster(economic, owned, candidates, acquired)
    if raw.get("posizioni") != expected["posizioni"] or raw.get("candidati") != expected["candidati"]:
        raise ValueError("asset identity/project/contract mutated or wrongly bound")
    relevant = sorted({NATIVE_IDS[r["progetto_id"]][1] for family in expected.values()
                       for r in family if r["progetto_id"] in NATIVE_IDS
                       and NATIVE_IDS[r["progetto_id"]][0] == r["token"]
                       and NATIVE_IDS[r["progetto_id"]][1] in NATIVE_ENDPOINTS})
    sources = raw.get("fonti_native")
    legacy="prossima_rete_nativa" not in raw
    if (not isinstance(sources,dict) or not set(sources).issubset(set(relevant))
            or len(sources)!=min(len(relevant),MAX_NATIVE_SOURCES)
            or (legacy and set(sources)!=set(relevant[:MAX_NATIVE_SOURCES]))
            or (not legacy and raw.get("prossima_rete_nativa") not in
                (set(relevant) if relevant else {None}))):
        raise ValueError("native source coverage invalid")
    result_sources = {}
    for chain, value in sources.items():
        if not isinstance(value, dict) or value.get("fonte") != NATIVE_ENDPOINTS[chain] or value.get("stato") not in ("OSSERVATO", "NON_DISPONIBILE"):
            raise ValueError("native source attribution invalid")
        observed = _timestamp(value["osservato_utc"]) if value.get("osservato_utc") is not None else None
        if observed and observed > acquired + dt.timedelta(minutes=2):
            raise ValueError("future native measurement")
        if value["stato"] == "OSSERVATO":
            v = value.get("valori")
            if not isinstance(v, dict) or not observed:
                raise ValueError("native source metrics invalid")
            if chain == "bitcoin":
                _integer(v.get("altezza_blocco")); _integer(v.get("transazioni_blocco"))
                if not re.fullmatch(r"[0-9a-f]{64}", str(v.get("blocco_hash"))):
                    raise ValueError("BTC hash mismatch")
            elif chain in ("ethereum", "bsc", "avalanche", "near"):
                _integer(v.get("altezza_blocco"))
                if not isinstance(v.get("blocco_hash"), str) or len(v["blocco_hash"]) < 25:
                    raise ValueError("block hash invalid")
            else:
                _integer(v.get("indice_ledger"))
                if not re.fullmatch(r"[A-F0-9]{64}", str(v.get("ledger_hash"))):
                    raise ValueError("ledger hash invalid")
        elif value.get("valori") is not None or observed is not None:
            raise ValueError("unavailable native source has metrics")
        fresh = bool(observed and dt.timedelta(minutes=-2) <= now-observed <= dt.timedelta(minutes=30))
        result_sources[chain] = dict(value, stato=("OSSERVATO_CON_LIMITI" if fresh else
                                "SCADUTO" if value["stato"] == "OSSERVATO" else
                                "NON_DISPONIBILE"),
                                     valori=value.get("valori") if fresh else None)
    contracts = sorted({(c["rete"], c["contratto"])
                        for family in expected.values() for r in family
                        for c in r["contratti_indicizzati"]
                        if c["rete"] in CONTRACT_ENDPOINTS})
    if (raw.get("contratti_indicizzati_totali") != len(contracts)
            or not isinstance(raw.get("sonde_contratto"), list)
            or len(raw["sonde_contratto"]) > MAX_CONTRACT_PROBES
            or raw.get("contratti_esaminati") != len(raw["sonde_contratto"])):
        raise ValueError("contract coverage altered")
    found = set()
    probes = {}
    for item in raw["sonde_contratto"]:
        if not isinstance(item, dict):
            raise ValueError("contract probe malformed")
        key = (item.get("rete"), item.get("contratto"))
        if key not in contracts or key in found or item.get("fonte") != CONTRACT_ENDPOINTS.get(key[0]):
            raise ValueError("contract probe not attributable")
        found.add(key)
        if item.get("stato") not in ("OSSERVATO", "NON_DISPONIBILE") or item.get("osservato_utc") is not None or _timestamp(item.get("acquisito_utc")) != acquired:
            raise ValueError("contract probe state/time invalid")
        v = item.get("valori")
        if item["stato"] == "OSSERVATO":
            if not isinstance(v, dict):
                raise ValueError("contract supply missing")
            _supply_integer(v.get("supply_unita_minima"))
            if key[0] == "solana":
                _integer(v.get("slot_finalized"))
                if type(v.get("decimali")) is not int or not 0 <= v["decimali"] <= 18:
                    raise ValueError("SPL precision invalid")
            elif set(v) != {"supply_unita_minima", "unita"}:
                raise ValueError("EVM supply precision invalid")
        elif v is not None:
            raise ValueError("unavailable probe has metrics")
        fresh = dt.timedelta(minutes=-2) <= now-acquired <= dt.timedelta(minutes=30)
        probes[key] = dict(item, stato=("NON_DISPONIBILE" if item["stato"] != "OSSERVATO" else
                           "OSSERVATO_CON_LIMITI" if fresh else "SCADUTO"),
                           valori=v if fresh and item["stato"] == "OSSERVATO" else None)
    def interpret(rows):
        output = []
        for row in rows:
            native = NATIVE_IDS.get(row["progetto_id"])
            chain = native[1] if native and native[0] == row["token"] else None
            readings = []
            for c in row["contratti_indicizzati"]:
                key = (c["rete"], c["contratto"])
                reading = probes.get(key)
                readings.append(dict(c, osservazione=reading or {
                    "stato": "NON_ESAMINATO_PER_BUDGET", "valori": None}))
            observation = result_sources.get(chain) if chain else None
            if chain in relevant and chain not in result_sources:
                observation = {"stato":"RINVIATO_BUDGET","valori":None,
                               "copertura":"Rete nativa programmata dalla rotazione"}
            if chain in ("sui", "solana"):
                observation = {"stato": "COPERTO_DA_FONTI_PREESISTENTI",
                               "valori": None, "copertura": "Vedere fonti Sui/Solana PR #53"}
            output.append(dict(row, osservazione_nativa=observation or {
                "stato": "NON_COPERTO", "valori": None},
                osservazioni_contratti=readings))
        return output
    return {"schema": ASSET_SCHEMA, "acquisito_utc": raw["acquisito_utc"],
            "posizioni": interpret(expected["posizioni"]),
            "candidati": interpret(expected["candidati"]),
            "fonti_native": result_sources,
            "limite": raw["limite"]}

# Preserve the PR #53 public Sui/Solana/DeFi producer and reader verbatim,
# enriching only their public output with independently bound asset evidence.
_BASE_COLLECT = collect
_BASE_AT_READ = at_read

def collect(now, positions, candidates, *, fetch=None, economics=None, previous=None, defi_extended=False, capital_clock=None):
    original = _BASE_COLLECT(now, positions, candidates, fetch=fetch)
    if economics is not None:
        old = previous.get("asset_reti") if isinstance(previous, dict) else None
        original["asset_reti"] = _collect_assets(
            _now(now), original["roster_posizioni"], original["roster_candidati"],
            economics, old, fetch or _http, capital_clock=capital_clock)
        if defi_extended:
            original["contesto_defi"]=defi_collect(_now(now),original["asset_reti"],
                previous.get("contesto_defi") if isinstance(previous,dict) else None,fetch or _http,
                version=2 if defi_extended=="v002" else 1)
    return original


def at_read(source, positions, candidates, now, *, economics=None, historical_economics=None,
            legacy_capital_completed_at=None):
    result = _BASE_AT_READ(source, positions, candidates, now)
    original = source.get("sorgente") if isinstance(source, dict) and "sorgente" in source else source
    enriched = original.get("asset_reti") if isinstance(original, dict) else None
    if enriched is not None:
        if economics is None:
            raise ValueError("economic identity required to consume contract evidence")
        result["asset_reti"] = _read_assets(
            enriched, _roster(positions), _roster(candidates, candidate=True),
            economics, _now(now), historical_economics=historical_economics,
            legacy_capital_completed_at=legacy_capital_completed_at)
        if "contesto_defi" in original:
            result["contesto_defi"]=defi_read(original["contesto_defi"],result["asset_reti"],_now(now))
    return result

# KDD-17 G2/2: integrate a single reusable public capital-flow producer into
# the existing asset-network family (dossier -> packet -> GPT bridge).
# Legacy source/contract semantics above remain unchanged.
_NETWORK_COLLECT_ASSETS = _collect_assets
_NETWORK_READ_ASSETS = _read_assets


def _collect_assets(now, positions, candidates, economic, previous, fetch, *, capital_clock=None):
    import kdd_capital_flow
    result = _NETWORK_COLLECT_ASSETS(now, positions, candidates, economic, previous, fetch)
    earlier = previous.get("flussi_capitale") if isinstance(previous, dict) else None
    result["flussi_capitale"] = kdd_capital_flow.collect(
        now, result, economic, earlier, fetch, clock=capital_clock)
    return result


def _read_assets(raw, owned, candidates, economic, now, *, historical_economics=None,
                 legacy_capital_completed_at=None):
    import kdd_capital_flow
    binding = economic if historical_economics is None else historical_economics
    result = _NETWORK_READ_ASSETS(raw, owned, candidates, binding, now)
    # Keep the original roster readable, but don't attribute fresh
    # network measurements to a project whose binding is no longer current.
    for family in ("posizioni", "candidati"):
        for row, current in zip(result[family], economic[family]):
            if row["progetto_id"] is not None and not _qualified(current.get("identita"), row["token"]):
                row["identita_alla_lettura"] = "NON_VERIFICATO"
                def historical_observation(observation):
                    return (dict(observation, stato="SCADUTO", valori=None)
                            if observation.get("stato") == "OSSERVATO_CON_LIMITI" else observation)
                row["osservazione_nativa"] = historical_observation(row["osservazione_nativa"])
                row["osservazioni_contratti"] = [
                    dict(c, osservazione=historical_observation(c["osservazione"]))
                    for c in row["osservazioni_contratti"]]
    # Old dossiers predate this family; absence is not a zero reading.
    if "flussi_capitale" in raw:
        result["flussi_capitale"] = kdd_capital_flow.at_read(
            raw["flussi_capitale"], result, economic, now,
            legacy_completed_at=legacy_capital_completed_at)
    return result

# KDD-19: economic context from bounded chain and protocol observations.
# Use validated project identity, not symbol matching. A chain aggregate is
# never attributed to a holder or to a protocol token's cash flow.
DEFI_SCHEMA = "kdd-defi-context-v001"
DEFI_SCHEMA_V2 = "kdd-defi-context-v002"
DEFI_CHAINS = {"ethereum":("Ethereum","eth"),"bsc":("BSC","bsc"),
               "near":("Near","near"),"solana":("Solana","solana"),
               "sui":("Sui","sui"),"avalanche":("Avalanche","avax")}
DEFI_PROTOCOLS = {"jupiter-exchange-solana":("jupiter","solana")}
DEFI_QUERY = "excludeTotalDataChart=true&excludeTotalDataChartBreakdown=true"
DEFI_BUDGET = 8
DEFI_DOC = "https://docs.llama.fi/analysts/data-definitions"
DEFI_LIMIT = ("Dati aggregati USD; TVL varia anche per prezzo, fees sono incassi lordi, "
              "revenue non equivale a ricavo del tokenholder. Pool campionati, non profondita eseguibile.")


def _protocol_descriptors():
    import kdd_economics
    out={}
    for token,row in kdd_economics._CURATED.items():
        d=row.get("defi_protocol")
        if not isinstance(d,dict):continue
        if (not re.fullmatch(r"[a-z0-9.-]{1,80}",str(d.get("slug","")))
                or not re.fullmatch(r"[a-z0-9.-]{1,80}",str(d.get("response_slug","")))
                or not isinstance(d.get("id"),str)
                or d.get("gecko_id") not in (row["id"],None)
                or not isinstance(d.get("url"),str) or not d["url"].startswith("https://")
                or not isinstance(d.get("chains"),list) or any(c not in DEFI_CHAINS for c in d["chains"])
                or not isinstance(d.get("metrics"),list)
                or not set(d["metrics"])<={"fees","revenue","tvl","dex","pools"}):continue
        pool=d.get("pool")
        if "pools" in d["metrics"] and (not isinstance(pool,list) or len(pool)!=2
                or pool[0] not in DEFI_CHAINS or not _contract_address(pool[0],pool[1])):continue
        out[row["id"]]=d
    return out


def _defi_targets(rows,version=1):
    chains=set();protocols=set()
    descriptors=_protocol_descriptors() if version==2 else {}
    for family in ("posizioni","candidati"):
        for r in rows.get(family,[]):
            if not isinstance(r,dict):continue
            project=r.get("progetto_id")
            native=NATIVE_IDS.get(project)
            if native and native[0]==r.get("token") and native[1] in DEFI_CHAINS:
                chains.add(native[1])
            if version==1 and project in DEFI_PROTOCOLS:
                protocols.add(project);chains.add(DEFI_PROTOCOLS[project][1])
            elif version==2 and project in descriptors:
                protocols.add(project);chains.update(descriptors[project]["chains"])
            if version==2:
                chains.update(c for c in r.get("reti_possibili",[]) if c in DEFI_CHAINS)
    return sorted(chains),sorted(protocols)


def _metric_targets(rows,version):
    chains,protocols=_defi_targets(rows,version)
    chain_metrics=("tvl","fees","revenue","dex","pools","bridge") if version==1 else ("tvl","fees","revenue","dex","pools","bridge_in","bridge_out")
    descriptors=_protocol_descriptors() if version==2 else {}
    return ([(c,m) for c in chains for m in chain_metrics]+
            [(p,"protocol_"+m) for p in protocols for m in
             (("fees","revenue") if version==1 else descriptors[p]["metrics"])])


def _defi_url(target, metric,version=1):
    if version==2 and metric.startswith("protocol_"):
        d=_protocol_descriptors()[target];slug=d["slug"]
        if metric=="protocol_tvl":return "https://api.llama.fi/protocol/"+slug
        if metric=="protocol_dex":return "https://api.llama.fi/summary/dexs/"+slug+"?"+DEFI_QUERY
        if metric=="protocol_pools":
            chain,address=d["pool"]
            return "https://api.geckoterminal.com/api/v2/networks/"+DEFI_CHAINS[chain][1]+"/tokens/"+address+"/pools?page=1"
        typ="dailyFees" if metric=="protocol_fees" else "dailyRevenue"
        return "https://api.llama.fi/summary/fees/"+slug+"?dataType="+typ+"&"+DEFI_QUERY
    if metric in ("protocol_fees","protocol_revenue"):
        slug,_=DEFI_PROTOCOLS[target]
        typ="dailyFees" if metric=="protocol_fees" else "dailyRevenue"
        return "https://api.llama.fi/summary/fees/"+slug+"?dataType="+typ+"&"+DEFI_QUERY
    name,network=DEFI_CHAINS[target]
    if metric=="tvl":return "https://api.llama.fi/v2/historicalChainTvl/"+name
    if metric=="dex":return "https://api.llama.fi/overview/dexs/"+name+"?"+DEFI_QUERY
    if metric=="pools":return "https://api.geckoterminal.com/api/v2/networks/"+network+"/pools?page=1"
    if metric=="bridge":return "https://bridges.llama.fi/bridgevolume/"+name
    if metric in ("bridge_in","bridge_out"):
        return "https://api.llama.fi/overview/bridges/"+name+"?dataType="+("dailyIncomingVolume" if metric=="bridge_in" else "dailyOutgoingVolume")+"&"+DEFI_QUERY
    if metric in ("fees","revenue"):
        typ="dailyFees" if metric=="fees" else "dailyRevenue"
        return "https://api.llama.fi/overview/fees/"+name+"?"+DEFI_QUERY+"&dataType="+typ
    raise ValueError("unknown metric")


def _defi_tvl(raw, now):
    if not isinstance(raw,list) or not 2<=len(raw)<=10000:raise ValueError("TVL series")
    # Use only closed UTC days; exact seven-day lag, never nearest neighbour.
    end=int(now.timestamp())//86400*86400
    points={}
    for r in raw:
        ts=r.get("date")
        if type(ts) is not int or ts%86400 or ts in points or ts>end+86400:
            raise ValueError("TVL timestamp")
        points[ts]=str(_number(r["tvl"]))
    closed=[t for t in points if t<end]
    if not closed:raise ValueError("TVL without closed day")
    last=max(closed)
    if end-last>3*86400:raise ValueError("TVL too old")
    earlier=last-7*86400
    return {"giorno_utc":dt.datetime.fromtimestamp(last,UTC).date().isoformat(),
            "tvl_usd":points[last],
            "giorno_precedente_utc":dt.datetime.fromtimestamp(earlier,UTC).date().isoformat() if earlier in points else None,
            "tvl_7g_fa_usd":points.get(earlier)}


def _protocol_identity(target,raw,metric):
    d=_protocol_descriptors()[target]
    if (str(raw.get("id"))!=d["id"] or raw.get("gecko_id")!=d["gecko_id"]
            or raw.get("url","").rstrip("/")!=d["url"].rstrip("/")
            or (metric!="protocol_tvl" and raw.get("slug")!=d["response_slug"])):
        raise ValueError("protocol identity")


def _pool_binding(row,network,expected=None):
    if not isinstance(row,dict):raise ValueError("pool binding")
    if row.get("tipo")!="COPPIA_INDICIZZATA":raise ValueError("pool binding")
    tokens=(row.get("base_token"),row.get("quote_token"))
    if any(not isinstance(t,str) or not re.fullmatch(re.escape(network)+r"_[A-Za-z0-9_-]{1,128}",t) for t in tokens) or tokens[0]==tokens[1]:
        raise ValueError("pool tokens")
    if expected is not None and network+"_"+expected not in tokens:raise ValueError("pool token estraneo")
    dex=row.get("dex")
    if not isinstance(dex,str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}",dex):raise ValueError("pool dex")
    return dict(row)


def _defi_parse(target,metric,raw,now,version=1):
    if metric=="protocol_tvl":
        _protocol_identity(target,raw,metric)
        end=int(now.timestamp())//86400*86400
        return _defi_tvl([{"date":r["date"],"tvl":r["totalLiquidityUSD"]}
                          for r in raw["tvl"] if type(r.get("date")) is int and r["date"]<end],now)
    if metric=="tvl":return _defi_tvl(raw,now)
    if metric in ("pools","protocol_pools"):
        expected=None
        if metric=="protocol_pools":
            chain,expected=_protocol_descriptors()[target]["pool"];network=DEFI_CHAINS[chain][1]
        else:network=DEFI_CHAINS[target][1]
        rows=raw["data"]
        if not isinstance(rows,list) or not 1<=len(rows)<=20:raise ValueError("pool page")
        pools=[]
        for r in rows:
            a=r["attributes"];address=a["address"]; ident=r["id"]
            if (r.get("type")!="pool" or not isinstance(address,str) or
                    not re.fullmatch(r"[A-Za-z0-9_-]{1,128}",address)
                    or ident!=network+"_"+address or any(p["id"]==ident for p in pools)):
                raise ValueError("pool identity")
            pool={"id":ident,"riserva_usd":str(_number(a["reserve_in_usd"])),
                  "volume_24h_usd":str(_number(a["volume_usd"]["h24"]))}
            if version==2:
                rel=r.get("relationships") or {}
                pool["composizione"]=_pool_binding({"tipo":"COPPIA_INDICIZZATA",
                    **{k:(rel.get(k,{}).get("data") or {}).get("id") for k in ("base_token","quote_token","dex")}},network,expected)
            pools.append(pool)
        return {"pools":pools}
    if metric=="bridge":
        # Current free endpoint returns HTTP 402; even a 200 must not be
        # interpreted until its schema and transfer direction are verified.
        raise ValueError("bridge schema non attestato")
    if metric.startswith("protocol_") and version==2:
        _protocol_identity(target,raw,metric)
    elif metric.startswith("protocol_"):
        slug,_=DEFI_PROTOCOLS[target]
        if raw.get("gecko_id")!=target or raw.get("slug")!=slug:
            raise ValueError("protocol identity")
    elif raw.get("chain")!=DEFI_CHAINS[target][0]:
        raise ValueError("chain identity")
    fields=("total24h","total7d","total30d","total14dto7d")
    values={k:str(_number(raw[k])) if raw.get(k) is not None else None for k in fields}
    if values["total24h"] is None or values["total7d"] is None:
        raise ValueError("metric unavailable")
    return values


def _defi_view(target,metric,values,now,version=1):
    if metric in ("tvl","protocol_tvl"):
        day=dt.date.fromisoformat(values["giorno_utc"]);current=_number(values["tvl_usd"])
        if not 0<(now.date()-day).days<=3:raise ValueError("closed TVL day")
        prior=values["tvl_7g_fa_usd"];old_day=values["giorno_precedente_utc"]
        if (prior is None)!=(old_day is None):raise ValueError("TVL lag")
        old=_number(prior) if prior is not None else None
        if old is not None and (day-dt.date.fromisoformat(old_day)).days!=7:raise ValueError("TVL lag")
        return dict(values,variazione_7g_pct=str(((current/old-1)*100).quantize(Decimal(".0001"))) if old else None)
    if metric in ("pools","protocol_pools"):
        expected=None
        if metric=="protocol_pools":
            chain,expected=_protocol_descriptors()[target]["pool"];network=DEFI_CHAINS[chain][1]
        else:network=DEFI_CHAINS[target][1]
        rows=values["pools"]
        if not isinstance(rows,list) or not 1<=len(rows)<=20:raise ValueError("pool page")
        ids=set();pools=[]
        for row in rows:
            ident=row["id"]
            if not isinstance(ident,str) or not re.fullmatch(re.escape(network)+r"_[A-Za-z0-9_-]{1,128}",ident) or ident in ids:
                raise ValueError("pool ID")
            ids.add(ident)
            pool={"id":ident,"riserva_usd":str(_number(row["riserva_usd"])),
                  "volume_24h_usd":str(_number(row["volume_24h_usd"]))}
            if version==2:pool["composizione"]=_pool_binding(row["composizione"],network,expected)
            pools.append(pool)
        return {"pools":pools,"n_pool":len(pools),
                "somma_riserve_campione_usd":str(sum(_number(r["riserva_usd"]) for r in pools)),
                "somma_volume_campione_24h_usd":str(sum(_number(r["volume_24h_usd"]) for r in pools)),
                "limite":"Prima pagina pool, non TVL totale della chain o liquidita del token."}
    fields=("total24h","total7d","total30d","total14dto7d")
    if set(values)!=set(fields):raise ValueError("metric fields")
    clean={k:str(_number(values[k])) if values[k] is not None else None for k in fields}
    if clean["total24h"] is None or clean["total7d"] is None:raise ValueError("metric missing")
    prev=_number(clean["total14dto7d"]) if clean["total14dto7d"] is not None else None
    return dict(clean,variazione_7g_su_7g_pct=str(((_number(clean["total7d"])/prev-1)*100).quantize(Decimal(".0001"))) if prev else None)


def defi_collect(now, rows, previous, fetch,version=1):
    chains,protocols=_defi_targets(rows,version)
    previous=previous if isinstance(previous,dict) else {}
    prior=previous.get("prossima_chain")
    chosen=next((c for c in chains if isinstance(prior,str) and c>=prior),chains[0] if chains else None)
    prior_p=previous.get("prossimo_protocollo")
    protocol=next((p for p in protocols if isinstance(prior_p,str) and p>=prior_p),protocols[0] if protocols else None)
    targets=_metric_targets(rows,version)
    offset=0;selected_v2=set()
    if version==2 and targets:
        cursor=previous.get("prossima_metrica")
        offset=next((i for i,k in enumerate(targets) if list(k)==cursor),0)
        selected_v2=set((targets[offset:]+targets[:offset])[:DEFI_BUDGET])
    old={(r.get("target"),r.get("metrica")):r for r in previous.get("righe",[]) if isinstance(r,dict)} if isinstance(previous.get("righe",[]),list) else {}
    output=[];calls=0
    for target,metric in targets:
        url=_defi_url(target,metric,version)
        selected=((target,metric) in selected_v2 if version==2 else
                  target==protocol if metric.startswith("protocol_") else target==chosen)
        row={"target":target,"metrica":metric,"fonte":url,"stato":"RINVIATO_BUDGET","acquisito_utc":None,"valori":None}
        previous_row=old.get((target,metric),{})
        if version==2:
            try:
                when=_timestamp(previous_row["acquisito_utc"])
                if (previous_row["fonte"]==url and previous_row["stato"]=="OSSERVATO"
                        and dt.timedelta(0)<=now-when<=dt.timedelta(minutes=30)):
                    _defi_view(target,metric,previous_row["valori"],when,version)
                    output.append(dict(previous_row,riuso=True))
                    continue
            except (ValueError,TypeError,KeyError,AttributeError,ArithmeticError):pass
        if metric=="bridge" and old.get((target,metric),{}).get("motivo")=="HTTP_402":
            row.update(stato="FONTE_NON_DISPONIBILE",motivo="HTTP_402")
        elif selected:
            calls+=1
            try:
                values=_defi_parse(target,metric,fetch(url),now,version)
                _defi_view(target,metric,values,now,version)
                row.update(stato="OSSERVATO",acquisito_utc=now.isoformat(timespec="seconds"),valori=values)
            except (OSError,ValueError,TypeError,KeyError,AttributeError,ArithmeticError) as exc:
                row.update(stato="FONTE_NON_DISPONIBILE",motivo="HTTP_"+str(exc.code) if hasattr(exc,"code") else type(exc).__name__)
        else:
            last=old.get((target,metric),{})
            try:
                when=_timestamp(last["acquisito_utc"])
                if last["fonte"]==url and last["stato"] in ("OSSERVATO","STORICO_NON_AGGIORNATO") and dt.timedelta(0)<=now-when<=dt.timedelta(days=7):
                    _defi_view(target,metric,last["valori"],when,version)
                    row.update(stato="STORICO_NON_AGGIORNATO",acquisito_utc=last["acquisito_utc"],valori=last["valori"])
            except (ValueError,TypeError,KeyError,AttributeError,ArithmeticError):pass
        output.append(row)
    return {"schema":DEFI_SCHEMA_V2 if version==2 else DEFI_SCHEMA,"righe":output,"richieste":calls,"budget":DEFI_BUDGET,
            **({"prossima_metrica":list(targets[(offset+len(selected_v2))%len(targets)]) if targets else None} if version==2 else {}),
            "prossima_chain":chains[(chains.index(chosen)+1)%len(chains)] if chosen else None,
            "prossimo_protocollo":protocols[(protocols.index(protocol)+1)%len(protocols)] if protocol else None}


def defi_read(raw, rows, now):
    if not isinstance(raw,dict) or raw.get("schema") not in (DEFI_SCHEMA,DEFI_SCHEMA_V2):
        return {"schema":DEFI_SCHEMA,"stato":"NON_ACQUISITO","righe":[]}
    version=2 if raw["schema"]==DEFI_SCHEMA_V2 else 1
    targets=set(_metric_targets(rows,version))
    rr=raw.get("righe")
    if (not isinstance(rr,list) or len(rr)!=len(targets) or type(raw.get("richieste")) is not int
            or not 0<=raw["richieste"]<=DEFI_BUDGET):raise ValueError("DeFi roster/budget")
    out=[];seen=set()
    for r in rr:
        target,metric=r["target"],r["metrica"];key=(target,metric)
        if key not in targets or key in seen or r["fonte"]!=_defi_url(*key,version):raise ValueError("DeFi identity")
        seen.add(key)
        state=r["stato"];values=r["valori"];observed=r["acquisito_utc"]
        item={"target":target,"metrica":metric,"fonte":r["fonte"],"stato":state,
              "acquisito_utc":observed,"valori":None}
        if state in ("OSSERVATO","STORICO_NON_AGGIORNATO"):
            when=_timestamp(observed)
            if when>now:raise ValueError("future DeFi observation")
            if metric=="bridge":raise ValueError("bridge schema unsupported")
            view=_defi_view(target,metric,values,when,version)
            fresh=state=="OSSERVATO" and now-when<=dt.timedelta(minutes=30)
            item.update(stato="OSSERVATO_CON_LIMITI" if fresh else "STORICO_NON_AGGIORNATO",
                        valori=view if fresh else None,
                        periodo_storico_utc=observed if not fresh else None)
            if version==2 and not fresh:item["valori_storici"]=view
            if metric in ("bridge_in","bridge_out"):
                item["limite"]="Volume USD riportato dai bridge coperti, direzione rispetto alla chain; non flusso netto o acquisto del token."
        elif state in ("RINVIATO_BUDGET","FONTE_NON_DISPONIBILE"):
            if observed is not None or values is not None:raise ValueError("invented DeFi measurement")
            item["motivo"]=r.get("motivo")
        else:raise ValueError("unknown DeFi state")
        out.append(item)
    bindings=[]
    for family in ("posizioni","candidati"):
        for r in rows.get(family,[]):
            c,p=_defi_targets({family:[r]},version)
            expired = r.get("identita_alla_lettura") == "NON_VERIFICATO"
            if expired:
                c,p=[],[]
            bindings.append({"gruppo":family,"token":r.get("token"),
                             "progetto_id":r.get("progetto_id"),"chain_contesto":c,
                             "protocollo_contesto":p,
                             "limite":("Identita storica: attribuzione economica corrente non verificata."
                                       if expired else "Contesto di rete/protocollo, non ricavo del possessore.")})
    return {"schema":raw["schema"],"stato":"EVIDENZE_CON_LIMITI","righe":out,
            "associazioni_asset":bindings,
            "richieste":raw["richieste"],"budget":DEFI_BUDGET,
            "metodologia":DEFI_DOC,"limite":DEFI_LIMIT,
            "ipotesi":"Crescita di utilizzo e incassi puo sostenere la tesi economica del protocollo.",
            "controipotesi":"Prezzi, incentivi, duplicazioni e ripartizione dei ricavi possono spiegare il dato senza domanda del token.",
            "riesame":"Confrontare periodi omogenei e meccanismo di cattura del valore, non sommare famiglie."}

"""KDD-18/20/21: primary-source observations inside the existing economic dossier.

Only public, bounded GETs. Source associations are project-specific catalog DATA,
not ticker searches. Collection and read-time validation have separate contracts.
No source here proves an unlock was sold, a proposal adopted, or a market move caused.
"""
from __future__ import annotations

import csv
import hashlib
import calendar
import datetime as dt
import io
import json
import math
import re
from html.parser import HTMLParser
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urlparse
import xml.etree.ElementTree as ET

SCHEMA = "kdd-primary-economic-followup-v001"
UTC = dt.timezone.utc
MAX_GOVERNANCE_CALLS = 2
MAX_MACRO_CALLS = 1
MAX_SCHEDULE_CALLS = 1
MAX_SECURITY_CALLS = 1
MAX_ISSUE_CALLS = 1
# Kraken REST AssetPairs documented market states, not an arbitrary label
# or a token listing/delisting announcement.
KRAKEN_PAIR_STATES = frozenset((
    "online", "cancel_only", "post_only", "limit_only", "reduce_only",
    "maintenance"))
MAX_EMISSION_CALLS = 1
MAX_STATUS_CALLS = 1
FINANCIAL_FEEDS = (
    ("ETF_BTC_FARSIDE","https://farside.co.uk/btc/","ETF_AGGREGATO"),
    ("ETF_ETH_FARSIDE","https://farside.co.uk/eth/","ETF_AGGREGATO"),
    ("STABLECOIN_LLAMA","https://stablecoins.llama.fi/stablecoinchains","SUPPLY_STABLECOIN_AGGREGATO"),
)
KRAKEN_STATUS_FEEDS = (
    ("INCIDENTI","https://status.kraken.com/api/v2/incidents.json","incidents"),
    ("MANUTENZIONI","https://status.kraken.com/api/v2/scheduled-maintenances.json","scheduled_maintenances"),
)
# KDD-21: first-party machine-readable releases, sharing the existing ONE
# extra-source GET with Statuspage / Farside / DeFiLlama. No separate poller.
MACRO_RELEASE_FEEDS=(
    ("FED_MONETARY_RSS","https://www.federalreserve.gov/feeds/press_monetary.xml",
     "POLITICA_MONETARIA_USA"),
    ("EU_COUNCIL_RSS","https://www.consilium.europa.eu/en/rss/pressreleases.ashx",
     "PROVVEDIMENTI_GEOPOLITICI_UE"),
)
UK_MACRO_RELEASE_FEED=("UK_SANCTIONS_NEWS",
    "https://www.gov.uk/api/search.json?filter_content_store_document_type=news_story&q=sanctions&order=-public_timestamp&count=10",
    "PROVVEDIMENTI_GEOPOLITICI_UK")

def _uk_sanctions_title(title):
    low=title.lower()
    return ("sanction" in low and any(w in low for w in
        ("target","impos","announce","restrict","lift","remove","extend","designat","regime","package","round","trade","financial","export")))

def _uk_macro_news(raw,now):
    try:
        x=json.loads(raw);rows=x["results"]
        if not isinstance(rows,list) or len(rows)>10:return None
        seen=set();out=[]
        for r in rows:
            title=r["title"];path=r["link"];published=_time(r["public_timestamp"])
            if (not isinstance(title,str) or not _uk_sanctions_title(title)
                    or not isinstance(path,str) or not re.fullmatch(r"/government/news/[a-z0-9-]+",path)
                    or not published or published>now+dt.timedelta(minutes=2)
                    or now-published>dt.timedelta(days=45) or path in seen):continue
            seen.add(path)
            out.append({"tipo":"UK_COMUNICATO_SANZIONI","categoria":UK_MACRO_RELEASE_FEED[2],
                "titolo":title[:260],"fonte":"https://www.gov.uk"+path,"pubblicato_utc":_iso(published),
                "aggiornato_fonte_utc":None,"precisione_pubblicazione":"PUBLIC_TIMESTAMP_GOVUK",
                "efficacia_confermata_utc":None,"efficacia_programmata_utc":None,
                "stato_fatto":"PUBBLICAZIONE_UFFICIALE","impatto_mercato":"NON_ATTESTATO",
                "limite":"Data public_timestamp del catalogo GOV.UK; titolo non dimostra efficacia, destinatari o effetti."})
        return sorted(out,key=lambda r:(r["pubblicato_utc"],r["fonte"]),reverse=True)[:MAX_MACRO_RELEASE_ITEMS]
    except (ValueError,TypeError,KeyError,AttributeError):return None

MAX_MACRO_RELEASE_ITEMS=5

MAX_SAMPLES = 96
ECON_SCHEDULE_SCHEMA = "kdd-official-token-schedule-v001"
SUI_CIRCULATION = "https://sui-circulation.suiexplorer.com/api/sui_circulation"
SUI_SCHEDULE_HOME = "https://www.sui.io/token-schedule"
SOLANA_RPC = "https://api.mainnet.solana.com"
SOLANA_GOVERNOR_DOC = "https://solana.com/docs/rpc/http/getinflationgovernor"
BNB_BURN_DOC = "https://www.bnbchain.org/en/what-is-bnb"
XRP_ESCROW_DOC = "https://xrpl.org/docs/introduction/what-is-xrp"
SUPPLY_POLICY_DOCUMENTS = (BNB_BURN_DOC, XRP_ESCROW_DOC)
MONTHLY_FORMAT = "official-monthly-circulation-v001"
STRK_UNLOCK_FORMAT = "starknet-primary-unlock-mdx-v001"
STRK_REPO = "starknet-io/starknet-docs"
STRK_PATH = "learn/protocol/strk.mdx"
STRK_URL = "https://raw.githubusercontent.com/starknet-io/starknet-docs/main/learn/protocol/strk.mdx"
STRK_HOME = "https://docs.starknet.io/learn/protocol/strk"
ARB_VESTING_FORMAT = "arbitrum-primary-vesting-mdx-v001"
ARB_VESTING_REPO = "ArbitrumFoundation/docs"
ARB_VESTING_PATH = "content/docs/airdrop-eligibility-distribution.mdx"
ARB_VESTING_URL = ("https://raw.githubusercontent.com/"+ARB_VESTING_REPO+
                   "/main/"+ARB_VESTING_PATH)
ARB_VESTING_HOME = "https://docs.arbitrum.foundation/airdrop-eligibility-distribution"
MACRO_SERIES = (
    ("USD_EUR", "EXR", "D.USD.EUR.SP00.A", "USD per EUR", 8),
    ("EA_HICP", "HICP", "M.U2.N.000000.4D0.ANR", "variazione percentuale a/a", 65),
    ("ECB_DEPOSIT_RATE", "FM", "D.U2.EUR.4F.KR.DFR.LEV", "percentuale annua", 8),
    ("ECB_MAIN_REFI_RATE", "FM", "D.U2.EUR.4F.KR.MRR_FR.LEV", "percentuale annua", 8),
    ("EA_M3_GROWTH", "BSI", "M.U2.Y.V.M30.X.I.U2.2300.Z01.A", "variazione percentuale a/a", 65),
    ("CFTC_BTC_TFF", "CFTC", "BTC_CME_133741", "contratti futures CME Bitcoin (5 BTC/contratto)", 21),
    ("CFTC_ETH_TFF", "CFTC", "ETH_CME_146021", "contratti futures CME Ether (50 Index Points)", 21),
)
US_MACRO_SERIES = (
    ("US_CPI_NSA","FRED","CPIAUCNS","indice CPI non destagionalizzato, 1982-84=100",65),
    ("US_FEDFUNDS","FRED","FEDFUNDS","percentuale annua, media mensile effective federal funds",65),
    ("US_FED_ASSETS","FRED","WALCL","milioni USD, attivo Federal Reserve",15),
    ("US_DOLLAR_BROAD","FRED","DTWEXBGS","indice dollaro broad, Jan 2006=100",14),
    ("US_TREASURY_10Y","FRED","DGS10","percentuale annua, Treasury constant maturity",10),
)
ISSUE_LABELS = {"governance","security","tokenomics","protocol","upgrade",
                "migration","breaking-change","deprecation"}
GITHUB = "https://api.github.com/repos/"
ECB = "https://data-api.ecb.europa.eu/service/data/"
CFTC_BTC_TFF_URL = "https://www.cftc.gov/dea/newcot/FinFutWk.txt"
CFTC_BTC_CONTRACT = "BITCOIN - CHICAGO MERCANTILE EXCHANGE"
CFTC_BTC_MARKET_CODE = "133741"
CFTC_ETH_CONTRACT = "ETHER CASH SETTLED - CHICAGO MERCANTILE EXCHANGE"
CFTC_ETH_MARKET_CODE = "146021"
CFTC_KNOWN = {
    "CFTC_BTC_TFF": (CFTC_BTC_CONTRACT, CFTC_BTC_MARKET_CODE,
                     "(5 Bitcoins)", "5 BTC", "BTC_CME_133741"),
    "CFTC_ETH_TFF": (CFTC_ETH_CONTRACT, CFTC_ETH_MARKET_CODE,
                     "(50 Index Points)", "50 Index Points", "ETH_CME_146021")
}
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
PATH = re.compile(r"[A-Za-z0-9_.\-/]+\Z")
SHA_OR_REF = re.compile(r"[A-Za-z0-9_.-]{1,80}\Z")
COIN = re.compile(r"[a-z0-9-]{2,120}\Z")


def _time(value):
    import kdd_economics as econ
    return econ.stamp(value)


def _utc(moment):
    if not isinstance(moment, dt.datetime) or moment.tzinfo is None:
        raise ValueError("UTC timestamp required")
    return moment.astimezone(UTC)


def _iso(moment):
    return _utc(moment).isoformat(timespec="seconds")


def _catalog_source(identity):
    import kdd_economics as econ
    if not isinstance(identity, dict) or identity.get("stato") != "IDENTITA_VERIFICATA_DA_CATALOGO":
        return {}
    if identity.get("metodo") != "REGISTRO_CURATO":
        return {}
    token = econ.canonical_token(identity.get("token"))
    known = econ.PROJECTS.get(token)
    if not known or known[:2] != (identity.get("coingecko_id"), identity.get("progetto")):
        return {}
    return econ._CURATED.get(token, {})


def _roster(items):
    found = {}
    for group in ("posizioni", "candidati", "richiesti"):
        for row in items.get(group, []):
            if not isinstance(row, dict):
                continue
            identity = row.get("identita")
            if not isinstance(identity, dict):
                continue
            verified = identity.get("stato") == "IDENTITA_VERIFICATA_DA_CATALOGO"
            # At the second GPT read pass a once-proven dynamically matched
            # project may be expired. Keep the *historical* roster identity to
            # validate its old empty-source entry; do not re-authorize its data.
            expired = (identity.get("stato") == "NON_VERIFICATO"
                       and identity.get("motivo") == "ATTESTAZIONE_IDENTITA_SCADUTA"
                       and identity.get("metodo") == "KRAKEN_COINGECKO_MARKET"
                       and isinstance(identity.get("prova_mercato"), dict))
            if not (verified or expired):
                continue
            pid = identity.get("coingecko_id")
            if not isinstance(pid, str) or not COIN.fullmatch(pid):
                continue
            if pid not in found:
                found[pid] = {"progetto_id": pid, "progetto": identity.get("progetto"),
                              "token": identity.get("token"), "source": _catalog_source(identity),
                              "rows": []}
            found[pid]["rows"].append(row)
    return dict(sorted(found.items()))


def _source_repo(descriptor):
    repo = descriptor.get("governance_repository") if isinstance(descriptor, dict) else None
    return repo if isinstance(repo, str) and REPO.fullmatch(repo) else None


def _issue_repo(descriptor):
    repo=descriptor.get("repository") if isinstance(descriptor,dict) else None
    return repo if isinstance(repo,str) and REPO.fullmatch(repo) else None


def _labelled_issues(payload, repo, now):
    """Project/client repository issues are notices, not confirmed upgrades."""
    if not isinstance(payload,list) or len(payload)>30: return None
    out=[]
    for raw in payload[:12]:
        if not isinstance(raw,dict): return None
        if "pull_request" in raw: continue
        num=raw.get("number")
        created=_time(raw.get("created_at"))
        updated=_time(raw.get("updated_at"))
        expected="https://github.com/"+repo+"/issues/"+str(num)
        if (type(num) is not int or num<=0 or raw.get("html_url")!=expected
                or not created or created>now+dt.timedelta(minutes=2)
                or not updated or updated<created):
            return None
        labels=raw.get("labels") or []
        if not isinstance(labels,list): return None
        matches=sorted({tag["name"].lower() for tag in labels
                        if isinstance(tag,dict) and isinstance(tag.get("name"),str)}
                        & ISSUE_LABELS)
        if not matches: continue
        title=raw.get("title")
        if not isinstance(title,str) or not title.strip(): return None
        out.append({"id":str(num),"tipo":"ISSUE_ETICHETTATA_REPOSITORY",
                    "emittente":repo,"fonte":expected,
                    "titolo":title.strip()[:220],"categorie":matches,
                    "pubblicato_utc":_iso(created),"aggiornato_fonte_utc":_iso(updated),
                    "evento_utc":None,"stato":"PUBBLICATO_DA_VERIFICARE",
                    "esito_proposta":"NON_ATTESTATO",
                    "limite":"Issue ufficiale: etichetta non attesta delibera, exploit riuscito, upgrade attivato o conseguenze sul prezzo"})
    return out[:8]


def _security_repo(descriptor):
    if not isinstance(descriptor,dict): return None
    repo=descriptor.get("security_repository") or descriptor.get("repository")
    return repo if isinstance(repo,str) and REPO.fullmatch(repo) else None


def _security_events(payload, repo, now):
    """Authentic public repository advisories, not a claim of token compromise."""
    if not isinstance(payload,list) or len(payload)>25: return None
    rows=[]
    for source in payload[:5]:
        if not isinstance(source,dict): return None
        uid=source.get("ghsa_id")
        if not isinstance(uid,str) or not re.fullmatch(r"GHSA-[a-z0-9]{4}-[a-z0-9]{4}-[a-z0-9]{4}",uid):
            return None
        url="https://github.com/"+repo+"/security/advisories/"+uid
        published=_time(source.get("published_at"))
        withdrawn=_time(source.get("withdrawn_at"))
        if (source.get("html_url")!=url or published is None
                or published>now+dt.timedelta(minutes=2)
                or (withdrawn and withdrawn<published)):
            return None
        if source.get("state")!="published": continue
        summary=source.get("summary")
        if not isinstance(summary,str) or not summary.strip(): return None
        rows.append({"id":uid,"fonte":url,"emittente":repo,
                     "tipo":"AVVISO_REPOSITORY","titolo":summary.strip()[:200],
                     "pubblicato_utc":_iso(published),
                     "ritirato_utc":_iso(withdrawn) if withdrawn else None,
                     "stato":"RITIRATO" if withdrawn else "PUBBLICATO",
                     "impatto_sul_token":"NON_ATTESTATO",
                     "limite":"Advisory del repository: non prova effetto sul token, fondi o prezzo"})
    return rows


def _solana_governor(payload, now):
    """Official current inflation parameters. Not a vesting/unlock calendar."""
    obj=payload.get("result") if isinstance(payload,dict) else None
    if not isinstance(obj,dict) or payload.get("error") is not None:
        return None
    keys=("initial","taper","terminal","foundation","foundationTerm")
    if any(type(obj.get(k)) not in (int,float) or not math.isfinite(obj[k]) or obj[k]<0
           for k in keys):
        return None
    if any(obj[k]>1 for k in keys[:4]) or obj["foundationTerm"]>1000:
        return None
    return {"stato":"OSSERVATO","tipo":"PARAMETRI_EMISSIONE_SOLANA",
            "fonte":SOLANA_RPC,"documentazione":SOLANA_GOVERNOR_DOC,
            "pubblicato_utc":None,"acquisito_utc":_iso(now),
            "unita":"FRAZIONE_ANNUA","valori":{k:obj[k] for k in keys},
            "stato_unlock":"NON_ATTESTATO","vendita":"NON_ATTESTATA",
            "limite":"RPC inflazione Solana attuale: parametri di emissione, non calendario unlock, quantità emessa o vendite"}


def _emission_descriptor(descriptor):
    if not isinstance(descriptor,dict): return None
    return {"SOLANA_RPC_GOVERNOR":SOLANA_RPC,
            "BNB_AUTO_BURN_DOCUMENT":BNB_BURN_DOC,
            "XRP_ESCROW_HISTORY_DOCUMENT":XRP_ESCROW_DOC}.get(descriptor.get("emission_primary"))


class _PolicyText(HTMLParser):
    """Visible text only; reject script/style as source claims."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts=[]
        self.hidden=0
    def handle_starttag(self,tag,attrs):
        if tag in ("script","style","template","noscript"):
            self.hidden+=1
    def handle_endtag(self,tag):
        if tag in ("script","style","template","noscript") and self.hidden:
            self.hidden-=1
    def handle_data(self,data):
        if not self.hidden:
            self.parts.append(data)


def _policy_document(raw, url, now, digest):
    """Narrow official-document formats; no invented current on-chain facts.

    A digest identifies the declared HTTP body, not an independently verified
    signature. Store bounded matched text to rederive quantities at read time.
    """
    if not isinstance(raw,str) or len(raw)>1_000_000 or url not in SUPPLY_POLICY_DOCUMENTS:
        return None
    if not isinstance(digest,str) or not re.fullmatch(r"[a-f0-9]{64}",digest):
        return None
    parser=_PolicyText()
    try:
        parser.feed(raw)
        parser.close()
    except Exception:
        return None
    txt=" ".join(" ".join(parser.parts).split())
    if url==BNB_BURN_DOC:
        matches=list(re.finditer(r"BNB adopts an Auto-Burn system to reduce its total supply to ([0-9,]+) BNB\.",txt))
        if not matches or len({m[1] for m in matches})!=1:
            return None
        m=matches[0]
        if not re.fullmatch(r"[1-9][0-9]{0,2}(?:,[0-9]{3})+",m[1]):
            return None
        target=int(m[1].replace(",",""))
        if not 0<target<=1_000_000_000:
            return None
        values={"obiettivo_supply_totale_token":target}
        fragment=m[0]
        kind="POLITICA_BURN_BNB"
        doc_state="OBIETTIVO_DOCUMENTATO_NON_BURN_ESEGUITO"
        limit="Obiettivo di riduzione della supply totale tramite Auto-Burn, non quantità bruciata, emissione futura o data di esecuzione"
    else:
        genesis=list(re.finditer(r"At the time of its creation, there were ([0-9]+) billion XRP\.",txt))
        locked=list(re.finditer(r"In (20[0-9]{2}), the company placed ([0-9]+) billion XRP in escrow",txt))
        if (not genesis or not locked or len({m[1] for m in genesis})!=1
                or len({(m[1],m[2]) for m in locked})!=1):
            return None
        g,e=genesis[0],locked[0]
        initial,escrow,year=int(g[1])*10**9,int(e[2])*10**9,int(e[1])
        if not 0<escrow<=initial<=10**12 or not 2012<=year<=now.year:
            return None
        values={"supply_genesi_token":initial,"escrow_storico_token":escrow,"anno_escrow":year}
        fragment=g[0]+" "+e[0]
        kind="ESCROW_STORICO_XRP"
        doc_state="STORIA_GENESI_E_ESCROW_NON_SALDO_ATTUALE"
        limit="XRP già creati e vincolati storicamente; nessun saldo escrow attuale, calendario futuro, nuova emissione, circolazione o vendita attestati"
    return {"stato":"OSSERVATO","tipo":kind,"fonte":url,
            "acquisito_utc":_iso(now),"pubblicato_utc":None,"unita":"TOKEN",
            "valori":values,"estratto_documento":fragment,"sha256_documento":digest,
            "stato_documento":doc_state,"stato_unlock":"NON_ATTESTATO",
            "vendita":"NON_ATTESTATA","limite":limit}


def _policy_document_valid(row, url, moment):
    # Reparse the exact bounded extract; the HTTP body itself is not retained.
    fragment=row.get("estratto_documento")
    if not isinstance(fragment,str) or len(fragment)>500:
        return False
    expected=_policy_document(fragment,url,moment,row.get("sha256_documento"))
    return bool(expected and set(row)<=set(expected)|{"progetto_id","stato_alla_lettura"}
                and all(row.get(k)==v for k,v in expected.items() if k!="stato"))


def _schedule_descriptor(descriptor):
    raw = descriptor.get("official_schedule") if isinstance(descriptor, dict) else None
    if not isinstance(raw, dict):
        return None
    if (raw.get("format") == STRK_UNLOCK_FORMAT
            and raw.get("repository")==STRK_REPO and raw.get("path")==STRK_PATH
            and raw.get("ref")=="main" and raw.get("homepage")==STRK_HOME):
        return dict(raw)
    if (raw.get("format") == ARB_VESTING_FORMAT
            and raw.get("repository")==ARB_VESTING_REPO
            and raw.get("path")==ARB_VESTING_PATH
            and raw.get("ref")=="main"
            and raw.get("homepage")==ARB_VESTING_HOME):
        return dict(raw)
    if (raw.get("format") == MONTHLY_FORMAT and raw.get("url") == SUI_CIRCULATION
            and raw.get("homepage") == SUI_SCHEDULE_HOME
            and type(raw.get("max_supply_token")) is int
            and raw["max_supply_token"] == 10_000_000_000):
        return dict(raw)
    repo, path, ref = raw.get("repository"), raw.get("path"), raw.get("ref")
    if (not isinstance(repo, str) or not REPO.fullmatch(repo)
            or not isinstance(path, str) or not PATH.fullmatch(path)
            or ".." in path.split("/") or path.startswith("/")
            or not isinstance(ref, str) or not SHA_OR_REF.fullmatch(ref)):
        return None
    return {"format":"repository-json-v001","repository": repo, "path": path, "ref": ref}


def _fetch(fetch, url, *, json_data=True, digest_out=None):
    try:
        raw = fetch(url)
        if not isinstance(raw, bytes) or len(raw) > 1_000_000:
            return None, "RISPOSTA_NON_CONFORME"
        # Record ORIGINAL HTTP bytes before UTF-8-sig removes any BOM.
        if isinstance(digest_out,dict):
            digest_out["sha256"]=hashlib.sha256(raw).hexdigest()
        if json_data:
            result = json.loads(raw.decode("utf-8"))
            return result, None
        return raw.decode("utf-8-sig"), None
    except Exception as exc:
        return None, "FONTE_" + (("RATE_LIMIT" if getattr(exc, "code", None) == 429
                                   else "HTTP_" + str(exc.code))
                                  if getattr(exc, "code", None) in (403, 404, 429, 500, 502, 503)
                                  else type(exc).__name__)



def _rss_descriptor(descriptor):
    raw=descriptor.get("project_rss") if isinstance(descriptor,dict) else None
    if not isinstance(raw,dict) or raw.get("tipo") not in ("COMUNICATI_PROGETTO","FORUM_GOVERNANCE"):return None
    try:
        u=urlparse(raw["url"])
        if u.scheme!="https" or not u.hostname or u.username or u.password or u.port or u.query or u.fragment:return None
    except (ValueError,TypeError,KeyError):return None
    return raw


def _project_rss_id(link, descriptor):
    u=urlparse(link);base=urlparse(descriptor["url"])
    if u.scheme!="https" or u.hostname!=base.hostname or u.username or u.password or u.port or u.query or u.fragment:
        raise ValueError("Origine RSS")
    if descriptor["tipo"]=="FORUM_GOVERNANCE":
        m=re.fullmatch(r"/t/[^/]+/([1-9][0-9]*)/?",u.path)
        if not m:raise ValueError("Topic RSS")
        return u.hostname+":topic:"+m[1]
    if not re.fullmatch(r"/[a-zA-Z0-9_-]+/?",u.path):raise ValueError("Comunicato RSS")
    return u.hostname+":"+u.path.rstrip("/")


def _project_rss_events(raw,descriptor,now):
    if not isinstance(raw,str) or len(raw)>1_000_000 or "<!DOCTYPE" in raw.upper() or "<!ENTITY" in raw.upper():
        raise ValueError("RSS")
    root=ET.fromstring(raw);channel=root.find("channel")
    if root.tag!="rss" or root.get("version")!="2.0" or channel is None:raise ValueError("RSS schema")
    rows=channel.findall("item")
    if not 1<=len(rows)<=100:raise ValueError("RSS rows")
    out=[];seen=set()
    for r in rows:
        try:
            title=" ".join((r.findtext("title") or "").split())[:350]
            link=r.findtext("link")
            uid=_project_rss_id(link,descriptor)
            published=parsedate_to_datetime(r.findtext("pubDate"))
            if not title or published.tzinfo is None or published>now+dt.timedelta(minutes=2) or uid in seen:continue
            category=" ".join((r.findtext("category") or "").split())[:100]
            content=ET.tostring(r,encoding="utf-8")
            out.append({"id":uid,"fonte":link,"titolo":title,"categoria":category,
                "pubblicato_utc":_iso(published.astimezone(UTC)),"tipo":descriptor["tipo"],
                "sha256_item":hashlib.sha256(content).hexdigest(),
                "decisione_utc":None,"efficacia_programmata_utc":None,"efficacia_confermata_utc":None,
                "stato_fatto":"PUBBLICAZIONE_DI_PROGETTO" if descriptor["tipo"]=="COMUNICATI_PROGETTO" else "DISCUSSIONE_NON_DECISIONE"})
            seen.add(uid)
        except (ValueError,TypeError,AttributeError,OverflowError):continue
    return sorted(out,key=lambda r:(r["pubblicato_utc"],r["id"]),reverse=True)[:12]


def _project_rss_read(rows,roster,now):
    expected={p:_rss_descriptor(r["source"]) for p,r in roster.items() if _rss_descriptor(r["source"])}
    if not isinstance(rows,list) or len(rows)!=len(expected):raise ValueError("Roster RSS")
    out=[];seen=set()
    for row in rows:
        pid=row["progetto_id"];desc=expected.get(pid)
        if not desc or pid in seen or row.get("fonte")!=desc["url"] or row.get("tipo")!=desc["tipo"]:
            raise ValueError("Fonte progetto RSS")
        seen.add(pid);events=row["eventi"];state=row["stato"]
        acquired=_time(row.get("acquisito_utc"))
        if not isinstance(events,list) or len(events)>12:raise ValueError("RSS events")
        if state in ("OSSERVATO","STORICO_NON_AGGIORNATO"):
            if not acquired or acquired>now+dt.timedelta(minutes=2) or not re.fullmatch(r"[a-f0-9]{64}",str(row.get("sha256_feed_originale",""))):
                raise ValueError("Acquisizione RSS")
        elif state in ("RINVIATO_BUDGET","NON_ACQUISITO_FUORI_REFRESH","RINVIATO_RATE_LIMIT_HTTP_429","FONTE_NON_DISPONIBILE"):
            if events or acquired is not None:raise ValueError("RSS senza acquisizione")
        else:raise ValueError("Stato RSS")
        ids=set()
        for e in events:
            published=_time(e.get("pubblicato_utc"))
            if (e.get("id")!=_project_rss_id(e["fonte"],desc) or e["id"] in ids
                    or not published or published>acquired+dt.timedelta(minutes=2)
                    or e.get("tipo")!=desc["tipo"] or not isinstance(e.get("titolo"),str)
                    or not 1<=len(e["titolo"])<=350
                    or e.get("stato_fatto")!=("PUBBLICAZIONE_DI_PROGETTO" if desc["tipo"]=="COMUNICATI_PROGETTO" else "DISCUSSIONE_NON_DECISIONE")
                    or not re.fullmatch(r"[a-f0-9]{64}",str(e.get("sha256_item","")))
                    or any(e.get(k) is not None for k in ("decisione_utc","efficacia_programmata_utc","efficacia_confermata_utc"))):
                raise ValueError("Evento RSS alterato")
            ids.add(e["id"])
        changes=row.get("confronto",[])
        if not isinstance(changes,list) or len(changes)>12:raise ValueError("Revisioni RSS")
        for rev in changes:
            matching=next((e for e in events if e["id"]==rev.get("id")),None)
            if (not matching or rev.get("dopo")!=matching["sha256_item"] or rev.get("prima")==rev.get("dopo")
                    or not re.fullmatch(r"[a-f0-9]{64}",str(rev.get("prima","")))
                    or not _time(rev.get("acquisito_prima_utc")) or _time(rev["acquisito_prima_utc"])>acquired):
                raise ValueError("Revisione RSS non attestata")
        out.append(dict(row,stato_alla_lettura=("OSSERVATO" if state=="OSSERVATO" and acquired and now-acquired<=dt.timedelta(days=2)
                   else "STORICO_NON_AGGIORNATO" if acquired else state),
                   limite="Feed del progetto, non prova dell'identita dell'autore, voto, efficacia o impatto. Hash originale dichiarato dal produttore."))
    return out


def _collect_project_rss(roster,old,selected,fetch,now,paused):
    prior={r["progetto_id"]:r for r in old.get("comunicazioni_progetto",[]) if isinstance(r,dict) and r.get("progetto_id")}
    rows=[];calls=0
    for p,r in roster.items():
        desc=_rss_descriptor(r["source"])
        if not desc:continue
        row={"progetto_id":p,"fonte":desc["url"],"tipo":desc["tipo"],"stato":"RINVIATO_BUDGET",
             "eventi":[],"confronto":[],"acquisito_utc":None}
        before=prior.get(p)
        if before:
            try:before=_project_rss_read([before],{p:r},now)[0]
            except (ValueError,TypeError,KeyError,AttributeError):before=None
        if p in selected:
            calls+=1;dig={};data,error=_fetch(fetch,desc["url"],json_data=False,digest_out=dig)
            try:
                if error:raise ValueError(error)
                events=_project_rss_events(data,desc,now)
                earlier={e["id"]:e for e in (before or {}).get("eventi",[])}
                changes=[{"id":e["id"],"prima":earlier[e["id"]]["sha256_item"],"dopo":e["sha256_item"],
                          "acquisito_prima_utc":before["acquisito_utc"]} for e in events
                         if e["id"] in earlier and e["sha256_item"]!=earlier[e["id"]]["sha256_item"]]
                row.update(stato="OSSERVATO",eventi=events,confronto=changes,acquisito_utc=_iso(now),sha256_feed_originale=dig["sha256"])
            except (ValueError,TypeError,KeyError,ET.ParseError,AttributeError):
                row.update(stato="FONTE_NON_DISPONIBILE",errore=error or "RSS_NON_CONFORME")
        if row["stato"]!="OSSERVATO" and before and before.get("acquisito_utc"):
            try:
                checked=_project_rss_read([before],{p:r},now)[0]
                if now-_time(checked["acquisito_utc"])<=dt.timedelta(days=30):
                    row=dict(before,stato="STORICO_NON_AGGIORNATO",confronto=[])
            except (ValueError,TypeError,KeyError,AttributeError):pass
        if row["stato"]=="RINVIATO_BUDGET" and paused:row["stato"]=paused
        rows.append(row)
    return rows,calls


def _governance(payload, repo, acquired):
    """A documentation PR is NOT proof of protocol approval or implementation."""
    if not isinstance(payload, list) or len(payload) > 20:
        return None
    out = []
    for row in payload[:6]:
        if not isinstance(row, dict):
            return None
        number, title = row.get("number"), row.get("title")
        created, updated, merged = (_time(row.get("created_at")),
                                    _time(row.get("updated_at")), _time(row.get("merged_at")))
        expected = "https://github.com/" + repo + "/pull/" + str(number)
        base = row.get("base") or {}
        repository = base.get("repo") or {} if isinstance(base, dict) else {}
        if (type(number) is not int or number <= 0 or not isinstance(title, str)
                or not title.strip() or row.get("html_url") != expected
                or repository.get("full_name") != repo or not created or not updated
                or updated < created or (merged and merged < created)
                or created > acquired + dt.timedelta(minutes=2)):
            return None
        out.append({
            "id": str(number), "titolo": title.strip()[:220], "fonte": expected,
            "emittente": repo, "tipo": "PROPOSTA_DOCUMENTALE",
            "creato_utc": _iso(created), "pubblicato_utc": _iso(created),
            "aggiornato_fonte_utc": _iso(updated),
            "evento_utc": _iso(merged) if merged else None,
            "conosciuto_utc": _iso(acquired),
            "stato_documento": "INCORPORATO_NEL_REPO" if merged else
                              "PROPOSTO_O_NON_INTEGRATO",
            "stato_decisione_rete": "NON_ATTESTATO",
            "limite": "PR di documentazione: merge NON prova attivazione, voto o effetto di prezzo",
        })
    return out


def _series_url(series):
    _, flow, key, _, _ = series
    if flow=="FRED":return "https://fred.stlouisfed.org/graph/fredgraph.csv?id="+key+"&cosd=2025-01-01"
    if flow=="CFTC" and key in ("BTC_CME_133741","ETH_CME_146021"):
        return CFTC_BTC_TFF_URL
    return ECB + flow + "/" + key + "?format=csvdata&lastNObservations=2"




class _FlowTable(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows=[];self.row=None;self.cell=None
    def handle_starttag(self,tag,attrs):
        if tag=="tr":self.row=[]
        elif tag in ("td","th") and self.row is not None:self.cell=[]
    def handle_data(self,value):
        if self.cell is not None:self.cell.append(value)
    def handle_endtag(self,tag):
        if tag in ("td","th") and self.cell is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell=None
        elif tag=="tr" and self.row is not None:
            if len(self.row)>1:self.rows.append(self.row)
            self.row=None

def _etf_farside(raw,feed,now):
    if not isinstance(raw,str) or len(raw)>950000:
        return None
    h=_FlowTable()
    try:h.feed(raw)
    except (ValueError,TypeError):return None
    days=[]
    for cells in h.rows:
        if len(cells)<6:continue
        try:date=dt.datetime.strptime(cells[0],"%d %b %Y").date()
        except ValueError:continue
        if date>now.date()+dt.timedelta(days=1):continue
        value=cells[-1].strip().replace(",","").replace("−","-")
        if re.fullmatch(r"\([0-9]+(?:\.[0-9]+)?\)",value):
            value="-"+value[1:-1]
        if not re.fullmatch(r"-?[0-9]{1,8}(?:\.[0-9]+)?",value):continue
        number=float(value)
        if math.isfinite(number):days.append((date,number))
    if not days:return None
    period,value=max(days,key=lambda x:x[0])
    return {"periodo":period.isoformat(),"valore":value,"unita":"milioni USD",
            "tipo":"FLUSSO_ETF_SPOT_NETTO_AGGREGATO",
            "limite":"Farside è aggregatore, non emittente; valori rivedibili; non identifica investitori e non prova causalità"}

def _stablecoin_llama(data,now):
    if not isinstance(data,list) or not 2<=len(data)<=1000:return None
    rows=[]
    for r in data:
        if not isinstance(r,dict):continue
        chain=r.get("name")
        amounts=r.get("totalCirculatingUSD")
        if not isinstance(amounts,dict):amounts=r.get("totalCirculating")
        value=amounts.get("peggedUSD") if isinstance(amounts,dict) else None
        if (not isinstance(chain,str) or not re.fullmatch(r"[A-Za-z0-9 _()./-]{2,60}",chain)
                or type(value) not in (int,float) or not math.isfinite(value)
                or not 0<=value<=1e13):continue
        rows.append({"chain":chain,"supply_stablecoin_usd":round(value,2)})
    if len(rows)<2:return None
    rows.sort(key=lambda x:x["supply_stablecoin_usd"],reverse=True)
    return {"periodo":now.date().isoformat(),"top_chain":rows[:8],
            "chain_osservate":len(rows),"tipo":"SUPPLY_STABLECOIN_PER_CHAIN_AGGREGATO",
            "limite":"DeFiLlama aggrega stablecoin per chain: acquisizione non è data di pubblicazione; ponti non provano nuova liquidità netta"}

def _macro_official_rss(raw, spec, now):
    """Only dated original Federal Reserve/Council articles, never price effects.

    The list is a small sample of official publications. Published decisions
    are not proof of implementation, crypto capital flows or market direction.
    """
    if not isinstance(raw,str) or len(raw)>250_000 or "<!DOCTYPE" in raw.upper():
        return None
    try:
        root=ET.fromstring(raw)
    except (ET.ParseError,ValueError):
        return None
    if root.tag!="rss" or root.get("version")!="2.0":
        return None
    items=root.findall("./channel/item")
    if not 1<=len(items)<=100:
        return None
    feed,url,category=spec
    seen=set()
    events=[]
    for item in items:
        title=item.findtext("title")
        link=item.findtext("link")
        published_text=item.findtext("pubDate")
        if not isinstance(title,str) or not title.strip() or len(title)>350:
            continue
        if not isinstance(link,str) or not link.startswith("https://"):
            continue
        parsed=urlparse(link)
        if (parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.port is not None):
            continue
        title=title.strip()
        low=title.lower()
        if feed=="FED_MONETARY_RSS":
            if (parsed.hostname!="www.federalreserve.gov"
                    or not re.fullmatch(r"/newsevents/pressreleases/monetary[0-9]{8}[a-z]\.htm",
                                        parsed.path)):
                continue
            # Explicit monetary decisions, minutes and projections, not future
            # schedules, speeches or administrative announcements.
            if not any(phrase in low for phrase in (
                "fomc statement","economic projections","minutes of the federal open market committee",
                "discount rate meetings")):
                continue
            try:published=parsedate_to_datetime(published_text)
            except (ValueError,TypeError):continue
            if published.tzinfo is None:continue
            published=published.astimezone(UTC)
            match=re.search(r"/monetary([0-9]{4})([0-9]{2})([0-9]{2})[a-z]\.htm",parsed.path)
            if not match or published.date()!=dt.date(*map(int,match.groups())):
                continue
            kind="FED_COMUNICATO_MONETARIO"
            source_updated=None
            time_precision="ORARIO_RSS"
        elif feed=="EU_COUNCIL_RSS":
            if parsed.hostname!="www.consilium.europa.eu":
                continue
            match=re.fullmatch(
                r"/en/press/press-releases/([0-9]{4})/([0-9]{2})/([0-9]{2})/[a-z0-9-]+/",
                parsed.path)
            if not match:
                continue
            if not (any(x in low for x in ("sanction","restrict","designation",
                                          "embargo","export ban","trade measures"))
                    or ("eu lists" in low and "ukraine" in low)):
                continue
            stamp=item.findtext("{http://www.w3.org/2005/Atom}updated")
            source_updated=_time(stamp)
            if source_updated is None or source_updated.date()!=dt.date(*map(int,match.groups())):
                continue
            # Council feed supplies Atom 'updated', not a 'pubDate'.
            # The primary page URL establishes the publication DAY only.
            published=dt.datetime(*map(int,match.groups()),tzinfo=UTC)
            time_precision="GIORNO_DA_URL"
            kind="UE_COMUNICATO_SANZIONI"
        else:
            return None
        if (published>now+dt.timedelta(minutes=2)
                or now-published>dt.timedelta(days=45) or link in seen):
            continue
        seen.add(link)
        events.append({
            "tipo":kind,"categoria":category,"titolo":title[:260],
            "fonte":link,"pubblicato_utc":_iso(published),
            "aggiornato_fonte_utc":_iso(source_updated) if source_updated else None,
            "precisione_pubblicazione":time_precision,
            "efficacia_confermata_utc":None,"efficacia_programmata_utc":None,
            "stato_fatto":"PUBBLICAZIONE_UFFICIALE",
            "impatto_mercato":"NON_ATTESTATO",
            "limite":"Titolo primario datato: leggere il testo prima di dedurre portata, efficacia, flussi o prezzi"})
    events.sort(key=lambda x:(x["pubblicato_utc"],x["fonte"]),reverse=True)
    return events[:MAX_MACRO_RELEASE_ITEMS]


def _macro_release_read(raw,now):
    """Source and publication integrity at every packet/bridge reread."""
    if not isinstance(raw,list) or len(raw) not in (len(MACRO_RELEASE_FEEDS),len(MACRO_RELEASE_FEEDS)+1):
        raise ValueError("Macro releases source list")
    specs=MACRO_RELEASE_FEEDS+((UK_MACRO_RELEASE_FEED,) if len(raw)>len(MACRO_RELEASE_FEEDS) else ())
    out=[]
    for row,spec in zip(raw,specs):
        key,url,category=spec
        if (not isinstance(row,dict) or row.get("id")!=key or
                row.get("fonte")!=url or row.get("categoria")!=category):
            raise ValueError("Macro event source mismatch")
        item=dict(row)
        sha=row.get("sha256_feed_originale")
        claimed=row.get("stato_acquisizione")
        # Legacy feeds without either field remain readable, but are not
        # upgraded to verified HTTP. Present fields must form a valid pair.
        if ((sha is not None and
             (not isinstance(sha,str) or re.fullmatch(r"[0-9a-f]{64}",sha) is None))
            or claimed not in (None,"RISPOSTA_PUBBLICA_RICEVUTA_DAL_PRODUTTORE")
            or (sha is None)!=(claimed is None)):
            raise ValueError("Macro feed original digest/acquisition mismatch")
        if sha is not None and (
                row.get("stato") not in ("OSSERVATO","STORICO_NON_AGGIORNATO",
                                          "NESSUN_EVENTO_PERTINENTE_NEL_CAMPIONE")
                or not _time(row.get("acquisito_utc"))
                or _time(row["acquisito_utc"])>now+dt.timedelta(minutes=2)):
            raise ValueError("Macro feed original digest without acquisition")
        item["integrita_feed_alla_lettura"]=(
            "IMPRONTA_DICHIARATA_ORIGINALE_NON_RICALCOLABILE"
            if sha is not None else "IMPRONTA_ORIGINALE_NON_DISPONIBILE")
        if row.get("stato") in ("OSSERVATO","STORICO_NON_AGGIORNATO"):
            acquired=_time(row.get("acquisito_utc"))
            events=row.get("eventi")
            if (not acquired or acquired>now+dt.timedelta(minutes=2)
                    or not isinstance(events,list) or len(events)>MAX_MACRO_RELEASE_ITEMS):
                raise ValueError("Macro primary observation malformed")
            seen=set()
            for e in events:
                if not isinstance(e,dict) or not isinstance(e.get("fonte"),str):
                    raise ValueError("Macro primary event malformed")
                link=e["fonte"]
                parsed=urlparse(link)
                published=_time(e.get("pubblicato_utc"))
                if (not published or published>acquired+dt.timedelta(minutes=2)
                        or published>now+dt.timedelta(minutes=2)
                        or e.get("categoria")!=category
                        or e.get("tipo")!=("FED_COMUNICATO_MONETARIO"
                            if key=="FED_MONETARY_RSS" else "UK_COMUNICATO_SANZIONI" if key=="UK_SANCTIONS_NEWS" else "UE_COMUNICATO_SANZIONI")
                        or e.get("stato_fatto")!="PUBBLICAZIONE_UFFICIALE"
                        or e.get("impatto_mercato")!="NON_ATTESTATO"
                        or e.get("efficacia_confermata_utc") is not None
                        or e.get("efficacia_programmata_utc") is not None
                        or not isinstance(e.get("titolo"),str) or not e["titolo"].strip()
                        or len(e["titolo"])>260 or link in seen):
                    raise ValueError("Macro primary event timestamp or claim forged")
                seen.add(link)
                if key=="FED_MONETARY_RSS":
                    m=re.fullmatch(
                        r"/newsevents/pressreleases/monetary([0-9]{4})([0-9]{2})([0-9]{2})[a-z]\.htm",
                        parsed.path)
                    if (parsed.hostname!="www.federalreserve.gov" or not m
                            or published.date()!=dt.date(*map(int,m.groups()))
                            or e.get("precisione_pubblicazione")!="ORARIO_RSS"
                            or e.get("aggiornato_fonte_utc") is not None
                            or not any(term in e["titolo"].lower() for term in (
                                "fomc statement","economic projections",
                                "minutes of the federal open market committee",
                                "discount rate meetings"))):
                        raise ValueError("Fed press attribution")
                elif key=="UK_SANCTIONS_NEWS":
                    if (parsed.hostname!="www.gov.uk" or not re.fullmatch(r"/government/news/[a-z0-9-]+",parsed.path)
                            or e.get("precisione_pubblicazione")!="PUBLIC_TIMESTAMP_GOVUK"
                            or e.get("aggiornato_fonte_utc") is not None
                            or not _uk_sanctions_title(e["titolo"])):
                        raise ValueError("UK sanctions attribution")
                else:
                    m=re.fullmatch(
                        r"/en/press/press-releases/([0-9]{4})/([0-9]{2})/([0-9]{2})/[a-z0-9-]+/",
                        parsed.path)
                    updated=_time(e.get("aggiornato_fonte_utc"))
                    if (parsed.hostname!="www.consilium.europa.eu" or not m
                            or published.date()!=dt.date(*map(int,m.groups()))
                            or published.time()!=dt.time(0,0) or not updated
                            or updated.date()!=published.date()
                            or updated>acquired+dt.timedelta(minutes=2)
                            or e.get("precisione_pubblicazione")!="GIORNO_DA_URL"
                            or not (any(term in e["titolo"].lower() for term in (
                                "sanction","restrict","designation","embargo","export ban",
                                "trade measures"))
                              or ("eu lists" in e["titolo"].lower()
                                  and "ukraine" in e["titolo"].lower()))):
                        raise ValueError("EU Council press attribution")
                if (parsed.scheme!="https" or parsed.username or parsed.password
                        or parsed.query or parsed.fragment or parsed.port is not None):
                    raise ValueError("Macro primary URL invalid")
            item["stato_alla_lettura"]=(
                "SCADUTO" if now-acquired>dt.timedelta(days=14) else
                "STORICO_NON_AGGIORNATO" if row["stato"]=="STORICO_NON_AGGIORNATO"
                or now-acquired>dt.timedelta(days=2) else "OSSERVATO")
        out.append(item)
    return out


def _financial_read(raw,now):
    if not isinstance(raw,list) or len(raw)!=len(FINANCIAL_FEEDS):
        raise ValueError("Financial context source list")
    out=[]
    for row,(id,url,kind) in zip(raw,FINANCIAL_FEEDS):
        if (not isinstance(row,dict) or row.get("id")!=id
                or row.get("fonte")!=url or row.get("categoria")!=kind):
            raise ValueError("Financial source attribution")
        current=dict(row)
        if row.get("stato") in ("OSSERVATO","STORICO_NON_AGGIORNATO"):
            when=_time(row.get("acquisito_utc"))
            data=row.get("dati")
            if not when or when>now+dt.timedelta(minutes=2) or not isinstance(data,dict):
                raise ValueError("Financial observation clock")
            if id.startswith("ETF_"):
                date=_time(str(data.get("periodo"))+"T00:00:00+00:00")
                value=data.get("valore")
                if (not date or date>now+dt.timedelta(days=1)
                        or type(value) not in (int,float) or not math.isfinite(value)
                        or abs(value)>1e8 or data.get("tipo")!="FLUSSO_ETF_SPOT_NETTO_AGGREGATO"):
                    raise ValueError("ETF aggregator observation")
                fresh=now-when<=dt.timedelta(days=4) and now-date<=dt.timedelta(days=8)
            else:
                top=data.get("top_chain")
                if (data.get("tipo")!="SUPPLY_STABLECOIN_PER_CHAIN_AGGREGATO"
                        or not isinstance(top,list) or not 2<=len(top)<=8
                        or any(not isinstance(x,dict) or not isinstance(x.get("chain"),str)
                               or type(x.get("supply_stablecoin_usd")) not in (int,float)
                               or not math.isfinite(x["supply_stablecoin_usd"])
                               or x["supply_stablecoin_usd"]<0 for x in top)):
                    raise ValueError("Stablecoin chain observation")
                fresh=now-when<=dt.timedelta(days=2)
            before=row.get("confronto_precedente")
            if before is not None:
                if not isinstance(before,dict) or not _time(before.get("acquisito_utc")):
                    raise ValueError("Financial source temporal comparison")
                if id.startswith("ETF_"):
                    oldval=before.get("valore")
                    if (type(oldval) not in (int,float)
                            or row.get("delta_osservazioni")!=round(data["valore"]-oldval,4)):
                        raise ValueError("ETF comparison forged")
            current["stato_alla_lettura"]=(
                "SCADUTO" if not fresh else
                "STORICO_NON_AGGIORNATO" if row["stato"]=="STORICO_NON_AGGIORNATO" else "OSSERVATO")
        out.append(current)
    return out

def _kraken_notice_horizon(event):
    """The Statuspage scheduled_until is an attributable window, NOT execution.

    Only bounded, internally chronological source metadata is accepted. It is
    deliberately not renamed to a withdrawal cutoff or liquidation timestamp.
    """
    if not isinstance(event,dict): return None
    created=_time(event.get("creato_fonte_utc"))
    end=_time(event.get("orizzonte_statuspage_utc"))
    if (not created or not end or end<created
            or end-created>dt.timedelta(days=370)):
        return None
    return end


def _kraken_notice_temporal(event,now):
    """Recalculate a dated announcement when read, not only at collection."""
    if event.get("stato_pubblicato") in ("resolved","completed","postmortem"):
        return "CONCLUSO"
    until=_kraken_notice_horizon(event)
    if until:
        return ("FUTURO_PROGRAMMATO" if until>=now
                else "SCADENZA_SUPERATA_ESECUZIONE_NON_ATTESTATA")
    return "DATA_OPERATIVA_NON_ATTESTATA"


def _kraken_market_announcements(payload, feed, roster, now):
    """Official Statuspage event: exact Kraken asset + attributable timeline.

    Delisting lists and single-asset titles use explicitly delisting wording.
    A ticker found elsewhere in explanatory prose is not a delisting target.
    An announced window is not proof of an executed restriction or liquidation.
    """
    kind,url,key=feed
    if (not isinstance(payload,dict) or
            not isinstance(payload.get("page"),dict) or
            payload["page"].get("id")!="lfz25gyhcpjf" or
            not isinstance(payload.get(key),list) or len(payload[key])>100):
        return None
    ownership={}
    for project,record in roster.items():
        token=record.get("token") if isinstance(record,dict) else None
        if isinstance(token,str) and re.fullmatch(r"[A-Z0-9]{2,20}",token):
            ownership.setdefault(token,set()).add(project)
    tokens={token for token,ids in ownership.items() if len(ids)==1}
    events=[]
    for row in payload[key][:50]:
        if not isinstance(row,dict): continue
        eid,title,state=row.get("id"),row.get("name"),row.get("status")
        when=_time(row.get("updated_at"))
        created=_time(row.get("created_at"))
        if (not isinstance(eid,str) or not re.fullmatch(r"[a-z0-9]{12,24}",eid)
                or not isinstance(title,str) or len(title)>160
                or state not in ("investigating","identified","monitoring","resolved",
                                 "postmortem","scheduled","in_progress","verifying","completed")
                or when is None or when>now+dt.timedelta(minutes=2)):
            continue
        if created and (created>when or created>now+dt.timedelta(minutes=2)):
            continue
        components=row.get("components") if isinstance(row.get("components"),list) else []
        names=[title]+[v["name"] for v in components[:40]
                       if isinstance(v,dict) and isinstance(v.get("name"),str)]
        mentioned={x for name in names for x in
                   re.findall(r"\(([A-Z0-9]{2,20})\)",name) if x in tokens}
        delisted=set()
        list_text=""
        delisting_title=bool(re.search(r"\bdelist(?:ing|ed|ings)?\b",title,re.I))
        updates=row.get("incident_updates")
        updates=updates[:8] if isinstance(updates,list) else []
        deadline_text=[]
        for update in updates:
            body=update.get("body") if isinstance(update,dict) else None
            if not isinstance(body,str) or len(body)>10000:continue
            if delisting_title:
                # Verbatim source deadlines, WITHOUT synthesizing a year/date or
                # treating scheduled_until as the trading/withdrawal deadline.
                for line in body.splitlines():
                    line=line.strip(" -\t")
                    if (len(line)<=200 and
                            re.search(r"\b(?:withdrawals?|deposits?|trading|liquidat\w*)\b",line,re.I)
                            and re.search(r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2}\b",line,re.I)
                            and line not in deadline_text):
                        deadline_text.append(line)
                        if len(deadline_text)>=5:break
            # This is an asset list in a named official delisting notice, not a
            # heuristic match for every uppercase word in a status message.
            if delisting_title:
                match=re.search(
                    r"\b(?:the following assets are being delisted|"
                    r"(?:a scheduled )?delisting cycle for the following assets)"
                    r":\s*([A-Z0-9,\s]+?)(?:\.(?:\s|$)|Key dates:|$)",
                    body,re.I)
                if match:
                    candidate=match.group(1).strip()
                    bits=[s.strip().upper() for s in re.split(
                        r",|\band\b",candidate,flags=re.I) if s.strip()]
                    if bits and all(re.fullmatch(r"[A-Z0-9]{1,20}",s) for s in bits):
                        delisted.update(set(bits)&tokens)
                        list_text=candidate[:800]
            # Title identifies a single asset by name + ticker, and body
            # confirms that this exact ticker is the subject of a delisting.
            single=re.fullmatch(
                r"[^()]{2,90}\(([A-Z0-9]{2,20})\)\s+Delisting",title,re.I)
            if single and single.group(1) in tokens:
                code=single.group(1)
                project=next(iter(ownership[code]))
                known_name=roster[project].get("progetto")
                displayed=title.split("(",1)[0].strip().casefold()
                official_name=known_name.strip().casefold() if isinstance(known_name,str) else ""
                # Never rely on ticker alone when the known project name
                # conflicts with the specific named Statuspage asset.
                name_matches=(not official_name or displayed==official_name or
                              (len(displayed)>=3 and official_name.startswith(displayed+" ")) or
                              (len(official_name)>=3 and displayed.startswith(official_name+" ")))
                if not name_matches:
                    mentioned.discard(code)
                elif (re.search(r"\bdelist(?:ing|ed)?\b",body,re.I)
                      and re.search(r"\bfor\s+"+re.escape(code)+r"\b",body,re.I)):
                    delisted.add(code)
        # Record only source-dated end of the published window. Statuspage can
        # describe several different operational cutoffs inside that window.
        raw_end=_time(row.get("scheduled_until"))
        horizon=(raw_end if created and raw_end and created<=raw_end
                 and raw_end-created<=dt.timedelta(days=370) else None)
        eligible_old=(delisted and horizon and horizon>=now
                      and state not in ("completed","resolved","postmortem"))
        if now-when>dt.timedelta(days=30) and not eligible_old:
            continue
        # Delisting notices require an explicitly listed/named asset.
        # An unrelated funding component cannot inherit an asset delisting.
        if delisting_title and not delisted:continue
        for token in sorted(delisted if delisting_title else mentioned):
            exact=(list_text if token in delisted and list_text else
                   title if token in delisted else next(
                       (v for v in names if "("+token+")" in v),None))
            if not isinstance(exact,str):continue
            kind_event=("DELISTING_COMUNICATO" if token in delisted else
                        "MANUTENZIONE_UFFICIALE" if kind=="MANUTENZIONI" else
                        "INCIDENTE_UFFICIALE")
            event={"token":token,"id":eid,"tipo":kind_event,"titolo":title,
                   "stato_pubblicato":state,
                   "aggiornato_fonte_utc":_iso(when),
                   "creato_fonte_utc":_iso(created) if created else None,
                   "fonte":"https://status.kraken.com/incidents/"+eid,
                   "riferimento_esatto":exact,
                   "orizzonte_statuspage_utc":_iso(horizon) if kind_event=="DELISTING_COMUNICATO" and horizon else None,
                   "scadenze_testuali":deadline_text[:5] if kind_event=="DELISTING_COMUNICATO" else [],
                   "realizzazione":"NON_ATTESTATA",
                   "limite":("Avviso ufficiale di delisting: calendario Statuspage, non prova di "
                             "blocco sul conto, esecuzione delle misure o liquidazione"
                             if kind_event=="DELISTING_COMUNICATO" else
                             "Annuncio Kraken; nessuna verifica di esecuzione sul conto, delisting effettivo o causalita")}
            event["rilevanza_temporale"]=_kraken_notice_temporal(event,now)
            events.append(event)
            if len(events)==20:break
        if len(events)==20:break
    return events



def _kraken_market_read(raw, items, now):
    if not isinstance(raw,list) or len(raw)!=len(KRAKEN_STATUS_FEEDS):
        raise ValueError("Kraken status feeds missing")
    tokens={r.get("token") for group in ("posizioni","candidati","richiesti")
            for r in items.get(group,[]) if isinstance(r,dict)}
    result=[]
    for record, (kind,url,key) in zip(raw,KRAKEN_STATUS_FEEDS):
        if (not isinstance(record,dict) or record.get("id")!=kind
                or record.get("fonte")!=url):
            raise ValueError("Kraken announcement feed provenance")
        row=dict(record)
        if row.get("stato") in ("OSSERVATO","NESSUN_EVENTO_NEL_CAMPIONE","STORICO_NON_AGGIORNATO"):
            t=_time(row.get("acquisito_utc"))
            entries=row.get("eventi")
            if t is None or t>now+dt.timedelta(minutes=2) or not isinstance(entries,list) or len(entries)>20:
                raise ValueError("Kraken announcement observation")
            validated=[]
            for event in entries:
                token=event.get("token")
                eid=event.get("id")
                reference=event.get("riferimento_esatto")
                if (token not in tokens or not isinstance(token,str)
                        or not isinstance(reference,str)
                        or not re.fullmatch(r"[a-z0-9]{12,24}",str(eid))
                        or event.get("fonte")!="https://status.kraken.com/incidents/"+eid
                        or event.get("tipo") not in ("DELISTING_COMUNICATO","MANUTENZIONE_UFFICIALE","INCIDENTE_UFFICIALE")
                        or not _time(event.get("aggiornato_fonte_utc"))
                        or (event.get("tipo")=="DELISTING_COMUNICATO"
                            and token not in re.findall(r"\b[A-Z0-9]{2,20}\b",reference))
                        or (event.get("tipo")!="DELISTING_COMUNICATO"
                            and "("+token+")" not in reference)):
                    raise ValueError("Kraken official notice attributed to wrong asset")
                copy=dict(event)
                marker=event.get("conferma_ultimo_refresh")
                if marker not in (None,"NON_RICONFERMATO"):
                    raise ValueError("Kraken notice reconfirmation forged")
                if marker=="NON_RICONFERMATO":
                    t0=_time(event.get("acquisito_originale_utc"))
                    if t0 is None or t0>t or t0>now:
                        raise ValueError("Kraken notice historical clock")
                if event.get("tipo")=="DELISTING_COMUNICATO":
                    if event.get("realizzazione","NON_ATTESTATA")!="NON_ATTESTATA":
                        raise ValueError("Kraken delisting execution not established")
                    if (event.get("orizzonte_statuspage_utc") is not None
                            and _kraken_notice_horizon(event) is None):
                        raise ValueError("Kraken delisting timeline not attributable")
                    copy["rilevanza_temporale_alla_lettura"]=_kraken_notice_temporal(event,now)
                validated.append(copy)
            row["eventi"]=validated
            ongoing=any(e.get("tipo")=="DELISTING_COMUNICATO"
                        and e.get("rilevanza_temporale_alla_lettura")=="FUTURO_PROGRAMMATO"
                        for e in validated)
            aged=now-t>dt.timedelta(days=7)
            row["stato_alla_lettura"]=(
                "SCADUTO" if aged and not ongoing else
                "STORICO_NON_AGGIORNATO" if aged or row["stato"]=="STORICO_NON_AGGIORNATO"
                else row["stato"])
        result.append(row)
    return result



def _fred_values(points,spec,now):
    name,flow,key,unit,days=spec
    if not isinstance(points,list) or not 1<=len(points)<=8000:raise ValueError("FRED punti")
    by={}
    for point in points:
        if not isinstance(point,list) or len(point)!=2:raise ValueError("FRED punto")
        date=dt.date.fromisoformat(point[0]);v=point[1]
        if date>now.date() or date in by or type(v) not in (int,float) or not math.isfinite(v):raise ValueError("FRED data/valore")
        if name in ("US_CPI_NSA","US_FED_ASSETS","US_DOLLAR_BROAD") and v<=0:raise ValueError("FRED positivo")
        if name in ("US_CPI_NSA","US_FEDFUNDS") and date.day!=1:raise ValueError("FRED periodo mensile")
        by[date]=v
    latest=max(by);value=by[latest]
    monthly=name in ("US_CPI_NSA","US_FEDFUNDS")
    period_end=dt.date(latest.year,latest.month,calendar.monthrange(latest.year,latest.month)[1]) if monthly else latest
    if period_end>now.date():raise ValueError("FRED periodo aperto")
    older=sorted(d for d in by if d<latest)
    retained=sorted(set([latest]+older[-1:]+([dt.date(latest.year-1,latest.month,1)] if name=="US_CPI_NSA" and dt.date(latest.year-1,latest.month,1) in by else [])))
    out={"id":name,"serie":flow+"."+key,"fonte":_series_url(spec),"periodo":latest.isoformat()[:7] if monthly else latest.isoformat(),
         "valore":value,"unita":unit,"punti_origine":[[d.isoformat(),by[d]] for d in retained],
         "pubblicato_utc":None,"stato_pubblicazione":"NON_ATTESTATO_DAL_CSV",
         "limite":"Serie pubblicata tramite FRED; date di osservazione non di rilascio, revisioni possibili. Attivo Fed non equivale a liquidita netta crypto."}
    if name=="US_CPI_NSA":
        previous=by.get(dt.date(latest.year-1,latest.month,1))
        out["variazione_12m_pct"]=round(100*(value/previous-1),7) if previous else None
    return out,period_end


def _fred_csv(raw,spec,now):
    try:
        reader=csv.reader(io.StringIO(raw))
        if next(reader)!=["observation_date",spec[2]]:return None
        points=[]
        for r in reader:
            if len(r)!=2:return None
            if r[1] in (".",""):continue
            points.append([r[0],float(r[1])])
        out,end=_fred_values(points,spec,now)
        return dict(out,acquisito_utc=_iso(now),stato="OSSERVATO" if (now.date()-end).days<=spec[4] else "SCADUTO")
    except (ValueError,TypeError,StopIteration,csv.Error,ArithmeticError):return None


def _fred_read_valid(row,spec,now):
    acquired=_time(row.get("acquisito_utc"))
    if not acquired or acquired>now+dt.timedelta(minutes=2):raise ValueError("FRED acquisizione")
    expected,_=_fred_values(row["punti_origine"],spec,acquired)
    if any(row.get(k)!=v for k,v in expected.items()):raise ValueError("FRED osservazione incoerente")


def _ecb_csv(raw, series, now):
    name, flow, key, unit, days = series
    try:
        rows = list(csv.DictReader(io.StringIO(raw)))
    except (ValueError, csv.Error, TypeError):
        return None
    if not 1 <= len(rows) <= 3:
        return None
    dates = []
    for row in rows:
        if not isinstance(row, dict) or (row.get("KEY") or row.get("SERIES_KEY")) != flow + "." + key:
            return None
        period = row.get("TIME_PERIOD")
        value = row.get("OBS_VALUE")
        try:
            if len(period)==7:
                year,month=map(int,period.split("-"))
                day=dt.date(year,month,calendar.monthrange(year,month)[1])
            else:
                day=dt.date.fromisoformat(period)
            number = float(value)
        except (ValueError, TypeError):
            return None
        if not math.isfinite(number) or (name == "USD_EUR" and number <= 0):
            return None
        if day > now.date() + dt.timedelta(days=1):
            return None
        dates.append((day, number))
    day, value = max(dates)
    return {"id": name, "serie": flow + "." + key, "fonte": _series_url(series),
            "periodo": day.isoformat()[:7] if len(rows[0]["TIME_PERIOD"]) == 7 else day.isoformat(),
            "valore": value, "unita": unit, "acquisito_utc": _iso(now),
            "pubblicato_utc": None, "stato_pubblicazione": "NON_ATTESTATO_DAL_CSV",
            "stato": "OSSERVATO" if (now.date()-day).days <= days else "SCADUTO",
            "limite": "Data del periodo, non data di pubblicazione; revisioni possibili. Nessuna causalita sui token"}


def _cftc_btc_tff(raw, spec, now):
    """CFTC official Friday TFF Futures-only flat file: one EXACT CME BTC contract.

    CFTC trader classes are reportable FUTURES contracts, never identifiable
    firms, ETF creations, on-chain transfers or spot institutional cash flow.
    """
    config=CFTC_KNOWN.get(spec[0])
    if config is None or not isinstance(raw,str) or len(raw)>950000:
        return None
    contract, code, multiplier, display, series_id=config
    try:
        rows=list(csv.reader(io.StringIO(raw)))
    except (ValueError,csv.Error):
        return None
    if not 1<=len(rows)<=300:
        return None
    # The live CFTC TFF flat-file rows contain 87 CSV fields (not >90).
    # Validate BOTH leading ID and trailing contract multiplier / report type.
    target=[r for r in rows if 80<=len(r)<=100 and r[0].strip()==contract
            and r[3].strip()==code
            and r[5].strip()=="00" and r[-6].strip()==multiplier
            and r[-5].strip()==code
            and r[-1].strip()=="FutOnly"]
    if len(target)!=1:
        return None
    r=target[0]
    try:
        date=dt.date.fromisoformat(r[2].strip())
        if date>now.date()+dt.timedelta(days=1):
            return None
        # Source column layout is TFF Futures Only (not the combined report).
        indices={"dealer":(8,9),"asset_manager":(11,12),
                 "leveraged_money":(14,15),"other_reportable":(17,18),
                 "nonreportable":(22,23)}
        vals={}
        for role,(left,right) in indices.items():
            a,b=int(r[left].strip()),int(r[right].strip())
            if not 0<=a<=1000000000 or not 0<=b<=1000000000:
                return None
            vals[role]={"long_contratti":a,"short_contratti":b,
                        "saldo_long_meno_short":a-b}
        interest=int(r[7].strip())
        if not 0<interest<1000000000:
            return None
    except (ValueError,IndexError,TypeError):
        return None
    return {"id":spec[0],"serie":"CFTC."+series_id,
            "fonte":CFTC_BTC_TFF_URL,"mercato":contract,
            "codice_contratto":code,
            "contratto_nominale":display,
            "periodo":date.isoformat(),"valore":interest,
            "classificazioni":vals,"unita":spec[3],
            "acquisito_utc":_iso(now),
            "pubblicato_utc":None,
            "stato_pubblicazione":"DATA_RAPPORTO_NON_DATA_PUBBLICAZIONE",
            "stato":"OSSERVATO" if (now.date()-date).days<=spec[4] else "SCADUTO",
            "limite":"CFTC TFF futures only: posizioni riportate per classe alla data martedì; non operatori nominati, flussi spot, acquisti istituzionali o segnali direzionali"}


def _cftc_read_valid(row):
    config=CFTC_KNOWN.get(row.get("id"))
    if config is None or row.get("fonte")!=CFTC_BTC_TFF_URL:
        return False
    contract,code,_,display,series_id=config
    if (row.get("serie")!="CFTC."+series_id
            or row.get("mercato")!=contract
            or row.get("codice_contratto")!=code
            or row.get("contratto_nominale")!=display
            or row.get("stato_pubblicazione")!="DATA_RAPPORTO_NON_DATA_PUBBLICAZIONE"
            or row.get("pubblicato_utc") is not None):
        return False
    v=row.get("valore")
    if type(v) is not int or not 0<v<1000000000:
        return False
    roles=("dealer","asset_manager","leveraged_money","other_reportable","nonreportable")
    groups=row.get("classificazioni")
    if not isinstance(groups,dict) or set(groups)!=set(roles):
        return False
    for role in roles:
        rec=groups[role]
        if not isinstance(rec,dict) or set(rec)!=set(("long_contratti","short_contratti","saldo_long_meno_short")):
            return False
        a,b,net=rec["long_contratti"],rec["short_contratti"],rec["saldo_long_meno_short"]
        if any(type(x) is not int or abs(x)>1000000000 for x in (a,b,net)):
            return False
        if a<0 or b<0 or a-b!=net:
            return False
    return True


def _official_schedule(raw, project_id, source, now):
    """Accept only a project-repository JSON with explicit attributable events.

    A third-party supply number, prose or an empty schedule cannot pass.
    A schedule is a planned release, not observed float or an exchange sale.
    """
    if not isinstance(raw, dict) or raw.get("schema") != ECON_SCHEDULE_SCHEMA:
        return None
    if raw.get("progetto_id") != project_id or raw.get("unita") != "TOKEN":
        return None
    published = _time(raw.get("pubblicato_utc"))
    if not published or published > now + dt.timedelta(minutes=2):
        return None
    rows = raw.get("eventi")
    if not isinstance(rows, list) or len(rows) > 24 or not rows:
        return None
    validated = []
    for r in rows:
        if not isinstance(r, dict) or r.get("tipo") != "UNLOCK_PROGRAMMATO":
            return None
        day = _time(r.get("evento_utc"))
        qty = r.get("quantita_token")
        if (not day or type(qty) not in (int, float) or
                not math.isfinite(qty) or qty <= 0 or
                not isinstance(r.get("allocazione"), str) or not r["allocazione"].strip()):
            return None
        validated.append({"evento_utc": _iso(day), "quantita_token": qty,
                          "allocazione": r["allocazione"][:90],
                          "stato": "PROGRAMMATO_NON_CIRCOLANTE",
                          "vendita": "NON_ATTESTATA"})
    return {"stato": "DOCUMENTO_PRIMARIO_CON_SCHEDULE",
            "fonte": source, "pubblicato_utc": _iso(published),
            "acquisito_utc": _iso(now), "unita": "TOKEN",
            "eventi": validated,
            "limite": "Programmazione documentata; sblocco, immissione e vendita sono tre fatti diversi"}



def _arb_vesting_document(raw, project_id, descriptor, now):
    """Read the *real* project-owned primary MDX, not a fictitious JSON feed.

    A monthly vesting rule is evidenced, but no exact future unlock day,
    allocation amount, transfer, exchange inflow or sale can be deduced.
    """
    if (project_id!="arbitrum" or descriptor.get("format")!=ARB_VESTING_FORMAT
            or not isinstance(raw,str) or len(raw)>150000):
        return None
    normalized=re.sub(r"\s+"," ",raw).lower()
    if (not re.search(
            r"all investor and team tokens are subject to 4 year lockups,"
            r".*?first unlocks happening one year after the"
            r".*?token generation event \(3/16/2023\)"
            r".*?then monthly unlocks for the remaining three years",
            normalized)
            or not re.search(
                r"arbitrum foundation's allocation is subject to a lockup"
                r".*?began on 4/17/2023"
                r".*?linearly unlocks over the course of four years",
                normalized)):
        return None
    # Months, not event timestamps; the text does not identify the exact
    # monthly day or tranche amounts. Limit to the next 8 month periods.
    months=[]
    for offset in range(8):
        month0=now.year*12+now.month-1+offset
        y,m=divmod(month0,12)
        label=f"{y:04d}-{m+1:02d}"
        if "2024-03"<=label<="2027-03":
            months.append(label)
    return {"progetto_id":project_id,
            "stato":"DOCUMENTO_PRIMARIO_REGOLA_VESTING",
            "fonte":ARB_VESTING_URL,"fonte_documentale":ARB_VESTING_HOME,
            "acquisito_utc":_iso(now),"pubblicato_utc":None,
            "data_pubblicazione":"NON_ESPOSTA_DALLA_FONTE_MDX",
            "tipo":"REGOLA_VESTING_MENSILE",
            "beneficiari":["TEAM_E_INVESTITORI","ARBITRUM_FOUNDATION"],
            "regole":[{"gruppo":"TEAM_E_INVESTITORI",
                       "evento_originale":"2023-03-16",
                       "prima_finestra_mese":"2024-03",
                       "ultima_finestra_mese":"2027-03",
                       "frequenza":"MENSILE_DA_DOCUMENTO",
                       "quantita_token":None},
                      {"gruppo":"ARBITRUM_FOUNDATION",
                       "inizio_utc_data":"2023-04-17",
                       "durata_anni":4,
                       "frequenza":"LINEARE_SENZA_EVENTI_DATATI",
                       "quantita_token":None}],
            "periodi_mensili_derivati":months,
            "eventi":[],"unita":"TOKEN","stato_sblocco_effettivo":"NON_ATTESTATO",
            "stato_vendita":"NON_ATTESTATA",
            "limite":"Acquisizione MDX ufficiale: vesting come REGOLA, senza giorni, quantità per scadenza o vendita. Finestra mensile derivata dichiarata, non singoli unlock osservati"}


def _arb_vesting_valid(row, descriptor):
    if (not descriptor or descriptor.get("format")!=ARB_VESTING_FORMAT
            or row.get("progetto_id")!="arbitrum"
            or row.get("fonte")!=ARB_VESTING_URL
            or row.get("fonte_documentale")!=ARB_VESTING_HOME
            or row.get("pubblicato_utc") is not None
            or row.get("data_pubblicazione")!="NON_ESPOSTA_DALLA_FONTE_MDX"
            or row.get("tipo")!="REGOLA_VESTING_MENSILE"
            or row.get("unita")!="TOKEN"
            or row.get("eventi")!=[]
            or row.get("stato_sblocco_effettivo")!="NON_ATTESTATO"
            or row.get("stato_vendita")!="NON_ATTESTATA"):
        return False
    t=_time(row.get("acquisito_utc"))
    if not t:
        return False
    # Reconstruct all constant fields from the verified text contract at its
    # acquisition time. A packet cannot insert an invented day or quantity.
    expected=_arb_vesting_document(
        "all investor and team tokens are subject to 4 year lockups, "
        "with the first unlocks happening one year after the token generation event (3/16/2023) "
        "and then monthly unlocks for the remaining three years. "
        "the arbitrum foundation's allocation is subject to a lockup that began on 4/17/2023 "
        "and linearly unlocks over the course of four years.",
        "arbitrum",descriptor,t)
    return bool(expected and all(row.get(k)==expected[k] for k in (
        "beneficiari","regole","periodi_mensili_derivati")))



def _strk_primary_schedule(raw, project_id, descriptor, now):
    """Official Starknet developer docs publish *upper bounds*, not sales.

    Source explicitly states the 15th and 127 million/month up to Mar 2027;
    never represent scheduled maximum as tokens actually circulated/transferred.
    """
    if (project_id!="starknet" or not isinstance(raw,str) or len(raw)>150000
            or descriptor.get("format")!=STRK_UNLOCK_FORMAT):
        return None
    s=re.sub(r"\s+"," ",raw).lower()
    first=(r"up to 0\.64% \(64 million tokens\) have been unlocked"
           r".*?on the 15th of each month.*?april 15, 2024"
           r".*?march 15, 2025.*?7\.68% \(768 million tokens\)")
    second=(r"up to 1\.27% \(127 million tokens\) have been and will be unlocked"
            r".*?on the 15th of each month.*?april 15, 2025"
            r".*?march 15, 2027.*?30\.48% \(3\.048 billion tokens\)")
    if (not re.search(first,s) or not re.search(second,s)
            or "investors and early contributors" not in s):
        return None
    events=[]
    for n in range(8):
        q=now.year*12+now.month-1+n
        y,m=divmod(q,12)
        day=dt.date(y,m+1,15)
        if day<now.date() or not dt.date(2024,4,15)<=day<=dt.date(2027,3,15):
            continue
        cap=64_000_000 if day<=dt.date(2025,3,15) else 127_000_000
        events.append({"tipo":"UNLOCK_MASSIMO_PUBBLICATO",
                       "data_prevista":day.isoformat(),
                       "ora_evento":"NON_ATTESTATA",
                       "quantita_massima_token":cap,
                       "allocazione":"INVESTITORI_E_PRIMI_CONTRIBUTORI",
                       "realizzato":"NON_ATTESTATO","vendita":"NON_ATTESTATA"})
    return {"progetto_id":project_id,"stato":"DOCUMENTO_PRIMARIO_CON_MASSIMI_DATATI",
            "fonte":STRK_URL,"fonte_documentale":STRK_HOME,
            "acquisito_utc":_iso(now),"pubblicato_utc":None,
            "data_pubblicazione":"NON_ESPOSTA_DALLA_FONTE_MDX",
            "tipo":"SCADENZE_MENSILI_CON_MASSIMI",
            "unita":"TOKEN","eventi":events,
            "regole_ufficiali":[
              {"da":"2024-04-15","fino":"2025-03-15","giorno_mese":15,
               "quantita_massima_mensile_token":64000000},
              {"da":"2025-04-15","fino":"2027-03-15","giorno_mese":15,
               "quantita_massima_mensile_token":127000000}],
            "stato_sblocco_effettivo":"NON_ATTESTATO",
            "stato_vendita":"NON_ATTESTATA",
            "limite":"Max fino a 127 milioni STRK il 15 del mese, non quantità effettiva; ora non pubblicata, emissioni staking/altre allocazioni escluse"}


def _strk_schedule_valid(row, descriptor):
    if (not descriptor or descriptor.get("format")!=STRK_UNLOCK_FORMAT
            or row.get("progetto_id")!="starknet"
            or row.get("fonte")!=STRK_URL or row.get("fonte_documentale")!=STRK_HOME
            or row.get("pubblicato_utc") is not None
            or row.get("data_pubblicazione")!="NON_ESPOSTA_DALLA_FONTE_MDX"
            or row.get("tipo")!="SCADENZE_MENSILI_CON_MASSIMI"
            or row.get("unita")!="TOKEN"
            or row.get("stato_sblocco_effettivo")!="NON_ATTESTATO"
            or row.get("stato_vendita")!="NON_ATTESTATA"):
        return False
    acquired=_time(row.get("acquisito_utc"))
    if acquired is None:
        return False
    source=(
        "To align long-term incentives of the Investors and Early Contributors "
        "all tokens allocated to Investors and Early Contributors is subject to the lock-up schedule. "
        "- Up to 0.64% (64 million tokens) have been unlocked on the 15th of each month, "
        "starting April 15, 2024, and going through March 15, 2025, "
        "for a total of 7.68% (768 million tokens). "
        "- Up to 1.27% (127 million tokens) have been and will be unlocked "
        "on the 15th of each month, starting April 15, 2025, "
        "and going through March 15, 2027, for a total of 30.48% (3.048 billion tokens).")
    expected=_strk_primary_schedule(source,"starknet",descriptor,acquired)
    return bool(expected and row.get("eventi")==expected["eventi"]
                and row.get("regole_ufficiali")==expected["regole_ufficiali"]
                and row.get("limite")==expected["limite"])


def _official_monthly(raw, project_id, descriptor, now):
    """Source's month-level circulation estimates, not actual unlock dates."""
    if (not isinstance(raw,list) or not 3 <= len(raw) <= 180
            or descriptor.get("format") != MONTHLY_FORMAT):
        return None
    months={}
    cap=descriptor["max_supply_token"]
    for x in raw:
        if not isinstance(x,dict):
            return None
        year,month=x.get("year"),x.get("month")
        qty,pct=x.get("circulatingSupplyValue"),x.get("circulatingSupplyPercentage")
        if (type(year) is not int or not 2020<=year<=2100
                or type(month) is not int or not 1<=month<=12
                or type(qty) not in (int,float) or not math.isfinite(qty)
                or not 0<=qty<=cap or type(pct) not in (int,float)
                or not math.isfinite(pct) or not 0<=pct<=1
                or abs(qty/cap-pct)>1e-6):
            return None
        key=f"{year:04d}-{month:02d}"
        if key in months:
            return None
        months[key]=float(qty)
    ordered=sorted(months)
    if any(months[a]>months[b] for a,b in zip(ordered,ordered[1:])):
        return None
    current=now.strftime("%Y-%m")
    known=[p for p in ordered if p<=current]
    future=[p for p in ordered if p>current][:12]
    if not known or not future:
        return None
    before=max(known)
    estimates=[]
    for month in future:
        estimates.append({"mese":month,"circolante_proiettato_token":months[month],
                          "aumento_previsto_token":round(months[month]-months[before],5),
                          "tipo":"PROIEZIONE_NON_UNLOCK",
                          "data_sblocco_utc":None,"vendita":"NON_ATTESTATA"})
        before=month
    return {"progetto_id":project_id,
            "stato":"PROIEZIONE_PRIMARIA_NON_UNLOCK",
            "fonte":descriptor["url"],"fonte_documentale":descriptor["homepage"],
            "acquisito_utc":_iso(now),"pubblicato_utc":None,
            "pubblicazione":"DATA_NON_ESPOSTA_DALL_API",
            "mese_circolazione":max(known),"circolante_mese_token":months[max(known)],
            "max_supply_token":cap,"unita":"TOKEN",
            "stime_mensili":estimates,"eventi":[],
            "stato_vesting":"NON_VERIFICATO","stato_vendita":"NON_ATTESTATA",
            "limite":"Stima mensile ufficiale di circolazione: non è un calendario unlock per allocazione né un fatto di vendita"}


def _monthly_valid(row, descriptor):
    if (not isinstance(row,dict) or not descriptor or descriptor.get("format")!=MONTHLY_FORMAT
            or row.get("fonte")!=descriptor["url"] or row.get("fonte_documentale")!=descriptor["homepage"]
            or row.get("eventi")!=[] or row.get("pubblicato_utc") is not None
            or row.get("stato_vesting")!="NON_VERIFICATO" or row.get("stato_vendita")!="NON_ATTESTATA"
            or row.get("max_supply_token")!=descriptor["max_supply_token"]
            or row.get("unita")!="TOKEN" or not _time(row.get("acquisito_utc"))):
        return False
    month=row.get("mese_circolazione")
    q=row.get("circolante_mese_token")
    points=row.get("stime_mensili")
    if (not isinstance(month,str) or not re.fullmatch(r"20[0-9]{2}-(0[1-9]|1[0-2])",month)
            or type(q) not in (int,float) or not math.isfinite(q)
            or not 0<=q<=descriptor["max_supply_token"]
            or not isinstance(points,list) or not 1<=len(points)<=12):
        return False
    for x in points:
        if not isinstance(x,dict):
            return False
        p,v,d=x.get("mese"),x.get("circolante_proiettato_token"),x.get("aumento_previsto_token")
        if (not isinstance(p,str) or not re.fullmatch(r"20[0-9]{2}-(0[1-9]|1[0-2])",p)
                or p<=month or type(v) not in (int,float) or not math.isfinite(v)
                or not q<=v<=descriptor["max_supply_token"]
                or type(d) not in (int,float) or not math.isfinite(d)
                or abs((v-q)-d)>1e-4
                or x.get("tipo")!="PROIEZIONE_NON_UNLOCK"
                or x.get("data_sblocco_utc") is not None or x.get("vendita")!="NON_ATTESTATA"):
            return False
        month,q=p,v
    return True


def _spot_status(now, items, asset_pairs, previous):
    """Read the already-fetched public Kraken AssetPairs, never a new API."""
    origin="https://api.kraken.com/0/public/AssetPairs"
    old={}
    if isinstance(previous,dict):
        for group in ("posizioni","candidati","richiesti"):
            for row in (previous.get("stati_coppie_kraken") or {}).get(group,[]):
                if isinstance(row,dict):
                    old[(group,row.get("pair_key"),row.get("coppia"))]=row
    result={}
    for group in ("posizioni","candidati","richiesti"):
        out=[]
        for i,row in enumerate(items.get(group,[])):
            ident=row.get("identita") or {}
            key,pair=ident.get("pair_key"),ident.get("coppia")
            entry={"indice":i,"token":row.get("token"),"pair_key":key,
                   "coppia":pair,"fonte":origin,"acquisito_utc":_iso(now),
                   "stato":"NON_ACQUISITO","status_kraken":None,"cambiamento":None,
                   "limite":"Lo stato di una coppia Kraken non è una notizia di delisting o prova di negoziabilità dell'account"}
            if isinstance(asset_pairs,dict) and asset_pairs and isinstance(key,str) and isinstance(pair,str):
                observed=asset_pairs.get(key)
                if observed is None:
                    entry["stato"]="COPPIA_NON_PRESENTE_NELLA_RISPOSTA"
                elif not isinstance(observed,dict) or observed.get("wsname")!=pair:
                    entry["stato"]="IDENTITA_COPPIA_INCOERENTE"
                elif observed.get("status") in KRAKEN_PAIR_STATES:
                    entry.update(stato="OSSERVATO",status_kraken=observed["status"])
                    earlier=old.get((group,key,pair))
                    if (earlier and earlier.get("stato")=="OSSERVATO"
                            and isinstance(earlier.get("status_kraken"),str)
                            and earlier["status_kraken"]!=observed["status"]):
                        entry["cambiamento"]={"prima":earlier["status_kraken"],
                            "dopo":observed["status"],"acquisito_precedente_utc":earlier.get("acquisito_utc"),
                            "acquisito_corrente_utc":_iso(now),
                            "limite":"Transizione osservata, causa ed evento di listing/delisting non attestati"}
                else:
                    entry["stato"]="STATUS_NON_CONFORME"
            out.append(entry)
        result[group]=out
    return result


def _spot_status_read(raw, items, now):
    if not isinstance(raw,dict):
        raise ValueError("Kraken public status not structured")
    result={}
    for group in ("posizioni","candidati","richiesti"):
        expected=items.get(group,[])
        rows=raw.get(group,[] if not expected else None)
        if not isinstance(rows,list) or len(rows)!=len(expected):
            raise ValueError("Kraken pair roster mismatch")
        out=[]
        for i,(entry,row) in enumerate(zip(rows,expected)):
            ident=row.get("identita") or {}
            if (not isinstance(entry,dict) or entry.get("indice")!=i
                    or entry.get("token")!=row.get("token")
                    or entry.get("pair_key")!=ident.get("pair_key")
                    or entry.get("coppia")!=ident.get("coppia")
                    or entry.get("fonte")!="https://api.kraken.com/0/public/AssetPairs"):
                raise ValueError("Kraken pair attribution mismatch")
            observed=_time(entry.get("acquisito_utc"))
            if not observed or observed>now+dt.timedelta(minutes=2):
                raise ValueError("Kraken pair observation clock")
            status=entry.get("status_kraken")
            if entry.get("stato")=="OSSERVATO" and (
                    status not in KRAKEN_PAIR_STATES):
                raise ValueError("Kraken pair status forged")
            change=entry.get("cambiamento")
            if change is not None and (
                    not isinstance(change,dict) or entry.get("stato")!="OSSERVATO"
                    or change.get("dopo")!=status or change.get("prima")==status
                    or change.get("acquisito_corrente_utc")!=entry.get("acquisito_utc")
                    or not _time(change.get("acquisito_precedente_utc"))):
                raise ValueError("Kraken transition forged")
            out.append(dict(entry,stato_alla_lettura=(
                "SCADUTO" if entry.get("stato")=="OSSERVATO"
                and now-observed>dt.timedelta(minutes=45)
                else entry.get("stato"))))
        result[group]=out
    return result


def _prior(previous, now):
    if not isinstance(previous, dict) or previous.get("schema") != SCHEMA:
        return {}
    stamp = _time(previous.get("acquisito_utc"))
    if not stamp or stamp > now + dt.timedelta(minutes=2) or now - stamp > dt.timedelta(days=30):
        return {}
    return previous



# Rotation pointers are operational bookkeeping, NOT market/source observations.
# Keep _prior()'s 30-day boundary unchanged for all economic evidence.
_ROTATION_CURSOR_KEYS=(
    "prossimo_progetto","prossima_emissione","prossima_issue",
    "prossimo_security","prossimo_indicatore","prossimo_schedule",
    "prossima_fonte_esterna","prossimo_kraken_status")


def _rotation_cursors(previous, now):
    """Recover only valid, primitive cursor fields, even if evidence expired."""
    if not isinstance(previous,dict) or previous.get("schema")!=SCHEMA:
        return {}
    stamp=_time(previous.get("acquisito_utc"))
    if not stamp or stamp>now+dt.timedelta(minutes=2):
        return {}
    return {name:previous[name] for name in _ROTATION_CURSOR_KEYS
            if isinstance(previous.get(name),str)}


def _eligible_cursor(cursors, name, eligible, *, successor=False):
    """Resolve against CURRENT approved sources; never map data to old projects.

    When a previously eligible project has been removed, the next lexical
    successor (if present) receives the turn; wrap to first otherwise.
    Unknown macro/feed IDs reset safely. No observation row is recovered.
    """
    value=cursors.get(name)
    if value in eligible:
        return value
    if (successor and isinstance(value,str)
            and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,79}",value)):
        return next((key for key in eligible if key>value),None)
    return None


def _cursor_after_attempt(cursors, name, next_cursor, attempted, eligible, *, project=False):
    """Never consume a valid pending turn when this family made no request.

    Off-roster project identifiers are preserved only if the curated catalog
    still binds that ID to THIS source family. When requests resume, selection
    rechecks the live roster before any GET; no stale observation is restored.
    """
    if attempted:
        return next_cursor
    pending=cursors.get(name)
    if isinstance(pending,str):
        if pending in eligible:
            return pending
        if project and COIN.fullmatch(pending):
            import kdd_economics as econ
            getter={"prossimo_progetto":_source_repo,
                    "prossima_emissione":_emission_descriptor,
                    "prossima_issue":_issue_repo,
                    "prossimo_security":_security_repo,
                    "prossimo_schedule":_schedule_descriptor}.get(name)
            if getter and any(x.get("id")==pending and getter(x)
                              for x in econ._CURATED.values()):
                return pending
    return next_cursor

def _supply_samples(roster, old, now):
    samples = {}
    for row in old.get("storico_supply", [])[:MAX_SAMPLES]:
        if not isinstance(row, dict):
            continue
        project = row.get("progetto_id")
        observed = _time(row.get("rilevato_utc"))
        if (project in roster and observed and now >= observed
                and now-observed <= dt.timedelta(days=30)
                and isinstance(row.get("offerta"), dict)):
            samples[(project, row.get("rilevato_utc"))] = row
    changes = []
    for project, desc in roster.items():
        fresh = next((r.get("fondamentali") for r in desc["rows"]
                      if isinstance(r.get("fondamentali"), dict)
                      and r["fondamentali"].get("stato") == "VERIFICATO"
                      and r["fondamentali"].get("origine") == "ACQUISIZIONE_PUBBLICA"
                      and __import__("kdd_economics").fundamental_source_valid(
                          r["fondamentali"].get("fonte"),project)), None)
        if not fresh or not _time(fresh.get("rilevato_utc")):
            continue
        t = fresh["rilevato_utc"]
        keys = ("offerta_circolante", "offerta_totale", "offerta_massima")
        vals = {k: fresh.get(k) for k in keys}
        if (any(v is not None and (type(v) not in (int,float) or not math.isfinite(v) or v < 0)
                for v in vals.values())):
            continue
        before = max((v for (p,old_t),v in samples.items() if p==project and
                      old_t != t and _time(old_t) < _time(t)),
                     key=lambda r:r["rilevato_utc"],default=None)
        if before:
            diff = {k:round(vals[k]-before["offerta"][k],9)
                    if vals[k] is not None and before["offerta"].get(k) is not None else None
                    for k in keys}
            changes.append({"progetto_id":project,"precedente_utc":before["rilevato_utc"],
                            "corrente_utc":t,"variazioni":diff,
                            "limite":"Cambiamenti supply riportati da aggregatore: non provano unlock, mint o vendita"})
        samples[(project,t)]={"progetto_id":project,"rilevato_utc":t,
                              "acquisito_utc":_iso(now),"offerta":vals,
                              "fonte":fresh["fonte"]}
    retained=sorted(samples.values(),key=lambda x:(x["rilevato_utc"],x["progetto_id"]),reverse=True)[:MAX_SAMPLES]
    return retained,changes[:30]


def collect(now, items, previous, fetch, *, network_allowed=True, asset_pairs=None, rpc_fetch=None, collect_project_issues=False, collect_kraken_status=False, skipped_reason="RATE_LIMIT",analytics_extended=False):
    """One shared, reusable, bounded producer for all current asset identities."""
    now = _utc(now)
    roster = _roster(items)
    old = _prior(previous, now)
    cursors = _rotation_cursors(previous, now)
    paused=("NON_ACQUISITO_FUORI_REFRESH" if skipped_reason=="FUORI_REFRESH"
            else "RINVIATO_RATE_LIMIT_HTTP_429")
    # A project removed from wallet/scanner has no active row; cache may
    # be retained for a later re-entry but cannot be assigned to a different ID.
    old_governance={x["progetto_id"]:x for x in old.get("progetti",[])
                    if isinstance(x,dict) and x.get("progetto_id") in roster}
    eligible=[p for p in roster if _source_repo(roster[p]["source"])]
    cursor=_eligible_cursor(cursors,"prossimo_progetto",eligible,successor=True)
    first=next((i for i,p in enumerate(eligible) if isinstance(cursor,str) and p>=cursor),0)
    selected=eligible[first:first+MAX_GOVERNANCE_CALLS] if network_allowed else []
    if network_allowed and len(selected)<min(MAX_GOVERNANCE_CALLS,len(eligible)):
        selected += eligible[:min(MAX_GOVERNANCE_CALLS,len(eligible))-len(selected)]
    next_project=(eligible[(first+len(selected))%len(eligible)] if eligible else None)
    rss_rows=None;rss_selected=[];rss_cursor=None
    if analytics_extended:
        tasks=sorted([(p,"repo") for p in eligible]+[(p,"rss") for p in roster if _rss_descriptor(roster[p]["source"])])
        prior_task=old.get("prossima_comunicazione_progetto")
        offset=next((i for i,t in enumerate(tasks) if list(t)==prior_task),0)
        chosen=(tasks[offset:]+tasks[:offset])[:MAX_GOVERNANCE_CALLS] if network_allowed else []
        selected=[p for p,t in chosen if t=="repo"]
        rss_selected=[p for p,t in chosen if t=="rss"]
        rss_cursor=list(tasks[(offset+len(chosen))%len(tasks)]) if tasks else None
    projects=[]
    used=0
    # Keep a bounded public event ledger through intervening rotation cycles.
    event_history={}
    for old_event in old.get("storico_eventi",[])[:MAX_SAMPLES]:
        if not isinstance(old_event,dict):
            continue
        project=old_event.get("progetto_id")
        doc=old_event.get("documento_id")
        t=_time(old_event.get("acquisito_utc"))
        if (project in roster and _source_repo(roster[project]["source"])
                and isinstance(doc,str) and doc.isdecimal()
                and t and dt.timedelta(0)<=now-t<=dt.timedelta(days=30)):
            event_history[(project,doc,old_event.get("aggiornato_fonte_utc"))]=old_event
    for project,desc in roster.items():
        official_repo=_source_repo(desc["source"])
        previous_row=old_governance.get(project)
        entry={"progetto_id":project,"progetto":desc["progetto"],
               "token_riferimento":desc["token"],"repository_governance":official_repo,
               "stato":"SENZA_FONTE_PRIMARIA_ASSOCIATA" if not official_repo else "RINVIATO_BUDGET",
               "eventi":[],"confronto":[],"acquisito_utc":None,
               "limite":"Il solo ticker non attribuisce una notizia o decisione"}
        if official_repo and project in selected:
            used+=1
            url=GITHUB+official_repo+"/pulls?state=all&sort=updated&direction=desc&per_page=6"
            payload,error=_fetch(fetch,url)
            events=_governance(payload,official_repo,now) if not error else None
            if events is None:
                entry.update(stato="FONTE_NON_DISPONIBILE",errore=error or "RISPOSTA_INCOERENTE")
            else:
                old_events={e["id"]:e for e in (previous_row or {}).get("eventi",[])
                            if isinstance(e,dict) and isinstance(e.get("id"),str)}
                differences=[{"id":e["id"],"prima":old_events[e["id"]].get("stato_documento"),
                              "dopo":e["stato_documento"]}
                             for e in events if e["id"] in old_events
                             and (old_events[e["id"]].get("stato_documento")!=e["stato_documento"]
                                  or old_events[e["id"]].get("aggiornato_fonte_utc")!=e["aggiornato_fonte_utc"])]
                entry.update(stato="OSSERVATO",eventi=events,confronto=differences,
                             acquisito_utc=_iso(now))
                for ev in events:
                    event_history[(project,ev["id"],ev["aggiornato_fonte_utc"])]={
                        "progetto_id":project,"documento_id":ev["id"],
                        "fonte":ev["fonte"],"pubblicato_utc":ev["pubblicato_utc"],
                        "aggiornato_fonte_utc":ev["aggiornato_fonte_utc"],
                        "acquisito_utc":_iso(now),"stato_documento":ev["stato_documento"],
                        "stato_decisione_rete":"NON_ATTESTATO"}
        elif official_repo and previous_row and previous_row.get("stato") in ("OSSERVATO","STORICO_NON_AGGIORNATO"):
            t=_time(previous_row.get("acquisito_utc"))
            if t and now-t<=dt.timedelta(days=7):
                entry.update(stato="STORICO_NON_AGGIORNATO",
                             eventi=previous_row.get("eventi",[])[:6],
                             acquisito_utc=previous_row["acquisito_utc"])
        if not network_allowed and entry["stato"]=="RINVIATO_BUDGET":
            entry.update(stato=paused,
                         limite=("Sorgenti non richieste fuori dal refresh KDD"
                                 if paused=="NON_ACQUISITO_FUORI_REFRESH"
                                 else "HTTP 429 upstream: nessuna richiesta supplementare"))
        projects.append(entry)
    if analytics_extended:
        rss_rows,extra=_collect_project_rss(roster,old,rss_selected,fetch,now,None if network_allowed else paused)
        used+=extra
    # KDD-18: one official on-chain inflation governor read per cycle,
    # only for projects explicitly bound to a catalogued primary RPC.
    # Same single-call family, including when a public RPC is unavailable.
    emission_eligible=[p for p in roster if
                       _emission_descriptor(roster[p]["source"]) in SUPPLY_POLICY_DOCUMENTS
                       or (_emission_descriptor(roster[p]["source"])==SOLANA_RPC and callable(rpc_fetch))]
    old_emission={x["progetto_id"]:x for x in old.get("politiche_emissioni",[])
                  if isinstance(x,dict) and x.get("progetto_id") in roster}
    emission_cursor=_eligible_cursor(cursors,"prossima_emissione",emission_eligible,successor=True)
    # Preserve the existing Solana turn on first use; thereafter the cursor
    # traverses every eligible project, including newly entering candidates.
    emission_start=next((i for i,p in enumerate(emission_eligible)
                         if p==(emission_cursor or "solana")),0)
    emission_selected=(emission_eligible[emission_start:emission_start+MAX_EMISSION_CALLS]
                       if network_allowed else [])
    emission_next=(emission_eligible[(emission_start+len(emission_selected))%len(emission_eligible)]
                   if emission_eligible else None)
    emissions=[]
    for project in roster:
        bound=_emission_descriptor(roster[project]["source"])
        row={"progetto_id":project,
             "stato":"SENZA_FONTE_PRIMARIA_ASSOCIATA" if not bound else "RINVIATO_BUDGET",
             "fonte":bound,"valori":None,"acquisito_utc":None,
             "stato_unlock":"NON_ATTESTATO","vendita":"NON_ATTESTATA",
             "limite":"Parametri di emissione non attestano unlock o vendita"}
        if bound and project in emission_selected:
            used+=1
            try:
                if bound==SOLANA_RPC:
                    response=rpc_fetch(SOLANA_RPC,{"jsonrpc":"2.0","id":1,
                        "method":"getInflationGovernor","params":[{"commitment":"finalized"}]})
                    observed=_solana_governor(response,now)
                else:
                    digest={}
                    document,error=_fetch(fetch,bound,json_data=False,digest_out=digest)
                    observed=_policy_document(document,bound,now,digest.get("sha256"))
            except Exception:
                observed=None
            if observed is None:
                row.update(stato="FONTE_NON_DISPONIBILE")
            else:
                row.update(observed)
                former=old_emission.get(project)
                if (bound==SOLANA_RPC and former and former.get("stato") in ("OSSERVATO","STORICO_NON_AGGIORNATO")
                        and former.get("valori") is not None
                        and former.get("valori")!=observed["valori"]):
                    row["confronto"]={"precedente_utc":former.get("acquisito_utc"),
                                     "cambiati":[k for k in observed["valori"]
                                                if (former.get("valori") or {}).get(k)!=observed["valori"][k]],
                                     "limite":"Variazione parametri policy: non prova emissione osservata o vendita"}
        elif bound:
            former=old_emission.get(project)
            if former and former.get("stato") in ("OSSERVATO","STORICO_NON_AGGIORNATO"):
                t=_time(former.get("acquisito_utc"))
                if t and dt.timedelta(0)<=now-t<=dt.timedelta(days=14):
                    row.update(former,stato="STORICO_NON_AGGIORNATO")
            if not network_allowed and row["stato"]=="RINVIATO_BUDGET":
                row["stato"]=paused
        emissions.append(row)
    # KDD-20: labelled technical issues from the project's registered
    # repository. Distinct from GHSA advisories and documentation PRs.
    issue_projects=[key for key in roster if _issue_repo(roster[key]["source"])]
    past_issues={x["progetto_id"]:x for x in old.get("segnalazioni_repo",[])
                 if isinstance(x,dict) and x.get("progetto_id") in roster}
    old_issue_cursor=_eligible_cursor(cursors,"prossima_issue",issue_projects,successor=True)
    issue_start=next((i for i,project in enumerate(issue_projects)
                      if isinstance(old_issue_cursor,str) and project>=old_issue_cursor),0)
    issue_selected=(issue_projects[issue_start:issue_start+MAX_ISSUE_CALLS]
                    if network_allowed and collect_project_issues else [])
    next_issue=(issue_projects[(issue_start+len(issue_selected))%len(issue_projects)]
                if issue_projects else None)
    issues=[]
    for project in roster:
        repo=_issue_repo(roster[project]["source"])
        row={"progetto_id":project,"repository_issue":repo,"acquisito_utc":None,
             "stato":"SENZA_REPOSITORY" if not repo else "NON_RICHIESTO",
             "eventi":[],"limite":"Campione senza issue etichettate non prova assenza di incidenti"}
        if repo and project in issue_selected:
            used+=1
            url=GITHUB+repo+"/issues?state=all&sort=updated&per_page=12"
            payload,error=_fetch(fetch,url)
            parsed=_labelled_issues(payload,repo,now) if not error else None
            if parsed is None:
                row.update(stato="FONTE_NON_DISPONIBILE",errore=error or "RISPOSTA_INCOERENTE")
            else:
                row.update(stato="OSSERVATO" if parsed else "NESSUNA_ISSUE_NEL_CAMPIONE",
                           acquisito_utc=_iso(now),eventi=parsed)
        elif repo and collect_project_issues:
            before=past_issues.get(project)
            if before and before.get("stato") in ("OSSERVATO","NESSUNA_ISSUE_NEL_CAMPIONE","STORICO"):
                last=_time(before.get("acquisito_utc"))
                if last and dt.timedelta(0)<=now-last<=dt.timedelta(days=14):
                    row.update(stato="STORICO",acquisito_utc=before["acquisito_utc"],
                               eventi=before.get("eventi",[])[:8])
            if not network_allowed and row["stato"]=="NON_RICHIESTO":
                row["stato"]=paused
            elif row["stato"]=="NON_RICHIESTO":
                row["stato"]="RINVIATO_BUDGET"
        issues.append(row)
    # KDD-20: independent capped rotation of repository security advisories.
    # PR #66 acquires issue labels, not published GHSA alerts; no duplication.
    security_eligible=[p for p in roster if _security_repo(roster[p]["source"])]
    prior_security={e["progetto_id"]:e for e in old.get("avvisi_repository",[])
                    if isinstance(e,dict) and e.get("progetto_id") in roster}
    next_s=_eligible_cursor(cursors,"prossimo_security",security_eligible,successor=True)
    start_s=next((i for i,p in enumerate(security_eligible)
                  if isinstance(next_s,str) and p>=next_s),0)
    chosen_s=(security_eligible[start_s:start_s+1] if network_allowed else [])
    sec_cursor=(security_eligible[(start_s+len(chosen_s))%len(security_eligible)]
                if security_eligible else None)
    advisories=[]
    for project in roster:
        r=_security_repo(roster[project]["source"])
        row={"progetto_id":project,"repository_sicurezza":r,"stato":
             "SENZA_REPOSITORY" if r is None else "RINVIATO_BUDGET",
             "acquisito_utc":None,"avvisi":[],"limite":"Campione vuoto non equivale a sicurezza provata"}
        if r and project in chosen_s:
            used+=1
            result,err=_fetch(fetch,GITHUB+r+"/security-advisories?per_page=5")
            parsed=_security_events(result,r,now) if not err else None
            if parsed is None:
                row.update(stato="FONTE_NON_DISPONIBILE",errore=err or "RISPOSTA_NON_CONFORME")
            else:
                row.update(stato="OSSERVATO" if parsed else "NESSUN_AVVISO_NEL_CAMPIONE",
                           acquisito_utc=_iso(now),avvisi=parsed)
        elif r:
            previous=prior_security.get(project)
            if previous and previous.get("stato") in (
                    "OSSERVATO","STORICO","NESSUN_AVVISO_NEL_CAMPIONE"):
                observed=_time(previous.get("acquisito_utc"))
                if observed and dt.timedelta(0)<=now-observed<=dt.timedelta(days=14):
                    row.update(stato="STORICO",acquisito_utc=previous["acquisito_utc"],
                               avvisi=previous.get("avvisi",[])[:5])
            if not network_allowed and row["stato"]=="RINVIATO_BUDGET":
                row["stato"]=paused
        advisories.append(row)
    # ECB source rotation is independent from project and wallet membership.
    series=MACRO_SERIES+US_MACRO_SERIES if analytics_extended else MACRO_SERIES
    past_macro={x["id"]:x for x in old.get("indicatori_macro",[])
                if isinstance(x,dict) and x.get("id") in [s[0] for s in series]}
    macro_cursor=_eligible_cursor(cursors,"prossimo_indicatore",[s[0] for s in series])
    pick=next((i for i,s in enumerate(series) if s[0]==macro_cursor),0)
    spec=series[pick]
    url=_series_url(spec)
    if network_allowed:
        used+=1
        raw,error=_fetch(fetch,url,json_data=False)
        current=(_cftc_btc_tff(raw,spec,now)
                 if spec[0] in CFTC_KNOWN else _fred_csv(raw,spec,now) if spec[1]=="FRED" else _ecb_csv(raw,spec,now)) if not error else None
    else:
        error=paused
        current=None
    if current is None:
        current={"id":spec[0],"serie":spec[1]+"."+spec[2],"fonte":url,
                 "stato":"FONTE_NON_DISPONIBILE","motivo":error or "CSV_INCOERENTE",
                 "acquisito_utc":_iso(now),"valore":None,"unita":spec[3],
                 "limite":"Dato non acquisito, mai assimilare a zero"}
    # A revisited official series may be compared with the prior source
    # observation; never equate this with surprise versus market consensus.
    previous_macro=past_macro.get(spec[0])
    if (current.get("stato")=="OSSERVATO" and isinstance(previous_macro,dict)
            and previous_macro.get("stato") in ("OSSERVATO","STORICO_NON_AGGIORNATO")
            and previous_macro.get("fonte")==current.get("fonte")
            and isinstance(previous_macro.get("periodo"),str)
            and previous_macro["periodo"]<=current["periodo"]
            and type(previous_macro.get("valore")) in (int,float)
            and math.isfinite(previous_macro["valore"])
            and _time(previous_macro.get("acquisito_utc"))):
        current["confronto_precedente"]={
            "periodo":previous_macro["periodo"],"valore":previous_macro["valore"],
            "acquisito_utc":previous_macro["acquisito_utc"]}
        current["delta_dalla_rilevazione_precedente"]=round(
            current["valore"]-previous_macro["valore"],7)
        current["limite_confronto"]="Delta tra osservazioni della stessa serie, non sorpresa rispetto al consenso e non reazione di mercato"
    macro=[]
    for s in series:
        if s[0]==spec[0]:
            macro.append(current)
        elif s[0] in past_macro:
            retained=dict(past_macro[s[0]])
            if retained.get("valore") is not None:
                retained["stato"]="STORICO_NON_AGGIORNATO"
            # A previous budget deferral was NEVER a provider failure.
            elif retained.get("stato") not in ("RINVIATO_BUDGET","RINVIATO_RATE_LIMIT_HTTP_429"):
                retained["stato"]="FONTE_NON_DISPONIBILE"
            macro.append(retained)
        else:
            macro.append({"id":s[0],"serie":s[1]+"."+s[2],"fonte":_series_url(s),
                          "stato":"RINVIATO_BUDGET","valore":None,"unita":s[3]})
    # Optional primary machine-readable schedule, only when explicitly bound
    # in catalog data; never reconstruct a calendar from FDV or CoinGecko supply.
    schedules=[]
    schedule_candidates=[p for p in roster if _schedule_descriptor(roster[p]["source"])]
    sch_cursor=_eligible_cursor(cursors,"prossimo_schedule",schedule_candidates,successor=True)
    sch_first=next((i for i,p in enumerate(schedule_candidates)
                    if isinstance(sch_cursor,str) and p>=sch_cursor),0)
    sch_selected=schedule_candidates[sch_first:sch_first+MAX_SCHEDULE_CALLS] if network_allowed else []
    sch_next=(schedule_candidates[(sch_first+len(sch_selected))%len(schedule_candidates)]
              if schedule_candidates else None)
    previous_schedules={x["progetto_id"]:x for x in old.get("calendari",[])
                        if isinstance(x,dict) and x.get("progetto_id") in roster}
    for project in roster:
        descriptor=_schedule_descriptor(roster[project]["source"])
        row={"progetto_id":project,"stato":"SENZA_CALENDARIO_PRIMARIO",
             "fonte":None,"eventi":[],"limite":"Supply e FDV non sono un calendario unlock"}
        if descriptor and project in sch_selected:
            used+=1
            schedule_digest={}
            if descriptor.get("format")==MONTHLY_FORMAT:
                url=descriptor["url"]
                raw,error=_fetch(fetch,url)
                result=_official_monthly(raw,project,descriptor,now) if not error else None
            elif descriptor.get("format")==STRK_UNLOCK_FORMAT:
                url=STRK_URL
                raw,error=_fetch(fetch,url,json_data=False,digest_out=schedule_digest)
                result=_strk_primary_schedule(raw,project,descriptor,now) if not error else None
            elif descriptor.get("format")==ARB_VESTING_FORMAT:
                url=ARB_VESTING_URL
                raw,error=_fetch(fetch,url,json_data=False,digest_out=schedule_digest)
                result=_arb_vesting_document(raw,project,descriptor,now) if not error else None
            else:
                url=("https://raw.githubusercontent.com/"+descriptor["repository"]+"/"+
                     quote(descriptor["ref"],safe="")+"/"+descriptor["path"])
                raw,error=_fetch(fetch,url)
                result=_official_schedule(raw,project,url,now) if not error else None
            if result:
                row.update(result)
                # This digest is of the document text returned through the
                # source producer, not a signature from the project.
                if isinstance(raw,str):
                    row["sha256_documento"]=schedule_digest.get("sha256")
                    row["stato_acquisizione"]="RISPOSTA_PUBBLICA_RICEVUTA_DAL_PRODUTTORE"
            else:
                # A failed recheck does not erase the last attributable plan.
                # Retain it as historical, never as a newly confirmed unlock.
                former=previous_schedules.get(project)
                historical_states={
                    "DOCUMENTO_PRIMARIO_CON_SCHEDULE":"STORICO_DA_RICONFERMARE",
                    "STORICO_DA_RICONFERMARE":"STORICO_DA_RICONFERMARE",
                    "PROIEZIONE_PRIMARIA_NON_UNLOCK":"PROIEZIONE_STORICA",
                    "PROIEZIONE_STORICA":"PROIEZIONE_STORICA",
                    "DOCUMENTO_PRIMARIO_REGOLA_VESTING":"REGOLA_VESTING_STORICA",
                    "REGOLA_VESTING_STORICA":"REGOLA_VESTING_STORICA",
                    "DOCUMENTO_PRIMARIO_CON_MASSIMI_DATATI":"MASSIMI_DATATI_STORICI",
                    "MASSIMI_DATATI_STORICI":"MASSIMI_DATATI_STORICI"}
                historical=historical_states.get(former.get("stato")) if isinstance(former,dict) else None
                observed=_time(former.get("acquisito_utc")) if isinstance(former,dict) else None
                if (historical and former.get("fonte")==url and observed
                        and dt.timedelta(0)<=now-observed<=dt.timedelta(days=30)):
                    row.update(former,stato=historical,
                               ultimo_tentativo={"stato":"FONTE_NON_DISPONIBILE",
                                   "acquisito_utc":_iso(now),
                                   "motivo":error or "SCHEDULE_NON_ATTESTATO"})
                else:
                    row.update(stato="FONTE_NON_DISPONIBILE",fonte=url,
                               motivo=error or "SCHEDULE_NON_ATTESTATO")
        elif descriptor:
            history=previous_schedules.get(project)
            if history and history.get("stato") in (
                    "DOCUMENTO_PRIMARIO_CON_SCHEDULE","STORICO_DA_RICONFERMARE",
                    "PROIEZIONE_PRIMARIA_NON_UNLOCK","PROIEZIONE_STORICA",
                    "DOCUMENTO_PRIMARIO_REGOLA_VESTING","REGOLA_VESTING_STORICA",
                    "DOCUMENTO_PRIMARIO_CON_MASSIMI_DATATI","MASSIMI_DATATI_STORICI"):
                row.update(history,stato=("PROIEZIONE_STORICA"
                           if history.get("stato") in ("PROIEZIONE_PRIMARIA_NON_UNLOCK","PROIEZIONE_STORICA")
                           else "REGOLA_VESTING_STORICA"
                           if history.get("stato") in ("DOCUMENTO_PRIMARIO_REGOLA_VESTING","REGOLA_VESTING_STORICA")
                           else "MASSIMI_DATATI_STORICI"
                           if history.get("stato") in ("DOCUMENTO_PRIMARIO_CON_MASSIMI_DATATI","MASSIMI_DATATI_STORICI")
                           else "STORICO_DA_RICONFERMARE"))
            else:
                row.update(stato=paused if not network_allowed
                           else "RINVIATO_BUDGET")
        schedules.append(row)
    # Compare the published parameters, not a rolling display window.
    changes_calendar=[]
    for row in schedules:
        former=previous_schedules.get(row["progetto_id"])
        state=row.get("stato")
        if (not isinstance(former,dict) or state not in (
                "PROIEZIONE_PRIMARIA_NON_UNLOCK","DOCUMENTO_PRIMARIO_CON_SCHEDULE",
                "DOCUMENTO_PRIMARIO_REGOLA_VESTING",
                "DOCUMENTO_PRIMARIO_CON_MASSIMI_DATATI")
                or former.get("fonte")!=row.get("fonte")
                or not _time(former.get("acquisito_utc"))
                or former.get("stato") not in (
                    state,"PROIEZIONE_STORICA","STORICO_DA_RICONFERMARE",
                    "REGOLA_VESTING_STORICA","MASSIMI_DATATI_STORICI")):
            continue
        key=("stime_mensili" if state=="PROIEZIONE_PRIMARIA_NON_UNLOCK" else
             "regole" if state=="DOCUMENTO_PRIMARIO_REGOLA_VESTING" else
             "regole_ufficiali" if state=="DOCUMENTO_PRIMARIO_CON_MASSIMI_DATATI"
             else "eventi")
        before,after=former.get(key),row.get(key)
        if before!=after:
            changes_calendar.append({"progetto_id":row["progetto_id"],
                "fonte":row["fonte"],"stato":"REVISIONE_DOCUMENTO_ECONOMICO",
                "tipo_documento":state,"campo_variato":key,
                "valore_precedente":before,"valore_corrente":after,
                "acquisizione_precedente_utc":former["acquisito_utc"],
                "acquisizione_corrente_utc":row["acquisito_utc"],
                "limite":"Documento aggiornato; non prova rilascio, circolazione o vendita"})
    # Two first-party Statuspage endpoints, one public GET per real refresh.
    # Do not invent a listing event from AssetPairs alone.
    macro_specs=MACRO_RELEASE_FEEDS+((UK_MACRO_RELEASE_FEED,) if analytics_extended else ())
    cycle=KRAKEN_STATUS_FEEDS+FINANCIAL_FEEDS+macro_specs
    status_names=[feed[0] for feed in cycle]
    status_cursor=(_eligible_cursor(cursors,"prossima_fonte_esterna",status_names)
                   or _eligible_cursor(cursors,"prossimo_kraken_status",status_names))
    kix=next((i for i,f in enumerate(cycle)
              if f[0]==status_cursor),0)
    selected_status=(cycle[kix]
                     if network_allowed and collect_kraken_status else None)
    old_status={x.get("id"):x for x in old.get("comunicazioni_kraken",[])
                if isinstance(x,dict)}
    market_notices=[]
    for feed in KRAKEN_STATUS_FEEDS:
        kind,url,_=feed
        former=old_status.get(kind)
        row={"id":kind,"fonte":url,"stato":"RINVIATO_BUDGET",
             "eventi":[],"acquisito_utc":None,
             "limite":"Non consultato in questo ciclo"}
        if selected_status and selected_status[0]==kind:
            used+=1
            payload,error=_fetch(fetch,url)
            events=_kraken_market_announcements(payload,feed,roster,now) if not error else None
            if events is None:
                old_time=_time(former.get("acquisito_utc")) if isinstance(former,dict) else None
                if (old_time and former.get("fonte")==url
                        and former.get("stato") in (
                            "OSSERVATO","NESSUN_EVENTO_NEL_CAMPIONE","STORICO_NON_AGGIORNATO")
                        and dt.timedelta(0)<=now-old_time<=dt.timedelta(days=30)):
                    row.update(former,stato="STORICO_NON_AGGIORNATO",
                               ultimo_tentativo={"stato":"FONTE_NON_DISPONIBILE",
                                   "acquisito_utc":_iso(now),
                                   "motivo":error or "FONTE_NON_CONFORME"})
                else:
                    row.update(stato="FONTE_NON_DISPONIBILE",
                               motivo=error or "FONTE_NON_CONFORME")
            else:
                before={e["id"]+":"+e["token"]:e for e in (former or {}).get("eventi",[])
                        if isinstance(e,dict)}
                # A truncated/rotating public Statuspage response can omit a
                # previously observed, still-future notice. Preserve it as
                # explicitly UNCONFIRMED historical data, never as newly fetched.
                seen={(e["id"],e["token"]) for e in events}
                for old_event in before.values():
                    if (old_event.get("tipo")=="DELISTING_COMUNICATO"
                            and _kraken_notice_temporal(old_event,now)=="FUTURO_PROGRAMMATO"
                            and (old_event.get("id"),old_event.get("token")) not in seen
                            and len(events)<20):
                        historic=dict(old_event,conferma_ultimo_refresh="NON_RICONFERMATO",
                                      acquisito_originale_utc=(old_event.get("acquisito_originale_utc") or (former or {}).get("acquisito_utc")))
                        events.append(historic)
                row.update(stato="OSSERVATO" if events else "NESSUN_EVENTO_NEL_CAMPIONE",
                           eventi=events,acquisito_utc=_iso(now),
                           limite="Campione di comunicazioni ufficiali; assenza di asset nominati non prova assenza di eventi")
                changes=[{"id":e["id"],"token":e["token"],
                          "prima":before[e["id"]+":"+e["token"]]["stato_pubblicato"],
                          "dopo":e["stato_pubblicato"]}
                         for e in events
                         if e["id"]+":"+e["token"] in before
                         and before[e["id"]+":"+e["token"]].get("stato_pubblicato")!=e["stato_pubblicato"]]
                row["cambiamenti"]=changes
        elif former and former.get("stato") in (
                "OSSERVATO","NESSUN_EVENTO_NEL_CAMPIONE","STORICO_NON_AGGIORNATO"):
            row.update(former,stato="STORICO_NON_AGGIORNATO")
        elif not network_allowed:
            row["stato"]=paused
        market_notices.append(row)
    # Reuse exactly the one extra GET: official market reports and ETF/stablecoin
    # sources share a five-turn rotation, never a second data-feed scheduler.
    old_finance={x.get("id"):x for x in old.get("flussi_finanziari",[])
                 if isinstance(x,dict)}
    financial=[]
    for id,url,kind in FINANCIAL_FEEDS:
        before=old_finance.get(id)
        point={"id":id,"fonte":url,"categoria":kind,"stato":"RINVIATO_BUDGET",
               "dati":None,"acquisito_utc":None,"limite":"Fonte non consultata nel ciclo"}
        if selected_status and selected_status[0]==id:
            used+=1
            payload,error=_fetch(fetch,url,json_data=(id=="STABLECOIN_LLAMA"))
            data=(None if error else _etf_farside(payload,id,now)
                  if id.startswith("ETF_") else _stablecoin_llama(payload,now))
            if data is None:
                # Distinguish source outage from an absent observation: retain
                # the dated prior sample, without refreshing its evidential age.
                old_time=_time(before.get("acquisito_utc")) if isinstance(before,dict) else None
                if (old_time and before.get("fonte")==url and before.get("categoria")==kind
                        and isinstance(before.get("dati"),dict)
                        and before.get("stato") in ("OSSERVATO","STORICO_NON_AGGIORNATO")
                        and dt.timedelta(0)<=now-old_time<=dt.timedelta(days=30)):
                    point.update(before,stato="STORICO_NON_AGGIORNATO",
                                 ultimo_tentativo={"stato":"FONTE_NON_DISPONIBILE",
                                     "acquisito_utc":_iso(now),
                                     "motivo":error or "FORMATO_NON_VERIFICATO"})
                else:
                    point.update(stato="FONTE_NON_DISPONIBILE",
                                 motivo=error or "FORMATO_NON_VERIFICATO")
            else:
                point.update(stato="OSSERVATO",dati=data,
                             acquisito_utc=_iso(now),limite=data["limite"])
                if (isinstance(before,dict) and isinstance(before.get("dati"),dict)
                        and before.get("stato") in ("OSSERVATO","STORICO_NON_AGGIORNATO")
                        and _time(before.get("acquisito_utc"))
                        and before["dati"]!=data):
                    point["confronto_precedente"]={
                        "acquisito_utc":before["acquisito_utc"],
                        "valore":before["dati"].get("valore"),
                        "periodo":before["dati"].get("periodo")}
                    if id.startswith("ETF_"):
                        point["delta_osservazioni"]=round(
                            data["valore"]-before["dati"]["valore"],4)
                    else:
                        old_map={x["chain"]:x["supply_stablecoin_usd"]
                                 for x in before["dati"].get("top_chain",[])}
                        point["confronto_catene"]=[{
                            "chain":x["chain"],"delta_usd":round(
                                x["supply_stablecoin_usd"]-old_map[x["chain"]],2)}
                            for x in data["top_chain"] if x["chain"] in old_map]
        elif isinstance(before,dict) and isinstance(before.get("dati"),dict):
            point.update(before,stato="STORICO_NON_AGGIORNATO")
        elif not network_allowed:
            point["stato"]=paused
        financial.append(point)
    # KDD-21: rotate first-party Fed and Council RSS with the EXISTING single
    # external-source GET, not a second scheduler or higher request ceiling.
    old_macro_releases={x.get("id"):x for x in old.get("eventi_macro_ufficiali",[])
                        if isinstance(x,dict)}
    macro_releases=[]
    for feed in macro_specs:
        fid,url,category=feed
        previous=old_macro_releases.get(fid)
        result={"id":fid,"fonte":url,"categoria":category,
                "stato":"RINVIATO_BUDGET","eventi":[],"acquisito_utc":None,
                "limite":"Titolo del comunicato non dimostra attuazione o effetto sul mercato"}
        if selected_status and selected_status[0]==fid:
            used+=1
            macro_digest={}
            raw,error=_fetch(fetch,url,json_data=False,digest_out=macro_digest)
            events=(_uk_macro_news(raw,now) if fid=="UK_SANCTIONS_NEWS" else _macro_official_rss(raw,feed,now)) if not error else None
            if events is not None:
                result.update(stato="OSSERVATO" if events else "NESSUN_EVENTO_PERTINENTE_NEL_CAMPIONE",
                              eventi=events,acquisito_utc=_iso(now),
                              stato_acquisizione="RISPOSTA_PUBBLICA_RICEVUTA_DAL_PRODUTTORE",
                              sha256_feed_originale=macro_digest.get("sha256"),
                              limite="Campione bounded di fonti ufficiali: nessun impatto automatico sul mercato crypto")
            else:
                earlier=_time(previous.get("acquisito_utc")) if isinstance(previous,dict) else None
                if (earlier and previous.get("fonte")==url
                        and previous.get("stato") in ("OSSERVATO","STORICO_NON_AGGIORNATO",
                                                     "NESSUN_EVENTO_PERTINENTE_NEL_CAMPIONE")
                        and dt.timedelta(0)<=now-earlier<=dt.timedelta(days=14)):
                    result.update(previous,stato="STORICO_NON_AGGIORNATO",
                                  ultimo_tentativo={"stato":"FONTE_NON_DISPONIBILE",
                                                   "acquisito_utc":_iso(now),
                                                   "motivo":error or "XML_NON_VERIFICATO"})
                else:
                    result.update(stato="FONTE_NON_DISPONIBILE",
                                  motivo=error or "XML_NON_VERIFICATO")
        elif isinstance(previous,dict) and previous.get("fonte")==url:
            acquired=_time(previous.get("acquisito_utc"))
            if (acquired and dt.timedelta(0)<=now-acquired<=dt.timedelta(days=14)
                    and previous.get("stato") in ("OSSERVATO","STORICO_NON_AGGIORNATO",
                                                  "NESSUN_EVENTO_PERTINENTE_NEL_CAMPIONE")):
                result.update(previous,stato="STORICO_NON_AGGIORNATO")
        elif not network_allowed:
            result["stato"]=paused
        macro_releases.append(result)
    history,changes=_supply_samples(roster,old,now)
    retained_events=sorted(event_history.values(),key=lambda r:(r["acquisito_utc"],r["progetto_id"],r["documento_id"]),reverse=True)[:MAX_SAMPLES]
    kraken_status=_spot_status(now,items,asset_pairs,old)
    next_status=_cursor_after_attempt(cursors,"prossima_fonte_esterna",
        cycle[(kix+(1 if selected_status else 0))%len(cycle)][0],
        bool(selected_status),status_names)
    if not selected_status and next_status not in status_names:
        next_status=_cursor_after_attempt(cursors,"prossimo_kraken_status",
            status_names[0],False,status_names)
    return {"schema":SCHEMA,"acquisito_utc":_iso(now),"progetti":projects,
            **({"comunicazioni_progetto":rss_rows,"prossima_comunicazione_progetto":rss_cursor} if analytics_extended else {}),
            "stati_coppie_kraken":kraken_status,
            "avvisi_repository":advisories,"prossimo_security":_cursor_after_attempt(cursors,"prossimo_security",sec_cursor, bool(chosen_s),security_eligible,project=True),
            "segnalazioni_repo":issues,"prossima_issue":_cursor_after_attempt(cursors,"prossima_issue",next_issue,bool(issue_selected),issue_projects,project=True),
            "versione_politiche_offerta":"v002",
            "politiche_emissioni":emissions,"prossima_emissione":_cursor_after_attempt(cursors,"prossima_emissione",emission_next,bool(emission_selected),emission_eligible,project=True),
            "indicatori_macro":macro,"calendari":schedules,
            "comunicazioni_kraken":market_notices,
            "prossimo_kraken_status":next_status,
            "prossima_fonte_esterna":next_status,
            "flussi_finanziari":financial,
            "eventi_macro_ufficiali":macro_releases,
            "revisioni_piani":changes_calendar,
            "storico_supply":history,"variazioni_supply":changes,
            "storico_eventi":retained_events,
            "prossimo_progetto":_cursor_after_attempt(cursors,"prossimo_progetto",next_project,bool(selected),eligible,project=True),
            "prossimo_indicatore":_cursor_after_attempt(cursors,"prossimo_indicatore",series[(pick+(1 if network_allowed else 0))%len(series)][0],network_allowed,[s[0] for s in series]),
            "prossimo_schedule":_cursor_after_attempt(cursors,"prossimo_schedule",sch_next,bool(sch_selected),schedule_candidates,project=True),
            "richieste_pubbliche":used,"limite_richieste":MAX_GOVERNANCE_CALLS+MAX_MACRO_CALLS+MAX_SCHEDULE_CALLS+MAX_SECURITY_CALLS+MAX_EMISSION_CALLS+MAX_ISSUE_CALLS+MAX_STATUS_CALLS,
            "limite":"Campioni pubblici: proposal != approvazione; unlock != circolazione != vendita; nessuna direzione di mercato inferita"}


def decision_review(evidence, row, group):
    """Condense *already read-time-validated* primary facts for one asset row.

    This is a view of the same economic monitor, not another source producer.
    A documented proposal, advisory or plan is never relabelled as an actual
    exploit, network activation, unlock, sale, price cause or trading signal.
    """
    identity=row.get("identita") if isinstance(row,dict) else None
    identity=identity if isinstance(identity,dict) else {}
    token=row.get("token") if isinstance(row,dict) else None
    pid=identity.get("coingecko_id")
    base={"token":token,"coppia":identity.get("coppia"),"progetto_id":pid,
          "stato":"NESSUNA_EVIDENZA_PRIMARIA_ATTUALE","fatti":[],
          "ipotesi_non_attestata":None,"controipotesi":None,
          "condizione_di_riesame":"Acquisire o rivalidare una fonte primaria attribuibile al progetto",
          "limite":"L'assenza di un fatto nel campione non prova sicurezza, crescita o peggioramento"}
    if (identity.get("stato")!="IDENTITA_VERIFICATA_DA_CATALOGO"
            or not isinstance(pid,str)):
        # A previously verified market can become restricted. The online-only
        # project catalogue then *rightly* refuses to verify the project.
        # An exact, current AssetPairs observation remains usable solely as
        # a pair-status fact: never restore old project/supply assertions.
        pairs=evidence.get("stati_coppie_kraken")
        group_rows=pairs.get(group) if isinstance(pairs,dict) else None
        match=next((x for x in group_rows if isinstance(x,dict)
                    and x.get("indice")==row.get("indice")
                    and x.get("token")==token
                    and x.get("pair_key")==identity.get("pair_key")
                    and x.get("coppia")==identity.get("coppia")
                    and x.get("stato_alla_lettura")=="OSSERVATO"),
                   None) if isinstance(group_rows,list) else None
        if match:
            status=match["status_kraken"]
            fact={"tipo":"STATO_COPPIA_KRAKEN",
                  "fatto":"Kraken AssetPairs segnala "+status+" per "+str(match["coppia"]),
                  "fonte":match["fonte"],"pubblicato_o_periodo_utc":None,
                  "acquisito_utc":match["acquisito_utc"],
                  "stato_prova":"SOLO_COPPIA_NON_PROGETTO",
                  "dettaglio":{"status":status,"cambiamento":match.get("cambiamento")},
                  "limite":"Risposta pubblica di coppia; progetto, account e motivi dello stato non verificati"}
            return dict(base,stato="SOLO_COPPIA_KRAKEN_VERIFICATA",
                progetto_id=None,fatti=[fact],
                ipotesi_non_attestata=(
                    "Le limitazioni della coppia potrebbero condizionare eventuali operazioni"
                    if status!="online" else
                    "L'indicazione online non prova l'accessibilità sul conto"),
                controipotesi="Lo stato della coppia non identifica il progetto e non prova un delisting",
                condizione_di_riesame="Verificare nuovamente AssetPairs, identità progetto e condizioni del conto")
        return dict(base,stato="IDENTITA_NON_VERIFICATA",
                    condizione_di_riesame="Verificare identità Kraken/progetto prima di attribuire eventi")
    def by_project(family):
        rows=evidence.get(family)
        if not isinstance(rows,list): return {}
        return next((x for x in rows if isinstance(x,dict) and x.get("progetto_id")==pid),{})
    facts=[]
    def add(kind,fact,source,observed,acquired,proof,limit,details=None):
        if not isinstance(source,str) or not source.startswith("https://"):
            return
        facts.append({"tipo":kind,"fatto":fact,"fonte":source,
                      "pubblicato_o_periodo_utc":observed,
                      "acquisito_utc":acquired,"stato_prova":proof,
                      "dettaglio":details,"limite":limit})
    for notice in evidence.get("comunicazioni_kraken") or []:
        if (not isinstance(notice,dict) or notice.get("stato_alla_lettura")
                not in ("OSSERVATO","STORICO_NON_AGGIORNATO")):
            continue
        historical=notice["stato_alla_lettura"]!="OSSERVATO"
        for e in notice.get("eventi",[]):
            if e.get("token")!=token: continue
            event_historical=historical or e.get("conferma_ultimo_refresh")=="NON_RICONFERMATO"
            temporal=e.get("rilevanza_temporale_alla_lettura",
                           _kraken_notice_temporal(e,_time(evidence.get("letto_utc")) or
                                                   _time(notice.get("acquisito_utc"))))
            completed=temporal=="CONCLUSO"
            future=temporal=="FUTURO_PROGRAMMATO"
            wording=("La Statuspage ha chiuso l'annuncio; non prova l'effettiva esecuzione sul conto"
                     if completed else
                     "Un delisting e programmato secondo il calendario pubblicato; esecuzione non attestata"
                     if e.get("tipo")=="DELISTING_COMUNICATO" and future else
                     "Il calendario del delisting e scaduto senza prova dell'esecuzione effettiva"
                     if e.get("tipo")=="DELISTING_COMUNICATO" and
                        temporal=="SCADENZA_SUPERATA_ESECUZIONE_NON_ATTESTATA" else
                     "Kraken ha pubblicato un avviso senza scadenza operativa verificabile"
                     if e.get("tipo")=="DELISTING_COMUNICATO" else
                     "Kraken ha pubblicato un evento di servizio attribuito a questo asset")
            add("ANNUNCIO_UFFICIALE_KRAKEN",
                ("Ultimo annuncio storico non riconfermato: "+wording
                 if event_historical else wording),
                e.get("fonte"),e.get("aggiornato_fonte_utc"),
                notice.get("acquisito_utc"),
                ("STORICO_NON_RICONFERMATO" if event_historical else
                 "COMUNICAZIONE_CONCLUSA" if completed else "COMUNICAZIONE_UFFICIALE"),
                e.get("limite"),{"titolo":e.get("titolo"),
                               "stato":e.get("stato_pubblicato"),
                               "tipo":e.get("tipo"),
                               "rilevanza_temporale":temporal,
                               "orizzonte_statuspage_utc":e.get("orizzonte_statuspage_utc"),
                               "creato_fonte_utc":e.get("creato_fonte_utc"),
                               "realizzazione":e.get("realizzazione","NON_ATTESTATA"),
                               "scadenze_testuali":e.get("scadenze_testuali",[]),
                               "acquisito_originale_utc":e.get("acquisito_originale_utc")})
    for f in evidence.get("flussi_finanziari") or []:
        if (not isinstance(f,dict) or f.get("stato_alla_lettura") not in (
                "OSSERVATO","STORICO_NON_AGGIORNATO")):
            continue
        if ((f.get("id")=="ETF_BTC_FARSIDE" and pid=="bitcoin") or
                (f.get("id")=="ETF_ETH_FARSIDE" and pid=="ethereum")):
            d=f["dati"]
            add("FLUSSI_ETF_SPOT_AGGREGATI",
                "L'aggregatore Farside riporta flussi ETF spot netti giornalieri, non sottoscrizioni di investitori identificati",
                f.get("fonte"),d.get("periodo"),f.get("acquisito_utc"),
                ("AGGREGATO_STORICO_NON_RICONFERMATO"
                 if f["stato_alla_lettura"]=="STORICO_NON_AGGIORNATO"
                 else "DATO_AGGREGATO_NON_EMITTENTE"),f.get("limite"),
                {"netto_milioni_usd":d["valore"],"confronto":f.get("confronto_precedente"),
                 "ultimo_tentativo":f.get("ultimo_tentativo")})
    schedule=by_project("calendari")
    for revision in evidence.get("revisioni_piani",[]):
        if isinstance(revision,dict) and revision.get("progetto_id")==pid:
            add("REVISIONE_TOKENOMICS_PRIMARIA",
                "La documentazione economica ufficiale è cambiata tra due acquisizioni",
                revision.get("fonte"),revision.get("acquisizione_corrente_utc"),
                revision.get("acquisizione_corrente_utc"),"CONFRONTO_DOCUMENTALE",
                revision.get("limite"),{"campo_variato":revision.get("campo_variato"),
                   "acquisizione_precedente_utc":revision.get("acquisizione_precedente_utc")})
    if schedule.get("stato")=="DOCUMENTO_PRIMARIO_CON_SCHEDULE":
        for event in schedule.get("eventi",[])[:4]:
            if not isinstance(event,dict): continue
            add("UNLOCK_SOLO_PROGRAMMATO",
                "Documento del progetto con unlock programmato; rilascio effettivo e vendita non attestati",
                schedule.get("fonte"),event.get("evento_utc"),schedule.get("acquisito_utc"),
                "PROGRAMMA_PRIMARIO",schedule.get("limite"),
                {"allocazione":event.get("allocazione"),"quantita_token":event.get("quantita_token")})
    def source_history_recent(row):
        observed=_time(row.get("acquisito_utc"))
        read_time=_time(evidence.get("letto_utc"))
        return bool(observed and read_time and
                    dt.timedelta(0)<=read_time-observed<=dt.timedelta(days=30))
    if schedule.get("stato") in ("DOCUMENTO_PRIMARIO_CON_MASSIMI_DATATI",
                                  "MASSIMI_DATATI_STORICI"):
        is_old=schedule["stato"]=="MASSIMI_DATATI_STORICI"
        for event in (schedule.get("eventi",[])[:4]
                      if not is_old or source_history_recent(schedule) else []):
            add("UNLOCK_MASSIMO_DATATO_PRIMARIO",
                "La documentazione ufficiale attesta una data e una quantità massima sbloccabile, non una vendita né una quantità effettiva",
                schedule.get("fonte"),event["data_prevista"],schedule.get("acquisito_utc"),
                ("MASSIMO_PRIMARIO_STORICO" if is_old else "MASSIMO_PRIMARIO_PROGRAMMATO"),
                schedule.get("limite"),
                {"quantita_massima_token":event["quantita_massima_token"],
                 "allocazione":event["allocazione"],"ora_evento":event["ora_evento"]})
    if schedule.get("stato") in ("DOCUMENTO_PRIMARIO_REGOLA_VESTING",
                                  "REGOLA_VESTING_STORICA"):
        is_old=schedule["stato"]=="REGOLA_VESTING_STORICA"
        if not is_old or source_history_recent(schedule):
            add("REGOLA_VESTING_MENSILE_PRIMARIA",
            "La Foundation documenta regole mensili e lineari di vesting, senza quantità o giorni esatti per i futuri unlock",
            schedule.get("fonte"),None,schedule.get("acquisito_utc"),
            ("REGOLA_STORICA_NON_RICONFERMATA" if is_old else
             "REGOLA_PRIMARIA_NON_EVENTO_ESEGUITO"),schedule.get("limite"),
            {"periodi_mensili_derivati":schedule.get("periodi_mensili_derivati"),
             "regole":schedule.get("regole")})
    monthly=by_project("calendari")
    if monthly.get("stato") in ("PROIEZIONE_PRIMARIA_NON_UNLOCK","PROIEZIONE_STORICA"):
        is_old=monthly["stato"]=="PROIEZIONE_STORICA"
        if not is_old or source_history_recent(monthly):
            add("PROIEZIONE_CIRCOLAZIONE",
            "La fonte ufficiale pubblica stime mensili di token circolanti, non singoli unlock",
            monthly.get("fonte"),monthly.get("mese_circolazione"),
            monthly.get("acquisito_utc"),
            ("PROIEZIONE_STORICA_NON_RICONFERMATA" if is_old else "PROIEZIONE_NON_REALIZZAZIONE"),
            monthly.get("limite"),
            {"circolante_mese_token":monthly.get("circolante_mese_token"),
             "mesi_futuri":len(monthly.get("stime_mensili",[]))})
    pairs=evidence.get("stati_coppie_kraken")
    observed_pairs=pairs.get(group) if isinstance(pairs,dict) else None
    if isinstance(observed_pairs,list):
        entry=next((x for x in observed_pairs if isinstance(x,dict)
                    and x.get("indice")==row.get("indice")
                    and x.get("token")==token and x.get("coppia")==identity.get("coppia")
                    and x.get("pair_key")==identity.get("pair_key")),None)
        if entry and entry.get("stato_alla_lettura")=="OSSERVATO":
            add("STATO_COPPIA_KRAKEN",
                "Kraken AssetPairs indica lo stato pubblico "+str(entry.get("status_kraken"))
                +" per "+str(entry.get("coppia")),
                entry.get("fonte"),None,entry.get("acquisito_utc"),"OSSERVAZIONE_API",
                entry.get("limite"),
                {"status":entry.get("status_kraken"),"cambiamento":entry.get("cambiamento")})
    security=by_project("avvisi_repository")
    if security.get("stato_alla_lettura") in ("OSSERVATO","STORICO"):
        is_historic=security["stato_alla_lettura"]!="OSSERVATO"
        for event in security.get("avvisi",[])[:5]:
            if not isinstance(event,dict): continue
            add("AVVISO_SICUREZZA_REPOSITORY",
                "Il repository pubblica un avviso di sicurezza"+(
                    " ritirato" if event.get("stato")=="RITIRATO" else "")+
                    ": impatto sul token non attestato",
                event.get("fonte"),event.get("pubblicato_utc"),
                security.get("acquisito_utc"),
                "DOCUMENTO_REPOSITORY_STORICO_NON_RICONFERMATO" if is_historic
                else "DOCUMENTO_REPOSITORY",
                event.get("limite"),{"titolo":event.get("titolo"),"stato":event.get("stato"),"ritirato_utc":event.get("ritirato_utc")})
    emission=by_project("politiche_emissioni")
    if emission.get("stato_alla_lettura") in ("OSSERVATO","STORICO_NON_AGGIORNATO") and emission.get("tipo") in (
            "POLITICA_BURN_BNB","ESCROW_STORICO_XRP"):
        add(emission["tipo"],
            "Documento primario: obiettivo di burn" if emission["tipo"]=="POLITICA_BURN_BNB"
            else "Documento primario: XRP già creati e escrow storico",
            emission.get("fonte"),None,emission.get("acquisito_utc"),
            "DOCUMENTO_POLICY_NON_ESECUZIONE" if emission["stato_alla_lettura"]=="OSSERVATO"
            else "DOCUMENTO_POLICY_IN_CACHE_NON_ESECUZIONE",emission.get("limite"),
            {"valori":emission.get("valori"),"sha256_documento":emission.get("sha256_documento"),
             "stato_documento":emission.get("stato_documento")})
    elif emission.get("stato_alla_lettura")=="OSSERVATO":
        if isinstance(emission.get("confronto"),dict):
            add("VARIAZIONE_POLICY_EMISSIONE",
                "I parametri ufficiali di emissione differiscono dall'acquisizione precedente",
                emission.get("fonte"),None,emission.get("acquisito_utc"),
                "CONFRONTO_RPC",emission["confronto"].get("limite"),
                {"campi_variati":emission["confronto"].get("cambiati"),
                 "acquisizione_precedente_utc":emission["confronto"].get("precedente_utc")})
        add("PARAMETRI_EMISSIONE",
            "Il progetto espone parametri di emissione correnti, non un calendario vesting",
            emission.get("fonte"),None,emission.get("acquisito_utc"),
            "PARAMETRI_RPC",emission.get("limite"),
            {"valori":emission.get("valori")})
    governance=by_project("progetti")
    if governance.get("stato") in ("OSSERVATO","STORICO_NON_AGGIORNATO"):
        is_historic=governance["stato"]!="OSSERVATO"
        for event in governance.get("eventi",[])[:3]:
            if not isinstance(event,dict): continue
            add("PROPOSTA_GOVERNANCE_DOCUMENTALE",
                "Esiste una proposta di documentazione; attivazione sulla rete non attestata",
                event.get("fonte"),event.get("pubblicato_utc"),
                governance.get("acquisito_utc"),
                "PROPOSTA_DOCUMENTALE_STORICA_NON_RICONFERMATA" if is_historic
                else "PROPOSTA_DOCUMENTALE",
                event.get("limite"),{"titolo":event.get("titolo"),
                                      "stato_documento":event.get("stato_documento"),"merge_documento_utc":event.get("evento_utc")})
    issues=by_project("segnalazioni_repo")
    if issues.get("stato_alla_lettura") in ("OSSERVATO","STORICO"):
        is_historic=issues["stato_alla_lettura"]!="OSSERVATO"
        for event in issues.get("eventi",[])[:4]:
            if not isinstance(event,dict): continue
            add("ISSUE_TECNICA_ETICHETTATA",
                "È pubblicata una issue etichettata: l'esito tecnico non è accertato",
                event.get("fonte"),event.get("pubblicato_utc"),
                issues.get("acquisito_utc"),
                "SEGNALAZIONE_STORICA_NON_RICONFERMATA" if is_historic
                else "SEGNALAZIONE_NON_CONFERMA",
                event.get("limite"),{"titolo":event.get("titolo"),
                                      "categorie":event.get("categorie")})
    observed_contract=({"bitcoin":"CFTC_BTC_TFF","ethereum":"CFTC_ETH_TFF"}
                       .get(pid))
    if observed_contract is not None:
        for point in evidence.get("indicatori_macro",[]):
            if (isinstance(point,dict) and point.get("id")==observed_contract
                    and point.get("stato")=="OSSERVATO"):
                coin="BTC" if pid=="bitcoin" else "ETH"
                add("POSIZIONI_FUTURES_CFTC_"+coin,
                    "Posizioni futures "+coin+" CME dichiarate alla CFTC: classificazioni, non acquisti spot",
                    point.get("fonte"),point.get("periodo"),point.get("acquisito_utc"),
                    "RILEVAZIONE_REGOLAMENTARE_RITARDATA",point.get("limite"),
                    {"open_interest_contratti":point.get("valore"),
                     "contratto":point.get("contratto_nominale"),
                     "categorie":point.get("classificazioni")})
    if not facts:
        return base
    priority=(("FLUSSI_ETF_SPOT_AGGREGATI",
               "Flussi ETF spot possono modificare la partecipazione aggregata al sottostante",
               "Fonte aggregata, non emittente né identificazione di acquisti individuali",
               "Confrontare nuovi flussi, eventuali revisioni e dati del sottostante"),
              ("ANNUNCIO_UFFICIALE_KRAKEN",
               "Una comunicazione Kraken potrebbe modificare la disponibilità operativa dell'asset",
               "Una notifica non prova limitazione sul singolo account o effetto sul prezzo",
               "Rileggere la notifica e verificare l'attuale stato della coppia"),
              ("STATO_COPPIA_KRAKEN", "Una restrizione della coppia potrebbe impedire l'operatività prevista",
               "Lo stato pubblico non attesta operatività o sospensione del singolo account",
               "Ricontrollare AssetPairs e mercato/account prima di considerare operazioni"),
              ("REVISIONE_TOKENOMICS_PRIMARIA",
               "Una revisione documentale potrebbe cambiare il rischio di emissione o diluizione",
               "Non prova emissione effettiva, trasferimenti o vendite",
               "Rileggere la nuova fonte e verificare le quantità effettive"),
              ("UNLOCK_MASSIMO_DATATO_PRIMARIO",
               "Il massimo sbloccabile dichiarato può modificare l'offerta trasferibile",
               "Una quantità massima non è una quantità effettiva trasferita, circolante o venduta",
               "Rileggere il calendario ufficiale e confrontarlo con supply e trasferimenti effettivi"),
              ("REGOLA_VESTING_MENSILE_PRIMARIA",
               "I periodi mensili documentati potrebbero influire sulla supply futura",
               "Mancano giorno esatto, quantità della tranche, circolazione e vendita",
               "Rileggere la regola pubblicata e verificare eventuali eventi effettivi prima di stimare l'impatto"),
              ("POSIZIONI_FUTURES_CFTC_ETH",
               "Cambiamenti nel posizionamento futures possono modificare il quadro della partecipazione",
               "Le posizioni riportate non identificano acquisti spot, singoli soggetti o causalità",
               "Confrontare prossime rilevazioni CFTC, volumi spot e dati indipendenti"),
              ("POSIZIONI_FUTURES_CFTC_BTC",
               "Cambiamenti nel posizionamento futures possono modificare il quadro della partecipazione",
               "Le posizioni riportate non identificano acquisti spot, singoli soggetti o causalità",
               "Confrontare prossime rilevazioni CFTC, volumi spot e dati indipendenti"),
              ("UNLOCK_SOLO_PROGRAMMATO",
               "Una distribuzione programmata potrebbe modificare la disponibilità futura di token",
               "Il documento non attesta immissione effettiva, domanda o vendite",
               "Verificare il calendario aggiornato, la circolazione effettiva e l'eventuale esecuzione"),
              ("AVVISO_SICUREZZA_REPOSITORY",
               "Un avviso del client potrebbe richiedere valutare esposizione e aggiornamenti",
               "L'avviso del repository potrebbe non riguardare la rete o l'asset posseduto",
               "Accertare versioni coinvolte e comunicati ufficiali sull'impatto"),
              ("PROIEZIONE_CIRCOLAZIONE",
               "Un cambiamento della circolazione prevista potrebbe influire sulla futura diluizione",
               "La proiezione può variare e non dimostra unlock, vendita né impatto sul prezzo",
               "Confrontare una nuova versione del piano con dati circolanti osservati"),
              ("VARIAZIONE_POLICY_EMISSIONE",
               "Una variazione ufficiale dei parametri può modificare l'offerta futura",
               "Non equivale a nuovi token già emessi o venduti",
               "Verificare successiva rilevazione RPC, supply ed esecuzione"),
              ("POLITICA_BURN_BNB",
               "L'obiettivo di ridurre l'offerta totale può cambiare la struttura della supply",
               "Il documento non attesta burn eseguito, provenienza delle monete o pressione sul prezzo",
               "Confrontare comunicati datati, transazioni burn e circolazione osservata"),
              ("ESCROW_STORICO_XRP",
               "Lo svincolo di XRP già creati può cambiare la disponibilità economica",
               "L'escrow del 2017 non è il saldo odierno e non prova nuova emissione o vendita",
               "Verificare escrow attuale, svincoli, ri-vincoli e circolazione separatamente"),
              ("PARAMETRI_EMISSIONE",
               "Modifiche alla politica di emissione potrebbero alterare la supply futura",
               "I parametri RPC non misurano i token venduti né dimostrano effetto sul prezzo",
               "Verificare i parametri aggiornati e l'emissione effettivamente osservata"),
              ("ISSUE_TECNICA_ETICHETTATA",
               "Una issue potrebbe anticipare un cambiamento se confermato e implementato",
               "La segnalazione può non portare ad alcun cambiamento della rete",
               "Controllare risoluzione e annunci di rilascio o attivazione"),
              ("PROPOSTA_GOVERNANCE_DOCUMENTALE",
               "Una proposta potrebbe modificare le condizioni del progetto se effettivamente adottata",
               "Un merge documentale non prova adozione sulla rete né effetto economico",
               "Accertare eventuale approvazione, attivazione e dati successivi"))
    present={f["tipo"] for f in facts}
    pair=next((f for f in facts if f["tipo"]=="STATO_COPPIA_KRAKEN"),None)
    pair_status=(pair.get("dettaglio") or {}).get("status") if pair else None
    pair_transition=(pair.get("dettaglio") or {}).get("cambiamento") if pair else None
    plain_online=pair_status=="online" and not pair_transition
    active_notice=any(f["tipo"]=="ANNUNCIO_UFFICIALE_KRAKEN"
                      and (f.get("dettaglio") or {}).get("rilevanza_temporale")
                      not in ("CONCLUSO","SCADENZA_SUPERATA_ESECUZIONE_NON_ATTESTATA")
                      for f in facts)
    # Exclude a routine online pair or closed notice from the principal
    # economic hypothesis. Their observations remain in facts and alternatives.
    eligible=present.copy()
    if plain_online: eligible.discard("STATO_COPPIA_KRAKEN")
    if not active_notice: eligible.discard("ANNUNCIO_UFFICIALE_KRAKEN")
    selected=next(((a,b,c) for kind,a,b,c in priority if kind in eligible),None)
    if pair and pair_status!="online":
        selected=("Una restrizione della coppia Kraken e osservata e puo condizionare "
                  "l'operativita prevista",
                  "Lo stato della coppia non prova un blocco del conto o effetto sul prezzo",
                  "Rileggere AssetPairs e verificare le condizioni effettive del conto")
    elif pair_transition and pair_status=="online":
        selected=("La transizione osservata della coppia verso online puo modificare "
                  "la disponibilita operativa",
                  "Il ritorno allo status online non prova completa accessibilita sul conto",
                  "Confrontare il nuovo stato della coppia con l'account e la cronologia")
    if selected is None:
        selected=("La coppia risulta online nel campione; non emergono altre prove "
                  "primarie attuali" if plain_online else
                  "L'annuncio storico non prova restrizioni future ancora valide",
                  "Lo status pubblico o la conclusione dell'avviso non prova l'accessibilita "
                  "del singolo conto",
                  "Ricontrollare lo stato Kraken e acquisire prove economiche pertinenti")
    # Do not let the first chronological row in a family conceal important
    # coexisting advisories, issues or governance proposals. Record missing
    # cardinality so a capped summary explicitly directs GPT to the source.
    visible=facts[:20]
    shown={}
    for x in visible: shown[x["tipo"]]=shown.get(x["tipo"],0)+1
    available={
        "UNLOCK_SOLO_PROGRAMMATO":len(schedule.get("eventi",[]))
            if schedule.get("stato")=="DOCUMENTO_PRIMARIO_CON_SCHEDULE" else 0,
        "AVVISO_SICUREZZA_REPOSITORY":len(security.get("avvisi",[]))
            if security.get("stato_alla_lettura") in ("OSSERVATO","STORICO") else 0,
        "PROPOSTA_GOVERNANCE_DOCUMENTALE":len(governance.get("eventi",[]))
            if governance.get("stato") in ("OSSERVATO","STORICO_NON_AGGIORNATO") else 0,
        "ISSUE_TECNICA_ETICHETTATA":len(issues.get("eventi",[]))
            if issues.get("stato_alla_lettura") in ("OSSERVATO","STORICO") else 0}
    # Count both facts beyond the twenty-row output bound and source events
    # beyond per-family presentation limits. No hidden observed fact is zero.
    hidden={}
    for fact in facts[len(visible):]:
        kind=fact["tipo"]
        hidden[kind]=hidden.get(kind,0)+1
    for kind,total in available.items():
        in_full=sum(f["tipo"]==kind for f in facts)
        if total>in_full:
            hidden[kind]=hidden.get(kind,0)+total-in_full
    other=[]
    for kind,hyp,counter,recheck in priority:
        if kind not in present:continue
        if kind=="STATO_COPPIA_KRAKEN" and plain_online:
            hyp="Lo status online e un'osservazione ordinaria della coppia"
            counter="Online non prova accessibilita del conto o direzione del prezzo"
            recheck="Rileggere AssetPairs alla prossima valutazione"
        if kind=="ANNUNCIO_UFFICIALE_KRAKEN" and not active_notice:
            hyp="Un annuncio storico o concluso rimane documentato"
            counter="L'annuncio non dimostra una restrizione futura ancora valida"
            recheck="Rileggere le scadenze originarie e lo stato Kraken"
        other.append({"tipo":kind,"ipotesi_non_attestata":hyp,
                      "controipotesi":counter,"condizione_di_riesame":recheck})
    other=other[:8]
    condition=(selected[2]+("; RIVEDERE le altre evidenze nel monitor originale: "
               +str(hidden) if hidden else ""))
    return dict(base,stato="COPERTURA_PRIMARIA_PARZIALE",
                fatti=visible,numero_fatti_visibili=len(visible),
                eventi_concorrenti_nel_campione=len(visible)+sum(hidden.values()),
                fatti_totali_nel_campione=len(visible)+sum(hidden.values()),
                non_mostrati_per_tipo=hidden,
                ipotesi_concorrenti=other,
                ipotesi_non_attestata=selected[0],
                controipotesi=selected[1],condizione_di_riesame=condition)


def at_read(raw, items, now):
    """Validate current roster and primary URLs, recalculate age, never refresh."""
    now=_utc(now)
    if not isinstance(raw,dict) or raw.get("schema")!=SCHEMA:
        raise ValueError("Primary economics schema")
    acquired=_time(raw.get("acquisito_utc"))
    if not acquired or acquired>now+dt.timedelta(minutes=2):
        raise ValueError("Primary economics clock")
    roster=_roster(items)
    projects=raw.get("progetti")
    schedules=raw.get("calendari")
    if not isinstance(projects,list) or not isinstance(schedules,list):
        raise ValueError("Primary economics absent roster")
    if [r.get("progetto_id") for r in projects if isinstance(r,dict)] != list(roster):
        raise ValueError("Primary economics identity mismatch")
    if [r.get("progetto_id") for r in schedules if isinstance(r,dict)] != list(roster):
        raise ValueError("Primary schedule identity mismatch")
    if type(raw.get("richieste_pubbliche")) is not int or not 0<=raw["richieste_pubbliche"]<=8:
        raise ValueError("Primary economics budget")
    retained=raw.get("storico_eventi",[])
    if not isinstance(retained,list) or len(retained)>MAX_SAMPLES:
        raise ValueError("Public event history bound")
    for old_event in retained:
        if not isinstance(old_event,dict) or old_event.get("progetto_id") not in roster:
            raise ValueError("Public event history project")
        project=old_event["progetto_id"]
        repo=_source_repo(roster[project]["source"])
        if (not repo or not isinstance(old_event.get("documento_id"),str)
                or not old_event["documento_id"].isdecimal()
                or old_event.get("fonte")!="https://github.com/"+repo+"/pull/"+old_event["documento_id"]
                or not _time(old_event.get("acquisito_utc"))
                or old_event.get("stato_decisione_rete")!="NON_ATTESTATO"):
            raise ValueError("Public event history attribution")
    read_issues=[]
    source_issues=raw.get("segnalazioni_repo")
    if source_issues is not None:
        if (not isinstance(source_issues,list) or len(source_issues)!=len(roster)
                or [x.get("progetto_id") for x in source_issues if isinstance(x,dict)]!=list(roster)):
            raise ValueError("Repository issues roster mismatch")
        for group in source_issues:
            repo=_issue_repo(roster[group["progetto_id"]]["source"])
            if group.get("repository_issue")!=repo:
                raise ValueError("Repository issue project attribution forged")
            copy=dict(group)
            if group.get("stato") in ("OSSERVATO","NESSUNA_ISSUE_NEL_CAMPIONE","STORICO"):
                t=_time(group.get("acquisito_utc"))
                entries=group.get("eventi")
                if (not repo or not t or t>now+dt.timedelta(minutes=2)
                        or not isinstance(entries,list) or len(entries)>8):
                    raise ValueError("Issue observation invalid")
                for event in entries:
                    if not isinstance(event,dict): raise ValueError("Issue event malformed")
                    num=event.get("id")
                    tags=event.get("categorie")
                    if (not isinstance(num,str) or not num.isdecimal()
                            or event.get("fonte")!="https://github.com/"+repo+"/issues/"+num
                            or event.get("emittente")!=repo
                            or event.get("tipo")!="ISSUE_ETICHETTATA_REPOSITORY"
                            or not isinstance(tags,list) or not tags
                            or any(tag not in ISSUE_LABELS for tag in tags)
                            or not _time(event.get("pubblicato_utc"))
                            or event.get("evento_utc") is not None
                            or event.get("stato")!="PUBBLICATO_DA_VERIFICARE"
                            or event.get("esito_proposta")!="NON_ATTESTATO"):
                        raise ValueError("Issue attribution or decision forged")
                copy["stato_alla_lettura"]=("SCADUTO" if now-t>dt.timedelta(days=14)
                                             else group["stato"])
            read_issues.append(copy)
    verified_emissions=[]
    source_emissions=raw.get("politiche_emissioni")
    if source_emissions is not None:
        if (not isinstance(source_emissions,list) or len(source_emissions)!=len(roster)
                or [r.get("progetto_id") for r in source_emissions if isinstance(r,dict)]!=list(roster)):
            raise ValueError("Primary issuance roster mismatch")
        for row in source_emissions:
            project=row["progetto_id"]
            expected=_emission_descriptor(roster[project]["source"])
            version=raw.get("versione_politiche_offerta")
            if version not in (None,"v002"):
                raise ValueError("Primary supply policy version")
            if version is None and expected in SUPPLY_POLICY_DOCUMENTS:
                expected=None  # Exact legacy roster had no BNB/XRP source.
            if row.get("fonte")!=expected:
                raise ValueError("Primary inflation source forged")
            if expected in SUPPLY_POLICY_DOCUMENTS and row.get("stato") not in (
                    "OSSERVATO","STORICO_NON_AGGIORNATO","RINVIATO_BUDGET",
                    "FONTE_NON_DISPONIBILE","NON_ACQUISITO_FUORI_REFRESH","RINVIATO_RATE_LIMIT_HTTP_429"):
                raise ValueError("Primary supply policy state forged")
            copy=dict(row)
            if row.get("stato") in ("OSSERVATO","STORICO_NON_AGGIORNATO"):
                moment=_time(row.get("acquisito_utc"))
                keys=("initial","taper","terminal","foundation","foundationTerm")
                values=row.get("valori")
                # collect() stamps observations and monitor with the same now,
                # at second precision. A cached observation may precede it,
                # never follow it. The reading clock is not a new acquisition.
                if (not moment or moment>now+dt.timedelta(minutes=2)
                        or moment.replace(microsecond=0)>acquired.replace(microsecond=0)
                        or (row["stato"]=="OSSERVATO" and version=="v002"
                            and moment.replace(microsecond=0)!=acquired.replace(microsecond=0))):
                    raise ValueError("Primary inflation clock forged")
                if expected in SUPPLY_POLICY_DOCUMENTS:
                    if not _policy_document_valid(row,expected,moment):
                        raise ValueError("Primary supply policy document or claim forged")
                elif (expected!=SOLANA_RPC or not isinstance(values,dict)
                        or any(type(values.get(k)) not in (int,float) or not math.isfinite(values[k])
                               or values[k]<0 for k in keys)
                        or any(values[k]>1 for k in keys[:4]) or values["foundationTerm"]>1000
                        or row.get("stato_unlock")!="NON_ATTESTATO"
                        or row.get("vendita")!="NON_ATTESTATA"):
                    raise ValueError("Primary inflation numeric or claim forged")
                copy["stato_alla_lettura"]=(
                    "SCADUTO" if now-moment>dt.timedelta(days=14) else row["stato"])
            elif expected in SUPPLY_POLICY_DOCUMENTS:
                if (set(row)-{"progetto_id","stato","fonte","valori","acquisito_utc",
                              "stato_unlock","vendita","limite","stato_alla_lettura"}
                        or row.get("valori") is not None or row.get("acquisito_utc") is not None
                        or row.get("stato_unlock")!="NON_ATTESTATO"
                        or row.get("vendita")!="NON_ATTESTATA"
                        or row.get("limite")!="Parametri di emissione non attestano unlock o vendita"):
                    raise ValueError("Primary supply policy unavailable with forged claims")
                copy.pop("stato_alla_lettura",None)
            verified_emissions.append(copy)
    verified_advisories=[]
    raw_advisories=raw.get("avvisi_repository")
    if raw_advisories is not None:
        if (not isinstance(raw_advisories,list) or len(raw_advisories)!=len(roster)
                or [r.get("progetto_id") for r in raw_advisories if isinstance(r,dict)] != list(roster)):
            raise ValueError("Security roster mismatch")
        for row in raw_advisories:
            project=row["progetto_id"]
            repo=_security_repo(roster[project]["source"])
            if row.get("repository_sicurezza")!=repo: raise ValueError("Security repository forged")
            item=dict(row)
            if row.get("stato") in ("OSSERVATO","NESSUN_AVVISO_NEL_CAMPIONE","STORICO"):
                t=_time(row.get("acquisito_utc"))
                if not repo or t is None or t>now+dt.timedelta(minutes=2):
                    raise ValueError("Security observation time")
                alerts=row.get("avvisi")
                if not isinstance(alerts,list) or len(alerts)>5: raise ValueError("Advisory cardinality")
                for a in alerts:
                    if (not isinstance(a,dict) or
                            a.get("impatto_sul_token")!="NON_ATTESTATO" or
                            a.get("tipo")!="AVVISO_REPOSITORY" or
                            a.get("emittente")!=repo):
                        raise ValueError("Security impact or issuer forged")
                    expected="https://github.com/"+repo+"/security/advisories/"+str(a.get("id"))
                    if (a.get("fonte")!=expected or _time(a.get("pubblicato_utc")) is None):
                        raise ValueError("Security advisory attribution")
                item["stato_alla_lettura"]=(
                    "SCADUTO" if now-t>dt.timedelta(days=14) else row["stato"])
            verified_advisories.append(item)
    read_projects=[]
    for row in projects:
        repo=_source_repo(roster[row["progetto_id"]]["source"])
        if row.get("repository_governance") != repo:
            raise ValueError("Primary governance attribution")
        new=dict(row)
        if row.get("stato") in ("OSSERVATO","STORICO_NON_AGGIORNATO"):
            t=_time(row.get("acquisito_utc"))
            if not repo or not t or t>now+dt.timedelta(minutes=2):
                raise ValueError("Primary governance time")
            for event in row.get("eventi",[]):
                if (not isinstance(event,dict) or event.get("emittente")!=repo
                        or not isinstance(event.get("id"),str)
                        or event.get("fonte") != "https://github.com/"+repo+"/pull/"+event["id"]
                        or not _time(event.get("pubblicato_utc"))
                        or event.get("stato_decisione_rete")!="NON_ATTESTATO"):
                    raise ValueError("Primary governance event forged")
            new["stato"]=(row["stato"] if now-t<=dt.timedelta(days=7)
                          else "SCADUTO")
        read_projects.append(new)
    read_schedules=[]
    for row in schedules:
        p=row["progetto_id"]
        expected=_schedule_descriptor(roster[p]["source"])
        new=dict(row)
        if row.get("stato") in ("DOCUMENTO_PRIMARIO_CON_MASSIMI_DATATI","MASSIMI_DATATI_STORICI"):
            if not _strk_schedule_valid(row,expected):
                raise ValueError("Starknet official upper-bound vesting forged")
            if row.get("sha256_documento") is not None and (
                    not isinstance(row.get("sha256_documento"),str) or
                    not re.fullmatch(r"[a-f0-9]{64}",row["sha256_documento"])):
                raise ValueError("Starknet documented HTTP digest malformed")
            t=_time(row.get("acquisito_utc"))
            new["stato"]=("DOCUMENTO_PRIMARIO_CON_MASSIMI_DATATI"
                          if row["stato"]=="DOCUMENTO_PRIMARIO_CON_MASSIMI_DATATI"
                          and t and dt.timedelta(0)<=now-t<=dt.timedelta(days=30)
                          else "MASSIMI_DATATI_STORICI")
        if row.get("stato") in ("DOCUMENTO_PRIMARIO_REGOLA_VESTING","REGOLA_VESTING_STORICA"):
            if not _arb_vesting_valid(row,expected):
                raise ValueError("Primary vesting rule is not attributable to foundation MDX")
            observed=_time(row.get("acquisito_utc"))
            new["stato"]=("DOCUMENTO_PRIMARIO_REGOLA_VESTING"
                          if row["stato"]=="DOCUMENTO_PRIMARIO_REGOLA_VESTING"
                          and observed and dt.timedelta(0)<=now-observed<=dt.timedelta(days=30)
                          else "REGOLA_VESTING_STORICA")
        if row.get("stato") in ("PROIEZIONE_PRIMARIA_NON_UNLOCK","PROIEZIONE_STORICA"):
            if not _monthly_valid(row,expected):
                raise ValueError("Primary monthly circulation evidence forged")
            observed=_time(row.get("acquisito_utc"))
            new["stato"]=("PROIEZIONE_PRIMARIA_NON_UNLOCK"
                          if row["stato"]=="PROIEZIONE_PRIMARIA_NON_UNLOCK"
                          and observed and dt.timedelta(0)<=now-observed<=dt.timedelta(days=35)
                          else "PROIEZIONE_STORICA")
        if row.get("stato") in ("DOCUMENTO_PRIMARIO_CON_SCHEDULE","STORICO_DA_RICONFERMARE"):
            if not expected or expected.get("format")!="repository-json-v001" or not isinstance(row.get("fonte"),str):
                raise ValueError("Primary calendar unbound")
            prefix=("https://raw.githubusercontent.com/"+expected["repository"]+"/"+
                    quote(expected["ref"],safe="")+"/"+expected["path"])
            if row["fonte"]!=prefix or not _time(row.get("pubblicato_utc")):
                raise ValueError("Primary calendar source mismatch")
            if not _official_schedule({"schema":ECON_SCHEDULE_SCHEMA,"progetto_id":p,
                                       "unita":"TOKEN","pubblicato_utc":row["pubblicato_utc"],
                                       "eventi":[{"tipo":"UNLOCK_PROGRAMMATO","evento_utc":e.get("evento_utc"),
                                                  "quantita_token":e.get("quantita_token"),
                                                  "allocazione":e.get("allocazione")} for e in row.get("eventi",[])]},
                                      p,row["fonte"],now):
                raise ValueError("Primary calendar values invalid")
            t=_time(row.get("pubblicato_utc"))
            new["stato"]=("DOCUMENTO_PRIMARIO_CON_SCHEDULE"
                          if row["stato"]=="DOCUMENTO_PRIMARIO_CON_SCHEDULE"
                          and now-t<=dt.timedelta(days=90) else "STORICO_DA_RICONFERMARE")
        read_schedules.append(new)
    for revision in raw.get("revisioni_piani",[]):
        if not isinstance(revision,dict):
            raise ValueError("Primary plan revision malformed")
        pid=revision.get("progetto_id")
        matching=next((r for r in read_schedules if r["progetto_id"]==pid),None)
        field=revision.get("campo_variato")
        if (not matching or revision.get("fonte")!=matching.get("fonte")
                or revision.get("tipo_documento") not in (
                    "PROIEZIONE_PRIMARIA_NON_UNLOCK","DOCUMENTO_PRIMARIO_CON_SCHEDULE",
                    "DOCUMENTO_PRIMARIO_REGOLA_VESTING","DOCUMENTO_PRIMARIO_CON_MASSIMI_DATATI")
                or field not in ("stime_mensili","eventi","regole","regole_ufficiali")
                or revision.get("valore_corrente")!=matching.get(field)
                or revision.get("valore_precedente")==revision.get("valore_corrente")
                or revision.get("acquisizione_corrente_utc")!=matching.get("acquisito_utc")
                or not _time(revision.get("acquisizione_precedente_utc"))):
            raise ValueError("Primary plan revision provenance")
    indicators=[]
    for row in raw.get("indicatori_macro",[]):
        if not isinstance(row,dict):
            raise ValueError("Invalid ECB row")
        matches=[s for s in MACRO_SERIES+US_MACRO_SERIES if s[0]==row.get("id")]
        if len(matches)!=1 or row.get("fonte")!=_series_url(matches[0]):
            raise ValueError("ECB series forged")
        new=dict(row)
        if row.get("valore") is not None:
            if matches[0][1]=="FRED":_fred_read_valid(row,matches[0],now)
            if row["id"] in CFTC_KNOWN and not _cftc_read_valid(row):
                raise ValueError("CFTC futures report source or classification forged")
            period=str(row.get("periodo"))
            if len(period)==7 and re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])",period):
                year,month=map(int,period.split("-"))
                ending=dt.date(year,month,calendar.monthrange(year,month)[1])
                day=_time(ending.isoformat()+"T00:00:00+00:00")
            else:
                day=_time(period+"T00:00:00+00:00")
            if (day is None or day>now+dt.timedelta(days=1)
                    or type(row["valore"]) not in (int,float) or not math.isfinite(row["valore"])):
                raise ValueError("ECB observation invalid")
            old_point=row.get("confronto_precedente")
            if old_point is not None:
                if (not isinstance(old_point,dict)
                        or type(old_point.get("valore")) not in (int,float)
                        or not math.isfinite(old_point["valore"])
                        or not isinstance(old_point.get("periodo"),str)
                        or old_point["periodo"]>row.get("periodo","")
                        or not _time(old_point.get("acquisito_utc"))
                        or row.get("delta_dalla_rilevazione_precedente")!=round(
                           row["valore"]-old_point["valore"],7)):
                    raise ValueError("ECB temporal delta fabricated")
            age=(now.date()-day.date()).days
            new["stato"]=(row.get("stato") if age<=matches[0][4]
                          and row.get("stato") in ("OSSERVATO","STORICO_NON_AGGIORNATO")
                          else "SCADUTO")
        indicators.append(new)
    financial_read=(_financial_read(raw["flussi_finanziari"],now)
                    if "flussi_finanziari" in raw else None)
    official_macro_read=(_macro_release_read(raw["eventi_macro_ufficiali"],now)
                         if "eventi_macro_ufficiali" in raw else None)
    market_read=(_kraken_market_read(raw["comunicazioni_kraken"],items,now)
                 if "comunicazioni_kraken" in raw else None)
    pairs_read=(_spot_status_read(raw["stati_coppie_kraken"],items,now)
                if "stati_coppie_kraken" in raw else None)
    # Keep original, independently validated source budget and history: this
    # reader is called by both packet build and GPT bridge (idempotent).
    return dict(raw,letto_utc=_iso(now),progetti=read_projects,
            **({"comunicazioni_progetto":_project_rss_read(raw["comunicazioni_progetto"],_roster(items),now)} if "comunicazioni_progetto" in raw else {}),
            stati_coppie_kraken=pairs_read,
            avvisi_repository=verified_advisories if raw_advisories is not None else None,
            politiche_emissioni=verified_emissions if source_emissions is not None else None,
            segnalazioni_repo=read_issues if source_issues is not None else None,
            indicatori_macro=indicators,calendari=read_schedules,
            comunicazioni_kraken=market_read,
            flussi_finanziari=financial_read,
            eventi_macro_ufficiali=official_macro_read,
            variazioni_supply=raw.get("variazioni_supply",[])[:30],
            copertura={"progetti":len(projects),"governance_osservati":sum(p["stato"]=="OSSERVATO" for p in read_projects),
                        "indicatori_macro_osservati":sum(m["stato"]=="OSSERVATO" for m in indicators),
                        "feed_macro_ufficiali_osservati":sum(
                            m.get("stato_alla_lettura")=="OSSERVATO" for m in (official_macro_read or [])),
                        "eventi_macro_ufficiali_datati":sum(
                            len(m.get("eventi") or []) for m in (official_macro_read or [])
                            if m.get("stato_alla_lettura") in ("OSSERVATO","STORICO_NON_AGGIORNATO")),
                        "calendari_primari_attuali":sum(s["stato"]=="DOCUMENTO_PRIMARIO_CON_SCHEDULE" for s in read_schedules),
            "regole_vesting_primarie_attuali":sum(s["stato"]=="DOCUMENTO_PRIMARIO_REGOLA_VESTING" for s in read_schedules),
            "calendari_con_massimi_datati_primari":sum(s["stato"]=="DOCUMENTO_PRIMARIO_CON_MASSIMI_DATATI" for s in read_schedules),
                        "security_repository_osservati":sum(a.get("stato_alla_lettura") in ("OSSERVATO","NESSUN_AVVISO_NEL_CAMPIONE") for a in verified_advisories),
                        "politiche_emissioni_osservate":sum(
                            e.get("fonte")==SOLANA_RPC and e.get("stato_alla_lettura")=="OSSERVATO"
                            for e in verified_emissions),
                        "documenti_policy_offerta_riacquisiti":sum(
                            e.get("fonte") in SUPPLY_POLICY_DOCUMENTS and e.get("stato_alla_lettura")=="OSSERVATO"
                            for e in verified_emissions),
                        "documenti_policy_offerta_cache_valida":sum(
                            e.get("fonte") in SUPPLY_POLICY_DOCUMENTS and e.get("stato_alla_lettura")=="STORICO_NON_AGGIORNATO"
                            for e in verified_emissions),
                        "repository_issue_osservati":sum(e.get("stato_alla_lettura") in ("OSSERVATO","NESSUNA_ISSUE_NEL_CAMPIONE") for e in read_issues)},
            limite=raw.get("limite"))

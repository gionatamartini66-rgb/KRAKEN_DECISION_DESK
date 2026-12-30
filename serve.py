#!/usr/bin/env python3
"""Cruscotto Kraken locale: HTTP soltanto 127.0.0.1, dati pubblici, nessun ordine."""
import datetime as dt
import hmac
from types import SimpleNamespace
import html
import json
import math
import re
import secrets
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import decision_desk as desk
import grafico_4h

HOST, PORT = "127.0.0.1", 8765
TOKEN = secrets.token_urlsafe(28)
REFRESH_LOCK = threading.Lock()
DOSSIER_LOCK = threading.Lock()
REQUEST_LOCK = threading.Lock()
STATE_LOCK = threading.Lock()
JOB_STATE = {"stato": "mai_avviato", "avvio_utc": None,
             "fine_utc": None, "durata_secondi": 0,
             "handoff_stato": "non_eseguito", "handoff_file": None}


def job_snapshot():
    with STATE_LOCK:
        return dict(JOB_STATE)


def _refresh_worker():
    started = time.monotonic()
    outcome = "riuscito"
    handoff_stato, handoff_file = "non_eseguito", None
    try:
        from scripts import kdd27_runtime as k27
        # Explicit manual market refresh is also a durable A observation.
        k27.Store().run_manual_monitor(k27.real_monitor_worker)
    except Exception as exc:
        outcome = "errore"
        print("Aggiornamento fallito:", type(exc).__name__, str(exc), flush=True)
    else:
        # KDD-27: a monitoring refresh MUST NOT publish a deep dossier.
        handoff_stato = "non_eseguito"
    finally:
        with STATE_LOCK:
            JOB_STATE.update(stato=outcome, handoff_stato=handoff_stato,
                             handoff_file=handoff_file,
                             fine_utc=dt.datetime.now(dt.timezone.utc).isoformat(),
                             durata_secondi=round(time.monotonic() - started, 1))
        REFRESH_LOCK.release()
        # A queued explicit dossier may have waited for the monitor lock.
        kick_dossier_queue()


def _dossier_worker():
    try:
        from scripts import kdd27_runtime as k27
        store = k27.Store()
        # Release shared filesystem lock after every request: monitoring due
        # between two manual requests can run without shifting its schedule.
        while True:  # bounded per request, no arbitrary total request ceiling
            try:
                processed = store.process_queue(k27.real_dossier_producer, limit=1,
                                                wait=True)
            except RuntimeError as exc:
                if str(exc) == 'KDD27_BUSY':
                    break  # another producer will trigger queue resumption
                raise
            if not processed:
                break
    except Exception as exc:
        print('Dossier KDD-27 queue:', type(exc).__name__, flush=True)
    finally:
        DOSSIER_LOCK.release()


def kick_dossier_queue():
    if not DOSSIER_LOCK.acquire(blocking=False):
        return
    try:
        threading.Thread(target=_dossier_worker, daemon=True,
                         name='kdd27-dossier-explicito').start()
    except Exception:
        DOSSIER_LOCK.release()
        raise


def start_refresh():
    """Non accoda doppie richieste; segue la singola operazione fino a conclusione."""
    if not REFRESH_LOCK.acquire(blocking=False):
        return False
    with STATE_LOCK:
        JOB_STATE.update(stato="in_corso", handoff_stato="non_eseguito",
                         handoff_file=None,
                         avvio_utc=dt.datetime.now(dt.timezone.utc).isoformat(),
                         fine_utc=None, durata_secondi=0)
    try:
        threading.Thread(target=_refresh_worker, daemon=True,
                         name="kdd-aggiornamento-kraken").start()
    except Exception:
        with STATE_LOCK:
            JOB_STATE["stato"] = "errore"
        REFRESH_LOCK.release()
        raise
    return True


def _decision_origin(token, displayed, records, observed_at):
    """Attribute a displayed decision only if its source record reproduces it."""
    unknown = "Stato decisionale del report KDD (origine non accertata)"
    if not isinstance(token, str) or not isinstance(displayed, str) or observed_at is None:
        return unknown
    matches = [r for r in records if isinstance(r, dict) and isinstance(r.get("token"), str)
               and r["token"].strip().upper() in (token.upper(), "PORTAFOGLIO")]
    if not matches:
        return unknown
    try:
        if desk.decision_state(token.upper(), records, observed_at) != displayed:
            return unknown
        chosen = max(matches, key=lambda r: r.get("creata_utc", ""))
        if chosen["token"].strip().upper() == "PORTAFOGLIO":
            return "Criterio generale PORTAFOGLIO applicato alla posizione (non decisione individuale)"
        return "Decisione specifica del token da decisioni.jsonl"
    except (KeyError, TypeError, ValueError):
        return unknown


def _decision_age(value, *, now=None, minutes=30):
    """Recheck each clock on page read, never inherit another source's freshness."""
    now = now or dt.datetime.now(dt.timezone.utc)
    try:
        observed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if observed.tzinfo is None:
            raise ValueError("Missing UTC offset")
        delta = (now - observed).total_seconds() / 60
        return "RECENTE" if -2 <= delta <= minutes else "DA AGGIORNARE"
    except (TypeError, AttributeError, ValueError, OverflowError):
        return "ORA NON VERIFICABILE"


def _decision_pair_links(key, *, frames=None):
    """Direct links only after an actual catalogued pair identity is documented."""
    esc = lambda v: html.escape(str(v), quote=True)
    links = ["<a href='/analisi/spot?pair=" + esc(key) +
             "'>Confronta 15m / 1H / 4H / 1D</a>"]
    for label, tf in (("15m", "15m"), ("1H", "1h"), ("4H", "4h"), ("1D", "1d")):
        state = (frames.get(label, {}).get("stato") if isinstance(frames, dict)
                 and isinstance(frames.get(label), dict) else "NON DOCUMENTATO")
        links.append("<a href='/grafico/spot?pair=" + esc(key) + "&amp;tf=" +
                     tf + "'>" + label + "</a> " + esc(state))
    return " · ".join(links)


def _decision_pair_identity(token, pair, key, base, observed_pairs=None, quote=None):
    """Require an exact persisted Kraken REST-key <-> wsname binding, not key syntax.

    Observations originate in AssetPairs-checked KDD market/4TF acquisition.
    The graph route independently checks live AssetPairs and OHLC identity.
    """
    import patrimonio_4tf as four
    if (not isinstance(pair, str) or not SPOT_NAME_RE.fullmatch(pair)
            or not isinstance(key, str) or not SPOT_KEY_RE.fullmatch(key)
            or not isinstance(token, str) or not isinstance(base, str)
            or not isinstance(observed_pairs, dict)):
        return False
    actual, quoted = pair.split("/", 1)
    return (four.canonical_base(actual) == four.canonical_base(token)
            and four.canonical_base(base) == four.canonical_base(actual)
            and quoted in ("EUR", "USD", "USDC")
            and (quote is None or quote == quoted)
            and observed_pairs.get(key) == pair)


def _decision_observed_pairs(report, dossier=None):
    """Reconcile exact keys from already persisted, same-snapshot KDD evidence.

    No fresh Kraken calls on home reads. Ambiguous REST keys or wsname aliases
    suppress direct links; the generic catalog is still available.
    """
    try:
        snapshot = desk.load("ultima_rilevazione.json", {})
    except (OSError, ValueError, UnicodeError):
        return {}
    if (not isinstance(snapshot, dict)
            or snapshot.get("rilevazione_utc") != report.get("rilevazione_utc")):
        return {}
    found = {}
    invalid_keys = set()
    names = {}
    def accept(key, name):
        if (not isinstance(key, str) or not SPOT_KEY_RE.fullmatch(key)
                or not isinstance(name, str) or not SPOT_NAME_RE.fullmatch(name)):
            return
        if key in found and found[key] != name:
            invalid_keys.add(key)
        if name in names and names[name] != key:
            invalid_keys.add(key)
            invalid_keys.add(names[name])
        found[key] = name
        names[name] = key
    markets = snapshot.get("markets")
    if isinstance(markets, dict):
        for row in markets.values():
            if isinstance(row, dict):
                accept(row.get("pair_key"), row.get("pair"))
    cards = snapshot.get("schede_v02")
    if isinstance(cards, list):
        for row in cards:
            if isinstance(row, dict) and isinstance(row.get("alternative"), list):
                for alt in row["alternative"]:
                    if isinstance(alt, dict):
                        accept(alt.get("pair_key"), alt.get("pair"))
    # Each acquired 4TF frame has its own verified Kraken pair identity.
    # Do not trust the top-level 4TF label alone as a second certificate.
    if isinstance(dossier, list):
        for row in dossier:
            frames = row.get("timeframe") if isinstance(row, dict) else None
            if isinstance(frames, dict):
                for frame in frames.values():
                    if isinstance(frame, dict) and frame.get("stato") in ("AGGIORNATO", "SCADUTO"):
                        accept(frame.get("pair_key"), frame.get("coppia"))
    return {key: name for key, name in found.items() if key not in invalid_keys}


def _decision_proposal_matches(proposal, bundle, positions, current_wallet_sha):
    """Use the original KDD packet quantities, not snapshot_id as a wallet SHA."""
    from scripts import kdd_bridge_g2 as bridge
    from scripts import kdd_wallet_packet_g0 as wallet
    if not isinstance(bundle, dict) or not isinstance(proposal, dict):
        return False
    packet = bundle.get("packet")
    if (bundle.get("schema") != bridge.SCHEMA_BUNDLE
            or not isinstance(packet, dict) or packet.get("schema") != wallet.SCHEMA
            or not isinstance(bundle.get("packet_sha256"), str)
            or bridge.digest(packet) != bundle["packet_sha256"]
            or proposal.get("snapshot_id") != bundle["packet_sha256"]
            or proposal.get("snapshot_utc") != packet.get("rilevazione_kdd_utc")):
        return False
    original = packet.get("patrimonio")
    rows = original.get("posizioni") if isinstance(original, dict) else None
    # The full source-wallet identity is optional in the old v001 packet.
    # Missing legacy evidence cannot be fabricated from quantities or a packet SHA.
    source_sha = (original.get("fotografia_portafoglio_sha256")
                  if isinstance(original, dict) else None)
    if (not isinstance(source_sha, str) or len(source_sha) != 64
            or any(ch not in "0123456789abcdef" for ch in source_sha)
            or source_sha != current_wallet_sha):
        return False
    if (not isinstance(rows, list) or len(rows) != len(positions)
            or original.get("n_posizioni") != len(rows)):
        return False
    for i, (old, current) in enumerate(zip(rows, positions)):
        if (not isinstance(old, dict) or not isinstance(current, dict)
                or old.get("indice") != i
                or old.get("token") != current.get("token")
                or old.get("stato_identita") != "VALIDA"):
            return False
        try:
            original_qty = wallet.amount(old.get("quantita_spot"), "quantita")
            current_qty = wallet.amount(current.get("quantita"), "quantita")
        except (wallet.PacketError, ValueError, TypeError):
            return False
        # wallet.amount is a finite decimal *string* and retains harmless
        # scale differences such as "4.20" vs "4.2". Never compare strings.
        from decimal import Decimal
        if ((original_qty is None) != (current_qty is None)
                or (original_qty is not None
                    and Decimal(original_qty) != Decimal(current_qty))):
            return False
    return True


def _original_futures_summary(exchange,proposal,bundle):
    if proposal.get("schema")!=exchange.bridge.SCHEMA_FUTURES:return ""
    try:
        evidence=exchange.proposal_evidence(proposal)
        comparison=exchange.consultation_comparison(proposal,bundle,economic_evidence=evidence)
        label=exchange.bridge.futures_label_from_comparison(comparison)
        return "<p><strong>"+html.escape(str(label),quote=True)+" · evidenze da riesaminare</strong></p>"+exchange.bridge.prospective_html_from_comparison(comparison)
    except (ValueError,OSError,KeyError,TypeError):
        return "<p>Confronto Futures non verificabile.</p>"


def decision_home():
    """Decision-first composition, sharing checks only for this page."""
    from scripts import kdd_drive_exchange as exchange
    return exchange.consultation(_decision_home)()


def _decision_home():
    """Decision-first composition of the existing KDD report and GPT archive."""
    esc = lambda value: html.escape(str(value), quote=True)
    now = dt.datetime.now(dt.timezone.utc)
    blocks = ["<section id='kdd-decisioni' aria-label='Quadro decisionale integrato'>"
              "<h2>Quadro decisionale · patrimonio e Spot</h2>"]
    try:
        report = desk.load("ultimo_report.json", {})
    except (OSError, ValueError, UnicodeError):
        report = None
    if not isinstance(report, dict) or not isinstance(report.get("posizioni"), list):
        blocks.append("<p role='status'>Quadro aggiunto non disponibile: report mancante "
                      "o non verificabile (report assente, incompleto o non leggibile). "
                      "Il cruscotto originale resta consultabile.</p>")
        report = None

    # The current document does not depend on the legacy decision archive.
    proposal, proposal_state, proposal_sha, events = None, "ASSENTE", None, []
    proposal_bundle=None
    historical_error=None
    archive_ref=None
    legacy_sync_error = sync_private_error = sync_validation_error = None
    try:
        from scripts import kdd_drive_exchange as exchange
        try:
            exchange.receive_synced()
        except exchange.FolderSyncError as exc:
            legacy_sync_error = str(exc)
        except exchange.PrivatePersistenceError as exc:
            sync_private_error = str(exc)
        except exchange.ProposalValidationError as exc:
            sync_validation_error = str(exc)
        except exchange.bridge.BridgeError:
            sync_validation_error = "STOP VALIDAZIONE: ricezione KDD non verificabile"
        item,archive_ref=exchange.current_document()
        if item:
            proposal,proposal_bundle=item
            proposal_sha=exchange.bridge.digest(proposal)
            proposal_state="DOCUMENTO CORRENTE"
        try:
            events=exchange.decision_history()
        except (ValueError,OSError) as exc:
            historical_error=str(exc)
    except Exception as exc:
        # The private incoming read is optional to the Spot home, but never
        # optional to diagnostic truth: an unreadable private file is not
        # an absent proposal. Keep it separate from any FolderSync STOP.
        proposal, proposal_state = None, (
            str(exc) if isinstance(exc, exchange.PrivatePersistenceError)
            else "ARCHIVIO NON VERIFICABILE · STOP")

    # Historical author statements remain a separate read-only timeline.
    # No decision status controls the current document or data freshness.
    author_history = ""
    if proposal_sha is not None and proposal is not None:
        related = [e for e in events if e["versione_sha256"] == proposal_sha]
        if related:
            ambiguous_seconds = exchange.uncertain_event_seconds(related)
            historical = [
                "<section id='kdd-author-history' aria-label='Storico degli eventi autore'>"
                "<h3>Eventi storici dell'autore · versione " +
                esc(proposal_sha) + "</h3>"
                "<p>Registrazioni dichiarate dall'autore; non certificano prezzi, "
                "risultati né ordini eseguiti.</p>"
            ]
            if ambiguous_seconds:
                historical.append(
                    "<p role='status'>Eventi con timestamp al secondo coincidente: "
                    "ordine reciproco non documentato. Non attribuire un ultimo "
                    "evento in base al nome del file o all'impronta.</p>")
            for event in related:
                historical.append(
                    "<p>Evento autore · " + esc(exchange.event_label(event["stato"])) +
                    " · " + esc(event["creato_utc"]) +
                    " · " + esc(event["nota"]) + "</p>")
            historical.append("</section>")
            author_history = "".join(historical)

    if proposal is None and proposal_state == "ASSENTE":
        if sync_private_error:
            proposal_state = "STOP PERSISTENZA PRIVATA · ricezione non verificabile"
        elif sync_validation_error:
            proposal_state = "STOP VALIDAZIONE · proposta ricevuta non verificabile"
        elif legacy_sync_error:
            proposal_state = "STOP FolderSync · ingresso non verificabile"
    if legacy_sync_error:
        blocks.append("<p role='status'>STOP FolderSync legacy: "
                      + esc(legacy_sync_error) + ". Proposta privata conservata.</p>")
    if sync_private_error:
        blocks.append("<p role='status'>STOP PERSISTENZA PRIVATA: "
                      + esc(sync_private_error) + "</p>")
    if sync_validation_error:
        blocks.append("<p role='status'>STOP VALIDAZIONE: "
                      + esc(sync_validation_error) + "</p>")

    # Retain the R5 historical archive diagnostic, never its old featured
    # approval view: historical faults cannot block the current document.
    historical_notice = ""
    try:
        if "STOP" in exchange.bridge.approved_html():
            historical_notice = "<p>Archivio non verificabile: STOP (solo storico locale).</p>"
    except Exception:
        historical_notice = ("<p>Archivio GPT temporaneamente non verificabile. "
                             "Nessuna proposta è stata certificata dallo storico locale.</p>")
    archive_html=("<section id='kdd-gpt-patrimonio'><h2>Proposte patrimoniali GPT · archivio</h2>"+
        exchange.drive_archive_html(archive_ref)+("<p>STOP DECISIONI STORICHE: "+esc(historical_error)+"</p>" if historical_error else "")+
        historical_notice+
        "<p><a href='/gpt'>Consulta anche gli originali ed eventi locali preesistenti</a></p></section>")
    if report is None:
        if proposal is not None:
            blocks.insert(1,"<section id='kdd-featured-proposal'><h3>Proposta GPT · DOCUMENTO CORRENTE</h3>"+
                "<p>Creata "+esc(proposal.get("creato_utc","non documentata"))+" · fotografia "+esc(proposal["snapshot_utc"])+" · "+esc(proposal_sha)+"</p>"+
                "<p>Scenario: "+esc(proposal["scenario"])+"</p><p>Alternativa: "+esc(proposal["scenario_alternativo"])+"</p>"+
                "<p>Posizioni della proposta: "+", ".join(esc(r["token"]) for r in proposal["posizioni"])+"</p>"+
                "<p>Report corrente non verificabile; nessuna attualità economica attestata. <a href='/gpt'>Apri la proposta completa</a>.</p>"+
                _original_futures_summary(exchange,proposal,proposal_bundle)+"</section>")
        else:
            blocks.append("<p>Proposta GPT: "+esc(proposal_state)+". <a href='/gpt'>Apri il ponte e l'archivio</a>.</p>")
        blocks.append(author_history)
        blocks.append("<details id='kdd-historical-proposals'><summary>Archivio su Drive</summary>"+archive_html+"</details>")
        return "".join(blocks)+"</section>"

    try:
        decisions = desk.load_decisions()
        observed = dt.datetime.fromisoformat(report["rilevazione_utc"])
    except (OSError, ValueError, KeyError, TypeError, UnicodeError):
        decisions, observed = [], None
    positions = report["posizioni"]
    complete = report.get("posizioni_valorizzate")
    incomplete = report.get("posizioni_incomplete")
    state = report.get("stato_totale", "NON VERIFICATO")
    numeric_total = report.get("totale_stimato_eur")
    valued = (isinstance(numeric_total, (int, float)) and not isinstance(numeric_total, bool)
              and math.isfinite(numeric_total) and state in ("PARZIALE", "COMPLETO")
              and isinstance(complete, int) and complete > 0)
    total = desk.fmt(numeric_total) + " €" if valued else "non disponibile"
    market_time = report.get("rilevazione_utc")
    market_fresh = _decision_age(market_time, now=now)
    balance = report.get("saldo_stato")
    balance = balance if isinstance(balance, dict) else {}
    balance_time = balance.get("acquisizione_saldo_utc")
    balance_fresh = _decision_age(balance_time, now=now)
    blocks.append("<div id='kdd-mobile-overview'><h3>Il tuo patrimonio</h3>"
                  "<p><strong>Valore indicativo: " + esc(total) + "</strong> · " +
                  str(len(positions)) + " posizioni · " +
                  esc(complete if isinstance(complete, int) else "n.d.") +
                  " valorizzate" +
                  (" · totale parziale, non intero patrimonio" if state == "PARZIALE" else "") +
                  "</p><p>Mercato: " + esc(market_fresh) + " · " +
                  esc(market_time or "ora non disponibile") +
                  " · Saldo: " + esc(balance_fresh) + " · " +
                  esc(balance_time or "ora non disponibile") +
                  "</p><p>Stime di mercato, non rendimento fiscale; T0 separato.</p></div>")
    blocks.append("<details id='kdd-source-clocks'><summary>Origine e orari dei dati</summary>")
    blocks.append("<p>Patrimonio: " + esc(state) + " · " +
                  str(len(positions)) + " posizioni" +
                  " · valorizzate " + esc(complete if isinstance(complete, int) else "n.d.") +
                  " · incomplete " + esc(incomplete if isinstance(incomplete, int) else "n.d.") +
                  " · totale indicativo EUR " + esc(total) +
                  (" (parziale, NON intero patrimonio)" if state == "PARZIALE" else "") +
                  "</p>")
    blocks.append("<p><b>Mercato pubblico:</b> fotografia " + esc(market_time or "assente") +
                  " · " + esc(market_fresh) + ".</p><p><b>Saldo privato:</b> fonte " +
                  esc(balance.get("origine", "non documentata")) + " · acquisizione " +
                  esc(balance_time or "assente") + " · " + esc(balance_fresh) +
                  ". La freschezza del mercato non aggiorna i saldi.</p>")
    blocks.append("</details>")
    dossier_state = report.get("dossier_stato")
    if isinstance(dossier_state, dict):
        blocks.append("<p><b>Qualità delle analisi:</b> " +
                      esc(dossier_state.get("stato", "NON VERIFICABILE")) +
                      " · copertura patrimoniale " +
                      esc(dossier_state.get("idoneita_analisi_patrimoniale", "NON ACCERTATA")) +
                      ". Dati fondamentali e macro non attestati restano da verificare.</p>")
        blocks.append("<details id='kdd-dossier-details'><summary>Dettagli sulla copertura</summary>")
        blocks.append("<p><b>Copertura dossier GPT:</b> " +
                      esc(dossier_state.get("stato", "NON VERIFICABILE")) +
                      " · idoneità " +
                      esc(dossier_state.get("idoneita_analisi_patrimoniale", "NON ACCERTATA")) +
                      ".</p>")
        blocks.append("</details>")

    historical_start = len(blocks)
    original_document=proposal
    economic_proposal=bool(proposal and proposal.get("schema") in exchange.bridge.EVIDENCE_SCHEMAS)
    proposal_economic_evidence=None
    if proposal is None:
        blocks.append("<article><h3>Proposta GPT · " + esc(proposal_state) +
                      "</h3><p>Nessuna valutazione patrimoniale attribuibile per questa home. "
                      "KDD presenta osservazioni, non decisioni GPT.</p>"
                      "<p><a href='/gpt'>Consulta o importa la proposta</a></p></article>")
    else:
        attributed = (
            isinstance(proposal.get("posizioni"), list)
            and len(proposal["posizioni"]) == len(positions)
            and all(isinstance(row, dict) and isinstance(pos, dict)
                    and row.get("indice") == i and row.get("token") == pos.get("token")
                    for i, (row, pos) in enumerate(zip(proposal["posizioni"], positions)))
            and _decision_proposal_matches(
                proposal, proposal_bundle, positions,
                report.get("fotografia_portafoglio_sha256")))
        blocks.append("<article><h3>Proposta GPT · " + esc(proposal_state) +
                      "</h3><p>Versione SHA256 " + esc(proposal_sha) +
                      " · creata "+esc(proposal.get("creato_utc","non documentata"))+" · fotografia GPT " + esc(proposal.get("snapshot_utc", "n.d.")) +
                      " · " + esc(_decision_age(proposal.get("snapshot_utc"), now=now)) +
                      ". Storico: un refresh del KDD non ricalcola il ragionamento GPT.</p>"
                      "<p><b>Scenario:</b> " + esc(proposal.get("scenario", "")) +
                      "</p><p><b>Alternativa:</b> " +
                      esc(proposal.get("scenario_alternativo", "")) +
                      "</p><p><b>Rischi:</b> " + esc(proposal.get("rischi_comuni", "")) +
                      "</p><p><b>Liquidità/limiti:</b> " +
                      esc(proposal.get("liquidita", "")) +
                      "</p><p><b>Riesame:</b> " + esc(proposal.get("revisione", "")) +
                      "</p><p><a href='/gpt'>Apri proposta completa e archivio</a>. "
                      "La proposta non dimostra un ordine eseguito.</p></article>")
        if economic_proposal:
            blocks.append("<p>Le quantità e i costi della proposta appartengono alla nuova acquisizione economica, "
                          "non al report storico mostrato sotto.</p>")
        elif not attributed:
            blocks.append("<p role='status'>Proposta storica NON RICONCILIATA con le "
                          "quantità e l'identità del patrimonio corrente: "
                          "azioni GPT originali NON attribuite alle posizioni attuali.</p>"
                          "<details><summary>Apri le posizioni della proposta originale "
                          "(solo storico)</summary>" +
                          "".join("<p>" + esc(row.get("token", "?")) + " · GPT storico: " +
                                  esc(row.get("azione", "n.d.")) + " · " +
                                  esc(row.get("tesi", "")) + "</p>"
                                  for row in (proposal.get("posizioni") or [])
                                  if isinstance(row, dict)) +
                          "</details>")
            proposal = None

    # Report presence must not hide post-approval author events: these are
    # historical statements, never active GPT recommendations.
    blocks.append(author_history)

    # Economic freshness is independent of document/wallet identity and
    # approval. A later market refresh never refreshes the author's GPT thesis.
    proposal_current = bool(
        proposal is not None
        and report.get("rilevazione_utc") == proposal.get("snapshot_utc")
        and _decision_age(report.get("rilevazione_utc"), now=now) == "RECENTE"
        and _decision_age(proposal.get("snapshot_utc"), now=now) == "RECENTE")
    if economic_proposal:
        proposal_current=False
        if proposal is not None:
            try:
                proposal_economic_evidence=exchange.proposal_evidence(proposal)
                exchange.bridge.require_current_evidence(proposal,proposal_bundle,proposal_economic_evidence,now=now)
                proposal_current=proposal["confronto_prospettico"]["stato"] in ("SIMULAZIONE_USDC","SIMULAZIONE_SPOT_FUTURES")
                if proposal_current:
                    blocks.append("<p>Evidenze mirate: saldo "+esc(proposal_economic_evidence["saldo"]["osservato_utc"])+
                                  " · ticker "+esc(proposal_economic_evidence["pubblico"]["ticker_utc"])+"</p>")
            except (ValueError,OSError,KeyError,TypeError):
                proposal_current=False
    if proposal is not None and not proposal_current:
        blocks.append("<p role='status'>La proposta resta attribuibile allo stesso "
                      "patrimonio ma NON È UNA PRIORITÀ GPT CORRENTE: "
                      "fotografia di mercato o evidenze da riesaminare.</p>")

    # Keep the full proposal, event timeline, versions and rejection details,
    # but do not lead the mobile home with historical synthetic material.
    proposal_base_recent=False
    if proposal_current and not sync_private_error and not sync_validation_error and not legacy_sync_error:
        try:
            if economic_proposal:
                proposal_base_recent=True
            else:
                proof=exchange.bridge.read_context(proposal_bundle,now=now)
                proposal_base_recent=(proof["mercato"]["stato"]==proof["saldo"]["stato"]=="RECENTE"
                               and balance_fresh=="RECENTE"
                               and exchange.bridge.instant(balance_time)==exchange.bridge.instant(
                                   proposal_bundle["packet"]["saldo"]["ultima_acquisizione_utc"]))
        except Exception:
            proposal_base_recent=False
    if (proposal_current and proposal.get("schema") in exchange.bridge.PROSPECTIVE_SCHEMAS
            and not proposal_base_recent):
        proposal_current=False
        blocks.append("<p role='status'>Proposta prospettica non attuale: saldo, mercato o ricezione da verificare.</p>")
    proposal_featured=original_document is not None
    current_article="".join(blocks[historical_start:]) if proposal_featured else ""
    futures_label=None
    if proposal_featured:
        try:
            original_evidence=exchange.proposal_evidence(original_document)
            comparison=exchange.consultation_comparison(original_document,proposal_bundle,economic_evidence=original_evidence)
            if original_document.get("schema")==exchange.bridge.SCHEMA_FUTURES:
                futures_label=exchange.bridge.futures_label_from_comparison(comparison)
            current_article+=exchange.bridge.prospective_html_from_comparison(comparison)
        except (ValueError,OSError,KeyError,TypeError):
            if original_document.get("schema")==exchange.bridge.SCHEMA_FUTURES:
                futures_label="Confronto Futures non verificabile"
            current_article+="<p>Confronto originale non verificabile.</p>"
    historical_proposals=("" if proposal_featured else "".join(blocks[historical_start:]))+archive_html
    del blocks[historical_start:]
    if proposal_featured:
        blocks.insert(1,"<section id='kdd-featured-proposal' aria-label='Proposta di prova corrente'>"+
            ("<p><strong>"+esc(futures_label)+(" · evidenze recenti" if proposal_current and proposal_base_recent else " · evidenze da riesaminare")+
                " · SOLO PROVA</strong></p>" if futures_label else
             "<p><strong>Proposta GPT attuale riconciliata · SOLO PROVA</strong></p>" if proposal_current and proposal_base_recent
             else "<p><strong>Proposta corrente · evidenze da riesaminare · SOLO PROVA</strong></p>")+
            current_article+"</section>")

    # Pair provenance belongs to the same completed snapshot and wallet digest.
    dossier = None
    # Pair identity is historical evidence tied to the exact market snapshot and
    # wallet SHA. Expiry of economic observations must not erase that identity.
    # The chart route checks AssetPairs and obtains fresh candles on opening.
    try:
        candidate = desk.load("dossier_multifonte.json", {})
        state_doc = report.get("dossier_stato")
        four = candidate.get("patrimonio_4tf") if isinstance(candidate, dict) else None
        wallet_sha = report.get("fotografia_portafoglio_sha256")
        if (isinstance(wallet_sha, str) and len(wallet_sha) == 64
                and isinstance(candidate, dict) and isinstance(state_doc, dict)
                and state_doc.get("stato") not in (
                    "NON_ALLINEATO", "NON_ALLINEATO_PATRIMONIO",
                    "PATRIMONIO_NON_VERIFICABILE")
                and candidate.get("kraken_istantanea_utc") == market_time
                and isinstance(four, dict)
                and four.get("rilevazione_kraken_utc") == market_time
                and wallet_sha == candidate.get("fotografia_portafoglio_sha256")
                == state_doc.get("fotografia_portafoglio_sha256")
                == four.get("portafoglio_sha256")
                and isinstance(four.get("posizioni"), list)
                and len(four["posizioni"]) == len(positions)):
            dossier = four["posizioni"]
    except (OSError, ValueError, KeyError, TypeError, UnicodeError):
        dossier = None
    observed_pairs = _decision_observed_pairs(report, dossier)

    blocks.append("<h3>Patrimonio strategico a gestione attiva</h3>"
                  "<p>Ogni asset resta riesaminabile: mantenere, incrementare, alleggerire, "
                  "uscire, ruotare oppure rinviare richiede ragioni e condizioni. "
                  "La valutazione KDD è distinta dal giudizio GPT e dalla scelta dell'autore.</p>")
    priorities = []
    rows = []
    for i, holding in enumerate(positions):
        if not isinstance(holding, dict):
            rows.append("<article>Posizione " + str(i+1) +
                        ": struttura non valida; quantità e giudizio non attribuibili.</article>")
            continue
        token = str(holding.get("token", "?"))
        quantity = holding.get("quantita")
        qtext = "Quantità non nota" if quantity is None else "Quantità: " + str(quantity)
        value = holding.get("valore_eur")
        vtext = (desk.fmt(value) + " €" if isinstance(value, (int, float))
                 and not isinstance(value, bool) and math.isfinite(value)
                 else "valore indicativo non disponibile")
        technical = holding.get("note")
        technical = "; ".join(str(x) for x in technical) if isinstance(technical, list) and technical else holding.get("errore", "Nessuna conclusione tecnica documentata")
        source = _decision_origin(token, holding.get("decisione"), decisions, observed)
        gpt = proposal["posizioni"][i] if proposal_current and proposal and not economic_proposal else None
        important = bool(holding.get("errore")) or (
            proposal_current and gpt is not None and
            gpt.get("azione") not in ("MANTENERE", "RINVIARE"))
        if important:
            priorities.append(token + ": " + ("dati incompleti" if holding.get("errore")
                                               else "ipotesi GPT " + str(gpt.get("azione"))))
        status = "Dati incompleti" if holding.get("errore") or vtext.startswith("valore indicativo") else "Valore stimato"
        entry = dossier[i] if dossier else None
        verified_pair = (
            isinstance(entry, dict) and entry.get("indice") == i
            and entry.get("token") == token
            and _decision_pair_identity(
                token, entry.get("coppia"), entry.get("pair_key"),
                entry.get("asset_base"), observed_pairs,
                entry.get("valuta_quotazione")))
        if verified_pair:
            key = esc(entry["pair_key"])
            navigation = (
                "<a href='/grafico/spot?pair=" + key +
                "&amp;tf=4h'>Grafico</a> · "
                "<a href='/analisi/spot?pair=" + key +
                "'>Confronta 4 timeframe</a>")
        else:
            navigation = "<a href='/mercati/spot'>Trova la coppia nel catalogo</a>"
        body = ("<article class='kdd-position'><p><strong>" + esc(token) +
                "</strong> · " + esc(vtext) + " · " + esc(status) +
                "</p><p class='kdd-position-chart'>" + navigation +
                "</p><details><summary>Quantità ed evidenze</summary><p>" +
                esc(qtext) +
                " · " + esc(vtext) + "</p><p><b>KDD (osservazione):</b> " +
                esc(technical) + "</p><p><b>Scelta registrata:</b> " +
                esc(holding.get("decisione", "nessuna")) + " · " + esc(source) + "</p>")
        if gpt:
            body += ("<p><b>GPT · " + esc(proposal_state) + ":</b> " +
                     esc(gpt.get("azione")) + " — " + esc(gpt.get("tesi")) +
                     "</p><p><b>Alternativa:</b> " + esc(gpt.get("alternativa")) +
                     " · <b>Rischi:</b> " + esc(gpt.get("rischi")) +
                     "</p><p><b>Invalidazione:</b> " + esc(gpt.get("invalidazione")) +
                     " · <b>Riesame:</b> " + esc(gpt.get("riesame")) +
                     "</p><p><b>Evidenze dichiarate GPT:</b> " +
                     esc(gpt.get("evidenze")) + " · <b>Costi dichiarati GPT:</b> " +
                     esc(gpt.get("costi")) + "</p>")
        else:
            body += "<p>GPT: nessuna valutazione collegabile a questa posizione.</p>"
        route = holding.get("percorso_usdc")
        if isinstance(route,dict):
            kind = route.get("tipo")
            if kind in ("NATIVA","PERCORSO_INCROCIATO_NON_ATTESTATO_PRO"):
                label = ("nativa" if kind=="NATIVA" else "via mercati sottostanti, ipotesi non attestata Pro")
                body += ("<p><b>Riferimento operativo USDC:</b> "
                         + esc(route.get("coppia_operativa")) + " · " + esc(label)
                         + " · " + esc(" / ".join(str(v) for v in (route.get("mercati_sottostanti") or [])))
                         + ". Accesso al conto da verificare; fotografia del report.</p>")
            else:
                body += ("<p><b>Riferimento operativo USDC:</b> "
                         + esc(route.get("motivo") or "non acquisito") + ".</p>")
        if verified_pair:
            body += ("<p><b>Coppia documentata da dossier KDD:</b> " +
                     esc(entry["coppia"]) + ". Fonte: dossier KDD e fotografia Kraken " +
                     esc(market_time or "data non disponibile") +
                     " (identità storica, prezzi da aggiornare). " +
                     "Elegibilità sul conto non verificata. " +
                     _decision_pair_links(entry["pair_key"], frames=entry.get("timeframe")) +
                     "</p>")
        else:
            declared = (entry.get("coppia") if isinstance(entry, dict)
                        and isinstance(entry.get("coppia"), str) else None)
            body += ("<p>Coppia e grafici diretti: identità non riconciliata "
                     "con il dossier e la fotografia documentata." +
                     (" Coppia dichiarata NON CONFERMATA: " + esc(declared) + "."
                      if declared else "") + "</p>")
        rows.append(body + "</details></article>")
    blocks.append("<details id='kdd-priorities'><summary>Attenzioni da esaminare</summary>")
    if priorities:
        blocks.append("<p><b>Attenzioni da esaminare (non ordini):</b> " +
                      esc("; ".join(priorities[:3])) +
                      (" · altre nel patrimonio completo" if len(priorities) > 3 else "") +
                      ".</p>")
    else:
        blocks.append("<p>Nessuna priorità deducibile da questi dati: "
                      "non equivale a una decisione di mantenere tutto il patrimonio.</p>")
    blocks.append("</details>")
    blocks.append("<section id='kdd-all-positions' aria-label='Posizioni patrimoniali'>"
                  "<h3>Le posizioni (" + str(len(positions)) + ")</h3>" +
                  "".join(rows) + "</section>")

    blocks.append("<h3>Opportunità operative Spot · segnalazioni KDD</h3>")
    candidates = report.get("schede_v02")
    if not isinstance(candidates, list) or not candidates:
        blocks.append("<p>Nessuna opportunità tecnica documentata in questo report. "
                      "Occorre confrontare mercato e alternative; non è una decisione automatica di attesa.</p>")
    else:
        shown = 0
        old_plan = report.get("piano_gpt")
        for item in candidates:
            if shown >= 3:
                break
            if not isinstance(item, dict):
                continue
            shown += 1
            token = str(item.get("token", "?"))
            body = ("<article><h4>" + esc(token) + " · KDD: " +
                    esc(item.get("esito", "NON VALUTATO")) + "</h4><p>" +
                    esc(item.get("perche_selezionato", "Selezione non motivata")) +
                    " · " + esc(item.get("sintesi", "")) +
                    "</p><p>Alternativa tecnica e criticità: " +
                    esc("; ".join(str(x) for x in (item.get("criticita") or [])) or
                        "Confronto da verificare nel dossier") + ".</p>")
            pair = item.get("coppia_analisi")
            options = item.get("alternative")
            chosen = None
            if market_fresh == "RECENTE" and isinstance(options, list):
                matching = [alt for alt in options if isinstance(alt, dict)
                            and alt.get("pair") == pair
                            and _decision_pair_identity(token, pair, alt.get("pair_key"),
                                                        pair.split("/", 1)[0] if isinstance(pair, str) else None,
                                                        observed_pairs, alt.get("quote"))]
                if len(matching) == 1:
                    chosen = matching[0]["pair_key"]
            if chosen:
                body += ("<p><b>Coppia Kraken esaminata:</b> " + esc(pair) +
                         " · " + _decision_pair_links(chosen) + "</p>")
            else:
                body += "<p>Coppia di approfondimento non verificabile su questo snapshot: apri il catalogo.</p>"
            alternatives = [alt.get("pair") for alt in (options or [])
                            if isinstance(alt, dict) and alt.get("pair") != pair] if isinstance(options, list) else []
            body += ("<p>Altre coppie da confrontare: " +
                     esc(", ".join(str(x) for x in alternatives) or "non documentate") +
                     ". La negoziabilità del conto non è attestata.</p>")
            costs = item.get("costi_roundtrip")
            body += ("<p>Costi: " +
                     ("simulazioni KDD nel dettaglio originale; non provano fill"
                      if isinstance(costs, list) and costs else "nessun costo utilizzabile documentato") +
                     ".</p>")
            if (isinstance(old_plan, dict) and "errore" not in old_plan
                    and old_plan.get("mercato") == "SPOT"
                    and old_plan.get("token") == token and old_plan.get("coppia") == pair):
                body += ("<details><summary>Vecchio piano GPT Spot (solo storico)</summary>"
                         "<p><b>GPT · vecchio piano Spot singolo-token:</b> " +
                         esc(old_plan.get("azione")) + " · " +
                         esc(old_plan.get("tesi")) + "</p><p>Ingresso: " +
                         esc(old_plan.get("condizione_ingresso")) +
                         " · invalidazione: " + esc(old_plan.get("condizione_invalidazione")) +
                         " · uscita: " + esc(old_plan.get("condizione_uscita")) +
                         " · capitale: " + esc(old_plan.get("capitale")) +
                         " · riesame: " + esc(old_plan.get("revisione")) +
                         ". Fotografia GPT " + esc(old_plan.get("snapshot_kraken_utc")) +
                         " · " + esc(_decision_age(old_plan.get("snapshot_kraken_utc"), now=now)) +
                         ".</p></details>")
            else:
                body += ("<p><b>GPT:</b> nessuna proposta operativa validata e collegata "
                         "a questa coppia. Lo scanner non indica un acquisto, "
                         "un ingresso, un importo o un ordine.</p>")
            blocks.append("<article><p><strong>" + esc(token) + "</strong> · " +
                          esc(item.get("esito", "NON VALUTATO")) +
                          " · caso da esaminare, non ordine</p>"
                          "<details><summary>Analisi Spot, coppie e limiti</summary>" +
                          body + "</details></article>")
    blocks.append("<p><a href='/mercati/spot'>Esplora il catalogo completo Kraken Spot</a>"
                  " · <a href='/gpt'>Discuti le ipotesi in ChatGPT e consulta l'archivio</a>.</p>")
    blocks.append("<section id='kdd-gpt-current'><h3>GPT e proposte</h3>")
    if proposal_featured:
        blocks.append("<p><a href='#kdd-featured-proposal'>Torna alla proposta corrente</a>.</p>")
    elif proposal_current:
        blocks.append("<p><strong>Proposta GPT attuale riconciliata</strong> · " +
                      esc(proposal_state) + " · " +
                      esc(proposal.get("scenario", "")) +
                      ". <a href='/gpt'>Apri la proposta</a>.</p>")
    else:
        blocks.append("<p role='status'><strong>Nessuna proposta GPT attuale</strong>. "
                      "Le prove e le proposte precedenti non sono decisioni sulle posizioni di oggi. "
                      "<a href='/gpt'>Consulta il ponte GPT</a>.</p>")
    blocks.append("<details id='kdd-historical-proposals'><summary>Archivio proposte su Drive</summary>" +
                  historical_proposals + "</details></section>")
    return "".join(blocks) + "</section>"


def asset_request_panel():
    """Same localhost control surface as refresh, no second daemon or scanner."""
    records=desk.load("config.json",{})
    requested=records.get("analisi_asset_richiesti",[]) if isinstance(records,dict) else []
    recent=[]
    for item in requested if isinstance(requested,list) else []:
        if not isinstance(item,dict) or item.get("origine") not in (
                "CLI_ESPLICITO_LOCALE","UI_ESPLICITA_LOCALE"):
            continue
        token=item.get("token")
        if not isinstance(token,str) or not re.fullmatch(r"[A-Z0-9]{2,20}",token):
            continue
        recent.append(html.escape(token,quote=True))
    summary=("Richiesti: "+", ".join(recent[-3:])+
             " · analisi al prossimo aggiornamento, non acquisti."
             if recent else "Nessuna richiesta manuale aggiuntiva registrata.")
    return (
      "<form method='post' action='/richiedi-asset' id='kdd-asset-form'>"
      f"<input type='hidden' name='token' value='{html.escape(TOKEN, quote=True)}'>"
      "<label for='kdd-nuovo-asset'>Esamina un asset fuori dal wallet e dallo scanner:</label> "
      "<input id='kdd-nuovo-asset' name='asset' maxlength='20' minlength='2' "
      "pattern='[A-Za-z0-9]{2,20}' placeholder='es. STRK' autocomplete='off' required> "
      "<button type='submit'>Registra richiesta pubblica</button></form>"
      "<p>"+summary+"</p>"
      "<p>Il KDD verificherà la coppia Kraken e l'identità durante «Aggiorna dati ora». "
      "Il simbolo da solo non prova il progetto. Nessun ordine.</p>"
    )


def with_controls(page: str, result: str = "") -> str:
    """Aggiornamento senza bloccare Chrome; quando pronto aggiorna da solo la pagina."""
    running = job_snapshot()["stato"] == "in_corso"
    labels = {
        "ok": "Dati aggiornati: rilevazione caricata.",
        "errore": "Aggiornamento fallito: i prezzi precedenti restano visibili con la loro data.",
        "avviato": "Aggiornamento avviato: attendi, questa pagina si ricaricherà da sola.",
        "occupato": "Un aggiornamento è già in corso: attendi, non occorre ripremere.",
    }
    message = labels.get(result, "Aggiornamento in corso: attendi..." if running else "")
    if result=="asset-registrato":
        message = "Richiesta asset registrata; premi «Aggiorna dati ora» per cercarne le fonti."
    elif result=="asset-occupato":
        message = "Registrazione in corso; riprova dalla stessa pagina."
    handoff = job_snapshot()
    if not running and handoff["stato"] == "riuscito":
        if handoff["handoff_stato"] == "pronto_per_foldersync":
            message += " Dossier preparato per FolderSync (ricezione su Drive da verificare)."
        elif handoff["handoff_stato"] == "non_preparato":
            message += " Dossier NON preparato: nessun nuovo invio attestato. Apri /gpt per verificare."
    disabled = " disabled" if running else ""
    try:
        from scripts import kdd27_runtime as k27
        latest_requests = k27.Store().dossier_status(limit=1)
        last_request = latest_requests[0] if latest_requests else None
        dossier_info = ('Ultimo dossier: ' + html.escape(last_request['status']) +
                        ' (' + html.escape(last_request['request_id'][:12]) + ')' if last_request
                        else 'Nessun dossier esplicito richiesto')
        if last_request:
            dossier_info += (' · Pubblicazione: ' +
                             html.escape(last_request.get('publication_state')
                                         or 'NON_VERIFICATA'))
            if last_request.get("dossier_sha") or last_request.get("economic_sha"):
                label="Apri evidenza economica locale" if last_request.get("economic_sha") else "Apri dossier storico conservato"
                dossier_info += (" · <a href='/dossier/archivio?request_id=" +
                    urllib.parse.quote(last_request["request_id"],safe="") + "'>"+label+"</a>")
            if last_request.get('quality_json'):
                import json as _json
                try:
                    quality=_json.loads(last_request['quality_json'])
                    dossier_info += (' · Fonti: ' +
                        html.escape(quality.get('stato_fonti') or 'NON_VERIFICATE') +
                        ' · Idoneità: ' +
                        html.escape(quality.get('idoneita') or 'NON_DETERMINATA'))
                except (ValueError,TypeError):
                    dossier_info += ' · Qualità non verificabile'
    except Exception:
        dossier_info = 'Registro richieste dossier temporaneamente non disponibile'
    toolbar = (
        "<section style='margin:18px 0;padding:16px;background:#22334e;border-radius:12px'>"
        "<form method='post' action='/aggiorna' id='kdd-refresh-form'>"
        f"<input type='hidden' name='token' value='{html.escape(TOKEN, quote=True)}'>"
        "<button id='kdd-refresh-button' style='font:inherit;padding:12px 18px;border:0;"
        "border-radius:9px;background:#80cbff;color:#06162b;font-weight:700' "
        f"type='submit'{disabled}>↻ Aggiorna dati ora</button>"
        "</form>"
        "<form method='post' action='/dossier/richiedi' id='kdd-dossier-form'>"
        f"<input type='hidden' name='token' value='{html.escape(TOKEN, quote=True)}'>"
        f"<input type='hidden' name='request_id' value='{secrets.token_hex(16)}'>"
        "<button type='submit'>Prepara dossier approfondito su richiesta</button>"
        "</form><p role='status'>" + dossier_info + "</p>"
        "<p><a href='/dossier/stato'>Stato delle richieste dossier</a> · "
        "<a href='/gpt/grafici'>Grafici delle evidenze originali</a></p>"
        "<p><a href='/monitor/autonomia'>Autonomia e segnalazioni</a></p><p><a href='/monitor/fonti'>Copertura e freschezza delle fonti</a></p>"
        "<p><a style='font-weight:700;color:#8aceff' href='/mercati/spot'>"
        "🌐 Seleziona coppia Kraken Spot · grafici 15m / 1H / 4H / 1D</a></p>"
        "<p><a href='/gpt'>📄 Proposte GPT nel KDD</a></p>"
        + asset_request_panel() +
        "<p>Server solo su questo Samsung · prezzi pubblici · nessun ordine.</p>"
        f"<p id='kdd-refresh-status' role='status'>{html.escape(message)}</p>"
        "</section>"
    )
    js = """<script>
(function () {
  const status = document.getElementById('kdd-refresh-status');
  const button = document.getElementById('kdd-refresh-button');
  const outcome = new URLSearchParams(window.location.search).get('esito');
  let checks = 0;
  const pending = outcome === 'avviato' || outcome === 'occupato' || __RUNNING__;
  if (!pending) return;
  button.disabled = true;
  async function poll() {
    try {
      const response = await fetch('/stato', {cache:'no-store'});
      if (!response.ok) throw new Error('Stato HTTP ' + response.status);
      const job = await response.json();
      if (job.stato === 'riuscito') {
        window.location.replace('/?esito=ok');
        return;
      }
      if (job.stato === 'errore') {
        window.location.replace('/?esito=errore');
        return;
      }
      if (job.stato !== 'in_corso') {
        status.textContent = 'Nessun aggiornamento attivo. Puoi riprovare.';
        button.disabled = false;
        return;
      }
      checks++;
      status.textContent = 'Kraken: raccolta dati in corso (' + Math.round(checks * 2.5) +
        ' secondi circa). La pagina si aggiorna da sola, non premere ancora.';
      window.setTimeout(poll, 2500);
    } catch (e) {
      status.textContent = 'Stato temporaneamente non disponibile: riprovo automaticamente.';
      window.setTimeout(poll, 5000);
    }
  }
  poll();
})();
</script>""".replace("__RUNNING__", "true" if running else "false")
    target = "<h2>1 · Decisioni e posizioni</h2>"
    # La descrizione del file statico non deve apparire nel cruscotto servito.
    static_notice = ("<p class='muted'>Questa copia HTML è una fotografia: per ricevere nuovi prezzi apri il "
                     "<a href='http://127.0.0.1:8765/'>cruscotto locale aggiornabile</a> "
                     "(richiede Termux attivo).</p>")
    page = page.replace(static_notice, "", 1)
    try:
        decision_panel = decision_home()
    except Exception:
        # Never let this optional overlay prevent the intact original home from loading.
        decision_panel = ("<section id='kdd-decisioni' role='status'><h2>Quadro decisionale</h2>"
                          "<p>Riepilogo aggiunto non disponibile. "
                          "Patrimonio originale, Spot, grafici e aggiornamento restano accessibili. Archivio GPT temporaneamente non verificabile: STOP. <a href='/gpt'>Archivio GPT</a>.</p></section>")
    if target not in page:
        # Unexpected legacy markup: do not discard the original HTML/navigation.
        return page.replace("</body>", toolbar + js + decision_panel + "</body>", 1)
    before, after = page.split(target, 1)
    if "</header>" not in before:
        return before + toolbar + js + decision_panel + target + after
    header, legacy = before.split("</header>", 1)
    # Keep existing Spot plan and archives intact but secondary. Their script
    # freshness callbacks continue running; no archive or contract is rewritten.
    old_spot = ("<details id='kdd-legacy-spot'><summary>Apri precedenti piani Spot "
                "singolo-token e verifiche storiche</summary>" + legacy +
                "</details>")
    part2 = "<h2>2 · Candidati da valutare</h2>"
    part3 = "<h2>3 · Macroeconomia e geopolitica</h2>"
    if part2 in after and part3 in after:
        old_wallet, remaining = after.split(part2, 1)
        old_scan, last = remaining.split(part3, 1)
        diagnostics = (
            "<details id='kdd-wallet-diagnostics'><summary>Apri patrimonio originale "
            "e diagnostica dettagliata</summary>" + target + old_wallet + "</details>"
            "<details id='kdd-spot-diagnostics'><summary>Apri schede scanner, "
            "costi e dati tecnici completi</summary>" + part2 + old_scan + "</details>" +
            part3 + last)
    else:
        # Source markup changed: retain it verbatim rather than moving sections
        # by unverified text boundaries.
        diagnostics = target + after
    return (header + "</header>" + toolbar + js + decision_panel +
            old_spot + diagnostics)


def load_sui_chart(timeframe, public_kraken=None):
    """4H remains sourced from the verified dossier; other frames are Kraken OHLC.
    
    No account lookup or private API is involved in switching timeframes.
    """
    if timeframe not in grafico_4h.TIMEFRAMES:
        raise ValueError("Timeframe non consentito")
    if timeframe == "4h":
        return grafico_4h.page_from_dossier(desk.DIR / "dossier_multifonte.json")
    interval = grafico_4h.TIMEFRAMES[timeframe][0]
    fetch = public_kraken or desk.kraken
    result = fetch("OHLC", pair="SUIEUR", interval=interval)
    candles = grafico_4h.data_from_kraken_ohlc(result, timeframe)
    return grafico_4h.page_from_data(candles)


def load_sui_comparison(public_kraken=None, now=None):
    """Read four independent closed Kraken Spot intervals on demand.

    An out-of-date local 4H chart dossier must never block or bias the
    comparison. If Kraken 4H is missing, report it missing instead of
    substituting an older dossier or silently interpolating candles.
    """
    fetch = public_kraken or desk.kraken
    now = now or dt.datetime.now(dt.timezone.utc)
    keys = {"15m": "15m", "1H": "1h", "4H": "4h", "1D": "1d"}
    frames = {}
    for name, key in keys.items():
        try:
            interval = grafico_4h.TIMEFRAMES[key][0]
            result = fetch("OHLC", pair="SUIEUR", interval=interval)
            frames[name] = grafico_4h.data_from_kraken_ohlc(
                result, key, now=now)
        except (ValueError, OSError, RuntimeError, TypeError, KeyError, IndexError) as exc:
            frames[name] = {"errore": "Acquisizione o validazione: " + type(exc).__name__}
    return grafico_4h.compare_timeframes(frames, now=now)


def render_sui_comparison(report, *, pair_key=None, home_url="/"):
    """Escaped server-side HTML. No JavaScript or private assets."""
    def esc(value):
        return html.escape(str(value), quote=True)
    def price(value):
        # A fixed five decimal places could print a genuine, very small price
        # as 0.00000. Use significant figures for arbitrary Kraken pairs.
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value)):
            return "—"
        return f"{value:.10g}"
    pair = report["coppia"]
    base, quote = pair.split("/", 1)
    pair_label = spot_friendly_label(pair) if pair_key is not None else pair
    volume_base = {"XBT": "BTC", "XDG": "DOGE"}.get(base, base)
    if pair_key is not None and not re.fullmatch(r"[A-Za-z0-9_.-]{2,48}", pair_key):
        raise ValueError("Chiave Kraken non valida")
    graph_root = ("/grafico/spot?pair=" + urllib.parse.quote(pair_key, safe="") +
                  "&tf=" if pair_key else "/grafico/sui-4h?tf=")
    labels = {
        "PREZZO_SOPRA_EMA20_SOPRA_EMA50": "Close > EMA20 > EMA50",
        "PREZZO_SOTTO_EMA20_SOTTO_EMA50": "Close < EMA20 < EMA50",
        "CONFIGURAZIONE_MISTA": "Assetto misto",
        "NON_VALUTABILE": "Non valutabile",
    }
    rows = []
    for item in report["timeframe"]:
        name = esc(item["timeframe"])
        link = {"15m": "15m", "1H": "1h", "4H": "4h", "1D": "1d"}[item["timeframe"]]
        title = ('<a href="' + esc(graph_root + link) + '">' +
                 name + ' → grafico</a>')
        if item["stato"] != "AGGIORNATO":
            reason = esc(item.get("motivo", "Candela chiusa non recente"))
            state = esc(item["stato"])
            rows.append(f'<article class="frame"><h2>{title}</h2><p class="warning">'
                        f'{state}: {reason}</p>'
                        f'<p>{esc(item.get("chiusura_utc", "Orario non disponibile"))}</p></article>')
            continue
        vol = item["volume_vs_media20"]
        vol_text = "non calcolabile" if vol is None else f'{vol:.2f} × media delle 20 barre precedenti'
        # Non trasformare volumi base piccoli ma positivi in uno zero apparente.
        volume_text = f"{item['volume']:.10g}"
        rows.append(
            f'<article class="frame"><h2>{title}</h2>'
            f'<p class="status">AGGIORNATO · {esc(item["candele"])} barre chiuse</p>'
            f'<p><strong>{esc(labels[item["orientamento"]])}</strong></p>'
            f'<p>Close: <b>{price(item["close"])} {esc(quote)}</b> · '
            f'EMA20: {price(item["ema20"])} {esc(quote)} · EMA50: {price(item["ema50"])} {esc(quote)}</p>'
            f'<p>Volume ultima candela: {esc(volume_text)} {esc(volume_base)}; '
            f'rapporto: {esc(vol_text)}</p>'
            f'<p>S/R euristici più vicini: supporto {price(item["supporto_vicino"])} {esc(quote)}; '
            f'resistenza {price(item["resistenza_vicina"])} {esc(quote)}</p>'
            f'<p class="time">Candela chiusa: {esc(item["chiusura_utc"])} UTC<br>'
            f'Rilevazione: {esc(item["rilevazione_utc"])} UTC<br>'
            f'Fonte: {esc(item["fonte"])}</p></article>'
        )
    quadro_labels = {
        "ALLINEAMENTO_RIALZISTA_DESCRITTIVO":
            "Tutti i quattro timeframe hanno Close > EMA20 > EMA50.",
        "ALLINEAMENTO_RIBASSISTA_DESCRITTIVO":
            "Tutti i quattro timeframe hanno Close < EMA20 < EMA50.",
        "CONFIGURAZIONE_MISTA":
            "I timeframe non hanno tutti la stessa disposizione rispetto alle EMA.",
        "CONFRONTO_INCOMPLETO":
            "Uno o più timeframe non sono verificabili: nessuna conclusione complessiva.",
    }
    picture = quadro_labels[report["quadro"]]
    # Static read-only HTML; values are local market observations, not trades.
    if home_url not in ("/", "http://127.0.0.1:8765/"):
        raise ValueError("Destinazione non valida")
    return ("""<!doctype html><html lang="it"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>KDD | Confronto __PAIR__ multitimeframe</title>
<style>:root{color-scheme:dark;font-family:system-ui;background:#0b1221;color:#eaf0fa}
body{margin:auto;padding:14px;max-width:860px;line-height:1.5}
h1{font-size:1.28rem}h2{font-size:1.06rem;margin:0 0 10px}
a{color:#8aceff}.frame,.top{border:1px solid #34415d;background:#151f32;
border-radius:12px;margin:12px 0;padding:14px}
.frame p{margin:6px 0}.time{font-size:.82rem;color:#b3c1d8;overflow-wrap:anywhere}
.status{color:#85e6bc}.warning{color:#ffd48a}
.note{color:#b3c1d8;font-size:.92rem}
strong{color:#dce9ff}</style></head><body>
<p><a href="__HOME_URL__">← Cruscotto</a> · <a href="/mercati/spot">Seleziona coppia</a> · <a href="__GRAPH_URL__">Grafico 4H</a></p>
<h1>🔎 KDD · Confronto __PAIR__</h1>
<p>15m · 1H · 4H · 1D — candele Kraken Spot CHIUSE</p>
<section class="top"><h2>Quadro descrittivo: __STATE__</h2>
<p>__PICTURE__</p><p class="note">__WARNING__</p>
<p class="time">Confronto elaborato: __OBSERVED__ UTC</p></section>
__CARDS__
<p class="note">La lettura vale soltanto per le rilevazioni mostrate. Il volume
è confrontato con le 20 barre chiuse precedenti dello stesso timeframe.
S/R sono livelli euristici calcolati dalla cronologia disponibile.
La classificazione rispetto alle EMA non misura la probabilità di guadagno.
Nessuna operazione, nessun segnale BUY/SELL.</p>
<p class="note">Il confronto interroga Kraken Spot pubblico per tutti e quattro
gli intervalli a ogni apertura. Il grafico è una vista separata: controlla
la fonte e l'ora riportate sulla sua pagina, che possono differire.</p>
<p><a href="__HOME_URL__">← Torna al cruscotto</a></p>
</body></html>"""
        .replace("__HOME_URL__", esc(home_url))
        .replace("__STATE__", esc(report["stato"]))
        .replace("__PICTURE__", esc(picture))
        .replace("__WARNING__", esc(report["avvertenza"]))
        .replace("__OBSERVED__", esc(report["rilevazione_confronto_utc"]))
        .replace("__PAIR__", esc(pair_label))
        .replace("__GRAPH_URL__", esc(graph_root + "4h"))
        .replace("__CARDS__", "".join(rows)))



# Identita scelta dal catalogo Kraken; nessun token privilegiato.
SPOT_KEY_RE = re.compile(r"[A-Za-z0-9_.-]{2,48}\Z")
SPOT_NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,40}/[A-Za-z0-9._-]{1,40}\Z")


class KrakenMarketDataUnavailable(RuntimeError):
    """Data/source failure is not a user-invalid pair or timeframe."""


def spot_catalog(public_kraken=None):
    """Coppie AssetPairs attualmente online: non prova accessibilita sul conto."""
    fetch = public_kraken or desk.kraken
    raw = fetch("AssetPairs")
    if not isinstance(raw, dict):
        raise KrakenMarketDataUnavailable("Catalogo Kraken non verificabile")
    out = {}
    for key, row in raw.items():
        if not isinstance(key, str) or not SPOT_KEY_RE.fullmatch(key):
            continue
        if key.lower().endswith(".d") or not isinstance(row, dict):
            continue
        name = row.get("wsname")
        if row.get("status") != "online" or not isinstance(name, str):
            continue
        if not SPOT_NAME_RE.fullmatch(name):
            continue
        base, quote = name.split("/", 1)
        altname = row.get("altname")
        if not isinstance(altname, str) or not SPOT_KEY_RE.fullmatch(altname):
            altname = None
        out[key] = {"pair_key": key, "pair": name, "base": base, "quote": quote,
                    "altname": altname, "eligibilita_conto": "NON_VERIFICATA"}
    if not out:
        raise KrakenMarketDataUnavailable("Nessuna coppia online verificabile")
    # A REST response alias must resolve to exactly one market in the
    # *whole* catalog, including non-online REST keys. A synthetic collision
    # must never let candles of B be labelled with A's selected pair.
    owner = {}
    wsname_owner = {}
    for key, meta in out.items():
        # A Kraken wsname must have a single REST-key owner. Distinct
        # altnames do not disambiguate two keys claiming the same book.
        previous_wsname = wsname_owner.setdefault(meta["pair"], key)
        if previous_wsname != key:
            raise KrakenMarketDataUnavailable("Identità Kraken REST/wsname ambigua")
        for symbol in (key, meta["altname"]):
            if symbol is None:
                continue
            if symbol in raw and symbol != key:
                raise KrakenMarketDataUnavailable("Identità Kraken REST/alias ambigua")
            previous = owner.setdefault(symbol, key)
            if previous != key:
                raise KrakenMarketDataUnavailable("Identità Kraken alias ambigua")
    return out


def spot_lookup(pair_key, catalog):
    if (not isinstance(pair_key, str) or not SPOT_KEY_RE.fullmatch(pair_key)
            or pair_key not in catalog):
        raise ValueError("Coppia assente o non online nel catalogo Kraken")
    return catalog[pair_key]


class KrakenPairMismatch(RuntimeError):
    """Kraken OHLC supplied candles under an unrelated market identifier."""


def checked_spot_ohlc(raw, meta):
    """Bind a single response market to the exact AssetPairs pair/altname.

    REST OHLC response symbols need not equal wsname; never trust the first
    non-'last' array and then label it with the requested pair.
    """
    if not isinstance(raw, dict):
        raise KrakenPairMismatch("Risposta OHLC non valida")
    symbols = [name for name in raw if name != "last"]
    accepted = {meta["pair_key"]}
    if meta.get("altname"):
        accepted.add(meta["altname"])
    if len(symbols) != 1 or symbols[0] not in accepted:
        raise KrakenPairMismatch("Identita mercato OHLC differente dalla coppia richiesta")
    return raw


def verified_ohlc_fetch(fetch, catalog, endpoint, **params):
    """Validate identity before any consumer sees an OHLC response."""
    if endpoint != "OHLC":
        return fetch(endpoint, **params)
    meta = spot_lookup(params.get("pair"), catalog)
    return checked_spot_ohlc(fetch(endpoint, **params), meta)


def spot_request_pair(path, query):
    """Return None only for the selector route; reject missing/duplicate pairs."""
    if path == "/mercati/spot":
        return None
    values = urllib.parse.parse_qs(query, keep_blank_values=True).get("pair", [])
    if (path not in ("/grafico/spot", "/analisi/spot") or len(values) != 1
            or not SPOT_KEY_RE.fullmatch(values[0])):
        raise ValueError("Coppia non specificata o identificativo non valido")
    return values[0]


def spot_friendly_label(pair):
    """Show common token name while preserving Kraken's actual market symbol."""
    base, quote = pair.split("/", 1)
    aliases = {"XBT": "BTC", "XDG": "DOGE"}
    if base in aliases:
        return aliases[base] + "/" + quote + " (Kraken " + pair + ")"
    return pair


def spot_observed_candidates(catalog, snapshot):
    """Use KDD's EXISTING ranked public scan, never rank by alphabet or invent setups.

    Link only an exact catalogued Kraken pair. Do not read portfolio or balances.
    """
    if not isinstance(snapshot, dict):
        return []
    raw = snapshot.get("schede_v02")
    if not isinstance(raw, list):
        return []
    found = []
    used = set()
    for item in raw[:12]:
        if not isinstance(item, dict):
            continue
        name = item.get("coppia_analisi")
        options = item.get("alternative")
        if not isinstance(name, str) or not isinstance(options, list):
            continue
        key = None
        for candidate in options:
            if not isinstance(candidate, dict) or candidate.get("pair") != name:
                continue
            possible = candidate.get("pair_key")
            if (isinstance(possible, str) and possible in catalog
                    and catalog[possible]["pair"] == name):
                key = possible
                break
        if key is None or key in used:
            continue
        base = catalog[key]["base"].upper()
        normalized = {"XBT": "BTC", "XDG": "DOGE"}.get(base, base)
        if str(item.get("token") or "").upper() != normalized:
            continue
        used.add(key)
        found.append({
            "pair_key": key, "pair": name,
            "categoria": str(item.get("categoria") or "Caso da esaminare")[:90],
            "esito": str(item.get("esito") or "Analisi da verificare")[:90],
            "perche": str(item.get("perche_selezionato") or "")[:300],
            "sintesi": str(item.get("sintesi") or "")[:300],
            "evidenze": [str(x)[:180] for x in item.get("evidenze", [])[:5]
                          if isinstance(x, str)] if isinstance(item.get("evidenze"), list) else [],
            "criticita": [str(x)[:180] for x in item.get("criticita", [])[:5]
                          if isinstance(x, str)] if isinstance(item.get("criticita"), list) else [],
        })
        if len(found) == 6:
            break
    return found


def spot_priority_panel(catalog, snapshot, *, now=None, preview=False):
    """Shortlist from last completed KDD scan, with observation date and direct links."""
    esc = lambda value: html.escape(str(value), quote=True)
    rows = spot_observed_candidates(catalog, snapshot)
    home = "http://127.0.0.1:8765/" if preview else "/"
    date = snapshot.get("rilevazione_utc") if isinstance(snapshot, dict) else None
    now = now or dt.datetime.now(dt.timezone.utc)
    stale = True
    if isinstance(date, str):
        try:
            observed = dt.datetime.fromisoformat(date.replace("Z", "+00:00"))
            if observed.tzinfo is None:
                raise ValueError("UTC offset absent")
            age = (now - observed).total_seconds() / 60
            stale = age > 30 or age < -2
            status = ("RILEVAZIONE DA AGGIORNARE" if stale
                      else "Rilevazione recente")
            date_info = esc(date[:40]) + " · " + status
        except ValueError:
            date_info = "Orario della rilevazione non verificabile"
    else:
        date_info = "Rilevazione KDD non disponibile"
    if not rows:
        return ('<section class="priority"><h2>Segnalazioni già individuate da KDD</h2>'
                '<p>Nessun caso nell’ultima selezione KDD disponibile qui. '
                'Posizioni, segnalazioni e piani restano nel cruscotto originale; '
                'il catalogo sotto resta esplorabile.</p></section>')
    cards = []
    for c in rows:
        key = urllib.parse.quote(c["pair_key"], safe="")
        graph = "/grafico/spot?pair=" + key + "&amp;tf=4h"
        compare = "/analisi/spot?pair=" + key
        cards.append(
            '<article class="candidate"><h3>' + esc(spot_friendly_label(c["pair"])) + '</h3>'
            '<p><strong>' + esc(c["esito"]) + '</strong> · ' + esc(c["categoria"]) + '</p>'
            + ('<p><strong>Motivo della selezione:</strong> ' + esc(c["perche"]) + '</p>' if c["perche"] else "")
            + ('<p>' + esc(c["sintesi"]) + '</p>' if c["sintesi"] else "")
            + ('<p><strong>Elementi osservati:</strong> ' + esc("; ".join(c["evidenze"])) + '</p>' if c["evidenze"] else "")
            + ('<p><strong>Criticità:</strong> ' + esc("; ".join(c["criticita"])) + '</p>' if c["criticita"] else "")
            + '<p class="actions"><a href="' + graph + '">Grafico 4H</a>'
            '<a href="' + compare + '">Confronta 15m · 1H · 4H · 1D</a></p>'
            '</article>')
    heading = ("Segnalazioni precedenti: dati da aggiornare" if stale
               else "Da esaminare: selezione KDD")
    link = ('<p class="warning">Queste segnalazioni sono vecchie. '
            '<a href="' + html.escape(home, quote=True) + '">Apri KDD completo e aggiorna</a>. '
            'I grafici si aggiornano quando li apri, ma non aggiornano lo scanner.</p>'
            if stale else "")
    return ('<section class="priority"><h2>' + heading + '</h2>'
            '<p class="source">Ultimo scanner KDD · ' + date_info +
            '. Questi casi non sono ordini né segnali di acquisto; '
            'la negoziabilità del conto non è verificata.</p>'
            + link + "".join(cards) + '</section>')


def spot_selector(catalog, snapshot=None, *, now=None, preview=None):
    """Casi già selezionati da KDD, poi ricerca completa di qualunque coppia."""
    if snapshot is None:
        try:
            snapshot = desk.load("ultima_rilevazione.json", {})
        except (OSError, ValueError, TypeError):
            snapshot = {}
    if preview is None:
        preview = PORT != 8765
    priority = spot_priority_panel(catalog, snapshot, now=now, preview=preview)
    home = "http://127.0.0.1:8765/" if preview else "/"
    intro = ("Questa è una preview pubblica isolata, senza posizioni, piani o aggiornamento."
             if preview else "Questa sezione appartiene al KDD patrimoniale originale.")
    # Native identifiers only. For non-native USDC search, show the underlying
    # market as such, not a synthetic REST key or a verified Pro listing.
    import mercati_spot as multi
    native_usdc = {multi.ALIASES.get(p["base"],p["base"]) for p in catalog.values()
                   if p["quote"] == "USDC"}
    cross_quotes = {q for q in ("USD","EUR") if any(
        p["pair"] in ("USDC/"+q,q+"/USDC") for p in catalog.values())}
    def option_label(p):
        label=spot_friendly_label(p["pair"])
        base=multi.ALIASES.get(p["base"],p["base"])
        if (base not in native_usdc and base not in multi.EXCLUDE_BASE
                and p["quote"] in cross_quotes):
            label += " · "+base+"/USDC: sottostante possibile, non listing Pro"
        return label
    options = "".join(
        '<option value="'  + html.escape(p["pair_key"], quote=True) + '">' +
        html.escape(option_label(p)) + ' · ' + html.escape(p["pair_key"]) + '</option>'
        for p in sorted(catalog.values(), key=lambda p: (p["pair"], p["pair_key"]))
    )
    return ("""<!doctype html><html lang="it"><head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>KDD · Coppie Kraken Spot</title>
<style>:root{color-scheme:dark;font-family:system-ui;background:#0b1221;color:#eaf0fa}
body{max-width:760px;margin:auto;padding:16px}a{color:#8aceff}
.priority{background:#111c30;border:1px solid #34415d;border-radius:12px;padding:16px;margin:20px 0}
.priority h2{margin-top:0}.candidate{background:#192a43;border-radius:10px;padding:12px;margin:12px 0}
.candidate h3{margin:0}.candidate p{margin:8px 0}.actions{display:flex;flex-wrap:wrap;gap:12px}
.actions a{display:inline-block;padding:8px 10px;background:#244967;border-radius:8px}
.source{font-size:.92rem;color:#d2dae8}.warning{color:#ffdc92;font-weight:600}
.context{background:#203652;border-left:4px solid #8aceff;padding:12px 16px;border-radius:8px}
form{background:#18263c;padding:16px;border-radius:12px}
select,input,button{font:inherit;padding:10px;margin:10px 0;width:100%}
button{background:#80cbff;border:0;border-radius:9px;color:#06162b;font-weight:bold}
p{line-height:1.5}</style></head><body>
<p><a href="__HOME_URL__">← Torna al cruscotto KDD</a></p>
<h1>Mercati Kraken Spot</h1>
<p class="context"><b>__INTRO__</b>
Per aggiornare prezzi, posizioni e segnalazioni, usa
<a href="__HOME_URL__">il cruscotto KDD e il pulsante Aggiorna</a>.
Qui i grafici interrogano Kraken quando li apri; il catalogo non rinnova lo scanner.</p>
<p>BTC è chiamato XBT da Kraken: BTC/USDC e XBT/USDC sono la stessa coppia.
Catalogo pubblico AssetPairs nativo online; le sintetiche Pro non sono qui quotate.
La ricerca USDC può mostrare sottostanti possibili, non listing attestati.
La negoziabilità per il conto italiano
non è verificata. Nessuna coppia preselezionata e nessun ordine.</p>
__PRIORITY__
<h2>Esplora qualsiasi altra coppia Kraken Spot</h2>
<p>Scrivi un token o una valuta per cercare in tutto il catalogo, non soltanto tra le prime lettere.</p>
<form method="get" action="/analisi/spot">
<label for="filtro">Cerca coppia per token, valuta o codice Kraken</label>
<input type="search" id="filtro" aria-controls="pair" autocomplete="off"
placeholder="Es. BTC, ADA, USDT, GBP">
<p id="risultati" role="status" aria-live="polite"></p>
<label for="pair">Coppia Kraken (base/quote)</label>
<select name="pair" id="pair" required><option value="">— Seleziona una coppia —</option>
__OPTIONS__</select>
<input type="hidden" name="tf" value="4h">
<button type="submit">Confronta 15m · 1H · 4H · 1D</button>
<button type="submit" formaction="/grafico/spot">Apri grafico della coppia</button>
</form><p>Confronto: quattro richieste OHLC pubbliche; grafico: una.
Solo candele chiuse, niente valori inventati.</p>
<script>
(() => {
  const search = document.getElementById('filtro');
  const select = document.getElementById('pair');
  const counter = document.getElementById('risultati');
  const all = Array.from(select.options).slice(1).map(o => [o.value, o.textContent]);
  function rebuild() {
    const needle = search.value.trim().toLocaleUpperCase('it-IT');
    // Kraken chiama XBT il BTC e talvolta XDG il DOGE.
    const translated = needle.replaceAll('BTC','XBT').replaceAll('DOGE','XDG');
    const found = needle ? all.filter(([k,t]) => {
      const haystack = (k + ' ' + t).toLocaleUpperCase('it-IT');
      return haystack.includes(needle) || haystack.includes(translated);
    }) : [];
    // Empty until search: never flood the user with A-to-Z entries.
    // Cap options shown simultaneously on mobile, NOT the underlying catalog.
    const maxVisible = 90;
    const choices = found.slice(0,maxVisible).map(([k,t]) => new Option(t,k));
    const placeholder = new Option('— Seleziona una coppia —', '');
    select.replaceChildren(placeholder,...choices);
    select.value = '';
    counter.textContent = needle ?
      found.length + ' coppie trovate su ' + all.length +
        (found.length > maxVisible ? '. Visualizzate le prime 90; affina la ricerca.' : '.') :
      'Catalogo: ' + all.length + ' coppie. Scrivi un token per vedere i risultati.';
  }
  search.addEventListener('input',rebuild);
  rebuild();
})();
</script>
</body></html>""".replace("__OPTIONS__", options).replace("__PRIORITY__", priority)
            .replace("__HOME_URL__", html.escape(home, quote=True))
            .replace("__INTRO__", html.escape(intro, quote=True)))


def load_evidence_chart(snapshot, pair_key, timeframe, *, now=None, bundle=None):
    """Read the exact immutable original (including outside scanner candidates)."""
    from scripts import kdd_drive_exchange as exchange, kdd_bridge_g2 as bridge
    if not re.fullmatch(r"[a-f0-9]{64}",snapshot) or not SPOT_KEY_RE.fullmatch(pair_key) or timeframe not in grafico_4h.TIMEFRAMES:
        raise ValueError("Identita grafico evidenza")
    bundle=exchange._find_origins({snapshot})[snapshot] if bundle is None else bundle
    if bundle["packet_sha256"]!=snapshot:raise ValueError("Fotografia diversa")
    now=now or dt.datetime.now(dt.timezone.utc)
    bridge.read_context(bundle,now=now)
    packet=bundle["packet"];label=grafico_4h.TIMEFRAMES[timeframe][1]
    matches=[]
    for row in packet["patrimonio"]["posizioni"]:
        tech=row.get("analisi_4tf") or {}
        if tech.get("pair_key")==pair_key:
            f=tech.get("timeframe",{}).get(label,{})
            if f.get("serie_ohlcv_chiuse"):matches.append((tech["coppia"],f))
    for row in packet.get("opportunita_esterne_scanner",[]):
        tech=row.get("analisi_candidato_4tf") or {}
        if tech.get("pair_key")==pair_key:
            f=tech.get("timeframe",{}).get(label,{}).get("evidenza_4tf",{})
            if f.get("serie_ohlcv_chiuse"):matches.append((tech["coppia"],f))
    if not matches or any(m!=matches[0] for m in matches):raise ValueError("Serie originale assente o ambigua")
    pair,f=matches[0]
    data={"pair":pair,"pair_key":pair_key,"token":pair.split("/")[0],"timeframe":label,
          "interval_seconds":grafico_4h.TIMEFRAMES[timeframe][0]*60,
          "candles":f["serie_ohlcv_chiuse"],"observed_utc":f["rilevazione_utc"],
          "closed_at_utc":f["chiusura_utc"],"source":f["fonte"],"snapshot_id":snapshot,
          "figure_version":(f.get("figure_candlestick") or {}).get("schema","kdd11-candle-v002")}
    if "formazione_candlestick" in f:
        data["formazione_candlestick"]=f["formazione_candlestick"]
    grafico_4h.temporal_consistency(data,now=now)
    page=grafico_4h.page_from_data(data,now=now)
    link="/grafico/spot?pair="+urllib.parse.quote(pair_key,safe="")+"&tf="+timeframe
    return page.replace("</body>","<p><a href='"+html.escape(link,quote=True)+"'>Acquisisci grafico aggiornato (nuova osservazione)</a></p></body>")


def load_spot_chart(pair_key, timeframe, *, public_kraken=None, now=None):
    if timeframe not in grafico_4h.TIMEFRAMES:
        raise ValueError("Timeframe non valido")
    fetch = public_kraken or desk.kraken
    meta = spot_lookup(pair_key, spot_catalog(fetch))
    raw = fetch("OHLC", pair=pair_key, interval=grafico_4h.TIMEFRAMES[timeframe][0])
    # Pair/timeframe input was already validated. From here, ValueError is
    # malformed/insufficient upstream OHLC, not a client-side 400.
    try:
        series = grafico_4h.data_from_kraken_ohlc(
            checked_spot_ohlc(raw, meta), timeframe, now=now,
            pair=meta["pair"], token=meta["base"], pair_key=pair_key)
        if meta["base"] in ("XBT", "XDG"):
            shown = {"XBT": "BTC", "XDG": "DOGE"}[meta["base"]]
            series["display_pair"] = shown + "/" + meta["quote"]
            series["display_token"] = shown
            series["source"] += " · Kraken usa " + meta["base"] + " per " + shown
        series["modalita"]="AGGIORNATO"
        home = "http://127.0.0.1:8765/" if PORT != 8765 else "/"
        return grafico_4h.page_from_data(series, now=now, home_url=home)
    except (ValueError, TypeError, KeyError, IndexError) as exc:
        raise KrakenMarketDataUnavailable("OHLC o grafico pubblico non verificabile") from exc


def load_spot_comparison(pair_key, *, public_kraken=None, now=None):
    fetch = public_kraken or desk.kraken
    meta = spot_lookup(pair_key, spot_catalog(fetch))
    now = now or dt.datetime.now(dt.timezone.utc)
    frames = {}
    for label, frame in (("15m", "15m"), ("1H", "1h"), ("4H", "4h"), ("1D", "1d")):
        try:
            raw = fetch("OHLC", pair=pair_key, interval=grafico_4h.TIMEFRAMES[frame][0])
            frames[label] = grafico_4h.data_from_kraken_ohlc(
                checked_spot_ohlc(raw, meta), frame, now=now,
                pair=meta["pair"], token=meta["base"],
                pair_key=pair_key)
        except (OSError, RuntimeError, ValueError, KeyError, IndexError, TypeError) as exc:
            frames[label] = {"errore": type(exc).__name__}
    return grafico_4h.compare_timeframes(frames, now=now, pair=meta["pair"])


def host_valido(host):
    return host == f"{HOST}:{PORT}"


class Handler(BaseHTTPRequestHandler):
    def check_host(self):
        if not host_valido(self.headers.get("Host", "")):
            self.send_error(403, "Destinazione locale non valida")
            return False
        return True

    def send_body(self, status, body, content_type):
        raw = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(raw)

    def send_html(self, status, body):
        self.send_body(status, body, "text/html; charset=utf-8")

    def send_bytes(self, status, raw, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if not self.check_host():
            return
        url = urllib.parse.urlsplit(self.path)
        if url.path == "/gpt/riesame":
            query=urllib.parse.parse_qs(url.query,keep_blank_values=True)
            version=query.get("versione",[])
            if set(query)!={"versione"} or len(version)!=1 or not re.fullmatch(r"[0-9a-f]{64}",version[0]):
                self.send_html(400,"<h1>Versione non valida</h1>")
                return
            try:
                from scripts import kdd_drive_exchange as exchange
                self.send_html(200,exchange.review_html(version[0]))
            except Exception:
                self.send_html(503,"<h1>Riesame non verificabile</h1><p><a href='/gpt'>Torna all'archivio</a></p>")
            return
        if url.path == "/gpt":
            query=urllib.parse.parse_qs(url.query,keep_blank_values=True)
            selected=query.get("origine",[None])[0]
            if query not in ({},{"storico":["1"]}) and not (
                    query=={"origine":[selected]} and selected and re.fullmatch("[0-9a-f]{64}",selected)):
                self.send_html(400,"<h1>Parametri proposta non validi</h1>")
                return
            try:
                from scripts import kdd_drive_exchange as exchange
                self.send_html(200, exchange.render_page(TOKEN,include_history="storico" in query,selected=selected))
            except Exception:
                self.send_html(503, "<h1>Ponte Drive non disponibile</h1>"
                                   "<p>Il KDD Spot resta accessibile.</p>")
            return
        if url.path == "/gpt/grafici":
            query=urllib.parse.parse_qs(url.query,keep_blank_values=True)
            if query.get("storico")==["1"]:
                try:
                    from scripts import kdd_drive_exchange as exchange
                    self.send_html(200,exchange.analytic_archive_page(query))
                except ValueError:self.send_html(400,"<h1>Parametri storico non validi</h1><p><a href='/gpt/grafici?storico=1'>Riprova</a></p>")
                except Exception:self.send_html(503,"<h1>Archivio analitico non verificabile</h1><p><a href='/gpt/grafici'>Archivio</a></p>")
                return
            if query and (set(query)!={"snapshot"} or len(query["snapshot"])!=1 or
                          not re.fullmatch(r"[a-f0-9]{64}",query["snapshot"][0])):
                self.send_html(400,"<h1>Identita fotografia non valida</h1>")
                return
            try:
                from scripts import kdd_drive_exchange as exchange
                self.send_html(200,exchange.evidence_archive_page(query["snapshot"][0] if query else None))
            except Exception:
                self.send_html(503,"<h1>Archivio originali non verificabile</h1><p><a href='/gpt'>Torna al dossier</a></p>")
            return
        if url.path=="/grafico/evidenza":
            query=urllib.parse.parse_qs(url.query,keep_blank_values=True)
            if set(query)!={"snapshot","pair","tf"} or any(len(v)!=1 for v in query.values()):
                self.send_html(400,"<h1>Identita grafico evidenza non valida</h1>")
                return
            try:self.send_html(200,load_evidence_chart(query["snapshot"][0],query["pair"][0],query["tf"][0]))
            except Exception:self.send_html(503,"<h1>Serie originale non verificabile</h1><p><a href='/gpt'>Archivio GPT</a></p>")
            return
        if url.path in ("/mercati/spot", "/grafico/spot", "/analisi/spot"):
            query = urllib.parse.parse_qs(url.query, keep_blank_values=True)
            try:
                pair_key = spot_request_pair(url.path, url.query)
                if pair_key is None:
                    self.send_html(200, spot_selector(spot_catalog()))
                    return
                if url.path == "/grafico/spot":
                    tf = query.get("tf", ["4h"])
                    if len(tf) != 1 or tf[0] not in grafico_4h.TIMEFRAMES:
                        self.send_html(400, "<h1>Timeframe non valido</h1>")
                        return
                    page = load_spot_chart(pair_key, tf[0])
                else:
                    summary = load_spot_comparison(pair_key)
                    home = "http://127.0.0.1:8765/" if PORT != 8765 else "/"
                    page = render_sui_comparison(summary, pair_key=pair_key,
                                                 home_url=home)
                self.send_html(200, page)
            except ValueError:
                self.send_html(400, "<h1>Coppia Kraken non valida o non online</h1>")
            except (OSError, RuntimeError, KeyError, TypeError, IndexError):
                self.send_html(503, "<h1>Kraken pubblico non disponibile</h1>")
            return
        if url.path == "/dossier/archivio":
            try:
                from scripts import kdd27_runtime as k27
                from scripts import kdd27_freeze as frozen
                requested=urllib.parse.parse_qs(url.query).get("request_id",[])
                if len(requested)!=1 or not re.fullmatch(
                    r"[A-Za-z0-9._-]{1,80}",requested[0]):
                    self.send_error(400,"Identificativo dossier non valido")
                    return
                store=k27.Store()
                rows=store.dossier_status(requested[0])
                artifact=(k27.local_economic_context(store,requested[0]) if rows and rows[0].get("request_kind")=="ECONOMIC"
                          else frozen.artifact_for_request(store,requested[0]))
                if artifact is None:
                    self.send_error(404,"Dossier non disponibile")
                    return
                self.send_body(200,json.dumps(artifact,ensure_ascii=False,
                               allow_nan=False),
                               "application/json; charset=utf-8")
            except Exception:
                self.send_body(503,'{"stato":"ARCHIVIO_NON_VERIFICABILE"}',
                               "application/json; charset=utf-8")
            return
        if url.path in ("/monitor/autonomia","/monitor/storico"):
            try:
                from scripts import kdd27_runtime as k27
                from scripts import kdd27_service as service
                if url.path=="/monitor/autonomia":
                    self.send_html(200,service.render_status(k27.Store()))
                else:
                    from urllib.parse import parse_qs
                    q=parse_qs(url.query)
                    data=service.history(k27.Store(),q["family"][0],q.get("before",[None])[0]) if "family" in q else service.status(k27.Store())
                    self.send_body(200,json.dumps(data,ensure_ascii=False),
                                   "application/json; charset=utf-8")
            except Exception:
                self.send_body(503,'{"stato":"NON_DISPONIBILE"}',"application/json; charset=utf-8")
            return
        if url.path == "/monitor/fonti":
            try:
                from scripts import kdd27_runtime as k27
                self.send_body(200, json.dumps(k27.Store().family_coverage(),
                    ensure_ascii=False), 'application/json; charset=utf-8')
            except Exception:
                self.send_body(503,'{"stato":"NON_DISPONIBILE"}',
                               'application/json; charset=utf-8')
            return
        if url.path == "/dossier/stato":
            try:
                from scripts import kdd27_runtime as k27
                kick_dossier_queue()
                self.send_body(200, json.dumps(k27.Store().dossier_status(),
                    ensure_ascii=False), 'application/json; charset=utf-8')
            except Exception:
                self.send_body(503, '{"stato":"NON_DISPONIBILE"}',
                               'application/json; charset=utf-8')
            return
        if url.path == "/stato":
            self.send_body(200, json.dumps(job_snapshot(), ensure_ascii=False),
                           "application/json; charset=utf-8")
            return
        if url.path == "/analisi/sui-mtf":
            report = load_sui_comparison()
            self.send_html(200, render_sui_comparison(report))
            return
        if url.path == "/grafico/sui-4h":
            query = urllib.parse.parse_qs(url.query)
            frames = query.get("tf", ["4h"])
            if len(frames) != 1 or frames[0] not in grafico_4h.TIMEFRAMES:
                self.send_html(400, "<h1>Timeframe non valido</h1>"
                    "<p><a href='/grafico/sui-4h?tf=4h'>Torna al 4H</a></p>")
                return
            try:
                graph = load_sui_chart(frames[0])
            except (ValueError, KeyError, OSError, RuntimeError, TypeError):
                self.send_html(503, "<h1>Serie di candele chiuse non disponibile</h1>"
                    "<p>Dati Kraken assenti, incompleti o temporaneamente irraggiungibili. "
                    "Nessun prezzo o volume è stato inventato.</p>"
                    "<p><a href='/grafico/sui-4h?tf=4h'>Torna al 4H</a></p>")
                return
            self.send_html(200, graph)
            return
        assets = {
            "/asset/lightweight-charts.js": (
                "lightweight-charts-5.2.1.js", "application/javascript; charset=utf-8"),
            "/asset/lightweight-license": (
                "LIGHTWEIGHT_CHARTS_LICENSE.txt", "text/plain; charset=utf-8"),
            "/asset/lightweight-notice": (
                "LIGHTWEIGHT_CHARTS_NOTICE.txt", "text/plain; charset=utf-8"),
        }
        if url.path in assets:
            filename, kind = assets[url.path]
            f = desk.DIR / "vendor" / filename
            if not f.is_file():
                self.send_error(503, "Asset grafico assente")
                return
            self.send_bytes(200, f.read_bytes(), kind)
            return
        if url.path != "/":
            self.send_error(404)
            return
        p = desk.DIR / "cruscotto.html"
        if not p.is_file():
            self.send_html(503, "<h1>Cruscotto assente</h1><p>Avvia un aggiornamento da Termux.</p>")
            return
        result = urllib.parse.parse_qs(url.query).get("esito", [""])[0]
        self.send_html(200, with_controls(p.read_text(encoding="utf-8"), result))

    def do_POST(self):
        if not self.check_host():
            return
        path = urllib.parse.urlsplit(self.path).path
        if path in ("/gpt/prepara", "/gpt/prepara-chat", "/gpt/ricevi", "/gpt/evidenze"):
            if not hmac.compare_digest(self.headers.get("X-KDD-Token", ""), TOKEN):
                self.send_error(403, "Verifica richiesta non riuscita")
                return
            try:
                n = int(self.headers.get("Content-Length", "-1"))
                if not 0 <= n <= 8_000_000:
                    raise ValueError("Dimensione non valida")
                raw = self.rfile.read(n)
                if len(raw) != n:
                    raise ValueError("Lettura incompleta")
                from scripts import kdd_drive_exchange as exchange
                reply = exchange.handle(path.rsplit("/", 1)[-1], raw)
                if path=="/gpt/evidenze":kick_dossier_queue()
                self.send_body(200, reply, "text/plain; charset=utf-8")
            except (ValueError, OSError) as exc:
                self.send_body(422, str(exc)[:180], "text/plain; charset=utf-8")
            return
        if path not in ("/aggiorna","/richiedi-asset","/dossier/richiedi"):
            self.send_error(404)
            return
        # Chrome Traduttore può inviare Origin:null: restano obbligatori Host e token.
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = 0
        if not 0 < n <= 1024:
            self.send_error(400, "Dimensione richiesta non valida")
            return
        params = urllib.parse.parse_qs(self.rfile.read(n).decode("utf-8", errors="replace"))
        received = params.get("token", [""])[0]
        if not hmac.compare_digest(received, TOKEN):
            self.send_error(403, "Verifica richiesta non riuscita")
            return
        if path=="/dossier/richiedi":
            try:
                from scripts import kdd27_runtime as k27
                supplied = params.get('request_id', [])
                if len(supplied) != 1 or not re.fullmatch(r'[a-f0-9]{32}',supplied[0]):
                    raise ValueError('Identificativo richiesta mancante')
                k27.Store().enqueue_dossier(supplied[0])
                kick_dossier_queue()
                status='dossier-richiesto'
            except ValueError:
                self.send_error(422, 'Richiesta dossier non valida')
                return
            except (OSError, RuntimeError):
                self.send_error(503, 'Archivio dossier non disponibile')
                return
        elif path=="/richiedi-asset":
            candidates=params.get("asset",[])
            if len(candidates)!=1 or not re.fullmatch(r"[A-Za-z0-9]{2,20}",candidates[0]):
                self.send_error(400,"Simbolo asset non valido")
                return
            if not REQUEST_LOCK.acquire(blocking=False):
                self.send_response(303)
                self.send_header("Location","/?esito=asset-occupato")
                self.end_headers()
                return
            try:
                desk.request_public_asset(SimpleNamespace(token=candidates[0],
                                                         canale="WEB_LOCALE"))
            except (ValueError,OSError,TypeError):
                self.send_error(422,"Impossibile registrare la richiesta")
                return
            finally:
                REQUEST_LOCK.release()
            status="asset-registrato"
        else:
            try:
                started = start_refresh()
            except Exception:
                self.send_error(503, "Impossibile avviare aggiornamento")
                return
            status="avviato" if started else "occupato"
        self.send_response(303)
        self.send_header("Location", "/?esito=" + status)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def log_message(self, fmt, *args):
        # Nessun contenuto POST o token in log.
        pass



def proposal_receiver(stop, *, interval=10):
    """Observe only the existing FolderSync inbox; no market or private API."""
    from scripts import kdd_drive_exchange as exchange
    previous=None
    while not stop.is_set():
        try:
            source=exchange.EXCHANGE_ROOT/exchange.INCOMING_NAME
            info=source.lstat()
            signature=(info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns)
            if signature!=previous:
                exchange.receive_synced()
                previous=signature
        except (OSError,ValueError):
            # Leave current intact. Retry a partial transfer or a transient error.
            pass
        stop.wait(interval)


def main():
    with ThreadingHTTPServer((HOST, PORT), Handler) as server:
        # Pending explicit dossier requests survive an interrupted web process.
        kick_dossier_queue()
        print(f"Kraken Decision Desk pronto: http://{HOST}:{PORT}/", flush=True)
        print("Termux CTRL+C per fermare il servizio. Nessuna API privata.", flush=True)
        stop=threading.Event()
        receiver=threading.Thread(target=proposal_receiver,args=(stop,),daemon=True,name="kdd-proposal-inbox")
        receiver.start()
        try:server.serve_forever(poll_interval=0.3)
        finally:stop.set()


if __name__ == "__main__":
    main()

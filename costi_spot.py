"""Stima spot round-trip: book Kraken pubblico, nessun ordine / saldo account.

Il prezzo del token e il cambio sono tenuti fermi e si simulano due esecuzioni
taker contro gli stessi primi livelli del book. Fee standard LIVELLO 1
modificabili, non personalizzate. Non è un preventivo eseguibile.
"""
import math

FIAT = {"EUR", "USD", "USDC"}


def positive(v):
    try:
        n = float(v)
        return n if math.isfinite(n) and n > 0 else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


def execute_book(book, side, input_amount, fee_rate):
    """Restituisce (output al netto fee, commissione nominale nell'asset ricevuto)."""
    if not (0 <= fee_rate < 1) or input_amount <= 0:
        raise ValueError("Importo o commissione non validi")
    entries = book.get("asks" if side == "buy" else "bids", [])
    remaining = input_amount
    gross_out = 0.0
    for row in entries:
        price, available_base = positive(row[0]), positive(row[1])
        if price <= 0 or available_base <= 0:
            continue
        # compra: input = valuta quote; vendi: input = quantità base
        capacity = price * available_base if side == "buy" else available_base
        used = min(capacity, remaining)
        gross_out += used / price if side == "buy" else used * price
        remaining -= used
        if remaining <= 1e-8 * input_amount:
            break
    if remaining > 1e-8 * input_amount:
        raise ValueError("Profondità book insufficiente per la dimensione ipotizzata")
    fee_out = gross_out * fee_rate
    return gross_out - fee_out, fee_out


def execute_passive_conditional(book, side, input_amount, maker_fee):
    """Maker teorico al miglior bid/ask osservato, solo SE tutto l'ordine viene eseguito.

    Il volume sul book è liquidità opposta, non domanda per l'ordine passivo:
    NON è una promessa di esecuzione e NON va comparato a taker come costo garantito.
    """
    if input_amount <= 0 or not (0 <= maker_fee < 1):
        raise ValueError("Importo o fee maker non validi")
    price = positive(book["bids"][0][0] if side == "buy" else book["asks"][0][0])
    if not price:
        raise ValueError("Prezzo maker non disponibile")
    gross_out = input_amount / price if side == "buy" else input_amount * price
    fee = gross_out * maker_fee
    return gross_out - fee, fee


def execute_crypto(book, side, amount, mode, taker_fee, maker_fee):
    if mode == "taker":
        return execute_book(book, side, amount, taker_fee)
    if mode == "maker":
        return execute_passive_conditional(book, side, amount, maker_fee)
    raise ValueError("Modalità ordine non riconosciuta")


def fx_edges(fx_books):
    """fx_books: {'EUR/USD': depth,...}; archi applicano bid/ask REALI."""
    edges = {}
    for pair, book in fx_books.items():
        base, quote = pair.split("/")
        if base not in FIAT or quote not in FIAT:
            continue
        if not book.get("bids") or not book.get("asks"):
            continue
        edges[(base, quote)] = (pair, book, "sell")
        edges[(quote, base)] = (pair, book, "buy")
    return edges


def fx_convert(amount, src, dest, fx_books, fx_fee):
    if src == dest:
        return amount, [], []
    edges = fx_edges(fx_books)
    # un salto diretto, altrimenti due; nessuna conversione presunta senza orderbook
    paths = [[src, dest]]
    for via in sorted(FIAT - {src, dest}):
        paths.append([src, via, dest])
    best = None
    for path in paths:
        value = amount
        steps = []
        fees = []
        try:
            for a, b in zip(path, path[1:]):
                pair, book, side = edges[(a, b)]
                value, fee = execute_book(book, side, value, fx_fee)
                fees.append((b, fee))
                steps.append(pair + " (" + a + "→" + b + ")")
        except (KeyError, ValueError):
            continue
        if best is None or value > best[0]:
            best = (value, steps, fees)
    if best is None:
        raise ValueError(f"Nessun percorso book {src}→{dest} disponibile")
    return best


def simulate(token_pair, book, starting_currency, amount_eur, eur_per_quote,
             fx_books, crypto_fee=0.008, fx_fee=0.002,
             buy_mode="taker", sell_mode="taker", maker_fee=0.004):
    """Round-trip costo piatto: wallet→token→wallet, spread+slippage+fee.
    Il valore iniziale viene espresso in EUR, anche se il saldo è in USDC.
    """
    token, quote = token_pair.split("/")
    if quote not in FIAT or starting_currency not in {"EUR", "USDC"}:
        raise ValueError("Valuta wallet o quote non prevista")
    if amount_eur <= 0 or not math.isfinite(amount_eur):
        raise ValueError("Importo EUR non valido")
    wallet_rate = eur_per_quote.get(starting_currency)
    quote_rate = eur_per_quote.get(quote)
    if not wallet_rate or not quote_rate:
        raise ValueError("Cambio EUR non rilevato per wallet o quote")
    source_balance = amount_eur / wallet_rate
    buy_budget, ingress_steps, ingress_fees = fx_convert(
        source_balance, starting_currency, quote, fx_books, fx_fee)
    qty_net, crypto_buy_fee = execute_crypto(book, "buy", buy_budget,
                                             buy_mode, crypto_fee, maker_fee)
    proceeds, crypto_sell_fee = execute_crypto(book, "sell", qty_net,
                                               sell_mode, crypto_fee, maker_fee)
    final_wallet, egress_steps, egress_fees = fx_convert(
        proceeds, quote, starting_currency, fx_books, fx_fee)
    final_eur = final_wallet * wallet_rate
    gross_cost = amount_eur - final_eur
    fees_in_eur = ((crypto_buy_fee * quote_rate * price_mid(book))
                   + crypto_sell_fee * quote_rate)
    fees_in_eur += sum(fee * eur_per_quote[cur] for cur, fee in
                       ingress_fees + egress_fees)
    # Il costo è una differenza contro un prezzo che non si muove, non un profitto.
    return {
        "coppia": token_pair, "valuta_partenza": starting_currency,
        "importo_eur": amount_eur, "ritorno_eur": final_eur,
        "costo_roundtrip_eur": gross_cost,
        "costo_roundtrip_pct": gross_cost / amount_eur * 100,
        "fee_stimate_eur": fees_in_eur,
        "spread_slippage_stimati_eur": gross_cost - fees_in_eur,
        "n_conversioni": len(ingress_steps) + len(egress_steps),
        "percorso": ingress_steps + [token_pair + " (compra/vendi)"] + egress_steps,
        "commissione_crypto_pct": crypto_fee * 100,
        "commissione_fx_pct": fx_fee * 100,
        "fee_maker_pct": maker_fee * 100,
        "modalita_ingresso": buy_mode, "modalita_uscita": sell_mode,
        "esecuzione_condizionale": buy_mode == "maker" or sell_mode == "maker",
        "ipotesi": ("Prezzo/quantità maker teorici; esecuzione totale NON garantita"
                    if buy_mode == "maker" or sell_mode == "maker"
                    else "Taker livello 1, book fotografato"),
    }


def _validated_cross_book(book):
    """Both legs must be valid, ordered, non-crossed samples."""
    if not isinstance(book, dict):
        raise ValueError("Book sottostante assente")
    for side in ("bids", "asks"):
        levels = book.get(side)
        if not isinstance(levels, list) or not 1 <= len(levels) <= 500:
            raise ValueError("Profondita sottostante assente o fuori limite")
        prev = None
        for level in levels:
            if (not isinstance(level, (list, tuple)) or len(level) < 2
                    or isinstance(level[0], bool) or isinstance(level[1], bool)):
                raise ValueError("Livello book non valido")
            price, quantity = positive(level[0]), positive(level[1])
            if not price or not quantity or (prev is not None and
                    (price >= prev if side == "bids" else price <= prev)):
                raise ValueError("Livello book duplicato o fuori ordine")
            prev = price
    price_mid(book)
    return book


def simulate_synthetic_usdc(route, depths_by_pair, fx_books, rates, amount_eur,
                            *, crypto_fee=0.008):
    """Conditional model of a synthetic Pro trade, NOT two separate trades.

    Books are native samples. The assumed route may differ from Kraken's
    real routing. Apply one taker fee per completed synthetic direction;
    received-asset fee convention is a simulation, not account evidence.
    Both legs must fully cover the size. No maker scenario or claimed fill.
    """
    if route.get("tipo") != "PERCORSO_INCROCIATO_NON_ATTESTATO_PRO":
        raise ValueError("Percorso sintetico ipotetico non identificato")
    legs = route.get("mercati_sottostanti")
    if not isinstance(legs, list) or len(legs) != 2 or any(
            not isinstance(p, str) or p.count("/") != 1 for p in legs):
        raise ValueError("Percorso sottostante non valido")
    token, quote = legs[0].split("/")
    if (quote not in ("USD", "EUR") or route.get("coppia_operativa") != token+"/USDC"
            or legs[1] not in ("USDC/"+quote, quote+"/USDC")):
        raise ValueError("Valute del percorso incoerenti")
    wallet_rate = positive((rates.get("USDC") or {}).get("eur"))
    if not wallet_rate or not positive(amount_eur) or not 0 <= crypto_fee < 1:
        raise ValueError("Importo, cambio EUR o commissione non validi")
    book = _validated_cross_book(depths_by_pair.get(legs[0]))
    fx = _validated_cross_book(fx_books.get(legs[1]))
    usdc_is_base = legs[1].startswith("USDC/")
    source_balance = amount_eur / wallet_rate
    common, _ = execute_book(fx, "sell" if usdc_is_base else "buy", source_balance, 0)
    qty_net, entry_fee = execute_book(book, "buy", common, crypto_fee)
    proceeds, _ = execute_book(book, "sell", qty_net, 0)
    final_usdc, exit_fee = execute_book(fx, "buy" if usdc_is_base else "sell",
                                       proceeds, crypto_fee)
    final_eur = final_usdc * wallet_rate
    cost_eur = amount_eur - final_eur
    cross_mid = price_mid(book) / (price_mid(fx) if usdc_is_base else 1/price_mid(fx))
    fee_eur = (entry_fee * cross_mid + exit_fee) * wallet_rate
    return {"tipo": "SIMULAZIONE_SINTETICA_NON_ATTESTATA_PRO",
            "coppia": route["coppia_operativa"], "valuta_partenza": "USDC",
            "importo_eur": amount_eur, "ritorno_eur": final_eur,
            "costo_roundtrip_eur": cost_eur, "costo_roundtrip_pct": 100*cost_eur/amount_eur,
            "fee_stimate_eur": fee_eur, "spread_slippage_stimati_eur": cost_eur-fee_eur,
            "commissione_crypto_pct": 100*crypto_fee,
            "n_conversioni": 0, "n_gambe_interne": 4,
            "modalita_ingresso": "taker", "modalita_uscita": "taker",
            "esecuzione_condizionale": True, "percorso": list(legs),
            "ipotesi": "Due book campionati, una fee taker ipotetica per direzione; "
                       "routing, MPP, accesso e fill Pro non attestati"}



def stima_liquidabilita_usdc(route, books, disponibile, *, fee_ipotesi="0.008"):
    """Capacity of ONE holding in USDC, not an order or an additive wallet total.

    For an indirect route, consume the two native ladders with a single
    assumed taker fee on the final USDC. The FX ladder limits the base
    quantity actually supportable, not just the final proceeds.
    """
    from decimal import Decimal, localcontext, ROUND_DOWN
    from fractions import Fraction
    def frac(v):
        if isinstance(v,bool) or not isinstance(v,(str,int,float,Decimal)):
            raise ValueError("Numero book non valido")
        d=Decimal(str(v))
        if not d.is_finite():
            raise ValueError("Numero book non finito")
        return Fraction(d)
    def shown(v):
        with localcontext() as ctx:
            ctx.prec=50
            ctx.rounding=ROUND_DOWN
            return format(Decimal(v.numerator)/Decimal(v.denominator),"f")
    held,fee=frac(disponibile),frac(fee_ipotesi)
    if held<0 or not 0<=fee<1:
        raise ValueError("Disponibilita o fee non valide")
    legs=route.get("mercati_sottostanti")
    kind=route.get("tipo")
    if (not isinstance(legs,list) or not all(isinstance(p,str) and p.count("/")==1 for p in legs)
            or not isinstance(books,list) or len(books)!=len(legs)):
        raise ValueError("Percorso book non valido")
    if kind=="NATIVA":
        if len(legs)!=1 or legs[0]!=route.get("coppia_operativa") or not legs[0].endswith("/USDC"):
            raise ValueError("Identita book nativo")
        fx=[]
    elif kind=="PERCORSO_INCROCIATO_NON_ATTESTATO_PRO":
        if len(legs)!=2:
            raise ValueError("Numero gambe")
        base,quote=legs[0].split("/")
        if (quote not in ("USD","EUR") or route.get("coppia_operativa")!=base+"/USDC"
                or legs[1] not in ("USDC/"+quote,quote+"/USDC")):
            raise ValueError("Identita gambe")
        # Input common currency capacity, output USDC per input unit.
        fx_book=_validated_cross_book(books[1])
        if legs[1].startswith("USDC/"):
            fx=[(frac(r[0])*frac(r[1]),1/frac(r[0])) for r in fx_book["asks"]]
        else:
            fx=[(frac(r[1]),frac(r[0])) for r in fx_book["bids"]]
    else:
        raise ValueError("Percorso non attestabile")
    token_book=_validated_cross_book(books[0])
    remaining=held
    gross=Fraction(0)
    fx_index=0
    fx_left=fx[0][0] if fx else Fraction(0)
    for level in token_book["bids"]:
        price,qty=frac(level[0]),frac(level[1])
        take=min(remaining,qty)
        if kind=="NATIVA":
            gross+=take*price
            remaining-=take
        else:
            while take>0 and fx_index<len(fx):
                use=min(take,fx_left/price)
                common=use*price
                gross+=common*fx[fx_index][1]
                remaining-=use
                take-=use
                fx_left-=common
                if not fx_left:
                    fx_index+=1
                    if fx_index<len(fx):
                        fx_left=fx[fx_index][0]
        if not remaining or (fx and fx_index==len(fx)):
            break
    return {"stato":"CAPACITA_TOTALE_BOOK_OSSERVATA" if not remaining else "CAPACITA_PARZIALE_BOOK_OSSERVATA",
            "quantita_base_teorica":shown(held-remaining),
            "quantita_senza_profondita":shown(remaining),
            "lordo_usdc":shown(gross),"netto_fee_ipotetica_usdc":shown(gross*(1-fee)),
            "fee_ipotetica_usdc":shown(gross*fee),
            "fee_taker_ipotizzata_pct":shown(fee*100),
            "nessun_fill_attestato":True,
            "usdc_effettivamente_disponibili_da_vendita":None,
            "limite":"Capienza alternativa per singolo asset, NON sommabile; fee, routing, minimi e fill non attestati."}


def price_mid(book):
    bid = positive(book["bids"][0][0])
    ask = positive(book["asks"][0][0])
    if not bid or not ask or bid > ask:
        raise ValueError("Book non coerente")
    return (bid + ask) / 2


def bind_book_times(row, book_times):
    """Attach actual clocks of every book used, not the composition time."""
    if book_times is None:
        return row
    legs=list(dict.fromkeys(step.split(" (",1)[0] for step in row["percorso"]))
    try:
        times=[book_times[leg] for leg in legs]
        if not all(isinstance(t,str) and t for t in times):
            raise ValueError("Orari book mancanti")
    except (KeyError,ValueError,TypeError):
        return {k:row[k] for k in ("coppia","valuta_partenza")} | {"errore":"Orari book non verificabili"}
    row.update(mercati_sottostanti=legs,orari_book_utc=times,osservato_utc=min(times))
    return row


def compare_for_token(alternatives, depths_by_pair, fx_books, rates, amount_eur=100,
                      crypto_fee=0.008, fx_fee=0.002, *, book_times=None):
    """Scenari per wallet EUR e USDC: nessuna classifica tra quote senza book."""
    results = []
    rates_eur = {key: value["eur"] for key, value in rates.items()}
    for origin in ("EUR", "USDC"):
        for alt in alternatives:
            pair = alt["pair"]
            book = depths_by_pair.get(pair)
            if not book:
                results.append({"coppia":pair,"valuta_partenza":origin,
                                "errore":"Book del mercato non acquisito"})
                continue
            try:
                result = simulate(pair,book,origin,amount_eur,rates_eur,fx_books,
                                  crypto_fee,fx_fee)
                results.append(bind_book_times(result,book_times))
            except ValueError as ex:
                results.append({"coppia":pair,"valuta_partenza":origin,
                                "errore":str(ex)})
    return results


def compare_modes(token_pair, book, starting_currency, amount_eur, eur_per_quote,
                  fx_books, crypto_fee=0.008, maker_fee=0.004, fx_fee=0.002, *, book_times=None):
    """Confronto T/T, M/M, M/T, T/M sullo stesso itinerario valutario.

    Solo T/T è un'ipotesi di esecuzione immediata soggetta a mutamento del book.
    M/M e misti sono scenari CONDIZIONALI di pieno fill al miglior bid/ask di oggi.
    """
    plans = [
        ("taker/taker", "taker", "taker"),
        ("maker/maker", "maker", "maker"),
        ("maker/taker", "maker", "taker"),
        ("taker/maker", "taker", "maker"),
    ]
    outputs = []
    for name, inbound, outbound in plans:
        try:
            row = simulate(
                token_pair, book, starting_currency, amount_eur, eur_per_quote,
                fx_books, crypto_fee=crypto_fee, fx_fee=fx_fee,
                buy_mode=inbound, sell_mode=outbound, maker_fee=maker_fee)
            row=bind_book_times(row,book_times)
            row["scenario"] = name
            outputs.append(row)
        except ValueError as exc:
            outputs.append({"coppia": token_pair, "valuta_partenza": starting_currency,
                            "scenario": name, "errore": str(exc),
                            "esecuzione_condizionale": inbound=="maker" or outbound=="maker"})
    return outputs


def stima_vendita_book_150(bids, disponibile_base, *, target_eur="150", fee_ipotesi="0.008"):
    """KDD-05/12: quantita minima teorica da vendere sui bid Kraken fotografati.

    Solo stima di liquidita, usando una fee ASSUNTA e non il livello reale del conto.
    Il book può cambiare prima del fill; non legge né crea ordini.
    """
    from decimal import Decimal, InvalidOperation, localcontext
    from fractions import Fraction
    def dec(value):
        if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
            raise ValueError("Book: valore non numerico")
        try:
            v = Decimal(str(value))
        except InvalidOperation as exc:
            raise ValueError("Book: valore non numerico") from exc
        if not v.is_finite():
            raise ValueError("Book: numero non finito")
        return v
    def as_fraction(value):
        # Decimal context rounding at target/(1-fee) can produce 149.9999…
        # even when the mathematically required net is exactly 150.
        return Fraction(dec(value))
    def shown(value):
        with localcontext() as context:
            context.prec = 50
            return format(Decimal(value.numerator) / Decimal(value.denominator), "f")

    available = as_fraction(disponibile_base)
    target = as_fraction(target_eur)
    fee = as_fraction(fee_ipotesi)
    if available < 0 or target <= 0 or fee < 0 or fee >= 1:
        raise ValueError("Book: quantita, obiettivo o fee non validi")
    if not isinstance(bids, list) or not 1 <= len(bids) <= 500:
        raise ValueError("Book: profondita assente o fuori limite")
    remaining = available
    qty = Fraction(0)
    gross = Fraction(0)
    last_price = None
    levels_used = 0
    for row in bids:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            raise ValueError("Book: livello non valido")
        price, size = as_fraction(row[0]), as_fraction(row[1])
        if price <= 0 or size <= 0 or (last_price is not None and price >= last_price):
            raise ValueError("Book: bid non valido, duplicato o fuori ordine")
        last_price = price
        if remaining <= 0 or gross * (1 - fee) >= target:
            continue
        missing_gross = target / (1 - fee) - gross
        take = min(remaining, size, missing_gross / price)
        if take > 0:
            qty += take
            gross += take * price
            remaining -= take
            levels_used += 1
    net = gross * (1 - fee)
    reaches = net >= target
    if reaches:
        state = "150_NETTI_SOLO_CON_FEE_IPOTETICA_E_BOOK_FOTOGRAFATO"
    elif remaining <= 0:
        state = "SALDO_DISPONIBILE_INSUFFICIENTE"
    else:
        state = "PROFONDITA_BOOK_INSUFFICIENTE"
    return {
        "stato": state,
        "obiettivo_netto_eur": shown(target),
        "quantita_base_teorica": shown(qty),
        "proventi_lordi_stimati_eur": shown(gross),
        "fee_ipotetica_eur": shown(gross * fee),
        "proventi_netto_fee_ipotesi_eur": shown(net),
        "fee_ipotetica_pct": format(dec(fee_ipotesi) * Decimal(100), "f"),
        "livelli_bid_utilizzati": levels_used,
        "nessun_fill_attestato": True,
        "limite": ("Fee NON verificata per il conto; prezzo e profondita book mutano, "
                   "minimi e precisione ordine da controllare, nessuna negoziabilita "
                   "personale o risultato di vendita attestato."),
    }

def stima_vendita_book_disponibile(bids, disponibile_base, *, fee_ipotesi="0.008"):
    """Target-free depth capacity for ALL available units, not a sales goal.

    Uses public bid levels and a disclosed hypothetical fee; it cannot attest
    account-specific fees, trading permission, or execution. No order is sent.
    """
    from decimal import Decimal, InvalidOperation
    def decimal(value):
        if type(value) not in (str,int,float,Decimal):
            raise ValueError("Depth: malformed number")
        try: v=Decimal(str(value))
        except InvalidOperation as exc:raise ValueError("Depth: malformed number") from exc
        if not v.is_finite():raise ValueError("Depth: non-finite number")
        return v
    available=decimal(disponibile_base)
    fee=decimal(fee_ipotesi)
    if available<0 or not 0<=fee<1:
        raise ValueError("Depth: available amount or fee invalid")
    if not isinstance(bids,list) or not 1<=len(bids)<=500:
        raise ValueError("Depth: missing or oversized bids")
    remaining=available
    gross=Decimal(0)
    last=None
    used=0
    for level in bids:
        if not isinstance(level,(list,tuple)) or len(level)<2:
            raise ValueError("Depth: malformed bid")
        price,quantity=decimal(level[0]),decimal(level[1])
        if price<=0 or quantity<=0 or (last is not None and price>=last):
            raise ValueError("Depth: non-descending/invalid bids")
        last=price
        if remaining<=0: continue
        consume=min(remaining,quantity)
        remaining-=consume
        gross+=consume*price
        used+=1
    net=gross*(1-fee)
    return {
        "stato":"CAPACITA_TOTALE_BOOK_OSSERVATA" if remaining==0 else
                "CAPACITA_PARZIALE_BOOK_OSSERVATA",
        "quantita_base_teorica":format(available-remaining,"f"),
        "quantita_senza_profondita":format(remaining,"f"),
        "proventi_lordi_stimati_eur":format(gross,"f"),
        "fee_ipotetica_eur":format(gross*fee,"f"),
        "proventi_netto_fee_ipotesi_eur":format(net,"f"),
        "fee_ipotetica_pct":format(fee*100,"f"),
        "livelli_bid_utilizzati":used,
        "nessun_fill_attestato":True,
        "limite":"Analisi di capienza senza importo-obiettivo: profondita e bid mobili, "
                 "fee solo ipotetica, minimi, precisione e disponibilita a negoziare "
                 "non verificati; nessun importo netto effettivamente ottenuto."}


def simulate_usdc_amount(route, books, *, side, input_amount, fee_rates, consume=False):
    """One hypothetical native/cross route at explicitly chosen size.

    Fee on OUTPUT of each leg is a declared model, not Kraken account fee
    evidence. Unfilled input/intermediate cash is retained, never discarded.
    No combining capacities of routes that compete for the same book.
    """
    from decimal import Decimal, localcontext, ROUND_DOWN
    from fractions import Fraction
    def q(v):
        if isinstance(v,bool):raise ValueError("numero booleano")
        if consume and isinstance(v,Fraction):
            if abs(v)>10**30:raise ValueError("numero fuori scala")
            return v
        d=Decimal(str(v))
        if not d.is_finite() or abs(d)>Decimal("1e30") or d.as_tuple().exponent < -30:
            raise ValueError("numero fuori scala")
        return Fraction(d)
    def fmt(v):
        with localcontext() as ctx:
            ctx.prec=45;ctx.rounding=ROUND_DOWN
            return format(Decimal(v.numerator)/Decimal(v.denominator),"f")
    legs=route.get("mercati_sottostanti")
    if (side not in ("buy","sell") or not isinstance(legs,list)
            or not isinstance(books,list) or not isinstance(fee_rates,(list,tuple))
            or len(legs)!=len(books) or len(legs)!=len(fee_rates)):
        raise ValueError("percorso/fee")
    # The original producer already validated nonempty native books.
    # A scenario may consume a side completely; never restore its capacity.
    kind=route.get("tipo");oper=route.get("coppia_operativa")
    if not isinstance(oper,str) or oper.count("/")!=1 or not oper.endswith("/USDC"):
        raise ValueError("Identita operativa")
    token=oper.split("/")[0]
    if kind=="CAMBIO_NATIVO":
        if token not in ("EUR","USD","EURC") or legs not in ([oper],["USDC/"+token]):
            raise ValueError("Identita cambio nativo")
    elif kind=="NATIVA":
        if legs!=[oper]:raise ValueError("Identita book nativo")
    elif kind=="PERCORSO_INCROCIATO_NON_ATTESTATO_PRO":
        if len(legs)!=2 or legs[0].count("/")!=1:raise ValueError("Gambe incrociate")
        base,quote=legs[0].split("/")
        if base!=token or quote not in ("USD","EUR") or legs[1] not in ("USDC/"+quote,quote+"/USDC"):
            raise ValueError("Identita gambe")
    else:raise ValueError("Percorso non attestabile")
    if not consume and kind!="CAMBIO_NATIVO":
        stima_liquidabilita_usdc(route,books,"0")
    else:
        for book in books:
            if not isinstance(book,dict):raise ValueError("Book assente")
            for book_side in ("bids","asks"):
                levels=book.get(book_side)
                if not isinstance(levels,list) or len(levels)>500 or (not consume and not levels):
                    raise ValueError("Profondita non valida")
                prev=None
                for level in levels:
                    if not isinstance(level,(list,tuple)) or len(level)<2:
                        raise ValueError("Livello book")
                    price,qty=q(level[0]),q(level[1])
                    if price<=0 or qty<=0 or (prev is not None and
                            (price>=prev if book_side=="bids" else price<=prev)):
                        raise ValueError("Livello book non valido")
                    prev=price
            if book["bids"] and book["asks"] and q(book["bids"][0][0])>q(book["asks"][0][0]):
                raise ValueError("Book incrociato")
    fees=[q(x) for x in fee_rates]
    requested=q(input_amount)
    if requested<=0 or any(not 0<=f<1 for f in fees):raise ValueError("importo/fee")
    order=list(range(len(legs))) if side=="sell" else list(reversed(range(len(legs))))
    token=route["coppia_operativa"].split("/")[0]
    currency=token if side=="sell" else "USDC"
    current=requested;executions=[];residuals={};exact_fees=[]
    if consume:
        import copy
        books=copy.deepcopy(books)
    for idx in order:
        base,quote=legs[idx].split("/")
        if currency==base:
            action="sell";dest=quote;levels=books[idx]["bids"]
        elif currency==quote:
            action="buy";dest=base;levels=books[idx]["asks"]
        else:raise ValueError("gambe non collegate")
        initial=current;gross=Fraction(0);remaining_levels=[]
        for level in levels:
            price,quantity=q(level[0]),q(level[1])
            if action=="sell":
                spent=min(current,quantity);received=spent*price;used=spent
            else:
                spent=min(current,quantity*price);received=spent/price;used=received
            current-=spent;gross+=received
            if consume and quantity>used:
                remaining_levels.append([price,quantity-used])
            if not consume and current==0:break
        if consume:
            books[idx]["bids" if action=="sell" else "asks"]=remaining_levels
        residuals[currency]=residuals.get(currency,Fraction(0))+current
        charge=gross*fees[idx]
        exact_fees.append(charge)
        executions.append({"coppia":legs[idx],"lato":action,"valuta_input":currency,
                           "valuta_output":dest,"input_usato":fmt(initial-current),
                           "input_residuo":fmt(current),"output_lordo":fmt(gross),
                           "fee_output_ipotetica":fmt(charge),"fee_rate_ipotetica":fmt(fees[idx]),
                           "output_netto":fmt(gross-charge)})
        current=gross-charge;currency=dest
    expected="USDC" if side=="sell" else token
    if currency!=expected:raise ValueError("valuta finale")
    result={"stato":"SIMULAZIONE_COMPLETA_NON_APPROVATA" if not any(residuals.values())
            else "SIMULAZIONE_PARZIALE_NON_APPROVATA","lato":side,
            "valuta_input":token if side=="sell" else "USDC","input_richiesto":fmt(requested),
            "valuta_output":currency,"output_netto_ipotetico":fmt(current),
            "residui":{k:fmt(v) for k,v in residuals.items()},
            "gambe":executions,"fee_personali_verificate":False,"nessun_fill_attestato":True,
            "limite":"Fee ipotetiche dedotte dall'output di ciascuna gamba; liquidita, minimi e negoziabilita conto da verificare. Nessun ordine."}
    if consume:
        result["books_residui"]=books
        result["output_esatto"]=current
        result["fee_esatte"]=exact_fees
    return result


def simulate_operational_route(route, books, *, side, input_amount, fee_rates, consume=False):
    """Versioned Spot route; exact arithmetic, explicit amount semantics and atomic plan.

    USDC input for a buy includes its fee reserve. Manual/native fees are
    assumed in received currency; synthetic buy fee is in USDC as in the
    Kraken example, sell fee in USDC is an explicitly conditional model.
    Underlying lot/tick constraints are public native constraints, not proof
    of Kraken's internal synthetic matching/rounding or individual eligibility.
    """
    import copy
    from fractions import Fraction
    from decimal import Decimal,localcontext,ROUND_DOWN
    from mercati_spot import operational_route_id
    def q(v):
        if isinstance(v,bool):raise ValueError("booleano")
        if isinstance(v,Fraction):
            if abs(v)>10**30:raise ValueError("scala")
            return v
        d=Decimal(str(v))
        if not d.is_finite() or abs(d)>Decimal("1e30") or d.as_tuple().exponent<-30:raise ValueError("scala")
        return Fraction(d)
    def fmt(x):
        with localcontext() as ctx:
            ctx.prec=45;ctx.rounding=ROUND_DOWN
            return format(Decimal(x.numerator)/Decimal(x.denominator),"f")
    model=route["modello"];keys=route["pair_keys"];legs=route["mercati_sottostanti"]
    if route["percorso_id"]!=operational_route_id(route):raise ValueError("Identita percorso")
    synth=model=="SINTETICO_PRO_IPOTETICO"
    if model not in ("NATIVO","MANUALE_DUE_GAMBE","SINTETICO_PRO_IPOTETICO") or side not in ("buy","sell"):raise ValueError("modello/lato")
    if len(legs)!=len(keys) or len(set(keys))!=len(keys) or len(legs)!=len(books) or (model=="NATIVO")!=(len(legs)==1) or len(legs) not in (1,2):raise ValueError("gambe")
    # Use original engine's strict identity and book validation, including
    # consumed sides (empty is a legitimate exhausted side in a scenario).
    simulate_usdc_amount(route,books,side=side,input_amount="1",fee_rates=["0"]*len(legs),consume=True)
    rates=[q(x) for x in fee_rates]
    if len(rates)!=(1 if synth else len(legs)) or any(not 0<=v<1 for v in rates):raise ValueError("fee")
    n=q(input_amount)
    if n<=0:raise ValueError("importo")
    original=copy.deepcopy(books);remaining=copy.deepcopy(books)
    currency=route["coppia_operativa"].split("/")[0] if side=="sell" else "USDC"
    initial_currency=currency
    current=n/(1+rates[0]) if synth and side=="buy" else n
    residuals={};fees=[];executions=[]
    def failure(reason):
        out={"stato":reason,"modello":model,"lato":side,"valuta_input":initial_currency,
             "input_richiesto":fmt(n),"output_netto_ipotetico":None,"gambe":[],
             "residui":{initial_currency:fmt(n)},"nessun_fill_attestato":True,
             "fee_personali_verificate":False}
        if consume:out.update(books_residui=original,output_esatto=Fraction(0),fee_esatte=[],residui_esatti={initial_currency:n})
        return out
    conditions=route.get("condizioni")
    if not isinstance(conditions,list) or len(conditions)!=len(legs):return failure("VINCOLI_NON_VERIFICABILI")
    if synth:
        # Conditional cross matching: the internal FX leg is continuous, not
        # a separately submitted order. Native lot for the final asset is a
        # conservative proxy; actual Pro precision and MPP are not attested.
        class Unavailable(Exception):pass
        def walk(idx, action, amount, by_output=False, quantize=False):
            meta=conditions[idx]
            try:
                lot=meta["lot_decimals"];precision=meta["pair_decimals"]
                if type(lot) is not int or type(precision) is not int or not 0<=lot<=30 or not 0<=precision<=30:raise ValueError()
                step=Fraction(1,10**lot);tick=q(meta.get("tick_size",str(Decimal(1).scaleb(-precision))))
                minimum=q(meta["ordermin"]);mincost=q(meta["costmin"])
                if min(tick,minimum,mincost)<=0:raise ValueError()
                levels=[(q(v[0]),q(v[1])) for v in books[idx]["bids" if action=="sell" else "asks"]]
                if any(price%tick for price,qty in levels):raise ValueError()
            except (ValueError,TypeError,KeyError,ArithmeticError):raise Unavailable("VINCOLI_NON_VERIFICABILI")
            if not levels:raise Unavailable("PROFONDITA_INSUFFICIENTE")
            left=amount;qty=Fraction(0)
            for price,available in levels:
                unit=(price if action=="sell" else Fraction(1)) if by_output else (Fraction(1) if action=="sell" else price)
                take=min(available,left/unit);qty+=take;left-=take*unit
                if not left:break
            if left:raise Unavailable("PROFONDITA_INSUFFICIENTE")
            if quantize:qty=(qty//step)*step
            if qty<minimum:raise Unavailable("MINIMO_OPERATIVO_NON_RAGGIUNTO")
            left=qty;value=Fraction(0);rest=[]
            for price,available in levels:
                take=min(left,available);left-=take;value+=take*price
                if available>take:rest.append([price,available-take])
            if value<mincost:raise Unavailable("MINIMO_OPERATIVO_NON_RAGGIUNTO")
            base,quote=legs[idx].split("/")
            used,gross=(qty,value) if action=="sell" else (value,qty)
            record={"coppia":legs[idx],"lato":action,"valuta_input":base if action=="sell" else quote,
                    "valuta_output":quote if action=="sell" else base,"input_usato":fmt(used),"input_residuo":"0",
                    "output_lordo":fmt(gross),"output_netto":fmt(gross),"fee_output_ipotetica":"0",
                    "prezzo_medio_quote":fmt(value/qty),"miglior_prezzo_quote":fmt(levels[0][0]),
                    "slippage_pct":fmt(abs(value/qty-levels[0][0])/levels[0][0]*100),
                    "quantita_base":fmt(qty),"controvalore_quote":fmt(value),"minimo_base":fmt(minimum),
                    "minimo_quote":fmt(mincost),"lot_decimals":lot,"tick_size":fmt(tick),
                    "lot_nativo_rispettato":qty%step==0}
            return used,gross,rest,record
        try:
            fxbase,fxquote=legs[1].split("/")
            if side=="buy":
                fxaction="sell" if fxbase=="USDC" else "buy"
                cap=n/(1+rates[0])
                _,quote_available,_,_=walk(1,fxaction,cap)
                needed,gross,asset_rest,asset_record=walk(0,"buy",quote_available,quantize=True)
                spent,intermediate,fx_rest,fx_record=walk(1,fxaction,needed,by_output=True)
                if intermediate!=needed or spent>cap:raise Unavailable("PROFONDITA_INSUFFICIENTE")
                charge=spent*rates[0];current=gross;residuals={"USDC":n-spent-charge}
                executions=[fx_record,asset_record];currency=legs[0].split("/")[0]
            else:
                fxaction="buy" if fxbase=="USDC" else "sell"
                spent,intermediate,asset_rest,asset_record=walk(0,"sell",n)
                if not asset_record["lot_nativo_rispettato"]:raise Unavailable("QUANTITA_SINTETICA_NON_INTEGRALE")
                used,gross,fx_rest,fx_record=walk(1,fxaction,intermediate)
                if used!=intermediate:raise Unavailable("PROFONDITA_INSUFFICIENTE")
                charge=gross*rates[0];current=gross-charge;residuals={initial_currency:Fraction(0)}
                executions=[asset_record,fx_record];currency="USDC"
            remaining[0]["asks" if side=="buy" else "bids"]=asset_rest
            remaining[1]["asks" if fxaction=="buy" else "bids"]=fx_rest
            fees=[("USDC",charge)]
        except Unavailable as e:return failure(str(e))
    else:
        for idx in (range(len(legs)) if side=="sell" else reversed(range(len(legs)))):
            base,quote=legs[idx].split("/")
            action="sell" if currency==base else "buy" if currency==quote else None
            if not action:raise ValueError("valuta gamba")
            dest=quote if action=="sell" else base
            ladder=remaining[idx]["bids" if action=="sell" else "asks"]
            meta=conditions[idx]
            try:
                lot=meta["lot_decimals"];precision=meta["pair_decimals"]
                if type(lot) is not int or type(precision) is not int or not 0<=lot<=30 or not 0<=precision<=30:raise ValueError("precisione")
                step=Fraction(1,10**lot);tick=q(meta.get("tick_size",str(Decimal(1).scaleb(-precision))))
                minimum=q(meta["ordermin"]);mincost=q(meta["costmin"])
                if min(tick,minimum,mincost)<=0:raise ValueError("minimi")
                levels=[(q(v[0]),q(v[1])) for v in ladder]
                if any(price%tick for price,qty in levels):raise ValueError("tick")
            except (ValueError,TypeError,KeyError,ArithmeticError):return failure("VINCOLI_NON_VERIFICABILI")
            if not levels:return failure("PROFONDITA_INSUFFICIENTE")
            best=levels[0][0]
            if action=="sell":
                if sum(qty for _,qty in levels)<current:return failure("PROFONDITA_INSUFFICIENTE")
                desired=current
            else:
                left=current;desired=Fraction(0)
                for price,qty in levels:
                    spent=min(left,price*qty);desired+=spent/price;left-=spent
                    if left==0:break
                if left:return failure("PROFONDITA_INSUFFICIENTE")
            qty=(desired//step)*step
            if qty<minimum:return failure("MINIMO_OPERATIVO_NON_RAGGIUNTO")
            left=qty;value=Fraction(0);rest=[]
            for price,available in levels:
                take=min(left,available);left-=take;value+=take*price
                if available>take:rest.append([price,available-take])
            if left:return failure("PROFONDITA_INSUFFICIENTE")
            if value<mincost:return failure("MINIMO_OPERATIVO_NON_RAGGIUNTO")
            used=qty if action=="sell" else value
            gross=value if action=="sell" else qty
            residual=current-used
            residuals[currency]=residuals.get(currency,Fraction(0))+residual
            charge=gross*rates[idx]
            fees.append((dest,charge))
            current=gross-charge
            remaining[idx]["bids" if action=="sell" else "asks"]=rest
            executions.append({"coppia":legs[idx],"lato":action,"valuta_input":currency,"valuta_output":dest,
                 "input_usato":fmt(used),"input_residuo":fmt(residual),"output_lordo":fmt(gross),
                 "output_netto":fmt(current),"fee_output_ipotetica":fmt(charge),
                 "prezzo_medio_quote":fmt(value/qty),"miglior_prezzo_quote":fmt(best),
                 "slippage_pct":fmt(abs(value/qty-best)/best*100),
                 "quantita_base":fmt(qty),"controvalore_quote":fmt(value),
                 "minimo_base":fmt(minimum),"minimo_quote":fmt(mincost),
                 "lot_decimals":lot,"tick_size":fmt(tick)})
            currency=dest
    out={"stato":"SIMULAZIONE_COMPLETA_NON_APPROVATA","modello":model,"lato":side,
         "valuta_input":initial_currency,"input_richiesto":fmt(n),"valuta_output":currency,
         "output_netto_ipotetico":fmt(current),"residui":{k:fmt(v) for k,v in residuals.items()},
         "gambe":executions,"commissioni":[{"valuta":k,"importo":fmt(v),"provenienza":"IPOTESI"} for k,v in fees],
         "fee_personali_verificate":False,"nessun_fill_attestato":True,
         "limite":("Una taker fee su cross, USDC riservati in acquisto; valuta fee vendita ipotizzata. "
                   "Matching FX continuo ipotetico, lotto asset nativo come proxy; routing, MPP, precisione interna e accesso Pro non attestati." if synth else
                   "Fee per gamba ipotizzata sull'output; minimi e precisioni pubblici, non accesso individuale.")}
    if synth:out["precisione_interna"]="IPOTESI_FX_CONTINUA_NON_ATTESTATA"
    if consume:out.update(books_residui=remaining,output_esatto=current,fee_esatte=[v for _,v in fees],
                          fee_valute=[k for k,_ in fees],residui_esatti=residuals)
    return out


# KDD-12: observation of personal Spot rates, not a new execution model.
TRADE_VOLUME_SOURCE = "Kraken Spot REST /0/private/TradeVolume (read-only)"
FEE_TTL_SECONDS = 300

def fee_pairs_from_public(public):
    """Deduplicate exact native identities; never construct a synthetic API key."""
    import re
    pairs={}
    for row in public["righe"]:
        for item in [row]+row.get("alternative_percorso",[]):
            if item.get("stato")!="BOOK_PUBBLICO_OSSERVATO":continue
            route=item["percorso"]
            keys,legs=route["pair_keys"],route["mercati_sottostanti"]
            if len(keys)!=len(legs):raise ValueError("Identità fee")
            for key,leg in zip(keys,legs):
                if not isinstance(key,str) or not re.fullmatch(r"[A-Za-z0-9_.-]{2,48}",key) or not isinstance(leg,str) or leg.count("/")!=1:
                    raise ValueError("Identità fee")
                if key in pairs and pairs[key]!=leg:raise ValueError("Collisione identità fee")
                pairs[key]=leg
    return dict(sorted(pairs.items()))

def _fee_pct(value, *, maker=False):
    from decimal import Decimal
    if isinstance(value,bool) or not isinstance(value,(str,int,float)):raise ValueError("Tariffa non numerica")
    rate=Decimal(str(value))
    if not rate.is_finite() or not (-100 if maker else 0)<=rate<100 or rate.as_tuple().exponent < -12:
        raise ValueError("Tariffa percentuale non valida")
    return format(rate,"f")

def trade_volume_observation(pairs, result, observed):
    """Normalize documented percent units, keeping missing and zero distinct.
    Only exact returned AssetPairs keys qualify; no inferred tier or alias.
    No volume, assets-on-platform, account identifier or credentials exported.
    """
    import datetime as dt
    if observed.tzinfo is None or observed.utcoffset() is None:raise ValueError("Orologio fee")
    fees=result.get("fees",{}) if isinstance(result,dict) else {}
    makers=result.get("fees_maker",{}) if isinstance(result,dict) else {}
    valid=isinstance(fees,dict) and isinstance(makers,dict)
    rows={}
    for key,pair in pairs.items():
        taker=maker=None
        if valid:
            try:taker=_fee_pct(fees[key]["fee"])
            except (KeyError,ValueError,TypeError,ArithmeticError):pass
            try:maker=_fee_pct(makers[key]["fee"],maker=True)
            except (KeyError,ValueError,TypeError,ArithmeticError):pass
        rows[key]={"coppia":pair,"taker_pct":taker,"maker_pct":maker,
                   "stato":"OSSERVATO" if taker is not None else "NON_ACQUISITO"}
    return {"schema":"kdd_spot_trade_volume_v001","fonte":TRADE_VOLUME_SOURCE,
            "osservato_utc":observed.astimezone(dt.timezone.utc).isoformat(timespec="seconds"),
            "esito":"NESSUNA_COPPIA" if not pairs else "RISPOSTA_API" if valid and isinstance(result,dict) else "RIFIUTATA_O_NON_DISPONIBILE",
            "righe":rows}

def personal_fees_at_read(raw, public, now):
    """Validate acquisition binding and calculate freshness at consumption."""
    import datetime as dt
    if not isinstance(raw,dict) or set(raw)!={"schema","fonte","osservato_utc","esito","righe"} or raw["schema"]!="kdd_spot_trade_volume_v001" or raw["fonte"]!=TRADE_VOLUME_SOURCE:
        raise ValueError("Contratto fee personali")
    t=dt.datetime.fromisoformat(raw["osservato_utc"])
    end=dt.datetime.fromisoformat(public["terminato_utc"])
    if not end<=t<=now:raise ValueError("Orologio fee discordante")
    pairs=fee_pairs_from_public(public)
    if not isinstance(raw["righe"],dict) or set(raw["righe"])!=set(pairs):raise ValueError("Copertura fee discordante")
    if raw["esito"] not in ("NESSUNA_COPPIA","RISPOSTA_API","RIFIUTATA_O_NON_DISPONIBILE") or (raw["esito"]=="NESSUNA_COPPIA")!= (not pairs):
        raise ValueError("Esito fee incoerente")
    fresh=(now-t).total_seconds()<=FEE_TTL_SECONDS
    rows={}
    for key,pair in pairs.items():
        r=raw["righe"][key]
        if not isinstance(r,dict) or set(r)!={"coppia","taker_pct","maker_pct","stato"} or r["coppia"]!=pair:
            raise ValueError("Identità tariffa discordante")
        for field in ("taker_pct","maker_pct"):
            value=r[field]
            if value is not None and (not isinstance(value,str) or _fee_pct(value,maker=field=="maker_pct")!=value):
                raise ValueError("Tariffa incoerente")
        if r["stato"]!=("OSSERVATO" if r["taker_pct"] is not None else "NON_ACQUISITO"):
            raise ValueError("Stato tariffa incoerente")
        if raw["esito"]!="RISPOSTA_API" and (r["taker_pct"] is not None or r["maker_pct"] is not None):
            raise ValueError("Tariffe in risposta non acquisita")
        base,quote=pair.split("/")
        rows[key]=dict(r,stato=("SCADUTO" if not fresh and (r["taker_pct"] is not None or r["maker_pct"] is not None) else r["stato"]),
            tipo_coppia="STABLE_FX" if {base,quote}<={"EUR","USD","USDC","EURC","USDT","DAI","GBP","CHF","CAD","AUD","JPY"} else "CRYPTO_O_ALTRA",
            tipo_tariffa="MAKER_TAKER" if r["maker_pct"] is not None and r["taker_pct"] is not None else "SOLO_FEES_RESTITUITA" if r["taker_pct"] is not None else "NON_COMPLETA")
    count=sum(r["taker_pct"] is not None for r in rows.values())
    state="SCADUTO" if not fresh else "NON_ACQUISITO" if not count else "PARZIALE" if count<len(rows) else "RECENTE"
    return {"fonte":TRADE_VOLUME_SOURCE,"osservato_utc":raw["osservato_utc"],"esito":raw["esito"],
            "stato":state,"righe":rows,"coppie_richieste":len(rows),"coppie_taker_osservate":count,
            "limite":"Tariffe percentuali personali per chiave nativa; maker assente non vale zero. Fee unica sintetica: aliquota personale non attestata; accesso, MPP, precisione interna, valuta/arrotondamento effettivo della fee non attestati."}

def personal_route_rates(route, observation):
    """Use observed taker tariffs only for exact native/manual legs.
    Passive maker is displayed, never applied to an aggressive book walk.
    Synthetic has one taker tariff, not an inferred rate from either leg.
    """
    from decimal import Decimal
    if not isinstance(observation,dict) or observation.get("stato") not in ("RECENTE","PARZIALE"):
        raise ValueError("Fee personali mancanti o scadute")
    if route.get("modello") not in ("NATIVO","MANUALE_DUE_GAMBE"):
        raise ValueError("Aliquota personale sintetica non attestata")
    rates=[]
    for key,pair in zip(route["pair_keys"],route["mercati_sottostanti"]):
        r=observation["righe"].get(key,{})
        if r.get("coppia")!=pair or r.get("stato")!="OSSERVATO" or r.get("taker_pct") is None:
            raise ValueError("Fee personale della gamba non acquisita")
        rates.append(format(Decimal(r["taker_pct"])/100,"f"))
    if len(rates)!=len(route["pair_keys"]):raise ValueError("Gambe fee")
    return rates


def sale_for_net(route, books, available, target_usdc, fee_rates):
    """Lotto minimo con ricavo almeno pari al netto richiesto, su book già validati."""
    from fractions import Fraction
    from decimal import Decimal
    target=Fraction(Decimal(str(target_usdc)))
    free=Fraction(Decimal(str(available)))
    precision=route["condizioni"][0]["lot_decimals"]
    if (target<=0 or free<=0 or type(precision) is not int or not 0<=precision<=30
            or free>10**30 or route["tipo"]=="CAMBIO_NATIVO"):
        raise ValueError("Obiettivo, saldo o lotto non valido")
    step=Fraction(1,10**precision)
    low,high=1,free//step
    best=None
    while low<=high:
        mid=(low+high)//2
        trial=simulate_operational_route(route,books,side="sell",input_amount=mid*step,
                                         fee_rates=fee_rates,consume=True)
        status=trial["stato"]
        if status=="PROFONDITA_INSUFFICIENTE":
            high=mid-1
        elif status=="MINIMO_OPERATIVO_NON_RAGGIUNTO" or (
                status=="SIMULAZIONE_COMPLETA_NON_APPROVATA" and trial["output_esatto"]<target):
            low=mid+1
        elif status=="SIMULAZIONE_COMPLETA_NON_APPROVATA":
            best=trial
            high=mid-1
        else:
            return {"stato":status}
    if not best:
        return {"stato":"NETTO_NON_RAGGIUNGIBILE"}
    return {"stato":"NETTO_SIMULATO","lordo_base":best["input_richiesto"],
            "netto_usdc":best["output_netto_ipotetico"],"target_usdc":str(target_usdc),
            "parita_esatta":best["output_esatto"]==target,"gambe":best["gambe"],
            "residui":best["residui"],"commissioni":best["commissioni"]}


def rotation_outcome(route, books, capital, fees, exit_books, exit_fees, hold_net_usdc):
    """Scenari espliciti in USDC. Anche l'uscita deve superare minimi e profondità."""
    from decimal import Decimal
    def leg(ladders,side,amount,rates):
        trial=simulate_operational_route(route,ladders,side=side,input_amount=amount,fee_rates=rates,consume=True)
        exact=trial.pop("output_esatto")
        for key in ("books_residui","fee_esatte","fee_valute","residui_esatti"):
            trial.pop(key,None)
        return trial,exact
    buy,received=leg(books,"buy",capital,fees)
    if buy["output_netto_ipotetico"] is None:
        return {"stato":"INGRESSO_NON_CALCOLABILE","ingresso":buy}
    cash=Decimal(str(capital))
    hold=Decimal(str(hold_net_usdc))
    if not hold.is_finite() or hold<0:raise ValueError("Mantenimento")
    results={}
    for name,ladders in exit_books.items():
        sale,_=leg(ladders,"sell",received,exit_fees)
        row={"uscita":sale}
        if sale["output_netto_ipotetico"] is not None:
            net=Decimal(sale["output_netto_ipotetico"])+Decimal(buy["residui"].get("USDC","0"))
            row.update(netto_usdc=str(net),contro_liquidita=str(net-cash),contro_mantenimento=str(net-hold))
        results[name]=row
    return {"stato":"IPOTESI","ingresso":buy,"scenari":results,
            "limite":"Mantenimento netto fornito a pari orizzonte. Residui diversi da USDC esclusi e distinti."}

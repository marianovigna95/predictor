#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
step35_motore.py — IL MOTORE DEI PRONOSTICI (non delle scommesse)
=================================================================
IDEA
    Il sito aveva un difetto di impostazione: partiva dal 1X2 e cercava il
    "valore" dentro quel mercato. Cosi' il pronostico migliore della giornata
    poteva essere scartato solo perche' la sua quota non era conveniente.

    Questo script ribalta la logica. Per OGNI partita del palinsesto valuta
    tutti i mercati disponibili e pubblica l'esito piu' probabile, con la sua
    probabilita'. Nessun filtro di quota, nessun filtro di EV: se il pronostico
    piu' solido della partita e' un Over 2.5 al 74%, quello viene pubblicato.

    Il "valore" (EV, stake) resta un'altra cosa e vive altrove. Qui si risponde
    a una domanda sola: "qual e' l'esito piu' probabile di questa partita,
    su tutti i mercati che sappiamo valutare?"

MERCATI (scelta utente 16/11)
    1X2 ................. 1 / X / 2
    Over/Under 2.5 ...... O2.5 / U2.5
    GG/NG ............... GG / NG
    Sono i tre con storico solido e verifica automatica affidabile.

SELEZIONE (scelta utente: "tutti i pronostici, con la loro %")
    Nessuna soglia: ogni partita produce una riga. La probabilita' e' sempre
    visibile, cosi' il lettore sa quanto e' solida la stima. La pagina ordina
    per probabilita', ma non nasconde nulla.

VERIFICA (per il bilancio immediato)
    Il motore salva la sua previsione PRIMA delle partite. Dopo, quando gli
    esiti sono disponibili, li recupera da due fonti indipendenti (file locali
    gia' popolati dagli altri step, e API pubblica ESPN) e scrive il bilancio.
    Nessuna auto-valutazione compiacente: se non trova l'esito, segna "n.d.".

FILE PRODOTTI (tutti in data/)
    pronostico_motore.csv       una riga per partita: il pronostico migliore
    pronostico_motore_storico.csv  accumulo in append (mai sovrascritto)
    bilancio_motore.csv         esiti + hit + riepilogo per giorno
    bilancio_motore.json        sintesi per la pagina

USO
    python3 src/step35_motore.py                      # pronostici di oggi
    python3 src/step35_motore.py --bilancio           # solo bilancio
    python3 src/step35_motore.py --date 2026-11-20    # una data specifica
"""

import argparse
import csv
import difflib
import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"}

OUT_OGGI = DATA / "pronostico_motore.csv"
OUT_STO = DATA / "pronostico_motore_storico.csv"
OUT_BIL = DATA / "bilancio_motore.csv"
# 🆕 29/11 seme con gli esiti gia' accertati PRIMA che il campione diventasse
#    cumulativo. Serve a recuperare le 69 partite (16-21/11) che la vecchia
#    regola a finestra mobile aveva gia' buttato via: senza questo file il
#    campione ripartirebbe da 47 casi invece che da 116.
OUT_SEME = DATA / "bilancio_precedente.csv"
# 🆕 1/12 per quante giornate indietro si RITENTA la verifica di una partita
#    ancora senza esito. 21 giorni coprono le ferie di una fonte risultati senza
#    ri-scaricare mesi di partite a ogni run.
RECUPERO_GIORNI = 21
# 🆕 4/12 ARCHIVIO COMPLETO DELLE RILEVAZIONI (per il CLV).
#    Fino a oggi salva_pronostici() teneva UNA riga per (data, partita, mercato,
#    esito): ogni run sovrascriveva quella precedente. Misurato: 1,08 rilevazioni
#    per partita. Quindi l'ARCO delle quote non esisteva da nessuna parte, e il
#    CLV (confronto fra la quota a cui abbiamo "comprato" e quella di chiusura)
#    era impossibile da calcolare sul nostro periodo.
#    Ora ogni rilevazione si APPENDE qui: due righe per la stessa partita sono
#    due fotografie in momenti diversi, non un doppione.
OUT_STO_QUOTE = DATA / "pronostico_quote_storico.csv"
OUT_JSON = DATA / "bilancio_motore.json"

# stesse leghe/slug di step20 (risultati ESPN)
SLUGS = {"ita.1": "Serie A", "ita.2": "Serie B", "eng.1": "Premier League", "eng.2": "Championship",
         "esp.1": "LaLiga", "esp.2": "LaLiga 2", "ger.1": "Bundesliga", "ger.2": "Bundesliga 2",
         "fra.1": "Ligue 1", "fra.2": "Ligue 2", "ned.1": "Eredivisie", "por.1": "Primeira Liga",
         "tur.1": "Süper Lig", "uefa.champions": "Champions League", "uefa.europa": "Europa League",
         "fifa.friendly": "Friendlies", "uefa.nations": "Nations League",
         "uefa.nations.league": "Nations League", "concacaf.nations": "Nations League",
         "uefa.europa.conf": "Conference League"}


def nn(t):
    return "".join(c for c in str(t).lower() if c.isalnum())


# ---------------------------------------------------------------- 1. PRONOSTICI
def costruisci_pronostici():
    """Legge forecast_multi.csv e sceglie, per ogni partita, l'esito piu' probabile
    su TUTTI i mercati. Ritorna un DataFrame."""
    fp = DATA / "forecast_multi.csv"
    if not fp.exists():
        print("❌ manca data/forecast_multi.csv (lo produce weekly_multi.py)")
        return None
    f = pd.read_csv(fp)
    need = {"partita", "lega", "orario", "p1%", "pX%", "p2%", "Over2.5%", "BTTS%"}
    manc = need - set(f.columns)
    if manc:
        print(f"❌ colonne mancanti in forecast_multi: {manc}")
        return None

    righe = []
    for _, r in f.iterrows():
        cand = []
        # --- 1X2 ---
        for esito, col in (("1", "p1%"), ("X", "pX%"), ("2", "p2%")):
            try:
                p = float(r[col]) / 100.0
            except Exception:
                continue
            if 0 < p < 1:
                cand.append(("1X2", esito, p))
        # --- Over/Under 2.5 ---
        try:
            po = float(r["Over2.5%"]) / 100.0
            if 0 < po < 1:
                cand.append(("O/U 2.5", "Over 2.5", po))
                cand.append(("O/U 2.5", "Under 2.5", 1.0 - po))
        except Exception:
            pass
        # --- GG/NG ---
        try:
            pg = float(r["BTTS%"]) / 100.0
            if 0 < pg < 1:
                cand.append(("GG/NG", "GG", pg))
                cand.append(("GG/NG", "NG", 1.0 - pg))
        except Exception:
            pass
        if not cand:
            continue
        cand.sort(key=lambda x: -x[2])
        mercato, esito, p = cand[0]
        # margine sul secondo: quanto e' netta la scelta
        secondo = cand[1][2] if len(cand) > 1 else 0.0
        # quota di riferimento, se disponibile, per la colonna "quota"
        q = ""
        try:
            if mercato == "1X2":
                q = r.get("quota_best", "")
            elif esito == "Over 2.5":
                q = r.get("quota_O25_best", "")
            elif esito == "Under 2.5":
                q = r.get("quota_U25_best", "")
            elif esito == "GG":
                q = r.get("quota_GG_best", "")
            elif esito == "NG":
                q = r.get("quota_NG_best", "")
        except Exception:
            q = ""
        # data ISO dall'orario "dd/mm HH:MM"
        try:
            dd, mm = str(r["orario"]).split(" ")[0].split("/")
            iso = f"2026-{mm}-{dd}"
            ora = str(r["orario"]).split(" ")[1]
        except Exception:
            iso, ora = "", ""
        # 🆕 19/11 CALCIO D'INIZIO in UTC: l'orario del forecast è Europe/Rome, i timestamp
        #    delle run sono UTC. Senza conversione si sbaglia di 1-2 ore e si rischia di
        #    includere una rilevazione fatta DOPO l'inizio (guardare il futuro).
        kick = ""
        try:
            _loc = datetime.strptime(f"{iso} {ora}", "%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo("Europe/Rome"))
            kick = _loc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        except Exception:
            kick = ""
        righe.append({
            "data": iso, "ora": ora, "kickoff_utc": kick,
            "lega": r["lega"], "partita": r["partita"],
            "mercato": mercato, "esito": esito,
            "prob_pct": round(p * 100, 1),
            "margine_pp": round((p - secondo) * 100, 1),
            "quota": q,
            "p1": r.get("p1%", ""), "pX": r.get("pX%", ""), "p2": r.get("p2%", ""),
            "p_over": r.get("Over2.5%", ""), "p_gg": r.get("BTTS%", ""),
        })
    return pd.DataFrame(righe)


def salva_pronostici(df, quando=None):
    # 🆕 19/11 timestamp SEMPRE in UTC: servono per congelare il pronostico prima del via
    quando = quando or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    df = df.copy()
    df["rilevato"] = quando
    df.to_csv(OUT_OGGI, index=False)
    # accumulo: dedup su (data, partita, mercato, esito), tiene l'ultima
    try:
        if OUT_STO.exists():
            old = pd.read_csv(OUT_STO)
            comb = pd.concat([old, df], ignore_index=True)
        else:
            comb = df
        comb = comb.drop_duplicates(subset=["data", "partita", "mercato", "esito"], keep="last")
        comb.sort_values(["data", "partita"], inplace=True)
        comb.to_csv(OUT_STO, index=False)
    except Exception as e:
        print(f"   ⚠️ storico non aggiornato: {e}")
    # 🆕 4/12 QUI si tiene l'arco delle quote, non l'ultima fotografia.
    #    Stesso contenuto di prima, ma APPESO (nessun dedup): se una partita ha
    #    una quota alle 08:00 e una alle 13:00, restano entrambe. E' il dato che
    #    serve al CLV, e finora veniva sovrascritto a ogni run.
    try:
        q = df.copy()
        if OUT_STO_QUOTE.exists():
            try:
                oldq = pd.read_csv(OUT_STO_QUOTE, dtype={"data": str})
                q = pd.concat([oldq, q], ignore_index=True)
            except Exception:
                pass
        q = q.drop_duplicates(subset=["data", "partita", "mercato", "esito", "rilevato"],
                              keep="last")
        q.sort_values(["data", "partita", "rilevato"], inplace=True)
        q.to_csv(OUT_STO_QUOTE, index=False)
        print(f"📈 {OUT_STO_QUOTE.name}: {len(q)} rilevazioni "
              f"(arco quote per il CLV)")
    except Exception as e:
        print(f"   ⚠️ archivio quote non aggiornato: {e}")
    print(f"💾 {OUT_OGGI.name}: {len(df)} pronostici · storico {len(comb)} righe")


# ---------------------------------------------------------------- 2. ESITI
def esiti_da_espn(data_iso):
    """Risultati reali da ESPN (gratis, senza chiave). Ritorna {(lega,nn_casa,nn_ospite):(gol_casa,gol_ospite)}."""
    ds = data_iso.replace("-", "")
    res = {}
    for slg, lg in SLUGS.items():
        try:
            req = urllib.request.Request(
                f"https://site.api.espn.com/apis/site/v2/sports/soccer/{slg}/scoreboard?dates={ds}",
                headers=UA)
            d = json.load(urllib.request.urlopen(req, timeout=20))
        except Exception:
            continue
        for ev in d.get("events", []):
            try:
                c = ev["competitions"][0]
                st = c["status"]["type"]["name"]
                if "FULL" not in st and "FINAL" not in st:
                    continue
                h = next(x for x in c["competitors"] if x["homeAway"] == "home")
                aw = next(x for x in c["competitors"] if x["homeAway"] == "away")
                res[(lg, nn(h["team"]["displayName"]), nn(aw["team"]["displayName"]))] = (
                    int(float(h.get("score", 0))), int(float(aw.get("score", 0))))
            except Exception:
                continue
    return res


def esiti_da_locali(data_iso):
    """Risultati gia' presenti in data/matches.csv (football-data), se la data e' coperta."""
    res = {}
    mp = DATA / "matches.csv"
    if not mp.exists():
        return res
    try:
        m = pd.read_csv(mp, low_memory=False)
        m["Date"] = pd.to_datetime(m["Date"], errors="coerce")
        m = m[(m["Date"].dt.strftime("%Y-%m-%d") == data_iso) & m["FTHG"].notna() & m["FTAG"].notna()]
        for _, r in m.iterrows():
            res[(r.get("League"), nn(r["HomeTeam"]), nn(r["AwayTeam"]))] = (
                int(r["FTHG"]), int(r["FTAG"]))
    except Exception:
        pass
    return res


def esito_osservato(mercato, esito, gh, ga):
    """True/False se il pronostico era corretto, None se non verificabile."""
    tot = gh + ga
    if mercato == "1X2":
        y = "1" if gh > ga else ("2" if gh < ga else "X")
        return esito == y
    if mercato == "O/U 2.5":
        if esito == "Over 2.5":
            return tot > 2.5
        return tot < 2.5
    if mercato == "GG/NG":
        gg = gh > 0 and ga > 0
        return gg if esito == "GG" else (not gg)
    return None


# ---------------------------------------------------------------- 3. BILANCIO
def pronostico_congelato(st):
    """🆕 19/11 IL PRONOSTICO CHE IL SITO MOSTRAVA PRIMA DEL VIA.

    REGOLA (scelta utente 19/11)
        Per ogni partita si tiene l'ULTIMA rilevazione fatta PRIMA del calcio d'inizio.
        E' la piu' informata: se il pronostico e' cambiato durante la giornata, vuol dire
        che sono arrivate notizie, movimenti di quota o formazioni ufficiali. Quella e'
        la versione da cui il lettore ha deciso, quindi quella va conteggiata.

    PERCHE' SERVE
        Senza questo, il bilancio contava piu' righe per la stessa partita (una per ogni
        run in cui il pronostico cambiava) e finiva per pesare due volte partite come
        Bosnia-Romania e Wales-Portugal, dove il motore era passato da GG a Over 2.5.
        Due mercati correlati sulla stessa partita = due successi facili da incassare.
        MISURATO: 38 righe di bilancio su 36 partite distinte, accuratezza gonfiata
        dal 56,3% al 58,8%.

    SICUREZZA
        Si scartano le rilevazioni con timestamp successivo al via (guarderebbero il
        futuro). Se una partita non ha NESSUNA rilevazione prima del via, resta fuori
        dal bilancio: meglio un caso in meno che un caso disonesto.
    """
    if st.empty:
        return st
    d = st.copy()
    d["rilevato_dt"] = pd.to_datetime(d["rilevato"], errors="coerce", utc=True)
    if "kickoff_utc" in d.columns:
        d["kick_dt"] = pd.to_datetime(d["kickoff_utc"], errors="coerce", utc=True)
    else:
        # 🆕 19/11 righe scritte PRIMA di questa modifica: niente kickoff. Serve un NaT
        #   CONSAPEVOLE DEL FUSO, altrimenti il confronto con rilevato_dt (UTC) solleva
        #   "Cannot compare tz-naive and tz-aware" e il bilancio non si aggiorna piu'.
        #   (bug trovato dal test sullo storico reale di 266 righe, non in produzione)
        d["kick_dt"] = pd.Series(pd.NaT, index=d.index, dtype="datetime64[ns, UTC]")
    # se manca il calcio d'inizio (righe vecchie), si tiene l'ultima rilevazione e basta
    noto = d["kick_dt"].notna()
    prima = d[noto & (d["rilevato_dt"] < d["kick_dt"])].copy()
    senza_via = d[~noto].copy()
    senza_via = senza_via.sort_values("rilevato_dt").groupby(
        ["data", "partita"], as_index=False).last()
    cong = (pd.concat([prima, senza_via], ignore_index=True)
              .sort_values("rilevato_dt")
              .groupby(["data", "partita"], as_index=False).last())
    n_escluse = 0
    if noto.any():
        tutte = d[d["rilevato_dt"].notna()]
        n_escluse = len(tutte) - len(prima) - len(senza_via)
    return cong, n_escluse


def aggiorna_bilancio(giorni_indietro=7):
    if not OUT_STO.exists():
        print("❌ nessuno storico pronostici: niente bilancio")
        return None
    st = pd.read_csv(OUT_STO)
    st["data"] = st["data"].astype(str)
    # 🆕 19/11 si conteggia SOLO l'ultimo pronostico fatto prima del via (una riga per partita)
    st, _n_escl = pronostico_congelato(st)
    print(f"   🧊 pronostici congelati prima del via: {len(st)} partite"
          + (f" · {_n_escl} rilevazioni scartate (dopo il via o sostituite)" if _n_escl else ""))
    oggi = datetime.now().date()
    # 🆕 29/11 IL CAMPIONE DEVE ACCUMULARE, NON SCIVOLARE.
    #    Fino al 28/11 il bilancio ricalcolava SOLO gli ultimi 7 giorni e ogni run
    #    sovrascriveva il file: le partite piu' vecchie sparivano e il numero
    #    pubblicato non era un totale ma una finestra mobile. Effetto misurato:
    #    "verificati" scendeva da 73 a 47 mentre il motore aggiungeva pronostici.
    #    Un campione che si accorcia non dice se il motore migliora: dice solo che
    #    giorno e'. Ora (1) gli esiti gia' accertati si riportano avanti congelati,
    #    (2) si ricalcolano solo le date ancora aperte.
    vecchie = {}
    # il seme si legge PRIMA: il bilancio in corso lo sovrascrive solo se piu' recente
    for _f in (OUT_SEME, OUT_BIL):
        if not _f.exists():
            continue
        try:
            _old = pd.read_csv(_f)
            _n0 = len(vecchie)
            for _, _r in _old[_old["verificato"] == 1].iterrows():
                vecchie[(str(_r["data"]), str(_r["partita"]))] = _r.to_dict()
            if len(vecchie) > _n0:
                print(f"   📚 {_f.name}: +{len(vecchie) - _n0} esiti accertati")
        except Exception as _e:
            print(f"   ⚠️ {_f.name} non leggibile: {_e}")
    if vecchie:
        print(f"   📚 esiti gia' accertati riportati avanti: {len(vecchie)}")
    # 🆕 1/12 CORREZIONE DI UN BUG MIO DEL 29/11.
    #    Il 29/11 avevo scritto:
    #        _coperte = {k[0] for k in vecchie}          # <-- chiavi (data, partita)
    #        date_da_verificare = [d for d in date ... if d not in _coperte]
    #    k[0] e' la DATA, non la partita: bastava UN esito accertato perche'
    #    l'intera giornata uscisse dalla verifica. Effetto misurato il 1/12:
    #    il 29/11 aveva 49 partite nello storico e solo 3 nel bilancio, il 30/11
    #    nove e solo 3. Circa 50 partite perse in due giorni, in silenzio.
    #    Ora si esclude la SINGOLA partita gia' accertata, non il giorno.
    date_da_verificare = sorted({
        d for d in st["data"].unique()
        if d and d != "nan"
        and str(oggi - timedelta(days=max(giorni_indietro, RECUPERO_GIORNI))) <= d < str(oggi)
    })
    # includi anche oggi: le partite gia' finite devono entrare subito
    date_da_verificare.append(str(oggi))
    _coperte = set(vecchie.keys())

    righe = list(vecchie.values())
    for d in date_da_verificare:
        sub = st[st["data"] == d]
        if sub.empty:
            continue
        res = esiti_da_locali(d)
        espn = None
        for _, r in sub.iterrows():
            if (str(d), str(r["partita"])) in _coperte:
                continue
            aggancio = None
            parti = str(r["partita"]).split(" - ")
            if len(parti) < 2:
                continue
            ch, ca = nn(parti[0]), nn(parti[-1])
            # 1) match esatto sulle fonti locali
            for (lg, h, a), sc in res.items():
                if h == ch and a == ca:
                    aggancio = sc
                    break
            # 2) ESPN (scaricato una volta sola per data, alla prima necessita')
            if aggancio is None and (r["data"] == str(oggi) or True):
                if espn is None:
                    espn = esiti_da_espn(d)
                for (lg, h, a), sc in espn.items():
                    if h == ch and a == ca:
                        aggancio = sc
                        break
            if aggancio is None:
                # 3) fuzzy, come step20 (nomi tradotti diversi)
                for (lg, h, a), sc in {**res, **(espn or {})}.items():
                    if difflib.SequenceMatcher(None, h + "vs" + a, ch + "vs" + ca).ratio() > 0.62:
                        aggancio = sc
                        break
            ok = None
            if aggancio is not None:
                ok = esito_osservato(r["mercato"], r["esito"], *aggancio)
            righe.append({
                "data": d, "lega": r["lega"], "partita": r["partita"],
                "mercato": r["mercato"], "esito": r["esito"],
                "prob_pct": r["prob_pct"], "margine_pp": r["margine_pp"],
                "gol_casa": aggancio[0] if aggancio else "",
                "gol_ospite": aggancio[1] if aggancio else "",
                "risultato": (f"{aggancio[0]}-{aggancio[1]}" if aggancio else "n.d."),
                "colto": "" if ok is None else int(ok),
                "verificato": 0 if ok is None else 1,
            })
    if not righe:
        print("ℹ️ nessun pronostico verificabile in archivio")
        return None
    b = pd.DataFrame(righe)
    b.to_csv(OUT_BIL, index=False)

    v = b[b["verificato"] == 1]
    per_giorno = []
    for d, s in v.groupby("data"):
        per_giorno.append({
            "data": d, "pronostici": int(len(s)), "colti": int(s["colto"].sum()),
            "acc_pct": round(float(s["colto"].mean() * 100), 1),
            "prob_media": round(float(s["prob_pct"].mean()), 1),
        })
    # 🆕 29/11-b la curva di affidabilita' sulle probabilità COMPLETE: senza questa,
    #    "lo scarto" del pick si legge come se il motore fosse rotto.
    try:
        curva = _curva_affidabilita(st, v)
    except Exception as _e:
        print(f"   ⚠️ curva di affidabilita' non calcolata: {_e}")
        curva = {"disponibile": False}
    tot = {
        "aggiornato": datetime.now().isoformat(timespec="seconds"),
        "pronostici_totali": int(len(b)),
        "partite_distinte": int(b.groupby(["data", "partita"]).ngroups),
        "regola": "si conteggia l'ultimo pronostico pubblicato prima del calcio d'inizio",
        "verificati": int(len(v)),
        "colti": int(v["colto"].sum()) if len(v) else 0,
        "acc_pct": round(float(v["colto"].mean() * 100), 1) if len(v) else None,
        "prob_media_pct": round(float(v["prob_pct"].mean()), 1) if len(v) else None,
        "scarto_pp": (round(float(v["colto"].mean() * 100 - v["prob_pct"].mean()), 1)
                      if len(v) else None),
        "per_mercato": ({str(k): {"n": int(len(s)), "acc_pct": round(float(s["colto"].mean() * 100), 1)}
                         for k, s in v.groupby("mercato")} if len(v) else {}),
        "per_giorno": per_giorno,
        # 🆕 22/11 CALIBRAZIONE PER FASCIA — l'indicatore di salute piu' importante.
        #    L'accuratezza media NASCONDE il difetto: un modello che dice sempre 52%
        #    e azzecca il 52% e' ottimo; uno che dice 70% e azzecca il 35% e' rotto,
        #    ma la media puo' sembrare simile.
        #    MISURATO il 22/11 su 73 verificati: fasce 60-65% → reale 35,7%
        #    (scarto -26,5pp) e 70%+ → reale 0% su 4 casi (scarto -72,3pp).
        #    Piu' il modello e' sicuro, piu' sbaglia: e' il contrario di calibrato.
        "calibrazione": _calibrazione(v),
        # 🆕 22/11 i mercati dove il modello sceglie piu' spesso e rende peggio.
        #    Serve a dire al lettore su COSA non fidarsi, non solo quanto.
        "avvertenze": _avvertenze(v),
        "non_verificabili": int((b["verificato"] == 0).sum()),
        # 🆕 29/11 il campione e' cumulativo: si dichiara da quando a quando,
        #    cosi' il lettore sa su quanti giorni e' misura l'accuratezza.
        "dal": (str(min(v["data"])) if len(v) else None),
        "al": (str(max(v["data"])) if len(v) else None),
        "regola_campione": "cumulativo: l'esito di una partita, una volta accertato, "
                           "resta nel bilancio anche quando esce dalla finestra di verifica",
        "finestra_giorni": int(giorni_indietro),
        "esiti_riportati": int(len(vecchie)),
        "curva": curva,
        "ripetitivita": _ripetitivita(v),
        "clv": _clv(),
    }
    OUT_JSON.write_text(json.dumps(tot, indent=1, ensure_ascii=False))
    print(f"📊 BILANCIO: {tot['verificati']} verificati · colti {tot['colti']} "
          f"({tot['acc_pct']}%) · prob media dichiarata {tot['prob_media_pct']}% · "
          f"scarto {tot['scarto_pp']:+}pp" if tot["verificati"] else "📊 BILANCIO: nessun esito ancora")
    return tot


def _calibrazione(v):
    """Tabella 'quando dice X%, succede davvero X%?' per fasce di probabilita'."""
    fasce = [(50, 55), (55, 60), (60, 65), (65, 70), (70, 101)]
    out = []
    for lo, hi in fasce:
        s = v[(v["prob_pct"] >= lo) & (v["prob_pct"] < hi)]
        if len(s) < 3:
            continue
        diceva = float(s["prob_pct"].mean())
        reale = float(s["colto"].mean() * 100)
        out.append({"fascia": f"{lo}-{hi}%", "n": int(len(s)),
                    "diceva_pct": round(diceva, 1), "reale_pct": round(reale, 1),
                    "scarto_pp": round(reale - diceva, 1)})
    return out


def _fit_logistica(z, y, iters=60):
    """Regressione logistica a un predittore, risolta a mano (Newton-Raphson).

    Perche' a mano: e' un modello a DUE parametri. Aggiungere scikit-learn al
    workflow per due numeri non vale il rischio di una dipendenza in piu'.
    """
    b0, b1 = 0.0, 1.0
    for _ in range(iters):
        pr = 1.0 / (1.0 + np.exp(-(b0 + b1 * z)))
        w = pr * (1.0 - pr)
        g0 = float(np.sum(pr - y))
        g1 = float(np.sum((pr - y) * z))
        h00 = float(np.sum(w))
        h01 = float(np.sum(w * z))
        h11 = float(np.sum(w * z * z))
        det = h00 * h11 - h01 * h01
        if abs(det) < 1e-12:
            break
        d0 = (h11 * g0 - h01 * g1) / det
        d1 = (-h01 * g0 + h00 * g1) / det
        b0 -= d0
        b1 -= d1
        if abs(d0) + abs(d1) < 1e-10:
            break
    return b0, b1


def _curva_affidabilita(st, v, n_boot=800):
    """Le probabilita' dichiarate sono oneste, prese TUTTE e non solo il pick?

    PERCHE' SERVE (misurato il 29/11, non ipotizzato)
        Il bilancio guarda solo il pronostico scelto, cioe' il MASSIMO fra i
        mercati. Prendere il massimo gonfia la percentuale mostrata: su 116
        partite il pick dichiara il 59,8% e azzecca il 49,1% (-10,7pp).
        Ma le probabilità di TUTTI gli esiti di quelle stesse partite (812
        voci: 1X2, Over/Under, GG/NG) dichiarano il 42,9% e ne azzeccano
        il 42,9%. Il vettore e' calibrato; e' la SELEZIONE che inganna.

        Senza questa misura si finisce a "ricalibrare il motore" quando il
        motore e' a posto e il problema e' come si legge il numero.
        (errore che stavo per commettere il 29/11)

    METODO
        Pendenza della regressione logistica di esito su logit(probabilita'):
        1 = gia' calibrata · 0 = la probabilita' non contiene informazione.
        Intervallo di confidenza con bootstrap RAGGRUPPATO PER PARTITA: le 7
        voci di una stessa partita non sono indipendenti (stessi gol), quindi
        ricampionare le singole voci darebbe un intervallo troppo stretto.
    """
    vuoto = {"disponibile": False}
    if st.empty or v.empty:
        return vuoto
    cols = ["p1", "pX", "p2", "p_over", "p_gg"]
    if any(c not in st.columns for c in cols):
        return vuoto
    s = st.copy()
    for c in cols:
        s[c] = pd.to_numeric(s[c], errors="coerce")
    s["data"] = s["data"].astype(str)
    m = v.merge(s[["data", "partita"] + cols], on=["data", "partita"], how="inner")
    if m.empty:
        return vuoto
    per_partita = []
    for _, r in m.iterrows():
        try:
            gh, ga = int(r["gol_casa"]), int(r["gol_ospite"])
        except Exception:
            continue
        tot = gh + ga
        voci = []
        for nome, p, esito in (
                ("1 casa", r["p1"], gh > ga), ("X", r["pX"], gh == ga),
                ("2 ospite", r["p2"], gh < ga),
                ("Over 2.5", r["p_over"], tot >= 3), ("Under 2.5", 100 - r["p_over"], tot < 3),
                ("GG", r["p_gg"], gh > 0 and ga > 0), ("NG", 100 - r["p_gg"], gh == 0 or ga == 0)):
            if pd.notna(p):
                voci.append((float(p) / 100.0, int(esito)))
        if voci:
            per_partita.append(voci)
    if len(per_partita) < 30:
        return vuoto
    P = np.array([x[0] for q in per_partita for x in q])
    Y = np.array([x[1] for q in per_partita for x in q])
    Z = np.log(P / (1.0 - P))
    b0, b1 = _fit_logistica(Z, Y)
    rng = np.random.default_rng(29)
    pendenze, scarti = [], []
    n = len(per_partita)
    for _ in range(n_boot):
        idx = rng.integers(0, n, n)
        pp = np.concatenate([[x[0] for x in per_partita[i]] for i in idx])
        yy = np.concatenate([[x[1] for x in per_partita[i]] for i in idx])
        try:
            pendenze.append(_fit_logistica(np.log(pp / (1.0 - pp)), yy)[1])
        except Exception:
            pass
        scarti.append((yy.mean() - pp.mean()) * 100.0)
    ic_p = (np.percentile(pendenze, [2.5, 97.5]).tolist() if pendenze else None)
    ic_s = (np.percentile(scarti, [2.5, 97.5]).tolist() if scarti else None)
    # fascia di affidabilita' sulle voci, non sui pick
    fasce = []
    for lo, hi in ((0, 10), (10, 25), (25, 40), (40, 50), (50, 60), (60, 75), (75, 101)):
        sel = (P * 100 >= lo) & (P * 100 < hi)
        if int(sel.sum()) < 8:
            continue
        fasce.append({"fascia": f"{lo}-{hi}%", "n": int(sel.sum()),
                      "diceva_pct": round(float(P[sel].mean() * 100), 1),
                      "reale_pct": round(float(Y[sel].mean() * 100), 1),
                      "scarto_pp": round(float((Y[sel].mean() - P[sel].mean()) * 100), 1)})
    # ogni partita: quanto vale il suo pick se letto sulla curva
    corrette, grezze = [], []
    for q in per_partita:
        pmax = max(x[0] for x in q)
        z = np.log(pmax / (1.0 - pmax))
        corrette.append(1.0 / (1.0 + np.exp(-(b0 + b1 * z))))
        grezze.append(pmax)
    affidabile = bool(ic_p and ic_p[0] <= 1.0 <= ic_p[1])
    return {
        "disponibile": True,
        "voci": int(len(P)),
        "partite": int(n),
        "prob_media_pct": round(float(P.mean() * 100), 1),
        "reale_pct": round(float(Y.mean() * 100), 1),
        "scarto_pp": round(float((Y.mean() - P.mean()) * 100), 1),
        "scarto_ic95_pp": ([round(x, 1) for x in ic_s] if ic_s else None),
        "pendenza": round(float(b1), 3),
        "pendenza_ic95": ([round(x, 2) for x in ic_p] if ic_p else None),
        "pendenza_affidabile": affidabile,
        "pick_dichiarato_pct": round(float(np.mean(grezze) * 100), 1),
        "pick_curva_pct": round(float(np.mean(corrette) * 100), 1),
        "selezione_pp": round(float(np.mean(grezze) - np.mean(corrette)) * 100, 1),
        "per_fascia": fasce,
    }


def _avvertenze(v):
    """Mercati in cui l'accuratezza reale e' sotto il 50% con almeno 8 casi.

    Il 50% non e' arbitrario: sotto quella soglia il modello, su quel mercato,
    non batte nemmeno una scelta a caso fra due esiti. Va detto in chiaro.
    """
    out = []
    for m, s in v.groupby("mercato"):
        if len(s) < 8:
            continue
        acc = float(s["colto"].mean() * 100)
        if acc < 50.0:
            out.append({"mercato": str(m), "n": int(len(s)),
                        "acc_pct": round(acc, 1),
                        # 🆕 29/11-b la frase precedente diceva "non batte nemmeno una
                        #    scelta a caso", ma non e' quello il difetto: il modello sceglie
                        #    l'esito giusto quanto il caso, il problema e' che lo DICHIARA
                        #    piu' probabile di quanto sia. Detta cosi' era fuorviante.
                        "nota": (f"dichiara {s['prob_pct'].mean():.1f}% e azzecca {acc:.1f}%: "
                                 f"la probabilità mostrata è troppo alta di "
                                 f"{s['prob_pct'].mean() - acc:.0f} punti. La scelta "
                                 f"dell'esito non è peggiore di una regola fissa, ma la "
                                 f"fiducia che il numero trasmette sì")})
    return out


def _ripetitivita(v, n_boot=2000):
    """Il pronostico e' su misura per la partita, o e' quasi sempre lo stesso?

    PERCHE' SERVE (misurato il 29/11)
        La pagina promette "l'esito piu' probabile per ogni partita". Vero, ma
        su 116 partite verificate il motore sceglie:
          1X2   -> "1" (casa) in 18 casi su 18
          GG/NG -> "GG" in 54 casi su 55
          O/U   -> "Under" in 27 casi su 43
        Cioe' quasi sempre la stessa risposta. E allora il confronto onesto non
        e' "meglio del caso" (50%), ma "meglio di una regola fissa che dice
        sempre la stessa cosa". Su questo campione la differenza e' ~0 per GG/NG
        e 1X2, e negativa per l'Over/Under.

        Senza questa tabella il lettore crede che ogni partita riceva
        un'analisi diversa. Non e' cosi', e va detto.
    """
    fuori = []
    if v.empty:
        return fuori
    rng = np.random.default_rng(31)
    regola = {"1X2": "1", "GG/NG": "GG", "O/U 2.5": "Over 2.5"}
    for merc, s in v.groupby("mercato"):
        if len(s) < 8:
            continue
        scelte = s["esito"].value_counts()
        mod = s["colto"].astype(int).values
        gh = pd.to_numeric(s["gol_casa"], errors="coerce")
        ga = pd.to_numeric(s["gol_ospite"], errors="coerce")
        if merc == "1X2":
            ban = (gh > ga).astype(int)
            etichetta = "«1» (casa) sempre"
        elif merc == "O/U 2.5":
            ban = ((gh + ga) >= 3).astype(int)
            etichetta = "«Over 2.5» sempre"
        elif merc == "GG/NG":
            ban = ((gh > 0) & (ga > 0)).astype(int)
            etichetta = "«GG» sempre"
        else:
            continue
        ban = ban.values
        d = mod - ban
        boot = [d[rng.integers(0, len(d), len(d))].mean() * 100.0 for _ in range(n_boot)]
        fuori.append({
            "mercato": str(merc), "n": int(len(s)),
            "scelta_piu_frequente": str(scelte.index[0]),
            "quota_pct": round(float(scelte.iloc[0]) / len(s) * 100, 1),
            "modello_pct": round(float(mod.mean() * 100), 1),
            "regola": etichetta,
            "regola_pct": round(float(ban.mean() * 100), 1),
            "differenza_pp": round(float(d.mean() * 100), 1),
            "differenza_ic95": [round(float(np.percentile(boot, 2.5)), 1),
                                round(float(np.percentile(boot, 97.5)), 1)],
        })
    return fuori


def _clv(giorni=60):
    """CLV grezzo: la quota si e' mossa a nostro favore prima del fischio?

    COS'E' E PERCHE' NON E' IL CLV "VERO"
        CLV classico = quota di apertura a cui abbiamo giocato vs quota di
        CHIUSURA del mercato (l'ultima prima del via). Serve una fonte di
        chiusura che copra il nostro periodo: oggi non c'e' (le chiusure di
        matches.csv finiscono il 2/11, le nostre partite iniziano il 16/11).

        Quindi qui si misura una versione piu' debole ma onesta: confronto fra
        la PRIMA e l'ULTIMA quota best-price che abbiamo visto noi, prima del
        fischio d'inizio. Se la quota scende, il mercato si e' mosso verso di
        noi (CLV positivo). Non e' la chiusura vera: e' il nostro ultimo
        avvistamento. Va detto, non spacciato per CLV pieno.

    PERCHE' CONTA PIU' DELL'ACCURATEZZA
        L'accuratezza del pick piu' probabile ha una varianza enorme: con
        centinaia di casi non distingue un modello buono da uno mediocre.
        Il movimento della quota e' un segnale molto piu' sensibile, ed e' la
        metrica con cui si misura davvero se un modello sa qualcosa.

    LIMITE STRUTTURALE, DICHIARATO
        L'arco delle quote esiste solo dal 4/12 (prima veniva sovrascritto).
        Per le partite piu' vecchie c'e' una sola rilevazione e quindi nessun
        movimento: restano fuori. Il campione parte vuoto e cresce da qui.
    """
    fuori = {"disponibile": False}
    if not OUT_STO_QUOTE.exists():
        return fuori
    try:
        q = pd.read_csv(OUT_STO_QUOTE, dtype={"data": str})
    except Exception:
        return fuori
    if q.empty or "quota" not in q.columns:
        return fuori
    q["quota"] = pd.to_numeric(q["quota"], errors="coerce")
    q = q[q["quota"].notna()]
    if q.empty:
        return fuori
    q["rk"] = pd.to_datetime(q["rilevato"], errors="coerce", utc=True)
    q["kk"] = pd.to_datetime(q["kickoff_utc"], errors="coerce", utc=True)
    # solo le rilevazioni PRIMA del via: dopo non sono piu' un pronostico
    q = q[(q["kk"].isna()) | (q["rk"] < q["kk"])]
    q = q[q["rk"].notna()]
    if q.empty:
        return fuori
    oggi = datetime.now().date()
    q["gg"] = pd.to_datetime(q["data"], errors="coerce")
    q = q[q["gg"].notna()]
    q = q[(pd.Timestamp(oggi) - q["gg"]).dt.days <= giorni]
    righe = []
    for (d, pt), g in q.groupby(["data", "partita"]):
        g = g.sort_values("rk")
        if len(g) < 2:
            continue
        a, z = g.iloc[0], g.iloc[-1]
        if a["mercato"] != z["mercato"] or a["esito"] != z["esito"]:
            continue          # il pronostico e' cambiato: non e' lo stesso "acquisto"
        try:
            qa, qz = float(a["quota"]), float(z["quota"])
        except Exception:
            continue
        if qa <= 1.01 or qz <= 1.01:
            continue
        # CLV in punti percentuali di probabilita' implicita.
        # ATTENZIONE AL SEGNO (errore trovato dal test del 4/12): se la quota
        # SCENDE (qz < qa) il mercato si e' mosso verso di noi e il CLV deve
        # uscire POSITIVO. Quindi "probabilita' di chiusura MENO quella presa":
        #     (1/qz - 1/qa)
        # La versione invertita faceva risultare negativo un CLV positivo e il
        # test l'ha smascherato: 8 quote su 12 scendevano, media negativa.
        clv = (1.0 / qz - 1.0 / qa) * 100.0
        righe.append({"data": str(d), "partita": str(pt), "quota_apertura": round(qa, 3),
                      "quota_finale": round(qz, 3), "clv_pp": round(clv, 2),
                      "n_rilevazioni": int(len(g))})
    if len(righe) < 8:
        return {"disponibile": False, "casi": len(righe),
                "nota": "servono almeno 8 partite con piu' di una rilevazione prima del via"}
    t = pd.DataFrame(righe)
    rng = np.random.default_rng(41)
    v = t["clv_pp"].values
    boot = [v[rng.integers(0, len(v), len(v))].mean() for _ in range(2000)]
    return {
        "disponibile": True,
        "casi": int(len(t)),
        "clv_medio_pp": round(float(v.mean()), 2),
        "clv_ic95": [round(float(np.percentile(boot, 2.5)), 2),
                     round(float(np.percentile(boot, 97.5)), 2)],
        # positivo = il mercato si e' mosso verso di noi, cioe' avevamo ragione
        "quota_scesa_pct": round(float((t["quota_finale"] < t["quota_apertura"]).mean() * 100), 1),
        "n_rilevazioni_medie": round(float(t["n_rilevazioni"].mean()), 2),
        "dal": str(t["data"].min()), "al": str(t["data"].max()),
        "definizione": "quota di apertura vs ULTIMA quota vista prima del via "
                       "(non la chiusura ufficiale del mercato)",
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=None, help="data ISO per i pronostici (default: tutte le partite del forecast)")
    ap.add_argument("--bilancio", action="store_true", help="aggiorna solo il bilancio")
    ap.add_argument("--giorni", type=int, default=7, help="quanti giorni indietro verificare")
    a = ap.parse_args()

    if a.bilancio:
        aggiorna_bilancio(a.giorni)
        return 0

    df = costruisci_pronostici()
    if df is None:
        return 1
    if a.date:
        df = df[df["data"] == a.date]
    if df.empty:
        print("ℹ️ nessun pronostico: forecast_multi.csv non copre le date richieste")
        return 0
    salva_pronostici(df)

    print(f"\n🎯 PRONOSTICI (il piu' probabile per partita, tutti i mercati):")
    top = df.sort_values("prob_pct", ascending=False).head(10)
    for _, r in top.iterrows():
        print(f"   {r['data']} {r['partita'][:34]:34s} → {r['mercato']:9s} {r['esito']:10s} "
              f"{r['prob_pct']:5.1f}%  (margine +{r['margine_pp']:.1f}pp)")
    print(f"\n   distribuzione per mercato: {df['mercato'].value_counts().to_dict()}")
    print(f"   probabilità media: {df['prob_pct'].mean():.1f}%")

    aggiorna_bilancio(a.giorni)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

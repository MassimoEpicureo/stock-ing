#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Stock-Ing — données quotidiennes du CAC 40 (sans clé API)
=========================================================
Sources :
  1. filings.xbrl.org — rapports annuels officiels au format européen ESEF (l'équivalent des 10-K
     de la SEC), convertis au format lu par build.py : MÊMES formules et MÊMES seuils que les États-Unis.
  2. Yahoo Finance — cours de clôture, nombre d'actions, et champs absents de l'ESEF.
  2 bis. Google Finance (feuille Google « Stock-Ing - secours », lisible par lien) — secours des cours et du
     nombre d'actions si Yahoo ne répond pas, et contrôle croisé des cours le reste du temps.
  Comptes : rapport officiel > Yahoo > dernière version mémorisée (comptes.json).
  3. GLEIF — identifiant LEI à partir du code ISIN. BCE — change EUR/USD.
Composition de l'indice : cac40.json (à la racine). Seuils : criteria.json.

Sortie : out/screen.json, out/meta.json, out/comptes.json (mémoire des rapports déjà lus).
Trop de données manquantes -> code 1 : la version en ligne n'est pas remplacée.

  python pipeline/cac40.py            construit les données
  python pipeline/cac40.py expected   dernière séance de Paris close (AAAA-MM-JJ)
"""
import csv, io, json, os, re, sys, time
from datetime import date, datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import nyse

PARIS = ZoneInfo("Europe/Paris")
MIN_PRICES, MIN_FUND = 0.9, 0.85          # part minimale des 40 sociétés avec cours / avec comptes
MAX_FY_AGE = 550                          # jours : au-delà, les comptes sont considérés comme périmés

# ------------------------------------------------------------------ Calendrier Euronext Paris
def is_trading_day(d):
    e = nyse._easter(d.year)
    closed = {date(d.year, 1, 1), e - timedelta(days=2), e + timedelta(days=1), date(d.year, 5, 1),
              date(d.year, 12, 25), date(d.year, 12, 26)}
    return d.weekday() < 5 and d not in closed

def last_completed_session(now=None):
    now = (now or datetime.now(timezone.utc)).astimezone(PARIS)
    d = now.date()
    if not (is_trading_day(d) and now.time() >= dtime(18, 0)):
        d -= timedelta(days=1)
        while not is_trading_day(d): d -= timedelta(days=1)
    return d

if __name__ == "__main__" and sys.argv[1:] == ["expected"]:
    print(last_completed_session()); sys.exit(0)

import build as B                          # formules, critères et outils réseau du calcul américain
import metadata

log = B.log
# Balises IFRS propres aux rapports européens (ajoutées ici seulement : le calcul américain ne change pas).
B.CONCEPTS["capex"].append(("ifrs-full", "PurchaseOfPropertyPlantAndEquipmentIntangibleAssetsOtherThanGoodwill"
                                         "InvestmentPropertyAndOtherNoncurrentAssets"))
WANTED = {c for lst in B.CONCEPTS.values() for tax, c in lst if tax == "ifrs-full"}
FXO = "https://filings.xbrl.org"

# ------------------------------------------------------------------ 1. Rapports annuels ESEF
def find_lei(isin):
    j = B.get(f"https://api.gleif.org/api/v1/lei-records?filter%5Bisin%5D={isin}", timeout=(10, 30)).json()
    leis = {x["id"] for x in j.get("data") or []}
    return leis.pop() if len(leis) == 1 else None

def refresh_index(store, leis):
    """Liste des rapports disponibles, par année de clôture (téléchargée seulement si elle a changé)."""
    idx = store.setdefault("index", {})
    key = ",".join(sorted(leis))
    for y in range(2020, date.today().year + 1):
        old = idx.get(str(y)) or {}
        hdr = {"User-Agent": B.SEC_UA}
        if old.get("leis") == key and old.get("modified"): hdr["If-Modified-Since"] = old["modified"]
        try:
            r = B.requests.get(f"{FXO}/indexes/filings-{y}.json", headers=hdr, timeout=(10, 120))
            if r.status_code in (304, 404): continue
            r.raise_for_status()
            j = r.json()
        except Exception as e:
            log(f"  ! Liste des rapports {y} indisponible ({e}) : version mémorisée conservée"); continue
        ent = {i["id"]: (i.get("attributes") or {}).get("identifier") for i in j.get("included") or [] if i.get("type") == "entity"}
        found = {}
        for x in j.get("data") or []:
            a = x.get("attributes") or {}
            rel = (((x.get("relationships") or {}).get("entity") or {}).get("data") or {}).get("id")
            lei = ent.get(rel) or str(a.get("fxo_id") or "")[:20]
            if lei not in leis or not a.get("json_url") or not a.get("period_end"): continue
            found.setdefault(lei, []).append({"id": str(a.get("fxo_id") or x["id"]), "end": a["period_end"], "url": a["json_url"],
                                              "filed": str(a.get("published") or a.get("processed") or a.get("date_added") or "")[:10]})
        idx[str(y)] = {"leis": key, "modified": r.headers.get("Last-Modified"), "filings": found}

def esef_facts(doc):
    """xBRL-JSON -> [balise, unité, début, fin, valeur] : chiffres consolidés sans ventilation uniquement."""
    out = []
    for f in (doc.get("facts") or {}).values():
        dim = f.get("dimensions") or {}
        if set(dim) - {"concept", "entity", "period", "unit", "language"}: continue     # segment, retraitement…
        tax, _, concept = str(dim.get("concept", "")).partition(":")
        if tax != "ifrs-full" or concept not in WANTED: continue
        try: val = float(f.get("value"))
        except (TypeError, ValueError): continue
        unit = re.sub(r"\b(iso4217|xbrli):", "", str(dim.get("unit") or ""))
        def day(s, end):                    # une clôture au 31/12 est notée « 1er janvier 00:00 »
            d = datetime.fromisoformat(s.replace("Z", ""))
            if end and "T" in s and d.time() == dtime(0): d -= timedelta(days=1)
            return d.date().isoformat()
        a, _, b = str(dim.get("period", "")).partition("/")
        try: start, stop = (day(a, False), day(b, True)) if b else (None, day(a, True))
        except ValueError: continue
        out.append([concept, unit, start, stop, val])
    return out

def load_esef(store, lei):
    """Rapports de la société au format « companyfacts » de la SEC ; un rapport déjà lu n'est pas retéléchargé."""
    filings = {}
    for y in store.get("index", {}).values():
        for x in (y.get("filings") or {}).get(lei) or []:
            cur = filings.get(x["end"])      # un seul rapport par exercice : le plus récemment publié
            if cur is None or (x["filed"], x["id"]) > (cur["filed"], cur["id"]): filings[x["end"]] = x
    mem = store.setdefault("rapports", {}).setdefault(lei, {})
    facts = {}
    for end, x in sorted(filings.items()):
        if (mem.get(end) or {}).get("id") != x["id"]:
            try:
                url = x["url"] if x["url"].startswith("http") else FXO + x["url"]
                if not url.startswith(FXO + "/"): raise ValueError("adresse inattendue")
                mem[end] = {"id": x["id"], "facts": esef_facts(B.get(url, timeout=(10, 120)).json())}
                time.sleep(0.3)
            except Exception as e: log(f"  ! rapport {x['id']} illisible : {str(e)[:150]}")
        for c, unit, a, b, v in (mem.get(end) or {}).get("facts") or []:
            facts.setdefault(c, {"units": {}})["units"].setdefault(unit, []).append(
                {"start": a, "end": b, "val": v, "form": "20-F", "filed": x["filed"] or end})
    return {"ifrs-full": facts} if facts else {}

# ------------------------------------------------------------------ 2. Yahoo Finance
YF = {"revenue": "TotalRevenue", "net_income": "NetIncome", "op_income": "OperatingIncome", "cfo": "OperatingCashFlow",
      "capex": "CapitalExpenditure", "dividends": "CashDividendsPaid", "eps": "DilutedEPS", "shares": "DilutedAverageShares",
      "assets": "TotalAssets", "assets_cur": "CurrentAssets", "liab_cur": "CurrentLiabilities", "equity": "StockholdersEquity",
      "cash": "CashCashEquivalentsAndShortTermInvestments", "debt": "TotalDebt", "_lease": "CapitalLeaseObligations"}

def yahoo_close(sym, session):
    r = B.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=1d&range=5d", ua=B.BROWSER_UA, timeout=(10, 30))
    res = r.json()["chart"]["result"][0]
    pairs = [(datetime.fromtimestamp(t, PARIS).date(), c)
             for t, c in zip(res.get("timestamp") or [], res["indicators"]["quote"][0].get("close") or []) if c]
    pairs = [p for p in pairs if p[0] <= session]
    if not pairs: return None
    return {"date": pairs[-1][0].isoformat(), "price": float(pairs[-1][1]), "currency": res["meta"].get("currency"), "source": "Yahoo Finance"}

def yahoo_accounts(sym):
    """{'years': {exercice: {champ: valeur}}, 'shares': [date, n]} ; les comptes gardent leur devise."""
    types = ["annual" + v for v in YF.values()] + ["quarterlyOrdinarySharesNumber", "annualOrdinarySharesNumber"]
    r = B.get(f"https://query1.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/{sym}?type={','.join(types)}"
              f"&period1=1400000000&period2={int(time.time())}", ua=B.BROWSER_UA, timeout=(10, 30))
    years, shares, inv = {}, None, {"annual" + v: k for k, v in YF.items()}
    for x in r.json()["timeseries"]["result"]:
        t = x["meta"]["type"][0]
        for v in x.get(t) or []:
            if not v or (v.get("reportedValue") or {}).get("raw") is None: continue
            end, raw = v["asOfDate"], float(v["reportedValue"]["raw"])
            if t.endswith("OrdinarySharesNumber"):
                if raw > 0 and (shares is None or end > shares[0]): shares = [end, raw]
                continue
            y = years.setdefault(str(B.fy_of(B.pdate(end))), {"end": end})
            y[inv[t]] = raw
            if inv[t] in ("revenue", "net_income", "assets"): y["cur"] = v.get("currencyCode")
    for y in years.values():                # définition du site : dette hors loyers
        if y.get("debt") is not None: y["debt"] -= y.get("_lease") or 0
        if y.get("dividends") is not None: y["dividends"] = abs(y["dividends"])
    return {"years": years, "shares": shares}

# ------------------------------------------------------------------ 2 bis. Google Finance (secours)
def google_quotes(sheet_id, session):
    """{ticker: {price, date, currency, shares}} pour la séance demandée ; un cours d'une autre séance est ignoré."""
    txt = B.get(f"https://docs.google.com/spreadsheets/d/{sheet_id}/gviz/tq?tqx=out:csv&headers=1", ua=B.BROWSER_UA, timeout=(10, 30)).text
    if not txt.lstrip().startswith('"ticker"'): raise RuntimeError("feuille Google illisible (partage par lien désactivé ?)")
    def num(s):
        s = re.sub(r"[\s\u00a0\u202f]", "", s or "")
        if "," in s: s = s.replace(".", "").replace(",", ".")      # feuille en format français
        try: return float(s)
        except ValueError: return None
    nxt = session + timedelta(days=1)
    while not is_trading_day(nxt): nxt += timedelta(days=1)
    out = {}
    for x in csv.DictReader(io.StringIO(txt)):
        day = (x.get("date") or "")[:10]
        # Séance suivante déjà commencée : la clôture voulue est celle « de la veille ».
        p = num(x.get("cours")) if day == session.isoformat() else num(x.get("cloture_veille")) if day == nxt.isoformat() else None
        if not p or p <= 0: continue
        sh, cap, last = num(x.get("actions")), num(x.get("capitalisation")), num(x.get("cours"))
        out[x["ticker"]] = {"price": p, "date": session.isoformat(), "currency": x.get("devise"), "source": "Google Finance",
                            "shares": sh or (cap / last if cap and last else None)}
    return out

# ------------------------------------------------------------------ 3. Fusion ESEF + Yahoo
FIELDS = ["revenue", "net_income", "op_income", "cfo", "capex", "dividends", "eps", "shares",
          "assets", "assets_cur", "liab_cur", "equity", "cash", "debt"]

def merge(facts, ya):
    """Le rapport officiel prime ; Yahoo ne remplit que les trous, et chaque champ complété est tracé."""
    f = B.fundamentals(facts) if facts else None
    H = f["hist"] if f else {}
    cur = f["currency"] if f else None
    yy = {int(k): v for k, v in (ya or {}).get("years", {}).items()}
    if f:                                    # dette ESEF retenue seulement si part courante ET non courante connues
        lt, ct = B.series(facts, "debt_lt"), B.series(facts, "debt_cur")
        for y, h in H.items():
            h["_debt_partielle"] = not (y in lt and y in ct)
            h["_official"] = {k: h.get(k) for k in ("revenue", "net_income")}
    else:
        ok = [y for y in yy.values() if y.get("cur")]
        if not ok: return None
        cur = max(ok, key=lambda y: y["end"])["cur"]
    filled = {}
    last = max([*H, *(y for y, v in yy.items() if v.get("revenue") and v.get("net_income") is not None)], default=None)
    if last is None: return None
    for y, v in yy.items():
        if v.get("cur") != cur or y > last or y <= last - 11: continue
        new = y not in H
        if new:
            if not v.get("revenue") or v.get("net_income") is None: continue
            H[y] = {"end": v["end"], **{k: None for k in FIELDS}, "_debt_partielle": True, "_official": {}}
        h, got = H[y], []
        for k in FIELDS:
            if v.get(k) is None: continue
            if h.get(k) is None or (k == "debt" and h["_debt_partielle"]):
                h[k] = v[k]; got.append(k)
                if k == "debt": h["_debt_partielle"] = False
        filled[y] = "tout" if new else got
    ecarts = []
    for y, h in H.items():
        # Sans investissements connus, pas de FCF (on n'affiche pas le flux d'exploitation à sa place).
        h["fcf"] = h["cfo"] - abs(h["capex"]) if h["cfo"] is not None and h["capex"] is not None else None
        if h["_debt_partielle"]: h["debt"] = None
        # Nombre d'actions diluées non publié : résultat net / BPA dilué (même règle que build.py).
        if not h["shares"] and h["eps"] and h["net_income"] and h["eps"] * h["net_income"] > 0:
            h["shares"] = h["net_income"] / h["eps"]
        if y == last:
            for k, lib in (("revenue", "chiffre d'affaires"), ("net_income", "résultat net")):
                a, b = h["_official"].get(k), (yy.get(y) or {}).get(k)
                if a and b and yy[y].get("cur") == cur and abs(b / a - 1) > 0.10:
                    ecarts.append(f"{lib} FY{y} : rapport officiel {a/1e9:.2f} Md, Yahoo {b/1e9:.2f} Md (officiel retenu)")
        for k in ("_debt_partielle", "_official"): h.pop(k)
    if (date.today() - B.pdate(H[last]["end"])).days > MAX_FY_AGE: return None
    out = {**(f or {}), "currency": cur, "last_fy": last, "hist": H}
    return out, filled, ecarts

def metrics(f, price, mcap):
    """Ratios de build.compute(). Cours et capitalisation sont déjà dans la devise des comptes : compute()
    ne valorise que les comptes notés USD, on neutralise donc cette étiquette."""
    r = B.compute({**f, "currency": "USD"}, price, mcap)
    h = f["hist"][f["last_fy"]]
    if h["dividends"] is None:               # donnée absente ≠ « pas de dividende »
        r["has_dividend"] = None; r.pop("payout", None)
    if h["debt"] is None:
        for k in ("net_debt", "net_debt_fcf"): r.pop(k, None)
    return r

# ------------------------------------------------------------------ 4. Fiches (logo, description)
def add_meta(store, rows):
    mem = store.setdefault("fiches", {})
    limit = (date.today() - timedelta(days=30)).isoformat()
    todo = [x["isin"] for x in rows if (mem.get(x["isin"]) or {}).get("fetched", "") < limit]
    found = metadata._sparql(isins=todo) if todo else {}
    for i in todo:
        m = found.get(i)
        if not m: continue
        d = (metadata._summary("fr", m["wp_fr"]) if m.get("wp_fr") else None) or \
            (metadata._summary("en", m["wp_en"]) if m.get("wp_en") else None)
        mem[i] = {k: m.get(k) for k in ("founded", "country", "hq_country", "website", "logo") if m.get(k)}
        if d: mem[i]["desc"] = d
        mem[i]["fetched"] = date.today().isoformat()
    for x in rows: x["meta"] = {k: v for k, v in (mem.get(x["isin"]) or {}).items() if k != "fetched"}

# ------------------------------------------------------------------ 5. Calcul
def main():
    cfg = json.load(open(os.path.join(B.ROOT, "cac40.json"), encoding="utf-8"))
    comp, errors, missing = cfg["societes"], [], {}
    try: store = json.load(open(os.environ.get("PREV_COMPTES", ""), encoding="utf-8"))
    except Exception: store = {}
    session = last_completed_session()
    log(f"CAC 40 : {len(comp)} sociétés · dernière séance close à Paris : {session}")

    leis = store.setdefault("lei", {})
    for c in comp:
        if leis.get(c["isin"]): continue
        try: leis[c["isin"]] = find_lei(c["isin"])
        except Exception as e: log(f"  ! LEI de {c['name']} : {str(e)[:150]}")
    refresh_index(store, {leis[c["isin"]] for c in comp if leis.get(c["isin"])})

    fx = None
    try:
        xml = B.get("https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml", ua="Mozilla/5.0 Stock-Ing", timeout=(10, 30)).text
        u, d = re.search(r"currency=['\"]USD['\"]\s+rate=['\"]([\d.]+)", xml), re.search(r"time=['\"]([\d-]+)", xml)
        fx = store["fx"] = {"usd_per_eur": float(u.group(1)), "date": d.group(1), "source": "BCE (taux de référence)"}
    except Exception as e:
        fx = store.get("fx"); log(f"  ! Taux BCE indisponible ({str(e)[:100]}) : dernier taux connu {fx}")

    goo = {}
    try: goo = google_quotes(cfg["secours_google"], session); log(f"Google Finance (secours et contrôle) : {len(goo)} cours")
    except Exception as e: log(f"  ! Google Finance indisponible : {str(e)[:150]}")

    rows, n_px, n_fund, n_secours, yahoo_mem = [], 0, 0, 0, store.setdefault("yahoo", {})
    for c in comp:
        t = c["ticker"]
        try: px = yahoo_close(t, session)
        except Exception as e: px = None; log(f"  ! cours {t} : {str(e)[:150]}")
        g = goo.get(t)
        px_gap = None
        if not px or px["date"] != session.isoformat() or px["currency"] != "EUR":
            if g: px = g; n_secours += 1
        elif g and abs(g["price"] / px["price"] - 1) > 0.03:
            px_gap = f"cours contradictoires : Yahoo {px['price']:.2f} €, Google {g['price']:.2f} € (Yahoo retenu)"
        try:
            ya = yahoo_accounts(t)
            if ya["years"]: yahoo_mem[t] = {**ya, "lu_le": date.today().isoformat()}
        except Exception as e: log(f"  ! comptes Yahoo {t} : {str(e)[:150]} (version mémorisée utilisée si elle existe)")
        ya = yahoo_mem.get(t)
        time.sleep(0.4)
        lei = leis.get(c["isin"])
        res = merge(load_esef(store, lei) if lei else {}, ya)
        n_fund += res is not None
        if not px or px["date"] != session.isoformat() or px["currency"] != "EUR":
            missing[t] = f"pas de cours en euros pour la séance du {session} ({px})"; log(f"  - {t} : {missing[t]}"); continue
        n_px += 1
        if not res: missing[t] = "comptes annuels introuvables"; log(f"  - {t} : {missing[t]}"); continue
        f, filled, ecarts = res
        rate = 1.0 if f["currency"] == "EUR" else fx["usd_per_eur"] if (f["currency"] == "USD" and fx) else None
        sh, h = (ya or {}).get("shares"), f["hist"][f["last_fy"]]
        if sh: n, note = sh[1], f"{sh[1]/1e6:,.1f} M d'actions au {sh[0]} (Yahoo)".replace(",", " ")
        elif g and g["shares"]: n, note = g["shares"], f"{g['shares']/1e6:.1f} M d'actions (Google Finance)"
        elif h["shares"]: n, note = h["shares"], f"actions diluées moyennes FY{f['last_fy']}"
        else: missing[t] = "nombre d'actions introuvable"; log(f"  - {t} : {missing[t]}"); continue
        mcap = px["price"] * n
        r = metrics(f, px["price"] * rate if rate else None, mcap * rate if rate else None)
        ev = B.evaluate(r)
        flags = [px_gap] if px_gap else []
        if ecarts: flags.append("sources contradictoires — " + " ; ".join(ecarts))
        if r.get("split_factor"): flags.append(f"nombre d'actions très différent du dernier rapport (facteur {r['split_factor']}) : vérifier PER et P/FCF")
        if str(r.get("valuation_note", "")).startswith("valorisation incohérente"): flags.append(r["valuation_note"])
        if not rate: flags.append(f"comptes en {f['currency']} : ratios de prix non calculés")
        if c["fin"]: flags.append("banque ou assurance : ROCE, current ratio, dette nette et FCF n'ont pas de sens ici")
        official = sorted(y for y in f["hist"] if filled.get(y) != "tout")
        rows.append({
            "ticker": t, "isin": c["isin"], "lei": lei, "cik": None, "name": c["name"], "exchange": "Euronext Paris" if t.endswith(".PA") else "Euronext Amsterdam (aussi cotée à Paris)",
            "sp500": False, "sector": c["sector"], "industry": c["industry"], "country": "", "sector_src": None, "fin_sic": c["fin"] or None,
            "price": B.r2(px["price"]), "price_currency": "EUR", "price_date": px["date"], "price_source": px["source"],
            "mcap_bn": B.r2(mcap / 1e9, 1), "mcap_source": "yahoo" if sh else "google" if g and g["shares"] else "esef", "mcap_note": note,
            "currency": f["currency"], "last_fy": f["last_fy"], "last_fy_end": h["end"],
            "metrics": {k: (B.r2(v) if isinstance(v, float) else v) for k, v in r.items() if k != "mcap_calc" and not k.startswith("_")},
            "quality_fails": ev["quality"]["fails"], "quality_missing": ev["quality"]["missing"], "price_fails": ev["price"]["fails"],
            "checks": {**ev["quality"]["checks"], **ev["price"]["checks"]}, "lists": ev["lists"], "flag": " · ".join(flags) or None,
            "accounts_src": {"officiel": official, "yahoo": sorted(y for y, v in filled.items() if v == "tout"),
                             "complete": {str(y): v for y, v in filled.items() if v and v != "tout"}},
            "hist": {str(y): {k: (B.r2(v, 0) if isinstance(v, float) and abs(v) > 1000 else B.r2(v, 3) if isinstance(v, float) else v)
                              for k, v in f["hist"][y].items()} for y in sorted(f["hist"])}})
    try: add_meta(store, rows)
    except Exception as e:
        log(f"  ! Descriptions indisponibles ({str(e)[:150]})")
        for x in rows: x.setdefault("meta", {})

    cov_p, cov_f = n_px / len(comp), n_fund / len(comp)
    n_off = sum(1 for x in rows if x["last_fy"] in x["accounts_src"]["officiel"])
    log(f"Couverture : cours {cov_p:.0%} · comptes {cov_f:.0%} · dernier exercice tiré du rapport officiel : {n_off}/{len(rows)}")
    if cov_p < MIN_PRICES: errors.append(f"CAC 40 : cours de la séance du {session} pour {n_px} sociétés sur {len(comp)} seulement")
    if cov_f < MIN_FUND: errors.append(f"CAC 40 : comptes annuels lisibles pour {n_fund} sociétés sur {len(comp)} seulement")
    rows.sort(key=lambda x: (x["quality_fails"] + x["price_fails"], -(x["mcap_bn"] or 0)))
    meta = {"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "session_date": session.isoformat(),
            "n": len(rows), "lists": {L: sum(L in x["lists"] for x in rows) for L in "ABCD"},
            "coverage": {"prices": round(cov_p, 3), "fundamentals": round(cov_f, 3)}, "official_last_fy": n_off, "secours": {"source": "Google Finance", "n": n_secours},
            "skipped": {"total": len(missing), "motifs": missing}, "composition": {k: v for k, v in cfg.items() if k not in ("societes", "_doc")},
            "sources": ["filings.xbrl.org (rapports ESEF)", "Yahoo Finance", "Google Finance (secours)", "GLEIF", "BCE", "Wikidata / Wikipédia"],
            "criteria_version": B.CRIT["version"], "fx": fx, "errors": errors, "log": B.LOG[-80:]}
    for name, obj in (("screen", {"meta": meta, "rows": rows}), ("meta", meta), ("comptes", store)):
        json.dump(obj, open(os.path.join(B.OUT, name + ".json"), "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    log(f"Listes : {meta['lists']}")
    if errors:
        open(os.path.join(B.OUT, "errors.txt"), "w", encoding="utf-8").write("\n".join(errors))
        log("ERREURS : " + " | ".join(errors)); sys.exit(1)

if __name__ == "__main__":
    main()

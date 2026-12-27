#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Stock-Ing — interface UE : données quotidiennes d'Euronext Paris (sans clé API)
===============================================================================
  Univers  : data.gouv.fr « Liste des sociétés cotées sur la place de Paris » + les 40 du CAC 40 (ue.json).
  Tickers  : Yahoo Finance, à partir du code ISIN (mémorisés), avec le secteur.
  Cours    : Yahoo Finance > Google Finance (feuille Google lisible par lien, aussi contrôle croisé).
  Comptes  : rapport annuel officiel ESEF (filings.xbrl.org) > Yahoo > dernière version mémorisée.
  Mêmes formules (build.py) et mêmes seuils (criteria.json) que les États-Unis.

Sortie : out/screen.json, out/meta.json, out/comptes.json (mémoire : tickers, rapports déjà lus, fiches).
Le premier passage est long (un millier de rapports) : il s'arrête de lui-même au bout de BUDGET_MIN minutes
et reprend au passage suivant. Trop de données manquantes -> code 1 : la version en ligne n'est pas remplacée.

  python pipeline/ue.py            construit les données
  python pipeline/ue.py expected   dernière séance de Paris close (AAAA-MM-JJ)
"""
import csv, io, json, os, re, sys, time
from datetime import date, datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import nyse

PARIS = ZoneInfo("Europe/Paris")
MIN_PRICES, MIN_FUND, MIN_FUND_CAC = 0.9, 0.75, 0.85   # parts minimales : cours, comptes, comptes du CAC 40
MAX_DROP = 0.1                            # baisse maximale du nombre de sociétés publiées d'un passage à l'autre
BUDGET_MIN = float(os.environ.get("BUDGET_MIN", 75))
YAHOO_DAYS, LIST_DAYS = 7, 7              # âge maximal des comptes Yahoo et de la liste avant relecture
ILLIQUID_EUR = 100_000                    # échanges médians par jour sous lesquels une action est signalée
T0 = time.time()
def time_left(): return time.time() - T0 < BUDGET_MIN * 60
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
def load_universe(cfg, store):
    """Sociétés du marché réglementé de Paris. La dernière liste lue sert de secours."""
    mem = store.setdefault("univers", {})
    if (mem.get("lu_le") or "") < (date.today() - timedelta(days=LIST_DAYS)).isoformat():
        try:
            txt = B.get(cfg["univers"], timeout=(10, 60)).content.decode("utf-8-sig")
            rd = csv.DictReader(io.StringIO(txt), delimiter=";" if txt.split("\n", 1)[0].count(";") > 5 else ",")
            if not {"isin_principal", "lei", "mic", "denomination"} <= set(rd.fieldnames or []): raise RuntimeError("colonnes inattendues")
            L = [{"isin": x["isin_principal"], "lei": x["lei"] or None, "mic": x["mic"],
                  "name": re.sub(r"/.*$", "", x["denomination"] or x.get("nom_boursier") or "").strip(),
                  "sbf120": str(x.get("sbf120")).lower() == "true", "actions": x.get("nb_actions") or None,
                  "actions_date": x.get("date_nb_actions") or None, "rapport": x.get("amf_rapport_annuel_url") or None,
                  "pays": x.get("pays_emetteur") or None} for x in rd if x["isin_principal"]]
            if sum(x["mic"] == "XPAR" for x in L) < 200: raise RuntimeError(f"liste trop courte ({len(L)} lignes)")
            mem.update(lu_le=date.today().isoformat(), societes=L)
        except Exception as e: log(f"  ! Liste data.gouv.fr indisponible ({str(e)[:150]}) : dernière liste connue utilisée")
    cac = {c["isin"]: c for c in cfg["societes"]}
    out = {x["isin"]: dict(x) for x in mem.get("societes") or [] if x["mic"] in cfg["marches"] or x["isin"] in cac}
    for i, c in cac.items(): out[i] = {**out.get(i, {"lei": None}), **c, "cac40": True}
    return list(out.values())

# Secteurs Yahoo -> les 12 libellés du site
SECT = {"Technology": "Technology", "Communication Services": "Telecommunications", "Healthcare": "Health Care", "Real Estate": "Real Estate",
        "Financial Services": "Finance", "Financial": "Finance", "Consumer Cyclical": "Consumer Discretionary", "Consumer Defensive": "Consumer Staples",
        "Industrials": "Industrials", "Basic Materials": "Basic Materials", "Energy": "Energy", "Utilities": "Utilities"}

def resolve(c, store):
    """Ticker Yahoo et secteur d'après l'ISIN (mémorisés ; un échec est retenté chaque semaine)."""
    mem = store.setdefault("tickers", {}); m = mem.get(c["isin"]) or {}
    old = (m.get("lu_le") or "") < (date.today() - timedelta(days=YAHOO_DAYS)).isoformat()
    if not c.get("ticker") and not m.get("ticker") and old:
        try:
            q = B.get(f"https://query2.finance.yahoo.com/v1/finance/search?q={c['isin']}&quotesCount=6&newsCount=0", ua=B.BROWSER_UA, timeout=(10, 30)).json().get("quotes") or []
            q = [x for x in q if x.get("quoteType") == "EQUITY"]
            hit = next((x for x in q if str(x.get("symbol")).endswith(".PA")), None)
            m = mem[c["isin"]] = {"ticker": hit["symbol"], "sector": hit.get("sector"), "industry": hit.get("industry"), "name": hit.get("longname") or hit.get("shortname"),
                                  "lu_le": date.today().isoformat()} if hit else {"lu_le": date.today().isoformat()}
            time.sleep(0.4)
        except Exception as e: log(f"  ! ticker de {c['name']} : {str(e)[:120]}")
    c["ticker"] = c.get("ticker") or m.get("ticker")
    if not c.get("cac40"):
        ind = m.get("industry") or ""
        c.update(name=m.get("name") or c["name"], sector=SECT.get(m.get("sector"), ""), industry=ind,
                 fin=bool(re.match(r"(Banks|Insurance)", ind)) and "Broker" not in ind)
    return c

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
    # Chaque rapport contient aussi l'exercice précédent : du plus récent au plus ancien, on ne télécharge
    # que ceux qui apportent un exercice absent (3 rapports suffisent pour 6 exercices).
    facts, seen = {}, set()
    for end, x in sorted(filings.items(), reverse=True):
        fy = B.fy_of(B.pdate(end))
        if (mem.get(end) or {}).get("id") != x["id"] and fy not in seen and time_left():
            try:
                url = x["url"] if x["url"].startswith("http") else FXO + x["url"]
                if not url.startswith(FXO + "/"): raise ValueError("adresse inattendue")
                mem[end] = {"id": x["id"], "facts": esef_facts(B.get(url, timeout=(10, 120)).json())}
                time.sleep(0.3)
            except Exception as e: log(f"  ! rapport {x['id']} illisible : {str(e)[:150]}")
        for c, unit, a, b, v in (mem.get(end) or {}).get("facts") or []:
            facts.setdefault(c, {"units": {}})["units"].setdefault(unit, []).append(
                {"start": a, "end": b, "val": v, "form": "20-F", "filed": x["filed"] or end})
            if c.startswith("ProfitLoss") and a and (B.pdate(b) - B.pdate(a)).days > 340: seen.add(B.fy_of(B.pdate(b)))
    return {"ifrs-full": facts} if facts else {}

# ------------------------------------------------------------------ 2. Yahoo Finance
YF = {"revenue": "TotalRevenue", "net_income": "NetIncome", "op_income": "OperatingIncome", "cfo": "OperatingCashFlow",
      "capex": "CapitalExpenditure", "dividends": "CashDividendsPaid", "eps": "DilutedEPS", "shares": "DilutedAverageShares",
      "assets": "TotalAssets", "assets_cur": "CurrentAssets", "liab_cur": "CurrentLiabilities", "equity": "StockholdersEquity",
      "cash": "CashCashEquivalentsAndShortTermInvestments", "debt": "TotalDebt", "_lease": "CapitalLeaseObligations"}

def yahoo_closes(tickers, session):
    """Clôtures par paquets de 20 (même service que le calcul américain) ; seule la séance demandée compte."""
    out = {}
    for i in range(0, len(tickers), 20):
        part = tickers[i:i + 20]
        try:
            j = B.get("https://query1.finance.yahoo.com/v8/finance/spark?interval=1d&range=5d&symbols=" + ",".join(part), ua=B.BROWSER_UA, timeout=(10, 30), tries=2).json()
        except Exception as e: log(f"  ! cours Yahoo, paquet {i} : {str(e)[:120]}"); continue
        for t in part:
            node = j.get(t) or {}
            for ts, c in zip(node.get("timestamp") or [], node.get("close") or []):
                if c and datetime.fromtimestamp(ts, PARIS).date() == session:
                    out[t] = {"price": float(c), "date": session.isoformat(), "source": "Yahoo Finance"}
        time.sleep(0.4)
    return out

def yahoo_market(sym):
    """Devise de cotation et montant médian échangé par jour (en devise) sur un mois."""
    res = B.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=1d&range=1mo", ua=B.BROWSER_UA, timeout=(10, 30)).json()["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    amt = sorted((c or 0) * (v or 0) for c, v in zip(q.get("close") or [], q.get("volume") or []))
    return {"devise": res["meta"].get("currency"), "echanges": round(amt[len(amt) // 2]) if len(amt) >= 10 else None}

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
    todo = [x["isin"] for x in rows if time_left() and (mem.get(x["isin"]) or {}).get("fetched", "") < limit]
    found = {}
    for i in range(0, len(todo), 100): found.update(metadata._sparql(isins=todo[i:i + 100]))
    for i in todo:
        m = found.get(i)
        if not m or not time_left(): continue
        d = (metadata._summary("fr", m["wp_fr"]) if m.get("wp_fr") else None) or \
            (metadata._summary("en", m["wp_en"]) if m.get("wp_en") else None)
        mem[i] = {k: m.get(k) for k in ("founded", "country", "hq_country", "website", "logo") if m.get(k)}
        if d: mem[i]["desc"] = d
        mem[i]["fetched"] = date.today().isoformat()
    for x in rows: x["meta"] = {k: v for k, v in (mem.get(x["isin"]) or {}).items() if k != "fetched"}

# ------------------------------------------------------------------ 5. Calcul
def main():
    cfg = json.load(open(os.path.join(B.ROOT, "ue.json"), encoding="utf-8"))
    errors, missing = [], {}
    try: store = json.load(open(os.environ.get("PREV_COMPTES", ""), encoding="utf-8"))
    except Exception: store = {}
    session, today = last_completed_session(), date.today().isoformat()
    comp = [resolve(c, store) for c in load_universe(cfg, store)]
    if len(comp) <= len(cfg["societes"]): errors.append("UE : liste des sociétés de Paris indisponible (CAC 40 seul)")
    for c in comp:
        if not c["ticker"]: missing[c["name"]] = "ticker introuvable"
    comp = sorted((c for c in comp if c["ticker"]), key=lambda c: not c.get("cac40"))     # CAC 40 lu en premier
    log(f"UE : {len(comp)} sociétés ({len(missing)} sans ticker) · dernière séance close à Paris : {session}")
    refresh_index(store, {c["lei"] for c in comp if c.get("lei")})

    try:
        xml = B.get("https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml", ua="Mozilla/5.0 Stock-Ing", timeout=(10, 30)).text
        rates = {k: float(v) for k, v in re.findall(r"currency=['\"]([A-Z]{3})['\"]\s+rate=['\"]([\d.]+)", xml)}
        store["fx"] = {"usd_per_eur": rates["USD"], "date": re.search(r"time=['\"]([\d-]+)", xml).group(1), "source": "BCE (taux de référence)", "taux": rates}
    except Exception as e: log(f"  ! Taux BCE indisponible ({str(e)[:100]}) : dernier taux connu utilisé")
    fx = store.get("fx") or {}
    rates = {**(fx.get("taux") or {}), "EUR": 1.0}

    try: yp = yahoo_closes([c["ticker"] for c in comp], session)
    except Exception as e: yp = {}; log(f"  ! Cours Yahoo indisponibles : {str(e)[:150]}")
    goo = {}
    try: goo = google_quotes(cfg["secours_google"], session)
    except Exception as e: log(f"  ! Google Finance indisponible : {str(e)[:150]}")
    log(f"Cours de la séance : Yahoo {len(yp)} · Google Finance (secours et contrôle) {len(goo)}")

    rows, n_px, n_fund, n_fund_cac, n_secours, yahoo_mem = [], 0, 0, 0, 0, store.setdefault("yahoo", {})
    # Les plus anciens relus d'abord (un septième des sociétés par jour), sans jamais dépasser le temps imparti.
    fails = 0
    for c in sorted(comp, key=lambda c: (not c.get("cac40"), (yahoo_mem.get(c["ticker"]) or {}).get("lu_le") or "")):
        t, old = c["ticker"], yahoo_mem.get(c["ticker"]) or {}
        if (old.get("lu_le") or "") >= (date.today() - timedelta(days=YAHOO_DAYS)).isoformat(): continue
        if not time_left() or fails >= 15: log("  ! relecture des comptes Yahoo interrompue : suite au prochain passage"); break
        try:
            ya, mk = yahoo_accounts(t), yahoo_market(t)
            yahoo_mem[t] = {**(ya if ya["years"] else {k: old.get(k) for k in ("years", "shares")}), **mk, "lu_le": today}; fails = 0
        except Exception as e: fails += 1; log(f"  ! comptes Yahoo {t} : {str(e)[:150]} (version mémorisée utilisée si elle existe)")
        time.sleep(0.4)

    for c in comp:
        t, lei = c["ticker"], c.get("lei")
        px, g, ya, flags = yp.get(t), goo.get(t), yahoo_mem.get(t) or {}, []
        if g and g["currency"] != "EUR": g = None
        if px and ya.get("devise") not in (None, "EUR"): px = None
        if not px:
            if g: px = g; n_secours += 1
        elif g and abs(g["price"] / px["price"] - 1) > 0.03:
            flags.append(f"cours contradictoires : Yahoo {px['price']:.2f} €, Google {g['price']:.2f} € (Yahoo retenu)")
        try: res = merge(load_esef(store, lei) if lei else {}, ya if ya.get("years") else None)
        except Exception as e: res = None; log(f"  ! comptes {t} : {type(e).__name__} {str(e)[:120]}")
        n_px += px is not None
        n_fund += res is not None; n_fund_cac += res is not None and bool(c.get("cac40"))
        if not px: missing[t] = "pas de cours en euros pour la séance"; continue
        if not res: missing[t] = "comptes annuels introuvables ou trop anciens"; continue
        f, filled, ecarts = res
        rate = rates.get(f["currency"])
        sh, h = ya.get("shares"), f["hist"][f["last_fy"]]
        n_pub = float(c["actions"]) if c.get("actions") and re.fullmatch(r"\d+(\.\d+)?", str(c["actions"])) else None
        if sh: n, note, src = sh[1], f"au {sh[0]} (Yahoo)", "yahoo"
        elif g and g["shares"]: n, note, src = g["shares"], "(Google Finance)", "google"
        elif n_pub: n, note, src = n_pub, f"au {c.get('actions_date')} (data.gouv.fr)", "datagouv"
        elif h["shares"]: n, note, src = h["shares"], f"diluées moyennes FY{f['last_fy']}", "esef"
        else: missing[t] = "nombre d'actions introuvable"; continue
        mcap = px["price"] * n
        r = metrics(f, px["price"] * rate if rate else None, mcap * rate if rate else None)
        ev = B.evaluate(r)
        if ecarts: flags.append("sources contradictoires — " + " ; ".join(ecarts))
        if r.get("split_factor"): flags.append(f"nombre d'actions très différent du dernier rapport (facteur {r['split_factor']}) : vérifier PER et P/FCF")
        if str(r.get("valuation_note", "")).startswith("valorisation incohérente"): flags.append(r["valuation_note"])
        if not rate: flags.append(f"comptes en {f['currency']} : ratios de prix non calculés")
        if c["fin"]: flags.append("banque ou assurance : ROCE, current ratio, dette nette et FCF n'ont pas de sens ici")
        if ya.get("echanges") is not None and ya["echanges"] < ILLIQUID_EUR:
            flags.append(f"peu liquide : environ {ya['echanges']/1000:.0f} k€ échangés par jour, revente difficile")
        rows.append({
            "ticker": t, "isin": c["isin"], "lei": lei, "cik": None, "name": c["name"], "exchange": "Euronext Paris",
            "sp500": False, "cac40": bool(c.get("cac40")), "sbf120": bool(c.get("sbf120")), "sector": c["sector"], "industry": c["industry"],
            "country": "", "sector_src": None, "fin_sic": c["fin"] or None, "rapport_url": c.get("rapport"),
            "price": B.r2(px["price"]), "price_currency": "EUR", "price_date": px["date"], "price_source": px["source"],
            "mcap_bn": B.r2(mcap / 1e9, 1 if mcap >= 1e9 else 3), "mcap_source": src, "mcap_note": f"{n/1e6:.1f} M d'actions {note}", "echanges_jour": ya.get("echanges"),
            "currency": f["currency"], "last_fy": f["last_fy"], "last_fy_end": h["end"],
            "metrics": {k: (B.r2(v) if isinstance(v, float) else v) for k, v in r.items() if k != "mcap_calc" and not k.startswith("_")},
            "quality_fails": ev["quality"]["fails"], "quality_missing": ev["quality"]["missing"], "price_fails": ev["price"]["fails"],
            "checks": {**ev["quality"]["checks"], **ev["price"]["checks"]}, "lists": ev["lists"], "flag": " · ".join(flags) or None,
            "accounts_src": {"officiel": sorted(y for y in f["hist"] if filled.get(y) != "tout"), "yahoo": sorted(y for y, v in filled.items() if v == "tout"),
                             "complete": {str(y): v for y, v in filled.items() if v and v != "tout"}},
            "hist": {str(y): {k: (B.r2(v, 0) if isinstance(v, float) and abs(v) > 1000 else B.r2(v, 3) if isinstance(v, float) else v)
                              for k, v in f["hist"][y].items()} for y in sorted(f["hist"])}})
    try: add_meta(store, rows)
    except Exception as e: log(f"  ! Descriptions indisponibles ({str(e)[:150]})")
    for x in rows: x.setdefault("meta", {})
    for k, v in missing.items(): log(f"  - {k} : {v}")

    nc = sum(bool(c.get("cac40")) for c in comp)
    cov_p, cov_f = n_px / max(1, len(comp)), n_fund / max(1, len(comp))
    n_off = sum(1 for x in rows if x["last_fy"] in x["accounts_src"]["officiel"])
    log(f"Couverture : cours {cov_p:.0%} · comptes {cov_f:.0%} (CAC 40 : {n_fund_cac}/{nc}) · dernier exercice tiré du rapport officiel : {n_off}/{len(rows)}")
    if cov_p < MIN_PRICES: errors.append(f"UE : cours de la séance du {session} pour {n_px} sociétés sur {len(comp)} seulement")
    if cov_f < MIN_FUND or n_fund_cac < MIN_FUND_CAC * nc: errors.append(f"UE : comptes annuels lisibles pour {n_fund} sociétés sur {len(comp)} (CAC 40 : {n_fund_cac}/{nc})")
    if len(rows) < (1 - MAX_DROP) * store.get("n_publie", 0): errors.append(f"UE : {len(rows)} sociétés contre {store['n_publie']} au passage précédent")
    if not errors: store["n_publie"] = len(rows)
    rows.sort(key=lambda x: (x["quality_fails"] + x["price_fails"], -(x["mcap_bn"] or 0)))
    motifs = {}
    for v in missing.values(): motifs[v] = motifs.get(v, 0) + 1
    meta = {"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "session_date": session.isoformat(),
            "n": len(rows), "lists": {L: sum(L in x["lists"] for x in rows) for L in "ABCD"},
            "coverage": {"prices": round(cov_p, 3), "fundamentals": round(cov_f, 3)}, "official_last_fy": n_off, "secours": {"source": "Google Finance", "n": n_secours},
            "skipped": {"total": len(missing), "par_motif": motifs, "motifs": missing},
            "composition": {k: v for k, v in cfg.items() if k not in ("societes", "_doc")},
            "sources": ["data.gouv.fr — Liste des sociétés cotées sur la place de Paris (TempoGéo, Licence Ouverte 2.0)", "filings.xbrl.org (rapports ESEF)",
                        "Yahoo Finance", "Google Finance (secours)", "BCE", "Wikidata / Wikipédia"],
            "criteria_version": B.CRIT["version"], "fx": {k: v for k, v in fx.items() if k != "taux"}, "errors": errors, "log": B.LOG[-80:]}
    for name, obj in (("screen", {"meta": meta, "rows": rows}), ("meta", meta), ("comptes", store)):
        json.dump(obj, open(os.path.join(B.OUT, name + ".json"), "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    log(f"Listes : {meta['lists']}")
    if errors:
        open(os.path.join(B.OUT, "errors.txt"), "w", encoding="utf-8").write("\n".join(errors))
        log("ERREURS : " + " | ".join(errors)); sys.exit(1)

if __name__ == "__main__":
    main()

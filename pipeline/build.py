#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Stock-Ing — construction quotidienne des données (sans Finnhub, sans clé API)
=============================================================================

Sources (toutes gratuites, sans inscription) :
  1. SEC EDGAR  — company_tickers_exchange.json : univers NYSE / Nasdaq (ticker -> CIK)
  2. SEC EDGAR  — companyfacts.zip : tous les chiffres XBRL des 10-K / 20-F (un seul téléchargement)
  3. Nasdaq.com — screener public : dernier cours + capitalisation de toutes les actions US
     (secours : Yahoo Finance « spark », par paquets de 20 tickers)
  4. GitHub datasets — composition du S&P 500 (étiquette)

Sortie : out/screen.json (une ligne par société) + out/meta.json
Les seuils viennent de criteria.json (source unique, aussi lue par le site).

Si les données sont trop incomplètes, le script s'arrête en erreur (code 1) :
le workflow ouvre alors une « issue » GitHub, qui vous est notifiée par e-mail.
"""

import csv, io, json, math, os, re, statistics, sys, time, zipfile
from datetime import date, datetime, timezone
import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import nyse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CRIT = json.load(open(os.path.join(ROOT, "criteria.json"), encoding="utf-8"))
OUT = os.path.join(ROOT, "out")
CACHE = os.environ.get("SEC_CACHE_DIR", os.path.join(ROOT, ".cache"))
os.makedirs(OUT, exist_ok=True); os.makedirs(CACHE, exist_ok=True)

# La SEC exige un User-Agent identifiant le demandeur (règle « fair access »).
SEC_UA = os.environ.get("SEC_USER_AGENT", "Stock-Ing screener MassimoEpicureo@users.noreply.github.com")
BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

TODAY = date.today()
DIAG = set(filter(None, (os.environ.get("DIAG_TICKERS") or "").split(",")))
LOG = []
def log(msg):
    print(msg, flush=True); LOG.append(msg)

# SEC « fair access » : 10 requêtes/s maximum par demandeur. On reste à ~6/s.
SEC_MIN_INTERVAL = 0.16
_sec_last = [0.0]

def get(url, ua=None, timeout=(10, 60), tries=3, **kw):
    """GET avec délai (connexion, lecture), reprise sur erreur réseau / 429 / 5xx, et cadence SEC."""
    ua = ua or SEC_UA
    is_sec = "sec.gov" in url.split("/")[2]
    last = None
    for i in range(tries):
        if is_sec:
            wait = SEC_MIN_INTERVAL - (time.time() - _sec_last[0])
            if wait > 0: time.sleep(wait)
            _sec_last[0] = time.time()
        try:
            r = requests.get(url, headers={"User-Agent": ua, "Accept-Encoding": "gzip, deflate",
                                           "Accept": "application/json, text/plain, */*"},
                             timeout=timeout, **kw)
            if r.status_code == 200:
                return r
            last = f"HTTP {r.status_code}"
            if r.status_code in (400, 401, 404, 410):
                break                                   # inutile de réessayer
            if r.status_code == 429 or (is_sec and r.status_code == 403):
                ra = r.headers.get("Retry-After", "")   # la SEC répond 403 quand la cadence est dépassée
                time.sleep(min(60, int(ra)) if ra.isdigit() else 10 * (i + 1))
                continue
        except Exception as e:
            last = str(e)
        if i < tries - 1:
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"{url} -> {last}")

def ny_date(ts):
    """Horodatage Unix -> date de séance à New York."""
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(nyse.NY).date()

def norm_ticker(t):
    return re.sub(r"[^A-Z0-9]", "", (t or "").upper())

# ============================================================ 1. UNIVERS SEC
def load_universe():
    d = get("https://www.sec.gov/files/company_tickers_exchange.json").json()
    f = d["fields"]; rows = [dict(zip(f, r)) for r in d["data"]]
    ex = set(CRIT["universe"]["exchanges"])
    out, seen = {}, set()
    # Tous les titres cotés d'une même société (CIK) : sert à repérer les sociétés à plusieurs
    # catégories d'actions, dont la capitalisation « cours × actions » est peu fiable.
    by_cik = {}
    all_ex = {}
    for r in rows:
        all_ex[r.get("exchange") or "(vide)"] = all_ex.get(r.get("exchange") or "(vide)", 0) + 1
        if r.get("exchange") in ex: by_cik.setdefault(int(r["cik"]), []).append(r["ticker"])
    log("Places dans company_tickers_exchange.json (titres) : " + json.dumps(all_ex, ensure_ascii=False)
        + f" · places retenues : {sorted(ex)}")
    for r in rows:
        if r.get("exchange") not in ex: continue
        t = r["ticker"]
        # on écarte warrants / droits / unités / préférentielles (suffixes typiques)
        if re.search(r"-(W|WT|WS|U|UN|R|RT|P[A-Z]?)$", t) or len(norm_ticker(t)) > 6: continue
        cik = int(r["cik"])
        # Un seul titre par société : le premier listé par la SEC (action principale).
        # Écarte les obligations cotées (ex. GOOGM, METAM) et les classes secondaires.
        if cik in seen: continue
        seen.add(cik)
        others = [x for x in by_cik.get(cik, []) if x != t]
        out.setdefault(norm_ticker(t), {"ticker": t, "cik": cik, "name": r["name"], "exchange": r["exchange"],
                                        "other_tickers": others})
    log(f"Univers SEC NYSE+Nasdaq : {len(out)} sociétés (un titre par société)")
    return out

# ============================================================ 2. COURS
def prices_nasdaq():
    url = "https://api.nasdaq.com/api/screener/stocks?tableonly=true&download=true"
    # Délai court : depuis décembre 2026 l'API ne répond plus aux serveurs GitHub (3 × 90 s perdues).
    r = get(url, ua=BROWSER_UA, timeout=(10, 40), tries=2)
    rows = (r.json().get("data") or {}).get("rows") or []
    out = {}
    def num(s):
        try: return float(str(s).replace("$", "").replace(",", "").strip())
        except Exception: return None
    for x in rows:
        p = num(x.get("lastsale")); mc = num(x.get("marketCap"))
        if p and p > 0:
            out[norm_ticker(x.get("symbol"))] = {"price": p, "mcap": mc if mc else None,
                                                 "sector": x.get("sector") or "", "industry": x.get("industry") or "",
                                                 "country": x.get("country") or ""}
    return out

def _spark_close(node, session):
    """Dernier cours de clôture d'une séance <= session (jamais un cours intrajournalier)."""
    closes = node.get("close") or []
    ts = node.get("timestamp") or []
    if ts and len(ts) == len(closes):
        pairs = [(ny_date(t), c) for t, c in zip(ts, closes) if c]
        pairs = [(d, c) for d, c in pairs if session is None or d <= session]
        return (float(pairs[-1][1]), pairs[-1][0]) if pairs else (None, None)
    closes = [c for c in closes if c]
    return (float(closes[-1]), None) if closes else (None, None)

def prices_yahoo(tickers, session=None):
    """Secours : endpoint « spark » (sans clé), 20 tickers par appel. Chaque cours porte sa date de séance."""
    out = {}
    tick = list(tickers)
    for i in range(0, len(tick), 20):
        chunk = tick[i:i + 20]
        ysyms = [t.replace(".", "-") for t in chunk]
        try:
            r = get("https://query1.finance.yahoo.com/v8/finance/spark?interval=1d&range=5d&symbols=" + ",".join(ysyms),
                    ua=BROWSER_UA, timeout=(10, 30), tries=2)
            j = r.json()
            for ys, t in zip(ysyms, chunk):
                price, d = _spark_close(j.get(ys) or {}, session)
                if price:
                    out[norm_ticker(t)] = {"price": price, "px_date": d, "mcap": None,
                                           "sector": "", "industry": "", "country": ""}
        except Exception as e:
            log(f"  ! Yahoo paquet {i}: {e}")
        time.sleep(0.4)
    return out

def session_in_data(expected):
    """Date de la dernière séance présente chez le fournisseur de cours (référence : SPY)."""
    try:
        ref = prices_yahoo(["SPY"], expected).get("SPY") or {}
        if ref.get("px_date"):
            return ref["px_date"], "cours de clôture SPY (Yahoo)"
    except Exception as e:
        log(f"  ! Référence de séance indisponible : {e}")
    return expected, "calendrier NYSE (non vérifié par un cours)"

# ============================================================ 3. S&P 500
def load_sp500():
    try:
        r = get("https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv", timeout=30)
        rows = list(csv.DictReader(io.StringIO(r.text)))
        s = {norm_ticker(x.get("Symbol")) for x in rows if x.get("Symbol")}
        log(f"S&P 500 : {len(s)} constituants")
        return s
    except Exception as e:
        log(f"  ! S&P 500 indisponible ({e}) — étiquette non renseignée")
        return set()

# ============================================================ 4. FONDAMENTAUX SEC
# Pour chaque indicateur : liste ordonnée de concepts XBRL. Les sociétés changent de
# balise au fil des années ; on fusionne donc année par année (premier concept trouvé).
CONCEPTS = {
    "revenue": [("us-gaap", "Revenues"), ("us-gaap", "RevenueFromContractWithCustomerExcludingAssessedTax"),
                ("us-gaap", "RevenueFromContractWithCustomerIncludingAssessedTax"), ("us-gaap", "SalesRevenueNet"),
                ("us-gaap", "SalesRevenueGoodsNet"), ("us-gaap", "RevenuesNetOfInterestExpense"),
                ("ifrs-full", "Revenue"), ("ifrs-full", "RevenueFromContractsWithCustomers")],
    "net_income": [("us-gaap", "NetIncomeLoss"), ("us-gaap", "NetIncomeLossAvailableToCommonStockholdersBasic"),
                   ("us-gaap", "ProfitLoss"), ("ifrs-full", "ProfitLossAttributableToOwnersOfParent"), ("ifrs-full", "ProfitLoss")],
    "op_income": [("us-gaap", "OperatingIncomeLoss"), ("ifrs-full", "ProfitLossFromOperatingActivities")],
    "pretax": [("us-gaap", "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest"),
               ("us-gaap", "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments"),
               ("ifrs-full", "ProfitLossBeforeTax")],
    "interest_exp": [("us-gaap", "InterestExpense"), ("us-gaap", "InterestExpenseNonoperating"),
                     ("us-gaap", "InterestExpenseDebt"), ("ifrs-full", "FinanceCosts"),
                     ("ifrs-full", "InterestExpenseOnBorrowings"), ("ifrs-full", "InterestExpense")],
    "cfo": [("us-gaap", "NetCashProvidedByUsedInOperatingActivities"),
            ("us-gaap", "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"),
            ("ifrs-full", "CashFlowsFromUsedInOperatingActivities")],
    "capex": [("us-gaap", "PaymentsToAcquirePropertyPlantAndEquipment"), ("us-gaap", "PaymentsToAcquireProductiveAssets"),
              ("us-gaap", "PaymentsForCapitalImprovements"),
              ("ifrs-full", "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities"),
              ("ifrs-full", "PurchaseOfPropertyPlantAndEquipment")],
    "dividends": [("us-gaap", "PaymentsOfDividends"), ("us-gaap", "PaymentsOfDividendsCommonStock"),
                  ("ifrs-full", "DividendsPaidClassifiedAsFinancingActivities"), ("ifrs-full", "DividendsPaid"),
                  ("ifrs-full", "DividendsPaidToEquityHoldersOfParentClassifiedAsFinancingActivities")],
    "eps_diluted": [("us-gaap", "EarningsPerShareDiluted"), ("us-gaap", "EarningsPerShareBasicAndDiluted"),
                    ("ifrs-full", "DilutedEarningsLossPerShare")],
    "shares_diluted": [("us-gaap", "WeightedAverageNumberOfDilutedSharesOutstanding"),
                       ("us-gaap", "WeightedAverageNumberOfShareOutstandingBasicAndDiluted"),
                       ("ifrs-full", "AdjustedWeightedAverageShares"), ("ifrs-full", "WeightedAverageShares")],
    # --- bilan (valeurs instantanées à la clôture)
    "assets": [("us-gaap", "Assets"), ("ifrs-full", "Assets")],
    "assets_cur": [("us-gaap", "AssetsCurrent"), ("ifrs-full", "CurrentAssets")],
    "liab_cur": [("us-gaap", "LiabilitiesCurrent"), ("ifrs-full", "CurrentLiabilities")],
    "equity": [("us-gaap", "StockholdersEquity"),
               ("us-gaap", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"),
               ("ifrs-full", "EquityAttributableToOwnersOfParent"), ("ifrs-full", "Equity")],
    "cash": [("us-gaap", "CashAndCashEquivalentsAtCarryingValue"),
             ("us-gaap", "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"),
             ("us-gaap", "CashAndDueFromBanks"), ("ifrs-full", "CashAndCashEquivalents")],
    "st_invest": [("us-gaap", "ShortTermInvestments"), ("us-gaap", "MarketableSecuritiesCurrent"),
                  ("us-gaap", "AvailableForSaleSecuritiesDebtSecuritiesCurrent"), ("ifrs-full", "CurrentFinancialAssets")],
    # Plusieurs balises « dette totale » coexistent et certaines ne couvrent qu'une ligne secondaire :
    # on retient la plus élevée (voir fundamentals()).
    "debt_total": [("us-gaap", "LongTermDebt"), ("us-gaap", "DebtLongtermAndShorttermCombinedAmount"),
                   ("us-gaap", "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities"),
                   ("us-gaap", "DebtAndCapitalLeaseObligations"), ("us-gaap", "DebtInstrumentCarryingAmount")],
    "debt_lt": [("us-gaap", "LongTermDebtNoncurrent"), ("us-gaap", "LongTermDebtAndCapitalLeaseObligations"),
                ("us-gaap", "SecuredLongTermDebt"), ("us-gaap", "LongTermNotesPayable"), ("us-gaap", "SeniorLongTermNotes"),
                ("us-gaap", "UnsecuredLongTermDebt"), ("us-gaap", "OtherLongTermDebtNoncurrent"),
                ("ifrs-full", "NoncurrentPortionOfNoncurrentBorrowings"), ("ifrs-full", "NoncurrentBorrowings"),
                ("ifrs-full", "LongtermBorrowings")],
    "debt_cur": [("us-gaap", "LongTermDebtCurrent"), ("us-gaap", "DebtCurrent"),
                 ("us-gaap", "LongTermDebtAndCapitalLeaseObligationsCurrent"),
                 ("ifrs-full", "CurrentBorrowingsAndCurrentPortionOfNoncurrentBorrowings"),
                 ("ifrs-full", "CurrentPortionOfNoncurrentBorrowings"), ("ifrs-full", "CurrentBorrowings")],
    "debt_st": [("us-gaap", "ShortTermBorrowings"), ("us-gaap", "CommercialPaper"), ("us-gaap", "OtherShortTermBorrowings")],
    "income_tax": [("us-gaap", "IncomeTaxExpenseBenefit"), ("ifrs-full", "IncomeTaxExpenseContinuingOperations")],
}
INSTANT = {"assets", "assets_cur", "liab_cur", "equity", "cash", "st_invest", "debt_total", "debt_lt", "debt_cur", "debt_st"}
ANNUAL_FORMS = {"10-K", "10-K/A", "10-KT", "20-F", "20-F/A", "40-F", "40-F/A"}

def fy_of(end):
    """Exercice = année de clôture, sauf clôture en janvier-mars (rattachée à l'année précédente)."""
    return end.year if end.month >= 4 else end.year - 1

def pdate(s):
    try: return datetime.strptime(s, "%Y-%m-%d").date()
    except Exception: return None

def pick_units(units, key):
    if key == "shares_diluted": return units.get("shares")
    if key == "eps_diluted":
        for u in ("USD/shares", "EUR/shares", "GBP/shares", "CAD/shares", "JPY/shares", "CHF/shares"):
            if u in units: return units[u]
        return None
    for u in ("USD", "EUR", "GBP", "CAD", "JPY", "CHF", "DKK", "SEK", "AUD", "CNY", "TWD", "INR", "BRL", "MXN"):
        if u in units: return units[u]
    return None

def currency_of(facts):
    for tax in ("us-gaap", "ifrs-full"):
        for c in ("Revenues", "Revenue", "NetIncomeLoss", "ProfitLoss", "Assets"):
            u = ((facts.get(tax) or {}).get(c) or {}).get("units") or {}
            for k in u:
                if "/" not in k and k != "shares": return k
    return "USD"

def series(facts, key):
    """{exercice: valeur} pour un indicateur, à partir des dépôts annuels."""
    res = {}
    for tax, concept in CONCEPTS[key]:
        node = (facts.get(tax) or {}).get(concept)
        if not node: continue
        items = pick_units(node.get("units") or {}, key)
        if not items: continue
        best = {}
        for it in items:
            if it.get("form") not in ANNUAL_FORMS: continue
            end = pdate(it.get("end", ""))
            if not end: continue
            if key not in INSTANT:
                start = pdate(it.get("start", ""))
                if not start or not (340 <= (end - start).days <= 380): continue
            fy = fy_of(end)
            filed = it.get("filed", "")
            # on garde la valeur la plus récemment déposée (retraitements)
            cur = best.get(fy)
            if cur is None or (end, filed) > (cur[0], cur[1]):
                best[fy] = (end, filed, it.get("val"), it.get("form"))
        for fy, (end, filed, v, form) in best.items():
            if fy not in res and v is not None:
                res[fy] = (float(v), end.isoformat(), form)
    return res

def series_max(facts, key):
    """Comme series(), mais retient pour chaque exercice la valeur la PLUS ÉLEVÉE parmi les concepts."""
    res = {}
    for tc in CONCEPTS[key]:
        saved = CONCEPTS[key]; CONCEPTS[key] = [tc]
        try: one = series(facts, key)
        finally: CONCEPTS[key] = saved
        for fy, t in one.items():
            if fy not in res or t[0] > res[fy][0]: res[fy] = t
    return res

def fundamentals(facts):
    raw = {k: series(facts, k) for k in CONCEPTS}
    raw["debt_total"] = series_max(facts, "debt_total")
    years = sorted(set(raw["revenue"]) & set(raw["net_income"]))
    if not years: return None
    last = years[-1]
    end_last = pdate(raw["revenue"][last][1])
    if (TODAY - end_last).days > 550:   # dernier 10-K trop ancien : société inactive / données périmées
        return None
    years = [y for y in years if y > last - 11]
    def v(k, y):
        x = raw[k].get(y); return x[0] if x else None
    hist = {}
    for y in years:
        # Dette financière = dette long terme totale (ou part non courante + part courante)
        # + emprunts court terme / billets de trésorerie (publiés à part). Hors dettes locatives.
        cands = []
        if v("debt_total", y) is not None: cands.append(v("debt_total", y))
        parts = [v("debt_lt", y), v("debt_cur", y)]
        if any(p is not None for p in parts): cands.append(sum(p for p in parts if p is not None))
        debt = max(cands) if cands else None
        if v("debt_st", y) is not None:
            debt = (debt or 0) + v("debt_st", y)
        op = v("op_income", y)
        if op is None and v("pretax", y) is not None:
            op = v("pretax", y) + (v("interest_exp", y) or 0)   # approximation de l'EBIT
        if op is None and v("net_income", y) is not None and v("income_tax", y) is not None:
            # IFRS sans résultat opérationnel publié (ex. TotalEnergies) : RN + impôt + frais financiers
            op = v("net_income", y) + v("income_tax", y) + (v("interest_exp", y) or 0)
        cfo, capex = v("cfo", y), v("capex", y)
        hist[y] = {
            "end": raw["revenue"][y][1], "revenue": v("revenue", y), "net_income": v("net_income", y),
            "op_income": op, "cfo": cfo, "capex": capex,
            "fcf": (cfo - abs(capex)) if (cfo is not None and capex is not None) else (cfo if cfo is not None and capex is None else None),
            "dividends": abs(v("dividends", y)) if v("dividends", y) is not None else None,
            "eps": v("eps_diluted", y), "shares": v("shares_diluted", y),
            "assets": v("assets", y), "assets_cur": v("assets_cur", y), "liab_cur": v("liab_cur", y),
            "equity": v("equity", y), "cash": (v("cash", y) or 0) + (v("st_invest", y) or 0) if v("cash", y) is not None else None,
            "debt": debt,
        }
    # Nombre d'actions le plus récent déclaré (page de garde 10-Q/10-K, somme des classes) : sert à
    # détecter une division d'actions (split) postérieure au dernier 10-K (voir compute()).
    dei_shares = dei_date = None
    try:
        items = facts["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"]
        dei_date = max(i["end"] for i in items)
        dei_shares = sum({i["val"] for i in items if i["end"] == dei_date})
    except Exception:
        pass
    # Public float (dei:EntityPublicFloat) du dernier 10-K : garde-fou pour les nouvelles sociétés.
    public_float = pf_date = None
    try:
        items = [i for i in facts["dei"]["EntityPublicFloat"]["units"]["USD"] if str(i.get("form", "")).startswith("10-K")]
        it = max(items, key=lambda i: (i["end"], i.get("filed", "")))
        public_float, pf_date = float(it["val"]), it["end"]
    except Exception:
        pass
    return {"currency": currency_of(facts), "last_fy": last, "hist": hist, "dei_shares": dei_shares, "dei_date": dei_date,
            "annual_form": raw["revenue"][last][2], "public_float": public_float, "public_float_date": pf_date}

# ============================================================ 5. RATIOS
def pct(a, b):
    return (a / b * 100) if (a is not None and b not in (None, 0)) else None

def ratios_for_year(h):
    rev, ni, op = h["revenue"], h["net_income"], h["op_income"]
    cap_emp = (h["assets"] - h["liab_cur"]) if (h["assets"] is not None and h["liab_cur"] is not None) else None
    return {
        "net_margin": pct(ni, rev) if rev and rev > 0 else None,
        "roce": pct(op, cap_emp) if (cap_emp and cap_emp > 0) else None,
    }

def compute(f, price, mcap_px=None):
    H = f["hist"]; ys = sorted(H); L = ys[-1]; h = H[L]
    r = {}
    # --- croissance CA 5 ans (cumulée)
    base = L - 5
    if base in H and H[base]["revenue"] and H[base]["revenue"] > 0 and h["revenue"] is not None:
        r["rev_growth_5y"] = (h["revenue"] / H[base]["revenue"] - 1) * 100
        r["rev_cagr_5y"] = ((h["revenue"] / H[base]["revenue"]) ** (1 / 5) - 1) * 100 if h["revenue"] > 0 else None
    yr = ratios_for_year(h)
    r["net_margin"] = yr["net_margin"]; r["roce"] = yr["roce"]
    # moyennes 5 ans (liste C)
    last5 = [y for y in ys if y > L - 5]
    nm5 = [ratios_for_year(H[y])["net_margin"] for y in last5]; nm5 = [x for x in nm5 if x is not None]
    ro5 = [ratios_for_year(H[y])["roce"] for y in last5]; ro5 = [x for x in ro5 if x is not None]
    r["net_margin_avg5"] = sum(nm5) / len(nm5) if len(nm5) >= 3 else None
    r["roce_avg5"] = sum(ro5) / len(ro5) if len(ro5) >= 3 else None
    # --- dette nette / FCF
    if h["debt"] is not None or h["cash"] is not None:
        nd = (h["debt"] or 0) - (h["cash"] or 0)
        r["net_debt"] = nd
        if nd <= 0: r["net_debt_fcf"] = 0.0
        elif h["fcf"] is not None and h["fcf"] > 0: r["net_debt_fcf"] = nd / h["fcf"]
        else: r["net_debt_fcf"] = None; r["net_debt_fcf_note"] = "FCF négatif"
    # --- liquidité
    if h["assets_cur"] is not None and h["liab_cur"]:
        r["current_ratio"] = h["assets_cur"] / h["liab_cur"]
    # --- dividende / payout
    div = h["dividends"]
    r["has_dividend"] = bool(div and div > 0)
    if h["net_income"] and h["net_income"] > 0:
        r["payout"] = (div or 0) / h["net_income"] * 100
    # --- rachats (variation annuelle moyenne du nombre d'actions diluées, signe inversé)
    sh_years = [y for y in ys if H[y]["shares"] and y >= L - 5]
    if len(sh_years) >= 3:
        y0, y1 = sh_years[0], sh_years[-1]
        n = y1 - y0
        if n > 0 and H[y0]["shares"] > 0:
            r["buyback"] = -(((H[y1]["shares"] / H[y0]["shares"]) ** (1 / n)) - 1) * 100
    # --- années bénéficiaires
    r["years_profitable"] = sum(1 for y in ys if (H[y]["net_income"] or 0) > 0)
    r["years_available"] = len(ys)
    # --- valorisation (par action : neutre vis-à-vis des classes d'actions multiples)
    sh = h["shares"]
    eps0 = h["eps"]
    # Contrôle d'échelle : nombre d'actions ≈ résultat net / BPA (certaines sociétés déclarent
    # leurs actions en milliers ou en millions dans le XBRL, ex. McDonald's).
    if eps0 and eps0 > 0 and h["net_income"] and h["net_income"] > 0:
        implied = h["net_income"] / eps0
        if not sh or not (0.67 <= sh / implied <= 1.5):
            sh = implied
            r["shares_note"] = "actions recalculées (résultat net / BPA)"
    # Division d'actions (split) postérieure au dernier 10-K : le cours est déjà ajusté, pas le BPA.
    # Référence : actions implicites Nasdaq (capitalisation / cours). Si la SEC a publié un nombre
    # d'actions récent (< 120 jours), il doit confirmer à 30 % près. Facteurs plausibles uniquement.
    f["split_factor"] = None
    if sh:
        f_n = (mcap_px / price) / sh if (mcap_px and price) else None
        f_d = None
        if f.get("dei_shares") and f.get("dei_date"):
            age = (TODAY - pdate(f["dei_date"])).days if pdate(f["dei_date"]) else 999
            if age <= 120 and f["dei_date"] > h["end"]:
                f_d = f["dei_shares"] / sh
        def plausible(x): return x is not None and (1.8 <= x <= 60 or 1 / 60 <= x <= 0.55)
        if plausible(f_n) and (f_d is None or abs(f_d / f_n - 1) <= 0.3):
            if f_n >= 1.8 or (f_d is not None and f_d <= 0.55):   # split inversé : seulement si la SEC confirme
                f["split_factor"] = round(f_n, 2)
        elif f_n is None and plausible(f_d):
            f["split_factor"] = round(f_d, 2)
    if f.get("split_factor") and sh:
        sh = sh * f["split_factor"]
        eps0 = eps0 / f["split_factor"] if eps0 is not None else None
        r["split_factor"] = f["split_factor"]
    if price and f["currency"] == "USD":
        eps = eps0 if eps0 is not None else (h["net_income"] / sh if sh else None)
        if eps and eps > 0: r["pe"] = price / eps
        if sh and h["fcf"] and h["fcf"] > 0: r["p_fcf"] = price / (h["fcf"] / sh)
        if sh and h["equity"] and h["equity"] > 0: r["pb"] = price / (h["equity"] / sh)
        if sh and div: r["div_yield"] = (div / sh) / price * 100
        if sh: r["mcap_calc"] = price * sh
        # Repli : capitalisation publiée par Nasdaq (sociétés à plusieurs classes d'actions, ex. Visa)
        if mcap_px:
            ni, fcf = h["net_income"], h["fcf"]
            if "pe" not in r and ni and ni > 0: r["pe"] = mcap_px / ni; r["valuation_note"] = "capitalisation Nasdaq"
            if "p_fcf" not in r and fcf and fcf > 0: r["p_fcf"] = mcap_px / fcf; r["valuation_note"] = "capitalisation Nasdaq"
            if "div_yield" not in r and div: r["div_yield"] = div / mcap_px * 100
            if "pb" not in r and h["equity"] and h["equity"] > 0: r["pb"] = mcap_px / h["equity"]
        # Garde-fou : valorisations impossibles (devise ou échelle incohérente) -> non calculées
        if (r.get("pe") is not None and r["pe"] < 1) or (r.get("p_fcf") is not None and r["p_fcf"] < 0.5):
            for k in ("pe", "p_fcf", "pb", "div_yield"): r.pop(k, None)
            r["valuation_note"] = "valorisation incohérente (devise ou échelle) : non calculée"
    r["_shares"] = sh          # actions diluées ajustées (échelle, split) : usage interne
    return r

# ============================================================ 5 bis. CAPITALISATION DE SECOURS
def sec_shares(f, sh_diluted):
    """Nombre d'actions publié à la SEC pour la capitalisation de secours.
    Priorité au nombre d'actions en circulation de la page de garde du dernier dépôt (dei),
    s'il a moins de 200 jours ; sinon actions diluées moyennes du dernier 10-K / 20-F."""
    if f.get("dei_shares") and f.get("dei_date"):
        d = pdate(f["dei_date"])
        if d and 0 <= (TODAY - d).days <= 200:
            return f["dei_shares"], f"actions en circulation au {f['dei_date']} (page de garde SEC)"
    if sh_diluted:
        return sh_diluted, f"actions diluées FY{f['last_fy']} (10-K / 20-F)"
    return None, None

FOREIGN_FORMS = {"20-F", "20-F/A", "40-F", "40-F/A"}

# Nombre d'actions repris : au-delà, la société est signalée dans meta.json.
SHARES_REF_MAX_DAYS = 90
# Écart maximal toléré entre le nombre d'actions SEC récent et la référence pour la remplacer.
SEC_REFRESH_RANGE = (0.85, 1.15)
# Variation de cours d'un fichier à l'autre au-delà de laquelle on soupçonne une division / un regroupement.
NO_SPLIT_RANGE = (0.55, 1.8)
SPLIT_FACTORS = [2, 3, 4, 5, 6, 8, 10, 15, 20, 25, 30, 40, 50, 100]

def shares_ref_from_prev(pv, default_date):
    """Nombre d'actions de référence repris du fichier précédent, avec sa date.
    Fichiers récents : champ shares_ref. Ancien fichier (17/12) : capitalisation Nasdaq / cours, à la séance du fichier."""
    s = pv.get("shares_ref")
    if s and s.get("n") and s.get("date"):
        return dict(s)
    if pv.get("mcap_source") in (None, "nasdaq") and pv.get("mcap_bn") and pv.get("price"):
        return {"n": pv["mcap_bn"] * 1e9 / pv["price"], "date": default_date, "src": "nasdaq",
                "note": "capitalisation Nasdaq arrondie à 0,1 Md$ / cours"}
    return None

def split_since_prev(price, pv, ref, f):
    """Division / regroupement d'actions depuis le fichier précédent.
    Retourne (facteur, None) : 1 si aucun, k si détecté ET confirmé par la SEC ; (None, motif) si impossible d'ajuster sûrement."""
    r = price / pv["price"]
    if NO_SPLIT_RANGE[0] <= r <= NO_SPLIT_RANGE[1]:
        return 1, None
    cands = [k for k in SPLIT_FACTORS if 0.8 <= r * k <= 1.25] + [1 / k for k in SPLIT_FACTORS if 0.8 <= r / k <= 1.25]
    if not cands:
        return None, f"variation de cours ×{r:.2f} depuis le fichier précédent, sans facteur de division plausible"
    k = cands[0]
    dd = pdate(f.get("dei_date")) if f.get("dei_date") else None
    rd = pdate(ref["date"]) if ref.get("date") else None
    if f.get("dei_shares") and dd and rd and dd > rd and abs(f["dei_shares"] / ref["n"] / k - 1) < 0.2:
        return k, None
    return None, (f"variation de cours ×{r:.2f} (division / regroupement de facteur {k:g} ?) "
                  "non confirmée par un nombre d'actions SEC postérieur")

def mcap_group(u, f):
    """Groupes traités à part dans le contrôle de la capitalisation de secours."""
    if f.get("annual_form") in FOREIGN_FORMS or f.get("currency") != "USD":
        return "etranger_adr"        # émetteur étranger : ADR (ratio inconnu) ou cotation directe
    if u.get("other_tickers"):
        return "plusieurs_classes"   # plusieurs titres cotés pour un même CIK
    return "standard"

def mcap_comparison(cmp, prev_meta, min_cap):
    """Compare cours_17/12 × actions SEC à la capitalisation publiée dans le fichier précédent."""
    groups = {}
    for g in ("standard", "plusieurs_classes", "etranger_adr"):
        xs = [c for c in cmp if c["group"] == g]
        gaps = [abs(c["gap_pct"]) for c in xs]
        groups[g] = {
            "n": len(xs),
            "ecart_median_pct": round(statistics.median(gaps), 2) if gaps else None,
            "plus_de_10pct": sum(1 for x in gaps if x > 10),
            "passent_sous_seuil": sum(1 for c in xs if c["prev_mcap_bn"] >= min_cap / 1e9 and c["sec_mcap_bn"] < min_cap / 1e9),
        }
    allg = [abs(c["gap_pct"]) for c in cmp]
    return {
        "reference": f"fichier du {(prev_meta or {}).get('generated_at', '?')[:10]} (capitalisation Nasdaq, arrondie à 0,1 Md$)",
        "methode": "cours du fichier de référence × actions SEC, comparé à la capitalisation du fichier de référence",
        "limite": "le fichier de référence ne contient que les sociétés ≥ seuil : seuls les passages SOUS le seuil sont mesurables",
        "total": {"n": len(cmp), "ecart_median_pct": round(statistics.median(allg), 2) if allg else None,
                  "plus_de_10pct": sum(1 for x in allg if x > 10),
                  "passent_sous_seuil": sum(g["passent_sous_seuil"] for g in groups.values())},
        "groupes": groups,
        "ecarts_sup_10pct": sorted([c for c in cmp if abs(c["gap_pct"]) > 10], key=lambda c: -abs(c["gap_pct"])),
    }

# ============================================================ 5 ter. SECTEUR DE SECOURS (code SIC SEC)
SIC_DIVISIONS = [(100, 999, "Agriculture, Forestry, Fishing"), (1000, 1499, "Mining"), (1500, 1799, "Construction"),
                 (2000, 3999, "Manufacturing"), (4000, 4999, "Transportation, Communications, Utilities"),
                 (5000, 5199, "Wholesale Trade"), (5200, 5999, "Retail Trade"),
                 (6000, 6799, "Finance"), (7000, 8999, "Services"), (9100, 9999, "Public Administration")]

def sic_sector(cik):
    """Code SIC publié par la SEC (fiche « submissions »). 6000-6799 = finance."""
    j = get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json", timeout=(10, 30)).json()
    sic = int(j["sic"]) if str(j.get("sic") or "").isdigit() else None
    if sic is None:
        return None
    div = next((name for lo, hi, name in SIC_DIVISIONS if lo <= sic <= hi), None)
    if div is None:
        return None
    return {"sector": "Finance" if div == "Finance" else f"{div} (SIC)",
            "industry": (j.get("sicDescription") or "").strip().title(),
            "fin_sic": 6000 <= sic <= 6799, "sic": sic}

# ============================================================ 6. CRITÈRES & LISTES
def test(val, op, th):
    if val is None: return None
    if op == ">=": return val >= th
    if op == ">": return val > th
    if op == "<=": return val <= th
    if op == "<": return val < th
    if op == "is": return bool(val) == th
    return None

def evaluate(r):
    res = {}
    for block in ("quality", "price"):
        checks = {c["key"]: test(r.get(c["key"]), c["op"], c["value"]) for c in CRIT[block]["criteria"]}
        fails = sum(1 for v in checks.values() if v is not True)          # donnée manquante = non validé
        missing = sum(1 for v in checks.values() if v is None)
        res[block] = {"checks": checks, "fails": fails, "missing": missing,
                      "ok": fails <= CRIT[block]["max_misses"]}
    lists = []
    q, p = res["quality"]["ok"], res["price"]["ok"]
    if q and p: lists.append("A")
    if q and not p: lists.append("B")
    th = {c["key"]: c["value"] for c in CRIT["quality"]["criteria"]}
    if (not q and r.get("roce_avg5") is not None and r.get("net_margin_avg5") is not None
            and r["roce_avg5"] >= th["roce"] and r["net_margin_avg5"] >= th["net_margin"]
            and ((r.get("roce") or 0) < th["roce"] or (r.get("net_margin") or 0) < th["net_margin"])):
        lists.append("C")
    D = CRIT["lists"]["D"]
    pe, pb, cr = r.get("pe"), r.get("pb"), r.get("current_ratio")
    if (pe and pb and cr and pe <= D["pe_max"] and pe * pb <= D["graham_max"] and cr >= D["current_ratio_min"]
            and r.get("years_profitable") == r.get("years_available") and r.get("years_available", 0) >= D["min_years_positive"]):
        lists.append("D")
    res["lists"] = lists
    return res

# ============================================================ 7. MAIN
def download_companyfacts():
    path = os.path.join(CACHE, "companyfacts.zip")
    url = "https://www.sec.gov/Archives/edgar/daily-index/xbrl/companyfacts.zip"
    log("Téléchargement SEC companyfacts.zip …")
    t0 = time.time()
    # Fichier de ~1,4 Go : une coupure réseau en cours de route est fréquente.
    # On reprend là où l'on s'est arrêté (en-tête Range) jusqu'à 6 tentatives.
    if os.path.exists(path):
        os.remove(path)
    total, attempts = None, 6
    for attempt in range(1, attempts + 1):
        done = os.path.getsize(path) if os.path.exists(path) else 0
        headers = {"User-Agent": SEC_UA}
        if done:
            headers["Range"] = f"bytes={done}-"
        try:
            with requests.get(url, headers=headers, stream=True, timeout=(30, 300)) as r:
                if done and r.status_code == 200:      # le serveur ignore Range : on repart de zéro
                    done = 0
                elif done and r.status_code == 416:    # déjà complet
                    break
                r.raise_for_status()
                if r.status_code == 206:
                    cr = r.headers.get("Content-Range", "")
                    if "/" in cr and cr.rsplit("/", 1)[1].isdigit():
                        total = int(cr.rsplit("/", 1)[1])
                elif r.headers.get("Content-Length", "").isdigit():
                    total = int(r.headers["Content-Length"])
                with open(path, "ab" if done else "wb") as fh:
                    for chunk in r.iter_content(1 << 20):
                        fh.write(chunk)
            size = os.path.getsize(path)
            if total is None or size >= total:
                break
            raise IOError(f"incomplet : {size} / {total} octets")
        except (requests.exceptions.RequestException, IOError) as e:
            size = os.path.getsize(path) if os.path.exists(path) else 0
            if attempt == attempts:
                raise
            wait = min(60, 10 * attempt)
            log(f"  coupure ({type(e).__name__}) à {size/1e9:.2f} Go — reprise dans {wait} s "
                f"(tentative {attempt + 1}/{attempts})")
            time.sleep(wait)
    try:
        with zipfile.ZipFile(path) as z:
            z.namelist()
    except zipfile.BadZipFile:
        raise RuntimeError("companyfacts.zip corrompu après téléchargement")
    log(f"  ok : {os.path.getsize(path)/1e9:.2f} Go en {time.time()-t0:.0f} s")
    return path

def r2(x, n=2):
    return None if x is None or (isinstance(x, float) and (math.isnan(x) or math.isinf(x))) else round(x, n)

def diagnose(facts, label):
    """Journal : concepts disponibles (dernière valeur annuelle) utiles pour déboguer une société."""
    pat = re.compile(r"(Debt|Borrow|Notes|OperatingIncome|ProfitLoss|BeforeTax|FinanceCost|Shares|EarningsPerShare|LiabilitiesCurrent|CurrentLiabilities)", re.I)
    out = []
    for tax in ("us-gaap", "ifrs-full", "dei"):
        for c, node in (facts.get(tax) or {}).items():
            if not pat.search(c): continue
            for unit, items in (node.get("units") or {}).items():
                ann = [i for i in items if i.get("form") in ANNUAL_FORMS]
                if not ann: continue
                last = max(ann, key=lambda i: (i.get("end", ""), i.get("filed", "")))
                if last.get("end", "") >= f"{TODAY.year-2}-01-01":
                    out.append(f"{tax}:{c} [{unit}] {last.get('end')} = {last.get('val')}")
    log(f"  DIAG {label} :\n    " + "\n    ".join(sorted(out)[:80]))

def load_prev():
    """Fichier publié précédent (branche « data ») : secteur repris et contrôle de la capitalisation."""
    p = os.environ.get("PREV_SCREEN")
    if not p or not os.path.exists(p):
        log("Fichier précédent : absent (ni secteur repris, ni comparaison de capitalisation)")
        return None, {}
    try:
        d = json.load(open(p, encoding="utf-8"))
        rows = {x["ticker"]: x for x in d.get("rows") or []}
        meta = d.get("meta") or {}
        log(f"Fichier précédent : {len(rows)} sociétés, généré le {meta.get('generated_at')}")
        return meta, rows
    except Exception as e:
        log(f"  ! Fichier précédent illisible ({e})")
        return None, {}

def main():
    errors = []
    skipped = {}                                   # motif -> tickers
    def skip(reason, ticker, detail=None):
        skipped.setdefault(reason, []).append(ticker)
        log(f"  - {ticker} sauté ({reason})" + (f" : {detail}" if detail else ""))
    dq = CRIT["data_quality"]
    min_cap = CRIT["universe"]["min_market_cap_bn_usd"] * 1e9
    if not os.environ.get("SEC_USER_AGENT"):
        log("  ! SEC_USER_AGENT non défini : User-Agent par défaut (adresse noreply) utilisé")

    prev_meta, prev = load_prev()
    prev_file_date = ((prev_meta or {}).get("generated_at") or "")[:10] or None
    _ps = nyse.session_of_meta(prev_meta) if prev_meta else None
    prev_session = _ps.isoformat() if _ps else prev_file_date
    expected = nyse.last_completed_session()
    open_now = nyse.market_open_now()
    uni = load_universe()
    sp = load_sp500()

    # ---------------------------------------------------------------- Cours (datés par séance)
    px, nas, price_src = {}, {}, []
    try:
        nas = prices_nasdaq(); log(f"Cours Nasdaq.com : {len(nas)} actions")
    except Exception as e:
        log(f"  ! Nasdaq.com indisponible : {e}")
    session, session_src = session_in_data(expected)
    log(f"Séance attendue (calendrier NYSE) : {expected} · séance présente dans les cours : {session} ({session_src})")
    if nas and not open_now:
        for k, v in nas.items(): px[k] = {**v, "px_date": None}   # Nasdaq ne date pas ses cours
        price_src.append("Nasdaq.com")
    elif nas:
        log("  Marché ouvert : cours Nasdaq intrajournaliers ignorés (secteur et nombre d'actions implicite conservés)")
    missing_px = [u["ticker"] for k, u in uni.items() if k not in px]
    if len(missing_px) > 0.2 * len(uni):
        log(f"Secours Yahoo pour {len(missing_px)} tickers …")
        for k, v in prices_yahoo(missing_px, session).items():
            n = nas.get(k)
            if n:   # secteur Nasdaq ; capitalisation recalée sur la clôture (actions implicites Nasdaq)
                v.update(sector=n["sector"], industry=n["industry"], country=n["country"])
                if n.get("mcap") and n.get("price"): v["mcap"] = n["mcap"] / n["price"] * v["price"]
            px[k] = v
        price_src.append("Yahoo Finance (secours)")
    n_stale = sum(1 for k in uni if k in px and px[k].get("px_date") not in (None, session))
    n_undated = sum(1 for k in uni if k in px and px[k].get("px_date") is None)
    cov_px = sum(1 for k in uni if k in px and px[k].get("px_date") in (None, session)) / max(1, len(uni))
    log(f"Couverture des cours de la séance du {session} : {cov_px:.1%} "
        f"({n_stale} cours d'une séance antérieure exclus, {n_undated} cours non datés par la source)")

    # ---------------------------------------------------------------- Fondamentaux
    zpath = os.environ.get("COMPANYFACTS_ZIP") or download_companyfacts()
    z = zipfile.ZipFile(zpath)
    names = set(z.namelist())
    rows, n_try, n_fund = [], 0, 0
    n_big, n_big_ok = 0, 0
    prev_in_uni, prev_ok = 0, 0
    cmp, need_sic = [], []
    splits, stale_refs, new_entries = [], [], []
    sec_refreshed, sec_rejected = [], []
    def H_end(f): return f["hist"][f["last_fy"]]["end"]
    for k, u in uni.items():
        p = px.get(k) or {}
        price = p.get("price") if p.get("px_date") in (None, session) else None
        pv = prev.get(u["ticker"])
        prev_in_uni += pv is not None
        # Pré-filtre capitalisation avec la donnée Nasdaq (quand elle existe) pour éviter de lire 6 000 fichiers
        if pv is None and p.get("mcap") is not None and p["mcap"] < min_cap * 0.5: continue
        fn = f"CIK{u['cik']:010d}.json"
        if fn not in names:
            if pv: skip("dossier XBRL absent", u["ticker"])
            continue
        n_try += 1
        big = p.get("mcap") is not None and p["mcap"] >= min_cap
        n_big += big
        try:
            facts = json.loads(z.read(fn)).get("facts") or {}
            if u["ticker"] in DIAG: diagnose(facts, u["ticker"])
            f = fundamentals(facts)
        except Exception as e:
            skip("erreur de lecture XBRL", u["ticker"], f"{type(e).__name__}: {e}"[:200])
            continue
        if not f:
            if pv: skip("fondamentaux absents ou dernier rapport annuel de plus de 550 jours", u["ticker"])
            continue
        n_fund += 1
        n_big_ok += big
        prev_ok += pv is not None
        try:
            r = compute(f, price, p.get("mcap"))
            sh_sec, sh_src = sec_shares(f, r.get("_shares"))
            grp = mcap_group(u, f)
            # Contrôle : cours du fichier précédent × actions SEC  vs  capitalisation du fichier précédent
            if pv and pv.get("price") and pv.get("mcap_bn") and sh_sec:
                sec_bn = pv["price"] * sh_sec / 1e9
                cmp.append({"ticker": u["ticker"], "group": grp, "prev_mcap_bn": pv["mcap_bn"],
                            "sec_mcap_bn": round(sec_bn, 2), "gap_pct": round((sec_bn / pv["mcap_bn"] - 1) * 100, 1),
                            "actions": sh_src, "autres_titres": u.get("other_tickers") or []})
            if not price:
                if pv: skip("pas de cours de la séance", u["ticker"])
                continue
            # Capitalisation : Nasdaq du jour > actions de référence reprises (datées, ajustées des divisions)
            #                  > nouvelles sociétés : cours × actions SEC, sous garde-fous.
            split_flag, mcap_note = None, None
            if p.get("mcap"):
                mcap, mcap_src = p["mcap"], "nasdaq"
                ref = {"n": round(mcap / price), "date": session.isoformat(), "src": "nasdaq"}
            elif pv:
                ref = shares_ref_from_prev(pv, prev_session)
                if not ref:
                    skip("pas de nombre d'actions de référence dans le fichier précédent", u["ticker"]); continue
                fct, why = split_since_prev(price, pv, ref, f)
                if fct is None:
                    skip("division / regroupement d'actions non ajustable sûrement", u["ticker"], why); continue
                if fct != 1:
                    ref["n"] *= fct
                    ref["split"] = {"facteur": fct, "detecte_le": session.isoformat()}
                    split_flag = f"division / regroupement d'actions détecté (facteur {fct:g}) : nombre d'actions repris ajusté"
                    splits.append({"ticker": u["ticker"], "facteur": fct})
                    log(f"  {u['ticker']} : division / regroupement de facteur {fct:g} détecté et confirmé par la SEC")
                ref["n"] = round(ref["n"])
                # Rafraîchissement SEC : société américaine à un seul titre coté, nombre d'actions de la page de
                # garde d'un dépôt POSTÉRIEUR à la référence (< 200 jours), cohérent à ±15 % (rachats, émissions).
                # Au-delà, la référence est gardée et l'écart journalisé (classe d'actions, erreur XBRL…).
                if grp == "standard" and f.get("dei_shares") and f.get("dei_date"):
                    dd, rd = pdate(f["dei_date"]), (pdate(ref["date"]) if ref.get("date") else None)
                    if dd and 0 <= (TODAY - dd).days <= 200 and (rd is None or dd > rd):
                        ratio = f["dei_shares"] / ref["n"]
                        if SEC_REFRESH_RANGE[0] <= ratio <= SEC_REFRESH_RANGE[1]:
                            ref = {"n": round(f["dei_shares"]), "date": f["dei_date"], "src": "sec",
                                   "precedent": {"n": ref["n"], "date": ref.get("date"), "src": ref.get("src")}}
                            sec_refreshed.append(u["ticker"])
                        else:
                            sec_rejected.append({"ticker": u["ticker"], "ratio": round(ratio, 3),
                                                 "sec": round(f["dei_shares"]), "sec_date": f["dei_date"],
                                                 "reference": ref["n"], "reference_date": ref.get("date")})
                mcap, mcap_src = ref["n"] * price, ("sec" if ref.get("src") == "sec" else "reprise")
                age = (TODAY - pdate(ref["date"])).days if ref.get("date") else None
                mcap_note = (f"actions {'SEC (page de garde)' if ref['src'] == 'sec' else 'de référence ' + ref['src']} "
                             f"au {ref.get('date')} × clôture du {session.isoformat()}")
                if age is None or age > SHARES_REF_MAX_DAYS:
                    stale_refs.append({"ticker": u["ticker"], "date": ref.get("date"), "jours": age})
            else:
                mcap_sec = price * sh_sec if sh_sec else None
                if mcap_sec is None or mcap_sec < min_cap:
                    continue                                   # pas candidate à l'univers
                if grp != "standard":
                    skip("nouvelle société étrangère / ADR" if grp == "etranger_adr" else "nouvelle société à plusieurs titres cotés",
                         u["ticker"], f"cours × actions SEC = {mcap_sec/1e9:.1f} Md$ (non fiable sans Nasdaq)"); continue
                pf = f.get("public_float")
                if not pf:
                    skip("nouvelle société sans public float SEC", u["ticker"], f"cours × actions SEC = {mcap_sec/1e9:.1f} Md$"); continue
                # Nombre d'actions RÉCENT obligatoire (page de garde du dernier dépôt, < 200 jours) : un nombre
                # tiré du dernier rapport annuel ignore une division / un regroupement postérieur (cas ALIT 1:20).
                if not (f.get("dei_shares") and f.get("dei_date") and 0 <= (TODAY - pdate(f["dei_date"])).days <= 200):
                    skip("nouvelle société : nombre d'actions récent (page de garde SEC) absent", u["ticker"],
                         f"dernier nombre publié au {f.get('dei_date') or '—'}"); continue
                sh_sec, sh_src = f["dei_shares"], f"actions en circulation au {f['dei_date']} (page de garde SEC)"
                mcap_sec = price * sh_sec
                if mcap_sec < min_cap: continue
                # Cohérence avec résultat net / BPA dilué du dernier exercice : écart > ×2 = division,
                # regroupement ou erreur d'échelle impossible à ajuster sûrement -> société sautée.
                hl = f["hist"][f["last_fy"]]
                ni, eps = hl.get("net_income"), hl.get("eps")
                if ni and eps and (ni > 0) == (eps > 0):
                    implied = ni / eps
                    if not (0.5 <= sh_sec / implied <= 2):
                        skip("nouvelle société : nombre d'actions SEC incohérent avec résultat net / BPA", u["ticker"],
                             f"{sh_sec:,.0f} actions contre {implied:,.0f} implicites"); continue
                else:
                    skip("nouvelle société : nombre d'actions SEC invérifiable (résultat net ou BPA absent)", u["ticker"]); continue
                if mcap_sec > 5 * pf:
                    skip("nouvelle société : capitalisation > 5 × public float", u["ticker"],
                         f"{mcap_sec/1e9:.1f} Md$ contre public float {pf/1e9:.2f} Md$ au {f['public_float_date']}"); continue
                mcap, mcap_src = mcap_sec, "sec"
                ref = {"n": round(sh_sec), "date": f.get("dei_date") or H_end(f), "src": "sec"}
                mcap_note = f"{sh_src} × clôture du {session.isoformat()} (public float {pf/1e9:.2f} Md$ au {f['public_float_date']})"
            if mcap < min_cap: continue
            if pv is None: new_entries.append(u["ticker"])
            ev = evaluate(r)
            H = f["hist"]
            hist = {str(y): {kk: (r2(vv, 0) if isinstance(vv, float) and abs(vv) > 1000 else (r2(vv, 3) if isinstance(vv, float) else vv))
                             for kk, vv in H[y].items()} for y in sorted(H)}
            flag = None
            if r.get("valuation_note", "").startswith("valorisation incohérente"):
                flag = r["valuation_note"]
            elif r.get("split_factor"):
                flag = f"division d'actions détectée après le dernier 10-K (facteur {r['split_factor']}) : BPA et actions ajustés"
            elif p.get("mcap") and r.get("mcap_calc"):
                ratio = r["mcap_calc"] / p["mcap"]
                if ratio > 2 or ratio < 0.5: flag = "capitalisation incohérente (classes d'actions multiples ?) : vérifier PER et P/FCF"
            elif split_flag:
                flag = split_flag
            elif mcap_src == "reprise" and any(s["ticker"] == u["ticker"] for s in stale_refs):
                flag = f"nombre d'actions de référence de plus de {SHARES_REF_MAX_DAYS} jours : capitalisation à vérifier"
            # Secteur : Nasdaq du jour > criteria.json > dernier secteur connu (daté) > code SIC SEC
            ov = CRIT.get("sector_overrides", {}).get(u["ticker"]) or CRIT.get("sector_overrides", {}).get(k) or {}
            sector, industry, country = p.get("sector", ""), p.get("industry", ""), p.get("country", "")
            fin_sic, sector_src = None, None
            if ov.get("sector"):
                sector, sector_src = ov["sector"], {"src": "criteria.json"}
            elif sector:
                sector_src = {"src": "nasdaq", "date": TODAY.isoformat()}
            elif pv and pv.get("sector"):
                sector, industry = pv["sector"], pv.get("industry", "")
                country = country or pv.get("country", "")
                fin_sic = pv.get("fin_sic")
                old = pv.get("sector_src") or {"src": "nasdaq", "date": prev_file_date}
                sector_src = {"src": "repris", "date": old.get("date"), "origine": "nasdaq"} if old.get("src") == "nasdaq" else old
            row = {
                "ticker": u["ticker"], "cik": u["cik"], "name": u["name"], "exchange": u["exchange"],
                "sp500": k in sp, "sector": sector, "industry": industry, "country": country,
                "sector_src": sector_src, "fin_sic": fin_sic,
                "price": r2(price), "price_date": (p.get("px_date") or session).isoformat(),
                "mcap_bn": r2(mcap / 1e9, 1), "mcap_source": mcap_src,
                "mcap_note": mcap_note, "shares_ref": ref,
                "currency": f["currency"], "last_fy": f["last_fy"],
                "last_fy_end": H[f["last_fy"]]["end"],
                "metrics": {kk: (r2(vv) if isinstance(vv, float) else vv) for kk, vv in r.items()
                            if kk != "mcap_calc" and not kk.startswith("_")},
                "quality_fails": ev["quality"]["fails"], "quality_missing": ev["quality"]["missing"],
                "price_fails": ev["price"]["fails"],
                "checks": {**ev["quality"]["checks"], **ev["price"]["checks"]},
                "lists": ev["lists"], "flag": flag, "hist": hist,
            }
            if not sector_src: need_sic.append(row)
            rows.append(row)
        except Exception as e:
            skip("erreur de calcul", u["ticker"], f"{type(e).__name__}: {e}"[:200])
    log(f"Fondamentaux lus : {n_fund}/{n_try} dossiers · retenues (≥ {CRIT['universe']['min_market_cap_bn_usd']} Md$) : {len(rows)}")
    by_ex = {}
    for x in rows: by_ex[x["exchange"]] = by_ex.get(x["exchange"], 0) + 1
    log("Sociétés retenues par place : " + json.dumps(by_ex, ensure_ascii=False))
    log(f"Nouvelles entrées dans l'univers ({len(new_entries)}) : " + ", ".join(
        f"{x['ticker']} {x['mcap_bn']} Md$" for x in rows if x["ticker"] in set(new_entries)))
    log(f"Actions rafraîchies par la SEC (page de garde postérieure à la référence) : {len(sec_refreshed)} · "
        f"écarts > 15 % non appliqués : {len(sec_rejected)}")
    for r in sorted(sec_rejected, key=lambda r: -abs(r["ratio"] - 1))[:15]:
        log(f"    {r['ticker']:7s} SEC {r['sec']:,} au {r['sec_date']} / référence {r['reference']:,} au {r['reference_date']} (×{r['ratio']})")
    if splits: log(f"Divisions / regroupements ajustés : {splits}")
    if stale_refs: log(f"Actions de référence de plus de {SHARES_REF_MAX_DAYS} jours : {len(stale_refs)}")
    for t in (os.environ.get("CASE_TICKERS") or "BABA,VALE,BRK-B,CWEN,ONC,NBTX").split(","):
        x = next((y for y in rows if y["ticker"] == t), None)
        why = next((m for m, ts in skipped.items() if t in ts), None)
        log(f"  [cas {t}] " + (f"retenue · capi {x['mcap_bn']} Md$ ({x['mcap_source']} : {x['mcap_note']}) · secteur {x['sector']}"
                              if x else f"absente · {why or 'sous le seuil ou hors univers'}"))

    # ---------------------------------------------------------------- Secteur par code SIC (sociétés sans historique)
    sector_missing = []
    # Le code SIC ne sert qu'à repérer la finance (6000-6799) pour le filtre banques / assurances.
    if need_sic: log(f"Secteur : {len(need_sic)} sociétés sans secteur Nasdaq ni historique → code SIC SEC (finance uniquement)")
    for row in need_sic:
        try:
            s = sic_sector(row["cik"])
        except Exception as e:
            s = None; log(f"  ! SIC {row['ticker']} : {e}")
        if s and s["fin_sic"]:
            row.update(sector="Finance", industry=s["industry"], fin_sic=True,
                       sector_src={"src": "sic", "sic": s["sic"], "date": TODAY.isoformat()})
        else:
            if s: row.update(fin_sic=False, industry=s["industry"])
            sector_missing.append(row["ticker"])
            log(f"  - {row['ticker']} : secteur non trouvé, laissé vide" + (f" (SIC {s['sic']}, hors finance)" if s else ""))

    # ---------------------------------------------------------------- Contrôle de la capitalisation de secours
    mc = mcap_comparison(cmp, prev_meta, min_cap) if cmp else None
    if mc:
        json.dump(mc, open(os.path.join(OUT, "mcap_comparison.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        log(f"CONTRÔLE CAPITALISATION (cours × actions SEC vs {mc['reference']}) :")
        for g, s in [("total", mc["total"])] + list(mc["groupes"].items()):
            log(f"  {g:18s} n={s['n']:5d}  écart médian={s['ecart_median_pct']} %  >10 %={s['plus_de_10pct']}  "
                f"passent sous {CRIT['universe']['min_market_cap_bn_usd']} Md$={s['passent_sous_seuil']}")
        for c in mc["ecarts_sup_10pct"][:25]:
            log(f"    {c['ticker']:7s} {c['group']:18s} {c['gap_pct']:+8.1f} %  Nasdaq {c['prev_mcap_bn']} Md$ / SEC {c['sec_mcap_bn']} Md$ ({c['actions']})")

    # ---------------------------------------------------------------- Contrôle qualité (corrigé, pas assoupli)
    cov_nasdaq = n_big_ok / n_big if n_big else None
    cov_prev = prev_ok / prev_in_uni if prev_in_uni else None
    if cov_prev is not None:
        cov_f, basis, thr_f = cov_prev, "sociétés du fichier précédent toujours cotées", dq["min_fundamental_coverage"]
    elif cov_nasdaq is not None:
        cov_f, basis, thr_f = cov_nasdaq, "sociétés ≥ seuil selon Nasdaq", dq["min_fundamental_coverage_nasdaq"]
    else:
        cov_f, basis, thr_f = None, "non mesurable", None
    log(f"Couverture des fondamentaux : {cov_f:.1%} ({basis})" if cov_f is not None else "Couverture des fondamentaux : non mesurable")
    if cov_px < dq["min_price_coverage"]:
        errors.append(f"Couverture des cours de la séance du {session} trop faible : {cov_px:.1%} (seuil {dq['min_price_coverage']:.0%})")
    if cov_f is None:
        errors.append("Couverture des fondamentaux non mesurable (ni fichier précédent, ni capitalisations Nasdaq)")
    elif cov_f < thr_f:
        errors.append(f"Couverture des fondamentaux trop faible : {cov_f:.1%} (seuil {thr_f:.0%}, base : {basis})")
    if len(rows) < dq["min_universe_size"]: errors.append(f"Univers anormalement petit : {len(rows)} sociétés")
    if prev and len(rows) < (1 - dq["max_universe_drop"]) * len(prev):
        errors.append(f"Univers en baisse de plus de {dq['max_universe_drop']:.0%} : {len(rows)} sociétés contre {len(prev)} dans le fichier précédent")
    miss = sum(1 for x in rows if x["quality_missing"] >= 3)
    if rows and miss / len(rows) > 0.25:
        errors.append(f"{miss} sociétés ({miss/len(rows):.0%}) ont 3 critères qualité ou plus sans donnée")

    # Métadonnées pour la fiche (logo, création, pays, description) — jamais bloquant
    try:
        import metadata
        store = metadata.enrich(rows, log)
        json.dump(store, open(os.path.join(OUT, "companies.json"), "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    except Exception as e:
        log(f"  ! Métadonnées indisponibles ({e}) : la fiche restera sans logo ni description")

    # Taux de change EUR/USD de référence BCE (page Portefeuille) — jamais bloquant
    fx = None
    try:
        xml = get("https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml", ua="Mozilla/5.0 Stock-Ing", timeout=(10, 30)).text
        d_ = re.search(r"time=['\"]([\d-]+)['\"]", xml); u_ = re.search(r"currency=['\"]USD['\"]\s+rate=['\"]([\d.]+)['\"]", xml)
        if u_:
            fx = {"usd_per_eur": float(u_.group(1)), "date": d_.group(1) if d_ else None, "source": "BCE (taux de référence)"}
            log(f"Change BCE : 1 EUR = {fx['usd_per_eur']} USD ({fx['date']})")
    except Exception as e:
        log(f"  ! Taux BCE indisponible ({e}) : la page Portefeuille utilisera sa source de secours")

    rows.sort(key=lambda x: (x["quality_fails"] + x["price_fails"], -(x["mcap_bn"] or 0)))
    counts = {L: sum(1 for x in rows if L in x["lists"]) for L in "ABCD"}
    def tally(key):
        out = {}
        for x in rows:
            v = x[key]["src"] if isinstance(x[key], dict) else (x[key] or "aucun")
            out[v] = out.get(v, 0) + 1
        return out
    sources = ["SEC EDGAR companyfacts (10-K / 20-F)", "SEC company_tickers_exchange"] + price_src + \
              ["github.com/datasets/s-and-p-500-companies"] + (["SEC submissions (code SIC)"] if need_sic else [])
    n_skipped = sum(len(v) for v in skipped.values())
    log(f"Sociétés sautées : {n_skipped} " + json.dumps({kk: len(v) for kk, v in skipped.items()}, ensure_ascii=False))
    meta = {"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "session_date": session.isoformat(), "session_source": session_src, "expected_session": expected.isoformat(),
            "n": len(rows), "sp500_tagged": sum(1 for x in rows if x["sp500"]), "lists": counts,
            "coverage": {"prices": round(cov_px, 3), "fundamentals": round(cov_f, 3) if cov_f is not None else None,
                         "fundamentals_basis": basis,
                         "fundamentals_nasdaq": round(cov_nasdaq, 3) if cov_nasdaq is not None else None,
                         "thresholds": {"prices": dq["min_price_coverage"], "fundamentals": thr_f}},
            "prices_stale": n_stale, "prices_undated": n_undated,
            "mcap_sources": tally("mcap_source"), "sector_sources": tally("sector_src"), "sector_missing": sector_missing,
            "skipped": {"total": n_skipped, "par_motif": {kk: len(v) for kk, v in skipped.items()},
                        "tickers": {kk: v[:100] for kk, v in skipped.items()}},
            "mcap_check": {kk: vv for kk, vv in mc.items() if kk != "ecarts_sup_10pct"} if mc else None,
            "shares_sec_refresh": {"ecart_max": SEC_REFRESH_RANGE, "n_rafraichies": len(sec_refreshed),
                                   "n_ecarts_non_appliques": len(sec_rejected), "ecarts": sec_rejected[:200]},
            "by_exchange": by_ex, "new_entries": new_entries, "splits_adjusted": splits,
            "shares_ref_stale": {"limite_jours": SHARES_REF_MAX_DAYS, "n": len(stale_refs), "societes": stale_refs[:200]},
            "sources": sources, "criteria_version": CRIT["version"], "fx": fx, "errors": errors, "log": LOG[-60:]}
    json.dump({"meta": meta, "rows": rows}, open(os.path.join(OUT, "screen.json"), "w", encoding="utf-8"),
              ensure_ascii=False, separators=(",", ":"))
    json.dump(meta, open(os.path.join(OUT, "meta.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    log(f"Listes : {counts}")
    for t in (os.environ.get("CHECK_TICKERS") or "AAPL,V,DPZ,KO,GOOGL,TTE").split(","):
        x = next((y for y in rows if y["ticker"] == t), None)
        if x: log(f"  [{t}] FY{x['last_fy']} capi {x['mcap_bn']} Md$ ({x['mcap_source']}) secteur={x['sector']} ({x['sector_src']}) "
                  f"{json.dumps(x['metrics'], ensure_ascii=False)[:300]} listes={x['lists']} flag={x['flag']}")
        else: log(f"  [{t}] absent")
    if errors:
        open(os.path.join(OUT, "errors.txt"), "w", encoding="utf-8").write("\n".join(errors))
        log("ERREURS QUALITÉ DES DONNÉES :\n  - " + "\n  - ".join(errors))
        sys.exit(1)


if __name__ == "__main__":
    main()

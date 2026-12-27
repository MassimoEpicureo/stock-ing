"""Diagnostic temporaire des sources UE (branche d'essai uniquement)."""
import requests, time, json, io, csv, os
B={"User-Agent":"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"}
U={"User-Agent":os.environ.get("SEC_USER_AGENT","Stock-Ing")}
t=int(time.time())
def show(j):
    for x in j["timeseries"]["result"]:
        k=x["meta"]["type"][0]; v=[(q["asOfDate"],q["reportedValue"]["raw"]) for q in x.get(k) or [] if q]
        print("   ",k,v)
base="annual%s"
N="TotalRevenue OperatingRevenue CostOfRevenue GrossProfit TotalExpenses OperatingExpense EBIT EBITDA PretaxIncome TaxProvision InterestExpense NetIncome NetIncomeCommonStockholders NetIncomeContinuousOperations DilutedEPS BasicEPS NormalizedDilutedEPS DilutedAverageShares BasicAverageShares ShareIssued OrdinarySharesNumber OperatingIncome TotalOperatingIncomeAsReported NetPremiumsEarned".split()
for s in ("MC.PA","AC.PA","BNP.PA","KO"):
    for host,ex in (("query1",""),("query2","&symbol="+s)):
        r=requests.get(f"https://{host}.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/{s}?type={','.join(base%n for n in N)}{ex}&period1=1400000000&period2={t}",headers=B,timeout=30)
        print("==",s,host,r.status_code)
        if r.ok: show(r.json())
        time.sleep(1)
        if s!="MC.PA": break
for ty in ("annualTotalRevenue","trailingTotalRevenue","quarterlyTotalRevenue"):
    r=requests.get(f"https://query2.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/MC.PA?type={ty}&period1=1400000000&period2={t}",headers=B,timeout=30); print("SEUL",ty,r.status_code,r.text[:700]); time.sleep(1)
print("== filings.xbrl.org")
S=requests.Session(); S.headers.update(U)
for u in ("https://filings.xbrl.org/indexes/filings-2025.json","https://filings.xbrl.org/api/filings?page%5Bsize%5D=1","https://filings.xbrl.org/969500TPU5T3HA5D1F11/2024-12-31/ESEF/FR/0/bvi-2024-12-31-0-fr.json","https://filings.xbrl.org/indexes/filings-2025.json","https://filings.xbrl.org/2EULGUTUI56JI9SAL165/2024-12-31/ESEF/LU/0/mt-2024-12-31-en.json","https://filings.xbrl.org/indexes/filings-2021.json"):
    a=time.time()
    try: r=S.get(u,timeout=(20,90)); print(u[24:90],r.status_code,len(r.content),r.headers.get("Server"),r.headers.get("Retry-After"),round(time.time()-a,1),"s")
    except Exception as e: print(u[24:90],type(e).__name__,str(e)[:160],round(time.time()-a,1),"s")
    time.sleep(5)
print("== data.gouv.fr")
x=requests.get("https://www.data.gouv.fr/api/1/datasets/r/fa2f5fa6-8f15-4b73-aae9-38d1ba0a19ba",headers=U,timeout=60).content.decode("utf-8-sig")
R=[r for r in csv.DictReader(io.StringIO(x),delimiter=";" if x.split("\n",1)[0].count(";")>5 else ",") if r["mic"]=="XPAR"]
print(len(R),{k:sum(bool(r[k]) for r in R) for k in ("lei","nb_actions","esef_date_cloture","esef_chiffre_affaires","esef_resultat_net_part_groupe","esef_lien_rapport","amf_rapport_annuel_url")})
for r in R:
    if r["isin_principal"] in ("FR0000121014","FR0000120404"): print({k:v for k,v in r.items() if k.startswith("esef") or k in("nb_actions","date_nb_actions","source_nb_actions")})

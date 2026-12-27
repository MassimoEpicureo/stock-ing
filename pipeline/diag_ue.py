"""Diagnostic temporaire des sources UE (branche d'essai uniquement)."""
import requests, time, json, io, os, zipfile
U={"User-Agent":os.environ.get("SEC_USER_AGENT","Stock-Ing")}
def g(u,**k):
    a=time.time()
    try: r=requests.get(u,headers=U,timeout=(20,120),**k); print("GET",u[:170],r.status_code,len(r.content),round(time.time()-a,1),"s"); return r
    except Exception as e: print("ERR",u[:170],str(e)[:200])
base=None
for h in ("https://www.info-financiere.gouv.fr","https://info-financiere.gouv.fr","https://www.info-financiere.fr"):
    r=g(h+"/api/explore/v2.1/catalog/datasets?limit=20")
    if r is not None and r.ok:
        base=h
        for d in r.json()["results"]: print("DS",d["dataset_id"],d["metas"]["default"].get("records_count"),d["metas"]["default"].get("license"),[(f["name"],f["type"],f.get("label")) for f in d["fields"]])
        break
if base:
    ds=r.json()["results"][0]["dataset_id"]
    for q in ("IOG4E947OATN0KJYSD45","969500QZC2Q0TK11NV07"):
        r=g(f"{base}/api/explore/v2.1/catalog/datasets/{ds}/records?where=%22{q}%22&limit=3"); print(r.text[:2500] if r is not None else "")
for u in ("https://fr.ftp.opendatasoft.com/datadila/INFOFI/156/8888/01/FC156622038_20260331.xbri","https://fr.ftp.opendatasoft.com/datadila/INFOFI/142/8888/01/FC142621265_20260327.zip"):
    r=g(u)
    if r is not None and r.ok:
        z=zipfile.ZipFile(io.BytesIO(r.content))
        for i in z.infolist():
            if not i.is_dir(): print("  ",i.filename,i.file_size)
        x=next(i for i in z.infolist() if i.filename.lower().endswith((".xhtml",".html",".htm"))); t=z.read(x).decode("utf8","replace")
        import re
        for p in (r"<ix:nonFraction[^>]*ifrs-full:Revenue\"[^>]*>.{0,200}",r"<xbrli:context .{0,500}",r"<xbrli:unit .{0,200}",r"<ix:nonFraction[^>]*PurchaseOfProperty[^>]*>.{0,120}"):
            print("   >>",[m[:420] for m in re.findall(p,t,re.S)[:2]])

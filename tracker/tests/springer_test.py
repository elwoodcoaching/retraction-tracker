import os,sys,json
import tempfile;_T=tempfile.mkdtemp();os.environ.update(TRACKER_STATE=_T+"/st",TRACKER_SITE_DATA=_T+"/site",SW_PAUSE="0")
sys.path.insert(0,os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import springerwatch as w,pagewatch,deepread,common,urllib.error,io
S=["Sentence number %d explains a separate detail of how the trial was organised in the clinics."%i for i in range(20)]
R=["The treatment group improved by 12.4% (p < 0.05, n = 240) compared with controls.","There was no significant effect of dose on mortality in the older participants.","Mean blood pressure fell from 1,204 to 998 units over the study period."]
def xml(body,note=""):
    ps="".join(f"<p>{s.replace('<','&lt;')}<sup><xref ref-type='bibr'>3</xref></sup></p>" for s in body)
    return f"""<article xmlns:mml="m"><front><article-meta><article-id pub-id-type="doi">10.1/x</article-id><title-group><article-title>T</article-title></title-group><abstract><p>{note} We studied an effect of treatment across many different clinics in 2019.</p></abstract></article-meta></front><body><sec><title>Results</title>{ps}<p>The model <inline-formula><mml:math>x+1</mml:math></inline-formula> held in all of the forty clinics examined here (Fig. <xref>2</xref>).</p><table-wrap><table><tr><td>5</td></tr></table></table-wrap></sec><sec><title>Competing interests</title><p>The authors declare no competing interests in relation to this work.</p></sec></body></article>""".encode()
def page(body,extra="",coi="The authors declare no competing interests in relation to this work."):
    ps="".join(f"<p>{s.replace('<','&lt;')}<sup><a data-track-action='reference anchor' href='/articles/x#ref-CR3'>3</a></sup></p>" for s in body)
    return f"""<html><head><meta name="citation_title" content="T"><script>var a="<p>junk";</script></head><body><nav><p>Menu 77</p></nav>{extra}<section data-title="Abstract"><div class="c-article-section"><h2>Abstract</h2><div class="c-article-section__content"><p>We studied an effect of treatment across many different clinics in 2019.</p></div></div></section><section data-title="Results"><h2>Results</h2>{ps}<p>The model <span class="mathjax-tex">\\(x+1\\)</span> held in all of the forty clinics examined here (Fig. <a href="/articles/x#Fig2">2</a>).</p><figure><p>cap 9</p></figure></section><section data-title="Ethics declarations"><h3>Competing interests</h3><p>{coi}</p></section></body></html>""".encode()
base=S+R
P={"same":page(base),"dash":page([s.replace("12.4%","12.4 %").replace("p < 0.05","p&nbsp;< .05".replace("&nbsp;","\u00a0")) for s in base]),
"number":page([s.replace("12.4%","18.4%") for s in base]),"neg":page([s.replace("There was no significant","There was a significant") for s in base]),
"coi":page(base,coi="The authors declare competing interests in relation to this work, as listed."),
"early":page(base,"<p>This version is subject to further edits and will be replaced automatically by the final Version of Record.</p>"),
"corr":page(base,"<ul class='c-article-change-list'></ul>"),"abs":page([]),"gone":None,"down":503}
X={k:xml(base) for k in P}; D={k:"2025-01-01T00:00:00Z" for k in P}
P["moved"]=None;X["moved"]=xml(base);D["moved"]="2025-01-01T00:00:00Z"
for k,v in dict(new=page(base),wbedit=page([s.replace("12.4%","18.4%") for s in base]),nowb=page(base),wbslow=page(base)).items(): P[k]=v;X[k]=xml(base);D[k]="2026-12-27T00:00:00Z"
CHAL=b"<html><head><title>Client Challenge</title></head><body></body></html>"
ids={k:i+1 for i,k in enumerate(P)};rev={v:k for k,v in ids.items()}
def grab(u,*a,**k):
    import re
    if "list-type" in u:
        n=int(re.search(r"PMC(\d+)\.",u).group(1)); return 200,f"<Key>PMC{n}.1/PMC{n}.1.xml</Key><LastModified>{D[rev[n]]}</LastModified>".encode(),""
    n=int(re.search(r"PMC(\d+)\.",u).group(1)); return 200,X[rev[n]],""
WB="old"
def http(u,**k):
    if "/cdx/" in u:
        if "nowb" in u: return "ok",200,u,b"20261201000000 2400\n"
        if "wbslow" in u: return "error",504,u,b""
        return "ok",200,u,b"20260101000000 90000\n20261110000000 95000\n20261220000000 2400\n"
    if "/web/2" in u: assert "/20261110000000id_/" in u,u; return "ok",200,u,P["same"]
    if u=="https://home.example/other-address": return "ok",200,u,P["same"]
    v=P[u.rsplit("/",1)[1]]
    return ("missing",404,u,b"") if v is None else ("error",503,u,b"") if v==503 else ("ok",200,u,v)
common.crossref=lambda p,**k:{"message":{"resource":{"primary":{"URL":"https://home.example/other-address" if "moved" in p else w.page_url(p.replace("works/",""))}}}}
deepread.grab=grab;pagewatch.http=http;w.kv_set  # stubs
real=w.deepread.announced;w.deepread.announced=lambda d,*a:False
c=common.db();c.executescript(w.SCHEMA);c.executescript(pagewatch.SCHEMA)
for k,i in ids.items(): c.execute("INSERT INTO sw(doi,pmc,cites,state) VALUES(?,?,?,'new')",("10.1186/"+k,i,1))
w.check(c,w.Budget(5)); st=dict(c.execute("SELECT doi,state FROM sw")); print(st)
exp=dict(same="same",dash="same",number="differs",neg="differs",coi="differs",early="early",corr="corrected",abs="unreadable",gone="page-missing",moved="same",down="new",new="same",wbedit="differs",nowb="no-copy",wbslow="new")
for k,v in exp.items(): assert st["10.1186/"+k]==v,(k,st["10.1186/"+k],v)
for d,f in c.execute("SELECT doi,finding FROM sw WHERE state='differs'"): print(d,w.verdict(json.loads(f)["edits"]),[(e['type'],e['numbers_were'],e['numbers_now']) for e in json.loads(f)["edits"]])
w.send(c,w.Budget(5)); assert c.execute("SELECT COUNT(*) FROM changes").fetchone()[0]==0; print("one visit: nothing sent")
c.execute("UPDATE sw SET first='2026-12-20T00:00:00' WHERE strikes=1"); w.check(c,w.Budget(5)); w.send(c,w.Budget(5))
for r in c.execute("SELECT doi,severity,summary FROM changes"): print(r)
assert c.execute("SELECT COUNT(*) FROM changes").fetchone()[0]==5
# pattern hold
c.executemany("INSERT INTO sw(doi,pmc,cites,state,strikes,finding) VALUES(?,?,1,'differs',2,'{}')",[(f"10.1/z{i}",i) for i in range(60)]); assert w.held(c); print("pattern held")
c.execute("DELETE FROM sw WHERE doi LIKE '10.1/z%'"); w.write_site(c); w.look  
# outage bug replay
pagewatch.http=__import__("importlib").reload(pagewatch).http
import urllib.request
class E: pass
def bad(*a,**k): raise urllib.error.HTTPError("u",503,"x",{},io.BytesIO(b"This Springer Nature service is currently unavailable"))
o=urllib.request.urlopen; urllib.request.urlopen=bad
print("plain 503:",pagewatch.http("https://link.springer.com/a")[:2])
def cf_(*a,**k): raise urllib.error.HTTPError("u",503,"x",{},io.BytesIO(b"<title>Just a moment</title>"))
urllib.request.urlopen=cf_; urllib.request.urlopen=lambda *a,**k: type("R",(),dict(status=200,read=lambda s,n:CHAL,geturl=lambda s:"u",__enter__=lambda s:s,__exit__=lambda s,*a:None))(); print("Client Challenge page:",pagewatch.http("https://x/a")[:2]); urllib.request.urlopen=cf_
print("robot check 503:",pagewatch.http("https://x/a")[:2]); urllib.request.urlopen=o
c.execute("CREATE TABLE IF NOT EXISTS main.priority(doi TEXT PRIMARY KEY, score REAL, why TEXT)");c.execute("CREATE TABLE IF NOT EXISTS main.prominence(doi TEXT PRIMARY KEY, prominent INTEGER)")
c.executemany("INSERT INTO sc.scope(doi,field,year,cites) VALUES(?,1,2020,5)",[("10.1007/a",),("10.1007/b",),("10.1016/c",)])
N=common.now_iso()
c.execute("INSERT INTO pw_page(doi,checked,status,state) VALUES('10.1007/a',?,503,'blocked')",(N,))
c.execute("INSERT INTO pw_page(doi,checked,status,state,title_h) VALUES('10.1007/b',?,503,'ok','h')",(N,))
c.execute("INSERT INTO pw_page(doi,checked,status,state) VALUES('10.1016/c',?,403,'blocked')",(N,))
print("due before:",pagewatch.due(c,"pw_page",10))
pagewatch.fetch_page=lambda d:(d,"error",503,"u",None,None)
pagewatch.run_pages(c,common.Budget(5)); 
for r in c.execute("SELECT doi,checked,status,state FROM pw_page"): print(r)

"""Plan latency at the data limits (300 deployments, 100 packages x 30 releases with `requires`,
600 advisories, 30 packages per deployment, about 15k open exposures): the first plans must
answer well inside the 1 s request limit.
usage: latency_world.py [seed [requires-density [port]]]   (service on 127.0.0.1:<port>, default 8080)"""
import http.client, json, uuid, sys, threading, time
HOST='127.0.0.1'; PORT=int(sys.argv[3]) if len(sys.argv) > 3 else 8080
AUTO=object()
FAILS=[]; NPASS=[0]
def call(method, path, body=None, tok=None, key=AUTO, raw=None, headers=None, timeout=15, port=None):
    h={}
    if tok is not None: h['Authorization']='Bearer '+tok
    keyed = method=='POST' and not path.startswith('/_test') 
    if key is AUTO:
        if keyed: h['Idempotency-Key']=uuid.uuid4().hex
    elif key is not None:
        h['Idempotency-Key']=key
    data=None
    if raw is not None: data=raw if isinstance(raw,bytes) else raw.encode()
    elif body is not None: data=json.dumps(body).encode()
    if data is not None: h['Content-Type']='application/json'
    if headers: h.update(headers)
    c=http.client.HTTPConnection(HOST, port or PORT, timeout=timeout)
    t=time.time()
    c.request(method,path,body=data,headers=h)
    r=c.getresponse(); txt=r.read(); c.close()
    el=time.time()-t
    try: js=json.loads(txt) if txt else None
    except Exception: js=txt
    call.last_elapsed=el
    return r.status, js
FEED='FEED'; SCAN='SCAN'; OPS='OPS'

def ok(name, cond, detail=''):
    if not cond:
        print('FAIL:', name, str(detail)[:300]); sys.exit(1)


def summary():
    return call('GET', '/summary', tok=OPS)[1]


import random, time, json, sys, itertools
from concurrent.futures import ThreadPoolExecutor
seed=int(sys.argv[1]) if len(sys.argv)>1 else 1
rng=random.Random(seed)
ECOS=['plain','wren','heron','crane']
NT,ND,NPK,NV=20,300,25,30   # NPK packages per ecosystem -> 100 packages
REQP=float(sys.argv[2]) if len(sys.argv)>2 else 0.35
def ver(e,j): return {'plain':f'1.{j}.0','wren':f'1.{j}.0','heron':f'1.{j}','crane':f'1.{j}-1'}[e]
teams=[{"team_id":f"t{i}","token":f"tok{i}"} for i in range(NT)]
deps=[{"deployment_id":f"dep{i:03d}","team_id":f"t{i%NT}","criticality":rng.randint(1,5),"windows":sorted(rng.sample(range(7),rng.randint(1,7)))} for i in range(ND)]
r=call('POST','/_test/reset',{"teams":teams,"deployments":deps,"feed_token":FEED,"scanner_token":SCAN,"ops_token":OPS},timeout=30); assert r[0]==204
PK=[(e,f'p{n:02d}') for e in ECOS for n in range(NPK)]
REQ={}   # (e,p,j)->[(q,i,f)]
lat={}
def T(kind,*a,**kw):
    t=time.time(); r=call(*a,**kw); lat.setdefault(kind,[]).append(time.time()-t); return r
rels=[]
for (e,p) in PK:
    for j in range(NV):
        rq=[]
        if rng.random()<REQP:
            for q in rng.sample([x for x in range(NPK) if f'p{x:02d}'!=p],rng.randint(1,2)):
                i=rng.randint(0,NV-1); f=i+rng.randint(1,NV)
                lo=None if rng.random()<.3 else i; hi=None if rng.random()<.2 or f>=NV else f
                if lo is not None and hi is not None and lo>=hi: hi=None
                rq.append((f'p{q:02d}',lo,hi))
        REQ[(e,p,j)]=rq
        rels.append((e,p,j,rq))
def mk(a):
    e,p,j,rq=a
    b={"ecosystem":e,"package":p,"version":ver(e,j),"day":0,"requires":[{"package":q,"range":{"introduced":None if lo is None else ver(e,lo),"fixed":None if hi is None else ver(e,hi)}} for q,lo,hi in rq]}
    return T('release','POST','/releases',b,tok=FEED)
t=time.time()
with ThreadPoolExecutor(30) as ex: rs=list(ex.map(mk,rels))
bad=[r for r in rs if r[0]!=201]; ok('3000 releases with requires',not bad,bad[:2]); print('releases',round(time.time()-t,1),'s')
ADV=[]
for i in range(600):
    e,p=rng.choice(PK); rr=[];lo=0
    for _ in range(rng.randint(1,4)):
        a=lo+rng.randint(0,3); b=a+rng.randint(1,6); lo=b
        if b>=NV: break
        rr.append((a,b))
    if not rr: rr=[(0,6)]
    ADV.append((f"ADV{i:04d}",e,p,rr,rng.randint(0,100)))
def mka(a):
    aid,e,p,rr,sev=a
    return T('adv','POST','/advisories',{"advisory_id":aid,"ecosystem":e,"package":p,"ranges":[{"introduced":ver(e,x),"fixed":ver(e,y)} for x,y in rr],"severity":sev,"likelihood":5,"day":0},tok=FEED)
with ThreadPoolExecutor(30) as ex: ar=list(ex.map(mka,ADV))
ok('advisories',all(r[0]==201 for r in ar),[r for r in ar if r[0]!=201][:2])
ADVBY={}
for a in ADV: ADVBY.setdefault((a[1],a[2]),[]).append(a)
cur={}
def mks(d):
    ps=rng.sample(PK,30); cur[d['deployment_id']]={x:rng.randint(0,NV-1) for x in ps}
    return T('scan','POST',f"/deployments/{d['deployment_id']}/scans",{"day":0,"packages":[{"ecosystem":e,"package":p,"version":ver(e,j)} for (e,p),j in cur[d['deployment_id']].items()]},tok=SCAN)
with ThreadPoolExecutor(30) as ex: sr=list(ex.map(mks,deps))
ok('scans',all(r[0]==200 for r in sr),[r for r in sr if r[0]!=200][:2])
print('summary',summary())
for day, slots in ((1, 300), (2, 1000), (3, 300)):
    t = time.time()
    s, b = call('POST', '/plans', {"day": day, "slots": slots}, tok=OPS, timeout=60)
    took = time.time() - t
    print("plan day", day, "slots", slots, "->", s, len(b['plan']['upgrades']) if s == 201 else b, round(took, 2), "s")
    ok('plan under the limit', s == 201 and took < 1.0, (s, took))

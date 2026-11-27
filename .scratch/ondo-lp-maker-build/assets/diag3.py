import sys, collections
sys.argv=[sys.argv[0],"--open","2026-11-24 18:30","--switch","2026-11-26 20:00","--only","baseline","--set","risk.unhedged_alarm_usd=1e9"]
import importlib.util as u
spec=u.spec_from_file_location("sg",".scratch/ondo-lp-maker-build/assets/session_gate.py"); sg=u.module_from_spec(spec); spec.loader.exec_module(sg)
from entropy_arb.maker import gate
orig=gate._run
def run(sc):
    r,f=orig(sc)
    tr=[s for s in r.trace if r.weekend.open_ts<=s.ts<r.weekend.close_ts]
    n=len(tr); q=sum(1 for s in tr if s.open_bids or s.open_asks)
    print(f"in-window steps {n}, steps w/ quotes {q} ({q/n:.1%}), mid None {sum(s.mid is None for s in tr)}")
    # time-weighted risk: active intervals per trigger
    on={}; dur=collections.Counter()
    for e in r.ledger.events("risk_level"):
        k=(e["level"],e["trigger"])
        if e["active"]: on.setdefault(k,e["ts"])
        elif k in on: dur[k]+=e["ts"]-on.pop(k)
    for k,t in on.items(): dur[k]+=r.weekend.close_ts-t
    span=r.weekend.close_ts-r.weekend.open_ts
    for k,d in dur.most_common(): print("risk",k,f"{d/3600:.1f}h {d/span:.1%}")
    for e in r.ledger.events("risk_level"):
        if e["level"] in("L2","L3"): print("L2+",{k:e[k] for k in e.keys() if k not in("id",)})
    # unhedged episodes: |ondo booked + hedge booked| * mid
    ep=[];cur=None
    for s in r.trace:
        u=abs(s.ondo_booked+s.hedge_booked)*(s.mid or 0)
        if u>150 and cur is None: cur=s.ts
        elif u<=150 and cur is not None: ep.append(s.ts-cur); cur=None
    ep.sort(); print("unhedged>$150 episodes",len(ep),"longest s",[round(x) for x in ep[-5:]], ">10s:",sum(x>10 for x in ep))
    print("max |ondo pos| $", round(max(abs(s.ondo_booked)*(s.mid or 0) for s in r.trace)))
    ev=collections.Counter(e["kind"] for e in r.ledger.events())
    print(dict(ev))
    return r,f
gate._run=run; sg._run=run
sg.main()

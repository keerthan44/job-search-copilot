import json,sys
sys.path.insert(0,'docs'); sys.argv=[sys.argv[0]]+sys.argv[1:]
import pilot_lab as L
p=sys.argv[1]; ans=L.load(p)
for at,g in L.GOLD.items():
    if at not in ans: continue
    a,rule=L.guard(L.BY_AT[at],ans[at])
    if L.key(a) not in g['ok']:
        row=L.BY_AT[at]; c={x['i']:x.get('text','') for x in row['candidates']}
        k=L.key(a); txt=c.get(a.get('index'),'')[:30] if a.get('action')=='click' else ''
        print(f"#{g['n']:3} got {k:9} {txt!r:32} rule={rule}  want {g['ok']}  {row['url'][8:60]}")

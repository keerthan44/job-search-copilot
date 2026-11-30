import collections, itertools, json, sys
sys.path.insert(0, "experiments")
import pilot_lab as L, lab_combo as C
files = sys.argv[1:]
runs = {f.split("/")[-1][:24]: L.load(f) for f in files}
def voted(names):
    right = 0
    for at, g in L.GOLD.items():
        ks = [L.key(C.guard3(L.BY_AT[at], runs[n].get(at))[0]) for n in names if at in runs[n]]
        top = collections.Counter(ks).most_common()
        k = top[0][0] if top else "?"
        if len(top) > 1 and top[0][1] == top[1][1]:
            k = L.key(C.guard3(L.BY_AT[at], runs[names[0]].get(at))[0])  # tie: first run wins
        right += k in g["ok"]
    return right
best = []
for r in (2, 3, 4, 5):
    for names in itertools.combinations(runs, r):
        best.append((voted(list(names)), names))
for s, names in sorted(best, reverse=True)[:8]:
    print(f"{s}/136 {s/136:.0%}", names)

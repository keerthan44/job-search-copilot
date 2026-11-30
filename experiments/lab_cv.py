"""Honest score: pick the best setup (single run or vote of up to 3) on half the jobs, score it on the
other half. Jobs are grouped by site + path, so steps of one job never sit on both sides. 20 random splits."""
import collections, itertools, json, random, re, sys
sys.path.insert(0, "experiments")
import pilot_lab as L, lab_combo as C

files = sys.argv[1:]
runs = {f.split("/")[-1].replace(".jsonl", "")[:30]: L.load(f) for f in files}
group = {at: re.sub(r"[?#].*", "", L.BY_AT[at]["url"]) for at in L.GOLD}
groups = sorted(set(group.values()))
right = {}  # (setup, at) -> bool
setups = [(n,) for n in runs] + list(itertools.combinations(runs, 3))
for s in setups:
    for at, g in L.GOLD.items():
        ks = [L.key(C.guard3(L.BY_AT[at], runs[n].get(at))[0]) for n in s if at in runs[n]]
        top = collections.Counter(ks).most_common()
        k = top[0][0] if top and not (len(top) > 1 and top[0][1] == top[1][1]) else (ks[0] if ks else "?")
        right[s, at] = k in g["ok"]
tests, picks = [], collections.Counter()
for seed in range(20):
    rnd = random.Random(seed)
    half = set(rnd.sample(groups, len(groups) // 2))
    train = [at for at in L.GOLD if group[at] in half]
    test = [at for at in L.GOLD if group[at] not in half]
    best = max(setups, key=lambda s: sum(right[s, at] for at in train))
    picks[best] += 1
    tests.append(sum(right[best, at] for at in test) / len(test))
print(f"held-out accuracy: mean {sum(tests)/len(tests):.0%}, min {min(tests):.0%}, max {max(tests):.0%}")
for s, n in picks.most_common(4):
    print(f"  picked {n}x: {s}  (all-data score {sum(right[s, at] for at in L.GOLD)/len(L.GOLD):.0%})")

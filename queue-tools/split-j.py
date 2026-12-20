import json,os
Q="overnight-queue.json"
q=json.load(open(Q,encoding="utf-8")); m={x["slug"]:x for x in q["items"]}
s=json.load(open("overnight-state.json",encoding="utf-8"))["slices"]
J=["train-j4c-changezone-type-player","train-j4d-changezone-command-counters","train-j2a-continuous-keywords","train-j2b-continuous-conditions","train-j2c-continuous-grants","train-j2d-continuous-pt-lose","train-j7-copy-forms"]
M=["train-j5a-valid-targeted","train-j5b-valid-compare-x","train-j5c-valid-blocking-source","train-j5d-valid-chosen-misc","train-j5e-valid-any-spell","train-j6a-choosecard-defined","train-j6b-repeat-each","train-j8-choose-spell-reader"]
hot=("script_support.cpp","server_card_effects.cpp")
F=lambda L:{f for k in L for f in m[k]["files"] if not f.endswith(hot)}
shared=F(J)&F(M); print("shared blocking files:",shared)
pend=[k for k in J[1:]+M if s.get(k,{}).get("status","pending")!="pending"]
if shared or pend: raise SystemExit(f"NOT WRITTEN {shared} {pend}")
for L in (J,M):
    for i,k in enumerate(L):
        if k!=J[0]: m[k]["depends_on"]=[L[i-1]] if i else []
json.dump(q,open(Q+".tmp","w",encoding="utf-8",newline="\n"),indent=2,ensure_ascii=False); os.replace(Q+".tmp",Q)
for k in J+M: print(k,m[k]["depends_on"])

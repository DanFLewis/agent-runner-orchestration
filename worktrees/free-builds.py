"""Disk sweep : keep C: at --target GB free. Called by build-slot.sh before builds.
Phase 1 deletes build/ only: finished or quarantined slices (idle 1h/6h), open PRs idle 24h that are
green and approved. Phase 2, only if still short, removes clean worktrees whose PR is merged/closed
(idle 2h) or whose HEAD is already in develop
(idle 24h), then `git branch -d`. Never: protected names, locked, .slice-active, a running process,
running/pending slices, uncommitted work (phase 2). Log: logs/free-builds.log. --dry-run lists."""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import config as _cfg  # Agent share config (see AGENT_RUNNER_CONFIG)
import atexit,fnmatch,json,os,re,shutil,stat,subprocess,sys,time
P=_cfg.PLANS_DIR; R=_cfg.COCKATRICE_REPO
def arg(n,d): return int(sys.argv[sys.argv.index(n)+1]) if n in sys.argv else d
TARGET,dry=arg('--target',150),'--dry-run' in sys.argv
free=lambda:shutil.disk_usage('C:/').free/2**30
LOCK,STAMP=P+'/logs/free-builds.lock',P+'/logs/free-builds.last'
if not dry:
    if free()>=TARGET: sys.exit(0)
    # at most one pass per 30 min (5 min when builds are about to be refused)
    if os.path.exists(STAMP) and time.time()-os.path.getmtime(STAMP)<(300 if free()<50 else 1800): sys.exit(0)
    if os.path.exists(LOCK) and time.time()-os.path.getmtime(LOCK)>900: os.rmdir(LOCK)
    try: os.mkdir(LOCK)
    except FileExistsError: sys.exit(0)
    atexit.register(os.rmdir,LOCK)
def log(m):
    line=time.strftime('%F %T ')+m; print(line,flush=True)
    with open(P+'/logs/free-builds.log','a',encoding='utf-8',newline='\n') as f: f.write(line+'\n')
def run(*a): return subprocess.run(a,capture_output=True,text=True,encoding='utf-8',errors='replace',check=True).stdout
st={}  # both runners' slices: a pending/running slice in either keeps its worktree
for f in ('/overnight-state.json','/overnight-runner-state.json'):
    try: st.update({k:v for k,v in json.load(open(P+f,encoding='utf-8'))['slices'].items() if k not in st or v.get('status') in ('running','pending')})
    except (OSError,ValueError,KeyError): pass
prs=json.loads(run('gh','pr','list','-R',_cfg.REPO_MAIN,'--state','all','--limit','1000','--json','number,headRefName,headRefOid,state'))
opened={p['headRefName'] for p in prs if p['state']=='OPEN'}
closed={p['headRefName'] for p in prs if p['state']!='OPEN'}-opened
bynum={str(p['number']):p['headRefName'] for p in prs}
openoid={p['headRefOid'] for p in prs if p['state']=='OPEN'}
closedoid={p['headRefOid'] for p in prs if p['state']!='OPEN'}-openoid
def inbase(sha): return subprocess.run(['git','-C',R,'merge-base','--is-ancestor',sha,'commander/develop'],capture_output=True).returncode==0
ready=set()  # open, approved and every check green: no fixer expected
for p in json.loads(run('gh','pr','list','-R',_cfg.REPO_MAIN,'--state','open','--limit','200','--json','headRefName,reviewDecision,statusCheckRollup')):
    if p['reviewDecision']=='APPROVED' and all((c.get('conclusion') or c.get('state')) in ('SUCCESS','SKIPPED','NEUTRAL') for c in p['statusCheckRollup']):
        ready.add(p['headRefName'])
def procs():
    return run('powershell','-NoProfile','-Command','Get-CimInstance Win32_Process | % { $_.CommandLine; $_.ExecutablePath }').replace('\\','/').lower()
def busy(p,text):
    q=p.lower(); return any(f+e in text for f in (q,'/'+q[0]+q[2:]) for e in ('/',' ','"','\n'))
BAD=['cockatrice','cockatrice-replacements','cockatrice-cov-regen','cockatrice-cov-regen-1212','pr-fix-1','pr-fix-2','wt-cockatrice',
     '*cockatrice-replacements*','*e2e-server*','*-live*','*agy-*','*cov-regen*']
wts=[];cur=None
for l in run('git','-C',R,'worktree','list','--porcelain').splitlines():
    if l.startswith('worktree '): cur={'p':l[9:],'b':'','lock':False}; wts.append(cur)
    elif l.startswith('branch '): cur['b']=l[18:]
    elif l.startswith('HEAD '): cur['h']=l[5:]
    elif l.startswith('locked'): cur['lock']=True
text=procs(); builds=[]; gone=[]
for w in wts:
    p,b=w['p'],w['b']; n=os.path.basename(p)
    if not n.lower().startswith(('cockatrice','pr-fix-')) or any(fnmatch.fnmatch(n.lower(),x) for x in BAD): continue
    if w['lock'] or not os.path.isdir(p) or os.path.exists(p+'/.slice-active') or busy(p,text): continue
    if os.path.exists(p+'/.drainer-active'): continue
    if any(x in n for x in ('pr-watch','pr-review','prw-')) and not os.path.exists(p+'/.prwatch-released'): continue
    slug=n[len('cockatrice-'):]
    ss={st[k]['status'] for k in (b,slug,'sonnet-'+slug,'opus-'+slug) if k in st}
    if ss&{'running','pending'}: continue
    try: gd=open(p+'/.git').read().split(':',1)[1].strip()
    except OSError: continue
    t=max([os.path.getmtime(x) for x in (p+'/.git',gd+'/HEAD',gd+'/logs/HEAD',p+'/build/.ninja_log') if os.path.exists(x)])
    idle=(time.time()-t)/3600
    h=w.get('h','')
    isopen=b in opened or h in openoid
    merged=not isopen and (b in closed or h in closedoid)
    contained=not isopen and not merged and inbase(h)
    # slice and fixer worktrees sit on a detached HEAD: match the PR by folder name too (build/ only)
    m=re.match(r'prfix-(\d+)-',slug); pb=bynum.get(m[1],'') if m else slug
    named=not isopen and pb in closed
    bd=p+'/build'
    real=os.path.isdir(bd) and os.path.normcase(os.path.realpath(bd))==os.path.normcase(os.path.abspath(bd))
    if real:
        if isopen: why='open-ready' if b in ready and idle>24 else None
        elif 'quarantined' in ss or 'failed' in ss: why='quarantined' if idle>6 else None
        elif 'done' in ss or merged or named or (contained and idle>24): why='finished' if idle>1 else None
        else: why=None
        if why: builds.append((t,p,why))
    if (merged and idle>2) or (contained and idle>24 and not ss&{'quarantined','failed'}): gone.append((t,p,b))
builds.sort(); gone.sort()
# keep the newest level-0 finished builds as recycle-worktree.sh's warm pool
def level0(p):
    try: return 'COCKATRICE_DEBUG_INFO_LEVEL:STRING=0\n' in open(p+'/build/CMakeCache.txt',errors='replace').read()
    except OSError: return False
pool=[x for x in builds if x[2]=='finished' and os.path.exists(x[1]+'/build/build.ninja') and level0(x[1])]
def nopch(p):  # no-PCH builds stay in the pool first: a PCH build costs a reconfigure + rebuild to reuse
    try: return 'CMAKE_DISABLE_PRECOMPILE_HEADERS:' in (c:=open(p+'/build/CMakeCache.txt',errors='replace').read()) and bool(re.search(r'^CMAKE_DISABLE_PRECOMPILE_HEADERS:[A-Z]*=ON$',c,re.M))
    except OSError: return False
warm={x[1] for x in sorted(pool,key=lambda x:(nopch(x[1]),os.path.getmtime(x[1]+'/build/build.ninja')))[-5:]}
builds=[x for x in builds if x[1] not in warm]; gone=[x for x in gone if x[1] not in warm]
BUDGET=arg('--budget',300); start=time.time()  # seconds per pass, 0 = unlimited
def spent(): return BUDGET and time.time()-start>BUDGET
NOISE=('.slice-pack.md','.flash-pack.md','.slice-active','.prwatch-released','build-logs/','build/')
def dirty(p):
    d=[l for l in run('git','-C',p,'status','--porcelain').splitlines() if not l[3:].startswith(NOISE)]
    # only plain modifications whose content differs by nothing but line endings count as clean
    if d and all(l[:2] in (' M','M ','MM') for l in d) and not run('git','-C',p,'diff','HEAD','--ignore-space-at-eol').strip(): return []
    return d
def ro(f,path,_): os.chmod(path,stat.S_IWRITE); f(path)
def rm(path): shutil.rmtree('\\\\?\\'+os.path.abspath(path),onerror=ro)
if dry:
    d=[(os.path.basename(p),dirty(p)) for t,p,b in gone]
    for t,p,why in builds: print('  build',os.path.basename(p),why)
    print('free',round(free()),'build deletions',len(builds),'warm kept',len(warm),'worktrees removable',sum(not x for _,x in d),'kept-dirty',sum(bool(x) for _,x in d))
    for n,x in d:
        if x: print('  dirty',n,x[:3])
    sys.exit(0)
open(STAMP,'w').close()
for t,p,why in builds:
    if free()>=TARGET or spent(): break
    if os.path.exists(p+'/.slice-active'): continue
    os.utime(LOCK)
    try: rm(p+'/build'); log('removed %s/build (%s), free %dG'%(p,why,free()))
    except OSError as e: log('failed %s: %s'%(p,e))
for t,p,b in gone:
    if free()>=TARGET or spent(): break
    if os.path.exists(p+'/.slice-active') or busy(p,procs()): continue
    os.utime(LOCK)
    try:
        if dirty(p): log('kept %s (uncommitted work)'%p); continue
        head=run('git','-C',p,'rev-parse','--short','HEAD').strip()
        run('git','-C',R,'worktree','remove','--force',p)
        deleted=bool(b) and subprocess.run(['git','-C',R,'branch','-d',b],capture_output=True).returncode==0
        log('removed worktree %s (finished; branch %s at %s %s), free %dG'%(p,b or '(detached)',head,'deleted' if deleted else 'kept',free()))
    except (OSError,subprocess.CalledProcessError) as e: log('failed %s: %s'%(p,getattr(e,'stderr',e)))
log('pass done: %dG free, target %dG'%(free(),TARGET))

"""Backup, history, cancel and restore on Linux."""
import sys,os,shutil,json,threading,time,subprocess
import tempfile; H=tempfile.mkdtemp(); os.environ['HOME']=H
sys.path.insert(0,os.path.dirname(os.path.dirname(os.path.abspath(__file__))));import smartfox_den as p
p.ALWAYS_SKIP=[]   # /tmp is skipped by default
B=tempfile.mkdtemp(); S=B+'/src'; D=B+'/dst'; os.makedirs(S+'/a/b'); os.mkdir(D)
W=lambda f,t:(os.makedirs(os.path.dirname(f),exist_ok=True),open(f,'w').write(t))
R=lambda f:open(f).read()
def run(**k):
    time.sleep(1.1); L=[]; j=p.Backup(D,[S],log=L.append,**k); c=j.run(); return j,c,L
W(S+'/1.txt','one');W(S+'/a/2.txt','two');W(S+'/a/b/ünï.txt','three');W(S+'/node_modules/x','x');os.symlink('/',S+'/loop')
os.mkfifo(S+'/fifo')
j,c,L=run(excludes=['node_modules'],verify=True); print(*L,sep='\n')
M=j.latest+'/'+p.mirror_name(S)
assert c==0 and j.copied==3 and R(M+'/a/b/ünï.txt')=='three' and not os.path.exists(M+'/node_modules')
j,c,L=run(); assert j.copied==1 and j.unchanged==3
# change, delete file, delete dir, type swaps
W(S+'/1.txt','one-changed'); os.remove(S+'/a/2.txt'); shutil.rmtree(S+'/a/b'); W(S+'/a/b','now a file'); shutil.rmtree(S+'/node_modules'); W(S+'/sw','f'); 
j,c,L=run(); Hh=j.history+'/'+p.mirror_name(S)
assert c==0,L
assert R(M+'/1.txt')=='one-changed' and R(Hh+'/1.txt')=='one' and R(Hh+'/a/2.txt')=='two' and R(Hh+'/a/b/ünï.txt')=='three' and R(M+'/a/b')=='now a file' and R(Hh+'/node_modules/x')=='x'
os.remove(S+'/sw'); W(S+'/sw/in','dir now'); j,c,L=run(); print(L[-1]); assert c==0 and R(M+'/sw/in')=='dir now',L
assert R(j.history+'/'+p.mirror_name(S)+'/sw')=='f'
# empty source (unmounted)
os.rename(S,S+'x'); os.mkdir(S); j,c,L=run(); assert c==1 and R(M+'/1.txt')=='one-changed'; os.rmdir(S)
try: run(); assert 0
except p.BackupError as e: print(e)
os.rename(S+'x',S)
# dest inside source
D2=S+'/bk'; os.mkdir(D2); j=p.Backup(D2,[S],log=lambda t:None); assert j.run()==0; j=p.Backup(D2,[S],log=lambda t:None); j.run(); assert j.copied==0; assert not any('PC-Backup' in x for x in os.listdir(j.latest+'/'+p.mirror_name(S)+'/bk')); shutil.rmtree(D2)
# cancel mid-run leaves old copy
W(S+'/big','z'*30_000_000); ev=threading.Event()
class C(p.Backup):
    def copy(s,*a): ev.set(); return super().copy(*a)
try: C(D,[S],log=lambda t:None,cancel=ev).run(); assert 0
except p.Cancelled: pass
assert not os.path.exists(j.root+'/partial.tmp') and not os.path.exists(M+'/big')
j,c,L=run(); assert j.copied==1
# prune
old=j.root.replace('/src/bk','/dst')+'/history/2001-01-01_000000'; os.makedirs(old); j,c,L=run(); assert not os.path.exists(old)
# no space
os.truncate(S+'/big',10**15) if 0 else None
d=shutil.disk_usage; W(S+'/new','n'); p.shutil.disk_usage=lambda x:type('U',(),{'free':1000})
try: run(); assert 0
except p.BackupError as e: print(e)
p.shutil.disk_usage=d
# restore
T=B+'/rest'; os.mkdir(T); run(); r=p.Restore(D,T,log=print); assert r.run()==0
assert subprocess.run(['diff','-r','--exclude=loop','--exclude=fifo',S,T+'/'+p.mirror_name(S)]).returncode==0
W(T+'/'+p.mirror_name(S)+'/1.txt','mine'); p.Restore(D,T,log=print).run(); assert R(T+'/'+p.mirror_name(S)+'/1.txt')=='mine'
for o in ('../history','nope'):
    try: p.Restore(D,T,only=o); assert 0
    except p.BackupError as e: print(e)
print(p.load_json(p.LAST_RUN)); print('ALL OK')

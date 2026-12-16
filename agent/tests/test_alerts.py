"""Alerts, against a local chat and mail server (needs aiosmtpd)."""
import sys,os,json,threading,tempfile,subprocess,http.server,importlib.util as u
H=tempfile.mkdtemp(); os.environ['HOME']=H
sys.path.insert(0,os.path.dirname(os.path.dirname(os.path.abspath(__file__)))); A=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),'smartfox_den.py'); sp=u.spec_from_file_location('a',A); p=u.module_from_spec(sp); sp.loader.exec_module(p)
got=[];mails=[]
class R(http.server.BaseHTTPRequestHandler):
    def do_POST(s):
        got.append(json.loads(s.rfile.read(int(s.headers['Content-Length'])))); s.send_response(500 if 'bad' in s.path else 200); s.end_headers()
    def log_message(*a): pass
w=http.server.HTTPServer(('127.0.0.1',8931),R); threading.Thread(target=w.serve_forever,daemon=True).start()
from aiosmtpd.controller import Controller
class M:
    async def handle_DATA(s,srv,ses,env): mails.append((env.rcpt_tos,env.content.decode())); return '250 ok'
c=Controller(M(),hostname='127.0.0.1',port=8932); c.start()
cfg={**p.ALERT_DEFAULTS,'webhook':'http://127.0.0.1:8931/x','to':'a@x.com; b@x.com','server':'127.0.0.1','port':8932,'from':'pc@x.com'}
def run(*a): return subprocess.run([sys.executable,A,*a],capture_output=True,text=True,env={**os.environ})
os.makedirs('/var/al/s',exist_ok=True); os.makedirs('/var/al/d',exist_ok=True); open('/var/al/s/secretname.txt','w').write('x')
p.save_alerts(cfg); assert oct(os.stat(p.ALERTS).st_mode)[-3:]=='600'
o=run('test-alert'); print(o.stdout,o.stderr[-300:]); assert o.returncode==0 and len(got)==len(mails)==1 and mails[0][0]==['a@x.com','b@x.com']
o=run('run','--dest','/var/al/d','--source','/var/al/s'); assert o.returncode==0,o; assert len(got)==1          # fine = silent by default
o=run('run','--dest','/var/al/gone'); assert o.returncode==2 and len(got)==2 and got[1]['status']=='failed',(o,got); print(got[1]['text']); print(mails[-1][1])
assert 'gone' in p.load_json(p.LAST_RUN)['result']
p.save_alerts({**cfg,'on_ok':True}); o=run('run','--dest','/var/al/d','--source','/var/al/s'); assert got[-1]['status']=='ok' and 'secretname' not in str(got)+str(mails)
n=len(got); run('run','--dest','/var/al/d','--dry-run'); assert len(got)==n
p.save_alerts({**cfg,'on_ok':True,'webhook':'http://127.0.0.1:8931/bad','server':'127.0.0.1','port':1}); o=run('run','--dest','/var/al/d'); print(o.stdout[-250:]); assert o.returncode==0 and len(p.load_json(p.LAST_RUN)['alert_problems'])==2
print(p.send_alerts('test',cfg={**cfg,'user':'u','password':'pw'}))
for bad in ({'webhook':'http://evil.com/x'},{'server':''},{'from':''},{'to':'nope'}):
    try: p.check_alerts({**cfg,**bad}); assert 0,bad
    except p.BackupError: pass
sent=[]; import urllib.request
class F:
    def __enter__(s):return s
    def __exit__(s,*a):pass
urllib.request.urlopen=lambda r,timeout:(sent.append(json.loads(r.data)),F())[1]
for h in('https://x.webhook.office.com/a','https://prod.westus.logic.azure.com/a','https://hooks.slack.com/a','https://discord.com/api/webhooks/a'): p.post_webhook(h,'failed',*p.alert_text('failed','<@everyone> & x'))
print(json.dumps(sent[1])[:900]); assert sent[0]['type']==sent[1]['type']=='message' and '&lt;' in sent[2]['text'] and sent[3]['content'].startswith('**')
print('ALERTS OK')

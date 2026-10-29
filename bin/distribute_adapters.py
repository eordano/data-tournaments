"""Poll completed pilot artifacts and distribute immutable, non-default candidates."""
import argparse
import base64
import fcntl
import datetime
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess

FILES = ('adapter_model.safetensors', 'adapter_config.json')

REMOTE = r'''
import hashlib,json,os,shutil,subprocess,sys,tempfile,urllib.request,urllib.error
from pathlib import Path
p=json.loads(sys.argv[1])
def digest(path):return hashlib.sha256(path.read_bytes()).hexdigest()
def api(route,body=None):
 headers={'Content-Type':'application/json'}
 token=globals().get('env',{}).get('SPEACHES_API_KEY')
 if token:headers['Authorization']='Bearer '+token
 req=urllib.request.Request('http://127.0.0.1:1327'+route,data=None if body is None else json.dumps(body).encode(),headers=headers)
 try:response=urllib.request.urlopen(req,timeout=180)
 except urllib.error.HTTPError as error:
  raise RuntimeError('serving API '+str(error.code)+': '+error.read(2048).decode(errors='replace')) from None
 with response as r:
  raw=r.read()
  try:return json.loads(raw)
  except ValueError:return raw.decode()
if p['action']=='discover':
 root=Path(p['root']).resolve(); rows=[]
 for file in root.rglob('job.json'):
  try:
   job=json.loads(file.read_text())
   if job.get('status')!='succeeded' or job.get('metrics',{}).get('trainer')!='laguna_full_graph':continue
   if job['model']!=p['base']:continue
   if not job['metrics'].get('all_grads_finite'):continue
   folder=file.parent.resolve()
   if not folder.is_relative_to(root):continue
   paths={n:folder/n for n in ('adapter_model.safetensors','adapter_config.json')}
   if not all(v.is_file() and not v.is_symlink() for v in paths.values()):continue
   cfg=json.loads(paths['adapter_config.json'].read_text())
   if cfg.get('base_model_name_or_path')!=p['base']:continue
   rows.append({'job_id':job['id'],'directory':str(folder),'files':{k:digest(v) for k,v in paths.items()}})
  except (OSError,ValueError,KeyError):continue
 print(json.dumps(rows))
else:
 root=Path(p['root']);root.mkdir(parents=True,exist_ok=True)
 folder=root/p['candidate']
 if not folder.exists():
  stage=Path(p['stage'])
  for name,expected in p['files'].items():
   if digest(stage/name)!=expected:raise ValueError('uploaded digest mismatch')
  config=json.loads((stage/'adapter_config.json').read_text())
  if config.get('base_model_name_or_path')!=p['base']:raise ValueError('adapter base mismatch')
  temporary=Path(tempfile.mkdtemp(prefix='.incoming-',dir=root))
  try:
   for name in p['files']:
    shutil.copyfile(stage/name,temporary/name);os.chmod(temporary/name,0o644)
   os.chmod(temporary,0o755);temporary.rename(folder)
  finally:
   if temporary.exists():shutil.rmtree(temporary)
 for name,expected in p['files'].items():
  if digest(folder/name)!=expected:raise ValueError('installed digest mismatch')
 pid=subprocess.check_output(['systemctl','show','speaches-plus.service','-p','MainPID','--value'],text=True).strip()
 if pid=='0':print(json.dumps({'status':'staged','reason':'serving service inactive'}));sys.exit()
 env=dict(v.split('=',1) for v in Path('/proc',pid,'environ').read_bytes().decode().split('\0') if '=' in v)
 configured=env.get('NV_CHAT_MODEL_DIRS',env.get('NV_CHAT_MODEL_DIR','')).split(':')
 if not any(v and Path(v).resolve()==Path(p['base']).resolve() for v in configured):
  print(json.dumps({'status':'staged','reason':'exact base revision is not configured for serving'}));sys.exit()
 identity=subprocess.check_output(['systemctl','show','speaches-plus.service','-p','InvocationID','--value'],text=True).strip()
 blocked=folder/'load-blocker.json'
 if blocked.exists():
  previous=json.loads(blocked.read_text())
  if previous.get('invocation_id')==identity and identity:
   print(json.dumps({'status':'staged','reason':previous['reason'],'retry_after':'serving process changes'}));sys.exit()
 rows=api('/v1/adapters')['data']
 existing=next((r for r in rows if r['id']==p['candidate'] and r['status']=='loaded'),None)
 if existing and Path(existing['path']).resolve()!=folder.resolve():raise ValueError('candidate id/path collision')
 if not existing:
  if any(r['status']=='loaded' and r['id'].startswith('laguna-candidate-') for r in rows):
   print(json.dumps({'status':'staged','reason':'another candidate already occupies the automatic slot'}));sys.exit()
  free=[int(x) for x in subprocess.check_output(['nvidia-smi','--query-gpu=memory.free','--format=csv,noheader,nounits'],text=True).splitlines()]
  if len(free)!=1 or free[0]<p['minimum_free_mib']:
   print(json.dumps({'status':'staged','reason':'insufficient GPU headroom'}));sys.exit()
  try:api('/v1/load_lora_adapter',{'lora_name':p['candidate'],'lora_path':str(folder),'load_inplace':False})
  except RuntimeError as error:
   if 'incompatible' not in str(error) and 'not supported' not in str(error):raise
   reason=str(error)
   blocked.write_text(json.dumps({'invocation_id':identity,'reason':reason}))
   print(json.dumps({'status':'staged','reason':reason,'retry_after':'serving process changes'}));sys.exit()
  if blocked.exists():blocked.unlink()
 receipt=folder/'smoke.json'
 if not receipt.exists() or not existing:
  response=api('/v1/chat/completions',{'model':p['candidate'],'messages':[{'role':'user','content':'Reply with the word ready.'}],'temperature':0,'max_tokens':16,'stream':False})
  if response.get('model')!=p['candidate'] or not response.get('choices'):raise ValueError('candidate inference returned no matching model/choices')
  message=response['choices'][0].get('message',{})
  if not message.get('content') and not message.get('reasoning_content'):raise ValueError('candidate inference was empty')
  receipt.write_text(json.dumps({'model':p['candidate'],'inference_responded':True,'quality_verified':False}))
 print(json.dumps({'status':'candidate_loaded','model':p['candidate'],'quality_verified':False,'promoted':False}))
'''


def candidate_name(files):
    if set(files) != set(FILES):
        raise ValueError('Unexpected artifact files')
    for digest in files.values():
        if len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
            raise ValueError('Invalid artifact digest')
    return 'laguna-candidate-' + files[FILES[0]][:16] + '-' + files[FILES[1]][:8]


def remote(host, payload, sudo=False):
    program = 'exec(__import__("base64").b64decode(' + repr(base64.b64encode(REMOTE.encode()).decode()) + '))'
    command = ('sudo -n ' if sudo else '') + 'python3 -c ' + shlex.quote(program) + ' ' + shlex.quote(json.dumps(payload))
    result = subprocess.run(['fssh', '-t', '300', host, command], capture_output=True, text=True, timeout=310)
    if result.returncode:
        raise RuntimeError('remote helper failed: ' + result.stderr[-2000:])
    return json.loads(result.stdout)


def sync(config, state):
    source = config['source']
    rows = remote(source['host'], {'action':'discover', 'root':source['root'], 'base':config['base']})
    results = []
    for row in rows:
        name = candidate_name(row['files'])
        cache = state/name
        cache.mkdir(mode=0o700, exist_ok=True)
        for file, digest in row['files'].items():
            path = cache/file
            if not path.exists() or hashlib.sha256(path.read_bytes()).hexdigest()!=digest:
                subprocess.run(['scp', source['host']+':'+row['directory']+'/'+file, str(path)], check=True, timeout=300)
            if hashlib.sha256(path.read_bytes()).hexdigest()!=digest:
                raise ValueError('Source transfer digest mismatch')
        for target in config['targets']:
            try:
                stage = target['stage']+'/'+name
                marker = cache/(target['host']+'.uploaded.json')
                uploaded = json.loads(marker.read_text()) if marker.exists() else {}
                if uploaded != {'files':row['files'],'stage':stage}:
                    subprocess.run(['fssh',target['host'],'mkdir -p -m 700 '+shlex.quote(stage)],check=True,timeout=60)
                    subprocess.run(['scp',*[str(cache/f) for f in FILES],target['host']+':'+stage+'/'],check=True,timeout=300)
                    marker.write_text(json.dumps({'files':row['files'],'stage':stage}))
                result = remote(target['host'], {'action':'install','root':target['root'],'stage':stage,
                    'candidate':name,'files':row['files'],'base':config['base'],
                    'minimum_free_mib':config.get('minimum_free_mib',32768)},target.get('sudo',False))
            except Exception as error:
                result = {'status':'retry_pending','error':str(error)}
            results.append({'host':target['host'],'job_id':row['job_id'],'candidate':name,
                'checked_at':datetime.datetime.now(datetime.timezone.utc).isoformat(),**result})
            temporary=state/'latest.tmp'
            temporary.write_text(json.dumps(results,indent=2)+'\n')
            temporary.replace(state/'latest.json')
    return results


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,required=True)
    parser.add_argument('--state',type=Path,required=True)
    args=parser.parse_args()
    os.umask(0o077)
    args.state.mkdir(parents=True,exist_ok=True)
    with (args.state/'lock').open('w') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return
        try:
            results=sync(json.loads(args.config.read_text()),args.state)
        except Exception as error:
            results=[{'status':'retry_pending','scope':'source','error':str(error),
                'checked_at':datetime.datetime.now(datetime.timezone.utc).isoformat()}]
        (args.state/'latest.json').write_text(json.dumps(results,indent=2)+'\n')
        print(json.dumps(results))


if __name__=='__main__':main()

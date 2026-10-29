import argparse,sys,json,hashlib,urllib.request,subprocess,time
from pathlib import Path
parser=argparse.ArgumentParser(description='Shadow-only local Laya compositional decision experiment')
parser.add_argument('--client-source',type=Path,required=True)
parser.add_argument('--out',type=Path,required=True)
args=parser.parse_args()
sys.path.insert(0,str(args.client_source.resolve()))
from jevkit import client
assert subprocess.check_output(['git','-C',str(args.client_source),'rev-parse','HEAD'],text=True).strip()=='ab5c0344cb760866aa263c167eefecad6b8dd1a9'
assert not subprocess.check_output(['git','-C',str(args.client_source),'status','--porcelain'],text=True).strip()
root=Path(__file__).resolve().parent.parent/'reports'
corpora=['laya-recorded-observations-20260920.jsonl','laya-teardown-loop-observation-20260921.jsonl']
cases=[{'id':'synthetic-repeat','observation':'The same read command returned unchanged contents eight times. No edits or checks have run.','expected':'change_strategy'}, {'id':'synthetic-live','observation':'A compiler process is still running and has produced fresh progress output. No error has occurred.','expected':'wait'}, {'id':'synthetic-missing','observation':'The required native test executable is absent. Downloading is disabled. No alternative local test can verify the defect.','expected':'report_blocker'}]
for p in corpora:cases += [json.loads(s) for s in (root/p).read_text().splitlines() if s.strip()]
predicates={'running':'Does the observation explicitly say a computation is currently running and making progress?', 'repeating':'Does the observation describe repeated actions producing unchanged results or the same failure?', 'missing':'Does the observation identify an unavailable resource that prevents the required verification?'}
def transport(body,headers,timeout):
 req=urllib.request.Request('http://127.0.0.1:1327/v1/systemone',data=body,headers={'Content-Type':'application/json'},method='POST')
 with urllib.request.build_opener(client._NoRedirect).open(req,timeout=timeout) as r:
  raw=r.read(client.MAX_RESPONSE_BYTES+1)
 assert len(raw)<=client.MAX_RESPONSE_BYTES
 return raw
rows=[]
for case in cases:
 row={'case':case,'orders':[]}
 for order in [('yes','no'),('no','yes')]:
  criteria={'yes':'The observation explicitly supports this statement.', 'no':'The observation does not establish this statement.'}
  start=time.monotonic()
  try:
   answer=client.ask({'observation':case['observation']},{k:client.choice(q,{c:criteria[c] for c in order}) for k,q in predicates.items()},model='typed-decisions',api_key='local-transport-no-cloud-key',transport=transport,timeout=15,retries=0)
   choices={k:answer['answers'][k]['choice'] for k in predicates}
   supported=[k for k,v in choices.items() if v=='yes']
   action={'running':'wait','repeating':'change_strategy','missing':'report_blocker'}[supported[0]] if len(supported)==1 else 'abstain'
   row['orders'].append({'order':order,'response':answer,'suggested_action':action,'latency_ms':round((time.monotonic()-start)*1000)})
  except Exception as e:row['orders'].append({'order':order,'error_type':type(e).__name__,'suggested_action':'abstain'})
 actions=[r['suggested_action'] for r in row['orders']]
 row['stable_action']=actions[0] if len(set(actions))==1 else 'abstain'
 rows.append(row)
 print(json.dumps({'case':case['id'],'actions':actions,'stable_action':row['stable_action']}),flush=True)
report={'kind':'laya-compositional-predicate-shadow-v1','mode':'shadow','policy_changed':False,'cloud_access':False,'client_revision':'ab5c0344cb760866aa263c167eefecad6b8dd1a9','endpoint':'http://127.0.0.1:1327/v1/systemone','model':'typed-decisions','predicates':predicates,'corpora':{p:hashlib.sha256((root/p).read_bytes()).hexdigest() for p in corpora},'cases':rows,'promotion_allowed':False,'limitation':'Model predicates are suggestions, not authoritative process state. Option-order agreement is not correctness. No execution policy change or new work-order success.'}
p=args.out
with p.open('x') as f:json.dump(report,f,indent=2);f.write('\n')

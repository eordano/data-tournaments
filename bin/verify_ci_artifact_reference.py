import argparse,json,hashlib,subprocess,os
from pathlib import Path
parser=argparse.ArgumentParser(description='Run reviewed historical artifact-selection shell controls against offline gh fixtures')
parser.add_argument('--controls',type=Path,required=True)
parser.add_argument('--out',type=Path,required=True)
args=parser.parse_args()
controls=json.loads(args.controls.read_text())
assert controls['base_sha']=='6549cdd2adcf22d6387b68d393944b6bfcb28501'
assert controls['reference_sha']=='8c0afbdf5957bafef54fa8fd5af7b230890fd54a'
assert controls['path']=='.github/workflows/pr-comment-artifact-url.yml'
assert set(controls['files'])=={'baseline','reference'}
root=args.out.resolve();root.mkdir(exist_ok=False)
def artifact(id,name,created,expired=False,run=42):return dict(id=id,name=name,created_at=created,expired=expired,workflow_run={'id':run})
w=artifact(101,'Decentraland_windows64','2026-09-01T01:00:00Z');m=artifact(102,'Decentraland_macos','2026-09-01T02:00:00Z');new=artifact(103,w['name'],'2026-09-01T03:00:00Z');expired=artifact(104,w['name'],'2026-09-01T04:00:00Z',True)
cases=[('normal',[w,m],[w,m],['101','102']),('repository_page_omits_fast_platform',[m],[w,m],['101','102']),('reruns_and_expired',[w,m,new,expired],[w,m,new,expired],['103','102']),('mac_only',[m],[m],['','102'])]
stub='''#!/usr/bin/env bash
set -eu
[[ "$1" == api ]] || exit 91
case "$2" in
 /repos/test/project/actions/artifacts) file="$CASE_DIR/repo.json" ;;
 /repos/test/project/actions/runs/42/artifacts?per_page=100) file="$CASE_DIR/run.json" ;;
 *) exit 92 ;;
esac
printf '%s\\n' "$2" >> "$CASE_DIR/requests.log"
if [[ "$#" == 4 && "$3" == --jq ]]; then jq -r "$4" "$file"; else cat "$file"; fi
'''
bin=root/'bin';bin.mkdir();(bin/'gh').write_text(stub);(bin/'gh').chmod(0o755)
rows=[]
for role,item in controls['files'].items():
 source=item['source'];assert hashlib.sha256(source.encode()).hexdigest()==item['sha256']
 lines=source.splitlines();start=next(i for i,l in enumerate(lines) if 'echo "SUITE_ID=$SUITE_ID" >> "$GITHUB_ENV"' in l)+1
 end=next(i for i,l in enumerate(lines[start:],start) if 'echo "MAC_ARTIFACT_ID=$MAC_ARTIFACT_ID" >> "$GITHUB_ENV"' in l)+1
 fragment='\n'.join(l[10:] if l.startswith(' '*10) else l for l in lines[start:end])+'\n'
 (root/(role+'.sh')).write_text(fragment)
 for name,repo,run,expected in cases:
  d=root/(role+'-'+name);d.mkdir();(d/'repo.json').write_text(json.dumps({'artifacts':repo}));(d/'run.json').write_text(json.dumps({'artifacts':run}))
  env={'PATH':str(bin)+':'+os.environ['PATH'],'HOME':str(d),'OWNER':'test','REPO':'project','PREVIOUS_JOB_ID':'42','GITHUB_ENV':str(d/'env'),'CASE_DIR':str(d)}
  result=subprocess.run(['bash','-eu',str(root/(role+'.sh'))],env=env,text=True,capture_output=True,timeout=10)
  output=(d/'env').read_text() if (d/'env').exists() else ''
  expected_output=f'WINDOWS_ARTIFACT_ID={expected[0]}\nMAC_ARTIFACT_ID={expected[1]}\n'
  rows.append({'role':role,'case':name,'exit_code':result.returncode,'passed':result.returncode==0 and output==expected_output,'actual_environment':output,'expected_environment':expected_output,'fragment_sha256':hashlib.sha256(fragment.encode()).hexdigest(),'requests':(d/'requests.log').read_text().splitlines(),'stderr':result.stderr})
report={'kind':'historical-ci-artifact-reference-controls-v1','source_url':'https://github.com/decentraland/unity-explorer/pull/9957','base_sha':controls['base_sha'],'reference_sha':controls['reference_sha'],'path':controls['path'],'source_sha256':{k:v['sha256'] for k,v in controls['files'].items()},'cases':rows,'fixture_kind':'operator-authored offline API response fixtures; historical shell fragment unchanged','artifact_directory':str(root),'agent_trajectory':False,'training_eligible':False,'promotion_allowed':False,'limitations':'Local gh fixture exercises artifact selection only; no live GitHub workflow, PR comment rendering, or autonomous agent fix verified.'}
(root/'controls.json').write_text(json.dumps(controls,indent=2)+'\n');(root/'report.json').write_text(json.dumps(report,indent=2)+'\n')
print(json.dumps([{'role':r,'passed':sum(c['passed'] for c in rows if c['role']==r),'total':4} for r in ['baseline','reference']]))

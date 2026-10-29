$ErrorActionPreference='Stop'
$c=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('CONFIG_BASE64')) | ConvertFrom-Json
$repo=$c.checkout; $job=$c.job_dir; $lock=$c.lock
try {$claim=[IO.File]::Open("$job/runner.claim",[IO.FileMode]::CreateNew);$claim.Dispose()} catch {exit 0}
$r=@{job_id=$c.job_id;head_sha=$c.head_sha;base_sha=$c.base_sha;worker_id=$c.worker_id;state='blocked';started_at=(Get-Date).ToUniversalTime().ToString('o')}
$owned=$false;$touched=$false;$p=$null;$original=$null;$installed=$false
$harness=Join-Path $repo ($c.project+'\Assets\Editor\WorkflowsCompile')
function Git {
 $GitArgs=@($args)
 $old=$ErrorActionPreference;$ErrorActionPreference='Continue'
 $out=& git.exe -c core.hooksPath=NUL -C $repo @GitArgs 2>&1
 $rc=$LASTEXITCODE;$ErrorActionPreference=$old
 if($rc -ne 0){throw "Git $($GitArgs[0]) failed: $out"}
 return ($out | Out-String).Trim()
}
try {
 New-Item -ItemType Directory $lock | Out-Null;$owned=$true
 "workflows-unity-$($c.job_id)" | Set-Content "$lock\holder"
 if((Git @('status','--porcelain'))){throw 'Checkout contains local changes'}
 if(@(Get-Process Unity -ErrorAction SilentlyContinue).Count){throw 'Unity is already running'}
 $original=Git @('rev-parse','HEAD')
 if($original -ne $c.base_sha){throw 'Worker base differs from pinned source'}
 $env:GIT_LFS_SKIP_SMUDGE='1';$env:GIT_TERMINAL_PROMPT='0'
 if($c.bundle){Git @('bundle','verify',$c.bundle) | Out-Null;Git @('bundle','unbundle',$c.bundle) | Out-Null}
 Git @('cat-file','-e',($c.head_sha+'^{commit}')) | Out-Null
 Git @('merge-base','--is-ancestor',$c.base_sha,$c.head_sha) | Out-Null
 Git @('checkout','--detach',$c.head_sha) | Out-Null;$touched=$true
 Git @('lfs','checkout') | Out-Null
 if((Git @('rev-parse','HEAD')) -ne $c.head_sha){throw 'Wrong tested commit'}
 $project=Join-Path $repo $c.project
 $version=((Get-Content "$project\ProjectSettings\ProjectVersion.txt" | Where-Object {$_ -match '^m_EditorVersion: '}) -replace '^m_EditorVersion: ','').Trim()
 if($version -ne $c.editor_version){throw 'Unity editor version mismatch'}
 $editor=Join-Path $c.editors ($version+'\Editor\Unity.exe')
 if(-not (Test-Path $editor)){throw 'Unity editor missing'}
 $pointers=@((Git @('lfs','ls-files')) -split "`n" | Where-Object {$_ -match '^[0-9a-f]+ - ' -and $_ -notmatch '/Libraries/Mac/'})
 if($pointers.Count){throw 'Missing relevant Git LFS assets'}
 $mode=if($c.check_mode){$c.check_mode}else{'compile'}
 if($mode -notin @('compile','editmode')){throw 'Invalid check mode'}
 $r.check_mode=$mode
 $args='-batchmode -buildTarget Win64 -projectPath "'+$project+'" -logFile "'+$job+'\unity.log"'
 if($mode -eq 'editmode'){
  if($c.test_filter -cnotmatch '^[A-Za-z_][A-Za-z0-9_.]{0,255}$'){throw 'Invalid test filter'}
  $r.test_filter=$c.test_filter
  $args+=' -runTests -testPlatform EditMode -testFilter "'+$c.test_filter+'" -testResults "'+$job+'\tests.xml"'
 }else{
  if(Test-Path $harness){throw 'Reserved compiler harness already exists'}
  New-Item -ItemType Directory $harness | Out-Null;$installed=$true
  [IO.File]::WriteAllBytes("$harness\Compile.cs",[Convert]::FromBase64String($c.harness))
  '{"name":"Workflows.Compile.Editor","includePlatforms":["Editor"]}' | Set-Content "$harness\Workflows.Compile.Editor.asmdef"
  $args+=' -quit -executeMethod WorkflowsCompile.Verify'
 }
 $p=Start-Process $editor -ArgumentList $args -PassThru
 $handle=$p.Handle;$p.Id | Set-Content "$job\unity.pid"
 if(-not $p.WaitForExit($c.timeout_s*1000)){& taskkill /F /T /PID $p.Id | Out-Null;throw 'Unity compiler timed out'}
 $r.exit_code=$p.ExitCode;$p=$null
 $r.tested_sha=Git @('rev-parse','HEAD');$r.editor_version=$version
 $ok=$false
 foreach($entry in [IO.File]::ReadLines("$job\unity.log")){
  if($entry.Contains('WORKFLOWS_COMPILE_OK')){$ok=$true;break}
 }
 if($mode -eq 'editmode'){
  if(-not (Test-Path "$job\tests.xml")){throw 'Unity test run produced no XML'}
  $r.test_xml_sha256=(Get-FileHash "$job\tests.xml" -Algorithm SHA256).Hash.ToLowerInvariant()
  $r.state='blocked';$r.error='Test XML captured; requires separate regression evidence validation'
 }elseif($r.exit_code -eq 0 -and $null -ne $r.exit_code -and $ok -and $r.tested_sha -eq $c.head_sha){$r.state='passed'}
 elseif(Select-String "$job\unity.log" -Pattern 'error CS[0-9]+' -Quiet){$r.state='failed'}
 else{$r.state='blocked';$r.error='Unity did not complete the compiler gate; inspect the native log'}
} catch {$r.state='blocked';$r.error=$_.Exception.Message}
finally {
 if($p -and -not $p.HasExited){& taskkill /F /T /PID $p.Id | Out-Null}
 try {
  if($touched){
   if($installed){Move-Item $harness "$job\harness";if(Test-Path "$harness.meta"){Move-Item "$harness.meta" "$job\harness.meta"}}
   if((Git @('status','--porcelain'))){
    Git @('stash','push','--include-untracked','-m',"workflows-unity-$($c.job_id)-generated") | Out-Null
    $ref="refs/workflows/jobs/$($c.job_id)/generated"
    Git @('update-ref',$ref,(Git @('rev-parse','stash@{0}'))) | Out-Null;$r.generated_backup=$ref
   }
   Git @('checkout','--detach',$original) | Out-Null
   Git @('lfs','checkout') | Out-Null
   if((Git @('status','--porcelain')) -or (Git @('rev-parse','HEAD')) -ne $original){throw 'Checkout cleanup failed'}
  }
  if($owned){$r.checkout_clean=$true;Remove-Item -Recurse $lock}
 } catch {$r.state='blocked';$r.error='Cleanup failed; lane stays locked: '+$_.Exception.Message}
 $r.finished_at=(Get-Date).ToUniversalTime().ToString('o')
 $r | ConvertTo-Json -Depth 4 | Set-Content "$job\result.json.tmp"
 Move-Item "$job\result.json.tmp" "$job\result.json"
}

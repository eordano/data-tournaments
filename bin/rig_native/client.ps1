$ErrorActionPreference='Stop'
$c=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('CONFIG_BASE64'))|ConvertFrom-Json
$root=$c.job_dir;$session=$c.session_id;$binary=$c.binary
if($session -notmatch '^[0-9a-f]{32}$' -or $root -ne ('C:/bugtest/workflows-clients/'+$session)){throw 'Invalid client session path'}
if((Get-FileHash -Algorithm SHA256 -LiteralPath $binary).Hash.ToLowerInvariant() -ne $c.binary_sha256){throw 'Client binary fingerprint changed'}
if($c.duration_seconds -lt 1 -or $c.duration_seconds -gt 900){throw 'Invalid client lifetime'}
$claim=[IO.File]::Open($root+'/runner.claim',[IO.FileMode]::CreateNew);$claim.Dispose()
$p=$null;$owned=$false;$prefs=$null;$backup=$null;$prefsExisted=$false;$r=@{session_id=$session;state='failed'}
try {
 if([DateTimeOffset]::UtcNow.ToUnixTimeSeconds() -ge $c.expires_at -or (Test-Path ($root+'/stop'))){throw 'Session expired before launch'}
 New-Item -ItemType Directory $c.lock|Out-Null;$owned=$true
 ('workflows-client-'+$session)|Set-Content ($c.lock+'/holder')
 if(@(Get-NetTCPConnection -LocalPort 8123 -State Listen -ErrorAction SilentlyContinue).Count){throw 'MCP port is already in use; refusing to attach to another client'}
 # Only local MetaForge login is exposed, never wallet export or account creation.
 if(@(Get-Process Explorer,Decentraland -ErrorAction SilentlyContinue | Where-Object {$_.Path -ne (Join-Path $env:WINDIR 'explorer.exe')}).Count){throw 'Another Explorer is running; refusing to replace its login'}
 $prefsDir=Join-Path $env:USERPROFILE 'AppData/LocalLow/Decentraland/Explorer'
 New-Item -ItemType Directory -Force $prefsDir|Out-Null
 $prefs=Join-Path $prefsDir 'userdata_0.json';$prefsExisted=Test-Path $prefs
 $backup=$root+'/prefs-before-login.json'
 if($prefsExisted){Copy-Item -LiteralPath $prefs -Destination $backup}
 if($c.metaforge.account -notmatch '^[A-Za-z0-9_-]{1,64}$'){throw 'Invalid MetaForge account'}
 $si=[Diagnostics.ProcessStartInfo]::new()
 $si.FileName=$c.metaforge.binary
 $si.Arguments='--skip-update-check account login '+$c.metaforge.account+' --id 0 --non-interactive'
 $si.UseShellExecute=$false;$si.CreateNoWindow=$true
 $si.RedirectStandardOutput=$true;$si.RedirectStandardError=$true
 $auth=[Diagnostics.Process]::Start($si)
 try {
  $outTask=$auth.StandardOutput.ReadToEndAsync();$errTask=$auth.StandardError.ReadToEndAsync()
  if(-not $auth.WaitForExit(30000)){$auth.Kill();$auth.WaitForExit();throw 'MetaForge login timed out'}
  if($auth.ExitCode -ne 0){throw 'MetaForge login failed; operator must check the configured test account'}
 } finally {if(-not $auth.HasExited){$auth.Kill();$auth.WaitForExit()};$auth.Dispose()}
 $data=Get-Content -LiteralPath $prefs -Raw|ConvertFrom-Json
 $identity=$data.Strings.'Web3Authentication.Identity'|ConvertFrom-Json
 if(-not $identity -or [DateTimeOffset]::Parse($identity.expiration) -le [DateTimeOffset]::UtcNow.AddSeconds(60)){throw 'MetaForge identity is expired'}
 $data.Bools.PSObject.Properties.Remove('Web3Authentication.GuestSessionActive')
 [IO.File]::WriteAllText($prefs,($data|ConvertTo-Json -Depth 30),[Text.UTF8Encoding]::new($false))
 $arguments=@('-screen-fullscreen','0','-screen-width','1280','-screen-height','720','-logFile',($root+'/client.log'))+@($c.args)

 if($arguments -contains '"'){throw 'Invalid client arguments'}
 $quoted=@($arguments|ForEach-Object {'"'+($_ -replace '"','\"')+'"'}) -join ' '
 $p=Start-Process -FilePath $binary -ArgumentList $quoted -PassThru
 $handle=$p.Handle
 if($p.HasExited){throw 'Client exited before ownership could be recorded'}
 $receipt=@{session_id=$session;process_id=$p.Id;started_at=$p.StartTime.ToUniversalTime().ToString('o');executable=$p.Path;binary_sha256=$c.binary_sha256;source_sha=$c.source_sha}
 $receipt|ConvertTo-Json -Compress|Set-Content ($root+'/client.json.tmp')
 Move-Item ($root+'/client.json.tmp') ($root+'/client.json')
 $deadline=[DateTimeOffset]::FromUnixTimeSeconds($c.expires_at).UtcDateTime
 $reason='client exited'
 while(-not $p.HasExited){
  if((Test-Path ($root+'/stop')) -or [DateTime]::UtcNow -ge $deadline -or ((Test-Path ($root+'/client.log')) -and (Get-Item ($root+'/client.log')).Length -gt 67108864)){
   $reason=if(Test-Path ($root+'/stop')){'requested stop'}else{'session budget reached'}
   $p.CloseMainWindow()|Out-Null
   if(-not $p.WaitForExit(5000)){$p.Kill();$p.WaitForExit()}
   break
  }
  Start-Sleep -Milliseconds 250
 }
 $r.exit_code=$p.ExitCode;$r.state='complete';$r.reason=$reason
} catch {$r.error=$_.Exception.Message}
finally {
 if($p -and -not $p.HasExited){$p.Kill();$p.WaitForExit()}
 if($prefs -and $backup){
  if($prefsExisted -and (Test-Path $backup)){Copy-Item -LiteralPath $backup -Destination $prefs -Force;Remove-Item -LiteralPath $backup}
  elseif(-not $prefsExisted -and (Test-Path $prefs)){Remove-Item -LiteralPath $prefs}
 }
 if($owned -and ((Get-Content ($c.lock+'/holder') -Raw).Trim() -eq ('workflows-client-'+$session))){Remove-Item -Recurse $c.lock}
 $r.finished_at=[DateTime]::UtcNow.ToString('o')
 $r|ConvertTo-Json -Compress|Set-Content ($root+'/result.json.tmp')
 Move-Item ($root+'/result.json.tmp') ($root+'/result.json')
}

"""Send bounded MCP requests only to the process owned by a Rig client session."""
from __future__ import annotations
import base64
import json
from pathlib import Path
from bin import dbutil, rig_capabilities, unity_executor
from bin.rig_client_policy import ClientRequest, validate_session_id

MAX_RESPONSE_BYTES = 8 * 1024 * 1024

_MAC = r'''
require 'json'
require 'base64'
require 'net/http'
require 'open3'
p=JSON.parse(Base64.strict_decode64('PAYLOAD'))
root=p.fetch('clients_root')+'/'+p.fetch('session_id')
r=JSON.parse(File.read(root+'/client.json'))
raise 'Session ownership mismatch' unless r['session_id']==p['session_id']
pid=Integer(r.fetch('process_id'))
raise 'Invalid PID' unless pid>1
started,status=Open3.capture2('/bin/ps','-p',pid.to_s,'-o','lstart=')
raise 'Client process ownership changed' unless status.success? && started.strip==r.fetch('started_at')
executable,status=Open3.capture2('/bin/ps','-ww','-p',pid.to_s,'-o','comm=')
raise 'Client executable changed' unless status.success? && executable.strip==r.fetch('executable')
listeners,status=Open3.capture2('/usr/sbin/lsof','-nP','-a','-p',pid.to_s,'-iTCP:8123','-sTCP:LISTEN','-t')
raise 'MCP listener is not owned by this client' unless status.success? && listeners.lines.map(&:strip).include?(pid.to_s)
request=Net::HTTP::Post.new('/unity-explorer-mcp',{'Content-Type'=>'application/json','Accept'=>'application/json'})
request.body=JSON.generate(p.fetch('rpc'))
http=Net::HTTP.new('127.0.0.1',8123,nil);http.open_timeout=5;http.read_timeout=30
body='';deadline=Process.clock_gettime(Process::CLOCK_MONOTONIC)+30
http.request(request) do |response|
 raise 'MCP returned a non-success response' unless response.code=='200'
 response.read_body do |chunk|
  raise 'MCP response deadline exceeded' if Process.clock_gettime(Process::CLOCK_MONOTONIC)>deadline
  raise 'MCP response exceeds 8 MiB' if body.bytesize+chunk.bytesize>8388608
  body<<chunk
 end
end
puts JSON.generate(JSON.parse(body))
'''

_WINDOWS = r'''
$ErrorActionPreference='Stop'
$p=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('PAYLOAD'))|ConvertFrom-Json
$root='C:/bugtest/workflows-clients/'+$p.session_id
$r=Get-Content ($root+'/client.json') -Raw|ConvertFrom-Json
if($r.session_id -ne $p.session_id){throw 'Session ownership mismatch'}
$process=Get-Process -Id ([int]$r.process_id)
if($process.StartTime.ToUniversalTime().ToString('o') -ne $r.started_at -or $process.Path -ne $r.executable){throw 'Client process ownership changed'}
$listeners=@(Get-NetTCPConnection -LocalPort 8123 -State Listen -ErrorAction SilentlyContinue | Where-Object {$_.OwningProcess -eq $process.Id})
if($listeners.Count -eq 0){throw 'MCP listener is not owned by this client'}
Add-Type -AssemblyName System.Net.Http
$handler=New-Object System.Net.Http.HttpClientHandler
$handler.AllowAutoRedirect=$false;$handler.UseProxy=$false;$handler.UseDefaultCredentials=$false
$http=New-Object System.Net.Http.HttpClient($handler)
$http.Timeout=[TimeSpan]::FromSeconds(30)
try {
 $content=New-Object System.Net.Http.StringContent(($p.rpc|ConvertTo-Json -Compress -Depth 32),[Text.Encoding]::UTF8,'application/json')
 $message=New-Object System.Net.Http.HttpRequestMessage([System.Net.Http.HttpMethod]::Post,'http://127.0.0.1:8123/unity-explorer-mcp')
 $message.Content=$content
 $response=$http.SendAsync($message,[System.Net.Http.HttpCompletionOption]::ResponseHeadersRead).GetAwaiter().GetResult()
 if([int]$response.StatusCode -ne 200){throw 'MCP returned a non-success response'}
 $stream=$response.Content.ReadAsStreamAsync().GetAwaiter().GetResult()
 $memory=New-Object IO.MemoryStream;$buffer=New-Object byte[] 32768
 $cancel=New-Object Threading.CancellationTokenSource;$cancel.CancelAfter(30000)
 while(($count=$stream.ReadAsync($buffer,0,$buffer.Length,$cancel.Token).GetAwaiter().GetResult()) -gt 0){if($memory.Length+$count -gt 8388608){throw 'MCP response exceeds 8 MiB'};$memory.Write($buffer,0,$count)}
 [Text.Encoding]::UTF8.GetString($memory.ToArray())
} finally {$http.Dispose()}
'''


def script_for(worker, session_id, intent):
    validate_session_id(session_id)
    if intent.action != 'mcp' or not intent.interaction_json:
        raise ValueError('This transport accepts MCP client interactions only')
    call = json.loads(intent.interaction_json)
    rpc = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}
    if call['method'] != 'tools/list':
        rpc.update(method='tools/call', params={'name': call['method'], 'arguments': call['arguments']})
    message = {'session_id': session_id, 'rpc': rpc}
    if worker['platform'] == 'macos':
        message['clients_root'] = unity_executor.mac_state_dir(worker) + '/workflows-clients'
    payload = base64.b64encode(json.dumps(message, allow_nan=False).encode()).decode()
    templates = {'windows': _WINDOWS, 'macos': _MAC}
    if worker['platform'] not in templates:
        raise ValueError('Unsupported native client platform')
    return templates[worker['platform']].replace('PAYLOAD', payload)


def call(token, value, *, config, rig):
    intent = ClientRequest.parse(value)
    owner = rig_capabilities.resolve(token)
    if intent.action == 'alttester':
        raise NotImplementedError('AltTester transport requires a verified instrumented client endpoint')
    with dbutil.connect(readonly=True) as conn:
        row = conn.execute("SELECT * FROM campaign_rig_client WHERE execution_id=? AND host=? AND state='running'", (owner['execution_id'], intent.host)).fetchone()
    if row is None:
        raise ValueError('No running client owned by this work order')
    worker = next((w for w in config['workers'] if w['id'] == intent.host), None)
    if worker is None:
        raise ValueError('Native client host is not configured')
    script = script_for(worker, row['session_id'], intent)
    output = unity_executor.remote(worker, Path(rig), script)
    if len(output.encode()) > MAX_RESPONSE_BYTES:
        raise ValueError('MCP response exceeds 8 MiB')
    response = unity_executor.packet(output)
    if not isinstance(response, dict) or response.get('jsonrpc') != '2.0' or response.get('id') != 1:
        raise ValueError('Invalid MCP response identity')
    return response

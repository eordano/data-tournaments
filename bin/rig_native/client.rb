require 'json'
require 'base64'
require 'fileutils'
require 'digest'
require 'open3'
require 'socket'
require 'time'

c=JSON.parse(Base64.strict_decode64('CONFIG_BASE64'))
root=c.fetch('job_dir'); session=c.fetch('session_id'); binary=c.fetch('binary')
raise 'Invalid session identity' unless session.match?(/\A[0-9a-f]{32}\z/)
raise 'Invalid session path' unless root==File.dirname(c.fetch('lock'))+'/workflows-clients/'+session
raise 'Client binary fingerprint changed' unless Digest::SHA256.file(binary).hexdigest==c.fetch('binary_sha256')
raise 'Invalid lifetime' unless c['duration_seconds'].is_a?(Integer) && (1..900).cover?(c['duration_seconds'])
raise 'Client is outside dcl.one' unless c.fetch('args').each_cons(2).include?(['--realm','https://dcl.one']) && c['args'].each_cons(2).include?(['--base-domain','dcl.one'])
claim=File.open(root+'/runner.claim',File::WRONLY|File::CREAT|File::EXCL);claim.write(Process.pid);claim.close
pid=nil;owned=false;prefs=nil;backup=nil;prefs_existed=false;result={session_id:session,state:'failed'}
begin
 raise 'Session expired before launch' if Time.now.to_i>=c.fetch('expires_at') || File.exist?(root+'/stop')
 Dir.mkdir(c.fetch('lock'));owned=true
 File.write(c['lock']+'/holder','workflows-client-'+session)
 begin
  socket=TCPSocket.new('127.0.0.1',8123);socket.close
  raise 'MCP port is already in use; refusing to attach to another client'
 rescue Errno::ECONNREFUSED
 end
 # MetaForge login writes only local preferences; never invoke --auto-login,
 # account creation, export, signing, or update commands on an agent's behalf.
 other,status=Open3.capture2('/usr/bin/pgrep','-x','Explorer')
 raise 'Another Explorer is running; refusing to replace its login' unless other.strip.empty? && status.exitstatus==1
 app_support=File.join(Dir.home,'Library','Application Support')
 editor=File.join(app_support,'Decentraland','Explorer')
 player=File.join(app_support,'com.Decentraland.Explorer')
 prefs_dir=File.directory?(editor) ? editor : (File.directory?(player) ? player : editor)
 FileUtils.mkdir_p(prefs_dir)
 prefs=File.join(prefs_dir,'userdata_0.json');prefs_existed=File.file?(prefs)
 backup=root+'/prefs-before-login.json'
 File.open(backup,File::WRONLY|File::CREAT|File::EXCL,0600){|f|f.write(File.binread(prefs))} if prefs_existed
 auth=c.fetch('metaforge')
 raise 'Invalid MetaForge account' unless auth.fetch('account').match?(/\A[A-Za-z0-9_-]{1,64}\z/)
 require 'timeout'
 auth_pid=Process.spawn(auth.fetch('binary'),'--skip-update-check','account','login',auth.fetch('account'),'--id','0','--non-interactive',out:File::NULL,err:File::NULL)
 begin
  _,auth_status=Timeout.timeout(30){Process.waitpid2(auth_pid)}
  auth_pid=nil
  raise 'MetaForge login failed; operator must check the configured test account' unless auth_status.success?
 ensure
  if auth_pid;begin;Process.kill('KILL',auth_pid);Process.waitpid(auth_pid);rescue Errno::ESRCH,Errno::ECHILD;end;end
 end
 data=JSON.parse(File.read(prefs))
 identity=JSON.parse(data.fetch('Strings').fetch('Web3Authentication.Identity'))
 raise 'MetaForge identity is expired' unless Time.parse(identity.fetch('expiration'))>Time.now+60
 data.fetch('Bools',{}).delete('Web3Authentication.GuestSessionActive')
 File.write(prefs,JSON.generate(data));File.chmod(0600,prefs)
 args=['-screen-fullscreen','0','-screen-width','1280','-screen-height','720','-logFile',root+'/client.log']+c.fetch('args')

 child_env=ENV.to_h.select{|k,_|%w[HOME USER LOGNAME PATH TMPDIR LANG LC_ALL].include?(k)}
 child_env['PATH']='/usr/bin:/bin:/usr/sbin:/sbin'
 pid=Process.spawn(child_env,binary,*args,out:root+'/stdout.log',err:[:child,:out],pgroup:true,unsetenv_others:true)
 started,status=Open3.capture2('/bin/ps','-p',pid.to_s,'-o','lstart=')
 raise 'Client exited before ownership could be recorded' unless status.success?
 executable,status=Open3.capture2('/bin/ps','-ww','-p',pid.to_s,'-o','comm=')
 raise 'Client executable could not be verified' unless status.success? && executable.strip==binary
 receipt={session_id:session,process_id:pid,started_at:started.strip,executable:binary,binary_sha256:c['binary_sha256'],source_sha:c['source_sha']}
 File.write(root+'/client.json.tmp',JSON.generate(receipt));File.rename(root+'/client.json.tmp',root+'/client.json')
 deadline=Process.clock_gettime(Process::CLOCK_MONOTONIC)+[c['duration_seconds'],c['expires_at']-Time.now.to_i].min
 reason='client exited'
 loop do
  waited=Process.waitpid2(pid,Process::WNOHANG)
  if waited;result[:exit_code]=waited[1].exitstatus;pid=nil;break;end
  if File.exist?(root+'/stop') || Process.clock_gettime(Process::CLOCK_MONOTONIC)>=deadline || (File.file?(root+'/client.log') && File.size(root+'/client.log')>64*1024*1024)
   reason=File.exist?(root+'/stop') ? 'requested stop' : 'session budget reached'
   Process.kill('TERM',-pid) rescue nil
   50.times do
    waited=Process.waitpid2(pid,Process::WNOHANG)
    if waited;result[:exit_code]=waited[1].exitstatus;pid=nil;break;end
    sleep 0.1
   end
   break
  end
  sleep 0.25
 end
 result[:state]='complete';result[:reason]=reason
rescue => e
 result[:error]=e.message
ensure
 if pid
  Process.kill('KILL',-pid) rescue nil
  Process.waitpid(pid) rescue nil
 end
 if prefs && backup
  if prefs_existed && File.file?(backup);FileUtils.cp(backup,prefs);File.chmod(0600,prefs);File.delete(backup)
  elsif !prefs_existed;File.delete(prefs) if File.file?(prefs);end
 end
 if owned && File.read(c['lock']+'/holder')=='workflows-client-'+session
  FileUtils.rm_rf(c['lock'])
 end
 result[:finished_at]=Time.now.utc.iso8601
 File.write(root+'/result.json.tmp',JSON.generate(result));File.rename(root+'/result.json.tmp',root+'/result.json')
end

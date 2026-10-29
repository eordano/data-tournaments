require 'json'
require 'base64'
require 'open3'
require 'fileutils'
require 'time'
ENV['PATH']='/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin'
c = JSON.parse(Base64.decode64('CONFIG_BASE64'))
repo=c.fetch('checkout'); job=c.fetch('job_dir'); lock=c.fetch('lock')
begin
 File.open(job+'/runner.claim',File::WRONLY|File::CREAT|File::EXCL){|f|f.write(Process.pid)}
rescue Errno::EEXIST
 exit 0
end
result={job_id:c.fetch('job_id'), head_sha:c.fetch('head_sha'), base_sha:c.fetch('base_sha'), worker_id:c.fetch('worker_id'), state:'blocked', started_at:Time.now.utc.iso8601}
owned=false; touched=false; installed=false; pid=nil; original=nil
harness=File.join(repo,c.fetch('project'),'Assets/Editor/WorkflowsCompile')
def git(repo,*args)
 out,err,status=Open3.capture3({'GIT_LFS_SKIP_SMUDGE'=>'1','GIT_TERMINAL_PROMPT'=>'0'},'git','-c','core.hooksPath=/dev/null','-C',repo,*args)
 raise "Git #{args.first} failed: #{err[0,1000]}" unless status.success?
 out.strip
end
begin
 Dir.mkdir(lock); owned=true
 File.write(File.join(lock,'holder'),"workflows-unity-#{c['job_id']}")
 raise 'Checkout contains local changes' unless git(repo,'status','--porcelain').empty?
 pids,_=Open3.capture2('pgrep','-x','Unity');raise 'Unity is already running' unless pids.empty?
 original=git(repo,'rev-parse','HEAD')
 raise 'Worker base differs from pinned source' unless original==c['base_sha']
 if c['bundle']
  git(repo,'bundle','verify',c['bundle'])
  git(repo,'bundle','unbundle',c['bundle'])
 end
 git(repo,'cat-file','-e',c['head_sha']+'^{commit}')
 git(repo,'merge-base','--is-ancestor',c['base_sha'],c['head_sha'])
 git(repo,'checkout','--detach',c['head_sha']); touched=true
 git(repo,'lfs','checkout')
 raise 'Wrong tested commit' unless git(repo,'rev-parse','HEAD')==c['head_sha']
 project=File.join(repo,c['project'])
 version=File.read(File.join(project,'ProjectSettings/ProjectVersion.txt'))[/^m_EditorVersion: (.+)$/,1].to_s.strip
 raise 'Unity editor version mismatch' unless version==c['editor_version']
 editor=File.join(c['editors'],version,'Unity.app/Contents/MacOS/Unity')
 raise 'Unity editor missing' unless File.file?(editor)
 pointers=git(repo,'lfs','ls-files').lines.select{|line|line.match(/^[0-9a-f]+ - /) && !line.include?('/Libraries/Windows/')}
 raise 'Missing relevant Git LFS assets' unless pointers.empty?
 mode=c.fetch('check_mode','compile')
 raise 'Invalid check mode' unless ['compile','editmode'].include?(mode)
 result[:check_mode]=mode
 log=job+'/unity.log'
 args=['-batchmode','-buildTarget','StandaloneOSX','-projectPath',project,'-logFile',log]
 if mode=='editmode'
  filter=c.fetch('test_filter')
  raise 'Invalid test filter' unless filter.match?(/\A[A-Za-z_][A-Za-z0-9_.]{0,255}\z/)
  result[:test_filter]=filter
  args+=['-runTests','-testPlatform','EditMode','-testFilter',filter,'-testResults',job+'/tests.xml']
 else
  raise 'Reserved compiler harness already exists' if File.exist?(harness)
  FileUtils.mkdir_p(harness);installed=true
  File.write(harness+'/Compile.cs',Base64.decode64(c['harness']))
  File.write(harness+'/Workflows.Compile.Editor.asmdef',JSON.generate({name:'Workflows.Compile.Editor',includePlatforms:['Editor']}))
  args+=['-quit','-executeMethod','WorkflowsCompile.Verify']
 end
 pid=Process.spawn(editor,*args,out:job+'/stdout.log',err:[:child,:out],pgroup:true)
 File.write(job+'/unity.pid',pid.to_s)
 %w[TERM HUP INT].each{|sig|Signal.trap(sig){Process.kill('TERM',-pid) rescue nil; raise 'Runner interrupted'}}
 deadline=Time.now+c['timeout_s'];rc=nil
 loop do
  status=Process.waitpid2(pid,Process::WNOHANG)
  if status;rc=status[1].exitstatus;break;end
  if Time.now>deadline
   Process.kill('KILL',-pid) rescue nil;Process.waitpid(pid) rescue nil
   raise 'Unity compiler timed out'
  end
  sleep 1
 end
 pid=nil
 result[:exit_code]=rc
 result[:tested_sha]=git(repo,'rev-parse','HEAD')
 result[:editor_version]=version
 output=File.read(log)
 if mode=='editmode'
  require 'digest'
  raise 'Unity test run produced no XML' unless File.file?(job+'/tests.xml')
  result[:test_xml_sha256]=Digest::SHA256.file(job+'/tests.xml').hexdigest
  result[:state]='blocked';result[:error]='Test XML captured; requires separate regression evidence validation'
 elsif rc==0 && output.include?('WORKFLOWS_COMPILE_OK') && result[:tested_sha]==c['head_sha']
  result[:state]='passed'
 elsif output.match(/error CS[0-9]+/)
  result[:state]='failed'
 else
  result[:state]='blocked';result[:error]='Unity did not complete the compiler gate; inspect the native log'
 end
rescue => e
 result[:state]='blocked';result[:error]=e.message
ensure
 if pid
  Process.kill('KILL',-pid) rescue nil;Process.waitpid(pid) rescue nil
 end
 begin
  if touched
   if installed
    FileUtils.mv(harness,job+'/harness')
    FileUtils.mv(harness+'.meta',job+'/harness.meta') if File.exist?(harness+'.meta')
   end
   unless git(repo,'status','--porcelain').empty?
    git(repo,'stash','push','--include-untracked','-m',"workflows-unity-#{c['job_id']}-generated")
    ref="refs/workflows/jobs/#{c['job_id']}/generated"
    git(repo,'update-ref',ref,git(repo,'rev-parse','stash@{0}'));result[:generated_backup]=ref
   end
   git(repo,'checkout','--detach',original)
   git(repo,'lfs','checkout')
   raise 'Checkout cleanup failed' unless git(repo,'status','--porcelain').empty? && git(repo,'rev-parse','HEAD')==original
  end
  result[:checkout_clean]=true if owned
  FileUtils.rm_rf(lock) if owned
 rescue => e
  result[:state]='blocked';result[:error]="Cleanup failed; lane stays locked: #{e.message}"
 end
 result[:finished_at]=Time.now.utc.iso8601
 File.write(job+'/result.json.tmp',JSON.generate(result));File.rename(job+'/result.json.tmp',job+'/result.json')
end

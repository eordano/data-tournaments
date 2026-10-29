# Run as the campaign worker in a disposable checkout, with --disable-networking.
# This is a real guest test: a successful Nix build alone does not pass it.
{
  pkgs,
  sandboxedAgents,
}:
import ../nix/campaign-authoring-vm.nix {
  inherit pkgs sandboxedAgents;
  agentBinaryDrv = pkgs.writeShellScriptBin "hermes" ''
        set -eu
        ${pkgs.python3}/bin/python3 -c 'import os,json,tempfile
    count=0
    for root, dirs, files in os.walk("/nix/store"):
     for name in dirs + files:
      try: os.lstat(os.path.join(root,name));count+=1
      except FileNotFoundError: pass
     if count >= 600000:break
    print(json.dumps({"store_entries_visited":count,"post_scan_read":open("/etc/os-release").read().splitlines()[0]}))
    assert count >= 600000
    with tempfile.NamedTemporaryFile(dir=os.getcwd(),prefix=".harness-store-probe-") as f:
     f.write(b"read-write probe");f.flush();assert open(f.name,"rb").read()==b"read-write probe"
    print("WORKTREE_WRITE_READ_DELETE_PASS")'
        ${pkgs.coreutils}/bin/mktemp
        ${pkgs.gnused}/bin/sed -n '1p' /etc/os-release
        echo STORE_SCAN_REGRESSION_PASS
  '';
}

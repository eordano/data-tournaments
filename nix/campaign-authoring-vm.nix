# Candidate authoring VM. Promotion requires the store-scan and agent checks.
{
  pkgs,
  sandboxedAgents,
  hermesAgent ? import ./campaign-hermes-runtime.nix { inherit pkgs sandboxedAgents; },
  agentBinaryDrv ? hermesAgent,
}:
let
  campaignTirith = pkgs.tirith.overrideAttrs (old: {
    patches = (old.patches or [ ]) ++ [ ./tirith-quoted-pipeline.patch ];
  });
  spec = import (sandboxedAgents.outPath + "/hermes/default.nix") {
    inherit pkgs;
    hermes-agent = hermesAgent;
  };
  campaignConfig =
    pkgs.runCommand "campaign-hermes-config"
      {
        nativeBuildInputs = [ (pkgs.python3.withPackages (ps: [ ps.pyyaml ])) ];
      }
      ''
        cp -r ${spec.configDir} $out
        chmod -R u+w $out
        python3 - "$out/config.yaml" <<'PY'
        import pathlib, sys, yaml
        path = pathlib.Path(sys.argv[1])
        config = yaml.safe_load(path.read_text()) or {}
        config.setdefault("security", {})["tirith_path"] = "${campaignTirith}/bin/tirith"
        # Campaign work orders already have titles. Keep Hermes's derived title,
        # but avoid a competing inference request just to rename its session.
        config.setdefault("auxiliary", {}).setdefault("title_generation", {})["model_upgrade_enabled"] = False
        # This tool always requires interactive approval in oneshot runs. Do not
        # advertise it as available or relax approval checks to make it work.
        agent = config.setdefault("agent", {})
        agent.setdefault("tool_loop_guardrails", {})["hard_stop_enabled"] = True
        disabled = agent.get("disabled_toolsets", [])
        if isinstance(disabled, str):
            disabled = [name.strip() for name in disabled.split(",") if name.strip()]
        # External web search/extraction cannot work inside the offline campaign.
        # Repository reads use the scoped local Forge helper instead.
        agent["disabled_toolsets"] = list(dict.fromkeys([*disabled, "code_execution", "web"]))
        path.write_text(yaml.safe_dump(config, sort_keys=False))
        PY
      '';
in
sandboxedAgents.lib.mkMicrovmSandbox {
  inherit pkgs agentBinaryDrv;
  agentName = "hermes";
  version = hermesAgent.version;
  agentBinaryRelPath = "bin/hermes";
  configFileName = spec.configFileName;
  configDir = campaignConfig;
  inherit (spec) sandboxHomeDest xdgRemaps;
  inherit (spec.microvm) sandboxInitLines;
  # Investigations inspect native plugins and must distinguish binaries from
  # Git LFS pointers before treating a string search as meaningful evidence.
  extraGuestPackages = spec.microvm.extraGuestPackages ++ [ pkgs.file ];
  extraEnvVars = spec.extraEnvVars // spec.microvm.extraEnvVars;
  useVirtiofs = true;
  enableEscapeHatch = false;
  extraGuestModules = [
    ({ lib, ... }: {
      microvm.shares = lib.mkForce [
        {
          # The existing launcher waits for this socket. Keep a small empty
          # share so worktree UID mapping and socket readiness stay unchanged.
          tag = "nix-store";
          source = "${pkgs.runCommand "empty-store-share" { } "mkdir -p $out"}";
          mountPoint = "/run/unused-store-share";
          proto = "virtiofs";
        }
        {
          tag = "env-share";
          source = "/tmp/microvm-hermes/env";
          mountPoint = "/run/env";
          proto = "virtiofs";
        }
        {
          # Avoid retaining an O_PATH descriptor for each traversed store inode.
          # microvm-guest keeps /nix/store mounted read-only.
          tag = "store-readonly";
          source = "/nix/store";
          mountPoint = "/nix/store";
          proto = "9p";
        }
      ];
      systemd.services.sandbox-setup.serviceConfig = {
        StandardOutput = "journal+console";
        StandardError = "journal+console";
      };
    })
  ];
}

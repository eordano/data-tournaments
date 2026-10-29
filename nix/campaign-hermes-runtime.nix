{ pkgs, sandboxedAgents }:
let
  system = pkgs.stdenv.hostPlatform.system;
  runtimePkgs = import sandboxedAgents.inputs.nixpkgs {
    inherit system;
    overlays = [ sandboxedAgents.overlays.default ];
  };
  source = sandboxedAgents.inputs.hermes-agent;
  patchedSource = runtimePkgs.applyPatches {
    name = "campaign-hermes-source";
    src = source;
    patches = [
      ./hermes-inflight-compaction.patch
      ./hermes-investigation-report-tool.patch
      ./hermes-reasoning-stop.patch
      ./hermes-continuation-reset.patch
      ./hermes-read-range-arguments.patch
      ./hermes-terminal-alias.patch
      ./hermes-readonly-terminal-guard.patch
    ];
  };
in
runtimePkgs.callPackage (sandboxedAgents.outPath + "/overlays/hermes-python.nix") {
  claudeAgent = runtimePkgs.callPackage (sandboxedAgents.outPath + "/claude/claude-binary.nix") { };
  codexAgent = runtimePkgs.callPackage (
    sandboxedAgents.outPath + "/codex/codex-binary-prebuilt.nix"
  ) { };
  opencodeAgent =
    runtimePkgs.callPackage (sandboxedAgents.outPath + "/opencode/opencode-binary.nix")
      {
        src = sandboxedAgents.inputs.opencode-src;
        bun = runtimePkgs.callPackage (sandboxedAgents.outPath + "/opencode/bun.nix") { };
      };
  hermes-agent-src = patchedSource;
  inherit (source.inputs) uv2nix pyproject-nix pyproject-build-systems;
}

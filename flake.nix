{
  description = "data-tournaments — single-elimination LLM agent brackets w/ Langfuse";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs =
    {
      self,
      nixpkgs,
      flake-utils,
    }:
    flake-utils.lib.eachDefaultSystem (
      system:
      let
        pkgs =
          if nixpkgs.lib.hasSuffix "-linux" system then
            nixpkgs.legacyPackages.${system}
          else
            import nixpkgs {
              inherit system;
              config.allowUnsupportedSystem = true;
            };

        python = pkgs.python3.override {
          packageOverrides = pyFinal: _pyPrev: {
            magicattr = pyFinal.callPackage ./packages/magicattr.nix { };
            gepa = pyFinal.callPackage ./packages/gepa.nix { };
            dspy = pyFinal.callPackage ./packages/dspy.nix { };
          };
        };

        pythonEnv = python.withPackages (
          ps: with ps; [
            langfuse
            httpx
            dspy
            gepa
            pydantic
            pyyaml
            pytest
            pytest-asyncio
          ]
        );

        binSrc = pkgs.runCommand "data-tournaments-bin" { } ''
          mkdir -p $out
          cp ${./bin/run-tournament.py} $out/run-tournament.py
          cp ${./bin/hermes_mcp_server.py} $out/hermes_mcp_server.py
          cp ${./bin/judgement.py} $out/judgement.py
          cp ${./bin/swiss.py} $out/swiss.py
          cp ${./bin/judgement_schema.sql} $out/judgement_schema.sql
          cp ${./bin/with_lock.py} $out/with_lock.py
        '';

        mcp-server = pkgs.writeShellApplication {
          name = "tournament-mcp-server";
          runtimeInputs = [ pythonEnv ];
          text = ''
            exec ${pythonEnv}/bin/python3 ${binSrc}/hermes_mcp_server.py "$@"
          '';
        };

        run-tournament = pkgs.writeShellApplication {
          name = "run-tournament";
          runtimeInputs = [ pythonEnv ];
          text = ''
            export PYTHONPATH="${binSrc}:''${PYTHONPATH:-}"
            exec ${pythonEnv}/bin/python3 ${binSrc}/run-tournament.py "$@"
          '';
        };

        tournament-ui = pkgs.callPackage ./packages/tournament-ui.nix { };

        releaseClientPython = pkgs.python3.withPackages (ps: [
          ps.pydantic
          ps.temporalio
        ]);
        releaseClientSource = pkgs.runCommandLocal "data-tournaments-release-client-source" { } ''
          mkdir -p "$out/bin"
          cp -R ${./bin}/. "$out/bin/"
        '';
        releaseClient = pkgs.writeShellApplication {
          name = "data-tournaments-release-client";
          text = ''
            export PYTHONPATH="${releaseClientSource}''${PYTHONPATH:+:''${PYTHONPATH}}"
            exec ${releaseClientPython}/bin/python3 -m bin.release_workflow.client "$@"
          '';
        };
        releaseClientChecked =
          pkgs.runCommandLocal "data-tournaments-release-client-checked"
            { nativeBuildInputs = [ pkgs.gnugrep ]; }
            ''
              set -euo pipefail
              ${releaseClient}/bin/data-tournaments-release-client --help >help
              grep -Fq "Start / inspect / approve unity release workflows" help
              grep -Fq ${pkgs.lib.escapeShellArg (toString releaseClientPython)} \
                ${releaseClient}/bin/data-tournaments-release-client
              grep -Fq ${pkgs.lib.escapeShellArg (toString releaseClientSource)} \
                ${releaseClient}/bin/data-tournaments-release-client
              test -f ${releaseClientSource}/bin/release_workflow/client.py
              test -f ${releaseClientSource}/bin/release_workflow/workflow.py
              mkdir -p "$out/bin"
              ln -s ${releaseClient}/bin/data-tournaments-release-client \
                "$out/bin/data-tournaments-release-client"
            '';
        campaign-validator-guest-src = pkgs.runCommandLocal "campaign-validator-guest-src" { } ''
          mkdir -p $out
          cp ${./bin/campaign_validation_guest.py} $out/campaign_validation_guest.py
        '';

        campaign-validator-guest = pkgs.writeShellApplication {
          name = "campaign-validation-guest";
          runtimeInputs = [ pkgs.python3 ];
          text = ''
            exec ${pkgs.python3}/bin/python3 \
              ${campaign-validator-guest-src}/campaign_validation_guest.py "$@"
          '';
        };
        campaign-validator-runtime = pkgs.buildEnv {
          name = "campaign-validator-runtime";
          ignoreCollisions = true;
          paths = [
            pythonEnv
            pkgs.bash
            pkgs.coreutils
            (pkgs.writeShellScriptBin "arch" ''
              exec ${pkgs.coreutils}/bin/uname -m
            '')
            pkgs.curl
            pkgs.git
            pkgs.gnumake
            pkgs.nodejs_26
            pkgs.sqlite
            pkgs.unzip
            pkgs.protobuf_21
          ];
        };

        devTools =
          with pkgs;
          [
            shellcheck
            jq
            sqlite
            elixir
            erlang
            caddy
            tailwindcss_4
            esbuild
          ]
          ++ lib.optionals stdenv.hostPlatform.isLinux [ inotify-tools ];
      in
      {
        devShells.default = pkgs.mkShell {
          packages = [
            pythonEnv
            mcp-server
            run-tournament
          ]
          ++ devTools;
          shellHook = ''
            export HEX_HOME="''${HEX_HOME:-/tmp/data-tournaments-hex}"
            export MIX_HOME="''${MIX_HOME:-/tmp/data-tournaments-mix}"
            mkdir -p "$HEX_HOME" "$MIX_HOME"
            if [ ! -d "$MIX_HOME/elixir" ]; then
              mix local.hex --force --if-missing >/dev/null 2>&1 || true
              mix local.rebar --force --if-missing >/dev/null 2>&1 || true
            fi
            export MIX_TAILWIND_PATH="''${MIX_TAILWIND_PATH:-$(command -v tailwindcss)}"
            export MIX_ESBUILD_PATH="''${MIX_ESBUILD_PATH:-$(command -v esbuild)}"
            echo "data-tournaments dev shell"
            echo "  python: $(which python3)  ($(python3 --version))"
            v=$(python3 -c 'import importlib.metadata as m; print(m.version("langfuse"))' 2>/dev/null || echo "??")
            echo "  langfuse: $v"
            echo "  mcp-server: $(which tournament-mcp-server)"
            echo "  orchestrator: $(which run-tournament)"
            echo
            echo "Required env for Langfuse:"
            echo "  LANGFUSE_PUBLIC_KEY  LANGFUSE_SECRET_KEY  LANGFUSE_HOST (optional)"
            echo "Optional env for LLM judge:"
            echo "  set in the tournament config under .judge.api_key_env"
          '';
        };

        apps.default = {
          type = "app";
          program = "${run-tournament}/bin/run-tournament";
        };

        apps.mcp-server = {
          type = "app";
          program = "${mcp-server}/bin/tournament-mcp-server";
        };

        checks.release-client-contract = releaseClientChecked;

        packages = {
          release-client = releaseClientChecked;
          js-sdk-toolchain-offline-cache =
            (pkgs.callPackage ./nix/npm/js-sdk-toolchain/ab46c81/default.nix { }).checkedCache;
          inherit
            pythonEnv
            mcp-server
            run-tournament
            tournament-ui
            campaign-validator-guest
            campaign-validator-runtime
            ;
          default = run-tournament;
        };

        nixosModules.default = import ./nix/module.nix {
          uiPackage = tournament-ui;
          inherit pythonEnv;
          releaseClient = releaseClientChecked;
          validationRuntime = campaign-validator-runtime;
          repoRoot = self;
        };
      }
    );
}

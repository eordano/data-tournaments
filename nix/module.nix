{
  uiPackage,
  pythonEnv,
  releaseClient,
  validationRuntime,
  repoRoot,
}:
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.data-tournaments;
  inherit (cfg) automation;
  repoEtc = "/etc/data-tournaments/repo";
  uiUser = "data-tournaments-ui";
  workerUser = "data-tournaments-worker";
  observerUser = "data-tournaments-observer";
  observationEgressUser = "dt-observation-egress";
  dbGroup = "data-tournaments-db";
  stateDir = "/var/lib/data-tournaments";
  uiStateDir = "/var/lib/data-tournaments-ui";
  workerStateDir = "/var/lib/data-tournaments-worker";
  observerStateDir = "/var/lib/data-tournaments-observer";
  secretStateDir = "/var/lib/data-tournaments-secrets";
  workerRepo = "${workerStateDir}/repo";
  unityWorkerRepo = "${workerStateDir}/unity-repo";
  forgeRoutes = builtins.toJSON (
    {
      "${workerRepo}" = {
        repository = automation.forgePublisher.repository;
        source = automation.sourceRepo;
        base_branch = "main";
      };
    }
    //
      lib.optionalAttrs (cfg.unityPool.executionEnable && automation.forgePublisher.unityRepository != "")
        {
          "${unityWorkerRepo}" = {
            repository = automation.forgePublisher.unityRepository;
            source = cfg.unityPool.sourceRepo;
            base_branch = "dev";
          };
        }
  );
  unityRoute = pkgs.runCommandLocal "data-tournaments-unity-route.json" { } ''
    PYTHONPATH=${runtimeSource} ${pythonEnv}/bin/python3 - <<'PYTHON' > "$out"
    import json
    from bin import unity_validation
    print(json.dumps({
      "repo_path": "${unityWorkerRepo}",
      "source_urls": ["https://github.com/decentraland/unity-explorer.git", "${cfg.forgeOrigin}/decentraland/unity-explorer.git"],
      "environment": {"kind": "unity-native-v1", "source_repo": "${toString cfg.unityPool.sourceRepo}",
        "source_revision": "${cfg.unityPool.sourceRevision}", "editor_version": "6000.5.9f1",
        "adapter_digest": unity_validation.adapter_digest(), "check_timeout_s": 900}
    }, sort_keys=True))
    PYTHON
  '';
  prepareUnityRepo = pkgs.writeShellScript "data-tournaments-prepare-unity-repo" ''
    set -eu
    export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_LFS_SKIP_SMUDGE=1
    source=${lib.escapeShellArg (toString cfg.unityPool.sourceRepo)}
    target=${lib.escapeShellArg unityWorkerRepo}
    if [ ! -e "$target" ]; then
      ${pkgs.git}/bin/git -c safe.directory="$source" -c safe.directory="$source/.git" \
        clone --no-hardlinks --template= "$source" "$target"
    fi
    test "$(${pkgs.git}/bin/git -C "$target" rev-parse HEAD)" = ${lib.escapeShellArg cfg.unityPool.sourceRevision}
    test -z "$(${pkgs.git}/bin/git -C "$target" status --porcelain)"
  '';

  egressProxy = "http://127.0.0.1:${toString automation.egressPort}";
  guestBridge = "10.0.2.100";
  guestProxy = "http://${guestBridge}:${toString automation.egressPort}";
  guestLlm = "http://${guestBridge}:${toString automation.llmRelayPort}/v1";
  hostLlm = "http://127.0.0.1:${toString automation.llmRelayPort}/v1";
  campaignLlmOrigin = cfg.llmOrigin;
  campaignLlmHost = lib.removePrefix "https://" campaignLlmOrigin;
  rigClientHosts =
    lib.concatMapStringsSep "," (worker: worker.id)
      (builtins.fromJSON (builtins.readFile cfg.unityPool.manifest)).workers;
  campaignLlmProvider = "${campaignLlmOrigin}/v1";
  npmRegistry = "http://127.0.0.1:${toString automation.npmRegistryPort}";
  guestNpmRegistry = "http://${guestBridge}:${toString automation.npmRegistryPort}";
  npmCacheDir = "/var/cache/nginx/data-tournaments-npm";
  uiSecretEnvFile = "/run/data-tournaments-ui-secret/environment";
  observationSocketDir = "/run/data-tournaments-observation-egress";
  observationSocket = "${observationSocketDir}/egress.sock";
  canonicalDestination =
    destination:
    let
      parts = lib.splitString ":" destination;
      host = if parts == [ ] then "" else builtins.head parts;
      port = if parts == [ ] then "" else lib.last parts;
    in
    "${lib.toLower (lib.removeSuffix "." host)}:${port}";
  canonicalWorkerDestinations = map canonicalDestination automation.allowedDestinations;
  canonicalObservationDestination = canonicalDestination automation.observationDestination;
  observationHost = lib.removeSuffix ":443" automation.observationDestination;
  observationLabels = lib.splitString "." observationHost;
  observationDestinationValid =
    automation.observationDestination == "${observationHost}:443"
    && builtins.stringLength observationHost <= 253
    && builtins.length observationLabels >= 2
    && !lib.all (label: builtins.match "^[0-9]+$" label != null) observationLabels
    && lib.all (
      label:
      let
        length = builtins.stringLength label;
      in
      length >= 1
      && length <= 63
      && builtins.match "^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?$" label != null
    ) observationLabels;
  runtimeSource = builtins.path {
    path = toString repoRoot;
    name = "data-tournaments-repo";
    filter =
      path: type:
      !(
        type == "directory"
        && builtins.elem (baseNameOf path) [
          "ui"
          "docs"
          "reports"
        ]
      );
  };
  observerRuntimeExec = "${pythonEnv}/bin/python3 -m bin.campaign_observation_relay";
  ledgerHolder = pkgs.writeText "data-tournaments-ledger-holder.py" ''
    import signal
    import sqlite3

    conn = sqlite3.connect("${stateDir}/judgements.db", timeout=30, isolation_level=None)
    conn.execute("PRAGMA query_only = ON")
    conn.execute("SELECT 1").fetchall()
    signal.pause()
  '';
  observationEgressRuntimeExec = "${pythonEnv}/bin/python3 -m bin.campaign_observation_egress";
  runtimeSourceChecked =
    pkgs.runCommandLocal "data-tournaments-campaign-runtime-source-checked" { }
      ''
        export PYTHONPATH=${runtimeSource}
        ${pythonEnv}/bin/python3 - <<'PY'
        from pathlib import Path

        from bin import deterministic_checks

        runtime_source = "${runtimeSource}"
        deterministic_checks._assert_runtime_source({"runtime_source": runtime_source})
        assert Path(deterministic_checks.__file__).resolve().parents[1].samefile(runtime_source)
        PY

        # Exercise the exact module entry point from a cwd which cannot make bin
        # importable accidentally. A zero-event ledger keeps this build contract
        # offline: the observer initializes private health state without creating
        # a Langfuse client or opening a network connection.
        mkdir -p "$TMPDIR/unrelated-cwd/private-state"
        cd "$TMPDIR/unrelated-cwd"
        ${pythonEnv}/bin/python3 - <<'PY'
        import sqlite3

        connection = sqlite3.connect("judgements.db")
        connection.executescript(
            """
            CREATE TABLE campaign_automation_run (
              id INTEGER PRIMARY KEY,
              campaign_id INTEGER NOT NULL
            );
            CREATE TABLE campaign_automation_event (
              id INTEGER PRIMARY KEY,
              run_id INTEGER NOT NULL,
              status TEXT NOT NULL,
              actor TEXT NOT NULL,
              identity_source TEXT NOT NULL,
              source TEXT NOT NULL,
              detail_json TEXT NOT NULL,
              trace_id TEXT NOT NULL,
              created_at TEXT NOT NULL
            );
            """
        )
        connection.close()
        PY
        ${observerRuntimeExec} \
          --db "$TMPDIR/unrelated-cwd/judgements.db" \
          --state-dir "$TMPDIR/unrelated-cwd/private-state" \
          --once
        ${pythonEnv}/bin/python3 - <<'PY'
        import json
        from pathlib import Path

        health = json.loads(Path("private-state/health.json").read_text(encoding="utf-8"))
        assert health["state"] == "healthy"
        assert health["cursor"] == 0
        assert health["latest_event_id"] == 0
        assert health["lag"] == 0
        PY
        # This exits in argparse before opening a socket or resolving DNS, while
        # still exercising the broker's exact production module path.
        ${observationEgressRuntimeExec} --help >/dev/null
        touch "$out"
      '';
  campaignHermesSandboxConfig = pkgs.writeText "data-tournaments-hermes-sandbox.json" "{}\n";
  campaignSourceContract = pkgs.writeShellApplication {
    name = "data-tournaments-campaign-source-contract";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.git
      pkgs.gnugrep
    ];
    text = ''
      set -euo pipefail
      if [ "$#" -ne 2 ]; then
        echo "campaign source contract requires SOURCE_REPO and SOURCE_REVISION" >&2
        exit 64
      fi
      source_repo=$1
      source_revision=$2
      case "$source_repo" in
        ${builtins.storeDir}/*) ;;
        *)
          echo "campaign source refused: source repository is not in the immutable Nix store" >&2
          exit 64
          ;;
      esac
      if ! printf '%s\n' "$source_revision" | ${pkgs.gnugrep}/bin/grep -Eq '^[0-9a-f]{40}$'; then
        echo "campaign source refused: source revision must be 40 lowercase hexadecimal characters" >&2
        exit 64
      fi
      if [ -e "$source_repo/.git/config" ]; then
        echo "campaign source refused: immutable source must not contain .git/config" >&2
        exit 65
      fi
      if [ ! -d "$source_repo/.git" ]; then
        echo "campaign source refused: immutable source is not a cloneable Git repository" >&2
        exit 66
      fi
      actual_revision="$(${pkgs.git}/bin/git \
        -c safe.directory="$source_repo" \
        -c safe.directory="$source_repo/.git" \
        -C "$source_repo" rev-parse --verify 'HEAD^{commit}')"
      if [ "$actual_revision" != "$source_revision" ]; then
        echo "campaign source refused: immutable source HEAD $actual_revision does not match $source_revision" >&2
        exit 67
      fi
    '';
  };
  campaignSourceContractChecked =
    pkgs.runCommandLocal "data-tournaments-campaign-source-contract-checked" { }
      ''
        mkdir -p "$out/probe/.git" "$out/bin"
        touch "$out/probe/.git/config"
        set +e
        ${campaignSourceContract}/bin/data-tournaments-campaign-source-contract \
          "$out/probe" 0000000000000000000000000000000000000000 2>error.log
        status=$?
        set -e
        test "$status" -eq 65
        grep -Fq "immutable source must not contain .git/config" error.log
        rm -rf "$out/probe"
        ln -s ${campaignSourceContract}/bin/data-tournaments-campaign-source-contract \
          "$out/bin/data-tournaments-campaign-source-contract"
      '';
  validationRuntimeInputs = [ validationRuntime ];
  validationExecutionEnvironment = {
    LANG = "C.UTF-8";
    LC_ALL = "C.UTF-8";
    NPM_CONFIG_REGISTRY = "https://registry.npmjs.org/";
    npm_config_registry = "https://registry.npmjs.org/";
    NPM_CONFIG_AUDIT = "false";
    NPM_CONFIG_FUND = "false";
    NPM_CONFIG_PROGRESS = "false";
    NPM_CONFIG_UPDATE_NOTIFIER = "false";
    NPM_CONFIG_OFFLINE = "true";
    npm_config_offline = "true";
    NPM_CONFIG_SAVE = "false";
    npm_config_save = "false";
    NPM_CONFIG_CACHE = "{validation-private}/tmp/npm-cache";
    npm_config_cache = "{validation-private}/tmp/npm-cache";
    NPM_CONFIG_LOGS_DIR = "{validation-private}/npm-logs";
    npm_config_logs_dir = "{validation-private}/npm-logs";
    CI = "1";
    FORCE_COLOR = "0";
    NO_COLOR = "1";
  };
  validationEnvironment = {
    schema_version = 6;
    runtime_inputs = map toString validationRuntimeInputs;
    shell_program = "${validationRuntime}/bin/bash";
    runtime_source = toString runtimeSource;
    prepare_program = automation.prepareProgram;
    source_repo = toString automation.sourceRepo;
    source_revision = automation.sourceRevision;
    execution_environment = validationExecutionEnvironment;
    validator_program = "${automation.validatorPackage}/bin/campaign-validator";
    check_timeout_s = automation.checkTimeoutSeconds;
    isolation = {
      backend = "fresh-microvm-per-gate-v4";
      cpu_model = automation.validatorCpuModel;
      gate_views = automation.validationGateViews;
      concurrency = 1;
      immutable_runtime_paths = [
        "node_modules"
        ".npm-cache"
      ];
      input_policy = "dual-view-tested-head-overlay-ro-v4";
      memory_mib = automation.validatorMemoryMiB;
      untracked_output_paths = automation.validationUntrackedOutputPaths;
      regenerable_tracked_paths = automation.validationRegenerableTrackedPaths;
      network = "disabled";
      read_only_mounts = [
        "nix-store"
        "trusted-harness"
        "worktree"
      ];
      trusted_harness_paths = automation.validationTrustedHarnessPaths;
      vcpu = automation.validatorVcpu;
      writable_mounts = [ "guest-overlay" ];
    };
  };
  browseRoots = [
    stateDir
    repoEtc
  ]
  ++ cfg.browseRoots;
  needsHomeTmpfs = lib.any (p: p == "/home" || lib.hasPrefix "/home/" p) cfg.browseRoots;
  persistentUiSecret = "${secretStateDir}/ui-environment";
  legacySecretEnv = "${stateDir}/secret-env";
  legacySecretQuarantine = "${secretStateDir}/legacy-ui-environment";
  migrationLock = "${stateDir}/.migration.lock";
  migrationWriterUnits = [
    "data-tournaments.service"
  ]
  ++ lib.optional automation.enable "data-tournaments-campaign-worker.service"
  ++ lib.optional (
    automation.enable && automation.forgePublisher.enable
  ) "data-tournaments-forge-publisher.service";
  sharedStateEntryContract = pkgs.writeShellScript "data-tournaments-shared-state-entry-contract" ''
    set -euo pipefail
    if [ "$#" -ne 1 ] || [ ! -d "$1" ] || [ -L "$1" ]; then
      echo "data-tournaments state migration refused malformed shared-state root" >&2
      exit 65
    fi
    unexpected="$(${pkgs.findutils}/bin/find "$1" -xdev -mindepth 1 \
      \( -type l -o \( ! -type d -a ! -type f \) \) -print -quit)"
    if [ -n "$unexpected" ]; then
      echo "data-tournaments state migration refused unexpected shared-state entry: $unexpected" >&2
      exit 65
    fi
  '';
  sharedStateEntryContractChecked =
    pkgs.runCommandLocal "data-tournaments-shared-state-entry-contract-checked"
      {
        nativeBuildInputs = [
          pkgs.coreutils
          pkgs.findutils
        ];
      }
      ''
        mkdir -p good/sub bad-link bad-fifo
        touch good/sub/db good/wal
        ${sharedStateEntryContract} good
        ln -s /etc/passwd bad-link/inner
        if ${sharedStateEntryContract} bad-link 2>link-error; then
          echo "shared-state contract accepted an inner symlink" >&2
          exit 1
        fi
        grep -Fq "unexpected shared-state entry" link-error
        mkfifo bad-fifo/inner
        if ${sharedStateEntryContract} bad-fifo 2>fifo-error; then
          echo "shared-state contract accepted an inner FIFO" >&2
          exit 1
        fi
        grep -Fq "unexpected shared-state entry" fifo-error
        touch "$out"
      '';
  legacySecretRecovery = pkgs.writeShellScript "data-tournaments-legacy-secret-recovery" ''
    set -euo pipefail
    if [ "$#" -ne 5 ]; then
      echo "usage: $0 LEGACY QUARANTINE PERSISTENT OWNER GROUP" >&2
      exit 64
    fi
    legacy="$1"
    quarantine="$2"
    persistent="$3"
    owner="$4"
    group="$5"
    persistent_new="$persistent.new"

    refuse() {
      echo "data-tournaments state migration refused $1" >&2
      exit 65
    }
    validate_secret() {
      secret_path="$1"
      secret_label="$2"
      if [ -L "$secret_path" ] || [ ! -f "$secret_path" ] || [ ! -s "$secret_path" ]; then
        refuse "malformed $secret_label"
      fi
      if [ "$(${pkgs.coreutils}/bin/wc -c < "$secret_path")" -ne 145 ] \
        || [ "$(${pkgs.coreutils}/bin/wc -l < "$secret_path")" -ne 1 ] \
        || ! ${pkgs.gnugrep}/bin/grep -Eq '^SECRET_KEY_BASE=[0-9a-f]{128}$' "$secret_path"; then
        refuse "invalid $secret_label content"
      fi
    }

    legacy_present=0
    quarantine_present=0
    if [ -e "$legacy" ] || [ -L "$legacy" ]; then
      legacy_present=1
    fi
    if [ -e "$quarantine" ] || [ -L "$quarantine" ]; then
      quarantine_present=1
    fi
    if [ "$legacy_present" -eq 1 ] && [ "$quarantine_present" -eq 1 ]; then
      refuse "ambiguous legacy and quarantined UI secrets"
    fi

    if [ "$legacy_present" -eq 1 ]; then
      validate_secret "$legacy" "legacy secret"
      legacy_dir="$(${pkgs.coreutils}/bin/dirname "$legacy")"
      quarantine_dir="$(${pkgs.coreutils}/bin/dirname "$quarantine")"
      if [ "$(${pkgs.coreutils}/bin/stat -c %d "$legacy_dir")" \
        != "$(${pkgs.coreutils}/bin/stat -c %d "$quarantine_dir")" ]; then
        refuse "cross-filesystem legacy secret"
      fi
      ${pkgs.coreutils}/bin/mv -T -- "$legacy" "$quarantine"
      quarantine_present=1
    fi

    if [ "$quarantine_present" -eq 1 ]; then
      validate_secret "$quarantine" "legacy secret quarantine"
      if [ -e "$persistent" ] || [ -L "$persistent" ]; then
        validate_secret "$persistent" "persistent UI secret"
        if ! ${pkgs.diffutils}/bin/cmp -s -- "$quarantine" "$persistent"; then
          refuse "legacy secret quarantine that differs from the persistent UI secret"
        fi
      else
        if [ -L "$persistent_new" ] \
          || { [ -e "$persistent_new" ] && [ ! -f "$persistent_new" ]; }; then
          refuse "malformed persistent UI secret staging path"
        fi
        ${pkgs.coreutils}/bin/install -m 0600 -o "$owner" -g "$group" \
          "$quarantine" "$persistent_new"
        ${pkgs.coreutils}/bin/mv -f -- "$persistent_new" "$persistent"
      fi
      ${pkgs.coreutils}/bin/rm -f -- "$quarantine"
    fi
  '';
  legacySecretRecoveryChecked =
    pkgs.runCommandLocal "data-tournaments-legacy-secret-recovery-checked"
      {
        nativeBuildInputs = [
          pkgs.coreutils
          pkgs.diffutils
          pkgs.gnugrep
        ];
      }
      ''
        set -euo pipefail
        owner="$(${pkgs.coreutils}/bin/id -u)"
        group="$(${pkgs.coreutils}/bin/id -g)"
        write_secret() {
          printf 'SECRET_KEY_BASE=%0128d\n' "$2" > "$1"
        }

        mkdir -p after-quarantine
        write_secret after-quarantine/quarantine 0
        ${legacySecretRecovery} after-quarantine/legacy after-quarantine/quarantine \
          after-quarantine/persistent "$owner" "$group"
        test ! -e after-quarantine/quarantine
        test ! -e after-quarantine/legacy
        grep -Eq '^SECRET_KEY_BASE=[0-9a-f]{128}$' after-quarantine/persistent

        mkdir -p after-install
        write_secret after-install/quarantine 1
        cp after-install/quarantine after-install/persistent
        ${legacySecretRecovery} after-install/legacy after-install/quarantine \
          after-install/persistent "$owner" "$group"
        test ! -e after-install/quarantine
        grep -Eq '^SECRET_KEY_BASE=[0-9a-f]{128}$' after-install/persistent

        mkdir -p malformed
        printf 'SECRET_KEY_BASE=bad\n' > malformed/quarantine
        if ${legacySecretRecovery} malformed/legacy malformed/quarantine \
          malformed/persistent "$owner" "$group" 2>malformed-error; then
          echo "legacy secret recovery accepted malformed quarantine" >&2
          exit 1
        fi
        grep -Fq "invalid legacy secret quarantine content" malformed-error
        test -e malformed/quarantine

        mkdir -p differs
        write_secret differs/quarantine 2
        write_secret differs/persistent 3
        if ${legacySecretRecovery} differs/legacy differs/quarantine \
          differs/persistent "$owner" "$group" 2>differs-error; then
          echo "legacy secret recovery accepted conflicting persistent secret" >&2
          exit 1
        fi
        grep -Fq "differs from the persistent UI secret" differs-error
        test -e differs/quarantine
        test -e differs/persistent

        mkdir -p ambiguous
        write_secret ambiguous/legacy 4
        write_secret ambiguous/quarantine 4
        if ${legacySecretRecovery} ambiguous/legacy ambiguous/quarantine \
          ambiguous/persistent "$owner" "$group" 2>ambiguous-error; then
          echo "legacy secret recovery accepted ambiguous inputs" >&2
          exit 1
        fi
        grep -Fq "ambiguous legacy and quarantined UI secrets" ambiguous-error
        test -e ambiguous/legacy
        test -e ambiguous/quarantine
        touch "$out"
      '';
  stateMigration = pkgs.writeShellScript "data-tournaments-state-migration" ''
    set -euo pipefail
    umask 077
    for path in ${stateDir} ${uiStateDir} ${workerStateDir} ${observerStateDir} ${secretStateDir}; do
      if [ -L "$path" ]; then
        echo "data-tournaments state migration refused symlink: $path" >&2
        exit 65
      fi
    done
    for unit in ${lib.concatMapStringsSep " " lib.escapeShellArg migrationWriterUnits}; do
      pid="$(${pkgs.systemd}/bin/systemctl show --property MainPID --value "$unit" 2>/dev/null || true)"
      case "$pid" in
        ""|0) ;;
        *[!0-9]*)
          echo "data-tournaments state migration refused malformed writer PID for $unit" >&2
          exit 65
          ;;
        *)
          echo "data-tournaments state migration refused active legacy writer $unit (PID $pid)" >&2
          exit 65
          ;;
      esac
    done

    if [ -L ${persistentUiSecret} ] || { [ -e ${persistentUiSecret} ] && [ ! -f ${persistentUiSecret} ]; }; then
      echo "data-tournaments state migration refused malformed persistent UI secret" >&2
      exit 65
    fi
    ${pkgs.coreutils}/bin/install -d -m 2770 -o ${uiUser} -g ${dbGroup} ${stateDir}
    ${pkgs.coreutils}/bin/install -d -m 0700 -o ${uiUser} -g ${uiUser} ${uiStateDir}
    ${pkgs.coreutils}/bin/install -d -m 0700 -o ${uiUser} -g ${uiUser} ${uiStateDir}/tmp
    ${pkgs.coreutils}/bin/install -d -m 0750 -o ${workerUser} -g ${workerUser} ${workerStateDir}
    ${pkgs.coreutils}/bin/install -d -m 0700 -o ${observerUser} -g ${observerUser} ${observerStateDir}
    ${pkgs.coreutils}/bin/install -d -m 0700 -o root -g root ${secretStateDir}
    ${sharedStateEntryContract} ${stateDir}
    if [ -L ${migrationLock} ] || { [ -e ${migrationLock} ] && [ ! -f ${migrationLock} ]; }; then
      echo "data-tournaments state migration refused malformed migration lock" >&2
      exit 65
    fi
    if [ ! -e ${migrationLock} ]; then
      ${pkgs.coreutils}/bin/install -m 0660 -o ${uiUser} -g ${dbGroup} \
        /dev/null ${migrationLock}
    fi
    ${pkgs.coreutils}/bin/chown --no-dereference ${uiUser}:${dbGroup} ${migrationLock}
    ${pkgs.coreutils}/bin/chmod 0660 ${migrationLock}
    exec 9<>${migrationLock}
    if ! ${pkgs.util-linux}/bin/flock --exclusive --wait 120 9; then
      echo "data-tournaments state migration refused concurrent state writer" >&2
      exit 65
    fi
    ${sharedStateEntryContract} ${stateDir}

    ${legacySecretRecovery} ${legacySecretEnv} ${legacySecretQuarantine} \
      ${persistentUiSecret} root root
    if [ ! -s ${persistentUiSecret} ]; then
      printf 'SECRET_KEY_BASE=%s\n' "$(${pkgs.openssl}/bin/openssl rand -hex 64)" \
        > ${persistentUiSecret}.new
      ${pkgs.coreutils}/bin/chown root:root ${persistentUiSecret}.new
      ${pkgs.coreutils}/bin/chmod 0600 ${persistentUiSecret}.new
      ${pkgs.coreutils}/bin/mv -f ${persistentUiSecret}.new ${persistentUiSecret}
    fi
    if [ "$(${pkgs.coreutils}/bin/wc -l < ${persistentUiSecret})" -ne 1 ] || ! ${pkgs.gnugrep}/bin/grep -Eq '^SECRET_KEY_BASE=[0-9a-f]{128}$' ${persistentUiSecret}; then
      echo "data-tournaments state migration refused invalid persistent UI secret" >&2
      exit 65
    fi

    ${sharedStateEntryContract} ${stateDir}
    ${pkgs.findutils}/bin/find ${stateDir} -xdev -type d \
      -exec ${pkgs.coreutils}/bin/chown --no-dereference ${uiUser}:${dbGroup} '{}' + \
      -exec ${pkgs.coreutils}/bin/chmod g+rwXs,o-rwx '{}' +
    ${pkgs.findutils}/bin/find ${stateDir} -xdev -type f \
      -exec ${pkgs.coreutils}/bin/chown --no-dereference ${uiUser}:${dbGroup} '{}' + \
      -exec ${pkgs.coreutils}/bin/chmod g+rw,o-rwx '{}' +
    ${pkgs.findutils}/bin/find ${workerStateDir} -xdev -type d \
      -exec ${pkgs.coreutils}/bin/chown --no-dereference ${workerUser}:${workerUser} '{}' + \
      -exec ${pkgs.coreutils}/bin/chmod u+rwx,g-rwx,o-rwx '{}' +
    ${pkgs.findutils}/bin/find ${workerStateDir} -xdev -type f \
      -exec ${pkgs.coreutils}/bin/chown --no-dereference ${workerUser}:${workerUser} '{}' + \
      -exec ${pkgs.coreutils}/bin/chmod u+rwX,g-rwx,o-rwx '{}' +
    ${pkgs.findutils}/bin/find ${workerStateDir} -xdev -type l \
      -exec ${pkgs.coreutils}/bin/chown --no-dereference ${workerUser}:${workerUser} '{}' +
  '';
  generateUiSecretEnv = pkgs.writeShellScript "data-tournaments-ui-secret-env" ''
    set -euo pipefail
    umask 077
    test -s ${persistentUiSecret}
    ${pkgs.coreutils}/bin/install -m 0600 -o root -g root \
      ${persistentUiSecret} ${uiSecretEnvFile}.new
    ${pkgs.coreutils}/bin/mv -f ${uiSecretEnvFile}.new ${uiSecretEnvFile}
  '';
  scopedSecretFiles = [
    uiSecretEnvFile
  ]
  ++ lib.optional (cfg.environmentFile != null) cfg.environmentFile
  ++ lib.optional (automation.llmRelayEnvironmentFile != null) automation.llmRelayEnvironmentFile
  ++ lib.optional (
    automation.observationEnvironmentFile != null
  ) automation.observationEnvironmentFile;
  hostSecretFiles =
    lib.optional (cfg.environmentFile != null) cfg.environmentFile
    ++ lib.optional (automation.llmRelayEnvironmentFile != null) automation.llmRelayEnvironmentFile
    ++ lib.optional (
      automation.observationEnvironmentFile != null
    ) automation.observationEnvironmentFile;
  observerDeniedSecretFiles = [
    uiSecretEnvFile
  ]
  ++ lib.optional (cfg.environmentFile != null) cfg.environmentFile
  ++ lib.optional (automation.llmRelayEnvironmentFile != null) automation.llmRelayEnvironmentFile;
  awaitUiPid = who: ''
    ui_pid=0
    attempt=0
    while [ "$attempt" -lt 60 ]; do
      ui_pid="$(${pkgs.systemd}/bin/systemctl show --property MainPID --value data-tournaments.service)"
      case "$ui_pid" in ""|0|*[!0-9]*) attempt=$((attempt + 1)); ${pkgs.coreutils}/bin/sleep 0.5 ;; *) break ;; esac
    done
    case "$ui_pid" in
      ""|0|*[!0-9]*)
        echo "${who} could not identify the UI process" >&2
        exit 65
        ;;
    esac'';
  workerBoundaryProbe = pkgs.writeShellScript "data-tournaments-worker-boundary-probe" ''
    set -euo pipefail
    run_worker() {
      ${pkgs.util-linux}/bin/setpriv \
        --reuid=${workerUser} --regid=${workerUser} --init-groups -- "$@"
    }
    for secret in ${lib.concatMapStringsSep " " lib.escapeShellArg scopedSecretFiles}; do
      if run_worker ${pkgs.coreutils}/bin/test -r "$secret"; then
        echo "campaign worker isolation refused readable secret file: $secret" >&2
        exit 65
      fi
    done
    ${awaitUiPid "campaign worker isolation"}
    if run_worker ${pkgs.coreutils}/bin/test -r "/proc/$ui_pid/environ"; then
      echo "campaign worker isolation refused readable UI process environment" >&2
      exit 65
    fi
    run_worker ${pkgs.sqlite}/bin/sqlite3 -cmd '.timeout 5000' \
      ${stateDir}/judgements.db 'BEGIN IMMEDIATE; CREATE TABLE data_tournaments_write_probe (x); ROLLBACK;'
  '';
  observerReadOnlyProbe = pkgs.writeShellScript "data-tournaments-observer-read-only-probe" ''
    set -euo pipefail
    for secret in ${lib.concatMapStringsSep " " lib.escapeShellArg observerDeniedSecretFiles}; do
      if ${pkgs.coreutils}/bin/test -r "$secret"; then
        echo "campaign observer isolation refused readable foreign secret file: $secret" >&2
        exit 65
      fi
    done
    attempt=0
    until ${pkgs.sqlite}/bin/sqlite3 -readonly ${stateDir}/judgements.db 'SELECT 1;' >/dev/null 2>&1; do
      attempt=$((attempt + 1))
      if [ "$attempt" -ge 120 ]; then
        echo "campaign observer could not open the authority database read-only" >&2
        exit 65
      fi
      ${pkgs.coreutils}/bin/sleep 0.5
    done
    if ${pkgs.sqlite}/bin/sqlite3 ${stateDir}/judgements.db \
      'BEGIN IMMEDIATE; CREATE TABLE data_tournaments_write_probe (x); ROLLBACK;' >/dev/null 2>&1; then
      echo "campaign observer isolation refused writable authority database" >&2
      exit 65
    fi
  '';
  observationEgressSecretProbe = pkgs.writeShellScript "data-tournaments-observation-egress-secret-probe" ''
    set -euo pipefail
    for secret in ${lib.concatMapStringsSep " " lib.escapeShellArg scopedSecretFiles}; do
      if ${pkgs.coreutils}/bin/test -r "$secret"; then
        echo "campaign observation egress refused readable secret file: $secret" >&2
        exit 65
      fi
    done
    ${awaitUiPid "campaign observation egress"}
    if ${pkgs.coreutils}/bin/test -r "/proc/$ui_pid/environ"; then
      echo "campaign observation egress refused readable UI process environment" >&2
      exit 65
    fi
  '';
  workerRepoSanitizer = pkgs.writeTextFile {
    name = "data-tournaments-worker-repo-sanitizer";
    destination = "/bin/data-tournaments-worker-repo-sanitizer";
    executable = true;
    text = ''
      #!${pythonEnv}/bin/python3
      import os
      import secrets
      import stat
      import sys

      if len(sys.argv) != 3:
          raise SystemExit("usage: worker-repo-sanitizer WORKER_REPO SOURCE_REPO")
      worker_repo, source_repo = map(os.path.abspath, sys.argv[1:])
      if "\0" in source_repo or "\n" in source_repo:
          raise SystemExit("worker source path is malformed")
      if not hasattr(os, "O_NOFOLLOW"):
          raise SystemExit("worker repository sanitizer requires O_NOFOLLOW")
      directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
      try:
          root_fd = os.open(worker_repo, directory_flags)
      except FileNotFoundError:
          raise SystemExit(3)
      except OSError as exc:
          raise SystemExit("worker repository root is not a safe directory") from exc
      opened = []
      try:
          try:
              git_fd = os.open(".git", directory_flags, dir_fd=root_fd)
          except FileNotFoundError:
              raise SystemExit(3)
          except OSError as exc:
              raise SystemExit(
                  "worker repository .git is not a safe directory"
              ) from exc
          opened.append(git_fd)
          def open_directory(parent_fd, name, *, optional=False):
              try:
                  descriptor = os.open(name, directory_flags, dir_fd=parent_fd)
              except FileNotFoundError:
                  if optional:
                      return None
                  raise SystemExit(f"worker repository .git/{name} is absent")
              except OSError as exc:
                  raise SystemExit(f"unsafe Git control directory: {name}") from exc
              opened.append(descriptor)
              return descriptor

          def unlink_control(parent_fd, name, label):
              try:
                  metadata = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
              except FileNotFoundError:
                  return
              if stat.S_ISDIR(metadata.st_mode):
                  raise SystemExit(f"unsafe Git control path is a directory: {label}")
              os.unlink(name, dir_fd=parent_fd)

          unlink_control(git_fd, "config.worktree", "config.worktree")
          objects_fd = open_directory(git_fd, "objects")
          info_fd = open_directory(objects_fd, "info", optional=True)
          if info_fd is not None:
              unlink_control(info_fd, "alternates", "objects/info/alternates")
              unlink_control(
                  info_fd, "http-alternates", "objects/info/http-alternates"
              )
          body = (
              "[core]\n"
              "\trepositoryformatversion = 0\n"
              "\tfilemode = true\n"
              "\tbare = false\n"
              "\tlogallrefupdates = true\n"
              "\thooksPath = /dev/null\n"
              "\tfsmonitor = false\n"
              "[commit]\n"
              "\tgpgSign = false\n"
              "[remote \"origin\"]\n"
              f"\turl = {source_repo}\n"
              "\tfetch = +refs/heads/*:refs/remotes/source/*\n"
          ).encode("utf-8")
          temporary = f"config.sanitized-{secrets.token_hex(16)}"
          flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW
          descriptor = os.open(temporary, flags, 0o600, dir_fd=git_fd)
          try:
              view = memoryview(body)
              while view:
                  written = os.write(descriptor, view)
                  if written < 1:
                      raise OSError("short Git config write")
                  view = view[written:]
              os.fsync(descriptor)
          finally:
              os.close(descriptor)
          os.rename(temporary, "config", src_dir_fd=git_fd, dst_dir_fd=git_fd)
          os.fsync(git_fd)
          root_now = os.stat(worker_repo, follow_symlinks=False)
          git_now = os.stat(".git", dir_fd=root_fd, follow_symlinks=False)
          root_open = os.fstat(root_fd)
          git_open = os.fstat(git_fd)
          if (
              (root_now.st_dev, root_now.st_ino)
              != (root_open.st_dev, root_open.st_ino)
              or not stat.S_ISDIR(git_now.st_mode)
              or (git_now.st_dev, git_now.st_ino)
              != (git_open.st_dev, git_open.st_ino)
          ):
              raise SystemExit("worker repository changed during sanitization")
      finally:
          for descriptor in reversed(opened):
              os.close(descriptor)
          os.close(root_fd)
    '';
  };
  workerRepoSanitizerChecked =
    pkgs.runCommandLocal "data-tournaments-worker-repo-sanitizer-checked"
      { nativeBuildInputs = [ pkgs.git ]; }
      ''
        mkdir -p probe/.git/objects/info "$out/bin"
        printf '%s\n' \
          '[include]' \
          '  path = /must-not-be-read' \
          '[filter "host-exec"]' \
          '  clean = /must-not-run' \
          > probe/.git/config
        printf '%s\n' '[core]' '  hooksPath = /must-not-run' \
          > probe/.git/config.worktree
        printf '%s\n' /must-not-read > probe/.git/objects/info/alternates
        ${workerRepoSanitizer}/bin/data-tournaments-worker-repo-sanitizer \
          "$PWD/probe" /nix/store/00000000000000000000000000000000-source
        test ! -e probe/.git/config.worktree
        test ! -e probe/.git/objects/info/alternates
        ! grep -Eq 'include|filter|must-not' probe/.git/config
        grep -Fq 'hooksPath = /dev/null' probe/.git/config
        test "$(git config --file "$PWD/probe/.git/config" --get remote.origin.url)" = \
          /nix/store/00000000000000000000000000000000-source
        ln -s ${workerRepoSanitizer}/bin/data-tournaments-worker-repo-sanitizer \
          "$out/bin/data-tournaments-worker-repo-sanitizer"
        mkdir -p outside/info hostile/.git
        printf '%s\n' do-not-remove > outside/info/alternates
        ln -s "$PWD/outside" hostile/.git/objects
        set +e
        ${workerRepoSanitizer}/bin/data-tournaments-worker-repo-sanitizer \
          "$PWD/hostile" /nix/store/00000000000000000000000000000000-source
        status=$?
        set -e
        test "$status" -ne 0
        grep -Fqx do-not-remove outside/info/alternates
        mv hostile/.git hostile/real-git
        ln -s real-git hostile/.git
        set +e
        ${workerRepoSanitizer}/bin/data-tournaments-worker-repo-sanitizer \
          "$PWD/hostile" /nix/store/00000000000000000000000000000000-source
        status=$?
        set -e
        test "$status" -ne 0
      '';
  prepareWorkerRepo = pkgs.writeShellScript "data-tournaments-prepare-worker-repo" ''
    set -eu
    source_repo=${lib.escapeShellArg (toString automation.sourceRepo)}
    source_revision=${lib.escapeShellArg (toString automation.sourceRevision)}
    worker_repo=${lib.escapeShellArg workerRepo}
    ${campaignSourceContractChecked}/bin/data-tournaments-campaign-source-contract \
      "$source_repo" "$source_revision"
    mkdir -p "$(dirname "$worker_repo")"
    git_safe() {
      env -i \
        PATH=${
          lib.makeBinPath [
            pkgs.git
            pkgs.coreutils
          ]
        } \
        HOME=${workerStateDir} \
        LANG=C.UTF-8 LC_ALL=C.UTF-8 \
        GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null \
        ${pkgs.git}/bin/git \
          -c core.hooksPath=/dev/null \
          -c core.fsmonitor=false \
          -c commit.gpgSign=false \
          "$@"
    }
    set +e
    ${workerRepoSanitizerChecked}/bin/data-tournaments-worker-repo-sanitizer \
      "$worker_repo" "$source_repo"
    sanitize_status=$?
    set -e
    if [ "$sanitize_status" -eq 3 ]; then
      if [ -e "$worker_repo" ] || [ -L "$worker_repo" ]; then
        echo "campaign worker repository exists without a safe real .git directory" >&2
        exit 65
      fi
      git_safe -c safe.directory="$source_repo" \
        -c safe.directory="$source_repo/.git" \
        clone --no-hardlinks -- "$source_repo" "$worker_repo"
      ${workerRepoSanitizerChecked}/bin/data-tournaments-worker-repo-sanitizer \
        "$worker_repo" "$source_repo"
    elif [ "$sanitize_status" -ne 0 ]; then
      exit "$sanitize_status"
    fi
    test "$(git_safe -C "$worker_repo" remote)" = origin
    test "$(git_safe -C "$worker_repo" remote get-url origin)" = \
      "$source_repo"
    git_safe -C "$worker_repo" fetch --prune origin \
      '+refs/heads/*:refs/remotes/source/*' '+refs/tags/*:refs/tags/*'
    git_safe -C "$worker_repo" cat-file -e "$source_revision^{commit}"
    git_safe -C "$worker_repo" checkout --detach --force "$source_revision"
    git_safe -C "$worker_repo" reset --hard "$source_revision"
  '';
  hardening = {
    NoNewPrivileges = true;
    PrivateTmp = true;
    ProtectSystem = "strict";
    ProtectKernelTunables = true;
    ProtectKernelModules = true;
    ProtectKernelLogs = true;
    ProtectControlGroups = true;
    ProtectHostname = true;
    ProtectClock = true;
    ProtectProc = "invisible";
    RestrictNamespaces = true;
    LockPersonality = true;
    RestrictRealtime = true;
    RestrictSUIDSGID = true;
    RemoveIPC = true;
    SystemCallArchitectures = "native";
    PrivateDevices = true;
    ProtectHome = true;
    RestrictAddressFamilies = [
      "AF_INET"
      "AF_INET6"
      "AF_UNIX"
    ];
  };
in
{
  options.services.data-tournaments = {
    enable = lib.mkEnableOption "data-tournaments Phoenix LiveView UI";

    port = lib.mkOption {
      type = lib.types.port;
      default = 18240;
      description = "Loopback port Bandit listens on.";
    };

    host = lib.mkOption {
      type = lib.types.str;
      default = "workflows.example.com";
      description = "Public hostname (PHX_HOST; url scheme/port are https/443).";
    };

    llmOrigin = lib.mkOption {
      type = lib.types.strMatching "https://[A-Za-z0-9.-]+";
      default = "https://llm.example.com";
      description = ''
        HTTPS origin of the operator's OpenAI-compatible LLM gateway: the only
        endpoint LLM_HJKL_API_KEY is sent to (exported as LLM_HJKL_BASE_URL with
        /v1 appended) and the campaign relay's fixed upstream.
      '';
    };

    forgeOrigin = lib.mkOption {
      type = lib.types.strMatching "https://[A-Za-z0-9.-]+";
      default = "https://forge.example.com";
      description = "HTTPS origin of the Forgejo instance mirroring the public upstreams (FORGE_ORIGIN).";
    };

    forgeSshUser = lib.mkOption {
      type = lib.types.str;
      default = "git";
      description = "SSH user the publisher pushes to the Forge as (FORGE_SSH_USER).";
    };

    forgePrivateOwner = lib.mkOption {
      type = lib.types.str;
      default = "agents";
      description = "Forge organization holding the private working forks (FORGE_PRIVATE_OWNER).";
    };

    operator = lib.mkOption {
      type = lib.types.str;
      default = "changeme";
      description = "Explicit campaign-worker service identity; never a browser authentication source.";
    };

    unityPool = {
      enable = lib.mkEnableOption "native Unity worker discovery";
      executionEnable = lib.mkEnableOption "durable native Unity campaign compiler jobs";
      sourceRepo = lib.mkOption {
        type = lib.types.nullOr lib.types.path;
        default = null;
      };
      sourceRevision = lib.mkOption {
        type = lib.types.str;
        default = "";
      };

      user = lib.mkOption {
        type = lib.types.str;
        default = "rig";
        description = "Account that owns the rig checkout and its SSH credentials.";
      };
      rigRoot = lib.mkOption {
        type = lib.types.str;
        example = "/home/user/rig";
        description = "Checkout of the rig tooling (bin/dcl-ssh, windows/win-job.sh).";
      };
      manifest = lib.mkOption {
        type = lib.types.path;
        default = ../configs/unity-workers.json;
        description = "Administrator-owned Unity worker manifest; add hosts here.";
      };
    };

    sourceCatalog = {
      enable = lib.mkEnableOption "read-only Lore and Umbrella source catalog";
      user = lib.mkOption {
        type = lib.types.str;
        default = "rig";
      };
      loreRoot = lib.mkOption {
        type = lib.types.str;
        example = "/home/user/lore";
      };
      umbrellaRoot = lib.mkOption {
        type = lib.types.str;
        example = "/home/user/umbrella";
      };
      skillsRoot = lib.mkOption {
        type = lib.types.str;
        example = "/home/user/.claude/skills";
      };
      loreOrigin = lib.mkOption {
        type = lib.types.str;
        default = "https://lore.example.com";
        description = "Public origin of the Lore site the catalog links Sentry issues and situations to.";
      };
    };

    environmentFile = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = ''
        UI-only systemd EnvironmentFile providing OIDC_CLIENT_ID /
        OIDC_CLIENT_SECRET_FILE / OIDC_EORDANO_SUB / LANGFUSE_HOST /
        LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY / OPENROUTER_API_KEY /
        LLM_BASE_URL / LLM_HJKL_API_KEY. It is never exposed to the campaign
        worker, observation exporter, or LLM relay.
      '';
    };

    package = lib.mkOption {
      type = lib.types.package;
      default = uiPackage;
      description = "tournament_ui mix release.";
    };

    extraEnvironment = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = { };
      description = "Extra environment variables merged into the unit (e.g. PROMPT_BACKEND).";
    };

    browseRoots = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      example = [ "/home/alice/workspaces/unity-explorer" ];
      description = ''
        Host directories bind-mounted read-only into the unit's namespace and
        appended to TOURNAMENT_BROWSE_ROOTS, on top of the state directory and
        the /etc repo mirror. Each bind is "-" prefixed, so a root that
        disappears does not keep the unit from starting.
      '';
    };

    automation = {
      enable = lib.mkEnableOption "automatic campaign scheduling with fresh authoring and validation microVMs";

      agentPackage = lib.mkOption {
        type = lib.types.nullOr lib.types.package;
        default = null;
        description = "Package providing bin/hermes-microvm.";
      };

      llmModel = lib.mkOption {
        type = lib.types.str;
        default = "llm-default";
        description = "Host-owned model identifier exposed to the authoring guest.";
      };

      validatorPackage = lib.mkOption {
        type = lib.types.nullOr lib.types.package;
        default = null;
        description = ''
          Trusted-supervisor microVM package providing bin/campaign-validator.
        '';
      };

      validatorMemoryMiB = lib.mkOption {
        type = lib.types.ints.between 512 65536;
        default = 4096;
        description = "Memory allocated to the serial deterministic validation microVM.";
      };

      validatorVcpu = lib.mkOption {
        type = lib.types.ints.between 1 16;
        default = 2;
        description = "vCPUs allocated to the serial deterministic validation microVM.";
      };

      validatorCpuModel = lib.mkOption {
        type = lib.types.enum [ "max" ];
        default = "max";
        description = ''
          Fixed QEMU CPU model used by validation; part of verdict provenance.
        '';
      };

      sourceRepo = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = ''
          Credential-free Git repository in the immutable Nix store, cloned
          into worker-owned campaign state after its revision is verified.
        '';
      };

      forgePublisher = {
        identityFile = lib.mkOption {
          type = lib.types.str;
          default = "/run/keys/forge-publisher";
          description = "Existing publisher-owned Forge SSH key; never exposed to the agent worker.";
        };
        enable = lib.mkEnableOption "separate SSH publisher for tested work orders";
        user = lib.mkOption {
          type = lib.types.str;
          default = "forge-publisher";
        };
        repository = lib.mkOption {
          type = lib.types.str;
          default = "";
          description = "Writable owner/repository on the Forge (forgeOrigin), never the pull mirror.";
        };
        unityRepository = lib.mkOption {
          type = lib.types.str;
          default = "";
          description = "Writable Unity fork on the Forge; reviewed changes target its dev branch.";
        };
      };

      sourceUrls = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [ ];
        description = "Canonical repository URLs served by this worker's pinned sourceRepo.";
      };

      sourceRevision = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "Exact 40-hex commit required at automation.sourceRepo HEAD.";
      };

      allowedDestinations = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [ ];
        example = [ "registry.npmjs.org:443" ];
        description = "Exact DNS-name:port destinations admitted by the CONNECT proxy.";
      };

      llmRelayEnvironmentFile = lib.mkOption {
        type = lib.types.nullOr lib.types.path;
        default = null;
        description = ''
          LLM-relay-only root-owned EnvironmentFile. It may contain only the
          optional LLM_HJKL_API_KEY; the worker and UI never read this file.
        '';
      };

      observationEnvironmentFile = lib.mkOption {
        type = lib.types.nullOr lib.types.path;
        default = null;
        description = ''
          Observation-exporter-only root-owned EnvironmentFile containing
          LANGFUSE_HOST, LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY.
        '';
      };

      observationDestination = lib.mkOption {
        type = lib.types.str;
        default = "";
        example = "langfuse.example.com:443";
        description = "Exact Langfuse DNS-name:443 destination for the private Unix-socket broker.";
      };

      observationPollSeconds = lib.mkOption {
        type = lib.types.ints.between 1 300;
        default = 5;
        description = "Seconds between durable campaign-ledger observation polls.";
      };

      validationCommands = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [ ];
        description = "Ordered deterministic gates run after every authored improvement.";
      };

      validationUntrackedOutputPaths = lib.mkOption {
        type = lib.types.listOf (lib.types.listOf lib.types.str);
        default = [ ];
        description = ''
          Per-gate narrow relative path prefixes where that gate may create
          untracked output in its disposable guest overlay. Tracked source,
          tests, Git metadata and node_modules remain immutable.
        '';
      };

      validationRegenerableTrackedPaths = lib.mkOption {
        type = lib.types.listOf (lib.types.listOf lib.types.str);
        default = [ ];
        description = ''
          Per-gate exact tracked generated artifacts which may be rewritten only
          when their final kind, mode and digest equal the tested commit. Every
          listed path is branch-protected before validation.
        '';
      };
      validationGateViews = lib.mkOption {
        type = lib.types.listOf (
          lib.types.enum [
            "candidate-head"
            "trusted-base"
          ]
        );
        default = [ ];
        description = ''
          Per-gate source view. candidate-head evaluates the submitted tests;
          trusted-base replaces the configured harness paths with immutable
          files from the branch base while retaining candidate production code.
        '';
      };

      validationTrustedHarnessPaths = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [ ];
        description = ''
          Base-revision test/config paths mounted read-only for trusted-base
          gates. These exact paths and their digest are reported in provenance.
        '';
      };

      prepareProgram = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = ''
          Optional absolute host-side program run in each fresh worktree before
          its authoring microVM starts. This is intended for deterministic,
          secret-free dependency materialisation from the Nix store.
        '';
      };

      egressPort = lib.mkOption {
        type = lib.types.port;
        default = 18443;
        description = "Loopback port for the exact-destination campaign proxy.";
      };

      llmRelayPort = lib.mkOption {
        type = lib.types.port;
        default = 18444;
        description = "Loopback port for the secret-holding guest LLM relay.";
      };

      npmRegistryPort = lib.mkOption {
        type = lib.types.port;
        default = 18445;
        description = "Loopback port for the read-only npm registry cache.";
      };

      pollSeconds = lib.mkOption {
        type = lib.types.ints.between 1 60;
        default = 5;
        description = "Seconds between durable scheduler beats.";
      };

      vmTimeoutSeconds = lib.mkOption {
        type = lib.types.ints.positive;
        default = 7800;
        description = "Hard runtime limit for one improvement microVM.";
      };

      agentMaxTurns = lib.mkOption {
        type = lib.types.ints.between 1 500;
        default = 180;
        description = "Maximum Hermes tool-calling iterations per authored improvement.";
      };

      agentRunBudgetSeconds = lib.mkOption {
        type = lib.types.ints.positive;
        default = 7200;
        description = ''
          Hermes wall-clock budget for one authored improvement. At 80 percent
          Hermes tells the agent to stop discovery and finish its deliverable.
        '';
      };

      checkTimeoutSeconds = lib.mkOption {
        type = lib.types.ints.between 1 7200;
        default = 1800;
        description = "Hard runtime limit per deterministic validation command.";
      };
    };

    supplementaryGroups = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      example = [ "dcl" ];
      description = ''
        Extra groups joined only by the static UI principal, so an explicitly
        configured browse root may be traversed. The worker never joins them.
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    environment.etc."data-tournaments/repo".source = runtimeSource;

    users.groups.${uiUser} = { };
    users.groups.${workerUser} = { };
    users.groups.${observerUser} = { };
    users.groups.${observationEgressUser} = { };
    users.groups.${dbGroup} = { };
    users.users.${uiUser} = {
      isSystemUser = true;
      group = uiUser;
      extraGroups = lib.unique ([ dbGroup ] ++ cfg.supplementaryGroups);
    };
    users.users.${workerUser} = {
      isSystemUser = true;
      group = workerUser;
      extraGroups = [
        dbGroup
        "kvm"
      ];
    };
    users.users.${observerUser} = {
      isSystemUser = true;
      group = observerUser;
      extraGroups = [ dbGroup ];
    };
    users.users.${observationEgressUser} = {
      isSystemUser = true;
      group = observationEgressUser;
    };

    systemd.services.data-tournaments-state-migration = {
      description = "Migrate data-tournaments state into isolated service ownership";
      before = [
        "data-tournaments.service"
      ]
      ++ lib.optionals automation.enable [
        "data-tournaments-campaign-worker.service"
        "data-tournaments-campaign-observer.service"
      ];
      requiredBy = [
        "data-tournaments.service"
      ]
      ++ lib.optionals automation.enable [
        "data-tournaments-campaign-worker.service"
        "data-tournaments-campaign-observer.service"
      ];
      restartTriggers = [
        stateMigration
        legacySecretRecoveryChecked
      ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStart = stateMigration;
      };
    };

    # Host preparation may use this cache. It is never forwarded to agent guests.
    systemd.tmpfiles.rules = [
      "d ${stateDir} 2770 ${uiUser} ${dbGroup} - -"
      "d ${uiStateDir} 0700 ${uiUser} ${uiUser} - -"
      "d ${workerStateDir} 0750 ${workerUser} ${workerUser} - -"
      "d ${observerStateDir} 0700 ${observerUser} ${observerUser} - -"
      "d ${secretStateDir} 0700 root root - -"
    ]
    ++ lib.optionals automation.enable [
      "d ${npmCacheDir} 0750 nginx nginx - -"
    ];
    services.nginx = lib.mkIf automation.enable {
      enable = lib.mkDefault true;
      appendHttpConfig = lib.mkAfter ''
        proxy_cache_path ${npmCacheDir}
          levels=1:2
          keys_zone=data_tournaments_npm:20m
          max_size=5g
          inactive=30d
          use_temp_path=off;
      '';
      virtualHosts."data-tournaments-forge-issues" = {
        serverName = "data-tournaments-forge-issues";
        listen = [
          {
            addr = "127.0.0.1";
            port = 18446;
          }
        ];
        locations."/" = {
          proxyPass = "http://127.0.0.1:18448";
          recommendedProxySettings = false;
          extraConfig = ''
            limit_except GET { deny all; }
            proxy_set_header Authorization "";
            proxy_set_header Cookie "";
            proxy_connect_timeout 5s;
            proxy_read_timeout 60s;
          '';
        };
      };
      virtualHosts."data-tournaments-npm-cache" = {
        serverName = "data-tournaments-npm-cache";
        listen = [
          {
            addr = "127.0.0.1";
            port = automation.npmRegistryPort;
          }
        ];
        locations."/" = {
          proxyPass = "https://registry.npmjs.org";
          extraConfig = ''
            limit_except GET HEAD { deny all; }
            proxy_http_version 1.1;
            proxy_set_header Host registry.npmjs.org;
            proxy_set_header Authorization "";
            proxy_set_header Connection "";
            proxy_ssl_server_name on;
            proxy_ssl_name registry.npmjs.org;

            proxy_cache data_tournaments_npm;
            proxy_cache_key "$request_method|$uri|$args|$http_accept";
            proxy_cache_valid 200 10m;
            proxy_cache_valid 404 1m;
            proxy_cache_lock on;
            proxy_cache_revalidate on;
            proxy_cache_background_update on;
            proxy_cache_use_stale error timeout updating http_500 http_502 http_503 http_504;
            proxy_ignore_headers Set-Cookie;
            proxy_hide_header Set-Cookie;
            add_header X-Cache-Status $upstream_cache_status always;

            proxy_connect_timeout 10s;
            proxy_read_timeout 120s;
            proxy_send_timeout 120s;
          '';
        };
      };
    };
    systemd.services.nginx.serviceConfig.ReadWritePaths = lib.mkIf automation.enable [ npmCacheDir ];

    assertions = lib.optionals automation.enable [
      {
        assertion =
          !cfg.unityPool.executionEnable
          || (
            cfg.unityPool.enable
            && cfg.unityPool.sourceRepo != null
            && builtins.match "[0-9a-f]{40}" cfg.unityPool.sourceRevision != null
          );
        message = "Unity execution requires discovery and an exact immutable source pin";
      }
      {
        assertion = automation.agentPackage != null;
        message = "services.data-tournaments.automation.agentPackage is required";
      }
      {
        assertion = automation.validatorPackage != null;
        message = "services.data-tournaments.automation.validatorPackage is required";
      }
      {
        assertion = automation.sourceRepo != null && automation.sourceRepo != "";
        message = "services.data-tournaments.automation.sourceRepo is required";
      }
      {
        assertion =
          automation.sourceRepo != null && lib.hasPrefix "${builtins.storeDir}/" automation.sourceRepo;
        message = "campaign automation sourceRepo must be an immutable Nix store path";
      }
      {
        assertion =
          automation.sourceRevision != null
          && builtins.match "^[0-9a-f]{40}$" automation.sourceRevision != null;
        message = "campaign automation sourceRevision must be exactly 40 lowercase hexadecimal characters";
      }
      {
        assertion = automation.observationEnvironmentFile != null;
        message = "campaign automation requires an observation-only Langfuse environmentFile";
      }
      {
        assertion = automation.observationDestination != "";
        message = "campaign automation requires an exact observation destination";
      }
      {
        assertion = !lib.elem canonicalObservationDestination canonicalWorkerDestinations;
        message = "campaign worker egress must not include the observation destination";
      }
      {
        assertion = observationDestinationValid;
        message = "campaign observation destination must be an exact well-formed DNS-name:443";
      }
      {
        assertion = builtins.length hostSecretFiles == builtins.length (lib.unique hostSecretFiles);
        message = "UI, LLM relay and observation exporter must use distinct EnvironmentFiles";
      }
      {
        assertion = lib.all (name: !(builtins.hasAttr name cfg.extraEnvironment)) [
          "LANGFUSE_PUBLIC_KEY"
          "LANGFUSE_SECRET_KEY"
          "LLM_HJKL_API_KEY"
          "OPENROUTER_API_KEY"
        ];
        message = "credential variables belong in scoped EnvironmentFiles, not extraEnvironment";
      }
      {
        assertion = cfg.environmentFile != null;
        message = "campaign automation requires a UI-only credential environmentFile";
      }
      {
        assertion = automation.allowedDestinations != [ ];
        message = "campaign automation refuses an empty egress allowlist";
      }
      {
        assertion = lib.elem "${campaignLlmHost}:443" automation.allowedDestinations;
        message = "campaign automation's credential relay requires ${campaignLlmHost}:443";
      }
      {
        assertion =
          automation.validationCommands != [ ] && builtins.length automation.validationCommands <= 16;
        message = "campaign automation requires between 1 and 16 ordered validation commands";
      }
      {
        assertion =
          builtins.length automation.validationUntrackedOutputPaths
          == builtins.length automation.validationCommands;
        message = "campaign automation requires one untracked-output policy per validation command";
      }
      {
        assertion =
          builtins.length automation.validationRegenerableTrackedPaths
          == builtins.length automation.validationCommands;
        message = "campaign automation requires one regenerable-tracked policy per validation command";
      }
      {
        assertion =
          builtins.length automation.validationGateViews == builtins.length automation.validationCommands;
        message = "campaign automation requires one source view per validation command";
      }
      {
        assertion =
          lib.elem "candidate-head" automation.validationGateViews
          && lib.elem "trusted-base" automation.validationGateViews;
        message = "campaign automation requires both candidate-head and trusted-base gates";
      }
      {
        assertion = automation.validationTrustedHarnessPaths != [ ];
        message = "campaign automation requires explicit trusted base harness paths";
      }

      {
        assertion =
          automation.egressPort != automation.llmRelayPort
          && automation.egressPort != automation.npmRegistryPort
          && automation.llmRelayPort != automation.npmRegistryPort;
        message = "campaign egress proxy, LLM relay, and npm registry ports must differ";
      }
      {
        assertion =
          automation.prepareProgram != null
          && lib.hasPrefix "${builtins.storeDir}/" automation.prepareProgram;
        message = "campaign automation prepareProgram must be an immutable Nix store path";
      }
      {
        assertion =
          automation.llmModel != ""
          && builtins.stringLength automation.llmModel <= 512
          && builtins.match "^[^[:space:]]([^[:space:]]|.*[^[:space:]])?$" automation.llmModel != null;
        message = "campaign automation llmModel must be a bounded model id without surrounding whitespace";
      }
      {
        assertion = automation.agentRunBudgetSeconds < automation.vmTimeoutSeconds;
        message = "campaign agentRunBudgetSeconds must be lower than vmTimeoutSeconds";
      }
    ];

    systemd.services.data-tournaments = {
      description = "data-tournaments Phoenix LiveView UI";
      after = [
        "data-tournaments-state-migration.service"
        "data-tournaments-ui-secret-env.service"
        "network-online.target"
      ];
      requires = [
        "data-tournaments-state-migration.service"
        "data-tournaments-ui-secret-env.service"
      ];
      wants = [ "network-online.target" ];
      wantedBy = [ "multi-user.target" ];
      restartTriggers = [
        runtimeSource
        releaseClient
        stateMigration
        sharedStateEntryContractChecked
        legacySecretRecoveryChecked
      ];
      stopIfChanged = true;

      path = [
        pythonEnv
        pkgs.bash
        pkgs.coreutils
        pkgs.sqlite
      ];

      environment = {
        PHX_SERVER = "1";
        PORT = toString cfg.port;
        PHX_HOST = cfg.host;
        LLM_HJKL_BASE_URL = campaignLlmProvider;
        FORGE_ORIGIN = cfg.forgeOrigin;
        FORGE_PRIVATE_OWNER = cfg.forgePrivateOwner;
        RELEASE_DISTRIBUTION = "none";
        RELEASE_COOKIE = "no-distribution";
        RELEASE_TMP = "${uiStateDir}/tmp";
        HOME = uiStateDir;
        LANG = "C.UTF-8";
        LC_ALL = "C.UTF-8";

        DATA_TOURNAMENTS_HOME = stateDir;
        DATA_TOURNAMENTS_REPO = repoEtc;
        DATA_TOURNAMENTS_BIN = "${repoEtc}/bin";
        DATA_TOURNAMENTS_CONFIGS = "${repoEtc}/configs";
        OPTIMIZE_SCRIPT = "${repoEtc}/bin/optimize.py";
        DOMAIN_BUILDER_SCRIPT = "${repoEtc}/bin/domain_builder_cli.py";
        GENERATE_CARDS_SCRIPT = "${repoEtc}/bin/generate_cards.py";
        DT_RELEASE_CLIENT_CMD = "${releaseClient}/bin/data-tournaments-release-client";
        TOURNAMENT_BROWSE_ROOTS = lib.concatStringsSep ":" browseRoots;
      }
      // cfg.extraEnvironment;

      serviceConfig = hardening // {
        ExecStartPre = [
          "${pythonEnv}/bin/python3 -m bin.campaign_loop init"
        ]
        ++ lib.optional automation.enable "${pythonEnv}/bin/python3 -m bin.campaign_automation init";
        ExecStart = "${pkgs.util-linux}/bin/flock --shared ${migrationLock} ${cfg.package}/bin/tournament_ui start";
        WorkingDirectory = repoEtc;
        Restart = "on-failure";
        RestartSec = "5s";
        User = uiUser;
        Group = uiUser;
        StateDirectory = "data-tournaments-ui";
        StateDirectoryMode = "0700";
        EnvironmentFile = lib.optional (cfg.environmentFile != null) cfg.environmentFile ++ [
          uiSecretEnvFile
        ];
        ReadWritePaths = [
          stateDir
          uiStateDir
        ];

        ProtectHome = if needsHomeTmpfs then "tmpfs" else true;
        BindReadOnlyPaths = map (p: "-${p}") cfg.browseRoots;
        SupplementaryGroups = lib.unique ([ dbGroup ] ++ cfg.supplementaryGroups);
        SystemCallFilter = [ "@system-service" ];
        UMask = "0007";
      };
    };

    systemd.services.data-tournaments-ui-secret-env = {
      description = "Materialize the UI-only runtime secret";
      after = [ "data-tournaments-state-migration.service" ];
      requires = [ "data-tournaments-state-migration.service" ];
      before = [ "data-tournaments.service" ];
      requiredBy = [ "data-tournaments.service" ];
      restartTriggers = [ generateUiSecretEnv ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        RuntimeDirectory = "data-tournaments-ui-secret";
        RuntimeDirectoryMode = "0700";
        UMask = "0077";
        ExecStart = generateUiSecretEnv;
      };
    };

    systemd.services.data-tournaments-forge-read-relay = lib.mkIf automation.enable {
      description = "Read-only Forge access: public decentraland upstreams and the private fork organization";
      wantedBy = [ "multi-user.target" ];
      after = [ "network-online.target" ];
      wants = [ "network-online.target" ];
      environment = {
        PYTHONPATH = runtimeSource;
        FORGE_ORIGIN = cfg.forgeOrigin;
        FORGE_PRIVATE_OWNER = cfg.forgePrivateOwner;
      };
      serviceConfig = {
        ExecStart = "${pythonEnv}/bin/python3 -m bin.forge_read_relay --token-file %d/forge-token";
        WorkingDirectory = runtimeSource;
        LoadCredential = "forge-token:/var/lib/data-tournaments-forge-issues/scoped-token";
        DynamicUser = true;
        NoNewPrivileges = true;
        PrivateTmp = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        PrivateDevices = true;
        RestrictAddressFamilies = [
          "AF_INET"
          "AF_INET6"
          "AF_UNIX"
        ];
        Restart = "on-failure";
        RestartSec = "2s";
      };
    };

    systemd.services.data-tournaments-campaign-egress = lib.mkIf automation.enable {
      description = "data-tournaments exact-destination campaign egress proxy";
      after = [ "network-online.target" ];
      wants = [ "network-online.target" ];
      wantedBy = [ "multi-user.target" ];
      restartTriggers = [ runtimeSource ];
      environment = {
        CAMPAIGN_EGRESS_ALLOW = lib.concatStringsSep "," automation.allowedDestinations;
        CAMPAIGN_EGRESS_PORT = toString automation.egressPort;
        PYTHONDONTWRITEBYTECODE = "1";
      };
      serviceConfig = hardening // {
        ExecStart = "${pythonEnv}/bin/python3 ${repoEtc}/bin/campaign_egress_proxy.py";
        WorkingDirectory = repoEtc;
        Restart = "on-failure";
        RestartSec = "2s";
        DynamicUser = true;
        SystemCallFilter = [ "@system-service" ];
        UMask = "0077";
      };
    };

    systemd.services.data-tournaments-forge-publisher =
      lib.mkIf (automation.enable && automation.forgePublisher.enable)
        {
          description = "Publish tested workflow commits to Forge pull requests";
          after = [ "data-tournaments.service" ];
          path = [
            pkgs.git
            pkgs.openssh
          ];
          environment = {
            HOME = "/home/${automation.forgePublisher.user}";
            DATA_TOURNAMENTS_HOME = stateDir;
            CAMPAIGN_WORKER_REPO = workerRepo;
            CAMPAIGN_FORGE_ROUTES = forgeRoutes;
            CAMPAIGN_FORGE_REPOSITORY = automation.forgePublisher.repository;
            CAMPAIGN_FORGE_SOURCE = automation.sourceRepo;
            FORGE_ORIGIN = cfg.forgeOrigin;
            FORGE_SSH_USER = cfg.forgeSshUser;
            DT_PUBLIC_URL = "https://${cfg.host}";
            GIT_TERMINAL_PROMPT = "0";
            GIT_SSH_COMMAND = "${pkgs.openssh}/bin/ssh -F /dev/null -i ${lib.escapeShellArg automation.forgePublisher.identityFile} -o IdentityAgent=none -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes -o HostName=127.0.0.1 -p 2222";
            PYTHONDONTWRITEBYTECODE = "1";
          };
          serviceConfig = {
            Type = "oneshot";
            User = automation.forgePublisher.user;
            Group = dbGroup;
            WorkingDirectory = runtimeSource;
            ExecStart = "${pkgs.util-linux}/bin/flock --shared ${migrationLock} ${pkgs.util-linux}/bin/flock --exclusive ${stateDir}/.forge-publish.lock ${pythonEnv}/bin/python3 -m bin.forge_publisher";
            ProtectSystem = "strict";
            ProtectHome = "read-only";
            ReadWritePaths = [ stateDir ];
            NoNewPrivileges = true;
            PrivateTmp = true;
            UMask = "0007";
            TimeoutStartSec = "5min";
          };
        };
    systemd.timers.data-tournaments-forge-publisher =
      lib.mkIf (automation.enable && automation.forgePublisher.enable)
        {
          wantedBy = [ "timers.target" ];
          timerConfig = {
            OnBootSec = "30s";
            OnUnitInactiveSec = "5s";
          };
        };

    systemd.services.data-tournaments-rig-gateway = lib.mkIf cfg.unityPool.executionEnable {
      description = "Work-order-scoped Rig client API";
      after = [ "data-tournaments.service" ];
      wantedBy = [ "multi-user.target" ];
      environment = {
        DATA_TOURNAMENTS_HOME = stateDir;
        PYTHONPATH = runtimeSource;
        PYTHONDONTWRITEBYTECODE = "1";
        DCL_RIG_REPO = cfg.unityPool.rigRoot;
        DCL_SSH_MUX = "0";
        HOME = "/home/${cfg.unityPool.user}";
        UNITY_EXECUTOR_STATE = "/var/lib/data-tournaments-unity-pool";
        RIG_CLIENT_HOSTS = rigClientHosts;
      };
      path = [
        pythonEnv
        pkgs.bash
        pkgs.openssh
        pkgs.coreutils
        pkgs.gnugrep
        pkgs.gnused
        pkgs.gawk
      ];
      serviceConfig = {
        ExecStart = "${pythonEnv}/bin/python3 -m bin.rig_client_gateway --config ${cfg.unityPool.manifest} --rig ${cfg.unityPool.rigRoot}";
        User = cfg.unityPool.user;
        Group = dbGroup;
        WorkingDirectory = runtimeSource;
        Restart = "on-failure";
        RestartSec = "5s";
        NoNewPrivileges = true;
        PrivateTmp = true;
        ProtectSystem = "strict";
        ProtectHome = "read-only";
        ReadWritePaths = [
          stateDir
          "/var/lib/data-tournaments-unity-pool"
        ];
        UMask = "0007";
      };
    };
    systemd.services.data-tournaments-rig-executor = lib.mkIf cfg.unityPool.executionEnable {
      description = "Supervise bounded Decentraland client sessions through Rig";
      after = [ "data-tournaments-rig-gateway.service" ];
      wantedBy = [ "multi-user.target" ];
      unitConfig.ConditionPathExists = "/var/lib/data-tournaments-unity-pool/client-artifacts.json";
      environment = config.systemd.services.data-tournaments-rig-gateway.environment;
      path = [
        pythonEnv
        pkgs.bash
        pkgs.openssh
        pkgs.coreutils
        pkgs.gnugrep
        pkgs.gnused
        pkgs.gawk
      ];
      serviceConfig = config.systemd.services.data-tournaments-rig-gateway.serviceConfig // {
        ExecStart = "${pythonEnv}/bin/python3 -m bin.rig_client_executor --config ${cfg.unityPool.manifest} --artifacts /var/lib/data-tournaments-unity-pool/client-artifacts.json --rig ${cfg.unityPool.rigRoot}";
      };
    };

    systemd.services.data-tournaments-unity-executor = lib.mkIf cfg.unityPool.executionEnable {
      description = "Run durable Unity campaign checks on native pool hosts";
      after = [
        "data-tournaments.service"
        "network-online.target"
      ];
      wants = [ "network-online.target" ];
      wantedBy = [ "multi-user.target" ];
      path = [
        pythonEnv
        pkgs.bash
        pkgs.openssh
        pkgs.git
        pkgs.coreutils
        pkgs.gnugrep
        pkgs.gnused
        pkgs.gawk
        pkgs.findutils
      ];
      environment = {
        DATA_TOURNAMENTS_HOME = stateDir;
        PYTHONPATH = runtimeSource;
        PYTHONDONTWRITEBYTECODE = "1";
        DCL_SSH_MUX = "0";
        UNITY_EXECUTOR_STATE = "/var/lib/data-tournaments-unity-pool";
        FORGE_ORIGIN = cfg.forgeOrigin;
        RIG_CLIENT_HOSTS = rigClientHosts;
      };
      serviceConfig = {
        ExecStart = "${pythonEnv}/bin/python3 -m bin.unity_executor --config ${cfg.unityPool.manifest} --route ${unityRoute} --rig ${cfg.unityPool.rigRoot}";
        User = cfg.unityPool.user;
        Group = dbGroup;
        StateDirectory = "data-tournaments-unity-pool";
        StateDirectoryMode = "0750";
        ReadWritePaths = [
          stateDir
          "/var/lib/data-tournaments-unity-pool"
        ];
        ProtectHome = "read-only";
        ProtectSystem = "strict";
        NoNewPrivileges = true;
        PrivateTmp = true;
        Restart = "on-failure";
        RestartSec = "5s";
        TimeoutStopSec = "70s";
        UMask = "0007";
      };
    };

    systemd.services.data-tournaments-unity-pool = lib.mkIf cfg.unityPool.enable {
      description = "Discover native Unity worker readiness";
      path = [
        pythonEnv
        pkgs.bash
        pkgs.openssh
        pkgs.coreutils
        pkgs.gnugrep
        pkgs.gnused
        pkgs.gawk
        pkgs.findutils
        pkgs.git
      ];
      environment = {
        DCL_SSH_MUX = "0";
        UNITY_TRANSPORT_LOCK = "/var/lib/data-tournaments-unity-pool/transport.lock";
      };
      serviceConfig = {
        Type = "oneshot";
        User = cfg.unityPool.user;
        Group = dbGroup;
        StateDirectory = "data-tournaments-unity-pool";
        StateDirectoryMode = "0750";
        UMask = "0027";
        ExecStart = "${pythonEnv}/bin/python3 ${runtimeSource}/bin/unity_pool.py --config ${cfg.unityPool.manifest} --rig ${cfg.unityPool.rigRoot} --output /var/lib/data-tournaments-unity-pool/status.json";
        ProtectSystem = "strict";
        ProtectHome = "read-only";
        NoNewPrivileges = true;
        PrivateTmp = true;
        TimeoutStartSec = "2min";
      };
    };
    systemd.timers.data-tournaments-unity-pool = lib.mkIf cfg.unityPool.enable {
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnBootSec = "30s";
        OnUnitActiveSec = "2min";
      };
    };

    systemd.services.data-tournaments-sources = lib.mkIf cfg.sourceCatalog.enable {
      description = "Read-only Lore/Umbrella workflow source catalog";
      environment = {
        FORGE_ORIGIN = cfg.forgeOrigin;
        LORE_ORIGIN = cfg.sourceCatalog.loreOrigin;
      };
      serviceConfig = {
        Type = "oneshot";
        User = cfg.sourceCatalog.user;
        Group = dbGroup;
        StateDirectory = "data-tournaments-sources";
        StateDirectoryMode = "0750";
        UMask = "0027";
        ExecStart = "${pythonEnv}/bin/python3 ${runtimeSource}/bin/source_catalog.py --lore ${cfg.sourceCatalog.loreRoot} --umbrella ${cfg.sourceCatalog.umbrellaRoot} --skills ${cfg.sourceCatalog.skillsRoot} --psql ${pkgs.postgresql_18}/bin/psql";
        ProtectSystem = "strict";
        ProtectHome = "read-only";
        NoNewPrivileges = true;
        PrivateTmp = true;
        TimeoutStartSec = "2min";
      };
    };
    systemd.timers.data-tournaments-sources = lib.mkIf cfg.sourceCatalog.enable {
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnBootSec = "30s";
        OnUnitActiveSec = "5min";
      };
    };

    systemd.services.data-tournaments-campaign-llm-relay = lib.mkIf automation.enable {
      description = "data-tournaments secret-holding campaign LLM relay";
      after = [ "data-tournaments-campaign-egress.service" ];
      requires = [ "data-tournaments-campaign-egress.service" ];
      wantedBy = [ "multi-user.target" ];
      restartTriggers = [ runtimeSource ];
      environment = {
        CAMPAIGN_EGRESS_PROXY = egressProxy;
        CAMPAIGN_LLM_RELAY_PORT = toString automation.llmRelayPort;
        CAMPAIGN_LLM_UPSTREAM = campaignLlmOrigin;
        CAMPAIGN_LLM_MODEL = automation.llmModel;
        PYTHONDONTWRITEBYTECODE = "1";
      };
      serviceConfig = hardening // {
        ExecStart = "${pythonEnv}/bin/python3 ${repoEtc}/bin/campaign_llm_relay.py";
        WorkingDirectory = repoEtc;
        Restart = "on-failure";
        RestartSec = "2s";
        DynamicUser = true;
        EnvironmentFile = lib.optional (
          automation.llmRelayEnvironmentFile != null
        ) automation.llmRelayEnvironmentFile;
        UnsetEnvironment = "LANGFUSE_PUBLIC_KEY LANGFUSE_SECRET_KEY OPENROUTER_API_KEY SECRET_KEY_BASE";
        IPAddressDeny = "any";
        IPAddressAllow = [
          "127.0.0.0/8"
          "::1/128"
        ];
        SystemCallFilter = [ "@system-service" ];
        UMask = "0077";
      };
    };

    systemd.services.data-tournaments-campaign-worker = lib.mkIf automation.enable {
      description = "data-tournaments automatic campaign scheduler";
      after = [
        "data-tournaments-worker-boundary-probe.service"
        "data-tournaments.service"
        "data-tournaments-campaign-egress.service"
        "data-tournaments-campaign-llm-relay.service"
        "nginx.service"
        "network-online.target"
      ];
      requires = [
        "data-tournaments-worker-boundary-probe.service"
        "data-tournaments-campaign-egress.service"
        "data-tournaments-campaign-llm-relay.service"
        "nginx.service"
      ];
      wants = [ "network-online.target" ];
      wantedBy = [ "multi-user.target" ];
      restartTriggers = [
        runtimeSource
        runtimeSourceChecked
        stateMigration
        sharedStateEntryContractChecked
        legacySecretRecoveryChecked
      ];
      stopIfChanged = true;
      path = validationRuntimeInputs;
      environment = {
        HOME = workerStateDir;
        LANG = "C.UTF-8";
        LC_ALL = "C.UTF-8";
        DATA_TOURNAMENTS_HOME = stateDir;
        DATA_TOURNAMENTS_REPO = repoEtc;
        CAMPAIGN_WORKER_REPO = workerRepo;
        CAMPAIGN_FORGE_ROUTES = forgeRoutes;
        CAMPAIGN_PR_PUBLISHER = if automation.forgePublisher.enable then "forge" else "github";
        CAMPAIGN_SOURCE_URLS = builtins.toJSON automation.sourceUrls;
        CAMPAIGN_HERMES_BIN = "${automation.agentPackage}/bin/hermes-microvm";
        CAMPAIGN_GUEST_PROXY = guestProxy;
        CAMPAIGN_GUEST_LLM_BASE_URL = guestLlm;
        CAMPAIGN_HERMES_SANDBOX_CONFIG = campaignHermesSandboxConfig;
        CAMPAIGN_GUEST_NPM_REGISTRY = guestNpmRegistry;
        CAMPAIGN_LLM_RELAY_HEALTH_URL = "http://127.0.0.1:${toString automation.llmRelayPort}/v1/models";
        NPM_CONFIG_REGISTRY = npmRegistry;
        npm_config_registry = npmRegistry;
        NPM_CONFIG_AUDIT = "false";
        NPM_CONFIG_FUND = "false";
        NPM_CONFIG_PROGRESS = "false";
        NPM_CONFIG_UPDATE_NOTIFIER = "false";
        CI = "1";
        FORCE_COLOR = "0";
        NO_COLOR = "1";
        LLM_BASE_URL = hostLlm;
        LLM_KEYLESS_BASE_URLS = hostLlm;
        LLM_PROVIDER_BASE_URL = campaignLlmProvider;
        LLM_HJKL_BASE_URL = campaignLlmProvider;
        FORGE_ORIGIN = cfg.forgeOrigin;
        FORGE_PRIVATE_OWNER = cfg.forgePrivateOwner;
        RIG_CLIENT_HOSTS = rigClientHosts;
        LLM_PROVIDER_MODEL = automation.llmModel;
        LLM_TRANSPORT_BASE_URL = hostLlm;
        LLM_TRANSPORT_PROVIDER_BASE_URL = campaignLlmProvider;
        LLM_TRANSPORT_ID = "campaign-llm-relay-v1";
        LLM_MODEL = automation.llmModel;
        LLM_TIMEOUT_SECONDS = "300";
        LLM_NUM_RETRIES = "2";
        GENERATOR_MODEL = automation.llmModel;
        GENERATOR_MAX_TOKENS = "65536";
        GENERATOR_TIMEOUT_SECONDS = "300";
        GENERATOR_NUM_RETRIES = "0";
        CAMPAIGN_GUEST_MODEL = automation.llmModel;
        CAMPAIGN_VALIDATION_COMMANDS = builtins.toJSON automation.validationCommands;
        CAMPAIGN_VALIDATION_ENVIRONMENT = builtins.toJSON validationEnvironment;
        CAMPAIGN_VM_TIMEOUT_SECONDS = toString automation.vmTimeoutSeconds;
        CAMPAIGN_HERMES_MAX_TURNS = toString automation.agentMaxTurns;
        CAMPAIGN_HERMES_RUN_BUDGET_SECONDS = toString automation.agentRunBudgetSeconds;
        CAMPAIGN_CHECK_TIMEOUT_SECONDS = toString automation.checkTimeoutSeconds;
        DT_OPERATOR = cfg.operator;
        DT_IDENTITY_SOURCE = "systemd:data-tournaments-campaign-worker";
        HTTP_PROXY = egressProxy;
        HTTPS_PROXY = egressProxy;
        http_proxy = egressProxy;
        https_proxy = egressProxy;
        NO_PROXY = "localhost,127.0.0.1,${guestBridge}";
        no_proxy = "localhost,127.0.0.1,${guestBridge}";
        PYTHONDONTWRITEBYTECODE = "1";
      }
      // lib.optionalAttrs cfg.unityPool.executionEnable { CAMPAIGN_UNITY_ROUTE = "${unityRoute}"; }
      // lib.optionalAttrs (automation.prepareProgram != null) {
        CAMPAIGN_PREPARE_PROGRAM = automation.prepareProgram;
      };
      serviceConfig = hardening // {
        ExecStartPre = [
          "${pythonEnv}/bin/python3 -m bin.campaign_loop init"
          "${pythonEnv}/bin/python3 -m bin.campaign_automation init"
          "${prepareWorkerRepo}"
        ]
        ++ lib.optional cfg.unityPool.executionEnable "${prepareUnityRepo}";
        ExecStart = "${pkgs.util-linux}/bin/flock --shared ${migrationLock} ${pythonEnv}/bin/python3 -m bin.campaign_automation worker --poll-seconds ${toString automation.pollSeconds}";
        WorkingDirectory = repoEtc;
        Restart = "always";
        RestartSec = "5s";
        TimeoutStartSec = "15min";
        User = workerUser;
        Group = workerUser;
        StateDirectory = "data-tournaments-worker";
        StateDirectoryMode = "0700";
        ReadWritePaths = [
          stateDir
          workerStateDir
        ];
        BindReadOnlyPaths = [ "-${toString automation.sourceRepo}" ];
        SupplementaryGroups = [
          dbGroup
          "kvm"
        ];
        UnsetEnvironment = "LANGFUSE_PUBLIC_KEY LANGFUSE_SECRET_KEY LLM_HJKL_API_KEY OPENROUTER_API_KEY SECRET_KEY_BASE";
        IPAddressDeny = "any";
        IPAddressAllow = [
          "127.0.0.0/8"
          "::1/128"
          "10.0.2.0/24"
        ];
        ProtectHome = "tmpfs";
        PrivateDevices = false;
        DevicePolicy = "closed";
        DeviceAllow = [ "/dev/kvm rw" ];
        CapabilityBoundingSet = "";
        UMask = "0007";
      };
    };

    systemd.services.data-tournaments-worker-boundary-probe = lib.mkIf automation.enable {
      description = "Prove campaign worker DB access and credential isolation";
      after = [ "data-tournaments.service" ];
      requires = [ "data-tournaments.service" ];
      before = [ "data-tournaments-campaign-worker.service" ];
      requiredBy = [ "data-tournaments-campaign-worker.service" ];
      restartTriggers = [ workerBoundaryProbe ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStart = workerBoundaryProbe;
      };
    };

    systemd.services.data-tournaments-campaign-observation-egress = lib.mkIf automation.enable {
      description = "Credential-free fixed-origin campaign observation egress";
      after = [
        "data-tournaments.service"
        "network-online.target"
      ];
      requires = [ "data-tournaments.service" ];
      wants = [ "network-online.target" ];
      wantedBy = [ "multi-user.target" ];
      restartTriggers = [
        runtimeSource
        runtimeSourceChecked
      ];
      environment = {
        CAMPAIGN_OBSERVATION_EGRESS_DESTINATION = automation.observationDestination;
        CAMPAIGN_OBSERVATION_EGRESS_SOCKET = observationSocket;
        PYTHONPATH = runtimeSource;
        PYTHONDONTWRITEBYTECODE = "1";
      };
      serviceConfig = hardening // {
        ExecStartPre = observationEgressSecretProbe;
        ExecStart = observationEgressRuntimeExec;
        WorkingDirectory = runtimeSource;
        Restart = "on-failure";
        RestartSec = "2s";
        User = observationEgressUser;
        Group = observerUser;
        RuntimeDirectory = "data-tournaments-observation-egress";
        RuntimeDirectoryMode = "0750";
        SystemCallFilter = [ "@system-service" ];
        CapabilityBoundingSet = "";
        UnsetEnvironment = "LANGFUSE_PUBLIC_KEY LANGFUSE_SECRET_KEY LLM_HJKL_API_KEY OPENROUTER_API_KEY SECRET_KEY_BASE";
        UMask = "0007";
      };
    };

    systemd.services.data-tournaments-campaign-observer = lib.mkIf automation.enable {
      description = "Durable read-only campaign ledger exporter";
      after = [
        "data-tournaments.service"
        "data-tournaments-ledger-holder.service"
        "data-tournaments-campaign-observation-egress.service"
      ];
      requires = [
        "data-tournaments.service"
        "data-tournaments-ledger-holder.service"
        "data-tournaments-campaign-observation-egress.service"
      ];
      wantedBy = [ "multi-user.target" ];
      restartTriggers = [
        runtimeSource
        runtimeSourceChecked
      ];
      environment = {
        DATA_TOURNAMENTS_HOME = stateDir;
        CAMPAIGN_OBSERVATION_STATE_DIR = observerStateDir;
        CAMPAIGN_OBSERVATION_EGRESS_DESTINATION = automation.observationDestination;
        CAMPAIGN_OBSERVATION_EGRESS_SOCKET = observationSocket;
        CAMPAIGN_OBSERVATION_POLL_SECONDS = toString automation.observationPollSeconds;
        PYTHONPATH = runtimeSource;
        PYTHONDONTWRITEBYTECODE = "1";
      };
      serviceConfig = hardening // {
        ExecStartPre = [ observerReadOnlyProbe ];
        ExecStart = observerRuntimeExec;
        WorkingDirectory = runtimeSource;
        Restart = "on-failure";
        RestartSec = "5s";
        User = observerUser;
        Group = observerUser;
        StateDirectory = "data-tournaments-observer";
        StateDirectoryMode = "0700";
        EnvironmentFile = lib.optional (
          automation.observationEnvironmentFile != null
        ) automation.observationEnvironmentFile;
        BindReadOnlyPaths = [ stateDir ];
        SupplementaryGroups = [ dbGroup ];
        UnsetEnvironment = "LLM_HJKL_API_KEY OPENROUTER_API_KEY SECRET_KEY_BASE";
        IPAddressDeny = "any";
        PrivateNetwork = true;
        RestrictAddressFamilies = [ "AF_UNIX" ];
        SystemCallFilter = [ "@system-service" ];
        CapabilityBoundingSet = "";
        UMask = "0077";
      };
    };

    systemd.services.data-tournaments-ledger-holder = lib.mkIf automation.enable {
      description = "Hold the judgements ledger open so read-only observers can attach to its WAL";
      after = [ "data-tournaments.service" ];
      requires = [ "data-tournaments.service" ];
      wantedBy = [ "multi-user.target" ];
      serviceConfig = hardening // {
        ExecStart = "${pythonEnv}/bin/python3 ${ledgerHolder}";
        Restart = "always";
        RestartSec = "5s";
        User = uiUser;
        Group = dbGroup;
        UMask = "0007";
        BindPaths = [ stateDir ];
        IPAddressDeny = "any";
        PrivateNetwork = true;
        RestrictAddressFamilies = [ "AF_UNIX" ];
        SystemCallFilter = [ "@system-service" ];
        CapabilityBoundingSet = "";
      };
    };
  };
}

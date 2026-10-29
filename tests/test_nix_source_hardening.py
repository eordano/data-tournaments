from pathlib import Path

DT_ROOT = Path(__file__).resolve().parents[1]
COLMENA_ROOT = DT_ROOT.parents[1]
FLAKE = DT_ROOT / "flake.nix"
MODULE = DT_ROOT / "nix" / "module.nix"
SANDBOX_ROOT = COLMENA_ROOT / "projects" / "sandboxed-agents"
MICROVM_LAUNCHER = SANDBOX_ROOT / "lib" / "microvm-launcher.nix"
MICROVM_GUEST = SANDBOX_ROOT / "lib" / "microvm-guest.nix"
MICROVM_SETUP = SANDBOX_ROOT / "lib" / "microvm-sandbox-setup.sh"


def test_module_requires_an_exact_immutable_credential_free_source():
    module = MODULE.read_text(encoding="utf-8")

    for contract in (
        'lib.hasPrefix "${builtins.storeDir}/" automation.sourceRepo',
        'builtins.match "^[0-9a-f]{40}$" automation.sourceRevision',
        "campaign source refused: immutable source must not contain .git/config",
        "rev-parse --verify 'HEAD^{commit}'",
        "workerRepoSanitizerChecked",
        "GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null",
        "-c core.hooksPath=/dev/null",
        "-c core.fsmonitor=false",
        '"config.worktree"',
        '"objects/info/alternates"',
        'os.rename(temporary, "config"',
        "remote get-url origin)",
        'checkout --detach --force "$source_revision"',
        'reset --hard "$source_revision"',
    ):
        assert contract in module


def test_module_build_contract_exercises_credential_config_refusal():
    module = MODULE.read_text(encoding="utf-8")

    assert 'touch "$out/probe/.git/config"' in module
    assert 'test "$status" -eq 65' in module
    assert (
        'grep -Fq "immutable source must not contain .git/config" error.log' in module
    )
    assert (
        "${campaignSourceContractChecked}/bin/data-tournaments-campaign-source-contract"
    ) in module


def test_worker_repo_sanitizer_contract_replaces_legacy_executable_config_first():
    module = MODULE.read_text(encoding="utf-8")

    sanitizer_call = (
        "${workerRepoSanitizerChecked}/bin/data-tournaments-worker-repo-sanitizer"
    )
    assert module.index(sanitizer_call) < module.index(
        'git_safe -C "$worker_repo" fetch'
    )
    for hostile in (
        "[include]",
        '[filter "host-exec"]',
        "hooksPath = /must-not-run",
        "! grep -Eq 'include|filter|must-not' probe/.git/config",
    ):
        assert hostile in module

    for nofollow_contract in (
        "os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW",
        'os.open(".git", directory_flags, dir_fd=root_fd)',
        "os.unlink(name, dir_fd=parent_fd)",
        'ln -s "$PWD/outside" hostile/.git/objects',
        "grep -Fqx do-not-remove outside/info/alternates",
        "ln -s real-git hostile/.git",
    ):
        assert nofollow_contract in module


def test_campaign_worker_does_not_receive_secret_environment_file():
    module = MODULE.read_text(encoding="utf-8")
    worker = module.split(
        "systemd.services.data-tournaments-campaign-worker =", maxsplit=1
    )[1].split("systemd.services.data-tournaments-campaign-observer =", maxsplit=1)[0]
    relay = module.split(
        "systemd.services.data-tournaments-campaign-llm-relay =", maxsplit=1
    )[1].split("systemd.services.data-tournaments-campaign-worker =", maxsplit=1)[0]
    observer = module.split(
        "systemd.services.data-tournaments-campaign-observer =", maxsplit=1
    )[1]

    assert "EnvironmentFile" not in worker
    assert "automation.llmRelayEnvironmentFile" in relay
    assert "EnvironmentFile" in relay
    assert "automation.observationEnvironmentFile" in observer
    assert "EnvironmentFile" in observer


def test_campaign_model_and_hermes_sandbox_are_host_owned_store_contracts():
    module = MODULE.read_text(encoding="utf-8")

    for contract in (
        'pkgs.writeText "data-tournaments-hermes-sandbox.json" "{}\\n"',
        "CAMPAIGN_HERMES_SANDBOX_CONFIG = campaignHermesSandboxConfig;",
        "CAMPAIGN_LLM_MODEL = automation.llmModel;",
        "CAMPAIGN_GUEST_MODEL = automation.llmModel;",
        "builtins.stringLength automation.llmModel <= 512",
        'builtins.match "^[^[:space:]]([^[:space:]]|.*[^[:space:]])?$"',
    ):
        assert contract in module
    assert 'CAMPAIGN_HERMES_SANDBOX_CONFIG = "${repoEtc}' not in module


def test_validation_runtime_source_is_the_exact_executed_etc_source():
    module = MODULE.read_text(encoding="utf-8")

    assert "runtimeSource = builtins.path {" in module
    assert "path = toString repoRoot;" in module
    assert 'path = repoRoot + "/bin";' not in module
    assert 'environment.etc."data-tournaments/repo".source = runtimeSource;' in module
    assert "runtime_source = toString runtimeSource;" in module
    assert "deterministic_checks._assert_runtime_source" in module
    assert "Path(deterministic_checks.__file__).resolve().parents[1].samefile" in module


def test_observer_runtime_contract_executes_the_module_from_an_unrelated_cwd():
    module = MODULE.read_text(encoding="utf-8")

    for contract in (
        'observerRuntimeExec = "${pythonEnv}/bin/python3 -m bin.campaign_observation_relay";',
        'observationEgressRuntimeExec = "${pythonEnv}/bin/python3 -m bin.campaign_observation_egress";',
        'export PYTHONPATH=${runtimeSource}',
        'mkdir -p "$TMPDIR/unrelated-cwd/private-state"',
        'cd "$TMPDIR/unrelated-cwd"',
        "CREATE TABLE campaign_automation_event (",
        '${observerRuntimeExec}',
        '--db "$TMPDIR/unrelated-cwd/judgements.db"',
        '--state-dir "$TMPDIR/unrelated-cwd/private-state"',
        '--once',
        '${observationEgressRuntimeExec} --help >/dev/null',
        'health["state"] == "healthy"',
        'health["cursor"] == 0',
        'health["latest_event_id"] == 0',
        'health["lag"] == 0',
    ):
        assert contract in module

    # Existing services still consume the full-root layout explicitly.
    assert '${repoEtc}/bin/campaign_egress_proxy.py' in module
    assert '${repoEtc}/bin/campaign_llm_relay.py' in module
    assert '-m bin.campaign_automation worker' in module
    assert module.count("WorkingDirectory = runtimeSource;") == 2
    assert module.count("PYTHONPATH = runtimeSource;") == 2
    assert module.count("ExecStart = observerRuntimeExec;") == 1
    assert module.count("ExecStart = observationEgressRuntimeExec;") == 1
    assert '${runtimeSource}/campaign_observation_' not in module

    observer = module.split(
        "systemd.services.data-tournaments-campaign-observer =", maxsplit=1
    )[1]
    assert 'StateDirectoryMode = "0700";' in observer
    assert "BindReadOnlyPaths = [ stateDir ];" in observer
    assert "PrivateNetwork = true;" in observer
    assert 'RestrictAddressFamilies = [ "AF_UNIX" ];' in observer

    egress = module.split(
        "systemd.services.data-tournaments-campaign-observation-egress =", maxsplit=1
    )[1].split(
        "systemd.services.data-tournaments-campaign-observer =", maxsplit=1
    )[0]
    assert 'User = observationEgressUser;' in egress
    assert 'Group = observerUser;' in egress
    assert (
        'RestrictAddressFamilies = [\n          "AF_INET"\n          "AF_INET6"\n          "AF_UNIX"\n        ];'
        in egress
    )
    assert "PrivateNetwork = true;" not in egress
    assert egress.count("runtimeSourceChecked") == 1
    assert observer.count("runtimeSourceChecked") == 1


def test_trusted_validator_requires_unforgeable_status_and_read_only_worktree():
    launcher = MICROVM_LAUNCHER.read_text(encoding="utf-8")
    guest = MICROVM_GUEST.read_text(encoding="utf-8")
    setup = MICROVM_SETUP.read_text(encoding="utf-8")

    for contract in (
        "--workdir-read-only) WORKDIR_READ_ONLY=1",
        "trusted supervisor requires --workdir-read-only",
        '_add_path "$PWD" ro',
        'chmod 0600 "$EXIT_CODE_FILE"',
        "trusted guest terminated abnormally with QEMU status",
        "--trusted-control-file",
    ):
        assert contract in launcher
    assert "SANDBOX_TRUSTED_SUPERVISOR=1" in guest
    assert 'SANDBOX_REQUIRE_WORKDIR_MOUNT = "1";' in guest
    assert 'cd "$WORKDIR"' in guest
    assert 'mount -t virtiofs $_opts "$tag" "$mpath"' in setup
    assert '[ "$mode" = "ro" ] && _opts="-o ro"' in setup
    assert 'mountpoint -q "$WORKDIR"' in setup


def test_validator_vm_uses_a_bounded_closure_store_9p_and_fixed_cpu():
    launcher = MICROVM_LAUNCHER.read_text(encoding="utf-8")
    guest = MICROVM_GUEST.read_text(encoding="utf-8")
    constructor = (SANDBOX_ROOT / "lib" / "mk-microvm-sandbox.nix").read_text(
        encoding="utf-8"
    )
    flake = (DT_ROOT / "flake.nix").read_text(encoding="utf-8")

    assert "storeOnDisk = true;" in guest
    assert 'storeDiskType = "erofs";' in guest
    assert '"--workers=4"' in guest
    assert "writableStoreOverlay" not in guest
    assert "lib.optionals (!trustedSupervisor)" in guest
    assert "campaign-validator-runtime = pkgs.buildEnv" in flake
    assert "cpuModel ? null" in constructor
    assert "inherit cpuModel;" in constructor
    assert "cpuModel != null && !isDarwin" in launcher
    assert "lib.optionalString (!trustedSupervisor)" in launcher


def test_release_client_is_a_checked_immutable_owner_service_closure():
    flake = FLAKE.read_text(encoding="utf-8")
    module = MODULE.read_text(encoding="utf-8")

    for contract in (
        "releaseClientPython = pkgs.python3.withPackages (ps: [",
        "ps.temporalio",
        'releaseClientSource = pkgs.runCommandLocal "data-tournaments-release-client-source"',
        'exec ${releaseClientPython}/bin/python3 -m bin.release_workflow.client "$@"',
        "${releaseClient}/bin/data-tournaments-release-client --help >help",
        "checks.release-client-contract = releaseClientChecked;",
        "release-client = releaseClientChecked;",
        "releaseClient = releaseClientChecked;",
    ):
        assert contract in flake

    owner_service, worker_services = module.split(
        "systemd.services.data-tournaments-campaign-egress", 1
    )
    assert "releaseClient," in owner_service
    assert (
        'DT_RELEASE_CLIENT_CMD = "${releaseClient}/bin/data-tournaments-release-client";'
    ) in owner_service
    assert "releaseClient" not in worker_services
    assert "releaseClientStub" not in module

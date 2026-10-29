"""Text contracts for the production service identity and credential boundary."""

from pathlib import Path

DT_ROOT = Path(__file__).resolve().parents[1]
MODULE = DT_ROOT / "nix" / "module.nix"
AUTOMATION = DT_ROOT / "bin" / "campaign_automation.py"


def _module() -> str:
    return MODULE.read_text(encoding="utf-8")


def _service(module: str, name: str, next_name: str) -> str:
    return module.split(f"systemd.services.{name} =", maxsplit=1)[1].split(
        f"systemd.services.{next_name} =", maxsplit=1
    )[0]


def test_ui_worker_and_observer_have_distinct_static_identities():
    module = _module()
    for identity in (
        'uiUser = "data-tournaments-ui";',
        'workerUser = "data-tournaments-worker";',
        'observerUser = "data-tournaments-observer";',
        'observationEgressUser = "dt-observation-egress";',
        'dbGroup = "data-tournaments-db";',
        "users.users.${uiUser}",
        "users.users.${workerUser}",
        "users.users.${observerUser}",
    ):
        assert identity in module

    ui = _service(module, "data-tournaments", "data-tournaments-ui-secret-env")
    worker = _service(
        module,
        "data-tournaments-campaign-worker",
        "data-tournaments-worker-boundary-probe",
    )
    observer = _service(
        module,
        "data-tournaments-campaign-observer",
        "__end_of_module__",
    ) if "systemd.services.__end_of_module__" in module else module.split(
        "systemd.services.data-tournaments-campaign-observer =", maxsplit=1
    )[1]
    assert "User = uiUser;" in ui and "DynamicUser" not in ui
    assert "User = workerUser;" in worker and "DynamicUser" not in worker
    assert "User = observerUser;" in observer and "DynamicUser" not in observer
    assert 'StateDirectory = "data-tournaments-ui";' in ui
    assert 'StateDirectory = "data-tournaments-worker";' in worker
    assert 'StateDirectory = "data-tournaments-observer";' in observer


def test_shared_sqlite_state_is_setgid_and_only_db_writers_mount_it_rw():
    module = _module()
    assert '"d ${stateDir} 2770 ${uiUser} ${dbGroup} - -"' in module
    assert "chown --no-dereference ${uiUser}:${dbGroup}" in module
    assert "chmod g+rwXs,o-rwx" in module
    assert module.count("ReadWritePaths = [ stateDir") == 2
    assert module.count('UMask = "0007";') >= 2
    assert 'BindReadOnlyPaths = [ stateDir ];' in module
    assert "campaign observer isolation refused writable authority database" in module


def test_legacy_secret_migration_is_root_private_and_symlink_safe():
    module = _module()
    for contract in (
        'legacySecretEnv = "${stateDir}/secret-env";',
        'legacySecretQuarantine = "${secretStateDir}/legacy-ui-environment";',
        'secretStateDir = "/var/lib/data-tournaments-secrets";',
        "data-tournaments-legacy-secret-recovery-checked",
        "state migration refused symlink",
        'refuse "ambiguous legacy and quarantined UI secrets"',
        'refuse "legacy secret quarantine that differs',
        'refuse "cross-filesystem legacy secret"',
        'refuse "malformed $secret_label"',
        "invalid legacy secret quarantine content",
        "find ${stateDir} -xdev",
        "chown --no-dereference",
        "SECRET_KEY_BASE=[0-9a-f]{128}",
        "install -m 0600 -o root -g root",
        '${legacySecretRecovery} ${legacySecretEnv} ${legacySecretQuarantine}',
        'mv -T -- "$legacy" "$quarantine"',
        'rm -f -- "$quarantine"',
    ):
        assert contract in module
    for crash_probe in ("after-quarantine", "after-install"):
        assert crash_probe in module
    for refusal_probe in ("malformed", "differs", "ambiguous"):
        assert f"mkdir -p {refusal_probe}" in module
    assert 'uiSecretEnvFile = "/run/data-tournaments-ui-secret/environment";' in module
    assert "${stateDir}/secret-env" not in _service(
        module, "data-tournaments", "data-tournaments-ui-secret-env"
    )


def test_state_migration_refuses_special_entries_and_active_old_writers():
    module = _module()
    for contract in (
        "data-tournaments-shared-state-entry-contract-checked",
        "unexpected shared-state entry",
        "ln -s /etc/passwd bad-link/inner",
        "mkfifo bad-fifo/inner",
        "systemctl show --property MainPID --value",
        "state migration refused active legacy writer",
        "flock --exclusive --wait 120",
    ):
        assert contract in module
    assert "find ${stateDir} -xdev -type l" not in module

    ui = _service(module, "data-tournaments", "data-tournaments-ui-secret-env")
    worker = _service(
        module,
        "data-tournaments-campaign-worker",
        "data-tournaments-worker-boundary-probe",
    )
    for writer in (ui, worker):
        assert "stopIfChanged = true;" in writer
        for restart_trigger in (
            "stateMigration", "sharedStateEntryContractChecked", "legacySecretRecoveryChecked"
        ):
            assert restart_trigger in writer
        assert "flock --shared ${migrationLock}" in writer


def test_worker_has_an_explicit_nonsecret_environment_and_runtime_probe():
    module = _module()
    worker = _service(
        module,
        "data-tournaments-campaign-worker",
        "data-tournaments-worker-boundary-probe",
    )
    assert "cfg.extraEnvironment\n        //" not in worker
    assert "EnvironmentFile" not in worker
    worker_env = worker.split("environment = {", maxsplit=1)[1].split("};", maxsplit=1)[0]
    for secret in (
        "LANGFUSE_PUBLIC_KEY",
        "LANGFUSE_SECRET_KEY",
        "LLM_HJKL_API_KEY",
        "OPENROUTER_API_KEY",
    ):
        assert secret not in worker_env
    for contract in (
        "LLM_BASE_URL = hostLlm;",
        "LLM_KEYLESS_BASE_URLS = hostLlm;",
        "LLM_PROVIDER_BASE_URL = campaignLlmProvider;",
        "LLM_PROVIDER_MODEL = automation.llmModel;",
        "LLM_TRANSPORT_BASE_URL = hostLlm;",
        "LLM_TRANSPORT_PROVIDER_BASE_URL = campaignLlmProvider;",
        'LLM_TRANSPORT_ID = "campaign-llm-relay-v1";',
        "LLM_MODEL = automation.llmModel;",
        "GENERATOR_MODEL = automation.llmModel;",
        'GENERATOR_MAX_TOKENS = "65536";',
        'GENERATOR_TIMEOUT_SECONDS = "300";',
        'GENERATOR_NUM_RETRIES = "0";',
    ):
        assert contract in worker_env
    assert "UnsetEnvironment" in worker
    assert "--reuid=${workerUser} --regid=${workerUser} --init-groups" in module
    assert 'test -r "/proc/$ui_pid/environ"' in module
    assert "BEGIN IMMEDIATE; CREATE TABLE data_tournaments_write_probe (x); ROLLBACK;" in module
    assert "campaign worker isolation refused readable secret file" in module


def test_credentials_are_scoped_to_their_consumers():
    module = _module()
    ui = _service(module, "data-tournaments", "data-tournaments-ui-secret-env")
    relay = _service(
        module,
        "data-tournaments-campaign-llm-relay",
        "data-tournaments-campaign-worker",
    )
    observer = module.split(
        "systemd.services.data-tournaments-campaign-observer =", maxsplit=1
    )[1]
    assert "cfg.environmentFile" in ui
    assert "uiSecretEnvFile" in ui
    assert "automation.llmRelayEnvironmentFile" in relay
    assert "LANGFUSE_PUBLIC_KEY LANGFUSE_SECRET_KEY OPENROUTER_API_KEY" in relay
    assert "cfg.environmentFile" not in relay
    assert "automation.observationEnvironmentFile" in observer
    assert "LLM_HJKL_API_KEY OPENROUTER_API_KEY SECRET_KEY_BASE" in observer
    assert "UI, LLM relay and observation exporter must use distinct EnvironmentFiles" in module


def test_observer_has_private_fixed_origin_uds_egress_only():
    module = _module()
    broker = _service(
        module,
        "data-tournaments-campaign-observation-egress",
        "data-tournaments-campaign-observer",
    )
    observer = module.split(
        "systemd.services.data-tournaments-campaign-observer =", maxsplit=1
    )[1]
    assert 'RuntimeDirectoryMode = "0750";' in broker
    assert "Group = observerUser;" in broker
    assert "observationEgressSecretProbe" in broker
    assert "campaign observation egress refused readable UI process environment" in module
    assert "LANGFUSE_PUBLIC_KEY LANGFUSE_SECRET_KEY LLM_HJKL_API_KEY" in broker
    assert 'RestrictAddressFamilies = [ "AF_INET" "AF_INET6" "AF_UNIX" ];' in broker
    assert 'RestrictAddressFamilies = [ "AF_UNIX" ];' in observer
    assert "PrivateNetwork = true;" in observer
    assert 'IPAddressDeny = "any";' in observer
    assert "BindReadOnlyPaths = [ stateDir ];" in observer
    assert "CAMPAIGN_OBSERVATION_EGRESS_SOCKET = observationSocket;" in observer
    assert "campaign worker egress must not include the observation destination" in module
    assert "canonicalObservationDestination canonicalWorkerDestinations" in module
    assert "observationDestinationValid" in module
    assert "well-formed DNS-name:443" in module


def test_scheduler_observation_is_append_only_ledger_not_http_rpc():
    automation = AUTOMATION.read_text(encoding="utf-8")
    assert "campaign_automation_event" in automation
    assert "CAMPAIGN_OBSERVATION_URL" not in automation
    assert "_langfuse_observation" not in automation
    assert "_observe_repair_event" not in automation

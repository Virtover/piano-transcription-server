import logging
import re
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from app import config
from app.config import ConfigError, duration_seconds, load_settings, validate_settings

ROOT = Path(__file__).resolve().parent.parent


def load(tmp_path, text="", secrets=None):
    env_file = tmp_path / ".env"
    env_file.write_text(text, encoding="utf-8")
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir(exist_ok=True)
    for name, content in (secrets or {}).items():
        (secrets_dir / name).write_text(content, encoding="utf-8")
    return load_settings(str(env_file), str(secrets_dir))


# --- Value parsing --------------------------------------------------------

@pytest.mark.parametrize(
    ("value", "seconds"),
    [("30s", 30), ("15m", 900), ("1h", 3600), (" 2D ", 172800), ("1w", 604800), ("1.5h", 5400), ("0.5s", 0.5)],
)
def test_duration_parsing(value, seconds):
    assert duration_seconds(value, "SETTING") == seconds


@pytest.mark.parametrize("value", ["", "h", "10", "1y", "0h", "-1d", "nanm", "infh"])
def test_invalid_duration_is_rejected(value):
    with pytest.raises(ValueError, match="SETTING"):
        duration_seconds(value, "SETTING")


@pytest.mark.parametrize(("value", "parsed"), [("auto", None), ("AUTO", None), ("4", 4), (" 12 ", 12)])
def test_auto_or_positive_integer(tmp_path, value, parsed):
    assert load(tmp_path, f"WORKER_THREADS={value}\n").worker.threads == parsed


@pytest.mark.parametrize("value", ["0", "-2", "1.5", "many"])
def test_invalid_auto_integer_names_the_variable(tmp_path, value):
    with pytest.raises(ConfigError, match=r"WORKER_BATCH_SIZE: must be 'auto' or a positive integer"):
        load(tmp_path, f"WORKER_BATCH_SIZE={value}\n")


def test_errors_are_collected_across_groups(tmp_path):
    with pytest.raises(ConfigError) as error:
        load(tmp_path, "WORKER_GPU_RESERVE_GIB=-1\nCLEANUP_INTERVAL=often\nBILLING_PROVIDERS=[\"paypal\"]\nFREE_MINUTES=x\n")

    names = sorted(problem.split(":")[0] for problem in error.value.problems)
    assert names == ["BILLING_PROVIDERS", "CLEANUP_INTERVAL", "FREE_MINUTES", "WORKER_GPU_RESERVE_GIB"]


@pytest.mark.parametrize(
    ("text", "ensemble", "reserve"),
    [
        ("", True, 1.25),
        ("WORKER_ENSEMBLE=false\n", False, 1.0),
        ("WORKER_ENSEMBLE=true\n", True, 1.25),
        ("WORKER_ENSEMBLE=true\nWORKER_GPU_RESERVE_GIB=auto\n", True, 1.25),
        ("WORKER_ENSEMBLE=true\nWORKER_GPU_RESERVE_GIB=0.6\n", True, 0.6),
    ],
)
def test_gpu_reserve_auto_covers_the_models_loaded(tmp_path, text, ensemble, reserve):
    worker = load(tmp_path, text).worker

    assert worker.ensemble is ensemble
    assert config.gpu_reserve_gib(worker) == reserve


@pytest.mark.parametrize("value", ["0", "-1", "lots", "inf", "nan"])
def test_gpu_reserve_must_be_auto_or_positive(tmp_path, value):
    with pytest.raises(ConfigError, match=r"WORKER_GPU_RESERVE_GIB: must be 'auto' or a positive number"):
        load(tmp_path, f"WORKER_GPU_RESERVE_GIB={value}\n")


@pytest.mark.parametrize(
    ("old", "new", "field", "value"),
    [
        ("WORKER_ARRANGEMENT", "WORKER_ENSEMBLE", "ensemble", False),
        ("WORKER_ARRANGEMENT_MEMORY_GIB", "WORKER_ENSEMBLE_MEMORY_GIB", "ensemble_memory_gib", 1.5),
        ("WORKER_CPU_ARRANGEMENT_MEMORY_GIB", "WORKER_CPU_ENSEMBLE_MEMORY_GIB", "cpu_ensemble_memory_gib", 4.0),
    ],
)
def test_the_arrangement_names_are_old_names_of_the_ensemble_settings(tmp_path, caplog, old, new, field, value):
    text = str(value).lower()
    with caplog.at_level(logging.WARNING, logger="app.config"):
        worker = load(tmp_path, f"{old}={text}\n").worker

    assert getattr(worker, field) == value
    assert f"{old} is deprecated; use {new} instead" in caplog.text
    assert getattr(load(tmp_path, f"{new}={text}\n").worker, field) == value
    with pytest.raises(ConfigError, match=f"{old} and {new} are both set; remove {old}"):
        load(tmp_path, f"{old}={text}\n{new}={text}\n")


def test_the_ensemble_defaults(tmp_path):
    worker = load(tmp_path).worker

    assert worker.ensemble is True
    assert (worker.ensemble_memory_gib, worker.cpu_ensemble_memory_gib) == (2.25, 3.0)
    assert config.ENSEMBLE_RESERVE_GIB == 0.25
    assert not hasattr(worker, "arrangement")


@pytest.mark.parametrize(
    ("old", "new", "field"),
    [
        ("WORKER_MODEL_MEMORY_GIB", "WORKER_GPU_RESERVE_GIB", "gpu_reserve_gib"),
        ("WORKER_CPU_MODEL_MEMORY_GIB", "WORKER_CPU_RESERVE_GIB", "cpu_reserve_gib"),
    ],
)
def test_the_old_reserve_names_still_work(tmp_path, caplog, old, new, field):
    with caplog.at_level(logging.WARNING, logger="app.config"):
        worker = load(tmp_path, f"{old}=1.5\n").worker

    assert getattr(worker, field) == 1.5
    assert f"{old} is deprecated; use {new} instead" in caplog.text
    with pytest.raises(ConfigError, match=f"{old} and {new} are both set; remove {old}"):
        load(tmp_path, f"{old}=1.5\n{new}=2\n")
    with pytest.raises(ConfigError, match=rf"{old} \(deprecated name of {new}\)"):
        load(tmp_path, f"{old}=-1\n")


def test_plain_number_needs_a_unit_for_new_names(tmp_path):
    with pytest.raises(ConfigError, match="CLEANUP_INTERVAL: .*30s, 10m"):
        load(tmp_path, "CLEANUP_INTERVAL=600\n")


def test_inline_comments_and_empty_values(tmp_path):
    settings = load(tmp_path, "CLEANUP_INTERVAL=1d # once a day\nMAX_VIDEO_LENGTH_MINUTES=\n")

    assert settings.cleanup.interval == 86400
    assert settings.limits.max_video_length_minutes == 120


def test_limits_accept_unlimited(tmp_path):
    settings = load(
        tmp_path,
        "\n".join(
            [
                "MAX_VIDEO_LENGTH_MINUTES=unlimited",
                "MAX_UPLOAD_SIZE_MB=unlimited",
                "MAX_ACTIVE_JOBS=unlimited",
                "MAX_ACTIVE_JOBS_PER_USER=unlimited",
                "VIDEO_SITE_MAX_DOWNLOADS=unlimited",
            ]
        )
        + "\n",
    )

    assert settings.limits.max_video_length_minutes is None
    assert settings.limits.max_upload_size_mb is None
    assert settings.limits.max_active_jobs is None
    assert settings.limits.max_active_jobs_per_user is None
    assert settings.limits.video_site_max_downloads is None


def test_max_video_length_defaults_to_120_minutes(default_settings):
    assert default_settings.limits.max_video_length_minutes == 120


def test_process_environment_overrides_env_file(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKER_BATCH_SIZE", "3")

    assert load(tmp_path, "WORKER_BATCH_SIZE=8\n").worker.batch_size == 3


def test_assignment_is_validated(default_settings):
    default_settings.worker.batch_timeout = "500ms"[:-2] + "s"
    assert default_settings.worker.batch_timeout == 500
    with pytest.raises(ValidationError):
        default_settings.worker.batch_size = 0


# --- Deprecated names -----------------------------------------------------

@pytest.mark.parametrize(
    ("line", "group", "field", "value"),
    [
        ("CLEANUP_INTERVAL_SECONDS=86400", "cleanup", "interval", 86400),
        ("CLEANUP_INTERVAL_SECONDS=86400 # 24 hours", "cleanup", "interval", 86400),
        ("CLEANUP_INTERVAL_SECONDS=2h", "cleanup", "interval", 7200),
        ("WORKER_BATCH_TIMEOUT_SECONDS=2", "worker", "batch_timeout", 2),
        ("WORKER_BATCH_TIMEOUT_SECONDS=0.5", "worker", "batch_timeout", 0.5),
    ],
)
def test_deprecated_aliases_resolve(tmp_path, caplog, line, group, field, value):
    with caplog.at_level(logging.WARNING, logger="app.config"):
        settings = load(tmp_path, line + "\n")

    assert getattr(getattr(settings, group), field) == value
    old_name = line.split("=")[0]
    warnings = [record.getMessage() for record in caplog.records if old_name in record.getMessage()]
    assert warnings == [f"{old_name} is deprecated; use {config.ALIASES[old_name].new_name} instead"]


def test_every_alias_points_to_a_known_setting():
    known = config.known_variables()
    for old_name, alias in config.ALIASES.items():
        assert alias.new_name in known
        assert old_name not in known


def test_old_and_new_name_together_fail(tmp_path):
    with pytest.raises(ConfigError, match="CLEANUP_INTERVAL_SECONDS and CLEANUP_INTERVAL are both set"):
        load(tmp_path, "CLEANUP_INTERVAL_SECONDS=600\nCLEANUP_INTERVAL=10m\n")


def test_invalid_deprecated_value_names_the_old_variable(tmp_path):
    with pytest.raises(ConfigError, match=r"CLEANUP_INTERVAL_SECONDS \(deprecated name of CLEANUP_INTERVAL\)"):
        load(tmp_path, "CLEANUP_INTERVAL_SECONDS=-5\n")


def test_current_production_style_env_still_loads(tmp_path, caplog):
    env = "\n".join([
        "REDIS_URL=redis://redis:6379/0",
        "DATA_DIR=/data",
        "DATABASE_PATH=/billing/billing.sqlite3",
        "WORKER_THREADS=4",
        "WORKER_BATCH_SIZE=6",
        "WORKER_BATCH_TIMEOUT_SECONDS=2",
        "WORKER_MAX_CONCURRENCY=auto",
        "CLEANUP_INTERVAL_SECONDS=86400 # 24 hours",
        "MAX_VIDEO_LENGTH_MINUTES=120",
        "BILLING_PROVIDER=google_play",
        'GOOGLE_OAUTH_CLIENT_IDS=["client.apps.googleusercontent.com"]',
        'BILLING_PRODUCTS={"transcription_60":60}',
        "GOOGLE_PLAY_PACKAGE_NAME=com.example.app",
        "GOOGLE_PLAY_SERVICE_ACCOUNT_FILE=account.json",
        "FREE_MINUTES=10",
        "FREE_MINUTES_INTERVAL=30d",
    ]) + "\n"
    with caplog.at_level(logging.WARNING, logger="app.config"):
        settings = load(tmp_path, env, {"account.json": '{"type": "service_account"}'})

    assert settings.cleanup.interval == 86400
    assert settings.worker.batch_timeout == 2
    assert settings.worker.threads == 4
    assert settings.billing.free_minutes_period == "30d"
    assert validate_settings(settings, "api") == []
    assert {record.getMessage().split(" ")[0] for record in caplog.records} == {
        "BILLING_PROVIDER",
        "CLEANUP_INTERVAL_SECONDS",
        "WORKER_BATCH_TIMEOUT_SECONDS",
        "GOOGLE_PLAY_SERVICE_ACCOUNT_FILE",
    }


# --- Unknown variables ----------------------------------------------------

def test_unknown_variable_suggests_closest_name(tmp_path, caplog):
    with caplog.at_level(logging.WARNING, logger="app.config"):
        load(tmp_path, "WORKER_BATCHSIZE=4\nBILLING_PROVIDR=none\nGOOGLE_PLAY_PACKAGE=x\nOTHER_SETTING=1\n")

    messages = sorted(record.getMessage() for record in caplog.records)
    assert messages == [
        "Unknown setting BILLING_PROVIDR; did you mean BILLING_PROVIDER?",
        "Unknown setting GOOGLE_PLAY_PACKAGE; did you mean GOOGLE_PLAY_PACKAGE_NAME?",
        "Unknown setting WORKER_BATCHSIZE; did you mean WORKER_BATCH_SIZE?",
    ]


def test_known_and_deprecated_names_are_not_reported():
    environment = {name: "x" for name in [*config.known_variables(), *config.ALIASES]}

    assert config.unknown_variable_warnings(environment) == []


# --- Secrets --------------------------------------------------------------

def test_service_account_secret_is_read_from_file_and_masked(tmp_path):
    settings = load(tmp_path, secrets={"google_play_service_account.json": '{"private_key": "very-secret"}'})

    assert config.google_play_service_account_json(settings) == '{"private_key": "very-secret"}'
    assert "very-secret" not in repr(settings)
    assert "very-secret" not in "\n".join(config.describe(settings))


def test_the_database_url_secret_stays_a_secret(tmp_path):
    url = "postgresql://billing:very-secret@db.example.com:5432/billing"
    settings = load(tmp_path, secrets={"database_url": url})

    # The secret, not DATABASE_URL, which check shows: the file is named like it.
    assert config.effective_database_url(settings) == url
    assert settings.database.url == config.DatabaseSettings.model_fields["url"].default
    assert "very-secret" not in "\n".join(config.describe(settings))


def test_deprecated_service_account_file_override(tmp_path):
    secret = '{"type": "service_account"}'
    relative = load(tmp_path, "GOOGLE_PLAY_SERVICE_ACCOUNT_FILE=legacy.json\n", {"legacy.json": secret})
    absolute_path = tmp_path / "elsewhere.json"
    absolute_path.write_text(secret)
    absolute = load(tmp_path, f"GOOGLE_PLAY_SERVICE_ACCOUNT_FILE={absolute_path}\n")

    assert config.google_play_service_account_json(relative) == secret
    assert config.google_play_service_account_json(absolute) == secret


@pytest.mark.parametrize(
    "name",
    ["GOOGLE_PLAY_SERVICE_ACCOUNT", "GOOGLE_PLAY_SERVICE_ACCOUNT_JSON", "google_play_service_account"],
)
def test_secrets_cannot_come_from_environment(tmp_path, monkeypatch, name):
    monkeypatch.setenv(name, "{}")
    settings = load(tmp_path, f"{name}={{}}\ngoogle_play_service_account.json={{}}\n")

    assert settings.secrets.google_play_service_account is None


# --- Fail fast --------------------------------------------------------------

GOOGLE_PLAY_ENV = 'BILLING_PROVIDER=google_play\nGOOGLE_PLAY_PACKAGE_NAME=com.example\nGOOGLE_OAUTH_CLIENT_IDS=["id"]\n'
ACCOUNT = {"google_play_service_account.json": '{"type": "service_account"}'}


def test_google_play_complete_configuration_is_valid(tmp_path):
    assert validate_settings(load(tmp_path, GOOGLE_PLAY_ENV, ACCOUNT), "api") == []


@pytest.mark.parametrize(
    ("env", "secrets", "message"),
    [
        ("BILLING_PROVIDER=google_play\nGOOGLE_OAUTH_CLIENT_IDS=[\"id\"]\n", ACCOUNT, "GOOGLE_PLAY_PACKAGE_NAME is required"),
        ("BILLING_PROVIDER=google_play\nGOOGLE_PLAY_PACKAGE_NAME=x\n", ACCOUNT, "GOOGLE_OAUTH_CLIENT_IDS is required"),
        (GOOGLE_PLAY_ENV, {}, "google_play_service_account.json is missing"),
        (GOOGLE_PLAY_ENV + "GOOGLE_PLAY_SERVICE_ACCOUNT_FILE=gone.json\n", {}, r"GOOGLE_PLAY_SERVICE_ACCOUNT_FILE \(gone.json\) cannot be read"),
        (GOOGLE_PLAY_ENV, {"google_play_service_account.json": "not json"}, "not valid JSON"),
    ],
)
def test_google_play_requirements(tmp_path, env, secrets, message):
    problems = validate_settings(load(tmp_path, env, secrets), "api")

    assert len(problems) == 1
    assert re.search(message, problems[0])


def test_server_password_is_read_from_file_and_masked(tmp_path):
    settings = load(tmp_path, secrets={"server_password": "correct-horse-battery\n"})

    assert settings.secrets.server_password.get_secret_value() == "correct-horse-battery"
    assert "correct-horse-battery" not in "\n".join(config.describe(settings))
    assert validate_settings(settings, "api") == []


def test_short_server_password_stops_the_api_only(tmp_path):
    settings = load(tmp_path, secrets={"server_password": "short"})

    assert validate_settings(settings, "worker") == []
    [problem] = validate_settings(settings, "api")
    assert "server_password must hold at least 12 characters" in problem


def test_worker_and_cleanup_do_not_need_google_play_secrets(tmp_path):
    settings = load(tmp_path, "BILLING_PROVIDER=google_play\n")

    assert validate_settings(settings, "worker") == []
    assert validate_settings(settings, "cleanup") == []
    assert validate_settings(settings, "api") != []


def test_api_startup_fails_on_invalid_configuration(api_context):
    from app import main

    _, settings, _ = api_context
    settings.billing.providers = ["google_play"]

    with pytest.raises(ConfigError, match="GOOGLE_PLAY_PACKAGE_NAME"):
        main.sync_billing_catalog()


# --- `python -m app.config check` -------------------------------------------

def run_check(*arguments):
    return subprocess.run(
        [sys.executable, "-m", "app.config", "check", *arguments],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        env={"PATH": "", "SYSTEMROOT": "C:\\Windows"} if sys.platform == "win32" else {"PATH": ""},
    )


def test_check_passes_on_env_example(tmp_path):
    result = run_check("--env-file", ".env.example", "--env-file", "server.env.example", "--secrets-dir", str(tmp_path))

    assert result.returncode == 0, result.stderr
    assert "Configuration OK" in result.stdout
    assert "CLEANUP_INTERVAL = 10m (600 s)" in result.stdout
    assert "warning" not in result.stderr


def test_check_reports_errors_and_masks_secrets(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(GOOGLE_PLAY_ENV.replace("GOOGLE_PLAY_PACKAGE_NAME=com.example\n", "") + "WORKER_BATCHSIZE=2\n")
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "google_play_service_account.json").write_text('{"private_key": "very-secret"}')

    result = run_check("--env-file", str(env_file), "--secrets-dir", str(secrets))

    assert result.returncode == 1
    assert "GOOGLE_PLAY_PACKAGE_NAME is required" in result.stderr
    assert "did you mean WORKER_BATCH_SIZE?" in result.stderr
    assert "very-secret" not in result.stdout + result.stderr
    assert "********" in result.stdout


def test_check_reports_invalid_values(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("WORKER_BATCH_SIZE=lots\n")

    result = run_check("--env-file", str(env_file), "--secrets-dir", str(tmp_path))

    assert result.returncode == 1
    assert "WORKER_BATCH_SIZE: must be 'auto' or a positive integer" in result.stderr


# --- Drift guards ---------------------------------------------------------

EXAMPLES = (".env.example", "server.env.example")


def example_keys(*names: str) -> set[str]:
    keys = set()
    for name in names or EXAMPLES:
        for line in (ROOT / name).read_text(encoding="utf-8").splitlines():
            match = re.match(r"^#?\s?([A-Z][A-Z0-9_]+)=", line)
            if match:
                keys.add(match.group(1))
    return keys


def test_every_env_example_key_is_a_known_setting():
    unknown = example_keys() - set(config.known_variables()) - config.COMPOSE_VARIABLES

    assert unknown == set()


def test_compose_variables_are_not_reported_as_unknown():
    assert config.unknown_variable_warnings({"WORKER_GPU_BUILD": "legacy", "WORKER_BATCHSIZE": "2"}) == [
        "Unknown setting WORKER_BATCHSIZE; did you mean WORKER_BATCH_SIZE?"
    ]


def test_each_template_holds_only_its_own():
    # .env: what Docker Compose reads. server.env: the server's settings.
    assert example_keys(".env.example") <= config.COMPOSE_ONLY_VARIABLES
    assert not example_keys("server.env.example") & config.COMPOSE_ONLY_VARIABLES


def test_settings_are_read_from_both_files_server_env_winning(tmp_path):
    (tmp_path / ".env").write_text("COMPOSE_PROFILES=cloudflare\nMAX_ACTIVE_JOBS=3\n", encoding="utf-8")
    (tmp_path / "server.env").write_text("MAX_ACTIVE_JOBS=7\n", encoding="utf-8")

    settings = config.load_settings([str(tmp_path / ".env"), str(tmp_path / "server.env")], str(tmp_path))

    assert settings.limits.max_active_jobs == 7
    assert settings.tunnel.enabled


def test_check_says_which_lines_are_in_the_wrong_file(tmp_path):
    (tmp_path / ".env").write_text("MAX_ACTIVE_JOBS=3\n", encoding="utf-8")
    (tmp_path / "server.env").write_text("API_BIND_ADDRESS=0.0.0.0\n", encoding="utf-8")

    warnings = config.misplaced_settings([str(tmp_path / ".env"), str(tmp_path / "server.env")])

    assert warnings == [
        "MAX_ACTIVE_JOBS belongs in server.env, not .env; python scripts/server.py start or python scripts/setup.py moves them",
        "API_BIND_ADDRESS belongs in .env, not server.env; python scripts/server.py start or python scripts/setup.py moves them",
    ]


def test_compose_reads_only_variables_of_env():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    read = set(re.findall(r"\$\{([A-Z_][A-Z0-9_]*)", compose))

    # Interpolation reads .env alone: a variable in server.env would be empty.
    assert read <= config.COMPOSE_ONLY_VARIABLES, read - config.COMPOSE_ONLY_VARIABLES


def test_builds_never_get_the_configuration_or_secrets():
    ignored = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()

    for path in (".env", "server.env", "secrets/", "billing-data/", "deploy/kubernetes/settings.env"):
        assert path in ignored, path
    for dockerfile in ROOT.glob("Dockerfile*"):
        copies = [line for line in dockerfile.read_text(encoding="utf-8").splitlines() if line.startswith("COPY")]
        assert not any(line.split()[1] in (".", "./") for line in copies), dockerfile.name


def test_compose_gives_every_service_with_settings_both_files():
    import yaml

    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    files = [entry["path"] for entry in compose["x-settings"]]

    assert files == list(config.ENV_FILES)
    for name, service in compose["services"].items():
        if "env_file" in service:
            assert [entry["path"] for entry in service["env_file"]] == files, name


def test_compose_variables_are_used_and_documented():
    compose = "".join((ROOT / name).read_text(encoding="utf-8") for name in ("docker-compose.yml", "docker-compose.hub.yml"))
    documentation = (ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
    # Read by Docker Compose itself, and by the hub's scripts; WORKER_PROCESSOR
    # by scripts/server.py, which writes COMPOSE_FILE from it.
    not_interpolated = {"COMPOSE_FILE", "COMPOSE_PATH_SEPARATOR", "HUB_REGISTRY", "HUB_ADDRESS", "WORKER_PROCESSOR"}

    for name in config.COMPOSE_VARIABLES:
        assert name in not_interpolated or "${" + name in compose, name
        assert f"`{name}`" in documentation, name


def test_env_example_has_no_inline_comments_or_wiring():
    for name in EXAMPLES:
        for line in (ROOT / name).read_text(encoding="utf-8").splitlines():
            if re.match(r"^#?\s?[A-Z][A-Z0-9_]+=", line):
                assert " #" not in line, line
    assert not example_keys() & {"REDIS_URL", "DATA_DIR", "DATABASE_PATH", "DATABASE_BACKUP_DIR"}


def test_offsite_backup_endpoint_requires_tls(tmp_path):
    with pytest.raises(ConfigError, match="OFFSITE_BACKUP_ENDPOINT"):
        load(tmp_path, "OFFSITE_BACKUP_ENDPOINT=http://storage.example\n")


def test_every_setting_is_documented():
    documentation = (ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
    names = [*config.known_variables(), *config.ALIASES]
    secrets = [
        config.env_name(group, field)
        for group in config.GROUPS.values()
        for field in group.model_fields
        if config.is_secret(group, field)
    ]

    missing = [name for name in names + secrets if f"`{name}`" not in documentation]
    assert missing == []


def describe_cli(tmp_path, *arguments, text="OUTSOURCE_TIMEOUT=20m\n"):
    (tmp_path / ".env").write_text(text, encoding="utf-8")
    return config.main(["describe", *arguments, "--env-file", str(tmp_path / ".env"), "--secrets-dir", str(tmp_path / "secrets")])


def test_describe_prints_a_setting_from_the_code_and_the_docs(tmp_path, capsys):
    import json

    assert describe_cli(tmp_path, "--json", "outsource_timeout") == 0

    [facts] = json.loads(capsys.readouterr().out)
    documentation = (ROOT / "docs" / "configuration.md").read_text(encoding="utf-8").splitlines()
    assert facts["name"] == "OUTSOURCE_TIMEOUT"
    assert (facts["kind"], facts["file"], facts["value"]) == ("setting", "server.env", "20m (1200 s)")
    assert facts["features"] == [{"key": "outsourcing", "required": False}]
    assert facts["docs"]["section"] == "Outsourcing"
    assert facts["docs"]["default"] == "`15m`"
    assert documentation[facts["docs"]["line"] - 1].startswith("| `OUTSOURCE_TIMEOUT` |")
    assert facts["docs"]["description"] in documentation[facts["docs"]["line"] - 1]


def test_describe_prints_secrets_compose_variables_and_old_names(tmp_path, capsys):
    import json

    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "runpod_api_key").write_text("never shown", encoding="utf-8")
    assert describe_cli(tmp_path, "--json", "RUNPOD_API_KEY", "COMPOSE_PROFILES", "BILLING_BACKUPS", "API_BIND_ADDRESS") == 0

    output = capsys.readouterr().out
    secret, profiles, old, bind = json.loads(output)
    assert "never shown" not in output
    assert (secret["name"], secret["file"], secret["value"]) == ("runpod_api_key", "secrets/runpod_api_key", "present")
    assert secret["docs"]["section"] == "Secrets"
    assert profiles["file"] == ".env"
    assert {"key": "tunnel", "required": False} in profiles["features"]
    assert (old["kind"], old["replaced_by"]) == ("deprecated", "DATABASE_BACKUPS")
    assert "default" not in old["docs"]
    assert (bind["file"], "value" in bind) == (".env", False)  # read by Docker Compose, not a setting
    assert bind["docs"]["line"]


def test_describe_text_and_unknown_names(tmp_path, capsys):
    assert describe_cli(tmp_path, "OUTSOURCE_TIMEOUT", "OUTSORCE_TIMEOUT") == 2

    captured = capsys.readouterr()
    assert captured.out.splitlines()[:3] == ["OUTSOURCE_TIMEOUT (setting, in server.env)", "  value: 20m (1200 s)", "  default: `15m`"]
    assert "unknown setting 'OUTSORCE_TIMEOUT'; did you mean OUTSOURCE_TIMEOUT" in captured.err


def test_describe_works_with_an_invalid_configuration_and_without_the_docs(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(config, "CONFIGURATION_DOCS", tmp_path / "missing.md")

    assert describe_cli(tmp_path, "OUTSOURCE_TIMEOUT", text="OUTSOURCE_TIMEOUT=forever\n") == 0

    output = capsys.readouterr().out
    assert "value:" not in output
    assert "is not here (not in the images); run this on the host" in output


def test_every_setting_can_be_described(default_settings):
    documentation = (ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
    names = [*config.known_variables(), *config.ALIASES, *config.COMPOSE_VARIABLES,
             *(config.env_name(config.SecretSettings, field) for field in config.SecretSettings.model_fields)]

    undocumented = [name for name in names if not config.setting_facts(name, default_settings, "secrets", documentation)["docs"].get("line")]
    assert undocumented == []


def test_settings_import_without_gpu_libraries():
    code = (
        "import sys\n"
        "sys.modules['torch'] = None\n"
        "sys.modules['transkun'] = None\n"
        "import app.config, app.main\n"
        "print('ok')\n"
    )
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_worker_cpu_enforcement(tmp_path):
    assert load(tmp_path, "WORKER_ENFORCE_CPU=true\n").worker.enforce_cpu is True


# --- Outsourcing ------------------------------------------------------------

RUNPOD_ENV = (
    "OUTSOURCE_PROVIDER=runpod\n"
    "RUNPOD_ENDPOINT_ID=abc123\n"
    "STORAGE_ENDPOINT=https://account.eu.r2.cloudflarestorage.com\n"
    "STORAGE_BUCKET=piano-audio\n"
)
RUNPOD_SECRETS = {
    "runpod_api_key": "rp-key",
    "storage_access_key": "access",
    "storage_secret_key": "secret",
}


def test_deprecated_storage_names_keep_working(tmp_path, caplog):
    settings = load(
        tmp_path,
        "OUTSOURCE_STORAGE_ENDPOINT=https://account.eu.r2.cloudflarestorage.com\n"
        "OUTSOURCE_STORAGE_BUCKET=piano-audio\nOUTSOURCE_STORAGE_REGION=eu\n",
        {"outsource_storage_access_key": "access\n", "outsource_storage_secret_key": "secret"},
    )

    assert settings.storage.endpoint == "https://account.eu.r2.cloudflarestorage.com"
    assert settings.storage.bucket == "piano-audio"
    assert settings.storage.region == "eu"
    assert settings.secrets.storage_access_key.get_secret_value() == "access"
    assert settings.secrets.storage_secret_key.get_secret_value() == "secret"
    assert "OUTSOURCE_STORAGE_BUCKET is deprecated; use STORAGE_BUCKET instead" in caplog.text
    assert "The secret file outsource_storage_access_key is deprecated; rename it to storage_access_key" in caplog.text


def test_deprecated_database_names_keep_working(tmp_path, caplog):
    settings = load(
        tmp_path,
        "BILLING_BACKUP_INTERVAL=30m\nBILLING_BACKUP_KEEP_DAILY=7d\nBILLING_BACKUPS=provider\n"
        "BILLING_JOB_DIAGNOSTICS_RETENTION=14d\n",
        {"billing_database_url": "postgresql://billing:pw@db.example.com/billing"},
    )

    assert settings.database.backup_interval == 30 * 60
    assert settings.database.backup_keep_daily == 7 * 86400
    assert settings.database.backups == "provider"
    assert settings.jobs.diagnostics_retention == 14 * 86400
    assert settings.secrets.database_url.get_secret_value() == "postgresql://billing:pw@db.example.com/billing"
    assert "BILLING_BACKUP_INTERVAL is deprecated; use DATABASE_BACKUP_INTERVAL instead" in caplog.text
    assert "The secret file billing_database_url is deprecated; rename it to database_url" in caplog.text


def test_billing_settings_keep_their_names(tmp_path):
    settings = load(tmp_path, 'BILLING_PROVIDERS=["google_play"]\n')

    assert settings.billing.providers == ["google_play"]


def test_old_and_new_storage_secret_files_together_are_an_error(tmp_path):
    with pytest.raises(ConfigError, match="remove outsource_storage_secret_key"):
        load(tmp_path, secrets={"outsource_storage_secret_key": "old", "storage_secret_key": "new"})


def test_old_and_new_storage_names_together_are_an_error(tmp_path):
    with pytest.raises(ConfigError, match="remove OUTSOURCE_STORAGE_BUCKET"):
        load(tmp_path, "OUTSOURCE_STORAGE_BUCKET=old\nSTORAGE_BUCKET=new\n")


def test_outsourcing_defaults(tmp_path):
    settings = load(tmp_path)

    assert settings.outsource.provider == "none"
    assert settings.outsource.local_first_max_wait == 30
    assert settings.outsource.max_concurrency == 4
    assert settings.outsource.timeout == 900
    assert settings.outsource.fallback_local is True
    assert settings.outsource.routing == "local_first"
    assert settings.runpod.api_base == "https://api.runpod.ai/v2"
    assert validate_settings(settings, "all") == []


def test_complete_runpod_configuration_is_valid(tmp_path):
    settings = load(tmp_path, RUNPOD_ENV + "OUTSOURCE_LOCAL_FIRST_MAX_WAIT=0s\n", RUNPOD_SECRETS)

    assert validate_settings(settings, "remote") == []
    assert settings.secrets.runpod_api_key.get_secret_value() == "rp-key"
    assert "rp-key" not in repr(settings)


@pytest.mark.parametrize(
    "missing",
    ["RUNPOD_ENDPOINT_ID", "STORAGE_ENDPOINT", "STORAGE_BUCKET", *RUNPOD_SECRETS],
)
def test_runpod_requirements(tmp_path, missing):
    env = "".join(line + "\n" for line in RUNPOD_ENV.splitlines() if not line.startswith(missing))
    secrets = {name: value for name, value in RUNPOD_SECRETS.items() if name != missing}

    problems = validate_settings(load(tmp_path, env, secrets), "remote")

    assert len(problems) == 1
    assert missing in problems[0]
    assert validate_settings(load(tmp_path, env, secrets), "api") == problems


def test_runpod_settings_not_needed_by_gpu_worker(tmp_path):
    assert validate_settings(load(tmp_path, "OUTSOURCE_PROVIDER=runpod\n"), "worker") == []


def test_runpod_secrets_cannot_come_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNPOD_API_KEY", "leaked")

    settings = load(tmp_path, RUNPOD_ENV + "STORAGE_SECRET_KEY=leaked\n")

    assert settings.secrets.runpod_api_key is None
    assert settings.secrets.storage_secret_key is None


def test_old_max_wait_name_is_supported_as_a_deprecated_alias(tmp_path, caplog):
    with caplog.at_level("WARNING"):
        settings = load(tmp_path, "OUTSOURCE_MAX_WAIT=0s\n")

    assert settings.outsource.local_first_max_wait == 0
    assert "OUTSOURCE_LOCAL_FIRST_MAX_WAIT" in caplog.text


@pytest.mark.parametrize(
    "line",
    [
        "OUTSOURCE_PROVIDER=aws",
        "OUTSOURCE_ROUTING=remote_only",
        "OUTSOURCE_MAX_CONCURRENCY=0",
        "OUTSOURCE_TIMEOUT=15",
        "OUTSOURCE_FALLBACK_LOCAL=maybe",
    ],
)
def test_invalid_outsourcing_values(tmp_path, line):
    with pytest.raises(ConfigError, match=line.split("=")[0]):
        load(tmp_path, line + "\n")


def test_result_retention_is_a_duration(tmp_path):
    assert load(tmp_path, "").limits.result_retention == 60 * 60
    assert load(tmp_path, "RESULT_RETENTION=7d\n").limits.result_retention == 7 * 24 * 60 * 60
    with pytest.raises(ConfigError, match="RESULT_RETENTION"):
        load(tmp_path, "RESULT_RETENTION=forever\n")


def test_free_minutes_period_is_a_deprecated_name_of_free_minutes_interval(tmp_path, caplog):
    from app import config

    env = tmp_path / "server.env"
    env.write_text("FREE_MINUTES_PERIOD=7d\n", encoding="utf-8")
    loaded = config.load_settings(env_file=str(env), secrets_dir=None)
    assert loaded.billing.free_minutes_period == "7d"
    assert "FREE_MINUTES_PERIOD is deprecated; use FREE_MINUTES_INTERVAL instead" in caplog.text

    env.write_text("FREE_MINUTES_PERIOD=7d\nFREE_MINUTES_INTERVAL=1d\n", encoding="utf-8")
    with pytest.raises(config.ConfigError, match="both set"):
        config.load_settings(env_file=str(env), secrets_dir=None)


def test_cpu_file_takes_the_gpus_from_the_worker_alone():
    import yaml

    class Loader(yaml.SafeLoader):
        pass

    # Docker Compose's !reset tag, which resets what docker-compose.yml set.
    Loader.add_constructor("!reset", lambda loader, node: ("reset", loader.construct_scalar(node)))
    main = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    cpu = yaml.load((ROOT / config.CPU_COMPOSE_FILE).read_text(encoding="utf-8"), Loader=Loader)

    assert main["services"]["worker"]["gpus"] == "all"
    assert cpu == {"services": {"worker": {"gpus": ("reset", "null")}}}
    assert [name for name, service in main["services"].items() if "gpus" in service] == ["worker"]




def test_processor_warnings(tmp_path):
    env = tmp_path / ".env"

    def warnings(*lines):
        env.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
        return config.processor_warnings([str(env)])

    cpu_files = ("COMPOSE_FILE=docker-compose.yml:docker-compose.cpu.yml", "COMPOSE_PATH_SEPARATOR=:")
    assert warnings() == []
    assert warnings("WORKER_PROCESSOR=gpu") == []
    assert warnings("WORKER_PROCESSOR=cpu", *cpu_files) == []
    assert "lacks docker-compose.cpu.yml" in warnings("WORKER_PROCESSOR=cpu")[0]
    assert "names docker-compose.cpu.yml" in warnings("WORKER_PROCESSOR=gpu", *cpu_files)[0]
    assert "neither gpu nor cpu" in warnings("WORKER_PROCESSOR=tpu")[0]

def test_an_unreadable_stripe_folder_is_named(tmp_path, monkeypatch):
    secrets = tmp_path / "secrets"
    (secrets / config.STRIPE_SECRETS).mkdir(parents=True)
    real = config.os.access
    monkeypatch.setattr(config.os, "access", lambda path, mode: False if str(path).endswith(config.STRIPE_SECRETS) else real(path, mode))

    with pytest.raises(config.ConfigError) as error:
        config.load_settings(None, str(secrets))

    [problem] = error.value.problems
    assert "secrets" in problem and "stripe cannot be read by the services" in problem and "chmod 755" in problem

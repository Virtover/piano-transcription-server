import re
from pathlib import Path

import pytest
import yaml

from app import config

ROOT = Path(__file__).resolve().parent.parent
SERVICE_DOCKERFILES = ["Dockerfile.api", "Dockerfile.worker"]
# Video sites change often; an old yt-dlp stops working.
UNPINNED = {"yt-dlp", "yt-dlp-ejs"}


def requirement_lines(name):
    for line in (ROOT / name).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith(("#", "-r")):
            yield line


@pytest.mark.parametrize("name", ["requirements.api.txt", "requirements.worker.txt", "requirements.runpod.txt", "requirements.test.txt"])
def test_requirements_are_pinned(name):
    unpinned = [
        line for line in requirement_lines(name)
        if "==" not in line and re.split(r"[\[<>=]", line)[0] not in UNPINNED
    ]
    assert unpinned == []


@pytest.mark.parametrize("dockerfile", SERVICE_DOCKERFILES)
def test_services_do_not_run_as_root(dockerfile):
    text = (ROOT / dockerfile).read_text(encoding="utf-8")

    assert f"useradd --uid {config.CONTAINER_UID}" in text
    assert "chown app:app /data /billing" in text
    # USER comes after everything that needs root.
    assert text.rstrip().splitlines()[-3] == "USER app"


@pytest.mark.parametrize("dockerfile", SERVICE_DOCKERFILES)
def test_deno_is_pinned_and_checked(dockerfile):
    text = (ROOT / dockerfile).read_text(encoding="utf-8")

    assert "releases/latest" not in text
    assert re.search(r"ARG DENO_VERSION=\d+\.\d+\.\d+", text)
    assert re.search(r"ARG DENO_SHA256=[0-9a-f]{64}", text)
    assert re.search(r"ARG DENO_DL_SHA256=[0-9a-f]{64}", text)
    assert '/build/fetch.py --sha256 "$DENO_SHA256" --sha256 "$DENO_DL_SHA256" --out /tmp/deno.zip' in text
    # From GitHub, else Deno's own download server, which builds each release
    # again: a checksum each, both published, and only these files are kept.
    for source in ("https://github.com/denoland/deno/releases/download/v${DENO_VERSION}/",
                   "https://dl.deno.land/release/v${DENO_VERSION}/"):
        assert source + "deno-x86_64-unknown-linux-gnu.zip" in text


def test_deno_is_the_same_in_both_images():
    versions = {
        tuple(re.search(rf"ARG {name}=(\S+)", (ROOT / dockerfile).read_text(encoding="utf-8")).group(1)
              for name in ("DENO_VERSION", "DENO_SHA256", "DENO_DL_SHA256"))
        for dockerfile in SERVICE_DOCKERFILES
    }
    assert len(versions) == 1


def test_runpod_torch_is_pinned():
    assert re.search(r"torch==[\d.]+ torchaudio==[\d.]+", (ROOT / "Dockerfile.runpod").read_text(encoding="utf-8"))


def test_images_with_transkun_can_compile_its_dependencies():
    # ncls, a transkun dependency, is built from source.
    for name in ("Dockerfile.worker", "Dockerfile.runpod"):
        dockerfile = (ROOT / name).read_text(encoding="utf-8")
        assert "build-essential" in dockerfile and "python3-dev" in dockerfile, name


def test_legacy_worker_build_matches_the_compose_switch():
    import yaml

    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    dockerfile = (ROOT / "Dockerfile.worker").read_text(encoding="utf-8")

    assert compose["services"]["worker"]["build"]["args"]["GPU_BUILD"] == "${WORKER_GPU_BUILD:-current}"
    assert "ARG GPU_BUILD=current" in dockerfile
    assert "FROM base-${GPU_BUILD}" in dockerfile
    for build in ("current", "legacy"):
        assert f"AS base-{build}\n" in dockerfile
    # The legacy build checks that torch still includes Pascal GPUs.
    assert "{'sm_60', 'sm_61'} & set(flags.split())" in dockerfile


def test_api_bind_address_is_configurable():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    assert '"${API_BIND_ADDRESS:-0.0.0.0}:8000:8000"' in compose


def test_postgres_data_location_defaults_to_its_own_folder():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    # Separate from the backups in billing-data/backups.
    assert "- ${POSTGRES_DATA_LOCATION:-./billing-data/postgres}:/var/lib/postgresql/data" in compose


def test_postgres_data_volume_is_declared():
    # POSTGRES_DATA_LOCATION=postgres_data names it; Compose rejects an
    # undeclared volume.
    import yaml

    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))

    assert "postgres_data" in compose["volumes"]


def compose_services():
    import yaml

    return yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]


@pytest.mark.parametrize("service", ["worker", "remote-worker", "cleanup"])
def test_only_the_api_mounts_billing_data(service):
    # The workers process untrusted media; they reach billing through
    # PostgreSQL and need neither the backups nor the cluster files.
    services = compose_services()

    assert "./billing-data:/billing" in services["api"]["volumes"]
    assert not any("billing-data" in volume for volume in services[service].get("volumes", []))


@pytest.mark.parametrize("service", ["api", "worker", "remote-worker", "cleanup"])
def test_services_start_after_their_folders_are_prepared(service):
    assert compose_services()[service]["depends_on"]["prepare"] == {"condition": "service_completed_successfully"}


def test_prepare_runs_as_root_without_a_network_or_secrets():
    prepare = compose_services()["prepare"]

    assert prepare["user"] == "root"
    assert prepare["network_mode"] == "none"
    assert sorted(prepare["volumes"]) == ["./billing-data:/billing", "data:/data"]
    assert prepare["restart"] == "no"


def test_no_service_can_gain_privileges():
    for name, service in compose_services().items():
        assert "no-new-privileges:true" in service["security_opt"], name


@pytest.mark.parametrize("service", ["api", "worker", "remote-worker", "cleanup", "admin", "cloudflared"])
def test_services_have_no_capabilities(service):
    service = compose_services()[service]

    assert service["cap_drop"] == ["ALL"]
    assert "cap_add" not in service


@pytest.mark.parametrize("service", ["redis", "postgres", "storage"])
def test_data_services_keep_only_the_capabilities_to_switch_user(service):
    hub = yaml.safe_load((ROOT / "docker-compose.hub.yml").read_text(encoding="utf-8"))["services"]
    service = hub[service] if service == "storage" else compose_services()[service]

    assert service["cap_drop"] == ["ALL"]
    assert sorted(service["cap_add"]) == ["CHOWN", "DAC_OVERRIDE", "FOWNER", "SETGID", "SETUID"]


def test_a_new_database_has_data_checksums():
    assert "--data-checksums" in compose_services()["postgres"]["environment"]["POSTGRES_INITDB_ARGS"]


def test_prepare_keeps_only_the_capabilities_to_change_owners():
    prepare = compose_services()["prepare"]

    assert prepare["cap_drop"] == ["ALL"]
    assert sorted(prepare["cap_add"]) == ["CHOWN", "DAC_OVERRIDE", "FOWNER", "FSETID"]


@pytest.mark.parametrize("service", ["worker", "remote-worker"])
def test_workers_cannot_read_the_tunnel_token(service):
    # They download and decode untrusted media; with the token, anyone can
    # run a connector of the tunnel and receive the API's traffic.
    volumes = compose_services()[service]["volumes"]
    folder = "/run/secrets/" + Path(config.TUNNEL_TOKEN_FILE).parent.as_posix()

    assert "./secrets:/run/secrets:ro" in volumes
    assert {"type": "tmpfs", "target": folder} in volumes


def test_cleanup_cannot_write_outside_its_data():
    cleanup = compose_services()["cleanup"]

    assert cleanup["read_only"] is True
    assert [volume for volume in cleanup["volumes"] if not volume.endswith(":ro")] == ["data:/data"]


def test_every_service_rotates_its_logs():
    for name, service in compose_services().items():
        assert service["logging"]["driver"] == "json-file", name
        assert service["logging"]["options"]["max-size"], name


# --- Writable directories ---------------------------------------------------

@pytest.fixture
def directories(default_settings, tmp_path):
    default_settings.service.data_dir = str(tmp_path / "data")
    default_settings.database.path = str(tmp_path / "billing" / "billing.sqlite3")
    default_settings.database.backup_dir = str(tmp_path / "billing" / "backups")
    for directory in ("data", "billing", "billing/backups"):
        (tmp_path / directory).mkdir()
    return default_settings


def test_writable_directories_pass(directories):
    assert config.unwritable_directories(directories, "api") == []


def test_root_owned_volume_explains_the_fix(directories, monkeypatch):
    data_dir = directories.service.data_dir
    monkeypatch.setattr(config.os, "access", lambda path, mode: path != data_dir)

    [problem] = config.unwritable_directories(directories, "api")

    assert problem.startswith(f"{data_dir} is not writable")
    assert config.OWNERSHIP_FIX in problem


@pytest.mark.parametrize(
    ("role", "checked"),
    [("api", {"data", "billing", "backups"}), ("worker", {"data", "billing"}), ("cleanup", {"data"})],
)
def test_each_role_checks_only_what_it_writes(directories, monkeypatch, role, checked):
    seen = set()

    def access(path, mode):
        seen.add(Path(path).name)
        return True

    monkeypatch.setattr(config.os, "access", access)
    config.unwritable_directories(directories, role)

    assert seen == checked


def test_missing_directories_are_created_later_not_reported(default_settings, tmp_path):
    default_settings.service.data_dir = str(tmp_path / "not-yet")

    assert config.unwritable_directories(default_settings, "cleanup") == []


def test_startup_fails_on_unwritable_directories(directories, monkeypatch):
    monkeypatch.setattr(config, "settings", directories)
    monkeypatch.setattr(config.os, "access", lambda path, mode: False)

    with pytest.raises(config.ConfigError, match="not writable"):
        config.ensure_valid("cleanup")


def test_worker_runs_a_supported_python_from_a_virtual_environment():
    # yt-dlp runs on untrusted media and drops Python versions past their end
    # of life: Ubuntu 24.04's Python 3.12, in a venv first on PATH (PEP 668).
    dockerfile = (ROOT / "Dockerfile.worker").read_text(encoding="utf-8")

    bases = re.findall(r"^FROM nvidia/cuda:\S+-base-(ubuntu[\d.]+) AS base-", dockerfile, re.MULTILINE)
    assert bases == ["ubuntu24.04", "ubuntu24.04"]
    assert "ENV VIRTUAL_ENV=/opt/venv PATH=/opt/venv/bin:$PATH" in dockerfile
    assert '/usr/bin/python3 -m venv "$VIRTUAL_ENV"' in dockerfile
    assert "--break-system-packages" not in dockerfile
    # The build checks Python's version and pkg_resources, and prints yt-dlp's.
    assert "sys.version_info >= (3, 12)" in dockerfile
    assert "pkg_resources.resource_filename('transkun', 'pretrained/2.0.pt')" in dockerfile
    assert "yt-dlp $(yt-dlp --version)" in dockerfile


def test_worker_setuptools_still_has_pkg_resources():
    # transkun imports pkg_resources, which setuptools 81 removed; the venv has
    # no Ubuntu python3-setuptools to fall back on.
    pins = [line for line in requirement_lines("requirements.worker.txt") if line.startswith("setuptools==")]
    assert len(pins) == 1
    assert tuple(int(part) for part in pins[0].split("==")[1].split(".")[:1]) < (81,)
    dockerfile = (ROOT / "Dockerfile.worker").read_text(encoding="utf-8")
    assert "--upgrade pip wheel $(grep -E '^setuptools==' requirements.worker.txt)" in dockerfile

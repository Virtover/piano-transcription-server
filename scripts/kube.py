"""The server on Kubernetes, from this machine.

    python scripts/kube.py local up       # a test cluster on this PC, everything inside it
    python scripts/kube.py up             # a real cluster: managed Redis, PostgreSQL, bucket
    python scripts/kube.py status         # pods, KEDA, queue, leader, problems
    python scripts/kube.py update         # new images, rolling update
    python scripts/kube.py restart 5m     # as scripts/server.py: announce, build, drain, restart
    python scripts/kube.py admin jobs     # as scripts/admin.py, in an API pod
    python scripts/kube.py down

`local` before a command acts on the test cluster (deploy/kubernetes/local)
instead of the real one (deploy/kubernetes). Also: check (check --online in
the cluster), logs <deployment>, build <tag> (the images alone; the test
cluster's are always tagged local), and config (the component in
deploy/kubernetes/cluster from cluster.env, for kubectl apply -k by hand).

The real cluster's own choices, such as the registry, the GPU nodes, and how
far the workers scale, are in deploy/kubernetes/cluster.env, made from
cluster.env.example; the server's settings stay in server.env.

restart, stop, start, restore, and cancel are scripts/server.py's commands,
and admin runs scripts/admin.py's, both through KubeStack: what they do is
written once, there. stop pauses KEDA and scales the server's deployments to
none, start applies the manifests again, and a restart is a rolling one. The
cluster's Redis is managed, or the test cluster's, which keeps nothing, so a
restart neither saves nor reloads it. restore refuses: the database's
provider keeps its backups.

Needs Python 3, kubectl signed in to the cluster, and docker for the images;
the test cluster is Docker Desktop's Kubernetes, which uses the images built
here, and gets KEDA installed for its scaling. See docs/kubernetes.md.

up and update copy the settings and Secrets themselves, and ask once,
naming the kubectl context, before they change the cluster or push an image.
Secrets are never printed: each is made from files by kubectl --dry-run and
applied from memory. Files only a cluster uses are in secrets/kubernetes,
and the test cluster's generated ones in secrets/kubernetes-local, so the
Compose stack on this machine never reads them.
"""

import argparse
import hashlib
import importlib.util
import ipaddress
import json
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent
MANIFESTS = ROOT / "deploy" / "kubernetes"
# Inside the project's secrets folder: what only a real cluster uses, and the
# test cluster's generated passwords.
CLUSTER_SECRETS = Path("kubernetes")
LOCAL_SECRETS = Path("kubernetes-local")
# KEDA for the test cluster, from its release; a real cluster brings its own.
KEDA_VERSION = "2.16.1"
KEDA_MANIFEST = f"https://github.com/kedacore/keda/releases/download/v{KEDA_VERSION}/keda-{KEDA_VERSION}.yaml"
IMAGES = {"piano-api": "Dockerfile.api", "piano-worker": "Dockerfile.worker"}
# The test cluster's images keep one tag, the one its committed kustomization
# names: a rebuild replaces the last one instead of keeping it on the disk, and
# its rollout restarts the pods to use it. A real cluster gets a new tag each time.
LOCAL_TAG = "local"
LOCAL_CONTEXTS = ("docker-desktop",)
# The test cluster's own services in deploy/kubernetes/local/services.yaml,
# which stop and restart leave running: its Redis keeps the queue only while
# it runs. A test keeps the list in step.
INFRASTRUCTURE = ("redis", "postgres", "seaweed")
# KEDA keeps a ScaledObject's target at this many replicas while it is set.
KEDA_PAUSED = "autoscaling.keda.sh/paused-replicas"

# The real cluster's choices in cluster.env, and each one's value when it is
# unset: those of base, which the component in ./cluster changes.
CLUSTER_CHOICES = {
    "KUBE_REGISTRY": "",
    "KUBE_GPU_NODE_LABEL": "",
    "KUBE_GPU_NODE_TAINT": "",
    "KUBE_MIN_WORKERS": "1",
    "KUBE_MAX_WORKERS": "4",
    "KUBE_MAX_WAIT": "60s",
    "KUBE_KEDA_NAMESPACE": "keda",
    "KUBE_ADMIN_WEB_MODE": "disabled",
    "KUBE_PRIVATE_EGRESS": "",
}
# KUBE_ADMIN_WEB_MODE's values, as ADMIN_WEB_MODE's, which it sets in settings.env.
ADMIN_WEB_MODES = ("disabled", "read-only", "read-write")
# A label's or taint's key, with an optional prefix such as nvidia.com/, and a label's value.
LABEL_KEY = re.compile(r"(?:[a-z0-9]([-a-z0-9.]*[a-z0-9])?/)?[A-Za-z0-9]([-A-Za-z0-9_.]*[A-Za-z0-9])?")
LABEL_VALUE = re.compile(r"(?:[A-Za-z0-9]([-A-Za-z0-9_.]*[A-Za-z0-9])?)?")
NAMESPACE = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?")
# A registry's host, with an optional port, and path, such as docker.io/me or
# registry.local:5000/team: nothing that could end the line kube.py writes it to.
REGISTRY = re.compile(r"[a-z0-9]([-a-z0-9.]*[a-z0-9])?(:[0-9]+)?(/[a-z0-9]+([._-][a-z0-9]+)*)*")
COMPONENT_HEADER = ("# Written by scripts/kube.py from cluster.env on every up, update, start, restart,\n"
                    "# and config: change cluster.env instead. See docs/kubernetes.md.\n")

# The test cluster's settings over server.env's: its own services, no
# outsourcing, no billing, and no reports to the real error monitor.
LOCAL_SETTINGS = {
    "REDIS_URL": "redis://app@redis:6379/0",
    "STORAGE_ENDPOINT": "http://host.docker.internal:18333",
    "STORAGE_BUCKET": "piano-local",
    "STORAGE_REGION": "us-east-1",
    "OUTSOURCE_PROVIDER": "none",
    "BILLING_PROVIDERS": "[]",
}
LOCAL_UNSET = ("ERROR_REPORT_URL", "OFFSITE_BACKUP_BUCKET")


def load_script(name: str):
    spec = importlib.util.spec_from_file_location(f"{name}_script", Path(__file__).with_name(f"{name}.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SETUP_SCRIPT = load_script("setup")
Console, Style, EnvFile = SETUP_SCRIPT.Console, SETUP_SCRIPT.Style, SETUP_SCRIPT.EnvFile
# The scripts whose commands kube.py runs on a cluster.
SERVER_SCRIPT = SETUP_SCRIPT.SERVER_SCRIPT
ADMIN_SCRIPT = load_script("admin")


@dataclass(frozen=True)
class SecretFile:
    """A file a Secret holds: its key there, its place in the secrets folder,
    and whether the deployment needs it."""

    key: str
    path: Path
    needed: bool = False
    description: str = ""
    # Any random value works.
    generated: bool = False


# The real cluster's Secrets. piano-secrets is mounted at /run/secrets in the
# API and workers, as ./secrets is with Compose: SecretSettings in
# app/config.py, which a test compares. Off-site backups' keys are left out:
# Kubernetes leaves backups to the database's provider.
CLUSTER_SECRET_FILES: dict[str, list[SecretFile]] = {
    "piano-secrets": [
        SecretFile("database_url", CLUSTER_SECRETS / "database_url", needed=True,
                   description="the managed PostgreSQL's URL, with its password and sslmode=verify-full"),
        SecretFile("storage_access_key", Path("storage_access_key"), needed=True,
                   description="the bucket's access key ID"),
        SecretFile("storage_secret_key", Path("storage_secret_key"), needed=True,
                   description="the bucket's secret access key"),
        SecretFile("metrics_token", Path("metrics_token"), needed=True,
                   description="the token KEDA reads /metrics with", generated=True),
        SecretFile("google_play_service_account.json", Path("google_play_service_account.json")),
        SecretFile("youtube_cookies.txt", Path("youtube_cookies.txt")),
        SecretFile("runpod_api_key", Path("runpod_api_key")),
        SecretFile("runpod_read_api_key", Path("runpod_read_api_key")),
        SecretFile("server_password", Path("server_password")),
        SecretFile("error_report_token", Path("error_report_token")),
        SecretFile("redis_ca.crt", CLUSTER_SECRETS / "redis_ca.crt"),
        SecretFile("postgres_ca.crt", CLUSTER_SECRETS / "postgres_ca.crt"),
    ],
    "piano-redis": [
        SecretFile("app", CLUSTER_SECRETS / "redis_app_password", needed=True,
                   description="the password of the managed Redis's user app"),
    ],
    # Only the API's, as ./secrets/stripe is with Compose; read if there is one.
    "piano-stripe": [
        SecretFile("stripe_api_key", Path("stripe") / "stripe_api_key"),
        SecretFile("stripe_webhook_secret", Path("stripe") / "stripe_webhook_secret"),
    ],
    "piano-cloudflare": [
        SecretFile("tunnel_token", Path("cloudflare") / "tunnel_token", needed=True,
                   description="the Cloudflare Tunnel's token"),
    ],
}
# Only with the admin web page's component.
ADMIN_SECRET_FILES = [
    SecretFile("redis_url", CLUSTER_SECRETS / "admin_redis_url", needed=True,
               description="rediss://admin-read-only@<host>:<port>/0, or admin-read-write"),
    SecretFile("redis_password", CLUSTER_SECRETS / "admin_redis_password", needed=True,
               description="the password of that Redis user"),
    SecretFile("database_url", CLUSTER_SECRETS / "admin_database_url", needed=True,
               description="the URL of its PostgreSQL role, with password and TLS options"),
]
# The test cluster's, all generated: services/*.yaml in deploy/kubernetes/local read them.
LOCAL_SECRET_FILES: dict[str, list[SecretFile]] = {
    "piano-secrets": [
        SecretFile("database_url", LOCAL_SECRETS / "database_url", needed=True),
        SecretFile("storage_access_key", LOCAL_SECRETS / "storage_access_key", needed=True),
        SecretFile("storage_secret_key", LOCAL_SECRETS / "storage_secret_key", needed=True),
        SecretFile("metrics_token", LOCAL_SECRETS / "metrics_token", needed=True),
    ],
    "piano-redis": [
        SecretFile("app", LOCAL_SECRETS / "redis_app_password", needed=True),
        SecretFile("users.acl", LOCAL_SECRETS / "users.acl", needed=True),
    ],
    "piano-postgres": [SecretFile("password", LOCAL_SECRETS / "postgres_password", needed=True)],
    "piano-seaweed": [SecretFile("s3.json", LOCAL_SECRETS / "s3.json", needed=True)],
}


# --- The two clusters ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Target:
    """The real cluster or the test cluster on this PC: their manifests."""

    local: bool
    manifests: Path

    @property
    def name(self) -> str:
        return "the test cluster on this PC" if self.local else "the cluster"

    @property
    def kustomization(self) -> Path:
        return self.manifests / "kustomization.yaml"

    @property
    def settings(self) -> Path:
        return self.manifests / "settings.env"

    @property
    def choices(self) -> Path:
        """cluster.env, the real cluster's own choices."""
        return self.manifests / "cluster.env"

    @property
    def component(self) -> Path:
        """What scripts/kube.py writes from cluster.env."""
        return self.manifests / "cluster" / "kustomization.yaml"

    def text(self) -> str:
        return self.kustomization.read_text(encoding="utf-8")

    def namespace(self) -> str:
        match = re.search(r"^namespace:\s*(\S+)", self.text(), re.M)
        return match.group(1) if match else "default"

    def admin_web_mode(self) -> str:
        """KUBE_ADMIN_WEB_MODE in cluster.env: disabled without the file, and
        always on the test cluster."""
        if self.local or not self.choices.exists():
            return "disabled"
        return (EnvFile(self.choices).get("KUBE_ADMIN_WEB_MODE") or "disabled").strip()

    def admin_component(self) -> bool:
        return self.admin_web_mode() in ("read-only", "read-write")

    def secret_files(self) -> dict[str, list[SecretFile]]:
        if self.local:
            return LOCAL_SECRET_FILES
        files = dict(CLUSTER_SECRET_FILES)
        if self.admin_component():
            files["piano-admin-web"] = ADMIN_SECRET_FILES
        return files

    def images(self) -> dict[str, tuple[str, str]]:
        """Each image's name and tag, as the kustomization sets them; the tag
        is empty where a digest pins it."""
        found = {}
        for name, entry in image_entries(self.text().splitlines()).items():
            if name in IMAGES:
                fields = {field: value for field, (_, value) in entry.items()}
                found[name] = (image_repository(name, fields.get("newName", "")), fields.get("newTag", ""))
        return found

    def registry(self) -> str | None:
        """Where the real cluster's images are pushed; None for the test
        cluster, whose images stay on this machine."""
        if self.local:
            return None
        repository = self.images().get("piano-api", ("",))[0]
        return repository.rsplit("/", 1)[0] if "/" in repository else None


CLUSTER = Target(local=False, manifests=MANIFESTS)
LOCAL = Target(local=True, manifests=MANIFESTS / "local")


IMAGE_FIELD = re.compile(r"^(\s*(?:-\s+)?)(name|newName|newTag|digest):\s*(.*?)\s*$")


def image_entries(lines: list[str]) -> dict[str, dict[str, tuple[int, str]]]:
    """The entries of the kustomization's images list, by name: each field's
    line and value, in whatever order they were written, as by hand."""
    entries, entry, inside = {}, None, False
    for index, line in enumerate(lines):
        if re.match(r"images:\s*(#.*)?$", line):
            inside = True
            continue
        bare = line.strip()
        if not inside or not bare or bare.startswith("#"):
            continue
        if not line[0].isspace() and not line.startswith("-"):
            break
        match = IMAGE_FIELD.match(line)
        if bare.startswith("-"):
            entry = {}
        if match and entry is not None:
            value = re.sub(r"\s+#.*$", "", match.group(3)).strip("\"'")
            entry[match.group(2)] = (index, value)
            if match.group(2) == "name":
                entries[value] = entry
    return entries


def set_images(text: str, registry: str | None, tag: str) -> str:
    """A kustomization with the images at tag, in registry when one is given.
    A digest goes: it would win over the tag."""
    lines = text.splitlines()
    for name in IMAGES:
        entry = image_entries(lines).get(name)
        if entry is None:
            raise SystemExit(f"The kustomization has no image {name} to change")
        if "digest" in entry:
            del lines[entry["digest"][0]]
            entry = image_entries(lines)[name]
        # The column of the entry's fields, after "- " where the name has it.
        indent = " " * len(IMAGE_FIELD.match(lines[entry["name"][0]]).group(1))
        repository = image_repository(name, entry.get("newName", (0, ""))[1]).rsplit("/", 1)[-1]
        image = f"{registry.rstrip('/')}/{repository}" if registry else repository
        for field, value in (("newName", image), ("newTag", f'"{tag}"')):
            if field in entry:
                # With its own "- " where the entry starts with it.
                line = entry[field][0]
                lines[line] = f"{IMAGE_FIELD.match(lines[line]).group(1)}{field}: {value}"
            else:
                lines.insert(max(line for line, _ in entry.values()) + 1, f"{indent}{field}: {value}")
            entry = image_entries(lines)[name]
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


def image_repository(name: str, new_name: str) -> str:
    """The image an entry names; without newName, the one its Dockerfile is
    built as, such as piano-transcription-api for piano-api."""
    return new_name or name.replace("piano-", "piano-transcription-", 1)


def cluster_component(choices: dict[str, str | None]) -> str:
    """The component in ./cluster from cluster.env's choices: base's GPU
    workers kept to the GPU nodes, their scaling, and the namespace whose KEDA
    may read /metrics. ValueError says which choice is not valid."""
    value = {name: (choices.get(name) or default).strip() for name, default in CLUSTER_CHOICES.items()}

    def count(name: str, least: int) -> int:
        try:
            number = int(value[name])
        except ValueError:
            number = least - 1
        if number < least:
            raise ValueError(f"{name} must be a whole number, {least} or more, not {value[name]!r}")
        return number

    fewest, most = count("KUBE_MIN_WORKERS", 0), count("KUBE_MAX_WORKERS", 1)
    if fewest > most:
        raise ValueError(f"KUBE_MIN_WORKERS ({fewest}) is more than KUBE_MAX_WORKERS ({most})")
    try:
        wait = SERVER_SCRIPT.parse_duration(value["KUBE_MAX_WAIT"])
    except argparse.ArgumentTypeError as error:
        raise ValueError(f"KUBE_MAX_WAIT: {error}") from None
    if wait < 1:
        raise ValueError("KUBE_MAX_WAIT must be 1s or more")
    namespace = value["KUBE_KEDA_NAMESPACE"]
    if not NAMESPACE.fullmatch(namespace):
        raise ValueError(f"KUBE_KEDA_NAMESPACE is not a namespace's name: {namespace!r}")
    if value["KUBE_ADMIN_WEB_MODE"] not in ADMIN_WEB_MODES:
        raise ValueError(f"KUBE_ADMIN_WEB_MODE must be one of {', '.join(ADMIN_WEB_MODES)}, "
                         f"not {value['KUBE_ADMIN_WEB_MODE']!r}")
    if value["KUBE_REGISTRY"] and not valid_registry(value["KUBE_REGISTRY"]):
        raise ValueError(f"KUBE_REGISTRY is not a registry such as docker.io/<user>: {value['KUBE_REGISTRY']!r}")
    private = []
    for text in filter(None, (part.strip() for part in value["KUBE_PRIVATE_EGRESS"].split(","))):
        try:
            network = ipaddress.ip_network(text, strict=False)
        except ValueError:
            raise ValueError(f"KUBE_PRIVATE_EGRESS must be addresses or ranges, such as 192.168.1.20/32, "
                             f"separated by commas, not {text!r}") from None
        if network.prefixlen == 0:
            raise ValueError("KUBE_PRIVATE_EGRESS cannot open every address: name the services' own")
        private.append(str(network))

    placement = []
    if label := value["KUBE_GPU_NODE_LABEL"]:
        key, equals, label_value = label.partition("=")
        if not equals or not LABEL_KEY.fullmatch(key) or not LABEL_VALUE.fullmatch(label_value):
            raise ValueError("KUBE_GPU_NODE_LABEL must be name=value, such as nvidia.com/gpu.present=true, "
                             f"not {label!r}")
        placement.append(("nodeSelector", {key: label_value}))
    if taint := value["KUBE_GPU_NODE_TAINT"]:
        if not LABEL_KEY.fullmatch(taint):
            raise ValueError(f"KUBE_GPU_NODE_TAINT must be a taint's key, such as nvidia.com/gpu, not {taint!r}")
        # Any effect of that key.
        placement.append(("tolerations", [{"key": taint, "operator": "Exists"}]))

    patches = [
        {"target": {"kind": "ScaledObject", "name": "worker"}, "patch": json.dumps([
            {"op": "replace", "path": "/spec/minReplicaCount", "value": fewest},
            {"op": "replace", "path": "/spec/maxReplicaCount", "value": most},
            {"op": "replace", "path": "/spec/triggers/1/metadata/targetValue", "value": str(round(wait))},
        ])},
        {"target": {"kind": "NetworkPolicy", "name": "api"}, "patch": json.dumps([
            {"op": "replace", "path": "/spec/ingress/1/from/0/namespaceSelector/matchLabels/"
                                      "kubernetes.io~1metadata.name", "value": namespace},
        ])},
    ]
    if private:
        patches.append({"target": {"kind": "NetworkPolicy", "name": "egress"}, "patch": json.dumps([
            {"op": "add", "path": "/spec/egress/-", "value": {"to": [{"ipBlock": {"cidr": network}}
                                                                     for network in private]}},
        ])})
    if placement:
        patches.append({"target": {"kind": "Deployment", "name": "worker"}, "patch": json.dumps([
            {"op": "add", "path": f"/spec/template/spec/{field}", "value": setting} for field, setting in placement
        ])})
    # JSON is YAML too, and needs no YAML library on this machine.
    component = {"apiVersion": "kustomize.config.k8s.io/v1alpha1", "kind": "Component", "patches": patches}
    if value["KUBE_ADMIN_WEB_MODE"] != "disabled":
        component["components"] = ["../components/admin-web"]
    return COMPONENT_HEADER + json.dumps(component, indent=2) + "\n"


def valid_registry(registry: str) -> bool:
    return bool(REGISTRY.fullmatch(registry))


def redis_users(password: str, users_acl: Path) -> str:
    """The Redis users of redis/users.acl that the services need, with the
    password as its SHA-256 hash, as redis/start.sh gives them to Compose."""
    digest = hashlib.sha256(password.encode()).hexdigest()
    lines = [line for line in users_acl.read_text(encoding="utf-8").splitlines()
             if line.startswith(("user default ", "user app "))]
    return "\n".join(line.replace("#{app}", f"#{digest}") for line in lines) + "\n"


def seaweed_config(access_key: str, secret_key: str) -> str:
    """SeaweedFS's S3 users: one, with the storage keys."""
    return json.dumps({"identities": [{
        "name": "server",
        "credentials": [{"accessKey": access_key, "secretKey": secret_key}],
        "actions": ["Admin", "Read", "Write", "List"],
    }]})


# --- kubectl and docker --------------------------------------------------------------------------

def run(command: list[str], input: str | None = None, capture: bool = True, stdin=None) -> subprocess.CompletedProcess:
    if stdin is not None:
        return subprocess.run(command, cwd=ROOT, stdin=stdin, capture_output=capture)
    return subprocess.run(command, cwd=ROOT, input=input, capture_output=capture, text=True)


@dataclass
class Kube:
    target: Target = CLUSTER
    console: Console = field(default_factory=Console)
    run: Callable[..., subprocess.CompletedProcess] = run
    root: Path = ROOT
    clock: Callable[[], str] = lambda: time.strftime("%Y%m%d-%H%M%S")
    sleep: Callable[[float], None] = time.sleep

    @property
    def style(self) -> Style:
        return self.console.style

    def path(self, file: SecretFile) -> Path:
        return self.root / "secrets" / file.path

    def kubectl(self, *arguments: str, input: str | None = None, capture: bool = True, stdin=None
                ) -> subprocess.CompletedProcess:
        options = {"stdin": stdin} if stdin is not None else {}
        return self.run(["kubectl", "-n", self.target.namespace(), *arguments], input=input, capture=capture, **options)

    @property
    def stack(self) -> "KubeStack":
        """This target as server.py's and admin.py's commands see it."""
        return KubeStack(self)

    @property
    def script(self) -> str:
        return f"python scripts/kube.py{' local' if self.target.local else ''}"

    def context(self) -> str | None:
        result = self.run(["kubectl", "config", "current-context"])
        return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else None

    def get_json(self, *arguments: str) -> dict | None:
        result = self.kubectl("get", *arguments, "-o", "json")
        if result.returncode != 0 or not result.stdout.strip():
            return None
        return json.loads(result.stdout)

    def fail(self, message: str) -> int:
        self.console.say(self.style(message, "red"))
        return 1

    def right_context(self) -> str | None:
        """The kubectl context, if it fits the target: Docker Desktop's for
        the test cluster, anything else for a real one."""
        context = self.context()
        if context is None:
            self.fail("kubectl has no context: sign in to the cluster first.")
            return None
        if self.target.local and context not in LOCAL_CONTEXTS:
            self.fail(f"The test cluster runs on Docker Desktop's Kubernetes, but kubectl uses {context}. "
                      "Turn Kubernetes on in Docker Desktop, then: kubectl config use-context docker-desktop")
            return None
        if not self.target.local and context in LOCAL_CONTEXTS:
            self.fail(f"kubectl uses {context}, this PC's Kubernetes: for a test there, run "
                      "python scripts/kube.py local up; for a real cluster, choose its context first.")
            return None
        return context

    # --- Settings and secret files on this machine -------------------------------------------------

    def write_settings(self) -> bool:
        """settings.env: the server's settings, from server.env; with the test
        cluster's services, or the managed Redis's address."""
        settings_path = self.target.settings
        if not settings_path.exists():
            source = self.root / "server.env"
            shutil.copyfile(source if source.exists() else self.root / "server.env.example", settings_path)
        settings = EnvFile(settings_path)
        if self.target.local:
            for name, value in LOCAL_SETTINGS.items():
                settings.set(name, value)
            for name in LOCAL_UNSET:
                settings.unset(name)
        else:
            url = settings.get("REDIS_URL")
            while not url or not url.startswith(("redis://", "rediss://")) or "@redis:" in url:
                url = self.console.ask("The managed Redis's URL, with the services' user "
                                       "(rediss://app@<host>:<port>/0): ").strip()
            settings.set("REDIS_URL", url)
            # With Compose it is in .env, which a copy of server.env lacks.
            if self.target.admin_component():
                settings.set("ADMIN_WEB_MODE", self.target.admin_web_mode())
            else:
                settings.unset("ADMIN_WEB_MODE")
        settings.save()
        return True

    def cluster_choices(self) -> EnvFile:
        """cluster.env, made from its example on the first use."""
        path = self.target.choices
        if not path.exists():
            shutil.copyfile(self.target.manifests / "cluster.env.example", path)
        return EnvFile(path)

    def write_component(self) -> bool:
        """The component in ./cluster, from cluster.env. The test cluster's
        choices are in its own kustomization instead."""
        if self.target.local:
            return True
        choices = self.cluster_choices()
        try:
            text = cluster_component({name: choices.get(name) for name in CLUSTER_CHOICES})
        except ValueError as error:
            return not self.fail(f"{self.target.choices.relative_to(self.root).as_posix()}: {error}")
        self.target.component.parent.mkdir(exist_ok=True)
        if not self.target.component.exists() or self.target.component.read_text(encoding="utf-8") != text:
            self.target.component.write_text(text, encoding="utf-8")
        return True

    def write_local_secret_files(self) -> None:
        """The test cluster's passwords, random, made once and kept: its
        database keeps its password from one up to the next."""
        local = self.root / "secrets" / LOCAL_SECRETS

        def made(name: str) -> str:
            path = local / name
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(secrets.token_hex(24), encoding="utf-8")
            return path.read_text(encoding="utf-8").strip()

        postgres, redis = made("postgres_password"), made("redis_app_password")
        access, secret = made("storage_access_key"), made("storage_secret_key")
        made("metrics_token")
        (local / "database_url").write_text(f"postgresql://billing:{postgres}@postgres:5432/billing", encoding="utf-8")
        (local / "users.acl").write_text(redis_users(redis, self.root / "redis" / "users.acl"), encoding="utf-8")
        (local / "s3.json").write_text(seaweed_config(access, secret), encoding="utf-8")

    def ensure_secret_files(self) -> bool:
        """Every file a Secret needs: generated for the test cluster; for a
        real one, asked for when missing, hidden, or generated where any
        value works."""
        if self.target.local:
            self.write_local_secret_files()
            return True
        style, missing = self.style, []
        for name, files in self.target.secret_files().items():
            # Keys the cluster already has, as in a Secret made by hand, need no file here.
            in_cluster = None
            for file in files:
                path = self.path(file)
                if not file.needed or (path.is_file() and path.stat().st_size):
                    continue
                if in_cluster is None:
                    in_cluster = self.secret_keys(name)
                if file.key in in_cluster:
                    continue
                relative = path.relative_to(self.root).as_posix()
                self.console.say(f"{style(relative, 'bold')}  {style(file.description, 'dim')}")
                if file.generated and self.console.yes("  Missing. Generate a random one?"):
                    value = secrets.token_urlsafe(32)
                else:
                    value = self.console.ask_hidden("  Missing. Paste it (hidden; Enter to stop): ").strip()
                if not value:
                    missing.append(relative)
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(value, encoding="utf-8")
        if missing:
            self.fail(f"Still missing: {', '.join(missing)}.")
            self.console.wrap("python scripts/setup.py object_storage writes the storage keys, and tunnel the "
                              "tunnel's token.", "", "dim")
            return False
        return True

    # --- The cluster -----------------------------------------------------------------------------------

    def secret_keys(self, name: str) -> set[str]:
        """The keys a Secret has in the cluster, without its values."""
        result = self.kubectl("get", "secret", name, "-o", "go-template={{range $key, $_ := .data}}{{$key}} {{end}}")
        return set(result.stdout.split()) if result.returncode == 0 else set()

    def apply_secrets(self) -> bool:
        """Create or update every Secret from its files. Its JSON holds the
        values, so it goes from memory to kubectl and is never shown. On a
        real cluster, keys without a file here keep their value in the
        cluster: a Secret made by hand loses nothing."""
        for name, files in self.target.secret_files().items():
            present = [file for file in files if self.path(file).is_file()]
            if not present:
                continue
            made = self.kubectl("create", "secret", "generic", name,
                                *[f"--from-file={file.key}={self.path(file)}" for file in present],
                                "--dry-run=client", "-o", "json")
            kept = []
            if made.returncode == 0 and not self.target.local:
                secret = json.loads(made.stdout)
                current = (self.get_json("secret", name) or {}).get("data") or {}
                kept = sorted(set(current) - set(secret.get("data") or {}))
                secret["data"] = {**{key: current[key] for key in kept}, **(secret.get("data") or {})}
                made.stdout = json.dumps(secret)
            applied = self.kubectl("apply", "-f", "-", input=made.stdout) if made.returncode == 0 else made
            if applied.returncode != 0:
                return not self.fail(f"The Secret {name} could not be applied: {applied.stderr.strip()}")
            also = f"; kept from the cluster: {', '.join(kept)}" if kept else ""
            self.console.say(f"  {self.style('Secret', 'dim')} {name}: {', '.join(file.key for file in present)}{also}")
        return True

    def image_registry(self) -> str | None:
        """Where the images go: None for the test cluster, which uses this
        machine's. KUBE_REGISTRY in cluster.env, else the kustomization's, as
        set by hand; asked for when neither names one, and kept in cluster.env."""
        if self.target.local:
            return None
        choices = self.cluster_choices()
        registry = (choices.get("KUBE_REGISTRY") or "").strip().rstrip("/") or self.target.registry()
        if registry is None or "example.com" in registry:
            registry = self.console.ask("Registry to push the images to, such as docker.io/<user>: ").strip().rstrip("/")
            if not registry:
                raise RuntimeError("No registry: the cluster cannot pull the images.")
        if not valid_registry(registry):
            raise RuntimeError(f"{registry!r} is not a registry such as docker.io/<user>.")
        if choices.get("KUBE_REGISTRY") != registry:
            choices.set("KUBE_REGISTRY", registry)
            choices.save()
        return registry

    def build_images(self, tag: str, registry: str | None = None) -> bool:
        if self.target.local:
            tag = LOCAL_TAG
        # Before building and pushing, not after: the tag goes in these entries.
        missing = [name for name in IMAGES if name not in self.target.images()]
        if missing:
            return not self.fail(f"{self.target.kustomization.relative_to(self.root).as_posix()} names no image "
                                 f"{', '.join(missing)} under images: put back its entry, with name: and newName:.")
        if registry is None:
            try:
                registry = self.image_registry()
            except RuntimeError as error:
                return not self.fail(str(error))
        names = {name: f"{registry + '/' if registry else ''}{repository.rsplit('/', 1)[-1]}:{tag}"
                 for name, (repository, _) in self.target.images().items()}
        for name, image in names.items():
            self.console.say(f"  Building {self.style(image, 'bold')}")
            if self.run(["docker", "build", "-f", IMAGES[name], "-t", image, "."], capture=False).returncode != 0:
                return not self.fail(f"The build of {image} failed.")
        if registry:
            for image in names.values():
                if self.run(["docker", "push", image], capture=False).returncode != 0:
                    return not self.fail(f"Pushing {image} failed: is docker signed in to the registry?")
        # Unchanged for the test cluster, whose committed file names its tag.
        images = set_images(self.target.text(), registry, tag)
        if images != self.target.text():
            self.target.kustomization.write_text(images, encoding="utf-8")
        return True

    def roll_out(self, restart: bool = False) -> bool:
        """Apply the manifests, which also brings back what stop scaled
        down, and wait for every deployment; with restart, replace the
        server's pods even where nothing changed."""
        if not self.write_component():
            return False
        if self.run(["kubectl", "apply", "-k", str(self.target.manifests)], capture=False).returncode != 0:
            return not self.fail("kubectl apply failed.")
        # Fails harmlessly where KEDA or the annotation is missing.
        self.kubectl("annotate", "scaledobject", "--all", f"{KEDA_PAUSED}-")
        if restart:
            server = [f"deploy/{name}" for name in self.server_deployments()]
            if server and self.kubectl("rollout", "restart", *server, capture=False).returncode != 0:
                return not self.fail("kubectl rollout restart failed.")
        deployments = self.get_json("deployments") or {"items": []}
        for item in deployments["items"]:
            name = item["metadata"]["name"]
            if self.kubectl("rollout", "status", f"deploy/{name}", "--timeout=15m", capture=False).returncode != 0:
                return not self.fail(f"{name} did not become ready: python scripts/kube.py "
                                     f"{'local ' if self.target.local else ''}logs {name}")
        return True

    def server_deployments(self) -> list[str]:
        """The server's deployments, without the test cluster's own services."""
        items = (self.get_json("deployments") or {"items": []})["items"]
        return [item["metadata"]["name"] for item in items if item["metadata"]["name"] not in INFRASTRUCTURE]

    def scale_down(self) -> int:
        """Pause KEDA at none, then scale the server's deployments to none.
        roll_out brings both back."""
        self.kubectl("annotate", "scaledobject", "--all", f"{KEDA_PAUSED}=0", "--overwrite")
        server = [f"deploy/{name}" for name in self.server_deployments()]
        if not server:
            return 0
        return self.kubectl("scale", *server, "--replicas=0", capture=False).returncode

    def keda_installed(self) -> bool:
        return self.run(["kubectl", "get", "crd", "scaledobjects.keda.sh"]).returncode == 0

    def install_keda(self) -> bool:
        """KEDA for the test cluster's scaling, from its release."""
        self.console.say(f"  Installing KEDA {KEDA_VERSION}")
        if self.run(["kubectl", "apply", "--server-side", "-f", KEDA_MANIFEST], capture=False).returncode != 0:
            return not self.fail("KEDA could not be installed.")
        waited = self.run(["kubectl", "-n", "keda", "rollout", "status", "deploy/keda-operator", "--timeout=5m"],
                          capture=False)
        return waited.returncode == 0 or not self.fail("KEDA did not start.")

    def closed_ports(self, attempts: int = 15) -> list[str]:
        """The test cluster's LoadBalancer Services that Docker Desktop has not
        opened on this PC after about half a minute, as "name (port)". It
        leaves one pending, without a word, while something else holds the
        port, such as a forward Docker Desktop kept from an earlier cluster."""
        for attempt in range(attempts):
            services = (self.get_json("services") or {"items": []})["items"]
            closed = [f"{item['metadata']['name']} ({item['spec']['ports'][0]['port']})" for item in services
                      if item["spec"].get("type") == "LoadBalancer"
                      and not ((item.get("status") or {}).get("loadBalancer") or {}).get("ingress")]
            if not closed or attempt == attempts - 1:
                return closed
            self.sleep(2)
        return []

    def create_local_bucket(self) -> None:
        code = ("from app.config import settings; from app.outsource.storage import s3_client; "
                "c = s3_client(settings); b = settings.storage.bucket; "
                "b in [x['Name'] for x in c.list_buckets().get('Buckets', [])] or c.create_bucket(Bucket=b)")
        self.stack.exec("api", "python", "-c", code)

    def deploy(self, first: bool) -> int:
        """up and update: settings, secret files, images, Secrets, rollout,
        and the check, with one question before the cluster changes."""
        context = self.right_context()
        if context is None:
            return 1
        style = self.style
        action = "Deploy the server to" if first else "Update the server in"
        self.console.heading(f"{action} {self.target.name}")
        self.console.say(f"  kubectl context {style(context, 'bold')}, namespace {style(self.target.namespace(), 'bold')}")
        if not self.target.local:
            self.console.wrap("Before this: the managed Redis, PostgreSQL, and bucket that python -m app.config "
                              "requirements lists, the GPU nodes, and KEDA; see docs/kubernetes.md.", "  ", "dim")
        if not self.write_settings() or not self.write_component() or not self.ensure_secret_files():
            return 1
        pushes = "" if self.target.local else ", push them"
        keda = self.target.local and not self.keda_installed()
        also = f", install KEDA {KEDA_VERSION} for the scaling" if keda else ""
        if not self.console.yes(f"Build the images{pushes}{also}, copy the settings and Secrets, and apply, "
                                f"in context {context}?", default=False):
            return 1
        if keda and not self.install_keda():
            return 1
        if not self.build_images(self.clock()):
            return 1
        self.run(["kubectl", "create", "namespace", self.target.namespace()])
        # The test cluster's tag stays the same, so only a restart brings its new images.
        if not self.apply_secrets() or not self.roll_out(restart=self.target.local):
            return 1
        if self.target.local:
            # The pods reach the storage, and a browser the API, through this PC's ports.
            closed = self.closed_ports()
            if closed:
                self.fail(f"Docker Desktop did not open {', '.join(closed)} on this PC: another program holds "
                          "the port, or Docker Desktop kept it for a cluster that is gone.")
                self.console.wrap("Stop the program that uses it, or restart Docker Desktop, then run "
                                  f"{self.script} up again. To see what holds a port: netstat -ano, and look "
                                  "for the port's LISTENING line.", "", "dim")
                return 1
            self.create_local_bucket()
        result = self.check()
        if self.target.local:
            self.console.say(style("The API answers on http://localhost:8080.", "green", "bold"))
        return result

    def down(self) -> int:
        context = self.right_context()
        if context is None:
            return 1
        namespace = self.target.namespace()
        self.console.wrap(f"This deletes the namespace {namespace} in context {context}, with every pod and "
                          "Secret in it" + (", and the test cluster's database." if self.target.local else
                                            ". The managed Redis, PostgreSQL, and bucket are not touched."), "")
        if self.target.local:
            if not self.console.yes("Delete it?", default=False):
                return 1
        elif self.console.ask(f"Type {namespace} to delete it: ").strip() != namespace:
            return 1
        # Kubernetes empties a namespace in the background, retrying with longer
        # waits; without a word, the wait looks like a hang.
        self.console.say(self.style(f"  Deleting {namespace}: Kubernetes removes everything in it first, which "
                                    "can take several minutes.", "dim"))
        return self.run(["kubectl", "delete", "namespace", namespace, "--wait=true"], capture=False).returncode

    # --- Status ------------------------------------------------------------------------------------------

    def status(self) -> int:
        context = self.right_context()
        if context is None:
            return 1
        say, style = self.console.say, self.style
        # Not capitalize(), which would write "this pc".
        title = self.target.name[:1].upper() + self.target.name[1:]
        say(f"{style(title, 'bold')}: context {style(context, 'cyan')}, "
            f"namespace {style(self.target.namespace(), 'cyan')}")
        deployments = (self.get_json("deployments") or {"items": []})["items"]
        say("")
        say(style("Deployments", "bold"))
        if not deployments:
            say(style(f"  none: python scripts/kube.py {'local ' if self.target.local else ''}up deploys them", "yellow"))
            return 0
        for item in deployments:
            wanted = item["spec"].get("replicas", 0)
            ready = item.get("status", {}).get("readyReplicas", 0)
            image = item["spec"]["template"]["spec"]["containers"][0]["image"]
            state = style(f"{ready}/{wanted} ready", "green" if ready == wanted else "yellow")
            say(f"  {item['metadata']['name']:15} {state}  {style(image, 'dim')}")

        scaled = self.get_json("hpa", "keda-hpa-worker")
        # While stop has paused KEDA, its autoscaler's figures are left over.
        annotations = ((self.get_json("scaledobject", "worker") or {}).get("metadata") or {}).get("annotations") or {}
        say("")
        if KEDA_PAUSED in annotations:
            say(f"{style('Scaling', 'bold')}  KEDA: paused at {annotations[KEDA_PAUSED]} workers while the server "
                f"is stopped; {self.script} start resumes it")
        elif scaled is None:
            say(f"{style('Scaling', 'bold')}  {style('no KEDA scaler for the workers: is KEDA installed?', 'yellow')}")
        else:
            current = scaled.get("status", {}).get("currentReplicas", 0)
            desired = scaled.get("status", {}).get("desiredReplicas", 0)
            say(f"{style('Scaling', 'bold')}  KEDA: {current} workers, wants {desired}, "
                f"{scaled['spec'].get('minReplicas', 1)} to {scaled['spec'].get('maxReplicas')}")

        server = self.stack.exec("api", "python", "-m", "app.admin", "status", "--json")
        if server.returncode == 0:
            state = json.loads(server.stdout)
            say("")
            say(f"{style('Leader', 'bold')}   {state.get('api_leader') or style('none', 'yellow')}")
            worker = state.get("local_worker")
            say(f"{style('Workers', 'bold')}  " + (f"{worker['count']}, {worker['capacity']} jobs at once"
                                                   if worker else style("no heartbeat", "yellow")))
            waits = []
            for backend, queue in state.get("waiting", {}).items():
                text = f"{backend} {queue['waiting']} waiting"
                if queue["waiting"]:
                    text += f", the oldest {queue['oldest_wait_seconds']:.0f} s"
                waits.append(text)
            say(f"{style('Queue', 'bold')}    {'; '.join(waits)}")
            notice = self.stack.exec("api", "python", "-m", "app.maintenance", "status")
            planned = json.loads(notice.stdout or "null") if notice.returncode == 0 else None
            if planned:
                say(f"{style('Notice', 'bold')}   {planned['message']} (at {planned['at']})")

        self.secrets_status()
        self.problems()
        return 0

    def secrets_status(self) -> None:
        say, style = self.console.say, self.style
        present = {item["metadata"]["name"]: set(item.get("data", {}))
                   for item in (self.get_json("secrets") or {"items": []})["items"]}
        say("")
        say(style("Secrets", "bold") + style("  (names and keys only)", "dim"))
        for name, files in self.target.secret_files().items():
            needed = {file.key for file in files if file.needed}
            lacking = sorted(needed - present.get(name, set()))
            if name not in present:
                say(f"  {style('missing', 'yellow', 'bold')}  {name}")
            elif lacking:
                say(f"  {style('missing keys', 'yellow')}  {name}: {', '.join(lacking)}")
            else:
                say(f"  {style('present', 'green')}  {name}")

    def problems(self) -> None:
        """What the API in the cluster says is wrong, and the features
        Kubernetes needs or cannot run."""
        say, style = self.console.say, self.style
        result = self.stack.config("features", "--json")
        say("")
        say(style("Problems", "bold"))
        if result.returncode != 0:
            say(style("  the API does not answer", "yellow"))
            return
        found = [problem for feature in json.loads(result.stdout) for problem in feature["problems"]]
        check = self.stack.config("check")
        found += [line.strip()[2:] for line in check.stderr.splitlines() if line.strip().startswith("- ")]
        for problem in dict.fromkeys(found):
            self.console.wrap(f"! {problem}", "  ", "red")
        if not found:
            say(style("  none", "green"))

    # --- In the cluster --------------------------------------------------------------------------------

    def check(self) -> int:
        return self.stack.config("check", "--online", capture=False).returncode

    def logs(self, deployment: str, follow: bool) -> int:
        return self.kubectl("logs", f"deploy/{deployment}", "--tail=200", *(["-f"] if follow else []),
                            capture=False).returncode


class KubeStack(SERVER_SCRIPT.Stack):
    """A cluster's namespace as server.py's and admin.py's commands see it,
    through kubectl. A cluster has no one-off containers: those commands run
    in a running pod."""

    cli = "kubectl"

    @property
    def cannot_restore(self) -> str:
        if self.kube.target.local:
            return ("the test cluster's database is its own and keeps nothing worth restoring: it goes with "
                    f"{self.script} down, and up starts it empty")
        return ("the cluster's database belongs to its provider, which keeps its backups: restore "
                "with the provider's own restore; see docs/kubernetes.md")

    def __init__(self, kube: Kube, popen=subprocess.Popen):
        self.kube = kube
        self.root = kube.root
        self.script = kube.script
        self._popen = popen
        self.registry: str | None = None

    def exec(self, service, *command, input=None, stdin=None, capture=True, terminal=False, env=None):
        # Standard input only where it is used, as docker compose exec -T.
        interactive = ["-i"] if terminal or input is not None or stdin is not None or not capture else []
        variables = ["env", *(f"{name}={value}" for name, value in env.items())] if env else []
        return self.kube.kubectl("exec", *interactive, *(["-t"] if terminal else []), f"deploy/{service}", "--",
                                 *variables, *command, input=input, stdin=stdin, capture=capture)

    def one_off(self, service, *command, input=None, capture=True, terminal=False):
        return self.exec(service, *command, input=input, capture=capture, terminal=terminal)

    def prepare_files(self) -> list[str]:
        """The settings and secret files a rollout copies, asked for when
        missing, and where the images go, before anything is announced."""
        if not self.kube.right_context():
            raise RuntimeError("nothing was changed")
        if (not self.kube.write_settings() or not self.kube.write_component()
                or not self.kube.ensure_secret_files()):
            raise RuntimeError("nothing was changed")
        self.registry = self.kube.image_registry()
        return []

    def start_build(self):
        """The images, built and pushed by `kube.py build` while the
        countdown runs; the rollout then uses them."""
        target = ["local"] if self.kube.target.local else []
        registry = ["--registry", self.registry] if self.registry else []
        return self._popen([sys.executable, str(Path(__file__).resolve()), *target, "build", self.kube.clock(),
                            *registry], cwd=self.root)

    def up(self, command: str | None = None, build: bool = True) -> int:
        if command:
            return self.kube.run(shlex.split(command, posix=(sys.platform != "win32")), capture=False).returncode
        return 0 if self.kube.apply_secrets() and self.kube.roll_out(restart=True) else 1

    def stop(self, down: bool) -> int:
        return self.kube.scale_down()

    def logs_command(self, service: str) -> str:
        return f"{self.script} logs {service}"


COMMANDS = ("up", "update", "down", "status", "check", "logs", "build", "config", "admin")
# scripts/server.py's commands, run on the cluster; kube.py's status also
# shows the notice that server.py's status prints.
# Those of a home cluster's Compose hub and nodes are not a Kubernetes cluster's.
COMPOSE_CLUSTER_COMMANDS = ("join", "push-images")
SERVER_COMMANDS = tuple(action for action in SERVER_SCRIPT.actions()
                        if action not in COMMANDS and action not in COMPOSE_CLUSTER_COMMANDS)
# What changes the cluster, so it asks first, naming the kubectl context.
ASKS_FIRST = ("restart", "stop", "start")


def main(arguments: list[str], kube: Kube | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python scripts/kube.py", description=__doc__.split("\n\n")[0])
    parser.add_argument("words", nargs="+", metavar="[local] command",
                        help=f"one of {', '.join(COMMANDS + SERVER_COMMANDS)}; local first for the test cluster "
                             "on this PC")
    parser.add_argument("-f", "--follow", action="store_true", help="with logs: keep following")
    parser.add_argument("--registry", help="with build: where to push the images")
    # admin's and server.py's options are theirs: everything after the
    # command goes to them unparsed.
    local = arguments[:1] == ["local"]
    words = arguments[1:] if local else arguments
    if words and words[0] in SERVER_COMMANDS + ("admin",):
        command, extra = words[0], words[1:]
    else:
        args, rest = parser.parse_known_args(words)
        words = args.words + rest
        if not words or words[0] not in COMMANDS:
            parser.error(f"choose one of {', '.join(COMMANDS + SERVER_COMMANDS)}")
        command, extra = words[0], words[1:]

    if kube is None:
        # config only writes files here.
        if shutil.which("kubectl") is None and command != "config":
            print("kubectl is needed, signed in to the cluster.", file=sys.stderr)
            return 1
        kube = Kube(console=Console(style=Style.for_terminal()))
    kube.target = LOCAL if local else CLUSTER
    if command == "admin":
        return ADMIN_SCRIPT.main(extra, kube.stack, command=f"{kube.script} admin")
    if command in SERVER_COMMANDS:
        if command in ASKS_FIRST and "-h" not in extra and "--help" not in extra:
            context = kube.right_context()
            if context is None or not kube.console.yes(
                    f"{command.capitalize()} the server in {kube.target.name}, context {context}?", default=False):
                return 1
        return SERVER_SCRIPT.main([command, *extra], kube.stack)
    if command == "config":
        if local:
            parser.error("config is the real cluster's: the test cluster's choices are in its kustomization")
        if not kube.write_component():
            return 1
        kube.console.say(f"Wrote {kube.target.component.relative_to(kube.root).as_posix()} from "
                         f"{kube.target.choices.relative_to(kube.root).as_posix()}.")
        return 0
    if command == "build":
        if not extra:
            parser.error("build needs a tag for the images")
        return 0 if kube.build_images(extra[0], args.registry) else 1
    if command in ("up", "update"):
        return kube.deploy(first=command == "up")
    if command == "down":
        return kube.down()
    if command == "status":
        return kube.status()
    if command == "check":
        return kube.check()
    if not extra:
        parser.error("logs needs a deployment: api, worker, remote-worker, cleanup, cloudflared, or admin")
    return kube.logs(extra[0], args.follow)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        print("\nStopped.")
        sys.exit(130)

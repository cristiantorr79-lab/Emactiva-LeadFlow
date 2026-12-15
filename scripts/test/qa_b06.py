"""B06: compare B03 PostgreSQL identities without ever starting a container."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
PROJECT = "lf015_b03_qa_01"
LIVE = "emactiva-leadflow"
SERVICES = ("postgres-bootstrap", "postgres")
PROTECTED = {f"{LIVE}-{s}-1" for s in
             ("postgres", "adapters", "n8n", "crm-mock", "enrichment-mock", "slack-mock")}
KEY = "leadflow_postgres_data"
VOLUME = f"{PROJECT}_{KEY}"
NETWORK = f"{PROJECT}_default"
DATA = "/var/lib/postgresql/data"
IMAGE = "postgres:17.6-bookworm"
# Official index observed for 17.6-bookworm. Never pull or use an unverified local tag.
DIGEST = "postgres@sha256:f3bd19c606e442c3d7bdfa8002e03fe260a1023351e0ea4598032022b68dd6e3"
OWNER = "com.docker.compose.project"
RUN = "org.emactiva.b06.run"
IDENTITY = {"COMPOSE_PROJECT_NAME": PROJECT, "LEADFLOW_COMPOSE_PROJECT": PROJECT}
# Pin the reviewed inputs before interpreting selectors or resolving Compose files.
PINS = {
    "compose.postgres-bootstrap.yaml": "cb8e350576a4e93dcd2f43e014ca2f96eb58b302bd401eb826be248014e612b7",
    "compose.yaml": "6d8971986e48545bbac5cb4d744e489bf38fdc4f0b19463a75ba167d367d5c35",
    "compose.production.yaml": "043bde2f089b208115ad904bcbcdea3141eb5b52b3e9b121115001db7d6f0818",
    "scripts/database/bootstrap_postgres.sh": "35d1fae832223fa03ecf54c73789a3c6a4557498a26d3ffb2a1760955c5b534d",
    "scripts/admin/compose_with_secrets.py": "2b4a62dbb558355b2b31c918f1f2c240108c236e4daa63ab463e93a6d1c437e2",
}


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def selectors(directory):
    sources = {}
    for file, digest in PINS.items():
        data = (ROOT / file).read_bytes()
        require(hashlib.sha256(data).hexdigest() == digest, "unreviewed source")
        sources[file] = data.decode()
        if file.endswith(".yaml"):
            (directory / file).write_bytes(data)
    # Extract only B03's Bash selector, never source the bootstrap.
    shell = sources["scripts/database/bootstrap_postgres.sh"]
    start = shell.index("configure_project() {")
    function = shell[start:shell.index("\n}", start)+2]
    script = ('set -eu\nrepo_root=$1\nfail() { exit 1; }\n' + function +
              '\nconfigure_project\nprintf "%s\\n" "${compose[@]}"')
    bootstrap = subprocess.run(["/bin/bash", "--noprofile", "--norc", "-c", script,
                                "selector", str(directory)], env=IDENTITY, check=True,
                               capture_output=True, text=True).stdout.splitlines()
    # Capture Core argv only. No provider, map, or real runner.
    file = "scripts/admin/compose_with_secrets.py"
    core = {"__file__": str(directory / file), "__name__": "b06_core"}
    exec(compile(sources[file], file, "exec"), core)
    captured = []

    def capture(command, **kwargs):
        captured.extend(command)
        return SimpleNamespace(returncode=0)

    core["run_compose"]("preflight", dict(IDENTITY), capture)
    prefix = ["docker", "compose", "--project-name", PROJECT]
    require(bootstrap == prefix + ["--project-directory", str(directory), "-f",
                                 str(directory / "compose.postgres-bootstrap.yaml")], "bootstrap argv")
    require(captured == prefix + ["-f", str(directory / "compose.yaml"), "-f",
                                  str(directory / "compose.production.yaml"), "config", "-q"], "core argv")
    return (bootstrap[1:], captured[1:-2])


def projection(model, service):
    """Only copy checked identities. Never forward the full model to a mutating command."""
    require(service in SERVICES and model["name"] == PROJECT, "project")
    pg = model["services"][service]
    volume = model["volumes"][KEY]
    network = model["networks"]["default"]
    # Compose may serialize the implicit network with an empty IPAM object.
    allowed_networks = ({"name": NETWORK}, {"name": NETWORK, "ipam": {}})
    require(volume == {"name": VOLUME} and network in allowed_networks, "resource overrides")
    allowed = {"image", "restart", "logging", "environment", "healthcheck", "networks", "volumes"}
    # Compose serializes inherited image defaults as null. Empty strings/lists override them.
    require(set(pg) <= allowed | {"command", "entrypoint"}, "service properties")
    require(pg.get("command") is None and pg.get("entrypoint") is None, "service override")
    require(pg.get("image") == IMAGE, "service image")
    require(LIVE not in json.dumps(pg), "protected project reference")
    require(pg["networks"] == {"default": None}, "network")
    mount, = pg["volumes"]
    require(mount.get("volume", {}) == {} and
            {k: v for k, v in mount.items() if k != "volume"} ==
            {"type": "volume", "source": KEY, "target": DATA}, "mount")
    return f"{model['name']}-{service}-1", network["name"], volume["name"]


def docker(directory):
    env = dict(IDENTITY, PATH="/usr/local/bin:/usr/bin:/bin", HOME=str(directory),
               DOCKER_CONFIG=str(directory), COMPOSE_DISABLE_ENV_FILE="1")
    for file in directory.glob("*.yaml"):
        for key in re.findall(r"\$\{([A-Z0-9_]+):\?", file.read_text()):
            env[key] = "synthetic-b06"

    def call(*args):
        result = subprocess.run(["docker", "--host", "unix:///var/run/docker.sock", *args],
                                cwd=directory, env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=45)
        require(result.returncode == 0, "Docker query or operation failed")
        return result.stdout.strip()

    return call


def label(key):
    return '{{index .Config.Labels "' + key + '"}}'


def snapshot(call):
    fmt = '{{.Name}} {{.Id}} {{.State.Status}} {{.State.Health.Status}} {{.RestartCount}} {{.State.StartedAt}} ' + label(OWNER)
    rows = call("container", "inspect", "--format", fmt, *sorted(PROTECTED)).splitlines()
    fields = [r.split() for r in rows]
    require(len(fields) == 6 and {r[0] for r in fields} == {"/"+n for n in PROTECTED}
            and all(len(r) == 7 and r[2:4] == ["running", "healthy"] and r[-1] == LIVE
                    for r in fields), "protected inventory")
    return sorted(rows)


def vacant(call, kinds=("container", "network", "volume")):
    for kind in kinds:
        args = [kind, "ls"] + (["-a"] if kind == "container" else [])
        fmt = "{{.Names}}" if kind == "container" else "{{.Name}}"
        names = call(*args, "--format", fmt).splitlines()
        require(not any(n.startswith(PROJECT) for n in names), "name collision")
        require(not call(*args, "--filter", f"label={OWNER}={PROJECT}", "-q"), "label collision")


def verify(call, record, token):
    kind, name, identifier = record
    labels = label(OWNER) + " " + label(RUN)
    if kind != "container":
        labels = labels.replace(".Config.Labels", ".Labels")
    fmt = "{{.Name}} " + labels
    expected = f"{name} {PROJECT} {token}"
    if kind != "volume":
        require(re.fullmatch("[0-9a-f]{64}", identifier), "invalid ID")
        fmt += " {{.Id}}"
        expected += " " + identifier
    else:
        require(identifier == name == VOLUME, "volume identity")
        fmt += " {{.Driver}}"
        expected += " local"
    if kind == "container":
        fmt += " {{.State.Status}} {{len .Mounts}} {{range .Mounts}}{{.Type}} {{.Name}} {{.Destination}}{{end}}"
        expected = "/" + expected + f" created 1 volume {VOLUME} {DATA}"
    require(call(kind, "inspect", "--format", fmt, identifier) == expected, "ambiguous ownership")


def reconcile(call, pending, token, log):
    """An unsuccessful inspect is never evidence that a creation failed."""
    kind, name, returned = pending
    args = [kind, "ls"]
    if kind == "container":
        args.append("-a")
    if kind == "volume":
        rows = call(*args, "--format", "{{.Name}}").splitlines()
        matches = [v for v in rows if v == name]
    else:
        field = "{{.Names}}" if kind == "container" else "{{.Name}}"
        rows = call(*args, "--no-trunc", "--format", field + " {{.ID}}").splitlines()
        matches = []
        for row in rows:
            candidate, identifier = row.split()
            if candidate == name:
                matches.append(identifier)
    if not matches and returned is None:
        log("not-observed", pending)
        return None
    require(len(matches) == 1, "missing or ambiguous creation")
    identifier = matches[0]
    require(returned is None or returned == identifier, "creation ID mismatch")
    record = (kind, name, identifier)
    log("candidate", record)
    verify(call, record, token)
    log("reconciled", record)
    return record


def execute(call, routes, log):
    token = secrets.token_hex(16)
    labels = ["--label", f"{OWNER}={PROJECT}", "--label", f"{RUN}={token}"]
    before = snapshot(call)
    log("baseline", before)
    vacant(call)
    plans = [projection(json.loads(call(*route, "config", "--format", "json")), service)
             for route, service in zip(routes, SERVICES, strict=True)]
    image = call("image", "inspect", "--format", "{{.Id}}", DIGEST)
    require(image == call("image", "inspect", "--format", "{{.Id}}", IMAGE), "image mismatch")
    require(re.fullmatch("sha256:[0-9a-f]{64}", image), "local image")
    records = []
    pending = None

    def create(kind, name, *options):
        nonlocal pending
        require(snapshot(call) == before, "protected drift")
        log("intent", [kind, name, token])
        pending = (kind, name, None)
        identifier = call(kind, "create", *options)
        pending = (kind, name, identifier)
        log("returned", pending)
        verify(call, pending, token)
        log("owned", pending)
        records.append(pending)
        pending = None

    def cleanup():
        observed = snapshot(call)
        log("pre-cleanup", observed)
        require(observed == before, "protected drift: manual review")
        if pending is not None:
            log("unverified", pending)
            recovered = reconcile(call, pending, token, log)
            if recovered is not None:
                records.append(recovered)
        # Verify the whole ledger before removing even the first container.
        for record in records:
            verify(call, record, token)
        while records:
            record = records[-1]
            require(snapshot(call) == before, "protected drift during cleanup")
            kind, name, identifier = record
            verify(call, record, token)
            if kind != "container":
                require(not call("container", "ls", "-aq", "--filter", f"{kind}={name}"), "resource in use")
            log("remove-intent", record)
            call(kind, "rm", identifier)
            records.pop()
            log("removed", record)
        vacant(call)
        after = snapshot(call)
        log("final", after)
        require(before == after, "protected drift")

    def finish():
        try:
            cleanup()
        except BaseException as error:
            try:
                log("cleanup-failed", {"error": type(error).__name__,
                                       "remaining": records.copy(), "attempt": pending})
            except Exception:
                pass  # A failed journal must not replace the cleanup exception.
            raise

    vacant(call)
    try:
        create("network", NETWORK, "--internal", *labels, NETWORK)
        vacant(call, ("volume", "container"))
        create("volume", VOLUME, "--driver", "local", *labels, VOLUME)
        for name, network, volume in plans:
            for record in records:
                verify(call, record, token)
            require(network == records[0][1] and volume == records[1][1], "plan drift")
            create("container", name, "--name", name, "--pull=never", *labels,
                   "--network", records[0][2], "--mount", f"type=volume,src={volume},dst={DATA},volume-nocopy",
                   image)
    except BaseException as original:
        try:
            finish()
        except BaseException as secondary:
            # Preserve both tracebacks, with the operational failure outermost.
            raise original from secondary
        raise
    else:
        finish()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--authorized-create-only", choices=[PROJECT], required=True)
    parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        routes = selectors(directory)
        with tempfile.NamedTemporaryFile(mode="w", prefix="b06-", suffix=".jsonl", delete=False) as journal:
            print("journal", journal.name, flush=True)

            def log(event, data):
                print(json.dumps([event, data]), file=journal, flush=True)
                os.fsync(journal.fileno())

            execute(docker(directory), routes, log)
            print("B06 create-only PASS")

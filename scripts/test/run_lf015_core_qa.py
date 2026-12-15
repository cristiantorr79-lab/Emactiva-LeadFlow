#!/usr/bin/env python3
"""One-shot isolated LF015 gateway-to-core QA runner."""
from __future__ import annotations

import argparse, json, os, re, shutil, socket, ssl, subprocess, tempfile, time, urllib.request, uuid
from urllib.error import HTTPError
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CORE_PROJECT, BRIDGE_PROJECT, GATEWAY_PROJECT = "lf015-core-qa", "lf015-core-qa-bridge", "lf015-core-qa-gateway"
CORE_FILES = [ROOT / "compose.yaml", ROOT / "compose.core-qa.yaml"]
BRIDGE_FILES = [ROOT / "compose.web-bridge.yaml", ROOT / "compose.web-bridge-local-integration.yaml"]
GATEWAY_FILES = [ROOT / "compose.web-gateway.local.yaml"]

class GateError(RuntimeError): pass

def safe_diagnostic(output: str) -> str:
    rules = (
        (r"Required environment variable|Missing environment variable", "configuration_missing"),
        (r"role synchronization failed", "role_sync_failed"),
        (r"Could not determine PostgreSQL role topology", "role_topology_failed"),
        (r"Migration failed", "migration_failed"),
        (r"Could not inspect the migration ledger", "migration_ledger_failed"),
        (r"n8n did not become ready", "n8n_health_failed"),
        (r"Could not create protected temporary credential file", "n8n_credential_file_failed"),
        (r"dependency failed|dependency.*unhealthy", "compose_dependency_failed"),
        (r"port is already allocated|address already in use", "compose_port_collision"),
        (r"invalid mount config|bind source path does not exist|mount denied", "compose_mount_failed"),
        (r"pull access denied|unable to get image|no such image", "compose_image_missing"),
        (r"Could not start n8n", "n8n_start_failed"),
        (r"Credential import failed", "n8n_credential_import_failed"),
        (r"Workflow import failed", "n8n_workflow_import_failed"),
        (r"Workflow activation failed", "n8n_workflow_publish_failed"),
        (r"Published LeadFlow webhook did not become ready", "n8n_webhook_failed"),
        (r"not recognized|not found|No such file", "dependency_missing"),
    )
    for pattern, code in rules:
        if re.search(pattern, output, re.IGNORECASE): return code
    return "command_error"

def run(args, env, *, capture=False, input_text=None, check=True, timeout=None):
    result = subprocess.run(args, cwd=ROOT, env=env, text=True, input=input_text, timeout=timeout,
                            stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
                            stderr=subprocess.PIPE if capture else subprocess.DEVNULL)
    if check and result.returncode:
        raise GateError(f"command_failed:{Path(args[0]).name}:{result.returncode}")
    return result

def run_checked(phase, operation, args, env):
    result=run(args,env,capture=True,check=False)
    if result.returncode:
        diagnostic=safe_diagnostic((result.stdout or "")+"\n"+(result.stderr or ""))
        raise GateError(f"{phase}:{operation}:exit_{result.returncode}:{diagnostic}")
    return result

def compose(project, files, *args):
    cmd = ["docker", "compose", "--project-name", project]
    for item in files: cmd += ["-f", str(item)]
    return cmd + list(args)

def owned_storage(kind, env):
    names=run(["docker",kind,"ls","--format","{{.Name}}"],env,capture=True,check=False).stdout.split()
    return [name for name in names if name.startswith(("lf015-core-qa", "lf015_core_qa"))]

def sanitized_core_state(env):
    result=run(["docker","ps","-a","--filter",f"label=com.docker.compose.project={CORE_PROJECT}","--format",'{{.Label "com.docker.compose.service"}}={{.State}}/{{.Status}}'],env,capture=True,check=False)
    return ",".join(sorted(line.strip() for line in result.stdout.splitlines() if line.strip())) or "none"

def synthetic_settings(temp):
    return {
        "POSTGRES_DB":"leadflow_core_qa", "POSTGRES_BOOTSTRAP_USER":"lf015_bootstrap", "POSTGRES_BOOTSTRAP_PASSWORD":"synthetic-bootstrap-0000000000000001",
        "POSTGRES_MIGRATOR_USER":"lf015_migrator", "POSTGRES_MIGRATOR_PASSWORD":"synthetic-migrator-0000000000000002", "POSTGRES_APP_USER":"lf015_app", "POSTGRES_APP_PASSWORD":"synthetic-app-00000000000000000003",
        "POSTGRES_ROLE_SYNC_USER":"lf015_bootstrap", "APP_ENV":"development", "CRM_PROVIDER":"mock", "ENRICHMENT_PROVIDER":"mock", "N8N_ENCRYPTION_KEY":"synthetic-n8n-key-0000000000000000000001", "RETRY_DELAY_FIRST_SECONDS":"1", "RETRY_DELAY_SECOND_SECONDS":"1",
        "LEADFLOW_WEBHOOK_KEY":"synthetic-webhook-key-00000000000000000001", "LEADFLOW_ALLOWED_SOURCES":"emactiva_web", "LEADFLOW_ALLOWED_INTERESTS":"automatizacion", "DSR_SUBJECT_KEY":"synthetic-dsr-key-0000000000000000000001",
        "RECOVERY_CONTEXT_KEY":"synthetic-recovery-key-000000000000000001", "ADAPTER_SERVICE_KEY":"synthetic-adapter-key-0000000000000000001", "DSR_ADAPTER_SERVICE_KEY":"synthetic-dsr-adapter-000000000000000001",
        "ADAPTER_ALLOWED_OPERATIONS":"crm.process,crm.update_enrichment,crm.record_interaction,crm.reconcile_interaction,enrichment.enrich,alert.send,crm.capabilities", "LF015_CORE_QA_NETWORK":"lf015_core_qa_internal", "LEADFLOW_N8N_LOCAL_DIR":str(temp / "n8n"), "LEADFLOW_N8N_PROBE_MODE":"container",
        "WEB_BRIDGE_ENV":"qa", "WEB_BRIDGE_PUBLIC_PATH":"/lead", "WEB_BRIDGE_UPSTREAM_URL":"http://n8n:5678/webhook/leadflow", "WEB_BRIDGE_SOURCE":"emactiva_web", "WEB_BRIDGE_EVENT_ID_KEY":"synthetic-event-key-0000000000000000000001",
        "WEB_BRIDGE_ALLOWED_ORIGINS":"https://form.example.invalid", "WEB_BRIDGE_ABUSE_CONTROL":"external", "WEB_BRIDGE_ABUSE_TOKEN":"synthetic-abuse-key-0000000000000000000001", "WEB_BRIDGE_TURNSTILE_MODE":"siteverify",
        "WEB_BRIDGE_TURNSTILE_SECRET_KEY":"synthetic-turnstile-key-000000000000000001", "WEB_BRIDGE_TURNSTILE_HOSTNAMES":"form.example.invalid", "WEB_BRIDGE_TURNSTILE_ACTION":"lead_submit", "WEB_BRIDGE_UPSTREAM_NETWORK":"lf015_core_qa_internal",
        "WEB_GATEWAY_BIND_ADDRESS":"127.0.0.1", "WEB_GATEWAY_HTTPS_PORT":"18447", "WEB_GATEWAY_HOST":"localhost", "WEB_GATEWAY_PUBLIC_PATH":"/lead", "WEB_GATEWAY_ALLOWED_ORIGINS":"https://form.example.invalid", "WEB_GATEWAY_UPSTREAM_URL":"http://web-bridge:8080/lead",
        "WEB_GATEWAY_MAX_BODY_BYTES":"16384", "WEB_GATEWAY_REQUEST_TIMEOUT_SECONDS":"5", "WEB_GATEWAY_UPSTREAM_TIMEOUT_SECONDS":"15", "WEB_GATEWAY_RATE_REQUESTS":"4", "WEB_GATEWAY_RATE_WINDOW_SECONDS":"30", "WEB_GATEWAY_RATE_MAX_KEYS":"100", "COMPOSE_PROFILES":"web-bridge,web-gateway-local",
    }

def main() -> int:
    env = os.environ.copy(); temp = Path(tempfile.mkdtemp(prefix="lf015-core-qa-")); ca = temp / "root.crt"
    synthetic = synthetic_settings(temp)
    env.update(synthetic); env["COMPOSE_PROJECT_NAME"]=CORE_PROJECT; env["COMPOSE_FILE"]=os.pathsep.join(map(str,CORE_FILES)); (temp / "n8n").mkdir()
    main_before = sorted(run(["docker","ps","--filter","label=com.docker.compose.project=emactiva-leadflow","--format","{{.ID}}"],env,capture=True).stdout.split())
    failed = None; owned = False
    try:
        if len(main_before) != 6: raise GateError("main_inventory")
        existing=[]
        for project in (CORE_PROJECT,BRIDGE_PROJECT,GATEWAY_PROJECT):
            existing += run(["docker","ps","-a","--filter",f"label=com.docker.compose.project={project}","--format","{{.ID}}"],env,capture=True).stdout.split()
        existing += owned_storage("network",env)+owned_storage("volume",env)
        if existing: raise GateError("preflight:ownership:qa_resources_preexist")
        for port in (18447,):
            with socket.socket() as probe:
                try: probe.bind(("127.0.0.1",port))
                except OSError as exc: raise GateError("loopback_port_collision") from exc
        for project, files in ((CORE_PROJECT,CORE_FILES),(BRIDGE_PROJECT,BRIDGE_FILES),(GATEWAY_PROJECT,GATEWAY_FILES)):
            run_checked("preflight","compose_config",compose(project,files,"config","--quiet"),env)
        config=json.loads(run(compose(CORE_PROJECT,CORE_FILES,"config","--format","json"),env,capture=True).stdout)
        adapter=config["services"]["adapters"]["environment"]
        if adapter.get("CRM_PROVIDER")!="mock" or adapter.get("ENRICHMENT_PROVIDER")!="mock" or not config["networks"]["default"].get("internal"): raise GateError("unsafe_core_config")
        owned=True
        run_checked("core_start","compose_up",compose(CORE_PROJECT,CORE_FILES,"up","-d","--no-build","postgres","crm-mock","enrichment-mock","slack-mock","adapters"),env)
        run_checked("database","apply_migrations",["pwsh","-NoProfile","-File",str(ROOT/"scripts/database/apply_migrations.ps1")],env)
        run_checked("n8n","provision",["pwsh","-NoProfile","-File",str(ROOT/"scripts/n8n/provision_n8n.ps1")],env)
        run_checked("bridge","compose_up",compose(BRIDGE_PROJECT,BRIDGE_FILES,"up","-d","--no-build","siteverify-mock","web-bridge"),env)
        run_checked("gateway","compose_up",compose(GATEWAY_PROJECT,GATEWAY_FILES,"up","-d","--no-build"),env)
        time.sleep(4)
        caddy=run(compose(GATEWAY_PROJECT,GATEWAY_FILES,"ps","-q","caddy"),env,capture=True).stdout.strip()
        run(["docker","cp",f"{caddy}:/data/caddy/pki/authorities/local/root.crt",str(ca)],env)
        context=ssl.create_default_context(cafile=str(ca))
        def submit(sid, message):
            body=json.dumps({"nombre":"Synthetic","apellido":"QA","email":"lead@example.invalid","negocio":"QA","telefono":"+56900000000","interes":"automatizacion","mensaje":message},separators=(",",":")).encode()
            req=urllib.request.Request("https://localhost:18447/lead",body,method="POST",headers={"Content-Type":"application/json","Origin":"https://form.example.invalid","X-LeadFlow-Submission-Id":sid,"X-Turnstile-Token":"synthetic-token"})
            try:
                with urllib.request.urlopen(req,context=context,timeout=20) as response: return response.status
            except HTTPError as error:
                error.read()
                return error.code
        def configure_crm_apply_failure():
            code="import urllib.request;d=b'{\"mode\":\"http_502\",\"operation\":\"update_enrichment\",\"failures\":3}';r=urllib.request.Request('http://127.0.0.1:8080/control/failure',data=d,method='POST',headers={'Content-Type':'application/json'});print(urllib.request.urlopen(r,timeout=3).status)"
            result=run(compose(CORE_PROJECT,CORE_FILES,"exec","-T","crm-mock","python","-c",code),env,capture=True)
            if result.stdout.strip()!="200": raise GateError("crm_failure_fixture")
        def psql_scalar(sql, user=None):
            return run(compose(CORE_PROJECT,CORE_FILES,"exec","-T","postgres","psql","-X","-Atq","-U",user or synthetic["POSTGRES_APP_USER"],"-d",synthetic["POSTGRES_DB"],"-c",sql),env,capture=True).stdout.strip()
        first=str(uuid.uuid4()); second=str(uuid.uuid4())
        statuses=[submit(first,"Synthetic first"),submit(second,"Synthetic second"),submit(first,"Synthetic first")]
        configure_crm_apply_failure()
        statuses.append(submit(str(uuid.uuid4()),"Synthetic apply failure"))
        state_sql=("SELECT count(*) FILTER (WHERE e.status='success')||'|'"
                   "||count(*) FILTER (WHERE e.status='success' AND e.enrichment_status='success')||'|'"
                   "||count(*) FILTER (WHERE e.interaction_status='confirmed')||'|'"
                   "||count(*) FILTER (WHERE e.status='duplicate')||'|'"
                   "||count(*) FILTER (WHERE e.status='failed' AND e.stage='enrichment' AND e.enrichment_status='failed')||'|'"
                   "||count(*) FILTER (WHERE e.status IN ('processing','retrying'))||'|'"
                   "||count(c.execution_id) FILTER (WHERE e.status='success')||'|'"
                   "||count(*)||'|'||count(DISTINCT e.idempotency_key)||'|'||count(DISTINCT e.lead_identifier) "
                   "FROM leadflow.executions e LEFT JOIN leadflow.recovery_contexts c USING(execution_id);")
        deadline=time.monotonic()+20; db=""
        while time.monotonic()<deadline:
            db=psql_scalar(state_sql,synthetic["POSTGRES_BOOTSTRAP_USER"])
            if re.fullmatch(r"\d+(\|\d+){9}",db) and db.split("|")[5]=="0" and sum(map(int,(db.split("|")[0],db.split("|")[3],db.split("|")[4])))==4: break
            time.sleep(1)
        stats=json.loads(run(compose(CORE_PROJECT,CORE_FILES,"exec","-T","crm-mock","python","-c","import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8080/stats').read().decode())"),env,capture=True).stdout)
        if stats.get("contacts")!=1 or stats.get("interactions")!=3 or db!="2|2|3|1|1|0|0|4|3|1" or statuses[:3]!=[202,202,202] or statuses[3]!=503:
            safe_db=db if re.fullmatch(r"\d+(\|\d+){9}",db) else "invalid"
            detail=psql_scalar("SELECT coalesce(string_agg(status||':'||stage||':'||coalesce(error_code,'none'),',' ORDER BY status,stage),'none') FROM leadflow.executions;")
            safe_detail=detail if re.fullmatch(r"[a-z0-9_:-]+(,[a-z0-9_:-]+)*",detail) else "invalid"
            raise GateError(f"terminal_state_mismatch:http_{'-'.join(map(str,statuses))}:db_{safe_db}:states_{safe_detail}:crm_{stats.get('contacts')}-{stats.get('interactions')}")
        print(f"core_qa status=PASS http={','.join(map(str,statuses))} db=success_2|enriched_2|interaction_3|failed_apply_1|duplicate_1|pending_0|contexts_0 crm=1|3 idempotency=PASS external_effects=0")
    except Exception as exc:
        failed = str(exc) if isinstance(exc,GateError) else "unexpected_failure"
        print(f"core_qa status=FAIL phase={failed}")
        if owned: print(f"core_qa services={sanitized_core_state(env)}")
    finally:
        if owned:
            for project,files in ((GATEWAY_PROJECT,GATEWAY_FILES),(BRIDGE_PROJECT,BRIDGE_FILES),(CORE_PROJECT,CORE_FILES)):
                run(compose(project,files,"down","--volumes","--remove-orphans"),env,check=False)
        shutil.rmtree(temp,ignore_errors=True)
        main_after=sorted(run(["docker","ps","--filter","label=com.docker.compose.project=emactiva-leadflow","--format","{{.ID}}"],env,capture=True,check=False).stdout.split())
        leftovers=[]
        for project in (CORE_PROJECT,BRIDGE_PROJECT,GATEWAY_PROJECT):
            leftovers += run(["docker","ps","-a","--filter",f"label=com.docker.compose.project={project}","--format","{{.ID}}"],env,capture=True,check=False).stdout.split()
        leftovers += owned_storage("network",env)+owned_storage("volume",env)
        cleanup=not leftovers and not temp.exists()
        print(f"core_qa cleanup={'PASS' if cleanup else 'FAIL'} main_unchanged={'PASS' if main_before==main_after else 'FAIL'}")
        if not cleanup or main_before!=main_after: failed=failed or "cleanup_failed"
    return 1 if failed else 0


# P04 uses only the Core files and synthetic settings. No gateway, bridge or host HTTP.
P04 = "lf015_p04_qa_01"
NET = P04 + "_internal"
SERVICES = ("postgres", "crm-mock", "enrichment-mock", "slack-mock", "adapters", "n8n")
VOLUMES = {"leadflow_postgres_data": "/var/lib/postgresql/data", "leadflow_n8n_data": "/home/node/.n8n"}
OWNER = "com.docker.compose.project"
RUN_ID = "org.emactiva.p04.run"


def guard(condition, reason):
    if not condition:
        raise GateError(reason)


def alert_settings(temp, token):
    settings = synthetic_settings(temp)
    env = {k: v for k, v in settings.items() if not k.startswith(("WEB_", "COMPOSE_"))}
    env.update(PATH="/usr/local/bin:/usr/bin:/bin", HOME=str(temp), DOCKER_CONFIG=str(temp),
               DOCKER_HOST="unix:///var/run/docker.sock", COMPOSE_DISABLE_ENV_FILE="1",
               COMPOSE_PROJECT_NAME=P04, LF015_CORE_QA_NETWORK=NET, LEADFLOW_ALLOWED_SOURCES="website",
               RETRY_MAX_ATTEMPTS="1")
    # A temporary Compose override supplies caps and per-run ownership without editing manifests.
    overlay = temp / "limits.yaml"
    lines = ["services:"]
    for service in SERVICES:
        lines += [f"  {service}:", f"    labels: {{{RUN_ID}: '{token}'}}",
                  "    cpus: 0.5", "    pids_limit: 128",
                  "    mem_limit: " + ("1g" if service == "n8n" else "256m"),
                  "    pull_policy: never",
                  '    environment: {HTTP_PROXY: "", HTTPS_PROXY: "", http_proxy: "", https_proxy: "", NO_PROXY: "*", no_proxy: "*"}']
        if service == "n8n":
            lines += ["    volumes: !override", "      - leadflow_n8n_data:/home/node/.n8n"]
    lines += ["networks:", "  default:", f"    labels: {{{RUN_ID}: '{token}'}}", "volumes:"]
    for key in VOLUMES:
        lines += [f"  {key}:", f"    labels: {{{RUN_ID}: '{token}'}}"]
    overlay.write_text("\n".join(lines)+"\n")
    return env, [*CORE_FILES, overlay]


def validate_alert_model(model, token):
    guard(model["name"] == P04 and set(model["services"]) == set(SERVICES), "service_scope")
    guard(set(model["networks"]) == {"default"} and set(model["volumes"]) == set(VOLUMES), "storage_scope")
    network = model["networks"]["default"]
    guard(network.get("internal") is True and not network.get("ipam"), "network")
    for spec, name in [(network, NET)] + [(model["volumes"][k], P04+"_"+k) for k in VOLUMES]:
        permitted = {"name", "labels", "internal", "ipam"} if name == NET else {"name", "labels"}
        guard(spec["name"] == name and spec["labels"][RUN_ID] == token and
              set(spec) <= permitted, "storage_identity")
    services = model["services"]
    images = {"postgres": "postgres:17.6-bookworm", "n8n": "n8nio/n8n:2.28.6",
              "adapters": "leadflow-adapters:python-3.14.3"}
    for name, service in services.items():
        guard(service["image"] == images.get(name, "leadflow-mock:python-3.14.3")
              and service.get("command") is None and service.get("entrypoint") is None, "image")
        if name.endswith("-mock"):
            guard(service["environment"]["MOCK_KIND"] == name.removesuffix("-mock"), "mock_kind")
        guard(service["labels"][RUN_ID] == token and service["networks"] == {"default": None}
              and service.get("restart") == "no" and service["pull_policy"] == "never"
              and not any(service.get(k) for k in ("ports", "profiles", "container_name", "network_mode",
                            "privileged", "devices", "cap_add", "extra_hosts", "volumes_from", "secrets",
                            "configs", "pid", "ipc", "links", "external_links")), "unsafe_service")
        guard(float(service["cpus"]) == 0.5 and int(service["pids_limit"]) == 128 and
              int(service["mem_limit"]) == (1024 if name == "n8n" else 256)*1024**2, "resource_limits")
        mounts = service.get("volumes", [])
        key = {"n8n": "leadflow_n8n_data", "postgres": "leadflow_postgres_data"}.get(name)
        guard((not mounts if not key else len(mounts) == 1 and mounts[0]["type"] == "volume" and
               mounts[0]["source"] == key and mounts[0]["target"] == VOLUMES[key]), "mount")
    adapter = services["adapters"]["environment"]
    guard(not adapter.get("CRM_API_KEY") and not adapter.get("ENRICHMENT_API_KEY"), "provider_keys")
    guard(adapter["APP_ENV"] == "development" and adapter["RETRY_MAX_ATTEMPTS"] == "1" and
          adapter["CRM_PROVIDER"] == adapter["ENRICHMENT_PROVIDER"] == "mock" and
          adapter["CRM_UPSTREAM_URL"] == "http://crm-mock:8080" and
          adapter["ENRICHMENT_UPSTREAM_URL"] == "http://enrichment-mock:8080" and
          adapter["ALERT_UPSTREAM_URL"] == "http://slack-mock:8080/webhook", "upstreams")
    guard(services["n8n"]["environment"]["APP_ENV"] == "development", "n8n_mode")
    guard(all(services["n8n"]["environment"][k+"_ADAPTER_URL"] == "http://adapters:8080"
              for k in ("ALERT", "CRM", "ENRICHMENT")), "adapter_target")


def alert_inventory(query, token):
    """Return exact owned identifiers, failing before cleanup on ambiguous ownership."""
    inventory = {}
    expected = {"container": {f"{P04}-{s}-1" for s in SERVICES},
                "network": {NET}, "volume": {P04+"_"+k for k in VOLUMES}}
    for kind, names in expected.items():
        args = ["docker", kind, "ls"] + (["-a"] if kind == "container" else [])
        if kind != "volume":
            args.append("--no-trunc")
        fmt = "{{.Names}}" if kind == "container" else "{{.Name}}"
        fmt += " {{.Name}}" if kind == "volume" else " {{.ID}}"
        fmt += '|{{.Label "'+OWNER+'"}}|{{.Label "'+RUN_ID+'"}}'
        for line in query(*args, "--format", fmt).splitlines():
            resource, project, mark = line.split("|")
            name, identifier = resource.split()
            if not (name.startswith(P04) or project == P04 or mark == token):
                continue
            guard(name in names and project == P04 and mark == token and name not in inventory,
                  "ambiguous_ownership")
            guard(identifier == name if kind == "volume" else re.fullmatch("[a-f0-9]{64}", identifier),
                  "invalid_identity")
            inventory[name] = (kind, identifier)
    return inventory


def alert_cleanup(query, token, owned):
    guard(alert_inventory(query, token) == owned, "inventory_drift")
    for name in list(owned):
        kind, identifier = owned[name]
        if kind == "container":
            query("docker", "container", "stop", "--time", "15", identifier)
        else:
            guard(not query("docker", "container", "ls", "-aq", "--filter", f"{kind}={name}"), "in_use")
        guard(alert_inventory(query, token) == owned, "ownership_changed")
        query("docker", kind, "rm", identifier)
        del owned[name]
    guard(not alert_inventory(query, token), "residue")


def alert_start(query, verify, cmd, owned, services, *, restart=False):
    """Bound the command and all readiness probes by one monotonic deadline."""
    guard(cmd[:4] == ["docker", "compose", "--project-name", P04], "project")
    guard(services in (SERVICES[:-1], ("n8n",)) and (not restart or services == ("n8n",)), "start_scope")
    active = SERVICES if services == ("n8n",) else services
    ids = [owned[f"{P04}-{service}-1"][1] for service in active]
    deadline = time.monotonic() + 120

    def remaining():
        seconds = deadline - time.monotonic()
        guard(seconds > 0, "start_timeout")
        return seconds

    def bounded(*args):
        try:
            return query(*args, timeout=remaining())
        except subprocess.TimeoutExpired:
            raise GateError("start_timeout") from None

    verify(bounded)
    if restart:
        bounded("docker", "restart", ids[-1])
    else:
        bounded(*cmd, "start", *services)

    fmt = "{{.Id}} {{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}missing{{end}}"
    while True:
        verify(bounded)
        rows = bounded("docker", "container", "inspect", "--format", fmt, *ids).splitlines()
        guard(len(rows) == len(ids), "start_incomplete")
        ready = True
        for service, identifier, row in zip(active, ids, rows):
            fields = row.split()
            guard(len(fields) == 3 and fields[0] == identifier, "start_identity")
            guard(fields[1] == "running" and fields[2] in ("starting", "healthy"), f"start_health:{service}")
            ready = ready and fields[2] == "healthy"
        if ready:
            verify(bounded)
            remaining()
            return
        time.sleep(min(2, remaining()))


def p04_main(project):
    import test_n8n_alerts as alerts
    guard(project == P04 == alerts.PROJECT, "project")
    guard((alerts.WEBHOOK, alerts.CRM, alerts.ENRICH, alerts.SLACK) ==
          ("http://n8n:5678/webhook/leadflow", "http://crm-mock:8080",
           "http://enrichment-mock:8080", "http://slack-mock:8080"), "internal_targets")
    with tempfile.TemporaryDirectory(prefix="lf015-p04-") as path:
        temp = Path(path)
        token = uuid.uuid4().hex
        env, files = alert_settings(temp, token)

        def query(*args, data=None, timeout=None):
            return run(list(args), env, capture=True, input_text=data, timeout=timeout).stdout.strip()

        def baseline(probe=query):
            names = [f"emactiva-leadflow-{s}-1" for s in SERVICES]
            fmt = '{{.Name}} {{.Id}} {{.State.Status}} {{.State.Health.Status}} {{.RestartCount}} {{.State.StartedAt}}'
            rows = probe("docker", "container", "inspect", "--format", fmt, *names).splitlines()
            guard(len(rows) == 6 and {r.split()[0] for r in rows} == {"/"+n for n in names}
                  and all(" running healthy " in r for r in rows), "protected_health")
            return sorted(rows)

        before = baseline()
        guard(not alert_inventory(query, token), "preexisting")
        cmd = compose(P04, files)
        config = json.loads(query(*cmd, "config", "--format", "json"))
        validate_alert_model(config, token)
        for image in {s["image"] for s in config["services"].values()}:
            query("docker", "image", "inspect", "--format", "{{.Id}}", image)
        guard(baseline() == before and not alert_inventory(query, token), "preflight_drift")
        owned = {}
        try:
            # Check ownership of all six stopped containers before starting any of them.
            query(*cmd, "create", "--no-recreate", "--no-build", "--pull", "never", *SERVICES)
            owned = alert_inventory(query, token)
            guard(len(owned) == len(SERVICES)+3, "incomplete_project")

            def verify(probe=query):
                guard(baseline(probe) == before and alert_inventory(probe, token) == owned, "ownership_drift")

            def inside(service, *args, data=None):
                verify()
                identifier = owned[f"{P04}-{service}-1"][1]
                return query("docker", "exec", "-i", identifier, *args, data=data)

            for service in SERVICES:
                identifier = owned[f"{P04}-{service}-1"][1]
                fmt = '{{.State.Status}} {{len .HostConfig.PortBindings}} {{.HostConfig.NanoCpus}} {{.HostConfig.Memory}} {{.HostConfig.PidsLimit}}'
                limit = (1024 if service == "n8n" else 256)*1024**2
                guard(query("docker", "container", "inspect", "--format", fmt, identifier) ==
                      f"created 0 500000000 {limit} 128", "runtime_limits")

            alert_start(query, verify, cmd, owned, SERVICES[:-1])
            # The repository's Linux helper uses compose exec with COMPOSE_PROJECT_NAME.
            run_checked("database", "apply_migrations", ["bash", "scripts/database/apply_migrations.sh"], env)
            alert_start(query, verify, cmd, owned, ("n8n",))
            credential = dict(id="leadflow-postgres", name="LeadFlow PostgreSQL", type="postgres",
                              data=dict(host="postgres", database=env["POSTGRES_DB"], user=env["POSTGRES_APP_USER"],
                                        password=env["POSTGRES_APP_PASSWORD"], port=5432, ssl="disable"))
            # Same n8n CLI operations as provision_n8n.ps1, without sharing host directories.
            for kind, content in (("credentials", json.dumps([credential])),
                                  ("workflow", (ROOT/"workflows/leadflow_core_initial.json").read_text())):
                inside("n8n", "sh", "-ec", 'umask 077; p=$(mktemp); cat >"$p"; n8n "import:$1" --input="$p"; rm -f "$p"',
                       "p04", kind, data=content)
            inside("n8n", "n8n", "publish:workflow", "--id=leadflow-core-initial")
            alert_start(query, verify, cmd, owned, ("n8n",), restart=True)

            def http(url, payload=None, method=None):
                guard(url == alerts.WEBHOOK or url in {
                    base+suffix for base in (alerts.CRM, alerts.ENRICH, alerts.SLACK)
                    for suffix in ("/stats", "/control/failure")}, "forbidden_target")
                code = """const fs=require('fs'), [url,method,body,auth]=JSON.parse(fs.readFileSync(0,'utf8'));
const headers={'Content-Type':'application/json'};
if(auth) headers['X-LeadFlow-Key']=process.env.LEADFLOW_WEBHOOK_KEY;
fetch(url,{method,headers,redirect:'error',signal:AbortSignal.timeout(70000),
 body:body===null?undefined:JSON.stringify(body)}).then(async r=>{
 console.log(JSON.stringify([r.status,await r.json()]))}).catch(()=>process.exit(1))"""
                request = [url, method or ("POST" if payload is not None else "GET"), payload, url == alerts.WEBHOOK]
                return json.loads(inside("n8n", "node", "-e", code, data=json.dumps(request)))

            def psql(sql):
                return inside("postgres", "psql", "-X", "-Atq", "-v", "ON_ERROR_STOP=1", "-U",
                              env["POSTGRES_MIGRATOR_USER"], "-d", env["POSTGRES_DB"], "-c", sql)

            alerts.run_alerts(project, http, psql, env["LEADFLOW_WEBHOOK_KEY"])
        finally:
            try:
                guard(baseline() == before, "protected_drift")
                current = alert_inventory(query, token)
                guard(not owned or owned == current, "cleanup_drift")
                alert_cleanup(query, token, current)
            finally:
                guard(baseline() == before, "protected_postcheck")
        print("P04 alerts PASS cleanup=PASS protected=unchanged")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--p04-alerts", choices=[P04])
    args = parser.parse_args()
    if args.p04_alerts:
        from test_n8n_alerts import AlertFailure
        try:
            raise SystemExit(p04_main(args.p04_alerts))
        except Exception as exc:
            print("P04 FAIL", str(exc) if isinstance(exc, (GateError, AlertFailure)) else type(exc).__name__)
            raise SystemExit(1)
    raise SystemExit(main())

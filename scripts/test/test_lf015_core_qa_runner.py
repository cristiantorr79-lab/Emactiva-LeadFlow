import unittest
from pathlib import Path

ROOT=Path(__file__).resolve().parents[2]
class CoreQaRunnerTests(unittest.TestCase):
 def test_isolated_mock_only_contract(self):
  compose=(ROOT/'compose.core-qa.yaml').read_text(encoding='utf-8'); runner=(ROOT/'scripts/test/run_lf015_core_qa.py').read_text(encoding='utf-8')
  self.assertIn('internal: true',compose); self.assertIn('CRM_PROVIDER: mock',compose); self.assertIn('ENRICHMENT_PROVIDER: mock',compose)
  self.assertNotIn('compose.production.yaml',runner); self.assertIn('qa_resources_preexist',runner); self.assertIn('main_before==main_after',runner)
  self.assertIn('ssl.create_default_context(cafile=',runner); self.assertIn('"--no-build"',runner)
  self.assertIn('if owned:',runner); self.assertIn('qa_resources_preexist',runner)
  self.assertIn('database","apply_migrations',runner); self.assertIn('safe_diagnostic',runner)
  self.assertNotIn('"ADAPTER_ALLOWED_OPERATIONS":"*"',runner)
  self.assertIn('crm.record_interaction,crm.reconcile_interaction,enrichment.enrich,alert.send',runner)
  self.assertIn("time.monotonic()+20",runner)
  self.assertIn("e.status='success' AND e.enrichment_status='success'",runner)
  self.assertIn("e.status IN ('processing','retrying')",runner)
  self.assertIn("count(c.execution_id) FILTER (WHERE e.status='success')",runner)
  self.assertIn('state_sql,synthetic["POSTGRES_BOOTSTRAP_USER"]',runner)
  self.assertIn('terminal_state_mismatch',runner)
  self.assertIn('configure_crm_apply_failure',runner)
  self.assertIn('update_enrichment',runner)
  self.assertIn('failed_apply_1',runner)
  self.assertIn('statuses[3] not in (202,502)',runner)
 def test_n8n_credential_location_is_externalized(self):
  provision=(ROOT/'scripts/n8n/provision_n8n.ps1').read_text(encoding='utf-8'); compose=(ROOT/'compose.core-qa.yaml').read_text(encoding='utf-8')
  self.assertIn('LEADFLOW_N8N_LOCAL_DIR',provision); self.assertIn('${LEADFLOW_N8N_LOCAL_DIR:',compose)
  self.assertIn('Remove-LeadFlowCredentialFile',provision)
  self.assertIn("LEADFLOW_N8N_PROBE_MODE -eq 'container'",provision)
  self.assertIn('ports: !reset []',compose)


class P04Tests(unittest.TestCase):
    def setUp(self):
        import run_lf015_core_qa as runner
        import test_n8n_alerts as alerts
        from unittest.mock import patch
        self.qa, self.alerts = runner, alerts
        blocked = patch.object(runner.subprocess, "run", side_effect=AssertionError("offline only"))
        blocked.start()
        self.addCleanup(blocked.stop)

    def test_explicit_project(self):
        from unittest.mock import patch
        for project in ("", "emactiva-leadflow", self.qa.CORE_PROJECT):
            with self.assertRaises(self.qa.GateError):
                self.qa.p04_main(project)
        with patch.object(self.alerts, "SLACK", "http://127.0.0.1:5684"):
            with self.assertRaisesRegex(self.qa.GateError, "internal_targets"):
                self.qa.p04_main(self.qa.P04)

    def test_isolated_settings(self):
        import tempfile
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"SLACK_WEBHOOK_URL":"forbidden"}):
            env, files = self.qa.alert_settings(Path(tmp), "test")
            self.assertEqual(env["COMPOSE_PROJECT_NAME"], self.qa.P04)
            self.assertEqual(env["COMPOSE_DISABLE_ENV_FILE"], "1")
            self.assertFalse({"SLACK_WEBHOOK_URL","COMPOSE_PROFILES","N8N_PORT"} & env.keys())
            self.assertEqual(files[:-1], self.qa.CORE_FILES)
            overlay = files[-1].read_text()
            self.assertEqual(overlay.count("pids_limit: 128"), 6)
            self.assertEqual(overlay.count("pull_policy: never"), 6)
            self.assertNotIn("ports:", overlay)

    def test_ambiguous_owner_blocks_removal(self):
        q = self.qa
        calls = []
        def query(*args):
            calls.append(args)
            return f"{q.NET} {'1'*64}|{q.P04}|different" if args[1] == "network" else ""
        with self.assertRaisesRegex(q.GateError, "ambiguous"):
            q.alert_cleanup(query, "ours", {})
        self.assertTrue(all(c[2] == "ls" for c in calls))

    def test_model_rejects_unsafe_changes(self):
        from copy import deepcopy
        q = self.qa
        labels = {q.RUN_ID: "ours"}
        services = {}
        for name in q.SERVICES:
            image = {"postgres": "postgres:17.6-bookworm", "n8n": "n8nio/n8n:2.28.6",
                     "adapters": "leadflow-adapters:python-3.14.3"}.get(name, "leadflow-mock:python-3.14.3")
            services[name] = dict(image=image, labels=labels, networks={"default": None}, restart="no",
                                  pull_policy="never", cpus=0.5, pids_limit=128,
                                  mem_limit=(1024 if name == "n8n" else 256)*1024**2,
                                  environment={"MOCK_KIND":name.removesuffix("-mock")})
        for key, target in q.VOLUMES.items():
            name = "postgres" if "postgres" in key else "n8n"
            services[name]["volumes"] = [dict(type="volume", source=key, target=target)]
        services["adapters"]["environment"] = dict(APP_ENV="development", RETRY_MAX_ATTEMPTS="1",
            CRM_PROVIDER="mock", ENRICHMENT_PROVIDER="mock", CRM_UPSTREAM_URL=self.alerts.CRM,
            ENRICHMENT_UPSTREAM_URL=self.alerts.ENRICH, ALERT_UPSTREAM_URL=self.alerts.SLACK+"/webhook")
        services["n8n"]["environment"] = dict(APP_ENV="development", CRM_ADAPTER_URL="http://adapters:8080",
            ENRICHMENT_ADAPTER_URL="http://adapters:8080", ALERT_ADAPTER_URL="http://adapters:8080")
        model = dict(name=q.P04, services=services, networks={"default":dict(name=q.NET, internal=True, labels=labels)},
                     volumes={k:dict(name=q.P04+"_"+k, labels=labels) for k in q.VOLUMES})
        q.validate_alert_model(model, "ours")
        for path, bad in [
            (("services","n8n","ports"), ["5680:5678"]),
            (("services","postgres","volumes"), [{"type":"bind"}]),
            (("networks","default","internal"), False),
            (("services","adapters","environment","ALERT_UPSTREAM_URL"), "https://example.invalid"),
            (("services","n8n","cpus"), 8),
            (("volumes","leadflow_n8n_data","external"), True),
        ]:
            changed = deepcopy(model)
            node = changed
            for field in path[:-1]:
                node = node[field]
            node[path[-1]] = bad
            with self.subTest(path=path), self.assertRaises(q.GateError):
                q.validate_alert_model(changed, "ours")

    def test_cleanup_only_verified_ids(self):
        q = self.qa
        cid = "a"*64
        vol = q.P04 + "_leadflow_postgres_data"
        resources = {"container": f"{q.P04}-postgres-1 {cid}", "volume": f"{vol} {vol}"}
        mutations = []

        def query(_, kind, action, *args):
            if action == "ls":
                return resources[kind]+"|"+q.P04+"|ours" if kind in resources else ""
            mutations.append((action, args[-1]))
            if action == "rm":
                del resources[kind]
            return ""

        q.alert_cleanup(query, "ours", q.alert_inventory(query, "ours"))
        self.assertEqual(mutations, [("stop", cid), ("rm", cid), ("rm", vol)])
        self.assertFalse(resources)

    def exercise(self, extra=None):
        a = self.alerts
        submitted = []
        ids = ["lf_exec_"+str(i)*32 for i in range(1, 4)]

        def http(url, payload=None, method=None):
            if url == a.WEBHOOK:
                i = len(submitted)
                submitted.append(payload)
                if i == 1:
                    self.assertEqual(submitted[0], payload)
                    return 200, {"execution_id":ids[i], "status":"duplicate"}
                return 502, {"execution_id":ids[i], "status":"failed"}
            if url.endswith("/control/failure"):
                return 200, {"ok":True}
            self.assertTrue(url.endswith("/stats"))
            if url != a.SLACK+"/stats":
                return (200, {"calls":{"lookup":int(extra=="crm" and len(submitted)==2)}})
            n = len(submitted)
            return 200, {"calls":{"alert":int(n>0)+int(n==3)+int(extra=="slack" and n==2)},
                         "alert_count":int(n>0), "last_alert":{"execution_id":ids[0],
                         "stage":"crm_lookup", "error_code":"http_400"} if n else None}

        def sql(query):
            self.assertTrue(query.startswith("SELECT"))
            if "duplicate_of" in query:
                return ids[0]
            if "GROUP BY" in query:
                return "failed|validation_error|http_400|1|" + (
                    "slack_delivery_failed" if ids[2] in query else "delivered")
            return "0"

        a.run_alerts(a.PROJECT, http, sql, "synthetic-test")
        self.assertEqual(len(submitted), 3)
        self.assertNotEqual(submitted[0]["event_id"], submitted[2]["event_id"])

    def test_replay_failed_event_and_delivery_failure(self):
        self.exercise()

    def test_replay_side_effect_rejected(self):
        for effect in ("crm", "slack"):
            with self.subTest(effect=effect), self.assertRaisesRegex(self.alerts.AlertFailure, "DUPLICATE"):
                self.exercise(effect)


class P04StartTests(unittest.TestCase):
    def setUp(self):
        from unittest.mock import patch
        import run_lf015_core_qa as qa
        self.qa = qa
        self.cmd = qa.compose(qa.P04, qa.CORE_FILES)
        self.owned = {f"{qa.P04}-{s}-1": ("container", f"{i:064x}")
                      for i, s in enumerate(qa.SERVICES, 1)}
        self.calls = []
        self.states = ["running healthy"]
        self.now = 0
        self.checks = 0
        self.drift = None
        for obj, attr, fn in ((qa.time, "monotonic", lambda: self.now),
                              (qa.time, "sleep", self.advance),
                              (qa.subprocess, "run", self.forbid)):
            patcher = patch.object(obj, attr, fn)
            patcher.start()
            self.addCleanup(patcher.stop)

    def forbid(self, *args, **kwargs):
        self.fail("external command")

    def advance(self, seconds):
        self.now += seconds

    def verify(self, probe):
        self.checks += 1
        probe("verify")
        if self.checks == 3 and self.drift:
            raise self.qa.GateError(self.drift)

    def query(self, *args, timeout):
        self.assertEqual(timeout, self.phase_deadline - self.now)
        self.assertGreater(timeout, 0)
        self.calls.append(args)
        if "start" in args and self.states == ["partial"]:
            raise self.qa.GateError("partial_start")
        if args == ("verify",) or args[:2] in (("docker", "compose"), ("docker", "restart")):
            return ""
        self.assertEqual(args[:4], ("docker", "container", "inspect", "--format"))
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        rows = [identifier + " running healthy" for identifier in args[5:]]
        if state == "missing":
            rows.pop()
        elif state == "replaced":
            rows[0] = "f"*64 + " running healthy"
        else:
            rows[-1] = args[-1] + " " + state
        return "\n".join(rows)

    def start(self, services=None, **options):
        self.phase_deadline = self.now + 120
        self.qa.alert_start(self.query, self.verify, self.cmd, self.owned,
                            self.qa.SERVICES[:-1] if services is None else services, **options)

    def test_explicit_start_and_ready(self):
        self.states = ["running starting", "running healthy"]
        self.start()
        self.assertEqual(self.calls[1], (*self.cmd, "start", *self.qa.SERVICES[:-1]))
        self.assertEqual(self.now, 2)
        self.assertEqual(self.checks, 4)
        self.start(("n8n",))
        self.assertIn((*self.cmd, "start", "n8n"), self.calls)
        self.start(("n8n",), restart=True)
        self.assertIn(("docker", "restart", f"{6:064x}"), self.calls)
        self.assertEqual(len(self.calls[-2][5:]), 6)

    def test_start_timeout(self):
        self.states = ["running starting"]
        with self.assertRaisesRegex(self.qa.GateError, "start_timeout"):
            self.start()
        self.assertEqual(self.now, 120)
        self.assertEqual(sum("start" in c for c in self.calls), 1)

    def test_command_timeout(self):
        def stalled(*args, timeout):
            if args == ("verify",):
                return ""
            raise self.qa.subprocess.TimeoutExpired(args, timeout)
        self.query = stalled
        with self.assertRaisesRegex(self.qa.GateError, "start_timeout"):
            self.start()

    def test_unhealthy_or_missing_health(self):
        for state in ("running unhealthy", "running missing", "exited healthy", "restarting starting"):
            self.states = [state]
            with self.subTest(state=state), self.assertRaisesRegex(self.qa.GateError, "start_health"):
                self.start()
        self.assertEqual(self.now, 0)

    def test_identity_and_protected_drift(self):
        self.states = ["replaced"]
        with self.assertRaisesRegex(self.qa.GateError, "start_identity"):
            self.start()
        for self.drift in ("ownership_drift", "protected_health"):
            self.checks = 0
            self.states = ["running starting", "running healthy"]
            with self.subTest(reason=self.drift), self.assertRaisesRegex(self.qa.GateError, self.drift):
                self.start()

    def test_partial_failure(self):
        self.states = ["missing"]
        with self.assertRaisesRegex(self.qa.GateError, "start_incomplete"):
            self.start()
        self.states = ["partial"]
        with self.assertRaisesRegex(self.qa.GateError, "partial_start"):
            self.start()
        self.assertEqual(sum("start" in c for c in self.calls), 2)
        self.assertFalse(any("restart" in c or "rm" in c for c in self.calls))

    def test_reject_implicit_or_foreign_scope(self):
        for services in ((), ("gateway",), ("postgres", "n8n")):
            with self.assertRaisesRegex(self.qa.GateError, "start_scope"):
                self.start(services)
        self.cmd[3] = "emactiva-leadflow"
        with self.assertRaisesRegex(self.qa.GateError, "project"):
            self.start()
        self.assertFalse(self.calls)


if __name__ == "__main__":
    unittest.main()

"""Offline only. Fake Docker refuses any unexpected command."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import qa_b06 as qa


def model(service):
    return {
        "name": qa.PROJECT,
        "networks": {"default": {"name": qa.NETWORK}},
        "volumes": {qa.KEY: {"name": qa.VOLUME}},
        "services": {service: {
            "image": qa.IMAGE, "networks": {"default": None},
            "volumes": [{"type": "volume", "source": qa.KEY, "target": qa.DATA, "volume": {}}],
        }, "n8n": {"volumes": ["./local:/data"]}},
    }


class B07R01(unittest.TestCase):
    def test_default_network_forms(self):
        for service in qa.SERVICES:
            for extra in ({}, {"ipam": {}}):
                with self.subTest(service=service, extra=extra):
                    data = model(service)
                    data["networks"]["default"].update(extra)
                    self.assertEqual(qa.projection(data, service),
                                     (f"{qa.PROJECT}-{service}-1", qa.NETWORK, qa.VOLUME))

    def test_reject_other_ipam_forms(self):
        for ipam in (None, False, [], "", {"driver": "default"}, {"config": []},
                     {"config": [{"subnet": "192.0.2.0/24"}]}, {"options": {}}, {"unknown": 1}):
            data = model("postgres")
            data["networks"]["default"]["ipam"] = ipam
            with self.subTest(ipam=ipam), self.assertRaisesRegex(RuntimeError, "resource overrides"):
                qa.projection(data, "postgres")

    def test_reject_resource_overrides(self):
        for section, key in (("networks", "default"), ("volumes", qa.KEY)):
            for override in ({"external": True}, {"name": qa.LIVE}, {"driver": "custom"},
                             {"driver_opts": {"type": "none", "o": "bind"}}, {"unknown": {}}):
                data = model("postgres-bootstrap")
                data["networks"]["default"]["ipam"] = {}
                data[section][key].update(override)
                with self.subTest(section=section, override=override), self.assertRaisesRegex(
                        RuntimeError, "resource overrides"):
                    qa.projection(data, "postgres-bootstrap")
        data = model("postgres")
        data["volumes"][qa.KEY]["ipam"] = {}
        with self.assertRaisesRegex(RuntimeError, "resource overrides"):
            qa.projection(data, "postgres")


class B07R03(unittest.TestCase):
    def test_inherited_image_defaults(self):
        for service in qa.SERVICES:
            for fields in ({}, {"command": None}, {"entrypoint": None},
                           {"command": None, "entrypoint": None}):
                with self.subTest(service=service, fields=fields):
                    data = model(service)
                    data["services"][service].update(fields)
                    self.assertEqual(qa.projection(data, service),
                                     (f"{qa.PROJECT}-{service}-1", qa.NETWORK, qa.VOLUME))

    def test_reject_explicit_overrides(self):
        for field in ("command", "entrypoint"):
            for value in ("", [], False, 0, {}, "postgres", ["postgres"]):
                data = model("postgres")
                pg = data["services"]["postgres"]
                pg.update(command=None, entrypoint=None)
                pg[field] = value
                with self.subTest(field=field, value=value), self.assertRaisesRegex(
                        RuntimeError, "service override"):
                    qa.projection(data, "postgres")

    def test_preserve_service_guards(self):
        for field, value, reason in (
            ("unknown", None, "service properties"),
            ("privileged", True, "service properties"),
            ("ports", ["5432:5432"], "service properties"),
            ("network_mode", "host", "service properties"),
            ("image", "postgres:latest", "service image"),
            ("networks", {qa.LIVE + "_default": None}, "protected project reference"),
        ):
            data = model("postgres-bootstrap")
            pg = data["services"]["postgres-bootstrap"]
            pg.update(command=None, entrypoint=None)
            pg[field] = value
            with self.subTest(field=field), self.assertRaisesRegex(RuntimeError, reason):
                qa.projection(data, "postgres-bootstrap")


class Fake:
    def __init__(self):
        self.resources = {}
        self.calls = []
        self.lost = self.inspect_failure = self.remove_failure = None
        self.foreign = self.duplicate = self.wrong_id = False
        self.collision = self.fail = self.tamper = self.drift = self.busy = False

    def __call__(self, kind, op, *args):
        self.calls.append((kind, op, *args))
        if kind == "compose" and op == "--project-name" and args[-3:] == ("config", "--format", "json"):
            return json.dumps(model(qa.SERVICES[0 if "--project-directory" in args else 1]))
        if kind == "image" and op == "inspect":
            return "sha256:" + "a"*64
        if op == "ls":
            if "--no-trunc" in args or (kind == "volume" and "--format" in args):
                rows = [name if kind == "volume" else f"{name} {identifier}"
                        for identifier, (stored, name, _) in self.resources.items() if stored == kind]
                if self.duplicate:
                    rows *= 2
                return "\n".join(rows)
            if self.busy and "-aq" in args:
                return "foreign"
            if self.collision and kind == "volume":
                return qa.VOLUME if self.collision == "name" else ("other" if "-q" in args else "")
            return ""
        if op == "inspect" and args[-1] in qa.PROTECTED:
            count = int(self.drift and bool(self.resources))
            return "\n".join(f"/{n} {i:064x} running healthy {count} time {qa.LIVE}"
                             for i, n in enumerate(sorted(qa.PROTECTED)))
        if op == "create":
            if self.fail and kind == "container":
                raise RuntimeError("partial")
            name = args[args.index("--name")+1] if kind == "container" else args[-1]
            token = next(a.split("=")[1] for a in args if a.startswith(qa.RUN+"="))
            identifier = name if kind == "volume" else f"{len(self.resources)+1:064x}"
            self.resources[identifier] = (kind, name, token)
            if self.lost == kind:
                if self.foreign:
                    self.resources[identifier] = (kind, name, "other")
                raise TimeoutError("lost response")
            if self.wrong_id:
                return "f"*64
            return identifier
        if op in ("inspect", "rm"):
            identifier = args[-1]
            if op == "inspect" and self.inspect_failure == kind:
                self.inspect_failure = None
                raise RuntimeError("first inspect failed")
            if op == "rm" and self.remove_failure == kind:
                raise RuntimeError("remove failed")
            stored, name, token = self.resources[identifier]
            if kind != stored:
                raise AssertionError("wrong kind")
            if op == "rm":
                del self.resources[identifier]
                return identifier
            if self.tamper and kind == "volume" and len(self.resources) == 4:
                token = "other"
            row = f"{name} {qa.PROJECT} {token}"
            if kind == "volume":
                return row + " local"
            row += " " + identifier
            if kind == "container":
                return "/" + row + f" created 1 volume {qa.VOLUME} {qa.DATA}"
            return row
        raise AssertionError("unexpected command")


class B06(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.routes = qa.selectors(self.directory)
        self.fake = Fake()
        self.events = []

    def exercise(self):
        with patch.object(qa.subprocess, "run", side_effect=AssertionError("real process")):
            qa.execute(self.fake, self.routes, lambda *event: self.events.append(event))

    def test_projection_and_cleanup(self):
        self.exercise()
        self.assertFalse(self.fake.resources)
        made = [r for event, r in self.events if event == "owned"]
        self.assertEqual([r[1] for r in made], [qa.NETWORK, qa.VOLUME,
                         *[f"{qa.PROJECT}-{s}-1" for s in qa.SERVICES]])
        self.assertEqual([r for event, r in self.events if event == "removed"], made[::-1])
        self.assertEqual(self.events[0][1], self.events[-1][1])
        for call in self.fake.calls:
            if call[:2] == ("container", "create"):
                self.assertIn("--pull=never", call)
                self.assertIn(f"type=volume,src={qa.VOLUME},dst={qa.DATA},volume-nocopy", call)
                self.assertEqual(call[-1], "sha256:"+"a"*64)
                self.assertFalse(set(call) & {"-p", "--publish", "--privileged", "--env-file", "-v"})

    def test_unsafe_service(self):
        for key in ("ports", "profiles", "container_name", "build", "depends_on", "network_mode",
                    "privileged", "env_file", "command", "volumes", "networks", "image", "environment"):
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                data = model("postgres")
                data["services"]["postgres"][key] = qa.LIVE
                qa.projection(data, "postgres")

    def test_foreign_identity_and_mounts(self):
        for resource in ("networks", "volumes"):
            for override in ({"external": True}, {"name": qa.LIVE}, {"driver_opts": {"type": "none"}}):
                data = model("postgres")
                next(iter(data[resource].values())).update(override)
                with self.assertRaises(RuntimeError):
                    qa.projection(data, "postgres")
        data = model("postgres")
        data["services"]["postgres"]["volumes"][0]["type"] = "bind"
        with self.assertRaises(RuntimeError):
            qa.projection(data, "postgres")
        with self.assertRaises(RuntimeError):
            qa.projection(model("n8n"), "n8n")
        with self.assertRaises(RuntimeError):
            qa.projection(dict(model("postgres"), name=qa.LIVE), "postgres")

    def test_preexisting_name_or_label(self):
        for mode in ("name", "label"):
            self.fake.collision = mode
            with self.assertRaisesRegex(RuntimeError, "collision"):
                self.exercise()
            self.assertFalse(any(c[1] in ("create", "rm") for c in self.fake.calls))

    def test_partial_failure(self):
        self.fake.fail = True
        with self.assertRaisesRegex(RuntimeError, "partial"):
            self.exercise()
        self.assertFalse(self.fake.resources)

    def test_created_then_verify_failed(self):
        self.fake.inspect_failure = "container"
        with self.assertRaisesRegex(RuntimeError, "first inspect failed"):
            self.exercise()
        row = next(r for event, r in self.events if event == "reconciled")
        self.assertEqual(row[:2], ("container", qa.PROJECT+"-postgres-bootstrap-1"))
        self.assertLess(self.events.index(("returned", row)), self.events.index(("unverified", row)))
        self.assertIn(("removed", row), self.events)
        self.assertFalse(self.fake.resources)

    def test_lost_response_reconciled(self):
        for kind in ("network", "volume", "container"):
            with self.subTest(kind=kind):
                self.fake = Fake()
                self.events.clear()
                self.fake.lost = kind
                with self.assertRaisesRegex(TimeoutError, "lost response"):
                    self.exercise()
                recovered, = [r for event, r in self.events if event == "reconciled"]
                self.assertEqual(recovered[0], kind)
                self.assertIn(("unverified", (*recovered[:2], None)), self.events)
                self.assertIn(("removed", recovered), self.events)
                self.assertFalse(self.fake.resources)

    def test_lost_response_ambiguous(self):
        for flag in ("foreign", "duplicate"):
            with self.subTest(flag=flag):
                self.fake = Fake()
                self.fake.lost = "container"
                setattr(self.fake, flag, True)
                with self.assertRaisesRegex(TimeoutError, "lost response") as raised:
                    self.exercise()
                self.assertIn("ambiguous", str(raised.exception.__cause__))
                self.assertEqual(self.events[-1][0], "cleanup-failed")
                self.assertFalse(any(c[1] == "rm" for c in self.fake.calls))

    def test_returned_id_cannot_be_replaced(self):
        self.fake.wrong_id = True
        self.fake.inspect_failure = "network"
        with self.assertRaisesRegex(RuntimeError, "first inspect failed") as raised:
            self.exercise()
        self.assertIn("ID mismatch", str(raised.exception.__cause__))
        self.assertFalse(any(c[1] == "rm" for c in self.fake.calls))

    def test_partial_cleanup_preserves_primary(self):
        self.fake.lost = "container"
        self.fake.remove_failure = "volume"
        with self.assertRaisesRegex(TimeoutError, "lost response") as raised:
            self.exercise()
        self.assertEqual(str(raised.exception.__cause__), "remove failed")
        self.assertEqual([c[0] for c in self.fake.calls if c[1] == "rm"], ["container", "volume"])
        event, details = self.events[-1]
        self.assertEqual(event, "cleanup-failed")
        self.assertEqual([r[0] for r in details["remaining"]], ["network", "volume"])
        self.assertEqual(set(self.fake.resources), {r[2] for r in details["remaining"]})

    def test_changed_owner(self):
        self.fake.tamper = True
        with self.assertRaisesRegex(RuntimeError, "ambiguous"):
            self.exercise()
        self.assertIn(qa.VOLUME, self.fake.resources)
        self.assertFalse(any(c[1] == "rm" for c in self.fake.calls))

    def test_protected_restart(self):
        self.fake.drift = True
        with self.assertRaisesRegex(RuntimeError, "drift"):
            self.exercise()
        self.assertFalse(any(c[1] == "rm" for c in self.fake.calls))

    def test_foreign_consumer(self):
        self.fake.busy = True
        with self.assertRaisesRegex(RuntimeError, "in use"):
            self.exercise()
        self.assertIn(qa.VOLUME, self.fake.resources)

    def test_isolated_environment(self):
        with patch.object(qa.subprocess, "run") as run:
            run.return_value.returncode = 0
            qa.docker(self.directory)("compose", "config")
            env = run.call_args.kwargs["env"]
            self.assertEqual(env["COMPOSE_DISABLE_ENV_FILE"], "1")
            self.assertEqual(env["DOCKER_CONFIG"], str(self.directory))
            self.assertNotIn("COMPOSE_PROFILES", env)
            self.assertTrue(all(env[k] == qa.PROJECT for k in qa.IDENTITY))
            self.assertEqual(env["POSTGRES_APP_PASSWORD"], "synthetic-b06")


if __name__ == "__main__":
    unittest.main(verbosity=2)

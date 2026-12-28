"""Offline security tests: no Azure, Docker, GitHub or real HTTP operations.

Run in an environment with the existing pytest dependency:
python -B -m pytest -o addopts= -p no:cacheprovider deploy/azure/test_private_probe.py
"""

import copy
import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("private_probe", HERE / "private_probe.py")
probe = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(probe)
SUBSCRIPTION = "99ab2920-ca72-45a1-9f21-a21e36ba1e02"
PROBE_IMAGE = "gcr.io/distroless/python3-debian13:nonroot@sha256:" + "a" * 64
APP_IMAGE = "verikybacrps2026.azurecr.io/verikyb-backend@sha256:" + "b" * 64
DOMAIN = "greenglacier-4091708d.centralindia.azurecontainerapps.io"
REVISION = "verikyb-dev--r87-a1"


class Clock:
    def __init__(self):
        self.now = 0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(seconds, 0.01)


class OfflineCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="verikyb-probe-test-")
        self.addCleanup(self.temporary.cleanup)
        directory = Path(self.temporary.name)
        self.environment = {
            "EXPECTED_SUBSCRIPTION": SUBSCRIPTION,
            "RESOURCE_GROUP": "verikyb-rg",
            "PRIVATE_PROBE_IMAGE": PROBE_IMAGE,
            "AGENT_TEMPDIRECTORY": str(directory),
            "PRIVATE_PROBE_STATE_DIR": str(directory / "attempt"),
            "BUILD_BUILDID": "87",
            "SYSTEM_JOBID": "job-one",
            "SYSTEM_JOBATTEMPT": "1",
            "BUILD_SOURCEVERSION": "c" * 40,
        }
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, self.environment).start()
        self.clock = Clock()
        patch.object(probe.time, "monotonic", self.clock.monotonic).start()
        patch.object(probe.time, "sleep", self.clock.sleep).start()
        # Every unmocked CLI invocation is a hard test failure.
        self.cli = patch.object(probe.subprocess, "run", side_effect=AssertionError("Real subprocess prohibited")).start()
        self.root = probe._root()
        self.configuration = {"job_url": self.root + "/jobs/" + probe.JOB, "probe_image": PROBE_IMAGE, "domain": DOMAIN}
        self.revision = {"name": REVISION, "fqdn": REVISION + ".internal." + DOMAIN}

    def state(self, **updates):
        value = {
            **self.configuration,
            "owner": probe._owner(),
            "nonce": "d" * 32,
            "target": "https://" + self.revision["fqdn"] + "/health",
            "revision": REVISION,
            "app_image": APP_IMAGE,
            "hint": None,
            "cleaned": False,
        }
        value.update(updates)
        return value

    def row(self, status="Succeeded", **updates):
        value = {"name": "probe-execution-one", "id": None, "status": status, "owned": True, "ok": True, "fields": ["name", "image", "resources", "command", "args", "env"]}
        value.update(updates)
        return value

    def metadata(self):
        return {
            "shape": True,
            "id": self.configuration["job_url"].removeprefix(probe.MANAGEMENT),
            "location": "Central India",
            "environment": self.root.removeprefix(probe.MANAGEMENT) + "/managedEnvironments/verikyb-env",
            "identity": "None",
            "userIdentities": 0,
            "profile": "Consumption",
            "trigger": "Manual",
            "timeout": 240,
            "retry": 0,
            "parallelism": 1,
            "completions": 1,
            "secrets": 0,
            "registries": 0,
            "volumes": 0,
            "initContainers": 0,
            "containers": [{"shape": True, "fields": ["name", "image", "command", "resources"], "name": "probe", "image": PROBE_IMAGE, "command": probe.BASE_COMMAND, "args": 0, "env": 0, "mounts": 0, "cpu": 0.25, "memory": "0.5Gi"}],
        }

    def prepare(self, metadata):
        environment_id = self.root.removeprefix(probe.MANAGEMENT) + "/managedEnvironments/verikyb-env"
        with patch.object(probe, "_arm", side_effect=[metadata, DOMAIN]):
            return probe.prepare(self.root, environment_id)


class AzureAdapterTests(OfflineCase):
    def test_azure_cli_request_and_execution_override(self):
        self.cli.side_effect = None
        self.cli.return_value = SimpleNamespace(stdout='{"name":"execution"}')
        body = {"containers": [probe._expected(self.state())], "initContainers": []}
        result = probe._arm("post", self.configuration["job_url"] + "/start" + probe.API, 30, body=body)
        assert result == {"name": "execution"}
        args, kwargs = self.cli.call_args
        command = args[0]
        assert command[:4] == ["az", "rest", "--method", "post"]
        assert "--subscription" not in command
        assert json.loads(command[command.index("--body") + 1]) == body
        assert kwargs["check"]
        assert kwargs["capture_output"]
        assert kwargs["timeout"] <= 20

    def test_bodyless_accepted_response(self):
        self.cli.side_effect = None
        self.cli.return_value = SimpleNamespace(stdout="  \n")
        assert probe._arm("post", self.configuration["job_url"] + "/start" + probe.API, 30) is None

    def test_malformed_json_and_cli_errors_are_redacted(self):
        failures = [SimpleNamespace(stdout="{malformed"), subprocess.CalledProcessError(1, "az", stderr="SECRET-VALUE"), subprocess.TimeoutExpired("az", 20), OSError("SECRET-VALUE")]
        for failure in failures:
            with self.subTest(failure=type(failure).__name__):
                self.cli.side_effect = failure if isinstance(failure, Exception) else None
                self.cli.return_value = failure
                with pytest.raises(probe.ProbeError) as error:
                    probe._arm("get", self.configuration["job_url"] + probe.API, 30)
                assert "SECRET-VALUE" not in str(error.value)

    def test_scope_api_and_timeout_fail_before_cli(self):
        urls = [
            "http://management.azure.com" + self.configuration["job_url"].removeprefix(probe.MANAGEMENT) + probe.API,
            self.configuration["job_url"].replace("management.azure.com", "example.com") + probe.API,
            self.configuration["job_url"] + "?api-version=2024-03-01",
            self.configuration["job_url"].replace("verikyb-rg", "other-rg") + probe.API,
        ]
        for url in urls:
            with self.subTest(url=url), pytest.raises(probe.ProbeError):
                probe._arm("get", url, 30)
        with pytest.raises(probe.ProbeError):
            probe._arm("get", self.configuration["job_url"] + probe.API, 0)
        self.cli.assert_not_called()


class PreflightTests(OfflineCase):
    def test_valid_job(self):
        assert self.prepare(self.metadata()) == self.configuration

    def test_null_or_malformed_job_rejected(self):
        for value in (None, [], "", {}, {"id": []}):
            with self.subTest(value=value), pytest.raises((probe.ProbeError, TypeError, AttributeError)):
                self.prepare(value)

    def test_incompatible_job_controls_rejected(self):
        updates = {
            "identity": "SystemAssigned",
            "userIdentities": 1,
            "profile": "Dedicated",
            "trigger": "Schedule",
            "timeout": 600,
            "retry": 1,
            "parallelism": 2,
            "completions": 2,
            "secrets": 1,
            "registries": 1,
            "volumes": 1,
            "initContainers": 1,
            "location": "eastus",
            "environment": "/unexpected",
            "id": "/unexpected",
        }
        for key, value in updates.items():
            with self.subTest(key=key), pytest.raises(probe.ProbeError):
                self.prepare(dict(self.metadata(), **{key: value}))

    def test_incompatible_container_rejected(self):
        updates = {"image": "python:latest", "command": ["/bin/sh"], "env": 1, "args": 1, "mounts": 1, "cpu": 1, "memory": "1Gi", "fields": ["name", "image", "unknown"]}
        for key, value in updates.items():
            metadata = self.metadata()
            metadata["containers"][0][key] = value
            with self.subTest(key=key), pytest.raises(probe.ProbeError):
                self.prepare(metadata)

    def test_state_directory_cannot_escape_agent_temp(self):
        for directory in (self.environment["AGENT_TEMPDIRECTORY"], str(Path(self.environment["AGENT_TEMPDIRECTORY"]).parent)):
            with patch.dict(os.environ, {"PRIVATE_PROBE_STATE_DIR": directory}), pytest.raises(probe.ProbeError):
                probe._state_path()

    def test_mutable_or_other_probe_image_rejected(self):
        for image in ("python:3.13", PROBE_IMAGE.replace(":nonroot@", "@"), PROBE_IMAGE[:-1], ""):
            with patch.dict(os.environ, {"PRIVATE_PROBE_IMAGE": image}), pytest.raises(probe.ProbeError):
                probe._image()


class ExecutionTests(OfflineCase):
    def test_internal_revision_success_and_bodyless_start(self):
        for bodyless in (False, True):
            with self.subTest(bodyless=bodyless):
                probe._state_path().unlink(missing_ok=True)
                started = None if bodyless else {"name": "probe-execution-one", "id": self.configuration["job_url"].removeprefix(probe.MANAGEMENT) + "/executions/probe-execution-one"}
                with patch.object(probe, "_arm", return_value=started) as arm, patch.object(probe, "_scan", return_value=[self.row()]):
                    proof = probe.verify(self.configuration, self.revision, APP_IMAGE)
                assert proof["status"] == "succeeded"
                assert proof["method"] == "aca-private-revision-http"
                assert proof["imageReference"] == APP_IMAGE
                assert proof["target"] == "https://" + self.revision["fqdn"] + "/health"
                assert proof["sourceCommit"] == self.environment["BUILD_SOURCEVERSION"]
                assert len(proof["correlation"]) == 32
                assert json.loads(probe._state_path().read_text())["cleaned"]
                assert arm.call_count == 1
                body = arm.call_args.kwargs["body"]
                assert set(body) == {"containers", "initContainers"}
                assert body["containers"][0]["command"] == probe.COMMAND
                assert body["containers"][0]["args"][1] == proof["correlation"]
                assert "volumeMounts" not in body["containers"][0]

    def test_processing_then_running_then_success(self):
        rows = [[self.row("Processing")], [self.row("Running")], [self.row()], [self.row()]]
        with patch.object(probe, "_arm", return_value=None) as arm, patch.object(probe, "_scan", side_effect=rows):
            assert probe.verify(self.configuration, self.revision, APP_IMAGE)["status"] == "succeeded"
        assert arm.call_count == 1

    def test_wrong_revision_domain_or_image_rejected_before_start(self):
        revisions = [dict(self.revision, fqdn=REVISION + ".internal.other.azurecontainerapps.io"), dict(self.revision, fqdn="other.internal." + DOMAIN), dict(self.revision, fqdn="https://" + self.revision["fqdn"]), dict(self.revision, name="other--r87-a1")]
        with patch.object(probe, "_arm") as arm:
            for revision in revisions:
                with self.subTest(revision=revision), pytest.raises(probe.ProbeError):
                    probe.verify(self.configuration, revision, APP_IMAGE)
            with pytest.raises(probe.ProbeError):
                probe.verify(self.configuration, self.revision, "verikybacrps2026.azurecr.io/verikyb-backend:latest")
            arm.assert_not_called()

    def test_existing_attempt_not_reused(self):
        probe._atomic_write(probe._state_path(), self.state())
        with patch.object(probe, "_arm") as arm, pytest.raises(probe.ProbeError):
            probe.verify(self.configuration, self.revision, APP_IMAGE)
        arm.assert_not_called()

    def test_failed_stopped_unexpected_or_mismatched_execution_never_returns_proof(self):
        cases = [self.row("Failed"), self.row("Stopped"), self.row("Degraded"), self.row("Unknown"), self.row(ok=False), self.row(fields=["name", "image", "unexpected"]), self.row(id="/wrong/execution")]
        for row in cases:
            probe._state_path().unlink(missing_ok=True)
            with self.subTest(row=row), patch.object(probe, "_arm", return_value=None) as arm, patch.object(probe, "_scan", return_value=[row]), patch.object(probe, "cleanup"), pytest.raises(probe.ProbeError):
                probe.verify(self.configuration, self.revision, APP_IMAGE)
            assert arm.call_count == 1

    def test_ambiguous_start_never_retried_and_cleanup_attempted(self):
        with patch.object(probe, "_arm", side_effect=probe.ProbeError("uncertain Start")) as arm, patch.object(probe, "cleanup") as cleanup, pytest.raises(probe.ProbeError):
            probe.verify(self.configuration, self.revision, APP_IMAGE)
        assert arm.call_count == 1
        cleanup.assert_called_once()
        assert probe._state_path().exists()

    def test_start_response_hint_cannot_authorize_stopping_someone_elses_execution(self):
        execution = "unrelated-execution"
        started = {"name": execution, "id": self.configuration["job_url"].removeprefix(probe.MANAGEMENT) + "/executions/" + execution}
        row = self.row("Running", name=execution, owned=False)
        with patch.object(probe, "_arm", return_value=started) as arm, patch.object(probe, "_scan", return_value=[row]), pytest.raises(probe.ProbeError):
            probe.verify(self.configuration, self.revision, APP_IMAGE)
        # The sole POST is Start; an untrusted name hint never authorizes Stop.
        assert arm.call_count == 1
        assert "/start?" in arm.call_args.args[1]
        assert not json.loads(probe._state_path().read_text())["cleaned"]

    def test_multiple_correlated_executions_rejected(self):
        with patch.object(probe, "_arm", return_value=None), patch.object(probe, "_scan", return_value=[self.row(), self.row(name="another-execution")]), patch.object(probe, "cleanup"), pytest.raises(probe.ProbeError):
            probe.verify(self.configuration, self.revision, APP_IMAGE)

    def test_runtime_timeout_never_returns_proof_or_restarts(self):
        with patch.object(probe, "_arm", return_value=None) as arm, patch.object(probe, "_scan", return_value=[]), patch.object(probe, "cleanup") as cleanup, pytest.raises(probe.ProbeError):
            probe.verify(self.configuration, self.revision, APP_IMAGE)
        assert self.clock.now >= 300
        assert arm.call_count == 1
        cleanup.assert_called_once()

    def test_standard_image_type_field_is_accepted(self):
        row = self.row(fields=["name", "image", "imageType", "resources", "command", "args"])
        with patch.object(probe, "_arm", return_value=None), patch.object(probe, "_scan", return_value=[row]):
            assert probe.verify(self.configuration, self.revision, APP_IMAGE)["status"] == "succeeded"

    def test_execution_scan_pins_image_type_against_real_arm_shape(self):
        jmespath = pytest.importorskip("jmespath")
        state = self.state()
        container = {
            "args": [state["target"], state["nonce"], state["app_image"]],
            "command": probe.COMMAND,
            "image": state["probe_image"],
            "imageType": "ContainerImage",
            "name": "probe",
            "resources": {"cpu": 0.25, "ephemeralStorage": "", "memory": "0.5Gi"},
        }
        for image_type, accepted in (("ContainerImage", True), (None, True), ("CloudBuild", False)):
            listing = {"value": [{"name": "probe-execution-one", "properties": {"status": "Running", "template": {"containers": [dict(container, imageType=image_type)], "initContainers": []}}}]}
            with self.subTest(image_type=image_type), patch.object(probe, "_arm", side_effect=lambda *a, query=None, listing=listing, **k: jmespath.search(query, listing)):
                assert probe._scan(state, 30)[0]["ok"] is accepted

    def test_cleanup_failure_after_verify_failure_keeps_original_error(self):
        with patch.object(probe, "_arm", return_value=None), patch.object(probe, "_scan", return_value=[self.row(fields=["name", "unknown"])]), patch.object(probe, "cleanup", side_effect=probe.ProbeError("cleanup uncertain")), pytest.raises(probe.ProbeError) as raised:
            probe.verify(self.configuration, self.revision, APP_IMAGE)
        assert "template does not match" in str(raised.value)
        assert "Cleanup also failed: cleanup uncertain" in str(raised.value)

    def test_cleanup_failure_suppresses_successful_return(self):
        with patch.object(probe, "_arm", return_value=None), patch.object(probe, "_scan", return_value=[self.row()]), patch.object(probe, "cleanup", side_effect=probe.ProbeError("cleanup uncertain")), pytest.raises(probe.ProbeError):
            probe.verify(self.configuration, self.revision, APP_IMAGE)

    def test_execution_list_shape_and_pagination_rejected(self):
        cases = (None, [], {}, {"value": None}, {"value": [], "nextLink": "https://example.com/steal"})
        for value in cases:
            with self.subTest(value=value), patch.object(probe, "_arm", return_value=value), pytest.raises(probe.ProbeError):
                probe._scan(self.state(), 30)

    def test_execution_scan_exact_nonce_and_command_projection(self):
        with patch.object(probe, "_arm", return_value={"value": [self.row()], "nextLink": None}) as arm:
            assert probe._scan(self.state(), 30) == [self.row()]
        query = arm.call_args.kwargs["query"]
        assert self.state()["nonce"] in query
        assert ".command ==" in query
        assert ".args ==" in query
        assert PROBE_IMAGE in query
        assert "initContainers" in query


class CleanupTests(OfflineCase):
    def test_no_state_and_already_cleaned_are_noops(self):
        with patch.object(probe, "_arm") as arm:
            probe.cleanup()
            probe._atomic_write(probe._state_path(), self.state(cleaned=True))
            probe.cleanup()
        arm.assert_not_called()

    def test_other_attempt_state_rejected_without_actions(self):
        state = self.state()
        state["owner"]["SYSTEM_JOBATTEMPT"] = "other"
        probe._atomic_write(probe._state_path(), state)
        with patch.object(probe, "_arm") as arm, pytest.raises(probe.ProbeError):
            probe.cleanup()
        arm.assert_not_called()

    def test_stop_only_correlated_execution_once(self):
        probe._atomic_write(probe._state_path(), self.state())
        rows = [[self.row("Running")], [self.row("Running")], [self.row("Stopped")]]
        with patch.object(probe, "_scan", side_effect=rows), patch.object(probe, "_arm") as arm:
            probe.cleanup()
        assert arm.call_count == 1
        assert arm.call_args.args[:2] == ("post", self.configuration["job_url"] + "/executions/probe-execution-one/stop" + probe.API)
        assert json.loads(probe._state_path().read_text())["cleaned"]

    def test_foreign_or_unproven_nonce_never_stopped_or_marked_cleaned(self):
        for status in ("Running", "Succeeded", "Failed", "Stopped"):
            for ownership in (False, None):
                probe._atomic_write(probe._state_path(), self.state(hint="unrelated-execution"))
                row = self.row(status, name="unrelated-execution", owned=ownership)
                with self.subTest(status=status, ownership=ownership), patch.object(probe, "_scan", return_value=[row]), patch.object(probe, "_arm") as arm, pytest.raises(probe.ProbeError):
                    probe.cleanup()
                arm.assert_not_called()
                assert not json.loads(probe._state_path().read_text())["cleaned"]

    def test_no_visible_execution_is_uncertain_not_cleaned(self):
        probe._atomic_write(probe._state_path(), self.state())
        with patch.object(probe, "_scan", return_value=[]), patch.object(probe, "_arm") as arm, pytest.raises(probe.ProbeError):
            probe.cleanup()
        arm.assert_not_called()
        assert not json.loads(probe._state_path().read_text())["cleaned"]

    def test_receipt_is_atomic_and_cannot_overwrite_old_evidence(self):
        path = Path(self.temporary.name) / "evidence" / "receipt.json"
        receipt = {"status": "succeeded", "runtimeVerified": True}
        probe.write_new_receipt(path, receipt)
        assert json.loads(path.read_text()) == receipt
        with pytest.raises(probe.ProbeError):
            probe.write_new_receipt(path, {"status": "changed"})
        assert json.loads(path.read_text()) == receipt


class ProbeProgramTests(OfflineCase):
    def execute_http(self, response=None, error=None):
        response = response or SimpleNamespace(status=200, read=lambda count: b'{"status":"ok"}')

        class ResponseContext:
            def __enter__(self):
                return response

            def __exit__(self, *_):
                return False

        opener = SimpleNamespace(open=lambda *_args, **_kwargs: ResponseContext())
        if error is not None:

            def fail(*_args, **_kwargs):
                raise error

            opener.open = fail
        with (
            patch.object(urllib.request, "build_opener", return_value=opener) as build,
            patch.object(os, "geteuid", return_value=65532, create=True),
            patch.object(signal, "SIGALRM", 14, create=True),
            patch.object(signal, "signal"),
            patch.object(signal, "alarm", create=True),
            patch.object(sys, "argv", ["-c", "https://" + self.revision["fqdn"] + "/health", "d" * 32, APP_IMAGE]),
        ):
            try:
                exec(compile(probe.PROBE_CODE, "<private-http-program>", "exec"), {"__name__": "__main__"})
            except SystemExit as result:
                assert isinstance(build.call_args.args[0], urllib.request.ProxyHandler)
                assert build.call_args.args[0].proxies == {}
                assert build.call_args.args[1].redirect_request(None, None, 302, "redirect", {}, "https://example.com") is None
                return result.code
        self.fail("Probe program must exit")

    def test_http_200_expected_json_passes(self):
        assert self.execute_http() == 0

    def test_bad_http_or_payload_times_out(self):
        cases = [(503, b'{"status":"ok"}'), (200, b'{"status":"failed"}'), (200, b"[]"), (200, b"bad-json"), (200, b"x" * 4097), (302, b'{"status":"ok"}')]
        for status, body in cases:
            self.clock.now = 0
            with self.subTest(status=status, length=len(body)):
                assert self.execute_http(SimpleNamespace(status=status, read=lambda _count, body=body: body)) != 0
                assert self.clock.now >= 180

    def test_network_tls_and_redirect_errors_fail_closed(self):
        errors = [urllib.error.URLError("TLS certificate validation failed"), ConnectionResetError("connection reset"), TimeoutError("timeout"), urllib.error.HTTPError("https://target", 302, "redirect", {}, None)]
        for error in errors:
            self.clock.now = 0
            with self.subTest(error=type(error).__name__):
                assert self.execute_http(error=error) != 0

    def test_root_user_is_rejected(self):
        with patch.object(os, "geteuid", return_value=0, create=True), pytest.raises(AssertionError):
            exec(compile(probe.PROBE_CODE, "<private-http-program>", "exec"), {"__name__": "__main__"})


def deployment_helper():
    path = HERE.parent.parent / "azure-pipelines.backend.yml"
    text = path.read_text(encoding="utf-8")
    marker = "cat > \"$RELEASE_DIR/deploy.py\" <<'PY'\n"
    source = text.split(marker, 1)[1].split("\n              PY", 1)[0]
    namespace = {"__name__": "offline_deployment_tests"}
    with patch.dict(sys.modules, {"private_probe": probe}):
        exec(compile(textwrap.dedent(source), str(path) + ":deploy.py", "exec"), namespace)
    return namespace


class DeploymentGateTests(OfflineCase):
    def setUp(self):
        super().setUp()
        self.helper = deployment_helper()
        self.observed = {
            **self.revision,
            "active": True,
            "state": "Provisioned",
            "health": "Healthy",
            "running": "ScaledToZero",
            "replicas": 0,
            "containers": [{"name": "app", "image": APP_IMAGE, "probes": self.helper["make_probes"]()}],
        }

    def observed_gate(self, revision):
        return self.helper["deployment_observed"](revision, APP_IMAGE, "app", REVISION)

    def test_healthy_scaled_to_zero_satisfies_only_deployment_predicate(self):
        with patch.object(probe, "verify") as http:
            assert self.observed_gate(self.observed)
        http.assert_not_called()
        assert "runtimeVerified" not in self.observed

    def test_healthy_running_revision_passes(self):
        for state in ("Running", "RunningAtMaxScale"):
            with self.subTest(state=state):
                assert self.observed_gate(dict(self.observed, running=state, replicas=1))

    def test_unhealthy_inactive_nonprovisioned_or_inconsistent_replica_states_rejected(self):
        changes = [{"health": "Unhealthy"}, {"active": False}, {"state": "Provisioning"}, {"running": "Failed"}, {"running": "Running", "replicas": 0}, {"running": "ScaledToZero", "replicas": 1}, {"replicas": True}, {"replicas": None}]
        for change in changes:
            with self.subTest(change=change):
                assert not self.observed_gate(dict(self.observed, **change))

    def test_wrong_revision_image_or_probe_never_passes(self):
        changes = [dict(self.observed, name="verikyb-dev--other"), dict(self.observed, containers=[{"name": "app", "image": "wrong", "probes": []}])]
        wrong_probe = copy.deepcopy(self.observed)
        wrong_probe["containers"][0]["probes"][0]["httpGet"]["path"] = "/docs"
        changes.append(wrong_probe)
        for revision in changes:
            with self.subTest(revision=revision), pytest.raises(SystemExit):
                self.observed_gate(revision)

    def test_observation_timeout_is_bounded(self):
        current = {"state": "Updating", "latest": REVISION, "ready": REVISION, "ingress": {"targetPort": 8000}}
        with patch.dict(self.helper, {"azure_json": lambda *_: current, "inspect": lambda *_: None, "preserved": lambda *_: None}), pytest.raises(SystemExit):
            self.helper["wait_for_deployment"]("url", "app", "env", {"registry": "registry"}, {"containers": [{"name": "app"}]}, APP_IMAGE, REVISION, 12)
        assert self.clock.now == 12

    def app_state(self, app="verikyb-dev"):
        vault = "https://example-vky.vault.azure.net/secrets/"
        return {
            "identity": {"principalId": "p", "type": "SystemAssigned"},
            "registries": [],
            "scale": {"minReplicas": 0, "maxReplicas": 1},
            "ingress": {"external": False, "targetPort": 80},
            "location": "Central India",
            "secrets": [{"name": name, "identity": "system", "keyVaultUrl": f"{vault}{app}-{name}", "hasInlineValue": False} for name in ("database-url", "api-token", "web-secret-key")],
            "containers": [
                {
                    "fields": ["name", "image", "resources", "env"],
                    "name": "app",
                    "resources": {"cpu": 1.5, "memory": "3Gi"},
                    "env": [{"name": name, "secretRef": ref, "hasInlineValue": False} for name, ref in self.helper["APPROVED_SETTINGS"].items()],
                    **dict.fromkeys(("mountCount", "commandCount", "argsCount", "probeHeaderCount"), 0),
                }
            ],
        }

    def test_release_keeps_the_approved_settings_as_references(self):
        for app in ("verikyb-dev", "verikyb-qa"):
            body = self.helper["plan_patch"](self.app_state(app), APP_IMAGE, "r1-a1", app)
            container = body["properties"]["template"]["containers"][0]
            assert container["env"] == [
                {"name": "VERIKYB_API_TOKEN", "secretRef": "api-token"},
                {"name": "VERIKYB_DATABASE_URL", "secretRef": "database-url"},
                {"name": "VERIKYB_WEB_SECRET_KEY", "secretRef": "web-secret-key"},
            ]
            assert container["resources"] == {"cpu": 1.5, "memory": "3Gi"}
            assert "secrets" not in body["properties"]["configuration"]

    def test_missing_extra_inline_or_foreign_settings_are_refused_without_their_values(self):
        def broken(change):
            state = self.app_state()
            change(state, state["secrets"], state["containers"][0]["env"])
            return state

        marker = "do-not-print"
        changes = {
            "no settings": lambda state, _s, env: (state.update(secrets=None), env.clear()),
            "missing variable": lambda _state, _s, env: env.pop(),
            "extra variable": lambda _state, _s, env: env.append({"name": marker, "secretRef": "api-token", "hasInlineValue": False}),
            "extra secret": lambda _state, s, _env: s.append(dict(s[0], name=marker)),
            "duplicate variable": lambda _state, _s, env: env.append(env[0]),
            "inline variable": lambda _state, _s, env: env[0].update(secretRef=None, hasInlineValue=True),
            "inline secret": lambda _state, s, _env: s[0].update(keyVaultUrl=None, hasInlineValue=True),
            "swapped alias": lambda _state, _s, env: env[0].update(secretRef="api-token"),
            "QA secret": lambda _state, s, _env: s[0].update(keyVaultUrl=s[0]["keyVaultUrl"].replace("-dev-", "-qa-")),
            "pinned version": lambda _state, s, _env: s[0].update(keyVaultUrl=s[0]["keyVaultUrl"] + "/" + marker),
            "other host": lambda _state, s, _env: s[0].update(keyVaultUrl=s[0]["keyVaultUrl"].replace("vault.azure.net", marker)),
            "two vaults": lambda _state, s, _env: s[0].update(keyVaultUrl=s[0]["keyVaultUrl"].replace("example-vky", "other-vky")),
            "other identity": lambda _state, s, _env: s[0].update(identity="/subscriptions/" + marker),
        }
        for name, change in changes.items():
            with self.subTest(name), pytest.raises(SystemExit) as refused:
                self.helper["plan_patch"](broken(change), APP_IMAGE, "r1-a1", "verikyb-dev")
            assert marker not in str(refused.value)

    def test_an_empty_value_beside_a_reference_is_not_an_inline_value(self):
        """Azure returned such empty values for Dev after a settings update by the Azure CLI."""
        jmespath = pytest.importorskip("jmespath")
        for value, inline in ((None, False), ("", False), ("do-not-print", True), (" ", True)):
            env = [{"name": "VERIKYB_API_TOKEN", "secretRef": "api-token", "value": value}]
            listing = {"properties": {"template": {"containers": [{"name": "app", "env": env}]}}}
            with self.subTest(value=value):
                row = jmespath.search(self.helper["APP_QUERY"], listing)["containers"][0]["env"][0]
                assert row == {"name": "VERIKYB_API_TOKEN", "secretRef": "api-token", "hasInlineValue": inline, "demoOff": False}

    def test_an_app_too_small_for_the_models_is_refused(self):
        state = self.app_state()
        state["containers"][0]["resources"] = {"cpu": 0.25, "memory": "0.5Gi"}
        with pytest.raises(SystemExit, match=r"1\.5 vCPU"):
            self.helper["plan_patch"](state, APP_IMAGE, "r1-a1", "verikyb-dev")

    def test_changed_secret_reference_after_deployment_is_refused(self):
        before, current = self.app_state(), self.app_state()
        self.helper["preserved"](before, current)
        current["secrets"].reverse()  # the order Azure returns them in means nothing
        self.helper["preserved"](before, current)
        current["secrets"][0]["keyVaultUrl"] += "x"
        with pytest.raises(SystemExit, match="references changed"):
            self.helper["preserved"](before, current)

    def public(self, *ranges, **changes):
        return {"external": True, "allowInsecure": False, "ipSecurityRestrictions": [{"name": "r", "action": "Allow", "ipAddressRange": address} for address in ranges], **changes}

    def test_dev_may_be_open_to_listed_addresses_only(self):
        check = self.helper["check_access"]
        assert check({"external": False}, "verikyb-dev", False) == check({"external": False}, "verikyb-qa", False) == "Internal only"
        assert check(self.public("8.8.8.8/32", "1.1.1.1"), "verikyb-dev", False) == "Approved IP addresses only (2)"

    def test_any_wider_access_is_refused_without_naming_an_address(self):
        rule = {"name": "r", "action": "Deny", "ipAddressRange": "8.8.8.8/32"}
        cases = {
            "no list": self.public(),
            "missing list": {"external": True},
            "everyone": self.public("0.0.0.0/0"),
            "a range": self.public("8.8.8.0/24"),
            "one bad among good": self.public("1.1.1.1/32", "8.8.8.0/31"),
            "private address": self.public("10.0.0.1/32"),
            "deny rule": self.public(ipSecurityRestrictions=[rule]),
            "not an address": self.public("8.8.8.8/32; x"),
            "a number": self.public(134744072.5),
            "empty": self.public(None),
            "too many": self.public(*(f"8.8.8.{n}/32" for n in range(11))),
            "plain HTTP": self.public("8.8.8.8/32", allowInsecure=True),
            "custom domain": self.public("8.8.8.8/32", customDomains=[{"name": "x"}]),
            "unknown": {"external": None},
        }
        for name, ingress in cases.items():
            with self.subTest(name), pytest.raises(SystemExit) as refused:
                self.helper["check_access"](ingress, "verikyb-dev", False)
            assert "8.8" not in str(refused.value)
        with pytest.raises(SystemExit, match="Internal ingress"):
            self.helper["check_access"](self.public("8.8.8.8/32"), "verikyb-qa", False)

    def without_demo(self, **changes):
        state = self.app_state()
        state["containers"][0]["env"].append({"name": "VERIKYB_DEMO_MODE", "secretRef": None, "hasInlineValue": True, "demoOff": True, **changes})
        return state

    def test_demo_sign_in_may_be_switched_off_and_stays_off(self):
        env = self.helper["plan_patch"](self.without_demo(), APP_IMAGE, "r1-a1", "verikyb-dev")["properties"]["template"]["containers"][0]["env"]
        assert env[-1] == {"name": "VERIKYB_DEMO_MODE", "value": "false"}
        assert [row["name"] for row in env[:-1]] == sorted(self.helper["APPROVED_SETTINGS"])

    def test_any_other_demo_setting_is_refused(self):
        twice = self.without_demo()
        twice["containers"][0]["env"].append(twice["containers"][0]["env"][-1])
        for state in (self.without_demo(demoOff=False), self.without_demo(demoOff=None), self.without_demo(secretRef="api-token"), twice):
            with pytest.raises(SystemExit, match="VERIKYB_DEMO_MODE may only be false"):
                self.helper["plan_patch"](state, APP_IMAGE, "r1-a1", "verikyb-dev")

    def test_only_the_exact_word_false_counts_as_demo_off(self):
        jmespath = pytest.importorskip("jmespath")
        rows = [("VERIKYB_DEMO_MODE", value) for value in ("false", "true", "False", "0", "", None)] + [("OTHER", "false")]
        app = {"properties": {"template": {"containers": [{"name": "app", "env": [{"name": name, "value": value} for name, value in rows]}]}}}
        found = jmespath.search(self.helper["APP_QUERY"], app)["containers"][0]["env"]
        assert [row["demoOff"] for row in found] == [True] + [False] * 6
        assert all(set(row) == {"name", "secretRef", "hasInlineValue", "demoOff"} for row in found)

    def test_dev_may_be_public_only_when_everyone_needs_a_password(self):
        check, passwords = self.helper["check_access"], self.helper["passwords_required"]
        assert passwords(self.without_demo()) is True
        assert passwords(self.app_state()) is passwords(self.without_demo(demoOff=False)) is False
        assert check(self.public(), "verikyb-dev", True) == "Public, password required"
        assert check(self.public("8.8.8.8/32"), "verikyb-dev", True) == "Approved IP addresses only (1)"
        refused = {
            "demo sign-in on": (self.public(), "verikyb-dev", False),
            "QA": (self.public(), "verikyb-qa", True),
            "a range": (self.public("0.0.0.0/0"), "verikyb-dev", True),
            "plain HTTP": (self.public(allowInsecure=True), "verikyb-dev", True),
            "custom domain": (self.public(customDomains=[{"name": "x"}]), "verikyb-dev", True),
        }
        for name, arguments in refused.items():
            with self.subTest(name), pytest.raises(SystemExit):
                check(*arguments)

    def test_demo_sign_in_switched_on_during_deployment_is_refused(self):
        with pytest.raises(SystemExit, match="references changed"):
            self.helper["preserved"](self.without_demo(), self.without_demo(demoOff=False))

    def test_a_changed_address_list_during_deployment_is_refused(self):
        before, current = self.app_state(), self.app_state()
        before["ingress"], current["ingress"] = self.public("8.8.8.8/32"), self.public("8.8.8.8/32", "1.1.1.1/32")
        with pytest.raises(SystemExit, match="ingress settings changed"):
            self.helper["preserved"](before, current)

    def main_fixture(self):
        release_dir = Path(self.temporary.name) / "release"
        release_dir.mkdir()
        release = {
            "subscriptionId": SUBSCRIPTION,
            "registry": "verikybacrps2026.azurecr.io",
            "privateProbeImage": PROBE_IMAGE,
            "sourceRepository": "APLonly/verikyb",
            "sourceCommit": "c" * 40,
            "sourceTree": "d" * 40,
            "sourceBranch": "refs/heads/main",
            "repositoryId": "repository",
            "ciDefinitionId": 1,
            "ciRunId": 79,
            "cdDefinitionId": "3",
            "cdRunId": "87",
            "digest": "sha256:" + "b" * 64,
            "imageReference": APP_IMAGE,
        }
        (release_dir / "release.json").write_text(json.dumps(release), encoding="utf-8")
        evidence = Path(self.temporary.name) / "dev-evidence"
        patch.dict(os.environ, {"RELEASE_DIR": str(release_dir), "TARGET_APP": "verikyb-dev", "DEV_EVIDENCE_DIR": str(evidence)}).start()
        patch.dict(
            self.helper,
            {
                "validate_release": lambda *_: APP_IMAGE,
                "azure_json": lambda *_: {"containers": [{"name": "app"}], "ingress": {"external": False}},
                "inspect": lambda *_: None,
                "plan_patch": lambda *_: {},
                "wait_for_deployment": lambda *_: self.observed,
            },
        ).start()
        patch.object(probe, "prepare", return_value=self.configuration).start()
        patch.object(probe.subprocess, "check_output", return_value=SUBSCRIPTION).start()
        self.cli.side_effect = None
        self.cli.return_value = SimpleNamespace(stdout="")
        return evidence / "dev-verified.json"

    def test_failed_private_http_cannot_create_runtime_receipt(self):
        receipt = self.main_fixture()
        with patch.object(probe, "verify", side_effect=probe.ProbeError("private HTTP failed")), pytest.raises(probe.ProbeError):
            self.helper["main"]()
        assert not receipt.exists()

    def test_post_http_security_recheck_failure_cannot_create_receipt(self):
        receipt = self.main_fixture()
        valid = {"status": "succeeded", "revision": REVISION, "imageReference": APP_IMAGE}
        checks = iter([self.observed, SystemExit("app changed")])

        def wait(*_):
            value = next(checks)
            if isinstance(value, BaseException):
                raise value
            return value

        with patch.object(probe, "verify", return_value=valid), patch.dict(self.helper, {"wait_for_deployment": wait}), pytest.raises(SystemExit):
            self.helper["main"]()
        assert not receipt.exists()

    def test_success_receipt_requires_private_proof_and_records_both_verifications(self):
        receipt = self.main_fixture()
        valid = {"status": "succeeded", "revision": REVISION, "imageReference": APP_IMAGE}
        with patch.object(probe, "verify", return_value=valid):
            self.helper["main"]()
        value = json.loads(receipt.read_text())
        assert value["deploymentVerified"] is True
        assert value["runtimeVerified"] is True
        assert value["runtimeProbe"] == valid


class UatEvidenceTests(unittest.TestCase):
    def setUp(self):
        path = HERE.parent / "uat" / "sync.sh"
        code = path.read_text(encoding="utf-8").split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
        self.helper = {"__name__": "offline_uat_tests"}
        exec(compile(code, str(path) + ":embedded", "exec"), self.helper)
        self.release = {
            "sourceRepository": "APLonly/verikyb",
            "sourceCommit": "c" * 40,
            "sourceTree": "d" * 40,
            "sourceBranch": "refs/heads/main",
            "repositoryId": "repository",
            "ciDefinitionId": 1,
            "ciRunId": 79,
            "ciStatus": "completed",
            "ciResult": "succeeded",
            "cdRunId": "87",
            "cdDefinitionId": "3",
            "uatSyncRequested": True,
            "registry": "verikybacrps2026.azurecr.io",
            "imageRepository": "verikyb-backend",
            "digest": "sha256:" + "b" * 64,
            "imageReference": APP_IMAGE,
        }
        self.environment = {"BUILD_REASON": "Manual", "BUILD_SOURCEVERSION": "c" * 40, "BUILD_SOURCEBRANCH": "refs/heads/main", "CI_RUN_ID": "79", "CI_DEFINITION_ID": "1", "BUILD_BUILDID": "87", "SYSTEM_DEFINITIONID": "3", "BUILD_REPOSITORY_ID": "repository"}
        self.dev = dict(self.release, status="succeeded", deploymentVerified=True, runtimeVerified=True, healthVerified=True, targetApp="verikyb-dev", healthEndpoint="/health", revision=REVISION, releaseSha256="release-hash")
        self.dev["runtimeProbe"] = {"status": "succeeded", "method": "aca-private-revision-http", "revision": REVISION, "imageReference": APP_IMAGE, "sourceCommit": "c" * 40, "cdRunId": "87"}

    def evidence(self, release=None, dev=None, environment=None):
        self.helper["validate_evidence"](release or self.release, dev or self.dev, environment or self.environment, "release-hash")

    def test_ci_definition_1_and_private_evidence_accepted(self):
        self.evidence()

    def test_outdated_or_missing_ci_definition_rejected(self):
        with pytest.raises(SystemExit):
            self.evidence(release=dict(self.release, ciDefinitionId=2))
        for value in ("", "0", "2", "$(ciDefinitionId)"):
            with self.subTest(value=value), pytest.raises(SystemExit):
                self.evidence(environment=dict(self.environment, CI_DEFINITION_ID=value))

    def test_missing_or_mismatched_private_runtime_evidence_rejected(self):
        for key in ("runtimeVerified", "deploymentVerified", "healthVerified", "runtimeProbe"):
            dev = copy.deepcopy(self.dev)
            dev.pop(key)
            with self.subTest(key=key), pytest.raises(SystemExit):
                self.evidence(dev=dev)
        for key in ("status", "method", "revision", "imageReference", "sourceCommit", "cdRunId"):
            dev = copy.deepcopy(self.dev)
            dev["runtimeProbe"][key] = "unexpected"
            with self.subTest(key=key), pytest.raises(SystemExit):
                self.evidence(dev=dev)

    def test_qa_requires_explicit_request_and_provenance(self):
        with patch.dict(os.environ, {"PROMOTE_QA": "false"}), pytest.raises(SystemExit):
            self.helper["validate_provenance"]({}, self.release, self.dev, "release-hash", "dev-hash")


if __name__ == "__main__":
    unittest.main()

"""Bounded private HTTP verification through a dedicated, pre-created ACA Job.

Importing this module performs no network operations. All Azure operations are
explicitly invoked by the protected CD deployment job, using its existing login.
"""

import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

API_VERSION = "2025-01-01"
API = "?api-version=" + API_VERSION
MANAGEMENT = "https://management.azure.com"
JOB = "verikyb-health-probe"
TERMINAL = {"Succeeded", "Failed", "Stopped"}
BASE_COMMAND = ["/usr/bin/python3.13", "-I", "-B", "-c", "raise SystemExit('Reviewed execution override required')"]

# Python 3.13 standard library only; no shell, package installation or credentials.
# An execution can exit successfully only after this exact program observes HTTP
# 200 and the expected JSON response. Its command, args, image and nonce are
# subsequently compared with the execution template returned by ARM.
PROBE_CODE = r"""import http.client
import json
import os
import re
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

assert os.geteuid() != 0, "Non-root probe required"
assert len(sys.argv) == 4, "Expected URL, correlation and app image"
url, nonce, app_image = sys.argv[1:]
parts = urllib.parse.urlsplit(url)
assert (parts.scheme == "https" and parts.hostname
        and parts.hostname.endswith(".azurecontainerapps.io")
        and not parts.username and not parts.password and parts.port in (None, 443)
        and parts.path == "/health" and not parts.query and not parts.fragment), "Invalid target"
assert re.fullmatch(r"[0-9a-f]{32}", nonce), "Invalid correlation"
assert re.fullmatch(r"[^\s]+@sha256:[0-9a-f]{64}", app_image), "Invalid app digest"

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

# HTTPS uses the default certificate/hostname validation. Do not inherit proxies.
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
# Enforce a wall-clock cap even if DNS or a response body stalls between reads.
signal.signal(signal.SIGALRM, lambda *_: sys.exit("Private /health deadline exceeded"))
signal.alarm(180)
deadline = time.monotonic() + 180
while time.monotonic() < deadline:
    try:
        request = urllib.request.Request(url, headers={"Cache-Control": "no-cache", "Connection": "close"})
        with opener.open(request, timeout=min(10, deadline - time.monotonic())) as response:
            body = response.read(4097)
            if response.status == 200 and len(body) <= 4096:
                payload = json.loads(body)
                if isinstance(payload, dict) and payload.get("status") == "ok":
                    raise SystemExit(0)
    except (OSError, ValueError, http.client.HTTPException):
        pass
    time.sleep(max(0, min(2, deadline - time.monotonic())))
raise SystemExit("Private /health verification timed out or returned an invalid response")
"""
COMMAND = ["/usr/bin/python3.13", "-I", "-B", "-c", PROBE_CODE]

# Project only non-secret metadata. Never request listSecrets or log CLI output.
JOB_QUERY = """{
  shape:type(@) == 'object' && type(properties) == 'object'
    && type(properties.configuration) == 'object' && type(properties.template) == 'object'
    && contains(`[\"array\",\"null\"]`, type(properties.configuration.secrets))
    && contains(`[\"array\",\"null\"]`, type(properties.configuration.registries))
    && contains(`[\"array\",\"null\"]`, type(properties.template.volumes))
    && contains(`[\"array\",\"null\"]`, type(properties.template.initContainers)),
  id:id,location:location,environment:properties.environmentId,
  identity:identity.type,userIdentities:length(keys(identity.userAssignedIdentities || `{}`)),
  profile:properties.workloadProfileName,trigger:properties.configuration.triggerType,
  timeout:properties.configuration.replicaTimeout,retry:properties.configuration.replicaRetryLimit,
  parallelism:properties.configuration.manualTriggerConfig.parallelism,
  completions:properties.configuration.manualTriggerConfig.replicaCompletionCount,
  secrets:length(properties.configuration.secrets || `[]`),
  registries:length(properties.configuration.registries || `[]`),
  volumes:length(properties.template.volumes || `[]`),
  initContainers:length(properties.template.initContainers || `[]`),
  containers:properties.template.containers[].{
    shape:contains(`[\"array\",\"null\"]`, type(args))
      && contains(`[\"array\",\"null\"]`, type(env))
      && contains(`[\"array\",\"null\"]`, type(volumeMounts)),
    fields:keys(@),name:name,image:image,command:command,
    args:length(args || `[]`),env:length(env || `[]`),mounts:length(volumeMounts || `[]`),
    cpu:resources.cpu,memory:resources.memory
  }
}"""


class ProbeError(RuntimeError):
    """Fail-closed error whose message contains no ARM response or credentials."""


def require(condition, message):
    if not condition:
        raise ProbeError(message)


def _root():
    subscription = os.environ.get("EXPECTED_SUBSCRIPTION", "")
    require(re.fullmatch(r"[0-9a-fA-F-]{36}", subscription) is not None, "Invalid expected subscription.")
    try:
        uuid.UUID(subscription)
    except ValueError:
        raise ProbeError("Invalid expected subscription.") from None
    require(os.environ.get("RESOURCE_GROUP") == "verikyb-rg", "Unexpected resource group.")
    return f"{MANAGEMENT}/subscriptions/{subscription}/resourceGroups/verikyb-rg/providers/Microsoft.App"


def _image():
    image = os.environ.get("PRIVATE_PROBE_IMAGE", "")
    require(re.fullmatch(r"gcr\.io/distroless/python3-debian13:nonroot@sha256:[0-9a-f]{64}", image) is not None, "Set the reviewed immutable non-root probe image.")
    return image


def _owner():
    return {key: os.environ[key] for key in ("BUILD_BUILDID", "SYSTEM_JOBID", "SYSTEM_JOBATTEMPT", "BUILD_SOURCEVERSION")}


def _state_path():
    root = Path(os.environ["AGENT_TEMPDIRECTORY"]).resolve()
    directory = Path(os.environ["PRIVATE_PROBE_STATE_DIR"]).resolve()
    require(directory != root and root in directory.parents, "Probe state must remain inside the agent temporary directory.")
    return directory / "probe.json"


def _atomic_write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(value, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_new_receipt(path, receipt):
    """The caller must complete all deployment, HTTP and cleanup gates first."""
    path = Path(path)
    require(not path.exists(), "A receipt already exists for this attempt; refusing to reuse or overwrite evidence.")
    _atomic_write(path, receipt)


def _arm(method, url, deadline, body=None, query=None):
    parts = urlsplit(url)
    require(parts.scheme == "https" and parts.netloc == "management.azure.com" and not parts.fragment and parts.path.casefold().startswith(urlsplit(_root()).path.casefold() + "/"), "Unexpected ARM request scope.")
    require(parse_qs(parts.query).get("api-version") == [API_VERSION], "Unexpected ARM API version.")
    remaining = deadline - time.monotonic()
    require(remaining > 0, "Probe operation timed out.")
    command = ["az", "rest", "--method", method, "--url", url, "--output", "json", "--only-show-errors"]
    if body is not None:
        command += ["--body", json.dumps(body, separators=(",", ":"))]
    if query is not None:
        command += ["--query", query]
    try:
        result = subprocess.run(command, check=True, capture_output=True, text=True, timeout=min(20, remaining))
        return json.loads(result.stdout) if result.stdout.strip() else None
    except (OSError, subprocess.SubprocessError, ValueError) as _error:
        # Never include exception strings: they can contain request/response data.
        raise ProbeError("Azure probe metadata/action failed or returned malformed JSON; inspect the named execution before retrying.") from None


def prepare(root, environment_id):
    """Read-only Job/environment preflight; call before changing the app."""
    require(root.casefold() == _root().casefold(), "Unexpected probe resource scope.")
    image = _image()
    job_url = root + "/jobs/" + JOB
    deadline = time.monotonic() + 60
    state = _arm("get", job_url + API, deadline, query=JOB_QUERY)
    require(isinstance(state, dict) and state.get("shape") is True, "Missing or malformed private probe Job metadata.")
    require(isinstance(state.get("id"), str) and state["id"].casefold() == urlsplit(job_url).path.casefold(), "Unexpected private probe Job ID.")
    require(isinstance(state.get("environment"), str) and state["environment"].casefold() == environment_id.casefold(), "Probe Job must use the existing app environment.")
    require(state.get("location", "").casefold() in ("centralindia", "central india"), "Unexpected probe region.")
    require(state.get("identity") in (None, "None") and state.get("profile") == "Consumption" and state.get("trigger") == "Manual", "Probe Job must be manual, Consumption and identity-free.")
    for key in ("userIdentities", "secrets", "registries", "volumes", "initContainers", "retry"):
        require(type(state.get(key)) is int and state[key] == 0, "Probe Job contains unexpected identities, secrets, storage, registries or retries.")
    require(all(type(state.get(key)) is int and state[key] == expected for key, expected in (("timeout", 240), ("parallelism", 1), ("completions", 1))), "Probe Job execution limits differ from the reviewed definition.")
    containers = state.get("containers")
    require(isinstance(containers, list) and len(containers) == 1 and isinstance(containers[0], dict), "Expected one probe container.")
    container = containers[0]
    require(container.get("shape") is True and isinstance(container.get("fields"), list) and set(container["fields"]) <= {"name", "image", "command", "args", "resources", "env", "volumeMounts"}, "Unknown or malformed probe container settings require review.")
    require(
        container.get("name") == "probe" and container.get("image") == image and container.get("command") == BASE_COMMAND and all(type(container.get(k)) is int and container[k] == 0 for k in ("args", "env", "mounts")) and container.get("cpu") == 0.25 and container.get("memory") == "0.5Gi",
        "Private probe container differs from the reviewed definition.",
    )
    domain = _arm("get", root + "/managedEnvironments/verikyb-env" + API, deadline, query="properties.defaultDomain")
    require(isinstance(domain, str) and re.fullmatch(r"[a-z0-9.-]+\.azurecontainerapps\.io", domain) is not None, "Unexpected private environment domain.")
    return {"job_url": job_url, "probe_image": image, "domain": domain}


def _literal(value):
    return "`" + json.dumps(value, separators=(",", ":")).replace("`", r"\`") + "`"


def _expected(state):
    return {"name": "probe", "image": state["probe_image"], "command": COMMAND, "args": [state["target"], state["nonce"], state["app_image"]], "env": [], "resources": {"cpu": 0.25, "memory": "0.5Gi"}}


def _scan(state, deadline):
    expected = _expected(state)
    selector = f"properties.template.containers[0].args[1] == {_literal(state['nonce'])}"
    if state.get("hint") is not None:
        selector += " || name == " + _literal(state["hint"])
    container = "properties.template.containers[0]"
    conditions = [
        "length(properties.template.containers || `[]`) == `1`",
        'contains(`["array","null"]`, type(properties.template.initContainers))',
        "length(properties.template.initContainers || `[]`) == `0`",
        f"{container}.name == {_literal(expected['name'])}",
        f"{container}.image == {_literal(expected['image'])}",
        f"{container}.command == {_literal(expected['command'])}",
        f"{container}.args == {_literal(expected['args'])}",
        f'contains(`["array","null"]`, type({container}.env))',
        f"length({container}.env || `[]`) == `0`",
        f"{container}.resources.cpu == `0.25`",
        f'{container}.resources.memory == `"0.5Gi"`',
        f'contains(`["ContainerImage",null]`, {container}.imageType)',
    ]
    query = "{value:value[?" + selector + "].{name:name,id:id,status:properties.status,owned:(" + f"properties.template.containers[0].args[1] == {_literal(state['nonce'])}" + "),ok:(" + " && ".join(conditions) + "),fields:keys(properties.template.containers[0])},nextLink:nextLink}"
    url = state["job_url"] + "/executions" + API
    rows = []
    for _ in range(5):
        response = _arm("get", url, deadline, query=query)
        require(isinstance(response, dict) and isinstance(response.get("value"), list), "Malformed probe execution list.")
        rows.extend(response["value"])
        continuation = response.get("nextLink")
        if continuation is None:
            return rows
        require(isinstance(continuation, str), "Malformed probe execution continuation.")
        parts = urlsplit(continuation)
        require(parts.scheme == "https" and parts.netloc == "management.azure.com" and parts.path.casefold() == urlsplit(state["job_url"] + "/executions").path.casefold() and not parts.fragment, "Unexpected probe execution continuation scope.")
        url = continuation
    raise ProbeError("Probe execution pagination exceeded its bounded limit.")


def _execution(row, state):
    require(isinstance(row, dict) and isinstance(row.get("name"), str) and re.fullmatch(r"[-\w.()]+", row["name"], flags=re.ASCII) is not None, "Unexpected probe execution name.")
    # Some documented List examples omit id. If present it must be exact.
    expected_id = urlsplit(state["job_url"]).path + "/executions/" + row["name"]
    require(row.get("id") is None or (isinstance(row["id"], str) and row["id"].casefold() == expected_id.casefold()), "Unexpected probe execution ID.")
    return row["name"]


def _load_state():
    path = _state_path()
    if not path.exists():
        return None
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as _error:
        raise ProbeError("Malformed private probe cleanup state.") from None
    require(
        isinstance(state, dict) and state.get("owner") == _owner() and state.get("job_url") == _root() + "/jobs/" + JOB and state.get("probe_image") == _image() and isinstance(state.get("nonce"), str) and re.fullmatch(r"[0-9a-f]{32}", state["nonce"]) is not None,
        "Probe cleanup state belongs to another attempt or resource.",
    )
    return state


def cleanup():
    """Stop only this attempt's exact executions; never stop all or delete a Job."""
    state = _load_state()
    if state is None or state.get("cleaned") is True:
        return
    deadline = time.monotonic() + 45
    requested = set()
    while time.monotonic() < deadline:
        rows = _scan(state, deadline)
        # A Start response hint detects identity mismatches but never establishes
        # ownership. A malformed hint must not authorize stopping another run.
        for row in rows:
            _execution(row, state)
            require(row.get("owned") is True, "Probe execution ownership is unconfirmed; refusing to stop or accept another attempt's execution.")
        if rows and all(isinstance(row, dict) and row.get("status") in TERMINAL for row in rows):
            for row in rows:
                _execution(row, state)
            state["cleaned"] = True
            _atomic_write(_state_path(), state)
            return
        for row in rows:
            name = _execution(row, state)
            if row.get("status") not in TERMINAL and name not in requested:
                _arm("post", state["job_url"] + "/executions/" + name + "/stop" + API, deadline)
                requested.add(name)
        time.sleep(max(0, min(2, deadline - time.monotonic())))
    # Empty discovery after an ambiguous POST is uncertain, not proof of cleanup.
    # The server-side replicaTimeout=240/retries=0 is the backstop if agents die.
    raise ProbeError("Could not confirm this attempt's probe execution is terminal; inspect its correlation before retrying. The Job replica timeout remains the cost backstop.")


def verify(configuration, revision, app_image):
    """Start once and return proof only after exact-template successful execution."""
    name, fqdn = revision.get("name"), revision.get("fqdn")
    require(isinstance(name, str) and re.fullmatch(r"verikyb-(dev|qa)--[a-z0-9-]+", name) is not None, "Unexpected revision name.")
    # ACA revision FQDNs can include .internal. before the environment domain.
    require(isinstance(fqdn, str) and fqdn in (name + "." + configuration["domain"], name + ".internal." + configuration["domain"]), "Revision FQDN is outside the expected private environment or revision.")
    require(re.fullmatch(r"verikybacrps2026\.azurecr\.io/verikyb-backend@sha256:[0-9a-f]{64}", app_image) is not None, "Unexpected immutable app image.")
    require(not _state_path().exists(), "Probe state already exists for this attempt; do not reuse release evidence.")
    state = {**configuration, "owner": _owner(), "nonce": uuid.uuid4().hex, "target": "https://" + fqdn + "/health", "revision": name, "app_image": app_image, "hint": None, "cleaned": False}
    _atomic_write(_state_path(), state)  # Persist ownership before the non-idempotent Start.
    deadline = time.monotonic() + 300
    pending = None
    try:
        # Exactly one Start. 202 may have no body; discover by the random nonce.
        started = _arm("post", state["job_url"] + "/start" + API, deadline, body={"containers": [_expected(state)], "initContainers": []})
        if started is not None:
            require(isinstance(started, dict) and isinstance(started.get("id"), str), "Malformed probe Start response.")
            state["hint"] = _execution(started, state)
            _atomic_write(_state_path(), state)
        while time.monotonic() < deadline:
            rows = _scan(state, deadline)
            require(len(rows) <= 1, "Multiple probe executions match this attempt; refusing ambiguous evidence.")
            if rows:
                row = rows[0]
                execution = _execution(row, state)
                require(state["hint"] in (None, execution), "Probe execution identity changed.")
                require(row.get("owned") is True and row.get("ok") is True and isinstance(row.get("fields"), list) and set(row["fields"]) <= {"name", "image", "resources", "command", "args", "env", "imageType"}, "Probe execution template does not match the approved private HTTP program.")
                state["hint"] = execution
                _atomic_write(_state_path(), state)
                if row.get("status") == "Succeeded":
                    return {
                        "method": "aca-private-revision-http",
                        "status": "succeeded",
                        "jobResourceId": urlsplit(state["job_url"]).path,
                        "execution": execution,
                        "correlation": state["nonce"],
                        "revision": name,
                        "imageReference": app_image,
                        "sourceCommit": os.environ["BUILD_SOURCEVERSION"],
                        "cdRunId": os.environ["BUILD_BUILDID"],
                        "deploymentAttempt": os.environ["SYSTEM_JOBATTEMPT"],
                        "target": state["target"],
                        "probeImage": state["probe_image"],
                        "probeProgramSha256": hashlib.sha256(PROBE_CODE.encode()).hexdigest(),
                        "verifiedAtUtc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    }
                require(row.get("status") in ("Running", "Processing"), "Private probe execution failed, stopped or entered an unexpected state.")
            time.sleep(max(0, min(3, deadline - time.monotonic())))
        raise ProbeError("Private HTTP runtime verification timed out; no successful receipt is permitted.")
    except ProbeError as error:
        pending = error
        raise
    finally:
        # Cleanup failure also prevents a successful return/receipt, but never hides the first error.
        try:
            cleanup()
        except ProbeError as cleanup_error:
            if pending is None:
                raise
            raise ProbeError(f"{pending} Cleanup also failed: {cleanup_error}") from None

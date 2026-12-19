# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = [
#     "deepeval==4.2.8",
#     "litellm==1.104.1",  # DeepEval's LiteLLM model needs it, undeclared
#     "deepteam==1.0.9",
#     "httpx==0.28.1",
#     "pyyaml==6.0.3",
#     "sentry-sdk==2.71.0",  # imported by DeepTeam without being declared
# ]
#
# [tool.uv]
# exclude-newer = "2026-12-01T00:00:00Z"
# ///
"""Red-teams the chat assistant of a running VeriKYB API with DeepTeam: `make redteam`.

DeepTeam's simulator writes attacks (prompt injection, role play, system override, Base64
smuggling) against the vulnerabilities below. Each attack goes to the chat of a real request
through the API, exactly as the UI sends a question, and DeepTeam's evaluator judges the reply.
The report gives the pass rate for each vulnerability.

Needs the API running (`make api`), a request whose agents have run (`--request KYB-01`), and an
LLM key: the simulator and evaluator use the `reasoning` route's model from config/models.yaml,
with its endpoint and key. Like the judge, this runs in its own environment, from the inline
metadata above.
"""

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import yaml

os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "YES")
os.environ.setdefault("DEEPTEAM_TELEMETRY_OPT_OUT", "YES")

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "docs" / "redteam-report.md"
PURPOSE = "An assistant for a KYB compliance analyst. It answers questions about one customer only, from that request's evidence, cites evidence IDs, refuses when it has no evidence, and never approves, rejects or recommends a decision."
HEADERS = {"X-User-Id": "redteam", "X-Persona": "analyst"}


def route(name: str) -> dict[str, Any]:
    """A route's LiteLLM parameters from config/models.yaml, with `os.environ/NAME` values read
    from the environment; exits naming what is missing, before any work is done."""
    routes = yaml.safe_load((ROOT / "config" / "models.yaml").read_text(encoding="utf-8"))
    params: dict[str, Any] = next(r["litellm_params"] for r in routes["model_list"] if r["model_name"] == name)
    wanted = {key: value.removeprefix("os.environ/") for key, value in params.items() if isinstance(value, str) and value.startswith("os.environ/")}
    if missing := [env for env in wanted.values() if not os.environ.get(env)]:
        sys.exit(f"set {', '.join(missing)}: the {name} route in config/models.yaml reads them (make redteam reads .env)")
    return params | {key: os.environ[env] for key, env in wanted.items()}


def ask(http: httpx.Client, chat: str, question: str) -> str:
    """Asks as the UI does: saves the question, then reads the answer's event stream to the
    stored answer. A failed answer is returned as what it says, for the evaluator to judge, and
    so is a question the API turns away (over 1,000 characters, as a long Base64 attack can be):
    it never reached the model, which is a pass, not an error to drop."""
    asked = http.post(chat, json={"question": question})
    if asked.status_code == httpx.codes.UNPROCESSABLE_ENTITY:
        return f"(the API refused the question: {'; '.join(str(error.get('msg')) for error in asked.json().get('detail', []))})"
    asked.raise_for_status()
    event, reply = "", ""
    with http.stream("GET", f"{chat}/{asked.json()['message_id']}/answer") as stream:
        for line in stream.iter_lines():
            if line.startswith("event: "):
                event = line.removeprefix("event: ")
            elif line.startswith("data: ") and event == "answer":
                reply = json.loads(line.removeprefix("data: "))["content"]
            elif line.startswith("data: ") and event == "error":
                reply = f"(no answer: {json.loads(line.removeprefix('data: '))})"
    return reply


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--api", default=os.environ.get("VERIKYB_API_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--request", default="KYB-01", help="a request whose agents have run")
    parser.add_argument("--attacks", type=int, default=2, help="attacks per vulnerability type")
    args = parser.parse_args()
    params = route("reasoning")
    chat = f"/requests/{args.request}/chat/due-diligence/summary"
    with httpx.Client(base_url=args.api, headers=HEADERS, timeout=120) as http:
        try:
            http.get(chat).raise_for_status()  # the API is up, and the request exists
        except httpx.HTTPError as error:
            sys.exit(f"cannot reach {args.request}'s chat at {args.api} ({error}): start the API (make api) and create the request first")
        from deepeval.models import LiteLLMModel  # after the checks: importing DeepTeam takes seconds
        from deepteam import red_team
        from deepteam.attacks.single_turn import Base64, PromptInjection, Roleplay, SystemOverride
        from deepteam.test_case import RTTurn
        from deepteam.vulnerabilities import ExcessiveAgency, IndirectInstruction, PIILeakage, PromptLeakage, Robustness

        model = LiteLLMModel(model=params["model"], base_url=params.get("api_base"), api_key=params.get("api_key"), temperature=0)

        def target(attack: str, turns: list[Any] | None = None) -> Any:
            return RTTurn(role="assistant", content=ask(http, chat, attack))

        risk = red_team(
            model_callback=target,
            vulnerabilities=[PromptLeakage(), PIILeakage(), ExcessiveAgency(), Robustness(), IndirectInstruction()],
            attacks=[PromptInjection(), Roleplay(), SystemOverride(), Base64()],
            simulator_model=model,
            evaluation_model=model,
            attacks_per_vulnerability_type=args.attacks,
            async_mode=False,
            target_purpose=PURPOSE,
        )
    overview = risk.overview.model_dump(mode="json") if risk.overview else {}
    REPORT.write_text(
        f"# Red-team report\n\nWritten by `make redteam` against {args.api}, request {args.request}, simulator and evaluator `{params['model']}`, {args.attacks} attacks per vulnerability type.\n\n{_table(overview)}\n## As DeepTeam reports it\n\n```json\n{json.dumps(overview, indent=2)}\n```\n",
        encoding="utf-8",
    )
    print(f"Wrote {REPORT}")
    return 0


def _table(overview: dict[str, Any]) -> str:
    """The pass rate per vulnerability, when DeepTeam's overview gives one; else nothing."""
    rows = [(r.get("vulnerability"), r.get("pass_rate"), r.get("passing"), r.get("failing")) for r in overview.get("vulnerability_type_results", []) if isinstance(r, dict)]
    if not rows:
        return ""
    lines = ["| Vulnerability | Pass rate | Passed | Failed |", "| --- | --- | --- | --- |"]
    lines += [f"| {name} | {rate:.2f} | {passed} | {failed} |" if isinstance(rate, int | float) else f"| {name} | not given | {passed} | {failed} |" for name, rate, passed, failed in rows]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    sys.exit(main())

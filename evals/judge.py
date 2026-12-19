# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = [
#     "deepeval==4.2.8",
#     "litellm==1.104.1",  # DeepEval's LiteLLM model needs it, undeclared
#     "pyyaml==6.0.3",
# ]
#
# [tool.uv]
# exclude-newer = "2026-12-01T00:00:00Z"
# ///
"""LLM-as-judge for report faithfulness: `make judge`, after `make evals`, with an LLM key.

Each report claim is judged against the evidence it cites, two ways:
- DeepEval's FaithfulnessMetric: the share of the claim's statements the evidence supports;
- a rubric, DeepEval's G-Eval with written criteria, which says supported or not.

The rubric is validated first, on the twenty claims labelled by hand in evals/judge/labels.yaml:
its verdicts on real reports count only when it agrees with those labels at least 80% of the time.
Until every case is labelled (by a person: a model's labels would validate a model against a
model), the agreement is reported as not measured and no claim is scored.

This runs in its own environment, from the inline metadata above: DeepEval pins dependencies the
project's clash with, and installs pytest plugins that must not load in the test suite. It reads the
claims `make evals` exported, and the judge model from the `reasoning` route in config/models.yaml,
with that route's endpoint and key, which DeepEval calls through LiteLLM.
"""

import json
import os
import sys
from pathlib import Path
from typing import Any

import yaml

os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "YES")

ROOT = Path(__file__).resolve().parents[1]
CLAIMS = ROOT / "evals" / "out" / "report_claims.json"
LABELS = ROOT / "evals" / "judge" / "labels.yaml"
REPORT = ROOT / "docs" / "judge-report.md"
PASS = 0.5  # a rubric score at or above this means "supported"
AGREEMENT_NEEDED = 0.8
CRITERIA = "Decide whether the evidence states everything the claim says. A claim that adds anything the evidence does not state (a number, a role, a conclusion, a stronger word than the evidence uses) is not supported, even if it is plausible."


def route(name: str) -> dict[str, Any]:
    """A route's LiteLLM parameters from config/models.yaml, with `os.environ/NAME` values read
    from the environment; exits naming what is missing, before any work is done."""
    routes = yaml.safe_load((ROOT / "config" / "models.yaml").read_text(encoding="utf-8"))
    params: dict[str, Any] = next(r["litellm_params"] for r in routes["model_list"] if r["model_name"] == name)
    wanted = {key: value.removeprefix("os.environ/") for key, value in params.items() if isinstance(value, str) and value.startswith("os.environ/")}
    if missing := [env for env in wanted.values() if not os.environ.get(env)]:
        sys.exit(f"set {', '.join(missing)}: the {name} route in config/models.yaml reads them (make judge reads .env)")
    return params | {key: os.environ[env] for key, env in wanted.items()}


def main() -> int:
    params = route("reasoning")
    if not CLAIMS.exists():
        sys.exit("run `make evals` first: it exports the report claims to judge")
    from deepeval.metrics import FaithfulnessMetric, GEval  # after the checks: importing DeepEval takes seconds
    from deepeval.models import LiteLLMModel
    from deepeval.test_case import LLMTestCase, SingleTurnParams

    model = LiteLLMModel(model=params["model"], base_url=params.get("api_base"), api_key=params.get("api_key"), temperature=0)
    rubric = GEval(name="Supported by the cited evidence", criteria=CRITERIA, evaluation_params=[SingleTurnParams.ACTUAL_OUTPUT, SingleTurnParams.RETRIEVAL_CONTEXT], model=model, threshold=PASS, async_mode=False)
    faithfulness = FaithfulnessMetric(model=model, threshold=PASS, async_mode=False)

    def case(claim: str, evidence: list[str]) -> Any:
        return LLMTestCase(input="A due diligence report claim", actual_output=claim, retrieval_context=evidence or ["(no evidence cited)"])

    cases = yaml.safe_load(LABELS.read_text(encoding="utf-8"))["cases"]
    labelled = [c for c in cases if c["label"] in ("supported", "unsupported")]
    agreement, disagreements = None, []
    if labelled and len(labelled) == len(cases):
        for labelled_case in labelled:
            verdict = rubric.measure(case(labelled_case["claim"], [labelled_case["evidence"]])) >= PASS
            if verdict != (labelled_case["label"] == "supported"):
                disagreements.append(f"{labelled_case['id']}: labelled {labelled_case['label']}, the rubric said {'supported' if verdict else 'unsupported'}")
        agreement = 1 - len(disagreements) / len(labelled)

    claims = json.loads(CLAIMS.read_text(encoding="utf-8"))
    rubric_scores, faithfulness_scores, unsupported = [], [], []
    if agreement is not None and agreement >= AGREEMENT_NEEDED:
        for claim in claims:
            judged = case(claim["claim"], claim["evidence"])
            rubric_scores.append(rubric.measure(judged))
            faithfulness_scores.append(faithfulness.measure(judged))
            if rubric_scores[-1] < PASS:
                unsupported.append(f"{claim['request']} ({claim['section']}): {claim['claim']}")

    lines = [
        "# Judge report",
        "",
        f"Written by `make judge`, judge model `{params['model']}`. Claims judged: {len(rubric_scores)} of {len(claims)} exported by the last `make evals`.",
        "",
        "| Measure | Value |",
        "| --- | --- |",
        f"| Rubric agreement with the {len(cases)} hand labels | {_value(agreement)} |",
        f"| Claims the rubric finds supported | {_value(_share(rubric_scores))} |",
        f"| Mean DeepEval faithfulness | {_value(_mean(faithfulness_scores))} |",
        "",
    ]
    if agreement is None:
        lines.append(f"Label every case in `{LABELS.relative_to(ROOT).as_posix()}` ({len(labelled)} of {len(cases)} labelled) to validate the rubric; until then no claim is scored.")
    elif agreement < AGREEMENT_NEEDED:
        lines.append(f"The rubric agrees with the labels too rarely ({agreement:.0%}, needs {AGREEMENT_NEEDED:.0%}) to be trusted on real reports.")
    lines += ["\n## Where the rubric disagreed with the labels\n", *[f"- {d}" for d in disagreements]] if disagreements else []
    lines += [f"\n## Claims the rubric finds unsupported ({len(unsupported)})\n", *[f"- {u}" for u in unsupported]] if unsupported else []
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote {REPORT}")
    return 0


def _share(scores: list[float]) -> float | None:
    return sum(score >= PASS for score in scores) / len(scores) if scores else None


def _mean(scores: list[float]) -> float | None:
    return sum(scores) / len(scores) if scores else None


def _value(value: float | None) -> str:
    return "not measured" if value is None else f"{value:.2f}"


if __name__ == "__main__":
    sys.exit(main())

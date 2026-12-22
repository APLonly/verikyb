"""ScreeningAgent: a hand-written tool-use loop, with no agent framework in between.

The loop is the whole agent: send the conversation and the tool definition to the model; when it
asks for tools, run them through MCP and append the results; repeat until it stops asking or the
tool-call budget runs out. A final structured call turns its judgement into verdicts.

Guards around the model:
- every party is screened, in code, even if the model skips one (before the verdicts, so its
  candidates are adjudicated too), and without a model at all;
- a verdict only counts for a list entry a tool actually returned (no invented hits), and only
  when that entry matched one party (the verdict names the entry, not the party);
- the match score always comes from the matcher, never from the model;
- without a verdict a candidate stays "needs review", never cleared;
- a party that cannot be screened, and a list that was not searched, are reported as unavailable.
"""

from contextlib import suppress
from typing import Any

from litellm.types.llms.openai import AllMessageValues
from pydantic import Field, TypeAdapter, ValidationError

from verikyb.agents.deps import Deps, evidence
from verikyb.agents.tools import ToolUnavailableError, as_json
from verikyb.case import OTHER_COMPANY, UNSCREENED_PARTY, CaseState
from verikyb.guardrails.injection import as_data
from verikyb.llm.gateway import LLMUnavailableError, ModelTask, ToolCall
from verikyb.llm.prompts import load_prompt
from verikyb.llm.structured import complete_structured
from verikyb.mcp_server.schemas import ScreeningResult, Tool
from verikyb.models import Adjudication, DomainModel, HitKind, PartyKind, ScreeningHit, ScreeningList, Source
from verikyb.resolution.matcher import display_name, normalise
from verikyb.sources.sanctions import ScreeningCandidate
from verikyb.wording import LISTS

RESULT = TypeAdapter(ScreeningResult)
NOT_ADJUDICATED = "Not adjudicated: left for the reviewer"


class Party(DomainModel):
    name: str = Field(min_length=1)
    kind: PartyKind
    role: str
    birth_year: int | None = None
    nationality: str | None = None

    @property
    def key(self) -> tuple[str, PartyKind]:
        """One party however its name is written; a name in another script keeps its own key."""
        return (normalise(self.name) or self.name.strip().casefold(), self.kind)


class Verdict(DomainModel):
    list_name: ScreeningList
    list_entry_id: str
    adjudication: Adjudication
    rationale: str = Field(min_length=1)


class Verdicts(DomainModel):
    verdicts: list[Verdict]


class Screening:
    """The parties screened so far and every candidate found, with the parties it was found for."""

    def __init__(self, deps: Deps) -> None:
        self.deps = deps
        self.screened: set[tuple[str, PartyKind]] = set()
        # (list, entry ID) -> the candidate, and every party it was found for
        self.candidates: dict[tuple[ScreeningList, str], tuple[ScreeningCandidate, list[Party]]] = {}
        self.lists_searched: list[str] = []
        self.lists_missing: list[str] = []
        self.failed: dict[str, str] = {}  # party name -> why it could not be screened

    async def screen(self, party: Party) -> list[ScreeningCandidate]:
        """Screens one party; raises `ToolUnavailableError` (and remembers why) if it cannot."""
        self.screened.add(party.key)
        try:
            result = await self.deps.tools.call(Tool.SCREEN_NAME, {"name": party.name, "kind": party.kind}, RESULT)
        except ToolUnavailableError as error:
            self.failed[party.name] = str(error)
            raise
        self.lists_searched, self.lists_missing = result.lists_searched, result.lists_missing
        for candidate in result.candidates:
            _, parties = self.candidates.setdefault((candidate.entry.list_name, candidate.entry.entry_id), (candidate, []))
            if party.key not in {p.key for p in parties}:
                parties.append(party)
        return result.candidates

    async def screen_rest(self, parties: list[Party]) -> list[tuple[Party, list[ScreeningCandidate]]]:
        """Screens every party not screened yet; one that cannot be screened is remembered in
        `failed`, and the others are still screened."""
        results = []
        for party in parties:
            if party.key in self.screened:
                continue
            with suppress(ToolUnavailableError):
                results.append((party, await self.screen(party)))
        return results


async def run(case: CaseState, deps: Deps) -> dict[str, Any]:
    customer = case.customer
    if customer is None:
        return {}
    if not customer.is_synthetic and not deps.screen_real_firms:
        return {"withheld": ["sanctions and PEP screening: not shown for real firms in the public demo"]}
    parties, screening = parties_to_screen(case), Screening(deps)
    verdicts: list[Verdict] = []
    unavailable = []
    try:
        verdicts = await _agent_verdicts(parties, screening, deps)
    except LLMUnavailableError as error:
        unavailable.append(f"screening adjudication: {error}; candidates left for review")
    await screening.screen_rest(parties)  # without a model: everyone; otherwise nobody is left
    unavailable += [f"{UNSCREENED_PARTY}{name}: {why}" for name, why in screening.failed.items()]
    if screening.lists_missing:
        unavailable.append(f"sanctions lists not searched (not downloaded): {', '.join(screening.lists_missing)}")
    return _hits_and_evidence(case, parties, screening, verdicts, unavailable)


def parties_to_screen(case: CaseState) -> list[Party]:
    """The customer, its directors and owners, its group companies, and the other companies its
    directors serve: a director shared with a sanctioned company shows up there."""
    assert case.customer is not None
    parties = [Party(name=case.customer.legal_name, kind=PartyKind.ENTITY, role="customer")]
    for record in case.officers:
        officer = record.officer
        parties.append(Party(name=display_name(officer.name), kind=PartyKind.PERSON, role=officer.role, birth_year=officer.birth_year, nationality=officer.nationality))
        parties += [Party(name=appointment.company_name, kind=PartyKind.ENTITY, role=f"{OTHER_COMPANY} {display_name(officer.name)}") for appointment in record.other_appointments]
    if case.ownership:
        holders = {holding.party_id for holding in case.ownership.holdings}
        parties += [Party(name=party.name, kind=party.kind, role="owner" if party.party_id in holders else "group company") for party in case.ownership.parties if party.party_id != case.ownership.customer_id]
    unique: dict[tuple[str, PartyKind], Party] = {}
    for party in parties:
        unique.setdefault(party.key, party)
    return list(unique.values())


async def _agent_verdicts(parties: list[Party], screening: Screening, deps: Deps) -> list[Verdict]:
    """The tool-use loop, then the verdicts. Raises `LLMUnavailableError` when no model answers."""
    tools = await deps.tools.llm_tools([Tool.SCREEN_NAME])
    messages: list[AllMessageValues] = [
        {"role": "system", "content": load_prompt("screening").render()},
        {"role": "user", "content": as_data("parties to screen", as_json([p.model_dump() for p in parties]))},
    ]
    calls = 0
    while calls < deps.thresholds.budgets.screening_tool_calls:
        result = await deps.llm.complete(ModelTask.REASONING, messages, tools=tools)
        if not result.tool_calls:
            break
        messages.append(
            {
                "role": "assistant",
                "content": result.content,
                "tool_calls": [{"id": call.id, "type": "function", "function": {"name": call.name, "arguments": as_json(call.arguments)}} for call in result.tool_calls],
            }
        )
        for call in result.tool_calls:
            messages.append({"role": "tool", "tool_call_id": call.id, "content": await _run_tool(call, parties, screening)})
        calls += len(result.tool_calls)
    # Screen whoever the model skipped before asking for verdicts, so those candidates are
    # adjudicated too instead of all being left for review.
    skipped = [{"party": party.model_dump(), "candidates": _listing(candidates)} for party, candidates in await screening.screen_rest(parties)]
    if not screening.candidates:
        return []  # nothing to adjudicate: no need to ask
    if skipped:
        messages.append({"role": "user", "content": as_data("screen_name results for the parties you did not screen", as_json(skipped))})
    messages.append({"role": "user", "content": "Give your adjudication of every candidate as JSON."})
    return (await complete_structured(deps.llm, ModelTask.REASONING, messages, Verdicts)).verdicts


async def _run_tool(call: ToolCall, parties: list[Party], screening: Screening) -> str:
    """The tool's answer for the model. A bad call or a failed screening goes back to the model as
    an error, so the loop carries on; the code screens anyone left afterwards."""
    if call.name != Tool.SCREEN_NAME:
        return as_json({"error": f"unknown tool {call.name}; only {Tool.SCREEN_NAME} is available"})
    try:
        named = Party(name=str(call.arguments.get("name", "")), kind=call.arguments.get("kind", PartyKind.ENTITY), role="named by the screening agent")
    except ValidationError:
        return as_json({"error": "screen_name needs a name and a kind of 'person' or 'entity'"})
    party = next((p for p in parties if p.key == named.key), named)
    try:
        candidates = await screening.screen(party)
    except ToolUnavailableError as error:
        return as_json({"error": str(error)})
    return as_data("screen_name result", as_json(_listing(candidates)))


def _listing(candidates: list[ScreeningCandidate]) -> list[dict[str, Any]]:
    """What the model sees of each candidate: the list entry's facts and the matcher's score."""
    return [
        {
            "list_name": c.entry.list_name,
            "list_entry_id": c.entry.entry_id,
            "listed_name": c.entry.name,
            "matched_name": c.matched_name,
            "score": round(c.score.overall, 3),
            "kind": c.entry.kind,
            "birth_dates": c.entry.birth_dates,
            "countries": c.entry.countries,
            "programs": c.entry.programs,
            "is_pep": c.entry.is_pep,
        }
        for c in candidates
    ]


def _hits_and_evidence(case: CaseState, parties: list[Party], screening: Screening, verdicts: list[Verdict], unavailable: list[str]) -> dict[str, Any]:
    """A hit per party a candidate matched, with the verdict where it counts; the list entries and
    the screening summary as evidence."""
    rid = case.request.request_id
    by_entry = {(v.list_name, v.list_entry_id): v for v in verdicts}
    hits: list[ScreeningHit] = []
    found = []
    for (list_name, entry_id), (candidate, matched_parties) in screening.candidates.items():
        entry = candidate.entry
        found.append(
            evidence(
                rid,
                Source.SANCTIONS,
                f"{list_name}:{entry_id}",
                f"{entry.name} on {list_name} ({', '.join(entry.programs)}); born {', '.join(entry.birth_dates) or 'unknown'}; countries {', '.join(entry.countries) or 'unknown'}",
            )
        )
        verdict = by_entry.get((list_name, entry_id)) if len(matched_parties) == 1 else None
        for party in matched_parties:
            if verdict:
                adjudication, rationale = verdict.adjudication, verdict.rationale
            elif len(matched_parties) > 1:
                adjudication, rationale = Adjudication.NEEDS_REVIEW, f"Matched {len(matched_parties)} parties ({', '.join(p.name for p in matched_parties)}): left for the reviewer"
            else:
                adjudication, rationale = Adjudication.NEEDS_REVIEW, NOT_ADJUDICATED
            hits.append(
                ScreeningHit(
                    hit_id=f"HIT-{len(hits) + 1}",
                    screened_name=party.name,
                    party_role=party.role,
                    matched_name=candidate.matched_name,
                    list_name=list_name,
                    list_entry_id=entry_id,
                    kind=HitKind.PEP if entry.is_pep else HitKind.SANCTION,
                    match_score=round(candidate.score.overall, 4),
                    adjudication=adjudication,
                    rationale=rationale,
                    evidence_ids=[f"{Source.SANCTIONS}:{list_name}:{entry_id}"],
                )
            )
    screened = [p.name for p in parties if p.name not in screening.failed]
    summary = f"Screened {len(screened)} of {len(parties)} parties: {', '.join(screened)}; lists searched: {', '.join(LISTS.get(name, name) for name in screening.lists_searched) or 'none'}; {len(hits)} candidate matches"
    found.append(evidence(rid, Source.SANCTIONS, f"screening:{rid}", summary))
    return {"screening_hits": hits, "evidence": found, "unavailable": unavailable}

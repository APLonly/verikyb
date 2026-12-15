import pytest

from verikyb.models import PartyKind, ScreeningList
from verikyb.sources.sanctions import SanctionsEntry, SanctionsIndex

PERSON, ENTITY = PartyKind.PERSON, PartyKind.ENTITY


def entry(entry_id: str, name: str, kind: PartyKind = PERSON, aliases: list[str] | None = None) -> SanctionsEntry:
    return SanctionsEntry(list_name=ScreeningList.OFAC_SDN, entry_id=entry_id, kind=kind, name=name, aliases=aliases or [])


INDEX = SanctionsIndex(
    [
        entry("P-1", "Muhammad Yousuf Kureshi"),
        entry("P-2", "Viktor Halvorson", aliases=["Viktor Halvorsson"]),
        entry("E-1", "Tarnov Shipping Ltd", ENTITY, aliases=["Tarnov Maritime Services"]),
        entry("E-2", "Viktor Halvorson Holdings", ENTITY),
    ]
)


def ids(name: str, kind: PartyKind, min_score: float = 0.85, limit: int = 5) -> list[str]:
    return [candidate.entry.entry_id for candidate in INDEX.search(name, kind, min_score, limit)]


def test_a_romanisation_variant_is_a_candidate() -> None:
    [candidate] = INDEX.search("Mohammed Yusuf Qureshi", PERSON, 0.85, 5)

    assert candidate.entry.entry_id == "P-1"
    assert candidate.score.overall >= 0.85
    assert candidate.matched_name == "Muhammad Yousuf Kureshi"


def test_an_alias_matches_and_is_named() -> None:
    [candidate] = INDEX.search("Tarnov Maritime Services Limited", ENTITY, 0.85, 5)

    assert (candidate.entry.entry_id, candidate.matched_name) == ("E-1", "Tarnov Maritime Services")


def test_an_entry_appears_once_with_its_best_name() -> None:
    [candidate] = INDEX.search("Viktor Halvorsson", PERSON, 0.85, 5)  # the alias, exactly

    # The name and the alias both score 1.0 once doubled letters fold; the exact spelling wins.
    assert candidate.matched_name == "Viktor Halvorsson"
    assert candidate.score.overall == 1.0


def test_people_are_only_matched_with_people_and_entities_with_entities() -> None:
    assert ids("Viktor Halvorsen", PERSON) == ["P-2"]
    assert ids("Tarnov Shipping Ltd", PERSON) == []
    assert ids("Viktor Halvorson Holdings", ENTITY) == ["E-2"]


def test_names_below_the_candidate_score_are_not_candidates() -> None:
    assert ids("Eleanor Marsh", PERSON) == []
    assert ids("Viktor Hallstrom", PERSON) == []  # the same first name is not enough


def test_at_most_limit_candidates_best_first() -> None:
    crowded = SanctionsIndex([entry(f"P-{n}", f"Ivan Petrov{'a' * n}") for n in range(8)])

    found = crowded.search("Ivan Petrov", PERSON, 0.85, 3)

    assert len(found) == 3
    assert [c.score.overall for c in found] == sorted((c.score.overall for c in found), reverse=True)
    assert found[0].entry.entry_id == "P-0"


@pytest.mark.parametrize("name", ["", "   ", "Иван Петров", "李明"])
def test_a_name_with_nothing_to_compare_is_an_error_not_a_clean_result(name: str) -> None:
    with pytest.raises(ValueError, match="cannot be screened"):
        INDEX.search(name, PERSON, 0.85, 5)


def test_the_index_counts_entries_not_names() -> None:
    assert len(INDEX) == 4

import pytest

from verikyb.resolution.matcher import (
    address_similarity,
    company_key,
    company_similarity,
    display_name,
    name_similarity,
    normalise,
    skeleton,
)

REVIEW = 0.75  # config/thresholds.yaml entity_matching.review: the lowest score that makes a candidate


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Mohammed Yusuf Qureshi", "Muhammad Yousuf Kureshi"),  # romanisation: the IN demo's document
        ("Viktor Halvorsen", "Viktor Halvorson"),  # sound
        ("Yusuf Mohammed", "Mohammed Yusuf"),  # word order
        ("Zoë Brontë", "Zoe Bronte"),  # accents
        ("Dr. Helen Okafor", "HELEN OKAFOR"),  # honorific, case, punctuation
    ],
)
def test_the_same_name_written_differently_is_a_strong_candidate(a: str, b: str) -> None:
    assert name_similarity(a, b).overall >= 0.9


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Eleanor Marsh", "Kasimir Vondrel"),
        ("Priya Raman", "Gideon Ashworth"),
        ("Helen Okafor", "Helen Ashworth"),  # a shared first name is not enough
    ],
)
def test_different_names_are_not_candidates(a: str, b: str) -> None:
    assert name_similarity(a, b).overall < REVIEW


def test_the_overall_score_is_the_best_signal() -> None:
    score = name_similarity("Mohammed Yusuf Qureshi", "Muhammad Yousuf Kureshi")

    assert score.transliterated == 1.0
    assert score.fuzzy < score.transliterated
    assert score.overall == max(score.fuzzy, score.transliterated, score.phonetic)


@pytest.mark.parametrize("empty", ["", "   ", "Mr", "Dr.", "—"])
def test_a_name_with_nothing_left_after_normalising_matches_nothing(empty: str) -> None:
    assert name_similarity(empty, "Helen Okafor").overall == 0
    assert name_similarity(empty, empty).overall == 0


def test_normalise_and_skeleton() -> None:
    assert normalise("Shri  Rajiv Menon-Pillai") == "rajiv menon pillai"
    assert skeleton("Mohammed Yusuf") == skeleton("Muhammad Yousuf") == "mhmd ysf"
    assert skeleton("Ashworth") == "asvrt"  # the leading vowel stays


def test_legal_forms_and_ampersands_do_not_tell_companies_apart() -> None:
    assert company_key("Calder & Finch Payments Ltd") == company_key("CALDER AND FINCH PAYMENTS LIMITED") == "calder and finch payments"
    assert company_similarity("Saraswati Agro Exports Private Limited", "SARASWATI AGRO EXPORTS PVT LTD") == 1.0
    assert company_similarity("Ardent Freight Services Ltd", "Tarnov Shipping Ltd") < REVIEW


def test_different_postcodes_mean_different_addresses() -> None:
    assert address_similarity("12 Dock Road, London E16 1AA", "12 Dock Road, London E16 1AB") == 0.0


def test_the_same_postcode_with_or_without_its_space_is_the_same() -> None:
    assert address_similarity("12 Dock Road, London E16 1AA", "Floor 2, 12 Dock Road, London E161AA") >= 0.9


def test_an_indian_pin_is_a_postcode() -> None:
    assert address_similarity("Plot 4, MIDC, Nagpur 440016", "Plot 4, MIDC, Nagpur 440017") == 0.0


def test_an_address_without_a_postcode_is_compared_on_its_words() -> None:
    assert address_similarity("12 Dock Road, London", "12 DOCK ROAD LONDON") == 1.0


@pytest.mark.parametrize(
    ("registry", "shown"),
    [
        ("VONDREL, Kasimir", "Kasimir Vondrel"),
        ("OKAFOR, Helen Adaeze", "Helen Adaeze Okafor"),
        ("Helen Okafor", "Helen Okafor"),  # already in display order
        ("MADONNA,", "Madonna"),  # no forenames: no stray space
    ],
)
def test_companies_house_names_are_shown_forenames_first(registry: str, shown: str) -> None:
    assert display_name(registry) == shown

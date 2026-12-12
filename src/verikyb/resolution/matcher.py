"""Name and address matching for entity resolution, screening and document checks."""

import re
import unicodedata

import jellyfish
from rapidfuzz import fuzz

from verikyb.models import DomainModel

HONORIFICS = {"mr", "mrs", "ms", "miss", "dr", "sir", "shri", "smt"}
LEGAL_FORMS = {"ltd", "limited", "plc", "llp", "private", "pvt", "inc", "llc", "the", "co"}
# Romanisation variants of the same sound, applied before vowels are dropped.
SOUNDS = (
    ("ph", "f"),
    ("kh", "k"),
    ("gh", "g"),
    ("bh", "b"),
    ("dh", "d"),
    ("th", "t"),
    ("sh", "s"),
    ("q", "k"),
    ("w", "v"),
)
_INNER_VOWELS = re.compile(r"(?<=.)[aeiouy]")  # a leading vowel is kept
_DOUBLED = re.compile(r"(.)\1+")
_POSTCODE = re.compile(r"\b(?:[A-Z]{1,2}\d[A-Z\d]? ?\d[A-Z]{2}|\d{6})\b")  # UK postcode or Indian PIN


class MatchScore(DomainModel):
    fuzzy: float
    transliterated: float
    phonetic: float
    overall: float


NO_MATCH = MatchScore(fuzzy=0, transliterated=0, phonetic=0, overall=0)


def normalise(name: str) -> str:
    """Lower case, accents and punctuation removed, honorifics dropped."""
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    words = re.sub(r"[^a-z0-9]+", " ", plain.casefold()).split()
    return " ".join(word for word in words if word not in HONORIFICS)


def skeleton(name: str) -> str:
    """Each word as consonants (a leading vowel kept), after folding romanisation variants."""
    words = []
    for word in normalise(name).split():
        for variant, sound in SOUNDS:
            word = word.replace(variant, sound)
        words.append(_DOUBLED.sub(r"\1", _INNER_VOWELS.sub("", word)))
    return " ".join(words)


def name_similarity(a: str, b: str) -> MatchScore:
    """How alike two names of people (or of list entries) are; a name with nothing left after normalising matches nothing."""
    plain_a, plain_b = normalise(a), normalise(b)
    if not plain_a or not plain_b:
        return NO_MATCH
    fuzzy = fuzz.token_sort_ratio(plain_a, plain_b) / 100
    transliterated = fuzz.token_sort_ratio(skeleton(a), skeleton(b)) / 100
    phonetic = fuzz.ratio(_phonetic(plain_a), _phonetic(plain_b)) / 100
    return MatchScore(fuzzy=fuzzy, transliterated=transliterated, phonetic=phonetic, overall=max(fuzzy, transliterated, phonetic))


def company_key(name: str) -> str:
    """'Calder & Finch Payments Ltd' and 'CALDER AND FINCH PAYMENTS LIMITED' share one key."""
    words = normalise(name.replace("&", " and ")).split()
    return " ".join(word for word in words if word not in LEGAL_FORMS)


def company_similarity(a: str, b: str) -> float:
    return fuzz.token_sort_ratio(company_key(a), company_key(b)) / 100


def address_similarity(a: str, b: str) -> float:
    """Different postcodes mean different addresses, however alike the street names look. 'EC1A 1BB' and 'EC1A1BB' are the same postcode."""
    a, b = _compact_postcodes(a), _compact_postcodes(b)
    codes_a, codes_b = set(_POSTCODE.findall(a)), set(_POSTCODE.findall(b))
    if codes_a and codes_b and not codes_a & codes_b:
        return 0.0
    return fuzz.token_set_ratio(normalise(a), normalise(b)) / 100


def display_name(registry_name: str) -> str:
    """Companies House lists people as 'SURNAME, Forenames'; this gives 'Forenames Surname'."""
    surname, comma, forenames = registry_name.partition(",")
    return f"{forenames.strip()} {surname.strip().title()}".strip() if comma else registry_name


def _compact_postcodes(address: str) -> str:
    """The address in upper case, each postcode written without its space."""
    return _POSTCODE.sub(lambda code: code.group().replace(" ", ""), address.upper())


def _phonetic(normalised: str) -> str:
    return " ".join(sorted(jellyfish.metaphone(word) for word in normalised.split()))

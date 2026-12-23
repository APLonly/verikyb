"""Personal data masked before every model call and in every log line, with Microsoft Presidio.

Identifiers and contact details become placeholders such as <IN_PAN_1>, and the model's reply is
unmasked afterwards: a model can still copy a PAN into an extracted field without ever being sent
it. One value keeps one placeholder across all the messages of a call.

Names stay: comparing names is the point of screening and matching, and registries publish them.
Presidio runs pattern recognisers only, on a blank spaCy pipeline, so no language model is
downloaded. The recognisers cover PAN, Aadhaar, GSTIN and CIN (added here), UK National
Insurance numbers, IBANs, card numbers, e-mail addresses and phone numbers.

Text that already looks like a placeholder is kept as it is, and never unmasked into a value: a
document that says "<IN_PAN_1>" must not have the model's copy of it turn into a real PAN.
"""

import logging
import re
import traceback
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from functools import cache
from typing import Any
from urllib.parse import unquote

import spacy
import tldextract
from presidio_analyzer import AnalyzerEngine, EntityRecognizer, Pattern, PatternRecognizer, RecognizerRegistry, RecognizerResult
from presidio_analyzer.nlp_engine import SpacyNlpEngine
from presidio_analyzer.predefined_recognizers import CreditCardRecognizer, EmailRecognizer, IbanRecognizer, InAadhaarRecognizer, InGstinRecognizer, InPanRecognizer, PhoneRecognizer, UkNinoRecognizer

# Presidio checks an e-mail address's domain with tldextract, which on a new machine first downloads
# the list of domain endings, without a time limit: the list it ships is used instead.
tldextract.tldextract.TLD_EXTRACTOR = tldextract.TLDExtract(suffix_list_urls=(), cache_dir=None)

PLACEHOLDER = re.compile(r"<[A-Z_]+_\d+>")
PARTIAL_PLACEHOLDER = re.compile(r"<[A-Z_]*\d*$")  # the start of one, cut off at the end of a piece of a stream
# Corporate Identity Number: listing status, industry code, state, year, type, registration number.
CIN = Pattern("CIN", r"\b[LU]\d{5}[A-Z]{2}\d{4}[A-Z]{3}\d{6}\b", 0.9)
# Set while a log record is masked: Presidio logs as it builds its analyzer, and those records
# would come back to be masked, rebuild it, and recurse.
_MASKING_RECORD: ContextVar[bool] = ContextVar("masking_record", default=False)
_ORIGINAL_FACTORY: Callable[..., logging.LogRecord] | None = None


class _Tokeniser(SpacyNlpEngine):
    """Tokenisation only: pattern recognisers need no trained pipeline."""

    def load(self) -> None:
        self.nlp = {"en": spacy.blank("en")}  # type: ignore[assignment]  # None until load()


class PiiMasker:
    def __init__(self, min_score: float) -> None:
        self._min_score = min_score

    def mask(self, text: str, placeholders: dict[str, str]) -> str:
        """Replaces personal data with placeholders, adding the new ones to `placeholders`
        (placeholder -> value). Pass the same dict for every message of one call."""
        for literal in PLACEHOLDER.findall(text):
            placeholders.setdefault(literal, literal)  # already in the text: kept, and its name not reused
        found = _analyzer().analyze(text, language="en", score_threshold=self._min_score)
        names = {value: name for name, value in placeholders.items() if name != value}
        parts, end = [], 0
        for result in _disjoint(found):
            value = text[result.start : result.end]
            if value not in names:
                names[value] = _next_name(result.entity_type, placeholders)
                placeholders[names[value]] = value
            parts += [text[end : result.start], names[value]]
            end = result.end
        return "".join([*parts, text[end:]])


def unmask(text: str, placeholders: dict[str, str]) -> str:
    """Each placeholder back to its value; one this call did not make stays as it is."""
    return PLACEHOLDER.sub(lambda match: placeholders.get(match[0], match[0]), text)


def unmask_values(value: Any, placeholders: dict[str, str]) -> Any:
    """Every string inside parsed JSON unmasked, so a value is never spliced into JSON text."""
    if isinstance(value, str):
        return unmask(value, placeholders)
    if isinstance(value, dict):
        return {k: unmask_values(v, placeholders) for k, v in value.items()}
    if isinstance(value, list):
        return [unmask_values(v, placeholders) for v in value]
    return value


def split_whole(text: str) -> tuple[str, str]:
    """A streamed text cut where it is safe to unmask: (what can go now, what must wait for the
    next piece). Only a tail that could still become a placeholder waits."""
    partial = PARTIAL_PLACEHOLDER.search(text)
    return (text[: partial.start()], text[partial.start() :]) if partial else (text, "")


# Log lines


def mask_logs(masker: PiiMasker) -> None:
    """Masks every log record as it is made, whatever logger makes it and whichever handler writes
    it, also one added later (uvicorn adds its own at startup). Idempotent."""
    global _ORIGINAL_FACTORY
    if _ORIGINAL_FACTORY is not None:
        return
    original = logging.getLogRecordFactory()
    _ORIGINAL_FACTORY = original

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = original(*args, **kwargs)
        if not _MASKING_RECORD.get():
            token = _MASKING_RECORD.set(True)
            try:
                _mask_record(record, masker)
            except Exception as error:  # a log call must never fail, nor write what it could not mask
                record.msg, record.args, record.exc_info, record.exc_text = f"log line withheld: it could not be masked ({type(error).__name__})", (), None, None
            finally:
                _MASKING_RECORD.reset(token)
        return record

    logging.setLogRecordFactory(factory)


def unmask_logs() -> None:
    """Undoes `mask_logs`: for tests."""
    global _ORIGINAL_FACTORY
    if _ORIGINAL_FACTORY is not None:
        logging.setLogRecordFactory(_ORIGINAL_FACTORY)
        _ORIGINAL_FACTORY = None


def _mask_record(record: logging.LogRecord, masker: PiiMasker) -> None:
    """The message, each argument, and the traceback, masked in place. The arguments stay a tuple
    (or a mapping): some formatters, uvicorn's access log, read them themselves. Text is URL-decoded
    first, or an identifier in a query string (`q=AAPCS9901K` written `q%3DAAPCS9901K`) would slip
    past the recognisers. A number stays a number, for `%d`."""

    def masked(value: Any) -> Any:
        if value is None or isinstance(value, bool | int | float):
            return value
        return masker.mask(unquote(str(value)), {})  # str(): a plain string, also for an enum, which the recognisers need

    record.msg = masked(record.msg)
    if isinstance(record.args, Mapping):
        record.args = {key: masked(value) for key, value in record.args.items()}
    elif isinstance(record.args, tuple):
        record.args = tuple(masked(arg) for arg in record.args)
    if record.exc_info and record.exc_info[1] is not None:  # the formatter writes exc_text as it is, once set
        record.exc_text = masked("".join(traceback.format_exception(*record.exc_info)).rstrip("\n"))
    if record.stack_info:
        record.stack_info = masked(record.stack_info)


# The analyzer


@cache
def _analyzer() -> AnalyzerEngine:
    """Built once per process, on first use: loading spaCy and the recognisers takes seconds."""
    engine = _Tokeniser(models=[{"lang_code": "en", "model_name": "blank"}])
    engine.load()
    registry = RecognizerRegistry(supported_languages=["en"])
    recognisers: list[EntityRecognizer] = [
        InPanRecognizer(),
        InAadhaarRecognizer(),
        InGstinRecognizer(),
        PatternRecognizer(supported_entity="IN_CIN", patterns=[CIN], context=["cin"]),
        UkNinoRecognizer(),
        IbanRecognizer(),
        CreditCardRecognizer(),
        EmailRecognizer(),
        PhoneRecognizer(supported_regions=("GB", "IN", "US")),
    ]
    for recogniser in recognisers:
        registry.add_recognizer(recogniser)
    return AnalyzerEngine(nlp_engine=engine, registry=registry, supported_languages=["en"])


def _next_name(entity: str, placeholders: dict[str, str]) -> str:
    """The first <ENTITY_N> not taken, by this call or by the text itself."""
    number = 1
    while f"<{entity}_{number}>" in placeholders:
        number += 1
    return f"<{entity}_{number}>"


def _disjoint(results: list[RecognizerResult]) -> list[RecognizerResult]:
    """Where matches overlap (a PAN inside a GSTIN), the longer one wins."""
    kept: list[RecognizerResult] = []
    for result in sorted(results, key=lambda r: (r.start, r.start - r.end)):
        if not kept or result.start >= kept[-1].end:
            kept.append(result)
    return kept

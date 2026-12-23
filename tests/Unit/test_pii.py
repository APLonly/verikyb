"""Personal data masked before a model sees it and restored after, and masked in every log line,
at every level, whichever logger writes it."""

import json
import logging
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import tldextract
from litellm.types.utils import ChatCompletionMessageToolCall
from presidio_analyzer import RecognizerResult

from verikyb.config import load_thresholds, load_yaml
from verikyb.ingestion.pii import PiiMasker, _disjoint, mask_logs, split_whole, unmask, unmask_logs
from verikyb.llm.gateway import LLMGateway, ModelsConfig, ModelTask
from verikyb.models import Tab, Workspace

CONFIG = Path(__file__).resolve().parents[2] / "config"
MASKER = PiiMasker(load_thresholds(CONFIG).guardrails.pii_score)
PAN, GSTIN, AADHAAR = "AAPCS9901K", "27AAPCS9901K1Z5", "2345 6789 0124"  # the Aadhaar's check digit is valid


@pytest.mark.parametrize(
    ("text", "placeholder", "value"),
    [
        (f"PAN {PAN}", "<IN_PAN_1>", PAN),
        (f"GSTIN {GSTIN}", "<IN_GSTIN_1>", GSTIN),  # the PAN inside it is not masked twice
        ("CIN U22209MH2017PTC990110", "<IN_CIN_1>", "U22209MH2017PTC990110"),
        (f"Aadhaar {AADHAAR}", "<IN_AADHAAR_1>", AADHAAR),
        ("NINO AB 12 34 56 C", "<UK_NINO_1>", "AB 12 34 56 C"),
        ("IBAN GB82WEST12345698765432", "<IBAN_CODE_1>", "GB82WEST12345698765432"),
        ("card 4111 1111 1111 1111", "<CREDIT_CARD_1>", "4111 1111 1111 1111"),
        ("write to priya.raman@example.com", "<EMAIL_ADDRESS_1>", "priya.raman@example.com"),
        ("call +44 20 7946 0958", "<PHONE_NUMBER_1>", "+44 20 7946 0958"),
        ("call +91 98765 43210", "<PHONE_NUMBER_1>", "+91 98765 43210"),
    ],
)
def test_each_identifier_is_masked_and_restored(text: str, placeholder: str, value: str) -> None:
    placeholders: dict[str, str] = {}

    masked = MASKER.mask(text, placeholders)

    assert value not in masked
    assert placeholder in masked
    assert placeholders == {placeholder: value}
    assert unmask(masked, placeholders) == text


def test_names_and_company_numbers_stay() -> None:
    text = "Director Priya Raman of Calder & Finch Payments Ltd, company number 99000105"

    assert MASKER.mask(text, {}) == text  # screening and matching compare names; registries publish them


def test_where_matches_overlap_the_first_wins_and_at_one_start_the_longer() -> None:
    results = [RecognizerResult("PHONE_NUMBER", 0, 14, 0.4), RecognizerResult("CREDIT_CARD", 0, 19, 1.0), RecognizerResult("IN_PAN", 2, 12, 0.5), RecognizerResult("EMAIL_ADDRESS", 25, 40, 1.0)]

    kept = _disjoint(results)

    assert [(r.entity_type, r.start, r.end) for r in kept] == [("CREDIT_CARD", 0, 19), ("EMAIL_ADDRESS", 25, 40)]


def test_one_value_keeps_one_placeholder_across_a_calls_messages() -> None:
    placeholders: dict[str, str] = {}

    first = MASKER.mask(f"PAN {PAN}", placeholders)
    second = MASKER.mask(f"The PAN {PAN} again, and BBBPE1234F", placeholders)

    assert first == "PAN <IN_PAN_1>"
    assert second == "The PAN <IN_PAN_1> again, and <IN_PAN_2>"


def test_text_that_looks_like_a_placeholder_is_never_unmasked_into_a_value() -> None:
    placeholders: dict[str, str] = {}

    masked = MASKER.mask(f"The form says <IN_PAN_1>; the PAN is {PAN}", placeholders)

    assert masked == "The form says <IN_PAN_1>; the PAN is <IN_PAN_2>"
    assert unmask("It says <IN_PAN_1>", placeholders) == "It says <IN_PAN_1>"  # not the real PAN
    assert unmask("<IN_PAN_9> stays", placeholders) == "<IN_PAN_9> stays"  # one this call did not make


@pytest.mark.parametrize(
    ("text", "ready", "waiting"),
    [
        ("The PAN is <IN_PA", "The PAN is ", "<IN_PA"),
        ("The PAN is <IN_PAN_1", "The PAN is ", "<IN_PAN_1"),
        ("The PAN is <IN_PAN_1>.", "The PAN is <IN_PAN_1>.", ""),
        ("a < b and c", "a < b and c", ""),  # not a placeholder: nothing waits
        ("ends with <", "ends with ", "<"),
    ],
)
def test_a_stream_holds_back_only_what_could_still_become_a_placeholder(text: str, ready: str, waiting: str) -> None:
    assert split_whole(text) == (ready, waiting)


# Model calls


class Router:
    """Records what the provider was sent, and answers with a reply naming the placeholder it saw."""

    def __init__(self, reply: str, pieces: list[str] | None = None) -> None:
        self.reply, self.pieces, self.sent = reply, pieces, list[Any]()

    async def acompletion(self, model: str, messages: list[Any], stream: bool = False, **options: Any) -> Any:
        self.sent.append(messages)
        if stream:
            return self._stream()
        call = ChatCompletionMessageToolCall(id="c1", type="function", function={"name": "record", "arguments": json.dumps({"pan": "<IN_PAN_1>", "note": 'quote " kept'})})
        message = SimpleNamespace(content=self.reply, tool_calls=[call])
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], model="fake", usage=None, _hidden_params={})

    async def _stream(self) -> AsyncIterator[Any]:
        for piece in self.pieces or []:
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=piece))])


def _gateway(router: Router, masker: PiiMasker | None = MASKER) -> LLMGateway:
    gateway = LLMGateway(load_yaml(CONFIG / "models.yaml", ModelsConfig), masker)
    gateway._router = router  # type: ignore[assignment]
    return gateway


@pytest.mark.anyio
async def test_a_model_is_never_sent_an_identifier_and_its_reply_gets_the_value_back() -> None:
    router = Router("The PAN is <IN_PAN_1> and the e-mail <EMAIL_ADDRESS_1>.")
    messages: list[Any] = [
        {"role": "system", "content": "Extract the fields."},
        {"role": "user", "content": [{"type": "text", "text": f"PAN {PAN}, e-mail priya@example.com"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]},
    ]

    result = await _gateway(router).complete(ModelTask.EXTRACTION, messages)

    sent = json.dumps(router.sent[0])
    assert PAN not in sent
    assert "priya@example.com" not in sent
    assert "<IN_PAN_1>" in sent
    assert "data:image/png;base64,AAAA" in sent  # images pass as they are
    assert result.content == f"The PAN is {PAN} and the e-mail priya@example.com."
    assert result.tool_calls[0].arguments == {"pan": PAN, "note": 'quote " kept'}
    assert messages[1]["content"][0]["text"] == f"PAN {PAN}, e-mail priya@example.com"  # the caller's messages are not changed


@pytest.mark.anyio
async def test_a_streamed_reply_is_unmasked_even_when_a_placeholder_is_cut_between_pieces() -> None:
    router = Router("", pieces=["The PAN ", "is <IN_", "PAN_1", ">, and a < b."])

    pieces = [piece async for piece in _gateway(router).stream(ModelTask.CHAT, [{"role": "user", "content": f"What is PAN {PAN}?"}])]

    assert PAN not in json.dumps(router.sent[0])
    assert "".join(pieces) == f"The PAN is {PAN}, and a < b."
    assert all("<IN_" not in piece for piece in pieces)  # never a half placeholder on screen


@pytest.mark.anyio
async def test_without_a_masker_the_messages_go_as_they_are() -> None:
    router = Router("ok")

    await _gateway(router, masker=None).complete(ModelTask.EXTRACTION, [{"role": "user", "content": f"PAN {PAN}"}])

    assert PAN in json.dumps(router.sent[0])


# Log lines


@pytest.fixture
def masked_logs() -> Iterator[None]:
    unmask_logs()  # an app opened by an earlier test may have installed it
    mask_logs(MASKER)
    yield
    unmask_logs()


@pytest.mark.usefixtures("masked_logs")
def test_log_lines_are_masked_at_info_in_the_message_and_the_arguments(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="verikyb.test"):
        logging.getLogger("verikyb.test").info("checked PAN %s for %s, %d documents", PAN, "priya@example.com", 3)
        logging.getLogger("verikyb.test").info(f"GSTIN {GSTIN} in the message itself")

    assert caplog.messages == ["checked PAN <IN_PAN_1> for <EMAIL_ADDRESS_1>, 3 documents", "GSTIN <IN_GSTIN_1> in the message itself"]


@pytest.mark.usefixtures("masked_logs")
def test_an_identifier_in_a_url_or_a_traceback_is_masked_too(caplog: pytest.LogCaptureFixture) -> None:
    logger = logging.getLogger("verikyb.test")
    with caplog.at_level(logging.INFO, logger="verikyb.test"):
        logger.info('%s - "GET %s HTTP/1.1" %d', "127.0.0.1", "/requests?q=PAN%20AAPCS9901K", 200)  # as uvicorn's access log writes it
        try:
            raise ValueError(f"no company with PAN {PAN}")
        except ValueError:
            logger.exception("lookup failed")

    assert PAN not in caplog.text
    assert caplog.records[0].args == ("127.0.0.1", "/requests?q=PAN <IN_PAN_1>", 200)  # still a tuple, for formatters that read it
    assert "ValueError: no company with PAN <IN_PAN_1>" in caplog.text


@pytest.mark.usefixtures("masked_logs")
def test_a_handler_added_later_still_writes_masked_lines(tmp_path: Path) -> None:
    handler = logging.FileHandler(tmp_path / "later.log", encoding="utf-8")  # as uvicorn adds its own at startup
    logger = logging.getLogger("verikyb.later")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        logger.info("PAN %s", PAN)
    finally:
        logger.removeHandler(handler)
        handler.close()

    assert (tmp_path / "later.log").read_text(encoding="utf-8").strip() == "PAN <IN_PAN_1>"


def test_masking_the_logs_twice_masks_once() -> None:
    unmask_logs()
    try:
        mask_logs(MASKER)
        factory = logging.getLogRecordFactory()
        mask_logs(MASKER)

        assert logging.getLogRecordFactory() is factory
    finally:
        unmask_logs()


@pytest.mark.usefixtures("masked_logs")
def test_an_enum_argument_is_logged_as_its_value(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="verikyb.test"):
        logging.getLogger("verikyb.test").warning("the chat of %s %s is unavailable", Workspace.CUSTOMER, Tab.PROFILE)

    assert caplog.messages == ["the chat of customer profile is unavailable"]


def test_a_line_that_cannot_be_masked_is_withheld_and_the_call_does_not_fail(caplog: pytest.LogCaptureFixture) -> None:
    class Broken(PiiMasker):
        def mask(self, text: str, placeholders: dict[str, str]) -> str:
            raise RuntimeError("the recognisers broke")

    unmask_logs()
    mask_logs(Broken(0.3))
    try:
        with caplog.at_level(logging.INFO, logger="verikyb.test"):
            logging.getLogger("verikyb.test").info("PAN %s", PAN)
    finally:
        unmask_logs()

    assert caplog.messages == ["log line withheld: it could not be masked (RuntimeError)"]


def test_masking_an_email_address_downloads_nothing() -> None:
    """On a new machine tldextract would fetch the list of domain endings first, without a time limit."""
    assert tldextract.tldextract.TLD_EXTRACTOR.suffix_list_urls == ()
    assert MASKER.mask("write to asha@example.co.uk", {}) == "write to <EMAIL_ADDRESS_1>"

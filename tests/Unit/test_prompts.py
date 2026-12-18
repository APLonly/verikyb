from importlib.resources import files

import pytest

from verikyb.guardrails.injection import DATA_RULE, as_data
from verikyb.llm.prompts import load_prompt, prompt_messages

PROMPTS = sorted(entry.name.removesuffix(".md") for entry in files("verikyb.llm.prompts").iterdir() if entry.name.endswith(".md"))


def test_every_prompt_is_accounted_for() -> None:
    assert PROMPTS == [
        "adverse_media",
        "chat",
        "document_extraction",
        "entity_adjudication",
        "questionnaire",
        "report",
        "screening",
    ]


@pytest.mark.parametrize("name", PROMPTS)
def test_every_prompt_is_versioned_and_carries_the_data_rule(name: str) -> None:
    prompt = load_prompt(name)

    assert prompt.version.isdigit()
    assert "$data_rule" in prompt.template
    rendered = prompt.render()
    assert DATA_RULE in rendered
    assert "$" not in rendered  # every placeholder was filled
    assert "version:" not in rendered  # the header is not part of the instructions


def test_instructions_go_in_the_system_message_and_fenced_data_in_the_user_message() -> None:
    data = as_data("companies_house:99000103:profile", "ARDENT FREIGHT SERVICES LTD")

    system, user = prompt_messages("entity_adjudication", data)

    assert system["role"] == "system"
    assert DATA_RULE in str(system["content"])
    assert "ARDENT" not in str(system["content"])  # case data never enters the instructions
    assert user == {"role": "user", "content": data}


def test_a_missing_placeholder_value_fails_loudly() -> None:
    prompt = load_prompt("questionnaire").model_copy(update={"template": "$data_rule $policy"})

    with pytest.raises(KeyError, match="policy"):
        prompt.render()

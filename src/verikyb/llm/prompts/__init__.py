"""Versioned prompt templates.

The first line of a file is `version: N`; bump it on every change, so evaluations and traces can tell prompt versions apart. Templates hold trusted instructions only: case data always travels separately, fenced, in the user message.
"""

from importlib.resources import files
from string import Template

from litellm.types.llms.openai import AllMessageValues

from verikyb.guardrails.injection import DATA_RULE
from verikyb.models import DomainModel


class Prompt(DomainModel):
    name: str
    version: str
    template: str

    def render(self, **values: str) -> str:
        """The instructions, with the data rule and any other `$name` values filled in."""
        return Template(self.template).substitute(data_rule=DATA_RULE, **values)


def load_prompt(name: str) -> Prompt:
    text = files(__package__).joinpath(f"{name}.md").read_text(encoding="utf-8")
    header, _, template = text.partition("\n\n")
    if not header.startswith("version:"):
        raise ValueError(f"prompt {name} must start with a `version: N` line")
    return Prompt(name=name, version=header.removeprefix("version:").strip(), template=template)


def prompt_messages(name: str, data: str, **values: str) -> list[AllMessageValues]:
    """The prompt's instructions as the system message and the fenced data as the user message."""
    return [
        {"role": "system", "content": load_prompt(name).render(**values)},
        {"role": "user", "content": data},
    ]

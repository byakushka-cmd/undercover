"""Scripted models for the queue agent and the claim agent in tests."""

from collections.abc import Iterable

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, BaseMessage
from pydantic import Field

QUEUE_TOOLS = ["list_waiting_claims", "write_todos", "work_claim", "finish_run"]
CLAIM_TOOLS = [
    "get_claim",
    "list_sections",
    "search_documents",
    "read_section",
    "record_decision",
]
DECISION = {
    "outcome": "approve",
    "payout_cents": 42000,
    "reason_sentences": ["The claim is covered.", "The documents support it."],
    "policy_section": 3,
}


class Scripted(GenericFakeChatModel):
    """Give scripted replies and record what the model was shown."""

    tools: list[str] = Field(default_factory=list)
    observed: list[list[BaseMessage]] = Field(default_factory=list)

    def bind_tools(self, tools, **kwargs):
        assert [tool.name for tool in tools] == self.tools
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.observed.append(messages)
        return super()._generate(messages, stop, run_manager, **kwargs)


def call(name: str, **args) -> dict:
    """One tool call."""
    return {"name": name, "args": args, "id": f"{name}-{id(args)}"}


def ask(*calls: dict) -> AIMessage:
    """A model reply asking for one or more tool calls at once."""
    return AIMessage(content="", tool_calls=list(calls))


def queue_model(messages: Iterable[AIMessage]) -> Scripted:
    """A queue model that replies with the given messages."""
    return Scripted(messages=iter(messages), tools=QUEUE_TOOLS)


def decides(**decision) -> Scripted:
    """A claim model that reads the claim and the cited section, then decides."""
    args = {**DECISION, **decision}
    return Scripted(
        messages=iter(
            [
                ask(call("get_claim")),
                ask(
                    call(
                        "read_section",
                        document="policy_wording",
                        number=args["policy_section"],
                    )
                ),
                ask(call("record_decision", **args)),
                AIMessage(content="Decided."),
            ]
        ),
        tools=CLAIM_TOOLS,
    )


def fails(message: str = "model unavailable") -> Scripted:
    """A claim model whose first call raises."""

    def messages():
        raise RuntimeError(message)
        yield

    return Scripted(messages=messages(), tools=CLAIM_TOOLS)

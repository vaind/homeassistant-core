"""Tests for tracing AI agents with Sentry."""

import asyncio
from collections.abc import Generator
import threading
from typing import Any
from unittest.mock import MagicMock

import pytest
import sentry_sdk
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport

from homeassistant.components.sentry import DATA_COLLECTION, _data_collection
from homeassistant.components.sentry.ai_tracing import SentryLLMInstrumentation
from homeassistant.components.sentry.const import CONF_AI_DATA
from homeassistant.helpers import llm

DSN = "http://public@example.com/1"
LLM_CONTEXT = llm.LLMContext(
    platform="test",
    context=None,
    language="en",
    assistant="conversation",
    device_id=None,
    agent_id="conversation.openai",
)


class CapturingTransport(Transport):
    """Keep the spans the client sends."""

    def __init__(self, options: dict[str, Any] | None = None) -> None:
        """Initialize."""
        super().__init__(options)
        self.spans: list[dict[str, Any]] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        """Keep the spans of an envelope."""
        for item in envelope.items:
            if item.type == "span":
                self.spans.extend(item.payload.json["items"])


@pytest.fixture(name="ai_data")
def ai_data_fixture() -> bool:
    """Return if AI data is collected."""
    return False


@pytest.fixture(name="transport")
def transport_fixture(ai_data: bool) -> Generator[CapturingTransport]:
    """Send spans of a real client to a transport that keeps them."""
    threads = set(threading.enumerate())
    transport = CapturingTransport()
    client = sentry_sdk.Client(
        dsn=DSN,
        transport=transport,
        traces_sample_rate=1.0,
        default_integrations=False,
        auto_enabling_integrations=False,
        # No background threads, which tests may not leave behind
        enable_backpressure_handling=False,
        data_collection=_data_collection({CONF_AI_DATA: ai_data}),
    )
    scope = sentry_sdk.get_global_scope()
    previous = scope.client
    scope.set_client(client)
    yield transport
    client.close()
    scope.set_client(previous)
    # Closing only asks the SDK's flush threads to stop
    for thread in set(threading.enumerate()) - threads:
        thread.join(timeout=5)


def _spans(transport: CapturingTransport) -> dict[str, dict[str, Any]]:
    sentry_sdk.get_client().flush()
    return {span["name"]: span for span in transport.spans}


def _attributes(span: dict[str, Any]) -> dict[str, Any]:
    return {key: value["value"] for key, value in span["attributes"].items()}


def _tool(integration: str | None) -> llm.Tool:
    tool = MagicMock(spec=llm.Tool)
    tool.name = "HassTurnOn"
    tool.integration = integration
    return tool


async def _turn(
    instrumentation: SentryLLMInstrumentation,
    result: llm.ToolResult,
    *,
    speech: str | None = "Done",
) -> llm.AgentTurn:
    """Run a turn with a model call and a tool call in its own task."""
    turn = llm.AgentTurn(
        agent_id="conversation.openai",
        conversation_id="01CONVERSATION",
        language="en",
        device_id=None,
        text="Turn on the lights",
    )

    async def _call_tool() -> None:
        call = llm.ToolCall(
            tool_input=llm.ToolInput("HassTurnOn", {"name": "lights"}),
            llm_context=LLM_CONTEXT,
        )
        with instrumentation.tool_call(call):
            call.tool = _tool("light")
            call.result = result

    with instrumentation.agent_turn(turn):
        # Like a model call the SDK traces in the agent's task
        with sentry_sdk.start_span(name="chat gpt-5"):
            pass
        await asyncio.create_task(_call_tool())
        turn.speech = speech
    return turn


async def test_turn_spans(transport: CapturingTransport) -> None:
    """Test a turn is the parent of its model and tool calls."""
    await _turn(SentryLLMInstrumentation(), llm.ToolResult(data={"done": True}))

    spans = _spans(transport)
    turn = spans["invoke_agent conversation.openai"]
    model = spans["chat gpt-5"]
    tool = spans["execute_tool HassTurnOn"]
    assert model["parent_span_id"] == turn["span_id"]
    assert tool["parent_span_id"] == turn["span_id"]
    assert turn["status"] == tool["status"] == "ok"
    assert (
        _attributes(turn).items()
        >= {
            "sentry.op": "gen_ai.invoke_agent",
            "sentry.origin": "auto.ai.home_assistant",
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": "conversation.openai",
            "gen_ai.conversation.id": "01CONVERSATION",
        }.items()
    )
    assert (
        _attributes(tool).items()
        >= {
            "sentry.op": "gen_ai.execute_tool",
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": "HassTurnOn",
            "gen_ai.agent.name": "conversation.openai",
            "integration": "light",
        }.items()
    )
    # Prompts and outputs are not sent by default
    for span in (turn, tool):
        assert (
            not {
                "gen_ai.request.messages",
                "gen_ai.response.text",
                "gen_ai.tool.call.arguments",
                "gen_ai.tool.call.result",
            }
            & _attributes(span).keys()
        )


@pytest.mark.parametrize("ai_data", [True])
async def test_turn_spans_with_ai_data(transport: CapturingTransport) -> None:
    """Test prompts, answers and tool data are sent when the user opts in."""
    await _turn(SentryLLMInstrumentation(), llm.ToolResult(data={"done": True}))

    spans = _spans(transport)
    turn = _attributes(spans["invoke_agent conversation.openai"])
    tool = _attributes(spans["execute_tool HassTurnOn"])
    assert "Turn on the lights" in turn["gen_ai.request.messages"]
    assert turn["gen_ai.response.text"] == "Done"
    assert tool["gen_ai.tool.call.arguments"] == '{"name": "lights"}'
    assert tool["gen_ai.tool.call.result"] == '{"done": true}'


async def test_tool_error(transport: CapturingTransport) -> None:
    """Test a tool that returns an error marks its span as failed."""
    await _turn(
        SentryLLMInstrumentation(),
        llm.ToolResult(data={"error": "boom"}, error=True),
    )

    spans = _spans(transport)
    assert spans["execute_tool HassTurnOn"]["status"] == "error"
    assert spans["invoke_agent conversation.openai"]["status"] == "ok"


async def test_failures(transport: CapturingTransport) -> None:
    """Test a turn or tool call that raises marks its span as failed."""
    instrumentation = SentryLLMInstrumentation()
    turn = llm.AgentTurn(
        agent_id="conversation.openai",
        conversation_id=None,
        language="en",
        device_id=None,
        text="",
    )
    call = llm.ToolCall(
        tool_input=llm.ToolInput("missing", {}), llm_context=LLM_CONTEXT
    )

    with (
        pytest.raises(ValueError),
        instrumentation.agent_turn(turn),
        instrumentation.tool_call(call),
    ):
        raise ValueError

    spans = _spans(transport)
    turn_span = spans["invoke_agent conversation.openai"]
    tool_span = spans["execute_tool missing"]
    assert turn_span["status"] == tool_span["status"] == "error"
    assert "gen_ai.conversation.id" not in _attributes(turn_span)
    assert "integration" not in _attributes(tool_span)


def test_data_collection() -> None:
    """Test AI data is only collected when the user opts in."""
    assert _data_collection({}) is DATA_COLLECTION
    collection = _data_collection({CONF_AI_DATA: True})
    assert (
        collection["gen_ai"]
        == collection["mcp"]
        == {
            "inputs": True,
            "outputs": True,
        }
    )
    assert {**collection, "gen_ai": DATA_COLLECTION["gen_ai"]} == {
        **DATA_COLLECTION,
        "mcp": collection["mcp"],
    }

"""Trace conversation agent turns and LLM tool calls with Sentry."""

from collections.abc import Generator
from contextlib import contextmanager
from typing import Literal, override

import sentry_sdk
from sentry_sdk.ai.utils import set_data_normalized
from sentry_sdk.consts import OP, SPANDATA
from sentry_sdk.traces import SpanStatus
from sentry_sdk.utils import safe_serialize

from homeassistant.helpers import llm

SPAN_ORIGIN = "auto.ai.home_assistant"


def _collects(kind: Literal["inputs", "outputs"]) -> bool:
    """Return if prompts and tool arguments, or responses and results, are sent."""
    return bool(sentry_sdk.get_client().options["data_collection"]["gen_ai"][kind])


class SentryLLMInstrumentation(llm.LLMInstrumentation):
    """Send agent turns and tool calls as Sentry AI agent spans.

    Each span runs in a scope of its own, so it only becomes the parent of
    the spans of its own task, like the model calls the Sentry SDK traces,
    and of the tool calls the turn starts.
    """

    @override
    @contextmanager
    def agent_turn(self, turn: llm.AgentTurn) -> Generator[None]:
        """Trace a conversation agent turn."""
        with (
            sentry_sdk.new_scope() as scope,
            sentry_sdk.start_span(
                name=f"invoke_agent {turn.agent_id}",
                attributes={
                    "sentry.op": OP.GEN_AI_INVOKE_AGENT,
                    "sentry.origin": SPAN_ORIGIN,
                    SPANDATA.GEN_AI_OPERATION_NAME: "invoke_agent",
                    SPANDATA.GEN_AI_AGENT_NAME: turn.agent_id,
                },
            ) as span,
        ):
            if turn.conversation_id is not None:
                # The SDK adds it to the spans of the model calls too
                scope.set_conversation_id(turn.conversation_id)
                span.set_attribute(
                    SPANDATA.GEN_AI_CONVERSATION_ID, turn.conversation_id
                )
            if turn.text and _collects("inputs"):
                set_data_normalized(
                    span,
                    SPANDATA.GEN_AI_REQUEST_MESSAGES,
                    [
                        {
                            "role": "user",
                            "content": [{"type": "text", "text": turn.text}],
                        }
                    ],
                    unpack=False,
                )
            yield
            if turn.speech and _collects("outputs"):
                span.set_attribute(SPANDATA.GEN_AI_RESPONSE_TEXT, turn.speech)

    @override
    @contextmanager
    def tool_call(self, call: llm.ToolCall) -> Generator[None]:
        """Trace an LLM tool call."""
        tool_input = call.tool_input
        attributes: dict[str, str] = {
            "sentry.op": OP.GEN_AI_EXECUTE_TOOL,
            "sentry.origin": SPAN_ORIGIN,
            SPANDATA.GEN_AI_OPERATION_NAME: "execute_tool",
            SPANDATA.GEN_AI_TOOL_NAME: tool_input.tool_name,
        }
        if (agent_id := call.llm_context.agent_id) is not None:
            attributes[SPANDATA.GEN_AI_AGENT_NAME] = agent_id
        with (
            sentry_sdk.new_scope(),
            sentry_sdk.start_span(
                name=f"execute_tool {tool_input.tool_name}", attributes=attributes
            ) as span,
        ):
            if _collects("inputs"):
                span.set_attribute(
                    SPANDATA.GEN_AI_TOOL_CALL_ARGUMENTS,
                    safe_serialize(tool_input.tool_args),
                )
            try:
                yield
            finally:
                if call.tool is not None and call.tool.integration is not None:
                    span.set_attribute("integration", call.tool.integration)
            if (result := call.result) is not None:
                if result.error:
                    span.status = SpanStatus.ERROR
                if _collects("outputs"):
                    span.set_attribute(
                        SPANDATA.GEN_AI_TOOL_CALL_RESULT, safe_serialize(result.data)
                    )

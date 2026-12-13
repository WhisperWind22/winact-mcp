"""Portable policy and result tests, not live secure-desktop validation."""

from types import SimpleNamespace
from unittest.mock import Mock

from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.uac import tool_handlers, uac_inspect, uac_respond


def context(*, allow: bool = True, enabled: bool = True) -> tuple[ToolContext, Mock]:
    broker = Mock()
    broker.inspect_prompt.return_value = {"status": "UAC_PROMPT", "prompt_id": "id"}
    broker.respond.return_value = {"status": "UAC_RESPONSE_SENT", "decision": "deny"}
    policy = SimpleNamespace(allow_tool=lambda *_: allow)
    return ToolContext(backends={"uac_broker": broker}, policy=policy,
                       config={"enable_uac_broker": enabled}), broker


def test_missing_force_and_policy_denial_do_not_dispatch() -> None:
    ctx, backend = context(allow=False)
    assert uac_respond(ctx, "id", "approve").data["status"] == "UAC_FORCE_REQUIRED"
    result = uac_respond(ctx, "id", "approve", force=True)
    assert result.status == "policy_denied"
    backend.respond.assert_not_called()


def test_response_is_default_denied_without_policy() -> None:
    ctx, backend = context()
    ctx.policy = None
    assert uac_respond(ctx, "id", "approve", force=True).status == "policy_denied"
    backend.respond.assert_not_called()


def test_decision_validation_and_single_dispatch() -> None:
    ctx, backend = context()
    assert uac_respond(ctx, "id", "enter", force=True).data["status"] == "INVALID_UAC_DECISION"
    backend.respond.assert_not_called()
    assert uac_respond(ctx, "id", "deny", force=True).status == "ok"
    backend.respond.assert_called_once_with("id", "deny", enabled=True)


def test_unknown_result_is_unavailable_and_ambiguous_failure_never_retries() -> None:
    ctx, backend = context()
    backend.respond.side_effect = TimeoutError("sensitive detail")
    result = uac_respond(ctx, "id", "approve", force=True)
    assert result.data == {"status": "UAC_UNAVAILABLE", "error": "TimeoutError", "automatic_retry": False}
    assert "sensitive" not in result.text
    backend.respond.assert_called_once()


def test_inspection_image_is_an_image_block_only() -> None:
    ctx, backend = context()
    backend.inspect_prompt.return_value |= {"image_base64": "aW1hZ2U="}
    result = uac_inspect(ctx)
    assert result.structuredContent["data"] == {"status": "UAC_PROMPT", "prompt_id": "id"}
    assert result.content[0].type == "image"
    assert result.content[0].data == "aW1hZ2U="
    assert "image_base64" not in str(result.structuredContent)


def test_explicit_opt_in_is_required_and_handlers_bind_context() -> None:
    ctx, backend = context(enabled=False)
    tool_handlers(ctx)["uac_inspect"]()
    backend.inspect_prompt.assert_called_once_with(enabled=False)

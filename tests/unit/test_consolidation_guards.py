from unittest.mock import Mock

import pytest

from winact_mcp.core.action_engine import INPUT_SECURITY_STATUSES
from winact_mcp.schemas import ToolResultEnvelope
from winact_mcp.tools.automation import batch
from winact_mcp.tools.context import ToolContext


@pytest.mark.parametrize("status", sorted(INPUT_SECURITY_STATUSES))
@pytest.mark.parametrize("compact", [False, True])
def test_security_refusals_stop_batch_even_when_ordinary_errors_may_continue(status, compact):
    later = Mock(return_value=ToolResultEnvelope(tool="later", status="ok", text="ok"))
    def refused():
        return ToolResultEnvelope(
            tool="click", status="error", text="refused", error=status, data={"status": status},
        )
    context = ToolContext(backends={"tool_handlers": {"click": refused, "later": later}})
    result = batch(context, [{"tool": "click"}, {"tool": "later"}], stop_on_error=False, compact=compact)
    assert result.data["count"] == 1
    later.assert_not_called()

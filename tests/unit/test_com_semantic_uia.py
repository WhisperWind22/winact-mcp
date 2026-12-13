from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from winact_mcp.backends.semantic_uia import ComSemanticAdapter
from winact_mcp.state.uia_refs import StaleReference, WindowIdentity


@pytest.mark.parametrize("password", [True, None])
def test_native_adapter_rechecks_password_after_acquiring_text_range(password):
    adapter = ComSemanticAdapter.__new__(ComSemanticAdapter)
    adapter.matches = Mock(return_value=True)
    adapter._property = Mock(side_effect=[False, True, password])
    adapter._api = SimpleNamespace(UIA_TextPatternId=10014, IUIAutomationTextPattern=object())
    element = Mock()
    document = element.GetCurrentPattern.return_value.QueryInterface.return_value.DocumentRange

    with pytest.raises(StaleReference):
        adapter.read_value(WindowIdentity(1, 2, 3), element, 8)

    element.GetCurrentPattern.assert_called_once_with(10014)
    document.GetText.assert_not_called()

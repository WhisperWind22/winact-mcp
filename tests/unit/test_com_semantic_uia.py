from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock

import pytest

from winact_mcp.backends.semantic_uia import ComSemanticAdapter
from winact_mcp.core.semantic_uia import SemanticUia
from winact_mcp.state.uia_refs import StaleReference, UiaRefs, WindowIdentity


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


@pytest.fixture
def action_target():
    adapter = ComSemanticAdapter.__new__(ComSemanticAdapter)
    adapter.matches = Mock(return_value=True)
    adapter.window_identity = Mock()
    adapter.window_identity.is_foreground.return_value = True
    adapter._api = SimpleNamespace(ToggleState_Off=0, ToggleState_On=1)
    props = {"IsPassword": False, "IsEnabled": True}
    adapter._property = Mock(side_effect=lambda element, name: props[name])
    element = Mock()
    patterns, raw_patterns = {}, {}
    for pattern, pattern_id in (
        ("Invoke", 10000), ("Value", 10002), ("SelectionItem", 10010), ("Toggle", 10015),
    ):
        interface = object()
        setattr(adapter._api, f"UIA_{pattern}PatternId", pattern_id)
        setattr(adapter._api, f"IUIAutomation{pattern}Pattern", interface)
        props[f"Is{pattern}PatternAvailable"] = True
        raw = Mock()
        native = Mock()
        raw.QueryInterface.side_effect = {interface: native}.__getitem__
        patterns[pattern] = native
        raw_patterns[pattern_id] = raw
    element.GetCurrentPattern.side_effect = raw_patterns.__getitem__
    refs = UiaRefs()
    ref = refs.issue(WindowIdentity(1, 2, 3), element)
    return SemanticUia(adapter, refs), adapter, props, patterns, ref


def test_fill_is_exact_and_returns_only_private_equality(action_target):
    service, _, _, patterns, ref = action_target
    native = patterns["Value"]
    native.CurrentIsReadOnly = 0
    native.CurrentValue = "private text "
    native.SetValue.side_effect = lambda text: setattr(native, "CurrentValue", text)

    assert service.inspect(1, 2, ref, "fill", "private text") == {
        "ok": True, "satisfied": False, "dispatched": False,
    }
    assert service.mutate(1, 2, ref, "fill", "private text") == {
        "ok": True, "satisfied": False, "dispatched": True,
    }
    assert service.inspect(1, 2, ref, "fill", "private text") == {
        "ok": True, "satisfied": True, "dispatched": False,
    }
    assert service.mutate(1, 2, ref, "fill", "private text") == {
        "ok": True, "satisfied": True, "dispatched": False,
    }
    native.SetValue.assert_called_once_with("private text")


@pytest.mark.parametrize(
    ("property_name", "property_value", "readonly", "error"),
    [
        ("IsPassword", None, 0, "protected_element"),
        ("IsPassword", True, 0, "protected_element"),
        ("IsEnabled", False, 0, "element_disabled"),
        ("IsEnabled", None, 0, "element_disabled"),
        ("IsValuePatternAvailable", False, 0, "pattern_unsupported"),
        ("IsEnabled", True, 1, "element_read_only"),
        ("IsEnabled", True, None, "element_read_only"),
    ],
)
def test_fill_failures_never_read_value_or_dispatch(
    action_target, property_name, property_value, readonly, error
):
    service, _, props, patterns, ref = action_target
    native = patterns["Value"]
    current = PropertyMock(return_value="private text")
    type(native).CurrentValue = current
    native.CurrentIsReadOnly = readonly
    props[property_name] = property_value
    assert service.inspect(1, 2, ref, "fill", "new") == {"ok": False, "error": error}
    assert service.mutate(1, 2, ref, "fill", "new") == {"ok": False, "error": error}
    current.assert_not_called()
    native.SetValue.assert_not_called()


def test_fill_rechecks_password_after_readonly_query(action_target):
    service, _, props, patterns, ref = action_target
    native = patterns["Value"]
    current = PropertyMock(return_value="secret")
    type(native).CurrentValue = current

    def now_protected():
        props["IsPassword"] = None
        return 0

    type(native).CurrentIsReadOnly = PropertyMock(side_effect=now_protected)
    assert service.mutate(1, 2, ref, "fill", "new") == {
        "ok": False, "error": "protected_element",
    }
    current.assert_not_called()
    native.SetValue.assert_not_called()


def test_fill_rechecks_focus_after_provider_reads_state(action_target):
    service, adapter, _, patterns, ref = action_target
    native = patterns["Value"]
    native.CurrentIsReadOnly = 0

    def lose_focus():
        adapter.window_identity.is_foreground.return_value = False
        return "old"

    type(native).CurrentValue = PropertyMock(side_effect=lose_focus)
    assert service.mutate(1, 2, ref, "fill", "new") == {"ok": False, "error": "focus_changed"}
    native.SetValue.assert_not_called()


def test_stale_original_is_evicted_even_if_provider_becomes_reachable_again(action_target):
    service, adapter, _, patterns, ref = action_target
    native = patterns["Invoke"]
    assert service.mutate(1, 3, ref, "invoke", None) == {"ok": False, "error": "stale_uia_ref"}
    assert service.inspect(1, 2, ref, "invoke", None) == {
        "ok": True, "satisfied": False, "dispatched": False,
    }
    adapter.matches.side_effect = [True, False]
    assert service.mutate(1, 2, ref, "invoke", None) == {"ok": False, "error": "stale_uia_ref"}
    adapter.matches.side_effect = None
    assert service.mutate(1, 2, ref, "invoke", None) == {"ok": False, "error": "stale_uia_ref"}
    native.Invoke.assert_not_called()


def test_invoke_maps_provider_error_to_unknown_only_after_dispatch(action_target):
    service, _, props, patterns, ref = action_target
    native = patterns["Invoke"]
    del props["IsInvokePatternAvailable"]
    assert service.mutate(1, 2, ref, "invoke", None) == {"ok": False, "error": "uia_unavailable"}
    native.Invoke.assert_not_called()

    props["IsInvokePatternAvailable"] = True
    native.Invoke.side_effect = RuntimeError("may already have executed")
    assert service.mutate(1, 2, ref, "invoke", None) == {"ok": False, "error": "dispatch_unknown"}
    native.Invoke.assert_called_once_with()


def test_select_sets_positive_selection_without_reselecting(action_target):
    service, _, _, patterns, ref = action_target
    native = patterns["SelectionItem"]
    native.CurrentIsSelected = 0
    native.Select.side_effect = lambda: setattr(native, "CurrentIsSelected", 1)
    assert service.mutate(1, 2, ref, "select", False) == {"ok": False, "error": "invalid_uia_request"}
    assert service.mutate(1, 2, ref, "select", True) == {
        "ok": True, "satisfied": False, "dispatched": True,
    }
    assert service.mutate(1, 2, ref, "select", None) == {
        "ok": True, "satisfied": True, "dispatched": False,
    }
    native.Select.assert_called_once_with()
    native.AddToSelection.assert_not_called()
    native.RemoveFromSelection.assert_not_called()


@pytest.mark.parametrize(("state", "desired"), [(0, True), (1, False), (1, True), (0, False), (2, True)])
def test_toggle_mutates_only_if_determinate_and_wrong(action_target, state, desired):
    service, _, _, patterns, ref = action_target
    native = patterns["Toggle"]
    native.CurrentToggleState = state
    if state == 2:
        result = {"ok": False, "error": "toggle_indeterminate"}
        calls = 0
    else:
        satisfied = bool(state) is desired
        result = {"ok": True, "satisfied": satisfied, "dispatched": not satisfied}
        calls = 0 if satisfied else 1
    assert service.mutate(1, 2, ref, "toggle", desired) == result
    assert native.Toggle.call_count == calls

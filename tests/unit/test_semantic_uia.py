from dataclasses import asdict, replace
import json

import pytest

from winact_mcp.core.semantic_uia import (
    ElementProperties,
    SemanticUia,
    TextChunk,
    UiaUnavailable,
)
from winact_mcp.state.uia_refs import StaleReference, UiaRefs, WindowIdentity


class Fake:
    def __init__(self):
        self.window = WindowIdentity(10, 20, 30)
        self.tree = {"root": ["left", "right"], "left": [], "right": []}
        self.props = {
            key: ElementProperties(
                role="button",
                name="duplicate",
                automation_id=key,
                password=False,
                patterns=("Invoke",),
            )
            for key in self.tree
        }
        self.live = set(self.tree)
        self.getters = []
        self.yielded = 0

    def window_identity(self, hwnd):
        return self.window

    def root(self, window):
        return "root"

    def matches(self, window, element):
        return window == self.window and element in self.live

    def children(self, element):
        for key in self.tree[element]:
            self.yielded += 1
            yield key

    def describe(self, element):
        return self.props[element]

    def read_value(self, window, element, max_chars):
        assert self.matches(window, element)
        self.getters.append(element)
        return TextChunk("hello"[:max_chars], max_chars >= 5)


@pytest.fixture
def demo():
    fake = Fake()
    return fake, SemanticUia(fake, UiaRefs())


def test_duplicate_refs_subtree_and_data_only(demo):
    fake, svc = demo
    tree = svc.snapshot(10)
    assert tree.complete and [node.depth for node in tree.nodes] == [0, 1, 1]
    result = svc.find(10, name="duplicate", control_type="button")
    assert result.complete and len({n.ref for n in result.nodes}) == 3
    leaf = result.nodes[-1]
    assert svc.snapshot(10, parent_ref=leaf.ref).nodes[0].automation_id == "right"
    assert json.loads(json.dumps(asdict(tree)))["nodes"][0]["patterns"] == ["Invoke"]
    assert fake.getters == []


def test_values_are_explicit_and_password_and_unknown_are_fail_closed(demo):
    fake, svc = demo
    fake.props["left"] = replace(fake.props["left"], password=True)
    fake.props["right"] = replace(fake.props["right"], password=None)
    tree = svc.snapshot(10, include_values=True)
    assert fake.getters == ["root"]
    assert [n.value for n in tree.nodes] == ["hello", None, None]
    assert tree.nodes[1].value_status == "protected"
    assert not tree.complete
    assert svc.read(tree.nodes[1].ref).nodes[0].value is None
    result = svc.read(tree.nodes[0].ref, max_chars=2)
    assert not result.complete and result.nodes[0].value == "he"
    assert fake.getters == ["root", "root"]


def test_eviction_on_element_identity_failure_and_reused_hwnd(demo):
    fake, svc = demo
    ref = svc.find(10, automation_id="left").nodes[0].ref
    fake.live.remove("left")
    with pytest.raises(StaleReference):
        svc.read(ref)
    fake.live.add("left")
    with pytest.raises(StaleReference):
        svc.read(ref)
    ref = svc.find(10, automation_id="right").nodes[0].ref
    fake.window = WindowIdentity(10, 20, 31)
    with pytest.raises(StaleReference):
        svc.snapshot(10, parent_ref=ref)


def test_find_exhaustion_depth_property_failure_and_no_absence_claim(demo):
    fake, svc = demo
    assert not svc.snapshot(10, depth=0).complete
    assert not svc.find(10, name="duplicate", limit=1).complete
    del fake.props["left"]
    missing = svc.find(10, name="missing")
    assert (
        not missing.nodes and not missing.complete and "properties" in missing.reasons
    )
    fake.tree["root"] = ["right"] * 50000
    fake.yielded = 0
    result = svc.snapshot(10, max_nodes=3)
    assert not result.complete and len(result.nodes) == 3 and fake.yielded <= 3


def test_bounded_text_and_exact_match_before_truncation(demo):
    fake, svc = demo
    fake.props["root"] = replace(fake.props["root"], name="x" * 2000)
    result = svc.snapshot(10)
    shortened = result.nodes[0].name
    assert len(shortened) < 2000 and not result.complete
    assert svc.find(10, name=shortened).nodes == ()


def test_fails_closed_on_malformed_identity_and_limits(demo):
    fake, svc = demo
    fake.window = WindowIdentity(11, 20, 30)
    with pytest.raises(UiaUnavailable):
        svc.snapshot(10)
    with pytest.raises(ValueError):
        svc.snapshot(10, depth=True)
    with pytest.raises(ValueError):
        svc.snapshot(10, include_values=1)


def test_missing_on_finite_budget_and_bounded_bytes(demo):
    fake, svc = demo
    fake.tree["root"] = ["left"] * 2000
    result = svc.find(10, name="missing")
    assert result.nodes == () and result.visited == 500
    assert result.reasons == ("node_limit",)
    assert fake.yielded == 500

    fake.read_value = lambda window, element, limit: TextChunk("💬" * limit, True)
    result = svc.snapshot(10, include_values=True)
    assert result.reasons == ("byte_limit",)
    assert len(json.dumps(asdict(result)).encode()) <= 256 * 1024


def test_deadline_and_malformed_provider_fields(demo):
    fake, svc = demo
    fake.props["left"] = replace(
        fake.props["left"], name=object(), bounds=(1, 2, 3, object())
    )
    result = svc.snapshot(10)
    assert result.nodes[1].name is None and result.nodes[1].bounds is None
    assert "properties" in result.reasons
    json.dumps(asdict(result))

    clock = iter((0.0, 7.0, 7.0))
    timed = SemanticUia(fake, UiaRefs(), clock=lambda: next(clock))
    result = timed.snapshot(10)
    assert result.nodes == () and result.reasons == ("deadline",)


def test_service_and_originals_are_owner_thread_only(demo):
    from concurrent.futures import ThreadPoolExecutor

    fake, svc = demo
    ref = svc.snapshot(10).nodes[0].ref
    with ThreadPoolExecutor(max_workers=1) as pool:
        with pytest.raises(RuntimeError, match="uia_owner_thread"):
            pool.submit(svc.read, ref).result()
        with pytest.raises(RuntimeError, match="uia_owner_thread"):
            pool.submit(svc.snapshot, 10).result()
    assert fake.getters == []


def test_import_does_not_require_windows_or_mcp():
    from pathlib import Path
    import subprocess
    import sys

    source = Path(__file__).resolve().parents[2] / "src"
    script = """
import sys
sys.path.insert(0, sys.argv[1])
import winact_mcp.core.semantic_uia
assert not {'comtypes', 'win32gui', 'mcp'}.intersection(sys.modules)
"""
    subprocess.run([sys.executable, "-I", "-S", "-c", script, str(source)], check=True)

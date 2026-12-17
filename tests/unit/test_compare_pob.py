import json
import sys

import pytest

import compare_pob


BUILD = """<PathOfBuilding2>
<Build><PlayerStat stat="Life" value="200.0"/><PlayerStat stat="FullDPS" value="999"/></Build>
<Items activeItemSet="2">
  <ItemSet id="1"><Slot name="Helmet" itemId="0"/></ItemSet>
  <ItemSet id="2"><Slot name="Helmet" itemId="7"/><Slot name="Ring 2" itemId="0"/></ItemSet>
  <Item id="7">Rarity: Rare
Private Crown
Iron Greathelm
Item Level: 75
+5 to Life</Item>
</Items></PathOfBuilding2>"""
HELMET = {"rarity": "Rare", "name": "Private Crown", "base_type": "Iron Greathelm", "item_level": 75}


@pytest.fixture
def compare(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["compare_pob.py", "build.xml", "observed.json"])

    def run(xml, observations, *, error=None):
        (tmp_path / "build.xml").write_text(xml, encoding="utf-8")
        text = observations if isinstance(observations, str) else json.dumps(observations)
        (tmp_path / "observed.json").write_text(text, encoding="utf-8")
        code = compare_pob.main()
        out, err = capsys.readouterr()
        if error:
            assert code == 2 and not out
            assert json.loads(err) == {"error": "invalid_or_unreadable_" + error}
            return
        assert code == 0 and not err
        assert "Private" not in out
        return json.loads(out)

    return run


def test_compares_only_active_set_and_supplied_integer_fields(compare):
    observed = {"slots": {"Helmet": HELMET, "Ring 2": None}, "stats": {"Life": 200}}
    report = compare(BUILD, observed)
    assert report["status"] == "match"
    assert report["slots"]["Ring 2"]["reason"] == "both_empty"
    assert report["model_only_dps_not_compared"] == ["FullDPS"]


def test_conflict_takes_priority_over_unknown_but_dps_alone_never_proves_staleness(compare):
    stats = {"FullDPS": 1, "PrivateKey": 2}
    report = compare(BUILD, {"stats": stats})
    assert report["status"] == "unknown" and report["unsupported_observation_keys"] == 1
    assert report["stats"]["FullDPS"]["reason"] == "model_only_not_comparable"
    report = compare(BUILD, {"stats": stats | {"Life": 199},
                             "slots": {"Helmet": dict(HELMET, item_level=76), "Ring 2": HELMET}})
    assert report["status"] == "stale"
    assert report["stats"]["Life"]["reason"] == "model_higher"
    assert report["slots"]["Helmet"]["fields"] == ["item_level"]
    assert report["slots"]["Ring 2"]["reason"] == "model_slot_empty"


@pytest.mark.parametrize(("original", "replacement"), [
    ('<ItemSet id="2">', '<ItemSet id="2"/><ItemSet id="2">'),
    ('<Item id="7">', '<Item id="7"/><Item id="7">'),
    ('itemId="7"', 'itemId="9"'),
    ("Item Level: 75", "Item Level: 75\nItem Level: 74"),
])
def test_ambiguous_or_missing_equipment_is_not_a_match_or_a_conflict(compare, original, replacement):
    report = compare(BUILD.replace(original, replacement), {"slots": {"Helmet": HELMET}})
    assert report["status"] == "unknown"


@pytest.mark.parametrize("xml", [
    '<!DOCTYPE PathOfBuilding2 [<!ENTITY x "Private">]><PathOfBuilding2>&x;</PathOfBuilding2>',
    '<!DOCTYPE PathOfBuilding2 SYSTEM "file:///private.xml"><PathOfBuilding2/>',
    '<PathOfBuilding2 xmlns:x="urn:private"/>',
    '<PathOfBuilding2>' + '<Build>' * 32 + '</Build>' * 32 + '</PathOfBuilding2>',
    '<PathOfBuilding2>\x00</PathOfBuilding2>',
])
def test_xml_declarations_namespaces_and_excessive_depth_fail_closed(compare, xml):
    compare(xml, {"stats": {"Life": 200}}, error="build_xml")


@pytest.mark.parametrize("observations", [
    '{"stats":{"Life":100,"Life":200}}', '{"stats":{"Life":true}}', '{"stats":{"Life":200.0}}',
    '{"stats":{"Life":NaN}}', '{"slots":{"Helmet":null}}' + ' ' * 65536,
])
def test_ambiguous_invalid_or_oversized_observations_never_generate_a_report(compare, observations):
    compare(BUILD, observations, error="observation_json")


@pytest.mark.skipif(sys.platform == "win32", reason="Creating symlinks may require elevated privileges")
def test_symlinked_ancestor_is_rejected_even_for_an_ordinary_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / "exports"
    directory.mkdir()
    (directory / "build.xml").write_text(BUILD, encoding="utf-8")
    (tmp_path / "alias").symlink_to(directory, target_is_directory=True)
    with pytest.raises(ValueError):
        compare_pob._read_local("alias/build.xml", 4096)

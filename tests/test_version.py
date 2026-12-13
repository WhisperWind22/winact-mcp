from winact_mcp import __version__


def test_static_version() -> None:
    assert __version__ == "0.1.1"

from typing import get_type_hints

import pytest
from pydantic import ValidationError

from winact_mcp import schemas


def test_schema_module_is_dependency_free_and_typed() -> None:
    hints = get_type_hints(schemas.TargetDecision)
    assert hints["mismatch"] is bool
    assert {
        "ChangeVerdict",
        "InputSnapshot",
        "OcrResult",
        "TargetDecision",
        "VerificationResult",
    } <= set(schemas.__all__)


def test_tool_result_envelope_schema_validation() -> None:
    result = schemas.envelope_for_tool(
        "server_info", text='{"status":"ok"}', data={"version": "0.1.0"}
    )
    assert result.status == "ok"
    dumped = result.model_dump(mode="json")
    assert schemas.validate_structured_payload(dumped).tool == "server_info"
    assert schemas.TOOL_RESULT_OUTPUT_SCHEMA["type"] == "object"
    assert "text" in schemas.TOOL_RESULT_OUTPUT_SCHEMA["properties"]
    with pytest.raises(ValidationError):
        schemas.validate_structured_payload({"status": "ok", "tool": "x"})


def test_binary_and_image_special_cases_are_explicit() -> None:
    assert "payload" in schemas.BINARY_TOOL_RESULT_OUTPUT_SCHEMA["properties"]
    assert "image" in schemas.IMAGE_TOOL_RESULT_OUTPUT_SCHEMA["properties"]
    binary = schemas.validate_binary_payload(
        {
            "status": "ok",
            "tool": "get_file",
            "text": "ok",
            "payload": {
                "media_type": "application/octet-stream",
                "encoding": "base64",
                "data": "AA==",
                "bytes": 1,
            },
        }
    )
    assert binary.payload is not None and binary.payload.bytes == 1
    image = schemas.validate_image_payload(
        {
            "status": "ok",
            "tool": "screenshot",
            "text": "ok",
            "image": {"media_type": "image/png", "width": 1, "height": 1, "bytes": 4},
        }
    )
    assert image.image is not None and image.image.media_type == "image/png"

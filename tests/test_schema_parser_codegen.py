import json
from pathlib import Path

import pytest

from funcnodes_openapi.apiparser import SchemaParser


@pytest.fixture(scope="module")
def schema_data():
    schema_path = Path(__file__).with_name("schema.json")
    return json.loads(schema_path.read_text())


@pytest.fixture(scope="module")
def parser(schema_data):
    return SchemaParser(schema_data, base_url="https://example.test")


def _method(parser: SchemaParser, op_id: str) -> dict:
    parsed = parser.parse_schema()
    for method in parsed["methods"]:
        if method["op_id"] == op_id:
            return method
    raise AssertionError(f"operation {op_id} not found")


def test_multipart_body_is_detected(parser):
    inspect_method = _method(parser, "inspect_file_files_inspect_post")
    request_body = inspect_method["request_body"]

    assert request_body["model"] == "BodyInspectFileFilesInspectPost"
    assert request_body["media"] == "multipart/form-data"
    assert request_body["required"] is True


def test_binary_and_streaming_responses_are_preserved(parser):
    tone_method = _method(parser, "generate_tone_media_tone_get")
    tone_responses = {
        (resp["status"], resp.get("media")): resp["model"]
        for resp in tone_method["responses"]
    }
    assert tone_responses[("200", "audio/wav")] == "bytes"
    assert tone_responses[("200", "application/json")] == "dict"

    stream_method = _method(parser, "random_number_stream_stream_random_get")
    stream_responses = {
        (resp["status"], resp.get("media")): resp["model"]
        for resp in stream_method["responses"]
    }
    assert stream_responses[("200", "text/event-stream")] == "AsyncIterator[str]"


def test_generated_function_includes_constraints_and_accept(parser):
    tone_method = _method(parser, "generate_tone_media_tone_get")
    fn_src = parser._emit_function(tone_method)

    assert "frequency: Annotated[Optional[int], Field(ge=50, le=5000)] = 440" in fn_src
    assert "duration: Annotated[Optional[float], Field(ge=0.1, le=5.0)] = 1.5" in fn_src
    assert "accept: Annotated[Optional[str]" in fn_src
    assert "bearer_token: Annotated[Optional[str]" in fn_src
    assert "request_headers.setdefault('Accept', 'audio/wav')" in fn_src


def test_streaming_function_returns_async_iterator(parser):
    stream_method = _method(parser, "random_number_stream_stream_random_get")
    alias_src = parser._emit_response_wrappers(stream_method)
    assert "AsyncIterator[str]" in alias_src

    fn_src = parser._emit_function(stream_method)
    assert "request_headers.setdefault('Accept', 'text/event-stream')" in fn_src
    assert "async def _aiter()" in fn_src


def test_multipart_function_builds_form_parts(parser):
    inspect_method = _method(parser, "inspect_file_files_inspect_post")
    fn_src = parser._emit_function(inspect_method)
    assert "files: dict[str, Any] = {}" in fn_src
    assert "if isinstance(_v, (bytes, bytearray)):" in fn_src
    assert "request: BodyInspectFileFilesInspectPost" in fn_src


def test_tag_descriptions_are_used_in_shelves(parser):
    shelves_src = parser._emit_node_shelf(parser.parse_schema())
    assert "Service health and readiness checks." in shelves_src


def test_generated_client_uses_runtime_header_helpers(parser):
    code = parser.get_code(formatting=False)

    assert "DEFAULT_HEADERS" in code
    assert "DEFAULT_BEARER_TOKEN" in code
    assert "def set_default_headers" in code
    assert "def set_default_bearer_token" in code
    assert (
        "token = bearer_token if bearer_token is not None else DEFAULT_BEARER_TOKEN"
        in code
    )

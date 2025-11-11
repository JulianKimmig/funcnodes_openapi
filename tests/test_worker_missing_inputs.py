import json
from pathlib import Path
from functools import wraps
import funcnodes as fn
import pytest

from funcnodes_openapi.apiparser import build_api_functions
from funcnodes_openapi.worker import OpenapiWorker


def _flatten(api_functions):
    flat = {}

    def _inner(dct, prefix=""):
        for key, value in dct.items():
            if isinstance(value, dict):
                _inner(value, f"{prefix}{key}_")
            else:
                flat[f"{prefix}{key}"] = value

    _inner(api_functions)
    return flat


def _register_annotations(api_func, schema_id):
    annotations = getattr(api_func, "__annotations__", {})
    for annotation in annotations.values():
        if isinstance(annotation, type):
            fn.add_type(annotation, f"{schema_id}_{annotation.__name__}")


def test_openapi_worker_preserves_request_body_inputs(monkeypatch):
    schema_path = Path(__file__).resolve().parent / "schema.json"
    schema_text = schema_path.read_text()
    schema_data = json.loads(schema_text)

    add_func = _flatten(
        build_api_functions(schema_data, split_inputs=True, split_outputs=True)
    )["math_add_post"]
    schema_id = "pytest://openapi"

    _register_annotations(add_func, schema_id)
    raw_node_cls = fn.NodeDecorator("test_math_add_post_raw")(add_func)
    raw_inputs = {ip["uuid"] for ip in raw_node_cls.serialize_cls()["inputs"]}
    assert "a" in raw_inputs, (
        "sanity check failed: generated node lost body input before worker wrapping"
    )

    @wraps(add_func)
    def wrap_func(*args, **kwargs):
        return add_func(*args, **kwargs)

    wrapped_node_cls = fn.NodeDecorator("test_math_add_post_wrapped")(wrap_func)
    raw_inputs = {ip["uuid"] for ip in wrapped_node_cls.serialize_cls()["inputs"]}
    assert "a" in raw_inputs, (
        "sanity check failed: generated node lost body input in wrapping function"
    )

    class _DummyResponse:
        def __init__(self, text):
            self.text = text

        def json(self):
            return json.loads(self.text)

    monkeypatch.setattr(
        "funcnodes_openapi.worker.requests.get",
        lambda url: _DummyResponse(schema_text),
    )

    worker = OpenapiWorker("worker-test")
    try:
        worker.update_config({"schema_url": schema_id})
        math_node_cls = worker.get_nodeclass("math_add_post")
        worker_inputs = {ip["uuid"] for ip in math_node_cls.serialize_cls()["inputs"]}
        assert "a" in worker_inputs, (
            "OpenapiWorker should propagate request body inputs to node classes"
        )
    finally:
        worker.cleanup()

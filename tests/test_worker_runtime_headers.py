import json
from pathlib import Path

from funcnodes_openapi.worker import OpenapiWorker


class _DummyResponse:
    def __init__(self, text: str):
        self.text = text

    def json(self):
        return json.loads(self.text)


def _schema_text() -> str:
    schema_path = Path(__file__).with_name("schema.json")
    return schema_path.read_text()


def test_worker_injects_headers_at_runtime_without_persisting(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "funcnodes_openapi.worker.requests.get",
        lambda url: _DummyResponse(_schema_text()),
    )

    token = "secret-token"
    extra_headers = {"X-Test": "header-value"}

    worker = OpenapiWorker("worker-test", data_path=tmp_path)
    try:
        worker.update_config(
            {
                "schema_url": "pytest://openapi",
                "bearer_token": token,
                "additional_headers": extra_headers,
            }
        )
        code = (tmp_path / "openapi_client.py").read_text()

        assert token not in code
        assert "header-value" not in code
        assert worker.api_module.DEFAULT_HEADERS.get("X-Test") == "header-value"
        assert worker.api_module.DEFAULT_BEARER_TOKEN == token
    finally:
        worker.cleanup()


def test_worker_refreshes_runtime_headers_on_config_update(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "funcnodes_openapi.worker.requests.get",
        lambda url: _DummyResponse(_schema_text()),
    )

    worker = OpenapiWorker("worker-test-update", data_path=tmp_path)
    try:
        worker.update_config(
            {
                "schema_url": "pytest://openapi",
                "bearer_token": "first-token",
                "additional_headers": {"X-First": "one"},
            }
        )

        worker.update_config(
            {
                "schema_url": "pytest://openapi",
                "bearer_token": "second-token",
                "additional_headers": {"X-Second": "two"},
            }
        )

        code = (tmp_path / "openapi_client.py").read_text()

        assert "first-token" not in code
        assert "second-token" not in code
        assert worker.api_module.DEFAULT_HEADERS == {"X-Second": "two"}
        assert worker.api_module.DEFAULT_BEARER_TOKEN == "second-token"
    finally:
        worker.cleanup()

import sys
import types
from typing import Callable, Optional
import funcnodes as fn
from funcnodes_core.nodemaker import (
    NodeClassMixinInstanceNodeFunction,
    instance_nodefunction,
)
from funcnodes_worker import FuncNodesExternalWorker, ExternalWorkerConfig
from funcnodes_core import Shelf
from pydantic import Field
import requests
import yaml
import json
from functools import wraps
import inspect
from pathlib import Path
import tempfile
from urllib.parse import urlparse
from .apiparser import SchemaParser
import re
import keyword
import builtins
import unicodedata
import gc
import importlib
from weakref import ref
from funcnodes_core import FUNCNODES_LOGGER


def to_module_name(s: object, max_len: int = 64) -> str:
    """
    Convert any string (URL, filename, etc.) into a valid Python module name.

    - Lowercase, ASCII-only.
    - Only [a-z0-9_], with runs of junk collapsed to a single underscore.
    - Never empty; never starts with a digit (prefixed with '_').
    - If it equals a Python keyword or builtin name, append '_' to avoid conflicts.
    - Truncated to `max_len` characters (default 64).

    Examples:
        to_module_name("Hello, World!")        -> "hello_world"
        to_module_name("https://ex.am/ple?q=1")-> "https_ex_am_ple_q_1"
        to_module_name("123class")             -> "_123class"
        to_module_name("class")                -> "class_"
    """
    # Coerce to str and strip accents to plain ASCII
    text = (
        unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode("ascii")
    )
    name = text.strip().lower()

    # Replace non [a-z0-9_] with underscores, then collapse repeats
    name = re.sub(r"[^a-z0-9_]+", "_", name)
    name = re.sub(r"_+", "_", name).strip("_")

    # Ensure non-empty and not starting with a digit
    if not name:
        raise ValueError(f"Invalid module name: {s}")
    if name[0].isdigit():
        name = "_" + name

    # Avoid keywords and builtins
    if keyword.iskeyword(name) or name in {"async", "await"}:
        name += "_"
    if hasattr(builtins, name):
        name += "_"

    # Enforce max length, keep it valid after trimming
    name = name[:max_len].rstrip("_")
    if not name:
        raise ValueError(f"Invalid module name: {s}")
    if name[0].isdigit():
        name = "_" + name

    return name


class OpenapiWorkerConfig(ExternalWorkerConfig):
    """
    A class that represents the configuration of an external worker.
    """

    schema_url: str = Field(default="")
    api_url: str = Field(default="")
    bearer_token: str = Field(default="")

    additional_headers: dict = Field(default_factory=dict)


class OpenapiWorker(FuncNodesExternalWorker):
    NODECLASSID = "openapi"

    config_cls = OpenapiWorkerConfig

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.api_module is None:
            self._try_load_api_module()

    def post_config_update(self):
        if self.config.schema_url:
            if self.data_path is None:
                self.data_path = Path(tempfile.mkdtemp(prefix="funcnodes_openapi_"))
            if not self.config.api_url:
                # no api url, use schema url parent folder
                api_url = urlparse(self.config.schema_url)
                path = Path(api_url.path).parent.as_posix()
                self.config.api_url = api_url.scheme + "://" + api_url.netloc + path
            # download the schema can be json or yaml
            
            try:
                response = requests.get(self.config.schema_url)
            except Exception:
                response = None

            if response is None:
                raise ValueError(f"Failed to download schema from {self.config.schema_url}")

            schema = None
            try:
                schema = yaml.safe_load(response.text)
            except yaml.YAMLError:
                pass
            if schema is None:
                try:
                    schema = response.json()
                except json.JSONDecodeError:
                    pass
            if schema is None:
                raise ValueError(
                    f"Failed to download schema from {self.config.schema_url}"
                )
            parser_data = {
                "prefix": self.uuid,
                "base_url": self.config.api_url,
                "default_headers": {},
            }
            parser = SchemaParser(schema, **parser_data)
            self.config.api_url = parser.base_url()
            code_str = parser.get_code(formatting=False)
            with open(self.data_path / "openapi_client.py", "w", encoding="utf-8") as f:
                f.write(code_str)
            self._try_load_api_module()

    def _try_load_api_module(self):
        try:
            code_str = (self.data_path / "openapi_client.py").read_text(encoding="utf-8")
            modulename = "openapi_client_" + to_module_name(self.config.schema_url)
            mod = types.ModuleType(modulename)
            sys.modules[mod.__name__] = (
                mod  # again, helpful for nested imports inside the code
            )
            exec(compile(code_str, mod.__name__ + ".py", "exec"), mod.__dict__)
            self.api_module = mod
            self._apply_runtime_headers()
            self.emit("nodes_update")
        except Exception as exc:
            FUNCNODES_LOGGER.exception(exc)

    def get_nodeshelf(self) -> Optional[Shelf]:
        mod = self.api_module
        if mod is None:
            return None
        if not hasattr(mod, "NODE_SHELF"):
            return None
        return mod.NODE_SHELF

    @property
    def api_module(self):
        return getattr(self, "_api_module", None)

    def _remove_api_module(self):
        if self.api_module is not None:
            del sys.modules[self.api_module.__name__]
            del self._api_module  # optional, just to drop the local name
            gc.collect()

    @api_module.setter
    def api_module(self, value):
        if not isinstance(value, types.ModuleType):
            raise ValueError("api_module must be a module")
        self._remove_api_module()

        self._api_module = value
        sys.modules[self._api_module.__name__] = self._api_module
        # reload the module
        try:
            importlib.reload(self._api_module)
        except ModuleNotFoundError:
            pass

    def _apply_runtime_headers(self):
        mod = self.api_module
        if mod is None:
            return
        try:
            if hasattr(mod, "set_default_headers"):
                mod.set_default_headers(self.config.additional_headers or {})
            if hasattr(mod, "set_default_bearer_token"):
                mod.set_default_bearer_token(self.config.bearer_token or None)
        except Exception as exc:
            FUNCNODES_LOGGER.exception(exc)

    async def loop(self):
        """This method is called in a loop every <self.delay> seconds ."""

    def cleanup(self):
        self._remove_api_module()
        super().cleanup()

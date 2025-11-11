from typing import Callable
import funcnodes as fn
from funcnodes_core.nodemaker import (
    NodeClassMixinInstanceNodeFunction,
    instance_nodefunction,
)
from funcnodes_worker import FuncNodesExternalWorker, ExternalWorkerConfig
from pydantic import Field
import requests
import yaml
import json
from functools import wraps
import inspect
from pathlib import Path
from urllib.parse import urlparse
from .apiparser import build_api_functions


class OpenapiWorkerConfig(ExternalWorkerConfig):
    """
    A class that represents the configuration of an external worker.
    """

    schema_url: str = Field(default="")
    api_url: str = Field(default="")


class OpenapiWorker(FuncNodesExternalWorker):
    NODECLASSID = "openapi"

    config_cls = OpenapiWorkerConfig

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

    def post_config_update(self):
        if self.config.schema_url:
            print(f"Schema URL: {self.config.schema_url}")
            if not self.config.api_url:
                # no api url, use schema url parent folder
                api_url = urlparse(self.config.schema_url)
                path = Path(api_url.path).parent.as_posix()
                self.config.api_url = api_url.scheme + "://" + api_url.netloc + path
            # download the schema yan be json or yaml
            response = requests.get(self.config.schema_url)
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

            api_functions = build_api_functions(
                schema,
                split_inputs=True,
                split_outputs=True,
                base_url=self.config.api_url,
            )
            flat_api_functions = {}

            def flatten_funcs(apidict: dict, prefix: str = ""):
                for key, value in apidict.items():
                    if isinstance(value, dict):
                        flatten_funcs(value, f"{prefix}{key}_")
                    else:
                        flat_api_functions[f"{prefix}{key}"] = value

            flatten_funcs(api_functions)

            def make_instance_nodefunction(value: Callable):
                @wraps(value)
                def _self_f(self, *args, **kwargs):
                    return value(*args, **kwargs)

                # add self to the signature
                _self_f.__signature__ = _self_f.__signature__.replace(
                    parameters=[
                        inspect.Parameter(
                            name="self",
                            kind=inspect.Parameter.POSITIONAL_OR_KEYWORD,
                            annotation=type(self),
                        ),
                        *_self_f.__signature__.parameters.values(),
                    ]
                )

                return instance_nodefunction()(_self_f)

            for key, value in flat_api_functions.items():
                print(f"Adding node {key}")
                f = make_instance_nodefunction(value)
                func_name = value.__name__
                return_type = value.__annotations__["return"]
                fn.add_type(
                    return_type, self.config.schema_url + "_" + return_type.__name__
                )

                insfunc = NodeClassMixinInstanceNodeFunction(self, f)
                self._instance_node_functions[func_name] = insfunc
                setattr(
                    self,
                    func_name,
                    insfunc,
                )
                insfunc.create_node()

            self.emit("nodes_update")

    async def loop(self):
        """This method is called in a loop every <self.delay> seconds ."""

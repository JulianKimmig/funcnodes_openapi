from tempfile import TemporaryDirectory
import tempfile
from datamodel_code_generator import generate, DataModelType
import json
from pathlib import Path
import re
from typing import Any, Optional
import subprocess
import sys


# ---------- helpers you already have ----------
def _snake(name: str) -> str:
    """Convert strings to safe snake_case identifiers."""
    import re as _re

    name = _re.sub(r"[\s\-]+", "_", name.strip())
    name = _re.sub(r"[^0-9a-zA-Z_]+", "_", name)
    name = _re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)
    name = _re.sub(r"_+", "_", name)
    name = name.strip("_").lower()
    if not name:
        name = "x"
    if name[0].isdigit():
        name = "_" + name
    return name


def _sanitize_operation_id(method: str, path: str, operation_id: Optional[str]) -> str:
    """Stable operation name."""
    if operation_id:
        return _snake(operation_id)
    path_part = _snake(re.sub(r"[{}]", "", path).strip("/").replace("/", "_") or "root")
    return f"{method}_{path_part}"


def _collect_parameters(path_item: dict, op: dict, resolver) -> list[dict]:
    """Merge path-level and operation-level parameters (operation overrides by name+in)."""
    merged: dict[tuple[str, str], dict] = {}
    for p in (path_item.get("parameters") or []) + (op.get("parameters") or []):
        if "$ref" in p:
            p = resolver(p["$ref"])
        merged[(p["name"], p["in"])] = p
    return list(merged.values())


# ---------- new small helpers ----------
def _ref_name(ref: str) -> str:
    # "#/components/schemas/AddResponse" -> "AddResponse"
    return ref.rsplit("/", 1)[-1]


def _py_type_from_schema(schema: dict) -> str:
    """Map OpenAPI schema types to Python types."""
    t = (schema or {}).get("type")
    if t == "integer":
        return "int"
    if t == "number":
        return "float"
    if t == "boolean":
        return "bool"
    if t == "string":
        # Could enhance with enum support: Literal[...] for small enums
        return "str"
    if t == "array":
        items = schema.get("items", {})
        item_type = _py_type_from_schema(items) if items else "Any"
        return f"list[{item_type}]"
    if t == "object":
        return "dict"
    # Default to str for unknown types
    return "str"


def _camel(s: str) -> str:
    return "".join(part.capitalize() for part in s.split("_"))


class SchemaParser:
    def __init__(self, schema_json: dict, base_url: str | None = None,default_headers: dict | None = None):
        self.schema_json = schema_json
        self._base_url = base_url or "http://localhost"
        self.is_oa3 = bool(self.schema_json.get("openapi", "").startswith("3"))
        self.default_headers = default_headers or {}
        
    def base_url(self) -> str:
        if self.is_oa3:
            servers = self.schema_json.get("servers") or []
            if servers:
                return (servers[0].get("url") or self._base_url).rstrip("/")
            return self._base_url
        # Swagger 2.0
        if "host" in self.schema_json:
            schemes = self.schema_json.get("schemes") or ["https"]
            host = self.schema_json.get("host", "localhost")
            base_path = self.schema_json.get("basePath", "")
            return f"{schemes[0]}://{host}{base_path}".rstrip("/")
        return self._base_url

    def _resolve_ref(self, ref: str) -> dict:
        """Resolve a local $ref to its target object."""
        assert ref.startswith("#/"), f"only local $ref supported: {ref}"
        obj: Any = self.schema_json
        for part in ref.lstrip("#/").split("/"):
            obj = obj[part]
        return obj

    # ---------- public entry ----------
    def write_schema(self, file: Path) -> None:
        """
        1) Generate Pydantic models from the OpenAPI components.
        2) Append strongly-typed response wrappers + client functions.
        """
        generate(json.dumps(self.schema_json), output=file,
        output_model_type=DataModelType.PydanticV2BaseModel,
        field_constraints=True
        )

        parsed = self.parse_schema()

        with open(file, "a", encoding="utf-8") as f:
            f.write("\n\n# ---- Auto-generated client below ----\n")
            f.write(
                "from typing import Optional, Union, Annotated, Literal, Mapping, Any\n"
            )
            f.write("from pydantic import BaseModel, Field\n")
            f.write("from funcnodes_pydantic import PydanticUnpacker\n")
            f.write("import funcnodes as fn\n")
            f.write("from urllib.parse import quote\n")
            f.write("import json  # for response parsing\n")
            f.write("from asynctoolkit.defaults.http import HTTPTool\n\n")
            f.write(_RUNTIME_HELPERS)
            f.write(f"BASE_URL: str = '{self.base_url()}'\n")
            f.write(f"DEFAULT_HEADERS: dict[str, str] = {self.default_headers!r}\n")


            # emit per-operation wrappers + functions
            for m in parsed["methods"]:
                f.write(self._emit_response_wrappers(m))
                f.write("\n")
                f.write(self._emit_function(m))
                f.write("\n")

            f.write(self._emit_node_shelf(parsed))
            f.write("\n")

        # try to ruff format the file
        try:
            subprocess.run([sys.executable, "-m", "ruff", "format", str(file)], check=True)
        except Exception:
            pass

    def get_code(self) -> str:
        with tempfile.NamedTemporaryFile(suffix='.py') as t:
            self.write_schema(Path(t.name))
            with open(t.name, "r", encoding="utf-8") as f:
                return f.read()

    # ---------- parsing ----------
    def parse_schema(self) -> dict:
        paths: dict = self.schema_json.get("paths") or {}
        methods = self._parse_paths(paths)
        return {"methods": methods}

    def _parse_paths(self, paths: dict) -> list[dict]:
        methods: list[dict] = []
        for raw_path, path_item in paths.items():
            methods.extend(self._parse_path(raw_path, path_item))
        return methods

    def _parse_path(self, raw_path: str, path_item: dict) -> list[dict]:
        methods: list[dict] = []
        for method in ("get", "post", "put", "delete", "patch", "head", "options"):
            if method not in path_item:
                continue
            op = path_item[method]
            if not isinstance(op, dict):
                continue

            op_id = _sanitize_operation_id(method, raw_path, op.get("operationId"))
            req_model = self._request_body_model(op)
            params = _collect_parameters(path_item, op, self._resolve_ref)
            responses = self._responses(op)

            methods.append(
                {
                    "method": method.upper(),
                    "path": raw_path,
                    "op_id": op_id,
                    "summary": op.get("summary") or "",
                    "description": op.get("description") or "",
                    "request_model": req_model,  # e.g. "AddRequest" or None
                    "parameters": params,  # raw OpenAPI param dicts
                    "responses": responses,  # list[{"status": "200", "model": "AddResponse"}]
                    "tags": op.get("tags", []),
                }
            )
        return methods

    def _request_body_model(self, op: dict) -> Optional[str]:
        body = op.get("requestBody") or {}
        if "$ref" in body:
            body = self._resolve_ref(body["$ref"])
        content = (body.get("content") or {}).get("application/json") or {}
        schema = content.get("schema") or {}
        if "$ref" in schema:
            return _ref_name(schema["$ref"])
        elif "type" in schema:
            # Handle inline schemas with primitive types
            return _py_type_from_schema(schema)
        elif schema:  # Non-empty inline object schema
            return "dict"  # Could be enhanced to generate inline models
        return None

    def _responses(self, op: dict) -> list[dict]:
        out: list[dict] = []
        for status, resp in (op.get("responses") or {}).items():
            # Resolve response-level $ref first
            if "$ref" in resp:
                resp = self._resolve_ref(resp["$ref"])
            
            content = resp.get("content") or {}
            # Prefer application/json, otherwise pick the first media type
            media = "application/json" if "application/json" in content else next(iter(content), None)
            schema = (content.get(media) or {}).get("schema") or {} if media else {}
            
            model = None
            if "$ref" in schema:
                model = _ref_name(schema["$ref"])
            elif "type" in schema:
                model = _py_type_from_schema(schema)
            else:
                model = "dict"
            out.append({"status": str(status), "model": model})
        return out

    # ---------- code emission ----------
    def _emit_response_wrappers(self, m: dict) -> str:
        op_id = m["op_id"]
        union_members = []

        for r in m["responses"]:
            model = r["model"]
            union_members.append(model)

        # De-duplicate union members while preserving order
        union_members = list(dict.fromkeys(union_members))

        # combined alias
        alias_name = f"{_camel(op_id)}Response"
        if len(union_members) == 1:
            annotated = f"{alias_name} = {union_members[0]}"
        else:
            annotated = f"{alias_name} = Union[{', '.join(union_members)}]"

        return "\n" + "\n".join([annotated, ""])

    def _emit_function(self, m: dict,add_node_decorator: bool = True,unpack_input_levels: int = -1,unpack_output_levels: int = -1) -> str:
        op_id = m["op_id"]
        method = m["method"]
        path = m["path"]
        req_model = m["request_model"]
        alias_name = f"{_camel(op_id)}Response"

        # shape parameters (path first, then query)
        path_params = []
        query_params = []
        for p in m["parameters"]:
            if "$ref" in p:
                # simplistic: skip $ref params in this sample
                continue
            name = p["name"]
            where = p["in"]
            required = bool(p.get("required", False))
            schema = p.get("schema") or {}
            py_t = _py_type_from_schema(schema)
            default = schema.get("default", None)

            if where == "path":
                ann = py_t
                default_src = (
                    ""
                    if required
                    else f" = {repr(default) if default is not None else 'None'}"
                )
                path_params.append((name, ann, default_src, required))
            elif where == "query":
                ann = py_t if required and default is None else f"Optional[{py_t}]"
                default_src = (
                    ""
                    if required and default is None
                    else f" = {repr(default) if default is not None else 'None'}"
                )
                query_params.append((name, ann, default_src, required))

        # build signature
        args = []
        if req_model:
            args.append(f"request: {req_model}")
        # keyword-only after body
        args.append("*")
        for name, ann, default_src, _ in path_params + query_params:
            args.append(f"{_snake(name)}: {ann}{default_src}")
        args += [
            "headers: Annotated[Optional[dict[str, str]], fn.InputMeta(name='headers', description='Request headers',hidden=True)] = None",
            "base_url: Annotated[Optional[str], fn.InputMeta(name='base_url', description='Base URL',hidden=True)] = None",
            "timeout: Annotated[Optional[float], fn.InputMeta(name='timeout', description='Request timeout in seconds',hidden=True)] = None",
        ]
        args_src = ", ".join(args)

        # request building
        # path interpolation with quoting for path params
        url_expr = "(base_url or BASE_URL).rstrip('/') + '" + path + "'"
        for orig_name, *_ in path_params:
            v = _snake(orig_name)
            # Replace {param} with proper interpolation without extra slashes
            url_expr = url_expr.replace(
                "{" + orig_name + "}",
                "' + quote(str(" + v + ")) + '"
            )
        build_path_lines = [f"url = {url_expr}"]

        # Build headers with proper defaults
        build_path_lines.append("headers = {'Accept': 'application/json', **DEFAULT_HEADERS, **(headers or {})}")
        if req_model:
            build_path_lines.append("headers.setdefault('Content-Type', 'application/json')")

        # query dict
        if query_params:
            build_path_lines.append("params: dict[str, Any] = {}")
            for name, *_rest in query_params:
                n = _snake(name)
                build_path_lines.append(f"if {n} is not None: params['{name}'] = {n}")
        else:
            build_path_lines.append("params = None")

        # body json
        if req_model:
            build_path_lines.append("json_body = _model_dump(request)")
        else:
            build_path_lines.append("json_body = None")

        # perform request + decode
        decode_lines = []
        for r in m["responses"]:
            status = r["status"]
            model = r["model"]
            if model in ["str", "int", "float", "bool"]:
                # For primitive types, return the parsed JSON value or text
                decode_lines += [
                    f"if _status == {status}:",
                    f"    if _json is not None:",
                    f"        return _json",
                    f"    elif _text:",
                    f"        return _text",
                    f"    else:",
                    f"        return None",
                ]
            elif model == "dict":
                decode_lines += [
                    f"if _status == {status}:",
                    f"    return _json if _json is not None else {{}}",
                ]
            else:
                # Pydantic models require JSON
                decode_lines += [
                    f"if _status == {status}:",
                    f"    if _json is None:",
                    f"        raise ValueError(f'Expected JSON response but got: {{_text[:200]}}')",
                    f"    return _model_validate({model}, _json)",
                ]
        decode_lines.append(
            "raise UnexpectedStatusError(method, url, _status, _text)"
        )

        # docstring
        doc = (
            (m["summary"] or m["description"] or op_id).strip().replace('"""', '\\"""')
        )

        fn = []
        if add_node_decorator:
            fn.append(f"@fn.NodeDecorator('{op_id}')")
        if unpack_input_levels !=0 and unpack_output_levels !=0:
            fn.append(f"@PydanticUnpacker(input_levels={unpack_input_levels}, output_levels={unpack_output_levels})")
        fn.append(f"async def {op_id}({args_src}) -> {alias_name}:")
        fn.append(f'    """{doc}"""')
        fn.append(f"    method = '{method}'")
        fn += [f"    {line}" for line in build_path_lines]
        fn.append("    async with await HTTPTool().run(url=url, method=method, params=params, json=json_body, timeout=timeout, headers=headers) as resp:")
        fn.append("        _status = await resp.status()")
        fn.append("        _text = await resp.text()")
        fn.append("        try:")
        fn.append("            _json = json.loads(_text) if _text else None")
        fn.append("        except Exception:")
        fn.append("            _json = None")

        fn += [f"    {line}" for line in decode_lines]
        return "\n".join(fn) + "\n"

    def _emit_node_shelf(self,parsed: dict) -> str:
        subshelves={
            "__root__":[]
        }
        lines=[]

        for m in parsed["methods"]:
            in_subshelf=False
            for tag in m.get("tags", []):
                skanektag = _snake(tag)
                if skanektag not in subshelves:
                    subshelves[skanektag] =[]
                subshelves[skanektag].append(m["op_id"])
                in_subshelf=True
            if not in_subshelf:
                subshelves["__root__"].append(m["op_id"])

        for tag, nodes in subshelves.items():
            if tag == "__root__":
                continue
            lines.append(f"SUBSHELF_{tag} = fn.Shelf(name='{tag}', description='{tag} nodes', nodes=[")
            for m in nodes:
                lines.append(f"    {m},")
            lines.append("    ],)")

        lines.extend([
            "NODE_SHELF = fn.Shelf(",
            "    name='OpenAPI',",
            "    description='OpenAPI nodes',",
            "    subshelves=[",
        ])

        for tag, nodes in subshelves.items():
            if tag == "__root__":
                continue
            lines.append(f"    SUBSHELF_{tag},")
        lines.append("    ],")

        lines.append("    nodes=[",)
        for m in subshelves["__root__"]:
            lines.append(f"    {m},")
        lines.append("    ],)")
        return "\n".join(lines) + "\n"
_RUNTIME_HELPERS = r"""
class UnexpectedStatusError(RuntimeError):
    def __init__(self, method: str, url: str, status_code: int, body: str):
        super().__init__(f"Unexpected {method} {url} -> {status_code}: {body[:200]}")

def _model_dump(obj: Any) -> Any:
    # Pydantic v2 / v1 compatibility
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json", by_alias=True)
    if hasattr(obj, "dict"):
        return obj.dict(by_alias=True)
    return obj

def _model_validate(Model: Any, data: Any) -> Any:
    # Pydantic v2 / v1 compatibility
    if hasattr(Model, "model_validate"):
        return Model.model_validate(data)
    if hasattr(Model, "parse_obj"):
        return Model.parse_obj(data)
    return Model(**data)
"""

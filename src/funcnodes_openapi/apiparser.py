import tempfile
from datamodel_code_generator import generate, DataModelType
import json
from pathlib import Path
import re
from typing import Any, Optional
import subprocess
import sys

import yaml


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
def _component_class_name(name: str) -> str:
    """Match datamodel-code-generator's CamelCase class names."""
    cleaned = re.sub(r"[^0-9a-zA-Z_]+", "_", name)
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    if not cleaned:
        return "Model"
    if cleaned[0].isdigit():
        cleaned = f"_{cleaned}"
    if "_" in cleaned:
        parts = [part for part in cleaned.split("_") if part]
        return "".join(part[:1].upper() + part[1:] for part in parts)
    if not cleaned[0].isupper():
        return cleaned[0].upper() + cleaned[1:]
    return cleaned


def _ref_name(ref: str) -> str:
    # "#/components/schemas/AddResponse" -> "AddResponse" (CamelCased)
    raw = ref.rsplit("/", 1)[-1]
    return _component_class_name(raw)


def _py_type_from_schema(schema: dict) -> str:
    """Map OpenAPI schema types to Python types."""
    t = (schema or {}).get("type")
    fmt = (schema or {}).get("format")
    if t == "integer":
        return "int"
    if t == "number":
        return "float"
    if t == "boolean":
        return "bool"
    if t == "string":
        if fmt in {"binary", "byte"}:
            return "bytes"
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


_REQUEST_MEDIA_PRIORITY = (
    "application/json",
    "multipart/form-data",
    "application/x-www-form-urlencoded",
    "application/octet-stream",
)


def _is_binary_media(media: str | None) -> bool:
    if not media:
        return False
    return media == "application/octet-stream" or media.startswith(("image/", "audio/"))


class SchemaParser:
    def __init__(
        self,
        schema_json: dict,
        base_url: str | None = None,
        default_headers: dict | None = None,
        prefix: str | None = None,
    ):
        self.schema_json = schema_json
        self._base_url = base_url or "http://localhost"
        self.is_oa3 = bool(self.schema_json.get("openapi", "").startswith("3"))
        self.default_headers = default_headers or {}
        self.prefix = prefix or ""
        tags = self.schema_json.get("tags") or []
        self._tag_descriptions = {
            _snake(tag["name"]): tag.get("description", f"{tag['name']} nodes")
            for tag in tags
            if tag.get("name")
        }
        security_schemes = (
            self.schema_json.get("components", {}).get("securitySchemes") or {}
        )
        self._bearer_schemes = {
            name
            for name, scheme in security_schemes.items()
            if (
                scheme.get("type") == "http"
                and scheme.get("scheme", "").lower() == "bearer"
            )
        }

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
    def write_schema(self, file: Path, formatting: bool = True) -> None:
        """
        1) Generate Pydantic models from the OpenAPI components.
        2) Append strongly-typed response wrappers + client functions.
        """
        generate(
            yaml.dump(self.schema_json),
            output=file,
            output_model_type=DataModelType.PydanticV2BaseModel,
            field_constraints=True,
            treat_dot_as_module=False,
        )

        parsed = self.parse_schema()

        with open(file, "a", encoding="utf-8") as f:
            f.write("\n\n# ---- Auto-generated client below ----\n")
            f.write(
                "from typing import Optional, Union, Annotated, Literal, Mapping, Any, AsyncIterator\n"
            )
            f.write("from pydantic import BaseModel, Field\n")
            f.write("from funcnodes_pydantic import PydanticUnpacker\n")
            f.write("import funcnodes as fn\n")
            f.write("from urllib.parse import quote\n")
            f.write("import json  # for response parsing\n")
            f.write("from asynctoolkit.defaults.http import HTTPTool\n\n")
            f.write(_RUNTIME_HELPERS)
            f.write(f"BASE_URL: str = '{self.base_url()}'\n")
            if self.default_headers:
                f.write(f"set_default_headers({self.default_headers!r})\n")

            # emit per-operation wrappers + functions
            for m in parsed["methods"]:
                f.write(self._emit_response_wrappers(m))
                f.write("\n")
                f.write(self._emit_function(m))
                f.write("\n")

            f.write(self._emit_node_shelf(parsed))
            f.write("\n")

        # try to ruff format the file
        if formatting:
            try:
                subprocess.run(
                    [sys.executable, "-m", "ruff", "format", str(file)], check=True
                )
            except Exception:
                pass

    def get_code(self, formatting: bool = True) -> str:
        with tempfile.NamedTemporaryFile(suffix=".py", delete=False) as t:
            temp_path = Path(t.name)
        try:
            self.write_schema(temp_path, formatting=formatting)
            with open(temp_path, "r", encoding="utf-8") as f:
                code = f.read()
                return code
        finally:
            temp_path.unlink(missing_ok=True)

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
            request_body = self._request_body(op)
            params = _collect_parameters(path_item, op, self._resolve_ref)
            responses = self._responses(op)
            default_accept = self._default_accept(responses)
            needs_bearer = self._operation_requires_bearer(op)

            methods.append(
                {
                    "method": method.upper(),
                    "path": raw_path,
                    "op_id": op_id,
                    "summary": op.get("summary") or "",
                    "description": op.get("description") or "",
                    "request_body": request_body,
                    "parameters": params,  # raw OpenAPI param dicts
                    "responses": responses,  # list[{"status": "200", "model": "AddResponse"}]
                    "tags": op.get("tags", []),
                    "default_accept": default_accept,
                    "needs_bearer": needs_bearer,
                }
            )
        return methods

    def _request_body(self, op: dict) -> Optional[dict]:
        body = op.get("requestBody")
        if not body:
            return None
        if "$ref" in body:
            body = self._resolve_ref(body["$ref"])
        content = body.get("content") or {}
        for media in _REQUEST_MEDIA_PRIORITY:
            if media not in content:
                continue
            schema = (content[media] or {}).get("schema") or {}
            model = self._schema_name(schema)
            return {
                "model": model,
                "media": media,
                "required": bool(body.get("required", False)),
            }
        # fallback: pick any media
        if content:
            media, media_obj = next(iter(content.items()))
            schema = (media_obj or {}).get("schema") or {}
            return {
                "model": self._schema_name(schema),
                "media": media,
                "required": bool(body.get("required", False)),
            }
        return None

    def _schema_name(self, schema: dict) -> str:
        if "$ref" in schema:
            return _ref_name(schema["$ref"])
        if schema.get("type"):
            return _py_type_from_schema(schema)
        if schema:
            return "dict"
        return "dict"

    def _responses(self, op: dict) -> list[dict]:
        out: list[dict] = []
        for status, resp in (op.get("responses") or {}).items():
            if "$ref" in resp:
                resp = self._resolve_ref(resp["$ref"])

            content = resp.get("content") or {}
            if not content:
                out.append({"status": str(status), "media": None, "model": "dict"})
                continue
            for media, media_obj in content.items():
                schema = (media_obj or {}).get("schema") or {}
                model = self._response_model_for_media(media, schema)
                out.append({"status": str(status), "media": media, "model": model})
        return out

    def _response_model_for_media(self, media: Optional[str], schema: dict) -> str:
        if media == "text/event-stream":
            return "AsyncIterator[str]"
        if media and _is_binary_media(media):
            return "bytes"
        if schema.get("type") == "string" and schema.get("format") in {
            "binary",
            "byte",
        }:
            return "bytes"
        if "$ref" in schema:
            return _ref_name(schema["$ref"])
        if schema.get("type"):
            return _py_type_from_schema(schema)
        if media and media.startswith("text/"):
            return "str"
        return "dict"

    def _default_accept(self, responses: list[dict]) -> str:
        media_by_order: list[str] = []
        for resp in responses:
            status = resp["status"]
            if not str(status).startswith("2"):
                continue
            media = resp.get("media")
            if media:
                media_by_order.append(media)
        if "text/event-stream" in media_by_order:
            return "text/event-stream"
        for candidate in media_by_order:
            if _is_binary_media(candidate):
                return candidate
        if "application/json" in media_by_order:
            return "application/json"
        return media_by_order[0] if media_by_order else "application/json"

    def _operation_requires_bearer(self, op: dict) -> bool:
        if not self._bearer_schemes:
            return False
        security = (
            op.get("security") if "security" in op else self.schema_json.get("security")
        )
        if not security:
            return False
        for requirement in security:
            if not isinstance(requirement, dict):
                continue
            if any(name in self._bearer_schemes for name in requirement):
                return True
        return False

    def _format_param_annotation(
        self, py_type: str, schema: dict, required: bool, default: Any
    ) -> str:
        constraints: list[str] = []
        if "minimum" in schema:
            constraints.append(f"ge={schema['minimum']}")
        if "maximum" in schema:
            constraints.append(f"le={schema['maximum']}")
        if "exclusiveMinimum" in schema:
            constraints.append(f"gt={schema['exclusiveMinimum']}")
        if "exclusiveMaximum" in schema:
            constraints.append(f"lt={schema['exclusiveMaximum']}")
        if "minLength" in schema:
            constraints.append(f"min_length={schema['minLength']}")
        if "maxLength" in schema:
            constraints.append(f"max_length={schema['maxLength']}")

        base = py_type if required and default is None else f"Optional[{py_type}]"
        if constraints:
            return f"Annotated[{base}, Field({', '.join(constraints)})]"
        return base

    def _media_condition(self, media: Optional[str]) -> str:
        if not media:
            return "True"
        if media == "application/json":
            return "(_content_type.endswith('+json') or _content_type == 'application/json' or not _content_type)"
        if media == "text/event-stream":
            return "_content_type == 'text/event-stream'"
        return f"_content_type == {media!r}"

    def _response_return_expression(self, model: str) -> list[str]:
        if model == "str":
            return [
                "if isinstance(_json, str):",
                "    return _json",
                "return _text",
            ]
        if model in {"int", "float", "bool"}:
            return [
                "if _json is not None:",
                "    return _json",
                "return _text",
            ]
        if model == "dict":
            return ["return _json if _json is not None else {}"]
        if model == "bytes":
            return [
                "if _bytes is None:",
                "    _bytes = await resp.content()",
                "return _bytes or b''",
            ]
        if model == "AsyncIterator[str]":
            return [
                "async def _aiter():",
                "    for _event in _events:",
                "        yield _event",
                "return _aiter()",
            ]
        return [
            "if _json is None:",
            "    raise ValueError(f\"Expected JSON response but got: {(_text or '')}\")",
            f"return _model_validate({model}, _json)",
        ]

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

    def _emit_function(
        self,
        m: dict,
        add_node_decorator: bool = True,
        unpack_input_levels: int = -1,
        unpack_output_levels: int = -1,
    ) -> str:
        op_id = m["op_id"]
        method = m["method"]
        path = m["path"]
        request_body = m.get("request_body")
        req_model = request_body["model"] if request_body else None
        req_media = request_body["media"] if request_body else None
        req_required = request_body["required"] if request_body else False
        alias_name = f"{_camel(op_id)}Response"
        default_accept = m.get("default_accept", "application/json")
        needs_bearer = m.get("needs_bearer", False)
        has_stream = any(r["model"] == "AsyncIterator[str]" for r in m["responses"])

        path_params = []
        query_params = []
        for p in m["parameters"]:
            if "$ref" in p:
                continue
            name = p["name"]
            where = p["in"]
            required = bool(p.get("required", False))
            schema = p.get("schema") or {}
            py_t = _py_type_from_schema(schema)
            default = schema.get("default", None)
            ann = self._format_param_annotation(py_t, schema, required, default)

            if where == "path":
                default_src = (
                    ""
                    if required
                    else f" = {repr(default) if default is not None else 'None'}"
                )
                path_params.append((name, ann, default_src, required))
            elif where == "query":
                default_src = (
                    ""
                    if required and default is None
                    else f" = {repr(default) if default is not None else 'None'}"
                )
                query_params.append((name, ann, default_src, required))

        args = []
        if req_model:
            if req_required:
                args.append(f"request: {req_model}")
            else:
                args.append(f"request: Optional[{req_model}] = None")
        args.append("*")
        for name, ann, default_src, _ in path_params + query_params:
            args.append(f"{_snake(name)}: {ann}{default_src}")
        args += [
            "accept: Annotated[Optional[str], fn.InputMeta(name='accept', description='Override Accept header',hidden=True)] = None",
            "headers: Annotated[Optional[dict[str, str]], fn.InputMeta(name='headers', description='Request headers',hidden=True)] = None",
            "base_url: Annotated[Optional[str], fn.InputMeta(name='base_url', description='Base URL',hidden=True)] = None",
            "request_timeout: Annotated[Optional[float], fn.InputMeta(name='request_timeout', description='Request timeout in seconds',hidden=True)] = None",
        ]
        if needs_bearer:
            args.append(
                "bearer_token: Annotated[Optional[str], fn.InputMeta(name='bearer_token', description='HTTP Bearer token',hidden=True)] = None"
            )
        args_src = ", ".join(args)

        url_expr = "(base_url or BASE_URL).rstrip('/') + '" + path + "'"
        for orig_name, *_ in path_params:
            v = _snake(orig_name)
            url_expr = url_expr.replace(
                "{" + orig_name + "}", "' + quote(str(" + v + ")) + '"
            )
        build_path_lines = [f"url = {url_expr}"]
        build_path_lines.append("request_headers = {**DEFAULT_HEADERS}")
        build_path_lines.append("if headers:")
        build_path_lines.append("    request_headers.update(headers)")
        build_path_lines.append("if accept is not None:")
        build_path_lines.append("    request_headers['Accept'] = accept")
        build_path_lines.append("else:")
        build_path_lines.append(
            f"    request_headers.setdefault('Accept', '{default_accept}')"
        )
        if needs_bearer:
            build_path_lines.append(
                "token = bearer_token if bearer_token is not None else DEFAULT_BEARER_TOKEN"
            )
            build_path_lines.append("if token and 'Authorization' not in request_headers:")
            build_path_lines.append(
                "    request_headers['Authorization'] = f'Bearer {token}'"
            )
        if req_model and req_media in ("application/json", "application/octet-stream"):
            build_path_lines.append(
                f"request_headers.setdefault('Content-Type', '{req_media}')"
            )

        if query_params:
            build_path_lines.append("params: dict[str, Any] = {}")
            for name, *_rest in query_params:
                n = _snake(name)
                build_path_lines.append(f"if {n} is not None: params['{name}'] = {n}")
        else:
            build_path_lines.append("params = None")

        build_path_lines.extend(["json_body = None", "data = None", "files = None"])
        if req_model:
            if req_media == "application/json":
                build_path_lines.append("if request is not None:")
                build_path_lines.append("    json_body = _model_dump(request)")
            elif req_media == "multipart/form-data":
                build_path_lines.append("if request is not None:")
                build_path_lines.append("    payload = _model_dump(request) or {}")
                build_path_lines.append("    data: dict[str, Any] = {}")
                build_path_lines.append("    files: dict[str, Any] = {}")
                build_path_lines.append("    for _k, _v in payload.items():")
                build_path_lines.append("        if _v is None:")
                build_path_lines.append("            continue")
                build_path_lines.append(
                    "        if isinstance(_v, (bytes, bytearray)):"
                )
                build_path_lines.append("            files[_k] = _v")
                build_path_lines.append("        else:")
                build_path_lines.append("            data[_k] = _v")
                build_path_lines.append("    if not data:")
                build_path_lines.append("        data = None")
                build_path_lines.append("    if not files:")
                build_path_lines.append("        files = None")
            elif req_media == "application/x-www-form-urlencoded":
                build_path_lines.append("if request is not None:")
                build_path_lines.append("    data = _model_dump(request)")
            elif req_media == "application/octet-stream":
                build_path_lines.append("if request is not None:")
                build_path_lines.append("    data = request")
        build_path_lines.append(f"stream_response = {str(has_stream)}")

        decode_lines = []
        for r in m["responses"]:
            status = r["status"]
            model = r["model"]
            media_check = self._media_condition(r.get("media"))
            body_lines = self._response_return_expression(model)
            decode_lines.append(f"if _status == {status} and {media_check}:")
            decode_lines.extend(f"    {line}" for line in body_lines)
        decode_lines.append(
            "raise UnexpectedStatusError(method, url, _status, _text or '')"
        )

        doc = (m["summary"] or m["description"] or op_id).strip().replace('"""', '"""')

        fn = []
        if add_node_decorator:
            fn.append(f"@fn.NodeDecorator('{self.prefix}{op_id}')")
        if unpack_input_levels != 0 and unpack_output_levels != 0:
            fn.append(
                f"@PydanticUnpacker(input_levels={unpack_input_levels}, output_levels={unpack_output_levels})"
            )
        fn.append(f"async def {op_id}({args_src}) -> {alias_name}:")
        fn.append(f'    """{doc}"""')
        fn.append(f"    print('calling op_id', '{self.prefix}{op_id}')")
        fn.append(f"    method = '{method}'")
        fn += [f"    {line}" for line in build_path_lines]
        fn.append(
            "    async with await HTTPTool().run(url=url, method=method, params=params, data=data, json=json_body, files=files, timeout=request_timeout, headers=request_headers, stream=stream_response) as resp:"
        )
        fn.append("        _status = await resp.status()")
        fn.append("        _headers = await resp.headers() or {}")
        fn.append(
            "        _content_type = (_headers.get('Content-Type') or '').split(';', 1)[0].strip().lower()"
        )
        fn.append("        _json = None")
        fn.append("        _text = None")
        fn.append("        _bytes = None")
        if has_stream:
            fn.append("        _events: list[str] = []")
            fn.append("        if _content_type == 'text/event-stream':")
            fn.append("            _buffer = ''")
            fn.append(
                "            async for _chunk in resp.iter_content(chunk_size=1024):"
            )
            fn.append("                try:")
            fn.append("                    _decoded = _chunk.decode('utf-8')")
            fn.append("                except UnicodeDecodeError:")
            fn.append(
                "                    _decoded = _chunk.decode('utf-8', errors='ignore')"
            )
            fn.append("                _buffer += _decoded")
            fn.append("                while '\\n\\n' in _buffer:")
            fn.append(
                "                    _event, _buffer = _buffer.split('\\n\\n', 1)"
            )
            fn.append("                    _event = _event.strip()")
            fn.append("                    if _event:")
            fn.append("                        _events.append(_event)")
            fn.append("            if _buffer.strip():")
            fn.append("                _events.append(_buffer.strip())")
            fn.append("        if _content_type != 'text/event-stream':")
            fn.append(
                "            if _content_type.startswith('text/') or _content_type.endswith('+json') or _content_type == 'application/json' or not _content_type:"
            )
            fn.append("                _text = await resp.text()")
            fn.append(
                "                if _content_type.endswith('+json') or _content_type == 'application/json' or not _content_type:"
            )
            fn.append("                    try:")
            fn.append(
                "                        _json = json.loads(_text) if _text else None"
            )
            fn.append("                        print('json', _json)")
            fn.append("                    except Exception:")
            fn.append("                        _json = None")
            fn.append("            else:")
            fn.append("                _bytes = await resp.content()")
            fn.append(
                "                _text = (_bytes[:200].decode('utf-8', errors='replace') if _bytes else '')"
            )
        else:
            fn.append(
                "        if _content_type.startswith('text/') or _content_type.endswith('+json') or _content_type == 'application/json' or not _content_type:"
            )
            fn.append("            _text = await resp.text()")
            fn.append(
                "            if _content_type.endswith('+json') or _content_type == 'application/json' or not _content_type:"
            )
            fn.append("                try:")
            fn.append(
                "                    _json = json.loads(_text) if _text else None"
            )
            fn.append("                    print('json', _json)")
            fn.append("                except Exception:")
            fn.append("                    _json = None")
            fn.append("        else:")
            fn.append("            _bytes = await resp.content()")
            fn.append(
                "            _text = (_bytes[:200].decode('utf-8', errors='replace') if _bytes else '')"
            )

        fn += [f"    {line}" for line in decode_lines]
        return "\n".join(fn) + "\n"

    def _emit_node_shelf(self, parsed: dict) -> str:
        subshelves = {"__root__": []}
        lines = []

        for m in parsed["methods"]:
            in_subshelf = False
            for tag in m.get("tags", []):
                skanektag = _snake(tag)
                if skanektag not in subshelves:
                    subshelves[skanektag] = []
                subshelves[skanektag].append(m["op_id"])
                in_subshelf = True
            if not in_subshelf:
                subshelves["__root__"].append(m["op_id"])

        for tag, nodes in subshelves.items():
            if tag == "__root__":
                continue
            desc = self._tag_descriptions.get(tag, f"{tag} nodes")
            lines.append(
                f"SUBSHELF_{tag} = fn.Shelf(name='{tag}', description={desc!r}, nodes=["
            )
            for m in nodes:
                lines.append(f"    {m},")
            lines.append("    ],)")

        lines.extend(
            [
                "NODE_SHELF = fn.Shelf(",
                "    name='OpenAPI',",
                "    description='OpenAPI nodes',",
                "    subshelves=[",
            ]
        )

        for tag, nodes in subshelves.items():
            if tag == "__root__":
                continue
            lines.append(f"    SUBSHELF_{tag},")
        lines.append("    ],")

        lines.append(
            "    nodes=[",
        )
        for m in subshelves["__root__"]:
            lines.append(f"    {m},")
        lines.append("    ],)")
        return "\n".join(lines) + "\n"


_RUNTIME_HELPERS = r"""
class UnexpectedStatusError(RuntimeError):
    def __init__(self, method: str, url: str, status_code: int, body: str):
        super().__init__(f"Unexpected {method} {url} -> {status_code}: {body[:200]}")

DEFAULT_HEADERS: dict[str, str] = {}
DEFAULT_BEARER_TOKEN: str | None = None

def set_default_headers(headers: Mapping[str, str] | None) -> None:
    DEFAULT_HEADERS.clear()
    if headers:
        DEFAULT_HEADERS.update(headers)

def set_default_bearer_token(token: str | None) -> None:
    global DEFAULT_BEARER_TOKEN
    DEFAULT_BEARER_TOKEN = token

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

"""An OpenAPI 3.1 document built at compile time from the notebook's analysed functions.

SDK generation and API-gateway import need the contract, not the running app. The compiled app can only
produce its own schema by importing the notebook, which needs every library the notebook imports; this builder
uses the signatures, annotations and docstrings the compiler already extracted, so it works anywhere. Type
annotations it cannot express (a DataFrame, a custom class) become an unconstrained schema marked
``x-unsupported-type`` instead of being dropped silently, and the compile reports them. The output is
deterministic: the same functions give the same bytes."""
from __future__ import annotations

import ast
import contextvars
import json
import re
from typing import Any

from backend.exporters.non_finite import _nb_non_finite_results, _nb_schema_refs
from backend.exporters.task_status_schema import TASK_STATUS_SCHEMA

GENERATED_BY = "compile-time analysis"
_SCALARS: dict[str, dict[str, Any]] = {"int": {"type": "integer"}, "float": {"type": "number"}, "str": {"type": "string"},
            "bool": {"type": "boolean"}, "bytes": {"type": "string", "format": "byte", "contentEncoding": "base64"}, "None": {"type": "null"},
            "NoneType": {"type": "null"}, "Any": {}, "object": {}, "dict": {"type": "object"}, "Dict": {"type": "object"},
            "list": {"type": "array"}, "List": {"type": "array"}, "tuple": {"type": "array"}, "Tuple": {"type": "array"},
            "set": {"type": "array", "uniqueItems": True}, "Set": {"type": "array", "uniqueItems": True},
            "frozenset": {"type": "array", "uniqueItems": True}, "FrozenSet": {"type": "array", "uniqueItems": True}, "deque": {"type": "array", "items": {}}}
# Standard-library value types, described the way the compiled app's own (Pydantic) schema describes them, so the
# compile-time contract and the runtime one agree. A Decimal is a number or a string (NOTEBOOK_API_DECIMAL_AS_STRING).
_STDLIB_TYPES: dict[str, dict[str, Any]] = {"datetime": {"type": "string", "format": "date-time"}, "date": {"type": "string", "format": "date"},
                 "time": {"type": "string", "format": "time"}, "timedelta": {"type": "string", "format": "duration"},
                 "UUID": {"type": "string", "format": "uuid"}, "Path": {"type": "string", "format": "path"},
                 "PurePath": {"type": "string", "format": "path"}, "Decimal": {"anyOf": [{"type": "number"}, {"type": "string"}]}}
# pydantic's predefined constrained and strict types, as pydantic describes them.
_PYDANTIC_TYPES: dict[str, dict[str, Any]] = {
    "PositiveInt": {"type": "integer", "exclusiveMinimum": 0}, "NegativeInt": {"type": "integer", "exclusiveMaximum": 0},
    "NonNegativeInt": {"type": "integer", "minimum": 0}, "NonPositiveInt": {"type": "integer", "maximum": 0},
    "PositiveFloat": {"type": "number", "exclusiveMinimum": 0}, "NegativeFloat": {"type": "number", "exclusiveMaximum": 0},
    "NonNegativeFloat": {"type": "number", "minimum": 0}, "NonPositiveFloat": {"type": "number", "maximum": 0},
    "StrictStr": {"type": "string"}, "StrictInt": {"type": "integer"}, "StrictFloat": {"type": "number"},
    "StrictBool": {"type": "boolean"}, "StrictBytes": {"type": "string", "format": "binary"},
    "HttpUrl": {"type": "string", "maxLength": 2083, "minLength": 1, "format": "uri"},
    "AnyUrl": {"type": "string", "minLength": 1, "format": "uri"},
    "AnyHttpUrl": {"type": "string", "minLength": 1, "format": "uri"},
}
_STDLIB_MODULES = ("datetime.", "uuid.", "decimal.", "pathlib.")
_FIELD_CONSTRAINTS = {"min_length": "minLength", "max_length": "maxLength", "ge": "minimum", "le": "maximum",
                      "gt": "exclusiveMinimum", "lt": "exclusiveMaximum", "pattern": "pattern", "multiple_of": "multipleOf"}
# min_length/max_length bound the count of items of an array and of properties of an object, not only a string's length.
_SIZE_KEYS = {"array": {"minLength": "minItems", "maxLength": "maxItems"},
              "object": {"minLength": "minProperties", "maxLength": "maxProperties"}}


def _folded(node: ast.expr) -> ast.expr:
    """`-5` and `+2.5` parse as a sign applied to a literal: the literal they mean, so negative limits are kept."""
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)) and isinstance(node.operand, ast.Constant) \
            and isinstance(node.operand.value, (int, float)) and not isinstance(node.operand.value, bool):
        return ast.Constant(-node.operand.value if isinstance(node.op, ast.USub) else node.operand.value)
    return node


def _constraints_of(call: ast.Call, models: dict | None = None) -> dict[str, Any]:
    """The JSON Schema limits of a `Field(...)` call, under the keyword's schema name: literals, and the notebook's own
    constants when `models` (see collect_models) knows them."""
    found: dict[str, Any] = {}
    for keyword in call.keywords:
        node, schema_key = _folded(keyword.value), _FIELD_CONSTRAINTS.get(keyword.arg or "")
        if isinstance(node, ast.Name) and (models or {}).get(node.id, {}).get("kind") == "constant":
            node = ast.Constant((models or {})[node.id]["value"])
        if schema_key and isinstance(node, ast.Constant) and isinstance(node.value, (int, float, str)) and not isinstance(node.value, bool):
            found[schema_key] = node.value
    return found


def _specialise_generic(name: str, args: list[str], models: dict | None) -> str | None:
    """The name of a model the notebook's generic pydantic model `name` becomes for the type arguments `args` (`Box[int]`
    gives `Box_int_`): it is added to `models` with its fields' type variables replaced, or None when `name` is not a
    generic model of this notebook or the argument count differs."""
    generic = (models or {}).get(name)
    params = (generic or {}).get("params")
    if models is None or generic is None or not params or len(args) != len(params):
        return None
    sent = _RESULT_SHAPE.get()  # a result keeps a null default that the request schema leaves off (see `specialised`)
    concrete = f"{name}_" + "_".join(re.sub(r"\W+", "_", a) for a in args) + ("_Result" if sent else "_")
    if concrete not in models:
        mapping = dict(zip(params, args))

        def substitute(text: str) -> str:
            return re.sub(r"\b(" + "|".join(map(re.escape, mapping)) + r")\b", lambda m: mapping[m.group(1)], text)

        def specialised(field: dict) -> dict:
            result = {**field, "type": substitute(field["type"])}
            if not sent and result["type"] != field["type"] and field.get("default", 0) is None:
                result.pop("default")  # pydantic leaves a null default off a request field typed by a type variable
            return result

        models[concrete] = {**{k: v for k, v in generic.items() if k != "params"},
                            "fields": [specialised(f) for f in generic["fields"]]}
    return concrete


def _discriminated(schema: dict, prop: str, models: dict | None) -> dict:
    """A union of notebook models whose `prop` field is a Literal, written `Field(discriminator=prop)`, as pydantic
    publishes it: oneOf the models plus the discriminator with each Literal value mapped to its model. Anything that does
    not resolve completely (a variant that is not a model, a missing or non-Literal field) stays the plain union."""
    options = schema.get("anyOf")
    refs = [o.get("$ref") for o in options] if isinstance(options, list) and options and all(isinstance(o, dict) for o in options) else []
    if not refs or not all(isinstance(r, str) and r.startswith("#/components/schemas/") for r in refs):
        return schema
    mapping: dict[str, str] = {}
    for ref in refs:
        model = (models or {}).get(ref.rsplit("/", 1)[1])
        field = next((f for f in (model or {}).get("fields", []) if f["name"] == prop), None)
        found = re.fullmatch(r"(?:typing\.|typing_extensions\.)?Literal\[(.*)\]", str((field or {}).get("type", "")).strip(), re.S)
        if model is None or found is None:
            return schema
        try:
            values = [ast.literal_eval(part) for part in _split_top(found.group(1), ",")]
        except (ValueError, SyntaxError):
            return schema
        if not values or not all(isinstance(v, str) for v in values):
            return schema
        mapping.update({v: ref for v in values})
    return {"oneOf": [{"$ref": r} for r in refs], "discriminator": {"propertyName": prop, "mapping": mapping}}


def _with_limits(schema: dict, limits: dict[str, Any]) -> dict:
    """`schema` with `limits` applied the way Pydantic publishes them: item counts of an array are minItems/maxItems."""
    if not limits:
        return schema
    if "anyOf" in schema:  # Optional[...] and unions: limit the branches they apply to, never the null branch
        return {**schema, "anyOf": [branch if branch.get("type") == "null" else _with_limits(branch, limits) for branch in schema["anyOf"]]}
    renames = _SIZE_KEYS.get(schema.get("type", ""), {})
    return {**schema, **{renames.get(key, key): value for key, value in limits.items()}}
_ENUM_BASES = {"Enum", "IntEnum", "StrEnum"}


def _split_top(text: str, sep: str) -> list[str]:
    parts, depth, current, quote = [], 0, "", ""
    for char in text:
        if quote:  # inside a string literal (a Literal value, a Field pattern): nothing here separates
            quote = "" if char == quote and not current.endswith("\\") else quote
        elif char in "'\"":
            quote = char
        else:
            depth += char in "[("
            depth -= char in "])"
        if char == sep and depth == 0 and not quote:
            parts.append(current.strip())
            current = ""
        else:
            current += char
    parts.append(current.strip())
    return parts


def _json_safe(value: Any) -> bool:
    """Whether `value` can be written to JSON (bytes, sets and the like cannot, and are left out)."""
    import json

    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError):
        return False
    return True


def _base_names(node: ast.ClassDef) -> list[str]:
    return [ast.unparse(base).split("[")[0].split(".")[-1] for base in node.bases]


def _is_dataclass(node: ast.ClassDef) -> bool:
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if ast.unparse(target).split(".")[-1] == "dataclass":
            return True
    return False


def _field_info(statement: ast.AnnAssign, kind: str, total: bool) -> dict | None:
    """One class attribute as {name, type, required, default?, description?}, or None when it is not a field."""
    if not isinstance(statement.target, ast.Name):
        return None
    annotation = ast.unparse(statement.annotation)
    if annotation.startswith(("ClassVar", "typing.ClassVar")):
        return None
    info: dict[str, Any] = {"name": statement.target.id, "type": annotation, "required": True}
    value = statement.value
    if kind == "typeddict":
        match = re.fullmatch(r"(?:typing\.|typing_extensions\.)?(Required|NotRequired)\[(.*)\]", annotation)
        if match:
            info["type"], info["required"] = match.group(2), match.group(1) == "Required"
        else:
            info["required"] = total
        return info
    if value is None:
        return info
    call = value if isinstance(value, ast.Call) and ast.unparse(value.func).split(".")[-1] in ("Field", "field") else None
    if call is not None:
        keywords = {k.arg: k.value for k in call.keywords if k.arg}
        for key in ("description",):
            if key in keywords and isinstance(keywords[key], ast.Constant):
                info[key] = getattr(keywords[key], "value", None)
        extras: dict[str, Any] = {}
        try:
            if "examples" in keywords:
                found = ast.literal_eval(keywords["examples"])
                if isinstance(found, list) and _json_safe(found):
                    extras["examples"] = found
            if "json_schema_extra" in keywords:
                found = ast.literal_eval(keywords["json_schema_extra"])
                if isinstance(found, dict) and _json_safe(found):
                    extras.update({str(k): v for k, v in found.items()})
        except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
            pass
        if extras:
            info["extras"] = extras  # published beside the field's schema, as pydantic does
        discriminator = getattr(keywords.get("discriminator"), "value", None)
        if isinstance(discriminator, str):
            info["discriminator"] = discriminator
        alias = getattr(keywords.get("alias"), "value", None)
        if isinstance(alias, str):
            info["alias"] = alias  # the name the running app publishes and accepts
        if limits := _constraints_of(call):
            info["constraints"] = limits
        named = {_FIELD_CONSTRAINTS[k.arg]: k.value.id for k in call.keywords
                 if k.arg in _FIELD_CONSTRAINTS and isinstance(k.value, ast.Name)}
        if named:  # `Field(multiple_of=STEP)`: the notebook's constant, resolved once every model and constant is known
            info["constraint_names"] = named
        default_node = keywords.get("default", call.args[0] if call.args else None)
        has_default = "default_factory" in keywords or (default_node is not None and not (
            isinstance(default_node, ast.Constant) and default_node.value is Ellipsis))
        info["required"] = not has_default
        if default_node is not None and not isinstance(default_node, ast.Constant) or default_node is None:
            return info
        value = default_node
    if isinstance(value, ast.Constant) and value.value is Ellipsis:
        return info
    info["required"] = False
    try:
        literal = ast.literal_eval(value)
        if _json_safe(literal):
            info["default"] = literal
        else:  # set(), b"ab": not JSON as written, but the running app publishes them (see _constructor_default)
            info["default_expr"] = ast.unparse(value)
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        info["default_expr"] = ast.unparse(value)  # e.g. an Enum member, resolved later when the enum is known
    return info


def _collect_names(tree: ast.Module, found: dict[str, dict]) -> None:
    """Add the top-level type aliases (`Rows = list[float]`, `type Rows = ...`, NewType, an unbound TypeVar), NamedTuple
    classes and number/text constants of `tree` to `found`. A later binding of a name replaces an earlier one."""
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            found.pop(node.name, None)
            if "NamedTuple" in _base_names(node):
                fields = [f for st in node.body if isinstance(st, ast.AnnAssign) and (f := _field_info(st, "namedtuple", True))]
                found[node.name] = {"kind": "namedtuple", "fields": fields}
            continue
        if type(node).__name__ == "TypeAlias" or isinstance(node, ast.AnnAssign):
            target, value = getattr(node, "name", None) or getattr(node, "target", None), getattr(node, "value", None)
        elif isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        else:  # a loop, a tuple assignment, `LIMIT += 1`: the name no longer has one value the source states
            for inner in ast.walk(node):
                if isinstance(inner, ast.Name) and not isinstance(inner.ctx, ast.Load) and not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    found[inner.id] = {"kind": "unknown"}
            continue
        if not isinstance(target, ast.Name) or value is None:
            continue
        found[target.id] = {"kind": "unknown"}
        callee = ast.unparse(value.func).split(".")[-1] if isinstance(value, ast.Call) else ""
        value = _folded(value)  # LOWEST = -10 is a constant a Field limit may name
        if isinstance(value, ast.Constant) and isinstance(value.value, (int, float, str)) and not isinstance(value.value, bool):
            found[target.id] = {"kind": "constant", "value": value.value}
        elif isinstance(value, (ast.Subscript, ast.BinOp, ast.Name, ast.Attribute)):
            found[target.id] = {"kind": "alias", "type": ast.unparse(value)}
        elif isinstance(value, ast.Call) and callee == "NewType" and len(value.args) == 2:
            found[target.id] = {"kind": "alias", "type": ast.unparse(value.args[1])}
        elif isinstance(value, ast.Call) and callee == "TypeVar" and len(value.args) == 1 and not value.keywords:
            found[target.id] = {"kind": "alias", "type": "Any"}


def collect_models(sources: list[str]) -> dict[str, dict]:
    """Pydantic models, dataclasses and TypedDicts defined at the top level of the notebook's code cells, read from
    the source (nothing is imported or run): {name: {"kind", "fields": [{name, type, required, ...}]}}."""
    classes: dict[str, tuple[ast.ClassDef, str]] = {}
    names: dict[str, dict] = {}
    for source in sources:
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            continue
        _collect_names(tree, names)
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                classes[node.name] = (node, "")
    enums = {name: found for name, (node, _) in classes.items() if (found := _enum_members(node)) is not None}
    kinds: dict[str, str] = {}
    changed = True
    while changed:  # a model may extend another model defined in the notebook
        changed = False
        for name, (node, _) in classes.items():
            if name in kinds:
                continue
            bases = _base_names(node)
            kind = ("typeddict" if "TypedDict" in bases else "pydantic" if "BaseModel" in bases else
                    "dataclass" if _is_dataclass(node) else next((kinds[b] for b in bases if b in kinds), None))
            if kind:
                kinds[name], changed = kind, True
    models: dict[str, dict] = {name: found for name, found in names.items() if found["kind"] != "unknown"}

    def fields_of(name: str, seen: tuple = ()) -> list[dict]:
        node = classes[name][0]
        inherited: list[dict] = []
        for base in _base_names(node):
            if base in kinds and base not in seen:
                inherited += fields_of(base, seen + (name,))
        total = not any(k.arg == "total" and isinstance(k.value, ast.Constant) and k.value.value is False for k in node.keywords)
        own = [f for st in node.body if isinstance(st, ast.AnnAssign) and (f := _field_info(st, kinds[name], total))]
        merged = {f["name"]: f for f in inherited}
        merged.update({f["name"]: f for f in own})
        return list(merged.values())

    for name, kind in kinds.items():
        models[name] = {"kind": kind, "fields": fields_of(name)}
        params = _type_parameters(classes[name][0])
        if params and kind == "pydantic":
            models[name]["params"] = params
        if kind == "pydantic" and _forbids_extra(classes[name][0]):
            models[name]["extra"] = "forbid"
    for name, members in enums.items():
        member_values = list(members.values())
        kind_of: str | None = "string" if all(isinstance(v, str) for v in member_values) else "integer" if all(type(v) is int for v in member_values) else None
        models[name] = {"kind": "enum", "members": members, "json_type": kind_of}
    return models


def _type_parameters(node: ast.ClassDef) -> list[str]:
    """The type variables of a generic class: `Generic[T, U]` among the bases, or PEP 695 `class Box[T](BaseModel)`."""
    names = [getattr(p, "name", "") for p in getattr(node, "type_params", [])]
    for base in node.bases:
        if isinstance(base, ast.Subscript) and ast.unparse(base.value).split(".")[-1] == "Generic":
            inner = base.slice.elts if isinstance(base.slice, ast.Tuple) else [base.slice]
            names += [ast.unparse(e) for e in inner]
    return [n for n in names if n.isidentifier()]


def _forbids_extra(node: ast.ClassDef) -> bool:
    """Whether a pydantic model class says `extra="forbid"`: `model_config = ConfigDict(extra="forbid")`, the same as a dict
    literal, or an inner `class Config: extra = "forbid"`."""
    for statement in node.body:
        if isinstance(statement, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "model_config" for t in statement.targets):
            value = statement.value
            if isinstance(value, ast.Call) and ast.unparse(value.func).split(".")[-1] == "ConfigDict":
                return any(k.arg == "extra" and isinstance(k.value, ast.Constant) and k.value.value == "forbid" for k in value.keywords)
            if isinstance(value, ast.Dict):
                return any(isinstance(k, ast.Constant) and k.value == "extra" and isinstance(v, ast.Constant) and v.value == "forbid"
                           for k, v in zip(value.keys, value.values))
        if isinstance(statement, ast.ClassDef) and statement.name == "Config":
            return any(isinstance(inner, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "extra" for t in inner.targets)
                       and isinstance(inner.value, ast.Constant) and inner.value.value == "forbid" for inner in statement.body)
    return False


def _enum_members(node: ast.ClassDef) -> dict[str, Any] | None:
    """{member: value} of an Enum/IntEnum/StrEnum class whose members all have literal values, else None (an auto() member
    or a computed value cannot be described from the source, so the type is reported as unsupported instead of guessed)."""
    if not (set(_base_names(node)) & _ENUM_BASES):
        return None
    members: dict[str, Any] = {}
    for statement in node.body:
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1 and isinstance(statement.targets[0], ast.Name):
            name = statement.targets[0].id
            if name.startswith("_"):
                continue
            try:
                value = ast.literal_eval(statement.value)
            except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
                return None
            if not _json_safe(value) or isinstance(value, (list, dict, set, tuple)):
                return None
            members[name] = value
    return members or None


def _enum_member_value(expression: Any, annotation: Any, models: dict | None) -> tuple[bool, Any]:
    """(True, value) when `expression` is `Enum.MEMBER` of a notebook enum the annotation names (possibly inside Optional)."""
    if not models or not isinstance(expression, str):
        return False, None
    match = re.fullmatch(r"(\w+)\.(\w+)", expression.strip())
    if not match or models.get(match.group(1), {}).get("kind") != "enum":
        return False, None
    members = models[match.group(1)]["members"]
    if match.group(2) not in members or not re.search(rf"\b{match.group(1)}\b", str(annotation or "")):
        return False, None
    return True, members[match.group(2)]


_IN_PYDANTIC: contextvars.ContextVar[bool] = contextvars.ContextVar("_IN_PYDANTIC", default=False)
_DECIMAL_MARK = "x-notebook-to-api-pydantic-decimal"  # removed before the document is returned


def _pydantic_decimals(node: Any, as_string: bool) -> Any:
    """`node` with each Decimal of a pydantic model unmarked: a string when the model is only ever sent (pydantic
    serializes a Decimal as a string), number-or-string when a request may also send it."""
    if isinstance(node, list):
        return [_pydantic_decimals(item, as_string) for item in node]
    if not isinstance(node, dict):
        return node
    if node.get(_DECIMAL_MARK):
        node = {key: value for key, value in node.items() if key != _DECIMAL_MARK}
        return {**{k: v for k, v in node.items() if k != "anyOf"}, "type": "string"} if as_string else node
    return {key: _pydantic_decimals(value, as_string) for key, value in node.items()}


def model_schema(name: str, model: dict, unsupported: set[str] | None, models: dict, used: set[str]) -> dict:
    token = _IN_PYDANTIC.set(model["kind"] == "pydantic")
    try:
        return _model_schema(name, model, unsupported, models, used)
    finally:
        _IN_PYDANTIC.reset(token)


def _model_schema(name: str, model: dict, unsupported: set[str] | None, models: dict, used: set[str]) -> dict:
    if model["kind"] == "enum":
        return {**({"type": model["json_type"]} if model["json_type"] else {}), "enum": list(model["members"].values()), "title": name}
    properties, required = {}, []
    for field in model["fields"]:
        if "default" not in field and "default_expr" in field:
            resolved, value = _enum_member_value(field["default_expr"], field["type"], models)
            if not resolved:
                resolved, value = _constructor_default(field["default_expr"])  # date(...), Decimal("1.5"), frozenset()
            if resolved:
                field = {**field, "default": value}
        schema = type_schema(field["type"], unsupported, models, used)
        if field.get("discriminator"):
            schema = _discriminated(schema, field["discriminator"], models)
        if "$ref" in schema and ("description" in field or "default" in field):
            schema = {"allOf": [schema]}
        limits = dict(field.get("constraints") or {})
        for key, constant in (field.get("constraint_names") or {}).items():
            value = models.get(constant, {}).get("value") if models.get(constant, {}).get("kind") == "constant" else None
            if isinstance(value, (int, float, str)) and not isinstance(value, bool):
                limits[key] = value
        schema = _with_limits(schema, limits)
        if field.get("description"):
            schema["description"] = field["description"]
        if field.get("extras"):
            schema = {**schema, **field["extras"]}
        if "default" in field:
            schema["default"] = field["default"]
        key = field.get("alias") if model["kind"] == "pydantic" and field.get("alias") else field["name"]
        properties[key] = schema
        if field["required"]:
            required.append(key)
    result: dict[str, Any] = {"type": "object", "title": name, "properties": properties, "required": required}
    if model.get("extra") == "forbid":
        result["additionalProperties"] = False
    return result


_RESULT_SHAPE: contextvars.ContextVar[bool] = contextvars.ContextVar("_RESULT_SHAPE", default=False)
# The notebook's import aliases ({"t": "typing", "Day": "datetime.date"}), set while a document is built.
_ALIASES: contextvars.ContextVar[dict] = contextvars.ContextVar("_ALIASES", default={})
# Modules whose names a schema needs without their prefix (typing.Optional is Optional, datetime.date is date).
_PLAIN_MODULES = ("typing_extensions.", "typing.", "collections.abc.", "collections.", "datetime.", "uuid.", "decimal.",
                  "pathlib.", "builtins.")


def import_aliases(sources: list[str]) -> dict[str, str]:
    """{local name: qualified name} for every `import m as a` / `from m import n as a` (and plain `from m import n`)
    in the notebook's top-level code, in cell order. A later top-level assignment, def or class of the same name drops
    it, so a notebook variable is never read as a module. Nothing is imported or evaluated."""
    found: dict[str, str] = {}
    for source in sources:
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        found[alias.asname] = alias.name
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                for alias in node.names:
                    if alias.name != "*":
                        found[alias.asname or alias.name] = f"{node.module}.{alias.name}"
            else:
                targets: list = []
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    targets = [node.name]
                elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                    for target in (node.targets if isinstance(node, ast.Assign) else [node.target]):
                        targets += [n.id for n in ast.walk(target) if isinstance(n, ast.Name)]
                for name in targets:
                    found.pop(name, None)
    return found


def _resolve_aliases(text: str, models: dict | None = None) -> str:
    """`text` with each aliased dotted name written out (t.Optional -> typing.Optional, Day -> datetime.date) and the
    modules a schema does not need dropped. A notebook model of the same name always wins over an alias."""
    aliases = _ALIASES.get()

    def swap(match: re.Match) -> str:
        written = match.group(0)
        head, dot, rest = written.partition(".")
        name = written
        if aliases and head in aliases and not (models and head in models):
            name = aliases[head] + dot + rest
        for module in _PLAIN_MODULES:
            if name.startswith(module) and "." not in name[len(module):]:
                return name[len(module):]
        return written  # a type no schema knows keeps the notebook's own spelling in x-unsupported-type

    return re.sub(r"(?<![\w.'\"])[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", swap, text)
_RESULT_MARK = "\x00result"  # in `used`: the result variant of a model is needed


def _holds_namedtuple(name: str, models: dict, seen: frozenset = frozenset()) -> bool:
    """Whether model `name` has a NamedTuple anywhere in its fields (directly, in a collection, or in a nested dataclass)."""
    model = models.get(name) or {}
    # Only containers the app serializes field by field (dataclasses, TypedDicts): a pydantic model serializes itself,
    # NamedTuples included, as arrays, which its own component already documents.
    if name in seen or model.get("kind") not in ("dataclass", "typeddict"):
        return False
    for field in model.get("fields") or []:
        for word in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", str(field.get("type") or "")):
            other = models.get(word) or {}
            if other.get("kind") == "namedtuple" or (word != name and _holds_namedtuple(word, models, seen | {name})):
                return True
    return False


def result_component_name(name: str, models: dict) -> str:
    """The component name of `name`'s result variant: <Name>Result, made unique against the notebook's own models."""
    candidate = f"{name}Result"
    while candidate in models:
        candidate += "_"
    return candidate


def _result_schema(annotation: Any, unsupported: set[str] | None, models: dict | None, used: set[str] | None) -> dict:
    """type_schema for what an endpoint returns: the shape the running app really sends, which differs from what it
    accepts for a NamedTuple (accepted as an array, returned as an object keyed by its fields)."""
    token = _RESULT_SHAPE.set(True)
    try:
        return type_schema(annotation, unsupported, models, used)
    finally:
        _RESULT_SHAPE.reset(token)


_GENERATOR_RESULTS = ("Iterator", "Generator", "AsyncIterator", "AsyncGenerator")


_KEY_FORMATS = {"UUID": "uuid", "uuid.UUID": "uuid", "date": "date", "datetime.date": "date", "dt.date": "date",
                "datetime": "date-time", "datetime.datetime": "date-time", "dt.datetime": "date-time",
                "time": "time", "datetime.time": "time", "dt.time": "time"}


def _property_names(key: str, unsupported: set[str] | None, models: dict | None, used: set[str] | None) -> dict | None:
    """The `propertyNames` schema pydantic publishes for a dict whose keys are not plain strings: an enum's own schema, the
    values of a Literal, or the format of a UUID / date / datetime / time key (the keys are JSON strings, so no type)."""
    key = key.strip()
    bare = _resolve_aliases(key, models).strip()
    if bare in _KEY_FORMATS:
        return {"format": _KEY_FORMATS[bare]}
    literal = re.fullmatch(r"(?:typing\.)?Literal\[(.*)\]", bare)
    if literal:
        try:
            values = [ast.literal_eval(part) for part in _split_top(literal.group(1), ",")]
        except (ValueError, SyntaxError):
            return None
        return {"enum": values} if values and all(isinstance(v, (str, int)) and not isinstance(v, bool) for v in values) else None
    known = (models or {}).get(bare)
    if known is not None and known.get("kind") == "enum":
        return type_schema(bare, unsupported, models, used)
    return None


_CONSTRAINED_TYPES = {"conint": {"type": "integer"}, "confloat": {"type": "number"}, "constr": {"type": "string"}}


def _constrained_type(text: str, unsupported: set[str] | None, models: dict | None, used: set[str] | None) -> dict | None:
    """pydantic's `conint(ge=1)`, `confloat(...)`, `constr(min_length=2, pattern=...)` and `conlist(int, min_length=1)` as the
    schema they publish (the base type plus the limits), or None when `text` is not one of those calls."""
    match = re.fullmatch(r"(?:pydantic\.)?(conint|confloat|constr|conlist|conset|confrozenset)\((.*)\)", text, re.S)
    if match is None:
        return None
    try:
        call = ast.parse(text, mode="eval").body
    except SyntaxError:
        return None
    if not isinstance(call, ast.Call):
        return None
    limits = _constraints_of(call, models)
    if match.group(1) in ("conlist", "conset", "confrozenset"):
        if len(call.args) != 1:
            return None
        array: dict[str, Any] = {"type": "array", "items": type_schema(ast.unparse(call.args[0]), unsupported, models, used)}
        if match.group(1) != "conlist":
            array["uniqueItems"] = True
        return _with_limits(array, limits)
    return _with_limits(dict(_CONSTRAINED_TYPES[match.group(1)]), limits)


def type_schema(annotation: Any, unsupported: set[str] | None = None, models: dict | None = None,
                used: set[str] | None = None) -> dict:
    """The JSON Schema for a Python annotation given as text; unknown types are unconstrained and flagged. A name in
    `models` (see collect_models) becomes a $ref to components.schemas and is added to `used`."""
    text = _resolve_aliases(str(annotation or "Any").strip().strip("'\""), models)
    unions = _split_top(text, "|")
    if len(unions) > 1:
        return _any_of([type_schema(part, unsupported, models, used) for part in unions])
    constrained = _constrained_type(text, unsupported, models, used)
    if constrained is not None:
        return constrained
    match = re.fullmatch(r"(?:typing\.|collections\.)?(\w+)\[(.*)\]", text)
    if match:
        name, inner = match.groups()
        args = _split_top(inner, ",")
        if name in ("Optional", "Union"):
            return _any_of([type_schema(a, unsupported, models, used) for a in args] + ([{"type": "null"}] if name == "Optional" else []))
        if name in ("list", "List", "set", "Set", "frozenset", "FrozenSet", "deque", "Sequence", "Iterable"):
            return {**_SCALARS.get(name, {"type": "array"}), "items": type_schema(args[0], unsupported, models, used)}
        if name in _GENERATOR_RESULTS:  # the app collects a generator's items into one array; only its yield type counts
            return {"type": "array", "items": type_schema(args[0], unsupported, models, used)}
        if name in ("dict", "Dict", "Mapping"):
            schema = {"type": "object", "additionalProperties": type_schema(args[-1], unsupported, models, used)}
            names = _property_names(args[0], unsupported, models, used) if len(args) == 2 else None
            return {**schema, "propertyNames": names} if names else schema
        if name in ("tuple", "Tuple"):
            if len(args) == 2 and args[1] == "...":
                return {"type": "array", "items": type_schema(args[0], unsupported, models, used)}
            return {"type": "array", "prefixItems": [type_schema(a, unsupported, models, used) for a in args],
                    "minItems": len(args), "maxItems": len(args)}
        if name == "Annotated":  # the metadata does not change the JSON type, only its limits
            limits: dict[str, Any] = {}
            for meta in args[1:]:
                try:
                    node = ast.parse(meta, mode="eval").body
                except SyntaxError:
                    continue
                if isinstance(node, ast.Call) and ast.unparse(node.func).split(".")[-1] == "Field":
                    limits.update(_constraints_of(node, models))
                    limits.update({k.arg: k.value.value for k in node.keywords if k.arg == "description" and isinstance(k.value, ast.Constant)})
            inner = type_schema(args[0], unsupported, models, used)
            for meta in args[1:]:
                found = re.search(r"discriminator\s*=\s*['\"](\w+)['\"]", meta)
                if found and meta.lstrip().startswith(("Field(", "pydantic.Field(")):
                    inner = _discriminated(inner, found.group(1), models)
            return _with_limits(inner, limits)
        if name == "Literal":
            return _literal_schema(args)
        specialised = _specialise_generic(name, args, models)
        if specialised is not None:
            return type_schema(specialised, unsupported, models, used)
    bare = text.removeprefix("typing.").removeprefix("collections.")
    for module in _STDLIB_MODULES:
        bare = bare.removeprefix(module)
    bare = bare.removeprefix("pydantic.types.").removeprefix("pydantic.networks.").removeprefix("pydantic.")
    if bare in _PYDANTIC_TYPES and not (models and bare in models):
        return dict(_PYDANTIC_TYPES[bare])
    if bare == "timedelta" and _RESULT_SHAPE.get() and not (models and bare in models):
        return {"type": "number", "description": "Duration in seconds."}  # how the app's JSON encoder sends it
    if bare in _STDLIB_TYPES and not (models and bare in models):
        if bare == "Decimal" and _IN_PYDANTIC.get():
            return {**_STDLIB_TYPES[bare], _DECIMAL_MARK: True}
        return {**_STDLIB_TYPES[bare]}
    known = (models or {}).get(bare, {})
    if known.get("kind") == "alias":  # without itself, so a recursive alias ends as an unsupported type
        return type_schema(known["type"], unsupported, {k: v for k, v in (models or {}).items() if k != bare}, used)
    if known.get("kind") == "namedtuple" and _RESULT_SHAPE.get():
        # A returned NamedTuple is sent as an object keyed by its fields (the generated app's _json_safe), every field present.
        properties = {f["name"]: type_schema(f["type"], unsupported, models, used) for f in known["fields"]}
        return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}
    if known.get("kind") == "namedtuple":
        items = [{**type_schema(f["type"], unsupported, models, used), **({"default": f["default"]} if "default" in f else {})} for f in known["fields"]]
        return {"type": "array", "prefixItems": items, "minItems": sum(1 for f in known["fields"] if f["required"]), "maxItems": len(items)}
    if known and known["kind"] != "constant":
        if _RESULT_SHAPE.get() and _holds_namedtuple(bare, models or {}):
            # Sent with its NamedTuples as objects, unlike the same model as a parameter: a result variant of its own.
            if used is not None:
                used.add(bare + _RESULT_MARK)
            return {"$ref": f"#/components/schemas/{result_component_name(bare, models or {})}"}
        if used is not None:
            used.add(bare)
        return {"$ref": f"#/components/schemas/{bare}"}
    if bare in _SCALARS:
        if bare == "bytes" and _RESULT_SHAPE.get():
            from backend.generator.api_generator import BYTES_RESULT_NOTE
            return {"type": "string", "description": BYTES_RESULT_NOTE}
        return dict(_SCALARS[bare])
    if unsupported is not None:
        unsupported.add(text)
    return {"x-unsupported-type": text}


_JSON_TYPES = {bool: "boolean", int: "integer", float: "number", str: "string"}


def _literal_schema(args: list[str]) -> dict:
    """Literal[...] keeps the Python type of its values (Literal[1, 2] is integers, Literal[True] a boolean)."""
    values = []
    for text in args:
        try:
            values.append(ast.literal_eval(text.strip()))
        except (ValueError, SyntaxError):
            values.append(text.strip().strip("'\""))
    kinds = {_JSON_TYPES.get(type(v)) for v in values if v is not None}
    schema: dict[str, Any] = {}
    if len(kinds) == 1 and None not in kinds and all(v is not None for v in values):
        schema["type"] = kinds.pop()
    values = [v for v in values if _json_safe(v)]
    if len(values) == 1:
        schema["const"] = values[0]
    else:
        schema["enum"] = values
    return schema


_CONSTRUCTORS = {"timedelta": "timedelta", "date": "date", "datetime": "datetime", "Decimal": "Decimal", "frozenset": "set", "set": "set",
                 "tuple": "sequence", "list": "sequence", "dict": "dict"}
_CONSTRUCTOR_MODULES = ("", "datetime", "dt", "decimal", "builtins")


def _fold_constant(node: ast.AST) -> tuple[bool, Any]:
    """(True, value) for arithmetic on number literals only (`60 * 5`, `1 << 40`, `-1.5`, `2 ** 10`, `10 / 4`) or `+` on
    string literals; nothing else is evaluated. Bounded, so a hostile expression cannot be made to compute much."""
    import operator

    if isinstance(node, ast.Constant):
        value = node.value
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return False, None
        return True, value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        ok, value = _fold_constant(node.operand)
        if ok and isinstance(value, (int, float)):
            return True, -value if isinstance(node.op, ast.USub) else value
        return False, None
    if isinstance(node, ast.BinOp):
        ok_left, left = _fold_constant(node.left)
        ok_right, right = _fold_constant(node.right)
        if not (ok_left and ok_right):
            return False, None
        if isinstance(node.op, ast.Add) and isinstance(left, str) and isinstance(right, str):
            return (True, left + right) if len(left) + len(right) <= 10_000 else (False, None)
        if isinstance(left, str) or isinstance(right, str):
            return False, None
        operations = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
                      ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow,
                      ast.LShift: operator.lshift, ast.RShift: operator.rshift}
        operation = operations.get(type(node.op))
        if operation is None:
            return False, None
        try:
            if isinstance(node.op, ast.Pow) and (abs(right) > 64 or abs(left) > 1 << 64):
                return False, None
            if isinstance(node.op, (ast.LShift, ast.RShift)) and (not isinstance(left, int) or not isinstance(right, int) or not 0 <= right <= 256):
                return False, None
            value = operation(left, right)
        except (ArithmeticError, TypeError, ValueError):
            return False, None
        if isinstance(value, complex) or (isinstance(value, float) and value != value) or (isinstance(value, float) and value in (float("inf"), float("-inf"))):
            return False, None
        return True, value
    return False, None


def _constructor_default(expression: Any) -> tuple[bool, Any]:
    """(True, the JSON value the running app publishes) for a default written as a standard-library constructor call
    whose arguments are all literals: `date(2024, 1, 2)` "2024-01-02", `datetime(...)` its ISO form, `timedelta(...)` its ISO 8601 duration, a `b"..."` literal its text, `Decimal("1.5")`
    "1.5", `frozenset()` / `set()` / `tuple()` / `list()` [], `dict()` {}, and `tuple([1, 2])` [1, 2]. Nothing is
    evaluated: anything else (a call of the notebook's own, a computed argument, a non-empty set, whose order the
    app does not fix) is (False, None) and the default stays unpublished."""
    import datetime as _datetime
    import decimal as _decimal

    try:
        node = ast.parse(str(expression).strip(), mode="eval").body
    except SyntaxError:
        return False, None
    if isinstance(node, (ast.BinOp, ast.UnaryOp)):  # 60 * 5, 1 << 40
        return _fold_constant(node)
    if isinstance(node, ast.Constant) and isinstance(node.value, bytes):  # b"ab": text, as the running app publishes it
        try:
            return True, node.value.decode("utf-8")
        except UnicodeDecodeError:
            return False, None
    if not isinstance(node, ast.Call):
        return False, None
    dotted = ast.unparse(node.func)
    module, _, name = dotted.rpartition(".")
    kind = _CONSTRUCTORS.get(name)
    if kind is None or module not in _CONSTRUCTOR_MODULES:
        return False, None
    try:
        args = [ast.literal_eval(a) for a in node.args]
        kwargs = {k.arg: ast.literal_eval(k.value) for k in node.keywords if k.arg}
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return False, None
    if len(kwargs) != len(node.keywords):  # **spread
        return False, None
    try:
        if kind == "date" and all(isinstance(a, int) and not isinstance(a, bool) for a in [*args, *kwargs.values()]):
            return True, _datetime.date(*args, **kwargs).isoformat()
        if kind == "datetime" and "tzinfo" not in kwargs and all(isinstance(a, int) and not isinstance(a, bool) for a in [*args, *kwargs.values()]):
            return True, _datetime.datetime(*args, **kwargs).isoformat()
        if kind == "Decimal" and len(args) == 1 and not kwargs and isinstance(args[0], (str, int)) and not isinstance(args[0], bool):
            value = _decimal.Decimal(args[0])
            return (True, str(value)) if value.is_finite() else (False, None)
        if kind == "timedelta" and len(args) <= 7 and all(isinstance(a, (int, float)) and not isinstance(a, bool) for a in [*args, *kwargs.values()]):
            from pydantic_core import to_json  # the ISO 8601 text pydantic itself publishes, e.g. PT5S or P1DT2H

            return True, json.loads(to_json(_datetime.timedelta(*args, **kwargs)))
        if kind == "set" and not args and not kwargs:
            return True, []
        if kind == "sequence" and not kwargs and len(args) <= 1:
            items = list(args[0]) if args else []
            if args and not isinstance(args[0], (list, tuple)):
                return False, None
            return (True, items) if _json_safe(items) else (False, None)
        if kind == "dict" and not args and _json_safe(kwargs):
            return True, kwargs
    except (ValueError, TypeError, ArithmeticError, OverflowError):
        return False, None
    return False, None


_DATE_DEFAULT = re.compile(r"(?:datetime\.)?date\(\s*(\d{4})\s*,\s*(\d{1,2})\s*,\s*(\d{1,2})\s*\)")
_DECIMAL_DEFAULT = re.compile(r"(?:decimal\.)?Decimal\(\s*['\"]([^'\"]*)['\"]\s*\)")


def _allows_null(schema: dict) -> bool:
    if schema.get("type") == "null" or schema == {} or "x-unsupported-type" in schema:  # unconstrained: null is allowed
        return True
    return any(isinstance(option, dict) and (option.get("type") == "null" or option == {}) for option in schema.get("anyOf", []))


def _any_of(options: list[dict]) -> dict:
    flat = []
    for option in options:  # pydantic writes Optional[Union[A, B]] as one anyOf [A, B, null], not an anyOf inside an anyOf
        if isinstance(option, dict) and set(option) == {"anyOf"} and isinstance(option["anyOf"], list):
            flat.extend(option["anyOf"])
        else:
            flat.append(option)
    unique = []
    for option in flat:
        if option not in unique:
            unique.append(option)
    return unique[0] if len(unique) == 1 else {"anyOf": unique}


API_KEY_SCHEME = {"type": "apiKey", "in": "header", "name": "X-API-Key"}
_VALIDATION_SCHEMAS = {
    "HTTPValidationError": {"properties": {"detail": {"items": {"$ref": "#/components/schemas/ValidationError"}, "title": "Detail", "type": "array"}},
                            "title": "HTTPValidationError", "type": "object"},
    "ValidationError": {"properties": {"loc": {"items": {"anyOf": [{"type": "string"}, {"type": "integer"}]}, "title": "Location", "type": "array"},
                                       "msg": {"title": "Message", "type": "string"}, "type": {"title": "Error Type", "type": "string"}},
                        "required": ["loc", "msg", "type"], "title": "ValidationError", "type": "object"},
}


def plain_response(description: str, detail: str) -> dict:
    return {"description": description, "content": {"application/json": {"example": {"detail": detail}}}}


def _error_responses(name: str) -> dict[str, dict]:
    """The standard non-200 responses every compiled endpoint can return (what the live app's OpenAPI declares)."""
    def plain(description: str, detail: str) -> dict:
        return {"description": description, "content": {"application/json": {"example": {"detail": detail}}}}

    return {
        "401": plain("Missing or invalid X-API-Key header.", "Invalid API key"),
        "413": plain("Request body larger than NOTEBOOK_API_MAX_REQUEST_BYTES.", "Request body exceeds the maximum allowed size"),
        "422": {"description": "Validation Error", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/HTTPValidationError"}}}},
        "429": plain("Rate limit exceeded (see NOTEBOOK_API_RATE_LIMIT_PER_MINUTE).", "Rate limit exceeded"),
        "500": plain(f"'{name}' raised an exception, or returned a value that isn't JSON-serializable.", f"'{name}' raised an error"),
    }


def build_static_openapi(functions: list[dict], title: str = "Notebook API", version: str = "1.0.0",
                         tags: dict[str, str] | None = None, deprecated: dict[str, Any] | None = None,
                         models: dict[str, dict] | None = None, background: set[str] | None = None,
                         aliases: dict[str, str] | None = None,
                         policies: dict[str, dict[str, Any]] | None = None) -> tuple[dict, list[str]]:
    """(document, sorted unsupported annotations). `tags` maps function name to its tag, `deprecated` is the
    compiler's {name: reason} mapping. `background` names the functions compiled into task_id endpoints. `aliases`
    is the notebook's import_aliases(), so `t.Optional[int]` or `dt.date` reads as the type it names. `policies` maps a
    function name to its operation's x-notebook-to-api-* policy keys (api_generator.operation_policy_extensions)."""
    token = _ALIASES.set(dict(aliases or {}))
    try:
        return _build_static_openapi(functions, title, version, tags, deprecated, models, background, policies)
    finally:
        _ALIASES.reset(token)


def _build_static_openapi(functions: list[dict], title: str, version: str, tags: dict[str, str] | None,
                          deprecated: dict[str, Any] | None, models: dict[str, dict] | None,
                          background: set[str] | None,
                          policies: dict[str, dict[str, Any]] | None = None) -> tuple[dict, list[str]]:
    unsupported: set[str] = set()
    used: set[str] = set()
    paths: dict[str, dict] = {}
    for func in functions:
        name = func["name"]
        props, required = {}, []
        for arg in func.get("args", []):
            # `*rest` is an optional array field and `**opts` an optional object field, exactly as the compiled app's
            # request model takes them (see api_generator's var_positional / var_keyword handling).
            from backend.generator.api_generator import _binary_kind
            schema = {} if _binary_kind(arg.get("type")) else type_schema(arg.get("type"), unsupported, models, used)
            default = arg.get("default")
            if _binary_kind(arg.get("type")):
                # Bytes, bytearray and binary files arrive as base64 (or a data: URI), as the compiled app publishes them.
                nullable = "Optional" in str(arg.get("type")) or "None" in str(arg.get("type")) or (arg.get("has_default") and default is None)
                schema = {**({"anyOf": [{"type": "string"}, {"type": "null"}]} if nullable else {"type": "string"}),
                          "format": "byte", "contentEncoding": "base64"}
                if isinstance(default, (bytes, bytearray)):
                    try:
                        arg = {**arg, "default": bytes(default).decode("utf-8")}
                    except UnicodeDecodeError:
                        pass
            if not arg.get("type") and arg.get("has_default") and arg.get("default_is_literal", True) and default is not None:
                # no annotation: the compiled app types the field from its default value
                if isinstance(default, bool):
                    schema = {"type": "boolean"}
                elif isinstance(default, int):
                    schema = {"anyOf": [{"type": "integer"}, {"type": "number"}]}
                elif isinstance(default, float):
                    schema = {"type": "number"}
                elif isinstance(default, str):
                    schema = {"type": "string"}
            if arg.get("description"):
                schema["description"] = arg["description"]
            if arg.get("has_default") and arg.get("default_is_literal", True) and _json_safe(arg.get("default")):
                description = schema.pop("description", None)
                if arg.get("default") is None and not _allows_null(schema):
                    schema = {"anyOf": [schema, {"type": "null"}]}  # what the compiled app does too: a None default accepts null
                elif "$ref" in schema:
                    schema = {"allOf": [schema]}
                schema["default"] = arg.get("default")
                if description:
                    schema["description"] = description
            elif arg.get("has_default") and not arg.get("default_is_literal", True):
                resolved, value = _enum_member_value(arg.get("default"), arg.get("type"), models)
                decimal_default = _DECIMAL_DEFAULT.fullmatch(str(arg.get("default") or "").strip())
                if decimal_default and not resolved:
                    schema = {**schema, "default": decimal_default.group(1)}  # a Decimal travels as a string
                if resolved:
                    schema = {**schema, "default": value}  # a $ref with a sibling default, exactly as the running app serves it
                elif not decimal_default and _constructor_default(arg.get("default"))[0]:
                    schema = {**schema, "default": _constructor_default(arg.get("default"))[1]}  # date(...), frozenset(), ...
                elif _DATE_DEFAULT.fullmatch(str(arg.get("default") or "").strip()):
                    year, month, day = (int(part) for part in _DATE_DEFAULT.fullmatch(str(arg["default"]).strip()).groups())  # type: ignore[union-attr]
                    schema = {**schema, "default": f"{year:04d}-{month:02d}-{day:02d}"}
            props[arg["name"]] = schema
            if not arg.get("has_default"):
                required.append(arg["name"])
        body = {"type": "object", "properties": props, "required": required}
        doc = (func.get("docstring") or "").strip()
        is_background = bool(background and name in background)
        success = {"description": "Successful Response", "content": {"application/json": {
            "schema": {"type": "object", "properties": {"result": _result_schema(func.get("return_type"), unsupported, models, used)},
                       "required": ["result"]}}}}
        responses = _error_responses(name)
        if is_background:  # a task_id endpoint: its own two failure modes replace the synchronous 500
            success = {"description": f"Task enqueued. Poll GET /tasks/{{task_id}} for the completed {func.get('return_type') or 'result'} result.",
                       "content": {"application/json": {"example": {"task_id": "<uuid>", "status": "processing"}}}}
            responses.pop("500", None)
            responses = {"400": plain_response("callback_url was given but isn't an http:// or https:// URL, or resolves to a non-public address.",
                                               "callback_url must be an http:// or https:// URL"),
                         **responses,
                         "503": plain_response("Too many pending background tasks (see NOTEBOOK_API_MAX_TASKS).",
                                               "Too many pending background tasks (limit 10000); try again once some have finished.")}
        operation: dict[str, Any] = {
            "operationId": name, "summary": doc.splitlines()[0] if doc else name,
            "tags": [(tags or {}).get(name, "General")],
            "requestBody": {"required": bool(required), "content": {"application/json": {"schema": body}}},
            "responses": {"200": success, **responses},
            "security": [{"ApiKeyAuth": []}],
        }
        if doc:
            operation["description"] = doc
        if is_background:  # what the served app publishes for a task_id endpoint, so clients built from this contract poll
            operation["parameters"] = [{"name": "callback_url", "in": "query", "required": False,
                                        "schema": {"anyOf": [{"type": "string"}, {"type": "null"}], "title": "Callback Url"}}]
            operation["x-notebook-to-api-async"] = True
            if func.get("return_type"):
                operation["x-notebook-to-api-return-type"] = func.get("return_type")
            operation["x-notebook-to-api-result-schema"] = _result_schema(func.get("return_type"), unsupported, models, used)
        if deprecated and name in deprecated:
            operation["deprecated"] = True
        operation.update((policies or {}).get(name, {}))
        paths[f"/{name}"] = {"post": operation}
    if background and any(name in background for name in (f.get("name") for f in functions)):
        paths["/tasks/{task_id}"] = {"get": {  # the poll every background endpoint points to (its result arrives here)
            "operationId": "get_task_tasks__task_id__get", "summary": "Get Task",
            "parameters": [{"name": "task_id", "in": "path", "required": True, "schema": {"type": "string", "title": "Task Id"}}],
            "responses": {"200": {"description": "Successful Response", "content": {"application/json": {"schema": TASK_STATUS_SCHEMA}}},
                          "401": plain_response("Missing or invalid X-API-Key header.", "Invalid API key"),
                          "422": {"description": "Validation Error", "content": {"application/json": {
                              "schema": {"$ref": "#/components/schemas/HTTPValidationError"}}}},
                          "404": plain_response("No task with this task_id (unknown, evicted or deleted).", "Task not found")},
            "security": [{"ApiKeyAuth": []}]}}
    document = {"openapi": "3.1.0", "info": {"title": title, "version": version, "x-generated-by": GENERATED_BY},
                "paths": paths}
    schemas: dict[str, dict] = {}
    pending = sorted(used)
    while pending:  # a model's fields may name further models
        name = pending.pop(0)
        if name in schemas:
            continue
        if name.endswith(_RESULT_MARK):
            base = name[: -len(_RESULT_MARK)]
            token = _RESULT_SHAPE.set(True)
            try:
                variant = model_schema(result_component_name(base, models or {}), (models or {})[base], unsupported, models or {}, used)
            finally:
                _RESULT_SHAPE.reset(token)
            schemas[name] = variant
        else:
            schemas[name] = model_schema(name, (models or {})[name], unsupported, models or {}, used)
        pending = sorted((set(pending) | used) - set(schemas))
    schemas = {(result_component_name(k[: -len(_RESULT_MARK)], models or {}) if k.endswith(_RESULT_MARK) else k): v
               for k, v in schemas.items()}
    requested: set[str] = set()
    for item in paths.values():
        for op in item.values():
            _nb_schema_refs(op.get("requestBody", {}), schemas, requested)
    schemas = {k: _pydantic_decimals(v, k not in requested) for k, v in schemas.items()}
    schemas.update(_VALIDATION_SCHEMAS)
    document["components"] = {"schemas": dict(sorted(schemas.items())), "securitySchemes": {"ApiKeyAuth": dict(API_KEY_SCHEME)}}
    # The app's default; one run with another NOTEBOOK_API_NON_FINITE publishes its own contract at /openapi.json.
    return _nb_non_finite_results(document, "null"), sorted(unsupported)

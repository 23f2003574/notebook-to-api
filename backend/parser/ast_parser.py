import ast
import re
from typing import Any


# Matches a Google-style docstring section header introducing per-
# parameter documentation -- see _parse_docstring_arg_descriptions below
# for what this is for. "Parameters:" (with the trailing colon, unlike
# NumPy's own underlined "Parameters\n----------" style, which this does
# not attempt to parse) is accepted as a common variant seen in the wild
# alongside Google's own "Args:"/"Arguments:".
_ARG_SECTION_HEADER_PATTERN = re.compile(r"^(Args|Arguments|Parameters):$")

# Matches one entry's own "name: description" or "name (type): description"
# opening line within an Args:-style section, e.g. "x: The input value."
# or "epochs (int): Number of training passes, defaults to 10." -- the
# optional "(type)" is accepted but never used (the notebook function's
# own real annotation, not free-text repeated in a docstring, is always
# authoritative for the generated field's actual type).
#
# A leading "**" or "*" (e.g. "**kwargs: Arbitrary keyword arguments.",
# the standard Google style guide's own example for documenting a
# **kwargs catch-all) is accepted and discarded -- extract_functions_
# from_code stores a **kwargs parameter's own name without the stars
# (ast.arguments.kwarg.arg is just "kwargs"), so a docstring entry
# spelled with them wouldn't otherwise match this pattern at all.
# Before this, such a line didn't just fail to attach a description to
# the catch-all parameter -- since it didn't match here, the loop below
# treated it as an ordinary continuation line of whichever entry came
# right before it in the docstring, silently appending its text onto
# that unrelated parameter's own description instead.
_ARG_ENTRY_PATTERN = re.compile(r"^\*{0,2}([A-Za-z_]\w*)\s*(?:\([^)]*\))?\s*:\s*(.*)$")


def _parse_docstring_arg_descriptions(docstring):
    """{parameter_name: description} for every parameter documented in
    `docstring`'s own Google-style "Args:"/"Arguments:"/"Parameters:"
    section, or {} if `docstring` is empty or has no such section.

    Before this, a notebook author's own per-parameter documentation --
    already sitting right there in the function's docstring, exactly
    where a human reading the notebook already looks -- was completely
    discarded: extract_functions_from_code only ever kept the docstring
    as one opaque whole-function blob (used for the endpoint's own
    OpenAPI "description"), with nothing splitting out which sentence
    described which parameter. generate_fastapi_code (api_generator.py)
    had no choice but to fall back to a generic "Parameter 'x' of type
    T" for every single field's own description, no matter how
    thoroughly the notebook author had actually documented it.

    Only Google-style is parsed (a single "Args:"-style header followed
    by indented "name: description" entries) -- NumPy's underlined
    "Parameters\\n----------" style and Sphinx's ":param x:" style are
    deliberately not handled here, to keep this to one well-tested
    convention rather than three partially-supported ones. A docstring
    using either of those simply yields {} here, exactly as if it had no
    per-parameter documentation at all -- the same graceful "nothing to
    extract" fallback a docstring with no Args:-style section at all
    already gets.

    A description spanning multiple lines (a long sentence a human
    wrapped across lines, each indented further than its own "name:"
    line) is joined back into one description with single spaces, the
    same normalization ast.get_docstring(clean=True) already applies to
    the docstring as a whole.
    """
    if not docstring:
        return {}

    lines = docstring.splitlines()
    descriptions: dict[str, str] = {}

    in_section = False
    section_indent = None
    current_name = None
    current_parts = []

    def flush():
        if current_name is not None:
            text = " ".join(part for part in current_parts if part).strip()
            if text:
                descriptions[current_name] = text

    for line in lines:
        stripped = line.strip()

        if not in_section:
            if _ARG_SECTION_HEADER_PATTERN.match(stripped):
                in_section = True
                section_indent = None
            continue

        if not stripped:
            # A blank line inside the section -- could just be spacing
            # between entries (common when each is more than one
            # sentence), so it doesn't end the section on its own; only
            # an actual dedent (another section header, or the docstring
            # simply ending back at a shallower indent) does that below.
            continue

        indent = len(line) - len(line.lstrip())

        if section_indent is None:
            section_indent = indent
        elif indent < section_indent:
            # Dedented back out of the Args:-style section entirely --
            # e.g. a "Returns:" header at the same level "Args:" itself
            # started at.
            break

        match = _ARG_ENTRY_PATTERN.match(stripped)

        if indent == section_indent and match:
            flush()
            current_name = match.group(1)
            current_parts = [match.group(2)]
        elif current_name is not None:
            # A continuation line, indented further than this entry's
            # own "name:" line -- part of the same parameter's
            # description, wrapped onto another line.
            current_parts.append(stripped)

    flush()

    return descriptions


# Matches a Google-style docstring section header introducing the
# function's own return-value documentation -- see
# _parse_docstring_return_description below for what this is for.
_RETURN_SECTION_HEADER_PATTERN = re.compile(r"^(Returns|Return):$")


def _parse_docstring_return_description(docstring):
    """The notebook author's own free-text description of what a
    function returns, from `docstring`'s own Google-style "Returns:"/
    "Return:" section -- or None if `docstring` is empty or has no such
    section.

    The mirror image of _parse_docstring_arg_descriptions above, for the
    identical reason: generate_fastapi_code (api_generator.py) had no
    choice but to fall back to a generic "Returns {return_type}" for
    every single endpoint's own OpenAPI response description, no matter
    how thoroughly a notebook author had actually documented what the
    function returns.

    Unlike an Args:-style section (one "name: description" entry per
    parameter), a Returns:-style section is just a single, possibly
    multi-line, free-text description with no "name:" prefix of its own
    -- so this simply joins every line in the section (from the line
    right after the header, until a dedent back out of it) with single
    spaces, the same "long sentence a human wrapped across lines"
    normalization _parse_docstring_arg_descriptions already applies per
    entry.

    None (not "") for a docstring with no Returns:-style section at all,
    or one whose own body is empty/all-whitespace -- the same "distinct
    from an empty string" convention `docstring` and each parameter's own
    "description" already follow, so the generator can tell "author
    didn't document this" apart from "documented, but genuinely empty"
    via a single falsy check either way.
    """
    if not docstring:
        return None

    lines = docstring.splitlines()

    in_section = False
    section_indent = None
    parts = []

    for line in lines:
        stripped = line.strip()

        if not in_section:
            if _RETURN_SECTION_HEADER_PATTERN.match(stripped):
                in_section = True
                section_indent = None
            continue

        if not stripped:
            # A blank line inside the section -- could just be spacing
            # before/after the description -- doesn't end it on its own,
            # the same reasoning _parse_docstring_arg_descriptions
            # already applies for its own per-entry blank lines.
            continue

        indent = len(line) - len(line.lstrip())

        if section_indent is None:
            section_indent = indent
        elif indent < section_indent:
            # Dedented back out of the Returns:-style section entirely
            # -- e.g. a "Raises:" header at the same level "Returns:"
            # itself started at.
            break

        parts.append(stripped)

    text = " ".join(parts).strip()

    return text or None


# Matches a Google-style docstring section header introducing the
# function's own documented exceptions -- see
# _parse_docstring_raises_descriptions below for what this is for.
_RAISES_SECTION_HEADER_PATTERN = re.compile(r"^(Raises|Raise):$")

# Matches one entry's own "ExceptionType: description" opening line
# within a Raises:-style section, e.g. "ValueError: If x is negative."
# Unlike _ARG_ENTRY_PATTERN, the name half is allowed to contain dots
# (e.g. "requests.exceptions.Timeout"), since an exception is commonly
# documented by its fully-qualified name rather than a bare identifier.
_RAISES_ENTRY_PATTERN = re.compile(r"^([A-Za-z_][\w.]*)\s*:\s*(.*)$")


def _parse_docstring_raises_descriptions(docstring):
    """{exception_name: description} for every exception documented in
    `docstring`'s own Google-style "Raises:"/"Raise:" section, in the
    order each was written, or {} if `docstring` is empty or has no such
    section.

    The mirror image of _parse_docstring_arg_descriptions above, applied
    to the one Google-style docstring section neither that function nor
    _parse_docstring_return_description already covers: before this, a
    notebook author's own documentation of *what can go wrong* -- e.g.
    "Raises:\\n    ValueError: If x is negative." -- was completely
    discarded. Every notebook function's own exception is already caught
    generically by generate_fastapi_code's own try/except around the
    call to notebook_module.{func_name}(...) and reported as a 500 with
    a fixed, generic OpenAPI response description ("raised an exception,
    or returned a value that isn't JSON-serializable") no matter how
    thoroughly the author had actually documented which exceptions are
    expected and why -- discarding real, author-written failure-mode
    documentation exactly the way response_description used to for
    "Returns:" before _parse_docstring_return_description existed.

    Parsed the same way _parse_docstring_arg_descriptions parses its own
    "name: description" entries -- one exception name per entry, with a
    description that can wrap onto further, deeper-indented lines joined
    back into one sentence with single spaces -- since both sections
    share the identical Google-style "name: description, optionally
    wrapped" shape. Kept as a plain dict (not a list) so a duplicate
    exception name -- e.g. the same ValueError documented twice for two
    different failure conditions -- keeps only its later entry, mirroring
    _parse_docstring_arg_descriptions' own "last one wins" behavior for a
    duplicate parameter name.
    """
    if not docstring:
        return {}

    lines = docstring.splitlines()
    descriptions: dict[str, str] = {}

    in_section = False
    section_indent = None
    current_name = None
    current_parts = []

    def flush():
        if current_name is not None:
            text = " ".join(part for part in current_parts if part).strip()
            if text:
                descriptions[current_name] = text

    for line in lines:
        stripped = line.strip()

        if not in_section:
            if _RAISES_SECTION_HEADER_PATTERN.match(stripped):
                in_section = True
                section_indent = None
            continue

        if not stripped:
            continue

        indent = len(line) - len(line.lstrip())

        if section_indent is None:
            section_indent = indent
        elif indent < section_indent:
            break

        match = _RAISES_ENTRY_PATTERN.match(stripped)

        if indent == section_indent and match:
            flush()
            current_name = match.group(1)
            current_parts = [match.group(2)]
        elif current_name is not None:
            current_parts.append(stripped)

    flush()

    return descriptions


def deduplicate_functions_by_name(functions):
    """Collapse repeated function definitions, keeping the last one.

    Notebooks are edited iteratively: a cell defining `def add(...)` is
    commonly re-run later with a fixed/changed body under the same name.
    If every extracted definition were kept, the generated FastAPI app
    would register multiple routes for the identical path/method pair.
    Route matching resolves to whichever was registered *first*, while the
    OpenAPI schema (a dict keyed by path) reflects whichever was
    registered *last* -- so the served behaviour and the documented
    behaviour would silently diverge. Keeping only the last definition per
    name matches what actually happens if the whole notebook were executed
    top to bottom in a single kernel: the later `def` always wins.
    """
    deduped = {}

    for func in functions:
        deduped[func["name"]] = func

    return list(deduped.values())


def is_parseable_python(code):
    """Return True if `code` is syntactically valid Python.

    Used to drop cells whose content is still not valid Python after magic
    stripping (e.g. the body of a `%%bash` cell magic) before they are
    written into the generated runtime module, rather than shipping a
    module that fails to import.

    Compiled, not just parsed: some errors only surface at compile time
    (`return` inside an `except*` block, `nonlocal` at module level), and such
    a cell passed ast.parse yet made the generated module raise SyntaxError on
    import. Top-level `await` stays allowed -- the runtime module runs those
    cells with the same flag.
    """
    try:
        compile(code, "<cell>", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
        return True
    except SyntaxError:
        return False


# Node types that introduce a new Python scope. A function defined inside
# one of these (a class method, or a function nested inside another
# function) is not callable as a free-standing module-level function, so it
# must not be walked into when looking for API-exposable functions.
_SCOPE_BOUNDARY_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)

# Compound-statement fields that do NOT introduce a new scope (if/try/for/
# while/with at module level), so definitions inside them are still
# reachable as module-level functions and should be walked into.
_TRANSPARENT_BODY_FIELDS = ("body", "orelse", "finalbody")


def _is_main_guard_if(node):
    """True for `if __name__ == "__main__":`. The generated app imports the
    notebook as a module, so that block's body never runs there."""
    test = node.test if isinstance(node, ast.If) else None
    return (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name) and test.left.id == "__name__"
        and len(test.ops) == 1 and isinstance(test.ops[0], ast.Eq)
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value == "__main__"
    )


def _iter_module_level_statements(nodes):
    """Yield statements reachable at module scope, without descending into
    function/class bodies (which define their own, unrelated scope) or an
    `if __name__ == "__main__":` body (it never runs on import, so a function
    defined there does not exist in the imported notebook module)."""

    for node in nodes:
        yield node

        if isinstance(node, _SCOPE_BOUNDARY_NODES):
            continue

        for field in _TRANSPARENT_BODY_FIELDS:
            if field == "body" and _is_main_guard_if(node):
                continue
            children = getattr(node, field, None)

            if children:
                yield from _iter_module_level_statements(children)

        for handler in getattr(node, "handlers", []):
            yield from _iter_module_level_statements(handler.body)


class _TypeParamToAny(ast.NodeTransformer):
    """Rewrites a PEP 695 type parameter (`def f[T](x: T)`) to `Any`: `T`
    exists only inside the function's own scope, so the bare name left in an
    annotation made the generated models fail with AttributeError at import."""

    def __init__(self, names):
        self.names = names

    def visit_Name(self, node):
        if node.id in self.names:
            return ast.copy_location(ast.Name(id="Any", ctx=ast.Load()), node)
        return node


def _unparse_annotation(annotation, type_param_names):
    if type_param_names:
        annotation = _TypeParamToAny(type_param_names).visit(
            ast.parse(ast.unparse(annotation), mode="eval").body
        )
    return ast.unparse(annotation)


def _treat_ellipsis_default_as_required(arg_info):
    """`def f(x: int = ...)` -- a stub-style default -- parsed to the Ellipsis
    object, which no JSON body can carry: it became the field's example
    (`{"x": Ellipsis}`) and made /openapi.json, and with it /docs and every
    SDK export, fail with a 500. The parameter is a required field instead."""
    arg_info["has_default"] = False
    arg_info["default"] = None


def names_rebound_to_literals(codes):
    """Names whose last module-level binding across `codes` (in order) is a
    plain literal assignment (`name = 5`, `name: int = "x"`) or a `del name`
    -- a function
    of that name was defined earlier but is no longer callable, so exposing
    it only produced a route that answers 500 "'int' object is not
    callable". A later `def` of the same name makes it a function again, and
    a non-literal value (`f = wrap(f)`) may well still be callable, so
    neither counts.
    """
    state = {}

    for code in codes:
        try:
            tree = ast.parse(code)
        except SyntaxError:
            continue

        for node in _iter_module_level_statements(tree.body):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                state[node.name] = False
                continue

            if isinstance(node, ast.Delete):
                # `del name` removes the function entirely: its route would
                # answer 500 "has no attribute" on every call.
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        state[target.id] = True
                continue

            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets, value = [node.target], node.value
            else:
                continue

            try:
                ast.literal_eval(value)
                is_literal = True
            except Exception:
                is_literal = False

            for target in targets:
                if isinstance(target, ast.Name):
                    state[target.id] = is_literal

    return {name for name, rebound in state.items() if rebound}


# Annotation names whose values a JSON request body can never carry (binary
# file objects are NOT here: the generated app accepts data URIs for them): a
# function that *requires* one has no way to be called through the API.
_UNREPRESENTABLE_TYPES = {
    "Callable": "a callable",
    "ModuleType": "a module",
}


def _unrepresentable_kind(annotation):
    """Description of the first JSON-unrepresentable type named anywhere in
    the annotation AST (including quoted forward references), else None."""
    if annotation is None:
        return None
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        try:
            annotation = ast.parse(annotation.value, mode="eval").body
        except SyntaxError:
            return None
    for node in ast.walk(annotation):
        name = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else None
        if name in _UNREPRESENTABLE_TYPES:
            return _UNREPRESENTABLE_TYPES[name]
    return None


def unsupported_required_parameters(node):
    """[(parameter, description)] for each *required* parameter of the
    function `node` whose annotation a JSON client cannot supply (a
    Callable or a module). Optional ones are left alone: the
    caller can omit them and the function's own default applies."""
    positional = node.args.posonlyargs + node.args.args
    first_default = len(positional) - len(node.args.defaults)
    required = [arg for i, arg in enumerate(positional) if i < first_default]
    required += [arg for arg, default in zip(node.args.kwonlyargs, node.args.kw_defaults) if default is None]
    found = []
    for arg in required:
        kind = _unrepresentable_kind(arg.annotation)
        if kind:
            found.append((arg.arg, kind))
    return found



def _unwrap_field_default(node, arg_info):
    """The default inside `n: int = Field(2, ge=1)`, whose limits move to the annotation (`Annotated[int, Field(ge=1)]`).

    Read as a plain default, the whole `Field(...)` call became the value: the limits were neither published nor
    enforced, and a caller who left the field out handed the function a FieldInfo object."""
    if not isinstance(node, ast.Call) or ast.unparse(node.func).split(".")[-1] != "Field":
        return node
    keywords = {keyword.arg: keyword.value for keyword in node.keywords if keyword.arg}
    limits = [k for k in node.keywords if k.arg and k.arg != "default" and not k.arg.startswith("default_") and "alias" not in k.arg]
    if limits:
        metadata = ast.unparse(ast.Call(func=node.func, args=[], keywords=limits))
        arg_info["type"] = f"Annotated[{arg_info['type'] or 'Any'}, {metadata}]"
    if "default_factory" in keywords:
        return ast.Call(func=keywords["default_factory"], args=[], keywords=[])
    return node.args[0] if node.args else keywords.get("default", ast.Constant(Ellipsis))


# Methods and attributes only a pandas DataFrame has (a list, dict, str or ndarray has none of them): a parameter the
# function body uses through one of these is a DataFrame even when nobody annotated it.
_DATAFRAME_ONLY_MEMBERS = frozenset({
    "groupby", "iloc", "loc", "fillna", "dropna", "iterrows", "itertuples", "reset_index", "set_index", "sort_values",
    "value_counts", "pivot_table", "merge", "assign", "isna", "isnull", "notna", "notnull", "columns",
})


def _used_as_dataframe(function_node, name):
    """Whether the body of `function_node` calls a DataFrame-only method on parameter `name` (`df.groupby(...)`,
    `df.fillna(...)`, `df.iloc[0]`)."""
    for node in ast.walk(function_node):
        if (
            isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == name
            and node.attr in _DATAFRAME_ONLY_MEMBERS
        ):
            return True
    return False


def extract_functions_from_code(code):
    try:
        tree = ast.parse(code)
    except SyntaxError:
        # A cell can still contain unparseable content after magic-command
        # stripping (e.g. the body of a `%%bash` cell magic). Skip it rather
        # than failing the whole notebook compilation over one cell.
        return []

    functions = []

    for node in _iter_module_level_statements(tree.body):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # `__init__`, `__repr__`, `__getattr__` ... are Python protocol
            # hooks, never an API: they used to be published as
            # `POST /__init__` and the like.
            if node.name.startswith("__") and node.name.endswith("__"):
                continue
            if unsupported_required_parameters(node):
                continue  # reported by extract_skipped_functions_from_code
            args = []
            type_param_names = {
                param.name for param in getattr(node, "type_params", ())
            }

            # Positional-only params (those before a bare `/`, e.g.
            # `def f(a, b, /, c)`) are extracted alongside regular
            # positional params: both are passed positionally in the
            # generated notebook_module.func(...) call, in the same
            # left-to-right order they appear in `positional_params`, so
            # merging them here preserves correct call ordering. Defaults
            # apply to the trailing N of this *combined* list, exactly as
            # for node.args.args alone.
            positional_params = node.args.posonlyargs + node.args.args

            defaults = node.args.defaults

            default_offset = (
                len(positional_params)
                - len(defaults)
            )

            for idx, arg in enumerate(positional_params):
                arg_info: dict[str, Any] = {
                    "name": arg.arg,
                    "type": None,
                    "default": None,
                    "default_is_literal": True,
                    "has_default": False,
                    "kind": "positional"
                }

                if arg.annotation:
                    arg_info["type"] = _unparse_annotation(arg.annotation, type_param_names)
                elif idx - default_offset < 0 and _used_as_dataframe(node, arg.arg):
                    # Untyped, required and used like a DataFrame: the request carries records, the function gets a
                    # frame (it used to receive the raw JSON list and fail with a 500 on `.copy()` or `.groupby()`).
                    arg_info["type"] = "pd.DataFrame"

                default_index = idx - default_offset

                if default_index >= 0:
                    arg_info["has_default"] = True
                    default_value = _unwrap_field_default(defaults[default_index], arg_info)

                    try:
                        arg_info["default"] = ast.literal_eval(
                            default_value
                        )
                        if arg_info["default"] is Ellipsis:
                            _treat_ellipsis_default_as_required(arg_info)
                    except Exception:
                        # Not a literal (e.g. a notebook-defined Enum
                        # member like `Priority.HIGH`, or any other
                        # expression) -- "default" holds its raw source
                        # instead, and default_is_literal=False tells the
                        # generator (see api_generator.py) to embed it as
                        # a qualified code expression rather than
                        # repr()-ing it into a Pydantic Field default,
                        # which would silently turn it into the *string*
                        # "Priority.HIGH" instead of the actual enum
                        # member.
                        arg_info["default_is_literal"] = False
                        arg_info["default"] = ast.unparse(
                            default_value
                        )

                args.append(arg_info)

            # `*args`: every extra positional value a caller wants to pass,
            # as one List request field (typed from the `*args: T`
            # annotation, else List[Any]) that the generated endpoint
            # spreads back into the notebook call as `*req.<name>` (see
            # _call_arg_expr, api_generator.py) -- the positional
            # counterpart of the **kwargs Dict field below. Defaults to []
            # so a caller with nothing extra to pass can omit it.
            if node.args.vararg:
                vararg = node.args.vararg
                item_type = (
                    _unparse_annotation(vararg.annotation, type_param_names) if vararg.annotation else "Any"
                )
                args.append({
                    "name": vararg.arg,
                    "type": f"List[{item_type}]",
                    "default": [],
                    "default_is_literal": True,
                    "has_default": True,
                    "kind": "var_positional"
                })

            # Keyword-only args (those after a bare `*` or `*args`), e.g.
            # `def train(data, *, epochs=10, lr=0.01)`. These live in a
            # separate ast.arguments field and are paired positionally with
            # kw_defaults, where a `None` entry means "no default" (the arg
            # is required) rather than "default value None".
            for idx, arg in enumerate(node.args.kwonlyargs):
                arg_info = {
                    "name": arg.arg,
                    "type": None,
                    "default": None,
                    "default_is_literal": True,
                    "has_default": False,
                    "kind": "keyword_only"
                }

                if arg.annotation:
                    arg_info["type"] = _unparse_annotation(arg.annotation, type_param_names)

                default_node = node.args.kw_defaults[idx]

                if default_node is not None:
                    arg_info["has_default"] = True
                    default_node = _unwrap_field_default(default_node, arg_info)

                    try:
                        arg_info["default"] = ast.literal_eval(
                            default_node
                        )
                        if arg_info["default"] is Ellipsis:
                            _treat_ellipsis_default_as_required(arg_info)
                    except Exception:
                        # See the identical positional-arg branch above.
                        arg_info["default_is_literal"] = False
                        arg_info["default"] = ast.unparse(
                            default_node
                        )

                args.append(arg_info)

            # `**kwargs` itself: every keyword a caller passes that isn't
            # one of the named fields above lands here, as a single
            # Dict[str, Any] request field the generated endpoint spreads
            # back into the notebook call as `**req.<name>` (see
            # _call_arg_expr, api_generator.py) -- not nested under a
            # literal "kwargs" key, which the notebook function itself
            # would never see (its own **kwargs only catches keywords it
            # didn't already declare by name). Defaults to {} so a caller
            # who has nothing extra to pass can omit the field entirely.
            if node.args.kwarg:
                # `**kwargs: str` constrains every value to str, exactly as
                # `*args: int` constrains each item (above); it used to be
                # a fixed Dict[str, Any], so the annotation was neither
                # enforced nor shown in the OpenAPI schema.
                kwarg_type = (
                    _unparse_annotation(node.args.kwarg.annotation, type_param_names)
                    if node.args.kwarg.annotation else "Any"
                )
                args.append({
                    "name": node.args.kwarg.arg,
                    "type": f"Dict[str, {kwarg_type}]",
                    "default": {},
                    "default_is_literal": True,
                    "has_default": True,
                    "kind": "var_keyword"
                })

            return_type = None
            returns_value = False
            if node.returns:
                return_type = _unparse_annotation(node.returns, type_param_names)
            else:
                return_type, returns_value = infer_return_type(node)

            # ast.get_docstring(clean=True) strips the docstring's own
            # leading/trailing whitespace and dedents it (equivalent to
            # inspect.cleandoc), the same normalization a caller would
            # expect from reading it any other way. None when the function
            # has no docstring at all, distinct from an empty string, so
            # the generator (see api_generator.py) can tell "nothing to
            # show" apart from "author wrote an empty docstring" and fall
            # back to its own auto-generated description in both cases via
            # a single falsy check.
            docstring = ast.get_docstring(node, clean=True)

            # Attaches each parameter's own Google-style "Args:"
            # description (see _parse_docstring_arg_descriptions above),
            # if the docstring documents it -- generate_fastapi_code
            # (api_generator.py) prefers this over its own generic
            # "Parameter 'x' of type T" fallback whenever present. None
            # (not simply omitted) for a parameter the docstring doesn't
            # mention, the same "distinct from an empty string/absent"
            # convention `docstring` above already follows, so the
            # generator can tell "author didn't document this one"
            # apart from "documented, but with genuinely empty text"
            # (which _parse_docstring_arg_descriptions already never
            # produces -- an empty description is dropped, not kept as
            # "") via a single falsy check either way.
            arg_descriptions = _parse_docstring_arg_descriptions(docstring)

            for arg_info in args:
                arg_info["description"] = arg_descriptions.get(
                    arg_info["name"]
                )

            # Attaches the function's own Google-style "Returns:"
            # description (see _parse_docstring_return_description
            # above), if the docstring documents one -- generate_fastapi_
            # code (api_generator.py) prefers this over its own generic
            # "Returns {return_type}" fallback whenever present. None
            # (not simply omitted) for a docstring with no such section,
            # the same "distinct from absent/empty" convention every
            # other docstring-derived field here already follows.
            return_description = _parse_docstring_return_description(docstring)

            # Attaches the function's own Google-style "Raises:" section
            # (see _parse_docstring_raises_descriptions above), if the
            # docstring documents one -- generate_fastapi_code
            # (api_generator.py) folds this into the endpoint's own
            # generic 500 response description whenever present, the
            # identical "prefer the author's own words" precedent
            # return_description already establishes above. {} (not
            # None) for a docstring with no such section, since this is
            # consumed as a mapping to iterate, not a single optional
            # string -- an empty dict is already falsy for a caller
            # checking "did the author document anything here".
            raises_descriptions = _parse_docstring_raises_descriptions(docstring)

            # `cb: Optional[Callable] = None`: a JSON client cannot supply a
            # callable, so the field accepts only null (the function's own
            # default) instead of passing arbitrary JSON in as the callback.
            annotations = {
                a.arg: a.annotation
                for a in node.args.posonlyargs + node.args.args + node.args.kwonlyargs
            }
            for arg_info in args:
                if (
                    arg_info["has_default"] and arg_info["default"] is None
                    and arg_info.get("default_is_literal", True)
                    and arg_info.get("kind") in ("positional", "keyword_only")
                    and _unrepresentable_kind(annotations.get(arg_info["name"]))
                ):
                    arg_info["type"] = "None"

            function_info = {
                "name": node.name,
                "args": args,
                "return_type": return_type,
                "returns_value": returns_value or bool(node.returns),
                "return_annotated": bool(node.returns),
                "is_async": isinstance(node, ast.AsyncFunctionDef),
                "docstring": docstring,
                "return_description": return_description,
                "raises_descriptions": raises_descriptions,
                "example_payload": generate_example_payload(args),
                "example_response": generate_example_response(
                    return_type
                )
            }

            functions.append(function_info)

    return functions


def _own_nodes(function_node):
    """Every AST node of `function_node`'s own body, not descending into nested defs, lambdas or classes."""
    stack = list(function_node.body)

    while stack:
        node = stack.pop()
        yield node

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue

        stack.extend(ast.iter_child_nodes(node))


def _literal_return_type(expression):
    """The type a returned literal expression establishes, or None when the syntax does not settle it."""
    if isinstance(expression, ast.Constant):
        value = expression.value

        if isinstance(value, bool):
            return "bool"

        for kind, name in ((int, "int"), (float, "float"), (str, "str")):
            if isinstance(value, kind):
                return name

        return None

    if isinstance(expression, ast.JoinedStr):
        return "str"

    if isinstance(expression, (ast.Dict, ast.DictComp)):
        return "Dict[str, Any]" if isinstance(expression, ast.DictComp) or all(
            isinstance(k, ast.Constant) and isinstance(k.value, str) for k in expression.keys
        ) else None

    if isinstance(expression, (ast.List, ast.ListComp)):
        return "List[Any]"

    return None


def _yielded_element_type(expression):
    """The element type one yielded expression establishes ("Any" when the syntax does not settle it)."""
    if isinstance(expression, (ast.Tuple, ast.Set, ast.SetComp, ast.GeneratorExp)):
        return "List[Any]"
    return _literal_return_type(expression) or "Any"


def _generator_result_type(yields):
    """`List[<element>]` for the values a sync generator yields: one compatible literal type (int and
    float widen to float) gives that element type, anything else `List[Any]`."""
    kinds = set()
    for node in yields:
        if isinstance(node, ast.Yield):
            kinds.add(_yielded_element_type(node.value) if node.value is not None else "Any")
            continue
        source = node.value
        if isinstance(source, ast.Call) and isinstance(source.func, ast.Name) and source.func.id == "range":
            kinds.add("int")
        elif isinstance(source, (ast.List, ast.Tuple, ast.Set)) and source.elts:
            kinds.update(_yielded_element_type(e) for e in source.elts)
        else:
            kinds.add("Any")
    if kinds == {"int", "float"}:
        kinds = {"float"}
    return f"List[{kinds.pop()}]" if len(kinds) == 1 else "List[Any]"


def infer_return_type(function_node):
    """(return_type, returns_value) for a function without a return annotation.

    `returns_value` says whether the function can return something other than None (any `return <expr>`
    that is not a bare None, or a yield). `return_type` is set only when every value-returning branch is a
    literal of one compatible type (int and float widen to float; a None branch makes it Optional);
    anything else stays None, which the generator publishes as Any rather than as a None result."""
    values, has_none, has_yield, yields = [], False, False, []

    for node in _own_nodes(function_node):
        if isinstance(node, (ast.Yield, ast.YieldFrom)):
            has_yield = True
            yields.append(node)
        elif isinstance(node, ast.Return) and node.value is not None:
            if isinstance(node.value, ast.Constant) and node.value.value is None:
                has_none = True
            else:
                values.append(node.value)

    returns_value = has_yield or bool(values)

    if has_yield:
        # The generated app collects a generator's items (sync or async) into one JSON array.
        return _generator_result_type(yields), True

    if has_yield or not values:
        return None, returns_value

    kinds = {_literal_return_type(v) for v in values}

    if None in kinds:
        return None, True

    if kinds == {"int", "float"}:
        kinds = {"float"}

    if len(kinds) != 1:
        return None, True

    kind = kinds.pop()
    return (f"Optional[{kind}]" if has_none else kind), True


def extract_skipped_functions_from_code(code, known_functions=None, callable_classes=None):
    """Function definitions in `code` that extract_functions_from_code
    silently drops, paired with why: either a `*args` catch-all (module-
    level, but not representable as a fixed set of Pydantic request
    fields -- see extract_functions_from_code above; `**kwargs` alone no
    longer disqualifies a function, so it's not reported here), or a def
    nested inside a class or another function (not reachable as a
    standalone, callable module-level function at all).

    Before this, a notebook author whose function didn't turn into an
    endpoint had no way to find out why short of reading this parser's own
    source: `inspect`/POST /api/inspect reported every module-level
    function that *did* survive extraction, but never mentioned the ones
    that didn't -- a `*args`-taking function or a class method just
    silently had no corresponding route, with nothing in the compiled
    output or its preview to explain the gap.
    """
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []

    module_level_ids = {
        id(node)
        for node in _iter_module_level_statements(tree.body)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }

    main_guard_ids = {
        id(inner)
        for guard in ast.walk(tree) if isinstance(guard, ast.If) and _is_main_guard_if(guard)
        for stmt in guard.body
        for inner in _iter_module_level_statements([stmt])
        if isinstance(inner, (ast.FunctionDef, ast.AsyncFunctionDef))
    }

    skipped = []

    for node in ast.walk(tree):

        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue

        if id(node) in module_level_ids:
            unsupported = unsupported_required_parameters(node)
            if unsupported and not (node.name.startswith("__") and node.name.endswith("__")):
                skipped.append({
                    "name": node.name,
                    "reason": (
                        "requires " + ", ".join(
                            f"'{param}' ({kind})" for param, kind in unsupported
                        ) + ", which a JSON request cannot provide, so no "
                        "endpoint is generated"
                    ),
                })
            continue

        if id(node) not in main_guard_ids and (
                (node.name.startswith("__") and node.name.endswith("__")) or _is_property_accessor(node)):
            continue  # a dunder method or a property is never an endpoint candidate: listing it is noise
        skipped.append({
            "name": node.name,
            "reason": (
                "defined under `if __name__ == \"__main__\":`, which never "
                "runs when the generated app imports the notebook"
                if id(node) in main_guard_ids else
                "defined inside a class or nested function, so it isn't "
                "callable as a standalone endpoint"
            ),
        })

    local_functions = {
        node.name for node in _iter_module_level_statements(tree.body)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    # Names defined in other cells count too: `alias = f` in a later cell than `def f` is still an alias.
    function_names = local_functions | set(known_functions or ())
    classes = set(callable_classes or ()) | notebook_callable_classes(code)
    reported = {entry["name"] for entry in skipped}

    for node in _iter_module_level_statements(tree.body):
        targets: list[ast.expr]
        if isinstance(node, ast.AnnAssign) and node.value is not None:
            value, targets = node.value, [node.target]
        elif isinstance(node, ast.Assign):
            value, targets = node.value, node.targets
        else:
            continue
        if not isinstance(value, (ast.Lambda, ast.Call, ast.Name)):
            continue
        reason = _assignment_bound_callable_reason(value, function_names, classes)
        if reason is None:
            continue
        for target in targets:
            if (isinstance(target, ast.Name) and not target.id.startswith("_")
                    and target.id not in local_functions and target.id not in reported):
                reported.add(target.id)
                skipped.append({"name": target.id, "reason": reason})

    return skipped


def _is_property_accessor(node):
    for decorator in node.decorator_list:
        name = decorator.attr if isinstance(decorator, ast.Attribute) else getattr(decorator, "id", None)
        if name in ("property", "setter", "getter", "deleter", "cached_property"):
            return True
    return False


def notebook_callable_classes(code):
    """Names of classes in `code` that define `__call__` (their instances are callables)."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return set()
    return {
        node.name for node in _iter_module_level_statements(tree.body)
        if isinstance(node, ast.ClassDef) and any(
            isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == "__call__" for item in node.body)
    }


def notebook_function_names(code):
    """Names of module-level `def`s in `code` (empty for a cell that does not parse)."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return set()
    return {node.name for node in _iter_module_level_statements(tree.body)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


def _assignment_bound_callable_reason(value, function_names, callable_classes=()):
    """Why `name = <value>` binds a callable that gets no endpoint, or None when the value is not such a callable."""
    if isinstance(value, ast.Lambda):
        if _lambda_function("lambda_endpoint", value) is not None:
            return None  # exposed with its own parameters (see bound_callable_functions)
        return ("bound to a lambda (`name = lambda ...`) whose parameters a JSON request cannot provide, so no endpoint "
                "is generated; define it with `def` to expose it")
    if isinstance(value, ast.Name) and value.id in function_names:
        return (f"an alias of the function '{value.id}' (`name = {value.id}`); only the `def` statement becomes an "
                f"endpoint, so '{value.id}' is served and this name is not")
    if isinstance(value, ast.Call):
        func = value.func
        called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        if isinstance(func, ast.Name) and func.id in callable_classes:
            return (f"an instance of the class '{func.id}', which defines __call__; an instance has no signature of its "
                    "own to build a request model from, so no endpoint is generated; wrap the call in a `def` to expose it")
        if called == "partial":
            if _static_partial(value, function_names) is not None:
                return None  # exposed with the parameters it leaves open (see bound_callable_functions)
            return ("bound to a functools.partial of something other than a notebook `def` with literal arguments, "
                    "which has no signature of its own to build a request model from, so no endpoint is generated; "
                    "define it with `def` to expose it")
    return None


def _static_partial(value, function_names):
    """(function name, literal positional args, {keyword: literal}) for `functools.partial(f, <literals>)` (or
    `partial(...)`) where f is a notebook function, else None. Nothing is evaluated."""
    if not isinstance(value, ast.Call):
        return None
    func = value.func
    is_partial = (isinstance(func, ast.Attribute) and func.attr == "partial" and isinstance(func.value, ast.Name)
                  and func.value.id == "functools") or (isinstance(func, ast.Name) and func.id == "partial")
    if not is_partial or not value.args or not isinstance(value.args[0], ast.Name) or value.args[0].id not in function_names:
        return None
    try:
        positional = [ast.literal_eval(arg) for arg in value.args[1:]]
        if any(keyword.arg is None for keyword in value.keywords):
            return None
        keywords = {keyword.arg: ast.literal_eval(keyword.value) for keyword in value.keywords}
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return None
    if any(isinstance(arg, ast.Starred) for arg in value.args):
        return None
    return value.args[0].id, positional, keywords


def _partial_function(base, positional, keywords):
    """`base`'s function info with the parameters a partial binds removed, or None when the rest cannot be called
    the way the generated app calls it (positionally, in order)."""
    args = list(base["args"])
    for _ in positional:
        if not args or args[0].get("kind") not in ("positional", "positional_only", None):
            return None
        args.pop(0)
    names = [arg["name"] for arg in args]
    for name in keywords:
        if name not in names:
            return None
        index = names.index(name)
        # A parameter bound by keyword must come after every parameter still passed by position.
        if any(arg.get("kind") in ("positional", "positional_only", None, "var_positional") for arg in args[index + 1:]):
            return None
    return [arg for arg in args if arg["name"] not in keywords]


def bound_callable_functions(code_cells, functions):
    """Function infos for top-level names bound to `functools.partial(f, <literals>)` of a notebook function f, and
    to `inst.method` where inst is a top-level instance of a notebook class: each takes only the parameters left
    open (no `self`). Read from the source alone, in cell order; a later rebinding of the name or the instance wins."""
    import copy

    by_name = {info["name"]: info for info in functions}
    classes: dict = {}
    instances: dict = {}
    derived: dict = {}
    for cell in code_cells:
        source = cell if isinstance(cell, str) else str((cell or {}).get("source", ""))
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        for node in _iter_module_level_statements(tree.body):
            if isinstance(node, ast.ClassDef):
                classes[node.name] = {item.name: item for item in node.body
                                      if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))}
                continue
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                derived.pop(node.name, None)
                continue
            if isinstance(node, ast.AnnAssign) and node.value is not None and isinstance(node.target, ast.Name):
                targets, value = [node.target.id], node.value
            elif isinstance(node, ast.Assign) and all(isinstance(t, ast.Name) for t in node.targets):
                targets, value = [t.id for t in node.targets if isinstance(t, ast.Name)], node.value
            else:
                continue
            for target in targets:
                derived.pop(target, None)
                instances.pop(target, None)
            if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id in classes:
                instances.update({target: value.func.id for target in targets})
                continue
            info = None
            partial = _static_partial(value, set(by_name))
            if partial is not None:
                base = by_name[partial[0]]
                args = _partial_function(base, partial[1], partial[2])
                if args is not None:
                    info = copy.deepcopy(base)
                    info["args"] = copy.deepcopy(args)
                    info["bound_from"] = f"functools.partial({partial[0]}, ...)"
            elif isinstance(value, ast.Lambda):
                info = _lambda_function(targets[0], value, node.annotation if isinstance(node, ast.AnnAssign) else None)
                if info is not None:
                    info["bound_from"] = "lambda"
            elif (isinstance(value, ast.Attribute) and isinstance(value.value, ast.Name)
                  and value.value.id in instances):
                method = classes.get(instances[value.value.id], {}).get(value.attr)
                info = _bound_method_function(method)
                if info is not None:
                    info["bound_from"] = f"{value.value.id}.{value.attr}"
            if info is not None:
                for target in targets:
                    if not target.startswith("_"):
                        derived[target] = {**copy.deepcopy(info), "name": target,
                                           "example_payload": generate_example_payload(info["args"])}
    return [info for name, info in derived.items() if name not in by_name]


def _callable_annotation(annotation):
    """([parameter type sources], return type source) of a `Callable[[A, B], R]` annotation, else None."""
    if annotation is None:
        return None
    node = annotation
    if not (isinstance(node, ast.Subscript) and getattr(node.value, "id", getattr(node.value, "attr", None)) == "Callable"):
        return None
    parts = node.slice.elts if isinstance(node.slice, ast.Tuple) else None
    if not parts or len(parts) != 2 or not isinstance(parts[0], ast.List):
        return None
    return [ast.unparse(p) for p in parts[0].elts], ast.unparse(parts[1])


def _lambda_function(name, node, annotation=None):
    """The function info of `name = lambda ...` as the endpoint takes it: the lambda's own parameters (defaults kept,
    positional-only and keyword-only as written), typed from a `name: Callable[[A, B], R] = lambda ...` annotation when
    its arity matches, else Any. The body is never run or inspected beyond its returned value. None for a private name."""
    import copy

    if name.startswith("_"):
        return None
    args = copy.deepcopy(node.args)
    returns = None
    typed = _callable_annotation(annotation)
    positional = args.posonlyargs + args.args
    if typed is not None and len(typed[0]) == len(positional):
        for param, source in zip(positional, typed[0]):
            param.annotation = ast.parse(source, mode="eval").body
        returns = ast.parse(typed[1], mode="eval").body
    function = ast.FunctionDef(name=name, args=args, body=[ast.Return(value=copy.deepcopy(node.body))],
                               decorator_list=[], returns=returns, type_params=[])
    ast.fix_missing_locations(function)
    try:
        found = extract_functions_from_code(ast.unparse(ast.Module(body=[function], type_ignores=[])))
    except (SyntaxError, ValueError, TypeError):
        return None
    return found[0] if found else None


def _bound_method_function(method):
    """The function info of a plain instance method as its bound method is called (without `self`), or None."""
    if method is None or method.name.startswith("_"):
        return None
    for decorator in method.decorator_list:
        name = decorator.attr if isinstance(decorator, ast.Attribute) else getattr(decorator, "id", None)
        if name in ("staticmethod", "classmethod", "property", "cached_property", "setter", "getter", "deleter"):
            return None
    import copy

    plain = copy.deepcopy(method)
    plain.decorator_list = []
    if plain.args.posonlyargs:
        plain.args.posonlyargs = plain.args.posonlyargs[1:]
    elif plain.args.args:
        plain.args.args = plain.args.args[1:]
    else:
        return None
    found = extract_functions_from_code(ast.unparse(ast.Module(body=[plain], type_ignores=[])))
    return found[0] if found else None


def _string_literal_end(text, start):
    """`text[start]` is a "'"/'"' that opens a quoted string -- returns
    the index just past that string's own matching closing quote,
    honoring a backslash-escaped quote character inside it (e.g. the
    escaped "'" in "'it\\'s'" doesn't end the string early). Returns
    `len(text)` for an unterminated string, rather than raising, the
    same "shouldn't happen for a real ast.unparse'd annotation, fall
    back gracefully" stance _matching_bracket_content already takes for
    unbalanced brackets.

    Shared by _matching_bracket_content/_first_top_level_segment below so
    both skip straight over a quoted string's own content instead of
    scanning "["/"]"/`separator` characters inside it -- a Literal string
    value is free to contain any of those as perfectly ordinary text
    (e.g. `Literal["(0,1]", "[0,1)"]", an interval-notation type real
    stats/math APIs use, or `Literal["a,b"]`), and neither of them is
    really there as bracket/separator syntax at all.
    """
    quote = text[start]
    i = start + 1

    while i < len(text):

        if text[i] == "\\":
            i += 2
            continue

        if text[i] == quote:
            return i + 1

        i += 1

    return len(text)


def _matching_bracket_content(text):
    """`text` is everything after a generic wrapper's opening "[" (e.g.
    the "List[int]]" left over from stripping "Optional[" off the front
    of "Optional[List[int]]"). Returns the content up to (not including)
    the "]" that actually matches that opening bracket, tracking bracket
    depth so a nested generic inside it (the "List[int]" here) isn't
    corrupted by also consuming *its own* closing bracket.

    Without this, a blind ".replace(']', '')" -- what this used to do --
    strips every closing bracket in the whole string, not just the one
    belonging to the wrapper being peeled: "Optional[List[int]]" fell
    apart into the mismatched "List[int" instead of "List[int]", which
    then matched none of the List[/Dict[/Tuple[/Set[ checks below (nor
    anything in the type_defaults maps in generate_example_payload/
    generate_example_response), silently producing a `None` example for
    a field that's actually a list.

    Also skips over any quoted string's own content via
    _string_literal_end -- confirmed exploitable before this: a Literal
    string value containing an *unbalanced* "["/"]" of its own (e.g.
    "(0,1]", a real interval-notation value) made the depth counter hit
    0 mid-string, truncating the result before the real closing "]" --
    `normalize_type_annotation("Optional[Literal['a]b', 'c']]")` returned
    "Literal['a]b', 'c'" (missing its own closing "]") instead of the
    real "Literal['a]b', 'c']".
    """
    depth = 1
    i = 0

    while i < len(text):

        ch = text[i]

        if ch in ("'", '"'):
            i = _string_literal_end(text, i)
            continue

        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1

            if depth == 0:
                return text[:i]

        i += 1

    # Unbalanced input shouldn't happen for a real ast.unparse'd
    # annotation -- fall back to the whole remainder rather than raising.
    return text


def _first_top_level_segment(text, separator):
    """The portion of `text` up to (not including) the first occurrence
    of `separator` that isn't nested inside a "[...]" pair or a quoted
    string (via _string_literal_end, for the identical reason
    _matching_bracket_content above skips one), e.g. for "List[int], str"
    with separator "," this returns "List[int]" rather than splitting
    inside List's own brackets, and for `Literal["a,b"], None` with
    separator "," this returns `Literal["a,b"]` rather than splitting
    inside the string value's own embedded comma. Returns all of `text`
    unchanged if `separator` never occurs at bracket depth 0 outside a
    string.
    """
    depth = 0
    i = 0

    while i < len(text):

        ch = text[i]

        if ch in ("'", '"'):
            i = _string_literal_end(text, i)
            continue

        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
        elif ch == separator and depth == 0:
            return text[:i]

        i += 1

    return text


def normalize_type_annotation(arg_type):
    if not arg_type:
        return arg_type

    arg_type = arg_type.strip()

    if arg_type.startswith("Annotated["):
        inner = _matching_bracket_content(arg_type[len("Annotated["):])
        first_arg = _first_top_level_segment(inner, ",").strip()
        return normalize_type_annotation(first_arg)

    if arg_type.startswith("Optional["):
        inner = _matching_bracket_content(arg_type[len("Optional["):])
        return normalize_type_annotation(inner.strip())

    if arg_type.startswith("Union["):
        inner = _matching_bracket_content(arg_type[len("Union["):])
        first_arg = _first_top_level_segment(inner, ",").strip()
        return normalize_type_annotation(first_arg)

    if "|" in arg_type:
        # A top-level PEP 604 union (e.g. "int | str" or "List[int] |
        # None") must be split before recursing -- but a "|" nested
        # inside a generic's own arguments (e.g. "Dict[str, int | float]")
        # is not a top-level union at all and must be left alone here, or
        # this would incorrectly try to normalize the truncated
        # "Dict[str, int " instead of falling through to the Dict[ check
        # below.
        first_arg = _first_top_level_segment(arg_type, "|").strip()

        if first_arg != arg_type:
            return normalize_type_annotation(first_arg)

    if (
        arg_type.startswith("List[")
        or arg_type.startswith("list[")
    ):
        return "list"

    if (
        arg_type.startswith("Dict[")
        or arg_type.startswith("dict[")
    ):
        return "dict"

    if (
        arg_type.startswith("Tuple[")
        or arg_type.startswith("tuple[")
    ):
        return "tuple"

    if (
        arg_type.startswith("Set[")
        or arg_type.startswith("set[")
    ):
        return "set"

    return arg_type


def _first_literal_value(arg_type):
    """The first value inside a `Literal[...]` annotation's own brackets
    (e.g. "a,b" for `Literal['a,b', 'c,d']`), parsed as a real Python
    value via ast.literal_eval rather than blind string ops.

    generate_example_payload/generate_example_response used to
    independently hand-roll this via
    ".replace('Literal[', '').rstrip(']').split(',')" -- confirmed
    exploitable, not theoretical: for `def f(level: Literal['a,b',
    'c,d'])`, that produced the example payload {"level": "'a"} --
    neither of the two values the notebook author actually declared, a
    comma-split fragment with a stray leftover quote character, since
    the blind split lands inside the first value's own quoted string.
    _matching_bracket_content alone (already used by
    normalize_type_annotation to avoid the identical "blind string op
    corrupts nested syntax" failure mode for List[.../Union[.../etc.)
    isn't sufficient here either -- it (and _first_top_level_segment)
    only track "[""/"]" depth, not quoting, so a "," embedded inside a
    literal string value still looks like a top-level separator to
    either of them.

    Wrapping the whole bracket content in "(...,)" and handing it to
    ast.literal_eval -- the same tool Python's own compiler uses to turn
    literal syntax into a real value, rather than re-implementing
    Python's string/number literal grammar by hand -- sidesteps that
    entirely: it parses the bracket content as a real tuple literal
    (quotes, embedded commas, escapes, numbers, bools, and all), and the
    trailing "," makes a lone single-value Literal (e.g. `Literal['x']`)
    parse as a valid one-element tuple too, rather than a parenthesized
    expression.

    Falls back to a best-effort split (only reached when
    ast.literal_eval itself raises) for the one case it can't handle: a
    Literal naming an Enum member (e.g. `Literal[Color.RED]`), valid per
    PEP 586 but not a literal expression at all -- preserves this
    function's own previous behavior for that case exactly, rather than
    turning a working (if imprecise) example into a hard failure.
    """
    return literal_values(arg_type)[0]


def literal_values(arg_type):
    """Every value inside a `Literal[...]` annotation's own brackets, as
    a tuple of real Python values -- the full declared value set, not
    just _first_literal_value's own first one. Used where a caller needs
    to reason about the *set* itself (e.g. classify_notebook_diff,
    backend/inspector.py, telling a Literal whose allowed values only
    grew or shrank apart from an unrelated type change entirely -- a
    plain string-inequality check flags widening a Literal's own value
    set as breaking just as readily as narrowing it, even though adding
    a new allowed *request* value never rejects a request an existing
    caller was already sending).

    Same ast.literal_eval-on-"(...,)"  approach _first_literal_value
    already uses for its own first value, applied to the whole bracket
    content at once -- see that function's own docstring for why a blind
    string split can't do this correctly. Falls back to a one-element
    tuple of _first_literal_value's own best-effort single value (rather
    than raising) for the same case it can't handle either: any one
    value in the Literal naming an Enum member (e.g. `Literal[Color.RED,
    "b"]`), valid per PEP 586 but not a literal expression -- the whole
    tuple fails to parse in that case, not just that one member, since
    ast.literal_eval either parses an expression completely or not at
    all.
    """
    inner = _matching_bracket_content(arg_type[len("Literal["):])

    try:
        return ast.literal_eval(f"({inner},)")
    except (ValueError, SyntaxError):
        pass

    first_segment = inner.split(",")[0].strip()

    if (
        first_segment.startswith('"') and first_segment.endswith('"')
    ) or (
        first_segment.startswith("'") and first_segment.endswith("'")
    ):
        first_segment = first_segment[1:-1]

    return (first_segment,)


# Shared by generate_example_payload/generate_example_response below --
# previously two independently hand-maintained copies of the identical
# dict, the exact "two things that must never drift apart but have no
# mechanism stopping them" shape this project's own commit history keeps
# finding and fixing elsewhere (e.g. GENERATED_APP_ENV_VARS,
# api_generator.py). One of the two copies getting a type the other
# didn't would have silently reintroduced the gap this dict's own
# "date"/"datetime"/"time"/"UUID"/"Decimal" entries below exist to close,
# just for whichever one of generate_example_payload/
# generate_example_response happened to be the one left behind.
#
# "date"/"datetime"/"time"/"UUID"/"Decimal" (added here) previously fell
# through every branch above to the plain `type_defaults.get(arg_type,
# None)` fallback -- None -- even though every one of these is an
# entirely ordinary parameter/return type for a real API (a schedule
# date, an event timestamp, a record id, a price). Confirmed exploitable
# against a real compiled app, not just generated source text: POSTing
# the example_payload {"event_date": None} generate_curl_commands/
# generate_postman_collection (backend/inspector.py, whose own
# docstrings call the commands they generate "ready-to-paste (or
# execute)") and a default `app-call` (backend/cli.py, which POSTs
# example_payload whenever --data isn't given) would all actually send
# for a `def f(event_date: date)` parameter got a real 422 back --
# {"type": "date_type", "msg": "Input should be a valid date", "input":
# null} -- from the compiled app's own real Pydantic validation. Every
# value below is a real, Pydantic-v2-valid literal for its own type,
# confirmed to round-trip through a real compiled endpoint successfully
# rather than merely "look plausible."
#
# "bytes" (added here) fell through the same fallback to None for the
# identical reason -- an entirely ordinary parameter/return type this
# compiler already treats as first-class everywhere else (see
# _python_type_to_safe_python_annotation/_python_type_to_typescript,
# backend/exporters/sdk_generator.py, both of which already map it
# alongside int/float/str/bool). Confirmed exploitable the same way:
# `def f(data: bytes)`'s own generated Pydantic field rejects a JSON
# `null` with a real 422 ({"type": "bytes_type", "msg": "Input should be
# a valid bytes"}), the exact value None produced here. Pydantic v2
# accepts (and utf-8 encodes) a plain JSON string for a `bytes` field --
# confirmed against a real compiled endpoint -- so "" (the same "empty
# but valid" convention "str"/"list"/"dict"/"tuple"/"set" above already
# use) round-trips successfully as b"".
_EXAMPLE_TYPE_DEFAULTS = {
    "int": 0,
    "float": 0.0,
    "str": "",
    "bool": False,
    "bytes": "",
    "list": [],
    "dict": {},
    "tuple": [],
    "set": [],
    "date": "2024-01-01",
    "datetime": "2024-01-01T00:00:00",
    "time": "12:00:00",
    "UUID": "00000000-0000-0000-0000-000000000000",
    "Decimal": 0,
    "timedelta": "PT0S",
    "frozenset": [],
    "Path": ".",
    # Pydantic validates these from strings; the generic "string" fallback
    # was rejected by the endpoint's own validation.
    "complex": "0+0j",
    "Fraction": "0",
    "IPv4Address": "127.0.0.1",
    "IPv6Address": "::1",
    "IPv4Network": "127.0.0.0/8",
    "IPv6Network": "::1/128",
    "IPv4Interface": "127.0.0.1/8",
    "IPv6Interface": "::1/128",
}


def _json_safe_example(value):
    """`value` (a literal default read from the source) as something
    json.dumps accepts: a `{1, 2}` / `frozenset(...)` default is a Python set,
    which crashed export-curl / export-postman / app-call with a TypeError."""
    if isinstance(value, (set, frozenset)):
        try:
            value = sorted(value)
        except TypeError:
            value = list(value)
        return [_json_safe_example(item) for item in value]
    if isinstance(value, (list, tuple)):
        return [_json_safe_example(item) for item in value]
    if isinstance(value, dict):
        return {key: _json_safe_example(item) for key, item in value.items()}
    return value


def _example_placeholder(raw_type):
    """A schema-valid placeholder value for the annotation `raw_type`, or
    None when there isn't one. Beyond the plain table lookup this resolves
    a module-qualified name (`datetime.datetime`, `uuid.UUID`,
    `decimal.Decimal` -- they got null, which the endpoint rejects) and
    builds a fixed-length tuple (`tuple[int, str]` -> [0, ""]) from its
    element types, since the schema requires exactly that many items."""
    normalized = normalize_type_annotation(raw_type)
    if normalized in _EXAMPLE_TYPE_DEFAULTS:
        if normalized == "tuple":
            elements = _fixed_tuple_elements(raw_type)
            if elements:
                values = [_example_placeholder(element) for element in elements]
                if all(value is not None for value in values):
                    return values
        return _EXAMPLE_TYPE_DEFAULTS[normalized]
    if normalized and re.fullmatch(r"\w+(\.\w+)+", normalized):
        return _EXAMPLE_TYPE_DEFAULTS.get(normalized.rsplit(".", 1)[-1])
    return None


def _fixed_tuple_elements(raw_type):
    """Element annotations of `tuple[A, B]` / `Tuple[A, B]` (also inside
    `Optional[...]`), or [] for a variadic `tuple[int, ...]`, a bare tuple
    or anything else."""
    try:
        node = ast.parse(normalize_tuple_wrapper(raw_type), mode="eval").body
    except SyntaxError:
        return []
    if not (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name)
            and node.value.id in ("tuple", "Tuple")):
        return []
    inner = node.slice
    elements = list(inner.elts) if isinstance(inner, ast.Tuple) else [inner]
    if any(isinstance(e, ast.Constant) and e.value is Ellipsis for e in elements):
        return []
    return [ast.unparse(e) for e in elements]


def normalize_tuple_wrapper(raw_type):
    """`raw_type` with an outer Optional[...] / Annotated[...] / `| None`
    removed, so the tuple inside can be parsed."""
    text = (raw_type or "").strip()
    while True:
        if text.startswith("Optional["):
            text = _matching_bracket_content(text[len("Optional["):]).strip()
        elif text.startswith("Annotated["):
            text = _first_top_level_segment(
                _matching_bracket_content(text[len("Annotated["):]), ","
            ).strip()
        elif "|" in text and _first_top_level_segment(text, "|").strip() != text:
            text = _first_top_level_segment(text, "|").strip()
        else:
            return text


def generate_example_response(return_type):
    if not return_type:
        return {
            "result": None
        }

    return_type = normalize_type_annotation(
        return_type
    )

    if return_type and return_type.startswith("Literal["):
        return {
            "result": _first_literal_value(return_type)
        }

    if return_type in (
        "pd.DataFrame",
        "DataFrame",
        "pd.Series",
        "Series",
        "np.ndarray",
        "ndarray"
    ):
        return {
            "result": []
        }

    return {
        "result": _example_placeholder(return_type)
    }


def generate_example_payload(args):
    payload = {}

    for arg in args:
        arg_name = arg.get("name")
        arg_type = normalize_type_annotation(
            arg.get("type")
        )

        if arg_type and arg_type.startswith("Literal["):
            payload[arg_name] = _first_literal_value(arg_type)
            continue

        if arg_type in (
            "pd.DataFrame",
            "DataFrame"
        ):
            payload[arg_name] = []
            continue

        if arg_type in (
            "np.ndarray",
            "ndarray"
        ):
            payload[arg_name] = []
            continue

        if arg_type in (
            "pd.Series",
            "Series"
        ):
            payload[arg_name] = []
            continue

        # has_default (not "default" is not None) decides whether this
        # arg has a real, declared default at all -- an arg's own real
        # default can itself be None (any `Optional[X] = None`
        # parameter, the single most common real-world default value),
        # which the old `arg.get("default") is not None` check mistook
        # for "no default at all". Confirmed exploitable:
        # `def greet(name: Optional[str] = None)` produced an example
        # payload of {"name": ""}, not the author's own real
        # {"name": None} -- and this exact payload is what generate_
        # curl_commands/generate_postman_collection (backend/
        # inspector.py) and the CLI's own `app-call` (backend/cli.py)
        # actually send by default, so a notebook function branching on
        # `if name is None` vs. `if not name` silently exercised the
        # wrong code path.
        #
        # A `None` default for a container-shaped type (list/dict/tuple/
        # set -- the same four collection keys _EXAMPLE_TYPE_DEFAULTS
        # already maps to an empty instance of their own type) is the
        # one deliberate exception: `scores: Optional[List[float]] =
        # None` still shows the type's own empty-collection placeholder,
        # not the literal `None`, since a caller trying this example
        # out gets a far more representative demo of "this field is a
        # list" from `[]` than from `null` -- and, unlike a scalar
        # `Optional[str] = None`, sending the type placeholder instead
        # of the real default here doesn't risk exercising a materially
        # different code path: `if scores:`/`if scores is not None:`/
        # `len(scores)` all treat `None` and `[]` interchangeably for
        # the overwhelmingly common "was anything given" check a
        # collection parameter's own None-guard already is.
        default = arg.get("default")
        default_is_none_for_a_container_type = (
            default is None and arg_type in ("list", "dict", "tuple", "set")
        )

        if arg.get("has_default") and not arg.get("default_is_literal", True):
            # "default" holds the raw source of a non-literal expression
            # (`math.pi`, `Color.RED`), not a value: sending that text as
            # the example got a real 422 from the compiled endpoint, in
            # Swagger's pre-filled body and in the curl/Postman/app-call
            # payloads alike. Use the type's own valid placeholder, or
            # leave the key out so the server applies the real default.
            if arg_type in _EXAMPLE_TYPE_DEFAULTS:
                payload[arg_name] = _EXAMPLE_TYPE_DEFAULTS[arg_type]
        elif arg.get("has_default") and not default_is_none_for_a_container_type:
            payload[arg_name] = _json_safe_example(default)
        else:
            payload[arg_name] = _example_placeholder(arg.get("type"))

    return payload


# Import names whose PyPI distribution is named differently.
PYPI_PACKAGE_NAMES = {
    "sklearn": "scikit-learn",
    "cv2": "opencv-python",
    "PIL": "Pillow",
    "yaml": "PyYAML",
    "dotenv": "python-dotenv",
    "jwt": "PyJWT",
    "serial": "pyserial",
    "docx": "python-docx",
}


def extract_imports_from_code(code):
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return set()

    imports = set()

    # Map common Python import modules to their PyPI package names.
    # Beyond sklearn/cv2/PIL/yaml simply being non-obvious (their import
    # name doesn't match the installable package name at all), several of
    # these are actively dangerous to leave unmapped, the same way an
    # unmapped stdlib name like "asyncio" was before STANDARD_LIBS grew
    # to cover it: PyPI hosts a real, unrelated, unofficial package under
    # the bare import name itself, so `pip install <import name>`
    # silently installs the *wrong* package instead of failing loudly --
    # confirmed real, well-documented traps for "dotenv" (python-dotenv's
    # import name), "jwt" (PyJWT's), "serial" (pyserial's), and "docx"
    # (python-docx's), each with its own long history of developers
    # reporting `ModuleNotFoundError`/broken behavior after installing
    # the wrong same-named package by mistake.

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                base_module = alias.name.split(".")[0]
                if base_module in ("google", "azure"):
                    distribution = _namespace_distribution_for_module(alias.name)
                    if distribution:
                        imports.add(distribution)
                    continue
                imports.add(PYPI_PACKAGE_NAMES.get(base_module, base_module))

        elif isinstance(node, ast.ImportFrom):
            # `from .pkg import x` is relative -- a sibling file, never a PyPI
            # distribution; "pkg" in requirements.txt would install (or fail on)
            # an unrelated project.
            if node.module and not node.level:
                base_module = node.module.split(".")[0]
                if base_module in ("google", "azure") and not node.level:
                    # `from google import genai` / `from google.cloud import
                    # storage` name the product only in the imported alias.
                    modules = (
                        [f"{node.module}.{alias.name}" for alias in node.names if alias.name != "*"]
                        if node.module in ("google", "google.cloud") or node.module in _AZURE_NAMESPACE_ONLY
                        else [node.module]
                    )
                    for module in modules:
                        distribution = _namespace_distribution_for_module(module)
                        if distribution:
                            imports.add(distribution)
                    continue
                imports.add(PYPI_PACKAGE_NAMES.get(base_module, base_module))

        elif isinstance(node, ast.Call):
            # `importlib.import_module("seaborn")` / `__import__("plotly")`
            # with a literal absolute name import exactly like a statement
            # would, but never reached requirements.txt.
            func = node.func
            called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if called not in ("import_module", "__import__") or not node.args:
                continue
            target = node.args[0]
            if not (isinstance(target, ast.Constant) and isinstance(target.value, str)):
                continue
            if not target.value or target.value.startswith("."):
                continue
            base_module = target.value.split(".")[0]
            if base_module in ("google", "azure"):
                distribution = _namespace_distribution_for_module(target.value)
                if distribution:
                    imports.add(distribution)
                continue
            imports.add(PYPI_PACKAGE_NAMES.get(base_module, base_module))

    return imports


# google.<x> imports of google.protobuf / google.auth / ... are separate
# PyPI distributions sharing one namespace package; "google" itself is a
# different, unrelated project.
# azure.* packages are separate PyPI distributions sharing one namespace
# (`import azure.storage.blob` is azure-storage-blob); the bare name "azure"
# is an obsolete meta-package. Namespaces whose distributions take three
# dotted parts (azure.<ns>.<name>); everything else takes two (azure.identity).
_AZURE_THREE_PART_NAMESPACES = frozenset({
    "storage", "keyvault", "ai", "mgmt", "data", "search", "monitor",
    "communication", "cognitiveservices", "messaging",
})
_AZURE_NAMESPACE_ONLY = frozenset(
    {"azure"} | {f"azure.{ns}" for ns in _AZURE_THREE_PART_NAMESPACES}
)


def azure_distribution_for_module(module):
    """The PyPI distribution an `azure.*` module belongs to, or None for a
    bare `azure` / namespace-only name that names nothing installable."""
    parts = module.split(".")

    if len(parts) < 2 or parts[0] != "azure":
        return None

    if parts[1] in _AZURE_THREE_PART_NAMESPACES:
        return "-".join(parts[:3]) if len(parts) >= 3 else None

    return "-".join(parts[:2]).replace("_", "-")


def _namespace_distribution_for_module(module):
    if module.startswith("azure"):
        return azure_distribution_for_module(module)
    return google_distribution_for_module(module)


_GOOGLE_DISTRIBUTIONS = {
    "protobuf": "protobuf",
    "auth": "google-auth",
    "oauth2": "google-auth",
    "generativeai": "google-generativeai",
    "genai": "google-genai",
    "api_core": "google-api-core",
    "api": "googleapis-common-protos",
    "rpc": "googleapis-common-protos",
}


def google_distribution_for_module(module):
    """The PyPI distribution a `google.*` module belongs to, or None.

    `import google.generativeai` / `from google.cloud import storage` used to
    collapse to the bare name "google", which pip resolves to an unrelated
    package -- the real one (google-generativeai, google-cloud-storage) was
    never installed. `google.colab` exists only inside Colab and has no
    distribution to install, and a bare `import google` names nothing.
    """
    parts = module.split(".")
    if len(parts) < 2 or parts[0] != "google" or parts[1] == "colab":
        return None
    if parts[1] == "cloud":
        return f"google-cloud-{parts[2].replace('_', '-')}" if len(parts) > 2 else None
    return _GOOGLE_DISTRIBUTIONS.get(parts[1], f"google-{parts[1].replace('_', '-')}")


if __name__ == "__main__":
    sample_code = """
from typing import Optional, Union, Literal, Annotated

def get_name() -> Optional[str]:
    return "alice"

def get_model() -> Literal["xgboost", "rf"]:
    return "xgboost"

def get_user_id() -> int | str:
    return 1

def get_score() -> Union[int, float]:
    return 0
"""

    extracted = extract_functions_from_code(sample_code)
    for func in extracted:
        print("Function:", func)

    imports = extract_imports_from_code(sample_code)
    print("Imports:", imports)
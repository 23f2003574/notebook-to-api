"""Leads a line of the compiled runtime/notebook_module.py back to the notebook cell and line it came from.

The runtime module is the notebook's code cells joined in execution order, with helper code inserted and a few lines
rewritten or moved. Instead of storing a map with every build, the cells are read again and lined up with the module.
"""
from __future__ import annotations

import difflib
import os
import re

from backend.parser.ast_parser import is_parseable_python
from backend.parser.notebook_parser import (
    _in_execution_order,
    load_notebook,
    relocate_sandbox_paths,
    strip_magic_commands,
)

_RUNTIME_LINE = re.compile(r"notebook_module\.py(?::| line )(\d+)")
_MAX_ALIGNED_LINES = 20_000


def _notebook_lines(notebook_path: str) -> list[tuple[str, dict | None]]:
    """[(line as the compiler joins it, where it is in the notebook)]; the blank lines between cells belong nowhere."""
    code = [cell for cell in load_notebook(notebook_path).cells if cell.cell_type == "code"]
    number = {id(cell): index for index, cell in enumerate(code, 1)}
    lines: list[tuple[str, dict | None]] = []
    for cell in _in_execution_order(code):
        joined = relocate_sandbox_paths(strip_magic_commands(cell.source))
        if not is_parseable_python(joined):
            continue
        if lines:
            lines.append(("", None))
        original = cell.source.split("\n")
        for index, text in enumerate(joined.split("\n")):
            lines.append((text, {
                "cell": number[id(cell)], "line": index + 1, "source": (original[index] if index < len(original) else text).strip(),
                "execution_count": cell.get("execution_count"),
            }))
    return lines


def _align(module: list[str], notebook: list[tuple[str, dict | None]], line: int) -> dict | None:
    """The notebook position of 1-based `line` of the runtime module, or None for a line the compiler added."""
    text = [entry[0] for entry in notebook]
    end = 0  # most of a module is the cells unchanged, at its end: no need to align those
    while end < min(len(module), len(text)) and module[-1 - end] == text[-1 - end]:
        end += 1
    index = line - 1
    if len(module) - index <= end:
        return notebook[len(text) - (len(module) - index)][1]
    head, body = module[:len(module) - end], text[:len(text) - end]
    if len(head) + len(body) > _MAX_ALIGNED_LINES:
        return None
    for tag, m1, m2, n1, n2 in difflib.SequenceMatcher(None, head, body, autojunk=False).get_opcodes():
        if m1 <= index < m2:
            if tag == "equal" or (tag == "replace" and m2 - m1 == n2 - n1):
                return notebook[n1 + index - m1][1]
            if tag == "replace" and m2 - index <= n2 - n1:  # helper code, then rewritten lines
                return notebook[n2 - (m2 - index)][1]
            return None
    return None


def notebook_position(detail: str, notebook_path: str, output_dir: str) -> dict | None:
    """{"cell", "line", "source", "execution_count"} for the runtime line an import error names, or None.

    `cell` counts the notebook's code cells from 1 in file order; `line` counts from 1 inside the cell, magics
    included; `source` is that line as the notebook has it."""
    found = _RUNTIME_LINE.findall(str(detail))
    if not found:
        return None
    try:
        with open(os.path.join(str(output_dir), "runtime", "notebook_module.py"), encoding="utf-8") as handle:
            module = handle.read().split("\n")
        line = int(found[-1])
        return _align(module, _notebook_lines(str(notebook_path)), line) if 1 <= line <= len(module) else None
    except Exception:  # noqa: BLE001 - only a pointer for the reader; the failure itself is reported either way
        return None


LINE_MAP_FILE = "notebook_line_map.json"


def write_line_map(notebook_path: str, output_dir: str) -> bool:
    """Write runtime/notebook_line_map.json: for each line of runtime/notebook_module.py, [code cell, line in cell]
    (null for a line the compiler added). The running app reads it to name the notebook cell and line of a failure,
    without the notebook. False (and no map) when the module or notebook cannot be read or is too large to align."""
    import json

    runtime = os.path.join(str(output_dir), "runtime")
    target = os.path.join(runtime, LINE_MAP_FILE)
    try:
        with open(os.path.join(runtime, "notebook_module.py"), encoding="utf-8") as handle:
            module = handle.read().split("\n")
        notebook = _notebook_lines(str(notebook_path))
        text = [entry[0] for entry in notebook]
        mapping: list[list[int] | None] = [None] * len(module)
        end = 0
        while end < min(len(module), len(text)) and module[-1 - end] == text[-1 - end]:
            end += 1
        for offset in range(1, end + 1):
            mapping[len(module) - offset] = _pair(notebook[len(text) - offset][1])
        head, body = module[:len(module) - end], text[:len(text) - end]
        if len(head) + len(body) > _MAX_ALIGNED_LINES:
            raise ValueError("too large to align")
        for tag, m1, m2, n1, n2 in difflib.SequenceMatcher(None, head, body, autojunk=False).get_opcodes():
            for index in range(m1, m2):
                if tag == "equal" or (tag == "replace" and m2 - m1 == n2 - n1):
                    mapping[index] = _pair(notebook[n1 + index - m1][1])
                elif tag == "replace" and m2 - index <= n2 - n1:
                    mapping[index] = _pair(notebook[n2 - (m2 - index)][1])
    except Exception:  # noqa: BLE001 - a missing map only loses the cell/line pointer, never the compile
        try:
            os.remove(target)
        except OSError:
            pass
        return False
    with open(target, "w", encoding="utf-8") as handle:
        json.dump(mapping, handle, separators=(",", ":"))
    return True


def _pair(position: dict | None) -> list[int] | None:
    return [position["cell"], position["line"]] if position else None


def describe_position(position: dict | None) -> str:
    """" (code cell 3, line 2: `x = 1/0`)", or "" when the position is unknown."""
    if not position:
        return ""
    source = position["source"]
    return f" (code cell {position['cell']}, line {position['line']}" + (f": `{source[:120]}`" if source else "") + ")"

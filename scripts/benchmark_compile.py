"""Time `compile` on a generated notebook with N small functions.

    python scripts/benchmark_compile.py [functions] [repeats]

Prints the best wall-clock time of the repeats. Measured on one machine, so compare runs on the same one only.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main():
    count = int(sys.argv[1]) if len(sys.argv) > 1 else 600
    repeats = int(sys.argv[2]) if len(sys.argv) > 2 else 3
    cells = [{"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [],
              "source": f"def fn_{i}(a: int, b: int = {i}) -> int:\n    '''doc {i}'''\n    x = [j * {i} for j in range(3)]\n    return a + b + sum(x)\n"}
             for i in range(count)]
    best = None
    with tempfile.TemporaryDirectory() as scratch:
        notebook = Path(scratch) / "bench.ipynb"
        notebook.write_text(json.dumps({"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": cells}))
        for run in range(repeats):
            started = time.perf_counter()
            subprocess.run([sys.executable, "-m", "backend.cli", "compile", str(notebook), "--output", str(Path(scratch) / f"out{run}"),
                            "--no-resolve-versions", "--allow-import-errors"], cwd=ROOT, env=dict(os.environ, PYTHONPATH=str(ROOT)),
                           check=True, capture_output=True)
            elapsed = time.perf_counter() - started
            best = elapsed if best is None else min(best, elapsed)
    print(f"compile of {count} functions: best of {repeats} = {best:.2f}s")


if __name__ == "__main__":
    main()

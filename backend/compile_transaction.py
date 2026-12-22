"""Keep the last working application when a compile into the same directory fails.

A compile writes into its output directory step by step and is only known to be good once the import probe and the
requested checks have passed. `compile_transaction(directory)` takes a copy of the generator's files first; when the
block raises, exits non-zero or calls `fail()`, those files are put back byte for byte, and whatever the failed compile
added is removed. A directory with no earlier app is left without a half-written one; a complete first app that only
fails a check (the import probe, the smoke test, a --require-* gate) stays there to be looked at.

The copy lives beside the output directory, never inside it (that is a Docker build context). It is marked complete
only once fully written, so if the process dies mid-compile the next compile into the directory restores the working
app before it starts. Only names the generator owns are copied or removed: other files in the directory are never
touched. Blocks nest: an inner one for the same directory joins the outer one."""
from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import sys
from typing import Any, Iterator

from backend import compiler

# Everything any step of a compile or export writes at the top of the output directory.
OWNED_NAMES = (
    *compiler._COMPILE_OUTPUT_NAMES, compiler.COMPILE_METADATA_FILENAME, compiler.INCOMPLETE_COMPILE_MARKER, ".gitignore",
    "local_packages", "openapi.json", "openapi.yaml", "provenance.json", "sbom.cdx.json", "sdk",
)
_COMPLETE = "complete"
_active: dict[str, "Transaction"] = {}  # guarded by COMPILE_LOCK, which every transaction holds


class Transaction:
    def __init__(self) -> None:
        self.failed = False

    def fail(self) -> None:
        """Undo this compile when the block ends, although it ends normally."""
        self.failed = True


def _snapshot_path(directory: str) -> str:
    digest = hashlib.sha256(directory.encode("utf-8", "surrogateescape")).hexdigest()[:12]
    return os.path.join(os.path.dirname(directory), f".n2a-previous-{digest}")


def _remove(path: str) -> None:
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    elif os.path.lexists(path):
        os.unlink(path)


def _copy(source: str, target: str) -> None:
    if os.path.isdir(source) and not os.path.islink(source):
        shutil.copytree(source, target, symlinks=True)
    else:
        shutil.copy2(source, target, follow_symlinks=False)


def _take_snapshot(directory: str, snapshot: str) -> None:
    _remove(snapshot)
    files = os.path.join(snapshot, "files")
    os.makedirs(files, mode=0o700)
    for name in OWNED_NAMES:
        if os.path.lexists(os.path.join(directory, name)):
            _copy(os.path.join(directory, name), os.path.join(files, name))
    with open(os.path.join(snapshot, _COMPLETE), "w", encoding="utf-8") as handle:
        handle.flush()
        os.fsync(handle.fileno())


def _restore(directory: str, snapshot: str) -> None:
    compiler.drop_bytecode_caches(directory)
    files = os.path.join(snapshot, "files")
    os.makedirs(directory, exist_ok=True)
    for name in OWNED_NAMES:
        saved, current = os.path.join(files, name), os.path.join(directory, name)
        _remove(current)
        if os.path.lexists(saved):
            _copy(saved, current)
    _remove(snapshot)


def _discard_new(directory: str, before: set[str], existed: bool) -> None:
    compiler.drop_bytecode_caches(directory)
    for name in OWNED_NAMES:
        if name not in before:
            _remove(os.path.join(directory, name))
    if not existed:
        with contextlib.suppress(OSError):
            os.rmdir(directory)


@contextlib.contextmanager
def compile_transaction(output_dir: Any) -> Iterator[Transaction]:
    directory = os.path.realpath(str(output_dir))
    with compiler.COMPILE_LOCK, compiler._output_dir_process_lock(directory):
        outer = _active.get(directory)
        if outer is not None:
            yield outer
            return
        snapshot = _snapshot_path(directory)
        if os.path.exists(os.path.join(snapshot, _COMPLETE)):
            _restore(directory, snapshot)
            print(f"The last compile into {output_dir} was interrupted; its previous app was restored first.", file=sys.stderr)
        existed = os.path.isdir(directory)
        before = {name for name in OWNED_NAMES if os.path.lexists(os.path.join(directory, name))}
        has_app = compiler.COMPILE_METADATA_FILENAME in before
        if has_app:
            _take_snapshot(directory, snapshot)
        transaction = _active[directory] = Transaction()
        try:
            try:
                yield transaction
            except SystemExit as exc:
                # A check the user asked for said no (a gate, the smoke test). With no earlier app to return to, the
                # complete new one stays: it is what the message is about, and what the user has to look at.
                transaction.failed = has_app and exc.code not in (None, 0)
                raise
            except BaseException:
                transaction.failed = True
                raise
        finally:
            del _active[directory]
            if transaction.failed and has_app:
                _restore(directory, snapshot)
                print(f"Compile failed: the previous app in {output_dir} was kept unchanged.", file=sys.stderr)
            elif transaction.failed:
                _discard_new(directory, before, existed)
            _remove(snapshot)

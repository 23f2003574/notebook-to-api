"""Edge cases the compiler's new mypy gate surfaced: each used to raise AttributeError/TypeError or mis-handle odd input."""
import ast
import contextvars

import pytest

from backend import compiler


def _call(src):
    return ast.parse(src, mode="eval").body


def test_open_clip_non_string_pretrained_is_not_a_download():
    assert compiler._open_clip_call(_call('open_clip.create_model_and_transforms("ViT-B-32", pretrained=5)')) is None
    assert compiler._open_clip_call(_call('open_clip.create_model_and_transforms("ViT-B-32", pretrained=1.5)')) is None


def test_open_clip_hub_and_local_paths_unchanged():
    assert compiler._open_clip_call(_call('open_clip.create_model_and_transforms("ViT-B-32", pretrained="laion2b")')) is not None
    assert compiler._open_clip_call(_call('open_clip.create_model_and_transforms("ViT-B-32", pretrained="a/b.pt")')) is None


def test_exact_requirement_name_rejects_non_pins_with_a_clear_error():
    assert compiler._exact_requirement_name("numpy==2.0.1") == "numpy"
    for bad in ("numpy", "numpy>=1", "git+https://x/y"):
        with pytest.raises(compiler.VersionResolutionError, match="not an exact requirement"):
            compiler._exact_requirement_name(bad)


def test_context_variables_start_unset_and_are_typed_scopes():
    for var in (compiler._DETERMINISTIC, compiler._COMPANION_DATA_DIRECTORY, compiler._RESOLUTION):
        assert isinstance(var, contextvars.ContextVar) and var.get() is None

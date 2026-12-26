"""A call stopped for using too much memory says which setting to raise, so the fix does not need the source."""
import os

import pytest

from backend.runtime.isolated_execution import IsolatedExecutionError, run_isolated
from tests.test_memory_watchdog import _hog_then_hang

pytestmark = pytest.mark.skipif(not (hasattr(os, "killpg") and os.path.isdir("/proc")), reason="needs /proc and process groups")


def test_the_resident_memory_error_names_the_headroom_setting_and_the_amount():
    with pytest.raises(IsolatedExecutionError) as caught:
        run_isolated(_hog_then_hang, args=(300,), timeout=30, rss_headroom_mb=100)
    text = str(caught.value)
    assert text.startswith("memory limit exceeded")
    assert "NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB" in text and "100 MB" in text

import configparser
import warnings

import pytest


def test_pytest_turns_the_projects_own_deprecations_into_errors():
    config = configparser.ConfigParser()
    config.read("pytest.ini")
    filters = config["pytest"]["filterwarnings"]
    assert "error::DeprecationWarning:backend" in filters
    assert filters.index("ignore:This process") > filters.index("error::DeprecationWarning:backend")  # the one allowance comes last


def test_a_new_backend_deprecation_fails_the_run():
    code = compile("import warnings\nwarnings.warn('x', DeprecationWarning)", "backend/fake.py", "exec")
    with pytest.raises(DeprecationWarning):
        exec(code, {"__name__": "backend.fake", "__file__": "backend/fake.py"})  # noqa: S102 - attributed to a backend module
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")

"""A live check does not count a background endpoint as verified just because its task completed: the task's result
must satisfy the result schema the contract declares for it, exactly as a synchronous endpoint's 200 body must."""
from backend.exporters.openapi_contract import check_live_behaviour
from tests.live_service import KEY, serving

LYING = ("# notebook-to-api: background\ndef lie_bg(n: int) -> int:\n    return 'not an int'\n",)
HONEST = ("from dataclasses import dataclass\n@dataclass\nclass R:\n    n: int\n",
          "# notebook-to-api: background\ndef ok_bg(n: int) -> R:\n    return R(n)\n")


def test_a_background_result_that_breaks_its_schema_fails_the_live_check(tmp_path):
    # The app would refuse the lie itself (ResultContractError); with that off, the live check still catches it.
    with serving(tmp_path, *LYING, NOTEBOOK_API_VALIDATE_RESULTS="0") as (url, served):
        for contract in (str(tmp_path / "livesvc" / "openapi.json"), served):
            report = check_live_behaviour(contract, url, KEY)
            assert "/lie_bg" not in report.verified
            assert any("/lie_bg" in f and "documented result schema" in f and "expected integer" in f for f in report)


def test_a_background_result_that_matches_its_schema_is_verified(tmp_path):
    with serving(tmp_path, *HONEST) as (url, served):
        for contract in (str(tmp_path / "livesvc" / "openapi.json"), served):
            report = check_live_behaviour(contract, url, KEY)
            assert "/ok_bg" in report.verified and not list(report)

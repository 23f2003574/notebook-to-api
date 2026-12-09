from backend.exporters.static_openapi import build_static_openapi


def test_background_endpoints_declare_the_task_failure_modes_instead_of_a_500():
    doc, _ = build_static_openapi([{"name": "slow", "args": []}, {"name": "quick", "args": []}], background={"slow"})
    slow, quick = doc["paths"]["/slow"]["post"]["responses"], doc["paths"]["/quick"]["post"]["responses"]
    assert set(slow) == {"200", "400", "401", "413", "422", "429", "503"}
    assert set(quick) == {"200", "401", "413", "422", "429", "500"}
    assert slow["200"]["content"]["application/json"]["example"]["status"] == "processing"

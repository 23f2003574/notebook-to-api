"""The generated README tells an operator what each failure looks like and which probe to use."""
from backend.generator.docker_generator import readme_content


def test_readme_documents_responses_errors_and_readiness():
    text = readme_content(package_name="app", functions=[])
    assert "## Responses and errors" in text
    for status in ("`401`", "`422`", "`500`", "`503`"):
        assert status in text
    assert "GET /ready" in text and "notebook_import_failed" in text and "GET /health" in text
    assert "{{" not in text and "}}" not in text.replace("{{", "")  # the format braces were escaped correctly


def test_the_section_sits_between_authentication_and_configuration():
    text = readme_content(package_name="app", functions=[])
    assert text.index("## Authentication") < text.index("## Responses and errors") < text.index("## Configuration")

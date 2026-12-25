"""`validate-project`: is a compiled app directory internally consistent and ready for its next stage?

Combines the static checks that already exist one by one -- deployment preflight, the generated clients'
conformance to the contract -- with checks that need the whole project: the files on disk still match what
the compiler recorded, the recorded provenance and dependency lock agree with them, the compile-time
openapi.json matches the schema the app itself serves, and the runtime configuration compose/Kubernetes
will demand is present. Docker and kubectl are never run; their absence or presence is reported, and
nothing here claims an image builds or a cluster accepts the manifests.
"""
import json
import re
import os
import shutil

PASS, FAIL, WARN, SKIP = "pass", "fail", "warn", "skipped"


def _load(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def validate_project(app_dir, import_app=True):
    """[{"check", "status", "message"}] -- one entry per check, in a stable order."""
    checks = []

    def add(check, status, message):
        checks.append({"check": check, "status": status, "message": message})

    if not os.path.isfile(os.path.join(app_dir, "app.py")) and os.path.isfile(os.path.join(app_dir, "project.json")):
        return _validate_project_root(app_dir, import_app)
    if not os.path.isfile(os.path.join(app_dir, "app.py")):
        add("compiled-app", FAIL, f"no app.py in '{app_dir}'; compile a notebook into it first "
                                  f"(`notebook-to-api compile <notebook.ipynb> --output {app_dir}`).")
        return checks
    add("compiled-app", PASS, "app.py is present")

    from backend.deployment_preflight import preflight

    findings = preflight(app_dir)
    errors = [f for f in findings if f["severity"] == "error"]
    warnings = [f for f in findings if f["severity"] == "warning"]
    if errors:
        add("deployment-bundle", FAIL, "; ".join(f"{f['file']}: {f['message']}" for f in errors))
    elif warnings:
        add("deployment-bundle", WARN, "; ".join(f"{f['file']}: {f['message']}" for f in warnings))
    else:
        add("deployment-bundle", PASS, "Dockerfile, Compose, Kubernetes and requirements files agree")
    version = [f for f in findings if f["code"] in ("python-version-syntax", "lock-python-mismatch", "python-version-unknown")]
    if any(f["severity"] == "error" for f in version):
        add("python-version", FAIL, "; ".join(f"{f['file']}: {f['message']}" for f in version if f["severity"] == "error"))
    elif version:
        add("python-version", WARN, "; ".join(f"{f['file']}: {f['message']}" for f in version))
    else:
        add("python-version", PASS, "the code parses on the image's Python and the lock was resolved for it")

    metadata = _load(os.path.join(app_dir, ".compile_metadata.json"))
    if metadata is None:
        add("compile-record", WARN, ".compile_metadata.json is missing or unreadable, so edits since compile and provenance cannot be checked")
    else:
        from backend.compiler import _generated_files_sha256

        recorded = metadata.get("generated_files_sha256")
        current = _generated_files_sha256(app_dir, "app.py")
        if recorded and current != recorded:
            add("generated-files", WARN, "the generated files differ from what the compiler wrote (edited or partly regenerated); "
                                          "the OpenAPI file, SDKs and provenance may describe different code")
        else:
            add("generated-files", PASS, "generated files match the compile record")
        from backend.compiler import runtime_files_sha256

        if "runtime_files_sha256" in metadata:
            if runtime_files_sha256(app_dir) != metadata["runtime_files_sha256"]:
                add("runtime-files", FAIL, "the notebooks, modules or data files shipped under runtime/ (for example a `%run` "
                                           "notebook in runtime/_notebooks) differ from what the compiler wrote; recompile the app")
            else:
                add("runtime-files", PASS, "the files shipped under runtime/ match the compile record")
        else:
            add("runtime-files", WARN, "the compile record predates runtime file hashing, so edits under runtime/ cannot be checked")
        identity = metadata.get("artifact_identity") or {}
        shipped = _load(os.path.join(app_dir, "provenance.json"))
        if shipped is None:
            add("provenance", WARN, "provenance.json is missing, so GET /info cannot trace this service to its inputs; recompile")
        elif shipped.get("artifact_identity") != identity:
            add("provenance", FAIL, "provenance.json does not match .compile_metadata.json (files from different compiles)")
        else:
            add("provenance", PASS, f"artifact {str(identity.get('sha256', ''))[:12]} recorded consistently")
        from backend.validation_stages import import_verdict, recorded_validation

        import_status, import_message = import_verdict(recorded_validation(app_dir))
        if import_status == "passed":
            add("import-validation", PASS, "the compile imported the notebook inside the execution sandbox")
        elif import_status == "failed":
            add("import-validation", FAIL, f"the app was compiled although its notebook cannot be imported: {import_message}")
        else:
            add("import-validation", WARN, f"the notebook import is {import_status or 'unknown'}: {import_message}")
        recorded_local = identity.get("local_packages_sha256") or {}
        from backend.compiler import local_package_digests

        shipped_local = local_package_digests(app_dir)
        if recorded_local or shipped_local:
            changed = sorted(n for n in set(recorded_local) | set(shipped_local) if recorded_local.get(n) != shipped_local.get(n))
            if changed:
                add("local-packages", FAIL, "local package content differs from what was compiled (changed, added or missing): "
                                            + ", ".join(changed) + "; the image would install different code. Recompile.")
            else:
                add("local-packages", PASS, f"{len(shipped_local)} shipped local package(s) match the recorded hashes")
            try:
                with open(os.path.join(app_dir, "requirements.txt"), encoding="utf-8") as handle:
                    pinned = {re.split(r"[=<>!~;\[ @]", line.strip(), maxsplit=1)[0].lower().replace("_", "-")
                              for line in handle if line.strip() and not line.startswith(("#", "-"))}
            except OSError:
                pinned = set()
            shadowed = sorted(n for n in shipped_local if n.lower().replace("_", "-") in pinned)
            if shadowed:
                add("local-package-names", FAIL, "requirements.txt also installs " + ", ".join(shadowed)
                    + " from an index; a same-named index package could replace the shipped local package")
        lock = metadata.get("dependency_lock") or {}
        try:
            import hashlib

            with open(os.path.join(app_dir, "requirements.txt"), "rb") as handle:
                actual = hashlib.sha256(handle.read()).hexdigest()
        except OSError:
            actual = None
        if identity.get("dependency_lock_sha256") and actual != identity["dependency_lock_sha256"]:
            add("dependency-lock", FAIL, "requirements.txt changed after compile; the recorded lock no longer describes it")
        elif lock.get("state") != "hash_locked":
            add("dependency-lock", WARN, f"requirements.txt is {lock.get('state', 'not recorded as hash-locked')}: builds are not reproducible")
        else:
            add("dependency-lock", PASS, "requirements.txt is hash-locked and unchanged since compile")

    openapi_path = os.path.join(app_dir, "openapi.json")
    static_doc = _load(openapi_path)
    if static_doc is None:
        add("api-contract", WARN, "openapi.json is missing; run `notebook-to-api export-openapi --app-dir " + app_dir + "`")
    elif not import_app:
        add("api-contract", SKIP, "runtime schema comparison skipped (--no-import)")
    else:
        try:
            import tempfile

            from backend.compiler import package_name_for_output_dir
            from backend.exporters.openapi_contract import compare_contracts
            from backend.exporters.openapi_exporter import export_openapi_schema

            with tempfile.TemporaryDirectory() as tmp:
                live_path = os.path.join(tmp, "live.json")
                import contextlib
                import io

                with contextlib.redirect_stdout(io.StringIO()):
                    export_openapi_schema(live_path, package_name_for_output_dir(app_dir), format="json", app_dir=app_dir, isolated=True)
                live_doc = _load(live_path)
            drift = compare_contracts(static_doc, live_doc) if live_doc else ["the app produced no schema"]
            add("api-contract", FAIL if drift else PASS,
                "; ".join(drift[:5]) if drift else "openapi.json matches the schema the app serves")
        except Exception as exc:  # the app failing to import is itself the finding
            add("api-contract", FAIL, f"the app could not be loaded to compare schemas: {type(exc).__name__}: {str(exc)[:200]}")

    sdk_dir = os.path.join(app_dir, "sdk")
    found_sdk = False
    if static_doc is not None and os.path.isdir(sdk_dir):
        from backend.exporters.sdk_conformance import check_sdk_conformance

        for name in sorted(os.listdir(sdk_dir)):
            path = os.path.join(sdk_dir, name)
            if os.path.isfile(path) and name.endswith((".py", ".ts")):
                found_sdk = True
                problems = check_sdk_conformance(openapi_path, path, "typescript" if name.endswith(".ts") else "python")
                add(f"sdk:{name}", FAIL if problems else PASS, "; ".join(problems[:5]) if problems else "matches openapi.json")
    if not found_sdk:
        add("sdk", SKIP, "no generated client under sdk/ (create one with `export-sdk`)")

    key_set = bool(os.environ.get("NOTEBOOK_API_KEY")) or any(
        line.startswith("NOTEBOOK_API_KEY=") and line.strip() != "NOTEBOOK_API_KEY="
        for line in (open(os.path.join(app_dir, ".env"), encoding="utf-8").read().splitlines() if os.path.isfile(os.path.join(app_dir, ".env")) else [])
    )
    add("runtime-config", PASS if key_set else WARN,
        "NOTEBOOK_API_KEY is set" if key_set else
        "NOTEBOOK_API_KEY is not set in this shell or <app-dir>/.env; Compose refuses to start without it and the app "
        "would use its public default key")
    for tool, what in (("docker", "the image build and `docker compose up`"), ("kubectl", "applying kubernetes.yaml")):
        add(f"tool:{tool}", SKIP, f"{tool} {'found' if shutil.which(tool) else 'not found'} -- not run; {what} is NOT verified by this command")
    return checks


def _validate_project_root(root, import_app):
    """The checks of every service a `compile-project` folder lists in its project.json, each named `<service>: <check>`.
    A service whose compile failed (and kept no earlier version) fails the project, as does a listed folder that is
    gone; an empty or unreadable project.json is a failure too, never a pass with nothing checked."""
    checks = []
    manifest = _load(os.path.join(root, "project.json"))
    services = manifest.get("services") if isinstance(manifest, dict) else None
    if not isinstance(services, list) or not services:
        return [{"check": "project", "status": FAIL,
                 "message": f"{root}/project.json lists no services; run `notebook-to-api compile-project` into it first."}]
    checks.append({"check": "project", "status": PASS, "message": f"project.json lists {len(services)} service(s)"})
    # The files that start the services together (the root docker-compose.yml): build contexts, one compose service
    # per notebook service, no host port published twice. Each service's own bundle is checked below, by service.
    from backend.deployment_preflight import preflight_project

    directories = {str(e.get("directory")).rstrip("/") + "/" for e in services if isinstance(e, dict) and e.get("directory")}
    shared = [f for f in preflight_project(root) if f["code"] != "no-app-dir" and not any(f["file"].startswith(d) for d in directories)]
    errors = [f for f in shared if f["severity"] == "error"]
    warnings = [f for f in shared if f["severity"] == "warning"]
    if errors:
        checks.append({"check": "project: preflight", "status": FAIL, "message": "; ".join(f"{f['file']}: {f['message']}" for f in errors)})
    elif warnings:
        checks.append({"check": "project: preflight", "status": WARN, "message": "; ".join(f"{f['file']}: {f['message']}" for f in warnings)})
    else:
        checks.append({"check": "project: preflight", "status": PASS, "message": "the project's docker-compose.yml builds and publishes every service"})
    for entry in services:
        name = entry.get("name") if isinstance(entry, dict) else None
        directory = entry.get("directory") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not isinstance(directory, str) or os.path.isabs(directory) or ".." in directory.split("/"):
            checks.append({"check": "project", "status": FAIL, "message": f"project.json has an unusable service entry: {entry!r}"})
            continue
        usable = entry.get("status") == "compiled" or entry.get("previous_version_kept")
        if not usable:
            checks.append({"check": f"{name}: compiled-app", "status": FAIL,
                           "message": f"the last compile of {entry.get('notebook', name)} failed and no earlier version was kept"})
            continue
        for check in validate_project(os.path.join(root, directory), import_app=import_app):
            checks.append({**check, "check": f"{name}: {check['check']}"})
    return checks

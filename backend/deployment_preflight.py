"""Static pre-release checks of a compiled app directory's deployment bundle.

`preflight(app_dir)` reads the files `compile` wrote (Dockerfile, docker-compose.yml, kubernetes.yaml,
requirements.txt, .env.example, app.py) and reports what would fail or misbehave when they are built or
applied: missing files, ports that disagree between the app, image, Compose and Kubernetes, health and
readiness probes that point at routes the app does not serve, Compose variables that must be set but are
undocumented, Kubernetes secrets that nothing creates, and a hash-locked install with an unlocked
requirements file. Nothing here needs Docker or kubectl, so it says nothing about whether an image builds
or a cluster accepts the manifests; it only checks that the files agree with each other.
"""

import json
import os
import re

import yaml

ERROR, WARNING = "error", "warning"
_DEFAULT_PORT = "8000"


def _read(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except (OSError, UnicodeDecodeError):
        return None


def _routes(app_dir):
    """Paths the app serves: openapi.json's (it omits the health routes) plus route literals in app.py."""
    found = set()
    text = _read(os.path.join(app_dir, "openapi.json"))
    if text:
        try:
            found |= set(json.loads(text).get("paths", {}))
        except ValueError:
            pass
    source = _read(os.path.join(app_dir, "app.py")) or ""
    return found | set(re.findall(r"@app\.(?:get|post|put|delete|patch)\(\s*['\"](/[^'\"]*)['\"]", source))


def _default_port(text):
    match = re.search(r"\$\{PORT:-(\d+)\}", text or "")
    return match.group(1) if match else None


def _seconds(value):
    """Seconds in a compose duration such as 45s, 1m30s or 2m; None when it is not one."""
    parts = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", str(value or "").strip())
    if not parts or not any(parts.groups()):
        return None
    hours, minutes, seconds = (int(g or 0) for g in parts.groups())
    return hours * 3600 + minutes * 60 + seconds


def _environment_of(service):
    """{name: value} of a compose service's environment (list or mapping form); values are never reported."""
    env = service.get("environment") or {}
    if isinstance(env, dict):
        return {str(k): "" if v is None else str(v) for k, v in env.items()}
    return {str(item).partition("=")[0]: str(item).partition("=")[2] for item in env}


def _check_compose_deployment(compose, compose_text, app_dir, add):
    """What `docker compose up` would actually run: secrets, origins, privileges, shutdown time and build context."""
    for name, service in (compose.get("services") or {}).items():
        if not isinstance(service, dict):
            continue
        env = _environment_of(service)
        key = env.get("NOTEBOOK_API_KEY")
        if key and not key.startswith("${"):
            add(ERROR, "hardcoded-secret", "docker-compose.yml",
                f"service {name} sets NOTEBOOK_API_KEY to a literal value in the file; reference ${{NOTEBOOK_API_KEY}} and keep the value in .env.")
        origins = env.get("NOTEBOOK_API_ALLOWED_ORIGINS", "")
        if origins.strip() == "*" or ("${" not in origins and "*" in origins.split(",")):
            add(ERROR, "wildcard-origin", "docker-compose.yml", f"service {name} allows every web origin (NOTEBOOK_API_ALLOWED_ORIGINS=*).")
        if service.get("privileged") is True:
            add(ERROR, "privileged-container", "docker-compose.yml", f"service {name} runs privileged, which removes the container's isolation.")
        if service.get("network_mode") == "host":
            add(WARNING, "host-network", "docker-compose.yml", f"service {name} uses the host network, bypassing port publishing and the bind address.")
        for volume in service.get("volumes") or []:
            source = str(volume.get("source") if isinstance(volume, dict) else str(volume).split(":")[0])
            if "docker.sock" in source:
                add(ERROR, "docker-socket-mounted", "docker-compose.yml", f"service {name} mounts the Docker socket, which gives the notebook code control of the host.")
        if "cap_drop" not in service:
            add(WARNING, "capabilities-not-dropped", "docker-compose.yml", f"service {name} keeps the default Linux capabilities (no cap_drop).")
        if not service.get("mem_limit") and not (service.get("deploy") or {}).get("resources"):
            add(WARNING, "no-memory-limit", "docker-compose.yml", f"service {name} has no memory limit.")
        grace = _seconds(service.get("stop_grace_period"))
        wanted = re.search(r"NOTEBOOK_API_SHUTDOWN_GRACE_SECONDS=\$\{[A-Z_]+:-(\d+)\}", compose_text)
        needed = int(env.get("NOTEBOOK_API_SHUTDOWN_GRACE_SECONDS", "") or (wanted.group(1) if wanted else 0) or 0) if not env.get(
            "NOTEBOOK_API_SHUTDOWN_GRACE_SECONDS", "").startswith("${") else int(wanted.group(1) if wanted else 0)
        if "stop_grace_period" not in service:
            add(WARNING, "no-stop-grace-period", "docker-compose.yml", f"service {name} has no stop_grace_period; Docker stops it after 10s, killing running background tasks.")
        elif grace is not None and needed and grace <= needed:
            add(ERROR, "shutdown-grace-too-short", "docker-compose.yml",
                f"service {name}: stop_grace_period {service['stop_grace_period']} does not exceed the app's {needed}s shutdown grace, so Docker kills it while tasks finish.")
    if os.path.isdir(os.path.join(app_dir, "local_packages")):
        ignored = _read(os.path.join(app_dir, ".dockerignore")) or ""
        if any(line.strip().rstrip("/") in ("local_packages", "/local_packages") for line in ignored.splitlines()):
            add(ERROR, "local-packages-not-in-build-context", ".dockerignore",
                "local_packages/ is excluded from the build context, so the image build cannot install the shipped local packages.")


def _host_port(mapping):
    """The host port a compose `ports` entry publishes ("${BIND:-127.0.0.1}:${ONE_PORT:-8001}:8000" -> "8001")."""
    if isinstance(mapping, dict):
        published = str(mapping.get("published", ""))
    else:
        parts = re.split(r":(?![^{]*\})", str(mapping))
        if len(parts) < 2:
            return None
        published = parts[-2]
    default = re.fullmatch(r"\$\{[A-Za-z_][A-Za-z0-9_]*:-(\d+)\}", published)
    return default.group(1) if default else (published if published.isdigit() else None)


def preflight_project(root):
    """Preflight of a compile-project folder (project.json at its root): every compiled service's own bundle, under
    its folder name, plus the root docker-compose.yml that starts them together (build contexts that exist, one
    compose service per notebook service, no two services publishing the same host port)."""
    findings = []

    def add(severity, code, file, message):
        item = {"severity": severity, "code": code, "file": file, "message": message}
        if item not in findings:
            findings.append(item)

    try:
        project = json.loads(_read(os.path.join(root, "project.json")) or "")
    except ValueError:
        add(ERROR, "invalid-project", "project.json", "project.json is not valid JSON; recompile the project.")
        return findings
    services = [s for s in project.get("services") or [] if isinstance(s, dict)]
    compiled = [s for s in services if s.get("status") == "compiled" and s.get("directory")]
    if not compiled:
        add(ERROR, "no-compiled-service", "project.json", "the project has no compiled service to deploy.")
    for service in compiled:
        directory = str(service["directory"])
        for finding in preflight(os.path.join(root, directory)):
            add(finding["severity"], finding["code"], f"{directory}/{finding['file']}" if finding["code"] != "no-app-dir" else directory,
                f"service {service.get('name', directory)}: {finding['message']}")
    compose_text = _read(os.path.join(root, "docker-compose.yml"))
    if compose_text is None:
        add(ERROR, "missing-file", "docker-compose.yml", "the project's docker-compose.yml is missing; recompile the project.")
        return sorted(findings, key=lambda f: (f["severity"] != ERROR, f["file"], f["code"]))
    try:
        compose = yaml.safe_load(compose_text) or {}
    except yaml.YAMLError as exc:
        add(ERROR, "invalid-yaml", "docker-compose.yml", f"not valid YAML: {str(exc).splitlines()[0]}")
        return sorted(findings, key=lambda f: (f["severity"] != ERROR, f["file"], f["code"]))
    declared = compose.get("services") or {}
    published: dict[str, str] = {}
    for name, service in declared.items():
        if not isinstance(service, dict):
            continue
        build = service.get("build")
        context = build.get("context") if isinstance(build, dict) else build
        if context and not os.path.isfile(os.path.join(root, str(context), "Dockerfile")):
            add(ERROR, "missing-build-context", "docker-compose.yml",
                f"service {name} builds from {context}, which has no Dockerfile; recompile the project.")
        for mapping in service.get("ports") or []:
            port = _host_port(mapping)
            if port and port in published:
                add(ERROR, "host-port-conflict", "docker-compose.yml",
                    f"services {published[port]} and {name} both publish host port {port}, so the second cannot start.")
            elif port:
                published[port] = name
    built = {os.path.normpath(str((s.get("build") or {}).get("context") if isinstance(s.get("build"), dict) else s.get("build") or ""))
             for s in declared.values() if isinstance(s, dict)}
    for service in compiled:
        if os.path.normpath(str(service["directory"])) not in built and os.path.normpath("./" + str(service["directory"])) not in built:
            add(ERROR, "service-not-in-compose", "docker-compose.yml",
                f"service {service.get('name')} is compiled but the root docker-compose.yml never builds {service['directory']}/.")
    _check_compose_deployment(compose, compose_text, root, add)
    return sorted(findings, key=lambda f: (f["severity"] != ERROR, f["file"], f["code"]))


_IMAGE_PYTHON = re.compile(r"^FROM\s+(?:--platform=\S+\s+)?(?:[\w.\-:]+/)*python:(\d+)\.(\d+)", re.M | re.I)


def image_python_version(dockerfile_text):
    """(major, minor) of the first `FROM python:X.Y...` in the Dockerfile, or None when it names another image."""
    match = _IMAGE_PYTHON.search(dockerfile_text or "")
    return (int(match.group(1)), int(match.group(2))) if match else None


def _check_python_version(app_dir, dockerfile, add):
    """The bundle's Python sources parse under the image's Python, and the lock was resolved for that Python."""
    target = image_python_version(dockerfile)
    if target is None:
        add(WARNING, "python-version-unknown", "Dockerfile",
            "the base image is not a python:X.Y image, so its Python version is unknown and the notebook's syntax and "
            "the dependency lock were not checked against it.")
        return
    label = f"{target[0]}.{target[1]}"
    sources = [os.path.join(app_dir, "app.py")]
    runtime = os.path.join(app_dir, "runtime")
    if os.path.isdir(runtime):
        sources += sorted(os.path.join(runtime, name) for name in os.listdir(runtime) if name.endswith(".py"))
    import ast

    for path in sources:
        text = _read(path)
        if text is None:
            continue
        relative = os.path.relpath(path, app_dir)
        try:
            ast.parse(text, relative, feature_version=target)
        except SyntaxError as exc:
            finding = {"severity": ERROR, "code": "python-version-syntax", "file": relative, "line": exc.lineno,
                       "target": label, "detail": exc.msg,
                       "message": f"line {exc.lineno} does not parse on Python {label}, the image's Python: {exc.msg}"}
            add(**{k: finding[k] for k in ("severity", "code", "file", "message")}, extra=finding)
        except ValueError:  # a feature_version this interpreter cannot emulate (older than it supports)
            add(WARNING, "python-version-unknown", "Dockerfile",
                f"this interpreter cannot check syntax for Python {label}; build the image to check it.")
            break
    try:
        with open(os.path.join(app_dir, ".compile_metadata.json"), encoding="utf-8") as handle:
            metadata = json.load(handle)
    except (OSError, ValueError):
        metadata = {}
    locked = metadata.get("lock_python_version") or ((metadata.get("dependency_lock") or {}).get("target") or {}).get("python")
    if isinstance(locked, str) and locked and locked != label:
        add(ERROR, "lock-python-mismatch", "requirements.txt",
            f"requirements.txt was resolved for Python {locked} but the image runs Python {label}; its pinned wheels "
            f"may not install there. Recompile with the image's Python, or use a python:{locked} base image.")


def preflight(app_dir):
    """[{"severity", "code", "file", "message"}] sorted errors first; empty when the bundle is consistent."""
    if os.path.isfile(os.path.join(app_dir, "project.json")) and not os.path.isfile(os.path.join(app_dir, "app.py")):
        return preflight_project(app_dir)
    findings = []

    def add(severity, code, file, message, extra=None):
        item = dict(extra) if extra else {"severity": severity, "code": code, "file": file, "message": message}
        if item not in findings:
            findings.append(item)

    if not os.path.isdir(app_dir):
        add(ERROR, "no-app-dir", app_dir, f"'{app_dir}' is not a directory; compile a notebook into it first.")
        return findings
    for name, severity, why in (
        ("app.py", ERROR, "the service itself"),
        ("requirements.txt", ERROR, "the image installs its dependencies from it"),
        ("Dockerfile", ERROR, "the image build"),
        ("docker-compose.yml", WARNING, "`docker compose up`"),
        ("kubernetes.yaml", WARNING, "`kubectl apply`"),
        (os.path.join("runtime", "notebook_module.py"), ERROR, "the notebook code app.py loads"),
    ):
        if not os.path.isfile(os.path.join(app_dir, name)):
            add(severity, "missing-file", name, f"{name} is missing ({why}); recompile to regenerate it.")
    from backend.validation_stages import import_verdict, recorded_validation

    import_status, import_message = import_verdict(recorded_validation(app_dir))
    if import_status == "failed":
        add(ERROR, "import-validation-failed", ".compile_metadata.json",
            f"the app was compiled although its notebook cannot be imported, so every endpoint fails: {import_message}")
    elif import_status in ("unverified", "unavailable", "not_run"):
        add(WARNING, "import-validation-unverified", ".compile_metadata.json", f"the notebook import was not verified: {import_message}")
    routes = _routes(app_dir)
    dockerfile = _read(os.path.join(app_dir, "Dockerfile"))
    compose_text = _read(os.path.join(app_dir, "docker-compose.yml"))
    k8s_text = _read(os.path.join(app_dir, "kubernetes.yaml"))
    image_port = None

    if dockerfile:
        exposed = re.findall(r"^EXPOSE\s+(\d+)", dockerfile, re.M)
        cmd_port = _default_port(dockerfile) or _DEFAULT_PORT
        image_port = cmd_port
        if exposed and cmd_port not in exposed:
            add(ERROR, "port-mismatch", "Dockerfile", f"EXPOSE {', '.join(exposed)} but the server listens on {cmd_port}.")
        for path in re.findall(r"/(?:health|ready)\b", dockerfile):
            if routes and path not in routes:
                add(ERROR, "probe-route-missing", "Dockerfile", f"HEALTHCHECK calls {path}, which the app does not serve.")
        requirements = _read(os.path.join(app_dir, "requirements.txt")) or ""
        if "--require-hashes" in dockerfile:
            logical = re.sub(r"\\\s*\n", " ", requirements).splitlines()
            unlocked = [
                line.strip() for line in logical
                if line.strip() and not line.strip().startswith(("#", "-")) and "--hash=" not in line
            ]
            if unlocked:
                add(ERROR, "unlocked-requirements", "requirements.txt",
                    f"the Dockerfile installs with --require-hashes but {unlocked[0]!r} (and {len(unlocked) - 1} more) "
                    "has no hash; recompile with network access or pass --no-require-hashes and drop the flag.")
        _check_python_version(app_dir, dockerfile, add)
    elif os.path.isfile(os.path.join(app_dir, "Dockerfile")):
        add(ERROR, "unreadable-file", "Dockerfile", "Dockerfile could not be read as UTF-8 text.")

    env_example = _read(os.path.join(app_dir, ".env.example")) or ""
    documented = set(re.findall(r"^\s*#?\s*([A-Z][A-Z0-9_]+)=", env_example, re.M))
    if compose_text:
        try:
            compose = yaml.safe_load(compose_text) or {}
        except yaml.YAMLError as exc:
            add(ERROR, "invalid-yaml", "docker-compose.yml", f"not valid YAML: {str(exc).splitlines()[0]}")
            compose = {}
        for name, service in (compose.get("services") or {}).items():
            for mapping in service.get("ports") or []:
                container = str(mapping).rsplit(":", 1)[-1]
                container = _default_port(container) or container.split("/")[0]
                if image_port and container.isdigit() and container != image_port:
                    add(ERROR, "port-mismatch", "docker-compose.yml",
                        f"service {name} publishes container port {container} but the image listens on {image_port}.")
            test = (service.get("healthcheck") or {}).get("test")
            for path in re.findall(r"/(?:health|ready)\b", json.dumps(test or "")):
                if routes and path not in routes:
                    add(ERROR, "probe-route-missing", "docker-compose.yml", f"healthcheck calls {path}, which the app does not serve.")
        _check_compose_deployment(compose, compose_text, app_dir, add)
        for var in dict.fromkeys(re.findall(r"\$\{([A-Z][A-Z0-9_]*):\?", compose_text)):
            if var not in documented and var not in os.environ:
                add(WARNING, "undocumented-required-variable", "docker-compose.yml",
                    f"{var} must be set (compose refuses to start without it) but is not in .env.example "
                    "and not in this shell's environment.")
    if k8s_text:
        try:
            docs = [d for d in yaml.safe_load_all(k8s_text) if isinstance(d, dict)]
        except yaml.YAMLError as exc:
            add(ERROR, "invalid-yaml", "kubernetes.yaml", f"not valid YAML: {str(exc).splitlines()[0]}")
            docs = []
        secrets = {d["metadata"]["name"] for d in docs if d.get("kind") == "Secret" and d.get("metadata", {}).get("name")}
        container_ports = set()
        for doc in docs:
            if doc.get("kind") not in ("Deployment", "StatefulSet"):
                continue
            for container in doc["spec"]["template"]["spec"].get("containers", []):
                for p in container.get("ports") or []:
                    container_ports.add(int(p["containerPort"]))
                    if image_port and str(p["containerPort"]) != image_port:
                        add(ERROR, "port-mismatch", "kubernetes.yaml",
                            f"containerPort {p['containerPort']} but the image listens on {image_port}.")
                for kind in ("livenessProbe", "readinessProbe", "startupProbe"):
                    get = (container.get(kind) or {}).get("httpGet")
                    if not get:
                        continue
                    if routes and get.get("path") not in routes:
                        add(ERROR, "probe-route-missing", "kubernetes.yaml", f"{kind} calls {get.get('path')}, which the app does not serve.")
                    if container_ports and isinstance(get.get("port"), int) and get["port"] not in container_ports:
                        add(ERROR, "probe-port-mismatch", "kubernetes.yaml", f"{kind} uses port {get['port']}, not a containerPort ({sorted(container_ports)}).")
                for key in ("livenessProbe", "readinessProbe"):
                    if key not in container:
                        add(WARNING, "missing-probe", "kubernetes.yaml", f"container {container.get('name')} has no {key}.")
                image = str(container.get("image", ""))
                if image.endswith((":latest", ":unreleased")) or ":" not in image.rsplit("/", 1)[-1]:
                    add(WARNING, "unversioned-image", "kubernetes.yaml",
                        f"image {image!r} is not a release tag; build and push your image and set it before applying.")
                needed = {}
                for env in container.get("env") or []:
                    ref = (env.get("valueFrom") or {}).get("secretKeyRef")
                    if ref and ref["name"] not in secrets:
                        needed.setdefault(ref["name"], []).append(ref.get("key", env["name"]))
                for secret, keys in needed.items():
                    flags = " ".join(f"--from-literal={key}=<value>" for key in keys)
                    add(WARNING, "secret-not-defined", "kubernetes.yaml",
                        f"Secret {secret!r} (keys {', '.join(keys)}) is not created by this file; run "
                        f"`kubectl create secret generic {secret} {flags}` before applying.")
        for doc in docs:
            if doc.get("kind") == "Service":
                for p in doc["spec"].get("ports", []):
                    target = p.get("targetPort")
                    if isinstance(target, int) and container_ports and target not in container_ports:
                        add(ERROR, "port-mismatch", "kubernetes.yaml", f"Service targetPort {target} is not a containerPort ({sorted(container_ports)}).")
    findings.sort(key=lambda f: (f["severity"] != ERROR, f["file"], f["code"]))
    return findings


def parse_env_file(path):
    """{NAME: value} from a dotenv-style file (`NAME=value`, optional quotes and `export`, `#` comments)."""
    values = {}
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, _, value = line.removeprefix("export ").partition("=")
            values[name.strip()] = value.strip().strip("\"'")
    return values


_ENUMS = {"NOTEBOOK_API_NON_FINITE": ("null", "string", "strict")}
_TRUE_FALSE = {"true", "1", "yes", "on", "y", "t", "false", "0", "no", "off", "n", "f"}
_SECRET_HINTS = ("KEY", "SECRET", "TOKEN", "PASSWORD")


def preflight_environment(values, source=".env"):
    """Findings for the NOTEBOOK_API_* settings in `values`, checked against the generated app's own catalog
    (names, defaults, kinds): a number that is not a number or is negative, a flag that is not a boolean, a
    value outside an enumerated setting, and a name that looks like a mistyped setting. The text of a value
    is never put in a message when the setting is a key, secret, token or password."""
    import difflib

    from backend.generator.api_generator import GENERATED_APP_ENV_VARS

    catalog = {entry["name"]: str(entry.get("default", "")) for entry in GENERATED_APP_ENV_VARS}
    findings = []
    for name, raw in sorted(values.items()):
        if not name.startswith("NOTEBOOK_API_"):
            continue
        shown = "<hidden>" if any(hint in name for hint in _SECRET_HINTS) else repr(raw)
        if name not in catalog:
            close = difflib.get_close_matches(name, catalog, n=1, cutoff=0.8)
            hint = f"; did you mean {close[0]}?" if close else ""
            findings.append({"severity": WARNING, "code": "unknown-setting", "file": source,
                             "message": f"{name} is not a setting this app reads{hint}"})
            continue
        default, value = catalog[name], raw.strip()
        if not value:
            continue
        problem = None
        if name in _ENUMS:
            if value.lower() not in _ENUMS[name]:
                problem = f"must be one of {', '.join(_ENUMS[name])}"
        elif default.lower() in ("true", "false"):
            if value.lower() not in _TRUE_FALSE:
                problem = "must be a boolean (true/false, 1/0, yes/no, on/off)"
        elif default.lstrip("-").isdigit() or default.replace(".", "", 1).isdigit():
            try:
                number = float(value)
            except ValueError:
                problem = "must be a number"
            else:
                if number < 0 or number != number or number in (float("inf"),):
                    problem = "must be a non-negative finite number"
                elif default.isdigit() and not number.is_integer():
                    problem = "must be a whole number"
        if problem:
            findings.append({"severity": ERROR, "code": "invalid-setting", "file": source,
                             "message": f"{name}={shown} {problem}; the app would refuse to start or ignore it (default {default or 'unset'})."})
    return findings

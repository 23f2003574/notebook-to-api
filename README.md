# Notebook to API Compiler

A tool that compiles a Jupyter notebook into a FastAPI microservice, automatically handling:
- Extraction of code cells and functions
- Dependency detection and `requirements.txt` generation
- Generation of a Dockerfile for containerized deployment
- Creation of a runtime module to execute notebook code

## Setup
Requires Git and Python 3.11 or newer (CI runs the test suite on 3.11, 3.12 and 3.13). Docker is needed only to build images, and Node.js only for the dashboard.
```bash
git clone https://github.com/23f2003574/notebook-to-api.git
cd notebook-to-api
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt   # use requirements-dev.txt to also run the tests
.venv/bin/python -m backend.cli doctor   # checks Python, Docker and required packages
```
The compiled app imports the notebook's own libraries (pandas, scikit-learn, ...). To run it locally -- `serve`, `compile --smoke-test`, `export-openapi`, `export-sdk` -- install them into the same environment first: `.venv/bin/pip install -r generated/requirements.txt`. Docker builds install them for you.

The commands below are for Linux and macOS, run from the `notebook-to-api` folder; notebook calls are fully isolated on Linux only. To try the tool straight away, go to [Run Locally](#run-locally-no-docker).

Optionally, `.venv/bin/pip install .` installs a `notebook-to-api` command, so `notebook-to-api compile notebook.ipynb` works from any directory.

## Usage
```bash
# Compile a notebook (--output is a directory, not a file)
.venv/bin/python -m backend.cli compile notebooks/sample.ipynb --output generated
```
This will generate:
- `generated/app.py` – FastAPI app
- `generated/runtime/notebook_module.py` – Runtime module containing notebook code
- `generated/requirements.txt` – Dependencies (including detected imports)
- `generated/Dockerfile` – Dockerfile for container build
- `generated/docker-compose.yml`, `generated/kubernetes.yaml`, `generated/.env.example` and `generated/.dockerignore` – deployment helpers
  - Opt-in resources for `kubernetes.yaml`, chosen with environment variables when you compile: `NOTEBOOK_API_K8S_REPLICAS` (1-50), `NOTEBOOK_API_K8S_PDB=1` (a PodDisruptionBudget; needs 2+ replicas), `NOTEBOOK_API_K8S_INGRESS_HOST` plus `NOTEBOOK_API_K8S_INGRESS_TLS_SECRET` (a TLS-only Ingress; optional `NOTEBOOK_API_K8S_INGRESS_CLASS`), and `NOTEBOOK_API_K8S_PVC_SIZE` (a PersistentVolumeClaim for the task store, single replica only; optional `NOTEBOOK_API_K8S_STORAGE_CLASS`).
  - `NOTEBOOK_API_K8S_INGRESS_FROM` restricts who may reach port 8000 in the generated NetworkPolicy: comma-separated peers such as `ns:team=web+pod:app=gateway` or `pod:role=ci` (unset, only pods in the app's own namespace may connect; clients in other namespaces, such as an ingress controller, need an `ns:` entry; `any` explicitly allows every source; kubelet probes are unaffected).
  - `NOTEBOOK_API_K8S_DNS_RESOLVERS` limits the policy's DNS egress (port 53) to the cluster resolvers: the kube-system `kube-dns` pods by default, or a comma-separated list of resolver IPs/CIDRs (IPv4 or IPv6) and `ns:`/`pod:` peers; `any` restores DNS to every destination.
- `generated/README.md` – docs for the generated service (endpoints, environment variables)

Every generated endpoint needs an `X-API-Key` header. It defaults to `notebook-to-api-dev-key` for local development; set `NOTEBOOK_API_KEY` before exposing the service.

## Run Locally (no Docker)
```bash
# the sample imports pandas and numpy: install the notebook's own libraries first
.venv/bin/python -m backend.cli compile notebooks/sample.ipynb --output generated
.venv/bin/pip install -r generated/requirements.txt
# compiles the notebook and serves it, recompiling when the notebook changes
.venv/bin/python -m backend.cli serve notebooks/sample.ipynb --port 8000
# in another terminal:
curl -X POST http://localhost:8000/add -H "X-API-Key: notebook-to-api-dev-key" -H "Content-Type: application/json" -d '{"a": 2, "b": 3}'
# {"result":5}
```
Open `http://localhost:8000/docs` to see and try every endpoint in the browser. To use your own notebook, put its path in place of `notebooks/sample.ipynb`.

## Notebooks that train a model
Only functions become endpoints, so give the notebook one that uses the trained model, for example in a last cell:
```python
def predict_price(duration: float, days_left: float) -> float:
    """Predict the price of one flight."""
    return float(model.predict([[duration, days_left]])[0])
```
By default every call runs the whole notebook again, training included. Start the app with these settings instead (the first is the important one):
```bash
export NOTEBOOK_API_ISOLATE_WARM=1                        # train once at startup, then answer every call from that model
export NOTEBOOK_API_ISOLATE_MEMORY_HEADROOM_MB=4096       # if training needs more than 1 GB of memory
export NOTEBOOK_API_ISOLATE_CPU_LIMIT_SECONDS=0           # if training needs more than 120 s of CPU time in one process
export NOTEBOOK_API_REQUEST_TIMEOUT_SECONDS=1800          # if training takes longer than 5 minutes
.venv/bin/python -m backend.cli serve my_notebook.ipynb --port 8000
```
`compile` runs the notebook once to check it, under the same limits, so set them before compiling too. `GET /ready` answers 503 until training has finished. For a container, pass each one to `docker run` with `-e`.

## Running the Tests
After installing `requirements-dev.txt`, run the same command CI runs from the repository root (`pytest.ini` already puts the repo on the import path). The suite is large; pass a file or `-k` expression to run a part of it:
```bash
.venv/bin/python -m pytest
.venv/bin/python -m pytest -n auto --dist loadgroup   # parallel, as CI runs it (shared-resource files stay serial)
.venv/bin/python -m pytest tests/test_compiler.py -k dockerfile
```

## Dashboard (optional)
A web dashboard for uploading, inspecting and deploying notebooks. `./start-dashboard.sh` starts the API (`python -m backend.dashboard`, default port 8001, override with `NOTEBOOK_API_DASHBOARD_PORT`) and the frontend dev server (`npm run dev` in `frontend/`, port 5173). It needs Node.js, uses `.venv` when there is one, and installs the frontend's packages on the first run. Then open `http://localhost:5173`; Ctrl-C stops both. A short tour opens on every visit until you skip or finish it once; the Tour button opens it again.

The dashboard API can upload, delete and compile notebooks and manage secrets and API keys, so it is secured by default:

- It binds to `127.0.0.1` (`NOTEBOOK_API_DASHBOARD_HOST`), reachable only from the same machine.
- Several clients can each have their own key: `NOTEBOOK_API_DASHBOARD_KEYS=ci:<key>,ops:sha256:<digest>` (or one `name:key` per line in the file `NOTEBOOK_API_DASHBOARD_KEYS_FILE`). A key is a secret or the `sha256:` digest of one; remove an entry to rotate it out. The key's name is the actor on governance audit records. In production (`NOTEBOOK2API_ENVIRONMENT=production`) on a non-loopback host, plaintext keys must be at least 16 characters. The single `NOTEBOOK_API_DASHBOARD_KEY` below keeps working as the key named `default`.
- `NOTEBOOK_API_DASHBOARD_KEY`, when set, requires every request to send it as the `X-API-Key` header (the frontend asks for it on the page and keeps it for the browser tab only).
- The versioned security routers (`/v2/security/...`) are opt-in: launch with `NOTEBOOK2API_ENABLE_V2_SECURITY_ROUTERS=1` (or `uvicorn backend.app:app`). They share the dashboard's authentication and need an `admin` key.
- Without a key, only requests from this machine are served, whichever way the dashboard is launched (`python -m backend.dashboard`, `uvicorn backend.dashboard:app`, a container); any other peer gets `401`. Every route, including `/api/health`, then requires the `X-API-Key` header when a key is set.
- Binding to any non-loopback host (for example `0.0.0.0`) **without** `NOTEBOOK_API_DASHBOARD_KEY` is refused at startup with an error. To expose the dashboard on the network, set both, for example `NOTEBOOK_API_DASHBOARD_HOST=0.0.0.0 NOTEBOOK_API_DASHBOARD_KEY=<secret> ./start-dashboard.sh`, and serve it over HTTPS (`NOTEBOOK_API_DASHBOARD_SSL_KEYFILE`/`NOTEBOOK_API_DASHBOARD_SSL_CERTFILE` or a TLS-terminating proxy).

## Trash (soft delete)
A database that fails its integrity check, or that held data and is now empty or missing, is never silently recreated: the dashboard answers 503 with the affected store and recovery steps. `notebook-to-api db check [paths]` reports each store read-only (exit 2 when one is damaged), and `notebook-to-api db quarantine <file> --yes` moves a damaged store and its sidecar files aside (`--dry-run` lists them, `--force` is needed for a working one) and writes a JSON audit note beside them.

Deleting is soft by default: the dashboard moves a notebook, with its saved versions, data files and compiled app, to a trash instead of removing it. This is the default for every delete (API, `delete`, `delete-batch`, `resolve-duplicates`); pass `--permanent` (API: `permanent=true`) to erase for good, or set `NOTEBOOK_API_SOFT_DELETE=false` on the dashboard to opt out. From the CLI use `delete <notebook>`, then `trash list`, `trash restore <id>` and `trash purge [--everything]`. Entries expire after `NOTEBOOK_API_TRASH_RETENTION_DAYS` (default 30); listing never deletes anything, and expired entries are removed by `trash purge` and, automatically, by a sweep the dashboard runs at startup and then every `NOTEBOOK_API_TRASH_PURGE_INTERVAL_SECONDS` (default 3600; `0` turns it off). Each purge that removes something is recorded in the governance audit trail.

## Building the Docker Image
Make sure Docker is installed on your system.
```bash
docker build -t notebook-api generated/
```
Run the container:
```bash
docker run -p 8000:8000 -e NOTEBOOK_API_KEY=choose-your-own-key -e NOTEBOOK_API_ALLOWED_ORIGINS=http://localhost:8000 notebook-api
```
The container refuses to start without both settings: `NOTEBOOK_API_KEY` is the key clients send as `X-API-Key`, and `NOTEBOOK_API_ALLOWED_ORIGINS` lists the websites whose pages may call the API. Then visit `http://localhost:8000/docs` to explore the generated API.

The Dockerfile starts from `python:<version>-slim`, a tag that moves. For reproducible builds pin the
exact base image by digest: `compile notebook.ipynb --base-image python@sha256:<64 hex digest>` (or set
`NOTEBOOK_API_BASE_IMAGE`). With `--require-pinned` the compile is refused unless the base image is
digest-pinned and every requirement is version-pinned.

### Updating the platform's dependency locks

After changing `requirements*.txt` or `constraints.txt`, run `python scripts/lock_requirements.py` (Python 3.11 with
`pip-tools`) to regenerate `requirements.lock` and `requirements-dev.lock`; CI runs it with `--check`.

### Hash-locked builds and the SBOM

`compile --resolve-versions --require-hashes` writes `requirements.txt` as a complete lock (every direct and
transitive package with its SHA-256 hashes), makes the Dockerfile install it with `pip install --require-hashes`,
and writes `sbom.cdx.json` beside it: a CycloneDX 1.5 SBOM of exactly those packages (name, version, purl,
hashes). It is deterministic, so equal locks give equal bytes; feed it to any CycloneDX-aware scanner
(for example `grype sbom:sbom.cdx.json`).

## Deployment Governance Persistence Diagnostics
Inspect the active governance persistence backend:
```bash
.venv/bin/python -m backend.cli governance doctor
```
Perform a full persisted-record integrity audit:
```bash
.venv/bin/python -m backend.cli governance doctor --deep
```
Emit machine-readable diagnostics:
```bash
.venv/bin/python -m backend.cli governance doctor --deep --json
```
Exit codes:
- `0` persistence healthy
- `1` diagnostics completed but persistence unhealthy
- `2` diagnostics could not be completed

## Known limits

- **Per-call state.** With the default `NOTEBOOK_API_ISOLATE_EXECUTION=1`, each call runs in its own child process, which first runs the notebook's top-level code (loading data, training a model). `NOTEBOOK_API_ISOLATE_WARM=1` runs that code once and shares the result with every call (see [Notebooks that train a model](#notebooks-that-train-a-model)). Either way, changes a call makes to it (a global counter, a cache, `lru_cache`, a mutable default) are not kept for the next call. Keep state in a file, a database or an external service, or set `NOTEBOOK_API_ISOLATE_EXECUTION=0` to run in-process (no timeout kill, no isolation).
- **Files a notebook writes.** The notebook's top-level code runs in a private scratch folder, so a relative write at import (`to_csv("submission.csv")`, CatBoost's `catboost_info`) works and is discarded with the call; shipped data files stay readable by their relative names (a write *into* a shipped folder is refused). A write by absolute path outside the temporary directories is refused, and the compile reports the import as not verified (it may be a mount that exists only where the app is deployed).
- **Reserved function names.** A notebook function named like something the generated app defines (for example `mp`, `os`, `json`) is refused at compile time with the list of colliding names; rename the function.
- **Callables that become endpoints.** Top-level `def`s, `name = lambda ...`, literal `functools.partial(f, ...)` of a notebook function and `instance.method` of a notebook class. A callable returned by a call (`adder = make_adder(10)`) is not an endpoint.
- **Compile-time contract.** `openapi.json` is built from the source without importing the notebook. Types it cannot read (a computed default, a type from an unimported library) are marked `x-unsupported-type`, and `check-live-contract` compares them with the running app.

## Next Steps
- One-command deployment already exists: `.venv/bin/python -m backend.cli deploy <notebook.ipynb>` compiles and builds the Docker image (see `deploy --help`).
- Add more advanced type handling.

## Dashboard storage limits

The generated dashboard container bounds its own storage by default: `NOTEBOOK_API_MAX_NOTEBOOKS=1000`, `NOTEBOOK_API_MAX_TOTAL_STORAGE_BYTES=5368709120` (notebooks plus their versions) and `NOTEBOOK_API_MIN_FREE_DISK_BYTES=536870912`. Uploads and archive imports are refused with HTTP 507 once the volume has less than that reserve free. Override any of them in the compose or Kubernetes environment; `0` means unlimited, which is also the default for bare local runs. `GET /api/config` and `GET /api/notebooks/storage` report the limits and current usage.

## CORS origins in generated apps

The deployment artifacts of the secure profile (the generated `Dockerfile`, `docker-compose.yml`, `kubernetes.yaml` and
`.env.example`) set `NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS=1`: the app refuses to start while `NOTEBOOK_API_ALLOWED_ORIGINS`
is unset or contains `*`. Set it to the browser origins that may call the API, for example
`NOTEBOOK_API_ALLOWED_ORIGINS=https://app.example.com`. The generated `kubernetes.yaml` carries the origins named in
`NOTEBOOK_API_ALLOWED_ORIGINS` when it was generated (an empty value otherwise, so the pod stays down until one is set),
never `*`. Running the generated app directly (`uvicorn`) keeps the old behaviour unless you set the variable. A deployment
that really is a public, browser-callable API sets `NOTEBOOK_API_REQUIRE_EXPLICIT_ORIGINS=0`. `GET /config` reports
`require_explicit_origins`.

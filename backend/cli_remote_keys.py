"""`remote-keys`: list and reconcile the unconfirmed key changes of a running dashboard (admin key required)."""
import json
import sys

EXIT_OK, EXIT_ERROR = 0, 1


def _call(httpx, method, url, timeout, **kwargs):
    try:
        return httpx.request(method, url, timeout=timeout, **kwargs)
    except httpx.HTTPError as exc:
        raise ConnectionError(f"Could not reach the dashboard at {url}: {exc}") from None


def _detail(response) -> str:
    try:
        body = response.json()
        return str(body.get("detail", body)) if isinstance(body, dict) else response.text
    except ValueError:
        return response.text


def run(args) -> int:
    import httpx

    base = args.dashboard_url.rstrip("/") + "/api/keys/unconfirmed"
    try:
        if args.remote_keys_command == "unconfirmed":
            params = {"limit": args.limit, "include_in_flight": str(args.include_in_flight).lower()}
            if args.cursor is not None:
                params["cursor"] = args.cursor
            response = _call(httpx, "GET", base, args.timeout, params=params)
        else:
            response = _call(httpx, "POST", f"{base}/{args.mutation_id}/reconcile", args.timeout,
                             json={"resolution": args.resolution, "note": args.note or ""})
    except ConnectionError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if response.status_code >= 400:
        print(f"Error: the dashboard rejected the request ({response.status_code}): {_detail(response)}", file=sys.stderr)
        return EXIT_ERROR
    body = response.json()
    if args.json_output:
        print(json.dumps(body, indent=2, sort_keys=True))
    elif args.remote_keys_command == "unconfirmed":
        if not body["changes"]:
            print("No unconfirmed key changes.")
        for change in body["changes"]:
            print(f"{change['mutation_id']}  {change['state']:<11} {change['action']:<26} key={change['key']}  "
                  f"{change['recorded_at'][:19]}  (actor: {change['actor']})")
        if body.get("next_cursor") is not None:
            print(f"\nMore changes: add --cursor {body['next_cursor']}")
    else:
        note = " (already reconciled)" if body.get("already_reconciled") else ""
        print(f"Change {body['mutation_id']} recorded as {body['resolution']}{note}. No key was changed.")
    return EXIT_OK

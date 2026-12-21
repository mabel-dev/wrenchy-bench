"""Turn a run bundle into Parquet and commit it to opteryx.benchmarks.*

Runs in GitHub Actions, not on the benchmark box: the box's only job is to
produce numbers and put them in GCS. Everything downstream — the schema, the
credentials, the retry — lives here where it can be re-run without paying for
another benchmark VM.

Parquet is written with rugo's own writer (`pip install rugo`), which is
PyArrow- and NumPy-free, so the control plane has the same "no PyArrow"
posture as the engine.

The upload path is the public service: POST /v1/upload/session NAMING THE
TARGET, PUT each part (30MB ceiling), POST /commit with APPEND. It needs a
client-credential pair and nothing else — the in-process catalog route would
mean putting Firestore and GCS keys into CI.

In Actions it authenticates as the workflow over GitHub OIDC: the job's ID
token (audience https://authenticate.opteryx.app) is exchanged at the token
endpoint (RFC 8693), and the mabel-dev org binding in authenticate.opteryx
decides which client that is. Nothing is stored, so nothing is rotated. The
client needs writer on opteryx.benchmarks.

Outside Actions (or to force the old path) set OPTERYX_CREDENTIALS to a
client_id and PAT, as JSON {"client_id", "client_secret"} or the bare PAT
with OPTERYX_CLIENT_ID; the PAT IS the client_secret.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from harness.config import (  # noqa: E402
    TABLE_QUERIES,
    TABLE_RUNS,
    TELEMETRY_COLLECTION,
    TELEMETRY_WORKSPACE,
)
from harness.schema import QUERY_COLUMNS, RUN_COLUMNS, flatten_run, utc_timestamp  # noqa: E402

PART_CEILING = 30 * 1024 * 1024  # the service returns 413 above this
# No /v1/ prefix: authenticate.opteryx.app mounts its routers with no prefix
# at any level (app/main.py -> app/routes/__init__.py -> token.py's own
# @router.post("/token")), unlike upload.opteryx.app's /v1/upload/* — the
# assumption that every Opteryx service follows the same convention was wrong,
# found on the first real (non-dry-run) publish: HTTP 404 on /v1/token.
AUTH_URL = os.environ.get("OPTERYX_AUTH_URL", "https://authenticate.opteryx.app/token")
UPLOAD_URL = os.environ.get("OPTERYX_UPLOAD_URL", "https://upload.opteryx.app/v1/upload")
# The audience authenticate.opteryx verifies on a GitHub OIDC token: the
# service itself, as opteryx-upload's GitHubOIDCAuthenticator requests it.
OIDC_AUDIENCE = os.environ.get("OPTERYX_OIDC_AUDIENCE", "https://authenticate.opteryx.app")
TOKEN_EXCHANGE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:token-exchange"
JWT_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:jwt"


# --------------------------------------------------------------------------
# Parquet
# --------------------------------------------------------------------------


def to_parquet(records: list[dict], columns: list[tuple[str, str]]) -> bytes:
    """Serialise records to Parquet with an explicit, pinned column order.

    The column list is the schema contract. A record carrying a key that is not
    in it is a schema drift the table would silently absorb, so it raises here
    instead — the table is append-only and a widened schema cannot be undone
    without a rewrite.
    """
    from draken.draken_native import DrakenType
    from draken.interop.vector_sequence import vector_from_sequence
    from draken.morsels.morsel import Morsel
    from rugo.parquet import write_parquet

    declared = {name for name, _ in columns}
    for record in records:
        unknown = set(record) - declared
        if unknown:
            raise ValueError(
                f"record carries undeclared columns {sorted(unknown)}; add them to "
                "harness/schema.py so the change is reviewed rather than absorbed"
            )

    # Names as declared in harness/schema.py -> the real DrakenType members.
    # "BOOLEAN"/"TIMESTAMP" are the schema's own readable naming and do not
    # match draken's enum (DrakenType.BOOL / .TIMESTAMP64) — a mismatch this
    # dict has carried since it was written. --dry-run DOES exercise this
    # (to_parquet runs unconditionally, before the dry-run branch), so it
    # would have caught it — the actual gap was never running this file
    # against a real bundle until the first live collect run.
    kinds = {
        "VARCHAR": DrakenType.VARCHAR,
        "INT64": DrakenType.INT64,
        "INT32": DrakenType.INT32,
        "FLOAT64": DrakenType.FLOAT64,
        "BOOLEAN": DrakenType.BOOL,
        "TIMESTAMP": DrakenType.TIMESTAMP64,
    }

    names, vectors = [], []
    for name, kind in columns:
        values = [record.get(name) for record in records]
        if kind == "TIMESTAMP":
            # Records carry ISO-8601 text from the manifest; draken takes only
            # datetimes. Parsed here, once, for every TIMESTAMP column.
            values = [utc_timestamp(v) if isinstance(v, str) else v for v in values]
        names.append(name.encode())
        vectors.append(vector_from_sequence(values, kinds[kind]))

    return write_parquet(Morsel.from_vectors(names, vectors), profile="storage")


# --------------------------------------------------------------------------
# Upload service
# --------------------------------------------------------------------------


def _post(url: str, body: dict | None, token: str | None = None) -> dict:
    data = json.dumps(body or {}).encode()
    request = urllib.request.Request(url, data=data, method="POST")
    request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=120) as response:
        return json.loads(response.read() or b"{}")


def resolve_credentials(secret: str, default_client_id: str) -> tuple[str, str]:
    """Get (client_id, client_secret) out of the Secret Manager string.

    The stored secret is documented as "client_id/client_secret" but may hold
    either the pair as JSON or the bare PAT, and the two are indistinguishable
    without looking. Rather than assume, accept both and SAY which was found —
    the shape is printed, the value never is. A JSON object missing the keys we
    need is an error, not a bare-PAT fallback: silently treating a malformed
    pair as a token would fail later at the auth boundary, where it would read
    as bad credentials.
    """
    stripped = secret.strip()
    if stripped.startswith("{"):
        parsed = json.loads(stripped)
        missing = {"client_id", "client_secret"} - set(parsed)
        if missing:
            raise ValueError(
                f"credential JSON is missing {sorted(missing)}; found keys {sorted(parsed)}"
            )
        print(f"credentials: JSON pair, client_id={parsed['client_id']}")
        return parsed["client_id"], parsed["client_secret"]

    print(f"credentials: bare PAT, client_id={default_client_id} (from OPTERYX_CLIENT_ID)")
    return default_client_id, stripped


def get_token(client_id: str, client_secret: str) -> str:
    """Exchange a client_id + PAT for an access token.

    FORM-ENCODED, not JSON. The token endpoint declares its parameters as
    FastAPI `Form(...)`, so a JSON body is rejected with 422 no matter how
    correct the credentials are — the failure looks like an auth problem and
    is not one.
    """
    body = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
        }
    ).encode()
    request = urllib.request.Request(AUTH_URL, data=body, method="POST")
    request.add_header("Content-Type", "application/x-www-form-urlencoded")
    with urllib.request.urlopen(request, timeout=120) as response:
        return json.loads(response.read())["access_token"]


def github_oidc_token(audience: str = OIDC_AUDIENCE) -> str:
    """The job's GitHub OIDC token for `audience`.

    Only there when the job grants `permissions: id-token: write`, which is
    what sets the two ACTIONS_ID_TOKEN_REQUEST_* variables.
    """
    request_url = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL")
    request_token = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    if not request_url or not request_token:
        raise RuntimeError(
            "no GitHub OIDC token: the job needs `permissions: id-token: write`, "
            "or set OPTERYX_CREDENTIALS to use a client_id and PAT"
        )
    # The URL already carries ?api-version=...; the audience is a URL itself.
    separator = "&" if "?" in request_url else "?"
    url = f"{request_url}{separator}audience={urllib.parse.quote(audience, safe='')}"
    request = urllib.request.Request(url)
    request.add_header("Authorization", f"Bearer {request_token}")
    request.add_header("Accept", "application/json")
    with urllib.request.urlopen(request, timeout=60) as response:
        value = json.loads(response.read()).get("value")
    if not value:
        raise RuntimeError("the Actions token service returned no token")
    return value


def exchange_oidc_token(subject_token: str) -> str:
    """Exchange a workload OIDC token for an Opteryx access token (RFC 8693).

    Form-encoded, like the client_credentials grant above.

    NAMES ITS CLIENT. Since authenticate.opteryx ef82f35 (2026-12-15) the
    exchange looks up both this repository's bindings and the mabel-dev
    org-wide binding, and refuses with a bare 401 (ambiguous_binding) when
    they belong to different clients and the request names neither. The
    public docs did not say so as of 2026-12-21. Sent, client_id restricts
    the match to that client's bindings: xb500's, registered for this
    repository and collect.yml on main.
    """
    body = urllib.parse.urlencode(
        {
            "grant_type": TOKEN_EXCHANGE_GRANT_TYPE,
            "subject_token": subject_token,
            "subject_token_type": JWT_TOKEN_TYPE,
            "client_id": os.environ.get("OPTERYX_CLIENT_ID", "xb500"),
        }
    ).encode()
    request = urllib.request.Request(AUTH_URL, data=body, method="POST")
    request.add_header("Content-Type", "application/x-www-form-urlencoded")
    with urllib.request.urlopen(request, timeout=120) as response:
        return json.loads(response.read())["access_token"]


def _pat_token(secret: str) -> str:
    client_id, client_secret = resolve_credentials(
        secret, os.environ.get("OPTERYX_CLIENT_ID", "xb500")
    )
    return get_token(client_id, client_secret)


def _describe(error: Exception) -> str:
    """Status and body of an HTTP error; authenticate.opteryx says no more than that."""
    if isinstance(error, urllib.error.HTTPError):
        body = error.read().decode(errors="replace")[:300]
        return f"HTTP {error.code} {body}".strip()
    return f"{type(error).__name__}: {error}"


def access_token() -> str:
    """A stored client_id + PAT when one is given, otherwise this job over OIDC.

    OPTERYX_CREDENTIALS forces the stored pair (a run by hand). In Actions the
    OIDC exchange goes first; if it fails and OPTERYX_FALLBACK_CREDENTIALS is
    set, the stored pair publishes instead. The fallback is LOUD: an Actions
    warning on the run, because the step is continue-on-error and a quiet
    fallback would hide a broken binding exactly as the quiet failure hid a
    week of missing rows (2026-12-15 to 2026-12-21).
    """
    secret = os.environ.get("OPTERYX_CREDENTIALS")
    if secret:
        return _pat_token(secret)

    print("credentials: GitHub OIDC (no stored secret)")
    try:
        return exchange_oidc_token(github_oidc_token())
    except (urllib.error.URLError, RuntimeError, KeyError, ValueError) as error:
        reason = _describe(error)
        fallback = os.environ.get("OPTERYX_FALLBACK_CREDENTIALS")
        if not fallback:
            print(f"::error title=OIDC publish failed::{reason}", file=sys.stderr)
            raise
        print(
            f"::warning title=OIDC publish failed, used the stored PAT::{reason}. "
            "Check the federated credential for this repository at authenticate.opteryx "
            "(numeric repository id as subject, job_workflow_ref pinned to "
            "collect.yml@refs/heads/main, audience https://authenticate.opteryx.app).",
            file=sys.stderr,
        )
        return _pat_token(fallback)


def upload_table(token: str, dataset: str, blob: bytes, message: str) -> dict:
    """Session → parts → commit. Appends; never overwrites.

    THE TARGET IS DECLARED WHEN THE SESSION OPENS, not at commit. The service
    moved it there because it now validates and casts each part against the
    target's declared types as the part arrives, which it cannot do without
    knowing the target first. Opening a session with an empty body returns
    HTTP 400 — found on the first publish after the change (2026-08-19).

    Commit still sends the same target: for a session that carries one the
    service checks the two match rather than obeying the commit's, so sending
    it is a consistency assertion, not a second source of truth.
    """
    target = {
        "workspace": TELEMETRY_WORKSPACE,
        "collection": TELEMETRY_COLLECTION,
        "dataset": dataset,
    }
    session = _post(f"{UPLOAD_URL}/session", {"target": target}, token)
    session_id = session["session_id"]

    for part, offset in enumerate(range(0, len(blob), PART_CEILING)):
        chunk = blob[offset : offset + PART_CEILING]
        request = urllib.request.Request(
            f"{UPLOAD_URL}/{session_id}?part={part}", data=chunk, method="PUT"
        )
        request.add_header("Authorization", f"Bearer {token}")
        request.add_header("Content-Type", "application/octet-stream")
        request.add_header("x-file-name", f"{dataset}-{part}.parquet")
        with urllib.request.urlopen(request, timeout=300):
            pass

    return _post(
        f"{UPLOAD_URL}/{session_id}/commit",
        {
            "target": target,
            "snapshot_message": message,
            # APPEND: the tables are an immutable history. A re-publish of the
            # same run_id is de-duplicated downstream rather than by overwriting
            # a snapshot that other rows share.
            "conflict_resolution": "append",
        },
        token,
    )


# --------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description="Publish a run bundle to opteryx.benchmarks")
    parser.add_argument("--bundle", required=True, help="directory holding manifest.json + results.jsonl")
    parser.add_argument("--dry-run", action="store_true", help="write parquet locally, do not upload")
    args = parser.parse_args()

    with open(os.path.join(args.bundle, "manifest.json")) as handle:
        run = json.load(handle)
    with open(os.path.join(args.bundle, "results.jsonl")) as handle:
        records = [json.loads(line) for line in handle if line.strip()]

    if not records:
        # An empty bundle is a failed run, not a successful no-op. Committing
        # nothing would leave the trend looking healthy through an outage.
        print("bundle holds no query records — nothing to publish", file=sys.stderr)
        return 1

    queries_blob = to_parquet(records, QUERY_COLUMNS)
    runs_blob = to_parquet([flatten_run(run)], RUN_COLUMNS)

    if args.dry_run:
        for name, blob in ((TABLE_QUERIES, queries_blob), (TABLE_RUNS, runs_blob)):
            path = os.path.join(args.bundle, f"{name}.parquet")
            with open(path, "wb") as handle:
                handle.write(blob)
            print(f"wrote {path} ({len(blob) / 1024:.0f} KB)")
        return 0

    token = access_token()
    message = f"daily bench {run['run_id']} ({run['engine_version']}+{run['engine_build']})"

    for dataset, blob in ((TABLE_QUERIES, queries_blob), (TABLE_RUNS, runs_blob)):
        result = upload_table(token, dataset, blob, message)
        print(f"{result['table']}  {result.get('rows_written')} rows  commit {result['commit_id']}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

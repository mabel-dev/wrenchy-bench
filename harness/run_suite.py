"""Drive the eight lines and write the run bundle.

Runs on the benchmark box. Each line is a separate `bench_runner.py` process —
a fresh interpreter and a fresh allocator arena per line, so one line's
fragmentation cannot be charged to the next. Lines run strictly serially: two
benchmarks sharing 16 vCPU measure each other.

Everything it produces lands under --out:

    manifest.json     run-level provenance -> opteryx.benchmarks.benchmark_runs
    results.jsonl     one record per query per iteration -> opteryx.benchmarks.telemetry
    raw/              each line's own JSONL, as the driver wrote it
    console/          per-line stderr
    STATUS            ok | suspect | degraded | failed, written last
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from harness import manifest, probe  # noqa: E402
from harness.bench_runner import load_queries  # noqa: E402
from harness.config import (  # noqa: E402
    CALIBRATION_LINE,
    CALIBRATION_TOLERANCE,
    CORPORA,
    SUITE,
    SUITE_BY_ID,
    UNSTABLE_SPREAD,
)

HARNESS = os.path.dirname(os.path.abspath(__file__))


def _sh(argv: list[str], cwd: str | None = None) -> str:
    return subprocess.run(
        argv, cwd=cwd, capture_output=True, text=True, check=False
    ).stdout.strip()


def resolve_preload(python: str) -> str:
    """Resolve the mimalloc preload, and refuse to run without it.

    The Makefile's BENCH_PRELOAD falls back to no preload when the allocator is
    not found and the target still runs. On a box that exists only to produce
    comparable numbers that is a day of results that cannot be compared
    to the baseline, so here it is a hard stop.
    """
    path = _sh(
        [python, "-c", "import draken; print(draken.preload_library_path() or '')"],
    )
    if not path or not os.path.exists(path):
        raise RuntimeError(
            "allocator preload did not resolve (draken.preload_library_path() is empty). "
            "Running without it changes every number in the suite and would silently "
            "produce a day of incomparable results."
        )
    return path


def drop_page_cache() -> bool:
    """Drop the page cache before a line, so every line starts the same way.

    Before each LINE, not each query: dropping between queries produces numbers
    dominated by storage that would swamp any engine change. What matters is
    that the choice is fixed and recorded.
    """
    if not sys.platform.startswith("linux"):
        return False
    subprocess.run(["sync"], check=True)
    with open("/proc/sys/vm/drop_caches", "w") as handle:
        handle.write("3\n")
    return True


def engine_identity(python: str) -> dict:
    """Version, build and resolved path of the INSTALLED engine.

    There is no git sha any more: the suite measures a published release, so
    `<version>+<build>` is the identity and is more precise than a branch name.
    """
    identity = _sh(
        [
            python,
            "-c",
            "import opteryx; print(opteryx.__version__); print(opteryx.__build__); "
            "print(opteryx.__file__)",
        ],
    ).splitlines()
    if len(identity) != 3:
        raise RuntimeError(
            "could not read the opteryx version — is opteryx-core installed in this "
            "interpreter? (`uv pip install opteryx-core`)"
        )
    return {
        "engine_version": identity[0],
        "engine_build": int(identity[1]),
        "engine_path": identity[2],
        "engine_isa": engine_isa(identity[2]),
        "git_sha": None,
        "git_dirty": None,
    }


# Compiled into simd_probe ONLY when opteryx-core is built with
# OPTERYX_TARGET_SVE2 (draken/simd/simd_env.cpp, under OPTERYX_SVE2_VL128_BUILD):
# it is the guard's refusal message. The engine exposes no build-target flag of
# its own, and the SVE2 wheel has the same filename as PyPI's base aarch64
# wheel, so this string is the only thing that tells the two apart on disk.
_SVE2_BUILD_MARKER = b"Artifact Registry fleet build"


def engine_isa(engine_path: str) -> str | None:
    """`sve2` for the Artifact Registry fleet build, `base` otherwise.

    None when simd_probe cannot be found at all, so a layout change upstream
    reads as unknown rather than as a confident `base`.
    """
    compiled = os.path.join(os.path.dirname(engine_path), "compiled")
    try:
        probes = [name for name in os.listdir(compiled) if name.startswith("simd_probe")
                  and name.endswith(".so")]
    except OSError:
        return None
    if not probes:
        return None
    for name in probes:
        with open(os.path.join(compiled, name), "rb") as handle:
            if _SVE2_BUILD_MARKER in handle.read():
                return "sve2"
    return "base"


def _basename(value: str) -> str:
    """GCE's metadata server answers with resource paths
    (`projects/<n>/machineTypes/n4a-standard-16`, `projects/<n>/zones/us-east1-b`);
    EC2's with bare names. Recorded as bare names either way."""
    return value.rsplit("/", 1)[-1]


def harness_identity() -> dict:
    """Which version of THIS repo produced the run.

    The box clones `main` fresh at every launch, so pushing is deploying — and
    that makes the harness the one input to a number that was not being
    recorded. It is not a minor one: this repo owns the queries, the iteration
    counts, the timeouts, the dataset bindings and the driver itself, so a
    harness change can move a number as far as an engine change can. Everything
    else is pinned and recorded — engine version, corpus hashes, allocator,
    kernel — and without this the suite could not say which of its own versions
    measured what.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    return {
        "harness_sha": _sh(["git", "rev-parse", "HEAD"], cwd=here) or None,
        "harness_dirty": bool(_sh(["git", "status", "--porcelain"], cwd=here)),
    }


def verify_corpora(data_root: str, lines: list) -> dict:
    """Verify every corpus the run will read, before any of it runs."""
    hashes = {}
    for name in sorted({line.corpus for line in lines}):
        root = os.path.join(data_root, CORPORA[name].dest)
        if not os.path.isdir(root):
            raise FileNotFoundError(
                f"corpus {name} is missing at {root}. The suite never generates "
                "corpora — they are published artifacts. Sync it and re-run."
            )
        hashes[name] = manifest.verify(root).listing_sha256
    return hashes


def flag_unstable(records: list[dict]) -> None:
    """Mark queries whose WARM spread exceeds the threshold.

    Judged on warm iterations only — cold is systematically slower (nothing is
    cached yet), not noisy, and mixing it into the same pool as warm times
    would flag every query on the cold/warm gap alone rather than on genuine
    instability. With every line now at 5 iterations (1 cold + 4 warm), the
    slowest of the 4 warm times is ALSO discounted before judging spread: one
    transient blip in an otherwise-clean set of 4 shouldn't condemn the other
    3, and this is exactly the shape a single blip takes.

    An unstable query's minimum is not a signal: the machine moved under it, so
    a change measured against it is measuring the machine.
    """
    by_query: dict[str, list[dict]] = {}
    for record in records:
        by_query.setdefault(record["query"], []).append(record)

    for rows in by_query.values():
        warm = sorted(
            r["duration_ms"]
            for r in rows
            if r["status"] == "ok" and r["duration_ms"] and r.get("cache_state") == "warm"
        )
        if len(warm) < 2:
            continue
        # The 4-warm case is what every line now produces normally; anything
        # else (a partial/killed line, a mid-run timeout eating an iteration)
        # falls back to judging whatever warm times did complete, undiscounted
        # — still cold-excluded, which is the change that matters most, even
        # when there are too few points left to also drop an outlier.
        judged = warm[:-1] if len(warm) >= 4 else warm
        lowest, highest = judged[0], judged[-1]
        if lowest > 0 and (highest - lowest) / lowest > UNSTABLE_SPREAD:
            for row in rows:
                if row["status"] == "ok" and row.get("cache_state") == "warm":
                    row["status"] = "unstable"


def run_line(line, data_root: str, out_dir: str, env: dict, run: dict, python: str):
    """Run one line in its own process and read back what it wrote."""
    raw_dir = os.path.join(out_dir, "raw")
    console_dir = os.path.join(out_dir, "console")
    os.makedirs(raw_dir, exist_ok=True)
    os.makedirs(console_dir, exist_ok=True)

    jsonl = os.path.join(raw_dir, f"{line.id}.jsonl")
    argv = [
        python,
        os.path.join(HARNESS, "bench_runner.py"),
        "--line", line.id,
        "--run", json.dumps(run),
        "--out", jsonl,
    ]

    cache_dropped = drop_page_cache()
    print(f"  ▸ {line.label}", flush=True)

    with open(os.path.join(console_dir, f"{line.id}.log"), "w") as console:
        code, reading, wall_ms = probe.probe_child(
            argv, cwd=data_root, env=env, stdout=console, stderr=subprocess.STDOUT
        )

    result = {
        "line": line.id,
        "exit_code": code,
        "wall_ms": wall_ms,
        "page_cache_dropped": cache_dropped,
        "process_peak_rss_bytes": reading.peak_rss_bytes,
    }

    records: list[dict] = []
    if os.path.exists(jsonl):
        with open(jsonl) as handle:
            records = [json.loads(entry) for entry in handle if entry.strip()]
    flag_unstable(records)

    if code != 0:
        # Reported, not raised: a partial run beats no run, and the remaining
        # lines still carry information.
        result["error"] = f"driver exited {code}; see console/{line.id}.log"
        print(f"    ✗ exit {code} — continuing with the remaining lines", flush=True)

    # Every query x iteration must leave a record. A line that exits 0 but
    # wrote fewer rows than that lost queries somewhere between the
    # coordinator and the sink, and a short line must never read as a clean
    # one — its missing rows are exactly the ones that would have moved the
    # totals.
    expected = len(load_queries(line)) * line.iterations
    result["expected_count"] = expected
    result["missing_count"] = max(0, expected - len(records))
    result["record_count"] = len(records)
    result["timeout_count"] = sum(1 for r in records if r["status"] == "timeout")
    result["error_count"] = sum(1 for r in records if r["status"] == "error")
    result["unstable_count"] = sum(1 for r in records if r["status"] == "unstable")
    # A query whose process died — OOM-killed, segfaulted, aborted. Counted
    # separately from an error (the engine raised and the process lived) and
    # from a timeout (it ran past its budget and was stopped).
    result["crashed_count"] = sum(1 for r in records if r["status"] == "crashed")

    peak = reading.peak_rss_bytes or 0
    print(
        f"    {len(records)} records  {wall_ms / 1000:.1f}s  peak {peak / 1e9:.1f}GB  "
        f"{result['timeout_count']} timeouts  {result['error_count']} errors  "
        f"{result['crashed_count']} crashed  {result['missing_count']} missing",
        flush=True,
    )
    return records, result


def calibration_total(records: list[dict]) -> float:
    """Sum of per-query minimums over the queries that ran clean."""
    best: dict[str, float] = {}
    for record in records:
        if record["status"] != "ok" or not record["duration_ms"]:
            continue
        best[record["query"]] = min(best.get(record["query"], float("inf")), record["duration_ms"])
    return sum(best.values())


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the daily Opteryx benchmark suite")
    parser.add_argument(
        "--data-root",
        required=True,
        help="directory holding testdata/ and scratch/ — datasets resolve relative to it",
    )
    parser.add_argument("--out", required=True, help="directory to write the run bundle into")
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--run-id", default=None, help="defaults to the UTC start time")
    parser.add_argument("--only", default=None, help="comma-separated line ids, for a partial run")
    parser.add_argument("--skip-calibration", action="store_true")
    parser.add_argument(
        "--require-engine-isa",
        choices=("sve2", "base"),
        default=None,
        help="refuse to run unless the installed engine is this build",
    )
    args = parser.parse_args()

    data_root = os.path.abspath(args.data_root)
    out_dir = os.path.abspath(args.out)
    os.makedirs(out_dir, exist_ok=True)

    started = datetime.datetime.now(datetime.timezone.utc)
    run_id = args.run_id or started.strftime("%Y-%m-%dT%H:%MZ")
    print(f"wrenchy bench · run {run_id}\n", flush=True)

    lines = [SUITE_BY_ID[i] for i in args.only.split(",")] if args.only else SUITE

    identity = engine_identity(args.python)
    # A box meant to measure the fleet build that got the base wheel instead
    # would produce plausible numbers for the wrong engine — the same filename
    # sits on both indexes. Stopped here, before a minute of corpus sync is spent.
    if args.require_engine_isa and identity["engine_isa"] != args.require_engine_isa:
        raise SystemExit(
            f"engine build is {identity['engine_isa'] or 'unknown'}, not "
            f"{args.require_engine_isa}: {identity['engine_path']} is the wrong wheel"
        )
    preload = resolve_preload(args.python)
    corpus_hashes = verify_corpora(data_root, lines)
    facts = probe.host_facts()

    run = {"run_id": run_id, "run_date": started.isoformat(), **identity, **harness_identity()}

    env = dict(os.environ)
    env.update(LD_PRELOAD=preload, MIMALLOC_PURGE_DELAY="100")
    env.pop("OPTERYX_DEBUG", None)

    all_records: list[dict] = []
    line_results: list[dict] = []

    for line in lines:
        records, result = run_line(line, data_root, out_dir, env, run, args.python)
        all_records.extend(records)
        line_results.append(result)

    # Closing bookend. If the two SF1 totals disagree the machine moved under
    # the run: every number in it is suspect, so it is kept and reported but
    # excluded from trend baselines.
    calibration = {"open_ms": None, "close_ms": None, "drift": None}
    opening = [r for r in all_records if r["benchmark"] == "tpch" and r["scale_factor"] == "1"]
    if opening:
        calibration["open_ms"] = calibration_total(opening)

    if not args.skip_calibration and calibration["open_ms"]:
        print("  ▸ calibration (closing bookend)", flush=True)
        closing, _ = run_line(
            SUITE_BY_ID[CALIBRATION_LINE], data_root, out_dir, env, run, args.python
        )
        calibration["close_ms"] = calibration_total(closing)
        if calibration["close_ms"]:
            calibration["drift"] = (
                abs(calibration["close_ms"] - calibration["open_ms"]) / calibration["open_ms"]
            )

    # ⛔ A RUN WITH ERRORED QUERIES IS NOT OK. The status used to look only at
    # driver exit codes, and the driver exits 0 whenever it reaches the end of
    # its query list — including when queries inside it raised. On 2026-11-18
    # thirteen clickbench iterations failed fast with a GROUP BY spill error,
    # the line exited 0, STATUS said ok, and the fast failures dragged the
    # run's average down so it read as a speed-up.
    #
    # `degraded`: every line ran to the end, but some queries errored, crashed
    # or left no record. Kept and published like any run, excluded from trend
    # baselines (report.py only baselines `ok`). Timeouts are not counted
    # here: they are a budget the suite sets, and report.py already flags an
    # ok -> timeout transition.
    failed = any(r["exit_code"] != 0 for r in line_results)
    broken = {
        key: sum(r.get(key, 0) for r in line_results)
        for key in ("error_count", "crashed_count", "missing_count")
    }
    degraded = any(broken.values())
    drifted = (calibration["drift"] or 0) > CALIBRATION_TOLERANCE
    status = (
        "failed" if failed
        else "degraded" if degraded
        else "suspect" if drifted
        else "ok"
    )

    run_manifest = {
        **run,
        "status": status,
        "finished": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "allocator_preload": preload,
        "corpus_hashes": corpus_hashes,
        "calibration": calibration,
        "lines": line_results,
        "host": facts,
        "instance_type": _basename(os.environ.get("BENCH_INSTANCE_TYPE", "")),
        "availability_zone": _basename(os.environ.get("BENCH_AZ", "")),
        "storage": os.environ.get("BENCH_STORAGE", ""),
    }

    with open(os.path.join(out_dir, "results.jsonl"), "w") as handle:
        for record in all_records:
            handle.write(json.dumps(record) + "\n")

    with open(os.path.join(out_dir, "manifest.json"), "w") as handle:
        json.dump(run_manifest, handle, indent=2, sort_keys=True, default=str)

    # STATUS last: it is what the Action polls and what the alarm watches, so it
    # must not appear before the bundle beside it is complete.
    with open(os.path.join(out_dir, "STATUS"), "w") as handle:
        handle.write(status + "\n")

    print(f"\n{status.upper()}  {len(all_records)} records  → {out_dir}", flush=True)
    if degraded:
        print(
            f"  {broken['error_count']} errors, {broken['crashed_count']} crashed, "
            f"{broken['missing_count']} missing records",
            flush=True,
        )
    if drifted:
        print(
            f"  calibration drift {calibration['drift']:.1%} exceeds "
            f"{CALIBRATION_TOLERANCE:.0%} — the machine moved during this run",
            flush=True,
        )
    return 1 if status in ("failed", "degraded") else 0


if __name__ == "__main__":
    raise SystemExit(main())

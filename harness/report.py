"""Fold a run bundle into the committed history, detect regressions, write the site data.

Deliberately compares against the JSON history committed in this repo rather
than querying opteryx.benchmarks.telemetry. The suite must not depend on the
thing it measures: the days you most want the numbers are exactly the days
something is broken, and regression detection that stops working during an
outage is not regression detection. The telemetry tables are the richer surface
for ad-hoc questions; this is the mechanism that has to keep working.

Writes:
    site/data/runs/<run_id>.json   per-query minimums for one run
    site/data/index.json           every run, newest first, with headline totals
    <bundle>/REPORT.md             the PR body
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from harness.config import (  # noqa: E402
    BASELINE_RUNS,
    IMMEDIATE_RATIO,
    REGRESSION_RATIO,
    SUITE,
)

SUITE_ORDER = {line.id: index for index, line in enumerate(SUITE)}


def line_id(record: dict) -> str:
    """The suite line a record belongs to."""
    return record["line"]


def minimums(records: list[dict]) -> dict[str, dict]:
    """Per (line, query) best time.

    The minimum across iterations, and only over iterations that ran clean: an
    `unstable` query had the machine move under it, so its minimum measures the
    machine rather than the engine and must not become a data point.
    """
    grouped: dict[str, dict[str, dict]] = defaultdict(dict)

    by_key: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for record in records:
        by_key[(line_id(record), record["query"])].append(record)

    for (line, query), rows in by_key.items():
        clean = [r for r in rows if r["status"] == "ok" and r["duration_ms"]]
        statuses = {r["status"] for r in rows}
        entry = {
            "ordinal": rows[0]["query_ordinal"],
            # `crashed` outranks the rest: the process died (OOM killer,
            # segfault), which is a different fact from the engine raising and
            # must not be reported as an ordinary error.
            "status": (
                "ok"
                if clean and statuses <= {"ok"}
                else ("crashed" if "crashed" in statuses else
                      "timeout" if "timeout" in statuses else
                      "unstable" if "unstable" in statuses else "error")
            ),
            "min_ms": min(r["duration_ms"] for r in clean) if clean else None,
            "row_count": next((r["row_count"] for r in rows if r["row_count"] is not None), None),
            "column_count": next(
                (r["column_count"] for r in rows if r["column_count"] is not None), None
            ),
            "peak_rss_bytes": max(
                (r["peak_rss_bytes"] for r in rows if r["peak_rss_bytes"]), default=None
            ),
            "cpu_efficiency": max(
                (r["cpu_efficiency"] for r in rows if r["cpu_efficiency"]), default=None
            ),
        }
        grouped[line][query] = entry

    return grouped


def load_history(site_data: str) -> list[dict]:
    """Committed run summaries, oldest first."""
    runs_dir = os.path.join(site_data, "runs")
    if not os.path.isdir(runs_dir):
        return []
    history = []
    for name in sorted(os.listdir(runs_dir)):
        if name.endswith(".json"):
            with open(os.path.join(runs_dir, name)) as handle:
                history.append(json.load(handle))
    return sorted(history, key=lambda run: run["run_date"])


def platform(run: dict) -> tuple[str, str]:
    """The machine and engine build a number was measured on.

    Runs from before `engine_isa` was recorded are all the PyPI wheel, which is
    the base build.
    """
    return (run.get("instance_type") or "", run.get("engine_isa") or "base")


def baseline_runs(current: dict, history: list[dict]) -> list[dict]:
    """The trailing runs this one is compared against.

    Only non-suspect runs, only runs whose corpus hashes match — a corpus
    rebuild moves every number in a line, and reporting that as 113
    simultaneous regressions is noise, not signal — and only runs on the same
    platform. The corpus hashes do NOT move when the machine does (the move to
    GCP copied the corpora byte for byte), so without the platform check the
    first runs on new hardware were judged against the old machine's history.
    """
    return [
        run
        for run in history
        if run.get("status") == "ok"
        and run.get("corpus_hashes") == current.get("corpus_hashes")
        and platform(run) == platform(current)
    ][-BASELINE_RUNS:]


def detect(current: dict, history: list[dict]) -> list[dict]:
    """Compare this run's minimums against the trailing baseline."""
    usable = baseline_runs(current, history)

    findings: list[dict] = []

    for line, queries in current["lines"].items():
        for query, entry in queries.items():
            previous = [
                run["lines"][line][query]
                for run in usable
                if line in run["lines"] and query in run["lines"][line]
            ]

            # Status transitions need no statistics and are the signal that
            # matters most — report them on the first occurrence.
            was_ok = [p for p in previous if p["status"] == "ok"]
            if entry["status"] in ("error", "timeout", "crashed") and was_ok:
                findings.append(
                    {
                        "kind": "failure",
                        "line": line,
                        "query": query,
                        "detail": f"status ok → {entry['status']}",
                    }
                )
                continue

            # An error or crash with no clean history to transition FROM — a
            # new query, or one failing since before the baseline window — is
            # still a failure. Without this it was silent on every run.
            if entry["status"] in ("error", "crashed"):
                findings.append(
                    {
                        "kind": "failure",
                        "line": line,
                        "query": query,
                        "detail": f"status {entry['status']} (no clean baseline)",
                    }
                )
                continue

            if entry["status"] != "ok" or entry["min_ms"] is None:
                continue

            baseline_times = [p["min_ms"] for p in was_ok if p["min_ms"]]
            if len(baseline_times) < 2:
                continue

            baseline = statistics.median(baseline_times)
            ratio = entry["min_ms"] / baseline

            if ratio >= IMMEDIATE_RATIO:
                findings.append(
                    {
                        "kind": "regression",
                        "line": line,
                        "query": query,
                        "detail": f"{entry['min_ms']:.0f}ms vs {baseline:.0f}ms baseline",
                        "ratio": ratio,
                    }
                )
            elif ratio >= REGRESSION_RATIO:
                # Needs two consecutive runs. A single point over the softer
                # threshold is inside shared-tenancy noise on this instance
                # class, and alerting on it trains people to ignore the channel.
                prior = previous[-1]["min_ms"] if previous and previous[-1]["min_ms"] else None
                if prior and prior / baseline >= REGRESSION_RATIO:
                    findings.append(
                        {
                            "kind": "regression",
                            "line": line,
                            "query": query,
                            "detail": f"{entry['min_ms']:.0f}ms vs {baseline:.0f}ms baseline (2 runs)",
                            "ratio": ratio,
                        }
                    )

    return sorted(findings, key=lambda f: (-f.get("ratio", 99), f["line"], f["query"]))


# AWS's own name for the silicon in each Graviton generation. lscpu only knows
# the Arm core (Neoverse-V2), which is not what the instance is sold as.
GRAVITON = {"6": "AWS Graviton2", "7": "AWS Graviton3", "8": "AWS Graviton4"}


# Google's name for the silicon in its Arm machine families, for the same
# reason: lscpu says Neoverse-N3 (n4a) or Neoverse-V2 (c4a), not Axion.
GCE_ARM = {"c4a": "Google Axion", "n4a": "Google Axion", "t2a": "Ampere Altra"}


# GiB of memory per vCPU in AWS's compute / general / memory-optimised classes.
MEMORY_PER_VCPU = {"c": 2, "m": 4, "r": 8}

# GiB per vCPU in GCE's predefined shapes. Exact for the Arm families above;
# GCE's x86 families vary per generation, so they are not derived.
GCE_MEMORY_PER_VCPU = {"highcpu": 2, "standard": 4, "highmem": 8}


def is_gce(instance_type: str) -> bool:
    """GCE names are <family>-<shape>-<vcpus> (n4a-standard-16); EC2's are
    <family>.<size> (c8g.4xlarge)."""
    return "-" in instance_type and "." not in instance_type


def catalogue_spec(instance_type: str) -> tuple[int | None, int | None]:
    """(vCPUs, GiB) as the cloud sells the instance, derived from its name.

    Measured MemTotal is always a little under the sold figure (the kernel
    keeps some), so the site quotes the catalogue number people recognise.
    """
    if is_gce(instance_type):
        family, _, rest = instance_type.partition("-")
        shape, _, count = rest.rpartition("-")
        if not count.isdigit():
            return None, None
        vcpus = int(count)
        ratio = GCE_MEMORY_PER_VCPU.get(shape) if family in GCE_ARM else None
        return vcpus, (vcpus * ratio if ratio else None)

    family, _, size = instance_type.partition(".")
    if size == "large":
        vcpus = 2
    elif size == "xlarge":
        vcpus = 4
    elif size.endswith("xlarge") and size[: -len("xlarge")].isdigit():
        vcpus = 4 * int(size[: -len("xlarge")])
    else:
        return None, None
    ratio = MEMORY_PER_VCPU.get(family[:1])
    return vcpus, (vcpus * ratio if ratio else None)


def processor_and_arch(instance_type: str) -> tuple[str | None, str | None]:
    """The marketed processor name and the architecture, where the name says."""
    if is_gce(instance_type):
        processor = GCE_ARM.get(instance_type.split("-")[0])
        return processor, ("arm64" if processor else None)
    family = instance_type.split(".")[0]
    # Graviton families are <class><generation>g[d|n|e...], e.g. c8g, m7gd.
    if len(family) >= 3 and family[1].isdigit() and family[2] == "g":
        return GRAVITON.get(family[1]), "arm64"
    return None, ("x86_64" if family else None)


def host_spec(run: dict) -> dict:
    """The box the run measured on, as the site shows it."""
    host = run.get("host") or {}
    instance_type = run.get("instance_type") or ""
    cpu = host.get("cpu_model")
    if cpu and cpu.startswith("0x"):
        cpu = None  # arm64 /proc/cpuinfo's implementer code, not a name
    processor, arch = processor_and_arch(instance_type)
    if processor:
        cpu = f"{processor} ({cpu})" if cpu else processor
    vcpus, memory_gib = catalogue_spec(instance_type)
    return {
        "instance_type": instance_type or None,
        "availability_zone": run.get("availability_zone") or None,
        "arch": arch,
        "cpu_model": cpu,
        "cpu_count": host.get("cpu_count") or vcpus,
        "memory_gib": memory_gib,
        "mem_total_bytes": host.get("mem_total_bytes"),
    }


def summarise(run: dict, current: dict) -> dict:
    """The compact per-run object the site reads."""
    totals = {}
    for line, queries in current["lines"].items():
        clean = [entry["min_ms"] for entry in queries.values() if entry["min_ms"]]
        totals[line] = {
            "sum_min_ms": sum(clean),
            "queries": len(queries),
            "ok": sum(1 for entry in queries.values() if entry["status"] == "ok"),
            "timeout": sum(1 for entry in queries.values() if entry["status"] == "timeout"),
            "error": sum(1 for entry in queries.values() if entry["status"] == "error"),
            "crashed": sum(1 for entry in queries.values() if entry["status"] == "crashed"),
            "unstable": sum(1 for entry in queries.values() if entry["status"] == "unstable"),
            "peak_rss_bytes": max(
                (entry["peak_rss_bytes"] for entry in queries.values() if entry["peak_rss_bytes"]),
                default=None,
            ),
        }

    return {
        "run_id": run["run_id"],
        "run_date": run["run_date"],
        "status": run.get("status"),
        "engine_version": run.get("engine_version"),
        "engine_build": run.get("engine_build"),
        "engine_isa": run.get("engine_isa"),
        "git_sha": run.get("git_sha"),
        "instance_type": run.get("instance_type"),
        "host": host_spec(run),
        "corpus_hashes": run.get("corpus_hashes"),
        "calibration": run.get("calibration"),
        "totals": totals,
        "lines": current["lines"],
    }


def render_markdown(summary: dict, findings: list[dict], baseline_count: int) -> str:
    isa = summary.get("engine_isa")
    out = [
        f"# Daily bench · {summary['run_id']}",
        "",
        (
            f"**{summary['status'].upper()}** · "
            f"opteryx {summary['engine_version']}+{summary['engine_build']}"
            f"{f' ({isa} build)' if isa else ''} · "
            f"`{(summary.get('git_sha') or '')[:8]}` · {summary.get('instance_type') or 'unknown host'}"
        ),
        "",
    ]

    # Fewer than two baseline runs means no regression can be reported at all
    # (detect() needs two). Said out loud so a quiet report on new hardware is
    # not read as a clean one.
    if baseline_count < 2:
        out += [
            (
                f"Baseline: {baseline_count} comparable run(s) on this platform and corpus — "
                "regressions are not checked until there are two."
            ),
            "",
        ]

    drift = (summary.get("calibration") or {}).get("drift")
    if drift is not None:
        note = " — machine moved during the run, excluded from baselines" if drift > 0.10 else ""
        out += [f"Calibration drift: {drift:.1%}{note}", ""]

    out += [
        "| Line | Σ min | queries | ok | timeout | error | crashed | peak RSS |",
        "|---|--:|--:|--:|--:|--:|--:|--:|",
    ]
    for line in sorted(summary["totals"], key=lambda x: SUITE_ORDER.get(x, 99)):
        total = summary["totals"][line]
        peak = total["peak_rss_bytes"]
        out.append(
            f"| {line} | {total['sum_min_ms'] / 1000:.2f}s | {total['queries']} | "
            f"{total['ok']} | {total['timeout']} | {total['error']} | "
            f"{total.get('crashed', 0)} | "
            f"{f'{peak / 1e9:.1f} GB' if peak else '—'} |"
        )

    out += ["", "## Findings", ""]
    if not findings:
        out.append("None — no status transitions and nothing over threshold.")
    else:
        for finding in findings:
            marker = "🔴" if finding["kind"] == "failure" else "🟠"
            out.append(f"- {marker} **{finding['line']} / {finding['query']}** — {finding['detail']}")

    return "\n".join(out) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Report on a run bundle")
    parser.add_argument("--bundle", required=True)
    parser.add_argument("--site-data", default="site/data")
    args = parser.parse_args()

    with open(os.path.join(args.bundle, "manifest.json")) as handle:
        run = json.load(handle)
    with open(os.path.join(args.bundle, "results.jsonl")) as handle:
        records = [json.loads(line) for line in handle if line.strip()]

    current = {
        "lines": minimums(records),
        "corpus_hashes": run.get("corpus_hashes"),
        "instance_type": run.get("instance_type"),
        "engine_isa": run.get("engine_isa"),
    }
    history = load_history(args.site_data)
    findings = detect(current, history)
    baseline_count = len(baseline_runs(current, history))
    if run.get("status") in ("failed", "degraded"):
        # The run itself says it is not clean; that must reach the issue
        # step even if no single query crossed a threshold.
        broken = {
            key: sum(line.get(key, 0) for line in run.get("lines", []))
            for key in ("error_count", "crashed_count", "missing_count")
        }
        findings.insert(
            0,
            {
                "kind": "failure",
                "line": "run",
                "query": "status",
                "detail": (
                    f"run status {run['status']}: {broken['error_count']} errors, "
                    f"{broken['crashed_count']} crashed, {broken['missing_count']} missing"
                ),
            },
        )
    summary = summarise(run, current)

    os.makedirs(os.path.join(args.site_data, "runs"), exist_ok=True)
    slug = summary["run_id"].replace(":", "").replace("-", "")
    with open(os.path.join(args.site_data, "runs", f"{slug}.json"), "w") as handle:
        json.dump(summary, handle, indent=1, sort_keys=True)

    index = [
        {
            key: run_summary.get(key)
            for key in (
                "run_id", "run_date", "status", "engine_version", "engine_build", "engine_isa",
                "host", "totals",
            )
        }
        for run_summary in load_history(args.site_data)
    ]
    index.sort(key=lambda entry: entry["run_date"], reverse=True)
    with open(os.path.join(args.site_data, "index.json"), "w") as handle:
        json.dump(index, handle, indent=1)

    report = render_markdown(summary, findings, baseline_count)
    with open(os.path.join(args.bundle, "REPORT.md"), "w") as handle:
        handle.write(report)
    print(report)

    # Exit code drives the workflow's alert step: a failure is worth waking
    # someone for, a soft regression is worth a PR comment.
    return 2 if any(f["kind"] == "failure" for f in findings) else (1 if findings else 0)


if __name__ == "__main__":
    raise SystemExit(main())

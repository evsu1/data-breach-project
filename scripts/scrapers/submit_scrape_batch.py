#!/usr/bin/env python3
"""Submit bounded, resumable Longleaf scraping jobs."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shlex
import subprocess

from notice_scrape.config import DATA_ROOT, SOURCES


REPO = Path(__file__).resolve().parents[2]


def submit(args):
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    run_dir = args.data_root.resolve() / ".scrape_batch" / run_id
    if not args.dry_run:
        run_dir.mkdir(parents=True, exist_ok=False)
    print(f"Batch log directory: {run_dir}")
    failed = False
    for state in args.states:
        code = SOURCES[state][0].lower()
        state_dir = run_dir / "smoke" / state if args.smoke_test else args.data_root.resolve() / state
        prior = ""
        count = 1 if args.smoke_test else args.jobs_per_state
        for step in range(1, count + 1):
            log = run_dir / f"{code}_{step:02d}_%j.out"
            dependency = ["singleton"]
            if prior:
                dependency.append(f"afterany:{prior}")
            command = [
                "sbatch", "--parsable", f"--chdir={REPO}", f"--output={log}",
                f"--dependency={','.join(dependency)}",
            ]
            if args.smoke_test:
                command.append("--time=00:30:00")
            command += [str(REPO / "sbatch" / f"scrape_notices_{code}.sl"),
                        "--output-dir", str(state_dir)]
            if args.smoke_test:
                command += ["--limit", "5"]
            if step == 1 and args.refresh:
                command.append("--refresh")
            if step == 1 and args.retry_failed:
                command.append("--retry-failed")
            if args.dry_run:
                print(shlex.join(command))
                prior = f"<{code}-job-{step}>"
                continue
            try:
                output = subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()
                prior = output.split(";", 1)[0]
                if not re.fullmatch(r"[0-9]+", prior):
                    raise ValueError(f"Unrecognized sbatch response: {output!r}")
            except (OSError, subprocess.CalledProcessError, ValueError) as error:
                message = getattr(error, "stderr", None) or str(error)
                print(f"{state} submission {step} failed: {message.strip()}")
                failed = True
                break
            entry = {
                "state": state, "step": step, "job_id": prior,
                "log": str(log).replace("%j", prior), "output_dir": str(state_dir),
            }
            with (run_dir / "jobs.jsonl").open("a", encoding="utf-8") as file:
                file.write(json.dumps(entry) + "\n")
            print(f"{state} job {step}/{count}: {prior} ({entry['log']})")
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--states", default=",".join(SOURCES), help="Comma-separated state names")
    parser.add_argument("--data-root", type=Path, default=DATA_ROOT)
    parser.add_argument("--jobs-per-state", type=int, default=3)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--smoke-test", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--refresh", action="store_true")
    mode.add_argument("--retry-failed", action="store_true")
    args = parser.parse_args()
    args.states = list(dict.fromkeys(state.strip() for state in args.states.split(",")))
    if invalid := set(args.states) - SOURCES.keys():
        parser.error(f"unknown states: {', '.join(sorted(invalid))}")
    if args.jobs_per_state < 1:
        parser.error("--jobs-per-state must be positive")
    if args.smoke_test and (args.refresh or args.retry_failed):
        parser.error("--smoke-test always creates a fresh isolated run")
    return submit(args)


if __name__ == "__main__":
    raise SystemExit(main())

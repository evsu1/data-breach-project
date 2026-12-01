#!/usr/bin/env python3
"""Queue the post-scrape notice pipeline from a Longleaf login node."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import getpass
import json
from pathlib import Path
import re
import shlex
import subprocess

from notice_pipeline.storage import DEFAULT_DATA_ROOT, MODELS, REPO, STATES, read_json, settings_key, write_json


def run_command(arguments):
    return subprocess.run(arguments, check=True, capture_output=True, text=True).stdout


def reject_active_jobs(journal):
    if not journal.is_file():
        return
    previous = {json.loads(line)["job_id"] for line in journal.read_text(encoding="utf-8").splitlines()}
    active = set(run_command(["squeue", "--noheader", "--user", getpass.getuser(), "--format=%A"]).split())
    if active & previous:
        raise ValueError(f"Run still has queued jobs: {', '.join(sorted(active & previous))}")


def submit(config, manifest, gpu_hours, passes, dry_run, retry_failed):
    journal = manifest.with_name("jobs.jsonl")
    session = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    logs = manifest.parent / "logs" / session
    if not dry_run:
        logs.mkdir(parents=True, exist_ok=False)
    sequence = 0

    def schedule(state, stage, dependencies=(), model=None, retry=False):
        nonlocal sequence
        sequence += 1
        gpu = stage == "model-pass"
        log = logs / f"{state}_{model or 'cpu'}_{stage}_{sequence:03d}_%j.out"
        command = ["sbatch", "--parsable", f"--chdir={REPO}", f"--output={log}"]
        if gpu:
            hours = 1 if config["smoke_test"] else gpu_hours
            days, remainder = divmod(hours, 24)
            command.extend([f"--time={days}-{remainder:02d}:00:00", "--job-name=notice_pipeline_gpu"])
        if dependencies:
            command.append(f"--dependency={','.join(dependencies)}")
        command.extend([
            "--kill-on-invalid-dep=yes",
            str(REPO / "sbatch" / ("notice_pipeline_gpu.sl" if gpu else "notice_pipeline_cpu.sl")),
            stage, "--config", str(manifest), "--state", state,
        ])
        if model:
            command.extend(["--model", model])
        if retry:
            command.append("--retry-failed")
        if stage == "report":
            command.extend(["--submission-id", session])
        if dry_run:
            print(shlex.join(command))
            return f"<job-{sequence}>"
        output = run_command(command).strip()
        job_id = output.split(";", 1)[0]
        if not re.fullmatch(r"\d+", job_id):
            raise ValueError(f"Unexpected sbatch response: {output!r}")
        entry = {
            "session": session, "state": state, "stage": stage, "model": model,
            "job_id": job_id, "log": str(log).replace("%j", job_id),
        }
        with journal.open("a", encoding="utf-8") as file:
            file.write(json.dumps(entry) + "\n")
        print(f"{state} / {model or 'cpu'} / {stage}  {job_id}  {entry['log']}")
        return job_id

    count = 1 if config["smoke_test"] else passes
    for state in config["states"]:
        jobs = []
        try:
            ready = schedule(state, "prepare", retry=retry_failed)
            jobs.append(ready)
            for model in config["models"]:
                previous = ""
                for _ in range(count):
                    dependencies = ["singleton", f"afterok:{ready}"]
                    if previous:
                        dependencies.append(f"afterany:{previous}")
                    previous = schedule(state, "model-pass", dependencies, model, retry_failed)
                    jobs.append(previous)
        except (ValueError, OSError, subprocess.CalledProcessError) as error:
            print(f"Submission stopped for {state}. Queued jobs are recorded in {journal}.")
            if jobs:
                schedule(state, "report", [f"afterany:{':'.join(jobs)}"])
            raise error
        schedule(state, "report", [f"afterany:{':'.join(jobs)}"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--states", help="all or a comma-separated list of state names")
    parser.add_argument("--models", choices=("both", *MODELS))
    parser.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    parser.add_argument("--gpu-hours", type=int, default=48)
    parser.add_argument("--gpu-passes", type=int, default=2)
    parser.add_argument("--allow-partial", action="store_true")
    parser.add_argument("--smoke-test", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--resume", metavar="RUN_ID")
    parser.add_argument("--retry-failed", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.gpu_hours <= 72 or args.gpu_passes < 1:
        parser.error("GPU hours must be 1-72 and GPU passes must be positive")
    if args.retry_failed and not args.resume:
        parser.error("--retry-failed requires --resume")
    root = args.data_root.resolve()
    run_id = args.resume or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    if not re.fullmatch(r"[0-9]{8}T[0-9]{12}Z", run_id):
        parser.error("Use the run ID printed by the launcher")
    manifest = root / "processed2" / ".notice_pipeline" / run_id / "run.json"
    if args.resume:
        if args.states or args.models or args.smoke_test or args.allow_partial:
            parser.error("Resume uses the original states, models, scrape policy, and smoke settings")
        config = read_json(manifest)
        if not config:
            parser.error(f"Unknown run ID at {manifest}")
        if config["settings_key"] != settings_key():
            parser.error("Settings differ from the original run. Restore its settings or start a new run.")
    else:
        if not args.states or not args.models:
            parser.error("Choose --states and --models for a new run")
        states = list(STATES) if args.states == "all" else list(dict.fromkeys(args.states.split(",")))
        if set(states) - STATES.keys():
            parser.error(f"Unknown states: {', '.join(sorted(set(states) - STATES.keys()))}")
        config = {
            "run_id": run_id, "states": states, "models": list(MODELS) if args.models == "both" else [args.models],
            "data_root": str(root), "smoke_test": args.smoke_test, "allow_partial": args.allow_partial,
            "settings_key": settings_key(),
        }
        if not args.dry_run:
            manifest.parent.mkdir(parents=True, exist_ok=False)
            write_json(manifest, config)
    print(f"Run ID: {run_id}")
    print(f"Run config: {manifest}")
    try:
        if args.dry_run:
            submit(config, manifest, args.gpu_hours, args.gpu_passes, True, args.retry_failed)
        else:
            import fcntl

            with manifest.with_suffix(".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                reject_active_jobs(manifest.with_name("jobs.jsonl"))
                submit(config, manifest, args.gpu_hours, args.gpu_passes, False, args.retry_failed)
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        parser.exit(1, (getattr(error, "stderr", None) or str(error)).strip() + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

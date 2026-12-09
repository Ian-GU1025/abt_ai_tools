"""Schedule independent Coder Eval invocations and retain every attempt."""

import concurrent.futures
import contextlib
import difflib
import os
import random
import shutil
import signal
import sqlite3
import subprocess
import sys
from pathlib import Path

from .manifest import digest, read, safe_path, verify, write


def database(root):
    db = sqlite3.connect(root / "registry.sqlite", timeout=30)
    db.row_factory = sqlite3.Row
    return db


def register(root, study):
    with database(root) as db:
        db.executescript("""
          CREATE TABLE runs(task TEXT, replicate INTEGER, arm TEXT, status TEXT DEFAULT 'queued',
              attempt INTEGER DEFAULT 0, result TEXT, PRIMARY KEY(task, replicate, arm));
          CREATE TABLE reviews(task TEXT, replicate INTEGER, swapped INTEGER, choice TEXT,
              reason TEXT, reviewer TEXT, submitted TEXT, PRIMARY KEY(task, replicate));
        """)
        rng = random.SystemRandom()
        for task in study["tasks"]:
            for n in range(1, study["repeats"] + 1):
                db.execute("INSERT INTO reviews(task,replicate,swapped) VALUES(?,?,?)", (task, n, rng.randrange(2)))
                db.executemany(
                    "INSERT INTO runs(task,replicate,arm) VALUES(?,?,?)",
                    [(task, n, arm) for arm in ("baseline", "treatment")],
                )


def file_map(tree):
    return {
        p.relative_to(tree).as_posix(): p
        for p in tree.rglob("*")
        if p.is_file()
        and not p.is_symlink()
        and ".git" not in p.relative_to(tree).parts
        and p.resolve().is_relative_to(tree.resolve())
    }


def artifact_diff(before, after):
    left, right = file_map(before), file_map(after)
    for name in sorted(left.keys() | right.keys()):
        a, b = left.get(name), right.get(name)
        if a and b and digest(a) == digest(b):
            continue
        if any(p and p.stat().st_size > 512_000 for p in (a, b)):
            yield f"Large file changed: {name}\n"
            continue
        try:
            lines = [p.read_text(encoding="utf8").splitlines(keepends=True) if p else [] for p in (a, b)]
            yield from difflib.unified_diff(*lines, f"a/{name}", f"b/{name}")
        except UnicodeDecodeError:
            yield f"Binary file changed: {name}\n"


def one(root, study, job):
    task, n, arm = job
    with database(root) as db:
        claim = db.execute(
            "UPDATE runs SET status='running', attempt=attempt+1, result=NULL "
            "WHERE task=? AND replicate=? AND arm=? AND status='queued' RETURNING attempt",
            job,
        ).fetchone()
        if claim is None:
            return
        attempt = claim[0]
    folder = root / "runs" / task / str(n) / arm / str(attempt)
    folder.mkdir(parents=True)
    status, result = "error", {}
    try:
        executable = shutil.which("coder-eval", path=str(Path(sys.executable).parent)) or shutil.which("coder-eval")
        command = [
            executable or "coder-eval",
            "run",
            str(root / arm / f"{task}.yaml"),
            "--run-dir",
            str(folder / "engine"),
            "--format",
            "harbor",
        ]
        with (
            (folder / "runner.log").open("wb") as log,
            subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, start_new_session=os.name != "nt") as proc,
        ):
            while proc.poll() is None:
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    with database(root) as db:
                        state = db.execute(
                            "SELECT status FROM runs WHERE task=? AND replicate=? AND arm=?", job
                        ).fetchone()[0]
                    if state == "cancel_requested":
                        if os.name == "nt":
                            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
                        else:
                            os.killpg(proc.pid, signal.SIGINT)
                            try:
                                proc.wait(timeout=15)
                            except subprocess.TimeoutExpired:
                                os.killpg(proc.pid, signal.SIGKILL)
                        raise InterruptedError("Cancelled by operator") from None
        outputs = list((folder / "engine").glob("*/*/*/task.json"))
        if len(outputs) != 1:
            raise RuntimeError(f"Expected one task result, got {len(outputs)} (exit {proc.returncode})")
        raw = read(outputs[0])
        workspace = outputs[0].parent / "artifacts" / task
        summary_file = folder / "engine" / "run.json"
        summary_rows = read(summary_file).get("task_results", []) if summary_file.is_file() else []
        summary = summary_rows[0] if len(summary_rows) == 1 else {}
        final = raw["final_status"]
        result = {
            "verdict": final,
            "score": raw.get("weighted_score"),
            "success": int(final == "SUCCESS"),
            "tokens": summary.get("total_tokens"),
            "cost": summary.get("total_cost_usd"),
            "cost_complete": summary.get("cost_complete"),
            "seconds": raw.get("duration_seconds"),
            "turns": raw.get("total_assistant_turns"),
            "evidence": str(outputs[0].relative_to(root)),
            "error": raw.get("error_message"),
        }
        status = {"ERROR": "error", "BUILD_FAILED": "error", "TIMEOUT": "timeout"}.get(final, "finished")
        item = study["tasks"][task]
        if workspace.is_dir():
            deliverable = safe_path(workspace, item["artifact"])
            if deliverable.is_file() and not deliverable.is_symlink():
                with deliverable.open("rb") as stream:
                    excerpt = stream.read(256_001)
                (folder / "review.txt").write_text(
                    excerpt[:256_000].decode("utf8", "replace") + ("\n[truncated]" if len(excerpt) > 256_000 else ""),
                    encoding="utf8",
                )
            with (folder / "changes.diff").open("w", encoding="utf8") as stream:
                stream.writelines(artifact_diff(root / arm / "input", workspace))
        result["trigger"] = "unknown"
        for state in ("not_loaded", "loaded", "triggered"):
            relative = item.get("probes", {}).get(state)
            if relative is None:
                continue
            # A probe is an explicit runtime marker emitted by the configured hook/tool.
            if safe_path(root / arm / "input", relative).exists():
                raise ValueError(f"Probe marker already present before execution: {relative}")
            if safe_path(workspace, relative).is_file():
                result["trigger"] = state
    except InterruptedError as error:
        status = "cancelled"
        result["error"] = str(error)
    except Exception as error:
        status = "error"
        result["error"] = str(error)
    write(folder / "result.json", result)
    with database(root) as db:
        db.execute(
            "UPDATE runs SET status=?,result=? WHERE task=? AND replicate=? AND arm=?",
            (status, str((folder / "result.json").relative_to(root)), *job),
        )


@contextlib.contextmanager
def exclusive(root):
    with (root / "scheduler.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def execute(root, workers):
    with exclusive(root):
        study = verify(root)
        with database(root) as db:
            db.execute("UPDATE runs SET status='queued' WHERE status!='finished'")
            rows = db.execute(
                "SELECT task,replicate,arm FROM runs WHERE status!='finished' ORDER BY task,replicate"
            ).fetchall()
        rng = random.Random(study["seed"])
        pairs = {}
        for row in rows:
            pairs.setdefault((row[0], row[1]), []).append(tuple(row))
        jobs = []
        for pair in pairs.values():
            rng.shuffle(pair)
            jobs.extend(pair)
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            for _ in pool.map(lambda job: one(root, study, job), jobs):
                pass

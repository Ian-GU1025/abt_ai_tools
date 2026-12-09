"""Freeze an ABT study before scheduling any work."""

import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import warnings
from importlib.metadata import version
from pathlib import Path

import yaml

from coder_eval.models.tasks import UnknownTaskFieldWarning
from coder_eval.orchestration.experiment import _find_default_experiment, load_experiment, resolve_task_for_variant
from coder_eval.orchestration.task_loader import load_task


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf8")


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def merge(base, changes):
    result = copy.deepcopy(base)
    for key, value in changes.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def differences(left, right, prefix=""):
    if isinstance(left, dict) and isinstance(right, dict):
        rows = []
        for key in sorted(left.keys() | right.keys()):
            path = f"{prefix}/{key}"
            if key in left and key in right:
                rows.extend(differences(left[key], right[key], path))
            else:
                rows.append(
                    {
                        "path": path,
                        "baseline": left.get(key),
                        "treatment": right.get(key),
                        "change": "added" if key in right else "removed",
                    }
                )
        return rows
    return [] if left == right else [{"path": prefix, "baseline": left, "treatment": right}]


def safe_path(root, relative):
    target = Path(relative)
    if target.is_absolute() or ".." in target.parts or ".git" in target.parts:
        raise ValueError(f"Invalid workspace path: {relative}")
    path = root / target
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"Path escapes workspace: {relative}")
    return path


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inventory(root):
    return {p.relative_to(root).as_posix(): digest(p) for p in sorted(root.rglob("*")) if p.is_file()}


def seal(root):
    write(
        root / "checksums.json",
        {
            p.relative_to(root).as_posix(): digest(p)
            for p in [root / "snapshot.json", root / "manifest.json", *root.glob("*/*.yaml")]
        },
    )


def verify(root):
    study = read(root / "snapshot.json")
    for relative, signature in read(root / "checksums.json").items():
        if digest(root / relative) != signature:
            raise ValueError(f"Frozen input changed: {relative}")
    engine = {"version": version("coder-eval"), "defaults_sha256": digest(_find_default_experiment())}
    if study.get("engine", engine) != engine:
        raise ValueError("Coder Eval version or installed defaults changed since preparation")
    for arm, data in study["arms"].items():
        if inventory(root / arm / "input") != data["files"]:
            raise ValueError(f"Frozen workspace changed: {arm}")
        if inventory(root / arm / "resources") != data.get("resources", {}):
            raise ValueError(f"Frozen task resources changed: {arm}")
    return study


def relocate(value, old, new):
    if isinstance(value, dict):
        return {key: relocate(item, old, new) for key, item in value.items()}
    if isinstance(value, list):
        return [relocate(item, old, new) for item in value]
    if isinstance(value, str) and value.startswith(str(old) + os.sep):
        return str(new / Path(value).relative_to(old))
    return value


def replay(source, root):
    study = verify(source)
    if root.is_relative_to(source):
        raise ValueError("Choose a replay directory outside the frozen study")
    root.mkdir(parents=True)
    for arm in study["arms"]:
        shutil.copytree(source / arm, root / arm)
        for task in (root / arm).glob("*.yaml"):
            data = yaml.safe_load(task.read_text(encoding="utf8"))
            task.write_text(yaml.safe_dump(relocate(data, source, root), allow_unicode=True), encoding="utf8")
    shutil.copy2(source / "manifest.json", root / "manifest.json")
    write(root / "snapshot.json", study)
    seal(root)
    return study


def checkout(source, revision, target):
    sha = subprocess.check_output(
        ["git", "-C", source, "rev-parse", "--verify", "--end-of-options", revision + "^{commit}"], text=True
    ).strip()
    with tempfile.TemporaryFile() as stream:
        subprocess.run(["git", "-C", source, "archive", "--format=tar", sha], stdout=stream, check=True)
        stream.seek(0)
        with tarfile.open(fileobj=stream) as archive:
            members = archive.getmembers()
            if any(not (m.isfile() or m.isdir()) for m in members):
                raise ValueError("Repository snapshot contains unsupported links or special files")
            archive.extractall(target, members=members, filter="data")
    return sha


def overlay(source, dest):
    if source.is_symlink():
        raise ValueError(f"Bundle uses a symbolic link: {source}")
    if source.is_dir():
        dest.mkdir(parents=True, exist_ok=True)
        for child in source.iterdir():
            if child.name == ".git":
                raise ValueError("Use repositories for git snapshots")
            overlay(child, dest / child.name)
    else:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, dest)


def freeze_task_sources(task, base, bucket):
    """Materialize external files used by the upstream loader before relocating its YAML."""
    for section, key in ((task, "initial_prompt"), (task.get("agent", {}), "system_prompt")):
        reference = section.pop(key + "_file", None)
        if reference:
            section[key] = (base / reference).read_text(encoding="utf8")
    paths = []
    for plugin in task.get("agent", {}).get("plugins") or []:
        paths.append((plugin, "path"))
    if task.get("reference"):
        paths.append((task["reference"], "directory"))
    for i, (mapping, key) in enumerate(paths):
        source = (base / mapping[key]).resolve()
        target = bucket / str(i)
        if target.is_relative_to(source):
            raise ValueError(f"Run directory is inside input {source}")
        overlay(source, target)
        mapping[key] = str(target)
    dataset = task.get("dataset")
    if dataset and dataset.get("paths"):
        frozen = []
        for i, reference in enumerate(dataset["paths"]):
            source = (base / reference).resolve()
            target = bucket / "datasets" / f"{i}.jsonl"
            if not source.is_file():
                raise ValueError(f"Dataset input is missing: {source}")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            frozen.append(str(target))
        dataset["paths"] = frozen


def prepare(manifest: Path, root: Path):
    config = yaml.safe_load(manifest.read_text(encoding="utf8"))
    if not config.get("tasks") or type(config.get("repeats", 1)) is not int or config.get("repeats", 1) < 1:
        raise ValueError("A study needs tasks and a positive number of repeats")
    root.mkdir(parents=True)
    write(root / "manifest.json", config)
    arms = {}
    defaults = load_experiment(_find_default_experiment())
    baseline = config.get("baseline", {})
    for arm, settings in [("baseline", baseline), ("treatment", merge(baseline, config["change_bundle"]))]:
        tree = root / arm / "input"
        tree.mkdir(parents=True)
        commits = {}
        for mount, repo in settings.get("repositories", {}).items():
            commits[mount] = checkout(manifest.parent / repo["path"], repo["commit"], safe_path(tree, mount))
        for target, source in settings.get("files", {}).items():
            destination = safe_path(tree, target)
            if source is None:
                if destination.is_dir():
                    shutil.rmtree(destination)
                else:
                    destination.unlink(missing_ok=True)
            else:
                location = (manifest.parent / source).resolve()
                if tree.is_relative_to(location):
                    raise ValueError("Bundle source contains the run directory")
                overlay(location, destination)
        arms[arm] = {
            "commits": commits,
            "files": inventory(tree),
            "config": settings.get("config", {}),
            "version": settings.get("version"),
            "tasks": {},
        }
        for item in config["tasks"]:
            raw = yaml.safe_load((manifest.parent / item["file"]).read_text(encoding="utf8"))
            task = merge(raw, settings.get("config", {}))
            key = raw["task_id"]
            if not re.fullmatch(r"[A-Za-z0-9_-]+", key) or key in arms[arm]["tasks"] or task["task_id"] != key:
                raise ValueError(f"Invalid or duplicate paired task ID: {key}")
            sandbox = task.setdefault("sandbox", {})
            sandbox.setdefault("driver", "docker")
            sources = sandbox.setdefault("template_sources", [])
            if any(s.get("type") != "starter_files" for s in sources):
                raise ValueError("Declare external template inputs in repositories or files to freeze them")
            sources.insert(0, {"type": "template_dir", "path": str(tree), "include_patterns": ["*"]})
            path = root / arm / f"{key}.yaml"
            freeze_task_sources(task, (manifest.parent / item["file"]).resolve().parent, root / arm / "resources" / key)
            path.write_text(yaml.safe_dump(task, allow_unicode=True), encoding="utf8")
            with warnings.catch_warnings():
                warnings.simplefilter("error", UnknownTaskFieldWarning)
                resolved, _ = load_task(path)
            resolved, _, _ = resolve_task_for_variant(defaults, resolved, defaults, defaults.variants[0])
            arms[arm]["tasks"][key] = relocate(
                resolved.model_dump(mode="json"), root / arm / "resources", Path("@resources")
            )
            arms[arm]["tasks"][key]["sandbox"]["template_sources"][0]["path"] = "@input"
            safe_path(tree, item["artifact"])
        arms[arm]["resources"] = inventory(root / arm / "resources")
    study = {
        "arms": arms,
        "diff": differences(arms["baseline"], arms["treatment"]),
        "tasks": {
            yaml.safe_load((manifest.parent / i["file"]).read_text(encoding="utf8"))["task_id"]: i
            for i in config["tasks"]
        },
        "repeats": config.get("repeats", 1),
        "seed": config.get("seed", 42),
    }
    study["engine"] = {"version": version("coder-eval"), "defaults_sha256": digest(_find_default_experiment())}
    write(root / "snapshot.json", study)
    return study

#!/usr/bin/env python3
"""Restore and publish bounded live data without adding each update to main history."""
import json
import os
import sys
import subprocess
import tempfile
from fnmatch import fnmatchcase
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BRANCH = os.environ.get("RUNTIME_DATA_BRANCH", "runtime-data")
PREFIXES = ("data/", "public/data/", "public/downloads/")
# The source checkout owns these curated inputs used by the public builders.
CURATED_FLAG_INPUTS = ("data/false_flag_watchlist.csv", "data/flag_risk_reference.csv")
ROLLING_SHARDS = {
    "data/voi_history_14d": "voi-history-*.jsonl",
    "public/data/vessels/voi_history_14d": "voi-history-*.jsonl",
    "public/data/vessels/gfw_events_14d": "part-*.json",
}
BASE_ENV = "RUNTIME_DATA_BASE"


def git(*args, env=None, check=True):
    command = ["git", *args]
    result = subprocess.run(command, cwd=ROOT, env=env, check=False,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and result.returncode:
        stderr = result.stderr.decode("utf-8", "replace").strip()
        detail = f": {stderr}" if stderr else ""
        raise RuntimeError(f"{' '.join(command)} exited {result.returncode}{detail}")
    return result


def set_base(sha):
    env_file = os.environ.get("GITHUB_ENV")
    if env_file:
        with open(env_file, "a", encoding="utf-8") as stream:
            stream.write(f"{BASE_ENV}={sha}\n")
    os.environ[BASE_ENV] = sha


def tree_entries(revision):
    raw = git("ls-tree", "-rz", "--full-tree", revision).stdout
    result = {}
    for record in raw.split(b"\0"):
        if not record:
            continue
        meta, path = record.split(b"\t", 1)
        mode, kind, oid = meta.decode("ascii").split()
        if kind == "blob":
            result[path.decode("utf-8", "surrogateescape")] = (mode, oid)
    return result



def suppress_deleted_runtime_files(base):
    """Do not resurrect expired shards or redirected mirrors from main.

    Other main-only files may be curated inputs or newly introduced seeds;
    do not remove them merely because they are absent from runtime-data.
    """
    from build_public_manifest import CANONICAL_VESSEL_DOWNLOADS
    baseline = tree_entries(base)
    source = tree_entries("HEAD")
    redirected = set()
    manifest = "public/downloads/manifest.json"
    if manifest in baseline:
        payload = json.loads(git("show", base + ":" + manifest).stdout)
        for product in payload.get("products", []):
            name = product.get("filename")
            if (name in CANONICAL_VESSEL_DOWNLOADS
                    and product.get("href") == "../data/vessels/" + name
                    and "public/data/vessels/" + name in baseline):
                redirected.add("public/downloads/" + name)
    removed = []
    for name in sorted(source.keys() - baseline.keys()):
        parent, _, filename = name.rpartition("/")
        rolling = parent in ROLLING_SHARDS and fnmatchcase(filename, ROLLING_SHARDS[parent])
        # Only trust runtime absence for a rolling family with an existing manifest.
        if not (name in redirected or (rolling and parent + "/manifest.json" in baseline)):
            continue
        path = ROOT / name
        if path.is_file() or path.is_symlink():
            path.unlink()
            removed.append(name)
    print(f"Suppressed {len(removed)} obsolete source-checkout data file(s).")
    return removed


def restore():
    git("fetch", "--no-tags", "origin",
        f"+refs/heads/{BRANCH}:refs/remotes/origin/{BRANCH}")
    base = git("rev-parse", f"refs/remotes/origin/{BRANCH}").stdout.decode().strip()
    paths = (*PREFIXES, *(f":(exclude,literal){path}" for path in CURATED_FLAG_INPUTS))
    git("checkout", base, "--", *paths)
    # Keep main's index clean. Workflows stage only their declared outputs.
    git("reset", "--quiet", "HEAD", "--", *paths)
    suppress_deleted_runtime_files(base)
    set_base(base)
    print(f"Restored live data snapshot {base[:12]} from {BRANCH}.")


def ensure_no_unstaged():
    base = os.environ.get(BASE_ENV)
    if not base:
        raise ValueError("Runtime data baseline is missing")
    baseline = tree_entries(base)
    names = git("diff", "--name-only", "-z").stdout.split(b"\0")
    untracked = git("ls-files", "--others", "--exclude-standard", "-z").stdout.split(b"\0")
    unexpected = []
    for raw_name in filter(None, names + untracked):
        name = raw_name.decode("utf-8", "surrogateescape")
        if not name.startswith(PREFIXES):
            unexpected.append(name)
            continue
        old = baseline.get(name)
        path = ROOT / name
        if not path.exists():
            current = None
        else:
            current_oid = git("hash-object", "--", name).stdout.decode().strip()
            current_mode = "100755" if os.access(path, os.X_OK) else "100644"
            current = (current_mode, current_oid)
        if current != old:
            unexpected.append(name)
    if unexpected:
        print("::error::Tracked output changes remain unstaged; refusing publication.")
        for name in unexpected[:30]:
            print(name)
        raise SystemExit(1)
    print("No generated output changes remain unstaged.")


def staged_entries():
    raw = git("ls-files", "--stage", "-z").stdout
    entries = {}
    for record in raw.split(b"\0"):
        if not record:
            continue
        meta, path = record.split(b"\t", 1)
        mode, oid, stage = meta.decode("ascii").split()
        if stage == "0":
            entries[path.decode("utf-8", "surrogateescape")] = (mode, oid)
    return entries


def staged_paths():
    raw = git("diff", "--cached", "--name-only", "-z", "--diff-filter=ACMRD").stdout
    return [p.decode("utf-8", "surrogateescape") for p in raw.split(b"\0") if p]


def removed_runtime_shards(baseline, staged, changes):
    """Find deleted shards that were never tracked by the main checkout."""
    removed = set()
    for directory, pattern in ROLLING_SHARDS.items():
        manifest = f"{directory}/manifest.json"
        if changes.get(manifest) is None:
            continue
        parts = json.loads(git("show", f":{manifest}").stdout)["parts"]
        retained = {part["filename"] for part in parts}
        for name in baseline.keys() - staged.keys():
            parent, _, filename = name.rpartition("/")
            if (parent == directory and fnmatchcase(filename, pattern)
                    and filename not in retained and not (ROOT / name).exists()):
                removed.add(name)
    return removed



def canonical_download_removals(baseline, changes, staged):
    """Recognize explicitly redirected runtime-only download mirrors."""
    from build_public_manifest import CANONICAL_VESSEL_DOWNLOADS
    manifest = "public/downloads/manifest.json"
    if not changes.get(manifest):
        return {}
    payload = json.loads(git("show", ":" + manifest).stdout)
    removals = {}
    for product in payload.get("products", []):
        name = product.get("filename")
        if name not in CANONICAL_VESSEL_DOWNLOADS or product.get("href") != "../data/vessels/" + name:
            continue
        mirror = "public/downloads/" + name
        target = "public/data/vessels/" + name
        if mirror not in baseline or (ROOT / mirror).exists():
            continue
        entry = changes.get(target, baseline.get(target))
        if not entry or int(git("cat-file", "-s", entry[1]).stdout) != product.get("size_bytes"):
            raise ValueError("Canonical download target missing or not staged: " + target)
        removals[mirror] = (target, entry)
    return removals


def publish(message):
    base = os.environ.get(BASE_ENV)
    if not base:
        raise ValueError("Runtime data baseline is missing")
    base_entries = tree_entries(base)
    staged = staged_entries()
    changes = {}
    for name in staged_paths():
        if not name.startswith(PREFIXES):
            raise ValueError(f"Refusing to publish outside live data paths: {name}")
        old = base_entries.get(name)
        new = staged.get(name)
        if new != old:
            changes[name] = new
    removed_shards = removed_runtime_shards(base_entries, staged, changes)
    changes.update(dict.fromkeys(removed_shards))
    removed_downloads = canonical_download_removals(base_entries, changes, staged)
    changes.update(dict.fromkeys(removed_downloads))
    if not changes:
        print("No live data changes to publish.")
    for attempt in range(1, 6):
        git("fetch", "--no-tags", "origin",
            f"+refs/heads/{BRANCH}:refs/remotes/origin/{BRANCH}")
        latest = git("rev-parse", f"refs/remotes/origin/{BRANCH}").stdout.decode().strip()
        latest_entries = tree_entries(latest) if removed_shards or removed_downloads else {}
        temp_name, temp_index = tempfile.mkstemp(prefix="runtime-index-")
        os.close(temp_name)
        try:
            os.unlink(temp_index)
            index_env = os.environ.copy()
            index_env["GIT_INDEX_FILE"] = temp_index
            git("read-tree", latest, env=index_env)
            for name, entry in changes.items():
                if entry is None:
                    if name in removed_shards and latest_entries.get(name) != base_entries[name]:
                        continue
                    if name in removed_downloads:
                        target, expected = removed_downloads[name]
                        if changes.get(target, latest_entries.get(target)) != expected or latest_entries.get(name) != base_entries[name]:
                            raise ValueError("Canonical download changed concurrently; refusing stale deletion: " + name)
                    git("update-index", "--force-remove", name, env=index_env)
                else:
                    mode, oid = entry
                    git("update-index", "--add", "--cacheinfo", f"{mode},{oid},{name}",
                        env=index_env)
            tree = git("write-tree", env=index_env).stdout.decode().strip()
        finally:
            try:
                os.unlink(temp_index)
            except FileNotFoundError:
                pass
        latest_tree = git("rev-parse", f"{latest}^{{tree}}").stdout.decode().strip()
        same_tree = tree == latest_tree
        parents = git("rev-list", "--parents", "-n", "1", latest).stdout.decode().split()
        if same_tree and len(parents) == 1:
            set_base(latest)
            print("Runtime data branch already contains these products.")
            return
        # A parentless snapshot prevents this high-churn branch from retaining
        # old data commits. The explicit lease protects concurrent publishers.
        # Also compact the initial seed on the first publisher, even if its tree
        # is unchanged, so the data branch stops reaching main's full history.
        commit = git("-c", "user.name=github-actions[bot]",
                     "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                     "commit-tree", tree, "-m", message).stdout.decode().strip()
        pushed = git("push", f"--force-with-lease=refs/heads/{BRANCH}:{latest}",
                     "origin", f"{commit}:refs/heads/{BRANCH}", check=False)
        if pushed.returncode == 0:
            set_base(commit)
            result = f"Published {len(changes)} changed live data file(s)" if changes else "Compacted the initial runtime data seed"
            print(f"{result} to {BRANCH} ({commit[:12]}).")
            return
        if attempt == 5:
            raise ValueError("Runtime data branch changed concurrently; publication failed after five retries")
    raise ValueError("Runtime data publication failed")


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in {"restore", "ensure-no-unstaged", "publish"}:
        raise SystemExit("Usage: runtime_data_store.py restore|ensure-no-unstaged|publish [message]")
    try:
        if sys.argv[1] == "restore":
            restore()
        elif sys.argv[1] == "ensure-no-unstaged":
            ensure_no_unstaged()
        else:
            publish(" ".join(sys.argv[2:]) or "Update bounded runtime data")
    except Exception as exc:
        print(f"::error::Runtime data storage operation failed: {type(exc).__name__}: {exc}. No data was published.")
        raise SystemExit(1)


if __name__ == "__main__":
    main()

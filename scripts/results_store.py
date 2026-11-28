#!/usr/bin/env python3
"""The one results file: results/results.csv. Shared by run_bench.py and analyze.py.

Every render is one row. Rows are kept sorted: _baseline projects first, then by synth, then by
project (numbers in names sort numerically: notes=2 before notes=10), then by run. So all of
one plugin's results sit together.

Columns:
  synth, project   what was rendered (project = the .rpp file name without extension)
  run              0, 1, 2 ... per project, unique across the whole file
  timestamp        when the render finished
  wall_s, cpu_s    timings
  length_s         audio length of the render
  returncode       Reaper's exit code (0 = ok; failed renders are kept but never counted)
  batch            the run_bench.py invocation that wrote the row (YYYYMMDD_HHMMSS)
  fingerprint      short hash of the project file that was rendered. If the project file has
                   changed since (new master, new --tail, ...), the row is STALE: it no longer
                   counts toward quotas, analyze.py ignores it, and run_bench.py archives it.
                   Blank = row predates fingerprints (migrated); treated as still valid.

Purged rows are never lost: they are appended to results/archive/purged_<batch>.csv.

Commands (from synth-bench/):
  python3 scripts/results_store.py migrate     merge the old results/run_*.csv into results.csv
  python3 scripts/results_store.py sort        re-sort results.csv (run_bench.py already does this)
  python3 scripts/results_store.py adopt       stamp blank fingerprints with the current project
                                               files' (say "my old results match these projects")
Standard library only.
"""
import argparse, csv, glob, hashlib, os, re, shutil, sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

STORE_NAME = "results.csv"
FIELDS = ["synth", "project", "run", "timestamp", "wall_s", "cpu_s", "length_s",
          "returncode", "batch", "fingerprint"]
CORE = ["synth", "project", "run", "timestamp", "wall_s", "cpu_s", "length_s", "returncode"]
ARCHIVE_FIELDS = FIELDS + ["reason"]


def store_path(out="results"):
    return Path(out) / STORE_NAME


# ---------------------------------------------------------------- fingerprints

def fingerprint(path):
    """Short hash of a project file. The RENDER_FILE line is ignored, because moving the scratch
    folder doesn't change what is being timed."""
    text = Path(path).read_bytes().decode("utf-8", "replace")
    keep = [l for l in text.splitlines() if not l.strip().startswith("RENDER_FILE")]
    return hashlib.sha1("\n".join(keep).encode()).hexdigest()[:10]


def project_fingerprints(projects_dir="projects"):
    d = Path(projects_dir)
    if not d.is_dir():
        return {}
    return {p.stem: fingerprint(p) for p in d.iterdir() if p.suffix.lower() == ".rpp"}


# ---------------------------------------------------------------- ordering

def _nat(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def sort_key(r):
    return (0 if r["synth"].startswith("_baseline") else 1,
            _nat(r["synth"]), _nat(r["project"]), r["run"], r["timestamp"])


# ---------------------------------------------------------------- reading / writing

def _coerce(row):
    out = {k: ("" if row.get(k) is None else row.get(k)) for k in FIELDS}
    out["run"] = int(out["run"])
    out["returncode"] = int(out["returncode"])
    for k in ("wall_s", "cpu_s", "length_s"):
        out[k] = float(out[k])
    if not out["project"] or not out["synth"]:
        raise ValueError("empty project")
    return out


def read_rows(path, quiet=False):
    """All rows as dicts (numbers converted). A damaged row (e.g. cut off by a crash) is skipped
    with a warning. Returns [] if the file doesn't exist."""
    path = Path(path)
    if not path.exists():
        return []
    rows, bad = [], 0
    with open(path, newline="") as fh:
        rd = csv.DictReader(fh)
        missing = [c for c in CORE if c not in (rd.fieldnames or [])]
        if missing:
            raise SystemExit(f"{path}: missing column(s) {', '.join(missing)}")
        for raw in rd:
            try:
                rows.append(_coerce(raw))
            except (ValueError, TypeError):
                bad += 1
    if bad and not quiet:
        print(f"WARNING: skipped {bad} damaged row(s) in {path}", file=sys.stderr)
    return rows


def write_rows(path, rows, fields=FIELDS, sort=True):
    """Atomically replace the file (write a temp file, then rename), sorted."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if sort:
        rows = sorted(rows, key=sort_key)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore", lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, path)


def append_row(path, row):
    """Add one row at the end (no re-sorting; run_bench.py sorts when it finishes)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists() or path.stat().st_size == 0
    glue = False
    if not new:
        with open(path, "rb") as fh:
            fh.seek(-1, os.SEEK_END)
            glue = fh.read(1) != b"\n"        # a crash left a half-written last line
    with open(path, "a", newline="") as fh:
        if glue:
            fh.write("\n")
        w = csv.DictWriter(fh, fieldnames=FIELDS, extrasaction="ignore", lineterminator="\n")
        if new:
            w.writeheader()
        w.writerow(row)
        fh.flush()


# ---------------------------------------------------------------- validity and counting

def classify(r, fps, length=None):
    """None if the row is good. Otherwise 'failed', 'length' (rendered at another length) or
    'changed' (the project file is no longer the one that was rendered)."""
    if r["returncode"] != 0:
        return "failed"
    if length is not None and abs(r["length_s"] - length) > 1e-9:
        return "length"
    fp = r["fingerprint"]
    if fp and r["project"] in fps and fp != fps[r["project"]]:
        return "changed"
    return None


def count_valid(rows, fps, length=None):
    n = defaultdict(int)
    for r in rows:
        if classify(r, fps, length) is None:
            n[r["project"]] += 1
    return n


def next_index(rows):
    """{project: next free run number}."""
    nxt = defaultdict(int)
    for r in rows:
        nxt[r["project"]] = max(nxt[r["project"]], r["run"] + 1)
    return nxt


def archive_rows(out, removed, batch):
    """removed = [(row, reason)]. Appended to results/archive/purged_<batch>.csv."""
    if not removed:
        return None
    path = Path(out) / "archive" / f"purged_{batch}.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with open(path, "a", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=ARCHIVE_FIELDS, extrasaction="ignore", lineterminator="\n")
        if new:
            w.writeheader()
        for r, reason in removed:
            w.writerow({**r, "reason": reason})
    return path


def purge_project(out, project, how, fps, length, batch):
    """Remove one project's old rows from the store, archiving them first.
    how = 'rerun' (all of its rows) or 'stale' (only rows of another length or an old project file).
    Returns the number of rows removed."""
    path = store_path(out)
    rows = read_rows(path, quiet=True)
    keep, gone = [], []
    for r in rows:
        if r["project"] != project:
            keep.append(r)
        elif how == "rerun":
            gone.append((r, "rerun"))
        else:
            why = classify(r, fps, length)
            (gone.append((r, f"stale-{why}")) if why in ("length", "changed") else keep.append(r))
    if gone:
        archive_rows(out, gone, batch)
        write_rows(path, keep)
    return len(gone)


# ---------------------------------------------------------------- commands

def cmd_migrate(a):
    out = Path(a.results)
    files = sorted(glob.glob(str(out / "run_*.csv")))
    target = store_path(out)
    if target.exists() and read_rows(target):
        raise SystemExit(f"{target} already has data. Nothing to migrate (delete it first to redo).")
    if not files:
        raise SystemExit(f"No {out}/run_*.csv files to migrate.")
    rows = []
    for f in files:
        batch = Path(f).stem[4:]                     # run_20261128_183614 -> 20261128_183614
        with open(f, newline="") as fh:
            for raw in csv.DictReader(fh):
                raw["batch"], raw["fingerprint"], raw["run"] = batch, "", raw.get("run") or 0
                try:
                    rows.append(_coerce(raw))
                except (ValueError, TypeError):
                    print(f"  skipped a damaged row in {f}")
    # Old files each restarted "run" at 0. Number runs per project in time order instead.
    rows.sort(key=lambda r: (r["timestamp"], r["batch"]))
    seen = defaultdict(int)
    for r in rows:
        r["run"] = seen[r["project"]]
        seen[r["project"]] += 1
    print(f"{len(rows)} rows from {len(files)} files, {len(seen)} projects")
    if a.dry_run:
        print("(dry run: nothing written)")
        return
    write_rows(target, rows)
    old = out / "old"
    old.mkdir(exist_ok=True)
    for f in files:
        shutil.move(f, old / Path(f).name)
    print(f"Wrote {target}. The old files are in {old}/ (safe to delete once you're happy).")
    print("Rows have no fingerprint yet (they always count). To pin them to the current project "
          "files, run: python3 scripts/results_store.py adopt")


def cmd_sort(a):
    path = store_path(a.results)
    rows = read_rows(path)
    write_rows(path, rows)
    print(f"Sorted {len(rows)} rows in {path}")


def cmd_adopt(a):
    path = store_path(a.results)
    rows = read_rows(path)
    fps = project_fingerprints(a.projects)
    n = 0
    for r in rows:
        if not r["fingerprint"] and r["project"] in fps:
            r["fingerprint"] = fps[r["project"]]
            n += 1
    write_rows(path, rows)
    print(f"Stamped {n} row(s) with their project's current fingerprint "
          f"({sum(1 for r in rows if not r['fingerprint'])} left blank: no project file).")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--results", default="results")
    ap.add_argument("--projects", default="projects")
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("migrate", help="merge old results/run_*.csv into results.csv")
    m.add_argument("--dry-run", action="store_true")
    m.set_defaults(fn=cmd_migrate)
    sub.add_parser("sort", help="re-sort results.csv").set_defaults(fn=cmd_sort)
    sub.add_parser("adopt", help="fill blank fingerprints from current projects").set_defaults(fn=cmd_adopt)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()

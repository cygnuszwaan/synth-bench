#!/usr/bin/env python3
"""Time offline Reaper renders of each project in projects/.

Project naming (made by stamp.py): Synth__key=value__key=value..., e.g.
  Serum__notes=0.rpp   Serum__notes=8.rpp   Serum__mode=granular__unison=4__notes=8.rpp
Older names (Serum__poly__8, Serum__unison__8, Serum__stack__a-x+b-y) still run and still pool
with new ones; analyze.py works out the conditions from the name.
Baseline (required): _baseline__empty.rpp  (empty project, same length)

Every render is appended to ONE file, results/results.csv, kept sorted by plugin (see
results_store.py). What to run is decided by comparing that file with what you ask for:

  --runs N     add N renders to every selected project (default 6 if you give nothing else)
  --target N   top every selected project up to N good renders; projects already there are skipped
  --rerun      first throw away the selected projects' existing results (archived, not deleted),
               then run them again. With neither --runs nor --target, each project gets as many
               runs as it had before.
  --dry-run    print the plan and the time estimate, render nothing

Results of a project whose .rpp has changed since (or that were made at another --length) are
STALE: they are archived automatically the first time that project runs again.

Usage (from synth-bench/):
  caffeinate -i python3 scripts/run_bench.py --target 6 --length 60 --render-dir /tmp/bench_out
  python3 scripts/run_bench.py --target 6 --length 60 --dry-run

Run only part of the library (needs plugins.tsv from scripts/plugins.py scan):
  ... run_bench.py --length 30 --render-dir /tmp/bench_out --folder Reverb
  ... run_bench.py --length 30 --render-dir /tmp/bench_out --folder Compressors --folder Limiters
  ... run_bench.py --length 30 --render-dir /tmp/bench_out --folder Dynamics/Compressors --kind effect
"""
import argparse, os, random, resource, statistics, subprocess, time
from datetime import datetime
from pathlib import Path

import plugins
import results_store as store

REAPER = os.environ.get("SYNTH_BENCH_REAPER", "/Applications/REAPER.app/Contents/MacOS/REAPER")
DEFAULT_RUNS = 6
DEFAULT_SECONDS = 10.0      # time guess per render when there is no history at all


def cpu_children():
    r = resource.getrusage(resource.RUSAGE_CHILDREN)
    return r.ru_utime + r.ru_stime


def clean(render_dir):
    if render_dir:
        for f in Path(render_dir).glob("*"):
            if f.is_file():
                f.unlink()


def is_baseline(p):
    return p.name.startswith("_baseline")


def select_projects(a):
    """(selected, companions). Selected = what the filters name. Companions = the baselines that
    ride along when filters are used (they are measured, never purged by --rerun)."""
    every = sorted(p for p in Path(a.projects).glob("*") if p.suffix.lower() == ".rpp")
    sel = every
    filtered = bool(a.only or a.folder or a.kind)
    if a.only:
        sel = [p for p in sel if a.only in p.name]
    if a.folder or a.kind:
        picked = {r["master"] for r in plugins.select(plugins.read_catalog(), a.folder, a.kind)}
        sel = [p for p in sel if p.stem.split("__")[0] in picked]
        n = len({p.stem.split("__")[0] for p in sel if not is_baseline(p)})
        print(f"folder filter: {len(picked)} plugins in the catalog, {n} with stamped projects")
        if n == 0:
            raise SystemExit("Nothing to run: none of those plugins has a stamped project "
                             "(build masters, then stamp.py stamp)")
    if not every:
        raise SystemExit("No .rpp files found")
    if not sel:
        raise SystemExit("No projects match the filters")
    companions = []
    if filtered and not a.no_baseline:
        companions = [p for p in every if is_baseline(p) and p not in sel]
    return sel, companions


def make_plan(selected, companions, rows, fps, length, runs, target, rerun):
    """Decide the work. Pure: reads nothing, writes nothing.
    Returns dict: need {project: renders to add}, have {project: good renders now (after any
    purge)}, purge {project: 'rerun'|'stale'}, nxt {project: next run number},
    skipped (projects already at target)."""
    sel = {p.stem for p in selected}
    names = sel | {p.stem for p in companions}
    before = store.count_valid(rows, fps, length)
    # 1. what gets thrown away: everything for --rerun projects, stale rows for the others
    purge, kept = {}, []
    for r in rows:
        proj = r["project"]
        if rerun and proj in sel:
            purge[proj] = "rerun"
        elif proj in names and store.classify(r, fps, length) in ("length", "changed"):
            purge.setdefault(proj, "stale")
        else:
            kept.append(r)
    have = store.count_valid(kept, fps, length)
    nxt = store.next_index(kept)
    # 2. what gets added
    need = {}
    for p in sorted(names):
        if target is not None:
            n = max(0, target - have[p])
        elif runs is not None:
            n = runs
        elif p in sel:                                # --rerun with no count: same as before
            n = before[p] or DEFAULT_RUNS
        else:
            n = 0
        if n:
            need[p] = n
    skipped = sorted(p for p in names if p not in need)
    return dict(need=need, have=have, purge=purge, nxt=nxt, skipped=skipped, before=before)


def estimate_seconds(rows, need, length):
    """Median past wall time per project (same length), falling back to the overall median."""
    by = {}
    for r in rows:
        if r["returncode"] == 0 and abs(r["length_s"] - length) < 1e-9:
            by.setdefault(r["project"], []).append(r["wall_s"])
    overall = statistics.median([w for ws in by.values() for w in ws]) if by else DEFAULT_SECONDS
    return sum(n * (statistics.median(by[p]) if p in by else overall) for p, n in need.items())


def fmt_time(s):
    s = int(round(s))
    return f"{s // 3600}h {s % 3600 // 60}m" if s >= 3600 else f"{s // 60}m {s % 60:02d}s"


def show_plan(plan, rows, length, mode_text, limit=60):
    need, have, purge = plan["need"], plan["have"], plan["purge"]
    total = sum(need.values())
    print(f"\n{mode_text}")
    print(f"  {len(need)} project(s) need runs ({total} renders), "
          f"{len(plan['skipped'])} already done and skipped")
    if purge:
        n_re = sum(1 for v in purge.values() if v == "rerun")
        print(f"  will archive old results of {n_re} project(s) (rerun) and "
              f"{len(purge) - n_re} (stale: changed project file or other length)")
    legacy = sum(1 for r in rows if not r["fingerprint"])
    if legacy:
        print(f"  note: {legacy} stored row(s) have no fingerprint, so they can't be checked for "
              "staleness (results_store.py adopt pins them)")
    if need:
        print(f"  estimated time: about {fmt_time(estimate_seconds(rows, need, length))}")
        print(f"\n  {'project':50s} {'have':>5s} {'add':>4s}")
        for p in sorted(need, key=lambda x: store.sort_key({'synth': x.split('__')[0], 'project': x,
                                                           'run': 0, 'timestamp': ''}))[:limit]:
            tag = f"  ({purge[p]})" if p in purge else ""
            print(f"  {p:50s} {have[p]:5d} {need[p]:4d}{tag}")
        if len(need) > limit:
            print(f"  ... and {len(need) - limit} more")
    print()


def render(reaper, project, timeout):
    c0, t0 = cpu_children(), time.perf_counter()
    try:
        rc = subprocess.run([reaper, "-nosplash", "-renderproject", str(project)],
                            timeout=timeout, capture_output=True).returncode
    except subprocess.TimeoutExpired:
        rc = -999
    return rc, time.perf_counter() - t0, cpu_children() - c0


def main():
    ap = argparse.ArgumentParser(description="Time offline Reaper renders (see the file's docstring).")
    ap.add_argument("--projects", default="projects")
    ap.add_argument("--out", default="results")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--runs", type=int, help=f"add this many renders per project (default {DEFAULT_RUNS})")
    g.add_argument("--target", type=int,
                   help="top each project up to this many good renders; skip those already there")
    ap.add_argument("--rerun", action="store_true",
                    help="archive the selected projects' existing results, then run them again")
    ap.add_argument("--dry-run", action="store_true", help="print the plan and estimate, run nothing")
    ap.add_argument("--no-baseline", action="store_true",
                    help="with --only/--folder/--kind: don't run the baselines along with the selection")
    ap.add_argument("--length", type=float, required=True, help="audio length in seconds")
    ap.add_argument("--render-dir", help="scratch folder your projects render into (wiped between runs)")
    ap.add_argument("--timeout", type=int, default=1800)
    ap.add_argument("--reaper", default=REAPER, help="path to the REAPER executable")
    ap.add_argument("--only", help="substring filter on project name")
    ap.add_argument("--folder", action="append",
                    help="only plugins filed under this folder in plugins.tsv (name or a/b path; "
                         "repeat for several). Combines with --only.")
    ap.add_argument("--kind", choices=["instrument", "effect"], help="with --folder: restrict to one kind")
    a = ap.parse_args()
    for v, nm in ((a.runs, "--runs"), (a.target, "--target")):
        if v is not None and v < 1:
            ap.error(f"{nm} must be at least 1")

    selected, companions = select_projects(a)
    spath = store.store_path(a.out)
    rows = store.read_rows(spath)
    fps = store.project_fingerprints(a.projects)
    runs = a.runs if (a.runs is not None or a.target is not None or a.rerun) else DEFAULT_RUNS
    plan = make_plan(selected, companions, rows, fps, a.length, runs, a.target, a.rerun)

    if a.target is not None:
        mode = f"Top up to {a.target} good run(s) per project at length {a.length:g}s"
    elif runs is not None:
        mode = f"Add {runs} run(s) to each project at length {a.length:g}s"
    else:
        mode = f"Rerun: each project gets its previous run count again, length {a.length:g}s"
    if a.rerun:
        mode += "; --rerun replaces existing results"
    show_plan(plan, rows, a.length, mode)
    if a.dry_run:
        print("(dry run: nothing was run or changed)")
        return
    if not plan["need"]:
        print("Nothing to do.")
        return

    need, nxt, purge = dict(plan["need"]), dict(plan["nxt"]), dict(plan["purge"])
    batch = f"{datetime.now():%Y%m%d_%H%M%S}"
    paths = {p.stem: p for p in selected + companions}
    done = failed = 0
    interrupted = False
    try:
        # Interleave: pass k runs every project that still needs more than k renders, shuffled,
        # so thermal drift / background noise is spread evenly across synths.
        for k in range(max(need.values())):
            order = [p for p in need if need[p] > k]
            random.shuffle(order)
            for name in order:
                if name in purge:       # swap old results out just before the first new one arrives
                    store.purge_project(a.out, name, purge.pop(name), fps, a.length, batch)
                clean(a.render_dir)
                rc, wall, cpu = render(a.reaper, paths[name], a.timeout)
                run = nxt.get(name, 0)
                nxt[name] = run + 1
                store.append_row(spath, dict(
                    synth=name.split("__")[0], project=name, run=run,
                    timestamp=datetime.now().isoformat(timespec="seconds"),
                    wall_s=round(wall, 3), cpu_s=round(cpu, 3), length_s=a.length,
                    returncode=rc, batch=batch, fingerprint=fps.get(name, "")))
                done += 1
                failed += rc != 0
                print(f"[{done}/{sum(need.values())}] {name:44s} run {run} "
                      f"wall {wall:7.2f}s cpu {cpu:7.2f}s rc={rc}")
    except KeyboardInterrupt:
        print(f"\nInterrupted after {done} render(s); they are saved. Run the same command again to "
              "pick up where this left off (with --target, finished projects are skipped).")
        interrupted = True
    finally:
        clean(a.render_dir)
        if spath.exists():
            store.write_rows(spath, store.read_rows(spath))     # sort: one plugin's rows together
    if failed:
        print(f"\nWARNING: {failed} render(s) failed (kept in the file, not counted). "
              "Run again with the same --target to retry them.")
    print("Wrote", spath)
    if interrupted:
        raise SystemExit(130)


if __name__ == "__main__":
    main()

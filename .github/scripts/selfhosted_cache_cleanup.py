#!/usr/bin/env python3
"""Self-hosted PC cache cleanup and report.

Only removes cache that no current workflow can use any more:
  * GKI git mirrors: repack + drop unreachable objects; delete mirrors whose URL
    is no longer in the built-in list or repos.txt.
  * OpenWrt (openwrt-rt-n11p-b1): keep the newest N src-<series> folders;
    delete dl/ files not touched for DL_DAYS days.
  * A32 bakasu (android_kernel_a325F_bakasu): keep only the aosp-clang14-<key>
    folder and archive that match the current pin; delete the rest.
  * Leftover *.tmp.* / *.old in the GKI kernel source cache (that cache already
    prunes itself, so its entries are not touched).

Default is a dry run. Use --apply to delete.
Use --report to only print sizes and free space (safe to run any time on the PC).
A log (text + JSON) is written to ~/.cache/selfhosted-cleanup-logs/.
"""
import argparse, datetime, hashlib, json, os, shutil, subprocess, sys, time, urllib.request
from pathlib import Path

HOME = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
LOG_DIR = HOME / "selfhosted-cleanup-logs"
BAKASU_RAW = "https://raw.githubusercontent.com/Najip/android_kernel_a325F_bakasu/common/scripts/"
MIRROR_DEFAULTS = [
    "https://github.com/tiann/KernelSU.git",
    "https://github.com/KernelSU-Next/KernelSU-Next.git",
    "https://github.com/Baka-SU/BakaSU.git",
    "https://github.com/SukiSU-Ultra/SukiSU-Ultra.git",
    "https://github.com/KOWX712/KernelSU.git",
    "https://github.com/LyraVoid/FinaSU.git",
    "https://github.com/WildKernels/kernel_patches.git",
    "https://github.com/WildKernels/AnyKernel3.git",
    "https://github.com/maxsteeel/nomount.git",
    "https://gitlab.com/simonpunk/susfs4ksu.git",
    "https://github.com/ravindu644/USB-Arsenal.git",
    "https://github.com/ravindu644/Droidspaces-OSS.git",
    "https://github.com/vc-teahouse/Baseband-guard.git",
]

lines, actions = [], []


def log(msg=""):
    print(msg, flush=True)
    lines.append(msg)


def size(p: Path) -> int:
    if p.is_file() or p.is_symlink():
        try:
            return p.lstat().st_size
        except OSError:
            return 0
    total = 0
    for root, _, files in os.walk(p, followlinks=False):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def h(n):
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.1f} {u}" if u != "B" else f"{n} B"
        n /= 1024


def remove(p: Path, why: str, apply: bool):
    s = size(p)
    actions.append({"path": str(p), "bytes": s, "reason": why, "deleted": apply})
    log(f"  {'DELETE' if apply else 'would delete'} {p} ({h(s)}) - {why}")
    if apply:
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p, ignore_errors=True)
        else:
            p.unlink(missing_ok=True)


def free(p: Path):
    try:
        u = shutil.disk_usage(p)
        return f"{h(u.free)} free of {h(u.total)}"
    except OSError:
        return "?"


def openwrt_roots(extra):
    cands = []
    if extra:
        cands.append(Path(extra))
    rw = os.environ.get("RUNNER_WORKSPACE")
    if rw:
        cands.append(Path(rw).parent / "openwrt-cache")
    for base in [Path.home(), Path.home() / "actions-runner", Path("/opt")]:
        if base.is_dir():
            cands += list(base.glob("*/_work/openwrt-cache")) + list(base.glob("_work/openwrt-cache"))
    seen, out = set(), []
    for c in cands:
        try:
            r = c.resolve()
        except OSError:
            continue
        if r.is_dir() and r not in seen:
            seen.add(r)
            out.append(r)
    return out


def vkey(s):
    return [int(x) if x.isdigit() else x for x in s.replace("-", ".").split(".")]


def do_openwrt(apply, keep, dl_days, extra):
    log("\n## OpenWrt cache")
    roots = openwrt_roots(extra)
    if not roots:
        log("  not found (set OPENWRT_CACHE or --openwrt-cache)")
    for root in roots:
        log(f"  root: {root} | {free(root)}")
        for d in sorted(root.iterdir()):
            log(f"    {d.name}: {h(size(d))}")
        srcs = sorted([d for d in root.glob("src-*") if d.is_dir()], key=lambda d: vkey(d.name[4:]))
        for d in srcs[:-keep] if keep > 0 else []:
            remove(d, f"older OpenWrt series (keeping newest {keep})", apply)
        dl = root / "dl"
        if dl.is_dir():
            cutoff = time.time() - dl_days * 86400
            for f in dl.iterdir():
                try:
                    st = f.lstat()
                except OSError:
                    continue
                if max(st.st_atime, st.st_mtime) < cutoff:
                    remove(f, f"download not used for {dl_days}+ days", apply)


def bakasu_key():
    data = []
    for name in ("fetch_aosp_clang.sh", "aosp_clang14.conf"):
        with urllib.request.urlopen(BAKASU_RAW + name, timeout=30) as r:
            data.append((name, r.read()))
    # same as: sha256sum a b | sha256sum | cut -c1-16
    listing = "".join(f"{hashlib.sha256(b).hexdigest()}  scripts/{n}\n" for n, b in data)
    key = hashlib.sha256(listing.encode()).hexdigest()[:16]
    conf = dict(l.split("=", 1) for l in data[1][1].decode().splitlines() if "=" in l and not l.startswith("#"))
    archive = f"{conf['AOSP_CLANG_DIRECTORY']}-{conf['AOSP_CLANG_REVISION']}.tar.gz"
    return key, archive


def do_bakasu(apply):
    log("\n## A32 bakasu toolchains")
    base = HOME / "a325-kernel"
    if not base.is_dir():
        log(f"  {base} not found")
        return
    try:
        key, archive = bakasu_key()
    except Exception as e:  # never guess: skip if pin cannot be read
        log(f"  could not read current pin ({e}); skipping")
        return
    log(f"  current pin key: {key}, archive: {archive}")
    for sub in sorted(p for p in base.iterdir() if p.is_dir()):
        log(f"  {sub.name}: {h(size(sub))}")
        for t in sub.glob("aosp-clang14-*"):
            if t.name != f"aosp-clang14-{key}":
                remove(t, "toolchain for an old pin", apply)
        arc = sub / "archives"
        if arc.is_dir():
            for f in arc.iterdir():
                if f.name != archive:
                    remove(f, "archive not used by current pin", apply)


def git(m, *a):
    env = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null")
    return subprocess.run(["git", "-C", str(m), *a], env=env, capture_output=True, text=True)


def do_gki(apply):
    log("\n## GKI caches")
    root = HOME / "gki-kernel" / "git-mirrors"
    if root.is_dir():
        log(f"  mirrors: {root} ({h(size(root))}) | {free(root)}")
        wanted = list(MIRROR_DEFAULTS)
        lst = root / "repos.txt"
        if lst.is_file():
            wanted += [l.strip() for l in lst.read_text().splitlines() if l.strip() and not l.startswith("#")]
        names = {hashlib.sha256(u.encode()).hexdigest()[:16] for u in wanted}
        for m in sorted(root.glob("*.git")):
            url = git(m, "config", "remote.origin.url").stdout.strip()
            if m.name[:-4] not in names:
                remove(m, f"mirror no longer in list ({url})", apply)
                continue
            before = size(m)
            if apply:
                git(m, "reflog", "expire", "--expire=now", "--all")
                r = git(m, "gc", "--prune=now", "--quiet")
                after = size(m)
                log(f"  gc {url}: {h(before)} -> {h(after)}" + (f" (error: {r.stderr.strip()})" if r.returncode else ""))
                actions.append({"path": str(m), "bytes": before - after, "reason": "git gc", "deleted": True})
            else:
                c = git(m, "count-objects", "-v").stdout
                log(f"  would gc {url}: {h(before)}  [{' '.join(c.split())}]")
    else:
        log(f"  {root} not found")
    src = HOME / "gki-kernel" / "sources-v1"
    if src.is_dir():
        log(f"  kernel sources: {src} ({h(size(src))}) - self-pruning, entries kept")
        for p in list(src.glob("*.tmp.*")) + list(src.glob("*.old")):
            remove(p, "leftover from an interrupted run", apply)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="really delete (default: dry run)")
    ap.add_argument("--report", action="store_true", help="only show sizes, change nothing")
    ap.add_argument("--keep-openwrt-series", type=int, default=2)
    ap.add_argument("--dl-days", type=int, default=90)
    ap.add_argument("--openwrt-cache", default=os.environ.get("OPENWRT_CACHE", ""))
    a = ap.parse_args()
    apply = a.apply and not a.report
    mode = "report" if a.report else ("apply" if apply else "dry-run")
    log(f"# Self-hosted cache cleanup ({mode}) {datetime.datetime.now().isoformat(timespec='seconds')}")
    log(f"host: {os.uname().nodename} | cache dir: {HOME} | {free(HOME)}")
    if a.report:
        for p in [HOME / "gki-kernel", HOME / "a325-kernel", *openwrt_roots(a.openwrt_cache)]:
            if p.is_dir():
                log(f"\n{p}: {h(size(p))}")
                for d in sorted(p.iterdir()):
                    log(f"  {d.name}: {h(size(d))}")
    else:
        do_gki(apply)
        do_openwrt(apply, a.keep_openwrt_series, a.dl_days, a.openwrt_cache)
        do_bakasu(apply)
        total = sum(x["bytes"] for x in actions)
        log(f"\nTotal {'freed' if apply else 'that would be freed'}: {h(total)} | now {free(HOME)}")
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    (LOG_DIR / f"{stamp}-{mode}.txt").write_text("\n".join(lines) + "\n")
    (LOG_DIR / f"{stamp}-{mode}.json").write_text(json.dumps({"mode": mode, "actions": actions}, indent=1))
    log(f"log saved: {LOG_DIR}/{stamp}-{mode}.txt")
    s = os.environ.get("GITHUB_STEP_SUMMARY")
    if s:
        with open(s, "a") as f:
            f.write("```\n" + "\n".join(lines) + "\n```\n")


if __name__ == "__main__":
    sys.exit(main())

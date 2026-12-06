"""Progressive read-only volume breakdown outside the administrative queue."""
import asyncio
import os
import shutil
import stat
import time
from pathlib import Path

from .pc_insights import PATH_LABELS, TOP_LEVEL_LABELS

# Measure common small directories before branches that can contain millions of entries.
LARGE_BRANCHES = {"home", "opt", "srv", "usr", "var"}
SYSTEM_PATHS = {"/proc", "/sys", "/dev", "/run"}
EXCLUDES = [
    "--exclude=*/.cache/sasocq-transport",
    "--exclude=/var/lib/sasocq-control/vm-portable",
]


def volume_folders(root):
    device = os.stat(root).st_dev
    paths = []
    skipped = False
    with os.scandir(root) as entries:
        for count, entry in enumerate(entries):
            if count >= 2000 or len(paths) >= 500:
                skipped = True
                break
            try:
                entry.path.encode("utf-8")
                if (entry.path not in SYSTEM_PATHS and entry.is_dir(follow_symlinks=False)
                        and entry.stat(follow_symlinks=False).st_dev == device
                        and not os.path.ismount(entry.path)):
                    paths.append(entry.path)
            except (OSError, UnicodeError):
                skipped = True
    paths.sort(key=lambda path: (Path(path).name in LARGE_BRANCHES, path))
    return paths, skipped


def known_volume_files(root):
    if root != "/":
        return []
    # The image directory permits traversal by name even when listing is denied.
    path = "/var/lib/libvirt/images/sasocq-server.qcow2"
    try:
        info = os.stat(path, follow_symlinks=False)
        same_volume = info.st_dev == os.stat(root).st_dev
    except OSError:
        return []
    if same_volume and stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
        return [{"path": path, "size": info.st_blocks * 512, "label": "Disco da VM sasocq-server",
                 "browse_path": str(Path(path).parent)}]
    return []


async def scan_volume_chart(root, publish, *, timeout=24):
    paths, limited = await asyncio.to_thread(volume_folders, root)
    files = await asyncio.to_thread(known_volume_files, root)
    occupied = (await asyncio.to_thread(shutil.disk_usage, root)).used
    known = {}
    targets = set(paths)
    started = time.time()

    def snapshot(pending, access_limited=False):
        children = [
            {"path": path, "size": known.get(path),
             "label": PATH_LABELS.get(path) or TOP_LEVEL_LABELS.get(path)}
            for path in sorted(paths, key=lambda name: (-known.get(name, -1), name))
        ]
        children.extend(files)
        children.sort(key=lambda row: (-(row["size"] if row["size"] is not None else -1), row["path"]))
        return {
            "path": root, "size": sum(row["size"] or 0 for row in children),
            "volume_used": occupied, "children": children,
            "volume_chart": True, "measured_count": len(known), "child_count": len(paths),
            "partial": pending or limited or access_limited or len(known) != len(paths),
            "checked_at": started if pending else time.time(),
        }

    if not paths:
        return snapshot(False)
    # Pass names relative to cwd so the argument list stays bounded, and use a
    # single du process so hard links shared across branches are counted once.
    names = [Path(path).name for path in paths]
    process = await asyncio.create_subprocess_exec(
        "/usr/bin/gnunice", "-n", "15", "/usr/bin/ionice", "-c", "3",
        "/usr/bin/gnustdbuf", "-o0", "/usr/bin/gnudu", "-x", "-B1", "--null", "--summarize",
        *EXCLUDES, "--exclude=./var/lib/sasocq-control/vm-portable",
        *("--exclude=./" + os.path.relpath(file["path"], root) for file in files), "--",
        *("./" + name for name in names), cwd=root,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    publish(snapshot(True))
    timed_out = False
    try:
        async with asyncio.timeout(timeout):
            while True:
                try:
                    row = await process.stdout.readuntil(b"\0")
                except asyncio.IncompleteReadError:
                    break
                size, sep, name = row[:-1].partition(b"\t")
                path = os.path.join(root, os.fsdecode(name.removeprefix(b"./")))
                if sep and size.isdigit() and path in targets:
                    known[path] = int(size)
                    publish(snapshot(True))
            await process.wait()
    except TimeoutError:
        timed_out = True
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
    return snapshot(False, timed_out or process.returncode != 0)

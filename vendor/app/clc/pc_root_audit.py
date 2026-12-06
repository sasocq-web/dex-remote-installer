"""Read-only root-volume accounting from a bounded, private mount view."""
import json
import os
import posixpath
import re
import shutil
import subprocess
import time

from .pc_insights import PATH_LABELS, TOP_LEVEL_LABELS
from .pc_storage_detail import CONTAINER_STORE
from .pc_volume_chart import known_volume_files

UNIT = "sasocq-storage-root-audit-20261130.service"
MAX_SECONDS = 480

START_ARGV = [
    "/usr/bin/systemd-run", "--unit=" + UNIT.removesuffix(".service"), "--collect",
    "--property=RuntimeMaxSec=" + str(MAX_SECONDS),
    "--property=Nice=15", "--property=IOSchedulingClass=idle", "--property=IOWeight=10",
    "--property=MemoryMax=384M", "--property=TasksMax=16",
    "--property=PrivateMounts=yes", "--property=PrivateNetwork=yes",
    "--property=NoNewPrivileges=yes", "--property=ProtectSystem=strict",
    "--property=BindReadOnlyPaths=/:/mnt:norbind", "--",
    "/usr/bin/gnustdbuf", "-oL", "/usr/bin/gnudu", "-x", "-B1", "--max-depth=6", "--threshold=4M", "--", "/mnt",
]


PORTABLE = "/srv/sasocq-portable"
AUDIT_VOLUMES = ("/", PORTABLE)


def audit_unit(volume="/"):
    if volume == "/":
        return UNIT
    if volume != PORTABLE:
        raise ValueError("Volume fora do escopo")
    # Bind the report to an actual, current whole-volume attachment. An empty
    # mountpoint or a bind of a subdirectory must never be scanned as this disk.
    with open("/proc/self/mountinfo", encoding="utf-8") as stream:
        for line in stream:
            fields = line.split()
            if fields[4] == volume and fields[3] == "/" and fields[0].isascii() and fields[0].isdecimal():
                return f"sasocq-storage-portable-audit-{fields[0]}.service"
    raise OSError("HD portátil não montado")


def audit_argv(volume):
    unit = audit_unit(volume)
    if volume == "/":
        return START_ARGV
    args = START_ARGV.copy()
    args[1] = "--unit=" + unit.removesuffix(".service")
    args[args.index("--property=BindReadOnlyPaths=/:/mnt:norbind")] = (
        "--property=BindReadOnlyPaths=" + PORTABLE + ":/mnt:norbind")
    args[args.index("--max-depth=6")] = "--max-depth=4"
    args[args.index("--threshold=4M")] = "--threshold=32M"
    return args


def parse_audit(lines, unit=UNIT, *, include_partial=False):
    invocation = None
    sizes = {}
    snapshot = None
    snapshot_job = None
    jobs_with_errors = set()
    for line in lines:
        try:
            row = json.loads(line)
            job = row.get("_SYSTEMD_INVOCATION_ID", "")
            if (row.get("_SYSTEMD_UNIT") != unit or row.get("_UID") != "0"
                    or row.get("_EXE") != "/usr/bin/gnudu"
                    or not re.fullmatch(r"[0-9a-f]{32}", job)):
                continue
            message = row["MESSAGE"]
            if isinstance(message, str) and message.startswith("gnudu:"):
                jobs_with_errors.add(job)
                continue
            size, path = message.split("\t", 1)
            if not size.isdecimal() or not re.fullmatch(r"/mnt(?:/[^/\x00-\x1f]+){0,6}", path):
                continue
            if posixpath.normpath(path) != path:
                continue
            size = int(size)
            stamp = int(row["__REALTIME_TIMESTAMP"]) / 1_000_000
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        if job != invocation:
            invocation = job
            sizes = {}
        if path == "/mnt":
            if sum(value for name, value in sizes.items() if name.count("/") == 1) <= size:
                snapshot = (stamp, size, sizes.copy())
                snapshot_job = job
        else:
            sizes[path[4:]] = size
    if snapshot is not None and include_partial:
        return (*snapshot, snapshot_job in jobs_with_errors)
    return snapshot


def active_audits():
    result = subprocess.run(
        ["/usr/bin/systemctl", "list-units", "--state=active,activating,deactivating",
         "--no-legend", "--plain", "--no-pager", UNIT, "sasocq-storage-portable-audit-*.service"],
        capture_output=True, text=True, timeout=3, check=True,
    )
    return {line.split()[0] for line in result.stdout.splitlines() if line.strip()}


def audit_running(volume="/"):
    result = subprocess.run(
        ["/usr/bin/systemctl", "show", audit_unit(volume), "--property=ActiveState", "--value"],
        capture_output=True, text=True, timeout=3,
    )
    if result.returncode:
        raise OSError("Estado da medição administrativa indisponível")
    return result.stdout.strip() in {"active", "activating", "deactivating"}


def read_audit_report(volume="/"):
    unit = audit_unit(volume)
    result = subprocess.run(
        ["/usr/bin/journalctl", "-b", "-u", unit, "-n", "10000", "--no-pager", "-o", "json",
         "--output-fields=MESSAGE,_SYSTEMD_UNIT,_SYSTEMD_INVOCATION_ID,_EXE,_UID"],
        capture_output=True, text=True, timeout=3,
    )
    if result.returncode:
        return None
    report = parse_audit(result.stdout.splitlines(), unit, include_partial=True)
    if not report:
        return None
    stamp = report[0]
    if time.time() - stamp > 24 * 3600:
        return None
    return report


def audit_chart(report, path="/", volume="/"):
    if not report:
        return None
    stamp, total, relative_folders, *quality = report
    folders = relative_folders if volume == "/" else {
        volume + name: value for name, value in relative_folders.items()
    }
    volume_root = path == volume
    if not volume_root and path not in folders:
        return None
    # A previous root-only report cannot supply subfolder detail.
    indexed_depth = max((name.count("/") for name in relative_folders), default=0)
    if not volume_root and indexed_depth < 2:
        return None
    size = total if volume_root else folders[path]
    sizes = {name: value for name, value in folders.items() if posixpath.dirname(name) == path}
    if sum(sizes.values()) > size or (not volume_root and not sizes and size < 128 * 1024 ** 2):
        return None
    measured_dirs = len(sizes)
    detailed = volume_root or path[len(volume.rstrip("/")):].count("/") < indexed_depth
    children = []
    for file in known_volume_files("/") if path == "/" else ():
        if sizes.get("/var", 0) >= file["size"] > 0:
            sizes["/var"] -= file["size"]
            children.append(file)
    children.extend(
        {"path": child, "size": value, "label": "Restante de /var" if path == "/" and child == "/var" and children
         else PATH_LABELS.get(child) or TOP_LEVEL_LABELS.get(child)}
        for child, value in sizes.items()
    )
    children.sort(key=lambda row: (-row["size"], row["path"]))
    live_available = os.path.isdir(path) and os.access(path, os.R_OK | os.X_OK)
    return {
        "path": path, "size": size, "volume_used": shutil.disk_usage(volume).used if volume_root else None,
        "children": children[:500], "own_bytes": size - sum(row["size"] for row in children),
        "omitted_bytes": sum(row["size"] for row in children[500:]),
        "truncated": len(children) > 500, "measured_count": measured_dirs, "child_count": measured_dirs,
        "volume_chart": volume_root, "root_audit": path == "/", "ssd_audit": volume == "/",
        "volume_report": True, "audit_volume": volume, "audit_min_mb": 4 if volume == "/" else 32,
        "audit_detail": detailed, "audit_threshold": indexed_depth > 1, "audit_depth": indexed_depth,
        "live_available": live_available, "files_available": live_available or path == CONTAINER_STORE,
        "partial": bool(quality and quality[0]),
        "checked_at": stamp,
    }


def read_audit_chart():
    return audit_chart(read_audit_report())

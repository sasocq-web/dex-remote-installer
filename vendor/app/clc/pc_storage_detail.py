"""Bounded read-only metadata for the PC storage panel."""
import heapq
import json
import os
import re
import stat
import time


CONTAINER_STORE = "/srv/sasocq/development/container-store"
CONTAINER_FILES_ARGV = [
    "/usr/bin/find", "-P", CONTAINER_STORE, "-mindepth", "1", "-maxdepth", "1",
    "-xdev", "-type", "f", "-printf", r"%b\t%s\t%f\0",
]


def parse_container_files(raw):
    if raw and not raw.endswith("\0"):
        raise ValueError("Listagem incompleta")
    files = []
    for entry in raw.split("\0")[:-1]:
        blocks, logical, name = entry.split("\t", 2)
        if not blocks.isascii() or not blocks.isdecimal() or not logical.isascii() or not logical.isdecimal() or not name or "/" in name:
            raise ValueError("Metadados inválidos")
        files.append({"name": name, "allocated": int(blocks) * 512, "apparent": int(logical)})
    return {"path": CONTAINER_STORE, "partial": False, "skipped": 0, "audited": True,
            "files": heapq.nlargest(20, files, key=lambda file: (file["allocated"], file["name"]))}


def largest_files(path, *, limit=20, max_entries=20000, max_seconds=1.5):
    deadline = time.monotonic() + max_seconds
    largest = []
    skipped = 0
    partial = False
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        volume = os.fstat(descriptor).st_dev
        with os.scandir(descriptor) as entries:
            for index, entry in enumerate(entries):
                if index >= max_entries or time.monotonic() >= deadline:
                    partial = True
                    break
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    skipped += 1
                    continue
                if info.st_dev != volume or not stat.S_ISREG(info.st_mode):
                    continue
                item = (info.st_blocks * 512, entry.name, info.st_size)
                if len(largest) < limit:
                    heapq.heappush(largest, item)
                else:
                    heapq.heappushpop(largest, item)
    finally:
        os.close(descriptor)
    return {"path": path, "partial": partial, "skipped": skipped, "files": [
        {"name": os.fsencode(name).decode("utf-8", "replace"), "allocated": allocated, "apparent": apparent}
        for allocated, name, apparent in sorted(largest, reverse=True)
    ]}


def smart_targets(output):
    targets = []
    for line in output.splitlines():
        match = re.fullmatch(r"(/dev/(?:sd[a-z]+|nvme\d+(?:n\d+)?))\s+-d\s+(sat|ata|scsi|nvme)(?:\s+#.*)?", line)
        if match and match.groups() not in targets:
            targets.append(match.groups())
    return targets[:8]


def smart_summary(device, raw):
    result = {"device": device, "passed": None}
    try:
        payload = json.loads(raw)
    except ValueError:
        return result
    if not isinstance(payload, dict):
        return result
    model = payload.get("model_name") or payload.get("device", {}).get("name")
    if isinstance(model, str):
        result["model"] = model
    status = payload.get("smart_status", {}).get("passed")
    if isinstance(status, bool):
        result["passed"] = status
    temperature = payload.get("temperature", {}).get("current")
    if type(temperature) is int:
        result["temperature"] = temperature
    nvme = payload.get("nvme_smart_health_information_log", {})
    for name in ("percentage_used", "media_errors"):
        if type(nvme.get(name)) is int:
            result[name] = nvme[name]
    return result

"""Container state and recent log lines, through a docker-socket-proxy that only allows GET on containers.
DOCKER_API e.g. http://desk-docker-proxy:2375"""
import os
import re
from datetime import datetime, timezone

import requests

API = os.environ.get("DOCKER_API", "http://desk-docker-proxy:2375")
TS = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")


def inspect(name):
    r = requests.get(f"{API}/containers/{name}/json", timeout=10)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    s = r.json()["State"]
    return {"running": bool(s.get("Running")), "status": s.get("Status"), "started_at": s.get("StartedAt"),
            "restarts": r.json().get("RestartCount", 0)}


def logs(name, since_s=None, tail=None):
    """Plain text log lines (docker multiplexed stream decoded)."""
    params = {"stdout": 1, "stderr": 1}
    if since_s is not None:
        params["since"] = int(datetime.now(timezone.utc).timestamp() - since_s)
    if tail is not None:
        params["tail"] = tail
    r = requests.get(f"{API}/containers/{name}/logs", params=params, timeout=20)
    r.raise_for_status()
    raw, out, i = r.content, [], 0
    while i + 8 <= len(raw):  # 8-byte frame header: stream, 0,0,0, size(4, big-endian)
        size = int.from_bytes(raw[i + 4:i + 8], "big")
        out.append(raw[i + 8:i + 8 + size].decode("utf-8", "replace"))
        i += 8 + size
    if not out and raw:  # TTY containers are not multiplexed
        out = [raw.decode("utf-8", "replace")]
    return "".join(out).splitlines()


def line_time(line):
    m = TS.match(line)
    if not m:
        return None
    return datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)

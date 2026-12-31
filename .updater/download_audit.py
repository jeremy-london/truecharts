"""Weekly read-only download audit. Only the private report is replaced."""

import json
import os
import stat
import sys
import syslog
import tempfile
import time
from pathlib import Path

from truenas import kube

ROOT = Path("/mnt/hdd/downloads")
MEDIA = ROOT.parent / "media"
DAYS = 30
REPORT = Path(__file__).with_name("download-report.json")


def arr_pages(app, endpoint, query):
    port = {"sonarr": 8989, "radarr": 7878}[app]
    page = 1
    seen = 0
    while True:
        # Keep the API key inside the pod, off the command line and out of logs.
        command = r"""
key=$(sed -n 's:.*<ApiKey>\(.*\)</ApiKey>.*:\1:p' /config/config.xml)
test -n "$key" || exit 1
printf 'header = "X-Api-Key: %s"\n' "$key" | curl -fsS --max-time 30 -K - "$1"
"""
        url = f"http://127.0.0.1:{port}/api/v3/{endpoint}?page={page}&pageSize=250&{query}"
        result = json.loads(
            kube(
                app,
                "exec",
                "-i",
                "deployment/" + app,
                "--",
                "sh",
                "-s",
                "--",
                url,
                data=command,
            )
        )
        rows = result["records"]
        yield from rows
        seen += len(rows)
        if seen >= result["totalRecords"]:
            return
        if not rows:
            raise RuntimeError(f"{app} returned an incomplete {endpoint}")
        page += 1


def sab_busy():
    command = r"""
import json,re,urllib.request,urllib.parse
key=re.search(r'^api_key = (.+)$',open('/config/sabnzbd.ini').read(),re.M)[1].strip()
data=urllib.parse.urlencode(dict(mode='queue',output='json',apikey=key)).encode()
q=json.load(urllib.request.urlopen('http://127.0.0.1:10097/api',data=data,timeout=15))['queue']
print(int(bool(q['slots']) or int(q.get('noofslots',0))>0))
"""
    return bool(
        int(
            kube(
                "sabnzbd",
                "exec",
                "-i",
                "deployment/sabnzbd",
                "--",
                "python3",
                "-",
                data=command,
            )
        )
    )


def torrents():
    rows = json.loads(
        kube(
            "qbittorrent",
            "exec",
            "deployment/qbittorrent",
            "-c",
            "qbittorrent",
            "--",
            "curl",
            "-fsS",
            "--max-time",
            "20",
            "http://127.0.0.1:10095/api/v2/torrents/info",
        )
    )
    if not isinstance(rows, list):
        raise ValueError("Invalid qBittorrent response")
    return rows


def scan(root, cutoff):
    files = {}
    for base in (root / "torrents", root / "usenet/completed"):
        if not base.is_dir() or base.resolve() != base:
            raise RuntimeError(f"Missing or redirected download path: {base}")

        def fail(exc):
            raise exc

        for directory, dirs, names in os.walk(base, onerror=fail):
            parent = Path(directory)
            dirs[:] = [
                d
                for d in dirs
                if not d.startswith(".")
                and d.lower() not in {"temp", "incomplete", "_unpack", "_failed"}
                and not (parent / d).is_symlink()
            ]
            for name in names:
                if name.startswith(".") or name.lower().endswith(
                    (".!qb", ".part", ".partial", ".tmp", ".crdownload")
                ):
                    continue
                p = parent / name
                s = p.lstat()
                if stat.S_ISREG(s.st_mode) and max(s.st_mtime, s.st_ctime) < cutoff:
                    files[p] = s
    return files


def classify(files, root, media, clients, busy, queue, history):
    # Protect every client-owned path regardless of seeding, paused or checking state.
    protected = set()
    for t in clients:
        path = t.get("content_path")
        if not path or not Path(path).is_absolute():
            protected.add(root / "torrents")
        else:
            protected.add(Path(path).resolve())
    if busy:
        protected.add(root / "usenet/completed")
    titles = set()
    for row in queue:
        if row.get("outputPath"):
            protected.add(Path(row["outputPath"]).resolve())
        if row.get("title"):
            titles.add(row["title"].casefold())
        if not row.get("outputPath") and not row.get("title"):
            protected.add(root)
    imports = {}
    for record in history:
        data = record["data"]
        if record["eventType"] != "downloadFolderImported" or not data.get(
            "droppedPath"
        ):
            continue
        source = Path(data["droppedPath"])
        if source in files and data.get("importedPath"):
            imports.setdefault(source, set()).add(Path(data["importedPath"]))
    findings = []
    for p, s in sorted(files.items()):
        if any(p.is_relative_to(q) or q.is_relative_to(p) for q in protected):
            continue
        if titles.intersection(part.casefold() for part in (*p.parts, p.stem)):
            continue
        status = "No matching import found"
        for dest in sorted(imports.get(p, ())):
            status = "Import recorded but library copy not verified"
            if (
                dest.is_relative_to(media)
                and dest.resolve().is_relative_to(media)
                and dest.is_file()
                and dest.stat().st_size == s.st_size
            ):
                status = "Import confirmed by history, library path and size"
                break
        findings.append(
            dict(path=str(p), bytes=s.st_size, hardlinked=s.st_nlink > 1, status=status)
        )
    return findings


def main():
    os.environ["PATH"] = "/usr/local/bin:/usr/bin:/bin"
    now = time.time()
    files = scan(ROOT, now - DAYS * 86400)
    clients = torrents()
    busy = sab_busy()
    queue = []
    history = []
    for app in ("sonarr", "radarr"):
        queue.extend(
            arr_pages(
                app,
                "queue",
                "includeUnknownMovieItems=true&includeUnknownSeriesItems=true",
            )
        )
        history.extend(
            arr_pages(
                app, "history", "eventType=3&sortKey=date&sortDirection=descending"
            )
        )
    findings = classify(files, ROOT, MEDIA, clients, busy, queue, history)
    report = dict(
        checked_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        minimum_days=DAYS,
        torrents=len(clients),
        usenet_deferred=busy,
        queued=len(queue),
        imports_checked=len(history),
        findings=findings,
    )
    with tempfile.NamedTemporaryFile(mode="w", dir=REPORT.parent, delete=False) as f:
        json.dump(report, f, indent=2)
    os.replace(f.name, REPORT)
    message = f"Download audit: {len(findings)} files for review. Report: {REPORT}"
    syslog.syslog(message)
    if findings:
        print(message, file=sys.stderr)


if __name__ == "__main__":
    main()

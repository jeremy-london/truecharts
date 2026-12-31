"""Local TrueNAS SCALE 24.04 maintenance. Run a reviewed copy outside the catalog."""

import argparse
import datetime as dt
import fcntl
import ipaddress
import json
import re
import subprocess
import sys
import syslog
import os
import time
from pathlib import Path

import yaml


def run(*args, data=None, timeout=120):
    p = subprocess.run(
        args, input=data, capture_output=True, text=True, timeout=timeout
    )
    if p.returncode:
        # Never forward raw middleware output (release values can contain secrets).
        raise RuntimeError(f"{' '.join(args[:4])} failed ({p.returncode})")
    return p.stdout.strip()


def api(method, *args, job=False):
    output = run(
        "midclt",
        "call",
        *(["-job"] if job else []),
        method,
        *(json.dumps(a) for a in args),
        timeout=1200 if job else 180,
    )
    return None if job else json.loads(output or "null")


def kube(app, *args, **kwargs):
    return run("k3s", "kubectl", "-n", "ix-" + app, *args, **kwargs)


def ready_pod(app):
    pods = json.loads(kube(app, "get", "pods", "-o", "json"))["items"]
    ready = [
        p
        for p in pods
        if not p["metadata"].get("deletionTimestamp")
        and p["metadata"]["name"].startswith(app + "-")
        and any(c["name"] == app for c in p["spec"]["containers"])
        and any(
            c["type"] == "Ready" and c["status"] == "True"
            for c in p["status"].get("conditions", [])
        )
    ]
    if len(ready) != 1:
        raise RuntimeError(f"{app}: expected one ready pod")
    return ready[0]


def wait(app):
    kube(app, "rollout", "status", "deployment/" + app, "--timeout=480s", timeout=510)
    return ready_pod(app)


def proxy_ip():
    pod = ready_pod("traefik")
    address = ipaddress.ip_address(pod["status"]["podIP"])
    if not address.is_private or address.is_loopback:
        raise ValueError("Unexpected proxy address")
    return str(address)


# Runs as the SABnzbd container user. Only the two managed keys may change.
EDIT = r"""
import os, re, sys, tempfile
from pathlib import Path
p = Path('/config/sabnzbd.ini')
if p.is_symlink():
    raise ValueError('Unexpected symlink')
old = new = p.read_text()
for key, value in [('xff_trusted_hosts',sys.argv[1]+','), ('verify_xff_header','1')]:
    new, n = re.subn('^'+key+' = .*$', key+' = '+value, new, flags=re.M)
    if n != 1:
        raise ValueError(key)
if old == new:
    print('current')
elif sys.argv[2] == 'check':
    print('stale')
else:
    with tempfile.NamedTemporaryFile(dir=p.parent, delete=False, mode='w') as f:
        f.write(new)
        f.flush()
        os.fsync(f.fileno())
    if p.read_text() != old:
        os.unlink(f.name)
        raise RuntimeError('Concurrent configuration change')
    os.replace(f.name,p)
    print('changed')
"""


def sab_config(ip, apply):
    return kube(
        "sabnzbd",
        "exec",
        "-i",
        "deployment/sabnzbd",
        "--",
        "python3",
        "-",
        ip,
        "apply" if apply else "check",
        data=EDIT,
    )


def check_route(app, address, path="/"):
    rules = json.loads(kube(app, "get", "ingress", "-o", "json"))["items"]
    host = rules[0]["spec"]["rules"][0]["host"]
    if not re.fullmatch(r"[a-zA-Z0-9.-]+", host):
        raise ValueError("Unexpected ingress hostname")
    code = run(
        "curl",
        "-ksS",
        "--noproxy",
        "*",
        "--max-time",
        "8",
        "--resolve",
        f"{host}:443:{address}",
        "-o",
        "/dev/null",
        "-w",
        "%{http_code}",
        f"https://{host}{path}",
    )
    if not 200 <= int(code) < 400:
        raise RuntimeError(f"{app}: ingress HTTP {code}")


def reconcile(apply):
    address = proxy_ip()
    ready_pod("sabnzbd")
    state = sab_config(address, apply)
    if state == "changed":
        kube("sabnzbd", "rollout", "restart", "deployment/sabnzbd")
        wait("sabnzbd")
        time.sleep(5)
        if proxy_ip() != address or sab_config(address, False) != "current":
            raise RuntimeError("SABnzbd proxy change did not persist")
    elif state != "current":
        raise RuntimeError("SABnzbd proxy configuration needs repair")
    check_route("sabnzbd", address)
    return state


def numeric(value):
    if not re.fullmatch(r"\d+(?:\.\d+)+", value):
        raise ValueError("Non-numeric version requires review")
    return tuple(map(int, value.split(".")))


def eligible(old, new, current, target):
    a, b = numeric(old), numeric(new)
    x, y = numeric(current), numeric(target)
    return a[0] == b[0] and b >= a and x[:2] == y[:2] and y > x


def chart(directory):
    files = {}
    for f in directory.rglob("*"):
        if f.is_symlink():
            raise ValueError("Unexpected chart symlink")
        if f.is_file():
            files[str(f.relative_to(directory))] = f.read_bytes()
    meta = yaml.safe_load(files.pop("Chart.yaml"))
    values = yaml.safe_load(files.pop("ix_values.yaml"))
    version = meta.pop("version")
    app = str(meta.pop("appVersion"))
    tag = str(values["image"].pop("tag"))
    return version, app, tag, (files, meta, values)


def candidate(root, release):
    name = release["name"]
    info = release["chart_metadata"]
    old, current = str(info["appVersion"]), info["version"]
    new, target = release["human_latest_version"].rsplit("_", 1)
    if not eligible(old, new, current, target):
        raise ValueError("Major upgrade, downgrade or non-patch chart change")
    before = chart(Path(release["path"]) / "charts" / current)
    after = chart(root / target)
    if (
        before[:2] != (current, old)
        or after[:2] != (target, new)
        or before[3] != after[3]
        or before[2] == after[2]
    ):
        raise ValueError("Chart changed beyond image and versions")
    image = release["config"]["image"]
    repo = after[3][2]["image"]["repository"]
    if image["repository"] != repo or str(image["tag"]) != before[2]:
        raise ValueError(f"{name}: image override")
    if not re.fullmatch(
        r"v?\d+(?:\.\d+)+(?:-alpine)?(?:@sha256:[0-9a-f]{64})?", after[2]
    ):
        raise ValueError("Unrecognized image tag")
    if after[2].split("@")[0].removeprefix("v").removesuffix("-alpine") != new:
        raise ValueError("Tag does not match app version")
    return target, repo + ":" + after[2]


def expired(names, now):
    for name in names:
        if re.fullmatch(r"chartguard-\d{14}", name):
            created = dt.datetime.strptime(name, "chartguard-%Y%m%d%H%M%S")
            if now - created >= dt.timedelta(days=3):
                yield name


def cleanup(dataset):
    for name in expired(api("kubernetes.list_backups"), dt.datetime.utcnow()):
        api("kubernetes.delete_backup", name)
    snapshots = run("zfs", "list", "-H", "-t", "snapshot", "-o", "name", "-r", dataset)
    for snap in snapshots.splitlines():
        base, label = snap.split("@")
        if base == dataset and list(expired([label], dt.datetime.utcnow())):
            run("zfs", "destroy", "-r", snap)


def backup(dataset):
    label = dt.datetime.utcnow().strftime("chartguard-%Y%m%d%H%M%S")
    run("zfs", "snapshot", "-r", dataset + "@" + label)
    api("kubernetes.backup_chart_releases", label, job=True)
    if label not in api("kubernetes.list_backups"):
        raise RuntimeError("Missing pre-upgrade chart backup")


def deploy(config, apply):
    catalog, dataset = config["catalog"], config["dataset"]
    if apply:
        api("catalog.sync", catalog, job=True)
    root = Path(
        next(c["location"] for c in api("catalog.query") if c["label"] == catalog)
    )
    apps = config["apps"]
    pending = []
    for r in api("chart.release.query"):
        name = r["name"]
        if (
            r["catalog"] != catalog
            or name not in apps
            or r["catalog_train"] != apps[name]
            or not r["update_available"]
            or r["status"] != "ACTIVE"
        ):
            continue
        try:
            target, image = candidate(root / apps[name] / name, r)
        except ValueError as e:
            print(f"Manual review: {name}: {e}", file=sys.stderr)
            continue
        pending.append((name, target, image))
    print("Eligible:", [p[0] for p in pending])
    if not pending or not apply:
        return
    pool = dataset.split("/")[0]
    health, used = run("zpool", "list", "-Hp", "-o", "health,capacity", pool).split()
    if health != "ONLINE" or int(used.rstrip("%")) >= 80:
        raise RuntimeError("Pool needs attention before upgrades")
    backup(dataset)
    for name, target, image in pending:
        print(f"Upgrading {name} to {target}", file=sys.stderr, flush=True)
        run("k3s", "crictl", "pull", image, timeout=900)
        api("chart.release.upgrade", name, {"item_version": target}, job=True)
        wait(name)
        time.sleep(20)
        pod = ready_pod(name)
        if not any(c["image"] == image for c in pod["spec"]["containers"]):
            raise RuntimeError(f"{name}: unexpected deployed image")
        if any(c.get("restartCount", 0) for c in pod["status"]["containerStatuses"]):
            raise RuntimeError(f"{name}: restarted during rollout")
        live = api("chart.release.query", [["id", "=", name]])[0]
        if live["status"] != "ACTIVE" or live["chart_metadata"]["version"] != target:
            raise RuntimeError(f"{name}: release did not become active at {target}")
        if name in {"traefik", "sabnzbd"}:
            reconcile(True)
        if name == "traefik":
            check_route(name, proxy_ip(), "/dashboard/")
        if name == "cloudflared":
            if "Registered tunnel connection" not in kube(
                name, "logs", pod["metadata"]["name"], "--tail=100"
            ):
                raise RuntimeError("Cloudflared did not register")
        print(f"{name} ready", file=sys.stderr)


def main():
    os.environ["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["proxy", "deploy", "cleanup"])
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    config = json.loads(Path(__file__).with_suffix(".json").read_text())
    with open("/run/truecharts-maintenance.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.mode == "proxy":
            print(reconcile(args.apply))
        elif args.mode == "deploy":
            deploy(config, args.apply)
        elif args.apply:
            cleanup(config["dataset"])
        syslog.syslog(f"TrueCharts {args.mode} completed")


if __name__ == "__main__":
    try:
        main()
    except BlockingIOError:
        print("Another maintenance task is running, skipped")
    except Exception as error:
        syslog.syslog(syslog.LOG_ERR, f"TrueCharts maintenance failed: {error}")
        raise

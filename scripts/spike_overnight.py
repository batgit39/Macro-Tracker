"""Test the Phase 0 Worker the way one person would use it.

Sends a small burst of 3 to 5 mixed requests at once, as the app does when it
opens, then waits 20 to 40 minutes. The wait gives Cloudflare time to drop the
Worker instance, so most bursts start on a new one, which is the slow case.

The question is how many requests Cloudflare stops for going over the CPU limit
(error 1102). Requests are never retried here, so no failure is hidden.

Commands:

- ``run``     send bursts until a given time, adding one line per request to a file
- ``report``  count the failures and summarise CPU time

A tail runs around each burst to collect CPU times. It is a bonus: if it fails,
the results of the requests are still recorded.

Uses only the standard library.
"""

import argparse
import json
import os
import random
import re
import signal
import statistics
import subprocess
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import spike_load

KINDS = ("read", "write", "week_sql", "mcp")
# The tail can take over ten seconds to connect, and events arrive late.
TAIL_MARGIN_SECONDS = 15


def send_one(base: str, token: str, kind: str, n: str) -> dict:
    """Send one request and describe what came back."""
    tag = f"kind={kind}&n={n}"
    notes = f"{base}/api/spike/notes?{tag}"
    started = time.time()
    if kind == "read":
        status, text = spike_load.send(notes, token)
    elif kind == "write":
        status, text = spike_load.send(notes, token, {"text": f"overnight {n}"})
    elif kind == "week_sql":
        url = f"{base}/api/spike/week?end={spike_load.LAST_DAY}&{tag}"
        status, text = spike_load.send(url, token)
    else:
        status, text = spike_load.save_note(f"{base}/mcp?{tag}", token, f"overnight {n}")
    ok = 200 <= status < 300
    # Only look for Cloudflare's error code in a failed response.
    code = None if ok else re.search(r"\b1\d{3}\b", text)
    return {
        "at": datetime.fromtimestamp(started).isoformat(timespec="seconds"),
        "kind": kind, "n": n, "status": status, "ok": ok,
        "cf_error": code.group() if code else None,
        "detail": None if ok else text[:300],
        "seconds": round(time.time() - started, 2),
        "served": spike_load.served(),
    }


def burst(base: str, token: str, number: int, out: Path) -> None:
    """Send one burst with a tail around it, and save every result."""
    size = random.randint(3, 5)
    kinds = random.sample(KINDS, min(size, len(KINDS)))
    kinds += random.choices(KINDS, k=size - len(kinds))
    ids = [f"{int(time.time())}-{number}-{i}" for i in range(size)]

    # Its own process group, so stopping it also stops wrangler's children.
    collector = Path(spike_load.__file__)
    tail = subprocess.Popen(
        f"npx wrangler tail macro-tracker-spike --format json 2>/dev/null | "
        f"'{sys.executable}' '{collector}' collect '{out}.tail'",
        shell=True, cwd=spike_load.ROOT, start_new_session=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        time.sleep(TAIL_MARGIN_SECONDS)
        with ThreadPoolExecutor(size) as pool:
            jobs = [pool.submit(send_one, base, token, k, n) for k, n in zip(kinds, ids)]
            results = [job.result() for job in jobs]
        with out.open("a") as file:
            for result in results:
                file.write(json.dumps({"burst": number, **result}) + "\n")
        time.sleep(TAIL_MARGIN_SECONDS)
    finally:
        for stop in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(tail.pid, stop)
            except (ProcessLookupError, PermissionError):
                break  # everything in the group has already gone
            time.sleep(3)
        tail.wait()
    failed = sum(not result["ok"] for result in results)
    new = sum(result["served"] == 1 for result in results)
    print(f"{datetime.now():%H:%M:%S} burst {number}: {size} sent, {failed} failed, "
          f"{new} on a new instance", flush=True)


def wait_until(moment: datetime) -> None:
    """Sleep in short steps, so the clock stays right even if the Mac sleeps."""
    while datetime.now() < moment:
        time.sleep(min(15, max(0.1, (moment - datetime.now()).total_seconds())))


def run(base: str, out: Path, until: datetime) -> None:
    """Send bursts until the end time."""
    token = spike_load.read_token()
    print(f"Running until {until:%a %H:%M}", flush=True)
    number = 1
    while datetime.now() < until:
        try:
            burst(base, token, number, out)
        except Exception as error:  # one bad burst must not end the night
            print(f"{datetime.now():%H:%M:%S} burst {number} broke: {error!r}", flush=True)
        number += 1
        wait_until(min(until, datetime.now() + timedelta(minutes=random.uniform(20, 40))))
    print("Finished", flush=True)


def report(out: Path) -> None:
    """Print the failures, then CPU time on new and running instances."""
    sent = [json.loads(line) for line in out.read_text().splitlines()]
    bursts = defaultdict(list)
    for result in sent:
        bursts[result["burst"]].append(result)
    print(f"{sent[0]['at']} to {sent[-1]['at']}: {len(sent)} requests in {len(bursts)} bursts")
    print(f"error 1102:                   {sum(r['cf_error'] == '1102' for r in sent)}")
    print(f"no connection (not counted):  {sum(r['status'] == 0 for r in sent)}")
    print("other failures:               "
          f"{sum(not r['ok'] and r['status'] != 0 and r['cf_error'] != '1102' for r in sent)}")
    print(f"requests on a new instance:   {sum(r['served'] == 1 for r in sent)}")
    print("bursts with a new instance:   "
          f"{sum(any(r['served'] == 1 for r in b) for b in bursts.values())} of {len(bursts)}")
    starts = [datetime.fromisoformat(b[0]["at"]) for b in bursts.values()]
    gaps = [(b - a).total_seconds() / 60 for a, b in zip(starts, starts[1:])]
    if gaps:
        print(f"minutes between bursts:       {min(gaps):.0f} to {max(gaps):.0f}")
    print("slowest response:             "
          f"{max(r['seconds'] for r in sent):.1f} s")
    for result in sent:
        if not result["ok"]:
            print("FAILED", json.dumps(result))

    tail_file, tail = Path(f"{out}.tail"), {}
    if tail_file.exists():
        events = [json.loads(line) for line in tail_file.read_text().splitlines()]
        tail = {event["n"]: event for event in events}
    print(f"\nCPU ms, for the {sum(r['n'] in tail for r in sent)} requests the tail caught")
    groups, outcomes = defaultdict(list), Counter()
    for result in sent:
        event = tail.get(result["n"])
        if event:
            outcomes[event["outcome"]] += 1
            instance = "new" if result["served"] == 1 else "running"
            groups[result["kind"], instance].append(event["cpu_ms"] or 0)
    for (kind, instance), cpu in sorted(groups.items()):
        print(f"{kind:9} {instance:8} {len(cpu):3}  median {statistics.median(cpu):5.0f}  "
              f"max {max(cpu):5.0f}")
    print(f"outcomes: {dict(outcomes)}")


def main() -> None:
    """Parse the command line and run one command."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    run_parser = commands.add_parser("run")
    run_parser.add_argument("base")
    run_parser.add_argument("out", type=Path)
    run_parser.add_argument("--until", type=datetime.fromisoformat, required=True,
                            help="local time, such as 2026-01-01T08:00")
    commands.add_parser("report").add_argument("out", type=Path)
    args = parser.parse_args()
    if args.command == "run":
        run(args.base.rstrip("/"), args.out.resolve(), args.until)
    else:
        report(args.out)


if __name__ == "__main__":
    main()

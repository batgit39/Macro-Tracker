"""Seed, check and measure the Phase 0 spike.

Commands:

- ``seed``     print SQL for 14 made-up days, to load with ``wrangler d1 execute``
- ``check``    run the pass/fail checks against a running Worker
- ``load``     send requests of each kind, one lane per kind, all lanes at once
- ``collect``  read ``wrangler tail --format json`` on stdin and keep only the
  path, outcome and timings, so no header is ever written to disk
- ``report``   summarise what ``collect`` saved

The token is read from ``.dev.vars``. It is never printed.

Uses only the standard library.
"""

import argparse
import json
import random
import statistics
import sys
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent
LAST_DAY = date(2026, 1, 14)  # fixed, so every run sees the same data
PROTOCOL = "2026-07-28"

# A rough amount per entry for each of the 18 nutrients in SPEC.md section 5.
NUTRIENTS = {
    "kcal": 250, "protein": 16, "carbs": 24, "fat": 9, "sat_fat": 3, "sugars": 6,
    "fibre": 4, "sodium": 320, "potassium": 400, "calcium": 130, "iron": 1.6,
    "magnesium": 45, "zinc": 1.4, "vit_a": 90, "vit_c": 10, "vit_d": 1.5,
    "vit_b12": 0.5, "folate": 45,
}
OFTEN_UNKNOWN = {"vit_a", "vit_c", "vit_d", "vit_b12", "folate", "magnesium", "zinc"}


def seed() -> None:
    """Print inserts for 14 days of 8 entries, leaving some values unknown."""
    rng = random.Random(0)
    entries, nutrients = [], []
    for index in range(14 * 8):
        entry_id = index + 1
        day = LAST_DAY - timedelta(days=13 - index // 8)
        entries.append(f"({entry_id},'{day}','Demo food {index % 8 + 1}')")
        for key, typical in NUTRIENTS.items():
            if key in OFTEN_UNKNOWN and rng.random() < 0.1:
                continue  # no row means unknown
            nutrients.append(f"({entry_id},'{key}',{typical * rng.uniform(0.5, 1.5):.2f})")
    print("DELETE FROM spike_entry_nutrients;\nDELETE FROM spike_entries;")
    print(f"INSERT INTO spike_entries (id, local_day, label) VALUES {','.join(entries)};")
    for i in range(0, len(nutrients), 500):
        print(
            "INSERT INTO spike_entry_nutrients (entry_id, nutrient, amount) VALUES "
            f"{','.join(nutrients[i:i + 500])};"
        )


def read_token() -> str:
    """Read SPIKE_TOKEN from .dev.vars."""
    for line in (ROOT / ".dev.vars").read_text().splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "SPIKE_TOKEN":
            return value.strip().strip('"')
    sys.exit("SPIKE_TOKEN is missing from .dev.vars")


def send(url: str, token: str | None, body: dict | None = None, headers: dict | None = None):
    """Send one request. Return the status and the response text."""
    all_headers = {"User-Agent": "macro-tracker-spike/0", **(headers or {})}
    if token:
        all_headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        all_headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=all_headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode(errors="replace")


def mcp(url: str, token: str | None, method: str, params: dict):
    """Send one modern, stateless MCP request."""
    headers = {
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": PROTOCOL,
        "Mcp-Method": method,
    }
    if "name" in params:
        headers["Mcp-Name"] = params["name"]
    meta = {
        "io.modelcontextprotocol/protocolVersion": PROTOCOL,
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {"_meta": meta, **params}}
    return send(url, token, body, headers)


def save_note(url: str, token: str | None, text: str):
    """Call the spike's MCP tool."""
    return mcp(url, token, "tools/call", {"name": "save_note", "arguments": {"text": text}})


def check(base: str) -> None:
    """Run every check and exit with an error if one fails."""
    token = read_token()
    marker = f"check {time.time_ns()}"
    failed = False

    def expect(name: str, passed: bool, detail: str = "") -> None:
        nonlocal failed
        failed |= not passed
        print(f"{'PASS' if passed else 'FAIL'}  {name}{'' if passed else '  ' + detail[:400]}")

    notes, week = f"{base}/api/spike/notes", f"{base}/api/spike/week?end={LAST_DAY}"
    status, text = send(notes, token, {"text": marker})
    expect("Flask saves a row", status == 201, f"{status} {text}")
    status, text = send(notes, token)
    expect("Flask reads the same row back", status == 200 and marker in text, f"{status} {text}")

    for name, bad in (("no token", None), ("a wrong token", "wrong")):
        for path, result in (
            ("Flask", send(notes, bad)),
            ("MCP", save_note(f"{base}/mcp", bad, marker)),
        ):
            expect(f"{path} refuses {name}", result[0] == 401, str(result))

    status, text = mcp(f"{base}/mcp", token, "tools/list", {})
    expect("MCP lists its tool", status == 200 and "save_note" in text, f"{status} {text}")
    status, text = save_note(f"{base}/mcp", token, marker + " mcp")
    expect("MCP saves and reads a row", status == 200 and marker + " mcp" in text, f"{status} {text}")

    # Older clients open with a handshake instead of the stateless form.
    status, text = send(
        f"{base}/mcp", token,
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "spike", "version": "0"}}},
        {"Accept": "application/json, text/event-stream"},
    )
    expect("MCP accepts an older client", status == 200 and "serverInfo" in text, f"{status} {text}")

    by_sql, by_rows = send(week, token), send(week + "&mode=rows", token)
    expect("Week summary has 7 days", by_sql[0] == 200
           and len(json.loads(by_sql[1])["this_week"]["days"]) == 7, str(by_sql))
    expect("Both week versions agree", by_rows[0] == 200 and _close(by_sql[1], by_rows[1]),
           str(by_rows))
    sys.exit(failed)


def _close(left: str, right: str) -> bool:
    """Compare two summaries, allowing for rounding in the last decimal."""
    def same(a, b) -> bool:
        if isinstance(a, dict) and isinstance(b, dict):
            return a.keys() == b.keys() and all(same(a[k], b[k]) for k in a)
        return a == b or abs(a - b) < 0.11
    return same(json.loads(left), json.loads(right))


def load(base: str, count: int) -> None:
    """Send ``count`` requests of each kind. Each kind runs in its own lane."""
    token = read_token()
    notes, week = f"{base}/api/spike/notes", f"{base}/api/spike/week?end={LAST_DAY}"
    kinds = {
        "read": lambda n: send(f"{notes}?kind=read&n={n}", token),
        "write": lambda n: send(f"{notes}?kind=write&n={n}", token, {"text": f"load {n}"}),
        "week_sql": lambda n: send(f"{week}&kind=week_sql&n={n}", token),
        "week_rows": lambda n: send(f"{week}&mode=rows&kind=week_rows&n={n}", token),
        "mcp": lambda n: save_note(f"{base}/mcp?kind=mcp&n={n}", token, f"load {n}"),
    }

    def lane(kind: str) -> str:
        started = time.monotonic()
        statuses = Counter(kinds[kind](n)[0] for n in range(count))
        return f"{kind:10} {dict(statuses)}  {time.monotonic() - started:.0f} s"

    with ThreadPoolExecutor(len(kinds)) as pool:
        for line in pool.map(lane, kinds):
            print(line)


def collect(out: Path) -> None:
    """Turn the tail's stream of JSON objects into one safe line per request."""
    decoder, buffer = json.JSONDecoder(), ""
    with out.open("a") as file:
        for line in sys.stdin:
            buffer = (buffer + line).lstrip()
            # Objects are printed over many lines, so only try at a closing brace.
            if not line.startswith("}") and not line.rstrip().endswith("}"):
                continue
            try:
                event, end = decoder.raw_decode(buffer)
            except json.JSONDecodeError:
                continue
            buffer = buffer[end:]
            url = urlsplit(((event.get("event") or {}).get("request") or {}).get("url", ""))
            query = parse_qs(url.query)
            file.write(json.dumps({
                "at": event.get("eventTimestamp"),
                "path": url.path,
                "kind": query.get("kind", [None])[0],
                "n": query.get("n", [None])[0],
                "outcome": event.get("outcome"),
                "cpu_ms": event.get("cpuTime"),
                "wall_ms": event.get("wallTime"),
            }) + "\n")
            file.flush()


def report(path: Path) -> None:
    """Print CPU time per kind, and every request that didn't end normally."""
    kinds = defaultdict(list)
    for line in path.read_text().splitlines():
        event = json.loads(line)
        if event["kind"]:
            kinds[event["kind"]].append(event)
    print(f"{'kind':10} {'count':>5} {'median':>7} {'p95':>6} {'max':>6} {'>10ms':>6}  outcomes")
    for kind, events in sorted(kinds.items()):
        cpu = sorted(e["cpu_ms"] for e in events if e["cpu_ms"] is not None)
        outcomes = dict(Counter(e["outcome"] for e in events))
        if len(cpu) < 2:
            print(f"{kind:10} {len(events):5}  no CPU times  {outcomes}")
            continue
        p95 = statistics.quantiles(cpu, n=20, method="inclusive")[-1]
        over = sum(value > 10 for value in cpu)
        print(f"{kind:10} {len(events):5} {statistics.median(cpu):7.1f} {p95:6.1f} "
              f"{cpu[-1]:6.1f} {over:6}  {outcomes}")


def main() -> None:
    """Parse the command line and run one command."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("seed")
    commands.add_parser("check").add_argument("base")
    load_parser = commands.add_parser("load")
    load_parser.add_argument("base")
    load_parser.add_argument("--count", type=int, default=120)
    for name in ("collect", "report"):
        commands.add_parser(name).add_argument("file", type=Path)
    args = parser.parse_args()
    if args.command == "seed":
        seed()
    elif args.command == "check":
        check(args.base.rstrip("/"))
    elif args.command == "load":
        load(args.base.rstrip("/"), args.count)
    elif args.command == "collect":
        collect(args.file)
    else:
        report(args.file)


if __name__ == "__main__":
    main()

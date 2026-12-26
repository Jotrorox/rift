#!/usr/bin/env python3
"""Play a real world through two proxies using an intermediate protocol.

    python3 tests/pumpkin_matrix.py --binary ./rift
    python3 tests/pumpkin_matrix.py --binary ./rift --pair 777 335
    python3 tests/pumpkin_matrix.py --binary ./rift --full

The client uses C, the two proxies speak B to each other, and the second
proxy connects to Pumpkin at its native release. This exercises the
return journey for converted terrain, entities, registries and controls.
It supplements the independent peers in translate_matrix.py.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import time
import traceback

import protodef
from bench import metrics
from minecraft import PUMPKIN, download, play, process, pumpkin_config, status_ready, unused_port, wait_ready
from proxy import proxy
from pumpkin import MIN_COLUMNS, PROTOCOL, check_packets
from translate_matrix import metrics_port, network, pairs, selection, verify_drained


def exercise(binary, backend, cases, jobs):
    upstream = f"""return {{
        listeners = {{ public = "127.0.0.1:0" }},
        backends = {{ world = {{ address = "127.0.0.1:{backend}", version = {PROTOCOL} }} }},
        routes = {{ public = "world" }},
        metrics = "127.0.0.1:0",
    }}"""
    failures = 0
    total = 0
    with proxy(binary, upstream) as (middle, upstream_log):
        routes = network({b: middle for _, b in cases})
        with proxy(binary, routes) as (front, client_log):
            def visit(case):
                client, bridge = case
                frames = []
                try:
                    chunks, _ = play(front, f"M{client}_{bridge}", client, pumpkin=True,
                                     hostname=f"v{bridge}.matrix.test", min_columns=MIN_COLUMNS, frames=frames)
                    return chunks, check_packets(client, frames), None
                except Exception:
                    return 0, 0, traceback.format_exc()

            with ThreadPoolExecutor(max_workers=jobs) as workers:
                for (client, bridge), (chunks, frames, error) in zip(cases, workers.map(visit, cases), strict=True):
                    route = f"{client} -> {bridge} -> {PROTOCOL}"
                    if error:
                        failures += 1
                        print(f"FAILED {route}\n{error}", flush=True)
                    else:
                        total += frames
                        print(f"ok {route}, {chunks} chunks, {frames} decoded packets", flush=True)
            if failures:
                for name, log in (("front", client_log), ("upstream", upstream_log)):
                    samples = metrics(metrics_port(log))
                    print(name, {k: v for k, v in samples.items()
                                 if k.startswith(("rift_login_", "rift_backend_timeouts_total"))})
                print(client_log()[-1500:], upstream_log()[-1500:])
                raise SystemExit(f"{failures}/{len(cases)} real-world routes failed")
            verify_drained(metrics_port(client_log), len(cases))
            verify_drained(metrics_port(upstream_log), sum(b != PROTOCOL for _, b in cases))
    return total


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--jobs", type=int, default=4, choices=range(1, 13))
    subset = parser.add_mutually_exclusive_group()
    subset.add_argument("--full", action="store_true", help="all 1,722 routes, default is 42 long routes")
    subset.add_argument("--pair", type=int, action="append", nargs=2, metavar=("CLIENT", "BRIDGE"))
    subset.add_argument("--versions", type=selection, action="append", help="e.g. 335,763-777")
    args = parser.parse_args()
    if not __debug__ or not PUMPKIN:
        parser.error("use Python with assertions enabled on Linux x86-64 or macOS arm64")
    args.smoke = not (args.full or args.pair or args.versions)
    try:
        cases = pairs(args)
    except ValueError as error:
        parser.error(str(error))
    if len(set(map(tuple, cases))) != len(cases):
        parser.error("choose distinct pairs for simultaneous players")
    for client, _ in cases:
        protodef.schema_for(client)
    binary = args.binary.resolve(strict=True)
    server = download(PUMPKIN)
    start = time.monotonic()
    with tempfile.TemporaryDirectory() as work:
        directory = Path(work)
        backend = unused_port()
        (directory / "pumpkin.toml").write_text(pumpkin_config(backend, True, "matrix"))
        with process([server], directory, "server.log", server=True) as game:
            log = directory / "server.log"
            try:
                wait_ready(game, lambda: status_ready(backend, PROTOCOL), log)
                total = exercise(binary, backend, cases, args.jobs)
            except (Exception, SystemExit):
                print(log.read_text(errors="replace")[-1500:])
                raise
    print(f"PASS: {len(cases)} real-world routes, {total} decoded packets in {time.monotonic() - start:.1f}s")


if __name__ == "__main__":
    main()

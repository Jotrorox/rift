#!/usr/bin/env python3
"""Run the independent loopback suites against the built executables."""

import argparse
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
MOCK_SESSION = {"login", "proxy", "session_gyr", "player_network"}
CLUSTER_FIXTURE = {"cluster_integrity", "cluster_grace"}
WIRE = [
    ("protocol_wire",),
    ("proxy",),
    ("login",),
    ("operations",),
    ("stress", "--players", "64"),
    ("session_gyr",),
    ("harness_gyr",),
    ("network_wire",),
    ("network_gyr",),
    ("network_gyr", "--translated"),
    ("network_gyr_preflight",),
    ("bungeecord_wire",),
    ("translate_wire",),
    ("translate_matrix",),
    ("translate_flatten",),
    ("translate_caves",),
    ("translate_wild",),
    ("translate_trails",),
    ("translate_trials",),
    ("translate_armored",),
    ("translate_standins",),
    ("script_gyr",),
    ("script_gyr_components",),
    ("plugins_persistent",),
    ("plugin_controls",),
    ("plugin_limits",),
    ("private_stores",),
    ("presentation_gyr",),
    ("permissions_gyr",),
    ("permissions_capacity",),
    ("permissions_history",),
    ("permissions_lua",),
    ("admin_gyr",),
    ("console_reload",),
    ("operator_records",),
    ("runtime_parity",),
    ("admin_parity",),
    ("admin_live",),
    ("admin_definitions",),
    ("managed_gyr",),
    ("managed_files",),
    ("managed_recovery",),
    ("managed_resize",),
    ("database_gyr",),
    ("host_services",),
    ("s3_gyr",),
]
QUIC = [
    ("hostcli",),
    ("bus_gyr",),
    ("broker_capacity",),
    ("instance_logins",),
    ("managed_permissions",),
    ("cluster_gyr",),
    ("permissions_gyr_bus",),
    ("permissions_parity",),
    ("permissions_replicated",),
    ("network_gyr_cluster",),
    ("managed_peers",),
    ("node_agent",),
    ("managed_files", "--quic"),
    ("managed_recovery", "--quic"),
    ("cluster_configuration",),
    ("cluster_storage",),
    ("cluster_bootstrap",),
    ("cluster_directory",),
    ("cluster_replication",),
    ("private_stores", "--quic"),
    ("cluster_membership",),
    ("cluster_integrity",),
    ("cluster_grace",),
    ("cluster_payloads",),
    ("cluster_operations",),
    ("cluster_streams",),
    ("managed_groups",),
    ("managed_hosts",),
    ("managed_registry",),
    ("status_cluster",),
    ("player_network",),
    ("managed_fleet",),
    ("templates_gyr",),
    ("s3_gyr", "--tls"),
    ("host_services_cluster",),
    ("decisions_gyr",),
    ("permissions_backends",),
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / ("rift.exe" if os.name == "nt" else "rift"))
    parser.add_argument("--session-binary", type=Path, help="login fixture built by make session-test")
    parser.add_argument("--quic", action="store_true", help="run the optional QUIC and Raft suites only")
    parser.add_argument("--only", nargs="+", help="select one or more suite names")
    args = parser.parse_args()
    if sys.version_info < (3, 11) or not __debug__:
        parser.error("use Python 3.11+ with assertions enabled")
    binary = args.binary.resolve(strict=True)
    suites = QUIC if args.quic else WIRE
    if args.only:
        unknown = set(args.only) - {name for name, *_ in suites}
        if unknown:
            parser.error("unknown suite: " + ", ".join(sorted(unknown)))
        suites = [suite for suite in suites if suite[0] in args.only]
    fixture = args.session_binary or binary.with_name("rift-session-test" + binary.suffix)
    if any(name in MOCK_SESSION or name in CLUSTER_FIXTURE for name, *_ in suites) and not fixture.is_file():
        parser.error("run make session-test or pass --session-binary for the mock online-login suites")
    # Run each case in a fresh interpreter, with no inherited proxy settings.
    env = {k: v for k, v in os.environ.items() if not k.startswith("RIFT_")}
    failed = []
    for name, *flags in suites:
        label = " ".join((name, *flags))
        print(f"\n--- {label} ---", flush=True)
        started = time.monotonic()
        if name == "harness_gyr":
            # The authenticated, headless and Velocity drivers have independent
            # offline checks. These need no game files, accounts or Java.
            command = [sys.executable, "-u", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"]
        else:
            script = ROOT / "tests" / (name + ".py")
            exe = fixture.resolve() if name in MOCK_SESSION else binary
            command = [sys.executable, "-u", script, "--binary", exe, *flags]
            if name in CLUSTER_FIXTURE:
                command.extend(["--fixture", str(fixture.resolve())])
        result = subprocess.run(command, cwd=ROOT, env=env)
        if result.returncode:
            failed.append(label)
        print(f"{label} finished in {time.monotonic() - started:.1f}s", flush=True)
    print(f"\n{len(suites) - len(failed)} of {len(suites)} suites passed", flush=True)
    if failed:
        sys.exit("Failed: " + ", ".join(failed))


if __name__ == "__main__":
    main()

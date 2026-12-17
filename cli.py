import argparse
import asyncio
import getpass
import json
import shlex
import sys

SOCKET_PATH = "/tmp/qemu-boot-inspector.sock"
SSH_DIAGNOSTICS = ("time", "blame", "critical-chain", "dmesg", "modules")


async def send_command(payload: dict) -> dict:
    reader, writer = await asyncio.open_unix_connection(SOCKET_PATH)
    writer.write((json.dumps(payload) + "\n").encode("utf-8"))
    await writer.drain()
    line = await reader.readline()
    writer.close()
    await writer.wait_closed()
    return json.loads(line.decode("utf-8"))


async def tail_events(from_seq: int = 0) -> None:
    reader, writer = await asyncio.open_unix_connection(SOCKET_PATH)
    sub_req = {"cmd": "subscribe", "from_seq": from_seq}
    writer.write((json.dumps(sub_req) + "\n").encode("utf-8"))
    await writer.drain()

    print(f"--- Subscribed to daemon (replaying from seq {from_seq}) ---")
    try:
        while line := await reader.readline():
            ev = json.loads(line.decode("utf-8"))
            seq = ev.get("seq", "-")
            ts = ev.get("timestamp_ms", 0.0)
            stage = ev.get("stage", "?").upper()
            src = ev.get("source", "?")
            etype = ev.get("event_type", "log")
            data = ev.get("data")

            if etype == "stage_change":
                print(f"\n>>> [{ts:8.2f} ms] STAGE TRANSITION -> {stage} <<<\n")
            else:
                print(f"#{seq:<4} [{ts:8.2f} ms] [{stage:<10}] ({src}) {data}")
    except asyncio.CancelledError:
        pass
    finally:
        writer.close()


async def main() -> None:
    parser = argparse.ArgumentParser(description="QEMU Boot Inspector CLI")
    sub = parser.add_subparsers(dest="action", required=True)

    start_p = sub.add_parser("start", help="Tell daemon to launch QEMU")
    start_p.add_argument("--cmd", required=True, help="QEMU command string (without -qmp/-serial)")

    watch_p = sub.add_parser("watch", help="Replay past events and stream live boot logs")
    watch_p.add_argument("--from-seq", type=int, default=0, help="Replay starting after sequence ID")

    hmp_p = sub.add_parser("hmp", help="Send an HMP command to running QEMU")
    hmp_p.add_argument("command", help="HMP command, e.g. 'info registers' or 'info block'")

    ssh_p = sub.add_parser(
        "ssh", help="Collect guest boot diagnostics over SSH"
    )
    ssh_p.add_argument("--user", required=True, help="Guest SSH username")
    ssh_p.add_argument("--host", default="localhost", help="SSH host (default: localhost)")
    ssh_p.add_argument("--port", type=int, default=2222, help="SSH port (default: 2222)")
    ssh_p.add_argument(
        "--diagnostic",
        choices=("all", *SSH_DIAGNOSTICS),
        default="all",
        help="Diagnostic to run (default: all)",
    )

    sub.add_parser("summary", help="Get current boot stage timestamps")

    args = parser.parse_args()

    if args.action == "start":
        res = await send_command({"cmd": "start_qemu", "qemu_cmd": shlex.split(args.cmd)})
        print(json.dumps(res, indent=2))
    elif args.action == "watch":
        await tail_events(args.from_seq)
    elif args.action == "hmp":
        res = await send_command({"cmd": "hmp", "command": args.command})
        print(json.dumps(res, indent=2))
    elif args.action == "ssh":
        diagnostics = (
            list(SSH_DIAGNOSTICS)
            if args.diagnostic == "all"
            else [args.diagnostic]
        )
        password = getpass.getpass(f"SSH password for {args.user}@{args.host}: ")
        try:
            res = await send_command(
                {
                    "cmd": "ssh",
                    "host": args.host,
                    "port": args.port,
                    "user": args.user,
                    "password": password,
                    "diagnostics": diagnostics,
                }
            )
        finally:
            del password
        print(json.dumps(res, indent=2))
        if res.get("result", {}).get("status") != "ok":
            sys.exit(1)
    elif args.action == "summary":
        res = await send_command({"cmd": "summary"})
        print(json.dumps(res, indent=2))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except FileNotFoundError:
        print(f"Error: Daemon socket not found at {SOCKET_PATH}. Is backend/daemon.py running?", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        pass

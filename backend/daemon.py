import asyncio
import json
import os
import re
import time
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import asyncssh

SOCKET_PATH = "/tmp/qemu-boot-inspector.sock"
WORK_DIR = Path("/tmp/qemu-inspector")
SSH_DIAGNOSTICS = {
    "time": "systemd-analyze time",
    "blame": "systemd-analyze blame",
    "critical-chain": "systemd-analyze critical-chain",
    "dmesg": "dmesg -T",
    "modules": "lsmod",
}
SSH_USER_RE = re.compile(r"[A-Za-z0-9._-]+")
SSH_HOST_RE = re.compile(r"[A-Za-z0-9.:-]+")

# Matches ANSI CSI/OSC escape sequences emitted by UEFI (AAVMF) and GRUB
ANSI_ESCAPE_RE = re.compile(r"\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


@dataclass
class BootEvent:
    seq: int
    timestamp_ms: float
    stage: str
    source: str  # "daemon" | "serial" | "qmp" | "qemu_stderr" | "ssh"
    event_type: str  # "log" | "stage_change" | "qmp_event" | "status" | "ssh_diagnostic"
    data: Any


class StageDetector:
    """Simple regex-based state machine tracking Linux boot stages."""

    STAGE_RULES: list[tuple[str, re.Pattern[str]]] = [
        ("bootloader", re.compile(r"(GNU GRUB|EFI stub:|Loading Linux)", re.I)),
        ("kernel", re.compile(r"Linux version \d+\.\d+", re.I)),
        (
            "initramfs",
            re.compile(
                r"(Unpacking initramfs|dracut:|systemd\[\d+\]: systemd .* running in system mode)",
                re.I,
            ),
        ),
        (
            "userspace",
            re.compile(r"(Reached target .*Multi-User|login:|Welcome to )", re.I),
        ),
    ]

    def __init__(self) -> None:
        self.current_stage = "firmware"
        self.stage_timestamps: dict[str, float] = {"firmware": 0.0}

    def inspect_line(self, line: str, elapsed_ms: float) -> str | None:
        for stage_name, pattern in self.STAGE_RULES:
            if stage_name not in self.stage_timestamps and pattern.search(line):
                self.current_stage = stage_name
                self.stage_timestamps[stage_name] = elapsed_ms
                return stage_name
        return None


class BootSession:
    """Buffers events in memory, writes to disk, and broadcasts to live clients."""

    def __init__(self, session_dir: Path) -> None:
        self.session_dir = session_dir
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.session_dir / "events.ndjson"
        self._log_file = open(self.log_path, "a", encoding="utf-8")

        self.start_time = time.monotonic()
        self.seq_counter = 0
        self.buffer: deque[BootEvent] = deque(maxlen=50_000)
        self.subscribers: set[asyncio.StreamWriter] = set()
        self.detector = StageDetector()

    def elapsed_ms(self) -> float:
        return round((time.monotonic() - self.start_time) * 1000.0, 2)

    async def emit(self, source: str, event_type: str, data: Any) -> BootEvent:
        now_ms = self.elapsed_ms()

        # Check if serial line triggers a new boot stage
        if source == "serial" and isinstance(data, str):
            new_stage = self.detector.inspect_line(data, now_ms)
            if new_stage:
                await self._record_and_broadcast(
                    BootEvent(
                        seq=self._next_seq(),
                        timestamp_ms=now_ms,
                        stage=new_stage,
                        source="daemon",
                        event_type="stage_change",
                        data={
                            "new_stage": new_stage,
                            "timestamps": self.detector.stage_timestamps,
                        },
                    )
                )

        event = BootEvent(
            seq=self._next_seq(),
            timestamp_ms=now_ms,
            stage=self.detector.current_stage,
            source=source,
            event_type=event_type,
            data=data,
        )
        await self._record_and_broadcast(event)
        return event

    def _next_seq(self) -> int:
        self.seq_counter += 1
        return self.seq_counter

    async def _record_and_broadcast(self, event: BootEvent) -> None:
        self.buffer.append(event)
        payload = json.dumps(asdict(event)) + "\n"

        # 1. Persist to disk
        self._log_file.write(payload)
        self._log_file.flush()

        # 2. Broadcast to connected GUI/CLI clients
        dead_clients: list[asyncio.StreamWriter] = []
        raw_bytes = payload.encode("utf-8")
        for writer in self.subscribers:
            try:
                writer.write(raw_bytes)
                await writer.drain()
            except (ConnectionResetError, BrokenPipeError):
                dead_clients.append(writer)

        for dead in dead_clients:
            self.subscribers.discard(dead)

    def get_history(self, from_seq: int = 0) -> list[BootEvent]:
        return [ev for ev in self.buffer if ev.seq > from_seq]

    def close(self) -> None:
        self._log_file.close()


class QemuBootDaemon:
    def __init__(self) -> None:
        WORK_DIR.mkdir(parents=True, exist_ok=True)
        self.session = BootSession(WORK_DIR / f"session_{int(time.time())}")
        self.qemu_proc: asyncio.subprocess.Process | None = None
        self.qmp_writer: asyncio.StreamWriter | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def _spawn_task(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def start_qemu(self, base_cmd: list[str]) -> dict[str, Any]:
        if self.qemu_proc and self.qemu_proc.returncode is None:
            return {"status": "error", "message": "QEMU is already running"}

        # Reset session for a clean boot capture
        self.session.close()
        self.session = BootSession(WORK_DIR / f"session_{int(time.time())}")

        qmp_sock = self.session.session_dir / "qmp.sock"
        serial_sock = self.session.session_dir / "serial.sock"

        # Inject QMP and Serial Unix sockets so daemon captures from millisecond 0
        full_cmd = [
            *base_cmd,
            "-qmp",
            f"unix:{qmp_sock},server,nowait",
            "-serial",
            f"unix:{serial_sock},server,nowait",
        ]

        await self.session.emit(
            "daemon", "status", f"Launching QEMU: {' '.join(full_cmd)}"
        )
        self.qemu_proc = await asyncio.create_subprocess_exec(
            *full_cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        self._spawn_task(self._watch_qemu_stderr())
        self._spawn_task(self._connect_serial(serial_sock))
        self._spawn_task(self._connect_qmp(qmp_sock))

        return {
            "status": "ok",
            "pid": self.qemu_proc.pid,
            "session_dir": str(self.session.session_dir),
        }

    async def _watch_qemu_stderr(self) -> None:
        assert self.qemu_proc and self.qemu_proc.stderr
        while line := await self.qemu_proc.stderr.readline():
            await self.session.emit(
                "qemu_stderr", "log", line.decode("utf-8", errors="replace").rstrip()
            )
        rc = await self.qemu_proc.wait()
        await self.session.emit("daemon", "status", f"QEMU exited with code {rc}")

    async def _open_unix_socket_with_retry(
        self, path: Path, timeout: float = 5.0
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.qemu_proc and self.qemu_proc.returncode is not None:
                return None
            if path.exists():
                try:
                    return await asyncio.open_unix_connection(str(path))
                except (ConnectionRefusedError, FileNotFoundError, OSError):
                    pass
            await asyncio.sleep(0.05)
        return None

    async def _connect_serial(self, sock_path: Path) -> None:
        conn = await self._open_unix_socket_with_retry(sock_path)
        if not conn:
            await self.session.emit(
                "daemon", "status", "Failed to connect to serial.sock"
            )
            return

        reader, writer = conn
        await self.session.emit("daemon", "status", "Connected to QEMU serial socket")

        # Read chunks instead of readline() because UEFI/GRUB use cursor positioning
        # ([H, [6n) without newlines until the Linux kernel takes over.
        buf = ""
        while chunk := await reader.read(1024):
            raw_text = chunk.decode("utf-8", errors="replace")

            # Answer UEFI terminal size probe ([6n) so AAVMF doesn't stall waiting
            if "\x1b[6n" in raw_text:
                writer.write(b"\x1b[24;80R")
                await writer.drain()

            buf += raw_text
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                clean = ANSI_ESCAPE_RE.sub("", line).rstrip("\r")
                if clean.strip():
                    await self.session.emit("serial", "log", clean)

        if buf.strip():
            clean = ANSI_ESCAPE_RE.sub("", buf).rstrip("\r")
            if clean.strip():
                await self.session.emit("serial", "log", clean)

    async def _connect_qmp(self, sock_path: Path) -> None:
        conn = await self._open_unix_socket_with_retry(sock_path)
        if not conn:
            await self.session.emit(
                "daemon", "status", "Failed to connect to qmp.sock"
            )
            return

        reader, writer = conn
        self.qmp_writer = writer

        # 1. Read QMP greeting banner
        greeting = await reader.readline()
        if greeting:
            await self.session.emit("qmp", "qmp_event", json.loads(greeting))

        # 2. Negotiate capabilities to enter command mode
        writer.write(b'{"execute": "qmp_capabilities"}\n')
        await writer.drain()

        while line := await reader.readline():
            msg = json.loads(line.decode("utf-8", errors="replace"))
            await self.session.emit("qmp", "qmp_event", msg)

    async def execute_hmp(self, command: str) -> dict[str, Any]:
        if not self.qmp_writer:
            return {"status": "error", "message": "QMP not connected"}
        payload = (
            json.dumps(
                {
                    "execute": "human-monitor-command",
                    "arguments": {"command-line": command},
                }
            )
            + "\n"
        )
        self.qmp_writer.write(payload.encode("utf-8"))
        await self.qmp_writer.drain()
        return {"status": "sent", "hmp_command": command}

    async def execute_ssh_diagnostics(
        self, host: str, port: int, user: str, password: str, diagnostics: list[str]
    ) -> dict[str, Any]:
        if (
            not isinstance(host, str)
            or not SSH_HOST_RE.fullmatch(host)
            or host.startswith("-")
            or not isinstance(user, str)
            or not SSH_USER_RE.fullmatch(user)
            or user.startswith("-")
        ):
            return {"status": "error", "message": "Invalid SSH host or user"}
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            return {"status": "error", "message": "SSH port must be between 1 and 65535"}
        if not isinstance(password, str) or not password:
            return {"status": "error", "message": "SSH password must not be empty"}
        if not isinstance(diagnostics, list) or not diagnostics:
            return {"status": "error", "message": "At least one SSH diagnostic is required"}
        if any(
            not isinstance(name, str) or name not in SSH_DIAGNOSTICS
            for name in diagnostics
        ):
            return {
                "status": "error",
                "message": f"Unknown SSH diagnostic; choose from {', '.join(SSH_DIAGNOSTICS)}",
            }

        results = []
        try:
            async with asyncssh.connect(
                host,
                port=port,
                username=user,
                password=password,
                connect_timeout=5,
            ) as connection:
                for name in diagnostics:
                    command = SSH_DIAGNOSTICS[name]
                    await self.session.emit(
                        "ssh", "status", f"Running guest diagnostic: {name}"
                    )
                    try:
                        completed = await asyncio.wait_for(
                            connection.run(command, check=False), timeout=20
                        )
                        result = {
                            "diagnostic": name,
                            "command": command,
                            "exit_code": completed.exit_status,
                            "stdout": completed.stdout.rstrip(),
                            "stderr": completed.stderr.rstrip(),
                        }
                    except asyncio.TimeoutError:
                        result = {
                            "diagnostic": name,
                            "command": command,
                            "exit_code": None,
                            "stdout": "",
                            "stderr": "",
                            "error": "SSH diagnostic timed out after 20 seconds",
                        }
                    except asyncssh.Error as exc:
                        result = {
                            "diagnostic": name,
                            "command": command,
                            "exit_code": None,
                            "stdout": "",
                            "stderr": "",
                            "error": f"SSH diagnostic failed: {exc}",
                        }

                    results.append(result)
                    await self.session.emit("ssh", "ssh_diagnostic", result)
        except (asyncssh.Error, OSError, asyncio.TimeoutError) as exc:
            message = f"SSH connection failed: {exc}"
            await self.session.emit("ssh", "status", message)
            return {"status": "error", "message": message}

        status = "ok" if all(result["exit_code"] == 0 for result in results) else "error"
        return {"status": status, "results": results}

    async def handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            while raw_line := await reader.readline():
                try:
                    req = json.loads(raw_line.decode("utf-8"))
                except json.JSONDecodeError:
                    writer.write(b'{"type": "error", "message": "Invalid JSON"}\n')
                    await writer.drain()
                    continue

                cmd = req.get("cmd")
                if cmd == "subscribe":
                    from_seq = int(req.get("from_seq", 0))
                    # Replay buffered events first so late clients miss nothing
                    for past_event in self.session.get_history(from_seq):
                        writer.write(
                            (json.dumps(asdict(past_event)) + "\n").encode("utf-8")
                        )
                    await writer.drain()
                    self.session.subscribers.add(writer)

                elif cmd == "start_qemu":
                    qemu_cmd = req.get("qemu_cmd", [])
                    res = await self.start_qemu(qemu_cmd)
                    writer.write(
                        (
                            json.dumps(
                                {"type": "response", "cmd": cmd, "result": res}
                            )
                            + "\n"
                        ).encode("utf-8")
                    )
                    await writer.drain()

                elif cmd == "hmp":
                    res = await self.execute_hmp(req.get("command", "info status"))
                    writer.write(
                        (
                            json.dumps(
                                {"type": "response", "cmd": cmd, "result": res}
                            )
                            + "\n"
                        ).encode("utf-8")
                    )
                    await writer.drain()

                elif cmd == "ssh":
                    res = await self.execute_ssh_diagnostics(
                        req.get("host", "localhost"),
                        req.get("port", 2222),
                        req.get("user", ""),
                        req.get("password", ""),
                        req.get("diagnostics", []),
                    )
                    writer.write(
                        (
                            json.dumps(
                                {"type": "response", "cmd": cmd, "result": res}
                            )
                            + "\n"
                        ).encode("utf-8")
                    )
                    await writer.drain()

                elif cmd == "summary":
                    summary = {
                        "current_stage": self.session.detector.current_stage,
                        "stage_timestamps_ms": self.session.detector.stage_timestamps,
                        "total_events": self.session.seq_counter,
                    }
                    writer.write(
                        (
                            json.dumps(
                                {"type": "response", "cmd": cmd, "result": summary}
                            )
                            + "\n"
                        ).encode("utf-8")
                    )
                    await writer.drain()
        finally:
            self.session.subscribers.discard(writer)
            writer.close()

    async def serve(self) -> None:
        if os.path.exists(SOCKET_PATH):
            os.unlink(SOCKET_PATH)

        server = await asyncio.start_unix_server(self.handle_client, path=SOCKET_PATH)
        os.chmod(SOCKET_PATH, 0o600)
        print(f"[Daemon] Listening on {SOCKET_PATH}")
        async with server:
            await server.serve_forever()


if __name__ == "__main__":
    daemon = QemuBootDaemon()
    try:
        asyncio.run(daemon.serve())
    except KeyboardInterrupt:
        print("\n[Daemon] Shutting down.")

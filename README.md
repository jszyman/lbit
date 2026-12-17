# Debian ARM64 QEMU Boot Inspector

This directory provides a small boot-inspection stack for running the Debian ARM64 virtual machine under QEMU with a graphical display. It combines:

- `start_qemu.sh` - launches the VM through the inspector CLI.
- `backend/daemon.py` - runs QEMU, captures serial and QMP output, detects boot stages, and stores events.
- `cli.py` - starts the VM, watches boot events, sends HMP commands, runs guest SSH diagnostics, and prints boot summaries.

The intended flow is:

1. Start the inspector daemon.
2. Use `start_qemu.sh` or the CLI to start QEMU.
3. Watch the boot events in another terminal.

## VM configuration

The main VM setup in `start_qemu.sh` uses:

- Architecture/machine: `qemu-system-aarch64`, `virt`
- CPU: `cortex-a72`
- CPUs: 4
- RAM: 4 GB
- Disk: `debian-arm64.qcow2`
- Firmware: `/usr/share/AAVMF/AAVMF_CODE.fd` and `AAVMF_VARS.fd`
- Network: user-mode networking with SSH forwarded from host port `2222` to guest port `22`
- Display: GTK
- Input: USB keyboard and tablet

The working directory must be this VM directory because several paths are relative.

## Requirements

- Linux host
- QEMU with `qemu-system-aarch64`
- AArch64 UEFI firmware at `/usr/share/AAVMF/AAVMF_CODE.fd`
- Python 3.14
- Python 3.14 virtual-environment support (`sudo apt install python3.14-venv` on Ubuntu if `venv` is unavailable)
- `asyncssh`, installed only in the project virtual environment
- GTK support for the configured graphical display

The VM disk and firmware files must exist:

```text
debian-arm64.qcow2
AAVMF_VARS.fd
```

The repository's scripts are for the local host layout described above. Adjust absolute or relative paths if QEMU or the VM files are stored elsewhere.

## Quick start

From this directory, start the daemon in terminal 1:

```bash
cd /home/kuba/vms/debian-arm64
# Install python3.14-venv first if this Python lacks venv/ensurepip support.
python3.14 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python backend/daemon.py
```

Keep the daemon running. In terminal 2, launch the VM:

```bash
cd /home/kuba/vms/debian-arm64
./start_qemu.sh
```

The daemon adds QMP and serial Unix sockets to the QEMU command automatically. QMP and serial output are available to the inspector immediately after QEMU starts.

In terminal 3, watch the boot:

```bash
.venv/bin/python cli.py watch
```

The GTK VM window is opened by QEMU. With SSH configured in the guest, the host can connect with:

```bash
ssh -p 2222 <guest-user>@localhost
```

Stop a foreground daemon with `Ctrl+C`.

## CLI commands

Run the CLI from the VM directory:

```bash
.venv/bin/python cli.py --help
```

### Start QEMU

Start QEMU by supplying a complete QEMU command string without `-qmp` or `-serial`:

```bash
.venv/bin/python cli.py start --cmd \
  "qemu-system-aarch64 -machine virt -cpu cortex-a72 -smp 4 -m 4G ..."
```

`start_qemu.sh` performs this operation for the standard VM configuration:

```bash
./start_qemu.sh
```

Starting again while QEMU is still running returns an error.

### Watch events

Replay events from the beginning and continue with live events:

```bash
.venv/bin/python cli.py watch
```

Replay only events after a sequence number:

```bash
.venv/bin/python cli.py watch --from-seq 250
```

`--from-seq` is useful for reconnecting after the CLI is interrupted or for inspecting a later portion of a boot session.

### Send an HMP command

```bash
.venv/bin/python cli.py hmp "info status"
.venv/bin/python cli.py hmp "info registers"
.venv/bin/python cli.py hmp "info block"
```

The CLI reports that the command was sent. QMP/HMP replies are recorded as live events and can be observed with `cli.py watch`.

### Collect guest boot diagnostics over SSH

After Debian has finished booting and its SSH server is available, run the guest diagnostics with the guest account password:

```bash
.venv/bin/python cli.py ssh --user <guest-user>
```

The CLI prompts for the password without echoing it. By default, it runs `systemd-analyze time`, `systemd-analyze blame`, `systemd-analyze critical-chain`, `dmesg -T`, and `lsmod` on the guest at `localhost:2222`. Select one diagnostic with `--diagnostic`, or override the forwarded host and port:

```bash
.venv/bin/python cli.py ssh --user <guest-user> --diagnostic critical-chain
.venv/bin/python cli.py ssh --user <guest-user> --host localhost --port 2222 --diagnostic dmesg
```

The password is sent only to the local daemon over its user-only Unix socket and is not included in events or saved to disk. SSH host keys are verified against the host's known-hosts file. Connection and command timeouts apply. Results and failures are returned by the CLI and recorded as `ssh` events, which are also visible through `cli.py watch`. These diagnostics are requested explicitly; they do not run automatically during early boot, when SSH is not yet available.

### Print a summary

```bash
.venv/bin/python cli.py summary
```

The summary contains the current detected stage, stage timestamps, and total event count.

## Boot stage detection

The daemon tracks these stages:

1. `firmware`
2. `bootloader`
3. `kernel`
4. `initramfs`
5. `userspace`

Detection is performed by matching serial output against regular expressions. Stage timestamps are measured from the start of the current capture session.

The stage is updated only when a stage is first detected. It does not infer a stage in reverse if later lines appear.

## Event format and storage

Events are stored as newline-delimited JSON under:

```text
/tmp/qemu-inspector/session_<unix_timestamp>/
```

Each session contains:

- `events.ndjson` - persistent event history
- `qmp.sock` - QMP Unix socket used by the daemon
- `serial.sock` - serial Unix socket used by the daemon

Live CLI subscribers receive the same JSON event objects that are written to `events.ndjson`. An event has this shape:

```json
{
  "seq": 123,
  "timestamp_ms": 4567.89,
  "stage": "kernel",
  "source": "serial",
  "event_type": "log",
  "data": "Linux version ..."
}
```

Event sources are `daemon`, `serial`, `qmp`, `qemu_stderr`, or `ssh`. Event types are `log`, `stage_change`, `qmp_event`, `status`, or `ssh_diagnostic`.

The daemon socket is:

```text
/tmp/qemu-boot-inspector.sock
```

The daemon removes a stale daemon socket on startup, so it can recover after a previous process exited.

## Additional scripts

The directory also contains:

- `boot-from-hd.sh` - starts the VM directly from disk with the GTK display.
- `headless-boot-from-hd.sh` - starts the VM without a graphical display and exposes a monitor socket at `/tmp/qemu-monitor.sock`.
- `boot-from-cd.sh` - starts the VM from `debian-13.8.0-arm64-netinst.iso`.

These scripts do not use the boot-inspection daemon unless modified to pass the appropriate QMP and serial sockets.

## Troubleshooting

### Daemon socket not found

If the CLI reports that the daemon socket is missing, start the daemon before running CLI commands:

```bash
.venv/bin/python backend/daemon.py
```

### QEMU is already running

A second `start_qemu` request is rejected while the daemon's QEMU process is active. Stop the VM or wait for it to exit, then start it again.

### Serial or QMP connection fails

The daemon waits five seconds for each socket and then records a connection failure. Verify that QEMU started successfully and that no stale socket or process is interfering with the session.

### QEMU or firmware file not found

Check the AArch64 firmware and VM disk paths:

```bash
test -f /usr/share/AAVMF/AAVMF_CODE.fd && echo "UEFI firmware found"
test -f AAVMF_VARS.fd && echo "UEFI variables found"
test -f debian-arm64.qcow2 && echo "disk found"
command -v qemu-system-aarch64
```

For a local QEMU install, the actual AAVMF firmware filename or directory may differ. Update `/usr/share/AAVMF/AAVMF_CODE.fd` and the file name in `start_qemu.sh` consistently.

### SSH is unreachable

Confirm that the guest has finished booting and its SSH server is enabled, then verify the host forward and account password:

```bash
ssh -p 2222 <guest-user>@localhost
```

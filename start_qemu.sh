#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

QEMU_CMD=(
    qemu-system-aarch64
    -machine virt
    -cpu cortex-a72
    -smp 4
    -m 4G
    -drive if=pflash,format=raw,readonly=on,file=/usr/share/AAVMF/AAVMF_CODE.fd
    -drive if=pflash,format=raw,file="${SCRIPT_DIR}/AAVMF_VARS.fd"
    -drive if=none,file="${SCRIPT_DIR}/debian-arm64.qcow2",format=qcow2,id=hd0
    -device virtio-blk-pci,drive=hd0
    -netdev user,id=net0,hostfwd=tcp::2222-:22
    -device virtio-net-pci,netdev=net0
    -device virtio-gpu-pci
    -device qemu-xhci
    -device usb-kbd
    -device usb-tablet
    -display gtk
)

python3.14 "${SCRIPT_DIR}/cli.py" start --cmd "${QEMU_CMD[*]}"

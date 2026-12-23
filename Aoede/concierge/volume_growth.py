"""Read-only partition diagnostics and optional guest-side ext4 growth."""

import fcntl
import logging
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

MIN_GROWTH_BYTES = 32 * 1024**2
GROWTH_SOCKET = Path("/run/aoede-volume-growth/control.sock")


def request_growth():
    # A connection requests exactly one operation. There is no input payload.
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(600)
        client.connect(GROWTH_SOCKET.as_posix())
        if client.recv(1) != b"1":
            raise RuntimeError("The guest could not expand the filesystem. Check the guest service journal.")


@dataclass(frozen=True)
class Partition:
    node: Path
    number: int
    size: int
    disk_size: int
    trailing_bytes: int


def partition_for(path, sys_devices=Path("/sys/dev/block")):
    return partition_for_device(os.stat(path).st_dev, sys_devices)


def partition_for_device(device, sys_devices=Path("/sys/dev/block")):
    node = (sys_devices / f"{os.major(device)}:{os.minor(device)}").resolve(strict=True)
    number = int((node / "partition").read_text())
    # Linux exposes offsets and sizes in units of 512 bytes, even on 4K disks.
    size = int((node / "size").read_text()) * 512
    end = int((node / "start").read_text()) * 512 + size
    disk_size = int((node.parent / "size").read_text()) * 512
    last = all(
        int((other / "start").read_text()) * 512 + int((other / "size").read_text()) * 512 <= end
        for other in node.parent.iterdir()
        if other != node and (other / "partition").is_file()
    )
    return Partition(node, number, size, disk_size, max(0, disk_size - end) if last else 0)


def describe_partition(path):
    try:
        part = partition_for(path)
    except (OSError, ValueError, RuntimeError):
        return {}
    gib = 1024**3
    report = {"Library partition": f"{part.size / gib:.2f} GiB on a {part.disk_size / gib:.2f} GiB disk"}
    if part.trailing_bytes >= MIN_GROWTH_BYTES:
        report["Space after library partition"] = (
            f"About {part.trailing_bytes / gib:.2f} GiB. Grow the partition and filesystem in the VM "
            "to make this space available to Aoede."
        )
    return report


def command_output(*args):
    return subprocess.check_output(args, text=True, env={**os.environ, "LC_ALL": "C"}).strip()


def grow_ext4(volume, expected_uuid):
    """Run on the Linux guest as root with a preselected filesystem UUID."""
    device = (Path("/dev/disk/by-uuid") / str(UUID(expected_uuid))).resolve(strict=True)
    mode = device.stat()
    if not stat.S_ISBLK(mode.st_mode) or mode.st_rdev != os.stat(volume).st_dev:
        raise RuntimeError("The configured UUID does not match the mounted library volume.")
    fstype, options, mounted_device = command_output(
        "findmnt", "-n", "-o", "FSTYPE,OPTIONS,MAJ:MIN", "--target", volume
    ).split()
    if (
        fstype != "ext4"
        or "rw" not in options.split(",")
        or mounted_device != f"{os.major(mode.st_rdev)}:{os.minor(mode.st_rdev)}"
    ):
        raise RuntimeError("Growth requires a mounted, writable ext4 filesystem.")
    part = partition_for_device(mode.st_rdev)
    disk = Path("/dev") / part.node.parent.name
    if command_output("lsblk", "-dn", "-o", "TYPE,PTTYPE", disk).split() != ["disk", "gpt"]:
        raise RuntimeError("Growth requires a direct partition on a GPT disk.")
    if not shutil.which("resize2fs"):
        raise RuntimeError("Install e2fsprogs before enabling automatic growth.")
    header = command_output("dumpe2fs", "-h", device)
    block_count, block_size = (
        int(re.search(rf"^{field}:[ \t]+([0-9]+)$", header, re.MULTILINE)[1]) for field in ("Block count", "Block size")
    )
    size = block_count * block_size
    if size > part.size:
        raise RuntimeError("The filesystem geometry is larger than the partition. Inspect the guest.")
    if part.trailing_bytes >= MIN_GROWTH_BYTES:
        subprocess.run(["growpart", disk, str(part.number)], check=True, stdout=sys.stderr)
        updated = partition_for_device(mode.st_rdev)
        if updated.node != part.node or updated.size <= part.size:
            raise RuntimeError("Linux has not picked up the new partition size.")
        part = updated
    # Also complete a prior partition expansion if filesystem growth failed.
    if part.size - size >= block_size:
        subprocess.run(["resize2fs", device], check=True, stdout=sys.stderr)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Grow an explicitly enrolled ext4 library volume.")
    parser.add_argument("uuid")
    parser.add_argument("--volume", default="/opt/saas-data/pool")
    parser.add_argument("--socket", action="store_true")
    args = parser.parse_args()
    try:
        # The optional periodic check and an interactive request may overlap.
        lock_dir = Path("/run/aoede-volume-growth")
        lock_dir.mkdir(mode=0o755, exist_ok=True)
        with (lock_dir / "resize.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            grow_ext4(args.volume, args.uuid)
    except Exception:
        if not args.socket:
            raise
        logging.exception("Could not expand the enrolled Aoede filesystem")
        sys.stdout.write("0")
        sys.exit(1)
    if args.socket:
        sys.stdout.write("1")

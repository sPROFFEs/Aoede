"""Read-only partition diagnostics and optional guest-side ext4 growth."""

import os
import re
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

MIN_GROWTH_BYTES = 32 * 1024**2


@dataclass(frozen=True)
class Partition:
    node: Path
    number: int
    size: int
    disk_size: int
    trailing_bytes: int


def partition_for(path, sys_devices=Path("/sys/dev/block")):
    device = os.stat(path).st_dev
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
    device = Path("/dev/disk/by-uuid") / str(UUID(expected_uuid))
    mode = device.stat()
    if not stat.S_ISBLK(mode.st_mode) or mode.st_rdev != os.stat(volume).st_dev:
        raise RuntimeError("The configured UUID does not match the mounted library volume.")
    fstype, options = command_output("findmnt", "-n", "-o", "FSTYPE,OPTIONS", "--target", volume).split()
    if fstype != "ext4" or "rw" not in options.split(","):
        raise RuntimeError("Growth requires a mounted, writable ext4 filesystem.")
    part = partition_for(volume)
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
        subprocess.run(["growpart", disk, str(part.number)], check=True)
        updated = partition_for(volume)
        if updated.node != part.node or updated.size <= part.size:
            raise RuntimeError("Linux has not picked up the new partition size.")
        part = updated
    # Also complete a prior partition expansion if filesystem growth failed.
    if part.size - size >= block_size:
        subprocess.run(["resize2fs", device], check=True)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Grow an explicitly enrolled ext4 library volume.")
    parser.add_argument("uuid")
    parser.add_argument("--volume", default="/opt/saas-data/pool")
    args = parser.parse_args()
    grow_ext4(args.volume, args.uuid)

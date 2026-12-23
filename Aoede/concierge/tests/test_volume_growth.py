import os
import stat
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
import volume_growth


def test_partition_reports_disk_expansion_only_after_last_partition(tmp_path, monkeypatch):
    partition = tmp_path / "sda" / "sda3"
    partition.mkdir(parents=True)
    (partition.parent / "size").write_text("209715200")
    (partition / "partition").write_text("3")
    (partition / "start").write_text("262144")
    (partition / "size").write_text("167509983")
    devices = tmp_path / "devices"
    devices.mkdir()
    (devices / "8:3").symlink_to(partition)
    target = tmp_path / "library"
    target.mkdir()
    original_stat = os.stat

    def fake_stat(path, *args, **kwargs):
        if path == target:
            return SimpleNamespace(st_dev=os.makedev(8, 3))
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(volume_growth.os, "stat", fake_stat)
    detected = volume_growth.partition_for(target, devices)
    assert detected.disk_size == 100 * 1024**3
    assert detected.trailing_bytes // 1024**3 == 20
    sibling = partition.parent / "sda4"
    sibling.mkdir()
    (sibling / "partition").write_text("4")
    (sibling / "start").write_text("178257920")
    (sibling / "size").write_text("2097152")
    assert volume_growth.partition_for(target, devices).trailing_bytes == 0


@pytest.mark.parametrize("partition_grew", [False, True])
def test_grows_enrolled_filesystem_and_recovers_after_partition_growth(monkeypatch, partition_grew):
    uuid = "abbbccb4-0269-450d-9698-0636cd815966"
    node = volume_growth.Path("/sys/devices/block/sda/sda3")
    disk = volume_growth.Path("/dev/sda")
    device = volume_growth.Path("/dev/disk/by-uuid") / uuid
    old_size = 80 * 1024**3
    new_size = 100 * 1024**3
    previous = volume_growth.Partition(node, 3, old_size, new_size, new_size - old_size)
    expanded = volume_growth.Partition(node, 3, new_size, new_size, 0)
    monkeypatch.setattr(
        volume_growth, "partition_for", Mock(side_effect=[expanded] if partition_grew else [previous, expanded])
    )
    monkeypatch.setattr(volume_growth.Path, "stat", lambda self: SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=8))
    monkeypatch.setattr(volume_growth.os, "stat", lambda path: SimpleNamespace(st_dev=8))
    monkeypatch.setattr(volume_growth.shutil, "which", lambda _: "/usr/sbin/resize2fs")
    monkeypatch.setattr(
        volume_growth,
        "command_output",
        Mock(side_effect=["ext4 rw,relatime", "disk gpt", f"Block count: {old_size // 4096}\nBlock size: 4096"]),
    )
    run = Mock()
    monkeypatch.setattr(volume_growth.subprocess, "run", run)
    volume_growth.grow_ext4("/opt/saas-data", uuid)
    commands = [] if partition_grew else [call(["growpart", disk, "3"], check=True)]
    assert run.call_args_list == [*commands, call(["resize2fs", device], check=True)]

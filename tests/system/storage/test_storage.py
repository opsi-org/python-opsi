# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
storage tests

Most tests use sfdisk on image files or record the commands that would be run.
Tests with the fixture loop_device run real commands on loop devices and need root permissions.
"""

import errno
import json
import os
import platform
import re
import subprocess
from collections.abc import Callable
from pathlib import Path, PureWindowsPath
from typing import Any
from uuid import UUID, uuid4

import pytest

from opsi.logging import LOG_INFO, LOG_WARNING
from opsi.testing.helper import log_stream

if platform.system() != "Linux":
	pytest.skip("storage tests are only relevant on Linux", allow_module_level=True)

from opsi.system.storage import (
	FileSystemType,
	GPTPartition,
	GPTPartitionTable,
	MBRPartition,
	MBRPartitionTable,
	Partition,
	PartitionTable,
	PartitionTableType,
	StorageDevice,
	get_disks,
)
from tests.system.storage.conftest import CommandRecorder

MIB = 1024**2
LINUX_GPT_TYPE = "0fc63daf-8483-4772-8e79-3d69d8477de4"
MS_BASIC_DATA_GPT_TYPE = "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7"
SWAP_GPT_TYPE = "0657fd6d-a4ab-43c4-84e5-0933c84b4f4f"

GPT_IMAGE_SCRIPT = (
	"label: gpt\nunit: sectors\n\n"
	'start=2048, size=20480, type=L, name="data", uuid=aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa, attrs="LegacyBIOSBootable"\n'
	"start=40960, size=10240, type=L\n"
)
MBR_IMAGE_SCRIPT = (
	"label: dos\nunit: sectors\n\n"
	"start=2048, size=20480, type=83, bootable\n"
	"start=40960, size=10240, type=83\n"
	"start=61440, size=30000, type=5\n"
	"start=61504, size=10000, type=83\n"
)


def run(command: list[str], input: str | None = None) -> str:
	"""Run a command and return its output."""
	proc = subprocess.run(command, input=input, capture_output=True, text=True, check=True, env={**os.environ, "LC_ALL": "C"})
	return proc.stderr + proc.stdout


def create_image(path: Path, script: str, size_mib: int = 50) -> StorageDevice:
	"""Create an image file with a partition table from an sfdisk script."""
	with path.open("wb") as file:
		file.truncate(size_mib * MIB)
	run(["sfdisk", str(path)], input=script)
	return StorageDevice(path)


def get_table[T: PartitionTable](device: StorageDevice, table_type: type[T]) -> T:
	assert isinstance(device.partition_table, table_type)
	return device.partition_table


def sfdisk_json(label: str, partitions: list[dict], table_id: str = "A0000000-0000-0000-0000-00000000000F") -> str:
	"""Output of sfdisk --json."""
	return json.dumps({"partitiontable": {"label": label, "id": table_id, "partitions": partitions}})


# --- Sizes and offsets


@pytest.mark.parametrize("sector_size", [512, 4096])
@pytest.mark.parametrize(
	("value", "expected"),
	[
		(None, 0),
		("", 0),
		("-", 0),
		("4096B", 4096),
		("4KiB", 4096),
		("10MiB", 10 * MIB),
		("10 MiB", 10 * MIB),
		("10mib", 10 * MIB),
		("1.5GiB", 1610612736),
		("1M", MIB),
		("1MB", MIB),
		("10M", 9 * MIB),
		("10MB", 9 * MIB),
		("10m", 9 * MIB),
		("1GB", 953 * MIB),
		("1.5 GB", 1430 * MIB),
		("50%", 50 * 1024**3),
		("12.5%", 12800 * MIB),
		("100%", 100 * 1024**3),
	],
)
def test_parse_size_converts_value_to_bytes(
	disk_file: StorageDevice, set_sector_size: Callable[[int], None], sector_size: int, value: str | None, expected: int
) -> None:
	set_sector_size(sector_size)
	partition = GPTPartition(GPTPartitionTable(disk_file), 1, type="linux")

	assert disk_file.parse_size(value) == expected
	assert partition.parse_size(value) == expected


@pytest.mark.parametrize("sector_size", [512, 4096])
@pytest.mark.parametrize("value", [1, "1", "2048", 2048])
def test_parse_size_treats_numbers_as_sectors(
	disk_file: StorageDevice, set_sector_size: Callable[[int], None], sector_size: int, value: int | str
) -> None:
	set_sector_size(sector_size)

	assert disk_file.parse_size(value) == int(value) * sector_size


@pytest.mark.parametrize(
	("value", "message"),
	[
		(0, "must be greater than zero"),
		(-1, "must be greater than zero"),
		("0", "must be greater than zero"),
		("0MiB", "must be greater than zero"),
		("0%", "smaller than 1 MB"),
		("1K", "smaller than 1 MB"),
		("999KB", "smaller than 1 MB"),
		("1KiB", "not a multiple of the sector size"),
		("100B", "not a multiple of the sector size"),
		("1.5B", "not a whole number of bytes"),
		("1.5", "must be an integer"),
		("101%", "greater than 100"),
		("-5M", "expected a number"),
		("invalid", "expected a number"),
		("10Mxyz", "expected a number"),
		("10iB", "expected a number"),
		("3X", "expected a number"),
	],
)
def test_parse_size_raises_on_invalid_value(
	disk_file: StorageDevice, set_sector_size: Callable[[int], None], value: str | int, message: str
) -> None:
	set_sector_size(4096)

	with pytest.raises(ValueError, match=message):
		disk_file.parse_size(value)


def test_parse_size_raises_on_percentage_if_device_size_is_unknown(disk_file: StorageDevice) -> None:
	disk_file.size = 0

	with pytest.raises(ValueError, match="known size of the device"):
		disk_file.parse_size("10%")


@pytest.mark.storage_utils
@pytest.mark.parametrize("value", ["10MiB", "10MB", "10M", "20480", 20480, "30%"])
def test_functions_accept_the_same_size_formats(tmp_path: Path, fake_commands: CommandRecorder, value: str | int) -> None:
	fake_commands.passthrough = {"sfdisk"}
	device = create_image(tmp_path / "disk.img", GPT_IMAGE_SCRIPT)
	table = get_table(device, GPTPartitionTable)
	expected = table.get_partition(1).parse_size(value)
	fake_commands.outputs["blkid"] = "ext4\n"

	created = GPTPartition(table, 3, type="linux", start=value, size=value)
	table.resize_partition(1, value)
	table.get_partition(2).resize_filesystem(value)

	assert (created.start, created.size) == (expected, expected)
	assert table.get_partition(1).size == expected
	assert [c for c in fake_commands.commands if c[0] == "resize2fs"][-1][2] == f"{expected // 512}s"


# --- Storage device


def test_get_disks_returns_only_devices_of_type_disk(fake_commands: CommandRecorder) -> None:
	fake_commands.outputs["lsblk"] = json.dumps(
		{
			"blockdevices": [
				{"name": "/dev/testdisk", "type": "disk", "size": 2048, "model": "model-x", "serial": "serial-y"},
				{"name": "/dev/testdisk1", "type": "part"},
				{"name": "/dev/testloop", "type": "loop"},
				{"name": "/dev/sdb", "type": "disk"},
			]
		}
	)
	fake_commands.failures["sfdisk"] = "no partition table"

	disks = get_disks()

	assert [disk.dev for disk in disks] == ["/dev/testdisk", "/dev/sdb"]
	assert (disks[0].size, disks[0].model, disks[0].serial) == (2048, "model-x", "serial-y")
	assert str(disks[0]) == "StorageDevice(path=/dev/testdisk, size=2048, model='model-x', serial='serial-y')"


@pytest.mark.storage_utils
def test_storage_device_reads_size_of_image_file(tmp_path: Path) -> None:
	path = tmp_path / "disk.img"
	path.write_bytes(bytearray(4096))

	device = StorageDevice(path)

	assert device.size == 4096
	assert device.model is None
	assert device.partition_table is None


def test_wipe_metadata_overwrites_first_and_last_mib(tmp_path: Path) -> None:
	path = tmp_path / "disk.img"
	path.write_bytes(b"x" * (4 * MIB))

	StorageDevice(path, load_info=False).wipe_metadata()

	assert path.read_bytes() == (b"\0" * MIB) + (b"x" * 2 * MIB) + (b"\0" * MIB)


def test_wipe_metadata_overwrites_small_device_completely(tmp_path: Path) -> None:
	path = tmp_path / "disk.img"
	path.write_bytes(b"x" * 2048)

	StorageDevice(path, load_info=False).wipe_metadata()

	assert path.read_bytes() == b"\0" * 2048


def test_mount_and_umount_run_commands_and_create_mount_point(tmp_path: Path, fake_commands: CommandRecorder) -> None:
	device = StorageDevice("/dev/testdisk1", load_info=False)
	mount_point = tmp_path / "mnt"

	device.mount(mount_point)
	device.umount()

	assert mount_point.is_dir()
	assert fake_commands.commands == [["mount", "/dev/testdisk1", str(mount_point)], ["umount", str(mount_point)]]


@pytest.mark.parametrize(
	("kwargs", "expected"),
	[
		({"fs_type": "ntfs-3g"}, ["mount", "-t", "ntfs-3g"]),
		({"fs_type": FileSystemType.NTFS}, ["mount", "-t", "ntfs"]),
		({"options": "ro"}, ["mount", "-o", "ro"]),
		({"fs_type": "ntfs-3g", "options": "ro,noatime"}, ["mount", "-t", "ntfs-3g", "-o", "ro,noatime"]),
		({"fs_type": None, "options": ""}, ["mount"]),
		({"options": {}}, ["mount"]),
		({"options": {"rw": False}}, ["mount"]),
	],
)
def test_mount_passes_file_system_type_and_options(
	tmp_path: Path, fake_commands: CommandRecorder, kwargs: dict[str, Any], expected: list[str]
) -> None:
	device = StorageDevice("/dev/testdisk1", load_info=False)
	mount_point = tmp_path / "mnt"

	device.mount(mount_point, **kwargs)

	assert fake_commands.commands == [[*expected, "/dev/testdisk1", str(mount_point)]]
	assert device.mount_point == mount_point


@pytest.mark.parametrize(
	("options", "expected"),
	[
		({"ro": True}, "ro"),
		({"ro": None}, "ro"),
		({"rw": False, "ro": True}, "ro"),
		({"uid": 1000}, "uid=1000"),
		({"uid": 0}, "uid=0"),
		({"ro": True, "uid": 1000, "iocharset": "utf8", "noatime": None, "sync": False}, "ro,uid=1000,iocharset=utf8,noatime"),
		("ro,uid=1000", "ro,uid=1000"),
	],
)
def test_mount_formats_options(tmp_path: Path, fake_commands: CommandRecorder, options: Any, expected: str) -> None:
	device = StorageDevice("/dev/testdisk1", load_info=False)
	mount_point = tmp_path / "mnt"

	device.mount(mount_point, options=options)

	assert fake_commands.commands == [["mount", "-o", expected, "/dev/testdisk1", str(mount_point)]]


def test_mount_rejects_option_value_with_comma(tmp_path: Path, fake_commands: CommandRecorder) -> None:
	device = StorageDevice("/dev/testdisk1", load_info=False)
	mount_point = tmp_path / "mnt"

	with pytest.raises(ValueError, match="mount option 'uid'"):
		device.mount(mount_point, options={"uid": "1,2"})

	assert fake_commands.commands == []
	assert not mount_point.exists()


def test_mount_logs_file_system_type_and_options(tmp_path: Path, fake_commands: CommandRecorder) -> None:
	device = StorageDevice("/dev/testdisk1", load_info=False)

	with log_stream(LOG_INFO, format="%(message)s") as stream:
		device.mount(tmp_path / "mnt", fs_type=FileSystemType.NTFS, options={"ro": True, "uid": 1000})

	assert "(type: ntfs, options: ro,uid=1000)" in stream.getvalue()


def test_file_system_type_is_a_string_enum_that_accepts_other_types_as_string() -> None:
	assert FileSystemType.NTFS == "ntfs"
	assert str(FileSystemType.EXT4) == "ext4"
	assert isinstance(FileSystemType.VFAT, str)
	assert "ntfs" in (FileSystemType.NTFS,)


def test_mount_point_and_windows_drive_are_required_for_paths() -> None:
	device = StorageDevice("/dev/testdisk1", load_info=False)

	with pytest.raises(RuntimeError, match="mount_point not defined"):
		device.mount()
	with pytest.raises(RuntimeError, match="Not mounted"):
		device.umount()
	with pytest.raises(ValueError, match="mount_point not set"):
		device.abs_path("file")
	with pytest.raises(ValueError, match="windows_drive not set"):
		device.win_path("file")


def test_abs_path_and_win_path_resolve_paths_on_mounted_device(tmp_path: Path, fake_commands: CommandRecorder) -> None:
	device = StorageDevice("/dev/testdisk1", load_info=False)
	mount_point = tmp_path / "mnt"
	device.set_mount_point(mount_point)
	device.set_windows_drive("D")

	assert device.abs_path(None) == mount_point
	assert device.abs_path("etc/hosts") == mount_point / "etc/hosts"
	assert device.abs_path("/etc/hosts") == mount_point / "etc/hosts"
	assert device.win_path(None) == PureWindowsPath("d:/")
	assert device.win_path("windows/system32") == PureWindowsPath("d:/windows/system32")
	assert device.win_path(mount_point / "windows/system32") == PureWindowsPath("d:/windows/system32")


def label_script(fake_commands: CommandRecorder) -> str:
	"""The script that was passed to sfdisk to write the label."""
	scripts = [input for command, input in fake_commands.calls if command[0] == "sfdisk" and command[1] != "-J"]
	assert len(scripts) == 1 and scripts[0] is not None
	return scripts[0]


def test_create_gpt_partition_table_writes_label_with_new_id_and_reads_table(
	disk_file: StorageDevice, fake_commands: CommandRecorder
) -> None:
	fake_commands.outputs["sfdisk -J"] = sfdisk_json("gpt", [])

	table = disk_file.create_partition_table(PartitionTableType.GPT)

	assert isinstance(table, GPTPartitionTable)
	assert disk_file.partition_table is table
	assert re.fullmatch(r"label: gpt\nlabel-id: [0-9a-f-]{36}\nwrite\n", label_script(fake_commands))


def test_create_mbr_partition_table_writes_label_with_given_id(disk_file: StorageDevice, fake_commands: CommandRecorder) -> None:
	fake_commands.outputs["sfdisk -J"] = sfdisk_json("dos", [], "0x7b")

	table = disk_file.create_partition_table("MBR", 123)

	assert isinstance(table, MBRPartitionTable)
	assert label_script(fake_commands) == "label: dos\nlabel-id: 0x0000007b\nwrite\n"


def test_create_partition_table_raises_on_unknown_type(disk_file: StorageDevice) -> None:
	with pytest.raises(ValueError, match="Invalid value 'bsd' for partition table type, supported values are: 'GPT', 'MBR'"):
		disk_file.create_partition_table("bsd")


@pytest.mark.parametrize(
	("type", "label", "expected"),
	[
		("fat32", "EFI", ["mkfs.vfat", "-F", "32", "-n", "EFI"]),
		("ntfs", "System", ["mkfs.ntfs", "--fast", "--force", "-L", "System"]),
		("ext4", None, ["mkfs.ext4"]),
	],
)
def test_create_filesystem_runs_matching_mkfs_command(
	fake_commands: CommandRecorder, type: str, label: str | None, expected: list[str]
) -> None:
	StorageDevice("/dev/testdisk2", load_info=False).create_filesystem(type, label)

	assert fake_commands.commands == [[*expected, "/dev/testdisk2"]]


def test_get_sector_size_returns_size_reported_by_block_device(disk_file: StorageDevice, set_sector_size: Callable[[int], None]) -> None:
	set_sector_size(4096)

	assert disk_file.get_sector_size() == 4096


def test_get_sector_size_defaults_to_512_for_files(disk_file: StorageDevice) -> None:
	assert disk_file.get_sector_size() == 512


def test_get_sector_size_raises_on_io_error(disk_file: StorageDevice, monkeypatch: pytest.MonkeyPatch) -> None:
	def ioctl(fd: int, code: int, buf: bytearray) -> int:
		raise OSError(errno.EIO, "io error")

	monkeypatch.setattr("fcntl.ioctl", ioctl)

	with pytest.raises(OSError, match="io error"):
		disk_file.get_sector_size()


@pytest.mark.parametrize(("output", "expected"), [("EXT4\n", "ext4"), ("", None)])
def test_get_filesystem_type_returns_lowercase_type_or_none(fake_commands: CommandRecorder, output: str, expected: str | None) -> None:
	fake_commands.outputs["blkid"] = output

	assert StorageDevice("/dev/testdisk1", load_info=False).get_filesystem_type() == expected


@pytest.mark.parametrize(("output", "expected"), [("data disk\n", "data disk"), ("\n", None), ("", None)])
def test_get_filesystem_label_returns_label_or_none(fake_commands: CommandRecorder, output: str, expected: str | None) -> None:
	fake_commands.outputs["blkid"] = output

	assert StorageDevice("/dev/testdisk1", load_info=False).get_filesystem_label() == expected
	assert fake_commands.commands == [["blkid", "--probe", "--output", "value", "--match-tag", "LABEL", "/dev/testdisk1"]]


@pytest.mark.parametrize(("output", "expected"), [("7C3A5B0F3A5AC8E6\n", "7C3A5B0F3A5AC8E6"), ("", None)])
def test_get_filesystem_uuid_returns_uuid_unchanged_or_none(fake_commands: CommandRecorder, output: str, expected: str | None) -> None:
	fake_commands.outputs["blkid"] = output

	assert StorageDevice("/dev/testdisk1", load_info=False).get_filesystem_uuid() == expected
	assert fake_commands.commands == [["blkid", "--probe", "--output", "value", "--match-tag", "UUID", "/dev/testdisk1"]]


@pytest.mark.parametrize(("output", "expected"), [("/dev/testdisk1 /mnt ext4\n", True), ("", False)])
def test_is_mounted_checks_mounts_of_device(fake_commands: CommandRecorder, output: str, expected: bool) -> None:
	fake_commands.outputs["findmnt"] = output

	assert StorageDevice("/dev/testdisk1", load_info=False).is_mounted() is expected


NTFS_CHECK = ["ntfsresize", "--info", "--force", "--no-progress-bar", "{dev}"]


@pytest.mark.parametrize(
	("file_system", "size", "expected"),
	[
		("ext4", "1MiB", [["e2fsck", "-f", "-p", "{dev}"], ["resize2fs", "{dev}", "2048s"]]),
		("ext3", None, [["e2fsck", "-f", "-p", "{dev}"], ["resize2fs", "{dev}"]]),
		("ntfs", 2048, [NTFS_CHECK, ["ntfsresize", "--no-progress-bar", "--size", "1048576", "{dev}"], NTFS_CHECK]),
		("ntfs", None, [NTFS_CHECK, ["ntfsresize", "--no-progress-bar", "{dev}"], NTFS_CHECK]),
	],
)
def test_resize_filesystem_runs_commands_of_file_system(
	disk_file: StorageDevice, fake_commands: CommandRecorder, file_system: str, size: str | int | None, expected: list[list[str]]
) -> None:
	fake_commands.outputs["blkid"] = file_system

	disk_file.resize_filesystem(size)

	assert [c for c in fake_commands.commands if c[0] not in ("blkid", "findmnt")] == [
		[argument.replace("{dev}", disk_file.dev) for argument in command] for command in expected
	]


def test_resize_filesystem_confirms_ntfsresize(fake_commands: CommandRecorder) -> None:
	fake_commands.outputs["blkid"] = "ntfs"

	StorageDevice("/dev/testdisk1", load_info=False).resize_filesystem()

	assert [input for command, input in fake_commands.calls if command[0] == "ntfsresize" and input] == ["y\n"]


def test_resize_filesystem_does_not_clear_ntfs_check_flag_by_default(disk_file: StorageDevice, fake_commands: CommandRecorder) -> None:
	fake_commands.outputs["blkid"] = "ntfs"

	disk_file.resize_filesystem()

	assert "ntfsfix" not in [c[0] for c in fake_commands.commands]


def test_resize_filesystem_clears_ntfs_check_flag_after_each_passed_check(disk_file: StorageDevice, fake_commands: CommandRecorder) -> None:
	fake_commands.outputs["blkid"] = "ntfs"

	disk_file.resize_filesystem(clear_ntfs_check_flag=True)

	assert [c[0] if c[0] != "ntfsresize" else " ".join(c[:2]) for c in fake_commands.commands if c[0] in ("ntfsresize", "ntfsfix")] == [
		"ntfsresize --info",
		"ntfsfix",
		"ntfsresize --no-progress-bar",
		"ntfsresize --info",
		"ntfsfix",
	]
	assert [c for c in fake_commands.commands if c[0] == "ntfsfix"] == [["ntfsfix", "--clear-dirty", disk_file.dev]] * 2


def test_resize_filesystem_does_not_resize_inconsistent_ntfs(disk_file: StorageDevice, fake_commands: CommandRecorder) -> None:
	fake_commands.outputs["blkid"] = "ntfs"
	fake_commands.failures["ntfsresize --info"] = "NTFS is inconsistent"

	with pytest.raises(RuntimeError, match="is inconsistent, it has to be repaired with chkdsk on Windows"):
		disk_file.resize_filesystem(clear_ntfs_check_flag=True)

	assert [c[0] for c in fake_commands.commands if c[0] in ("ntfsfix", "ntfsresize")] == ["ntfsresize"]
	assert fake_commands.names[-1] == "ntfsresize --info"


def test_resize_filesystem_does_not_clear_ntfs_check_flag_if_check_after_resize_fails(
	disk_file: StorageDevice, fake_commands: CommandRecorder
) -> None:
	fake_commands.outputs["blkid"] = "ntfs"
	fake_commands.failures["ntfsresize --info"] = [None, "NTFS is inconsistent"]

	with pytest.raises(RuntimeError, match="is inconsistent"):
		disk_file.resize_filesystem(clear_ntfs_check_flag=True)

	assert [c for c in fake_commands.commands if c[0] == "ntfsfix"] == [["ntfsfix", "--clear-dirty", disk_file.dev]]


def test_resize_filesystem_ignores_ntfs_check_flag_for_ext_file_systems(disk_file: StorageDevice, fake_commands: CommandRecorder) -> None:
	fake_commands.outputs["blkid"] = "ext4"

	disk_file.resize_filesystem(clear_ntfs_check_flag=True)

	assert [c[0] for c in fake_commands.commands if c[0] in ("ntfsresize", "ntfsfix")] == []


@pytest.mark.parametrize(
	("file_system", "mounted", "error", "message"),
	[
		("xfs", "", NotImplementedError, "Resizing of file system 'xfs' on '/dev/testdisk1' is not supported"),
		("", "", NotImplementedError, "no recognized file system"),
		("ext4", "/dev/testdisk1 /mnt\n", RuntimeError, "is mounted"),
	],
)
def test_resize_filesystem_refuses_unsupported_or_mounted_file_system(
	fake_commands: CommandRecorder, file_system: str, mounted: str, error: type[Exception], message: str
) -> None:
	fake_commands.outputs["blkid"] = file_system
	fake_commands.outputs["findmnt"] = mounted

	with pytest.raises(error, match=message):
		StorageDevice("/dev/testdisk1", load_info=False).resize_filesystem()

	assert [c[0] for c in fake_commands.commands if c[0] in ("e2fsck", "resize2fs", "ntfsresize")] == []


# --- Partitions


@pytest.mark.parametrize(("device_name", "expected"), [("sda", "sda1"), ("nvme0n1", "nvme0n1p1"), ("loop0", "loop0p1")])
def test_partition_path_is_derived_from_device_and_number(tmp_path: Path, device_name: str, expected: str) -> None:
	table = GPTPartitionTable(StorageDevice(tmp_path / device_name, load_info=False))

	assert GPTPartition(table, 1, type="linux").path == tmp_path / expected


def test_partition_start_and_size_are_available_in_bytes_and_sectors(
	disk_file: StorageDevice, set_sector_size: Callable[[int], None]
) -> None:
	set_sector_size(4096)

	partition = GPTPartition(GPTPartitionTable(disk_file), 1, type="linux", start=2, size="1MiB")

	assert (partition.start, partition.size) == (8192, MIB)
	assert (partition.start_sector, partition.size_sectors) == (2, 256)
	assert str(partition) == "GPTPartition(number=1, start=8192, size=1048576)"


def test_mbr_partition_accepts_hex_types_and_aliases(disk_file: StorageDevice) -> None:
	table = MBRPartitionTable(disk_file, "0x10")

	assert table.str_id == "0x00000010"
	assert MBRPartition(table, 1, type="ef").type == "ef"
	assert MBRPartition(table, 1, type="uefi").type == "ef"


@pytest.mark.parametrize(("number", "type"), [(0, "83"), (65, "83"), (1, "invalid"), (1, "efi")])
def test_mbr_partition_raises_on_invalid_number_or_type(disk_file: StorageDevice, number: int, type: str) -> None:
	with pytest.raises(ValueError, match="Invalid partition number|Invalid type"):
		MBRPartition(MBRPartitionTable(disk_file), number, type=type)


def test_mbr_partition_warns_about_logical_partitions(disk_file: StorageDevice) -> None:
	table = MBRPartitionTable(disk_file)

	with log_stream(LOG_WARNING, format="%(message)s") as stream:
		MBRPartition(table, 5, type="linux")

	assert "MBR partition 5 of" in stream.getvalue()
	assert "logical partition" in stream.getvalue()


@pytest.mark.parametrize(
	("type", "expected"),
	[
		("linux", LINUX_GPT_TYPE),
		("swap", SWAP_GPT_TYPE),
		(LINUX_GPT_TYPE.upper(), LINUX_GPT_TYPE),
		(UUID(LINUX_GPT_TYPE), LINUX_GPT_TYPE),
		(None, "00000000-0000-0000-0000-000000000000"),
	],
)
def test_gpt_partition_resolves_type_to_uuid(disk_file: StorageDevice, type: str | UUID | None, expected: str) -> None:
	assert GPTPartition(GPTPartitionTable(disk_file), 1, type=type).type == expected  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize(("number", "type"), [(0, "linux"), (129, "linux"), (1, "invalid")])
def test_gpt_partition_raises_on_invalid_number_or_type(disk_file: StorageDevice, number: int, type: str) -> None:
	with pytest.raises(ValueError, match="Invalid partition number|Invalid type"):
		GPTPartition(GPTPartitionTable(disk_file), number, type=type)


def test_gpt_partition_generates_uuid_if_none_is_given(disk_file: StorageDevice) -> None:
	table = GPTPartitionTable(disk_file)

	assert UUID(GPTPartition(table, 1, type="linux").uuid)
	assert GPTPartition(table, 1, type="linux", uuid="AAAAAAAA-AAAA-AAAA-AAAA-AAAAAAAAAAAA").uuid == "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"


@pytest.mark.parametrize(
	("attrs", "expected"),
	[
		(None, ""),
		("", ""),
		("LegacyBIOSBootable", "LegacyBIOSBootable"),
		("RequiredPartition LegacyBIOSBootable GUID:48,60", "RequiredPartition,LegacyBIOSBootable,GUID:48,60"),
	],
)
def test_gpt_partition_normalizes_attributes(disk_file: StorageDevice, attrs: str | None, expected: str) -> None:
	assert GPTPartition(GPTPartitionTable(disk_file), 1, type="linux", attrs=attrs).attrs == expected


def test_gpt_partition_raises_on_invalid_attribute(disk_file: StorageDevice) -> None:
	with pytest.raises(ValueError, match="Invalid GPT attribute"):
		GPTPartition(GPTPartitionTable(disk_file), 1, type="linux", attrs="bad;attr")


def test_gpt_partition_setters_change_partition_on_disk(disk_file: StorageDevice, fake_commands: CommandRecorder) -> None:
	partition = GPTPartition(GPTPartitionTable(disk_file), 1, type="linux")
	dev = disk_file.dev

	partition.set_uuid("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
	partition.set_type(None)
	partition.set_name("EFI")
	partition.set_attrs("LegacyBIOSBootable")

	assert fake_commands.commands == [
		["sfdisk", "--part-uuid", dev, "1", "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"],
		["sfdisk", "--part-type", dev, "1", "00000000-0000-0000-0000-000000000000"],
		["sfdisk", "--part-label", dev, "1", "EFI"],
		["sfdisk", "--part-attrs", dev, "1", "LegacyBIOSBootable"],
	]
	assert (partition.uuid, partition.type, partition.name, partition.attrs) == (
		"aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
		"00000000-0000-0000-0000-000000000000",
		"EFI",
		"LegacyBIOSBootable",
	)


def test_mbr_partition_write_boot_record_selects_record_for_file_system(tmp_path: Path, fake_commands: CommandRecorder) -> None:
	partition = MBRPartition(MBRPartitionTable(StorageDevice(tmp_path / "disk", load_info=False)), 1, type="07")
	fake_commands.outputs["ms-sys"] = ["Unable to automaticly select boot record, NTFS file system", "ok"]

	partition.write_boot_record()

	dev = str(partition.path)
	assert fake_commands.commands == [["ms-sys", "-f", "-w", dev], ["ms-sys", "-f", "--ntfs", dev]]


def test_mbr_partition_write_boot_record_uses_given_type_and_raises_on_failure(tmp_path: Path, fake_commands: CommandRecorder) -> None:
	partition = MBRPartition(MBRPartitionTable(StorageDevice(tmp_path / "disk", load_info=False)), 1, type="07")
	fake_commands.outputs["ms-sys"] = "usage: ms-sys"

	with pytest.raises(RuntimeError, match="Failed to write boot record"):
		partition.write_boot_record("fat16")

	assert fake_commands.commands == [["ms-sys", "-f", "--fat16", str(partition.path)]]


def test_mbr_partition_table_write_boot_record_falls_back_to_mbr7(disk_file: StorageDevice, fake_commands: CommandRecorder) -> None:
	fake_commands.outputs["ms-sys"] = ["unable to automaticly select boot record", "ok"]

	MBRPartitionTable(disk_file).write_boot_record()

	assert fake_commands.commands == [["ms-sys", "-f", "-w", disk_file.dev], ["ms-sys", "-f", "--mbr7", disk_file.dev]]


def test_mbr_partition_table_write_boot_record_raises_on_failure(disk_file: StorageDevice, fake_commands: CommandRecorder) -> None:
	fake_commands.outputs["ms-sys"] = "unable to write"

	with pytest.raises(RuntimeError, match="Failed to write boot record"):
		MBRPartitionTable(disk_file).write_boot_record("mbr")


# --- Partition tables


@pytest.mark.parametrize(("label", "table_class"), [("gpt", GPTPartitionTable), ("dos", MBRPartitionTable)])
def test_from_device_selects_partition_table_by_label(
	disk_file: StorageDevice, fake_commands: CommandRecorder, label: str, table_class: type
) -> None:
	fake_commands.outputs["sfdisk -J"] = sfdisk_json(label, [], "0x10" if label == "dos" else "A0000000-0000-0000-0000-00000000000F")

	assert type(PartitionTable.from_device(disk_file)) is table_class


def test_from_device_raises_on_unsupported_label(disk_file: StorageDevice, fake_commands: CommandRecorder) -> None:
	fake_commands.outputs["sfdisk -J"] = sfdisk_json("bsd", [])

	with pytest.raises(NotImplementedError, match="Partition type bsd not supported"):
		PartitionTable.from_device(disk_file)


def test_read_uses_sector_size_of_device(
	disk_file: StorageDevice, fake_commands: CommandRecorder, set_sector_size: Callable[[int], None]
) -> None:
	set_sector_size(4096)
	fake_commands.outputs["sfdisk -J"] = sfdisk_json(
		"gpt",
		[
			{
				"node": f"{disk_file.dev}1",
				"type": LINUX_GPT_TYPE,
				"start": 1,
				"size": 2,
				"name": "data",
				"uuid": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
			}
		],
		"bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
	)
	table = GPTPartitionTable(disk_file)

	table.read()

	assert table.id == "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
	assert table.sector_size == 4096
	partition = table.get_partition(1)
	assert (partition.start, partition.size, partition.name) == (4096, 8192, "data")
	assert table.partitions == [partition]
	assert str(table) == "GPTPartitionTable(partitions=1)"


def test_read_raises_if_partition_node_has_no_number(disk_file: StorageDevice, fake_commands: CommandRecorder) -> None:
	fake_commands.outputs["sfdisk -J"] = sfdisk_json("gpt", [{"node": "/dev/testx", "type": "linux"}])

	with pytest.raises(RuntimeError, match="Failed to get partition number"):
		GPTPartitionTable(disk_file).read()


def test_get_partition_raises_if_partition_does_not_exist(disk_file: StorageDevice) -> None:
	with pytest.raises(ValueError, match="Partition 2 does not exist"):
		GPTPartitionTable(disk_file).get_partition(2)


@pytest.mark.storage_utils
def test_read_updates_existing_partition_objects_in_place(tmp_path: Path) -> None:
	device = create_image(tmp_path / "disk.img", GPT_IMAGE_SCRIPT)
	table = get_table(device, GPTPartitionTable)
	partition = table.get_partition(1)
	run(["sfdisk", "--part-label", device.dev, "1", "renamed"])

	table.read()

	assert table.get_partition(1) is partition
	assert partition.name == "renamed"


@pytest.mark.storage_utils
def test_delete_partition_removes_partition(tmp_path: Path) -> None:
	device = create_image(tmp_path / "disk.img", GPT_IMAGE_SCRIPT)
	table = get_table(device, GPTPartitionTable)

	table.delete_partition(2)

	assert [p.number for p in table.partitions] == [1]
	with pytest.raises(ValueError, match="Partition 2 does not exist"):
		table.delete_partition(2)


def test_set_id_and_create_write_label_with_id(disk_file: StorageDevice, fake_commands: CommandRecorder) -> None:
	table = GPTPartitionTable(disk_file, "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")

	table.set_id("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
	table.create()

	label = "label: gpt\nlabel-id: bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb\nwrite\n"
	assert fake_commands.calls == [(["sfdisk", disk_file.dev], label), (["sfdisk", disk_file.dev], label)]


def test_create_partition_writes_partition_to_sfdisk(disk_file: StorageDevice, fake_commands: CommandRecorder) -> None:
	fake_commands.outputs["sfdisk -J"] = sfdisk_json(
		"gpt", [{"node": f"{disk_file.dev}3", "type": LINUX_GPT_TYPE, "start": 2048, "size": 20480}]
	)
	table = GPTPartitionTable(disk_file)

	with pytest.raises(RuntimeError, match="does not exist or is not a block device"):
		table.create_partition(type="linux", number=3, start="1MiB", size="10MiB", name="data")

	script = fake_commands.inputs("sfdisk -N")[0]
	assert script is not None
	assert re.fullmatch(rf'type={LINUX_GPT_TYPE},uuid=[0-9a-f-]{{36}},name="data",start=2048,size=20480\n', script)
	assert fake_commands.commands[0] == ["sfdisk", "-N", "3", disk_file.dev]


@pytest.mark.parametrize("failing", ["sfdisk -N", "partprobe", "udevadm"])
def test_create_partition_raises_if_command_fails(disk_file: StorageDevice, fake_commands: CommandRecorder, failing: str) -> None:
	fake_commands.outputs["sfdisk -J"] = sfdisk_json("dos", [{"node": f"{disk_file.dev}1", "type": "83"}], "0x10")
	fake_commands.failures[failing] = "failed"
	table = MBRPartitionTable(disk_file)

	with pytest.raises(RuntimeError, match="failed"):
		table.create_partition(type="linux")

	assert fake_commands.names[-1].startswith(failing.split()[0])


# --- Conversion of MBR to GPT


@pytest.mark.storage_utils
def test_convert_to_gpt_keeps_layout_and_maps_types(tmp_path: Path) -> None:
	script = (
		"label: dos\nunit: sectors\n\n"
		"start=63, size=2000, type=83\n"
		"start=4096, size=20480, type=7, bootable\n"
		"start=30000, size=60000, type=5\n"
		"start=30063, size=10000, type=82\n"
	)
	device = create_image(tmp_path / "disk.img", script)
	mbr = get_table(device, MBRPartitionTable)

	gpt = mbr.convert_to_gpt()

	assert device.partition_table is gpt
	assert isinstance(StorageDevice(device.path).partition_table, GPTPartitionTable)
	assert [(p.number, p.type, p.start_sector, p.size_sectors) for p in gpt.partitions] == [
		(1, LINUX_GPT_TYPE, 63, 2000),
		(2, MS_BASIC_DATA_GPT_TYPE, 4096, 20480),
		(3, SWAP_GPT_TYPE, 30063, 10000),
	]


@pytest.mark.storage_utils
def test_convert_to_gpt_maps_bootable_flag_to_legacy_bios_attribute(tmp_path: Path) -> None:
	device = create_image(tmp_path / "disk.img", MBR_IMAGE_SCRIPT)

	gpt = get_table(device, MBRPartitionTable).convert_to_gpt()

	assert [p.attrs for p in gpt.partitions] == ["LegacyBIOSBootable", "", ""]


@pytest.mark.storage_utils
def test_convert_to_gpt_raises_and_keeps_mbr_if_there_is_no_room_for_backup_gpt(tmp_path: Path) -> None:
	script = f"label: dos\nunit: sectors\n\nstart=2048, size={50 * MIB // 512 - 2048}, type=83\n"
	device = create_image(tmp_path / "disk.img", script)

	with pytest.raises(RuntimeError, match="no room for the backup GPT"):
		get_table(device, MBRPartitionTable).convert_to_gpt()

	assert isinstance(StorageDevice(device.path).partition_table, MBRPartitionTable)


@pytest.mark.storage_utils
def test_convert_to_gpt_raises_and_keeps_mbr_on_unknown_partition_type(tmp_path: Path) -> None:
	device = create_image(tmp_path / "disk.img", "label: dos\nunit: sectors\n\nstart=2048, size=2048, type=a5\n")

	with pytest.raises(ValueError, match="Cannot convert MBR partition type"):
		get_table(device, MBRPartitionTable).convert_to_gpt()

	assert isinstance(StorageDevice(device.path).partition_table, MBRPartitionTable)


# --- Resizing of partitions


@pytest.mark.storage_utils
def test_resize_partition_changes_size_and_keeps_properties(tmp_path: Path) -> None:
	device = create_image(tmp_path / "disk.img", GPT_IMAGE_SCRIPT)
	table = get_table(device, GPTPartitionTable)
	partition = table.get_partition(1)

	partition.resize(30000, resize_filesystem=False)

	assert table.get_partition(1) is partition
	assert (partition.start, partition.size) == (2048 * 512, 30000 * 512)
	assert (partition.name, partition.uuid, partition.attrs) == ("data", "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "LegacyBIOSBootable")


@pytest.mark.storage_utils
def test_resize_partition_accepts_units(tmp_path: Path) -> None:
	device = create_image(tmp_path / "disk.img", GPT_IMAGE_SCRIPT)
	table = get_table(device, GPTPartitionTable)

	assert table.resize_partition(1, "10MiB", resize_filesystem=False).size == 10 * MIB


@pytest.mark.storage_utils
def test_resize_partition_without_size_grows_to_next_partition_or_end_of_disk(tmp_path: Path) -> None:
	device = create_image(tmp_path / "disk.img", GPT_IMAGE_SCRIPT)
	table = get_table(device, GPTPartitionTable)
	assert table.last_lba is not None

	assert table.resize_partition(1, resize_filesystem=False).size == (40960 - 2048) * 512
	assert table.resize_partition(2, resize_filesystem=False).size == (table.last_lba - 40960 + 1) * 512


@pytest.mark.storage_utils
@pytest.mark.parametrize(
	("number", "size", "error", "message"),
	[
		(1, 40000, ValueError, "exceeds the available space"),
		(1, 0, ValueError, "must be greater than zero"),
		(9, 100, ValueError, "Partition 9 does not exist"),
	],
)
def test_resize_partition_raises_on_invalid_request(tmp_path: Path, number: int, size: int, error: type[Exception], message: str) -> None:
	device = create_image(tmp_path / "disk.img", GPT_IMAGE_SCRIPT)
	table = get_table(device, GPTPartitionTable)

	with pytest.raises(error, match=message):
		table.resize_partition(number, size)

	assert table.get_partition(1).size == 20480 * 512


@pytest.mark.storage_utils
@pytest.mark.parametrize(
	("size", "expected_order"), [(10000, ["resize2fs", "sfdisk"]), (30000, ["sfdisk", "resize2fs"])], ids=["shrink", "grow"]
)
def test_resize_partition_resizes_filesystem_before_shrinking_and_after_growing(
	tmp_path: Path, fake_commands: CommandRecorder, size: int, expected_order: list[str]
) -> None:
	fake_commands.passthrough = {"sfdisk"}
	device = create_image(tmp_path / "disk.img", GPT_IMAGE_SCRIPT)
	table = get_table(device, GPTPartitionTable)
	fake_commands.outputs["blkid"] = "ext4"

	table.resize_partition(1, size)

	resizing = [c[0] for c in fake_commands.commands if c[0] in ("resize2fs", "sfdisk") and c[1:2] != ["-J"]]
	assert resizing == expected_order
	assert table.get_partition(1).size == size * 512


@pytest.mark.storage_utils
def test_resize_partition_does_not_touch_filesystem_if_not_requested_or_missing(tmp_path: Path, fake_commands: CommandRecorder) -> None:
	fake_commands.passthrough = {"sfdisk"}
	device = create_image(tmp_path / "disk.img", GPT_IMAGE_SCRIPT)
	table = get_table(device, GPTPartitionTable)

	table.resize_partition(1, 10000)  # no file system recognized
	fake_commands.outputs["blkid"] = "ext4"
	table.resize_partition(1, 12000, resize_filesystem=False)

	assert [c[0] for c in fake_commands.commands if c[0] in ("resize2fs", "e2fsck")] == []


@pytest.mark.storage_utils
@pytest.mark.parametrize(("file_system", "mounted", "error"), [("xfs", "", NotImplementedError), ("ext4", "/dev/x /mnt\n", RuntimeError)])
def test_resize_partition_refuses_unsupported_or_mounted_filesystem_without_changes(
	tmp_path: Path, fake_commands: CommandRecorder, file_system: str, mounted: str, error: type[Exception]
) -> None:
	fake_commands.passthrough = {"sfdisk"}
	device = create_image(tmp_path / "disk.img", GPT_IMAGE_SCRIPT)
	table = get_table(device, GPTPartitionTable)
	fake_commands.outputs["blkid"] = file_system
	fake_commands.outputs["findmnt"] = mounted

	with pytest.raises(error):
		table.resize_partition(1, 10000)

	assert table.get_partition(1).size == 20480 * 512


@pytest.mark.storage_utils
def test_resize_mbr_partition_keeps_type_and_bootable_flag(tmp_path: Path) -> None:
	device = create_image(tmp_path / "disk.img", MBR_IMAGE_SCRIPT)
	table = get_table(device, MBRPartitionTable)

	table.resize_partition(1, 30000, resize_filesystem=False)

	partition = table.get_partition(1)
	assert (partition.type, partition.bootable, partition.size_sectors) == ("83", True, 30000)
	assert table.get_partition(2).bootable is False


@pytest.mark.storage_utils
@pytest.mark.parametrize("number", [3, 5])
def test_resize_mbr_partition_refuses_extended_and_logical_partitions(tmp_path: Path, number: int) -> None:
	device = create_image(tmp_path / "disk.img", MBR_IMAGE_SCRIPT)
	table = get_table(device, MBRPartitionTable)

	with pytest.raises(NotImplementedError, match="extended and logical"):
		table.resize_partition(number, 5000, resize_filesystem=False)


# --- Real commands on loop devices


@pytest.mark.storage_utils
def test_gpt_table_id_can_be_set_and_is_read_back(loop_device: Callable[[int], StorageDevice]) -> None:
	device = loop_device(1)
	table = device.create_partition_table("GPT")
	assert isinstance(table, GPTPartitionTable)
	assert UUID(str(table.id))
	new_id = uuid4()

	table.set_id(new_id)
	table.read()

	assert table.id == str(new_id)
	assert table.str_id == str(new_id)


@pytest.mark.storage_utils
def test_gpt_table_can_be_created_with_given_id(loop_device: Callable[[int], StorageDevice]) -> None:
	table = loop_device(1).create_partition_table("GPT", "a0000000-0000-0000-0000-00000000000f")

	table.read()

	assert table.id == "a0000000-0000-0000-0000-00000000000f"


@pytest.mark.storage_utils
def test_gpt_partition_properties_can_be_changed_and_are_read_back(loop_device: Callable[[int], StorageDevice]) -> None:
	table = loop_device(10).create_partition_table("GPT")
	partition = table.create_partition(type=MS_BASIC_DATA_GPT_TYPE, number=1)

	partition.set_uuid("10000000-0000-0000-0000-000000000001")
	partition.set_type("56e49a75-462a-4ed8-bc43-28221e9a8aee")
	partition.set_name("my name")
	partition.set_attrs("LegacyBIOSBootable")
	table.read()

	assert table.get_partition(1) is partition
	assert (partition.uuid, partition.type, partition.name, partition.attrs) == (
		"10000000-0000-0000-0000-000000000001",
		"56e49a75-462a-4ed8-bc43-28221e9a8aee",
		"my name",
		"LegacyBIOSBootable",
	)
	partition.set_type("linux")
	partition.set_type(None)
	table.read()
	assert partition.type == "00000000-0000-0000-0000-000000000000"


@pytest.mark.storage_utils
def test_mbr_table_id_can_be_set_and_is_read_back(loop_device: Callable[[int], StorageDevice]) -> None:
	device = loop_device(1)
	table = device.create_partition_table("MBR")
	assert isinstance(table, MBRPartitionTable)
	assert isinstance(table.id, int)

	table.set_id(int("aabbccdd", 16))
	table.read()

	assert table.id == int("aabbccdd", 16)
	assert table.str_id == "0xaabbccdd"
	assert device.create_partition_table("MBR", "0xb0").str_id == "0x000000b0"


@pytest.mark.storage_utils
def test_gpt_partitions_are_created_read_and_deleted(loop_device: Callable[[int], StorageDevice]) -> None:
	device = loop_device(50)
	table = device.create_partition_table("GPT")
	gpt_id = table.id

	table.create_partition(type="uefi", start="1M", size="10M")
	table.create_partition(type="00000000-0000-0000-0000-000000000002", start="11M", size="11M", name="part 2")
	table.create_partition(type="00000000-0000-0000-0000-000000000003", start="22M", size="12M")
	table.create_partition(type="00000000-0000-0000-0000-000000000004", start="34M", size="1M")
	table.create_partition(type="00000000-0000-0000-0000-000000000005", start="49M", uuid="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")

	table = StorageDevice(device.dev).read_partition_table()
	assert isinstance(table, GPTPartitionTable)
	assert table.id == gpt_id
	assert table.get_partition(1).type == "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"
	assert (table.get_partition(1).start, table.get_partition(1).size) == (MIB, 9 * MIB)
	assert table.get_partition(2).name == "part 2"
	assert (table.get_partition(3).start, table.get_partition(3).size) == (20 * MIB, 11 * MIB)
	assert (table.get_partition(5).start, table.get_partition(5).size) == (46 * MIB, 3 * MIB)
	assert table.get_partition(5).uuid == "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"

	table.delete_partition(3)
	with pytest.raises(ValueError, match="Partition 3 does not exist"):
		table.get_partition(3)
	recreated = table.create_partition(number=3, type="00000000-0000-0000-0000-000000000003", start="22M", size="12M")
	assert (recreated.start, recreated.size) == (20 * MIB, 11 * MIB)


@pytest.mark.storage_utils
def test_mbr_partitions_are_created_read_and_deleted(loop_device: Callable[[int], StorageDevice]) -> None:
	device = loop_device(50)
	table = device.create_partition_table("MBR")
	mbr_id = table.id

	table.create_partition(type="linux", start="1M", size="10M", bootable=True)
	table.create_partition(type="a2", start="11M", size="11M")
	table.create_partition(type="a3", start="22M", size="12M")
	table.create_partition(type="a4", start="34M")

	table = StorageDevice(device.dev).read_partition_table()
	assert isinstance(table, MBRPartitionTable)
	assert table.id == mbr_id
	assert [(p.number, p.type, p.start, p.size) for p in table.partitions] == [
		(1, "83", MIB, 9 * MIB),
		(2, "a2", 10 * MIB, 10 * MIB),
		(3, "a3", 20 * MIB, 11 * MIB),
		(4, "a4", 32 * MIB, 18 * MIB),
	]
	assert table.get_partition(1).bootable is True

	table.delete_partition(3)
	with pytest.raises(ValueError, match="Partition 3 does not exist"):
		table.get_partition(3)
	assert len(table.create_partition(number=3, type="a3", start="22M", size="12M").path.name) > 0
	assert len(table.partitions) == 4


@pytest.mark.storage_utils
def test_create_partition_without_number_uses_lowest_unused_number(loop_device: Callable[[int], StorageDevice]) -> None:
	table = loop_device(50).create_partition_table("GPT")
	for _ in range(3):
		table.create_partition(type="linux", size="5MiB")
	table.delete_partition(2)

	assert table.create_partition(type="linux", size="5MiB").number == 2
	assert table.create_partition(type="linux", size="5MiB").number == 4


@pytest.mark.storage_utils
def test_create_partition_raises_if_number_skips_unused_numbers(loop_device: Callable[[int], StorageDevice]) -> None:
	table = loop_device(50).create_partition_table("GPT")

	with pytest.raises(RuntimeError, match="Partition 3 was not created"):
		table.create_partition(type="linux", number=3, size="5MiB")


@pytest.mark.storage_utils
def test_create_filesystem_creates_ntfs_with_label(loop_device: Callable[[int], StorageDevice]) -> None:
	table = loop_device(10).create_partition_table("GPT")
	partition = table.create_partition(type=MS_BASIC_DATA_GPT_TYPE)

	partition.create_filesystem("ntfs", "test label")

	assert run(["ntfslabel", partition.dev]).strip() == "test label"


@pytest.mark.storage_utils
@pytest.mark.parametrize(("partition_type", "file_system", "boot_record_types"), [("07", "ntfs", ("ntfs",)), ("0c", "fat32", ("fat16",))])
def test_boot_records_can_be_written_to_table_and_partition(
	loop_device: Callable[[int], StorageDevice], partition_type: str, file_system: str, boot_record_types: tuple[str, ...]
) -> None:
	table = loop_device(10).create_partition_table(PartitionTableType.MBR)
	assert isinstance(table, MBRPartitionTable)
	partition = table.create_partition(type=partition_type)
	partition.create_filesystem(file_system)

	table.write_boot_record()
	partition.write_boot_record()
	table.write_boot_record("mbr")
	for boot_record_type in boot_record_types:
		partition.write_boot_record(boot_record_type)


def ext4_filesystem_size(device: str) -> int:
	out = run(["dumpe2fs", "-h", device])
	values = dict(line.split(":", 1) for line in out.splitlines() if ":" in line)
	return int(values["Block count"]) * int(values["Block size"])


def ntfs_filesystem_size(device: str) -> int:
	# --force, because ntfsresize schedules a consistency check after a resize
	out = run(["ntfsresize", "--info", "--force", "--no-progress-bar", device])
	match = re.search(r"Current volume size\s*:\s*(\d+) bytes", out)
	assert match
	return int(match[1])


def write_test_file(partition: Partition, mount_point: Path, content: bytes) -> None:
	partition.mount(mount_point)
	try:
		partition.abs_path("data.bin").write_bytes(content)
	finally:
		partition.umount()


def read_test_file(partition: Partition, mount_point: Path) -> bytes:
	partition.mount(mount_point)
	try:
		return partition.abs_path("data.bin").read_bytes()
	finally:
		partition.umount()


@pytest.mark.storage_utils
def test_resize_partition_shrinks_and_grows_ext4_filesystem_without_losing_data(
	loop_device: Callable[[int], StorageDevice], tmp_path: Path
) -> None:
	table = loop_device(100).create_partition_table("GPT")
	partition = table.create_partition(type="linux", start="1MiB", size="40MiB")
	partition.create_filesystem("ext4")
	mount_point = tmp_path / "mnt"
	content = os.urandom(5 * MIB)
	write_test_file(partition, mount_point, content)

	partition.resize("20MiB")

	assert partition.size == 20 * MIB
	assert 10 * MIB < ext4_filesystem_size(partition.dev) <= partition.size
	run(["e2fsck", "-fn", partition.dev])
	assert read_test_file(partition, mount_point) == content

	partition.resize()

	assert table.last_lba is not None
	assert partition.size == (table.last_lba - partition.start_sector + 1) * 512
	assert partition.size - MIB < ext4_filesystem_size(partition.dev) <= partition.size
	run(["e2fsck", "-fn", partition.dev])
	assert read_test_file(partition, mount_point) == content


@pytest.mark.storage_utils
def test_resize_partition_grows_ntfs_filesystem(loop_device: Callable[[int], StorageDevice]) -> None:
	table = loop_device(100).create_partition_table("GPT")
	partition = table.create_partition(type="ms_basic_data", start="1MiB", size="30MiB")
	partition.create_filesystem("ntfs")
	assert ntfs_filesystem_size(partition.dev) <= 30 * MIB

	partition.resize("60MiB")

	assert partition.size == 60 * MIB
	assert 59 * MIB < ntfs_filesystem_size(partition.dev) <= partition.size


@pytest.mark.storage_utils
def test_resize_partition_shrinks_ntfs_filesystem(loop_device: Callable[[int], StorageDevice]) -> None:
	table = loop_device(100).create_partition_table("GPT")
	partition = table.create_partition(type="ms_basic_data", start="1MiB", size="60MiB")
	partition.create_filesystem("ntfs")

	partition.resize("30MiB")

	assert partition.size == 30 * MIB
	assert 29 * MIB < ntfs_filesystem_size(partition.dev) <= partition.size


@pytest.mark.storage_utils
def test_resize_partition_cannot_resize_ntfs_again_before_it_was_checked(loop_device: Callable[[int], StorageDevice]) -> None:
	table = loop_device(100).create_partition_table("GPT")
	partition = table.create_partition(type="ms_basic_data", start="1MiB", size="30MiB")
	partition.create_filesystem("ntfs")
	partition.resize("50MiB")

	with pytest.raises(RuntimeError, match="scheduled for check"):
		partition.resize("40MiB")

	assert partition.size == 50 * MIB


@pytest.mark.storage_utils
def test_resize_partition_can_clear_ntfs_check_flag_to_resize_again(loop_device: Callable[[int], StorageDevice]) -> None:
	table = loop_device(100).create_partition_table("GPT")
	partition = table.create_partition(type="ms_basic_data", start="1MiB", size="30MiB")
	partition.create_filesystem("ntfs")

	partition.resize("60MiB", clear_ntfs_check_flag=True)
	partition.resize("40MiB", clear_ntfs_check_flag=True)
	partition.resize("50MiB", clear_ntfs_check_flag=True)

	assert partition.size == 50 * MIB
	assert 49 * MIB < ntfs_filesystem_size(partition.dev) <= partition.size
	run(["ntfsresize", "--info", "--no-progress-bar", partition.dev])  # fails if the check flag is set


@pytest.mark.storage_utils
def test_resize_partition_keeps_partition_if_ntfs_is_inconsistent(loop_device: Callable[[int], StorageDevice]) -> None:
	table = loop_device(100).create_partition_table("GPT")
	partition = table.create_partition(type="ms_basic_data", start="1MiB", size="30MiB")
	partition.create_filesystem("ntfs")
	with open(partition.dev, "rb+") as device:
		boot_sector = device.read(512)
		bytes_per_cluster = int.from_bytes(boot_sector[11:13], "little") * boot_sector[13]
		mft_cluster = int.from_bytes(boot_sector[0x30:0x38], "little")
		device.seek(mft_cluster * bytes_per_cluster + 6 * 1024)  # record of $Bitmap
		device.write(b"BAAD")

	with pytest.raises(RuntimeError, match="is inconsistent"):
		partition.resize("50MiB", clear_ntfs_check_flag=True)

	assert partition.size == 30 * MIB


@pytest.mark.storage_utils
def test_resize_mbr_partition_resizes_ext4_filesystem(loop_device: Callable[[int], StorageDevice], tmp_path: Path) -> None:
	table = loop_device(100).create_partition_table("MBR")
	partition = table.create_partition(type="linux", start="1MiB", size="40MiB", bootable=True)
	partition.create_filesystem("ext4")
	mount_point = tmp_path / "mnt"
	content = os.urandom(MIB)
	write_test_file(partition, mount_point, content)

	partition.resize("20MiB")

	assert partition.size == 20 * MIB
	run(["e2fsck", "-fn", partition.dev])
	assert read_test_file(partition, mount_point) == content


@pytest.mark.storage_utils
def test_convert_to_gpt_keeps_file_systems_and_data(loop_device: Callable[[int], StorageDevice], tmp_path: Path) -> None:
	mbr = loop_device(100).create_partition_table("MBR")
	assert isinstance(mbr, MBRPartitionTable)
	mbr.create_partition(type="linux", start="1MiB", size="30MiB", bootable=True)
	mbr.create_partition(type="ms_basic_data", size="30MiB")
	mbr.get_partition(1).create_filesystem("ext4")
	mbr.get_partition(2).create_filesystem("ntfs")
	mount_point = tmp_path / "mnt"
	content = os.urandom(MIB)
	write_test_file(mbr.get_partition(1), mount_point, content)

	gpt = mbr.convert_to_gpt()

	assert [p.get_filesystem_type() for p in gpt.partitions] == ["ext4", "ntfs"]
	assert gpt.get_partition(1).attrs == "LegacyBIOSBootable"
	assert read_test_file(gpt.get_partition(1), mount_point) == content


@pytest.mark.storage_utils
def test_get_disks_returns_storage_devices() -> None:
	for disk in get_disks():
		assert isinstance(disk, StorageDevice)
		assert disk.path
		assert disk.size

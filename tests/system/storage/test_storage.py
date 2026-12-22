# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
storage tests
"""

import errno
import os
import platform
import re
from collections.abc import Callable
from pathlib import Path, PureWindowsPath
from unittest.mock import Mock, call
from uuid import UUID, uuid4

import pytest

from opsi.logging import LOG_WARNING
from opsi.testing.helper import log_stream

if platform.system() != "Linux":
	pytest.skip("storage tests are only relevant on Linux", allow_module_level=True)

import opsi.system.storage._storage as storage_module
from opsi.system.storage import (
	GPTPartition,
	GPTPartitionTable,
	MBRPartition,
	MBRPartitionTable,
	Partition,
	PartitionTable,
	StorageDevice,
	get_disks,
)
from opsi.system.storage._storage import PartitionTableType, _run_command


@pytest.mark.parametrize("table_class", [GPTPartitionTable, MBRPartitionTable])
@pytest.mark.parametrize("result", ["success", "sfdisk", "read", "partprobe", "udevadm", "missing", "not_block"])
def test_create_partition_device_ready(
	monkeypatch: pytest.MonkeyPatch, table_class: type[GPTPartitionTable | MBRPartitionTable], result: str
) -> None:
	monkeypatch.setattr(StorageDevice, "_get_info", lambda self: None)
	table = table_class(StorageDevice("/dev/testdisk"))
	if isinstance(table, GPTPartitionTable):
		requested = GPTPartition(partition_table=table, number=1, type="linux")
		created = GPTPartition(partition_table=table, number=1, type="linux")
	else:
		requested = MBRPartition(partition_table=table, number=1, type="linux")
		created = MBRPartition(partition_table=table, number=1, type="linux")
	created.path = Mock(spec=Path)
	created.path.exists.return_value = result != "missing"
	created.path.is_block_device.return_value = result != "not_block"
	operations = Mock()

	def run_command(command: list[str], input: str | None = None) -> str:
		if command[0] == result:
			raise RuntimeError(f"{result} failed")
		return ""

	def read() -> None:
		if result == "read":
			raise RuntimeError("read failed")
		if isinstance(table, GPTPartitionTable):
			assert isinstance(created, GPTPartition)
			table._partitions = {1: created}
		else:
			assert isinstance(created, MBRPartition)
			table._partitions = {1: created}

	operations.attach_mock(Mock(side_effect=run_command), "command")
	operations.attach_mock(Mock(side_effect=read), "read")
	operations.attach_mock(created.path.exists, "exists")
	operations.attach_mock(created.path.is_block_device, "is_block_device")
	monkeypatch.setattr(storage_module, "_run_command", operations.command)
	monkeypatch.setattr(table, "read", operations.read)

	if result == "success":
		assert table._create_partition(requested) is created
	else:
		message = "does not exist or is not a block device" if result in ("missing", "not_block") else f"{result} failed"
		with pytest.raises(RuntimeError, match=message):
			table._create_partition(requested)

	expected_calls = [
		call.command(["sfdisk", "-N", "1", "/dev/testdisk"], input=requested._sfdisk_command()),
		call.read(),
		call.command(["partprobe", "/dev/testdisk"]),
		call.command(["udevadm", "settle", "--timeout=30"]),
		call.exists(),
		call.is_block_device(),
	]
	call_count = {"sfdisk": 1, "read": 2, "partprobe": 3, "udevadm": 4, "missing": 5}.get(result, 6)
	assert operations.mock_calls == expected_calls[:call_count]


@pytest.mark.storage_utils
def test_get_disks() -> None:
	for disk in get_disks():
		assert isinstance(disk, StorageDevice)
		assert disk.path
		assert disk.size
		# assert disk.model
		# assert disk.serial
		print(disk)
		print(disk.partition_table)


def test_process_offset() -> None:
	device = StorageDevice(path="/tmp/none")
	device.size = 100 * 1024**3  # 100 GiB
	table = GPTPartitionTable(device)

	part = GPTPartition(partition_table=table, number=1, start=1, size=1, type="ebd0a0a2-b9e5-4433-87c0-68b6b72699c7")
	assert part.start == 512
	assert part.size == 512

	part = GPTPartition(partition_table=table, number=1, start="2MiB", size="2MIb", type="ebd0a0a2-b9e5-4433-87c0-68b6b72699c7")
	assert part.start == 2097152
	assert part.start % 2048 == 0
	assert part.size == 2097152
	assert part.size % 2048 == 0

	part = GPTPartition(partition_table=table, number=1, start="3MB", size="3GB", type="ebd0a0a2-b9e5-4433-87c0-68b6b72699c7")
	assert part.start == 2097152
	assert part.start % 2048 == 0
	assert part.size == 2999975936
	assert part.size % 2048 == 0

	part = GPTPartition(partition_table=table, number=1, start="10%", size="50%", type="ebd0a0a2-b9e5-4433-87c0-68b6b72699c7")
	assert part.start == 10737418240
	assert part.start % 2048 == 0
	assert part.size == 53687091200
	assert part.size % 2048 == 0

	part = GPTPartition(partition_table=table, number=1, start=None, size=None, type="ebd0a0a2-b9e5-4433-87c0-68b6b72699c7")
	assert part.start == 0
	assert part.size == 0


@pytest.mark.parametrize("sector_size", [512, 4096])
@pytest.mark.parametrize(
	("value", "expected"),
	[
		(None, 0),
		("", 0),
		("-", 0),
		(1, 1),
		("2048", 2048),
		("4KiB", 4096),
		("4096B", 4096),
		("10MiB", 10 * 1024**2),
		("10 MiB", 10 * 1024**2),
		("10mib", 10 * 1024**2),
		("1.5GiB", 1610612736),
		("1M", 1024**2),
		("1MB", 1024**2),
		("10M", 9 * 1024**2),
		("10MB", 9 * 1024**2),
		("10m", 9 * 1024**2),
		("1GB", 953 * 1024**2),
		("1.5 GB", 1430 * 1024**2),
		("50%", 50 * 1024**3),
		("12.5%", 12800 * 1024**2),
		("100%", 100 * 1024**3),
	],
)
def test_parse_size_converts_units_to_bytes(
	monkeypatch: pytest.MonkeyPatch, sector_size: int, value: str | int | None, expected: int
) -> None:
	monkeypatch.setattr(StorageDevice, "_get_info", _noop_get_info)
	monkeypatch.setattr(StorageDevice, "_ioctl_read", lambda self, code: sector_size)
	device = StorageDevice(path="/dev/test")
	device.size = 100 * 1024**3
	table = GPTPartitionTable(device)
	table.sector_size = sector_size
	partition = GPTPartition(table, 1, type="linux")

	# Sectors depend on the sector size
	if isinstance(value, int) or (isinstance(value, str) and value.isdigit()):
		expected = int(value) * sector_size
	assert device.parse_size(value) == expected
	assert partition.parse_size(value) == expected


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
def test_parse_size_raises_on_invalid_value(monkeypatch: pytest.MonkeyPatch, value: str | int, message: str) -> None:
	monkeypatch.setattr(StorageDevice, "_get_info", _noop_get_info)
	monkeypatch.setattr(StorageDevice, "_ioctl_read", lambda self, code: 4096)
	device = StorageDevice(path="/dev/test")
	device.size = 100 * 1024**3

	with pytest.raises(ValueError, match=message):
		device.parse_size(value)


def test_parse_size_raises_on_percentage_without_device_size(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(StorageDevice, "_get_info", _noop_get_info)
	monkeypatch.setattr(StorageDevice, "_ioctl_read", lambda self, code: 512)

	with pytest.raises(ValueError, match="known size of the device"):
		StorageDevice(path="/dev/test").parse_size("10%")


@pytest.mark.parametrize("value", ["10MiB", "10MB", "10M", "20480", 20480, "30%"])
def test_functions_accept_the_same_units(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str | int) -> None:
	table = _create_gpt_image(tmp_path / "dev")
	monkeypatch.setattr(StorageDevice, "get_filesystem_type", lambda self: None)
	expected = table.get_partition(1).parse_size(value)

	assert GPTPartition(table, 3, type="linux", start=value, size=value).size == expected
	assert GPTPartition(table, 3, type="linux", start=value, size=value).start == expected
	assert table.resize_partition(1, value).size == expected


@pytest.mark.storage_utils
def test_storage_device_info(tmp_path: Path) -> None:
	device_path = tmp_path / "dev"
	device_path.write_bytes(bytearray(4096))
	device = StorageDevice(path=device_path)
	assert device.size == 4096
	assert device.model is None


@pytest.mark.storage_utils
def test_wipe_metadata(tmp_path: Path) -> None:
	device_path = tmp_path / "dev"
	mib = 1024**2
	device_path.write_bytes(b"x" * (4 * mib))
	device = StorageDevice(path=device_path)
	device.wipe_metadata()
	assert device_path.read_bytes() == (b"\0" * mib) + (b"x" * 2 * mib) + (b"\0" * mib)

	device_path.write_bytes(b"x" * 2048)
	device.wipe_metadata()
	assert device_path.read_bytes() == b"\0" * 2048


@pytest.mark.storage_utils
def test_set_ids(loop_device: Callable[[int], StorageDevice]) -> None:  # pylint: disable=too-many-statements
	device = loop_device(1)

	# GPT
	partition_table: PartitionTable = device.create_partition_table("GPT")
	assert partition_table.id
	assert isinstance(partition_table.id, str)
	assert UUID(partition_table.id)

	gpt_id = partition_table.id
	partition_table.read()

	assert gpt_id == partition_table.id
	new_gpt_id = uuid4()
	partition_table.set_id(new_gpt_id)
	assert partition_table.id == str(new_gpt_id)
	assert partition_table.str_id == str(new_gpt_id)

	gpt_id = partition_table.id
	partition_table.read()
	assert partition_table.id == str(new_gpt_id)

	partition_table = device.create_partition_table("GPT", "a0000000-0000-0000-0000-00000000000f")
	assert partition_table.id == "a0000000-0000-0000-0000-00000000000f"
	partition_table.read()
	assert partition_table.id == "a0000000-0000-0000-0000-00000000000f"

	partition_table.create_partition(type="ebd0a0a2-b9e5-4433-87c0-68b6b72699c7", number=1)
	partition_table.read()
	part = partition_table.get_partition(1)
	assert part.uuid
	assert isinstance(part.uuid, str)
	assert UUID(part.uuid)
	assert part.type == "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7"

	part.set_uuid("10000000-0000-0000-0000-000000000001")
	assert part.uuid == "10000000-0000-0000-0000-000000000001"
	partition_table.read()
	part = partition_table.get_partition(1)
	assert part.uuid == "10000000-0000-0000-0000-000000000001"

	part.set_type(None)
	assert part.type == "00000000-0000-0000-0000-000000000000"
	partition_table.read()
	part = partition_table.get_partition(1)
	assert part.type == "00000000-0000-0000-0000-000000000000"

	part.set_type("56e49a75-462a-4ed8-bc43-28221e9a8aee")
	assert part.type == "56e49a75-462a-4ed8-bc43-28221e9a8aee"
	partition_table.read()
	part = partition_table.get_partition(1)
	assert part.type == "56e49a75-462a-4ed8-bc43-28221e9a8aee"

	part.set_type("linux")
	assert part.type == "0fc63daf-8483-4772-8e79-3d69d8477de4"
	partition_table.read()
	part = partition_table.get_partition(1)
	assert part.type == "0fc63daf-8483-4772-8e79-3d69d8477de4"

	# MBR
	partition_table = device.create_partition_table("MBR")
	assert partition_table.id
	assert isinstance(partition_table.id, int)

	mbr_id = partition_table.id
	partition_table.read()

	assert mbr_id == partition_table.id
	new_mbr_id = int("aabbccdd", 16)
	partition_table.set_id(new_mbr_id)
	assert partition_table.id == new_mbr_id
	assert partition_table.str_id == "0xaabbccdd"

	mbr_id = partition_table.id
	partition_table.read()
	assert partition_table.id == new_mbr_id

	partition_table = device.create_partition_table("MBR", "0xb0")
	assert partition_table.str_id == "0x000000b0"
	partition_table.read()
	assert partition_table.str_id == "0x000000b0"


@pytest.mark.storage_utils
def test_create_and_read_partition_table(loop_device: Callable[[int], StorageDevice]) -> None:  # pylint: disable=too-many-statements
	device = loop_device(50)

	# GPT
	partition_table: PartitionTable = device.create_partition_table("GPT")
	assert isinstance(partition_table, GPTPartitionTable)
	assert isinstance(partition_table.id, str)
	assert UUID(partition_table.id)
	gpt_id = partition_table.id

	partition_table.create_partition(type="uefi", start="1M", size="10M")
	partition_table.create_partition(type="00000000-0000-0000-0000-000000000002", start="11M", size="11M", name="part 2")
	partition_table.create_partition(type="00000000-0000-0000-0000-000000000003", start="22M", size="12M")
	partition_table.create_partition(type="00000000-0000-0000-0000-000000000004", start="34M", size="1M")
	partition_table.create_partition(type="00000000-0000-0000-0000-000000000005", start="49M", uuid="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
	print(partition_table.partitions)

	assert partition_table.get_partition(1).type == "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"
	assert partition_table.get_partition(1).number == 1
	assert partition_table.get_partition(1).start == 1048576
	assert partition_table.get_partition(1).size == 9437184
	assert partition_table.get_partition(1).uuid
	assert isinstance(partition_table.get_partition(1).uuid, str)
	assert UUID(partition_table.get_partition(1).uuid)
	assert partition_table.get_partition(2).name == "part 2"
	assert partition_table.get_partition(3).number == 3
	assert partition_table.get_partition(3).start == 20971520
	assert partition_table.get_partition(3).size == 11534336
	assert partition_table.get_partition(5).number == 5
	assert partition_table.get_partition(5).start == 48234496
	assert partition_table.get_partition(5).size == 3145728
	assert partition_table.get_partition(5).uuid == "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"

	device = StorageDevice(path=device.dev)
	partition_table = device.read_partition_table()
	assert isinstance(partition_table, GPTPartitionTable)
	assert gpt_id == partition_table.id

	assert partition_table.get_partition(5).uuid == "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
	partition_table.delete_partition(3)
	with pytest.raises(ValueError, match="Partition 3 does not exist"):
		partition_table.get_partition(3)

	partition_table.create_partition(number=3, type="00000000-0000-0000-0000-000000000003", start="22M", size="12M")
	assert partition_table.get_partition(3).number == 3
	assert partition_table.get_partition(3).start == 20971520
	assert partition_table.get_partition(3).size == 11534336

	# MBR
	device = StorageDevice(path=device.dev)
	partition_table = device.create_partition_table("MBR")
	assert isinstance(partition_table, MBRPartitionTable)
	assert isinstance(partition_table.id, int)
	mbr_id = partition_table.id

	partition_table.create_partition(type="linux", start="1M", size="10M", bootable=True)
	partition_table.create_partition(type="a2", start="11M", size="11M")
	partition_table.create_partition(type="a3", start="22M", size="12M")
	partition_table.create_partition(type="a4", start="34M")
	print(partition_table.partitions)

	assert partition_table.get_partition(1).type == "83"
	assert partition_table.get_partition(1).number == 1
	assert partition_table.get_partition(1).start == 1048576
	assert partition_table.get_partition(1).size == 9437184
	assert partition_table.get_partition(2).number == 2
	assert partition_table.get_partition(2).start == 10485760
	assert partition_table.get_partition(2).size == 10485760
	assert partition_table.get_partition(3).number == 3
	assert partition_table.get_partition(3).start == 20971520
	assert partition_table.get_partition(3).size == 11534336
	assert partition_table.get_partition(4).number == 4
	assert partition_table.get_partition(4).start == 33554432
	assert partition_table.get_partition(4).size == 18874368

	device = StorageDevice(path=device.dev)
	partition_table = device.read_partition_table()
	assert isinstance(partition_table, MBRPartitionTable)
	assert mbr_id == partition_table.id
	assert partition_table.get_partition(1).start == 1048576
	assert partition_table.get_partition(4).size == 18874368

	parts = partition_table.partitions
	assert len(parts) == 4
	partition_table.delete_partition(3)
	parts = partition_table.partitions
	assert len(parts) == 3
	with pytest.raises(ValueError, match="Partition 3 does not exist"):
		partition_table.get_partition(3)

	partition_table.create_partition(number=3, type="a3", start="22M", size="12M")
	assert partition_table.get_partition(3).number == 3
	assert partition_table.get_partition(3).start == 20971520
	assert partition_table.get_partition(3).size == 11534336

	parts = partition_table.partitions
	assert len(parts) == 4


@pytest.mark.storage_utils
def test_create_filesystem(loop_device: Callable[[int], StorageDevice]) -> None:
	device = loop_device(10)
	table = device.create_partition_table("GPT")
	partition = table.create_partition(type="ebd0a0a2-b9e5-4433-87c0-68b6b72699c7")
	partition.create_filesystem("ntfs", "test label")
	out = _run_command(["ntfslabel", partition.dev])
	assert out.strip() == "test label"


@pytest.mark.storage_utils
def test_create_boot_record(loop_device: Callable[[int], StorageDevice]) -> None:
	device = loop_device(10)

	table = device.create_partition_table(PartitionTableType.MBR)
	partition = table.create_partition(type="07")
	partition.create_filesystem("ntfs")
	table.write_boot_record()
	partition.write_boot_record()
	table.write_boot_record("mbr")
	partition.write_boot_record("ntfs")

	table = device.create_partition_table("MBR")
	partition = table.create_partition(type="0c")
	partition.create_filesystem("fat32")
	table.write_boot_record()
	partition.write_boot_record()
	table.write_boot_record("mbrdos")
	partition.write_boot_record("fat16")


def test_abs_path_win_path() -> None:
	device = StorageDevice(path="/not/existent")

	mount_point = "/mnt/win"
	windows_drive = "c"
	device.set_mount_point(mount_point)
	device.set_windows_drive(windows_drive)

	path: Path | PureWindowsPath = device.abs_path("windows/system32")
	assert isinstance(path, Path)
	assert str(path) == f"{mount_point}/windows/system32"
	path = device.abs_path("/windows/system32")
	assert str(path) == f"{mount_point}/windows/system32"

	path = device.win_path("windows/system32")
	assert isinstance(path, PureWindowsPath)
	assert str(path) == f"{windows_drive}:\\windows\\system32"
	path = device.win_path("/windows/system32")
	assert str(path) == f"{windows_drive}:\\windows\\system32"


def _noop_get_info(self: StorageDevice) -> None:
	return None


def test_get_block_devices_and_get_disks_filter_non_disk_entries(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(storage_module, "_run_command", lambda command: '{"blockdevices": [{"name": "/dev/testdisk", "type": "disk"}]}')
	assert storage_module._get_block_devices() == [{"name": "/dev/testdisk", "type": "disk"}]

	monkeypatch.setattr(StorageDevice, "_get_info", _noop_get_info)
	monkeypatch.setattr(
		storage_module,
		"_get_block_devices",
		lambda: [
			{"name": "/dev/testdisk", "type": "disk"},
			{"name": "/dev/testdisk1", "type": "part"},
			{"name": "/dev/sdb", "type": "disk"},
		],
	)

	disks = get_disks()

	assert [disk.dev for disk in disks] == ["/dev/testdisk", "/dev/sdb"]


def test_storage_device_populates_block_device_info_and_ignores_runtime_errors(monkeypatch: pytest.MonkeyPatch) -> None:
	def fake_read_partition_table(self: StorageDevice) -> None:
		raise RuntimeError("failed to read")

	monkeypatch.setattr(
		storage_module,
		"_get_block_devices",
		lambda: [{"name": "/dev/test0", "size": 2048, "model": "model-x", "serial": "serial-y"}],
	)
	monkeypatch.setattr(StorageDevice, "read_partition_table", fake_read_partition_table)

	device = StorageDevice(path="/dev/test0")

	assert device.dev == "/dev/test0"
	assert device.size == 2048
	assert device.model == "model-x"
	assert device.serial == "serial-y"
	assert str(device) == "StorageDevice(path=/dev/test0, size=2048, model='model-x', serial='serial-y')"


def test_storage_device_file_metadata_mounting_and_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
	device_path = tmp_path / "device.img"
	device_path.write_bytes(b"x" * 2048)
	device = StorageDevice(path=device_path)

	assert device.size == 2048
	device.wipe_metadata()
	assert device_path.read_bytes() == b"\0" * 2048

	monkeypatch.setattr(StorageDevice, "_get_info", _noop_get_info)
	mounted_device = StorageDevice(path="/dev/test1")
	commands: list[list[str]] = []

	def fake_run_command(command: list[str], input: str | None = None, valid_returncodes: list[int] | None = None) -> str:
		commands.append(command)
		return ""

	monkeypatch.setattr(storage_module, "_run_command", fake_run_command)

	with pytest.raises(RuntimeError, match="mount_point not defined"):
		mounted_device.mount()
	with pytest.raises(RuntimeError, match="Not mounted"):
		mounted_device.umount()
	with pytest.raises(ValueError, match="mount_point not set"):
		mounted_device.abs_path("file")
	with pytest.raises(ValueError, match="windows_drive not set"):
		mounted_device.win_path("file")

	mount_point = tmp_path / "mnt"
	mounted_device.mount(mount_point)
	mounted_device.set_windows_drive("D")

	assert mount_point.is_dir()
	assert commands[0] == ["mount", "/dev/test1", str(mount_point)]
	assert mounted_device.abs_path(None) == mount_point
	assert mounted_device.abs_path("etc/hosts") == mount_point / "etc/hosts"
	assert mounted_device.abs_path("/etc/hosts") == mount_point / "etc/hosts"
	assert mounted_device.win_path(None) == PureWindowsPath("d:/")
	assert mounted_device.win_path("windows/system32") == PureWindowsPath("d:/windows/system32")
	assert mounted_device.win_path(mount_point / "windows/system32") == PureWindowsPath("d:/windows/system32")

	mounted_device.umount()
	assert commands[1] == ["umount", str(mount_point)]


def test_create_partition_table_and_filesystem_commands(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(StorageDevice, "_get_info", _noop_get_info)
	device = StorageDevice(path="/dev/test2")
	created: list[str] = []
	read: list[str] = []
	commands: list[list[str]] = []

	def fake_create(self: PartitionTable) -> None:
		created.append(type(self).__name__)

	def fake_read(self: PartitionTable) -> None:
		read.append(type(self).__name__)

	def fake_run_command(command: list[str], input: str | None = None, valid_returncodes: list[int] | None = None) -> str:
		commands.append(command)
		return ""

	monkeypatch.setattr(GPTPartitionTable, "create", fake_create)
	monkeypatch.setattr(GPTPartitionTable, "read", fake_read)
	monkeypatch.setattr(MBRPartitionTable, "create", fake_create)
	monkeypatch.setattr(MBRPartitionTable, "read", fake_read)
	monkeypatch.setattr(storage_module, "_run_command", fake_run_command)

	gpt_table = device.create_partition_table(PartitionTableType.GPT)
	mbr_table = device.create_partition_table("MBR", 123)

	assert isinstance(gpt_table, GPTPartitionTable)
	assert isinstance(mbr_table, MBRPartitionTable)
	assert created == ["GPTPartitionTable", "MBRPartitionTable"]
	assert read == ["GPTPartitionTable", "MBRPartitionTable"]

	with pytest.raises(ValueError, match="Invalid value 'bsd' for partition table type, supported values are: 'GPT', 'MBR'"):
		device.create_partition_table("bsd")

	device.create_filesystem("fat32", "EFI")
	device.create_filesystem("ntfs", "System")
	device.create_filesystem("ext4")

	assert commands == [
		["mkfs.vfat", "-F", "32", "-n", "EFI", "/dev/test2"],
		["mkfs.ntfs", "--fast", "--force", "-L", "System", "/dev/test2"],
		["mkfs.ext4", "/dev/test2"],
	]


def test_partition_offset_validation_and_base_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(StorageDevice, "_get_info", _noop_get_info)
	device = StorageDevice(path="/dev/test3")
	table = PartitionTable(device, "id")
	partition = Partition(table, 1, type="dummy", path=tmp_path / "part.img")

	assert str(partition) == "Partition(number=1, start=0, size=0)"
	with pytest.raises(NotImplementedError):
		partition._sfdisk_command()
	assert partition.parse_size("4KiB") == 4096
	assert (partition.start_sector, partition.size_sectors) == (0, 0)


def test_mbr_partition_and_partition_table_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(StorageDevice, "_get_info", _noop_get_info)
	device = StorageDevice(path="/dev/test4")
	table = MBRPartitionTable(device, "0x10")

	assert table.str_id == "0x00000010"

	with pytest.raises(ValueError, match="Invalid partition number"):
		MBRPartition(table, 0, type="83")
	with pytest.raises(ValueError, match="Invalid type"):
		MBRPartition(table, 1, type="invalid")

	with log_stream(LOG_WARNING, format="%(message)s") as stream:
		partition = MBRPartition(table, 5, type="linux", start=1, size=2, path="/dev/test4p5", bootable=True)

	assert "Logical MBR partitions not supported" in stream.getvalue()
	assert partition._sfdisk_command() == "type=83,start=1,size=2,bootable\n"

	boot_calls: list[list[str]] = []
	boot_outputs = iter(
		[
			"unable to automaticly select boot record: ntfs file system",
			"success",
			"usage: ms-sys",
		]
	)

	def fake_boot_command(command: list[str], input: str | None = None, valid_returncodes: list[int] | None = None) -> str:
		boot_calls.append(command)
		return next(boot_outputs)

	monkeypatch.setattr(storage_module, "_run_command", fake_boot_command)
	partition.write_boot_record()
	assert boot_calls == [
		["ms-sys", "-f", "-w", "/dev/test4p5"],
		["ms-sys", "-f", "--ntfs", "/dev/test4p5"],
	]

	with pytest.raises(RuntimeError, match="Failed to write boot record"):
		partition.write_boot_record("fat16")

	table_calls: list[list[str]] = []
	table_outputs = iter(["unable to automaticly select boot record", "success", "unable to write"])

	def fake_table_command(command: list[str], input: str | None = None, valid_returncodes: list[int] | None = None) -> str:
		table_calls.append(command)
		return next(table_outputs)

	monkeypatch.setattr(storage_module, "_run_command", fake_table_command)
	table.write_boot_record()
	assert table_calls == [
		["ms-sys", "-f", "-w", "/dev/test4"],
		["ms-sys", "-f", "--mbr7", "/dev/test4"],
	]
	with pytest.raises(RuntimeError, match="Failed to write boot record"):
		table.write_boot_record("mbr")

	auto_created: list[tuple[int, str]] = []

	def fake_create_partition(self: MBRPartitionTable, partition: MBRPartition) -> MBRPartition:
		auto_created.append((partition.number, partition.type))
		return partition

	monkeypatch.setattr(MBRPartitionTable, "_create_partition", fake_create_partition)
	table._partitions = {1: partition}
	auto_partition = table.create_partition(type="83")
	assert auto_partition.number == 2
	assert auto_created == [(2, "83")]


def test_gpt_partition_and_partition_table_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(StorageDevice, "_get_info", _noop_get_info)
	device = StorageDevice(path="/dev/test5")
	table = GPTPartitionTable(device, uuid4())
	partition_uuid = uuid4()

	assert table.id == table.str_id

	with pytest.raises(ValueError, match="Invalid partition number"):
		GPTPartition(table, 129, type="linux")

	partition = GPTPartition(table, 1, type="linux", start=1, size=2, name="data", uuid=partition_uuid)
	assert partition.type == "0fc63daf-8483-4772-8e79-3d69d8477de4"
	assert partition.uuid == str(partition_uuid)
	assert partition._sfdisk_command() == (f'type=0fc63daf-8483-4772-8e79-3d69d8477de4,uuid={partition_uuid},name="data",start=1,size=2\n')
	attr_partition = GPTPartition(table, 3, type="linux", attrs="RequiredPartition LegacyBIOSBootable GUID:48,60")
	assert attr_partition.attrs == "RequiredPartition,LegacyBIOSBootable,GUID:48,60"
	assert attr_partition._sfdisk_command().endswith(',attrs="RequiredPartition,LegacyBIOSBootable,GUID:48,60"\n')
	with pytest.raises(ValueError, match="Invalid GPT attribute"):
		GPTPartition(table, 3, type="linux", attrs="bad;attr")
	assert GPTPartition(table, 2, type=None).type == "00000000-0000-0000-0000-000000000000"  # ty: ignore[invalid-argument-type]
	assert GPTPartition(table, 5, type=partition_uuid).type == str(partition_uuid)  # ty: ignore[invalid-argument-type]

	with pytest.raises(ValueError, match="Invalid type"):
		GPTPartition(table, 4, type="invalid")

	commands: list[list[str]] = []

	def fake_run_command(command: list[str], input: str | None = None, valid_returncodes: list[int] | None = None) -> str:
		commands.append(command)
		return ""

	monkeypatch.setattr(storage_module, "_run_command", fake_run_command)
	partition.set_uuid("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
	partition.set_type(None)
	partition.set_name("EFI")
	partition.set_attrs("LegacyBIOSBootable")

	assert commands == [
		["sfdisk", "--part-uuid", "/dev/test5", "1", "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"],
		["sfdisk", "--part-type", "/dev/test5", "1", "00000000-0000-0000-0000-000000000000"],
		["sfdisk", "--part-label", "/dev/test5", "1", "EFI"],
		["sfdisk", "--part-attrs", "/dev/test5", "1", "LegacyBIOSBootable"],
	]

	auto_created: list[tuple[int, str]] = []

	def fake_create_partition(self: GPTPartitionTable, part: GPTPartition) -> GPTPartition:
		auto_created.append((part.number, part.type))
		return part

	monkeypatch.setattr(GPTPartitionTable, "_create_partition", fake_create_partition)
	table._partitions = {1: partition}
	auto_partition = table.create_partition(type="linux")
	assert auto_partition.number == 2
	assert auto_created == [(2, "0fc63daf-8483-4772-8e79-3d69d8477de4")]


def test_partition_table_factory_read_and_delete(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(StorageDevice, "_get_info", _noop_get_info)
	device = StorageDevice(path="/dev/test6")
	read_calls: list[str] = []

	def fake_gpt_read(self: GPTPartitionTable) -> None:
		read_calls.append("gpt")

	def fake_mbr_read(self: MBRPartitionTable) -> None:
		read_calls.append("mbr")

	monkeypatch.setattr(GPTPartitionTable, "read", fake_gpt_read)
	monkeypatch.setattr(MBRPartitionTable, "read", fake_mbr_read)
	monkeypatch.setattr(
		PartitionTable,
		"_read_data",
		classmethod(lambda cls, storage_device: {"partitiontable": {"label": "gpt"}}),
	)
	assert isinstance(PartitionTable.from_device(device), GPTPartitionTable)
	monkeypatch.setattr(
		PartitionTable,
		"_read_data",
		classmethod(lambda cls, storage_device: {"partitiontable": {"label": "dos"}}),
	)
	assert isinstance(PartitionTable.from_device(device), MBRPartitionTable)
	assert read_calls == ["gpt", "mbr"]

	monkeypatch.setattr(
		PartitionTable,
		"_read_data",
		classmethod(lambda cls, storage_device: {"partitiontable": {"label": "bsd"}}),
	)
	with pytest.raises(NotImplementedError, match="Partition type bsd not supported"):
		PartitionTable.from_device(device)

	table = GPTPartitionTable(device, "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
	assert str(table) == "GPTPartitionTable(partitions=0)"

	label_calls: list[tuple[list[str], str | None]] = []

	def fake_label_command(command: list[str], input: str | None = None, valid_returncodes: list[int] | None = None) -> str:
		label_calls.append((command, input))
		return ""

	monkeypatch.setattr(storage_module, "_run_command", fake_label_command)
	table.set_id("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
	table.create()
	assert label_calls == [
		(
			[
				"sfdisk",
				"/dev/test6",
			],
			"label: gpt\nlabel-id: bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb\nwrite\n",
		),
		(
			[
				"sfdisk",
				"/dev/test6",
			],
			"label: gpt\nlabel-id: bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb\nwrite\n",
		),
	]


def test_partition_table_sector_size_read_create_and_delete(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(StorageDevice, "_get_info", _noop_get_info)
	device = StorageDevice(path="/dev/test7")
	table = GPTPartitionTable(device, "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")

	monkeypatch.setattr(StorageDevice, "_ioctl_read", lambda self, code: 4096)
	assert device.get_sector_size() == 4096

	def raise_enotty(self: StorageDevice, code: int) -> int:
		raise OSError(errno.ENOTTY, "not a block device")

	monkeypatch.setattr(StorageDevice, "_ioctl_read", raise_enotty)
	assert device.get_sector_size() == 512

	def raise_eio(self: StorageDevice, code: int) -> int:
		raise OSError(errno.EIO, "io error")

	monkeypatch.setattr(StorageDevice, "_ioctl_read", raise_eio)
	with pytest.raises(OSError):
		device.get_sector_size()

	partition_uuid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaab"
	monkeypatch.setattr(StorageDevice, "get_sector_size", lambda self: 4096)
	monkeypatch.setattr(
		GPTPartitionTable,
		"_read_data",
		classmethod(
			lambda cls, storage_device: {
				"partitiontable": {
					"id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
					"partitions": [
						{
							"node": "/dev/test7p1",
							"type": "linux",
							"start": 1,
							"size": 2,
							"name": "data",
							"uuid": partition_uuid,
						}
					],
				}
			}
		),
	)
	table.read()
	partition = table.get_partition(1)
	assert isinstance(partition, GPTPartition)
	assert table.id == "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
	assert table.sector_size == 4096
	assert table.partitions == [partition]
	assert table.partitions == [partition]

	with pytest.raises(ValueError, match="Partition 2 does not exist"):
		table.get_partition(2)

	monkeypatch.setattr(
		GPTPartitionTable,
		"_read_data",
		classmethod(
			lambda cls, storage_device: {
				"partitiontable": {
					"id": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
					"partitions": [{"node": "/dev/testx", "type": "linux"}],
				}
			}
		),
	)
	with pytest.raises(RuntimeError, match="Failed to get partition number"):
		table.read()

	commands: list[tuple[list[str], str | None]] = []

	def fake_run_command(command: list[str], input: str | None = None, valid_returncodes: list[int] | None = None) -> str:
		commands.append((command, input))
		return ""

	def fake_read(self: GPTPartitionTable) -> None:
		partition = GPTPartition(self, 3, type="linux", start=1, size=2, path="/dev/test7p3")
		partition.path = Mock(spec=Path)
		partition.path.exists.return_value = True
		partition.path.is_block_device.return_value = True
		self._partitions = {3: partition}

	monkeypatch.setattr(storage_module, "_run_command", fake_run_command)
	monkeypatch.setattr(GPTPartitionTable, "read", fake_read)
	created = table._create_partition(GPTPartition(table, 3, type="linux", start=1, size=2))
	assert created.number == 3
	assert commands[0][0] == ["sfdisk", "-N", "3", "/dev/test7"]
	assert commands[0][1] is not None
	assert commands[0][1].startswith("type=0fc63daf-8483-4772-8e79-3d69d8477de4,uuid=")
	assert commands[0][1].endswith(",start=1,size=2\n")
	assert commands[1:3] == [(["partprobe", "/dev/test7"], None), (["udevadm", "settle", "--timeout=30"], None)]

	with pytest.raises(ValueError, match="Partition 9 does not exist"):
		table.delete_partition(9)

	table._partitions = {3: created}
	table.delete_partition(3)
	assert commands[3] == (["sfdisk", "--delete", "/dev/test7", "3"], None)


def _create_mbr_image(path: Path, script: str) -> MBRPartitionTable:
	path.write_bytes(bytearray(50 * 1024 * 1024))
	_run_command(["sfdisk", str(path)], input=f"label: dos\nunit: sectors\n\n{script}")
	table = StorageDevice(path=path).read_partition_table()
	assert isinstance(table, MBRPartitionTable)
	return table


def test_convert_mbr_to_gpt(tmp_path: Path) -> None:
	device_path = tmp_path / "dev"
	mbr = _create_mbr_image(
		device_path,
		"start=63, size=2000, type=83\n"
		"start=4096, size=20480, type=7, bootable\n"
		"start=30000, size=60000, type=5\n"
		"start=30063, size=10000, type=82\n",
	)

	gpt = mbr.convert_to_gpt()
	assert isinstance(gpt, GPTPartitionTable)
	assert mbr.device.partition_table is gpt
	assert isinstance(StorageDevice(path=device_path).read_partition_table(), GPTPartitionTable)
	assert [p.attrs for p in gpt.partitions] == ["", "LegacyBIOSBootable", ""]
	assert [(p.number, p.type, p.start // 512, p.size // 512) for p in gpt.partitions] == [
		(1, "0fc63daf-8483-4772-8e79-3d69d8477de4", 63, 2000),
		(2, "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7", 4096, 20480),
		(3, "0657fd6d-a4ab-43c4-84e5-0933c84b4f4f", 30063, 10000),
	]


def test_convert_mbr_to_gpt_errors(tmp_path: Path) -> None:
	device_path = tmp_path / "dev"

	# No room for the backup GPT at the end of the disk
	mbr = _create_mbr_image(device_path, f"start=2048, size={50 * 1024**2 // 512 - 2048}, type=83\n")
	with pytest.raises(RuntimeError, match="no room for the backup GPT"):
		mbr.convert_to_gpt()
	assert isinstance(StorageDevice(path=device_path).read_partition_table(), MBRPartitionTable)

	# Unknown partition type
	mbr = _create_mbr_image(device_path, "start=2048, size=2048, type=a5\n")
	with pytest.raises(ValueError, match="Cannot convert MBR partition type"):
		mbr.convert_to_gpt()
	assert isinstance(StorageDevice(path=device_path).read_partition_table(), MBRPartitionTable)


def _create_gpt_image(path: Path) -> GPTPartitionTable:
	path.write_bytes(bytearray(50 * 1024 * 1024))
	_run_command(
		["sfdisk", str(path)],
		input=(
			"label: gpt\nunit: sectors\n\n"
			'start=2048, size=20480, type=L, name="data", uuid=aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa, attrs="LegacyBIOSBootable"\n'
			"start=40960, size=10240, type=L\n"
		),
	)
	table = StorageDevice(path=path).read_partition_table()
	assert isinstance(table, GPTPartitionTable)
	return table


def test_resize_partition(tmp_path: Path) -> None:
	table = _create_gpt_image(tmp_path / "dev")
	partition = table.get_partition(1)

	partition.resize(30000, resize_filesystem=False)
	assert table.get_partition(1) is partition  # updated in place
	assert partition.size == 30000 * 512
	resized = table.get_partition(1)
	assert (resized.start, resized.size) == (2048 * 512, 30000 * 512)
	assert (resized.name, resized.uuid, resized.attrs) == ("data", "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "LegacyBIOSBootable")

	assert table.resize_partition(1, "10MiB", resize_filesystem=False).size == 10 * 1024**2
	assert table.resize_partition(1, resize_filesystem=False).size == (40960 - 2048) * 512  # up to the next partition
	assert table.last_lba is not None
	assert table.resize_partition(2, resize_filesystem=False).size == (table.last_lba - 40960 + 1) * 512  # up to the end of the disk

	with pytest.raises(ValueError, match="exceeds the available space"):
		table.resize_partition(1, 40000, resize_filesystem=False)
	with pytest.raises(ValueError, match="Invalid size"):
		table.resize_partition(1, 0, resize_filesystem=False)
	with pytest.raises(ValueError, match="Partition 9 does not exist"):
		table.resize_partition(9)


@pytest.mark.parametrize(
	("size", "expected_order"),
	[(10000, ["filesystem", "sfdisk"]), (30000, ["sfdisk", "filesystem"])],
	ids=["shrink", "grow"],
)
def test_resize_partition_filesystem_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: int, expected_order: list[str]) -> None:
	table = _create_gpt_image(tmp_path / "dev")
	order: list[str] = []
	original_run_command = _run_command

	def run_command(command: list[str], input: str | None = None, valid_returncodes: list[int] | None = None) -> str:
		if command[:2] == ["sfdisk", "-N"]:
			order.append("sfdisk")
		return original_run_command(command, input, valid_returncodes)

	def resize_filesystem(self: StorageDevice, size: int | None = None) -> None:
		order.append("filesystem")

	monkeypatch.setattr(storage_module, "_run_command", run_command)
	monkeypatch.setattr(StorageDevice, "get_filesystem_type", lambda self: "ext4")
	monkeypatch.setattr(StorageDevice, "is_mounted", lambda self: False)
	monkeypatch.setattr(StorageDevice, "resize_filesystem", resize_filesystem)

	table.resize_partition(1, size)
	assert order == expected_order
	assert table.get_partition(1).size == size * 512


@pytest.mark.parametrize(("fs_type", "mounted", "error"), [("xfs", False, NotImplementedError), ("ext4", True, RuntimeError)])
def test_resize_partition_filesystem_not_resizable(
	tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fs_type: str, mounted: bool, error: type[Exception]
) -> None:
	table = _create_gpt_image(tmp_path / "dev")
	monkeypatch.setattr(StorageDevice, "get_filesystem_type", lambda self: fs_type)
	monkeypatch.setattr(StorageDevice, "is_mounted", lambda self: mounted)

	with pytest.raises(error):
		table.resize_partition(1, 10000)
	assert table.get_partition(1).size == 20480 * 512  # unchanged


def test_resize_filesystem_commands(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(StorageDevice, "_get_info", _noop_get_info)
	device = StorageDevice("/dev/test8")
	commands: list[tuple[list[str], str | None]] = []
	fs_type = "ext4"

	def run_command(command: list[str], input: str | None = None, valid_returncodes: list[int] | None = None) -> str:
		commands.append((command, input))
		if command[0] == "blkid":
			return f"{fs_type}\n"
		return ""

	monkeypatch.setattr(storage_module, "_run_command", run_command)
	monkeypatch.setattr(StorageDevice, "_ioctl_read", lambda self, code: 512)

	device.resize_filesystem("1MiB")
	device.resize_filesystem()
	assert [c for c in commands if c[0][0] in ("e2fsck", "resize2fs")] == [
		(["e2fsck", "-f", "-p", "/dev/test8"], None),
		(["resize2fs", "/dev/test8", "2048s"], None),
		(["e2fsck", "-f", "-p", "/dev/test8"], None),
		(["resize2fs", "/dev/test8"], None),
	]

	commands.clear()
	fs_type = "ntfs"
	device.resize_filesystem(2048)  # sectors
	device.resize_filesystem()
	assert [c for c in commands if c[0][0] == "ntfsresize"] == [
		(["ntfsresize", "--no-progress-bar", "--size", "1048576", "/dev/test8"], "y\n"),
		(["ntfsresize", "--no-progress-bar", "/dev/test8"], "y\n"),
	]

	fs_type = "xfs"
	with pytest.raises(NotImplementedError, match="not supported"):
		device.resize_filesystem()


def test_read_updates_existing_partition_objects_in_place(tmp_path: Path) -> None:
	table = _create_gpt_image(tmp_path / "dev")
	partition = table.get_partition(1)
	_run_command(["sfdisk", "--part-label", str(tmp_path / "dev"), "1", "renamed"])

	table.read()
	assert table.get_partition(1) is partition
	assert partition.name == "renamed"

	table.delete_partition(2)
	assert [p.number for p in table.partitions] == [1]


def test_partition_default_path_and_next_number(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(StorageDevice, "_get_info", _noop_get_info)
	sda = GPTPartitionTable(StorageDevice("/dev/testdisk"))
	nvme = GPTPartitionTable(StorageDevice("/dev/testnvme0n1"))

	assert GPTPartition(sda, 1, type="linux").path == Path("/dev/testdisk1")
	assert GPTPartition(nvme, 2, type="linux").path == Path("/dev/testnvme0n1p2")

	sda._partitions = {3: GPTPartition(sda, 3, type="linux"), 1: GPTPartition(sda, 1, type="linux")}
	assert sda._next_partition_number() == 4


def test_mbr_partition_type_must_be_a_complete_hex_value_or_alias(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(StorageDevice, "_get_info", _noop_get_info)
	table = MBRPartitionTable(StorageDevice("/dev/testdisk"))

	assert MBRPartition(table, 1, type="ef").type == "ef"
	assert MBRPartition(table, 1, type="uefi").type == "ef"
	with pytest.raises(ValueError, match="Invalid type"):
		MBRPartition(table, 1, type="efi")


def test_table_write_boot_record_falls_back_to_mbr7(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(StorageDevice, "_get_info", _noop_get_info)
	commands: list[list[str]] = []

	def run_command(command: list[str], input: str | None = None, valid_returncodes: list[int] | None = None) -> str:
		commands.append(command)
		return "Unable to automaticly select boot record" if len(commands) == 1 else "ok"

	monkeypatch.setattr(storage_module, "_run_command", run_command)
	MBRPartitionTable(StorageDevice("/dev/testdisk")).write_boot_record()
	assert commands == [["ms-sys", "-f", "-w", "/dev/testdisk"], ["ms-sys", "-f", "--mbr7", "/dev/testdisk"]]


def test_partition_write_boot_record_selects_file_system_specific_record(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(StorageDevice, "_get_info", _noop_get_info)
	table = MBRPartitionTable(StorageDevice("/dev/testdisk"))
	partition = MBRPartition(table, 1, type="07")
	commands: list[list[str]] = []

	def run_command(command: list[str], input: str | None = None, valid_returncodes: list[int] | None = None) -> str:
		commands.append(command)
		return "Unable to automaticly select boot record, NTFS file system" if len(commands) == 1 else "ok"

	monkeypatch.setattr(storage_module, "_run_command", run_command)
	partition.write_boot_record()
	assert commands == [["ms-sys", "-f", "-w", "/dev/testdisk1"], ["ms-sys", "-f", "--ntfs", "/dev/testdisk1"]]

	def failing_run_command(command: list[str], input: str | None = None, valid_returncodes: list[int] | None = None) -> str:
		return "unable to write"

	monkeypatch.setattr(storage_module, "_run_command", failing_run_command)
	with pytest.raises(RuntimeError, match="Failed to write boot record"):
		partition.write_boot_record("ntfs")


def _ext4_filesystem_size(device: str) -> int:
	out = _run_command(["dumpe2fs", "-h", device])
	values = dict(line.split(":", 1) for line in out.splitlines() if ":" in line)
	return int(values["Block count"]) * int(values["Block size"])


def _ntfs_filesystem_size(device: str) -> int:
	# --force, because ntfsresize schedules a consistency check after a resize
	out = _run_command(["ntfsresize", "--info", "--force", "--no-progress-bar", device])
	return int(re.search(r"Current volume size\s*:\s*(\d+) bytes", out)[1])  # ty: ignore[not-subscriptable]


def _write_test_file(partition: Partition, mount_point: Path, content: bytes) -> None:
	partition.mount(mount_point)
	try:
		partition.abs_path("data.bin").write_bytes(content)
	finally:
		partition.umount()


def _read_test_file(partition: Partition, mount_point: Path) -> bytes:
	partition.mount(mount_point)
	try:
		return partition.abs_path("data.bin").read_bytes()
	finally:
		partition.umount()


@pytest.mark.storage_utils
def test_resize_partition_resizes_ext4_filesystem_without_losing_data(loop_device: Callable[[int], StorageDevice], tmp_path: Path) -> None:
	device = loop_device(100)
	table = device.create_partition_table("GPT")
	partition = table.create_partition(type="linux", start="1MiB", size="40MiB")
	partition.create_filesystem("ext4")
	mount_point = tmp_path / "mnt"
	content = os.urandom(5 * 1024**2)
	_write_test_file(partition, mount_point, content)

	partition.resize("20MiB")
	assert partition.size == 20 * 1024**2
	assert 10 * 1024**2 < _ext4_filesystem_size(partition.dev) <= partition.size
	_run_command(["e2fsck", "-fn", partition.dev])
	assert _read_test_file(partition, mount_point) == content

	partition.resize()
	assert partition.size == (table.last_lba - partition.start_sector + 1) * 512  # ty: ignore[unsupported-operator]
	assert partition.size > 90 * 1024**2
	assert partition.size - 1024**2 < _ext4_filesystem_size(partition.dev) <= partition.size
	_run_command(["e2fsck", "-fn", partition.dev])
	assert _read_test_file(partition, mount_point) == content


@pytest.mark.storage_utils
def test_resize_partition_grows_ntfs_filesystem(loop_device: Callable[[int], StorageDevice]) -> None:
	device = loop_device(100)
	table = device.create_partition_table("GPT")
	partition = table.create_partition(type="ms_basic_data", start="1MiB", size="30MiB")
	partition.create_filesystem("ntfs")
	assert _ntfs_filesystem_size(partition.dev) <= 30 * 1024**2

	partition.resize("60MiB")
	assert partition.size == 60 * 1024**2
	assert 59 * 1024**2 < _ntfs_filesystem_size(partition.dev) <= partition.size


@pytest.mark.storage_utils
def test_resize_partition_shrinks_ntfs_filesystem(loop_device: Callable[[int], StorageDevice]) -> None:
	device = loop_device(100)
	table = device.create_partition_table("GPT")
	partition = table.create_partition(type="ms_basic_data", start="1MiB", size="60MiB")
	partition.create_filesystem("ntfs")

	partition.resize("30MiB")
	assert partition.size == 30 * 1024**2
	assert 29 * 1024**2 < _ntfs_filesystem_size(partition.dev) <= partition.size


@pytest.mark.storage_utils
def test_convert_mbr_to_gpt_keeps_file_systems(loop_device: Callable[[int], StorageDevice], tmp_path: Path) -> None:
	device = loop_device(100)
	mbr = device.create_partition_table("MBR")
	assert isinstance(mbr, MBRPartitionTable)
	mbr.create_partition(type="linux", start="1MiB", size="30MiB", bootable=True)
	mbr.create_partition(type="ms_basic_data", size="30MiB")
	mbr.get_partition(1).create_filesystem("ext4")
	mbr.get_partition(2).create_filesystem("ntfs")
	mount_point = tmp_path / "mnt"
	content = os.urandom(1024**2)
	_write_test_file(mbr.get_partition(1), mount_point, content)

	gpt = mbr.convert_to_gpt()

	assert [p.get_filesystem_type() for p in gpt.partitions] == ["ext4", "ntfs"]
	assert gpt.get_partition(1).attrs == "LegacyBIOSBootable"
	assert _read_test_file(gpt.get_partition(1), mount_point) == content

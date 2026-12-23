# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

from __future__ import annotations

import enum
import errno
import fcntl
import json
import os
import re
import struct
from collections.abc import Mapping
from decimal import Decimal
from itertools import count
from pathlib import Path, PureWindowsPath
from random import randrange
from subprocess import run
from typing import Any, Literal, cast, overload
from uuid import UUID, uuid4

from opsi.logging import get_logger
from opsi.util.pattern import MappedStrEnum

logger = get_logger("opsi.system.storage")


class PartitionTableType(MappedStrEnum):
	"""Type of a partition table."""

	GPT = "GPT"
	MBR = "MBR"

	_NAME = enum.nonmember("partition table type")


PARTITION_TYPE_ALIASES = {
	"linux": {PartitionTableType.MBR: "83", PartitionTableType.GPT: "0fc63daf-8483-4772-8e79-3d69d8477de4"},
	"swap": {PartitionTableType.MBR: "82", PartitionTableType.GPT: "0657fd6d-a4ab-43c4-84e5-0933c84b4f4f"},
	"raid": {PartitionTableType.MBR: "fd", PartitionTableType.GPT: "a19d880f-05fc-4d3b-a006-743f0f84911e"},
	"lvm": {PartitionTableType.MBR: "8e", PartitionTableType.GPT: "e6d6d379-f507-44c2-a23c-238f2a3df928"},
	"uefi": {PartitionTableType.MBR: "ef", PartitionTableType.GPT: "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"},
	"ms_reserved": {PartitionTableType.MBR: "07", PartitionTableType.GPT: "e3c9e316-0b5c-4db8-817d-f92df00215ae"},
	"ms_basic_data": {PartitionTableType.MBR: "07", PartitionTableType.GPT: "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7"},
	"ms_recovery": {PartitionTableType.MBR: "07", PartitionTableType.GPT: "de94bba4-06d1-4d40-a16a-bfd50179d6ac"},
}

# Sectors used by the primary GPT: protective MBR, header and 32 sectors partition entries
GPT_FIRST_USABLE_LBA = 34
GPT_DEFAULT_FIRST_LBA = 2048
# Sectors used by the backup GPT: header and 32 sectors partition entries
GPT_BACKUP_SECTORS = 33

GPT_ATTR_RE = re.compile(r"^(?:[A-Za-z]+|(?:GUID:)?\d+)$")
GPT_LEGACY_BIOS_BOOTABLE = "LegacyBIOSBootable"


class FileSystemType(enum.StrEnum):
	"""Common file system types. The set is open, functions that accept a FileSystemType also accept any other type as string."""

	EXT2 = "ext2"
	EXT3 = "ext3"
	EXT4 = "ext4"
	NTFS = "ntfs"
	VFAT = "vfat"
	EXFAT = "exfat"


EXT_FILESYSTEMS = (FileSystemType.EXT2, FileSystemType.EXT3, FileSystemType.EXT4)
RESIZABLE_FILESYSTEMS = (*EXT_FILESYSTEMS, FileSystemType.NTFS)

MBR_EXTENDED_TYPES = {"05", "0f", "85"}
MBR_TO_GPT_TYPES = {
	"82": "swap",
	"83": "linux",
	"8e": "lvm",
	"ef": "uefi",
	"fd": "raid",
	"27": "ms_recovery",
	**dict.fromkeys(("01", "04", "06", "07", "0b", "0c", "0e"), "ms_basic_data"),
}


def _format_mount_options(options: Mapping[str, str | int | bool | None] | str) -> str:
	"""Format mount options, for example {"ro": True, "uid": 1000} becomes "ro,uid=1000"."""
	if isinstance(options, str):
		return options
	parts = []
	for key, value in options.items():
		if value is False:
			continue
		if value is True or value is None:
			parts.append(key)
			continue
		if "," in str(value):
			raise ValueError(f"Invalid value for mount option {key!r}: {value!r}")
		parts.append(f"{key}={value}")
	return ",".join(parts)


def _normalize_mbr_type(type: str) -> str:
	"""Two digit lowercase hex representation of an MBR partition type, for example "7" becomes "07"."""
	return f"{int(type, 16):02x}"


def _is_empty_mbr_type(type: str) -> bool:
	return _normalize_mbr_type(type) == "00"


def _is_extended_mbr_type(type: str) -> bool:
	return _normalize_mbr_type(type) in MBR_EXTENDED_TYPES


def _mbr_type_to_gpt_type(type: str) -> str:
	"""Alias of the GPT partition type that corresponds to an MBR partition type."""
	alias = MBR_TO_GPT_TYPES.get(_normalize_mbr_type(type))
	if not alias:
		raise ValueError(f"Cannot convert MBR partition type {type!r} to GPT partition type")
	return alias


# ioctl constants from linux/fs.h
BLKSSZGET = 0x1268

_MIB = 1024**2
_MB = 1000**2
_SIZE_EXPONENTS = {"K": 1, "M": 2, "G": 3, "T": 4, "P": 5, "E": 6, "Z": 7, "Y": 8}
_SIZE_RE = re.compile(r"(?P<number>\d+(?:\.\d+)?)\s*(?:(?P<prefix>[KMGTPEZY])(?:(?P<binary>i)?B)?|(?P<byte>B))?", re.IGNORECASE)
_PERCENT_RE = re.compile(r"(?P<number>\d+(?:\.\d+)?)\s*%")


def _parse_size(value: str | int | None, *, sector_size: int, disk_size: int | None) -> int:
	"""
	Convert a size or an offset to bytes.

	See StorageDevice.parse_size for the accepted formats.

	Parameters
	----------
	value : str | int, optional
		The value to convert.

	sector_size : int
		Size of a sector in bytes.

	disk_size : int, optional
		Size of the disk in bytes, the base of percentage values.

	Returns
	-------
	int : The value in bytes, 0 if the value is not given (None, "" or "-").

	Raises
	------
	ValueError : If the value is invalid, zero, too small or not a multiple of the sector size.
	"""
	if value is None:
		return 0

	def invalid(reason: str) -> ValueError:
		"""Error for an invalid value."""
		return ValueError(f"Invalid size or offset {value!r}: {reason}")

	def round_down_to_mib(size: Decimal) -> int:
		"""Round a size in bytes down to whole MiB, but at least 1 MiB for sizes of 1 MB or more."""
		# Decimal units and percentages are rounded down to whole MiB to keep partitions aligned
		if size < _MB:
			raise invalid("smaller than 1 MB")
		return max(int(size // _MIB), 1) * _MIB

	if isinstance(value, int):
		sectors = value
	else:
		text = value.strip()
		if text in ("", "-"):
			return 0

		if percent := _PERCENT_RE.fullmatch(text):
			number = Decimal(percent["number"])
			if number > 100:
				raise invalid("percentage greater than 100")
			if not disk_size:
				raise invalid("percentage needs a known size of the device")
			return round_down_to_mib(disk_size * number / 100)

		match = _SIZE_RE.fullmatch(text)
		if not match:
			raise invalid("expected a number of sectors, a size like 10M, 10MB, 10MiB, 512B or a percentage")

		number = Decimal(match["number"])
		if match["prefix"]:
			exponent = _SIZE_EXPONENTS[match["prefix"].upper()]
			if not match["binary"]:
				# K, KB, M, MB, ... are powers of 1000
				return round_down_to_mib(number * 1000**exponent)
			size = number * 1024**exponent
		elif match["byte"]:
			size = number
		else:
			if number != number.to_integral_value():
				raise invalid("a number of sectors must be an integer")
			sectors = int(number)
			size = None

		if size is not None:
			if size != size.to_integral_value():
				raise invalid("not a whole number of bytes")
			if size < 1:
				raise invalid("must be greater than zero")
			if size % sector_size:
				raise invalid(f"not a multiple of the sector size of {sector_size} bytes")
			return int(size)

	if sectors < 1:
		raise invalid("must be greater than zero")
	return sectors * sector_size


def _run_command(command: list[str], input: str | None = None, valid_returncodes: list[int] | None = None) -> str:
	"""
	Run a command and return its output.

	Parameters
	----------
	command : list[str]
		The command and its arguments.

	input : str, optional
		Text for the standard input of the command.

	valid_returncodes : list[int], default: [0]
		Return codes that are not treated as an error.

	Returns
	-------
	str : Standard error followed by standard output of the command.

	Raises
	------
	RuntimeError : If the command exits with a return code that is not valid.
	"""
	logger.info("Running command %r with input %r", command, input)
	env = os.environ.copy()
	lp_orig = env.get("LD_LIBRARY_PATH_ORIG")
	if lp_orig is not None:
		env["LD_LIBRARY_PATH"] = lp_orig
	else:
		env.pop("LD_LIBRARY_PATH", None)
	env["LC_ALL"] = "C"

	proc = run(command, shell=False, env=env, input=input.encode("utf-8") if input else None, capture_output=True, check=False)
	out = proc.stderr.decode("utf-8") + proc.stdout.decode("utf-8")
	logger.debug("Command returncode=%r, output=%r", proc.returncode, out)

	if proc.returncode not in (valid_returncodes or [0]):
		raise RuntimeError(f"Command {command} failed: returncode={proc.returncode} output={out}")

	return out


def _write_boot_record(device: str, type: str | None, fallbacks: dict[str, str]) -> None:
	"""
	Write a boot record with ms-sys.

	Parameters
	----------
	device : str
		The device to write the boot record to.

	type : str, optional
		The type of the boot record. If not given, ms-sys selects the type.

	fallbacks : dict[str, str]
		If ms-sys cannot select the type, the first option whose key is contained in the output of ms-sys is used.

	Raises
	------
	RuntimeError : If the boot record could not be written.
	"""
	out = _run_command(["ms-sys", "-f", f"--{type.lower()}" if type else "-w", device]).lower()
	if "unable to automaticly select boot record" in out:
		for marker, option in fallbacks.items():
			if marker in out:
				out = _run_command(["ms-sys", "-f", option, device]).lower()
				break
	if "unable" in out or "usage:" in out:
		raise RuntimeError(f"Failed to write boot record: {out}")


def _get_block_devices() -> list[dict]:
	"""Block devices as reported by lsblk."""
	out = _run_command(["lsblk", "--json", "--paths", "--bytes", "--output-all"])
	data = json.loads(out)
	return data.get("blockdevices", [])


def get_disks() -> list[StorageDevice]:
	"""
	Get the disks of the system.

	Returns the block devices that lsblk reports with the type "disk", which are whole physical and
	virtual disks like SATA, NVMe and USB drives, SD cards and virtual machine disks.
	Partitions, loop devices, optical drives, LVM volumes, dm-crypt devices and software RAID arrays are not included.

	Returns
	-------
	list[StorageDevice] : The disks of the system.
	"""
	return [StorageDevice(path=dev["name"]) for dev in _get_block_devices() if dev.get("type") == "disk"]


class StorageDevice:
	"""
	A disk, a disk image file or a partition.

	Parameters
	----------
	path : Path | str
		Path of the block device or of the image file.

	load_info : bool, default: True
		Whether to read size, model, serial and the partition table of the device.

	Attributes
	----------
	path : Path
		Path of the block device or of the image file.

	size : int
		Size of the device in bytes, 0 if unknown.

	model : str | None
		Model of the device.

	serial : str | None
		Serial number of the device.

	partition_table : PartitionTable | None
		The partition table of the device, None if there is none or it has not been read.

	windows_drive : PureWindowsPath | None
		The drive that Windows assigns to the device, for example "c:/".

	mount_point : Path | None
		Directory the device is or will be mounted to.
	"""

	def __init__(self, path: str | Path, *, load_info: bool = True) -> None:
		self.path = path if isinstance(path, Path) else Path(path)
		self.size = 0
		self.model = None
		self.serial = None
		self.partition_table: PartitionTable | None = None
		self.windows_drive: PureWindowsPath | None = None
		self.mount_point: Path | None = None
		if load_info:
			try:
				self._get_info()
			except RuntimeError:
				pass

	def __str__(self) -> str:
		return f"{self.__class__.__name__}(path={self.dev}, size={self.size}, model='{self.model}', serial='{self.serial}')"

	__repr__ = __str__

	@property
	def dev(self) -> str:
		"""Path of the device as string."""
		return str(self.path)

	def _get_info(self) -> None:
		"""Read size, model and serial of the device and its partition table."""
		if self.path.is_file():
			self.size = self.path.stat().st_size
		else:
			for dev in _get_block_devices():
				if dev["name"] == self.dev:
					self.size = dev.get("size", self.size)
					self.model = dev.get("model", self.model)
					self.serial = dev.get("serial", self.serial)
		try:
			self.read_partition_table()
		except RuntimeError:
			pass

	def set_windows_drive(self, windows_drive: str) -> None:
		"""
		Set the Windows drive of the device.

		Parameters
		----------
		windows_drive : str
			Drive letter, optionally followed by a colon, for example "c" or "C:".
		"""
		self.windows_drive = PureWindowsPath(f"{windows_drive[0].lower()}:/")

	def set_mount_point(self, mount_point: Path | str) -> None:
		"""
		Set the directory the device is mounted to, without mounting it.

		Parameters
		----------
		mount_point : Path | str
			The mount point.
		"""
		self.mount_point = Path(mount_point) if not isinstance(mount_point, Path) else mount_point

	def mount(
		self,
		mount_point: Path | str | None = None,
		*,
		fs_type: FileSystemType | str | None = None,
		options: Mapping[str, str | int | bool | None] | str | None = None,
	) -> None:
		"""
		Mount the device and create the mount point if it does not exist.

		Parameters
		----------
		mount_point : Path | str, optional
			The mount point. If not given, the mount point set before is used.

		fs_type : FileSystemType | str, optional
			The file system type, for example FileSystemType.NTFS or "ntfs-3g". If not given, mount detects the type.

		options : Mapping[str, str | int | bool | None] | str, optional
			Mount options. A mapping is formatted as comma separated list: True or None adds the option as flag,
			False omits it and any other value is added as key=value, so {"ro": True, "uid": 1000} becomes "ro,uid=1000".
			A string is passed on unchanged.

		Raises
		------
		RuntimeError : If no mount point is defined or mounting fails.
		ValueError : If the value of a mount option contains a comma.
		"""
		if mount_point:
			self.set_mount_point(mount_point)
		if not self.mount_point:
			raise RuntimeError("mount_point not defined")
		mount_options = _format_mount_options(options) if options else ""
		logger.info(
			"Mounting device '%s' to '%s' (type: %s, options: %s)", self.dev, self.mount_point, fs_type or "auto", mount_options or "none"
		)
		self.mount_point.mkdir(parents=True, exist_ok=True)
		command = ["mount"]
		if fs_type:
			command += ["-t", str(fs_type)]
		if mount_options:
			command += ["-o", mount_options]
		_run_command([*command, self.dev, str(self.mount_point)])

	def umount(self) -> None:
		"""
		Unmount the device from its mount point.

		Raises
		------
		RuntimeError : If no mount point is set or unmounting fails.
		"""
		if not self.mount_point:
			raise RuntimeError("Not mounted")
		logger.info("Umounting '%s'", self.mount_point)
		_run_command(["umount", str(self.mount_point)])

	def abs_path(self, path: Path | str | None) -> Path:
		"""
		Get the path of a file on the mounted device.

		Parameters
		----------
		path : Path | str, optional
			Path relative to the root of the device. An absolute path is treated as relative to the root.

		Returns
		-------
		Path : The path below the mount point, the mount point itself if no path is given.

		Raises
		------
		ValueError : If the mount point is not set.
		"""
		if not self.mount_point:
			raise ValueError("mount_point not set")
		if not path:
			return self.mount_point
		path = Path(path) if not isinstance(path, Path) else path
		return self.mount_point / (path.relative_to("/") if path.is_absolute() else path)

	def win_path(self, path: Path | str | None) -> PureWindowsPath:
		"""
		Get the Windows path of a file on the mounted device.

		Parameters
		----------
		path : Path | str, optional
			Path relative to the root of the device or below the mount point.

		Returns
		-------
		PureWindowsPath : The path below the Windows drive, the drive itself if no path is given.

		Raises
		------
		ValueError : If the Windows drive or the mount point is not set.
		"""
		if not self.windows_drive:
			raise ValueError("windows_drive not set")
		if not self.mount_point:
			raise ValueError("mount_point not set")
		if not path:
			return self.windows_drive
		path = Path(path) if not isinstance(path, Path) else path
		try:
			path = path.relative_to(self.mount_point)
		except ValueError:
			pass
		return self.windows_drive / PureWindowsPath(path)

	def wipe_metadata(self) -> None:
		"""
		Wipe meta-data like partition tables, file system info, LVM, etc.

		Overwrites the first and the last MiB of the device with zeros.
		The last MiB holds the backup GPT and backups of other meta-data.
		"""
		with open(self.path, "rb+") as dev:
			size = dev.seek(0, os.SEEK_END)
			head = min(size, _MIB)
			tail = min(size - head, _MIB)
			dev.seek(0)
			dev.write(bytes(head))
			if tail:
				dev.seek(size - tail)
				dev.write(bytes(tail))

	@overload
	def create_partition_table(
		self, type: Literal[PartitionTableType.GPT, "GPT"] = PartitionTableType.GPT, id: str | UUID | None = None
	) -> GPTPartitionTable: ...

	@overload
	def create_partition_table(self, type: Literal[PartitionTableType.MBR, "MBR"], id: str | int | None = None) -> MBRPartitionTable: ...

	@overload
	def create_partition_table(
		self, type: PartitionTableType | str = PartitionTableType.GPT, id: str | int | UUID | None = None
	) -> GPTPartitionTable: ...

	def create_partition_table(
		self, type: PartitionTableType | str = PartitionTableType.GPT, id: str | int | UUID | None = None
	) -> GPTPartitionTable | MBRPartitionTable:
		"""
		Create a new, empty partition table on the device. Existing partitions are lost.

		Parameters
		----------
		type : PartitionTableType | str, default: PartitionTableType.GPT
			The type of the partition table, "GPT" or "MBR".

		id : str | int | UUID, optional
			The identifier of the partition table, generated if not given.
			A UUID for GPT, a 32 bit number or hex string for MBR.

		Returns
		-------
		GPTPartitionTable | MBRPartitionTable : The created partition table.
		"""
		type = PartitionTableType(type)
		if type == PartitionTableType.MBR:
			self.partition_table = MBRPartitionTable(self, cast(str | int | None, id))
		else:
			self.partition_table = GPTPartitionTable(self, cast(str | UUID | None, id))
		self.partition_table.create()
		self.partition_table.read()
		return self.partition_table

	def read_partition_table(self) -> PartitionTable:
		"""
		Read the partition table of the device.

		Returns
		-------
		PartitionTable : The partition table, also available as attribute partition_table.

		Raises
		------
		RuntimeError : If the device has no partition table.
		NotImplementedError : If the type of the partition table is not supported.
		"""
		self.partition_table = PartitionTable.from_device(self)
		return self.partition_table

	def _ioctl_read(self, code: int) -> int:
		"""Read an unsigned integer from the device with an ioctl request."""
		buf = bytearray(struct.calcsize("I"))
		with open(self.dev, "rb") as f:
			fcntl.ioctl(f.fileno(), code, buf)
		return int(struct.unpack("I", buf)[0])

	def get_sector_size(self) -> int:
		"""
		Get the logical sector size of the device.

		Returns
		-------
		int : The sector size in bytes, 512 if the device is not a block device.
		"""
		try:
			return self._ioctl_read(BLKSSZGET)
		except OSError as err:
			if err.errno != errno.ENOTTY:
				raise
		logger.debug("'%s' is not a block device, using a sector size of 512 bytes", self.dev)
		return 512

	def parse_size(self, value: str | int | None) -> int:
		"""
		Convert a size or an offset to bytes.

		All methods that take a size or an offset accept the same formats:

		- An integer or a string of digits is a number of sectors.
		- A number with a binary unit (KiB, MiB, GiB, TiB, PiB, EiB, ZiB, YiB) or with B for bytes is exact.
		  The result must be a multiple of the sector size.
		- A number with a decimal unit (K, KB, M, MB, G, GB, ... powers of 1000) or a percentage of the size of the disk
		  is rounded down to whole MiB, so that partitions stay aligned. At least 1 MB is required, 1 MB itself becomes 1 MiB.
		- The number may contain decimals, the unit is not case sensitive and may be separated by spaces, for example "1.5 GB".
		- None, an empty string and "-" mean that the value is not given. The result is 0.

		Parameters
		----------
		value : str | int, optional
			The value to convert.

		Returns
		-------
		int : The value in bytes, 0 if the value is not given.

		Raises
		------
		ValueError : If the value is invalid, zero, smaller than 1 MB when given with a decimal unit or as percentage,
			or not a multiple of the sector size, or if a percentage is used and the size of the disk is unknown.

		Examples
		--------
		::

			device.parse_size("10MiB")  # 10485760
			device.parse_size("10MB")  # 9437184 (9 MiB)
			device.parse_size(2048)  # 1048576 with a sector size of 512
		"""
		if value is None:
			return 0
		return _parse_size(value, sector_size=self.get_sector_size(), disk_size=self.size)

	def get_filesystem_type(self) -> str | None:
		"""
		Get the type of the file system on the device.

		Returns
		-------
		str | None : The type in lowercase, for example "ext4" or "ntfs". None if no file system is recognized.
		"""
		out = _run_command(["blkid", "--probe", "--output", "value", "--match-tag", "TYPE", self.dev], valid_returncodes=[0, 2]).strip()
		return out.lower() or None

	def _get_blkid_tag(self, tag: str) -> str | None:
		"""Read one tag of the file system with blkid, None if there is no file system or the tag is not set."""
		out = _run_command(["blkid", "--probe", "--output", "value", "--match-tag", tag, self.dev], valid_returncodes=[0, 2]).strip()
		return out or None

	def get_filesystem_label(self) -> str | None:
		"""
		Get the label of the file system on the device.

		Returns
		-------
		str | None : The label. None if the file system has no label or no file system is recognized.
		"""
		return self._get_blkid_tag("LABEL")

	def get_filesystem_uuid(self) -> str | None:
		"""
		Get the UUID of the file system on the device.

		Returns
		-------
		str | None : The UUID as blkid reports it, for example the serial number of an NTFS in upper case.
			None if no file system is recognized.
		"""
		return self._get_blkid_tag("UUID")

	def is_mounted(self) -> bool:
		"""
		Check if the device is mounted.

		Returns
		-------
		bool : True if the device is the source of a mount.
		"""
		return bool(_run_command(["findmnt", "--noheadings", "--source", self.dev], valid_returncodes=[0, 1]).strip())

	def _get_resizable_filesystem_type(self, *, allow_none: bool = False) -> str | None:
		"""
		Get the type of the file system and make sure that it can be resized.

		Raises
		------
		NotImplementedError : If the file system is not supported, or if there is none and allow_none is False.
		RuntimeError : If the device is mounted.
		"""
		type = self.get_filesystem_type()
		if type is None and allow_none:
			return None
		if type is None:
			raise NotImplementedError(f"There is no recognized file system on '{self.dev}' to resize")
		if type not in RESIZABLE_FILESYSTEMS:
			raise NotImplementedError(f"Resizing of file system '{type}' on '{self.dev}' is not supported")
		if self.is_mounted():
			raise RuntimeError(f"Cannot resize file system, '{self.dev}' is mounted")
		return type

	def _check_ntfs(self) -> None:
		"""
		Check the consistency of the NTFS file system without changing it.

		Raises
		------
		RuntimeError : If the file system is inconsistent. It has to be repaired with chkdsk on Windows.
		"""
		logger.info("Checking NTFS file system on '%s'", self.dev)
		try:
			# The option --force makes ntfsresize ignore the flag that requests a check, which it sets itself after a resize
			_run_command(["ntfsresize", "--info", "--force", "--no-progress-bar", self.dev])
		except RuntimeError as err:
			raise RuntimeError(
				f"NTFS file system on '{self.dev}' is inconsistent, it has to be repaired with chkdsk on Windows: {err}"
			) from err

	def _clear_ntfs_check_flag(self) -> None:
		"""Clear the flag that requests a check of the NTFS file system at the next Windows boot."""
		logger.warning("Clearing the check flag of the NTFS file system on '%s'", self.dev)
		_run_command(["ntfsfix", "--clear-dirty", self.dev])

	def resize_filesystem(self, size: str | int | None = None, *, clear_ntfs_check_flag: bool = False) -> None:
		"""
		Resize the file system on the device without data loss.

		Supported are unmounted ext2, ext3, ext4 and NTFS file systems.
		An ext file system is checked with e2fsck before it is resized.
		The consistency of an NTFS file system is checked read-only before and after the resize.
		If it is inconsistent, the file system is not resized, or the error is raised after the resize.

		ntfsresize flags an NTFS file system, so that Windows checks it with chkdsk at the next boot,
		and refuses to resize a flagged file system. Therefore an NTFS file system cannot be resized again
		before Windows has checked it. With clear_ntfs_check_flag the flag is cleared with ntfsfix,
		but only after a consistency check has passed, so the file system can be resized again.
		Windows then does not run chkdsk at the next boot.

		Parameters
		----------
		size : str | int, optional
			The new size of the file system, see parse_size for the accepted formats.
			If not given, the file system is grown to fill the device.

		clear_ntfs_check_flag : bool, default: False
			Whether to clear the flag that requests a check of an NTFS file system, before and after the resize.
			It has no effect on other file systems.

		Raises
		------
		NotImplementedError : If there is no supported file system on the device.
		RuntimeError : If the device is mounted, an NTFS file system is inconsistent or a command fails,
			for example because the new size is too small or because an NTFS file system is flagged for a check.
		ValueError : If the size is invalid.
		"""
		size_bytes = self.parse_size(size)
		type = self._get_resizable_filesystem_type()

		if size_bytes:
			logger.info("Resizing %s file system on '%s' to %d bytes", type, self.dev, size_bytes)
		else:
			logger.info("Growing %s file system on '%s' to the size of the device", type, self.dev)
		if type in EXT_FILESYSTEMS:
			# Exit code 1: errors corrected
			_run_command(["e2fsck", "-f", "-p", self.dev], valid_returncodes=[0, 1])
			# Unit "s" is always 512 byte sectors
			_run_command(["resize2fs", self.dev] + ([f"{size_bytes // 512}s"] if size_bytes else []))
			return

		self._check_ntfs()
		if clear_ntfs_check_flag:
			self._clear_ntfs_check_flag()
		# ntfsresize asks for confirmation, but refuses to resize a flagged file system
		_run_command(["ntfsresize", "--no-progress-bar"] + (["--size", str(size_bytes)] if size_bytes else []) + [self.dev], input="y\n")
		self._check_ntfs()
		if clear_ntfs_check_flag:
			self._clear_ntfs_check_flag()

	def create_filesystem(self, type: FileSystemType | str, label: str | None = None) -> None:
		"""
		Create a file system on the device. Existing data is lost.

		Parameters
		----------
		type : str
			The type of the file system, for example "ext4", "ntfs" or "fat32".
			The matching mkfs.<type> command is used.

		label : str, optional
			The label of the file system.

		Raises
		------
		RuntimeError : If the mkfs command fails.
		"""
		type = type.lower()
		args = []
		if type in ("fat32", "vfat"):
			type = "vfat"
			args += ["-F", "32"]
		elif type == "ntfs":
			args += ["--fast", "--force"]

		if label:
			if type == "vfat":
				args += ["-n"]
			else:
				args += ["-L"]
			args += [label]

		_run_command([f"mkfs.{type}"] + args + [self.dev])


class Partition(StorageDevice):
	"""
	A partition of a disk.

	Instances are created by the partition table. The partition table updates them in place when it is read again,
	so a partition object reflects the state of the disk after a change made through the partition table.

	Parameters
	----------
	partition_table : PartitionTable
		The partition table the partition belongs to.

	number : int
		The number of the partition.

	type : str
		The type of the partition.

	start : str | int, optional
		The start of the partition, see StorageDevice.parse_size for the accepted formats.
		If not given, the partition starts at the first free and aligned position.

	size : str | int, optional
		The size of the partition, see StorageDevice.parse_size for the accepted formats.
		If not given, the partition uses the remaining space.

	path : Path | str, optional
		Path of the partition device. If not given, the path is derived from the device and the number,
		like sfdisk does, for example "/dev/sda1" or "/dev/nvme0n1p1".

	Attributes
	----------
	number : int
		The number of the partition.

	type : str
		The type of the partition.

	start : int
		The start of the partition in bytes, 0 if not given.

	size : int
		The size of the partition in bytes, 0 if not given.
	"""

	def __init__(
		self,
		partition_table: PartitionTable,
		number: int,
		*,
		type: str,
		start: str | int | None = None,
		size: str | int | None = None,
		path: Path | str | None = None,
	) -> None:
		if not path:
			device_path = str(partition_table.device.path)
			path = f"{device_path}{'p' if device_path[-1].isdigit() else ''}{number}"
		super().__init__(path, load_info=False)
		self.partition_table: PartitionTable = partition_table  # ty: ignore[incompatible-mutable-override]
		self.number = number
		self.type = type.lower()
		self.start = self.parse_size(start)
		self.size = self.parse_size(size)

	def parse_size(self, value: str | int | None) -> int:
		"""
		Convert a size or an offset to bytes, see StorageDevice.parse_size for the accepted formats.

		The sector size is taken from the partition table. Percentages refer to the size of the disk.

		Parameters
		----------
		value : str | int, optional
			The value to convert.

		Returns
		-------
		int : The value in bytes, 0 if the value is not given.
		"""
		return _parse_size(value, sector_size=self.partition_table.sector_size, disk_size=self.partition_table.device.size)

	@property
	def start_sector(self) -> int:
		"""The start of the partition in sectors."""
		return self.start // self.partition_table.sector_size

	@property
	def size_sectors(self) -> int:
		"""The size of the partition in sectors."""
		return self.size // self.partition_table.sector_size

	def __str__(self) -> str:
		return f"{self.__class__.__name__}(number={self.number}, start={self.start}, size={self.size})"

	__repr__ = __str__

	def resize(self, size: str | int | None = None, *, resize_filesystem: bool = True, clear_ntfs_check_flag: bool = False) -> None:
		"""
		Resize the partition and its file system, see PartitionTable.resize_partition.

		The start and size of this object are updated, because the partition table updates its partition objects in place.

		Parameters
		----------
		size : str | int, optional
			The new size, see StorageDevice.parse_size for the accepted formats.
			If not given, the partition is grown as far as possible.

		resize_filesystem : bool, default: True
			Whether to resize the file system together with the partition.

		clear_ntfs_check_flag : bool, default: False
			Whether to clear the flag that requests a check of an NTFS file system, see StorageDevice.resize_filesystem.
		"""
		self.partition_table.resize_partition(
			self.number, size, resize_filesystem=resize_filesystem, clear_ntfs_check_flag=clear_ntfs_check_flag
		)

	def _update_from(self, other: Partition) -> None:
		"""Take over the state of another object that represents the same partition, used when the partition table is read again."""
		self.type = other.type
		self.start = other.start
		self.size = other.size
		self.path = other.path

	def _sfdisk_geometry(self) -> str:
		"""The start and size of the partition as fields of an sfdisk script line, empty if not given."""
		start = f",start={self.start_sector}" if self.start else ""
		size = f",size={self.size_sectors}" if self.size else ""
		return start + size

	def _sfdisk_command(self) -> str:
		"""Get the sfdisk script line that describes the partition, implemented by the subclasses."""
		raise NotImplementedError


class MBRPartition(Partition):
	"""
	A partition of an MBR partition table.

	Parameters
	----------
	partition_table : MBRPartitionTable
		The partition table the partition belongs to.

	number : int
		The number of the partition, 1 to 4 for primary partitions.

	type : str
		The type of the partition, a hex value like "83" or an alias like "linux".

	start : str | int, optional
		The start of the partition, see StorageDevice.parse_size for the accepted formats.

	size : str | int, optional
		The size of the partition, see StorageDevice.parse_size for the accepted formats.

	path : Path | str, optional
		Path of the partition device.

	bootable : bool, default: False
		Whether the partition is marked as active.

	Attributes
	----------
	bootable : bool
		Whether the partition is marked as active.

	Raises
	------
	ValueError : If the number or the type is invalid.
	"""

	def __init__(
		self,
		partition_table: MBRPartitionTable,
		number: int,
		*,
		type: str,
		start: str | int | None = None,
		size: str | int | None = None,
		path: Path | str | None = None,
		bootable: bool = False,
	) -> None:
		if number < 1 or number > 64:
			raise ValueError(f"Invalid partition number: {number}")
		if number > 4:
			logger.warning(
				"MBR partition %d of '%s' is a logical partition, which is not fully supported", number, partition_table.device.dev
			)
		if not re.fullmatch(r"[0-9a-fA-F]{1,2}", type):
			alias = PARTITION_TYPE_ALIASES.get(type)
			if not alias:
				raise ValueError(f"Invalid type {type!r}")
			type = alias[PartitionTableType.MBR]
		super().__init__(partition_table=partition_table, number=number, type=type, start=start, size=size, path=path)
		self.bootable = bootable

	def _update_from(self, other: Partition) -> None:
		"""Take over the state of another object that represents the same partition."""
		super()._update_from(other)
		self.bootable = cast(MBRPartition, other).bootable

	def _sfdisk_command(self) -> str:
		"""Get the sfdisk script line that describes the partition."""
		return f"type={self.type}{self._sfdisk_geometry()}{',bootable' if self.bootable else ''}\n"

	def write_boot_record(self, type: str | None = None) -> None:
		"""
		Write a boot record to the partition with ms-sys.

		Parameters
		----------
		type : str, optional
			The type of the boot record, for example "ntfs" or "fat32".
			If not given, ms-sys selects the type for the file system of the partition.

		Raises
		------
		RuntimeError : If the boot record could not be written.
		"""
		_write_boot_record(self.dev, type, {"ntfs file system": "--ntfs", "fat32 file system": "--fat32"})


class GPTPartition(Partition):
	"""
	A partition of a GPT partition table.

	Parameters
	----------
	partition_table : GPTPartitionTable
		The partition table the partition belongs to.

	number : int
		The number of the partition, 1 to 128.

	type : str
		The type of the partition, a UUID or an alias like "linux", "swap" or "uefi".

	start : str | int, optional
		The start of the partition, see StorageDevice.parse_size for the accepted formats.

	size : str | int, optional
		The size of the partition, see StorageDevice.parse_size for the accepted formats.

	path : Path | str, optional
		Path of the partition device.

	name : str, optional
		The name of the partition.

	uuid : str | UUID, optional
		The UUID of the partition, generated if not given.

	attrs : str, optional
		The GPT attributes, see set_attrs.

	Attributes
	----------
	name : str | None
		The name of the partition.

	uuid : str
		The UUID of the partition.

	attrs : str
		The GPT attributes, a comma separated list.

	Raises
	------
	ValueError : If the number, the type, the UUID or the attributes are invalid.
	"""

	def __init__(
		self,
		partition_table: GPTPartitionTable,
		number: int,
		*,
		type: str,
		start: str | int | None = None,
		size: str | int | None = None,
		path: Path | str | None = None,
		name: str | None = None,
		uuid: str | UUID | None = None,
		attrs: str | None = None,
	) -> None:
		if number < 1 or number > 128:
			raise ValueError(f"Invalid partition number: {number}")
		super().__init__(partition_table=partition_table, number=number, type=self._parse_type(type), start=start, size=size, path=path)
		self.name: str | None = None
		self._set_name(name)
		self.uuid = ""
		self._set_uuid(uuid)
		self.attrs = ""
		self._set_attrs(attrs)

	def _update_from(self, other: Partition) -> None:
		"""Take over the state of another object that represents the same partition."""
		super()._update_from(other)
		other_partition = cast(GPTPartition, other)
		self.name = other_partition.name
		self.uuid = other_partition.uuid
		self.attrs = other_partition.attrs

	def _set_uuid(self, uuid: str | UUID | None) -> None:
		"""Set the UUID in the object only, a new UUID is generated if none is given."""
		if not uuid:
			uuid = uuid4()
		self.uuid = str(uuid if isinstance(uuid, UUID) else UUID(uuid))

	def set_uuid(self, uuid: str | UUID) -> None:
		"""
		Change the UUID of the partition on the disk.

		Parameters
		----------
		uuid : str | UUID
			The new UUID.

		Raises
		------
		ValueError : If the UUID is invalid.
		RuntimeError : If sfdisk fails.
		"""
		self._set_uuid(uuid)
		logger.info("Setting uuid of %s to '%s'", self, self.uuid)
		_run_command(["sfdisk", "--part-uuid", self.partition_table.device.dev, str(self.number), self.uuid])

	@staticmethod
	def _parse_type(type: str | UUID | None) -> str:
		"""Convert a type to a UUID string. An alias is resolved, no type means the unused entry."""
		if not type:
			return "00000000-0000-0000-0000-000000000000"
		if isinstance(type, UUID):
			return str(type)
		alias = PARTITION_TYPE_ALIASES.get(type)
		if alias:
			return alias[PartitionTableType.GPT]
		try:
			return str(UUID(type))
		except ValueError as err:
			raise ValueError(f"Invalid type {type!r}") from err

	def set_type(self, type: str | UUID | None) -> None:
		"""
		Change the type of the partition on the disk.

		Parameters
		----------
		type : str | UUID, optional
			The new type, a UUID or an alias like "linux", "swap" or "uefi".

		Raises
		------
		ValueError : If the type is invalid.
		RuntimeError : If sfdisk fails.
		"""
		self.type = self._parse_type(type)
		logger.info("Setting type of %s to '%s'", self, self.type)
		_run_command(["sfdisk", "--part-type", self.partition_table.device.dev, str(self.number), self.type])

	def _set_name(self, name: str | None) -> None:
		"""Set the name in the object only."""
		self.name = name

	def set_name(self, name: str) -> None:
		"""
		Change the name of the partition on the disk.

		Parameters
		----------
		name : str
			The new name.

		Raises
		------
		RuntimeError : If sfdisk fails.
		"""
		self._set_name(name)
		logger.info("Setting name of %s to '%s'", self, self.name)
		_run_command(["sfdisk", "--part-label", self.partition_table.device.dev, str(self.number), self.name or ""])

	def _set_attrs(self, attrs: str | None) -> None:
		"""Validate the attributes and set them in the object only, see set_attrs for the format."""
		items = [item for item in re.split(r"[,\s]+", attrs or "") if item]
		for item in items:
			if not GPT_ATTR_RE.match(item):
				raise ValueError(f"Invalid GPT attribute {item!r}")
		self.attrs = ",".join(items)

	def set_attrs(self, attrs: str | None) -> None:
		"""
		Change the GPT attributes of the partition on the disk.

		Parameters
		----------
		attrs : str, optional
			Comma or space separated list of attribute names (RequiredPartition, NoBlockIOProtocol, LegacyBIOSBootable)
			and bit numbers, optionally prefixed with "GUID:". None or an empty string clears all attributes.

		Raises
		------
		ValueError : If an attribute is invalid.
		RuntimeError : If sfdisk fails.
		"""
		self._set_attrs(attrs)
		logger.info("Setting attributes of %s to '%s'", self, self.attrs)
		_run_command(["sfdisk", "--part-attrs", self.partition_table.device.dev, str(self.number), self.attrs])

	def _sfdisk_command(self) -> str:
		"""Get the sfdisk script line that describes the partition."""
		name = f',name="{self.name}"' if self.name is not None else ""
		attrs = f',attrs="{self.attrs}"' if self.attrs else ""
		return f"type={self.type},uuid={self.uuid}{name}{attrs}{self._sfdisk_geometry()}\n"


class PartitionTable[TPartition: "Partition"]:
	"""
	The partition table of a device. Use MBRPartitionTable or GPTPartitionTable.

	The partitions are read when the table is read from the device. Changing the table on the device re-reads it.
	Partition objects obtained before are updated in place.

	Parameters
	----------
	device : StorageDevice
		The device the partition table is stored on.

	id : str | int
		The identifier of the partition table.

	Attributes
	----------
	device : StorageDevice
		The device the partition table is stored on.

	id : str | int
		The identifier of the partition table.

	sector_size : int
		The sector size of the device in bytes. Set when the table is read, otherwise taken from the device on first use.

	last_lba : int | None
		The last usable sector, set when the table is read. Only GPT has a limit.
	"""

	label = ""
	partition_type: type[Partition] = Partition

	def __init__(self, device: StorageDevice, id: str | int) -> None:
		self.device = device
		self._set_id(id)
		self._sector_size: int | None = None
		self.last_lba: int | None = None
		self._partitions: dict[int, TPartition] = {}

	@property
	def sector_size(self) -> int:
		"""The sector size of the device in bytes, 512 if the device does not exist."""
		if self._sector_size is None:
			try:
				self._sector_size = self.device.get_sector_size()
			except FileNotFoundError:
				return 512
		return self._sector_size

	@sector_size.setter
	def sector_size(self, sector_size: int) -> None:
		self._sector_size = sector_size

	def __str__(self) -> str:
		return f"{self.__class__.__name__}(partitions={len(self._partitions)})"

	__repr__ = __str__

	@classmethod
	def _read_data(cls, device: StorageDevice) -> dict:
		"""Partition table of the device as dictionary from sfdisk."""
		return json.loads(_run_command(["sfdisk", "-J", device.dev]))

	@classmethod
	def from_device(cls, device: StorageDevice) -> MBRPartitionTable | GPTPartitionTable:
		"""
		Read the partition table of a device.

		Parameters
		----------
		device : StorageDevice
			The device to read the partition table from.

		Returns
		-------
		MBRPartitionTable | GPTPartitionTable : The partition table of the device.

		Raises
		------
		RuntimeError : If the device has no partition table.
		NotImplementedError : If the type of the partition table is not supported.
		"""
		data = cls._read_data(device)
		label = data["partitiontable"]["label"]
		partition_table: GPTPartitionTable | MBRPartitionTable
		if label == GPTPartitionTable.label:
			partition_table = GPTPartitionTable(device)
		elif label == MBRPartitionTable.label:
			partition_table = MBRPartitionTable(device)
		else:
			raise NotImplementedError(f"Partition type {label} not supported")
		partition_table.read()
		return partition_table

	def _set_id(self, id: str | int | UUID) -> None:
		"""Set the identifier in the object only."""
		self.id = id

	@property
	def str_id(self) -> str:
		"""The identifier as used in sfdisk scripts."""
		return str(self.id)

	def _set_label(self) -> None:
		"""Write a new, empty partition table with the identifier to the device."""
		_run_command(["sfdisk", self.device.dev], input=f"label: {self.label}\nlabel-id: {self.str_id}\nwrite\n")

	def set_id(self, id: str | int | UUID | None = None) -> None:
		"""
		Change the identifier of the partition table on the device.

		Parameters
		----------
		id : str | int | UUID, optional
			The new identifier. If not given, the current identifier is written again.
		"""
		if id:
			self._set_id(id)
		self._set_label()

	def create(self) -> None:
		"""Write a new, empty partition table to the device. Existing partitions are lost."""
		logger.info("Creating partition table %s on '%s'", self, self.device.dev)
		self._set_label()

	def read(self) -> None:
		"""
		Read the identifier, the sector size and the partitions from the device.

		Partition objects that exist already are updated in place. Objects of partitions that no longer exist keep their last state.
		"""
		data = self._read_data(self.device)
		self._set_id(data["partitiontable"]["id"])
		self.sector_size = self.device.get_sector_size()
		self.last_lba = data["partitiontable"].get("lastlba")
		known = self._partitions
		self._partitions = {}
		number_re = re.compile(r"\D(\d+)$")
		for part in data["partitiontable"].get("partitions", []):
			part["path"] = part.pop("node")
			match = number_re.search(part["path"])
			if not match:
				raise RuntimeError(f"Failed to get partition number from {part['path']}")
			number = int(match.group(1))

			partition = self.partition_type(self, number, **part)
			if (existing := known.get(number)) and type(existing) is type(partition):
				existing._update_from(partition)
				partition = existing
			self._partitions[number] = partition  # type: ignore

	def _refresh_kernel_partitions(self, *, block_device_only: bool = True) -> None:
		"""
		Let the kernel re-read the partitions and wait for the device nodes.

		Parameters
		----------
		block_device_only : bool, default: True
			Do nothing if the device is not a block device, for example an image file.
		"""
		if block_device_only and not self.device.path.is_block_device():
			return
		_run_command(["partprobe", self.device.dev])
		_run_command(["udevadm", "settle", "--timeout=30"])

	def _next_partition_number(self) -> int:
		"""The lowest number that no partition uses, because sfdisk fills free numbers first."""
		return next(number for number in count(1) if number not in self._partitions)

	def _create(self, number: int | None, **fields: Any) -> TPartition:
		"""Create a partition on the device. If no number is given, the lowest unused number is used."""
		partition = self.partition_type(self, number if number is not None else self._next_partition_number(), **fields)
		return self._create_partition(cast(TPartition, partition))

	def _last_usable_sector(self) -> int:
		"""The last sector that a partition can use."""
		if not self.device.size:
			raise RuntimeError("Cannot determine the last usable sector")
		return self.device.size // self.sector_size - 1

	def _check_resizable(self, partition: TPartition) -> None:
		"""Raise NotImplementedError if the partition cannot be resized."""

	def _resized_partition(self, partition: TPartition, size_sectors: int) -> TPartition:
		"""A partition with the properties of the given partition and a new size, the start is kept."""
		raise NotImplementedError

	def resize_partition(
		self, number: int, size: str | int | None = None, *, resize_filesystem: bool = True, clear_ntfs_check_flag: bool = False
	) -> TPartition:
		"""
		Resize a partition. The start of the partition is kept.

		The file system is resized together with the partition. When shrinking, the file system is
		shrunk first and the partition afterwards, when growing, the order is reversed, so no data is lost.
		Only unmounted ext2/3/4 and NTFS file systems are supported.
		The partition object is updated in place.

		Parameters
		----------
		number : int
			The number of the partition.

		size : str | int, optional
			The new size of the partition, see StorageDevice.parse_size for the accepted formats.
			If not given, the partition is grown as far as possible, up to the next partition or the end of the disk.

		resize_filesystem : bool, default: True
			Whether to resize the file system together with the partition.
			If False, only the partition is resized, which destroys data when shrinking a partition that contains a file system.
			A partition without a recognized file system is always resized without it.

		clear_ntfs_check_flag : bool, default: False
			Whether to clear the flag that requests a check of an NTFS file system, see StorageDevice.resize_filesystem.
			Without it, an NTFS file system cannot be resized again before Windows has checked it.

		Returns
		-------
		TPartition : The resized partition.

		Raises
		------
		ValueError : If the partition does not exist or the size is invalid or exceeds the available space.
		NotImplementedError : If the partition or the file system on the partition cannot be resized.
			Extended and logical MBR partitions are not supported.
		RuntimeError : If the partition is mounted, an NTFS file system is inconsistent or flagged for a check, or a command fails,
			for example because the file system is too full to shrink.
		"""
		self.read()
		partition = self.get_partition(number)
		self._check_resizable(partition)
		sector_size = self.sector_size
		start = partition.start_sector
		current_size = partition.size_sectors

		following = [p.start_sector for p in self._partitions.values() if p.start > partition.start]
		max_end = min(following) - 1 if following else self._last_usable_sector()
		max_size = max_end - start + 1

		new_size = partition.parse_size(size) // sector_size
		if not new_size:
			new_size = max_size
		elif new_size > max_size:
			raise ValueError(f"Size {size!r} exceeds the available space of {max_size} sectors")
		if new_size == current_size:
			logger.info("%s already has a size of %d sectors", partition, new_size)
			return partition

		filesystem_type = partition._get_resizable_filesystem_type(allow_none=True) if resize_filesystem else None
		filesystem = filesystem_type is not None
		if filesystem_type == "ntfs":
			# Do not change the partition if the file system cannot be resized afterwards
			partition._check_ntfs()

		logger.info("Resizing %s from %d to %d sectors", partition, current_size, new_size)
		if filesystem and new_size < current_size:
			partition.resize_filesystem(new_size, clear_ntfs_check_flag=clear_ntfs_check_flag)

		_run_command(["sfdisk", "-N", str(number), self.device.dev], input=self._resized_partition(partition, new_size)._sfdisk_command())
		self.read()
		self._refresh_kernel_partitions()

		if filesystem and new_size > current_size:
			self.get_partition(number).resize_filesystem(clear_ntfs_check_flag=clear_ntfs_check_flag)
		return self.get_partition(number)

	def _create_partition(self, partition: TPartition) -> TPartition:
		"""Write the partition to the device and return it as read back from the device."""
		logger.info("Creating partition: %s", partition)
		_run_command(["sfdisk", "-N", str(partition.number), self.device.dev], input=partition._sfdisk_command())
		self.read()
		self._refresh_kernel_partitions(block_device_only=False)
		created_partition = self._partitions.get(partition.number)
		if created_partition is None:
			raise RuntimeError(f"Partition {partition.number} was not created, partition numbers cannot skip unused numbers")
		if not created_partition.path.exists() or not created_partition.path.is_block_device():
			raise RuntimeError(f"Partition path {created_partition.path} does not exist or is not a block device")
		return created_partition

	def get_partition(self, number: int) -> TPartition:
		"""
		Get a partition.

		Parameters
		----------
		number : int
			The number of the partition.

		Returns
		-------
		TPartition : The partition.

		Raises
		------
		ValueError : If the partition does not exist.
		"""
		try:
			return self._partitions[number]
		except KeyError as err:
			raise ValueError(f"Partition {number} does not exist") from err

	@property
	def partitions(self) -> list[TPartition]:
		"""All partitions in the order of the partition table."""
		return list(self._partitions.values())

	def delete_partition(self, number: int) -> None:
		"""
		Delete a partition from the device.

		Parameters
		----------
		number : int
			The number of the partition.

		Raises
		------
		ValueError : If the partition does not exist.
		"""
		partition = self._partitions.get(number)
		if not partition:
			raise ValueError(f"Partition {number} does not exist")
		logger.info("Deleting partition: %s", partition)
		_run_command(["sfdisk", "--delete", self.device.dev, str(number)])
		self.read()


class MBRPartitionTable(PartitionTable):
	"""
	An MBR (DOS) partition table.

	Parameters
	----------
	device : StorageDevice
		The device the partition table is stored on.

	id : int | str, optional
		The 32 bit disk identifier as number or hex string, random if not given.
	"""

	label = "dos"
	partition_type = MBRPartition

	def __init__(self, device: StorageDevice, id: int | str | None = None) -> None:
		super().__init__(device, id or randrange(0, 2**32 - 1))
		self._partitions: dict[int, MBRPartition] = {}

	def _set_id(self, id: str | int | UUID) -> None:
		"""Set the identifier in the object only. A string is interpreted as hex number."""
		if isinstance(id, str):
			id = int(id, base=16)
		self.id = int(id)

	@property
	def str_id(self) -> str:
		"""The identifier as hex string, for example "0x1a2b3c4d"."""
		return f"0x{self.id:08x}"

	def create_partition(
		self,
		*,
		type: str,
		number: int | None = None,
		start: str | int | None = None,
		size: str | int | None = None,
		bootable: bool = False,
	) -> MBRPartition:
		"""
		Create a partition on the device.

		Parameters
		----------
		type : str
			The type of the partition, a hex value like "83" or an alias like "linux".

		number : int, optional
			The number of the partition. If not given, the lowest unused number is used.
			sfdisk cannot skip unused numbers, so a number must not be greater than the lowest unused number.

		start : str | int, optional
			The start of the partition, see StorageDevice.parse_size for the accepted formats.
			If not given, the partition starts at the first free and aligned position.

		size : str | int, optional
			The size of the partition, see StorageDevice.parse_size for the accepted formats.
			If not given, the partition uses the remaining space.

		bootable : bool, default: False
			Whether to mark the partition as active.

		Returns
		-------
		MBRPartition : The created partition as read back from the device.

		Raises
		------
		ValueError : If an argument is invalid.
		RuntimeError : If sfdisk fails or the partition device does not exist afterwards.
		"""
		return self._create(number, type=type, start=start, size=size, bootable=bootable)

	def get_partition(self, number: int) -> MBRPartition:
		"""
		Get a partition.

		Parameters
		----------
		number : int
			The number of the partition.

		Returns
		-------
		MBRPartition : The partition.

		Raises
		------
		ValueError : If the partition does not exist.
		"""
		return super().get_partition(number)

	def _check_resizable(self, partition: MBRPartition) -> None:
		"""Raise NotImplementedError for extended and logical partitions."""
		if partition.number > 4 or _is_extended_mbr_type(partition.type):
			raise NotImplementedError(f"Resizing of extended and logical partitions is not supported, got {partition}")

	def _resized_partition(self, partition: MBRPartition, size_sectors: int) -> MBRPartition:
		"""A partition with the properties of the given partition and a new size, the start is kept."""
		return MBRPartition(
			self, partition.number, type=partition.type, start=partition.start_sector, size=size_sectors, bootable=partition.bootable
		)

	def write_boot_record(self, type: str | None = None) -> None:
		"""
		Write a boot record to the MBR of the disk with ms-sys.

		Parameters
		----------
		type : str, optional
			The type of the boot record, for example "mbr7". If not given, ms-sys selects the type, falling back to mbr7.

		Raises
		------
		RuntimeError : If the boot record could not be written.
		"""
		_write_boot_record(self.device.dev, type, {"": "--mbr7"})

	def convert_to_gpt(self) -> GPTPartitionTable:
		"""
		Replace the MBR partition table by a GPT partition table.

		Partition positions and sizes are preserved, so the data on the partitions is not touched.
		The extended partition is dropped and logical partitions become primary GPT partitions.
		The MBR bootable flag is mapped to the GPT attribute LegacyBIOSBootable.
		Partitions are renumbered consecutively. Partition UUIDs and the disk id are newly generated.
		Boot code in the MBR is replaced by a protective MBR.

		Returns
		-------
		GPTPartitionTable : The new partition table, also available as attribute partition_table of the device.

		Raises
		------
		ValueError : If a partition type cannot be converted.
		RuntimeError : If the first partition starts too early or the last one ends too late for a GPT, or sfdisk fails.
		"""
		self.read()
		device = self.device
		sector_size = self.sector_size
		gpt = GPTPartitionTable(device)
		gpt.sector_size = sector_size

		mbr_partitions = [
			part for part in sorted(self._partitions.values(), key=lambda p: p.start_sector) if not _is_empty_mbr_type(part.type)
		]
		gpt_partitions: list[GPTPartition] = []
		for part in mbr_partitions:
			if _is_extended_mbr_type(part.type):
				logger.debug("Dropping extended partition %s while converting to GPT", part)
				continue
			gpt_partitions.append(
				GPTPartition(
					gpt,
					len(gpt_partitions) + 1,
					type=_mbr_type_to_gpt_type(part.type),
					start=part.start_sector,
					size=part.size_sectors,
					attrs=GPT_LEGACY_BIOS_BOOTABLE if part.bootable else None,
				)
			)

		if gpt_partitions:
			first_start = min(part.start_sector for part in gpt_partitions)
			if first_start < GPT_FIRST_USABLE_LBA:
				raise RuntimeError(
					f"Cannot convert to GPT: first partition starts at sector {first_start}, GPT needs {GPT_FIRST_USABLE_LBA} sectors"
				)
			if device.size:
				last_usable = device.size // sector_size - GPT_BACKUP_SECTORS - 1
				last_end = max(part.start_sector + part.size_sectors - 1 for part in gpt_partitions)
				if last_end > last_usable:
					raise RuntimeError(
						f"Cannot convert to GPT: last partition ends at sector {last_end}, "
						f"but there is no room for the backup GPT (last usable sector is {last_usable})"
					)
			# Default first usable sector of sfdisk is 2048, older MBR layouts (e.g. start at sector 63) need a lower value
			first_lba = f"first-lba: {GPT_FIRST_USABLE_LBA}\n" if first_start < GPT_DEFAULT_FIRST_LBA else ""
		else:
			first_lba = ""

		logger.info("Converting MBR partition table on '%s' to GPT with %d partitions", device.dev, len(gpt_partitions))
		script = f"label: gpt\nlabel-id: {gpt.str_id}\n{first_lba}unit: sectors\n\n"
		script += "".join(part._sfdisk_command() for part in gpt_partitions)
		_run_command(["sfdisk", device.dev], input=script)
		self._refresh_kernel_partitions()
		device.partition_table = gpt
		gpt.read()
		return gpt


class GPTPartitionTable(PartitionTable):
	"""
	A GPT partition table.

	Parameters
	----------
	device : StorageDevice
		The device the partition table is stored on.

	id : UUID | str, optional
		The disk GUID, random if not given.
	"""

	label = "gpt"
	partition_type = GPTPartition

	def __init__(self, device: StorageDevice, id: UUID | str | None = None) -> None:
		super().__init__(device, str(id or uuid4()))
		self._partitions: dict[int, GPTPartition] = {}

	def _set_id(self, id: str | int | UUID) -> None:
		"""Set the identifier in the object only."""
		if not isinstance(id, UUID):
			self.id = str(UUID(str(id)))
		else:
			self.id = str(id)

	def create_partition(
		self,
		*,
		type: str,
		number: int | None = None,
		start: str | int | None = None,
		size: str | int | None = None,
		name: str | None = None,
		uuid: str | None = None,
	) -> GPTPartition:
		"""
		Create a partition on the device.

		Parameters
		----------
		type : str
			The type of the partition, a UUID or an alias like "linux", "swap" or "uefi".

		number : int, optional
			The number of the partition. If not given, the lowest unused number is used.
			sfdisk cannot skip unused numbers, so a number must not be greater than the lowest unused number.

		start : str | int, optional
			The start of the partition, see StorageDevice.parse_size for the accepted formats.
			If not given, the partition starts at the first free and aligned position.

		size : str | int, optional
			The size of the partition, see StorageDevice.parse_size for the accepted formats.
			If not given, the partition uses the remaining space.

		name : str, optional
			The name of the partition.

		uuid : str, optional
			The UUID of the partition, generated if not given.

		Returns
		-------
		GPTPartition : The created partition as read back from the device.

		Raises
		------
		ValueError : If an argument is invalid.
		RuntimeError : If sfdisk fails or the partition device does not exist afterwards.
		"""
		return self._create(number, type=type, start=start, size=size, name=name, uuid=uuid)

	def get_partition(self, number: int) -> GPTPartition:
		"""
		Get a partition.

		Parameters
		----------
		number : int
			The number of the partition.

		Returns
		-------
		GPTPartition : The partition.

		Raises
		------
		ValueError : If the partition does not exist.
		"""
		return super().get_partition(number)

	def _last_usable_sector(self) -> int:
		"""The last sector that a partition can use, the sectors of the backup GPT are excluded."""
		if self.last_lba is not None:
			return self.last_lba
		if not self.device.size:
			raise RuntimeError("Cannot determine the last usable sector")
		return self.device.size // self.sector_size - GPT_BACKUP_SECTORS - 1

	def _resized_partition(self, partition: GPTPartition, size_sectors: int) -> GPTPartition:
		"""A partition with the properties of the given partition and a new size, the start is kept."""
		return GPTPartition(
			self,
			partition.number,
			type=partition.type,
			start=partition.start_sector,
			size=size_sectors,
			name=partition.name,
			uuid=partition.uuid,
			attrs=partition.attrs,
		)

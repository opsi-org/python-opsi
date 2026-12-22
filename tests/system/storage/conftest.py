# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

from __future__ import annotations

import fcntl
import os
import platform
import struct
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import skip_or_fail_storage_test

if platform.system() == "Linux":
	import opsi.system.storage._storage as storage_module
	from opsi.system.storage import StorageDevice


@pytest.fixture
def loop_device(tmp_path: Path) -> Iterator[Callable[[int], StorageDevice]]:
	"""
	Factory for block devices that are backed by image files.

	The devices are loop devices with partition scanning, so partitions have device nodes.
	Creating them needs root permissions. The devices are detached after the test.
	"""
	attached: list[str] = []

	def create(size_mib: int = 50) -> StorageDevice:
		if os.geteuid() != 0:
			skip_or_fail_storage_test("Loop devices can only be created as root")
		image = tmp_path / f"disk{len(attached)}.img"
		with image.open("wb") as file:
			file.truncate(size_mib * 1024**2)
		try:
			loop = subprocess.run(
				["losetup", "--find", "--show", "--partscan", str(image)], capture_output=True, text=True, check=True
			).stdout.strip()
		except (OSError, subprocess.CalledProcessError) as err:
			skip_or_fail_storage_test(f"Failed to create loop device: {getattr(err, 'stderr', None) or err}")
		attached.append(loop)
		return StorageDevice(loop)

	yield create

	for loop in attached:
		subprocess.run(["umount", "--recursive", "--lazy", loop], capture_output=True, check=False)
		subprocess.run(["losetup", "--detach", loop], capture_output=True, check=False)


class CommandRecorder:
	"""
	Replaces the function that runs external commands of the storage module.

	Patching this function is the one place where the tests of the storage module mock external commands.
	Commands can be passed through to the real implementation, answered or made to fail.

	Attributes
	----------
	calls : list[tuple[list[str], str | None]]
		The commands with their standard input in the order they were run.

	outputs : dict[str, str | list[str]]
		Output by command name or by the command name followed by the first argument, for example "sfdisk -J".
		A list is consumed from the front, the last item is repeated.

	failures : dict[str, str | list[str | None]]
		Commands that fail with a RuntimeError, keyed like outputs. The value is the error message.
		A list is consumed like the one of outputs, None lets the command succeed.

	passthrough : set[str]
		Names of the commands that are run for real.
	"""

	def __init__(self, original: Callable[..., str]) -> None:
		self.original = original
		self.calls: list[tuple[list[str], str | None]] = []
		self.outputs: dict[str, str | list[str]] = {}
		self.failures: dict[str, str | list[str | None]] = {}
		self.passthrough: set[str] = set()

	@property
	def commands(self) -> list[list[str]]:
		return [command for command, _ in self.calls]

	@property
	def names(self) -> list[str]:
		"""The commands as strings of the name and the first argument."""
		return [" ".join(command[:2]) for command in self.commands]

	def inputs(self, name: str) -> list[str | None]:
		return [input for command, input in self.calls if " ".join(command[: len(name.split())]) == name]

	def _lookup(self, mapping: dict[str, Any], command: list[str]) -> Any:
		for length in (2, 1):
			key = " ".join(command[:length])
			if key in mapping:
				return key, mapping[key]
		return None, None

	def __call__(self, command: list[str], input: str | None = None, valid_returncodes: list[int] | None = None) -> str:
		self.calls.append((command, input))
		if command[0] in self.passthrough:
			return self.original(command, input, valid_returncodes)
		_, message = self._lookup(self.failures, command)
		message = self._next(message)
		if message:
			raise RuntimeError(f"Command {command} failed: {message}")
		_, output = self._lookup(self.outputs, command)
		return self._next(output) or ""

	@staticmethod
	def _next(value: str | list[str | None] | None) -> str | None:
		"""The next value of a list, the last one is repeated."""
		if isinstance(value, list):
			return value.pop(0) if len(value) > 1 else value[0]
		return value


@pytest.fixture
def fake_commands(monkeypatch: pytest.MonkeyPatch) -> CommandRecorder:
	"""Record the external commands of the storage module instead of running them."""
	recorder = CommandRecorder(storage_module._run_command)
	monkeypatch.setattr(storage_module, "_run_command", recorder)
	return recorder


@pytest.fixture
def set_sector_size(monkeypatch: pytest.MonkeyPatch) -> Callable[[int], None]:
	"""Make block device requests for the sector size return a fixed value, also for files."""

	def set_size(sector_size: int) -> None:
		def ioctl(fd: int, code: int, buf: bytearray) -> int:
			struct.pack_into("I", buf, 0, sector_size)
			return 0

		monkeypatch.setattr(fcntl, "ioctl", ioctl)

	return set_size


@pytest.fixture
def disk_file(tmp_path: Path) -> StorageDevice:
	"""A device for a file of 100 GiB that is not read, for tests that only need a device with a size."""
	path = tmp_path / "disk.img"
	path.touch()
	device = StorageDevice(path, load_info=False)
	device.size = 100 * 1024**3
	return device

# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

from __future__ import annotations

import os
import platform
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from tests.conftest import skip_or_fail_storage_test

if platform.system() == "Linux":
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

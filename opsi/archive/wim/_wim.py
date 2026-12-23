# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
WIM handling
"""

import re
from collections.abc import Callable
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from pathlib import Path
from types import GenericAlias, UnionType
from typing import Any, cast

from opsi.logging import get_logger
from opsi.process import Process, run_command
from opsi.system.info import is_linux, is_unix

logger = get_logger("opsi")

# Exit code of wimlib-imagex if a path does not exist in the image
WIMLIB_ERR_PATH_DOES_NOT_EXIST = 49

# Capturing, verifying and applying large images takes hours on slow storage
WIMLIB_LONG_TIMEOUT = 8 * 3600

# wimlib chooses the unit of its progress output from the total size
_UNITS = {"bytes": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4}
# Progress line of wimlib-imagex, for example "Extracting file data: 5 MiB of 28 MiB (18%) done"
_PROGRESS = re.compile(r"(\d+) (bytes|[KMGT]iB) of (\d+) (bytes|[KMGT]iB) \((\d{1,3})%\)")


def wim_capture(
	source: Path | str,
	wim_file: Path | str,
	*,
	image_name: str | None,
	image_description: str | None,
	boot: bool = False,
	dereference: bool = False,
	unix_data: bool = True,
) -> None:
	if not isinstance(source, Path):
		source = Path(source)
	if not isinstance(wim_file, Path):
		wim_file = Path(wim_file)

	cmd = ["wimlib-imagex", "capture", str(source), str(wim_file)]
	if image_name or image_description:
		cmd.append(image_name or "")
		if image_description:
			cmd.append(image_description)
	if boot:
		cmd.append("--boot")
	if dereference and is_unix():
		cmd.append("--dereference")
	if unix_data and is_linux():
		cmd.append("--unix-data")

	run_command(cmd, timeout=WIMLIB_LONG_TIMEOUT)


@dataclass(kw_only=True)
class WIMImageWindowsInfo:
	architecture: str
	product_name: str
	edition_id: str
	installation_type: str
	product_type: str
	languages: list[str]
	default_language: str
	system_root: str
	major_version: int
	minor_version: int
	build: int
	service_pack_build: int
	service_pack_level: int
	product_suite: str | None = None
	hal: str | None = None


@dataclass(kw_only=True)
class WIMImageInfo:
	index: int
	name: str
	directory_count: int
	file_count: int
	creation_time: datetime
	last_modification_time: datetime
	total_bytes: int
	hard_link_bytes: int = 0
	wimboot_compatible: bool = False
	description: str | None = None
	display_name: str | None = None
	display_description: str | None = None
	# Distinguish from the wiminfo --xml output whether an attribute
	# belongs to WIMImageInfo or WIMImageWindowsInfo
	windows_info: WIMImageWindowsInfo | None = None


@dataclass(kw_only=True)
class WIMInfo:
	guid: str
	version: int
	part_number: int
	total_parts: int
	image_count: int
	chunk_size: int
	boot_index: int
	size: int
	compression: str | None = None
	images: list[WIMImageInfo]


def wim_info(wim_file: Path | str) -> WIMInfo:
	if not isinstance(wim_file, Path):
		wim_file = Path(wim_file)

	image_index = 0
	info_data: dict[str, Any] = {}
	image_info_data: dict[int, dict[str, Any]] = {}
	win_image_info_data: dict[int, dict[str, Any]] = {}
	info_attrs = {f.name: f.type for f in fields(WIMInfo)}
	image_info_attrs = {f.name: f.type for f in fields(WIMImageInfo)}
	win_image_info_attrs = {f.name: f.type for f in fields(WIMImageWindowsInfo)}

	for line in run_command(["wimlib-imagex", "info", str(wim_file)], timeout=60).get_stdout_lines():
		line = line.strip()
		if not line or ":" not in line:
			continue
		val: Any
		attr, val = line.split(":", 1)
		attr = attr.strip().lower().replace(" ", "_")
		val = cast(Any, val.strip())

		if attr == "index":
			image_index = int(val)
			image_info_data[image_index] = {}
			win_image_info_data[image_index] = {}

		attr_type = info_attrs.get(attr)
		data = info_data
		if image_index > 0:
			attr_type = image_info_attrs.get(attr)
			data = image_info_data[image_index]
			if not attr_type:
				attr_type = win_image_info_attrs.get(attr)
				data = win_image_info_data[image_index]

		if not attr_type:
			continue

		if attr == "part_number":
			data["part_number"], data["total_parts"] = [int(v) for v in val.split("/", 1)]
		else:
			if isinstance(attr_type, UnionType):
				attr_type = attr_type.__args__[0]

			if isinstance(attr_type, GenericAlias):
				attr_type = attr_type.__args__[0]
				val = [attr_type(v.strip()) for v in val.split(" ")]
			elif attr == "guid" and val.startswith("0x"):
				val = val[2:]
			elif attr_type is int and val.startswith("0x"):
				val = int(val, base=16)
			elif attr_type is bool:
				val = cast(Any, val in ("yes", "1"))
			elif attr_type is int and val.endswith("bytes"):
				val = cast(Any, int(val.replace("bytes", "").strip()))
			elif attr_type is datetime:
				# Fri Jul 10 16:37:14 2015 UTC
				tmp = val.split(" ", 2)
				mon = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec").index(tmp[1]) + 1
				val = datetime.strptime(f"{mon} {tmp[2]}", "%m %d %H:%M:%S %Y %Z").replace(tzinfo=UTC)
			elif attr_type is list[str]:
				val = val.split(" ")
			else:
				assert callable(attr_type)
				val = cast(Any, attr_type)(val)
			data[attr] = val

	info_data["images"] = []
	for index, data in image_info_data.items():
		windows_info = win_image_info_data.get(index)
		if windows_info:
			data["windows_info"] = WIMImageWindowsInfo(**windows_info)
		info_data["images"].append(WIMImageInfo(**data))
	return WIMInfo(**info_data)


def wim_verify(wim_file: Path | str) -> None:
	"""
	Verify the integrity of a WIM file.

	The whole file is read, which takes some time for large files.

	Parameters
	----------
	wim_file : Path | str
		The WIM file.

	Raises
	------
	ProcessError : If the file is not a readable WIM file or if it is damaged.
	"""
	run_command(["wimlib-imagex", "verify", str(wim_file)], timeout=WIMLIB_LONG_TIMEOUT)


def wim_path_exists(wim_file: Path | str, path: str, *, image: int = 1) -> bool:
	"""
	Check if a file or directory exists in an image of a WIM file.

	Parameters
	----------
	wim_file : Path | str
		The WIM file.

	path : str
		Path inside the image, for example "Windows/System32/config/SYSTEM".

	image : int, default: 1
		The 1-based index of the image.

	Returns
	-------
	bool : True if the path exists in the image.

	Raises
	------
	ProcessError : If the file is not a readable WIM file or does not contain the image.
	"""
	process = run_command(
		["wimlib-imagex", "dir", str(wim_file), str(image), f"--path=/{path.strip('/')}", "--one-file-only"],
		timeout=120,
		success_exit_codes=(0, WIMLIB_ERR_PATH_DOES_NOT_EXIST),
	)
	return process.exit_code == 0


def wim_apply(
	wim_file: Path | str,
	target: Path | str,
	*,
	image: int = 1,
	progress_callback: Callable[[int, int, int], None] | None = None,
) -> None:
	"""
	Apply an image of a WIM file to a directory or to an unmounted NTFS volume.

	Parameters
	----------
	wim_file : Path | str
		The WIM file.

	target : Path | str
		The target directory, or the path of an unmounted block device with an NTFS file system.

	image : int, default: 1
		The 1-based index of the image.

	progress_callback : Callable[[int, int, int], None], optional
		Called with (percent, processed_mib, total_mib) each time the percentage changes while the files are extracted.
		The percentage is the value of wimlib, it also works for images smaller than 1 MiB, where the sizes are 0 of 0.
		The sizes are rounded down to whole MiB. If the callback raises an exception,
		the extraction is stopped and the exception is raised.

	Raises
	------
	ProcessError : If the file is not a readable WIM file, does not contain the image or extracting fails.
	"""
	command = ["wimlib-imagex", "apply", str(wim_file), str(image), str(target)]
	if not progress_callback:
		run_command(command, timeout=WIMLIB_LONG_TIMEOUT)
		return

	last_percent = -1
	# Only stdout is read. stderr stays piped and is only reported in the ProcessError if wimlib fails.
	with Process(command=command, timeout=WIMLIB_LONG_TIMEOUT, carriage_return_ends_line=True) as process:
		try:
			while True:
				output = process.read_stdout_text(timeout=1)
				for match in _PROGRESS.finditer(output):
					processed, processed_unit, total, total_unit, percent_text = match.groups()
					percent = min(int(percent_text), 100)
					if percent != last_percent:
						last_percent = percent
						progress_callback(
							percent,
							int(processed) * _UNITS[processed_unit] // 1024**2,
							int(total) * _UNITS[total_unit] // 1024**2,
						)
				if not output and not process.is_running():
					break
		except BaseException:
			process.stop()
			raise

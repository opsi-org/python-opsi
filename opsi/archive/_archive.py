# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

from __future__ import annotations

import enum
import fnmatch
import os
import re
import shutil
import tarfile
import time
from abc import ABC
from collections.abc import Generator
from contextlib import nullcontext
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path, PurePosixPath
from threading import Lock
from typing import TYPE_CHECKING, Any, Literal, cast

import packaging.version
import zstandard

from opsi.logging import get_logger
from opsi.opsi.service.server import OpsiConfig
from opsi.process import Process, ProcessError, run_command
from opsi.system.info import is_linux
from opsi.util.pattern import MappedStrEnum

if TYPE_CHECKING:
	from _typeshed import SupportsRead

logger = get_logger("opsi")


CPIO_EXTRACT_COMMAND = "cpio --unconditional --extract --make-directories --quiet --no-preserve-owner --no-absolute-filenames"
TAR_EXTRACT_COMMAND = "tar --wildcards --no-same-owner --extract --file -"
TAR_CREATE_COMMAND = "tar --owner=nobody --group=nogroup --create --file"
ZSTD_COMPRESS_LEVEL = 3


class ArchiveCompression(MappedStrEnum):
	GZIP = "gzip"
	ZSTD = "zstd"
	BZIP2 = "bzip2"

	_NAME = enum.nonmember("package compression")
	_ALIASES = enum.nonmember({"bz2": "bzip2", "gz": "gzip", "zst": "zstd", "zstandard": "zstd"})
	_FILE_SUFFIXES = enum.nonmember(
		{
			GZIP: ["gz", "gzip"],
			ZSTD: ["zstd", "zst", "zstandard"],
			BZIP2: ["bz2", "bzip2"],
		}
	)

	@classmethod
	def from_suffix(cls, suffix: str) -> ArchiveCompression:
		normalized = suffix.lower().lstrip(".")
		for compression, suffixes in cls._FILE_SUFFIXES.items():
			if normalized in suffixes:
				return ArchiveCompression(compression)
		raise ValueError(f"Unknown file suffix '{suffix}' for archive compression")

	@property
	def suffix(self) -> str:
		return "." + self._FILE_SUFFIXES[self][0]


@dataclass
class ArchiveProgress:
	total: int = 100
	completed: int = 0
	percent_completed: float = 0.0
	_listener: list[ArchiveProgressListener] = field(default_factory=list)
	_listener_lock: Lock = field(default_factory=Lock)
	_last_notification: float = 0.0
	_notification_interval: float = 0.5

	def set_completed(self, completed: int) -> None:
		self.completed = min(self.total, completed)
		percent_completed = self.percent_completed
		self.percent_completed = round(self.completed * 100 / self.total if self.total > 0 else 0.0, 2)
		if percent_completed != 0 and percent_completed == self.percent_completed:
			return
		now = time.time()
		if self.percent_completed not in (0, 100) and now - self._last_notification < self._notification_interval:
			return
		self._last_notification = now
		with self._listener_lock:
			for listener in self._listener:
				listener.progress_changed(self)

	def advance(self, amount: int) -> None:
		self.set_completed(self.completed + amount)

	def register_progress_listener(self, listener: ArchiveProgressListener) -> None:
		with self._listener_lock:
			if listener not in self._listener:
				self._listener.append(listener)

	def unregister_progress_listener(self, listener: ArchiveProgressListener) -> None:
		with self._listener_lock:
			if listener in self._listener:
				self._listener.remove(listener)


class ArchiveProgressListener(ABC):
	def progress_changed(self, progress: ArchiveProgress) -> None:
		"""
		Called when the progress state changes.
		"""


class ProgressFileWrapper:
	def __init__(self, filesize: int, fileobj: SupportsRead[bytes], progress: ArchiveProgress | None = None):
		self._filesize = filesize
		self._fileobj = fileobj
		self._progress = progress
		self._pos = 0
		self._last_pos = 0

	def _update_progress(self, data_size: int) -> None:
		if not self._progress:
			return
		self._pos += data_size
		diff = self._pos - self._last_pos
		if diff > 1_000_000:
			self._progress.advance(diff)
			self._last_pos = self._pos

	def read(self, size: int = -1) -> bytes:
		data = self._fileobj.read(size)
		self._update_progress(len(data))
		return data

	def __getattr__(self, name: str) -> Any:
		return getattr(self._fileobj, name)

	def __del__(self) -> None:
		if not self._progress:
			return
		self._progress.advance(self._filesize - self._last_pos)


class ProgressTarFile(tarfile.TarFile):
	def __init__(self, *args: Any, **kwargs: Any) -> None:
		self._progress = kwargs.pop("progress", None)
		if self._progress:
			assert isinstance(self._progress, ArchiveProgress)
		super().__init__(*args, **kwargs)

	def addfile(self, tarinfo: tarfile.TarInfo, fileobj: SupportsRead[bytes] | None = None) -> None:
		if fileobj and self._progress:
			fileobj = ProgressFileWrapper(filesize=tarinfo.size, fileobj=fileobj, progress=self._progress)
		return super().addfile(tarinfo, fileobj)


@lru_cache
def use_pigz() -> bool:
	opsi_conf = OpsiConfig(upgrade_config=False)
	if not opsi_conf.get("packages", "use_pigz"):
		return False
	try:
		# Depending on pigz version, version is written to stdout or stderr
		pigz_version = run_command(["pigz", "--version"]).get_output_text().replace("pigz", "").strip()
		if packaging.version.parse(pigz_version) < packaging.version.parse("2.2.3"):
			raise ValueError("pigz too old")
		return True
	except Exception as exc:
		logger.debug("pigz not available or too old: %s", exc)
		return False


def get_file_type(filename: str | Path) -> Literal["zstd", "gzip", "bzip2", "cpio", "tar"]:
	with open(filename, "rb") as file:
		head = file.read(262)
	if head[1:4] == b"\xb5\x2f\xfd":
		return "zstd"
	if head[:3] == b"\x1f\x8b\x08" or head[:8] == b"\x5c\x30\x33\x37\x5c\x32\x31\x33":
		return "gzip"
	if head[:3] == b"\x42\x5a\x68":
		return "bzip2"
	if head[:5] == b"\x30\x37\x30\x37\x30":
		return "cpio"
	if head[257:262] == b"\x75\x73\x74\x61\x72":
		return "tar"
	raise TypeError("get_file_type only accepts gzip, bzip2, zstd, cpio and tar files.")


def extract_command(archive: Path, file_pattern: str | None = None) -> str:
	# Look for cpio and tar in last or second last position (for compressed archives like .tar.gz)
	# It is assumed that the extract command gets data via stdin in an uncompressed state
	if archive.suffixes and ".cpio" in archive.suffixes[-2:]:
		cmd = CPIO_EXTRACT_COMMAND
	elif archive.suffixes and ".tar" in archive.suffixes[-2:]:
		cmd = TAR_EXTRACT_COMMAND
	else:
		file_type = get_file_type(archive)
		if file_type == "tar":
			cmd = TAR_EXTRACT_COMMAND
		elif file_type == "cpio":
			cmd = CPIO_EXTRACT_COMMAND
		else:
			raise TypeError(f"Archive to extract must be 'tar' or 'cpio', found: {file_type} for file '{archive}'")
	if file_pattern:
		cmd += f" '{file_pattern}'"
	return cmd


def decompress_command(archive: Path) -> str:
	try:
		archive_compression = ArchiveCompression.from_suffix(archive.suffix)
	except ValueError as exc:
		raise RuntimeError(f"Invalid compression of file '{archive}'") from exc

	if archive_compression == ArchiveCompression.GZIP:
		if use_pigz():
			return "pigz --stdout --quiet --decompress"
		return "gunzip --stdout --quiet --decompress"
	if archive_compression == ArchiveCompression.BZIP2:
		return "bunzip2 --stdout --quiet --decompress"
	if archive_compression == ArchiveCompression.ZSTD:
		if not shutil.which("zstdcat"):
			raise RuntimeError("Zstdcat not available.")
		return "zstd --stdout --quiet --decompress"

	raise RuntimeError(f"Invalid compression of file '{archive}'")


def extraction_filter(member: tarfile.TarInfo, dest_path: str) -> tarfile.TarInfo:
	"""
	Filter for the members of a tar archive that is extracted to `dest_path`.

	Rejects members that would be written outside of `dest_path`: absolute paths, paths with `..`
	and paths that lead through an already extracted symbolic link to the outside. Hard links to
	files outside of `dest_path` and device files and FIFOs are rejected, too.
	Symbolic links themselves are allowed, also with an absolute target or a target outside of
	`dest_path`, but nothing is ever written through them.
	The special mode bits (setuid, setgid, sticky) and the write permission of group and others are
	removed. The owner of the members is not set.

	Raises
	------
	tarfile.FilterError
		If a member is not allowed.
	"""
	member = tarfile.tar_filter(member, dest_path)
	if member.isdev():
		raise tarfile.SpecialFileError(member)
	if member.islnk():
		if os.path.isabs(member.linkname):
			raise tarfile.AbsoluteLinkError(member)
		dest_real_path = os.path.realpath(dest_path)
		target_path = os.path.realpath(os.path.join(dest_real_path, member.linkname))
		if os.path.commonpath([dest_real_path, target_path]) != dest_real_path:
			raise tarfile.LinkOutsideDestinationError(member, target_path)
	# The type stubs do not allow None, the runtime does (as tarfile.data_filter)
	return cast(Any, member).replace(uid=None, gid=None, uname=None, gname=None, deep=False)


def untar(tar: tarfile.TarFile, destination: Path, file_pattern: str | None = None) -> None:
	extracted_members = 0
	for member in tar:
		if file_pattern and not fnmatch.fnmatch(member.name, file_pattern):
			logger.debug("Member does not match file pattern %r: %r", file_pattern, member.name)
			continue
		logger.debug("Extracting member: %r", member.name)
		tar.extract(member, path=destination, filter=extraction_filter)
		extracted_members += 1

	if file_pattern and not extracted_members:
		raise FileNotFoundError(f"Did not find file pattern {file_pattern} in tar file")


# Warning: this is specific for linux!
def extract_archive_external(
	archive: Path, destination: Path, *, file_pattern: str | None = None, progress_listener: ArchiveProgressListener | None = None
) -> None:
	archive = archive.absolute()

	logger.info("Extracting archive %s to destination %s", archive, destination)
	destination.mkdir(parents=True, exist_ok=True)

	cmd = ""
	if archive.suffixes and archive.suffixes[-1] in (".zstd", ".gz", ".gzip", ".bz2", ".bzip2"):
		cmd = decompress_command(archive.absolute()) + " | "
	cmd += extract_command(archive.absolute(), file_pattern=file_pattern)

	chunk_size = 512 * 1024
	progress: ArchiveProgress | None = None
	if progress_listener:
		progress = ArchiveProgress(total=archive.stat().st_size)
		progress.register_progress_listener(progress_listener)

	with Process(script=cmd, interpreter="bash", working_dir=destination, close_stdin=False) as proc, open(archive, "rb") as file:
		while True:
			data = file.read(chunk_size)
			if data:
				proc.write_bytes(data)
				if progress:
					progress.advance(len(data))
			else:
				proc.write_bytes(data, close=True)
				break


def extract_archive_internal(
	archive: Path, destination: Path, *, file_pattern: str | None = None, progress_listener: ArchiveProgressListener | None = None
) -> None:
	archive = archive.absolute()

	logger.info("Extracting archive %s to destination %s", archive, destination)
	destination.mkdir(parents=True, exist_ok=True)

	file_type = get_file_type(archive)
	if archive.suffixes and ".cpio" in archive.suffixes[-2:] or file_type == "cpio":
		raise RuntimeError("Extracting cpio archives is not available on this platform.")

	filesize = archive.stat().st_size
	progress: ArchiveProgress | None = None
	if progress_listener:
		progress = ArchiveProgress(total=filesize)
		progress.register_progress_listener(progress_listener)

	is_zstd = archive.suffixes and archive.suffixes[-1] == ".zstd"
	with open(archive, "rb") as file:
		file = ProgressFileWrapper(filesize=filesize, fileobj=file, progress=progress)
		with zstandard.ZstdDecompressor().stream_reader(cast(Any, file)) if is_zstd else nullcontext(file) as fileobj:  # noqa: SIM117
			# compression can be None, gz, bz2 or xz
			with tarfile.open(fileobj=cast(Any, fileobj), mode="r:" if is_zstd else "r") as tar_object:
				untar(tar_object, destination, file_pattern)


def extract_archive(
	archive: Path, destination: Path, *, file_pattern: str | None = None, progress_listener: ArchiveProgressListener | None = None
) -> None:
	"""
	Extract the archive `archive` to `destination`.

	Tar archives are extracted with `extraction_filter`, so nothing is written outside of `destination`.
	Only cpio archives on Linux are extracted by the external command `cpio`.
	"""
	if is_linux():
		file_type = get_file_type(archive)
		if archive.suffixes and ".cpio" in archive.suffixes[-2:] or file_type == "cpio":
			return extract_archive_external(archive, destination, file_pattern=file_pattern, progress_listener=progress_listener)
	return extract_archive_internal(archive, destination, file_pattern=file_pattern, progress_listener=progress_listener)


def compress_command(archive: Path, compression: ArchiveCompression) -> str:
	if compression == ArchiveCompression.GZIP:
		if use_pigz():
			return f"pigz --rsyncable --quiet - > '{archive}'"
		return f"gzip --rsyncable --quiet - > '{archive}'"
	if compression == ArchiveCompression.BZIP2:
		return f"bzip2 --quiet - > '{archive}'"
	if compression == ArchiveCompression.ZSTD:
		zstd_version = "0"
		try:
			match = re.search(r"\sv([\d\.]+)", run_command(["zstd", "--version"]).get_stdout_text())
			if match:
				zstd_version = match.group(1)
		except ProcessError as exc:
			raise RuntimeError("Zstd not available.") from exc
		opts = f"-{ZSTD_COMPRESS_LEVEL}"
		if packaging.version.parse(zstd_version) >= packaging.version.parse("1.3.8"):
			# With version 1.3.8 zstd introduced --rsyncable mode.
			opts = f"{opts} --rsyncable"
		return f"zstd - {opts} -o '{archive}' 2> /dev/null"  # --no-progress is not available for deb9 zstd
	raise RuntimeError(f"Invalid compression '{compression}'")


@dataclass
class ArchiveFile:
	path: Path
	size: int
	archive_path: Path | PurePosixPath

	def __post_init__(self) -> None:
		if not self.path.is_absolute():
			self.path = self.path.absolute()
		self.archive_path = PurePosixPath(self.archive_path.as_posix())
		if not self.archive_path.is_absolute():
			self.archive_path = PurePosixPath("/") / self.archive_path


def get_archive_files(
	base_dir: Path, follow_symlinks: bool = False, exclude_dirs: list[str] | None = None, exclude_files: list[str] | None = None
) -> Generator[ArchiveFile]:
	"""
	Search files in base_dir and return a list of ArchiveFile objects.
	Links and empty directories are also included.

	:param base_dir: The base directory to search in.
	:param follow_symlinks: Follow symlinks?
	:param exclude_dirs: list of directory globs to exclude.
	:param exclude_files: list of file globs to exclude.
	"""
	if exclude_dirs is None:
		exclude_dirs = ["/.svn", "/.git"]
	if exclude_files is None:
		exclude_files = ["*~", "[Tt]humbs.db", ".[Dd][Ss]_[Ss]tore", ".gitkeep", ".gitignore"]

	for root, dirnames, filenames in os.walk(base_dir, followlinks=follow_symlinks, topdown=True):
		root_path = Path(root)
		if exclude_dirs:
			for dirname in list(dirnames):
				archive_path = Path("/") / (root_path / dirname).relative_to(base_dir)
				if any(archive_path.match(pat) for pat in exclude_dirs):
					logger.debug("Directory '%s' is excluded", archive_path)
					dirnames.remove(dirname)

		if not filenames and not dirnames:
			# Empty directory
			yield ArchiveFile(path=root_path, archive_path=root_path.relative_to(base_dir), size=0)
			continue
		if not follow_symlinks:
			for dirname in dirnames:
				abs_path = root_path / dirname
				archive_path = abs_path.relative_to(base_dir)
				if abs_path.is_symlink():
					if exclude_dirs and any(archive_path.match(pat) for pat in exclude_dirs):
						logger.debug("Symlink to directory '%s' is excluded", abs_path)
						continue
					yield ArchiveFile(path=abs_path, archive_path=archive_path, size=0)
		for filename in filenames:
			abs_path = root_path / filename
			archive_path = abs_path.relative_to(base_dir)
			if exclude_files and any(archive_path.match(pat) for pat in exclude_files):
				logger.debug("File '%s' is excluded", abs_path)
				continue
			size = 0 if abs_path.is_symlink() and not follow_symlinks else abs_path.stat().st_size
			yield ArchiveFile(path=abs_path, archive_path=archive_path, size=size)


# Warning: this is specific for linux!
def create_archive_external(
	archive: Path,
	files: list[ArchiveFile],
	*,
	compression: ArchiveCompression | None = None,
	dereference: bool = False,
	progress_listener: ArchiveProgressListener | None = None,
) -> None:
	if not is_linux():
		raise RuntimeError("External archiving is only available on linux")

	if not files:
		raise ValueError("No files to archive")

	archive = archive.absolute()
	logger.info("Creating archive '%s'", archive)

	base_dir = None
	for file in files:
		file_base_dir = Path(*(file.path.parts[: -1 * len(file.archive_path.parts) + 1]))
		if base_dir and base_dir != file_base_dir:
			raise ValueError(f"Files must be in the same base directory, found: {base_dir} and {file_base_dir}")
		base_dir = file_base_dir
	if not base_dir:
		raise ValueError("No files to archive")

	if compression == ArchiveCompression.BZIP2:
		logger.warning("Creating unsyncable package (no zsync or rsync support)")

	if archive.exists():
		archive.unlink()

	archive_file = "-" if compression else f"'{archive}'"
	cmd = (
		f"{TAR_CREATE_COMMAND} {archive_file} {'--dereference' if dereference else ''}"
		' --files-from=- --checkpoint=100 --checkpoint-action="echo=|%u|"'
	)
	if compression:
		cmd += f" | {compress_command(archive, compression)}"

	logger.trace("Files: %r", files)
	total_size = sum(f.size for f in files)
	logger.info("Adding %d files with a total size of %d", len(files), total_size)

	progress: ArchiveProgress | None = None
	if progress_listener:
		progress = ArchiveProgress(total=total_size)
		progress.register_progress_listener(progress_listener)

	checkpoint_re = re.compile(r"\|(\d+)\|")
	logger.debug("Executing %s at %s", cmd, base_dir)
	stderr_data = ""
	with Process(script=f"set -e\nset -o pipefail\n{cmd}", interpreter="bash", working_dir=base_dir, close_stdin=False) as proc:
		for file in files:
			file_str = str(file.archive_path).lstrip("/")
			logger.info("Adding file: '%s'", file_str)
			if "\n" in file_str:
				raise ValueError(f"Invalid filename '{file_str}'")
			proc.write_text(f"{file_str}\n")

		logger.debug("All filenames sent, closing stdin")
		proc.write_text("", close=True)

		while data := proc.read_stderr_text():
			stderr_data += data
			line = data.strip().split("\n")[-1]
			match = checkpoint_re.search(line)
			if not match:
				continue
			number = int(match.group(1))
			logger.trace("Read checkpoint number %d", number)
			if progress:
				progress.set_completed(number * 512 * 20)

	logger.debug("Process ended with exit code %r, output:\n%s", proc.exit_code, stderr_data)
	if progress:
		progress.set_completed(total_size)


def create_archive_internal(
	archive: Path,
	files: list[ArchiveFile],
	*,
	compression: ArchiveCompression | None = None,
	dereference: bool = False,
	progress_listener: ArchiveProgressListener | None = None,
) -> None:
	if not files:
		raise ValueError("No files to archive")

	archive = archive.absolute()
	logger.info("Creating archive '%s'", archive)

	if compression == ArchiveCompression.BZIP2:
		logger.warning("Creating unsyncable package (no zsync or rsync support)")

	if archive.exists():
		archive.unlink()
	mode = "w|"
	if compression == ArchiveCompression.BZIP2:
		mode = "w|bz2"
	elif compression == ArchiveCompression.GZIP:
		mode = "w|gz"

	logger.trace("Files: %r", files)
	total_size = sum(f.size for f in files)
	logger.info("Adding %d files with a total size of %d", len(files), total_size)

	progress: ArchiveProgress | None = None
	if progress_listener:
		progress = ArchiveProgress(total=total_size)
		progress.register_progress_listener(progress_listener)

	def set_tarinfo(tarinfo: tarfile.TarInfo) -> tarfile.TarInfo:
		tarinfo.uid = 65534
		tarinfo.uname = "nobody"
		tarinfo.gid = 65534
		tarinfo.gname = "nogroup"
		return tarinfo

	if compression == ArchiveCompression.ZSTD:
		compressor = zstandard.ZstdCompressor(level=ZSTD_COMPRESS_LEVEL)
		with open(archive, "wb") as archive_file:
			with compressor.stream_writer(archive_file) as zstd_writer:  # noqa: SIM117
				with ProgressTarFile.open(fileobj=zstd_writer, dereference=dereference, mode="w:") as tar_object:
					for file in files:
						tar_object.add(file.path, arcname=file.archive_path, filter=set_tarinfo)
						if progress:
							progress.advance(file.size)
			if progress:
				progress.set_completed(total_size)
		return

	with cast(Any, ProgressTarFile).open(name=str(archive), mode=mode, dereference=dereference, progress=progress) as tar_object:
		for file in files:
			tar_object.add(file.path, arcname=file.archive_path, filter=set_tarinfo)
			if progress:
				progress.advance(file.size)
		if progress:
			progress.set_completed(total_size)


def create_archive(
	archive: Path,
	files: list[ArchiveFile],
	*,
	compression: ArchiveCompression | str | None = None,
	dereference: bool = False,
	progress_listener: ArchiveProgressListener | None = None,
) -> None:
	compression = ArchiveCompression(compression) if compression else None
	if compression == ArchiveCompression.GZIP and is_linux() and use_pigz():
		return create_archive_external(
			archive, files, compression=compression, dereference=dereference, progress_listener=progress_listener
		)
	return create_archive_internal(archive, files, compression=compression, dereference=dereference, progress_listener=progress_listener)

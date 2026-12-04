# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

import getpass
import io
import os
import tarfile
import time
from unittest.mock import patch

try:
	import grp
except ModuleNotFoundError:  # not present for windows
	pass
import platform
import shutil
from pathlib import Path
from random import randbytes
from typing import Literal

import pytest
from hypothesis import assume, example, given, settings
from hypothesis.strategies import binary, from_regex, sampled_from

from opsi.archive._archive import (
	CPIO_EXTRACT_COMMAND,
	TAR_EXTRACT_COMMAND,
	ArchiveCompression,
	ArchiveFile,
	ArchiveProgress,
	ArchiveProgressListener,
	create_archive,
	create_archive_external,
	create_archive_internal,
	decompress_command,
	extract_archive_external,
	extract_archive_internal,
	extract_command,
	get_archive_files,
	use_pigz,
)
from opsi.process import run_command
from opsi.sync.zsync import SOURCE_REMOTE, create_zsync_file, get_patch_instructions, read_zsync_file
from opsi.system.file.temp import TempDir
from opsi.testing.helper import memory_usage_monitor, opsi_config

# File may not
# * contain slash/backslash path delimiters
FILENAME_REGEX = r"^[^/\\]{4,64}$"


class ProgressListener(ArchiveProgressListener):
	def __init__(self) -> None:
		self.percent_completed_vals: list[float] = []

	def progress_changed(self, progress: ArchiveProgress) -> None:
		# print(f"{progress.percent_completed:0.1f} %")
		self.percent_completed_vals.append(progress.percent_completed)


def make_source_files(path: Path) -> Path:
	source = path / "source"
	source.mkdir()
	(source / "test file with spaces").write_bytes(randbytes(100_000_000))
	(source / "#how^can°people`think,this´is'a good~idea#").write_bytes(randbytes(50_000_000))
	(source / "test'dir").mkdir()
	(source / "test'dir" / "testfileindir").write_bytes(randbytes(10_000_000))
	(source / "Empty Dir").mkdir()
	(source / "dir" / "in" / "dir").mkdir(parents=True)
	if platform.system().lower() != "windows":  # windows does not like ?, < and > characters
		(source / "test'dir" / 'test"file$in€dir<with>special?').write_bytes(randbytes(1000))
	(source / "some_dir").mkdir()
	os.symlink(source / "some_dir", source / "link_to_some_dir")
	(source / "some_file").write_bytes(randbytes(100))
	os.symlink(source / "some_file", source / "link_to_some_file")
	return source


def test_archive_compression_from_suffix() -> None:
	assert ArchiveCompression.from_suffix(".gz") == ArchiveCompression.GZIP
	assert ArchiveCompression.from_suffix(".gzip") == ArchiveCompression.GZIP
	assert ArchiveCompression.from_suffix(".zst") == ArchiveCompression.ZSTD
	assert ArchiveCompression.from_suffix(".zstd") == ArchiveCompression.ZSTD
	assert ArchiveCompression.from_suffix(".zstandard") == ArchiveCompression.ZSTD
	assert ArchiveCompression.from_suffix(".bz2") == ArchiveCompression.BZIP2
	assert ArchiveCompression.from_suffix(".bzip2") == ArchiveCompression.BZIP2
	assert ArchiveCompression.from_suffix("bzip2") == ArchiveCompression.BZIP2

	with pytest.raises(ValueError, match="Unknown file suffix '.unknown' for archive compression"):
		ArchiveCompression.from_suffix(".unknown")


def test_archive_compression_suffix() -> None:
	assert ArchiveCompression.GZIP.suffix == ".gz"
	assert ArchiveCompression.ZSTD.suffix == ".zstd"
	assert ArchiveCompression.BZIP2.suffix == ".bz2"


def test_archive_progress() -> None:
	listener = ProgressListener()
	assert listener.percent_completed_vals == []

	progress = ArchiveProgress(100)
	progress.set_completed(10)
	assert listener.percent_completed_vals == []

	time.sleep(ArchiveProgress._notification_interval + 0.1)
	progress.set_completed(15)
	assert listener.percent_completed_vals == []

	time.sleep(ArchiveProgress._notification_interval + 0.1)
	progress.register_progress_listener(listener)
	progress.set_completed(20)
	assert listener.percent_completed_vals == [20.0]

	time.sleep(ArchiveProgress._notification_interval + 0.1)
	progress.unregister_progress_listener(listener)
	progress.set_completed(50)
	assert listener.percent_completed_vals == [20.0]

	# Test notification interval
	time.sleep(ArchiveProgress._notification_interval + 0.1)
	progress.set_completed(0)
	listener.percent_completed_vals.clear()
	progress.register_progress_listener(listener)
	assert listener.percent_completed_vals == []

	progress.set_completed(0)
	for _ in range(10):
		time.sleep(0.1)
		progress.advance(1)
	progress.set_completed(100)

	assert listener.percent_completed_vals[0] == 0
	assert listener.percent_completed_vals[-1] == 100.0
	assert len(listener.percent_completed_vals) < 6


@pytest.mark.linux
def test_use_pigz() -> None:
	class MockProcess:
		def __init__(self, output: str) -> None:
			self._output = output

		def get_output_text(self) -> str:
			return self._output

	use_pigz.cache_clear()
	with opsi_config({"packages.use_pigz": False}):
		assert not use_pigz()

	use_pigz.cache_clear()
	with opsi_config({"packages.use_pigz": True}), patch("opsi.archive._archive.run_command", return_value=MockProcess("pigz 2.2.2")):
		assert not use_pigz()

	use_pigz.cache_clear()
	with opsi_config({"packages.use_pigz": True}), patch("opsi.archive._archive.run_command", return_value=MockProcess("pigz 2.2.3")):
		assert use_pigz()


@pytest.mark.parametrize(
	"archive_name, archive_type, expected_command",
	(
		("file.tar", "tar", TAR_EXTRACT_COMMAND),
		("file.cpio", "cpio", CPIO_EXTRACT_COMMAND),
		("file.tar.gz", "tar", TAR_EXTRACT_COMMAND),
		("file.tar.bz2", "tar", TAR_EXTRACT_COMMAND),
		("file.tar.zst", "tar", TAR_EXTRACT_COMMAND),
		("file.tar", "cpio", TAR_EXTRACT_COMMAND),
		("file.cpio", "tar", CPIO_EXTRACT_COMMAND),
		("file", "tar", TAR_EXTRACT_COMMAND),
		("file", "cpio", CPIO_EXTRACT_COMMAND),
		("file.gz", "gz", None),
		("file", "", None),
	),
)
@pytest.mark.linux
def test_extract_command(tmp_path: Path, archive_name: str, archive_type: str, expected_command: str | None) -> None:
	archive_file = tmp_path / archive_name
	archive_src = tmp_path / "archive_src"
	archive_src.mkdir()
	test_file = archive_src / "testfile"
	test_file.write_bytes(b"test")

	if archive_type == "tar":
		shutil.which("tar") or pytest.skip("tar not available")
		run_command(["tar", "cvf", str(archive_file), str(archive_src)])
	elif archive_type == "cpio":
		shutil.which("cpio") or pytest.skip("cpio not available")
		data = run_command(["cpio", "--create", "--format", "crc"], stdin=f"{test_file}\n").get_stdout_bytes()
		archive_file.write_bytes(data)
	elif archive_type == "gz":
		archive_file.write_bytes(b"\x1f\x8b\x08")
	else:
		archive_file.write_bytes(b"test")

	if expected_command:
		assert extract_command(archive_file, "opsi.*") == f"{expected_command} 'opsi.*'"
	else:
		with pytest.raises(TypeError):
			extract_command(archive_file)


@pytest.mark.linux
def test_decompress_command(tmp_path: Path) -> None:
	use_pigz.cache_clear()
	with opsi_config({"packages.use_pigz": False}):
		gz_file = tmp_path / "file.gz"
		assert decompress_command(gz_file) == "gunzip --stdout --quiet --decompress"

	use_pigz.cache_clear()
	with opsi_config({"packages.use_pigz": True}):
		gz_file = tmp_path / "file.gz"
		assert decompress_command(gz_file) == "pigz --stdout --quiet --decompress"

	for ext in (".zstd", ".zst"):
		zst_file = tmp_path / f"file{ext}"
		with patch("shutil.which", return_value=False), pytest.raises(RuntimeError, match="Zstdcat not available."):
			decompress_command(zst_file)
		with patch("shutil.which", return_value=True):
			assert decompress_command(zst_file) == "zstd --stdout --quiet --decompress"

	bz2_file = tmp_path / "file.bz2"
	assert decompress_command(bz2_file) == "bunzip2 --stdout --quiet --decompress"

	unknown_file = tmp_path / "file.unknown"
	with pytest.raises(RuntimeError, match=f"Invalid compression of file '{unknown_file}'"):
		decompress_command(unknown_file)


@pytest.mark.parametrize(
	"test_defect_link, follow_symlinks, test_excludes",
	(
		(False, True, False),
		(False, False, False),
		(True, True, False),
		(True, False, False),
		(False, False, True),
	),
)
def test_get_archive_files(tmp_path: Path, test_defect_link: bool, follow_symlinks: bool, test_excludes: bool) -> None:
	(tmp_path / "file1.dat").write_bytes(b"1234")
	(tmp_path / "file2.txt").write_bytes(b"12345678")
	(tmp_path / "Thumbs.db").touch()
	(tmp_path / ".git").mkdir()
	(tmp_path / ".git" / "index").touch()
	(tmp_path / "dir1").mkdir()
	(tmp_path / "dir1" / "thumbs.db").touch()
	(tmp_path / "dir2").mkdir()
	(tmp_path / "dir2" / "empty_dir").mkdir()
	(tmp_path / "dir2" / "file3.txt").touch()
	os.symlink(tmp_path / "dir1", tmp_path / "dir2" / "link_to_dir1")
	os.symlink(tmp_path / "file2.txt", tmp_path / "link_to_file2.txt")
	if test_defect_link:
		os.symlink(tmp_path / "non_existing_file", tmp_path / "link_to_non_existing_file")

	exclude_dirs = ["/.git"] if test_excludes else []
	exclude_files = ["[Tt]humbs.db", "*.txt"] if test_excludes else []
	if test_defect_link and follow_symlinks:
		with pytest.raises(FileNotFoundError):
			list(get_archive_files(tmp_path, follow_symlinks=follow_symlinks, exclude_dirs=exclude_dirs, exclude_files=exclude_files))
		return

	files = list(get_archive_files(tmp_path, follow_symlinks=follow_symlinks, exclude_dirs=exclude_dirs, exclude_files=exclude_files))

	assert (
		ArchiveFile(
			path=tmp_path / "file1.dat",
			size=4,
			archive_path=Path("file1.dat"),
		)
		in files
	)

	file = ArchiveFile(
		path=tmp_path / "file2.txt",
		size=8,
		archive_path=Path("file2.txt"),
	)
	if test_excludes:
		assert file not in files
	else:
		assert file in files

	file = ArchiveFile(
		path=tmp_path / "Thumbs.db",
		size=0,
		archive_path=Path("Thumbs.db"),
	)
	if test_excludes:
		assert file not in files
	else:
		assert file in files

	file = ArchiveFile(
		path=tmp_path / ".git/index",
		size=0,
		archive_path=Path(".git/index"),
	)
	if test_excludes:
		assert file not in files
	else:
		assert file in files

	file = ArchiveFile(
		path=tmp_path / "dir1/thumbs.db",
		size=0,
		archive_path=Path("dir1/thumbs.db"),
	)
	if test_excludes:
		assert file not in files
	else:
		assert file in files

	assert (
		ArchiveFile(
			path=tmp_path / "dir2/empty_dir",
			size=0,
			archive_path=Path("dir2/empty_dir"),
		)
		in files
	)

	file = ArchiveFile(
		path=tmp_path / "dir2/file3.txt",
		size=0,
		archive_path=Path("dir2/file3.txt"),
	)
	if test_excludes:
		assert file not in files
	else:
		assert file in files

	if follow_symlinks:
		file = ArchiveFile(
			path=tmp_path / "dir2/link_to_dir1/thumbs.db",
			size=0,
			archive_path=Path("dir2/link_to_dir1/thumbs.db"),
		)
		if test_excludes:
			assert file not in files
		else:
			assert file in files
	else:
		assert (
			ArchiveFile(
				path=tmp_path / "dir2/link_to_dir1",
				size=0,
				archive_path=Path("dir2/link_to_dir1"),
			)
			in files
		)

	file = ArchiveFile(
		path=tmp_path / "link_to_file2.txt",
		size=8 if follow_symlinks else 0,
		archive_path=Path("link_to_file2.txt"),
	)
	if test_excludes:
		assert file not in files
	else:
		assert file in files

	if test_defect_link:
		assert (
			ArchiveFile(
				path=tmp_path / "link_to_non_existing_file",
				size=0,
				archive_path=Path("link_to_non_existing_file"),
			)
			in files
		)


# Cannot use function scoped fixtures with hypothesis
@pytest.mark.linux
@settings(deadline=10_000)
@example(filename="\n\n\n\n", data=b"", internal=True, compression=ArchiveCompression.ZSTD)
@example(filename="..\n\n", data=b"", internal=True, compression=ArchiveCompression.ZSTD)
@given(
	from_regex(FILENAME_REGEX),
	binary(max_size=4096),
	sampled_from((True, False)),
	sampled_from((ArchiveCompression.ZSTD, ArchiveCompression.BZIP2, ArchiveCompression.GZIP)),
)
def test_archive_hypothesis(filename: str, data: bytes, internal: bool, compression: ArchiveCompression) -> None:
	with TempDir() as tmp_path:
		filename = filename.replace("\x00", "").replace("\n", "")
		filename = filename.removeprefix("-")
		# After normalization the name must not resolve to the source directory or its parent
		assume(filename not in ("", ".", ".."))
		source = tmp_path / "source"
		source.mkdir()
		file_path = source / filename
		file_path.write_bytes(data)
		archive = tmp_path / f"archive.tar{compression.suffix}"
		create_archive = create_archive_internal if internal else create_archive_external
		files = list(get_archive_files(source))
		if filename.endswith("~"):
			assert not files
		else:
			create_archive(archive, files, compression=compression)
			destination = tmp_path / "destination"
			extract_archive = extract_archive_internal if internal else extract_archive_external
			extract_archive(archive, destination)
			src_contents = [file.relative_to(source) for file in source.rglob("*")]
			dst_contents = [file.relative_to(destination) for file in destination.rglob("*")]
			src_contents.sort()
			dst_contents.sort()
			# print("src:", src_contents)
			# print("dst:", dst_contents)
			assert dst_contents == src_contents


@pytest.mark.linux
@pytest.mark.parametrize(
	"compression, dereference",
	(
		(ArchiveCompression.ZSTD, False),
		(ArchiveCompression.ZSTD, True),
		(ArchiveCompression.BZIP2, False),
		(ArchiveCompression.GZIP, False),
	),
)
def test_archive_external(tmp_path: Path, compression: ArchiveCompression, dereference: bool) -> None:
	source = make_source_files(tmp_path)
	with memory_usage_monitor(interval=0.01) as mem_monitor:
		try:
			# Setting group ownership of source to adm group
			shutil.chown(source, None, "adm")
		except PermissionError:
			pass

		archive = tmp_path / f"archive.tar{compression.suffix}"
		progress_listener = ProgressListener()

		files = list(get_archive_files(source, follow_symlinks=dereference))
		create_archive_external(archive, files, compression=compression, dereference=dereference, progress_listener=progress_listener)

		assert progress_listener.percent_completed_vals[-1] == 100
		for idx, val in enumerate(progress_listener.percent_completed_vals):
			if idx + 1 < len(progress_listener.percent_completed_vals):
				assert val <= progress_listener.percent_completed_vals[idx + 1]

		# Ownership of archive should be current user group
		assert archive.stat().st_gid == grp.getgrnam(getpass.getuser()).gr_gid

		try:
			# Setting group ownership of source to adm group
			shutil.chown(archive, None, "adm")
		except PermissionError:
			pass

		destination = tmp_path / "destination"
		progress_listener = ProgressListener()

		extract_archive_external(archive, destination, progress_listener=progress_listener)

		assert progress_listener.percent_completed_vals[-1] == 100
		for idx, val in enumerate(progress_listener.percent_completed_vals):
			if idx + 1 < len(progress_listener.percent_completed_vals):
				assert val <= progress_listener.percent_completed_vals[idx + 1]

		# Ownership of archive should be current user group
		assert destination.stat().st_gid == grp.getgrnam(getpass.getuser()).gr_gid

		for file in source.rglob("*"):
			destination_file = destination / file.relative_to(source)
			assert destination_file.exists()
			if dereference:
				assert not destination_file.is_symlink()
			else:
				assert file.is_symlink() == destination_file.is_symlink()

		mem_monitor.stop()
		mem_monitor.print_stats()
		assert mem_monitor.max_increase_rss < 20_000_000


@pytest.mark.parametrize(
	"compression, dereference",
	(
		(ArchiveCompression.ZSTD, False),
		(ArchiveCompression.ZSTD, True),
		(ArchiveCompression.BZIP2, False),
		(ArchiveCompression.GZIP, False),
	),
)
def test_archive_internal(tmp_path: Path, compression: ArchiveCompression, dereference: bool) -> None:
	source = make_source_files(tmp_path)
	with memory_usage_monitor(interval=0.01) as mem_monitor:
		archive = tmp_path / f"archive.tar{compression.suffix}"
		progress_listener = ProgressListener()

		files = list(get_archive_files(source, follow_symlinks=dereference))
		create_archive_internal(archive, files, compression=compression, dereference=dereference, progress_listener=progress_listener)

		assert progress_listener.percent_completed_vals[-1] == 100
		for idx, val in enumerate(progress_listener.percent_completed_vals):
			if idx + 1 < len(progress_listener.percent_completed_vals):
				assert val <= progress_listener.percent_completed_vals[idx + 1]

		destination = tmp_path / "destination"
		progress_listener = ProgressListener()

		extract_archive_internal(archive, destination, progress_listener=progress_listener)

		assert progress_listener.percent_completed_vals[-1] == 100
		for idx, val in enumerate(progress_listener.percent_completed_vals):
			if idx + 1 < len(progress_listener.percent_completed_vals):
				assert val <= progress_listener.percent_completed_vals[idx + 1]

		for file in source.rglob("*"):
			destination_file = destination / file.relative_to(source)
			assert destination_file.exists()
			if dereference:
				assert not destination_file.is_symlink()
			else:
				assert file.is_symlink() == destination_file.is_symlink()

		mem_monitor.stop()
		mem_monitor.print_stats()
		assert mem_monitor.max_increase_rss < 20_000_000


@pytest.mark.linux
@pytest.mark.parametrize(
	"mode, compression, expect_min_percent_same",
	(
		# external
		("external", None, 85),
		("external", ArchiveCompression.ZSTD, 85),
		("external", ArchiveCompression.BZIP2, 0),
		("external", ArchiveCompression.GZIP, 72),
		# internal
		("internal", None, 85),
		("internal", ArchiveCompression.ZSTD, 85),
		("internal", ArchiveCompression.BZIP2, 0),
		("internal", ArchiveCompression.GZIP, 55),
		# auto
		("auto", None, 85),
		("auto", ArchiveCompression.ZSTD, 85),
		("auto", ArchiveCompression.BZIP2, 0),
		("auto", ArchiveCompression.GZIP, 74),
	),
)
def test_syncable(
	tmp_path: Path, mode: Literal["external", "internal"], compression: ArchiveCompression, expect_min_percent_same: float
) -> None:
	create_archive_func = create_archive
	if mode == "external":
		create_archive_func = create_archive_external
	elif mode == "internal":
		create_archive_func = create_archive_internal

	source = tmp_path / "source"
	source.mkdir()

	(source / "file1.dat").write_bytes(randbytes(100_000))
	(source / "file2.dat").write_bytes(randbytes(10_000))
	archive_old = tmp_path / f"archive-old.tar.{compression}"
	create_archive_func(archive_old, list(get_archive_files(source)), compression=compression)

	# Keep file1.dat, change file2.dat
	(source / "file2.dat").write_bytes(randbytes(10_000))
	archive_new = tmp_path / f"archive-new.tar.{compression}"
	zsync_new = tmp_path / f"archive-new.tar.{compression}.zsync"
	create_archive_func(archive_new, list(get_archive_files(source)), compression=compression)
	create_zsync_file(archive_new, zsync_new)

	zsync_info = read_zsync_file(zsync_new)
	instructions = get_patch_instructions(zsync_info, archive_old)

	same_bytes = sum([i.size for i in instructions if i.source != SOURCE_REMOTE])
	percent_same = same_bytes * 100 / zsync_info.length

	print(mode, compression, expect_min_percent_same, percent_same)

	assert percent_same >= expect_min_percent_same


def _tar_member(
	name: str, *, type: bytes = tarfile.REGTYPE, linkname: str = "", mode: int = 0o644, content: bytes = b""
) -> tuple[tarfile.TarInfo, bytes]:
	info = tarfile.TarInfo(name=name)
	info.type = type
	info.linkname = linkname
	info.mode = mode
	info.size = len(content) if type == tarfile.REGTYPE else 0
	return info, content


def _extract_tar(tmp_path: Path, members: list[tuple[tarfile.TarInfo, bytes]]) -> Path:
	archive = tmp_path / "archive.tar"
	with tarfile.open(archive, "w") as tar:
		for info, content in members:
			tar.addfile(info, io.BytesIO(content) if info.isreg() else None)
	destination = tmp_path / "destination"
	extract_archive_internal(archive, destination)
	return destination


@pytest.mark.linux
def test_extract_archive_allows_symbolic_links_with_any_target(tmp_path: Path) -> None:
	destination = _extract_tar(
		tmp_path,
		[
			_tar_member("dir", type=tarfile.DIRTYPE, mode=0o755),
			_tar_member("dir/file.txt", content=b"content"),
			_tar_member("relative_link", type=tarfile.SYMTYPE, linkname="dir/file.txt"),
			_tar_member("absolute_link", type=tarfile.SYMTYPE, linkname="/etc"),
			_tar_member("outside_link", type=tarfile.SYMTYPE, linkname="../outside"),
		],
	)

	assert (destination / "dir" / "file.txt").read_bytes() == b"content"
	assert os.readlink(destination / "relative_link") == "dir/file.txt"
	assert os.readlink(destination / "absolute_link") == "/etc"
	assert os.readlink(destination / "outside_link") == "../outside"


@pytest.mark.linux
def test_extract_archive_removes_special_mode_bits_and_write_permission_of_group_and_others(tmp_path: Path) -> None:
	destination = _extract_tar(tmp_path, [_tar_member("setuid", mode=0o4777), _tar_member("writable", mode=0o666)])

	assert (destination / "setuid").stat().st_mode & 0o7777 == 0o755
	assert (destination / "writable").stat().st_mode & 0o7777 == 0o644


@pytest.mark.linux
@pytest.mark.parametrize(
	"members",
	[
		[_tar_member("../evil.txt", content=b"evil")],
		[_tar_member("dir/../../evil.txt", content=b"evil")],
		[_tar_member("hardlink", type=tarfile.LNKTYPE, linkname="/etc/passwd")],
		[_tar_member("hardlink", type=tarfile.LNKTYPE, linkname="../outside/file")],
		[_tar_member("device", type=tarfile.CHRTYPE)],
		[_tar_member("fifo", type=tarfile.FIFOTYPE)],
	],
	ids=["parent-path", "nested-parent-path", "absolute-hardlink", "outside-hardlink", "device", "fifo"],
)
def test_extract_archive_rejects_members_that_lead_out_of_the_destination(
	tmp_path: Path, members: list[tuple[tarfile.TarInfo, bytes]]
) -> None:
	with pytest.raises(tarfile.FilterError):
		_extract_tar(tmp_path, members)

	assert not (tmp_path / "evil.txt").exists()


@pytest.mark.linux
@pytest.mark.parametrize("target", ["absolute", "relative"])
def test_extract_archive_rejects_writing_through_a_symbolic_link(tmp_path: Path, target: str) -> None:
	outside = tmp_path / "outside"
	outside.mkdir()
	linkname = str(outside) if target == "absolute" else "../outside"

	with pytest.raises(tarfile.FilterError):
		_extract_tar(
			tmp_path,
			[_tar_member("link", type=tarfile.SYMTYPE, linkname=linkname), _tar_member("link/evil.txt", content=b"evil")],
		)

	assert not (outside / "evil.txt").exists()

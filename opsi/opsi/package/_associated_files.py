# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

from __future__ import annotations

import enum
import os
import re
import stat
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from pyzsync import create_zsync_file

from opsi.crypt.hash import FileHashAlgorithm, hash_file
from opsi.logging import get_logger
from opsi.util.pattern import MappedStrEnum

logger = get_logger("opsi")

# Same limit as path resolution in the Linux kernel
BOOT_ALIAS_MAX_LINK_EXPANSIONS = 40


class PackageContentFileEntryType(MappedStrEnum):
	DIRECTORY = "directory"
	FILE = "file"
	SYMLINK = "symlink"

	_NAME = enum.nonmember("package content file entry type")
	_ALIASES = enum.nonmember({"d": "directory", "f": "file", "l": "symlink"})

	@property
	def file_value(self) -> str:
		return {"directory": "d", "file": "f", "symlink": "l"}[self.value]


@dataclass
class PackageContentFileEntry:
	type: PackageContentFileEntryType
	filename: str
	size: int = 0
	target: str | None = None
	md5sum: str | None = None
	blake3sum: str | None = None


def _resolve_boot_alias(base_dir: Path, alias: Path) -> Path:
	"""Resolve a Boot symlink without stepping outside the product tree."""
	current = base_dir
	mode = stat.S_IFDIR
	pending: list[str | Path] = list(reversed(alias.relative_to(base_dir).parts))
	active_links: set[Path] = set()
	expansions = 0
	while pending:
		part = pending.pop()
		if isinstance(part, Path):
			active_links.remove(part)
			continue
		if not stat.S_ISDIR(mode):
			raise ValueError(f"Broken symlink target: '{current}' is not a directory")
		if part in ("", "."):
			continue
		if part == "..":
			if current == base_dir:
				raise ValueError("Symlink target leaves the Boot product tree")
			current = current.parent
			continue

		candidate = current / part
		try:
			candidate_mode = candidate.lstat().st_mode
		except (FileNotFoundError, NotADirectoryError) as err:
			raise ValueError(f"Broken symlink target: '{candidate}'") from err
		if not stat.S_ISLNK(candidate_mode):
			current, mode = candidate, candidate_mode
			continue

		if candidate in active_links:
			raise ValueError(f"Cyclic symlink through '{candidate}'")
		# Nested directory links can otherwise multiply the work without forming a cycle.
		expansions += 1
		if expansions > BOOT_ALIAS_MAX_LINK_EXPANSIONS:
			raise ValueError(f"Too many levels of symbolic links: more than {BOOT_ALIAS_MAX_LINK_EXPANSIONS} at '{candidate}'")
		target = os.readlink(candidate)
		if Path(target).anchor:
			raise ValueError(f"Symlink '{candidate}' has an absolute or anchored target: {target!r}")
		if os.altsep:
			target = target.replace(os.altsep, os.sep)
		# Keep dot and trailing separator components, and track each link only while expanding its target.
		active_links.add(candidate)
		pending.append(candidate)
		pending.extend(reversed(target.split(os.sep)))

	if stat.S_ISDIR(mode):
		raise ValueError(f"Symlink target is a directory: '{current}'")
	if not stat.S_ISREG(mode):
		raise ValueError(f"Symlink target is not a regular file: '{current}'")
	return current


def create_package_content_file(
	base_dir: Path, *, links_as_links: bool = True, hash_algorithm: FileHashAlgorithm | str = FileHashAlgorithm.MD5
) -> Path:
	"""
	Write a headerless package content list.

	Parameters
	----------
	base_dir : Path
		Directory to list and write the content file into.
	links_as_links : bool, optional
		In MD5 mode, list symlinks as links instead of following them.
	hash_algorithm : FileHashAlgorithm or str, optional
		Algorithm used for file entries, defaulting to MD5. BLAKE3 mode
		requires a complete listing and includes only internal relative symlinks
		to regular files, listed as files under their alias paths.

	Returns
	-------
	Path
		Path to the generated content file.
	"""
	hash_algorithm = FileHashAlgorithm(hash_algorithm)
	strict = hash_algorithm == FileHashAlgorithm.BLAKE3

	def raise_walk_error(error: OSError) -> None:
		"""Propagate a traversal error instead of skipping a directory."""
		raise error

	def walk_strict() -> Iterator[Path]:
		"""Yield all paths without suppressing directory traversal errors."""
		for root, directories, files in base_dir.walk(on_error=raise_walk_error):
			for name in (*directories, *files):
				yield root / name

	def handle_directory(path: Path) -> PackageContentFileEntry:
		"""Build a directory entry."""
		logger.trace("Processing '%s' as directory", path)
		return PackageContentFileEntry(type=PackageContentFileEntryType.DIRECTORY, filename=path.relative_to(base_dir).as_posix())

	hashed_files: dict[Path, tuple[int, str]] = {}

	def handle_file(path: Path, source: Path | None = None) -> PackageContentFileEntry:
		"""Build an entry containing the file's size and selected digest."""
		logger.trace("Processing '%s' as file", path)
		source = source if source is not None else path
		if source in hashed_files:
			size, digest = hashed_files[source]
		else:
			size = source.stat().st_size
			digest = hash_file(source, algorithm=hash_algorithm)
			if strict:
				# Aliases resolve to the path of their target, so each target is read only once.
				hashed_files[source] = (size, digest)
		return PackageContentFileEntry(
			type=PackageContentFileEntryType.FILE,
			filename=path.relative_to(base_dir).as_posix(),
			size=size,
			md5sum=digest if hash_algorithm == FileHashAlgorithm.MD5 else None,
			blake3sum=digest if hash_algorithm == FileHashAlgorithm.BLAKE3 else None,
		)

	def handle_symlink(path: Path) -> PackageContentFileEntry:
		"""Build a symlink entry using the legacy target notation."""
		logger.trace("Processing '%s' as symlink", path)
		target = path.resolve()
		if target.is_relative_to(base_dir):
			target_str = target.relative_to(base_dir).as_posix()
		else:
			target_str = "/" + target.relative_to(base_dir.parent).as_posix()
		return PackageContentFileEntry(
			type=PackageContentFileEntryType.SYMLINK, filename=path.relative_to(base_dir).as_posix(), target=target_str
		)

	package_content_file = base_dir / f"{base_dir.name}.files"
	package_content_file.unlink(missing_ok=True)
	logger.info("Creating package content file %s", package_content_file)
	lines = []

	try:
		paths = walk_strict() if strict else base_dir.rglob("*", recurse_symlinks=not links_as_links)
		for path in paths:
			try:
				if strict:
					# The reader splits entries at line breaks and treats a backslash before the closing quote as an escape.
					name = path.relative_to(base_dir).as_posix()
					if name.endswith("\\") or "\n" in name or "\r" in name:
						raise ValueError("Path cannot be represented in a content list: line break or trailing backslash")
					mode = path.lstat().st_mode
					if stat.S_ISDIR(mode):
						entry = handle_directory(path)
					elif stat.S_ISREG(mode):
						entry = handle_file(path)
					elif stat.S_ISLNK(mode):
						entry = handle_file(path, source=_resolve_boot_alias(base_dir, path))
					else:
						raise ValueError("Expected a regular file or directory")
				elif path.is_symlink() and links_as_links:
					entry = handle_symlink(path)
				elif path.is_dir():
					entry = handle_directory(path)
				else:
					entry = handle_file(path)

				additional = ""
				if entry.target:
					additional = f" '{entry.target.replace("'", "\\'")}'"
				elif digest := entry.md5sum or entry.blake3sum:
					additional = f" {digest}"

				lines.append(f"{entry.type.file_value} '{entry.filename.replace("'", "\\'")}' {entry.size}{additional}")
			except Exception as err:
				if strict:
					raise RuntimeError(f"Failed to list '{path}': {err}") from err
				logger.warning(err, exc_info=True)

		lines.sort()
		package_content_file.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="")

	except Exception as err:
		logger.error("Failed to create package content file", exc_info=True)
		raise RuntimeError(f"Failed to create package content file of directory '{base_dir}': {err}") from err
	return package_content_file


def parse_package_content_file(
	file: Path, *, hash_algorithm: FileHashAlgorithm | str = FileHashAlgorithm.MD5
) -> list[PackageContentFileEntry]:
	"""
	Parse a package content file into structured entries.

	Parameters
	----------
	file : Path
		The package content file to parse.
	hash_algorithm : FileHashAlgorithm or str, optional
		Algorithm expected for file entries. MD5 mode preserves legacy parsing.
		BLAKE3 mode accepts only what the BLAKE3 writer emits: directory and file
		entries with unique relative paths without empty, `.` or `..` components,
		unsigned decimal sizes and a lowercase 256-bit hexadecimal digest in each file entry.

	Returns
	-------
	list[PackageContentFileEntry]
		The parsed package content entries in file order.

	Raises
	------
	ValueError
		If an entry is malformed or, in BLAKE3 mode, outside the accepted format.
	"""
	hash_algorithm = FileHashAlgorithm(hash_algorithm)
	strict = hash_algorithm == FileHashAlgorithm.BLAKE3

	def split_quoted_value(value: str) -> tuple[str, str]:
		"""Split a quoted package content value from the remaining line content."""

		if not value.startswith("'"):
			raise ValueError(f"Invalid quoted value in package content file '{file}': {value!r}")

		quote_end = value.find("'", 1)
		while quote_end != -1 and value[quote_end - 1] == "\\":
			quote_end = value.find("'", quote_end + 1)
		if quote_end == -1:
			raise ValueError(f"Invalid quoted value in package content file '{file}': {value!r}")

		next_index = quote_end + 1
		if next_index == len(value):
			remaining = ""
		elif value[next_index] == " ":
			remaining = value[next_index + 1 :]
		else:
			raise ValueError(f"Invalid quoted value in package content file '{file}': {value!r}")

		return value[1:quote_end].replace("\\'", "'"), remaining

	entries = []
	filenames: set[str] = set()
	with file.open("r", encoding="utf-8") as file_handle:
		for line in file_handle:
			stripped_line = line.strip()
			if not stripped_line:
				continue

			try:
				entry_type_str, remaining = stripped_line.split(None, 1)
			except ValueError:
				if strict:
					raise ValueError(f"Invalid entry in package content file '{file}': {stripped_line!r}") from None
				logger.warning("Skipping invalid line in package content file '%s': %s", file, stripped_line)
				continue

			if strict and entry_type_str not in ("d", "f"):
				raise ValueError(f"Entry type {entry_type_str!r} is not allowed in BLAKE3 package content file '{file}'")

			try:
				entry_type = PackageContentFileEntryType(entry_type_str)
			except ValueError:
				logger.warning("Unknown entry type '%s' in package content file '%s'", entry_type_str, file)
				continue

			filename, remaining = split_quoted_value(remaining)
			size_value, separator, additional = remaining.partition(" ")
			if not size_value:
				raise ValueError(f"Invalid entry in package content file '{file}': {stripped_line!r}")

			if strict:
				# Only canonical relative paths are safe for a consumer to join below its own root.
				if any(part in ("", ".", "..") for part in filename.split("/")):
					raise ValueError(f"Invalid path in package content file '{file}': {filename!r}")
				if filename in filenames:
					raise ValueError(f"Duplicate path in package content file '{file}': {filename!r}")
				filenames.add(filename)
				if not re.fullmatch(r"[0-9]+", size_value):
					raise ValueError(f"Invalid size in package content file '{file}' for '{filename}': {size_value!r}")
				if entry_type == PackageContentFileEntryType.DIRECTORY and additional:
					raise ValueError(f"Invalid directory entry in package content file '{file}': {stripped_line!r}")

			size = int(size_value)
			additional = additional if separator else ""
			target = None
			md5 = None
			blake3 = None

			if entry_type == PackageContentFileEntryType.FILE:
				if strict:
					if not re.fullmatch(r"[0-9a-f]{64}", additional):
						raise ValueError(f"Invalid BLAKE3 digest in package content file '{file}' for '{filename}': {additional!r}")
					blake3 = additional
				else:
					md5 = additional
			elif entry_type == PackageContentFileEntryType.SYMLINK:
				target, remaining = split_quoted_value(additional)
				if remaining:
					raise ValueError(f"Invalid symlink target in package content file '{file}': {stripped_line!r}")

			entries.append(
				PackageContentFileEntry(
					type=entry_type,
					filename=filename,
					size=size,
					target=target,
					md5sum=md5,
					blake3sum=blake3,
				)
			)

	return entries


def create_package_md5_file(
	package_path: Path, filename: Path | None = None, progress_callback: Callable[[int, int], None] | None = None
) -> Path:
	if not filename:
		filename = Path(f"{package_path}.md5")
	file_hash = hash_file(package_path, algorithm="md5", progress_callback=progress_callback)
	filename.write_text(file_hash, encoding="utf-8", newline="")
	return filename


def create_package_zsync_file(
	package_path: Path, filename: Path | None = None, progress_callback: Callable[[int, int], None] | None = None
) -> Path:
	if not filename:
		filename = Path(f"{package_path}.zsync")
	create_zsync_file(file=package_path, zsync_file=filename, legacy_mode=True, progress_callback=progress_callback)
	return filename

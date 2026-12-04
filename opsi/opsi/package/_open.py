# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
Open a package for the installation on a server: verify it and unpack exactly the verified data.
"""

from __future__ import annotations

import shutil
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from opsi.archive import extract_archive
from opsi.logging import get_logger
from opsi.opsi.package._package import OpsiPackage
from opsi.opsi.package._signing import PackageVerificationResult, _verify_package
from opsi.system.file.temp import TempDir

if TYPE_CHECKING:
	from collections.abc import Generator

	from opsi.archive import ArchiveProgressListener
	from opsi.crypt.signing._trust import SigningVerifyMode, TrustStore

logger = get_logger("opsi.opsi.package")


class PackageVerificationError(Exception):
	"""The signature of a package is not valid and the mode is `enforce`."""

	def __init__(self, result: PackageVerificationResult) -> None:
		super().__init__(f"Package signature verification failed: {result.reason}")
		self.result = result


@dataclass(slots=True)
class OpenedPackage:
	"""
	A package whose archives are in a private directory, see `open_package_archive`.

	Attributes
	----------
	opsi_package : OpsiPackage
		The package with the metadata of the archive OPSI.
	verification : PackageVerificationResult | None
		The result of the verification. `None` if the package was not verified (no trust store or mode "off").
	"""

	opsi_package: OpsiPackage
	verification: PackageVerificationResult | None
	_directory: Path

	def extract(
		self,
		destination: Path,
		*,
		new_product_id: str | None = None,
		custom_separated: bool = False,
		progress_listener: ArchiveProgressListener | None = None,
	) -> None:
		"""Unpack the archives of the package to `destination`. The parameters are the same as in `OpsiPackage.extract_package_archive`."""
		self.opsi_package.extract_package_archives(
			self._directory,
			destination,
			new_product_id=new_product_id,
			custom_separated=custom_separated,
			progress_listener=progress_listener,
		)


def _clear_directory(directory: Path) -> None:
	for path in directory.iterdir():
		if path.is_dir() and not path.is_symlink():
			shutil.rmtree(path)
		else:
			path.unlink()


@contextmanager
def open_package_archive(
	package_archive: Path, trust_store: TrustStore | None = None, *, temp_dir: Path | None = None
) -> Generator[OpenedPackage]:
	"""
	Open a package: verify its signature and unpack exactly the verified data.

	The outer package archive is written once to a private temporary directory. Every top-level archive is hashed
	while it is written, so the data that is checked is the data that is unpacked later and nothing can change
	between the check and the unpacking. The directory is removed when the context ends.

	The mode of the trust store decides what happens with an invalid signature or a package without signature:

	- `enforce`: `PackageVerificationError` is raised before anything of the package is unpacked.
	- `warn`: a warning is logged and the package is opened.
	- `off`, or no trust store: the package is not verified.

	Parameters
	----------
	package_archive : Path
		The package file.
	trust_store : TrustStore, optional
		Trust anchors, revocation list and mode.
	temp_dir : Path, optional
		The directory for the temporary files.

	Raises
	------
	PackageVerificationError
		If the signature is not valid and the mode is `enforce`.
	"""
	mode: SigningVerifyMode = trust_store.mode if trust_store else "off"
	with TempDir(base_dir=temp_dir) as temp_path:
		directory = Path(temp_path)
		verification: PackageVerificationResult | None = None
		opsi_package: OpsiPackage | None = None
		if trust_store and mode != "off":
			verification, opsi_package = _verify_package(package_archive, trust_store, directory, extract_all=True, temp_dir=temp_dir)
			if verification.valid:
				if verification.signed_by:
					logger.notice("Package '%s' has a valid signature from '%s'", package_archive, verification.signed_by)
			else:
				if mode == "enforce":
					raise PackageVerificationError(verification)
				logger.warning("Package signature verification failed for '%s': %s", package_archive, verification.reason)
				# The files of the failed verification are not complete
				_clear_directory(directory)
		if opsi_package is None:
			extract_archive(package_archive, directory)
			opsi_package = OpsiPackage(temp_dir=temp_dir)
			opsi_package.from_extracted_package(directory)
		yield OpenedPackage(opsi_package=opsi_package, verification=verification, _directory=directory)

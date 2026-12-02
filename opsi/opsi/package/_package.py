# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

import io
import json
import tarfile
import time
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, cast

import tomlkit
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePrivateKey

from opsi.archive import (
	ArchiveCompression,
	ArchiveFile,
	ArchiveProgress,
	ArchiveProgressListener,
	create_archive,
	extract_archive,
	get_archive_files,
)
from opsi.crypt.hash import FileHashAlgorithm, hash_fileobj
from opsi.crypt.ssl import REQUIRED_CURVE, SIGNATURE_HASH_ALGORITHM
from opsi.logging import get_logger
from opsi.opsi.package._control_file_handling import (
	create_package_dependencies,
	create_product,
	create_product_dependencies,
	create_product_properties,
	dictify_product,
	dictify_product_dependencies,
	dictify_product_properties,
)
from opsi.opsi.package._icon import (
	PRODUCT_ICON_FILE_NAME,
	ProductIconError,
	create_product_icon,
	find_unknown_icon_files,
	get_png_info,
	read_icon_file,
)
from opsi.opsi.package._legacy_control_file import LegacyControlFile
from opsi.opsi.service.model.object import NetbootProduct, Product, ProductDependency, ProductIcon, ProductProperty
from opsi.serialization import json_encode
from opsi.system.file.temp import TempDir
from opsi.util.version import compare_versions

# OTW16 package signing (opsi.opsi.package.signing): the hash/size manifest signed as
# OPSI_SIGNATURE.json, see OpsiPackage.build_signature_data()/sign_package_archive().
SIGNATURE_SCHEMA_VERSION = 1
SIGNATURE_DATA_TYPE_OPSI_PACKAGE = "opsi-package"
OPSI_SIGNATURE_FILENAME = "OPSI_SIGNATURE.json"
# Wire-format value stored in OPSI_SIGNATURE.json's hash_algorithm field - deliberately its
# own constant, not FileHashAlgorithm.BLAKE3.value ("blake3"): the signed wire format's casing
# must stay fixed regardless of that enum's own representation.
ARCHIVE_HASH_ALGORITHM_NAME = "BLAKE3"
# Anti-DoS limits (whitepaper calls its own example numbers "illustrative, to be fixed at
# implementation time" - these are a reasonable concrete choice, not a guess at their final values).
MAX_SIGNATURE_FILE_SIZE = 1024 * 1024  # 1 MiB
MAX_SIGNATURE_ARCHIVE_ENTRIES = 1000


@dataclass(slots=True, kw_only=True)
class ArchiveEntry:
	name: str
	size: int
	hash: str
	hash_algorithm: str = ARCHIVE_HASH_ALGORITHM_NAME

	def to_dict(self) -> dict:
		return {"name": self.name, "size": self.size, "hash": self.hash, "hash_algorithm": self.hash_algorithm}


@dataclass(slots=True, kw_only=True)
class SignatureData:
	schema_version: int = SIGNATURE_SCHEMA_VERSION
	type: str = SIGNATURE_DATA_TYPE_OPSI_PACKAGE
	package: dict[str, str]
	archives: list[ArchiveEntry]
	creation_date: str = field(default_factory=lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))

	def to_dict(self) -> dict:
		return {
			"schema_version": self.schema_version,
			"type": self.type,
			"package": self.package,
			"archives": [a.to_dict() for a in sorted(self.archives, key=lambda a: a.name)],
			"creation_date": self.creation_date,
		}


class PackageDirType(StrEnum):
	"""
	Types of top-level directories in a package source directory.

	Each directory is stored as a separate top-level archive in the package.
	"""

	OPSI = "OPSI"
	CLIENT_DATA = "CLIENT_DATA"
	SERVER_DATA = "SERVER_DATA"
	BOOT = "BOOT"


# Directory types containing payload data. Empty directories of these types are not packaged.
DATA_DIR_TYPES = (PackageDirType.CLIENT_DATA, PackageDirType.SERVER_DATA, PackageDirType.BOOT)
# Directory types for which no custom variants (<type>.<custom>) exist.
NON_CUSTOMIZABLE_DIR_TYPES = (PackageDirType.BOOT,)
# Directory types which are only allowed for specific product types.
NETBOOT_ONLY_DIR_TYPES = (PackageDirType.BOOT,)


logger = get_logger("opsi")


def package_data_from_archive(archive: Path) -> dict[str, str]:
	"""
	Extracts product id, product version and package version from a package archive.
	"""
	parts = archive.stem.split("_")
	return {
		"id": "_".join(parts[:-1]),
		"productVersion": parts[-1].split("-")[0],
		"packageVersion": parts[-1].split("-")[1],
	}


@dataclass(slots=True, kw_only=True)
class PackageDependency:
	package: str
	version: str | None = None
	condition: str | None = None


class OpsiPackage:
	"""
	Basic class for opsi packages.
	"""

	product: Product

	def __init__(self, package_archive: Path | None = None, temp_dir: Path | None = None) -> None:
		self.product_properties: list[ProductProperty] = []
		self.product_dependencies: list[ProductDependency] = []
		self.package_dependencies: list[PackageDependency] = []
		self.product_icons: list[ProductIcon] = []
		self.changelog: str = ""
		self.temp_dir: Path | None = temp_dir
		if package_archive:
			self.from_package_archive(package_archive)

	def set_package_dependencies_from_json(self, json_string: str) -> None:
		self.package_dependencies = [
			PackageDependency(package=str(pdep["package"]), version=pdep.get("version"), condition=pdep.get("condition"))
			for pdep in create_package_dependencies(json.loads(json_string))
		]

	def get_package_dependencies_as_json(self) -> str:
		return json.dumps([asdict(pdep) for pdep in self.package_dependencies])

	def extract_package_archive(
		self,
		package_archive: Path,
		destination: Path,
		*,
		new_product_id: str | None = None,
		custom_separated: bool = False,
		progress_listener: ArchiveProgressListener | None = None,
	) -> None:
		"""
		Extact `package_archive` to `destination`.
		If `new_product_id` is supplied, the control file will be patched accordingly.
		If `custom_separated` is `True` the custom archives will be extracted to custom named directories.
		If `custom_separated` is `False` the archives will be extracted in a combined folder.
		"""
		with TempDir(base_dir=self.temp_dir) as temp_dir:
			logger.debug("Extracting archive %s", package_archive)
			extract_archive(package_archive, temp_dir)
			# Extract <OPSI|CLIENT_DATA|SERVER_DATA>.<custom> after <OPSI|CLIENT_DATA|SERVER_DATA>
			# BOOT has no custom variants and is extracted to its own directory.
			# If data is extracted into the same folder custom archive has precedence.
			for archive in sorted(temp_dir.iterdir(), key=lambda a: len(a.name.split("."))):
				if archive.name == "OPSI_SIGNATURE.json":  # OTW16 signature file, not an archive to extract
					continue
				folder_name = archive.name
				if custom_separated:
					while folder_name.endswith((".zstd", ".gz", ".bz2", ".cpio", ".tar")):
						folder_name = folder_name.rsplit(".", 1)[0]
				else:
					# Same folder for CLIENT_DATA and CLIENT_DATA.<custom>
					folder_name = archive.name.split(".", 1)[0]
				extract_archive(
					archive,
					destination / folder_name,
					progress_listener=progress_listener,
				)

		control_file = self.find_and_parse_control_file(destination)
		if new_product_id:
			self.product.setId(new_product_id)
			for product_icon in self.product_icons:
				product_icon.setProductId(new_product_id)
			self.generate_control_file(control_file)

	def build_signature_data(self, package_archive: Path) -> SignatureData:
		"""
		OTW16 package signing: hashes every top-level member of the already-built outer
		package tar (the raw archive blobs - OPSI.tar.*, CLIENT_DATA.tar.*, etc. - not their
		extracted contents, and not the outer tar as a whole, per OTW16's design: this keeps
		the signature independent of tar header/ordering/padding details).
		"""
		entries: list[ArchiveEntry] = []
		with tarfile.open(package_archive, "r:") as tar:
			# Exclude any pre-existing OPSI_SIGNATURE.json - re-signing an already-signed
			# package must not treat the old signature file itself as a protected top-level
			# archive to hash and include in the new manifest, since it gets dropped/replaced
			# below and would never match again.
			members = [m for m in tar.getmembers() if m.isfile() and m.name != OPSI_SIGNATURE_FILENAME]
			if len(members) > MAX_SIGNATURE_ARCHIVE_ENTRIES:
				raise RuntimeError(f"Package has {len(members)} top-level archives, exceeding the limit of {MAX_SIGNATURE_ARCHIVE_ENTRIES}")
			for member in members:
				fileobj = tar.extractfile(member)
				if fileobj is None:
					continue
				# tarfile.extractfile()'s stub return type (IO[bytes]) is looser than what it
				# actually returns (a BufferedIOBase subclass, confirmed directly against the
				# real runtime object) - hash_fileobj needs readinto(), which IO[bytes] doesn't
				# declare but the real object has.
				entries.append(
					ArchiveEntry(
						name=member.name,
						size=member.size,
						hash=hash_fileobj(cast(io.BufferedIOBase, fileobj), FileHashAlgorithm.BLAKE3, total_size=member.size),
					)
				)

		return SignatureData(
			package={"id": self.product.id, "productVersion": self.product.productVersion, "packageVersion": self.product.packageVersion},
			archives=entries,
		)

	def sign_package_archive(
		self, package_archive: Path, private_key: EllipticCurvePrivateKey, cert_chain: list[x509.Certificate]
	) -> None:
		"""
		OTW16 package signing: signs an already-built .opsi package in place - computes the
		manifest, signs it, and rewrites the outer tar with OPSI_SIGNATURE.json as the first
		member followed by every original member unchanged (same bytes, same names), matching
		OTW16's required order (signature file first, then OPSI.tar.*, then the rest in any
		order; this preserves whatever order was already there for the rest).
		"""
		if not isinstance(private_key, EllipticCurvePrivateKey) or not isinstance(private_key.curve, REQUIRED_CURVE):
			raise TypeError("Only ECDSA with curve P-256 (secp256r1) is accepted for package signing")

		signature_data = self.build_signature_data(package_archive)
		canonical = json_encode(signature_data.to_dict(), canonical=True)
		signature = private_key.sign(canonical, ec.ECDSA(SIGNATURE_HASH_ALGORITHM()))

		signature_doc = {
			"data": signature_data.to_dict(),
			"signatures": [
				{
					"signature": signature.hex(),
					"certificates": [cert.public_bytes(serialization.Encoding.PEM).decode("ascii") for cert in cert_chain],
				}
			],
		}
		signature_bytes = json.dumps(signature_doc, indent=2).encode("utf-8")
		if len(signature_bytes) > MAX_SIGNATURE_FILE_SIZE:
			raise RuntimeError(f"OPSI_SIGNATURE.json is {len(signature_bytes)} bytes, exceeding the {MAX_SIGNATURE_FILE_SIZE} byte limit")

		tmp_archive = package_archive.with_suffix(package_archive.suffix + ".signing-tmp")
		with tarfile.open(package_archive, "r:") as src, tarfile.open(tmp_archive, "w:") as dst:
			sig_info = tarfile.TarInfo(name=OPSI_SIGNATURE_FILENAME)
			sig_info.size = len(signature_bytes)
			sig_info.mtime = int(time.time())
			dst.addfile(sig_info, fileobj=io.BytesIO(signature_bytes))

			for member in src.getmembers():
				if member.name == OPSI_SIGNATURE_FILENAME:
					continue  # re-signing: drop the old signature file, we just wrote a new one
				fileobj = src.extractfile(member) if member.isfile() else None
				dst.addfile(member, fileobj=fileobj)

		tmp_archive.replace(package_archive)
		logger.notice("Signed package '%s' (%d archives)", package_archive, len(signature_data.archives))

	def from_package_archive(self, package_archive: Path) -> None:
		with TempDir(base_dir=self.temp_dir) as temp_dir:
			logger.debug("Extracting archive %s", package_archive)
			extract_archive(package_archive, temp_dir, file_pattern="OPSI.*")
			archives = list(temp_dir.glob("OPSI.*"))
			if len(archives) == 0:
				raise RuntimeError(f"No OPSI archive '{package_archive}'")

			# Extract custom last
			for archive in sorted(archives, key=lambda a: len(a.name.split("."))):
				extract_archive(archive, temp_dir)  # file_pattern="control*" use all to also get changelog files

			self.find_and_parse_control_file(temp_dir)
			self.read_product_icons(temp_dir)

			if not self.changelog:
				for candidate in temp_dir.iterdir():
					if "changelog" in candidate.name.lower():
						self.changelog = candidate.read_text(encoding="utf-8", errors="ignore")
						break

	def read_product_icons(self, opsi_dir: Path) -> None:
		"""
		Read the product icons from the extracted `OPSI` directory into `product_icons`.
		Invalid or unsupported icons are ignored with a warning, they never prevent the package from being used.
		"""
		self.product_icons = []
		for unknown_file in find_unknown_icon_files(opsi_dir):
			logger.warning("Ignoring unsupported icon file '%s' of product '%s'", unknown_file.name, self.product.id)

		icon_file = opsi_dir / PRODUCT_ICON_FILE_NAME
		if not icon_file.is_file():
			return
		try:
			self.product_icons.append(
				create_product_icon(
					product_id=self.product.id,
					product_version=self.product.productVersion,
					package_version=self.product.packageVersion,
					data=read_icon_file(icon_file),
				)
			)
		except ProductIconError as err:
			logger.warning("Ignoring invalid icon of product '%s': %s", self.product.id, err)

	def check_product_icons(self, opsi_dirs: list[Path]) -> None:
		"""
		Check the product icons in the given `OPSI` source directories.
		Raises `ValueError` if an icon does not meet the requirements.
		"""
		for opsi_dir in opsi_dirs:
			for unknown_file in find_unknown_icon_files(opsi_dir):
				logger.warning("Icon file '%s' is not supported and will be ignored by opsi", unknown_file)

			icon_file = opsi_dir / PRODUCT_ICON_FILE_NAME
			if not icon_file.is_file():
				continue
			
			logger.info("Product icon file found: %s", icon_file)
			try:
				info = get_png_info(read_icon_file(icon_file))
				logger.debug("Product icon info: %r", info)
			except ProductIconError as err:
				raise ValueError(f"Invalid product icon '{icon_file}': {err}") from err

	def compare_version_with_control_file(self, control_file: Path, condition: Literal["==", "=", "<", "<=", ">", ">="]) -> bool:
		opsi_package = OpsiPackage()
		if control_file.suffix == ".toml":
			opsi_package.parse_control_file(control_file)
		else:
			opsi_package.parse_control_file_legacy(control_file)

		if not opsi_package.product.version or not self.product.version:
			raise ValueError("Version information for comparison is missing")

		return compare_versions(opsi_package.product.version, condition, self.product.version)

	def find_and_parse_control_file(self, search_dir: Path) -> Path:
		opsi_dirs = []
		for _dir in search_dir.glob("OPSI*"):
			if _dir.is_dir() and (_dir.name == "OPSI" or _dir.name.startswith("OPSI.")):
				opsi_dirs.append(_dir)

		# Sort custom first
		for _dir in [search_dir] + sorted(opsi_dirs, reverse=True):
			control_toml = _dir / "control.toml"
			control = _dir / "control"
			if control_toml.exists():
				self.parse_control_file(control_toml)
				if control.exists() and self.compare_version_with_control_file(control, ">"):
					raise RuntimeError("control file contains higher version than control.toml. Please update the control.toml file.")
				return control_toml

		# Sort custom first
		for _dir in [search_dir] + sorted(opsi_dirs, reverse=True):
			control = _dir / "control"
			if control.exists():
				self.parse_control_file_legacy(control)
				return control

		raise RuntimeError("No control file found.")

	def parse_control_file_legacy(self, control_file: Path) -> None:
		legacy_control_file = LegacyControlFile(control_file)
		if not isinstance(legacy_control_file.product, Product):
			raise TypeError("Could not extract product information from legacy control file.")
		self.product = cast(Any, legacy_control_file.product)
		self.product_properties = legacy_control_file.productProperties
		self.product_dependencies = legacy_control_file.productDependencies
		self.package_dependencies = [
			PackageDependency(package=str(pdep["package"]), version=pdep.get("version"), condition=pdep.get("condition"))
			for pdep in legacy_control_file.packageDependencies
		]
		if self.product.changelog:
			self.changelog = self.product.changelog

	def package_archive_name(self, custom_name: str | None = None) -> str:
		if custom_name:
			return f"{self.product.id}_{self.product.productVersion}-{self.product.packageVersion}~{custom_name}.opsi"
		return f"{self.product.id}_{self.product.productVersion}-{self.product.packageVersion}.opsi"

	def generate_control_file_legacy(self, control_file: Path) -> None:
		if not self.product:
			raise ValueError("Product information is missing. Cannot generate control file.")
		legacy_control_file = LegacyControlFile()
		cast(Any, legacy_control_file).product = self.product
		legacy_control_file.productDependencies = self.product_dependencies
		legacy_control_file.productProperties = self.product_properties
		legacy_control_file.packageDependencies = [asdict(pdep) for pdep in self.package_dependencies]
		legacy_control_file.generate_control_file(control_file)

	def parse_control_file(self, control_file: Path) -> None:
		if control_file.suffix != ".toml":
			self.parse_control_file_legacy(control_file)
			return

		doc = tomlkit.loads(control_file.read_text(encoding="utf-8")).unwrap()
		# changelog key in changelog section... better idea?
		self.changelog = doc.get("changelog", {}).get("changelog")
		if "Product" not in doc:
			raise ValueError(f"Error in control file '{control_file}': Section 'Product' not found")
		for key in ("id", "version", "type"):
			if not doc["Product"].get(key):
				raise ValueError(f"Error in control file '{control_file}': Product {key} is required")
		if "Package" not in doc:
			raise ValueError(f"Error in control file '{control_file}': Section 'Package' not found")
		self.product = cast(Any, create_product(doc))
		self.package_dependencies = [
			PackageDependency(package=str(pdep["package"]), version=pdep.get("version"), condition=pdep.get("condition"))
			for pdep in create_package_dependencies(doc["Package"].get("depends", []))
		]
		self.product_dependencies = create_product_dependencies(
			doc["Product"]["id"],
			doc["Product"]["version"],
			doc["Package"]["version"],
			doc.get("ProductDependency", []),
		)
		self.product_properties = create_product_properties(
			doc["Product"]["id"],
			doc["Product"]["version"],
			doc["Package"]["version"],
			doc.get("ProductProperty", []),
		)

	def generate_control_file(self, control_file: Path) -> None:
		if control_file.suffix != ".toml":
			self.generate_control_file_legacy(control_file)
			return

		doc = tomlkit.document()

		def _remove_none_values(dictionary: dict) -> dict:
			result = {}
			for key, value in dictionary.items():
				if value:
					result[key] = value
			return result

		doc["Package"] = {
			"version": self.product.getPackageVersion(),
			"depends": [_remove_none_values(asdict(pdep)) for pdep in self.package_dependencies],
		}
		doc["Product"] = dictify_product(self.product)
		product_doc = cast(dict[str, Any], doc["Product"])
		if "pxeConfigTemplate" in product_doc:
			product_doc["pxeConfigTemplate"] = tomlkit.string(str(product_doc["pxeConfigTemplate"]), multiline=True)

		if self.product_properties:
			doc["ProductProperty"] = dictify_product_properties(self.product_properties)
		if self.product_dependencies:
			doc["ProductDependency"] = dictify_product_dependencies(self.product_dependencies)
		if self.product.getChangelog() is not None:
			with open(control_file.parent / "changelog.txt", "w", encoding="utf-8", newline="") as f:
				f.write(self.changelog.strip())

		with open(control_file, "w", encoding="utf-8", newline="") as f:
			f.write(tomlkit.dumps(doc))

	def get_dirs(self, base_dir: Path, custom_name: str | None, custom_only: bool) -> dict[PackageDirType, list[Path]]:
		"""
		Returning a dictionary containing directory types as keys and a list of directory paths as values.
		The order of the paths matters, because custom dirs have precedence.
		The BOOT directory has no custom variants and is skipped if `custom_only` is `True`.
		"""
		if custom_only and not custom_name:
			raise ValueError("custom_only requires custom_name to be set.")

		dirs: dict[PackageDirType, list[Path]] = {}
		custom_dirs = 0
		possible_control_dirs = []
		dir_names_found = []
		for extension in (f".{custom_name}", ""):
			possible_control_dirs.append(f"OPSI{extension}")
			for dir_type in PackageDirType:
				if extension and dir_type in NON_CUSTOMIZABLE_DIR_TYPES:
					continue
				dir_path = base_dir / f"{dir_type}{extension}"
				if dir_path.is_dir():
					dir_names_found.append(dir_path.name)
					cur_dir_paths = dirs.get(dir_type, [])
					if not extension and custom_only and (cur_dir_paths or dir_type != PackageDirType.OPSI):
						# With custom only the default data directories (CLIENT_DATA, SERVER_DATA, BOOT) are skipped
						# The default OPSI directory must only be used if no custom directory is found
						continue
					dirs[dir_type] = cur_dir_paths + [dir_path]
					if extension:
						custom_dirs += 1

		if custom_name and not custom_dirs:
			raise RuntimeError(
				f"No directories matching custom name '{custom_name}' found in '{base_dir}', available directories: {dir_names_found}"
			)

		if not dirs.get(PackageDirType.OPSI):
			custom_dir_text = " and ".join(possible_control_dirs)
			raise RuntimeError(f"{custom_dir_text} directory not found in '{base_dir}', available directories: {dir_names_found}")

		return dirs

	def create_package_archive(
		self,
		base_dir: Path,
		*,
		compression: ArchiveCompression | str = ArchiveCompression.ZSTD,
		destination: Path | None = None,
		dereference: bool = False,
		custom_name: str | None = None,
		custom_only: bool = False,
		progress_listener: ArchiveProgressListener | None = None,
		overwrite: bool = True,
		create_missing_legacy_control_file: bool = True,
		create_missing_toml_control_file: bool = False,
	) -> Path:
		compression = ArchiveCompression(compression)
		if compression not in (ArchiveCompression.ZSTD, ArchiveCompression.GZIP, ArchiveCompression.BZIP2):
			raise ValueError(f"Unsupported package archive compression '{compression}'")

		dirs = self.get_dirs(base_dir, custom_name, custom_only)
		opsi_dir = dirs[PackageDirType.OPSI][0]
		primary_control_file = self.find_and_parse_control_file(opsi_dir)
		self.check_product_icons(dirs[PackageDirType.OPSI])

		destination = (destination or Path()).absolute()
		package_archive = destination / self.package_archive_name(custom_name)
		if not overwrite and package_archive.exists():
			raise FileExistsError(f"Package archive '{package_archive}' already exists.")

		primary_is_toml = primary_control_file.suffix == ".toml"
		secondary_control_file = primary_control_file.parent / ("control" if primary_is_toml else "control.toml")
		if (
			secondary_control_file.exists()  # Update existing control file
			or (primary_is_toml and create_missing_legacy_control_file)  # Create missing legacy control file
			or (not primary_is_toml and create_missing_toml_control_file)  # Create missing toml control file
		):
			logger.info("Creating '%s'", secondary_control_file)
			generate_func = self.generate_control_file_legacy if primary_is_toml else self.generate_control_file
			generate_func(secondary_control_file)

		class ProgressAdapter(ArchiveProgressListener):
			def __init__(self, progress_listener: ArchiveProgressListener) -> None:
				self.progress_listener = progress_listener
				self.progresses: dict[int, ArchiveProgress] = {}
				self.overall_progress = ArchiveProgress()
				self.total: int | None = None

			def _update_overall_progress(self) -> None:
				self.overall_progress.total = self.total if self.total is not None else sum(p.total for p in self.progresses.values())
				self.overall_progress.set_completed(sum(p.completed for p in self.progresses.values()))
				self.progress_listener.progress_changed(self.overall_progress)

			def set_total(self, total: int | None, fire_event: bool = True) -> None:
				self.total = total
				if fire_event:
					self._update_overall_progress()

			def progress_changed(self, progress: ArchiveProgress) -> None:
				progress_id = id(progress)
				if progress_id not in self.progresses:
					self.progresses[progress_id] = progress
				self._update_overall_progress()

		archives = []
		files_by_archive_name: dict[str, list[ArchiveFile]] = {}
		for dir_type, dir_paths in dirs.items():
			for dir_path in dir_paths:
				archive_files = list(get_archive_files(dir_path, follow_symlinks=not dereference))
				# An empty directory is reported as a single entry for the directory itself
				is_empty = all(f.archive_path.as_posix() == "/" for f in archive_files)
				if is_empty and dir_type in DATA_DIR_TYPES:
					logger.debug("Skipping empty dir '%s'", dir_path)
					continue
				if not is_empty and dir_type in NETBOOT_ONLY_DIR_TYPES and not isinstance(self.product, NetbootProduct):
					raise ValueError(
						f"Directory '{dir_path.name}' is only allowed for netboot products, but product type is '{self.product.getType()}'."
					)
				files_by_archive_name[dir_path.name] = archive_files

		progress_adapter: ProgressAdapter | None = None
		if progress_listener:
			progress_adapter = ProgressAdapter(progress_listener)
			total_size = sum(f.size for fs in files_by_archive_name.values() for f in fs)
			progress_adapter.set_total(total_size * 2)  # Estimated

		with TempDir(base_dir=self.temp_dir) as temp_dir:
			for dir_name, files in files_by_archive_name.items():
				archive = temp_dir / f"{dir_name}.tar{compression.suffix}"
				logger.info("Creating archive '%s'", archive)
				create_archive(
					archive,
					files,
					compression=compression,
					dereference=dereference,
					progress_listener=progress_adapter,
				)
				archives.append(ArchiveFile(path=archive, size=archive.stat().st_size, archive_path=Path("/") / archive.name))

			logger.info("Creating archive '%s'", package_archive.absolute())
			if progress_adapter:
				progress_adapter.set_total(None, False)
			create_archive(package_archive, archives, progress_listener=progress_adapter)

		return package_archive

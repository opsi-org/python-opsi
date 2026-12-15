# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
Signing and verification of opsi packages (OPSI_SIGNATURE.json).

Implements the package specific part of the scheme from the opsi-spec repository (features/packages/signing-*.md):
- The archive content hash is BLAKE3.
- OPSI_SIGNATURE.json is a top-level member of the outer package tar, written first.
- Verification happens once, server-side, at install/import time. Clients never verify anything (by design).

Signatures, certificate chains and the trust store are independent of the signed object and live in `opsi.crypt.signing`.
All operations here work on the outer package tar and are plain functions: signing takes the
Product whose identity is signed, verification needs no OpsiPackage and extracts nothing.
"""

from __future__ import annotations

import datetime
import io
import json
import re
import tarfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from cryptography import x509

from opsi.crypt.hash import FileHashAlgorithm, hash_fileobj
from opsi.crypt.signing._signing import (
	EKU_OPSI_PACKAGE,
	SIGNING_SCHEMA_VERSION,
	SignerInfo,
	add_signature_to_document,
	check_signature_entry,
	check_signer_for_signing,
	create_signature_document,
	parse_signature_document,
	verify_signature_document,
)
from opsi.crypt.signing._trust import SigningError, SigningVerifyMode, TrustStore
from opsi.crypt.ssl import cert_fingerprint_sha256
from opsi.logging import get_logger
from opsi.system.file.temp import TempDir

if TYPE_CHECKING:
	from collections.abc import Callable

	from cryptography.x509 import Certificate

	from opsi.crypt.signing._algorithm import SigningPrivateKey
	from opsi.crypt.signing._signer import Signer
	from opsi.opsi.package._package import OpsiPackage
	from opsi.opsi.service.model.object import Product

logger = get_logger("opsi.opsi.package._signing")

SIGNATURE_DATA_TYPE_OPSI_PACKAGE = "opsi-package"
OPSI_SIGNATURE_FILENAME = "OPSI_SIGNATURE.json"
# Wire-format value stored in OPSI_SIGNATURE.json's hash_algorithm field - deliberately its
# own constant, not FileHashAlgorithm.BLAKE3.value ("blake3"): the signed wire format's casing
# must stay fixed regardless of that enum's own representation.
PACKAGE_ARCHIVE_HASH_ALGORITHM_NAME = "BLAKE3"
# Anti-DoS limits for reading the signature file and the outer archive.
OPSI_SIGNATURE_MAX_FILE_SIZE = 1024 * 1024  # 1 MiB
OPSI_SIGNATURE_MAX_ARCHIVE_ENTRIES = 1000
OPSI_ARCHIVE_PREFIX = "OPSI.tar."
OPSI_ARCHIVE_NAME_PREFIX = "OPSI."

_IDENTIFIER = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"
_ARCHIVE_NAME_PATTERNS = (
	re.compile(r"(?:OPSI|CLIENT_DATA|SERVER_DATA|BOOT)\.tar\.(?:zstd|gz)"),
	re.compile(rf"(?:OPSI|CLIENT_DATA|ASSETS)\.(?P<id>{_IDENTIFIER})\.tar\.(?:zstd|gz)"),
)
_COMPRESSION_EXTENSION = re.compile(r"\.(?:zstd|gz)$")
_DATA_FIELDS = ("schema_version", "type", "creation_date", "package", "archives")
_PACKAGE_FIELDS = ("product_id", "product_version", "package_version")
_ARCHIVE_FIELDS = ("name", "size", "hash", "hash_algorithm")
_HASH = re.compile(r"[0-9a-f]{64}")


def _is_valid_archive_name(name: str) -> bool:
	"""Return `True` if `name` is the name of an allowed top-level archive of a signed package."""
	for pattern in _ARCHIVE_NAME_PATTERNS:
		if match := pattern.fullmatch(name):
			return ".." not in (match.groupdict().get("id") or "")
	return False


@dataclass(slots=True, kw_only=True)
class PackageArchiveEntry:
	"""Name, size and hash of one top-level archive of a package, as stored in the signature."""

	name: str
	size: int
	hash: str
	hash_algorithm: str = PACKAGE_ARCHIVE_HASH_ALGORITHM_NAME

	def to_dict(self) -> dict:
		return {"name": self.name, "size": self.size, "hash": self.hash, "hash_algorithm": self.hash_algorithm}


@dataclass(slots=True, kw_only=True)
class PackageSignatureData:
	"""The signed `data` object of OPSI_SIGNATURE.json."""

	schema_version: int = SIGNING_SCHEMA_VERSION
	type: str = SIGNATURE_DATA_TYPE_OPSI_PACKAGE
	package: dict[str, str]
	archives: list[PackageArchiveEntry]
	creation_date: str = field(default_factory=lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))

	def to_dict(self) -> dict:
		return {
			"schema_version": self.schema_version,
			"type": self.type,
			"package": self.package,
			"archives": [a.to_dict() for a in sorted(self.archives, key=lambda a: a.name)],
			"creation_date": self.creation_date,
		}


@dataclass(slots=True, kw_only=True)
class PackageVerificationResult:
	"""
	Result of `verify_package_archive`.

	Attributes
	----------
	valid : bool
		`True` if the package is completely verified (or the verification is switched off).
	mode : SigningVerifyMode
		The mode of the trust store. It is up to the caller to decide what to do with a failed verification.
	reason : str
		Why the verification failed. Empty if valid.
	signed_by : str | None
		Identity of the first signer with a completely verified signature.
	signers : list[SignerInfo]
		Result for every signature entry.
	"""

	valid: bool
	mode: SigningVerifyMode
	reason: str = ""
	signed_by: str | None = None
	signers: list[SignerInfo] = field(default_factory=list)


def build_package_signature_data(product: Product, package_archive: Path) -> PackageSignatureData:
	"""
	Hash every top-level member of the already-built outer package tar.

	The raw archive blobs (OPSI.tar.*, CLIENT_DATA.tar.*, etc.) are hashed, not their extracted
	contents and not the outer tar as a whole. This keeps the signature independent of tar
	header, ordering and padding details. An existing OPSI_SIGNATURE.json is not included.

	Raises
	------
	RuntimeError
		If the package has more than `OPSI_SIGNATURE_MAX_ARCHIVE_ENTRIES` top-level archives.
	ValueError
		If a top-level entry is not a regular file or has a name that is not allowed in a signed package.
	"""
	entries: list[PackageArchiveEntry] = []
	with tarfile.open(package_archive, "r:") as tar:
		# Re-signing an already-signed package must not hash the old signature file: it gets
		# replaced and would never match again.
		members = [m for m in tar.getmembers() if m.name != OPSI_SIGNATURE_FILENAME]
		for member in members:
			if not member.isfile():
				raise ValueError(f"Top-level entry '{member.name}' is not a regular file")
			if not _is_valid_archive_name(member.name):
				raise ValueError(f"Top-level entry '{member.name}' is not an allowed archive name of a signed package")
		if len(members) > OPSI_SIGNATURE_MAX_ARCHIVE_ENTRIES:
			raise RuntimeError(
				f"Package has {len(members)} top-level archives, exceeding the limit of {OPSI_SIGNATURE_MAX_ARCHIVE_ENTRIES}"
			)
		for member in members:
			fileobj = tar.extractfile(member)
			if fileobj is None:
				continue
			# tarfile.extractfile()'s stub return type (IO[bytes]) is looser than what it
			# actually returns (a BufferedIOBase subclass, confirmed directly against the
			# real runtime object) - hash_fileobj needs readinto(), which IO[bytes] doesn't
			# declare but the real object has.
			entries.append(
				PackageArchiveEntry(
					name=member.name,
					size=member.size,
					hash=hash_fileobj(cast(io.BufferedIOBase, fileobj), FileHashAlgorithm.BLAKE3, total_size=member.size),
				)
			)

	return PackageSignatureData(
		package={"product_id": product.id, "product_version": product.productVersion, "package_version": product.packageVersion},
		archives=entries,
	)


@dataclass(slots=True, kw_only=True)
class PackageSigningResult:
	"""
	Result of `sign_package_archive` and `add_signature_to_package`.

	Attributes
	----------
	signer : str
		Identity of the signer.
	valid_until : datetime
		The end of the validity of the signer certificate chain. The signature is usable until then,
		because the validity is checked when a package is installed.
	expires_soon : bool
		`True` if the signer certificate chain expires within 30 days.
	"""

	signer: str
	valid_until: datetime.datetime
	expires_soon: bool


def sign_package_archive(
	product: Product, package_archive: Path, key_or_signer: SigningPrivateKey | Signer, cert_chain: list[Certificate]
) -> PackageSigningResult:
	"""
	Sign an already-built .opsi package in place.

	Computes the manifest, signs it and rewrites the outer tar with OPSI_SIGNATURE.json as the
	first member, followed by every original member unchanged (same bytes, same names). This
	matches the required order (signature file first, then OPSI.tar.*, then the rest in any
	order; the order of the rest is preserved). An existing signature is replaced.

	The signer certificate must be valid now and allowed to sign packages. The signature is verified
	with the signer certificate before it is written, which shows that key and certificate belong together.

	Raises
	------
	TypeError
		If the key is not of an allowed method.
	SigningError
		If the signer certificate cannot be used, the signer fails or its signature does not verify.
	"""
	validity = check_signer_for_signing(cert_chain, EKU_OPSI_PACKAGE)
	signature_data = build_package_signature_data(product, package_archive)
	signature_doc = create_signature_document(signature_data.to_dict(), key_or_signer, cert_chain)
	check_signature_entry(signature_doc["signatures"][0], signature_doc["data"])
	_replace_signature_file(package_archive, signature_doc)
	logger.notice("Signed package '%s' (%d archives)", package_archive, len(signature_data.archives))
	return PackageSigningResult(signer=validity.identity, valid_until=validity.valid_until, expires_soon=validity.expires_soon)


def add_signature_to_package(
	package_archive: Path, key_or_signer: SigningPrivateKey | Signer, cert_chain: list[Certificate]
) -> PackageSigningResult:
	"""
	Add a further signature to an already signed package without rebuilding the manifest.

	This allows several signers, for example a new key next to an old one during key rotation.
	An existing signature from the same signer (subject, issuer) and method is replaced rather
	than duplicated. The package is valid if at least one signature verifies. The checks are the
	same as in `sign_package_archive`.

	Raises
	------
	SigningError
		If the package is not signed yet, the signer certificate cannot be used, the signer fails
		or its signature does not verify.
	"""
	validity = check_signer_for_signing(cert_chain, EKU_OPSI_PACKAGE)
	signature_doc = read_package_signature_file(package_archive)
	if signature_doc is None:
		raise SigningError("Package is not signed yet; use sign_package_archive() for the first signature")
	add_signature_to_document(signature_doc, key_or_signer, cert_chain)
	check_signature_entry(signature_doc["signatures"][-1], signature_doc["data"])
	_replace_signature_file(package_archive, signature_doc)
	return PackageSigningResult(signer=validity.identity, valid_until=validity.valid_until, expires_soon=validity.expires_soon)


def read_package_signature_file(package_archive: Path) -> dict | None:
	"""
	Return the parsed OPSI_SIGNATURE.json of the package, or `None` if the package is not signed.

	Raises
	------
	ValueError
		If the signature file is not valid JSON or has a duplicate key in an object.
	"""
	with tarfile.open(package_archive, "r:") as tar:
		try:
			member = tar.getmember(OPSI_SIGNATURE_FILENAME)
		except KeyError:
			return None
		fileobj = tar.extractfile(member)
		if fileobj is None:
			return None
		return parse_signature_document(fileobj.read(OPSI_SIGNATURE_MAX_FILE_SIZE + 1))


def _replace_signature_file(package_archive: Path, signature_doc: dict | None) -> None:
	"""Write `signature_doc` as the package's OPSI_SIGNATURE.json, or remove it entirely if `None`."""
	signature_bytes = None
	if signature_doc is not None:
		signature_bytes = json.dumps(signature_doc, indent=2).encode("utf-8")
		if len(signature_bytes) > OPSI_SIGNATURE_MAX_FILE_SIZE:
			raise RuntimeError(
				f"{OPSI_SIGNATURE_FILENAME} is {len(signature_bytes)} bytes, exceeding the {OPSI_SIGNATURE_MAX_FILE_SIZE} byte limit"
			)
	tmp_archive = package_archive.with_suffix(package_archive.suffix + ".signing-tmp")
	with tarfile.open(package_archive, "r:") as src, tarfile.open(tmp_archive, "w:") as dst:
		if signature_bytes is not None:
			sig_info = tarfile.TarInfo(name=OPSI_SIGNATURE_FILENAME)
			sig_info.size = len(signature_bytes)
			sig_info.mtime = int(time.time())
			dst.addfile(sig_info, fileobj=io.BytesIO(signature_bytes))
		# Required order: signature file (if any), OPSI archive, then the rest in its original order.
		members = [member for member in src.getmembers() if member.name != OPSI_SIGNATURE_FILENAME]
		members.sort(key=lambda member: not member.name.startswith(OPSI_ARCHIVE_PREFIX))
		for member in members:
			fileobj = src.extractfile(member) if member.isfile() else None
			dst.addfile(member, fileobj=fileobj)
	tmp_archive.replace(package_archive)


@dataclass(slots=True, kw_only=True)
class RemovedSignatureEntry:
	"""Identity of a signature entry removed by `remove_signature_entries`."""

	signer: str
	fingerprint: str
	expired: bool


def remove_signature_entries(
	package_archive: Path, predicate: Callable[[Certificate, dict[str, Any]], bool], *, dry_run: bool = False
) -> list[RemovedSignatureEntry]:
	"""
	Remove the signature entries for which `predicate(leaf_certificate, entry)` returns `True`.

	If every entry is removed, OPSI_SIGNATURE.json is removed entirely, leaving the package
	unsigned (PKG-SIGF-12: an unsigned file is not a security boundary). With `dry_run=True`
	the package is left unchanged; only the entries that would be removed are returned.

	Raises
	------
	SigningError
		If the package is not signed.
	"""
	signature_doc = read_package_signature_file(package_archive)
	if signature_doc is None:
		raise SigningError("Package is not signed")

	kept = []
	removed = []
	for entry in signature_doc["signatures"]:
		cert = x509.load_pem_x509_certificate(entry["certificates"][0].encode("ascii"))
		if predicate(cert, entry):
			removed.append(
				RemovedSignatureEntry(
					signer=entry.get("signer", ""),
					fingerprint=cert_fingerprint_sha256(cert),
					expired=cert.not_valid_after_utc < datetime.datetime.now(datetime.UTC),
				)
			)
		else:
			kept.append(entry)

	if not removed or dry_run:
		return removed
	if kept:
		signature_doc["signatures"] = kept
		_replace_signature_file(package_archive, signature_doc)
	else:
		_replace_signature_file(package_archive, None)
	return removed


def _check_fields(obj: Any, fields: tuple[str, ...], what: str) -> str:
	if not isinstance(obj, dict):
		return f"{what} is not an object"
	for key in obj:
		if key not in fields:
			return f"Unknown field '{key}' in {what}"
	for key in fields:
		if key not in obj:
			return f"Missing field '{key}' in {what}"
	return ""


def _check_package_data(data: dict[str, Any]) -> str:
	"""Evaluate the signed `data` strictly. Return the reason why it is not valid, empty if it is valid."""
	# Version and type come first: the fields of an unknown version are not known.
	if data.get("schema_version") != SIGNING_SCHEMA_VERSION:
		return f"Unknown schema_version {data.get('schema_version')!r}"
	if data.get("type") != SIGNATURE_DATA_TYPE_OPSI_PACKAGE:
		return f"Unknown data.type {data.get('type')!r}"
	if reason := _check_fields(data, _DATA_FIELDS, "signature data"):
		return reason
	if not isinstance(data["creation_date"], str):
		return "Invalid creation_date"
	if reason := _check_fields(data["package"], _PACKAGE_FIELDS, "package identity"):
		return reason
	if not all(isinstance(value, str) and value for value in data["package"].values()):
		return "Invalid package identity"
	archives = data["archives"]
	if not isinstance(archives, list):
		return "Invalid archives"
	if len(archives) > OPSI_SIGNATURE_MAX_ARCHIVE_ENTRIES:
		return f"Signature lists more than {OPSI_SIGNATURE_MAX_ARCHIVE_ENTRIES} archives"
	seen: set[str] = set()
	for entry in archives:
		if reason := _check_fields(entry, _ARCHIVE_FIELDS, "archive entry"):
			return reason
		if entry["hash_algorithm"] != PACKAGE_ARCHIVE_HASH_ALGORITHM_NAME:
			return f"Unknown hash_algorithm {entry['hash_algorithm']!r}"
		name = entry["name"]
		if not isinstance(name, str) or not _is_valid_archive_name(name):
			return f"Invalid archive name {name!r}"
		if not isinstance(entry["size"], int) or isinstance(entry["size"], bool) or entry["size"] < 0:
			return f"Invalid size of '{name}'"
		if not isinstance(entry["hash"], str) or not _HASH.fullmatch(entry["hash"]):
			return f"Invalid hash of '{name}'"
		# Two archives that only differ in the compression are duplicates
		key = _COMPRESSION_EXTENSION.sub("", name)
		if key in seen:
			return f"Duplicate archive '{name}'"
		seen.add(key)
	return ""


class _TeeReader(io.RawIOBase):
	"""Reads from a stream and writes everything that is read to a file, so that the data is hashed and saved in one pass."""

	def __init__(self, source: io.BufferedIOBase, sink: io.BufferedIOBase) -> None:
		self._source = source
		self._sink = sink

	def readable(self) -> bool:
		return True

	def readinto(self, buffer: Any) -> int:
		size = self._source.readinto(buffer) or 0
		if size:
			self._sink.write(memoryview(buffer)[:size])
		return size


def _check_package_identity(directory: Path, identity: dict[str, str], temp_dir: Path | None) -> tuple[str, OpsiPackage | None]:
	"""
	Read the metadata of the archives OPSI in `directory` and compare it with the signed package identity.

	Returns the reason on a mismatch and the package.
	"""
	# Imported here because _package imports this module
	from opsi.opsi.package._package import OpsiPackage

	opsi_package = OpsiPackage(temp_dir=temp_dir)
	try:
		opsi_package.from_extracted_package(directory)
		product = opsi_package.product
	except Exception as err:
		return f"Could not read the metadata of the archive OPSI: {err}", None
	actual = {"product_id": product.id, "product_version": product.productVersion, "package_version": product.packageVersion}
	if identity != actual:
		return f"The package identity {identity} does not match the metadata of the archive OPSI {actual}", None
	return "", opsi_package


def _verify_package(
	package_archive: Path, trust_store: TrustStore, extract_dir: Path, *, extract_all: bool, temp_dir: Path | None = None
) -> tuple[PackageVerificationResult, OpsiPackage | None]:
	"""
	Verify a package with the 8-step procedure of the signing spec and extract its archives while they are hashed.

	The top-level archives are written to `extract_dir` (only the archives OPSI if `extract_all` is not set) while
	they are hashed, so that exactly the verified data can be unpacked later. Returns the result and, if the
	package is valid, the package with the metadata of the verified archive OPSI.
	"""
	mode = trust_store.mode
	signers: list[SignerInfo] = []

	def failed(reason: str) -> tuple[PackageVerificationResult, None]:
		return PackageVerificationResult(valid=False, mode=mode, reason=reason, signers=signers), None

	try:
		with tarfile.open(package_archive, "r:") as tar:
			# Read the headers one by one to stop early at a manipulated package with too many entries.
			members = []
			for member in iter(tar.next, None):
				members.append(member)
				if len(members) > OPSI_SIGNATURE_MAX_ARCHIVE_ENTRIES + 1:
					return failed(f"Package has more than {OPSI_SIGNATURE_MAX_ARCHIVE_ENTRIES} top-level entries")
			signature_members = [member for member in members if member.name == OPSI_SIGNATURE_FILENAME]
			if not signature_members:
				return failed(f"{OPSI_SIGNATURE_FILENAME} is missing")
			if len(signature_members) > 1:
				return failed(f"Duplicate {OPSI_SIGNATURE_FILENAME}")
			sig_member = signature_members[0]
			if not sig_member.isfile():
				return failed(f"{OPSI_SIGNATURE_FILENAME} is not a regular file")
			if sig_member.size > OPSI_SIGNATURE_MAX_FILE_SIZE:
				return failed(f"{OPSI_SIGNATURE_FILENAME} exceeds the size limit")
			fileobj = tar.extractfile(sig_member)
			if fileobj is None:
				return failed(f"Could not read {OPSI_SIGNATURE_FILENAME}")
			raw = fileobj.read(OPSI_SIGNATURE_MAX_FILE_SIZE + 1)
			if len(raw) > OPSI_SIGNATURE_MAX_FILE_SIZE:
				return failed(f"{OPSI_SIGNATURE_FILENAME} exceeds the size limit")
			signature_doc = parse_signature_document(raw)
			data = signature_doc.get("data")
			if not isinstance(data, dict):
				return failed("Malformed signature document")
			if reason := _check_package_data(data):
				return failed(reason)

			verification = verify_signature_document(
				signature_doc, trust_store, data_type=SIGNATURE_DATA_TYPE_OPSI_PACKAGE, required_eku=EKU_OPSI_PACKAGE
			)
			signers.extend(verification.signers)
			if not verification.valid:
				return failed(verification.reason)

			# From here on `data` is signed by a trusted signer.
			# Reject any top-level member not listed in data.archives (and the dup-name case)
			manifest_by_name = {entry["name"]: entry for entry in data.get("archives", [])}
			seen_names: set[str] = set()
			for member in members:
				if member is sig_member:
					continue
				if not member.isfile():
					return failed(f"Top-level entry '{member.name}' is not a regular file")
				if member.name in seen_names:
					return failed(f"Duplicate top-level archive '{member.name}'")
				seen_names.add(member.name)
				entry = manifest_by_name.get(member.name)
				if entry is None:
					return failed(f"Unsigned top-level archive '{member.name}'")
				if member.size != entry["size"]:
					return failed(f"Size mismatch for '{member.name}'")

			if set(manifest_by_name) - seen_names:
				return failed("Signed archive missing from package")

			# OPSI.tar.* is checked first, per the spec; everything else follows in any order
			ordered_names = sorted(seen_names, key=lambda n: (not n.startswith(OPSI_ARCHIVE_PREFIX), n))
			for name in ordered_names:
				member = tar.getmember(name)
				entry = manifest_by_name[name]
				fileobj = tar.extractfile(member)
				if fileobj is None:
					return failed(f"Could not read '{name}'")
				# tarfile.extractfile() structurally caps reads at the member's declared size
				# (a hard property of the tar format), and member.size == entry["size"] is already
				# guaranteed by the check above, so no separate oversized-read guard is needed
				# on top of hash_fileobj here.
				source = cast(io.BufferedIOBase, fileobj)
				if extract_all or name.startswith(OPSI_ARCHIVE_NAME_PREFIX):
					with open(extract_dir / name, "xb") as sink:
						actual_hash = hash_fileobj(
							cast(io.BufferedIOBase, _TeeReader(source, cast(io.BufferedIOBase, sink))),
							FileHashAlgorithm.BLAKE3,
							total_size=entry["size"],
						)
				else:
					actual_hash = hash_fileobj(source, FileHashAlgorithm.BLAKE3, total_size=entry["size"])
				if actual_hash != entry["hash"]:
					return failed(f"Hash mismatch for '{name}'")

			# The archive OPSI is verified now, so its metadata can be trusted
			reason, opsi_package = _check_package_identity(extract_dir, data["package"], temp_dir)
			if reason:
				return failed(reason)

			result = PackageVerificationResult(valid=True, mode=mode, signed_by=verification.signed_by, signers=signers)
			return result, opsi_package
	except (tarfile.TarError, json.JSONDecodeError, KeyError, ValueError, TypeError, AttributeError) as err:
		return failed(f"Could not verify package: {err}")


def verify_package_archive(package_archive: Path, trust_store: TrustStore) -> PackageVerificationResult:
	"""
	Verify the signature of a package archive with the 8-step procedure of the signing spec.

	The full check always runs regardless of the mode. `trust_store.mode` only tells the CALLER
	what to do with a failing result (reject or warn and continue), see `open_package_archive` for
	a function that applies the mode. Only with mode "off" the verification is skipped.

	After the archives are verified, the signed package identity is compared with the metadata of
	the archive OPSI. Nothing is unpacked, only the archives OPSI are written to a temporary directory.
	"""
	if trust_store.mode == "off":
		return PackageVerificationResult(valid=True, mode="off", reason="Verification disabled")
	with TempDir() as extract_dir:
		result, _ = _verify_package(package_archive, trust_store, Path(extract_dir), extract_all=False)
	return result

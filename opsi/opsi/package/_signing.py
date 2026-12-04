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

import io
import json
import tarfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, cast

from opsi.crypt.hash import FileHashAlgorithm, hash_fileobj
from opsi.crypt.signing._signing import (
	EKU_OPSI_PACKAGE,
	SIGNING_SCHEMA_VERSION,
	SignerInfo,
	add_signature_to_document,
	create_signature_document,
	verify_signature_document,
)
from opsi.crypt.signing._trust import SigningError, SigningVerifyMode, TrustStore
from opsi.logging import get_logger

if TYPE_CHECKING:
	from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePrivateKey
	from cryptography.x509 import Certificate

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
	"""
	entries: list[PackageArchiveEntry] = []
	with tarfile.open(package_archive, "r:") as tar:
		# Re-signing an already-signed package must not hash the old signature file: it gets
		# replaced and would never match again.
		members = [m for m in tar.getmembers() if m.isfile() and m.name != OPSI_SIGNATURE_FILENAME]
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
		package={"id": product.id, "productVersion": product.productVersion, "packageVersion": product.packageVersion},
		archives=entries,
	)


def sign_package_archive(
	product: Product, package_archive: Path, private_key: EllipticCurvePrivateKey, cert_chain: list[Certificate]
) -> None:
	"""
	Sign an already-built .opsi package in place.

	Computes the manifest, signs it and rewrites the outer tar with OPSI_SIGNATURE.json as the
	first member, followed by every original member unchanged (same bytes, same names). This
	matches the required order (signature file first, then OPSI.tar.*, then the rest in any
	order; the order of the rest is preserved). An existing signature is replaced.

	Raises
	------
	TypeError
		If the key is not an ECDSA P-256 key.
	"""
	signature_data = build_package_signature_data(product, package_archive)
	signature_doc = create_signature_document(signature_data.to_dict(), private_key, cert_chain)
	_replace_signature_file(package_archive, signature_doc)
	logger.notice("Signed package '%s' (%d archives)", package_archive, len(signature_data.archives))


def add_signature_to_package(package_archive: Path, private_key: EllipticCurvePrivateKey, cert_chain: list[Certificate]) -> None:
	"""
	Add a further signature to an already signed package without rebuilding the manifest.

	This allows several signers, for example a new key next to an old one during key rotation.
	The package is valid if at least one signature verifies.

	Raises
	------
	SigningError
		If the package is not signed yet.
	"""
	signature_doc = read_package_signature_file(package_archive)
	if signature_doc is None:
		raise SigningError("Package is not signed yet; use sign_package_archive() for the first signature")
	add_signature_to_document(signature_doc, private_key, cert_chain)
	_replace_signature_file(package_archive, signature_doc)


def read_package_signature_file(package_archive: Path) -> dict | None:
	"""Return the parsed OPSI_SIGNATURE.json of the package, or `None` if the package is not signed."""
	with tarfile.open(package_archive, "r:") as tar:
		try:
			member = tar.getmember(OPSI_SIGNATURE_FILENAME)
		except KeyError:
			return None
		fileobj = tar.extractfile(member)
		if fileobj is None:
			return None
		return json.loads(fileobj.read().decode("utf-8"))


def _replace_signature_file(package_archive: Path, signature_doc: dict) -> None:
	signature_bytes = json.dumps(signature_doc, indent=2).encode("utf-8")
	if len(signature_bytes) > OPSI_SIGNATURE_MAX_FILE_SIZE:
		raise RuntimeError(
			f"{OPSI_SIGNATURE_FILENAME} is {len(signature_bytes)} bytes, exceeding the {OPSI_SIGNATURE_MAX_FILE_SIZE} byte limit"
		)
	tmp_archive = package_archive.with_suffix(package_archive.suffix + ".signing-tmp")
	with tarfile.open(package_archive, "r:") as src, tarfile.open(tmp_archive, "w:") as dst:
		sig_info = tarfile.TarInfo(name=OPSI_SIGNATURE_FILENAME)
		sig_info.size = len(signature_bytes)
		sig_info.mtime = int(time.time())
		dst.addfile(sig_info, fileobj=io.BytesIO(signature_bytes))
		# Required order: signature file, OPSI archive, then the rest in its original order.
		members = [member for member in src.getmembers() if member.name != OPSI_SIGNATURE_FILENAME]
		members.sort(key=lambda member: not member.name.startswith(OPSI_ARCHIVE_PREFIX))
		for member in members:
			fileobj = src.extractfile(member) if member.isfile() else None
			dst.addfile(member, fileobj=fileobj)
	tmp_archive.replace(package_archive)


def verify_package_archive(package_archive: Path, trust_store: TrustStore) -> PackageVerificationResult:
	"""
	Verify the signature of a package archive with the 8-step procedure of the signing spec.

	The full check always runs regardless of the mode. `trust_store.mode` only tells the CALLER
	what to do with a failing result (reject or warn and continue). That policy belongs to the
	caller (e.g. the import step of opsiconfd), not to this function. Only with mode "off" the
	verification is skipped.

	The check of the package identity against the control file of the OPSI archive is left to the
	caller, this function only checks that the claimed identity is well-formed.
	"""
	mode = trust_store.mode
	if mode == "off":
		return PackageVerificationResult(valid=True, mode=mode, reason="Verification disabled")

	signers: list[SignerInfo] = []

	def failed(reason: str) -> PackageVerificationResult:
		return PackageVerificationResult(valid=False, mode=mode, reason=reason, signers=signers)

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
			signature_doc = json.loads(raw.decode("utf-8"))

			verification = verify_signature_document(
				signature_doc, trust_store, data_type=SIGNATURE_DATA_TYPE_OPSI_PACKAGE, required_eku=EKU_OPSI_PACKAGE
			)
			signers.extend(verification.signers)
			if not verification.valid:
				return failed(verification.reason)

			# From here on `data` is signed by a trusted signer.
			data = signature_doc["data"]
			if len(data.get("archives", [])) > OPSI_SIGNATURE_MAX_ARCHIVE_ENTRIES:
				return failed(f"Signature lists more than {OPSI_SIGNATURE_MAX_ARCHIVE_ENTRIES} archives")
			for entry in data.get("archives", []):
				if entry.get("hash_algorithm") != PACKAGE_ARCHIVE_HASH_ALGORITHM_NAME:
					return failed(f"Unknown hash_algorithm {entry.get('hash_algorithm')!r}")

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
				actual_hash = hash_fileobj(cast(io.BufferedIOBase, fileobj), FileHashAlgorithm.BLAKE3, total_size=entry["size"])
				if actual_hash != entry["hash"]:
					return failed(f"Hash mismatch for '{name}'")

			if not isinstance(data.get("package"), dict) or "id" not in data["package"]:
				return failed("Missing package identity in signature data")

			return PackageVerificationResult(valid=True, mode=mode, signed_by=verification.signed_by, signers=signers)
	except (tarfile.TarError, json.JSONDecodeError, KeyError, ValueError, TypeError, AttributeError) as err:
		return failed(f"Could not verify package: {err}")

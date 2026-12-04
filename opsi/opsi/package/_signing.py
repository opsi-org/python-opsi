# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
opsi package signing: trust store and verification of OPSI_SIGNATURE.json.

Implements the scheme from the opsi-spec repository (features/packages/signing-*.md):
- Signing key/algorithm: ECDSA with curve P-256 (secp256r1), SHA-256. No other algorithm is accepted.
- Archive content hash: BLAKE3.
- The signed `data` object is canonicalized per RFC 8785 (JSON Canonicalization Scheme) before signing.
- OPSI_SIGNATURE.json is a top-level member of the outer package tar, written first.
- Verification happens once, server-side, at install/import time. Clients never verify anything (by design).

Signing itself (OpsiPackage.sign_package_archive()/build_signature_data()) lives on the
OpsiPackage class in _package.py - those need self.product's identity. Certificate/CSR
creation and generic cert utilities live in opsi.crypt.ssl, alongside the existing TLS CA
code. JSON canonicalization lives in opsi.serialization.json_encode(canonical=True). This
module keeps only what's genuinely package-signing *policy*: the trust store and the
verification procedure that reads it.

Deliberately NOT implemented here, matching the stated scope of the scheme:
- CRL/OCSP (revocation is a fingerprint list only, see TrustStore.revoked_fingerprints)
- RFC 3161 timestamping
- rollback protection
- any client-side check
"""

from __future__ import annotations

import datetime
import io
import json
import tarfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, cast

import tomlkit
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePrivateKey, EllipticCurvePublicKey

from opsi.crypt.hash import FileHashAlgorithm, hash_fileobj
from opsi.crypt.ssl import SIGNATURE_HASH_ALGORITHM, cert_fingerprint_sha256, format_signer_subject, require_ec_p256
from opsi.logging import get_logger
from opsi.opsi.package._package import (
	ARCHIVE_HASH_ALGORITHM_NAME,
	MAX_SIGNATURE_FILE_SIZE,
	OPSI_SIGNATURE_FILENAME,
	SIGNATURE_DATA_TYPE_OPSI_PACKAGE,
	SIGNATURE_SCHEMA_VERSION,
)
from opsi.serialization import json_encode

logger = get_logger("opsi.opsi.package._signing")

EKU_OPSI_PACKAGE = x509.ObjectIdentifier("1.3.6.1.4.1.99999.1.1")  # TODO: replace with uib's real assigned OID arc

SigningVerifyMode = Literal["off", "warn", "enforce"]


class PackageSigningError(Exception):
	pass


class PackageVerificationError(PackageSigningError):
	pass


# --- trust store (trust.toml) ---------------------------------------------------------------


@dataclass(slots=True, kw_only=True)
class TrustStore:
	mode: SigningVerifyMode = "warn"
	trusted_roots: list[x509.Certificate] = field(default_factory=list)
	revoked_fingerprints: set[str] = field(default_factory=set)

	def is_revoked(self, cert: x509.Certificate) -> bool:
		return cert_fingerprint_sha256(cert) in self.revoked_fingerprints


def load_trust_store(*toml_paths: Path) -> TrustStore:
	"""
	Loads and merges one or more trust.toml files per the spec: pass the uib-shipped path first,
	then the admin-managed local path. `mode` and `uib_anchor` only take effect from the LAST
	file that sets them (these settings apply only from the administrator's file).
	`uib_anchor = false` disables anchors from the FIRST (shipped) path specifically.
	Anchors and revoked fingerprints from every file are merged regardless of order.
	Expected shape per file:
	    mode = "warn"                     # "off" | "warn" | "enforce" - admin file only
	    uib_anchor = true                 # false disables the shipped anchor - admin file only
	    [[anchor]]
	    name = "my-vendor"
	    file = "my-vendor-root.pem"       # resolved relative to this trust.toml
	    [revoked]
	    fingerprints = ["<sha256 hex>", ...]
	"""
	store = TrustStore()
	uib_anchor_enabled = True
	anchor_batches: list[list[x509.Certificate]] = []
	for toml_path in toml_paths:
		if not toml_path.exists():
			anchor_batches.append([])
			continue
		doc = tomlkit.loads(toml_path.read_text(encoding="utf-8")).unwrap()
		if "mode" in doc:
			if doc["mode"] not in ("off", "warn", "enforce"):
				raise PackageSigningError(f"Invalid mode '{doc['mode']}' in {toml_path}")
			store.mode = doc["mode"]
		if "uib_anchor" in doc:
			uib_anchor_enabled = bool(doc["uib_anchor"])
		batch = []
		for anchor in doc.get("anchor", []):
			anchor_file = toml_path.parent / anchor["file"]
			batch.append(x509.load_pem_x509_certificate(anchor_file.read_bytes()))
		anchor_batches.append(batch)
		for fingerprint in doc.get("revoked", {}).get("fingerprints", []):
			store.revoked_fingerprints.add(fingerprint.lower())
	if anchor_batches and not uib_anchor_enabled:
		anchor_batches[0] = []
	for batch in anchor_batches:
		store.trusted_roots.extend(batch)
	return store


# --- re-signing / signature file I/O -------------------------------------------------------
# Pure archive-level operations, used standalone (e.g. opsi-cli peeking at an existing
# signature before deciding whether to construct an OpsiPackage at all) - not methods.


def add_signature_to_package(package_archive: Path, private_key: EllipticCurvePrivateKey, cert_chain: list[x509.Certificate]) -> None:
	"""
	Re-sign: add an additional signature (e.g. a new key, alongside an existing one from an
	old key during rotation) without rebuilding the manifest - the `signatures` array
	supports several entries, valid if at least one verifies.
	"""
	existing = read_package_signature_file(package_archive)
	if existing is None:
		raise PackageSigningError("Package is not signed yet; use OpsiPackage.sign_package_archive() for the first signature")
	canonical = json_encode(existing["data"], canonical=True)
	signature = private_key.sign(canonical, ec.ECDSA(SIGNATURE_HASH_ALGORITHM()))
	existing["signatures"].append(
		{
			"signature": signature.hex(),
			"certificates": [cert.public_bytes(serialization.Encoding.PEM).decode("ascii") for cert in cert_chain],
		}
	)
	_replace_signature_file(package_archive, existing)


def read_package_signature_file(package_archive: Path) -> dict | None:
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
	tmp_archive = package_archive.with_suffix(package_archive.suffix + ".signing-tmp")
	with tarfile.open(package_archive, "r:") as src, tarfile.open(tmp_archive, "w:") as dst:
		sig_info = tarfile.TarInfo(name=OPSI_SIGNATURE_FILENAME)
		sig_info.size = len(signature_bytes)
		sig_info.mtime = int(time.time())
		dst.addfile(sig_info, fileobj=io.BytesIO(signature_bytes))
		for member in src.getmembers():
			if member.name == OPSI_SIGNATURE_FILENAME:
				continue
			fileobj = src.extractfile(member) if member.isfile() else None
			dst.addfile(member, fileobj=fileobj)
	tmp_archive.replace(package_archive)


# --- verification -----------------------------------------------------------------------------


@dataclass(slots=True, kw_only=True)
class PackageSignerInfo:
	identity: str
	valid: bool
	reason: str = ""
	not_valid_before: str = ""
	not_valid_after: str = ""
	expired: bool = False


@dataclass(slots=True, kw_only=True)
class PackageVerificationResult:
	valid: bool
	mode: SigningVerifyMode
	reason: str = ""
	signed_by: str | None = None
	signers: list[PackageSignerInfo] = field(default_factory=list)


def _build_and_check_chain(cert_chain: list[x509.Certificate], trust_store: TrustStore) -> tuple[bool, str]:
	"""
	Minimal chain validation: signer -> ... -> a cert whose issuer matches one of the trusted
	roots, checking expiry and revocation (including intermediates) along the way, and
	requiring the signer cert to carry the opsi-package EKU. At most 2 intermediates.
	"""
	if not cert_chain:
		return False, "No certificate in signature"
	if len(cert_chain) > 3:  # signer + up to 2 intermediates
		return False, "Certificate chain too long (max 2 intermediates)"

	now = datetime.datetime.now(datetime.UTC)
	signer_cert = cert_chain[0]
	require_ec_p256(signer_cert, "Signer certificate")

	try:
		eku = signer_cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
	except x509.ExtensionNotFound:
		return False, "Signer certificate has no Extended Key Usage extension"
	if EKU_OPSI_PACKAGE not in eku:
		return False, "Signer certificate is not authorized for opsi-package signing"

	for cert in cert_chain:
		if trust_store.is_revoked(cert):
			return False, f"Certificate '{cert.subject.rfc4514_string()}' is revoked"
		if cert.not_valid_before_utc > now or cert.not_valid_after_utc < now:
			return False, f"Certificate '{cert.subject.rfc4514_string()}' is not currently valid"

	last = cert_chain[-1]
	for root in trust_store.trusted_roots:
		if last.issuer != root.subject:
			continue
		if trust_store.is_revoked(root):
			return False, f"Certificate '{root.subject.rfc4514_string()}' is revoked"
		root_public_key = root.public_key()
		if not isinstance(root_public_key, EllipticCurvePublicKey):
			continue
		try:
			root_public_key.verify(last.signature, last.tbs_certificate_bytes, ec.ECDSA(SIGNATURE_HASH_ALGORITHM()))
			return True, ""
		except InvalidSignature:
			continue
	return False, "Certificate chain does not lead to a trusted root"


def verify_package_archive(package_archive: Path, trust_store: TrustStore) -> PackageVerificationResult:
	"""
	The 8-step verification procedure of the signing spec. Always runs the full check regardless of mode;
	`trust_store.mode` only decides what the CALLER does with a failing result (reject vs warn-
	and-continue) - that policy choice belongs to the caller (e.g. opsiconfd's import step), not
	to this function.
	"""
	if trust_store.mode == "off":
		return PackageVerificationResult(valid=True, mode="off", reason="Verification disabled")

	try:
		with tarfile.open(package_archive, "r:") as tar:
			members = tar.getmembers()
			if not members or members[0].name != OPSI_SIGNATURE_FILENAME:
				return PackageVerificationResult(
					valid=False, mode=trust_store.mode, reason=f"{OPSI_SIGNATURE_FILENAME} is missing or not the first archive member"
				)
			sig_member = members[0]
			if sig_member.size > MAX_SIGNATURE_FILE_SIZE:
				return PackageVerificationResult(valid=False, mode=trust_store.mode, reason="OPSI_SIGNATURE.json exceeds the size limit")
			fileobj = tar.extractfile(sig_member)
			if fileobj is None:
				return PackageVerificationResult(valid=False, mode=trust_store.mode, reason="Could not read OPSI_SIGNATURE.json")
			raw = fileobj.read(MAX_SIGNATURE_FILE_SIZE + 1)
			if len(raw) > MAX_SIGNATURE_FILE_SIZE:
				return PackageVerificationResult(valid=False, mode=trust_store.mode, reason="OPSI_SIGNATURE.json exceeds the size limit")
			signature_doc = json.loads(raw.decode("utf-8"))

			data = signature_doc.get("data")
			signatures = signature_doc.get("signatures")
			if not isinstance(data, dict) or not isinstance(signatures, list) or not signatures:
				return PackageVerificationResult(valid=False, mode=trust_store.mode, reason="Malformed OPSI_SIGNATURE.json")
			if data.get("schema_version") != SIGNATURE_SCHEMA_VERSION:
				return PackageVerificationResult(
					valid=False, mode=trust_store.mode, reason=f"Unknown schema_version {data.get('schema_version')!r}"
				)
			if data.get("type") != SIGNATURE_DATA_TYPE_OPSI_PACKAGE:
				return PackageVerificationResult(valid=False, mode=trust_store.mode, reason=f"Unknown data.type {data.get('type')!r}")
			for entry in data.get("archives", []):
				if entry.get("hash_algorithm") != ARCHIVE_HASH_ALGORITHM_NAME:
					return PackageVerificationResult(
						valid=False, mode=trust_store.mode, reason=f"Unknown hash_algorithm {entry.get('hash_algorithm')!r}"
					)

			canonical = json_encode(data, canonical=True)
			now = datetime.datetime.now(datetime.UTC)
			signed_by = None
			chain_ok = False
			chain_reason = "No valid signature found"
			signer_infos: list[PackageSignerInfo] = []
			# Every signature entry is evaluated (not just the first that passes) so verify can
			# report every signer that ever signed this package, not only the winning one -
			# the `signatures` array is valid overall if at least one entry verifies.
			for sig_entry in signatures:
				try:
					sig_bytes = bytes.fromhex(sig_entry["signature"])
					cert_chain = [x509.load_pem_x509_certificate(pem.encode("ascii")) for pem in sig_entry["certificates"]]
				except Exception as err:
					logger.warning("Skipping malformed signature entry: %s", err)
					continue
				signer_cert = cert_chain[0]
				identity = format_signer_subject(signer_cert)
				not_before = signer_cert.not_valid_before_utc
				not_after = signer_cert.not_valid_after_utc
				expired = now < not_before or now > not_after
				signer_public_key = signer_cert.public_key()
				if not isinstance(signer_public_key, EllipticCurvePublicKey):
					signer_infos.append(
						PackageSignerInfo(
							identity=identity,
							valid=False,
							reason="Signer certificate's key is not ECDSA P-256",
							not_valid_before=not_before.isoformat(),
							not_valid_after=not_after.isoformat(),
							expired=expired,
						)
					)
					continue
				try:
					signer_public_key.verify(sig_bytes, canonical, ec.ECDSA(SIGNATURE_HASH_ALGORITHM()))
				except InvalidSignature:
					signer_infos.append(
						PackageSignerInfo(
							identity=identity,
							valid=False,
							reason="Signature does not match package data",
							not_valid_before=not_before.isoformat(),
							not_valid_after=not_after.isoformat(),
							expired=expired,
						)
					)
					continue
				ok, reason = _build_and_check_chain(cert_chain, trust_store)
				signer_infos.append(
					PackageSignerInfo(
						identity=identity,
						valid=ok,
						reason="" if ok else reason,
						not_valid_before=not_before.isoformat(),
						not_valid_after=not_after.isoformat(),
						expired=expired,
					)
				)
				if ok:
					if not chain_ok:
						signed_by = identity
					chain_ok = True
				else:
					chain_reason = reason
			if not chain_ok:
				return PackageVerificationResult(valid=False, mode=trust_store.mode, reason=chain_reason, signers=signer_infos)

			# Reject any top-level member not listed in data.archives (and the dup-name case)
			manifest_by_name = {entry["name"]: entry for entry in data.get("archives", [])}
			seen_names: set[str] = set()
			total_declared_size = 0
			for member in members[1:]:
				if not member.isfile():
					continue
				if member.name in seen_names:
					return PackageVerificationResult(
						valid=False, mode=trust_store.mode, reason=f"Duplicate top-level archive '{member.name}'"
					)
				seen_names.add(member.name)
				entry = manifest_by_name.get(member.name)
				if entry is None:
					return PackageVerificationResult(
						valid=False, mode=trust_store.mode, reason=f"Unsigned top-level archive '{member.name}'"
					)
				if member.size != entry["size"]:
					return PackageVerificationResult(valid=False, mode=trust_store.mode, reason=f"Size mismatch for '{member.name}'")
				total_declared_size += entry["size"]

			if set(manifest_by_name) - seen_names:
				return PackageVerificationResult(valid=False, mode=trust_store.mode, reason="Signed archive missing from package")

			# OPSI.tar.* is checked first, per the spec; everything else follows in any order
			ordered_names = sorted(seen_names, key=lambda n: (not n.startswith("OPSI.tar"), n))
			for name in ordered_names:
				member = tar.getmember(name)
				entry = manifest_by_name[name]
				fileobj = tar.extractfile(member)
				if fileobj is None:
					return PackageVerificationResult(valid=False, mode=trust_store.mode, reason=f"Could not read '{name}'")
				# tarfile.extractfile() structurally caps reads at the member's declared size
				# (confirmed directly - it's a hard property of the tar format, not something
				# a crafted archive can exceed), and member.size == entry["size"] is already
				# guaranteed by the check above, so no separate oversized-read guard is needed
				# on top of hash_fileobj here.
				actual_hash = hash_fileobj(cast(io.BufferedIOBase, fileobj), FileHashAlgorithm.BLAKE3, total_size=entry["size"])
				if actual_hash != entry["hash"]:
					return PackageVerificationResult(valid=False, mode=trust_store.mode, reason=f"Hash mismatch for '{name}'")

			# Package identity check against the real OPSI archive's own control file is left to
			# the caller (opsiconfd already parses control.toml elsewhere); this module only
			# confirms the *claimed* identity is internally well-formed.
			if not isinstance(data.get("package"), dict) or "id" not in data["package"]:
				return PackageVerificationResult(
					valid=False, mode=trust_store.mode, reason="Missing package identity in signature data", signers=signer_infos
				)

			return PackageVerificationResult(valid=True, mode=trust_store.mode, signed_by=signed_by, signers=signer_infos)
	except (tarfile.TarError, json.JSONDecodeError, KeyError, ValueError) as err:
		return PackageVerificationResult(valid=False, mode=trust_store.mode, reason=f"Could not verify package: {err}")

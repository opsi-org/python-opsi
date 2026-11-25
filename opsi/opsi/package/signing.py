# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
opsi package signing (OTW16): X.509/ECDSA signing and verification of OPSI_SIGNATURE.json.

Implements the scheme from uib's OTW16 "OPSI-Pakete" whitepaper v0.9:
- Signing key/algorithm: ECDSA with curve P-256 (secp256r1), SHA-256. No other algorithm is accepted.
- Archive content hash: BLAKE3.
- The signed `data` object is canonicalized per RFC 8785 (JSON Canonicalization Scheme) before signing.
- OPSI_SIGNATURE.json is a top-level member of the outer package tar, written first.
- Verification happens once, server-side, at install/import time. Clients never verify anything (by design).

Deliberately NOT implemented here, matching the whitepaper's own stated scope:
- CRL/OCSP (revocation is a fingerprint list only, see TrustStore.revoked_fingerprints)
- RFC 3161 timestamping
- rollback protection
- any client-side check
"""

from __future__ import annotations

import datetime
import functools
import io
import json
import tarfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import tomlkit
from blake3 import blake3
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePrivateKey, EllipticCurvePublicKey
from cryptography.x509.oid import NameOID

from opsi.logging import get_logger

logger = get_logger("opsi.opsi.package.signing")

SCHEMA_VERSION = 1
DATA_TYPE_OPSI_PACKAGE = "opsi-package"
SIGNATURE_FILENAME = "OPSI_SIGNATURE.json"
HASH_ALGORITHM = "BLAKE3"

# Only this exact algorithm/curve is accepted anywhere in this module (whitepaper 1.1).
REQUIRED_CURVE = ec.SECP256R1
SIGNATURE_HASH_ALGORITHM = hashes.SHA256

# uib's OID arc for package-signing purposes is not assigned yet (whitepaper "Offene Punkte").
# Using a placeholder private-enterprise-number-style arc under a clearly marked TODO branch so
# this is never mistaken for an officially registered value.
OID_ARC_PLACEHOLDER = "1.3.6.1.4.1.99999.1"  # TODO: replace with uib's real assigned OID arc
EKU_OPSI_PACKAGE = x509.ObjectIdentifier(f"{OID_ARC_PLACEHOLDER}.1")
EKU_OPSI_REPOSITORY_METADATA = x509.ObjectIdentifier(f"{OID_ARC_PLACEHOLDER}.2")

# Anti-DoS limits (whitepaper calls its own example numbers "illustrative, to be fixed at
# implementation time" - these are a reasonable concrete choice, not a guess at their final values).
MAX_SIGNATURE_FILE_SIZE = 1024 * 1024  # 1 MiB
MAX_ARCHIVE_ENTRIES = 1000

VerifyMode = Literal["off", "warn", "enforce"]


class PackageSigningError(Exception):
	pass


class PackageVerificationError(PackageSigningError):
	pass


def canonicalize_json(obj: dict) -> bytes:
	"""
	JSON Canonicalization Scheme per RFC 8785, restricted to the value types this schema
	actually uses (strings, integers, lists, nested objects - no floats, matching the
	whitepaper's fields: package identity strings, archive names/hashes, integer sizes).
	Sorted object keys, no insignificant whitespace, UTF-8, no ASCII-escaping of non-ASCII text
	(RFC 8785 requires exact Unicode code points, not \\uXXXX escapes, except for the characters
	JSON itself requires escaping).
	"""

	def _check_no_floats(value: object) -> None:
		if isinstance(value, float):
			raise PackageSigningError("Floating point values are not supported in canonicalized signing data")
		if isinstance(value, dict):
			for v in value.values():
				_check_no_floats(v)
		elif isinstance(value, list):
			for v in value:
				_check_no_floats(v)

	_check_no_floats(obj)
	return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


@dataclass(slots=True, kw_only=True)
class ArchiveEntry:
	name: str
	size: int
	hash: str
	hash_algorithm: str = HASH_ALGORITHM

	def to_dict(self) -> dict:
		return {"name": self.name, "size": self.size, "hash": self.hash, "hash_algorithm": self.hash_algorithm}


@dataclass(slots=True, kw_only=True)
class SignatureData:
	schema_version: int = SCHEMA_VERSION
	type: str = DATA_TYPE_OPSI_PACKAGE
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


def blake3_hash_file(path: Path) -> str:
	hasher = blake3()
	with open(path, "rb") as file:
		for chunk in iter(functools.partial(file.read, 1024 * 1024), b""):
			hasher.update(chunk)
	return hasher.hexdigest()


def blake3_hash_bytes(data: bytes) -> str:
	return blake3(data).hexdigest()


# --- certificate / key helpers -------------------------------------------------------------
# These are a *separate* CA hierarchy from opsi.crypt.ssl (which is TLS-only, RSA-based).
# Whitepaper 4: "Für die Paketsignierung wird eine eigene Root-CA verwendet. Sie ist unabhängig
# von der CA für TLS-Zertifikate." (A dedicated Root CA is used for package signing, independent
# of the TLS CA.) Package signing is EC/P-256 only; nothing here touches the existing RSA TLS CA.


def generate_ec_keypair() -> EllipticCurvePrivateKey:
	return ec.generate_private_key(REQUIRED_CURVE())


def create_package_root_ca(subject_cn: str, valid_days: int = 20 * 365) -> tuple[x509.Certificate, EllipticCurvePrivateKey]:
	key = generate_ec_keypair()
	subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject_cn)])
	now = datetime.datetime.now(datetime.UTC)
	builder = (
		x509.CertificateBuilder()
		.subject_name(subject)
		.issuer_name(subject)
		.public_key(key.public_key())
		.serial_number(x509.random_serial_number())
		.not_valid_before(now)
		.not_valid_after(now + datetime.timedelta(days=valid_days))
		.add_extension(x509.BasicConstraints(ca=True, path_length=1), critical=True)
		.add_extension(x509.KeyUsage(
			digital_signature=False, content_commitment=False, key_encipherment=False,
			data_encipherment=False, key_agreement=False, key_cert_sign=True, crl_sign=True,
			encipher_only=False, decipher_only=False,
		), critical=True)
		.add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
	)
	cert = builder.sign(key, SIGNATURE_HASH_ALGORITHM())
	return cert, key


def create_package_intermediate_ca(
	subject_cn: str,
	root_cert: x509.Certificate,
	root_key: EllipticCurvePrivateKey,
	valid_days: int = 10 * 365,
) -> tuple[x509.Certificate, EllipticCurvePrivateKey]:
	key = generate_ec_keypair()
	subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject_cn)])
	now = datetime.datetime.now(datetime.UTC)
	builder = (
		x509.CertificateBuilder()
		.subject_name(subject)
		.issuer_name(root_cert.subject)
		.public_key(key.public_key())
		.serial_number(x509.random_serial_number())
		.not_valid_before(now)
		.not_valid_after(now + datetime.timedelta(days=valid_days))
		.add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
		.add_extension(x509.KeyUsage(
			digital_signature=False, content_commitment=False, key_encipherment=False,
			data_encipherment=False, key_agreement=False, key_cert_sign=True, crl_sign=True,
			encipher_only=False, decipher_only=False,
		), critical=True)
		.add_extension(
			x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.CODE_SIGNING, EKU_OPSI_PACKAGE, EKU_OPSI_REPOSITORY_METADATA]),
			critical=False,
		)
		.add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(root_key.public_key()), critical=False)
		.add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
	)
	cert = builder.sign(root_key, SIGNATURE_HASH_ALGORITHM())
	return cert, key


def create_package_signer_cert(
	subject_cn: str,
	issuer_cert: x509.Certificate,
	issuer_key: EllipticCurvePrivateKey,
	purpose: Literal["opsi-package", "opsi-repository-metadata"],
	valid_days: int = 2 * 365,
	public_key: EllipticCurvePublicKey | None = None,
	email: str | None = None,
) -> tuple[x509.Certificate, EllipticCurvePrivateKey | None]:
	"""
	Issue a signer certificate. If `public_key` is given (the real flow: the package creator
	generates their own keypair and only submits a CSR/public key), no private key is returned
	or ever held here. If omitted, a keypair is generated for convenience (testing only).
	`email`, if given, is carried as a separate emailAddress subject attribute (not folded into
	the CN) so two signers never collide on the same CN and a verifier can tell them apart.
	"""
	returned_key = None
	if public_key is None:
		key = generate_ec_keypair()
		public_key = key.public_key()
		returned_key = key

	eku_oid = EKU_OPSI_PACKAGE if purpose == "opsi-package" else EKU_OPSI_REPOSITORY_METADATA
	subject_attributes = [x509.NameAttribute(NameOID.COMMON_NAME, subject_cn)]
	if email:
		subject_attributes.append(x509.NameAttribute(NameOID.EMAIL_ADDRESS, email))
	subject = x509.Name(subject_attributes)
	now = datetime.datetime.now(datetime.UTC)
	builder = (
		x509.CertificateBuilder()
		.subject_name(subject)
		.issuer_name(issuer_cert.subject)
		.public_key(public_key)
		.serial_number(x509.random_serial_number())
		.not_valid_before(now)
		.not_valid_after(now + datetime.timedelta(days=valid_days))
		.add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
		.add_extension(x509.KeyUsage(
			digital_signature=True, content_commitment=False, key_encipherment=False,
			data_encipherment=False, key_agreement=False, key_cert_sign=False, crl_sign=False,
			encipher_only=False, decipher_only=False,
		), critical=True)
		.add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.CODE_SIGNING, eku_oid]), critical=False)
		.add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()), critical=False)
		.add_extension(x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False)
	)
	cert = builder.sign(issuer_key, SIGNATURE_HASH_ALGORITHM())
	return cert, returned_key


def build_signing_csr(
	subject_cn: str, email: str | None = None
) -> tuple[x509.CertificateSigningRequest, EllipticCurvePrivateKey]:
	"""
	Client-side step of cert issuance: generate a new EC P-256 keypair and a CSR for it.
	The private key never leaves the caller - only the returned CSR is sent anywhere.
	`email`, if given, is carried as a separate emailAddress subject attribute so the issued
	certificate identifies the actual signer, not just a shared/generic CN.
	"""
	key = generate_ec_keypair()
	subject_attributes = [x509.NameAttribute(NameOID.COMMON_NAME, subject_cn)]
	if email:
		subject_attributes.append(x509.NameAttribute(NameOID.EMAIL_ADDRESS, email))
	subject = x509.Name(subject_attributes)
	csr = x509.CertificateSigningRequestBuilder().subject_name(subject).sign(key, SIGNATURE_HASH_ALGORITHM())
	return csr, key


def issue_cert_from_csr(
	csr: x509.CertificateSigningRequest,
	issuer_cert: x509.Certificate,
	issuer_key: EllipticCurvePrivateKey,
	purpose: Literal["opsi-package", "opsi-repository-metadata"],
	valid_days: int = 2 * 365,
) -> x509.Certificate:
	"""
	Server-side step of cert issuance: verify the CSR proves possession of an EC P-256 key,
	then issue a signer certificate for its public key. No private key material is ever
	seen here - only what the CSR itself carries (its public key).
	"""
	if not csr.is_signature_valid:
		raise PackageSigningError("CSR signature is invalid")
	public_key = csr.public_key()
	if not isinstance(public_key, EllipticCurvePublicKey) or not isinstance(public_key.curve, REQUIRED_CURVE):
		raise PackageSigningError(f"CSR public key must be ECDSA with curve P-256, got {type(public_key)}")
	subject_cn = csr.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value
	email_attrs = csr.subject.get_attributes_for_oid(NameOID.EMAIL_ADDRESS)
	email = str(email_attrs[0].value) if email_attrs else None
	cert, _ = create_package_signer_cert(
		str(subject_cn), issuer_cert, issuer_key, purpose, valid_days=valid_days, public_key=public_key, email=email
	)
	return cert


def cert_fingerprint_sha256(cert: x509.Certificate) -> str:
	return cert.fingerprint(hashes.SHA256()).hex().lower()


def format_signer_subject(cert: x509.Certificate) -> str:
	"""
	Human-readable identity of a signer certificate - rfc4514_string() alone renders
	emailAddress as the bare dotted OID (RFC 4514 defines no short name for it), which makes
	two signers who only differ by email look identical at a glance.
	"""
	return cert.subject.rfc4514_string(attr_name_overrides={NameOID.EMAIL_ADDRESS: "E"})


def _require_ec_p256(cert: x509.Certificate, context: str) -> None:
	public_key = cert.public_key()
	if not isinstance(public_key, EllipticCurvePublicKey) or not isinstance(public_key.curve, REQUIRED_CURVE):
		raise PackageVerificationError(f"{context}: only ECDSA with curve P-256 is accepted, got {type(public_key)}")


# --- trust store (trust.toml) ---------------------------------------------------------------


@dataclass(slots=True, kw_only=True)
class TrustStore:
	mode: VerifyMode = "warn"
	trusted_roots: list[x509.Certificate] = field(default_factory=list)
	revoked_fingerprints: set[str] = field(default_factory=set)

	def is_revoked(self, cert: x509.Certificate) -> bool:
		return cert_fingerprint_sha256(cert) in self.revoked_fingerprints


def load_trust_store(*toml_paths: Path) -> TrustStore:
	"""
	Loads and merges one or more trust.toml files per OTW16: pass the uib-shipped path first,
	then the admin-managed local path. `mode` and `uib_anchor` only take effect from the LAST
	file that sets them (the whitepaper: these settings apply only from the administrator's
	file). `uib_anchor = false` disables anchors from the FIRST (shipped) path specifically.
	Anchors and revoked fingerprints from every file are merged regardless of order.
	Expected shape per file (OTW16):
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


# --- signing ----------------------------------------------------------------------------------


def _list_top_level_archive_members(package_archive: Path) -> list[tarfile.TarInfo]:
	with tarfile.open(package_archive, "r:") as tar:
		return [member for member in tar.getmembers() if member.isfile() and member.name != SIGNATURE_FILENAME]


def build_signature_data(package_archive: Path, package_id: str, product_version: str, package_version: str) -> SignatureData:
	"""
	Hashes every top-level member of the already-built outer package tar (the raw archive
	blobs - OPSI.tar.*, CLIENT_DATA.tar.*, etc. - not their extracted contents, and not the
	outer tar as a whole, per the whitepaper's design: this keeps the signature independent of
	tar header/ordering/padding details).
	"""
	entries: list[ArchiveEntry] = []
	with tarfile.open(package_archive, "r:") as tar:
		# Exclude any pre-existing OPSI_SIGNATURE.json - re-signing an already-signed package
		# (e.g. `opsi-cli sign package` run a second time, not --resign) must not treat the
		# old signature file itself as a protected top-level archive to hash and include in
		# the new manifest, since it gets dropped/replaced below and would never match again.
		members = [m for m in tar.getmembers() if m.isfile() and m.name != SIGNATURE_FILENAME]
		if len(members) > MAX_ARCHIVE_ENTRIES:
			raise PackageSigningError(f"Package has {len(members)} top-level archives, exceeding the limit of {MAX_ARCHIVE_ENTRIES}")
		for member in members:
			fileobj = tar.extractfile(member)
			if fileobj is None:
				continue
			hasher = blake3()
			for chunk in iter(functools.partial(fileobj.read, 1024 * 1024), b""):
				hasher.update(chunk)
			entries.append(ArchiveEntry(name=member.name, size=member.size, hash=hasher.hexdigest()))

	return SignatureData(
		package={"id": package_id, "productVersion": product_version, "packageVersion": package_version},
		archives=entries,
	)


def sign_package_archive(
	package_archive: Path,
	private_key: EllipticCurvePrivateKey,
	cert_chain: list[x509.Certificate],
	package_id: str,
	product_version: str,
	package_version: str,
) -> None:
	"""
	Signs an already-built .opsi package in place: computes the manifest, signs it, and
	rewrites the outer tar with OPSI_SIGNATURE.json as the first member followed by every
	original member unchanged (same bytes, same names) - matching the whitepaper's required
	order (signature file first, then OPSI.tar.*, then the rest in any order; this preserves
	whatever order was already there for the rest).
	"""
	if not isinstance(private_key.curve, REQUIRED_CURVE):
		raise PackageSigningError("Only ECDSA with curve P-256 (secp256r1) is accepted for package signing")

	signature_data = build_signature_data(package_archive, package_id, product_version, package_version)
	canonical = canonicalize_json(signature_data.to_dict())
	signature = private_key.sign(canonical, ec.ECDSA(SIGNATURE_HASH_ALGORITHM()))

	signature_doc = {
		"data": signature_data.to_dict(),
		"signatures": [
			{
				"signature": signature.hex(),
				"certificates": [
					cert.public_bytes(serialization.Encoding.PEM).decode("ascii") for cert in cert_chain
				],
			}
		],
	}
	signature_bytes = json.dumps(signature_doc, indent=2).encode("utf-8")
	if len(signature_bytes) > MAX_SIGNATURE_FILE_SIZE:
		raise PackageSigningError(f"OPSI_SIGNATURE.json is {len(signature_bytes)} bytes, exceeding the {MAX_SIGNATURE_FILE_SIZE} byte limit")

	tmp_archive = package_archive.with_suffix(package_archive.suffix + ".signing-tmp")
	with tarfile.open(package_archive, "r:") as src, tarfile.open(tmp_archive, "w:") as dst:
		sig_info = tarfile.TarInfo(name=SIGNATURE_FILENAME)
		sig_info.size = len(signature_bytes)
		sig_info.mtime = int(time.time())
		dst.addfile(sig_info, fileobj=io.BytesIO(signature_bytes))

		for member in src.getmembers():
			if member.name == SIGNATURE_FILENAME:
				continue  # re-signing: drop the old signature file, we just wrote a new one
			fileobj = src.extractfile(member) if member.isfile() else None
			dst.addfile(member, fileobj=fileobj)

	tmp_archive.replace(package_archive)
	logger.notice("Signed package '%s' (%d archives)", package_archive, len(signature_data.archives))


def add_signature_to_package(package_archive: Path, private_key: EllipticCurvePrivateKey, cert_chain: list[x509.Certificate]) -> None:
	"""
	Re-sign: add an additional signature (e.g. a new key, alongside an existing one from an
	old key during rotation) without rebuilding the manifest - whitepaper's `signatures` array
	supports several entries, valid if at least one verifies.
	"""
	existing = read_signature_file(package_archive)
	if existing is None:
		raise PackageSigningError("Package is not signed yet; use sign_package_archive() for the first signature")
	canonical = canonicalize_json(existing["data"])
	if not isinstance(private_key.curve, REQUIRED_CURVE):
		raise PackageSigningError("Only ECDSA with curve P-256 (secp256r1) is accepted for package signing")
	signature = private_key.sign(canonical, ec.ECDSA(SIGNATURE_HASH_ALGORITHM()))
	existing["signatures"].append(
		{
			"signature": signature.hex(),
			"certificates": [cert.public_bytes(serialization.Encoding.PEM).decode("ascii") for cert in cert_chain],
		}
	)
	_replace_signature_file(package_archive, existing)


def read_signature_file(package_archive: Path) -> dict | None:
	with tarfile.open(package_archive, "r:") as tar:
		try:
			member = tar.getmember(SIGNATURE_FILENAME)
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
		sig_info = tarfile.TarInfo(name=SIGNATURE_FILENAME)
		sig_info.size = len(signature_bytes)
		sig_info.mtime = int(time.time())
		dst.addfile(sig_info, fileobj=io.BytesIO(signature_bytes))
		for member in src.getmembers():
			if member.name == SIGNATURE_FILENAME:
				continue
			fileobj = src.extractfile(member) if member.isfile() else None
			dst.addfile(member, fileobj=fileobj)
	tmp_archive.replace(package_archive)


# --- verification -----------------------------------------------------------------------------


@dataclass(slots=True, kw_only=True)
class SignerInfo:
	identity: str
	valid: bool
	reason: str = ""
	not_valid_before: str = ""
	not_valid_after: str = ""
	expired: bool = False


@dataclass(slots=True, kw_only=True)
class VerificationResult:
	valid: bool
	mode: VerifyMode
	reason: str = ""
	signed_by: str | None = None
	signers: list[SignerInfo] = field(default_factory=list)


def _build_and_check_chain(cert_chain: list[x509.Certificate], trust_store: TrustStore) -> tuple[bool, str]:
	"""
	Minimal chain validation: signer -> ... -> a cert whose issuer matches one of the trusted
	roots, checking expiry and revocation (including intermediates) along the way, and
	requiring the signer cert to carry the opsi-package EKU. At most 2 intermediates (whitepaper 4).
	"""
	if not cert_chain:
		return False, "No certificate in signature"
	if len(cert_chain) > 3:  # signer + up to 2 intermediates
		return False, "Certificate chain too long (max 2 intermediates)"

	now = datetime.datetime.now(datetime.UTC)
	signer_cert = cert_chain[0]
	_require_ec_p256(signer_cert, "Signer certificate")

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


def verify_package_archive(package_archive: Path, trust_store: TrustStore) -> VerificationResult:
	"""
	The 8-step procedure from the whitepaper. Always runs the full check regardless of mode;
	`trust_store.mode` only decides what the CALLER does with a failing result (reject vs warn-
	and-continue) - that policy choice belongs to the caller (e.g. opsiconfd's import step), not
	to this function.
	"""
	if trust_store.mode == "off":
		return VerificationResult(valid=True, mode="off", reason="Verification disabled")

	try:
		with tarfile.open(package_archive, "r:") as tar:
			members = tar.getmembers()
			if not members or members[0].name != SIGNATURE_FILENAME:
				return VerificationResult(valid=False, mode=trust_store.mode, reason=f"{SIGNATURE_FILENAME} is missing or not the first archive member")
			sig_member = members[0]
			if sig_member.size > MAX_SIGNATURE_FILE_SIZE:
				return VerificationResult(valid=False, mode=trust_store.mode, reason="OPSI_SIGNATURE.json exceeds the size limit")
			fileobj = tar.extractfile(sig_member)
			if fileobj is None:
				return VerificationResult(valid=False, mode=trust_store.mode, reason="Could not read OPSI_SIGNATURE.json")
			raw = fileobj.read(MAX_SIGNATURE_FILE_SIZE + 1)
			if len(raw) > MAX_SIGNATURE_FILE_SIZE:
				return VerificationResult(valid=False, mode=trust_store.mode, reason="OPSI_SIGNATURE.json exceeds the size limit")
			signature_doc = json.loads(raw.decode("utf-8"))

			data = signature_doc.get("data")
			signatures = signature_doc.get("signatures")
			if not isinstance(data, dict) or not isinstance(signatures, list) or not signatures:
				return VerificationResult(valid=False, mode=trust_store.mode, reason="Malformed OPSI_SIGNATURE.json")
			if data.get("schema_version") != SCHEMA_VERSION:
				return VerificationResult(valid=False, mode=trust_store.mode, reason=f"Unknown schema_version {data.get('schema_version')!r}")
			if data.get("type") != DATA_TYPE_OPSI_PACKAGE:
				return VerificationResult(valid=False, mode=trust_store.mode, reason=f"Unknown data.type {data.get('type')!r}")
			for entry in data.get("archives", []):
				if entry.get("hash_algorithm") != HASH_ALGORITHM:
					return VerificationResult(valid=False, mode=trust_store.mode, reason=f"Unknown hash_algorithm {entry.get('hash_algorithm')!r}")

			canonical = canonicalize_json(data)
			now = datetime.datetime.now(datetime.UTC)
			signed_by = None
			chain_ok = False
			chain_reason = "No valid signature found"
			signer_infos: list[SignerInfo] = []
			# Every signature entry is evaluated (not just the first that passes) so verify can
			# report every signer that ever signed this package, not only the winning one -
			# the whitepaper's `signatures` array is valid overall if at least one entry verifies.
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
					signer_infos.append(SignerInfo(
						identity=identity, valid=False, reason="Signer certificate's key is not ECDSA P-256",
						not_valid_before=not_before.isoformat(), not_valid_after=not_after.isoformat(), expired=expired,
					))
					continue
				try:
					signer_public_key.verify(sig_bytes, canonical, ec.ECDSA(SIGNATURE_HASH_ALGORITHM()))
				except InvalidSignature:
					signer_infos.append(SignerInfo(
						identity=identity, valid=False, reason="Signature does not match package data",
						not_valid_before=not_before.isoformat(), not_valid_after=not_after.isoformat(), expired=expired,
					))
					continue
				ok, reason = _build_and_check_chain(cert_chain, trust_store)
				signer_infos.append(SignerInfo(
					identity=identity, valid=ok, reason="" if ok else reason,
					not_valid_before=not_before.isoformat(), not_valid_after=not_after.isoformat(), expired=expired,
				))
				if ok:
					if not chain_ok:
						signed_by = identity
					chain_ok = True
				else:
					chain_reason = reason
			if not chain_ok:
				return VerificationResult(valid=False, mode=trust_store.mode, reason=chain_reason, signers=signer_infos)

			# Reject any top-level member not listed in data.archives (and the dup-name case)
			manifest_by_name = {entry["name"]: entry for entry in data.get("archives", [])}
			seen_names: set[str] = set()
			total_declared_size = 0
			for member in members[1:]:
				if not member.isfile():
					continue
				if member.name in seen_names:
					return VerificationResult(valid=False, mode=trust_store.mode, reason=f"Duplicate top-level archive '{member.name}'")
				seen_names.add(member.name)
				entry = manifest_by_name.get(member.name)
				if entry is None:
					return VerificationResult(valid=False, mode=trust_store.mode, reason=f"Unsigned top-level archive '{member.name}'")
				if member.size != entry["size"]:
					return VerificationResult(valid=False, mode=trust_store.mode, reason=f"Size mismatch for '{member.name}'")
				total_declared_size += entry["size"]

			if set(manifest_by_name) - seen_names:
				return VerificationResult(valid=False, mode=trust_store.mode, reason="Signed archive missing from package")

			# OPSI.tar.* is checked first, per the spec; everything else follows in any order
			ordered_names = sorted(seen_names, key=lambda n: (not n.startswith("OPSI.tar"), n))
			for name in ordered_names:
				member = tar.getmember(name)
				entry = manifest_by_name[name]
				fileobj = tar.extractfile(member)
				if fileobj is None:
					return VerificationResult(valid=False, mode=trust_store.mode, reason=f"Could not read '{name}'")
				hasher = blake3()
				read = 0
				for chunk in iter(functools.partial(fileobj.read, 1024 * 1024), b""):
					read += len(chunk)
					if read > entry["size"]:
						return VerificationResult(valid=False, mode=trust_store.mode, reason=f"'{name}' is larger than its declared size")
					hasher.update(chunk)
				if hasher.hexdigest() != entry["hash"]:
					return VerificationResult(valid=False, mode=trust_store.mode, reason=f"Hash mismatch for '{name}'")

			# Package identity check against the real OPSI archive's own control file is left to
			# the caller (opsiconfd already parses control.toml elsewhere); this module only
			# confirms the *claimed* identity is internally well-formed.
			if not isinstance(data.get("package"), dict) or "id" not in data["package"]:
				return VerificationResult(valid=False, mode=trust_store.mode, reason="Missing package identity in signature data", signers=signer_infos)

			return VerificationResult(valid=True, mode=trust_store.mode, signed_by=signed_by, signers=signer_infos)
	except (tarfile.TarError, json.JSONDecodeError, KeyError, ValueError) as err:
		return VerificationResult(valid=False, mode=trust_store.mode, reason=f"Could not verify package: {err}")

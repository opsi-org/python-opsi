# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
Signing and verification of signature documents, independent of the signed object.

A signature document is `{"data": {...}, "signatures": [{"type": "x509", "signer": "...", "signature_algorithm": "ECDSA-SHA256", "certificates": ["<pem>", ...], "value": "<base64>"}]}`.
`data` is canonicalized per RFC 8785 (JSON Canonicalization Scheme) before signing.
It names its purpose in `data.type`, for example a package or repository metadata.
The verifier requires the extended key usage that matches this purpose in the signer certificate.

Only the methods `ML-DSA-87` and `ECDSA-SHA384` (P-384) are accepted, see `SigningAlgorithm`.
Certificate and CSR creation and generic certificate utilities live in `opsi.crypt.ssl`.
Revocation is a fingerprint list only (no CRL/OCSP), there is no timestamping and no rollback protection.
"""

from __future__ import annotations

import base64
import datetime
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization

from opsi.crypt.signing._algorithm import (
	SigningAlgorithm,
	SigningPrivateKey,
	get_key_algorithm,
	is_allowed_certificate_signature,
	is_issued_by,
	verify_data,
)
from opsi.crypt.signing._signer import Signer, as_signer
from opsi.crypt.signing._trust import SigningError, TrustStore
from opsi.crypt.ssl import cert_fingerprint_sha256, format_signer_name, format_signer_subject
from opsi.logging import get_logger
from opsi.serialization import json_encode

if TYPE_CHECKING:
	from collections.abc import Iterator

	from cryptography.x509 import Certificate

logger = get_logger("opsi.crypt.signing")

SIGNING_SCHEMA_VERSION = 1
SIGNING_SIGNATURE_TYPE = "x509"
SIGNING_MAX_INTERMEDIATE_CERTS = 2
SIGNING_EXPIRY_WARNING_DAYS = 30

# The OIDs are below the private enterprise number of uib (IANA 23807). 1.3.6.1.4.1.23807.1 is the arc
# of opsi and .1 below it holds the extended key usages for signing, see signing-trust.md of opsi-spec.
_OID_ARC_OPSI = "1.3.6.1.4.1.23807.1"
EKU_OPSI_PACKAGE = x509.ObjectIdentifier(f"{_OID_ARC_OPSI}.1.1")
EKU_OPSI_REPOSITORY_METADATA = x509.ObjectIdentifier(f"{_OID_ARC_OPSI}.1.2")


@dataclass(slots=True, kw_only=True)
class SignerInfo:
	"""Result of the verification of one signature entry."""

	identity: str
	valid: bool
	reason: str = ""
	not_valid_before: str = ""
	not_valid_after: str = ""
	expired: bool = False
	fingerprint_sha256: str = ""
	signature_algorithm: str = ""


@dataclass(slots=True, kw_only=True)
class SignatureVerification:
	"""
	Result of the verification of a signature document.

	Attributes
	----------
	valid : bool
		`True` if at least one signature entry is completely verified.
	reason : str
		Why the verification failed. Empty if valid.
	signed_by : str | None
		Identity of the first signer with a completely verified signature.
	signers : list[SignerInfo]
		Result for every signature entry, not only for the valid ones.
	"""

	valid: bool
	reason: str = ""
	signed_by: str | None = None
	signers: list[SignerInfo] = field(default_factory=list)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
	result: dict[str, Any] = {}
	for key, value in pairs:
		if key in result:
			raise ValueError(f"Duplicate key '{key}' in JSON object")
		result[key] = value
	return result


def parse_signature_document(raw: bytes | str) -> dict[str, Any]:
	"""
	Parse a signature document strictly.

	Raises
	------
	ValueError
		If the document is not valid JSON or has a duplicate key in an object.
	TypeError
		If the document is not a JSON object.
	"""
	document = json.loads(raw, object_pairs_hook=_reject_duplicate_keys)
	if not isinstance(document, dict):
		raise TypeError("Signature document is not a JSON object")
	return document


def _signature_entry(data: dict[str, Any], key_or_signer: SigningPrivateKey | Signer, cert_chain: list[Certificate]) -> dict[str, Any]:
	signer = as_signer(key_or_signer)
	signature = signer.sign(json_encode(data, canonical=True))
	return {
		"type": SIGNING_SIGNATURE_TYPE,
		"signer": format_signer_subject(cert_chain[0]) if cert_chain else "",
		"signature_algorithm": signer.algorithm.value,
		"certificates": [cert.public_bytes(serialization.Encoding.PEM).decode("ascii") for cert in cert_chain],
		"value": base64.b64encode(signature).decode("ascii"),
	}


def create_signature_document(
	data: dict[str, Any], key_or_signer: SigningPrivateKey | Signer, cert_chain: list[Certificate]
) -> dict[str, Any]:
	"""
	Sign `data` and return the signature document.

	The certificate chain is not checked, see `check_signer_for_signing` and `check_signature_entry`.

	Parameters
	----------
	data : dict
		The data to sign. It is canonicalized before signing.
	key_or_signer : SigningPrivateKey | Signer
		Signing key or signer. Only `ML-DSA-87` and ECDSA with the curve P-384 are accepted.
	cert_chain : list[Certificate]
		Certificate chain of the signer, signer certificate first.

	Raises
	------
	TypeError
		If the key is not of an allowed method.
	SigningError
		If the signer fails.
	"""
	return {"data": data, "signatures": [_signature_entry(data, key_or_signer, cert_chain)]}


def _entry_signer_key(entry: dict[str, Any]) -> tuple[str, str, str]:
	"""(subject, issuer, method) identity used to decide whether one signature entry replaces another."""
	issuer = ""
	certificates = entry.get("certificates") or []
	if certificates:
		issuer = format_signer_name(x509.load_pem_x509_certificate(certificates[0].encode("ascii")).issuer)
	return (entry.get("signer", ""), issuer, entry.get("signature_algorithm", ""))


def add_signature_to_document(
	signature_document: dict[str, Any], key_or_signer: SigningPrivateKey | Signer, cert_chain: list[Certificate]
) -> None:
	"""
	Add a signature of the existing `data` to `signature_document` in place.

	This allows several signers, for example a new key next to an old one during key rotation.
	An existing entry from the same signer (subject, issuer) and method is replaced instead of
	duplicated, so re-signing with the same identity does not accumulate stale entries.

	Raises
	------
	TypeError
		If the key is not of an allowed method.
	SigningError
		If the signer fails.
	"""
	new_entry = _signature_entry(signature_document["data"], key_or_signer, cert_chain)
	new_key = _entry_signer_key(new_entry)
	signature_document["signatures"] = [entry for entry in signature_document["signatures"] if _entry_signer_key(entry) != new_key]
	signature_document["signatures"].append(new_entry)


@dataclass(slots=True, kw_only=True)
class SignerValidity:
	"""
	Until when a signer certificate chain can be used for signatures.

	Attributes
	----------
	identity : str
		Identity of the signer.
	valid_until : datetime
		The end of the validity of the first certificate of the chain that expires.
	expires_soon : bool
		`True` if `valid_until` is less than `SIGNING_EXPIRY_WARNING_DAYS` days away.
	"""

	identity: str
	valid_until: datetime.datetime
	expires_soon: bool


@dataclass(slots=True, kw_only=True)
class SignerCertificateInfo:
	"""
	What identifies a signer certificate and how long it is valid.

	Attributes
	----------
	identity : str
		The subject, see `format_signer_name`.
	issuer : str
		The issuer, as written in the certificate.
	algorithm : SigningAlgorithm | None
		The method of the key of the certificate, `None` if it is not an allowed one.
	not_valid_before : datetime
		The start of the validity.
	not_valid_after : datetime
		The end of the validity.
	fingerprint : str
		The SHA-256 fingerprint of the certificate, lower case hex, as used in the revocation list.
	"""

	identity: str
	issuer: str
	algorithm: SigningAlgorithm | None
	not_valid_before: datetime.datetime
	not_valid_after: datetime.datetime
	fingerprint: str


def describe_signer_certificate(cert: Certificate) -> SignerCertificateInfo:
	"""Return the identity, issuer, method, validity and fingerprint of `cert` for display."""
	return SignerCertificateInfo(
		identity=format_signer_subject(cert),
		issuer=format_signer_name(cert.issuer),
		algorithm=get_key_algorithm(cert.public_key()),
		not_valid_before=cert.not_valid_before_utc,
		not_valid_after=cert.not_valid_after_utc,
		fingerprint=cert_fingerprint_sha256(cert),
	)


def check_signer_for_signing(cert_chain: list[Certificate], required_eku: x509.ObjectIdentifier) -> SignerValidity:
	"""
	Check that the signer certificate can be used for a signature now.

	The signer certificate has to be an end entity certificate that is allowed to sign and carries
	`codeSigning` and `required_eku`, and every certificate of the chain has to be valid now. A warning
	is logged if the chain expires within `SIGNING_EXPIRY_WARNING_DAYS` days.

	Raises
	------
	SigningError
		If the signer certificate cannot be used for a signature.
	"""
	if not cert_chain:
		raise SigningError("No signer certificate")
	if len(cert_chain) > SIGNING_MAX_INTERMEDIATE_CERTS + 1:
		raise SigningError(f"Too many certificates (max {SIGNING_MAX_INTERMEDIATE_CERTS + 1})")
	if reason := _check_signer_certificate(cert_chain[0], required_eku):
		raise SigningError(reason)
	now = datetime.datetime.now(datetime.UTC)
	for cert in cert_chain:
		if cert.not_valid_before_utc > now or cert.not_valid_after_utc < now:
			raise SigningError(
				f"Certificate '{cert.subject.rfc4514_string()}' is not currently valid "
				f"(from {cert.not_valid_before_utc.isoformat()} to {cert.not_valid_after_utc.isoformat()})"
			)
	valid_until = min(cert.not_valid_after_utc for cert in cert_chain)
	identity = format_signer_subject(cert_chain[0])
	expires_soon = valid_until - now < datetime.timedelta(days=SIGNING_EXPIRY_WARNING_DAYS)
	if expires_soon:
		logger.warning(
			"The signer certificate chain of '%s' expires on %s, new signatures are usable only until then",
			identity,
			valid_until.isoformat(),
		)
	return SignerValidity(identity=identity, valid_until=valid_until, expires_soon=expires_soon)


def check_signature_entry(entry: dict[str, Any], data: dict[str, Any]) -> None:
	"""
	Check that the signature of a new entry verifies with the signer certificate of the entry.

	It shows that the key belongs to the certificate and that the key source returned a valid signature.

	Raises
	------
	SigningError
		If the signature does not verify.
	"""
	try:
		signature = base64.b64decode(entry["value"], validate=True)
		signer_public_key = x509.load_pem_x509_certificate(entry["certificates"][0].encode("ascii")).public_key()
		algorithm = entry["signature_algorithm"]
	except Exception as err:
		raise SigningError(f"The signature entry is not valid: {err}") from err
	key_algorithm = get_key_algorithm(signer_public_key)
	if key_algorithm != algorithm:
		raise SigningError(f"The key of the signer certificate ({key_algorithm}) is of another method than the signer ({algorithm})")
	try:
		verify_data(signer_public_key, signature, json_encode(data, canonical=True))
	except InvalidSignature as err:
		raise SigningError(
			"The signature does not match the signer certificate: the private key does not belong to the certificate "
			"or the key source returned an invalid signature"
		) from err


def _find_paths(path: list[Certificate], intermediates: list[Certificate], anchors: list[Certificate]) -> Iterator[list[Certificate]]:
	"""Yield all paths from the last certificate of `path` to a trust anchor."""
	current = path[-1]
	for anchor in anchors:
		if is_issued_by(current, anchor):
			yield [*path, anchor]
	for intermediate in intermediates:
		if all(intermediate is not cert for cert in path) and is_issued_by(current, intermediate):
			yield from _find_paths([*path, intermediate], intermediates, anchors)


def _get_extension(cert: Certificate, extension_class: type[x509.ExtensionType]) -> Any:
	try:
		return cert.extensions.get_extension_for_class(extension_class).value
	except x509.ExtensionNotFound:
		return None


def _check_signer_certificate(cert: Certificate, required_eku: x509.ObjectIdentifier) -> str:
	if get_key_algorithm(cert.public_key()) is None:
		return "Signer certificate's key is not of an allowed method"
	basic_constraints = _get_extension(cert, x509.BasicConstraints)
	if basic_constraints is not None and basic_constraints.ca:
		return "Signer certificate must not be a CA"
	key_usage = _get_extension(cert, x509.KeyUsage)
	if key_usage is None or not key_usage.digital_signature:
		return "Signer certificate is not allowed to create digital signatures"
	eku = _get_extension(cert, x509.ExtendedKeyUsage)
	if eku is None:
		return "Signer certificate has no Extended Key Usage extension"
	if x509.OID_CODE_SIGNING not in eku or required_eku not in eku:
		return "Signer certificate is not authorized for this type of signature"
	return ""


def _check_ca_certificate(cert: Certificate, cas_below: int, required_eku: x509.ObjectIdentifier) -> str:
	basic_constraints = _get_extension(cert, x509.BasicConstraints)
	if basic_constraints is None or not basic_constraints.ca:
		return "is not a CA"
	if basic_constraints.path_length is not None and basic_constraints.path_length < cas_below:
		return "exceeds its path length"
	key_usage = _get_extension(cert, x509.KeyUsage)
	if key_usage is None or not key_usage.key_cert_sign:
		return "is not allowed to sign certificates"
	eku = _get_extension(cert, x509.ExtendedKeyUsage)
	if eku is not None and required_eku not in eku:
		return "is not authorized for this type of signature"
	return ""


def check_ca_for_issuing(cert: Certificate, required_eku: x509.ObjectIdentifier) -> str:
	"""
	Check that `cert` may be used to issue a signer certificate directly (see `signing-issuance.md` of opsi-spec).

	The certificate has to be valid now, have `CA:TRUE` with a path length of exactly 0 (so it cannot
	issue another CA below it), and be allowed to sign certificates (`keyCertSign`) for `codeSigning`
	and `required_eku`.

	Returns
	-------
	str : The reason why `cert` cannot be used. Empty if it can.
	"""
	now = datetime.datetime.now(datetime.UTC)
	if cert.not_valid_before_utc > now or cert.not_valid_after_utc < now:
		return "is not currently valid"
	if get_key_algorithm(cert.public_key()) is None:
		return f"key is not of an allowed method: {', '.join(SigningAlgorithm)}"
	basic_constraints = _get_extension(cert, x509.BasicConstraints)
	if basic_constraints is None or not basic_constraints.ca:
		return "is not a CA"
	if basic_constraints.path_length != 0:
		return "must have a path length of 0 to issue signer certificates directly"
	key_usage = _get_extension(cert, x509.KeyUsage)
	if key_usage is None or not key_usage.key_cert_sign:
		return "is not allowed to sign certificates"
	eku = _get_extension(cert, x509.ExtendedKeyUsage)
	if eku is None or x509.OID_CODE_SIGNING not in eku or required_eku not in eku:
		return "is not authorized for this type of signature"
	return ""


def _check_certificate_path(path: list[Certificate], trust_store: TrustStore, required_eku: x509.ObjectIdentifier) -> str:
	"""Check the validity, the revocation and the constraints of a path from the signer to a trust anchor."""
	now = datetime.datetime.now(datetime.UTC)
	for index, cert in enumerate(path):
		name = f"Certificate '{cert.subject.rfc4514_string()}'"
		if trust_store.is_revoked(cert):
			return f"{name} is revoked"
		if cert.not_valid_before_utc > now or cert.not_valid_after_utc < now:
			return f"{name} is not currently valid"
		is_anchor = index == len(path) - 1
		if not is_anchor:
			issuer = path[index + 1]
			if cert.not_valid_before_utc < issuer.not_valid_before_utc or cert.not_valid_after_utc > issuer.not_valid_after_utc:
				return f"{name} is valid longer than its issuer"
			if not is_allowed_certificate_signature(cert, issuer):
				return f"{name} is signed with a method that is not allowed"
		if index > 0 and (reason := _check_ca_certificate(cert, index - 1, required_eku)):
			return f"{name} {reason}"
	return ""


def _check_certificate_chain(cert_chain: list[Certificate], trust_store: TrustStore, required_eku: x509.ObjectIdentifier) -> str:
	"""
	Validate the certificate chain of a signature.

	The first certificate is the signer. The others only help to build the path to a trust anchor of
	the trust store and can be in any order. Self-issued certificates in the list (roots) are ignored.
	Trust results only from a path to a trust anchor. Every certificate of the path is checked for
	validity (also within the validity of its issuer), revocation and its constraints (CA, path
	length, key usage, extended key usage).

	Returns
	-------
	str : The reason why the chain is not valid. Empty if it is valid.
	"""
	if not cert_chain:
		return "No certificate in signature"
	if len(cert_chain) > SIGNING_MAX_INTERMEDIATE_CERTS + 1:
		return f"Too many certificates in signature (max {SIGNING_MAX_INTERMEDIATE_CERTS + 1})"

	signer_cert, *others = cert_chain
	if reason := _check_signer_certificate(signer_cert, required_eku):
		return reason
	intermediates = [cert for cert in others if cert.issuer != cert.subject]

	reason = "Certificate chain does not lead to a trusted root"
	for path in _find_paths([signer_cert], intermediates, trust_store.trusted_roots):
		path_reason = _check_certificate_path(path, trust_store, required_eku)
		if not path_reason:
			return ""
		reason = path_reason
	return reason


def verify_signature_document(
	signature_document: dict[str, Any], trust_store: TrustStore, *, data_type: str, required_eku: x509.ObjectIdentifier
) -> SignatureVerification:
	"""
	Verify the envelope of a signature document: `data.schema_version`, `data.type`, signatures and certificates.

	Every signature entry is evaluated, so that all signers are reported. The document is valid
	if at least one entry verifies and, if `trust_store.required_methods` is set, at least one valid entry exists per required method. The content of `data` beyond `schema_version` and `type` is not checked.
	`trust_store.mode` is not evaluated: the caller decides what to do with a failed verification.

	Parameters
	----------
	signature_document : dict
		The parsed signature document.
	trust_store : TrustStore
		Trust anchors and revocation list.
	data_type : str
		The expected `data.type`.
	required_eku : ObjectIdentifier
		The extended key usage that the signer certificate must carry.
	"""
	data = signature_document.get("data")
	signatures = signature_document.get("signatures")
	if not isinstance(data, dict) or not isinstance(signatures, list) or not signatures:
		return SignatureVerification(valid=False, reason="Malformed signature document")
	if data.get("schema_version") != SIGNING_SCHEMA_VERSION:
		return SignatureVerification(valid=False, reason=f"Unknown schema_version {data.get('schema_version')!r}")
	if data.get("type") != data_type:
		return SignatureVerification(valid=False, reason=f"Unknown data.type {data.get('type')!r}")

	canonical = json_encode(data, canonical=True)
	now = datetime.datetime.now(datetime.UTC)
	signed_by = None
	reason = "No valid signature found"
	signers: list[SignerInfo] = []
	valid_methods: set[str] = set()
	for entry in signatures:
		# Entries of an unknown type or algorithm are skipped, they do not count as valid signatures.
		if not isinstance(entry, dict) or entry.get("type") != SIGNING_SIGNATURE_TYPE:
			logger.warning("Skipping signature entry of unknown type: %r", entry.get("type") if isinstance(entry, dict) else entry)
			continue
		if entry.get("signature_algorithm") not in tuple(SigningAlgorithm):
			logger.warning("Skipping signature entry with unknown algorithm: %r", entry.get("signature_algorithm"))
			continue
		try:
			sig_bytes = base64.b64decode(entry["value"], validate=True)
			cert_chain = [x509.load_pem_x509_certificate(pem.encode("ascii")) for pem in entry["certificates"]]
			signer_cert = cert_chain[0]
		except Exception as err:
			logger.warning("Skipping malformed signature entry: %s", err)
			continue
		not_before = signer_cert.not_valid_before_utc
		not_after = signer_cert.not_valid_after_utc
		info = SignerInfo(
			identity=format_signer_subject(signer_cert),
			valid=False,
			not_valid_before=not_before.isoformat(),
			not_valid_after=not_after.isoformat(),
			expired=now < not_before or now > not_after,
			fingerprint_sha256=cert_fingerprint_sha256(signer_cert),
			signature_algorithm=entry["signature_algorithm"],
		)
		signers.append(info)
		signer_public_key = signer_cert.public_key()
		if get_key_algorithm(signer_public_key) != entry["signature_algorithm"]:
			info.reason = "Signer certificate's key does not match the signature algorithm"
			continue
		try:
			verify_data(signer_public_key, sig_bytes, canonical)
		except InvalidSignature:
			info.reason = "Signature does not match signed data"
			continue
		chain_reason = _check_certificate_chain(cert_chain, trust_store, required_eku)
		if chain_reason:
			info.reason = chain_reason
			reason = chain_reason
			continue
		info.valid = True
		valid_methods.add(entry["signature_algorithm"])
		if signed_by is None:
			signed_by = info.identity

	if signed_by is None:
		return SignatureVerification(valid=False, reason=reason, signers=signers)
	if missing_methods := [method for method in trust_store.required_methods if method not in valid_methods]:
		return SignatureVerification(
			valid=False, reason=f"No valid signature of the required method {', '.join(missing_methods)}", signers=signers
		)
	for info in signers:
		if not info.valid:
			logger.warning("Ignoring invalid signature of '%s': %s", info.identity, info.reason)
	return SignatureVerification(valid=True, signed_by=signed_by, signers=signers)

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

Only ECDSA with curve P-256 (secp256r1) and SHA-256 is accepted.
Certificate and CSR creation and generic certificate utilities live in `opsi.crypt.ssl`.
Revocation is a fingerprint list only (no CRL/OCSP), there is no timestamping and no rollback protection.
"""

from __future__ import annotations

import base64
import datetime
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeIs

from cryptography import x509
from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePrivateKey, EllipticCurvePublicKey

from opsi.crypt.signing._trust import TrustStore
from opsi.crypt.ssl import format_signer_subject
from opsi.logging import get_logger
from opsi.serialization import json_encode

if TYPE_CHECKING:
	from collections.abc import Iterator

	from cryptography.hazmat.primitives.asymmetric.types import PublicKeyTypes
	from cryptography.x509 import Certificate

logger = get_logger("opsi.crypt.signing")

SIGNING_CURVE = ec.SECP256R1
SIGNING_HASH_ALGORITHM = hashes.SHA256
SIGNING_SCHEMA_VERSION = 1
SIGNING_SIGNATURE_TYPE = "x509"
SIGNING_SIGNATURE_ALGORITHM = "ECDSA-SHA256"
SIGNING_MAX_INTERMEDIATE_CERTS = 2
# Hash algorithms accepted for the signatures of certificates
SIGNING_CERT_HASH_ALGORITHMS = (hashes.SHA256, hashes.SHA384, hashes.SHA512)

# uib's OID arc for signing purposes is not assigned yet (open point of the package signing spec).
# A placeholder private-enterprise-number-style arc is used so that it is never mistaken for an
# officially registered value.
_OID_ARC_PLACEHOLDER = "1.3.6.1.4.1.99999.1"  # TODO: replace with uib's real assigned OID arc
EKU_OPSI_PACKAGE = x509.ObjectIdentifier(f"{_OID_ARC_PLACEHOLDER}.1")


@dataclass(slots=True, kw_only=True)
class SignerInfo:
	"""Result of the verification of one signature entry."""

	identity: str
	valid: bool
	reason: str = ""
	not_valid_before: str = ""
	not_valid_after: str = ""
	expired: bool = False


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


def generate_signing_keypair() -> EllipticCurvePrivateKey:
	"""Generate a private key of the only accepted signing type (ECDSA, P-256)."""
	return ec.generate_private_key(SIGNING_CURVE())


def _has_signing_curve(public_key: PublicKeyTypes) -> TypeIs[EllipticCurvePublicKey]:
	return isinstance(public_key, EllipticCurvePublicKey) and isinstance(public_key.curve, SIGNING_CURVE)


def _signature_entry(data: dict[str, Any], private_key: EllipticCurvePrivateKey, cert_chain: list[Certificate]) -> dict[str, Any]:
	if not isinstance(private_key, EllipticCurvePrivateKey) or not isinstance(private_key.curve, SIGNING_CURVE):
		raise TypeError("Only ECDSA with curve P-256 (secp256r1) is accepted for signing")
	signature = private_key.sign(json_encode(data, canonical=True), ec.ECDSA(SIGNING_HASH_ALGORITHM()))
	return {
		"type": SIGNING_SIGNATURE_TYPE,
		"signer": format_signer_subject(cert_chain[0]) if cert_chain else "",
		"signature_algorithm": SIGNING_SIGNATURE_ALGORITHM,
		"certificates": [cert.public_bytes(serialization.Encoding.PEM).decode("ascii") for cert in cert_chain],
		"value": base64.b64encode(signature).decode("ascii"),
	}


def create_signature_document(data: dict[str, Any], private_key: EllipticCurvePrivateKey, cert_chain: list[Certificate]) -> dict[str, Any]:
	"""
	Sign `data` and return the signature document.

	Parameters
	----------
	data : dict
		The data to sign. It is canonicalized before signing.
	private_key : EllipticCurvePrivateKey
		Signing key. Only ECDSA with curve P-256 is accepted.
	cert_chain : list[Certificate]
		Certificate chain of the signer, signer certificate first.

	Raises
	------
	TypeError
		If the key is not an ECDSA P-256 key.
	"""
	return {"data": data, "signatures": [_signature_entry(data, private_key, cert_chain)]}


def add_signature_to_document(
	signature_document: dict[str, Any], private_key: EllipticCurvePrivateKey, cert_chain: list[Certificate]
) -> None:
	"""
	Add a signature of the existing `data` to `signature_document` in place.

	This allows several signers, for example a new key next to an old one during key rotation.

	Raises
	------
	TypeError
		If the key is not an ECDSA P-256 key.
	"""
	signature_document["signatures"].append(_signature_entry(signature_document["data"], private_key, cert_chain))


def _issued_by(cert: Certificate, issuer: Certificate) -> bool:
	"""Return `True` if the name of the issuer matches and `issuer` created the signature of `cert`."""
	try:
		cert.verify_directly_issued_by(issuer)
	except (ValueError, TypeError, InvalidSignature, UnsupportedAlgorithm):
		return False
	return True


def _find_paths(path: list[Certificate], intermediates: list[Certificate], anchors: list[Certificate]) -> Iterator[list[Certificate]]:
	"""Yield all paths from the last certificate of `path` to a trust anchor."""
	current = path[-1]
	for anchor in anchors:
		if _issued_by(current, anchor):
			yield [*path, anchor]
	for intermediate in intermediates:
		if all(intermediate is not cert for cert in path) and _issued_by(current, intermediate):
			yield from _find_paths([*path, intermediate], intermediates, anchors)


def _get_extension(cert: Certificate, extension_class: type[x509.ExtensionType]) -> Any:
	try:
		return cert.extensions.get_extension_for_class(extension_class).value
	except x509.ExtensionNotFound:
		return None


def _check_signer_certificate(cert: Certificate, required_eku: x509.ObjectIdentifier) -> str:
	if not _has_signing_curve(cert.public_key()):
		return "Signer certificate's key is not ECDSA P-256"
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
			if not isinstance(cert.signature_hash_algorithm, SIGNING_CERT_HASH_ALGORITHMS):
				return f"{name} is signed with a weak hash algorithm"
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
	if at least one entry verifies. The content of `data` beyond `schema_version` and `type` is not checked.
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
	for entry in signatures:
		# Entries of an unknown type or algorithm are skipped, they do not count as valid signatures.
		if not isinstance(entry, dict) or entry.get("type") != SIGNING_SIGNATURE_TYPE:
			logger.warning("Skipping signature entry of unknown type: %r", entry.get("type") if isinstance(entry, dict) else entry)
			continue
		if entry.get("signature_algorithm") != SIGNING_SIGNATURE_ALGORITHM:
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
		)
		signers.append(info)
		signer_public_key = signer_cert.public_key()
		if not _has_signing_curve(signer_public_key):
			info.reason = "Signer certificate's key is not ECDSA P-256"
			continue
		try:
			signer_public_key.verify(sig_bytes, canonical, ec.ECDSA(SIGNING_HASH_ALGORITHM()))
		except InvalidSignature:
			info.reason = "Signature does not match signed data"
			continue
		chain_reason = _check_certificate_chain(cert_chain, trust_store, required_eku)
		if chain_reason:
			info.reason = chain_reason
			reason = chain_reason
			continue
		info.valid = True
		if signed_by is None:
			signed_by = info.identity

	if signed_by is None:
		return SignatureVerification(valid=False, reason=reason, signers=signers)
	for info in signers:
		if not info.valid:
			logger.warning("Ignoring invalid signature of '%s': %s", info.identity, info.reason)
	return SignatureVerification(valid=True, signed_by=signed_by, signers=signers)

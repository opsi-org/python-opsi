# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
Signing and verification of signature documents, independent of the signed object.

A signature document is `{"data": {...}, "signatures": [{"signature": "<hex>", "certificates": ["<pem>", ...]}]}`.
`data` is canonicalized per RFC 8785 (JSON Canonicalization Scheme) before signing.
It names its purpose in `data.type`, for example a package or repository metadata.
The verifier requires the extended key usage that matches this purpose in the signer certificate.

Only ECDSA with curve P-256 (secp256r1) and SHA-256 is accepted.
Certificate and CSR creation and generic certificate utilities live in `opsi.crypt.ssl`.
Revocation is a fingerprint list only (no CRL/OCSP), there is no timestamping and no rollback protection.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeIs

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePrivateKey, EllipticCurvePublicKey

from opsi.crypt.signing._trust import TrustStore
from opsi.crypt.ssl import format_signer_subject
from opsi.logging import get_logger
from opsi.serialization import json_encode

if TYPE_CHECKING:
	from cryptography.hazmat.primitives.asymmetric.types import PublicKeyTypes
	from cryptography.x509 import Certificate

logger = get_logger("opsi.crypt.signing")

SIGNING_CURVE = ec.SECP256R1
SIGNING_HASH_ALGORITHM = hashes.SHA256
SIGNING_SCHEMA_VERSION = 1
SIGNING_MAX_INTERMEDIATE_CERTS = 2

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
		"signature": signature.hex(),
		"certificates": [cert.public_bytes(serialization.Encoding.PEM).decode("ascii") for cert in cert_chain],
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


def _check_certificate_chain(cert_chain: list[Certificate], trust_store: TrustStore, required_eku: x509.ObjectIdentifier) -> str:
	"""
	Minimal chain validation: signer -> ... -> a certificate whose issuer matches one of the trusted roots.

	Expiry and revocation are checked along the way, and the signer certificate has to carry `required_eku`.

	Returns
	-------
	str : The reason why the chain is not valid. Empty if it is valid.
	"""
	if not cert_chain:
		return "No certificate in signature"
	if len(cert_chain) > SIGNING_MAX_INTERMEDIATE_CERTS + 1:
		return f"Certificate chain too long (max {SIGNING_MAX_INTERMEDIATE_CERTS} intermediates)"

	signer_cert = cert_chain[0]
	if not _has_signing_curve(signer_cert.public_key()):
		return "Signer certificate's key is not ECDSA P-256"
	try:
		eku = signer_cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
	except x509.ExtensionNotFound:
		return "Signer certificate has no Extended Key Usage extension"
	if required_eku not in eku:
		return "Signer certificate is not authorized for this type of signature"

	now = datetime.datetime.now(datetime.UTC)
	for cert in cert_chain:
		if trust_store.is_revoked(cert):
			return f"Certificate '{cert.subject.rfc4514_string()}' is revoked"
		if cert.not_valid_before_utc > now or cert.not_valid_after_utc < now:
			return f"Certificate '{cert.subject.rfc4514_string()}' is not currently valid"

	last = cert_chain[-1]
	for root in trust_store.trusted_roots:
		if last.issuer != root.subject:
			continue
		if trust_store.is_revoked(root):
			return f"Certificate '{root.subject.rfc4514_string()}' is revoked"
		root_public_key = root.public_key()
		if not isinstance(root_public_key, EllipticCurvePublicKey):
			continue
		try:
			root_public_key.verify(last.signature, last.tbs_certificate_bytes, ec.ECDSA(SIGNING_HASH_ALGORITHM()))
		except InvalidSignature:
			continue
		return ""
	return "Certificate chain does not lead to a trusted root"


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
		try:
			sig_bytes = bytes.fromhex(entry["signature"])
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

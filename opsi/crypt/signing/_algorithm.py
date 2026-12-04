# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
The methods that are allowed for signatures and for the keys and signatures of certificates.

- ML-DSA-87 (FIPS 204, RFC 9881): preferred, quantum resistant
- ECDSA with SHA-384 on the curve P-384: classical method for key sources that do not support ML-DSA
"""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING, Any, cast

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePrivateKey, EllipticCurvePublicKey
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PrivateKey, MLDSA87PublicKey

if TYPE_CHECKING:
	from cryptography.hazmat.primitives.asymmetric.types import PublicKeyTypes
	from cryptography.x509 import Certificate

ML_DSA_87_OID = "2.16.840.1.101.3.4.3.19"
# Hash algorithms accepted for the ECDSA signatures of certificates
SIGNING_CERT_HASH_ALGORITHMS = (hashes.SHA384, hashes.SHA512)

SigningPrivateKey = MLDSA87PrivateKey | EllipticCurvePrivateKey
SigningPublicKey = MLDSA87PublicKey | EllipticCurvePublicKey


class SigningAlgorithm(StrEnum):
	"""The name of a method in the field `signature_algorithm` of a signature entry."""

	ML_DSA_87 = "ML-DSA-87"
	ECDSA_SHA384 = "ECDSA-SHA384"


def get_key_algorithm(key: Any) -> SigningAlgorithm | None:
	"""Return the method of a private or public key, or `None` if the key is not allowed for signatures."""
	if isinstance(key, (MLDSA87PrivateKey, MLDSA87PublicKey)):
		return SigningAlgorithm.ML_DSA_87
	if isinstance(key, (EllipticCurvePrivateKey, EllipticCurvePublicKey)) and isinstance(key.curve, ec.SECP384R1):
		return SigningAlgorithm.ECDSA_SHA384
	return None


def generate_signing_keypair(algorithm: SigningAlgorithm = SigningAlgorithm.ML_DSA_87) -> SigningPrivateKey:
	"""Generate a private key for `algorithm`."""
	if algorithm == SigningAlgorithm.ML_DSA_87:
		return MLDSA87PrivateKey.generate()
	return ec.generate_private_key(ec.SECP384R1())


def sign_data(private_key: SigningPrivateKey, data: bytes) -> bytes:
	"""
	Sign `data` with `private_key`.

	With ECDSA the data is hashed with SHA-384 and the signature is DER encoded.
	With ML-DSA the data itself is signed, with an empty context.

	Raises
	------
	TypeError
		If the key is not of an allowed method.
	"""
	if isinstance(private_key, MLDSA87PrivateKey):
		return private_key.sign(data)
	if get_key_algorithm(private_key) == SigningAlgorithm.ECDSA_SHA384:
		return cast(EllipticCurvePrivateKey, private_key).sign(data, ec.ECDSA(hashes.SHA384()))
	raise TypeError(f"Only the methods {', '.join(SigningAlgorithm)} are allowed for signing, got {type(private_key).__name__}")


def verify_data(public_key: PublicKeyTypes, signature: bytes, data: bytes) -> None:
	"""
	Verify the signature of `data` with `public_key`. The method follows from the key.

	Raises
	------
	cryptography.exceptions.InvalidSignature
		If the signature does not match.
	TypeError
		If the key is not of an allowed method.
	"""
	if isinstance(public_key, MLDSA87PublicKey):
		public_key.verify(signature, data)
	elif get_key_algorithm(public_key) == SigningAlgorithm.ECDSA_SHA384:
		cast(EllipticCurvePublicKey, public_key).verify(signature, data, ec.ECDSA(hashes.SHA384()))
	else:
		raise TypeError(f"Only the methods {', '.join(SigningAlgorithm)} are allowed for signatures, got {type(public_key).__name__}")


def is_allowed_certificate_signature(cert: Certificate, issuer: Certificate) -> bool:
	"""Return `True` if the key of `issuer` is of an allowed method and `cert` is signed with it as allowed."""
	algorithm = get_key_algorithm(issuer.public_key())
	if algorithm == SigningAlgorithm.ML_DSA_87:
		return cert.signature_algorithm_oid.dotted_string == ML_DSA_87_OID
	if algorithm == SigningAlgorithm.ECDSA_SHA384:
		return isinstance(cert.signature_hash_algorithm, SIGNING_CERT_HASH_ALGORITHMS)
	return False


def is_issued_by(cert: Certificate, issuer: Certificate) -> bool:
	"""Return `True` if the name of the issuer matches and `issuer` created the signature of `cert`."""
	try:
		cert.verify_directly_issued_by(issuer)
	except (ValueError, TypeError, InvalidSignature, UnsupportedAlgorithm):
		return False
	return True

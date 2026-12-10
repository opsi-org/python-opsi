# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
The certificate signing request (CSR) of a signer, see `signing-issuance.md` of opsi-spec.
"""

from __future__ import annotations

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from opsi.crypt.signing._algorithm import SigningAlgorithm, SigningPrivateKey, get_key_algorithm
from opsi.crypt.signing._signing import EKU_OPSI_PACKAGE
from opsi.crypt.signing._trust import SigningError


def create_signing_request(
	private_key: SigningPrivateKey,
	common_name: str,
	organization: str | None = None,
	*,
	eku: x509.ObjectIdentifier = EKU_OPSI_PACKAGE,
) -> x509.CertificateSigningRequest:
	"""
	Create a PKCS#10 request for a signer certificate, signed with `private_key` (proof of possession).

	The request contains the subject (`commonName` and, if given, `organizationName`) and requests the extended key
	usages `codeSigning` and `eku`. The issuer decides what the certificate finally contains. The hash algorithm
	follows from the key: ML-DSA signs without one, ECDSA with SHA-384.

	Parameters
	----------
	private_key : SigningPrivateKey
		The key of the signer. The request contains only its public key.
	common_name : str
		The identity of the signer.
	organization : str, optional
		The organization of the signer.
	eku : ObjectIdentifier, default: EKU_OPSI_PACKAGE
		The purpose to request.

	Raises
	------
	SigningError
		If the key is not of an allowed method, or `common_name` is empty.
	"""
	algorithm = get_key_algorithm(private_key)
	if algorithm is None:
		raise SigningError(f"The key is not of an allowed method: {', '.join(SigningAlgorithm)}")
	if not common_name:
		raise SigningError("The common name of the signer is required")
	attributes = [x509.NameAttribute(NameOID.COMMON_NAME, common_name)]
	if organization:
		attributes.append(x509.NameAttribute(NameOID.ORGANIZATION_NAME, organization))
	builder = x509.CertificateSigningRequestBuilder(subject_name=x509.Name(attributes)).add_extension(
		x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CODE_SIGNING, eku]), critical=False
	)
	return builder.sign(private_key, None if algorithm == SigningAlgorithm.ML_DSA_87 else hashes.SHA384())

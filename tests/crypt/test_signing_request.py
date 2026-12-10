# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
Tests for the certificate signing request of opsi.crypt.signing
"""

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from opsi.crypt.signing import EKU_OPSI_PACKAGE, SigningAlgorithm, SigningError, create_signing_request, generate_signing_keypair
from opsi.crypt.signing._algorithm import SigningPrivateKey


@pytest.fixture(params=list(SigningAlgorithm), ids=[algorithm.value for algorithm in SigningAlgorithm])
def signing_key(request: pytest.FixtureRequest) -> SigningPrivateKey:
	return generate_signing_keypair(request.param)


def test_create_signing_request(signing_key: SigningPrivateKey) -> None:
	csr = create_signing_request(signing_key, "tester", "uib")

	assert csr.is_signature_valid
	assert csr.subject.rfc4514_string() == "O=uib,CN=tester"
	assert csr.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo) == signing_key.public_key().public_bytes(
		Encoding.DER, PublicFormat.SubjectPublicKeyInfo
	)
	eku = csr.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
	assert list(eku) == [x509.OID_CODE_SIGNING, EKU_OPSI_PACKAGE]
	# The request can be re-read from its PEM form
	assert x509.load_pem_x509_csr(csr.public_bytes(Encoding.PEM)).is_signature_valid


def test_create_signing_request_without_organization(signing_key: SigningPrivateKey) -> None:
	csr = create_signing_request(signing_key, "tester")

	assert csr.subject.rfc4514_string() == "CN=tester"


def test_create_signing_request_rejects_key_of_a_method_that_is_not_allowed() -> None:
	with pytest.raises(SigningError, match="not of an allowed method"):
		create_signing_request(rsa.generate_private_key(public_exponent=65537, key_size=2048), "tester")  # ty: ignore[invalid-argument-type]


def test_create_signing_request_requires_common_name(signing_key: SigningPrivateKey) -> None:
	with pytest.raises(SigningError, match="common name"):
		create_signing_request(signing_key, "")

# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
Tests for the issuance of a signer certificate (opsi.crypt.signing._issue)
"""

import datetime
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from opsi.crypt.signing import (
	EKU_OPSI_PACKAGE,
	EKU_OPSI_REPOSITORY_METADATA,
	ISSUANCE_MAX_VALIDITY_DAYS,
	SigningAlgorithm,
	SigningError,
	check_ca_for_issuing,
	create_signing_request,
	generate_signing_keypair,
	issue_signing_certificate,
	read_signing_request,
)
from tests.conftest import SigningPki

_SPKI = (Encoding.DER, PublicFormat.SubjectPublicKeyInfo)


def _csr(common_name: str = "developer") -> x509.CertificateSigningRequest:
	return create_signing_request(generate_signing_keypair(), common_name)


@pytest.fixture(params=list(SigningAlgorithm), ids=[algorithm.value for algorithm in SigningAlgorithm])
def signing_pki(request: pytest.FixtureRequest) -> SigningPki:
	return SigningPki.create(algorithm=request.param)


def test_issue_signing_certificate_happy_path(signing_pki: SigningPki) -> None:
	ca_cert, ca_key = signing_pki.issue_ca(valid_days=120)
	csr = _csr("developer@example.org")

	chain, actual_days = issue_signing_certificate(csr, ca_key=ca_key, ca_cert_chain=[ca_cert], days=90, purpose=EKU_OPSI_PACKAGE)

	assert actual_days == 90
	assert len(chain) == 2
	issued, intermediate = chain
	assert intermediate is ca_cert
	assert issued.subject == csr.subject
	assert issued.issuer == ca_cert.subject
	assert issued.public_key().public_bytes(*_SPKI) == csr.public_key().public_bytes(*_SPKI)
	basic_constraints = issued.extensions.get_extension_for_class(x509.BasicConstraints).value
	assert basic_constraints.ca is False
	eku = issued.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
	assert list(eku) == [x509.OID_CODE_SIGNING, EKU_OPSI_PACKAGE]
	key_usage = issued.extensions.get_extension_for_class(x509.KeyUsage).value
	assert key_usage.digital_signature is True
	assert key_usage.key_cert_sign is False


def test_issue_signing_certificate_with_repository_metadata_purpose() -> None:
	pki = SigningPki.create(root_valid_days=400)
	ca_cert, ca_key = pki.issue_ca(valid_days=400, extended_key_usage=[x509.OID_CODE_SIGNING, EKU_OPSI_REPOSITORY_METADATA])
	csr = _csr()

	chain, _ = issue_signing_certificate(csr, ca_key=ca_key, ca_cert_chain=[ca_cert], purpose=EKU_OPSI_REPOSITORY_METADATA)

	eku = chain[0].extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
	assert EKU_OPSI_REPOSITORY_METADATA in eku


def test_issue_signing_certificate_rejects_days_above_the_maximum() -> None:
	pki = SigningPki.create(root_valid_days=3650)
	ca_cert, ca_key = pki.issue_ca(valid_days=3650)
	csr = _csr()

	with pytest.raises(SigningError, match=f"between 1 and {ISSUANCE_MAX_VALIDITY_DAYS}"):
		issue_signing_certificate(csr, ca_key=ca_key, ca_cert_chain=[ca_cert], days=ISSUANCE_MAX_VALIDITY_DAYS + 1)


def test_issue_signing_certificate_rejects_explicit_days_exceeding_ca_validity() -> None:
	pki = SigningPki.create(root_valid_days=10)
	ca_cert, ca_key = pki.issue_ca(valid_days=5)
	csr = _csr()

	with pytest.raises(SigningError, match="exceeds the remaining validity of the intermediate CA"):
		issue_signing_certificate(csr, ca_key=ca_key, ca_cert_chain=[ca_cert], days=90)


def test_issue_signing_certificate_shortens_the_default_without_error() -> None:
	pki = SigningPki.create(root_valid_days=10)
	ca_cert, ca_key = pki.issue_ca(valid_days=5)
	csr = _csr()

	_, actual_days = issue_signing_certificate(csr, ca_key=ca_key, ca_cert_chain=[ca_cert], days=None)

	assert actual_days <= 5


def test_issue_signing_certificate_rejects_a_ca_that_may_sign_intermediates() -> None:
	pki = SigningPki.create(root_path_length=1)
	csr = _csr()

	with pytest.raises(SigningError, match="path length"):
		issue_signing_certificate(csr, ca_key=pki.root_key, ca_cert_chain=[pki.root_cert], days=30)


def test_issue_signing_certificate_rejects_a_ca_without_the_requested_purpose() -> None:
	pki = SigningPki.create()
	ca_cert, ca_key = pki.issue_ca(extended_key_usage=[x509.OID_CODE_SIGNING, EKU_OPSI_PACKAGE])
	csr = _csr()

	with pytest.raises(SigningError, match="not authorized"):
		issue_signing_certificate(csr, ca_key=ca_key, ca_cert_chain=[ca_cert], days=1, purpose=EKU_OPSI_REPOSITORY_METADATA)


def test_issue_signing_certificate_rejects_an_unordered_chain() -> None:
	pki = SigningPki.create()
	ca_cert, ca_key = pki.issue_ca()
	other_cert, _ = pki.issue_ca(common_name="other intermediate")
	csr = _csr()

	with pytest.raises(SigningError, match="not in order"):
		issue_signing_certificate(csr, ca_key=ca_key, ca_cert_chain=[ca_cert, other_cert], days=1)


def test_issue_signing_certificate_rejects_a_key_that_does_not_match_the_ca_certificate() -> None:
	pki = SigningPki.create()
	ca_cert, _ = pki.issue_ca()
	other_key = generate_signing_keypair(pki.algorithm)
	csr = _csr()

	with pytest.raises(SigningError, match="does not match"):
		issue_signing_certificate(csr, ca_key=other_key, ca_cert_chain=[ca_cert], days=1)


def test_issue_signing_certificate_rejects_a_ca_that_expires_in_less_than_a_day() -> None:
	pki = SigningPki.create(root_valid_days=10)
	key = generate_signing_keypair(pki.algorithm)
	now = datetime.datetime.now(datetime.UTC)
	builder = (
		x509.CertificateBuilder()
		.subject_name(x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "almost expired intermediate")]))
		.issuer_name(pki.root_cert.subject)
		.public_key(key.public_key())
		.serial_number(x509.random_serial_number())
		.not_valid_before(now - datetime.timedelta(days=1))
		.not_valid_after(now + datetime.timedelta(hours=1))
		.add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
		.add_extension(
			x509.KeyUsage(
				digital_signature=False,
				content_commitment=False,
				key_encipherment=False,
				data_encipherment=False,
				key_agreement=False,
				key_cert_sign=True,
				crl_sign=True,
				encipher_only=False,
				decipher_only=False,
			),
			critical=True,
		)
		.add_extension(x509.ExtendedKeyUsage([x509.OID_CODE_SIGNING, EKU_OPSI_PACKAGE]), critical=False)
	)
	hash_algorithm = None if pki.algorithm == SigningAlgorithm.ML_DSA_87 else hashes.SHA384()
	ca_cert = builder.sign(pki.root_key, hash_algorithm)
	csr = _csr()

	with pytest.raises(SigningError, match="less than one day"):
		issue_signing_certificate(csr, ca_key=key, ca_cert_chain=[ca_cert], days=None)


def test_check_ca_for_issuing_rejects_an_expired_certificate() -> None:
	pki = SigningPki.create(root_valid_days=3650)
	now = datetime.datetime.now(datetime.UTC)
	key = generate_signing_keypair(pki.algorithm)
	builder = (
		x509.CertificateBuilder()
		.subject_name(x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "expired intermediate")]))
		.issuer_name(pki.root_cert.subject)
		.public_key(key.public_key())
		.serial_number(x509.random_serial_number())
		.not_valid_before(now - datetime.timedelta(days=10))
		.not_valid_after(now - datetime.timedelta(days=1))
		.add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
		.add_extension(
			x509.KeyUsage(
				digital_signature=False,
				content_commitment=False,
				key_encipherment=False,
				data_encipherment=False,
				key_agreement=False,
				key_cert_sign=True,
				crl_sign=True,
				encipher_only=False,
				decipher_only=False,
			),
			critical=True,
		)
		.add_extension(x509.ExtendedKeyUsage([x509.OID_CODE_SIGNING, EKU_OPSI_PACKAGE]), critical=False)
	)
	hash_algorithm = None if pki.algorithm == SigningAlgorithm.ML_DSA_87 else hashes.SHA384()
	ca_cert = builder.sign(pki.root_key, hash_algorithm)

	assert "not currently valid" in check_ca_for_issuing(ca_cert, EKU_OPSI_PACKAGE)


def test_read_signing_request_rejects_a_tampered_csr(tmp_path: Path) -> None:
	csr_file = tmp_path / "request.csr"
	csr = _csr()
	pem = bytearray(csr.public_bytes(Encoding.PEM))
	# Flip a byte in the base64 body to break the self signature without breaking the PEM framing.
	pem[200] ^= 0x20
	csr_file.write_bytes(bytes(pem))

	with pytest.raises(SigningError):
		read_signing_request(csr_file)


def test_read_signing_request_missing_file(tmp_path: Path) -> None:
	with pytest.raises(SigningError, match="does not exist"):
		read_signing_request(tmp_path / "missing.csr")


def test_read_signing_request_happy_path(tmp_path: Path) -> None:
	csr_file = tmp_path / "request.csr"
	csr = _csr("developer@example.org")
	csr_file.write_bytes(csr.public_bytes(Encoding.PEM))

	loaded = read_signing_request(csr_file)

	assert loaded.subject == csr.subject

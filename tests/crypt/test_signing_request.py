# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
Tests for the certificate signing request of opsi.crypt.signing
"""

import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from opsi.crypt.signing import (
	EKU_OPSI_PACKAGE,
	SigningAlgorithm,
	SigningError,
	create_signing_request,
	generate_signing_keypair,
	get_key_algorithm,
	load_pending_key,
	request_signing_certificate,
)
from opsi.crypt.signing._algorithm import SigningPrivateKey

_SPKI = (Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")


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


@posix_only
@pytest.mark.parametrize("algorithm", list(SigningAlgorithm))
@pytest.mark.parametrize("passphrase", [None, "secret"], ids=["unencrypted", "encrypted"])
def test_request_signing_certificate(tmp_path: Path, algorithm: SigningAlgorithm, passphrase: str | None) -> None:
	csr_file = tmp_path / "request.csr"
	key_file = tmp_path / "pending.pem"

	assert (
		request_signing_certificate("tester", "uib", csr_file=csr_file, algorithm=algorithm, passphrase=passphrase, key_file=key_file)
		== key_file
	)

	csr = x509.load_pem_x509_csr(csr_file.read_bytes())
	key, used_passphrase = load_pending_key(passphrase, key_file=key_file)
	assert csr.is_signature_valid
	assert csr.public_key().public_bytes(*_SPKI) == key.public_key().public_bytes(*_SPKI)
	assert get_key_algorithm(key) == algorithm
	assert used_passphrase == passphrase
	assert key_file.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("existing", ["csr", "key"])
def test_request_signing_certificate_does_not_overwrite_without_overwrite(tmp_path: Path, existing: str) -> None:
	csr_file = tmp_path / "request.csr"
	key_file = tmp_path / "pending.pem"
	(csr_file if existing == "csr" else key_file).write_text("old")

	with pytest.raises(SigningError, match="already exists"):
		request_signing_certificate("tester", csr_file=csr_file, key_file=key_file)

	assert (csr_file.read_text() == "old") if existing == "csr" else not csr_file.exists()
	assert (key_file.read_text() == "old") if existing == "key" else not key_file.exists()


def test_request_signing_certificate_replaces_existing_files_with_overwrite(tmp_path: Path) -> None:
	csr_file = tmp_path / "request.csr"
	key_file = tmp_path / "pending.pem"
	csr_file.write_text("old")
	key_file.write_text("old")

	request_signing_certificate("tester", csr_file=csr_file, key_file=key_file, overwrite=True)

	assert b"CERTIFICATE REQUEST" in csr_file.read_bytes()
	assert b"PRIVATE KEY" in key_file.read_bytes()


def test_request_signing_certificate_leaves_no_key_if_the_csr_cannot_be_written(tmp_path: Path) -> None:
	key_file = tmp_path / "pending.pem"

	with pytest.raises(SigningError, match="Could not write the CSR"):
		request_signing_certificate("tester", csr_file=tmp_path / "missing" / "request.csr", key_file=key_file)

	assert not key_file.exists()


def test_request_signing_certificate_removes_the_csr_if_the_key_cannot_be_saved(tmp_path: Path) -> None:
	csr_file = tmp_path / "request.csr"

	with (
		patch("opsi.crypt.signing._request.save_pending_key", side_effect=SigningError("no space")),
		pytest.raises(SigningError, match="no space"),
	):
		request_signing_certificate("tester", csr_file=csr_file, key_file=tmp_path / "pending.pem")

	assert not csr_file.exists()

# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
Tests for the signers of opsi.crypt.signing
"""

import shutil
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from opsi.crypt.signing import SigningAlgorithm, generate_signing_keypair
from opsi.crypt.signing._algorithm import verify_data
from opsi.crypt.signing._signer import ExternalCommandSigner, KeySigner, as_signer
from opsi.crypt.signing._signing import check_signature_entry, create_signature_document
from opsi.crypt.signing._trust import SigningError
from opsi.crypt.ssl import as_pem
from tests.conftest import SigningPki

# Signs the data on stdin like the external command of the specification, with the key in the file
SIGNING_SCRIPT = """
import sys
from opsi.crypt.ssl import read_key_from_file
from opsi.crypt.signing._algorithm import sign_data

sys.stdout.buffer.write(sign_data(read_key_from_file(sys.argv[1]), sys.stdin.buffer.read()))
"""


@pytest.mark.parametrize("algorithm", list(SigningAlgorithm))
def test_key_signer_signs_with_the_method_of_the_key(algorithm: SigningAlgorithm) -> None:
	key = generate_signing_keypair(algorithm)
	signer = KeySigner(key)

	signature = signer.sign(b"data")

	assert signer.algorithm == algorithm
	verify_data(key.public_key(), signature, b"data")


@pytest.mark.parametrize("key", [rsa.generate_private_key(public_exponent=65537, key_size=2048), ec.generate_private_key(ec.SECP256R1())])
def test_key_signer_rejects_key_of_a_method_that_is_not_allowed(key: object) -> None:
	with pytest.raises(TypeError, match="Only the methods"):
		KeySigner(key)  # ty: ignore[invalid-argument-type]


def test_as_signer_wraps_keys_and_returns_signers() -> None:
	signer = KeySigner(generate_signing_keypair())

	assert as_signer(signer) is signer
	assert isinstance(as_signer(generate_signing_keypair(SigningAlgorithm.ECDSA_SHA384)), KeySigner)


@pytest.mark.parametrize("algorithm", list(SigningAlgorithm))
def test_external_command_signer_signs_with_the_command(tmp_path: Path, signing_pki: SigningPki, algorithm: SigningAlgorithm) -> None:
	key = generate_signing_keypair(algorithm)
	key_file = tmp_path / "key.pem"
	key_file.write_text(as_pem(key), encoding="utf-8")
	cert, _ = SigningPki.create(algorithm=algorithm).issue_signer(key=key)
	signer = ExternalCommandSigner(command=[sys.executable, "-c", SIGNING_SCRIPT, str(key_file)], algorithm=algorithm)

	doc = create_signature_document({"schema_version": 1, "type": "test"}, signer, [cert])

	check_signature_entry(doc["signatures"][0], doc["data"])


@pytest.mark.skipif(not shutil.which("openssl"), reason="openssl is not available")
def test_external_command_signer_works_with_openssl_for_ecdsa(tmp_path: Path) -> None:
	key = generate_signing_keypair(SigningAlgorithm.ECDSA_SHA384)
	key_file = tmp_path / "key.pem"
	key_file.write_text(as_pem(key), encoding="utf-8")
	cert, _ = SigningPki.create(algorithm=SigningAlgorithm.ECDSA_SHA384).issue_signer(key=key)
	signer = ExternalCommandSigner(command=["openssl", "dgst", "-sha384", "-sign", str(key_file)], algorithm=SigningAlgorithm.ECDSA_SHA384)

	doc = create_signature_document({"schema_version": 1, "type": "test"}, signer, [cert])

	check_signature_entry(doc["signatures"][0], doc["data"])


@pytest.mark.parametrize(
	("script", "message"),
	[
		("import sys; sys.exit(3)", "failed"),
		("pass", "returned no signature"),
	],
	ids=["exit-code", "no-output"],
)
def test_external_command_signer_raises_if_the_command_fails(script: str, message: str) -> None:
	signer = ExternalCommandSigner(command=[sys.executable, "-c", script], algorithm=SigningAlgorithm.ML_DSA_87)

	with pytest.raises(SigningError, match=message):
		signer.sign(b"data")


def test_external_command_signer_raises_after_the_timeout() -> None:
	signer = ExternalCommandSigner(
		command=[sys.executable, "-c", "import time; time.sleep(30)"], algorithm=SigningAlgorithm.ML_DSA_87, timeout=1
	)

	with pytest.raises(SigningError, match="failed"):
		signer.sign(b"data")


def test_external_command_signer_signature_that_is_invalid_is_rejected_by_the_check(signing_pki: SigningPki) -> None:
	cert, _ = signing_pki.issue_signer()
	signer = ExternalCommandSigner(
		command=[sys.executable, "-c", "import sys; sys.stdout.write('invalid')"], algorithm=signing_pki.algorithm
	)
	doc = create_signature_document({"schema_version": 1, "type": "test"}, signer, [cert])

	with pytest.raises(SigningError, match="does not match the signer certificate"):
		check_signature_entry(doc["signatures"][0], doc["data"])


@pytest.mark.parametrize("command", ["openssl dgst", [], [""], ["openssl", 1]])
def test_external_command_signer_rejects_a_command_that_is_not_a_list_of_strings(command: object) -> None:
	with pytest.raises(SigningError, match="list of the program and its arguments"):
		ExternalCommandSigner(command=command, algorithm=SigningAlgorithm.ML_DSA_87)  # ty: ignore[invalid-argument-type]

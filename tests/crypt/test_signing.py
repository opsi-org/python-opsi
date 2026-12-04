# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
Tests for opsi.crypt.signing
"""

from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from opsi.crypt.signing import EKU_OPSI_PACKAGE, generate_signing_keypair, load_trust_store
from opsi.crypt.signing._signing import (
	SIGNING_SCHEMA_VERSION,
	add_signature_to_document,
	create_signature_document,
	verify_signature_document,
)
from opsi.crypt.signing._trust import SigningError, TrustStore
from opsi.crypt.ssl import as_pem, cert_fingerprint_sha256, create_ca, write_certs_to_file
from opsi.logging import LOG_WARNING
from opsi.testing.helper import log_stream
from tests.conftest import SigningPki

DATA_TYPE = "test-type"


def _data() -> dict[str, Any]:
	return {"schema_version": SIGNING_SCHEMA_VERSION, "type": DATA_TYPE, "value": "abc"}


def _verify(doc: dict[str, Any], trust_store: TrustStore, data_type: str = DATA_TYPE) -> Any:
	return verify_signature_document(doc, trust_store, data_type=data_type, required_eku=EKU_OPSI_PACKAGE)


def test_verify_signature_document_accepts_trusted_signature(signing_pki: SigningPki) -> None:
	cert, key = signing_pki.issue_signer()
	doc = create_signature_document(_data(), key, [cert])

	result = _verify(doc, signing_pki.trust_store)

	assert result.valid
	assert result.reason == ""
	assert result.signed_by == "CN=test signer"
	assert [signer.valid for signer in result.signers] == [True]


def test_verify_signature_document_rejects_tampered_data(signing_pki: SigningPki) -> None:
	cert, key = signing_pki.issue_signer()
	doc = create_signature_document(_data(), key, [cert])
	doc["data"]["value"] = "changed"

	result = _verify(doc, signing_pki.trust_store)

	assert not result.valid
	assert result.signers[0].reason == "Signature does not match signed data"


@pytest.mark.parametrize(
	("doc", "reason"),
	[
		({}, "Malformed signature document"),
		({"data": {}, "signatures": []}, "Malformed signature document"),
		({"data": {"schema_version": 99, "type": DATA_TYPE}, "signatures": [{}]}, "Unknown schema_version 99"),
		({"data": {"schema_version": SIGNING_SCHEMA_VERSION, "type": "other"}, "signatures": [{}]}, "Unknown data.type 'other'"),
	],
)
def test_verify_signature_document_rejects_invalid_envelope(signing_pki: SigningPki, doc: dict[str, Any], reason: str) -> None:
	result = _verify(doc, signing_pki.trust_store)

	assert not result.valid
	assert result.reason == reason


def test_verify_signature_document_rejects_signer_for_other_purpose(signing_pki: SigningPki) -> None:
	cert, key = signing_pki.issue_signer(eku=x509.OID_CODE_SIGNING)
	doc = create_signature_document(_data(), key, [cert])

	result = _verify(doc, signing_pki.trust_store)

	assert not result.valid
	assert "not authorized" in result.reason


def test_verify_signature_document_rejects_untrusted_root(signing_pki: SigningPki) -> None:
	cert, key = signing_pki.issue_signer()
	doc = create_signature_document(_data(), key, [cert])

	result = _verify(doc, TrustStore())

	assert not result.valid
	assert result.reason == "Certificate chain does not lead to a trusted root"


def test_verify_signature_document_rejects_revoked_signer(signing_pki: SigningPki) -> None:
	cert, key = signing_pki.issue_signer()
	doc = create_signature_document(_data(), key, [cert])
	signing_pki.trust_store.revoked_fingerprints.add(cert_fingerprint_sha256(cert))

	result = _verify(doc, signing_pki.trust_store)

	assert not result.valid
	assert "revoked" in result.reason


def test_verify_signature_document_rejects_chain_signed_by_other_key(signing_pki: SigningPki) -> None:
	other_root_key = generate_signing_keypair()
	other_root_cert, _ = create_ca(subject={"CN": "test root"}, valid_days=2, key=other_root_key, path_length=1)
	signer_key = generate_signing_keypair()
	cert, _ = create_ca(
		subject={"CN": "test signer"},
		valid_days=1,
		key=signer_key,
		ca_key=other_root_key,
		ca_cert=other_root_cert,
		extended_key_usage=[EKU_OPSI_PACKAGE],
	)
	doc = create_signature_document(_data(), signer_key, [cert])

	# Same subject as the trusted root, but a different key
	result = _verify(doc, signing_pki.trust_store)

	assert not result.valid
	assert result.reason == "Certificate chain does not lead to a trusted root"


def test_verify_signature_document_rejects_signer_key_on_other_curve(signing_pki: SigningPki) -> None:
	key = ec.generate_private_key(ec.SECP384R1())
	cert, _ = create_ca(
		subject={"CN": "test signer"},
		valid_days=1,
		key=key,
		ca_key=signing_pki.root_key,
		ca_cert=signing_pki.root_cert,
		extended_key_usage=[EKU_OPSI_PACKAGE],
	)
	doc = {"data": _data(), "signatures": [{"signature": "00", "certificates": [as_pem(cert)]}]}

	result = _verify(doc, signing_pki.trust_store)

	assert not result.valid
	assert result.signers[0].reason == "Signer certificate's key is not ECDSA P-256"


def test_verify_signature_document_is_valid_if_one_of_several_signatures_verifies(signing_pki: SigningPki) -> None:
	trusted_cert, trusted_key = signing_pki.issue_signer("trusted signer")
	untrusted_key = generate_signing_keypair()
	untrusted_cert, _ = create_ca(
		subject={"CN": "untrusted signer"}, valid_days=1, key=untrusted_key, extended_key_usage=[EKU_OPSI_PACKAGE]
	)
	doc = create_signature_document(_data(), untrusted_key, [untrusted_cert])
	add_signature_to_document(doc, trusted_key, [trusted_cert])

	result = _verify(doc, signing_pki.trust_store)

	assert result.valid
	assert result.signed_by == "CN=trusted signer"
	assert [signer.valid for signer in result.signers] == [False, True]


@pytest.mark.parametrize("key", [rsa.generate_private_key(public_exponent=65537, key_size=2048), ec.generate_private_key(ec.SECP384R1())])
def test_create_signature_document_rejects_key_other_than_p256(signing_pki: SigningPki, key: Any) -> None:
	cert, _ = signing_pki.issue_signer()

	with pytest.raises(TypeError, match="P-256"):
		create_signature_document(_data(), key, [cert])


def test_load_trust_store_merges_anchors_and_revoked_fingerprints(tmp_path: Path, signing_pki: SigningPki) -> None:
	shipped = tmp_path / "shipped"
	admin = tmp_path / "admin"
	shipped.mkdir()
	admin.mkdir()
	other_cert, _ = create_ca(subject={"CN": "admin root"}, valid_days=1, key=generate_signing_keypair())
	write_certs_to_file([signing_pki.root_cert], shipped / "uib.pem")
	write_certs_to_file([other_cert], admin / "own.pem")
	(shipped / "trust.toml").write_text('mode = "off"\n[[anchor]]\nname = "uib"\nfile = "uib.pem"\n[revoked]\nfingerprints = ["AB"]\n')
	(admin / "trust.toml").write_text('mode = "enforce"\n[[anchor]]\nname = "own"\nfile = "own.pem"\n[revoked]\nfingerprints = ["cd"]\n')

	store = load_trust_store(shipped / "trust.toml", admin / "trust.toml")

	assert store.mode == "enforce"
	assert [cert.subject for cert in store.trusted_roots] == [signing_pki.root_cert.subject, other_cert.subject]
	assert store.revoked_fingerprints == {"ab", "cd"}


def test_load_trust_store_disables_shipped_anchor(tmp_path: Path, signing_pki: SigningPki) -> None:
	shipped = tmp_path / "shipped"
	admin = tmp_path / "admin"
	shipped.mkdir()
	admin.mkdir()
	write_certs_to_file([signing_pki.root_cert], shipped / "uib.pem")
	(shipped / "trust.toml").write_text('[[anchor]]\nname = "uib"\nfile = "uib.pem"\n')
	(admin / "trust.toml").write_text("uib_anchor = false\n")

	store = load_trust_store(shipped / "trust.toml", admin / "trust.toml")

	assert store.trusted_roots == []


def test_load_trust_store_ignores_missing_files_and_defaults_to_warn(tmp_path: Path) -> None:
	store = load_trust_store(tmp_path / "missing.toml")

	assert store.mode == "warn"
	assert store.trusted_roots == []
	assert store.revoked_fingerprints == set()


def test_load_trust_store_raises_on_invalid_mode(tmp_path: Path) -> None:
	toml_path = tmp_path / "trust.toml"
	toml_path.write_text('mode = "sometimes"\n')

	with pytest.raises(SigningError, match="Invalid mode"):
		load_trust_store(None, toml_path)


def test_load_trust_store_ignores_mode_and_uib_anchor_of_shipped_file(tmp_path: Path, signing_pki: SigningPki) -> None:
	write_certs_to_file([signing_pki.root_cert], tmp_path / "uib.pem")
	(tmp_path / "trust.toml").write_text('mode = "enforce"\nuib_anchor = false\n[[anchor]]\nname = "uib"\nfile = "uib.pem"\n')

	store = load_trust_store(tmp_path / "trust.toml", tmp_path / "missing.toml")

	assert store.mode == "warn"
	assert [cert.subject for cert in store.trusted_roots] == [signing_pki.root_cert.subject]


def test_verify_signature_document_logs_ignored_invalid_signatures(signing_pki: SigningPki) -> None:
	valid_cert, valid_key = signing_pki.issue_signer("valid signer")
	invalid_key = generate_signing_keypair()
	invalid_cert, _ = create_ca(subject={"CN": "invalid signer"}, valid_days=1, key=invalid_key, extended_key_usage=[EKU_OPSI_PACKAGE])
	doc = create_signature_document(_data(), invalid_key, [invalid_cert])
	add_signature_to_document(doc, valid_key, [valid_cert])

	with log_stream(LOG_WARNING, format="%(message)s") as stream:
		result = _verify(doc, signing_pki.trust_store)

	assert result.valid
	assert "Ignoring invalid signature of 'CN=invalid signer'" in stream.getvalue()

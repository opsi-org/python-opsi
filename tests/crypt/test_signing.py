# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
Tests for opsi.crypt.signing
"""

import base64
import datetime
import sys
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from opsi.crypt.signing import (
	EKU_OPSI_PACKAGE,
	SigningAlgorithm,
	describe_signer_certificate,
	generate_signing_keypair,
	load_trust_store,
	revoke_fingerprint,
)
from opsi.crypt.signing._signing import (
	SIGNING_SCHEMA_VERSION,
	add_signature_to_document,
	check_signature_entry,
	check_signer_for_signing,
	create_signature_document,
	parse_signature_document,
	verify_signature_document,
)
from opsi.crypt.signing._trust import SigningError, TrustStore
from opsi.crypt.ssl import as_pem, cert_fingerprint_sha256, create_ca, write_certs_to_file
from opsi.logging import LOG_WARNING
from opsi.testing.helper import log_stream
from tests.conftest import SigningPki

DATA_TYPE = "test-type"
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")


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


def test_verify_signature_document_reports_fingerprint_and_method_for_every_signer(signing_pki: SigningPki) -> None:
	cert, key = signing_pki.issue_signer()
	doc = create_signature_document(_data(), key, [cert])
	signing_pki.trust_store.revoked_fingerprints.add(cert_fingerprint_sha256(cert))

	result = _verify(doc, signing_pki.trust_store)

	assert len(result.signers) == 1
	assert result.signers[0].fingerprint_sha256 == cert_fingerprint_sha256(cert)
	assert result.signers[0].signature_algorithm == signing_pki.algorithm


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
	# Same subject as the trusted root, but a different key
	other_pki = SigningPki.create("test root")
	cert, key = other_pki.issue_signer()
	doc = create_signature_document(_data(), key, [cert])

	result = _verify(doc, signing_pki.trust_store)

	assert not result.valid
	assert result.reason == "Certificate chain does not lead to a trusted root"


def test_verify_signature_document_rejects_signature_algorithm_that_does_not_match_the_signer_key(signing_pki: SigningPki) -> None:
	cert, _ = signing_pki.issue_signer(key=ec.generate_private_key(ec.SECP256R1()))
	doc = create_signature_document(_data(), generate_signing_keypair(), [cert])

	result = _verify(doc, signing_pki.trust_store)

	assert not result.valid
	assert result.signers[0].reason == "Signer certificate's key does not match the signature algorithm"


@pytest.mark.parametrize(("root_algorithm", "signer_algorithm"), [(a, b) for a in SigningAlgorithm for b in SigningAlgorithm])
def test_verify_signature_document_accepts_signer_of_any_allowed_method_below_root_of_any_allowed_method(
	root_algorithm: SigningAlgorithm, signer_algorithm: SigningAlgorithm
) -> None:
	pki = SigningPki.create(algorithm=root_algorithm)
	signer = pki.issue_signer(key=generate_signing_keypair(signer_algorithm))

	result = _verify_chain(pki, signer)

	assert result.valid


@pytest.mark.parametrize(
	"root_key",
	[ec.generate_private_key(ec.SECP256R1()), rsa.generate_private_key(public_exponent=65537, key_size=2048)],
	ids=["P-256", "RSA"],
)
def test_verify_signature_document_rejects_certificate_signed_with_a_method_that_is_not_allowed(root_key: Any) -> None:
	root_cert, _ = create_ca(subject={"CN": "test root"}, valid_days=10, key=root_key, path_length=1)
	pki = SigningPki(
		root_cert=root_cert,
		root_key=root_key,
		trust_store=TrustStore(mode="enforce", trusted_roots=[root_cert]),
		algorithm=SigningAlgorithm.ML_DSA_87,
	)
	signer = pki.issue_signer()

	result = _verify_chain(pki, signer)

	assert not result.valid
	assert result.reason == "Certificate 'CN=test signer' is signed with a method that is not allowed"


def _verify_chain(pki: SigningPki, signer: tuple[x509.Certificate, Any], *chain: x509.Certificate) -> Any:
	cert, key = signer
	return _verify(create_signature_document(_data(), key, [cert, *chain]), pki.trust_store)


def test_verify_signature_document_accepts_signer_below_intermediate(signing_pki: SigningPki) -> None:
	intermediate = signing_pki.issue_ca()
	signer = signing_pki.issue_signer(issuer=intermediate)

	result = _verify_chain(signing_pki, signer, intermediate[0])

	assert result.valid


def test_verify_signature_document_accepts_two_intermediates(signing_pki: SigningPki) -> None:
	pki = SigningPki.create(root_path_length=2)
	first = pki.issue_ca("first", path_length=1)
	second = pki.issue_ca("second", issuer=first, path_length=0, valid_days=4)
	signer = pki.issue_signer(issuer=second)

	result = _verify_chain(pki, signer, second[0], first[0])

	assert result.valid


def test_verify_signature_document_accepts_intermediates_in_any_order() -> None:
	pki = SigningPki.create(root_path_length=2)
	first = pki.issue_ca("first", path_length=1)
	second = pki.issue_ca("second", issuer=first, path_length=0, valid_days=4)
	signer = pki.issue_signer(issuer=second)

	result = _verify_chain(pki, signer, first[0], second[0])

	assert result.valid


def test_verify_signature_document_ignores_root_in_certificates(signing_pki: SigningPki) -> None:
	intermediate = signing_pki.issue_ca()
	signer = signing_pki.issue_signer(issuer=intermediate)

	result = _verify_chain(signing_pki, signer, signing_pki.root_cert, intermediate[0])

	assert result.valid


def test_verify_signature_document_rejects_signer_forged_below_real_intermediate(signing_pki: SigningPki) -> None:
	# The intermediate is public. A signer that it did not issue must not be accepted.
	intermediate = signing_pki.issue_ca()
	forged_issuer = (intermediate[0], generate_signing_keypair())
	signer = signing_pki.issue_signer(issuer=forged_issuer)

	result = _verify_chain(signing_pki, signer, intermediate[0])

	assert not result.valid
	assert result.reason == "Certificate chain does not lead to a trusted root"


def test_verify_signature_document_rejects_forged_intermediate(signing_pki: SigningPki) -> None:
	forged_pki = SigningPki.create("test root")
	intermediate = forged_pki.issue_ca()
	signer = forged_pki.issue_signer(issuer=intermediate)

	result = _verify_chain(signing_pki, signer, intermediate[0])

	assert not result.valid
	assert result.reason == "Certificate chain does not lead to a trusted root"


def test_verify_signature_document_rejects_revoked_intermediate(signing_pki: SigningPki) -> None:
	intermediate = signing_pki.issue_ca()
	signer = signing_pki.issue_signer(issuer=intermediate)
	signing_pki.trust_store.revoked_fingerprints.add(cert_fingerprint_sha256(intermediate[0]))

	result = _verify_chain(signing_pki, signer, intermediate[0])

	assert not result.valid
	assert result.reason == "Certificate 'CN=test intermediate' is revoked"


def test_verify_signature_document_rejects_too_many_intermediates(signing_pki: SigningPki) -> None:
	pki = SigningPki.create(root_path_length=3)
	first = pki.issue_ca("first", path_length=2)
	second = pki.issue_ca("second", issuer=first, path_length=1, valid_days=4)
	third = pki.issue_ca("third", issuer=second, path_length=0, valid_days=3)
	signer = pki.issue_signer(issuer=third)

	result = _verify_chain(pki, signer, third[0], second[0], first[0])

	assert not result.valid
	assert result.reason == "Too many certificates in signature (max 3)"


def test_verify_signature_document_rejects_intermediate_that_exceeds_path_length(signing_pki: SigningPki) -> None:
	pki = SigningPki.create(root_path_length=2)
	first = pki.issue_ca("first", path_length=0)
	second = pki.issue_ca("second", issuer=first, path_length=0, valid_days=4)
	signer = pki.issue_signer(issuer=second)

	result = _verify_chain(pki, signer, second[0], first[0])

	assert not result.valid
	assert result.reason == "Certificate 'CN=first' exceeds its path length"


def test_verify_signature_document_rejects_root_that_exceeds_path_length() -> None:
	pki = SigningPki.create(root_path_length=0)
	intermediate = pki.issue_ca()
	signer = pki.issue_signer(issuer=intermediate)

	result = _verify_chain(pki, signer, intermediate[0])

	assert not result.valid
	assert result.reason == "Certificate 'CN=test root' exceeds its path length"


def test_verify_signature_document_rejects_intermediate_that_is_not_a_ca(signing_pki: SigningPki) -> None:
	not_a_ca = signing_pki.issue_signer("not a ca")
	signer = signing_pki.issue_signer(issuer=not_a_ca)

	result = _verify_chain(signing_pki, signer, not_a_ca[0])

	assert not result.valid
	assert result.reason == "Certificate 'CN=not a ca' is not a CA"


def test_verify_signature_document_rejects_intermediate_for_other_purpose(signing_pki: SigningPki) -> None:
	intermediate = signing_pki.issue_ca(extended_key_usage=[x509.OID_CODE_SIGNING])
	signer = signing_pki.issue_signer(issuer=intermediate)

	result = _verify_chain(signing_pki, signer, intermediate[0])

	assert not result.valid
	assert result.reason == "Certificate 'CN=test intermediate' is not authorized for this type of signature"


def test_verify_signature_document_rejects_signer_that_is_valid_longer_than_its_issuer(signing_pki: SigningPki) -> None:
	intermediate = signing_pki.issue_ca(valid_days=1)
	signer = signing_pki.issue_signer(issuer=intermediate, valid_days=2)

	result = _verify_chain(signing_pki, signer, intermediate[0])

	assert not result.valid
	assert result.reason == "Certificate 'CN=test signer' is valid longer than its issuer"


def test_verify_signature_document_rejects_signer_that_is_a_ca(signing_pki: SigningPki) -> None:
	signer = signing_pki.issue_ca("ca signer", extended_key_usage=[x509.OID_CODE_SIGNING, EKU_OPSI_PACKAGE])

	result = _verify_chain(signing_pki, signer)

	assert not result.valid
	assert result.reason == "Signer certificate must not be a CA"


def test_verify_signature_document_rejects_signer_without_digital_signature(signing_pki: SigningPki) -> None:
	key_usage = x509.KeyUsage(
		digital_signature=False,
		content_commitment=False,
		key_encipherment=True,
		data_encipherment=False,
		key_agreement=False,
		key_cert_sign=False,
		crl_sign=False,
		encipher_only=False,
		decipher_only=False,
	)
	signer = signing_pki.issue_signer(key_usage=key_usage)

	result = _verify_chain(signing_pki, signer)

	assert not result.valid
	assert result.reason == "Signer certificate is not allowed to create digital signatures"


def test_verify_signature_document_rejects_signer_without_code_signing(signing_pki: SigningPki) -> None:
	signer = signing_pki.issue_signer(extended_key_usage=[EKU_OPSI_PACKAGE])

	result = _verify_chain(signing_pki, signer)

	assert not result.valid
	assert result.reason == "Signer certificate is not authorized for this type of signature"


def test_verify_signature_document_is_valid_if_one_of_several_signatures_verifies(signing_pki: SigningPki) -> None:
	trusted_cert, trusted_key = signing_pki.issue_signer("trusted signer")
	untrusted_cert, untrusted_key = SigningPki.create("other root").issue_signer("untrusted signer")
	doc = create_signature_document(_data(), untrusted_key, [untrusted_cert])
	add_signature_to_document(doc, trusted_key, [trusted_cert])

	result = _verify(doc, signing_pki.trust_store)

	assert result.valid
	assert result.signed_by == "CN=trusted signer"
	assert [signer.valid for signer in result.signers] == [False, True]


def test_add_signature_to_document_replaces_entry_from_the_same_signer_and_method(signing_pki: SigningPki) -> None:
	cert, key = signing_pki.issue_signer()
	doc = create_signature_document(_data(), key, [cert])
	first_value = doc["signatures"][0]["value"]

	add_signature_to_document(doc, key, [cert])

	assert len(doc["signatures"]) == 1
	assert doc["signatures"][0]["value"] != first_value


def test_add_signature_to_document_keeps_entries_of_different_signers(signing_pki: SigningPki) -> None:
	cert, key = signing_pki.issue_signer()
	other_cert, other_key = signing_pki.issue_signer("other signer")
	doc = create_signature_document(_data(), key, [cert])

	add_signature_to_document(doc, other_key, [other_cert])

	assert len(doc["signatures"]) == 2
	assert {entry["signer"] for entry in doc["signatures"]} == {"CN=test signer", "CN=other signer"}


def test_add_signature_to_document_keeps_entries_of_the_same_subject_from_two_issuers(signing_pki: SigningPki) -> None:
	cert, key = signing_pki.issue_signer()
	other_root = SigningPki.create("other root")
	other_cert, other_key = other_root.issue_signer()  # same default CN "test signer", but issued by a different root
	doc = create_signature_document(_data(), key, [cert])

	add_signature_to_document(doc, other_key, [other_cert])

	assert len(doc["signatures"]) == 2


@pytest.mark.parametrize(
	"key", [rsa.generate_private_key(public_exponent=65537, key_size=2048), ec.generate_private_key(ec.SECP256R1())], ids=["RSA", "P-256"]
)
def test_create_signature_document_rejects_key_of_a_method_that_is_not_allowed(signing_pki: SigningPki, key: Any) -> None:
	cert, _ = signing_pki.issue_signer()

	with pytest.raises(TypeError, match="Only the methods"):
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


def test_load_trust_store_reads_required_methods_only_from_the_administrator(tmp_path: Path) -> None:
	(tmp_path / "shipped.toml").write_text('required_methods = ["ECDSA-SHA384"]\n')
	(tmp_path / "local.toml").write_text('required_methods = ["ML-DSA-87", "ML-DSA-87"]\n')

	assert load_trust_store(tmp_path / "shipped.toml", None).required_methods == []
	assert load_trust_store(tmp_path / "shipped.toml", tmp_path / "local.toml").required_methods == ["ML-DSA-87"]


@pytest.mark.parametrize("value", ['["RSA"]', '"ML-DSA-87"'])
def test_load_trust_store_raises_on_invalid_required_methods(tmp_path: Path, value: str) -> None:
	toml_path = tmp_path / "trust.toml"
	toml_path.write_text(f"required_methods = {value}\n")

	with pytest.raises(SigningError, match="Invalid required_methods"):
		load_trust_store(None, toml_path)


def test_revoke_fingerprint_creates_a_missing_file(tmp_path: Path) -> None:
	local = tmp_path / "signing-trust" / "trust.toml"

	assert revoke_fingerprint(local, "AB" * 32) is True
	assert local.read_text() == '[revoked]\nfingerprints = ["' + "ab" * 32 + '"]\n'


def test_revoke_fingerprint_is_idempotent(tmp_path: Path) -> None:
	local = tmp_path / "trust.toml"
	fingerprint = "cd" * 32

	assert revoke_fingerprint(local, fingerprint) is True
	assert revoke_fingerprint(local, fingerprint.upper()) is False
	assert revoke_fingerprint(local, fingerprint) is False
	assert local.read_text().count(fingerprint) == 1


def test_revoke_fingerprint_preserves_the_rest_of_an_existing_file(tmp_path: Path) -> None:
	local = tmp_path / "trust.toml"
	local.write_text('mode = "enforce"\n\n[[anchor]]\nname = "own"\nfile = "own.pem"\n')

	revoke_fingerprint(local, "ef" * 32)

	content = local.read_text()
	assert 'mode = "enforce"' in content
	assert 'name = "own"' in content
	assert '"ef' + "ef" * 31 + '"' in content


@posix_only
def test_revoke_fingerprint_keeps_the_permissions_of_an_existing_file(tmp_path: Path) -> None:
	local = tmp_path / "trust.toml"
	local.write_text('mode = "warn"\n')
	local.chmod(0o640)

	revoke_fingerprint(local, "ef" * 32)

	assert local.stat().st_mode & 0o777 == 0o640
	assert not local.with_name("trust.toml.tmp").exists()


def test_revoke_fingerprint_rejects_an_invalid_fingerprint(tmp_path: Path) -> None:
	with pytest.raises(SigningError, match="not a valid SHA-256 fingerprint"):
		revoke_fingerprint(tmp_path / "trust.toml", "not-a-fingerprint")


def test_revoke_fingerprint_rejects_a_malformed_existing_file(tmp_path: Path) -> None:
	local = tmp_path / "trust.toml"
	local.write_text("this is not valid toml [[[", encoding="utf-8")

	with pytest.raises(SigningError, match="Could not read"):
		revoke_fingerprint(local, "ab" * 32)


def test_load_trust_store_strips_whitespace_from_revoked_fingerprints(tmp_path: Path, signing_pki: SigningPki) -> None:
	cert, _ = signing_pki.issue_signer()
	fingerprint = cert_fingerprint_sha256(cert)
	local = tmp_path / "trust.toml"
	local.write_text(f'[revoked]\nfingerprints = [" {fingerprint} "]\n', encoding="utf-8")

	store = load_trust_store(None, local)

	assert store.is_revoked(cert)


def test_revoke_fingerprint_takes_effect_in_load_trust_store(tmp_path: Path, signing_pki: SigningPki) -> None:
	local = tmp_path / "trust.toml"
	cert, _ = signing_pki.issue_signer()
	fingerprint = cert_fingerprint_sha256(cert)

	revoke_fingerprint(local, fingerprint)
	store = load_trust_store(None, local)

	assert store.is_revoked(cert)


def test_verify_signature_document_requires_a_valid_signature_of_each_required_method(signing_pki: SigningPki) -> None:
	ml_dsa_cert, ml_dsa_key = signing_pki.issue_signer("ml-dsa signer", key=generate_signing_keypair(SigningAlgorithm.ML_DSA_87))
	ecdsa_cert, ecdsa_key = signing_pki.issue_signer("ecdsa signer", key=generate_signing_keypair(SigningAlgorithm.ECDSA_SHA384))
	trust_store = signing_pki.trust_store
	trust_store.required_methods = ["ML-DSA-87"]

	only_ecdsa = create_signature_document(_data(), ecdsa_key, [ecdsa_cert])
	result = _verify(only_ecdsa, trust_store)
	assert not result.valid
	assert result.reason == "No valid signature of the required method ML-DSA-87"

	both = create_signature_document(_data(), ecdsa_key, [ecdsa_cert])
	add_signature_to_document(both, ml_dsa_key, [ml_dsa_cert])
	assert _verify(both, trust_store).valid

	trust_store.required_methods = []
	assert _verify(only_ecdsa, trust_store).valid


def test_load_trust_store_ignores_mode_and_uib_anchor_of_shipped_file(tmp_path: Path, signing_pki: SigningPki) -> None:
	write_certs_to_file([signing_pki.root_cert], tmp_path / "uib.pem")
	(tmp_path / "trust.toml").write_text('mode = "enforce"\nuib_anchor = false\n[[anchor]]\nname = "uib"\nfile = "uib.pem"\n')

	store = load_trust_store(tmp_path / "trust.toml", tmp_path / "missing.toml")

	assert store.mode == "warn"
	assert [cert.subject for cert in store.trusted_roots] == [signing_pki.root_cert.subject]


def test_verify_signature_document_logs_ignored_invalid_signatures(signing_pki: SigningPki) -> None:
	valid_cert, valid_key = signing_pki.issue_signer("valid signer")
	invalid_cert, invalid_key = SigningPki.create("other root").issue_signer("invalid signer")
	doc = create_signature_document(_data(), invalid_key, [invalid_cert])
	add_signature_to_document(doc, valid_key, [valid_cert])

	with log_stream(LOG_WARNING, format="%(message)s") as stream:
		result = _verify(doc, signing_pki.trust_store)

	assert result.valid
	assert "Ignoring invalid signature of 'CN=invalid signer'" in stream.getvalue()


def test_create_signature_document_writes_signature_entry_with_type_algorithm_signer_and_base64_value(signing_pki: SigningPki) -> None:
	cert, key = signing_pki.issue_signer()

	entry = create_signature_document(_data(), key, [cert])["signatures"][0]

	assert entry["type"] == "x509"
	assert entry["signature_algorithm"] == signing_pki.algorithm.value
	assert entry["signer"] == "CN=test signer"
	assert entry["certificates"] == [as_pem(cert)]
	assert base64.b64decode(entry["value"], validate=True)


@pytest.mark.parametrize(
	("change", "message"),
	[
		({"type": "openpgp"}, "unknown type"),
		({"signature_algorithm": "ECDSA-SHA512"}, "unknown algorithm"),
	],
)
def test_verify_signature_document_skips_entries_of_unknown_type_or_algorithm(
	signing_pki: SigningPki, change: dict[str, str], message: str
) -> None:
	cert, key = signing_pki.issue_signer()
	other_cert, other_key = signing_pki.issue_signer("other signer")
	doc = create_signature_document(_data(), key, [cert])
	add_signature_to_document(doc, other_key, [other_cert])
	doc["signatures"][0].update(change)

	with log_stream(LOG_WARNING, format="%(message)s") as stream:
		result = _verify(doc, signing_pki.trust_store)

	assert result.valid
	assert len(result.signers) == 1
	assert message in stream.getvalue()


def test_verify_signature_document_is_invalid_if_all_entries_are_skipped(signing_pki: SigningPki) -> None:
	cert, key = signing_pki.issue_signer()
	doc = create_signature_document(_data(), key, [cert])
	doc["signatures"][0]["type"] = "openpgp"

	result = _verify(doc, signing_pki.trust_store)

	assert not result.valid
	assert result.reason == "No valid signature found"


def test_parse_signature_document_rejects_duplicate_keys_and_non_objects() -> None:
	with pytest.raises(ValueError, match="Duplicate key 'a'"):
		parse_signature_document('{"data": {"a": 1, "a": 2}}')
	with pytest.raises(TypeError):
		parse_signature_document("[]")


def test_describe_signer_certificate(signing_pki: SigningPki) -> None:
	cert, _ = signing_pki.issue_signer("tester")

	info = describe_signer_certificate(cert)

	assert info.identity == "CN=tester"
	assert info.issuer == "CN=test root"
	assert info.algorithm == signing_pki.algorithm
	assert info.not_valid_before == cert.not_valid_before_utc
	assert info.not_valid_after == cert.not_valid_after_utc
	assert info.fingerprint == cert_fingerprint_sha256(cert)


def test_check_signer_for_signing_returns_validity_and_warns_if_the_chain_expires_soon(signing_pki: SigningPki) -> None:
	cert, _ = signing_pki.issue_signer()

	with log_stream(LOG_WARNING, format="%(message)s") as stream:
		validity = check_signer_for_signing([cert], EKU_OPSI_PACKAGE)

	assert validity.identity == "CN=test signer"
	assert validity.valid_until == cert.not_valid_after_utc
	assert validity.expires_soon
	assert "expires on" in stream.getvalue()


def test_check_signer_for_signing_does_not_warn_if_the_chain_is_valid_long_enough() -> None:
	pki = SigningPki.create(root_valid_days=100)
	cert, _ = pki.issue_signer(valid_days=60)

	with log_stream(LOG_WARNING, format="%(message)s") as stream:
		validity = check_signer_for_signing([cert], EKU_OPSI_PACKAGE)

	assert not validity.expires_soon
	assert stream.getvalue() == ""


def test_check_signer_for_signing_uses_the_end_of_the_first_certificate_that_expires() -> None:
	pki = SigningPki.create(root_valid_days=100)
	intermediate = pki.issue_ca(valid_days=40)
	cert, _ = pki.issue_signer(issuer=intermediate, valid_days=39)

	validity = check_signer_for_signing([cert, intermediate[0]], EKU_OPSI_PACKAGE)

	assert validity.valid_until == cert.not_valid_after_utc


@pytest.mark.parametrize(
	("validity", "message"),
	[
		((datetime.timedelta(days=-2), datetime.timedelta(days=-1)), "is not currently valid"),
		((datetime.timedelta(days=1), datetime.timedelta(days=2)), "is not currently valid"),
	],
	ids=["expired", "not-yet-valid"],
)
def test_check_signer_for_signing_rejects_certificate_that_is_not_valid_now(
	signing_pki: SigningPki, validity: tuple[datetime.timedelta, datetime.timedelta], message: str
) -> None:
	now = datetime.datetime.now(datetime.UTC)
	cert, _ = signing_pki.issue_signer(validity=(now + validity[0], now + validity[1]))

	with pytest.raises(SigningError, match=message):
		check_signer_for_signing([cert], EKU_OPSI_PACKAGE)


@pytest.mark.parametrize("extended_key_usage", [[x509.OID_CODE_SIGNING], [EKU_OPSI_PACKAGE]], ids=["no-purpose", "no-code-signing"])
def test_check_signer_for_signing_rejects_certificate_that_is_not_allowed_to_sign_packages(
	signing_pki: SigningPki, extended_key_usage: list[x509.ObjectIdentifier]
) -> None:
	cert, _ = signing_pki.issue_signer(extended_key_usage=extended_key_usage)

	with pytest.raises(SigningError, match="not authorized"):
		check_signer_for_signing([cert], EKU_OPSI_PACKAGE)


def test_check_signer_for_signing_rejects_empty_and_too_long_chains(signing_pki: SigningPki) -> None:
	cert, _ = signing_pki.issue_signer()

	with pytest.raises(SigningError, match="No signer certificate"):
		check_signer_for_signing([], EKU_OPSI_PACKAGE)
	with pytest.raises(SigningError, match="Too many certificates"):
		check_signer_for_signing([cert, cert, cert, cert], EKU_OPSI_PACKAGE)


def test_check_signature_entry_accepts_matching_signature(signing_pki: SigningPki) -> None:
	cert, key = signing_pki.issue_signer()
	doc = create_signature_document(_data(), key, [cert])

	check_signature_entry(doc["signatures"][0], doc["data"])


def test_check_signature_entry_rejects_key_that_does_not_belong_to_the_certificate(signing_pki: SigningPki) -> None:
	cert, _ = signing_pki.issue_signer()
	doc = create_signature_document(_data(), generate_signing_keypair(signing_pki.algorithm), [cert])

	with pytest.raises(SigningError, match="does not match the signer certificate"):
		check_signature_entry(doc["signatures"][0], doc["data"])


def test_check_signature_entry_rejects_key_of_another_method_than_the_certificate(signing_pki: SigningPki) -> None:
	other_algorithm = next(algorithm for algorithm in SigningAlgorithm if algorithm != signing_pki.algorithm)
	cert, _ = signing_pki.issue_signer()
	doc = create_signature_document(_data(), generate_signing_keypair(other_algorithm), [cert])

	with pytest.raises(SigningError, match="of another method"):
		check_signature_entry(doc["signatures"][0], doc["data"])


@pytest.mark.parametrize("change", [{"value": "not base64!"}, {"certificates": []}])
def test_check_signature_entry_rejects_invalid_entry(signing_pki: SigningPki, change: dict[str, Any]) -> None:
	cert, key = signing_pki.issue_signer()
	doc = create_signature_document(_data(), key, [cert])
	doc["signatures"][0].update(change)

	with pytest.raises(SigningError, match="not valid"):
		check_signature_entry(doc["signatures"][0], doc["data"])

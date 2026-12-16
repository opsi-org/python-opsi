# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
Issuance of a signer certificate from a CSR with the key of the intermediate CA, see `signing-issuance.md` of opsi-spec.
"""

from __future__ import annotations

import datetime
import itertools
from pathlib import Path
from typing import TYPE_CHECKING, cast

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from cryptography.x509.oid import ExtendedKeyUsageOID

from opsi.crypt.signing._algorithm import SigningAlgorithm, SigningPrivateKey, SigningPublicKey, get_key_algorithm, is_issued_by
from opsi.crypt.signing._signing import EKU_OPSI_PACKAGE, _check_certificate_chain, check_ca_for_issuing
from opsi.crypt.signing._trust import SigningError, TrustStore

if TYPE_CHECKING:
	from cryptography.x509 import Certificate

ISSUANCE_DEFAULT_VALIDITY_DAYS = 365
ISSUANCE_MAX_VALIDITY_DAYS = 730

_SPKI = (Encoding.DER, PublicFormat.SubjectPublicKeyInfo)


def read_signing_request(csr_file: Path | str) -> x509.CertificateSigningRequest:
	"""
	Read a PKCS#10 certificate signing request and verify its self signature (proof of possession).

	Raises
	------
	SigningError
		If the file does not exist or cannot be read, the key is not of an allowed method, or the
		self signature of the CSR does not verify.
	"""
	csr_file = Path(csr_file)
	if not csr_file.is_file():
		raise SigningError(f"The CSR '{csr_file}' does not exist")
	try:
		csr = x509.load_pem_x509_csr(csr_file.read_bytes())
	except ValueError as err:
		raise SigningError(f"Could not read the CSR '{csr_file}': {err}") from err
	if get_key_algorithm(csr.public_key()) is None:
		raise SigningError(f"The key of the CSR is not of an allowed method: {', '.join(SigningAlgorithm)}")
	if not csr.is_signature_valid:
		raise SigningError("The CSR's signature does not verify (proof of possession failed)")
	return csr


def issue_signing_certificate(
	csr: x509.CertificateSigningRequest,
	*,
	ca_key: SigningPrivateKey,
	ca_cert_chain: list[Certificate],
	days: int | None = None,
	purpose: x509.ObjectIdentifier = EKU_OPSI_PACKAGE,
) -> tuple[list[Certificate], int]:
	"""
	Issue a signer certificate for `csr`, signed with `ca_key` of the intermediate CA `ca_cert_chain[0]`.

	Checks the intermediate CA certificate (`check_ca_for_issuing`), caps the requested validity to the
	remaining validity of the intermediate CA, builds the certificate (`CA:FALSE`, `digitalSignature`,
	`codeSigning` and `purpose`, subject and authority key identifiers, a random serial number of at
	least 128 bits) and verifies the result against `ca_cert_chain` before returning it, so that nothing
	invalid is ever written by the caller.

	Only a key file is supported for `ca_key` for now, not an external signing command: `cryptography`
	builds a certificate only with a private key object.

	Parameters
	----------
	csr : x509.CertificateSigningRequest
		A CSR read with `read_signing_request`.
	ca_key : SigningPrivateKey
		The key of the intermediate CA.
	ca_cert_chain : list[Certificate]
		The certificate of the intermediate CA first, then any certificates above it, without the root.
	days : int, optional
		The requested validity in days (1 to `ISSUANCE_MAX_VALIDITY_DAYS`). Without it, the default is
		`ISSUANCE_DEFAULT_VALIDITY_DAYS`, shortened without error if the intermediate CA expires sooner.
		An explicit value that exceeds the remaining validity of the intermediate CA is an error.
	purpose : ObjectIdentifier, default: EKU_OPSI_PACKAGE
		The extended key usage to grant, in addition to `codeSigning`.

	Returns
	-------
	tuple[list[Certificate], int] : The signer certificate first, then `ca_cert_chain`; and the number
	of days the certificate is actually valid for.

	Raises
	------
	SigningError
		If the intermediate CA certificate cannot be used to issue directly, the certificates of
		`ca_cert_chain` are not in order, the key of `ca_cert_chain[0]` does not match `ca_key`, `days`
		is out of range or exceeds the remaining validity of the intermediate CA, or the issued
		certificate does not verify against `ca_cert_chain`.
	"""
	if not ca_cert_chain:
		raise SigningError("No certificate of the intermediate CA")
	ca_cert = ca_cert_chain[0]
	if reason := check_ca_for_issuing(ca_cert, purpose):
		raise SigningError(f"The intermediate CA certificate {reason}")
	for cert, issuer in itertools.pairwise(ca_cert_chain):
		if not is_issued_by(cert, issuer):
			raise SigningError("The certificates of the intermediate CA are not in order")
	if get_key_algorithm(ca_key) is None:
		raise SigningError(f"The key of the intermediate CA is not of an allowed method: {', '.join(SigningAlgorithm)}")
	if ca_key.public_key().public_bytes(*_SPKI) != ca_cert.public_key().public_bytes(*_SPKI):
		raise SigningError("The key of the intermediate CA does not match 'ca_cert_chain[0]'")

	if days is not None:
		if not (1 <= days <= ISSUANCE_MAX_VALIDITY_DAYS):
			raise SigningError(f"The validity must be between 1 and {ISSUANCE_MAX_VALIDITY_DAYS} days")
		requested_days = days
	else:
		requested_days = ISSUANCE_DEFAULT_VALIDITY_DAYS

	now = datetime.datetime.now(datetime.UTC)
	not_before = now
	not_after = now + datetime.timedelta(days=requested_days)
	if not_after > ca_cert.not_valid_after_utc:
		if days is not None:
			raise SigningError(
				f"A validity of {days} days exceeds the remaining validity of the intermediate CA "
				f"(until {ca_cert.not_valid_after_utc.isoformat()})"
			)
		not_after = ca_cert.not_valid_after_utc
	actual_days = (not_after - not_before).days
	if actual_days < 1:
		raise SigningError(
			f"The intermediate CA expires in less than one day (at {ca_cert.not_valid_after_utc.isoformat()}), cannot issue a certificate"
		)

	builder = (
		x509.CertificateBuilder()
		.subject_name(csr.subject)
		.issuer_name(ca_cert.subject)
		.public_key(csr.public_key())
		.serial_number(x509.random_serial_number())
		.not_valid_before(not_before)
		.not_valid_after(not_after)
		.add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
		.add_extension(
			x509.KeyUsage(
				digital_signature=True,
				content_commitment=False,
				key_encipherment=False,
				data_encipherment=False,
				key_agreement=False,
				key_cert_sign=False,
				crl_sign=False,
				encipher_only=False,
				decipher_only=False,
			),
			critical=True,
		)
		.add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CODE_SIGNING, purpose]), critical=False)
		.add_extension(x509.SubjectKeyIdentifier.from_public_key(csr.public_key()), critical=False)
		.add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(cast(SigningPublicKey, ca_cert.public_key())), critical=False)
	)
	hash_algorithm = None if get_key_algorithm(ca_key) == SigningAlgorithm.ML_DSA_87 else hashes.SHA384()
	issued_cert = builder.sign(ca_key, hash_algorithm)

	chain = [issued_cert, *ca_cert_chain]
	if reason := _check_certificate_chain(chain, TrustStore(trusted_roots=[ca_cert]), purpose):
		raise SigningError(f"The issued certificate does not verify: {reason}")
	return chain, actual_days

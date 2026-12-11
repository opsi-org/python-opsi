# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
The certificate signing request (CSR) of a signer, see `signing-issuance.md` of opsi-spec.
"""

from __future__ import annotations

from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.serialization import Encoding
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from opsi.crypt.signing._algorithm import SigningAlgorithm, SigningPrivateKey, generate_signing_keypair, get_key_algorithm
from opsi.crypt.signing._identity import get_pending_key_file, save_pending_key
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


def request_signing_certificate(
	common_name: str,
	organization: str | None = None,
	*,
	csr_file: Path | str,
	algorithm: SigningAlgorithm = SigningAlgorithm.ML_DSA_87,
	passphrase: str | None = None,
	overwrite: bool = False,
	key_file: Path | str | None = None,
) -> Path:
	"""
	Create a key pair and write a CSR for it. The key waits until the certificate is installed with `install_signing_identity`.

	The CSR is written first and the key is only saved afterwards, and the CSR is removed again if the key cannot
	be saved. So there is never a pending key that blocks the next request without a CSR to send, and never
	a CSR whose key does not exist.

	Parameters
	----------
	common_name : str
		The identity of the signer.
	organization : str, optional
		The organization of the signer.
	csr_file : Path | str
		Where to write the CSR (PEM).
	algorithm : SigningAlgorithm, default: ML_DSA_87
		The method of the new key.
	passphrase : str, optional
		The passphrase to encrypt the key with. Without it the key is saved unencrypted.
	overwrite : bool, default: False
		Replace an existing CSR file and an existing pending key.
	key_file : Path | str, optional
		The file for the pending key. The default is `get_pending_key_file()`.

	Returns
	-------
	Path : The file of the pending key.

	Raises
	------
	SigningError
		If a file exists and `overwrite` is not set, or a file cannot be written.
	"""
	csr_file = Path(csr_file)
	key_file = Path(key_file) if key_file else get_pending_key_file()
	if not overwrite:
		for path in (csr_file, key_file):
			if path.exists():
				raise SigningError(f"'{path}' already exists")
	key = generate_signing_keypair(algorithm)
	csr = create_signing_request(key, common_name, organization)
	try:
		csr_file.write_bytes(csr.public_bytes(Encoding.PEM))
	except OSError as err:
		raise SigningError(f"Could not write the CSR to '{csr_file}': {err}") from err
	try:
		return save_pending_key(key, passphrase, overwrite=overwrite, key_file=key_file)
	except (SigningError, OSError):
		csr_file.unlink(missing_ok=True)
		raise

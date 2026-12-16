# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

import re
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path
from typing import cast, overload
from warnings import deprecated

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePrivateKey, EllipticCurvePublicKey
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PrivateKey, MLDSA87PublicKey
from cryptography.x509 import CertificateBuilder, CertificateSigningRequestBuilder

from opsi.logging import get_logger

PRIVATE_KEY_CIPHER = "DES3"
CA_KEY_BITS = 4096
SERVER_KEY_BITS = 4096

logger = get_logger("opsi")

CertPrivateKey = rsa.RSAPrivateKey | EllipticCurvePrivateKey | MLDSA87PrivateKey
CertPublicKey = rsa.RSAPublicKey | EllipticCurvePublicKey | MLDSA87PublicKey


def _signature_hash_algorithm(key: CertPrivateKey) -> hashes.SHA256 | hashes.SHA384 | None:
	"""Hash algorithm for the signature of a certificate: none for ML-DSA, SHA-384 for the curve P-384 and SHA-256 otherwise."""
	if isinstance(key, MLDSA87PrivateKey):
		return None
	if isinstance(key, EllipticCurvePrivateKey) and isinstance(key.curve, ec.SECP384R1):
		return hashes.SHA384()
	return hashes.SHA256()


def x509_name_to_dict(x509_name: x509.Name) -> dict[str, str]:
	subject = {}
	for attr, oid in {
		"C": x509.NameOID.COUNTRY_NAME,
		"ST": x509.NameOID.STATE_OR_PROVINCE_NAME,
		"L": x509.NameOID.LOCALITY_NAME,
		"O": x509.NameOID.ORGANIZATION_NAME,
		"OU": x509.NameOID.ORGANIZATIONAL_UNIT_NAME,
		"CN": x509.NameOID.COMMON_NAME,
		"emailAddress": x509.NameOID.EMAIL_ADDRESS,
	}.items():
		attrs = x509_name.get_attributes_for_oid(oid)
		if not attrs or not attrs[0].value:
			continue
		subject[attr] = attrs[0].value if isinstance(attrs[0].value, str) else attrs[0].value.decode("utf-8")
	return subject


@deprecated("Use x509_name_to_dict instead")
def subject_to_dict(subject: x509.Name) -> dict[str, str]:
	return x509_name_to_dict(subject)


def x509_name_from_dict(subject: dict[str, str | None]) -> x509.Name:
	name_attributes = []
	if val := subject.get("countryName") or subject.get("C"):
		name_attributes.append(x509.NameAttribute(x509.NameOID.COUNTRY_NAME, val))
	if val := subject.get("stateOrProvinceName") or subject.get("ST"):
		name_attributes.append(x509.NameAttribute(x509.NameOID.STATE_OR_PROVINCE_NAME, val))
	if val := subject.get("localityName") or subject.get("L"):
		name_attributes.append(x509.NameAttribute(x509.NameOID.LOCALITY_NAME, val))
	if val := subject.get("organizationName") or subject.get("O"):
		name_attributes.append(x509.NameAttribute(x509.NameOID.ORGANIZATION_NAME, val))
	if val := subject.get("organizationalUnitName") or subject.get("OU"):
		name_attributes.append(x509.NameAttribute(x509.NameOID.ORGANIZATIONAL_UNIT_NAME, val))
	if val := subject.get("commonName") or subject.get("CN"):
		name_attributes.append(x509.NameAttribute(x509.NameOID.COMMON_NAME, val))
	if val := subject.get("emailAddress"):
		name_attributes.append(x509.NameAttribute(x509.NameOID.EMAIL_ADDRESS, val))
	return x509.Name(name_attributes)


def create_x509_name(subject: dict[str, str | None] | None = None) -> x509.Name:
	subj: dict[str, str | None] = {
		"C": "DE",
		"ST": "RP",
		"L": "MAINZ",
		"O": "uib",
		"OU": "opsi",
		"CN": "opsi",
		"emailAddress": "info@opsi.org",
	}
	subj.update(subject or {})
	return x509_name_from_dict(subj)


def as_pem(cert_or_key: x509.Certificate | CertPrivateKey, passphrase: str | None = None) -> str:
	if isinstance(cert_or_key, x509.Certificate):
		if passphrase:
			raise ValueError("Passphrase not supported for certificates")
		return cert_or_key.public_bytes(encoding=serialization.Encoding.PEM).decode("ascii")
	if isinstance(cert_or_key, (rsa.RSAPrivateKey, EllipticCurvePrivateKey, MLDSA87PrivateKey)):
		return cert_or_key.private_bytes(
			encoding=serialization.Encoding.PEM,
			format=serialization.PrivateFormat.PKCS8,
			encryption_algorithm=serialization.BestAvailableEncryption(passphrase.encode("utf-8"))
			if passphrase
			else serialization.NoEncryption(),
		).decode("ascii")
	raise TypeError(f"Invalid type: {cert_or_key}")


def read_key_from_file(key_file: str | Path, passphrase: str | None = None) -> CertPrivateKey:
	if not isinstance(key_file, Path):
		key_file = Path(key_file)
	try:
		private_key = serialization.load_pem_private_key(
			key_file.read_text(encoding="utf-8").encode("utf-8"), password=passphrase.encode("utf-8") if passphrase else None
		)
		if not isinstance(private_key, (rsa.RSAPrivateKey, EllipticCurvePrivateKey, MLDSA87PrivateKey)):
			raise TypeError(f"Not a RSA or EC private key, but {private_key.__class__.__name__}")
		return private_key
	except ValueError as err:
		raise RuntimeError(f"Failed to load private key from '{key_file}': {err}") from err


def read_certs_from_file(cert_file: str | Path) -> list[x509.Certificate]:
	"""
	Load one or more PEM encoded certificates from a file.
	"""
	cert_file = Path(cert_file)
	ca_certs: list[x509.Certificate] = []
	for match in re.finditer(r"(-+BEGIN CERTIFICATE-+.*?-+END CERTIFICATE-+)", cert_file.read_text(encoding="utf-8"), re.DOTALL):
		try:
			ca_certs.append(x509.load_pem_x509_certificate(match.group(1).encode("ascii")))
		except Exception:
			logger.error("Failed to load certificate from '%s'", cert_file, exc_info=True)
	return ca_certs


def write_certs_to_file(certs: list[x509.Certificate], cert_file: str | Path) -> None:
	cert_file = Path(cert_file)
	cert_file.write_text("".join(as_pem(c) for c in certs), encoding="utf-8")


def is_self_signed(ca_cert: x509.Certificate) -> bool:
	return ca_cert.issuer == ca_cert.subject


def create_ca(
	*,
	subject: x509.Name | dict[str, str],
	valid_days: int,
	key: CertPrivateKey | None = None,
	bits: int = CA_KEY_BITS,
	permitted_domains: list[str] | set[str] | tuple[str] | None = None,
	ca_key: CertPrivateKey | None = None,
	ca_cert: x509.Certificate | None = None,
	path_length: int = 0,
	extended_key_usage: list[x509.ObjectIdentifier] | None = None,
) -> tuple[x509.Certificate, CertPrivateKey]:
	if not isinstance(subject, x509.Name):
		subject = x509_name_from_dict(cast(dict[str, str | None], subject))

	cn_attr = subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)
	if not cn_attr or not cn_attr[0].value:
		raise ValueError("commonName missing in subject")

	if not key:
		logger.notice("Creating CA keypair")
		key = rsa.generate_private_key(public_exponent=65537, key_size=bits)
	if not ca_key:
		# Self signed
		ca_key = key

	builder = CertificateBuilder(
		issuer_name=ca_cert.subject if ca_cert else subject,
		subject_name=subject,
		public_key=key.public_key(),
		serial_number=x509.random_serial_number(),
		not_valid_before=datetime.now(tz=UTC),
		not_valid_after=datetime.now(tz=UTC) + timedelta(days=valid_days),
	)
	builder = builder.add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
	# The authority key identifier must reference the *issuer's* key, not the new cert's own
	# key - those only happen to be the same key when self-signed (ca_key defaults to key
	# above), which is the only way this function has been called anywhere so far. Using
	# ca_key.public_key() here keeps that case identical while making issuing an intermediate
	# (ca_key/ca_cert explicitly given) correct too.
	builder = builder.add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
	# path_length=0 (the long-standing default here) means this CA must not issue intermediate
	# CA certificates; a root that needs to issue exactly one tier of intermediates passes 1.
	builder = builder.add_extension(x509.BasicConstraints(ca=True, path_length=path_length), critical=True)
	builder = builder.add_extension(
		x509.KeyUsage(
			digital_signature=True,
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
	if extended_key_usage:
		builder = builder.add_extension(x509.ExtendedKeyUsage(extended_key_usage), critical=False)
	if permitted_domains:
		# https://datatracker.ietf.org/doc/html/rfc5280#section-4.2.1.10
		# When the constraint begins with a period, it MAY be
		# expanded with one or more labels.  That is, the constraint
		# ".example.com" is satisfied by both host.example.com and
		# my.host.example.com.  However, the constraint ".example.com" is not
		# satisfied by "example.com".

		# The name constraints extension is a multi-valued extension.
		# The name should begin with the word permitted or excluded followed by a ;.
		# The rest of the name and the value follows the syntax of subjectAltName
		# except email:copy is not supported and the IP form should consist of
		# an IP addresses and subnet mask separated by a /.

		# python cryprography does not support name constraints
		# starting with "." on validation (malformed DNS name constraint: .mycompany.com)
		# stripping the leading "." for now
		builder = builder.add_extension(
			x509.NameConstraints(permitted_subtrees=[x509.DNSName(dom.lstrip(".")) for dom in permitted_domains], excluded_subtrees=None),
			critical=True,
		)
	return (builder.sign(ca_key, _signature_hash_algorithm(ca_key)), key)


@overload
def create_server_cert(
	*,
	subject: x509.Name | dict[str, str],
	valid_days: int,
	ip_addresses: set,
	hostnames: set,
	ca_key: CertPrivateKey,
	ca_cert: x509.Certificate,
	key: CertPrivateKey | None = None,
	bits: int = SERVER_KEY_BITS,
	key_usage: x509.KeyUsage | None = None,
	extended_key_usage: list[x509.ObjectIdentifier] | None = None,
) -> tuple[x509.Certificate, CertPrivateKey]: ...


@overload
def create_server_cert(
	*,
	subject: x509.Name | dict[str, str],
	valid_days: int,
	ip_addresses: set,
	hostnames: set,
	ca_key: CertPrivateKey,
	ca_cert: x509.Certificate,
	public_key: CertPublicKey,
	bits: int = SERVER_KEY_BITS,
	key_usage: x509.KeyUsage | None = None,
	extended_key_usage: list[x509.ObjectIdentifier] | None = None,
) -> tuple[x509.Certificate, None]: ...


def create_server_cert(
	*,
	subject: x509.Name | dict[str, str],
	valid_days: int,
	ip_addresses: set,
	hostnames: set,
	ca_key: CertPrivateKey,
	ca_cert: x509.Certificate,
	key: CertPrivateKey | None = None,
	bits: int = SERVER_KEY_BITS,
	public_key: CertPublicKey | None = None,
	key_usage: x509.KeyUsage | None = None,
	extended_key_usage: list[x509.ObjectIdentifier] | None = None,
) -> tuple[x509.Certificate, CertPrivateKey | None]:
	if not isinstance(subject, x509.Name):
		subject = x509_name_from_dict(cast(dict[str, str | None], subject))

	cn_attr = subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)
	if not cn_attr or not cn_attr[0].value:
		raise ValueError("commonName missing in subject")

	# public_key: the caller already has a public key (e.g. from a CSR) and the matching
	# private key must never be seen here at all - build and return just the certificate.
	# Otherwise, generate a keypair if the caller didn't supply one, and return it too.
	returned_key = key
	if public_key is None:
		if not key:
			logger.info("Creating server key pair")
			key = rsa.generate_private_key(public_exponent=65537, key_size=bits)
			returned_key = key
		public_key = key.public_key()

	hostnames.add(cn_attr[0].value)
	alt_names = [x509.DNSName(hn) for hn in hostnames] + [x509.IPAddress(ip_address(ip)) for ip in ip_addresses]

	builder = CertificateBuilder(
		issuer_name=ca_cert.subject,
		subject_name=subject,
		public_key=public_key,
		serial_number=x509.random_serial_number(),
		not_valid_before=datetime.now(tz=UTC),
		not_valid_after=datetime.now(tz=UTC) + timedelta(days=valid_days),
	)
	builder = builder.add_extension(x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False)
	builder = builder.add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
	builder = builder.add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
	builder = builder.add_extension(
		key_usage
		or x509.KeyUsage(
			digital_signature=True,
			content_commitment=True,
			key_encipherment=True,
			data_encipherment=False,
			key_agreement=False,
			key_cert_sign=False,
			crl_sign=False,
			encipher_only=False,
			decipher_only=False,
		),
		critical=True,
	)
	builder = builder.add_extension(
		x509.ExtendedKeyUsage(
			extended_key_usage or [x509.OID_SERVER_AUTH, x509.OID_CLIENT_AUTH, x509.OID_CODE_SIGNING, x509.OID_EMAIL_PROTECTION]
		),
		critical=False,
	)
	builder = builder.add_extension(x509.SubjectAlternativeName(alt_names), critical=False)
	return (builder.sign(ca_key, _signature_hash_algorithm(ca_key)), returned_key)


def create_server_cert_signing_request(
	*,
	subject: x509.Name | dict[str, str],
	ip_addresses: set,
	hostnames: set,
	key: CertPrivateKey | None = None,
	bits: int = SERVER_KEY_BITS,
) -> tuple[x509.CertificateSigningRequest, CertPrivateKey]:
	if not isinstance(subject, x509.Name):
		subject = x509_name_from_dict(cast(dict[str, str | None], subject))

	cn_attr = subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)
	if not cn_attr or not cn_attr[0].value:
		raise ValueError("commonName missing in subject")

	if not key:
		logger.info("Creating server key pair")
		key = rsa.generate_private_key(public_exponent=65537, key_size=bits)

	hostnames.add(cn_attr[0].value)
	alt_names = [x509.DNSName(hn) for hn in hostnames] + [x509.IPAddress(ip_address(ip)) for ip in ip_addresses]

	builder = CertificateSigningRequestBuilder(subject_name=subject)
	builder = builder.add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
	builder = builder.add_extension(x509.SubjectAlternativeName(alt_names), critical=False)
	return (builder.sign(key, _signature_hash_algorithm(key)), key)


def cert_fingerprint_sha256(cert: x509.Certificate) -> str:
	"""SHA-256 fingerprint of the DER encoded certificate. Use this to identify a certificate, for example to pass to `revoke_fingerprint`."""
	return cert.fingerprint(hashes.SHA256()).hex().lower()


def public_key_fingerprint_sha256(public_key: CertPublicKey) -> str:
	"""
	SHA-256 fingerprint of the DER encoded `SubjectPublicKeyInfo`, for a key that has no certificate yet
	(for example a CSR). This is a different value than `cert_fingerprint_sha256` of the resulting
	certificate: never pass the result of this function to `revoke_fingerprint`, which expects a
	certificate fingerprint.
	"""
	der = public_key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
	digest = hashes.Hash(hashes.SHA256())
	digest.update(der)
	return digest.finalize().hex().lower()


def format_signer_name(name: x509.Name) -> str:
	"""
	Human-readable form of the name of a signer or its issuer - rfc4514_string() alone renders
	emailAddress as the bare dotted OID (RFC 4514 defines no short name for it), which makes
	two signers who only differ by email look identical at a glance.
	"""
	return name.rfc4514_string(attr_name_overrides={x509.NameOID.EMAIL_ADDRESS: "E"})


def format_signer_subject(cert: x509.Certificate) -> str:
	"""Human-readable identity of a signer certificate, see `format_signer_name`."""
	return format_signer_name(cert.subject)

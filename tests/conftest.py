# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

from __future__ import annotations

import datetime
import os
import sys
import threading
import time
from dataclasses import dataclass
from functools import lru_cache
from subprocess import check_output
from typing import Any, cast

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PrivateKey
from packaging.version import Version

from opsi.crypt.signing import EKU_OPSI_PACKAGE, SigningAlgorithm, generate_signing_keypair
from opsi.crypt.signing._algorithm import SigningPrivateKey
from opsi.crypt.signing._trust import TrustStore
from opsi.crypt.ssl import create_ca, create_server_cert
from opsi.logging import logging_config
from opsi.system.info import get_system

START_THREADS_STASH_KEY = pytest.StashKey[set[threading.Thread]]()


@lru_cache
def _admin_permissions() -> bool:
	try:
		return os.geteuid() == 0
	except AttributeError:
		import ctypes

		return cast(Any, ctypes).windll.shell32.IsUserAnAdmin() != 0


@lru_cache
def _storage_utils() -> bool:
	try:
		sfdisk_version = check_output(["sfdisk", "--version"]).decode().split("\n", 1)[0].split()[-1]
		if Version(sfdisk_version) < Version("2.37.2"):
			raise RuntimeError("sfdisk version >= 2.37.2 required")
		lsblk_version = check_output(["lsblk", "--version"]).decode().split("\n", 1)[0].split()[-1]
		if Version(lsblk_version) < Version("2.37.2"):
			raise RuntimeError("lsblk version >= 2.37.2 required")
		mssys_version = check_output(["ms-sys", "--version"]).decode().split("\n", 1)[0].split()[-1]
		if Version(mssys_version) < Version("2.8.0"):
			raise RuntimeError("ms-sys version >= 2.8.0 required")
		check_output(["ntfslabel", "--version"])
		check_output(["mkfs.ntfs", "--version"])
		check_output(["ntfsresize", "--version"])
		check_output(["losetup", "--version"])
	except Exception:
		return False
	return True


def storage_tests_required() -> bool:
	"""Whether tests that need the storage utilities must fail instead of being skipped, set in the CI."""
	return os.environ.get("OPSI_TEST_REQUIRE_STORAGE_UTILS") == "1"


def skip_or_fail_storage_test(reason: str) -> None:
	"""Skip the current test, or fail it if the storage tests are required."""
	if storage_tests_required():
		pytest.fail(reason)
	pytest.skip(reason)


@lru_cache
def _running_in_docker() -> bool:
	return os.path.exists("/.dockerenv")


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
	# Run logging tests last, as they are messing up pytests logging
	items.sort(key=lambda item: 2 if "logging" in item.path.parts[-3:] else 1)


def pytest_runtest_setup(item: pytest.Item) -> None:
	for marker in item.iter_markers():
		if marker.name in ("windows", "linux", "macos", "posix"):
			supported_platforms = ["linux", "macos"] if marker.name == "posix" else [marker.name]
			system_name = get_system()
			if system_name not in supported_platforms:
				pytest.skip(f"Test only runs on {' or '.join(supported_platforms)}, not on {system_name}")
				return
		if marker.name == "admin_permissions" and not _admin_permissions():
			pytest.skip("No admin permissions")
			return
		if marker.name == "not_in_docker" and _running_in_docker():
			pytest.skip("Cannot run in docker")
			return
		if marker.name == "storage_utils" and not _storage_utils():
			skip_or_fail_storage_test("Requires sfdisk, lsblk, ms-sys, ntfs-3g/ntfsprogs and losetup")
			return

	item.stash[START_THREADS_STASH_KEY] = set(threading.enumerate())


@pytest.hookimpl(trylast=True)
def pytest_runtest_teardown(item: pytest.Item) -> None:
	# Reset log level
	logging_config(stderr_level=0)

	for wait in range(6):
		left_over_threads = {
			t
			for t in threading.enumerate()
			if t.is_alive()
			and t.name not in ("MainThread", "ServiceConnectionThread")
			and "ThreadPoolExecutor" not in str((getattr(t, "_args", None) or [None])[0])
		} - item.stash.get(START_THREADS_STASH_KEY, set())
		if not left_over_threads:
			break
		if wait >= 5:
			print("Left over threads after test:", file=sys.stderr)
			for thread in left_over_threads:
				print(thread.__dict__, file=sys.stderr)
			raise RuntimeError(f"Left over threads after test: {left_over_threads}")
		time.sleep(1)


_KEY_USAGE_FLAGS = (
	"digital_signature",
	"content_commitment",
	"key_encipherment",
	"data_encipherment",
	"key_agreement",
	"key_cert_sign",
	"crl_sign",
	"encipher_only",
	"decipher_only",
)


@dataclass
class SigningPki:
	"""A root CA with a trust store that trusts it, and helpers to issue certificates below it."""

	root_cert: x509.Certificate
	root_key: SigningPrivateKey
	trust_store: TrustStore
	algorithm: SigningAlgorithm

	@classmethod
	def create(
		cls,
		common_name: str = "test root",
		root_path_length: int = 1,
		algorithm: SigningAlgorithm = SigningAlgorithm.ML_DSA_87,
		root_valid_days: int = 10,
	) -> SigningPki:
		root_key = generate_signing_keypair(algorithm)
		root_cert, _ = create_ca(subject={"CN": common_name}, valid_days=root_valid_days, key=root_key, path_length=root_path_length)
		return cls(
			root_cert=root_cert, root_key=root_key, trust_store=TrustStore(mode="enforce", trusted_roots=[root_cert]), algorithm=algorithm
		)

	def issue_ca(
		self,
		common_name: str = "test intermediate",
		*,
		issuer: tuple[x509.Certificate, SigningPrivateKey] | None = None,
		path_length: int = 0,
		valid_days: int = 5,
		extended_key_usage: list[x509.ObjectIdentifier] | None = None,
	) -> tuple[x509.Certificate, SigningPrivateKey]:
		"""Issue an intermediate CA certificate. The issuer defaults to the root CA."""
		issuer_cert, issuer_key = issuer or (self.root_cert, self.root_key)
		key = generate_signing_keypair(self.algorithm)
		cert, _ = create_ca(
			subject={"CN": common_name},
			valid_days=valid_days,
			key=key,
			ca_key=issuer_key,
			ca_cert=issuer_cert,
			path_length=path_length,
			extended_key_usage=extended_key_usage or [x509.OID_CODE_SIGNING, EKU_OPSI_PACKAGE],
		)
		return cert, key

	def issue_signer(
		self,
		common_name: str = "test signer",
		eku: x509.ObjectIdentifier = EKU_OPSI_PACKAGE,
		*,
		issuer: tuple[x509.Certificate, SigningPrivateKey] | None = None,
		valid_days: int = 1,
		key: SigningPrivateKey | None = None,
		key_usage: x509.KeyUsage | None = None,
		extended_key_usage: list[x509.ObjectIdentifier] | None = None,
		validity: tuple[datetime.datetime, datetime.datetime] | None = None,
	) -> tuple[x509.Certificate, SigningPrivateKey]:
		"""
		Issue a signer certificate for the purpose `eku`. The issuer defaults to the root CA.

		`validity` sets the start and the end of the validity, for example to issue an expired certificate.
		"""
		issuer_cert, issuer_key = issuer or (self.root_cert, self.root_key)
		key = key or generate_signing_keypair(self.algorithm)
		if validity:
			builder = (
				x509.CertificateBuilder()
				.subject_name(x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, common_name)]))
				.issuer_name(issuer_cert.subject)
				.public_key(key.public_key())
				.serial_number(x509.random_serial_number())
				.not_valid_before(validity[0])
				.not_valid_after(validity[1])
				.add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
				.add_extension(
					key_usage or x509.KeyUsage(**{flag: flag == "digital_signature" for flag in _KEY_USAGE_FLAGS}), critical=True
				)
				.add_extension(x509.ExtendedKeyUsage(extended_key_usage or [x509.OID_CODE_SIGNING, eku]), critical=False)
			)
			algorithm = None if isinstance(issuer_key, MLDSA87PrivateKey) else hashes.SHA384()
			return builder.sign(issuer_key, algorithm), key
		cert, _ = create_server_cert(
			subject={"CN": common_name},
			valid_days=valid_days,
			ip_addresses=set(),
			hostnames=set(),
			ca_key=issuer_key,
			ca_cert=issuer_cert,
			public_key=key.public_key(),
			key_usage=key_usage,
			extended_key_usage=extended_key_usage or [x509.OID_CODE_SIGNING, eku],
		)
		return cert, key


@pytest.fixture(params=list(SigningAlgorithm), ids=[algorithm.value for algorithm in SigningAlgorithm])
def signing_pki(request: pytest.FixtureRequest) -> SigningPki:
	"""A signing PKI for every allowed method."""
	return SigningPki.create(algorithm=request.param)

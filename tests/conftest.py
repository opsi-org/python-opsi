# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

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
from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePrivateKey
from packaging.version import Version

from opsi.crypt.signing import EKU_OPSI_PACKAGE, generate_signing_keypair
from opsi.crypt.signing._trust import TrustStore
from opsi.crypt.ssl import create_ca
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
	except Exception:
		return False
	return True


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
			pytest.skip("Requires sfdisk/lsblk/ms-sys")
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


@dataclass
class SigningPki:
	"""A root CA with a trust store that trusts it."""

	root_cert: x509.Certificate
	root_key: EllipticCurvePrivateKey
	trust_store: TrustStore

	def issue_signer(
		self, common_name: str = "test signer", eku: x509.ObjectIdentifier = EKU_OPSI_PACKAGE
	) -> tuple[x509.Certificate, EllipticCurvePrivateKey]:
		"""Issue a signer certificate below the root CA that is valid for the purpose `eku`."""
		key = generate_signing_keypair()
		cert, _ = create_ca(
			subject={"CN": common_name},
			valid_days=1,
			key=key,
			ca_key=self.root_key,
			ca_cert=self.root_cert,
			path_length=0,
			extended_key_usage=[eku],
		)
		return cert, key


@pytest.fixture
def signing_pki() -> SigningPki:
	root_key = generate_signing_keypair()
	root_cert, _ = create_ca(subject={"CN": "test root"}, valid_days=2, key=root_key, path_length=1)
	return SigningPki(root_cert=root_cert, root_key=root_key, trust_store=TrustStore(mode="enforce", trusted_roots=[root_cert]))

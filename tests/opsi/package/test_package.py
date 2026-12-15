# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

from __future__ import annotations

import base64
import datetime
import io
import json
import tarfile
import time
from contextlib import nullcontext
from os import symlink
from pathlib import Path
from shutil import copy
from typing import Any, Literal
from unittest.mock import patch

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from hypothesis import given, settings
from hypothesis.strategies import sampled_from

from opsi.archive import ArchiveProgress, ArchiveProgressListener
from opsi.crypt.hash import FileHashAlgorithm, hash_file
from opsi.crypt.signing import generate_signing_keypair
from opsi.crypt.signing._algorithm import verify_data
from opsi.crypt.signing._signing import add_signature_to_document, create_signature_document
from opsi.crypt.signing._trust import SigningError, TrustStore
from opsi.crypt.ssl import cert_fingerprint_sha256
from opsi.logging import LOG_WARNING
from opsi.opsi.package import (
	OpsiPackage,
	PackageDependency,
	PackageVerificationError,
	add_signature_to_package,
	create_package_content_file,
	create_package_md5_file,
	create_package_zsync_file,
	create_product_dependencies,
	open_package_archive,
	package_data_from_archive,
	parse_package_content_file,
	read_package_signature_file,
	remove_signature_entries,
	sign_package_archive,
	verify_package_archive,
)
from opsi.opsi.package._associated_files import PackageContentFileEntry, PackageContentFileEntryType
from opsi.opsi.package._signing import (
	OPSI_SIGNATURE_FILENAME,
	PACKAGE_ARCHIVE_HASH_ALGORITHM_NAME,
	_replace_signature_file,
	build_package_signature_data,
)
from opsi.opsi.service.model.object import NetbootProduct
from opsi.serialization import json_encode
from opsi.system.file.temp import TempDir
from opsi.testing.helper import log_stream
from tests.conftest import SigningPki

TEST_DATA = Path("tests") / "data" / "opsipackage"
LEGACY_CHANGELOG = """localboot_new (42.0-1337) testing; urgency=low

  * Initial package

 -- test <test@uib.de>  Wed, 18 Jan 2023 12:48:39 +0000"""


def print_info(package: OpsiPackage) -> None:
	print(package.product)
	print(package.product_properties)
	print(package.product_dependencies)
	print(package.package_dependencies)


def test_compare_version_with_control_file() -> None:
	control = TEST_DATA / "control"
	control_toml = TEST_DATA / "control.toml"
	test_package = OpsiPackage()
	test_package.parse_control_file(control_toml)
	assert test_package.compare_version_with_control_file(control, "=") is True


def test_find_and_parse_control_file() -> None:
	control = TEST_DATA / "control"
	control_toml = TEST_DATA / "control.toml"
	test_package = OpsiPackage()

	with TempDir() as temp_dir:
		copy(control, temp_dir / "control")
		assert test_package.find_and_parse_control_file(temp_dir) == temp_dir / "control"

	with TempDir() as temp_dir:
		copy(control_toml, temp_dir / "control.toml")
		assert test_package.find_and_parse_control_file(temp_dir) == temp_dir / "control.toml"

	with TempDir() as temp_dir:
		copy(control, temp_dir / "control")
		copy(control_toml, temp_dir / "control.toml")
		assert test_package.find_and_parse_control_file(temp_dir) == temp_dir / "control.toml"

	with TempDir() as temp_dir:
		opsi_dir = temp_dir / "OPSI"
		opsi_dir.mkdir()
		copy(control, opsi_dir / "control")
		assert test_package.find_and_parse_control_file(temp_dir) == opsi_dir / "control"

	with TempDir() as temp_dir:
		opsi_dir = temp_dir / "OPSI"
		opsi_custom_dir = temp_dir / "OPSI.custom"
		opsi_dir.mkdir()
		opsi_custom_dir.mkdir()
		copy(control, opsi_dir / "control")
		copy(control_toml, opsi_custom_dir / "control.toml")
		assert test_package.find_and_parse_control_file(temp_dir) == opsi_custom_dir / "control.toml"

	# Prefer toml over custom
	with TempDir() as temp_dir:
		opsi_dir = temp_dir / "OPSI"
		opsi_custom_dir = temp_dir / "OPSI.test"
		opsi_dir.mkdir()
		opsi_custom_dir.mkdir()
		copy(control_toml, opsi_dir / "control.toml")
		copy(control, opsi_custom_dir / "control")
		assert test_package.find_and_parse_control_file(temp_dir) == opsi_dir / "control.toml"


@pytest.mark.parametrize(
	"form",
	("legacy", "new"),
)
def test_load_control(form: str) -> None:
	package = OpsiPackage()
	if form == "legacy":
		package.parse_control_file_legacy(TEST_DATA / "control")
	elif form == "new":
		package.parse_control_file(TEST_DATA / "control.toml")
	print_info(package)
	assert package.product.id == "localboot_new"
	assert package.product.name == "localboot new"
	assert package.product.description == r"this is a localboot new test package (installs to c:\program files\localboot_new)"
	assert package.product.advice == "use the new one"
	assert package.product.productVersion == "42.0"
	assert package.product.packageVersion == "1337"
	assert not package.product.licenseRequired
	assert package.product.priority == 0
	assert len(package.product_properties) == 3
	for prop in package.product_properties:
		if prop.propertyId == "propname":
			assert prop.description == r"this is a dummy property (the\directory)"
			assert prop.multiValue is False
			assert prop.editable is True
			assert prop.defaultValues == ["a"]
			assert prop.possibleValues
			assert set(prop.possibleValues) == {"a", "b"}
		elif prop.propertyId == "propname2":
			assert prop.description == "this is an other property"
			assert prop.multiValue is True
			assert prop.editable is False
			assert prop.defaultValues == []
			assert prop.possibleValues
			assert set(prop.possibleValues) == {"x", "y", "z"}
		elif prop.propertyId == "boolprop":
			assert prop.description == "this is a bool property"
			assert prop.multiValue is False
			assert prop.editable is False
			assert prop.defaultValues == [False]
			assert prop.possibleValues
			assert set(prop.possibleValues) == {True, False}
		else:
			raise ValueError(f"Did not expect propertyId {prop.propertyId}")

	assert len(package.product_dependencies) == 2

	assert package.product_dependencies[0].productAction == "setup"
	assert package.product_dependencies[0].requiredProductId == "hwaudit"
	assert package.product_dependencies[0].requiredInstallationStatus == "installed"
	assert package.product_dependencies[0].requirementType == "before"
	assert package.product_dependencies[0].requiredAction is None

	assert package.product_dependencies[1].productAction == "setup"
	assert package.product_dependencies[1].requiredProductId == "swaudit"
	assert package.product_dependencies[1].requiredInstallationStatus is None
	assert package.product_dependencies[1].requirementType == "after"
	assert package.product_dependencies[1].requiredAction == "setup"
	if form == "legacy":
		print(package.changelog)
		assert package.changelog == LEGACY_CHANGELOG


@pytest.mark.parametrize(
	("source", "destination"),
	(
		("legacy", "legacy"),
		("legacy", "new"),
		("new", "legacy"),
		("new", "new"),
	),
)
def test_generate_control(source: str, destination: str) -> None:
	package = OpsiPackage()
	if source == "new":
		control_file = TEST_DATA / "control.toml"
		package.parse_control_file(control_file)
	elif source == "legacy":
		control_file = TEST_DATA / "control"
		package.parse_control_file_legacy(control_file)
	with TempDir() as temp_dir:
		if destination == "new":
			package.generate_control_file(temp_dir / "control.toml")
			data = (temp_dir / "control.toml").read_text(encoding="utf-8")
			# BoolProductProperty must not contain values, multivalue and editable
			assert (
				"[[ProductProperty]]\n"
				'type = "BoolProductProperty"\n'
				'name = "boolprop"\n'
				'description = """this is a bool property"""\n'
				"default = [false]\n"
				"\n"
			) in data
		elif destination == "legacy":
			package.generate_control_file_legacy(temp_dir / "control")
		regenerated_package = OpsiPackage()
		if destination == "new":
			regenerated_package.parse_control_file(temp_dir / "control.toml")
		elif destination == "legacy":
			regenerated_package.parse_control_file_legacy(temp_dir / "control")
	assert package.product == regenerated_package.product
	assert package.package_dependencies == regenerated_package.package_dependencies
	assert package.product_dependencies == regenerated_package.product_dependencies
	assert package.product_properties == regenerated_package.product_properties


def test_control_multiline_description() -> None:
	package = OpsiPackage()
	package.parse_control_file(TEST_DATA / "control.toml")
	package.product.description = "This is a\nmultiline description."
	package.product.advice = "A\n\nmultiline advice."
	with TempDir() as temp_dir:
		package.generate_control_file(temp_dir / "control.toml")
		result = (temp_dir / "control.toml").read_text(encoding="utf-8")
		print(result)
		for string in ('description = """This is a', 'multiline description."""', 'advice = """A', "", 'multiline advice."""'):
			assert string in result.splitlines()


def test_control_toml_keep_formatting() -> None:
	test_file = TEST_DATA / "control-keep-formatting.toml"
	test_file.read_text(encoding="utf-8")
	package = OpsiPackage()
	package.parse_control_file(test_file)
	with TempDir() as temp_dir:
		package.generate_control_file(temp_dir / "control.toml")
		data = (temp_dir / "control.toml").read_text(encoding="utf-8")
		print(data)
		assert data == test_file.read_text(encoding="utf-8")


def test_control_multiline_description_property() -> None:
	package = OpsiPackage()
	package.parse_control_file(TEST_DATA / "control.toml")
	package.product_properties[0].description = "This is a\nmultiline description."
	with TempDir() as temp_dir:
		package.generate_control_file(temp_dir / "control.toml")
		result = (temp_dir / "control.toml").read_text(encoding="utf-8")
		print(result)
		for string in ('description = """This is a', 'multiline description."""'):
			assert string in result.splitlines()


@pytest.mark.parametrize("legacy", (True, False))
def test_broken_control_file(tmp_path: Path, legacy: bool) -> None:
	control_file = tmp_path / ("control" if legacy else "control.toml")
	control_file.write_text("", encoding="utf-8", newline="")

	package = OpsiPackage()
	with pytest.raises(ValueError, match="Section 'Product' not found"):
		if legacy:
			package.parse_control_file_legacy(control_file)
		else:
			package.parse_control_file(control_file)

	control_file.write_text("[Package]\n[Product]\n", encoding="utf-8", newline="")
	with pytest.raises(ValueError, match="Product id is required"):
		if legacy:
			package.parse_control_file_legacy(control_file)
		else:
			package.parse_control_file(control_file)

	if legacy:
		control_file.write_text("[Package]\n[Product]\ntype: localboot\n", encoding="utf-8", newline="")
	else:
		control_file.write_text('[Package]\n[Product]\ntype = "LocalbootProduct"\n', encoding="utf-8", newline="")
	with pytest.raises(ValueError, match="Product id is required"):
		if legacy:
			package.parse_control_file_legacy(control_file)
		else:
			package.parse_control_file(control_file)

	if legacy:
		control_file.write_text("[Product]\ntype: localboot\nid: pid\nversion: 1\n", encoding="utf-8", newline="")
	else:
		control_file.write_text('[Product]\ntype = "LocalbootProduct"\nid = "pid"\nversion = "1"\n', encoding="utf-8", newline="")

	if legacy:
		# In legacy control file, the 'Package' section is not mandatory
		package.parse_control_file_legacy(control_file)
	else:
		with pytest.raises(ValueError, match="Section 'Package' not found"):
			package.parse_control_file(control_file)


@pytest.mark.linux
@pytest.mark.parametrize(
	"product_type, form",
	(
		("localboot", "legacy"),
		("localboot", "new"),
		("netboot", "legacy"),
		("netboot", "new"),
	),
)
def test_load_package(product_type: str, form: str) -> None:
	package = OpsiPackage(TEST_DATA / f"{product_type}_{form}_42.0-1337.opsi")
	print_info(package)
	assert package.product.id == f"{product_type}_{form}"
	assert package.product.name == f"{product_type} {form}"
	assert package.product.description == f"this is a {product_type} {form} test package"
	assert package.product.advice == "use the new one"
	assert package.product.productVersion == "42.0"
	assert package.product.packageVersion == "1337"
	assert not package.product.licenseRequired
	assert package.product.priority == 0
	if isinstance(package.product, NetbootProduct):
		assert package.product.pxeConfigTemplate == "install3264"
	assert len(package.product_properties) == 2
	for prop in package.product_properties:
		if prop.propertyId == "propname":
			assert prop.description == "this is a dummy property"
			assert prop.multiValue is False
			assert prop.editable is True
			assert prop.defaultValues == ["a"]
			assert prop.possibleValues
			assert set(prop.possibleValues) == {"a", "b"}
		elif prop.propertyId == "boolprop":
			assert prop.description == "this is a bool property"
			assert prop.multiValue is False
			assert prop.editable is False
			assert prop.defaultValues == [False]
			assert prop.possibleValues
			assert set(prop.possibleValues) == {True, False}
		else:
			raise ValueError(f"Did not expect propertyId {prop.propertyId}")
	assert len(package.product_dependencies) == 1
	assert package.product_dependencies[0].productAction == "setup"
	assert package.product_dependencies[0].requiredProductId == "hwaudit"
	assert package.product_dependencies[0].requiredAction == "setup"
	assert package.product_dependencies[0].requirementType == "before"
	assert "(42.0-1337) testing; urgency=low" in package.changelog


@pytest.mark.linux
@pytest.mark.parametrize(
	"new_product_id",
	(None, "newproductid"),
)
def test_extract_package_localboot(new_product_id: str | None) -> None:
	with TempDir() as temp_dir:
		test_package = OpsiPackage()
		test_package.extract_package_archive(TEST_DATA / "localboot_legacy_42.0-1337.opsi", temp_dir, new_product_id=new_product_id)
		assert test_package.product.getId() == (new_product_id or "localboot_legacy")
		contents = list(temp_dir.rglob("*"))
		for _file in (
			temp_dir / "OPSI" / "control",
			temp_dir / "OPSI" / "preinst",
			temp_dir / "OPSI" / "postinst",
			temp_dir / "CLIENT_DATA" / "setup.opsiscript",
		):
			assert _file in contents
		result = OpsiPackage()
		result.find_and_parse_control_file(temp_dir / "OPSI")
		assert result.product.getId() == (new_product_id or "localboot_legacy")


@pytest.mark.linux
def test_extract_package_with_signature_file(tmp_path: Path) -> None:
	# Package signing writes OPSI_SIGNATURE.json as the first member of the outer
	# archive. extract_package_archive must skip it instead of treating it as an
	# <OPSI|CLIENT_DATA|SERVER_DATA> archive to extract (it is plain JSON, not a tar/zstd
	# archive, so attempting to extract it would fail).
	signed_archive = tmp_path / "tar_zstd_packaged_signed_42.0-1337.opsi"
	with tarfile.open(TEST_DATA / "tar_zstd_packaged_42.0-1337.opsi", "r") as src, tarfile.open(signed_archive, "w") as dst:
		signature_bytes = json.dumps({"data": {}, "signatures": []}).encode("utf-8")
		signature_info = tarfile.TarInfo(name="OPSI_SIGNATURE.json")
		signature_info.size = len(signature_bytes)
		dst.addfile(signature_info, fileobj=io.BytesIO(signature_bytes))
		for member in src.getmembers():
			fileobj = src.extractfile(member) if member.isfile() else None
			dst.addfile(member, fileobj=fileobj)

	test_package = OpsiPackage()
	test_package.extract_package_archive(signed_archive, tmp_path / "extracted")
	assert test_package.product.id == "localboot_new"
	contents = list((tmp_path / "extracted").rglob("*"))
	for _file in (
		tmp_path / "extracted" / "OPSI" / "control.toml",
		tmp_path / "extracted" / "CLIENT_DATA" / "control.toml",
	):
		assert _file in contents
	assert not (tmp_path / "extracted" / "OPSI_SIGNATURE.json").exists()


@pytest.mark.linux
def test_extract_package_memtest() -> None:
	with TempDir() as temp_dir:
		test_package = OpsiPackage()
		test_package.extract_package_archive(TEST_DATA / "memtest86_cpio_6.20-1.opsi", temp_dir)
		assert test_package.product.getId() == "memtest86"
		contents = sorted(temp_dir.rglob("*"))
		assert contents == [
			Path(temp_dir) / "CLIENT_DATA",
			Path(temp_dir) / "CLIENT_DATA/setup.py",
			Path(temp_dir) / "OPSI",
			Path(temp_dir) / "OPSI/control",
			Path(temp_dir) / "OPSI/postinst",
			Path(temp_dir) / "OPSI/preinst",
			Path(temp_dir) / "SERVER_DATA",
			Path(temp_dir) / "SERVER_DATA/tmp",
			Path(temp_dir) / "SERVER_DATA/tmp/memtest",
			Path(temp_dir) / "SERVER_DATA/tmp/memtest/cfg",
			Path(temp_dir) / "SERVER_DATA/tmp/memtest/cfg/memtest86",
			Path(temp_dir) / "SERVER_DATA/tmp/memtest/cfg/memtest86.efi",
			Path(temp_dir) / "SERVER_DATA/tmp/memtest/cfg/memtest86.v43",
			Path(temp_dir) / "SERVER_DATA/tmp/memtest/memtest64.bin",
			Path(temp_dir) / "SERVER_DATA/tmp/memtest/memtest64.efi",
		]


class ProgressListener(ArchiveProgressListener):
	def __init__(self) -> None:
		self.percent_completed_vals: list[float] = []

	def progress_changed(self, progress: ArchiveProgress) -> None:
		# print(f"{progress.completed}/{progress.total}: {progress.percent_completed:0.1f} %")
		self.percent_completed_vals.append(progress.percent_completed)


@pytest.mark.parametrize(
	"compression, create_missing_legacy_control_file, progress",
	(("zstd", True, True), ("bz2", False, False), ("gz", True, True)),
)
def test_create_package(compression: Literal["zstd", "bz2", "gz"], create_missing_legacy_control_file: bool, progress: bool) -> None:
	package = OpsiPackage()
	progress_listener: ProgressListener | None = None
	if progress:
		progress_listener = ProgressListener()

	with TempDir() as temp_dir:
		for _dir in (temp_dir / "OPSI", temp_dir / "CLIENT_DATA", temp_dir / "SERVER_DATA"):
			_dir.mkdir()
		(temp_dir / "CLIENT_DATA" / "client_data").write_text("client_data", encoding="utf-8", newline="")
		(temp_dir / "SERVER_DATA" / "server_data").write_text("server_data", encoding="utf-8", newline="")
		copy(TEST_DATA / "control.toml", temp_dir / "OPSI")
		package_archive = package.create_package_archive(
			temp_dir,
			compression=compression,
			destination=temp_dir,
			progress_listener=progress_listener,
			create_missing_legacy_control_file=create_missing_legacy_control_file,
		)
		with TempDir() as result_dir:
			OpsiPackage().extract_package_archive(package_archive, result_dir)
			print(list(result_dir.glob("**/*")))
			assert (result_dir / "OPSI" / "control.toml").exists()
			assert (result_dir / "CLIENT_DATA" / "client_data").exists()
			assert (result_dir / "SERVER_DATA" / "server_data").exists()
			assert (result_dir / "OPSI" / "control").exists() == create_missing_legacy_control_file

		if progress_listener:
			assert progress_listener.percent_completed_vals[-1] == 100
			for idx, val in enumerate(progress_listener.percent_completed_vals):
				if idx + 1 < len(progress_listener.percent_completed_vals):
					assert val <= progress_listener.percent_completed_vals[idx + 1]


"""
@pytest.mark.parametrize(
	"default_control,default_client_data,custom_control,custom_client_data,custom_only,exception_expected",
	(
		(True, True, True, True, False, None),
		(True, True, True, True, False, None),
		# (True, True, True, None),
		# (False, False, True, None),
	),
)
"""


@settings(report_multiple_bugs=False, deadline=10_000)
@given(
	sampled_from((True, False)),
	sampled_from((True, False)),
	sampled_from((True, False)),
	sampled_from((True, False)),
	sampled_from((True, False)),
)
def test_create_package_custom(
	default_control: bool,
	default_client_data: bool,
	custom_control: bool,
	custom_client_data: bool,
	custom_only: bool,
) -> None:
	package = OpsiPackage()
	control = TEST_DATA / "control.toml"
	with TempDir() as temp_dir:
		print(
			"default_control:",
			default_control,
			"| default_client_data:",
			default_client_data,
			"| custom_control:",
			custom_control,
			"| custom_client_data:",
			custom_client_data,
			"| custom_only:",
			custom_only,
		)
		opsi_dir = temp_dir / "OPSI"
		opsi_dir_custom = temp_dir / "OPSI.custom"
		client_dir = temp_dir / "CLIENT_DATA"
		client_dir_custom = temp_dir / "CLIENT_DATA.custom"

		if default_control:
			opsi_dir.mkdir()
		if default_client_data:
			client_dir.mkdir()
		if custom_control:
			opsi_dir_custom.mkdir()
		if custom_client_data:
			client_dir_custom.mkdir()

		control_data = control.read_text(encoding="utf-8")
		if default_control:
			(opsi_dir / "control.toml").write_text(control_data.replace("priority = 0", "priority = 10"), encoding="utf-8", newline="")
		if custom_control:
			(opsi_dir_custom / "control.toml").write_text(
				control_data.replace("priority = 0", "priority = 20"), encoding="utf-8", newline=""
			)
		if default_client_data:
			(client_dir / "testfile1").write_text("MAIN1", encoding="utf-8", newline="")
			(client_dir / "testfile2").write_text("MAIN2", encoding="utf-8", newline="")
			(client_dir / "testfile3").write_text("MAIN3", encoding="utf-8", newline="")
		if custom_client_data:
			(client_dir_custom / "testfile2").write_text("CUSTOM2", encoding="utf-8", newline="")
			(client_dir_custom / "testfile4").write_text("CUSTOM4", encoding="utf-8", newline="")

		expected_exception_type: type[Exception] | None = None
		expected_exception_match: str | None = None
		if not custom_control and not custom_client_data:
			expected_exception_type = RuntimeError
			expected_exception_match = "No directories matching custom name 'custom' found in"
		elif not default_control and not custom_control:
			expected_exception_type = RuntimeError
			expected_exception_match = "OPSI.custom and OPSI directory not found in"

		with pytest.raises(expected_exception_type, match=expected_exception_match) if expected_exception_type else nullcontext():
			package_archive = package.create_package_archive(temp_dir, destination=temp_dir, custom_name="custom", custom_only=custom_only)
		if expected_exception_type:
			return

		expected_priority = 20 if custom_control else 10
		# Test from_package_archive()
		pkg = OpsiPackage()
		pkg.from_package_archive(package_archive)
		assert pkg.product.priority == expected_priority

		# Test extract_package_archive(custom_separated=False)
		with TempDir() as result_dir:
			pkg = OpsiPackage()
			pkg.extract_package_archive(package_archive, result_dir, custom_separated=False)

			# Check OPSI
			files = [f.name for f in (result_dir / "OPSI").iterdir()]
			assert sorted(files) == ["control", "control.toml"]
			assert f"priority = {expected_priority}" in (result_dir / "OPSI" / "control.toml").read_text(encoding="utf-8")
			assert f"priority: {expected_priority}" in (result_dir / "OPSI" / "control").read_text(encoding="utf-8")

			# Check OPSI.custom
			assert not (result_dir / "OPSI.custom").exists()

			# Check CLIENT_DATA
			if (custom_only and not custom_client_data) or (not default_client_data and not custom_client_data):
				assert not (result_dir / "CLIENT_DATA").exists()
			else:
				files = [f.name for f in (result_dir / "CLIENT_DATA").iterdir()]
				expected_files = {"testfile1", "testfile2", "testfile3"} if default_client_data else set()
				if custom_client_data:
					if custom_only:
						expected_files = {"testfile2", "testfile4"}
					else:
						expected_files.update({"testfile2", "testfile4"})
				assert sorted(files) == sorted(expected_files)

				if custom_client_data:
					assert (result_dir / "CLIENT_DATA" / "testfile2").read_text(encoding="utf-8") == "CUSTOM2"
				elif default_client_data:
					assert (result_dir / "CLIENT_DATA" / "testfile2").read_text(encoding="utf-8") == "MAIN2"

			# Check CLIENT_DATA.custom
			assert not (result_dir / "CLIENT_DATA.custom").exists()

		# Test extract_package_archive(custom_separated=True)
		with TempDir() as result_dir:
			pkg = OpsiPackage()
			pkg.extract_package_archive(package_archive, result_dir, custom_separated=True)

			# Check OPSI
			if default_control and (not custom_only or not custom_control):
				assert "priority = 10" in (result_dir / "OPSI" / "control.toml").read_text(encoding="utf-8")
				if custom_control:
					assert not (result_dir / "OPSI" / "control").exists()
				else:
					assert "priority: 10" in (result_dir / "OPSI" / "control").read_text(encoding="utf-8")
			else:
				assert not (result_dir / "OPSI").exists()

			# Check OPSI.custom
			if custom_control:
				files = [f.name for f in (result_dir / "OPSI.custom").iterdir()]
				assert sorted(files) == ["control", "control.toml"]
				assert "priority = 20" in (result_dir / "OPSI.custom" / "control.toml").read_text(encoding="utf-8")
				assert "priority: 20" in (result_dir / "OPSI.custom" / "control").read_text(encoding="utf-8")
			else:
				assert not (result_dir / "OPSI.custom").exists()

			# Check CLIENT_DATA
			if default_client_data and not custom_only:
				files = [f.name for f in (result_dir / "CLIENT_DATA").iterdir()]
				assert sorted(files) == ["testfile1", "testfile2", "testfile3"]
				assert (result_dir / "CLIENT_DATA" / "testfile2").read_text(encoding="utf-8") == "MAIN2"
			else:
				assert not (result_dir / "CLIENT_DATA").exists()

			# Check CLIENT_DATA.custom
			if custom_client_data:
				files = [f.name for f in (result_dir / "CLIENT_DATA.custom").iterdir()]
				assert sorted(files) == ["testfile2", "testfile4"]
				assert (result_dir / "CLIENT_DATA.custom" / "testfile2").read_text(encoding="utf-8") == "CUSTOM2"
			else:
				assert not (result_dir / "CLIENT_DATA.custom").exists()


def test_create_package_empty() -> None:
	package = OpsiPackage()
	test_data = TEST_DATA / "control.toml"
	with TempDir() as temp_dir:
		(temp_dir / "OPSI").mkdir()
		(temp_dir / "CLIENT_DATA").mkdir()
		copy(test_data, temp_dir / "OPSI")
		# print(list(temp_dir.rglob("*")))
		# print(list(temp_dir.rglob("control*")))
		package_archive = package.create_package_archive(temp_dir, destination=temp_dir)
		assert package_archive.exists()
		with TempDir() as result_dir:
			OpsiPackage().extract_package_archive(package_archive, result_dir)
			result_contents = [_dir.relative_to(result_dir) for _dir in result_dir.rglob("*")]
			assert (temp_dir / "OPSI").relative_to(temp_dir) in result_contents


NETBOOT_CONTROL = """
[Package]
version = "1"

[Product]
type = "NetbootProduct"
id = "netboot_boot"
name = "netboot boot"
version = "1.0"
pxeConfigTemplate = "install3264"
"""


@pytest.mark.parametrize("compression", ("zstd", "gz"))
def test_create_package_boot(compression: Literal["zstd", "gz"]) -> None:
	control = NETBOOT_CONTROL
	with TempDir() as temp_dir:
		for _dir in (temp_dir / "OPSI", temp_dir / "CLIENT_DATA", temp_dir / "BOOT"):
			_dir.mkdir()
		(temp_dir / "OPSI" / "control.toml").write_text(control, encoding="utf-8", newline="")
		(temp_dir / "CLIENT_DATA" / "client_data").write_text("client_data", encoding="utf-8", newline="")
		(temp_dir / "BOOT" / "kernel.x64").write_text("kernel", encoding="utf-8", newline="")
		package = OpsiPackage()
		package_archive = package.create_package_archive(temp_dir, compression=compression, destination=temp_dir)
		assert isinstance(package.product, NetbootProduct)
		with TempDir() as result_dir:
			OpsiPackage().extract_package_archive(package_archive, result_dir)
			assert (result_dir / "CLIENT_DATA" / "client_data").exists()
			assert (result_dir / "BOOT" / "kernel.x64").read_text(encoding="utf-8") == "kernel"


def test_create_package_boot_empty() -> None:
	control = (TEST_DATA / "control.toml").read_text(encoding="utf-8")
	with TempDir() as temp_dir:
		for _dir in (temp_dir / "OPSI", temp_dir / "BOOT"):
			_dir.mkdir()
		(temp_dir / "OPSI" / "control.toml").write_text(control, encoding="utf-8", newline="")
		package_archive = OpsiPackage().create_package_archive(temp_dir, destination=temp_dir)
		with TempDir() as result_dir:
			OpsiPackage().extract_package_archive(package_archive, result_dir)
			assert not (result_dir / "BOOT").exists()


def test_create_package_boot_localboot_not_allowed() -> None:
	with TempDir() as temp_dir:
		for _dir in (temp_dir / "OPSI", temp_dir / "BOOT"):
			_dir.mkdir()
		copy(TEST_DATA / "control.toml", temp_dir / "OPSI")
		(temp_dir / "BOOT" / "kernel.x64").write_text("kernel", encoding="utf-8", newline="")
		with pytest.raises(ValueError, match="only allowed for netboot products"):
			OpsiPackage().create_package_archive(temp_dir, destination=temp_dir)


def test_create_package_boot_custom_only() -> None:
	control = NETBOOT_CONTROL
	with TempDir() as temp_dir:
		for _dir in (temp_dir / "OPSI", temp_dir / "BOOT", temp_dir / "CLIENT_DATA.custom"):
			_dir.mkdir()
		(temp_dir / "OPSI" / "control.toml").write_text(control, encoding="utf-8", newline="")
		(temp_dir / "BOOT" / "kernel.x64").write_text("kernel", encoding="utf-8", newline="")
		(temp_dir / "CLIENT_DATA.custom" / "file").write_text("custom", encoding="utf-8", newline="")
		for custom_only in (False, True):
			package_archive = OpsiPackage().create_package_archive(
				temp_dir, destination=temp_dir, custom_name="custom", custom_only=custom_only
			)
			with TempDir() as result_dir:
				OpsiPackage().extract_package_archive(package_archive, result_dir)
				assert (result_dir / "BOOT" / "kernel.x64").exists() != custom_only


@pytest.mark.linux
@pytest.mark.parametrize(
	"dereference",
	(False, True),
)
def test_create_package_link_handing(dereference: bool) -> None:
	package = OpsiPackage()
	test_data = TEST_DATA / "control.toml"
	with TempDir() as temp_dir:
		for _dir in (temp_dir / "OPSI", temp_dir / "CLIENT_DATA", temp_dir / "SERVER_DATA"):
			_dir.mkdir()
			copy(test_data, _dir)
		symlink(temp_dir / "CLIENT_DATA" / "control.toml", temp_dir / "CLIENT_DATA" / "control.link")
		symlink(Path("/etc/hostname"), temp_dir / "CLIENT_DATA" / "link_pointing_outside")
		package_archive = package.create_package_archive(temp_dir, destination=temp_dir, dereference=dereference)
		with TempDir() as result_dir:
			OpsiPackage().extract_package_archive(package_archive, result_dir)
			if dereference:
				assert not (result_dir / "CLIENT_DATA" / "control.link").is_symlink()
				assert not (result_dir / "CLIENT_DATA" / "link_pointing_outside").is_symlink()
			else:
				assert (result_dir / "CLIENT_DATA" / "control.link").is_symlink()
				assert (result_dir / "CLIENT_DATA" / "link_pointing_outside").is_symlink()


@pytest.mark.parametrize("links_as_links", (False, True))
def test_package_content_file(tmp_path: Path, links_as_links: bool) -> None:
	package_dir = tmp_path / "testpackage"
	package_dir.mkdir()
	sub_dir = package_dir / "testdir"
	sub_dir.mkdir()
	out_of_package_dir = tmp_path / "out_of_package/subdir"
	out_of_package_dir.mkdir(parents=True)
	test_file1 = package_dir / "testfile-with-special-chars-%@äö'.bin"
	test_file1.write_bytes(b"testfile1")
	test_file2 = sub_dir / "testfile 2.bin"
	test_file2.write_bytes(b"testfile2")
	dir_link1 = package_dir / "dir_link1"
	dir_link1.symlink_to(sub_dir, target_is_directory=True)
	dir_link2 = package_dir / "dir_link2"
	dir_link2.symlink_to(out_of_package_dir, target_is_directory=True)
	dir_link3 = package_dir / "dir_link3"
	dir_link3.symlink_to(tmp_path / "not_existing_dir", target_is_directory=True)
	file_link1 = package_dir / "file_link1.bin"
	file_link1.symlink_to(test_file2)
	file_link2 = package_dir / "file_link2.bin"
	file_link2.symlink_to(test_file2)
	copy(TEST_DATA / "control.toml", package_dir / "control.toml")

	content_file = create_package_content_file(package_dir, links_as_links=links_as_links)
	result = content_file.read_text(encoding="utf-8")

	if links_as_links:
		assert result == (
			"d 'testdir' 0\n"
			"f 'control.toml' 1514 7f96aebe3ebbaf189970f9426cc331a6\n"
			"f 'testdir/testfile 2.bin' 9 e795abeef2c38de2b064be9f6364ceae\n"
			"f 'testfile-with-special-chars-%@äö\\'.bin' 9 818959a8b06ccb5667ff3d72c1284fcc\n"
			"l 'dir_link1' 0 'testdir'\n"
			"l 'dir_link2' 0 '/out_of_package/subdir'\n"
			"l 'dir_link3' 0 '/not_existing_dir'\n"
			"l 'file_link1.bin' 0 'testdir/testfile 2.bin'\n"
			"l 'file_link2.bin' 0 'testdir/testfile 2.bin'\n"
		)
		entries: list[PackageContentFileEntry] = parse_package_content_file(content_file)
		assert len(entries) == 9
		assert entries[0] == PackageContentFileEntry(
			type=PackageContentFileEntryType.DIRECTORY, filename="testdir", size=0, target=None, md5sum=None
		)
		assert entries[1] == PackageContentFileEntry(
			type=PackageContentFileEntryType.FILE,
			filename="control.toml",
			size=1514,
			target=None,
			md5sum="7f96aebe3ebbaf189970f9426cc331a6",
		)
		assert entries[2] == PackageContentFileEntry(
			type=PackageContentFileEntryType.FILE,
			filename="testdir/testfile 2.bin",
			size=9,
			target=None,
			md5sum="e795abeef2c38de2b064be9f6364ceae",
		)
		assert entries[3] == PackageContentFileEntry(
			type=PackageContentFileEntryType.FILE,
			filename="testfile-with-special-chars-%@äö'.bin",
			size=9,
			target=None,
			md5sum="818959a8b06ccb5667ff3d72c1284fcc",
		)
		assert entries[4] == PackageContentFileEntry(
			type=PackageContentFileEntryType.SYMLINK, filename="dir_link1", size=0, target="testdir", md5sum=None
		)
		assert entries[5] == PackageContentFileEntry(
			type=PackageContentFileEntryType.SYMLINK, filename="dir_link2", size=0, target="/out_of_package/subdir", md5sum=None
		)
		assert entries[6] == PackageContentFileEntry(
			type=PackageContentFileEntryType.SYMLINK, filename="dir_link3", size=0, target="/not_existing_dir", md5sum=None
		)
		assert entries[7] == PackageContentFileEntry(
			type=PackageContentFileEntryType.SYMLINK, filename="file_link1.bin", size=0, target="testdir/testfile 2.bin", md5sum=None
		)
		assert entries[8] == PackageContentFileEntry(
			type=PackageContentFileEntryType.SYMLINK, filename="file_link2.bin", size=0, target="testdir/testfile 2.bin", md5sum=None
		)
	else:
		assert result == (
			"d 'dir_link1' 0\n"
			"d 'dir_link2' 0\n"
			"d 'testdir' 0\n"
			"f 'control.toml' 1514 7f96aebe3ebbaf189970f9426cc331a6\n"
			"f 'dir_link1/testfile 2.bin' 9 e795abeef2c38de2b064be9f6364ceae\n"
			"f 'file_link1.bin' 9 e795abeef2c38de2b064be9f6364ceae\n"
			"f 'file_link2.bin' 9 e795abeef2c38de2b064be9f6364ceae\n"
			"f 'testdir/testfile 2.bin' 9 e795abeef2c38de2b064be9f6364ceae\n"
			"f 'testfile-with-special-chars-%@äö\\'.bin' 9 818959a8b06ccb5667ff3d72c1284fcc\n"
		)
		entries: list[PackageContentFileEntry] = parse_package_content_file(content_file)
		assert len(entries) == 9
		assert entries[0] == PackageContentFileEntry(
			type=PackageContentFileEntryType.DIRECTORY, filename="dir_link1", size=0, target=None, md5sum=None
		)
		assert entries[1] == PackageContentFileEntry(
			type=PackageContentFileEntryType.DIRECTORY, filename="dir_link2", size=0, target=None, md5sum=None
		)
		assert entries[2] == PackageContentFileEntry(
			type=PackageContentFileEntryType.DIRECTORY, filename="testdir", size=0, target=None, md5sum=None
		)
		assert entries[3] == PackageContentFileEntry(
			type=PackageContentFileEntryType.FILE,
			filename="control.toml",
			size=1514,
			target=None,
			md5sum="7f96aebe3ebbaf189970f9426cc331a6",
		)
		assert entries[4] == PackageContentFileEntry(
			type=PackageContentFileEntryType.FILE,
			filename="dir_link1/testfile 2.bin",
			size=9,
			target=None,
			md5sum="e795abeef2c38de2b064be9f6364ceae",
		)
		assert entries[5] == PackageContentFileEntry(
			type=PackageContentFileEntryType.FILE, filename="file_link1.bin", size=9, target=None, md5sum="e795abeef2c38de2b064be9f6364ceae"
		)
		assert entries[6] == PackageContentFileEntry(
			type=PackageContentFileEntryType.FILE, filename="file_link2.bin", size=9, target=None, md5sum="e795abeef2c38de2b064be9f6364ceae"
		)
		assert entries[7] == PackageContentFileEntry(
			type=PackageContentFileEntryType.FILE,
			filename="testdir/testfile 2.bin",
			size=9,
			target=None,
			md5sum="e795abeef2c38de2b064be9f6364ceae",
		)
		assert entries[8] == PackageContentFileEntry(
			type=PackageContentFileEntryType.FILE,
			filename="testfile-with-special-chars-%@äö'.bin",
			size=9,
			target=None,
			md5sum="818959a8b06ccb5667ff3d72c1284fcc",
		)


def test_parse_package_content_file_skips_unknown_entries_and_unescapes_values(tmp_path: Path) -> None:
	content_file = tmp_path / "package.files"
	content_file.write_text(
		"x 'ignored' 0\nd 'directory\\'' 0\nf 'file\\'name.txt' 42 deadbeef\nl 'link\\'name' 0 'target\\'value'\n",
		encoding="utf-8",
	)

	with log_stream(LOG_WARNING, format="%(message)s") as stream:
		entries = parse_package_content_file(content_file)

	assert entries == [
		PackageContentFileEntry(type=PackageContentFileEntryType.DIRECTORY, filename="directory'", size=0, target=None, md5sum=None),
		PackageContentFileEntry(type=PackageContentFileEntryType.FILE, filename="file'name.txt", size=42, target=None, md5sum="deadbeef"),
		PackageContentFileEntry(type=PackageContentFileEntryType.SYMLINK, filename="link'name", size=0, target="target'value", md5sum=None),
	]
	assert "Unknown entry type 'x'" in stream.getvalue()


def test_parse_package_content_file_uses_selected_hash_algorithm(tmp_path: Path) -> None:
	"""Only the selected algorithm is used when parsing the file digest."""
	content_file = tmp_path / "package.files"
	digest = "af1349b9f5f9a1a6a0404dea36dcc9499bcb25c9adc112b7cc9a93cae41f3262"
	content_file.write_text(f"f 'empty' 0 {digest}\n", encoding="utf-8")

	entries = parse_package_content_file(content_file, hash_algorithm=FileHashAlgorithm.BLAKE3)

	assert entries == [PackageContentFileEntry(type=PackageContentFileEntryType.FILE, filename="empty", blake3sum=digest)]
	content_file.write_text("f 'empty' 0 d41d8cd98f00b204e9800998ecf8427e\n", encoding="utf-8")
	with pytest.raises(ValueError, match="Invalid BLAKE3 digest.*empty"):
		parse_package_content_file(content_file, hash_algorithm=FileHashAlgorithm.BLAKE3)


@pytest.mark.parametrize(
	("prefix", "digest"),
	[
		pytest.param("", "d41d8cd98f00b204e9800998ecf8427e", id="md5"),
		pytest.param("f 'valid' 0 " + "a" * 64 + "\n", "d41d8cd98f00b204e9800998ecf8427e", id="mixed"),
		pytest.param("", "a" * 63, id="short"),
		pytest.param("", "a" * 65, id="long"),
		pytest.param("", "a" * 63 + "g", id="non-hex"),
		pytest.param("", "a" * 63 + "F", id="uppercase"),
		pytest.param("", "", id="missing"),
	],
)
def test_parse_package_content_file_blake3_rejects_invalid_digests(tmp_path: Path, prefix: str, digest: str) -> None:
	"""An invalid digest rejects the whole manifest, even after a valid entry."""
	content_file = tmp_path / "package.files"
	content_file.write_text(f"{prefix}f 'invalid' 0 {digest}\n", encoding="utf-8")

	with pytest.raises(ValueError, match="Invalid BLAKE3 digest.*invalid"):
		parse_package_content_file(content_file, hash_algorithm=FileHashAlgorithm.BLAKE3)


@pytest.mark.parametrize(
	("content", "reason"),
	[
		pytest.param("f '../outside' 3 {digest}", "Invalid path", id="parent"),
		pytest.param("f 'dir/../../outside' 3 {digest}", "Invalid path", id="nested-parent"),
		pytest.param("f '/absolute' 3 {digest}", "Invalid path", id="absolute"),
		pytest.param("f './file' 3 {digest}", "Invalid path", id="dot"),
		pytest.param("f 'dir//file' 3 {digest}", "Invalid path", id="empty-component"),
		pytest.param("d 'dir/' 0", "Invalid path", id="trailing-separator"),
		pytest.param("f '' 3 {digest}", "Invalid path", id="empty"),
		pytest.param("l 'alias' 0 'image'", "Entry type 'l' is not allowed", id="symlink"),
		pytest.param("x 'unknown' 3 {digest}", "Entry type 'x' is not allowed", id="unknown-type"),
		pytest.param("file 'file' 3 {digest}", "Entry type 'file' is not allowed", id="long-type-name"),
		pytest.param("f 'file' -3 {digest}", "Invalid size", id="negative-size"),
		pytest.param("f 'file' +3 {digest}", "Invalid size", id="signed-size"),
		pytest.param("f 'file' 1_0 {digest}", "Invalid size", id="underscore-size"),
		pytest.param("f 'file' 3 {digest}\nf 'file' 3 {digest}", "Duplicate path", id="duplicate"),
		pytest.param("d 'dir' 0 extra", "Invalid directory entry", id="directory-with-extra-content"),
	],
)
def test_parse_package_content_file_blake3_rejects_entries_the_writer_never_emits(tmp_path: Path, content: str, reason: str) -> None:
	"""A BLAKE3 list is rejected as a whole if an entry leaves the format of the BLAKE3 writer."""
	content_file = tmp_path / "package.files"
	content_file.write_text(content.format(digest="a" * 64) + "\n", encoding="utf-8")

	with pytest.raises(ValueError, match=reason):
		parse_package_content_file(content_file, hash_algorithm=FileHashAlgorithm.BLAKE3)


def test_parse_package_content_file_md5_keeps_accepting_legacy_entries(tmp_path: Path) -> None:
	"""The default reader still accepts entries that only the BLAKE3 reader rejects."""
	content_file = tmp_path / "package.files"
	md5 = "d41d8cd98f00b204e9800998ecf8427e"
	content_file.write_text(f"f '../outside' 0 {md5}\nf '../outside' 0 {md5}\nl 'alias' 0 '/absolute'\n", encoding="utf-8")

	entries = parse_package_content_file(content_file)

	assert [(entry.type, entry.filename) for entry in entries] == [
		(PackageContentFileEntryType.FILE, "../outside"),
		(PackageContentFileEntryType.FILE, "../outside"),
		(PackageContentFileEntryType.SYMLINK, "alias"),
	]


def test_create_package_content_file_uses_selected_hash_algorithm(tmp_path: Path) -> None:
	"""An explicit BLAKE3 selection changes the digest on disk."""
	(tmp_path / "empty").touch()

	content_file = create_package_content_file(tmp_path, hash_algorithm=FileHashAlgorithm.BLAKE3)

	assert content_file.read_text(encoding="utf-8") == ("f 'empty' 0 af1349b9f5f9a1a6a0404dea36dcc9499bcb25c9adc112b7cc9a93cae41f3262\n")


@pytest.mark.parametrize("operation", ("listing", "hashing"))
def test_create_package_content_file_blake3_fails_without_writing_partial_list(tmp_path: Path, operation: str) -> None:
	"""An error while preparing a BLAKE3 list must abort generation."""
	(tmp_path / "bootfile").touch()
	target = "os.scandir" if operation == "listing" else "opsi.opsi.package._associated_files.hash_file"

	with patch(target, side_effect=PermissionError(f"{operation} denied")), pytest.raises(RuntimeError, match=f"{operation} denied"):
		create_package_content_file(tmp_path, hash_algorithm=FileHashAlgorithm.BLAKE3)

	assert not (tmp_path / f"{tmp_path.name}.files").exists()


def test_package_content_file_blake3_round_trip_preserves_headerless_format(tmp_path: Path) -> None:
	"""BLAKE3 lists retain the existing path, quoting, and ordering rules."""
	boot_dir = tmp_path / "example-netboot"
	boot_dir.mkdir()
	(boot_dir / "z empty").touch()
	(boot_dir / "assets").mkdir()
	(boot_dir / "assets" / "a'file").write_bytes(b"abc")
	manifest = boot_dir / "example-netboot.files"
	manifest.write_bytes(b"old manifest")
	abc_digest = "6437b3ac38465133ffb63b75273a8db548c558465d79db03fd359c6cd5bd9d85"
	empty_digest = "af1349b9f5f9a1a6a0404dea36dcc9499bcb25c9adc112b7cc9a93cae41f3262"

	result = create_package_content_file(boot_dir, hash_algorithm=FileHashAlgorithm.BLAKE3)
	entries = parse_package_content_file(result, hash_algorithm=FileHashAlgorithm.BLAKE3)

	assert result == manifest
	assert result.read_bytes() == (f"d 'assets' 0\nf 'assets/a\\'file' 3 {abc_digest}\nf 'z empty' 0 {empty_digest}\n".encode())
	assert entries == [
		PackageContentFileEntry(type=PackageContentFileEntryType.DIRECTORY, filename="assets"),
		PackageContentFileEntry(type=PackageContentFileEntryType.FILE, filename="assets/a'file", size=3, blake3sum=abc_digest),
		PackageContentFileEntry(type=PackageContentFileEntryType.FILE, filename="z empty", blake3sum=empty_digest),
	]


@pytest.mark.posix
@pytest.mark.parametrize("links_as_links", (False, True))
def test_create_package_content_file_blake3_lists_internal_aliases_as_files(tmp_path: Path, links_as_links: bool) -> None:
	"""An alias and a chain of aliases use the resolved file's size and digest."""
	assets = tmp_path / "assets"
	assets.mkdir()
	(assets / "image").write_bytes(b"abc")
	(assets / "alias").symlink_to("image")
	(tmp_path / "boot-alias").symlink_to("assets/../assets/alias")
	digest = "6437b3ac38465133ffb63b75273a8db548c558465d79db03fd359c6cd5bd9d85"

	manifest = create_package_content_file(tmp_path, hash_algorithm=FileHashAlgorithm.BLAKE3, links_as_links=links_as_links)
	entries = parse_package_content_file(manifest, hash_algorithm=FileHashAlgorithm.BLAKE3)

	assert entries == [
		PackageContentFileEntry(type=PackageContentFileEntryType.DIRECTORY, filename="assets"),
		PackageContentFileEntry(type=PackageContentFileEntryType.FILE, filename="assets/alias", size=3, blake3sum=digest),
		PackageContentFileEntry(type=PackageContentFileEntryType.FILE, filename="assets/image", size=3, blake3sum=digest),
		PackageContentFileEntry(type=PackageContentFileEntryType.FILE, filename="boot-alias", size=3, blake3sum=digest),
	]


@pytest.mark.posix
@pytest.mark.parametrize(
	("target", "reason"),
	[
		pytest.param(None, "absolute", id="absolute-even-inside-tree"),
		pytest.param("../outside", "leaves the Boot product tree", id="external"),
		pytest.param("../boot/image", "leaves the Boot product tree", id="leaves-and-reenters"),
		pytest.param("missing", "Broken symlink target", id="broken"),
		pytest.param("missing/../image", "Broken symlink target", id="missing-intermediate-component"),
		pytest.param("image/", "Broken symlink target", id="file-with-trailing-separator"),
		pytest.param("alias/child", "Cyclic symlink", id="cycle"),
		pytest.param("assets", "target is a directory", id="directory"),
	],
)
def test_create_package_content_file_blake3_rejects_unsafe_aliases(tmp_path: Path, target: str | None, reason: str) -> None:
	"""An invalid alias identifies the offending path and prevents manifest generation."""
	boot_dir = tmp_path / "boot"
	boot_dir.mkdir()
	(boot_dir / "assets").mkdir()
	(boot_dir / "image").touch()
	(tmp_path / "outside").touch()
	alias = boot_dir / "alias"
	alias.symlink_to(target if target is not None else boot_dir / "image")

	with pytest.raises(RuntimeError, match=reason) as error:
		create_package_content_file(boot_dir, hash_algorithm=FileHashAlgorithm.BLAKE3)

	assert f"Failed to list '{alias}'" in str(error.value)
	assert not (boot_dir / "boot.files").exists()


@pytest.mark.posix
@pytest.mark.parametrize(("links", "accepted"), [(40, True), (41, False)])
def test_create_package_content_file_blake3_limits_alias_expansion(tmp_path: Path, links: int, accepted: bool) -> None:
	"""Resolving one alias may expand at most 40 links."""
	(tmp_path / "image").write_bytes(b"abc")
	for index in range(links):
		(tmp_path / f"link{index}").symlink_to(f"link{index + 1}" if index + 1 < links else "image")

	with nullcontext() if accepted else pytest.raises(RuntimeError, match="Too many levels of symbolic links"):
		create_package_content_file(tmp_path, hash_algorithm=FileHashAlgorithm.BLAKE3)

	assert (tmp_path / f"{tmp_path.name}.files").exists() == accepted


@pytest.mark.posix
@pytest.mark.parametrize("name", ["back\\", "new\nline", "carriage\rreturn", "dir\\/file"])
def test_create_package_content_file_blake3_rejects_unrepresentable_paths(tmp_path: Path, name: str) -> None:
	"""A path the list syntax cannot represent aborts generation instead of producing an unreadable list."""
	path = tmp_path / name
	path.parent.mkdir(exist_ok=True)
	path.touch()

	with pytest.raises(RuntimeError, match="cannot be represented"):
		create_package_content_file(tmp_path, hash_algorithm=FileHashAlgorithm.BLAKE3)

	assert not (tmp_path / f"{tmp_path.name}.files").exists()


@pytest.mark.posix
def test_create_package_content_file_blake3_hashes_alias_target_once(tmp_path: Path) -> None:
	"""Aliases reuse the size and digest of their target within one run."""
	(tmp_path / "image").write_bytes(b"abc")
	(tmp_path / "alias1").symlink_to("image")
	(tmp_path / "alias2").symlink_to("alias1")
	digest = "6437b3ac38465133ffb63b75273a8db548c558465d79db03fd359c6cd5bd9d85"

	with patch("opsi.opsi.package._associated_files.hash_file", wraps=hash_file) as hash_mock:
		manifest = create_package_content_file(tmp_path, hash_algorithm=FileHashAlgorithm.BLAKE3)

	assert hash_mock.call_count == 1
	entries = parse_package_content_file(manifest, hash_algorithm=FileHashAlgorithm.BLAKE3)
	assert [(entry.size, entry.blake3sum) for entry in entries] == [(3, digest)] * 3


def test_create_package_content_file_md5_skips_file_on_hash_error(tmp_path: Path) -> None:
	"""The default writer still warns and lists the remaining files after a hash error."""
	(tmp_path / "good").touch()
	bad = tmp_path / "bad"
	bad.touch()

	def hash_or_fail(path: Path, algorithm: FileHashAlgorithm) -> str:
		"""Simulate a hash failure for one file only."""
		if path == bad:
			raise PermissionError("hash denied")
		return hash_file(path, algorithm)

	with (
		patch("opsi.opsi.package._associated_files.hash_file", side_effect=hash_or_fail),
		log_stream(LOG_WARNING, format="%(message)s") as stream,
	):
		result = create_package_content_file(tmp_path)

	assert "hash denied" in stream.getvalue()
	assert result.read_bytes() == b"f 'good' 0 d41d8cd98f00b204e9800998ecf8427e\n"


@pytest.mark.parametrize(
	"progress",
	(True, False),
)
def test_create_package_md5_file(progress: bool) -> None:
	progress_callbacks = []

	def progress_callback(position: int, total: int) -> None:
		nonlocal progress_callbacks
		progress_callbacks.append((position, total))

	with TempDir() as temp_dir:
		result = temp_dir / "localboot_new_42.0-1337.opsi.md5"
		create_package_md5_file(
			TEST_DATA / "localboot_new_42.0-1337.opsi", filename=result, progress_callback=progress_callback if progress else None
		)
		assert result.read_text(encoding="utf-8") == "d99057288026298443f4b9ce8b490d7e"

	if progress:
		assert progress_callbacks == [(0, 2048), (2048, 2048)]


@pytest.mark.linux
@pytest.mark.parametrize(
	"progress",
	(True, False),
)
def test_create_package_zsync_file(progress: bool) -> None:
	progress_callbacks = []

	def progress_callback(position: int, total: int) -> None:
		nonlocal progress_callbacks
		progress_callbacks.append((position, total))

	with TempDir() as temp_dir:
		zsync_file = temp_dir / "localboot_new_42.0-1337.opsi.zsync"
		create_package_zsync_file(
			TEST_DATA / "localboot_new_42.0-1337.opsi", filename=zsync_file, progress_callback=progress_callback if progress else None
		)
		result = zsync_file.read_bytes()
		for entry in (
			b"zsync: 0.6.2",
			b"Filename: localboot_new_42.0-1337.opsi",
			b"Blocksize: 2048",
			b"Length: 2048",
			b"Hash-Lengths: 1,2,4",
			b"URL: localboot_new_42.0-1337.opsi",
			b"SHA-1: 6faa32a67e5aead76f736013299ddf8de9a016db",
			b"\x84\xae\x8c/\xb2\x99",
		):
			assert entry in result

	if progress:
		assert progress_callbacks == [(0, 1), (1, 1)]


def test_extract_package_tar_zstd() -> None:
	with TempDir() as temp_dir:
		OpsiPackage().extract_package_archive(TEST_DATA / "tar_zstd_packaged_42.0-1337.opsi", temp_dir)
		contents = list(temp_dir.rglob("*"))
		print(contents)
		for _file in (
			temp_dir / "OPSI" / "control.toml",
			temp_dir / "CLIENT_DATA" / "control.toml",
		):
			assert _file in contents
			result = OpsiPackage()
			result.find_and_parse_control_file(temp_dir / "OPSI")
			assert result.product.id == "localboot_new"


def test_load_package_tar_zstd() -> None:
	package = OpsiPackage(TEST_DATA / "tar_zstd_packaged_42.0-1337.opsi")
	print_info(package)
	assert package.product.id == "localboot_new"


@pytest.mark.parametrize(
	"dep_args, result_dict",
	(
		(
			[
				"testid",
				"1.0",
				"1",
				[
					{
						"action": "once",
						"requiredProduct": "otherid",
						"requiredAction": "always",
					}
				],
			],
			{
				"type": "ProductDependency",
				"packageVersion": "1",
				"productAction": "once",
				"productId": "testid",
				"productVersion": "1.0",
				"requiredProductId": "otherid",
				"requiredProductVersion": None,
				"requiredPackageVersion": None,
				"requiredAction": "always",
				"requiredInstallationStatus": None,
				"requirementType": None,
			},
		),
		(
			[
				"testid",
				"1.0",
				"1",
				[
					{
						"action": "setup",
						"requiredProduct": "otherid",
						"requiredProductVersion": "1.0",
						"requiredPackageVersion": "1",
						"requiredStatus": "installed",
						"requirementType": "before",
					}
				],
			],
			{
				"type": "ProductDependency",
				"packageVersion": "1",
				"productVersion": "1.0",
				"productAction": "setup",
				"productId": "testid",
				"requiredProductId": "otherid",
				"requiredProductVersion": "1.0",
				"requiredPackageVersion": "1",
				"requiredAction": None,
				"requiredInstallationStatus": "installed",
				"requirementType": "before",
			},
		),
	),
)
def test_create_product_dependencies(dep_args: list[str | list[dict[str, str]]], result_dict: dict[str, str | None]) -> None:
	result = create_product_dependencies(*dep_args)  # type: ignore
	assert result[0].to_hash() == result_dict


def test_create_product_dependencies_raises_for_self_dependency() -> None:
	with pytest.raises(ValueError, match="can not define a dependency to itself"):
		create_product_dependencies(
			"testid",
			"1.0",
			"1",
			[
				{
					"action": "setup",
					"requiredProduct": "testid",
					"requiredAction": "setup",
				}
			],
		)


@pytest.mark.parametrize(
	"json_string, package_dependencies",
	(
		(
			'[{"package": "mshotfix", "version": "202301-1", "condition": ">="}]',
			[PackageDependency(package="mshotfix", version="202301-1", condition=">=")],
		),
		(
			'[{"package": "mshotfix", "version": "202301-1"}]',
			[PackageDependency(package="mshotfix", version="202301-1", condition="=")],
		),
		(
			'[{"package": "mshotfix", "condition": ">="}]',
			[PackageDependency(package="mshotfix")],
		),
		(
			'[{"package": "mshotfix"}]',
			[PackageDependency(package="mshotfix")],
		),
		(
			'{"package": "mshotfix"}',  # no list brackets
			[PackageDependency(package="mshotfix")],
		),
		(
			'[{"package": "mshotfix", "version": null, "condition": null}]',
			[PackageDependency(package="mshotfix")],
		),
		(
			'[{"package": "mshotfix"}, {"package": "hwaudit"}]',
			[PackageDependency(package="mshotfix"), PackageDependency(package="hwaudit")],
		),
	),
)
def test_set_package_dependencies_from_json(json_string: str, package_dependencies: list[PackageDependency]) -> None:
	package = OpsiPackage()
	package.set_package_dependencies_from_json(json_string)
	assert package.package_dependencies == package_dependencies


@pytest.mark.parametrize(
	"package_dependencies, json_string",
	(
		(
			[PackageDependency(package="mshotfix", version="202301-1", condition=">=")],
			'[{"package": "mshotfix", "version": "202301-1", "condition": ">="}]',
		),
		(
			[PackageDependency(package="mshotfix")],
			'[{"package": "mshotfix", "version": null, "condition": null}]',
		),
		(
			[PackageDependency(package="mshotfix"), PackageDependency(package="hwaudit")],
			'[{"package": "mshotfix", "version": null, "condition": null}, {"package": "hwaudit", "version": null, "condition": null}]',
		),
	),
)
def test_get_package_dependencies_as_json(package_dependencies: list[PackageDependency], json_string: str) -> None:
	package = OpsiPackage()
	package.package_dependencies = package_dependencies
	assert package.get_package_dependencies_as_json() == json_string


def test_package_data_from_archive() -> None:
	result = package_data_from_archive(TEST_DATA / "package_id-with_underscore-and-dash_42.0-1337.1.opsi")
	assert result["id"] == "package_id-with_underscore-and-dash"
	assert result["productVersion"] == "42.0"
	assert result["packageVersion"] == "1337.1"
	result = package_data_from_archive(TEST_DATA / "package_id-with_underscore-and-dash_42.0-1337.1.opsi")
	assert result["id"] == "package_id-with_underscore-and-dash"
	assert result["productVersion"] == "42.0"
	assert result["packageVersion"] == "1337.1"


@pytest.mark.linux
def test_build_signature_data(tmp_path: Path) -> None:
	archive = tmp_path / "tar_zstd_packaged_42.0-1337.opsi"
	copy(TEST_DATA / "tar_zstd_packaged_42.0-1337.opsi", archive)
	package = OpsiPackage(archive)

	signature_data = build_package_signature_data(package.product, archive)

	assert signature_data.schema_version == 1
	assert signature_data.type == "opsi-package"
	assert signature_data.package == {
		"product_id": "localboot_new",
		"product_version": "42.0",
		"package_version": "1337",
	}
	# creation_date must be a parseable UTC timestamp in the documented wire format
	time.strptime(signature_data.creation_date, "%Y-%m-%dT%H:%M:%SZ")

	with tarfile.open(archive, "r:") as tar:
		file_members = [m for m in tar.getmembers() if m.isfile()]
	assert {e.name for e in signature_data.archives} == {m.name for m in file_members}
	assert all(e.hash_algorithm == PACKAGE_ARCHIVE_HASH_ALGORITHM_NAME for e in signature_data.archives)

	# Independently re-hash every member and compare against what build_signature_data produced
	with tarfile.open(archive, "r:") as tar:
		for member in file_members:
			extracted = tmp_path / "extracted_member"
			fileobj = tar.extractfile(member)
			assert fileobj is not None
			extracted.write_bytes(fileobj.read())
			expected_hash = hash_file(extracted, FileHashAlgorithm.BLAKE3)
			entry = next(e for e in signature_data.archives if e.name == member.name)
			assert entry.hash == expected_hash
			assert entry.size == member.size


@pytest.mark.linux
def test_build_signature_data_excludes_existing_signature_file(tmp_path: Path) -> None:
	# Re-signing an already-signed package must not hash the old OPSI_SIGNATURE.json
	# as if it were a protected top-level archive.
	signed_archive = tmp_path / "tar_zstd_packaged_signed_42.0-1337.opsi"
	with (
		tarfile.open(TEST_DATA / "tar_zstd_packaged_42.0-1337.opsi", "r") as src,
		tarfile.open(signed_archive, "w") as dst,
	):
		old_signature_bytes = json.dumps({"data": {}, "signatures": []}).encode("utf-8")
		old_signature_info = tarfile.TarInfo(name=OPSI_SIGNATURE_FILENAME)
		old_signature_info.size = len(old_signature_bytes)
		dst.addfile(old_signature_info, fileobj=io.BytesIO(old_signature_bytes))
		for member in src.getmembers():
			fileobj = src.extractfile(member) if member.isfile() else None
			dst.addfile(member, fileobj=fileobj)

	package = OpsiPackage(TEST_DATA / "tar_zstd_packaged_42.0-1337.opsi")
	signature_data = build_package_signature_data(package.product, signed_archive)

	assert OPSI_SIGNATURE_FILENAME not in {e.name for e in signature_data.archives}


@pytest.mark.linux
def test_sign_package_archive(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = tmp_path / "tar_zstd_packaged_42.0-1337.opsi"
	copy(TEST_DATA / "tar_zstd_packaged_42.0-1337.opsi", archive)
	package = OpsiPackage(archive)
	cert, key = signing_pki.issue_signer()

	with tarfile.open(archive, "r:") as tar:
		members_before = {m.name: m.size for m in tar.getmembers() if m.isfile()}

	sign_package_archive(package.product, archive, key, [cert])

	with tarfile.open(archive, "r:") as tar:
		members = tar.getmembers()
		assert members[0].name == OPSI_SIGNATURE_FILENAME
		signature_fileobj = tar.extractfile(members[0])
		assert signature_fileobj is not None
		signature_doc = json.loads(signature_fileobj.read())

		# Every original member must still be present, unchanged, after the originals.
		remaining = {m.name: m.size for m in members[1:] if m.isfile()}
		assert remaining == members_before

	assert signature_doc["data"]["package"] == {
		"product_id": "localboot_new",
		"product_version": "42.0",
		"package_version": "1337",
	}
	assert len(signature_doc["signatures"]) == 1
	sig_entry = signature_doc["signatures"][0]
	assert sig_entry["certificates"] == [cert.public_bytes(serialization.Encoding.PEM).decode("ascii")]

	# The signature must actually verify against the canonical form of the signed data,
	# using the signer's own public key - not just "a signature is present".
	canonical = json_encode(signature_doc["data"], canonical=True)
	verify_data(key.public_key(), base64.b64decode(sig_entry["value"], validate=True), canonical)


@pytest.mark.linux
def test_sign_package_archive_resign_replaces_old_signature(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = tmp_path / "tar_zstd_packaged_42.0-1337.opsi"
	copy(TEST_DATA / "tar_zstd_packaged_42.0-1337.opsi", archive)
	package = OpsiPackage(archive)

	first_cert, first_key = signing_pki.issue_signer()
	sign_package_archive(package.product, archive, first_key, [first_cert])
	with tarfile.open(archive, "r:") as tar:
		first_member_count = len(tar.getmembers())

	second_cert, second_key = signing_pki.issue_signer()
	sign_package_archive(package.product, archive, second_key, [second_cert])

	with tarfile.open(archive, "r:") as tar:
		members = tar.getmembers()
		assert [m.name for m in members].count(OPSI_SIGNATURE_FILENAME) == 1
		assert members[0].name == OPSI_SIGNATURE_FILENAME
		assert len(members) == first_member_count  # old signature replaced, not appended
		signature_fileobj = tar.extractfile(members[0])
		assert signature_fileobj is not None
		signature_doc = json.loads(signature_fileobj.read())

	assert signature_doc["signatures"][0]["certificates"] == [second_cert.public_bytes(serialization.Encoding.PEM).decode("ascii")]


@pytest.mark.linux
def test_sign_package_archive_rejects_key_of_a_method_that_is_not_allowed(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = tmp_path / "tar_zstd_packaged_42.0-1337.opsi"
	copy(TEST_DATA / "tar_zstd_packaged_42.0-1337.opsi", archive)
	package = OpsiPackage(archive)
	cert, _ = signing_pki.issue_signer()
	rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

	with pytest.raises(TypeError):
		sign_package_archive(package.product, archive, rsa_key, [cert])  # ty: ignore[invalid-argument-type]


def _signed_archive(tmp_path: Path, signing_pki: SigningPki) -> Path:
	archive = tmp_path / "tar_zstd_packaged_42.0-1337.opsi"
	copy(TEST_DATA / "tar_zstd_packaged_42.0-1337.opsi", archive)
	cert, key = signing_pki.issue_signer()
	sign_package_archive(OpsiPackage(archive).product, archive, key, [cert])
	return archive


def _rewrite_archive(archive: Path, replace: dict[str, bytes] | None = None, add: dict[str, bytes] | None = None) -> None:
	"""Rewrite the outer tar with changed or additional members, keeping the signature file first."""
	tmp_archive = archive.with_suffix(".tmp")
	with tarfile.open(archive, "r:") as src, tarfile.open(tmp_archive, "w:") as dst:
		for member in src.getmembers():
			content = (replace or {}).get(member.name)
			if content is None:
				dst.addfile(member, src.extractfile(member))
				continue
			member.size = len(content)
			dst.addfile(member, io.BytesIO(content))
		for name, content in (add or {}).items():
			info = tarfile.TarInfo(name=name)
			info.size = len(content)
			dst.addfile(info, io.BytesIO(content))
	tmp_archive.replace(archive)


@pytest.mark.linux
def test_verify_package_archive_accepts_signed_package(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = _signed_archive(tmp_path, signing_pki)

	result = verify_package_archive(archive, signing_pki.trust_store)

	assert result.valid
	assert result.mode == "enforce"
	assert result.signed_by == "CN=test signer"


@pytest.mark.linux
def test_verify_package_archive_rejects_unsigned_package(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = tmp_path / "tar_zstd_packaged_42.0-1337.opsi"
	copy(TEST_DATA / "tar_zstd_packaged_42.0-1337.opsi", archive)

	result = verify_package_archive(archive, signing_pki.trust_store)

	assert not result.valid
	assert result.reason == f"{OPSI_SIGNATURE_FILENAME} is missing"


@pytest.mark.linux
def test_verify_package_archive_rejects_modified_archive(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = _signed_archive(tmp_path, signing_pki)
	with tarfile.open(archive, "r:") as tar:
		name, size = next((m.name, m.size) for m in tar.getmembers() if m.isfile() and m.name != OPSI_SIGNATURE_FILENAME)
	_rewrite_archive(archive, replace={name: b"x" * size})

	result = verify_package_archive(archive, signing_pki.trust_store)

	assert not result.valid
	assert result.reason == f"Hash mismatch for '{name}'"
	assert result.signers


@pytest.mark.linux
def test_verify_package_archive_rejects_unsigned_additional_archive(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = _signed_archive(tmp_path, signing_pki)
	_rewrite_archive(archive, add={"BOOT.tar.zstd": b"data"})

	result = verify_package_archive(archive, signing_pki.trust_store)

	assert not result.valid
	assert result.reason == "Unsigned top-level archive 'BOOT.tar.zstd'"


@pytest.mark.linux
def test_verify_package_archive_rejects_untrusted_signer(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = _signed_archive(tmp_path, signing_pki)

	result = verify_package_archive(archive, TrustStore(mode="warn"))

	assert not result.valid
	assert result.mode == "warn"


@pytest.mark.linux
def test_verify_package_archive_skips_verification_if_mode_is_off(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = tmp_path / "tar_zstd_packaged_42.0-1337.opsi"
	copy(TEST_DATA / "tar_zstd_packaged_42.0-1337.opsi", archive)

	result = verify_package_archive(archive, TrustStore(mode="off"))

	assert result.valid
	assert result.mode == "off"


@pytest.mark.linux
def test_add_signature_to_package_adds_second_signer(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = _signed_archive(tmp_path, signing_pki)
	cert, key = signing_pki.issue_signer("second signer")

	add_signature_to_package(archive, key, [cert])

	signature_doc = read_package_signature_file(archive)
	assert signature_doc is not None
	assert len(signature_doc["signatures"]) == 2
	result = verify_package_archive(archive, signing_pki.trust_store)
	assert result.valid
	assert [signer.identity for signer in result.signers] == ["CN=test signer", "CN=second signer"]


@pytest.mark.linux
def test_add_signature_to_package_replaces_signature_of_the_same_signer(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = _signed_archive(tmp_path, signing_pki)
	cert, key = signing_pki.issue_signer()  # same identity, as if rotating to a new certificate

	add_signature_to_package(archive, key, [cert])

	signature_doc = read_package_signature_file(archive)
	assert signature_doc is not None
	assert len(signature_doc["signatures"]) == 1
	result = verify_package_archive(archive, signing_pki.trust_store)
	assert result.valid
	assert [signer.identity for signer in result.signers] == ["CN=test signer"]


@pytest.mark.linux
def test_add_signature_to_package_raises_if_package_is_not_signed(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = tmp_path / "tar_zstd_packaged_42.0-1337.opsi"
	copy(TEST_DATA / "tar_zstd_packaged_42.0-1337.opsi", archive)
	cert, key = signing_pki.issue_signer()

	with pytest.raises(SigningError, match="not signed yet"):
		add_signature_to_package(archive, key, [cert])


def _sign_with_expired_cert(archive: Path, signing_pki: SigningPki, common_name: str = "expired signer") -> None:
	"""Adds a signature entry from an already-expired certificate, bypassing the currency check that `add_signature_to_package` enforces."""
	now = datetime.datetime.now(datetime.UTC)
	cert, key = signing_pki.issue_signer(common_name, validity=(now - datetime.timedelta(days=2), now - datetime.timedelta(days=1)))
	signature_doc = read_package_signature_file(archive)
	assert signature_doc is not None
	add_signature_to_document(signature_doc, key, [cert])
	_replace_signature_file(archive, signature_doc)


@pytest.mark.linux
def test_remove_signature_entries_removes_matching_entries_and_keeps_the_rest(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = _signed_archive(tmp_path, signing_pki)
	cert, key = signing_pki.issue_signer("second signer")
	add_signature_to_package(archive, key, [cert])

	removed = remove_signature_entries(archive, lambda _cert, entry: entry["signer"] == "CN=second signer")

	assert [entry.signer for entry in removed] == ["CN=second signer"]
	signature_doc = read_package_signature_file(archive)
	assert signature_doc is not None
	assert [entry["signer"] for entry in signature_doc["signatures"]] == ["CN=test signer"]


@pytest.mark.linux
def test_remove_signature_entries_removes_the_signature_file_when_no_entry_remains(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = _signed_archive(tmp_path, signing_pki)

	removed = remove_signature_entries(archive, lambda _cert, _entry: True)

	assert len(removed) == 1
	assert read_package_signature_file(archive) is None


@pytest.mark.linux
def test_remove_signature_entries_identifies_expired_entries(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = _signed_archive(tmp_path, signing_pki)
	_sign_with_expired_cert(archive, signing_pki)
	now = datetime.datetime.now(datetime.UTC)

	removed = remove_signature_entries(archive, lambda cert, _entry: cert.not_valid_after_utc < now)

	assert [entry.signer for entry in removed] == ["CN=expired signer"]
	assert removed[0].expired is True
	assert len(removed[0].fingerprint) == 64
	signature_doc = read_package_signature_file(archive)
	assert signature_doc is not None
	assert [entry["signer"] for entry in signature_doc["signatures"]] == ["CN=test signer"]


@pytest.mark.linux
def test_remove_signature_entries_can_select_by_fingerprint(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = _signed_archive(tmp_path, signing_pki)
	signature_doc = read_package_signature_file(archive)
	assert signature_doc is not None
	fingerprint = cert_fingerprint_sha256(x509.load_pem_x509_certificate(signature_doc["signatures"][0]["certificates"][0].encode("ascii")))

	removed = remove_signature_entries(archive, lambda cert, _entry: cert_fingerprint_sha256(cert) == fingerprint)

	assert len(removed) == 1
	assert removed[0].fingerprint == fingerprint
	assert read_package_signature_file(archive) is None


@pytest.mark.linux
def test_remove_signature_entries_dry_run_does_not_change_the_package(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = _signed_archive(tmp_path, signing_pki)

	removed = remove_signature_entries(archive, lambda _cert, _entry: True, dry_run=True)

	assert len(removed) == 1
	signature_doc = read_package_signature_file(archive)
	assert signature_doc is not None
	assert len(signature_doc["signatures"]) == 1


@pytest.mark.linux
def test_remove_signature_entries_raises_if_package_is_not_signed(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = tmp_path / "tar_zstd_packaged_42.0-1337.opsi"
	copy(TEST_DATA / "tar_zstd_packaged_42.0-1337.opsi", archive)

	with pytest.raises(SigningError, match="not signed"):
		remove_signature_entries(archive, lambda _cert, _entry: True)


def _read_members(archive: Path) -> list[tuple[tarfile.TarInfo, bytes]]:
	with tarfile.open(archive, "r:") as tar:
		return [(member, fileobj.read() if (fileobj := tar.extractfile(member)) else b"") for member in tar.getmembers()]


def _write_members(archive: Path, members: list[tuple[tarfile.TarInfo, bytes]]) -> None:
	with tarfile.open(archive, "w:") as tar:
		for member, content in members:
			tar.addfile(member, io.BytesIO(content) if member.isfile() else None)


@pytest.mark.linux
def test_sign_package_archive_writes_signature_then_opsi_archive_then_rest(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = _signed_archive(tmp_path, signing_pki)

	names = [member.name for member, _ in _read_members(archive)]

	assert names[0] == OPSI_SIGNATURE_FILENAME
	assert names[1].startswith("OPSI.tar.")
	assert sorted(names[2:]) == ["CLIENT_DATA.tar.zstd", "SERVER_DATA.tar.zstd"]


@pytest.mark.linux
def test_verify_package_archive_accepts_any_member_order(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = _signed_archive(tmp_path, signing_pki)
	_write_members(archive, list(reversed(_read_members(archive))))

	result = verify_package_archive(archive, signing_pki.trust_store)

	assert result.valid


@pytest.mark.linux
def test_verify_package_archive_rejects_non_regular_top_level_entry(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = _signed_archive(tmp_path, signing_pki)
	link = tarfile.TarInfo(name="link")
	link.type = tarfile.SYMTYPE
	link.linkname = "/etc/passwd"
	_write_members(archive, [*_read_members(archive), (link, b"")])

	result = verify_package_archive(archive, signing_pki.trust_store)

	assert not result.valid
	assert result.reason == "Top-level entry 'link' is not a regular file"


@pytest.mark.linux
def test_verify_package_archive_rejects_too_many_top_level_entries(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = _signed_archive(tmp_path, signing_pki)
	extra = [(tarfile.TarInfo(name=f"extra{i}"), b"") for i in range(1001)]
	_write_members(archive, [*_read_members(archive), *extra])

	result = verify_package_archive(archive, signing_pki.trust_store)

	assert not result.valid
	assert "more than 1000 top-level entries" in result.reason


def _sign_data(archive: Path, signing_pki: SigningPki, data: dict[str, Any], raw: bytes | None = None) -> None:
	"""Sign `data` as it is (also if it is invalid) and write the signature file as the first entry."""
	cert, key = signing_pki.issue_signer()
	signature_bytes = raw or json.dumps(create_signature_document(data, key, [cert])).encode()
	info = tarfile.TarInfo(name=OPSI_SIGNATURE_FILENAME)
	info.size = len(signature_bytes)
	members = [member for member in _read_members(archive) if member[0].name != OPSI_SIGNATURE_FILENAME]
	_write_members(archive, [(info, signature_bytes), *members])


def _unsigned_archive(tmp_path: Path) -> Path:
	archive = tmp_path / "tar_zstd_packaged_42.0-1337.opsi"
	copy(TEST_DATA / "tar_zstd_packaged_42.0-1337.opsi", archive)
	return archive


def _data_with(archive: Path, **changes: Any) -> dict[str, Any]:
	data = build_package_signature_data(OpsiPackage(archive).product, archive).to_dict()
	data.update(changes)
	return data


@pytest.mark.linux
@pytest.mark.parametrize(
	("change", "reason"),
	[
		({"extra": 1}, "Unknown field 'extra' in signature data"),
		({"creation_date": None}, "Invalid creation_date"),
		({"schema_version": 2}, "Unknown schema_version 2"),
		({"type": "other"}, "Unknown data.type 'other'"),
		({"package": {"product_id": "x"}}, "Missing field 'product_version' in package identity"),
		(
			{"package": {"product_id": "x", "product_version": "1", "package_version": "1", "other": "y"}},
			"Unknown field 'other' in package identity",
		),
		({"archives": "x"}, "Invalid archives"),
	],
)
def test_verify_package_archive_rejects_invalid_signature_data(
	tmp_path: Path, signing_pki: SigningPki, change: dict[str, Any], reason: str
) -> None:
	archive = _unsigned_archive(tmp_path)
	_sign_data(archive, signing_pki, _data_with(archive, **change))

	result = verify_package_archive(archive, signing_pki.trust_store)

	assert not result.valid
	assert result.reason == reason


@pytest.mark.linux
@pytest.mark.parametrize(
	("change", "reason"),
	[
		({"extra": 1}, "Unknown field 'extra' in archive entry"),
		({"hash_algorithm": "MD5"}, "Unknown hash_algorithm 'MD5'"),
		({"name": "OPSI.tar.bz2"}, "Invalid archive name 'OPSI.tar.bz2'"),
		({"name": "../OPSI.tar.zstd"}, "Invalid archive name '../OPSI.tar.zstd'"),
		({"name": "CLIENT_DATA..x.tar.zstd"}, "Invalid archive name 'CLIENT_DATA..x.tar.zstd'"),
		({"name": "ASSETS.tar.zstd"}, "Invalid archive name 'ASSETS.tar.zstd'"),
		({"name": f"CLIENT_DATA.{'a' * 129}.tar.zstd"}, f"Invalid archive name 'CLIENT_DATA.{'a' * 129}.tar.zstd'"),
		({"size": -1}, "Invalid size of 'OPSI.tar.zstd'"),
		({"size": True}, "Invalid size of 'OPSI.tar.zstd'"),
		({"hash": "ABC"}, "Invalid hash of 'OPSI.tar.zstd'"),
	],
)
def test_verify_package_archive_rejects_invalid_archive_entry(
	tmp_path: Path, signing_pki: SigningPki, change: dict[str, Any], reason: str
) -> None:
	archive = _unsigned_archive(tmp_path)
	data = _data_with(archive)
	entry = next(entry for entry in data["archives"] if entry["name"] == "OPSI.tar.zstd")
	entry.update(change)
	_sign_data(archive, signing_pki, data)

	result = verify_package_archive(archive, signing_pki.trust_store)

	assert not result.valid
	assert result.reason == reason


@pytest.mark.linux
@pytest.mark.parametrize("duplicate_name", ["OPSI.tar.zstd", "OPSI.tar.gz"])
def test_verify_package_archive_rejects_duplicate_archive_entry(tmp_path: Path, signing_pki: SigningPki, duplicate_name: str) -> None:
	archive = _unsigned_archive(tmp_path)
	data = _data_with(archive)
	data["archives"].append({**next(entry for entry in data["archives"] if entry["name"] == "OPSI.tar.zstd"), "name": duplicate_name})
	_sign_data(archive, signing_pki, data)

	result = verify_package_archive(archive, signing_pki.trust_store)

	assert not result.valid
	assert result.reason == f"Duplicate archive '{duplicate_name}'"


@pytest.mark.linux
def test_verify_package_archive_rejects_duplicate_json_keys(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = _unsigned_archive(tmp_path)
	cert, key = signing_pki.issue_signer()
	document = json.dumps(create_signature_document(_data_with(archive), key, [cert]))
	_sign_data(archive, signing_pki, {}, raw=document.replace('"type": "opsi-package"', '"type": "x", "type": "opsi-package"', 1).encode())

	result = verify_package_archive(archive, signing_pki.trust_store)

	assert not result.valid
	assert result.reason == "Could not verify package: Duplicate key 'type' in JSON object"


@pytest.mark.linux
def test_verify_package_archive_rejects_identity_that_does_not_match_the_archive_opsi(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = _unsigned_archive(tmp_path)
	package = {"product_id": "other_product", "product_version": "42.0", "package_version": "1337"}
	_sign_data(archive, signing_pki, _data_with(archive, package=package))

	result = verify_package_archive(archive, signing_pki.trust_store)

	assert not result.valid
	assert result.reason.startswith("The package identity {'product_id': 'other_product'")
	assert "does not match the metadata of the archive OPSI" in result.reason


@pytest.mark.linux
@pytest.mark.parametrize("name", ["OPSI.tar.bz2", "other.tar.zstd"])
def test_build_package_signature_data_rejects_archive_name_that_is_not_allowed(tmp_path: Path, name: str) -> None:
	archive = _unsigned_archive(tmp_path)
	product = OpsiPackage(archive).product
	_write_members(archive, [*_read_members(archive), (tarfile.TarInfo(name=name), b"")])

	with pytest.raises(ValueError, match="not an allowed archive name"):
		build_package_signature_data(product, archive)


@pytest.mark.linux
def test_build_package_signature_data_rejects_non_regular_entry(tmp_path: Path) -> None:
	archive = _unsigned_archive(tmp_path)
	link = tarfile.TarInfo(name="CLIENT_DATA.link.tar.zstd")
	link.type = tarfile.SYMTYPE
	link.linkname = "x"
	product = OpsiPackage(archive).product
	_write_members(archive, [*_read_members(archive), (link, b"")])

	with pytest.raises(ValueError, match="not a regular file"):
		build_package_signature_data(product, archive)


@pytest.mark.linux
def test_sign_package_archive_returns_signer_and_end_of_validity(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = _unsigned_archive(tmp_path)
	cert, key = signing_pki.issue_signer()

	result = sign_package_archive(OpsiPackage(archive).product, archive, key, [cert])

	assert result.signer == "CN=test signer"
	assert result.valid_until == cert.not_valid_after_utc
	assert result.expires_soon


@pytest.mark.linux
def test_sign_package_archive_rejects_key_that_does_not_belong_to_the_certificate(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = _unsigned_archive(tmp_path)
	cert, _ = signing_pki.issue_signer()
	product = OpsiPackage(archive).product

	with pytest.raises(SigningError, match="does not match the signer certificate"):
		sign_package_archive(product, archive, generate_signing_keypair(signing_pki.algorithm), [cert])

	assert read_package_signature_file(archive) is None


@pytest.mark.linux
def test_sign_package_archive_rejects_expired_signer_certificate(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = _unsigned_archive(tmp_path)
	now = datetime.datetime.now(datetime.UTC)
	cert, key = signing_pki.issue_signer(validity=(now - datetime.timedelta(days=2), now - datetime.timedelta(days=1)))
	product = OpsiPackage(archive).product

	with pytest.raises(SigningError, match="not currently valid"):
		sign_package_archive(product, archive, key, [cert])

	assert read_package_signature_file(archive) is None


@pytest.mark.linux
def test_add_signature_to_package_rejects_key_that_does_not_belong_to_the_certificate(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = _signed_archive(tmp_path, signing_pki)
	cert, _ = signing_pki.issue_signer("second signer")

	with pytest.raises(SigningError, match="does not match the signer certificate"):
		add_signature_to_package(archive, generate_signing_keypair(signing_pki.algorithm), [cert])

	signature_doc = read_package_signature_file(archive)
	assert signature_doc is not None
	assert len(signature_doc["signatures"]) == 1


def _directory_is_empty(directory: Path) -> bool:
	return not any(directory.iterdir())


@pytest.mark.linux
def test_open_package_archive_verifies_and_extracts_the_verified_data(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = _signed_archive(tmp_path, signing_pki)
	temp_dir = tmp_path / "temp"
	temp_dir.mkdir()
	destination = tmp_path / "destination"

	with open_package_archive(archive, signing_pki.trust_store, temp_dir=temp_dir) as package:
		assert package.verification is not None
		assert package.verification.valid
		assert package.opsi_package.product.id == "localboot_new"
		# Changing the file after the verification does not change what is unpacked
		_rewrite_archive(archive, replace={"OPSI.tar.zstd": b"changed"})
		package.extract(destination)

	assert list((destination / "OPSI").glob("control*"))
	assert _directory_is_empty(temp_dir)


@pytest.mark.linux
@pytest.mark.parametrize("tamper", ["unsigned", "modified", "identity"])
def test_open_package_archive_raises_before_unpacking_in_enforce_mode(tmp_path: Path, signing_pki: SigningPki, tamper: str) -> None:
	archive = _unsigned_archive(tmp_path)
	if tamper == "modified":
		archive = _signed_archive(tmp_path, signing_pki)
		_write_members(
			archive, [(m, b"x" * len(content) if m.name == "CLIENT_DATA.tar.zstd" else content) for m, content in _read_members(archive)]
		)
	elif tamper == "identity":
		_sign_data(
			archive, signing_pki, _data_with(archive, package={"product_id": "other", "product_version": "1", "package_version": "1"})
		)
	temp_dir = tmp_path / "temp"
	temp_dir.mkdir()

	with pytest.raises(PackageVerificationError) as err, open_package_archive(archive, signing_pki.trust_store, temp_dir=temp_dir):
		pass

	assert not err.value.result.valid
	assert _directory_is_empty(temp_dir)


@pytest.mark.linux
def test_open_package_archive_warns_in_warn_mode_and_still_opens_the_package(tmp_path: Path, signing_pki: SigningPki) -> None:
	archive = _unsigned_archive(tmp_path)
	destination = tmp_path / "destination"

	with log_stream(LOG_WARNING, format="%(message)s") as stream, open_package_archive(archive, TrustStore(mode="warn")) as package:
		package.extract(destination)

	assert package.verification is not None
	assert not package.verification.valid
	assert "OPSI_SIGNATURE.json is missing" in stream.getvalue()
	assert package.opsi_package.product.id == "localboot_new"
	assert (destination / "CLIENT_DATA").is_dir()


@pytest.mark.linux
@pytest.mark.parametrize("trust_store", [None, TrustStore(mode="off")], ids=["no-trust-store", "off"])
def test_open_package_archive_does_not_verify_without_trust_store_or_in_mode_off(tmp_path: Path, trust_store: TrustStore | None) -> None:
	archive = _unsigned_archive(tmp_path)
	destination = tmp_path / "destination"

	with open_package_archive(archive, trust_store) as package:
		package.extract(destination, new_product_id="new_id")

	assert package.verification is None
	assert (destination / "OPSI").is_dir()
	assert "new_id" in next((destination / "OPSI").glob("control*")).read_text(encoding="utf-8")

# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

import shutil
import subprocess
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest

from opsi.file.inf import INFFile
from opsi.opsi.service.client import ServiceClient
from opsi.opsi.service.model.object import serialize
from opsi.opsi.service.model.type import Architecture
from opsi.system.windows_driver import (
	BinarySource,
	BinarySourceAccessType,
	BinarySourceBinaryType,
	BinarySourceOperationType,
	_driver_utils,
	add_drivers_to_driver_store,
	integrate_windows_drivers,
)
from opsi.testing.helper import http_test_server


def test_binary_source_as_dict() -> None:
	source = BinarySource(
		binary_type=BinarySourceBinaryType.WINDOWS_DRIVER,
		access_type=BinarySourceAccessType.DEPOT,
		operation_type=BinarySourceOperationType.RECURSIVE_COPY,
		url="/drivers/example",
		information={"inf_file": "example.inf"},
	)

	assert source.as_dict() == {
		"binary_type": BinarySourceBinaryType.WINDOWS_DRIVER,
		"access_type": BinarySourceAccessType.DEPOT,
		"operation_type": BinarySourceOperationType.RECURSIVE_COPY,
		"url": "/drivers/example",
		"information": {"inf_file": "example.inf"},
	}


def test_integrate_windows_drivers_requires_windows_base_path(tmp_path: Path) -> None:
	class MockService(ServiceClient):
		def driver_getSources(self, productId: str, clientId: str, architecture: str, osVersion: str | None) -> list[BinarySource]:
			return []

	with pytest.raises(ValueError, match="windows_base_path must be provided"):
		integrate_windows_drivers(
			service=MockService(),
			source=tmp_path,
			destination=tmp_path / "dest",
			product_id="test_product",
			client_id="test_client",
			architecture=Architecture.X64,
			add_driver_classes_to_driver_store=["Net"],
		)


def test_integrate_windows_drivers_skips_unsupported_sources(tmp_path: Path) -> None:
	depot_path = tmp_path / "depot"
	dest_path = tmp_path / "driver_integration"
	valid_driver_path = depot_path / "drivers" / "valid"
	(valid_driver_path / "valid.inf").parent.mkdir(parents=True, exist_ok=True)
	(valid_driver_path / "valid.inf").write_text("valid")

	class MockService(ServiceClient):
		def driver_getSources(self, productId: str, clientId: str, architecture: str, osVersion: str | None) -> list[BinarySource]:
			return [
				BinarySource(
					binary_type=cast(Any, "other"),
					access_type=BinarySourceAccessType.DEPOT,
					operation_type=BinarySourceOperationType.RECURSIVE_COPY,
					url="/drivers/skipped",
				),
				BinarySource(
					binary_type=BinarySourceBinaryType.WINDOWS_DRIVER,
					access_type=cast(Any, "other"),
					operation_type=BinarySourceOperationType.RECURSIVE_COPY,
					url="/drivers/unsupported-access",
				),
				BinarySource(
					binary_type=BinarySourceBinaryType.WINDOWS_DRIVER,
					access_type=BinarySourceAccessType.DEPOT,
					operation_type=cast(Any, "other"),
					url="/drivers/unsupported-operation",
				),
				BinarySource(
					binary_type=BinarySourceBinaryType.WINDOWS_DRIVER,
					access_type=BinarySourceAccessType.DEPOT,
					operation_type=BinarySourceOperationType.RECURSIVE_COPY,
					url="/drivers/valid",
				),
			]

	with patch.object(_driver_utils, "logger") as logger:
		integrate_windows_drivers(
			service=MockService(),
			source=depot_path,
			destination=dest_path,
			product_id="test_product",
			client_id="test_client",
			architecture=Architecture.X64,
		)

	assert (dest_path / "1" / "valid.inf").read_text() == "valid"
	logger.debug.assert_any_call("Skipping non-Windows driver source: %r", MockService().driver_getSources("", "", "", None)[0])
	logger.error.assert_any_call("Binary access type %r is not supported", "other")
	logger.error.assert_any_call("Binary operation type %r is not supported", "other")
	assert any("No INF file information found for driver source" in call.args[0] for call in logger.error.call_args_list)


def test_add_drivers_to_driver_store_copies_sys_and_ignores_registry_generation_error(tmp_path: Path) -> None:
	driver_dir = tmp_path / "drivers" / "netkvm"
	driver_dir.mkdir(parents=True, exist_ok=True)
	shutil.copy("tests/data/inffile/netkvm.inf", driver_dir / "netkvm.inf")
	(driver_dir / "netkvm.sys").write_text("driver-binary")

	windows_base_path = tmp_path / "windows"
	(windows_base_path / "System32/DriverStore/FileRepository").mkdir(parents=True, exist_ok=True)
	(windows_base_path / "System32/drivers").mkdir(parents=True, exist_ok=True)

	with patch.object(_driver_utils, "logger") as logger:
		with patch("opsi.system.windows_driver._driver_utils.INFFile.get_driver_database_reg", side_effect=RuntimeError("boom")):
			add_drivers_to_driver_store(
				inf_files=[driver_dir / "netkvm.inf"],
				windows_base_path=windows_base_path,
				architecture=Architecture.X64,
			)

	inf_file = INFFile(driver_dir / "netkvm.inf")
	inf_file.parse()
	driver_store_dir = (
		windows_base_path / "System32/DriverStore/FileRepository" / inf_file.get_driver_database_dir_name(arch=Architecture.X64)
	)
	assert (driver_store_dir / "netkvm.inf").exists()
	assert (driver_store_dir / "netkvm.sys").read_text() == "driver-binary"
	assert (windows_base_path / "System32/drivers/netkvm.sys").read_text() == "driver-binary"
	assert any(
		call.args and isinstance(call.args[0], RuntimeError) and call.args[0].args == ("boom",) for call in logger.error.call_args_list
	)


def test_add_drivers_to_driver_store_skips_duplicates_and_matches_class_case_insensitive(tmp_path: Path) -> None:
	driver_dir = tmp_path / "drivers" / "netkvm"
	driver_dir.mkdir(parents=True, exist_ok=True)
	shutil.copy("tests/data/inffile/netkvm.inf", driver_dir / "netkvm.inf")
	other_dir = tmp_path / "drivers" / "other"
	shutil.copytree(driver_dir, other_dir)

	windows_base_path = tmp_path / "windows"
	(windows_base_path / "System32/DriverStore/FileRepository").mkdir(parents=True, exist_ok=True)
	(windows_base_path / "System32/drivers").mkdir(parents=True, exist_ok=True)

	with patch("opsi.system.windows_driver._driver_utils.INFFile.get_driver_database_reg", side_effect=RuntimeError("boom")):
		add_drivers_to_driver_store(
			inf_files=[driver_dir / "netkvm.inf", other_dir / "netkvm.inf"],
			windows_base_path=windows_base_path,
			architecture=Architecture.X64,
			driver_classes=["net"],
		)

	assert len(list((windows_base_path / "System32/DriverStore/FileRepository").iterdir())) == 1


def test_add_drivers_to_driver_store_raises_on_reged_failure(tmp_path: Path) -> None:
	driver_dir = tmp_path / "drivers" / "netkvm"
	driver_dir.mkdir(parents=True, exist_ok=True)
	shutil.copy("tests/data/inffile/netkvm.inf", driver_dir / "netkvm.inf")

	windows_base_path = tmp_path / "windows"
	(windows_base_path / "System32/DriverStore/FileRepository").mkdir(parents=True, exist_ok=True)
	(windows_base_path / "System32/drivers").mkdir(parents=True, exist_ok=True)
	(windows_base_path / "System32/config").mkdir(parents=True, exist_ok=True)

	def mock_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
		return subprocess.CompletedProcess(args=args, returncode=1, stdout="bad stdout", stderr="bad stderr")

	with patch("subprocess.run", mock_run), pytest.raises(RuntimeError, match="bad stdoutbad stderr"):
		add_drivers_to_driver_store(
			inf_files=[driver_dir / "netkvm.inf"],
			windows_base_path=windows_base_path,
			architecture=Architecture.X64,
		)


@pytest.mark.posix
@pytest.mark.parametrize("http", (True, False))
def test_integrate_windows_drivers(tmp_path: Path, http: bool) -> None:
	product_id = "win11-x64"
	depot_path = tmp_path / "depot"
	dest_path = tmp_path / "driver_integration"
	windows_base_path = tmp_path / "windows"

	driver1_path = depot_path / product_id / "drivers" / "drivers" / "driver1"
	driver1_files: list[Path] = [
		driver1_path / "some_file.inf",
		driver1_path / "some_file.txt",
		driver1_path / "sub1" / "some_file1.txt",
		driver1_path / "sub2" / "some_file2.txt",
	]
	driver2_path = depot_path / product_id / "drivers" / "drivers" / "driver2"
	driver2_files: list[Path] = [
		driver2_path / "other_file.inf",
		driver2_path / "other_file.txt",
		driver2_path / "sub1" / "other file1.bin",
		driver2_path / "sub1" / "sub2" / "other_file2.txt",
	]

	for driver_file in driver1_files + driver2_files:
		driver_file.parent.mkdir(parents=True, exist_ok=True)
		driver_file.write_text(driver_file.name)

	shutil.copy("tests/data/inffile/netkvm.inf", driver1_files[0])
	shutil.copy("tests/data/inffile/vioscsi_amd64.inf", driver2_files[0])

	class MockService(ServiceClient):
		def driver_getSources(self, productId: str, clientId: str, architecture: str, osVersion: str) -> list[BinarySource]:
			sources = [
				BinarySource(
					binary_type=BinarySourceBinaryType.WINDOWS_DRIVER,
					access_type=BinarySourceAccessType.DEPOT,
					operation_type=BinarySourceOperationType.RECURSIVE_COPY,
					url=str(driver_path.relative_to(depot_path)),
					information={
						"inf_file": "some_file.inf" if driver_path == driver1_path else "other_file.inf",
					},
				)
				for driver_path in [driver1_path, driver2_path]
			]
			if http:
				return serialize(sources, deep=True)
			return sources

	mock_service = MockService()

	def mock_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
		assert len(args) == 6
		assert args[0] == "reged"
		assert args[1] == "-C"
		assert args[2] == "-I"
		assert args[3] == str(windows_base_path / "System32/config/SYSTEM")
		assert args[4] == r"HKEY_LOCAL_MACHINE\SYSTEM"
		assert args[5].endswith(".reg")
		# read_bytes to keep the line endings untranslated
		reg = Path(args[5]).read_bytes().decode("utf-16")
		assert reg.startswith("Windows Registry Editor Version 5.00\r\n\r\n")
		assert "some_file.inf" not in reg
		assert "other_file.inf" in reg
		return subprocess.CompletedProcess(args=args, returncode=0, stdout="Mocked stdout", stderr="Mocked stderr")

	with patch("subprocess.run", mock_run), http_test_server(serve_directory=tmp_path, generate_cert=True) as server:
		depot = None
		if http:
			depot = ServiceClient(f"https://localhost:{server.port}", verify="accept_all")
			depot._jsonrpc_path = "/"
		integrate_windows_drivers(
			service=mock_service,
			product_id="test_product",
			client_id="test_client",
			architecture=Architecture.X64,
			os_version="10",
			source=Path("/depot") if depot else depot_path,
			destination=dest_path,
			depot=depot,
			add_driver_classes_to_driver_store=["SCSIAdapter"],
			windows_base_path=windows_base_path,
		)

	assert "VirtIO Ethernet Adapter" in (dest_path / "1" / "some_file.inf").read_text()
	assert (dest_path / "1" / "some_file.txt").read_text() == "some_file.txt"
	assert (dest_path / "1" / "sub1" / "some_file1.txt").read_text() == "some_file1.txt"
	assert (dest_path / "1" / "sub2" / "some_file2.txt").read_text() == "some_file2.txt"
	assert "VirtIO SCSI pass-through" in (dest_path / "2" / "other_file.inf").read_text()
	assert (dest_path / "2" / "other_file.txt").read_text() == "other_file.txt"
	assert (dest_path / "2" / "sub1" / "other file1.bin").read_text() == "other file1.bin"
	assert (dest_path / "2" / "sub1" / "sub2" / "other_file2.txt").read_text() == "other_file2.txt"

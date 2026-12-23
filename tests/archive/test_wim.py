# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
test_package_wim
"""

import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from unittest.mock import PropertyMock, patch

import pytest

from opsi.archive.wim import (
	WIMImageInfo,
	WIMImageWindowsInfo,
	WIMInfo,
	wim_apply,
	wim_capture,
	wim_info,
	wim_path_exists,
	wim_verify,
)
from opsi.process import ProcessError, run_command

WIMLIB_ERROR = ""
try:
	run_command(["wimlib-imagex", "--version"])
except ProcessError as err:
	WIMLIB_ERROR = str(err)


WIM_INFO_WIN10 = """
WIM Information:
----------------
Path:           install.wim
GUID:           0x292286177a0f97458bb3bb4ea4f590f8
Version:        68864
Image Count:    2
Compression:    LZX
Chunk Size:     32768 bytes
Part Number:    1/1
Boot Index:     0
Size:           3391478970 bytes
Attributes:     Integrity info, Relative path junction

Available Images:
-----------------
Index:                  1
Name:                   Windows 10 Pro N
Description:            Windows 10 Pro N
Display Name:           Windows 10 Pro N
Display Description:    Windows 10 Pro N
Directory Count:        19175
File Count:             91744
Total Bytes:            13147213334
Hard Link Bytes:        5789415254
Creation Time:          Fri Jul 10 16:37:14 2015 UTC
Last Modification Time: Fri Jul 10 16:37:49 2015 UTC
Architecture:           x86_64
Product Name:           Microsoft® Windows® Operating System
Edition ID:             ProfessionalN
Installation Type:      Client
HAL:                    acpiapic
Product Type:           WinNT
Product Suite:          Terminal Server
Languages:              de-DE
Default Language:       de-DE
System Root:            WINDOWS
Major Version:          10
Minor Version:          0
Build:                  10240
Service Pack Build:     16384
Service Pack Level:     0
Flags:                  ProfessionalN
WIMBoot compatible:     no

Index:                  2
Name:                   Windows 10 Home N
Description:            Windows 10 Home N
Display Name:           Windows 10 Home N
Display Description:    Windows 10 Home N
Directory Count:        19059
File Count:             91075
Total Bytes:            13119745008
Hard Link Bytes:        5748302305
Creation Time:          Fri Jul 10 16:42:12 2015 UTC
Last Modification Time: Fri Jul 10 16:42:35 2015 UTC
Architecture:           x86_64
Product Name:           Microsoft® Windows® Operating System
Edition ID:             CoreN
Installation Type:      Client
HAL:                    acpiapic
Product Type:           WinNT
Product Suite:          Terminal Server
Languages:              de-DE
Default Language:       de-DE
System Root:            WINDOWS
Major Version:          10
Minor Version:          0
Build:                  10240
Service Pack Build:     16384
Service Pack Level:     0
Flags:                  CoreN
WIMBoot compatible:     no
"""


WIM_INFO_WIN11 = """
WIM Information:
----------------
Path:           install.wim
GUID:           0xce35b4fd1961994d840f371c26c44d93
Version:        68864
Image Count:    10
Compression:    LZX
Chunk Size:     32768 bytes
Part Number:    1/1
Boot Index:     0
Size:           4691546479 bytes
Attributes:     Relative path junction

Available Images:
-----------------
Index:                  1
Name:                   Windows 11 Education
Description:            Windows 11 Education
Display Name:           Windows 11 Education
Display Description:    Windows 11 Education
Directory Count:        23285
File Count:             104336
Total Bytes:            16509227097
Hard Link Bytes:        7343709159
Creation Time:          Sat Aug 06 09:27:06 2022 UTC
Last Modification Time: Sat Aug 06 09:50:55 2022 UTC
Architecture:           x86_64
Product Name:           Microsoft® Windows® Operating System
Edition ID:             Education
Installation Type:      Client
Product Type:           WinNT
Product Suite:          Terminal Server
Languages:              de-DE
Default Language:       de-DE
System Root:            WINDOWS
Major Version:          10
Minor Version:          0
Build:                  22621
Service Pack Build:     382
Service Pack Level:     0
Flags:                  Education
WIMBoot compatible:     no

Index:                  2
Name:                   Windows 11 Education N
Description:            Windows 11 Education N
Display Name:           Windows 11 Education N
Display Description:    Windows 11 Education N
Directory Count:        22586
File Count:             99181
Total Bytes:            15856937140
Hard Link Bytes:        7073218382
Creation Time:          Sat Aug 06 09:29:32 2022 UTC
Last Modification Time: Sat Aug 06 09:51:15 2022 UTC
Architecture:           x86_64
Product Name:           Microsoft® Windows® Operating System
Edition ID:             EducationN
Installation Type:      Client
Product Type:           WinNT
Product Suite:          Terminal Server
Languages:              de-DE
Default Language:       de-DE
System Root:            WINDOWS
Major Version:          10
Minor Version:          0
Build:                  22621
Service Pack Build:     382
Service Pack Level:     0
Flags:                  EducationN
WIMBoot compatible:     no

Index:                  3
Name:                   Windows 11 Enterprise
Description:            Windows 11 Enterprise
Display Name:           Windows 11 Enterprise
Display Description:    Windows 11 Enterprise
Directory Count:        23285
File Count:             104341
Total Bytes:            16509351612
Hard Link Bytes:        7343709159
Creation Time:          Sat Aug 06 09:37:47 2022 UTC
Last Modification Time: Sat Aug 06 09:51:34 2022 UTC
Architecture:           x86_64
Product Name:           Microsoft® Windows® Operating System
Edition ID:             Enterprise
Installation Type:      Client
Product Type:           WinNT
Product Suite:          Terminal Server
Languages:              de-DE
Default Language:       de-DE
System Root:            WINDOWS
Major Version:          10
Minor Version:          0
Build:                  22621
Service Pack Build:     382
Service Pack Level:     0
Flags:                  Enterprise
WIMBoot compatible:     no

Index:                  4
Name:                   Windows 11 Enterprise N
Description:            Windows 11 Enterprise N
Display Name:           Windows 11 Enterprise N
Display Description:    Windows 11 Enterprise N
Directory Count:        22586
File Count:             99178
Total Bytes:            15856861105
Hard Link Bytes:        7073218382
Creation Time:          Sat Aug 06 09:23:16 2022 UTC
Last Modification Time: Sat Aug 06 09:51:52 2022 UTC
Architecture:           x86_64
Product Name:           Microsoft® Windows® Operating System
Edition ID:             EnterpriseN
Installation Type:      Client
Product Type:           WinNT
Product Suite:          Terminal Server
Languages:              de-DE
Default Language:       de-DE
System Root:            WINDOWS
Major Version:          10
Minor Version:          0
Build:                  22621
Service Pack Build:     382
Service Pack Level:     0
Flags:                  EnterpriseN
WIMBoot compatible:     no

Index:                  5
Name:                   Windows 11 Pro
Description:            Windows 11 Pro
Display Name:           Windows 11 Pro
Display Description:    Windows 11 Pro
Directory Count:        23285
File Count:             104332
Total Bytes:            16507300701
Hard Link Bytes:        7343709159
Creation Time:          Sat Aug 06 09:18:25 2022 UTC
Last Modification Time: Sat Aug 06 09:52:12 2022 UTC
Architecture:           x86_64
Product Name:           Microsoft® Windows® Operating System
Edition ID:             Professional
Installation Type:      Client
Product Type:           WinNT
Product Suite:          Terminal Server
Languages:              de-DE
Default Language:       de-DE
System Root:            WINDOWS
Major Version:          10
Minor Version:          0
Build:                  22621
Service Pack Build:     382
Service Pack Level:     0
Flags:                  Professional
WIMBoot compatible:     no

Index:                  6
Name:                   Windows 11 Pro N
Description:            Windows 11 Pro N
Display Name:           Windows 11 Pro N
Display Description:    Windows 11 Pro N
Directory Count:        22586
File Count:             99176
Total Bytes:            15857883527
Hard Link Bytes:        7073218382
Creation Time:          Sat Aug 06 09:18:50 2022 UTC
Last Modification Time: Sat Aug 06 09:52:30 2022 UTC
Architecture:           x86_64
Product Name:           Microsoft® Windows® Operating System
Edition ID:             ProfessionalN
Installation Type:      Client
Product Type:           WinNT
Product Suite:          Terminal Server
Languages:              de-DE
Default Language:       de-DE
System Root:            WINDOWS
Major Version:          10
Minor Version:          0
Build:                  22621
Service Pack Build:     382
Service Pack Level:     0
Flags:                  ProfessionalN
WIMBoot compatible:     no

Index:                  7
Name:                   Windows 11 Pro Education
Description:            Windows 11 Pro Education
Display Name:           Windows 11 Pro Education
Display Description:    Windows 11 Pro Education
Directory Count:        23285
File Count:             104334
Total Bytes:            16509177307
Hard Link Bytes:        7343709159
Creation Time:          Sat Aug 06 09:22:51 2022 UTC
Last Modification Time: Sat Aug 06 09:52:49 2022 UTC
Architecture:           x86_64
Product Name:           Microsoft® Windows® Operating System
Edition ID:             ProfessionalEducation
Installation Type:      Client
Product Type:           WinNT
Product Suite:          Terminal Server
Languages:              de-DE
Default Language:       de-DE
System Root:            WINDOWS
Major Version:          10
Minor Version:          0
Build:                  22621
Service Pack Build:     382
Service Pack Level:     0
Flags:                  ProfessionalEducation
WIMBoot compatible:     no

Index:                  8
Name:                   Windows 11 Pro Education N
Description:            Windows 11 Pro Education N
Display Name:           Windows 11 Pro Education N
Display Description:    Windows 11 Pro Education N
Directory Count:        22586
File Count:             99179
Total Bytes:            15856886450
Hard Link Bytes:        7073218382
Creation Time:          Sat Aug 06 09:25:20 2022 UTC
Last Modification Time: Sat Aug 06 09:53:07 2022 UTC
Architecture:           x86_64
Product Name:           Microsoft® Windows® Operating System
Edition ID:             ProfessionalEducationN
Installation Type:      Client
Product Type:           WinNT
Product Suite:          Terminal Server
Languages:              de-DE
Default Language:       de-DE
System Root:            WINDOWS
Major Version:          10
Minor Version:          0
Build:                  22621
Service Pack Build:     382
Service Pack Level:     0
Flags:                  ProfessionalEducationN
WIMBoot compatible:     no

Index:                  9
Name:                   Windows 11 Pro for Workstations
Description:            Windows 11 Pro for Workstations
Display Name:           Windows 11 Pro for Workstations
Display Description:    Windows 11 Pro for Workstations
Directory Count:        23285
File Count:             104335
Total Bytes:            16509202202
Hard Link Bytes:        7343709159
Creation Time:          Sat Aug 06 09:24:59 2022 UTC
Last Modification Time: Sat Aug 06 09:53:26 2022 UTC
Architecture:           x86_64
Product Name:           Microsoft® Windows® Operating System
Edition ID:             ProfessionalWorkstation
Installation Type:      Client
Product Type:           WinNT
Product Suite:          Terminal Server
Languages:              de-DE
Default Language:       de-DE
System Root:            WINDOWS
Major Version:          10
Minor Version:          0
Build:                  22621
Service Pack Build:     382
Service Pack Level:     0
Flags:                  ProfessionalWorkstation
WIMBoot compatible:     no

Index:                  10
Name:                   Windows 11 Pro N for Workstations
Description:            Windows 11 Pro N for Workstations
Display Name:           Windows 11 Pro N for Workstations
Display Description:    Windows 11 Pro N for Workstations
Directory Count:        22586
File Count:             99180
Total Bytes:            15856911795
Hard Link Bytes:        7073218382
Creation Time:          Sat Aug 06 09:27:28 2022 UTC
Last Modification Time: Sat Aug 06 09:53:44 2022 UTC
Architecture:           x86_64
Product Name:           Microsoft® Windows® Operating System
Edition ID:             ProfessionalWorkstationN
Installation Type:      Client
Product Type:           WinNT
Product Suite:          Terminal Server
Languages:              de-DE
Default Language:       de-DE
System Root:            WINDOWS
Major Version:          10
Minor Version:          0
Build:                  22621
Service Pack Build:     382
Service Pack Level:     0
Flags:                  ProfessionalWorkstationN
WIMBoot compatible:     no
"""


WIM_INFO_WINPE = """
WIM Information:
----------------
Path:           /var/lib/opsi/depot/win10-x64/installfiles/sources/boot.wim
GUID:           0xb88b1859ce8ec4439a00cddb45d1a3ac
Version:        68864
Image Count:    2
Compression:    LZX
Chunk Size:     32768 bytes
Part Number:    1/1
Boot Index:     2
Size:           272122522 bytes
Attributes:     Relative path junction

Available Images:
-----------------
Index:                  1
Name:                   Microsoft Windows PE (x64)
Description:            Microsoft Windows PE (x64)
Directory Count:        3292
File Count:             14348
Total Bytes:            1459721171
Hard Link Bytes:        589269424
Creation Time:          Fri Jul 10 15:45:49 2015 UTC
Last Modification Time: Fri Jul 10 16:32:44 2015 UTC
Architecture:           x86_64
Product Name:           Microsoft® Windows® Operating System
Edition ID:             WindowsPE
Installation Type:      WindowsPE
Product Type:           WinNT
Languages:              de-DE
Default Language:       de-DE
System Root:            WINDOWS
Major Version:          10
Minor Version:          0
Build:                  10240
Service Pack Build:     16384
Service Pack Level:     0
Flags:                  9
WIMBoot compatible:     no

Index:                  2
Name:                   Microsoft Windows Setup (x64)
Description:            Microsoft Windows Setup (x64)
Directory Count:        3317
File Count:             14771
Total Bytes:            1643001841
Hard Link Bytes:        666470678
Creation Time:          Fri Jul 10 15:46:04 2015 UTC
Last Modification Time: Fri Jul 10 16:32:45 2015 UTC
Architecture:           x86_64
Product Name:           Microsoft® Windows® Operating System
Edition ID:             WindowsPE
Installation Type:      WindowsPE
Product Type:           WinNT
Languages:              de-DE
Default Language:       de-DE
System Root:            WINDOWS
Major Version:          10
Minor Version:          0
Build:                  10240
Service Pack Build:     16384
Service Pack Level:     0
Flags:                  2
WIMBoot compatible:     no
"""


def test_wim_info() -> None:
	class Process:
		stdout = ""

		def get_stdout_lines(self, errors: Literal["ignore", "replace", "strict"] = "replace") -> list[str]:
			return self.stdout.splitlines()

	with patch("opsi.archive.wim._wim.run_command", PropertyMock(return_value=Process())):
		Process.stdout = WIM_INFO_WIN10
		info = wim_info("fake.wim")
		assert info == WIMInfo(
			guid="292286177a0f97458bb3bb4ea4f590f8",
			version=68864,
			part_number=1,
			total_parts=1,
			image_count=2,
			chunk_size=32768,
			boot_index=0,
			size=3391478970,
			compression="LZX",
			images=[
				WIMImageInfo(
					index=1,
					name="Windows 10 Pro N",
					directory_count=19175,
					file_count=91744,
					creation_time=datetime(2015, 7, 10, 16, 37, 14, tzinfo=UTC),
					last_modification_time=datetime(2015, 7, 10, 16, 37, 49, tzinfo=UTC),
					total_bytes=13147213334,
					hard_link_bytes=5789415254,
					wimboot_compatible=False,
					description="Windows 10 Pro N",
					display_description="Windows 10 Pro N",
					display_name="Windows 10 Pro N",
					windows_info=WIMImageWindowsInfo(
						architecture="x86_64",
						product_name="Microsoft® Windows® Operating System",
						edition_id="ProfessionalN",
						installation_type="Client",
						product_type="WinNT",
						product_suite="Terminal Server",
						hal="acpiapic",
						languages=["de-DE"],
						default_language="de-DE",
						system_root="WINDOWS",
						major_version=10,
						minor_version=0,
						build=10240,
						service_pack_build=16384,
						service_pack_level=0,
					),
				),
				WIMImageInfo(
					index=2,
					name="Windows 10 Home N",
					directory_count=19059,
					file_count=91075,
					creation_time=datetime(2015, 7, 10, 16, 42, 12, tzinfo=UTC),
					last_modification_time=datetime(2015, 7, 10, 16, 42, 35, tzinfo=UTC),
					total_bytes=13119745008,
					hard_link_bytes=5748302305,
					wimboot_compatible=False,
					description="Windows 10 Home N",
					display_description="Windows 10 Home N",
					display_name="Windows 10 Home N",
					windows_info=WIMImageWindowsInfo(
						architecture="x86_64",
						product_name="Microsoft® Windows® Operating System",
						edition_id="CoreN",
						installation_type="Client",
						product_type="WinNT",
						product_suite="Terminal Server",
						hal="acpiapic",
						languages=["de-DE"],
						default_language="de-DE",
						system_root="WINDOWS",
						major_version=10,
						minor_version=0,
						build=10240,
						service_pack_build=16384,
						service_pack_level=0,
					),
				),
			],
		)

		Process.stdout = WIM_INFO_WIN11
		info = wim_info("fake.wim")
		assert info
		assert info.guid == "ce35b4fd1961994d840f371c26c44d93"
		assert info.version == 68864
		assert len(info.images) == 10

		Process.stdout = WIM_INFO_WINPE
		info = wim_info("fake.wim")
		assert info
		assert info.guid == "b88b1859ce8ec4439a00cddb45d1a3ac"
		assert info.version == 68864
		assert len(info.images) == 2
		for image in info.images:
			assert image.windows_info
			assert image.windows_info.architecture == "x86_64"
			assert image.windows_info.product_name == "Microsoft® Windows® Operating System"
			assert image.windows_info.edition_id == "WindowsPE"
			assert image.windows_info.installation_type == "WindowsPE"
			assert image.windows_info.product_type == "WinNT"


@pytest.fixture
def small_wim(tmp_path: Path) -> Path:
	source = tmp_path / "source"
	(source / "Windows" / "System32").mkdir(parents=True)
	(source / "Windows" / "System32" / "ntoskrnl.exe").write_bytes(os.urandom(64 * 1024))
	(source / "Users").mkdir()
	wim_file = tmp_path / "small.wim"
	wim_capture(source, wim_file, image_name="image name", image_description=None)
	return wim_file


@pytest.mark.skipif(bool(WIMLIB_ERROR), reason=WIMLIB_ERROR)
def test_wim_verify_accepts_intact_file(small_wim: Path) -> None:
	wim_verify(small_wim)
	wim_verify(str(small_wim))


@pytest.mark.skipif(bool(WIMLIB_ERROR), reason=WIMLIB_ERROR)
def test_wim_verify_raises_for_damaged_file(small_wim: Path) -> None:
	data = bytearray(small_wim.read_bytes())
	# The file data is stored uncompressed right after the 208 byte header, random data does not compress
	data[4096] ^= 0xFF
	small_wim.write_bytes(data)

	with pytest.raises(ProcessError):
		wim_verify(small_wim)


@pytest.mark.skipif(bool(WIMLIB_ERROR), reason=WIMLIB_ERROR)
def test_wim_verify_raises_for_file_that_is_not_a_wim(tmp_path: Path) -> None:
	not_a_wim = tmp_path / "not.wim"
	not_a_wim.write_text("opsi")

	with pytest.raises(ProcessError):
		wim_verify(not_a_wim)
	with pytest.raises(ProcessError):
		wim_verify(tmp_path / "missing.wim")


@pytest.mark.skipif(bool(WIMLIB_ERROR), reason=WIMLIB_ERROR)
@pytest.mark.parametrize(
	("path", "expected"),
	[
		("Windows/System32/ntoskrnl.exe", True),
		("/Windows/System32/ntoskrnl.exe", True),
		("Windows/System32", True),
		("Users", True),
		("Windows/System32/missing.exe", False),
		("ProgramData", False),
	],
)
def test_wim_path_exists(small_wim: Path, path: str, expected: bool) -> None:
	assert wim_path_exists(small_wim, path) is expected


@pytest.mark.skipif(bool(WIMLIB_ERROR), reason=WIMLIB_ERROR)
def test_wim_path_exists_raises_for_unusable_input(small_wim: Path, tmp_path: Path) -> None:
	with pytest.raises(ProcessError):
		wim_path_exists(small_wim, "Users", image=2)
	with pytest.raises(ProcessError):
		wim_path_exists(tmp_path / "missing.wim", "Users")


def test_wim_path_exists_uses_image_and_one_file_only() -> None:
	with patch("opsi.archive.wim._wim.run_command") as run:
		run.return_value.exit_code = 0

		assert wim_path_exists("install.wim", "/Windows/", image=3) is True

	assert run.call_args.args[0] == ["wimlib-imagex", "dir", "install.wim", "3", "--path=/Windows", "--one-file-only"]


@pytest.fixture(scope="module")
def big_wim(tmp_path_factory: pytest.TempPathFactory) -> Path:
	base = tmp_path_factory.mktemp("big_wim")
	source = base / "source"
	source.mkdir()
	(source / "big.bin").write_bytes(os.urandom(24 * 1024 * 1024))
	wim_file = base / "big.wim"
	wim_capture(source, wim_file, image_name="image name", image_description=None)
	return wim_file


@pytest.mark.skipif(bool(WIMLIB_ERROR), reason=WIMLIB_ERROR)
@pytest.mark.parametrize("with_callback", [False, True])
def test_wim_apply_extracts_image_to_directory(small_wim: Path, tmp_path: Path, with_callback: bool) -> None:
	target = tmp_path / "target"
	target.mkdir()

	wim_apply(small_wim, target, progress_callback=(lambda percent, processed_mib, total_mib: None) if with_callback else None)

	assert (target / "Windows" / "System32" / "ntoskrnl.exe").read_bytes() == (
		tmp_path / "source" / "Windows" / "System32" / "ntoskrnl.exe"
	).read_bytes()
	assert (target / "Users").is_dir()


@pytest.mark.skipif(bool(WIMLIB_ERROR), reason=WIMLIB_ERROR)
def test_wim_apply_reports_increasing_progress_up_to_100(big_wim: Path, tmp_path: Path) -> None:
	target = tmp_path / "target"
	target.mkdir()
	progress: list[tuple[int, int, int]] = []

	def on_progress(percent: int, processed_mib: int, total_mib: int) -> None:
		progress.append((percent, processed_mib, total_mib))

	wim_apply(big_wim, target, progress_callback=on_progress)

	assert len(progress) > 2
	percents = [percent for percent, _, _ in progress]
	assert percents == sorted(set(percents))
	assert {total_mib for _, _, total_mib in progress} == {24}
	processed = [processed_mib for _, processed_mib, _ in progress]
	assert processed == sorted(processed)
	assert progress[-1] == (100, 24, 24)
	assert (target / "big.bin").stat().st_size == 24 * 1024 * 1024


@pytest.mark.skipif(bool(WIMLIB_ERROR), reason=WIMLIB_ERROR)
@pytest.mark.parametrize("with_callback", [False, True])
def test_wim_apply_raises_for_missing_image_or_file(small_wim: Path, tmp_path: Path, with_callback: bool) -> None:
	callback = (lambda percent, processed_mib, total_mib: None) if with_callback else None

	with pytest.raises(ProcessError):
		wim_apply(small_wim, tmp_path / "target", image=2, progress_callback=callback)
	with pytest.raises(ProcessError):
		wim_apply(tmp_path / "missing.wim", tmp_path / "target", progress_callback=callback)


@pytest.mark.skipif(bool(WIMLIB_ERROR), reason=WIMLIB_ERROR)
def test_wim_apply_stops_and_raises_if_the_callback_fails(big_wim: Path, tmp_path: Path) -> None:
	target = tmp_path / "target"
	target.mkdir()

	def callback(percent: int, processed_mib: int, total_mib: int) -> None:
		raise ValueError("stop")

	with pytest.raises(ValueError, match="stop"):
		wim_apply(big_wim, target, progress_callback=callback)


def test_wim_apply_uses_image_and_target() -> None:
	with patch("opsi.archive.wim._wim.run_command") as run:
		wim_apply("install.wim", "/mnt/target", image=3)

	assert run.call_args.args[0] == ["wimlib-imagex", "apply", "install.wim", "3", "/mnt/target"]


@pytest.mark.parametrize(
	("line", "expected"),
	[
		("Extracting file data: 5 MiB of 28 MiB (18%) done", (18, 5, 28)),
		("Extracting file data: 1 GiB of 2 GiB (50%) done", (50, 1024, 2048)),
		("Extracting file data: 3000 bytes of 3000 bytes (100%) done", (100, 0, 0)),
		("Extracting file data: 2048 KiB of 4096 KiB (50%) done", (50, 2, 4)),
		("Extracting file data: 1 TiB of 2 TiB (50%) done", (50, 1024**2, 2 * 1024**2)),
		("Extracting file data: 5 MiB of 28 MiB (150%) done", (100, 5, 28)),
	],
)
def test_wim_apply_converts_the_units_of_progress_lines(line: str, expected: tuple[int, int, int]) -> None:
	received: list[tuple[int, int, int]] = []

	def on_progress(percent: int, processed_mib: int, total_mib: int) -> None:
		received.append((percent, processed_mib, total_mib))

	with patch("opsi.archive.wim._wim.Process") as process_class:
		process = process_class.return_value.__enter__.return_value
		process.read_stdout_text.side_effect = [line, ""]
		process.is_running.return_value = False

		wim_apply("install.wim", "/mnt/target", progress_callback=on_progress)

	assert received == [expected]


def test_wim_apply_reports_each_percentage_once_and_starts_the_process_for_live_output() -> None:
	received: list[tuple[int, int, int]] = []

	def on_progress(percent: int, processed_mib: int, total_mib: int) -> None:
		received.append((percent, processed_mib, total_mib))

	with patch("opsi.archive.wim._wim.Process") as process_class:
		process = process_class.return_value.__enter__.return_value
		process.read_stdout_text.side_effect = [
			"Extracting file data: 1 MiB of 4 MiB (25%) done",
			"Extracting file data: 1 MiB of 4 MiB (25%) done",
			"Extracting file data: 2 MiB of 4 MiB (50%) done",
			"",
		]
		process.is_running.return_value = False

		wim_apply("install.wim", "/mnt/target", image=2, progress_callback=on_progress)

	assert received == [(25, 1, 4), (50, 2, 4)]
	assert process_class.call_args.kwargs == {
		"command": ["wimlib-imagex", "apply", "install.wim", "2", "/mnt/target"],
		"timeout": 8 * 3600,
		"carriage_return_ends_line": True,
	}


def test_wim_apply_stops_the_process_if_the_callback_raises() -> None:
	def on_progress(percent: int, processed_mib: int, total_mib: int) -> None:
		raise ValueError("stop")

	with patch("opsi.archive.wim._wim.Process") as process_class:
		process = process_class.return_value.__enter__.return_value
		process.read_stdout_text.return_value = "Extracting file data: 1 MiB of 4 MiB (25%) done"

		with pytest.raises(ValueError, match="stop"):
			wim_apply("install.wim", "/mnt/target", progress_callback=on_progress)

	process.stop.assert_called_once_with()


@pytest.mark.skipif(bool(WIMLIB_ERROR), reason=WIMLIB_ERROR)
def test_wim_capture(tmp_path: Path) -> None:
	wim_file = tmp_path / "test.wim"
	source = tmp_path / "source"
	(source / "testdir1").mkdir(parents=True)
	(source / "testdir2").mkdir()
	(source / "testfile1").write_text("opsi", newline="")
	(source / "testdir1" / "testfile2").write_text("opsi", newline="")
	wim_capture(
		tmp_path, wim_file, image_name="image name", image_description="image description", boot=True, dereference=True, unix_data=True
	)
	assert wim_file.exists()

	info = wim_info(wim_file)
	assert info.boot_index == 1
	assert len(info.guid) == 32
	assert info.image_count == 1
	assert info.part_number == 1
	assert info.total_parts == 1
	assert info.size > 0
	assert len(info.images) == 1

	img = info.images[0]
	assert img.index == 1
	assert img.name == "image name"
	assert img.description == "image description"
	assert img.directory_count == 4
	assert img.file_count == 2
	assert img.hard_link_bytes == 0
	print(img.creation_time.tzinfo)
	assert abs((img.creation_time - datetime.now(tz=UTC)).total_seconds()) < 10
	assert abs((img.last_modification_time - datetime.now(tz=UTC)).total_seconds()) < 10
	assert abs((img.last_modification_time - datetime.now(tz=UTC)).total_seconds()) < 10

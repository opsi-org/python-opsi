# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
Tests for product icons of opsi packages.
"""

import struct
import zlib
from pathlib import Path
from shutil import copy

import pytest
from blake3 import blake3

from opsi.logging import LOG_WARNING
from opsi.opsi.package import (
	PRODUCT_ICON_MAX_SIZE,
	OpsiPackage,
	ProductIconError,
	create_product_icon,
	get_png_info,
)
from opsi.opsi.service.model.object import ProductIcon
from opsi.system.file.temp import TempDir
from opsi.testing.helper import log_stream

TEST_DATA = Path("tests") / "data" / "opsipackage"


def png_chunk(chunk_type: bytes, body: bytes = b"") -> bytes:
	return struct.pack(">I", len(body)) + chunk_type + body + struct.pack(">I", zlib.crc32(chunk_type + body))


def make_png(width: int = 256, height: int = 256, *, animated: bool = False, with_idat: bool = True, with_iend: bool = True) -> bytes:
	data = b"\x89PNG\r\n\x1a\n"
	data += png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
	if animated:
		data += png_chunk(b"acTL", struct.pack(">II", 1, 0))
	if with_idat:
		data += png_chunk(b"IDAT", zlib.compress((b"\x00" + b"\x00" * width * 4) * height))
	if with_iend:
		data += png_chunk(b"IEND")
	return data


def write_package_source(base_dir: Path, icon: bytes | None = None, icon_name: str = "icon.png") -> None:
	(base_dir / "OPSI").mkdir()
	(base_dir / "CLIENT_DATA").mkdir()
	copy(TEST_DATA / "control.toml", base_dir / "OPSI")
	if icon is not None:
		(base_dir / "OPSI" / icon_name).write_bytes(icon)


def test_get_png_info() -> None:
	data = make_png(256, 256)
	info = get_png_info(data)
	assert info.width == 256
	assert info.height == 256
	assert info.size == len(data)
	assert info.hash == blake3(data).hexdigest()


@pytest.mark.parametrize("dimension", (128, 512))
def test_get_png_info_dimension_limits(dimension: int) -> None:
	assert get_png_info(make_png(dimension, dimension)).width == dimension


@pytest.mark.parametrize(
	"data, match",
	(
		(b"", "not a PNG"),
		(b"GIF89a" + b"\x00" * 100, "not a PNG"),
		(make_png(127, 127), "dimensions must be between"),
		(make_png(513, 513), "dimensions must be between"),
		(make_png(256, 128), "must be square"),
		(make_png(animated=True), "Animated"),
		(make_png(with_idat=False), "incomplete"),
		(make_png(with_iend=False), "incomplete"),
		(make_png()[:-20], "truncated"),
		(make_png()[:20], "truncated"),
		(make_png() + b"\x00" * PRODUCT_ICON_MAX_SIZE, "too large"),
		(b"\x89PNG\r\n\x1a\n" + png_chunk(b"IDAT", b"\x00") + png_chunk(b"IEND"), "no valid header"),
	),
)
def test_get_png_info_invalid(data: bytes, match: str) -> None:
	with pytest.raises(ProductIconError, match=match):
		get_png_info(data)


def test_get_png_info_invalid_checksum() -> None:
	data = bytearray(make_png())
	# CRC of the IHDR chunk
	data[29] ^= 0xFF
	with pytest.raises(ProductIconError, match="invalid checksum"):
		get_png_info(bytes(data))


def test_create_product_icon() -> None:
	data = make_png(256, 256)
	icon = create_product_icon("product1", "1.0", "2", data)
	assert isinstance(icon, ProductIcon)
	assert icon.getIdent() == "product1;1.0;2;default;image/png"
	assert (icon.width, icon.height, icon.size) == (256, 256, len(data))
	assert icon.hash == blake3(data).hexdigest()
	assert icon.getRawData() == data

	with pytest.raises(ProductIconError):
		create_product_icon("product1", "1.0", "2", b"no png")


def test_package_with_icon() -> None:
	data = make_png()
	with TempDir() as temp_dir:
		write_package_source(temp_dir, data)
		package_archive = OpsiPackage().create_package_archive(temp_dir, destination=temp_dir)

		package = OpsiPackage(package_archive)
		assert [icon.getIdent() for icon in package.product_icons] == ["localboot_new;42.0;1337;default;image/png"]
		assert package.product_icons[0].getRawData() == data

		with TempDir() as result_dir:
			OpsiPackage().extract_package_archive(package_archive, result_dir)
			assert (result_dir / "OPSI" / "icon.png").read_bytes() == data


def test_package_without_icon() -> None:
	with TempDir() as temp_dir:
		write_package_source(temp_dir)
		package_archive = OpsiPackage().create_package_archive(temp_dir, destination=temp_dir)
		assert OpsiPackage(package_archive).product_icons == []


def test_extract_package_with_new_product_id_renames_icons() -> None:
	with TempDir() as temp_dir:
		write_package_source(temp_dir, make_png())
		package_archive = OpsiPackage().create_package_archive(temp_dir, destination=temp_dir)

		package = OpsiPackage(package_archive)
		with TempDir() as result_dir:
			package.extract_package_archive(package_archive, result_dir, new_product_id="renamed_product")
		assert package.product.id == "renamed_product"
		assert [icon.getIdent() for icon in package.product_icons] == ["renamed_product;42.0;1337;default;image/png"]


@pytest.mark.parametrize("icon", (b"no png", make_png(64, 64), make_png(animated=True)))
def test_create_package_invalid_icon(icon: bytes) -> None:
	with TempDir() as temp_dir:
		write_package_source(temp_dir, icon)
		with pytest.raises(ValueError, match="Invalid product icon"):
			OpsiPackage().create_package_archive(temp_dir, destination=temp_dir)
		assert not list(temp_dir.glob("*.opsi"))


def test_create_package_invalid_icon_in_custom_dir() -> None:
	with TempDir() as temp_dir:
		write_package_source(temp_dir, make_png())
		(temp_dir / "OPSI.custom").mkdir()
		copy(TEST_DATA / "control.toml", temp_dir / "OPSI.custom")
		(temp_dir / "OPSI.custom" / "icon.png").write_bytes(b"no png")
		with pytest.raises(ValueError, match="Invalid product icon"):
			OpsiPackage().create_package_archive(temp_dir, destination=temp_dir, custom_name="custom")


def test_create_package_unsupported_icon_file_is_ignored() -> None:
	data = make_png()
	with TempDir() as temp_dir:
		write_package_source(temp_dir, data)
		(temp_dir / "OPSI" / "icon.svg").write_text("<svg/>", encoding="utf-8")
		with log_stream(LOG_WARNING, format="%(message)s") as stream:
			package_archive = OpsiPackage().create_package_archive(temp_dir, destination=temp_dir)
			package = OpsiPackage(package_archive)
		assert "icon.svg" in stream.getvalue()
		assert [icon.mediaType for icon in package.product_icons] == ["image/png"]


@pytest.mark.parametrize("icon", (b"no png", make_png(64, 64), make_png() + b"\x00" * PRODUCT_ICON_MAX_SIZE))
def test_read_product_icons_ignores_invalid_icon(icon: bytes) -> None:
	# Packages built by tools without icon support can contain any icon.png
	with TempDir() as temp_dir:
		write_package_source(temp_dir, icon)
		package = OpsiPackage()
		package.find_and_parse_control_file(temp_dir / "OPSI")
		with log_stream(LOG_WARNING, format="%(message)s") as stream:
			package.read_product_icons(temp_dir / "OPSI")
		assert package.product_icons == []
		assert "Ignoring invalid icon of product 'localboot_new'" in stream.getvalue()

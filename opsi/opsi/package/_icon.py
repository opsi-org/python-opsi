# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
Product icons of opsi packages.

A package can contain the product icon as `icon.png` in the `OPSI` directory.
"""

import struct
import zlib
from dataclasses import dataclass
from pathlib import Path

from blake3 import blake3

from opsi.opsi.service.model.object import ProductIcon

PRODUCT_ICON_FILE_NAME = "icon.png"
PRODUCT_ICON_FILE_PATTERN = "icon*"
PRODUCT_ICON_DEFAULT_VARIANT = "default"
PRODUCT_ICON_MEDIA_TYPE_PNG = "image/png"
PRODUCT_ICON_MIN_DIMENSION = 128
PRODUCT_ICON_MAX_DIMENSION = 512
PRODUCT_ICON_MAX_SIZE = 256 * 1024

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_IHDR_LENGTH = 13


class ProductIconError(ValueError):
	"""
	The product icon does not meet the requirements.
	"""


@dataclass(frozen=True, slots=True)
class PngInfo:
	width: int
	height: int
	size: int
	hash: str


def get_png_info(data: bytes) -> PngInfo:
	"""
	Validate PNG data against the product icon requirements and return its properties.

	Checks the structure of the file (signature, chunks and checksums), rejects animated PNGs
	and verifies size and dimensions. The image data itself is not decoded.
	Raises `ProductIconError` if the requirements are not met.
	"""
	size = len(data)
	if size > PRODUCT_ICON_MAX_SIZE:
		raise ProductIconError(f"Icon is too large ({size} bytes, maximum {PRODUCT_ICON_MAX_SIZE} bytes)")
	if not data.startswith(_PNG_SIGNATURE):
		raise ProductIconError("Icon is not a PNG file")

	width = height = 0
	has_data = False
	has_end = False
	first_chunk = True
	pos = len(_PNG_SIGNATURE)
	while pos < size and not has_end:
		if pos + 8 > size:
			raise ProductIconError("Icon is truncated")
		(length,) = struct.unpack(">I", data[pos : pos + 4])
		chunk_type = data[pos + 4 : pos + 8]
		body_start = pos + 8
		body_end = body_start + length
		if body_end + 4 > size:
			raise ProductIconError("Icon is truncated")
		(crc,) = struct.unpack(">I", data[body_end : body_end + 4])
		if zlib.crc32(data[pos + 4 : body_end]) != crc:
			raise ProductIconError(f"Icon has an invalid checksum in chunk '{chunk_type.decode('latin-1')}'")

		if first_chunk:
			if chunk_type != b"IHDR" or length != _PNG_IHDR_LENGTH:
				raise ProductIconError("Icon has no valid header")
			width, height = struct.unpack(">II", data[body_start : body_start + 8])
			first_chunk = False
		elif chunk_type == b"acTL":
			raise ProductIconError("Animated icons are not supported")
		elif chunk_type == b"IDAT":
			has_data = True
		elif chunk_type == b"IEND":
			has_end = True
		pos = body_end + 4

	if not has_data or not has_end:
		raise ProductIconError("Icon is incomplete")
	if width != height:
		raise ProductIconError(f"Icon must be square, but is {width}x{height} pixels")
	if not PRODUCT_ICON_MIN_DIMENSION <= width <= PRODUCT_ICON_MAX_DIMENSION:
		raise ProductIconError(
			f"Icon dimensions must be between {PRODUCT_ICON_MIN_DIMENSION} and {PRODUCT_ICON_MAX_DIMENSION} pixels, but are {width}x{height}"
		)

	return PngInfo(width=width, height=height, size=size, hash=blake3(data).hexdigest())


def create_product_icon(
	product_id: str,
	product_version: str,
	package_version: str,
	data: bytes,
	variant: str = PRODUCT_ICON_DEFAULT_VARIANT,
) -> ProductIcon:
	"""
	Create a `ProductIcon` from PNG data.
	Raises `ProductIconError` if the data does not meet the requirements.
	"""
	info = get_png_info(data)
	return ProductIcon(
		productId=product_id,
		productVersion=product_version,
		packageVersion=package_version,
		variant=variant,
		mediaType=PRODUCT_ICON_MEDIA_TYPE_PNG,
		width=info.width,
		height=info.height,
		size=info.size,
		hash=info.hash,
		data=data,
	)


def read_icon_file(path: Path) -> bytes:
	"""
	Read an icon file, rejecting files that are too large before reading them.
	Raises `ProductIconError` if the file does not meet the requirements.
	"""
	size = path.stat().st_size
	if size > PRODUCT_ICON_MAX_SIZE:
		raise ProductIconError(f"Icon is too large ({size} bytes, maximum {PRODUCT_ICON_MAX_SIZE} bytes)")
	return path.read_bytes()


def find_unknown_icon_files(opsi_dir: Path) -> list[Path]:
	"""
	Find files in the `OPSI` directory that look like icons, but are not supported.
	"""
	return sorted(path for path in opsi_dir.glob(PRODUCT_ICON_FILE_PATTERN) if path.is_file() and path.name != PRODUCT_ICON_FILE_NAME)

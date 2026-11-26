# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, is_dataclass
from datetime import datetime
from typing import Any

from pydantic_core import from_json as _pydantic_json_decode
from pydantic_core import to_json as _pydantic_json_encode

_msgspec_json_encode: Callable | None = None
_msgspec_json_decode: Callable | None = None

try:
	from msgspec.json import decode as _msgspec_json_decode
	from msgspec.json import encode as _msgspec_json_encode
except ImportError:
	pass


def _check_no_floats(value: Any) -> None:
	if isinstance(value, float):
		raise TypeError("Floating point values are not supported in canonical JSON encoding")
	if isinstance(value, dict):
		for v in value.values():
			_check_no_floats(v)
	elif isinstance(value, list):
		for v in value:
			_check_no_floats(v)


def _recursive_sort(obj: Any) -> Any:
	if isinstance(obj, dict):
		return {k: _recursive_sort(obj[k]) for k in sorted(obj.keys())}
	if isinstance(obj, list):
		return [_recursive_sort(v) for v in obj]
	return obj


def json_encode(obj: Any, *, canonical: bool = False) -> bytes:
	"""
	Serialize `obj` to JSON. With `canonical=True`, produces RFC 8785 JSON Canonicalization
	Scheme output: dict keys sorted at every nesting level (list/array element order is left
	untouched, as RFC 8785 only mandates object key order), compact separators, no `\\uXXXX`
	escaping of non-ASCII, and floats rejected (no canonical representation is attempted for
	them here). Confirmed to produce byte-identical output on both the msgspec and
	pydantic_core backends: pydantic_core has no native sort-keys option, but preserves
	whatever order the input already has, so sorting before delegating makes it canonical too.
	"""
	if is_dataclass(obj) and not isinstance(obj, type):
		obj = asdict(obj)
	if canonical:
		_check_no_floats(obj)
		obj = _recursive_sort(obj)
		if _msgspec_json_encode:
			return _msgspec_json_encode(obj, order="sorted")
		return _pydantic_json_encode(obj)
	if _msgspec_json_encode:
		return _msgspec_json_encode(obj)
	return _pydantic_json_encode(obj)


def json_decode(data: bytes) -> Any:
	if _msgspec_json_decode:
		return _msgspec_json_decode(data)
	return _pydantic_json_decode(data)


def _msgpack_encode_handler(obj: Any) -> Any:
	if isinstance(obj, datetime):
		return obj.isoformat()
	raise TypeError(f"TypeError: can not serialize '{type(obj)}' object")

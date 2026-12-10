# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

from opsi.file.ini._ini import (
	INIFile,
	IniParseError,
	get_option,
	has_option,
	has_section,
	list_options,
	list_sections,
	open,
	remove_option,
	remove_section,
	set_option,
)

__all__ = [
	"INIFile",
	"IniParseError",
	"get_option",
	"has_option",
	"has_section",
	"list_options",
	"list_sections",
	"open",
	"remove_option",
	"remove_section",
	"set_option",
]

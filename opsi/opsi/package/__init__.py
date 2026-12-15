# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

from opsi.archive import ArchiveCompression
from opsi.opsi.package._associated_files import (
	PackageContentFileEntry,
	PackageContentFileEntryType,
	create_package_content_file,
	create_package_md5_file,
	create_package_zsync_file,
	parse_package_content_file,
)
from opsi.opsi.package._control_file_handling import create_product_dependencies
from opsi.opsi.package._icon import (
	PRODUCT_ICON_DEFAULT_VARIANT,
	PRODUCT_ICON_FILE_NAME,
	PRODUCT_ICON_MAX_DIMENSION,
	PRODUCT_ICON_MAX_SIZE,
	PRODUCT_ICON_MEDIA_TYPE_PNG,
	PRODUCT_ICON_MIN_DIMENSION,
	PngInfo,
	ProductIconError,
	create_product_icon,
	get_png_info,
)
from opsi.opsi.package._open import PackageVerificationError, open_package_archive
from opsi.opsi.package._package import (
	OpsiPackage,
	PackageDependency,
	package_data_from_archive,
)
from opsi.opsi.package._repo_meta import (
	RepoMetaMetadataFileType,
	RepoMetaPackage,
	RepoMetaPackageCollection,
	RepoMetaPackageCompatibility,
	RepoMetaPackageDependency,
	RepoMetaProductDependency,
	RepoMetaRepository,
)
from opsi.opsi.package._signing import (
	RemovedSignatureEntry,
	add_signature_to_package,
	read_package_signature_file,
	remove_signature_entries,
	sign_package_archive,
	verify_package_archive,
)

__all__ = [
	"PRODUCT_ICON_DEFAULT_VARIANT",
	"PRODUCT_ICON_FILE_NAME",
	"PRODUCT_ICON_MAX_DIMENSION",
	"PRODUCT_ICON_MAX_SIZE",
	"PRODUCT_ICON_MEDIA_TYPE_PNG",
	"PRODUCT_ICON_MIN_DIMENSION",
	"ArchiveCompression",
	"OpsiPackage",
	"PackageContentFileEntry",
	"PackageContentFileEntryType",
	"PackageDependency",
	"PackageVerificationError",
	"PngInfo",
	"ProductIconError",
	"RemovedSignatureEntry",
	"RepoMetaMetadataFileType",
	"RepoMetaPackage",
	"RepoMetaPackageCollection",
	"RepoMetaPackageCompatibility",
	"RepoMetaPackageDependency",
	"RepoMetaProductDependency",
	"RepoMetaRepository",
	"add_signature_to_package",
	"create_package_content_file",
	"create_package_md5_file",
	"create_package_zsync_file",
	"create_product_dependencies",
	"create_product_icon",
	"get_png_info",
	"open_package_archive",
	"package_data_from_archive",
	"parse_package_content_file",
	"read_package_signature_file",
	"remove_signature_entries",
	"sign_package_archive",
	"verify_package_archive",
]

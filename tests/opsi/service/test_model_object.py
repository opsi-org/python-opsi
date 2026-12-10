# This file is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2020-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
test_objects
"""

import json
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, cast

import pytest
from pydantic_core import PydanticSerializationError

from opsi.opsi.service.model.object import (
	Entity,
	decode_ident,
	deserialize,
	from_json,
	get_backend_method_prefix,
	get_foreign_id_attributes,
	get_possible_class_attributes,
	mandatory_constructor_args,
	objects_differ,
	serialize,
	to_json,
)
from opsi.opsi.service.model.object._object import (
	AuditLogAuthenticationFailureReason,
	AuditLogAuthenticationLogoutReason,
	AuditLogEventType,
)

object_classes = []
pre_globals = list(globals())
from opsi.opsi.service.model.object import (
	AuditHardware,
	AuditHardwareOnHost,
	AuditLog,
	AuditLogAuthentication,
	AuditLogConfig,
	AuditLogProductActionRequest,
	AuditSoftware,
	AuditSoftwareOnClient,
	AuditSoftwareToLicensePool,
	BaseObject,
	BoolConfig,
	BoolProductProperty,
	ConcurrentSoftwareLicense,
	Config,
	ConfigState,
	Group,
	Host,
	HostGroup,
	LicenseContract,
	LicenseOnClient,
	LicensePool,
	LocalbootProduct,
	NetbootProduct,
	ObjectToGroup,
	OEMSoftwareLicense,
	OpsiClient,
	OpsiConfigserver,
	OpsiDepotserver,
	Product,
	ProductDependency,
	ProductGroup,
	ProductIcon,
	ProductOnClient,
	ProductOnDepot,
	ProductProperty,
	ProductPropertyState,
	Relationship,
	RetailSoftwareLicense,
	SoftwareLicense,
	SoftwareLicenseToLicensePool,
	UnicodeConfig,
	UnicodeProductProperty,
	User,
	VolumeSoftwareLicense,
)

object_classes = [_obj for _name, _obj in dict(globals()).items() if _name not in pre_globals and _name != "pre_globals"]


def test_object_classes() -> None:
	objs = (
		User("testuser", "2023-01-01 07:07:07", "2023-01-01 08:08:08", "totp_active", "Q23E3B6XN5MTTPV67LL7EVNZHPZO6XN7"),
		AuditLog(
			id=1,
			created="2026-06-17 12:13:14",
			eventType="authentication.login.succeeded",
			username="testuser",
			actorType="user",
			actorId="testuser",
			clientAddress="127.0.0.1",
			userAgent="agent",
			message="Login succeeded",
		),
		Host("test.dom.tld", "desc", "notes", "00:01:02:03:04:05", "172.16.1.1", "inv001", "9f3f1c96-1821-413c-b850-0507a17c7e47"),
		OpsiClient(
			"client.dom.tld",
			"12345678901234567890123456789011",
			"desc",
			"notes",
			"00:01:02:03:04:05",
			"172.16.1.1",
			"inv001",
			"password",
			"2021-01-01",
			"2021-01-02",
			"1357b107-caa0-470e-bea1-20dc1f70e7dc",
		),
		OpsiDepotserver(
			"depot.dom.tld",
			"12345678901234567890123456789022",
			"file:///depot",
			"smb://depot/share",
			"webdavs://depot:4447/depot",
			"file:///repo",
			"webdavs://depot:4447/repository",
			"desc",
			"notes",
			"00:01:02:03:04:06",
			"192.168.1.1",
			"inv_asdf",
			"10.10.0.0/16",
			10000,
			False,
			"master.dom.tld",
			"file:///workbench",
			"webdavs://depot:4447/workbench",
			"5dde4b72-7e6d-4976-8616-f055c0d1b4a5",
		),
		OpsiConfigserver(
			"opsi.dom.tld",
			"12345678901234567890123456789033",
			"file:///depot",
			"smb://depot/share",
			"webdavs://opsi:4447/depot",
			"file:///repo",
			"webdavs://opsi:4447/repository",
			"desc",
			"notes",
			"00:01:02:03:04:07",
			"192.168.2.1",
			"xyz",
			"10.10.0.0/16",
			10000,
			True,
			None,
			"file:///workbench",
			"webdavs://opsi:4447/workbench",
			"cef40529-9167-4f02-9545-b57a87a16b96",
		),
		Config("config.id", "description", ["1", "2", "3"], ["1", "2"], True, True),
		UnicodeConfig("unicodeconfig.id", "description", ["x", "y"], ["y"], False, False),
		BoolConfig("boolconfig.id", "desc"),
		ConfigState("config.id", "depot.dom.tld", ["1"]),
		Product(
			"product1",
			"1.0",
			"1",
			"Product 1",
			True,
			"setup",
			"uninst",
			"update",
			"always",
			"once",
			"custom",
			"login",
			100,
			"desc",
			"advice",
			"changelog",
			["cls1", "cls2"],
			["swid1", "swid2"],
		),
		LocalbootProduct(
			"locproduct1",
			"1.1k",
			"2",
			"Loc Product 1",
			True,
			"setup",
			"uninst",
			"update",
			"always",
			"once",
			"custom",
			"login",
			0,
			"---",
			"advice",
			"changelog",
			["cls11", "cls12"],
			["swid11", "swid12"],
		),
		NetbootProduct(
			"netproduct1",
			"21H1",
			"3",
			"Net Product 1",
			True,
			"setup",
			"uninst",
			"update",
			"always",
			"once",
			"custom",
			0,
			"---",
			"advice",
			"changelog",
			["cls11", "cls12"],
			["swid11", "swid12"],
			"pxetempl1",
		),
		ProductProperty("product1", "1.0", "1", "prop_id", "desc", ["a", "b"], ["a"], True, True),
		UnicodeProductProperty("product1", "1.0", "1", "unicode_prop_id", "desc", ["a2", "b2"], ["a2"], True, True),
		BoolProductProperty("product1", "1.0", "1", "bool_prop_id", "desc", [True]),
		ProductDependency("product1", "1.0", "1", "setup", "product2", "2.0", "2", "setup", None, "after"),
		ProductIcon("product1", "1.0", "1", "default", "image/png", 256, 256, 3, "abc123", "YWJj"),
		ProductOnDepot("product1", "LocalbootProduct", "1.0", "1", "depot.dom.tld", False),
		ProductOnClient(
			"product1",
			"LocalbootProduct",
			"client.dom.tld",
			"installed",
			"installed",
			"setup",
			"setup",
			"installing 10%",
			"failed",
			"1.0",
			"1",
			"2021-01-01",
			2,
			"cache",
			"cached",
			"1.0-1",
			"info",
		),
		ProductPropertyState("product1", "prop1", "client.dom.tld", ["x"]),
		Group("group1", "desc", "notes", "parentgroup"),
		HostGroup("hgroup", "description", "notes", "parentg"),
		ProductGroup("pgroup", "p desc", "p note", "pparent"),
		ObjectToGroup("HostGroup", "hgroup", "client.dom.tld"),
		LicenseContract("licontract1", "desc", "notes", "partner", "2020-01-01", "2021-12-01", "2025-01-01"),
		SoftwareLicense("lic1", "licontract1", 1, "client.dom.tld", "2021-12-01"),
		RetailSoftwareLicense("retlic1", "licontract1", 1, "client.dom.tld", "2023-12-01"),
		OEMSoftwareLicense("oemlic1", "licontract1", 1, "client.dom.tld", "2025-12-01"),
		VolumeSoftwareLicense("collic1", "licontract1", 100, "client.dom.tld", "2029-12-01"),
		ConcurrentSoftwareLicense("conlic1", "licontract1", 1, "client.dom.tld", "2020-12-01"),
		LicensePool("licpool1", "desc", ["prod1", "prod2"]),
		AuditSoftwareToLicensePool("sname", "1.0", "sub", "en", "x64", "licpool1"),
		SoftwareLicenseToLicensePool("lic1", "licpool1", "123123213"),
		LicenseOnClient("lic1", "licpool1", "client.dom.tld", "123", "notes"),
		AuditSoftware("sname", "1.0", "sub", "en", "x64", "sw1", "disp1", "1.0", 10000, False),
		AuditSoftwareOnClient(
			"sname",
			"1.0",
			"sub",
			"en",
			"x64",
			"client.dom.tld",
			"uninst",
			"binname",
			"2020-01-01",
			"2021-01-01",
			1,
			100,
			"2020-01-01",
			"123123",
		),
		AuditHardware("BASE_BOARD"),
		AuditHardwareOnHost("BASE_BOARD", "client.dom.tld"),
	)
	for obj in objs:
		assert str(obj)
		assert obj.sub_classes is not None
		assert obj.foreign_id_attributes is not None
		assert obj.backend_method_prefix is not None
		assert obj.foreign_id_attributes is not None
		assert obj.getIdentAttributes()
		assert isinstance(obj.getIdent(), str)
		assert isinstance(obj.getIdent("unicode"), str)
		assert isinstance(obj.getIdent("str"), str)
		assert isinstance(obj.getIdent("list"), list)
		assert isinstance(obj.getIdent("tuple"), tuple)
		assert isinstance(obj.getIdent("dict"), dict)
		assert isinstance(obj.getIdent("hash"), dict)

		assert obj.getType()
		assert obj.to_json()

		_dict = obj.to_hash()
		for attr, value in _dict.items():
			if attr == "type":
				continue
			getter = getattr(obj, f"get{attr[0].upper()}{attr[1:]}")
			assert getter() == value
			setter = getattr(obj, f"set{attr[0].upper()}{attr[1:]}")
			if value is not None:
				setter(value)

		if not isinstance(obj, (Entity, Relationship)):
			raise TypeError(f"wrong type: {type(obj)}")

		_class = obj.__class__

		for key in dir(_class):
			if isinstance(getattr(_class, key), property):
				assert getattr(obj, key)

		assert isinstance(obj.serialize(), dict)

		_class.fromHash(_dict)
		_dict.pop("type", None)
		assert isinstance(_class.fromHash(_dict), _class)
		assert isinstance(_class.from_json(json.dumps(_dict)), _class)

		obj.update(obj.clone())
		with pytest.raises(TypeError):
			obj.update({"wrong": "type"})  # ty: ignore[invalid-argument-type]
		obj.emptyValues()
		obj.setDefaults()

		obj.setGeneratedDefault(True)
		assert obj.isGeneratedDefault()

		obj.setGeneratedDefault(False)
		assert not obj.isGeneratedDefault()


def test_get_possible_class_attributes() -> None:
	assert get_possible_class_attributes(Host) == {
		"masterDepotId",
		"depotLocalUrl",
		"repositoryRemoteUrl",
		"description",
		"created",
		"inventoryNumber",
		"notes",
		"oneTimePassword",
		"isMasterDepot",
		"id",
		"lastSeen",
		"maxBandwidth",
		"hardwareAddress",
		"networkAddress",
		"repositoryLocalUrl",
		"opsiHostKey",
		"ipAddress",
		"depotWebdavUrl",
		"depotRemoteUrl",
		"type",
		"workbenchRemoteUrl",
		"workbenchLocalUrl",
		"systemUUID",
	}

	class Test(Entity):
		sub_classes: dict[str, type] = {}  # noqa: RUF012

		def __init__(no_self: Any, arg: Any) -> None:
			pass

	assert get_possible_class_attributes(Test) == {"no_self", "arg", "type"}


def test_get_foreign_id_attributes() -> None:
	assert get_foreign_id_attributes(Host) == ["objectId", "hostId"]


def test_get_backend_method_prefix() -> None:
	assert get_backend_method_prefix(Host) == "host"


@pytest.mark.parametrize(
	"cls, value, expected, exc",
	(
		(
			ProductOnClient,
			{"ident": ["product", "LocalbootProduct", "client1.dom.tld"]},
			{"productId": "product", "productType": "LocalbootProduct", "clientId": "client1.dom.tld"},
			None,
		),
		(
			ProductOnClient,
			{"ident": ("product", "LocalbootProduct", "client1.dom.tld")},
			{"productId": "product", "productType": "LocalbootProduct", "clientId": "client1.dom.tld"},
			None,
		),
		(
			ProductOnClient,
			{"ident": "product;LocalbootProduct;client1.dom.tld"},
			{"productId": "product", "productType": "LocalbootProduct", "clientId": "client1.dom.tld"},
			None,
		),
		(ProductOnClient, {"ident": "product;LocalbootProduct;client1.dom.tld;invalid"}, None, ValueError),
	),
)
def test_decode_ident(cls: type[BaseObject], value: dict, expected: dict | None, exc: type[Exception] | None) -> None:
	if exc:
		with pytest.raises(exc):
			decode_ident(cls, value)
	else:
		result = decode_ident(cls, value)
		# print(result)
		assert result == expected


CONFIG_SERVER1 = vars(
	OpsiConfigserver(
		id="configserver1.test.invalid",
		opsiHostKey="71234545689056789012123678901234",
		depotLocalUrl="file:///var/lib/opsi/depot",
		depotRemoteUrl="smb://configserver1/opsi_depot",
		repositoryLocalUrl="file:///var/lib/opsi/repository",
		repositoryRemoteUrl="webdavs://configserver1:4447/repository",
		description="The configserver",
		notes="Config 1",
		hardwareAddress=None,
		ipAddress=None,
		inventoryNumber="00000000001",
		networkAddress="192.168.1.0/24",
		maxBandwidth=10000,
	)
)


def test_product_on_client_cache_attributes() -> None:
	poc = ProductOnClient("product1", "LocalbootProduct", "client.dom.tld")
	assert (poc.cacheRequest, poc.cacheStatus, poc.cacheVersion, poc.cacheInfo) == (None, None, None, None)

	poc = ProductOnClient(
		"product1", "LocalbootProduct", "client.dom.tld", cacheRequest="cache", cacheStatus="cached", cacheVersion="1.0-1", cacheInfo="info"
	)
	assert (poc.getCacheRequest(), poc.getCacheStatus(), poc.getCacheVersion(), poc.getCacheInfo()) == ("cache", "cached", "1.0-1", "info")
	assert ProductOnClient.from_dict(poc.to_dict()).to_dict() == poc.to_dict()

	# Data of a server that does not know the attributes
	old_data = {"productId": "product1", "productType": "LocalbootProduct", "clientId": "client.dom.tld", "actionRequest": "setup"}
	poc = ProductOnClient.from_dict(old_data)
	assert (poc.cacheRequest, poc.cacheStatus, poc.cacheVersion, poc.cacheInfo) == (None, None, None, None)

	# The ident does not change
	assert poc.getIdentAttributes() == ("productId", "productType", "clientId")


@pytest.mark.parametrize("kwargs", ({"cacheRequest": "cached"}, {"cacheStatus": "cache"}, {"cacheVersion": "1.0"}))
def test_product_on_client_cache_attributes_reject_invalid_values(kwargs: dict[str, Any]) -> None:
	with pytest.raises(ValueError):
		ProductOnClient("product1", "LocalbootProduct", "client.dom.tld", **kwargs)


def test_product_on_client_cache_info_is_truncated() -> None:
	poc = ProductOnClient("product1", "LocalbootProduct", "client.dom.tld", cacheInfo="x" * 300)
	assert poc.cacheInfo == "x" * 255


def test_product_on_client_cache_attributes_distinguish_empty_string_and_none() -> None:
	# An empty string resets an attribute when an object is updated, None and a missing attribute leave it unchanged
	poc = ProductOnClient("product1", "LocalbootProduct", "client.dom.tld", cacheRequest="", cacheStatus="", cacheVersion="", cacheInfo="")
	assert (poc.cacheRequest, poc.cacheStatus, poc.cacheVersion, poc.cacheInfo) == ("", "", "", "")
	poc = ProductOnClient.from_dict(poc.to_dict())
	assert (poc.cacheRequest, poc.cacheStatus, poc.cacheVersion, poc.cacheInfo) == ("", "", "", "")

	poc = ProductOnClient(
		"product1", "LocalbootProduct", "client.dom.tld", cacheRequest=None, cacheStatus=None, cacheVersion=None, cacheInfo=None
	)
	assert (poc.cacheRequest, poc.cacheStatus, poc.cacheVersion, poc.cacheInfo) == (None, None, None, None)


def test_object_hash() -> None:
	config_server1 = OpsiConfigserver(**CONFIG_SERVER1)
	config_server2 = OpsiConfigserver(**CONFIG_SERVER1)
	assert hash(config_server1) == hash(config_server2)


def test_object_to_str() -> None:
	config_server1 = OpsiConfigserver(**CONFIG_SERVER1)
	_str = str(config_server1)
	assert _str.startswith("<OpsiConfigserver")


def test_objects_differ() -> None:
	config_server1 = OpsiConfigserver(**CONFIG_SERVER1)
	config_server2 = OpsiConfigserver(**CONFIG_SERVER1)
	assert not objects_differ(config_server1, config_server2)

	assert objects_differ(config_server1, None)

	config_server2.setDescription("123")
	assert objects_differ(config_server1, config_server2)
	assert not objects_differ(config_server1, config_server2, exclude_attributes=["description"])

	config_server2.description = 123  # ty: ignore[invalid-assignment]
	assert objects_differ(config_server1, config_server2)

	config_server1.description = {"test": 1}  # ty: ignore[invalid-assignment]
	config_server2.description = {"test": 1, "test2": 2}  # ty: ignore[invalid-assignment]
	assert objects_differ(config_server1, config_server2)

	config_server1.description = {"test": 1}  # ty: ignore[invalid-assignment]
	config_server2.description = {"test": 2}  # ty: ignore[invalid-assignment]
	assert objects_differ(config_server1, config_server2)

	config_server1.description = ["test"]  # ty: ignore[invalid-assignment]
	config_server2.description = ["test", "test2"]  # ty: ignore[invalid-assignment]
	assert objects_differ(config_server1, config_server2)

	config_server1.description = ["test", "test1"]  # ty: ignore[invalid-assignment]
	config_server2.description = ["test", "test2"]  # ty: ignore[invalid-assignment]
	assert objects_differ(config_server1, config_server2)

	config_server1.description = ["test", "test2"]  # ty: ignore[invalid-assignment]
	config_server2.description = ["test", "test2", "test3"]  # ty: ignore[invalid-assignment]
	assert objects_differ(config_server1, config_server2)


def test_comparing_config_server_to_other_object_with_same_settings() -> None:
	config_server1 = OpsiConfigserver(**CONFIG_SERVER1)
	config_server2 = OpsiConfigserver(**CONFIG_SERVER1)
	assert config_server1 == config_server2


def test_comparing_configserver_to_depotserver_fails() -> None:
	assert OpsiConfigserver(**CONFIG_SERVER1) != OpsiDepotserver(**CONFIG_SERVER1)


def test_comparing_config_server_to_some_dict_fails() -> None:
	assert OpsiConfigserver(**CONFIG_SERVER1) != {"test": 123}


PRODUCT2 = vars(
	LocalbootProduct(
		id="product2",
		name="Product 2",
		productVersion="2.0",
		packageVersion="test",
		licenseRequired=False,
		setupScript="setup.ins",
		uninstallScript="uninstall.ins",
		updateScript="update.ins",
		alwaysScript=None,
		onceScript=None,
		priority=0,
		description=None,
		advice="",
		productClassIds=["localboot-products"],
		windowsSoftwareIds=["{98723-7898adf2-287aab}", "xxxxxxxx"],
	)
)


def test_comparing_two_localboot_products_with_same_settings() -> None:
	assert LocalbootProduct(**PRODUCT2) == LocalbootProduct(**PRODUCT2)


def test_object_empty_values() -> None:
	product = LocalbootProduct(**PRODUCT2)
	product.emptyValues()
	mand = mandatory_constructor_args(LocalbootProduct)
	mand.append("type")
	for attr, val in product.to_hash().items():
		if attr not in mand:
			assert val is None


def test_object_update() -> None:
	product1 = LocalbootProduct(**PRODUCT2)
	product2 = LocalbootProduct(**PRODUCT2)
	product2.setDescription("NEW DESCRIPTION")
	product2.setAdvice("NEW ADVICE")

	product1.update(product2)
	assert product1.description == product2.description
	assert product1.advice == product2.advice
	assert not objects_differ(product1, product2)

	product2.description = None
	product1.update(product2, updateWithNoneValues=False)
	assert product2.description is None
	assert product1.description == "NEW DESCRIPTION"

	product1.update(product2, updateWithNoneValues=True)
	assert product2.description is None
	assert product1.description is None


def test_from_hash() -> None:
	product1 = LocalbootProduct(**PRODUCT2)
	_hash = PRODUCT2.copy()
	product2 = LocalbootProduct.fromHash(_hash)
	assert not objects_differ(product1, product2)

	del _hash["productVersion"]
	with pytest.raises(TypeError):
		LocalbootProduct.fromHash(_hash)

	with pytest.raises(TypeError, match=r"missing 2 required positional arguments: 'productVersion' and 'packageVersion'"):
		LocalbootProduct.fromHash({"id": "p1"})

	with pytest.raises(TypeError, match=r"missing 1 required positional argument: 'objectId'"):
		ConfigState.fromHash({"configId": "c1"})


@pytest.mark.parametrize(
	"description, expected",
	[(None, None), ("", None), ("Build server agent", "Build server agent")],
)
def test_user_description(description: str | None, expected: str | None) -> None:
	user = User(id="a.b", description=description)
	assert user.getDescription() == expected
	assert user.description == expected

	user2 = User.fromHash(user.to_hash())
	assert user2.description == expected
	assert not objects_differ(user, user2)


def test_user_description_default_and_setter() -> None:
	user = User(id="a.b")
	assert user.description is None
	assert user.to_hash()["description"] is None

	user.setDescription("text")
	assert user.description == "text"
	user.setDescription("")
	assert user.description is None


def test_clone() -> None:
	product1 = LocalbootProduct(**PRODUCT2)
	product2 = product1.clone(identOnly=False)
	assert not objects_differ(product1, product2)

	product2 = product1.clone(identOnly=True)
	assert objects_differ(product1, product2)
	for attr in product1.getIdentAttributes():
		if attr != "type":
			assert getattr(product1, attr) == getattr(product2, attr)


def test_serialize() -> None:
	product1 = LocalbootProduct(**PRODUCT2)
	_hash = product1.to_hash()
	res = product1.serialize()
	_hash["ident"] = product1.getIdent("str")
	assert _hash == res

	class TestEnum(StrEnum):
		VAL1 = "value1"

	@dataclass
	class TestDataclass:
		attr1: str
		attr2: int
		attr3: bool
		attr4: TestEnum

	assert serialize([TestDataclass("test", 123, True, TestEnum.VAL1)], deep=True) == [
		{"attr1": "test", "attr2": 123, "attr3": True, "attr4": "value1"}
	]


@pytest.mark.parametrize(
	"obj,json_exc",
	(
		(Product("test-prod", "2.0", "3", windowsSoftwareIds=["123", "abc"]), None),
		({"ident": ["product", "LocalbootProduct", "client1.dom.tld"]}, None),
		("string", None),
		(Exception("test"), (TypeError, PydanticSerializationError)),
		(123, None),
		(None, None),
		([1, "b", {"x": "y"}], None),
	),
)
def test_serialize_deserialize(obj: Any, json_exc: type[Exception] | None) -> None:
	assert obj == deserialize(serialize(obj))
	if json_exc:
		with pytest.raises(json_exc):
			to_json(obj)
	else:
		assert obj == from_json(to_json(obj))
		assert obj == from_json(to_json(obj).encode("utf-8"))


def test_deserialize_error() -> None:
	with pytest.raises(ValueError):
		deserialize({"type": "LocalbootProduct", "id": "--invalid id--", "productVersion": "1", "packageVersion": "2"})


def test_audit_log_authentication_from_dict_filters_unknown_fields_and_coerces_values() -> None:
	authentication = AuditLogAuthentication.from_dict(
		{
			"authMethods": "password",
			"failureReason": "invalid_credentials",
			"logoutReason": "session_expired",
			"ignored": "value",
		}
	)

	assert authentication.authMethods == ["password"]
	assert authentication.failureReason == AuditLogAuthenticationFailureReason.INVALID_CREDENTIALS
	assert authentication.logoutReason == AuditLogAuthenticationLogoutReason.SESSION_EXPIRED
	assert not hasattr(authentication, "ignored")


def test_audit_log_authentication_from_dict_falls_back_to_unknown_reasons() -> None:
	authentication = AuditLogAuthentication.from_dict(
		{
			"failureReason": 401,
			"logoutReason": "timeout",
		}
	)

	assert authentication.failureReason == AuditLogAuthenticationFailureReason.UNKNOWN
	assert authentication.logoutReason == AuditLogAuthenticationLogoutReason.UNKNOWN


def test_audit_log_client_product_action_request_from_dict_filters_unknown_fields_and_coerces_values() -> None:
	client_product_action_request = AuditLogProductActionRequest.from_dict(
		{
			"productId": "TestProduct1",
			"actionRequest": "undefined",
			"ignored": "value",
		}
	)

	assert client_product_action_request.productId == "testproduct1"
	assert client_product_action_request.actionRequest == "none"
	assert not hasattr(client_product_action_request, "ignored")


def test_audit_log_config_from_dict_filters_unknown_fields_and_coerces_values() -> None:
	audit_log_config = AuditLogConfig.from_dict(
		{
			"configId": "ClientConfig.Depot.Id",
			"scope": "default",
			"newValue": ("depot1.opsi.test",),
			"ignored": "value",
		}
	)

	assert audit_log_config.configId == "clientconfig.depot.id"
	assert audit_log_config.scope == "default"
	assert audit_log_config.newValue == ["depot1.opsi.test"]
	assert not hasattr(audit_log_config, "ignored")


def test_audit_log_serializes_nested_authentication_dict() -> None:
	audit_log = AuditLog(
		id=7,
		created="2026-06-17 12:13:14",
		eventType="authentication.login.failed",
		username="Admin",
		actorType="user",
		actorId="Admin",
		clientAddress="127.0.0.1",
		userAgent="test-agent",
		message="Login failed",
		authentication={"authMethods": ["password", "totp"], "failureReason": 401, "ignored": "value"},
	)

	assert audit_log.id == "7"
	assert audit_log.created == "2026-06-17 12:13:14"
	assert audit_log.username == "admin"
	assert audit_log.clientAddress == "127.0.0.1"
	assert audit_log.getIdent() == "7"
	assert audit_log.eventType == AuditLogEventType.AUTHENTICATION_LOGIN_FAILED
	assert isinstance(audit_log.authentication, AuditLogAuthentication)
	assert audit_log.authentication.authMethods == ["password", "totp"]
	assert audit_log.authentication.failureReason == AuditLogAuthenticationFailureReason.UNKNOWN
	assert audit_log.to_hash()["authentication"] == {"authMethods": ["password", "totp"], "failureReason": "unknown", "logoutReason": None}
	assert "id=7" in str(audit_log)
	assert "eventType='authentication.login.failed'" in str(audit_log)
	assert "username='admin'" in str(audit_log)


def test_audit_log_serializes_nested_client_product_action_request_dict() -> None:
	audit_log = AuditLog(
		id=8,
		created="2026-06-17 12:13:14",
		eventType="client.product.action_request",
		username="Admin",
		actorType="user",
		actorId="Admin",
		clientAddress="127.0.0.1",
		userAgent="test-agent",
		hostId="CLIENT.test.invalid",
		message="Action request changed",
		productActionRequest={
			"productId": "TestProduct1",
			"actionRequest": "setup",
			"ignored": "value",
		},
	)

	assert audit_log.eventType == AuditLogEventType.CLIENT_PRODUCT_ACTION_REQUEST
	assert isinstance(audit_log.productActionRequest, AuditLogProductActionRequest)
	assert audit_log.hostId == "client.test.invalid"
	assert audit_log.productActionRequest.productId == "testproduct1"
	assert audit_log.productActionRequest.actionRequest == "setup"
	assert audit_log.to_hash()["productActionRequest"] == {
		"productId": "testproduct1",
		"actionRequest": "setup",
	}
	assert "eventType='client.product.action_request'" in str(audit_log)


def test_audit_log_serializes_nested_config_dict() -> None:
	audit_log = AuditLog(
		id=9,
		created="2026-06-17 12:13:14",
		eventType="config.value.set",
		username="Admin",
		actorType="user",
		actorId="Admin",
		hostId="CLIENT.test.invalid",
		message="Config changed",
		config={
			"configId": "ClientConfig.Depot.Id",
			"scope": "client",
			"newValue": ["depot1.opsi.test"],
			"ignored": "value",
		},
	)

	assert audit_log.eventType == AuditLogEventType.CONFIG_VALUE_SET
	assert isinstance(audit_log.config, AuditLogConfig)
	assert audit_log.config.configId == "clientconfig.depot.id"
	assert audit_log.config.scope == "client"
	assert audit_log.config.newValue == ["depot1.opsi.test"]
	assert audit_log.to_hash()["config"] == {
		"configId": "clientconfig.depot.id",
		"scope": "client",
		"newValue": ["depot1.opsi.test"],
	}
	assert "eventType='config.value.set'" in str(audit_log)


@pytest.mark.parametrize(
	("event_type", "expected_event_type"),
	(
		("client.terminal.open", AuditLogEventType.CLIENT_TERMINAL_OPEN),
		("client.terminal.close", AuditLogEventType.CLIENT_TERMINAL_CLOSE),
		("server.terminal.open", AuditLogEventType.SERVER_TERMINAL_OPEN),
		("server.terminal.close", AuditLogEventType.SERVER_TERMINAL_CLOSE),
	),
)
def test_audit_log_terminal_event_types_are_supported(event_type: str, expected_event_type: AuditLogEventType) -> None:
	audit_log = AuditLog(eventType=event_type)

	assert audit_log.eventType == expected_event_type
	assert audit_log.to_hash()["eventType"] == event_type
	assert f"eventType='{event_type}'" in str(audit_log)


@pytest.mark.parametrize(
	("event_type", "expected_event_type"),
	(
		("config.value.set", AuditLogEventType.CONFIG_VALUE_SET),
		("config.value.deleted", AuditLogEventType.CONFIG_VALUE_DELETED),
	),
)
def test_audit_log_config_event_types_are_supported(event_type: str, expected_event_type: AuditLogEventType) -> None:
	audit_log = AuditLog(eventType=event_type)

	assert audit_log.eventType == expected_event_type
	assert audit_log.to_hash()["eventType"] == expected_event_type.value
	assert f"eventType='{expected_event_type.value}'" in str(audit_log)


def test_audit_log_unknown_event_type_falls_back_to_unknown() -> None:
	audit_log = AuditLog(eventType="not.a.known.event")

	assert audit_log.eventType == AuditLogEventType.UNKNOWN
	assert audit_log.to_hash()["eventType"] == "unknown"
	assert "eventType='unknown'" in str(audit_log)


def test_audit_log_deserialize_creates_nested_authentication() -> None:
	audit_log = deserialize(
		{
			"type": "AuditLog",
			"id": 42,
			"eventType": "authentication.logout",
			"username": "admin",
			"authentication": {"authMethods": ["session"], "logoutReason": 123},
		}
	)

	assert isinstance(audit_log, AuditLog)
	assert audit_log.id == "42"
	assert audit_log.eventType == AuditLogEventType.AUTHENTICATION_LOGOUT
	assert isinstance(audit_log.authentication, AuditLogAuthentication)
	assert audit_log.authentication.authMethods == ["session"]
	assert audit_log.authentication.logoutReason == AuditLogAuthenticationLogoutReason.UNKNOWN
	assert audit_log.to_hash()["authentication"] == {"authMethods": ["session"], "failureReason": None, "logoutReason": "unknown"}


def test_audit_log_deserialize_creates_nested_client_product_action_request() -> None:
	audit_log = deserialize(
		{
			"type": "AuditLog",
			"id": 43,
			"eventType": "client.product.action_request",
			"username": "admin",
			"hostId": "CLIENT.test.invalid",
			"productActionRequest": {
				"productId": "TestProduct1",
				"actionRequest": "undefined",
			},
		}
	)

	assert isinstance(audit_log, AuditLog)
	assert audit_log.id == "43"
	assert audit_log.eventType == AuditLogEventType.CLIENT_PRODUCT_ACTION_REQUEST
	assert isinstance(audit_log.productActionRequest, AuditLogProductActionRequest)
	assert audit_log.hostId == "client.test.invalid"
	assert audit_log.productActionRequest.productId == "testproduct1"
	assert audit_log.productActionRequest.actionRequest == "none"
	assert audit_log.to_hash()["productActionRequest"] == {
		"productId": "testproduct1",
		"actionRequest": "none",
	}


def test_object_fom_json() -> None:
	json_data = '{"type": "LocalbootProduct", "id": "product1", "productVersion": "1", "packageVersion": "2"}'
	res = from_json(json_data)
	assert isinstance(res, LocalbootProduct)

	res = from_json(json_data, prevent_object_creation=True)
	assert isinstance(res, dict)

	json_data = '{"id": "product1", "productVersion": "1", "packageVersion": "2"}'
	res = from_json(json_data, object_type="LocalbootProduct")
	assert isinstance(res, LocalbootProduct)


def test_set_defaults() -> None:
	product1 = LocalbootProduct(**PRODUCT2)
	product1.emptyValues()
	product1.setDefaults()
	assert product1.customScript == ""
	assert product1.priority == 0


def test_multivalue_unicode_config_with_unicode() -> None:
	config = UnicodeConfig(
		id="python-opsi.test",
		description="Something from the OPSI forums.",
		possibleValues=["Neutron Gerätetechnik GmbH", "Neutron Mikroelektronik GmbH"],
		defaultValues=["Neutron Mikroelektronik GmbH"],
	)

	assert config.possibleValues and "Neutron Gerätetechnik GmbH" in config.possibleValues
	assert config.possibleValues and "Neutron Mikroelektronik GmbH" in config.possibleValues


AUDIT_HARDWARE_ON_HOST1 = vars(
	AuditHardwareOnHost(
		hostId="client.test.local",
		hardwareClass="COMPUTER_SYSTEM",
		description="Description for auditHardware",
		vendor="Vendor for auditHardware",
		model="Model for auditHardware",
		serialNumber="843391034-2192",
		systemType="Desktop",
		totalPhysicalMemory=1073741824,
	)
)


def test_audit_hardware_on_host_unicode() -> None:
	audit_hardware_on_host = AuditHardwareOnHost(**AUDIT_HARDWARE_ON_HOST1)
	assert str(audit_hardware_on_host)


def test_audit_hardware_on_host_unicode_with_additionals() -> None:
	audit_hardware_on_host = AuditHardwareOnHost(**AUDIT_HARDWARE_ON_HOST1)
	cast(Any, audit_hardware_on_host).name = "Ünicöde name."
	assert str(audit_hardware_on_host)


def test_getting_helpful_error_message_with_baseclass_relationship() -> None:
	"""
	Error messages for object.fromHash should be helpful.

	If the creation of a new object from a hash fails the resulting error
	message should show what required attributes are missing.
	"""
	with pytest.raises(TypeError) as err:
		ProductDependency.fromHash(
			{
				"productAction": "setup",
				"requirementType": "after",
				"requiredInstallationStatus": "installed",
				"requiredProductId": "mshotfix",
				"product_id": "msservicepack",
				# The following attributes are missing:
				# * productVersion
				# * packageVersion
			}
		)

	# print(err)
	assert "__init__() takes at least 6 arguments (6 given)" not in str(err)
	assert "productVersion" in str(err)
	assert "packageVersion" in str(err)


def test_getting_helpful_error_message_with_baseclass_entity() -> None:
	"""
	Error messages for Product.fromHash should be helpful.

	If the creation of a new object from a hash fails the resulting error
	message should show what required attributes are missing.
	"""
	with pytest.raises(TypeError) as err:
		Product.fromHash(
			{
				"id": "newProduct",
				# The following attributes are missing:
				# * productVersion
				# * packageVersion
			}
		)
	# print(err)
	assert "__init__() takes at least 6 arguments (6 given)" not in str(err)
	assert "productVersion" in str(err)
	assert "packageVersion" in str(err)


def test_get_mandatory_constructor_args_from_constructor_with_no_arguments() -> None:
	class NoArgs(BaseObject):
		def __init__(self) -> None:
			pass

	obj = NoArgs()
	assert mandatory_constructor_args(obj.__class__) == []


def test_get_mandatory_constructor_args_from_constructor_with_only_mandatory_arguments() -> None:
	class OnlyMandatory(BaseObject):
		def __init__(self, arg1: Any, arg2: Any, arg3: Any) -> None:
			pass

	obj = OnlyMandatory(1, 1, 1)
	assert mandatory_constructor_args(obj.__class__) == ["arg1", "arg2", "arg3"]


def test_get_mandatory_constructor_args_from_constructor_with_only_optional_arguments() -> None:
	class OnlyOptional(BaseObject):
		def __init__(self, only: int = 1, optional: int = 2, arguments: Any = None) -> None:
			pass

	obj = OnlyOptional()
	assert mandatory_constructor_args(obj.__class__) == []


def test_get_mandatory_constructor_args_from_constructor_with_mixed_arguments() -> None:
	class MixedArgs(BaseObject):
		def __init__(self, arg1: bool, arg2: bool, kwarg1: int = 0, kwarg2: int = 0) -> None:
			pass

	obj = MixedArgs(True, True)
	assert mandatory_constructor_args(obj.__class__) == ["arg1", "arg2"]


def test_get_mandatory_constructor_args_from_constructor_with_wildcard_arguments() -> None:
	class WildcardOnly(BaseObject):
		def __init__(self, *only: Any) -> None:
			pass

	obj = WildcardOnly("yeah", "great", "thing")
	assert mandatory_constructor_args(obj.__class__) == []


def test_get_mandatory_constructor_args_from_constructor_with_keyword_arguments() -> None:
	class Kwargz(BaseObject):
		def __init__(self, **kwargs: Any) -> None:
			pass

	obj = Kwargz(goand=1, get="asdf", them=[], girl=True)
	assert mandatory_constructor_args(obj.__class__) == []


def test_get_mandatory_constructor_args_from_constructor_with_mixed_with_args_and_kwargs() -> None:
	class KwargzAndMore(BaseObject):
		def __init__(self, crosseyed: bool, heart: bool, *more: Any, **kwargs: Any) -> None:
			pass

	obj = KwargzAndMore(False, True, "some", "more", things="here")
	assert mandatory_constructor_args(obj.__class__) == ["crosseyed", "heart"]


def test_product_name_can_be_very_long() -> None:
	"""
	Namens with a length of more than 128 characters can are supported.
	"""
	product = Product(id="new_prod", name="New Product for Tests", productVersion="1.0", packageVersion="1.0")

	new_name = (
		"This is a very long name with 128 characters to test the creation of long product names that should work now but were limited b4"
	)

	product.setName(new_name)
	name_from_prod = product.getName()
	assert name_from_prod
	assert new_name == name_from_prod
	assert 128 == len(name_from_prod)


@pytest.mark.parametrize("property_class", [ProductProperty, BoolProductProperty, UnicodeProductProperty])
@pytest.mark.parametrize("required_attribute", ["description", "defaultValues"])
def test_product_property_shows_optional_arguments_in_repr(property_class: type, required_attribute: str) -> None:
	additional_param = {required_attribute: [True]}
	prod_prop = property_class("testprod", "1.0", "2", "myproperty", **additional_param)
	rep = repr(prod_prop)
	assert required_attribute in rep
	assert rep.startswith("<")
	assert rep.endswith(">")


@pytest.mark.parametrize("property_class", [ProductProperty, BoolProductProperty, UnicodeProductProperty])
@pytest.mark.parametrize("attribute_name", ["description"])
@pytest.mark.parametrize("attribute_value", ["someText", "", None])
def test_product_property_representation_shows_value_if_filled(
	property_class: type, attribute_name: str, attribute_value: str | None
) -> None:
	attrs = {attribute_name: attribute_value}
	prod_prop = property_class("testprod", "1.0", "2", "myproperty", **attrs)

	rep = repr(prod_prop)
	if attribute_value:
		assert f"{attribute_name}=" in rep
		assert repr(attribute_value) in rep
	else:
		assert f"{attribute_name}=" not in rep
		assert repr(attribute_value) not in rep


@pytest.mark.parametrize("property_class", [ProductProperty, UnicodeProductProperty])
@pytest.mark.parametrize("required_attribute", ["multiValue", "editable", "possibleValues"])
def test_product_property_shows_optional_arguments_in_repr2(property_class: type, required_attribute: str) -> None:
	additional_param = {required_attribute: [True]}
	prod_prop = property_class("testprod", "1.0", "2", "myproperty", **additional_param)
	rep = repr(prod_prop)
	assert required_attribute in rep
	assert rep.startswith("<")
	assert rep.endswith(">")


@pytest.mark.parametrize(
	"test_values",
	[
		[1, 2, 3],
		[False],
		False,
		[True],
		True,
	],
)
def test_product_property_state_show_selected_values(test_values: Any) -> None:
	product_id = "testprod"
	property_id = "myproperty"
	object_id = "testobject.foo.bar"
	state = ProductPropertyState(product_id, property_id, object_id, values=test_values)

	rep = repr(state)
	assert state.__class__.__name__ in rep
	assert product_id in rep
	assert property_id in rep
	assert object_id in rep
	assert "values=" in rep
	assert repr(test_values) in rep
	assert rep.startswith("<")
	assert rep.endswith(">")


def test_hardware_config() -> None:
	with open("tests/data/opsiservice/opsihwaudit.json", encoding="utf-8") as file:
		data = json.loads(file.read())
		AuditHardware.setHardwareConfig(data)
		AuditHardwareOnHost.setHardwareConfig(data)

	with open("tests/data/opsiservice/audithardwareonhost.json", encoding="utf-8") as file:
		data = json.loads(file.read())

	for ahoh in data:
		ahw = AuditHardwareOnHost.fromHash(ahoh)
		ahw.toAuditHardware()


def test_host_init() -> None:
	host = Host("test.dom.tld", "desc", "notes", "00:01:02:03:04:05", "172.16.1.1", "inv001", "9f3f1c96-1821-413c-b850-0507a17c7e47")
	assert host.id == "test.dom.tld"
	assert host.description == "desc"
	assert host.notes == "notes"
	assert host.hardwareAddress == "00:01:02:03:04:05"
	assert host.ipAddress == "172.16.1.1"
	assert host.systemUUID == "9f3f1c96-1821-413c-b850-0507a17c7e47"

	host = Host("test.dom.tld", "desc", "notes", "00:01:02:03:04:05", "172.16.1.1", "inv001", "")
	assert host.id == "test.dom.tld"
	assert host.description == "desc"
	assert host.notes == "notes"
	assert host.hardwareAddress == "00:01:02:03:04:05"
	assert host.ipAddress == "172.16.1.1"
	assert host.systemUUID == ""

	host = Host("test.dom.tld", "desc", "notes", "00:01:02:03:04:05", "172.16.1.1", "inv001", None)
	assert host.id == "test.dom.tld"
	assert host.description == "desc"
	assert host.notes == "notes"
	assert host.hardwareAddress == "00:01:02:03:04:05"
	assert host.ipAddress == "172.16.1.1"
	assert host.systemUUID is None

	host = Host("test.dom.tld", "desc", "notes", "00:01:02:03:04:05", "172.16.1.1", "inv001")
	assert host.id == "test.dom.tld"
	assert host.description == "desc"
	assert host.notes == "notes"
	assert host.hardwareAddress == "00:01:02:03:04:05"
	assert host.ipAddress == "172.16.1.1"
	assert host.systemUUID is None

	host = Host("test.dom.tld", "desc", "notes", "00:01:02:03:04:05", "not an ip", "inv001")
	assert host.id == "test.dom.tld"
	assert host.description == "desc"
	assert host.notes == "notes"
	assert host.hardwareAddress == "00:01:02:03:04:05"
	assert host.ipAddress is None
	assert host.systemUUID is None

	host = Host("test.dom.tld", "desc", "notes", "00:01:02:03:04:05", "", "inv001")
	assert host.id == "test.dom.tld"
	assert host.description == "desc"
	assert host.notes == "notes"
	assert host.hardwareAddress == "00:01:02:03:04:05"
	assert host.ipAddress == ""
	assert host.systemUUID is None


def test_product_icon_data_is_base64() -> None:
	icon = ProductIcon("product1", "1.0", "1", "Default", "image/PNG", data=b"\x89PNG\x00\xff")
	assert icon.variant == "default"
	assert icon.mediaType == "image/png"
	assert icon.data == "iVBORwD/"
	assert icon.getRawData() == b"\x89PNG\x00\xff"

	assert ProductIcon("product1", "1.0", "1", "default", "image/png", data="iVBORwD/").getRawData() == b"\x89PNG\x00\xff"
	assert ProductIcon("product1", "1.0", "1", "default", "image/png").getRawData() is None


def test_product_icon_ident() -> None:
	icon = ProductIcon("product1", "1.0", "1", "default", "image/png", 256, 256, 10, "abc", "YQ==")
	assert icon.getIdent() == "product1;1.0;1;default;image/png"
	assert icon.getIdent("dict") == {
		"productId": "product1",
		"productVersion": "1.0",
		"packageVersion": "1",
		"variant": "default",
		"mediaType": "image/png",
	}
	assert ProductIcon.fromHash({"type": "ProductIcon", "ident": "product1;1.0;1;default;image/png"}) == icon.clone(identOnly=True)
	assert icon.clone(identOnly=True).data is None


def test_product_icon_serialize_deserialize() -> None:
	icon = ProductIcon("product1", "1.0", "1", "default", "image/png", 256, 256, 10, "abc", "YQ==")
	result = from_json(to_json(icon))
	assert isinstance(result, ProductIcon)
	assert result.to_hash() == icon.to_hash()


@pytest.mark.parametrize(
	"kwargs",
	(
		{"variant": "bad variant"},
		{"variant": ""},
		{"mediaType": "png"},
		{"mediaType": "image/"},
		{"width": -1},
		{"height": "abc"},
		{"size": -5},
	),
)
def test_product_icon_invalid_values(kwargs: dict[str, Any]) -> None:
	args: dict[str, Any] = {
		"productId": "product1",
		"productVersion": "1.0",
		"packageVersion": "1",
		"variant": "default",
		"mediaType": "image/png",
	}
	with pytest.raises(ValueError):
		ProductIcon(**(args | kwargs))

import sys
import types
import uuid
from datetime import UTC, date, datetime  # ADD
from decimal import Decimal
from enum import Enum
from typing import Any, ClassVar, Union, get_origin
from urllib.parse import urlparse
from uuid import UUID  # ADD

import boto3
import botocore
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from lamina.helpers import async_
from loguru import logger
from pydantic import BaseModel, EmailStr, HttpUrl, PrivateAttr, SecretStr
from stela import env

from coraline import CoralConfig
from coraline.exceptions import CoralException, CoralNotFound
from coraline.types import BillingMode, HashType, TableClass

try:
    from mypy_boto3_dynamodb import DynamoDBClient
except ImportError:
    from botocore.client import BaseClient as DynamoDBClient

RUNNING_TESTS = "pytest" in sys.modules or "test" in sys.argv


class CoralModel(BaseModel):
    model_config: ClassVar[CoralConfig] = CoralConfig()
    _client: DynamoDBClient | None = PrivateAttr(default=None)
    _table_name: str | None = PrivateAttr(default=None)
    __query_key: dict[str, Any] = PrivateAttr(default_factory=dict)

    @staticmethod
    def _normalize_for_dynamodb(value: Any, force_string: bool = False) -> Any:
        """Normalize Python values to DynamoDB-serializable types.

        - UUID -> str
        - datetime/date/Arrow -> ISO8601 UTC string (Z)
        - float -> Decimal (to avoid float issues)
        - tuple -> list
        - list/set/dict -> recursively normalized
        - Enum -> its value (or str(value) as fallback)
        - HttpUrl, EmailStr, SecretStr -> str
        """
        if value is None:
            return None

        # If value is a primitive, except float, just return it
        if isinstance(value, (str, int, bool, Decimal)):
            return value

        if isinstance(value, UUID):
            return str(value)

        if isinstance(value, datetime):
            dt = value
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            else:
                dt = dt.astimezone(UTC)
            # ISO 8601 with Z
            return dt.isoformat().replace("+00:00", "Z")

        if isinstance(value, date):
            # Keep date as ISO 8601 date string
            return value.isoformat()

        if isinstance(value, float):
            # Convert to Decimal for precise DynamoDB numbers
            return Decimal(str(value))

        if isinstance(value, Enum):
            v = value.value
            if isinstance(v, (str, int, float, Decimal, bool)):
                return v if not isinstance(v, float) else Decimal(str(v))
            return str(v)

        if isinstance(value, tuple):
            return [CoralModel._normalize_for_dynamodb(v) for v in value]

        if isinstance(value, list):
            return [CoralModel._normalize_for_dynamodb(v) for v in value]

        if isinstance(value, set):
            return {CoralModel._normalize_for_dynamodb(v) for v in value}

        if isinstance(value, dict):
            return {
                CoralModel._normalize_for_dynamodb(
                    k, True
                ): CoralModel._normalize_for_dynamodb(v)
                for k, v in value.items()
            }

        if isinstance(value, SecretStr):
            return value.get_secret_value()

        if isinstance(value, (HttpUrl, EmailStr)):
            return str(value)

        try:
            import arrow

            if isinstance(value, arrow.Arrow):
                dt = value.datetime
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
                else:
                    dt = dt.astimezone(UTC)
                return dt.isoformat().replace("+00:00", "Z")
        except ImportError:
            pass

        return value if not force_string else str(value)

    def get_client(self) -> DynamoDBClient:
        if not self._client:
            self._client = self.__class__._get_client()
        return self._client

    def table_name(self) -> str:
        if not self._table_name:
            self._table_name = self.__class__.get_table_name()
        return self._table_name

    @classmethod
    def get_table_name(cls):
        return cls.model_config.get("table_name") or cls.__name__

    @staticmethod
    def _is_aws_endpoint(endpoint_url: str | None) -> bool:
        """Return True when the endpoint resolves to AWS.

        A missing endpoint uses the default AWS endpoint and is treated as AWS.
        """
        if not endpoint_url:
            return True
        hostname = (urlparse(endpoint_url).hostname or "").lower()
        return (
            hostname in {"amazonaws.com", "amazonaws.com.cn"}
            or hostname.endswith(".amazonaws.com")
            or hostname.endswith(".amazonaws.com.cn")
        )

    @classmethod
    def _get_boto_arg(cls, env_key: str):
        if env_key == "aws_region":
            env_key = "region_name"
        if env_key == "aws_endpoint_url":
            env_key = "endpoint_url"
        return env_key

    @classmethod
    def _get_client_parameters(cls, env_key: str):
        if env_key == "region_name":
            env_key = "aws_region"

        # Try Model Config. Ex. model_config["aws_region"]
        value = cls.model_config.get(env_key, None)
        show_logs = cls.model_config.get("show_config_logs", False)
        if value and show_logs:
            logger.debug(f"Found value for '{env_key}' via: Model Config")

        # Try Coraline env variables. Ex. CORALINE_AWS_REGION
        # AWS Config did not exists as Environment Variable
        if not value and env_key not in ["config"]:
            value = env.get(f"CORALINE_{env_key.upper()}", raise_on_missing=False)
            if value and show_logs:
                logger.debug(
                    f"Found value for '{env_key}' via: CORALINE_{env_key.upper()}"
                )

        # Try AWS env variables. Ex. AWS_REGION
        # AWS Config and Endpoint URL are not AWS environment variables
        if not value and env_key not in ["config", "aws_endpoint_url"]:
            value = env.get(env_key.upper(), raise_on_missing=False)
            if value and show_logs:
                logger.debug(f"Found value for '{env_key}' via: {env_key.upper()}")

        if not value and show_logs:
            logger.debug(f"Value not found for '{env_key}'")

        return value if value else None

    @classmethod
    def _get_client(cls):
        show_logs = cls.model_config.get("show_config_logs", False)
        # First Case: User passes a Config instance
        if cls._get_client_parameters("aws_config"):
            client_args = {
                env_key: cls._get_client_parameters(env_key)
                for env_key in ["region_name", "config"]
                if cls._get_client_parameters(env_key) is not None
            }
        else:
            # Using data from ModelConfig > Coraline Envs > AWS Envs
            client_args = {
                cls._get_boto_arg(env_key): cls._get_client_parameters(env_key)
                for env_key in [
                    "aws_region",
                    "aws_secret_access_key",
                    "aws_access_key_id",
                    "aws_session_token",
                    "aws_endpoint_url",
                ]
                if cls._get_client_parameters(env_key) is not None
            }
        message = "Creating AWS DynamoDB client."
        if client_args.get("region_name"):
            message += f" Region: {client_args['region_name']},"
        if client_args.get("endpoint_url"):
            message += f" Endpoint: {client_args['endpoint_url']}"
        if client_args.get("config"):
            message += " Using Config instance."
        if show_logs:
            logger.debug(message)
        if RUNNING_TESTS and cls._is_aws_endpoint(client_args.get("endpoint_url")):
            raise ValueError(
                "During Unit Tests, you cannot use AWS DynamoDB. "
                "Please use a local DynamoDB."
            )
        return boto3.client("dynamodb", **client_args)

    @classmethod
    def _convert_type(cls, annotation: Any, value: Any | None) -> Any:

        def is_union() -> bool:
            # Para Python < 3.10 (typing.Union)
            if get_origin(annotation) is Union:
                return True
            # Para Python 3.10+ (| operator)
            if isinstance(annotation, types.UnionType):
                return True
            return False

        dynamo_types = {
            int: "N",
            float: "N",
            str: "S",
            Decimal: "N",
            bool: "BOOL",
            None: "NULL",
            list[dict]: "L",
            dict[str, Any]: "M",
            uuid.UUID: "S",
            bytes: "B",
            list[bytes]: "BS",
            list[str]: "SS",
            list[int]: "NS",
            list[float]: "NS",
            list[Decimal]: "NS",
            Any: "S",
            Enum: "S",
        }

        if value is None:
            return "NULL"

        # check if annotation is typing.Optional (example: Optional[str, int])
        # or Union (example: Union[str, int])
        # we need to infer the type using the value informed
        if is_union():
            # Get all types from Optional
            annotation_types = annotation.__args__
            # for each type, check if `value` is an instance of that type
            for opt_type in annotation_types:
                if isinstance(value, opt_type):
                    return cls._convert_type(opt_type, value)

        return dynamo_types.get(annotation, "S")

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, CoralModel):
            return NotImplemented
        this_hash_key = None
        other_hash_key = None
        this_range_key = None
        other_range_key = None
        for field_name, field_info in self.model_fields.items():
            if (
                field_info.json_schema_extra is None
                or field_info.json_schema_extra.get("dynamodb_key") is False
            ):
                continue
            if field_info.json_schema_extra.get("dynamodb_hash_type") == HashType.HASH:
                this_hash_key = getattr(self, field_name)
                other_hash_key = getattr(other, field_name, None)
            if field_info.json_schema_extra.get("dynamodb_hash_type") == HashType.RANGE:
                this_range_key = getattr(self, field_name)
                other_range_key = getattr(other, field_name, None)
        if this_hash_key is None or other_hash_key is None:
            return False
        return this_hash_key == other_hash_key and this_range_key == other_range_key

    ###################################
    #                                 #
    # Sync methods                    #
    #                                 #
    ###################################

    @classmethod
    def get_or_create_table(cls):
        try:
            client = cls._get_client()
            table = client.describe_table(TableName=cls.get_table_name())
            return table
        except botocore.exceptions.ClientError as exc:
            if exc.response["Error"]["Code"] == "ResourceNotFoundException":
                return cls.create_table()
            raise exc

    @classmethod
    def create_table(cls):
        client = cls._get_client()

        # Get Table Name
        table_name = cls.get_table_name()

        # Get Attribute Definition from Pydantic custom KeyFields
        attribute_definitions = [
            {
                "AttributeName": field_info.alias or field_name,
                "AttributeType": cls._convert_type(
                    field_info.annotation, field_info.default
                ),
            }
            for field_name, field_info in cls.model_fields.items()
            if field_info.json_schema_extra is not None
            and field_info.json_schema_extra.get("dynamodb_key") is True
        ]

        # Get Key Schema from Pydantic custom KeyFields
        key_schema = [
            {
                "AttributeName": field_info.alias or field_name,
                "KeyType": field_info.json_schema_extra.get("dynamodb_hash_type").value,
            }
            for field_name, field_info in cls.model_fields.items()
            if field_info.json_schema_extra is not None
            and field_info.json_schema_extra.get("dynamodb_key") is True
        ]

        # Get Billing mode from Pydantic Model Config
        provisioned_throughput = None
        billing_mode = cls.model_config.get("billing_mode") or BillingMode.get_default()
        if billing_mode == BillingMode.PROVISIONED:
            provisioned_throughput = {
                "ReadCapacityUnits": cls.model_config.get("read_capacity_units", 1),
                "WriteCapacityUnits": cls.model_config.get("write_capacity_units", 1),
            }

        table_class = cls.model_config.get("table_class") or TableClass.get_default()

        create_table_kwargs = {
            "TableName": table_name,
            "AttributeDefinitions": attribute_definitions,
            "KeySchema": key_schema,
            "BillingMode": billing_mode,
            "DeletionProtectionEnabled": cls.model_config.get(
                "protect_from_exclusion", False
            ),
            "TableClass": table_class,
        }
        if provisioned_throughput:
            create_table_kwargs.update(provisioned_throughput)

        logger.debug(f"Creating table {table_name}...")

        table = client.create_table(
            **create_table_kwargs,
            **cls.model_config.get("extra_table_params", {}),
        )

        # wait until table is created
        waiter = client.get_waiter("table_exists")
        waiter.wait(TableName=table_name, WaiterConfig={"Delay": 1, "MaxAttempts": 25})

        # Check for TTL fields
        ttl_fields = [
            field_name
            for field_name, field_info in cls.model_fields.items()
            if field_info.json_schema_extra is not None
            and field_info.json_schema_extra.get("dynamodb_ttl") is True
        ]
        if len(ttl_fields) > 1:
            raise ValueError(
                f"Only one TTL field is allowed. Found {len(ttl_fields)}: {ttl_fields}"
            )

        if ttl_fields:
            logger.debug(
                f"Enabling TTL for {table_name} using field: '{ttl_fields[0]}'..."
            )
            client.update_time_to_live(
                TableName=table_name,
                TimeToLiveSpecification={
                    "Enabled": True,
                    "AttributeName": ttl_fields[0],
                },
            )

        return table

    def save(self, **kwargs):
        """Serialize item using boto3 TypeSerializer with pre-normalization."""
        serializer: TypeSerializer = TypeSerializer()
        dump_data: dict[str, Any] = self.model_dump()  # keep Python types

        normalized = {
            field_name: CoralModel._normalize_for_dynamodb(dump_data[field_name])
            for field_name in self.model_fields.keys()
        }

        item = {
            (field_info.alias or field_name): serializer.serialize(
                normalized[field_name]
            )
            for field_name, field_info in self.model_fields.items()
        }

        # Update __query_key using normalized keys
        _, self.__query_key, _ = self._get_key_query(**normalized)

        return self.get_client().put_item(
            TableName=self.table_name(), Item=item, **kwargs
        )

    @classmethod
    def exists(cls, **kwargs):
        client, key_query, kwargs = cls._get_key_query(**kwargs)
        response = client.get_item(
            TableName=cls.get_table_name(), Key=key_query, **kwargs
        )
        return "Item" in response

    @classmethod
    def get(cls, **kwargs):
        """Get item and deserialize to Python types using TypeDeserializer."""
        client, key_query, kwargs = cls._get_key_query(**kwargs)
        response = client.get_item(
            TableName=cls.get_table_name(), Key=key_query, **kwargs
        )

        if "Item" not in response:
            raise CoralNotFound(
                f"Item not found in table {cls.get_table_name()}: {key_query}"
            )

        deserializer: TypeDeserializer = TypeDeserializer()
        item_payload: dict[str, Any] = {
            key: deserializer.deserialize(value)
            for key, value in response["Item"].items()
        }

        instance = cls(**item_payload)
        instance.__query_key = key_query
        return instance

    @classmethod
    def get_table_info(cls, include: list[str] | None = None):
        allowed_table_name_describes = [
            "describe_continuous_backups",
            "describe_contributor_insights",
            "describe_kinesis_streaming_destination",
            "describe_table_replica_auto_scaling",
            "describe_time_to_live",
        ]
        allowed_empty_describes = ["describe_endpoints", "describe_limits"]
        all_allowed = sorted(allowed_empty_describes + allowed_table_name_describes)
        for desc in include or []:
            if desc not in all_allowed:
                raise ValueError(f"Invalid describe: {desc}. Allowed: {all_allowed}")
        table_info = cls._get_client().describe_table(TableName=cls.get_table_name())
        table_info.pop("ResponseMetadata", None)
        for key in include or []:
            args = (
                {"TableName": cls.get_table_name()}
                if key in allowed_table_name_describes
                else {}
            )
            describe_info = getattr(cls._get_client(), key)(**args)
            describe_info.pop("ResponseMetadata", None)
            table_info |= describe_info
        return table_info

    @classmethod
    def _get_key_query(cls, **kwargs):
        """Build DynamoDB Key using TypeSerializer after normalizing values."""
        serializer: TypeSerializer = TypeSerializer()
        client = cls._get_client()
        key_query: dict[str, dict[str, Any]] = {}

        for field_name, field_info in cls.model_fields.items():
            if (
                field_info.json_schema_extra is not None
                and field_info.json_schema_extra.get("dynamodb_key") is True
            ):
                raw_value: Any = kwargs.pop(field_name)
                value = CoralModel._normalize_for_dynamodb(raw_value)
                key: str = field_info.alias or field_name
                key_query[key] = serializer.serialize(value)

        show_logs = cls.model_config.get("show_config_logs", False)
        if show_logs:
            logger.debug(
                f"Built key query for table {cls.get_table_name()} "
                f"with keys: {list(key_query)}"
            )
        return client, key_query, kwargs

    def delete(self):
        """
        Deletes the current instance from the DynamoDB table.
        Raises CoralNotFound if the item does not exist.
        """
        if not self.__query_key:
            raise CoralException(
                f"Cannot delete item from table {self.table_name()}: "
                "no key available. Save or get the item first."
            )
        client = self.get_client()
        response = client.delete_item(TableName=self.table_name(), Key=self.__query_key)
        if response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 200:
            raise CoralNotFound(
                f"Item not found in table {self.table_name()}: {self.__query_key}"
            )

    ###################################
    #                                 #
    # Async methods                   #
    #                                 #
    ###################################

    @classmethod
    async def aget_or_create_table(cls):
        return await async_(cls.get_or_create_table)()

    async def acreate_table(self):
        return await async_(self.create_table)()

    @classmethod
    async def aget(cls, **kwargs):
        return await async_(cls.get)(**kwargs)

    async def asave(self, **kwargs):
        return await async_(self.save)(**kwargs)

    async def adelete(self):
        return await async_(self.delete)()

    @classmethod
    async def aexists(cls, **kwargs):
        return await async_(cls.exists)(**kwargs)

    ###################################
    #                                 #
    # Meta methods                    #
    #                                 #
    ###################################

    @classmethod
    def __get_field_name(
        cls, hash_type: HashType, as_alias: bool = False
    ) -> str | None:
        for field_name, field_info in cls.model_fields.items():
            if (
                field_info.json_schema_extra is not None
                and field_info.json_schema_extra.get("dynamodb_key") is True
                and field_info.json_schema_extra.get("dynamodb_hash_type") == hash_type
            ):
                return field_info.alias if as_alias else field_name

    @classmethod
    def get_hash_field_name(cls, as_alias: bool = False) -> str | None:
        """Get the name of the hash key field.

        Example:
            class TestModel(CoralModel):
                id: str = KeyField(..., hash_type=HashType.HASH)
                name: str

            hash_field = TestModel.get_hash_field_name()
            print(hash_field)  # Output: 'id'
        """
        return cls.__get_field_name(HashType.HASH, as_alias)

    @classmethod
    def get_range_field_name(cls, as_alias: bool = False) -> str | None:
        """Get the name of the range key field.

        Example:
            class TestModel(CoralModel):
                id: str = KeyField(..., hash_type=HashType.HASH)
                timestamp: int = KeyField(..., hash_type=HashType.RANGE)
                name: str

            range_field = TestModel.get_range_field_name()
            print(range_field)  # Output: 'timestamp'
        """
        return cls.__get_field_name(HashType.RANGE, as_alias)

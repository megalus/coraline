import pytest

from coraline import CoralModel, HashType, KeyField
from coraline.exceptions import CoralException


@pytest.mark.parametrize(
    ("endpoint_url", "expected"),
    [
        (None, True),
        ("https://dynamodb.us-east-1.amazonaws.com", True),
        ("https://dynamodb.us-east-1.amazonaws.com.cn", True),
        ("https://amazonaws.com", True),
        ("http://localhost:8099", False),
        ("http://127.0.0.1:8099", False),
        ("https://amazonaws.com.evil.example", False),
        ("https://evil-amazonaws.com.example", False),
    ],
)
def test_is_aws_endpoint(endpoint_url, expected):
    assert CoralModel._is_aws_endpoint(endpoint_url) is expected


def test_unsaved_instance_cannot_be_deleted():
    class TestModel(CoralModel):
        foo: str = KeyField(..., hash_type=HashType.HASH)

    instance = TestModel(foo="bar")

    with pytest.raises(CoralException, match="no key available"):
        instance.delete()


def test_equality_with_unrelated_type_is_false():
    class TestModel(CoralModel):
        foo: str = KeyField(..., hash_type=HashType.HASH)

    instance = TestModel(foo="bar")

    assert (instance == "bar") is False
    assert (instance != "bar") is True

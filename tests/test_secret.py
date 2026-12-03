import pytest

from cancellation.secret import (
    VENDOR_API_KEY,
    WEBHOOK_SIGNING_KEY,
    SecretError,
    SecretKeyEmpty,
    SecretNotJsonObject,
)

VALUES = {VENDOR_API_KEY: "vendor-key-1", WEBHOOK_SIGNING_KEY: "signing-key-1"}
NEW_VALUES = {VENDOR_API_KEY: "vendor-key-2", WEBHOOK_SIGNING_KEY: "signing-key-2"}


def everything_reachable_from(error):
    """Return, as one text, what a tool that dumps an exception with its fields could print.

    That covers the error and every exception chained to it, whether as its
    cause or as its context, with their messages, arguments and attributes.
    """
    parts = []
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        parts += [str(error), repr(error), repr(error.args), repr(vars(error))]
        parts += [repr(getattr(error, name, None)) for name in ("doc", "msg", "response")]
        error = error.__cause__ or error.__context__
    return "\n".join(parts)


def test_key_returns_the_value_of_the_key_asked_for(secret, put_secret):
    put_secret(VALUES)

    assert secret.key(VENDOR_API_KEY) == "vendor-key-1"
    assert secret.key(WEBHOOK_SIGNING_KEY) == "signing-key-1"


# --- the 5 minute cache


def test_both_keys_come_from_one_read(secret, put_secret, secret_reads):
    put_secret(VALUES)

    secret.key(VENDOR_API_KEY)
    secret.key(WEBHOOK_SIGNING_KEY)

    assert len(secret_reads) == 1


def test_a_read_299_seconds_later_makes_no_call(secret, put_secret, clock, secret_reads):
    put_secret(VALUES)
    secret.key(VENDOR_API_KEY)
    put_secret(NEW_VALUES)

    clock.advance(299)

    assert secret.key(VENDOR_API_KEY) == "vendor-key-1"
    assert len(secret_reads) == 1


def test_a_read_300_seconds_later_makes_a_call(secret, put_secret, clock, secret_reads):
    put_secret(VALUES)
    secret.key(VENDOR_API_KEY)
    put_secret(NEW_VALUES)

    clock.advance(300)

    assert secret.key(VENDOR_API_KEY) == "vendor-key-2"
    assert len(secret_reads) == 2


def test_a_failed_read_is_not_remembered(secret, put_secret, secret_reads):
    with pytest.raises(SecretError) as raised:
        secret.key(VENDOR_API_KEY)
    assert raised.value.error_code == "ResourceNotFoundException"

    put_secret(VALUES)

    # No time has passed: the next request reads again and succeeds.
    assert secret.key(VENDOR_API_KEY) == "vendor-key-1"
    assert len(secret_reads) == 2


def test_after_5_minutes_a_failed_refresh_is_an_error_and_the_old_value_is_not_used(
    secret, put_secret, delete_secret, clock, secret_reads
):
    put_secret(VALUES)
    secret.key(VENDOR_API_KEY)
    delete_secret()
    clock.advance(300)

    for _ in range(2):
        with pytest.raises(SecretError):
            secret.key(VENDOR_API_KEY)
    assert len(secret_reads) == 3


# --- an unreadable secret


def test_a_secret_without_a_value_is_unreadable(secret, put_secret):
    put_secret(None)

    with pytest.raises(SecretError) as raised:
        secret.key(VENDOR_API_KEY)

    assert raised.value.error_code == "ResourceNotFoundException"


@pytest.mark.parametrize(
    "text",
    ["vendor-key-1", "[1, 2]", '"vendor-key-1"', "42", "null"],
    ids=["not JSON", "a JSON list", "a JSON string", "a JSON number", "JSON null"],
)
def test_a_value_that_is_not_a_json_object_is_unreadable(text, secret, put_secret):
    put_secret(text)

    with pytest.raises(SecretNotJsonObject) as raised:
        secret.key(VENDOR_API_KEY)

    assert raised.value.error_code == "SecretNotJsonObject"
    # Nothing of the value travels with the error, not even on a chained exception.
    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    assert "vendor-key-1" not in everything_reachable_from(raised.value)


def test_an_unreadable_value_is_not_remembered(secret, put_secret, secret_reads):
    put_secret("not json")
    with pytest.raises(SecretError):
        secret.key(VENDOR_API_KEY)

    put_secret(VALUES)

    assert secret.key(VENDOR_API_KEY) == "vendor-key-1"
    assert len(secret_reads) == 2


# --- asking for a key


@pytest.mark.parametrize(
    "stored",
    [{}, {VENDOR_API_KEY: None}, {VENDOR_API_KEY: 42}, {VENDOR_API_KEY: ""}],
    ids=["missing", "null", "a number", "an empty string"],
)
def test_a_key_that_is_missing_null_not_a_string_or_empty_is_a_secret_error(stored, secret, put_secret):
    put_secret({**stored, WEBHOOK_SIGNING_KEY: "signing-key-1"})

    with pytest.raises(SecretKeyEmpty) as raised:
        secret.key(VENDOR_API_KEY)

    assert isinstance(raised.value, SecretError)
    assert raised.value.error_code == "SecretKeyEmpty"
    assert "signing-key-1" not in everything_reachable_from(raised.value)


@pytest.mark.parametrize(
    "present, absent",
    [(WEBHOOK_SIGNING_KEY, VENDOR_API_KEY), (VENDOR_API_KEY, WEBHOOK_SIGNING_KEY)],
    ids=["only the signing key is there", "only the vendor key is there"],
)
def test_a_missing_key_does_not_affect_the_other_key(present, absent, secret, put_secret):
    put_secret({present: "the-one-that-is-there"})

    assert secret.key(present) == "the-one-that-is-there"
    with pytest.raises(SecretKeyEmpty):
        secret.key(absent)


def test_a_corrected_key_is_seen_when_the_5_minutes_are_over(secret, put_secret, clock, secret_reads):
    put_secret({WEBHOOK_SIGNING_KEY: "signing-key-1"})
    with pytest.raises(SecretKeyEmpty):
        secret.key(VENDOR_API_KEY)
    put_secret(VALUES)

    # The object was read successfully, so it is kept for its 5 minutes.
    clock.advance(299)
    with pytest.raises(SecretKeyEmpty):
        secret.key(VENDOR_API_KEY)
    clock.advance(1)

    assert secret.key(VENDOR_API_KEY) == "vendor-key-1"
    assert len(secret_reads) == 2

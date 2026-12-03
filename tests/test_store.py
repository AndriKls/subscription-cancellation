import pytest
from botocore.exceptions import ReadTimeoutError

from cancellation.store import (
    ACTIVE,
    CANCELLED,
    MISSING,
    NOT_CANCELLABLE,
    NOT_OWNER,
    StoreError,
    evaluate,
)

# --- reading a record by its key


def test_get_returns_an_existing_record_as_a_plain_dict(store, put_record):
    put_record(cancel_requested_at=1_800_000_000)

    assert store.get("sub-1") == {
        "subscription_id": "sub-1",
        "owner_user_id": "user-1",
        "vendor_id": "ven-1",
        "status": "active",
        "cancel_requested_at": 1_800_000_000,
    }


def test_get_returns_none_for_a_missing_record(store):
    assert store.get("sub-1") is None


def test_get_reads_consistently(store, dynamodb, put_record):
    put_record()
    seen = []
    # This event carries the parameters as the store passed them, before they are serialised.
    dynamodb.meta.events.register(
        "before-parameter-build.dynamodb.GetItem", lambda params, **_: seen.append(params)
    )

    store.get("sub-1")

    assert [params.get("ConsistentRead") for params in seen] == [True]


# --- finding a record by vendor_id


def test_find_by_vendor_id_with_no_match(store, put_record):
    put_record(vendor_id="ven-other")

    assert store.find_by_vendor_id("ven-1") == []


def test_find_by_vendor_id_with_one_match(store, put_record):
    put_record("sub-1", vendor_id="ven-1")
    put_record("sub-2", vendor_id="ven-other")

    assert store.find_by_vendor_id("ven-1") == ["sub-1"]


def test_find_by_vendor_id_with_two_matches(store, put_record):
    put_record("sub-1", vendor_id="ven-1")
    put_record("sub-2", vendor_id="ven-1")

    assert sorted(store.find_by_vendor_id("ven-1")) == ["sub-1", "sub-2"]


def test_find_by_vendor_id_stops_at_two(store, put_record):
    for number in (1, 2, 3):
        put_record(f"sub-{number}", vendor_id="ven-1")

    assert len(store.find_by_vendor_id("ven-1")) == 2


# --- a failed call


def test_a_failed_read_raises_store_error_with_the_aws_error_code(store, store_hook, put_record):
    put_record()
    store_hook.fail("GetItem")

    with pytest.raises(StoreError) as raised:
        store.get("sub-1")

    assert raised.value.error_code == "InternalServerError"


def test_a_failed_query_raises_store_error(store, store_hook):
    store_hook.fail("Query")

    with pytest.raises(StoreError):
        store.find_by_vendor_id("ven-1")


def test_a_call_without_an_answer_raises_store_error_with_the_exception_class_name(store, store_hook):
    store_hook.fail("GetItem", error=ReadTimeoutError(endpoint_url="https://dynamodb.invalid"))

    with pytest.raises(StoreError) as raised:
        store.get("sub-1")

    assert raised.value.error_code == "ReadTimeoutError"


# --- what a record means for a caller


def record(**attributes):
    return {"subscription_id": "sub-1", "owner_user_id": "user-1", "vendor_id": "ven-1", "status": "active", **attributes}


def test_evaluate_missing():
    assert evaluate(None, "user-1") == MISSING


def test_evaluate_owned_by_someone_else():
    assert evaluate(record(), "user-2") == NOT_OWNER


@pytest.mark.parametrize("owner", ["", None], ids=["empty owner_user_id", "no owner_user_id"])
@pytest.mark.parametrize("sub", ["", "user-1"], ids=["empty sub", "some sub"])
def test_evaluate_a_record_without_an_owner_belongs_to_nobody(owner, sub):
    without_owner = record(owner_user_id=owner)
    if owner is None:
        del without_owner["owner_user_id"]

    assert evaluate(without_owner, sub) == NOT_OWNER


def test_evaluate_cancelled():
    assert evaluate(record(status="cancelled"), "user-1") == CANCELLED


@pytest.mark.parametrize("status", ["suspended", "", None], ids=["unknown status", "empty status", "no status"])
def test_evaluate_any_other_status(status):
    other = record(status=status)
    if status is None:
        del other["status"]

    assert evaluate(other, "user-1") == NOT_CANCELLABLE


def test_evaluate_active():
    assert evaluate(record(), "user-1") == ACTIVE


def test_evaluate_judges_ownership_before_status():
    assert evaluate(record(status="cancelled"), "user-2") == NOT_OWNER
    assert evaluate(record(status="suspended"), "user-2") == NOT_OWNER

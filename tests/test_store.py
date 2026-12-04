import pytest
from botocore.exceptions import ReadTimeoutError

from cancellation.store import (
    ACTIVE,
    CANCELLED,
    MISSING,
    NOT_CANCELLABLE,
    NOT_OWNER,
    StoreError,
    WriteResult,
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


# --- the five conditional writes

NOW = 1_800_000_000
# The marker this request wrote ten seconds ago.
MARKER = NOW - 10

WRITES = {
    "marker": lambda store: store.write_marker("sub-1", NOW),
    "marker refresh": lambda store: store.refresh_marker("sub-1", NOW),
    "cancelled": lambda store: store.write_cancelled("sub-1", NOW),
    "refusal": lambda store: store.write_refusal("sub-1", NOW, MARKER),
    "marker removal": lambda store: store.remove_marker("sub-1", MARKER),
}
every_write = pytest.mark.parametrize("write", WRITES.values(), ids=WRITES.keys())


@every_write
def test_a_write_does_not_create_a_missing_record_and_returns_none(write, store, snapshot):
    result = write(store)

    assert result == WriteResult(written=False, record=None)
    assert snapshot() is None


@every_write
@pytest.mark.parametrize("status", ["cancelled", "suspended"])
def test_a_write_leaves_a_record_that_is_not_active_unchanged_and_returns_it(
    write, status, store, put_record, snapshot
):
    put_record(status=status, cancel_requested_at=MARKER, cancelled_at=NOW - 5)
    before = snapshot()

    result = write(store)

    assert result.written is False
    assert result.record == {
        "subscription_id": "sub-1",
        "owner_user_id": "user-1",
        "vendor_id": "ven-1",
        "status": status,
        "cancel_requested_at": MARKER,
        "cancelled_at": NOW - 5,
    }
    assert snapshot() == before


@every_write
def test_a_failed_write_raises_store_error(write, store, store_hook, put_record):
    put_record(cancel_requested_at=MARKER)
    store_hook.fail("UpdateItem")

    with pytest.raises(StoreError) as raised:
        write(store)

    assert raised.value.error_code == "InternalServerError"


# marker


def test_marker_is_written_on_an_active_record_without_one(store, put_record, snapshot):
    put_record()

    assert store.write_marker("sub-1", NOW) == WriteResult(written=True)
    assert snapshot()["cancel_requested_at"] == {"N": str(NOW)}
    assert snapshot()["status"] == {"S": "active"}


def test_marker_29_seconds_old_blocks_the_write(store, put_record, snapshot):
    put_record(cancel_requested_at=NOW - 29)
    before = snapshot()

    result = store.write_marker("sub-1", NOW)

    assert result.written is False
    assert result.record["cancel_requested_at"] == NOW - 29
    assert snapshot() == before


def test_marker_30_seconds_old_is_replaced(store, put_record, snapshot):
    put_record(cancel_requested_at=NOW - 30)

    assert store.write_marker("sub-1", NOW) == WriteResult(written=True)
    assert snapshot()["cancel_requested_at"] == {"N": str(NOW)}


def test_of_two_marker_writes_in_a_row_only_the_first_succeeds(store, put_record, snapshot):
    put_record()

    first = store.write_marker("sub-1", NOW)
    second = store.write_marker("sub-1", NOW + 1)

    assert (first.written, second.written) == (True, False)
    assert second.record["cancel_requested_at"] == NOW
    assert snapshot()["cancel_requested_at"] == {"N": str(NOW)}


# marker refresh, by the retry


def test_marker_refresh_replaces_a_marker_30_seconds_old(store, put_record, snapshot):
    put_record(cancel_requested_at=NOW - 30)

    assert store.refresh_marker("sub-1", NOW) == WriteResult(written=True)
    assert snapshot()["cancel_requested_at"] == {"N": str(NOW)}


def test_marker_refresh_replaces_a_marker_a_day_old(store, put_record, snapshot):
    # A message moved back from the dead-letter queue finds a marker this old.
    put_record(cancel_requested_at=NOW - 90_000)

    assert store.refresh_marker("sub-1", NOW) == WriteResult(written=True)
    assert snapshot()["cancel_requested_at"] == {"N": str(NOW)}


def test_marker_29_seconds_old_blocks_the_refresh(store, put_record, snapshot):
    put_record(cancel_requested_at=NOW - 29)
    before = snapshot()

    result = store.refresh_marker("sub-1", NOW)

    assert result.written is False
    assert result.record["cancel_requested_at"] == NOW - 29
    assert snapshot() == before


@pytest.mark.parametrize("status", ["cancelled", "suspended"])
def test_marker_refresh_leaves_a_record_that_is_not_active_unchanged(status, store, put_record, snapshot):
    # The marker is old enough, so only the status can make the condition fail.
    put_record(status=status, cancel_requested_at=NOW - 60)
    before = snapshot()

    result = store.refresh_marker("sub-1", NOW)

    assert result.written is False
    assert result.record["status"] == status
    assert snapshot() == before


def test_marker_refresh_does_not_bring_back_a_removed_marker(store, put_record, snapshot):
    put_record(cancel_refused_at=NOW - 60)
    before = snapshot()

    result = store.refresh_marker("sub-1", NOW)

    assert result.written is False
    assert "cancel_requested_at" not in result.record
    assert snapshot() == before


# cancelled


def test_cancelled_sets_status_and_time_and_keeps_the_marker(store, put_record, snapshot):
    put_record(cancel_requested_at=MARKER)
    before = snapshot()

    assert store.write_cancelled("sub-1", NOW) == WriteResult(written=True)
    assert snapshot() == {**before, "status": {"S": "cancelled"}, "cancelled_at": {"N": str(NOW)}}


def test_cancelled_a_second_time_changes_nothing_including_cancelled_at(store, put_record, snapshot):
    put_record()
    store.write_cancelled("sub-1", NOW)
    before = snapshot()

    result = store.write_cancelled("sub-1", NOW + 60)

    assert result.written is False
    assert result.record["cancelled_at"] == NOW
    assert snapshot() == before


# refusal


def test_refusal_sets_its_time_and_removes_the_marker(store, put_record, snapshot):
    put_record(cancel_requested_at=MARKER)
    before = snapshot()
    del before["cancel_requested_at"]

    assert store.write_refusal("sub-1", NOW, MARKER) == WriteResult(written=True)
    assert snapshot() == {**before, "cancel_refused_at": {"N": str(NOW)}}


# marker removal


def test_marker_removal_removes_only_the_marker(store, put_record, snapshot):
    put_record(cancel_requested_at=MARKER)
    before = snapshot()
    del before["cancel_requested_at"]

    assert store.remove_marker("sub-1", MARKER) == WriteResult(written=True)
    assert snapshot() == before


# refusal and marker removal need the marker this request wrote

own_marker_writes = pytest.mark.parametrize(
    "write", [WRITES["refusal"], WRITES["marker removal"]], ids=["refusal", "marker removal"]
)


@own_marker_writes
def test_a_marker_written_by_a_later_request_blocks_the_write(write, store, put_record, snapshot):
    put_record(cancel_requested_at=MARKER + 5)
    before = snapshot()

    result = write(store)

    assert result.written is False
    assert result.record["cancel_requested_at"] == MARKER + 5
    assert snapshot() == before


@own_marker_writes
def test_a_record_without_a_marker_blocks_the_write(write, store, put_record, snapshot):
    put_record()
    before = snapshot()

    result = write(store)

    assert result.written is False
    assert snapshot() == before

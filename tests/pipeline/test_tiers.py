from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from backup_ledger.agent.tiers import (
    decide,
    due_tiers,
    job_timezone,
    period_id,
    recipients_fingerprint,
    tiers_fingerprint,
)

NY = ZoneInfo("America/New_York")
T0 = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)  # Monday
H = 3600


def d(**kw):
    """decide() with a settled, unchanged baseline: uploaded an hour ago, nothing due."""
    base = {
        "configured": ["daily", "weekly"],
        "now": T0,
        "tz": UTC,
        "content_hash": "sha256:a",
        "last_upload_hash": "sha256:a",
        "last_upload_at": T0 - timedelta(hours=1),
        "tier_last_upload": {"daily": T0 - timedelta(hours=1), "weekly": T0 - timedelta(hours=1)},
        "max_upload_age": 24 * H,
    }
    base.update(kw)
    return decide(**base)


def test_unchanged_nothing_due_uploads_nothing():
    dec = d()
    assert not dec.upload and dec.targets == ()


@pytest.mark.parametrize(
    ("changed", "max_age", "due", "targets"),
    [
        (True, False, (), ["daily"]),  # row 1
        (True, False, ("weekly",), ["daily", "weekly"]),  # row 2
        (False, True, (), ["daily"]),  # row 3
        (False, True, ("weekly",), ["daily", "weekly"]),  # row 4
        (False, False, ("weekly",), ["daily", "weekly"]),  # row 5
        (False, False, (), None),  # row 6: nothing
    ],
)
def test_decision_table_rows(changed, max_age, due, targets):
    last_at = T0 - timedelta(hours=25 if max_age else 1)
    tier_last = {"daily": T0, "weekly": T0}  # same day / week as T0 unless made due
    for tier in due:
        tier_last[tier] = T0 - timedelta(days=8)
    dec = d(
        content_hash="sha256:b" if changed else "sha256:a",
        last_upload_at=last_at,
        tier_last_upload=tier_last,
    )
    if targets is None:
        assert not dec.upload
    else:
        assert dec.upload and list(dec.targets) == targets
        assert dec.changed is changed
        assert dec.max_age_reached is max_age
        assert dec.due == due


def test_frequent_is_finest_and_never_due():
    cfg = ["frequent", "daily", "weekly"]
    same = {"frequent": T0 - timedelta(days=40), "daily": T0, "weekly": T0}
    assert due_tiers(cfg, {k: v for k, v in same.items()}, T0, UTC) == []
    dec = d(configured=cfg, tier_last_upload=same, content_hash="sha256:b")
    assert list(dec.targets) == ["frequent"]


def test_frequent_plus_due_tiers_same_ciphertext_targets():
    cfg = ["frequent", "daily", "weekly", "long"]
    old = T0 - timedelta(days=40)
    dec = d(configured=cfg, tier_last_upload={"daily": old, "weekly": old, "long": old})
    assert list(dec.targets) == ["frequent", "daily", "weekly", "long"]


def test_daily_finest_not_duplicated_when_due():
    dec = d(tier_last_upload={"daily": T0 - timedelta(days=1), "weekly": T0})
    assert list(dec.targets) == ["daily"]


def test_skip_unchanged_false_always_uploads():
    dec = d(skip_unchanged=False)
    assert dec.upload and dec.changed and list(dec.targets) == ["daily"]


def test_lost_state_uploads_and_everything_is_due():
    dec = d(last_upload_hash=None, last_upload_at=None, tier_last_upload={})
    assert dec.upload and dec.changed
    assert list(dec.targets) == ["daily", "weekly"]
    cfg = ["frequent", "daily", "weekly", "long"]
    dec = d(configured=cfg, last_upload_hash=None, last_upload_at=None, tier_last_upload={})
    assert list(dec.targets) == ["frequent", "daily", "weekly", "long"]


@pytest.mark.parametrize("flag", ["recipients_changed", "tiers_changed"])
def test_fingerprint_change_forces_upload(flag):
    dec = d(**{flag: True})
    assert dec.upload and dec.changed and list(dec.targets) == ["daily"]


def test_max_upload_age_boundary():
    assert not d(last_upload_at=T0 - timedelta(seconds=24 * H - 1)).upload
    assert d(last_upload_at=T0 - timedelta(seconds=24 * H)).upload


def test_period_boundaries_in_non_utc_timezone():
    # 04:59 UTC on Mon Dec 14 is 23:59 Sunday in New York; 05:01 UTC is Monday there.
    late_sunday = datetime(2026, 12, 14, 4, 59, tzinfo=UTC)
    early_monday = datetime(2026, 12, 14, 5, 1, tzinfo=UTC)
    assert period_id("daily", late_sunday, NY) != period_id("daily", early_monday, NY)
    assert period_id("weekly", late_sunday, NY) != period_id("weekly", early_monday, NY)
    # In UTC both fall on the same day and week.
    assert period_id("daily", late_sunday, UTC) == period_id("daily", early_monday, UTC)
    assert period_id("weekly", late_sunday, UTC) == period_id("weekly", early_monday, UTC)
    # An upload at 23:30 Sunday NY time leaves daily and weekly due at 00:10 Monday NY time.
    uploaded = datetime(2026, 12, 14, 4, 30, tzinfo=UTC)
    now = datetime(2026, 12, 14, 5, 10, tzinfo=UTC)
    assert due_tiers(["daily", "weekly"], {"daily": uploaded, "weekly": uploaded}, now, NY) == [
        "daily",
        "weekly",
    ]
    assert due_tiers(["daily", "weekly"], {"daily": uploaded, "weekly": uploaded}, now, UTC) == []


def test_month_boundary_in_timezone():
    last_day = datetime(2026, 12, 1, 4, 30, tzinfo=UTC)  # Nov 30 23:30 in New York
    assert period_id("long", last_day, NY) == "2026-11"
    assert period_id("long", last_day, UTC) == "2026-12"


def test_iso_week_year_edges():
    # 2026-12-28 .. 2027-01-03 is ISO week 53 of 2026; 2027-01-04 starts 2027-W01.
    assert period_id("weekly", datetime(2027, 1, 1, 12, tzinfo=UTC), UTC) == "2026-W53"
    assert period_id("weekly", datetime(2027, 1, 3, 23, 59, tzinfo=UTC), UTC) == "2026-W53"
    assert period_id("weekly", datetime(2027, 1, 4, 0, 1, tzinfo=UTC), UTC) == "2027-W01"
    # Calendar year changes but the ISO week does not.
    assert period_id("daily", datetime(2027, 1, 1, 0, 1, tzinfo=UTC), UTC) == "2027-01-01"


def test_job_timezone():
    assert job_timezone({}) is UTC
    assert job_timezone({"TZ": "America/New_York"}).key == "America/New_York"
    assert job_timezone({"TZ": "Not/AZone"}) is UTC


def test_fingerprints_are_order_independent_and_sensitive():
    a = recipients_fingerprint(["age1aaa", "age1bbb"], None)
    assert a == recipients_fingerprint(["age1bbb", "age1aaa"], None)
    assert a != recipients_fingerprint(["age1aaa"], None)
    assert recipients_fingerprint([], "# c\nage1aaa\n\nage1bbb\n") == a
    assert tiers_fingerprint({"daily": "b1", "weekly": "b2"}) != tiers_fingerprint(
        {"daily": "b1", "weekly": "b2", "long": "b3"}
    )

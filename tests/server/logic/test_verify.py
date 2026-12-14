from datetime import timedelta

from backup_ledger.server.logic.verify import (
    KIND_ANOMALY,
    KIND_INCONSISTENT,
    KIND_TAMPER,
    NOT_VERIFIED,
    TAMPER,
    VERIFIED,
    effective_max_upload_age,
    tier_specs,
    verify_job,
)

from .helpers import NOW, listing, marker, tiers, unchanged, uploaded, ver, vinput

H = timedelta(hours=1)


def kinds(result):
    return [(f.kind, f.detail) for f in result.findings]


def test_uploaded_run_verified():
    runs = [uploaded("r1", "j/daily/a", 100)]
    res = verify_job(vinput(runs, [listing(versions=[ver("j/daily/a", 100)])]))
    assert res.runs[0].verdict == VERIFIED
    assert res.verified
    assert res.newest_verified_upload_at == NOW - H


def test_uploaded_wrong_size():
    runs = [uploaded("r1", "j/daily/a", 100)]
    res = verify_job(vinput(runs, [listing(versions=[ver("j/daily/a", 999)])]))
    assert res.runs[0].verdict == NOT_VERIFIED
    assert res.not_verified == ("size mismatch in daily (999 != 100)",)
    assert not res.tamper_findings


def test_uploaded_missing_object_is_not_verified_without_tamper():
    runs = [uploaded("r1", "j/daily/a")]
    res = verify_job(vinput(runs, [listing(versions=[ver("j/daily/other")])]))
    assert res.runs[0].verdict == NOT_VERIFIED
    assert res.not_verified[0].startswith("object missing in daily")


def test_no_list_key_for_bucket():
    runs = [uploaded("r1", "j/daily/a")]
    res = verify_job(vinput(runs, []))
    assert res.not_verified == ("no list key for bucket backups-example-daily",)


def test_listing_error_is_reported_separately():
    runs = [uploaded("r1", "j/daily/a")]
    res = verify_job(vinput(runs, [listing(error="AccessDenied")]))
    assert res.listing_errors == ("daily: AccessDenied",)
    assert not res.not_verified


def test_uploaded_hidden_object_is_tamper():
    runs = [uploaded("r1", "j/daily/a")]
    lst = listing(
        versions=[ver("j/daily/a", latest=False)], markers=[marker("j/daily/a", latest=True)]
    )
    res = verify_job(vinput(runs, [lst], known_marker_ids=frozenset({"m-j/daily/a"})))
    assert res.runs[0].verdict == TAMPER
    assert (KIND_TAMPER, "object hidden") in kinds(res)


def test_unchanged_verified():
    runs = [uploaded("r1", "j/daily/a", age=2 * H), unchanged("r2", "r1", "j/daily/a")]
    res = verify_job(vinput(runs, [listing(versions=[ver("j/daily/a", 100, age=2 * H)])]))
    assert [r.verdict for r in res.runs] == [VERIFIED, VERIFIED]
    assert res.verified


def test_unchanged_reference_hidden_is_inconsistent():
    runs = [uploaded("r1", "j/daily/a", age=2 * H), unchanged("r2", "r1", "j/daily/a")]
    lst = listing(
        versions=[ver("j/daily/a", age=2 * H, latest=False)],
        markers=[marker("j/daily/a")],
    )
    res = verify_job(vinput(runs, [lst], known_marker_ids=frozenset({"m-j/daily/a"})))
    assert res.runs[1].verdict == TAMPER
    assert (KIND_INCONSISTENT, "unchanged since a hidden object") in kinds(res)
    assert res.tamper_findings[0].reason == "inconsistent: unchanged since a hidden object"


def test_unchanged_reference_missing_is_inconsistent():
    runs = [uploaded("r1", "j/daily/a", age=2 * H), unchanged("r2", "r1", "j/daily/a")]
    res = verify_job(vinput(runs, [listing(versions=[])]))
    assert (KIND_INCONSISTENT, "unchanged since a missing object") in kinds(res)


def test_unchanged_size_changed_is_inconsistent():
    runs = [uploaded("r1", "j/daily/a", 100, age=2 * H), unchanged("r2", "r1", "j/daily/a")]
    res = verify_job(vinput(runs, [listing(versions=[ver("j/daily/a", 5000, age=2 * H)])]))
    assert any(k == KIND_INCONSISTENT for k, _ in kinds(res))


def test_unchanged_hash_mismatch_is_inconsistent():
    runs = [
        uploaded("r1", "j/daily/a", age=2 * H, content_hash="sha256:a"),
        unchanged("r2", "r1", "j/daily/a", content_hash="sha256:b"),
    ]
    res = verify_job(vinput(runs, [listing(versions=[ver("j/daily/a", age=2 * H)])]))
    assert any("different content hash" in d for _, d in kinds(res))
    assert res.runs[1].verdict == TAMPER


def test_unchanged_unreported_reference_not_verified_no_tamper():
    runs = [unchanged("r2", "gone", "j/daily/a")]
    res = verify_job(vinput(runs, [listing(versions=[ver("j/daily/a", age=2 * H)])]))
    assert res.runs[0].verdict == NOT_VERIFIED
    assert res.runs[0].detail == "reference not previously reported"
    assert not res.tamper_findings
    assert res.not_verified == ("reference not previously reported",)


def test_unknown_object_is_tamper():
    runs = [uploaded("r1", "j/daily/a", age=3 * H)]
    lst = listing(versions=[ver("j/daily/a", age=3 * H), ver("j/daily/evil", age=2 * H)])
    res = verify_job(vinput(runs, [lst]))
    assert (KIND_TAMPER, "unreported object") in kinds(res)


def test_recent_object_not_yet_reported_is_tolerated():
    runs = [uploaded("r1", "j/daily/a", age=3 * H)]
    lst = listing(
        versions=[ver("j/daily/a", age=3 * H), ver("j/daily/new", age=timedelta(minutes=2))]
    )
    assert not verify_job(vinput(runs, [lst])).findings


def test_objects_before_report_window_ignored():
    runs = [uploaded("r1", "j/daily/a", age=3 * H)]
    lst = listing(versions=[ver("j/daily/a", age=3 * H), ver("j/daily/old", age=timedelta(days=9))])
    assert not verify_job(vinput(runs, [lst])).findings


def test_new_hide_marker_is_tamper_unless_known():
    runs = [uploaded("r1", "j/daily/a")]
    lst = listing(
        versions=[ver("j/daily/a")], markers=[marker("j/daily/b", vid="m1", latest=False)]
    )
    assert (KIND_TAMPER, "hide marker") in kinds(verify_job(vinput(runs, [lst])))
    assert not verify_job(vinput(runs, [lst], known_marker_ids=frozenset({"m1"}))).findings


def test_size_anomaly():
    sizes = [100, 110, 90, 105, 95, 100]
    versions = [ver(f"j/daily/{i}", s, age=timedelta(days=10 - i)) for i, s in enumerate(sizes)]
    versions.append(ver("j/daily/big", 10_000, age=H))
    runs = [
        uploaded(f"r{i}", f"j/daily/{i}", s, age=timedelta(days=10 - i))
        for i, s in enumerate(sizes)
    ] + [uploaded("rbig", "j/daily/big", 10_000)]
    res = verify_job(vinput(runs, [listing(versions=versions)]))
    anomalies = [f for f in res.findings if f.kind == KIND_ANOMALY]
    assert len(anomalies) == 1
    assert anomalies[0].reason.startswith("anomaly: newest object 100.0x")
    assert res.runs[-1].verdict == VERIFIED


def test_no_anomaly_at_normal_growth():
    sizes = [100, 110, 90, 105, 250]
    versions = [ver(f"j/daily/{i}", s, age=timedelta(days=10 - i)) for i, s in enumerate(sizes)]
    runs = [
        uploaded(f"r{i}", f"j/daily/{i}", s, age=timedelta(days=10 - i))
        for i, s in enumerate(sizes)
    ]
    assert not verify_job(vinput(runs, [listing(versions=versions)])).findings


def test_effective_max_upload_age_and_tier_intervals():
    assert effective_max_upload_age(timedelta(days=30), timedelta(hours=48)) == timedelta(hours=48)
    assert effective_max_upload_age(timedelta(hours=6), timedelta(hours=48)) == timedelta(hours=6)
    sched = timedelta(hours=1)
    specs = {
        t.name: t.upload_interval
        for t in tier_specs(["frequent", "daily", "weekly", "long"], timedelta(hours=24), sched)
    }
    assert specs == {
        "frequent": timedelta(hours=25),
        "daily": timedelta(days=1, hours=1),
        "weekly": timedelta(days=7, hours=1),
        "long": timedelta(days=31, hours=1),
    }
    no_freq = {
        t.name: t.upload_interval
        for t in tier_specs(["daily", "weekly"], timedelta(hours=24), timedelta(days=1))
    }
    assert no_freq == {"daily": timedelta(days=2), "weekly": timedelta(days=8)}


def _age_case(tier, interval, age, status="uploaded"):
    key = f"j/{tier}/a"
    runs = [uploaded("r0", key, tier=tier, age=age)]
    if status == "unchanged":
        runs.append(unchanged("r1", "r0", key, tier=tier, age=timedelta(minutes=5)))
    listings = [listing(tier, versions=[ver(key, age=age)])]
    specs = tiers(**{tier: interval})
    if tier not in ("daily", "frequent"):
        # the finest tier is fresh, so only `tier` can be late
        fresh = "j/daily/fresh"
        runs.append(uploaded("rf", fresh, tier="daily", age=timedelta(minutes=30)))
        listings.append(listing("daily", versions=[ver(fresh, age=timedelta(minutes=30))]))
        specs = tiers(daily=timedelta(days=1, hours=1)) + specs
    return verify_job(vinput(runs, listings, tier_specs=specs))


def test_age_check_per_tier_within_and_beyond():
    cases = [
        ("frequent", timedelta(hours=25)),
        ("daily", timedelta(days=1, hours=1)),
        ("weekly", timedelta(days=7, hours=1)),
        ("long", timedelta(days=31, hours=1)),
    ]
    for tier, interval in cases:
        ok = _age_case(tier, interval, interval)  # exactly interval, grace not used up
        assert not ok.not_verified, tier
        late = _age_case(tier, interval, interval + timedelta(hours=1))
        assert late.not_verified, tier
        assert any(t.exceeded for t in late.tier_ages)


def test_age_not_verified_text_finest_and_other():
    res = _age_case("daily", timedelta(days=1), timedelta(days=3))
    assert res.not_verified == ("newest object 3d old",)
    res = _age_case("weekly", timedelta(days=7), timedelta(days=9))
    assert res.not_verified == ("newest weekly object 9d old",)


def test_stale_when_reports_say_unchanged():
    res = _age_case("daily", timedelta(hours=25), timedelta(hours=50), status="unchanged")
    assert res.stale == "no upload for 50h"
    assert res.not_verified == ()


def test_stale_other_tier_wording():
    res = _age_case("weekly", timedelta(days=7), timedelta(days=9), status="unchanged")
    assert res.stale == "no upload to weekly for 9d"


def test_failed_latest_suppresses_age_verdicts():
    from backup_ledger.server.logic.verify import ReportedRun

    key = "j/daily/a"
    runs = [
        uploaded("r0", key, age=timedelta(days=5)),
        ReportedRun("r1", "failed", NOW - H),
    ]
    res = verify_job(vinput(runs, [listing(versions=[ver(key, age=timedelta(days=5))])]))
    assert res.stale is None
    assert res.not_verified == ()
    assert res.tier_ages[0].exceeded


def test_no_reports_no_age_check():
    res = verify_job(vinput([], [listing(versions=[])]))
    assert res.verified


def test_empty_tier_with_claims_is_not_verified():
    runs = [uploaded("r1", "j/daily/a")]
    res = verify_job(vinput(runs, [listing(versions=[])]))
    assert "no object in daily" in res.not_verified

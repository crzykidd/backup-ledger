from datetime import timedelta

from backup_ledger.server.logic.verify import (
    KIND_ANOMALY,
    KIND_INCONSISTENT,
    KIND_TAMPER,
    NOT_VERIFIED,
    TAMPER,
    VERIFIED,
    LifecycleRule,
    TierListing,
    effective_max_upload_age,
    is_lifecycle_hide,
    key_upload_time,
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


def _sized(sizes, factor=3.0, extra_versions=()):
    """A daily tier whose objects have ``sizes``, oldest first, all reported."""
    n = len(sizes)
    sizes = [int(sz) for sz in sizes]
    versions = [ver(f"j/daily/{i}", sz, age=timedelta(days=n - i)) for i, sz in enumerate(sizes)]
    runs = [
        uploaded(f"r{i}", f"j/daily/{i}", sz, age=timedelta(days=n - i))
        for i, sz in enumerate(sizes)
    ]
    lst = listing(versions=[*versions, *extra_versions])
    return verify_job(vinput(runs, [lst], size_anomaly_factor=factor))


MB = 1_000_000


def test_size_spike_is_a_warning_not_a_finding():
    res = _sized([100, 110, 90, 105, 95, 100, 10_000])
    assert not res.findings and not res.tamper_findings
    assert [(w.kind, w.tier, w.key) for w in res.warnings] == [(KIND_ANOMALY, "daily", "j/daily/6")]
    assert res.warnings[0].reason == "anomaly: newest object 90.9x the recent maximum size"
    assert res.runs[-1].verdict == VERIFIED
    assert res.verified  # a warning does not make the job "not verified"


def test_single_tenfold_jump_warns():
    res = _sized([1.2 * MB] * 5 + [12 * MB])
    assert res.warnings[0].reason == "anomaly: newest object 10.0x the recent maximum size"


def test_steady_ramp_from_issue_15_is_quiet():
    sizes = [1.17, 1.17, 1.17, 1.17, 1.39, 2.0, 4.45, 11.6]
    for upto in range(4, len(sizes) + 1):
        res = _sized([int(x * MB) for x in sizes[:upto]])
        assert not res.findings and not res.warnings, sizes[:upto]


def test_normal_growth_is_quiet():
    res = _sized([100, 110, 90, 105, 250])
    assert not res.findings and not res.warnings


def test_spike_then_same_size_upload_clears():
    assert _sized([1.2 * MB] * 5 + [12 * MB]).warnings
    assert not _sized([1.2 * MB] * 5 + [12 * MB, 12 * MB]).warnings


def test_shrink_below_a_third_of_the_median_warns():
    res = _sized([100, 110, 90, 105, 100, 20])
    assert [w.kind for w in res.warnings] == [KIND_ANOMALY]
    assert res.warnings[0].reason == "anomaly: newest object 0.2x the recent median size"
    assert not _sized([100, 110, 90, 105, 100, 40]).warnings


def test_one_small_object_does_not_lower_the_shrink_baseline():
    # the median ignores one earlier tiny object, so the next small one still warns
    assert _sized([100, 100, 1, 100, 100, 20]).warnings


def test_size_check_needs_three_earlier_objects():
    assert not _sized([100, 100, 10_000]).warnings
    assert not _sized([100, 100, 1]).warnings
    assert _sized([100, 100, 100, 10_000]).warnings


def test_size_factor_override_and_off():
    sizes = [100, 100, 100, 100, 450]
    assert _sized(sizes, factor=3.0).warnings
    assert not _sized(sizes, factor=5.0).warnings
    assert _sized([100, 100, 100, 100, 250], factor=2.0).warnings
    assert not _sized([100, 100, 100, 100, 10_000], factor=None).warnings
    assert not _sized([100, 100, 100, 100, 1], factor=None).warnings


def test_size_history_ignores_hidden_and_non_latest_versions():
    # big superseded and hidden versions would raise the maximum and hide the spike
    old = [
        ver("j/daily/0", 50 * MB, age=timedelta(days=9), latest=False, vid="old0"),
        ver("j/daily/hidden", 50 * MB, age=timedelta(days=8), latest=False),
    ]
    res = _sized([MB] * 4 + [10 * MB], extra_versions=old)
    assert [w.key for w in res.warnings] == ["j/daily/4"]
    # a large non-latest newest version is not "the newest object" either
    newer = [ver("j/daily/4", 100 * MB, age=timedelta(minutes=5), latest=False, vid="x")]
    assert not _sized([MB] * 5, extra_versions=newer).warnings


def test_warning_alongside_tamper_keeps_both_apart():
    sizes = [100, 100, 100, 100, 10_000]
    n = len(sizes)
    versions = [ver(f"j/daily/{i}", sz, age=timedelta(days=n - i)) for i, sz in enumerate(sizes)]
    runs = [
        uploaded(f"r{i}", f"j/daily/{i}", sz, age=timedelta(days=n - i))
        for i, sz in enumerate(sizes)
    ]
    lst = listing(versions=versions, markers=[marker("j/daily/x", vid="m1", latest=False)])
    res = verify_job(vinput(runs, [lst]))
    assert (KIND_TAMPER, "hide marker") in kinds(res)
    assert all(f.kind != KIND_ANOMALY for f in res.findings)
    assert [w.kind for w in res.warnings] == [KIND_ANOMALY]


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


# --- lifecycle hides (issue #14) ------------------------------------------------------

D = timedelta(days=1)
RULE = LifecycleRule(hide_after=3 * D)  # default slack 2 d, skew 1 h


def _hidden(key, uploaded_ago, hidden_ago, vid="m1"):
    """A version uploaded ``uploaded_ago`` and hidden by a marker ``hidden_ago``."""
    return (
        ver(key, age=uploaded_ago, latest=False),
        marker(key, age=hidden_ago, vid=vid, latest=True),
    )


def _lifecycle_run(versions, markers, rule=RULE, tier="frequent"):
    # the latest claim is a fresh object, so only the marker decides the findings
    fresh = f"j/{tier}/new"
    runs = [uploaded("r1", fresh, tier=tier)]
    lst = listing(tier, versions=[*versions, ver(fresh)], markers=markers)
    lst = TierListing(lst.tier, lst.bucket, lst.versions, lst.markers, lifecycle=rule)
    return verify_job(vinput(runs, [lst], tier_specs=tiers(frequent=25 * H)))


def test_lifecycle_marker_inside_the_window_is_no_finding():
    # uploaded T, hidden at T + 3 d 6 h (B2 runs rules once a day)
    v, m = _hidden("j/frequent/old", uploaded_ago=4 * D, hidden_ago=D - 6 * H)
    res = _lifecycle_run([v], [m])
    assert not res.findings
    assert res.lifecycle_markers == frozenset({("frequent", "m1")})
    assert res.verified


def test_lifecycle_window_edges():
    # 1 h early (clock skew) and 2 d late (slack) still match; beyond either does not
    for hidden_after, expected in (
        (3 * D - H, True),
        (3 * D - 2 * H, False),
        (5 * D, True),
        (5 * D + H, False),
    ):
        v, m = _hidden("j/frequent/old", uploaded_ago=10 * D, hidden_ago=10 * D - hidden_after)
        assert is_lifecycle_hide(m, (v,), RULE) is expected, hidden_after


def test_marker_earlier_than_the_lifecycle_age_is_tamper():
    v, m = _hidden("j/frequent/old", uploaded_ago=2 * H, hidden_ago=H)
    res = _lifecycle_run([v], [m])
    assert (KIND_TAMPER, "hide marker") in kinds(res)
    assert not res.lifecycle_markers


def test_marker_later_than_the_slack_is_tamper():
    v, m = _hidden("j/frequent/old", uploaded_ago=7 * D, hidden_ago=H)  # hidden at ~7 d
    assert (KIND_TAMPER, "hide marker") in kinds(_lifecycle_run([v], [m]))


def test_marker_without_a_matching_version_is_tamper():
    # no version of the key and no upload time in the name
    m = marker("j/frequent/old", age=H, vid="m1")
    assert (KIND_TAMPER, "hide marker") in kinds(_lifecycle_run([], [m]))
    # versions of the key exist, but all are newer than the marker
    v = ver("j/frequent/old", age=H, latest=True)
    m = marker("j/frequent/old", age=2 * H, vid="m1", latest=False)
    assert (KIND_TAMPER, "hide marker") in kinds(_lifecycle_run([v], [m]))


def test_lone_marker_is_timed_from_the_object_key():
    # lifecycle already deleted the hidden version; the agent's key carries its upload time
    uploaded_at = NOW - 5 * D
    key = f"j/frequent/2026/12/{uploaded_at:%Y%m%dT%H%M%SZ}-abcd1234.tar.zst.age"
    assert key_upload_time(key) == uploaded_at
    on_time = marker(key, age=2 * D - 6 * H, vid="m1")  # hidden at 3 d 6 h
    assert not _lifecycle_run([], [on_time]).findings
    early = marker(key, age=4 * D, vid="m2")  # hidden at 1 d
    assert (KIND_TAMPER, "hide marker") in kinds(_lifecycle_run([], [early]))


def test_lifecycle_unset_keeps_every_marker_a_finding():
    v, m = _hidden("j/frequent/old", uploaded_ago=4 * D, hidden_ago=D - 6 * H)
    res = _lifecycle_run([v], [m], rule=None)
    assert (KIND_TAMPER, "hide marker") in kinds(res)
    assert not res.lifecycle_markers


def test_lifecycle_picks_the_newest_version_before_the_marker():
    key = "j/frequent/old"
    older = ver(key, age=4 * D, latest=False, vid="v1")
    newer = ver(key, age=2 * D, latest=False, vid="v2")  # re-uploaded: hidden only 1 d old
    m = marker(key, age=D - 6 * H, vid="m1")
    assert (KIND_TAMPER, "hide marker") in kinds(_lifecycle_run([older, newer], [m]))
    # the other way round: the newest version before the marker is old enough
    oldest = ver(key, age=10 * D, latest=False, vid="v0")
    res = _lifecycle_run([oldest, older], [m])
    assert not res.findings


def test_lifecycle_marker_not_latest_after_reupload():
    # hidden on schedule, then the same key uploaded again: the marker is no longer latest
    key = "j/frequent/old"
    first = ver(key, age=4 * D, latest=False, vid="v1")
    m = marker(key, age=D - 6 * H, vid="m1", latest=False)
    again = ver(key, age=H, latest=True, vid="v2")
    res = _lifecycle_run([first, again], [m])
    assert res.lifecycle_markers == frozenset({("frequent", "m1")})
    assert (KIND_TAMPER, "hide marker") not in kinds(res)


def test_lifecycle_hide_of_the_latest_claim_is_still_object_hidden():
    key = "j/frequent/a"
    runs = [uploaded("r1", key, tier="frequent", age=4 * D)]
    v, m = _hidden(key, uploaded_ago=4 * D, hidden_ago=D - 6 * H)
    lst = TierListing("frequent", "backups-example-frequent", (v,), (m,), lifecycle=RULE)
    res = verify_job(vinput(runs, [lst], tier_specs=tiers(frequent=25 * H)))
    assert (KIND_TAMPER, "hide marker") not in kinds(res)
    assert (KIND_TAMPER, "object hidden") in kinds(res)
    assert res.runs[0].verdict == TAMPER


def test_lifecycle_does_not_excuse_a_hidden_unchanged_reference():
    key = "j/frequent/a"
    runs = [
        uploaded("r1", key, tier="frequent", age=4 * D),
        unchanged("r2", "r1", key, tier="frequent"),
    ]
    v, m = _hidden(key, uploaded_ago=4 * D, hidden_ago=D - 6 * H)
    lst = TierListing("frequent", "backups-example-frequent", (v,), (m,), lifecycle=RULE)
    res = verify_job(vinput(runs, [lst], tier_specs=tiers(frequent=25 * H)))
    assert (KIND_INCONSISTENT, "unchanged since a hidden object") in kinds(res)

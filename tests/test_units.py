import pytest

from backup_ledger.common.units import format_duration, format_size, parse_duration, parse_size


@pytest.mark.parametrize(
    ("text", "seconds"), [("30s", 30), ("10m", 600), ("24h", 86400), ("3d", 259200), (90, 90)]
)
def test_parse_duration(text, seconds):
    assert parse_duration(text) == seconds


@pytest.mark.parametrize("bad", ["10", "1w", "m", "-5m", "1.5h", True, None])
def test_parse_duration_rejects(bad):
    with pytest.raises(ValueError):
        parse_duration(bad)


def test_format_duration_round_trip():
    assert format_duration(86400) == "1d"
    assert format_duration(600) == "10m"
    assert format_duration(90) == "90s"
    assert parse_duration(format_duration(5400)) == 5400


@pytest.mark.parametrize(
    ("text", "size"),
    [("64MiB", 64 * 1024**2), ("5MiB", 5 * 1024**2), ("1GiB", 1024**3), ("10", 10)],
)
def test_parse_size(text, size):
    assert parse_size(text) == size


@pytest.mark.parametrize("bad", ["64MB", "MiB", "-1MiB", "1.5GiB"])
def test_parse_size_rejects(bad):
    with pytest.raises(ValueError):
        parse_size(bad)


def test_format_size():
    assert format_size(64 * 1024**2) == "64MiB"
    assert format_size(1000) == "1000B"

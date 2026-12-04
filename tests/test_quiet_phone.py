"""A phone that goes quiet while parked (OwnTracks Significant mode) still makes a stop."""
from app.detect import detect
from tests.test_detect import CFG

T0 = 1_796_400_000
A = (33.6950, -117.8568)     # the place where the phone went quiet
B = (33.7400, -117.8400)     # about 5.3 km away


def pt(t, ll, acc=5):
    return {"tst": T0 + t, "lat": ll[0], "lon": ll[1], "acc": acc}


def drive_to_a():
    return [pt(-600 + 60 * i, (A[0] - 0.01 + 0.001 * i, A[1])) for i in range(9)]


def test_quiet_stop_lasts_until_the_next_point_minus_the_drive():
    pts = drive_to_a() + [pt(0, A), pt(46, A)] + [pt(3 * 3600, B)] + [pt(3 * 3600 + 60 * i, B) for i in range(1, 15)]
    items, drives = detect(pts, CFG)
    assert [i["kind"] for i in items] == ["stop", "stop"]
    a = items[0]
    assert a["arrive"] == T0 and a.get("quiet")
    # left about (5.3 km * 1.25 / 11.2 m/s) ~ 10 min before the next point
    assert 3 * 3600 - 15 * 60 < a["depart"] - T0 < 3 * 3600 - 5 * 60
    assert drives[0]["depart"] == a["depart"]


def test_one_lonely_point_is_not_a_quiet_stop():
    pts = drive_to_a() + [pt(0, A)] + [pt(3 * 3600 + 60 * i, B) for i in range(15)]
    items, _ = detect(pts, CFG)
    assert len(items) == 1 and items[0]["lat"] == B[0]


def test_today_open_stop_counts_time_up_to_now():
    pts = drive_to_a() + [pt(0, A), pt(46, A)]
    assert detect(pts, CFG)[0] == []                      # a past day: 46 s is noise
    items, _ = detect(pts, CFG, now=T0 + 19 * 60)          # today, 19 min later: here now
    assert len(items) == 1 and items[0]["kind"] == "stop" and items[0].get("open")
    assert items[0]["depart"] == T0 + 46                    # the departure stays at the last point
    assert detect(pts, CFG, now=T0 + 5 * 60)[0][0]["kind"] == "short"


def test_quiet_too_long_is_not_assumed():
    pts = drive_to_a() + [pt(0, A), pt(46, A)]
    assert detect(pts, CFG, now=T0 + 9 * 3600)[0] == []

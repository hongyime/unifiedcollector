"""Unit tests for strava pure normalize helpers (STAGE 2 safety net)."""
from datetime import datetime
from src.collectors.strava.parse import (
    normalize_training_activity,
    normalize_feed_activity,
    parse_activity_comment,
)


def test_training_numeric_passthrough():
    out = normalize_training_activity({
        "id": 99, "name": "Morning Run", "type": "Run",
        "distance": 10000, "moving_time": 3600, "elapsed_time": 3700,
        "total_elevation_gain": 120, "start_date": "2026-04-15T06:00:00Z",
    })
    assert out["id"] == 99
    assert out["distance"] == 10000
    assert out["moving_time"] == 3600
    assert out["type"] == "Run"


def test_training_unit_strings_parsed():
    out = normalize_training_activity({
        "id": 1, "name": "x", "type": "Ride",
        "distance": "9.99mi", "moving_time": "1h 2m 3s", "elapsed_time": "62:30",
    })
    assert out["distance"] == 9.99
    assert out["moving_time"] == 3723           # 1h2m3s
    assert out["elapsed_time"] == 62 * 60 + 30  # mm:ss


def test_training_human_date_to_iso():
    out = normalize_training_activity({
        "id": 2, "name": "y", "type": "Run",
        "start_date_local": "Wed, 4/15/2026",
    })
    assert out["start_date"].startswith("2026-04-15")


def test_feed_nested_activity():
    out = normalize_feed_activity({
        "activity": {"id": 555, "name": "Evening", "type": "Run",
                     "distance": 5000, "start_date": "2026-04-15T18:00:00Z"},
        "athlete": {"id": 7, "name": "Bryan"},
    })
    assert out["id"] == 555
    assert out["_athlete_id"] == 7
    assert out["_source"] == "following_feed"
    assert out["_athlete_name"] == "Bryan"


def test_feed_missing_id_returns_none():
    assert normalize_feed_activity({"activity": {"name": "no id"}}) is None
    assert normalize_feed_activity("notadict") is None
    assert normalize_feed_activity({"activity": {"id": 1}}) is None  # no start_date


def test_activity_comment_nested_athlete_live_shape():
    """Live ADPKudosAndComments shape (2026-12-05): author nested under
    "athlete", timestamp is an HTML <time> fragment. The old flat-key parser
    dropped every comment, so strava_activity_comments had 0 rows ever."""
    out = parse_activity_comment({
        "comment_id": 2616179211,
        "comment": "Great ride!",
        "timestamp": '<time class="timeago" datetime="2026-07-06T18:26:11Z">July 6, 2026</time>',
        "athlete": {"id": 12345, "id_str": "12345", "name": "Ann B.", "firstname": "Ann"},
    })
    assert out == {
        "athlete_id": 12345,
        "athlete_name": "Ann B.",
        "text": "Great ride!",
        "created_at": datetime(2026, 7, 6, 18, 26, 11),
    }


def test_activity_comment_legacy_flat_and_rejects():
    out = parse_activity_comment({"athleteId": "7", "athleteName": "X", "text": "hi", "timestamp": 86400})
    assert out["athlete_id"] == 7 and out["created_at"] == datetime(1970, 1, 2)
    assert parse_activity_comment({"comment": "no author"}) is None
    assert parse_activity_comment({"athlete": {"id": 1}, "comment": "  "}) is None
    assert parse_activity_comment("junk") is None


def test_parse_segment_efforts_from_activity_page_preload():
    from src.collectors.strava.parse import parse_distance_m, parse_segment_efforts

    html = (
        "<script>pageView.segmentEfforts().reset({\"efforts\":[{\"id\":\"3560452611895373176\","
        "\"segment_id\":21112752,\"name\":\"Otters and Lizards\","
        "\"distance\":\"2.63<abbr class='unit' title='kilometers'> km</abbr>\","
        "\"avg_grade_raw\":0.0,\"climb_category_desc\":\"NC\",\"elapsed_time_raw\":921,"
        "\"avg_hr_raw\":149.67,\"max_hr\":\"162\",\"avg_watts_raw\":273.7,\"avg_cadence\":\"96\","
        "\"start_index\":98,\"end_index\":1019,\"effort_rank\":null,\"private_segment\":false},"
        "{\"id\":\"x\",\"segment_id\":1}],\"hidden_efforts\":[]}); more();</script>"
    )
    efforts = parse_segment_efforts(html)
    assert len(efforts) == 1
    e = efforts[0]
    assert e["effort_id"] == 3560452611895373176 and e["segment_id"] == 21112752
    assert e["name"] == "Otters and Lizards" and e["distance_m"] == 2630.0
    assert e["climb_category"] == 0 and e["elapsed_time_s"] == 921
    assert e["start_index"] == 98 and e["end_index"] == 1019 and e["max_hr"] == 162.0
    assert parse_distance_m("1.5 mi") == 2414.0 and parse_distance_m("850 m") == 850.0
    assert parse_segment_efforts("<html>no efforts</html>") == []

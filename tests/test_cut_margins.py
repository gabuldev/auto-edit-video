"""Configurações → Cortes: the air around speech and the shortest pause cut."""
import pytest

from auto_edit import cut_margins, settings, snap
from auto_edit.intervals import build_keep_intervals


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTO_EDIT_HOME", str(tmp_path))
    for var, *_ in cut_margins.LIMITS.values():
        monkeypatch.delenv(var, raising=False)


def test_defaults_leave_a_little_air_before_and_after():
    assert cut_margins.pad_before() == 0.1
    assert cut_margins.pad_after() == 0.2
    assert cut_margins.min_silence() == 0.0


@pytest.mark.parametrize("raw, expected", [("0.35", 0.35), ("5", 1.0), ("-1", 0.0), ("abc", 0.1), ("nan", 0.1)])
def test_environment_values_stay_inside_the_limits(monkeypatch, raw, expected):
    monkeypatch.setenv("AUTO_EDIT_START_PADDING", raw)
    assert cut_margins.pad_before() == expected


def test_start_margin_gives_the_first_syllable_back(monkeypatch):
    monkeypatch.setenv("AUTO_EDIT_START_PADDING", "0.15")
    monkeypatch.setenv("AUTO_EDIT_END_PADDING", "0.3")
    plan = {"kept_segments": [{"start": 0.05, "end": 4.0}, {"start": 10.0, "end": 14.0}]}
    assert build_keep_intervals(plan, 60.0) == [(0.0, 4.3), (9.85, 14.3)]


def test_margins_never_overlap_the_neighbour(monkeypatch):
    monkeypatch.setenv("AUTO_EDIT_START_PADDING", "0.5")
    monkeypatch.setenv("AUTO_EDIT_END_PADDING", "0.5")
    plan = {"kept_segments": [{"start": 1.0, "end": 4.0}, {"start": 4.6, "end": 8.0}]}
    assert build_keep_intervals(plan, 60.0) == [(0.5, 8.5)]


def test_zero_margins_cut_exactly_on_the_plan(monkeypatch):
    monkeypatch.setenv("AUTO_EDIT_START_PADDING", "0")
    monkeypatch.setenv("AUTO_EDIT_END_PADDING", "0")
    plan = {"kept_segments": [{"start": 1.0, "end": 4.0}]}
    assert build_keep_intervals(plan, 60.0) == [(1.0, 4.0)]


def test_short_pauses_stay_but_content_cuts_go():
    cuts = [
        {"start": 2.0, "end": 2.3, "type": "silence"},
        {"start": 5.0, "end": 6.5, "type": "silence"},
        {"start": 8.0, "end": 8.2, "type": "filler"},
        {"start": 9.0, "end": 9.4},
    ]
    kept, notes = snap.keep_short_pauses(cuts, 0.5)
    assert kept == [cuts[1], cuts[2]]
    assert len(notes) == 2


def test_min_silence_off_by_default_changes_nothing():
    cuts = [{"start": 2.0, "end": 2.1, "type": "silence"}]
    assert snap.keep_short_pauses(cuts) == (cuts, [])


def test_snap_plan_applies_the_minimum_pause():
    plan = {"cuts": [{"start": 2.0, "end": 2.3, "type": "silence"}, {"start": 5.0, "end": 7.0, "type": "silence"}]}
    snapped, _ = snap.snap_plan(plan, [], 10.0, min_silence=0.5)
    assert [(c["start"], c["end"]) for c in snapped["cuts"]] == [(5.0, 7.0)]
    assert snapped["kept_segments"][0]["start"] == 0.0


def test_settings_save_the_cuts_and_feed_the_pipeline():
    saved = settings.save({"cuts": {"pad_before": 0.25, "pad_after": 0, "min_silence": 0.4}})
    assert saved["cuts"] == {"pad_before": 0.25, "pad_after": 0.0, "min_silence": 0.4}
    env = settings.env_from_settings({})
    assert env["AUTO_EDIT_START_PADDING"] == "0.25"
    assert env["AUTO_EDIT_END_PADDING"] == "0.0"  # zero is a choice, not "unset"
    assert env["AUTO_EDIT_MIN_SILENCE"] == "0.4"


def test_environment_still_wins_over_settings():
    settings.save({"cuts": {"pad_before": 0.25}})
    env = settings.env_from_settings({"AUTO_EDIT_START_PADDING": "0.05"})
    assert env["AUTO_EDIT_START_PADDING"] == "0.05"


@pytest.mark.parametrize("cuts", [{"pad_before": 1.5}, {"pad_after": -0.1}, {"min_silence": 4}, {"pad_before": "x"}, {"pad_after": True}])
def test_settings_refuse_values_outside_the_limits(cuts):
    with pytest.raises(settings.SettingsError):
        settings.save({"cuts": cuts})


def test_partial_update_keeps_the_other_margins():
    settings.save({"cuts": {"pad_before": 0.3}})
    saved = settings.save({"cuts": {"min_silence": 0.6}})
    assert saved["cuts"] == {"pad_before": 0.3, "pad_after": 0.2, "min_silence": 0.6}

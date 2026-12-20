"""Tests for tools/captioner.py — remap, interval building, word grouping."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from tools.captioner import (
    _remap,
    _build_kept_intervals,
    _remap_words,
    _group_words,
    _generate_srt,
    _format_srt_time,
    _is_existing_post_cut_usable,
    _ffmpeg_has_subtitles,
    _resolve_caption_ffmpeg,
)


# ── _remap ───────────────────────────────────────────────────────────────────


class TestRemap:
    def test_within_first_segment(self):
        kept = [(5.0, 15.0), (20.0, 30.0)]
        assert _remap(7.0, kept) == 2.0  # 7.0 - 5.0

    def test_within_second_segment(self):
        kept = [(5.0, 15.0), (20.0, 30.0)]
        # accumulated = 10.0 (from first segment), then 22.0 - 20.0 = 2.0
        assert _remap(22.0, kept) == 12.0

    def test_in_cut_region(self):
        kept = [(5.0, 15.0), (20.0, 30.0)]
        assert _remap(17.0, kept) is None  # between segments = cut

    def test_before_first_segment(self):
        kept = [(5.0, 15.0)]
        assert _remap(2.0, kept) is None  # before first kept

    def test_after_last_segment(self):
        kept = [(5.0, 15.0)]
        assert _remap(20.0, kept) is None  # after last kept

    def test_at_segment_boundary_start(self):
        kept = [(5.0, 15.0)]
        assert _remap(5.0, kept) == 0.0  # exactly at start

    def test_at_segment_boundary_end(self):
        kept = [(5.0, 15.0)]
        assert _remap(15.0, kept) == 10.0  # exactly at end


# ── _build_kept_intervals ───────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _zero_end_padding(monkeypatch):
    """Disable the cut margins so interval tests use exact boundary values."""
    monkeypatch.setenv("AUTO_EDIT_END_PADDING", "0")
    monkeypatch.setenv("AUTO_EDIT_START_PADDING", "0")


class TestBuildKeptIntervals:
    def test_from_kept_segments(self):
        plan = {"kept_segments": [{"start": 0, "end": 10}, {"start": 20, "end": 30}]}
        result = _build_kept_intervals(plan, 60.0)
        assert result == [(0.0, 10.0), (20.0, 30.0)]

    def test_from_cuts(self):
        plan = {"cuts": [{"start": 10, "end": 20}]}
        result = _build_kept_intervals(plan, 60.0)
        assert result == [(0.0, 10.0), (20.0, 60.0)]

    def test_cut_at_start(self):
        plan = {"cuts": [{"start": 0, "end": 5}]}
        result = _build_kept_intervals(plan, 60.0)
        assert result == [(5.0, 60.0)]

    def test_multiple_cuts(self):
        plan = {"cuts": [{"start": 5, "end": 10}, {"start": 20, "end": 25}]}
        result = _build_kept_intervals(plan, 60.0)
        assert result == [(0.0, 5.0), (10.0, 20.0), (25.0, 60.0)]


# ── _remap_words ─────────────────────────────────────────────────────────────


class TestRemapWords:
    def test_words_in_kept_region(self):
        words = [
            {"word": "hello", "start": 6.0, "end": 7.0},
            {"word": "world", "start": 8.0, "end": 9.0},
        ]
        kept = [(5.0, 15.0)]
        remapped, _ = _remap_words(words, [], kept)
        assert len(remapped) == 2
        assert remapped[0]["start"] == 1.0  # 6.0 - 5.0
        assert remapped[1]["word"] == "world"

    def test_words_in_cut_region_dropped(self):
        words = [
            {"word": "kept", "start": 6.0, "end": 7.0},
            {"word": "cut", "start": 17.0, "end": 18.0},  # in gap
        ]
        kept = [(5.0, 15.0), (20.0, 30.0)]
        remapped, _ = _remap_words(words, [], kept)
        assert len(remapped) == 1
        assert remapped[0]["word"] == "kept"

    def test_segments_remapped(self):
        segments = [{"text": "hello", "start": 6.0, "end": 9.0}]
        kept = [(5.0, 15.0)]
        _, remapped_segs = _remap_words([], segments, kept)
        assert len(remapped_segs) == 1
        assert remapped_segs[0]["start"] == 1.0

    def test_missing_fields_skipped(self):
        words = [{"word": "bad_entry"}]  # no start/end
        kept = [(0.0, 10.0)]
        remapped, _ = _remap_words(words, [], kept)
        assert len(remapped) == 0


# ── _is_existing_post_cut_usable ─────────────────────────────────────────────


class TestExistingPostCutUsable:
    """Guard against reusing a stale post_cut_transcription.json left over from a
    prior run on a reused workspace — the root cause of caption desync."""

    def _words(self, last_end):
        return [
            {"word": "a", "start": 0.0, "end": 1.0},
            {"word": "b", "start": last_end - 1.0, "end": last_end},
        ]

    def test_matches_edited_video(self):
        post_cut = {"duration": 90.0, "words": self._words(89.0)}
        assert _is_existing_post_cut_usable(post_cut, 90.0) is True

    def test_stale_shorter_duration_rejected(self):
        # London Bridge bug: stale file is 61.5s, edited video is 90s
        post_cut = {"duration": 61.5, "words": self._words(61.2)}
        assert _is_existing_post_cut_usable(post_cut, 90.0) is False

    def test_uncovered_tail_rejected(self):
        # Duration claims 90 but words stop at 40s → most of the video uncaptioned
        post_cut = {"duration": 90.0, "words": self._words(40.0)}
        assert _is_existing_post_cut_usable(post_cut, 90.0) is False

    def test_no_words_rejected(self):
        assert _is_existing_post_cut_usable({"duration": 90.0, "words": []}, 90.0) is False

    def test_missing_duration_rejected(self):
        assert _is_existing_post_cut_usable({"words": self._words(89.0)}, 90.0) is False

    def test_small_duration_drift_tolerated(self):
        # ffprobe vs sum-of-intervals can differ by a fraction of a second
        post_cut = {"duration": 90.4, "words": self._words(89.8)}
        assert _is_existing_post_cut_usable(post_cut, 90.0) is True


# ── _group_words ─────────────────────────────────────────────────────────────


class TestGroupWords:
    def test_groups_max_4_words(self):
        words = [{"word": f"w{i}", "start": i * 0.3, "end": i * 0.3 + 0.2} for i in range(8)]
        groups = _group_words(words)
        for group in groups:
            assert len(group) <= 4

    def test_gap_breaks_group(self):
        words = [
            {"word": "a", "start": 0.0, "end": 0.2},
            {"word": "b", "start": 0.3, "end": 0.5},
            {"word": "c", "start": 2.0, "end": 2.2},  # big gap
        ]
        groups = _group_words(words)
        assert len(groups) >= 2

    def test_empty_input(self):
        assert _group_words([]) == []


# ── SRT export ──────────────────────────────────────────────────────────────


class TestSrtExport:
    def test_format_srt_time_zero(self):
        assert _format_srt_time(0.0) == "00:00:00,000"

    def test_format_srt_time_seconds(self):
        assert _format_srt_time(1.5) == "00:00:01,500"

    def test_format_srt_time_minutes(self):
        assert _format_srt_time(65.123) == "00:01:05,123"

    def test_format_srt_time_hours(self):
        assert _format_srt_time(3661.0) == "01:01:01,000"

    def test_generate_srt(self, tmp_path):
        groups = [
            [{"word": "hello", "start": 0.0, "end": 0.5},
             {"word": "world", "start": 0.6, "end": 1.0}],
            [{"word": "test", "start": 2.0, "end": 2.5}],
        ]
        srt_path = tmp_path / "test.srt"
        _generate_srt(groups, srt_path)

        content = srt_path.read_text()
        assert "1\n" in content
        assert "hello world" in content
        assert "00:00:00,000 --> 00:00:01,000" in content
        assert "2\n" in content
        assert "test" in content

    def test_generate_srt_empty(self, tmp_path):
        srt_path = tmp_path / "empty.srt"
        _generate_srt([], srt_path)
        assert srt_path.read_text() == ""


# ── ffmpeg / libass resolution ────────────────────────────────────────────────


class TestFfmpegHasSubtitles:
    def test_true_when_filter_listed(self, monkeypatch):
        import tools.captioner as c

        class R:
            stdout = " .. subtitles         V->V       Render text subtitles onto input video using the libass library.\n"

        monkeypatch.setattr(c.subprocess, "run", lambda *a, **k: R())
        assert _ffmpeg_has_subtitles("/any/ffmpeg") is True

    def test_false_when_filter_absent(self, monkeypatch):
        import tools.captioner as c

        class R:
            stdout = " .. scale         V->V       Scale the input video.\n"

        monkeypatch.setattr(c.subprocess, "run", lambda *a, **k: R())
        assert _ffmpeg_has_subtitles("/any/ffmpeg") is False

    def test_false_when_binary_missing(self, monkeypatch):
        import tools.captioner as c

        def boom(*a, **k):
            raise OSError("no such binary")

        monkeypatch.setattr(c.subprocess, "run", boom)
        assert _ffmpeg_has_subtitles("/nope/ffmpeg") is False


class TestResolveCaptionFfmpeg:
    def test_env_override_wins_when_valid(self, monkeypatch):
        from auto_edit import caption_render as c

        monkeypatch.setenv("AUTO_EDIT_FFMPEG", "/opt/good/ffmpeg")
        monkeypatch.setattr(c, "_ffmpeg_has_subtitles", lambda b: b == "/opt/good/ffmpeg")
        assert _resolve_caption_ffmpeg() == "/opt/good/ffmpeg"

    def test_falls_back_to_path_binary(self, monkeypatch, tmp_path):
        from auto_edit import caption_render as c

        # a fake ffmpeg on PATH that "has" libass — ffmpeg.exe on Windows,
        # which a lookup for a bare "ffmpeg" missed ("sem libass" with libass)
        bindir = tmp_path / "bin"
        bindir.mkdir()
        fake = bindir / ("ffmpeg.exe" if sys.platform == "win32" else "ffmpeg")
        fake.write_text("#!/bin/sh\n")
        fake.chmod(0o755)
        monkeypatch.delenv("AUTO_EDIT_FFMPEG", raising=False)
        monkeypatch.setenv("PATH", str(bindir))
        monkeypatch.setattr(c, "_known_ffmpeg_locations", lambda: [])
        monkeypatch.setattr(c, "_ffmpeg_has_subtitles", lambda b: Path(b).parent == bindir)
        assert Path(_resolve_caption_ffmpeg()).name.lower() == fake.name

    def test_falls_back_to_known_locations_off_path(self, monkeypatch, tmp_path):
        """The desktop engine runs from the .venv: PATH only has Homebrew's
        ffmpeg (no libass) while nix's ffmpeg-full sits elsewhere."""
        from auto_edit import caption_render as c

        brew = tmp_path / "brew"
        brew.mkdir()
        (brew / "ffmpeg").write_text("#!/bin/sh\n")
        (brew / "ffmpeg").chmod(0o755)
        full = tmp_path / "nix-ffmpeg-full"
        full.write_text("#!/bin/sh\n")
        full.chmod(0o755)
        monkeypatch.delenv("AUTO_EDIT_FFMPEG", raising=False)
        monkeypatch.setenv("PATH", str(brew))
        monkeypatch.setattr(c, "_known_ffmpeg_locations", lambda: [str(tmp_path / "missing"), str(full)])
        monkeypatch.setattr(c, "_ffmpeg_has_subtitles", lambda b: b == str(full))
        assert _resolve_caption_ffmpeg() == str(full)

    def test_raises_actionable_error_when_none(self, monkeypatch):
        from auto_edit import caption_render as c

        monkeypatch.setattr(c, "_known_ffmpeg_locations", lambda: [])
        monkeypatch.delenv("AUTO_EDIT_FFMPEG", raising=False)
        monkeypatch.setenv("PATH", "/nonexistent-dir")
        monkeypatch.setattr(c, "_ffmpeg_has_subtitles", lambda b: False)
        with pytest.raises(RuntimeError, match="libass"):
            _resolve_caption_ffmpeg()


# ── caption() with the per-video "hidden" adjust ──────────────────────────────


def test_hidden_copies_the_cut_without_burning(tmp_path, monkeypatch):
    import json

    import tools.captioner as c

    words = [{"word": "oi", "start": 0.0, "end": 0.5}, {"word": "tchau", "start": 9.0, "end": 9.8}]
    (tmp_path / "pipeline.json").write_text(json.dumps({
        "type": "short", "caption_style": {"hidden": True}, "video_path": "x.mp4",
    }))
    (tmp_path / "post_cut_transcription.json").write_text(json.dumps({"duration": 10.0, "words": words}))
    (tmp_path / "edited_video.mp4").write_bytes(b"cut video")
    monkeypatch.setattr(c, "_get_duration", lambda v: 10.0)
    monkeypatch.setattr(c.caption_render, "video_size", lambda v: (1080, 1920))

    def no_burn(*a, **k):
        raise AssertionError("hidden must not burn")

    monkeypatch.setattr(c, "_burn_captions", no_burn)
    c.caption(tmp_path)
    assert (tmp_path / "captioned_video.mp4").read_bytes() == b"cut video"
    assert (tmp_path / "captions.srt").exists()
    assert (tmp_path / "captions.ass").exists()


# ── _burn_captions: .caption-fonts/ never stays in the workspace ────────────


def _ass(tmp_path):
    ass = tmp_path / "captions.ass"
    ass.write_text("")
    return ass


def test_burn_cleans_fonts_when_ffmpeg_run_raises(tmp_path, monkeypatch):
    import tools.captioner as c

    monkeypatch.setattr(c, "_resolve_caption_ffmpeg", lambda: "ffmpeg")

    def boom(*a, **k):
        assert (tmp_path / ".caption-fonts").is_dir()
        raise OSError("ffmpeg sumiu")

    monkeypatch.setattr(c.subprocess, "run", boom)
    with pytest.raises(OSError):
        c._burn_captions(tmp_path / "v.mp4", _ass(tmp_path), tmp_path / "out.mp4", "montserrat")
    assert not (tmp_path / ".caption-fonts").exists()


def test_burn_creates_no_fonts_when_ffmpeg_resolve_raises(tmp_path, monkeypatch):
    import tools.captioner as c

    def no_libass():
        raise RuntimeError("sem libass")

    monkeypatch.setattr(c, "_resolve_caption_ffmpeg", no_libass)
    with pytest.raises(RuntimeError):
        c._burn_captions(tmp_path / "v.mp4", _ass(tmp_path), tmp_path / "out.mp4", "montserrat")
    assert not (tmp_path / ".caption-fonts").exists()

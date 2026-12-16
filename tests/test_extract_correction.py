"""tools/extract.py: the transcript correction goes through the agent chosen in
Settings (not a hard-coded `claude`) and never stops the stage."""
from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

from auto_edit import agents

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def extract():
    if "whisper" not in sys.modules:
        try:
            import whisper  # noqa: F401
        except ImportError:  # CI without the heavy extra: the correction doesn't need it
            sys.modules["whisper"] = types.ModuleType("whisper")
    spec = importlib.util.spec_from_file_location("extract_tool", ROOT / "tools" / "extract.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _words():
    words = [
        {"word": "liguei", "start": 0.0, "end": 0.4, "confidence": 0.9},
        {"word": "o", "start": 0.4, "end": 0.5, "confidence": 0.95},
        {"word": "ZIGB", "start": 0.5, "end": 1.0, "confidence": 0.4},
    ]
    segments = [{"start": 0.0, "end": 1.0, "text": "liguei o ZIGB", "words": list(words)}]
    return words, segments


def test_uses_the_chosen_agent_and_applies_the_fix(extract, monkeypatch):
    asked = []

    def complete(prompt, *, timeout, images=None):
        asked.append(prompt)
        return 'Claro! ```json\n{"corrections": [{"index": 2, "corrected": "Zigbee"}]}\n```'

    monkeypatch.setattr(agents, "complete", complete)
    words, segments = extract._correct_transcription(*_words(), "casa com Zigbee", "pt")
    assert asked and "ZIGB" in asked[0]
    assert words[2]["word"] == "Zigbee" and words[2]["start"] == 0.5
    assert segments[0]["text"] == "liguei o Zigbee"


@pytest.mark.parametrize("error", [agents.AgentError("claude não encontrado"), FileNotFoundError("claude")])
def test_no_agent_keeps_the_whisper_text(extract, monkeypatch, error):
    def complete(prompt, *, timeout, images=None):
        raise error

    monkeypatch.setattr(agents, "complete", complete)
    words, segments = _words()
    assert extract._correct_transcription(words, segments, "", "pt") == (words, segments)


@pytest.mark.parametrize("answer", ["não sei", '{"corrections": "nada"}', "[1, 2]", '{"corrections": [{"index": "x"}]}'])
def test_a_bad_answer_keeps_the_whisper_text(extract, monkeypatch, answer):
    monkeypatch.setattr(agents, "complete", lambda prompt, *, timeout, images=None: answer)
    words, segments = _words()
    assert extract._correct_transcription(words, segments, "", "pt") == (words, segments)


def test_pipeline_json_is_read_as_utf8(extract, tmp_path):
    (tmp_path / "pipeline.json").write_bytes(json.dumps({"context": "edição de vídeo"}, ensure_ascii=False).encode())
    assert extract._load_pipeline(tmp_path)["context"] == "edição de vídeo"

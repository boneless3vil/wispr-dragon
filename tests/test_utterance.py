"""Unit tests for utterance-scoped transcription.

Covers the two pieces that make one-hotkey-press == one-transcription work:
``VoiceActivityDetector.trim`` (shave silence, never split) and
``PipelineRunner.process_utterance`` (transcribe the whole buffer in one pass).

Both are exercised with test doubles so no Silero model or Whisper weights are
needed — the real ones are covered by the e2e/integration tests.
"""

import numpy as np
import pytest

from wispr_dragon.audio.vad import VoiceActivityDetector
from wispr_dragon.config import Config
from wispr_dragon.server.pipeline_runner import PipelineRunner


# --- doubles ---------------------------------------------------------------

class _FakeVadModel:
    """Stands in for the Silero RNN; only reset_states() is used by trim()."""

    def __init__(self):
        self.resets = 0

    def reset_states(self):
        self.resets += 1


def _vad_with(stamps, **kwargs):
    """A VAD whose speech-timestamp lookup returns ``stamps``."""
    vad = VoiceActivityDetector(sample_rate=16000, **kwargs)
    vad._model = _FakeVadModel()
    vad._get_speech_timestamps = lambda *a, **k: stamps
    return vad


class _FakeResult:
    def __init__(self, text):
        self.text = text


class _FakeEngine:
    def __init__(self, text="hello there"):
        self.text = text
        self.calls = 0
        self.last_audio = None

    def transcribe(self, audio, **kwargs):
        self.calls += 1
        self.last_audio = audio
        return _FakeResult(self.text)


class _FakePost:
    def process(self, text, apply_formatting=True):
        return text.strip()


class _TrimVad:
    """VAD double for process_utterance: records the audio it was handed."""

    def __init__(self, result):
        self.result = result
        self.trim_calls = 0

    def trim(self, audio):
        self.trim_calls += 1
        return self.result


def _runner(engine=None, vad=None):
    runner = PipelineRunner(Config())
    runner.engine = engine or _FakeEngine()
    runner.vad = vad
    runner.post_processor = _FakePost()
    runner.hotword_mgr = None
    runner.mode_mgr = None
    return runner


# --- vad.trim --------------------------------------------------------------

def test_trim_returns_speech_span():
    audio = np.ones(16000, dtype=np.float32)
    vad = _vad_with([{"start": 1000, "end": 5000}], speech_pad_ms=0,
                    min_speech_duration_ms=0)
    out = vad.trim(audio)
    assert out is not None
    assert len(out) == 4000


def test_trim_never_splits_across_an_internal_pause():
    """The whole point: a mid-sentence gap stays INSIDE one returned span."""
    audio = np.ones(16000, dtype=np.float32)
    # Two speech runs with a silent gap between them (a natural pause).
    vad = _vad_with(
        [{"start": 0, "end": 1000}, {"start": 9000, "end": 10000}],
        speech_pad_ms=0, min_speech_duration_ms=0,
    )
    out = vad.trim(audio)
    assert out is not None
    # Spans first onset -> last offset, gap included; not two fragments.
    assert len(out) == 10000


def test_trim_returns_none_on_silence():
    """An accidental hotkey tap has no speech and must not reach Whisper."""
    vad = _vad_with([], speech_pad_ms=0, min_speech_duration_ms=0)
    assert vad.trim(np.zeros(16000, dtype=np.float32)) is None


def test_trim_returns_none_when_below_min_speech():
    audio = np.ones(16000, dtype=np.float32)
    vad = _vad_with([{"start": 0, "end": 100}], speech_pad_ms=0,
                    min_speech_duration_ms=250)  # 4000 samples required
    assert vad.trim(audio) is None


def test_trim_padding_is_clamped_to_bounds():
    audio = np.ones(1000, dtype=np.float32)
    vad = _vad_with([{"start": 0, "end": 1000}], speech_pad_ms=100,
                    min_speech_duration_ms=0)
    out = vad.trim(audio)
    assert out is not None and len(out) == 1000  # no out-of-range slicing


def test_trim_resets_model_state_around_the_call():
    """Silero is a streaming RNN — state must not leak across utterances."""
    vad = _vad_with([{"start": 0, "end": 1000}], speech_pad_ms=0,
                    min_speech_duration_ms=0)
    vad.trim(np.ones(2000, dtype=np.float32))
    assert vad._model.resets >= 2  # before and after


def test_trim_raises_without_a_loaded_model():
    vad = VoiceActivityDetector()
    with pytest.raises(RuntimeError):
        vad.trim(np.zeros(100, dtype=np.float32))


def test_trim_handles_empty_audio():
    vad = _vad_with([{"start": 0, "end": 10}])
    assert vad.trim(np.zeros(0, dtype=np.float32)) is None


# --- process_utterance -----------------------------------------------------

def test_process_utterance_transcribes_whole_buffer_once():
    engine = _FakeEngine("one clean sentence")
    audio = np.ones(8000, dtype=np.float32)
    runner = _runner(engine, vad=_TrimVad(audio))
    assert runner.process_utterance(audio) == "one clean sentence"
    assert engine.calls == 1


def test_process_utterance_trims_before_transcribing():
    engine = _FakeEngine()
    trimmed = np.ones(500, dtype=np.float32)
    vad = _TrimVad(trimmed)
    runner = _runner(engine, vad=vad)
    runner.process_utterance(np.ones(8000, dtype=np.float32))
    assert vad.trim_calls == 1
    assert len(engine.last_audio) == 500, "engine should see the trimmed audio"


def test_process_utterance_skips_trim_when_disabled():
    engine = _FakeEngine()
    vad = _TrimVad(np.ones(10, dtype=np.float32))
    runner = _runner(engine, vad=vad)
    runner.process_utterance(np.ones(8000, dtype=np.float32), trim=False)
    assert vad.trim_calls == 0
    assert len(engine.last_audio) == 8000


def test_process_utterance_returns_empty_on_silence():
    """vad.trim() -> None means no speech; don't invent a transcript."""
    engine = _FakeEngine("hallucinated")
    runner = _runner(engine, vad=_TrimVad(None))
    assert runner.process_utterance(np.zeros(8000, dtype=np.float32)) == ""
    assert engine.calls == 0, "silence must never reach the engine"


def test_process_utterance_works_without_a_vad():
    engine = _FakeEngine("no vad")
    runner = _runner(engine, vad=None)
    assert runner.process_utterance(np.ones(8000, dtype=np.float32)) == "no vad"


def test_process_utterance_rejects_empty_and_bad_input():
    runner = _runner()
    assert runner.process_utterance(np.zeros(0, dtype=np.float32)) == ""
    assert runner.process_utterance("not an array") == ""


def test_process_utterance_returns_empty_without_engine():
    runner = _runner()
    runner.engine = None
    assert runner.process_utterance(np.ones(100, dtype=np.float32)) == ""


# --- process_chunk framing ----------------------------------------------------

class _ScriptedVadModel:
    """Silero double: every window is 'speech'; records window sizes."""

    def __init__(self):
        self.windows = []

    def __call__(self, window, sample_rate):
        self.windows.append(len(window))

        class _C:
            @staticmethod
            def item():
                return 0.9
        return _C()

    def reset_states(self):
        pass


class _StatefulVadModel(_ScriptedVadModel):
    """Deep-copyable Silero double whose 'RNN state' is the windows seen since
    the last reset."""

    def __init__(self):
        super().__init__()
        self.state = 0
        self.resets = 0

    def __call__(self, window, sample_rate):
        self.state += 1
        return super().__call__(window, sample_rate)

    def reset_states(self):
        self.state = 0
        self.resets += 1


def _loaded_vad(**kwargs):
    vad = VoiceActivityDetector(sample_rate=16000, max_buffer_seconds=60, **kwargs)
    vad._model = _StatefulVadModel()
    vad._get_speech_timestamps = lambda *a, **k: []
    return vad


# --- vad.clone (one VAD per legacy stream) ------------------------------------

def test_clone_is_independent_of_source_and_siblings():
    """Speech fed to one clone leaves the source and its other clones untouched."""
    pytest.importorskip("torch")
    source = _loaded_vad()
    a, b = source.clone(), source.clone()
    assert a._model is not source._model and a._model is not b._model
    for _ in range(10):
        a.process_chunk(np.ones(480, dtype=np.float32))
    assert a._buffered > 0 and a._model.state > 0
    for other in (source, b):
        assert other._speech_buffer == [] and other._buffered == 0
        assert len(other._residual) == 0 and not other._is_speaking
        assert other._model.state == 0
    assert source._model.resets == 0, "cloning must not reset the source's RNN"


def test_clone_starts_reset_and_leaves_the_sources_buffer_alone():
    pytest.importorskip("torch")
    source = _loaded_vad()
    for _ in range(5):
        source.process_chunk(np.ones(480, dtype=np.float32))
    buffered, residual = source._buffered, source._residual.copy()
    twin = source.clone()
    assert twin._speech_buffer == [] and twin._buffered == 0 and not twin._is_speaking
    assert len(twin._residual) == 0 and twin._model.state == 0
    assert source._buffered == buffered == sum(len(c) for c in source._speech_buffer)
    assert np.array_equal(source._residual, residual)


def test_clone_keeps_the_settings():
    source = _loaded_vad(threshold=0.7, silence_duration_ms=300,
                         min_speech_duration_ms=100, speech_pad_ms=50)
    twin = source.clone()
    for attr in ("sample_rate", "threshold", "silence_samples", "min_speech_samples",
                 "speech_pad_samples", "max_buffer_samples"):
        assert getattr(twin, attr) == getattr(source, attr), attr
    assert twin._get_speech_timestamps is source._get_speech_timestamps


def test_clone_requires_a_loaded_model():
    with pytest.raises(RuntimeError):
        VoiceActivityDetector().clone()


def test_clone_falls_back_to_a_fresh_load_when_the_model_cannot_be_copied(monkeypatch):
    class _Uncopyable(_StatefulVadModel):
        def __deepcopy__(self, memo):
            raise TypeError("cannot deepcopy this ScriptModule")

    source = _loaded_vad()
    source._model = _Uncopyable()
    fresh = _StatefulVadModel()
    loads = []

    def fake_load(self):
        loads.append(self)
        self._model = fresh

    def network_load(self):
        raise AssertionError("the clone fallback must not use load() (it can hit the network)")

    monkeypatch.setattr(VoiceActivityDetector, "_load_from_hub_cache", fake_load)
    monkeypatch.setattr(VoiceActivityDetector, "load", network_load)
    twin = source.clone()
    assert loads == [twin]
    assert twin._model is fresh
    assert isinstance(source._model, _Uncopyable)


def _fake_hub(monkeypatch, hub_dir):
    """Point torch.hub at ``hub_dir`` and record hub loads instead of doing them."""
    torch = pytest.importorskip("torch")
    calls = []

    def fake_hub_load(repo_or_dir, model, *args, source="github", **kwargs):
        calls.append((repo_or_dir, model, source))
        if source != "local":
            raise AssertionError("must not fetch from GitHub")
        return _StatefulVadModel(), [lambda *a, **k: []]

    monkeypatch.setattr(torch.hub, "get_dir", lambda: str(hub_dir))
    monkeypatch.setattr(torch.hub, "load", fake_hub_load)
    return calls


def test_hub_cache_load_uses_the_local_checkout(monkeypatch, tmp_path):
    repo = tmp_path / "snakers4_silero-vad_master"
    repo.mkdir()
    (repo / "hubconf.py").write_text("")
    calls = _fake_hub(monkeypatch, tmp_path)
    vad = VoiceActivityDetector()
    vad._load_from_hub_cache()
    assert calls == [(str(repo), "silero_vad", "local")]
    assert isinstance(vad._model, _StatefulVadModel)


def test_hub_cache_load_without_a_cache_fails_instead_of_downloading(monkeypatch, tmp_path):
    calls = _fake_hub(monkeypatch, tmp_path)  # empty hub dir
    with pytest.raises(RuntimeError):
        VoiceActivityDetector()._load_from_hub_cache()
    assert calls == []


def _cached_silero_repo():
    """The developer's cached Silero hub checkout, or None (CI has none).

    conftest points HOME at a sandbox, so look under the real home directory —
    read-only, and never download.
    """
    import os
    from pathlib import Path

    hubs = []
    if os.environ.get("TORCH_HOME"):
        hubs.append(Path(os.environ["TORCH_HOME"]) / "hub")
    try:
        import pwd
        hubs.append(Path(pwd.getpwuid(os.getuid()).pw_dir) / ".cache" / "torch" / "hub")
    except (ImportError, KeyError):
        pass
    for hub in hubs:
        repo = hub / "snakers4_silero-vad_master"
        if (repo / "hubconf.py").is_file():
            return repo
    return None


def test_clone_of_the_real_silero_model_has_independent_rnn_state():
    """The design's risky assumption: deepcopy of the TorchScript model works
    on the installed torch and the copies share no RNN state."""
    torch = pytest.importorskip("torch")
    repo = _cached_silero_repo()
    if repo is None:
        pytest.skip("Silero VAD is not in the local torch hub cache")
    model, utils = torch.hub.load(str(repo), "silero_vad", source="local")
    source = VoiceActivityDetector(sample_rate=16000)
    source._model, source._get_speech_timestamps = model, utils[0]
    twin = source.clone()
    assert twin._model is not source._model

    t = np.arange(512 * 20) / 16000
    voiced = (0.3 * sum(np.sin(2 * np.pi * 140 * k * t) / k for k in range(1, 20))
              * 0.5 * (1 + np.sin(2 * np.pi * 4 * t))).astype(np.float32)
    noise = (np.random.default_rng(0).standard_normal(512 * 20) * 0.05).astype(np.float32)

    def scores(m, audio):
        return [m(torch.from_numpy(audio[i:i + 512]), 16000).item()
                for i in range(0, len(audio), 512)]

    source._model.reset_states()
    reference = scores(source._model, noise)
    source._model.reset_states()
    scores(twin._model, voiced)  # advance only the twin's RNN state
    assert scores(source._model, noise) == reference, "the clone shares state with the source"
    assert scores(twin._model, noise) != reference, "state should matter (test is vacuous)"


# --- process(audio, vad=...) / new_stream_vad ----------------------------------

class _ChunkVad:
    """process_chunk double: returns a canned segment, counts calls."""

    def __init__(self, segment):
        self.segment = segment
        self.calls = 0

    def process_chunk(self, audio):
        self.calls += 1
        return self.segment


def test_process_uses_the_streams_own_vad():
    engine = _FakeEngine()
    shared = _ChunkVad(np.ones(100, dtype=np.float32))
    own = _ChunkVad(np.ones(700, dtype=np.float32))
    runner = _runner(engine, vad=shared)
    runner.process(np.ones(480, dtype=np.float32), vad=own)
    assert (own.calls, shared.calls) == (1, 0)
    assert len(engine.last_audio) == 700


def test_process_without_a_vad_uses_the_pipelines_own():
    engine = _FakeEngine()
    shared = _ChunkVad(np.ones(100, dtype=np.float32))
    runner = _runner(engine, vad=shared)
    runner.process(np.ones(480, dtype=np.float32))
    assert shared.calls == 1
    assert len(engine.last_audio) == 100


def test_process_with_vad_none_fails_loudly_when_the_pipeline_has_a_vad():
    """A server stream must never fall back onto the shared (trim) VAD."""
    engine = _FakeEngine()
    shared = _ChunkVad(np.ones(100, dtype=np.float32))
    runner = _runner(engine, vad=shared)
    with pytest.raises(ValueError):
        runner.process(np.ones(480, dtype=np.float32), vad=None)
    assert shared.calls == 0 and engine.calls == 0


def test_process_with_vad_none_transcribes_raw_when_there_is_no_vad():
    engine = _FakeEngine()
    runner = _runner(engine, vad=None)
    runner.process(np.ones(480, dtype=np.float32), vad=None)
    assert len(engine.last_audio) == 480


def test_process_returns_empty_while_the_stream_vad_collects():
    engine = _FakeEngine()
    runner = _runner(engine, vad=_ChunkVad(np.ones(10, dtype=np.float32)))
    assert runner.process(np.ones(480, dtype=np.float32), vad=_ChunkVad(None)) == ""
    assert engine.calls == 0


def test_new_stream_vad_clones_the_shared_vad():
    class _Clonable:
        def clone(self):
            return _Clonable()

    shared = _Clonable()
    runner = _runner(vad=shared)
    a, b = runner.new_stream_vad(), runner.new_stream_vad()
    assert isinstance(a, _Clonable) and a is not b and shared not in (a, b)


def test_new_stream_vad_is_none_without_a_vad():
    assert _runner(vad=None).new_stream_vad() is None


@pytest.mark.parametrize("frame", [480, 1600])
def test_process_chunk_never_pads_odd_frames(frame):
    pytest.importorskip("torch")
    vad = VoiceActivityDetector(sample_rate=16000, max_buffer_seconds=60)
    vad._model = _ScriptedVadModel()
    fed = 0
    for _ in range(50):
        vad.process_chunk(np.ones(frame, dtype=np.float32))
        fed += frame
    buffered = sum(len(c) for c in vad._speech_buffer)
    # Only whole 512-sample windows are scored; the remainder carries over.
    assert set(vad._model.windows) == {512}
    assert buffered == fed - fed % 512
    assert all(np.all(c == 1.0) for c in vad._speech_buffer), "no zero padding"

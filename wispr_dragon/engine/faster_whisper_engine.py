"""faster-whisper (CTranslate2) transcription backend."""

import logging
import re

import numpy as np

from .base import TranscriptionEngine, TranscriptionResult, TranscriptionSegment

logger = logging.getLogger(__name__)


# An invented ending: its first word is a wild guess and the rest is crammed into
# no time at all, e.g. Thank(p=0.02) you(0 s) very(0 s) much. A real "Thank you"
# measures p > 0.95 with normal durations.
_TAIL_MAX_PROBABILITY = 0.25
_TAIL_CRAMMED_S = 0.05
_TAIL_MAX_WORDS = 15
_TAIL_SIGN_OFF = re.compile(
    r"(thank you|thanks for|see you|bye|have a (great|good|nice)|we'll be right back)\b|you\W*$",
    re.IGNORECASE)


def _invented_tail_start(words: list[dict]) -> int:
    """Index of the first word of an invented ending, or ``len(words)``.

    Never 0: an ending follows something, and badly heard speech looks alike.
    """
    for i in range(max(1, len(words) - _TAIL_MAX_WORDS), len(words)):
        if words[i]["probability"] >= _TAIL_MAX_PROBABILITY:
            continue
        if _TAIL_SIGN_OFF.match("".join(w["word"] for w in words[i:]).strip()):
            return i
        rest = words[i + 1:] or words[i:]
        crammed = sum(w["end"] - w["start"] < _TAIL_CRAMMED_S for w in rest)
        if crammed * 2 >= len(rest):
            return i
    return len(words)


class FasterWhisperEngine(TranscriptionEngine):
    """Transcription engine using faster-whisper (CTranslate2).

    Best performance on CUDA and CPU. AMD GPUs work too: CTranslate2 shipped an
    official ROCm/HIP backend in v4.7.0 (2026-02) with upstream ROCm wheels.
    It's a hipified port of the CUDA backend, so AMD is still selected with
    ``device="cuda"`` — there is no separate "rocm" device type.
    """

    def __init__(self):
        self._model = None

    @property
    def name(self) -> str:
        return "faster-whisper"

    def is_available(self) -> bool:
        try:
            import faster_whisper  # noqa: F401
            return True
        except ImportError:
            return False

    def load_model(self, model_size: str = "medium.en", device: str = "auto",
                   compute_type: str = "auto") -> None:
        from faster_whisper import WhisperModel

        if device == "auto":
            device = self._detect_device()
        if compute_type == "auto":
            compute_type = "float16" if device in ("cuda", "rocm") else "int8"

        # CTranslate2 (CUDA-12 build) dlopens cuBLAS/cuDNN by soname at first
        # inference. Preload the CUDA-12 libs now so that lookup succeeds even
        # when torch supplies a different CUDA major. No-op off CUDA.
        if device == "cuda":
            from ._cuda_libs import preload_cuda12_libs
            preload_cuda12_libs()

        logger.info(
            "Loading faster-whisper model=%s device=%s compute_type=%s",
            model_size, device, compute_type,
        )
        self._model = WhisperModel(
            model_size, device=device, compute_type=compute_type,
        )

    def transcribe(
        self,
        audio: np.ndarray,
        language: str = "en",
        initial_prompt: str = "",
        hotwords: str = "",
        beam_size: int = 5,
    ) -> TranscriptionResult:
        if self._model is None:
            raise RuntimeError("Model not loaded. Call load_model() first.")

        segments_gen, info = self._model.transcribe(
            audio,
            language=language,
            initial_prompt=initial_prompt or None,
            hotwords=hotwords or None,
            beam_size=beam_size,
            word_timestamps=True,
            vad_filter=True,
            # Hallucination guards. Whisper invents stock phrases ("Thank you.",
            # "Thanks for watching!") when handed near-silence, and will happily
            # repeat them once they enter its context:
            #   temperature=0.0        -> greedy; no sampling fallback to invent from
            #   condition_on_previous_text=False -> a hallucination can't seed the next segment
            #   no_speech_threshold    -> drop segments the model itself judges silent
            #   hallucination_silence_threshold -> drop low-confidence words crammed in
            #     around silence, e.g. "Thanks for watching!" after a short phrase
            temperature=0.0,
            condition_on_previous_text=False,
            no_speech_threshold=0.6,
            hallucination_silence_threshold=0.5,  # needs word_timestamps
        )

        segments = []
        for seg in segments_gen:
            words = []
            if seg.words:
                words = [
                    {"word": w.word, "start": w.start, "end": w.end, "probability": w.probability}
                    for w in seg.words
                ]
            segment = TranscriptionSegment(
                text=seg.text.strip(),
                start=seg.start,
                end=seg.end,
                confidence=seg.avg_logprob,
                words=words,
            )
            segments.append(segment)
        segments = self._drop_invented_tail(segments)

        return TranscriptionResult(
            text=" ".join(s.text for s in segments),
            segments=segments,
            language=info.language,
            duration=info.duration,
        )

    @staticmethod
    def _drop_invented_tail(segments: list) -> list:
        """Remove text Whisper made up after the speech ended."""
        words = [w for s in segments for w in s.words]
        cut = _invented_tail_start(words)
        if cut == len(words):
            return segments
        logger.debug("Dropped %d invented word(s) at the end", len(words) - cut)
        kept = []
        for segment in segments:
            n = len(segment.words)
            if cut < n:
                segment.words = segment.words[:max(cut, 0)]
                segment.text = "".join(w["word"] for w in segment.words).strip()
                if segment.words:
                    segment.end = segment.words[-1]["end"]
            if segment.text:
                kept.append(segment)
            cut -= n
        return kept

    def _detect_device(self) -> str:
        try:
            import torch
            if torch.cuda.is_available():
                return "cuda"  # faster-whisper uses CUDA API for both NVIDIA and AMD
        except ImportError:
            pass
        return "cpu"

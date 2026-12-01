"""Pipeline runner extracted from main.py for reuse in server mode."""

import logging
import numpy as np

from wispr_dragon.config import Config
from wispr_dragon.correction.dictionary import UserDictionary
from wispr_dragon.correction.hotwords import HotwordManager
from wispr_dragon.correction.post_processor import PostProcessor
from wispr_dragon.engine import create_engine

logger = logging.getLogger(__name__)

# process()'s default: "the one stream this pipeline serves" — use self.vad.
# Distinct from an explicit vad=None, so a server session can never fall back
# onto the shared VAD by accident.
_OWN_VAD = object()


class PipelineRunner:
    """Encapsulates the speech processing pipeline for reusable execution.

    The server is a recognizer only: transcribe, then apply vocabulary and
    spoken formatting. Modes, commands and macros are not run here — the
    server only ever sends text back to the client.
    """

    def __init__(self, config: Config):
        """Initialize pipeline with components.

        Args:
            config: Config object with engine, correction, security settings
        """
        self.config = config
        self.engine = None
        self.vad = None
        self.dictionary = None
        self.post_processor = None
        self.hotword_mgr = None

    def load(self, vad_enabled: bool = True) -> bool:
        """Load all pipeline components (model, VAD, etc.).

        Args:
            vad_enabled: Whether to load Voice Activity Detector

        Returns:
            True if load successful, False otherwise
        """
        try:
            logger.info("Loading pipeline components...")

            # Initialize dictionary and hotwords
            self.dictionary = UserDictionary(self.config.user_dir / "user_dictionary.json")
            self.hotword_mgr = HotwordManager(
                self.dictionary,
                self.config.correction.max_hotwords,
            )

            # Initialize post-processor
            self.post_processor = PostProcessor(
                self.dictionary,
                fuzzy_threshold=self.config.correction.fuzzy_match_score,
                auto_apply_threshold=self.config.correction.auto_apply_threshold,
            )

            # Create and load engine
            self.engine = create_engine(self.config)
            logger.info("Loading model: %s", self.config.engine.model_size)
            self.engine.load_model(
                self.config.engine.model_size,
                device=self.config.engine.device,
                compute_type=self.config.engine.compute_type,
            )
            logger.info("Model loaded successfully")

            # Load VAD if enabled
            if vad_enabled:
                from wispr_dragon.audio.vad import VoiceActivityDetector
                self.vad = VoiceActivityDetector(
                    sample_rate=self.config.audio.sample_rate,
                    threshold=self.config.audio.vad_threshold,
                    silence_duration_ms=self.config.audio.silence_duration_ms,
                    min_speech_duration_ms=self.config.audio.min_speech_duration_ms,
                )
                self.vad.load()
                logger.info("VAD loaded")

            return True

        except Exception:
            logger.exception("Failed to load pipeline")
            return False

    def new_stream_vad(self):
        """A private VAD for one continuously streamed (legacy) connection.

        ``self.vad`` is shared by every connection and used only to trim whole
        utterances (stateless across calls). A stream that the VAD segments
        needs its own speech buffer and Silero RNN state, or concurrent streams
        would interleave and reset each other. Engine thread only.

        Returns:
            A VoiceActivityDetector, or None when the pipeline runs without one.
        """
        if self.vad is None:
            return None
        return self.vad.clone()

    def process(self, audio: np.ndarray, vad=_OWN_VAD) -> str:
        """Process audio chunk through VAD and transcription.

        Args:
            audio: numpy array of float32 audio samples
            vad: the stream's own VAD from :meth:`new_stream_vad` (a server
                session always passes it). Omitted: a single-stream caller
                uses ``self.vad``. None: no VAD — only valid when the pipeline
                has none either.

        Returns:
            Transcribed text string, or empty string if nothing detected

        Raises:
            ValueError: ``vad=None`` while the pipeline has a VAD — a stream
                that lost its own VAD must not share the trim VAD.
        """
        if vad is _OWN_VAD:
            vad = self.vad
        elif vad is None and self.vad is not None:
            raise ValueError("process(vad=None) on a pipeline with a VAD: "
                             "each stream needs its own (new_stream_vad)")

        if not self.engine:
            logger.error("Pipeline not loaded")
            return ""

        if not isinstance(audio, np.ndarray):
            return ""

        if audio.size == 0:
            return ""

        try:
            audio_data = audio

            if vad is not None:
                speech_segment = vad.process_chunk(audio)
                if speech_segment is None:
                    return ""
                audio_data = speech_segment
            else:
                audio_data = audio.flatten()

            return self._transcribe_and_format(audio_data)

        except Exception:
            logger.exception("Error processing audio")
            return ""

    def process_utterance(self, audio: np.ndarray, trim: bool = True) -> str:
        """Transcribe one complete utterance in a single pass.

        The caller (the server, on ``utterance_end``) has already buffered the
        whole hotkey-delimited utterance. Transcribing it as one unit — rather
        than per VAD segment — is what stops a sentence with natural pauses from
        being shredded into context-starved fragments.

        Args:
            audio: the whole utterance, float32.
            trim: shave leading/trailing silence with the VAD (never splits).

        Returns:
            Post-processed text, or "" if there was no speech.
        """
        if not self.engine:
            logger.error("Pipeline not loaded")
            return ""
        if not isinstance(audio, np.ndarray) or audio.size == 0:
            return ""

        try:
            audio_data = audio.flatten()
            if trim and self.vad is not None:
                trimmed = self.vad.trim(audio_data)
                if trimmed is None:
                    return ""  # silence only — e.g. an accidental hotkey tap
                audio_data = trimmed

            return self._transcribe_and_format(audio_data)

        except Exception:
            logger.exception("Error processing utterance")
            return ""

    def _transcribe_and_format(self, audio_data: np.ndarray) -> str:
        """Run the engine over ready-to-transcribe audio and post-process it."""
        if audio_data.size == 0:
            return ""

        result = self.engine.transcribe(
            audio_data,
            language=self.config.engine.language,
            initial_prompt=self.hotword_mgr.get_initial_prompt() if self.hotword_mgr else "",
            hotwords=self.hotword_mgr.get_hotwords() if self.hotword_mgr else "",
            beam_size=self.config.engine.beam_size,
        )

        if not result or not result.text.strip():
            return ""

        return self.post_processor.process(result.text)

    def unload(self) -> None:
        """Cleanup resources."""
        if self.engine:
            self.engine = None
        if self.vad:
            self.vad = None
        logger.info("Pipeline unloaded")

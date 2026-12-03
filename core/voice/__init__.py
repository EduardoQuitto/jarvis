"""Voice services: local speech-to-text, TTS, and wake word detection."""

import asyncio
import threading
import math
import struct

from core.logger import get_logger

logger = get_logger("jarvis.voice")


class SpeechToText:
    """Local speech-to-text service backed by faster-whisper.

    Audio input must be mono, 16 kHz, float32 PCM samples serialized
    as little-endian bytes. The model is loaded lazily on first use.
    """

    def __init__(
        self,
        model_size: str = "base",
        device: str = "cpu",
        compute_type: str = "int8",
    ):
        self._model_size = model_size
        self._device = device
        self._compute_type = compute_type
        self._model = None
        self._model_lock = threading.Lock()

    def _get_model(self):
        """Load the Whisper model only when transcription is requested."""
        if self._model is None:
            with self._model_lock:
                if self._model is None:
                    from faster_whisper import WhisperModel

                    logger.info(
                        "Loading STT model '%s' on %s",
                        self._model_size,
                        self._device,
                    )
                    self._model = WhisperModel(
                        self._model_size,
                        device=self._device,
                        compute_type=self._compute_type,
                    )
        return self._model

    async def transcribe(self, audio_data: bytes, language: str = "pt") -> str:
        """Transcribe mono 16 kHz float32 PCM bytes into text."""
        if not audio_data:
            return ""

        if len(audio_data) % 4 != 0:
            raise ValueError(
                "Audio must contain complete float32 PCM samples."
            )

        return await asyncio.to_thread(
            self._transcribe_sync, audio_data, language
        )

    def _transcribe_sync(self, audio_data: bytes, language: str) -> str:
        samples = [
            sample[0]
            for sample in struct.iter_unpack("<f", audio_data)
        ]

        if not all(math.isfinite(sample) for sample in samples):
            raise ValueError("Audio contains invalid float32 samples.")

        model = self._get_model()

        try:
            import numpy as np
        except ImportError:
            audio = samples
        else:
            audio = np.asarray(samples, dtype=np.float32)

        segments, _info = model.transcribe(
            audio,
            language=language,
            vad_filter=True,
        )
        return " ".join(
            segment.text.strip() for segment in segments
        ).strip()


class SpeechToTextStub(SpeechToText):
    """Backward-compatible name for the speech-to-text service."""


class TextToSpeechStub:
    """Stub for local text-to-speech; Piper integration comes later."""

    def __init__(self):
        logger.info("TTS stub initialized (not yet functional)")

    async def synthesize(self, text: str, voice: str = "default") -> bytes:
        logger.warning("TTS synthesize called but not implemented")
        return b""


class WakeWordDetectorStub:
    """Stub for wake-word detection; openWakeWord integration comes later."""

    def __init__(self, wake_word: str = "JARVIS"):
        self._wake_word = wake_word
        logger.info("Wake word detector stub initialized for '%s'", wake_word)

    async def detect(self, audio_chunk: bytes) -> bool:
        return False

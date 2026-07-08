"""
PETER Voice Architecture
=========================
Microphone → faster-whisper → VoiceTranscribed event → Intent Engine

This is the foundational voice pipeline, NOT a feature-complete assistant.
Voice is just another input channel. The event bus handles the rest.

Requires
--------
    pip install faster-whisper sounddevice numpy

Model
-----
    Uses faster-whisper "base" by default (runs locally, ~150MB).
    Override with env var: PETER_WHISPER_MODEL=small|medium|large

Usage
-----
    from peter.runtime.voice import voice_runtime
    voice_runtime.attach_bus(bus)
    await voice_runtime.start()     # starts mic loop
    await voice_runtime.stop()

On transcription, emits VoiceTranscribed event to the bus.
Consumers (e.g. the REPL or server) subscribe and pipe text to the intent engine.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path

import numpy as np

logger = logging.getLogger("peter.runtime.voice")

WHISPER_MODEL   = os.environ.get("PETER_WHISPER_MODEL", "base")
SAMPLE_RATE     = 16_000
CHUNK_SECONDS   = 0.5
SILENCE_THRESH  = 0.01       # RMS below this = silence
SILENCE_SECONDS = 1.5        # wait this long after speech before transcribing
MAX_RECORD_SEC  = 30         # hard cap to avoid infinite recording


class VoiceRuntime:
    """
    Persistent microphone runtime.
    Listens continuously, detects speech segments, transcribes, emits events.

    State machine per utterance
    ---------------------------
    IDLE → speech detected → RECORDING → silence > threshold → TRANSCRIBING → IDLE
    """

    def __init__(self):
        self._bus              = None
        self._running          = False
        self._mic_task: asyncio.Task | None = None
        self._model            = None       # lazy-loaded
        self._loop: asyncio.AbstractEventLoop | None = None

    def attach_bus(self, bus) -> None:
        self._bus = bus

    # ── Public API ────────────────────────────────────────────────────────────

    async def start(self) -> bool:
        """Start the mic listener. Returns False if deps missing."""
        if not self._check_deps():
            return False
        if self._running:
            return True
        self._running = True
        self._loop    = asyncio.get_running_loop()
        self._mic_task = asyncio.create_task(
            self._mic_loop(), name="peter:voice_mic"
        )
        from peter.runtime.events import VoiceListeningStarted
        if self._bus:
            self._bus.emit(VoiceListeningStarted())
        logger.info("Voice: microphone started")
        return True

    async def stop(self) -> None:
        self._running = False
        if self._mic_task:
            self._mic_task.cancel()
            try:
                await self._mic_task
            except asyncio.CancelledError:
                pass
        from peter.runtime.events import VoiceListeningStopped
        if self._bus:
            self._bus.emit(VoiceListeningStopped())
        logger.info("Voice: microphone stopped")

    # ── Internal ──────────────────────────────────────────────────────────────

    def _check_deps(self) -> bool:
        try:
            import sounddevice  # noqa
            import faster_whisper  # noqa
            return True
        except ImportError as e:
            logger.error(f"Voice deps missing: {e}. Run: pip install faster-whisper sounddevice")
            return False

    def _load_model(self):
        if self._model is None:
            from faster_whisper import WhisperModel
            logger.info(f"Voice: loading Whisper model '{WHISPER_MODEL}' …")
            self._model = WhisperModel(
                WHISPER_MODEL,
                device="cpu",
                compute_type="int8",
                download_root=str(Path.home() / ".peter" / "models"),
            )
            logger.info("Voice: model loaded")
        return self._model

    async def _mic_loop(self) -> None:
        import sounddevice as sd

        chunk_size = int(SAMPLE_RATE * CHUNK_SECONDS)
        buffer     = []
        recording  = False
        silence_chunks = 0
        max_chunks = int(MAX_RECORD_SEC / CHUNK_SECONDS)
        silence_limit  = int(SILENCE_SECONDS / CHUNK_SECONDS)

        def _rms(data: np.ndarray) -> float:
            return float(np.sqrt(np.mean(data.astype(np.float32) ** 2)))

        logger.info("Voice: listening for speech …")

        try:
            with sd.InputStream(
                samplerate=SAMPLE_RATE,
                channels=1,
                dtype="int16",
                blocksize=chunk_size,
            ) as stream:
                while self._running:
                    chunk, _ = await asyncio.to_thread(stream.read, chunk_size)
                    chunk = chunk.flatten()
                    rms   = _rms(chunk) / 32768.0     # normalize to 0-1

                    if not recording:
                        if rms > SILENCE_THRESH:
                            recording = True
                            silence_chunks = 0
                            buffer = [chunk]
                            logger.debug("Voice: speech detected")
                    else:
                        buffer.append(chunk)
                        if rms < SILENCE_THRESH:
                            silence_chunks += 1
                        else:
                            silence_chunks = 0

                        # End of utterance: silence reached or max length hit
                        if silence_chunks >= silence_limit or len(buffer) >= max_chunks:
                            recording = False
                            audio = np.concatenate(buffer)
                            buffer = []
                            asyncio.ensure_future(self._transcribe(audio))

        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Voice mic loop error: {e}")

    async def _transcribe(self, audio: np.ndarray) -> None:
        t0 = time.monotonic()
        try:
            model = await asyncio.to_thread(self._load_model)
            audio_f32 = audio.astype(np.float32) / 32768.0

            segments, _ = await asyncio.to_thread(
                model.transcribe, audio_f32, beam_size=5, language="en"
            )
            text = " ".join(s.text.strip() for s in segments).strip()
            ms   = int((time.monotonic() - t0) * 1000)

            if not text:
                return

            logger.info(f"Voice: transcribed [{ms}ms]: '{text}'")

            from peter.runtime.events import VoiceTranscribed
            if self._bus:
                await self._bus.publish(VoiceTranscribed(
                    text=text,
                    confidence=0.9,    # faster-whisper doesn't expose segment-level confidence easily
                    duration_ms=ms,
                ))

        except Exception as e:
            logger.error(f"Voice transcription error: {e}")


# ── Singleton ─────────────────────────────────────────────────────────────────
voice_runtime = VoiceRuntime()
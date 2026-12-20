"""
Text-to-Speech Service - the coach's voice, streamed from Deepgram.

Deepgram sends audio back in chunks while it is still generating it, so the
coach starts speaking on the first chunk (about 0.15 s after the text is sent)
instead of waiting for a whole sentence to be synthesized.
"""

import array
import asyncio
import logging
import os
import re
import threading
from typing import AsyncIterator, List, Optional

import aiohttp
import discord

logger = logging.getLogger("starcoach.tts")

SAMPLE_RATE = 48000                      # what Discord plays
FRAME_BYTES = SAMPLE_RATE // 50 * 2 * 2  # one 20 ms frame of 16-bit stereo
BYTES_PER_SECOND = SAMPLE_RATE * 2 * 2
SILENCE_FRAME = bytes(FRAME_BYTES)
# Audio held before playback starts. The first chunk can be a fraction of a frame;
# starting on it would stutter. Audio arrives ~3x faster than it plays, so this
# costs about 20 ms.
PREBUFFER_BYTES = FRAME_BYTES * 3
MAX_REQUEST_CHARS = 1900                 # Deepgram refuses more than 2,000 per request

DEFAULT_VOICE = "aura-2-thalia-en"


def split_for_speech(text: str, limit: int = MAX_REQUEST_CHARS) -> List[str]:
    """Split text into pieces Deepgram accepts, at sentence ends where possible."""
    text = text.strip()
    pieces: List[str] = []
    while len(text) > limit:
        window = text[:limit]
        ends = [m.end() for m in re.finditer(r"[.!?]\s", window)]
        cut = ends[-1] if ends else (window.rfind(" ") + 1 or limit)
        pieces.append(text[:cut].strip())
        text = text[cut:].strip()
    if text:
        pieces.append(text)
    return pieces


def mono_to_stereo(pcm: bytes) -> bytes:
    """Duplicate each 16-bit sample into a left and a right one."""
    mono = array.array("h")
    mono.frombytes(pcm)
    stereo = array.array("h", bytes(len(pcm) * 2))
    stereo[0::2] = mono
    stereo[1::2] = mono
    return stereo.tobytes()


class StreamedSpeech(discord.AudioSource):
    """Audio that can be played while it is still arriving.

    feed(), mark() and finish() are called from the event loop as audio comes in;
    read() is called by py-cord's player thread every 20 ms.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._buffer = bytearray()
        self._finished = False
        self._fed = 0        # bytes received so far
        self._played = 0     # bytes handed to the player so far
        self.starved = 0     # frames of silence played because audio had not arrived yet
        self.ready = asyncio.Event()  # enough audio to start on, or no more is coming

    def feed(self, pcm: bytes) -> None:
        if not pcm:
            return
        with self._lock:
            self._buffer.extend(pcm)
            self._fed += len(pcm)
            enough = self._fed >= PREBUFFER_BYTES
        if enough:
            self.ready.set()

    def mark(self) -> int:
        """Position in the audio right now; see reached()."""
        with self._lock:
            return self._fed

    def reached(self, position: int) -> bool:
        """Whether everything up to a mark() has been played."""
        with self._lock:
            return self._played >= position

    def finish(self) -> None:
        """No more audio is coming: playback ends once the buffer is empty."""
        with self._lock:
            self._finished = True
        self.ready.set()

    @property
    def has_audio(self) -> bool:
        with self._lock:
            return self._fed > 0

    def read(self) -> bytes:
        with self._lock:
            available = len(self._buffer)
            if available >= FRAME_BYTES:
                frame = bytes(self._buffer[:FRAME_BYTES])
                del self._buffer[:FRAME_BYTES]
                self._played += FRAME_BYTES
                return frame
            if not self._finished:
                # The next chunk is still on its way. Play silence, not the end.
                self.starved += 1
                return SILENCE_FRAME
            if available:
                frame = bytes(self._buffer) + bytes(FRAME_BYTES - available)
                self._buffer.clear()
                self._played += available
                return frame
            return b""  # tells the player it is over

    def is_opus(self) -> bool:
        return False

    def cleanup(self) -> None:
        with self._lock:
            self._buffer.clear()
            self._finished = True


class TTSService:
    """Deepgram text-to-speech, streamed as 48 kHz stereo PCM."""

    URL = "https://api.deepgram.com/v1/speak"

    def __init__(self, voice: Optional[str] = None, api_key: Optional[str] = None):
        self.voice = voice or os.getenv("DEEPGRAM_TTS_VOICE") or DEFAULT_VOICE
        self._api_key = api_key or os.getenv("DEEPGRAM_API_KEY")
        self._http: Optional[aiohttp.ClientSession] = None
        self.available = bool(self._api_key)

        if self.available:
            logger.info(f"TTS initialized with Deepgram voice: {self.voice}")
        else:
            logger.warning("TTS unavailable - DEEPGRAM_API_KEY not set")

    def _session(self) -> aiohttp.ClientSession:
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(keepalive_timeout=60),
                # No overall limit: a long piece keeps streaming for as long as it takes.
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=5, sock_read=10),
                headers={"Authorization": f"Token {self._api_key}"},
            )
        return self._http

    async def warm_up(self) -> None:
        """Open the connection to Deepgram ahead of the first sentence.

        A fresh connection costs about 0.2 s. Doing it while the reply is still
        being written means the first sentence does not pay for it.
        """
        if not self.available:
            return
        try:
            async with self._session().get(self.URL, timeout=aiohttp.ClientTimeout(total=3)) as response:
                await response.read()
        except Exception:
            pass  # only a head start; the real request reports real problems

    async def stream(self, text: str) -> AsyncIterator[bytes]:
        """Yield the speech for `text` as stereo PCM chunks, as they arrive."""
        if not self.available:
            logger.warning("TTS not available, skipping synthesis")
            return
        for piece in split_for_speech(text):
            async for chunk in self._stream_piece(piece):
                yield chunk

    async def _stream_piece(self, text: str) -> AsyncIterator[bytes]:
        params = {
            "model": self.voice,
            "encoding": "linear16",
            "sample_rate": str(SAMPLE_RATE),
            "container": "none",
        }
        for attempt in range(2):
            sent_audio = False
            try:
                async with self._session().post(self.URL, params=params, json={"text": text}) as response:
                    if response.status != 200:
                        detail = (await response.text())[:300]
                        logger.error(f"Deepgram TTS error {response.status}: {detail}")
                        if response.status >= 500 and attempt == 0:
                            continue
                        return
                    odd = b""  # a chunk can end halfway through a 16-bit sample
                    async for chunk in response.content.iter_any():
                        data = odd + chunk
                        usable = len(data) - (len(data) % 2)
                        odd = data[usable:]
                        if usable:
                            sent_audio = True
                            yield mono_to_stereo(data[:usable])
                    return
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                logger.warning(f"Deepgram TTS request failed (attempt {attempt + 1}/2): {type(e).__name__}: {e}")
                if sent_audio:
                    return  # part of it was already spoken; do not say it twice

    async def synthesize(self, text: str) -> Optional[bytes]:
        """The whole speech at once (stereo PCM). Prefer stream() for playback."""
        audio = bytearray()
        async for chunk in self.stream(text):
            audio.extend(chunk)
        return bytes(audio) or None

    async def close(self) -> None:
        if self._http is not None and not self._http.closed:
            await self._http.close()


# Singleton instance
_tts_service: Optional[TTSService] = None


def get_tts_service(voice: Optional[str] = None) -> TTSService:
    """Get or create the TTS service singleton."""
    global _tts_service
    if _tts_service is None:
        _tts_service = TTSService(voice)
    return _tts_service

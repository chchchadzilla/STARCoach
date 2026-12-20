"""
Live transcription - streams audio to Deepgram as it arrives.

The recorded-then-uploaded path (transcription.py) only starts transcribing once
the speaker has stopped, which adds a second or two to every reply. Here audio
goes to Deepgram packet by packet, so the words are already known when a pause
is detected and `finalize()` only has to flush the last fraction of a second.
"""

import asyncio
import json
import logging
import os
import time
from typing import Optional

import aiohttp

logger = logging.getLogger("starcoach.live_transcription")

SAMPLE_RATE = 48000
CHANNELS = 2
BYTES_PER_SECOND = SAMPLE_RATE * CHANNELS * 2  # 16-bit PCM, as Discord delivers it
FRAME_ALIGN = CHANNELS * 2


class LiveTranscriber:
    """One live Deepgram connection for one speaker.

    feed() may be called from any thread (py-cord writes audio from its own).
    Everything else must be called from the event loop that called start().
    """

    URL = "wss://api.deepgram.com/v1/listen"

    def __init__(self, api_key: Optional[str] = None):
        # Own HTTP session: the connection stays open for a whole practice session,
        # so it must not inherit a request timeout meant for short API calls.
        self._http: Optional[aiohttp.ClientSession] = None
        self._api_key = api_key or os.getenv("DEEPGRAM_API_KEY")
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._tasks: list = []
        self._send_lock = asyncio.Lock()

        self._pending = bytearray()      # audio received but not yet sent
        self._finals: list = []          # finished pieces of the current turn
        self._interim = ""               # words still being revised
        self._flushed = asyncio.Event()  # Deepgram answered the last Finalize
        self._discard_until = 0.0        # drop results until then (see reset)

        # Discord sends nothing while a speaker is silent. Short gaps are filled
        # with silence so Deepgram hears the pauses (it punctuates by them); long
        # ones are not streamed at all, only kept alive.
        self.pad_seconds = 1.5
        self._last_audio = 0.0   # when real audio last arrived
        self._padded_to = 0.0    # silence has been sent up to this moment
        self._last_send = 0.0

    @property
    def connected(self) -> bool:
        return self._ws is not None and not self._ws.closed

    async def start(self) -> bool:
        """Open the connection. Returns False (and logs why) if it cannot."""
        if self.connected:
            return True
        if not self._api_key:
            logger.warning("DEEPGRAM_API_KEY not set, live transcription unavailable")
            return False

        await self._stop_tasks()
        self._loop = asyncio.get_running_loop()
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None))
        params = {
            "model": "nova-2",
            "language": "en",
            "smart_format": "true",
            "punctuate": "true",
            "interim_results": "true",
            "encoding": "linear16",
            "sample_rate": str(SAMPLE_RATE),
            "channels": str(CHANNELS),
        }
        try:
            self._ws = await asyncio.wait_for(
                self._http.ws_connect(
                    self.URL,
                    params=params,
                    headers={"Authorization": f"Token {self._api_key}"},
                    heartbeat=None,
                    timeout=aiohttp.ClientWSTimeout(ws_close=5),
                ),
                timeout=5,
            )
        except (Exception, asyncio.TimeoutError) as e:
            logger.warning(f"Could not open live transcription: {type(e).__name__}: {e}")
            self._ws = None
            return False

        self._pending.clear()
        self._last_send = time.monotonic()
        self._tasks = [
            asyncio.create_task(self._send_loop()),
            asyncio.create_task(self._receive_loop()),
        ]
        logger.info("Live transcription connected")
        return True

    def feed(self, pcm: bytes) -> None:
        """Queue audio for sending. Safe to call from another thread."""
        loop = self._loop
        if pcm and loop is not None and self.connected:
            try:
                loop.call_soon_threadsafe(self._on_audio, bytes(pcm))
            except RuntimeError:
                pass  # loop is closing

    def _on_audio(self, pcm: bytes) -> None:
        self._pending.extend(pcm)
        self._last_audio = time.monotonic()

    def text(self) -> str:
        """What has been said this turn so far."""
        parts = self._finals + ([self._interim] if self._interim else [])
        return " ".join(parts).strip()

    def take(self) -> str:
        """Return this turn's text and start a new turn."""
        said = self.text()
        self._finals.clear()
        self._interim = ""
        return said

    def reset(self) -> None:
        """Throw away this turn, including words Deepgram has not sent back yet."""
        self._finals.clear()
        self._interim = ""
        self._pending.clear()
        if self.connected:
            # Results for audio already sent would otherwise land in the next turn.
            # Ask for them now and drop everything up to that answer.
            self._discard_until = time.monotonic() + 1.5
            asyncio.ensure_future(self._send_json({"type": "Finalize"}))

    async def finalize(self, timeout: float = 1.5) -> str:
        """Have Deepgram finish everything sent so far; returns this turn's text."""
        if not self.connected:
            return self.text()
        self._flushed.clear()
        await self._send_audio()
        await self._send_json({"type": "Finalize"})
        try:
            await asyncio.wait_for(self._flushed.wait(), timeout)
        except asyncio.TimeoutError:
            logger.warning(f"Live transcription did not confirm a flush within {timeout}s")
        return self.text()

    async def close(self) -> None:
        ws, self._ws = self._ws, None
        await self._stop_tasks()
        if ws is not None and not ws.closed:
            try:
                await ws.send_str(json.dumps({"type": "CloseStream"}))
            except Exception:
                pass
            await ws.close()
        if self._http is not None and not self._http.closed:
            await self._http.close()

    async def _stop_tasks(self) -> None:
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _send_json(self, message: dict) -> None:
        ws = self._ws
        if ws is None or ws.closed:
            return
        try:
            async with self._send_lock:
                await ws.send_str(json.dumps(message))
                self._last_send = time.monotonic()
        except Exception as e:
            logger.warning(f"Live transcription send failed: {e}")

    async def _send_audio(self) -> None:
        """Send queued audio, or silence to cover a short gap since the last audio."""
        ws = self._ws
        if ws is None or ws.closed:
            return
        now = time.monotonic()
        if self._pending:
            data = bytes(self._pending)
            self._pending.clear()
            self._padded_to = now
        else:
            if not self._last_audio or now - self._last_audio > self.pad_seconds:
                return
            start = max(self._padded_to, self._last_audio)
            size = int((now - start) * BYTES_PER_SECOND) // FRAME_ALIGN * FRAME_ALIGN
            if size < BYTES_PER_SECOND // 50:  # under 20 ms: wait for more
                return
            data = bytes(size)
            self._padded_to = now
        try:
            async with self._send_lock:
                await ws.send_bytes(data)
                self._last_send = time.monotonic()
        except Exception as e:
            logger.warning(f"Live transcription send failed: {e}")

    async def _send_loop(self) -> None:
        while self.connected:
            await asyncio.sleep(0.02)
            await self._send_audio()
            if time.monotonic() - self._last_send > 4.0:
                await self._send_json({"type": "KeepAlive"})  # idle connections are closed after ~10 s

    async def _receive_loop(self) -> None:
        ws = self._ws
        try:
            async for message in ws:
                if message.type != aiohttp.WSMsgType.TEXT:
                    continue
                try:
                    data = json.loads(message.data)
                except ValueError:
                    continue
                if data.get("type") == "Results":
                    self._on_results(data)
                elif data.get("type") == "Error" or data.get("err_code"):
                    logger.error(f"Live transcription error: {str(data)[:300]}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"Live transcription connection lost: {e}")
        finally:
            if self._ws is ws and ws is not None:
                logger.warning(f"Live transcription closed (code {ws.close_code})")
            self._flushed.set()  # never leave finalize() waiting on a dead connection

    def _on_results(self, data: dict) -> None:
        from_finalize = bool(data.get("from_finalize"))
        if time.monotonic() < self._discard_until:
            if from_finalize:
                self._discard_until = 0.0
            return

        alternatives = data.get("channel", {}).get("alternatives") or [{}]
        transcript = (alternatives[0].get("transcript") or "").strip()
        if data.get("is_final"):
            if transcript:
                self._finals.append(transcript)
            self._interim = ""
        else:
            self._interim = transcript
        if from_finalize:
            self._flushed.set()

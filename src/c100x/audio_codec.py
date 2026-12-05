"""Audio codec helpers for Classe 100X monitoring (Opus / Speex / G.711)."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import logging
import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

_LOGGER = logging.getLogger(__name__)

# Steady-state narrowband Speex (8000 Hz, 20 ms) silence payload captured from
# libspeex via Ogg (no RTP header). Used for uplink keepalive so the door opens
# downlink audio without depending on a live ffmpeg RTP muxer.
SPEEX_8000_SILENCE_FRAME = bytes.fromhex(
    "2e9d1b9a2002017fffffffffff8100bfffffffffffc0805fffffffffffe0402ffffffffffff7"
)


def speex_silence_frame(clock_rate: int) -> bytes | None:
    """Return a canned Speex silence payload for ``clock_rate``, if known."""
    if int(clock_rate) == 8000:
        return SPEEX_8000_SILENCE_FRAME
    return None


@dataclass(frozen=True, slots=True)
class TalkbackFormat:
    """PCM format expected by ``send_talkback_pcm`` / silence keepalive."""

    sample_rate: int
    channels: int = 1
    frame_ms: int = 20

    @property
    def frame_samples(self) -> int:
        return self.sample_rate * self.frame_ms // 1000

    @property
    def frame_bytes(self) -> int:
        return self.frame_samples * self.channels * 2  # s16le


def talkback_format_for(codec: Any) -> TalkbackFormat:
    """PCM rate/frame size for encoding talkback toward ``codec``."""
    name = str(codec.name).casefold()
    if name == "opus":
        return TalkbackFormat(48000)
    if name == "speex":
        return TalkbackFormat(int(getattr(codec, "clock_rate", 8000) or 8000))
    return TalkbackFormat(8000)


def ffmpeg_has_encoder(ffmpeg_path: str, name: str) -> bool:
    """Return True when ``ffmpeg -encoders`` lists ``name`` (e.g. libspeex)."""
    try:
        out = subprocess.check_output(
            [ffmpeg_path, "-hide_banner", "-encoders"],
            stderr=subprocess.STDOUT,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return name in out


def resolve_ffmpeg(path: str | None = None) -> str | None:
    if path:
        return path
    return shutil.which("ffmpeg")


class OpusEncoder:
    """Thin wrapper around opuslib for 20 ms VoIP frames."""

    def __init__(self, *, sample_rate: int = 48000, channels: int = 1) -> None:
        import opuslib

        self._encoder = opuslib.Encoder(sample_rate, channels, opuslib.APPLICATION_VOIP)
        self.sample_rate = sample_rate
        self.channels = channels
        self.frame_samples = sample_rate // 50

    def encode(self, pcm_s16le: bytes) -> bytes:
        if len(pcm_s16le) != self.frame_samples * self.channels * 2:
            raise ValueError("Opus PCM frame has unexpected length")
        return self._encoder.encode(pcm_s16le, self.frame_samples)

    def encode_silence(self) -> bytes:
        return self.encode(b"\x00" * (self.frame_samples * self.channels * 2))


# Streaming encoder tuning (0.1.24).
# ffmpeg's raw PCM demuxer buffers ~2 frames; with default probing it buffered
# ~3 s before emitting anything (field: 5 Dec 2026, door never heard talkback).
SPEEX_MAX_PENDING_FRAMES = 25  # ~0.5 s of PCM queued in ffmpeg's stdin pipe
SPEEX_LAG_WINDOW = 256


class SpeexFfmpegEncoder:
    """Streaming Speex encoder: continuous PCM in, RTP payloads out via callback.

    One ffmpeg process runs for the whole call. The caller writes exactly one
    20 ms s16le frame every 20 ms (mic PCM or zeros) with ``write_frame``;
    ffmpeg writes RTP to a local UDP port and every payload is handed to
    ``on_payload`` as soon as it arrives. There is no per-frame request/response
    and no timeout: late payloads are still sent, in order. Encode lag (frame
    written -> payload received) is measured for logging.
    """

    def __init__(
        self,
        *,
        ffmpeg_path: str,
        sample_rate: int,
        payload_type: int,
        on_payload: Callable[[bytes], None] | None = None,
    ) -> None:
        self.ffmpeg_path = ffmpeg_path
        self.sample_rate = sample_rate
        self.payload_type = payload_type
        self.on_payload = on_payload
        self.frame_samples = sample_rate // 50
        self._process: asyncio.subprocess.Process | None = None
        self._transport: asyncio.DatagramTransport | None = None
        self._protocol: _RtpCollector | None = None
        self._local_port = 0
        self._written: collections.deque[float] = collections.deque()
        self.frames_written = 0
        self.frames_dropped = 0
        self.payloads_received = 0
        self.lag_samples: collections.deque[float] = collections.deque(
            maxlen=SPEEX_LAG_WINDOW
        )
        self.lag_max_s = 0.0
        self.last_payload_mono = 0.0

    @property
    def running(self) -> bool:
        proc = self._process
        return proc is not None and proc.returncode is None

    def build_command(self, local_port: int) -> list[str]:
        # Input is already s16le at the negotiated Speex clock — do not resample.
        # -probesize/-analyzeduration 0: never wait for stream probing on pipe:0.
        return [
            self.ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-fflags",
            "nobuffer",
            "-flags",
            "low_delay",
            "-probesize",
            "32",
            "-analyzeduration",
            "0",
            "-f",
            "s16le",
            "-ar",
            str(self.sample_rate),
            "-ac",
            "1",
            "-i",
            "pipe:0",
            "-c:a",
            "libspeex",
            "-abr",
            "0",
            "-cbr_quality",
            "8",
            "-frames_per_packet",
            "1",
            "-flush_packets",
            "1",
            "-payload_type",
            str(self.payload_type),
            "-f",
            "rtp",
            f"rtp://127.0.0.1:{local_port}?pkt_size=1200",
        ]

    async def start(self) -> None:
        if not ffmpeg_has_encoder(self.ffmpeg_path, "libspeex"):
            raise RuntimeError("ffmpeg libspeex encoder is not available")
        loop = asyncio.get_running_loop()
        self._protocol = _RtpCollector(self._on_datagram_payload)
        self._transport, _ = await loop.create_datagram_endpoint(
            lambda: self._protocol,
            local_addr=("127.0.0.1", 0),
        )
        self._local_port = self._transport.get_extra_info("sockname")[1]
        try:
            self._process = await asyncio.create_subprocess_exec(
                *self.build_command(self._local_port),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except Exception:
            await self.close()
            raise

    def _on_datagram_payload(self, payload: bytes) -> None:
        now = time.monotonic()
        self.payloads_received += 1
        self.last_payload_mono = now
        if self._written:
            lag = now - self._written.popleft()
            self.lag_samples.append(lag)
            if lag > self.lag_max_s:
                self.lag_max_s = lag
        if self.on_payload is not None:
            with contextlib.suppress(Exception):
                self.on_payload(payload)

    def write_frame(self, pcm_s16le: bytes) -> bool:
        """Queue one 20 ms frame for encoding. Returns False when dropped."""
        proc = self._process
        if proc is None or proc.stdin is None or proc.returncode is not None:
            return False
        transport = getattr(proc.stdin, "transport", None)
        if transport is not None:
            pending = transport.get_write_buffer_size()
            if pending > SPEEX_MAX_PENDING_FRAMES * len(pcm_s16le):
                # ffmpeg is not keeping up: drop instead of growing latency.
                self.frames_dropped += 1
                return False
        try:
            proc.stdin.write(pcm_s16le)
        except (BrokenPipeError, ConnectionResetError, RuntimeError):
            return False
        self._written.append(time.monotonic())
        self.frames_written += 1
        return True

    def lag_stats(self) -> tuple[float, float, int]:
        """Return (average lag s, max lag s, samples) over the recent window."""
        n = len(self.lag_samples)
        if n == 0:
            return 0.0, 0.0, 0
        return sum(self.lag_samples) / n, max(self.lag_samples), n

    def describe(self) -> str:
        avg, peak, n = self.lag_stats()
        return (
            f"speex_enc frames_in={self.frames_written} payloads_out={self.payloads_received} "
            f"dropped={self.frames_dropped} lag_ms_avg={avg * 1000:.0f} "
            f"lag_ms_max={peak * 1000:.0f} (last {n})"
        )

    async def close(self) -> None:
        process, self._process = self._process, None
        if process and process.stdin:
            with contextlib.suppress(Exception):
                process.stdin.close()
        if process and process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.terminate()
            with contextlib.suppress(TimeoutError, ProcessLookupError, asyncio.TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=1)
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
        if self._transport:
            self._transport.close()
            self._transport = None


class _RtpCollector(asyncio.DatagramProtocol):
    def __init__(self, on_payload: Callable[[bytes], None]) -> None:
        self._on_payload = on_payload

    def datagram_received(self, data: bytes, addr) -> None:  # noqa: ANN001
        if len(data) < 12:
            return
        # Skip RTP header (no CSRC/extension assumed from ffmpeg).
        self._on_payload(data[12:])

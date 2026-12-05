"""Streaming Speex uplink (0.1.24).

Field regression (5 Dec 2026): the request/response encoder (write one frame,
wait 80 ms for a payload) never kept up with ffmpeg, which buffered ~3 s with
default stdin probing and then emitted bursts, so the door heard nothing. The
streaming encoder must deliver (almost) every 20 ms frame with low lag.
"""

from __future__ import annotations

import asyncio
import math
import shutil
import struct
import subprocess
import time
from types import SimpleNamespace

import pytest

from c100x.audio_codec import SpeexFfmpegEncoder, TalkbackFormat
from c100x.srtp_media import _MediaRtpProtocol

FRAME_S = 0.02
FRAMES = 300  # 6 s of audio
MIN_DELIVERED_FRACTION = 0.95
MAX_LAG_S = 0.2


def _ffmpeg_with_speex() -> str | None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    try:
        out = subprocess.check_output(
            [ffmpeg, "-hide_banner", "-encoders"], stderr=subprocess.STDOUT, text=True, timeout=10
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return ffmpeg if "libspeex" in out else None


def _tone_frame(index: int) -> bytes:
    return struct.pack(
        "<160h",
        *(
            int(8000 * math.sin(2 * math.pi * 440 * (index * 160 + k) / 8000))
            for k in range(160)
        ),
    )


def test_encoder_command_disables_stdin_probing() -> None:
    enc = SpeexFfmpegEncoder(ffmpeg_path="ffmpeg", sample_rate=8000, payload_type=96)
    cmd = enc.build_command(40000)
    assert cmd[cmd.index("-probesize") + 1] == "32"
    assert cmd[cmd.index("-analyzeduration") + 1] == "0"
    # Probe flags are input options: they must precede the input.
    assert cmd.index("-probesize") < cmd.index("-i")
    assert cmd.index("-analyzeduration") < cmd.index("-i")
    assert "libspeex" in cmd and cmd[cmd.index("-cbr_quality") + 1] == "8"


@pytest.mark.asyncio
async def test_streaming_encoder_delivers_95_percent_of_frames_under_200ms() -> None:
    """Real ffmpeg: >=95% of 20 ms frames come out with lag < 200 ms."""
    ffmpeg = _ffmpeg_with_speex()
    if not ffmpeg:
        pytest.skip("ffmpeg with libspeex not installed")
    received: list[bytes] = []
    enc = SpeexFfmpegEncoder(
        ffmpeg_path=ffmpeg, sample_rate=8000, payload_type=96, on_payload=received.append
    )
    await enc.start()
    lags: list[float] = []
    original = enc._on_datagram_payload

    def _record(payload: bytes) -> None:
        written_before = len(enc._written)
        original(payload)
        if len(enc._written) < written_before:  # a lag sample was recorded
            lags.append(enc.lag_samples[-1])

    enc._protocol._on_payload = _record  # type: ignore[union-attr]
    try:
        t0 = time.monotonic()
        for i in range(FRAMES):
            enc.write_frame(_tone_frame(i))
            await asyncio.sleep(max(0.0, t0 + (i + 1) * FRAME_S - time.monotonic()))
        await asyncio.sleep(0.4)
    finally:
        await enc.close()
    good = sum(1 for lag in lags if lag < MAX_LAG_S)
    assert good >= MIN_DELIVERED_FRACTION * FRAMES, (
        f"only {good}/{FRAMES} frames delivered under {MAX_LAG_S * 1000:.0f} ms "
        f"({enc.describe()})"
    )
    assert len(received) >= MIN_DELIVERED_FRACTION * FRAMES
    assert all(len(p) == 38 for p in received), "NB Speex q8 payloads are 38 bytes"
    assert enc.frames_dropped == 0


class _FakeEncoder:
    running = True

    def __init__(self) -> None:
        self.frames: list[tuple[float, bytes]] = []

    def write_frame(self, pcm: bytes) -> bool:
        self.frames.append((time.monotonic(), pcm))
        return True

    def describe(self) -> str:
        return "fake"


def _speex_proto(encoder: object) -> _MediaRtpProtocol:
    proto = _MediaRtpProtocol("audio", lambda *_: None)
    proto._codec = SimpleNamespace(name="speex", clock_rate=8000, payload_type=96)
    proto._fmt = TalkbackFormat(8000)
    proto._speex = encoder  # type: ignore[assignment]
    return proto


@pytest.mark.asyncio
async def test_pump_feeds_one_frame_per_20ms_mic_or_zeros() -> None:
    enc = _FakeEncoder()
    proto = _speex_proto(enc)
    proto._talkback = True
    mic = [bytes([i + 1]) * 320 for i in range(3)]
    proto._speex_pump_task = asyncio.create_task(proto._speex_pump())
    try:
        await asyncio.sleep(0.07)  # idle: zeros
        for frame in mic:
            proto.send_pcm(frame)
        await asyncio.sleep(0.2)
    finally:
        proto._speex_pump_task.cancel()
        await asyncio.gather(proto._speex_pump_task, return_exceptions=True)
    frames = [f for _, f in enc.frames]
    assert frames[0] == b"\x00" * 320
    assert all(len(f) == 320 for f in frames)
    mic_seen = [f for f in frames if f != b"\x00" * 320]
    assert mic_seen == mic, "mic frames must be encoded once, in order, not dropped"
    deltas = [b - a for (a, _), (b, _) in zip(enc.frames, enc.frames[1:])]
    assert 0.015 < sum(deltas) / len(deltas) < 0.03, "~50 frames/s cadence"


@pytest.mark.asyncio
async def test_end_to_end_tx_cadence_is_about_50pps_with_real_ffmpeg() -> None:
    """Real ffmpeg through the session path: ~50 pps out with and without mic."""
    ffmpeg = _ffmpeg_with_speex()
    if not ffmpeg:
        pytest.skip("ffmpeg with libspeex not installed")
    proto = _MediaRtpProtocol("audio", lambda *_: None)
    proto._codec = SimpleNamespace(name="speex", clock_rate=8000, payload_type=96)
    proto._fmt = TalkbackFormat(8000)
    proto._speex_pending = True
    proto._remote = ("127.0.0.1", 9)
    proto._outbound = SimpleNamespace(protect=lambda packet: packet)
    sent: list[float] = []
    proto.transport = SimpleNamespace(  # type: ignore[assignment]
        sendto=lambda data, addr: sent.append(time.monotonic()), close=lambda: None
    )
    await proto.prepare_encoders(ffmpeg)
    try:
        assert proto.speex_streaming
        # 2 s idle (silence) then 2 s with mic frames.
        await asyncio.sleep(2.0)
        idle_pkts = len(sent)
        proto.set_talkback(True)
        t0 = time.monotonic()
        for i in range(100):
            proto.send_pcm(_tone_frame(i))
            await asyncio.sleep(max(0.0, t0 + (i + 1) * FRAME_S - time.monotonic()))
        await asyncio.sleep(0.3)
    finally:
        proto.close()
        await asyncio.sleep(0.2)
    talk_pkts = len(sent) - idle_pkts
    assert idle_pkts >= 0.9 * 100 - 10, f"idle uplink {idle_pkts} pkts in 2 s (expect ~100)"
    assert talk_pkts >= 0.9 * 100, f"talkback uplink {talk_pkts} pkts in 2 s (expect ~100)"

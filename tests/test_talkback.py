"""Talkback pipeline and Intercom gating tests (offline)."""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import time
from types import SimpleNamespace

import pytest

from c100x.g711 import encode_g711
from c100x.srtp_media import SrtpMediaSession, serialize_rtp
from c100x.talkback import TalkbackError, TalkbackPipeline


class FakeAudio:
    def __init__(self) -> None:
        self.frames: list[bytes] = []
        self.talkback = False
        self.timestamps: list[float] = []

    def set_talkback(self, enabled: bool) -> None:
        self.talkback = enabled

    def send_pcm(self, pcm: bytes) -> None:
        self.frames.append(pcm)
        self.timestamps.append(time.monotonic())


class FakeMedia:
    def __init__(self) -> None:
        self._active = True
        self.audio = FakeAudio()
        self.talkback_enabled = False

    @property
    def active(self) -> bool:
        return self._active

    def talkback_format(self):
        from c100x.audio_codec import TalkbackFormat

        return TalkbackFormat(8000)

    async def set_talkback(self, enabled: bool) -> None:
        self.talkback_enabled = enabled
        self.audio.set_talkback(enabled)

    def send_talkback_pcm(self, pcm: bytes) -> None:
        self.audio.send_pcm(pcm)


class GapFillAudio:
    """Minimal audio stub for keepalive gap-fill handoff tests."""

    def __init__(self) -> None:
        self.silence_force: list[bool] = []
        self._last_tx_mono = 0.0
        self._mic_queued_mono = 0.0
        self.speex_streaming = False
        self._talkback = True
        self.tx_packets = 0

    @property
    def last_tx_mono(self) -> float:
        return self._last_tx_mono

    def tx_gap_seconds(self, now: float | None = None) -> float:
        if self._last_tx_mono <= 0.0:
            return 999.0
        return (time.monotonic() if now is None else now) - self._last_tx_mono

    def needs_uplink_gap_fill(
        self,
        *,
        gap_fill_after: float = 0.018,
        now: float | None = None,
    ) -> bool:
        # Mirror the non-Speex branch of _MediaRtpProtocol.needs_uplink_gap_fill.
        return self.tx_gap_seconds(now) >= gap_fill_after

    def note_mic_queued(self) -> None:
        self._mic_queued_mono = time.monotonic()

    def note_mic_tx(self) -> None:
        self._mic_queued_mono = time.monotonic()
        self._last_tx_mono = time.monotonic()
        self.tx_packets += 1

    async def send_silence(self, *, force: bool = False) -> None:
        self.silence_force.append(force)
        self._last_tx_mono = time.monotonic()
        self.tx_packets += 1


@pytest.mark.asyncio
async def test_talkback_pipeline_ffmpeg_sine_produces_20ms_frames() -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not installed")
    media = FakeMedia()
    pipeline = TalkbackPipeline(media)  # type: ignore[arg-type]
    # 0.2 s of sine → ~10 frames of 20 ms
    ffmpeg_input = {
        "inputArguments": [
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=8000:duration=0.2",
        ]
    }
    await pipeline.start(ffmpeg, ffmpeg_input)
    # Wait for pump to consume
    for _ in range(50):
        if len(media.audio.frames) >= 5:
            break
        await asyncio.sleep(0.05)
    await pipeline.stop()
    assert len(media.audio.frames) >= 5
    assert all(len(frame) == 320 for frame in media.audio.frames)
    # Timing: consecutive 20 ms frames should be roughly spaced (allow slack).
    if len(media.audio.timestamps) >= 3:
        deltas = [
            media.audio.timestamps[i + 1] - media.audio.timestamps[i]
            for i in range(len(media.audio.timestamps) - 1)
        ]
        assert min(deltas) >= 0.0
        assert sum(deltas) / len(deltas) < 0.2
    # Encoded payload size for PCMA of one frame is 160
    encoded = encode_g711(media.audio.frames[0], "pcma")
    assert len(encoded) == 160
    packet = serialize_rtp(
        payload_type=8,
        sequence=1,
        timestamp=0,
        ssrc=1,
        payload=encoded,
    )
    assert packet[1] & 0x7F == 8


@pytest.mark.asyncio
async def test_uplink_handoff_gap_fills_silence_until_mic_flows() -> None:
    """Talkback armed without mic frames must keep ~50 pps via forced silence.

    Regression for field 0.1.16: set_talkback(True) stopped silence before the
    HomeKit return-audio ffmpeg produced PCM, freezing tx_pkts for seconds.
    """
    session = SrtpMediaSession.__new__(SrtpMediaSession)
    session._ending = False
    session.talkback_enabled = True
    audio = GapFillAudio()
    session.audio = audio  # type: ignore[assignment]
    session.negotiated = SimpleNamespace(
        audio=SimpleNamespace(direction="sendrecv"),
    )

    task = asyncio.create_task(session._audio_keepalive())
    try:
        # Phase 1: talkback on, no mic — forced silence gap-fill.
        await asyncio.sleep(0.12)
        forced = [f for f in audio.silence_force if f]
        assert len(forced) >= 3, f"expected gap-fill silence, got {audio.silence_force!r}"
        before_mic = audio.tx_packets

        # Phase 2: mic frames arrive every 20 ms — silence should pause.
        audio.silence_force.clear()
        for _ in range(6):
            audio.note_mic_tx()
            await asyncio.sleep(0.02)
        # At most one race tick may sneak in; must not keep 50 pps silence.
        assert len(audio.silence_force) <= 2, (
            f"mic flowing but silence still fired: {audio.silence_force!r}"
        )
        assert audio.tx_packets > before_mic

        # Phase 3: mic stalls — silence resumes (force=True).
        audio.silence_force.clear()
        await asyncio.sleep(0.12)
        assert any(audio.silence_force), "silence must resume when mic stalls"
        assert all(audio.silence_force), "gap-fill during talkback must force=True"
    finally:
        session._ending = True
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_needs_uplink_gap_fill_speex_streaming_is_only_a_fallback() -> None:
    """Streaming Speex: canned silence only after >150 ms without any TX."""
    from c100x.const import SPEEX_FALLBACK_AFTER_S
    from c100x.srtp_media import _MediaRtpProtocol

    class _Running:
        running = True

    class _Task:
        def done(self) -> bool:
            return False

    proto = _MediaRtpProtocol("audio", lambda *_: None)
    proto._talkback = True
    proto._speex = _Running()  # type: ignore[assignment]
    proto._speex_pump_task = _Task()  # type: ignore[assignment]
    assert proto.speex_streaming is True
    proto._last_tx_mono = time.monotonic() - 0.05  # encoder lag/burst gap: no fill
    assert proto.needs_uplink_gap_fill() is False
    proto._last_tx_mono = time.monotonic() - (SPEEX_FALLBACK_AFTER_S + 0.05)
    assert proto.needs_uplink_gap_fill() is True
    # Encoder gone: classic 18 ms gap fill again.
    proto._speex = None
    assert proto.speex_streaming is False
    proto._last_tx_mono = time.monotonic() - 0.05
    assert proto.needs_uplink_gap_fill() is True


@pytest.mark.asyncio
async def test_talkback_refuses_without_active_call() -> None:
    media = FakeMedia()
    media._active = False
    pipeline = TalkbackPipeline(media)  # type: ignore[arg-type]
    with pytest.raises(TalkbackError):
        await pipeline.start("ffmpeg", {"url": "x"})


@pytest.mark.asyncio
async def test_device_talkback_disabled_raises_and_no_intercom(monkeypatch) -> None:
    """Device without Enable talkback must not expose Intercom; startIntercom raises."""
    from sdk_stub import install as install_sdk

    sdk, types_mod = install_sdk()
    import main as plugin_main

    storage = {}

    class FakeStorage:
        def getItem(self, key):
            return storage.get(key)

        def setItem(self, key, value):
            storage[key] = value

    plugin = plugin_main.C100XPlugin.__new__(plugin_main.C100XPlugin)
    plugin.storage = FakeStorage()
    plugin.sip = None
    plugin.gateway_id = "gw"
    plugin.device = None
    device = plugin_main.C100XDoorbell("doorbell", plugin)
    with pytest.raises(Exception) as exc:
        await device.startIntercom(object())
    assert "talkback" in str(exc.value).casefold()

    events = []

    async def capture(manifest):
        events.append(manifest)

    sdk.deviceManager.onDevicesChanged = capture
    plugin.storage.setItem("gateway_id", '"gw"')
    plugin.storage.setItem("enable_talkback", "false")
    await plugin.refreshDevices()
    assert events
    interfaces = events[0]["devices"][0]["interfaces"]
    assert types_mod.ScryptedInterface.Intercom.value not in interfaces

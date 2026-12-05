"""SRTP media session for Classe 100X monitoring (no aiortc / PyAV).

Owns UDP sockets, STUN priming, SRTP decrypt/encrypt via pylibsrtp, G.711
silence keepalive, and optional talkback uplink. Plain RTP is forwarded to an
RTSP client callback.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import socket
import struct
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import pylibsrtp

from .audio_codec import (
    OpusEncoder,
    SpeexFfmpegEncoder,
    TalkbackFormat,
    resolve_ffmpeg,
    speex_silence_frame,
    talkback_format_for,
)
from .const import (
    RTP_COUNTER_LOG_INTERVAL,
    RTP_COUNTER_LOG_WINDOW,
    SPEEX_FALLBACK_AFTER_S,
)
from .g711 import encode_g711, silence_frame
from .sdp import (
    Codec,
    MonitoringOffer,
    NegotiatedSession,
    SdpError,
    build_monitoring_offer,
    build_ring_answer,
    explain_answer_audio,
    format_negotiated_audio,
    parse_answer,
    redact_sdp,
    select_audio_codec,
)
from .sip import SipClient, SipError
from .stun import StunError, binding_request, discover_mappings, is_stun, reply_binding

_LOGGER = logging.getLogger(__name__)

RtpCallback = Callable[[bytes, str], Awaitable[None] | None]
# kind is "video" | "audio"


@dataclass(slots=True)
class RtpHeader:
    """Parsed RTP header fields used by the media path."""

    version: int
    padding: bool
    extension: bool
    csrc_count: int
    marker: bool
    payload_type: int
    sequence: int
    timestamp: int
    ssrc: int
    header_length: int


class MediaSessionError(RuntimeError):
    """The monitoring media pipeline failed safely."""


def parse_rtp(packet: bytes) -> tuple[RtpHeader, bytes]:
    """Parse a plain RTP packet into header + payload."""
    if len(packet) < 12:
        raise ValueError("RTP packet too short")
    b0, b1 = packet[0], packet[1]
    version = b0 >> 6
    if version != 2:
        raise ValueError("Unsupported RTP version")
    padding = bool(b0 & 0x20)
    extension = bool(b0 & 0x10)
    csrc_count = b0 & 0x0F
    marker = bool(b1 & 0x80)
    payload_type = b1 & 0x7F
    sequence, timestamp, ssrc = struct.unpack("!HII", packet[2:12])
    offset = 12 + (csrc_count * 4)
    if extension:
        if len(packet) < offset + 4:
            raise ValueError("RTP extension truncated")
        ext_len = struct.unpack("!H", packet[offset + 2 : offset + 4])[0]
        offset += 4 + (ext_len * 4)
    if offset > len(packet):
        raise ValueError("RTP header truncated")
    payload = packet[offset:]
    if padding and payload:
        pad = payload[-1]
        if pad and pad <= len(payload):
            payload = payload[:-pad]
    header = RtpHeader(
        version=version,
        padding=padding,
        extension=extension,
        csrc_count=csrc_count,
        marker=marker,
        payload_type=payload_type,
        sequence=sequence,
        timestamp=timestamp,
        ssrc=ssrc,
        header_length=offset,
    )
    return header, payload


def serialize_rtp(
    *,
    payload_type: int,
    sequence: int,
    timestamp: int,
    ssrc: int,
    payload: bytes,
    marker: bool = False,
) -> bytes:
    """Serialize one RTP packet (no CSRC / extension)."""
    b0 = 0x80
    b1 = payload_type & 0x7F
    if marker:
        b1 |= 0x80
    return struct.pack("!BBHII", b0, b1, sequence & 0xFFFF, timestamp & 0xFFFFFFFF, ssrc) + payload


def is_h264_keyframe(payload: bytes) -> bool:
    """Return True when an H.264 NAL / FU-A payload contains a keyframe (IDR)."""
    if not payload:
        return False
    nal_type = payload[0] & 0x1F
    if nal_type == 5:  # IDR
        return True
    if nal_type == 28 and len(payload) >= 2:  # FU-A
        # Start bit and IDR type in FU header
        fu = payload[1]
        if (fu & 0x80) and (fu & 0x1F) == 5:
            return True
    if nal_type == 24:  # STAP-A
        offset = 1
        while offset + 2 <= len(payload):
            size = struct.unpack("!H", payload[offset : offset + 2])[0]
            offset += 2
            if size <= 0 or offset + size > len(payload):
                break
            if (payload[offset] & 0x1F) == 5:
                return True
            offset += size
    return False


def reserve_even_pair(bind_host: str = "0.0.0.0") -> tuple[tuple[socket.socket, socket.socket], int]:
    """Bind an even RTP + odd RTCP UDP port pair."""
    for _ in range(100):
        port = secrets.randbelow(10000) * 2 + 40000
        first = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        second = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            first.bind((bind_host, port))
            second.bind((bind_host, port + 1))
            return (first, second), port
        except OSError:
            first.close()
            second.close()
    raise MediaSessionError("No RTP port pair is available")


class _StunResponderProtocol(asyncio.DatagramProtocol):
    """Answer relay STUN Binding Requests on an otherwise unused RTCP port."""

    def __init__(self) -> None:
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        reply_binding(self.transport, data, addr)


class _MediaRtpProtocol(asyncio.DatagramProtocol):
    """Receive SRTP on one port, unprotect, and forward plain RTP."""

    def __init__(
        self,
        kind: str,
        on_plain_rtp: Callable[[bytes, str], None],
        on_first_media: Callable[[], None] | None = None,
    ) -> None:
        self.kind = kind
        self.on_plain_rtp = on_plain_rtp
        self.on_first_media = on_first_media
        self.transport: asyncio.DatagramTransport | None = None
        self._inbound: pylibsrtp.Session | None = None
        self._outbound: pylibsrtp.Session | None = None
        self._codec: Codec | None = None
        self._fmt: TalkbackFormat | None = None
        self._opus: OpusEncoder | None = None
        self._speex: SpeexFfmpegEncoder | None = None
        self._speex_pending = False
        self._speex_pump_task: asyncio.Task[None] | None = None
        self._remote: tuple[str, int] | None = None
        self._talkback = False
        self._pcm = bytearray()
        self._sequence = secrets.randbelow(65536)
        self._timestamp = secrets.randbelow(2**32)
        self._ssrc = secrets.randbelow(2**32)
        self._first_packet = True
        self._got_media = False
        # Monotonic time of last uplink TX (silence or mic). Used to gap-fill
        # silence during talkback so the door never sees a TX stall.
        self._last_tx_mono = 0.0
        # When mic PCM was last accepted (before Speex async encode finishes).
        self._mic_queued_mono = 0.0
        self._mic_frames_encoded = 0
        self.rx_packets = 0
        self.rx_bytes = 0
        self.tx_packets = 0
        self.tx_bytes = 0

    @property
    def last_tx_mono(self) -> float:
        return self._last_tx_mono

    def tx_gap_seconds(self, now: float | None = None) -> float:
        """Seconds since the last uplink packet (silence or mic)."""
        if self._last_tx_mono <= 0.0:
            return 999.0
        return (time.monotonic() if now is None else now) - self._last_tx_mono

    @property
    def speex_streaming(self) -> bool:
        """True while the streaming Speex encoder owns the uplink cadence."""
        task = self._speex_pump_task
        return (
            self._speex is not None
            and self._speex.running
            and task is not None
            and not task.done()
        )

    def needs_uplink_gap_fill(
        self,
        *,
        gap_fill_after: float = 0.018,
        now: float | None = None,
    ) -> bool:
        """Return True when keepalive should inject canned silence this tick.

        Streaming Speex: the encoder emits one payload per 20 ms (mic or zeros),
        so canned silence is only a fallback when nothing was sent for more than
        ``SPEEX_FALLBACK_AFTER_S`` (encoder starting, stalled, or dead).
        Other codecs: inject when TX is idle for ``gap_fill_after`` (and always
        when talkback is off).
        """
        now = time.monotonic() if now is None else now
        tx_gap = self.tx_gap_seconds(now)
        if self.speex_streaming:
            return tx_gap >= SPEEX_FALLBACK_AFTER_S
        return tx_gap >= gap_fill_after

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def configure_video(self, session: NegotiatedSession) -> None:
        media = session.video
        if media is None or media.crypto is None:
            raise MediaSessionError("No negotiated video")
        self._remote = (media.connection, media.port)
        self._codec = media.codec({"h264"})
        inbound_policy = pylibsrtp.Policy(
            key=media.crypto.key,
            ssrc_type=pylibsrtp.Policy.SSRC_ANY_INBOUND,
            srtp_profile=pylibsrtp.Policy.SRTP_PROFILE_AES128_CM_SHA1_80,
        )
        self._inbound = pylibsrtp.Session(inbound_policy)

    def configure_audio(self, session: NegotiatedSession) -> None:
        media = session.audio
        if media is None or media.crypto is None:
            return
        codec = select_audio_codec(media)
        if codec is None:
            raise MediaSessionError("No supported negotiated audio codec")
        self._codec = codec
        self._fmt = talkback_format_for(codec)
        self._remote = (media.connection, media.port)
        name = codec.name.casefold()
        if name == "opus":
            try:
                self._opus = OpusEncoder(sample_rate=codec.clock_rate or 48000)
            except Exception as err:  # noqa: BLE001 — missing native lib
                raise MediaSessionError(f"Opus encoder unavailable: {err}") from err
        elif name == "speex":
            self._speex_pending = True
        inbound_policy = pylibsrtp.Policy(
            key=media.crypto.key,
            ssrc_type=pylibsrtp.Policy.SSRC_ANY_INBOUND,
            srtp_profile=pylibsrtp.Policy.SRTP_PROFILE_AES128_CM_SHA1_80,
        )
        outbound_policy = pylibsrtp.Policy(
            key=session.offer.audio_crypto.key,
            ssrc_type=pylibsrtp.Policy.SSRC_ANY_OUTBOUND,
            srtp_profile=pylibsrtp.Policy.SRTP_PROFILE_AES128_CM_SHA1_80,
        )
        self._inbound = pylibsrtp.Session(inbound_policy)
        self._outbound = pylibsrtp.Session(outbound_policy)

    async def prepare_encoders(self, ffmpeg_path: str | None = None) -> None:
        """Start Speex ffmpeg encoder when that codec was negotiated."""
        if not getattr(self, "_speex_pending", False) or self._codec is None:
            return
        path = resolve_ffmpeg(ffmpeg_path)
        if not path:
            _LOGGER.error(
                "Speex negotiated but ffmpeg was not found; talkback/silence uplink disabled"
            )
            self._speex_pending = False
            return
        encoder = SpeexFfmpegEncoder(
            ffmpeg_path=path,
            sample_rate=self._codec.clock_rate or 8000,
            payload_type=self._codec.payload_type,
            on_payload=self._on_speex_payload,
        )
        # Assign before await so protocol close()/teardown during start sees it.
        self._speex = encoder
        try:
            await encoder.start()
        except Exception as err:  # noqa: BLE001
            self._speex = None
            with contextlib.suppress(Exception):
                await encoder.close()
            _LOGGER.error(
                "Speex negotiated but ffmpeg libspeex encoder failed (%s); "
                "talkback/silence uplink disabled",
                err,
            )
            self._speex_pending = False
            return
        self._speex_pending = False
        self._speex_pump_task = asyncio.create_task(self._speex_pump())

    def _on_speex_payload(self, payload: bytes) -> None:
        """Send each encoded Speex frame as soon as ffmpeg emits it."""
        if self._codec is None:
            return
        samples = self._fmt.frame_samples if self._fmt else 160
        with contextlib.suppress(ValueError, pylibsrtp.Error, OSError):
            self._send_payload(payload, samples=samples)

    async def _speex_pump(self) -> None:
        """Feed the encoder one frame every 20 ms for the whole call.

        Mic PCM when talkback is armed and a frame is queued, otherwise zeros, so
        the encoder produces a continuous 50 pps stream (door needs steady TX).
        """
        speex = self._speex
        fmt = self._fmt
        if speex is None or fmt is None:
            return
        frame_bytes = fmt.frame_bytes
        silence = b"\x00" * frame_bytes
        interval = fmt.frame_ms / 1000.0
        next_at = time.monotonic()
        try:
            while self._speex is speex and speex.running:
                if self._talkback and len(self._pcm) >= frame_bytes:
                    frame = bytes(self._pcm[:frame_bytes])
                    del self._pcm[:frame_bytes]
                    self._mic_frames_encoded += 1
                else:
                    frame = silence
                speex.write_frame(frame)
                next_at += interval
                delay = next_at - time.monotonic()
                if delay < -0.25:
                    next_at = time.monotonic()  # event loop stalled: resync
                    delay = 0.0
                await asyncio.sleep(max(0.0, delay))
        except asyncio.CancelledError:
            raise

    def prime_remote(self) -> None:
        if self.transport is not None and self._remote is not None:
            self.transport.sendto(binding_request(), self._remote)

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if reply_binding(self.transport, data, addr):
            return
        if self._inbound is None:
            return
        try:
            plain = self._inbound.unprotect(data)
        except pylibsrtp.Error:
            return
        self.rx_packets += 1
        self.rx_bytes += len(plain)
        if not self._got_media:
            self._got_media = True
            if self.on_first_media:
                self.on_first_media()
        # Opus / Speex / G.711: forward decrypted RTP straight to RTSP.
        self.on_plain_rtp(plain, self.kind)

    def set_talkback(self, enabled: bool) -> None:
        self._talkback = enabled
        if not enabled:
            self._pcm.clear()
            self._mic_queued_mono = 0.0

    async def send_silence(self, *, force: bool = False) -> None:
        """Send one silence frame.

        When ``force`` is False (legacy), silence is suppressed while talkback
        is enabled. Prefer the session keepalive's gap-fill path (``force=True``)
        so uplink never stalls waiting for mic frames.
        """
        if self._codec is None:
            return
        if self._talkback and not force:
            return
        name = self._codec.name.casefold()
        try:
            if name in {"pcma", "pcmu"}:
                payload = silence_frame(self._codec.name)
                self._send_payload(payload, samples=160)
            elif name == "opus" and self._opus is not None:
                self._send_payload(self._opus.encode_silence(), samples=self._opus.frame_samples)
            elif name == "speex":
                # Prefer canned 8 kHz Speex silence (door opens downlink once it
                # hears upstream). Fall back to ffmpeg encoder when available.
                samples = self._fmt.frame_samples if self._fmt else 160
                payload = speex_silence_frame(self._codec.clock_rate or 8000)
                if payload:
                    self._send_payload(payload, samples=samples)
        except (ValueError, pylibsrtp.Error, OSError):
            return

    def send_pcm(self, pcm: bytes) -> None:
        """Queue PCM for talkback (G.711/Opus encode inline; Speex via the pump)."""
        if not self._talkback or self._codec is None or self._fmt is None:
            return
        self._mic_queued_mono = time.monotonic()
        self._pcm.extend(pcm)
        name = self._codec.name.casefold()
        frame_bytes = self._fmt.frame_bytes
        # Bound latency: keep at most ~100 ms of PCM if Speex encode is slow.
        max_buffered = frame_bytes * 5
        if len(self._pcm) > max_buffered:
            del self._pcm[:-max_buffered]
        if name == "speex":
            # The streaming pump consumes self._pcm every 20 ms (see
            # ``_speex_pump``); nothing to encode inline.
            return
        while len(self._pcm) >= frame_bytes:
            chunk = bytes(self._pcm[:frame_bytes])
            del self._pcm[:frame_bytes]
            if name in {"pcma", "pcmu"}:
                samples = len(chunk) // 2
                payload = encode_g711(chunk, self._codec.name)
                self._send_payload(payload, samples=samples)
            elif name == "opus" and self._opus is not None:
                try:
                    payload = self._opus.encode(chunk)
                except Exception:  # noqa: BLE001
                    continue
                self._send_payload(payload, samples=self._opus.frame_samples)

    def _send_payload(self, payload: bytes, *, samples: int) -> None:
        if (
            self._codec is None
            or self._outbound is None
            or self._remote is None
            or self.transport is None
        ):
            return
        packet = serialize_rtp(
            payload_type=self._codec.payload_type,
            sequence=self._sequence,
            timestamp=self._timestamp,
            ssrc=self._ssrc,
            payload=payload,
            marker=self._first_packet,
        )
        protected = self._outbound.protect(packet)
        self.transport.sendto(protected, self._remote)
        self.tx_packets += 1
        self.tx_bytes += len(protected)
        self._last_tx_mono = time.monotonic()
        self._first_packet = False
        self._sequence = (self._sequence + 1) & 0xFFFF
        self._timestamp = (self._timestamp + samples) & 0xFFFFFFFF

    @property
    def codec(self) -> Codec | None:
        return self._codec

    @property
    def talkback_format(self) -> TalkbackFormat | None:
        return self._fmt

    def close(self) -> None:
        self.set_talkback(False)
        pump, self._speex_pump_task = self._speex_pump_task, None
        if pump is not None:
            pump.cancel()
        speex, self._speex = self._speex, None
        if speex is not None:
            with contextlib.suppress(RuntimeError):
                loop = asyncio.get_running_loop()
                loop.create_task(speex.close())
        self._opus = None
        self._fmt = None
        if self.transport:
            self.transport.close()
            self.transport = None


class SrtpMediaSession:
    """One monitoring call's media: STUN, SRTP, silence, talkback, RTP forward."""

    def __init__(
        self,
        sip: SipClient,
        on_plain_rtp: RtpCallback | None = None,
        on_keyframe: Callable[[bytes], None] | None = None,
        ffmpeg_path: str | None = None,
        on_log: Callable[[str], None] | None = None,
    ) -> None:
        self.sip = sip
        self.on_plain_rtp = on_plain_rtp
        self.on_keyframe = on_keyframe
        self.ffmpeg_path = ffmpeg_path
        self.on_log = on_log
        self.negotiated: NegotiatedSession | None = None
        self.audio: _MediaRtpProtocol | None = None
        self.video: _MediaRtpProtocol | None = None
        self.talkback_enabled = False
        # Set when the answer omitted usable audio (port 0 / missing section).
        self.audio_reject_reason: str | None = None
        self.last_answer_redacted: str | None = None
        self._audio_rtcp: asyncio.DatagramTransport | None = None
        self._video_rtcp: asyncio.DatagramTransport | None = None
        self._primer: asyncio.Task[None] | None = None
        self._keepalive: asyncio.Task[None] | None = None
        self._idle: asyncio.Task[None] | None = None
        self._first_video = asyncio.Event()
        self._last_packet = 0.0
        self._ending = False
        # Sticky: set by end()/remote_ended so a finished teardown cannot be
        # mistaken for a still-live session (``_ending`` clears in finally).
        self._discarded = False
        self._teardown_done = asyncio.Event()
        self._teardown_done.set()
        self._last_keyframe: bytes | None = None
        # Do not claim sip.on_call_end in __init__: a reconnect may construct this
        # object before the previous session's BYE finishes. start() installs it.

    @property
    def active(self) -> bool:
        return self.negotiated is not None and not self._ending and not self._discarded

    @property
    def last_keyframe(self) -> bytes | None:
        return self._last_keyframe

    def _claim_call_end_callback(self) -> None:
        self.sip.on_call_end = self.remote_ended

    def _release_call_end_callback(self) -> None:
        if self.sip.on_call_end == self.remote_ended:
            self.sip.on_call_end = None

    def _dispatch_rtp(self, packet: bytes, kind: str) -> None:
        self._last_packet = time.monotonic()
        if kind == "video":
            try:
                _header, payload = parse_rtp(packet)
            except ValueError:
                payload = b""
            else:
                if is_h264_keyframe(payload):
                    # Cache raw annex-B-ish NAL for snapshot helpers; store RTP payload.
                    self._last_keyframe = payload
                    if self.on_keyframe:
                        self.on_keyframe(payload)
                if not self._first_video.is_set():
                    self._first_video.set()
        if self.on_plain_rtp:
            result = self.on_plain_rtp(packet, kind)
            if asyncio.iscoroutine(result):
                asyncio.create_task(result)

    def _ensure_not_discarded(self) -> None:
        if self._discarded or self.audio is None or self.video is None:
            raise MediaSessionError("Media session was ended")

    async def start(self, device_address: str) -> NegotiatedSession:
        # Never clobber an in-flight teardown's event (Bugbot): waiters must
        # observe the same Event that _teardown will set.
        if self._ending:
            await self._teardown_done.wait()
        if self._discarded:
            raise MediaSessionError("Media session was ended")
        if self.negotiated:
            raise MediaSessionError("A media session is already active")
        self.talkback_enabled = False
        self.audio_reject_reason = None
        self.last_answer_redacted = None
        self._claim_call_end_callback()
        owned_dialog = None
        audio_sockets, audio_port = await asyncio.to_thread(reserve_even_pair)
        video_sockets, video_port = await asyncio.to_thread(reserve_even_pair)

        def _close_reserved() -> None:
            for reserved in audio_sockets + video_sockets:
                with contextlib.suppress(OSError):
                    reserved.close()

        try:
            if self._discarded:
                _close_reserved()
                raise MediaSessionError("Media session was ended")
            try:
                mappings = await asyncio.to_thread(
                    discover_mappings, audio_sockets + video_sockets
                )
            except StunError as err:
                _close_reserved()
                raise MediaSessionError(str(err)) from err
            except Exception:
                _close_reserved()
                raise
            if self._discarded:
                _close_reserved()
                raise MediaSessionError("Media session was ended")
            public_addresses = {item[0] for item in mappings}
            if len(public_addresses) != 1:
                _close_reserved()
                raise MediaSessionError("STUN returned inconsistent public media addresses")
            address = public_addresses.pop()
            loop = asyncio.get_running_loop()
            try:
                _audio_transport, audio_proto = await loop.create_datagram_endpoint(
                    lambda: _MediaRtpProtocol(
                        "audio",
                        self._dispatch_rtp,
                        on_first_media=lambda: _LOGGER.debug("inbound audio RTP"),
                    ),
                    sock=audio_sockets[0],
                )
                audio_rtcp, _ = await loop.create_datagram_endpoint(
                    _StunResponderProtocol, sock=audio_sockets[1]
                )
                _video_transport, video_proto = await loop.create_datagram_endpoint(
                    lambda: _MediaRtpProtocol("video", self._dispatch_rtp),
                    sock=video_sockets[0],
                )
                video_rtcp, _ = await loop.create_datagram_endpoint(
                    _StunResponderProtocol, sock=video_sockets[1]
                )
            except OSError as err:
                _close_reserved()
                raise MediaSessionError("RTP socket activation failed") from err

            if self._discarded:
                audio_proto.close()
                video_proto.close()
                audio_rtcp.close()
                video_rtcp.close()
                raise MediaSessionError("Media session was ended")

            self.audio = audio_proto
            self.video = video_proto
            self._audio_rtcp = audio_rtcp
            self._video_rtcp = video_rtcp
            offer = build_monitoring_offer(
                address=address,
                audio_port=audio_port,
                video_port=video_port,
                device_address=device_address,
                advertised_audio_port=mappings[0][1],
                advertised_audio_rtcp_port=mappings[1][1],
                advertised_video_port=mappings[2][1],
                advertised_video_rtcp_port=mappings[3][1],
            )
            # Abort before INVITE so a finished end() during STUN/sockets does
            # not occupy the door's single monitoring slot.
            self._ensure_not_discarded()
            try:
                ring_call = self._pending_ring()
                if ring_call is not None:
                    # The door answers monitoring INVITEs with 486 while its
                    # doorbell call rings (field 24 Nov 2026): take that call.
                    try:
                        answer = await self._answer_ring(
                            ring_call, offer, mappings[1][1], mappings[3][1]
                        )
                    except SipError as ring_err:
                        # Nothing answered (CANCELled meanwhile / unusable offer):
                        # keep today's monitoring path (486 retries until free).
                        if ring_err.dialog is not None or self.sip._dialog is not None:
                            raise
                        _LOGGER.warning("Ring answer skipped: %s", ring_err)
                        if self.on_log:
                            with contextlib.suppress(Exception):
                                self.on_log(f"Ring answer skipped: {ring_err}")
                        answer = await self.sip.start_monitoring(offer.sdp)
                else:
                    answer = await self.sip.start_monitoring(offer.sdp)
            except SipError as err:
                # Only BYE a dialog this attempt installed (ACK-after-200).
                # Never snapshot sip._dialog — a replacement may already own it.
                owned_dialog = err.dialog
                raise
            owned_dialog = self.sip._dialog
            # ``_ending`` clears when teardown finishes, so also require live
            # sockets / not-discarded (HomeKit reconnect during INVITE/486).
            self._ensure_not_discarded()
            # Field diagnosis: keep the door's answer with SDES keys stripped.
            self.last_answer_redacted = redact_sdp(answer).rstrip()
            _LOGGER.info("Monitoring SDP answer (redacted):\n%s", self.last_answer_redacted)
            audio_explain = explain_answer_audio(answer)
            session = parse_answer(answer, offer)
            self._ensure_not_discarded()
            self.negotiated = session
            if session.audio is None:
                self.audio_reject_reason = audio_explain
                _LOGGER.warning(
                    "Monitoring answer negotiated video only; audio not usable (%s)",
                    audio_explain,
                )
            else:
                self.audio_reject_reason = None
                _LOGGER.info(
                    "Monitoring negotiated audio: %s", format_negotiated_audio(session)
                )
            self.audio.configure_audio(session)
            self.video.configure_video(session)
            await self.audio.prepare_encoders(self.ffmpeg_path)
            self.audio.prime_remote()
            self.video.prime_remote()
            if session.audio:
                audio_rtcp.sendto(
                    binding_request(), (session.audio.connection, session.audio.port + 1)
                )
            if session.video:
                video_rtcp.sendto(
                    binding_request(), (session.video.connection, session.video.port + 1)
                )
            self._first_video = asyncio.Event()
            self._last_packet = time.monotonic()
            self._primer = asyncio.create_task(self._prime_relay())
            self._keepalive = asyncio.create_task(self._audio_keepalive())
            self._idle = asyncio.create_task(self._rtp_counter_log())
            if session.audio:
                codec = select_audio_codec(session.audio)
                msg = (
                    "Uplink silence keepalive started "
                    f"({codec.name}/{codec.clock_rate if codec else '?'}) — "
                    "door needs TX audio before it opens downlink"
                )
                _LOGGER.info("%s", msg)
                if self.on_log:
                    with contextlib.suppress(Exception):
                        self.on_log(msg)
            return session
        except Exception:
            # Failed-start cleanup must not set ``_discarded`` — 486 retries
            # call start() again on the same object. BYE only the dialog this
            # start() created so a newer HomeKit session's dialog survives.
            await self._teardown(send_bye=False, discard=False)
            if owned_dialog is not None:
                with contextlib.suppress(Exception):
                    await self.sip.end_monitoring(owned_dialog)
            raise

    def _pending_ring(self) -> str | None:
        pending = getattr(self.sip, "pending_ring", None)
        return pending() if callable(pending) else None

    async def _answer_ring(
        self, call_id: str, offer: MonitoringOffer, audio_rtcp: int, video_rtcp: int
    ) -> bytes:
        door_offer = self.sip.ring_offer(call_id)
        if not door_offer:
            raise SipError("Doorbell call carried no SDP offer")
        try:
            door = parse_answer(door_offer, offer)
            answer_sdp = build_ring_answer(
                door_offer,
                door,
                offer,
                audio_rtcp_port=audio_rtcp,
                video_rtcp_port=video_rtcp,
            )
        except SdpError as err:
            # Leave the call ringing for the indoor unit / app; fall back.
            raise SipError(f"Doorbell call offer unusable: {err}") from err
        msg = "Answering the ringing doorbell call for HomeKit live view"
        _LOGGER.warning("%s", msg)
        if self.on_log:
            with contextlib.suppress(Exception):
                self.on_log(msg)
        return await self.sip.answer_ring(call_id, answer_sdp)

    async def end(self) -> None:
        await self._teardown(send_bye=True, discard=True)

    async def remote_ended(self) -> None:
        await self._teardown(send_bye=False, discard=True)

    def talkback_block_reason(self) -> str | None:
        """Return why talkback cannot start, or None when it can."""
        if self.negotiated is None or self._ending or self._discarded:
            return "no active monitoring call"
        if self.negotiated.audio is None:
            detail = self.audio_reject_reason or "answer omitted usable audio"
            return f"outdoor unit did not negotiate audio ({detail})"
        if self.audio is None:
            return "audio RTP socket is not configured"
        if self.negotiated.audio.direction not in {"sendrecv", "recvonly"}:
            return (
                "outdoor unit audio direction is "
                f"{self.negotiated.audio.direction} (need sendrecv or recvonly)"
            )
        if select_audio_codec(self.negotiated.audio) is None:
            return "outdoor unit selected an unsupported audio codec"
        if (
            self.audio
            and self.audio.codec
            and self.audio.codec.name.casefold() == "speex"
            and self.audio._speex is None
        ):
            return "Speex negotiated but ffmpeg libspeex encoder is unavailable"
        return None

    def talkback_format(self) -> TalkbackFormat | None:
        if self.audio and self.audio.talkback_format:
            return self.audio.talkback_format
        codec = select_audio_codec(self.negotiated.audio) if self.negotiated else None
        return talkback_format_for(codec) if codec else None

    def selected_audio_codec(self) -> Codec | None:
        if not self.negotiated:
            return None
        return select_audio_codec(self.negotiated.audio)

    async def set_talkback(self, enabled: bool) -> None:
        if enabled:
            reason = self.talkback_block_reason()
            if reason is not None:
                raise MediaSessionError(f"Talkback unavailable: {reason}")
        self.talkback_enabled = enabled
        if self.audio:
            self.audio.set_talkback(enabled)

    def send_talkback_pcm(self, pcm: bytes) -> None:
        if self.talkback_enabled and self.audio:
            self.audio.send_pcm(pcm)

    async def _prime_relay(self) -> None:
        try:
            while not self._first_video.is_set() and not self._ending:
                if self.audio:
                    self.audio.prime_remote()
                if self.video:
                    self.video.prime_remote()
                session = self.negotiated
                if session and session.audio and self._audio_rtcp:
                    self._audio_rtcp.sendto(
                        binding_request(),
                        (session.audio.connection, session.audio.port + 1),
                    )
                if session and session.video and self._video_rtcp:
                    self._video_rtcp.sendto(
                        binding_request(),
                        (session.video.connection, session.video.port + 1),
                    )
                try:
                    await asyncio.wait_for(self._first_video.wait(), timeout=1.5)
                except TimeoutError:
                    continue
        except asyncio.CancelledError:
            raise

    async def _audio_keepalive(self) -> None:
        """Maintain ~50 pps uplink: silence, or gap-fill when mic frames lag.

        Field regression (0.1.14–0.1.16): ``set_talkback(True)`` stopped silence
        before the HomeKit return-audio ffmpeg pipeline produced PCM, so TX
        stalled (~5 s at fixed tx_pkts) and the door never heard the phone.

        Speex (0.1.24): the streaming encoder pump owns the cadence; canned
        silence is only a >150 ms fallback (``needs_uplink_gap_fill``).
        """
        try:
            while not self._ending:
                session = self.negotiated
                if (
                    self.audio
                    and session
                    and session.audio
                    and session.audio.direction in {"sendrecv", "recvonly"}
                ):
                    if self.audio.speex_streaming:
                        if self.audio.needs_uplink_gap_fill():
                            await self.audio.send_silence(force=True)
                    elif not self.talkback_enabled:
                        await self.audio.send_silence()
                    elif self.audio.needs_uplink_gap_fill():
                        # Talkback armed but no mic ready this ptime — keep TX alive.
                        await self.audio.send_silence(force=True)
                await asyncio.sleep(0.02)
        except asyncio.CancelledError:
            raise

    async def _rtp_counter_log(self) -> None:
        """Log audio rx/tx counts (and Speex encode lag) every 5 s for the first 120 s."""
        try:
            started = time.monotonic()
            last_tx = 0
            while not self._ending:
                await asyncio.sleep(RTP_COUNTER_LOG_INTERVAL)
                if self._ending:
                    return
                elapsed = time.monotonic() - started
                audio = self.audio
                if audio is None:
                    continue
                tx_delta = audio.tx_packets - last_tx
                last_tx = audio.tx_packets
                msg = (
                    f"RTP audio counters t={elapsed:.0f}s "
                    f"rx_pkts={audio.rx_packets} rx_bytes={audio.rx_bytes} "
                    f"tx_pkts={audio.tx_packets} tx_bytes={audio.tx_bytes} "
                    f"tx_last5s={tx_delta} (expect ~250)"
                )
                speex = audio._speex
                if speex is not None:
                    msg += (
                        f" mic_frames={audio._mic_frames_encoded} " + speex.describe()
                    )
                _LOGGER.info("%s", msg)
                if self.on_log:
                    with contextlib.suppress(Exception):
                        self.on_log(msg)
                if elapsed >= RTP_COUNTER_LOG_WINDOW:
                    return
        except asyncio.CancelledError:
            raise

    async def _teardown(self, *, send_bye: bool, discard: bool = True) -> None:
        # Wait for an in-flight teardown instead of returning early: overlapping
        # end() calls from on_connect / on_teardown must not race socket closes.
        if discard:
            self._discarded = True
        if self._ending:
            await self._teardown_done.wait()
            return
        self._ending = True
        self._teardown_done = asyncio.Event()
        try:
            self.talkback_enabled = False
            if self.audio:
                self.audio.set_talkback(False)
            for attr in ("_keepalive", "_primer", "_idle"):
                task = getattr(self, attr)
                if task:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    setattr(self, attr, None)
            if self.audio:
                self.audio.close()
                self.audio = None
            if self.video:
                self.video.close()
                self.video = None
            if self._audio_rtcp:
                self._audio_rtcp.close()
                self._audio_rtcp = None
            if self._video_rtcp:
                self._video_rtcp.close()
                self._video_rtcp = None
            if send_bye:
                with contextlib.suppress(Exception):
                    await self.sip.end_monitoring()
            self._release_call_end_callback()
            self.negotiated = None
            self.audio_reject_reason = None
            self.last_answer_redacted = None
        finally:
            self._ending = False
            self._teardown_done.set()


def next_reconnect_delay(attempt: int) -> float:
    """Return the backoff delay for reconnect attempt ``attempt`` (0-based)."""
    from .const import SIP_RECONNECT_BACKOFF

    if attempt < 0:
        attempt = 0
    if attempt >= len(SIP_RECONNECT_BACKOFF):
        return float(SIP_RECONNECT_BACKOFF[-1])
    return float(SIP_RECONNECT_BACKOFF[attempt])


def new_client_id() -> str:
    """Allocate a fresh Legrand SIP clientId (never reuse HA's)."""
    return str(secrets.randbelow(9) + 1) + "".join(
        str(secrets.randbelow(10)) for _ in range(21)
    )

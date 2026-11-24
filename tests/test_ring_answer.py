"""0.1.23: answer the ringing doorbell call from HomeKit live view."""

from __future__ import annotations

import asyncio
import base64

import pytest

from c100x.models import SipAccount
from c100x.sdp import SRTP_SUITE, build_monitoring_offer, build_ring_answer, parse_answer
from c100x.sip import SipClient, SipError, SipFramer

DOMAIN_GW = "gw123.bs.iotleg.com"
K1 = base64.b64encode(b"A" * 30).decode()
K2 = base64.b64encode(b"B" * 30).decode()
K3 = base64.b64encode(b"C" * 46).decode()

# Shape of the real ring INVITE offer logged by 0.1.22 on 24 Nov 2026 (keys fake).
RING_OFFER = (
    "v=0\r\no=c100x 3046 1345 IN IP4 127.0.0.1\r\ns=Talk\r\nc=IN IP4 51.105.204.121\r\nt=0 0\r\n"
    "a=rtcp-xr:rcvr-rtt=all:10000 stat-summary=loss,dup,jitt,TTL voip-metrics\r\na=nortpproxy:yes\r\n"
    "m=audio 58364 RTP/SAVP 96 18 101\r\na=rtpmap:96 speex/8000\r\na=fmtp:96 vbr=on\r\n"
    "a=fmtp:18 annexb=yes\r\na=rtpmap:101 telephone-event/8000\r\n"
    f"a=crypto:1 AES_CM_128_HMAC_SHA1_80 inline:{K1}\r\n"
    f"a=crypto:2 AES_CM_128_HMAC_SHA1_32 inline:{K1}\r\n"
    f"a=crypto:3 AES_256_CM_HMAC_SHA1_80 inline:{K3}\r\n"
    f"a=crypto:4 AES_256_CM_HMAC_SHA1_32 inline:{K3}\r\n"
    "a=rtcp-fb:* trr-int 5000\r\n"
    "m=video 27904 RTP/SAVP 96 97\r\na=rtpmap:96 H264/90000\r\na=fmtp:96 profile-level-id=42801F\r\n"
    "a=rtpmap:97 MP4V-ES/90000\r\na=fmtp:97 profile-level-id=3\r\n"
    f"a=crypto:1 AES_CM_128_HMAC_SHA1_80 inline:{K2}\r\n"
    f"a=crypto:2 AES_CM_128_HMAC_SHA1_32 inline:{K2}\r\n"
    f"a=crypto:3 AES_256_CM_HMAC_SHA1_80 inline:{K3}\r\n"
    f"a=crypto:4 AES_256_CM_HMAC_SHA1_32 inline:{K3}\r\n"
    "a=rtcp-fb:96 nack pli\r\n"
)


def local_offer():
    return build_monitoring_offer(
        address="203.0.113.5",
        audio_port=40000,
        video_port=40002,
        device_address="eu1",
        advertised_audio_port=50000,
        advertised_audio_rtcp_port=50001,
        advertised_video_port=50002,
        advertised_video_rtcp_port=50003,
    )


def test_ring_offer_parses_with_first_supported_crypto() -> None:
    offer = local_offer()
    door = parse_answer(RING_OFFER, offer)
    assert door.audio.crypto.tag == 1 and door.audio.crypto.suite == SRTP_SUITE
    assert door.audio.crypto.key == b"A" * 30
    assert door.video.crypto.key == b"B" * 30
    assert door.audio.connection == "51.105.204.121" and door.audio.port == 58364
    assert door.video.port == 27904 and door.video.direction == "sendrecv"


def test_ring_answer_mirrors_offer() -> None:
    offer = local_offer()
    door = parse_answer(RING_OFFER, offer)
    sdp = build_ring_answer(RING_OFFER, door, offer, audio_rtcp_port=50001, video_rtcp_port=50003)
    lines = sdp.split("\r\n")
    assert "m=audio 50000 RTP/SAVP 96 101" in lines
    assert "a=rtpmap:96 speex/8000" in lines and "a=fmtp:96 vbr=on" in lines
    assert "a=rtpmap:101 telephone-event/8000" in lines
    assert "m=video 50002 RTP/SAVP 96" in lines
    assert "a=rtpmap:96 H264/90000" in lines and "a=recvonly" in lines
    assert f"a=crypto:1 {SRTP_SUITE} inline:{offer.audio_crypto.inline}" in lines
    assert f"a=crypto:1 {SRTP_SUITE} inline:{offer.video_crypto.inline}" in lines
    assert lines.index("m=audio 50000 RTP/SAVP 96 101") < lines.index("m=video 50002 RTP/SAVP 96")
    assert "a=DEVADDR" not in sdp and "MP4V" not in sdp and K1 not in sdp


class FakeWriter:
    def __init__(self) -> None:
        self.data = bytearray()

    def write(self, data: bytes) -> None:
        self.data += data

    async def drain(self) -> None:
        pass


def ring_invite(call_id: str = "ring-1") -> bytes:
    body = RING_OFFER.encode()
    return (
        f"INVITE sip:user@10.0.0.9:5060;transport=tls SIP/2.0\r\n"
        "Via: SIP/2.0/TLS 51.105.204.121:5228;branch=z9hG4bKproxy\r\n"
        "Via: SIP/2.0/TLS 10.1.1.1:5061;branch=z9hG4bKdoor;rport=5061\r\n"
        "Record-Route: <sip:51.105.204.121:5228;transport=tls;lr>\r\n"
        f"From: <sip:c100x@{DOMAIN_GW}>;tag=doortag\r\n"
        f"To: <sip:user@{DOMAIN_GW}>\r\n"
        f"Call-ID: {call_id}\r\n"
        "CSeq: 20 INVITE\r\n"
        f"Contact: <sip:c100x@10.1.1.1:5061;transport=tls>\r\n"
        "Content-Type: application/sdp\r\n"
        f"Content-Length: {len(body)}\r\n\r\n"
    ).encode() + body


def make_sip() -> tuple[SipClient, FakeWriter]:
    async def on_ring(event):
        pass

    account = SipAccount(client_id="c", sip_uri=f"user@{DOMAIN_GW}", sip_password="x", user_oid="o")
    sip = SipClient(account, "c", "k", "ca", on_ring)
    writer = FakeWriter()
    sip._writer = writer
    return sip, writer


async def feed(sip, raw: bytes) -> None:
    for msg in SipFramer().feed(raw).messages:
        await sip._handle_request(msg)


def responses(writer: FakeWriter) -> list[str]:
    return [chunk for chunk in writer.data.decode().split("SIP/2.0 ") if chunk[:3].isdigit()]


def test_framer_keeps_every_via_in_order() -> None:
    msg = SipFramer().feed(ring_invite()).messages[0]
    assert msg.headers["via"].index("z9hG4bKproxy") < msg.headers["via"].index("z9hG4bKdoor")


@pytest.mark.asyncio
async def test_ringing_carries_to_tag_and_all_vias() -> None:
    sip, writer = make_sip()
    await feed(sip, ring_invite())
    (ringing,) = responses(writer)
    assert ringing.startswith("180 Ringing")
    assert "z9hG4bKproxy" in ringing and "z9hG4bKdoor" in ringing
    assert ";tag=" in ringing.split("To:", 1)[1].split("\r\n", 1)[0]
    assert "CSeq: 20 INVITE" in ringing


@pytest.mark.asyncio
async def test_cancel_sends_487_and_clears_pending() -> None:
    sip, writer = make_sip()
    await feed(sip, ring_invite())
    cancel = ring_invite().replace(b"INVITE sip:", b"CANCEL sip:", 1).replace(b"20 INVITE", b"20 CANCEL")
    await feed(sip, cancel)
    codes = [r[:3] for r in responses(writer)]
    assert codes == ["180", "200", "487"]
    assert sip.pending_ring() is None


@pytest.mark.asyncio
async def test_answer_ring_sends_200_waits_ack_and_bye_uses_dialog() -> None:
    sip, writer = make_sip()
    await feed(sip, ring_invite())
    call_id = sip.pending_ring()
    assert call_id == "ring-1"
    task = asyncio.create_task(sip.answer_ring(call_id, "v=0\r\nANSWER\r\n"))
    await asyncio.sleep(0.01)
    ok = responses(writer)[-1]
    assert ok.startswith("200 OK")
    assert "Record-Route: <sip:51.105.204.121:5228;transport=tls;lr>" in ok
    assert "Content-Type: application/sdp" in ok and ok.endswith("ANSWER\r\n")
    to_line = ok.split("\r\nTo: ", 1)[1].split("\r\n", 1)[0]
    ringing_to = responses(writer)[0].split("\r\nTo: ", 1)[1].split("\r\n", 1)[0]
    assert to_line == ringing_to and ";tag=" in to_line
    ack = (
        "ACK sip:user@10.0.0.9 SIP/2.0\r\n"
        f"Call-ID: ring-1\r\nCSeq: 20 ACK\r\nContent-Length: 0\r\n\r\n"
    ).encode()
    await feed(sip, ack)
    offer = await task
    assert offer == RING_OFFER.encode()
    assert sip._dialog is not None and sip.pending_ring() is None
    dialog = sip._dialog
    assert dialog.remote_target == "sip:c100x@10.1.1.1:5061;transport=tls"
    assert dialog.route_set == ("<sip:51.105.204.121:5228;transport=tls;lr>",)
    assert dialog.remote_to == f"<sip:c100x@{DOMAIN_GW}>;tag=doortag"

    sent = []

    async def fake_dialog_request(d, method, seq, *, wait=True):
        sent.append((d, method))
        from c100x.sip import SipMessage

        return SipMessage("SIP/2.0 200 OK", {})

    sip._dialog_request = fake_dialog_request
    await sip.end_monitoring()
    assert sent == [(dialog, "BYE")] and sip._dialog is None


@pytest.mark.asyncio
async def test_answer_ring_without_ack_raises_with_dialog(monkeypatch) -> None:
    monkeypatch.setattr("c100x.sip.RING_ACK_TIMEOUT_SECONDS", 0.01)
    sip, _writer = make_sip()
    await feed(sip, ring_invite())
    with pytest.raises(SipError) as info:
        await sip.answer_ring("ring-1", "v=0\r\n")
    assert info.value.dialog is not None and sip._dialog is None


@pytest.mark.asyncio
async def test_answer_ring_after_cancel_is_refused() -> None:
    sip, _writer = make_sip()
    await feed(sip, ring_invite())
    cancel = ring_invite().replace(b"INVITE sip:", b"CANCEL sip:", 1)
    await feed(sip, cancel)
    with pytest.raises(SipError):
        await sip.answer_ring("ring-1", "v=0\r\n")


@pytest.mark.asyncio
async def test_old_ring_is_not_answerable(monkeypatch) -> None:
    sip, _writer = make_sip()
    await feed(sip, ring_invite())
    monkeypatch.setattr("c100x.sip.RING_ANSWER_MAX_AGE_SECONDS", -1)
    assert sip.pending_ring() is None


@pytest.mark.asyncio
async def test_media_start_answers_pending_ring_instead_of_monitoring(monkeypatch) -> None:
    import c100x.srtp_media as sm

    monkeypatch.setattr(
        sm, "discover_mappings", lambda socks: [("127.0.0.1", s.getsockname()[1]) for s in socks]
    )
    offer_text = RING_OFFER.replace("51.105.204.121", "127.0.0.1")

    class FakeSip:
        on_call_end = None
        _dialog = None

        def __init__(self) -> None:
            self.answered: list[str] = []
            self.monitoring = 0
            self.byes = 0

        def pending_ring(self):
            return "ring-1"

        def ring_offer(self, call_id):
            return offer_text.encode()

        async def answer_ring(self, call_id, answer_sdp):
            self.answered.append(answer_sdp)
            return offer_text.encode()

        async def start_monitoring(self, offer_sdp):
            self.monitoring += 1
            raise SipError("Monitoring call failed with SIP status 486")

        async def end_monitoring(self, dialog=None):
            self.byes += 1

    sip = FakeSip()
    media = sm.SrtpMediaSession(sip)
    session = await media.start("eu1")
    try:
        assert sip.monitoring == 0 and len(sip.answered) == 1
        assert "m=audio" in sip.answered[0] and "a=recvonly" in sip.answered[0]
        assert session.video.port == 27904
        assert session.audio.codecs[0].name == "speex"
    finally:
        await media.end()
    assert sip.byes == 1


@pytest.mark.asyncio
async def test_media_start_without_ring_uses_monitoring(monkeypatch) -> None:
    import c100x.srtp_media as sm

    monkeypatch.setattr(
        sm, "discover_mappings", lambda socks: [("127.0.0.1", s.getsockname()[1]) for s in socks]
    )

    class FakeSip:
        on_call_end = None
        _dialog = None
        monitoring = 0

        def pending_ring(self):
            return None

        async def start_monitoring(self, offer_sdp):
            self.monitoring += 1
            raise SipError("Monitoring call failed with SIP status 486")

    sip = FakeSip()
    media = sm.SrtpMediaSession(sip)
    with pytest.raises(SipError):
        await media.start("eu1")
    assert sip.monitoring == 1


@pytest.mark.asyncio
async def test_ring_cancelled_before_answer_falls_back_to_monitoring(monkeypatch) -> None:
    import c100x.srtp_media as sm

    monkeypatch.setattr(
        sm, "discover_mappings", lambda socks: [("127.0.0.1", s.getsockname()[1]) for s in socks]
    )
    offer_text = RING_OFFER.replace("51.105.204.121", "127.0.0.1")

    class FakeSip:
        on_call_end = None
        _dialog = None
        monitoring = 0

        def pending_ring(self):
            return "ring-1"

        def ring_offer(self, call_id):
            return offer_text.encode()

        async def answer_ring(self, call_id, answer_sdp):
            raise SipError("Doorbell call is no longer ringing")

        async def start_monitoring(self, offer_sdp):
            self.monitoring += 1
            raise SipError("Monitoring call failed with SIP status 486")

    sip = FakeSip()
    media = sm.SrtpMediaSession(sip)
    with pytest.raises(SipError, match="486"):
        await media.start("eu1")
    assert sip.monitoring == 1

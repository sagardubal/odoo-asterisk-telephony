"""FreePBX-shaped asteriskcdrdb.cdr rows (calldate in UTC local time)."""


def row(**kw):
    base = {c: "" for c in (
        "calldate", "clid", "src", "dst", "dcontext", "channel", "dstchannel",
        "lastapp", "lastdata", "duration", "billsec", "disposition", "uniqueid",
        "userfield", "did", "recordingfile", "cnum", "outbound_cnum", "linkedid",
        "sequence")}
    base.update({"duration": "0", "billsec": "0", "sequence": "1"})
    base.update(kw)
    return base


INBOUND_ANSWERED = [
    row(calldate="2026-09-21 11:00:00", src="+919000012345", cnum="+919000012345",
        dst="s", dcontext="from-trunk", channel="PJSIP/Plivo-00000001",
        dstchannel="Local/101@from-queue-00000002;1", lastapp="Dial",
        lastdata="Local/101@from-queue/n,20,tT", duration="60", billsec="52",
        disposition="ANSWERED", did="+919876520001", uniqueid="1726896600.1",
        linkedid="1726896600.1", sequence="1",
        recordingfile="in-+919876520001-+919000012345-20260921-110000-1726896600.1.wav"),
    row(calldate="2026-09-21 11:00:02", src="+919000012345", dst="101",
        dcontext="from-queue", channel="Local/101@from-queue-00000002;2",
        dstchannel="PJSIP/101-00000003", lastapp="Dial", duration="58",
        billsec="50", disposition="ANSWERED", uniqueid="1726896602.3",
        linkedid="1726896600.1", sequence="3"),
]

INBOUND_VOICEMAIL = [
    row(calldate="2026-09-21 19:30:00", src="9991122233", cnum="9991122233", dst="s",
        channel="PJSIP/Plivo-00000010", dstchannel="Local/102@from-queue-00000011;1",
        lastapp="Dial", duration="20", billsec="0", disposition="NO ANSWER",
        did="+919876520026", uniqueid="1726927200.10", linkedid="1726927200.10",
        sequence="10"),
    row(calldate="2026-09-21 19:30:20", src="9991122233", dst="vmu500",
        channel="PJSIP/Plivo-00000010", dstchannel="", lastapp="VoiceMail",
        lastdata="500@default,u", duration="35", billsec="30", disposition="ANSWERED",
        did="+919876520026", uniqueid="1726927200.10", linkedid="1726927200.10",
        sequence="12"),
]

OUTBOUND_BROWSER = [
    row(calldate="2026-09-21 12:00:00", src="991012", cnum="991012", dst="09990012345",
        dcontext="from-internal", channel="PJSIP/991012-0000000a",
        dstchannel="PJSIP/Plivo-0000000b", lastapp="Dial",
        lastdata="PJSIP/919990012345@Plivo,300,Tb(func-apply-sipheaders^s^1,(2))",
        duration="40", billsec="33", disposition="ANSWERED",
        outbound_cnum="919876520001", uniqueid="1726900200.20",
        linkedid="1726900200.20", sequence="20",
        recordingfile="out-09990012345-991012-20260921-120000-1726900200.20.wav"),
]

OUTBOUND_ANALOG_BUSY = [
    row(calldate="2026-09-21 12:05:00", src="301", cnum="301", dst="09991111111",
        dcontext="from-matrix", channel="PJSIP/Matrix-0000000c",
        dstchannel="PJSIP/Plivo-0000000d", lastapp="Dial",
        lastdata="PJSIP/919991111111@Plivo,300,T", duration="9", billsec="0",
        disposition="BUSY", uniqueid="1726900500.30", linkedid="1726900500.30",
        sequence="30"),
]

INBOUND_GSM_MISSED = [
    row(calldate="2026-09-21 13:00:00", src="9876500009", cnum="9876500009", dst="s",
        channel="PJSIP/GSM1-0000000e", dstchannel="Local/401@from-queue-0000000f;1",
        lastapp="Dial", duration="25", billsec="0", disposition="NO ANSWER",
        userfield="GSM-9876520005", uniqueid="1726904000.40",
        linkedid="1726904000.40", sequence="40"),
]

INTERNAL = [
    row(calldate="2026-09-21 14:00:00", src="101", cnum="101", dst="102",
        dcontext="from-internal", channel="PJSIP/101-00000020",
        dstchannel="PJSIP/102-00000021", lastapp="Dial", duration="30",
        billsec="25", disposition="ANSWERED", uniqueid="1726907600.50",
        linkedid="1726907600.50", sequence="50"),
]

# inbound to Alice's analog 339 via the Matrix, nobody answers
INBOUND_ANALOG_MISSED = [
    row(calldate="2026-09-26 11:00:00", src="9991100000", cnum="9991100000", dst="s",
        channel="PJSIP/Plivo-00000060", dstchannel="Local/339@from-internal-00000061;1",
        lastapp="Dial", duration="20", disposition="NO ANSWER", did="+919876520001",
        uniqueid="1727000000.60", linkedid="1727000000.60", sequence="60"),
    row(calldate="2026-09-26 11:00:00", src="9991100000", dst="339",
        channel="Local/339@from-internal-00000061;2", dstchannel="PJSIP/Matrix-00000062",
        lastapp="Dial", duration="20", disposition="NO ANSWER",
        uniqueid="1727000000.61", linkedid="1727000000.60", sequence="61"),
]

# click-to-call: analog 339 answered, then the customer via Plivo
CLICK_TO_CALL = [
    row(calldate="2026-09-26 12:00:00", src="139", cnum="139", dst="09990012345",
        dcontext="c2c", channel="Local/339@from-internal-00000070;1",
        dstchannel="Local/09990012345@from-internal-00000071;1", lastapp="Dial",
        duration="75", billsec="62", disposition="ANSWERED", userfield="C2C-41-139",
        uniqueid="1727003600.70", linkedid="1727003600.70", sequence="70"),
    row(calldate="2026-09-26 12:00:05", src="139", cnum="139", dst="09990012345",
        dcontext="from-internal", channel="Local/09990012345@from-internal-00000071;2",
        dstchannel="PJSIP/Plivo-00000072", lastapp="Dial",
        lastdata="PJSIP/919990012345@Plivo,300,T", duration="68", billsec="60",
        disposition="ANSWERED", outbound_cnum="919876520026", userfield="C2C-41-139",
        recordingfile="out-09990012345-139-20260926-120005-1727003605.72.wav",
        uniqueid="1727003605.72", linkedid="1727003600.70", sequence="72"),
]

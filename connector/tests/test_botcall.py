import threading
import unittest

from pbx_connector.botcall import BotCalls
from pbx_connector.config import Config

CID = "123e4567-e89b-42d3-a456-426614174000"


class FakeAMI:
    def __init__(self, reason="4", success=True):
        self.reason, self.success, self.calls = reason, success, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def originate_async(self, **kw):
        self.calls.append(kw)
        return "id1"

    def wait_for(self, pred, timeout):
        return {"Event": "OriginateResponse", "ActionID": "id1", "Reason": self.reason,
                "Response": "Success" if self.success else "Failure"}


def make(ami=None, now=[1000.0], **over):
    over.setdefault("botcall_fixed_number", "15550100123")
    over.setdefault("botcall_cid", "15550100999")
    over.setdefault("botcall_dial_prefix", "0")
    over.setdefault("botcall_allowed_ips", ["192.0.2.50"])
    cfg = Config(ami_user="x", **over)
    posted = []
    a = BotCalls(cfg, ami_factory=lambda: ami or FakeAMI(), token_reader=lambda: "tok",
                    poster=posted.append, clock=lambda: now[0])
    a.started = []
    a._spawn = None
    return a, posted


def call(a, body, ip="192.0.2.50", token="tok"):
    # run the call thread inline so tests are deterministic
    orig = threading.Thread

    class Inline:
        def __init__(self, target, args, daemon):
            self.t, self.a = target, args

        def start(self):
            self.t(*self.a)
    threading.Thread = Inline
    try:
        return a.handle(ip, token, body)
    finally:
        threading.Thread = orig


class TestBotCall(unittest.TestCase):
    def test_fixed_number(self):
        ami = FakeAMI()
        a, posted = make(ami)
        self.assertEqual(call(a, {"call_id": CID}), (200, {"accepted": True}))
        kw = ami.calls[0]
        self.assertEqual(kw["channel"], "PJSIP/015550100123@carrier")
        self.assertEqual(kw["exten"], "out")
        self.assertEqual(kw["variables"]["BOT_OUT_TRUST"], "1")
        self.assertIn("15550100999", kw["callerid"])
        self.assertEqual(posted, [{"call_id": CID, "result": "answered"}])

    def test_cidr_and_rate_limit(self):
        a, _ = make(botcall_allowed_ips=["192.0.2.0/24"], rec_fail_limit=3)
        self.assertEqual(call(a, {"call_id": "x"}, ip="192.0.2.77")[0], 400)  # in range
        self.assertEqual([call(a, {"call_id": CID}, token="bad")[0] for _ in range(3)], [401] * 3)
        self.assertEqual(call(a, {"call_id": CID})[0], 429)  # even with the right token
        self.assertEqual(call(a, {"call_id": "x"}, ip="192.0.2.78")[0], 400)  # other IP unaffected

    def test_refusals(self):
        a, _ = make()
        self.assertEqual(call(a, {"call_id": CID}, ip="1.2.3.4")[0], 403)
        self.assertEqual(call(a, {"call_id": CID}, token="bad")[0], 401)
        self.assertEqual(call(a, {"call_id": "x"})[0], 400)
        self.assertEqual(call(a, {"call_id": CID, "number": "+15550100456"}),
                         (403, {"error": "other_numbers_off"}))
        for bad in ("15550100456", "+0155501004", "+1555010;x", "+1 5550100456", "+123"):
            self.assertEqual(call(a, {"call_id": CID, "number": bad})[1], {"error": "bad_number"}, bad)

    def test_other_number_and_caps(self):
        ami = FakeAMI(reason="5", success=False)
        a, posted = make(ami, botcall_allow_other_numbers=True)
        for _ in range(3):
            self.assertEqual(call(a, {"call_id": CID, "number": "+15550100456"})[0], 200)
        self.assertEqual(ami.calls[0]["channel"], "PJSIP/015550100456@carrier")
        self.assertEqual(ami.calls[0]["variables"]["BOT_OUT_TRUST"], "0")
        self.assertEqual(posted[0]["result"], "busy")
        self.assertEqual(call(a, {"call_id": CID, "number": "+15550100456"}),
                         (429, {"error": "limit", "scope": "number"}))
        call(a, {"call_id": CID}); call(a, {"call_id": CID}); call(a, {"call_id": CID})
        self.assertEqual(call(a, {"call_id": CID})[1]["scope"], "hour")

    def test_busy(self):
        a, _ = make()
        a.busy.acquire()
        self.assertEqual(call(a, {"call_id": CID}), (409, {"error": "busy"}))

    def test_noanswer(self):
        a, posted = make(FakeAMI(reason="3", success=False))
        call(a, {"call_id": CID})
        self.assertEqual(posted[0]["result"], "noanswer")
        self.assertFalse(a.busy.locked())


if __name__ == "__main__":
    unittest.main()

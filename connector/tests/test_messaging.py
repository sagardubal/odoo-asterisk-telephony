import base64
import json
import os
import socket
import tempfile
import threading
import unittest

from pbx_connector import messaging
from pbx_connector.ami import AMI
from pbx_connector.odoo import OdooClient

from .helpers import FakeAGIChannel, FakeOdoo, make_cfg

DIRECTORY = {
    "people": [{"ext": "101", "name": "Wes Sample"}, {"ext": "102", "name": "Xena Sample"},
               {"ext": "103", "name": "Vik Rowe"}],
    "groups": [{"number": "701", "name": "Sales", "members": ["101", "102", "103"]},
               {"number": "702", "name": "Care", "members": ["103"]}],
    "desks": {"101": {}, "102": {}, "103": {}, "117": {"shared": True}},
}


def b64(s):
    return base64.b64encode(s.encode()).decode()


class FakeSender:
    def __init__(self, online):
        self.online_set = set(online)
        self.sent = []

    def online(self, ext):
        return ext in self.online_set

    def send(self, ext, from_uri, text=None):
        self.sent.append((ext, from_uri, text))
        return True


class AgiCase(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp(prefix="pbx-msg-")
        self.cfg = make_cfg(msg_spool_dir=os.path.join(d, "spool"),
                            directory_cache=os.path.join(d, "directory.json"),
                            sip_domain="pbx.test")
        messaging.write_directory_cache(self.cfg, DIRECTORY)

    def _run(self, to, frm, text, online=("101", "102")):
        ch = FakeAGIChannel({"agi_arg_1": to,
                             "agi_arg_2": b64(f'"Wes" <sip:{frm}@pbx.test>'),
                             "agi_arg_3": b64(text)})
        sender = FakeSender(online)
        agi = messaging.__dict__["handle_agi"]
        from pbx_connector.agi import AGI
        result = agi(AGI(ch.stdin, ch.stdout), self.cfg, sender=sender)
        return result, sender, ch.variables()

    def spooled(self):
        d = self.cfg.msg_spool_dir
        if not os.path.isdir(d):
            return []
        out = []
        for name in sorted(os.listdir(d)):
            with open(os.path.join(d, name)) as fh:
                out.append(json.load(fh))
        return out



class TestAgiMessage(AgiCase):
    def test_direct_online_and_offline(self):
        ev, sender, v = self._run("102", "101", "hello")
        self.assertEqual(ev["delivered"], ["102"])
        self.assertEqual(sender.sent, [("102", '"Wes" <sip:101@pbx.test>', None)])
        self.assertEqual(v["DP_MSG_ACTION"], "handled")
        ev, sender, _ = self._run("103", "101", "are you there")
        self.assertEqual((ev["delivered"], ev["undelivered"]), ([], ["103"]))
        self.assertEqual(sender.sent, [])
        self.assertEqual([e["to"] for e in self.spooled()], ["102", "103"])
        self.assertEqual(self.spooled()[0]["from"], "101")

    def test_group_fan_out(self):
        ev, sender, _ = self._run("701", "101", "stock update")
        self.assertEqual(ev["kind"], "group")
        self.assertEqual(ev["delivered"], ["102"])
        self.assertEqual(ev["undelivered"], ["103"])
        self.assertEqual(sender.sent, [("102", '"Sales" <sip:701@pbx.test>',
                                        "[Sales] Wes Sample: stock update")])

    def test_group_non_member_gets_auto_reply(self):
        ev, sender, v = self._run("702", "101", "let me in")
        self.assertTrue(ev["rejected"])
        self.assertEqual(sender.sent[0][0], "101")
        self.assertIn("not a member of chat group 702", sender.sent[0][2])
        self.assertEqual(v["DP_MSG_ACTION"], "rejected")

    def test_unknown_numbers(self):
        ev, sender, _ = self._run("555", "101", "hi")
        self.assertTrue(ev["rejected"])
        self.assertIn("cannot receive text", sender.sent[0][2])
        res, sender, v = self._run("102", "999", "spoof")
        self.assertEqual(res, "dropped")
        self.assertEqual(sender.sent, [])
        self.assertEqual(len(self.spooled()), 1)  # only the 555 rejection

    def test_text_cleaned_and_capped(self):
        ev, _, _ = self._run("102", "101", "a\x07b" + "x" * 5000)
        self.assertEqual(ev["text"][:3], "abx")
        self.assertEqual(len(ev["text"]), 2000)

    def test_no_directory_cache_falls_back_to_dialplan(self):
        os.unlink(self.cfg.directory_cache)
        res, sender, v = self._run("102", "101", "hi")
        self.assertEqual(res, "fallback")
        self.assertEqual(v["DP_MSG_ACTION"], "")
        self.assertEqual(sender.sent, [])


class FakeAMIServer:
    """Speaks just enough AMI: Login, PJSIPShowContacts, MessageSend."""

    def __init__(self, contacts):
        self.contacts = contacts
        self.actions = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._client, args=(conn,), daemon=True).start()

    def _client(self, conn):
        conn.sendall(b"Asterisk Call Manager/9.0.0\r\n")
        buf = b""
        while True:
            data = conn.recv(4096)
            if not data:
                return
            buf += data
            while b"\r\n\r\n" in buf:
                raw, buf = buf.split(b"\r\n\r\n", 1)
                msg = dict(l.split(": ", 1) for l in raw.decode().split("\r\n") if ": " in l)
                self.actions.append(msg)
                aid = msg.get("ActionID", "")
                name = msg.get("Action")
                out = []
                if name == "Login":
                    ok = msg.get("Secret") == "s3"
                    out.append(f"Response: {'Success' if ok else 'Error'}\r\nActionID: {aid}\r\n")
                elif name == "PJSIPShowContacts":
                    out.append(f"Response: Success\r\nActionID: {aid}\r\nEventList: start\r\n")
                    out.append("Event: PeerStatus\r\nPeer: PJSIP/999\r\n")  # unrelated noise
                    for ep, st in self.contacts:
                        out.append(f"Event: ContactList\r\nActionID: {aid}\r\nEndpoint: {ep}\r\n"
                                   f"Aor: {ep}\r\nStatus: {st}\r\n")
                    out.append(f"Event: ContactListComplete\r\nActionID: {aid}\r\n"
                               "EventList: Complete\r\n")
                elif name == "MessageSend":
                    out.append(f"Response: Success\r\nActionID: {aid}\r\nMessage: Message successfully sent\r\n")
                elif name == "Logoff":
                    conn.close()
                    return
                for o in out:
                    conn.sendall(o.encode() + b"\r\n")

    def close(self):
        self.sock.close()


class TestAMIAndMessenger(unittest.TestCase):
    def setUp(self):
        self.ami_srv = FakeAMIServer([("101", "Reachable"), ("102", "Unreachable"),
                                      ("141", "NonQualified")])
        self.odoo = FakeOdoo()
        d = tempfile.mkdtemp(prefix="pbx-m-")
        self.cfg = make_cfg(base_url=self.odoo.url, ami_port=self.ami_srv.port, ami_user="u",
                            ami_secret="s3", msg_spool_dir=os.path.join(d, "spool"),
                            sip_domain="pbx.test")

    def tearDown(self):
        self.ami_srv.close()
        self.odoo.close()

    def test_ami_client(self):
        with AMI("127.0.0.1", self.ami_srv.port, "u", "s3") as ami:
            self.assertEqual(ami.online_endpoints(), {"101", "141"})
            ami.message_send("101", '"Sales" <sip:701@pbx.test>', "Hi\nnamaste ✓")
        sent = next(a for a in self.ami_srv.actions if a.get("Action") == "MessageSend")
        self.assertEqual(sent["To"], "pjsip:101")
        self.assertEqual(base64.b64decode(sent["Base64Body"]).decode(), "Hi\nnamaste ✓")
        with self.assertRaises(Exception):
            AMI("127.0.0.1", self.ami_srv.port, "u", "wrong").connect()

    def test_deliver_outbox(self):
        self.odoo.responses = [
            (200, {"ok": True, "messages": [
                {"id": 1, "to": "101", "from": "102", "from_name": "Tina", "text": "Tina: hi"},
                {"id": 2, "to": "102", "from": "701", "from_name": "Sales", "text": "[Sales] x"}]}, 0),
            (200, {"ok": True, "acked": 2}, 0),
        ]
        m = messaging.Messenger(self.cfg, OdooClient(self.cfg))
        self.assertEqual(m.deliver_outbox(), (1, 1))
        ack = self.odoo.requests[-1]["json"]["results"]
        self.assertEqual(ack[0], {"id": 1, "result": "sent"})
        self.assertEqual(ack[1]["result"], "offline")
        send = [a for a in self.ami_srv.actions if a.get("Action") == "MessageSend"]
        self.assertEqual(len(send), 1)
        self.assertEqual(send[0]["From"], '"Tina" <sip:102@pbx.test>')

    def test_ami_down_acks_nothing(self):
        self.cfg.ami_port = 9
        self.odoo.responses = [(200, {"messages": [{"id": 1, "to": "101", "text": "x"}]}, 0)]
        m = messaging.Messenger(self.cfg, OdooClient(self.cfg))
        self.assertEqual(m.deliver_outbox(), (0, 0))
        self.assertEqual(len(self.odoo.requests), 1)  # no ack: stays queued in Odoo

    def test_post_spool(self):
        messaging.spool_event(self.cfg, {"uid": "a", "from": "101", "to": "102", "text": "x"})
        messaging.spool_event(self.cfg, {"uid": "b", "from": "101", "to": "102", "text": "y"})
        clock = [100.0]
        m = messaging.Messenger(self.cfg, OdooClient(self.cfg), now=lambda: clock[0])
        self.odoo.responses = [(503, {}, 0)]
        self.assertEqual(m.post_spool(), 0)
        self.assertEqual(m.post_spool(), 0)  # backing off, no request
        self.assertEqual(len(self.odoo.requests), 1)
        clock[0] += 5
        self.odoo.responses = [(400, {"ok": False}, 0), (200, {"ok": True}, 0)]
        self.assertEqual(m.post_spool(), 1)
        self.assertEqual(os.listdir(self.cfg.msg_spool_dir), [])
        self.assertEqual(len(os.listdir(m.dead)), 1)


class TestSharedDeskStoreLess(AgiCase):
    def test_to_shared_desk(self):
        res, sender, v = self._run("117", "101", "private note", online=("117",))
        self.assertEqual(res, "shared_desk_delivered")
        self.assertEqual(sender.sent, [("117", '"Wes" <sip:101@pbx.test>', None)])
        self.assertEqual(self.spooled(), [])  # never goes to Odoo
        res, sender, _ = self._run("117", "101", "private note", online=())
        self.assertEqual(res, "shared_desk_offline")
        self.assertEqual(sender.sent[0][0], "101")
        self.assertIn("not online", sender.sent[0][2])
        self.assertEqual(self.spooled(), [])

    def test_from_shared_desk(self):
        res, sender, _ = self._run("102", "117", "from the desk", online=("102",))
        self.assertEqual(res, "shared_desk_delivered")
        self.assertEqual(self.spooled(), [])


class TestAMIHeaderInjection(unittest.TestCase):
    """CR or LF in a header value must never reach the socket."""

    class Sock:
        sent = []

        def sendall(self, data):
            self.sent.append(data)

    def _ami(self):
        ami = AMI("127.0.0.1", 5038, "u", "s")
        ami.sock = self.Sock()
        ami.sock.sent = []
        return ami

    def test_action_refuses_crlf(self):
        from pbx_connector.ami import AMIError
        ami = self._ami()
        with self.assertRaises(AMIError):
            ami.action("MessageSend", To="pjsip:101", From="a\r\nAction: Command\r\nCommand: x")
        with self.assertRaises(AMIError):
            ami.action("Ping\nAction: Logoff")
        self.assertEqual(ami.sock.sent, [])

    def test_originate_refuses_crlf(self):
        from pbx_connector.ami import AMIError
        ami = self._ami()
        with self.assertRaises(AMIError):
            ami.originate_async("Local/1@x", "c2c", "s", "Name\nAction: Command", 1000, {"A": "b"})
        with self.assertRaises(AMIError):
            ami.originate_async("Local/1@x", "c2c", "s", "n", 1000, {"A": "b\r\nX: y"})
        self.assertEqual(ami.sock.sent, [])

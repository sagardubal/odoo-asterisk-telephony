# Copyright 2026 Sagar Dubal
# License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
"""Minimal Asterisk Manager Interface client (stdlib sockets).

Used for two actions only:
  PJSIPShowContacts  which desk endpoints have a registered contact
  MessageSend        send a SIP MESSAGE to pjsip:<ext> (Base64Body)
  Originate          click-to-call (desk device first, then the customer)

AMI user (manager_custom.conf): read = system,reporting,call,user ;
write = system,message,originate ; permit 127.0.0.1 only.
"""

import base64
import itertools
import uuid
import socket

OFFLINE_STATUSES = {"unreachable", "removed", "unavailable"}


class AMIError(Exception):
    pass


class AMI:
    def __init__(self, host, port, username, secret, timeout=5.0):
        self.host, self.port = host, int(port)
        self.username, self.secret = username, secret
        self.timeout = timeout
        self.sock = None
        self.buf = b""
        self._ids = itertools.count(1)
        # unique per session: every session sees every OriginateResponse, so two
        # click-to-calls at once must not both wait for "pbx-2" (05-11 bug)
        self._tag = uuid.uuid4().hex[:8]

    # -- low level ------------------------------------------------------
    def connect(self):
        try:
            self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        except OSError as e:
            raise AMIError(f"connect: {type(e).__name__}") from None
        self._readline()  # banner "Asterisk Call Manager/x.y"
        resp, _ = self.action("Login", Username=self.username, Secret=self.secret)
        if resp.get("Response") != "Success":
            self.close()
            raise AMIError("login refused")
        return self

    def close(self):
        if self.sock:
            try:
                self.sock.sendall(b"Action: Logoff\r\n\r\n")
            except OSError:
                pass
            self.sock.close()
            self.sock = None

    def __enter__(self):
        return self.connect()

    def __exit__(self, *exc):
        self.close()

    def _readline(self):
        while b"\r\n" not in self.buf:
            self._recv()
        line, self.buf = self.buf.split(b"\r\n", 1)
        return line.decode("utf-8", "replace")

    def _recv(self):
        try:
            chunk = self.sock.recv(65536)
        except OSError as e:
            raise AMIError(f"recv: {type(e).__name__}") from None
        if not chunk:
            raise AMIError("connection closed")
        self.buf += chunk

    def _read_message(self):
        while b"\r\n\r\n" not in self.buf:
            self._recv()
        raw, self.buf = self.buf.split(b"\r\n\r\n", 1)
        msg = {}
        for line in raw.decode("utf-8", "replace").split("\r\n"):
            key, sep, value = line.partition(":")
            if sep:
                msg[key.strip()] = value.strip()
        return msg

    @staticmethod
    def _header(key, value):
        """One header line; CR or LF in a value would smuggle in a second header or action."""
        text = f"{key}: {value}"
        if "\r" in text or "\n" in text:
            raise AMIError(f"CR or LF in AMI header {str(key)[:30]!r}")
        return text

    def action(self, name, **fields):
        """Send an action; return (response, [events of its event list])."""
        action_id = f"pbx-{self._tag}-{next(self._ids)}"
        lines = [self._header("Action", name), f"ActionID: {action_id}"]
        lines += [self._header(k, v) for k, v in fields.items()]
        try:
            self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        except OSError as e:
            raise AMIError(f"send: {type(e).__name__}") from None
        response, events = None, []
        while True:
            msg = self._read_message()
            if msg.get("ActionID") != action_id:
                continue  # unrelated event
            if response is None and "Response" in msg:
                response = msg
                if msg.get("EventList") != "start":
                    return response, events
                continue
            if "Event" in msg:
                if msg.get("EventList") == "Complete" or msg["Event"].endswith("Complete"):
                    return response or {}, events
                events.append(msg)

    # -- high level -----------------------------------------------------
    def online_endpoints(self):
        """Set of PJSIP endpoint names with at least one usable contact."""
        resp, events = self.action("PJSIPShowContacts")
        if resp.get("Response") not in ("Success", None):
            # "No Contacts found" is an Error response with no events
            if "no contacts" in (resp.get("Message") or "").lower():
                return set()
            raise AMIError(resp.get("Message") or "PJSIPShowContacts failed")
        online = set()
        for ev in events:
            status = (ev.get("Status") or "").lower()
            endpoint = ev.get("Endpoint") or (ev.get("Aor") or "").split("/")[0]
            if endpoint and status not in OFFLINE_STATUSES:
                online.add(endpoint)
        return online

    def message_send(self, to_ext, from_uri, text):
        resp, _ = self.action(
            "MessageSend",
            To=f"pjsip:{to_ext}",
            From=from_uri,
            Base64Body=base64.b64encode(text.encode("utf-8")).decode(),
        )
        if resp.get("Response") != "Success":
            raise AMIError(resp.get("Message") or "MessageSend failed")
        return True

    def wait_for(self, predicate, timeout):
        """Next message matching predicate(msg), or None after timeout s."""
        import time

        deadline = time.monotonic() + timeout
        old = self.sock.gettimeout()
        try:
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                self.sock.settimeout(left)
                try:
                    msg = self._read_message()
                except AMIError:
                    if time.monotonic() >= deadline:
                        return None
                    raise
                if predicate(msg):
                    return msg
        finally:
            self.sock.settimeout(old)

    def originate_async(self, channel, context, exten, callerid, timeout_ms, variables):
        """Queue an Originate; returns its ActionID (OriginateResponse carries it)."""
        action_id = f"pbx-{self._tag}-{next(self._ids)}"
        fields = {
            "Channel": channel, "Context": context, "Exten": exten, "Priority": "1",
            "CallerID": callerid, "Timeout": str(timeout_ms), "Async": "true",
            "Variable": ",".join(f"{k}={v}" for k, v in variables.items()),
        }
        lines = ["Action: Originate", f"ActionID: {action_id}"] + [self._header(k, v) for k, v in fields.items()]
        try:
            self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        except OSError as e:
            raise AMIError(f"send: {type(e).__name__}") from None
        resp = self.wait_for(lambda m: m.get("ActionID") == action_id and "Response" in m, 10)
        if not resp or resp.get("Response") != "Success":
            raise AMIError((resp or {}).get("Message") or "Originate refused")
        return action_id

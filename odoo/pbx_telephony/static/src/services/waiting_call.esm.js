/*
    Copyright 2026 Sagar Dubal
    License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).

    Call waiting for the Odoo phone: a second call arriving while I am on a
    call is held here instead of being rejected at once. The agent service
    shows a pop-up (Decline / End current & answer) and plays a soft beep.

    Rules (the SIP session of the current call is never touched here):
      - at most ONE waiting call; a third call is rejected at once (486)
      - Decline        -> 486 Busy Here
      - nothing within ringMs (25 s) -> 486, "missed call" note
      - the caller hangs up -> forgotten, "missed call" note
      - take()         -> hands the waiting session over (End current &
                          answer, or the current call ended by itself)
    Pure logic with injected side effects so it can be unit tested.
*/
import {toRaw} from "@odoo/owl";

export const WAIT_RING_MS = 25000;
export const WAIT_BEEP_EVERY_MS = 5000;

export class WaitingCall {
    /**
     * @param {Object} io
     * @param {Function} io.reject      (session) => void, sends 486
     * @param {Function} io.beep        () => void, one soft beep
     * @param {Function} io.stopBeep    () => void
     * @param {Function} io.missed      (number, name) => void, user note
     * @param {Function} [io.changed]   () => void, state changed (UI)
     * @param {Object}   [io.timers]    {setTimeout, clearTimeout, setInterval, clearInterval}
     * @param {Number}   [io.ringMs]
     */
    constructor(io) {
        this.io = io;
        this.timers = io.timers || window;
        this.ringMs = io.ringMs || WAIT_RING_MS;
        this.session = null;
        this.number = "";
        this.name = "";
        this.since = null;
        this._timeout = null;
        this._beeper = null;
    }
    get active() {
        return Boolean(this.session);
    }
    /**
     * A new INVITE while on a call.
     * @returns {"waiting"|"rejected"}
     */
    offer(session, number) {
        if (this.session) {
            this._safeReject(session);
            this.io.missed(number, "");
            return "rejected";
        }
        this.session = session;
        this.number = number || "";
        this.name = "";
        this.since = Date.now();
        this._timeout = this.timers.setTimeout(() => this.expire(), this.ringMs);
        this.io.beep();
        this._beeper = this.timers.setInterval(() => this.io.beep(), WAIT_BEEP_EVERY_MS);
        this._changed();
        return "waiting";
    }
    setName(session, name) {
        if (toRaw(this.session) === toRaw(session)) {
            this.name = name || "";
            this._changed();
        }
    }
    /** Decline: 486 Busy Here. */
    decline() {
        const session = this._clear();
        if (session) {
            this._safeReject(session);
        }
        return session;
    }
    /** Nobody chose within the ring time. */
    expire() {
        const {number, name} = this;
        const session = this.decline();
        if (session) {
            this.io.missed(number, name);
        }
        return session;
    }
    /** The waiting caller hung up (SIP CANCEL). */
    cancelled(session) {
        if (toRaw(session) !== toRaw(this.session)) {
            return false;
        }
        const {number, name} = this;
        this._clear();
        this.io.missed(number, name);
        return true;
    }
    /** Hand the waiting session over to be answered. */
    take() {
        return this._clear();
    }
    _clear() {
        const session = this.session;
        if (this._timeout) {
            this.timers.clearTimeout(this._timeout);
        }
        if (this._beeper) {
            this.timers.clearInterval(this._beeper);
        }
        this._timeout = this._beeper = null;
        if (session) {
            this.io.stopBeep();
        }
        this.session = null;
        this.number = "";
        this.name = "";
        this.since = null;
        this._changed();
        return session;
    }
    _safeReject(session) {
        try {
            this.io.reject(session);
        } catch (error) {
            // already cancelled by the caller: nothing to reject
            console.debug("pbx_telephony: waiting call reject", error && error.name);
        }
    }
    _changed() {
        if (this.io.changed) {
            this.io.changed();
        }
    }
}

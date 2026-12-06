/* global SIP */
/*
    Copyright 2025 Dixmit
    License AGPL-3.0 or later (https://www.gnu.org/licenses/agpl).
    This service will contain all the logic necessary for the integration
    with the SIP.
*/
import {WaitingCall} from "./waiting_call.esm";
import {redialTarget} from "../utils/utils.esm";
import {_t} from "@web/core/l10n/translation";
import {loadBundle} from "@web/core/assets";
import {reactive, toRaw} from "@odoo/owl";
import {registry} from "@web/core/registry";

export class VoipAgent {
    constructor(env, services) {
        this.toneAudio = new window.Audio();
        this.callAudio = new window.Audio();
        // Local change: soft call-waiting beep (its own element: never the call tone)
        this.beepAudio = new window.Audio();
        this.voip = services.voip_oca;
        this.voip.waitingCall = false;
        this._answerWaiting = false;
        this.waitingCall = new WaitingCall({
            reject: (session) => session.reject({statusCode: 486}),
            beep: () => this._playBeep(),
            stopBeep: () => this.beepAudio.pause(),
            missed: (number, name) => this._notifyMissedWhileBusy(number, name),
            changed: () => this._syncWaiting(),
        });
        this.multiTab = services.multi_tab;
        this.orm = services.orm;
        this.notification = services.notification;
        this.session = false;
        this.isMuted = false;
        this.isHolded = false;
        this.store = services["mail.store"];
        this.connectAgent();
        return reactive(this);
    }
    get hasRtcSupport() {
        return Boolean(
            navigator.mediaDevices &&
                navigator.mediaDevices.getUserMedia &&
                window.MediaStream
        );
    }
    get agentConfig() {
        return {
            authorizationPassword: this.voip.pbx_password,
            authorizationUsername: this.voip.pbx_username,
            delegate: {
                onCallHangup: () => {
                    this.voip.inCall = false;
                },
                onInvite: this.onInvite.bind(this),
                onDisconnect: this._onDisconnect.bind(this),
            },
            logBuiltinEnabled: odoo.debug !== "",
            logLevel: odoo.debug === "" ? "error" : "debug",
            transportOptions: {
                server: this.voip.pbx_ws,
            },
            uri: SIP.UserAgent.makeURI(
                `sip:${this.voip.pbx_username}@${this.voip.pbx_domain}`
            ),
            userAgentString: `OCA SIP.js/${window.SIP.version}`,
            // Local change: office LAN only, no STUN needed; do not wait 5 s for ICE gathering on every call
            sessionDescriptionHandlerFactoryOptions: {
                iceGatheringTimeout: 500,
                peerConnectionConfiguration: {iceServers: []},
            },
        };
    }
    async connectAgent() {
        if (this.voip.mode !== "prod") {
            console.info("Voip agent is not available in non-production mode");
            return;
        }
        this.voip.status = "connecting";
        if (!this.hasRtcSupport) {
            console.info("Voip agent is not available in this browser");
            return;
        }
        if (!this.voip.pbx_ws || !this.voip.pbx_username || !this.voip.pbx_password) {
            console.info("Some PBX information is missing. Check your configuration");
            return;
        }
        /*
            We want to avoid errors on the navigator.
            We will only load the libraries if needed
        */
        if (this.voip.pbx && this.voip.pbx.lib_ok === false) {
            // Local change: the server says static/lib/sip.js is not deployed
            this._notifyLibraryMissing();
            return;
        }
        try {
            await loadBundle("pbx_telephony.agent_assets");
            if (typeof window.SIP === "undefined") {
                throw new Error("SIP is not defined");
            }
        } catch (error) {
            if (typeof window.SIP === "undefined") {
                this._notifyLibraryMissing();
                return;
            }
            console.error(error);
            this.notification.add(
                _t("Failed to load the SIP.js library:\n\n%(error)s", {
                    error: error.message,
                })
            );
            return;
        }
        try {
            this.agent = new SIP.UserAgent(this.agentConfig);
            await this.agent.start();
            this.registerer = new SIP.Registerer(this.agent);
            this.registerer.stateChange.addListener(
                this._onRegistererStateChange.bind(this)
            );
            this.registerer.register({
                requestDelegate: {
                    onReject: this._onRegistererRejected.bind(this),
                },
            });
            this.voip.status = "connected";
        } catch (error) {
            console.error(error);
            this.voip.status = "disconnected";
            this.notification.add(
                _t(
                    "An error occurred during the instantiation of the User Agent:\n\n%(error)s",
                    {
                        error: error.message,
                    }
                )
            );
            return;
        }
    }
    async reconnectAgent(attempt = 0) {
        // TODO: Show the failure in the widget somehow....
        if (attempt >= 5) {
            this.notification.add(
                _t("Failed to reconnect the User Agent. Please reload the page.")
            );
            this.voip.status = "disconnected";
            return;
        }
        if (this.reconnectingAgent) {
            return;
        }
        this.reconnectingAgent = true;
        try {
            await this.agent.reconnect();
            this.registerer.register();

            this.voip.status = "connected";
        } catch {
            // Reconnect immediately if the connection fails, then 5 seconds, then 25, 125, 625
            setTimeout(() => this.reconnectAgent(attempt + 1), 5 ** attempt * 1000);
        } finally {
            this.reconnectingAgent = false;
        }
    }
    playTone(tone) {
        this.toneAudio.currentTime = 0;
        this.toneAudio.loop = true;
        // Local change: the incoming call tone is a loud recording; play it a little
        // softer (still clearly audible). Dial and ringback tones are
        // synthesized at a sensible level and play at full volume.
        this.toneAudio.volume = tone === "calltone" ? 0.6 : 1.0;
        this.toneAudio.src = this.voip.tones[tone];
        this._play(this.toneAudio);
    }
    /* Local change: play() rejects when a pause() interrupts it (hang-up) or autoplay is
       blocked; that rejection has no stack and crashes Odoo's error dialog */
    _play(audio) {
        const promise = audio.play();
        if (promise) {
            promise.catch((error) => console.debug("pbx_telephony: audio", error.name));
        }
    }
    stopTone() {
        this.toneAudio.pause();
    }
    /* On call actions */
    async onInvite(session) {
        if (this.session) {
            // Local change: call waiting. voip_oca logged a new call, played the
            // full-volume call tone over the conversation and replaced
            // this.session with the new one (Hang up / Mute then acted on the
            // wrong call). Now the new call waits beside the current one
            // (WaitingCall) until the user declines it, takes it, or 25 s pass.
            this._offerWaiting(session);
            return;
        }
        await this._takeIncoming(session);
    }
    /* Local change: the incoming-call path of voip_oca, also used for a waiting call
       that is taken over (answer = true: End current & answer). */
    async _takeIncoming(session, {answer = false} = {}) {
        await this.createCall({
            phone_number: session.remoteIdentity.uri.user,
            type_call: "incoming",
            state: "calling",
        });
        this.voip.inCall = true;
        this.voip.isOpened = true;
        this.voip.isFolded = false;
        session.stateChange.addListener((state) =>
            this._onSessionStateChange(state, session)
        );
        /* TODO: Modify the VOIP Widget */
        if (!answer && this.multiTab.isOnMainTab()) {
            // We will only play the calltone if we are on the main tab
            this.playTone("calltone");
            // TODO; Maybe we could send a notification???
        }
        session.delegate = {
            onBye: this._onHanghup.bind(this),
            onCancel: this._onCancelInvitation.bind(this),
        };
        this.session = session;
        this.isMuted = false;
        this.isHolded = false;
        if (answer) {
            await this.accept();
        }
    }
    _offerWaiting(session) {
        const number = session.remoteIdentity.uri.user || "";
        if (this.waitingCall.offer(session, number) !== "waiting") {
            return;
        }
        session.delegate = {
            onCancel: () => this.waitingCall.cancelled(session),
        };
        this.orm.silent
            .call("voip.call", "pbx_caller_name", [number])
            .then((res) => this.waitingCall.setName(session, res && res.name))
            .catch(() => null);
    }
    /* Pop-up buttons */
    declineWaiting() {
        this.waitingCall.decline();
    }
    async answerWaiting() {
        if (!this.waitingCall.active) {
            return;
        }
        // hang up the current call; _afterCallEnded answers the waiting one
        this._answerWaiting = true;
        await this.hangup();
    }
    async _afterCallEnded() {
        const answer = this._answerWaiting;
        this._answerWaiting = false;
        if (!this.waitingCall.active || this.session) {
            return;
        }
        // the current call is over: the waiting call becomes THE call
        // (answered at once after "End current & answer", else it rings)
        await this._takeIncoming(this.waitingCall.take(), {answer});
    }
    _syncWaiting() {
        const w = this.waitingCall;
        this.voip.waitingCall = w.active ? {number: w.number, name: w.name, since: w.since} : false;
    }
    _playBeep() {
        if (!this.multiTab.isOnMainTab()) {
            return;
        }
        this.beepAudio.currentTime = 0;
        this.beepAudio.loop = false;
        this.beepAudio.volume = 0.5;
        this.beepAudio.src =
            (this.voip.tones && this.voip.tones.waitbeep) ||
            "/pbx_telephony/static/audio/waitbeep.mp3";
        this._play(this.beepAudio);
    }
    _notifyMissedWhileBusy(number, name) {
        this.notification.add(
            _t("Missed call from %(number)s (you were on a call)", {
                number: name ? `${name} (${number})` : number || _t("unknown"),
            }),
            {type: "warning", sticky: false}
        );
    }
    _onDisconnect(error) {
        if (!error) {
            return;
        }
        console.error(error);
        this.notification.add(
            _t("An error occurred during the connection:\n\n%(error)s", {
                error: error.message,
            })
        );

        this.voip.status = "connecting";
        this.reconnectAgent();
    }
    _onSessionStateChange(newState, session) {
        // toRaw: this service is reactive, so this.session is a proxy of the
        // session object; comparing it with the raw one is always "different"
        // (that skipped setCallAudio: no incoming audio)
        if (session && this.session && toRaw(session) !== toRaw(this.session)) {
            // Local change: a late event of a call that is already over (e.g. the
            // previous call while a waiting call rings) must not stop its tone
            return;
        }
        switch (newState) {
            case SIP.SessionState.Initial:
            case SIP.SessionState.Terminating:
            case SIP.SessionState.Establishing:
                break;
            case SIP.SessionState.Terminated:
                // We need to stop the tone if it was not established
                this.stopTone();
                break;
            case SIP.SessionState.Established:
                this.stopTone();
                this.setCallAudio();
                this.session.sessionDescriptionHandler.remoteMediaStream.onaddtrack =
                    this.setCallAudio.bind(this);
                break;
            default:
                throw new Error(`Unknown session state: "${newState}".`);
        }
    }
    setCallAudio() {
        /* We need to set the call audio of the session */
        const stream = new MediaStream();
        for (const receiver of this.session.sessionDescriptionHandler.peerConnection.getReceivers()) {
            if (receiver.track) {
                stream.addTrack(receiver.track);
            }
        }
        this.callAudio.srcObject = stream;
        this._play(this.callAudio);
    }
    updateCallAudio() {
        if (this.session?.sessionDescriptionHandler) {
            // Local change: voip_oca passed isHolded here, so Mute (not held) also
            // silenced what I hear; receive whenever the call is not on hold
            this.session.sessionDescriptionHandler.enableReceiverTracks(!this.isHolded);
            this.session.sessionDescriptionHandler.enableSenderTracks(
                !this.isHolded && !this.isMuted
            );
        }
    }
    async createCall(options) {
        const call = await this.orm.call("voip.call", "create_call", [
            {
                pbx_id: this.voip.pbx_id,
                ...options,
            },
        ]);

        this.voip.call = this.store.Call.insert(call);
        if (call.partner) {
            this.voip.partner = this.store.Persona.insert({...call.partner});
        }
    }
    /* Local change: never touch SIP before the library and the agent are ready */
    get sipReady() {
        return typeof window.SIP !== "undefined" && Boolean(this.agent);
    }
    _notifyLibraryMissing() {
        this.libraryMissing = true;
        this.voip.status = "disconnected";
        this.notification.add(
            _t("Phone library missing (static/lib/sip.js) — contact admin."),
            {type: "danger", sticky: true}
        );
    }
    async clickToCall(phone_number) {
        const res = await this.orm.call("res.users", "pbx_click_to_call", [
            phone_number,
        ]);
        this.notification.add(res.message, {type: res.ok ? "info" : "danger"});
        return res;
    }
    /* Added in this module: Redial = call the number of my last outgoing call */
    async redial() {
        let res = false;
        try {
            res = await this.orm.call("voip.call", "pbx_redial_number", []);
        } catch {
            res = false;
        }
        const number = redialTarget(res);
        if (!number) {
            this.notification.add(_t("No outgoing call to redial yet."), {type: "warning"});
            return "";
        }
        await this.call({number});
        return number;
    }
    async call({number, partner}) {
        this.voip.isOpened = true;
        this.voip.isFolded = false;
        var phone_number = number;
        if (!number && partner) {
            phone_number = partner.mobileNumber || partner.landlineNumber;
        }
        if (this.voip.pbx && this.voip.pbx.call_using === "desk") {
            // Local change: ring my desk phone first, then the customer (PBX side)
            return this.clickToCall(phone_number);
        }
        if (this.voip.mode === "prod" && !this.sipReady) {
            if (typeof window.SIP === "undefined") {
                this._notifyLibraryMissing();
            } else {
                this.notification.add(
                    _t("The phone is not connected yet. Try again in a moment."),
                    {type: "warning"}
                );
            }
            return;
        }
        this.playTone("dialtone");
        await this.createCall({
            partner_id: partner && partner.id,
            phone_number: phone_number,
            type_call: "outgoing",
            state: "calling",
        });
        this.voip.inCall = true;
        if (this.voip.mode === "prod") {
            const destination_number = SIP.UserAgent.makeURI(
                `sip:${phone_number.replace(/\D/g, "")}@${this.voip.pbx_domain}`
            );
            const inviter = new SIP.Inviter(this.agent, destination_number);
            this.session = inviter;
            this.session.delegate = {
                onBye: this._onHanghup.bind(this),
            };
            this.isMuted = false;
            this.isHolded = false;
            this.session.stateChange.addListener((state) =>
                this._onSessionStateChange(state, inviter)
            );
            this.session
                .invite({
                    requestDelegate: {
                        onAccept: this._onInviteAccepted.bind(this),
                        onProgress: () => this.playTone("ringbacktone"),
                        onReject: this._onInviteRejected.bind(this),
                    },
                })
                .catch((error) => {
                    // This might happen, for example, if we close the call too early.
                    this.notification.add(
                        _t("Failed to establish the call:\n\n%(error)s", {
                            error: error.message,
                        })
                    );
                });
        }
    }
    transfer(number) {
        if (this.voip.mode !== "prod" || !this.sipReady) {
            this._onHanghup();
            return;
        }
        this.session.refer(
            SIP.UserAgent.makeURI(`sip:${number}@${this.voip.pbx_domain}`),
            {
                requestDelegate: {
                    onAccept: this._onTransferAccepted.bind(this),
                },
            }
        );
    }
    _onTransferAccepted() {
        this.session.bye();
        this._onHanghup();
    }
    _onInviteAccepted() {
        if (!this.session) {
            return;
        }
        this.stopTone();
        this.voip.acceptCall();
    }
    async _onInviteRejected(response) {
        if (!this.session) {
            return;
        }
        this.stopTone();
        this.notification.add(
            _t("Call rejected. Reason:\n\n%(reason)s", {
                reason: response.message.reasonPhrase,
            })
        );
        this.session = null;
        // Local change: finish logging the ended call before a waiting call takes over
        await this.voip.rejectCall();
        await this._afterCallEnded();
    }
    async _onCancelInvitation() {
        this.stopTone();
        this.session = null;
        await this.voip.rejectCall();
        await this._afterCallEnded();
    }
    async _onHanghup() {
        this.stopTone();
        this.callAudio.srcObject = null;
        this.callAudio.pause();
        const call = this.voip.call;
        this.voip.inCall = false;
        this.session = false;
        if (call) {
            call.update(await this.orm.call("voip.call", "terminate_call", [[call.id]]));
        }
        await this._afterCallEnded();
    }
    async hangup() {
        if (this.session) {
            switch (this.session.state) {
                case SIP.SessionState.Initial:
                    if (this.voip.call.typeCall === "outgoing") {
                        this.session.cancel();
                    } else {
                        this.session.reject();
                    }
                    break;
                case SIP.SessionState.Establishing:
                    this.session.cancel();
                    break;
                case SIP.SessionState.Established:
                    this.session.bye();
                    break;
            }
        }
        this._onHanghup();
    }
    async mute() {
        this.isMuted = !this.isMuted;
        this.updateCallAudio();
    }
    async hold() {
        this.isHolded = !this.isHolded;
        try {
            await this.session.invite({
                requestDelegate: {
                    onReject() {
                        this.isHolded = !this.isHolded;
                    },
                },
                sessionDescriptionHandlerOptions: {hold: this.isHolded},
            });
        } catch (error) {
            console.error(error);
            this.notification.add(
                _t("Failed to put the call on hold/unhold:\n\n%(error)s", {
                    error: error.message.reasonPhrase,
                })
            );
        }
        this.updateCallAudio();
    }
    async accept() {
        if (this.session) {
            this.session.accept();
        }
        this.voip.acceptCall();
    }
    /* Registerer functions */
    async _onRegistererRejected(response) {
        this.notification.add(
            _t(
                "An error occurred during the registration of the User Agent:\n\n%(error)s",
                {
                    error: response.message.reasonPhrase,
                }
            )
        );
    }
    _onRegistererStateChange(state) {
        this.registererState = state;
    }
}

export const voipAgentOCAService = {
    dependencies: ["voip_oca", "multi_tab", "notification", "orm", "mail.store"],
    async start() {
        return new VoipAgent(...arguments);
    },
};

registry.category("services").add("voip_agent_oca", voipAgentOCAService);

const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const test = require('node:test');

const {
    ConnectionCloseClassifier,
    decisionFromConnectionUpdate,
} = require('../build/connection_close');

// Minimal offline double for the Baileys socket: mirrors the index.ts wiring
// (sock.ev.on('connection.update', ...) -> decisionFromConnectionUpdate) with
// no network, no QR, no live account. Emits deterministic close events.
class FakeSocket {
    constructor(ctx = {}) {
        this.ev = new EventEmitter();
        this.classifier = new ConnectionCloseClassifier();
        this.ctx = {
            registered: false,
            qrRecent: false,
            serviceHealthy: false,
            now: 1_000_000,
            retryCount: 0,
            qrViewerActive: true,
            ...ctx,
        };
        this.lastDecision = null;
        this.ev.on('connection.update', (update) => {
            this.lastDecision = decisionFromConnectionUpdate(this.classifier, update, this.ctx);
        });
    }

    emitClose({ statusCode, message = '', ...ctx }) {
        Object.assign(this.ctx, ctx);
        this.ev.emit('connection.update', {
            connection: 'close',
            lastDisconnect: { error: { message, output: { statusCode } } },
        });
        return this.lastDecision;
    }
}

test('408 QR-refs-expired while unpaired refreshes QR quickly when viewer active', () => {
    const sock = new FakeSocket({ registered: false, qrViewerActive: true });
    const decision = sock.emitClose({ statusCode: 408, message: 'QR refs attempts ended' });
    assert.deepEqual(decision, { kind: 'qr_refs_expired', delayMs: 5000 });
});

test('408 QR-refs-expired waits the idle delay when no dashboard viewer', () => {
    const sock = new FakeSocket({ registered: false, qrViewerActive: false });
    const decision = sock.emitClose({ statusCode: 408, message: 'QR refs attempts ended' });
    assert.deepEqual(decision, { kind: 'qr_refs_expired', delayMs: 60000 });
});

test('408 on a registered socket is generic backoff, not a QR refresh', () => {
    const sock = new FakeSocket({ registered: true });
    const decision = sock.emitClose({ statusCode: 408, message: 'QR refs attempts ended' });
    assert.deepEqual(decision, { kind: 'generic', retryCount: 1, delayMs: 3000 });
});

test('401 loggedOut and 500 badSession map to auth-clearing decisions', () => {
    const sock = new FakeSocket();
    assert.deepEqual(sock.emitClose({ statusCode: 401 }), { kind: 'logged_out' });
    assert.deepEqual(sock.emitClose({ statusCode: 500 }), { kind: 'bad_session' });
    assert.deepEqual(sock.emitClose({ statusCode: 440 }), { kind: 'connection_replaced' });
});

test('single 515 after pairing enters post-pair recovery grace', () => {
    const sock = new FakeSocket({ registered: true, qrRecent: true });
    const decision = sock.emitClose({ statusCode: 515 });
    assert.deepEqual(decision, { kind: 'post_pair_pairing_recovery', graceMs: 90000 });
});

test('three rapid 515s back off registered auth and reset the stream', () => {
    const sock = new FakeSocket({ registered: true, qrRecent: false });
    assert.equal(sock.emitClose({ statusCode: 515, now: 1000 }).kind, 'restart_required');
    assert.equal(sock.emitClose({ statusCode: 515, now: 2000 }).kind, 'restart_required');
    assert.deepEqual(sock.emitClose({ statusCode: 515, now: 3000 }), { kind: 'rapid_515_registered_backoff' });
    // Stream was reset by the backoff: the next 515 is a plain restart again.
    assert.equal(sock.emitClose({ statusCode: 515, now: 4000 }).kind, 'restart_required');
});

test('three rapid 515s before registration clear unpaired auth', () => {
    const sock = new FakeSocket({ registered: false, qrRecent: false });
    sock.emitClose({ statusCode: 515, now: 1000 });
    sock.emitClose({ statusCode: 515, now: 2000 });
    assert.deepEqual(sock.emitClose({ statusCode: 515, now: 3000 }), { kind: 'rapid_515_unregistered' });
});

test('515s outside the 60s window do not accumulate into a backoff', () => {
    const sock = new FakeSocket({ registered: true });
    sock.emitClose({ statusCode: 515, now: 0 });
    sock.emitClose({ statusCode: 515, now: 70_000 });
    const decision = sock.emitClose({ statusCode: 515, now: 140_000 });
    assert.equal(decision.kind, 'restart_required');
});

test('generic close grows exponential retry backoff', () => {
    const sock = new FakeSocket({ registered: true });
    assert.deepEqual(sock.emitClose({ statusCode: 428, retryCount: 0 }), { kind: 'generic', retryCount: 1, delayMs: 3000 });
    assert.deepEqual(sock.emitClose({ statusCode: 428, retryCount: 1 }), { kind: 'generic', retryCount: 2, delayMs: 4500 });
});

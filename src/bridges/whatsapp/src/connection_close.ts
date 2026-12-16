// Pure classification of a Baileys connection-close, extracted from index.ts
// so the lifecycle seam (T11) can be driven offline by a fake socket.
// Numeric codes mirror Baileys DisconnectReason (lib/Types): loggedOut=401,
// badSession=500, restartRequired=515, connectionReplaced=440.

export const POST_PAIR_515_GRACE_MS = Number(process.env.WHATSAPP_POST_PAIR_515_GRACE_MS || 90_000);
export const UNPAIRED_QR_RECONNECT_MS = Number(process.env.WHATSAPP_UNPAIRED_QR_RECONNECT_MS || 5_000);
export const UNPAIRED_QR_IDLE_RECONNECT_MS = Number(process.env.WHATSAPP_UNPAIRED_QR_IDLE_RECONNECT_MS || 60_000);
export const RAPID_515_BACKOFF_MS = 15_000;

export const MAX_RAPID_515 = 3;
export const WINDOW_515_MS = 60_000;

const STATUS_LOGGED_OUT = 401;
const STATUS_BAD_SESSION = 500;
const STATUS_RESTART_REQUIRED = 515;
const STATUS_CONNECTION_REPLACED = 440;

export function isQrRefsExpired(reason: string | null | undefined): boolean {
    return String(reason || '').toLowerCase().includes('qr refs attempts ended');
}

export type ConnectionCloseDecision =
    | { kind: 'logged_out' }
    | { kind: 'bad_session' }
    | { kind: 'rapid_515_pairing_backoff' }
    | { kind: 'rapid_515_registered_backoff' }
    | { kind: 'rapid_515_unregistered' }
    | { kind: 'post_pair_pairing_recovery'; graceMs: number }
    | { kind: 'post_qr_pairing_recovery'; graceMs: number }
    | { kind: 'restart_required' }
    | { kind: 'connection_replaced' }
    | { kind: 'qr_refs_expired'; delayMs: number }
    | { kind: 'generic'; retryCount: number; delayMs: number };

export interface ConnectionCloseInput {
    statusCode: number | undefined;
    message: string | null | undefined;
    registered: boolean;
    qrRecent: boolean;
    serviceHealthy: boolean;
    now: number;
    retryCount: number;
    qrViewerActive: boolean;
}

export class ConnectionCloseClassifier {
    private stream515: number[] = [];

    decide(input: ConnectionCloseInput): ConnectionCloseDecision {
        const { statusCode, message, registered, qrRecent, serviceHealthy, now, qrViewerActive } = input;
        if (statusCode === STATUS_LOGGED_OUT) return { kind: 'logged_out' };
        if (statusCode === STATUS_BAD_SESSION) return { kind: 'bad_session' };
        if (statusCode === STATUS_RESTART_REQUIRED) {
            this.stream515.push(now);
            this.stream515 = this.stream515.filter((t) => now - t < WINDOW_515_MS);
            const likelyPairingRestart = qrRecent && !serviceHealthy;
            if (this.stream515.length >= MAX_RAPID_515) {
                this.stream515 = [];
                if (registered || likelyPairingRestart) {
                    return likelyPairingRestart
                        ? { kind: 'rapid_515_pairing_backoff' }
                        : { kind: 'rapid_515_registered_backoff' };
                }
                return { kind: 'rapid_515_unregistered' };
            }
            if (registered && qrRecent) {
                return { kind: 'post_pair_pairing_recovery', graceMs: POST_PAIR_515_GRACE_MS };
            }
            if (likelyPairingRestart) {
                return { kind: 'post_qr_pairing_recovery', graceMs: Math.max(5000, UNPAIRED_QR_RECONNECT_MS) };
            }
            return { kind: 'restart_required' };
        }
        if (statusCode === STATUS_CONNECTION_REPLACED) return { kind: 'connection_replaced' };
        const qrExpiredBeforeScan = !registered && isQrRefsExpired(message);
        if (qrExpiredBeforeScan) {
            const delayMs = Math.max(1000, qrViewerActive ? UNPAIRED_QR_RECONNECT_MS : UNPAIRED_QR_IDLE_RECONNECT_MS);
            return { kind: 'qr_refs_expired', delayMs };
        }
        const retryCount = input.retryCount + 1;
        const delayMs = Math.min(2000 * Math.pow(1.5, retryCount), 60000);
        return { kind: 'generic', retryCount, delayMs };
    }
}

export interface ConnectionCloseContext {
    registered: boolean;
    qrRecent: boolean;
    serviceHealthy: boolean;
    now: number;
    retryCount: number;
    qrViewerActive: boolean;
}

// Maps a Baileys 'connection.update' close payload ({connection:'close',
// lastDisconnect:{error:{message, output:{statusCode}}}}) to a decision.
export function decisionFromConnectionUpdate(
    classifier: ConnectionCloseClassifier,
    update: any,
    ctx: ConnectionCloseContext,
): ConnectionCloseDecision {
    const error = update?.lastDisconnect?.error;
    return classifier.decide({
        statusCode: error?.output?.statusCode,
        message: error?.message,
        registered: ctx.registered,
        qrRecent: ctx.qrRecent,
        serviceHealthy: ctx.serviceHealthy,
        now: ctx.now,
        retryCount: ctx.retryCount,
        qrViewerActive: ctx.qrViewerActive,
    });
}

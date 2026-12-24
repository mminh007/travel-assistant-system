// load_tests/travel_grpc_perf_test.js
// ============================================================
// Travel Assistant System — Comprehensive gRPC Performance Test
// Protocol: HTTP/2 gRPC Streaming (chat.AgentService/StreamChat)
// Covers: smoke, baseline, cache_warm, stepup (10→200), stepup_heavy (300→1000),
//         stress_300/500/700/1000, soak (30m), spike (200 burst)
// Env vars: STAGE_PROFILE, CACHE_MODE (unique|mixed|cache_hit),
//           COMPLEXITY_FILTER (all|low|medium|high), AUTH_MODE (anonymous|stateful),
//           STREAM_TIMEOUT, THINK_TIME_SCALE, AGENT_GRPC_HOST, REPORT_DIR
// Outputs: /load_tests/reports/grpc_test_{datetime}.html & .json
// ============================================================
import grpc from 'k6/net/grpc';
import crypto from 'k6/crypto';
import { check, sleep } from 'k6';
import { Trend, Rate, Counter } from 'k6/metrics';
import { loadConfig, buildOptions } from './shared/config.js';
import {
    LOAD_QUESTIONS,
    QUESTIONS_BY_COMPLEXITY,
    pickComplexity,
    pickQuestion,
    containsUnexpectedCjk,
    validateReceiptFields,
} from './shared/questions.js';
import { buildSummaryOutputs } from './shared/report.js';

// ─── INITIALIZE GRPC CLIENT & PROTO (Init Context) ──────────
const client = new grpc.Client();
client.load(['/load_tests', '.'], 'chat.proto');

// ─── CONFIGURATION ──────────────────────────────────────────
const CFG = loadConfig('grpc');

// ─── CUSTOM METRICS (Grafana-compatible names preserved) ────
// End-to-end latency per complexity tier (recorded on completed streams only)
const e2eLatencyLow    = new Trend('travel_grpc_e2e_ms_low',    true);
const e2eLatencyMedium = new Trend('travel_grpc_e2e_ms_medium', true);
const e2eLatencyHigh   = new Trend('travel_grpc_e2e_ms_high',   true);
const e2eLatencyAll    = new Trend('travel_grpc_e2e_ms_all',    true);

// Time To First Token (TTFT via gRPC first non-empty chunk)
const ttftLow    = new Trend('travel_grpc_ttft_ms_low',    true);
const ttftMedium = new Trend('travel_grpc_ttft_ms_medium', true);
const ttftHigh   = new Trend('travel_grpc_ttft_ms_high',   true);
const ttftAll    = new Trend('travel_grpc_ttft_ms_all',    true);

// Error, receipt & chunk tracking
const errorRate       = new Rate('travel_grpc_error_rate');
const receiptRate     = new Rate('travel_grpc_receipt_rate');
const grpcChunksTotal = new Counter('travel_grpc_chunks_total');

// Extended QA governance metrics
const grpcCompletedTotal       = new Counter('travel_grpc_completed_total');
const grpcCacheHitRate         = new Rate('travel_grpc_cache_hit_rate');
const grpcReceiptIntegrityRate = new Rate('travel_grpc_receipt_integrity_rate');
const grpcTimeoutRate          = new Rate('travel_grpc_timeout_rate');
const grpcDriftRate            = new Rate('travel_grpc_drift_rate');

// Throughput per tier
const requestsPerComplexity = {
    low:    new Counter('travel_grpc_requests_low_total'),
    medium: new Counter('travel_grpc_requests_medium_total'),
    high:   new Counter('travel_grpc_requests_high_total'),
};

// ─── K6 OPTIONS ─────────────────────────────────────────────
export const options = buildOptions('grpc', CFG);

// ─── HELPERS ─────────────────────────────────────────────────
function isTimeoutError(err) {
    if (!err) return false;
    if (err.code === grpc.StatusDeadlineExceeded || err.code === 4) return true;
    return /deadline|timeout|context canceled/i.test(String(err.message || err));
}

function isTransportResetError(err) {
    if (!err) return false;
    if (err.code === grpc.StatusUnavailable || err.code === 14) return true;
    return /unavailable|transport|connection|eof|closed/i.test(String(err.message || err));
}

function recordMetrics(
    complexity,
    durationMs,
    ttftMs,
    isError,
    isTimeout,
    isCacheHit,
    hasReceipt,
    receiptIntegrityOk,
    hasDrift,
    chunkCount
) {
    requestsPerComplexity[complexity].add(1);
    errorRate.add(isError ? 1 : 0);
    grpcTimeoutRate.add(isTimeout ? 1 : 0);
    grpcChunksTotal.add(chunkCount);

    // Record latencies & quality metrics ONLY on cleanly completed streams
    if (!isError && durationMs > 0) {
        const trendMap = { low: e2eLatencyLow, medium: e2eLatencyMedium, high: e2eLatencyHigh };
        const ttftMap  = { low: ttftLow,       medium: ttftMedium,       high: ttftHigh };

        trendMap[complexity].add(durationMs);
        ttftMap[complexity].add(ttftMs);
        e2eLatencyAll.add(durationMs);
        ttftAll.add(ttftMs);

        grpcCompletedTotal.add(1);
        grpcCacheHitRate.add(isCacheHit ? 1 : 0);
        grpcDriftRate.add(hasDrift ? 1 : 0);

        // Cache hits return immediately without emitting an ECDSA receipt
        if (!isCacheHit) {
            receiptRate.add(hasReceipt ? 1 : 0);
            if (hasReceipt) {
                grpcReceiptIntegrityRate.add(receiptIntegrityOk ? 1 : 0);
            }
        }
    }
}

// ─── MAIN VU FUNCTION ────────────────────────────────────────
let connected = false;

export default function () {
    const vu   = __VU;
    const iter = __ITER;

    if (!connected) {
        try {
            client.connect(CFG.grpcHost, { plaintext: true });
            connected = true;
        } catch (connErr) {
            connected = false;
            const complexityOnFail = pickComplexity(CFG.complexityFilter);
            requestsPerComplexity[complexityOnFail].add(1);
            errorRate.add(1);
            grpcTimeoutRate.add(isTimeoutError(connErr) ? 1 : 0);
            console.error(`[PERF GRPC CONNECT ERROR] VU=${vu} ITER=${iter} err=${connErr.message || connErr}`);
            sleep(1);
            return;
        }
    }

    const userId = CFG.authMode === 'stateful'
        ? `perf_auth_grpc_${vu}`
        : `anon_perf_grpc_${vu}`;
    const sessionId = `perf_grpc_${CFG.canonicalProfile}_${vu}_${iter}`;

    const complexity = pickComplexity(CFG.complexityFilter);
    const { prompt, question } = pickQuestion(complexity, vu, iter, CFG.cacheMode, 'grpc');

    const startTs = Date.now();
    let firstChunkTs = null;
    let chunkCount = 0;
    let fullText = '';
    let receiptObj = null;
    let streamError = null;

    const streamPromise = new Promise((resolve) => {
        const stream = new grpc.Stream(client, 'chat.AgentService/StreamChat', {
            metadata: {
                'x-user-id':        userId,
                'x-correlation-id': `k6-corr-${vu}-${iter}`,
            },
            tags: {
                complexity:  complexity,
                intent:      question.intent_category,
                question_id: question.id,
            },
            timeout: CFG.streamTimeout,
        });

        stream.on('data', (msg) => {
            if (msg && msg.chunk && msg.chunk.length > 0) {
                if (firstChunkTs === null) {
                    firstChunkTs = Date.now();
                }
                fullText += msg.chunk;
                chunkCount += 1;
            }
            if (msg && msg.receipt && msg.receipt.signature) {
                receiptObj = msg.receipt;
            }
        });

        stream.on('error', (err) => {
            streamError = err;
            resolve(false);
        });

        stream.on('end', () => {
            resolve(streamError === null && chunkCount > 0 && fullText.trim().length > 0);
        });

        stream.write({
            user_id:    userId,
            session_id: sessionId,
            prompt:     prompt,
        });
        stream.end();
    });

    return streamPromise.then((success) => {
        const endTs = Date.now();
        const durationMs = endTs - startTs;
        const ttftMs = firstChunkTs !== null ? (firstChunkTs - startTs) : durationMs;
        const isTimeout = isTimeoutError(streamError);
        const isError = !success || streamError !== null || chunkCount === 0;

        if (isTransportResetError(streamError)) {
            try {
                client.close();
            } catch (_) {
                // Ignore close error on broken transport
            }
            connected = false;
        }

        const isCacheHit = !isError && receiptObj === null && chunkCount <= 2 && durationMs < 2500;
        const hasReceipt = receiptObj !== null;
        let receiptIntegrityOk = false;
        if (hasReceipt) {
            const computedHash = crypto.sha256(fullText, 'hex');
            receiptIntegrityOk = validateReceiptFields(receiptObj, sessionId) &&
                computedHash === receiptObj.response_hash;
        }
        const hasDrift = !isError && containsUnexpectedCjk(fullText, question.expected_language);

        recordMetrics(
            complexity,
            durationMs,
            ttftMs,
            isError,
            isTimeout,
            isCacheHit,
            hasReceipt,
            receiptIntegrityOk,
            hasDrift,
            chunkCount
        );

        check(success, {
            'gRPC stream succeeded with chunks': (s) => s === true,
            'received at least 1 chunk':         () => chunkCount > 0,
            'no stream error':                   () => streamError === null,
            'receipt hash matches when present': () => !hasReceipt || receiptIntegrityOk,
            [`complexity=${complexity}`]:        () => true,
        });

        if (isError) {
            console.error(
                `[PERF GRPC ERROR] VU=${vu} ITER=${iter} session=${sessionId} ` +
                `complexity=${complexity} chunks=${chunkCount} timeout=${isTimeout} ` +
                `err=${streamError ? JSON.stringify(streamError) : 'None'}`
            );
        } else if (hasDrift) {
            console.warn(
                `[QA ANTI-DRIFT WARN] Unexpected CJK characters in ${question.id} (${sessionId})`
            );
        } else if (hasReceipt && !receiptIntegrityOk) {
            console.error(
                `[QA RECEIPT INTEGRITY ERROR] Hash/metadata mismatch for session=${sessionId}`
            );
        }

        const baseThink = { low: 1, medium: 2, high: 3 }[complexity] || 1;
        if (CFG.thinkTimeScale > 0) {
            sleep(baseThink * CFG.thinkTimeScale);
        }
    });
}

// ─── SETUP ──────────────────────────────────────────────────
export function setup() {
    console.log(`
╔══════════════════════════════════════════════════════════╗
║     Travel Assistant — gRPC Stream Perf Test Starting    ║
╠══════════════════════════════════════════════════════════╣
║  Protocol       : HTTP/2 gRPC (AgentService/StreamChat)  ║
║  Stage Profile  : ${CFG.canonicalProfile.padEnd(38)}║
║  Category       : ${CFG.profileCategory.padEnd(38)}║
║  Cache Mode     : ${CFG.cacheMode.padEnd(38)}║
║  Auth Mode      : ${CFG.authMode.padEnd(38)}║
║  Complexity     : ${CFG.complexityFilter.padEnd(38)}║
║  Stream Timeout : ${CFG.streamTimeout.padEnd(38)}║
║  Target Host    : ${CFG.grpcHost.padEnd(38)}║
║  Questions DB   : ${String(LOAD_QUESTIONS.length).padEnd(3)} load questions (L:${QUESTIONS_BY_COMPLEXITY.low.length} M:${QUESTIONS_BY_COMPLEXITY.medium.length} H:${QUESTIONS_BY_COMPLEXITY.high.length})    ║
╚══════════════════════════════════════════════════════════╝
    `);
}

// ─── TEARDOWN ───────────────────────────────────────────────
export function teardown() {
    console.log(`
╔══════════════════════════════════════════════════════════╗
║     Travel Assistant — gRPC Performance Test Complete    ║
╠══════════════════════════════════════════════════════════╣
║  Grafana   : http://localhost:3001                       ║
║  Prometheus: http://localhost:9090                       ║
║  Reports   : agent/load_tests/reports/latest_grpc_test.* ║
║  360° QA   : python agent/load_tests/export_system_metrics.py --protocol grpc --profile ${CFG.canonicalProfile}
╚══════════════════════════════════════════════════════════╝
    `);
}

// ─── AUTOMATED REPORT GENERATION ────────────────────────────
export function handleSummary(data) {
    return buildSummaryOutputs(data, {
        protocol: 'grpc',
        canonicalProfile: CFG.canonicalProfile,
        profileCategory: CFG.profileCategory,
        cacheMode: CFG.cacheMode,
        authMode: CFG.authMode,
        complexityFilter: CFG.complexityFilter,
        target: CFG.grpcHost,
        reportDir: CFG.reportDir,
    });
}

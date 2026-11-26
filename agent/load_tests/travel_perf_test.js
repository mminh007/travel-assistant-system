// load_tests/travel_perf_test.js
// ============================================================
// Travel Assistant System — Comprehensive HTTP SSE Performance Test
// Protocol: HTTP/1.1 Server-Sent Events (POST /api/chat/stream)
// Covers: smoke, baseline, cache_warm, stepup (10→200), stepup_heavy (300→1000),
//         stress_300/500/700/1000, soak (30m), spike (200 burst)
// Env vars: STAGE_PROFILE, CACHE_MODE (unique|mixed|cache_hit),
//           COMPLEXITY_FILTER (all|low|medium|high), AUTH_MODE (anonymous|stateful),
//           STREAM_TIMEOUT, THINK_TIME_SCALE, AGENT_HTTP_URL, REPORT_DIR
// Outputs: /load_tests/reports/http_test_{datetime}.html & .json
// ============================================================
import http from 'k6/http';
import { check, sleep } from 'k6';
import { Trend, Rate, Counter } from 'k6/metrics';
import { loadConfig, buildOptions } from './shared/config.js';
import {
    LOAD_QUESTIONS,
    QUESTIONS_BY_COMPLEXITY,
    pickComplexity,
    pickQuestion,
    containsUnexpectedCjk,
    parseSseBody,
    validateReceiptFields,
} from './shared/questions.js';
import { buildSummaryOutputs } from './shared/report.js';

// ─── CONFIGURATION ──────────────────────────────────────────
const CFG = loadConfig('http');

// ─── CUSTOM METRICS (Grafana-compatible names preserved) ────
// End-to-end latency per complexity tier (recorded on completed requests only)
const e2eLatencyLow    = new Trend('travel_e2e_ms_low',    true);
const e2eLatencyMedium = new Trend('travel_e2e_ms_medium', true);
const e2eLatencyHigh   = new Trend('travel_e2e_ms_high',   true);
const e2eLatencyAll    = new Trend('travel_e2e_ms_all',    true);

// Time To First Byte (proxy for TTFT via SSE)
const ttfbLow    = new Trend('travel_ttfb_ms_low',    true);
const ttfbMedium = new Trend('travel_ttfb_ms_medium', true);
const ttfbHigh   = new Trend('travel_ttfb_ms_high',   true);
const ttfbAll    = new Trend('travel_ttfb_ms_all',    true);

// Error, cache, chunk & QA governance tracking
const errorRate      = new Rate('travel_error_rate');
const cacheHitRate   = new Rate('travel_cache_hit_rate');
const sseChunksTotal = new Counter('travel_sse_chunks_total');

const httpCompletedTotal = new Counter('travel_http_completed_total');
const httpTimeoutRate    = new Rate('travel_http_timeout_rate');
const httpReceiptRate    = new Rate('travel_http_receipt_rate');
const httpDriftRate      = new Rate('travel_http_drift_rate');

// Throughput per tier
const requestsPerComplexity = {
    low:    new Counter('travel_requests_low_total'),
    medium: new Counter('travel_requests_medium_total'),
    high:   new Counter('travel_requests_high_total'),
};

// ─── K6 OPTIONS ─────────────────────────────────────────────
export const options = buildOptions('http', CFG);

// ─── HELPERS ─────────────────────────────────────────────────
function recordMetrics(
    complexity,
    durationMs,
    ttfbMs,
    isError,
    isTimeout,
    isCacheHit,
    hasValidReceipt,
    hasDrift,
    chunkCount
) {
    requestsPerComplexity[complexity].add(1);
    errorRate.add(isError ? 1 : 0);
    httpTimeoutRate.add(isTimeout ? 1 : 0);
    sseChunksTotal.add(chunkCount);

    // Record latencies & quality signals ONLY on successfully completed streams
    if (!isError && durationMs > 0) {
        const trendMap = { low: e2eLatencyLow, medium: e2eLatencyMedium, high: e2eLatencyHigh };
        const ttfbMap  = { low: ttfbLow,       medium: ttfbMedium,       high: ttfbHigh };

        trendMap[complexity].add(durationMs);
        ttfbMap[complexity].add(ttfbMs);
        e2eLatencyAll.add(durationMs);
        ttfbAll.add(ttfbMs);

        httpCompletedTotal.add(1);
        cacheHitRate.add(isCacheHit ? 1 : 0);
        httpDriftRate.add(hasDrift ? 1 : 0);

        // Cache hits return immediately without generating an ECDSA receipt
        if (!isCacheHit) {
            httpReceiptRate.add(hasValidReceipt ? 1 : 0);
        }
    }
}

// ─── MAIN VU FUNCTION ────────────────────────────────────────
export default function () {
    const vu   = __VU;
    const iter = __ITER;

    const userId = CFG.authMode === 'stateful'
        ? `perf_auth_http_${vu}`
        : `anon_perf_http_${vu}`;
    const sessionId = `perf_http_${CFG.canonicalProfile}_${vu}_${iter}`;

    const complexity = pickComplexity(CFG.complexityFilter);
    const { prompt, question } = pickQuestion(complexity, vu, iter, CFG.cacheMode, 'http');

    const payload = JSON.stringify({
        user_id:    userId,
        session_id: sessionId,
        prompt:     prompt,
    });

    const params = {
        headers: {
            'Content-Type': 'application/json',
            'X-User-Id':    userId,
        },
        tags: {
            endpoint:    'sse_chat',
            complexity:  complexity,
            intent:      question.intent_category,
            question_id: question.id,
        },
        timeout: CFG.streamTimeout,
    };

    const res = http.post(`${CFG.httpBaseUrl}/api/chat/stream`, payload, params);

    const parsed = parseSseBody(res.body);
    const isTimeout = res.status === 0 || res.error_code === 1050 || /timeout/i.test(String(res.error || ''));
    const hasValidContent = parsed.fullText.trim().length > 0;

    const isSuccess = check(res, {
        'status 200':          (r) => r.status === 200,
        'has SSE data':        () => parsed.hasSseData,
        'no stream error':     () => !parsed.hasStreamError,
        'non-empty response':  () => hasValidContent,
        [`complexity=${complexity}`]: () => true,
    });

    const isError = !isSuccess || parsed.hasStreamError || !hasValidContent;
    const hasValidReceipt = parsed.receipt !== null && validateReceiptFields(parsed.receipt, sessionId);
    // Semantic cache hit emits 1 chunk and exits immediately without a receipt
    const isCacheHit = !isError && parsed.hasSseData && parsed.receipt === null && res.timings.duration < 2500;
    const hasDrift = !isError && containsUnexpectedCjk(parsed.fullText, question.expected_language);

    recordMetrics(
        complexity,
        res.timings.duration,
        res.timings.waiting,
        isError,
        isTimeout,
        isCacheHit,
        hasValidReceipt,
        hasDrift,
        parsed.textChunks.length
    );

    if (isError) {
        console.error(
            `[PERF HTTP ERROR] VU=${vu} ITER=${iter} session=${sessionId} ` +
            `complexity=${complexity} status=${res.status} timeout=${isTimeout} ` +
            `err=${res.error || 'None'} body_preview=${(res.body || '').slice(0, 200)}`
        );
    } else if (hasDrift) {
        console.warn(
            `[QA ANTI-DRIFT WARN] Unexpected CJK characters in ${question.id} (${sessionId})`
        );
    }

    const baseThink = { low: 1, medium: 2, high: 3 }[complexity] || 1;
    if (CFG.thinkTimeScale > 0) {
        sleep(baseThink * CFG.thinkTimeScale);
    }
}

// ─── SETUP ──────────────────────────────────────────────────
export function setup() {
    console.log(`
╔══════════════════════════════════════════════════════════╗
║     Travel Assistant — HTTP SSE Perf Test Starting       ║
╠══════════════════════════════════════════════════════════╣
║  Protocol       : HTTP/1.1 SSE (/api/chat/stream)        ║
║  Stage Profile  : ${CFG.canonicalProfile.padEnd(38)}║
║  Category       : ${CFG.profileCategory.padEnd(38)}║
║  Cache Mode     : ${CFG.cacheMode.padEnd(38)}║
║  Auth Mode      : ${CFG.authMode.padEnd(38)}║
║  Complexity     : ${CFG.complexityFilter.padEnd(38)}║
║  Stream Timeout : ${CFG.streamTimeout.padEnd(38)}║
║  Target URL     : ${CFG.httpBaseUrl.padEnd(38)}║
║  Questions DB   : ${String(LOAD_QUESTIONS.length).padEnd(3)} load questions (L:${QUESTIONS_BY_COMPLEXITY.low.length} M:${QUESTIONS_BY_COMPLEXITY.medium.length} H:${QUESTIONS_BY_COMPLEXITY.high.length})    ║
╚══════════════════════════════════════════════════════════╝
    `);

    const probe = http.get(`${CFG.httpBaseUrl}/metrics`, { timeout: '10s' });
    if (probe.status !== 200) {
        console.warn(`[SETUP WARNING] Agent API /metrics returned ${probe.status}. Proceeding anyway.`);
    } else {
        console.log(`[SETUP] Agent API reachable at ${CFG.httpBaseUrl} ✅`);
    }
}

// ─── TEARDOWN ───────────────────────────────────────────────
export function teardown() {
    console.log(`
╔══════════════════════════════════════════════════════════╗
║     Travel Assistant — HTTP SSE Test Complete            ║
╠══════════════════════════════════════════════════════════╣
║  Grafana   : http://localhost:3001                       ║
║  Prometheus: http://localhost:9090                       ║
║  Reports   : agent/load_tests/reports/latest_http_test.* ║
║  360° QA   : python agent/load_tests/export_system_metrics.py --protocol http --profile ${CFG.canonicalProfile}
╚══════════════════════════════════════════════════════════╝
    `);
}

// ─── AUTOMATED REPORT GENERATION ────────────────────────────
export function handleSummary(data) {
    return buildSummaryOutputs(data, {
        protocol: 'http',
        canonicalProfile: CFG.canonicalProfile,
        profileCategory: CFG.profileCategory,
        cacheMode: CFG.cacheMode,
        authMode: CFG.authMode,
        complexityFilter: CFG.complexityFilter,
        target: CFG.httpBaseUrl,
        reportDir: CFG.reportDir,
    });
}

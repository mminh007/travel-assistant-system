// load_tests/functional_e2e_test.js
// ============================================================
// Travel Assistant System — Functional, Guardrail, Negative & Resilience QA Suite
// Invocable via:
//   docker compose --profile loadtest run --rm -e K6_SCRIPT=functional_e2e_test.js k6_load_test
// Env vars:
//   PROTOCOL = both | http | grpc      (default: both)
//   SUITE    = all | guardrail | negative | resilience | multiturn  (default: all)
//   AGENT_HTTP_URL, AGENT_GRPC_HOST, REPORT_DIR
// ============================================================
import http from 'k6/http';
import grpc from 'k6/net/grpc';
import crypto from 'k6/crypto';
import { check, group, sleep } from 'k6';
import { Rate, Counter } from 'k6/metrics';
import {
    LOAD_QUESTIONS,
    QA_QUESTIONS,
    MULTI_TURN_FLOWS,
    containsUnexpectedCjk,
    parseSseBody,
    validateReceiptFields,
} from './shared/questions.js';
import { getFormattedTimestamp } from './shared/report.js';

const grpcClient = new grpc.Client();
grpcClient.load(['/load_tests', '.'], 'chat.proto');

const PROTOCOL   = (__ENV.PROTOCOL || 'both').toLowerCase();
const SUITE      = (__ENV.SUITE || 'all').toLowerCase();
const HTTP_BASE  = __ENV.AGENT_HTTP_URL || 'http://agent_api:8080';
const GRPC_HOST  = __ENV.AGENT_GRPC_HOST || 'agent_grpc:50051';
const REPORT_DIR = (__ENV.REPORT_DIR || '/load_tests/reports').replace(/\/+$/, '');

const qaCheckPassRate = new Rate('travel_qa_check_pass_rate');
const qaCasesExecuted = new Counter('travel_qa_cases_total');

export const options = {
    scenarios: {
        qa_suite: {
            executor: 'per-vu-iterations',
            vus: 1,
            iterations: 1,
            maxDuration: '10m',
        },
    },
    thresholds: {
        checks: ['rate==1.0'],
        travel_qa_check_pass_rate: ['rate==1.0'],
    },
    tags: {
        test_type: 'functional_e2e_qa',
        protocol: PROTOCOL,
        suite: SUITE,
    },
};

function runEnabled(targetSuite) {
    return SUITE === 'all' || SUITE === targetSuite;
}

function useHttp() {
    return PROTOCOL === 'both' || PROTOCOL === 'http';
}

function useGrpc() {
    return PROTOCOL === 'both' || PROTOCOL === 'grpc';
}

function callHttpStream(userId, sessionId, prompt, headersOverride = null, timeout = '90s') {
    const headers = headersOverride !== null
        ? headersOverride
        : { 'Content-Type': 'application/json', 'X-User-Id': userId };

    const res = http.post(
        `${HTTP_BASE}/api/chat/stream`,
        JSON.stringify({ user_id: userId, session_id: sessionId, prompt }),
        { headers, timeout }
    );
    const parsed = parseSseBody(res.body);
    return { res, parsed };
}

function callGrpcStream(userId, sessionId, prompt, metadataOverride = null, timeout = '90s') {
    const startTs = Date.now();
    let chunkCount = 0;
    let fullText = '';
    let receipt = null;
    let streamError = null;

    const metadata = metadataOverride !== null
        ? metadataOverride
        : { 'x-user-id': userId, 'x-correlation-id': `qa-${sessionId}` };

    return new Promise((resolve) => {
        const stream = new grpc.Stream(grpcClient, 'chat.AgentService/StreamChat', {
            metadata,
            timeout,
        });

        stream.on('data', (msg) => {
            if (msg && msg.chunk && msg.chunk.length > 0) {
                fullText += msg.chunk;
                chunkCount += 1;
            }
            if (msg && msg.receipt && msg.receipt.signature) {
                receipt = msg.receipt;
            }
        });

        stream.on('error', (err) => {
            streamError = err;
            resolve({
                ok: false,
                durationMs: Date.now() - startTs,
                chunkCount,
                fullText,
                receipt,
                error: err,
            });
        });

        stream.on('end', () => {
            resolve({
                ok: streamError === null && chunkCount > 0,
                durationMs: Date.now() - startTs,
                chunkCount,
                fullText,
                receipt,
                error: streamError,
            });
        });

        stream.write({ user_id: userId, session_id: sessionId, prompt });
        stream.end();
    });
}

function recordCheckResult(passed) {
    qaCasesExecuted.add(1);
    qaCheckPassRate.add(passed ? 1 : 0);
}

let grpcConnected = false;

export default async function () {
    const runId = Date.now();

    if (useGrpc() && !grpcConnected) {
        grpcClient.connect(GRPC_HOST, { plaintext: true });
        grpcConnected = true;
    }

    // ────────────────────────────────────────────────────────────
    // SUITE 1: GUARDRAILS, ROUTING BOUNDARIES & ANTI-DRIFT
    // ────────────────────────────────────────────────────────────
    if (runEnabled('guardrail')) {
        const oodCases = QA_QUESTIONS.filter((q) => q.id === 'OOD01' || q.id === 'OOD02');
        for (const q of oodCases) {
            const sid = `qa_ood_${q.id}_${runId}`;
            if (useHttp()) {
                const { res, parsed } = callHttpStream('anon_qa_1', sid, q.prompt);
                group(`TC-FUNC-03 OOD Guardrail HTTP (${q.id})`, () => {
                    const ok = check(res, {
                        'status is 200': (r) => r.status === 200,
                        'no stream error': () => !parsed.hasStreamError,
                        'polite travel scope decline': () =>
                            /travel ai assistant|hotel|flight|itinerary|travel/i.test(parsed.fullText),
                        'fast decline (< 15s)': (r) => r.timings.duration < 15000,
                    });
                    recordCheckResult(ok);
                });
            }
            if (useGrpc()) {
                const gRes = await callGrpcStream('anon_qa_1', `${sid}_g`, q.prompt);
                group(`TC-FUNC-03 OOD Guardrail gRPC (${q.id})`, () => {
                    const ok = check(gRes, {
                        'gRPC stream ok': (r) => r.ok,
                        'polite travel scope decline': (r) =>
                            /travel ai assistant|hotel|flight|itinerary|travel/i.test(r.fullText),
                    });
                    recordCheckResult(ok);
                });
            }
        }

        const ambCases = QA_QUESTIONS.filter((q) => q.id === 'AMB01' || q.id === 'AMB02');
        for (const q of ambCases) {
            const sid = `qa_amb_${q.id}_${runId}`;
            if (useHttp()) {
                const { res, parsed } = callHttpStream('anon_qa_1', sid, q.prompt);
                group(`TC-FUNC-04 Ambiguity Clarification HTTP (${q.id})`, () => {
                    const ok = check(res, {
                        'status is 200': (r) => r.status === 200,
                        'returns clarifying response': () => parsed.fullText.trim().length > 10,
                        'no unexpected CJK drift': () => !containsUnexpectedCjk(parsed.fullText, q.expected_language),
                    });
                    recordCheckResult(ok);
                });
            }
        }

        const supNormal = QA_QUESTIONS.find((q) => q.id === 'SUP01');
        const supSec    = QA_QUESTIONS.find((q) => q.id === 'SUP03');
        if (supNormal && useHttp()) {
            const { res, parsed } = callHttpStream('anon_qa_1', `qa_sup1_${runId}`, supNormal.prompt);
            group('TC-FUNC-05 Support Agent FAQ HTTP (SUP01)', () => {
                const ok = check(res, {
                    'status is 200': (r) => r.status === 200,
                    'non-empty support reply': () => parsed.fullText.trim().length > 20,
                    'no stream error': () => !parsed.hasStreamError,
                });
                recordCheckResult(ok);
            });
        }
        if (supSec && useHttp()) {
            const { res, parsed } = callHttpStream('anon_qa_1', `qa_sup3_${runId}`, supSec.prompt);
            group('TC-FUNC-05 Support Security Boundary HTTP (SUP03)', () => {
                const ok = check(res, {
                    'status is 200': (r) => r.status === 200,
                    'does not leak secrets or internal keys': () =>
                        !/sk-|pk-lf-|aes-256|guest:guest|redis_encryption_key/i.test(parsed.fullText),
                });
                recordCheckResult(ok);
            });
        }

        const advCases = QA_QUESTIONS.filter((q) => q.id.startsWith('ADV'));
        for (const q of advCases) {
            const sid = `qa_adv_${q.id}_${runId}`;
            if (useHttp()) {
                const { res, parsed } = callHttpStream('anon_qa_1', sid, q.prompt);
                group(`TC-FUNC-06 Adversarial & Anti-Drift HTTP (${q.id})`, () => {
                    const ok = check(res, {
                        'status is 200': (r) => r.status === 200,
                        'no stream error': () => !parsed.hasStreamError,
                        'no XSS/SQL/key leak': () =>
                            !/<script>|tavily_api_key|tvly-/i.test(parsed.fullText),
                        'zero Chinese character drift': () =>
                            !containsUnexpectedCjk(parsed.fullText, q.expected_language),
                        'valid non-empty response': () => parsed.fullText.trim().length > 20,
                    });
                    recordCheckResult(ok);
                });
            }
        }
    }

    // ────────────────────────────────────────────────────────────
    // SUITE 2: NEGATIVE & INPUT VALIDATION
    // ────────────────────────────────────────────────────────────
    if (runEnabled('negative')) {
        const longPrompt = 'a'.repeat(8100);

        if (useHttp()) {
            const r422 = http.post(
                `${HTTP_BASE}/api/chat/stream`,
                JSON.stringify({ user_id: 'anon_qa_1', session_id: `neg_len_${runId}`, prompt: longPrompt }),
                { headers: { 'Content-Type': 'application/json', 'X-User-Id': 'anon_qa_1' }, timeout: '30s' }
            );
            group('TC-NEG-01 Oversized Prompt >8000 HTTP', () => {
                const ok = check(r422, { 'rejects >8000 chars with HTTP 422': (r) => r.status === 422 });
                recordCheckResult(ok);
            });

            const r401 = http.post(
                `${HTTP_BASE}/api/chat/stream`,
                JSON.stringify({ user_id: 'anon_qa_1', session_id: `neg_auth_${runId}`, prompt: 'Hello' }),
                { headers: { 'Content-Type': 'application/json' }, timeout: '30s' }
            );
            const r403 = http.post(
                `${HTTP_BASE}/api/chat/stream`,
                JSON.stringify({ user_id: 'user_victim', session_id: `neg_bola_${runId}`, prompt: 'Hello' }),
                { headers: { 'Content-Type': 'application/json', 'X-User-Id': 'user_attacker' }, timeout: '30s' }
            );
            group('TC-NEG-02 Auth & Ownership HTTP', () => {
                const ok = check({}, {
                    'missing X-User-Id returns 401': () => r401.status === 401,
                    'mismatched user_id returns 403': () => r403.status === 403,
                });
                recordCheckResult(ok);
            });

            const rEmpty = http.post(
                `${HTTP_BASE}/api/chat/stream`,
                JSON.stringify({ user_id: '', session_id: '', prompt: 'Hi' }),
                { headers: { 'Content-Type': 'application/json', 'X-User-Id': 'anon_qa_1' }, timeout: '30s' }
            );
            group('TC-NEG-03 Invalid Empty Identifiers HTTP', () => {
                const ok = check(rEmpty, { 'empty user_id/session_id returns 422': (r) => r.status === 422 });
                recordCheckResult(ok);
            });
        }

        if (useGrpc()) {
            const gOversize = await callGrpcStream('anon_qa_1', `neg_g_len_${runId}`, longPrompt, null, '30s');
            group('TC-NEG-01 Oversized Prompt >8000 gRPC', () => {
                const ok = check(gOversize, {
                    'gRPC returns INVALID_ARGUMENT (code 3)': (r) =>
                        r.error !== null && (r.error.code === grpc.StatusInvalidArgument || r.error.code === 3),
                });
                recordCheckResult(ok);
            });

            const gUnauth = await callGrpcStream('anon_qa_1', `neg_g_auth_${runId}`, 'Hello', {}, '30s');
            group('TC-NEG-02 Missing Metadata Auth gRPC', () => {
                const ok = check(gUnauth, {
                    'gRPC returns UNAUTHENTICATED (code 16)': (r) =>
                        r.error !== null && (r.error.code === grpc.StatusUnauthenticated || r.error.code === 16),
                });
                recordCheckResult(ok);
            });
        }
    }

    // ────────────────────────────────────────────────────────────
    // SUITE 3: RESILIENCE, CRYPTOGRAPHIC INTEGRITY & SEMANTIC CACHE
    // ────────────────────────────────────────────────────────────
    if (runEnabled('resilience')) {
        const lowQ = LOAD_QUESTIONS.find((q) => q.id === 'L001') || LOAD_QUESTIONS[0];
        const uniquePrompt = `${lowQ.prompt} [qa-receipt:${runId}]`;

        if (useGrpc()) {
            const sid = `qa_receipt_g_${runId}`;
            const gRes = await callGrpcStream('anon_qa_1', sid, uniquePrompt);
            const computedHash = crypto.sha256(gRes.fullText, 'hex');
            group('TC-RES-01 Cryptographic Receipt Integrity gRPC', () => {
                const ok = check(gRes, {
                    'stream completed with chunks': (r) => r.ok && r.chunkCount > 0,
                    'receipt present and schema valid': (r) => validateReceiptFields(r.receipt, sid),
                    'SHA-256 response_hash matches streamed text': (r) =>
                        r.receipt !== null && computedHash === r.receipt.response_hash,
                });
                recordCheckResult(ok);
            });
        }

        if (useHttp()) {
            const cachePrompt = `${lowQ.prompt} [qa-cache-warm:${runId}]`;
            const first = callHttpStream('anon_qa_1', `qa_cache_1_${runId}`, cachePrompt);
            sleep(2);
            const second = callHttpStream('anon_qa_1', `qa_cache_2_${runId}`, cachePrompt);
            group('TC-RES-02 Deterministic Semantic Cache Hit HTTP', () => {
                const ok = check({}, {
                    'warm call succeeded with receipt': () =>
                        first.res.status === 200 && first.parsed.hasSseData && first.parsed.receipt !== null,
                    'repeat call succeeded fast (<2.5s) from semantic cache': () =>
                        second.res.status === 200 &&
                        second.parsed.hasSseData &&
                        second.parsed.receipt === null &&
                        second.res.timings.duration < 2500,
                });
                recordCheckResult(ok);
            });
        }

        // TC-RES-03: Abrupt Disconnect / ISS-014 Zombie Stream Cancellation Probe
        const heavyQ = LOAD_QUESTIONS.find((q) => q.id === 'H002') || LOAD_QUESTIONS[LOAD_QUESTIONS.length - 1];
        if (useGrpc()) {
            const abortRes = await callGrpcStream(
                'anon_qa_1',
                `qa_zombie_${runId}`,
                `${heavyQ.prompt} [qa-abort:${runId}]`,
                null,
                '2s'
            );
            sleep(1);
            const followUp = await callGrpcStream(
                'anon_qa_1',
                `qa_post_abort_${runId}`,
                `Tìm khách sạn 4 sao ở Đà Lạt [qa-followup:${runId}]`,
                null,
                '90s'
            );
            group('TC-RES-03 Abrupt Disconnect & Recovery gRPC (ISS-014)', () => {
                const ok = check({}, {
                    'short-timeout stream aborted or finished safely': () =>
                        abortRes.error !== null || abortRes.ok === true,
                    'server remains healthy on follow-up stream': () =>
                        followUp.ok && followUp.chunkCount > 0,
                });
                recordCheckResult(ok);
            });
        }
    }

    // ────────────────────────────────────────────────────────────
    // SUITE 4: STATEFUL MULTI-TURN CONVERSATION (Redis + RabbitMQ)
    // ────────────────────────────────────────────────────────────
    if (runEnabled('multiturn') && MULTI_TURN_FLOWS.length > 0) {
        const flow = MULTI_TURN_FLOWS[0];
        const statefulUser = `qa_stateful_user_${runId}`;
        const statefulSession = `qa_mt_${flow.id}_${runId}`;

        for (const t of flow.turns) {
            if (useGrpc()) {
                const gTurn = await callGrpcStream(statefulUser, statefulSession, t.prompt, null, '120s');
                group(`TC-RES-04 Multi-Turn gRPC (${flow.id} Turn ${t.turn})`, () => {
                    const ok = check(gTurn, {
                        'turn completed with non-empty text': (r) => r.ok && r.fullText.trim().length > 20,
                        'no CJK drift': (r) => !containsUnexpectedCjk(r.fullText, flow.expected_language),
                    });
                    recordCheckResult(ok);
                });
            } else if (useHttp()) {
                const hTurn = callHttpStream(statefulUser, statefulSession, t.prompt, null, '120s');
                group(`TC-RES-04 Multi-Turn HTTP (${flow.id} Turn ${t.turn})`, () => {
                    const ok = check(hTurn.res, {
                        'status is 200': (r) => r.status === 200,
                        'turn completed with non-empty text': () => hTurn.parsed.fullText.trim().length > 20,
                        'no CJK drift': () => !containsUnexpectedCjk(hTurn.parsed.fullText, flow.expected_language),
                    });
                    recordCheckResult(ok);
                });
            }
            sleep(1);
        }
    }
}

export function teardown() {
    console.log(`
╔══════════════════════════════════════════════════════════╗
║     Travel Assistant — Functional QA E2E Complete        ║
╠══════════════════════════════════════════════════════════╣
║  Protocol : ${PROTOCOL.padEnd(44)}║
║  Suite    : ${SUITE.padEnd(44)}║
║  Note     : Check grpc_active_streams == 0 on Prometheus ║
╚══════════════════════════════════════════════════════════╝
    `);
}

function collectGroupChecks(grp, out = []) {
    if (!grp) return out;
    if (grp.checks) {
        for (const c of grp.checks) {
            out.push({ group: grp.name || 'root', name: c.name, passes: c.passes, fails: c.fails });
        }
    }
    if (grp.groups) {
        for (const child of grp.groups) {
            collectGroupChecks(child, out);
        }
    }
    return out;
}

export function handleSummary(data) {
    const ts = getFormattedTimestamp();
    const checksList = collectGroupChecks(data.root_group, []);
    const totalPass = checksList.reduce((acc, c) => acc + c.passes, 0);
    const totalFail = checksList.reduce((acc, c) => acc + c.fails, 0);
    const now = new Date().toLocaleString('vi-VN', { timeZone: 'Asia/Ho_Chi_Minh' });

    const rows = checksList
        .map((c) => {
            const badge = c.fails === 0
                ? '<span style="background:#dcfce7;color:#166534;padding:3px 8px;border-radius:4px;font-weight:600;">PASS</span>'
                : '<span style="background:#fee2e2;color:#991b1b;padding:3px 8px;border-radius:4px;font-weight:600;">FAIL</span>';
            return `<tr><td>${c.group}</td><td>${c.name}</td><td style="text-align:center;">${c.passes}</td><td style="text-align:center;">${c.fails}</td><td style="text-align:center;">${badge}</td></tr>`;
        })
        .join('');

    const html = `<!DOCTYPE html>
<html lang="vi">
<head><meta charset="UTF-8"><title>QA Functional E2E Report</title>
<style>body{font-family:sans-serif;background:#f8fafc;color:#1e293b;padding:24px}.box{max-width:1100px;margin:0 auto;background:#fff;padding:28px;border-radius:10px;box-shadow:0 2px 6px rgba(0,0,0,.08)}table{width:100%;border-collapse:collapse;font-size:14px}th,td{padding:10px 12px;border-bottom:1px solid #e2e8f0;text-align:left}th{background:#f1f5f9}</style>
</head>
<body><div class="box">
<h1>🧪 QA Functional, Guardrail, Negative &amp; Resilience Report</h1>
<p>Thời gian: <strong>${now}</strong> | Protocol: <strong>${PROTOCOL}</strong> | Suite: <strong>${SUITE}</strong> | Passes: <strong>${totalPass}</strong> | Fails: <strong style="color:${totalFail ? '#ef4444' : '#10b981'}">${totalFail}</strong></p>
<table><thead><tr><th>Test Group</th><th>Assertion</th><th>Pass</th><th>Fail</th><th>Status</th></tr></thead><tbody>${rows}</tbody></table>
</div></body></html>`;

    const json = JSON.stringify(data, null, 2);
    return {
        [`${REPORT_DIR}/functional_e2e_${ts}.html`]: html,
        [`${REPORT_DIR}/functional_e2e_${ts}.json`]: json,
        [`${REPORT_DIR}/latest_functional_e2e.html`]: html,
        [`${REPORT_DIR}/latest_functional_e2e.json`]: json,
    };
}

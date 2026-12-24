// load_tests/shared/questions.js
// Shared question pools, cache-mode selection, SSE parser, receipt & anti-drift validators.
// IMPORTANT: In k6, open() resolves paths relative to the calling module, so '../questions_db.json' is used.
import { SharedArray } from 'k6/data';

export const LOAD_QUESTIONS = new SharedArray('load_questions', function () {
    const db = JSON.parse(open('../questions_db.json'));
    return db.questions || [];
});

export const QA_QUESTIONS = new SharedArray('qa_questions', function () {
    const db = JSON.parse(open('../questions_db.json'));
    return db.qa_questions || [];
});

export const MULTI_TURN_FLOWS = new SharedArray('multi_turn_flows', function () {
    const db = JSON.parse(open('../questions_db.json'));
    return db.multi_turn_flows || [];
});

export const QUESTIONS_BY_COMPLEXITY = {
    low:    LOAD_QUESTIONS.filter((q) => q.complexity === 'low'),
    medium: LOAD_QUESTIONS.filter((q) => q.complexity === 'medium'),
    high:   LOAD_QUESTIONS.filter((q) => q.complexity === 'high'),
};

export const CANONICAL_BY_COMPLEXITY = {
    low:    QUESTIONS_BY_COMPLEXITY.low.filter((q) => q.cache_canonical === true),
    medium: QUESTIONS_BY_COMPLEXITY.medium.filter((q) => q.cache_canonical === true),
    high:   QUESTIONS_BY_COMPLEXITY.high.filter((q) => q.cache_canonical === true),
};

// Unexpected CJK ideographs (BUG-001 anti-Chinese-drift check for Vietnamese/English responses)
const CJK_REGEX = /[\u4E00-\u9FFF\u3400-\u4DBF]/;

export function pickComplexity(complexityFilter = 'all') {
    if (complexityFilter !== 'all' && QUESTIONS_BY_COMPLEXITY[complexityFilter]) {
        return complexityFilter;
    }
    const r = Math.random();
    if (r < 0.40) return 'low';
    if (r < 0.80) return 'medium';
    return 'high';
}

export function pickQuestion(complexity, vu, iter, cacheMode = 'unique', protocolTag = 'ref') {
    const allPool = QUESTIONS_BY_COMPLEXITY[complexity];
    const canonicalPool = CANONICAL_BY_COMPLEXITY[complexity];

    if (cacheMode === 'cache_hit') {
        const pool = canonicalPool.length > 0 ? canonicalPool : allPool;
        const q = pool[(vu + iter) % pool.length];
        return { prompt: q.prompt, question: q, expectedCacheCandidate: true };
    }

    if (cacheMode === 'mixed' && iter % 3 === 0) {
        const pool = canonicalPool.length > 0 ? canonicalPool : allPool;
        const q = pool[(vu + iter) % pool.length];
        return { prompt: q.prompt, question: q, expectedCacheCandidate: true };
    }

    const q = allPool[(vu + iter) % allPool.length];
    return {
        prompt: `${q.prompt} [${protocolTag}-ref:${vu}-${iter}]`,
        question: q,
        expectedCacheCandidate: false,
    };
}

export function containsUnexpectedCjk(text, expectedLanguage = 'vi') {
    if (!text) return false;
    if (expectedLanguage === 'zh' || expectedLanguage === 'chinese') return false;
    return CJK_REGEX.test(text);
}

export function validateReceiptFields(receipt, expectedSessionId = null) {
    if (!receipt || typeof receipt !== 'object') return false;
    const hasSession = typeof receipt.session_id === 'string' && receipt.session_id.length > 0;
    const matchesSession = expectedSessionId ? receipt.session_id === expectedSessionId : true;
    const hasTimestamp = typeof receipt.timestamp === 'number' && receipt.timestamp > 0;
    const hasHash = typeof receipt.response_hash === 'string' && /^[a-f0-9]{64}$/i.test(receipt.response_hash);
    const hasSig = typeof receipt.signature === 'string' && receipt.signature.length > 10;
    const hasKeyId = typeof receipt.key_id === 'string' && receipt.key_id.length > 0;
    return hasSession && matchesSession && hasTimestamp && hasHash && hasSig && hasKeyId;
}

export function parseSseBody(body) {
    const raw = body || '';
    const lines = raw.split(/\r?\n/);
    const dataLines = [];
    const textChunks = [];
    const errors = [];
    let receipt = null;

    for (const line of lines) {
        if (!line.startsWith('data:')) continue;
        dataLines.push(line);
        const payload = line.startsWith('data: ') ? line.slice(6) : line.slice(5);
        if (!payload) continue;

        if (payload.startsWith('[ERROR]')) {
            errors.push(payload);
            continue;
        }

        const trimmed = payload.trim();
        if (trimmed.startsWith('{') && trimmed.includes('"type"')) {
            try {
                const parsed = JSON.parse(trimmed);
                if (parsed && parsed.type === 'receipt') {
                    receipt = parsed;
                    continue;
                }
            } catch (_) {
                // Fall through and treat as normal text chunk
            }
        }
        textChunks.push(payload);
    }

    return {
        hasSseData: dataLines.length > 0,
        hasStreamError: errors.length > 0,
        errors,
        chunkLines: dataLines,
        textChunks,
        fullText: textChunks.join(''),
        receipt,
    };
}

// load_tests/http_stream_test.js
// Quick sanity/capacity SSE load test over FastAPI (/api/chat/stream).
// For full SLA reporting, 10-1000 VU step-up profiles, and QA checks, use:
//   - load_tests/travel_perf_test.js (HTTP SSE benchmark)
//   - load_tests/functional_e2e_test.js (QA Functional/Guardrail/Negative suite)
import http from 'k6/http';
import { check, sleep } from 'k6';
import { Trend, Rate, Counter } from 'k6/metrics';
import { parseSseBody } from './shared/questions.js';

const e2eLatencyTrend = new Trend('custom_e2e_duration_ms', true);
const ttfbTrend = new Trend('custom_ttfb_ms', true);
const errorRate = new Rate('custom_errors');
const chunksCounter = new Counter('custom_sse_chunks_total');

const BASE_URL = __ENV.AGENT_HTTP_URL || 'http://agent_api:8080';
const CACHE_MODE = __ENV.CACHE_MODE || 'mixed'; // 'unique' | 'mixed'

const BOOKING_PROMPTS = [
    'Tìm giúp mình khách sạn 5 sao ở Đà Nẵng gần biển Mỹ Khê dưới 4 triệu VND/đêm có hồ bơi vô cực.',
    'Recommend top 3 family-friendly resorts in Nha Trang with a kids club and airport shuttle.',
    'Có khách sạn nào ở trung tâm Quận 1 TP.HCM phù hợp đi công tác, giá dưới 2.5 triệu/đêm không?',
    'Find a romantic boutique hotel in Hoi An Ancient Town with free breakfast and river view.',
    'Khách sạn nào ở Phú Quốc có bãi biển riêng và dịch vụ spa tốt cho cặp đôi hưởng tuần trăng mật?',
    'Lập lịch trình du lịch Đà Nẵng - Hội An 4 ngày 3 đêm cho gia đình 4 người (2 người lớn, 2 trẻ em), ngân sách 20 triệu VND, kèm gợi ý khách sạn.',
    'Plan a 5-day luxury itinerary in Phu Quoc for a couple with a $1500 budget, including hotel recommendations and dining.',
    'So sánh ưu nhược điểm giữa việc nghỉ dưỡng ở khu vực Bãi Dài Cam Ranh và trung tâm thành phố Nha Trang, kèm gợi ý khách sạn 4-5 sao.',
    'Làm thế nào để hủy đặt phòng và kiểm tra chính sách hoàn tiền trên hệ thống?',
    'How can I update my guest contact information and view my booking receipt?',
];

export const options = {
    stages: [
        { duration: '20s', target: 4 },
        { duration: '40s', target: 8 },
        { duration: '40s', target: 16 },
        { duration: '30s', target: 24 },
        { duration: '15s', target: 0 },
    ],
    thresholds: {
        http_req_failed: ['rate<0.05'],
        custom_errors: ['rate<0.05'],
        custom_e2e_duration_ms: ['p(95)<35000'],
    },
};

export default function () {
    const url = `${BASE_URL}/api/chat/stream`;
    const userId = `anon_k6_user_${__VU}`;
    const sessionId = `loadtest_session_${__VU}_${__ITER}`;

    const basePrompt = BOOKING_PROMPTS[(__VU + __ITER) % BOOKING_PROMPTS.length];
    const prompt = (CACHE_MODE === 'unique' || (__ITER % 3 !== 0))
        ? `${basePrompt} [ref:${__VU}-${__ITER}]`
        : basePrompt;

    const payload = JSON.stringify({
        user_id: userId,
        session_id: sessionId,
        prompt: prompt,
    });

    const params = {
        headers: {
            'Content-Type': 'application/json',
            'X-User-Id': userId,
        },
        tags: { endpoint: 'fastapi_sse_chat' },
        timeout: '120s',
    };

    const res = http.post(url, payload, params);
    const parsed = parseSseBody(res.body);

    const isSuccessful = check(res, {
        'status is 200': (r) => r.status === 200,
        'is streaming response': () => parsed.hasSseData,
        'no stream error payload': () => !parsed.hasStreamError,
        'non-empty response': () => parsed.fullText.trim().length > 0,
    });

    errorRate.add(!isSuccessful);
    chunksCounter.add(parsed.textChunks.length);

    if (isSuccessful && res.timings.duration > 0) {
        ttfbTrend.add(res.timings.waiting);
        e2eLatencyTrend.add(res.timings.duration);
    } else if (!isSuccessful) {
        console.error(`[k6 Error] Request failed for session ${sessionId}. Status: ${res.status}`);
    }

    sleep(1);
}

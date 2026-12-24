// load_tests/shared/config.js
// Centralized env validation, profile-aware SLA calibration, and k6 options builder.
import { resolveProfile } from './profiles.js';

const VALID_CACHE_MODES = new Set(['unique', 'mixed', 'cache_hit']);
const VALID_COMPLEXITIES = new Set(['all', 'low', 'medium', 'high']);
const VALID_AUTH_MODES = new Set(['anonymous', 'stateful']);

export function loadConfig(protocol, env = __ENV) {
    const requestedProfile = env.STAGE_PROFILE || 'stepup';
    const resolved = resolveProfile(requestedProfile);
    if (resolved.isUnknown) {
        console.warn(
            `[CONFIG WARNING] Unknown STAGE_PROFILE='${requestedProfile}'. Falling back to 'stepup'.`
        );
    }

    // Defensive typo guard: Vòng 2 used -e CACHED_MODE=mixed instead of CACHE_MODE=mixed
    let rawCacheMode = env.CACHE_MODE;
    let cacheTypoDetected = false;
    if (!rawCacheMode && env.CACHED_MODE) {
        rawCacheMode = env.CACHED_MODE;
        cacheTypoDetected = true;
        console.warn(
            `[CONFIG WARNING] Detected deprecated/typo env var CACHED_MODE='${env.CACHED_MODE}'. ` +
            `Did you mean CACHE_MODE? Honoring '${rawCacheMode}' as fallback.`
        );
    }
    const cacheMode = VALID_CACHE_MODES.has(rawCacheMode) ? rawCacheMode : 'unique';
    if (rawCacheMode && !VALID_CACHE_MODES.has(rawCacheMode)) {
        console.warn(
            `[CONFIG WARNING] Invalid CACHE_MODE='${rawCacheMode}' (valid: unique|mixed|cache_hit). Using 'unique'.`
        );
    }

    const rawComplexity = env.COMPLEXITY_FILTER || 'all';
    const complexityFilter = VALID_COMPLEXITIES.has(rawComplexity) ? rawComplexity : 'all';
    if (!VALID_COMPLEXITIES.has(rawComplexity)) {
        console.warn(
            `[CONFIG WARNING] Invalid COMPLEXITY_FILTER='${rawComplexity}'. Using 'all'.`
        );
    }

    const rawAuthMode = env.AUTH_MODE || 'anonymous';
    const authMode = VALID_AUTH_MODES.has(rawAuthMode) ? rawAuthMode : 'anonymous';
    if (!VALID_AUTH_MODES.has(rawAuthMode)) {
        console.warn(
            `[CONFIG WARNING] Invalid AUTH_MODE='${rawAuthMode}' (valid: anonymous|stateful). Using 'anonymous'.`
        );
    }

    const defaultTimeout = protocol === 'grpc' ? '180s' : '300s';
    const streamTimeout = env.STREAM_TIMEOUT || defaultTimeout;

    const rawThinkScale = parseFloat(env.THINK_TIME_SCALE || '1.0');
    const thinkTimeScale = Number.isFinite(rawThinkScale) && rawThinkScale >= 0 ? rawThinkScale : 1.0;

    return {
        protocol,
        stageProfile: requestedProfile,
        canonicalProfile: resolved.canonicalName,
        profileCategory: resolved.meta.category,
        profileDescription: resolved.meta.description,
        stages: resolved.stages,
        gracefulRampDown: resolved.meta.gracefulRampDown,
        gracefulStop: resolved.meta.gracefulStop,
        cacheMode,
        cacheTypoDetected,
        complexityFilter,
        authMode,
        streamTimeout,
        thinkTimeScale,
        reportDir: env.REPORT_DIR || '/load_tests/reports',
        httpBaseUrl: env.AGENT_HTTP_URL || 'http://agent_api:8080',
        grpcHost: env.AGENT_GRPC_HOST || 'agent_grpc:50051',
    };
}

export function buildThresholds(protocol, cfg) {
    const category = cfg.profileCategory;
    const filter = cfg.complexityFilter;
    const isTight = category === 'sanity' || category === 'baseline' || category === 'cache';
    const isStress = category === 'stress';

    const includeTier = (tier) => filter === 'all' || filter === tier;

    if (protocol === 'grpc') {
        if (isStress) {
            // Stress profiles explore physical breaking point on 1x RTX 3090 (avoid false baseline failures)
            const th = {
                travel_grpc_error_rate:             ['rate<0.15'],
                travel_grpc_e2e_ms_all:             ['p(95)<90000'],
                travel_grpc_receipt_rate:           ['rate>0.95'],
                travel_grpc_receipt_integrity_rate: ['rate>0.99'],
                travel_grpc_drift_rate:             ['rate<0.02'],
            };
            if (includeTier('low'))    th.travel_grpc_e2e_ms_low    = ['p(95)<35000'];
            if (includeTier('medium')) th.travel_grpc_e2e_ms_medium = ['p(95)<60000'];
            if (includeTier('high'))   th.travel_grpc_e2e_ms_high   = ['p(95)<90000'];
            return th;
        }

        if (isTight) {
            const th = {
                travel_grpc_error_rate:             ['rate<0.02'],
                travel_grpc_e2e_ms_all:             ['p(95)<35000'],
                travel_grpc_receipt_rate:           ['rate>0.95'],
                travel_grpc_receipt_integrity_rate: ['rate>0.99'],
                travel_grpc_drift_rate:             ['rate<0.01'],
            };
            if (includeTier('low')) {
                th.travel_grpc_e2e_ms_low  = ['p(50)<4000', 'p(95)<10000'];
                th.travel_grpc_ttft_ms_low = ['p(95)<2500'];
            }
            if (includeTier('medium')) {
                th.travel_grpc_e2e_ms_medium  = ['p(50)<10000', 'p(95)<25000'];
                th.travel_grpc_ttft_ms_medium = ['p(95)<6000'];
            }
            if (includeTier('high')) {
                th.travel_grpc_e2e_ms_high  = ['p(95)<45000'];
                th.travel_grpc_ttft_ms_high = ['p(95)<12000'];
            }
            return th;
        }

        // Capacity / Endurance / Spike (stepup, soak, spike)
        const th = {
            travel_grpc_error_rate:             ['rate<0.05'],
            travel_grpc_e2e_ms_all:             ['p(95)<45000'],
            travel_grpc_receipt_rate:           ['rate>0.95'],
            travel_grpc_receipt_integrity_rate: ['rate>0.99'],
            travel_grpc_drift_rate:             ['rate<0.01'],
        };
        if (includeTier('low')) {
            th.travel_grpc_e2e_ms_low  = ['p(50)<5000', 'p(95)<12000'];
            th.travel_grpc_ttft_ms_low = ['p(95)<3000'];
        }
        if (includeTier('medium')) {
            th.travel_grpc_e2e_ms_medium  = ['p(50)<12000', 'p(95)<25000'];
            th.travel_grpc_ttft_ms_medium = ['p(95)<8000'];
        }
        if (includeTier('high')) {
            th.travel_grpc_e2e_ms_high  = ['p(95)<50000'];
            th.travel_grpc_ttft_ms_high = ['p(95)<15000'];
        }
        return th;
    }

    // HTTP SSE thresholds
    if (isStress) {
        const th = {
            http_req_failed:        ['rate<0.15'],
            travel_error_rate:      ['rate<0.15'],
            travel_e2e_ms_all:      ['p(95)<90000'],
            travel_http_receipt_rate: ['rate>0.95'],
            travel_http_drift_rate: ['rate<0.02'],
        };
        if (includeTier('low'))    th.travel_e2e_ms_low    = ['p(95)<35000'];
        if (includeTier('medium')) th.travel_e2e_ms_medium = ['p(95)<60000'];
        if (includeTier('high'))   th.travel_e2e_ms_high   = ['p(95)<90000'];
        return th;
    }

    if (isTight) {
        const th = {
            http_req_failed:          ['rate<0.02'],
            travel_error_rate:        ['rate<0.02'],
            travel_e2e_ms_all:        ['p(95)<35000'],
            travel_http_receipt_rate: ['rate>0.95'],
            travel_http_drift_rate:   ['rate<0.01'],
        };
        if (includeTier('low')) {
            th.travel_e2e_ms_low   = ['p(50)<4000', 'p(95)<10000'];
            th.travel_ttfb_ms_low  = ['p(95)<2500'];
        }
        if (includeTier('medium')) {
            th.travel_e2e_ms_medium  = ['p(50)<10000', 'p(95)<25000'];
            th.travel_ttfb_ms_medium = ['p(95)<6000'];
        }
        if (includeTier('high')) {
            th.travel_e2e_ms_high  = ['p(95)<45000'];
            th.travel_ttfb_ms_high = ['p(95)<12000'];
        }
        return th;
    }

    const th = {
        http_req_failed:          ['rate<0.05'],
        travel_error_rate:        ['rate<0.05'],
        travel_e2e_ms_all:        ['p(95)<45000'],
        travel_http_receipt_rate: ['rate>0.95'],
        travel_http_drift_rate:   ['rate<0.01'],
    };
    if (includeTier('low')) {
        th.travel_e2e_ms_low   = ['p(50)<5000', 'p(95)<12000'];
        th.travel_ttfb_ms_low  = ['p(95)<3000'];
    }
    if (includeTier('medium')) {
        th.travel_e2e_ms_medium  = ['p(50)<12000', 'p(95)<25000'];
        th.travel_ttfb_ms_medium = ['p(95)<8000'];
    }
    if (includeTier('high')) {
        th.travel_e2e_ms_high  = ['p(95)<50000'];
        th.travel_ttfb_ms_high = ['p(95)<15000'];
    }
    return th;
}

export function buildOptions(protocol, cfg) {
    return {
        scenarios: {
            load: {
                executor: 'ramping-vus',
                startVUs: 0,
                stages: cfg.stages,
                gracefulRampDown: cfg.gracefulRampDown,
                gracefulStop: cfg.gracefulStop,
            },
        },
        thresholds: buildThresholds(protocol, cfg),
        tags: {
            test_profile: cfg.canonicalProfile,
            test_category: cfg.profileCategory,
            cache_mode: cfg.cacheMode,
            auth_mode: cfg.authMode,
            complexity_filter: cfg.complexityFilter,
            protocol,
        },
    };
}

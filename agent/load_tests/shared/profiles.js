// load_tests/shared/profiles.js
// Standardized k6 VU stage profiles & metadata for Travel Assistant System.

export const PROFILE_METADATA = {
    smoke: {
        canonicalName: 'smoke',
        category: 'sanity',
        description: 'Quick 90s sanity verification (3 VUs) before larger load runs',
        gracefulRampDown: '30s',
        gracefulStop: '45s',
    },
    baseline: {
        canonicalName: 'baseline',
        category: 'baseline',
        description: 'Single RTX 3090 baseline calibration (10 VUs steady for 3m)',
        gracefulRampDown: '45s',
        gracefulStop: '60s',
    },
    cache_warm: {
        canonicalName: 'cache_warm',
        category: 'cache',
        description: 'Warm canonical queries and measure Semantic Cache hit latency/throughput',
        gracefulRampDown: '30s',
        gracefulStop: '45s',
    },
    stepup: {
        canonicalName: 'stepup',
        category: 'capacity',
        description: 'Standard capacity staircase: 10 → 50 → 100 → 200 VUs (~17m)',
        gracefulRampDown: '60s',
        gracefulStop: '90s',
    },
    stepup_heavy: {
        canonicalName: 'stepup_heavy',
        category: 'stress',
        description: 'High-scale stress staircase: 300 → 500 → 700 → 1000 VUs (~18m)',
        gracefulRampDown: '60s',
        gracefulStop: '90s',
    },
    stress_300: {
        canonicalName: 'stress_300',
        category: 'stress',
        description: 'Sustained 300 concurrent VUs (~6m)',
        gracefulRampDown: '60s',
        gracefulStop: '90s',
    },
    stress_500: {
        canonicalName: 'stress_500',
        category: 'stress',
        description: 'Sustained 500 concurrent VUs (~7m)',
        gracefulRampDown: '60s',
        gracefulStop: '90s',
    },
    stress_700: {
        canonicalName: 'stress_700',
        category: 'stress',
        description: 'Sustained 700 concurrent VUs (~8m)',
        gracefulRampDown: '60s',
        gracefulStop: '90s',
    },
    stress_1000: {
        canonicalName: 'stress_1000',
        category: 'stress',
        description: 'Sustained 1000 concurrent VUs (~9m)',
        gracefulRampDown: '60s',
        gracefulStop: '90s',
    },
    soak: {
        canonicalName: 'soak',
        category: 'endurance',
        description: '30-minute sustained 50 VUs endurance test (memory leaks, Redis/RabbitMQ stability)',
        gracefulRampDown: '60s',
        gracefulStop: '90s',
    },
    spike: {
        canonicalName: 'spike',
        category: 'spike',
        description: 'Instantaneous burst 5 → 200 VUs in 10s + auto-recovery',
        gracefulRampDown: '60s',
        gracefulStop: '90s',
    },
};

export const STAGE_PROFILES = {
    // Quick smoke — verify system before real test
    smoke: [
        { duration: '1m',  target: 3 },
        { duration: '30s', target: 0 },
    ],
    // Single-GPU baseline calibration
    baseline: [
        { duration: '1m', target: 10 },
        { duration: '3m', target: 10 },
        { duration: '1m', target: 0 },
    ],
    // Dedicated Semantic Cache verification profile
    cache_warm: [
        { duration: '30s', target: 5 },
        { duration: '1m',  target: 15 },
        { duration: '30s', target: 0 },
    ],
    // Main target: 10 → 50 → 100 → 200 VU step-up (~17m)
    stepup: [
        { duration: '2m', target: 10 },
        { duration: '1m', target: 10 },
        { duration: '3m', target: 50 },
        { duration: '1m', target: 50 },
        { duration: '3m', target: 100 },
        { duration: '1m', target: 100 },
        { duration: '3m', target: 200 },
        { duration: '1m', target: 200 },
        { duration: '2m', target: 0 },
    ],
    // Extreme Step-up: 300 → 500 → 700 → 1000 VU step-up (~18m)
    stepup_heavy: [
        { duration: '2m', target: 300 },
        { duration: '2m', target: 300 },
        { duration: '2m', target: 500 },
        { duration: '2m', target: 500 },
        { duration: '2m', target: 700 },
        { duration: '2m', target: 700 },
        { duration: '2m', target: 1000 },
        { duration: '2m', target: 1000 },
        { duration: '2m', target: 0 },
    ],
    // Dedicated Cases: 300, 500, 700, 1000 Concurrent Users (VUs)
    stress_300: [
        { duration: '1m30s', target: 300 },
        { duration: '3m30s', target: 300 },
        { duration: '1m',    target: 0 },
    ],
    stress_500: [
        { duration: '2m', target: 500 },
        { duration: '4m', target: 500 },
        { duration: '1m', target: 0 },
    ],
    stress_700: [
        { duration: '2m30s', target: 700 },
        { duration: '4m',    target: 700 },
        { duration: '1m30s', target: 0 },
    ],
    stress_1000: [
        { duration: '3m', target: 1000 },
        { duration: '4m', target: 1000 },
        { duration: '2m', target: 0 },
    ],
    // 30-minute sustained load at 50 VUs — detect memory leaks, Redis OOM
    soak: [
        { duration: '2m',  target: 50 },
        { duration: '26m', target: 50 },
        { duration: '2m',  target: 0 },
    ],
    // Spike: instant ramp to 200 VUs — test auto-recovery
    spike: [
        { duration: '30s', target: 5 },
        { duration: '10s', target: 200 },
        { duration: '3m',  target: 200 },
        { duration: '30s', target: 5 },
        { duration: '1m',  target: 0 },
    ],
};

// Backward-compatible aliases for CLI usage
STAGE_PROFILES['300']         = STAGE_PROFILES.stress_300;
STAGE_PROFILES['vu300']       = STAGE_PROFILES.stress_300;
STAGE_PROFILES['vu_300']      = STAGE_PROFILES.stress_300;

STAGE_PROFILES['500']         = STAGE_PROFILES.stress_500;
STAGE_PROFILES['vu500']       = STAGE_PROFILES.stress_500;
STAGE_PROFILES['vu_500']      = STAGE_PROFILES.stress_500;

STAGE_PROFILES['700']         = STAGE_PROFILES.stress_700;
STAGE_PROFILES['vu700']       = STAGE_PROFILES.stress_700;
STAGE_PROFILES['vu_700']      = STAGE_PROFILES.stress_700;

STAGE_PROFILES['1000']        = STAGE_PROFILES.stress_1000;
STAGE_PROFILES['vu1000']      = STAGE_PROFILES.stress_1000;
STAGE_PROFILES['vu_1000']     = STAGE_PROFILES.stress_1000;

STAGE_PROFILES['stepup_1k']   = STAGE_PROFILES.stepup_heavy;
STAGE_PROFILES['stepup_1000'] = STAGE_PROFILES.stepup_heavy;

const ALIAS_TO_CANONICAL = {
    '300':         'stress_300',
    'vu300':       'stress_300',
    'vu_300':      'stress_300',
    '500':         'stress_500',
    'vu500':       'stress_500',
    'vu_500':      'stress_500',
    '700':         'stress_700',
    'vu700':       'stress_700',
    'vu_700':      'stress_700',
    '1000':        'stress_1000',
    'vu1000':      'stress_1000',
    'vu_1000':     'stress_1000',
    'stepup_1k':   'stepup_heavy',
    'stepup_1000': 'stepup_heavy',
};

export function resolveProfile(profileName) {
    const raw = (profileName || 'stepup').trim();
    if (STAGE_PROFILES[raw]) {
        const canonicalName = ALIAS_TO_CANONICAL[raw] || raw;
        return {
            canonicalName,
            stages: STAGE_PROFILES[raw],
            meta: PROFILE_METADATA[canonicalName] || PROFILE_METADATA.stepup,
            isUnknown: false,
        };
    }
    return {
        canonicalName: 'stepup',
        stages: STAGE_PROFILES.stepup,
        meta: PROFILE_METADATA.stepup,
        isUnknown: true,
    };
}

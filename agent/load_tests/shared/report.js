// load_tests/shared/report.js
// Unified HTML + JSON report generator for HTTP SSE, gRPC Streaming, and Functional QA runs.

export function getFormattedTimestamp() {
    const d = new Date();
    const pad = (n) => String(n).padStart(2, '0');
    return (
        `${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}_` +
        `${pad(d.getHours())}${pad(d.getMinutes())}${pad(d.getSeconds())}`
    );
}

export function formatMs(val) {
    if (val === undefined || val === null || Number.isNaN(val)) return 'N/A';
    if (val < 1000) return `${val.toFixed(1)} ms`;
    return `${(val / 1000).toFixed(2)} s`;
}

export function getVal(metric, key, fallback = 0) {
    if (!metric || !metric.values) return fallback;
    return metric.values[key] !== undefined ? metric.values[key] : fallback;
}

export function generateHtmlReport(data, meta) {
    const m = data.metrics || {};
    const isGrpc = meta.protocol === 'grpc';
    const prefix = isGrpc ? 'travel_grpc' : 'travel';
    const ttftPrefix = isGrpc ? 'travel_grpc_ttft' : 'travel_ttfb';
    const now = new Date().toLocaleString('vi-VN', { timeZone: 'Asia/Ho_Chi_Minh' });

    const lowCount    = getVal(m[`${prefix}_requests_low_total`], 'count', 0);
    const mediumCount = getVal(m[`${prefix}_requests_medium_total`], 'count', 0);
    const highCount   = getVal(m[`${prefix}_requests_high_total`], 'count', 0);
    const totalReqs   = lowCount + mediumCount + highCount || getVal(m.http_reqs, 'count', 0);

    const completedCount = getVal(m[`${prefix === 'travel_grpc' ? 'travel_grpc' : 'travel_http'}_completed_total`], 'count', 0);
    const goodputPct = totalReqs > 0 ? ((completedCount / totalReqs) * 100).toFixed(1) : '0.0';

    const errRate = (getVal(m[`${prefix}_error_rate`], 'rate', 0) * 100).toFixed(2);
    const timeoutRate = (getVal(m[`${prefix === 'travel_grpc' ? 'travel_grpc' : 'travel_http'}_timeout_rate`], 'rate', 0) * 100).toFixed(2);
    const cacheHitRate = (getVal(m[isGrpc ? 'travel_grpc_cache_hit_rate' : 'travel_cache_hit_rate'], 'rate', 0) * 100).toFixed(2);
    const receiptRate = (getVal(m[isGrpc ? 'travel_grpc_receipt_rate' : 'travel_http_receipt_rate'], 'rate', 0) * 100).toFixed(2);
    const receiptIntegrity = isGrpc
        ? (getVal(m.travel_grpc_receipt_integrity_rate, 'rate', 0) * 100).toFixed(2)
        : 'N/A (HTTP SSE)';
    const driftRate = (getVal(m[`${prefix === 'travel_grpc' ? 'travel_grpc' : 'travel_http'}_drift_rate`], 'rate', 0) * 100).toFixed(2);
    const totalChunks = getVal(m[isGrpc ? 'travel_grpc_chunks_total' : 'travel_sse_chunks_total'], 'count', 0);

    const runSec = (data.state && data.state.testRunDurationMs ? data.state.testRunDurationMs / 1000 : 0);
    const rps = runSec > 0 ? (totalReqs / runSec).toFixed(2) : getVal(m.http_reqs, 'rate', 0).toFixed(2);

    const tiers = [
        { label: 'Low (DirectInit / FAQ)',        key: `${prefix}_e2e_ms_low`,    ttft: `${ttftPrefix}_ms_low`,    count: lowCount },
        { label: 'Medium (Planner + ReAct)',      key: `${prefix}_e2e_ms_medium`, ttft: `${ttftPrefix}_ms_medium`, count: mediumCount },
        { label: 'High (Multi-city / Multi-tool)', key: `${prefix}_e2e_ms_high`,   ttft: `${ttftPrefix}_ms_high`,   count: highCount },
        { label: 'Total (All Completed Queries)', key: `${prefix}_e2e_ms_all`,    ttft: `${ttftPrefix}_ms_all`,    count: completedCount || totalReqs },
    ];

    let latencyRows = '';
    for (const t of tiers) {
        const metric = m[t.key];
        const ttftMetric = m[t.ttft];
        latencyRows += `
        <tr>
            <td><strong>${t.label}</strong></td>
            <td style="text-align: center;">${t.count}</td>
            <td style="text-align: right;">${formatMs(getVal(metric, 'med', null))}</td>
            <td style="text-align: right;">${formatMs(getVal(metric, 'p(90)', null))}</td>
            <td style="text-align: right; color: #2563eb; font-weight: bold;">${formatMs(getVal(metric, 'p(95)', null))}</td>
            <td style="text-align: right;">${formatMs(getVal(metric, 'avg', null))}</td>
            <td style="text-align: right;">${formatMs(getVal(ttftMetric, 'p(95)', null))}</td>
        </tr>`;
    }

    let thresholdRows = '';
    let passedCount = 0;
    let totalThresholds = 0;
    for (const [metricName, obj] of Object.entries(m)) {
        if (obj.thresholds) {
            for (const [thName, thObj] of Object.entries(obj.thresholds)) {
                totalThresholds += 1;
                if (thObj.ok) passedCount += 1;
                const statusBadge = thObj.ok
                    ? '<span class="badge pass">PASSED</span>'
                    : '<span class="badge fail">FAILED</span>';
                thresholdRows += `
                <tr>
                    <td><code>${metricName}</code></td>
                    <td><code>${thName}</code></td>
                    <td style="text-align: center;">${statusBadge}</td>
                </tr>`;
            }
        }
    }

    const titleProtocol = isGrpc ? 'gRPC Streaming (AgentService/StreamChat)' : 'HTTP SSE (/api/chat/stream)';

    return `<!DOCTYPE html>
<html lang="vi">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Báo Cáo Hiệu Năng ${isGrpc ? 'gRPC' : 'HTTP SSE'} — Travel Assistant System</title>
    <style>
        body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; background: #f8fafc; color: #1e293b; margin: 0; padding: 24px; line-height: 1.5; }
        .container { max-width: 1180px; margin: 0 auto; background: #fff; border-radius: 12px; box-shadow: 0 4px 6px -1px rgba(0,0,0,0.1); padding: 32px; }
        h1 { margin-top: 0; color: #0f172a; font-size: 24px; border-bottom: 2px solid #e2e8f0; padding-bottom: 12px; }
        .meta { color: #64748b; font-size: 13px; margin-bottom: 24px; display: flex; flex-wrap: wrap; gap: 10px; }
        .meta-item { background: #f1f5f9; padding: 6px 12px; border-radius: 6px; }
        .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(175px, 1fr)); gap: 14px; margin-bottom: 32px; }
        .card { background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px; padding: 16px; text-align: center; }
        .card-val { font-size: 24px; font-weight: 700; color: #0f172a; margin-top: 6px; }
        .card-sub { font-size: 12px; color: #64748b; margin-top: 4px; }
        .card-label { font-size: 11px; color: #64748b; text-transform: uppercase; letter-spacing: 0.5px; }
        h2 { font-size: 18px; color: #334155; margin-top: 28px; margin-bottom: 14px; }
        table { width: 100%; border-collapse: collapse; margin-bottom: 24px; font-size: 14px; }
        th, td { padding: 10px 14px; text-align: left; border-bottom: 1px solid #e2e8f0; }
        th { background: #f8fafc; color: #475569; font-weight: 600; }
        tr:hover { background: #f8fafc; }
        .badge { padding: 4px 8px; border-radius: 4px; font-size: 12px; font-weight: 600; }
        .badge.pass { background: #dcfce7; color: #166534; }
        .badge.fail { background: #fee2e2; color: #991b1b; }
        .footer { margin-top: 32px; font-size: 13px; color: #94a3b8; text-align: center; border-top: 1px solid #e2e8f0; padding-top: 16px; }
    </style>
</head>
<body>
    <div class="container">
        <h1>📊 Báo Cáo Hiệu Năng — ${titleProtocol}</h1>
        <div class="meta">
            <div class="meta-item">⏱️ Thời gian: <strong>${now}</strong></div>
            <div class="meta-item">🎯 Profile: <strong>${meta.canonicalProfile}</strong> (${meta.profileCategory})</div>
            <div class="meta-item">⚡ Cache Mode: <strong>${meta.cacheMode}</strong></div>
            <div class="meta-item">🔐 Auth Mode: <strong>${meta.authMode}</strong></div>
            <div class="meta-item">🧩 Filter: <strong>${meta.complexityFilter}</strong></div>
            <div class="meta-item">🌐 Target: <strong>${meta.target}</strong></div>
        </div>

        <div class="cards">
            <div class="card">
                <div class="card-label">Attempted / Completed</div>
                <div class="card-val">${totalReqs} / ${completedCount}</div>
                <div class="card-sub">Goodput: <strong>${goodputPct}%</strong></div>
            </div>
            <div class="card">
                <div class="card-label">Throughput</div>
                <div class="card-val">${rps} <span style="font-size: 13px; font-weight: normal;">req/s</span></div>
                <div class="card-sub">${totalChunks} chunks</div>
            </div>
            <div class="card">
                <div class="card-label">Error / Timeout Rate</div>
                <div class="card-val" style="color: ${Number(errRate) > 5 ? '#ef4444' : '#10b981'};">${errRate}%</div>
                <div class="card-sub">Timeouts: ${timeoutRate}%</div>
            </div>
            <div class="card">
                <div class="card-label">Semantic Cache Hit</div>
                <div class="card-val" style="color: #6366f1;">${cacheHitRate}%</div>
                <div class="card-sub">Mode: ${meta.cacheMode}</div>
            </div>
            <div class="card">
                <div class="card-label">Receipt (Cache-Miss)</div>
                <div class="card-val" style="color: #0ea5e9;">${receiptRate}%</div>
                <div class="card-sub">SHA-256 Integrity: ${receiptIntegrity}${isGrpc ? '%' : ''}</div>
            </div>
            <div class="card">
                <div class="card-label">CJK Drift Rate</div>
                <div class="card-val" style="color: ${Number(driftRate) > 1 ? '#ef4444' : '#10b981'};">${driftRate}%</div>
                <div class="card-sub">SLA Gates: ${passedCount}/${totalThresholds}</div>
            </div>
        </div>

        <h2>⏱️ Phân Tầng Độ Trễ (Chỉ tính trên Completed Requests)</h2>
        <table>
            <thead>
                <tr>
                    <th>Tầng Câu Hỏi (Complexity Tier)</th>
                    <th style="text-align: center;">Attempted</th>
                    <th style="text-align: right;">P50 (Median)</th>
                    <th style="text-align: right;">P90</th>
                    <th style="text-align: right;">P95 (SLA)</th>
                    <th style="text-align: right;">Trung Bình</th>
                    <th style="text-align: right;">${isGrpc ? 'TTFT P95' : 'TTFB P95'}</th>
                </tr>
            </thead>
            <tbody>
                ${latencyRows}
            </tbody>
        </table>

        <h2>🎯 Đánh Giá Tiêu Chuẩn SLA (${passedCount}/${totalThresholds} Passed)</h2>
        <table>
            <thead>
                <tr>
                    <th>Chỉ số (Metric)</th>
                    <th>Điều kiện cam kết SLA</th>
                    <th style="text-align: center;">Kết quả</th>
                </tr>
            </thead>
            <tbody>
                ${thresholdRows || '<tr><td colspan="3">Không có threshold được kích hoạt</td></tr>'}
            </tbody>
        </table>

        <div class="footer">
            Xuất tự động bởi <strong>k6 Travel Performance Test Engine v2</strong> — Travel Assistant System.<br/>
            Chạy <code>python agent/load_tests/export_system_metrics.py --protocol ${meta.protocol} --profile ${meta.canonicalProfile} --minutes 20</code> để tổng hợp 360° Prometheus + vLLM + QA Gates.
        </div>
    </div>
</body>
</html>`;
}

export function buildSummaryOutputs(data, meta) {
    const ts = getFormattedTimestamp();
    const reportDir = (meta.reportDir || '/load_tests/reports').replace(/\/+$/, '');
    const prefix = meta.protocol === 'grpc' ? 'grpc' : 'http';
    const htmlReport = generateHtmlReport(data, meta);
    const jsonReport = JSON.stringify(data, null, 2);

    return {
        [`${reportDir}/${prefix}_test_${ts}.html`]: htmlReport,
        [`${reportDir}/${prefix}_test_${ts}.json`]: jsonReport,
        [`${reportDir}/latest_${prefix}_test.html`]: htmlReport,
        [`${reportDir}/latest_${prefix}_test.json`]: jsonReport,
        '/load_tests/summary_report.html': htmlReport,
        '/load_tests/summary_report.json': jsonReport,
    };
}

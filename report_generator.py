"""
VoiceBot Report Generator — Rich HTML Quality Report
=====================================================
Generates a beautiful HTML report from autotester analysis results.

Usage:
  Called by autotester.py with --report flag
  Or standalone: python report_generator.py
"""

import json
import os
import sys
from datetime import datetime


def generate_html_report(agg_report, output_path=None):
    """Generate a rich HTML report from an AggregateReport object."""

    base_dir = os.path.dirname(os.path.abspath(__file__))
    reports_dir = os.path.join(base_dir, "autotester_reports")
    os.makedirs(reports_dir, exist_ok=True)

    if not output_path:
        ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        output_path = os.path.join(reports_dir, f"report_{ts}.html")

    # Build data
    calls = agg_report.per_call_reports
    avg_score = agg_report.avg_overall_score
    avg_latency = agg_report.avg_latency_ms
    total_calls = agg_report.total_calls
    systemic = agg_report.systemic_issues
    repeated = agg_report.top_repeated_phrases

    # Score color
    def score_color(s):
        if s >= 80: return "#22c55e"    # green
        if s >= 60: return "#eab308"    # yellow
        if s >= 40: return "#f97316"    # orange
        return "#ef4444"                 # red

    def grade(s):
        if s >= 80: return "A"
        if s >= 60: return "B"
        if s >= 40: return "C"
        return "D"

    def severity_badge(sev):
        colors = {"HIGH": "#ef4444", "MEDIUM": "#f97316", "LOW": "#3b82f6"}
        return f'<span style="background:{colors.get(sev,"#6b7280")};color:#fff;padding:2px 8px;border-radius:12px;font-size:11px;font-weight:600">{sev}</span>'

    # Generate latency histogram SVG
    all_latencies = []
    for r in calls:
        all_latencies.extend([l for l in r.raw_latencies if l > 0])

    latency_svg = ""
    if all_latencies:
        # Bucket latencies
        buckets = {"0-400": 0, "400-600": 0, "600-800": 0, "800-1000": 0, "1000-1200": 0, "1200+": 0}
        for l in all_latencies:
            if l < 400: buckets["0-400"] += 1
            elif l < 600: buckets["400-600"] += 1
            elif l < 800: buckets["600-800"] += 1
            elif l < 1000: buckets["800-1000"] += 1
            elif l < 1200: buckets["1000-1200"] += 1
            else: buckets["1200+"] += 1

        max_count = max(buckets.values()) if buckets.values() else 1
        bar_colors = ["#22c55e", "#84cc16", "#eab308", "#f97316", "#ef4444", "#dc2626"]
        bars = ""
        labels = ""
        for i, (label, count) in enumerate(buckets.items()):
            bar_h = (count / max_count) * 150 if max_count > 0 else 0
            x = 50 + i * 80
            bars += f'<rect x="{x}" y="{180-bar_h}" width="60" height="{bar_h}" fill="{bar_colors[i]}" rx="4" opacity="0.85"/>\n'
            bars += f'<text x="{x+30}" y="{175-bar_h}" text-anchor="middle" font-size="11" fill="#e2e8f0">{count}</text>\n'
            labels += f'<text x="{x+30}" y="200" text-anchor="middle" font-size="10" fill="#94a3b8">{label}</text>\n'

        latency_svg = f'''
        <svg width="580" height="220" viewBox="0 0 580 220">
            <text x="30" y="15" font-size="13" fill="#e2e8f0" font-weight="600">Response Latency Distribution (ms)</text>
            <line x1="45" y1="180" x2="540" y2="180" stroke="#475569" stroke-width="1"/>
            {bars}
            {labels}
        </svg>
        '''

    # Score gauge SVG
    def score_gauge_svg(score, label="Overall Quality"):
        angle = (score / 100) * 270 - 135
        color = score_color(score)
        # Draw arc
        import math
        start_angle = -225
        end_angle = start_angle + (score / 100) * 270
        r = 70
        cx, cy = 90, 95

        def polar_to_cart(cx, cy, r, angle_deg):
            angle_rad = math.radians(angle_deg)
            return cx + r * math.cos(angle_rad), cy + r * math.sin(angle_rad)

        # Background arc
        bg_start = polar_to_cart(cx, cy, r, start_angle)
        bg_end = polar_to_cart(cx, cy, r, start_angle + 270)

        # Score arc
        s_start = polar_to_cart(cx, cy, r, start_angle)
        s_end = polar_to_cart(cx, cy, r, end_angle)
        large_arc = 1 if (score / 100 * 270) > 180 else 0

        return f'''
        <svg width="180" height="180" viewBox="0 0 180 190">
            <path d="M {bg_start[0]},{bg_start[1]} A {r},{r} 0 1,1 {bg_end[0]},{bg_end[1]}"
                  fill="none" stroke="#334155" stroke-width="12" stroke-linecap="round"/>
            <path d="M {s_start[0]},{s_start[1]} A {r},{r} 0 {large_arc},1 {s_end[0]},{s_end[1]}"
                  fill="none" stroke="{color}" stroke-width="12" stroke-linecap="round"/>
            <text x="{cx}" y="{cy+5}" text-anchor="middle" font-size="32" font-weight="700" fill="{color}">{score}</text>
            <text x="{cx}" y="{cy+22}" text-anchor="middle" font-size="11" fill="#94a3b8">/100</text>
            <text x="{cx}" y="185" text-anchor="middle" font-size="12" fill="#e2e8f0" font-weight="500">{label}</text>
        </svg>
        '''

    # Per-call rows
    call_rows = ""
    for r in sorted(calls, key=lambda x: x.overall_score):
        fname = os.path.basename(r.file_path)
        g = grade(r.overall_score)
        c = score_color(r.overall_score)
        high_count = sum(1 for i in r.all_issues if i.severity == "HIGH")
        med_count = sum(1 for i in r.all_issues if i.severity == "MEDIUM")

        issue_badges = ""
        if high_count: issue_badges += f'<span style="color:#ef4444;font-weight:600">{high_count} HIGH</span> '
        if med_count: issue_badges += f'<span style="color:#f97316">{med_count} MED</span>'

        call_rows += f'''
        <tr>
            <td style="font-family:monospace;font-size:12px">{fname}</td>
            <td>{r.phone_number}</td>
            <td>{r.duration_seconds}s</td>
            <td style="color:{c};font-weight:700">{r.overall_score} ({g})</td>
            <td>{r.latency_score.score}</td>
            <td>{r.turntaking_score.score}</td>
            <td>{r.robotic_score.score}</td>
            <td>{r.flow_score.score}</td>
            <td>{issue_badges or "—"}</td>
        </tr>
        '''

    # Systemic issues section
    systemic_html = ""
    if systemic:
        systemic_html = '<div class="card"><h3>🔴 Systemic Issues</h3><p style="color:#94a3b8;font-size:13px">Found in 50%+ of analyzed calls</p>'
        for si in systemic[:8]:
            desc = si["issue"].split(":", 1)[1] if ":" in si["issue"] else si["issue"]
            systemic_html += f'''
            <div style="background:#1e1b2e;border-left:3px solid #ef4444;padding:10px 16px;margin:8px 0;border-radius:4px">
                <div style="color:#f1f5f9;font-size:13px">{desc}</div>
                <div style="color:#94a3b8;font-size:12px;margin-top:4px">Affected: {si["affected_calls"]}/{total_calls} calls ({si["percentage"]}%)</div>
            </div>
            '''
        systemic_html += "</div>"

    # Repeated phrases section
    repeated_html = ""
    if repeated:
        repeated_html = '<div class="card"><h3>🤖 Most Repeated Agent Phrases</h3>'
        for rp in repeated[:8]:
            repeated_html += f'''
            <div style="background:#1e1b2e;padding:10px 16px;margin:6px 0;border-radius:4px;display:flex;justify-content:space-between;align-items:center">
                <span style="color:#e2e8f0;font-size:13px">"{rp["phrase"]}"</span>
                <span style="background:#7c3aed;color:#fff;padding:2px 10px;border-radius:12px;font-size:11px;font-weight:600">{rp["count"]}x</span>
            </div>
            '''
        repeated_html += "</div>"

    # Issue details for each call (expandable)
    issue_details_html = ""
    for r in sorted(calls, key=lambda x: x.overall_score):
        if not r.all_issues:
            continue
        fname = os.path.basename(r.file_path)
        issue_items = ""
        for issue in r.all_issues:
            issue_items += f'''
            <div style="display:flex;align-items:center;gap:8px;margin:4px 0;font-size:13px">
                {severity_badge(issue.severity)}
                <span style="color:#cbd5e1">{issue.description}</span>
            </div>
            '''
        issue_details_html += f'''
        <div class="card" style="border-left:3px solid {score_color(r.overall_score)}">
            <h4 style="margin:0 0 8px 0;color:#e2e8f0;font-size:14px">{fname} — Score: {r.overall_score}/100</h4>
            {issue_items}
        </div>
        '''

    # Assemble HTML
    html = f'''<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>VoiceBot Quality Report — {datetime.now().strftime("%Y-%m-%d %H:%M")}</title>
    <style>
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        body {{
            font-family: 'Segoe UI', -apple-system, sans-serif;
            background: #0f0d1a;
            color: #e2e8f0;
            min-height: 100vh;
            padding: 20px;
        }}
        .container {{ max-width: 1200px; margin: 0 auto; }}
        header {{
            background: linear-gradient(135deg, #1e1b3a 0%, #2d1b69 100%);
            border-radius: 16px;
            padding: 32px;
            margin-bottom: 24px;
            border: 1px solid #312e81;
        }}
        header h1 {{
            font-size: 24px;
            font-weight: 700;
            background: linear-gradient(90deg, #a78bfa, #818cf8);
            -webkit-background-clip: text;
            -webkit-text-fill-color: transparent;
        }}
        header p {{ color: #94a3b8; margin-top: 4px; font-size: 14px; }}
        .metrics-grid {{
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
            gap: 16px;
            margin-bottom: 24px;
        }}
        .metric {{
            background: #1a1730;
            border: 1px solid #2d2b50;
            border-radius: 12px;
            padding: 20px;
            text-align: center;
        }}
        .metric .value {{
            font-size: 28px;
            font-weight: 700;
            margin-bottom: 4px;
        }}
        .metric .label {{ color: #94a3b8; font-size: 12px; text-transform: uppercase; letter-spacing: 1px; }}
        .card {{
            background: #1a1730;
            border: 1px solid #2d2b50;
            border-radius: 12px;
            padding: 24px;
            margin-bottom: 16px;
        }}
        .card h3 {{
            color: #e2e8f0;
            font-size: 16px;
            margin-bottom: 12px;
        }}
        .gauges {{
            display: flex;
            gap: 16px;
            flex-wrap: wrap;
            justify-content: center;
            margin-bottom: 24px;
        }}
        .gauge-card {{
            background: #1a1730;
            border: 1px solid #2d2b50;
            border-radius: 12px;
            padding: 16px;
            text-align: center;
        }}
        table {{
            width: 100%;
            border-collapse: collapse;
            font-size: 13px;
        }}
        th {{
            background: #1e1b3a;
            color: #a78bfa;
            padding: 10px 12px;
            text-align: left;
            font-size: 11px;
            text-transform: uppercase;
            letter-spacing: 0.5px;
            border-bottom: 2px solid #312e81;
        }}
        td {{
            padding: 10px 12px;
            border-bottom: 1px solid #1e1b3a;
            color: #cbd5e1;
        }}
        tr:hover td {{ background: #1e1b3a; }}
        .chart-container {{
            display: flex;
            justify-content: center;
            padding: 16px;
        }}
        .section-title {{
            color: #a78bfa;
            font-size: 18px;
            font-weight: 600;
            margin: 24px 0 12px 0;
            padding-bottom: 8px;
            border-bottom: 1px solid #2d2b50;
        }}
        footer {{
            text-align: center;
            color: #475569;
            font-size: 12px;
            margin-top: 32px;
            padding: 16px;
        }}
    </style>
</head>
<body>
    <div class="container">
        <header>
            <h1>🧪 VoiceBot Quality Report</h1>
            <p>Generated: {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}  •  Calls Analyzed: {total_calls}</p>
        </header>

        <!-- Gauges -->
        <div class="gauges">
            <div class="gauge-card">
                {score_gauge_svg(avg_score, "Overall Quality")}
            </div>
            <div class="gauge-card">
                {score_gauge_svg(round(sum(r.latency_score.score for r in calls)/max(len(calls),1)), "Latency")}
            </div>
            <div class="gauge-card">
                {score_gauge_svg(round(sum(r.turntaking_score.score for r in calls)/max(len(calls),1)), "Turn-Taking")}
            </div>
            <div class="gauge-card">
                {score_gauge_svg(round(sum(r.robotic_score.score for r in calls)/max(len(calls),1)), "Naturalness")}
            </div>
            <div class="gauge-card">
                {score_gauge_svg(round(sum(r.flow_score.score for r in calls)/max(len(calls),1)), "Flow")}
            </div>
        </div>

        <!-- Key Metrics -->
        <div class="metrics-grid">
            <div class="metric">
                <div class="value" style="color:{score_color(avg_score)}">{avg_score}</div>
                <div class="label">Avg Quality Score</div>
            </div>
            <div class="metric">
                <div class="value" style="color:{'#22c55e' if avg_latency <= 800 else '#f97316' if avg_latency <=1200 else '#ef4444'}">{avg_latency}ms</div>
                <div class="label">Avg Response Latency</div>
            </div>
            <div class="metric">
                <div class="value" style="color:#818cf8">{total_calls}</div>
                <div class="label">Calls Analyzed</div>
            </div>
            <div class="metric">
                <div class="value" style="color:{'#22c55e' if agg_report.calls_above_target == 0 else '#ef4444'}">{agg_report.calls_above_target}</div>
                <div class="label">Calls Above Target</div>
            </div>
        </div>

        <!-- Latency Chart -->
        <div class="card">
            <h3>📊 Latency Distribution</h3>
            <div class="chart-container">
                {latency_svg if latency_svg else '<p style="color:#94a3b8">No latency data available</p>'}
            </div>
        </div>

        <!-- Systemic Issues -->
        {systemic_html}

        <!-- Repeated Phrases -->
        {repeated_html}

        <!-- Per-Call Table -->
        <div class="section-title">📞 Per-Call Breakdown</div>
        <div class="card" style="overflow-x:auto">
            <table>
                <thead>
                    <tr>
                        <th>File</th>
                        <th>Phone</th>
                        <th>Duration</th>
                        <th>Overall</th>
                        <th>Latency</th>
                        <th>Turns</th>
                        <th>Natural</th>
                        <th>Flow</th>
                        <th>Issues</th>
                    </tr>
                </thead>
                <tbody>
                    {call_rows}
                </tbody>
            </table>
        </div>

        <!-- Issue Details -->
        <div class="section-title">🔍 Detailed Issues</div>
        {issue_details_html if issue_details_html else '<div class="card"><p style="color:#94a3b8">No issues detected</p></div>'}

        <footer>
            VoiceBot Autotester Report • Generated by autotester.py
        </footer>
    </div>
</body>
</html>'''

    with open(output_path, "w", encoding="utf-8") as f:
        f.write(html)

    print(f"  📊 HTML report saved: {output_path}")
    return output_path


# ==========================================
# STANDALONE MODE
# ==========================================

def main():
    """Generate report from saved results JSON."""
    results_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "autotester_results.json")

    if not os.path.exists(results_path):
        print("❌ No results found. Run 'python autotester.py' first.")
        sys.exit(1)

    # Import and reconstruct from results
    from autotester import analyze_all
    base_dir = os.path.dirname(os.path.abspath(__file__))
    agg = analyze_all(base_dir)
    output = generate_html_report(agg)
    print(f"\n✅ Open in browser: {output}")


if __name__ == "__main__":
    main()

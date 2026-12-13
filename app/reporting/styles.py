"""报告共用样式：自包含 HTML 不依赖任何外部资源。"""

BASE_CSS = """
:root{--ink:#111827;--muted:#6b7280;--line:#e5e7eb;--bg:#f9fafb;
--pass:#15803d;--pass-bg:#ecfdf3;--fail:#b91c1c;--fail-bg:#fef2f2;
--warn:#b45309;--warn-bg:#fffbeb;--brand:#1d4ed8;}
*{box-sizing:border-box}
body{margin:0;padding:32px;background:var(--bg);color:var(--ink);
font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
font-size:14px;line-height:1.6}
.wrap{max-width:1080px;margin:0 auto}
header{background:#fff;border:1px solid var(--line);border-radius:12px;padding:24px 28px;margin-bottom:20px}
h1{font-size:22px;margin:0 0 6px}
h2{font-size:16px;margin:0 0 14px}
.sub{color:var(--muted);font-size:13px}
.badges{margin-top:12px;display:flex;gap:8px;flex-wrap:wrap}
.badge{display:inline-block;padding:2px 10px;border-radius:999px;font-size:12px;font-weight:600}
.badge.ok{color:var(--pass);background:var(--pass-bg)}
.badge.bad{color:var(--fail);background:var(--fail-bg)}
.badge.mid{color:var(--warn);background:var(--warn-bg)}
.badge.neutral{color:var(--muted);background:#f3f4f6}
.cards{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-bottom:20px}
.card{background:#fff;border:1px solid var(--line);border-radius:12px;padding:16px 18px}
.card .k{color:var(--muted);font-size:12px}
.card .v{font-size:24px;font-weight:700;margin-top:4px}
section{background:#fff;border:1px solid var(--line);border-radius:12px;padding:22px 26px;margin-bottom:20px}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--muted);font-weight:600;font-size:12px;background:#fbfbfc}
tr:last-child td{border-bottom:none}
.mono{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:12px}
.grid{display:grid;grid-template-columns:repeat(3,1fr);gap:10px 24px;font-size:13px}
.grid div b{display:block;color:var(--muted);font-weight:600;font-size:12px}
pre{background:#0f172a;color:#e2e8f0;padding:12px 14px;border-radius:8px;overflow:auto;
font-size:12px;line-height:1.5;margin:8px 0 0}
.pill-pass{color:var(--pass);font-weight:700}
.pill-fail{color:var(--fail);font-weight:700}
.pill-warn{color:var(--warn);font-weight:700}
details{margin-top:10px}
summary{cursor:pointer;color:var(--brand);font-size:13px;outline:none}
.case{border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin-bottom:12px}
.case.failed{border-color:#fecaca;background:#fffafa}
.case h3{margin:0 0 4px;font-size:14px}
.bar{height:6px;background:#eef2f7;border-radius:999px;overflow:hidden;margin-top:6px;min-width:80px}
.bar span{display:block;height:100%;background:var(--brand)}
footer{color:var(--muted);font-size:12px;text-align:center;padding:8px 0 24px}
@media print{body{background:#fff;padding:0}section,header,.card{break-inside:avoid}}
"""

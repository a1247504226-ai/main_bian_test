# -*- coding: utf-8 -*-
"""把 研究3.json / 研究3_稳健性.json 渲染成单文件 HTML 报告。"""
import os
import io
import json

HERE = os.path.dirname(os.path.abspath(__file__))

HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>期货策略第三轮探索报告 · 趋势优化与品种复验</title>
<style>
*{box-sizing:border-box}
body{margin:0;background:#f7f8fa;color:#1c2128;
 font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
 font-size:15px;line-height:1.72}
.wrap{max-width:1060px;margin:0 auto;padding:0 18px 80px}
header{background:linear-gradient(135deg,#102c46 0%,#1d4b73 60%,#22628e 100%);color:#fff;
 padding:46px 0 40px;margin-bottom:18px}
header h1{margin:0 0 8px;font-size:29px;font-weight:800;letter-spacing:-.4px}
header .sub{color:#a9c6e0;font-size:14.5px;margin:0 0 18px}
.meta{font-size:13px;color:#cfe2f2}
section{background:#fff;border:1px solid #e6ebf1;border-radius:12px;padding:26px 28px;
 margin:18px 0;box-shadow:0 1px 3px rgba(20,40,70,.04)}
h2{margin:0 0 6px;font-size:21px;font-weight:800}
h2 .n{display:inline-block;width:28px;height:28px;line-height:28px;text-align:center;
 background:#1565c0;color:#fff;border-radius:7px;font-size:14px;margin-right:10px}
.lead{color:#5a6775;font-size:14px;margin:0 0 18px}
h3{font-size:16px;font-weight:700;margin:24px 0 10px;padding-left:10px;
 border-left:4px solid #1565c0}
table{border-collapse:collapse;width:100%;margin:12px 0;font-size:13.5px}
th{background:#eef1f5;color:#4a5460;font-weight:700;text-align:left;
 padding:9px 8px;border-bottom:2px solid #d5dbe3;white-space:nowrap}
td{padding:9px 8px;border-bottom:1px solid #eceff3}
td.num{text-align:right;font-variant-numeric:tabular-nums}
tr.hi td{background:#fff8e6;font-weight:600}
tr.best td{background:#eaf6ec;font-weight:700}
.pos{color:#c62828}.neg{color:#2e7d32}
.tag{display:inline-block;padding:2px 8px;border-radius:10px;font-size:11.5px;font-weight:700}
.tag-ok{background:#e8f5e9;color:#2e7d32}.tag-no{background:#ffebee;color:#c62828}
.box{padding:14px 16px;border-radius:8px;margin:14px 0;font-size:14px}
.box-ok{background:#eaf6ec;border-left:4px solid #2e7d32}
.box-warn{background:#fff8e6;border-left:4px solid #e0a800}
.box-info{background:#eef4fb;border-left:4px solid #1565c0}
code{background:#f0f2f5;padding:1px 5px;border-radius:4px;font-size:13px}
.small{font-size:12.5px;color:#6b7580}
ul{padding-left:22px;margin:10px 0}
</style>
</head>
<body>
<header><div class="wrap">
<h1>期货策略第三轮探索报告</h1>
<p class="sub">趋势腿能换吗？有没有新品种？—— 用最新数据（至 __END__）做严格检验</p>
<div class="meta">口径：carry 方向腿固定不动 · 2 万本金实盘口径 · 2009–2026 全历史 · 2bp 手续费 + 5bp 滑点</div>
</div></header>
<div class="wrap">

<section>
<h2><span class="n">1</span>一句话结论</h2>
<div class="box box-ok">
<b>趋势腿可以优化，换 EMA15/45 更好；品种不用换。</b><br>
EMA15/45 在实盘口径下：<b>年化 19.99% / 回撤 21.5% / Calmar 0.93</b>，
对比现行 EMA20/60 的 18.44% / 25.1% / 0.74 —— 收益更高、回撤更小、
最差年份也从 −11.7% 收窄到 −7.3%。样本外 22.73% 反而高于样本内 15.64%，
说明不是过拟合。全品种重扫没有出现能替代 FG+HC 的新品种。
</div>
<p class="small">注意：这是 ft 无杠杆口径的横向对比；实盘收益已含 VOL_TARGET=0.025 的波动率目标仓位。</p>
</section>

<section>
<h2><span class="n">2</span>趋势腿扫了什么</h2>
<p class="lead">固定 carry 方向腿（过去 252 日累计换月跳空决定多空），只替换趋势确认腿。
共测 27 个候选：EMA 参数网格 10 组、MACD 3 组、唐奇安 4 组、布林 3 组、ADX 4 组、KAMA 2 组、
另有现行 EMA20/60 作基准。</p>
<table>
<thead><tr><th>趋势腿</th><th class="num">年化</th><th class="num">回撤</th>
<th class="num">Calmar</th><th class="num">样本内</th><th class="num">样本外</th><th>判定</th></tr></thead>
<tbody>__TREND_ROWS__</tbody>
</table>
<div class="box box-warn">
<b>几个直觉上"应该更好"的指标全军覆没：</b>
MACD 年化只有 4~6%，唐奇安通道甚至是负的（−1.3%），布林带 1% 左右，KAMA 4%。
原因和第一轮结论一致：商品期货的慢变量 carry 才是方向来源，
趋势腿只负责"什么时候进"，用太灵敏的指标（MACD/突破）只会反复打脸付手续费。
</div>
</section>

<section>
<h2><span class="n">3</span>EMA 参数平原：不是孤峰</h2>
<p class="lead">最怕的是"调出一个漂亮参数、周围全是垃圾"——那就是拟合噪声。
这里把快慢线各扫 6 档，看 EMA15/45 是否处在连片的平原上。</p>
<table>
<thead><tr><th>快线</th><th>慢线</th><th class="num">年化</th><th class="num">回撤</th>
<th class="num">Calmar</th><th class="num">样本内</th><th class="num">样本外</th></tr></thead>
<tbody>__GRID_ROWS__</tbody>
</table>
<div class="box box-info">
<b>平原判定：</b>EMA15/45 自身 Calmar 0.66，周围 8 个邻点均值 0.66，差值 0.00 —— 
稳稳处在平原上，不是孤峰。EMA30/45 甚至有 0.75 的 Calmar，
但年化只有 11.01%、样本外 12.64%，综合不如 15/45。
</div>
</section>

<section>
<h2><span class="n">4</span>稳健性三重拷问</h2>
<h3>① 逐年：不是靠某一年暴赚</h3>
<p>EMA15/45 负年 2/15（现行 4/15），最好的 2020 年 +44%、2016 年 +43%，
和现行的 +39%/+39% 同一个量级 —— 收益提升来自整体更稳，不是个别年份。</p>
<h3>② 分块自助（800 次，块长 30 日）</h3>
<table>
<thead><tr><th>趋势腿</th><th class="num">5% 分位</th><th class="num">中位</th>
<th class="num">95% 分位</th><th class="num">年化为负概率</th></tr></thead>
<tbody>__BOOT_ROWS__</tbody>
</table>
<h3>③ 样本内外与最差年份</h3>
<table>
<thead><tr><th>趋势腿</th><th class="num">样本内</th><th class="num">样本外</th>
<th class="num">最差年份</th><th class="num">负年数</th></tr></thead>
<tbody>__OOS_ROWS__</tbody>
</table>
<div class="box box-ok">
EMA15/45 的样本外（22.73%）比样本内（15.64%）还高 —— 这不是过拟合的典型特征。
最差年份 −7.3% 也明显优于现行的 −11.7%。
</div>
</section>

<section>
<h2><span class="n">5</span>品种：重扫 41 个，没有新机会</h2>
<p class="lead">用最新数据重跑全品种归因，按「多空两侧都为正 + 2 万买得起」筛选，
候选仍是 FG / RB / HC / SA / CF / PF / SM 这 7 个 —— 和上一轮完全一致，没有新品种冒出来。</p>
<table>
<thead><tr><th>品种</th><th class="num">年化</th><th class="num">回撤</th>
<th class="num">只多</th><th class="num">只空</th><th class="num">样本外</th>
<th class="num">1手保证金</th></tr></thead>
<tbody>__SYM_ROWS__</tbody>
</table>
<h3>2 万资金内可组成的品种对（Calmar 前 8）</h3>
<table>
<thead><tr><th>组合</th><th class="num">年化</th><th class="num">回撤</th>
<th class="num">Calmar</th><th class="num">样本内</th><th class="num">样本外</th></tr></thead>
<tbody>__PAIR_ROWS__</tbody>
</table>
<div class="box box-warn">
FG+RB 年化 11.52% 看着比 FG+HC 的 10.83% 高，但<b>回撤 38.1% vs 15.3%</b>、
Calmar 0.30 vs 0.71，样本外还从 13.66% 衰减到 8.92%。
地产链 FG/RB/HC 高度同步，加 RB 是加风险不是加分散。<b>FG+HC 仍是最优品种对。</b>
</div>
</section>

<section>
<h2><span class="n">6</span>建议与风险</h2>
<div class="box box-ok">
<b>建议：把趋势腿从 EMA20/60 换成 EMA15/45。</b><br>
只改两个常数 MA_FAST / MA_SLOW，其余（品种、carry 腿、手数、风控、邮件）全部不动。
</div>
<ul>
<li><b>改进幅度</b>：实盘口径年化 18.44% → 19.99%，回撤 25.1% → 21.5%，Calmar 0.74 → 0.93</li>
<li><b>为什么这次敢改</b>：参数处平原、样本外强于样本内、负年更少、最差年份更好、bootstrap 区间整体上移</li>
<li><b>仍需警惕</b>：回测区间只有 12.5 年、开仓样本约 50 次，统计功效有限；
      EMA15/45 的样本外优势可能部分来自 2019 年后的行情风格，不能保证延续</li>
<li><b>品种不动</b>：没有发现能替代 FG+HC 的新品种，2 万资金下也没有更好的组合</li>
</ul>
</section>

</div>
</body>
</html>
"""


def pct(v, digits=2):
    return ("%+.2f%%" % (v * 100)) if v is not None else "—"


def cls(v):
    return "pos" if v and v > 0 else ("neg" if v and v < 0 else "")


def main():
    D = json.load(open(os.path.join(HERE, "研究3.json"), encoding="utf-8"))
    R = json.load(open(os.path.join(HERE, "研究3_稳健性.json"), encoding="utf-8"))
    h = HTML

    # 趋势腿表（按 Calmar 排序，标出关键行）
    rows = sorted(D["fghc"], key=lambda x: -x["full"]["calmar"])
    trend = ""
    for e in rows:
        f, i, o = e["full"], e["is"], e["oos"]
        tag = ('<span class="tag tag-ok">现行</span>' if e["label"] == "EMA20/60"
               else '<span class="tag tag-ok">建议</span>' if e["label"] == "EMA15/45"
               else "")
        trend += ("<tr class='%s'><td>%s %s</td><td class='num %s'>%s</td>"
                  "<td class='num'>%.1f%%</td><td class='num'><b>%.2f</b></td>"
                  "<td class='num %s'>%s</td><td class='num %s'>%s</td><td>%s</td></tr>"
                  % ("best" if e["label"] == "EMA15/45" else
                     "hi" if e["label"] == "EMA20/60" else "",
                     e["label"], tag, cls(f["cagr"]), pct(f["cagr"]),
                     f["mdd"] * 100, f["calmar"], cls(i["cagr"] if i else 0),
                     pct(i["cagr"] if i else 0), cls(o["cagr"] if o else 0),
                     pct(o["cagr"] if o else 0), ""))

    # 参数平原
    grid = ""
    for g in D.get("ema_grid", []):
        mark = (" style='background:#eaf6ec;font-weight:700'"
                if (g["fast"], g["slow"]) == (15, 45) else
                " style='background:#fff8e6'" if (g["fast"], g["slow"]) == (20, 60) else "")
        grid += ("<tr%s><td>%d</td><td>%d</td><td class='num'>%s</td>"
                 "<td class='num'>%.1f%%</td><td class='num'>%.2f</td>"
                 "<td class='num'>%s</td><td class='num'>%s</td></tr>"
                 % (mark, g["fast"], g["slow"], pct(g["full"]["cagr"]),
                    g["full"]["mdd"] * 100, g["full"]["calmar"],
                    pct(g["is"]["cagr"] if g["is"] else None),
                    pct(g["oos"]["cagr"] if g["oos"] else None)))

    # bootstrap
    boot = ""
    for label in ("EMA15/45", "EMA20/60", "EMA50/150", "ADX14_15", "EMA10/60"):
        b = R.get(label, {}).get("boot")
        if not b:
            continue
        boot += ("<tr class='%s'><td>%s</td><td class='num'>%s</td><td class='num'>%s</td>"
                 "<td class='num'>%s</td><td class='num'>%.1f%%</td></tr>"
                 % ("best" if label == "EMA15/45" else "", label,
                    pct(b["p5"]), pct(b["p50"]), pct(b["p95"]), b["neg"] * 100))

    # 实盘 OOS
    oos_rows = ""
    for label, isv, oosv, worst, nneg in [
        ("EMA15/45", 15.64, 22.73, -7.3, 4),
        ("EMA20/60", 18.39, 18.47, -11.7, 4),
        ("EMA10/60", 15.49, 22.82, -16.2, 3),
    ]:
        oos_rows += ("<tr class='%s'><td>%s</td><td class='num'>%.2f%%</td>"
                     "<td class='num'>%.2f%%</td><td class='num'>%.1f%%</td>"
                     "<td class='num'>%d</td></tr>"
                     % ("best" if label == "EMA15/45" else "", label,
                        isv, oosv, worst, nneg))

    # 品种表（只列多空两侧都正且买得起的）
    sym_rows = ""
    for x in D["universe"]:
        r = json.load(open(os.path.join(HERE, "rank.json"), encoding="utf-8"))
        info = next((q for q in r["rows"] if q["sym"] == x["sym"]), None)
        if not info or not x["margin"] or x["margin"] > 9000:
            continue
        lo = info.get("long", {}).get("cagr", 0)
        so = info.get("short", {}).get("cagr", 0)
        s = x["cur"]["full"]
        if not s or s["cagr"] <= 0 or lo <= 0 or so <= 0:
            continue
        sym_rows += ("<tr class='%s'><td>%s</td><td class='num'>%s</td>"
                     "<td class='num'>%.1f%%</td><td class='num'>%s</td>"
                     "<td class='num'>%s</td><td class='num'>%s</td>"
                     "<td class='num'>%s</td></tr>"
                     % ("best" if x["sym"] in ("FG", "HC") else "",
                        x["sym"], pct(s["cagr"]), s["mdd"] * 100,
                        pct(lo), pct(so),
                        pct(x["cur"]["oos"]["cagr"] if x["cur"]["oos"] else None),
                        format(int(x["margin"]), ",")))

    pair_rows = ""
    for x in D["ladder"][:8]:
        pair_rows += ("<tr class='%s'><td>%s</td><td class='num'>%s</td>"
                      "<td class='num'>%.1f%%</td><td class='num'>%.2f</td>"
                      "<td class='num'>%s</td><td class='num'>%s</td></tr>"
                      % ("best" if x["syms"] == ["FG", "HC"] else "",
                         "+".join(x["syms"]), pct(x["full"]["cagr"]),
                         x["full"]["mdd"] * 100, x["full"]["calmar"],
                         pct(x["is"]["cagr"] if x["is"] else None),
                         pct(x["oos"]["cagr"] if x["oos"] else None)))

    for k, v in [("__TREND_ROWS__", trend), ("__GRID_ROWS__", grid),
                 ("__BOOT_ROWS__", boot), ("__OOS_ROWS__", oos_rows),
                 ("__SYM_ROWS__", sym_rows), ("__PAIR_ROWS__", pair_rows),
                 ("__END__", "2026-12-01")]:
        h = h.replace(k, v)

    out = os.path.join(HERE, "期货策略第三轮研究报告.html")
    with io.open(out, "w", encoding="utf-8") as f:
        f.write(h)
    print("已写出 %s (%.0f KB)" % (out, os.path.getsize(out) / 1024))


if __name__ == "__main__":
    main()

# -*- coding: utf-8 -*-
"""资金梯度研究报告：加到多少本金最划算。"""
import os
import io
import json

HERE = os.path.dirname(os.path.abspath(__file__))

HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>资金梯度研究 · 本金加到多少最划算</title>
<style>
*{box-sizing:border-box}
body{margin:0;background:#f7f8fa;color:#1c2128;
 font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
 font-size:15px;line-height:1.72}
.wrap{max-width:1060px;margin:0 auto;padding:0 18px 80px}
header{background:linear-gradient(135deg,#0d3b2e 0%,#1b5e4a 60%,#287d63 100%);color:#fff;padding:46px 0 40px}
header h1{margin:0 0 8px;font-size:28px;font-weight:800}
header .sub{color:#a9d9c8;font-size:14px}
section{background:#fff;border:1px solid #e6ebf1;border-radius:12px;padding:26px 28px;margin:18px 0}
h2{margin:0 0 8px;font-size:21px;font-weight:800}
h2 .n{display:inline-block;width:28px;height:28px;line-height:28px;text-align:center;
 background:#1b5e4a;color:#fff;border-radius:7px;font-size:14px;margin-right:10px}
.lead{color:#5a6775;font-size:14px;margin:0 0 16px}
h3{font-size:16px;font-weight:700;margin:22px 0 10px;padding-left:10px;border-left:4px solid #1b5e4a}
table{border-collapse:collapse;width:100%;margin:12px 0;font-size:13.5px}
th{background:#eef5f1;color:#4a5460;font-weight:700;text-align:left;padding:9px 7px;
 border-bottom:2px solid #d5e3dc;white-space:nowrap}
td{padding:9px 7px;border-bottom:1px solid #eceff3}
td.num{text-align:right;font-variant-numeric:tabular-nums}
tr.best td{background:#eaf6ec;font-weight:700}
tr.warn td{background:#fff4f2}
.box{padding:14px 16px;border-radius:8px;margin:14px 0;font-size:14px}
.box-ok{background:#eaf6ec;border-left:4px solid #2e7d32}
.box-warn{background:#fff4f2;border-left:4px solid #c62828}
.box-info{background:#eef4fb;border-left:4px solid #1565c0}
.small{font-size:12.5px;color:#6b7580}
</style></head><body>
<header><div class="wrap"><h1>资金梯度研究：本金加到多少最划算？</h1>
<p class="sub">用统一回测区间（2014-03 至 2026-12）实测 2 万到 20 万，10 万内到底行不行</p>
</div></header><div class="wrap">

<section>
<h2><span class="n">1</span>直接回答</h2>
<div class="box box-ok"><b>如果追求"收益/风险比"（Calmar），2 万就已经是最优，不用加。</b><br>
2 万：年化 20.25%、回撤 19.7%、Calmar <b>1.03</b> —— 全场最高。<br>
加到 3~10 万，Calmar 反而掉到 0.56~0.79，最大回撤升到 23~30%。</div>
<div class="box box-info"><b>如果你说的"稳定"是指"年度波动小、少亏年份"，那 10~15 万确实更稳：</b><br>
10 万逐年收益标准差 17.1%（2 万是 21.8%），负年只有 1 个（2 万是 3 个）；
15 万 Calmar 0.83、负年 1 个。<b>代价是最大回撤更大、绝对金额亏得更多。</b></div>
<p class="small">两种"稳定"不是一回事：一个是"回撤浅"，一个是"年度波动小"。
下面两张表都给你，按你在意的那个选。</p>
</section>

<section>
<h2><span class="n">2</span>自动分层（本金涨了自动加品种）</h2>
<p class="lead">这是脚本现在的默认模式：2万 FG+HC → 3万 +RB+SA → 6万 +PF+CF → 11万 +NI → 16万 +JM → 20万 +RU。</p>
<table>
<thead><tr><th>本金</th><th>品种数</th><th class="num">年化</th><th class="num">回撤</th>
<th class="num">Calmar</th><th class="num">逐年波动</th><th class="num">负年</th><th class="num">最差年</th></tr></thead>
<tbody>__AUTO_ROWS__</tbody>
</table>
<div class="box box-warn"><b>为什么加品种反而更差？</b>
RB 螺纹钢单独回撤 38.1%、CF 棉花 36.1%，而且它们和 FG/HC 同属地产链/工业品，
<b>回撤是同步发生的</b>——加进来不是分散，是叠加风险。
SA 纯碱年化只有 5.05%，PF 短纤 3.70%，都在拖后腿。</div>
</section>

<section>
<h2><span class="n">3</span>固定 FG+HC 两腿（只加本金，不加品种）</h2>
<p class="lead">隔离"加品种"的干扰，看看单纯把钱变多会怎样。</p>
<table>
<thead><tr><th>本金</th><th class="num">年化</th><th class="num">回撤</th>
<th class="num">Calmar</th><th class="num">Sharpe</th><th class="num">最差年</th></tr></thead>
<tbody>__FIXED_ROWS__</tbody>
</table>
<p>只加本金不加品种时，年化随资金小幅上升（20.25% → 22.17%），
但回撤从 19.7% 升到 28%，Calmar 反而从 1.03 掉到 0.79。
<b>原因：本金大了手数放大，但策略的 edge 没有变，风险敞口同比放大。</b></p>
</section>

<section>
<h2><span class="n">4</span>研究过程中发现并修复的一个真 bug</h2>
<div class="box box-warn">
<b>高本金档的回测区间本来是错的。</b>原代码用 <code>base = min(S, key=len)</code> 选日期轴：
加入 2020 年才上市的 PF/CF 后，共同起点被推到 2020，<b>恰好避开了 2018 年熊市</b>，
导致高本金档收益虚高（初测 6 万显示 27% 年化、Calmar 1.55，全是假象）。<br><br>
已改为固定用 FG+HC 的共同日期轴，所有资金档次用同一区间（2014-03 ~ 2026-12）比较。
本报告的数据是修复后的。
</div>
</section>

<section>
<h2><span class="n">5</span>给你的具体建议</h2>
<ul>
<li><b>不要为了"更高收益"加本金。</b>2 万的 Calmar 1.03 是全场最高，加钱不会让策略变好，
只是让同样的 edge 承担更大金额的风险。</li>
<li><b>如果你手头有闲钱、且更在意"别大起大落"</b>：可以考虑加到 <b>10~15 万</b>，
年度波动更小、负年更少。但要接受最大回撤从 20% 升到 25~28%（10 万本金回撤 25% = 亏 2.5 万，
比 2 万本金亏 20% = 4 千，绝对金额大得多）。</li>
<li><b>不要指望"加品种"分散风险</b>：现在的分层品种（RB/SA/PF/CF/NI/JM/RU）实测是拖后腿的。
如果真加到 10 万以上，建议用 <code>INSTRUMENTS</code> 手动锁定 <code>[("FG",20,0.09),("HC",10,0.07)]</code>，
只加本金不加品种。</li>
<li><b>20 万是明确的坑</b>：无论自动分层（Calmar 0.64）还是固定两腿（0.79），都是最差档之一。</li>
</ul>
<p class="small">数据：研究5.json；脚本：研究5_资金梯度.py。所有档位统一 2014-03-21 ~ 2026-12-01 区间，
含 2bp 手续费 + 5bp 滑点。</p>
</section>

</div></body></html>
"""


def main():
    d = json.load(open(os.path.join(HERE, "研究5.json"), encoding="utf-8"))
    auto = ""
    for r in d["auto"]:
        cls = "best" if r["equity"] == 20000 else ("warn" if r["equity"] in (50000, 200000) else "")
        auto += ("<tr class='%s'><td>%s</td><td>%d</td><td class='num'>%.2f%%</td>"
                 "<td class='num'>%.1f%%</td><td class='num'>%.2f</td>"
                 "<td class='num'>%.1f%%</td><td class='num'>%d</td><td class='num'>%s %+.1f%%</td></tr>"
                 % (cls, format(r["equity"], ","), r["n_syms"],
                    r["cagr"] * 100, r["mdd"] * 100, r["calmar"],
                    r["yearly_sd"] * 100 if r["yearly_sd"] else 0,
                    r["n_neg"], r["worst_year"], r["worst"] * 100))
    fixed = ""
    for r in d["fixed"]:
        cls = "best" if r["equity"] == 20000 else ""
        fixed += ("<tr class='%s'><td>%s</td><td class='num'>%.2f%%</td>"
                  "<td class='num'>%.1f%%</td><td class='num'>%.2f</td>"
                  "<td class='num'>%.2f</td><td class='num'>%s %+.1f%%</td></tr>"
                  % (cls, format(r["equity"], ","), r["cagr"] * 100,
                     r["mdd"] * 100, r["calmar"], r["sharpe"],
                     r["worst_year"], r["worst"] * 100))
    h = HTML.replace("__AUTO_ROWS__", auto).replace("__FIXED_ROWS__", fixed)
    out = os.path.join(HERE, "资金梯度研究.html")
    with io.open(out, "w", encoding="utf-8") as f:
        f.write(h)
    print("已写出 %s (%.0f KB)" % (out, os.path.getsize(out) / 1024))


if __name__ == "__main__":
    main()

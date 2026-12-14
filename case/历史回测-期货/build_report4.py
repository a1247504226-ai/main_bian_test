# -*- coding: utf-8 -*-
"""把 研究4.json 渲染成单文件 HTML：文章理念能否迁移到现有策略。"""
import os
import io
import json

HERE = os.path.dirname(os.path.abspath(__file__))

HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>文章理念迁移评估 · 期货策略第四轮研究</title>
<style>
*{box-sizing:border-box}
body{margin:0;background:#f7f8fa;color:#1c2128;
 font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
 font-size:15px;line-height:1.72}
.wrap{max-width:1040px;margin:0 auto;padding:0 18px 80px}
header{background:linear-gradient(135deg,#2b1a3d 0%,#4a2c5e 60%,#6b3d7a 100%);color:#fff;
 padding:46px 0 40px}
header h1{margin:0 0 8px;font-size:28px;font-weight:800}
header .sub{color:#d9c2e6;font-size:14px;margin:0}
section{background:#fff;border:1px solid #e6ebf1;border-radius:12px;padding:26px 28px;margin:18px 0}
h2{margin:0 0 8px;font-size:21px;font-weight:800}
h2 .n{display:inline-block;width:28px;height:28px;line-height:28px;text-align:center;
 background:#6b3d7a;color:#fff;border-radius:7px;font-size:14px;margin-right:10px}
.lead{color:#5a6775;font-size:14px;margin:0 0 16px}
h3{font-size:16px;font-weight:700;margin:22px 0 10px;padding-left:10px;border-left:4px solid #6b3d7a}
table{border-collapse:collapse;width:100%;margin:12px 0;font-size:13.5px}
th{background:#f2eef5;color:#4a5460;font-weight:700;text-align:left;padding:9px 8px;
 border-bottom:2px solid #ddd2e4;white-space:nowrap}
td{padding:9px 8px;border-bottom:1px solid #eceff3}
td.num{text-align:right;font-variant-numeric:tabular-nums}
tr.best td{background:#eaf6ec;font-weight:700}
tr.warn td{background:#fff4f2}
.pos{color:#c62828}.neg{color:#2e7d32}
.box{padding:14px 16px;border-radius:8px;margin:14px 0;font-size:14px}
.box-ok{background:#eaf6ec;border-left:4px solid #2e7d32}
.box-warn{background:#fff4f2;border-left:4px solid #c62828}
.box-info{background:#f2eef5;border-left:4px solid #6b3d7a}
.small{font-size:12.5px;color:#6b7580}
</style></head><body>
<header><div class="wrap"><h1>文章理念迁移评估</h1>
<p class="sub">「1300元到22.7万」的期权打法，能不能用到现在的期货策略上？—— 用历史数据回答</p>
</div></header>
<div class="wrap">

<section>
<h2><span class="n">1</span>先说结论</h2>
<div class="box box-warn"><b>不建议改现有策略。</b>
文章主体是<b>期权买方</b>（0.5~2元深度虚值合约、节假日布局、赚波动率），
和你在跑的商品期货 CTA 是两种东西：一个可能归零、靠高赔率；一个有保证金约束、靠胜率与盈亏比。
文章里唯一可迁移的是「鱼身理论」的分批建仓/止盈，我用你的真实数据测了——
<b>在 2 万本金的实际约束下反而更差</b>。</div>
<div class="box box-ok"><b>你已经做到了文章最强调的那一条：</b>
「保留再次进场的能力」。你的策略有波动率目标仓位、50% 保证金预算、
单腿 3 倍杠杆护栏，极端情形最大亏损约 6.7% 权益——
这正是文章说的「单笔亏损绝不能伤及本金根基」。</div>
</section>

<section>
<h2><span class="n">2</span>为什么期权那套不能照搬</h2>
<table>
<thead><tr><th>维度</th><th>文章（期权买方）</th><th>你的策略（商品期货）</th></tr></thead>
<tbody>
<tr><td>标的</td><td>虚值期权合约，0.5~2 元/张</td><td>FG 玻璃 / HC 热卷期货</td></tr>
<tr><td>最大损失</td><td><b>权利金归零（100%）</b></td><td>保证金亏完，但有强平线</td></tr>
<tr><td>收益来源</td><td>波动率上升 + 高杠杆赔率</td><td>展期收益 carry + 趋势</td></tr>
<tr><td>时间约束</td><td>节假日前布局，赚时间价值突变</td><td>持仓数月，无到期日</td></tr>
<tr><td>2万本金可行性</td><td>能买很多张便宜期权</td><td>只能开 1~2 手，无"半仓"概念</td></tr>
</tbody></table>
<div class="box box-info"><b>关于「1300 到 22.7 万」：</b>这是 <b>175 倍</b>（几个月实盘赛）。
你的策略是 2 万到 20.1 万、<b>10 倍</b>、用了 12.7 年。
两者不可比——实盘赛是极端样本中的冠军，文章自己也提到第三名是 2 万到 488 万。
这类比赛的幸存者偏差极大：<b>用同样激进的打法参赛但爆掉的人，不会写文章</b>。</div>
</section>

<section>
<h2><span class="n">3</span>可迁移理念的真实回测结果</h2>
<p class="lead">把「鱼身理论」翻译成期货日线规则，用固定敞口框架先测规则本身，
再用你的真实 2 万本金口径复验。所有数字含 2bp 手续费 + 5bp 滑点。</p>
<h3>① 固定敞口框架（隔离出手数干扰，只看规则）</h3>
<table>
<thead><tr><th>方案</th><th class="num">年化</th><th class="num">回撤</th><th class="num">Calmar</th>
<th class="num">样本内</th><th class="num">样本外</th></tr></thead>
<tbody>__ROWS__</tbody>
</table>
<h3>② 真实 2 万本金口径复验（关键）</h3>
<table>
<thead><tr><th>方案</th><th class="num">年化</th><th class="num">回撤</th><th class="num">Calmar</th>
<th class="num">倍数</th></tr></thead>
<tbody>
<tr class="best"><td>现行·满仓无止盈</td><td class="num">19.99%</td><td class="num">21.5%</td>
<td class="num">0.93</td><td class="num">10.05x</td></tr>
<tr class="warn"><td>分批建仓·0.5ATR 加满</td><td class="num">16.12%</td><td class="num">19.3%</td>
<td class="num">0.83</td><td class="num">6.63x</td></tr>
</tbody></table>
<div class="box box-warn"><b>为什么固定敞口里"分批建仓"略优，实盘里却更差？</b><br>
因为 2 万本金下 FG 一手 1.77 万、HC 一手 3.52 万，<b>一手就是最小单位，没有"半仓"</b>。
分批建仓 = 首日少开一手，等盈利确认再加时已经错过一段行情。
文章里"轻仓试单"对期权成立（可以只买 1 张便宜合约），对 2 万本金的期货不成立。</div>
</section>

<section>
<h2><span class="n">4</span>其他理念的验证结果</h2>
<ul>
<li><b>移动止盈（放弃鱼尾）</b>：回撤确实大幅下降（1~2ATR 时只有 4~6%），
但年化从 11.76% 掉到 5~10% —— 它连鱼身一起切掉了，是"少亏"不是"多赚"。
3ATR 时年化 13.29% 略高，但样本外 11.63% 反而低于样本内 16.08%，不够稳。</li>
<li><b>时间止盈（持仓 N 日离场）</b>：20/40/60/90 日全部比基准差，最差只有 2.45% 年化。</li>
<li><b>第二根 K 线失效即反手</b>：你现在的规则已经是「carry 与趋势不再同向就平仓」，
而之前测过的日线硬止损是负贡献（震荡里反复砍仓）。期货上不适合按 15 分钟线频繁反手。</li>
<li><b>忽略成本、只看价格行为</b>：这条你已经在做——信号只看 carry 和 EMA，
不涉及成本锚定；盈亏跟踪只是展示，不参与决策。</li>
</ul>
</section>

<section>
<h2><span class="n">5</span>最终建议</h2>
<div class="box box-ok">
<b>策略不动。</b>现有 FG+HC + carry + EMA15/45 + 波动率目标仓位，
年化 19.99% / 回撤 21.5% / Calmar 0.93，已经是这个资金体量下稳健的选择。
</div>
<p>如果你确实想追求更高收益，只有两条路，且都不是"改参数"能解决的：</p>
<ul>
<li><b>加大本金</b>：资金上去后才能开更多手、用更多品种，分批建仓这类仓位管理才有意义</li>
<li><b>单独拿一小笔做期权买方</b>：比如总资金的 5~10%（1000~2000 元），
把它当"买彩票"的独立仓位，亏完不影响主策略。但不要指望它稳定复制 175 倍</li>
</ul>
<p class="small">数据：FG+HC 2014-03 至 2026-12，含样本内外拆分与 7bp 单边成本。
研究脚本：研究4_仓位管理_v2.py（第一版有单位混用 bug 已删除）。</p>
</section>

</div></body></html>
"""


def main():
    d = json.load(open(os.path.join(HERE, "研究4.json"), encoding="utf-8"))
    rows = ""
    for r in d["results"]:
        if r["mode"] == "base" or r["mode"] == "scale_in" or r["mode"] == "trailing":
            cls = "best" if r["label"].startswith("基准") else ""
            i = r["is"]["cagr"] if r["is"] else 0
            o = r["oos"]["cagr"] if r["oos"] else 0
            rows += ("<tr class='%s'><td>%s</td><td class='num'>%.2f%%</td>"
                     "<td class='num'>%.1f%%</td><td class='num'>%.2f</td>"
                     "<td class='num'>%.2f%%</td><td class='num'>%.2f%%</td></tr>"
                     % (cls, r["label"], r["full"]["cagr"] * 100,
                        r["full"]["mdd"] * 100, r["full"]["calmar"],
                        i * 100, o * 100))
    h = HTML.replace("__ROWS__", rows)
    out = os.path.join(HERE, "文章理念迁移评估.html")
    with io.open(out, "w", encoding="utf-8") as f:
        f.write(h)
    print("已写出 %s (%.0f KB)" % (out, os.path.getsize(out) / 1024))


if __name__ == "__main__":
    main()

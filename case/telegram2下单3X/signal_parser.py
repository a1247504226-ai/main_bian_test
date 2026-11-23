"""
TG 频道消息解析器

真实消息长这样（来自傲冠社区）：
    #OGN    现价空（左侧摸顶，轻仓即可，预留好补仓位）
    补仓：0,0294
    止盈：0,0269-0,026-0,025
    止损：0,0301

难点：
1. 止盈止损消息里【没有 symbol】，只能靠「最近一个待更新的开仓信号」匹配
2. 止盈和止损经常分两条消息发，要缓存等齐
3. 大量干扰消息（战绩、广告、行情分析、TP 触发通知）
4. 欧洲小数逗号 0,425 → 0.425
"""
import re
import time
from dataclasses import dataclass, field
from typing import List, Optional

# 事件类型
OPEN = "OPEN"        # 开仓
TPSL = "TPSL"        # 止盈止损（可能只有一半）
CLOSE = "CLOSE"      # 明确要求离场
TP_HIT = "TP_HIT"    # 到达某个止盈目标（TP1/TP2/TP3）
IGNORE = "IGNORE"    # 忽略

# 方向关键词
SHORT_KEYS = ("现价空", "挂单空", "市价空", "限价空",
               # 「市價短空」= 短线做空，中间夹个「短」不算另一个方向
               "现价短空", "挂单短空", "市价短空", "限价短空")
LONG_KEYS = ("现价多", "挂单多", "市价多", "限价多",
              "现价短多", "挂单短多", "市价短多", "限价短多")

# 干扰词：出现这些说明是结果通知/广告，不是新信号
NOISE_KEYS = (
    "盈利反馈", "战绩", "恭喜", "上电视", "会员", "VIP", "内部群",
    "名额", "活动", "点击此处", "私信", "小助理", "感谢信任",
    "已翻倍", "已到达", "已抵达", "手动止盈", "减仓", "离场",
    "带保本", "TP1", "TP2", "TP3", "浮盈", "小浮盈", "进场已",
)

# 真正要市价平仓的关键词
# 注意：
#  - 不包含「止盈」「TP1」「TP2」—— TP1/TP2 到达只是减仓，不平仓
#  - 不包含单独的「止损」—— 「止损：77500」是价位，不是平仓指令
#  - 不包含裸「平仓」—— 「现价多（平仓价参考 80000）」会被误判成平仓，
#    本该开仓却把仓位平了。只认明确的「已平仓 / 平仓了 / 手动平仓」
CLOSE_KEYS = (
    "离场", "全平", "出局", "扫损",
    "止损了", "已止损", "到达止损", "打止损",
    "已平仓", "平仓了", "手动平仓", "平仓止盈", "平仓离场", "全部平仓",
    # 用户 2026-11-19 定稿：这些也是亏损平仓，必须落盘平掉，不能当广告忽略。
    # 繁体已在 _clean() 归一化，这里只写简体。
    "跑了", "成本出了", "成本出来", "成本走了", "成本附近", "成本出", "扫保本",
)

# 明确表示「这条别跟」的词，直接忽略，避免把讨论性内容当信号
SKIP_KEYS = ("不要跟", "别跟", "勿跟", "不要追", "仅供参考", "已经过了", "已错过")

# 允许 1 字符币种（#H / #B 这种真实存在），否则会漏掉后跨句抓到别的币
# （实测：#H 现价多 … #DRIFT 现价多 → 旧版抓成 DRIFT 并把 H 的止损挂上去）
# 大小写都要认：频道常写小写（#xrp / #ai16z / #grass，历史 65 行），
# 只认大写会把整条信号丢掉（extract_symbol 内部统一 upper）
SYMBOL_RE = re.compile(r"#([A-Za-z0-9]{1,15})")
# 止盈：0.425-0.41-0.3925  /  止盈: 74500-73000  /  止盈：70000 71000 72000
# 只允许行内空格（\t 和普通空格），不能用 \s —— \s 会跨行把下一行止损价吃进来
TP_RE = re.compile(r"止盈\s*[：:]\s*([\d.,\- \t]+)")
SL_RE = re.compile(r"止损\s*[：:]\s*([\d.,]+)")
# 无冒号写法（新频道真实高频，历史里「止損 0.145」81 条、「止盈535-560-600」数十条）：
#   止盈535-560-600 / 止盈0.59-0.6 / 止盈放67500-68500 / 止損 0.145
# 只认「紧跟数字」的形式；「止盈2单」「止损600点」这类战绩/点数说法由
# _loose_price() 挡掉（后面跟 单/点 或单个小整数都不算价位）。
TP_LOOSE_RE = re.compile(r"止盈[ \t]*(?:放|到|至|在)?[ \t]*([\d][\d.,\-~ \t]*)")
SL_LOOSE_RE = re.compile(r"止损[ \t]*(?:放|到|至|在)?[ \t]*([\d][\d.,]*)")
# 价位后面跟这些字 = 不是价格（单/点/个/次/笔/成），emoji 键帽同理
_BAD_PRICE_TAIL = ("单", "單", "点", "點", "个", "個", "次", "笔", "筆", "成",
                   "\ufe0f", "\u20e3")
# 入场参考价：频道写法多样（补仓/进场/入场/入场位），用户明确说常规消息是
# 「方向 + 止盈止损 + 入场位」。以前只认「补仓」，历史里「进场」出现 221 次
# 全部丢失 entry → 方向校验(sl<entry<tp)和取现价失败的 fallback 都没了基准价。
# 注意：挂单信号的「分批进场：3.13-3.08」是区间，但挂单已被 skip_limit_orders
# 跳过，这里取首价不影响。
COMP_RE = re.compile(r"(?:补仓|进场|入场位|入场)\s*[：:]\s*([\d.,]+)")
# 新频道「砸鍋賣鐵去炒幣」把成交价直接跟在方向后面：
#   「#BREV 市價多 0.10089」「#CVX 市價多  2.549」「#BIO 輕倉市價多 0.04539」
# 历史 340 条开仓里 338 条是这个格式，之前全部丢 entry：
#   ① 无法做方向/距离校验（止损多打一个 0 也会照挂）
#   ② 无币种的止盈止损只能靠 FIFO 猜，多仓时几乎必然挂错币
# 只认紧跟在方向词后的数字，中间允许空格/冒号/「单」，不跨行
DIR_PRICE_RE = re.compile(r"(?:市价|现价|挂单|限价)\s*(?:多|空)\s*(?:单)?\s*[：:]?\s*([\d.]+)")
# 「#XPL 市價多（開倉價0.2619）」——价格写在括号里的开仓价
OPEN_PRICE_RE = re.compile(r"开仓价\s*[：:]?\s*([\d.]+)")
# 纯数字列表，如 "0.425-0.41-0.3925"
NUM_LIST_RE = re.compile(r"^\s*([\d.,]+(?:\s*-\s*[\d.,]+)+)\s*$")


@dataclass
class ParsedEvent:
    kind: str
    symbol: str = ""
    direction: str = ""          # long / short
    entry: Optional[float] = None
    tp: Optional[float] = None
    sl: Optional[float] = None
    raw: str = ""
    note: str = ""               # 解析说明，写日志用
    level: int = 0               # TP 级别（TP_HIT 时有效）
    tp_all: List[float] = field(default_factory=list)   # 全部止盈目标
    is_limit: bool = False       # 挂单（限价）信号：频道让你在特定区间挂单等成交

    def __repr__(self):
        return (f"<{self.kind} {self.symbol} {self.direction} "
                f"entry={self.entry} tp={self.tp} sl={self.sl}>")


def _clean(text: str) -> str:
    """统一标点 + 繁体归一化 + 欧洲小数逗号转点。

    新频道「砸鍋賣鐵去炒幣」用繁体写信号（市價多/止損/進場），
    旧正则只认简体。这里统一转成简体，后面所有解析逻辑可原样复用。
    注意：只归一化「关键词用字」，不动币种/数字。
    """
    t = text.replace("\u200b", "").replace("\ufeff", "")
    # 繁体 → 简体（信号关键词 + 战绩/通知词，确保 is_noise 也能识别）
    _T2S = str.maketrans({
        "價": "价", "現": "现", "損": "损", "進": "进", "離": "离", "減": "减",
        "場": "场", "倉": "仓", "單": "单", "買": "买", "賣": "卖",
        "長": "长", "戰": "战", "會": "会", "員": "员", "內": "内",
        "聯": "联", "趙": "赵", "點": "点", "讚": "赞", "觸": "触",
        "發": "发", "獲": "获", "穩": "稳", "帶": "带", "衝": "冲",
        "漲": "涨", "跌": "跌", "撐": "撑", "壓": "压",
        "掛": "挂", "餘": "余", "繼": "继", "續": "续",
        "週": "周",
        "個": "个", "這": "这", "對": "对", "後": "后", "還": "还",
        "於": "于", "當": "当", "從": "从", "數": "数", "線": "线",
        "節": "节", "約": "约", "規": "规", "劃": "划", "資": "资",
        "訊": "讯", "間": "间", "動": "动", "態": "态", "區": "区",
        "邁": "迈", "擊": "击", "關": "关", "鍵": "键",
        "開": "开", "閉": "闭",
    })
    t = t.translate(_T2S)
    t = t.replace("，", ",").replace("、", ",").replace("。", ".")
    t = t.replace("：", ":").replace("；", ";")
    # 数字之间的逗号当小数点：0,0269 → 0.0269
    t = re.sub(r"(\d),(\d)", r"\1.\2", t)
    return t


def _to_float(s: str) -> Optional[float]:
    try:
        return float(s.strip().replace(",", "."))
    except (ValueError, AttributeError):
        return None


def _parse_num_list(s: str) -> List[float]:
    """'0.425-0.41-0.3925' / '70000 71000 72000' → [0.425, 0.41, 0.3925]"""
    out = []
    for part in re.split(r"[-\s~]+", s.strip()):
        v = _to_float(part)
        if v is not None:
            out.append(v)
    return out


def _loose_price(m, text: str, min_int: float = 1000.0) -> Optional[List[float]]:
    """无冒号写法提取价位；不像价格的返回 None

    「止盈535-560-600」→ [535,560,600]   「止損 0.145」→ [0.145]
    「止盈2单」「止損600点」→ None（战绩/点数，不是价位）
    """
    s = m.group(1).strip()
    tail = text[m.end():m.end() + 2]
    if any(tail.startswith(b) for b in _BAD_PRICE_TAIL):
        return None
    nums = _parse_num_list(s)
    if not nums:
        return None
    if len(nums) >= 2:                  # 多档/区间，几乎不可能是「2单」
        return nums
    if ("." in s) or ("," in s):        # 带小数点 = 价格
        return nums
    if nums[0] >= min_int:              # 67500 这种大整数当价格
        return nums
    return None


def extract_symbol(text: str) -> str:
    """取第一个像样的 #SYMBOL"""
    for m in SYMBOL_RE.finditer(text):
        sym = m.group(1).upper()
        if sym in ("USDT", "TP1", "TP2", "TP3", "SL", "VIP"):
            continue
        return sym
    return ""


def extract_symbol_near_direction(text: str) -> str:
    """取「方向词最近」的币种

    消息里常顺带提到别的币（#BTCUSDT 现价空，参考 #ETHUSDT 走势），
    按位置取最近的那个才不会开错仓。
    """
    for key in SHORT_KEYS + LONG_KEYS:
        p = text.find(key)
        if p < 0:
            continue
        before = text[:p]
        ms = [m for m in SYMBOL_RE.finditer(before)
              if m.group(1).upper() not in ("USDT", "TP1", "TP2", "TP3", "SL", "VIP")]
        if ms:
            return ms[-1].group(1).upper()
        # 方向词前面没币时，才往后找「紧邻」的币（如「现价空 #BTCUSDT」）。
        # 必须限制在同一行且紧跟方向词：否则多币种消息会跨句抓到下一个币，
        # 把 A 的止盈止损挂到 B 上（实测 #H 现价多 … #DRIFT 现价多 抓错成 DRIFT）。
        tail = text[p + len(key):]
        tail_line = tail.split("\n", 1)[0][:24]   # 只看同一行、紧跟的一小段
        m = SYMBOL_RE.search(tail_line)
        if m and m.group(1).upper() not in ("USDT", "TP1", "TP2", "TP3", "SL", "VIP"):
            return m.group(1).upper()
    return ""


def normalize_symbol(sym: str) -> str:
    """BTC → BTCUSDT（币安合约统一加 USDT）

    其他计价货币直接拒绝，避免拼成 BTCUSDCUSDT 这种不存在的交易对
    """
    if not sym:
        return ""
    s = sym.upper()
    if s.endswith("USDT"):
        return s
    if s.endswith(("USDC", "BUSD")):
        return ""       # 非 USDT 本位，不接
    return s + "USDT"


def detect_direction(text: str) -> str:
    """返回 long / short / 空字符串

    同时出现多空关键词时返回空 —— 宁可漏单，不能猜错方向反向开仓
    """
    has_short = any(k in text for k in SHORT_KEYS)
    has_long = any(k in text for k in LONG_KEYS)
    if has_short and has_long:
        return ""
    if has_short:
        return "short"
    if has_long:
        return "long"
    return ""


def is_noise(text: str) -> bool:
    return any(k in text for k in NOISE_KEYS)


def parse(text: str) -> ParsedEvent:
    """解析一条消息"""
    raw = text
    t = _clean(text).strip()
    if not t:
        return ParsedEvent(IGNORE, raw=raw, note="空消息")

    # 明确说「不要跟 / 仅供参考 / 已经过了」的直接忽略
    if any(k in t for k in SKIP_KEYS):
        return ParsedEvent(IGNORE, raw=raw, note="消息明确说不要跟")

    direction = detect_direction(t)
    symbol = extract_symbol_near_direction(t) or extract_symbol(t)

    # 消息里顺带提到别的币是常态，只记一笔，不跳过（避免误伤正常信号）
    all_syms = [s.upper() for s in SYMBOL_RE.findall(t)
                if s.upper() not in ("USDT", "TP1", "TP2", "TP3", "SL", "VIP")]
    multi_note = ""
    if direction and len(set(all_syms)) > 1:
        multi_note = f"消息含多币种 {sorted(set(all_syms))}，已取 {symbol}"

    tp_m = TP_RE.search(t)
    sl_m = SL_RE.search(t)
    comp_m = COMP_RE.search(t)

    # 无冒号写法兜底：只有冒号形式没匹配上时才试，避免重复取数
    tp_loose = sl_loose = None
    if not tp_m:
        _m = TP_LOOSE_RE.search(t)
        if _m:
            tp_loose = _loose_price(_m, t)
    if not sl_m:
        _m = SL_LOOSE_RE.search(t)
        if _m:
            sl_loose = _loose_price(_m, t)

    # ---------- 1. 开仓信号：必须有 symbol + 方向 ----------
    # 含「离场/止损了」的不当开仓信号（频道有时会写「现价多 已离场」）
    # 关键：必须先排掉战绩/广告/VIP 群消息。这些消息形如
    # 「傲冠VIP内部群今日获利第5单 #BIRB 现价空单 +109% 🚀 恭喜收米」，
    # 同样带 symbol + 方向词，旧版会当成新信号真开仓（历史实测 15 条）。
    # 止盈止损分支早就有 is_noise 判断，这里之前漏了。
    if symbol and direction and not is_noise(t) and not any(k in t for k in CLOSE_KEYS):
        norm = normalize_symbol(symbol)
        if not norm:
            # 非 USDT 本位（BTCUSDC/BTCBUSD 之类），不接
            return ParsedEvent(IGNORE, raw=raw,
                               note=f"{symbol} 不是 USDT 本位合约，跳过")
        ev = ParsedEvent(OPEN, symbol=norm,
                         direction=direction, raw=raw, note=multi_note)
        # 挂单 = 限价单，频道给的「分批进场：3.13-3.08」是挂单区间。
        # 市价开仓会开在当前价，可能远离区间，所以单独标记出来交给上层决定
        ev.is_limit = "挂单" in t
        # 少数情况开仓消息里直接带了止盈止损（取最远目标 TP3 挂单，
        # 但必须保留全部目标价：后续 TP1/TP2 到达时要按 tp_all 取对应价位移损，
        # 只存 TP3 会让 TP1 直接按 TP3 移损 → 止损过早/方向错）
        if tp_m or tp_loose:
            nums = _parse_num_list(tp_m.group(1)) if tp_m else (tp_loose or [])
            if nums:
                ev.tp = nums[-1]
                ev.tp_all = nums
        if sl_m or sl_loose:
            ev.sl = _to_float(sl_m.group(1)) if sl_m else (sl_loose or [None])[0]
        if comp_m:
            ev.entry = _to_float(comp_m.group(1))
            ev.note = "补仓价作入场参考"
        else:
            # 「市價多 0.10089」这种紧跟方向的成交价：作入场参考，
            # 后续无币种止盈止损靠它反推归属（entry 为空时只能 FIFO 猜）
            dp_m = DIR_PRICE_RE.search(t) or OPEN_PRICE_RE.search(t)
            if dp_m:
                ev.entry = _to_float(dp_m.group(1))
        return ev

    # ---------- 2. 止盈止损：有冒号+数字，且不是结果通知 ----------
    if (tp_m or sl_m or tp_loose or sl_loose) and not is_noise(t):
        # 战绩统计消息形如「获利：24单 止损：4单」，真实价格不会带「单」字。
        # 不拦的话止损价会被解析成 4.0，等于把止损设在 4 美元（形同裸奔）
        if re.search(r"[\d.,]+\s*单", t):
            return ParsedEvent(IGNORE, raw=raw, note="战绩统计消息，不是价格")
        # 挂单计划式写法：「#BTCUSDT ⤴️ 分批進場 62000-62300 / 分批止盈 63000-63800
        # / 止損 61500」。这是给还没成交的限价单排的计划，不是持仓更新。
        # 历史 398 条带币种 TPSL 里 379 条是这种，且价位与现价差几万刀 ——
        # 若我们恰好持着 BTC，amend 会拿这些价去改真实仓位的止盈止损。
        if any(k in t for k in ("分批进场", "分批止盈", "埋伏单")):
            return ParsedEvent(IGNORE, raw=raw, note="挂单计划的止盈止损，非持仓更新")
        # 少数消息会带币种名（#BTCUSDT 止盈：...），有的话就带上，匹配更准
        ev = ParsedEvent(TPSL, raw=raw)
        if symbol:
            norm = normalize_symbol(symbol)
            if not norm:
                # 带了币种但不是 USDT 本位（BTCUSDC/BTCBUSD），
                # 不能当成「无币种」去分配给别的仓位
                return ParsedEvent(IGNORE, raw=raw,
                                   note=f"{symbol} 不是 USDT 本位合约，跳过")
            ev.symbol = norm
        if tp_m or tp_loose:
            nums = _parse_num_list(tp_m.group(1)) if tp_m else (tp_loose or [])
            if nums:
                # 取最后一个 = TP3（最远目标）挂单，同时保留全部用于移动止损
                ev.tp = nums[-1]
                ev.tp_all = nums
                if len(nums) > 1:
                    ev.note = f"止盈多目标 {nums}，挂 TP3={nums[-1]}"
        if sl_m or sl_loose:
            ev.sl = _to_float(sl_m.group(1)) if sl_m else (sl_loose or [None])[0]
        if ev.tp is not None or ev.sl is not None:
            return ev

    # ---------- 3. 纯数字列表（上一行是 symbol 的拆分消息）----------
    m = NUM_LIST_RE.match(t)
    if m:
        return ParsedEvent(IGNORE, raw=raw, note="裸数字列表，缺上下文")

    # ---------- 4. 平仓通知 ----------
    # 只有「离场 / 平仓 / 止损了」这类明确指令才市价平仓。
    # TP1/TP2 到达只是减仓通知，不平仓 —— 止盈挂的是 TP3，让利润跑完。
    #
    # 不能用 is_noise() 整体过滤：NOISE_KEYS 含「离场/减仓」，而真实离场通知
    # 恰好都带这些词（历史 110 条 CLOSE 里 105 条带 noise 词，全是真离场）。
    # 但「战绩公开/战绩统计」消息会顺带写「#XXX 多单 成本离场」，被误判成
    # CLOSE 该币 → 实盘持着这个币就会被误平仓。用战绩标题精确拦截这类回顾消息。
    PERFORMANCE_KEYS = ("战绩公开", "战绩统计", "盈利战绩", "战绩回顾",
                        "今日策略", "本周策略", "发车战绩")
    if any(k in t for k in PERFORMANCE_KEYS):
        return ParsedEvent(IGNORE, raw=raw, note="战绩回顾消息，非平仓指令")
    if symbol and any(k in t for k in CLOSE_KEYS):
        norm = normalize_symbol(symbol)
        if norm:
            # 消息里明写方向时带上（「#BIO 空单出局」「多单提前止损离场」）。
            # 频道会给同一个币反复发单：旧空单的离场通知若赶上我们刚开的
            # 新多单，直接市价平掉就是纯粹的误平仓 —— 上层用方向做最后一道拦截。
            if "多单" in t or "做多" in t:
                close_dir = "long"
            elif "空单" in t or "做空" in t:
                close_dir = "short"
            else:
                close_dir = ""
            return ParsedEvent(CLOSE, symbol=norm, direction=close_dir, raw=raw)

    # ---------- 5. 到达某个止盈目标 ----------
    # 「TP1 止盈减仓」「TP2 已抵达」—— 不平仓，但要用来移动止损
    tp_hit = re.search(r"TP\s*([123])", t, re.IGNORECASE)
    if symbol and tp_hit:
        norm = normalize_symbol(symbol)
        if norm:
            return ParsedEvent(TP_HIT, symbol=norm,
                               level=int(tp_hit.group(1)), raw=raw)

    return ParsedEvent(IGNORE, raw=raw, note="非信号消息")


# ----------------------------------------------------------------------
class TPSLBuffer:
    """止盈和止损经常分两条发，这里缓存等齐

    匹配策略：频道一次只推一个信号，所以分配给「最早的一个待更新仓位」。
    """

    def __init__(self, ttl_sec: int = 90):
        self.ttl = ttl_sec
        self._buf = {}   # symbol -> {"tp":x, "sl":y, "ts":time}

    def feed(self, ev: ParsedEvent, target_symbol: str, now: float):
        if not target_symbol:
            return None
        b = self._buf.setdefault(target_symbol,
                                 {"tp": None, "sl": None, "tp_all": [], "ts": now})
        if ev.tp is not None:
            b["tp"] = ev.tp
        if ev.tp_all:
            b["tp_all"] = ev.tp_all
        if ev.sl is not None:
            b["sl"] = ev.sl
        b["ts"] = now
        if b["tp"] is not None and b["sl"] is not None:
            out = dict(b)
            self._buf.pop(target_symbol, None)
            return out
        return None

    def flush_expired(self, now: float):
        """返回超时但只有一半的数据，供告警"""
        out = []
        for sym, b in list(self._buf.items()):
            if now - b["ts"] > self.ttl:
                out.append((sym, dict(b)))
                self._buf.pop(sym, None)
        return out

    def restore(self, symbol: str, tp=None, sl=None, tp_all=None,
                relaxed: bool = False):
        """amend 失败时把数据放回缓存，等 housekeeping 重试

        relaxed=True 表示这是「移动止损」，重试时不能再走「止损必须在入场价外侧」
        的严格校验（那时止损已经移到盈利区了）
        """
        if not symbol:
            return
        b = self._buf.get(symbol) or {"tp": None, "sl": None, "ts": time.time(), "retry": 0}
        if tp is not None:
            b["tp"] = tp
        if sl is not None:
            b["sl"] = sl
        if tp_all:
            b["tp_all"] = tp_all
        if relaxed:
            b["relaxed"] = True
        b["ts"] = time.time()
        b["retry"] = b.get("retry", 0) + 1
        self._buf[symbol] = b

    def ready(self):
        """tp 和 sl 都齐了的，供重试"""
        return {s: dict(b) for s, b in self._buf.items()
                if b.get("tp") is not None and b.get("sl") is not None}

    def drop(self, symbol: str):
        self._buf.pop(symbol, None)

    def pending(self):
        return dict(self._buf)


# ----------------------------------------------------------------------
if __name__ == "__main__":
    cases = [
        "#OGN    现价空（左侧摸顶，轻仓即可，预留好补仓位）",
        "止盈：0,0269-0,026-0,025",
        "止损：0,0301",
        "#BTCUSDT   挂单空 📉",
        "止盈：74500-73000-71500",
        "止损：77500",
        "#OGN    手动TP1止盈减仓拿下",
        "#傲冠VIP群发会员做单盈利反馈 （11/02）🏆",
        "恭喜会员盈利，感谢反馈，上电视咯",
        "#UAI    现价多（波动大，轻仓即可）",
        "补仓：0,0386",
        "#BTCUSDT   现价空（预留好补仓位）",
    ]
    for c in cases:
        e = parse(c)
        print(f"{e.kind:7s} {e.symbol:12s} {e.direction:6s} "
              f"tp={e.tp} sl={e.sl} entry={e.entry}  <- {c[:40]}")

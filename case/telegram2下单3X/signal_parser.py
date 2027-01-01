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
BREAKEVEN = "BREAKEVEN"  # 移动止损到成本（上方0.5%，2026-12-17 口径），止盈不变
# 2026-12-02：带币种 + 盈利语境但消息里没写 TP 档位/价位 → 查合约现价移损
# （做多现价下方0.5/1/1.5%，做空上方），止盈不变。
PROFIT_MOVE = "PROFIT_MOVE"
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
    # 2026-11-23：「全部止盈」是明确全平（区别于 TP1/TP2 减仓），
    # 频道常写「#XXX 全部止盈拿下！」，以前没有这个词被当战绩忽略 → 仓位不落袋。
    "全部止盈", "全仓止盈", "止盈出局", "止盈离场", "止盈平仓",
)

# 明确表示「这条别跟」的词，直接忽略，避免把讨论性内容当信号
ADVICE_WORDS = ('可以', '稳健', '建議', '建议', '大家', '自行', '可选择', '可選擇', '要跑的', '伙伴', '夥伴', '兄弟', '入群', '咨询', '咨詢', '跟上的', '想跑', '要出的', '可出', '可成本', '仅供参考', '僅供參考', '不一定', '考慮', '考虑', '可以考慮', '未离场', '未離場', '策略统计', '策略統計', '回顾', '回顧', '看圖', '看图', '群友', '免费群', '免費群', '会员群', '會員群', '無料', '福利单', '福利單', '连胜', '連勝', '下單', '下单', '統計', '统计')
DESCRIBE_WORDS = ('嚇跑', '吓跑', '賣飛', '卖飞', '可惜', '可惜了', '要不是', '遗憾', '遺憾', '后怕', '後怕', '已經離場', '已经离场', '史上', '假突破騙', '陪你盯盘', '陪你盯盤', '一对一', '一對一', '全程', '从进场到离场', '從進場到離場', '风险控制', '風險控制', '实盘执行', '實盤執行', '格局', '底仓', '底倉', '放飞', '放飛', '收益', '倍', '拿下', '盈利', '獲利', '获利', '涨幅', '漲幅', '跌幅', '收下', '收米', '恭喜', '昨天', '你們', '你们', '剛才', '刚才', '之前', '還喊', '还喊', '就是玩', '我就', '我們', '我们', '她發', '她发', '喊你們', '喊你们', '抢跑', '搶跑', '搶跑了', '抢跑了', '牛逼了', '無敵', '无敌', '下單', '下单')

SKIP_KEYS = ("不要跟", "别跟", "勿跟", "不要追", "仅供参考", "已经过了", "已错过")

# 2026-12-15：复盘战绩语气识别。频道常发「#X 可惜了，扫了保本就下来打TP1止盈了」
# 这类【过去时复盘】，若恰好持有同币会被 TP_HIT/BREAKEVEN 误移当前仓止损（真金损失）。
# 只在 TP_HIT / BREAKEVEN 分支拦截；CLOSE 不拦（播报已离场时跟着平是对的），
# OPEN 不拦（「昨天...市价多一手」是真开仓指令）。
RETRO_TONE = ("可惜", "可惜了", "遗憾", "遺憾", "要不是", "后怕", "後怕")
# 结算语气：出现这些说明这一单已经结束（战绩复盘），即使带「已触发」也拦
SETTLE_RE = re.compile(r"(结束|小赚|福利车|收米啦|拿下今日|拿下这波|感谢|謝謝|下一单|下一單)")
# 明确「当前到达/当前指令」动词：出现则不拦（真到达通知里「可惜」只是附带感慨）
LIVE_ACTION_RE = re.compile(
    r"(已触发|已觸發|已抵达|已抵達|已到达|已到達|触发|觸發|抵达|抵達|"
    r"带好|帶好|带上|帶上|现在|現在|关注|關注|可带|可帶|下一步|继续持有|繼續持有)")


def is_retro_recap(text):
    """复盘战绩语气（过去时、非当前指令）→ True。仅用于 TP_HIT/BREAKEVEN 分支。"""
    if not any(k in text for k in RETRO_TONE):
        return False
    # 结算语气优先：这单已结束，是复盘而非当前指令
    if SETTLE_RE.search(text):
        return True
    if LIVE_ACTION_RE.search(text):
        return False
    return True

# 2026-12-02：无 TP 档位的盈利移损触发词。必须带币种才生效（见 parse 末尾）。
# 只包含「正在盈利」语境，不含「已落袋/已翻倍带保本」（那些走 CLOSE/BREAKEVEN）。
# 2026-12-16（用户口径）：「差(一)点(点)TPn」「差0.0001 TP3」「差100點TP2」= 差一点
# 【没到】，不是到达、也不算 TP 档位；归入 near-tp → 查现价移损锁利
# （现价下方0.3% → 1% → 1.5%）。见 parse() 里的 _not_yet_any。
_MISS_TP_RE = re.compile(
    r"差\s*(?:一|1)?\s*(?:[点點]{1,2})?\s*[0-9.]*\s*[点點]?\s*TP\s*[123]",
    re.IGNORECASE)

PROFIT_KEYS = (
    "获利中", "獲利中", "盈利中", "浮盈", "小浮盈",
    "进场浮盈", "進場浮盈", "进场获利", "進場獲利",
    "丝滑", "絲滑", "利润中", "利潤中",
    "回成本", "回到成本", "已回成本", "大难不死", "大難不死",
    # 2026-12-16（用户口径）：「翻倍獲利/翻倍获利」是没有 TP 档位的锁利消息
    # → 走现价移损（0.3%→1%→1.5%）。历史 28 条带币名被 IGNORE 漏掉。
    "翻倍获利", "翻倍獲利",
)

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
# 新频道另一种开仓写法（历史 17 条，方向写在独立「多单/空单」，价格写在括号里）：
#   「#AIXBT 多单 / 进场：市价（0.10307）-0.102」
#   「#XAG  市价空单 / 进场：市价（87.36）-88」
# 旧版只认「市价多 0.103」这种紧跟价格，括号价 + 独立方向整条被丢。
# 只在「进场：市价（价）」存在时才认独立多单/空单 —— 战绩「#X 多单 +100%」不含它，不会误开。
ENTRY_MKT_RE = re.compile(r"进场\s*[：:]?\s*市价\s*[（(]\s*([\d.,]+)\s*[)）]")
# 纯数字列表，如 "0.425-0.41-0.3925"
NUM_LIST_RE = re.compile(r"^\s*([\d.,]+(?:\s*-\s*[\d.,]+)+)\s*$")
# 裸币名+市价多/空开仓（无#）：行首精确币名 + 方向，极严防战绩误开
BARE_OPEN_RE = re.compile(
    # 2026-12-07：允许单字符币名（B/H/W/F…）。ch2 历史 39 条单字符裸币
    # 信号（如「B市價多」「H市價空」），旧版 {1,14} 要求≥2字符整类漏单。
    # 仍靠「行首+紧跟市价多/空」严格约束，不会把战绩文字误开。
    r"^\s*([A-Za-z][A-Za-z0-9]{0,14})"       # 行首裸币名（含单字符）
    r"\s*(?:\d[\d.,]*\s*附近)?"                  # 可选「0.36附近」
    r"\s*(?:轻仓|小仓|輕倉|短)?\s*"            # 可选仓位词
    r"(?:市价|现价)\s*(多|空)"                 # 市价多/空
)
# 止损移位指令（频道真实写法：止损移至/上移到/提高到 X）：
# 与首次挂止损不同，移损允许把止损放进盈利区，单独标记 sl_move。
SL_MOVE_RE = re.compile(r"止损\s*(?:移至|移到|上移到|上移至|移动到|移动至|提高到|提高至|抬到|抬至|调到|调至|调为|改为|上移|提高|抬高)\s*[:：]?\s*([\d][\d.,]*)")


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
    entry_low: Optional[float] = None   # 挂单计划进场区间下沿（2027-01-01 限价跟单）
    entry_high: Optional[float] = None  # 挂单计划进场区间上沿
    sl_move: bool = False        # 止损移位指令（允许止损进盈利区）
    be_price: Optional[float] = None  # 成本损无币种时，消息里提到的价位（供归属核对）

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
        "開": "开", "閉": "闭", "輕": "轻",
        "標": "标", "損": "损", "益": "益", "過": "过", "轉": "转", "讓": "让", "領": "领", "錯": "错", 
        "亂": "乱",
        "亞": "亚",
        "來": "来",
        "兩": "两",
        "別": "别",
        "勢": "势",
        "嘗": "尝",
        "嚴": "严",
        "執": "执",
        "學": "学",
        "實": "实",
        "寶": "宝",
        "專": "专",
        "導": "导",
        "彈": "弹",
        "徑": "径",
        "應": "应",
        "時": "时",
        "書": "书",
        "業": "业",
        "歡": "欢",
        "為": "为",
        "無": "无",
        "營": "营",
        "爭": "争",
        "獨": "独",
        "產": "产",
        "畝": "亩",
        "確": "确",
        "級": "级",
        "紳": "绅",
        "結": "结",
        "絲": "丝",
        "績": "绩",
        "織": "织",
        "繫": "系",
        "與": "与",
        "舉": "举",
        "萬": "万",
        "虧": "亏",
        "衛": "卫",
        "補": "补",
        "襲": "袭",
        "見": "见",
        "親": "亲",
        "覺": "觉",
        "觀": "观",
        "評": "评",
        "試": "试",
        "認": "认",
        "誘": "诱",
        "語": "语",
        "誠": "诚",
        "誤": "误",
        "說": "说",
        "誰": "谁",
        "課": "课",
        "調": "调",
        "諾": "诺",
        "謀": "谋",
        "謂": "谓",
        "講": "讲",
        "謝": "谢",
        "證": "证",
        "識": "识",
        "護": "护",
        "讀": "读",
        "變": "变",
        "貨": "货",
        "貴": "贵",
        "費": "费",
        "貼": "贴",
        "質": "质",
        "賬": "账",
        "賽": "赛",
        "贊": "赞",
        "車": "车",
        "運": "运",
        "遠": "远",
        "邊": "边",
        "鄉": "乡",
        "醫": "医",
        "錢": "钱",
        "陰": "阴",
        "陳": "陈",
        "陸": "陆",
        "陽": "阳",
        "際": "际",
        "隨": "随",
        "險": "险",
        "隱": "隐",
        "雖": "虽",
        "雙": "双",
        "雜": "杂",
        "雲": "云",
        "電": "电",
        "霧": "雾",
        "靈": "灵",
        "靜": "静",
        "韓": "韩",
        "響": "响",
        "順": "顺",
        "須": "须",
        "頭": "头",
        "頻": "频",
        "願": "愿",
        "類": "类",
        "風": "风",
        "馬": "马",
        "體": "体",
        "麗": "丽",
        "麼": "么",
        "齡": "龄",
    })
    t = t.translate(_T2S)
    # 破折号 —— / — / – 统一成普通减号，否则多档止盈被截成单档
    # （「止盈:3525——3620」以前只取到 3525，丢掉末档 3620）
    t = t.replace("——", "-").replace("—", "-").replace("–", "-")
    t = t.replace("－", "-")   # 全角减号
    t = t.replace("，", ",").replace("、", ",").replace("。", ".")
    t = t.replace("：", ":").replace("；", ";")
    # 数字之间的逗号当小数点：0,0269 → 0.0269
    # 2026-12-04：但「1,234.56」是千分位（逗号后3位且后面还有小数点），
    # 旧版无脑转点 → 「1.234.56」→ float 崩 → 整个止盈丢失。
    # 先把千分位逗号换成占位符，做完欧洲小数转换再换回来。
    # 千分位判据（历史消息验证）：
    #   a) 逗号后3位 + 后面还有小数点 → 千分位（1,234.56）
    #   b) 逗号后3位 + 逗号前是【两位以上整数】→ 千分位（76,500 / 60,000）
    #      欧洲小数几乎都是 0,xxx 或 一位整数,xxx（0,000119 / 6,875），
    #      把 6,875 误判成 6875 会挂高 1000 倍的止损（等于裸奔），
    #      所以「一位整数,3位」保守按欧洲小数处理。
    def _thousands(m):
        return m.group(1) + "\x01" + m.group(2)
    t = re.sub(r"(\d),(\d{3})(?=\.\d)", _thousands, t)
    t = re.sub(r"(\d{2,}),(\d{3})(?!\d)", _thousands, t)
    t = re.sub(r"(\d),(\d)", r"\1.\2", t)
    # 占位符直接删除：千分位是分组符，删掉才是真数字（76500）。
    # 不能换回逗号——那样 _to_float 又会当欧洲小数算成 76.5。
    t = t.replace("\x01", "")
    # tp1/tp2/tp3 大小写归一为大写：NOISE_KEYS 里的「TP1」拦不住「Tp1/tp1」，
    # 带方向词的战绩消息（如「#IO 市價空單 Tp1拿下」）会被误判成 OPEN 真开仓。
    t = re.sub(r"(?i)tp([123])", lambda m: "TP" + m.group(1), t)
    return t


def _to_float(s: str) -> Optional[float]:
    s = s.strip()
    # 2026-12-04：千分位写法「1,234.56」→ 1234.56。旧版直接把逗号换点
    # → float("1.234.56") 崩 → 整个止盈丢失（高价币 BTC/ETH 常见写法）。
    # 判据：逗号和点同时存在，且逗号后正好 3 位数字 = 千分位。
    # 只有逗号的「6,875」仍是欧洲小数 6.875，不受影响。
    if "," in s and "." in s and re.search(r",\d{3}(?:\D|$)", s):
        s = s.replace(",", "")
    try:
        return float(s.replace(",", "."))
    except (ValueError, AttributeError):
        return None


def _parse_num_list(s: str) -> List[float]:
    """'0.425-0.41-0.3925' / '70000 71000 72000' → [0.425, 0.41, 0.3925]"""
    out = []
    for part in re.split(r"[-\s~—–－]+", s.strip()):
        part = part.strip().rstrip(",.")   # 去掉尾部逗号/点（正则把「3.12,止损」吃到的小尾巴）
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


def _strip_tp_sl(t: str) -> str:
    """剥掉止盈/止损段，剩下的第一个数字区间就是进场区间（挂单计划用）

    必须同时剥掉时间戳：ch1 历史格式每行带 [2026-04-24 16:11:04]，
    不剥的话「2026-04」会被当成进场区间（挂价 2026 的荒唐单）。
    """
    t = re.sub(r"\d{4}-\d{2}-\d{2}(?:[ T]\d{2}:\d{2}(?::\d{2})?)?", " ", t)
    t = re.sub(r"止损[:：]?\s*\d+(?:\.\d+)?", " ",
               re.sub(r"(?:分批止盈|止盈|上方目标)[:：]?\s*[\d.,\-—~ ]+",
                      " ", t))
    return t


def _find_entry_range(t2: str):
    """从剥过止盈止损的文本里找进场区间/单点价，返回 (lo, hi) 或 None

    优先认「(分批)入场/进场：A-B」前缀的区间——否则「杠杆：100x-150x」
    这类后续数字段可能被误当进场区间（ch1 真实格式）。
    """
    m = re.search(
        r"(?:分批入场|分批进场|入场|进场)[:：]?\s*"
        r"(\d+(?:\.\d+)?)\s*[-—~]\s*(\d+(?:\.\d+)?)", t2)
    if not m:
        m = re.search(
            r"(\d+(?:\.\d+)?)\s*[-—~]\s*(\d+(?:\.\d+)?)\s*(?:附近)?", t2)
    if m:
        lo, hi = sorted((float(m.group(1)), float(m.group(2))))
        return lo, hi
    m2 = re.search(r"(\d+(?:\.\d+)?)\s*(?:附近)?\s*挂单买点", t2)
    if m2:
        v = float(m2.group(1))
        return v, v
    return None


def _parse_limit_plan(t: str, raw: str, symbol: str):
    """挂单/分批计划 → OPEN + is_limit（2027-01-01 限价跟单，用户确认）。

    ch2 402 条候选高度统一，385 条可由价格结构自洽推方向：
      #BTCUSDT ↗️ 分批進場: 71500-71600 分批止盈: 72300-73000 止損: 71000
      #SOLUSDT ⤴️（埋伏單）分批進場: 146-149 分批止盈: 156-160 止損: 143
      #API3 1.68-1.70附近輕倉掛單空，止盈1.62-1.55（无止损形态也有）
    必须有：币种 + 进场区间（或「挂单买点」单点价）。止盈/止损缺失时
    成交后按兜底 7%/5% 挂保护（与市价链路缺项口径一致）。
    方向四信源取交集，任两信源矛盾 → 返回 None（宁可漏单，不能开反方向）：
      文字（detect_direction + 局部「多单/空单/买点」）
      emoji（⤴↗📈🐂=多 / ⤵↘📉🐻=空）
      价格结构（挂单的止损永远在进场区间不利侧：多单止损在下、空单止损在上）
    """
    if not symbol:
        return None
    norm = normalize_symbol(symbol)
    if not norm:
        return None

    # 先剥掉止盈/止损段，防止把止盈区间误当成进场区间
    t2 = _strip_tp_sl(t)
    rng = _find_entry_range(t2)
    if not rng:
        return None
    entry_lo, entry_hi = rng

    tp_all: List[float] = []
    m3 = re.search(r"(?:分批止盈|止盈|上方目标)[:：]?\s*([\d.,\-—~ ]+)", t)
    if m3:
        nums = _parse_num_list(m3.group(1))
        if nums:
            tp_all = nums
    sl = None
    m4 = re.search(r"止损[:：]?\s*(\d+(?:\.\d+)?)", t)
    if m4:
        sl = _to_float(m4.group(1))

    # 方向四信源
    d_text = detect_direction(t)
    d_local = ""
    # ch1 真实格式「挂单 空📉 / 挂单 多📈」是空格分隔，detect_direction
    # 的「挂单空/挂单多」连续词不命中，这里用弹性空格补
    _has_long = bool(re.search(r"多单|埋伏多|买点|做多|挂单\s*多|限价\s*多", t))
    _has_short = bool(re.search(r"空单|埋伏空|卖点|做空|挂单\s*空|限价\s*空", t))
    if _has_long and not _has_short:
        d_local = "long"
    elif _has_short and not _has_long:
        d_local = "short"
    d_emoji = ""
    for k in ("⤴", "↗", "📈", "🐂"):
        if k in t:
            d_emoji = "long"
            break
    for k in ("⤵", "↘", "📉", "🐻"):
        if k in t:
            d_emoji = "short"
            break
    d_struct = ""
    if sl is not None:
        if entry_lo <= sl <= entry_hi:
            # 止损落在进场区间内 = 结构矛盾/疑似笔误（正常挂单的止损
            # 绝不会在进场区间内——进场即止损毫无意义），宁漏勿错
            return None
        if sl < entry_lo:
            d_struct = "long"
        elif sl > entry_hi:
            d_struct = "short"
    votes = [d for d in (d_text, d_local, d_emoji, d_struct) if d]
    if not votes or any(v != votes[0] for v in votes):
        return None
    direction = votes[0]

    # 挂单价取保守侧：多单=区间下沿（离止损近、单笔风险小）、空单=上沿。
    # 频道自己是分批进场，均价≈区间中点；我们单笔跟单取价格更有利的一侧，
    # 没成交说明行情没走到频道说的回调区，本来就不该追。
    limit_price = entry_lo if direction == "long" else entry_hi
    ev = ParsedEvent(
        OPEN, symbol=norm, direction=direction, raw=raw,
        entry=limit_price, sl=sl, is_limit=True,
        entry_low=entry_lo, entry_high=entry_hi,
        note=(f"挂单计划：区间 {entry_lo}-{entry_hi}，挂 {limit_price}"
              + (f"，止盈 {tp_all}" if tp_all else "")
              + (f"，止损 {sl}" if sl is not None else "，无止损(成交后兜底)")))
    if tp_all:
        ev.tp = tp_all[-1]
        ev.tp_all = tp_all
    return ev


def parse(text: str) -> ParsedEvent:
    """解析一条消息"""
    raw = text
    t = _clean(text).strip()
    if not t:
        return ParsedEvent(IGNORE, raw=raw, note="空消息")

    # 明确说「不要跟 / 仅供参考 / 已经过了」的直接忽略
    if any(k in t for k in SKIP_KEYS):
        return ParsedEvent(IGNORE, raw=raw, note="消息明确说不要跟")

    # 2027-01-01：挂单/分批计划前置解析（限价跟单）。放在最前面：
    # 这类消息多数没有方向词（「分批進場/埋伏一波多單」），走不到 OPEN
    # 分支；「上方目標」这种写法也进不了 TPSL 分支（TP_RE 不认），
    # 旧版落到最底部被 IGNORE。完整解析成功才放行，失败继续走原流程
    #（TPSL 分支里还有一道拦截，双保险）。
    # is_noise 过滤：回忆性描述（「已经离场/恭喜/收益」）里也会提到
    # 「分批进场 62000」——那是已发生的事，放行会造成误开仓。
    if re.search(r"埋伏|分批|挂单买点", t) and not is_noise(t):
        ev = _parse_limit_plan(t, raw, extract_symbol(t))
        if ev is not None:
            return ev

    direction = detect_direction(t)
    symbol = extract_symbol_near_direction(t) or extract_symbol(t)

    # 2026-11-26：成本损/保本损 = 把止损移到成本上方0.5%（12-17 口径），止盈不变。
    # 频道写法极多（「穩健帶成本損」「成本損帶上」「減倉帶好成本損」「移到保本損」）。
    # 必须带 #币种才执行（无币种无法可靠归属，成本损移错仓很危险）。
    # 排除「扫成本损了/打掉保本了」这类「已经发生」的描述。
    # 2026-11-27：频道也写裸「保本」（带个保本/减仓保本/保本再拿），没有「损」字，
    # 以前只认「保本损」→ 这些全被 IGNORE。补上裸保本关键词；
    # 排除「打掉保本/打保本/扫保本」= 已经被扫损（已发生，不是指令）。
    _be_kw = ("成本损", "成本損", "保本损", "保本損", "保本")
    # 2026-11-29：「止損移至成本 / 止損提到成本 / SL上移成本」= 保本移损指令，
    # 但没有「保本」二字，以前被 IGNORE。用组合正则认（动词+成本），
    # 不用裸「成本」——「成本附近不拿了/已回成本」是离场信号，不能当保本。
    _be_move_re = re.compile(r"(?:止損|止损|SL)\s*(?:移|提|上|改|設|设|拉)\s*(?:至|到|向|回)?\s*(?:成本|開倉價|开仓价)")
    _be_done = ("扫成本损", "掃成本損", "打掉保本", "掃保本", "扫保本",
                "打保本", "打掉保本損", "打掉保本损",
                # 已保本离场 / 被扫保本 / 战绩公告：都是已发生或描述，不是移损指令
                "已保本离场", "已保本離場", "已减仓保本离场", "已減倉保本離場",
                "保本离场", "保本離場", "扫了保本", "掃了保本",
                "没让带保本", "沒讓帶保本", "让带保本", "讓帶保本",
                "没让保本", "沒讓保本", "带保本后", "帶保本後",
                "公开", "公開", "战绩公开", "戰績公開", "盈利战绩", "盈利戰績")
    # 2026-11-27：「TP1止盈已触发 带好保本 没吃到等下一单」主体是 TP 到达通知，
    # 「带好保本」只是附带提醒，应交给 TP_HIT 处理，不能被 BREAKEVEN 抢走。
    _be_after_tp = ("止盈已触发", "止盈已觸發", "tp已触发", "tp已觸發",
                    "tp1已触发", "tp1已觸發", "止盈拿下", "tp拿下",
                    "stop profit", "已到达tp", "已到達tp")
    # 用 lower 后的文本比对：频道写「Tp1已触发」（大写T）时，
    # 小写关键词「tp1已触发」必须也能匹配，否则仍会被 BREAKEVEN 抢走。
    _t_lower = t.lower()
    _has_tp_hit = bool(re.search(r"(?i)tp\s*[123]", t)) and any(
        k in _t_lower for k in _be_after_tp)
    # 2026-12-15：复盘战绩(可惜/遗憾)不当作当前保本指令，避免误移仓。
    # 守卫：含明确离场词(离场/出局/扫损/平仓...)的交给后面 CLOSE 分支，别在这里拦掉真平仓指令。
    if is_retro_recap(t) and not any(k in t for k in CLOSE_KEYS):
        return ParsedEvent(IGNORE, raw=raw, note="复盘战绩语气(可惜/遗憾)，非当前保本指令")
    if ((any(k in t for k in _be_kw) or _be_move_re.search(t))
            and not any(k in t for k in _be_done)
            and not _has_tp_hit):
        # 动词/搭配：带上、上、移到、设、提到、带好、带个、稳健带…
        # 「成本损继续持有」也算（用户要求类似词汇都处理）
        norm = normalize_symbol(symbol) if symbol else ""
        # 无币种时提取消息里的价位供归属核对；排除「2倍/1000点/20x/涨幅X%」
        # 这类战绩数字（历史无币种成本损里数字大多是这种，不是价位）。
        be_price = None
        if not norm:
            _t = re.sub(r"\d+(?:\.\d+)?\s*(?:倍|x|X|点|點|个点|個點|%)", " ", t)
            _nums = re.findall(r"\d+(?:\.\d+)?", _t)
            if _nums:
                try:
                    be_price = float(_nums[-1])
                except ValueError:
                    pass
        return ParsedEvent(BREAKEVEN, symbol=norm, raw=raw, be_price=be_price,
                           note="成本损/保本损→移止损到成本上方0.5%")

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
    # 止损移位：优先级低于标准止损，且要求带明确价位
    sl_move = None
    if not sl_m:
        _mv = SL_MOVE_RE.search(t)
        if _mv:
            sl_move = _to_float(_mv.group(1))


    # ===== 2026-11-23：裸币名 + 市价多/空 开仓（ch2 主流，无 # 号）=====
    # 频道大量写「DOGE市价多」「portal0.36附近市价多」「XRP市价空」，没有 # 号，
    # 以前 SYMBOL_RE 只认 #XXX → 整条丢。用户确认要认，但极严防误开：
    # 只认「行首币名 + 市价/现价 + 多/空」精确结构；战绩词/描述词/非币名一律跳过。
    if not symbol:
        _bm = BARE_OPEN_RE.match(t)
        if _bm:
            _rawsym = _bm.group(1).upper()
            _norm = normalize_symbol(_rawsym)
            # 战绩/描述词一律不开（「XX市价多完美止盈」「市场情绪描述」）
            _perfx = ("拿下", "倍", "收菜", "恭喜", "跟上", "入群", "会员", "内部群",
                      "止盈", "盈利", "收益", "复盘", "连胜", "連勝", "无情", "無情",
                      "完美", "可惜", "吓跑", "嚇跑", "卖飞", "賣飛", "结婚", "結婚",
                      "涨麻", "漲麻", "起飞了", "起飛了", "已经", "已經", "昨晚")
            # 「我的均价/进场价格」是开仓补充信息，不算战绩
            if _norm and not any(k in t for k in _perfx):
                if not direction:
                    direction = "long" if _bm.group(2) == "多" else "short"
                symbol = _rawsym
                multi_note = "裸币名开仓（无#，行首精确匹配）"
                log_nosym_open = True
            else:
                log_nosym_open = False
        else:
            log_nosym_open = False
    else:
        log_nosym_open = False

    # ---------- 1. 开仓信号：必须有 symbol + 方向 ----------
    entry_mkt = ENTRY_MKT_RE.search(t)
    _dir = direction
    if not _dir and entry_mkt:
        # 仅在「进场：市价（价）」存在时，认独立成词的 多单/空单 作方向
        _has_long = bool(re.search(r"多单", t))
        _has_short = bool(re.search(r"空单", t))
        if _has_short and not _has_long:
            _dir = "short"
        elif _has_long and not _has_short:
            _dir = "long"

    # 含「离场/止损了」的不当开仓信号（频道有时会写「现价多 已离场」）
    # 关键：必须先排掉战绩/广告/VIP 群消息。这些消息形如
    # 「傲冠VIP内部群今日获利第5单 #BIRB 现价空单 +109% 🚀 恭喜收米」，
    # 同样带 symbol + 方向词，旧版会当成新信号真开仓（历史实测 15 条）。
    # 止盈止损分支早就有 is_noise 判断，这里之前漏了。
    # 2026-12-09：战绩播报常写「#币 现价空单 +308.59%🚀」，不含
    # NOISE_KEYS 任何词，被当成开仓信号误开仓（历史实测16条）。
    # 特征是「+数字%」或火箭+涨幅语气；真实开仓信号只写杠杆倍数(20x)，
    # 不会写正收益百分比。
    _brag_gain = bool(re.search(r"[+]\s*\d+(?:\.\d+)?\s*%", t))         or bool(re.search(r"(?:涨幅|漲幅|收益|盈利|獲利|拿下)[^\d]{0,8}\d+(?:\.\d+)?\s*%", t))
    if symbol and _dir and not is_noise(t) and not _brag_gain             and not any(k in t for k in CLOSE_KEYS):
        norm = normalize_symbol(symbol)
        if not norm:
            # 非 USDT 本位（BTCUSDC/BTCBUSD 之类），不接
            return ParsedEvent(IGNORE, raw=raw,
                               note=f"{symbol} 不是 USDT 本位合约，跳过")
        ev = ParsedEvent(OPEN, symbol=norm,
                         direction=_dir, raw=raw, note=multi_note)
        # 挂单 = 限价单，频道给的「分批进场：3.13-3.08」是挂单区间。
        # 市价开仓会开在当前价，可能远离区间，所以单独标记出来交给上层决定
        ev.is_limit = "挂单" in t
        # 2027-01-01：「1.68-1.70附近輕倉掛單空」这类走 OPEN 分支（方向词
        # 「挂单空」命中），但价格不在方向词后面 → entry 拿不到，挂单链路
        # 无法用。is_limit 消息补解析进场区间当挂单价（多取下沿/空取上沿，
        # 与 _parse_limit_plan 口径一致）。
        if ev.is_limit and ev.entry is None:
            rng = _find_entry_range(_strip_tp_sl(t))
            if rng:
                ev.entry_low, ev.entry_high = rng
                ev.entry = rng[0] if ev.direction == "long" else rng[1]
                ev.note = (ev.note + "；" if ev.note else "") + \
                    f"挂单区间 {rng[0]}-{rng[1]}，挂 {ev.entry}"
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
            dp_m = entry_mkt or DIR_PRICE_RE.search(t) or OPEN_PRICE_RE.search(t)
            if dp_m:
                ev.entry = _to_float(dp_m.group(1))
        return ev

    # ---------- 2. 止盈止损：有冒号+数字，且不是结果通知 ----------
    # 2026-12-02：明确「止损移至/提到 X」带价位时，即使消息含「浮盈/获利中」
    # 这类 NOISE_KEYS 也要放行——否则被 is_noise 挡掉后，会被 PROFIT_MOVE
    # 兜底捞走并改用现价±0.3%，把频道明确给的价位吞掉（用户实测 #SPCX 167.5）。
    _explicit_sl_move = sl_move is not None and bool(SL_MOVE_RE.search(t))
    # 2026-12-02：带明确价位 + 修改动词（改一下/修改/调整）也是真改单，
    # 即使含「离场/减仓」这类 NOISE 词也放行——用户实测 CT 那条消息
    # 「修改止损位置 止盈：0,156.（如果站上去了那就算了离场）」
    # 被 is_noise 挡掉 → 价位丢失，还险些市价平仓。
    _explicit_amend = bool(re.search(r"(修改|改一下|改下|调整|調整|重新设|重新設)", t))
    if ((tp_m or sl_m or tp_loose or sl_loose or sl_move)
            and (not is_noise(t) or _explicit_sl_move or _explicit_amend)):
        # 战绩统计消息形如「获利：24单 止损：4单」，真实价格不会带「单」字。
        # 不拦的话止损价会被解析成 4.0，等于把止损设在 4 美元（形同裸奔）
        if re.search(r"[\d.,]+\s*单", t):
            return ParsedEvent(IGNORE, raw=raw, note="战绩统计消息，不是价格")
        # 挂单计划式写法：「#BTCUSDT ⤴️ 分批進場 62000-62300 / 分批止盈 63000-63800
        # / 止損 61500」。这是给还没成交的限价单排的计划，不是持仓更新。
        # 历史 398 条带币种 TPSL 里 379 条是这种，且价位与现价差几万刀 ——
        # 若我们恰好持着 BTC，amend 会拿这些价去改真实仓位的止盈止损。
        # 2026-12-09：补全词表——「埋伏多单/埋伏空单/埋伏多/埋伏空/分批」
        # 归一化后都不含「埋伏单」三连，旧词表漏掉 17 条真实样本。
        # 2027-01-01：挂单计划不再一律 IGNORE —— 升级为限价跟单（用户确认）。
        # 完整解析（币种+进场区间+方向自洽）产出 OPEN+is_limit=True，交给
        # executor.place_limit 挂限价单、housekeeping 检测成交/超时撤单；
        # 要素缺失或方向矛盾仍 IGNORE（宁可漏单，不能开反方向）。
        # 注意：挂单计划只产出「新开仓」事件；若我们恰好持着同币种仓位，
        # 这条不会走到下面的 TPSL amend 逻辑（先 return 了），隔离不变。
        if re.search(r"埋伏|分批", t) or "挂单买点" in t:
            ev = _parse_limit_plan(t, raw, symbol)
            if ev is not None:
                return ev
            return ParsedEvent(IGNORE, raw=raw, note="挂单计划(埋伏/分批)，非持仓更新")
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
        elif sl_move is not None:
            ev.sl = sl_move
            ev.sl_move = True
            ev.note = (ev.note + " | 止损移位指令").strip(" |")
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

    # ===== 2026-11-23：无币种的「明确离场指令」也能平仓 =====
    # 频道喊「出局」「跑了」「成本出了」「已平仓」常不带 #币种。
    # CLOSE 以前硬性要求 symbol → 这类全部 IGNORE → 频道喊走了程序还留仓。
    # 用户设了 skip_new_if_position_open（一次一仓），无币种归属唯一持仓是安全的。
    # 关键：只认「明确指令语气」，含建议/描述词的一律跳过，防止误平。
    _nosym_exit = False
    if not symbol:
        _clear = any(k in t for k in (
            "已平仓", "平仓了", "出局", "跑了", "成本出了", "成本出来",
            "成本走了", "成本附近", "成本出", "扫保本", "已离场", "离场", "保本离场",
            "全平", "清仓", "扫损"))
        _advice = any(k in t for k in ADVICE_WORDS)
        _describe = any(k in t for k in DESCRIBE_WORDS)
        # 「离场」太泛（有「从进场到离场」这种广告），单独出现时要求短句
        if _clear and not _advice and not _describe:
            _nosym_exit = True
    if _nosym_exit:
        close_dir = ""
        if "多单" in t or "做多" in t:
            close_dir = "long"
        elif "空单" in t or "做空" in t:
            close_dir = "short"
        return ParsedEvent(CLOSE, symbol="", direction=close_dir, raw=raw,
                           note="无币种明确离场，交上层归属实际持仓")

    # 2026-11-23：「TP3超额止盈 10倍收益已落袋 / TP2已触发平仓 五倍收益已落袋」
    # 这类带精确币种 + 明确「已落袋」= 这一单彻底结束、全部平仓。
    # 必须在 TP_HIT 分支之前判定，否则会被当成「只移损」→ 仓位没平、下一单来了旧仓还挂着。
    # 反例「底仓格局…此单已完全落袋」带保留词 → 不判全平。
    _done_exit = bool(symbol and any(k in t for k in ("已落袋", "落袋💵", "落袋💰"))
                      and not any(k in t for k in
                                  ("底仓", "底倉", "放飞", "放飛", "格局",
                                   "留仓", "留倉", "继续持有", "繼續持有")))
    # 2026-12-01：带币名的 CLOSE 也要检查「保留词」——
    # 「#XAG 还在成本附近，可继续持有」以前命中 CLOSE_KEYS 就判离场，
    # 会被上层当成离场信号误平仓。只有 _done_exit（已落袋）单独处理过保留词。
    _hold_word = any(k in t for k in (
        "底仓", "底倉", "放飞", "放飛", "格局", "留仓", "留倉",
        "继续持有", "繼續持有", "可继续持有", "可繼續持有", "不走了"))
    # 2026-12-02：条件语气的「离场」不是当前指令——
    # 「#CT 修改止损位置 止盈：0,156.（如果还站上去了那就算了离场）」
    # 主体是改价位，括号里是假设。旧版命中离场词就市价平仓（且 CT 在币安
    # 根本不存在 → -1121）。带「如果/要是/若…就/那就算了」时不当离场。
    _cond_leave = bool(re.search(
        r"(如果|要是|如若|一旦|倘若|若).{0,40}(就|那|便|则|則)?"
        r"(算了|离场|離場|走|出|平|跑)", t))
    if (symbol and (_hold_word or _cond_leave) and not _done_exit
            and any(k in t for k in CLOSE_KEYS)):
        return ParsedEvent(IGNORE, raw=raw,
                           note="含离场词但同时含保留/条件语气，按不立即离场处理")
    # 2026-12-09：频道真实播报「#RAVE 多单（20x） 止损」= 这单止损出局，
    # 旧版因 CLOSE_KEYS 不含裸「止损」、且 symbol 未提取而整条 IGNORE →
    # bot 不主动平仓，只能等交易所兜底止损单成交（用户实测亏损）。
    # 精确限定格式，避免误伤开仓信号「#BTC 现价多 止损：68000」：
    #   ① 有币名  ② 有「多单/空单」方向词  ③ 有裸「止损/止損」
    #   ④ 没有「止损：数字」价位  ⑤ 没有「现价/市价」开仓词
    _stop_loss_exit = bool(
        symbol
        and ("多单" in t or "空单" in t or "做多" in t or "做空" in t)
        and re.search(r"止[损損]", t)
        and not re.search(r"止[损損]\s*[：:]\s*\d", t)
        and not re.search(r"(现价|現價|市价|市價)\s*(多|空)", t)
        # 「遗憾止损/可惜/不用道歉」是频道复盘过去那一单，不是当前平仓指令。
        # 若恰好持有同币新仓，误判 CLOSE 会平掉好仓。
        and not re.search(r"遗憾|遺憾|可惜|不用道歉|九单损一单", t)
        # 「移動/調整/修改/上移止損」是 TP1 到达后的移损动作，不是止损出局
        # （用例：#SOL 多單 TP1 已到，移動止損 → 必须走 TP_HIT）
        and not re.search(r"(移动|移動|调整|調整|修改|上移|下移|重新设|重新設)止[损損]", t))
    if symbol and (any(k in t for k in CLOSE_KEYS) or _done_exit
                   or _stop_loss_exit):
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
    # 2026-12-07：排除「战绩播报」——频道会发「今日止盈1️⃣單 #SOL TP1 +593%
    # 聯繫助理加入會員群」，这是战绩广告不是真实持仓信号。若我们恰好持有
    # SOL，会被它误触发 TP1 移动止损。强特征词只在 TP_HIT 分支拦截，
    # 不影响真实的「#SOL TP1 已到」通知。
    _brag_marks = ("今日止盈", "今日止賺", "今天止盈", "今天止賺",
                   "均穩定止盈", "均稳定止盈", "核動力", "核动力",
                   "加入會員", "加入会员",
                   "聯繫助理", "联系助理", "免費永久", "免费永久",
                   "上电视", "上電視", "感謝信任", "感谢信任")
    # 2026-12-11：补战绩语气词（历史 81 条战绩被误判成 TP_HIT/BE/PM，
    # 带币名的会误移止损/误保本，如「#KAITO TP2止盈，四倍拿下，
    # 恭喜跟上的小夥伴們穩穩收米啦」→ TP_HIT KAITO L2）。
    # 只在这些【事后战绩语气】出现时拦，不碰「#TAG 第二止盈拿下」
    # 「#TAG TP2止盈抵达，成功摸顶拿下」这类真实到达通知。
    _brag_tone = ("收米", "恭喜", "昨日", "昨天", "吃肉",
                  "跟上的", "跟上吃肉", "四倍", "翻倍拿下",
                  "收益拿下", "回報", "回报", "跟单", "跟單")
    if any(k in t for k in _brag_marks) or any(k in t for k in _brag_tone):
        # 2026-12-11 修订：频道习惯在【真实到达通知】里顺带恭喜/收米，
        # 如「#ICP TP2止盈已觸發，恭喜跟上的小夥伴們」「#ENA TP3️⃣已觸發，
        # 恭喜…吃肉啦」。一刀切会漏掉20条真实移损（主网前实测）。
        # 放行条件：带 #币名 + 明确到达动词（已触发/已抵达/触发/抵达）。
        # 纯战绩「#KAITO TP2止盈，四倍拿下，恭喜…收米啦」没有到达动词，
        # 仍被拦。
        _has_coin = bool(re.search(r"#\s*[A-Za-z][A-Za-z0-9]{1,14}", t))
        _arrived = bool(re.search(r"(已觸發|已触发|已抵達|已抵达|觸發|触发|抵達|抵达)", t))
        if not (_has_coin and _arrived):
            return ParsedEvent(IGNORE, raw=raw,
                               note="战绩播报/广告，非真实止盈信号")
    # 频道三种写法都要认（2026-11-23 用户反馈「推送了到达TP1但日志没动静」）：
    #   ① 「#SOL TP1」「TP2 已抵达」
    #   ② 「止盈1單」「止盈2️⃣單」「止盈3拿下」= 第几档止盈成交
    #   ③ 「#SOL 第一止盈拿下」「#AIO 第二止盈觸發」= 频道最常用的到达写法
    #      （历史带币种 235 条，是 ch2 真正的主流写法）
    # ② 的数字后面必须紧跟 单/️⃣/拿下/到/了，否则「止盈1.62-1.55」会被误判成 TP1
    # ③ 要排除「接近第一止盈」（还没到）和「第一止盈修改為0.625」（那是价位）
    # 2026-12-15：复盘战绩(可惜/遗憾)不当作当前 TP 到达，避免误移仓。
    # 守卫：含明确离场词的交后面 CLOSE 分支。
    if is_retro_recap(t) and not any(k in t for k in CLOSE_KEYS):
        return ParsedEvent(IGNORE, raw=raw, note="复盘战绩语气(可惜/遗憾)，非当前TP到达")
    level = 0
    # 2026-12-14：「接近/临近/即将/马上 TP1」是【还没到】，不是到达。
    # 旧版只在「第N次止盈」分支排除了「接近」，TP1 / 止盈1單 两种写法漏掉 →
    # 实测「#LYN 两倍获利，接近TP1，求稳可先行手动减仓」被判成 TP1 已到达，
    # 止损被提前移到 TP1 外侧（现价预检挡住立即触发后会退到成本保本），
    # 一次正常回调就被扫出局，后面的行情完全吃不到。
    _not_yet_any = re.search(
        r"(接近|臨近|临近|即將|即将|马上|馬上|快要|快到|逼近|将要|將要|"
        r"准备|準備|预计|預計)"
        r"[^。！\n]{0,4}"
        r"(?:TP\s*[123]|[123]\s*[单單]|[一二三]\s*次?\s*止盈)",
        t, re.IGNORECASE) or _MISS_TP_RE.search(t)
    # 只放弃「到达」判定，不直接 return：同一条消息若还带了真实止盈止损
    # 价位，后面的 TPSL 分支仍要能解析到。
    m = re.search(r"TP\s*([123])", t, re.IGNORECASE)
    if m:
        level = int(m.group(1))
    if not level:
        m = re.search(
            r"止盈\s*([123])\s*(?:单|單|[️⃣]|拿下|到|了|✅)", t)
        if m:
            level = int(m.group(1))
    if not level:
        m = re.search(r"第\s*([123一二三])\s*次?\s*止盈", t)
        if m:
            _tail = t[m.end():m.end() + 6]
            _before = t[max(0, m.start() - 6):m.start()]
            # 2026-12-02：后面跟「跌幅/上涨 N%」不是改价位（历史真实消息
            # 「第二止盈拿下 跌幅9.5%」被旧逻辑当改价而漏判 TP_HIT）。
            # 只有跟小数价格或明确「改为/修改」才算改价位。
            _is_price = bool(re.search(r"[\d]+\.\d+|改[为為]|修改", _tail))
            _not_yet = any(k in _before for k in
                           ("接近", "臨近", "临近", "修改", "改為", "改为"))
            if not _is_price and not _not_yet:
                level = {"一": 1, "二": 2, "三": 3}.get(m.group(1)) or int(m.group(1))
    if _not_yet_any:
        # 三种写法统一在这里归零（上面各自的正则只挡了「第N次止盈」那一种）
        level = 0
        # 2026-12-14（用户确认口径）：这类消息不是「到达」，但也不该什么都不做。
        # 频道喊「接近TP1」时价格通常已经在盈利侧，用户要求按【现价】锁利
        # （现价贴 profit_trail_min_pct 给呼吸空间，绝对档位最远 1.5%），至少不会亏。
        # 复用 PROFIT_MOVE 那套成熟逻辑（含「不优于当前止损就不动」的保护），
        # 是否真的在盈利侧由 trader 再判一次，亏损侧保持原止损不动。
        # 但若这条消息还带了止损价位，说明是改单消息，交给下面 TPSL 分支处理。
        if symbol and "止损" not in t and "停損" not in t:
            _nn = normalize_symbol(symbol)
            if _nn:
                return ParsedEvent(PROFIT_MOVE, symbol=_nn, raw=raw,
                                   note="near_tp")
    if level:
        if symbol:
            norm = normalize_symbol(symbol)
            if norm:
                return ParsedEvent(TP_HIT, symbol=norm, level=level, raw=raw)
        else:
            # 2026-12-07：裸币名（如「BAKE市價多第一止盈觸發」）在开仓分支
            # 被 _perfx 的「止盈」战绩词挡掉，但这里【已确认是 TP_HIT 事件】，
            # 再用 BARE_OPEN_RE 提一次币种即可（44 条真实历史写法）。
            _bm2 = BARE_OPEN_RE.match(t)
            if _bm2:
                _n2 = normalize_symbol(_bm2.group(1).upper())
                if _n2:
                    return ParsedEvent(TP_HIT, symbol=_n2, level=level, raw=raw)
            # 真的没带币种：不猜归属（「止盈2單」也可能是别人的战绩），
            # 但要把事件交出去，让 trader 打一行日志说明「为什么没动」
            return ParsedEvent(TP_HIT, symbol="", level=level, raw=raw)

    # 2026-12-02：带币种 + 盈利语境 + 没写 TP 档位/价位 → 查合约现价移损。
    # 上面的 BREAKEVEN/CLOSE/TP_HIT 都没接住才到这里，不会误伤那些。
    # 排除纯行情分析（含「压力位/支撑位/附近」等且无明确盈利动作词）。
    if symbol and any(k in t for k in PROFIT_KEYS):
        # 排除已离场语境：「出了/不拿了/不拿过夜/走人」是平仓，不是移损
        _pm_exit = any(k in t for k in (
            "出了", "出了不拿", "不拿了", "不拿过夜", "不拿過夜",
            "走人", "落袋", "已离场", "已離場",
            # 2026-12-02：已完成/战绩/讨论/行情分析，不是「正在持仓盈利」
            "已完成", "吃完了", "十倍币已完成", "会有后福", "會有後福",
            "上面有壓力", "上面有压力", "压力位", "壓力位", "支撑位", "支撐位",
            "就跑路", "再接回来", "再接回來",
            # agent 审计：行情复盘/下跌语境/减仓提醒，不是「当前持仓该移损」
            "插针", "插針", "回拉", "在车上", "在車上", "自行", "消息面",
            "跌幅", "下跌", "劫后余生", "劫後餘生",
            "减仓", "減倉", "注意利润", "注意利潤"))
        if not _pm_exit:
            norm = normalize_symbol(symbol)
            if norm:
                return ParsedEvent(PROFIT_MOVE, symbol=norm, raw=raw,
                                   note="带币种盈利语境（无TP档位）→查现价移损")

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
            # 2026-12-01：这是「频道发来的新 TPSL」，不是改单失败的重试。
            # 以前 setdefault 复用了上次 restore 留下的 retry/relaxed，
            # 导致新价位误带 relaxed=True → amend 跳过距离/方向校验，
            # 错误价位也能挂上；retry 也从旧值起算，很快 >3 被永久丢弃。
            out.pop("retry", None)
            out.pop("relaxed", None)
            return out
        return None

    def flush_expired(self, now: float):
        """返回超时但只有一半的数据，供告警"""
        out = []
        for sym, b in list(self._buf.items()):
            if now - b["ts"] <= self.ttl:
                continue
            # 2026-12-08：tp/sl 齐全的是【改单失败后正在退避重试】的项，
            # 不是「频道只发了一半」的半截数据。退避第3次是120秒、第4次
            # 240秒，都超过 ttl=90秒 —— 旧版在这里把它们当成半截数据
            # pop 掉并误告警，导致退避中的重试永远执行不到。
            # 只清理真正缺一边的数据；完整项交给 ready() 按退避时间处理。
            if b.get("tp") is not None and b.get("sl") is not None:
                continue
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
        # 2026-12-08：必须指数退避！旧版 ready() 无退避 → housekeeping 每
        # 15 秒就重试一次，每次 amend 242 权重：1 个币 = 968 权重/分钟，
        # 3 个币 = 2904/分钟直接打满 IP 权重（用户「一天三四单却刷爆」的
        # 真相：不是正常下单，是失败重试风暴）。
        # 退避 30s → 60s → 120s → 240s（上限 300s）。
        _r = b["retry"]
        b["next_try_at"] = time.time() + min(30 * (2 ** max(0, _r - 1)), 300)
        self._buf[symbol] = b

    def ready(self):
        """tp 和 sl 都齐了、且已过退避时间的，供重试"""
        now = time.time()
        return {s: dict(b) for s, b in self._buf.items()
                if b.get("tp") is not None and b.get("sl") is not None
                and now >= b.get("next_try_at", 0)}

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

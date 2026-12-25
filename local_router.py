# local_router.py
"""
小鱼儿桌宠 Phase 1 —— 本地快路径路由器（纯规则 + 零依赖拼音/别名匹配）与本地事件流。

设计目标：
- 纯 Python 标准库、零 LLM、零网络 I/O、单次路由耗时目标 < 5ms（通常 < 0.3ms）。
- 仅拦截高置信度短指令；任何长句、情感倾诉、疑问/条件/转折/闲聊、或未命中白名单的应用指令，
  一律返回 None 交由云端 AstrBot 大脑处理，绝不抢话、绝不误触发。
- 应用类意图（open_app / close_app / focus_app / minimize_app）仅在目标解析到当前白名单中
  实际存在的应用时才命中；执行仍完全走 skill_runtime 权限门控（close_app / open_app 保留桌面确认层）。
- LocalEventFeed 记录近期本地执行结果，在下次走云端对话时作为简短上下文附带，让小鱼儿知晓本地刚发生的事。
"""
from __future__ import annotations

import ntpath
import re
import time
import unicodedata
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any, Optional

from skill_runtime import redact_text, truncate_bytes
from whitelist import AppWhitelist, normalize_name

# =====================================================================
# 轻量零依赖汉字拼音表（覆盖常见中文软件名与 ASR 同音错字）
# =====================================================================

_CHAR_PINYIN: dict[str, str] = {
    "微": "wei", "维": "wei", "为": "wei", "伟": "wei", "位": "wei", "未": "wei",
    "信": "xin", "新": "xin", "辛": "xin", "心": "xin", "星": "xing",
    "记": "ji", "既": "ji", "技": "ji", "计": "ji", "机": "ji", "极": "ji", "集": "ji",
    "事": "shi", "式": "shi", "视": "shi", "市": "shi", "时": "shi", "世": "shi", "试": "shi",
    "本": "ben", "笨": "ben",
    "算": "suan", "酸": "suan",
    "器": "qi", "启": "qi", "企": "qi", "奇": "qi", "汽": "qi", "气": "qi", "七": "qi",
    "网": "wang", "王": "wang", "往": "wang",
    "易": "yi", "艺": "yi", "一": "yi", "议": "yi", "译": "yi", "意": "yi", "音": "yin",
    "云": "yun", "运": "yun", "允": "yun",
    "乐": "yue", "悦": "yue", "阅": "yue", "月": "yue",
    "浏": "liu", "流": "liu", "留": "liu",
    "览": "lan", "蓝": "lan", "懒": "lan",
    "豆": "dou", "斗": "dou", "抖": "dou",
    "包": "bao", "宝": "bao", "报": "bao", "保": "bao",
    "剪": "jian", "简": "jian", "建": "jian", "件": "jian", "键": "jian",
    "映": "ying", "影": "ying", "应": "ying", "英": "ying", "硬": "ying",
    "钉": "ding", "定": "ding", "顶": "ding",
    "飞": "fei", "非": "fei", "肥": "fei",
    "书": "shu", "输": "shu", "数": "shu", "属": "shu", "树": "shu",
    "腾": "teng", "疼": "teng",
    "讯": "xun", "迅": "xun", "寻": "xun",
    "会": "hui", "回": "hui", "绘": "hui", "汇": "hui",
    "酷": "ku", "库": "ku", "苦": "ku",
    "狗": "gou", "购": "gou", "构": "gou",
    "画": "hua", "话": "hua", "化": "hua", "花": "hua",
    "图": "tu", "涂": "tu", "途": "tu", "土": "tu",
    "文": "wen", "问": "wen", "温": "wen",
    "档": "dang", "当": "dang", "党": "dang",
    "表": "biao", "标": "biao",
    "格": "ge", "歌": "ge", "哥": "ge", "个": "ge",
    "演": "yan", "眼": "yan", "研": "yan",
    "示": "shi",
    "贴": "tie", "铁": "tie",
    "板": "ban", "版": "ban", "办": "ban", "半": "ban",
    "蒸": "zheng", "正": "zheng", "整": "zheng",
    "哔": "bi", "必": "bi", "笔": "bi", "比": "bi", "闭": "bi",
    "哩": "li", "里": "li", "力": "li", "历": "li", "立": "li", "理": "li",
    "虎": "hu", "呼": "hu", "护": "hu", "互": "hu", "乎": "hu",
    "牙": "ya", "鸭": "ya", "压": "ya", "雅": "ya",
    "鱼": "yu", "雨": "yu", "语": "yu", "玉": "yu", "预": "yu", "遇": "yu",
    "爱": "ai", "艾": "ai",
    "优": "you", "有": "you", "友": "you", "游": "you", "邮": "you", "右": "you", "悠": "you",
    "速": "su", "素": "su", "苏": "su", "宿": "su",
    "灯": "deng", "登": "deng", "等": "deng",
    "光": "guang", "广": "guang", "逛": "guang",
    "软": "ruan", "程": "cheng", "序": "xu", "后": "hou", "戏": "xi", "神": "shen", "奇": "qi",
    "芒": "mang", "忙": "mang",
    "果": "guo", "国": "guo", "过": "guo",
    "知": "zhi", "智": "zhi", "支": "zhi", "直": "zhi", "纸": "zhi",
    "小": "xiao", "校": "xiao", "笑": "xiao", "消": "xiao",
    "红": "hong", "宏": "hong", "洪": "hong",
    "淘": "tao", "桃": "tao", "套": "tao",
    "京": "jing", "精": "jing", "静": "jing", "镜": "jing", "经": "jing",
    "东": "dong", "动": "dong", "懂": "dong", "冬": "dong",
    "美": "mei", "每": "mei", "媒": "mei", "没": "mei",
    "团": "tuan",
    "高": "gao", "搞": "gao", "告": "gao",
    "德": "de", "得": "de", "的": "de",
    "百": "bai", "白": "bai", "拜": "bai",
    "度": "du", "读": "du", "独": "du", "毒": "du",
    "雷": "lei", "类": "lei", "累": "lei",
    "夸": "kua", "跨": "kua",
    "克": "ke", "科": "ke", "客": "ke", "课": "ke", "可": "ke",
    "搜": "sou", "收": "shou", "手": "shou", "首": "shou", "守": "shou",
    "入": "ru", "如": "ru",
    "法": "fa", "发": "fa",
    "金": "jin", "今": "jin", "进": "jin", "近": "jin",
    "山": "shan", "闪": "shan", "删": "shan",
    "道": "dao", "到": "dao", "导": "dao", "倒": "dao",
    "词": "ci", "次": "ci", "磁": "ci",
    "典": "dian", "点": "dian", "电": "dian", "店": "dian",
    "翻": "fan", "反": "fan", "繁": "fan",
    "箱": "xiang", "相": "xiang", "想": "xiang", "像": "xiang", "向": "xiang",
    "日": "ri",
    "钟": "zhong", "中": "zhong", "重": "zhong", "终": "zhong",
    "截": "jie", "节": "jie", "结": "jie", "接": "jie", "解": "jie",
    "屏": "ping", "平": "ping", "评": "ping", "苹": "ping",
    "录": "lu", "路": "lu", "绿": "lv", "律": "lv",
    "谷": "gu", "固": "gu", "古": "gu",
    "软": "ruan",
    "工": "gong", "公": "gong", "功": "gong", "共": "gong",
    "具": "ju", "局": "ju", "剧": "ju", "聚": "ju",
    "代": "dai", "带": "dai", "大": "da", "打": "da", "达": "da",
    "码": "ma", "马": "ma", "吗": "ma",
    "编": "bian", "便": "bian", "变": "bian",
    "辑": "ji",
    "平": "ping", "台": "tai", "太": "tai",
    "站": "zhan", "战": "zhan", "展": "zhan",
    "播": "bo", "波": "bo", "博": "bo",
    "放": "fang", "方": "fang", "防": "fang", "房": "fang",
    "聊": "liao", "料": "liao", "了": "le",
    "天": "tian", "添": "tian", "甜": "tian",
    "盘": "pan", "判": "pan",
    "扣": "kou", "口": "kou",
    "鹅": "e",
    "狐": "hu", "火": "huo", "活": "huo", "或": "huo",
    "星": "xing", "行": "xing", "型": "xing", "兴": "xing",
    "空": "kong", "控": "kong",
    "管": "guan", "关": "guan", "观": "guan", "官": "guan",
    "家": "jia", "加": "jia", "佳": "jia", "假": "jia",
    "助": "zhu", "主": "zhu", "注": "zhu", "住": "zhu",
    "脑": "nao", "闹": "nao",
    "桌": "zhuo", "卓": "zhuo",
    "面": "mian", "免": "mian",
    "端": "duan", "短": "duan", "断": "duan",
    "客": "ke", "户": "hu",
}

# 常见桌面软件中英文/拼音/ASR 谐音同义词组（仅用于匹配已登记在白名单中的应用）
_SYNONYM_GROUPS: tuple[tuple[str, ...], ...] = (
    ("微信", "wechat", "weixin", "wx", "微辛", "维信", "为信"),
    ("企业微信", "wecom", "wxwork", "企微"),
    ("qq", "扣扣", "企鹅", "qqnt"),
    ("记事本", "notepad", "jishiben", "记事", "既事本"),
    ("计算器", "calc", "calculator", "jisuanqi"),
    ("网易云音乐", "网易云", "cloudmusic", "wangyiyun", "云音乐", "网抑云"),
    ("qq音乐", "qqmusic", "扣扣音乐"),
    ("酷狗音乐", "酷狗", "kugou"),
    ("豆包", "doubao", "豆宝", "刀包", "刀博", "逗包", "兜包", "导博", "豆光", "灯播"),
    ("uu加速器", "网易uu加速器", "uu", "uu加速", "悠悠加速器", "网易悠悠加速器", "优优加速器", "游游加速器", "youyoujiasuqi", "uujiasuqi", "悠悠加速", "优优加速", "uubooster"),
    ("雷神加速器", "雷神", "nn加速器"),
    ("奇游加速器", "奇游"),
    ("chrome", "谷歌", "谷歌浏览器", "googlechrome"),
    ("edge", "msedge", "微软浏览器", "爱奇浏览器"),
    ("firefox", "火狐", "火狐浏览器"),
    ("vscode", "code", "visualstudio", "visualstudiocode", "代码编辑器"),
    ("steam", "蒸汽", "蒸汽平台"),
    ("bilibili", "哔哩哔哩", "b站", "小破站", "bililive"),
    ("抖音", "douyin", "tiktok"),
    ("钉钉", "dingtalk", "dingding"),
    ("飞书", "feishu", "lark"),
    ("腾讯会议", "wemeet", "tencentmeeting"),
    ("wps", "wpsoffice", "金山文档"),
    ("剪映", "jianying", "jianyingpro", "capcut"),
    ("百度网盘", "baidunetdisk", "网盘", "度盘"),
    ("夸克", "quark", "夸克网盘"),
    ("迅雷", "thunder", "xunlei"),
    ("画图", "mspaint", "paint"),
    ("obsidian", "黑曜石"),
    ("notion", "诺神"),
    ("discord", "dc"),
    ("telegram", "tg", "电报"),
    ("potplayer", "播放器"),
)


def to_pinyin_key(text: str) -> str:
    """无第三方依赖的轻量拼音键：中文按表转无声调拼音，ASCII 字母数字小写保留。"""
    norm = normalize_name(text)
    if not norm:
        return ""
    parts: list[str] = []
    for ch in norm:
        if ch in _CHAR_PINYIN:
            parts.append(_CHAR_PINYIN[ch])
        elif ("a" <= ch <= "z") or ("0" <= ch <= "9"):
            parts.append(ch)
        else:
            parts.append(ch)
    return "".join(parts)


def to_pinyin_initials(text: str) -> str:
    """提取拼音首字母缩写（仅对纯中文或含中文应用名生成，长度>=2才有效）。"""
    norm = normalize_name(text)
    if not norm:
        return ""
    initials: list[str] = []
    has_cjk = False
    for ch in norm:
        if ch in _CHAR_PINYIN:
            has_cjk = True
            initials.append(_CHAR_PINYIN[ch][0])
        elif ("a" <= ch <= "z") or ("0" <= ch <= "9"):
            initials.append(ch)
    if not has_cjk or len(initials) < 2:
        return ""
    return "".join(initials)


class AppAliasIndex:
    """
    面向当前 AppWhitelist 的 O(1) 反向别名与拼音索引。
    - 仅索引白名单中实际存在的应用；
    - 多应用冲突的模糊键（如两个应用都叫“音乐”）自动置为 None，绝不误猜。
    """

    def __init__(self, whitelist: Optional[AppWhitelist] = None) -> None:
        self._exact: dict[str, str] = {}
        self._alias_map: dict[str, Optional[str]] = {}
        self._pinyin_map: dict[str, Optional[str]] = {}
        self._substring_keys: list[tuple[str, str]] = []
        self._pinyin_substrings: list[tuple[str, str]] = []
        if whitelist is not None:
            self.rebuild(whitelist)

    def _put_unique(self, table: dict[str, Optional[str]], key: str, canonical: str) -> None:
        if not key:
            return
        prev = table.get(key)
        if prev is None and key in table:
            return  # 已经标记为歧义
        if prev is not None and prev != canonical:
            table[key] = None  # 歧义，交给云端
            return
        table[key] = canonical

    def rebuild(self, whitelist: AppWhitelist) -> None:
        self._exact.clear()
        self._alias_map.clear()
        self._pinyin_map.clear()
        self._substring_keys.clear()
        self._pinyin_substrings.clear()

        # 预处理同义词组：norm -> group
        group_by_key: dict[str, tuple[str, ...]] = {}
        for grp in _SYNONYM_GROUPS:
            norm_grp = tuple(normalize_name(item) for item in grp if normalize_name(item))
            for k in norm_grp:
                group_by_key[k] = norm_grp

        for norm_key, entry in whitelist.entries.items():
            canonical = entry.name
            self._exact[norm_key] = canonical
            self._put_unique(self._alias_map, norm_key, canonical)

            # exe 基名（去 .exe）
            exe_stem = normalize_name(ntpath.splitext(ntpath.basename(entry.path))[0])
            if exe_stem and len(exe_stem) >= 2:
                self._put_unique(self._alias_map, exe_stem, canonical)

            # 拼音全拼与首字母
            py = to_pinyin_key(canonical)
            if py and len(py) >= 2:
                self._put_unique(self._pinyin_map, py, canonical)
            ini = to_pinyin_initials(canonical)
            if ini and len(ini) >= 3:
                self._put_unique(self._alias_map, ini, canonical)

            # 同义词组扩展
            matched_groups: list[tuple[str, ...]] = []
            for probe in (norm_key, exe_stem, py):
                if probe and probe in group_by_key:
                    matched_groups.append(group_by_key[probe])
            for grp in matched_groups:
                for syn in grp:
                    self._put_unique(self._alias_map, syn, canonical)
                    syn_py = to_pinyin_key(syn)
                    if syn_py and len(syn_py) >= 2:
                        self._put_unique(self._pinyin_map, syn_py, canonical)

        # 显式配置的白名单 aliases
        for alias_key, target_key in whitelist.aliases.items():
            entry = whitelist.entries.get(target_key)
            if entry is not None:
                self._exact[alias_key] = entry.name
                self._put_unique(self._alias_map, alias_key, entry.name)
                apy = to_pinyin_key(alias_key)
                if apy and len(apy) >= 2:
                    self._put_unique(self._pinyin_map, apy, entry.name)

        # 构建最长包含匹配索引（按 key 长度降序，仅收录长度>=2 且无歧义的键）
        self._substring_keys = sorted(
            ((k, v) for k, v in self._alias_map.items() if v is not None and len(k) >= 2),
            key=lambda kv: len(kv[0]),
            reverse=True,
        )
        self._pinyin_substrings = sorted(
            ((k, v) for k, v in self._pinyin_map.items() if v is not None and len(k) >= 4),
            key=lambda kv: len(kv[0]),
            reverse=True,
        )

    def _longest_contained(self, needle_space: str, candidates: list[tuple[str, str]]) -> Optional[str]:
        if not needle_space or not candidates:
            return None
        best_len = 0
        best_canonicals: set[str] = set()
        for key, canonical in candidates:
            if len(key) < best_len:
                break
            if key in needle_space:
                if len(key) > best_len:
                    best_len = len(key)
                    best_canonicals = {canonical}
                else:
                    best_canonicals.add(canonical)
        if len(best_canonicals) == 1:
            return next(iter(best_canonicals))
        return None

    def _fuzzy_match(self, key: str, py: str) -> Optional[str]:
        """仅针对白名单中存在的条目做高阈值模糊/拼音相似匹配，歧义时返回 None。"""
        if len(key) < 2:
            return None
        scores: dict[str, float] = {}
        for cand_key, canonical in self._substring_keys:
            if abs(len(cand_key) - len(key)) > max(2, len(cand_key) // 2):
                continue
            r = SequenceMatcher(None, key, cand_key).ratio()
            if r > scores.get(canonical, 0.0):
                scores[canonical] = r
        if py and len(py) >= 4:
            for cand_py, canonical in self._pinyin_substrings:
                if abs(len(cand_py) - len(py)) > max(3, len(cand_py) // 2):
                    continue
                r = SequenceMatcher(None, py, cand_py).ratio()
                if r > scores.get(canonical, 0.0):
                    scores[canonical] = r
        if not scores:
            return None
        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        top_canonical, top_score = ranked[0]
        if top_score < 0.78:
            return None
        if len(ranked) > 1 and (top_score - ranked[1][1]) < 0.08:
            return None
        return top_canonical

    def resolve(self, raw_target: str) -> Optional[str]:
        if not isinstance(raw_target, str):
            return None
        key = normalize_name(raw_target)
        if not key or len(key) > 48:
            return None
        # 1. 精确匹配优先
        if key in self._exact:
            return self._exact[key]
        # 2. 别名 / 同义词 / exe 基名匹配
        hit = self._alias_map.get(key)
        if hit:
            return hit
        # 3. 拼音同音精确匹配（解决 ASR 同音错字）
        py = to_pinyin_key(raw_target)
        if py:
            py_hit = self._pinyin_map.get(py)
            if py_hit:
                return py_hit
        # 4. 语句/目标内包含白名单名称或别名：最长匹配优先
        contained = self._longest_contained(key, self._substring_keys)
        if contained:
            return contained
        # 5. 拼音最长包含匹配
        if py:
            py_contained = self._longest_contained(py, self._pinyin_substrings)
            if py_contained:
                return py_contained
        # 6. 轻量模糊匹配（仅针对白名单已有项且无歧义）
        return self._fuzzy_match(key, py)


# =====================================================================
# 本地快路径路由器
# =====================================================================

@dataclass(slots=True)
class RouteMatch:
    intent: str
    skill_id: Optional[str]
    args: dict[str, Any] = field(default_factory=dict)
    confidence: float = 1.0
    reason: str = ""
    matched_rule: str = ""


MAX_FASTPATH_CHARS = 32

_TRIM_PUNCT_RE = re.compile(r"^[\s，,。\.！!？\?、~～…·'\"“”‘’]+|[\s，,。\.！!？\?、~～…·'\"“”‘’]+$")
_MULTI_CLAUSE_RE = re.compile(r"[。！？!?；;，,、]{1}")

# 常见唤醒词（含重复呼喊与常见 ASR 误听：小飞鱼/小语/小余）
_WAKE_PREFIX_RE = re.compile(
    r"^(?:(?:小鱼儿|小飞鱼|鱼儿|小鱼|小语|小余)[，,、\s]*)+"
)

# 可选唤醒词与礼貌/口语填充前缀（仅剥离句首）
_PREFIX_RE = re.compile(
    r"^(?:(?:小鱼儿|小飞鱼|鱼儿|小鱼|小语|小余)[，,、\s]*)*"
    r"(?:(?:我说的是|我是说|我想让你|我想|我要|请|麻烦|帮我|给我|帮忙|快点|快|赶紧|顺便|顺手|现在|先|再|去|来|彻底|强行|直接|那个|这个|嗯|啊|诶|哎)+[，,、\s]*)*"
)
# 可选句尾语气助词（仅剥离句尾）
_SUFFIX_RE = re.compile(r"(?:好不好|好吗|行不行|行吗|可以吗|一下子|一下|下|吧|呀|啦|哦|喔|咯|嘛|哈|啊)+$")

# 敏感技能语音确认/拒绝短语（仅在存在待确认技能时启用，平时不拦截）
_CONFIRM_REMEMBER_EXACT = frozenset({
    "以后直接打开", "以后都直接打开", "下次直接打开", "以后直接开", "以后不用问",
    "以后不用问了", "以后别问了", "记住", "记住允许", "允许并记住", "总是允许",
    "永远允许", "以后自动打开",
    "以后直接输入", "以后都直接输入", "下次直接输入", "以后直接打字", "以后都直接打字",
    "下次直接打字", "以后自动输入",
})
_CONFIRM_APPROVE_EXACT = frozenset({
    "确认", "确定", "允许", "同意", "好的", "好", "好呀", "好哒", "是的", "是", "对",
    "关吧", "关掉", "关闭", "关了", "执行", "可以", "行", "行吧", "ok", "yes", "准了",
    "确认关闭", "确认打开", "允许执行", "同意执行",
})
_CONFIRM_DENY_EXACT = frozenset({
    "取消", "拒绝", "不要", "不", "不用", "算了", "别", "别关", "不关", "别开", "不开",
    "停止", "停", "不同意", "不允许", "no", "cancel", "deny",
})

# 随时打断说话（闭嘴/停/别说了）短语
_STOP_SPEECH_EXACT = frozenset({
    "闭嘴", "停", "停下", "停一下", "停止", "停止说话", "别说了", "不要说了",
    "不用说了", "别讲了", "不要讲了", "先别说了", "先别讲了", "别念了", "不要念了",
    "安静", "安静点", "住口", "住嘴", "打住", "够了", "别说话", "不要说话",
    "stop", "shut up", "quiet", "silence",
})


def is_stop_speech_utterance(text: Any) -> bool:
    """判断用户输入是否为随时打断/停止说话指令（闭嘴/停/别说了等）。"""
    if not isinstance(text, str):
        return False
    raw = unicodedata.normalize("NFKC", text).strip()
    raw = _TRAIL_EMOJI_RE.sub("", raw).strip()
    if not raw:
        return False
    s = _TRIM_PUNCT_RE.sub("", raw)
    s = _WAKE_PREFIX_RE.sub("", s)
    s = _TRIM_PUNCT_RE.sub("", s)
    s = _SUFFIX_RE.sub("", s)
    s = _TRIM_PUNCT_RE.sub("", s)
    low = s.lower()
    if not low or len(low) > 12:
        return False
    return low in _STOP_SPEECH_EXACT


def match_confirm_decision(text: Any) -> Optional[tuple[bool, bool]]:
    """
    在敏感技能等待确认期间解析用户语音回复：
    - 返回 (True, True) 表示明确允许且记住“以后直接打开”；
    - 返回 (True, False) 表示明确允许（仅本次）；
    - 返回 (False, False) 表示明确拒绝/取消；
    - 返回 None 表示非确认类语音。
    """
    if not isinstance(text, str):
        return None
    raw = unicodedata.normalize("NFKC", text).strip()
    if not raw:
        return None
    s = _TRIM_PUNCT_RE.sub("", raw)
    s = _WAKE_PREFIX_RE.sub("", s)
    s = _TRIM_PUNCT_RE.sub("", s)
    s = _SUFFIX_RE.sub("", s)
    s = _TRIM_PUNCT_RE.sub("", s)
    low = s.lower()
    if not low or len(low) > 14:
        return None
    if low in _CONFIRM_REMEMBER_EXACT:
        return (True, True)
    if low in _CONFIRM_APPROVE_EXACT:
        return (True, False)
    if low in _CONFIRM_DENY_EXACT:
        return (False, False)
    return None


def match_confirm_utterance(text: Any) -> Optional[bool]:
    """
    兼容接口：在敏感技能等待确认期间解析用户语音回复：
    - 返回 True 表示明确允许；
    - 返回 False 表示明确拒绝/取消；
    - 返回 None 表示非确认类语音（保持等待或交由其他逻辑）。
    """
    dec = match_confirm_decision(text)
    return dec[0] if dec is not None else None

# 闲聊、情绪、假设、转折、过去/将来叙事词 -> 一律回退云端
_CLOUD_GUARD_WORDS: tuple[str, ...] = (
    "为什么", "怎么", "干嘛", "干什么", "如果", "要是", "假如", "虽然", "但是", "不过",
    "因为", "所以", "居然", "竟然", "刚才", "刚刚", "昨天", "明天", "以前", "上次",
    "下次", "以后", "一直", "总是", "老是", "有时候", "难过", "开心", "高兴", "生气",
    "烦死", "累死", "喜欢", "讨厌", "觉得", "感觉", "心情", "压力", "委屈", "崩溃",
    "想你", "陪我", "聊聊", "聊天", "讲个", "告诉我", "知不知道", "是不是", "有没有",
    "能不能帮我想", "帮我想", "怎么回事", "怎么办", "好玩吗", "好用吗",
)

# 否定/阻止词（避免“别打开微信”“不要关闭记事本”被误执行）
_NEGATION_PREFIXES: tuple[str, ...] = (
    "别", "不要", "不用", "不想", "没必要", "千万别", "先别", "算了", "不用帮我", "别帮我",
)

# 1. 语音监听控制（暂停 / 恢复）
_PAUSE_VOICE_EXACT = frozenset({
    "暂停语音", "暂停监听", "停止监听", "停止语音", "关闭语音", "关闭麦克风", "关掉麦克风",
    "闭麦", "麦克风静音", "先别听", "先别听了", "别听了", "不要听了", "暂停听", "休息一下别听",
})
_RESUME_VOICE_EXACT = frozenset({
    "恢复语音", "恢复监听", "继续监听", "继续听", "开启语音", "打开语音", "打开麦克风",
    "开麦", "取消闭麦", "开始监听",
})

# 2. 查时间/日期（允许带问号）
_TELL_TIME_RE = re.compile(
    r"^(?:现在几点(?:钟)?(?:了)?|几点(?:钟)?(?:了)?|几时(?:了)?|"
    r"现在(?:是什么|什么)时间(?:了)?|(?:查看|当前)时间|报个?时|报下时|"
    r"今天(?:是)?(?:星期几|周几|礼拜几|几月几号|几号|几日|什么日子)(?:了)?)$"
)

# 2b. 系统状态 / 电量 / CPU 查询（允许带问号）
_SYSTEM_INFO_RE = re.compile(
    r"^(?:(?:查看|查一下|查下|看看|看下)?(?:系统状态|电脑状态|电脑信息|系统信息|电池状态|电池电量|电量|cpu(?:负载|使用率|占用)?)|"
    r"(?:电脑|笔记本|电池)?(?:还有多少电|剩多少电|还有电吗|电量多少|电量是多少|多少电了?|cpu(?:负载|使用率|占用)?(?:多少|是多少|高不高)))$",
    re.IGNORECASE,
)

# 3. 音量与媒体控制
_MEDIA_RULES: tuple[tuple[re.Pattern[str], str, dict[str, Any]], ...] = (
    (
        re.compile(r"^(?:音量(?:调|放|弄)?大(?:一点|一些|些|点)?|声音(?:调|放|弄)?大(?:一点|一些|些|点)?|调大音量|调大声音|加大音量|增大音量|音量加|声音加|大声点|大点声)$"),
        "volume_up",
        {"action": "volume_up", "steps": 3},
    ),
    (
        re.compile(r"^(?:音量(?:调|放|弄)?小(?:一点|一些|些|点)?|声音(?:调|放|弄)?小(?:一点|一些|些|点)?|调小音量|调小声音|减小音量|降低音量|音量减|声音减|小声点|小点声)$"),
        "volume_down",
        {"action": "volume_down", "steps": 3},
    ),
    (
        re.compile(r"^(?:静音|取消静音|解除静音|系统静音|电脑静音|关掉声音|关闭声音|恢复声音|打开声音)$"),
        "volume_mute",
        {"action": "volume_mute"},
    ),
    (
        re.compile(r"^(?:暂停播放|暂停音乐|继续播放|播放音乐|恢复播放|音乐暂停|播放暂停|放歌)$"),
        "play_pause",
        {"action": "play_pause"},
    ),
    (
        re.compile(r"^(?:下一首|切歌|换一首歌?|换首歌|下一曲|切下一首|切下一曲)$"),
        "next_track",
        {"action": "next_track"},
    ),
    (
        re.compile(r"^(?:上一首|上一曲|切上一首|退回上一首|换回上一首)$"),
        "prev_track",
        {"action": "prev_track"},
    ),
    (
        re.compile(r"^(?:停止播放|停止音乐)$"),
        "stop",
        {"action": "stop"},
    ),
)

# 4. 桌宠动作触发
_MOTION_RULES: tuple[tuple[re.Pattern[str], dict[str, Any]], ...] = (
    (re.compile(r"^(?:伸个?懒腰|做个?伸懒腰|做个?动作|表演(?:一下)?|来个?动作)$"), {"clip_id": "idle_stretch_01"}),
    (re.compile(r"^(?:转个?圈|转圈圈)$"), {"clip_id": "emotion_calm_01"}),
    (re.compile(r"^(?:打个?哈欠)$"), {"clip_id": "emotion_sleepy_01"}),
    (re.compile(r"^(?:开心跳|跳个?舞|跳支舞|跳一跳)$"), {"clip_id": "emotion_happy_01"}),
    (re.compile(r"^(?:害羞|脸红|卖个?萌)$"), {"clip_id": "emotion_shy_01"}),
    (re.compile(r"^(?:挥挥手|打个?招呼|行个?礼)$"), {"clip_id": "emotion_excited_01"}),
)

# 5~8. 白名单应用控制句式
_FOCUS_APP_RE = re.compile(
    r"^(?:(?:切换到|切到|切回|切换回|聚焦到?|置前)(?P<t1>.+?)|"
    r"把(?P<t2>.+?)(?:切出来|切到前台|切回前台|置前|显示出来|拉到前台)|"
    r"(?P<t3>.+?)(?:切出来|切到前台))$"
)
_MINIMIZE_APP_RE = re.compile(
    r"^(?:(?:最小化|收起|隐藏)(?P<t1>.+?)(?:窗口)?|"
    r"把(?P<t2>.+?)(?:窗口)?(?:最小化|收起来?|隐藏起来?))$"
)
_CLOSE_APP_RE = re.compile(
    r"^(?:(?:关闭|关掉|关了|退出|结束|杀掉|干掉|清掉|清理)(?:一下)?(?P<t1>.+?)(?:的?后台(?:进程|程序)?|的?进程|的?程序|窗口)?|"
    r"(?:后台)?把(?P<t2>.+?)(?:的?后台(?:进程|程序)?|的?进程|的?程序|窗口)?(?:关闭|关掉|关了|退出|结束|杀掉|干掉|清掉|清理)(?:掉|了)?|"
    r"(?P<t3>.+?)(?:的?后台(?:进程|程序)?|的?进程)(?:关闭|关掉|关了|退出|结束|杀掉|清掉)(?:掉|了)?)$"
)
_OPEN_APP_RE = re.compile(
    r"^(?:(?:打开|启动|开启|运行|开个)(?P<t1>.+?)|"
    r"把(?P<t2>.+?)(?:打开|启动|开启))$"
)

# 9. 向当前聚焦窗口或指定白名单应用输入文字（支持真机 ASR 常见话术如“在此见面输入我喜欢你”“在z code里面输入我喜欢你”）
_TYPE_TEXT_VERB_GROUP = r"(?:输入文字|输入一段文字|输入一句话|输入一下|打一下字|打个字|打字|输入|键入|敲入|打一下|敲一下)"
_TYPE_TEXT_DIRECT_RE = re.compile(
    r"^(?:(?:在这儿|在这里|在此界面|在此见面|在此窗口|在这个界面|在这个窗口|在当前界面|在当前窗口|在输入框|在文本框|在光标处|当前窗口|当前界面|这里|这儿|里面)[，,、\s]*)?"
    r"(?:帮我|给我|请|麻烦|帮忙)?" + _TYPE_TEXT_VERB_GROUP + r"[：:，,、\s]*(?P<text>.+)$"
)
_TYPE_TEXT_IN_APP_RE = re.compile(
    r"^(?:在|给|往)(?P<app>.+?)(?:里面|里|中|界面里?|窗口里?)[，,、\s]*"
    r"(?:帮我|给我|请|麻烦|帮忙)?" + _TYPE_TEXT_VERB_GROUP + r"[：:，,、\s]*(?P<text>.+)$"
)
_TYPE_TEXT_IN_APP_NO_LOC_RE = re.compile(
    r"^(?:在|给|往)(?P<app>[^\s，,。！？?!]{1,24}?)[，,、\s]*"
    r"(?:帮我|给我|请|麻烦|帮忙)?" + _TYPE_TEXT_VERB_GROUP + r"[：:，,、\s]*(?P<text>.+)$"
)
_TYPE_TEXT_BA_RE = re.compile(
    r"^把(?P<text>.+?)(?:输入|打|键入|敲)(?:进去|进来|出来|到当前窗口|到这里)$"
)
_TYPE_TEXT_GENERIC_LOCATIONS = frozenset({
    "此", "此界面", "此见面", "这", "这里", "这儿", "当前", "当前窗口", "当前界面",
    "这个窗口", "这个界面", "输入框", "文本框", "光标处", "这里面",
})
_TYPE_TEXT_QUESTION_GUARD_RE = re.compile(r"^(?:怎么|如何|为什么|能不能|可不可以|会不会|是不是|你会|你能|你可以)")
_TYPE_TEXT_INVALID_TEXT_ONLY = frozenset({"吗", "呢", "呀", "啊", "吧", "什么", "啥", "文字", "字"})
MAX_TYPE_TEXT_UTTERANCE_CHARS = 200

# 剥离目标名称首尾残留的指示词/填充词与“这个软件/软件/应用/程序/后台”修饰语
_TARGET_NOISE_PREFIX_RE = re.compile(
    r"^(?:一下|一下子|这个|那个|这|那|那个啥|就是|叫|名为|叫做|我的|电脑里的|电脑上的|桌面的|桌面上的)+"
)
_TARGET_NOISE_SUFFIX_RE = re.compile(
    r"(?:的)?(?:这个软件|那个软件|这软件|那软件|这款软件|这个应用|那个应用|这应用|那应用|"
    r"这个程序|那个程序|这程序|那程序|这个窗口|那个窗口|这个客户端|那个客户端|"
    r"后台(?:进程|程序|应用|软件)?|进程|程序|窗口|软件|应用|客户端|app|这个|那个|这玩意|那玩意|东西)$",
    re.IGNORECASE,
)


def clean_app_target(raw_target: str) -> str:
    """循环剥离应用目标名首尾的填充词与软件/应用/程序/后台等修饰后缀。"""
    s = _TRIM_PUNCT_RE.sub("", raw_target or "")
    for _ in range(5):
        nxt = _TARGET_NOISE_PREFIX_RE.sub("", s).strip()
        nxt = _TARGET_NOISE_SUFFIX_RE.sub("", nxt).strip()
        nxt = _TRIM_PUNCT_RE.sub("", nxt)
        if nxt == s:
            break
        s = nxt
    return s
# 剥离语音里常见的 Emoji（如 SenseVoice 自动附带的情感表情 😄）
_TRAIL_EMOJI_RE = re.compile(
    "["
    "\U0001F000-\U0001FFFF"
    "\U00002600-\U000027BF"
    "\U0000FE00-\U0000FE0F"
    "\u200d"
    "]+"
)


def _first_group(match: re.Match[str]) -> str:
    for val in match.groupdict().values():
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


class LocalFastPathRouter:
    """
    高置信度本地快路径路由器（纯规则 + 零依赖拼音/别名索引）。
    """

    def __init__(self, whitelist: Optional[AppWhitelist] = None) -> None:
        self._whitelist = whitelist
        self._alias_index = AppAliasIndex(whitelist)

    def refresh_whitelist(self, whitelist: AppWhitelist) -> None:
        self._whitelist = whitelist
        self._alias_index.rebuild(whitelist)

    def _strip_affixes(self, text: str) -> str:
        s = _TRIM_PUNCT_RE.sub("", text.strip())
        s = _PREFIX_RE.sub("", s)
        s = _TRIM_PUNCT_RE.sub("", s)
        s = _SUFFIX_RE.sub("", s)
        return _TRIM_PUNCT_RE.sub("", s)

    def _resolve_app_target(self, raw_target: str) -> Optional[str]:
        cleaned = _TRIM_PUNCT_RE.sub("", raw_target or "")
        if not cleaned:
            return None
        # 先剥离首尾填充词与后缀（如“豆包这个软件” -> “豆包”）再优先匹配
        stripped = clean_app_target(cleaned)
        if stripped:
            hit = self._alias_index.resolve(stripped)
            if hit:
                return hit
        if cleaned != stripped:
            return self._alias_index.resolve(cleaned)
        return None

    def _match_app_intent(self, text: str) -> Optional[RouteMatch]:
        if self._whitelist is None or not text:
            return None
        for intent, skill_id, pattern, rule_name in (
            ("focus_app", "focus_app", _FOCUS_APP_RE, "focus_app"),
            ("minimize_app", "minimize_app", _MINIMIZE_APP_RE, "minimize_app"),
            ("close_app", "close_app", _CLOSE_APP_RE, "close_app"),
            ("open_app", "open_app", _OPEN_APP_RE, "open_app"),
        ):
            m = pattern.match(text)
            if not m:
                continue
            target_raw = _first_group(m)
            canonical = self._resolve_app_target(target_raw)
            if canonical:
                return RouteMatch(
                    intent=intent,
                    skill_id=skill_id,
                    args={"name": canonical},
                    confidence=0.98,
                    reason=f"本地指令：{intent}({canonical})",
                    matched_rule=rule_name,
                )
            return None
        return None

    def _match_type_text_intent(self, raw: str) -> Optional[RouteMatch]:
        """
        识别语音打字/输入指令（必须在 _CLOUD_GUARD_WORDS 检查之前运行，
        避免输入内容中含“喜欢”“开心”等词被闲聊保护误拦）。
        """
        body = _WAKE_PREFIX_RE.sub("", raw).strip()
        body = _TRIM_PUNCT_RE.sub("", body)
        if not body:
            return None
        if any(body.startswith(neg) for neg in _NEGATION_PREFIXES):
            return None
        if _TYPE_TEXT_QUESTION_GUARD_RE.match(body):
            return None

        # 先尝试剥离礼貌/口语前缀（不剥离“在...”）
        politeness_stripped = re.sub(
            r"^(?:(?:我想让你|我想|我要|请|麻烦|帮我|给我|帮忙|快点|快|赶紧|现在|直接)+[，,、\s]*)+",
            "",
            body,
        ).strip()
        probe = politeness_stripped or body
        if any(probe.startswith(neg) for neg in _NEGATION_PREFIXES) or _TYPE_TEXT_QUESTION_GUARD_RE.match(probe):
            return None

        def _clean_payload(val: str) -> str:
            cleaned = _TRIM_PUNCT_RE.sub("", (val or "").strip())
            if not cleaned or cleaned in _TYPE_TEXT_INVALID_TEXT_ONLY:
                return ""
            return cleaned

        # 1) 优先匹配“在<应用>里面输入<文字>”
        m_app = _TYPE_TEXT_IN_APP_RE.match(probe)
        if m_app:
            app_raw = (m_app.group("app") or "").strip()
            text_val = _clean_payload(m_app.group("text") or "")
            if text_val:
                norm_loc = clean_app_target(app_raw)
                if app_raw in _TYPE_TEXT_GENERIC_LOCATIONS or norm_loc in _TYPE_TEXT_GENERIC_LOCATIONS:
                    return RouteMatch(
                        intent="type_text",
                        skill_id="type_text",
                        args={"text": text_val},
                        confidence=0.97,
                        reason=f"本地指令：向当前窗口输入文字({text_val[:16]})",
                        matched_rule="type_text_direct",
                    )
                canonical = self._resolve_app_target(app_raw) if self._whitelist is not None else None
                if canonical:
                    return RouteMatch(
                        intent="type_text",
                        skill_id="type_text",
                        args={"text": text_val, "app": canonical},
                        confidence=0.97,
                        reason=f"本地指令：向{canonical}输入文字({text_val[:16]})",
                        matched_rule="type_text_in_app",
                    )
                # 未命中白名单但属于明确打字句式（如“在输入框里输入...”），仍向当前聚焦窗口输入
                return RouteMatch(
                    intent="type_text",
                    skill_id="type_text",
                    args={"text": text_val},
                    confidence=0.93,
                    reason=f"本地指令：向当前窗口输入文字({text_val[:16]})",
                    matched_rule="type_text_fallback_focused",
                )

        # 2) 直接输入/打字句式：“输入我喜欢你”、“在此见面输入我喜欢你”、“打字你好”
        m_dir = _TYPE_TEXT_DIRECT_RE.match(probe)
        if m_dir:
            text_val = _clean_payload(m_dir.group("text") or "")
            if text_val:
                return RouteMatch(
                    intent="type_text",
                    skill_id="type_text",
                    args={"text": text_val},
                    confidence=0.98,
                    reason=f"本地指令：向当前窗口输入文字({text_val[:16]})",
                    matched_rule="type_text_direct",
                )

        # 3) 省略方位词的“在<白名单应用>输入<文字>”（如“在记事本输入你好”）：仅当命中白名单或通用位置词时放行
        m_app_short = _TYPE_TEXT_IN_APP_NO_LOC_RE.match(probe)
        if m_app_short:
            app_raw = (m_app_short.group("app") or "").strip()
            text_val = _clean_payload(m_app_short.group("text") or "")
            if text_val:
                norm_loc = clean_app_target(app_raw)
                if app_raw in _TYPE_TEXT_GENERIC_LOCATIONS or norm_loc in _TYPE_TEXT_GENERIC_LOCATIONS:
                    return RouteMatch(
                        intent="type_text",
                        skill_id="type_text",
                        args={"text": text_val},
                        confidence=0.96,
                        reason=f"本地指令：向当前窗口输入文字({text_val[:16]})",
                        matched_rule="type_text_direct",
                    )
                canonical = self._resolve_app_target(app_raw) if self._whitelist is not None else None
                if canonical:
                    return RouteMatch(
                        intent="type_text",
                        skill_id="type_text",
                        args={"text": text_val, "app": canonical},
                        confidence=0.96,
                        reason=f"本地指令：向{canonical}输入文字({text_val[:16]})",
                        matched_rule="type_text_in_app",
                    )

        # 4) “把<文字>输入进去/打进去”
        m_ba = _TYPE_TEXT_BA_RE.match(probe)
        if m_ba:
            text_val = _clean_payload(m_ba.group("text") or "")
            if text_val:
                return RouteMatch(
                    intent="type_text",
                    skill_id="type_text",
                    args={"text": text_val},
                    confidence=0.95,
                    reason=f"本地指令：向当前窗口输入文字({text_val[:16]})",
                    matched_rule="type_text_ba",
                )
        return None

    def route(self, text: Any) -> Optional[RouteMatch]:
        if not isinstance(text, str):
            return None
        raw = unicodedata.normalize("NFKC", text).strip()
        raw = _TRAIL_EMOJI_RE.sub("", raw).strip()
        if not raw:
            return None

        # 随时打断说话（闭嘴/停/别说了）最高优先级，先于长度、否定词和闲聊保护检查
        if is_stop_speech_utterance(raw):
            return RouteMatch(
                intent="stop_speech",
                skill_id=None,
                args={},
                confidence=1.0,
                reason="本地指令：停止说话",
                matched_rule="stop_speech",
            )

        # 去掉标点和空白后判断长度
        compact_len = len(re.sub(r"[\s，,。\.！!？\?、~～…]+", "", raw))
        if compact_len == 0:
            return None

        # 语音打字/输入指令：先于 _CLOUD_GUARD_WORDS 检查（防止待输入文本里的“喜欢”等词被误拦）
        if compact_len <= MAX_TYPE_TEXT_UTTERANCE_CHARS:
            tt_match = self._match_type_text_intent(raw)
            if tt_match is not None:
                return tt_match

        # 其余本地快路径限制短句，长句一律交云端
        if compact_len > MAX_FASTPATH_CHARS:
            return None

        # 情感/闲聊/条件/因果/叙事词一律交云端
        if any(w in raw for w in _CLOUD_GUARD_WORDS):
            return None

        # 剥离重复唤醒词前缀（如“小鱼小鱼小鱼把豆包后台关闭”）
        body_no_wake = _WAKE_PREFIX_RE.sub("", raw).strip()
        body_no_wake_trimmed = _TRIM_PUNCT_RE.sub("", body_no_wake)

        # 多子句检查：普通多子句交云端；但允许口语重复关闭短语（如“关闭豆包，后台，后台把豆包关了”）
        clauses = [c.strip() for c in _MULTI_CLAUSE_RE.split(body_no_wake_trimmed) if c.strip()]
        if len(clauses) > 1:
            if "?" in raw or "？" in raw or raw.endswith(("吗", "呢")):
                return None
            if any(body_no_wake_trimmed.startswith(neg) for neg in _NEGATION_PREFIXES):
                return None
            # 仅当每个子句都非常简短且至少一个子句明确命中 close_app（其余子句为“后台”等补充或重复）时放行
            if self._whitelist is not None and len(clauses) <= 4:
                close_hits: list[RouteMatch] = []
                non_trivial_other = False
                for cl in clauses:
                    cl_clean = self._strip_affixes(cl)
                    if not cl_clean or cl_clean in ("后台", "后台进程", "进程", "窗口", "全部", "彻底"):
                        continue
                    m_cl = _CLOSE_APP_RE.match(cl_clean)
                    if m_cl:
                        canon = self._resolve_app_target(_first_group(m_cl))
                        if canon:
                            close_hits.append(RouteMatch(
                                intent="close_app",
                                skill_id="close_app",
                                args={"name": canon},
                                confidence=0.96,
                                reason=f"本地指令：close_app({canon})",
                                matched_rule="close_app_clause",
                            ))
                            continue
                    non_trivial_other = True
                if close_hits and not non_trivial_other:
                    targets = {h.args.get("name") for h in close_hits}
                    if len(targets) == 1:
                        return close_hits[0]
            return None

        # 语音暂停/恢复优先精确检查（因为“别听了”含“别”，必须先于否定拦截检查）
        core_no_punct = body_no_wake_trimmed
        core_stripped = self._strip_affixes(raw)
        for cand in (core_no_punct, core_stripped):
            if cand in _PAUSE_VOICE_EXACT:
                return RouteMatch(
                    intent="pause_voice",
                    skill_id=None,
                    args={"paused": True},
                    confidence=1.0,
                    reason="本地指令：暂停语音监听",
                    matched_rule="voice_pause",
                )
            if cand in _RESUME_VOICE_EXACT:
                return RouteMatch(
                    intent="resume_voice",
                    skill_id=None,
                    args={"paused": False},
                    confidence=1.0,
                    reason="本地指令：恢复语音监听",
                    matched_rule="voice_resume",
                )

        # 否定/阻止句式一律交云端（如“别打开微信”“不要关闭记事本”）
        if any(core_no_punct.startswith(neg) or core_stripped.startswith(neg) for neg in _NEGATION_PREFIXES):
            return None

        # 时间查询（允许句尾问号）
        if _TELL_TIME_RE.match(core_stripped):
            return RouteMatch(
                intent="tell_time",
                skill_id="tell_time",
                args={},
                confidence=1.0,
                reason="本地指令：查询当前时间",
                matched_rule="tell_time",
            )

        # 系统状态 / 电量 / CPU 查询（允许句尾问号）
        if _SYSTEM_INFO_RE.match(core_stripped):
            return RouteMatch(
                intent="system_info",
                skill_id="system_info",
                args={},
                confidence=1.0,
                reason="本地指令：查询系统状态",
                matched_rule="system_info",
            )

        # 其余意图若为疑问句（含 ? / ？ 或以 吗/呢 结尾），一律交云端防误触发
        if "?" in raw or "？" in raw or raw.endswith(("吗", "呢")):
            return None

        if not core_stripped:
            return None

        # 音量与媒体控制
        for pattern, action_name, action_args in _MEDIA_RULES:
            if pattern.match(core_stripped):
                return RouteMatch(
                    intent="media_control",
                    skill_id="media_control",
                    args=dict(action_args),
                    confidence=0.98,
                    reason=f"本地指令：媒体控制({action_name})",
                    matched_rule=f"media:{action_name}",
                )

        # 白名单应用类意图：仅当目标解析到当前白名单中实际登记的应用时才命中
        return self._match_app_intent(core_stripped)


# =====================================================================
# 本地事件流（将近期本地执行结果同步给下一次云端对话）
# =====================================================================

@dataclass(slots=True)
class LocalActionEvent:
    ts: float
    intent: str
    target: str
    ok: bool
    status: str
    summary: str
    consumed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": int(self.ts * 1000),
            "intent": self.intent,
            "target": self.target,
            "ok": self.ok,
            "status": self.status,
            "summary": self.summary,
        }


class LocalEventFeed:
    """
    记录近期本地快路径/技能执行结果，并在下次发送云端对话前生成极简上下文前缀。
    """

    def __init__(
        self,
        *,
        max_items: int = 8,
        ttl_sec: float = 600.0,
        max_context_bytes: int = 360,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.max_items = max(1, int(max_items))
        self.ttl_sec = max(10.0, float(ttl_sec))
        self.max_context_bytes = max(120, int(max_context_bytes))
        self.clock = clock
        self._events: deque[LocalActionEvent] = deque(maxlen=self.max_items)

    def record(
        self,
        *,
        intent: str,
        target: str = "",
        ok: bool,
        status: str,
        summary: str,
    ) -> LocalActionEvent:
        safe_summary = truncate_bytes(redact_text(str(summary or "")), 120)
        safe_target = truncate_bytes(redact_text(str(target or "")), 48)
        ev = LocalActionEvent(
            ts=self.clock(),
            intent=str(intent or ""),
            target=safe_target,
            ok=bool(ok),
            status=str(status or ""),
            summary=safe_summary,
            consumed=False,
        )
        self._events.append(ev)
        return ev

    def recent(self) -> list[dict[str, Any]]:
        now = self.clock()
        return [ev.to_dict() for ev in self._events if (now - ev.ts) <= self.ttl_sec]

    def consume_context_prefix(self) -> str:
        """
        提取尚未发给云端且未过期的近期本地操作记录，格式化为简短前缀并标记为已消费。
        若无未消费记录返回空串。
        """
        now = self.clock()
        pending = [ev for ev in self._events if not ev.consumed and (now - ev.ts) <= self.ttl_sec]
        if not pending:
            return ""
        for ev in pending:
            ev.consumed = True

        parts: list[str] = []
        for ev in pending[-5:]:
            outcome = "成功" if ev.ok else f"未完成({ev.status})"
            label = f"{ev.intent}({ev.target})" if ev.target else ev.intent
            if ev.summary:
                parts.append(f"{label}:{ev.summary}[{outcome}]")
            else:
                parts.append(f"{label}[{outcome}]")

        body = "；".join(parts)
        prefix = f"[本地近期操作记录（供你知晓，无需重复执行）：{body}]"
        return truncate_bytes(prefix, self.max_context_bytes)


# =====================================================================
# 纯本地模式聊天兜底（短句规则 + 人设化回复 + 诚实告知深度聊天需云端模式）
# =====================================================================

_LOCAL_CHAT_RULES: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (
        re.compile(r"(?:早安|早上好|早呀|早啊|上午好)"),
        "早安呀！今天也要元气满满哦。",
        "happy",
    ),
    (
        re.compile(r"(?:中午好|午安)"),
        "中午好呀，记得好好吃饭休息一下哦。",
        "happy",
    ),
    (
        re.compile(r"(?:晚上好|傍晚好)"),
        "晚上好呀，今天辛苦啦。",
        "calm",
    ),
    (
        re.compile(r"(?:晚安|去睡了|睡觉了|要睡了|好梦)"),
        "晚安呀，祝你做个甜甜的好梦。",
        "sleepy",
    ),
    (
        re.compile(r"(?:再见|拜拜|回头见|先走了|下线了|byebye|bye)"),
        "拜拜呀，有需要随时叫我哦！",
        "calm",
    ),
    (
        re.compile(r"(?:你是谁|你叫什么|介绍一下自己|自我介绍)"),
        "我是小鱼儿呀，你的桌面小助手，现在在纯本地快速模式陪着你呢。",
        "happy",
    ),
    (
        re.compile(r"(?:你能干嘛|你能做什么|你会做什么|你会干嘛|怎么用|有什么功能|帮我介绍)"),
        "纯本地模式下我可以秒速开关白名单应用、调音量切歌、报时和做动作；想深度聊天可以切到云端模式哦。",
        "calm",
    ),
    (
        re.compile(r"(?:谢谢|多谢|感谢|辛苦了|辛苦啦|thanks|thank you)"),
        "不客气呀，能帮到你我超开心的！",
        "happy",
    ),
    (
        re.compile(r"(?:好可爱|真可爱|可爱|真棒|好棒|厉害|好乖|真乖|喜欢你|爱你)"),
        "嘿嘿，被夸得都有点害羞啦，谢谢你呀！",
        "shy",
    ),
    (
        re.compile(r"(?:好累|累死了|好困|困死了|有点累|有点困|太累了)"),
        "辛苦啦，先伸个懒腰休息一会儿吧，我在这儿陪着你。",
        "sleepy",
    ),
    (
        re.compile(r"(?:难过|伤心|不开心|委屈|烦死了|好烦|崩溃)"),
        "抱抱你呀，别太难过啦。如果想好好聊聊，切到云端模式我可以陪你深聊哦。",
        "sad",
    ),
    (
        re.compile(r"(?:好开心|超开心|太好了|好耶|真开心)"),
        "听起来好棒呀，我也跟着一起开心起来了！",
        "excited",
    ),
    (
        re.compile(r"^(?:你好|您好|哈喽|嗨|hi|hello|在吗|在不在|小鱼儿|小鱼|鱼儿|喂|在呢吗)[呀啊啦呢吗哦喔哈]*$"),
        "在呢在呢，我是小鱼儿！有什么本地指令我可以帮你做吗？",
        "happy",
    ),
)

_LOCAL_APP_MISS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("打开", _OPEN_APP_RE),
    ("关闭", _CLOSE_APP_RE),
    ("切换", _FOCUS_APP_RE),
    ("最小化", _MINIMIZE_APP_RE),
)


def generate_local_chat_outcome(text: Any) -> tuple[str, str, bool]:
    """
    纯本地模式的轻量聊天兜底：
    - 常见问候、夸奖、情绪、能力询问给出简短符合小鱼儿人设的规则回复（is_command_error=False）；
    - 未命中白名单的应用控制指令给出诚实提示（is_command_error=True，走提示音+气泡，不等待 TTS）；
    - 其余自由/深度对话诚实告知当前为纯本地快速模式，深度聊天需切换到云端模式。
    返回 (reply_text, emotion, is_command_error)。
    """
    if not isinstance(text, str):
        return ("我在呢，有什么我可以帮你的吗？", "calm", False)
    raw = unicodedata.normalize("NFKC", text).strip()
    raw = _TRAIL_EMOJI_RE.sub("", raw).strip()
    cleaned = _TRIM_PUNCT_RE.sub("", raw)
    no_wake = _TRIM_PUNCT_RE.sub("", _WAKE_PREFIX_RE.sub("", cleaned))
    probe = (no_wake or cleaned).lower()

    if not probe:
        return ("在呢在呢，叫我小鱼儿就可以啦！", "happy", False)

    for pattern, reply_text, emo in _LOCAL_CHAT_RULES:
        if pattern.search(probe):
            return (reply_text, emo, False)

    # 检测是否是对不在白名单中的应用发出了本地控制指令，给出诚实提示（命令错误，不走 TTS）
    stripped = _TRIM_PUNCT_RE.sub("", _SUFFIX_RE.sub("", _PREFIX_RE.sub("", cleaned)))
    if stripped and len(stripped) <= 24:
        for verb, pat in _LOCAL_APP_MISS_PATTERNS:
            m = pat.match(stripped)
            if m:
                target = clean_app_target(_first_group(m))
                if target and len(target) <= 18:
                    safe_target = redact_text(target)
                    return (
                        f"「{safe_target}」还不在应用白名单里哦，可以在设置里添加后再让我{verb}。",
                        "calm",
                        True,
                    )

    return (
        "我现在在纯本地快速模式哦，只能简单寒暄或执行本地指令。想深度聊天的话，可以在右键菜单或设置里切到云端模式呀。",
        "calm",
        False,
    )


def generate_local_chat_reply(text: Any) -> tuple[str, str]:
    """兼容接口：返回 (reply_text, emotion)。"""
    reply_text, emo, _is_err = generate_local_chat_outcome(text)
    return (reply_text, emo)

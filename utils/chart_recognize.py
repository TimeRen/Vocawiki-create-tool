"""榜单视频识别：把周刊视频里的每一张名次卡片交给多模态模型抄成表格。

用户 2026-11-15 的要求是「下载榜单的 niconico 视频并根据识别视频填写相关数据」，
所以数据来源是**画面**（再生 / コメント / マイリスト 这些是**当周统计值**，现在的
`getthumbinfo` 给的只是累计值，不能用）。模型只负责「看图抄字」，剩下的补齐
（稿件编号、投稿时间、歌姬）交给 `utils/chart_nico.fill_row()`。

设计要点：

* 帧按 `chart.ai_batch` 张一批发过去（每批一个请求）：一次只看一张会把同一个名次的
  曲名与数字拆到两次请求里，模型很难对上；
* 提示词要求「看不清就写 null」——宁可在表格里留空让用户补，也不要模型编数字；
* 提示词另外交代了三件用户踩过的事（截图 3 / 4 / 5）：
  `History` 整段不抄（它不是榜单）、`UTAU番外榜` 要标成 `小节 = 番外`、
  大号码的 TOPIC 曲照抄；`【…】` 里的是歌姬不是 P主；
* 同一名次在多批里出现时按 `(小节, 本周)` 合并，非空值优先（先出现的保留）——
  只按名次合并会让番外的 1～3 名和主榜的 1～3 名撞号；
* `derive_weights()` 用站上的计分公式反推权重（`得点 = 再生 + 评论×评论权重 + 收藏×20`）。
"""
import difflib
import json
import logging
import os
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from utils import ai_css, chart_ocr
from utils.chart_nico import ChartSpec, check_cancelled, core_title
from utils.chart_wikitext import BADGE_NAMES
from utils.string import title_match_key

SYSTEM_PROMPT = """\
你是日文榜单视频的数据抄录员。用户会给你一张或几张视频截图，上面是排行数据
（名次 / 曲名 / P名 / 再生数 / コメント数 / マイリスト数 等）。请把画面里能看清的数据
抄成 JSON。只输出 JSON，不要解释、不要 Markdown 代码块、不要任何多余文字。
看不清或画面里没有的字段一律写 null —— 绝对不要凭印象补数字或猜歌名。"""

PROMPT = """\
这些图是《{title}》（{label}第{index}期）周刊视频里的帧，按时间顺序排列，共{count}张，
取自全片第{first}%–{last}%处。

请输出这样的 JSON（**样例里所有值都是 null，只是给你看键名**；实际值一律照画面抄）：
{{"section": null,
 "rows": [
  {{"标签": null, "本周": null, "曲名": null, "P主": null, "歌姬": null, "角标": null,
    "得点": null, "再生": null, "评论": null, "收藏": null, "点赞": null,
    "评论权重": null, "收藏权重": null, "上周": null, "走势": null}}
]}}

规则：
1. 只抄画面上真实出现的文字与数字，看不清 / 没出现的字段写 null，不要猜。
2. 只要画面里是**排名卡片或排名表**就抄，一张都不要漏（第 1 名、最后一名、加场榜单都要抄）。
   只有纯片头 / 纯片尾 / 广告 / 下期预告这类**没有名次也没有曲名**的画面才跳过。
3. 「标签」＝卡片上除了名次数字之外的**那行小字**，照抄原文，例如：
   `ピックアップ曲`（粉色带）、`T O P I C`（绿色带）、`番外ランキング3位`、
   `MMD杯1位`、`新音源`、`ヒストリー2位`、`オープニング曲`、`エンディング曲`。没有这行小字就写 null。
   **不要自己判断颜色，也不要自己起名字，只照抄你看到的那行字。**
4. 「本周」是名次数字。卡片写「番外ランキング3位」时，「本周」照写 3（程序会按「标签」归到番外榜）；
   卡片写「MMD杯1位」时「本周」照写 1（程序归到 MMD 杯那一节）。
   名次是 `OP` / `ED` / `PICKUP` 这类非数字时照抄原词。
5. 「角标」只在卡片上确实有角标时填，只填 PICKUP / TOPIC / 上周冠军 三者之一，没有就 null；
   拿不准就写 null，程序会按「标签」再判断一次。
6. 「曲名」用画面上的日文原文，不要翻译、不要改写；「P主」是 P名 / 作者那一列；
   「歌姬」只在画面明确写了演唱者时才填（用「、」分隔）。
7. 曲名开头的【…】里写的是**歌姬**（如【重音テト】世界の終わり）：把【…】里的名字填进
   「歌姬」，剩下的部分填「曲名」；「P主」是作者名，**绝不能等于曲名，也绝不能把
   【…】里的歌姬名填进「P主」**。
8. **曲名里的空格要按画面原样保留**（`GO MY WAY` 不要写成 `GOMYWAY`，`手描きＰＶ` 不要写成
   `手描きP V`）—— 后面要靠它去 niconico 搜稿件。
   **曲名里的日文汉字要照抄日文写法**（`鳥の詩` 不要写成 `鸟の诗`、`櫻` 不要写成 `樱`），
   用户 2026-11-17 报过抄成简体后站上条目就对不上了。
9. 数字只要数字本身：不带单位、不加千分位、不要小数点。「得点」= ポイント / 合計。
10. 「收藏」是 マイリスト 数；「点赞」是 いいね 数（2023 年后的新版视频才有）；
    「上周」是卡片左下角的「先週／上期」那一行：写着 `上期：new!!`（或 `NEW`）就是新曲，
    「上周」写 null；写着 `上期：32位` 就写 32。「走势」不用管（程序 / 模板自己算箭头）。
    **每个数字下面还印着一行补正值**（`COMMENT` 下面 `×0.94`、`MYLIST` 下面 `×20`、
    `VIEW` 下面 `×1.0`）：请把它们照抄到「评论权重」「收藏权重」「再生权重」里
    （只写数字，`×0.94` 写 0.94、`×20` 写 20）。**这是画面上的原文，绝不能自己算。**
11. 同一个名次在多张图里都出现时，合并成一条（信息最全的那条）。
12. 一张图里可能出现多行（末尾常有整页排名表），也可能只有一行的一部分 —— 看到什么抄什么。
13. 整批图都属于同一段（例如全在番外榜 / MMD 杯）时，顶层的 `section` 写 `"番外"` /
    `"MMD杯"` / `"history"` / `"新音源"`；主榜写 null。每行的「标签」仍然要照抄。
14. **名次只抄卡片上真正印出来的大号码**：`ピックアップ曲` / `TOPIC` 卡片上没有名次数字时，
    「本周」写 null，**绝对不要按出场顺序自己编号**（以前这么编号，把番外 1～4 位顶成了
    主榜 1～4 位）。
{extra}"""

# 一批图一行都没读出来时用这个再问一次：上一版提示词里「片头片尾不抄」让模型把番外 /
# PICKUP / 新音源 的卡片整段跳过了（实测 69 批里有 11 批返回空）。
RETRY_PROMPT = """\
这些图是《{title}》（{label}第{index}期）周刊视频里的帧。

**上一轮这些图一行都没抄出来。请再看一次：只要画面里有名次（或加场榜单的编号）和曲名，就必须抄。**
番外榜、MMD 杯、ピックアップ曲、TOPIC、新音源、ヒストリー 这些**都不是片头片尾，必须抄**，
并且把卡片上那行小字照抄到「标签」里（例如 `番外ランキング2位`、`MMD杯1位`、`ピックアップ曲`、
`新音源`、`ヒストリー1位`）。

输出 JSON：{{"section": null, "rows": [{{"标签": null, "本周": 1, "曲名": "曲名原文",
"P主": null, "歌姬": null, "角标": null, "得点": null, "再生": null}}]}}
看不清就写 null，一行都没有才返回 {{"rows": []}}。
{extra}"""

# 角标兜底：只问「哪些行是粉 / 绿底」，比让模型在抄表时顺手判断可靠。
BADGE_PROMPT = """\
这些图是《{title}》（{label}第{index}期）周刊视频里的帧。

只看**底色 / 角标**：这一屏里有没有底色是粉色（印着 `P I C K U P`）的行，
或者底色是绿色（印着 `T O P I C`）的行？

只输出 JSON，把它们的名次和曲名列出来；没有就返回空对象：
{{"badges": {{"26": "PICKUP", "32": "TOPIC"}}}}"""

# 补读：第一次就一行都没读到的帧，再用「点名」的方式问一遍。
# 用户 2026-11-17 的 #53：主榜第 1～5 名（在最前 / 最后那几批）与 TOPIC 段整段都落在空批次里，
# 数字与 `きるきるにしてあげる`（TOPIC 第 18 名）都因此丢了。
BACKFILL_PROMPT = """\
这些图是《{title}》（{label}第{index}期）周刊视频里的帧。

1. 画面里有没有印着 `T O P I C`（绿底）或 `P I C K U P`（粉底）的卡片？有就把卡片上的
   曲名、名次、得点、再生、评论、收藏、上期抄出来，「角标」写 TOPIC 或 PICKUP。
2. 这几张如果是影片末尾的**整页排名表**（一页几十行、名次 21 到 400），请先逐行抄下
   表里的「名次 + 曲名 + 得点」。
3. 顺便找这几首曲子的数据（曲名照画面原文，不看这几首也没关系）：
{wanted}

只输出 JSON（**样例里所有值都是 null，只是给你看键名**）：
{{"rows": [{{"曲名": null, "本周": null, "角标": null, "得点": null, "再生": null,
 "评论": null, "收藏": null, "上周": null}}]}}
这几首和 TOPIC / PICKUP 卡片都没出现就返回 {{"rows": []}}。看不清的字段写 null。"""

# 模型可能用的键名 → 我们表格里的列名（中英日都认）
KEY_ALIASES = {
    "rank": "本周", "順位": "本周", "名次": "本周", "thisweek": "本周", "本周": "本周",
    "title": "曲名", "曲名": "曲名", "song": "曲名", "name": "曲名", "タイトル": "曲名",
    "producer": "P主", "p主": "P主", "p名": "P主", "作者": "P主", "artist": "P主",
    "vocalist": "歌姬", "歌姬": "歌姬", "歌手": "歌姬", "演唱": "歌姬", "ボーカル": "歌姬",
    "score": "得点", "得点": "得点", "ポイント": "得点", "points": "得点",
    "view": "再生", "再生": "再生", "播放": "再生", "views": "再生", "再生数": "再生",
    "comment": "评论", "评论": "评论", "コメント": "评论", "comments": "评论",
    "mylist": "收藏", "收藏": "收藏", "マイリスト": "收藏", "マイリス": "收藏",
    "like": "点赞", "点赞": "点赞", "いいね": "点赞", "likes": "点赞",
    # 画面上印着的补正值（`COMMENT ×0.94` / `MYLIST ×20`）：用户 2026-12-01 要求直接抄，
    # 不要再反推（反推出来的权重和视频对不上）
    "评论权重": "评论权重", "commentweight": "评论权重", "commentrate": "评论权重",
    "コメント補正": "评论权重", "補正值": "评论权重", "commentw": "评论权重",
    "收藏权重": "收藏权重", "mylistweight": "收藏权重", "mylistrate": "收藏权重",
    "マイリスト補正": "收藏权重", "mylistw": "收藏权重",
    "再生权重": "再生权重", "viewweight": "再生权重", "viewrate": "再生权重",
    "点赞权重": "点赞权重", "likeweight": "点赞权重",
    "last": "上周", "上周": "上周", "先週": "上周", "previous": "上周", "前回": "上周",
    "上期": "上周", "上一期": "上周", "上週": "上周", "先周": "上周",
    "trend": "走势", "走势": "走势", "rate": "rate", "前週比": "rate",
    # 小节（主榜 / 番外 / history / 新音源）与角标（PICKUP / TOPIC / 上周冠军）
    "小节": "小节", "section": "小节", "榜单": "小节", "sectionname": "小节",
    "part": "小节", "榜": "小节",
    # 标签＝卡片上照抄的那行小字（番外ランキング3位 / ピックアップ曲 / 新音源 …）
    "标签": "标签", "label": "标签", "caption": "标签", "小字": "标签", "分类": "标签",
    "榜种": "标签", "badgetext": "标签", "cardename": "标签",
    "角标": "角标", "badge": "角标", "mark": "角标", "tag": "角标",
    "color": "角标", "colour": "角标", "bottom-column": "角标", "bottomcolumn": "角标",
    "bottom_column": "角标", "角标文字": "角标",
}
COLUMN_ORDER = ("本周", "曲名", "P主", "歌姬", "得点", "再生", "评论", "收藏", "点赞",
                "上周", "走势", "rate", "小节", "角标",
                "评论权重", "收藏权重", "再生权重")
# 小节：空字符串＝主榜，`番外`＝加场榜单
SECTION_MAIN = ""
SECTION_EXTRA = "番外"
# 用户 2026-12-04（#66）：第 66 期起 `MMD杯` 是独立一节（`MMD杯1位` …），不再并进番外。
# 条目里排在番外之后、行带 TOPIC 绿角标（站点先例《周刊UTAU排行榜199》）。
SECTION_MMD = "MMD杯"
# 下面两个常量只为兼容旧缓存 / 旧数据保留：HISTORY・OP・ED 现在用**角标**表示
# （用户 2026-11-17：《周刊UTAU排行榜54》里 HISTORY 就是 `|bottom-column = H I S T O R Y` 的普通行）。
SECTION_HISTORY = "history"
SECTION_NEW = "新音源"
SECTION_OP_ED = "op-ed"
SECTION_ORDER = (SECTION_MAIN, SECTION_EXTRA, SECTION_MMD, SECTION_HISTORY, SECTION_NEW,
                 SECTION_OP_ED)
# 只有「新音源」段不算榜单（HISTORY / OP / ED 现在要写进条目，见 `chart_playlist.label_of`）
NON_CHART_SECTIONS = (SECTION_NEW,)
# 角标名（画面上是粉 / 绿底的两种点名曲）
PICKUP = "PICKUP"
TOPIC = "TOPIC"
SECTION_ALIASES = {
    "": SECTION_MAIN, "main": SECTION_MAIN, "主榜": SECTION_MAIN, "主榜单": SECTION_MAIN,
    "本期": SECTION_MAIN, "ランキング": SECTION_MAIN, "ranking": SECTION_MAIN,
    "番外": SECTION_EXTRA, "番外榜": SECTION_EXTRA, "番外編": SECTION_EXTRA,
    "utau番外榜": SECTION_EXTRA, "extra": SECTION_EXTRA, "bonus": SECTION_EXTRA,
    # MMD杯：用户 2026-12-04（#66），第 66 期起独立成节（`MMD杯1位`）
    "mmd杯": SECTION_MMD, "mmd": SECTION_MMD, "ｍｍｄ杯": SECTION_MMD,
    "mmd杯本選": SECTION_MMD, "mmd杯本选": SECTION_MMD,
    # HISTORY / OP / ED 用角标表示，所以画面里的小节一律归到主榜（顺序由 `sort_rows` 排）
    "history": SECTION_MAIN, "历史": SECTION_MAIN, "今週のhistory": SECTION_MAIN,
    "この曲のhistory": SECTION_MAIN, "往期回顾": SECTION_MAIN,
    "ヒストリー": SECTION_MAIN, "ヒストリー1位": SECTION_MAIN,
    "新音源": SECTION_NEW, "new": SECTION_NEW, "newsource": SECTION_NEW,
    "オープニング曲": SECTION_MAIN, "エンディング曲": SECTION_MAIN,
    "op": SECTION_MAIN, "ed": SECTION_MAIN, "オープニング": SECTION_MAIN,
    "エンディング": SECTION_MAIN,
}
# 角标只认名字（颜色由 `chart_wikitext.BADGES` 决定，绝不从颜色反推名字）
BADGE_ALIASES = {
    "pickup": "PICKUP", "p i c k u p": "PICKUP", "pick up": "PICKUP", "ピックアップ": "PICKUP",
    "ピックアップ曲": "PICKUP", "pickup曲": "PICKUP",
    "topic": "TOPIC", "t o p i c": "TOPIC", "トピック": "TOPIC", "topic曲": "TOPIC",
    "上周冠军": "上周冠军", "先週1位": "上周冠军", "前週1位": "上周冠军",
    "上周第一": "上周冠军", "lastweekno.1": "上周冠军",
    # 用户 2026-11-17：HISTORY / OP / ED 也要写进条目（#54 / #55 的写法）
    "history": "HISTORY", "h i s t o r y": "HISTORY", "ヒストリー": "HISTORY",
    "往期回顾": "HISTORY", "历史": "HISTORY",
    "op": "OP", "o p": "OP", "オープニング": "OP", "オープニング曲": "OP", "片头曲": "OP",
    "ed": "ED", "e d": "ED", "エンディング": "ED", "エンディング曲": "ED", "片尾曲": "ED",
    # 卡片左上角那行版式小字（用户 2026-12-01 的 #62 实测：OP 卡印 `OPENING NUMBER`、
    # ED 卡印 `ENDING NUMBER`）—— 有它就不用再靠「播放列表尾部猜」
    "opening number": "OP", "openingnumber": "OP", "opening num": "OP",
    "ending number": "ED", "endingnumber": "ED", "ending num": "ED",
}
# `OPENING NUMBER` / `ENDING NUMBER`（OCR 常读成 `OPENINGNUME` / `ENDINGNUMBER`）
OP_ED_LABEL_RE = re.compile(r"\b(OPENING|ENDING)\s*NUM", re.I)
# 一批图能读出的行数不固定（一张卡片可能跨两批），给够输出预算
MAX_TOKENS = 4096
NUMBER_RE = re.compile(r"^\s*(-?\d[\d,]*)\s*$")
# 「标签」里认小节 / 名次：`番外ランキング3位` / `第3位` / `ヒストリー2位`
LABEL_RANK_RE = re.compile(r"(\d{1,4})\s*(?:位|い|st|nd|rd|th)", re.I)




def build_prompt(spec: ChartSpec, index: int, count: int, first: float, last: float,
                 extra: str = "") -> str:
    """一批帧的提示词（`first` / `last` 是这一批在整片里的位置，0~1）。"""
    tail = f"\n补充要求：{extra.strip()}\n" if str(extra or "").strip() else ""
    return PROMPT.format(title=f"{spec.page_prefix} #{index}", label=spec.label, index=index,
                         count=count, first=int(first * 100), last=int(last * 100),
                         extra=tail)


def parse_reply(text: str) -> List[dict]:
    """模型回复 → 名次字典列表（容忍代码块包裹、`{"rows": [...]}` 与裸数组两种写法）。"""
    return parse_payload(text)["rows"]


def parse_payload(text: str) -> dict:
    """模型回复 → `{"section": …, "badges": {名次: 角标}, "rows": […]}`。

    顶层除了 `rows` 还认 `section`（整批都在番外榜/新源时填一次）与 `badges`
    （角标兜底提问的回复）。`parse_reply` 只是取 `rows`，测试与旧调用不用改。
    """
    payload = {"section": SECTION_MAIN, "badges": {}, "rows": []}
    raw = str(text or "").strip()
    if not raw:
        return payload
    body = raw
    if body.startswith("```"):                  # ```json …``` 代码块
        body = body.strip("`")
        body = body.split("\n", 1)[1] if "\n" in body else body
    data: object = None
    top: object = None
    if body.lstrip().startswith("["):            # 裸数组优先（`extract_json` 会抠出里面那条记录）
        data = _load_array(body)
    if data is None:
        top = ai_css.extract_json(raw)
        if isinstance(top, dict):
            for key in ("rows", "data", "list", "items", "result", "榜单"):
                if isinstance(top.get(key), list):
                    data = top[key]
                    break
            if data is None:                     # 直接就是 {名次: {...}} 的写法
                data = [value for value in top.values() if isinstance(value, dict)]
    if data is None:
        data = _load_array(raw)
    if isinstance(top, dict):
        payload["section"] = normalize_section(top.get("section") or top.get("小节"))
        payload["badges"] = _badge_map(top.get("badges"))
    if not data:
        logging.warning("榜单识别：回复里没有数据行（前120字：%s）", raw[:120])
        return payload
    payload["rows"] = [row for row in (normalize_row(item) for item in data) if row]
    return payload


def _badge_map(value: object) -> Dict[str, str]:
    """`{"26": "PICKUP"}` → `{"26": "PICKUP"}`（认不出的角标丢掉）。"""
    found: Dict[str, str] = {}
    if not isinstance(value, dict):
        return found
    for rank, badge in value.items():
        number = re.sub(r"\D", "", str(rank or ""))
        name = normalize_badge(badge)
        if number and name:
            found[number] = name
    return found



def _load_array(text: str) -> Optional[list]:
    """文本里第一个 `[` 到最后一个 `]` 之间的 JSON 数组（抠不出来返回 None）。"""
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end <= start:
        return None
    try:
        loaded = json.loads(text[start:end + 1])
    except ValueError:
        return None
    return loaded if isinstance(loaded, list) else None


def normalize_section(value: object) -> str:
    """`小节` / `标签` 归一：认不出的按主榜处理（宁可多抄一行，也别把榜单行丢掉）。"""
    text = _text(value).strip()
    if not text:
        return SECTION_MAIN
    key = text.lower().replace(" ", "").replace("_", "")
    found = SECTION_ALIASES.get(key) or SECTION_ALIASES.get(text)
    if found is not None:
        return found
    # 整行小字（`番外ランキング3位` / `今週のヒストリー` / `新音源`）按关键词认
    lowered = key.lower()
    if "番外" in lowered:
        return SECTION_EXTRA
    # 用户 2026-12-04（#66）：`MMD杯1位` / `第4回MMD杯本選` 是独立一节
    if "mmd" in lowered or "ｍｍｄ" in lowered:
        return SECTION_MMD
    if "新音源" in lowered:
        return SECTION_NEW
    # HISTORY / OP / ED 现在用角标表示（见 BADGE_ALIASES），小节一律当主榜
    return SECTION_MAIN


def normalize_badge(value: object) -> str:
    """`角标` / `标签` 只认名字；认不出的一律当没有（颜色永远由名字查表决定）。"""
    text = _text(value).strip()
    if not text:
        return ""
    key = text.lower().replace("　", " ").strip()
    name = BADGE_ALIASES.get(key, BADGE_ALIASES.get(key.replace(" ", ""), ""))
    if name in BADGE_NAMES:
        return name
    # `OPENING NUMBER` / `ENDING NUMBER`（OCR 常把中间的空格吃掉、还会截断成 `OPENINGNUME`）
    match = OP_ED_LABEL_RE.search(text)
    if match:
        return "OP" if match.group(1).upper().startswith("OPEN") else "ED"
    for alias, badge in BADGE_ALIASES.items():
        if alias and alias in key:
            return badge if badge in BADGE_NAMES else ""
    return ""


def parse_label(value: object) -> dict:
    """卡片上那行小字 → `{"section": …, "badge": …, "rank": …}`（没认出的键不出现）。

    实测（用户 2026-11-16 的 #53 缓存）：番外卡写的是 `番外ランキング1位`，模型把 1 当成主榜
    名次，结果番外 1～5 名顶掉了主榜 1～5 名、主榜第 1 名整首丢失。所以名次必须和「这是哪一段」
    一起读出来，**番外的名次由标签决定**；主榜的名次仍以画面上的大号码为准。
    """
    text = _text(value).strip()
    if not text:
        return {}
    found: Dict[str, str] = {}
    section = normalize_section(text)
    if section:
        found["section"] = section
    badge = normalize_badge(text)
    if badge:
        found["badge"] = badge
    match = LABEL_RANK_RE.search(text)
    if match:
        found["rank"] = str(int(match.group(1)))
    elif section in (SECTION_MAIN, SECTION_EXTRA, SECTION_MMD) and text.isdigit():
        found["rank"] = str(int(text))
    return found


def apply_label(row: dict) -> dict:
    """把 `标签` 里读出的小节 / 角标 / 名次写回这一行（原地改，也返回它）。"""
    info = parse_label(row.get("标签"))
    if not info:
        return row
    if info.get("section") and info["section"] != SECTION_MAIN:
        row["小节"] = info["section"]
        if info["section"] == SECTION_MMD:
            # MMD 杯的行带 TOPIC 绿角标（站点先例），别被下面「新音源段角标没意义」清掉
            row.setdefault("角标", TOPIC)
        elif info["section"] != SECTION_EXTRA:
            row.pop("角标", None)                 # 新音源段的角标没有意义
    if info.get("section") in (SECTION_EXTRA, SECTION_MMD) and info.get("rank"):
        # 番外 / MMD 杯的名次以标签为准（卡片上写的就是「番外ランキングN位」「MMD杯N位」）
        row["本周"] = info["rank"]
    if info.get("badge"):
        row["角标"] = info["badge"]
    if info.get("badge") == "HISTORY" and info.get("rank"):
        # 「ヒストリー2位」：名次用标签上的编号（HISTORY 自己有 1..N 的序号）
        row["本周"] = info["rank"]
    return row


def clean_weight(value: object, kind: str = "评论权重") -> str:
    """画面/模型抄来的权重 → 干净的两位小数；不可信返回 `""`（用户 2026-12-03 的 #65）。

    #65 的自动结果里出现了 `×0.94`、`12.92`、`6.31` 这类值：`×` 是卡片上印的前缀被
    原样抄了下来，越界值是读花/串行造成的。这里统一：

    * 去掉 `×` / `✕` / `x` / `倍` / 全角字符 / 空格；
    * 解析失败或超出 `WEIGHT_BOUNDS` → 空串（宁可留空让 `solve_weight()` 重算）；
    * 统一成两位小数（站上 `/00` 的写法，`0.9` → `0.90`）。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"[×✕✗xXｘＸ*＊\s]", "", text)
    text = text.replace("倍", "").replace("％", "").replace("%", "")
    text = text.strip(":：=＝")
    if not text:
        return ""
    try:
        number = float(text)
    except ValueError:
        return ""
    bounds = WEIGHT_BOUNDS.get(kind)
    if bounds is not None and not bounds[0] <= number <= bounds[1]:
        return ""
    return f"{number:.2f}"


def _clean_row_weights(row: dict) -> None:
    """把一行里的四个权重都过一遍 `clean_weight()`（空的直接删掉）。"""
    for kind in ("评论权重", "收藏权重", "再生权重", "点赞权重"):
        if kind not in row:
            continue
        value = clean_weight(row.get(kind), kind)
        if value:
            row[kind] = value
        else:
            row.pop(kind, None)


def normalize_row(raw: object) -> dict:
    """把模型给的一条记录规整成我们认识的列（不认识的键丢掉，数字去掉千分位）。"""
    if not isinstance(raw, dict):
        return {}
    row: Dict[str, str] = {}
    for key, value in raw.items():
        name = KEY_ALIASES.get(str(key or "").strip().lower())
        if name is None:
            name = KEY_ALIASES.get(str(key or "").strip())
        if name is None:
            continue
        text = _text(value)
        if text and (name not in row or not row[name]):
            row[name] = text
    if not row.get("本周") and not row.get("曲名"):
        return {}
    if "小节" in row:
        section = normalize_section(row["小节"])
        if section:
            row["小节"] = section
        else:
            row.pop("小节", None)
    if "角标" in row:
        badge = normalize_badge(row["角标"])
        if badge:
            row["角标"] = badge
        else:
            row.pop("角标", None)
    row = _clean_last_rank(row)
    _clean_row_weights(row)
    return apply_label(row)


# 卡片左下角「上期：new!!」这类写法：新曲**不写** `|上周`（模板自己渲染彩色的 N E W ! !），
# 写了反而会变成灰色的「上期：new!!」，箭头那段 `#expr` 还会拿它比大小出错。
NEW_LAST_WORDS = ("new", "new!!", "new!", "初", "初登場", "初登场", "--", "---", "—", "圏外", "圈外",
                  "なし", "无")


def _clean_last_rank(row: dict) -> dict:
    """`上周` 里不是数字的写法 → 去掉；`32位` / `32 位` → `32`。"""
    value = str(row.get("上周") or "").strip()
    if not value:
        row.pop("上周", None)
        return row
    if value.lower().replace("！", "!").strip() in NEW_LAST_WORDS or not re.search(r"\d", value):
        row.pop("上周", None)
        return row
    digits = re.sub(r"[^\d]", "", value)
    rank = int(digits) if digits else 0
    if rank > 0:
        row["上周"] = str(rank)
    else:
        row.pop("上周", None)
    return row


def clean_last_rank(value: object) -> str:
    """`上期：new!!` → 空（新曲不写 `|上周`）；`32位` → `32`。"""
    return str(_clean_last_rank({"上周": value}).get("上周") or "")




def _text(value: object) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return str(int(value)) if float(value).is_integer() else str(value)
    text = str(value).strip()
    if not text or text.lower() in ("null", "none", "n/a", "-", "—", "不明", "nan"):
        return ""
    match = NUMBER_RE.match(text)
    if match:
        return match.group(1).replace(",", "")
    return text


def merge(rows: Iterable[dict]) -> List[dict]:
    """按 `(小节, 本周, 曲名)` 合并多批结果：同一条并起来，先出现的非空值优先。

    键里必须带 `小节`：番外榜的 1～3 名和主榜的 1～3 名是**不同**的曲目，
    只按名次合并会让两组撞号、番外整段消失（截图 3 就是这个毛病）。
    键里还要带 `曲名`（用户 2026-11-19）：模型常把番外卡片的小节标成「主榜」，
    只按 (小节, 名次) 合并时番外 1～10 名会被主榜 1～10 名**吞掉**（那一期番外只剩
    11、12 名，正是两个不撞号的）。带上曲名以后，不同曲子就算撞号也各自留着，
    后面 `_warn_rank_collisions` 会提醒用户核对。
    """
    merged: Dict[Tuple[str, str, str], dict] = {}
    order: List[Tuple[str, str, str]] = []
    for row in rows or []:
        if not row:
            continue
        section = str(row.get("小节") or "").strip()
        rank = str(row.get("本周") or "").strip()
        title = title_match_key(core_title(row.get("曲名") or "")) if row.get("曲名") else ""
        key = (section, rank or f"_{section}_{len(order)}", title)
        target_key = key if key in merged else None
        if target_key is None and rank:
            # 同一名次下的「有曲名 / 没曲名」两种行要能并起来：一批读到曲名、另一批只读到
            # 名次是常态。同一名次下有**两首不同的曲子**（番外第 1 名 vs 主榜第 1 名被误标）
            # 时，只并进「没曲名」的那一行，绝不把两首曲子合成一首。
            same_rank = [item for item in order if item[0] == section and item[1] == rank]
            anonymous = [item for item in same_rank if not item[2]]
            if title and anonymous:
                target_key = anonymous[0]
            elif not title and len(same_rank) == 1:
                target_key = same_rank[0]
        if target_key is None:
            merged[key] = dict(row)
            order.append(key)
            continue
        target = merged[target_key]
        if title and not target_key[2]:
            # 空曲名那一行拿到曲名后换个键，别让后面的同曲行又开一行
            renamed = (target_key[0], target_key[1], title)
            merged[renamed] = target
            del merged[target_key]
            order[order.index(target_key)] = renamed
        for name, value in row.items():
            if value and not target.get(name):
                target[name] = value
    return [merged[key] for key in order]


def _rank_number(row: dict) -> Optional[float]:
    digits = re.sub(r"[^\d.]", "", str(row.get("本周") or "").strip())
    if not digits:
        return None
    try:
        return float(digits)
    except ValueError:
        return None


def _group_of(row: dict) -> int:
    """条目里的先后：OP → 主榜 → HISTORY → ED → 番外 → MMD杯（用户 2026-11-17 / 2026-12-04）。"""
    badge = str(row.get("角标") or "").strip().upper()
    rank = str(row.get("本周") or "").strip().upper()
    if badge == "OP" or rank == "OP":
        return 0
    if badge == "HISTORY":
        return 2
    if badge == "ED" or rank == "ED":
        return 3
    section = str(row.get("小节") or "").strip()
    if section == SECTION_EXTRA:
        return 4
    if section == SECTION_MMD:
        return 5
    return 1


def _order_in_group(row: dict) -> int:
    """主榜组内：主榜数字 → PICKUP → TOPIC → 其它。"""
    badge = str(row.get("角标") or "").strip().upper()
    if badge == "PICKUP":
        return 1
    if badge == "TOPIC":
        return 2
    if _rank_number(row) is not None:
        return 0
    return 3 if badge else 4


def sort_rows(rows: Sequence[dict]) -> List[dict]:
    """排成「OP → 主榜 → PICKUP → TOPIC → HISTORY → ED → 番外」。

    * 主榜 / PICKUP / 番外 / HISTORY 组内按名次升序，没有号码的行排到该组最后；
    * **TOPIC 组内按视频出现顺序**（`_序`，由 `chart_playlist.align()` 按播放列表顺序写入）——
      用户 2026-11-17 的要求：TOPIC 卡片上的数字（24 / 178 / 1 …）不是名次，按数字排会乱；
    * 以前「无号码在前」的规则让没读到号码的 PICKUP 曲跑到主榜第 1 位，现在它在组内排最后。
    """
    def key_of(row: dict) -> Tuple[int, int, float, int, str]:
        badge = str(row.get("角标") or "").strip().upper()
        order = _order_in_group(row)
        number = _rank_number(row)
        seq = int(str(row.get("_序") or "").strip() or 10 ** 6)
        if badge == "TOPIC":
            return (_group_of(row), order, float(seq), seq, "")
        if number is not None:
            return (_group_of(row), order, number, seq, "")
        return (_group_of(row), order, float(10 ** 6), seq, str(row.get("本周") or ""))

    return sorted(rows, key=key_of)


def missing_ranks(rows: Sequence[dict], limit: int = 0) -> Dict[str, List[int]]:
    """各小节在 `1..max` 里缺了哪些名次 → `{"": [7], "番外": [2]}`（没缺就是空字典）。

    视频里同一张卡片可能被算法吃掉（截图 3：第 7 名没了；用户 2026-11-16 的 #53：
    主榜第 1～5 名整段没读到），这里只负责**发现**，补行由用户在「榜单」页点「添加行」来做。
    `limit > 0` 时主榜只查到 `limit`（只收录前 N 名，后面本来就不要求）。
    """
    gaps: Dict[str, List[int]] = {}
    seen: Dict[str, set] = {}
    for row in rows or []:
        badge = str(row.get("角标") or "").strip().upper()
        if badge in ("HISTORY", "OP", "ED"):
            continue                              # 这几段有自己的编号，不算主榜缺号
        number = _rank_number(row)
        if number is None or number != int(number) or number < 1:
            continue
        section = str(row.get("小节") or "").strip()
        if section in NON_CHART_SECTIONS:
            continue
        seen.setdefault(section, set()).add(int(number))
    for section, numbers in seen.items():
        if not numbers:
            continue
        top = max(numbers)
        if limit and section == SECTION_MAIN:
            # 只收录前 limit 名：21 名之后是视频末尾的整页排名表，缺了也不提醒
            top = min(top, int(limit))
        lacking = [rank for rank in range(1, top + 1) if rank not in numbers]
        if lacking:
            gaps[section] = lacking
    return gaps


def expected_gaps(rows: Sequence[dict], limit: int = 0) -> Dict[str, List[int]]:
    """`missing_ranks` 的别名（「应该有的名次里缺哪些」），日志与面板都读它。"""
    return missing_ranks(rows, limit=limit)


def drop_non_chart(rows: Sequence[dict], keep_candidates: bool = False) -> List[dict]:
    """丢掉 History / 新音源 / OP・ED —— 它们都不是本期榜单（只记一行汇总）。

    `keep_candidates=True`（**没有官方播放列表**时）：「新音源」段不丢，改标成 TOPIC 留下。
    用户 2026-11-19 的 #61 就是播放列表没取到（FC2 502），20 首「新音源」被整批丢掉，
    条目里连一首 TOPIC 曲都没有 —— 而它们本来就该按 TOPIC 收（用户 2026-11-17：
    「TOPIC 这几首都要加进条目里」）。有播放列表时仍以 `align()` 的结论为准，这里不动。
    """
    kept: List[dict] = []
    counts: Dict[str, int] = {}
    for row in rows or []:
        section = str(row.get("小节") or "").strip()
        if section not in NON_CHART_SECTIONS:
            kept.append(row)
            continue
        if keep_candidates and section == SECTION_NEW:
            candidate = dict(row)
            candidate.pop("小节", None)
            if not str(candidate.get("角标") or "").strip():
                candidate["角标"] = TOPIC
            kept.append(candidate)
            counts[SECTION_NEW] = counts.get(SECTION_NEW, 0) + 1
    if counts:
        parts = [f"{NAME_OF_SECTION.get(section, section)}{count}首已按TOPIC收"
                 for section, count in counts.items()]
        logging.info("榜单识别：没有播放列表，%s", "、".join(parts))
    return kept


# 日志里给人看的段名
NAME_OF_SECTION = {SECTION_MAIN: "主榜", SECTION_EXTRA: "番外榜", SECTION_MMD: "MMD杯",
                   SECTION_HISTORY: "History", SECTION_NEW: "新音源", SECTION_OP_ED: "OP/ED"}


def keep_pickup(row: dict) -> bool:
    """这一行是不是「点名曲」（PICKUP / TOPIC）—— 只有它们能突破前 N 名的限制。"""
    return str(row.get("角标") or "").strip() in ("PICKUP", "TOPIC")


def trim_main(rows: Sequence[dict], limit: int = 0) -> Tuple[List[dict], int]:
    """主榜只留前 `limit` 名（`limit <= 0` 表示不截断）→ `(保留的行, 丢掉几行)`。

    用户 2026-11-16 定的口径：**主榜只收录前二十名，二十名之后除非是 PICKUP / TOPIC 曲
    否则不收录**。周刊视频末尾会把 21～100 名整页列出来（还可能跟着「新音源」段的大号），
    不截断的话一张表会有一百多行。番外榜不受此限。
    """
    items = list(rows or [])
    if not limit or limit <= 0:
        return items, 0
    kept: List[dict] = []
    dropped = 0
    for row in items:
        section = str(row.get("小节") or "").strip()
        badge = str(row.get("角标") or "").strip().upper()
        number = _rank_number(row)
        if badge in ("HISTORY", "OP", "ED"):
            kept.append(row)                      # HISTORY / OP / ED 不受「前 N 名」限制
            continue
        if section == SECTION_MAIN and number is not None and number > limit \
                and not keep_pickup(row):
            dropped += 1
            continue
        kept.append(row)
    return kept, dropped




def dedupe_rows(rows: Sequence[dict]) -> Tuple[List[dict], int]:
    """同一首曲子的重复行只留一条（数字最全的那条）→ `(新行, 合并了几条)`。

    用户 2026-11-19 的 #61：`モーションブラーテスト` 出现 3 次、`Packaged` / `謹賀新年`
    各 2 次 —— 同一张卡被好几批都读到，`merge()` 的键（小节+名次+曲名）挡不住
    「一批有号码、另一批没有」这种。这里按 `小节 + 曲名`（有稿件编号就用编号）归组，
    组内挑数字最多、非空字段最多的一条，缺的字段从别的行补。
    """
    groups: List[List[dict]] = []
    index: Dict[Tuple[str, str], int] = {}
    for row in rows or []:
        section = str(row.get("小节") or "").strip()
        identifier = str(row.get("id") or "").strip()
        title = title_match_key(core_title(str(row.get("曲名") or "")))
        key = (section, identifier or title)
        if not key[1]:
            groups.append([row])                     # 没曲名也没编号的行不参与合并
            continue
        position = index.get(key)
        if position is None:
            index[key] = len(groups)
            groups.append([row])
        else:
            groups[position].append(row)
    merged: List[dict] = []
    folded = 0
    for bucket in groups:
        if len(bucket) == 1:
            merged.append(bucket[0])
            continue
        folded += len(bucket) - 1
        best = max(bucket, key=_richness)
        target = dict(best)
        for row in bucket:
            for name, value in row.items():
                if value and not target.get(name):
                    target[name] = value
        merged.append(target)
    if folded:
        logging.info("榜单：合并了%d条重复行（同一首曲子被多批读到）", folded)
    return merged, folded


def _richness(row: dict) -> Tuple[int, int]:
    """一行「有多全」：先看数字有几个，再看非空字段有几个。"""
    numbers = sum(1 for name in ("得点", "再生", "评论", "收藏", "点赞", "上周")
                  if str(row.get(name) or "").strip())
    filled = sum(1 for value in row.values() if str(value or "").strip())
    return (numbers, filled)


def _source_title_keys(title: str) -> List[str]:
    """一行曲名 → 用来配对的关键字（先精确，再「去掉括号 / 取尾段」的宽松键）。"""
    text = str(title or "")
    keys: List[str] = []

    def add(value: str) -> None:
        key = title_match_key(core_title(value))
        if key and key not in keys:
            keys.append(key)

    add(text)
    # 整页表常把长标题读成片段：`[UTAU]ゆき てくりね - カンタレラ` 只读到 `カンタレラ`
    for pattern in (r"\s+[-－–—]\s+", r"[・／]", r"[）)]\s*[ー－]\s*", r"[『「]([^』」]{2,60})[』」]"):
        for piece in re.split(pattern, text)[1:]:
            add(piece)
    return keys


def _borrow_ranks(rows: Sequence[dict], limit: int = 0,
                  items: Optional[Sequence[dict]] = None) -> int:
    """把「末尾整页排名表」里读到的名次借给还缺名次的同曲行 → 借了几首。

    用户 2026-11-19：没有播放列表时（FC2 那次 502），`drop_non_chart` 会把 20 首
    「新音源」（＝TOPIC 候选）整批丢掉，`trim_main` 又把 89 首「第 21 名之后」丢掉 ——
    可**那 89 首正是 PICKUP / TOPIC 曲的名次来源**（《周刊UTAU排行榜60》里 TOPIC 的
    85 / 186 / 333 就是末尾整页表读出来的）。所以在丢之前先按曲名把名次和数字借回来。

    两条纪律（都是 #61 实测踩出来的）：

    * **不借给 HISTORY / OP / ED / 番外行**：炉心融解是 HISTORY 第 5 名，却被借成了主榜
      218 位（用户修回 5）；`items` 给了播放列表时，播放列表里属于那几段的曲名也不借。
    * **允许包含匹配**：整页表里的曲名常常被读成片段（`カンタレラ` ⊆
      `[UTAU]ゆき てくりね - カンタレラ`），只比完全相等会漏掉三首 TOPIC（242/247/142）。
    """
    from utils import chart_playlist

    skip_titles = set()
    for item in items or []:
        if item.get("section") == chart_playlist.EXTRA:
            skip_titles.add(title_match_key(core_title(str(item.get("title") or ""))))
        elif str(item.get("badge") or "").strip().upper() in chart_playlist.SEQUENCE_LABELS:
            skip_titles.add(title_match_key(core_title(str(item.get("title") or ""))))
    skip_titles.discard("")

    sources: List[Tuple[List[str], dict]] = []
    for row in rows or []:
        if _rank_number(row) is None:
            continue
        if not any(str(row.get(name) or "").strip()
                   for name in ("得点", "再生", "评论", "收藏")):
            continue
        keys = _source_title_keys(str(row.get("曲名") or ""))
        if keys:
            sources.append((keys, row))
    if not sources:
        return 0
    borrowed = 0
    for row in rows or []:
        if _rank_number(row) is not None \
                or str(row.get("本周") or "").strip().upper() in ("HISTORY", "OP", "ED"):
            continue
        if str(row.get("角标") or "").strip().upper() in ("HISTORY", "OP", "ED"):
            continue
        if str(row.get("小节") or "").strip() == SECTION_EXTRA:
            continue
        keys = _source_title_keys(str(row.get("曲名") or ""))
        if not keys or any(key in skip_titles for key in keys):
            continue
        source = None
        for key in keys:
            source = next((row2 for row_keys, row2 in sources if key in row_keys), None)
            if source is not None:
                break
        if source is None:
            # 宽松：整页表那行读成了片段（或反过来），只要一方包含另一方就用
            source = next((row2 for row_keys, row2 in sources
                           if any(len(key) >= 3 and len(other) >= 3
                                  and (key in other or other in key)
                                  for key in keys for other in row_keys)), None)
        if source is None or source is row:
            continue
        for name in ("本周", "得点", "再生", "评论", "收藏", "点赞", "上周", "角标"):
            value = source.get(name)
            if value and not str(row.get(name) or "").strip():
                row[name] = value
        if not str(row.get("角标") or "").strip():
            number = _rank_number(row)
            if limit and number is not None and number > int(limit):
                # 主榜 20 名之外、又没有 PICKUP/TOPIC 的标记 → 它是末尾整页表里的
                # 「新音源」段（TOPIC 候选），按 TOPIC 收
                row["角标"] = TOPIC
        borrowed += 1
    if borrowed:
        logging.info("榜单：从末尾整页表借回%d首曲子的名次（PICKUP/TOPIC用得到）", borrowed)
    return borrowed


def derive_weights(rows: Sequence[dict], correct: bool = False) -> None:
    """按站上的计分公式反推权重（默认**只补缺**；`correct=True` 时连印错的也纠正）。

    * 2008 规则：`得点 = 再生 + 评论×评论权重 + 收藏×20`，收藏权重固定 20；
    * 2023 规则：`得点 = 再生 + 评论×评论权重 + (收藏+点赞)×收藏权重`，
      收藏权重与点赞权重相同，`再生权重` 恒为 1.00。

    用户 2026-12-01：「识别的评论权重与视频不符」—— 反推出来的值会和画面上印的对不上，
    所以现在**优先用画面上抄下来的（`评论权重` 已存在就不动）**，这里只补真正缺的，
    并且把结果限制在合理范围内（以前算出过 `-17.83`）。
    用户 2026-12-03（#64）：模型照着提示词里的示例把 12 行抄成 `0.94`，
    这种「印刷值落在解区间外」的要在收尾时纠正，所以加了 `correct=True`。
    """
    for row in rows or []:
        score = _number(row.get("得点"))
        view = _number(row.get("再生"))
        comment = _number(row.get("评论"))
        mylist = _number(row.get("收藏"))
        like = _number(row.get("点赞"))
        if score is None or view is None:
            continue
        if like is not None and not row.get("再生权重"):
            row["再生权重"] = "1.00"
        weight = _number(row.get("评论权重"))
        if correct and comment:
            solved = solve_weight(row)
            if solved["source"] == "solved" and solved["weight"]:
                row["评论权重"] = solved["weight"]
                note = str(row.get("备注") or "").strip()
                row["备注"] = f"{note}；{solved['note']}" if note else solved["note"]
                weight = _number(row["评论权重"])
        if comment and weight is None and like is None and mylist is not None:
            row["评论权重"] = _round(_clamp((score - view - mylist * 20) / comment,
                                           *WEIGHT_BOUNDS["评论权重"]))
        if (mylist or like) and like is not None:
            if not row.get("收藏权重"):
                used = weight if weight is not None else 1.0
                total = (mylist or 0) + (like or 0)
                if total:
                    value = _round(_clamp((score - view - comment * used) / total,
                                          *WEIGHT_BOUNDS["收藏权重"]))
                    row["收藏权重"] = value
                    row["点赞权重"] = value


# 权重的合理范围（画面上印的那些值都在里面；超出就是读错了）
WEIGHT_BOUNDS = {"评论权重": (0.30, 1.20), "收藏权重": (5.0, 40.0),
                 "再生权重": (0.5, 2.0), "点赞权重": (5.0, 40.0)}
# 校验和的容差：印刷都是整数、权重只印两位小数，所以误差大约「2 + 各列之和的 1%」。
# 用比例（2%）当容差太松：得点 19570 时 2% 是 391，评论权重抄成 1.00（真值 0.93）
# 只差 23，会被漏过去 —— 而这正是用户说的「权重与视频不符」。
SCORE_TOLERANCE = 2.0
SCORE_TOLERANCE_RATE = 0.01


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


# 评论权重只印两位小数：反解区间与印刷值比较时留一点余量
WEIGHT_MATCH_SLACK = 0.006
# 得点是截断取整（≤1）、评论权重只印两位小数（≤0.005×评论）→ 允许的印刷误差
def _score_base(row: dict, rule: str = "") -> Optional[float]:
    """计分公式里「与评论权重无关」的那部分：再生 + 收藏×收藏权重（+ 点赞×收藏权重）。"""
    view = _number(row.get("再生"))
    if view is None:
        return None
    mylist = _number(row.get("收藏"))
    like = _number(row.get("点赞"))
    collect_weight = _number(row.get("收藏权重"))
    if collect_weight is None or not 5.0 <= collect_weight <= 40.0:
        collect_weight = 20.0                       # 越界的权重当没读到，按固定 20 算
    if like is not None and (_is_new_rule(rule) or row.get("收藏权重") or row.get("点赞权重")):
        return view + ((mylist or 0) + like) * collect_weight
    return view + (mylist or 0) * collect_weight


def solve_weight(row: dict, rule: str = "") -> dict:
    """由 `得点 = 再生 + 评论×评论权重 + 收藏×收藏权重` **反解**评论权重（用户 2026-12-03）。

    得点只印整数，所以能确定的不是唯一值而是一个区间（同时覆盖截断与四舍五入两种
    取整方式，见用户 2026-12-03 对 `追忆` / `モノクロ` 的实测）：

        w ∈ [(得点-1-再生-收藏×收藏权重)/评论, (得点+1-再生-收藏×收藏权重)/评论]

    * 画面上印的 `评论权重` 落在区间里（±0.006）→ 用它；
    * 落在区间外 / 根本没印 → 取区间中值（保留两位小数，夹在合理范围内）；
    * 评论为 0、或缺 `得点`/`再生`/`评论` → 反解不了，保留印刷值（没有就空着）。

    返回 `{"low", "high", "weight", "source", "note"}`：`low`/`high` 是反解出的区间
    （反解不了时 None），`source` 是 `"printed"`（印刷值可信）/`"solved"`（按公式纠正）/
    `"none"`（没有可用的权重）。

    用户 2026-12-03（#64）的根因：提示词里的示例 `0.94` 被模型照抄，而旧的
    `verify_row()` 在缺权重时假设 1.0，于是**正确的数字被当成错的清空**。现在两边都改成
    「先解权重，再看等式能不能成立」—— 行本身正确就绝不会因为权重印错被清掉。
    """
    result = {"low": None, "high": None, "weight": "", "source": "none", "note": ""}
    printed = _number(row.get("评论权重"))
    if printed is not None:
        result["weight"] = _round(printed)
        result["source"] = "printed"
    score = _number(row.get("得点"))
    comment = _number(row.get("评论"))
    base = _score_base(row, rule)
    if score is None or base is None or not comment or comment <= 0:
        return result
    low = (score - 1.0 - base) / comment
    high = (score + 1.0 - base) / comment
    result["low"], result["high"] = low, high
    if printed is not None and low - WEIGHT_MATCH_SLACK <= printed <= high + WEIGHT_MATCH_SLACK:
        result["source"] = "printed"
        return result
    bound_low, bound_high = WEIGHT_BOUNDS["评论权重"]
    if high < bound_low or low > bound_high:
        # 用户 2026-12-03（#65 的 Toolforge 验证）：公式反解出的区间完全在合理范围外
        # 说明这一行的数字本身有问题，不能把区间端点（可能 10.1 / 12.9）当权重写上去。
        # 印刷值本身在范围内就保留，否则留空，交给 verify/审计点名。
        if printed is not None and bound_low <= printed <= bound_high:
            result["weight"] = _round(printed)
            result["source"] = "printed"
        else:
            result["weight"] = ""
            result["source"] = "none"
            result["note"] = "得点与公式无解，评论权重留空待核对"
        return result
    value = _solved_weight(low, high, bound_low, bound_high)
    result["weight"] = _round(value)
    result["source"] = "solved"
    if printed is not None:
        result["note"] = f"评论权重按公式纠正 {_round(printed)}→{_round(value)}"
    else:
        result["note"] = f"评论权重按公式补为{_round(value)}"
    return result


def _solved_weight(low: float, high: float,
                   bound_low: float, bound_high: float) -> float:
    """解区间的中值（保留两位小数，夹在合理范围内）。

    用户 2026-12-03 的实测：站上「得点」的取整方式并不统一（`追忆` 1463.74 印成 1464、
    `モノクロ` 996.85 印成 996），所以区间取 `[(得点-1-base)/评论, (得点+1-base)/评论]`
    同时覆盖截断与四舍五入。真值离区间中点不超过 `0.5/评论`，取中值再保留两位小数
    基本能还原画面上的权重（`向こう` 0.9692 → 0.97），比「离印刷值最近」更稳：
    印刷值本身可能是照抄示例造成的整体偏差（#64 那 12 行都是 0.94）。
    """
    low = max(low, bound_low)
    high = min(high, bound_high)
    if high < low:
        return low                                    # 无解时交回合理下界，交给 verify 判
    return round((low + high) / 2.0, 2)


def apply_weights(rows: Sequence[dict], rule: str = "") -> Dict[str, list]:
    """把 `solve_weight()` 的结果写回行里（印刷值在解区间内就原样保留）→ 修正了几行。

    只在**行里已经有得点/再生/评论**时才有意义；缺材料的行不动（留给重读/补读）。
    """
    fixed: List[str] = []
    kept = 0
    for row in rows or []:
        solved = solve_weight(row, rule)
        if solved["source"] == "none":
            # 公式反解无解、印刷值又越界：这格不能留在行里（写进条目就是 12.92 这种）
            printed = _number(row.get("评论权重"))
            bound_low, bound_high = WEIGHT_BOUNDS["评论权重"]
            if printed is not None and not bound_low <= printed <= bound_high:
                row.pop("评论权重", None)
            continue
        if not solved["weight"]:
            continue
        current = str(row.get("评论权重") or "").strip()
        if solved["source"] == "printed":
            if not current:
                row["评论权重"] = solved["weight"]
            kept += 1
            continue
        row["评论权重"] = solved["weight"]
        name = str(row.get("曲名") or row.get("本周") or "")
        fixed.append(f"{name}（{solved['note']}）")
        note = str(row.get("备注") or "").strip()
        row["备注"] = f"{note}；{solved['note']}" if note else solved["note"]
    if fixed:
        logging.info("榜单：按公式纠正%d行的评论权重（%s）", len(fixed), "；".join(fixed[:8]))
    return {"fixed": fixed, "kept": kept}


def _solution_fits(row: dict, rule: str = "") -> Optional[bool]:
    """存在「合理范围内的评论权重」让等式在印刷容差内成立吗 → True / False / None（材料不够）。

    这就是「判定改成求解」的核心：只要**存在**一个合理权重能解释这一行，就判它是对的，
    不再因为画面上那格权重印错而清空整行。
    """
    score = _number(row.get("得点"))
    base = _score_base(row, rule)
    comment = _number(row.get("评论"))
    if score is None or base is None or comment is None:
        return None
    if comment <= 0:
        return abs(score - base) <= _print_tolerance(row)
    tolerance = _print_tolerance(row)
    low = (score - base - tolerance) / comment
    high = (score - base + tolerance) / comment
    bound_low, bound_high = WEIGHT_BOUNDS["评论权重"]
    return not (high < bound_low or low > bound_high)


def expected_score(row: dict, rule: str = "") -> Optional[float]:
    """按计分公式算出这一行「应该是多少分」；材料不够返回 None。

    缺 `评论权重` 时先用 `solve_weight()` 反解（以前写死 1.0，把
    `2256 + 65×0.97 + 4500 = 6819` 这样的正确行算成 6821 判成错的）。
    """
    view = _number(row.get("再生"))
    if view is None:
        return None
    comment = _number(row.get("评论"))
    mylist = _number(row.get("收藏"))
    like = _number(row.get("点赞"))
    comment_weight = _number(row.get("评论权重"))
    if comment_weight is None:
        solved = solve_weight(row, rule)
        comment_weight = _number(solved.get("weight")) if solved.get("weight") else 1.0
    if like is not None and (_is_new_rule(rule) or row.get("收藏权重")
                             or row.get("点赞权重")):
        collect_weight = _number(row.get("收藏权重"))
        if collect_weight is None or not 5.0 <= collect_weight <= 40.0:
            collect_weight = 20.0
        return view + (comment or 0) * comment_weight \
            + ((mylist or 0) + like) * collect_weight
    collect_weight = _number(row.get("收藏权重"))
    if collect_weight is None or not 5.0 <= collect_weight <= 40.0:
        collect_weight = 20.0
    if comment is None and mylist is None:
        return None
    return view + (comment or 0) * comment_weight + (mylist or 0) * collect_weight


def _is_new_rule(rule: str) -> bool:
    text = str(rule or "").strip()
    return text.startswith("2023") or text.startswith("202")


def _print_tolerance(row: dict) -> float:
    """印刷取整带来的误差上限：得点截断 ≤1，评论权重只印两位小数 → ≤0.005×评论。"""
    comment = abs(_number(row.get("评论")) or 0.0)
    return 1.2 + 0.0055 * comment


def verify_row(row: dict, rule: str = "") -> Tuple[Optional[bool], str]:
    """这一行的数字自洽吗 → `(通过?, 原因)`；材料不够校验时返回 `(None, "")`。

    用户 2026-12-01 的要求：「不要再给我出现识别错误让我重修」—— 以前每一轮都只是
    「再补一条清洗规则」，错误本身没有发现机制。这里给每行一个**可计算的正确性判据**：

        得点 == 再生 + 评论×评论权重 + (收藏+点赞)×收藏权重

    用户 2026-12-03（#64）把判据从「按印刷权重算等式」改成**求解**：只要**存在**一个
    合理范围内的评论权重能让等式在印刷容差内成立，就判这行通过；`False` 只留给硬矛盾
    （得点 < 再生、任何合理权重都解不出）。这样「权重那格印错/抄错」不会再连累整行数字。

    容差按**印刷方式**算（用户 2026-12-02 的实测）：`得点` 是截断取整（≤1），
    `评论权重` 只保留两位小数（≤0.005×评论）。评论只有 4 的行
    （速栖ギル：`81 + 4×0.95 + 2×20 = 124.8 → 124`）不会被误判为错。
    """
    score = _number(row.get("得点"))
    view = _number(row.get("再生"))
    if score is None or view is None:
        return None, ""
    if score < view:
        return False, f"得点{score:g}小于再生{view:g}（多半把两格抄反了）"
    fits = _solution_fits(row, rule)
    if fits is None:
        return None, ""
    if fits:
        return True, ""
    solved = solve_weight(row, rule)
    if solved["low"] is not None:
        bound_low, bound_high = WEIGHT_BOUNDS["评论权重"]
        return False, (f"得点{score:g}与公式对不上（反解出评论权重 "
                       f"{solved['low']:.2f}～{solved['high']:.2f}，"
                       f"超出 {bound_low:g}～{bound_high:g} 的合理范围）")
    return False, f"得点{score:g}与公式算出的{expected_score(row, rule) or 0:.0f}对不上"


def repair_row(row: dict, rule: str = "") -> str:
    """尽量把这一行修到自洽 → 返回修了什么（`""` = 没动）。

    只做**不改语义**的动作：把抄反的 得点/再生 换回来、按公式纠正评论权重、
    丢掉超出范围的其它权重让 `derive_weights()` 重算。改不好就交给
    `_reread_failed()` 重读那一张卡。
    """
    changed: List[str] = []
    if _number(row.get("得点")) is not None and _number(row.get("再生")) is not None \
            and _number(row.get("得点")) < _number(row.get("再生")):
        swapped = dict(row)
        swapped["得点"], swapped["再生"] = row.get("再生"), row.get("得点")
        ok, _why = verify_row(swapped, rule)
        if ok:
            row["得点"] = swapped["得点"]
            row["再生"] = swapped["再生"]
            changed.append("交换得点/再生")
    for name in ("收藏权重", "点赞权重", "再生权重"):
        value = _number(row.get(name))
        low, high = WEIGHT_BOUNDS[name]
        if value is not None and not low <= value <= high:
            row.pop(name, None)
            changed.append(f"丢掉越界的{name}")
    solved = solve_weight(row, rule)
    if solved["source"] == "solved" and solved["weight"]:
        row["评论权重"] = solved["weight"]
        changed.append(solved["note"])
    elif solved["source"] == "none":
        printed = _number(row.get("评论权重"))
        low, high = WEIGHT_BOUNDS["评论权重"]
        if printed is not None and not low <= printed <= high:
            row.pop("评论权重", None)
            changed.append("丢掉越界的评论权重")
    if changed:
        derive_weights([row])
    return "；".join(changed)


def repair_numbers(rows: Sequence[dict], rule: str = "") -> Dict[str, List[str]]:
    """把所有行过一遍 `repair_row()` → `{"fixed": [...], "failed": [...]}`（都带曲名）。"""
    fixed: List[str] = []
    failed: List[str] = []
    for row in rows or []:
        ok, _why = verify_row(row, rule)
        if ok is not False:
            continue
        what = repair_row(row, rule)
        ok, why = verify_row(row, rule)
        name = str(row.get("曲名") or row.get("本周") or "")
        if ok:
            fixed.append(f"{name}（{what or '重算权重'}）")
        else:
            failed.append(f"{name}（{why}）")
    if fixed:
        logging.info("榜单：修正%d行数字（%s）", len(fixed), "；".join(fixed[:8]))
    return {"fixed": fixed, "failed": failed}


def _round(value: float) -> str:
    text = f"{value:.2f}"
    if text.endswith("0"):
        text = f"{value:.1f}"
    return text


def _number(value: object) -> Optional[float]:
    """`"1,234"` → `1234.0`；认不出返回 None。"""
    text = re.sub(r"[^\d.\-]", "", str(value or ""))
    if not text or text in ("-", "."):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def batches(items: Sequence, size: int) -> List[List]:
    """把一长串东西切成每份 `size` 个（`size <= 0` 时一份一个）。"""
    step = max(1, int(size or 1))
    return [list(items[index:index + step]) for index in range(0, len(items), step)]


def build_retry_prompt(spec: ChartSpec, index: int, extra: str = "") -> str:
    """0 行批次的重试用提示词（`first`/`last` 用不到，不必再算）。"""
    tail = f"\n补充要求：{extra.strip()}\n" if str(extra or "").strip() else ""
    return RETRY_PROMPT.format(title=f"{spec.page_prefix} #{index}", label=spec.label,
                               index=index, extra=tail)


def build_badge_prompt(spec: ChartSpec, index: int) -> str:
    """角标兜底提问（只问粉/绿底的行）。"""
    return BADGE_PROMPT.format(title=f"{spec.page_prefix} #{index}", label=spec.label,
                               index=index)


def build_backfill_prompt(spec: ChartSpec, index: int, titles: Sequence[str]) -> str:
    """补读提问：TOPIC / PICKUP 卡片 + 点名的几首曲子。"""
    wanted = "\n".join(f"   - {title}" for title in titles if str(title or "").strip()) or "   - （无）"
    return BACKFILL_PROMPT.format(title=f"{spec.page_prefix} #{index}", label=spec.label,
                                  index=index, wanted=wanted)


def _images_for(group: Sequence[Tuple[float, bytes]]) -> List[str]:
    """一批帧 → 编码后的图片列表。"""
    images = []
    for _fraction, data in group:
        encoded = ai_css.encode_image_bytes(data)
        if encoded:
            images.append(encoded)
    return images


def _ask(cfg: dict, prompt: str, images: List[str],
         meta: Optional[dict] = None) -> Optional[dict]:
    """问一次模型 → `parse_payload` 的结果（失败返回 None，只记一行 DEBUG）。

    `meta` 传进来时会把网络错误写进去：调用方靠它区分「网络失败」与「画面里没卡片」
    （用户 2026-12-03：以前两者都只写「读到0行」，失败的批次被当成真空白永久丢失）。
    """
    text, error = ai_css.ask(cfg, prompt, images, system=SYSTEM_PROMPT,
                             max_tokens=MAX_TOKENS, temperature=0.1)
    if error:
        logging.debug("榜单识别请求失败：%s", error)
        if isinstance(meta, dict):
            meta["error"] = str(error)
        return None
    return parse_payload(text)


# 整页排名表（影片末尾 TOP100）专读提示词。用户 2026-12-01：「TOP曲、番外曲和PICKUP曲中也有
# OCR 识别不完全而造成的识别失败，这个方案只解决到主榜」—— 所以这张表不只为「查漏」，
# 它和卡片是**两处独立印刷**：主榜 / PICKUP 名次 ≤100 的曲子两边都能对上，
# 对不上的就是读错了；番外 / TOPIC 不在表里，只能靠卡片自身的补正值 + 校验和。
TABLE_PROMPT = """\
这些图是《{title}》（{label}第{index}期）周刊视频末尾的**整页排名表**（一页几十行，
名次从 1 到 100 以上）。表里每一行是这样：

  名次 | TOTAL(得点) | VIEW(再生) | COMMENT(评论) | MYLIST(收藏)
       | 投稿时间 | 稿件编号 | 曲名

**每个数字下面或旁边还印着一行补正值**：`COMMENT` 下面是 `×0.94` 这种、
`MYLIST` 下面是 `×20`、`VIEW` 下面是 `×1.0`。请**照抄**这些值，不要自己算。

只输出 JSON（**样例里所有值都是 null，只是给你看键名**），一行一条，按名次从小到大：
{{"rows": [
  {{"本周": null, "曲名": null, "得点": null, "再生": null, "评论": null,
    "评论权重": null, "收藏": null, "收藏权重": null, "再生权重": null}}
]}}

规则：
1. 只要表里印出来的行就抄，一页抄完再抄下一页。
2. 「得点」＝TOTAL 那一列，「再生」＝VIEW，「评论」＝COMMENT，「收藏」＝MYLIST。
3. 曲名照画面原文抄（`【…】` 里的东西也照抄，程序会自己清洗）。
4. 看不清的格子写 null，**绝对不要猜**；名次读不清就把整行写 null。
5. 这张表里**名次越大得点越小**（同一页里得点应当是单调递减的）；如果某一行算不平，
   请把它整行写 null，不要硬抄一个能对上的数字。
5. 无关的画面（没有表格的）返回 {{"rows": []}}。
{extra}"""

# 整页表只在这些帧里找：影片后半段 + 读到过 21 名以后的批次
TABLE_SCAN_START = 0.35          # 从整片 35% 处开始往后找
TABLE_TAIL_FRAMES = 24           # 兜底：最后这么多帧里每隔几张抽一张
TABLE_TOP_CROP = (0.0, 0.0, 0.40, 0.18)   # 左上角（印着 `TOP100` 的地方）
TABLE_BANNER_CROP = (0.0, 0.0, 0.22, 0.10)  # 更窄的「TOP100」字样区（OCR 快一些）
TABLE_PROBES = 10                # 兜底探测最多 OCR 几张（一张 ~2 秒，别把整段扫一遍）
TABLE_MIN_ROWS = 8               # 一次表格 pass 至少要读出这么多行才算数
TABLE_EXTRA_FRAMES = 6           # 读到 21 名以后时，再均匀补这么多片尾帧覆盖表头页
TABLE_COVER_RETRY_GROUPS = 2     # 表覆盖不足时最多再问几组（每组 4 张）
TABLE_EXPAND_LIMIT = 120         # 表格区间扩帧的上限（一帧 4 行，100 名约 25~40 帧）
# 帧太少（截图兜底 / 单测里的小样本）就别找整页表了：真周刊一期 600 帧左右，
# 只有几帧时整页表肯定不在里面，白花一次请求。
TABLE_MIN_FRAMES = 20


def _is_table_frame(data: bytes) -> bool:
    """这一帧是不是整页排名表（左上角印着 `TOP100`）。

    只 OCR 左上角那一小块（22%×10%），`sm9419666.mp4` 实测能读出 `TOP100` / `TOP1OO`，
    普通卡片那一块是 `OPENINGNUME` / `DATE` 之类完全不同的词，按前缀匹配就够区分。
    用户 2026-12-02：第 63 期的横幅读出来是 `TOP10`（`TOP100` 被截断），以前的 `TOP1`
    前缀虽然能过，但把范围写死成「百名」；站上已经出现 215 / 248 名，横幅也可能是
    `TOP300`，所以改成「TOP + 任意数字」。
    """
    crop = chart_ocr.numbers_crop(data, scale=3, box=TABLE_BANNER_CROP)
    for line in chart_ocr.read_text(crop) or []:
        text = re.sub(r"[^A-Z0-9]", "", str(line).upper())
        if re.match(r"^TOP\d{2,}", text) or text.startswith("TOPI"):
            return True
    return False


# 整页排名表的固定版式（用户 2026-12-05 的 #67 复盘）：每页 4 行，右侧五列依次是
# 名次 / 合計ポイント / 再生数 / コメント数 / マイリスト数。数字之间靠得比较近，所以按
# 「离哪一列的中心最近」归位，比严格落在区间里稳。
TABLE_COLUMNS = (("名次", 0.24, 0.40), ("得点", 0.42, 0.61),
                 ("再生", 0.60, 0.735), ("评论", 0.73, 0.875), ("收藏", 0.875, 1.0))
TABLE_ROW_GAP = 0.15      # 相邻两行名次的最小纵向距离（占画面高度的比例）
TABLE_MIN_ROWS = 3        # 一页至少读到 3 行才认（翻页渐变帧会被丢掉）


def _table_page_tops(data: bytes) -> List[int]:
    """整页排名表每一行「名次」的纵坐标；不是表格页返回 `[]`。

    只看左侧名次那一列（画面宽度的 24%～40%）的橙色像素：表格页每行都有一个橙色的大
    名次数字，卡片页那一块是 PV 画面或白底，几乎不会有这么多橙色像素。这一层是纯
    numpy，单帧约 2ms —— 用户 2026-12-05 明确要求别再逐帧跑横幅 OCR 判断表格页。
    """
    try:
        import io

        import numpy as np
        from PIL import Image
    except Exception as error:               # noqa: BLE001 - 没装 PIL/numpy 就当没有表格
        logging.debug("整页表版式扫描不可用：%s", error)
        return []
    try:
        image = Image.open(io.BytesIO(data)).convert("RGB")
    except Exception as error:               # noqa: BLE001 - 坏帧直接跳过
        logging.debug("整页表版式扫描：这张帧打不开（%s）", error)
        return []
    width, height = image.size
    pixels = np.asarray(image).astype(int)
    orange = ((pixels[:, :, 0] > 170) & (pixels[:, :, 1] > 50)
              & (pixels[:, :, 1] < 175) & (pixels[:, :, 2] < 120))
    column = orange[:, int(0.24 * width):int(0.40 * width)].sum(axis=1)
    threshold = max(2, int(0.012 * width))
    runs: List[List[int]] = []
    current: List[int] = []
    for y in range(height):
        if column[y] > threshold:
            current.append(y)
        elif current:
            runs.append(current)
            current = []
    if current:
        runs.append(current)
    tops: List[int] = []
    for run in runs:
        if not 5 <= len(run) <= 30:
            continue
        top = run[0]
        if tops and top - tops[-1] < TABLE_ROW_GAP * height:
            continue                      # DATE 标签那一行也是橙色，靠「离上一行太近」丢掉
        tops.append(top)
    return tops if len(tops) >= TABLE_MIN_ROWS else []


def _scan_table_page(data: bytes) -> List[dict]:
    """整页排名表 → 行列表（只带 名次/得点/再生/评论/收藏）。

    逐页版式扫描：整页放大 3 倍只 OCR 一次，拿到每段文字的位置，再按「纵向落在哪一
    行、横向落在哪一列」归位。用户 2026-12-05 的 #67 复盘：原来 4 帧一个请求，
    模型输出被截断、一页只回 1～2 行；按版式裁出来读，一页一次就够。
    """
    tops = _table_page_tops(data)
    if not tops:
        return []
    try:
        import io

        from PIL import Image
    except Exception:                        # noqa: BLE001 - 已在 _table_page_tops 记过日志
        return []
    try:
        image = Image.open(io.BytesIO(data)).convert("RGB")
    except Exception:                        # noqa: BLE001
        return []
    width, height = image.size
    left = int(0.20 * width)
    scaled = image.crop((left, 0, width, height)).resize(
        ((width - left) * 3, height * 3), Image.LANCZOS)
    buffer = io.BytesIO()
    scaled.save(buffer, format="PNG")
    boxes = chart_ocr.read_boxes(buffer.getvalue())
    if not boxes:
        return []
    rows: Dict[int, Dict[str, int]] = {}
    for (x0, y0, x1, y1), text, score in boxes:
        token = re.sub(r"[\s,]", "", str(text))
        if not re.fullmatch(r"\d+", token) or float(score) < 0.6:
            continue
        center_x = (float(x0) + float(x1)) / 2.0 / 3.0 + left
        center_y = (float(y0) + float(y1)) / 2.0 / 3.0
        for top in tops:
            if not (top - 1 <= center_y <= top + 31):
                continue
            name = None
            for column_name, start, end in TABLE_COLUMNS:
                if start * width <= center_x <= end * width:
                    name = column_name
                    break
            if name:
                rows.setdefault(top, {})[name] = int(token)
            break
    return [row for row in rows.values() if "名次" in row]


def _scanned_row_ok(row: dict) -> bool:
    """扫描出来的一行过不过等式校验（`得点 = 再生 + 评论×权重 + 收藏×20`）。

    站上印的权重一定是 0.3～1.2 之间的数（见 `WEIGHT_BOUNDS`），反解出来的权重越界就
    说明这一行的某个数字被读错了 —— 宁可这一行不要，也不要把错数字写进页面。
    """
    try:
        score = int(row.get("得点"))
        view = int(row.get("再生"))
        comment = int(row.get("评论"))
        mylist = int(row.get("收藏"))
    except (TypeError, ValueError):
        return False
    if min(score, view, comment, mylist) < 0 or score < view:
        return False
    if comment <= 0:
        return abs(score - view - 20 * mylist) <= 2
    weight = (score - view - 20 * mylist) / float(comment)
    return 0.25 <= weight <= 1.4


def _frame_signature(data: bytes) -> Optional[bytes]:
    """整页表帧的「同一页」签名：缩小成 16×12 的灰度图。

    同一页在视频里会连续出现好几帧（每页约 7 秒、每 2 秒抽一帧），但相邻帧经过视频
    压缩后字节并不完全一样，`md5` 挡不住重复。用户 2026-12-05：降低到 16×12 灰度再
    比，噪声被平均掉，同一页的签名完全一样。取不到图片时返回 `None`（当作新帧）。
    """
    try:
        import io

        from PIL import Image
    except Exception:                        # noqa: BLE001 - 没装 PIL 就不去重
        return None
    try:
        image = Image.open(io.BytesIO(data)).convert("L").resize((16, 12), Image.BOX)
    except Exception:                        # noqa: BLE001
        return None
    return bytes(image.tobytes())


def _same_page(left: bytes, right: bytes) -> bool:
    """两张 `_frame_signature()` 是不是同一页（同一页的灰度差平均不到 0.2 级，换页约 14）。"""
    if not left or not right or len(left) != len(right):
        return False
    return sum(abs(a - b) for a, b in zip(left, right)) / float(len(left)) <= 1.0


def _scan_table_pages(frames: Sequence[Tuple[float, bytes]],
                      progress=None) -> Tuple[Dict[str, dict], List[Tuple[float, bytes]]]:
    """逐页读整页排名表 → `{名次: {得点, 再生, 评论, 收藏}}`（同一页多帧投票）。

    用户 2026-12-05 的方案：不再猜「哪些帧是表格页」（#67 里靠卡片信号推出来的帧集合
    覆盖不到 9～18 名那几页），而是把**每一帧**都用 `_table_page_tops()` 过一遍；同一页
    的相邻帧内容完全一样（静态画面），用哈希去重，一页只 OCR 一次。
    """
    if not frames:
        return {}, []
    signature = None
    votes: Dict[int, Dict[Tuple[int, int, int, int], int]] = {}
    unread: List[Tuple[float, bytes]] = []
    pages = 0
    for number, (_position, data) in enumerate(frames, start=1):
        if progress:
            progress(number, len(frames))
        tops = _table_page_tops(data)
        if not tops:
            continue
        current = _frame_signature(data)
        if signature is not None and current is not None and _same_page(signature, current):
            continue                        # 还是上一页（视频压缩噪声很小），别再读一遍
        signature = current
        rows = [row for row in _scan_table_page(data) if _scanned_row_ok(row)]
        if len(rows) < len(tops):
            # 这一页有行没读全（#67 的 45～48 页把 666 读成 999，等式校验不过）：
            # 把这一帧留给 AI 再读一次，别让整页作废。
            unread.append((_position, data))
        if not rows:
            continue                        # 翻页动画 / 渐变帧（一页 4 行全没读出来）
        pages += 1
        for row in rows:
            key = (int(row["得点"]), int(row["再生"]), int(row["评论"]), int(row["收藏"]))
            votes.setdefault(int(row["名次"]), {})
            votes[int(row["名次"])][key] = votes[int(row["名次"])].get(key, 0) + 1
    table: Dict[str, dict] = {}
    for rank, counter in votes.items():
        key = max(counter.items(), key=lambda item: item[1])[0]
        table[str(rank)] = {"得点": str(key[0]), "再生": str(key[1]),
                            "评论": str(key[2]), "收藏": str(key[3])}
    if pages:
        logging.info("整页表：逐页版式扫描读了%d页，%d行通过等式校验", pages, len(table))
    return table, unread


def _merge_scanned_table(table: Dict[str, dict], scanned: Dict[str, dict]) -> int:
    """把逐页扫描出来的数字并进整页表：扫描出来的行是**整页自洽**的，直接以它为准。

    用户 2026-12-05（#67 复盘）：AI 读出来的表行可能只对了几格、甚至把邻行的数字拼在
    一起（第 21 名 得点 1203 + 别行的再生 → 反解出权重 -8.6）。逐页扫描的一行 4 个数字
    来自同一页、同一行，还过了等式校验，所以扫描到的行整行覆盖 AI 的值，只保留 AI 读的
    曲名/权重以外的字段。扫描没覆盖到的名次（1～20 的卡片、101 名以后的 TOPIC 编号）
    仍用 AI 的结果。
    """
    filled = 0
    for rank, row in (scanned or {}).items():
        target = table.setdefault(rank, {})
        changed = False
        for name in ("得点", "再生", "评论", "收藏"):
            value = str(row.get(name) or "").strip()
            if not value:
                continue
            if str(target.get(name) or "").strip() != value:
                target[name] = value
                filled += 1
                changed = True
        if not changed:
            continue
        try:
            weight = ((int(target["得点"]) - int(target["再生"])
                       - 20 * int(target["收藏"])) / float(target["评论"]))
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            continue
        if 0.25 <= weight <= 1.4:
            target["评论权重"] = "%.2f" % weight
    if filled:
        logging.info("整页表：逐页扫描读到的行整行覆盖AI读数（%d处数字）", filled)
    return filled


# ---- 卡片版式扫描（用户 2026-12-06：1～20 名的卡片 AI 偶尔整批读空）----
# 卡片右侧那一列是固定版式：大号名次/新音源累计编号在最上面，下面依次是 LAST WEEK /
# TOTAL / VIEW / COMMENT / MYLIST，底部条印着曲名与 MOVIE ID（`sm1234567`）。
# 数字是规整字体、本地 OCR 读得准；大号名次是艺术字读不稳，所以身份靠底部条的编号来认
# ——播放列表里就有 `video_id`，比读大号数字可靠得多。
CARD_COLUMN_LEFT = 0.78                 # 右侧数值列的左边界（占画面宽度）
# 各数值格在**整幅画面**里的纵向范围（实测 #67 的 480x360 卡片：TOTAL ≈0.30、
# VIEW ≈0.41、COMMENT ≈0.50、MYLIST ≈0.58；上面是 LAST WEEK，下面紧接着 DATE）。
CARD_VALUE_BANDS = (("得点", 0.26, 0.365), ("再生", 0.365, 0.46),
                    ("评论", 0.46, 0.54), ("收藏", 0.54, 0.645))
CARD_ID_BAND = (0.70, 1.0)              # 底部条：曲名 / 歌姬 / MOVIE ID
CARD_SCAN_DEADLINE = 90.0               # 秒；只在「播放列表里有卡还没读到数字」时才跑


def _card_layout_numbers(data: bytes) -> Optional[dict]:
    """卡片右侧固定版式 → `{得点,再生,评论,收藏,评论权重}`；不是卡片/等式不过返回 None。

    只裁右侧那一列（0.78W 起，高度 0–80%）放大 3 倍 OCR 一次，按「纵向落在哪一段」归位
    到 得点/再生/评论/收藏；数字必须满足 `得点 = 再生 + 评论×权重 + 收藏×20`（权重按等式
    反解，限制在 0.25～1.4），否则判成脏帧丢掉 —— 这条等式是版式扫描唯一的验收标准。
    """
    try:
        import io

        from PIL import Image
    except Exception as error:               # noqa: BLE001 - 没装 PIL 就当没有卡片扫描
        logging.debug("卡片版式扫描不可用：%s", error)
        return None
    try:
        image = Image.open(io.BytesIO(data)).convert("RGB")
    except Exception:                        # noqa: BLE001 - 坏帧直接跳过
        return None
    width, height = image.size
    if width < 160 or height < 120:
        return None
    scale = 3
    crop = image.crop((int(CARD_COLUMN_LEFT * width), 0, width,
                       int(0.80 * height)))
    crop = crop.resize((crop.width * scale, crop.height * scale), Image.LANCZOS)
    buffer = io.BytesIO()
    try:
        crop.save(buffer, format="PNG")
        boxes = chart_ocr.read_boxes(buffer.getvalue())
    except Exception:                        # noqa: BLE001 - OCR 出错就当这帧读不出来
        return None
    found: Dict[str, str] = {}
    for bbox, text, _score in boxes or []:
        raw = str(text or "").strip()
        # 只认「纯数字」的格子：`x0.98`（评论权重）、`X20`（收藏权重小字）这类带字母/
        # 百分号的文本不是数值，不能被当成数字归位（#67 的 m.u. 卡片就被 `x0.98` 抢了
        # 「评论」那一格，导致等式校验失败）。
        if not re.fullmatch(r"[\d,]+", raw):
            continue
        digits = re.sub(r"\D", "", raw)
        if not digits:
            continue
        center = (float(bbox[1]) + float(bbox[3])) / 2.0 / (scale * height)
        for name, low, high in CARD_VALUE_BANDS:
            if low <= center < high:
                found.setdefault(name, digits)
                break
    if not found.get("得点") or not found.get("再生"):
        return None
    try:
        score = int(found["得点"])
        view = int(found["再生"])
        comment = int(found.get("评论") or 0)
        mylist = int(found.get("收藏") or 0)
    except (TypeError, ValueError):
        return None
    weight = 0.0
    if comment > 0:
        weight = (score - view - 20 * mylist) / float(comment)
        if not 0.25 <= weight <= 1.4:
            return None
    elif abs(score - view - 20 * mylist) > 2:
        return None
    return {"得点": str(score), "再生": str(view), "评论": str(comment),
            "收藏": str(mylist),
            "评论权重": "%.2f" % weight if weight else ""}


def _card_layout_identity(data: bytes) -> Tuple[str, str]:
    """卡片底部条 → `(视频编号, 文本)`；认不出编号时视频编号为空串。

    底部条印着曲名与 MOVIE ID，编号能直接在播放列表里查到条目 —— 这是版式扫描认身份的
    主路径；编号读不出来才退回去用曲名匹配（`chart_playlist.match_item`）。
    """
    try:
        import io

        from PIL import Image
    except Exception as error:               # noqa: BLE001
        logging.debug("卡片版式扫描不可用：%s", error)
        return "", ""
    try:
        image = Image.open(io.BytesIO(data)).convert("RGB")
    except Exception:                        # noqa: BLE001
        return "", ""
    width, height = image.size
    if width < 160 or height < 120:
        return "", ""
    scale = 2
    crop = image.crop((0, int(CARD_ID_BAND[0] * height), width, height))
    crop = crop.resize((crop.width * scale, crop.height * 3), Image.LANCZOS)
    buffer = io.BytesIO()
    try:
        crop.save(buffer, format="PNG")
        boxes = chart_ocr.read_boxes(buffer.getvalue())
    except Exception:                        # noqa: BLE001
        return "", ""
    text = " ".join(str(item[1] or "") for item in boxes or [])
    match = re.search(r"(?:sm|nm|so)\d{4,}", text, re.I)
    return (match.group(0).lower() if match else ""), text


def _scan_card_layouts(frames: Sequence[Tuple[float, bytes]],
                       items: Sequence[dict],
                       skip_positions: Optional[set] = None,
                       deadline: float = 0.0) -> List[dict]:
    """给「播放列表里还没读到数字的卡」补读 → 行列表（带名次/曲名，交给 align 定位）。

    只在识别结果里确实缺卡时才调用（用户 2026-12-06）：正常一期补得差不多，白扫一遍
    会白花 1～2 分钟。每张卡要两次小 OCR（右列数字 + 底部编号），到 `deadline` 秒就停；
    认出的卡的编号/曲名对应播放列表条目，名次、小节、角标都直接取条目的。
    """
    from utils import chart_playlist

    if not frames or not items or not chart_ocr.available():
        return []
    skip = set(skip_positions or ())
    by_id: Dict[str, dict] = {}
    for item in items:
        video_id = str(item.get("video_id") or "").strip().lower()
        if video_id:
            by_id.setdefault(video_id, item)
    budget = float(deadline or CARD_SCAN_DEADLINE)
    started = time.time()
    rows: List[dict] = []
    wanted = {id(item) for item in items}
    for position, data in frames:
        if _position_key(position) in skip:
            continue
        if time.time() - started > budget:
            logging.info("卡片版式扫描：到时限（%.0f秒）就停", budget)
            break
        numbers = _card_layout_numbers(data)
        if numbers is None:
            continue
        video_id, text = _card_layout_identity(data)
        item = by_id.get(video_id) if video_id else None
        if item is None and text:
            item = chart_playlist.match_item([text], items)
        if item is None or id(item) not in wanted:
            continue
        wanted.discard(id(item))
        row: dict = dict(numbers)
        if video_id:
            row["id"] = video_id
        row["本周"] = str(item.get("rank") or "").strip()
        row["曲名"] = str(item.get("title") or item.get("raw_title") or "")
        row[FRAME_KEY] = "%.3f" % float(position)
        section = str(item.get("section") or "").strip()
        if section in (SECTION_EXTRA, SECTION_MMD):
            row["小节"] = section
        badge = str(item.get("badge") or "").strip()
        if badge:
            row["角标"] = badge
        elif item.get("candidate") == TOPIC:
            row["角标"] = TOPIC
        rows.append(row)
        if not wanted:
            break
    if rows:
        logging.info("卡片版式扫描：补读到%d张卡片的数字", len(rows))
    return rows



def _apply_layout_rows(rows: List[dict], layout_rows: Sequence[dict]) -> int:
    """卡片版式扫描读到的行 → 直接写进识别结果。

    用户 2026-12-06（#68）：rank15「ココロ」的卡标题被读成「コロコロ」，那一行在
    `merge()` 阶段就被当成「不在官方播放列表里」丢掉了；版式扫描明明读到了
    sm9797821 的数字，却只能再生成一条行交给 align 猜，猜不回来就白扫。这里按
    画面编号 / 主榜名次直接并进已生成的行（只补空字段），扫到的行不会再丢。
    """
    if not rows or not layout_rows:
        return 0
    applied = 0
    for scanned in layout_rows:
        wanted = {name: scanned.get(name)
                  for name in ("得点", "再生", "评论", "收藏", "评论权重")}
        if not str(wanted.get("得点") or "").strip():
            continue
        number = str(scanned.get("本周") or "").strip()
        video_id = str(scanned.get("id") or "").strip().lower()
        target: Optional[dict] = None
        for row in rows:
            if video_id and str(row.get("id") or "").strip().lower() == video_id:
                target = row
                break
        if target is None:
            for row in rows:
                if (str(row.get("小节") or "").strip()
                        or _off_table(row)):
                    continue
                if str(row.get("本周") or "").strip() != number:
                    continue
                if str(row.get("得点") or "").strip():
                    continue
                target = row
                break
        if target is None:
            continue
        for name, value in wanted.items():
            if value and not str(target.get(name) or "").strip():
                target[name] = value
        applied += 1
    if applied:
        logging.info("卡片版式扫描：%d张卡片的数字直接并进识别结果", applied)
    return applied


def _fill_missing_by_layout(rows: Sequence[dict],
                            frames: Sequence[Tuple[float, bytes]],
                            alt_frames: Sequence[Tuple[float, bytes]],
                            items: Sequence[dict]) -> List[dict]:
    """播放列表里有卡、这一轮却没读到数字 → 用卡片版式扫描补（主视频源优先）。

    只在真缺的时候跑，而且**只缺主榜卡片**才跑：PICKUP / TOPIC / 番外 本来就没有
    名次卡片，为它们扫描是白烧时间。单帧版权式扫描要两次 OCR（约 2 秒/帧），所以
    主源每 6 帧取 1、B 站第二源每 8 帧取 1，总时限 `CARD_SCAN_DEADLINE` 秒。
    """
    if not rows or not items:
        return []
    read = {str(row.get("曲名") or "") for row in rows
            if str(row.get("得点") or "").strip()}
    missing = [item for item in items
               if str(item.get("section") or "").strip() in ("", SECTION_MAIN)
               and item.get("rank")
               and str(item.get("title") or item.get("raw_title") or "") not in read]
    if not missing:
        return []

    logging.info("卡片版式扫描：%d张主榜卡片这轮没读到数字，开始用固定版式补读", len(missing))
    logging.info("卡片版式扫描：缺数字的名次%s",
                 "、".join(str(item.get("rank") or "") for item in missing))
    started = time.time()
    # 用户 2026-12-06（#68 复盘）：固定 90 秒扫不完 5 张卡（每张要两次 OCR、还要扫掉
    # 不命中的帧），名次唯一的卡就永远补不上。按缺卡数量放宽一点，上限 4 分钟。
    total_budget = min(240.0, CARD_SCAN_DEADLINE + 20.0 * max(0, len(missing) - 2))
    found: List[dict] = []

    def near_frames(source: Sequence[Tuple[float, bytes]]) -> List[Tuple[float, bytes]]:
        """按「同名单曲邻居卡片的画面位置」挑帧：卡片是按名次顺序播的，缺的那张就在
        相邻名次卡片附近，先扫这些窗口，比从头每 6 帧扫一遍命中率高得多。"""
        known: List[Tuple[int, float]] = []
        for row in rows:
            rank = str(row.get("本周") or "").strip()
            position = row.get(FRAME_KEY)
            if not rank.isdigit() or position in (None, ""):
                continue
            try:
                known.append((int(rank), float(position)))
            except (TypeError, ValueError):
                continue
        centers: List[float] = []
        for item in missing:
            try:
                rank = int(str(item.get("rank") or "").strip())
            except (TypeError, ValueError):
                continue
            for neighbour_rank, position in sorted(known,
                                                   key=lambda pair: abs(pair[0] - rank))[:2]:
                centers.append(position)
        if not centers:
            # 一条带 `_帧` 的行都没有（例如沿用了旧缓存）：退回按固定间隔抽样，
            # 至少别因为没线索就完全不补读。
            return list(source or ())[::3]
        ranked: List[Tuple[float, Tuple[float, bytes]]] = []
        for item in source or ():
            try:
                position = float(item[0])
            except (TypeError, ValueError):
                continue
            distance = min(abs(position - center) for center in centers)
            if distance <= 0.12:
                ranked.append((distance, item))
        ranked.sort(key=lambda pair: pair[0])
        return [item for _distance, item in ranked]

    for candidates in (near_frames(frames), near_frames(alt_frames)):
        if len(found) >= len(missing):
            break
        left = [item for item in missing
                if str(item.get("title") or item.get("raw_title") or "")
                not in {str(row.get("曲名") or "") for row in found}]
        if not left or not candidates:
            continue
        budget = max(0.0, total_budget - (time.time() - started))
        if budget <= 0:
            break
        found.extend(_scan_card_layouts(candidates, left, deadline=budget))
    # 邻近窗口没扫全时，用剩下的时间把剩下的帧按固定间隔粗扫一遍（覆盖「邻居卡片
    # 也没读到帧」的情况），命中就停。
    left = [item for item in missing
            if str(item.get("title") or item.get("raw_title") or "")
            not in {str(row.get("曲名") or "") for row in found}]
    if left:
        for candidates, stride in ((frames, 4), (alt_frames, 6)):
            budget = max(0.0, total_budget - (time.time() - started))
            if budget <= 0 or not candidates:
                break
            found.extend(_scan_card_layouts(list(candidates)[::stride], left,
                                            deadline=budget))
            left = [item for item in left
                    if str(item.get("title") or item.get("raw_title") or "")
                    not in {str(row.get("曲名") or "") for row in found}]
            if not left:
                break
    return found



def _table_frames(frames: Sequence[Tuple[float, bytes]],
                  collected: Sequence[dict]) -> List[Tuple[float, bytes]]:
    """挑出「整页排名表」的那些帧（**贵在本地 OCR，所以要限量**）。

    1. 主力信号：本轮识别里**读到过名次 ≥ 21** 的行 —— 整页表就在它们那些帧上
       （它们在 ``_帧`` 里，零成本，不用再 OCR）；
    2. 一张都没有时，在影片后 25% 里**最多 OCR `TABLE_PROBES` 张**找 `TOP100`
       横幅（一张 ~2 秒，不能把 400 帧全扫一遍）；
    3. 还是找不到就用最后几帧（整页表通常在片尾）。
    """
    if not frames or len(frames) < TABLE_MIN_FRAMES:
        return []
    by_position = {round(float(position), 2): item for position, item in frames}
    chosen: List[Tuple[float, bytes]] = []
    seen: set = set()

    def add(item: Tuple[float, bytes]) -> None:
        key = round(float(item[0]), 2)
        if key in seen:
            return
        seen.add(key)
        chosen.append(item)


    def add_with_neighbours(position: float) -> bool:
        target = round(float(position), 2)
        found = False
        for item in frames:
            # 位置是「全片的百分比」：±2%（28 分钟的片子约 34 秒）足够覆盖相邻几帧
            if abs(float(item[0]) - target) <= 0.02:
                add(item)
                found = True
        return found

    # 用户 2026-12-05（#67 复盘）：整页排名表就在**最后一张主榜卡（1 名）之后**。
    # 以前只靠「读到 21 名以后」的信号帧圈区间，而 #67 卡片阶段没有 ≥21 名的
    # 主榜行，于是退到「后 25% 里 OCR 找 TOP100」，只命中 3 个探测点 ±2% 的 74 帧 ——
    # 表在 0.88～1.0（2～100 名），74 帧只读到 53 行，主榜 9～18 名永远空着。
    # 主榜 1 名是片尾最后一张卡，它之后的帧（先是「100 位以内」提示页，再是整页表）
    # 就是表所在的那一段。
    last_card = 0.0
    for row in collected or []:
        if _off_table(row):
            continue
        number = _rank_number(row)
        if number is None or not (1 <= int(number) <= 20):
            continue
        try:
            last_card = max(last_card, round(float(row.get(FRAME_KEY) or 0), 2))
        except (TypeError, ValueError):
            continue
    after_frames: List[Tuple[float, bytes]] = []
    if last_card > 0:
        after = [item for item in frames if float(item[0]) > last_card + 0.005]
        if len(after) > TABLE_EXPAND_LIMIT:
            step_after = len(after) / float(TABLE_EXPAND_LIMIT)
            after = [after[int(index * step_after)]
                     for index in range(TABLE_EXPAND_LIMIT)]
        if len(after) >= TABLE_MIN_FRAMES:
            # 不在这里直接返回：后面还要把「旧口径」（名次信号 / 片尾探测）挑到的
            # 帧并进来 —— #67 的 TOPIC 累计编号就印在 TOPIC 卡片帧上，只认主榜表
            # 那一段会把这些卡丢掉（累计编号 137/143/241… 全部读不到）。
            logging.debug("榜单：最后一张主榜卡在%.2f，之后%d帧当整页表读",
                          last_card, len(after))
            after_frames = after

    def finish() -> List[Tuple[float, bytes]]:
        for item in after_frames:
            add(item)
        return sorted(chosen, key=lambda pair: float(pair[0]))

    # 1. 主力信号：**主榜**读到过名次 ≥ 21 的行所在帧
    #
    #    用户 2026-12-05（#67 复盘）：以前把「读到 21 名以后」的所有行都当信号 ——
    #    新音源 TOPIC 行的 `本周` 是累计编号（137 / 143 / 241…，也 ≥21），它们的
    #    `_帧` 是 TOPIC 卡片帧，于是把 MMD杯 / 新音源的卡帧当成了整页表帧：表里
    #    名次 1~5 变成了 MMD杯 的卡、137/143… 变成了 TOPIC 卡，真主榜 1~5 被
    #    `absorb()` 的「同号先到先得」挤掉（#67 里整页表第 1 名是 MMD 的「UTA事件簿」，
    #    而主榜第 1 名「花になる」只能靠卡片自己读）。这里只认主榜行。
    def _table_signal_rank(row: dict):
        number = _rank_number(row)
        if number is None:
            return None
        if not _off_table(row):
            return number
        # 新音源 TOPIC 卡上印着「累计编号」（137 / 143 / 241…），也是 ≥21 的数字，
        # 过去它们被当成主榜名次信号，顺手把这些**卡片帧**送进了整页表专读 ——
        # TOPIC 的数字就是靠这一路读回来的。只看角标 TOPIC 且名次 ≥21，MMD杯 卡
        # （段内 1～5）不会混进来。
        if (str(row.get("角标") or "").strip().upper() == TOPIC
                and not str(row.get("小节") or "").strip()):
            return number
        return None

    high = [round(float(row.get(FRAME_KEY) or 0), 2) for row in collected or []
            if (_table_signal_rank(row) or 0) >= 21]
    if high:
        positions = sorted(dict.fromkeys(high))
        # 整页表是一整段**连续**画面（一帧 4 行，100 名约 25~40 帧）。以前只在
        # 每个信号帧 ±2% 取样，中间大半帧没被选中（#67 的 50 帧只覆盖到 42/100 名，
        # 6/11/19/20 名永远补不到）。这里把 [最小帧, 最大帧] 之间每一帧都纳入候选。
        low = max(TABLE_SCAN_START, positions[0])
        top = min(1.0, positions[-1] + 0.02)
        span = [item for item in frames if low <= float(item[0]) <= top]
        if span and not after_frames:
            if len(span) <= TABLE_EXPAND_LIMIT:
                for item in span:
                    add(item)
            else:
                step = len(span) / float(TABLE_EXPAND_LIMIT)
                for index in range(TABLE_EXPAND_LIMIT):
                    add(span[int(index * step)])
        for position in positions:
            add_with_neighbours(position)
        if chosen:
            # 再往后半段均匀补几张：表格可能比信号帧再往前后延伸一段（#65 的
            # 1～20 名表头页、#67 的 97～100 名就是靠这几张补到的）。
            # 只补「表格末尾之后」的帧（片尾停止位/最后一页），别把表格之前的
            # MMD杯 / TOPIC 卡又拉回来（#67 的整页表第 1～5 名就是这么被污染的）。
            tail = [item for item in frames if float(item[0]) > top]
            if len(tail) > TABLE_EXTRA_FRAMES:
                step = len(tail) / float(TABLE_EXTRA_FRAMES)
                tail = [tail[int(index * step)] for index in range(TABLE_EXTRA_FRAMES)]
            for item in tail:
                add(item)
            return finish()

    # 2. 后 25% 里限量 OCR 找 TOP100 横幅
    tail = [item for item in frames if float(item[0]) >= 0.75] or list(frames[-40:])
    if len(tail) > TABLE_PROBES:
        step = len(tail) / float(TABLE_PROBES)
        tail = [tail[int(index * step)] for index in range(TABLE_PROBES)]
    hits = 0
    for item in tail:
        try:
            if _is_table_frame(item[1]):
                add_with_neighbours(float(item[0]))
                hits += 1
        except Exception as error:                 # noqa: BLE001 - 认不出就走兜底
            logging.debug("表格帧判定失败：%s", error)
            break
        if hits >= 3:
            break
    if chosen or after_frames:
        return finish()

    # 3. 兜底：末尾若干帧
    return [item for index, item in enumerate(frames[-TABLE_TAIL_FRAMES:]) if index % 3 == 0]


def _table_pass(cfg: dict, spec: ChartSpec, index: int,
                frames: Sequence[Tuple[float, bytes]],
                collected: Sequence[dict], parallel: int = 1,
                main_limit: int = 0,
                extra_frames: Sequence[Tuple[float, bytes]] = ()) -> Dict[str, dict]:
    """读整页排名表 → `{名次: 行}`。

    这张表是数字与权重的第二个独立来源：主榜 1～100 与 PICKUP（名次 ≤100）都能在
    这里找到，和卡片读到的值互相印证（见 `merge_table()`）。表里没有的段
    （TOPIC、番外）继续用卡片值 + `verify_row()` 的等式校验。
    """
    targets = _table_frames(frames, collected)
    # 逐页版式扫描没读全的那几页（一帧一页），交给 AI 单独再读一次。
    if extra_frames:
        targets = list(targets) + [item for item in extra_frames if item not in targets]
    if not targets:
        return {}
    logging.info("榜单：找到%d帧整页排名表，开始专读", len(targets))
    # 用户 2026-12-05（#67 复盘）：整页表**一帧一请求**。
    # 以前把 4 帧（4 页、约 16 行）塞进一次请求，模型回答的 JSON 被输出上限截断，
    # 每次只回 1～2 行 —— 74 帧只读到 55 行，第 9～18 名永远空着。单帧请求实测
    # 4 行全读对（566/172/16/19 与画面一致），代价是请求数 ×4（并行 6 路仍够快）。
    groups = [[item] for item in targets]
    extra = ""
    prompt = TABLE_PROMPT.format(title=f"{spec.page_prefix} #{index}", label=spec.label,
                                 index=index, extra=extra)
    workers = max(1, int(parallel or 1))

    def work(group: Sequence[Tuple[float, bytes]]) -> List[dict]:
        images = _images_for(group)
        if not images:
            return []
        payload = _ask(cfg, prompt, images)
        if payload is None:
            return []
        return payload["rows"]

    if workers <= 1:
        batches_out = [work(group) for group in groups]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            batches_out = list(pool.map(work, groups))
    table: Dict[str, dict] = {}
    candidates: Dict[str, List[dict]] = {}

    def absorb(rows_in: Sequence[dict]) -> None:
        for row in rows_in or []:
            rank = _rank_number(row)
            if rank is None or rank <= 0:
                continue
            candidates.setdefault(str(int(rank)), []).append(row)

    for rows in batches_out:
        absorb(rows)

    # 同一名次可能被好几帧读到（中间夹着 MMD杯 / TOPIC 卡帧时，模型会把它们的
    # 「MMD杯1位」读成主榜第 1 名）。不能「先到先得」——用卡片行（`collected`）的
    # 曲名给候选打分，选跟主榜这一名最像的那一份（#67 的整页表第 1～5 名曾整段
    # 被 MMD 卡占掉）。
    def _title_of(row: dict) -> str:
        return title_match_key(core_title(str(row.get("曲名") or "")))

    main_titles = [_title_of(row) for row in collected or []
                   if not _off_table(row) and _title_of(row)]

    def rebuild() -> None:
        table.clear()
        for key, rows_in in candidates.items():
            # #67 复盘：MMD杯 的卡片帧偶尔也会被当成整页表读到（卡上印着「MMD杯1位」），
            # 它们的标题一定带「MMD杯」，直接剔除；其余同号候选交给曲名打分。
            rows_in = [row for row in rows_in
                       if "mmd" not in str(row.get("曲名") or "").lower()
                       or "mmd" in str(key)]
            if not rows_in:
                continue
            best = max(rows_in, key=lambda row: (
                max((_title_similarity(_title_of(row), other) for other in main_titles),
                    default=0.0) if _title_of(row) else 0.0,
                _richness(row)))
            table[key] = best

    rebuild()

    # 用户 2026-12-03（#65）：主榜 1～4 名整页表缺失 → 主榜 1 名数字整轮空着。
    # 覆盖不足时再补抽片尾帧读一轮（最多 TABLE_COVER_RETRY_GROUPS 组）。
    if main_limit:
        missing = [number for number in range(1, int(main_limit) + 1)
                   if str(number) not in table]
        if len(missing) > 2:
            logging.info("榜单：整页表缺第%s名，补抽片尾帧再读一轮",
                         "、".join(str(number) for number in missing[:8]))
            group_size = 4
            # 用户 2026-12-05（#67 复盘）：以前只补读 8 张片尾帧（2 组），#67 缺
            # 9～18 名时补读完全没命中。表格是一整段连续画面，按已挑出的表帧均匀
            # 补读（最多 TABLE_COVER_RETRY_GROUPS 组），覆盖缺口所在的那几页。
            retry = targets if targets else [item for item in frames if float(item[0]) >= 0.5]
            step = max(1, len(retry) // (group_size * TABLE_COVER_RETRY_GROUPS))
            retry = [retry[index] for index in range(0, len(retry), step)]
            asked_groups = 0
            for start in range(0, min(len(retry), group_size * TABLE_COVER_RETRY_GROUPS),
                               group_size):
                absorb(work(retry[start:start + group_size]))
                asked_groups += 1
            if asked_groups:
                rebuild()
                logging.info("榜单：补读整页表%d组后读到%d行", asked_groups, len(table))
    rebuild()
    if len(table) < TABLE_MIN_ROWS:
        if table:
            logging.info("榜单：整页表只读到%d行（少于%d行），不作为第二来源", len(table),
                         TABLE_MIN_ROWS)
        return {}
    logging.info("榜单：整页排名表读到%d行（第%s～%s名），数字与权重以它为准",
                 len(table), min(table, key=int), max(table, key=int))
    return table


def _table_row_matches(row: dict, source: dict) -> bool:
    """整页表这一行与卡片行是不是同一首曲子（两边都有曲名时才判断）。

    用户 2026-12-03（#65）：以前 `merge_table()` / `fill_from_table()` **只按名次**
    就把表里的数字盖到行上，表里名次读串一位就会把整列数字搬到别的曲子上
    （#65 的 `自分ルール` 被改成第 61 名、主榜 6/9 拿到番外的数字都有这个因素）。
    """
    mine = str(row.get("曲名") or "").strip()
    theirs = str(source.get("曲名") or "").strip()
    if not mine or not theirs:
        return True                                # 缺一边就没法判断，保持原行为
    return _title_similarity(mine, theirs) >= 0.5


def merge_table(rows: Sequence[dict], table: Dict[str, dict]) -> Dict[str, int]:
    """把整页表里的数字/权重覆盖到卡片行上 → 统计 `{"over": …, "conflict": …}`。

    规则（用户 2026-12-01 定的口径）：

    * 表里有这个名次 → **以表为准**（表是结构化的一整列，还印着补正值）；
    * 卡片与表都通过校验但数字不同 → 仍然以表为准，但记一条日志方便事后核对；
    * 表里没有（TOPIC、番外、名次 >100 的 PICKUP）→ 保留卡片值，交给
      `verify_row()` 的等式校验与 `_reread_failed()` 定点重读。
    """
    if not table:
        return {"over": 0, "conflict": 0}
    over = 0
    conflict = 0
    blocked = 0
    fields = ("得点", "再生", "评论", "收藏", "点赞", "评论权重", "收藏权重", "再生权重")
    for row in rows or []:
        rank = _rank_number(row)
        if rank is None:
            continue
        source = table.get(str(int(rank)))
        if not source:
            continue
        if _off_table(row) and not _table_row_matches(row, source):
            # 番外 / MMD杯 / 新音源 TOPIC 的 `本周` 不是主榜名次（段内编号 / 累计编号），
            # 默认不能按名次搬表里的数字（#67 的 Magnet 就是这样被星間飛行 的第 7 名
            # 数字顶掉的）。**但 MMD 杯的卡本身可能被当整页表帧读到**（段内名次 1..5
            # 与主榜 1..5 同号），标题一致就说明是同一首，允许回填。
            continue
        if not _table_row_matches(row, source):
            empty = not str(row.get("得点") or "").strip()
            if not _off_table(row) and empty and source.get("得点"):
                # 卡片这一行本身没读到数字：整页表的名次是逐页连续印出来的，
                # 比卡片标题的 OCR 可靠，按名次补上，并在备注里留一句待核对。
                for name in fields:
                    value = str(source.get(name) or "").strip()
                    if name in WEIGHT_BOUNDS:
                        value = clean_weight(value, name)
                    if value:
                        row[name] = value
                row["_表名次"] = str(int(rank))
                note = str(row.get("备注") or "").strip()
                row["备注"] = ("%s；数字按整页表第%d名补（曲名差异大，请核对）"
                               % (note, int(rank))) if note else (
                    "数字按整页表第%d名补（曲名差异大，请核对）" % int(rank))
                logging.info("榜单：第%d名的卡片没读到数字，按整页表补（%s / %s）",
                             int(rank), source.get("曲名"), row.get("曲名"))
                over += 1
                continue
            blocked += 1
            logging.info("榜单：整页表第%d名的曲名与这一行差太多（%s / %s），不按名次覆盖",
                         int(rank), source.get("曲名"), row.get("曲名"))
            continue
        changed = False
        clash = False
        for name in fields:
            value = str(source.get(name) or "").strip()
            if name in WEIGHT_BOUNDS:
                value = clean_weight(value, name)
            if not value:
                continue
            old = str(row.get(name) or "").strip()
            if old and old != value:
                clash = True
            row[name] = value
            changed = True
        if changed:
            over += 1
            # 记下「这一行的数字是从整页表第几名抄来的」：收尾去重时优先保留与表一致的
            # 那一行（`_表名次` 以 `_` 开头，不会被当成站上参数写进条目）。
            row["_表名次"] = str(int(rank))
        if clash:
            conflict += 1
    if over:
        logging.info("榜单：%d行的数字按整页排名表重写（其中%d行与卡片读数不同，已按表为准）",
                     over, conflict)
    if blocked:
        logging.info("榜单：%d行的整页表曲名对不上，已跳过（不让表把数字盖到别的曲子上）",
                     blocked)
    return {"over": over, "conflict": conflict}


def _is_extra(row: dict) -> bool:
    """这一行属于番外榜吗。

    用户 2026-12-02（#63）：番外榜的名次也是 1、2、3…，会与主榜名次**撞号**；
    整页排名表只列主榜，按名次回填时必须跳过番外行，否则番外第 1 名会被写成主榜
    第 1 名的数字（`かがみうさぎを作ってみた` 被写成 `a day in the loop.` 的 56262）。
    """
    return str(row.get("小节") or "").strip() == "番外"


def _is_sequence(row: dict) -> bool:
    """OP / ED / HISTORY 行（条目里不写数字）。"""
    return str(row.get("角标") or "").strip().upper() in ("OP", "ED", "HISTORY")


def _off_table(row: dict) -> bool:
    """这一行**不在整页排名表里**吗（番外 / MMD杯 / 新音源 TOPIC / OP·ED·HISTORY）。

    用户 2026-12-05（#67 复盘）：以前只挡了番外（`_is_extra()`）。MMD杯 的卡与
    「新音源」TOPIC 卡的 `本周` 不是主榜名次（MMD 是段内 1..N，新音源是累计编号
    137 / 143 / 241…），与主榜名次撞号时会被整页表的数字或名次搬过去：
    新音源 Magnet 的 `本周` 137 被读成 7、又被表里第 7 名（星間飛行）的数字顶掉。
    这些段只能信卡片读数（外加等式校验），整页表一概不碰。
    """
    if _is_extra(row) or _is_sequence(row):
        return True
    if str(row.get("小节") or "").strip():
        return True
    return str(row.get("角标") or "").strip().upper() == "TOPIC"


NUMBER_FIELDS = ("得点", "再生", "评论", "收藏")


def _numbers_of(row: dict) -> Tuple[str, str, str, str]:
    """一行的 `(得点, 再生, 评论, 收藏)`（都转成字符串，方便当字典键）。"""
    return tuple(str(row.get(name) or "").strip() for name in NUMBER_FIELDS)


def _same_number(left: object, right: object) -> bool:
    """两个格子写的数字是否相同（`1,234` 与 `1234` 也算相同）。"""
    a, b = _number(left), _number(right)
    if a is not None and b is not None:
        return abs(a - b) < 1e-9
    return str(left or "").strip() == str(right or "").strip()


def _numbers_agree(left: dict, right: dict) -> bool:
    """两行的数字是否**不矛盾**（至少两格都读到且相同；读到空的格子不参与比较）。"""
    if not any(_numbers_of(left)):
        return False
    same = 0
    for name in NUMBER_FIELDS:
        a = str(left.get(name) or "").strip()
        b = str(right.get(name) or "").strip()
        if not a or not b:
            continue
        if not _same_number(a, b):
            return False
        same += 1
    return same >= 2


def _cards_by_rank(rows: Optional[Sequence[dict]],
                   include_off_table: bool = False) -> Dict[str, dict]:
    """卡片行按名次索引（番外 / OP / ED / HISTORY 不参与，它们与主榜表不是一回事）。

    `include_off_table` 只给整页表的**裁决**用：TOPIC 行的「本周」是新音源累计编号，
    与主榜名次同号纯属巧合，但 #64 的回放里恰好靠它裁决掉一行噪声；其它用途保持排除。
    """
    cards: Dict[str, dict] = {}
    spare: Dict[str, dict] = {}
    for row in rows or []:
        number = _rank_number(row)
        if number is None:
            continue
        key = str(int(number))
        pool = spare if (_off_table(row) and include_off_table) else cards
        if _off_table(row) and not include_off_table:
            continue
        current = pool.get(key)
        if current is None or _richness(row) > _richness(current):
            pool[key] = row
    for key, row in spare.items():
        # 表外行（TOPIC / 番外 / HISTORY）只在主榜没有同号卡片时参与裁决：
        # 它们的「本周」是新音源累计编号或段内名次，与主榜同号只是巧合。
        cards.setdefault(key, row)
    return cards


def _table_matches_card(number: object, table_row: dict,
                        cards: Dict[str, dict]) -> bool:
    """整页表这一行与卡片读到的那一行数字吻合吗（用来裁决冲突时保留谁）。"""
    card = cards.get(str(number)) if cards else None
    if card is None:
        return False
    return _numbers_agree(card, table_row)


def _drop_monotonic_violations(kept: Dict[int, dict],
                               cards: Dict[str, dict]) -> Dict[int, dict]:
    """整页表里「名次越大得点反而越大」的行按卡片读数裁决 → 修好后的表。

    真实表格的名次与得点是**单调**的（名次越大得点越小），违反处一定至少有一行读错。
    能确定是谁错（一行与卡片吻合、另一行不吻合）就丢掉错的那行；确定不了就两行都留着
    并写日志 —— 宁可留一行可疑数据，也不丢掉可能正确的行。
    """
    for _round in range(3):
        numbers = sorted(kept, key=int)
        victims: set = set()
        for previous, current in zip(numbers, numbers[1:]):
            if previous in victims or current in victims:
                continue
            before = _number(kept[previous].get("得点"))
            after = _number(kept[current].get("得点"))
            if before is None or after is None or after <= before:
                continue
            previous_ok = _table_matches_card(previous, kept[previous], cards)
            current_ok = _table_matches_card(current, kept[current], cards)
            if previous_ok and not current_ok:
                victims.add(current)
            elif current_ok and not previous_ok:
                victims.add(previous)
            else:
                logging.info("榜单：整页表第%d名(得点%g)与第%d名(得点%g)不满足单调递减，"
                             "没有卡片读数可以裁决，两行都保留请核对",
                             previous, before, current, after)
        if not victims:
            break
        for number in victims:
            kept.pop(number, None)
        logging.info("榜单：整页表有%d行违反得点单调递减（与卡片读数不符），已丢弃",
                     len(victims))
    return kept


def sanitize_table(table: Dict[str, dict], rule: str = "",
                   rows: Optional[Sequence[dict]] = None) -> Dict[str, dict]:
    """整页表自检 → 只留下可信的行（用户 2026-12-02 / 2026-12-03）。

    条件，任一不过就丢掉这一行：

    1. **等式可解**：存在合理区间的评论权重能让等式在印刷容差内成立
       （用户 2026-12-03：以前按「印刷权重算等式」，缺权重的行被当成错的，
       4 行本来一字不差的数字就是这样被清掉的）；
    2. **列没串**：`得点` 空却 `再生` 有值 —— 真实表格不可能这样，是整行读错了
       （#64 的 `ieee` 把得点读进了再生列）；
    3. **名次唯一**（同号只留数字最全的那行）；
    4. **数字组唯一**：同一组 `(得点,再生,评论,收藏)` 出现在两个名次上 —— 那是 AI 把一行
       抄了两遍（#63 的 65/82/94 三行共用 `320/209/37/4` 就是这么来的）。调用方给了
       卡片行（`rows`）时，**只保留与卡片读数吻合的那个名次**；没有卡片线索就整组丢。
    5. **单调性**：同一张表里名次越大得点越小；违反处按「与卡片读数吻合的那个」保留。
    """
    if not table:
        return {}
    cards = _cards_by_rank(rows, include_off_table=True)
    ranked: Dict[int, dict] = {}
    for key, row in table.items():
        try:
            number = int(str(key).strip())
        except ValueError:
            continue
        current = ranked.get(number)
        if current is None or _richness(row) > _richness(current):
            ranked[number] = row
    kept: Dict[int, dict] = {}
    by_numbers: Dict[Tuple[str, str, str, str], List[int]] = {}
    for number, row in sorted(ranked.items()):
        score = str(row.get("得点") or "").strip()
        view = str(row.get("再生") or "").strip()
        if not score and view:
            logging.info("榜单：整页表第%d名得点空、再生有值（列串位），已丢弃", number)
            continue
        ok, why = verify_row(row, rule)
        if ok is False:
            logging.info("榜单：整页表第%d名没有通过等式校验，已丢弃（%s）", number, why)
            continue
        kept[number] = row
        numbers = _numbers_of(row)
        if any(numbers):
            by_numbers.setdefault(numbers, []).append(number)
    dropped = 0
    for numbers, ranks in by_numbers.items():
        if len(ranks) < 2:
            continue
        matched = [number for number in ranks
                   if _table_matches_card(number, kept[number], cards)]
        victims = ranks if len(matched) != 1 else [n for n in ranks if n != matched[0]]
        for number in victims:
            if kept.pop(number, None) is not None:
                dropped += 1
        logging.info("榜单：整页表里第%s名共用同一组数字，保留%s（卡片读数吻合）",
                     "/".join(str(n) for n in ranks),
                     str(matched[0]) if len(matched) == 1 else "无（整组丢弃）")
    if dropped:
        logging.info("榜单：整页表里有%d行与他行共用同一组数字，已丢弃", dropped)
    kept = _drop_monotonic_violations(kept, cards)
    return {str(number): row for number, row in kept.items()}


def fill_from_table(rows: Sequence[dict], table: Dict[str, dict],
                    rule: str = "") -> int:
    """按**最终名次**把整页表的数字回填到行上 → 回填了几行。

    用户 2026-12-02：#63 的主榜 3 / 16 / 17 名一张卡都没读到，但整页表里有 ——
    以前的 `merge_table()` 跑在 `align()` 之前，那几行当时还没有名次，于是永远补不上。
    现在在 `align()` 之后、按最终名次再回填一次。
    """
    if not table:
        return 0
    filled = 0
    blocked = 0
    fields = ("得点", "再生", "评论", "收藏", "点赞",
              "评论权重", "收藏权重", "再生权重")
    for row in rows or []:
        number = _rank_number(row)
        if number is None:
            continue
        source = table.get(str(int(number)))
        if not source:
            continue
        if _off_table(row) and not _table_row_matches(row, source):
            continue                                  # 同 `merge_table()`：标题一致才认
        if not _table_row_matches(row, source):
            blocked += 1
            logging.info("榜单：整页表第%d名的曲名与这一行差太多（%s / %s），不回填",
                         int(number), source.get("曲名"), row.get("曲名"))
            continue
        for name in fields:
            value = str(source.get(name) or "").strip()
            if name in WEIGHT_BOUNDS:
                value = clean_weight(value, name)
            if value:
                row[name] = value
        row["_表名次"] = str(int(number))
        filled += 1
    if filled:
        logging.info("榜单：按整页排名表补全%d行的数字（这些卡片本身没读到或读花）", filled)
    if blocked:
        logging.info("榜单：%d行的整页表曲名对不上，未回填（避免把邻行的数字搬过来）", blocked)
    return filled


def _keep_number_owner(members: Sequence[dict], numbers: Tuple[str, ...],
                       table: Optional[Dict[str, dict]]) -> dict:
    """一组共用同一组数字的行里，谁最可能是这组数字的主人。

    优先「与整页表该名次的数字一致」的行（`_表名次` 或表里查得到），
    其次「名次就在自己数字里」的行，最后才按读数完整度猜。
    """
    def score(row: dict) -> Tuple[int, int, int, int, int]:
        number = _rank_number(row)
        table_match = 0
        if table and number is not None:
            source = table.get(str(int(number)))
            if source is not None and _numbers_agree(source, row):
                table_match = 1
        own = 1 if _matches_own_rank_number(row) else 0
        from_table = 1 if str(row.get("_表名次") or "").strip() else 0
        numbers_count, filled = _richness(row)
        return (table_match, own, from_table, numbers_count, filled)

    return max(members, key=score)


def dedupe_numbers(rows: Sequence[dict],
                   table: Optional[Dict[str, dict]] = None) -> int:
    """同一组数字出现在多行 → 只留最可信的那一行，其余清空并写备注 → 清了几行。

    用户 2026-12-02：#63 的 `音源作ってみた`(94) 与 `けんか別れ`(65) 都拿到了 `LOKE`(82)
    的 `320/209/37/4`。「一组数字只能属于一首歌」，多出来的那些一定是错配。

    用户 2026-12-03（#64）：`dedupe_numbers()` 以前在重读/补读**之前**跑，
    重读又把数字写重复了；而且只清不救 —— 现在挪到收尾 `audit_rows()` 里跑，
    有整页表时优先保留与表一致的那一行（见 `_keep_number_owner()`）。
    """
    groups: Dict[Tuple[str, str, str, str], List[dict]] = {}
    for row in rows or []:
        numbers = _numbers_of(row)
        if not any(numbers) or all(value in ("0", "") for value in numbers):
            continue
        groups.setdefault(numbers, []).append(row)
    cleared = 0
    for numbers, members in groups.items():
        if len(members) < 2:
            continue
        keep = _keep_number_owner(members, numbers, table)
        for row in members:
            if row is keep:
                continue
            ranks = "、".join(
                "第%s名" % str(other.get("本周") or "?") for other in members if other is not keep)
            for name in ("得点", "再生", "评论", "收藏", "点赞",
                         "评论权重", "收藏权重", "再生权重"):
                row.pop(name, None)
            note = str(row.get("备注") or "").strip()
            extra = f"数字与他行重复（{ranks}共用同一组数字），已清空，请核对"
            row["备注"] = f"{note}；{extra}" if note else extra
            cleared += 1
    if cleared:
        logging.info("榜单：%d行的数字与其他行重复，已清空并写备注", cleared)
    return cleared


TITLE_NOISE_HINT_RE = re.compile(
    r"【[^】]*】|（[^）]{1,40}(?:UTAU|オリジナル|カバー|歌って|MMD|Vo)[^）]*）"
    r"|(?:PV|ＭＭＤ|MMD|歌ってみた|歌わせてみた|feat\.|\bfull\.?ver\b|アレンジVer)",
    re.I)


def _looks_untranslated(title: object) -> bool:
    """曲名看起来还是「视频标题」而不是站上曲名（#65 复盘用，进报告提示人工核对）。"""
    text = str(title or "").strip()
    if not text:
        return False
    if _title_has_video_noise(text):
        return True
    return False


def _title_has_video_noise(text: str) -> bool:
    if re.search(r"【|】", text):
        return True
    if "（" in text or "(" in text:
        for inside in re.findall(r"[（(]([^（）()]{1,40})[）)]", text):
            if any(word in inside for word in ("UTAU", "オリジナル", "カバー", "歌って",
                                               "MMD", "Vo", "歌姫")):
                return True
    return bool(TITLE_NOISE_HINT_RE.search(text))


def audit_rows(rows: List[dict], table: Optional[Dict[str, dict]] = None,
               rule: str = "", main_limit: int = 0) -> Dict[str, object]:
    """收尾审计全表（用户 2026-12-03 的「一劳永逸的抓手」）→ 明细报告。

    `recognize()` 最后跑一遍，把问题写进「备注」并交给界面页脚。检查项：

    1. **单调性**：主榜 / 番外各段内，得点必须随名次递减
       （TOPIC 行不参与：卡片上的数字常常是「新音源」编号而不是榜单名次）；
    2. **共用数字组**：同一组数字出现在多行 → 只保留与整页表一致的那行，其余清空点名；
    3. **名次**：`角标` 是 TOPIC / PICKUP 却仍没有名次；
    4. **等式无解**：数字齐全但任何合理权重的等式都成立不了；
    5. **翻唱**：标题命中高置信词却没有标「翻唱」。
    """
    report: Dict[str, object] = {"monotonic": [], "shared": [], "rankless": [],
                                 "cover": [], "doubtful": []}

    def add_note(row: dict, text: str) -> None:
        note = str(row.get("备注") or "").strip()
        if text not in note:
            row["备注"] = f"{note}；{text}" if note else text

    # 1. 单调性（主榜 / 番外 / MMD 杯各段；TOPIC 的卡片数字不是名次，不参与）
    for section in (SECTION_MAIN, SECTION_EXTRA, SECTION_MMD):
        sequence = sorted(
            (row for row in rows or []
             if str(row.get("小节") or "").strip() == section
             and not _is_sequence(row)
             and str(row.get("角标") or "").strip().upper() != "TOPIC"
             and _rank_number(row) is not None
             and _number(row.get("得点")) is not None),
            key=lambda row: _rank_number(row) or 0)
        previous = None
        for row in sequence:
            score = _number(row.get("得点")) or 0.0
            if previous is not None:
                before = _number(previous.get("得点")) or 0.0
                if score > before:
                    message = (f"第{int(_rank_number(previous) or 0)}名「{previous.get('曲名')}」"
                               f"得点{before:g} < 第{int(_rank_number(row) or 0)}名"
                               f"「{row.get('曲名')}」得点{score:g}，名次越大得点应越小")
                    report["monotonic"].append(message)
                    add_note(previous, "与下一名的得点顺序相反，请核对")
                    add_note(row, "与上一名的得点顺序相反，请核对")
            previous = row

    # 2. 共用数字组：先记明细，再清掉多出来的行
    groups: Dict[Tuple[str, str, str, str], List[dict]] = {}
    for row in rows or []:
        numbers = _numbers_of(row)
        if any(numbers) and not all(value in ("0", "") for value in numbers):
            groups.setdefault(numbers, []).append(row)
    for numbers, members in groups.items():
        if len(members) < 2:
            continue
        owner = _keep_number_owner(members, numbers, table)
        report["shared"].append("、".join(
            "第%s名「%s」" % (str(row.get("本周") or "?"), str(row.get("曲名") or ""))
            for row in members) + "共用同一组数字（保留「%s」）"
            % str(owner.get("曲名") or owner.get("本周") or ""))
    cleared = dedupe_numbers(rows, table)

    # 2b. 数字不齐（有的格空着）：常见于只读到一个数、另一格被邻行吃掉（#65 主榜 1 名
    #     得点空、再生=54241 这种列串位），只能进报告让人核对，不能硬猜。
    incomplete = []
    for row in rows or []:
        if _is_sequence(row):
            continue
        numbers = _numbers_of(row)
        filled = [value for value in numbers if value]
        if filled and len(filled) < len(numbers):
            incomplete.append("第%s名「%s」数字不齐（%s）" % (
                str(row.get("本周") or "?"), str(row.get("曲名") or ""),
                "、".join("%s=%s" % (name, value or "空") for name, value in
                         zip(("得点", "再生", "评论", "收藏"), numbers))))
    report["incomplete"] = incomplete

    # 3. TOPIC / PICKUP 缺名次
    for row in rows or []:
        if _is_sequence(row) or _is_extra(row):
            continue
        badge = str(row.get("角标") or "").strip().upper()
        if badge in ("PICKUP", "TOPIC") and _rank_number(row) is None:
            report["rankless"].append(f"{badge}「{row.get('曲名')}」没有名次")
            add_note(row, f"{badge} 行没有名次，请核对")

    # 4. 等式无解（硬矛盾）
    for row in rows or []:
        if _is_sequence(row):
            continue
        ok, why = verify_row(row, rule)
        if ok is False:
            report["doubtful"].append({"title": str(row.get("曲名") or row.get("本周") or ""),
                                       "why": str(why or "数字对不上")})
            add_note(row, f"数字对不上（{why}），请核对")

    # 5. 翻唱漏标（标题里明明写着翻唱字样）
    for row in rows or []:
        if _is_sequence(row):
            continue
        if str(row.get("翻唱") or "").strip():
            continue
        titles = " ".join(str(row.get(name) or "") for name in ("raw_title", "曲名")
                          if str(row.get(name) or "").strip())
        if not titles:
            continue
        from utils import chart_nico

        if chart_nico.looks_like_cover({"title": titles}):
            report["cover"].append(str(row.get("曲名") or row.get("本周") or ""))
            add_note(row, "标题里写着翻唱字样但没标「翻唱」，请核对")

    if report["monotonic"] or report["shared"] or report["rankless"] \
            or report["doubtful"] or report["cover"]:
        logging.warning("榜单审计：得点顺序异常%d处、共用数字%d组、缺名次%d行、"
                        "等式无解%d行、疑似翻唱漏标%d行（清空重复数字%d行）",
                        len(report["monotonic"]), len(report["shared"]),
                        len(report["rankless"]), len(report["doubtful"]),
                        len(report["cover"]), cleared)
    else:
        logging.info("榜单审计：得点顺序、数字组、名次、等式、翻唱五类检查全部通过")
    report["cleared"] = cleared
    return report


def _matches_own_rank_number(row: dict) -> bool:
    """这一行的名次是不是就在它自己的数字里（整页表行会带 `_表名次`）。"""
    return str(row.get("_表名次") or "").strip() == str(row.get("本周") or "").strip()


def fix_ranks_by_title(rows: Sequence[dict], table: Dict[str, dict]) -> int:
    """名次读错的行，用**整页表里的曲名**纠正 → 改正了几行。

    用户 2026-12-02：#63 的 `右肩の蝶` 在卡片上被读成第 22 名（真名次 126），
    以前没有任何环节会回头纠正它 —— 名次只在 `align()` 里从播放列表/卡片取一次。
    整页表里「名次 + 曲名」都是印刷体，拿播放列表的曲名去比，比卡片名次可信得多。

    只在**明显更吻合**时才改（新名次匹配度 ≥0.8、且比当前名次高 0.25 以上），
    避免把相邻名次的相似曲名（`炉心融解` 这类同曲多投）互换。
    """
    if not table:
        return 0
    keys = {}
    for number, item in table.items():
        key = title_match_key(core_title(str(item.get("曲名") or "")))
        if key:
            keys[number] = key
    fixed = 0
    for row in rows or []:
        if _off_table(row):
            continue                                  # 非主榜行的名次来自段内编号，不按表纠正
        current = _rank_number(row)
        if current is None:
            continue
        own = title_match_key(core_title(str(row.get("曲名") or "")))
        if not own:
            continue
        from utils import chart_playlist

        now_key = keys.get(str(int(current)))
        now_score = chart_playlist.title_score(own, now_key) if now_key else 0.0
        best, best_score = None, now_score
        for number, key in keys.items():
            if number == str(int(current)):
                continue
            score = chart_playlist.title_score(own, key)
            if score > best_score:
                best, best_score = number, score
        if best is None or best_score < 0.8 or best_score - now_score < 0.25:
            continue
        # 用户 2026-12-03（#65）：`自分ルール` 被从第 10 名改到第 61 名、`鳥の詩` 的
        # TOPIC 179 被表里第 45 名顶掉 —— 都是整页表读串了名次。名次是播放列表给的、
        # 数字是本行的，表行想改这两样就必须**两边都对得上**：
        # * 播放列表已经给了名次（align 写了 id/_序）时，要求表行数字与本行一致才允许改；
        # * 否则（卡片名次）沿用原来的「有数字就必须一致」。
        candidate = table.get(best) or {}
        numbers_known = _number(row.get("得点")) is not None \
            and _number(row.get("再生")) is not None
        aligned = bool(str(row.get("id") or "").strip()) \
            and str(row.get("_序") or "").strip()
        if aligned:
            if not (numbers_known and _numbers_agree(candidate, row)):
                logging.info("榜单：第%s行是播放列表给的名次，整页表第%s行没有数字佐证，不改",
                             current, best)
                continue
        elif numbers_known and not _numbers_agree(candidate, row):
            logging.info("榜单：第%s行按整页表曲名应改为%s，但数字与该表行不符，先不改（%s）",
                         current, best, row.get("曲名"))
            continue
        old = row.get("本周")
        row["本周"] = best
        note = str(row.get("备注") or "").strip()
        extra = f"名次按整页排名表由{old}改为{best}"
        row["备注"] = f"{note}；{extra}" if note else extra
        fixed += 1
    if fixed:
        logging.info("榜单：%d行的名次按整页排名表的曲名纠正过", fixed)
    return fixed


def repair_topic_ranks(rows: Sequence[dict], table: Dict[str, dict]) -> int:
    """新音源（TOPIC）行的 `本周` 是「新音源累计编号」，卡片上常被读成一位数。

    用户 2026-12-05（#67 复盘）：Magnet 的累计编号 137 被读成 7，数字又被同页的
    第 7 名顶掉；整页表里这一行（名次 ≥20 的 TOPIC 卡画面）标题对得上，就把编号
    和数字抄回来。TOPIC 行的编号跟主榜名次不是一个池子，所以只认「名次 ≥20」的
    表行，且必须标题对得上，避免把主榜第 7 名的数字再搬一次。
    """
    if not table:
        return 0
    from utils import chart_playlist

    fields = ("得点", "再生", "评论", "收藏", "点赞", "评论权重", "收藏权重", "再生权重")
    fixed = 0
    for row in rows or []:
        if str(row.get("角标") or "").strip().upper() != TOPIC:
            continue
        number = _rank_number(row)
        if number is not None and number >= 20:
            continue                                  # 编号已经像累计编号，不动
        mine = str(row.get("曲名") or "").strip()
        own = title_match_key(core_title(mine))
        if not own:
            continue
        best, best_score = None, 0.0
        for key in table:
            if int(key) < 20:
                continue                              # TOPIC 编号不和主榜名次共用池子
            source = table[key]
            theirs = str(source.get("曲名") or "").strip()
            if not theirs:
                continue
            score = chart_playlist.title_score(own, title_match_key(core_title(theirs)))
            if score > best_score:
                best, best_score = key, score
        if best is None or best_score < 0.6:
            continue
        source = table[best]
        changed = False
        for name in fields:
            value = str(source.get(name) or "").strip()
            if name in WEIGHT_BOUNDS:
                value = clean_weight(value, name)
            if value:
                row[name] = value
                changed = True
        old = row.get("本周")
        row["本周"] = str(int(best))
        row["_表名次"] = str(int(best))
        note = str(row.get("备注") or "").strip()
        extra = f"新音源编号按整页排名表由{old}改为{best}"
        row["备注"] = f"{note}；{extra}" if note else extra
        fixed += 1
        logging.info("榜单：TOPIC「%s」的新音源编号按整页表由%s改为%s", mine, old, best)
    if fixed:
        logging.info("榜单：%d行的新音源编号按整页排名表补回", fixed)
    return fixed


def _recover_ranks(rows: Sequence[dict], table: Dict[str, dict],
                   threshold: float = 0.5) -> int:
    """缺名次的 PICKUP / TOPIC 行，用**整页表的曲名**反查名次 → 补回几行。

    用户 2026-12-02：#63 的 `アネモネの涙`(25)、`速栖ギル`(164)、`風鳴鈴`(148) 名次整格空着。
    以前 `_borrow_ranks()` 只拿**卡片 OCR 的行**去借名次，卡片标题读花就借不到；
    而整页表里印着「名次 + 曲名」，是更干净的身份证。这里拿条目的曲名去表里找。

    用户 2026-12-03（#64）：阈值从 0.6 放宽到 0.5 —— 表里明明印着 219 / 169，
    清洗后的曲名只差一两个字符就不该放弃；`align()` 之后再跑一次提高召回。
    """
    if not table:
        return 0
    from utils import chart_playlist

    recovered = 0
    for row in rows or []:
        if str(row.get("本周") or "").strip():
            continue
        if str(row.get("角标") or "").strip().upper() not in ("PICKUP", "TOPIC"):
            continue
        title = str(row.get("曲名") or "").strip()
        if not title:
            continue
        key_title = title_match_key(core_title(title))
        best = None
        best_score = 0.0
        for key, item in table.items():
            other = title_match_key(core_title(str(item.get("曲名") or "")))
            if not other:
                continue
            score = chart_playlist.title_score(key_title, other)
            if score > best_score:
                best, best_score = key, score
        if best is None or best_score < threshold:
            continue
        row["本周"] = str(best)
        source = table[best]
        for name in ("得点", "再生", "评论", "收藏", "评论权重"):
            value = str(source.get(name) or "").strip()
            if value:
                row[name] = value
        note = str(row.get("备注") or "").strip()
        extra = "名次按整页排名表补上"
        row["备注"] = f"{note}；{extra}" if note else extra
        recovered += 1
    if recovered:
        logging.info("榜单：按整页排名表的曲名补回%d行的名次（PICKUP/TOPIC）", recovered)
    return recovered


def _strip_weights(row: dict) -> None:
    """U榜条目只写 `|评论权重`（用户 2026-12-02）→ 把另三个权重从行里去掉。

    这三个值在站上是由得点反算出来的，条目里根本不需要填；以前自动填进去，
    反而因为四舍五入跟站上对不上，被用户当成「填的值与视频不符」。

    用户 2026-12-03（#65）：`评论权重` 里出现过 `×0.94`（卡片上的乘号被原样抄下来），
    统一过 `clean_weight()`：能解析就写成两位小数，不像权重就删掉。
    """
    for name in ("再生权重", "收藏权重", "点赞权重"):
        row.pop(name, None)
    if "评论权重" in row:
        value = clean_weight(row.get("评论权重"), "评论权重")
        if value:
            row["评论权重"] = value
        else:
            row.pop("评论权重", None)


def reread_targets(rows: Sequence[dict], rule: str = "") -> List[dict]:
    """哪些行需要定点重读：数字不自洽、或者缺数字但有名次。

    用户 2026-12-01：「不要再给我出现识别错误让我重修」—— 正常期一般只有 0～5 行，
    所以只对这几行花一次 AI 请求是划算的。
    """
    targets: List[dict] = []
    for row in rows or []:
        if not row.get("本周") or str(row.get("角标") or "").upper() in ("OP", "ED"):
            continue
        ok, _why = verify_row(row, rule)
        if ok is False:
            targets.append(row)
    return targets


def _card_frame_for(row: dict, frames: Sequence[Tuple[float, bytes]]
                    ) -> Optional[Tuple[float, bytes]]:
    """这一行在影片里的那一帧：先看 `_帧`，没有再按名次找相邻行，最后全片找。"""
    candidates = _candidate_frames(row, frames, limit=1)
    return candidates[0] if candidates else None


def _candidate_frames(row: dict, frames: Sequence[Tuple[float, bytes]],
                      limit: int = 4) -> List[Tuple[float, bytes]]:
    """这一行可能对应的几帧，按离 `_帧` 记录位置的远近排序。

    用户 2026-12-03（#65）：`twinkle` / `重音テトの凸待ち相談室` 的重读总是读到别的卡
    （1 / 6 / 3 名）然后被身份校验拒绝 —— 只取「最近的一帧」不够，位置记录本身可能偏。
    这里给出附近几帧，调用方逐张校验名次后再写回。
    """
    position = row.get(FRAME_KEY)
    if position in (None, ""):
        return []
    try:
        wanted = float(position)
    except (TypeError, ValueError):
        return []
    ordered = sorted(frames, key=lambda pair: abs(float(pair[0]) - wanted))
    picked: List[Tuple[float, bytes]] = []
    for frame in ordered:
        if abs(float(frame[0]) - wanted) > 3.0:    # 位置是百分比：3% ≈ 45 秒
            break
        picked.append(frame)
        if len(picked) >= max(1, int(limit)):
            break
    return picked


REREAD_PROMPT = """\
这一张是《{title}》（{label}第{index}期）周刊视频里的名次卡片。

请只抄这一张卡片上的数字，**并且保证等式成立**（这是站上的计分规则，
画面上印的补正值必须用它）：
    得点 = 再生 + 评论×评论权重 + 收藏×收藏权重

{expected}

只输出 JSON：
{{"rows": [{{"本周": {rank}, "曲名": "画面上的曲名", "得点": null, "再生": null,
  "评论": null, "收藏": null, "点赞": null, "评论权重": null, "收藏权重": null}}]}}
看不清的格子写 null，绝对不要猜。"""


def _apply_table_fallback(row: dict, source: dict, rule: str) -> bool:
    """重读也失败时，用整页表该名次的行兜底（曲名对得上才用）→ 有没有修好。"""
    if not _table_row_matches(row, source):
        return False
    trial = dict(row)
    for name in ("得点", "再生", "评论", "收藏", "点赞",
                 "评论权重", "收藏权重", "再生权重"):
        value = str(source.get(name) or "").strip()
        if name in WEIGHT_BOUNDS:
            value = clean_weight(value, name)
        if value:
            trial[name] = value
    repair_row(trial, rule)
    if verify_row(trial, rule)[0] is False:
        return False
    for name in ("得点", "再生", "评论", "收藏", "点赞",
                 "评论权重", "收藏权重", "再生权重"):
        if name in trial:
            row[name] = trial[name]
    number = _rank_number(row)
    if number is not None:
        row["_表名次"] = str(int(number))
    return verify_row(row, rule)[0] is True


def _reread_failed(cfg: dict, spec: ChartSpec, index: int, rule: str,
                   rows: Sequence[dict], frames: Sequence[Tuple[float, bytes]],
                   progress=None, table: Optional[Dict[str, dict]] = None
                   ) -> Dict[str, int]:
    """把校验不过的行**逐张卡重读**（本地 OCR 优先，读不全再问一次 AI）。

    这是「一劳永逸」的最后一环：识别 -> 校验 -> 只对失败的那几行定点重读 ->
    仍然失败就留空并写备注（界面上会单独列出来）。最多两轮。

    用户 2026-12-03（#65）：重读只取「离 `_帧` 最近的一帧」，位置记录偏一点就会反复
    读到邻卡（`twinkle` 读到 1/6 名、身份校验一直拒绝）。现在按远近取附近几帧逐张
    校验名次；还不行就用整页表该名次的行兜底（曲名对得上才用）。
    """
    targets = reread_targets(rows, rule)
    if not targets or not frames:
        return {"asked": 0, "fixed": 0, "left": len(targets)}
    logging.info("榜单：%d行数字没通过校验，开始定点重读", len(targets))
    fixed = 0
    asked = 0
    for round_no in (1, 2):
        pending = [row for row in targets if verify_row(row, rule)[0] is False]
        if not pending:
            break
        for row in pending:
            check_cancelled()
            others = [item for item in rows if item is not row]
            candidates = _candidate_frames(row, frames, limit=CARD_PROBE_FRAMES)
            if not candidates:
                continue
            best_crop = None
            rechecked = False
            for frame in candidates:
                crop = chart_ocr.numbers_crop(frame[1], scale=3)
                if best_crop is None:
                    best_crop = crop
                asked += 1
                card = chart_ocr.parse_card(chart_ocr.read_text(crop))
                # 先核对身份证再写回：邻卡直接跳过，不往备注里堆「已忽略」
                if _card_identity_ok(row, card)[0] \
                        and _apply_recheck(row, card, rule, others):
                    rechecked = True
                    break
            if not rechecked and best_crop is not None:
                payload = _ask(cfg, REREAD_PROMPT.format(
                    title=f"{spec.page_prefix} #{index}", label=spec.label, index=index,
                    rank=row.get("本周"),
                    expected=_expected_hint(row, rule)), [_encode(best_crop)])
                for item in (payload or {}).get("rows") or []:
                    if _card_identity_ok(row, item)[0] \
                            and _apply_recheck(row, item, rule, others):
                        rechecked = True
                        break
            if not rechecked and table:
                number = _rank_number(row)
                source = table.get(str(int(number))) if number is not None else None
                if source is not None:
                    _apply_table_fallback(row, source, rule)
            if verify_row(row, rule)[0] is not False:
                fixed += 1
            if progress is not None:
                progress(asked, len(targets))
    left = [row for row in targets if verify_row(row, rule)[0] is False]
    cleared = 0
    for row in left:
        note = str(row.get("备注") or "").strip()
        why = str(verify_row(row, rule)[1] or "数字没通过校验")
        score = _number(row.get("得点"))
        view = _number(row.get("再生"))
        # 用户 2026-12-03（#64）：以前重读两轮对不上就整行清空，日志却写「33/33 通过」——
        # 那是拿清空数据换通过率。现在只有**硬矛盾**（得点 < 再生）才清空，其余保留数字
        # 并在备注里点名，让用户决定。
        if score is not None and view is not None and score < view:
            for name in ("得点", "再生", "评论", "收藏", "点赞",
                         "评论权重", "收藏权重", "再生权重"):
                row.pop(name, None)
            text = f"数字互相矛盾（{why}），已清空，请核对"
            cleared += 1
        else:
            text = f"数字没通过校验（{why}），已保留数字，请核对"
        row["备注"] = f"{note}；{text}" if note else text
    if fixed:
        logging.info("榜单：定点重读修好%d行数字", fixed)
    if left:
        logging.warning("榜单：仍有%d行数字对不上（其中%d行硬矛盾已清空，其余保留待核对）：%s",
                        len(left), cleared,
                        "、".join(str(row.get("曲名") or row.get("本周")) for row in left))
    return {"asked": asked, "fixed": fixed, "left": len(left), "cleared": cleared}


def _encode(data: bytes) -> str:
    try:
        return ai_css.encode_image_bytes(data) or ""
    except Exception:                            # noqa: BLE001
        return ""


DEBUG_ENV = "VOCAWIKI_CHART_DEBUG"
DEBUG_DIR_ENV = "VOCAWIKI_CHART_DEBUG_DIR"


def _debug_dump(spec: ChartSpec, index: int, name: str, payload: object) -> None:
    """`VOCAWIKI_CHART_DEBUG=1` 时把阶段快照写到调试目录（用户 2026-12-03 的 J 项）。

    目录优先用 `VOCAWIKI_CHART_DEBUG_DIR`；否则写当前目录下的
    `output/.chart_cache/debug-<榜单>-<期>/`（不 import config，免得识别模块依赖 UI 配置）。
    写不出去只记 DEBUG 日志，绝不影响识别主流程。
    """
    if str(os.environ.get(DEBUG_ENV) or "").strip().lower() in ("", "0", "false", "no"):
        return
    try:
        base = str(os.environ.get(DEBUG_DIR_ENV) or "").strip()
        if not base:
            base = os.path.join(os.getcwd(), "output", ".chart_cache")
        folder = os.path.join(base, "debug-%s-%s" % (spec.key, index))
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, "%s.json" % str(name))
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, default=str)
    except Exception as error:                   # noqa: BLE001 - 调试落盘不能影响识别
        logging.debug("榜单调试快照写不出去（%s）：%s", name, error)


def _expected_hint(row: dict, rule: str) -> str:
    """给重读提示词的一句「这一行应该满足什么」。"""
    view = _number(row.get("再生"))
    score = _number(row.get("得点"))
    if view is None or score is None:
        return "（这一行现在还缺数字，请把卡片上的都抄下来。）"
    return (f"（卡片上现在读到的是：得点 {score:g}、再生 {view:g}；"
            f"按公式算出来的得点应该是 {expected_score(row, rule) or 0:.0f}，"
            f"两者对不上，请重新看清卡片上的数字。）")


def _title_similarity(left: object, right: object) -> float:
    """两段曲名的相似度（0～1，先各自清洗再比）。"""
    first = title_match_key(core_title(str(left or "")))
    second = title_match_key(core_title(str(right or "")))
    if not first or not second:
        return 0.0
    if first == second:
        return 1.0
    return difflib.SequenceMatcher(None, first, second).ratio()


def _card_identity_ok(row: dict, card: dict) -> Tuple[bool, str]:
    """重读/补读拿到的卡片，是不是**这一行**那张卡（用户 2026-12-03 的根因 3）。

    根因：`_apply_recheck()` 只要求「写回去能过校验」，一帧取错（相邻名次）就把邻行的
    数字搬过来了（#64 的 `追憶`(13)、`Pane dhiria`(18)、`重音テトのヤッターマンのうた`(14)）。
    这里在写回之前核对身份证：名次不同、或曲名差太多，就拒绝。
    """
    number = _rank_number(card)
    mine = _rank_number(row)
    if number is not None and mine is not None and int(number) != int(mine):
        return False, f"重读到的名次{int(number)}与这一行{int(mine)}不同"
    title = str(card.get("曲名") or "").strip()
    current = str(row.get("曲名") or "").strip()
    if title and current and _title_similarity(title, current) < 0.5:
        return False, f"重读到的曲名「{title[:20]}」与这一行「{current[:20]}」差太多"
    return True, ""


def _apply_recheck(row: dict, card: dict, rule: str,
                   others: Optional[Sequence[dict]] = None) -> bool:
    """把重读到的数字写回去（先核对身份、再保证能通过校验）→ 是否改好了。"""
    if not isinstance(card, dict):
        return False
    identity, why = _card_identity_ok(row, card)
    if not identity:
        logging.info("榜单：忽略一次重读结果（%s）", why)
        note = str(row.get("备注") or "").strip()
        row["备注"] = f"{note}；{why}，已忽略这次重读" if note else f"{why}，已忽略这次重读"
        return False
    trial = dict(row)
    for name in ("得点", "再生", "评论", "收藏", "点赞",
                 "评论权重", "收藏权重", "再生权重"):
        value = str(card.get(name) or "").strip()
        if value:
            trial[name] = value
    repair_row(trial, rule)
    if verify_row(trial, rule)[0] is False:
        return False
    numbers = _numbers_of(trial)
    if any(numbers) and others:
        # 写入后若与另一行共用同一组数字（还可能是把邻行数字搬过来了）→ 回滚
        for other in others:
            if other is row:
                continue
            if _numbers_of(other) == numbers and any(_numbers_of(other)):
                logging.info("榜单：忽略一次重读结果（会让「%s」与「%s」共用同一组数字）",
                             row.get("曲名"), other.get("曲名"))
                note = str(row.get("备注") or "").strip()
                extra = "重读结果会与另一行共用数字，已忽略"
                row["备注"] = f"{note}；{extra}" if note else extra
                return False
    for name in ("得点", "再生", "评论", "收藏", "点赞",
                 "评论权重", "收藏权重", "再生权重"):
        if name in trial:
            row[name] = trial[name]
    return verify_row(row, rule)[0] is True



def recognize(frames: Sequence[Tuple[float, bytes]], spec: ChartSpec, index: int,
              batch: int = 4, extra: str = "", progress=None,
              main_limit: int = 0, playlist: Optional[Sequence[dict]] = None,
              duration: float = 0.0, refetch=None, parallel: int = 1,
              rule: str = "", numbers_report: Optional[dict] = None,
              alt_frames: Optional[Sequence[Tuple[float, bytes]]] = None,
              cached_table_scan: Optional[dict] = None,
              save_table_scan=None) -> List[dict]:
    """把抽出来的帧分批发给模型 → 合并后的名次列表（按小节+名次排序）。

    `progress(已做, 总数)` 用来更新界面上的状态文字；某一批失败就跳过那一批
    （只记日志），整体不抛异常 —— 识别不出来的时候用户还能在表格里手填。
    `parallel` 是同时问几批（`chart.ai_parallel`，默认 6）：每批互不依赖，串行跑就是
    「85～157 次 × 2.7 秒」，并行能把这段从 4～7 分钟压到 1～2 分钟。

    用户 2026-11-16 报过的几件事都在这里兜着：

    * **一行都没读到的批次要重试**：旧提示词里「片头片尾不抄」让模型把番外 / PICKUP /
      新音源 的卡片整段跳过了（实测 69 批里 11 批返回空，番外只认到一首）；
    * **角标读不到要单独问一次**：让模型在抄表时顺手判断粉/绿底不可靠，
      对「有超过前 N 名的行、但整批一个角标都没有」的批次再问一句「哪些行是粉/绿底」；
    * **TOPIC 按画面位置认**：周刊视频的段序是 `主榜 10→4 ➡ 情报段 ➡ TOPIC段 ➡ 主榜 3→1`，
      所以「主榜 4 位那一帧」与「主榜 3 位那一帧」之间的行就是 TOPIC（见 `_apply_topic_window`）；
    * **有官方播放列表时以它为准**：`playlist` 传进来就交给 `chart_playlist.align()`
      决定有哪些行、名次多少（画面只贡献数字），没有就沿用原来的合并 + 截断逻辑；
    * **先让本地 OCR 读一遍**（用户 2026-11-17 的建议）：卡片上的名次与
      `TOTAL / VIEW / COMMENT / MYLIST` 都是规整文本，本地引擎零成本就能读全；
      一整个批次的每一帧都被 OCR 读全了就不再调 AI，只有读不全的批次才走模型；
    * **时间轴缺口重采**：读不到卡片的那些帧连成「空档」，交给调用方按 0.2 秒重采
      （`refetch(起, 止)`）再读一遍 —— 卡片是按名次顺序播的，名次缺失就一定在空档里。
    """
    cfg = ai_css.settings()
    if not cfg.get("api_key"):
        raise RuntimeError("未配置ai_api_key（见wiki_credentials.yaml），无法识别榜单画面")
    if not frames:
        return []
    groups = batches(list(frames), batch)
    playlist_items = list(playlist or [])
    collected: List[dict] = []
    empty_batches = 0
    retried_rows = 0
    empty_groups: List[List[Tuple[float, bytes]]] = []
    badge_hits: Dict[str, str] = {}
    badge_asked = 0
    ocr_rows, ocr_covered = _ocr_rows(frames, playlist_items)
    if ocr_rows:
        logging.info("榜单读数：本地OCR先读了%d张卡片（%d帧）", len(ocr_rows), len(ocr_covered))
        collected.extend(ocr_rows)
    covered_groups: set = set()
    pending: List[Tuple[int, List[Tuple[float, bytes]]]] = []
    for number, group in enumerate(groups, start=1):
        if ocr_covered and all(_position_key(position) in ocr_covered for position, _data in group):
            covered_groups.add(number)                 # 这一批 OCR 已经读全，不用再问模型
            continue
        pending.append((number, list(group)))
    if progress:
        progress(len(covered_groups), len(groups))
    workers = max(1, int(parallel or 1))
    results = _run_batches(cfg, spec, index, extra, pending, len(groups), main_limit,
                           workers, progress, covered_groups)
    # 「这一批读到过东西」就把整批的每一帧都算作已看过（用户 2026-11-18 的 #61 实测）：
    # 以前只记每批**第一帧**，`ai_batch=4` 时 621 帧里有 3/4 被当成「没读到」，
    # 空档于是连成 0～98 秒、102～1202 秒这种巨型窗口，重采白烧 10 分钟。
    batch_covered: set = set()
    network_failed_batches = 0
    for number, row_list, badges, was_empty, retried, asked_badge, network_failed in results:
        empty_batches += 1 if was_empty and not network_failed else 0
        network_failed_batches += 1 if network_failed else 0
        retried_rows += retried
        badge_asked += 1 if asked_badge else 0
        badge_hits.update(badges)
        if was_empty and not network_failed:
            empty_groups.append(groups[number - 1])
        if not row_list:
            continue                                   # 重试后仍然 0 行 → 真·空档
        for row in row_list:
            # 这一批第一帧的位置（存成字符串：0.0 在 merge() 里会被当成「空值」）
            row.setdefault(FRAME_KEY, "%.3f" % float(groups[number - 1][0][0]))
        for position, _data in groups[number - 1]:
            batch_covered.add(_position_key(position))
        collected.extend(row_list)
    if progress and not pending:
        progress(len(groups), len(groups))
    if covered_groups:
        logging.info("榜单读数：%d/%d批由本地OCR直接读全，没调AI", len(covered_groups), len(groups))
        for number in covered_groups:
            for position, _data in groups[number - 1]:
                batch_covered.add(_position_key(position))
    if empty_batches:
        logging.info("榜单画面自查：%d/%d批第一次没读到数据，重试后补回%d行",
                     empty_batches, len(groups), retried_rows)
    if network_failed_batches:
        logging.warning("榜单识别：%d/%d批网络失败（与「画面里没卡片」分开计数，已串行重试）",
                        network_failed_batches, len(groups))
    if badge_asked:
        logging.info("角标自查：为%d批补问了底色，确认%d行的角标", badge_asked, len(badge_hits))
    if refetch is not None:
        resampled, resample_stat = _resample_gaps(cfg, spec, index, frames, collected,
                                                  refetch, playlist_items, batch, duration,
                                                  covered=batch_covered)
        if resampled:
            collected.extend(resampled)
        if resample_stat["windows"]:
            logging.info("榜单补采：重采了%d个时间空档（%.0f～%.0f秒），补回%d行",
                         resample_stat["windows"], resample_stat["seconds"],
                         resample_stat["first"], len(resampled))
    # 卡片版式补读（用户 2026-12-06）：1～20 名的卡片 AI 偶尔整批读空（`{"rows": []}`），
    # 用固定版式扫右侧数值列把数字读回来；身份靠底部条印的 sm 编号对播放列表，不依赖
    # 读不稳的艺术字名次。只在「播放列表里有卡还没读到数字」时才启动，避免日常白扫。
    layout_rows = _fill_missing_by_layout(collected, frames, alt_frames or (), playlist_items)
    merged = merge(_apply_badges(collected, badge_hits))
    if layout_rows:
        _apply_layout_rows(merged, layout_rows)
    # 先按画面位置认 TOPIC，再丢「新音源 / History」：模型常把 TOPIC 段的卡片标成「新音源」，
    # 先丢的话它们就再也进不来了（用户 2026-11-16：「TOPIC 这几首都要加进条目里」）。
    merged, topic_count = _apply_topic_window(merged)
    if topic_count:
        logging.info("榜单：按画面位置认出%d首TOPIC曲", topic_count)
    # 丢行之前先把「末尾整页排名表」里读到的名次借给还缺名次的同曲行（用户 2026-11-19）：
    # PICKUP / TOPIC 曲的名次本来就在那 89 行里，先丢就再也找不回来了。
    _borrow_ranks(merged, main_limit, playlist_items)
    # 第二处独立印刷：影片末尾的整页排名表。用户 2026-12-01 的要求是「不要再让我重修」，
    # 所以数字与权重先按这张表重写（表是结构化的一整列，还印着补正值），
    # 表里没有的段（TOPIC / 番外 / 名次 >100 的 PICKUP）继续用卡片值 + 等式校验。
    if cached_table_scan:
        scanned, unread = dict(cached_table_scan), []
        logging.info("整页表：用上次的逐页扫描结果（%d行），这次不重复OCR", len(scanned))
    else:
        scanned, unread = _scan_table_pages(frames)
        if save_table_scan is not None:
            save_table_scan(scanned)
    # 用户 2026-12-06（第二件事）：B 站转载的帧当第二视频源，整页表没读全的页再补一遍。
    if alt_frames and unread:
        # 表格页每页会连续出现好几帧，第二源隔一帧取一张足够，省一半 OCR 时间。
        alt_scanned, alt_unread = _scan_table_pages(list(alt_frames)[::2])
        if alt_scanned:
            filled_alt = _merge_scanned_table(scanned, alt_scanned)
            if filled_alt:
                logging.info("整页表：B站转载的帧补了%d处数字", filled_alt)
        unread = list(unread) + list(alt_unread)
    table = _table_pass(cfg, spec, index, frames, merged, workers, main_limit,
                        extra_frames=unread)
    # 用户 2026-12-05（#67 复盘）：AI 的整页表读不全（4 帧一个请求，一页只回 1～2 行），
    # 再按固定版式逐页扫一遍：每帧先花 2ms 判断是不是表格页，是就读出 4 行、按等式校验、
    # 多帧投票。没读全的那几页刚才已经交给 AI 补读；这里把扫描结果并进去，AI 已有的不覆盖。
    if scanned:
        _merge_scanned_table(table, scanned)
    # 用户 2026-12-03：结构校验要拿卡片读数做裁决（单调性冲突 / 数字组重复保留谁），
    # 所以把当前的卡片行一起传进去。
    table = sanitize_table(table, rule, rows=merged)
    merge_table(merged, table)
    _recover_ranks(merged, table)
    _debug_dump(spec, index, "01-合并整页表后", merged)
    merged = drop_non_chart(merged, keep_candidates=not playlist_items)
    if playlist_items:
        from utils import chart_playlist

        merged, _stat = chart_playlist.align(merged, playlist_items, main_limit)
    else:
        merged, dropped = trim_main(merged, main_limit)
        if dropped:
            logging.info("榜单：已忽略主榜第%d名之后的%d首（只收录前%d名 + PICKUP/TOPIC）",
                         main_limit + 1, dropped, main_limit)
    # 用户 2026-12-02：`merge_table()` 跑在 `align()` 之前，那时行还没有名次，
    # 所以「卡片没读到、整页表里有」的那几行永远补不上。`align()` 之后按最终名次再补一次。
    fix_ranks_by_title(merged, table)
    fill_from_table(merged, table, rule)
    # 用户 2026-12-05（#67 复盘）：新音源的 `本周` 是累计编号，卡片上常读成个位数
    # （Magnet 137 读成 7），整页表里那张 TOPIC 卡画面上有正确编号和数字，补回来。
    repair_topic_ranks(merged, table)
    # 用户 2026-12-03（根因 5 的另一半）：`_recover_ranks()` 在 `align()` 之前跑时，
    # TOPIC 曲名常常还没洗干净；align() 之后再跑一次把 219 / 169 这种名次补回来。
    _recover_ranks(merged, table)
    _debug_dump(spec, index, "02-对齐播放列表后", merged)
    merged, _folded = dedupe_rows(merged)
    # 等式校验 + 定点重读（用户 2026-12-01 的「一劳永逸」）：每行都要满足站上的计分公式，
    # 不满足的行只重读它自己那一张卡（本地 OCR 优先，读不全再问一次 AI），
    # 仍然不满足就留着数字并在备注里点名（用户 2026-12-03：不再用清空数据换通过率）。
    # 主榜 / PICKUP / TOPIC / 番外 都走这一条。
    repair = repair_numbers(merged, rule)
    reread = _reread_failed(cfg, spec, index, rule, merged, frames, table=table)
    # 用户 2026-12-03（#64）：12 行把示例里的 `评论权重 0.94` 抄了下来。数字本身是对的，
    # 所以这里按公式反解区间统一纠正 / 补齐权重（印刷值落在区间内就保留）。
    weights = apply_weights(merged, rule)
    checked = len([row for row in merged if verify_row(row, rule)[0] is not None])
    passed = len([row for row in merged if verify_row(row, rule)[0] is True])
    if checked:
        logging.info("榜单：数字校验%d/%d行通过（重读修好%d行，剩%d行待核对）",
                     passed, checked, reread.get("fixed", 0), reread.get("left", 0))
    _debug_dump(spec, index, "03-定点重读后", merged)
    groups_for_backfill = list(empty_groups)
    # 末尾整页排名表：PICKUP / TOPIC 曲的名次与数字只在这张表里（用户 2026-11-19 的 #61：
    # 242 / 247 / 142 三首名次没读到、247 与 142 连数字都没有）。把这些行交给 `_backfill`
    # 再问一次，并把影片最后几帧（整页表所在的那几页）一起给它。
    # 用户 2026-12-01：不只缺名次，**缺任何一个数字**（主榜 2/3/4…、番外的 1/3/4/5）也要补。
    pending_ranks = [row for row in merged if _needs_rank(row) or _needs_numbers(row)]
    if pending_ranks and frames:
        tail_groups = [[frames[-1]]]
        if len(frames) > 1:
            tail_groups.insert(0, [frames[-2]])
        groups_for_backfill = tail_groups + groups_for_backfill
    if groups_for_backfill:
        merged, backfill = _backfill(cfg, spec, index, groups_for_backfill, merged,
                                     playlist_items)
        if backfill["rows"] or backfill["added"]:
            logging.info("榜单补读：为%d首曲子补问了%d批，补回%d首的数字、新增%d首",
                         backfill["wanted"], backfill["asked"], backfill["rows"],
                         backfill["added"])
    # 补读可能又带进新的（重复）数字 → 收尾再纠一次权重
    apply_weights(merged, rule)
    merged = sort_rows(merged)
    for row in merged:
        row.pop(FRAME_KEY, None)
        _strip_weights(row)
    # 收尾审计（用户 2026-12-03）：单调性 / 共用数字组 / 缺名次 / 无解 / 翻唱漏标，
    # 问题写进备注并进报告。`dedupe_numbers()` 挪到这里跑，不再在中途清数据。
    audit = audit_rows(merged, table, rule, main_limit)
    _warn_rank_collisions(merged)
    numbered = len([row for row in merged
                    if not _is_sequence(row) and any(_numbers_of(row))])
    consistent = len([row for row in merged if verify_row(row, rule)[0] is True])
    doubtful = list(audit["doubtful"])
    if numbers_report is not None:
        numbers_report.update({
            "numbered": numbered,
            "consistent": consistent,
            "doubtful": doubtful,
            "cleared": int(audit.get("cleared") or 0),
            "audit": {"monotonic": list(audit["monotonic"]),
                      "shared": list(audit["shared"]),
                      "rankless": list(audit["rankless"]),
                      "cover": list(audit["cover"])},
            "checked": checked,
            "passed": consistent,
            "repaired": len(repair.get("fixed") or []),
            "weights": len(weights.get("fixed") or []),
            "weights_fixed": list(weights.get("fixed") or []),
            "titles_untranslated": [
                str(row.get("曲名") or "") for row in merged
                if _looks_untranslated(row.get("曲名"))
            ],
            "reread": int(reread.get("fixed") or 0),
            "reread_cleared": int(reread.get("cleared") or 0),
            "left": [entry["title"] for entry in doubtful],
        })
    if numbered:
        logging.info("榜单：有数字%d行 / 自洽%d行 / 存疑%d行（本轮清空%d行，纠正权重%d行）",
                     numbered, consistent, len(doubtful),
                     int(audit.get("cleared") or 0) + int(reread.get("cleared") or 0),
                     len(weights.get("fixed") or []))
    _debug_dump(spec, index, "04-收尾", {"rows": merged, "report": numbers_report or {}})
    if not merged:
        logging.warning("榜单识别没读到任何一行（%d批全部失败或画面里没有数据）", len(groups))
    else:
        for section, lacking in missing_ranks(merged, limit=main_limit).items():
            logging.warning("%s缺第%s名（可点「添加行」补）",
                            NAME_OF_SECTION.get(section, section or "主榜"),
                            "、".join(str(rank) for rank in lacking))
    return merged


def skeleton_rows(items: Sequence[dict], main_limit: int = 0) -> List[dict]:
    """只按官方播放列表摆好行（没有画面数字）→ 识别整段失败时的兜底。

    用户 2026-11-18：第 61 期在 `align()` 里抛 `ValueError`，整轮结果全丢、界面只弹
    「预期外的错误」。既然播放列表已经给了「有哪些曲子 / 名次 / 稿件编号」，
    就先把这些摆进表格（得点/再生等留空），让人能在「榜单」页手填，而不是白等十几分钟。
    """
    from utils import chart_playlist

    rows: List[dict] = []
    history_seen = 0
    for index, item in enumerate(items or []):
        if not chart_playlist.wanted(item, main_limit):
            continue
        row: dict = {"_序": str(index),
                     "曲名": item.get("title") or item.get("raw_title") or "",
                     "id": str(item.get("video_id") or ""),
                     "raw_title": item.get("raw_title") or ""}
        number = chart_playlist.rank_number(item.get("rank"))
        if number is not None:
            row["本周"] = str(number)
        elif item.get("rank"):
            row["本周"] = str(item["rank"])            # OP / ED 这类非数字名次
        elif item.get("badge") == chart_playlist.HISTORY:
            history_seen += 1                          # 只写「ヒストリー」时按顺序补号
            row["本周"] = str(history_seen)
        if item.get("section") in (chart_playlist.EXTRA, chart_playlist.MMD):
            row["小节"] = item["section"]
        if item.get("badge"):
            row["角标"] = str(item["badge"])
        elif item.get("candidate") == chart_playlist.TOPIC:
            row["角标"] = chart_playlist.TOPIC
            row["备注"] = UNREAD_RANK_NOTE
        if item.get("vocalist"):
            row["歌姬"] = item["vocalist"]
        rows.append(row)
    return sort_rows(rows)


# 网络熔断（用户 2026-12-03 的附带问题）：失败率 >40% 时暂停再串行重试；
# 批次太少的场景（单测 / 截图兜底）不暂停，免得等一分钟。
NETWORK_COOLDOWN = 60.0
NETWORK_FAIL_RATE = 0.4
NETWORK_COOLDOWN_MIN_BATCHES = 5


def _run_batches(cfg: dict, spec: ChartSpec, index: int, extra: str,
                 pending: Sequence[Tuple[int, List[Tuple[float, bytes]]]],
                 total_groups: int, main_limit: int, workers: int,
                 progress=None, covered_groups: Optional[set] = None
                 ) -> List[Tuple[int, List[dict], Dict[str, str], bool, int, bool, bool]]:
    """把待识别的批次跑完（`workers > 1` 时并行）→ 按批序号排好的结果。

    每批都是互不依赖的「几张图 + 一句提示词」，串行跑就是「85～157 次 × 2.7 秒」
    （用户 2026-11-18 问「为什么这么久」查出来的主因之一）。这里用线程池并发，
    进度用锁包住，保证百分比只往上走。

    **网络失败 ≠ 画面里没有卡片**（用户 2026-12-03 的附带问题）：#64 那轮
    11:08–11:12 的 ProxyError / SSL UNEXPECTED_EOF 让 94 批里很多批直接「读到0行」，
    失败的批次没有回收重试，那几批的卡片永久缺失。现在：

    * 每批回来带一个 `网络失败` 标记，日志分开写「网络失败」与「画面里没有可抄的卡片」；
    * 一轮结束后**只把网络失败的批次串行再问一遍**（并发降级）；
    * 一整轮失败率 >40% 时先暂停 `NETWORK_COOLDOWN` 秒（代理抖动是成片的）。

    返回值每项：`(批序号, 行列表, 角标表, 是否第一次读空, 重试补回几行, 是否补问了底色,
    是否网络失败)`。
    """
    if not pending:
        return []
    counter = [len(covered_groups or ())]
    lock = threading.Lock()
    badge_state = {"asked": 0, "hits": 0, "lock": lock}

    def tick() -> None:
        if progress is None:
            return
        with lock:
            progress(counter[0], total_groups)

    def work(item: Tuple[int, List[Tuple[float, bytes]]], tick_progress: bool = True):
        number, group = item
        check_cancelled()
        try:
            rows, badges, empty, retried, asked, network_failed = _recognize_group(
                cfg, spec, index, extra, group, main_limit, badge_state)
            if network_failed:
                logging.warning("榜单识别第%d/%d批：网络失败（不是画面里没有卡片），稍后重试",
                                number, total_groups)
            elif empty:
                logging.info("榜单识别第%d/%d批：画面里没有可抄的卡片", number, total_groups)
            else:
                logging.info("榜单识别第%d/%d批：读到%d行", number, total_groups, len(rows))
            return number, rows, badges, empty, retried, asked, network_failed
        finally:
            if tick_progress:
                with lock:
                    counter[0] += 1
                tick()

    if workers <= 1:
        results = [work(item) for item in pending]
    else:
        logging.info("榜单识别：%d批待识别，%d路并行", len(pending), workers)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(work, pending))
        results.sort(key=lambda entry: entry[0])
    failed = {entry[0] for entry in results if entry[6]}
    retry_items = [item for item in pending if item[0] in failed]
    if retry_items:
        rate = len(retry_items) / float(max(1, len(pending)))
        if rate > NETWORK_FAIL_RATE and len(pending) >= NETWORK_COOLDOWN_MIN_BATCHES:
            logging.warning("榜单识别：本轮%d/%d批网络失败（%.0f%%），"
                            "暂停%.0f秒后串行重试",
                            len(retry_items), len(pending), rate * 100, NETWORK_COOLDOWN)
            time.sleep(NETWORK_COOLDOWN)
        else:
            logging.warning("榜单识别：%d/%d批网络失败，并发降级为串行重试一轮",
                            len(retry_items), len(pending))
        by_number = {entry[0]: entry for entry in results}
        for item in retry_items:
            check_cancelled()
            by_number[item[0]] = work(item, tick_progress=False)
        results = [by_number[number] for number in sorted(by_number)]
        recovered = sum(1 for entry in results if entry[0] in failed and not entry[6])
        if recovered:
            logging.info("榜单识别：网络失败批次重试后补回%d批", recovered)
    return results


def _recognize_group(cfg: dict, spec: ChartSpec, index: int, extra: str,
                     group: Sequence[Tuple[float, bytes]], main_limit: int,
                     badge_state: Optional[dict] = None
                     ) -> Tuple[List[dict], Dict[str, str], bool, int, bool, bool]:
    """问一批图 → `(行, 角标, 是否读空, 重试补回几行, 是否补问了底色, 是否网络失败)`。

    「第一次读空就换宽松提示词再问一次」「角标一个都没有就补问底色」这两条兜底
    以前写在 `recognize()` 的循环里，搬进来之后串行与并行走的是同一套逻辑。
    """
    images = _images_for(group)
    if not images:
        return [], {}, False, 0, False, False
    prompt = build_prompt(spec, index, len(group), group[0][0], group[-1][0], extra)
    meta: Dict[str, object] = {}
    payload = _ask(cfg, prompt, images, meta)
    network_failed = bool(meta.get("error"))
    rows: List[dict] = []
    badges: Dict[str, str] = {}
    if payload is not None:
        rows = _apply_batch_section(payload["rows"], payload["section"])
        badges.update(payload["badges"])
    empty = not rows
    retried = 0
    if empty:
        # 一行都没抄到：可能是被「片头片尾不抄」误伤了，宽松地再问一次
        retry_meta: Dict[str, object] = {}
        payload = _ask(cfg, build_retry_prompt(spec, index, extra), images, retry_meta)
        if payload is not None:
            rows = _apply_batch_section(payload["rows"], payload["section"])
            badges.update(payload["badges"])
            retried = len(rows)
        if not rows and retry_meta.get("error"):
            network_failed = True
    if rows:
        network_failed = False                     # 读到了就不算网络失败
    asked_badge = False
    if main_limit and _needs_badge_pass(rows, main_limit) and _badge_allowed(badge_state):
        asked_badge = True
        payload = _ask(cfg, build_badge_prompt(spec, index), images)
        hits = bool(payload is not None and payload["badges"])
        if hits:
            badges.update(payload["badges"])
        _badge_record(badge_state, hits)
    return rows, badges, empty, retried, asked_badge, network_failed


def _badge_allowed(state: Optional[dict]) -> bool:
    """还该不该为这一批补问底色（总共 `BADGE_RETRY_BUDGET` 次；连着白问就提前收手）。"""
    if not state:
        return True
    with state["lock"]:
        asked, hits = state["asked"], state["hits"]
    if asked >= BADGE_RETRY_BUDGET:
        return False
    return not (hits == 0 and asked >= BADGE_GIVE_UP_AFTER)


def _badge_record(state: Optional[dict], hits: bool) -> None:
    if not state:
        return
    with state["lock"]:
        state["asked"] += 1
        state["hits"] += 1 if hits else 0


# 行里临时记的「出现在第几帧」（只在识别内部用，返回前删掉，免得流进 wikitext）
FRAME_KEY = "_帧"
# 本地 OCR 的预算：一张卡片 ~2 秒，一期 600 帧全读要 20 分钟（比 AI 还慢），
# 所以只均匀挑这么多帧、最多占这么多秒；剩下的交给并行的 AI。
# 本地 OCR 的预算：一张卡片实测 ~2.2 秒（引擎本身慢，裁小图也一样），
# 一期 520 帧里大约有 44 张卡；铺 100 帧能让每张卡平均被读到 2 次以上（多帧投票才有料）。
OCR_FRAME_BUDGET = 100
OCR_DEADLINE = 240.0
# 本地 OCR 必须串行（引擎不是线程安全的：两线程并行时实测 30 帧里 29 帧报错，
# 那正是「很多卡片根本没读到」的真凶）。单线程不损失什么 —— 读图本来就是 CPU 密集。
OCR_WORKERS = 1
# 同一张卡要看几帧才投票（用户 2026-12-02：单帧必然漏格/读花，实测连抽 3～5 帧取多数
# 就能拼出与站上一字不差的数字）。这个上限控制额外成本：每张卡最多读这么多帧。
CARD_VOTES = 3
# 定点重读时最多试几帧：位置记录偏一点时按远近再试前后几帧（用户 2026-12-03 的 #65）
CARD_PROBE_FRAMES = 3
# 判「这一帧是不是卡片」用的小裁片（右列标签区），一次约 0.1～0.2 秒，
# 比整帧 2 秒便宜一个数量级 —— 用它把 OCR 预算集中在真卡片上。
CARD_PROBE_BOX = (0.62, 0.05, 1.0, 0.75)
# TOPIC 段的段序：主榜 10→4、情报段、TOPIC 段、主榜 3→1（用户 2026-11-16 给的）
TOPIC_WINDOW = (4, 3)
# 补读最多再问几批（本期实测空 22 批；补齐就提前结束）
BACKFILL_BUDGET = 24
# 补读只并这些「数字 + 上周 + 角标」，名次 / id / 曲名一律不动
BACKFILL_FIELDS = ("得点", "再生", "评论", "收藏", "点赞", "上周", "角标")
# 补读点名列表的长度上限（以前写死 8，候选排在主榜行后面就一直轮不到）
# 用户 2026-12-01：主榜之外还有 PICKUP / TOPIC / 番外 也会缺数字，所以放宽到 24。
BACKFILL_TITLES = 24
# 时间轴缺口重采：最短多久算「空档」、单个窗口多长封顶、最多重采几个窗口
GAP_SECONDS = 4.0
GAP_MAX_SECONDS = 60.0
RESAMPLE_BUDGET = 6
# 重采的总预算（视频秒数 / OCR 秒数），以及「连续几次请求失败就不干了」
# 用户 2026-11-18 的 #61：5 个窗口各 60 秒 OCR = 300 秒，代理抖动又让每条请求等到超时。
RESAMPLE_TOTAL_SECONDS = 180.0
RESAMPLE_OCR_DEADLINE = 45.0
RESAMPLE_OCR_FRAMES = 16
RESAMPLE_MAX_FAILURES = 3
# JPEG 文件头：只有真图片才送给 OCR（测试里的假字节直接跳过）
JPEG_MAGIC = b"\xff\xd8"
# 候选曲名次读不到时写进「备注」的那句（补到名次后要抹掉）
UNREAD_RANK_NOTE = "TOPIC名次没读到"


def _position_key(position: object) -> int:
    """帧位置的比较键（浮点别直接用 ==）。"""
    try:
        return int(round(float(position) * 10000))
    except (TypeError, ValueError):
        return -1


def _looks_like_image(data: object) -> bool:
    return isinstance(data, (bytes, bytearray)) and bytes(data[:2]) == JPEG_MAGIC


def _items_by_rank(items: Sequence[dict]) -> Dict[Tuple[str, int], dict]:
    """播放列表 → `{(小节, 名次): 条目}`（OCR 靠名次就能找到曲名）。

    用户 2026-12-03（#65）：以前一看到「同一个数字在主榜和番外各出现一次」就把两个
    名次都从表里删掉，于是番外 1～11 名永远借不到名次；现在**按段各自保留**，
    由调用方（`_ocr_item_for()`）先确认段、再按 `(段, 名次)` 查。
    """
    table: Dict[Tuple[str, int], dict] = {}
    for item in items or []:
        rank = item.get("rank")
        if not rank:
            continue
        try:
            number = int(rank)
        except (TypeError, ValueError):
            continue
        key = (str(item.get("section") or "").strip(), number)
        table.setdefault(key, item)
    return table


def _ambiguous_ranks(items: Sequence[dict]) -> set:
    """主榜与番外同时存在的名次（番外 1～11 与主榜 1～11 撞号）。

    卡片小字没读到段信息时，这些名次**不能猜**是主榜还是番外（#65 主榜 6/9 拿到
    番外 6/9 的数字就是这么来的）；这种卡片在 OCR 阶段先不用，交给 AI 批次与
    `assign()` 的标题匹配处理。
    """
    main: set = set()
    extra: set = set()
    for item in items or []:
        try:
            number = int(item.get("rank"))
        except (TypeError, ValueError):
            continue
        section = str(item.get("section") or "").strip()
        if section in (SECTION_EXTRA, SECTION_MMD):
            # 用户 2026-12-04（#66）：MMD 杯的 1..N 也会和主榜撞号，一律不能猜
            extra.add(number)
        elif not str(item.get("badge") or "").strip() and item.get("candidate") != TOPIC:
            main.add(number)
    return main & extra


def _card_label(lines: Sequence[str]) -> Dict[str, object]:
    """卡片 OCR 文本行里那行小字 → `{"section"/"badge"/"rank"}`（读不到就是 `{}`）。

    只认**带段信息**的结果：`番外ランキング3位` / `ピックアップ曲` / `T O P I C` /
    `ヒストリー2位` / `オープニング曲` / `エンディング曲`。单纯一个「3 位」不算 ——
    那种行只会让人以为它属于主榜。
    """
    from utils import chart_playlist

    for line in lines or []:
        info = chart_playlist.label_of(line)
        if info.get("section") or info.get("badge") or info.get("candidate"):
            return info
    return {}


def _ocr_item_for(row: dict, card: dict, names: Sequence[str], items: Sequence[dict],
                  by_rank: Dict[Tuple[str, int], dict], candidates: Sequence[dict]
                  ) -> Optional[dict]:
    """OCR 读到的卡片 → 播放列表里的那一条（段信息以播放列表为准，小字只当线索）。

    用户 2026-11-19：番外榜少了 1～10 名。原因是以前只按**名次**去配对（主榜优先），
    画面上的「番外第 2 名」被当成主榜第 2 名；卡片上那行 `番外ランキング2位` 又常常读不到。
    现在顺序是：

    1. **曲名 ↔ 播放列表**（播放列表里写着番外 12 首 / PICKUP / 新音源候选，而且顺序就是
       画面顺序）：配上就以条目为准，小字读不到也没关系；
    2. **小字**：`番外ランキングN位` → 番外 N 位；`ヒストリー`/`ピックアップ`/`T O P I C` → 对应段；
    3. 前两条都不成立时才退回「按名次配」（主榜优先），和以前一样。
    """
    from utils import chart_playlist

    info = _card_label(names)
    section = str(info.get("section") or "").strip()
    badge = str(info.get("badge") or "").strip()
    candidate = str(info.get("candidate") or "").strip()
    number = int(card["本周"])
    if section == SECTION_EXTRA:
        # 小字写明是番外：只在番外条目里按名次 / 曲名找，**绝不退回主榜**
        # （用户 2026-12-03 的 #65：番外 2/3 的数字整体错一位、主榜 6/9 拿到番外数字）
        extra = [item for item in items or [] if item.get("section") == SECTION_EXTRA]
        return by_rank.get((SECTION_EXTRA, number)) \
            or chart_playlist.match_item(list(names), extra)
    if section == SECTION_MMD:
        # 用户 2026-12-04（#66）：MMD 杯的卡只在 MMD 条目里找（同样绝不退回主榜）
        mmd = [item for item in items or [] if item.get("section") == SECTION_MMD]
        return by_rank.get((SECTION_MMD, number)) \
            or chart_playlist.match_item(list(names), mmd)
    if badge:
        # 角标只说明是哪一段（PICKUP / HISTORY / OP / ED）：段内还要按曲名找，
        # 不能「遇到第一条同角标的就返回」（以前 PICKUP 5 张卡永远配到第 1 条）。
        same_badge = [item for item in items or []
                      if str(item.get("badge") or "").strip() == badge]
        return chart_playlist.match_item(list(names), same_badge)
    if candidate == TOPIC:
        # 「新音源」段 = 影片里的 TOPIC 段（用户 2026-11-17 确认）
        return chart_playlist.match_item(list(names), candidates or [])
    item = chart_playlist.match_item(list(names), candidates or [])
    if item is not None:
        return item
    if section in ("", SECTION_MAIN):
        if number in _ambiguous_ranks(items):
            # 番外与主榜都有这个名次、小字又没读到 → 不猜，交给 AI 批次/assign 的标题匹配
            return None
        return by_rank.get((SECTION_MAIN, number))
    return None


def _ocr_rows(frames: Sequence[Tuple[float, bytes]], items: Sequence[dict],
              budget: int = 0, deadline: float = 0.0, workers: int = 0
              ) -> Tuple[List[dict], set]:
    """本地 OCR 过一遍帧 → `(能成行的卡片, 已读全的帧位置键)`。

    卡片上的名次 + `TOTAL / VIEW / COMMENT / MYLIST` 是规整文本，本地引擎读得又快又准；
    曲名不用 OCR 认，直接按名次去播放列表里查（TOPIC 候选才用 OCR 文本跟候选标题配对）。

    **必须限时限量**（2026-11-18 实测）：一张 480×360 的卡片在这台机器上要 2.1 秒，
    而一期视频有 600 多帧 —— 全读一遍要 22 分钟，比 AI 还慢。所以只挑 `budget` 帧
    **均匀铺满整条时间轴**（漏掉的卡片后面还有 AI 兜底），多线程跑，并且最多用
    `deadline` 秒：到点就放弃还没读完的帧，绝不拖住整条流程。
    """
    from utils import chart_playlist

    rows: List[dict] = []
    covered: set = set()
    if not frames or not any(_looks_like_image(data) for _position, data in frames):
        logging.warning("本地OCR：这批帧里没有可读的图片，跳过")
        return rows, covered
    if not chart_ocr.available():
        # 用户 2026-11-18 的 #61 日志里 OCR「读了 0 张、用时 0 秒」，就是走到这里静默返回了
        logging.warning("本地OCR不可用（引擎=%s），这次只靠大模型读卡片",
                        chart_ocr.engine() or "没装rapidocr")
        return rows, covered
    picks = _card_triples(frames, budget or OCR_FRAME_BUDGET)
    if not picks:
        return rows, covered
    limit = float(deadline or OCR_DEADLINE)
    started = time.time()
    tried = 0
    failed = 0
    first_error = ""
    by_rank = _items_by_rank(items)
    by_id = _items_by_video_id(items)
    candidates = chart_playlist.topic_candidates(items)
    readings: List[Tuple[float, Dict[str, str], List[str]]] = []
    complete_positions: List[float] = []

    def read_one(position: float, data: bytes):
        """读一帧 → `(卡片, 文本行)`（失败返回 None，并记下原因）。"""
        nonlocal tried, failed, first_error
        tried += 1
        try:
            result = chart_ocr.read_card_lines(data)
        except Exception as error:                   # noqa: BLE001 - 读不出来的帧跳过
            failed += 1
            first_error = first_error or f"{type(error).__name__}: {error}"
            return None
        if not isinstance(result, (tuple, list)) or len(result) != 2:
            # 打包后的 exe 里出现过 `cannot unpack non-iterable NoneType`
            # （用户 2026-11-19：119/120 帧都这样、整轮一张没读到）——记清楚是什么类型
            failed += 1
            first_error = first_error or f"OCR返回了{type(result).__name__}，不是(卡片, 文本行)"
            return None
        return result

    pool = ThreadPoolExecutor(max_workers=max(1, int(workers or OCR_WORKERS)))
    try:
        futures = [(float(position), pool.submit(chart_ocr.read_card_lines, data))
                   for position, data in picks]
        for position, future in futures:
            left = limit - (time.time() - started)
            if left <= 0:
                logging.info("本地OCR到时间上限（%.0f秒），剩下的帧不再读", limit)
                break
            tried += 1
            try:
                result = future.result(timeout=left)
            except Exception as error:               # noqa: BLE001 - 读不出来的帧跳过
                failed += 1
                first_error = first_error or f"{type(error).__name__}: {error}"
                continue
            if not isinstance(result, (tuple, list)) or len(result) != 2:
                failed += 1
                first_error = first_error or f"OCR返回了{type(result).__name__}，不是(卡片, 文本行)"
                continue
            card, lines = result
            if not chart_ocr.is_usable(card):
                continue
            readings.append((position, card, [line for line in lines if line]))
            if chart_ocr.is_complete(card):
                complete_positions.append(position)

        # 同一张卡的多帧投票（用户 2026-12-02）：单帧必然漏格/读花，
        # 实测连抽 3～5 帧逐格取多数就能拼出与站上一字不差的数字。
        groups = _group_readings(readings)
        weak = [group for group in groups if not _group_is_solid(group)]
        if weak and frames:
            # 只给「投出来还不完整」的卡补帧：同一位置附近没读过的帧再读几张（有上限）。
            extra = _extra_frames_for(weak, frames, picks, CARD_VOTES)
            if extra:
                logging.info("本地OCR：%d张卡片票数不够，再补读%d帧", len(weak), len(extra))
                futures = [(float(position), pool.submit(chart_ocr.read_card_lines, data))
                           for position, data in extra]
                for position, future in futures:
                    left = limit - (time.time() - started)
                    if left <= 0:
                        break
                    tried += 1
                    try:
                        result = future.result(timeout=left)
                    except Exception:            # noqa: BLE001
                        failed += 1
                        continue
                    if not isinstance(result, (tuple, list)) or len(result) != 2:
                        failed += 1
                        continue
                    card, lines = result
                    if chart_ocr.is_usable(card):
                        readings.append((position, card, [line for line in lines if line]))
                groups = _group_readings(readings)

        for group in groups:
            row = _row_from_group(group, items, by_rank, candidates, by_id)
            if row is None:
                continue
            rows.append(row)
            if group.get("complete"):
                covered.add(_position_key(group["position"]))
    finally:
        pool.shutdown(wait=False)
    elapsed = time.time() - started
    if failed:
        logging.warning("本地OCR：%d/%d帧读取出错（例：%s）", failed, tried, first_error)
    logging.info("本地OCR：尝试%d帧 / 成行%d张 / 用时%.1f秒", tried, len(rows), elapsed)
    return rows, covered


def _group_readings(readings: Sequence[Tuple[float, Dict[str, str], List[str]]]
                    ) -> List[dict]:
    """把「同一张卡」的多帧读数归成一组 → `[{position, cards, lines, complete}]`。

    判同一条：名次相同、且位置挨得近（同一张卡会停留几秒，连续采样点差不到 1%）。
    没有名次的读数（读到一半）按位置归到最近的一组里充当投票材料。
    """
    groups: List[dict] = []
    for position, card, lines in sorted(readings, key=lambda item: item[0]):
        rank = str(card.get("本周") or "").strip()
        target = None
        for group in reversed(groups):
            if abs(position - group["position"]) > 0.02:
                break
            other = str(group["rank"] or "").strip()
            if rank and other and rank != other:
                continue
            target = group
            break
        if target is None:
            groups.append({"position": position, "rank": rank, "cards": [card],
                           "lines": [lines], "complete": chart_ocr.is_complete(card)})
        else:
            target["cards"].append(card)
            target["lines"].append(lines)
            target["complete"] = target["complete"] or chart_ocr.is_complete(card)
            if not target["rank"]:
                target["rank"] = rank
    for group in groups:
        group["card"] = chart_ocr.vote_cards(group["cards"])
    return groups


def _group_is_solid(group: dict) -> bool:
    """这一组的投票结果够不够用（数字齐 + 等式成立）。"""
    card = group.get("card") or {}
    if not all(str(card.get(name) or "").strip() for name in ("得点", "再生")):
        return False
    ok, _why = verify_row(card_from_numbers(card), "")
    return ok is not False


def card_from_numbers(card: dict) -> Dict[str, str]:
    """OCR 卡片 → 校验用的行（只挑数字列）。"""
    return {name: str(card.get(name) or "") for name in
            ("得点", "再生", "评论", "收藏", "点赞", "评论权重", "收藏权重")}


def _extra_frames_for(weak: Sequence[dict], frames: Sequence[Tuple[float, bytes]],
                      picks: Sequence[Tuple[float, bytes]], votes: int
                      ) -> List[Tuple[float, bytes]]:
    """给「票数不够」的卡片找几帧没读过的邻近帧 → 补读清单（有上限）。"""
    used = {_position_key(position) for position, _data in picks}
    extra: List[Tuple[float, bytes]] = []
    for group in weak:
        need = max(0, int(votes) - len(group["cards"]))
        if not need:
            continue
        near = [item for item in frames
                if abs(float(item[0]) - float(group["position"])) <= 0.012
                and _position_key(item[0]) not in used]
        for item in near[:need]:
            used.add(_position_key(item[0]))
            extra.append(item)
    return extra


def _video_id_in_lines(lines: Sequence[str]) -> str:
    """OCR 文本行 → 画面上的稿件编号（`sm9675262` / `nm1766417`）；没有返回空串。

    卡片底部条一定印着 MOVIE ID（用户 2026-12-06 的发现）：版式扫描/整帧 OCR 读名次
    不稳（m.u. 那张把 LAST WEEK 的 4 读成了名次），但编号是普通字体、几乎不出错，
    拿它去播放列表反查名次比读艺术字可靠得多。
    """
    for line in lines or []:
        match = re.search(r"(?:sm|nm|so)\d{4,}", str(line or ""), re.I)
        if match:
            return match.group(0).lower()
    return ""


def _items_by_video_id(items: Sequence[dict]) -> Dict[str, dict]:
    """播放列表 → `{稿件编号: 条目}`（编号统一小写）。

    同一个编号在播放列表里可能出现两次（#67 的 ``sm9703589`` 既在主榜第 82 名、
    又在 MMD 杯第 5 名）。这种情况下**不能**拿画面编号去改写名次：主榜那张卡会
    把 MMD 杯的同号卡也改成主榜名次，两行一合并就丢一行。重复编号直接不进表，
    让名次继续按画面/标签读。
    """
    counts: Dict[str, int] = {}
    table: Dict[str, dict] = {}
    for item in items or []:
        video_id = str(item.get("video_id") or "").strip().lower()
        if not video_id:
            continue
        counts[video_id] = counts.get(video_id, 0) + 1
        table.setdefault(video_id, item)
    return {video_id: item for video_id, item in table.items()
            if counts.get(video_id, 0) == 1}


def _row_from_group(group: dict, items: Sequence[dict],
                    by_rank: Dict[Tuple[str, int], dict], candidates: Sequence[dict],
                    by_id: Optional[Dict[str, dict]] = None
                    ) -> Optional[dict]:
    """一组投票结果 → 表格里的一行（段信息以播放列表为准）。

    `by_id` 给了就先用画面底部印的 MOVIE ID 在播放列表里认条目（用户 2026-12-06）：
    卡片上的大号名次是艺术字，OCR 会把 LAST WEEK 的数字当成名次（#67 的 m.u. 被读成
    第 4 名），而编号是普通字体、几乎不读错 —— 编号认出来就以播放列表的名次为准。
    """
    card = dict(group.get("card") or {})
    if not card.get("本周"):
        return None
    # 投票后仍缺格时，用计分等式在候选值里挑一组自洽的（拒绝 `收藏=753` 这种瞬时误花）
    candidates_by_field: Dict[str, List[str]] = {}
    for single in group.get("cards") or []:
        for name in ("得点", "再生", "评论", "收藏"):
            value = str(single.get(name) or "").strip()
            if value and value not in candidates_by_field.setdefault(name, []):
                candidates_by_field[name].append(value)
    card = chart_ocr.solve_numbers(card, candidates_by_field)
    lines = [line for group_lines in group.get("lines") or [] for line in group_lines]
    row: dict = {name: card[name] for name in ("得点", "再生", "评论", "收藏", "上周",
                                               "评论权重")
                 if card.get(name)}
    _clean_row_weights(row)
    row["本周"] = card["本周"]
    row[FRAME_KEY] = "%.3f" % float(group["position"])
    try:
        number = int(card["本周"])
    except (TypeError, ValueError):
        return None
    video_id = _video_id_in_lines(lines)
    item = (by_id or {}).get(video_id) if video_id else None
    if item is not None:
        rank = str(item.get("rank") or "").strip()
        if rank and rank != row["本周"]:
            row["本周"] = rank
            card["本周"] = rank
    if item is None:
        item = _ocr_item_for(row, card, lines, items, by_rank, candidates)
    if item is None:
        return None                                 # 认不出是哪首曲子的卡片先不用
    row["曲名"] = str(item.get("title") or item.get("raw_title") or "")
    if item.get("candidate") == TOPIC and not str(row.get("角标") or "").strip():
        row["角标"] = TOPIC
    # 小字已经说了这是番外 / MMD 杯 / ヒストリー / PICKUP：直接按小字定段，别让它抢主榜的名次
    section = str(item.get("section") or "").strip()
    if section == SECTION_EXTRA:
        row["小节"] = SECTION_EXTRA
    elif section == SECTION_MMD:
        row["小节"] = SECTION_MMD
    return row


def _card_triples(frames: Sequence[Tuple[float, bytes]], budget: int
                  ) -> List[Tuple[float, bytes]]:
    """按「每处连读 3 帧」的方式挑帧 —— 多帧投票的前提。

    用户 2026-12-02 的实测：同一张卡连抽 3～5 帧逐格取多数，能拼出与站上一字不差的数字；
    但 `_spread_frames()` 是均匀撒点的，同一张卡常常只被撒到 1 帧，投不了票。
    所以改成「挑 1/3 数量的位置，每个位置把相邻的 3 帧一起读」：这些帧本来就属于同一张卡。

    首尾两端补不齐 3 帧时（第 0 帧没有前一帧），用 `_spread_frames()` 里还没选中的帧补满
    `budget` —— 预算既然已经付了，就多覆盖一点时间轴。
    """
    if not frames:
        return []
    total = len(frames)
    limit = max(1, int(budget or OCR_FRAME_BUDGET))
    groups = max(1, limit // CARD_VOTES)
    # 中心点要留出前后各一帧，否则第 0 帧没有「前一帧」、末帧没有「后一帧」，
    # 首尾那张卡就永远只有 1～2 帧可投票，片尾的整页表更是直接漏掉。
    if total < 3:
        centers = [min(index, total - 1) for index in range(groups)]
    elif groups == 1:
        centers = [total // 2]
    else:
        first, last = 1, total - 2
        step = (last - first) / float(groups - 1)
        centers = [int(round(first + index * step)) for index in range(groups)]
    picks: List[Tuple[float, bytes]] = []
    seen: set = set()
    for center in centers:
        for offset in (-1, 0, 1):
            position = center + offset
            if 0 <= position < total:
                key = _position_key(frames[position][0])
                if key in seen:
                    continue
                seen.add(key)
                picks.append(frames[position])
    if len(picks) < limit:
        for item in _spread_frames(frames, limit):
            if len(picks) >= limit:
                break
            key = _position_key(item[0])
            if key in seen:
                continue
            seen.add(key)
            picks.append(item)
    picks.sort(key=lambda pair: float(pair[0]))
    return picks


def _spread_frames(frames: Sequence[Tuple[float, bytes]], budget: int
                   ) -> List[Tuple[float, bytes]]:
    """从整条时间轴上**均匀**挑 `budget` 帧（首帧与末帧一定入选，中间等距）。"""
    total = len(frames)
    limit = max(1, int(budget or 1))
    if total <= limit:
        return list(frames)
    if limit == 1:
        return [frames[0]]
    step = (total - 1) / float(limit - 1)
    return [frames[min(total - 1, int(round(index * step)))] for index in range(limit)]


def _gap_windows(positions: Sequence[float], covered: set, duration: float,
                 budget: int = 0, max_seconds: Optional[float] = None
                 ) -> List[Tuple[float, float]]:
    """没读到卡片的帧连成时间空档 → `[(起, 止), …]`（0~1 位置，已按预算截断）。

    * 单个空档超过 `GAP_MAX_SECONDS`（60 秒）就**切成几段**：连续一分钟都没有卡片，
      那是情报段 / 片头，整段按 0.2 秒重采只是白花时间（实测 1100 秒的窗口）；
    * `max_seconds` 是本次重采的**视频秒数总预算**（默认 `RESAMPLE_TOTAL_SECONDS`），
      按窗口顺序一路扣，扣完就停。
    """
    if not positions:
        return []
    ordered = sorted(float(position) for position in positions)
    spans: List[List[float]] = []
    current: List[float] = []
    for position in ordered:
        if _position_key(position) in covered:
            if current:
                spans.append(current)
                current = []
            continue
        if current and duration and (position - current[-1]) * duration > GAP_MAX_SECONDS:
            spans.append(current)
            current = []
        current.append(position)
    if current:
        spans.append(current)
    windows: List[Tuple[float, float]] = []
    pad = (2.0 / duration) if duration else 0.01
    step = (GAP_MAX_SECONDS / duration) if duration else 1.0
    for span in spans:
        start, end = max(0.0, span[0] - pad), min(1.0, span[-1] + pad)
        # 长空档切片：每片最多 GAP_MAX_SECONDS，片数受 budget 限制
        while start < end:
            piece = min(end, start + step) if step > 0 else end
            if duration and (piece - start) * duration < GAP_SECONDS:
                break
            windows.append((start, piece))
            start = piece
    limit = max(0, int(budget or RESAMPLE_BUDGET))
    total_cap = RESAMPLE_TOTAL_SECONDS if max_seconds is None else float(max_seconds)
    if duration and total_cap:
        kept: List[Tuple[float, float]] = []
        total = 0.0
        for item in windows:
            total += (item[1] - item[0]) * duration
            if total > total_cap:
                break
            kept.append(item)
        windows = kept
    return windows[:limit] if limit else windows


def _resample_gaps(cfg: dict, spec: ChartSpec, index: int,
                   frames: Sequence[Tuple[float, bytes]], rows: Sequence[dict],
                   refetch, items: Sequence[dict], batch: int,
                   duration: float, covered: Optional[set] = None
                   ) -> Tuple[List[dict], dict]:
    """把「一帧都没读到卡片」的时间空档重采一遍再读（用户 2026-11-17 的要求）。

    用户报的「主榜 1～5 名没有数据」「TOPIC 少两首」都是同一类问题：卡片停留时间比采样间隔短，
    根本没被采到。名片是按名次顺序播的，所以**没读到 = 时间轴上的空档**；空档重采后先本地
    OCR，读不全的那几帧再问模型。

    用户 2026-11-18 的 #61 实测（12.5 分钟里 11 分钟耗在这里）之后加了三条闸门：

    * `covered` 由调用方给（**整批**都算看过，而不是只算每批第一帧），空档不再虚胖；
    * 所有窗口**共用** `RESAMPLE_OCR_DEADLINE` 秒的 OCR 上限（以前每个窗口各 60 秒 → 5×60s）；
    * 代理连续报错 `RESAMPLE_MAX_FAILURES` 次就收手（这次 10053/10054 抖动让每条都等到超时）。
    """
    stat = {"windows": 0, "first": 0.0, "seconds": 0.0}
    if not frames or refetch is None:
        return [], stat
    positions = [float(position) for position, _data in frames]
    seen = set(covered or ())
    if not seen:
        seen = {_position_key(row.get(FRAME_KEY)) for row in rows or [] if row.get(FRAME_KEY)}
    windows = _gap_windows(positions, seen, duration)
    if not windows:
        return [], stat
    extra: List[dict] = []
    ocr_deadline = time.time() + float(RESAMPLE_OCR_DEADLINE)
    failures = 0
    for start, end in windows:
        check_cancelled()
        if failures >= RESAMPLE_MAX_FAILURES:
            logging.info("榜单补采：连续%d次请求失败，剩下的空档跳过", failures)
            break
        try:
            fresh = refetch(start, end) or []
        except Exception as error:                   # noqa: BLE001 - 重采失败不该中断整轮
            logging.debug("重采%.3f～%.3f失败：%s", start, end, error)
            continue
        stat["windows"] = int(stat["windows"]) + 1
        stat["seconds"] = float(stat["seconds"]) + (end - start) * (duration or 0.0)
        left = ocr_deadline - time.time()
        ocr_rows: List[dict] = []
        ocr_covered: set = set()
        if left > 0:
            ocr_rows, ocr_covered = _ocr_rows(fresh, items, budget=RESAMPLE_OCR_FRAMES,
                                              deadline=left)
        if ocr_rows:
            stat["first"] = float(stat["first"]) + len(ocr_rows)
            extra.extend(ocr_rows)
        rest = [(position, data) for position, data in fresh
                if _position_key(position) not in ocr_covered]
        for group in batches(rest, batch):
            images = _images_for(group)
            if not images:
                continue
            prompt = build_prompt(spec, index, len(group), group[0][0], group[-1][0], "")
            payload = _ask(cfg, prompt, images)
            if not payload:
                failures += 1
                if failures >= RESAMPLE_MAX_FAILURES:
                    break
                continue
            failures = 0
            rows_here = _apply_batch_section(payload["rows"], payload["section"])
            for row in rows_here:
                row.setdefault(FRAME_KEY, "%.3f" % float(group[0][0]))
            extra.extend(rows_here)
    return extra, stat


def _needs_numbers(row: dict) -> bool:
    """这一行是不是「有曲名却一个数字都没有」（补读要找的就是它）。"""
    return not str(row.get("得点") or "").strip() and not str(row.get("再生") or "").strip()


def _needs_rank(row: dict) -> bool:
    """PICKUP / TOPIC 行缺名次（它们的名次只在影片末尾那张整页排名表里）。

    用户 2026-11-19 的 #61：`[UTAU]ゆき てくりね - カンタレラ`（242 位）、
    `[UTAU]You -黄色い犬、黒犬`（247 位）、`…耳のあるロボットの唄`（142 位）都空着。
    """
    if str(row.get("本周") or "").strip():
        return False
    if str(row.get("角标") or "").strip().upper() not in ("PICKUP", "TOPIC"):
        return False
    return str(row.get("小节") or "").strip() != SECTION_EXTRA


def _match_row(rows: Sequence[dict], title: str) -> Optional[dict]:
    """按曲名在现有行里找最像的一行（补读并数字用）。"""
    key = title_match_key(core_title(str(title or "")))
    if not key:
        return None
    best: Optional[dict] = None
    best_score = 0.0
    for row in rows or []:
        if str(row.get("小节") or "").strip() not in (SECTION_MAIN, SECTION_EXTRA, SECTION_MMD):
            continue
        other = title_match_key(core_title(str(row.get("曲名") or "")))
        if not other:
            continue
        score = 1.0 if other == key else (
            min(len(key), len(other)) / max(len(key), len(other)) if key in other or other in key
            else difflib.SequenceMatcher(None, key, other).ratio())
        if score > best_score:
            best, best_score = row, score
    from utils.chart_playlist import MATCH_MIN as playlist_min

    return best if best is not None and best_score >= playlist_min else None


def _merge_backfill(row: dict, raw: dict) -> bool:
    """把补读到的数字并进这一行（只补空着的）→ 有没有补到东西。

    合并前先核对身份（用户 2026-12-03 的根因 3）：补读按返回顺序合并时，一帧取错就会把
    邻行的数字搬过来（#64 的 `追憶`/`Pane dhiria`）。名次/曲名对不上就整体拒绝。
    """
    identity, why = _card_identity_ok(row, raw)
    if not identity:
        logging.info("榜单：忽略一条补读结果（%s）", why)
        note = str(row.get("备注") or "").strip()
        extra = f"{why}，已忽略这次补读"
        row["备注"] = f"{note}；{extra}" if note else extra
        return False
    changed = False
    for name in BACKFILL_FIELDS:
        value = str(raw.get(name) or "").strip()
        if not value or str(row.get(name) or "").strip():
            continue
        if name == "角标" and value not in ("TOPIC", "PICKUP"):
            continue
        row[name] = value
        changed = True
    if not str(row.get("本周") or "").strip():
        # TOPIC 候选在播放列表里没有名次，只能靠画面补（用户 2026-11-17：きるきる是第 18 名）
        digits = re.sub(r"[^\d]", "", str(raw.get("本周") or ""))
        if digits:
            row["本周"] = digits
            note = str(row.get("备注") or "").strip()
            if note.startswith(UNREAD_RANK_NOTE):
                row.pop("备注", None)
            elif UNREAD_RANK_NOTE in note:
                row["备注"] = note.replace(UNREAD_RANK_NOTE, "").strip("；; ")
            changed = True
    return changed


def _missing_topics(rows: Sequence[dict], items: Sequence[dict]) -> List[dict]:
    """播放列表「新音源」段里还没出现在表格中的条目（＝还没读到的 TOPIC 曲）。"""
    if not items:
        return []
    from utils import chart_playlist

    listed = [str(row.get("id") or "").strip() for row in rows or []]
    names = [str(row.get("曲名") or "") for row in rows or []]
    missing = []
    for item in chart_playlist.topic_candidates(items):
        if str(item.get("video_id") or "") in listed:
            continue
        title = str(item.get("title") or item.get("raw_title") or "")
        if any(title_match_key(core_title(title)) == title_match_key(core_title(name))
               for name in names if name):
            continue
        missing.append(item)
    return missing


def _backfill(cfg: dict, spec: ChartSpec, index: int, groups: Sequence[Sequence],
              rows: List[dict], items: Sequence[dict]) -> Tuple[List[dict], dict]:
    """对「第一次就一行没读到」的帧再问一遍 → 补数字、补 TOPIC 曲（用户 2026-11-17 的要求）。

    #53 的实测：主榜第 1～5 名（在最前 / 最后几批）和 TOPIC 段整段都落在空批次里，
    `きるきるにしてあげる`（TOPIC 第 18 名）与 1～5 名的 得点/再生/上周 全丢了。
    这里用「点名」的提示词把它们问回来，只并数字与角标，不动名次（新增的 TOPIC 行除外）与 id。
    """
    from utils import chart_playlist

    stat = {"wanted": 0, "asked": 0, "rows": 0, "added": 0}
    todo = [row for row in rows if _needs_numbers(row) or _needs_rank(row)]
    missing_topics = _missing_topics(rows, items)
    if not todo and not missing_topics:
        return rows, stat
    stat["wanted"] = len(todo)
    filled: set = set()
    added_names: set = set()
    for group in list(groups)[:BACKFILL_BUDGET]:
        if not [row for row in todo if id(row) not in filled] and not missing_topics:
            break
        check_cancelled()
        images = _images_for(group)
        if not images:
            continue
        titles = [str(item.get("title") or item.get("raw_title") or "") for item in missing_topics]
        titles += [str(row.get("曲名") or "") for row in todo if id(row) not in filled]
        wanted = [title for title in titles if str(title or "").strip()][:BACKFILL_TITLES]
        stat["asked"] += 1
        payload = _ask(cfg, build_backfill_prompt(spec, index, wanted), images)
        if not payload:
            continue
        for raw in payload["rows"]:
            title = str(raw.get("曲名") or "")
            target = _match_row(rows, title)
            if target is not None:
                if _merge_backfill(target, raw):
                    filled.add(id(target))
                continue
            if str(raw.get("角标") or "").strip() != "TOPIC" or not title:
                continue
            key = title_match_key(core_title(title))
            if key in added_names:
                continue
            item = chart_playlist.match_item([title], missing_topics) \
                or chart_playlist.match_item([title], items)
            row = {name: str(raw.get(name) or "").strip() for name in BACKFILL_FIELDS}
            row = {name: value for name, value in row.items() if value}
            row["曲名"] = str((item or {}).get("title") or title)
            row["角标"] = "TOPIC"
            if item and item.get("video_id"):
                row["id"] = str(item["video_id"])
            if "本周" in raw or str(raw.get("本周") or "").strip():
                row["本周"] = str(raw.get("本周")).strip()
            rows.append(row)
            added_names.add(key)
            stat["added"] += 1
            if item is not None and item in missing_topics:
                missing_topics.remove(item)
    stat["rows"] = len(filled)
    return rows, stat


def _warn_rank_collisions(rows: Sequence[dict]) -> None:
    """同一个名次上出现两首曲子时，在「备注」里标出来（不静默覆盖任何一方）。

    HISTORY / OP / ED 各有自己的 1、2、3…（`本周 = OP` 这类不算数字），
    它们跟主榜的 1 位撞号是**正常的**，不提示。

    用户 2026-12-03（#65）：`かさなる花びら`（PICKUP 51）与
    `UTAU男性音声ライブラリ作ってみた`（TOPIC 51）撞号也是站上正常写法 ——
    PICKUP / TOPIC 本来就从主榜里挑低名次的曲子，不能当异常提示。
    只有「同一类别」里的同号才告警（主榜 vs 主榜、PICKUP vs PICKUP…）。
    """
    def class_of(row: dict) -> str:
        badge = str(row.get("角标") or "").strip().upper()
        return badge if badge in ("TOPIC", "PICKUP") else ""

    seen: Dict[Tuple[str, str, str], dict] = {}
    for row in rows or []:
        if str(row.get("角标") or "").strip().upper() in ("HISTORY", "OP", "ED"):
            continue
        number = _rank_number(row)
        if number is None:
            continue
        key = (str(row.get("小节") or "").strip(), str(int(number)), class_of(row))
        first = seen.get(key)
        if first is None:
            seen[key] = row
            continue
        note = "与另一首撞号，请核对名次"
        for target in (first, row):
            existing = str(target.get("备注") or "").strip()
            target["备注"] = f"{existing}；{note}" if existing else note
        logging.warning("榜单：第%s名有两首曲子（%s / %s），请在表格里核对",
                        key[1], first.get("曲名"), row.get("曲名"))


def _frame_of(rows: Sequence[dict], rank: int) -> Optional[float]:
    """主榜第 `rank` 名是在第几帧出现的（读不到返回 None）。"""
    for row in rows or []:
        if str(row.get("小节") or "").strip() != SECTION_MAIN:
            continue
        number = _rank_number(row)
        if number is None or int(number) != int(rank):
            continue
        value = row.get(FRAME_KEY)
        if value in (None, ""):
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return None


def _apply_topic_window(rows: List[dict]) -> Tuple[List[dict], int]:
    """主榜 4 位之后、主榜 3 位之前的那些行 → `角标 = TOPIC`（TOPIC 段就在这里）。

    用户 2026-11-16 说明：「TOPIC 的标志是情报段结束，顺序是主榜 10-4 ➡ 情报段 ➡ TOPIC 段
    ➡ 主榜 3 到 1」。所以这一段里的卡片就是 TOPIC，不靠名字 / 不靠颜色猜。
    读不到主榜 3、4 位（窗口为空）就原样返回，交给播放列表的「新音源」段兜底。
    """
    start = _frame_of(rows, TOPIC_WINDOW[0])
    end = _frame_of(rows, TOPIC_WINDOW[1])
    if start is None or end is None or end <= start:
        return list(rows or []), 0
    count = 0
    for row in rows or []:
        value = row.get(FRAME_KEY)
        if value in (None, ""):
            continue
        try:
            frame = float(value)
        except (TypeError, ValueError):
            continue
        if not start < frame < end:
            continue
        number = _rank_number(row)
        if number is not None and int(number) in (1, 2, 3):
            continue
        if str(row.get("角标") or "").strip():
            continue
        # TOPIC 曲算主榜（写在「榜单」那一节），模型若把它标成「新音源」这里要改回来，
        # 否则紧接着的 `drop_non_chart()` 会把它丢掉。
        if str(row.get("小节") or "").strip() not in (SECTION_MAIN, SECTION_NEW):
            continue
        row.pop("小节", None)
        row["角标"] = "TOPIC"
        count += 1
    return list(rows or []), count


# 角标兜底最多补问几批（69 批全问一遍太贵）
BADGE_RETRY_BUDGET = 8
# 连着这么多批「补问底色」都没读到角标就停止再问（用户 2026-11-18 的 #61：
# 29 批全白问、确认 0 行的角标，白花十几秒）
BADGE_GIVE_UP_AFTER = 5


def _apply_batch_section(rows: List[dict], section: str) -> List[dict]:
    """整批都在番外榜时，模型只要在顶层写一次 `section` 就够了。"""
    if not rows or section in (None, "", SECTION_MAIN):
        return rows
    for row in rows:
        row.setdefault("小节", section)
        if not row.get("小节"):
            row["小节"] = section
    return rows


def _needs_badge_pass(rows: Sequence[dict], main_limit: int) -> bool:
    """这一批有「超过前 N 名」的行、却一个角标都没读到 → 值得单独问一次底色。"""
    over = [row for row in rows or []
            if str(row.get("小节") or "").strip() == SECTION_MAIN
            and (_rank_number(row) or 0) > main_limit]
    if not over:
        return False
    return not any(str(row.get("角标") or "").strip() for row in rows or [])


def _apply_badges(rows: List[dict], badges: Dict[str, str]) -> List[dict]:
    """把「只看底色」那一问读到的角标按名次写回主榜的行。"""
    if not badges:
        return list(rows or [])
    for row in rows or []:
        if str(row.get("小节") or "").strip() != SECTION_MAIN:
            continue
        number = _rank_number(row)
        if number is None or number != int(number):
            continue
        badge = badges.get(str(int(number)))
        if badge and not str(row.get("角标") or "").strip():
            row["角标"] = badge
    return list(rows or [])


__all__ = ["recognize", "skeleton_rows", "parse_reply", "parse_payload", "normalize_row",
           "merge", "sort_rows",
           "derive_weights", "build_prompt", "batches", "SYSTEM_PROMPT", "PROMPT",
           "RETRY_PROMPT", "BADGE_PROMPT", "COLUMN_ORDER", "missing_ranks", "expected_gaps",
           "drop_non_chart", "trim_main", "keep_pickup", "parse_label", "apply_label",
           "normalize_section", "normalize_badge", "NAME_OF_SECTION", "NON_CHART_SECTIONS",
           "SECTION_MAIN", "SECTION_EXTRA", "SECTION_MMD", "SECTION_HISTORY", "SECTION_NEW",
           "SECTION_OP_ED",
           "SECTION_ORDER", "BADGE_ALIASES", "FRAME_KEY", "TOPIC_WINDOW", "BACKFILL_BUDGET",
           "BACKFILL_PROMPT", "build_backfill_prompt", "clean_last_rank",
           "TABLE_PROMPT", "verify_row", "expected_score", "repair_row", "repair_numbers",
           "merge_table", "reread_targets", "WEIGHT_BOUNDS", "SCORE_TOLERANCE",
           "sanitize_table", "fill_from_table", "dedupe_numbers", "fix_ranks_by_title",
           "repair_topic_ranks"]

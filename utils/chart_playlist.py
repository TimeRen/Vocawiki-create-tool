"""官方播放列表页（`blog-entry-N.html`）→ 这一期到底有哪些行、编号是多少。

用户 2026-11-16 的两轮反馈把口径定死了：

* 周刊视频的简介里就写着这一期的播放列表页（`…blog-entry-452.html`），那一页逐条列着
  「曲名 + niconico 链接 + 段名/名次」，所以**行、名次、番外编号、PICKUP、稿件编号都以它为准**，
  画面 OCR 只负责抄 `得点 / 再生 / 评论 / 收藏` 这些当周数字；
* 那一页的标签写在条目**后面**（`<iframe …>标题</a></iframe>　番外ランキング3位`），不是前面 ——
  一开始按「标签在前」读，把 `かえりみち`（ピックアップ曲）读成了 21 位、把
  `GO MY WAY!! 改`（番外 1 位）读成了主榜 1 位，用户当场纠正过。这个读法用 #52 验证过：
  那页第一条「【UTAU連続音】Lilium」标 `1位`，站上《周刊UTAU排行榜52》的 1 位正是 Lilium
  （sm8673630）；
* `ピックアップ曲` → `角标 = PICKUP`（一定进表格）；`新音源` 段只是 TOPIC 的**候选**
  （是不是 TOPIC 由画面位置决定，见 `chart_recognize` 的段序说明），只有画面里读到了才收录；
  `番外ランキングN位` → `小节 = 番外`、`本周 = N`；`ヒストリーN位` / `オープニング曲` /
  `エンディング曲` 不属于本期榜单，丢弃。

这一层只做「解析 + 对齐」，不生成 wikitext。
"""
import difflib
import html as html_module
import logging
import re
import time
from typing import Dict, List, Optional, Sequence, Tuple

from utils.chart_nico import clean_song_title, core_title, vocalists_from_title
from utils.helpers import http_get
from utils.string import title_match_key

REQUEST_TIMEOUT = 30
# 简介里的播放列表页地址（FC2 博客）：`…/blog-entry-452.html`
PLAYLIST_URL_RE = re.compile(r"https?://[\w.\-]*fc2\.com/blog-entry-\d+\.html")
# 条目 = 一个指向 niconico 的 <a>（`【ニコニコ動画】` 是播放器缩略图带的固定前缀）
ANCHOR_RE = re.compile(r'<a[^>]*href="[^"]*nicovideo\.jp/watch/((?:sm|nm|so)\d+)"[^>]*>(.*?)</a>',
                       re.S)
ANCHOR_TITLE_PREFIX = "【ニコニコ動画】"
# 条目后面那 160 个字里找那行小字
TAIL_LEN = 160
# 少于这么多条就当没解析出来（正常一期三十条以上）
MIN_ITEMS = 8
# 播放列表标题与画面 OCR 标题对得上就算同一条（生僻字 / 截断 / 括号噪声都能过）
MATCH_MIN = 0.6

MAIN = ""
EXTRA = "番外"
# 2026-12-04（#66）：第 66 期起，影片把「MMD杯」的获奖曲单独列一节（`MMD杯1位` …），
# 不再像 #64 / #65 那样并进番外连续编号。以前 `label_of()` 不认识这个标签，整段 6 条
# 条目保持「主榜、名次 None」然后被丢得干干净净（条目里连 MMD 小节都没有）。
MMD = "MMD杯"
PICKUP = "PICKUP"
TOPIC = "TOPIC"
HISTORY = "HISTORY"
OP = "OP"
ED = "ED"
DROP = "drop"
# 名次不是数字的角标（`本周 = OP` / `ED` / `HISTORY`）：它们不参与「只收录前 N 名」的比较
SEQUENCE_LABELS = (OP, ED, HISTORY)


def rank_number(value: object) -> Optional[int]:
    """`本周` / 播放列表名次 → 整数名次；`OP` / `ED` / 空 这类返回 None。

    用户 2026-11-18 报「第 61 期生成不了」查出来的：`label_of()` 把 `オープニング曲`
    标成 `rank='OP'`，而 `wanted()` 里还写着 `int(rank)` → `ValueError: invalid literal
    for int() with base 10: 'OP'`，整轮识别结果全丢。#53 的播放列表页没有 OP/ED 标签，
    所以这个坑一直到 #61 才踩到。凡是要把名次变数字的地方都走这里。
    """
    digits = re.sub(r"[^\d]", "", str(value if value is not None else ""))
    return int(digits) if digits else None


def playlist_url(description: str) -> str:
    """视频简介 → 播放列表页地址（没有就返回空字符串）。"""
    match = PLAYLIST_URL_RE.search(str(description or ""))
    return match.group(0) if match else ""


def label_of(text: str) -> Dict[str, object]:
    """一段小字（`番外ランキング3位` / `ピックアップ曲` / `新音源` / `ヒストリー2位`）→ 段 / 名次 / 角标。

    用户 2026-11-17（blog-entry-460 + 《周刊UTAU排行榜54》/`55`）：
    `ヒストリーN` → 角标 HISTORY、名次 N；`オープニング曲` → 角标 OP、名次 `OP`；
    `エンディング曲` → 角标 ED、名次 `ED`；只有 `CM` / 告知 才丢掉。
    """
    plain = html_module.unescape(str(text or "")).strip()
    if not plain:
        return {}
    if "番外" in plain:
        match = re.search(r"(\d{1,3})\s*位", plain)
        return {"section": EXTRA, "rank": int(match.group(1)) if match else None}
    # 用户 2026-12-04（#66）：`MMD杯1位` / `ＭＭＤ杯1位` / `第4回MMD杯1位` 是独立一段，
    # 段名 `MMD杯`、行带 TOPIC 绿角标（站点先例见《周刊UTAU排行榜199》的
    # `=== TOPIC(第9回MMD杯) ===`）。名次取「杯」后面的数字，前面的「第N回」是活动届数。
    mmd = plain.upper().replace("Ｍ", "M").replace("Ｄ", "D")
    if "MMD" in mmd and "杯" in mmd:
        tail = re.sub(r"第\s*\d{1,3}\s*回", "", mmd)
        match = re.search(r"杯\s*(\d{1,3})", tail)
        return {"section": MMD, "badge": TOPIC,
                "rank": int(match.group(1)) if match else None}
    if "ヒストリー" in plain or "history" in plain.lower():
        match = re.search(r"(\d{1,3})\s*位", plain)
        return {"section": MAIN, "badge": HISTORY,
                "rank": int(match.group(1)) if match else None}
    if "オープニング" in plain or re.search(r"\bOP\b", plain, re.I):
        return {"section": MAIN, "badge": OP, "rank": OP}
    if "エンディング" in plain or re.search(r"\bED\b", plain, re.I):
        return {"section": MAIN, "badge": ED, "rank": ED}
    if "ピックアップ" in plain:
        return {"section": MAIN, "badge": PICKUP}
    if "トピック" in plain:
        return {"section": MAIN, "badge": TOPIC}
    if "新音源" in plain:
        return {"section": MAIN, "candidate": TOPIC}
    if "CM" in plain.upper() or "告知" in plain:
        return {"section": DROP}
    match = re.match(r"^(\d{1,3})\s*位$", plain)
    if match:
        return {"section": MAIN, "rank": int(match.group(1))}
    return {}


def _new_item(video_id: str, title: str) -> dict:
    raw = title[len(ANCHOR_TITLE_PREFIX):] if title.startswith(ANCHOR_TITLE_PREFIX) else title
    cleaned = clean_song_title(raw) or raw
    vocalist = vocalists_from_title(raw)
    if vocalist:
        # 用户 2026-12-03（#65）：歌姬表里混进过 `UTAU → 某歌姬` 这种历史手填映射，
        # 会让列表里所有 【UTAU】 视频都带错名字。用视频标题本身再过一道证据过滤。
        from utils import chart_nico

        filter_vocalists = getattr(chart_nico, "filter_vocalists", None)
        if filter_vocalists is not None:
            vocalist = filter_vocalists(vocalist, title=raw) or vocalist
    return {"video_id": video_id, "raw_title": raw, "title": cleaned,
            "vocalist": vocalist,
            "section": MAIN, "rank": None, "badge": "", "candidate": ""}


# 标题里明显是「分类」而不是曲名的括号内容
CATEGORY_WORDS = ("utau", "オリジナル", "カバー", "歌ってみた", "short", "新音源", "アレンジ",
                  "連続音", "音源", "トレス", "歌わせて", "デュエット")
# `【新音源】<歌姬>【<曲名>】【分类】` —— 「新音源」条目常见的写法
CANDIDATE_TITLE_RE = re.compile(
    r"^【\s*新音源\s*】\s*(?P<lead>[^【】]{1,8}?)\s*【(?P<inner>[^【】]{2,40})】"
    r"(?P<tail>(?:【[^【】]*】)*)$")
# 前导文字里出现这些就不当作歌姬（括号 / 空格 / 斜杠说明是「歌姬／曲名」这种复合写法）
LEAD_REJECT_CHARS = "（）()「」『』/／・,、 　"


def _is_category_word(text: str) -> bool:
    lower = str(text or "").strip().lower()
    return any(word in lower for word in CATEGORY_WORDS)


def split_candidate_title(raw: str) -> Tuple[str, str]:
    """`【新音源】憑歌ルク【中二病賛歌】【UTAU】` → `("中二病賛歌", "憑歌ルク")`。

    用户 2026-11-17：这首歌的曲名是「中二病賛歌」，「憑歌ルク」是歌姬，
    以前把整串括号一删就只剩歌姬当曲名了。只在**新音源**条目、前导文字短且干净
    （不含括号/空格/斜杠）、括号内容不是分类词时才拆 —— `今もあなたのために(オリジナル)【阿井植男】`
    这种（前导带括号）与 `綿歌チトセ ／ Fire◎Flower 【UTAUカバー】`（前导带空格）都不动。
    """
    text = str(raw or "").strip()
    if not text.startswith("【新音源】") and not re.match(r"^【\s*新音源\s*】", text):
        return "", ""
    match = CANDIDATE_TITLE_RE.match(text)
    if not match:
        return "", ""
    lead, inner = match.group("lead").strip(), match.group("inner").strip()
    if not lead or not inner:
        return "", ""
    if any(char in lead for char in LEAD_REJECT_CHARS):
        return "", ""
    if _is_category_word(lead) or _is_category_word(inner):
        return "", ""
    return inner, lead


def _tail_label(text: str, start: int) -> Dict[str, object]:
    """锚点后面那段（`</iframe>　番外ランキング3位<br>`）里的那行小字 → 段 / 名次 / 角标。

    标签夹在「当前条目的 `</iframe>`」和「下一条目的 `<iframe>`」之间。第 67 期
    （`blog-entry-544.html`）是 `</iframe><br>1位<br><br><iframe …>`，两个 `<br>`
    就把「第二个标签之前」那截吃空了，所以这里改成先截到下一个 `<a` / `<iframe`，
    再把整段标签去掉、反转义，交给 `label_of()` 认。
    """
    tail = str(text or "")[start:start + TAIL_LEN]
    tail = tail.split("<a", 1)[0]                     # 只看这一条自己的尾巴
    tail = re.split("<iframe", tail, maxsplit=1, flags=re.I)[0]  # 别把下一条的 iframe 属性当前缀
    plain = html_module.unescape(re.sub(r"(?s)<[^>]+>", "\n", tail))
    return label_of(plain)


def parse_playlist(markup: str) -> List[dict]:
    """播放列表页 HTML → `[{title, raw_title, video_id, section, rank, badge, candidate}]`。

    标签写在条目**后面**，所以要把「条目」和「紧随其后的小字」配对，而不是先看标签再看标题。
    """
    text = str(markup or "")
    items: List[dict] = []
    pending: Optional[dict] = None
    for match in ANCHOR_RE.finditer(text):
        if pending is not None:
            items.append(pending)
        title = html_module.unescape(re.sub(r"(?s)<[^>]+>", "", match.group(2))).strip()
        item = _new_item(match.group(1), title)
        info = _tail_label(text, match.end())
        if info:
            item.update({key: value for key, value in info.items()
                         if key in ("section", "rank", "badge", "candidate")})
            items.append(item)
            pending = None
        else:
            pending = item
    if pending is not None:
        items.append(pending)
    for item in items:
        if item.get("candidate") != TOPIC:
            continue
        title, vocalist = split_candidate_title(str(item.get("raw_title") or ""))
        if title:
            logging.info("播放列表：「%s」的曲名按新音源写法拆成「%s」（歌姬%s）",
                         item.get("raw_title"), title, vocalist)
            item["title"] = title
            item["vocalist"] = item.get("vocalist") or vocalist
    return items


PLAYLIST_RETRIES = 3
# FC2 这种免费博客时不时抽风：实测 2026-11-18 21:24 第 61 期那次直接回 502，
# 同一 URL 一分钟后就好了。播放列表是 OP / ED / PICKUP / TOPIC / HISTORY / 番外的骨架，
# 拿不到就只能「只看画面」，整条条目都会乱 —— 所以 5xx / 429 必须重试。
PLAYLIST_BACKOFF = (1.0, 3.0, 6.0)
RETRY_STATUS = (429, 500, 502, 503, 504)


def _fetch_playlist_page(url: str) -> tuple:
    """抓播放列表页 → `(markup, 失败原因)`；`http://` 挂了会再试一次 `https://`。"""
    candidates = [url]
    if url.startswith("http://"):
        candidates.append("https://" + url[len("http://"):])
    reason = ""
    for candidate in candidates:
        for attempt in range(PLAYLIST_RETRIES + 1):
            try:
                response = http_get(candidate, use_proxy=True, retries=1,
                                    timeout=REQUEST_TIMEOUT)
            except Exception as error:                   # noqa: BLE001 - 博客挂了不能拖垮生成
                reason = f"{type(error).__name__}: {error}"
            else:
                status = int(getattr(response, "status_code", 200) or 200)
                if status < 400:
                    return response.text or "", ""
                reason = f"HTTP {status}"
                if status not in RETRY_STATUS:
                    # 4xx 换协议也不会好，别再多打一次
                    return "", reason
            if attempt < PLAYLIST_RETRIES:
                wait = PLAYLIST_BACKOFF[min(attempt, len(PLAYLIST_BACKOFF) - 1)]
                logging.info("播放列表页暂时取不到（%s），%.0f秒后重试（第%s次）：%s",
                             reason, wait, attempt + 1, candidate)
                time.sleep(wait)
    return "", reason or "取不到播放列表页"


def fetch_playlist_ex(description: str) -> Tuple[List[dict], str]:
    """视频简介 → `(播放列表, 失败原因)`；成功时原因为空串。

    用户 2026-11-19：`取播放列表页失败（…496.html）：502 Server Error` 那次，
    程序只是安静地退回「只看画面」，结果 PICKUP / TOPIC / HISTORY / ED 全丢。
    现在把原因带回去，界面能直接说「播放列表没取到，这期可能不全」。
    """
    url = playlist_url(description)
    if not url:
        return [], ""
    markup, reason = _fetch_playlist_page(url)
    if not markup:
        logging.warning("取播放列表页失败（%s）：%s", url, reason)
        return [], reason
    items = parse_playlist(markup)
    if len(items) < MIN_ITEMS:
        reason = f"播放列表页只解析出{len(items)}条"
        logging.warning("%s（%s），当作没解析到", reason, url)
        return [], reason
    counts = {"main": 0, "pickup": 0, "extra": 0, "topic": 0, "history": 0,
              "mmd": 0, "sequence": 0, "unknown": 0}
    for item in items:
        badge = str(item.get("badge") or "").strip().upper()
        if item.get("section") == EXTRA:
            counts["extra"] += 1
        elif item.get("section") == MMD:
            counts["mmd"] += 1
        elif item.get("candidate") == TOPIC:
            counts["topic"] += 1
        elif badge == PICKUP:
            counts["pickup"] += 1
        elif badge == HISTORY:
            counts["history"] += 1
        elif badge in (OP, ED):
            counts["sequence"] += 1
        elif item.get("section") == MAIN and rank_number(item.get("rank")) is not None:
            counts["main"] += 1
        elif item.get("section") == DROP:
            continue
        else:
            # 用户 2026-12-04（#66）：标签解析不出来时以前只是「不计数」，
            # 条目被静默丢掉；这里至少把数量报出来，日志/界面能看出这期不全。
            counts["unknown"] += 1
    parts = [f"共{len(items)}条"]
    for key, label in (("main", "主榜"), ("pickup", "ピックアップ"), ("extra", "番外"),
                       ("mmd", "MMD杯"), ("topic", "新音源"), ("history", "HISTORY"),
                       ("sequence", "OP·ED"), ("unknown", "未分类")):
        if counts[key]:
            parts.append(f"{label}{counts[key]}")
    logging.info("播放列表：%s", " / ".join(parts))
    if counts["unknown"]:
        logging.warning("播放列表：%d条标签没认出来（段/名次都没解析到），这些条目可能不会进条目：%s",
                        counts["unknown"],
                        "、".join(str(item.get("title") or item.get("raw_title") or "")
                                  for item in items
                                  if not item.get("rank") and not item.get("badge")
                                  and not item.get("candidate")
                                  and item.get("section") == MAIN))
    return items, ""


def fetch_playlist(description: str) -> List[dict]:
    """视频简介 → 解析好的播放列表（拿不到 / 解析不出来就返回 `[]`，调用方退回旧行为）。"""
    return fetch_playlist_ex(description)[0]


def wanted(item: dict, limit: int = 0) -> bool:
    """这条该不该进表格（只看播放列表自身的信息，还没和画面配对）。

    `limit > 0` 时主榜只收前 N 名；但 **OP / ED / HISTORY 不吃这一条** ——
    它们本来就没有数字名次（`本周 = OP`），拿 `int()` 去比会直接抛异常。
    """
    if item.get("section") == DROP or not item.get("video_id"):
        return False
    badge = str(item.get("badge") or "").strip().upper()
    if badge in SEQUENCE_LABELS:
        return True
    number = rank_number(item.get("rank"))
    if item.get("section") == MAIN and number is not None and limit and number > int(limit):
        return False
    return True


def must_have(item: dict) -> bool:
    """画面里没读到也要补一行的那种：主榜 N 位、番外 N 位、PICKUP、新音源候选、HISTORY/OP/ED。

    「新音源」（TOPIC 候选）也算：用户 2026-11-17 报 `憑歌ルク`（中二病賛歌）与
    `きるきるにしてあげる` 两首「根本没进条目的TOP区」—— 卡片没被采到就整首消失了。
    现在候选一律先占一行（名次空着 + 备注提醒手填），读到画面再补数字。
    HISTORY / OP / ED 更是一定要收（条目里要写，见 `label_of`）。
    """
    return bool(item.get("rank") or item.get("badge") or item.get("candidate") == TOPIC)


# 播放列表尾部既没有名次也没有角标的条目，按出现顺序最多补成 OP / ED 两条。
# 用户 2026-12-01 的 #62：`メリー・レインは流浪わない`(nm8542912) 是 OP、
# `モノノケノモノ`(sm7775791) 是 ED，播放列表里这两条**完全没有标注**、画面也匹配不上
# （片头那张卡是 `OPENING NUMBER` 版式，卡片标题和播放列表标题对不上），整行就这么丢了。
TAIL_BADGES = (OP, ED)


def _tail_op_ed(items: Sequence[dict]) -> Dict[int, str]:
    """找出「播放列表尾部的 OP / ED」→ `{条目下标: "OP"/"ED"}`。

    只在**尾部连续**、既没有名次也没有角标、也不是 TOPIC 候选的条目 ≥2 条时才启用，
    并且只补前两条（#62 的第三条 `E.F.B～恒久の氷結～` 仍然丢弃）。这样既不会把
    「解析失败没拿到名次」的普通曲误标成 OP，也能覆盖「画面读不出来」的情况。
    """
    tail: List[int] = []
    for index in range(len(items) - 1, -1, -1):
        item = items[index]
        if item.get("section") == DROP or not item.get("video_id"):
            continue
        if item.get("rank") or item.get("badge") or item.get("candidate") == TOPIC:
            break
        tail.append(index)
    if len(tail) < len(TAIL_BADGES):
        return {}
    if len(tail) > len(TAIL_BADGES) + 1:
        # 正常一期尾部最多 OP/ED 两条、再带一条对不上的（#62）；4 条以上全没标注，
        # 基本是整页标签都没解析出来（#67 的 54 条），不能再把开头两条误当成 OP/ED。
        logging.warning("播放列表尾部有%d条没有标注，疑似整页标签没解析出来，不再补OP/ED", len(tail))
        return {}
    tail.reverse()
    return {index: TAIL_BADGES[position] for position, index in enumerate(tail[:len(TAIL_BADGES)])}



def _rank_number(row: dict) -> Optional[int]:
    """这一行的名次（纯数字才算，`OP` 这类返回 None）。"""
    return rank_number(row.get("本周"))


def _score_of(key: str, other: str) -> float:
    """两个归一化标题的相似度（0～1）。"""
    if not key or not other:
        return 0.0
    if other == key:
        return 1.0
    if key in other or other in key:
        return min(len(key), len(other)) / max(len(key), len(other))
    # 短标题之间别用模糊相似度：`magnetカバー` 与 `Melt` 的 ratio 有 0.6，
    # 会把两首完全不同的曲子并成一行（用户 2026-12-01 的 #62 第 7 名就被贴上了 TOPIC）。
    short, long = sorted((len(key), len(other)))
    if short < 3 or short / float(long) < 0.5:
        return 0.0
    return difflib.SequenceMatcher(None, key, other).ratio()


def _merge_rows(targets: Sequence[dict]) -> dict:
    """把同一首曲子的几行并成一行：名次取「有号码的那行」，其余字段非空优先。

    角标只认**最匹配的那一行**：第二张卡常常是别的段的（实测 #62 第 7 名 `magnet` 被
    模糊匹配到 TOPIC 段的 `Melt`，于是第 7 名被贴上了绿边、排进 TOPIC 区）。
    """
    ranked = [row for row in targets if _rank_number(row) is not None]
    order = ranked + [row for row in targets if _rank_number(row) is None]
    merged: dict = {}
    for index, row in enumerate(order):
        for name, value in row.items():
            if value in (None, "") or str(value).strip() == "":
                continue
            if name == "角标" and index > 0:
                continue                          # 只认第一个（最像的那张卡）的角标
            if not str(merged.get(name) or "").strip():
                merged[name] = value
    # 用户 2026-12-05（#67 复盘）：同一首歌有时会同时存在「卡片行」和「整页表行」
    # （`_表名次` 是 merge_table/fill_from_table 写上的）。卡片行可能把邻行的数字
    # 读进来（Magnet 的 2022/160/16 其实是星間飛行 第 7 名的），整页表行才是校对过的
    # 那一组。这里让表后备行的数字/权重/名次覆盖卡片行（曲名相似才认）。
    mine = str(merged.get("曲名") or "").strip()
    for row in order:
        if not str(row.get("_表名次") or "").strip():
            continue
        theirs = str(row.get("曲名") or "").strip()
        if mine and theirs and _score_of(_title_key(mine), _title_key(theirs)) < 0.5:
            continue
        for name in ("得点", "再生", "评论", "收藏", "点赞",
                     "评论权重", "收藏权重", "再生权重", "上周", "本周"):
            value = row.get(name)
            if str(value or "").strip():
                merged[name] = value
    return merged


def _max_weight_matching(weights: Sequence[Sequence[float]]) -> List[Tuple[int, int]]:
    """二分图最大权匹配（匈牙利算法，O(n³)）→ `[(行, 列), …]`。

    用户 2026-12-02：以前是「谁先处理谁先挑」的贪心，一张卡读花就会把数字塞给下一首
    （#63 的 `Song of WING` 拿到 `アネモネの涙` 的数字就是这样）。这里一次算出全局最优，
    同一行绝不会被两条条目抢走。
    """
    rows = len(weights)
    cols = len(weights[0]) if rows else 0
    if not rows or not cols:
        return []
    size = max(rows, cols)
    inf = float("inf")
    cost = [[0.0] * (size + 1) for _ in range(size + 1)]
    for i in range(rows):
        for j in range(cols):
            cost[i + 1][j + 1] = -float(weights[i][j])      # 最小化负权 = 最大化正权
    u = [0.0] * (size + 1)
    v = [0.0] * (size + 1)
    p = [0] * (size + 1)
    way = [0] * (size + 1)
    for i in range(1, size + 1):
        p[0] = i
        j0 = 0
        minv = [inf] * (size + 1)
        used = [False] * (size + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = inf
            j1 = -1
            for j in range(1, size + 1):
                if used[j]:
                    continue
                cur = cost[i0][j] - u[i0] - v[j]
                if cur < minv[j]:
                    minv[j] = cur
                    way[j] = j0
                if minv[j] < delta:
                    delta = minv[j]
                    j1 = j
            if j1 < 0:
                break
            for j in range(size + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break
    pairs: List[Tuple[int, int]] = []
    for j in range(1, size + 1):
        i = p[j]
        if 1 <= i <= rows and 1 <= j <= cols and cost[i][j] != 0:
            pairs.append((i - 1, j - 1))
    return pairs


def _rank_agreement(item: dict, row: dict) -> float:
    """名次一致性：相同 +1、行上没有名次 0、不同 −1。"""
    want = rank_number(item.get("rank"))
    got = rank_number(row.get("本周"))
    if want is None or got is None:
        return 0.0
    return 1.0 if want == got else -1.0


def _pair_score(item: dict, row: dict) -> float:
    """条目 ↔ 行 的匹配分：0.7×标题相似度 + 0.3×名次一致性。"""
    key = title_match_key(core_title(item.get("title") or item.get("raw_title") or ""))
    other = title_match_key(core_title(row.get("曲名") or ""))
    return 0.7 * _score_of(key, other) + 0.3 * _rank_agreement(item, row)


def _is_main_item(item: dict) -> bool:
    """主榜条目：不是番外 / MMD杯、没有 PICKUP/TOPIC/HISTORY/OP/ED 角标、且有名次数字。"""
    if item.get("section") in (EXTRA, MMD):
        return False
    if str(item.get("badge") or "").strip():
        return False
    if item.get("candidate") == TOPIC:
        return False
    return rank_number(item.get("rank")) is not None


def _title_key(value: object) -> str:
    """条目 / 一行的曲名 → 比对用的归一化键（空字符串表示没有标题）。"""
    return title_match_key(core_title(str(value or "")))


def _identity_key(value: object) -> str:
    """比对「是不是同一首」用的严格键：只去 `【…】`，**保留**版式词。

    用户 2026-12-03（#65）：清洗后的曲名会把版式词也剥掉，`鳥の詩 じゃがりこＰアレンジVer`
    与 `鳥の詩【UTAUカバー】` 都变成 `鳥の詩`，于是一个 TOPIC 条目把另一首的卡认领走了
    （第 179 名的数字被换成第 45 名的）。严格键保留版式词，用来给撞名的两首再分一次。
    """
    text = re.sub(r"【[^】]{0,80}】", " ", str(value or ""))
    return title_match_key(text)


def _title_pair(item: dict, row: dict) -> float:
    """条目 ↔ 一行的**标题**相似度（不含名次），用来核对这张卡是不是这条曲子。

    先看清洗后的曲名；如果两边清洗后**完全一样**（常见于版式词被剥成同一个短名），
    再用保留版式词的严格键分一次 —— 严格键都像才算同一首。
    """
    key = _title_key(item.get("title") or item.get("raw_title") or "")
    other = _title_key(row.get("曲名") or "")
    base = _score_of(key, other)
    if base < 1.0:
        return base
    strict_key = _identity_key(item.get("raw_title") or item.get("title") or "")
    strict_other = _identity_key(row.get("raw_title") or row.get("曲名") or "")
    if not strict_key or not strict_other:
        return base
    return _score_of(strict_key, strict_other)


def _title_agrees(item: dict, row: dict) -> bool:
    """标题对得上吗（有一边没写标题就不拦，留给名次 / 位置判断）。"""
    if not str(row.get("曲名") or "").strip():
        return True
    if not str(item.get("title") or item.get("raw_title") or "").strip():
        return True
    return _title_pair(item, row) >= MATCH_MIN


def _row_section(row: dict) -> str:
    """这一行的 `小节`（空字符串＝主榜）。"""
    return str(row.get("小节") or "").strip()


def _item_album(item: dict) -> str:
    """条目属于哪个「榜内小节」：主榜 / 番外 / MMD杯（其它非主榜段也按段名算）。"""
    section = str(item.get("section") or "").strip()
    return section or MAIN


def _row_album(row: dict) -> str:
    """行属于哪个「榜内小节」：`小节` 空＝主榜，其余按 `小节` 原文（番外 / MMD杯 …）。"""
    section = _row_section(row)
    return section if section and section != "主榜" else MAIN


def _row_is_main_section(row: dict) -> bool:
    """这一行是主榜的行吗：`小节` 空或写「主榜」才算（番外等一律不算）。"""
    return _row_section(row) in ("", "主榜")


# 角标里带这些名字的行是别的段的卡；主榜按名次直配时不能拿（#65 主榜第 6 / 9 名
# 拿走番外第 6 / 9 名的数字，就是候选池里混进了番外卡片又没核对标题）。
FOREIGN_BADGES = (TOPIC, PICKUP, HISTORY, OP, ED)


def _row_foreign_badge(row: dict) -> bool:
    """这一行带着别的段的角标（TOPIC / PICKUP / HISTORY / OP / ED）吗。"""
    return str(row.get("角标") or "").strip().upper() in FOREIGN_BADGES


def _row_group(row: dict) -> Optional[str]:
    """一行自己写着的段提示（`小节` / `角标`）→ `"extra"` / `"MMD杯"` 等；没写返回 None。"""
    section = _row_section(row)
    if section and section != "主榜":
        return "extra" if section == EXTRA else section
    badge = str(row.get("角标") or "").strip().upper()
    if badge == PICKUP:
        return "pickup"
    if badge == TOPIC:
        return "topic"
    if badge in (HISTORY, OP, ED):
        return "sequence"
    return None


def _group_key(item: dict) -> str:
    """条目属于哪一段（主榜返回空字符串）：`"extra"` / `"pickup"` / `"topic"` / `"sequence"`。"""
    if _is_main_item(item):
        return ""
    if item.get("section") == EXTRA:
        return "extra"
    if item.get("section") == MMD:
        return MMD
    if item.get("candidate") == TOPIC:
        return "topic"
    badge = str(item.get("badge") or "").strip()
    if badge == PICKUP:
        return "pickup"
    if badge in (HISTORY, OP, ED):
        return "sequence"
    return ""


def _main_rank_index(items: Sequence[dict]) -> Dict[int, List[int]]:
    """主榜条目按数字名次索引 → `{名次: [条目下标, …]}`。"""
    by_rank: Dict[int, List[int]] = {}
    for index, item in enumerate(items or []):
        if not _is_main_item(item):
            continue
        number = rank_number(item.get("rank"))
        if number is not None:
            by_rank.setdefault(number, []).append(index)
    return by_rank


def _main_title_score(items: Sequence[dict], main_by_rank: Dict[int, List[int]],
                      row: dict) -> float:
    """这一行与「同名的那个主榜条目」的标题相似度（没有同名条目就是 0）。"""
    number = rank_number(row.get("本周"))
    if number is None:
        return 0.0
    best = 0.0
    for index in main_by_rank.get(number, []):
        best = max(best, _title_pair(items[index], row))
    return best


def _best_main_row(item: dict, pool: Sequence[dict]) -> Optional[dict]:
    """主榜直配的候选里挑最像的一张卡（标题核对不过的候选不要）。"""
    scored = [row for row in pool or [] if _title_agrees(item, row)]
    if not scored:
        return None
    return max(scored, key=lambda row: _pair_score(item, row))


def _preclaim(items: Sequence[dict], rows: Sequence[dict], result: Dict[int, List[dict]],
              taken: set) -> None:
    """非主榜条目先按标题「预认领」自己的卡（#65 复盘）。

    用户 2026-12-03 的 #65：主榜第 6 名（Pane dhiria）拿到了番外第 6 名（重音テト）的
    1771 / 1144 / 50 / 29，第 9 名同样串到番外第 9 名 —— 第一步「主榜按名次直配」的候选
    池里混着番外的卡，标题对不上也只记一条 DEBUG 就采用了。这里在直配**之前**先把
    「标题明确属于番外 / PICKUP / TOPIC / HISTORY / OP / ED 条目」的行一对一认领掉，
    认领过的行主榜再也拿不到。

    约束（宁可不认领，也不认错）：
    * 标题相似度必须 ≥ `MATCH_MIN`；
    * 行自己写了 `小节` / `角标` 时，只能配给同一段的条目；
    * 条目与行都有数字名次且不一致时不认领（留给第 2 步的「段内名次优先」，
      #65 番外 2 / 3 / 4 位整体错一位就是这么救回来的）；
    * 行没写段提示、而它的名次撞上主榜条目、主榜标题又更贴近时，不认领（那是主榜的卡）。
    """
    groups = _section_groups(items)
    group_of: Dict[int, str] = {}
    for key, members in groups.items():
        for index in members:
            group_of[index] = key
    if not group_of or not rows:
        return
    main_by_rank = _main_rank_index(items)
    members = [index for index in range(len(items)) if index in group_of]
    weights: List[List[float]] = []
    for index in members:
        item = items[index]
        group = group_of[index]
        key = _title_key(item.get("title") or item.get("raw_title") or "")
        line: List[float] = []
        for row in rows:
            weight = 0.0
            if not key or id(row) in taken:
                line.append(0.0)
                continue
            title = _title_pair(item, row)
            if title < MATCH_MIN:
                line.append(0.0)
                continue
            hint = _row_group(row)
            if hint is not None and hint != group:
                line.append(0.0)               # 行自己写着是别的段，别越段认领
                continue
            want = rank_number(item.get("rank"))
            got = rank_number(row.get("本周"))
            if want is not None and got is not None and want != got:
                line.append(0.0)               # 名次矛盾：留给第 2 步按段内名次配
                continue
            if hint is None and got is not None and \
                    _main_title_score(items, main_by_rank, row) >= title:
                line.append(0.0)               # 名次撞主榜、主榜标题更贴近：那是主榜的卡
                continue
            line.append(0.7 * title + 0.3 * _rank_agreement(item, row))
        weights.append(line)
    if not weights or not weights[0]:
        return
    for row_index, col_index in _max_weight_matching(weights):
        if weights[row_index][col_index] <= 0:
            continue
        row = rows[col_index]
        if id(row) in taken:
            continue
        result[members[row_index]] = [row]
        taken.add(id(row))


def assign(items: Sequence[dict], rows: Sequence[dict],
           stat: Optional[dict] = None) -> Dict[int, List[dict]]:
    """播放列表条目 → 匹配上的行（下标 → 行列表）。

    三段策略（用户 2026-12-02 / 2026-12-03 的 #65 复盘）：

    0. **预认领**：番外 / PICKUP / TOPIC / HISTORY / OP / ED 的条目先按标题认领自己的行，
       认领掉的行主榜不再拿（治 #65 主榜 6 / 9 名拿走番外 6 / 9 名数字）；
    1. **主榜按名次直配**：候选只要 `小节` 是主榜、`角标` 不是别段的卡，并且标题核对
       相似度 ≥ `MATCH_MIN` 才配；核对不过就记 `stat["blocked"]` 留空（以前只记 DEBUG
       仍采用 —— 主榜 6 / 9 名的数字就是这么串到番外的）；名次对不上时退回整页标题匹配；
    2. **其余段（PICKUP / TOPIC / 番外 / HISTORY / OP / ED）先做段内名次优先一对一**
       （`item.rank == row.本周`；番外段内名次 1..11 唯一 —— #65 番外 2 / 3 / 4 位整体
       错一位就靠这一步救回来），剩下的再做段内最优标题匹配，分 = `0.7×标题 + 0.3×名次`；
    3. **第二张卡并入**加保护：段必须一致（番外卡片不能并进主榜条目、反之亦然），
       且名次相同或行上没有名次。

    `stat` 给了就在里面追加 `blocked` / `rank_matched` 的明细（只增键，不影响返回值）；
    返回值形状与旧版完全一致。
    """
    playlist = list(items or [])
    ocr_rows = [row for row in rows or [] if isinstance(row, dict)]
    result: Dict[int, List[dict]] = {}
    taken: set = set()

    def record(key: str, value: object) -> None:
        if isinstance(stat, dict):
            stat.setdefault(key, []).append(value)

    # 0. 非主榜条目先按标题预认领（番外 / PICKUP / TOPIC / HISTORY / OP / ED）
    _preclaim(playlist, ocr_rows, result, taken)

    # 1. 主榜：名次直配（候选排除非主榜小节 / 别段角标的行，标题对不上不硬配）
    by_rank: Dict[int, List[dict]] = {}
    for row in ocr_rows:
        number = rank_number(row.get("本周"))
        if number is not None:
            by_rank.setdefault(number, []).append(row)
    blocked_rows: set = set()
    main_rank_items: Dict[int, int] = {}
    for item in playlist:
        if _is_main_item(item):
            number = rank_number(item.get("rank"))
            if number is not None:
                main_rank_items[number] = main_rank_items.get(number, 0) + 1
    for index, item in enumerate(playlist):
        if not _is_main_item(item):
            continue
        number = rank_number(item.get("rank"))
        candidates = [row for row in by_rank.get(number, [])
                      if id(row) not in taken and _row_is_main_section(row)]
        if not candidates:
            continue
        # 先只看「没有别段角标」的卡；都被画面误标了角标（#61 主榜第 2 名被贴 OP）
        # 再放宽到带角标的卡，但标题对不上的仍然不配，交给标题兜底 / 留空。
        picked = _best_main_row(item, [row for row in candidates
                                       if not _row_foreign_badge(row)])
        if picked is None:
            picked = _best_main_row(item, candidates)
        if picked is not None:
            result[index] = [picked]
            taken.add(id(picked))
            if not str(picked.get("得点") or "").strip():
                # 名次卡被拆成「标题一模一样但没数字」和「标题多出版式词但读到数字」两张时
                # （#67 的 m.u.），上面会挑标题更干净的那张；这里把同名列那张的数字并进来。
                siblings = [row for row in candidates
                            if id(row) != id(picked)
                            and str(row.get("得点") or "").strip()
                            and not _row_foreign_badge(row)
                            and _title_agrees(item, row)]
                if len(siblings) == 1:
                    for name in ("得点", "再生", "评论", "收藏", "点赞",
                                 "评论权重", "收藏权重", "再生权重"):
                        value = siblings[0].get(name)
                        if value and not str(picked.get(name) or "").strip():
                            picked[name] = value
                    taken.add(id(siblings[0]))
                    record("adopted", {"rank": number,
                                       "title": item.get("title") or item.get("raw_title") or "",
                                       "row": siblings[0].get("曲名") or ""})
            continue
        # 用户 2026-12-05（#67 复盘）：标题核对不过时先不硬配；但如果这个名次在主榜里
        # 只对应这一条播放列表条目、同名列又只有这一张卡（且卡上有数字），就认它——
        # #67 的 6/8/11/19/20 名被读成 `m.u.` / `11話 ｢氷河期｣` / `空` / `ヨーグルト` /
        # `spiritus`，标题核对拦下后数字整行丢掉，用户每次都要手补。
        if (main_rank_items.get(number, 0) == 1):
            numbered = [row for row in candidates
                        if str(row.get("得点") or "").strip()
                        and not _row_foreign_badge(row)]
            if len(numbered) == 1:
                picked = numbered[0]
                result[index] = [picked]
                taken.add(id(picked))
                record("adopted", {"rank": number,
                                   "title": item.get("title") or item.get("raw_title") or "",
                                   "row": picked.get("曲名") or ""})
                continue
        for row in candidates:
            blocked_rows.add(id(row))
            record("blocked", {"rank": number,
                               "title": item.get("title") or item.get("raw_title") or "",
                               "row": row.get("曲名") or ""})

    # 主榜里还没配上的，退回标题匹配（卡片没读到名次 / 名次读花的情况）
    for index, item in enumerate(playlist):
        if index in result or not _is_main_item(item):
            continue
        pool = [row for row in ocr_rows
                if id(row) not in taken and _row_is_main_section(row)
                and not _row_foreign_badge(row) and _title_agrees(item, row)]
        if not pool:
            continue
        scored = sorted(((_pair_score(item, row), row) for row in pool),
                        key=lambda pair: -pair[0])
        if scored and scored[0][0] >= MATCH_MIN:
            result[index] = [scored[0][1]]
            taken.add(id(scored[0][1]))

    # 2. 其余段：段内名次优先一对一，再段内最优标题一对一
    for group, members in _section_groups(playlist).items():
        todo = [index for index in members if index not in result]
        pool = [row for row in ocr_rows if id(row) not in taken]
        if not todo or not pool:
            continue
        # 2a. 段内名次优先：番外段内名次 1..11 唯一，番外 2 / 3 / 4 位整体错一位就靠它
        ranked = [index for index in todo
                  if rank_number(playlist[index].get("rank")) is not None]
        if ranked:
            rows_by_rank: Dict[int, List[dict]] = {}
            for row in pool:
                number = rank_number(row.get("本周"))
                if number is None or id(row) in blocked_rows:
                    continue
                hint = _row_group(row)
                if hint is not None and hint != group:
                    continue
                rows_by_rank.setdefault(number, []).append(row)
            items_by_rank: Dict[int, List[int]] = {}
            for index in ranked:
                items_by_rank.setdefault(rank_number(playlist[index].get("rank")), []).append(index)  # type: ignore[arg-type]
            for number in sorted(items_by_rank):
                row_pool = [row for row in rows_by_rank.get(number, [])
                            if id(row) not in taken]
                item_pool = [index for index in items_by_rank[number] if index not in result]
                if not row_pool or not item_pool:
                    continue
                weights = [[_pair_score(playlist[index], row) for row in row_pool]
                           for index in item_pool]
                for row_index, col_index in _max_weight_matching(weights):
                    item_index = item_pool[row_index]
                    row = row_pool[col_index]
                    if item_index in result or id(row) in taken:
                        continue
                    result[item_index] = [row]
                    taken.add(id(row))
                    record("rank_matched",
                           {"section": group, "rank": number,
                            "title": playlist[item_index].get("title")
                            or playlist[item_index].get("raw_title") or "",
                            "row": row.get("曲名") or ""})
        # 2b. 剩下的照旧：段内最优一对一（标题 + 名次一致性）
        todo = [index for index in members if index not in result]
        pool = [row for row in ocr_rows if id(row) not in taken]
        if not todo or not pool:
            continue
        weights = [[_pair_score(playlist[index], row) for row in pool] for index in todo]
        for row_index, col_index in _max_weight_matching(weights):
            score = weights[row_index][col_index]
            if score < MATCH_MIN:
                continue
            item_index = todo[row_index]
            row = pool[col_index]
            if item_index in result or id(row) in taken:
                continue
            result[item_index] = [row]
            taken.add(id(row))

    # 3. 同一首曲子的**第二张卡**（TOPIC / PICKUP 段那张没有号码、整页表那张有号码）
    #    要并进同一行（用户 2026-11-17 的朝食（あさ））。上面的最优一对一匹配只会挑一张，
    #    所以这里把「标题几乎一样、名次相同或行上没有名次」的剩余行补进来。
    #    用户 2026-12-03（#65）：**段也要一致** —— 番外的卡不能并进主榜条目（否则主榜
    #    第 6 名又被番外第 6 名顶掉），主榜的卡也不能并进番外条目。
    for index, targets in result.items():
        if not targets:
            continue
        item = playlist[index]
        want = rank_number(item.get("rank"))
        item_album = _item_album(item)
        key = _title_key(item.get("title") or item.get("raw_title") or "")
        primary = targets[0]
        # 用户 2026-12-03（#65）：主卡数字已经读全时还去并「第二张卡」，会把整页表的行
        # 并进来 —— `鳥の詩` 的 TOPIC 卡（本周 179、数字 77/65/15/0）就是这样被表里
        # 第 45 名的数字顶掉的（#65 重放里 01→02 快照可复现）。主卡齐了就不再并带数字的行。
        primary_complete = bool(str(primary.get("得点") or "").strip()
                                and str(primary.get("再生") or "").strip())
        for row in ocr_rows:
            if id(row) in taken:
                continue
            if _row_album(row) != item_album:
                continue                       # 跨段：不是同一张榜的卡
            other = _title_key(row.get("曲名") or "")
            if _score_of(key, other) < 0.8:
                continue
            got = rank_number(row.get("本周"))
            if got is not None and want is not None and got != want:
                continue                       # 另一首同名的曲子（不同名次），不能并
            if primary_complete and any(str(row.get(name) or "").strip()
                                        for name in ("得点", "再生")):
                continue                       # 主卡已读全，第二张卡的数字不再覆盖它
            targets.append(row)
            taken.add(id(row))
    return result


def _section_groups(items: Sequence[dict]) -> Dict[str, List[int]]:
    """把条目按段分组（只有非主榜的段）：`{"pickup": [...], "topic": [...], …}`。"""
    groups: Dict[str, List[int]] = {}
    for index, item in enumerate(items or []):
        key = _group_key(item)
        if not key:
            continue
        groups.setdefault(key, []).append(index)
    return groups


def _repair_numbers_from_twins(rows: List[dict], source_rows: Sequence[dict]) -> int:
    """同一首的画面行数字对不上公式时，用同名的另一行（能对上公式的）读数纠正。

    #67 的 Magnet（sm9721405）在整页表兜底阶段被星間飛行 的第 7 名数字顶掉、又混进了
    自己卡片那一行的再生数，最后 2022/171/160/16 反解出权重 9.56。整页表扫描出来的
    卡片行（137 / 216 / 171 / 6 / 2）其实也在，只是被对齐阶段合并丢了。这里在对齐之后
    按同名行补一次，优先用能对上公式的那一组数字。
    """
    if not rows:
        return 0
    twins: Dict[str, dict] = {}
    for row in source_rows or []:
        name = _title_key(str(row.get("曲名") or ""))
        if not name or not str(row.get("得点") or "").strip():
            continue
        if not _numbers_ok(row):
            continue
        twins.setdefault(name, row)
    fixed = 0
    for row in rows:
        if _numbers_ok(row):
            continue
        if not str(row.get("得点") or "").strip():
            continue
        twin = twins.get(_title_key(str(row.get("曲名") or "")))
        if twin is None:
            continue
        for name in ("得点", "再生", "评论", "收藏", "评论权重"):
            value = twin.get(name)
            if value:
                row[name] = value
        # 新音源 TOPIC 的 `本周` 是累计编号（Magnet 是 137），被读成主榜名次 7 时也一样纠正
        if str(row.get("角标") or "").strip() == "TOPIC":
            current = str(row.get("本周") or "").strip()
            better = str(twin.get("本周") or "").strip()
            if better.isdigit() and (not current.isdigit() or int(better) > int(current)):
                row["本周"] = better
        fixed += 1
    if fixed:
        logging.info("榜单：%d行的数字对不上公式，按同一首的另一次读数纠正", fixed)
    return fixed


def _numbers_ok(row: dict) -> bool:
    """这一行的四个数字能否按「得点 = 再生 + 评论×权重 + 收藏×20」对得上。"""
    try:
        score = int(str(row.get("得点") or "").replace(",", ""))
        view = int(str(row.get("再生") or "").replace(",", ""))
        comment = int(str(row.get("评论") or "").replace(",", ""))
        mylist = int(str(row.get("收藏") or "").replace(",", ""))
    except ValueError:
        return False
    weight_text = str(row.get("评论权重") or "").strip()
    try:
        weight = float(weight_text) if weight_text else 0.0
    except ValueError:
        return False
    if not 0.25 <= weight <= 1.4:
        return False
    return abs(score - (view + comment * weight + 20 * mylist)) <= 1.0


def _prefer_consistent_rows(rows: Sequence[dict]) -> List[dict]:
    """同一个视频出现两行时，留数字能对上公式的那一行（#67 的 Magnet）。

    #67 的 Magnet（sm9721405）在整页表兜底里被星間飛行 的第 7 名数字顶掉，
    同时卡片那一行（137 / 216 / 171 / 6 / 2）也在；两行 id 相同，公式只对得上卡片那行。
    以前按先来后到留了错的那行 → 页面里 Magnet 的得点变成 2022。这里按「公式对得上
    > 数字填得多」排序，留最好的那一行。
    """
    if not rows:
        return list(rows)
    best: Dict[str, Tuple[int, int, int, dict]] = {}
    order: List[str] = []
    for index, row in enumerate(rows):
        video_key = str(row.get("id") or "").strip() or str(row.get("视频ID") or "")
        if not video_key:
            video_key = "row-%d" % index
        filled = sum(1 for name in ("得点", "再生", "评论", "收藏")
                     if str(row.get(name) or "").strip())
        rank = -index
        score = (1 if _numbers_ok(row) else 0, filled, rank)
        key = video_key
        previous = best.get(key)
        if previous is None:
            best[key] = (score, row)
            order.append(key)
        elif score > previous[0]:
            best[key] = (score, row)
    return [best[key][1] for key in order]


_NUMBER_FIELDS = ("得点", "再生", "评论", "收藏", "评论权重", "收藏权重", "再生权重", "点赞")

# 这些备注是「本轮数字没通过校验」时自动写的；数字后来修好了就该清掉，否则用户会看到
# 假警告（#68 的番外 m.u. 就是例子）。
STALE_NOTE_FLAGS = ("数字与他行重复", "数字没通过校验", "数字互相矛盾")


def _strip_stale_notes(rows: Sequence[dict]) -> int:
    """数字已经能对上公式的行，删掉「校验失败 / 共用数字」那类过期备注。"""
    fixed = 0
    for row in rows or []:
        if not _numbers_ok(row):
            continue
        note = str(row.get("备注") or "").strip()
        if not note:
            continue
        parts = [part for part in note.split("；") if part.strip()]
        kept = [part for part in parts
                if not any(flag in part for flag in STALE_NOTE_FLAGS)]
        if len(kept) == len(parts):
            continue
        if kept:
            row["备注"] = "；".join(kept)
        else:
            row.pop("备注", None)
        fixed += 1
    return fixed


def _note_missing_main_numbers(rows: Sequence[dict]) -> int:
    """主榜行最后仍没读到数字 → 写一句明确的备注，别让用户猜为什么空着。"""
    added = 0
    for row in rows or []:
        if str(row.get("小节") or "").strip() or str(row.get("角标") or "").strip():
            continue
        if str(row.get("得点") or "").strip():
            continue
        note = str(row.get("备注") or "").strip()
        if "画面里没读到" in note:
            continue
        text = "画面里没读到这张卡的数字，请对照正片补"
        row["备注"] = f"{note}；{text}" if note else text
        added += 1
    return added



def _prune_topic_placeholders(rows: Sequence[dict], items: Sequence[dict]) -> int:
    """丢掉「既没 id 也没数字」的 TOPIC 占位行：#68 复盘。

    这类行是「新音源候选画面里没读到」时补的占位行，但同一首曲被读成两个曲名时
    （`自作音源で「ワールドイズマイン」カバー` / `World is mine`）会多补一行，补全阶段
    只能报「没找到稿件」。规则：同一名次已经有带数字的 TOPIC 行 → 这条是重复，丢；
    其余保留（画面里认出来的 TOPIC 曲即使不在播放列表候选里也不能丢，#66/#67 经验）。
    """
    numbered: Dict[int, dict] = {}
    for row in rows or []:
        if str(row.get("角标") or "").strip().upper() != TOPIC:
            continue
        if not str(row.get("得点") or "").strip():
            continue
        rank = rank_number(row.get("本周"))
        if rank is not None:
            numbered.setdefault(rank, row)
    kept: List[dict] = []
    dropped = 0
    for row in rows or []:
        if str(row.get("角标") or "").strip().upper() != TOPIC:
            kept.append(row)
            continue
        if str(row.get("id") or "").strip():
            kept.append(row)
            continue
        rank = rank_number(row.get("本周"))
        if rank is not None and rank in numbered:
            dropped += 1
            continue
        kept.append(row)
    if dropped:
        rows[:] = kept  # type: ignore[index]
    return dropped


def _topic_row_by_rank(rows: Sequence[dict], number: Optional[int]) -> Optional[dict]:
    """已经进表格的 TOPIC 行里，找「本周 = number」的那一行（用于把重复卡并进去）。"""
    if number is None:
        return None
    for row in rows or []:
        if str(row.get("角标") or "").strip().upper() != TOPIC:
            continue
        if rank_number(row.get("本周")) == number:
            return row
    return None


def _topic_candidate_matches(row: dict, items: Sequence[dict]) -> bool:
    """这张 TOPIC 卡是不是播放列表里的「新音源」候选（按标题粗略比）。"""
    title = str(row.get("曲名") or row.get("title") or "").strip()
    if not title:
        return False
    candidates = [item for item in items or [] if item.get("candidate") == TOPIC]
    return match_item([title], candidates, threshold=0.4) is not None


def align(rows: Sequence[dict], items: Sequence[dict], limit: int = 0) -> Tuple[List[dict], dict]:

    """把画面 OCR 的行对齐到播放列表 → `(新行, 统计)`。

    * `本周 / 小节 / 曲名 / id` 一律以播放列表为准；`角标` 优先用画面位置判出来的那个
      （见 `chart_recognize`），播放列表补 PICKUP 与「新音源」（TOPIC）；
    * 主榜按**名次**直配、其余段做**段内最优一对一匹配**（见 `assign()`）；
    * 对不上的 OCR 行丢掉（片头 / 宣传画面上的曲子就是这么消失的），但**已经按画面位置判成
      TOPIC 的行一定保留**（用户要求 TOPIC 全进表格）；
    * 播放列表里有、画面没读到数字的条目补一行（曲名 / id 齐全，数字空着）；
    * **HISTORY / OP / ED 一律不带数字**（用户 2026-12-02）。
    """
    ocr_rows = [row for row in rows or [] if isinstance(row, dict)]
    stat: Dict[str, object] = {"dropped": [], "missing": [], "kept_topic": [], "merged": 0,
                               "unread_topics": [], "badges_cleared": 0, "tail_badges": [],
                               # 2026-12-03（#65 复盘）：主榜名次直配被标题否决的行、段内名次配回的行
                               "blocked": [], "rank_matched": [],
                               # 2026-12-06（#68 复盘）：同一首 TOPIC 曲被读成两个曲名时并进已有行；
                               # 对不上播放列表、名次又落在主榜号的 TOPIC 卡是误读，直接丢
                               "merged_topic": 0, "dropped_topic": []}
    used: set = set()
    merged_rows: List[dict] = []
    history_seen = 0
    tail_badges = _tail_op_ed(items or [])
    if tail_badges:
        stat["tail_badges"] = [tail_badges[index] for index in sorted(tail_badges)]
        logging.info("榜单：播放列表尾部有%d条没有标注的曲子，按顺序补成%s（画面读不到"
                     "OPENING/ENDING NUMBER时才这么做）", len(tail_badges),
                     "/".join(str(name) for name in stat["tail_badges"]))
    plan = assign(items or [], ocr_rows, stat)
    if stat["blocked"]:
        logging.info("榜单：主榜按名次直配有%d张卡的标题与播放列表对不上，已跳过（不硬配）：%s",
                     len(stat["blocked"]),  # type: ignore[arg-type]
                     "、".join("%s↔%s" % (str(entry.get("title") or "?"),
                                          str(entry.get("row") or "?"))
                              for entry in stat["blocked"]  # type: ignore[union-attr]
                              if isinstance(entry, dict)))
    if stat["rank_matched"]:
        logging.info("榜单：%d行按段内名次配回（番外等段内名次唯一，标题读花也能对上）",
                     len(stat["rank_matched"]))  # type: ignore[arg-type]
    for index, item in enumerate(items or []):
        if not wanted(item, limit):
            continue
        item = dict(item)
        if index in tail_badges and not item.get("badge"):
            item["badge"] = tail_badges[index]
            item["rank"] = tail_badges[index]
        targets = plan.get(index) or []
        if not targets and not must_have(item):
            continue
        row = _merge_rows(targets) if targets else {}
        for target in targets:
            used.add(id(target))
        if len(targets) > 1:
            stat["merged"] = int(stat["merged"]) + 1        # type: ignore[call-overload]
        row["_序"] = str(index)                            # 播放列表顺序＝画面出现顺序
        title = item.get("title") or item.get("raw_title") or str(row.get("曲名") or "")
        row["曲名"] = title
        row["id"] = str(item["video_id"])
        row["raw_title"] = item.get("raw_title") or str(row.get("raw_title") or title)
        vocalist = str(row.get("歌姬") or "").strip() or item.get("vocalist") or ""
        if vocalist:
            row["歌姬"] = vocalist
        if item.get("section") == EXTRA:
            row["小节"] = EXTRA
            if item.get("rank"):
                row["本周"] = str(item["rank"])
            if str(row.get("角标") or "").strip():
                # 番外榜没有 PICKUP / TOPIC / OP / ED 这些角标；画面读花或位置窗口误判时留着
                # 会让这张卡带上绿边 / 粉边（用户 2026-11-19 的 #61 番外第 4 名就是这样）。
                stat["badges_cleared"] = int(stat["badges_cleared"]) + 1  # type: ignore[call-overload]
                row.pop("角标", None)
        elif item.get("section") == MMD:
            # 用户 2026-12-04（#66）：MMD杯在影片里是番外之后独立的一节，行带 TOPIC 绿角标
            # （站点先例：`=== TOPIC(第9回MMD杯) ===` 段里的行写 `color=#01BB00` 与
            # `bottom-column={{color|#01BB00|T O P I C}}`）。名次在段内独立编号 1..N。
            row["小节"] = MMD
            if item.get("rank"):
                row["本周"] = str(item["rank"])
            row["角标"] = TOPIC
        else:
            row.pop("小节", None)
            if item.get("rank"):
                row["本周"] = str(item["rank"])
            elif item.get("badge") == HISTORY:
                # 播放列表只写「ヒストリー」没写第几位时（第 61 期）按出现顺序补号。
                # **一律重编**：`_borrow_ranks()` 可能先把整页表的名次借了过来
                # （炉心融解被借成 218），这里以播放列表顺序为准。
                history_seen += 1
                row["本周"] = str(history_seen)
            badge = str(row.get("角标") or "").strip().upper()
            if item.get("badge"):
                row["角标"] = item["badge"]
            elif item.get("candidate") == TOPIC and badge in ("", TOPIC):
                # 播放列表「新音源」段 = 影片里的 TOPIC 段（用户 2026-11-17 确认）；
                # 画面没读到也先标 TOPIC 占一行，名次空着等补（以前没画面就整首丢掉）。
                row["角标"] = TOPIC
            elif badge in SEQUENCE_LABELS:
                # OP / ED / HISTORY 只属于播放列表里那几条；普通名次行带着它们会被
                # `sort_rows()` 排到整页最前面、还会让 `missing_ranks()` 以为缺号
                # （用户 2026-11-19 的 #61：主榜第 2 名被贴了 OP）。
                stat["badges_cleared"] = int(stat["badges_cleared"]) + 1  # type: ignore[call-overload]
                row.pop("角标", None)
        badge = str(row.get("角标") or "").strip().upper()
        if badge in SEQUENCE_LABELS:
            # 用户 2026-12-02：OP / ED / HISTORY 在条目里只写曲名与 id，**不写数字**。
            # 以前这几行会带上「借」来的名次数字（#63 的 HISTORY 段抢了主榜
            # `ぽっぴっぽー` 那条 826/291/16/26），条目里就成了胡乱的数据。
            _clear_numbers(row)
        if not str(row.get("本周") or "").strip():
            row.pop("本周", None)
            stat["missing"].append(title)                 # type: ignore[union-attr]
            if item.get("candidate") == TOPIC and not targets:
                # 候选曲画面里没读到：名次空着进表格，备注提醒手填（用户 2026-11-17）
                existing = str(row.get("备注") or "").strip()
                note = "TOPIC名次没读到，请手填"
                row["备注"] = f"{existing}；{note}" if existing else note
                stat["unread_topics"].append(title)       # type: ignore[union-attr]
            elif item.get("section") == MMD and not targets:
                # 用户 2026-12-04（#66）：MMD杯是独立一段，名次读不到也先占一行，
                # 不能让整段又消失。
                existing = str(row.get("备注") or "").strip()
                note = "MMD杯名次没读到，请手填"
                row["备注"] = f"{existing}；{note}" if existing else note
                stat["unread_topics"].append(title)       # type: ignore[union-attr]
        merged_rows.append(row)
    # 用户 2026-12-05（#67 复盘）：主榜卡片标题和播放列表标题读花时（`11話 ｢氷河期｣` vs
    # `【少年と青】11話「氷河期」【MTG】`、`空` vs `「空」`、`ヨーグルト` vs
    # `【波音リツ】ヨーグルト【UTAUオリジナル】`），`assign()` 的标题核对会跳过这张卡，
    # 已生成的行只剩空数字（用户每次都要手补 6/8/11/19/20 这几行）。卡上的名次是对的，
    # 这里按「主榜名次」把没用上的卡并进来，只补空字段（曲名/id/名次仍以播放列表为准）。
    main_by_rank: Dict[int, dict] = {}
    for row in merged_rows:
        if str(row.get("小节") or "").strip() or _row_foreign_badge(row):
            continue
        rank = rank_number(row.get("本周"))
        if rank is not None and not str(row.get("得点") or "").strip():
            main_by_rank.setdefault(rank, row)
    detached: List[dict] = []
    if main_by_rank:
        unused_by_rank: Dict[int, List[dict]] = {}
        for row in ocr_rows:
            if id(row) in used or str(row.get("小节") or "").strip():
                continue
            if _row_foreign_badge(row):
                continue
            rank = rank_number(row.get("本周"))
            if rank is None or not str(row.get("得点") or "").strip():
                continue
            unused_by_rank.setdefault(rank, []).append(row)
        for rank, target in main_by_rank.items():
            pool = [row for row in unused_by_rank.get(rank, []) if id(row) not in used]
            if not pool:
                continue
            chosen: Optional[dict] = None
            for row in pool:
                if _title_agrees({"raw_title": target.get("raw_title") or target.get("曲名")},
                                 row):
                    chosen = row
                    break
            if chosen is None:
                continue
            for name in _NUMBER_FIELDS:
                value = chosen.get(name)
                if value and not str(target.get(name) or "").strip():
                    target[name] = value
            used.add(id(chosen))
            detached.append(target)
    if detached:
        logging.info("榜单：%d行的数字按同名列画面补（卡片标题读花，名次对得上，请核对）",
                     len(detached))  # type: ignore[arg-type]
    # 用户 2026-12-04（#66 复盘）：同一段里「同一名次」的多张卡只可能是一张卡被读花，
    # 但 `assign()` 的第二张卡要求标题相似度 ≥0.8（`ほめ春香 超陰乱` vs `超険乱` 会掉），
    # 结果带数字的那张被丢、只剩没数字的那张，还会因为带着 TOPIC 角标被下面当成
    # 「额外 TOPIC 曲」补成重复行（`MMD杯` 段 6 条变成 10 条）。这里按「段 + 名次」
    # 把没用上的同段行并进已经生成的行，只补空字段（曲名/段/名次不动）。
    by_rank: Dict[Tuple[str, int], dict] = {}
    for row in merged_rows:
        section = str(row.get("小节") or "").strip()
        if section not in (EXTRA, MMD):
            continue
        rank = rank_number(row.get("本周"))
        if rank is not None:
            by_rank.setdefault((section, rank), row)
    for row in ocr_rows:
        if id(row) in used:
            continue
        section = str(row.get("小节") or "").strip()
        if section not in (EXTRA, MMD):
            continue
        rank = rank_number(row.get("本周"))
        target = by_rank.get((section, rank)) if rank is not None else None
        if target is None:
            continue
        for name, value in row.items():
            if name in ("曲名", "小节", "本周") or not value:
                continue
            if not str(target.get(name) or "").strip():
                target[name] = value
        used.add(id(row))
        stat["merged"] = int(stat["merged"]) + 1        # type: ignore[call-overload]
    for row in ocr_rows:
        if id(row) in used:
            continue
        section = str(row.get("小节") or "").strip()
        if section in (EXTRA, MMD):
            # 同段同名的第二张卡已经并过了，剩下的就是没配上的同段行，直接丢
            stat["dropped"].append(str(row.get("曲名") or row.get("title") or ""))  # type: ignore
            continue
        if str(row.get("角标") or "").strip().upper() == TOPIC:
            # 用户 2026-12-06（#68 复盘）：同一首 TOPIC 曲被不同批读成两个曲名
            # （`自己音源に☆宿命☆を…` / `…☆歌を…`、`World is mine` / `ワールドイズマイン`）
            # 时，以前会给它再补一行 —— 多出来的行没有 id，补全阶段只能报「没找到稿件」。
            # 同一名次已经有 TOPIC 行时并进那一行；名次落在主榜号码里、又不是官方候选的，
            # 基本是把主榜卡片误读成 TOPIC，直接丢。
            number = rank_number(row.get("本周"))
            existing = _topic_row_by_rank(merged_rows, number)
            if existing is not None:
                for name in _NUMBER_FIELDS:
                    value = row.get(name)
                    if value and not str(existing.get(name) or "").strip():
                        existing[name] = value
                stat["merged_topic"] = int(stat["merged_topic"]) + 1   # type: ignore[call-overload]
                continue
            if (number is not None and number < 21
                    and not _topic_candidate_matches(row, items)):
                stat["dropped_topic"].append(str(row.get("曲名") or ""))  # type: ignore[union-attr]
                continue
            row.setdefault("_序", str(len(merged_rows) + 1000))
            merged_rows.append(row)
            stat["kept_topic"].append(str(row.get("曲名") or ""))   # type: ignore[union-attr]
            continue
        stat["dropped"].append(str(row.get("曲名") or row.get("title") or ""))  # type: ignore
    if stat["merged"]:
        logging.info("榜单：%d首曲子的多张卡片已并成一行（名次取有号码的那张）", stat["merged"])
    if stat["kept_topic"]:
        logging.info("榜单：按画面位置补进%d首TOPIC曲：%s", len(stat["kept_topic"]),
                     "、".join(str(name) for name in stat["kept_topic"]))
    if stat["badges_cleared"]:
        logging.info("榜单：按官方播放列表清掉%d行的角标（OP/ED/HISTORY只属于播放列表里那几条，"
                     "番外榜没有角标）", stat["badges_cleared"])
    if stat["dropped"]:
        logging.info("榜单：已丢弃%d行（不在官方播放列表里）：%s", len(stat["dropped"]),
                     "、".join(str(name) for name in stat["dropped"] if name) or "（无名）")
    if stat["missing"]:
        logging.info("官方列表还有%d首没在画面里读到数字：%s", len(stat["missing"]),
                     "、".join(str(name) for name in stat["missing"]))
    if stat["unread_topics"]:
        logging.info("榜单：%d首TOPIC候选画面里没读到名次，已先占一行等手填：%s",
                     len(stat["unread_topics"]),
                     "、".join(str(name) for name in stat["unread_topics"]))
    if stat["merged_topic"]:
        logging.info("榜单：%d张重复的TOPIC卡并进已有行（同一首被读成两个曲名）",
                     stat["merged_topic"])
    if stat["dropped_topic"]:
        logging.info("榜单：丢弃%d张对不上播放列表的TOPIC卡：%s",
                     len(stat["dropped_topic"]),  # type: ignore[arg-type]
                     "、".join(str(name) for name in stat["dropped_topic"]) or "（无名）")
    _repair_numbers_from_twins(merged_rows, rows)
    rows_out = _prefer_consistent_rows(merged_rows)
    empty_topics = _prune_topic_placeholders(rows_out, items)
    if empty_topics:
        logging.info("榜单：丢弃%d条多余的TOPIC占位行", empty_topics)
    stale = _strip_stale_notes(rows_out)
    if stale:
        logging.info("榜单：%d行的旧校验备注已清掉（数字现在已经对得上公式）", stale)
    unreadable = _note_missing_main_numbers(rows_out)
    if unreadable:
        logging.info("榜单：%d行主榜卡片画面里没读到数字，已在备注里说明", unreadable)
    return rows_out, stat


def _clear_numbers(row: dict) -> None:
    """把一行的得点/再生/评论/收藏/权重全清掉（OP / ED / HISTORY 用）。"""
    for name in ("得点", "再生", "评论", "收藏", "点赞",
                 "评论权重", "收藏权重", "再生权重"):
        row.pop(name, None)


def topic_candidates(items: Sequence[dict]) -> List[dict]:
    """播放列表里「新音源」段的条目（＝影片 TOPIC 段的候选）。"""
    return [item for item in items or [] if item.get("candidate") == TOPIC]


def match_item(titles: Sequence[str], items: Sequence[dict], threshold: float = MATCH_MIN
               ) -> Optional[dict]:
    """按曲名在一串播放列表条目里找最像的那条（补读新增 TOPIC 行时用来配 id）。"""
    best: Optional[dict] = None
    best_score = 0.0
    for title in titles:
        key = title_match_key(core_title(title))
        if not key:
            continue
        for item in items or []:
            other = title_match_key(core_title(item.get("title") or item.get("raw_title") or ""))
            score = _score_of(key, other)
            if score > best_score:
                best, best_score = item, score
    return best if best is not None and best_score >= threshold else None


def title_score(left: str, right: str) -> float:
    """两个**已归一化**标题的相似度（0～1），供别的模块比对曲名。"""
    return _score_of(left, right)


__all__ = ["playlist_url", "parse_playlist", "fetch_playlist", "fetch_playlist_ex", "align",
           "wanted", "must_have", "label_of", "topic_candidates", "match_item", "rank_number",
           "title_score",
           "MAIN", "EXTRA", "MMD", "PICKUP", "TOPIC", "HISTORY", "OP", "ED", "SEQUENCE_LABELS",
           "PLAYLIST_RETRIES", "PLAYLIST_BACKOFF", "RETRY_STATUS",
           "DROP", "MATCH_MIN", "MIN_ITEMS", "TAIL_LEN", "ANCHOR_TITLE_PREFIX"]

"""榜单条目的 nico 侧数据：榜单视频本身的元数据、按曲名找稿件、补齐每条的名次数据。

用户 2026-11-15 要求新增「生成榜单条目」功能（侧栏「刊」）。这一层只做**只读查询**，
不生成任何 wikitext（那是 `utils/chart_wikitext.py`）：

* `thumbinfo()` —— `ext.nicovideo.jp/api/getthumbinfo/<id>`（不需要登录、不受 Cloudflare 影响）
  给出标题 / 简介 / 投稿时间 / 时长 / 上传者 / 播放数 / 评论数 / 收藏数 / 标签；
* `search_videos()` —— niconico 官方快照搜索接口（`snapshot.search.nicovideo.jp`，JSON），
  一次带回 `contentId` / 标题 / 投稿时间 / 标签；**查无结果是 200 + `totalCount:0`**；
* `search_ids()` —— snapshot 优先，HTML 搜索页兜底。⚠️ nico 的 HTML 搜索在**查无结果时回 404**，
  这是「没有结果」不是故障，所以这里把 404 当空表、只写 DEBUG 日志（用户 2026-11-15 报的满屏 404）；
* `find_ranking_video()` —— 先读站上已有页面的 `|id`，再退到搜索，最后交给调用方问用户；
* `fill_row()` —— 给识别出来的一行补 `id` / `时间` / `P主` / `歌姬`：
  分级查询 + 打分（标题相似度、歌姬 tag、投稿时间窗），拿不准就留空让人填。

时间口径（用户 2026-11-15 定）：榜单页的 `|发布时间` 用 **UTC+8**，每条榜单的 `|时间`
用稿件 `first_retrieve` 的 **JST 原样**（实测 #52 / #813 两代页面都这么写）。
"""
import difflib
import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote

from utils import nicolog, user_dict, wiki_api
from utils.helpers import http_get
from utils.string import title_match_key

THUMBINFO_URL = "https://ext.nicovideo.jp/api/getthumbinfo/{}"
SEARCH_URL = "https://www.nicovideo.jp/search/{}"
WATCH_URL = "https://www.nicovideo.jp/watch/{}"
# 官方快照搜索（JSON）：`_sort` 是必填参数，缺了会 400 QUERY_PARSE_ERROR
SNAPSHOT_URL = "https://snapshot.search.nicovideo.jp/api/v2/snapshot/video/contents/search"
SNAPSHOT_FIELDS = ("contentId,title,startTime,viewCounter,commentCounter,mylistCounter,"
                   "lengthSeconds,tags")
# 官方 nvapi（删稿 / 非公開也返回）：投稿时间与**上传者名字**都在这里，用来补 `P主`
NVAPI_URL = "https://nvapi.nicovideo.jp/v1/videos?watchIds={}"
NVAPI_HEADERS = {"X-Frontend-Id": "6", "X-Frontend-Version": "0"}

REQUEST_TIMEOUT = 25
JST = timezone(timedelta(hours=9))
CST = timezone(timedelta(hours=8))
# 标题相似度：几乎一模一样就采信；前两名分差小于它就当「拿不准」
TITLE_CLEAR = 0.98
TITLE_MATCH_MIN = 0.75
# 用「短词 + 投稿时间窗」召回时的放宽阈值：窗口已经把候选压到几条，
# 这时 0.55 就足够认出来（`手描きP V` 这种 OCR 噪声到不了 0.75）
TITLE_LOOSE_MIN = 0.55
SCORE_GAP = 0.15
# 时间窗前后各留几天余量（`集計対象動画期間` 是投稿时间，跨周投稿也常见）
WINDOW_MARGIN_DAYS = 7
# 一行最多问几次搜索（每级 1 次请求，一行最多 5 次，免得几十行把接口打爆）
MAX_QUERIES = 5
# 每次搜索取多少条候选来打分（时间窗过滤后总量本来就少）
SEARCH_LIMIT = 20
# 长词逐级截短的长度（`GOMYWAY` 连写成一片时只能靠前缀捞；实测 `UTAU三人娘` 就够）
PREFIX_SIZES = (8, 6, 5, 4)

# 视频编号前缀：`sm` 是绝大多数，`nm`（旧投稿）/ `so`（旧渠道）也认
ID_RE = re.compile(r"\b((?:sm|nm|so)\d{4,})\b")
# `|id = 8763104` 这类只写数字的写法
BARE_ID_RE = re.compile(r"^\s*(\d{4,})\s*$")
# 上传者昵称尾巴上的 `(ID:12345)`
UPLOADER_ID_RE = re.compile(r"\s*\(ID:[^)]*\)\s*$")
# 简介里的「○集計期間：2009年11月1日0時～2009年11月8日0時」（#813 写成「○ 集計期間」换行再写
# 「　・UTAU ：2024年6月1日0時～…」），所以不要求「集計期間」紧跟其后，取出现的第一个区间。
PERIOD_RE = re.compile(
    r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*(\d{1,2})\s*時"
    r"\s*[～~〜\-—]\s*(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*(\d{1,2})\s*時")
# 简介拍平之后要断回来的位置（站上是「○…」一行一条、「PL:」/「バックナンバー」各起一行）。
# 站上这几个位置前面还空一行，`_BLANK_BEFORE` 里列出。
DESCRIPTION_BREAK_RE = re.compile(
    r"(?=○|PL[:：]|月刊|(?<!の)バックナンバー|UTAU情報交換所|K!!te Playlist|"
    r"週刊UTAUランキングまとめ|計算式\()")
BLANK_BEFORE = ("PL:", "PL：", "UTAU情報交換所", "K!!te Playlist", "週刊UTAUランキングまとめ")
# bilibili 搜索结果里的标题带 `<em class="keyword">` 高亮标记
PLAIN_TITLE_RE = re.compile(r"<[^>]+>")


@dataclass(frozen=True)
class ChartSpec:
    """一种榜单。以后加 V 榜 / 月刊就往 `CHARTS` 里加一项。"""
    key: str
    label: str                    # 界面上显示的名字（U榜）
    page_prefix: str              # 条目名前缀（周刊UTAU排行榜）
    search_term: str              # 站内搜索用的标题关键词（週刊UTAUランキング）
    kind: str                     # 导语里的「…的UTAU歌曲周刊」
    default_rule: str = "2008"    # 统计规则默认值

    def page_title(self, index: int) -> str:
        return f"{self.page_prefix}{index}"


CHARTS: Dict[str, ChartSpec] = {
    "utau": ChartSpec(key="utau", label="U榜", page_prefix="周刊UTAU排行榜",
                      search_term="週刊UTAUランキング", kind="UTAU歌曲周刊"),
}


# ---------------------------------------------------------------- 基础请求

def _get(url: str, timeout: float = REQUEST_TIMEOUT) -> str:
    """取一个站外页面/接口的正文（带浏览器 UA、走配置里的代理）。失败抛异常。"""
    response = http_get(url, use_proxy=True, retries=1, timeout=timeout)
    response.raise_for_status()
    return response.text or ""


def check_cancelled() -> None:
    """耗时循环里调一次：这一轮被用户放弃（清除对话记录 / 切功能）就抛 `RunCancelled`。

    放在 chart_nico 里是因为识别 / 抽帧 / 搜索都要用，而它们已经都依赖本模块；
    测试与终端模式下 `ui` 没启动，这里什么都不做。
    """
    try:
        from utils import ui
    except Exception:                             # noqa: BLE001 - 没有 ui 模块也不该崩
        return
    ui.check_run_cancelled()


def normalize_id(value: str) -> str:
    """`sm8763104` / `8763104` / 带网址的链接 → `sm8763104`（认不出返回空串）。"""
    text = str(value or "").strip()
    if not text:
        return ""
    match = ID_RE.search(text)
    if match:
        return match.group(1)
    match = BARE_ID_RE.match(text)
    if match:
        return f"sm{match.group(1)}"
    return ""


# ---------------------------------------------------------------- getthumbinfo

def _tag_text(xml: str, name: str) -> str:
    match = re.search(rf"<{name}>(.*?)</{name}>", xml, re.S)
    if not match:
        return ""
    text = match.group(1)
    text = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", text, flags=re.S)
    return _unescape(text).strip()


def _unescape(text: str) -> str:
    return (str(text or "").replace("&lt;", "<").replace("&gt;", ">")
            .replace("&quot;", '"').replace("&#039;", "'").replace("&apos;", "'")
            .replace("&amp;", "&"))


def parse_thumbinfo(xml: str, video_id: str = "") -> Optional[dict]:
    """`getthumbinfo` 的 XML → 字典；拿不到（削除 / 非公開）返回 None。"""
    text = str(xml or "")
    if 'status="ok"' not in text:
        return None
    date_jst = _parse_nico_date(_tag_text(text, "first_retrieve"))
    if date_jst is None:
        return None
    length = _parse_length(_tag_text(text, "length"))
    tags = [_unescape(tag) for tag in re.findall(r"<tag(?:\s[^>]*)?>(.*?)</tag>", text, re.S)]
    return {
        "id": _tag_text(text, "video_id") or video_id,
        "title": _tag_text(text, "title"),
        "description": _tag_text(text, "description"),
        "date_jst": date_jst,
        "date_utc8": date_jst.astimezone(CST),
        "length": length,
        "uploader": UPLOADER_ID_RE.sub("", _tag_text(text, "user_nickname")),
        "view": _int_or_zero(_tag_text(text, "view_counter")),
        "comment": _int_or_zero(_tag_text(text, "comment_num")),
        "mylist": _int_or_zero(_tag_text(text, "mylist_counter")),
        "tags": tags,
        "watch_url": _tag_text(text, "watch_url") or WATCH_URL.format(
            _tag_text(text, "video_id") or video_id),
    }


def _parse_nico_date(text: str) -> Optional[datetime]:
    text = str(text or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def _parse_length(text: str) -> int:
    """`23:34` / `1:02:03` → 秒数（认不出返回 0）。"""
    parts = [part for part in str(text or "").split(":") if part.isdigit()]
    if not parts:
        return 0
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + int(part)
    return seconds


def _int_or_zero(text: str) -> int:
    digits = re.sub(r"[^\d]", "", str(text or ""))
    return int(digits) if digits else 0


def thumbinfo(video_id: str) -> Optional[dict]:
    """按编号取视频元数据（`sm` / `nm` / `so` 都认，纯数字也认）。"""
    identifier = normalize_id(video_id)
    if not identifier:
        return None
    try:
        return parse_thumbinfo(_get(THUMBINFO_URL.format(identifier)), identifier)
    except Exception as e:                       # noqa: BLE001 - 网络问题一律当「取不到」
        # 只记 DEBUG：一次补全要问几十个稿件，全部 warning 会把日志页刷满
        # （用户 2026-11-15 报的就是满屏失败）；真正要紧的由调用方汇总成一行。
        logging.debug("取%s的niconico元数据失败：%s", identifier, e)
        return None


def deleted_thumbinfo(video_id: str) -> Optional[dict]:
    """削除 / 非公開 的稿件：用 nicolog 把元数据拿回来（形状与 `thumbinfo()` 一致）。

    用户 2026-11-16 指出「尝试通过 nicolog 获取」：`sm8752783`（#53 番外 3 位）在
    `getthumbinfo` 里是 `DELETED`，但 nicolog 仍留著 2009-11-09 的记录，連説明都有
    （「元ネタは…sm3787346」）—— 有了它，时间与「翻唱」都能照常填。

    nicolog 给的是**东八区**墙钟，这里换回 JST，保证「时间」列与站上一致。
    """
    identifier = normalize_id(video_id)
    if not identifier:
        return None
    try:
        record = nicolog.fetch(identifier) or nicolog.fetch_nvapi(identifier)
    except Exception as e:                       # noqa: BLE001 - 网络问题一律当「取不到」
        logging.debug("取%s的nicolog记录失败：%s", identifier, e)
        return None
    if record is None or not getattr(record, "available", False):
        return None
    moment = getattr(record, "uploaded_cn", None)
    if moment is None:
        return None
    date_jst = (moment + timedelta(hours=1)).replace(tzinfo=JST)
    logging.info("稿件%s已被削除，改用nicolog的记录（投稿%s）",
                 identifier, format_row_time(date_jst))
    return {
        "id": identifier,
        "title": record.title,
        "description": record.description,
        "date_jst": date_jst,
        "date_utc8": moment,
        "length": 0,
        "uploader": record.uploader,
        "view": int(record.views or 0),
        "comment": int(record.comments or 0),
        "mylist": int(record.mylists or 0),
        "tags": [],
        "watch_url": WATCH_URL.format(identifier),
        "deleted": True,
    }


# ---------------------------------------------------------------- 站内搜索

def parse_search_ids(html: str, limit: int = 8) -> List[str]:
    """搜索页 HTML 里的稿件编号（按出现顺序、去重）。"""
    found: List[str] = []
    for match in ID_RE.finditer(str(html or "")):
        identifier = match.group(1)
        if identifier not in found:
            found.append(identifier)
        if len(found) >= limit:
            break
    return found


def _start_time(text: str) -> Optional[datetime]:
    value = str(text or "").strip()
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def parse_snapshot(payload: dict) -> List[dict]:
    """快照搜索接口的 JSON → 候选列表（`{id, title, date_jst, view, comment, mylist, tags}`）。"""
    items = ((payload or {}).get("data") or []) if isinstance(payload, dict) else []
    found: List[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        identifier = str(item.get("contentId") or "").strip()
        if not identifier:
            continue
        tags = str(item.get("tags") or "")
        found.append({
            "id": identifier,
            "title": str(item.get("title") or ""),
            "date_jst": _start_time(item.get("startTime")),
            "view": _int_or_zero(item.get("viewCounter")),
            "comment": _int_or_zero(item.get("commentCounter")),
            "mylist": _int_or_zero(item.get("mylistCounter")),
            "tags": [tag for tag in tags.split() if tag],
        })
    return found


def search_videos(keyword: str, targets: str = "title", limit: int = 10,
                  window: Tuple[Optional[datetime], Optional[datetime]] = (None, None)
                  ) -> List[dict]:
    """用 niconico 官方快照搜索接口搜稿件 → 候选列表（失败返回空表，不抛异常）。

    实测（2026-11-15）：`q=【UTAU連続音】Lilium　【重音テト】` 只回 1 条、正是 `sm8673630`，
    还带回 `startTime=2009-11-01T02:39:15+09:00`（就是砖块里的 `|时间`）。
    查无结果时接口是 **HTTP 200 + `totalCount: 0`**，不像网页搜索那样 404。

    `window` 是这一期的投稿时间窗（`集計対象動画期間`）：加上 `filters[startTime]` 之后
    候选会从几百条缩到几条，短关键词也能用 —— 实测 `UTAU三人娘`（窗口内）只剩 1 条、
    正是要的那首；`オービタル` 只剩 2 条。
    """
    keyword = str(keyword or "").strip()
    if not keyword:
        return []
    params = {"q": keyword, "targets": targets or "title", "fields": SNAPSHOT_FIELDS,
              "_sort": "-viewCounter", "_limit": max(1, int(limit or 10)),
              "_context": "vocawiki-chart"}
    start, end = window or (None, None)
    if start is not None:
        params["filters[startTime][gte]"] = (start - timedelta(days=WINDOW_MARGIN_DAYS)
                                             ).isoformat()
    if end is not None:
        params["filters[startTime][lte]"] = (end + timedelta(days=WINDOW_MARGIN_DAYS)
                                             ).isoformat()
    try:
        response = http_get(SNAPSHOT_URL, use_proxy=True, params=params, retries=1,
                            timeout=REQUEST_TIMEOUT)
    except Exception as e:                       # noqa: BLE001 - 搜不到就当没有
        logging.debug("快照搜索「%s」失败：%s", keyword, e)
        return []
    if response.status_code != 200:
        logging.debug("快照搜索「%s」返回%s", keyword, response.status_code)
        return []
    try:
        payload = response.json()
    except ValueError:
        logging.debug("快照搜索「%s」返回的不是JSON", keyword)
        return []
    return parse_snapshot(payload)


def search_ids(keyword: str, limit: int = 8) -> List[str]:
    """按关键词搜 niconico → 稿件编号候选（快照接口优先，HTML 搜索页兜底）。

    ⚠️ HTML 搜索页**查无结果时回 404**（实测 `zzzzqqqqxxx` 每次 404、`Lilium` 每次 200），
    那是「没有结果」而不是故障 —— 只写 DEBUG，绝不 warning（用户 2026-11-15 报的满屏 404）。
    """
    keyword = str(keyword or "").strip()
    if not keyword:
        return []
    found = [item["id"] for item in search_videos(keyword, limit=limit)]
    if found:
        return found[:limit]
    try:
        html = _get(SEARCH_URL.format(quote(keyword, safe="")))
    except Exception as e:                       # noqa: BLE001
        status = getattr(getattr(e, "response", None), "status_code", 0)
        if status == 404:
            logging.debug("niconico没有「%s」的结果", keyword)
        else:
            logging.debug("搜索niconico「%s」失败：%s", keyword, type(e).__name__)
        return []
    return parse_search_ids(html, limit)


def _similar(left: str, right: str) -> float:
    """两段文本的相似度（NFKC + 去空白标点后的包含关系与长度比）。"""
    import difflib

    left_key, right_key = title_match_key(left), title_match_key(right)
    if not left_key or not right_key:
        return 0.0
    if left_key == right_key:
        return 1.0
    if left_key in right_key or right_key in left_key:
        return 0.9
    return difflib.SequenceMatcher(None, left_key, right_key).ratio()


def best_match(title: str, candidates: Sequence[str], threshold: float = 0.55) -> Optional[dict]:
    """在候选编号里挑**标题最像**的那一条（返回它的 `thumbinfo`，都不像返回 None）。"""
    scored: List[Tuple[float, dict]] = []
    for identifier in candidates:
        info = thumbinfo(identifier)
        if info is None:
            continue
        scored.append((_similar(title, info.get("title") or ""), info))
        if scored[-1][0] >= 0.99:                 # 一模一样就不用再看后面的
            break
    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    return scored[0][1] if scored[0][0] >= threshold else None


# ---------------------------------------------------------------- 榜单视频

def parse_index(title: str) -> int:
    """标题里的期数（`週刊UTAUランキング　#52` → 52；认不出返回 0）。"""
    match = re.search(r"#\s*(\d{1,4})", str(title or ""))
    return int(match.group(1)) if match else 0


def page_video_id(spec: ChartSpec, index: int) -> str:
    """站上已有这一期时它的 `|id`（没有这一页 / 没写 `|id` 都返回空串）。"""
    try:
        text = wiki_api.fetch_pages_text([spec.page_title(index)]).get(spec.page_title(index), "")
    except Exception as e:                       # noqa: BLE001 - 查不到就当没有
        logging.info("读站上「%s」失败：%s", spec.page_title(index), e)
        return ""
    match = re.search(r"\|\s*id\s*=\s*([^\n|}]*)", text or "")
    return normalize_id(match.group(1)) if match else ""


def find_ranking_video(spec: ChartSpec, index: int) -> Tuple[str, str]:
    """定位某一期的榜单视频 → `(编号, 来源说明)`；找不到返回 `("", "")`。

    顺序：站上已有页面的 `|id` → 快照搜索（标题里带 `#期数` 的那条）→ HTML 搜索 → 放弃
    （由调用方问用户要链接，用户 2026-11-15 选的兜底）。
    """
    identifier = page_video_id(spec, index)
    if identifier:
        return identifier, "站上已有页面"
    for candidate in search_videos(f"{spec.search_term} #{index}", limit=10):
        if parse_index(candidate.get("title") or "") == int(index):
            return candidate["id"], "niconico搜索"
    for candidate in search_ids(f"{spec.search_term} #{index}", limit=10):
        info = thumbinfo(candidate)
        if info is None:
            continue
        if parse_index(info.get("title") or "") == index:
            return candidate, "niconico搜索"
    return "", ""


def page_bilibili(spec: ChartSpec, index: int) -> str:
    """站上这一期页面里写的 B站转载 BV 号（没有这一页 / 没写都返回空串）。"""
    title = spec.page_title(index)
    try:
        text = wiki_api.fetch_pages_text([title]).get(title, "")
    except Exception as e:                       # noqa: BLE001 - 查不到就当没有
        logging.debug("读站上「%s」失败：%s", title, e)
        return ""
    match = re.search(r"BilibiliVideo\s*\|\s*id\s*=\s*(BV[0-9A-Za-z]+)", text or "")
    return match.group(1) if match else ""


def parse_period(description: str) -> Tuple[str, str]:
    """简介里的「○集計期間」→ `(起始, 终止)`，格式与站上一致（`2009年11月08日 00:00`）。

    注意这是**集計期間**（题头的 `|起始时间` / `|终止时间`），不是「集計対象動画期間」。
    """
    match = PERIOD_RE.search(str(description or ""))
    if not match:
        return "", ""
    start = _datetime_jst(match.group(1), match.group(2), match.group(3), match.group(4))
    end = _datetime_jst(match.group(5), match.group(6), match.group(7), match.group(8))
    if not start or not end:
        return "", ""
    return _format_cn(start), _format_cn(end)


def parse_target_period(description: str) -> Tuple[Optional[datetime], Optional[datetime]]:
    """简介里的「○集計対象動画期間」→ `(起, 止)`（JST）；没有就用「○集計期間」。"""
    text = str(description or "")
    marker = re.search(r"集計対象動画期間", text)
    if marker:
        match = PERIOD_RE.search(text, marker.end())
        if match:
            return (_datetime_jst(match.group(1), match.group(2), match.group(3), match.group(4)),
                    _datetime_jst(match.group(5), match.group(6), match.group(7), match.group(8)))
    match = PERIOD_RE.search(text)
    if not match:
        return None, None
    return (_datetime_jst(match.group(1), match.group(2), match.group(3), match.group(4)),
            _datetime_jst(match.group(5), match.group(6), match.group(7), match.group(8)))


def _datetime_jst(year, month, day, hour) -> Optional[datetime]:
    try:
        return datetime(int(year), int(month), int(day), int(hour), tzinfo=JST)
    except (TypeError, ValueError):
        return None


def _format_cn(value: datetime) -> str:
    return f"{value.year}年{value.month:02d}月{value.day:02d}日 {value.hour:02d}:{value.minute:02d}"


def format_publish(value: datetime) -> str:
    """`发布时间` 的写法（UTC+8，站上 #52 就是 UTC+8）。"""
    return _format_cn(value.astimezone(CST))


def format_row_time(value: datetime) -> str:
    """每条榜单 `|时间` 的写法（JST 原样，与站上 #52 / #813 一致）。"""
    return value.astimezone(JST).strftime("%Y-%m-%d %H:%M")


def split_description(description: str) -> str:
    """把拍平的简介按站上的分行习惯拆开（`○…` / `PL:` / `バックナンバー` 各起一行）。

    站上 `PL:` / `UTAU情報交換所` / `K!!te Playlist` / `週刊UTAUランキングまとめ` 前面还空一行，
    这里一并还原（简介原文里的换行原样保留 —— 拍平的只是老投稿）。
    """
    text = str(description or "").strip()
    if not text:
        return ""
    pieces = [piece.strip("\u3000\n") for piece in DESCRIPTION_BREAK_RE.split(text)]
    pieces = [piece for piece in pieces if piece.strip()]
    if len(pieces) <= 1:
        return text
    result = pieces[0]
    for piece in pieces[1:]:
        separator = "\n\n" if piece.startswith(BLANK_BEFORE) else "\n"
        # 原文里本来就有换行（新版投稿）时别再插一次
        result = result.rstrip("\n") + separator + piece
    return result


# ---------------------------------------------------------------- 曲名清洗

# 视频标题里的 `【…】` 段（`【UTAU連続音】Lilium　【重音テト】` 里两段都不是曲名）
SONG_BRACKET_RE = re.compile(r"【[^】]{0,60}】")
SPACE_RE = re.compile(r"[ \u3000]+")
# 整句被一对引号包住（`『炉心融解(Hard-R.K.mix)』`）→ 去掉那对引号；**只处理整句**，
# 句内的 `『』` 是标题的一部分（`和音マコで『ワールドイズマイン』` 不动）。
WRAPPED_QUOTES = {("『", "』"), ("「", "」")}
# 「这是翻唱」的记号：`～カバー～` / `(カバー)` / `【カバー】`（用户 2026-11-16 要求曲名里剥掉）。
# 只认被 ～ 或括号包起来的，`カバー曲` 这种不带标记的不动。
# 「这是翻唱」的记号：`～カバー～` / `(カバー)` / `(カバー曲)` / `「カバー曲」` / `【カバー】`
# （用户 2026-11-16 要求曲名里剥掉；2026-12-03 补上 `カバー曲` 与引号写法 —— #64 的
#  `夢音リアト(ボウネリアト) - ロミオとシンデレラ 「カバー曲」` 尾巴不清掉就切不出曲名）。
# 只认被 ～ / 括号 / 引号包起来的，`カバー曲` 这种不带标记的不动。
COVER_TOKEN_RE = re.compile(r"[～~]\s*カバー\s*[～~]"
                            r"|[（(【\[]\s*カバー(?:曲)?\s*[）)】\]]"
                            r"|[『「]\s*カバー(?:曲)?\s*[』」]")
# `「 X 」/歌姬`：斜杠前是引号包住的曲名、后面是歌姬（用户 2026-11-19 的 #61 第 5 名）
SLASH_TITLE_RE = re.compile(r"^\s*[『「]\s*(?P<title>[^』」]{1,60}?)\s*[』」]\s*[／/]\s*(?P<rest>.+)$")
# `前缀「X」（歌姬）`：引号里是整首曲名、后面括号里是歌姬
QUOTED_SONG_RE = re.compile(r"^[^『「]{0,16}[『「](?P<title>[^』」]{2,60})[』」]\s*[（(][^（()）]{1,40}[）)]$")
# 句内只剩一个 `『X』`、前缀是「…N人で」时取 `X`（`UTAU娘8人で『テトテト☆…』`）；
# `和音マコで『ワールドイズマイン』` 这种前缀没有人数的不动（站上的曲名就是整串）
ONE_BRACKET_RE = re.compile(r"^[^『]{0,12}?\d+\s*人で\s*[『](?P<title>[^』]{2,60})[』]\s*$")
# `A×B・X`：左边是歌姬组合，右边才是曲名（`teto kasane×komemitsu・時の足音`）
VOCALIST_MIX_RE = re.compile(r"^[^\n・]{0,40}[×][^\n・]{0,40}・(?P<title>[^\n・]{2,80})$")
# `Xの「Y」`：`Mac音ナナの「ナナ ナナ★ナイトフィーバー」` → `ナナ ナナ★ナイトフィーバー`
NO_QUOTED_RE = re.compile(r"^[^『「]{1,24}?の\s*[『「](?P<title>[^』」]{2,60})[』」]\s*$")
# `A - B`：左边是英字 / 假名歌手名（`Kurumi Reita - Melt` → `Melt`）。
# 连字符**两侧都要有空格**才算这种版式 —— `LEVEL5-Judgelight-` /
# `Double-Action SWORD-FORM` 是曲名本身，不能切（用户 2026-12-03 的 #64）。
DASH_TITLE_RE = re.compile(r"^(?P<left>[A-Za-z][A-Za-z0-9_.·\s]{1,30}?)\s+[-–—]\s+"
                           r"(?P<title>[^\s\-–—][^\n]{1,60})$")
# `A配布／B（…カバー）`：左边是音源配布说明、`／` 右边才是曲名
# （#64：`波音リツ"強"連続音配布／ラビリンス（鏡音リン曲カバー）` → `ラビリンス`）
HAIFU_SLASH_RE = re.compile(r"^[^\n／/]{1,48}?配布\s*[／/]\s*(?P<title>[^\n（()）]{1,80}?)"
                            r"(?:\s*[（(][^（()）]{1,60}[）)])?\s*$")
# `A：オリジナル曲：B`（#64：`和音マコ：オリジナル曲：デリュージョン・ガール`）
COLON_ORIGINAL_RE = re.compile(r"^[^\n：:]{1,48}[：:]\s*(?:オリジナル曲|オリジナル)\s*[：:]\s*"
                               r"(?P<title>[^\n]{2,80})$")
# 整串以 `オリジナル曲「B」` 开头（#64：`オリジナル曲「春歌終灯」` → `春歌終灯`）；
# `ORIGINAL_QUOTED_RE` 要求前面还有歌手名，这里管没有前缀的写法。
ORIGINAL_LEAD_QUOTED_RE = re.compile(r"^(?:オリジナル曲|オリジナル)\s*[『「]"
                                     r"(?P<title>[^』」]{2,80})[』」]\s*(?:【[^】]*】)?\s*$")
# `A「B」【…】`：引号里是曲名（#64：`リツ「食らえ‥ストロング・ヴォイス・マテリアル！！」`）
# `A「B」【…】`：引号里是曲名（#64：`リツ「食らえ‥ストロング・ヴォイス・マテリアル！！」`）。
# 前缀限制为**短且无空格**的名字（歌姬名一般 2～6 字）：`スペースたこルカ伝説 宇宙編「たことの遭遇」`
# 这种「系列名 + 引号副标题」是站上原样的曲名，不能切（用户 2026-12-03 用真实 #64 标题切坏的回归）。
NAME_QUOTED_RE = re.compile(r"^[^\n『「【\]\s]{1,6}[「](?P<title>[^」]{2,80})[」]"
                            r"\s*(?:【[^】]*】\s*)*$")
# `Aが「B」歌ってもらった`（#64：`三舟由一が「 トエト」歌ってもらった。` → `トエト`）
GA_KUTTE_MORATTA_RE = re.compile(r"^[^\n『「]{1,40}?が\s*「(?P<title>[^」]{1,80})」\s*"
                                 r"歌ってもらった[^\n]*$")
# `B『C』`：后半是翻唱歌姬名，只取前面的曲名（#64：
# `Magnet Shot.ver『霧音ニズx光音ツヒ』` → `Magnet Shot.ver`）。
# 引号前一个字是 で/が/に/を/の 时不切（`和音マコで『ワールドイズマイン』` 是站上的曲名）。
TITLE_QUOTED_TAG_RE = re.compile(r"^(?P<title>[^\n『「]{2,80}?)\s*[『「]"
                                 r"(?P<tag>[^』」]{1,80})[』」]\s*$")
# `A(…) - B`：左边是带括号的写法、右边才是曲名（#64：
# `夢音リアト(ボウネリアト) - ロミオとシンデレラ` → `ロミオとシンデレラ`）
PAREN_DASH_RE = re.compile(r"^[^\n]{1,60}?[（(][^（()）]{1,60}[）)]\s+[-–—]\s+"
                           r"(?P<title>[^\n]{2,80})$")
# `…でオリジナル曲：Y`（`和音マコでオリジナル曲：私と黒メガネと。`）
DE_ORIGINAL_RE = re.compile(r"^.{2,40}?で\s*(?:オリジナル曲|オリジナル)\s*[:：]\s*"
                            r"(?P<title>[^\n]{2,60})$")
# `Xオリジナル曲「Y」`（`テトミクリンレンオリジナル曲「星が弧を描くように」`）
ORIGINAL_QUOTED_RE = re.compile(r"^[^\n『「]{2,30}?(?:オリジナル曲|オリジナル)\s*[『「]"
                                r"(?P<title>[^』」]{2,60})[』」]\s*(?:【[^】]*】)?\s*$")
# `[UTAU]歌手名 曲名`：方括号里是引擎、接着是歌手、空格后才是曲名
BRACKET_ARTIST_RE = re.compile(r"^\[(?:UTAU|VOCALOID|ボカロ|VOICEROID)\]\s*"
                               r"(?P<artist>[^\s]{1,24})\s+(?P<title>[^\n]{2,60})$")
# 同一个句式但歌手名带空格（`[UTAU]犬音 へいわ 耳のあるロボットの唄`）
BRACKET_ENGINE_RE = re.compile(r"^\[(?:UTAU|VOCALOID|ボカロ|VOICEROID)\]\s*(?P<rest>[^\n]{2,80})$")
# `A×B／X`：左边是歌姬组合、`／` 右边才是曲名（`初音ミク×雪歌ユフ／向こう（オリジナル）`）
MIX_SLASH_RE = re.compile(r"^[^\n／/]{0,40}?[×ｘ][^\n／/]{0,40}?[／/]\s*"
                          r"(?P<title>[^\n／/]{1,80}?)\s*"
                          r"(?:[（(]\s*(?:オリジナル|カバー|新音源)\s*[）)])?\s*$")
# `X vo.Y`：曲名 + 空白 + `vo.` 歌姬（`水底　vo.初音ミク・根音ネネ`）
VO_RE = re.compile(r"^(?P<title>[^\n]{1,80}?)\s+[vVｖＶ][oOｏＯ][.．]\s*[^\n]{1,60}$")
# `Aが歌う『X』`（`ゆっくりが歌う『LEVEL5-Judgelight-』`）
GA_UTAU_RE = re.compile(r"^[^\n『「]{1,40}?が歌う\s*[『「](?P<title>[^』」]{1,80})[』」]\s*$")
# `Aで「X」`（`UTAU三人娘で「エレクトロワールド」`）。只认 `「」`：`和音マコで『ワールドイズマイン』`
# 是站上原样的曲名，不能切（既有用例盯着这一点）。
DE_QUOTED_RE = re.compile(r"^[^\n『「]{1,40}?で\s*「(?P<title>[^』」]{1,80})」\s*$")
# `Aに「X」を歌ってもらった`（`重音テトに「炉心融解」を歌ってもらった`）
NI_QUOTED_RE = re.compile(r"^[^\n『「]{1,30}?に\s*[『「](?P<title>[^』」]{1,80})[』」]\s*を?歌")
# `[歌姫]X[オリジナル]`（`[重音テト]アネモネの涙[オリジナル]`）—— 半角方括号包住的版式词
LEAD_TAG_RE = re.compile(r"^\[[^\[\]]{1,30}\]\s*(?P<title>[^\[\]]{1,80}?)\s*"
                         r"(?:\[[^\[\]]{0,24}\])?\s*$")
# 曲名尾部的噪声：`（一番のみ）`、`(ry 画質修正版`
TITLE_TAIL_NOISE_RES = (
    re.compile(r"\s*[（(]\s*(?:一番のみ|ワンコーラス|short|フル|full)\s*[）)]\s*$", re.I),
    # `Song of WING（紙芝居PV付）` / `初音ミクの消失-DEAD END- (修正版)`：版式附注，不是曲名
    # （用户 2026-12-02 的 #63）
    re.compile(r"\s*[（(]\s*(?:紙芝居\s*PV\s*付|修正版|リテイク|再うp|再投稿|高音質|"
               r"フルver\.?|full\s*ver\.?|オリジナル|新音源|カバー)\s*[）)]\s*$", re.I),
    re.compile(r"\s*\((?:ry)[^)]*\)?\s*.*$", re.I),
    re.compile(r"\s*・カバー\s*$"),
)
# 曲名尾部的**版式词**（视频排版说明，不是曲名的一部分）。用户 2026-12-03 的 #65 一次补齐：
#   `duet～カサネテ～ MMD版 short PV` → `duet～カサネテ～`
#   `Magnet full.ver『…』` → `Magnet`、`Bad Apple!! feat. nomico` → `Bad Apple!!`
#   `カンタレラ　歌わせてみた` → `カンタレラ`、`鳥の詩 じゃがりこＰアレンジVer` → `鳥の詩`
#   `重音テト×初音ミク　オリジナル曲「Alive」PV` 的尾巴 `PV`
# 单独一组是为了**不动** #63 / #64 那批盯着 `（一番のみ）` 的用例（见 `_strip_title_tail`）。
TITLE_LAYOUT_NOISE_RES = (
    # `short PV` / `full ver` 连写或空格分开都算
    re.compile(r"\s*(?:short|full|ロング|long)[\s.]*(?:pv|ｍｖ|mv)\s*$", re.I),
    re.compile(r"\s*(?:mmd\s*版|mmd版|mmd)\s*$", re.I),
    re.compile(r"\s*(?:pv|ｍｖ|mv)\s*$", re.I),
    re.compile(r"\s*full\s*\.?\s*ver\.?\s*$", re.I),
    # `鳥の詩 じゃがりこＰアレンジVer` / `…〇〇アレンジVer`（前面最多 20 字的编曲者名）
    re.compile(r"\s*[^\s（()）]{0,20}アレンジ\s*ver\.?\s*$", re.I),
    # `Bad Apple!! feat. nomico`（要求前面有空格，别把 `feat` 开头的曲名切坏）
    re.compile(r"\s+feat[.．]?\s*[^\n]+$", re.I),
    # `カンタレラ　歌わせてみた` / `…歌ってみた`。
    # ⚠️ 要求曲名和版式词之间**有空格**：`月読アイと月読ショウタに歌を歌わせてみた`
    # 是站上原样的曲名（#65 的真实行），不能因为结尾是「歌わせてみた」就切掉前半句。
    re.compile(r"\s+歌(?:って|わせて)みた\s*$"),
)
# 整段包在括号里的「引擎／歌姬／版权」版式说明（#65：`携帯写真（UTAU／卯想月レノ／オリジナル）`）。
# 只有括号里**同时有 `/` 或 `／`**、并且含引擎 / 版权词或一个已知歌姬时才整段剥 ——
# `少年期（ドラえもんのやつ）` 这种正常括注不能动。
TRAILING_BRACKET_RE = re.compile(r"\s*[（(](?P<inside>[^（()）]{1,80})[）)]\s*$")
# 组合括号里出现这些词就说明是版式说明（不要求歌姬表命中，快且稳）
LAYOUT_BRACKET_WORDS = ("UTAU", "ＵＴＡＵ", "VOCALOID", "ボカロ", "オリジナル", "カバー",
                        "新音源", "トークロイド", "歌ってみた", "歌わせてみた", "アレンジ",
                        "MMD", "PV", "MV")


def _unwrap_quotes(text: str) -> str:
    """`『X』` / `「X」`（整句只有这一对引号）→ `X`；否则原样返回。"""
    for opening, closing in WRAPPED_QUOTES:
        if len(text) > len(opening) + len(closing) \
                and text.startswith(opening) and text.endswith(closing) \
                and text.count(opening) == 1 and text.count(closing) == 1:
            return text[len(opening):-len(closing)].strip() or text
    return text


def clean_song_title(text: str) -> str:
    """视频标题 → 曲名。

    规则（都是用户逐轮定的）：

    1. 去掉 `【…】` 段 —— 站上 #52 第 1 名的标题是 `【UTAU連続音】Lilium　【重音テト】`，
       条目里只写 `Lilium`；整条都在括号里时保留原文，不让曲名变空；
    2. **整句**被一对 `『』` / `「」` 包住时去掉那对引号（`『炉心融解(Hard-R.K.mix)』`
       → `炉心融解(Hard-R.K.mix)`）；句内的 `『』`、`（）` 都是原文，不动；
    3. `～カバー～` / `(カバー)` / `【カバー】` 这类「这是翻唱」的记号剥掉
       （`Packaged ～カバー～ 再エンコ版` → `Packaged 再エンコ版`）；
    4. 下面这些「歌姬 + 曲名」混写取曲名（用户 2026-11-19 的 #61 第 5 / 10 / 18 名与番外 3、
       2026-12-02 的 #63、2026-12-03 的 #64）：
       `「 １ 」/春歌ナナ` → `1`、`UTAUオリジナル「風が吹いて、雲が晴れて」（欲音ルコ）`
       → `風が吹いて、雲が晴れて`、`teto kasane×komemitsu・時の足音` → `時の足音`、
       `UTAU娘8人で『テトテト☆ファイヤーエンドレスナイト』` → `テトテト☆…`。
       只在「取出来的曲名 ≥2 字」时才用，其余情况原样保留。

    洗法是**固定点**：反复洗到结果不再变化（最多 3 轮），保证
    `clean_song_title(clean_song_title(x)) == clean_song_title(x)`。单轮规则只会把标题
    变短或不变（不会变长），所以不会来回振荡；同时注意别把有意义的前缀越洗越短 ——
    `LEVEL5-Judgelight-` / `Double-Action SWORD-FORM` 里的连字符两侧没有空格，
    不是「歌手 - 曲名」的版式，必须原样保留（用户 2026-12-03 的 #64）。
    """
    cleaned = str(text or "").strip()
    if not cleaned:
        return ""
    for _round in range(3):                     # 固定点：一般 1~2 轮就稳定
        once = _clean_song_title_once(cleaned)
        if once == cleaned:
            break
        cleaned = once
    return cleaned


def _clean_song_title_once(text: str) -> str:
    """洗一遍曲名（`clean_song_title` 的固定点循环用它）。

    整串只有一对 `【…】` 时先拆括号再洗 —— 否则 `SONG_BRACKET_RE` 会把整串删空、
    后面只能原样保留原文（#64 的 `【和音マコ：オリジナル曲：デリュージョン・ガール】`）。
    拆开括号后**真的洗出了曲名**才用，洗不出来仍按原逻辑保留原文（`【歌ってみた】` 不动）。
    """
    raw = str(text or "").strip()
    if not raw:
        return ""
    inner = _unwrap_song_brackets(raw)
    if inner != raw:
        by_inner = _clean_song_title_text(inner)
        if by_inner != inner:
            return by_inner
    return _clean_song_title_text(raw)


def _clean_song_title_text(raw: str) -> str:
    """单轮清洗的主流程（去 `【…】` → 去整句引号 → 去翻唱记号 → 取曲名 → 去尾部噪声）。"""
    stripped = SPACE_RE.sub(" ", SONG_BRACKET_RE.sub(" ", raw)).strip() or raw
    stripped = _unwrap_quotes(stripped)
    without_cover = SPACE_RE.sub(" ", COVER_TOKEN_RE.sub(" ", stripped)).strip()
    trimmed = _trim_to_song_title(without_cover or stripped) or without_cover or stripped
    return _strip_title_tail(trimmed)


def _unwrap_song_brackets(text: str) -> str:
    """整串只有一对 `【…】` 时去掉那对括号；否则原样返回。"""
    raw = str(text or "").strip()
    if len(raw) > 2 and raw.startswith("【") and raw.endswith("】") \
            and raw.count("【") == 1 and raw.count("】") == 1:
        return raw[1:-1].strip() or raw
    return raw


def _strip_title_tail(text: str) -> str:
    """去掉曲名尾部的版式噪声（`（一番のみ）`、`(ry 画質修正版`、`・カバー`）。

    #65 起把「版式词」（`PV` / `MMD版` / `short PV` / `full.ver` / `feat. xxx` /
    `歌わせてみた` / `…アレンジVer`）和「（UTAU／歌姬／オリジナル）」组合括号也一起剥。
    这些只在**尾部**生效，反复剥到不变（最多 3 轮）—— 剥完常常会露出上一层的版式词
    （`…オリジナル曲「Alive」PV` 先掉 `PV`，下一轮才切得进 `オリジナル曲「Alive」`）。
    """
    raw = str(text or "").strip()
    for _round in range(3):                      # 可能连着好几段噪声
        before = raw
        for pattern in (*TITLE_TAIL_NOISE_RES, *TITLE_LAYOUT_NOISE_RES):
            raw = pattern.sub("", raw).strip()
        raw = _strip_layout_bracket(raw)
        if raw == before:
            break
    return raw or str(text or "").strip()


def _strip_layout_bracket(text: str) -> str:
    """剥掉尾部的「（UTAU／歌姬／オリジナル）」组合括号（#65：`携帯写真（…）`→`携帯写真`）。

    只认括号里**同时有 `/` 或 `／`**、并且含引擎 / 版权词（见 `LAYOUT_BRACKET_WORDS`）
    或一个歌姬表里认得出来的名字。`少年期（ドラえもんのやつ）` 这种正常括注原样保留。
    """
    raw = str(text or "").strip()
    match = TRAILING_BRACKET_RE.search(raw)
    if not match:
        return raw
    inside = match.group("inside")
    pieces = [piece.strip() for piece in re.split(r"[／/]", inside) if piece.strip()]
    if len(pieces) < 2:
        return raw
    lowered = inside.casefold()
    if not any(word.casefold() in lowered for word in LAYOUT_BRACKET_WORDS):
        try:
            known = vocalist_lookup()
        except Exception:                        # noqa: BLE001 - 名字表读不出来就别剥
            known = {}
        if not any(title_match_key(piece) in known for piece in pieces):
            return raw
    return raw[:match.start()].strip() or raw


def _bracket_artist_title(text: str) -> str:
    """`[UTAU]歌手名 曲名` → 曲名（歌手名可能有空格，也可能在歌姬表里）。

    `[UTAU]犬音 へいわ 耳のあるロボットの唄`：先按歌姬表找最长的前缀（`犬音 へいわ`），
    找不到再看版式 —— 这类标题是「引擎 + 歌手 + 曲名」，所以歌手带空格时可以取最后一段；
    只剩一段（`[UTAU]夜を越えてゆく オリジナル曲`，`オリジナル曲` 是版式词）时那一段就是曲名。
    """
    match = BRACKET_ENGINE_RE.match(str(text or "").strip())
    if not match:
        return ""
    rest = match.group("rest").strip()
    if not rest:
        return ""
    pieces = [piece for piece in rest.split(" ") if piece]
    while len(pieces) > 1 and pieces[-1].lower() in NON_VOCALIST_TAGS:
        pieces.pop()
    if not pieces:
        return ""
    try:
        known = vocalist_lookup()
    except Exception:                            # noqa: BLE001 - 名字表读不出来就按版式切
        known = {}
    for count in range(min(3, len(pieces) - 1), 0, -1):
        candidate = " ".join(pieces[:count])
        if title_match_key(candidate) in known:
            title = " ".join(pieces[count:]).strip()
            if len(title) >= 2:
                return _compact_title(title)
    if len(pieces) == 1:
        return _compact_title(pieces[0]) if len(pieces[0]) >= 3 else ""
    # 歌手名没在表里：这类标题是「引擎 + 歌手 + 曲名」，歌手通常是开头一两个短词
    # （`犬音 へいわ 耳のあるロボットの唄`），把开头的短词逐个剥掉。
    remaining = list(pieces)
    while len(remaining) > 1 and len(remaining[0]) <= 4 and len(" ".join(remaining[1:])) >= 4:
        remaining.pop(0)
    if len(remaining) != len(pieces):
        title = " ".join(remaining).strip()
        if len(title) >= 2:
            return _compact_title(title)
    return ""


def _trim_to_song_title(text: str) -> str:
    """`「X」/歌姬`、`前缀「X」（歌姬）`、`A×B・X`、`前缀N人で『X』`、`Xの「Y」`、
    `A - B`、`…でオリジナル曲：Y`、`Xオリジナル曲「Y」`、`[UTAU]歌手 曲名` → `X`。

    用户 2026-12-02（#63 一次补齐）：`A×B／X`、`X vo.Y`、`Aが歌う『X』`、`Aで「X」`、
    `[歌姫]X[オリジナル]`、`Aに「X」を歌ってもらった`、`AでX`（A 是歌姬）。

    用户 2026-12-03（#64 一次补齐）：`A配布／B（…カバー）`、`A：オリジナル曲：B`、
    `オリジナル曲「B」`、`A「B」【…】`、`Aが「B」歌ってもらった`、`B『C』`（C 是歌姬）、
    `A(…) - B`。

    取不出来返回空串（调用方原样保留原文）。
    """
    raw = str(text or "").strip()
    by_engine = _bracket_artist_title(raw)
    if by_engine:
        return by_engine
    for pattern, minimum in ((SLASH_TITLE_RE, 1), (QUOTED_SONG_RE, 2),
                             (VOCALIST_MIX_RE, 2), (ONE_BRACKET_RE, 2),
                             (NO_QUOTED_RE, 2), (DE_ORIGINAL_RE, 2),
                             (COLON_ORIGINAL_RE, 2),
                             (ORIGINAL_QUOTED_RE, 2), (ORIGINAL_LEAD_QUOTED_RE, 2),
                             (MIX_SLASH_RE, 2), (GA_UTAU_RE, 2), (DE_QUOTED_RE, 2),
                             (NI_QUOTED_RE, 2), (GA_KUTTE_MORATTA_RE, 2),
                             (VO_RE, 2), (HAIFU_SLASH_RE, 2),
                             (NAME_QUOTED_RE, 2), (PAREN_DASH_RE, 2),
                             (DASH_TITLE_RE, 2)):
        match = pattern.match(raw)
        if not match:
            continue
        title = _compact_title(match.group("title"))
        if len(title) >= minimum:
            return title
    before_tag = _title_before_quoted_tag(raw)
    if before_tag:
        return before_tag
    leader = _de_vocalist_title(raw)
    if leader:
        return leader
    tagged = LEAD_TAG_RE.match(raw)
    if tagged:
        title = _compact_title(tagged.group("title"))
        if len(title) >= 2:
            return title
    return ""


def _title_before_quoted_tag(text: str) -> str:
    """`B『C』`（C 是翻唱歌姬）→ `B`。

    用户 2026-12-03 的 #64：`Magnet Shot.ver『霧音ニズx光音ツヒ』` 的曲名是
    `Magnet Shot.ver`。但引号前一个字是 で/が/に/を/の 时不切 ——
    `和音マコで『ワールドイズマイン』` 是站上原样的曲名（既有用例盯着这一点）。

    用户 2026-12-03 用真实标题跑出来的回归：`ボーカロイドたちの日常２４『道化師の面接』`
    的引号里是**副标题**，站上曲名就是整串，不能切。所以只有引号里看起来像「歌姬名」
    （有 `x` / `×` / `&` / `、`）或前缀以 `ver` 结尾时才切。
    """
    match = TITLE_QUOTED_TAG_RE.match(str(text or "").strip())
    if not match:
        return ""
    title = _compact_title(match.group("title"))
    if len(title) < 2 or title[-1] in "でがにをの":
        return ""
    tag = str(match.group("tag") or "")
    looks_like_names = any(separator in tag for separator in ("x", "×", "ｘ", "X", "&", "＆",
                                                              "、", ","))
    if not looks_like_names and not title.lower().endswith("ver"):
        return ""
    return title


def _de_vocalist_title(text: str) -> str:
    """`AでX`（A 是**已知歌姬**）→ `X`。

    用户 2026-12-02：#63 番外第 4 名 `重音テトで炉心融解` 的曲名是 `炉心融解`。
    只在左边确确实实是歌姬名时才切 —— 否则 `カラオケで歌ってみた` 这类会被切坏。
    """
    match = re.match(r"^(?P<who>[^\n]{2,20}?)で\s*(?P<title>[^\n]{2,80})$",
                     str(text or "").strip())
    if not match:
        return ""
    who = title_match_key(_compact_title(match.group("who")))
    if not who:
        return ""
    try:
        known = vocalist_lookup()
    except Exception:                            # noqa: BLE001 - 名字表读不出来就不切
        return ""
    if who not in known:
        return ""
    title = _compact_title(match.group("title"))
    return title if len(title) >= 2 else ""


def _compact_title(title: str) -> str:
    """去掉引号里的空白；整串是数字时换成半角（`「 １ 」/春歌ナナ` 的曲名是 `1`）。"""
    text = str(title or "").strip(" 　")
    compact = SPACE_RE.sub("", text)
    if compact.isdigit():
        return unicodedata.normalize("NFKC", compact)
    return text


def core_title(text: str) -> str:
    """搜索用的曲名（与 `clean_song_title` 同源，留着这个名字是为了以后好改规则）。"""
    return clean_song_title(text)


# ---------------------------------------------------------------- 补齐每条数据

# 歌姬表之外的**兜底别名**（#65 的站上真值：`user_dict` 里不一定有，但站上就是那么写）。
# 用户 2026-12-03 的 #65 手改清单：`デフォ姉妹` → `Defo姐妹`、`蜜音ばん。` → `蟹音ばん。`、
# `響音ぱん。` → `蟹音ぱん。`；`穂歌ソラ` → `穂歌Sora` 还必须进表，`穂歌ソラでGO MY WAY!!`
# 才能按「已知歌姬 + で + 曲名」切出 `GO MY WAY!!`（`_de_vocalist_title`）。
EXTRA_VOCALIST_ALIASES: Dict[str, str] = {
    "デフォ姉妹": "Defo姐妹",
    "蜜音ばん。": "蟹音ばん。",
    "響音ぱん。": "蟹音ぱん。",
    "穂歌ソラ": "穂歌Sora",
    # 站上惯用写法（`Category:波音律歌曲`）：name_converter 里已经有，这里只做兜底
    "波音リツ": "波音律",
}
# 用户词典里可能混进「通用词 → 名字」的旧映射（历史会话里手填后被 learn 的）。
# 这种键绝不能当歌姬名 —— 否则 `【UTAU】Pane dhiria【重音テト】` 会先命中
# `UTAU → シオンクレバー`，整行歌姬被污染成垃圾。用户真名（`重音テト` 等）照旧进表。
GENERIC_VOCALIST_KEYS = frozenset((
    "utau", "vocaloid", "ボカロ", "voiceroid", "cevio", "voisona", "mmd", "pv", "op", "ed",
    "dance", "dance×mixer", "dancexmixer", "original", "cover", "utauカバー", "utauオリジナル",
    "utau原创", "オリジナル", "カバー", "新音源", "音源配布", "トークロイド", "歌ってみた",
))


def _is_generic_vocalist_key(name: str) -> bool:
    """这个「名字」其实是引擎 / 版式 / 分类词吗？（不能当歌姬名）

    用户 2026-12-03 的 #65：`user_names.yaml` 里有 `UTAU: シオンクレバー`、
    `MMD: …` 这类历史手填，`vocalist_lookup()` 要是照单全收，`【UTAU】` 标签就会
    被认成一个歌姬。这里把 `NON_VOCALIST_TAGS`、`GENERIC_VOCALIST_KEYS` 和
    `_is_junk_name()` 判定的垃圾一起挡掉。
    """
    text = str(name or "").strip()
    if not text:
        return True
    key = title_match_key(text)
    if key in GENERIC_VOCALIST_KEYS or key in NON_VOCALIST_TAGS:
        return True
    return _is_junk_name(text)


# 公开别名：`chart_editor.remember_user_names()` 用它挡掉「UTAU → 某歌姬」这种脏映射
is_generic_vocalist_key = _is_generic_vocalist_key


def vocalist_lookup() -> Dict[str, str]:
    """已知歌姬名 → 站上写法（`重音テト` / `重音Teto` 都指向 `重音Teto`），只建一次。

    名字表借 `utils/name_converter.py`（VocaDB 那边的 `vocaloid_names` + 各引擎歌姬表，
    `JAPANESE_ALIASES` 已经并进 `vocaloid_names`），能认出来的才写进 `歌姬` 参数。
    用户手填过的（`user_dict`）优先，但其中的**通用词键**（`UTAU` / `MMD` …）要滤掉，
    最后合并 `EXTRA_VOCALIST_ALIASES` 兜底。
    """
    global _VOCALISTS
    if _VOCALISTS is None:
        from utils import name_converter

        table: Dict[str, str] = {}
        sources = [name_converter.vocaloid_names]
        sources.extend(characters for _engine, characters in name_converter.ENGINES)
        # 用户手填过的优先（`和音マコ` → `和音Mako` 这类只有用户知道该怎么写）
        sources.insert(0, user_dict.load().get("vocalists") or {})
        for source in sources:
            for key, value in source.items():
                if _is_generic_vocalist_key(key) or _is_generic_vocalist_key(value):
                    continue
                # 用户 2026-12-05（#67 复盘）：「一个名字对多个歌姬」的旧映射是脏数据
                # （`重音テト: 穂歌Sora、LOKE、重音Teto` 这种），不能当歌姬表用，
                # 否则每一期重音テト 的行都会被写成这三个人。
                if len(_split_vocalist_names(value)) > 1:
                    continue
                table.setdefault(title_match_key(key), value)
                table.setdefault(title_match_key(value), value)
        for japanese, chinese in EXTRA_VOCALIST_ALIASES.items():
            table.setdefault(title_match_key(japanese), chinese)
            table.setdefault(title_match_key(chinese), chinese)
        _VOCALISTS = {key: value for key, value in table.items() if key}
    return _VOCALISTS


def reset_vocalist_cache() -> None:
    """清掉歌姬表缓存（测试里换用户词典 / 换名字表后调用）。"""
    global _VOCALISTS, _REVERSE_VOCALISTS
    _VOCALISTS = None
    _REVERSE_VOCALISTS = None


_VOCALISTS: Optional[Dict[str, str]] = None

# `【…】` / `（…）` 这类括起来的段（视频标题里通常是歌姬 / 引擎标签）
BRACKET_RE = re.compile(r"[【\[（(]([^】\]）)]{1,40})[】\]）)]")
# 片假名（判断要不要转罗马字）
KATAKANA_RE = re.compile(r"[\u30a0-\u30ff]")
# 标题括号里明显不是歌姬的标签（判断「片假名转罗马字」兜底时跳过）
NON_VOCALIST_TAGS = frozenset((
    "オリジナル", "オリジナル曲", "カバー", "歌ってみた", "演奏してみた", "踊ってみた",
    "utau", "vocaloid", "ボカロ", "新音源", "音源配布", "手描き", "手書き", "pv", "mmd",
    "full", "fullver", "フル", "short", "本家", "替え歌", "アレンジ", "remix",
))
# 认不出歌姬时**不要**硬转罗马字的词：它们不是人名，是「合成音声的总称 / 版式词」。
# 用户 2026-12-01 的 #62：`トークロイド` 被转成 `Tookuroido`、`テニミュ` 被转成 `Tenimyu`，
# 条目里成了看不懂的垃圾。
JUNK_VOCALIST_WORDS = frozenset((
    "トークロイド", "ボクロイド", "ボーカロイド", "ボカロ", "ロイド", "テニミュ",
    "っぽいど", "ぼいすろいど", "うたう", "かばー", "からおけ", "そのた", "ふめい",
    "しんおんげん", "おんげん", "オリジナル", "カバー",
    # 以前「硬转罗马字」造出来的那些垃圾（旧缓存里还留着，读进来也要认得出）
    "tookuroido", "tenimyu", "bokaroido", "ramuppoido", "ramuppoi-do",
))
# 「…っぽいど」结尾的一律不是歌手名（`らむっぽいど` / `デフォっぽいど`）
JUNK_NAME_SUFFIXES = ("っぽいど", "ロイド")


def vocalists_from_tags(tags: Sequence[str]) -> str:
    """从 tag 里挑出歌姬名（`重音テト` → `重音Teto`），用「、」连起来。"""
    known = vocalist_lookup()
    found: List[str] = []
    for tag in tags or []:
        name = known.get(title_match_key(tag))
        if name and name not in found:
            found.append(name)
    return "、".join(found)


def _romaji_name(name: str) -> str:
    """片假名兜底：`和音マコ` → `和音Mako`（站上的写法就是「汉字 + 罗马字」）。

    站上已经有 `Category:和音Mako歌曲` 这种分类名，但角色页不一定存在，
    所以认不出时按这个规则拼一个，总比留着纯日文好（用户 2026-11-15）。
    """
    if not KATAKANA_RE.search(name):
        return ""
    try:
        from utils.japanese import kana_to_romaji
    except Exception:                            # noqa: BLE001 - 没有这个模块就放弃
        return ""
    pieces: List[str] = []
    for part in re.findall(r"[\u30a0-\u30ff]+|[^\u30a0-\u30ff]+", name):
        if KATAKANA_RE.search(part):
            reading = kana_to_romaji(part)
            if not reading or reading == part:
                return ""
            pieces.append(reading[:1].upper() + reading[1:])
        else:
            pieces.append(part)
    result = "".join(pieces)
    return result if result and result != name and " " not in result else ""


def _is_junk_name(name: str) -> bool:
    """`トークロイド` / `テニミュ` 这种「不是人名」的写法（歌姬、P主 都要过滤）。"""
    text = str(name or "").strip().strip("【】[]()（）")
    if not text:
        return True
    key = title_match_key(text)
    if key in JUNK_VOCALIST_WORDS or text.lower() in JUNK_VOCALIST_WORDS:
        return True
    return any(text.endswith(suffix) for suffix in JUNK_NAME_SUFFIXES)


def normalize_vocalists(text: str) -> str:
    """把「歌姬」这一格归一成站上写法：`重音テト、初音ミク` → `重音Teto、初音未来`。

    顺序：用户手填过的（`user_dict`）→ `name_converter` 的表（含 `Category:UTAU角色歌曲`
    生成的那份）→ `EXTRA_VOCALIST_ALIASES` 兜底 → 片假名转罗马字兜底 → 实在认不出就
    **原样保留**（不瞎改）。

    用户 2026-12-01：「识别的歌姬是垃圾（`Tookuroido` / `Tenimyu`）」—— 所以现在：
    * 表里认不出的**纯假名**不再硬转罗马字（`トークロイド`、`テニミュ` 保持日文）；
    * 只有「汉字 + 假名」这种站上惯用写法才转（`呗音ウタ` → `呗音Uta`）；
    * `JUNK_VOCALIST_WORDS` 里的词直接丢掉（它们根本不是歌姬）。

    用户 2026-12-03 的 #65：
    * 每个名字先剥掉尾部括注（`巡音ルカ(VOCALOID)` → `巡音流歌`、
      `Kiddo（音声切り出し）` → `Kiddo`）；
    * 归一后**同一个人只留一次**（`波音リツ、波音律` → `波音律`、`重音テト、重音テト`
      → `重音Teto`），分隔符统一成 `、`。
    """
    raw = str(text or "").strip()
    if not raw:
        return ""
    from utils import name_converter

    found: List[str] = []
    for name in _split_vocalist_names(raw):
        if not name or _is_junk_name(name):
            continue
        value = user_dict.lookup_vocalist(name) or name_converter.name_to_chinese(name)
        if value == name:
            value = _extra_vocalist_alias(name) or value
        if value == name:
            value = _romaji_if_mixed(name) or name
        if value and value not in found:
            found.append(value)
    return "、".join(found)


NAME_ANNOTATION_RE = re.compile(r"\s*[（(][^（()）]{0,40}[）)]\s*$")
VOCALIST_SEPARATOR_RE = re.compile(r"[、,，/／]+")


def _split_vocalist_names(text: str) -> List[str]:
    """`重音テト、巡音ルカ(VOCALOID)` → `["重音テト", "巡音ルカ"]`（剥尾部括注、去空）。"""
    names: List[str] = []
    for piece in VOCALIST_SEPARATOR_RE.split(str(text or "")):
        name = NAME_ANNOTATION_RE.sub("", piece).strip(" 　")
        if name and name not in names:
            names.append(name)
    return names


def _extra_vocalist_alias(name: str) -> str:
    """`EXTRA_VOCALIST_ALIASES` 里的兜底写法（`デフォ姉妹` → `Defo姐妹`）。"""
    if not name:
        return ""
    for japanese, chinese in EXTRA_VOCALIST_ALIASES.items():
        if name == japanese or title_match_key(name) == title_match_key(japanese):
            return chinese
    return ""


def _romaji_if_mixed(name: str) -> str:
    """只有「汉字 + 假名」才转罗马字（`呗音ウタ` → `呗音Uta`）；纯假名原样返回空串。

    纯假名的名字（`トークロイド` / `テニミュ` / `らむっぽいど`）转出来的是
    `Tookuroido` / `Tenimyu` / `Ramuっぽいど` 这种没人认识的字符串，
    用户 2026-12-01 点名说这是垃圾 —— 宁可保留日文原名。
    """
    text = str(name or "").strip()
    if not KATAKANA_RE.search(text):
        return ""
    if not re.search(r"[\u4e00-\u9fff]", text):
        return ""                                # 纯假名：不转
    return _romaji_name(text)


def vocalists_from_title(title: str) -> str:
    """从视频标题里认歌姬：`【重音テト】La voix【UTAUカバー】` → `重音Teto`、
    `「 １ 」/春歌ナナ` → `春歌Nana`（用户 2026-11-19 的 #61 第 5 名标题就是这个形式）。

    卡片上没写歌姬时用它兜底（歌姬常常只在标题的 `【】` 或 `/` 后面）。只在**歌姬表命中**
    时才认；表里没有时才退一步用「片假名转罗马字」，并且只对**第一个**括号试一次、
    跳过 `オリジナル` / `カバー` / `UTAU` 这类明显不是歌姬的标签。

    用户 2026-12-03 的 #65：`【UTAU】` 这种引擎 / 版式 / 分类词括号**不参与**歌姬匹配
    （`user_dict` 里历史手填的 `UTAU: シオンクレバー` 不能把整行歌姬带偏）。
    """
    found: List[str] = []
    known = vocalist_lookup()
    text = str(title or "")
    brackets = [match.group(1).strip() for match in BRACKET_RE.finditer(text)]
    brackets = [inside for inside in brackets if inside and not _is_generic_vocalist_key(inside)]
    for inside in brackets:
        name = known.get(title_match_key(inside))
        if name and name not in found:
            found.append(name)
    if not found and SLASH_TITLE_RE.match(text.strip()):
        for piece in re.split(r"[／/]", text):
            name = known.get(title_match_key(piece))
            if name and name not in found:
                found.append(name)
    if found:
        return "、".join(found)
    for inside in brackets[:1]:
        if not inside or not KATAKANA_RE.search(inside):
            continue
        name = _romaji_name(inside)
        if name:
            return name
    return ""


def filter_vocalists(text: str, info: Optional[dict] = None, title: str = "") -> str:
    """把 AI / OCR 抄来的歌姬名过滤一遍：只留 n 站能对上的（用户 2026-12-03 的 #65）。

    判断依据（强证据，按顺序）：

    * `info["tags"]` 里有这个名字（`重音テト` / `重音Teto` 都算）；
    * 名字的**日文原名 / 站上写法**出现在 `info["title"]` 或传入的 `title`（一般是
      `raw_title`）里 —— 标题里写着 `【重音テト】` 就说明这一行确实用了它。

    `Kiddo（音声切り出し）` 这种括注先剥掉再比；分隔符统一成 `、`。
    **一个都命不中时原样返回**：宁可保留可疑数据，也不能因为 n 站 tag 不全就把整格清空
    （`ユーザー` 只写了歌姬没打 tag 的稿件不少）。

    用户 2026-12-03 的 #65 实测：`和音Mako、重音Teto` 在 `【UTAU】Pane dhiria【重音テト】`
    这一行里 tags 只有 `重音テト` → 只留 `重音Teto`，和站上手改的结果一致。
    """
    raw = str(text or "").strip()
    if not raw:
        return ""
    names = _split_vocalist_names(raw)
    if not names:
        return raw
    tag_keys = {title_match_key(tag) for tag in ((info or {}).get("tags") or [])
                if str(tag or "").strip()}
    title_texts = []
    if info:
        title_texts.append(str(info.get("title") or ""))
    title_texts.append(str(title or ""))
    title_keys = [title_match_key(text) for text in title_texts if str(text or "").strip()]
    if not tag_keys and not title_keys:
        return raw                               # 没有任何强证据：别乱删
    known = vocalist_lookup()
    reverse = _reverse_vocalists()

    def _supported(name: str) -> bool:
        key = title_match_key(name)
        keys = {key}
        canonical = known.get(key) or ""
        if canonical:
            keys.add(title_match_key(canonical))
        japanese = reverse.get(key) or (reverse.get(title_match_key(canonical)) if canonical else "")
        if japanese:
            keys.add(title_match_key(japanese))
        keys.discard("")
        if any(candidate in tag_keys for candidate in keys):
            return True
        return any(candidate in title_key for candidate in keys for title_key in title_keys)

    kept = [name for name in names if _supported(name)]
    if not kept:
        return raw
    # 保留下来的名字顺手归一成站上写法（`巡音ルカ` → `巡音流歌`）
    return "、".join(normalize_vocalists(name) or name for name in kept)


def first_vocalist(text: str) -> str:
    """`重音Teto、初音未来` → `重音Teto`（搜索时只用一个歌姬当限定词）。"""
    for piece in re.split(r"[、,，/／]+", str(text or "")):
        if piece.strip():
            return piece.strip()
    return ""


UPLOADER_BRACKET_RE = re.compile(r"[【\[（(][^】\]）)]*[】\]）)]")


def clean_producer(name: object, vocalist: object = "") -> str:
    """n 站的上传者 → `P主`；明显不是 P主的丢掉。

    用户 2026-12-01 的 #62 实测：上传者这一格常常是错的东西 ——
    `【Teto Kasane】`（其实是歌姬）、`スピカ`（歌姬名）、`デフォ姉妹 デフォ子`（两个歌姬）。
    规则：去掉 `【…】` 之类的括号内容；与 `歌姬` 相同、或是歌姬名、或落在
    `JUNK_VOCALIST_WORDS` 里的，一律当作没有 P主（留空总比写错好）。
    """
    text = str(name or "").strip()
    if not text:
        return ""
    stripped = UPLOADER_BRACKET_RE.sub(" ", text).strip()
    stripped = SPACE_RE.sub(" ", stripped).strip()
    if not stripped:
        return ""                                # 整格只有 `【Teto Kasane】` 这种，扔掉
    if _is_junk_name(stripped):
        return ""
    vocalist_text = str(vocalist or "").strip()
    if vocalist_text:
        wanted = {title_match_key(piece) for piece in re.split(r"[、,，/／]+", vocalist_text)
                  if piece.strip()}
        if title_match_key(stripped) in wanted:
            return ""
    try:
        known = vocalist_lookup()
    except Exception:                            # noqa: BLE001
        known = {}
    if title_match_key(stripped) in known:
        return ""                                # 这一格其实是歌姬
    return _join_name_pair(stripped)


ASCII_ONLY_RE = re.compile(r"^[\x00-\x7f]+$")


def _join_name_pair(text: str) -> str:
    """空格隔开的两个名字 → `、`（#65：`ひいな アボカドP` → `ひいな、アボカドP`）。

    只处理「两段、都带非 ASCII 文字」的情况 —— `Hazuki Kai` / `DJ 横山` 这种
    本来就是英文 / 罗马字写法（或者第一段是纯 ASCII 缩写）的 P主名不能动。
    """
    stripped = str(text or "").strip()
    pieces = [piece for piece in stripped.split(" ") if piece]
    if len(pieces) != 2 or not all(len(piece) >= 2 for piece in pieces):
        return stripped
    if any(ASCII_ONLY_RE.match(piece) for piece in pieces):
        return stripped
    return "、".join(pieces)


# 明确的「这是翻唱」字样（标题 / tag 里出现就直接判翻唱，压过「原曲标记」）。
# 用户 2026-12-03 的 #65：`カバー` / `歌ってみた` / `翻唱` / `cover` / `トレス` 这些
# 是作者自己写明的翻唱，`オリジナル曲` 标记不能把它们压掉。
COVER_WORDS = ("カバー", "歌ってみた", "歌ってもら", "歌わせて", "が歌う", "トレス", "翻唱",
               "covered by", "cover", "歌って貰")
# 版式类的翻唱线索（用户 2026-12-03 的 #64 / #65）：MMD 舞蹈、踊ってみた、童謡、替え歌。
# 这些没有上面那批「明确翻唱词」硬，**原曲标记优先于它们**（`【オリジナル曲】` 的
# Pillow Talk 就不能因为标题里带 MMD / 简介带了弱线索被判成翻唱）。
LAYOUT_COVER_WORDS = ("mmd", "mikumikudance", "踊ってみた", "を踊って", "踊ってもら",
                      "童謡", "替え歌")
# 明显是原创的字样：只有它们、没有任何翻唱字样时才判「不是翻唱」
ORIGINAL_WORDS = ("オリジナル", "書き下ろし", "新曲", "original")
# 简介里「这是在翻唱」的线索（标题/tag 没写时再看简介）。
# `mmd` 不放进这里：简介里提到 MMD 往往只是说用了 MMD 素材，不代表这是翻唱。
COVER_HINTS = ("本家", "原曲", "カバー", "歌ってみた", "covered by", "原曲様", "歌わせてみた",
               "元ネタ", "元動画", "歌ってもら", "歌わせて", "歌ってくれ", "歌わせていただ",
               "歌ってもらい", "踊ってみた", "を踊って", "踊ってもら", "童謡", "替え歌",
               "歌って貰")
# 「〇〇を××に歌ってもらいました」这种把曲名当宾语的写法也是翻唱（用户 2026-11-19）：
# 第 61 期第 11 名 sm9250978 的简介是「…初音ミクの消失をドナルドに歌ってもらいました」，
# 标题/tag 里一个翻唱字样都没有，以前就判成「不是翻唱」。
COVER_SENTENCE_RE = re.compile(r"[^\n]{2,60}?を[^\n。]{0,30}?歌(?:って|わせて|ってもら)")
# 简介里**引用了别的稿件当原曲**（用户 2026-11-16 提到的那两首就是这么判出来的）：
#   sm8758782 →「曲はsm4414892をショートバージョンに編集」
#   sm8752783 →「元ネタは…sm3787346」（这句在 nicolog 的説明里）
# 原创曲不会把别人的 sm 号当作「曲は / 原曲」引用，所以这条很可靠。
SOURCE_HINT_RE = re.compile(r"(?:曲|原曲|元曲|本家|元ネタ|元動画)[^\n。]{0,16}s[mn]\d+")
# 播放列表抄下来的标题里的**高置信**翻唱 / 版式记号（#65：删稿、取不到元数据的行用）。
# MMD / 踊ってみた / 歌ってみた 都在这里 —— 这类标题哪怕同时写着 `オリジナル` 也照样是
# 舞蹈 / 翻唱稿（`【MMD】…を踊ってみた`），不能因为原曲标记就漏判。
TITLE_COVER_MARK_RE = re.compile(
    r"mmd|miku\s*miku\s*dance|踊ってみた|を踊って|歌ってみた|歌わせてみた|カバー|トレス|"
    r"替え歌|童謡|翻唱", re.I)
# 「这个编号死活取不到元数据」的标记（削除 / 非公開）。上游据此改用别的线索判翻唱，
# 前缀 `_` 让 `ChartRow.from_recognized()` 不会把它当成站上参数写进 bricks。
NO_INFO_KEY = "_无元数据"


def looks_like_cover(info: Optional[dict]) -> bool:
    """这条稿件是不是**翻唱**（站上 `|翻唱 = 1` 那种）—— 只看 n 站元数据。

    依据（按可信度，用户 2026-12-03 的 #65 调整过优先级）：

    1. 标题 / tag 里有明确翻唱词（`カバー`、`歌ってみた`、`歌わせて`、`歌ってもら`、
       `が歌う`、`トレス`、`翻唱`、`cover`）→ **是**（哪怕同时写着 `オリジナル`）；
    2. 标题 / tag 有 `オリジナル` / `書き下ろし` / `新曲` / `original` 且没有明确翻唱词
       → **不是**（治 #65 的 Pillow Talk【オリジナル曲】误标；简介里的弱线索也不能压过它）；
    3. 标题 / tag 有版式类翻唱词（MMD / 踊ってみた / 童謡 / 替え歌）→ 是；
    4. 标题 / tag 没写，但**简介**里提到 `本家` / `原曲` / `カバー` / `歌ってみた`（UP 主自己
       写「本家様」就是在说这是翻唱），或者把别人的稿件当原曲引用（`曲はsm…`）→ 是；
    5. 其余 → 不是。

    判断是启发式的（用户 2026-11-16 要求「通过 n 站视频的简介判断」），所以表格里这一格
    永远可改：程序只在空着的时候填。
    """
    if not info:
        return False
    title = str(info.get("title") or "")
    tags = " ".join(str(tag) for tag in (info.get("tags") or []))
    description = str(info.get("description") or "")
    head = f"{title} {tags}".lower()
    # 用户 2026-12-03 的 #65：`Pillow Talk` 的稿件标题写着 `【セルフカバー】`，站上这一格
    # 是空的（自我翻唱 = 作者自己的歌，不算「翻唱别人的曲」）。要在 COVER_WORDS 之前判掉，
    # 否则 `セルフカバー` 里的 `カバー` 会先命中。
    if "セルフカバー" in head or "self cover" in head or "selfcover" in head:
        return False
    if any(word in head for word in COVER_WORDS):
        return True
    if any(word in head for word in ORIGINAL_WORDS):
        return False                             # 原曲标记压过简介弱线索 / 版式词
    if any(word in head for word in LAYOUT_COVER_WORDS):
        return True
    body = description.lower()
    if any(word in body for word in COVER_HINTS):
        return True
    if SOURCE_HINT_RE.search(description) or COVER_SENTENCE_RE.search(description):
        return True
    return False


def _cover_from_titles(row: dict) -> bool:
    """没有 n 站元数据时，退一步用**手上有的标题**判翻唱。

    素材是播放列表页抄下来的视频标题（`raw_title`）与我们自己的曲名 —— 实测
    `…～とりぷるばか～【トレスMAD】`、`自作音源で『サイハテ』カバー`、
    `…を歌ってもらいました`、`綿歌チトセ ／ Fire◎Flower 【UTAUカバー】` 都在标题里写着。

    用户 2026-12-03 的 #65：删稿 / 取不到元数据的行先看 `raw_title` 里的**高置信记号**
    （`MMD` / `踊ってみた` / `歌ってみた` / `カバー` / `トレス` …），命中就判翻唱 ——
    这类 OCR 标题常带 `【…】` 版式词，先整体看一遍比逐段猜稳。
    """
    raw = str(row.get("raw_title") or "").strip()
    if raw and TITLE_COVER_MARK_RE.search(raw):
        return True
    for key in ("raw_title", "标题", "曲名"):
        title = str(row.get(key) or "").strip()
        if title and looks_like_cover({"title": title}):
            return True
    return False


def fill_row(row: dict, search: bool = True,
             window: Tuple[Optional[datetime], Optional[datetime]] = (None, None)) -> dict:
    """给识别出来的一行补 `id` / `时间` / `P主` / `歌姬` / `翻唱`（原地改，也返回它）。

    * 已经有 `id` → 直接取元数据；
    * 没有就分级查（`_queries`）：`曲名` → 去尾部噪声 → 短词 → 前缀 → `曲名 + 歌姬`，
      前面几级都带**投稿时间窗过滤**（实测短词 + 时间窗最稳）；
    * 打分挑最像的：标题相似度 + 歌姬 tag 命中 + 投稿时间落在期次窗口；
      前两名分差太小（同名曲有好几个稿件）就**不猜**，返回 `ambiguous=True` 让用户填；
    * 用「短词 + 时间窗」放宽到 0.55 才认出来的行会带 `loose=True`，界面上提示核对；
    * 选中后用 `getthumbinfo` 复核一次（顺便拿权威投稿时间 / 上传者，已删除的跳过），
      并顺手按标题 / tag / 简介判断是不是翻唱（`翻唱 = 1`）。

    ⚠️ 以前还有一次 `曲名 + " UTAU"` 的搜索，实测**必 404**（查无结果），已经删掉。
    """
    title = str(row.get("曲名") or row.get("title") or "").strip()
    identifier = normalize_id(row.get("id") or "")
    info = thumbinfo(identifier) if identifier else None
    if info is None and identifier:
        # 削除 / 非公開 的稿件：nicolog 里还留着记录（用户 2026-11-16 的要求）
        info = deleted_thumbinfo(identifier)
        if info is not None:
            row["备注"] = "原稿已削除（数据取自 nicolog）"
            # 删稿的元数据里没有标题 / tag / 简介，判翻唱只能靠别的线索（站上有没有同名歌曲页）
            row.setdefault(NO_INFO_KEY, "1")
    if info is None and search and title:
        info = _pick_candidate(row, title, window)
    if info is None:
        row.setdefault("id", identifier)
        # 取不到任何 n 站元数据（削除 / 非公開）：标一下，好让上游改用「站上有没有同名歌曲页」
        # 这类别的线索判翻唱（用户 2026-11-17 的 You / サイハテ / SHOICHIRO炉心融解 都是这样）。
        if identifier:
            row.setdefault(NO_INFO_KEY, "1")
        cover = _cover_from_titles(row)
        if cover and not str(row.get("翻唱") or "").strip():
            row["翻唱"] = "1"
        return row
    if info.get("ambiguous"):
        row.setdefault("id", identifier)
        row["ambiguous"] = True
        return row
    row["id"] = str(info.get("id") or identifier)
    if info.get("loose"):
        row["loose"] = True
    if not str(row.get("时间") or "").strip() and info.get("date_jst"):
        row["时间"] = format_row_time(info["date_jst"])
    if not str(row.get("P主") or "").strip():
        row["P主"] = clean_producer(info.get("uploader") or "", row.get("歌姬"))
    if not str(row.get("歌姬") or "").strip():
        row["歌姬"] = (vocalists_from_tags(info.get("tags") or [])
                      or vocalists_from_title(info.get("title") or ""))
    else:
        # 卡片上抄来的歌姬（AI / OCR）只保留 n 站能对上的名字（#65：`和音Mako、重音Teto`
        # 里 tags / 标题都没有和音Mako → 只留 `重音Teto`；全对不上时原样返回）。
        evidence_title = str(row.get("raw_title") or title or "").strip()
        row["歌姬"] = filter_vocalists(str(row["歌姬"]).strip(), info, title=evidence_title)
    if not str(row.get("曲名") or "").strip():
        row["曲名"] = clean_song_title(info.get("title") or "")
    if not str(row.get("翻唱") or "").strip():
        # nicolog 对删稿只给「この動画は削除されました」+ 空标题，元数据里没有翻唱线索，
        # 这时退回用播放列表抄下来的标题判（用户 2026-11-17 点名的几首都是这种）。
        if looks_like_cover(info) or (info.get("deleted") and _cover_from_titles(row)):
            row["翻唱"] = "1"
    return row


def _strip_tail_noise(text: str) -> str:
    """去掉尾部 OCR 噪声：省略号、问号、孤立标点（`蠢?～とぅいんふぉ～` 之类）。"""
    return re.sub(r"[…\.．?？!！~～\-—\s]+$", "", str(text or "").strip())


def _short_terms(title: str) -> List[str]:
    """从曲名里挑几个「能当检索词」的短词（从长到短，去重）。

    快照接口是**按空格切词**的：模型把 `GO MY WAY` 抄成 `GOMYWAY` 时整串查不到（0 条），
    但只要拿出「UTAU三人娘で」这样的短词、再配合投稿时间窗，就能把唯一正确的稿件捞回来
    （实测 `UTAU三人娘` → 1 条正是 `sm8736774`；`オービタル` → 2 条含正确的那条）。
    所以除了按空格切，还要把长词逐级截短（`GOMYWAY` 那种连写成一片的只能靠前缀）。
    """
    cleaned = _strip_tail_noise(title)
    core = core_title(cleaned) or cleaned
    pieces = [piece for piece in re.split(r"[\s　]+", core) if piece]
    pieces.extend(match.group(1) for match in BRACKET_RE.finditer(cleaned or ""))
    longest = ""
    for piece in pieces:
        piece = piece.strip(" 　、,，。.「」『』【】[]()（）")
        if len(piece) > len(longest):
            longest = piece
    terms: List[str] = []

    def add(text: str) -> None:
        if len(text) >= 3 and text not in terms:
            terms.append(text)

    for piece in pieces:
        piece = piece.strip(" 　、,，。.「」『』【】[]()（）")
        if len(piece) >= 6:
            add(piece)
    for size in PREFIX_SIZES:
        if len(longest) > size:
            add(longest[:size])
    return terms[:5]


def _vocalist_keys(row: dict) -> List[str]:
    """歌姬这一格 → 检索用的几种写法（中文 / 日文原名都算）。

    表格里的歌姬已经归一成站上写法（`重音テト` → `重音Teto`），而 niconico 的 tag 是日文，
    直接拿中文去比一个都命中不了 —— 所以要把名字反查回日文（实测 `Lilium` 就是靠
    「重音テト」这个 tag 才从几个同名稿件里挑对的）。
    """
    names = [piece.strip() for piece in re.split(r"[、,，/／]+", str(row.get("歌姬") or ""))
             if piece.strip()]
    reverse = _reverse_vocalists()
    keys: List[str] = []
    for name in names:
        keys.append(name)
        japanese = reverse.get(title_match_key(name))
        if japanese:
            keys.append(japanese)
    return keys


def _reverse_vocalists() -> Dict[str, str]:
    """站上写法 → 日文原名（只建一次）。"""
    global _REVERSE_VOCALISTS
    if _REVERSE_VOCALISTS is None:
        from utils import name_converter

        table: Dict[str, str] = {}
        sources = [name_converter.vocaloid_names]
        sources.extend(characters for _engine, characters in name_converter.ENGINES)
        # 用户手填的（`和音マコ: 和音Mako`）也要能反查回日文；
        # 但 `UTAU: シオンクレバー` 这种通用词键要滤掉（否则 `シオンクレバー` 会反查成 `UTAU`）
        sources.insert(0, user_dict.load().get("vocalists") or {})
        for source in sources:
            for japanese, chinese in source.items():
                if _is_generic_vocalist_key(japanese) or _is_generic_vocalist_key(chinese):
                    continue
                key = title_match_key(chinese)
                if key and japanese:
                    table.setdefault(key, japanese)
        for japanese, chinese in EXTRA_VOCALIST_ALIASES.items():
            key = title_match_key(chinese)
            if key and japanese:
                table.setdefault(key, japanese)
        _REVERSE_VOCALISTS = table
    return _REVERSE_VOCALISTS


_REVERSE_VOCALISTS: Optional[Dict[str, str]] = None


def _score(row: dict, item: dict, window: Tuple[Optional[datetime], Optional[datetime]]
           ) -> Tuple[float, float, bool, bool]:
    """给候选打分 → `(总分, 标题相似度, 歌姬命中, 时间在窗口内)`。

    歌姬命中要看**日文原名**（见 `_vocalist_keys`）：表格里的歌姬已经归一成中文写法，
    直接拿去比 niconico 的日文 tag 一个都命中不了。
    """
    base = _similar(row.get("曲名") or row.get("title") or "", item.get("title") or "")
    bonus = 0.0
    tags = " ".join(item.get("tags") or [])
    keys = _vocalist_keys(row)
    vocalist_hit = any(key and key in tags for key in keys)
    if vocalist_hit:
        bonus += 0.3
    when = item.get("date_jst")
    start, end = window
    in_window = bool(when and start and end
                     and start - timedelta(days=WINDOW_MARGIN_DAYS) <= when
                     <= end + timedelta(days=WINDOW_MARGIN_DAYS))
    if in_window:
        bonus += 0.25
    return base + bonus, base, vocalist_hit, in_window


def _queries(row: dict, title: str) -> List[Tuple[str, str, bool]]:
    """分级查询 → `[(关键词, targets, 是否用投稿时间窗过滤)]`，越靠前越精确。

    顺序是照着实测结果排的（见 `search_videos` 的说明）：先用整串 + 时间窗，
    再退到去掉尾部噪声的串、短词 / 前缀，最后才用歌姬 / P主 兜底。
    """
    vocalist = first_vocalist(row.get("歌姬") or "")
    producer = str(row.get("P主") or "").strip()
    cleaned = _strip_tail_noise(title)
    queries: List[Tuple[str, str, bool]] = [(title, "title", True)]
    if cleaned and cleaned != title:
        queries.append((cleaned, "title", True))
    for term in _short_terms(title):
        queries.append((term, "title", True))
    core = core_title(cleaned)
    if core and core != cleaned:
        queries.append((f"{core} {vocalist}".strip(), "title,tags", False))
    if vocalist:
        queries.append((f"{cleaned} {vocalist}".strip(), "title,tags", False))
    if producer:
        queries.append((producer, "title,tags", True))
    seen = set()
    unique: List[Tuple[str, str, bool]] = []
    for keyword, targets, use_window in queries:
        key = (keyword, targets)
        if not keyword or key in seen:
            continue
        seen.add(key)
        unique.append((keyword, targets, use_window))
    return unique[:MAX_QUERIES]


def _pick_candidate(row: dict, title: str, window) -> Optional[dict]:
    """跑完分级查询后挑一条；拿不准就返回 `{"ambiguous": True}`。

    每一级只要有「相似度够高、又落在投稿时间窗里」的候选就立刻收工（大多数行 1～2 次请求）；
    都不够高时，用「短词 + 时间窗」召回里**领先第二名**的那条兜底（带 `loose` 标记，
    界面上提示核对），实在没有才留空。
    """
    candidates: Dict[str, dict] = {}
    loose: Optional[dict] = None
    for keyword, targets, use_window in _queries(row, title):
        found = search_videos(keyword, targets=targets, limit=SEARCH_LIMIT,
                              window=window if use_window else (None, None))
        for item in found:
            candidates.setdefault(item["id"], item)
        if not candidates:
            continue
        scored = sorted(((_score(row, item, window), item) for item in candidates.values()),
                        key=lambda pair: pair[0][0], reverse=True)
        best_total, best_base, _hit, in_window = scored[0][0]
        gap_ok = len(scored) == 1 or best_total - scored[1][0][0] >= SCORE_GAP
        # 「标题完全一致」不能直接采信：`Lilium` 就有一条 2008 年的同名稿件，
        # 只有落在这一期的投稿时间窗里（或根本没有窗口）才算数。
        if best_base >= TITLE_CLEAR and (in_window or not _has_window(window)):
            info = _verify(scored[0][1]["id"])
            if info is not None:
                return info
        if best_base >= TITLE_MATCH_MIN and (in_window or not _has_window(window)) and gap_ok:
            info = _verify(scored[0][1]["id"])
            if info is not None:
                return info
        if loose is None and use_window and best_base >= TITLE_LOOSE_MIN and gap_ok:
            loose = dict(scored[0][1])
    if loose is not None:
        info = _verify(loose["id"])
        if info is not None:
            info = dict(info)
            info["loose"] = True
        return info
    if not candidates:
        return None
    scored = sorted(((_score(row, item, window), item) for item in candidates.values()),
                    key=lambda pair: pair[0][0], reverse=True)
    best = scored[0]
    if best[0][1] < TITLE_MATCH_MIN:
        return None
    if len(scored) > 1 and best[0][0] - scored[1][0][0] < SCORE_GAP and best[0][1] < TITLE_CLEAR:
        # 同名曲有好几个稿件：宁可不填，让用户在表格里挑
        logging.debug("「%s」有多个候选（%s / %s），留空让人填",
                      title, best[1]["id"], scored[1][1]["id"])
        return {"ambiguous": True}
    return _verify(best[1]["id"])


def _has_window(window) -> bool:
    start, end = window or (None, None)
    return start is not None and end is not None


def _verify(identifier: str) -> Optional[dict]:
    """用 getthumbinfo 复核：拿权威投稿时间 / 上传者，已删除的返回 None。"""
    info = thumbinfo(identifier)
    if info is not None and info.get("uploader") is None:
        owner = nvapi_owner(identifier)
        if owner:
            info = dict(info)
            info["uploader"] = owner
    return info


def nvapi_owner(identifier: str) -> str:
    """官方 nvapi 里的上传者名字（删稿 / 非公開 也有）；拿不到返回空串。

    老稿件 `getthumbinfo` 的 `user_nickname` 常常是空的（实测 `sm8673630`），
    而 nvapi 里 `video.owner.name` 有值（实测 `sm8780736` → `DJ横山`）。
    ⚠️ nvapi 的 `count.view` / `count.like` 是**累计值**，榜单要的是当周统计值，
    所以这里只取名字，绝不拿它的数字去覆盖得点 / 再生 / 评论 / 收藏 / 点赞。
    """
    identifier = normalize_id(identifier)
    if not identifier:
        return ""
    try:
        response = http_get(NVAPI_URL.format(identifier), use_proxy=True,
                            headers=dict(NVAPI_HEADERS), timeout=REQUEST_TIMEOUT)
        payload = response.json()
    except Exception as e:                       # noqa: BLE001 - 拿不到就算了
        logging.debug("nvapi取%s失败：%s", identifier, e)
        return ""
    items = ((payload or {}).get("data") or {}).get("items") or []
    if not items or not isinstance(items[0], dict):
        return ""
    video = items[0].get("video") or {}
    owner = video.get("owner") or {}
    return str(owner.get("name") or "").strip()


# ---------------------------------------------------------------- bilibili 转载

# 站上用的 BV 号；`bilibili` 搜索里偶尔给 `bv` 小写
BV_RE = re.compile(r"\bBV[0-9A-Za-z]{10}\b")
# 搬运标题里必须写到的字样：`週刊VOCALOID #52` 是另一份榜（VOCALOID 榜），
# 拿它当 UTAU 榜的转载会写错链接，所以这里只认带 UTAU 的标题
BILIBILI_MUST = "utau"


def find_bilibili(spec: ChartSpec, index: int, ask=None) -> str:
    """找这一期的 B站转载 BV 号；找不到返回空串。

    用户 2026-11-15 报「#53 明明有 `BV11e411x7qq` 却识别不出来」。实测下来：
    搬运标题写的是 `週刊UTAU Ranking #53`，而 bilibili 的搜索对这套 2009 年的老搬运
    **基本搜不到**（`週刊UTAU Ranking #53` / `週刊UTAUランキング #53` / `周刊UTAU排行榜53`
    前十都没有；连 `週刊UTAU` 翻到第 3 页也没有；只有直接搜 BV 号才出来；
    相邻期的 `archive/related` 里也没有；搬运 UP 的空间接口要么限流、要么要 wbi 签名）。
    所以按这个顺序来：

    1. **站上已有页面**里写的 `{{BilibiliVideo|id=…}}`（最准）；
    2. 换几个更靠谱的关键词搜一遍（每个 1 次请求）；
    3. 都没有 → 由调用方传进来的 `ask()` 问用户一次（可留空），答案会被记住。

    ⚠️ 2026-11-16 复查：这条「搜不到」的结论**其实是我们自己造成的** —— 带 `buvid3` cookie
    直接调搜索接口，关键词 `週刊UTAU Ranking #53`（默认相关度排序）返回的 20 条里，
    **第 11 条**就是 `BV11e411x7qq`（`週刊UTAU Ranking #53(和谐版)`）。当时的
    `bilibili_search_items(keyword, limit=10)` 只取前 10 条、还先过一遍净化，正好把它切掉。
    现在改成**取整页 20 条自己筛**，并且把英文写法的关键词排到第一个。
    （实测 `order=pubdate` 反而搜不到，所以这里绝不加 order。）
    """
    if not index:
        return ""
    existing = page_bilibili(spec, index)
    if existing:
        logging.info("第%s期的B站转载用站上页面里写的%s", index, existing)
        return existing
    # 搬运的标题写的是英文 `週刊UTAU Ranking #53`（不是站内搜索用的 `ランキング`），所以英文写法排第一。
    # 注意 `search_term` 是「週刊UTAUランキング」——替换时要补一个空格，否则会拼成 `週刊UTAURanking`。
    latin = re.sub(r"\s+", " ", str(spec.search_term).replace("ランキング", " Ranking")).strip()
    for keyword in (f"{latin} #{index}",
                    f"{spec.search_term} #{index}",
                    f"{spec.page_prefix}{index}",
                    f"UTAU周刊 {index}"):
        for page in range(1, BILIBILI_PAGES + 1):
            check_cancelled()
            if found := _search_bilibili(keyword, index, page=page):
                logging.info("B站转载：%s（来自关键词「%s」第%d页）", found, keyword, page)
                return found
    if ask is not None:
        answer = ask()
        found = BV_RE.search(str(answer or ""))
        if found:
            logging.info("B站转载用你填的%s", found.group(0))
            return found.group(0)
    logging.info("第%s期没搜到B站转载（试了4种关键词各%d页），可在「榜单」页的「B站转载」栏直接填",
                 index, BILIBILI_PAGES)
    return ""


# 每个关键词取一整页（实测目标排在第 11 条，`limit=10` 正好把它切掉）
BILIBILI_PAGE_SIZE = 20
# 每个关键词最多翻几页（命中就停；整体最多 4×2 次请求）
BILIBILI_PAGES = 2


def _duration_seconds(value: object) -> int:
    """B站搜索结果的 `duration` → 秒（`26:43` / `1:02:03` / `1603` 都认）。"""
    text = str(value or "").strip()
    if not text:
        return 0
    if text.isdigit():
        return int(text)
    parts = text.split(":")
    try:
        numbers = [int(part) for part in parts]
    except ValueError:
        return 0
    if not numbers:
        return 0
    total = 0
    for number in numbers:
        total = total * 60 + number
    return total


def _bilibili_candidate_score(item: dict) -> int:
    """给搜索到的搬运候选打分（分高者更像「整期榜单」而不是「原创榜」）。

    #66 的坑：搜「週刊UTAU Ranking #66」第一条是 `週刊UTAU原创排行 #66`
    （`BV1hx411T75y`，10 分钟、只收原创曲），真正的搬运 `BV1ne411s74o` 是 26:43 的
    整期榜单。两者标题里都有 UTAU 与期数，所以必须再按「是不是原创榜」和「时长」筛。
    """
    title = str(item.get("title") or "")
    lowered = title.lower()
    score = 0
    if "原创" in title or "オリジナル" in title or "original" in lowered:
        score -= 100
    if "ranking" in lowered or "ランキング" in title:
        score += 30
    seconds = _duration_seconds(item.get("duration"))
    if seconds >= 1200:
        score += 40
    elif seconds >= 900:
        score += 25
    elif seconds < 300:
        score -= 30
    description = str(item.get("description") or "").lower()
    if "utau" in description:
        score += 5
    return score


def _search_bilibili(keyword: str, index: int, page: int = 1) -> str:
    """搜一页 bilibili（20 条），挑「标题里同时有 UTAU 与期数」里最像整期榜单的那条。

    **不做净化**（`purify=False`）：净化会按相关度重排/丢弃，我们要的是「整页都看一眼」；
    真正的筛选在下面自己判：先过「UTAU + 期数」，再按 `_bilibili_candidate_score` 排序
    （原创榜 / 短视频会掉到后面），见 #66 的 `BV1hx411T75y` vs `BV1ne411s74o`。
    """
    try:
        from utils.producer_template import bilibili_search_items
    except Exception as e:                       # noqa: BLE001 - 移动端没有这些依赖
        logging.debug("bilibili搜索不可用：%s", e)
        return ""
    try:
        found = bilibili_search_items(keyword, limit=BILIBILI_PAGE_SIZE, purify=False,
                                      page=page)
    except TypeError:                            # 老版本没有 page= 参数
        try:
            found = bilibili_search_items(keyword, limit=BILIBILI_PAGE_SIZE, purify=False)
        except Exception as e:                   # noqa: BLE001
            logging.debug("搜索bilibili「%s」失败：%s", keyword, e)
            return ""
    except Exception as e:                       # noqa: BLE001 - 搜不到就算了
        logging.debug("搜索bilibili「%s」失败：%s", keyword, e)
        return ""
    candidates: List[Tuple[int, str]] = []
    for item in found or []:
        name = PLAIN_TITLE_RE.sub("", str(item.get("title") or ""))
        lowered = name.lower()
        if BILIBILI_MUST not in lowered:
            continue
        if not _mentions_index(name, index):
            continue
        identifier = str(item.get("bvid") or "")
        if identifier.startswith("BV"):
            candidates.append((_bilibili_candidate_score(item), identifier))
    if not candidates:
        return ""
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return candidates[0][1]


def _mentions_index(title: str, index: int) -> bool:
    """标题里有没有「第 index 期」（`#52` / `第52期` / `♫052`，别把 `#152` 当成 52）。"""
    patterns = (rf"#\s*0*{index}(?!\d)", rf"第\s*0*{index}\s*[期回]",
                rf"♫\s*0*{index}(?!\d)", rf"(?<!\d)0*{index}\s*期")
    return any(re.search(pattern, str(title or "")) for pattern in patterns)


__all__ = ["CHARTS", "ChartSpec", "normalize_id", "parse_thumbinfo", "thumbinfo",
           "deleted_thumbinfo",
           "parse_search_ids", "search_videos", "parse_snapshot", "search_ids",
           "best_match", "parse_index", "page_video_id", "page_bilibili",
           "find_ranking_video", "parse_period", "parse_target_period", "format_publish",
           "format_row_time", "split_description", "clean_song_title", "core_title",
           "vocalist_lookup", "reset_vocalist_cache", "normalize_vocalists",
           "filter_vocalists", "vocalists_from_tags", "is_generic_vocalist_key",
           "vocalists_from_title", "first_vocalist", "fill_row", "nvapi_owner",
           "looks_like_cover", "find_bilibili", "check_cancelled", "JST", "CST", "NO_INFO_KEY",
           "EXTRA_VOCALIST_ALIASES",
           "TITLE_CLEAR", "TITLE_MATCH_MIN", "TITLE_LOOSE_MIN", "SCORE_GAP",
           "WINDOW_MARGIN_DAYS", "MAX_QUERIES", "SEARCH_LIMIT", "BILIBILI_PAGE_SIZE",
           "BILIBILI_PAGES"]

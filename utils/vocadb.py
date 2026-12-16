import json
import logging
import os
import re
import time
import urllib
from datetime import datetime
from pathlib import Path
from typing import Union, List, Dict, Optional, Sequence, Set, Tuple
from urllib.parse import urlencode

import requests

import utils.string
from config.config import get_config, get_output_path
from i18n.i18n import _
from models.creators import (Person, Creators, is_group_person, is_ignored_role,
                            merge_composer_lyricist, role_transform)
from models.song import Song, Image, get_manual_lyrics, Lyrics
from models.video import (Video, VideoSite, OtherVersion, is_auto_upload, video_from_site,
                          get_video_bilibili, repair_youtube_upload, str_to_date)
from utils import string, japanese, lyrics_editor, ai_lyrics
from utils import browser_fetch
from utils import family_template
from utils import identity
from utils import ui
from utils import at_wiki
from utils.at_wiki import get_chinese_lyrics, get_japanese_lyrics, get_vocaloid_collection_info
from utils.helpers import prompt_choices, prompt_multiline, prompt_response, http_get
from utils.image import download_thumbnail, is_jpeg, remove_black_boarders, to_jpeg
from utils.string import title_match_key
from utils.name_converter import name_shorten, engine_from_type, engine_from_bank_marker
from utils.string import split, is_empty, safe_filename

VOCADB_SONG_QUERY_URL = "https://vocadb.net/api/songs"
VOCADB_ARTIST_QUERY_URL = "https://vocadb.net/api/artists"
# 提示里给用户举例用的**真实存在**的详情地址（千万不能写成 `<歌曲ID>` 那种占位符：
# 用户 2026-10-03 直接复制粘贴，浏览器跳到了 `https://vocadb.net/Error?code=404`）。
VOCADB_JSON_EXAMPLE_URL = "https://vocadb.net/api/songs/588755/details"
# VocaDB 的 API 文档（https://wiki.vocadb.net/docs/public-api，用户 2026-10-03 让看的）
# 在「API usage rules」里明说了三件事，下面这三条常量就是照着做的：
#   ① **请用自定义 User-Agent**，方便他们识别流量来源；
#   ② **请在自己这边缓存响应**，别反复要同一份数据；
#   ③ 「不考虑服务器压力地每天几千次请求」会**被当成 DoS 封 IP**
#      → 所以加了请求间隔 + 每天次数记数（到阈值只在日志里提醒一句）。
# 它**没有**提供 API key / 白名单之类的「免过人机校验」通道：GET 本来就是匿名公开的，
# 403 那种「Just a moment...」是 Cloudflare 在域名前面挡的，跟文档里的 UA 规则无关。
VOCADB_CACHE_NAME = "vocadb_cache.json"
# 缓存文件自己的版本号。v1 → v2 的变化：**「歌名 → id」不再无条件缓存**（见
# `_ambiguous_names`）。老文件里那份「歌名 → id」是 bug 版本写的，升级时一律作废，
# 否则用户得手动删文件才能生成同名的另一首歌（用户 2026-10-25 报的）。
VOCADB_CACHE_VERSION = 2
# 缓存多久算过期：VocaDB 的数据（歌曲详情 / 歌名→id）不会天天变，7 天够用
VOCADB_CACHE_TTL = 7 * 24 * 3600
# 两次真实请求之间至少隔这么久（文档第 ③ 条）
VOCADB_MIN_INTERVAL = 1.0
# 一天内请求超过这么多次就在日志里提醒（不拦，只提醒 —— 别被当成 DoS）
VOCADB_DAILY_WARN = 500
# 被 Cloudflare 的人机校验挡住（实测 403，页面上是「Just a moment...」）时给的提示。
# 2026-10-03 用浏览器实测出来的结论（很关键，别再走弯路）：
#   * 在浏览器里 `fetch('/api/songs?...', {credentials:'include'})` → **200**；
#   * 同一个页面、同一个浏览器，`{credentials:'omit'}`（不带 Cookie）→ **403 挑战页**。
#   → 挡住的是**没有 cf_clearance 这个 Cookie**，不是请求库的 TLS 指纹、不是 UA 被拉黑。
#     所以「伪造 TLS 指纹 / 自动解验证码」那类做法对这堵墙**没有用**（实测证伪了）。
VOCADB_BLOCK_NOTICE = (
    "VocaDB 被 Cloudflare 的人机校验挡住了（HTTP 403）。**大部分情况你不用管**："
    "工具会自动借本机的 Chrome / Edge（停在屏幕外，一次约十秒）去取同一份数据。"
    "只有它也没取到时才需要你出手："
    "① 在浏览器里打开 https://vocadb.net （过掉校验），F12 → Network → 任一 vocadb.net 请求 → "
    "把请求头里 `Cookie:` 那一整行（含 cf_clearance）贴到 config.yaml 的 vocadb_cookie；"
    "② 把同一请求的 `User-Agent:` 那串也贴到 vocadb_user_agent（cf_clearance 绑 IP + UA，"
    "对不上照样 403；工具在配了 Cookie 时会自动改用浏览器 UA，但版本号对不对得靠你确认）；"
    "③ 用浏览器打开 https://vocadb.net/api/songs/588755/details ，把地址末尾那串数字换成这首歌的 ID"
    "（网站上的歌曲页地址 https://vocadb.net/S/588755 里那串数字就是 ID），把页面上那段 JSON "
    "直接粘进工具（粘过一次就永久缓存在本地，以后不用再粘）；"
    "④ 换一个没被标记的出口 IP（config.yaml 的 proxies），或过几分钟重试（工具每 60 秒自动试探一次）。")
# 挡上一次之后，这么长时间内不再去碰 VocaDB（免得一个歌名一次、连环 403）
VOCADB_BLOCK_COOLDOWN = 600
# 但冷却期内**每隔这么久放一次试探**：用户 2026-10-03「挡过一次后如果我切换 IP
# 就不要继续拦我十分钟」—— 换了代理（`config.yaml` 的 `proxies`）冷却直接作废；
# 靠 VPN 换出口（配置没变）的那种，最多等这一分钟就有下一次试探。
VOCADB_BLOCK_PROBE = 60
# ---- 「连不上」与「被 Cloudflare 挡」是两件事 --------------------------------------
# 用户 2026-11 报过：生成条目时直接弹出一串
#   HTTPSConnectionPool(host='vocadb.net', port=443): Max retries exceeded with url: …
#   (Caused by ConnectTimeoutError(… 'Connection to vocadb.net timed out. (connect timeout=30)'))
# —— 那是 requests 把网络层的超时原样抛了出来，整个生成流程就断在那儿。
# 现在：连不上先重试几次（抖动多半能自己好）→ 再借本机浏览器（它走**系统**代理，常能通）
# → 最后才抛一句能看懂的话（`VocadbOffline`）。
VOCADB_TIMEOUT = 30             # 读超时（连接成功之后等回应的时间）
# 连接超时单独给短一些：`requests` 的 timeout 只管「连着」或「读」，连不上的时候每次都等
# 30 秒、乘上重试次数就是一分半（用户看到的就是「卡很久然后报错」）。10 秒足够握手。
VOCADB_CONNECT_TIMEOUT = 10
VOCADB_CONNECT_ATTEMPTS = 3     # 连不上的情况下总共试几次
VOCADB_CONNECT_BACKOFF = (2, 5)  # 每次重试前等几秒
# 连不上之后这么久之内不再去硬试：批量生成时一首歌白等三个 30 秒超时太难受
VOCADB_OFFLINE_COOLDOWN = 120
_blocked_until = 0.0
_blocked_key = ""          # 上次被挡时的出口指纹（代理设置）
_next_probe = 0.0          # 冷却期内下一次允许试探的时刻
_offline_until = 0.0       # 上次连不上之后的避让截止时刻（见 `_offline_cooling_down()`）
_offline_key = ""          # 上次连不上时的出口指纹（换了代理就立刻再试）
_offline_error = ""        # 上次连不上的原始错误（提示里要带上）
_last_request = 0.0        # 上一次真实请求的时刻（限速用，见 `_before_request()`）
_daily_warned = False      # 今天的「请求太多」提醒过了没
_ua_notice_shown = False   # 「配了 Cookie 就自动用浏览器 UA」这条提示只记一次
_notice_shown = False      # 被挡住时的长提示只详细说一次（批量生成时别再刷屏）
_cache: Optional[dict] = None      # 本地响应缓存（见 `_load_cache()`）


class VocadbBlocked(RuntimeError):
    """VocaDB 取不到数据（被人机校验 / 限流挡住）—— 调用方拿不到就不该硬崩。"""


class VocadbOffline(VocadbBlocked):
    """连不上 VocaDB（DNS / 连接超时 / 代理没开 / TLS 握手失败）。

    与 `VocadbBlocked` 的区别：**网络层**就没通，不是 Cloudflare 在挡。所以「借浏览器」「粘
    Cookie」「粘 JSON」那几条办法都不一定管用 —— 该做的是检查网络 / `proxies`，见
    `_offline_notice()`。继承 `VocadbBlocked` 是为了让已有的 `except VocadbBlocked` 兜底逻辑
    （当「这一步没做成」处理）继续有效，不会让流程带堆栈崩掉。
    """


class FetchedResponse:
    """浏览器取回来的响应：假装是 requests 的响应，够 `.text` / `.json()` 用就行。"""

    status_code = 200

    def __init__(self, text: str) -> None:
        self.text = text
        self.headers: Dict[str, str] = {}

    def json(self):
        return json.loads(self.text)

    def raise_for_status(self) -> None:
        pass


def _with_params(url: str, params: Optional[dict]) -> str:
    """把查询参数拼进 URL —— 借浏览器取数时用。

    ⚠️ 坑（2026-10-04 踩到）：`requests` 会自己把 `params` 编进 URL，但浏览器那条路只拿到一个
    字符串 URL —— 不拼的话搜索会变成「无条件的列表」，于是一直搜不到歌。
    """
    if not params:
        return url
    query = urlencode({key: value for key, value in params.items() if value is not None})
    return f"{url}{'&' if '?' in url else '?'}{query}"


def _browser_text(url: str, params: Optional[dict] = None,
                  reason: str = "VocaDB 直接请求被挡") -> Optional[str]:
    """让**用户自己的 Chrome/Edge**（带界面、停到屏幕外）去取这份 JSON。

    用户 2026-10-04 选的就是这条路：他不想再贴 Cookie/UA（会过期）、也不想手动粘 JSON。
    实测里只有带界面的真浏览器过得了 Cloudflare（内置 WebEngine 5.15 和 headless Chrome 都不行）。
    取不到就返回 `None`，调用方退回「给提示 + 手动粘」那条老路 —— **绝不会挂死**（各有硬超时）。

    `reason` 只影响日志里的那一句话：被 Cloudflare 挡和连不上（见 `VocadbOffline`）是两种毛病，
    浏览器这条路却都能试（它走**系统**代理，常常正好是 `requests` 没走通的那条路）。
    """
    if not browser_fetch.available():
        return None
    request_url = _with_params(url, params)
    logging.info("%s，借本机浏览器去取：%s", reason, request_url)
    text = browser_fetch.fetch_text(request_url)
    if text:
        logging.info("浏览器取到了（%s字符）", len(text))
    return text



def _proxy_key() -> str:
    """当前出口设置的指纹（`config.yaml` 的 `proxies`）—— 换代理 = 换 IP，冷却该作废。"""
    try:
        return str(get_config().proxies or "").strip()
    except Exception as e:                        # noqa: BLE001 - 配置读不到就当没变
        logging.debug("读代理设置失败（按没变处理）：%s", e)
        return ""


def _cooling_down() -> bool:
    """现在是否「刚被挡、先别请求」。

    不算冷却的两种情况（用户 2026-10-03 要求）：
    * **出口换了**（`config.yaml` 的 `proxies` 与上次不同）→ 立刻重试；
    * 到了试探间隔（`VOCADB_BLOCK_PROBE`）→ 放一次试探，恢复就继续用、还被挡就重新计时。
    """
    global _next_probe
    now = time.time()
    if now >= _blocked_until:
        return False
    if _proxy_key() != _blocked_key:
        logging.info("VocaDB冷却作废：出口（proxies）换了，重新试一次")
        return False
    if now >= _next_probe:
        _next_probe = now + VOCADB_BLOCK_PROBE
        logging.info("VocaDB冷却期内放一次试探（换过IP / 代理就能马上恢复）")
        return False
    return True


def _offline_cooling_down() -> bool:
    """刚才连不上、现在是不是「别再硬试」的窗口期（见 `VOCADB_OFFLINE_COOLDOWN`）。

    与 `_cooling_down()` 同一套规矩：**换了出口（`config.yaml` 的 proxies）就立刻再试** ——
    用户把 VPN / 代理打开之后不该还得等两分钟。
    """
    now = time.time()
    if now >= _offline_until:
        return False
    if _proxy_key() != _offline_key:
        logging.info("VocaDB不再避让：出口（proxies）换了，重新试一次")
        return False
    return True


def _is_network_error(exc: BaseException) -> bool:
    """这个异常是不是「连不上」（DNS 不解析 / 连接超时 / 代理不可用 / TLS 握手失败）。

    `requests` 把 urllib3 那层错误都包成了 `ConnectionError` / `Timeout`（都是
    `RequestException`，也即 `OSError`），所以一并认。`HTTPError`（**拿到了响应**、只是状态码
    不对）不算 —— 网络是通的，那种要交给 `_is_challenge()` / `raise_for_status()` 去处理。
    """
    if isinstance(exc, requests.exceptions.HTTPError):
        return False
    return isinstance(exc, (requests.exceptions.RequestException, OSError))


def _offline_notice(error) -> str:
    """连不上 VocaDB 时给用户看的话（`VocadbOffline` 的消息）。"""
    detail = " ".join(str(error or "").split())[:300]
    return ("连不上VocaDB（网络层就失败了，不是Cloudflare的人机校验）。\n"
            f"原始错误：{detail}\n"
            f"工具已经重试{VOCADB_CONNECT_ATTEMPTS}次、也借本机浏览器取过一次。请检查：\n"
            "① 浏览器能不能打开 https://vocadb.net ；\n"
            "② 平时靠代理 / VPN 上外网的话，把代理地址填进config.yaml的proxies"
            "（如 http://127.0.0.1:7890）—— 工具只对config.yaml里配了proxies的请求走代理；\n"
            f"③ 隔一两分钟再生成一次（连不上之后工具会先避让{VOCADB_OFFLINE_COOLDOWN}秒，"
            "免得每个歌名都白等几次超时）。")


def _http_get_with_retries(url: str, headers: Optional[Dict[str, str]] = None, **kwargs):
    """GET 一个 VocaDB 地址；**只有连不上时**才重试几次，其余错误原样抛。

    ⚠️ 不要把 403 / 404 也拿来重试：那种要交给下面的「借浏览器」「粘 JSON」流程，
    在这儿白等既慢又会被当成在刷 VocaDB（API 文档第 ③ 条）。
    """
    last: Optional[BaseException] = None
    for attempt in range(1, VOCADB_CONNECT_ATTEMPTS + 1):
        if attempt > 1:
            delay = VOCADB_CONNECT_BACKOFF[min(attempt - 2, len(VOCADB_CONNECT_BACKOFF) - 1)]
            logging.warning("连不上VocaDB（%s），%s秒后重试（第%s/%s次）：%s",
                            url, delay, attempt, VOCADB_CONNECT_ATTEMPTS, last)
            time.sleep(delay)
            _before_request()
        try:
            return http_get(url, use_proxy=True,
                            timeout=(VOCADB_CONNECT_TIMEOUT, VOCADB_TIMEOUT),
                            headers=headers or None, **kwargs)
        except Exception as exc:                  # noqa: BLE001 - 要不要重试由 `_is_network_error` 决定
            if not _is_network_error(exc):
                raise
            last = exc
    raise (last if last is not None else RuntimeError("VocaDB 请求失败"))


def reset_block() -> None:
    """手动清掉冷却（「再试一次」时用）。"""
    global _blocked_until, _blocked_key, _next_probe, _notice_shown
    global _offline_until, _offline_key, _offline_error
    _blocked_until, _blocked_key, _next_probe = 0.0, "", 0.0
    _offline_until, _offline_key, _offline_error = 0.0, "", ""
    _notice_shown = False        # 下一次真被挡了再完整说一遍处理办法


def _is_challenge(response) -> bool:
    """这个响应是不是 Cloudflare 的挑战页（或限流）。"""
    try:
        status = int(getattr(response, "status_code", 0) or 0)
    except (TypeError, ValueError):      # 测试里的 Mock / 奇怪对象：当普通响应处理
        status = 0
    if status == 429:
        return True
    if status != 403:
        return False
    body = str(getattr(response, "text", "") or "")[:600].lower()
    return "just a moment" in body or "cf-" in body or "cloudflare" in body


def _vocadb_headers() -> Dict[str, str]:
    """请求 VocaDB 时带的请求头：User-Agent + 可选的浏览器 Cookie。

    **UA 的取法（顺序）：**
    1. `vocadb_user_agent` 里填了就用它（**精确匹配**用 —— Cloudflare 的 `cf_clearance`
       绑「IP + UA」，你浏览器是什么 UA 就得填什么）；
    2. 配了 `vocadb_cookie` → 自动用 `BROWSER_USER_AGENT`（那份 Cookie 本来就是浏览器发给它的）；
    3. `vocadb_browser_ua: true` → 也用 `BROWSER_USER_AGENT`；
    4. 否则用**工具自己的 UA**（VocaDB 的 API 文档要求用自定义 UA 方便识别流量来源）。

    为什么这么绕：2026-10-03 用浏览器实测发现，挡住请求的是**缺 `cf_clearance` 那个 Cookie**
    （同一页面带 Cookie 是 200、不带就是 403），而 `cf_clearance` 绑 UA —— 所以「配了 Cookie
    却还发工具 UA」是自相矛盾的组合，会把好不容易拿到的 Cookie 白费。
    """
    global _ua_notice_shown
    try:
        config = get_config()
    except Exception as e:                        # noqa: BLE001 - 配置读不到就用默认
        logging.debug("读配置失败（按默认处理）：%s", e)
        config = None
    cookie = str(getattr(config, "vocadb_cookie", "") or "").strip()
    ua = str(getattr(config, "vocadb_user_agent", "") or "").strip()
    if not ua:
        if cookie or bool(getattr(config, "vocadb_browser_ua", False)):
            ua = identity.BROWSER_USER_AGENT
            if cookie and not _ua_notice_shown:
                _ua_notice_shown = True
                logging.info("配了vocadb_cookie → 自动用浏览器UA（cf_clearance绑IP + UA）；"
                             "如果这串UA和当初过校验的浏览器对不上，请把浏览器里那串 "
                             "User-Agent贴到config.yaml的vocadb_user_agent。")
        else:
            ua = identity.USER_AGENT
    headers = {"User-Agent": ua}
    if cookie:
        headers["Cookie"] = cookie
    return headers


def probe_access() -> Tuple[bool, str]:
    """试一次最小的 VocaDB 请求 → `(通没通, 一句人话)`。

    给「自检」用：403 就说明 Cookie 缺了 / 过期了 / UA 对不上 / 换了 IP，而不是我们代码的问题
    （2026-10-03 用浏览器实测过：同样的 URL，带浏览器那份 Cookie 是 200、不带就是 403）。
    """
    try:
        response = vocadb_get("https://vocadb.net/api/songs?query=a&maxResults=1")
    except VocadbBlocked as blocked:
        return False, str(blocked)
    except Exception as e:                        # noqa: BLE001 - 网络 / 超时都算「不通」
        return False, f"请求 VocaDB 失败：{e}"
    return True, f"VocaDB 正常（HTTP {getattr(response, 'status_code', '?')}）。"


def _budget_key() -> str:
    return time.strftime("%Y-%m-%d")


def _log_block(url: str) -> None:
    """记「被 Cloudflare 挡了」。

    `VOCADB_BLOCK_NOTICE` 很长（四条办法），批量生成时每首歌都刷一遍会把日志冲烂
    → 只详细说一次，后面的给一句话提醒。
    """
    global _notice_shown
    if _notice_shown:
        logging.error("VocaDB仍被Cloudflare挡着（%s）；处理办法见上面那条日志。", url)
        return
    _notice_shown = True
    logging.error("%s（%s）", VOCADB_BLOCK_NOTICE, url)


def _before_request() -> None:
    """真实请求之前的记账：限速（文档第 ③ 条）+ 每天次数记数。

    限速是「同一个进程内两次请求至少隔 `VOCADB_MIN_INTERVAL` 秒」，不会把整个生成流程拖慢
    （一个歌名原本只有 2~4 次请求，且有缓存时不请求）。
    """
    global _last_request, _daily_warned
    now = time.time()
    wait = VOCADB_MIN_INTERVAL - (now - _last_request)
    if wait > 0:
        time.sleep(wait)
    _last_request = time.time()
    cache = _load_cache()
    budget = cache.setdefault("requests", {"date": _budget_key(), "count": 0})
    if budget.get("date") != _budget_key():
        budget["date"], budget["count"] = _budget_key(), 0
        _daily_warned = False
    budget["count"] = int(budget.get("count", 0)) + 1
    _save_cache()
    if budget["count"] >= VOCADB_DAILY_WARN and not _daily_warned:
        _daily_warned = True
        logging.warning("今天已经向VocaDB发了%s次请求：VocaDB的API文档说「每天上千次"
                        "又不提前打招呼会被当成DoS封IP」，建议先在config.yaml里配好"
                        " proxies或检查是不是卡在重试上。", budget["count"])


def _http_page(url: str, headers: Optional[Dict[str, str]], params: Optional[dict], **kwargs):
    """发一次请求；**连不上**时按「避让 → 借浏览器 → 抛 `VocadbOffline`」那条路走。

    与 `_http_get_with_retries()` 分开：那个只管「重试几次」，这里管「重试完还是连不上怎么办」。
    返回的是 `requests` 的响应，或者借浏览器取回来的 `FetchedResponse`。
    """
    global _offline_until, _offline_key, _offline_error
    _before_request()
    try:
        response = _http_get_with_retries(url, headers, params=params, **kwargs)
    except Exception as exc:                      # noqa: BLE001 - 只处理「连不上」，其余照旧往上抛
        if not _is_network_error(exc):
            raise
        _offline_until = time.time() + VOCADB_OFFLINE_COOLDOWN
        _offline_key = _proxy_key()
        _offline_error = str(exc)
        logging.error("连不上VocaDB（%s）：%s", url, exc)
        text = _browser_text(url, params, reason="连不上 VocaDB")
        if text:
            return FetchedResponse(text)
        raise VocadbOffline(_offline_notice(exc)) from exc
    _offline_until, _offline_error = 0.0, ""       # 网络通了：避让作废
    return response


def vocadb_get(url: str, **kwargs):
    """访问 VocaDB 的 GET：带自定义 UA / Cookie，限速，连不上先重试，被挡住时重试一次再抛 `VocadbBlocked`。

    为什么要它：以前直接 `raise_for_status()`，一个 403 就把整个生成流程带堆栈打断
    （用户 2026-10-03 报的）。现在换成一句能看懂的原因，而且挡过一次之后短时间内不再请求
    —— 但**换了出口就会重试**（见 `_cooling_down()`）。
    **连不上不算被挡**（用户 2026-11 报的 `Connection to vocadb.net timed out`）：先重试几次，
    再借浏览器，最后抛 `VocadbOffline`（同样是能看懂的一句话，见 `_offline_notice()`）。
    """
    global _blocked_until, _blocked_key, _next_probe
    params = kwargs.pop("params", None)
    if _cooling_down():
        # 冷却期内也允许借浏览器：那条路有 cf_clearance，能自己恢复就不用让你等十分钟。
        text = _browser_text(url, params)
        if text:
            return FetchedResponse(text)
        raise VocadbBlocked(VOCADB_BLOCK_NOTICE)
    if _offline_cooling_down():
        # 刚连不上过：别再干等三个 30 秒超时，直接借浏览器（它走系统代理，常能通）。
        text = _browser_text(url, params, reason="刚才连不上")
        if text:
            return FetchedResponse(text)
        raise VocadbOffline(_offline_notice(_offline_error))
    headers = {**_vocadb_headers(), **(kwargs.pop("headers", None) or {})}
    response = _http_page(url, headers, params, **kwargs)
    if _is_challenge(response):
        logging.warning("VocaDB返回%s（Cloudflare人机校验）：%s；2秒后重试一次",
                        response.status_code, url)
        time.sleep(2)
        response = _http_page(url, headers, params, **kwargs)
        if _is_challenge(response):
            # 最后一条路（也是用户最省事的那条）：借本机的真浏览器去取同一个地址。
            text = _browser_text(url, params)
            if text:
                return FetchedResponse(text)
            _blocked_until = time.time() + VOCADB_BLOCK_COOLDOWN
            _blocked_key = _proxy_key()
            _next_probe = time.time() + VOCADB_BLOCK_PROBE
            _log_block(url)
            raise VocadbBlocked(VOCADB_BLOCK_NOTICE)
    response.raise_for_status()
    return response


# ---------------------------------------------------------------- 响应缓存
# VocaDB 的 API 文档第 ② 条：请在自己这边缓存响应，别反复请求同一份数据。
# 这不只是为了礼貌 —— 每个歌名原本要 2~4 次请求，同一个条目反复生成时全是白发的，
# 而请求发得越少，越不容易再撞上 Cloudflare 的人机校验 / IP 封禁。
# 文件落在 `output/vocadb_cache.json`（与 `category_cache.json` 同处，可随手删）。


def _cache_path() -> Optional[Path]:
    try:
        return Path(get_output_path()) / VOCADB_CACHE_NAME
    except Exception as e:                        # noqa: BLE001 - 拿不到目录就不缓存
        logging.debug("取输出目录失败（VocaDB缓存这次不落盘）：%s", e)
        return None


def _load_cache() -> dict:
    global _cache
    if _cache is None:
        _cache = {"songs": {}, "searches": {}, "requests": {}, "artists": {}}
        path = _cache_path()
        if path is not None and path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    for key in ("songs", "searches", "requests", "artists"):
                        value = data.get(key)
                        if isinstance(value, dict):
                            _cache[key] = value
                    try:
                        version = int(data.get("version") or 0)
                    except (TypeError, ValueError):
                        version = 0
                    if version < VOCADB_CACHE_VERSION:
                        # v1 连「歌名 → id」也缓存：同名的歌有十几首（《パンドラ》实测 19 首），
                        # 第一首选过之后第二首也被直接当成它，连「请选择」都不问了，重启也没用。
                        # 歌名不足以定位一首歌 → 这份作废（按 id 存的详情缓存留着无害）。
                        logging.info("VocaDB缓存是旧格式（v%s），清掉「歌名 → id」那一份",
                                     version or "?")
                        _cache["searches"] = {}
            except (ValueError, OSError) as e:
                logging.warning("VocaDB缓存读不出来（当作没有）：%s", e)
    return _cache


def _save_cache() -> None:
    path = _cache_path()
    if path is None or _cache is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({**_cache, "version": VOCADB_CACHE_VERSION},
                                   ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        logging.debug("VocaDB缓存写不进去（忽略）：%s", e)


def clear_cache() -> None:
    """清空 VocaDB 的本地缓存（想强制重新联网取数时用）。"""
    global _cache
    _cache = None
    _ambiguous_names.clear()
    path = _cache_path()
    if path is not None and path.is_file():
        try:
            path.unlink()
        except OSError as e:
            logging.debug("删VocaDB缓存失败（忽略）：%s", e)


def _cache_lookup(bucket: str, key: str):
    entry = _load_cache()[bucket].get(str(key))
    if not isinstance(entry, dict):
        return None
    if time.time() - float(entry.get("at", 0) or 0) > VOCADB_CACHE_TTL:
        return None
    return entry.get("value")


def cached_song_payload(song_id) -> Optional[dict]:
    """命中过期的歌曲详情 JSON 就返回它（**包括**用户手动粘进来的那份）。"""
    value = _cache_lookup("songs", song_id)
    return value if isinstance(value, dict) else None


def store_song_payload(song_id, payload: dict) -> None:
    if payload and song_id:
        _load_cache()["songs"][str(song_id)] = {"at": time.time(), "value": payload}
        _save_cache()


def cached_song_id(name: str) -> Optional[str]:
    value = _cache_lookup("searches", name)
    return str(value) if value else None


def store_song_id(name: str, song_id) -> None:
    """歌名 → id 的缓存：**只记命中**（搜不到的不记，免得歌后来录入了还一直说没有）。

    ⚠️ 只有「这个名字在 VocaDB 上只对到一首歌」时才可以记（见 `remember_song_id()`）：
    歌名不足以定位一首歌，VocaDB 上《パンドラ》同名就有 19 首。
    """
    if song_id:
        _load_cache()["searches"][str(name)] = {"at": time.time(), "value": str(song_id)}
        _save_cache()


def forget_song_id(name: str) -> None:
    """删掉「歌名 → id」这一条（同名不同曲时用：光凭歌名定位不到一首歌）。"""
    if _load_cache()["searches"].pop(str(name or ""), None) is not None:
        _save_cache()


# 本次运行里「这个名字对到好几首歌」的歌名（由 `search_song_id()` 记下）。
# 实测（用户 2026-10-25 报）：VocaDB 上《パンドラ》有 19 首同名原创曲 —— 生成过 buzzG 那首
# 之后，再生成**やしきん**那首时也被直接当成 360461（连「请选择」都不问，重启也改不回来），
# 因为它被写进了「歌名 → id」的磁盘缓存。所以这类名字**绝不写那条缓存**。
_ambiguous_names: Set[str] = set()


def ambiguous_name(name: str) -> bool:
    """这个名字今天是不是「对到好几首歌」（`search_song_id()` 里问过用户选哪首）。"""
    return str(name or "") in _ambiguous_names


def remember_song_id(name: str, song_id) -> None:
    """按「名字够不够唯一」决定记不记「歌名 → id」。

    唯一 → 记下来（同一个条目再生成时一次请求都不发）；
    不唯一 → **删掉**旧记录，下次照样让用户选（`search_song_id()` 会先搜一遍）。
    """
    if ambiguous_name(name):
        forget_song_id(name)
    else:
        store_song_id(name, song_id)



# 这些 artistType 都是「歌手」（唱的人）：名字统一过一遍 `name_shorten`，
# 把声库前缀 / 版本后缀砍掉（`初音ミク V4X (Original)` → 初音ミク、
# `Synthesizer V AI Megpoid` → Megpoid）。以前只认 'Vocaloid' 一种，
# 于是 Synthesizer V / CeVIO / NEUTRINO 的歌姬名会整串漏进条目（用户 2026-09 报的《小小星座》）。
VOICE_ARTIST_TYPES = {'Vocaloid', 'UTAU', 'CeVIO', 'SynthesizerV', 'NEUTRINO', 'VoiSona',
                      'VOICEPEAK', 'Voicepeak', 'NewType', 'OtherVoiceSynthesizer',
                      # VocaDB 的 ArtistType 枚举里另外几种声库类型，同样是「唱的人」：
                      # 名字一样要砍声库后缀，而且 `name_converter` 就照这个类型认引擎
                      'Voiceroid', 'VOICEVOX', 'AIVOICE', 'ACEVirtualSinger'}

# VocaDB 的 `additionalNames` 是**逗号分隔**的一串别名（`DeadballP, DEADBALL P, デP, …`）。
# 只能按这些分隔符切，绝不按空格切（见 `parse_additional_names()`）。
_ALIAS_SEPARATOR_RE = re.compile(r"\s*[,，、;；/／]\s*")

PARAMS_BROAD = {
    'start': 0,
    'maxResults': 50,
    'fields': 'None',
    'lang': 'Default',
    'nameMatchMode': 'Exact',
    'sort': 'PublishDate',
    'childTags': 'false',
    'artistParticipationStatus': 'Everything',
    'onlyWithPvs': 'false',
    'getTotalCount': 'true'
}

PARAMS_NARROW = {**PARAMS_BROAD,
                 'songTypes': 'Original'}


COLLECTION_SEASONS_JA = {
    'Winter': '冬',
    'Spring': '春',
    'Summer': '夏',
    'Autumn': '秋',
    'Fall': '秋',
}

COLLECTION_NAME_PATTERN = re.compile(
    r"The VOCALOID Collection\s+(20\d{2})\s+(Winter|Spring|Summer|Autumn|Fall)",
    re.IGNORECASE)


def collection_name_to_japanese(name: str) -> str:
    """将VocaDB返回的英文活动名转换为日文（如 The VOCALOID Collection 2024 Winter -> ボカコレ2024冬）。"""
    if 'ボカコレ' in name:
        return name
    match = COLLECTION_NAME_PATTERN.search(name)
    if match:
        return f"ボカコレ{match.group(1)}{COLLECTION_SEASONS_JA[match.group(2)]}"
    return name


def get_vocaloid_collection_event(release_events: list):
    for release_event in release_events or []:
        event = release_event.get('event', release_event)
        name = event.get('name', '') if isinstance(event, dict) else str(event)
        if 'ボカコレ' in name or 'VOCALOID Collection' in name:
            return collection_name_to_japanese(name)
    return None


def prompt_vocaloid_collection_details(event_name: str):
    """问用户赛道与名次（**兑底路径**：活动模板取不到时才走）。

    选项按 `family_template.COLLECTION_TRACKS`（TOP100 / TOP30 / ROOKIE / REMIX）来，
    最后多一个「榜外」——实测 2023秋 / 2024春 / 2024夏 / 2025春 这几届 wiki 上没有模板，
    只能走这条路。
    """
    tracks = list(family_template.COLLECTION_TRACKS)
    choice = prompt_choices(
        _("collection_track").format(name=event_name),
        [*tracks, _("not_ranked")])
    if choice == len(tracks) + 1:
        return family_template.UNRANKED_TRACK, None
    track = tracks[choice - 1]
    rank = prompt_response(
        _("collection_rank").format(track=track),
        validity_checker=lambda value: value.isdigit() and int(value) > 0)
    return track, rank


def detect_collection_details(event_name: str, page_name: str,
                              ja_name: str = "",
                              producers: Sequence[str] = ()):
    """活动 → （各赛道的 [(赛道, 名次), …], 主赛道, 主名次）。

    赛道 / 名次 VocaDB 都没有（releaseEvents 只说明「参加了哪一届」），所以去**爬那一届的
    活动模板**（`The VOCALOID Collection2022春`）现读：榜单按名次分段（`61-70位`）、段内按
    名次排列，所以名次能直接算出来；TOP100 / TOP30 / ROOKIE / REMIX **多个赛道都在就都返回**
    （实测 涅槃(HotaRu)：TOP100 第 70 名 + ROOKIE 第 42 名）。
    哪个赛道都没有（含列在「未上榜歌曲」里）→ 榜外。
    模板取不到（不存在 / 网络失败）才退回问用户，那时只问得出一个赛道。

    `producers` 是本曲 P主名：同一届可能有好几首同名的歌（实测两首《EDEN》），
    靠它才认得出 `歌名(我们的P主)` 那一行，否则名次会算到别人头上（用户 2026-10-28）。
    """
    template = family_template.collection_template_name(event_name)
    places = family_template.find_collection_places(template, page_name, ja_name, producers)
    if places is None:                                    # 模板读不到 → 照旧问用户
        track, rank = prompt_vocaloid_collection_details(event_name)
        ranked = [(track, int(rank))] if (track in family_template.COLLECTION_TRACKS
                                          and rank and str(rank).isdigit()) else []
        return ranked, track, rank
    if not places:                                        # 各榜都没有（也没有列在别处）
        return [], family_template.UNRANKED_TRACK, None
    ranked = [(place.track, place.rank) for place in places]
    for place in places:
        logging.info("活动模板%s：本曲在%s（%s）",
                     template, place.section or place.track,
                     f"第{place.rank}名" if place.rank else "无名次")
    primary = places[0]
    return (ranked, primary.track,
            None if primary.rank is None else str(primary.rank))


def artist_aliases(name: str) -> List[str]:
    """按名字在 VocaDB 上找艺术家（P主），返回它的别名表 —— 里面那个 ASCII 名就是罗马音。

    同名条目给**旧条目**起名字时用它兜底（见 `utils.disambig.move_target`）：
    实测 `雄之助` → artist 23981，`additionalNames = "Yunosuke, 유노스케"` → `Yunosuke`。
    ⚠️ **必须带 `fields=AdditionalNames`**：不传这个字段，`additionalNames` 返回 null。
    查不到 / 网络失败返回空表（调用方退回用原名）。
    """
    name = str(name or "").strip()
    if not name:
        return []
    try:
        resp = vocadb_get(VOCADB_ARTIST_QUERY_URL, params={
            "query": name, "lang": "Default", "maxResults": 5,
            "fields": "AdditionalNames", "nameMatchMode": "Auto"})
        items = resp.json().get("items") or []
    except Exception as e:                        # 查不到就当没有别名，别把生成流程打断
        logging.warning("查%s的VocaDB艺术家信息失败：%s", name, e)
        return []
    exact = [item for item in items if str(item.get("name") or "").strip() == name]
    for item in exact or items:                   # 同名优先，否则就取第一条
        aliases = parse_additional_names(item.get("additionalNames"))
        if aliases:
            return aliases
    return []


# 一次向 VocaDB 要几首歌（API 的上限就是 100）
ARTIST_SONG_BATCH = 100
# 歌姬曲库缓存在 `output/vocadb_cache.json` 里的桶名（见 `_load_cache()`）
_ARTIST_BUCKET = "artists"


_LATIN_TOKEN_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z\-]*")
_VOICE_TYPES = frozenset(VOICE_ARTIST_TYPES)

# 西里尔 / 希腊字母里**长得和拉丁字母一模一样**的那些：VocaDB 上 ONE 写成 `OИE`
# （И 是西里尔字母），签名会把 `ONE` 算成 `oe`，于是她的红链殿堂曲一条都补不上
# （用户 2026-12-14 报「ONE 的模板没有收录没有条目的歌曲」）。按**长相**折回拉丁字母。
_HOMOGLYPHS = str.maketrans({
    "А": "A", "В": "B", "С": "C", "Е": "E", "Н": "H", "І": "I", "Ј": "J",
    "К": "K", "М": "M", "О": "O", "Р": "P", "Ѕ": "S", "Т": "T", "У": "Y",
    "Х": "X", "И": "N", "а": "a", "в": "b", "с": "c", "е": "e", "н": "h",
    "і": "i", "ј": "j", "к": "k", "м": "m", "о": "o", "р": "p", "ѕ": "s",
    "т": "t", "у": "y", "х": "x", "и": "n",
    "Α": "A", "Β": "B", "Ε": "E", "Ζ": "Z", "Η": "H", "Ι": "I", "Κ": "K",
    "Μ": "M", "Ν": "N", "Ο": "O", "Ρ": "P", "Τ": "T", "Υ": "Y", "Χ": "X",
})


def normalize_homoglyphs(text) -> str:
    """把「长得像拉丁字母的西里尔 / 希腊字母」折回拉丁字母（`OИE` → `ONE`）。"""
    return str(text or "").translate(_HOMOGLYPHS)


def latin_signature(text) -> str:
    """名字里的拉丁字母/数字（小写、去符号），用来跨中日文写法认人。

    VocaDB 上叫 `SF-A2 開発コード miki`，站上条目叫「SF-A2开发代号miki」——
    「开発/開発/开发代号」这些字谁跟谁都不一样，但拉丁部分 `SF-A2`、`miki` 是一样的。
    西里尔 / 希腊的同形字先折回拉丁字母（`OИE` → `ONE`，用户 2026-12-14 报的 ONE）。
    """
    return re.sub(r"[^0-9a-z]", "", normalize_homoglyphs(text).lower())


def _latin_tokens(text) -> List[str]:
    """名字里长度 ≥3 的拉丁词（`SF-A2开发代号miki` → `['SF-A2', 'miki']`）。"""
    tokens = []
    for token in _LATIN_TOKEN_RE.findall(str(text or "")):
        signature = latin_signature(token)
        if len(signature) >= 3 and signature not in [latin_signature(value) for value in tokens]:
            tokens.append(token)
    return tokens


def find_artist(candidates) -> Optional[dict]:
    """按名字在 VocaDB 上找艺术家（歌姬 / P主）→ `{'id','name','aliases','type'}`。

    与 `artist_aliases()` 的区别：那个只要别名（给同名条目起名用），这里要 **artist id** ——
    歌姬模板拿它去列这位歌姬的曲库（见 `artist_songs()`，用户 2026-10-12）。

    站上的歌姬名是**条目名（中文）**、VocaDB 上是日文名，所以调用方给一串候选名
    （见 `vocalist_template._vocadb_artist_names()`）。以前只认「`name` 与候选名完全相等」，
    于是 VOCALOID 的 Lily 找不到 —— VocaDB 上她是 artist 139：`name = Lily`、
    `additionalNames = リリィ`、`artistType = Vocaloid`；`nameMatchMode=Auto` 的前 25 条
    里没有她，Lily 的红链殿堂曲这一步就静默跳过了（用户 2026-12-13 报 Lily 模板只有
    有条目的曲子）。现在：

    * 名字对得上 **或** 候选名出现在 `additionalNames` 别名里都算命中；
    * 先查 `Auto`，没有「唱的人」（`VOICE_ARTIST_TYPES`）就再用 `Exact` 查一次；
    * 候选择优顺序：唱的人优先、名字完全相等优先（`(voice, exact)` 降序），避免同名
      Producer / Illustrator 把曲库带偏；
    * 与 `artistType` 无关的别名命中只当兜底，仍优先精确名字。

    查不到返回 `None`；被人机校验挡住时抛 `VocadbBlocked`（调用方当「这一步没做成」处理）。
    """
    wanted = [str(name or "").strip() for name in
              ([candidates] if isinstance(candidates, str) else list(candidates or []))]
    wanted = [name for name in dict.fromkeys(wanted) if name]
    if not wanted:
        return None
    cache_key = "find:" + "|".join(wanted)
    cached = _cache_lookup(_ARTIST_BUCKET, cache_key)
    if isinstance(cached, dict):
        return cached

    def items_of(name: str, mode: str) -> list:
        """按名字查一次 VocaDB 艺术家；`nameMatchMode` 见调用处。"""
        response = vocadb_get(VOCADB_ARTIST_QUERY_URL, params={
            "query": name, "lang": "Default", "maxResults": 25,
            "fields": "AdditionalNames", "nameMatchMode": mode})
        return response.json().get("items") or []

    for name in wanted:
        ranked = []                          # [(排序键, item)]
        for mode in ("Auto", "Exact"):
            try:
                items = items_of(name, mode)
            except VocadbBlocked:
                raise
            except Exception as e:           # 查不到 / 网络抖动都当「这条路走不通」
                logging.warning("在VocaDB上找艺术家「%s」失败：%s", name, e)
                return None
            for item in items:
                if not item.get("id"):
                    continue
                title = str(item.get("name") or "").strip()
                aliases = [str(alias).strip()
                           for alias in parse_additional_names(item.get("additionalNames"))]
                exact = title == name
                if not (exact or name in aliases):
                    continue
                voice = str(item.get("artistType") or "") in VOICE_ARTIST_TYPES
                ranked.append(((voice, exact), item))
            if any(key[0] for key, _item in ranked):
                break                        # 已经找到唱的人了，不用再 Exact 查一遍
        if not ranked:
            continue
        ranked.sort(key=lambda pair: (pair[0][0], pair[0][1]), reverse=True)
        item = ranked[0][1]
        aliases = parse_additional_names(item.get("additionalNames"))
        found = {"id": item.get("id"), "name": str(item.get("name") or name).strip(),
                 "aliases": aliases, "type": str(item.get("artistType") or "")}
        # 只缓存**查到的**：查不到可能是这一趟网络抖动，缓存 7 天会把这条路白关掉
        _load_cache()[_ARTIST_BUCKET][cache_key] = {"at": time.time(), "value": found}
        _save_cache()
        return found

    # 最后一条路：中日文写法对不上、但拉丁部分一样（用户 2026-12-13 报 miki：
    # 站上「SF-A2开发代号miki」，VocaDB「SF-A2 開発コード miki」，精确名与别名全不相等，
    # 于是 miki 的红链曲一首都没补）。按拉丁签名认人，只认「唱的人」，避免同名 P主 带偏。
    found = _find_artist_by_latin(wanted, items_of)
    if found:
        _load_cache()[_ARTIST_BUCKET][cache_key] = {"at": time.time(), "value": found}
        _save_cache()
    return found


def _find_artist_by_latin(wanted: List[str], items_of) -> Optional[dict]:
    """拉丁部分对得上就算命中（`SF-A2开发代号miki` ↔ `SF-A2 開発コード miki`）。"""
    signatures = []
    for name in wanted:
        signature = latin_signature(name)
        if len(signature) >= 4 and signature not in signatures:
            signatures.append(signature)
    if not signatures:
        return None
    queries = []
    for name in wanted:
        queries.extend(_latin_tokens(name))
    queries = [query for query in dict.fromkeys(queries) if query][:4]
    items = []
    for query in queries:
        try:
            items.extend(items_of(query, "Auto"))
        except VocadbBlocked:
            raise
        except Exception as e:              # noqa: BLE001 - 这条路走不通就放弃
            logging.warning("在VocaDB上用「%s」找艺术家失败：%s", query, e)
            continue
    best = None
    for item in items:
        if not item.get("id") or str(item.get("artistType") or "") not in _VOICE_TYPES:
            continue
        names = [str(item.get("name") or "")] + list(parse_additional_names(item.get("additionalNames")))
        for name in names:
            signature = latin_signature(name)
            if not signature:
                continue
            if any(one == signature or (len(one) >= 6 and one in signature) for one in signatures):
                item = dict(item)
                item["_latin"] = signature
                best = item
                break
        if best:
            break
    if not best:
        return None
    aliases = parse_additional_names(best.get("additionalNames"))
    logging.info("VocaDB上按拉丁写法认出「%s」是artist %s（%s）",
                 " / ".join(wanted), best.get("id"), best.get("name"))
    return {"id": best.get("id"), "name": str(best.get("name") or wanted[0]).strip(),
            "aliases": aliases, "type": str(best.get("artistType") or "")}


def _artist_base(name: str) -> str:
    """歌姬名去掉末尾的声库 / 版本括注：`Fukase (Unknown)` → `Fukase`。

    VocaDB 把同一位歌姬的每个声库都建成独立的「唱的人」实体，名字尾巴上挂着括注
    （`音街ウナ (Vocaloid)`、`東北きりたん (NEUTRINO)`）。只按**完全相等**认人时这些实体
    一个都合并不上（用户 2026-12-14 报音街鳗的曲库只读到 7 首）。
    """
    text = str(name or "").strip()
    while True:
        stripped = re.sub(r"\s*[（(][^（）()]*[）)]\s*$", "", text).strip()
        if stripped == text or not stripped:
            return text
        text = stripped


_ARTIST_TYPE_ORDER = ("Vocaloid", "CeVIO", "SynthesizerV", "NEUTRINO", "VoiSona",
                      "VOICEPEAK", "Voicepeak", "UTAU", "Voiceroid", "VOICEVOX",
                      "AIVOICE", "ACEVirtualSinger", "NewType", "OtherVoiceSynthesizer")


def find_artists(candidates, limit: int = 8) -> List[dict]:
    """按名字在 VocaDB 上找出**所有**「唱的人」实体（同一位歌姬往往有好几个声库实体）。

    `find_artist()` 只挑一个（名字 / 别名完全相等），够回答「这条 PV 是谁唱的」；
    但 VocaDB 按声库把同一位歌姬拆成多个实体，只挑一个会把曲库砍掉大半 ——
    实测音街鳗 6 个实体（被挑中的那个只有 7 首，合并后 4436 首）、東北きりたん 10 个、
    足立レイ 10 多个、Megpoid / Fukase 各好几个（用户 2026-12-14 报「模板没有收录
    没有条目的歌曲」，根因就是这个）。

    选人条件：`artistType` 是「唱的人」，且「名字 / 别名完全相等」**或**「去掉括注后相等」
    （`Fukase (Unknown)`、`音街ウナ (Vocaloid)`）。排序：完全相等 > 别名 / 括注相等，
    同档按引擎主流程度；最多返回 `limit` 个。查不到返回空表；
    被人机校验挡住时抛 `VocadbBlocked`（调用方当「这一步没做成」）。
    """
    wanted = [str(name or "").strip() for name in
              ([candidates] if isinstance(candidates, str) else list(candidates or []))]
    wanted = [name for name in dict.fromkeys(wanted) if name]
    if not wanted:
        return []
    try:
        limit = max(0, int(limit or 0))
    except (TypeError, ValueError):
        limit = 0
    if not limit:
        return []
    cache_key = "artists:" + "|".join(wanted)
    cached = _cache_lookup(_ARTIST_BUCKET, cache_key)
    if isinstance(cached, list):
        return [item for item in cached if isinstance(item, dict)][:limit]

    def items_of(name: str, mode: str) -> list:
        response = vocadb_get(VOCADB_ARTIST_QUERY_URL, params={
            "query": name, "lang": "Default", "maxResults": 25,
            "fields": "AdditionalNames", "nameMatchMode": mode})
        return response.json().get("items") or []

    bases = {_artist_base(name) for name in wanted}
    ranked: Dict[int, Tuple[tuple, dict]] = {}
    for name in wanted:
        base_of_name = _artist_base(name)
        for mode in ("Auto", "Exact"):
            found_here = False
            try:
                items = items_of(name, mode)
            except VocadbBlocked:
                raise
            except Exception as e:            # noqa: BLE001 - 网络抖动：用已经找到的
                logging.warning("在VocaDB上找艺术家「%s」失败：%s", name, e)
                items = []
            for item in items:
                if not item.get("id"):
                    continue
                artist_type = str(item.get("artistType") or "")
                if artist_type not in _VOICE_TYPES:
                    continue                  # 同名的 P主 / 插画师不要
                title = str(item.get("name") or "").strip()
                aliases = [str(alias).strip() for alias in
                           parse_additional_names(item.get("additionalNames"))]
                base = _artist_base(title)
                exact = title == name
                alias_hit = name in aliases
                base_hit = base == base_of_name or base in bases or any(
                    _artist_base(alias) == base_of_name for alias in aliases)
                if not (exact or alias_hit or base_hit):
                    continue
                try:
                    order = _ARTIST_TYPE_ORDER.index(artist_type)
                except ValueError:
                    order = len(_ARTIST_TYPE_ORDER)
                rank = (exact, alias_hit or base_hit, -order)
                key = int(item.get("id"))
                if key not in ranked or rank > ranked[key][0]:
                    ranked[key] = (rank, item)
                found_here = True
            if found_here:
                break                         # Auto 已经找到唱的人，不必再 Exact 查一遍
    if not ranked:
        return []
    artists = []
    for _rank, item in sorted(ranked.values(), key=lambda pair: pair[0], reverse=True)[:limit]:
        artists.append({"id": item.get("id"),
                        "name": str(item.get("name") or "").strip() or wanted[0],
                        "aliases": parse_additional_names(item.get("additionalNames")),
                        "type": str(item.get("artistType") or "")})
    _load_cache()[_ARTIST_BUCKET][cache_key] = {"at": time.time(), "value": artists}
    _save_cache()
    logging.info("VocaDB上「%s」对应%d个唱的人实体：%s", " / ".join(wanted), len(artists),
                 "、".join(f"{artist['name']}({artist['type']})" for artist in artists))
    return artists


def _artist_song(item: dict) -> dict:
    """VocaDB 歌曲列表项 → 歌姬模板要的四个字段（名字 / 投稿日期 / 歌姬 / PV）。"""
    names = [str(item.get("defaultName") or "").strip(), str(item.get("name") or "").strip()]
    date = str(item.get("publishDate") or "")[:10]
    singers = (str(artist.get("name") or "").strip() for artist in item.get("artists") or []
               if str(artist.get("categories") or "") == "Vocalist"
               or artist.get("artistType") in VOICE_ARTIST_TYPES)
    return {"name": next((value for value in names if value), ""),
            "id": item.get("id") or 0,
            "date": date if len(date) == 10 else "",
            "songType": str(item.get("songType") or ""),
            "singers": tuple(value for value in singers if value),
            "pvs": tuple((str(pv.get("service") or ""), str(pv.get("pvId") or ""))
                         for pv in item.get("pvs") or [])}


def search_songs(query: str, limit: int = 8) -> List[dict]:
    """按曲名在 VocaDB 上搜歌曲 → `_artist_song()` 同款字典（`songType` / `pvs` / `date`）。

    给「殿堂页漏写 `(翻)`，但 VocaDB 上有更早的同名原曲」的翻唱核对用
    （实测 `はらぺこあおむし`：原曲 123884 是 2015-02-24 的 Original，东北切蒲英版
    2021 年才投在 YouTube，殿堂页没写 `(翻)`）。查不到返回空表；被挡时抛
    `VocadbBlocked`，调用方当「这一步没做成」；结果按 `searches` 桶缓存。
    """
    wanted = str(query or "").strip()
    if not wanted:
        return []
    try:
        limit = max(1, int(limit or 0))
    except (TypeError, ValueError):
        limit = 8
    cache_key = f"songs:{wanted}"
    cached = _cache_lookup("searches", cache_key)
    if isinstance(cached, list):
        return [item for item in cached if isinstance(item, dict)][:limit]
    response = vocadb_get(VOCADB_SONG_QUERY_URL, params={
        "query": wanted, "maxResults": limit, "lang": "Default",
        "fields": "AdditionalNames,Artists,PVs"})
    items = response.json().get("items") or []
    found = [_artist_song(item) for item in items if item.get("id")]
    _load_cache()["searches"][cache_key] = {"at": time.time(), "value": found}
    _save_cache()
    return found[:limit]


# 歌姬曲库的**分片缓存**：VocaDB 的 `/api/songs` 一次最多回 100 条，像「镜音铃」这种
# 3.3 万首的歌姬一次翻完要 300 多次请求、6 分钟，中途一断整份作废（用户 2026-12-14 问
# 「怎么读 33283 首」）。所以改成一片一片落盘：
#
#     output/vocadb/artist-<id>/manifest.json      ← 总数、已读分片表、更新时间
#     output/vocadb/artist-<id>/chunk-<start>.json ← 每 100 首一片
#
# 拿到一片就**原子写盘**（先写 .tmp 再 `os.replace`），被限速 / 断线 / 关程序都不丢已读部分；
# 下次从缺口接着读。`python -m utils.vocadb --prefetch <歌姬>` 可以专门预读整份曲库。
ARTIST_CHUNK_DIR = "vocadb"
# 单片多久算过期（VocaDB 数据不常变，30 天足够；过期就重读这一片）
ARTIST_CHUNK_TTL = 30 * 24 * 3600
# 清单（主要为了 totalCount）7 天重问一次
ARTIST_MANIFEST_TTL = 7 * 24 * 3600


def _artist_root() -> Optional[Path]:
    try:
        return Path(get_output_path()) / ARTIST_CHUNK_DIR
    except Exception as e:                        # noqa: BLE001 - 拿不到目录就不落盘
        logging.debug("取输出目录失败（歌姬曲库这次不落盘）：%s", e)
        return None


def _artist_dir(artist_id) -> Optional[Path]:
    """`output/vocadb/artist-<id>/`（id 里的特殊字符换成 `-`）。"""
    root = _artist_root()
    if root is None:
        return None
    value = re.sub(r"[^0-9A-Za-z_-]+", "-", str(artist_id or "").strip()) or "unknown"
    return root / f"artist-{value}"


def _read_json_file(path: Optional[Path]) -> Optional[dict]:
    if path is None or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        logging.debug("读曲库缓存%s失败（当作没有）：%s", path, e)
        return None
    return data if isinstance(data, dict) else None


def _write_json_file(path: Optional[Path], data: dict) -> None:
    """原子写 JSON：先写 `.tmp` 再 `os.replace`，断电也不会留下半个文件。"""
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + ".tmp")
        temp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(temp, path)
    except OSError as e:
        logging.debug("写曲库缓存%s失败（忽略）：%s", path, e)


def _manifest_path(artist_id) -> Optional[Path]:
    folder = _artist_dir(artist_id)
    return None if folder is None else folder / "manifest.json"


def _chunk_path(artist_id, start: int) -> Optional[Path]:
    folder = _artist_dir(artist_id)
    return None if folder is None else folder / f"chunk-{int(start)}.json"


def _write_manifest(artist_id, manifest: dict) -> None:
    _write_json_file(_manifest_path(artist_id), manifest)


def _artist_params(artist_id) -> dict:
    """列歌姬曲库的查询参数（与 `artist_songs()` 以前手写的那份一致）。"""
    return {"artistId[]": str(artist_id), "artistParticipationStatus": "Everything",
            "onlyWithPvs": "true", "fields": "Artists,PVs", "sort": "PublishDate",
            "getTotalCount": "true", "lang": "Default"}


def _daily_budget() -> int:
    """配置里的 `vocadb_daily_budget`（0 = 不限制）。"""
    try:
        value = get_config().vocadb_daily_budget
    except Exception as e:                        # noqa: BLE001 - 配置读不到就用默认
        logging.debug("读vocadb_daily_budget失败（用默认值）：%s", e)
        value = 1200
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 1200


def _budget_used() -> int:
    """今天已经向 VocaDB 发了多少次请求（`_before_request()` 记的账）。"""
    budget = _load_cache().get("requests") or {}
    if budget.get("date") != _budget_key():
        return 0
    try:
        return max(0, int(budget.get("count") or 0))
    except (TypeError, ValueError):
        return 0


def _budget_left() -> int:
    """今日还剩多少次请求（-1 = 不限制）。"""
    budget = _daily_budget()
    return -1 if budget <= 0 else max(0, budget - _budget_used())


def _artist_total(artist_id) -> int:
    """这位艺术家在 VocaDB 上有多少首带 PV 的歌（一次请求，`maxResults=1`）。"""
    try:
        response = vocadb_get(VOCADB_SONG_QUERY_URL,
                              params={**_artist_params(artist_id), "start": "0",
                                      "maxResults": "1"})
        return max(0, int(response.json().get("totalCount") or 0))
    except VocadbBlocked:
        raise
    except Exception as e:                        # noqa: BLE001 - 取不到就当没有曲库
        logging.warning("读VocaDB上artist %s的曲库总数失败：%s", artist_id, e)
        return 0


def _legacy_complete_total(artist_id) -> Optional[int]:
    """旧版整份缓存里有没有「整份曲库」→ 有就返回曲库总数（省掉一次联网）。

    旧版的 key 是 `<artist_id>:<limit>`、只留**最早 limit 首**：读到 `limit` 首还没完
    （`len == limit`）说明曲库更大、总数未知；`len < limit` 说明已经读到尾了，
    条数就是总数（实测 ONE `31062:6000` 存了 1786 首、东北切蒲英 `36207:6000` 存了 447 首）。
    """
    bucket = _load_cache().get(_ARTIST_BUCKET) or {}
    prefix = f"{artist_id}:"
    for key, entry in bucket.items():
        if not (isinstance(key, str) and key.startswith(prefix)
                and isinstance(entry, dict) and isinstance(entry.get("value"), list)):
            continue
        try:
            limit = int(key[len(prefix):] or 0)
        except ValueError:
            continue
        songs = [song for song in entry.get("value") or [] if isinstance(song, dict)]
        if songs and limit and len(songs) < limit:
            return len(songs)
    return None


def _artist_manifest(artist_id) -> dict:
    """读这位艺术家的曲库清单（`totalCount` 过期就重问一次；分片表原样保留）。"""
    manifest = _read_json_file(_manifest_path(artist_id)) or {}
    fresh = time.time() - float(manifest.get("updated", 0) or 0) <= ARTIST_MANIFEST_TTL
    if not fresh or not manifest.get("total"):
        # 先看旧版整份缓存能不能直接迁移：断网时代也能接着用以前的曲库（用户 2026-12-14）。
        total = 0 if manifest.get("chunks") else (_legacy_complete_total(artist_id) or 0)
        if total <= 0:
            total = _artist_total(artist_id)
        manifest.update({"version": 1, "artistId": str(artist_id), "total": total,
                         "updated": time.time()})
        if total > 0 and not manifest.get("chunks"):
            manifest["chunks"] = _migrate_legacy_artist_cache(artist_id, total)
        _write_manifest(artist_id, manifest)
    manifest.setdefault("version", 1)
    manifest.setdefault("artistId", str(artist_id))
    chunks = manifest.get("chunks")
    manifest["chunks"] = chunks if isinstance(chunks, dict) else {}
    return manifest


def _chunk_covering(chunks: Dict[int, int], position: int) -> Optional[Tuple[int, int]]:
    """`position` 落在哪个分片里 → `(起始, 长度)`；没落进任何分片返回 `None`。"""
    for start in sorted(chunks):
        length = chunks[start]
        if start <= position < start + length:
            return start, length
        if start > position:
            break
    return None


def _read_chunk(artist_id, start: int) -> Optional[List[dict]]:
    """读一片曲库（过期 / 读坏都返回 `None`，调用方会重读这一片）。"""
    data = _read_json_file(_chunk_path(artist_id, start))
    if not isinstance(data, dict):
        return None
    if time.time() - float(data.get("at", 0) or 0) > ARTIST_CHUNK_TTL:
        return None
    songs = data.get("songs")
    return [song for song in songs if isinstance(song, dict)] if isinstance(songs, list) else None


def _write_chunk(artist_id, start: int, songs: Sequence[dict]) -> None:
    """拿到一片就立刻落盘（断了也只丢这一片）。"""
    _write_json_file(_chunk_path(artist_id, start), {"at": time.time(),
                                                     "songs": list(songs)})


def _migrate_legacy_artist_cache(artist_id, total: int) -> Dict[int, int]:
    """旧版是「整份缓存进 `vocadb_cache.json`（key=`<id>:<limit>`）」→ 切成分片。

    迁移后旧 key 删掉；只有读完的那一份才会被旧版缓存，所以它的长度能对上
    「最早的 N 首」（`start = max(0, total - 长度)`）。
    """
    bucket = _load_cache().setdefault(_ARTIST_BUCKET, {})
    prefix = f"{artist_id}:"
    legacy = [(key, entry) for key, entry in bucket.items()
              if isinstance(key, str) and key.startswith(prefix)
              and isinstance(entry, dict) and isinstance(entry.get("value"), list)]
    if not legacy:
        return {}
    key, entry = max(legacy, key=lambda pair: len(pair[1].get("value") or []))
    songs = [song for song in entry.get("value") or [] if isinstance(song, dict)]
    for old_key, _entry in legacy:
        bucket.pop(old_key, None)
    _save_cache()
    if not songs:
        return {}
    start = max(0, total - len(songs))
    chunks: Dict[int, int] = {}
    for offset in range(0, len(songs), ARTIST_SONG_BATCH):
        piece = songs[offset:offset + ARTIST_SONG_BATCH]
        _write_chunk(artist_id, start + offset, piece)
        chunks[start + offset] = len(piece)
    logging.info("把VocaDB旧版整份曲库缓存切成%d片（artist %s，%d首）",
                 len(chunks), artist_id, len(songs))
    return chunks


def _read_chunks(artist_id, chunks: Dict[int, int], start_from: int, end: int) -> List[dict]:
    """把落在 `[start_from, end)` 里的分片按顺序拼起来（缺片跳过）。"""
    songs: List[dict] = []
    for start in sorted(chunks):
        length = chunks[start]
        if start + length <= start_from or start >= end:
            continue
        chunk = _read_chunk(artist_id, start)
        if not chunk:
            continue
        songs.extend(chunk[max(0, start_from - start):])
    return songs


def artist_catalog(artist_id, limit: int = 0, progress=None, full: bool = False) -> List[dict]:
    """这位艺术家的曲库 → 精简条目（`full=True` 读整份；否则读**最早** `limit` 首）。

    分片落盘 + 断点续读：每片 100 首，拿到就写 `output/vocadb/artist-<id>/chunk-<start>.json`，
    已有分片不再请求；今天请求数到 `vocadb_daily_budget` 就先停，日志告诉你明天用
    `python -m utils.vocadb --prefetch <歌姬>` 接着读（用户 2026-12-14）。
    """
    artist = str(artist_id or "").strip()
    try:
        limit = max(0, int(limit or 0))
    except (TypeError, ValueError):
        limit = 0
    if not artist or (not limit and not full):
        return []
    manifest = _artist_manifest(artist)
    total = int(manifest.get("total") or 0)
    if total <= 0:
        return []
    start_from, end = (0, total) if full else (max(0, total - limit), total)
    chunks = {int(key): int(value) for key, value in (manifest.get("chunks") or {}).items()
              if str(key).isdigit() and str(value).isdigit()}
    if not chunks:
        chunks = _migrate_legacy_artist_cache(artist, total)
    fetched = 0
    position = start_from
    while position < end:
        covering = _chunk_covering(chunks, position)
        if covering is not None and _read_chunk(artist, covering[0]) is not None:
            position = covering[0] + covering[1]
            continue
        if covering is not None:                  # 分片过期 / 读坏了：丢掉重读
            chunks.pop(covering[0], None)
        if _budget_left() == 0:
            logging.warning("今天已经向VocaDB发了%d次请求（上限%s次），曲库先停在这里："
                            "artist %s，已读%d/%d首；明天用 "
                            "`python -m utils.vocadb --prefetch %s` 接着读",
                            _budget_used(), _daily_budget(), artist,
                            len(_read_chunks(artist, chunks, start_from, end)),
                            end - start_from, artist)
            break
        width = min(ARTIST_SONG_BATCH, end - position)
        try:
            response = vocadb_get(VOCADB_SONG_QUERY_URL, params={
                **_artist_params(artist), "start": str(position),
                "maxResults": str(width)})
        except VocadbBlocked:
            raise
        except Exception as e:                    # noqa: BLE001 - 中途失败就用已经拿到的
            logging.warning("读VocaDB曲库（%s，start=%s）失败：%s", artist, position, e)
            break
        items = response.json().get("items") or []
        if not items:
            break
        chunk = [_artist_song(item) for item in items]
        _write_chunk(artist, position, chunk)
        chunks[position] = len(chunk)
        manifest["chunks"] = {str(key): value for key, value in chunks.items()}
        manifest["updated"] = time.time()
        _write_manifest(artist, manifest)
        fetched += len(chunk)
        position += len(chunk)
        if progress is not None:
            progress(f"正在读 VocaDB 上这位歌姬的曲库"
                     f"（{len(_read_chunks(artist, chunks, start_from, end))}"
                     f"/{end - start_from} 首）…")
    songs = _read_chunks(artist, chunks, start_from, end)
    seen = set()
    unique: List[dict] = []
    for song in songs:
        key = song.get("id") or song.get("name")
        if key in seen:
            continue
        seen.add(key)
        unique.append(song)
    if unique:
        logging.info("VocaDB曲库：artist %s共%d首，已读%d首（%d片%s）",
                     artist, total, len(unique), len(chunks),
                     f"，本次新读{fetched}首" if fetched else "")
    return unique


def artist_songs(artist_id, limit: int = 0, progress=None) -> List[dict]:
    """这位艺术家在 VocaDB 上**最早**的 `limit` 首曲子 → 精简条目（旧接口，保留）。

    每条 `{'name','id','date','singers','pvs'}`。为什么要自己列曲库：殿堂 / 传说页上的
    红链曲子只给了 PV 编号（`|nnd_id = sm…`）、**没给歌姬**，拿这些编号去这位歌姬自己的
    曲库里对，就能认出来（见 `vocalist_template.fill_red_links_from_vocadb()`）。

    ⚠️ 内部改成 `artist_catalog()` 的分片缓存：以前「翻完才存」，翻到一半断线整份作废
    （用户 2026-12-14 问「怎么读 33283 首」）；现在是每 100 首一片、断了接着读。
    被人机校验挡住时抛 `VocadbBlocked`。
    """
    return artist_catalog(artist_id, limit=limit, progress=progress)


def _int_or_zero(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _artist_string_part(artist_string: str, index: int) -> List[str]:
    """取 artistString 里「feat.」前后那半串名字（0 = P主那半，1 = 歌姬那半）。

    ⚠️ **不按空格切**（用户 2026-10-14 报）：`OSTER project` 是一个 P主，按
    `utils.string.split` 那种切法（连空格也切）会变成 `Oster` / `Project` 两个人，
    「P主」栏于是写成两个人（参 voca.wiki《Synthesizer×Dream》，站上是 `[[OSTER project]]`）。
    多个名字实际用的是逗号 / 顿号 / `&`（实测 `いるかいるか, Tanchiky feat. various`），
    所以只按 `，,、&` 切；去掉了分隔符开头 / 结尾切出来的空串（"P feat. A" → ['', 'A']）。
    没有 feat.（或只有前半）时返回空表，别让 ft. 那半截把调用方炸了。
    """
    parts = str(artist_string or "").split("feat.")
    if len(parts) <= index:
        return []
    return [name.strip() for name in re.split(r"[，,、&＆]+", parts[index])
            if not is_empty(name.strip())]


def parse_additional_names(text: str) -> List[str]:
    """VocaDB 的 `additionalNames`（一串别名）→ 别名列表。

    只按**逗号类**分隔符切，**绝不按空格切**：实测 `デッドボールP` 的别名里写着
    `Ryo Takeshita`（他本人的名字），按空格切会切出一个 `Ryo`，而 `Template:Ryo`
    属于另一位 P主（ryo / supercell）—— 于是死球P 的条目被同步进了 `Template:Ryo`
    （用户 2026-10-22 报「明明是死球P的曲子，却识别成 Ryo」）。同理 `Hatsune Miku`
    也不该被切成两个词。
    """
    return [part.strip() for part in _ALIAS_SEPARATOR_RE.split(str(text or "")) if part.strip()]


def _producers_from_roles(mapping: Dict[str, List[Person]]) -> List[Person]:
    """没有显式 `Producer` 角色时，从「作曲 → 作词 → 编曲」的人里凑 P主。

    用户 2026-11-17（diff 281254《1/20000的幸福》）：站上的 `|P主 = [[Hoso-Q]]&[[MNW]]`
    就是作曲 + 作词；VocaDB 的 `artistString`（`Hoso-Q, TRI-ReQ feat. 初音ミク`）里混着
    发布视频的社团，不能直接拿来当 P主。
    """
    people: List[Person] = []
    seen = set()
    for role in ("Composer", "Lyricist", "Arranger", "Arrange"):
        for person in mapping.get(role) or []:
            name = str(getattr(person, "name", "") or "").strip()
            if not name or name in seen or is_group_person(person):
                continue
            seen.add(name)
            people.append(person)
    return people


def _without_groups(people: Sequence[Person]) -> List[Person]:
    """去掉团队 / 社团（VocaDB 的 `Circle` / `Group` …）—— 它们不是 P主本人。"""
    return [person for person in people or [] if not is_group_person(person)]


def parse_creators(artists: list, artist_string: str) -> Creators:
    mapping: Dict[str, List[Person]] = dict()
    for artist in artists:
        artist_type = ""
        engine_hint = ""
        if 'artist' in artist:
            name = artist['artist']['name']
            artist_type = artist['artist'].get('artistType') or ""
            # 名字里带 `(VOICEPEAK)` 这类标记、而 VocaDB 的 artistType 又认不出引擎时
            # （实测《彩色粉笔装饰物》：`小春六花 (VOICEPEAK)` 的 type 是 OtherVoiceSynthesizer），
            # 就把标记当引擎提示带上 —— 名字马上要被归一化成「小春六花」了，
            # 不在这儿记下来，后面的引擎分类就只剩 CeVIO 了（用户 2026-10-05 报的）
            if not engine_from_type(artist_type):
                engine_hint = engine_from_bank_marker(name)
            if artist_type in VOICE_ARTIST_TYPES:
                # shorten names like 初音ミク V4X / Synthesizer V AI Megpoid
                name = name_shorten(name)
            names_other = parse_additional_names(artist['artist']['additionalNames'])
        else:
            name = artist['name']
            names_other = []
        roles = artist['roles']
        if roles == 'Default':
            roles = artist['categories']
        if roles == 'Other':
            continue
        roles = split(roles)
        person = Person(name.strip(), names_other, engine_hint or artist_type)
        for role in roles:
            role = role.strip()
            if is_ignored_role(role):
                # `Publisher`（发布视频的频道 / 社团）、`Other` 在站上没有对应的一栏
                continue
            if role in mapping:
                mapping[role].append(person)
            else:
                mapping[role] = [person]
    if "Vocalist" in mapping:
        vocalists: List[Person] = mapping.get("Vocalist")
    else:
        vocalists = [Person(name_shorten(n)) for n in _artist_string_part(artist_string, 1)]
    if "Producer" in mapping:
        producers = mapping.pop("Producer")
    else:
        # 没有显式 `Producer` 角色时，用「作曲 → 作词 → 编曲」的人当 P主。
        # 用户 2026-11-17（diff 281254《1/20000的幸福》）：VocaDB 的 artistString 是
        # `Hoso-Q, TRI-ReQ feat. 初音ミク`，直接取第 0 段会把**社团** TRI-ReQ 当成 P主，
        # 而站上写的是 `|P主 = [[Hoso-Q]]&[[MNW]]`（作曲 + 作词）。
        producers = _producers_from_roles(mapping)
        if not producers:
            producers = [Person(n) for n in _artist_string_part(artist_string, 0)]
    # 团队 / 社团不是 P主（`TRI-ReQ` 这种是那两个人的团队名）；剔光了就保留原样
    producers = _without_groups(producers) or producers
    staffs: dict = dict()
    for role in mapping:
        if is_ignored_role(role):
            continue
        staffs[role_transform(role)] = mapping[role]
    if "作词" not in staffs and "作曲" not in staffs:
        staffs['词曲'] = producers
    elif "作词" not in staffs:
        staffs['作词'] = producers
    elif "作曲" not in staffs:
        staffs['作曲'] = producers
    if "曲绘" not in staffs and "PV制作" in staffs:
        staffs["曲绘"] = staffs["PV制作"]
    merge_composer_lyricist(staffs)
    return Creators(producers, vocalists, staffs)


def pv_publish_date(pv: dict) -> Optional[datetime]:
    """VocaDB 给**这一支稿件**自己记的投稿日；没记返回 None。

    每个 PV 都有自己的 `publishDate`，与歌曲级的 `song.publishDate` **不是一回事**：
    实测《烏滸の沙汰》（VocaDB id 301512）歌曲级写的是 `2020-11-15`（旧值 / 错值），
    而 nico 稿件 sm41195996 自己那条 PV 写的是 `2022-10-08` —— 与站上（revid 276140）
    以及「参加 ボカコレ2022秋」一致。站点抓不到（稿件非公開 / 网络失败）时以前一律退回
    **歌曲级**的日期，条目就写成了 `2020年11月15日投稿至niconico`（用户 2026-10-27 报）。
    """
    value = str((pv or {}).get("publishDate") or "").strip()
    if not value:
        return None
    date = str_to_date(value)
    return date if date.year >= 2000 else None


def video_date_fallback(pv: dict, date_fallback: datetime) -> datetime:
    """稿件自己的 `publishDate` 优先，没有才用调用方给的（歌曲级）日期。"""
    return pv_publish_date(pv) or date_fallback


def parse_videos(videos: list, date_fallback: datetime = datetime.fromtimestamp(0)) -> List[Video]:
    service_to_site: dict = {
        'NicoNicoDouga': VideoSite.NICO_NICO,
        'Youtube': VideoSite.YOUTUBE
    }
    selected_pvs = {}
    for v in videos:
        service = v['service']
        if v['pvType'] != 'Original' or service not in service_to_site:
            continue
        # YouTube 自动生成的 `… - Topic` 代传不是投稿作品，**整条排除**：
        # VocaDB 有时把它标成 Original，条目里就会多出一个并不存在的「官方投稿」
        # （用户 2026-10-18 报的《(everyday is like the)show business》）。
        if is_auto_upload(v):
            continue
        selected_pvs.setdefault(service, v)

    result = []
    for service, pv in selected_pvs.items():
        video = video_from_site(service_to_site[service], pv['url'])
        if video:
            if video.uploaded and video.uploaded.year < 2000:
                # 站点答不上来（稿件非公開 / 被风控）→ 用**这一支稿件**的 VocaDB 日期；
                # 稿件自己没记才退回歌曲级日期（见 `video_date_fallback`）
                video.uploaded = video_date_fallback(pv, date_fallback)
            # VocaDB marks private/deleted uploads as disabled; retain that information
            # when the source site cannot report the video's status.
            video.deleted = video.deleted or bool(pv.get('disabled'))
            result.append(video)
    return result


# VocaDB 自己记着 B 站稿件（PV 的 `service` 是 `Bilibili`）。搬运件在 VocaDB 里就是
# `pvType = Reprint`，直接用它比按歌名去 b 站搜可靠得多：实测《- メランコリー -》的搬运件
# av805954445 标题写的是英文 `-melancholy-`（UP 主也不是 P主），在 b 站搜索里**根本搜不到**
# （搜歌名 / 英文名 / sm 号 / P主 都进不了前 20），而 VocaDB 里就明明白白记着它是 Reprint
# （用户 2026-10-18 报「没有识别出搬运件」）。
BILIBILI_SERVICE = "Bilibili"
# 这些 pvType 的 B 站稿件不是官方投稿 → 按搬运件处理（不写进 `|bb_id`，只做播放器）
BILIBILI_REPRINT_TYPES = ("Reprint", "Other", "Audio")
# `Download` 是音源下载（off vocal / inst），不是稿件，整条排除（与 parse_videos 的口径一致）
BILIBILI_SKIP_TYPES = ("Download",)


def _best_bilibili_pv(videos: Sequence[dict]) -> Optional[dict]:
    """VocaDB 记着的 B 站稿件里最该用的那一条（原始 PV 记录）；没有就是 None。

    有多条时优先 `Original`（官方投稿），其次 `Reprint` / `Other`（搬运）。
    """
    best: Optional[Tuple[int, dict]] = None
    for item in videos or []:
        if str(item.get("service") or "") != BILIBILI_SERVICE:
            continue
        if str(item.get("pvType") or "") in BILIBILI_SKIP_TYPES:
            continue
        if not str(item.get("url") or "").strip():
            continue
        rank = 0 if str(item.get("pvType") or "") not in BILIBILI_REPRINT_TYPES else 1
        if best is None or rank < best[0]:
            best = (rank, item)
    return best[1] if best else None


def parse_bilibili_pv(videos: Sequence[dict]) -> Optional[Tuple[str, bool, bool]]:
    """VocaDB 记着的 B 站稿件 → `(链接, 是否官方投稿, 是否已失效)`；没记就是 None。"""
    item = _best_bilibili_pv(videos)
    if item is None:
        return None
    url = str(item.get("url") or "").strip()
    canonical = str(item.get("pvType") or "") not in BILIBILI_REPRINT_TYPES
    return url, canonical, bool(item.get("disabled"))


def resolve_bilibili_pv(videos: Sequence[dict],
                        date_fallback: datetime = datetime.fromtimestamp(0)) -> Optional[Video]:
    """把 VocaDB 记着的 B 站稿件变成 `Video`（取不到时给占位 Video，投稿日用 VocaDB 的顶上）。"""
    pv = _best_bilibili_pv(videos)
    if pv is None:
        return None
    url, canonical, disabled = parse_bilibili_pv(videos) or ("", True, False)
    logging.info("VocaDB记着B站稿件%s（%s），直接用这个", url,
                 "官方投稿" if canonical else "搬运件")
    video = video_from_site(VideoSite.BILIBILI, url, canonical)
    if video is None:
        # 链接里认不出视频 ID 时 `video_from_site` 直接返回 None（见 models.video.get_bv）
        return None
    if video.uploaded and video.uploaded.year < 2000:
        # b 站 API 没答上来（风控 / 稿件被删）：投稿日用 VocaDB 的顶上（同样是「这一支稿件」
        # 优先，歌曲级日期兜底，见 `video_date_fallback`）；
        # 这时才相信 VocaDB 的 `disabled`（接口答得上来就是还活着，VocaDB 那个标记可能过时）
        video.uploaded = video_date_fallback(pv, date_fallback)
        video.deleted = video.deleted or disabled
    return video


def _normalize_album_name(name: str) -> str:
    """比对专辑名用：去掉空白。实测同一张碟有「ナ2モノ」/「ナ2 モノ」两种写法。"""
    return re.sub(r"\s+", "", name or "")


def get_album_track_song_ids(album_id: int) -> List[int]:
    """专辑里各曲目对应的 VocaDB 歌曲 id；取不到返回空表（调用方据此保守处理）。"""
    if not album_id:
        return []
    url = f"https://vocadb.net/api/albums/{album_id}?fields=Tracks"
    try:
        resp = vocadb_get(url)
        detail = json.loads(resp.text)
    except Exception as e:
        logging.warning("取专辑%s的曲目失败：%s", album_id, e)
        return []
    return [track['song']['id'] for track in detail.get('tracks') or []
            if (track.get('song') or {}).get('id')]


def _is_own_single_album(album: dict, name: str, song_names: Sequence[str],
                         song_id: int) -> bool:
    """专辑名就是歌曲原名，而且整张专辑只收录这一首曲子（这首歌自己的单曲碟）。"""
    if not song_id:
        return False
    wanted = {_normalize_album_name(name), _normalize_album_name(album.get('name') or "")}
    if not wanted & {_normalize_album_name(other) for other in song_names if other}:
        return False
    return get_album_track_song_ids(int(album.get('id') or 0)) == [song_id]


def parse_albums(albums: list, song_names: Sequence[str] = (), song_id: int = 0) -> List[str]:
    """VocaDB 的 `albums` → 收录专辑名。

    **同名单曲不写**（用户 2026-09 要求）：专辑名就是歌曲原名、而且整张专辑只收录这一首曲子时，
    这句「收录于专辑《ナ2モノ》」等于没说（实测 ナ2モノ 的 Single 版就只有它一首）；
    曲目数取不到（网络 / 接口失败）时保守起见照旧写出来。

    **合辑不算专辑**（用户 2026-11-02 对照《没有心》diff 277526 → 277532）：VocaDB 把
    `Vocacolle Rookie Top Creators Vol.3` 标成 `discType = Compilation`（ルーキーランキング
    コンピレーション・アルバム），站上编辑会把「收录于专辑《Vocacolle …》」整句删掉 ——
    只有 `Album` / `Single` / `EP` 这类唱片才算「专辑」。
    """
    result: List[str] = []
    for album in albums or []:
        name = album.get('defaultName') or album.get('name') or ""
        if str(album.get('discType') or "") == "Compilation":
            logging.info("专辑《%s》在VocaDB上是合辑（Compilation），不写进简介。", name)
            continue
        if _is_own_single_album(album, name, song_names, song_id):
            logging.info("专辑《%s》与歌曲同名且只收录本曲，不写进简介。", name)
            continue
        result.append(name)
    return result


def _version_artist_names(artist_string: str, index: int) -> List[str]:
    """取 artistString 里「feat.」前后那半串名字，**不按空格切**（逗号 / 顿号 / `&`）。

    不能用 `utils.string.split`（它连空格也切）：alternateVersions 里的歌姬常带声库后缀，
    「初音ミク V4X (Original)」会被切成三段。留整之后再 name_shorten 归一化。
    分隔符与主条目的 `_artist_string_part()` 保持一致（`&` 也是站上 / VocaDB 的惯用写法）。
    """
    parts = str(artist_string or "").split("feat.")
    if len(parts) <= index:
        return []
    return [name.strip() for name in re.split(r"[，,、&＆]+", parts[index]) if name.strip()]


# VocaDB 的「占位歌姬」：这些不是真的演唱者，看到就当「这一版的歌姬认不出来」。
# 实测《13943号室》(id 10669) 与本曲的 Live 版 (id 197562) 的 artistString 都写着
# `natsuP, SCL Project feat. various` —— 以前的代码把 `various` 当成一位歌姬，
# 于是版本名成了「natsuPvarious版」（用户 2026-10-23 报；站上该写「Live版」）。
VOCALIST_PLACEHOLDERS = ("various", "unknown", "uncredited", "others", "other",
                         "その他", "他", "多人数", "多重", "multiple", "n/a", "-")


def _real_vocalists(names: Sequence[str]) -> List[str]:
    """滤掉占位歌姬（见 `VOCALIST_PLACEHOLDERS`）。"""
    return [name for name in names
            if str(name or "").strip().casefold() not in VOCALIST_PLACEHOLDERS]


# VocaDB 的「重制」类型（`-オトアメ-音雨retake` 就是它）：这种版本不套 {{tabs}}，
# 而是在主条目里按版本写投稿 / 简介 / 制作表（见 `attach_implied_versions()`）
REMASTER_SONG_TYPE = "Remaster"


def parse_other_versions(alternate_versions: list) -> List[OtherVersion]:
    """VocaDB 详情里的 `alternateVersions` → 同一首歌的其他版本（参《鸟之诗》）。

    每一项长这样（只有 artistString 没有 artists 列表）：
    ```json
    {"id": 629, "name": "鳥の詩", "songType": "Cover",
     "artistString": "でんげん feat. 初音ミク", "publishDate": "2007-09-01T00:00:00Z"}
    ```
    所以 P主 / 歌姬 都得从 artistString 里按「feat.」前后切（和主条目的 `parse_creators`
    用的是同一套切法）；版本名与后续的 B 站链接收集见 utils/other_versions.py。
    """
    versions: List[OtherVersion] = []
    for item in alternate_versions or []:
        artist_string = item.get('artistString') or ""
        publish_date = item.get('publishDate')
        versions.append(OtherVersion(
            version_id=int(item.get('id') or 0),
            name=item.get('name') or item.get('defaultName') or "",
            song_type=item.get('songType') or "",
            # 歌姬名照样归一化（"初音ミク V4X (Original)" → 初音ミク），和主条目 parse_creators 一致；
            # `various` 这种占位名不算歌姬（真名单要等 `get_version_details()` 读 artists）
            vocalists=[name_shorten(name)
                       for name in _real_vocalists(_version_artist_names(artist_string, 1))],
            producers=_version_artist_names(artist_string, 0),
            artist_string=artist_string,
            pv_services=item.get('pvServices') or "",
            publish_date=str_to_date(publish_date) if publish_date else None,
        ))
    return versions


def attach_implied_versions(song: Song, response: dict) -> List[OtherVersion]:
    """挑出**自动**要按重制版处理的同曲版本（不套 `{{tabs}}`，只在主条目里按版本写）。

    用户 2026-11-14 对照《-otoame-音雨》diff 280536 → 280544：主歌 5326 的 YouTube 稿件
    `qCucx7HUxFs` 其实挂在同名的 retake（326663，`songType = Remaster`）名下，
    VocaDB 却同时列在主歌上 —— 结果 `|yt_id` 与简介都把它算成主歌的。

    只挑 **`songType == "Remaster"` 且名字以本曲日文（或中文）名开头** 的候选
    （`-オトアメ-音雨retake` 以 `-オトアメ-音雨` 开头），最多 3 个；逐个取它自己的详情
    （稿件 / 专辑 / 职员）。任何一步失败只记日志、跳过，不影响生成。
    """
    candidates = []
    for item in response.get('alternateVersions') or []:
        if str(item.get('songType') or "") != REMASTER_SONG_TYPE:
            continue
        name = str(item.get('name') or item.get('defaultName') or "")
        bases = [str(getattr(song, "name_jap", "") or ""), str(getattr(song, "name_chs", "") or "")]
        if not any(base and name.startswith(base) for base in bases):
            continue
        candidates.append(item)
    versions: List[OtherVersion] = []
    for item in candidates[:3]:
        version = parse_other_versions([item])[0]
        try:
            get_version_details(song, version)
        except Exception as e:                  # noqa: BLE001 - 取不到就只当它没有稿件
            logging.warning("取重制版「%s」的详情失败：%s", version.name or version.label, e)
            continue
        logging.info("检测到同曲重制版「%s」（VocaDB %s）", version.name, version.version_id)
        versions.append(version)
    return versions


def get_version_details(song: Song, version: OtherVersion) -> None:
    """取其他版本**自己**的详情：它的演唱者、它在 niconico / YouTube 上的稿件、收录它的专辑。

    候选列表里的 `alternateVersions` 只有 `artistString`（歌手一栏常常就写个 `various`），
    既没有 artists 列表也没有稿件 ID / 专辑，所以要单独请求这个版本的详情。
    用户 2026-10-23 报「识别不出 Live 版的歌唱者」：《13943号室》的 Live 版在 VocaDB 上
    写着 `natsuP, SCL Project feat. various`，真实演唱者只在 `/details` 的 `artists` 里
    （KAITO / 神威がくぽ / 鏡音レン，比原版少一位氷山キヨテル）。
    B 站那份由用户提供（`OtherVersion.video`），`pvs` 里的 Bilibili 跳过，免得同一个站点出现两份。
    日期取不到（站点 403 / 被风控）时退回这个版本的 `publishDate`，与主条目的做法一致；
    VocaDB 抽风时只当这个版本没有这些信息，不影响生成。
    """
    if not version.version_id:
        return
    url = f"https://vocadb.net/api/songs/{version.version_id}/details"
    try:
        resp = vocadb_get(url)
        response = json.loads(resp.text)
    except Exception as e:                      # 取不到就只当这个版本没有 nico / yt 稿件
        logging.warning("取其他版本「%s」的投稿信息失败：%s",
                        version.name or version.label, e)
        return
    _apply_version_artists(version, response)
    pvs = [pv for pv in response.get('pvs') or [] if pv.get('service') != 'Bilibili']
    fallback = version.publish_date or datetime.fromtimestamp(0)
    version.videos = parse_videos(pvs, fallback)
    # 与主条目同一套：VocaDB 记的 YouTube 稿件已经删了就去 YouTube 搜本曲的投稿
    # （其他版本用**主条目**的歌名搜 —— 版本名带着「(2018 LiveVer.)」这种后缀，搜不到）
    version.videos = repair_youtube_upload(
        version.videos,
        [getattr(song, 'name_jap', ''), getattr(song, 'name_chs', '')],
        getattr(getattr(song, "creators", None), "producers_str", list)(), fallback)
    song_names = [getattr(song, 'name_jap', ''), getattr(song, 'name_chs', ''),
                  *(getattr(song, 'name_other', None) or [])]
    version.albums = parse_albums(response.get('albums'), song_names, version.version_id)
    # 活动（ボカコレ 等）：VocaDB 的 `releaseEvents` 是**按版本**记的，所以其他版本也检测得到；
    # 赛道 / 名次去爬那一届的活动模板（见 detect_collection_details），多榜都在就都记上。
    # 不拿 atwiki 那条路兑底：按歌名去查很可能查到**主版本**的记录，安到别人头上。
    event_name = get_vocaloid_collection_event(response.get('releaseEvents'))
    if event_name:
        version.vocaloid_collection = event_name
        (version.vocaloid_collection_places, version.vocaloid_collection_track,
         version.vocaloid_collection_rank) = detect_collection_details(
            event_name, song.name_chs, song.name_jap,
            getattr(getattr(song, "creators", None), "producers_str", list)())


def _apply_version_artists(version: OtherVersion, details: dict) -> None:
    """把 `/details` 里的 `artists`（+ `artistString`）写回版本：**演唱者**是重点。

    `artists` 每项形如 `{"name": "KAITO", "categories": "Vocalist", "roles": "Default"}`，
    与主条目的 `parse_creators()` 读的是同一份数据；这里只挑 `Vocalist` 那一类。
    一条都挑不出来时保留 `artistString` 里解析到的结果（别把已知的歌姬抹掉）。
    """
    vocalists: List[str] = []
    for item in details.get('artists') or []:
        categories = str(item.get('categories') or "")
        roles = str(item.get('roles') or "")
        name = str(item.get('name') or "").strip()
        if not name:
            continue
        if "Vocalist" in categories or "Vocalist" in roles \
                or "Chorus" in categories or "Chorus" in roles:
            vocalists.append(name_shorten(name))
    vocalists = list(dict.fromkeys(_real_vocalists(vocalists)))
    if vocalists:
        version.vocalists = vocalists
    # 社团（`Circle`）不是 P主：`artistString` 里常把两者写在一起
    # （`natsuP, SCL Project feat. various`），站上的 `|P主` 只写人（《13943号室》）
    circles = {str(item.get('name') or "").strip()
               for item in details.get('artists') or []
               if "Circle" in str(item.get('categories') or "")}
    if circles and version.producers:
        humans = [name for name in version.producers if name not in circles]
        version.producers = humans or version.producers
    producers = _version_artist_names(str(details.get('artistString') or ""), 0)
    if producers and not version.producers:
        version.producers = producers
    # 职员（曲绘 / PV制作 / 词曲…）：主条目的「制作」表要按版本标注时用它
    # （`のこのこ（原版）/ 手鞠（retake）`，参《-otoame-音雨》280544）。
    # 不用 `parse_creators()`：它读 `artists` 时假定带 `artist.name` 的嵌套结构，
    # 而 `/details` 给的是扁平的 `{"name", "categories", "roles"}`（实测 197562 / 326663）。
    version.staffs = _version_staffs(details, version.producers or [])


def _version_staffs(details: dict, producers: Sequence[str]) -> Dict[str, List[str]]:
    """`/details` 的 `artists` → `{角色: [人名]}`（角色名与主条目同一套 `role_transform`）。

    `roles` 是 `Default` 时用 `categories`，`Other` 直接跳过（与 `parse_creators()` 同口径）；
    社团（`Circle`）不算职员。一个 `作曲` / `作词` 都没有时用 P主 顶「词曲」——
    那也是主条目 `parse_creators()` 的做法，两边的「制作」表才对得上。
    """
    mapping: Dict[str, List[str]] = {}
    for item in details.get('artists') or []:
        name = str(item.get('name') or "").strip()
        if not name:
            continue
        categories = str(item.get('categories') or "")
        if "Circle" in categories:
            continue
        roles = str(item.get('roles') or "") or categories
        if roles == "Default" or roles == "Other":
            roles = categories
        for role in split(roles):
            role = role.strip()
            if not role or is_ignored_role(role) or role in ("Circle", "Producer"):
                continue                     # P主 已在 `producers` 里，不算「制作」表的一栏
            names = mapping.setdefault(role_transform(role), [])
            if name not in names:
                names.append(name)
    if "作词" not in mapping and "作曲" not in mapping and producers:
        mapping.setdefault("词曲", [])
        for name in producers:
            if name not in mapping["词曲"]:
                mapping["词曲"].append(name)
    return {role: names for role, names in mapping.items() if names}


def process_image(image_in: Path, image_out: Path) -> None:
    """按配置裁剪封面黑边并输出到 image_out（取色已交由可视化颜色编辑器处理）。"""
    try:
        if image_in is not None and image_in.exists():
            if get_config().image.crop:
                remove_black_boarders(image_in, image_out)
            else:
                image_out.unlink(missing_ok=True)
                if is_jpeg(image_in) or image_out.suffix.lower() not in (".jpg", ".jpeg"):
                    image_in.rename(image_out)
                else:
                    # 内容是 PNG（浏览器截图 / 部分 CDN 的缩略图）而名字是 `.jpg`：
                    # 上传时按文件名判类型，会对不上 —— 统一转成真正的 JPEG
                    to_jpeg(image_in, image_out)
                    image_in.unlink(missing_ok=True)
    except Exception as e:
        logging.error("Can't process cover image", exc_info=e)


VOCADB_SONG_URL_PATTERN = re.compile(r"(?:/S/|/Details/)(\d+)")


def parse_song_id_from_url(url: str) -> Optional[str]:
    """从 Vocadb 歌曲链接中解析出歌曲 ID，也支持直接输入纯数字 ID。"""
    url = url.strip()
    if url.isdigit():
        return url
    match = VOCADB_SONG_URL_PATTERN.search(url)
    return match.group(1) if match else None


def song_id_of_payload(payload: dict) -> Optional[str]:
    """从一份 VocaDB JSON 里取歌曲 id。

    ⚠️ **实测（2026-10-03）**：`/api/songs/{id}/details` 的顶层**没有** `id`，
    它在 `song.id` 里（顶层的 `name` 也没有，是 `song.defaultName`）；
    只有**搜索结果**那一项才是顶层 `id` / `defaultName`。
    以前只读顶层 `id`，用户把真 JSON 粘进来时会取不到 id → 当成「没填」→ 白白浪费一次手粘。
    """
    if not isinstance(payload, dict):
        return None
    song = payload.get("song")
    for value in (payload.get("id"), (song or {}).get("id") if isinstance(song, dict) else None):
        if value:
            return str(value)
    return None


def is_details_payload(payload) -> bool:
    """这份 JSON 是不是 `/api/songs/{id}/details`（而不是搜索结果那种单曲信息）。

    实测（2026-10-03）：详情带 `song` / `artists` / `lyricsFromParents`；
    而搜索结果那一项（或 `/api/songs/{id}`）只有 `defaultName` / `pvs` / `tags` ——
    **光凭 `defaultName` / `pvs` 判断会把搜索结果当成详情**，后面 `get_song_by_name` 就会
    在 `response['artists']` 上 KeyError。
    """
    if not isinstance(payload, dict):
        return False
    if isinstance(payload.get("song"), dict):
        return True
    return any(key in payload for key in ("artists", "lyricsFromParents", "albums"))


def song_id_from_search_items(items, song_name: str = "") -> Optional[str]:
    """从搜索结果列表（`{"items": [...]}`）里挑出这首歌的 id。

    规则和 `search_song_id()` 一致：先找 `defaultName` 与歌名相同的（比较用
    `title_match_key()`，全角 / 半角算同一个名字，见《5℃》）；
    没有完全相同的、而列表里只有一项时就用那一项（用户自己粘的，应该就是它）。
    """
    if not isinstance(items, list):
        return None
    name = str(song_name or "").strip()
    if name:
        key = title_match_key(name)
        for item in items:
            if not isinstance(item, dict):
                continue
            text = str(item.get("defaultName") or item.get("name") or "").strip()
            if title_match_key(text) == key and item.get("id"):
                return str(item["id"])
    if len(items) == 1 and isinstance(items[0], dict) and items[0].get("id"):
        return str(items[0]["id"])
    return None


def parse_manual_song_reply(reply: str, song_name: str = ""):
    """手动那一步的输入：VocaDB 链接 / 纯数字 ID / **直接粘的 JSON**。

    → `(歌曲 id, 解析好的 JSON 或 None)`。粘 JSON 这条路是给「VocaDB 被 Cloudflare
    挡住」用的（用户 2026-10-03）：浏览器里能打开 `https://vocadb.net/api/songs/<id>/details`，
    把那段 JSON 复制进工具，就不需要工具自己能联网过校验。

    也吃**搜索结果那段 JSON**（`{"items": [...]}`）：用户 2026-10-03 实际粘的就是它
    （搜索页上随手复制的），以前一律当成「不是歌曲 JSON」直接丢掉 —— 明明里面有 id，
    白浪费一次粘贴。
    """
    text = str(reply or "").strip()
    if not text:
        return None, None
    if text.startswith("{"):
        try:
            payload = json.loads(text)
        except ValueError:
            return None, None
        if isinstance(payload, dict) and isinstance(payload.get("items"), list):
            song_id = song_id_from_search_items(payload["items"], song_name)
            if song_id:
                logging.info("粘的是VocaDB搜索结果JSON：挑到id=%s", song_id)
            return song_id, payload
        if not isinstance(payload, dict) or not any(
                key in payload for key in ("defaultName", "name", "artists", "pvs", "song")):
            return None, None                        # 不是歌曲详情（粘错了）
        return song_id_of_payload(payload), payload
    return parse_song_id_from_url(text), None


def prompt_manual_song():
    """问用户要 VocaDB 歌曲链接 / ID / 直接粘 JSON → `(id, JSON 或 None)`。"""
    reply = prompt_response(_("vocadb_manual_url_prompt"))
    if is_empty(reply):
        return None, None
    song_id, payload = parse_manual_song_reply(reply)
    while song_id is None:
        reply = prompt_response(_("vocadb_manual_url_invalid"))
        if is_empty(reply):
            return None, None
        song_id, payload = parse_manual_song_reply(reply)
    return song_id, payload


def prompt_manual_song_json(song_id: Optional[str] = None,
                            song_name: str = "") -> Optional[dict]:
    """让用户把 `/api/songs/{id}/details` 那整段 JSON 粘进来（多行输入框）。

    ⚠️ **提示里绝不能出现带占位符的网址**（用户 2026-10-03 报的）：以前提示写的
    `https://vocadb.net/api/songs/<歌曲ID>/details`，用户直接复制到浏览器就会跳到
    `https://vocadb.net/Error?code=404`（那个 `<歌曲ID>` 没换成数字）。
    现在：已知 id 就给**完整可点开的地址**；未知 id 就只举例一个真实存在的地址，
    并把「数字要自己换」写在提示里。

    粘完留一个空行结束；认不出东西就给一次重试机会，再不行（留空）就放弃。
    返回值里可能只有 id（用户粘的是搜索结果 JSON）—— 那种情况由调用方接着去取详情。
    """
    url = (f"https://vocadb.net/api/songs/{song_id}/details" if song_id
           else VOCADB_JSON_EXAMPLE_URL)
    prompt = f"{_('vocadb_json_prompt')}\n{url}\n{_('vocadb_json_hint')}"
    for _attempt in range(2):
        lines = prompt_multiline(prompt, terminator=is_empty)
        text = "\n".join(lines).strip()
        if not text:
            return None
        pasted_id, payload = parse_manual_song_reply(text, song_name)
        if payload is None:
            logging.warning("%s", _json_paste_problem(text))
            continue
        if not is_details_payload(payload):
            # 粘的是搜索结果（只有 id，没有 artists / pvs 详情）——不能当详情用，
            # 但** id 拿到了**：把它交给调用方去取详情（至少不会白粘）。
            logging.info("粘的是搜索结果JSON（只得到id=%s），接着去取详情。", pasted_id)
            return {"_only_song_id": pasted_id} if pasted_id else None
        logging.info("已手动粘入VocaDB歌曲详情JSON（id=%s）", song_id_of_payload(payload))
        return payload
    return None


def _json_paste_problem(text: str) -> str:
    """粘错东西时给一句**对症**的话（用户 2026-10-03 照抄网址得到 404 那次）。"""
    head = text.lstrip()[:200].lower()
    if "error?code=404" in head or "<html" in head or "<!doctype" in head:
        return _("vocadb_json_is_webpage")
    if not text.lstrip().startswith("{"):
        return _("vocadb_json_is_link")        # 粘成了链接 / 纯数字
    return _("vocadb_json_invalid")


def only_song_id(payload) -> Optional[str]:
    """`prompt_manual_song_json` 交回来的「只有 id」包（用户粘的是搜索结果 JSON）。"""
    if isinstance(payload, dict) and set(payload) == {"_only_song_id"}:
        return str(payload["_only_song_id"] or "") or None
    return None


def _prompt_blocked_json(song_id: Optional[str] = None,
                         song_name: str = "") -> Optional[dict]:
    """VocaDB 被挡住时问一句：要不要手动粘贴 JSON 继续？（已知 id 就把地址一起给出来）"""
    if prompt_choices(_("vocadb_blocked_manual"), [_("Yes"), _("No")]) != 1:
        return None
    return prompt_manual_song_json(song_id, song_name)


def _details_payload(song_name: str, song_id: Optional[str] = None
                     ) -> "Tuple[Optional[str], Optional[dict]]":
    """拿某一首歌的 `/details` JSON → `(id, JSON)`；拿不到就 `(None, None)`。

    顺序：**本地缓存** → 联网搜 → （被 Cloudflare 挡住时）问用户粘 JSON
    → （开关打开时）手动输链接 → 真的去请求 `/details`。

    拿到（联网或手粘的）都会写进缓存：同一个条目再生成一次就**一次请求都不发**
    —— 既是 VocaDB API 文档第 ② 条的要求，也是被风控之后最实用的兜底：
    手动粘一次，以后就不用再粘了。

    ⚠️ 「歌名 → id」只在**这个名字只对到一首歌**时才记（`remember_song_id()`）：VocaDB 上
    同名的歌很多（《パンドラ》19 首），记下来就会「生成另一首同名曲时也给你上一首的资料」，
    而且重启也改不回来（缓存落在 `output/vocadb_cache.json`）。同名的名字每次都会重新搜、
    重新让你选。`vocadb_manual`（「总是让我确认」）打开时干脆不认这条缓存。
    """
    payload: Optional[dict] = None
    # `vocadb_manual`（「每首都要我确认」）开着时**不认**「歌名 → id」这条缓存。
    manual = bool(getattr(get_config(), "vocadb_manual", False))
    if not song_id and not manual:
        song_id = cached_song_id(song_name)
        if song_id:
            logging.info("VocaDB缓存命中：%s → id %s（不联网；同名不同曲请开vocadb_manual "
                         "或删掉output/%s）", song_name, song_id, VOCADB_CACHE_NAME)
    if song_id:
        payload = cached_song_payload(song_id)
    if payload is None and not song_id:
        try:
            song_id = search_song_id(song_name)
        except VocadbOffline:
            # 连不上时别让他去粘 JSON（那个页面同样打不开）：把原因说清楚，这次先不生成。
            raise
        except VocadbBlocked:
            logging.error("在VocaDB上搜「%s」时被挡住；处理办法见上面那条日志。", song_name)
            payload = _prompt_blocked_json(song_name=song_name)
        else:
            remember_song_id(song_name, song_id)
    if payload is None and not song_id and get_config().vocadb_manual_url:
        song_id, payload = prompt_manual_song()
    # 用户粘的是**搜索结果** JSON：里面只有 id、没有详情（artists / pvs / albums）
    # → 把 id 抽出来，接着去取详情；网络不行时下面会再用**确切地址**问一次。
    # ⚠️ 不能把搜索结果当详情用：`get_song_by_name()` 会在 `response['artists']` 上 KeyError。
    if payload is not None and not is_details_payload(payload):
        new_id = only_song_id(payload) or song_id_of_payload(payload)
        if new_id:
            song_id = new_id
            remember_song_id(song_name, song_id)      # 下次直接命中，不用再粘
        payload = None
    if payload is None:
        if not song_id:
            return None, None
        logging.info(f"Fetching song details with id {song_id} from vocadb.")
        try:
            resp = vocadb_get(f"https://vocadb.net/api/songs/{song_id}/details")
            payload = json.loads(resp.text)
        except VocadbOffline:
            raise
        except VocadbBlocked as blocked:
            # 搜到了 id、但取详情时被挡（用户 2026-10-03 就是在这个阶段去手动下载 JSON 的）：
            # 这时候**我们已经知道 id**，把完整地址给出来，不会让他拼出 Error?code=404。
            logging.error("取VocaDB歌曲详情被挡住（id=%s）；处理办法见上面那条日志。", song_id)
            pasted = _prompt_blocked_json(song_id, song_name)
            if pasted is None:
                return song_id, None
            if not is_details_payload(pasted):
                # 又粘了一份搜索结果（id 已经知道了）→ 别再纠缠，这次先跳过这首歌
                logging.warning("粘进来的仍不是歌曲详情（只有搜索结果），先跳过这首歌。")
                return song_id, None
            payload = pasted
    if not song_id:
        song_id = song_id_of_payload(payload)       # 粘 JSON 时 id 从里面取（详情在 song.id 里）
    store_song_payload(song_id, payload)
    # **手粘的 JSON 也要把「歌名 → id」记下来**：不记的话下一次生成同一个条目时还是查不到 id
    # （详情缓存是按 id 存的），用户就得再粘一次。同名好几首的名字除外（见 `remember_song_id()`）。
    remember_song_id(song_name, song_id)
    return song_id, payload


def prefetch_translation(song_name: str, producer: str,
                         video_ids: Sequence[str] = ()) -> Tuple[str, dict]:
    """先在 vocaloid中文歌词wiki 上找一次翻译页，找到就把链接与内容预填进歌词页。

    用户 2026-10-20 要求：切到「歌词」页时，如果站上有这首的翻译，就自动填好
    「从链接填充」本来会填的东西（歌词 + 翻译者 / 来源 / 链接），省得再点一次按钮。

    搜页面与取正文都走 `utils/at_wiki.py` 那一套：先普通 requests，被 Cloudflare 挡住就
    借真浏览器（窗口开在屏幕外）。2026-10-20 实测 atwiki 对 `requests` 一律回 403 挑战页，
    只走 requests 的话这一步永远查不到东西（用户报「171 明明有页面却没预填」）。
    页面实在取不到时只把**链接**填上，用户想拿内容再点「从链接填充」。

    `video_ids` 是本曲的稿件编号（VocaDB 的 PV）：atwiki 上同名的歌有好几首，按歌名只能
    搜到「名字一样」的页面，还要核对页面里嵌的是不是同一支稿件（见
    `at_wiki.page_matches_song()`）—— 2026-10-25 用户报的《潘多拉》就是命中了另一首同名曲
    《パンドラ》的翻译页。对不上就当没有翻译页，链接也不填。
    """
    candidates = at_wiki.find_translation_pages(song_name, producer)
    if not candidates:
        return "", {}
    seen_link = ""
    for url in candidates[:at_wiki.MAX_ATWIKI_CANDIDATES]:
        html = at_wiki.fetch_page_html(url)
        if html is None:
            seen_link = seen_link or url      # 页面取不到：先记下链接，最后只填它
            continue
        if at_wiki.is_disambiguation_page(html):
            logging.info("搜到的翻译页是曖昧さ回避页，已跳过：%s", url)
            continue
        if not at_wiki.page_matches_song(html, video_ids):
            # 同名的另一首歌的页面（标题一样、嵌的稿件不同）：正文与链接都不填，
            # 免得用户"从链接填充"拿回一份别的歌的译文
            logging.info("搜到的翻译页不是这首歌（稿件编号对不上），已跳过：%s", url)
            continue
        lyrics = at_wiki.parse_page(html, song_name)
        body = ((lyrics.lyrics_chs if lyrics is not None else "") or "").strip()
        if not body:
            seen_link = seen_link or url
            continue
        if lyrics is not None:
            lyrics.source_url = at_wiki.shorten_url(url)
        translator = (lyrics.translator or "").strip()
        # 与「从链接填充」同一口径：只有中文的进「中文」栏，中日混杂的进「待归类歌词」
        target = "chs" if lyrics_editor.is_chinese_only(body) else "source"
        message = "已从 VOCALOID中文歌词wiki 预填翻译"
        message += f"（翻译者：{translator}）" if translator else "（页面里没写翻译者，请补上）"
        return url, {
            "lyrics": body,
            "target": target,
            "translator": translator,
            "translatorUrl": "",
            "sourceName": lyrics.source_name or at_wiki.ATWIKI_SOURCE_NAME,
            "sourceUrl": url,
            "message": message,
        }
    return seen_link, {}


def request_lyrics(song_name: str, producer: str, lyrics_ja: str,
                   creators: Creators, video_ids: Sequence[str] = ()) -> Lyrics:
    """中文翻译从哪儿来：界面上**直接开歌词页**让用户整理。

    用户 2026-10-16 要求：输完歌名就切到「歌词」页 —— 不再先去 atwiki 查一遍中文歌词，
    也不再问「要不要手动输入」。歌词页里用「从链接填充」自己拉译文（支持
    vocaloid中文歌词wiki / 网易云 / bilibili / 巴哈姆特，连歌词一起填：只有中文的进「中文」栏，
    中日混杂的进「待归类歌词」栏），再点「AI 识别并填入」排版。`lyrics_ja`（已经取到的
    日语原文）填进**日语栏**。

    打开歌词页之前会先静默查一次 vocaloid中文歌词wiki（`prefetch_translation()`）：
    站上有这首的翻译就把链接与内容一起预填好（用户 2026-10-20 要求）。

    两种情况仍按老样子**先查 atwiki**：终端模式（没有界面，弹不出歌词页）与配置里开了
    `wikitext.lyrics_chs_fail_fast`（用户明确表示「找不到就算了，别打扰我」）。

    `video_ids` 是本曲的稿件编号，用来核对搜到的 atwiki 页面是不是同一首歌
    （同名的歌在站上有好几首，见 `prefetch_translation()`）。
    """
    if not get_config().wikitext.lyrics_chs_fail_fast and ui.is_active():
        # 日语原文进**日语栏**（不是「待归类歌词」）：用户只要补译文，再点
        # 「AI 识别并填入」按日语栏把中文栏排好行（见 lyrics_editor.ai_layout_chs）。
        source_hint, prefill = prefetch_translation(song_name, producer, video_ids)
        return get_manual_lyrics(jap_text=lyrics_ja or "", charas=creators.vocalists_str(),
                                 source_hint=source_hint, prefill=prefill)
    return get_chinese_lyrics(song_name, producer, video_ids=video_ids) or Lyrics()


def get_song_by_name(song_name: str, name_chs: str) -> Union[Song, None]:
    song_id, response = _details_payload(song_name)
    if not song_id or response is None:
        return None
    name_ja = song_name
    name_other = [n.strip() for n in utils.string.split(",")]
    creators: Creators = parse_creators(response['artists'], response['artistString'])
    lyricsList = response['lyricsFromParents']
    producer_temp = creators.producers[0].name if len(creators.producers) > 0 else ""
    # 本曲的稿件编号：atwiki 上同名的歌有好几首，取歌词时要核对页面里嵌的是不是这几支
    # （见 `at_wiki.page_matches_song()`；《林鵙鹟(TakoyakiKZY)》抓错页就是没核对）。
    pv_ids = [str(pv.get('pvId') or "") for pv in response.get('pvs') or []]
    # 挑**日文原文**那一份：`lyricsFromParents` 里还混着罗马音 / 译文、顺序也不固定（见
    # `pick_japanese_lyrics()`）。挑不到就直接去 atwiki 找，别把罗马音当日文填进歌词页。
    choice = pick_japanese_lyrics(lyricsList)
    if choice is not None:
        try:
            lyrics_ja = get_lyrics(choice['id'])
        except VocadbBlocked as blocked:
            # 取歌词这一次连不上 / 被挡：日文歌词还能去 atwiki 拿，别为这一步把整首歌作废
            logging.warning("从VocaDB取日文歌词失败（%s），改用atwiki。", blocked)
            lyrics_ja = get_japanese_lyrics(name_ja, producer_temp, video_ids=pv_ids)
        else:
            if looks_like_lyrics_only_romaji(lyrics_ja):
                # 语种标记不可靠时（标着 Original 却是罗马音）也退回 atwiki；
                # atwiki 也没找到时**保留** VocaDB 这份 —— 歌词全是英文的歌（《ECHO》那种）
                # 本来就一个假名都没有，别把它当罗马音丢掉。
                fallback = get_japanese_lyrics(name_ja, producer_temp, video_ids=pv_ids)
                if not is_empty(fallback.strip()):
                    logging.warning("VocaDB上这份歌词里一个日文字都没有（多半是罗马音），改用atwiki。")
                    lyrics_ja = fallback
                else:
                    logging.warning("VocaDB上这份歌词里一个日文字都没有，atwiki上也没找到；"
                                    "先照VocaDB这份用。")
    elif lyricsList:
        logging.info("VocaDB上只有罗马音 / 译文歌词（没有日文原文），改用atwiki。")
        lyrics_ja = get_japanese_lyrics(name_ja, producer_temp, video_ids=pv_ids)
    else:
        logging.warning("Lyrics not found on vocadb.")
        lyrics_ja = get_japanese_lyrics(name_ja, producer_temp, video_ids=pv_ids)
    # 中文翻译：界面上直接开歌词页（用户 2026-10-16 要求，见 `request_lyrics()`）；
    # 调用点放在日语原文之后，好把原文预填进歌词页的「待归类歌词」栏。
    # 带上本曲的稿件编号：预填翻译时要核对 atwiki 页面是不是这首歌（同名的歌有好几首）。
    lyrics = request_lyrics(song_name, producer_temp, lyrics_ja, creators,
                            video_ids=pv_ids)
    if not is_empty(lyrics.lyrics_jap):
        lyrics_ja = lyrics.lyrics_jap
    lyrics_ja = lyrics_editor.process_lyrics_jap(lyrics_ja)
    # 「歌词括号里的假名」→ photrans：歌词页的自动识别 / AI 识别也会做这一步，
    # 这里先做一遍是为了终端模式（不开歌词页）也能生效，且两遍是幂等的。
    if get_config().wikitext.furigana_local:
        lyrics_ja = japanese.furigana_local(lyrics_ja)
    # AI 生成振假名（wikitext.furigana_all）：给没写读音的汉字补 {{photrans|漢字|かんじ}}。
    # 失败 / 没密钥 / 模型改动了正文都只是记日志，歌词原样继续走。
    lyrics_ja = ai_lyrics.generate_furigana(lyrics_ja)
    lyrics.lyrics_jap = lyrics_ja
    date_fallback = datetime.fromtimestamp(0)
    if 'song' in response:
        date_fallback = str_to_date(response['song']['publishDate'])
    videos = parse_videos(response['pvs'], date_fallback)
    # VocaDB 记着的 YouTube 稿件可能已经删了（实测《只能活下去了。》：NRjuKqWr_sk 已 404，
    # 真正的官方稿 2yPvNEvn1Qc 根本没进 VocaDB，是站上编辑 diff 279674 手改的）。
    # 这种情况下按「歌名 + P主」去 YouTube 搜一遍，换成真正的投稿；搜不到就保留删稿标记
    # （条目写成 `class=deleted` 的卡片，而不是一条死链）。
    videos = repair_youtube_upload(videos, [name_ja, name_chs],
                                   creators.producers_str(), date_fallback)
    # B 站稿件：VocaDB 记着就用它（搬运件在那里就是 `Reprint`，比按歌名去 b 站搜准得多）；
    # 没记才按歌名去 b 站搜 / 问用户（见 models.video.get_video_bilibili）
    video_bilibili = resolve_bilibili_pv(response['pvs'], date_fallback)
    if video_bilibili is None:
        video_bilibili = get_video_bilibili(name_ja, name_chs,
                                            creators.producers_str(),
                                            creators.vocalists_str())
    if video_bilibili:
        # B 站 API 取不到（被风控 412 / 视频被删）时 video_from_site 会给 epoch 日期，
        # 不兜底就会把「1970年1月1日投稿至[[bilibili]]」写进条目；用 VocaDB 的投稿日顶上。
        if video_bilibili.uploaded.year < 2000:
            video_bilibili.uploaded = date_fallback
        videos.append(video_bilibili)
    albums = parse_albums(response['albums'], [name_ja, name_chs, *name_other],
                          _int_or_zero(song_id))
    release_event_name = get_vocaloid_collection_event(response.get('releaseEvents'))
    collection_places = []
    if release_event_name:
        vocaloid_collection = release_event_name
        # 赛道 / 名次：爬那一届的活动模板（多榜都在就都记上）；模板取不到才问用户
        (collection_places, vocaloid_collection_track,
         vocaloid_collection_rank) = detect_collection_details(release_event_name,
                                                               name_chs, name_ja,
                                                               creators.producers_str())
    else:
        # VocaDB 没记活动时，才去 atwiki 碰碰运气（那里只取第一个赛道与名次）
        collection_info = get_vocaloid_collection_info(name_ja, producer_temp)
        vocaloid_collection = collection_info[0] if collection_info else None
        vocaloid_collection_track = collection_info[1] if collection_info else None
        vocaloid_collection_rank = collection_info[2] if collection_info else None
    # 只剩自动代传时 videos 会是空的（见 `parse_videos`）—— 没有封面也能接着走
    image_path, video = None, (videos[0] if videos else None)
    cover_origin: List[str] = []          # 封面是下载的还是浏览器截的（决定文件说明页的分类）
    if get_config().image.download_cover:
        res = download_thumbnail(videos, "cover.jpg", origin=cover_origin)
        if res is not None:
            image_path, video = res
    cover_name = f"{safe_filename(name_chs)}封面.jpg"
    cover_path = get_output_path().joinpath(cover_name)
    process_image(image_path, cover_path)
    illustrators = creators.staffs.get("曲绘", None)
    image: Image = Image(image_path, cover_name, video.url if video else "", illustrators,
                                    origin=cover_origin[0] if cover_origin else "download")
    song = Song(name_ja, name_chs, name_other, creators, lyrics, image, videos, albums, None,
                vocaloid_collection, vocaloid_collection_rank, vocaloid_collection_track,
                other_versions=parse_other_versions(response.get('alternateVersions')),
                vocaloid_collection_places=collection_places)
    # 同名的重制版（`songType = Remaster`）自动按版本处理：主歌的某条稿件其实是它的
    # （实测《-otoame-音雨》：YouTube 稿件挂在 retake 上），投稿栏 / 简介 / 制作表都要按版本写。
    song.implied_versions = attach_implied_versions(song, response)
    return song


def get_lyrics(lyrics_id: str) -> str:
    logging.info("Getting Japanese lyrics from vocadb.")
    url = f"https://vocadb.net/api/songs/lyrics/{lyrics_id}?v=25"
    resp = vocadb_get(url)
    response = json.loads(resp.text)
    return response['value']


# VocaDB 上同一首歌可以挂着**好几份**歌词：原文、罗马音、译文，它们混在 `lyricsFromParents`
# 里、**顺序不固定**。实测《無題 ep.01》（song 400848）第 0 项是
# `{"id": 149252, "cultureCodes": ["ha"], "translationType": "Romanized"}`，
# 第 1 项才是 `{"id": 286929, "cultureCodes": ["ja"], "translationType": "Original"}` ——
# 以前直接取 `[0]`，「日文」栏里填的就是整段罗马音（用户 2026-10-24 报）。
JAPANESE_CULTURE_CODES = ("ja", "jpn", "jp", "ja-jp")
# 这些 `translationType` 不是日文原文（罗马音 / 译文 / 音译）
NON_JAPANESE_LYRIC_TYPES = ("romanized", "romaji", "transliteration",
                            "translation", "translated", "english")


def _lyric_rank(entry: dict) -> int:
    """这份歌词离「日文原文」有多近：0 最好，10 表示根本不是日文。"""
    kind = str(entry.get("translationType") or "").strip().casefold()
    codes = {str(code).strip().casefold() for code in entry.get("cultureCodes") or []}
    japanese = bool(codes & set(JAPANESE_CULTURE_CODES))
    original = kind in ("", "original")
    if original and japanese:
        return 0
    if original and not codes:                 # 没标语种的原文：多半就是日语
        return 1
    if japanese and kind not in NON_JAPANESE_LYRIC_TYPES:
        return 2
    if kind in NON_JAPANESE_LYRIC_TYPES:
        return 10
    return 5


def pick_japanese_lyrics(entries: Sequence) -> "Optional[dict]":
    """从 VocaDB 的 `lyricsFromParents` 里挑出**日文原文**那一份；只有罗马音 / 译文时返回 None。

    挑不到时调用方改用 atwiki 的日文歌词 —— 宁可留空去别的来源找，也不要把罗马音
    当成日文原文填进「日语」栏（用户 2026-10-24 报的《無題 ep.01》）。
    """
    candidates = [item for item in entries or []
                  if isinstance(item, dict) and item.get("id")]
    if not candidates:
        return None
    best = min(candidates, key=_lyric_rank)
    return None if _lyric_rank(best) >= 10 else best


def looks_like_lyrics_only_romaji(text: str) -> bool:
    """这段「日文歌词」其实一个字日文都没有（整段罗马音 / 译文）。

    VocaDB 上的语种标记未必可靠，所以取回来之后再验一次：日文歌词多少会有假名或汉字，
    一个都没有就说明挑错了。
    """
    body = str(text or "").strip()
    if not body:
        return False
    return not any(japanese.is_japanese(char) for char in body)


def search_vocadb(name: str, params: dict) -> list:
    """按歌名搜 VocaDB，只留**名字对得上**的结果。

    ⚠️ 比较用 `title_match_key()`（NFKC + 去空白 + 忽略大小写），不是字符串相等：
    VocaDB 上的原标题常常是**全角**的（「５℃」），用户在工具里输的是半角（「5℃」），
    严格相等会把正确的那条（Original）过滤掉、只剩同名的一条翻唱（用户 2026-10-23 报）。
    """
    params = {**params,
              'query': name}
    resp = vocadb_get(VOCADB_SONG_QUERY_URL, params=params)
    response = json.loads(resp.text)
    response = response['items']
    key = title_match_key(name)
    response = [song for song in response if title_match_key(song['defaultName']) == key]
    return response


def search_narrow(name: str) -> list:
    return search_vocadb(name, PARAMS_NARROW)


def search_broad(name: str) -> list:
    return search_vocadb(name, PARAMS_BROAD)


def search_song_id(name: str) -> Union[str, None]:
    """按歌名搜 VocaDB → 歌 id；搜不到返回 None。

    同名好几首时会让用户选一首（《パンドラ》实测 19 首），并把歌名记进 `_ambiguous_names`：
    这种名字**不能**写「歌名 → id」的缓存，否则下一次生成另一首同名曲时会被当成同一首
    （用户 2026-10-25 报「重启也不起作用」）。
    """
    logging.info(f"Searching for song named {name} on Vocadb")
    response = search_narrow(name)
    narrow: bool = True
    if len(response) == 0:
        narrow = False
        logging.info(_("narrow_to_broad"))
        response = search_broad(name)
    _note_ambiguity(name, response)
    if len(response) == 0:
        logging.error(_("no_vocadb"))
        return None
    while len(response) > 1 or (len(response) == 1 and get_config().vocadb_manual):
        options = [_song_option(song) for song in response]
        options.append(_("none_of_above"))
        result = prompt_choices(_("multiple_vocadb_results"), options)
        if result == len(options):
            if narrow:
                narrow = False
                logging.info(_("broader_search"))
                response = search_broad(name)
                _note_ambiguity(name, response)
                continue
            else:
                logging.error(_("no_vocadb"))
                return None
        return response[result - 1]['id']
    r = response[0]['id']
    logging.info(f"Using {response[0]['defaultName']} 'by' {response[0]['artistString']}")
    return r


def _note_ambiguity(name: str, response: Sequence[dict]) -> None:
    """这次搜出来的候选超过一首 → 记下「这个名字对到好几首歌」。"""
    if len(response) > 1:
        _ambiguous_names.add(str(name or ""))


def _song_option(song: dict) -> str:
    """候选列表里的一行：`歌名 by 歌手`，有投稿日期就补上（同名十几首时靠它分辨）。

    实测《パンドラ》有 17 首同名原创曲（VocaDB 的 Exact 搜索），光看「歌名 by 歌手」
    还是容易点错行 —— 带上日期至少能对上自己心里的年份（用户 2026-10-25 要生成的是
    `やしきん feat. 初音ミク` 2010-04-10 那首，不是 `buzzG feat. 鏡音リン` 2021 那首）。
    """
    label = f"{song.get('defaultName') or ''} by {song.get('artistString') or ''}".strip()
    date = str(song.get("publishDate") or "")[:10]
    return f"{label}（{date}）" if date else label


# ============================================================ 命令行：预读 / 查看曲库分片

def _artist_query_names(name: str) -> List[str]:
    """歌姬名 → 去 VocaDB 找艺术家时的候选名（日文名在前，与 `vocalist_template` 同一口径）。"""
    from utils.name_converter import vocaloid_names
    wanted = str(name or "").strip()
    if not wanted:
        return []
    names = sorted((japanese for japanese, chinese in vocaloid_names.items()
                    if chinese == wanted), key=len)
    if wanted not in names:
        names.append(wanted)
    return names


def _resolve_artist_argument(value: str) -> Optional[dict]:
    """命令行参数 → artist（纯数字当 id，其余按歌姬名查）。"""
    text = str(value or "").strip()
    if not text:
        return None
    if text.isdigit():
        return {"id": int(text), "name": text, "aliases": [], "type": ""}
    artists = find_artists(_artist_query_names(text))
    return artists[0] if artists else None


def _catalog_limit_for_cli() -> int:
    """不 `--full` 时读多少首（跟生成流程用同一个配置）。"""
    try:
        value = get_config().vocalist_vocadb_catalog
    except Exception:                             # noqa: BLE001 - 配置读不到就用默认
        value = 6000
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 6000


def _local_progress(artist_id) -> Tuple[int, int]:
    """本地分片已读多少首 / 曲库共多少首。"""
    manifest = _read_json_file(_manifest_path(artist_id)) or {}
    total = int(manifest.get("total") or 0)
    chunks = manifest.get("chunks") or {}
    done = sum(int(value) for value in chunks.values() if str(value).isdigit())
    return done, total


def _local_artist_progress() -> List[Tuple[str, int, int]]:
    """本地已读过曲库的歌姬：`[(artist id, 已读首数, 曲库总首数)]`（断网时给 `--status` 用）。"""
    root = _artist_root()
    if root is None or not root.is_dir():
        return []
    found: List[Tuple[str, int, int]] = []
    for folder in sorted(root.glob("artist-*")):
        artist_id = folder.name[len("artist-"):]
        if not artist_id.isdigit():
            continue
        done, total = _local_progress(int(artist_id))
        if done or total:
            found.append((artist_id, done, total))
    return found


def main(argv: Optional[Sequence[str]] = None) -> int:
    """预读 / 查看歌姬曲库的本地分片。

        python -m utils.vocadb --prefetch 镜音铃 --full     # 把整份 3.3 万首读完（可断点续读）
        python -m utils.vocadb --prefetch 音街鳗            # 只读最早 vocalist_vocadb_catalog 首
        python -m utils.vocadb --status 镜音铃              # 只看本地已读进度（名字要联网换 id；
                                                            # 断网时直接列出本地读过的歌姬）
    """
    import argparse
    import shutil

    parser = argparse.ArgumentParser(prog="python -m utils.vocadb",
                                     description="预读歌姬曲库（分片落盘、断了能接着读）")
    parser.add_argument("artist", nargs="?", help="歌姬名（中文条目名 / 日文名）或 VocaDB artist id")
    parser.add_argument("--prefetch", metavar="NAME_OR_ID",
                        help="把这位歌姬的曲库读进本地分片缓存")
    parser.add_argument("--full", action="store_true",
                        help="读整份曲库（默认只读 vocalist_vocadb_catalog 首）")
    parser.add_argument("--status", action="store_true", help="只显示本地已读进度，不联网")
    parser.add_argument("--refresh", action="store_true", help="先清掉这位歌姬的本地分片，重新读")
    args = parser.parse_args(list(argv) if argv is not None else None)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    target = args.prefetch or args.artist
    if not target:
        parser.print_help()
        return 1
    try:
        artist = _resolve_artist_argument(target)
    except Exception as error:                    # noqa: BLE001 - CLI 只打印一句人话
        if args.status:
            _print_local_artists()
            print(f"连不上 VocaDB，换不了「{target}」对应的 artist id：{error}")
            return 1
        print(f"连不上 VocaDB，读不了「{target}」的曲库。检查 config.yaml 的 proxies 后再跑：{error}")
        return 1
    if not artist:
        print(f"VocaDB 上找不到「{target}」：可以试试日文名，或直接给 artist id")
        if args.status:
            _print_local_artists()
        return 2
    folder = _artist_dir(artist["id"])
    if args.refresh and folder is not None and folder.is_dir():
        shutil.rmtree(folder, ignore_errors=True)
        print("已清掉这位歌姬的本地分片，重新读")
    done, total = _local_progress(artist["id"])
    print(f"{artist['name']}（artist {artist['id']}）：曲库 {total or '未知'} 首，"
          f"本地已读 {done} 首")
    if args.status:
        return 0
    limit = 0 if args.full else _catalog_limit_for_cli()
    print(f"开始读 {artist['name']}：" + ("整份曲库" if args.full
                                         else f"最早的 {limit} 首（`--full` 读整份）"))
    songs = artist_catalog(artist["id"], limit=limit, full=args.full,
                           progress=lambda text: print(text, flush=True))
    done, total = _local_progress(artist["id"])
    print(f"完成：曲库 {total} 首，本地已读 {done} 首，本次可用 {len(songs)} 首")
    if total and done < total:
        print("还有没读的分片：明天再跑同一条命令就会接着读（已读的不会重复请求）。")
    return 0


def _print_local_artists() -> None:
    """断网时列出本地读过的歌姬（`--status` 的兜底）。"""
    rows = _local_artist_progress()
    if not rows:
        print("本地还没有读过任何歌姬的曲库（联网跑一次 --prefetch 才会建分片）。")
        return
    print("本地已读过的歌姬：")
    for artist_id, done, total in rows:
        print(f"  artist {artist_id}：{done}/{total or '未知'} 首")


if __name__ == "__main__":
    raise SystemExit(main())

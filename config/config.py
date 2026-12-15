import json
import locale
import logging
import platform
import re
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any, Dict, Mapping, Tuple, Union, Optional

import yaml
from yaml import Loader

from config.path_config import application_path, program_output_path
from i18n.i18n import _, set_language
from utils.string import is_empty


@dataclass
class WikitextConfig(yaml.YAMLObject):
    yaml_tag = u'!WikitextConfig'
    # 「歌词括号里的假名」→ {{photrans|漢字|かんじ}}（如「漢字(かんじ)」）。
    # 设置页里已经没有这个开关了：它现在是「歌词」页「自动识别并填入 / AI 识别并填入」的
    # 固定步骤之一（见 utils/lyrics_editor.py）。这里保留字段与默认 True，
    # 是为了让生成阶段先转一遍（终端模式不开歌词窗口也能生效），配 false 可关掉那一步。
    furigana_local: bool = True
    # AI 生成振假名：把日语歌词里**没写读音**的汉字也标上 {{photrans|漢字|かんじ}}。
    # （以前这个位置是「从 Yahoo / vocadb 等站点抓振假名」，那个一直没实现，现在换成
    # 交给大模型生成；需要 wiki_credentials.yaml 里的 ai_api_key，失败就不改歌词。）
    furigana_all: bool = False
    # 生成「== 注释 ==」时，用 API 读模板源码判断导航框默认是展开还是折叠：
    # 默认展开的（
    #   |state = {{#ifeq:{{{1}}}|collapsed|…|mw-collapsible mw-uncollapsed}}
    # ）自动补上 |collapsed，默认已折叠的不动。
    collapse_navbox: bool = True
    # 中文翻译从哪儿来：False = 输完歌名直接开歌词整理窗口（默认）；
    # True = 不开窗口，先让工具自己去 AtWiki 找，找不到就留空
    lyrics_chs_fail_fast: bool = True
    uploader_note: bool = False
    # P主的大家族模板：先查 voca.wiki `Category:P主模板`（含模板重定向）建成的字典，
    # 命中就直接用；字典里没有的才逐个调 API 搜索模板分类。
    producer_template: bool = True    # 「曲目」页的两个补名按钮：「从外部链接获取中文名」（搜 bilibili / 网易云）与
    # 「AI填充中文名」（问大模型，每填一个都弹窗让人工复检）。
    # 设为 False 时两个按钮都不显示，也就不会有任何联网调用
    # （「从维基补全条目名」不受影响，模板生成也不受影响）。
    producer_names: bool = True    # 歌词整理窗口里的「AI 识别并填入」按钮：用大模型把混在一起的歌词分成
    # 日语 / 中文 / 罗马音三栏（密钥见 wiki_credentials.yaml 的 ai_api_key）。
    # 设为 False 时界面不显示该按钮，也不会有任何联网调用（纯规则识别不受影响）。
    ai_lyrics: bool = True
    # 询问是否存在「人声本家」（同一首歌的人声演唱版本）：
    # 回答「是」后要求给出它的 niconico / YouTube 链接与 bilibili 链接，
    # 简介末尾追加「另有P主本人演唱的人声本家。」，
    # 「== 歌曲 ==」小节里按版本分块（;VOCALOID本家 / ;人声本家）。
    # 参 voca.wiki 条目 如月车站、红色房间。
    human_original: bool = False
    # 询问是否把「同一首歌的其他版本」也写进条目（参 voca.wiki《鸟之诗》）：
    # 候选列表从 VocaDB 的 alternateVersions 拿，用户逐条选；选中的版本要给出 B 站链接
    # 并回答「是否官方投稿」，然后整页改用 {{tabs}} 按版本切换，
    # 「== 歌曲 ==」一节里按 `;版本名` 列出各版本的 B 站播放器。
    other_versions: bool = True


@dataclass
class ColorConfig(yaml.YAMLObject):
    yaml_tag = u'!ColorConfig'
    # 可视化颜色编辑器（弹出窗口修改颜色栏参数）。
    # 取色与文字颜色（含按背景亮度自动选色）均由编辑器内部处理，
    # 不再需要 color_from_image / fg_color_threshold / senyu_mode。
    # 编辑器「导入图片」挑的那张图同时也是提交时上传的封面（见 README「样式页」）。
    color_editor: bool = False
    # 编辑器里的「AI 参考封面生成 CSS」按钮（密钥见 wiki_credentials.yaml 的 ai_api_key）。
    # 设为 False 时整个 AI 面板不显示，便于完全断网使用。
    ai_css: bool = True
    # AI 生成 CSS 时会预填到「补充要求」里的默认提示词，按编辑器 Tab 分三栏；
    # 留空则不预填，界面上仍可随时改写。
    ai_prompt_songbox: str = ""
    ai_prompt_intro: str = ""
    ai_prompt_lyrics: str = ""


@dataclass
class ImageConfig(yaml.YAMLObject):
    yaml_tag = u'!ImageConfig'
    download_cover: bool = False
    crop: bool = True


@dataclass
class ChartConfig(yaml.YAMLObject):
    """榜单条目（侧栏「刊」）的设置，见 utils/chart_editor.py。"""
    yaml_tag = u'!ChartConfig'
    enabled: bool = True
    # 取帧间隔（秒）与上限：23 分钟的周刊视频按 4 秒采样约 350 帧，
    # 感知哈希去重后通常只剩三四十张（每个名次一张卡片）。
    frame_interval: float = 4.0
    # 每期最多让 ffmpeg 输出多少张（硬上限；真正的数量由「时长 / 采 样步长」决定，
    # 这里只是别让异常长的视频把内存吃光）。抽帧实际用的是它的 3 倍以内的采样预算。
    max_frames: int = 400
    # 每次交给大模型的图片数（越多越快，但一次认错就影响整批）
    ai_batch: int = 6
    # 同时问几批模型（1 = 以前那样一条一条来）。榜单画面是一批一批互不依赖的请求，
    # 并行 4 路实测把「85～157 批 × 2.7 秒」从 4～7 分钟压到 1.5 分钟，6 路再快到约 1 分钟。
    ai_parallel: int = 6
    # 缓存最近几期下载过的视频（0 = 不缓存，抽完就删）。65MB/期，5 期约 320MB。
    keep_videos: int = 5
    # 同时抓几个 HLS 分片（用户 2026-11-19 拿 songloft-org/songloft#305 来问「下载慢」）：
    # niconico 给的是 AES-128 加密的 HLS，yt-dlp 需要 pycryptodomex 才肯自己解；缺了它就把
    # 整条流交给 ffmpeg 一条连接顺序拉，被 CDN 限速到 30KB/s（65MB 要 15 分钟）。装了之后
    # 16 路并发实测 ≈1MB/s（同一稿件 60 秒 61MB）。填 1 = 回到逐片串行；被限流可降到 8 或 4。
    download_parallel: int = 16
    # 单个 mp4 直链（非 HLS 分片）时按 Range 分块拉，对齐 yt-dlp 的 `--http-chunk-size`：
    # 每发一次新请求，单连接限速就重置一次（#305 的修法）。0 = 不分块。
    # niconico 的 HLS 分片只有 185KB，再叠 10MB 分块反而更慢（实测 771KB/s vs 1146KB/s）。
    download_chunk_size: int = 0
    # 下载榜单视频时交给 yt-dlp 的代理。**niconico 有一部分老稿件只对日本 IP 开放**
    # （yt-dlp 报 `This video is not available from your location due to geo restriction`）。
    # 留空 = 用 config.yaml 顶部的 `proxies`；想单独给下载走日本节点就填这里；
    # 填 `direct` / `none` 表示连代理都不用（直连）。
    download_proxy: str = ""
    # 需要登录的稿件（yt-dlp 报 `Sensitive content, login required`）：Netscape 格式的
    # cookies.txt（浏览器装「Get cookies.txt LOCALLY」这类扩展导出）。留空时自动找
    # 程序目录下的 `niconico_cookies.txt`。
    nico_cookies: str = ""
    # 顺手按榜单标题搜一次 bilibili 转载，找到就写 {{BilibiliVideo}}（用户 2026-11-15 的条目样例里有）
    bilibili_search: bool = True
    # 「榜单表」识别时附在默认提示词后面的补充要求（留空用内置提示词）
    ai_prompt: str = ""
    # 主榜只收录前几名（用户 2026-11-16 定的口径：只收前 20 名，20 名之后除非是
    # PICKUP / TOPIC 曲否则不收；番外榜不受此限）。填 <=0 表示不限制。
    main_limit: int = 20


@dataclass
class WikiConfig(yaml.YAMLObject):
    yaml_tag = u'!WikiConfig'
    api_url: str = "https://voca.wiki/api.php"
    # 生成 wikitext 后弹出提交窗口（实时预览 / 编辑 / 提交到 Vocawiki），
    # 而不是直接在 VS Code 中打开输出文件。
    # 封面图片也会在此窗口提交条目时一并上传（唯一的图片上传入口）。
    submit_window: bool = False
    # 提交时若歌曲有日文原名，额外创建指向中文条目的重定向页面
    create_redirect: bool = False
    # 同名条目（消歧义）处理：译名与 Vocawiki 上已有条目重名时，
    # 上传用的条目名 / 封面文件名改成「歌名(P主名)」（P主名按站上的写法：日文汉字转中文汉字、假名写罗马音），
    # 条目顶部自动加 {{About}}（共 2 个）或 {{Otheruseslist}}（3 个以上），
    # 提交时再按情况修订 / 创建消歧义页并修正链入页面。
    disambiguate: bool = True
    # 速率墙：每分钟最多向 Vocawiki 提交几次**编辑**（页面 / 模板 / 移动 / 上传都算一次），
    # 默认 3 次（即**平均每 20 秒一次**）。不是「先连着改 3 次再停一分钟」：
    # 第一笔立刻放行，之后每笔都排在前一笔之后 60/N 秒（再留半秒余量），0 = 不限制。
    # 批量操作（修正链入页面、同步大家族模板、消歧义移动 + 封面改名…）会在几十秒里
    # 连着改十几页，站点的 $wgRateLimits 会直接拒绝（`ratelimited`）—— 这里先按这个频率排队，
    # 读操作（查页面 / 搜索 / 取模板源码）不受影响。见 utils/rate_limit.py。
    edits_per_minute: int = 3


@dataclass
class Config(yaml.YAMLObject):
    yaml_tag = u'!Config'
    lang: str = 'en'
    save_to_file: str = None
    # 界面深浅色（移动端设置页的「深色模式」开关写这里；桌面端暂未使用）
    dark_mode: bool = False
    # 移动端第一次启动时会把几个默认值写进配置（生成流程里带一屏「样式」页等），
    # 写完置成 true，之后就只认用户自己在设置页改的值。
    mobile_defaults_applied: bool = False
    vocadb_manual: bool = False
    vocadb_manual_url: bool = False
    # VocaDB 被 Cloudflare 挡（403 Just a moment）时：把**你自己浏览器**里过掉人机校验后的
    # Cookie 整体贴进来（DevTools → Network → 任一 vocadb.net 请求 → 复制 `Cookie:` 那一行，
    # 里面有 `cf_clearance`），工具就带着这个会话去请求（用户 2026-10-03）。
    # ⚠️ Cloudflare 把 `cf_clearance` 绑在「同一个 IP + 同一个 UA」上，所以：别同时换代理，
    # 浏览器与工具要同一台机器、同一个出口；也别高频请求（很容易又触发风控）。
    vocadb_cookie: str = ""
    # VocaDB 的 API 文档（https://wiki.vocadb.net/docs/public-api）要求「用自定义 User-Agent
    # 方便识别流量来源」，所以对 `vocadb.net/api/*` 默认发**工具自己的 UA**（带仓库地址）。
    # 但配了 `vocadb_cookie` 时会自动改用浏览器 UA —— `cf_clearance` 绑 IP + UA，对不上照样 403。
    vocadb_browser_ua: bool = False
    # 想**精确匹配**自己浏览器当初过 Cloudflare 校验时的那串 UA，就填在这里
    # （DevTools → Network → 同一个请求 → 复制 `User-Agent:`；留空 = 按上面的规则自动选）。
    # 2026-10-03 浏览器实测：同一个 URL，带浏览器那份 Cookie 是 200、不带（哪怕是真浏览器）就是 403
    # → 挡住的是**缺 cf_clearance 这个 Cookie**，所以 Cookie 与 UA 必须配套。
    vocadb_user_agent: str = ""
    # 歌姬模板：殿堂 / 传说页上的**红链**曲子（条目还没建、殿堂页又没写 `|歌手 =`，
    # 维基上没有任何归属信息）去 VocaDB 核对该歌姬的曲库时，**最多翻多少首**（用户 2026-10-12）。
    # 这一步是联网的大动作（VocaDB 那边限速 1 秒 1 次请求，100 首一页），所以：
    #   * 0 = 关掉这一步（红链就只能从既有模板 / 历史版本里搬）；
    #   * 曲库比这个数还大的歌姬会**只翻最早的这么多首**（红链集中在早年），
    #     想完整核对就把它调大（`初音未来` 的曲库实测 20 多万首，别乱调）。
    # 下面 `vocalist_vocadb_full` 为真时忽略这个数（读整份曲库，见那里）。
    vocalist_vocadb_catalog: int = 6000
    # 歌姬模板：核对红链时**读整份曲库**（用户 2026-12-14：「生成流程也要走全量」）。
    # 曲库按 100 首一片落盘到 `output/vocadb/artist-<id>/`，断了 / 超预算就停下，
    # 下次接着读（`python -m utils.vocadb --prefetch <歌姬>` 也能手动预读）。
    # 首次读大歌姬要几分钟（镜音铃 3.3 万首 ≈ 330 次请求 ≈ 6 分钟），之后 30 天内
    # 直接吃本地分片；`初音未来` 20 多万首会分几天读完（受 `vocadb_daily_budget` 限制）。
    # 关掉（False）就退回只读最早的 `vocalist_vocadb_catalog` 首。
    vocalist_vocadb_full: bool = True
    # 歌姬模板：VocaDB 把同一位歌姬按声库拆成好几个「唱的人」实体（音街鳗 6 个、
    # 東北きりたん 10 个、足立レイ 10+ 个）。只挑一个会漏掉大半曲库 —— 音街鳗被选中的
    # 那个实体只有 7 首（用户 2026-12-14 报「没有收录没有条目的歌曲」）。合并这么多实体。
    vocalist_vocadb_artists: int = 8
    # 歌姬模板：抓殿堂 / 传说页时，除了歌姬的主引擎，还并上「现有条目的荣誉题头里
    # 实际出现」的引擎（音街鳗主引擎 VOICEROID，荣誉多在 VOCALOID；东北切蒲英在
    # NEUTRINO）。0 = 只抓主引擎。
    vocalist_hall_extra_engines: int = 2
    # 歌姬模板：殿堂页没写 `|歌手 =`、VocaDB 曲库里也查不到的**红链**，要不要按
    # nicovideo 稿件的标题 / 说明核对歌姬（东北切蒲英的 NEUTRINO 殿堂红链是 P 主翻唱，
    # VocaDB 没有记录）。这是一轮站外请求，测得 25 条样本 24 条能认出来。
    vocalist_thumbinfo_probe: bool = True
    # 稿件核对一次最多查多少首红链（0 = 不限制）。一次生成里 VOCALOID 殿堂页的红链上万首，
    # 全查要一个多小时还容易被 niconico 限流；默认只查 400 首，各引擎轮流分摊（殿堂页少的
    # 引擎先查，东北切蒲英的 NEUTRINO 翻唱稿就不会被 UTAU 的红链挤掉）。查过的会缓存 30 天，
    # 调大这个数再跑一次就接着查。
    vocalist_thumbinfo_limit: int = 400
    # 歌姬模板：bilibili / YouTube 殿堂、传说页写的是**中文译名**（`强风大背头`、`世界真细小`），
    # 站上已有条目从正文 `{{标题替换}}` / `歌曲名称` 取日文原名，红链从 B 站视频标题/简介、
    # YouTube 视频标题（noembed）取日文原名，显示名写日文（用户 2026-12-15）。
    # 关掉（False）就按殿堂页原样显示中文名。
    vocalist_foreign_names: bool = True
    # 每天最多向 VocaDB 发多少次请求（0 = 不限制）。超过之后连「分片续读曲库」也先停，
    # 第二天用 `python -m utils.vocadb --prefetch <歌姬>` 接着读（见 utils/vocadb.py）。
    vocadb_daily_budget: int = 1200
    output_dir: str = field(default_factory=str)
    proxies: Optional[str] = None
    # B站搜索结果净化（移植自 houliabc/bilibili-search-purify，MIT）：
    # 标题里没有搜索词任何片段的结果丢掉（`bilibili_purify`，全被丢掉时整批保留），
    # 自己追加的屏蔽词与 UP 主命中就丢（用户自己写的词不受「歌名里也有」豁免）。
    # 详见 utils/bilibili_filter.py。这三项只管**搜 B 站**（找本曲稿件 / 猜中文名），
    # 不影响 VocaDB / 网易云 那两条路。
    bilibili_purify: bool = True
    bilibili_blacklist: str = ""       # 例如 `营销号、/第\d+集/`
    bilibili_blacklist_up: str = ""    # 例如 `某搬运工、某切片号`
    # 点「清除对话记录」时要不要先弹窗问一句（false = 直接清，不再确认）
    confirm_clear_history: bool = True
    # 窗口变大/变小时，字号要不要跟着缩放（false = 一直用基准字号）
    font_scale_with_window: bool = True
    # 界面字体（在「设置」页点字体栏选一个字体**文件**，留空 = 默认的 Segoe UI + 中文字体回退）。
    # font_file 是文件路径（下次启动照它重新加载，字体没装进系统也能用），
    # font_family 是那个文件里的家族名（也是手写 config.yaml 时的老写法）。
    font_family: str = ""
    font_file: str = ""
    wikitext: WikitextConfig = field(default_factory=WikitextConfig)
    color: ColorConfig = field(default_factory=ColorConfig)
    image: ImageConfig = field(default_factory=ImageConfig)
    wiki: WikiConfig = field(default_factory=WikiConfig)
    chart: ChartConfig = field(default_factory=ChartConfig)

    @classmethod
    def from_yaml(cls, loader, node):
        """读 YAML 时把文件里**没写**的项按 dataclass 默认值补上。

        PyYAML 的 `YAMLObject` 只把文件里出现的键塞进实例（缺的键连属性都没有），
        所以老配置少写一行 `output_dir` 就会在 `handle_output_dir()` 里报
        `'Config' object has no attribute 'output_dir'`、程序直接起不来。
        """
        data = loader.construct_mapping(node, deep=True)
        known = {item.name for item in fields(cls)}
        obj = cls(**{key: value for key, value in data.items() if key in known})
        for key, value in data.items():             # 不认识的键也留着，别把老文件里的东西弄丢
            if key not in known:
                setattr(obj, key, value)
        return obj


config_xxx = Config()


def is_absolute_directory(d: str) -> Optional[Path]:
    p = platform.system()
    if p == 'Windows':
        match = re.search("[A-Z]:\\\\", d)
        if match and match.start() == 0:
            return Path(d)
        return None
    # posix
    if "~" in d or d[0] == '/':
        path = Path(d)
        if "~" in d:
            return path.expanduser()
        return path
    return None


def handle_output_dir():
    global program_output_path
    if is_empty(get_config().output_dir):
        config_xxx.output_dir = "output"
    p = is_absolute_directory(get_config().output_dir)
    if p is not None:
        program_output_path = p
        logging.info(_("abs_path") + str(program_output_path.resolve()))
    else:
        program_output_path = application_path.joinpath(get_config().output_dir)
        logging.info(_("rel_path") + str(get_output_path().resolve()))
    program_output_path.mkdir(exist_ok=True, parents=True)


def _warn_about_duplicate_keys(text: str) -> None:
    """顶格的键写了两遍就提醒一句：YAML 只认**最后一个**，很容易让设置「莫名失效」。

    旧版 `save_config_values` 把顶格行一律当成「新的一节」，于是每保存一次就在文件末尾
    再追加一份（2026-09 用户的 config.yaml 就是这样长出一堆重复键的：后面那份
    `font_file: ""` 把前面选好的字体顶掉了）。写回那边已经改成就地改值，这里只是替老文件报个信。
    """
    seen, duplicated = set(), set()
    for line in str(text or "").splitlines():
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_-]*)\s*:", line)
        if not match:
            continue
        key = match.group(1)
        if key in seen:
            duplicated.add(key)
        seen.add(key)
    if duplicated:
        logging.warning("config.yaml 里有重复的键：%s（YAML 只取最后一个，"
                        "设置可能没生效；在「设置」页点一次「保存」就会统一，"
                        "或者照着 config_simple.yaml 重新写一份）", "、".join(sorted(duplicated)))


def load_config(filename: Union[str, Path]):
    global config_xxx
    try:
        with open(filename, mode="r", encoding="UTF-8") as f:
            text = f.read()
        _warn_about_duplicate_keys(text)
        config_xxx = yaml.load(text, Loader=Loader)
    except Exception as e:
        logging.debug(e, exc_info=e)
        logging.warning("Cannot read config file. Falling back to default config.")
    set_language(config_xxx.lang)
    handle_output_dir()
    config_xxx.proxies = None if is_empty(config_xxx.proxies) else config_xxx.proxies


def get_config() -> Config:
    return config_xxx


def get_output_path() -> Path:
    return program_output_path


def get_resource_path(relative_path):
    """ 获取静态资源的绝对路径（兼容 PyInstaller 打包） """
    return application_path.joinpath(relative_path)


def _read_credentials() -> dict:
    """读取独立凭据文件（wiki_credentials.yaml），失败时返回空字典。"""
    credentials_path = application_path.joinpath("wiki_credentials.yaml")
    try:
        with open(credentials_path, mode="r", encoding="UTF-8") as f:
            data = yaml.load(f.read(), Loader=Loader)
    except Exception as e:
        logging.debug(e, exc_info=e)
        logging.warning("Cannot read %s. Falling back to empty credentials.", credentials_path)
        data = {}
    return data if isinstance(data, dict) else {}


def get_wiki_credentials():
    """从独立凭据文件读取 Vocawiki 登录信息（与 config.yaml 分离）。"""
    data = _read_credentials()
    return data.get("username") or "", data.get("password") or ""


def get_ai_credentials() -> dict:
    """从同一份凭据文件读取 AI 配置：provider / base_url / model / api_key / thinking。"""
    data = _read_credentials()
    return {
        "provider": data.get("ai_provider") or "openai",
        "base_url": data.get("ai_base_url") or "",
        "model": data.get("ai_model") or "",
        "api_key": data.get("ai_api_key") or "",
        "thinking": data.get("ai_thinking"),
    }


def credentials_path() -> Path:
    """凭据文件路径（程序目录下的 wiki_credentials.yaml）。"""
    return application_path.joinpath("wiki_credentials.yaml")


def config_path() -> Path:
    """主配置文件路径（程序目录下的 config.yaml）。"""
    return application_path.joinpath("config.yaml")


# 凭据文件（wiki_credentials.yaml）认得的键：用来判断「导入的设置文件」是哪一种
CREDENTIAL_KEYS = ("username", "password", "ai_provider", "ai_base_url", "ai_model", "ai_api_key",
                   "ai_thinking")
_CONFIG_FIELDS = {field.name for field in fields(Config)}


def _children(value: Any) -> Optional[Dict[str, Any]]:
    """值能当「一节」展开时返回 {键: 值}（dataclass 实例或映射），否则 None。"""
    if isinstance(value, Mapping):
        return dict(value)
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: getattr(value, field.name, None) for field in fields(value)}
    return None


def flatten_settings(data: Any, prefix: str = "") -> Dict[str, Any]:
    """设置对象 / 字典 → 「节.键」扁平字典（`lang`、`wikitext.producer_template`…）。

    `Config` 实例与读进来的 YAML 字典都能喂进来。「设置」页用它把导入文件里的值与界面上
    的当前值合并（见 `utils/ui/settings_panel.py:_import_file`）。
    """
    children = _children(data)
    if children is None:
        return {prefix[:-1]: data} if prefix else {}
    flat: Dict[str, Any] = {}
    for key, value in children.items():
        flat.update(flatten_settings(value, f"{prefix}{key}."))
    return flat


def split_settings(values: Mapping[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """按**键**把扁平设置分成（配置项, 凭据项）——不看文件叫什么名字。

    导入时用这一份，而不用「整个文件算哪一种」：凭据文件里顺手写了 `proxies`、
    或者 config.yaml 里写了 `username`，都能各回各家。2026-09 踩过：混合文件被整份判成
    config，凭据那几项就被悄悄丢掉（界面上什么都不发生）。
    凭据的键都是顶格的，所以取叶子名当键（`username` / `ai_api_key`…）。
    """
    config_values: Dict[str, Any] = {}
    credential_values: Dict[str, Any] = {}
    for key, value in values.items():
        leaf = str(key).rsplit(".", 1)[-1]
        if leaf in CREDENTIAL_KEYS:
            credential_values[leaf] = value
        else:
            config_values[str(key)] = value
    return config_values, credential_values


def _read_settings_text(path: Union[str, Path]) -> str:
    """读设置文件的文本：先认 UTF-16 的 BOM，再按 UTF-8（带 BOM 也认），不行再按系统码页试一次。

    2026-09 踩过：`read_text(encoding="utf-8")` 遇到非 UTF-8 的文件（记事本存成 ANSI /
    GBK 的配置，里面全是中文注释）抛的是 **UnicodeDecodeError**，它不是 OSError、没人接住，
    于是点「导入配置文件」什么都不发生（界面上连红字都没有）。
    记事本存成「Unicode」的是 UTF-16（带 BOM），按 cp1252 解出来是夹着 NUL 的乱码，
    YAML 直接报「不是合法的 YAML」—— 所以 BOM 要先看（与 `mobile/settings_io.py` 同口径）。
    """
    raw = Path(path).read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    encodings = ["utf-8-sig"]
    preferred = locale.getpreferredencoding(False)
    if preferred and preferred.lower().replace("-", "") != "utf8":
        encodings.append(preferred)                    # 中文 Windows 上就是 cp936 / GBK
    encodings.append("cp1252")
    for encoding in encodings:
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")        # 兜底：交给 YAML 去报错


def read_settings_file(path: Union[str, Path]) -> Tuple[str, Dict[str, Any], str]:
    """读一个设置文件，判断它是 config.yaml 还是 wiki_credentials.yaml。

    返回 `(kind, values, error)`：`kind` = `"config"` / `"credentials"`，认不出来是空串；
    `values` 是**扁平化**的设置（`wikitext.producer_template` / `username`…）；
    `error` 是给用户看的一句话（没出错就是空串）。

    注意 `kind` 只是「这份文件看起来更像哪一种」；真往界面上填的时候要按**键**分
    （见 `split_settings`）。
    """
    try:
        text = _read_settings_text(path)
    except OSError as error:
        logging.error("读不了设置文件 %s：%s", path, error)
        return "", {}, f"读不了这个文件（{error}）"
    return parse_settings_text(text)


def parse_settings_text(text: str) -> Tuple[str, Dict[str, Any], str]:
    """同一套判断，但直接吃**文本**（移动端「导入 config.yaml」先把内容读出来再校验）。"""
    try:
        data = yaml.load(text, Loader=Loader)
    except Exception as error:                      # noqa: BLE001 - YAML 的报错五花八门
        logging.error("解析设置文本失败：%s", error)
        return "", {}, "不是合法的 YAML"
    values = flatten_settings(data)
    if not values:
        return "", {}, "文件里没有任何设置项"
    if any(key.split(".", 1)[0] in _CONFIG_FIELDS for key in values):
        return "config", values, ""
    if any(key in CREDENTIAL_KEYS for key in values):
        return "credentials", values, ""
    return "", {}, "既不像 config.yaml 也不像 wiki_credentials.yaml"


def _yaml_scalar(value: Any) -> str:
    """把单个值写成 YAML 标量（字符串统一用 JSON 双引号写法，YAML 直接读）。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return '\"\"'
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(str(value), ensure_ascii=False)


# 顶格「键:」= 一个配置节（wikitext / color / image / wiki），缩进的「键:」= 该节的项
_SECTION_RE = re.compile(r"^(?P<key>[A-Za-z_][A-Za-z0-9_-]*)\s*:")
_ITEM_RE = re.compile(r"^(?P<indent>\s+)(?P<key>[A-Za-z_][A-Za-z0-9_-]*)\s*:")


def save_config_values(values: Mapping[str, Any]) -> bool:
    """把若干项配置写回 config.yaml，尽量保留文件里的注释与其它内容。

    values 的键是「节.项」（如 `wikitext.producer_template` / `wiki.api_url`），
    顶格项直接写键名（如 `lang`）。文件里已有的键就地换值（同一键出现多次就**一起换**），
    没有的补在该节末尾。只改值不改结构。
    """
    path = config_path()
    try:
        text = path.read_text(encoding="UTF-8") if path.exists() else ""
    except OSError as e:
        logging.error("无法读取配置文件 %s：%s", path, e)
        return False
    lines = text.splitlines() or ["--- !Config"]

    pending: Dict[tuple, Any] = {}
    for key, value in values.items():
        section, _, name = str(key).rpartition(".")
        pending[(section or None, name)] = value

    written = set()
    out = []
    section = None
    section_end: Dict[Optional[str], int] = {None: 0}
    for line in lines:
        top = _SECTION_RE.match(line)
        if top:
            name = top.group("key")
            wanted = (None, name)
            if wanted in pending:
                # 顶格项就是我们要写的那一项：**就地换值**，别把它当成「新的一节」。
                # 2026-09 踩过：旧写法把顶格行一律当节头，pending 里的值永远配不上，
                # 只好在文件末尾再追加一份 → 每存一次多一份重复键（用户 dist 里的
                # config.yaml 就是这么被撑起来的）；而 YAML 取**最后**一个，
                # 后来追加的那份（值可能是空的）会把前面的设置顶掉，字体变回默认就是这么来的。
                out.append(f"{name}: {_yaml_scalar(pending[wanted])}")
                written.add(wanted)
                section = None
                section_end[None] = len(out)
                continue
            section = name
            section_end.setdefault(section, len(out) + 1)
            out.append(line)
            continue
        item = _ITEM_RE.match(line) if section else None
        if item:
            wanted = (section, item.group("key"))
            if wanted in pending:
                out.append(f"{item.group('indent')}{item.group('key')}: "
                           f"{_yaml_scalar(pending[wanted])}")
                written.add(wanted)
            else:
                out.append(line)
            section_end[section] = len(out)
            continue
        if section is not None and line.strip() and not line.startswith(" "):
            section = None                    # 离开上一节
        out.append(line)
        section_end[section] = len(out)

    # 文件里没有的项：补在它所在节的末尾（同一节里的多次插入从后往前，避免下标错位）
    missing = {key: value for key, value in pending.items() if key not in written}
    for (sec, name), value in sorted(missing.items(), key=lambda kv: -section_end.get(kv[0][0], 0)):
        line = f"{'  ' if sec else ''}{name}: {_yaml_scalar(value)}"
        out.insert(section_end.get(sec, len(out)), line)

    try:
        path.write_text("\n".join(out) + "\n", encoding="UTF-8")
        return True
    except OSError as e:
        logging.error("无法写入配置文件 %s：%s", path, e)
        return False


def _patch_credential_line(key: str, raw: str) -> bool:
    """把 `key: <raw>` 这行写进凭据文件（已有就换那一行，没有就追加）。raw 已是 YAML 文本。"""
    path = credentials_path()
    try:
        text = path.read_text(encoding="UTF-8") if path.exists() else ""
        line = f"{key}: {raw}"
        pattern = re.compile(rf"(?m)^{re.escape(key)}\s*:.*$")
        if pattern.search(text):
            text = pattern.sub(lambda _match: line, text)
        else:
            text = text.rstrip() + "\n" + line + "\n"
        path.write_text(text, encoding="UTF-8")
        return True
    except OSError as e:
        logging.error("无法写入凭据文件 %s：%s", path, e)
        return False


def save_credential(key: str, value: str) -> bool:
    """把单个字符串凭据写回 wiki_credentials.yaml（保留注释与其它字段）。

    键已存在则只替换那一行（用 json 字符串写法，YAML 可直接读），否则追加到文件末尾。
    界面上的「API 密钥」输入框走的就是这里（现在是「设置」页）。
    """
    return _patch_credential_line(key, json.dumps(value or "", ensure_ascii=False))


def save_credentials(values: Mapping[str, Any]) -> bool:
    """批量写凭据（用户名 / 密码 / AI 配置）；字符串加引号，布尔值写成裸 true/false。"""
    ok = True
    for key, value in values.items():
        raw = ("true" if value else "false") if isinstance(value, bool) else \
            json.dumps(str(value or ""), ensure_ascii=False)
        if not _patch_credential_line(str(key), raw):
            ok = False
    return ok
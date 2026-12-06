"""侧栏「刊」：生成榜单条目的完整流程。

用户 2026-11-15 要求：点「刊」→ 问生成哪种榜单（目前只有 U 榜）→ 问哪一期 →
下载该期的 niconico 周刊视频、从画面里识别出每个名次的数据 → 打开「榜单」页校对 →
生成条目并转到提交页。

    ask_chart() → ask_index() → collect_work() → open_chart_editor() → 写文件 → 提交页

数据来源分三层（都没有就留空，让用户在表格里手填）：

1. **画面**（`utils/chart_recognize.py`）：名次 / 曲名 / P名 / 再生 / コメント / マイリスト
   —— 这些是**当周统计值**，只能从视频里读；
2. **`getthumbinfo`**（`utils/chart_nico.py`）：稿件编号（按曲名搜）、投稿时间、歌姬（tag）；
3. **人工**：表格里能改任何一格，`其他参数` 一格用来补 `翻唱 = 1` 这类站上才有的参数。
"""
import logging
import re
import time
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence

from config.config import get_config, get_output_path
from utils import (chart_cache, chart_entry, chart_external, chart_nico, chart_playlist,
                   chart_previous, chart_recognize, chart_video, chart_wikitext, user_dict)
from utils.helpers import prompt_choices, prompt_response
from utils.string import is_empty, safe_filename

# 「其他参数」一格里的分隔符：`翻唱 = 1; 评论权重 = 0.97`
EXTRA_SEPARATOR_RE = re.compile(r"[;；\n]+")
EXTRA_PAIR_RE = re.compile(r"^\s*([^=＝]+?)\s*[=＝]\s*(.*?)\s*$")
# 歌姬名的分隔符（`重音Teto、初音未来`）
NAME_SEPARATOR_RE = re.compile(r"[、,，/／]+")


@dataclass
class ChartRow:
    """榜单表格的一行（＝一个名次）。字段名就是「榜单」页上的列名。"""
    rank: str = ""            # 本周
    title: str = ""           # 曲名
    vocalist: str = ""        # 歌姬
    producer: str = ""        # P主
    video_id: str = ""        # 稿件编号（sm…）
    time: str = ""            # 投稿时间（JST，站上就是这么写的）
    score: str = ""           # 得点
    view: str = ""            # 再生
    comment: str = ""         # 评论
    mylist: str = ""          # 收藏（マイリスト）
    like: str = ""            # 点赞（いいね，2023 之后的新版视频才有）
    entry: str = ""           # 条目（站内条目名，与曲名不同时才填）
    cover: str = ""           # 翻唱（1 = 是；按 n 站标题 / 简介自动判断，可改）
    last: str = ""            # 上周
    trend: str = ""           # 走势
    rate: str = ""            # rate（前周比）
    section: str = ""         # 小节：空＝主榜，`番外`
    badge: str = ""           # 角标：PICKUP / TOPIC / 上周冠军
    other: Dict[str, str] = field(default_factory=dict)   # 其他参数（评论权重 …）
    note: str = ""            # 备注（补全情况，只读）
    raw_title: str = ""       # 模型抄的原文曲名（去掉【…】之前）
    raw_vocalist: str = ""    # 模型抄的原文歌姬（归一化之前，用来学进用户词典）
    auto_entry: str = ""      # 程序自动填的「条目」（用户手改过才会与 entry 不同）
    seq: str = ""             # 播放列表里的顺序（TOPIC 区按它排，不按名次数字）

    COLUMNS = {
        "rank": "本周", "title": "曲名", "vocalist": "歌姬", "producer": "P主",
        "video_id": "id", "time": "时间", "score": "得点", "view": "再生",
        "comment": "评论", "mylist": "收藏", "like": "点赞", "entry": "条目",
        "cover": "翻唱", "last": "上周", "trend": "走势", "rate": "rate",
        "section": "小节", "badge": "角标",
    }

    # 识别 / 对齐过程中用的内部字段：**不是**站上参数，绝不能写进 bricks
    INTERNAL_KEYS = ("raw_title", "raw_vocalist", "标签", "label", "备注", "note", "comment_note",
                     "_序")

    # ---------------------------------------------------------- 识别结果 → 行
    @classmethod
    def from_recognized(cls, raw: Dict[str, object]) -> "ChartRow":
        """`chart_recognize` 的一行（键是站上的参数名）→ `ChartRow`。"""
        row = cls()
        reverse = {label: name for name, label in cls.COLUMNS.items()}
        reverse["备注"] = "note"
        for key, value in (raw or {}).items():
            name = reverse.get(str(key))
            text = "" if value is None else str(value).strip()
            if name:
                setattr(row, name, text)
            elif str(key).startswith("_") or str(key) in cls.INTERNAL_KEYS:
                # `_帧` / `_序` / `raw_title` / `标签`（模型抄的原文）：内部用，不当「其他参数」
                if str(key) == "raw_title" and text:
                    row.raw_title = text
                elif str(key) == "_序" and text:
                    row.seq = text
                continue
            elif text:
                row.other[str(key)] = text
        # 曲名去掉 `【…】`（那是歌姬，不是曲名的一部分），原文留着给「歌姬」兜底
        if not row.raw_title:
            row.raw_title = row.title
        row.title = chart_nico.clean_song_title(row.title) or row.title
        row.raw_vocalist = row.vocalist
        if not row.vocalist:
            row.vocalist = chart_nico.vocalists_from_title(row.raw_title)
        if row.vocalist:
            row.vocalist = chart_nico.normalize_vocalists(row.vocalist)
        row.section = chart_recognize.normalize_section(row.section)
        row.badge = chart_recognize.normalize_badge(row.badge)
        row.last = chart_recognize.clean_last_rank(row.last)
        row.entry = user_dict.lookup_title(row.title)
        row.auto_entry = row.entry
        return row


    def is_empty(self) -> bool:
        """曲名 / 稿件编号 / 得点 都没有：空行（`render` 会跳过，只填了名次也算空）。"""
        return all(is_empty(value) for value in (self.title, self.video_id, self.score))

    def to_params(self) -> Dict[str, str]:
        """→ `{{VOCALOID_&_UTAU_Ranking/bricks}}` 的参数（空值不写）。

        只写站上模板真正认的参数：`走势` 不写（模板自己按 `本周` 与 `上周` 比大小画箭头，
        写了反而是 `up`/`down` 这种模板看不懂的字），`上周` 只有「上期：数字」才写
        （新曲不写，模板自己渲染彩色的 N E W ! !）。
        """
        params: Dict[str, str] = {name: value for name, value in self.other.items()
                                  if name not in ("走势", "raw_title", "标签", "备注")}
        # 用户 2026-12-03（#65）：`|评论权重` 在站上一律两位小数（0.9 → 0.90），
        # 而且不能把 `×0.94` 这种卡片乘号原样写进条目。
        if "评论权重" in params:
            weight = chart_recognize.clean_weight(params.get("评论权重"), "评论权重")
            if weight:
                params["评论权重"] = weight
            else:
                params.pop("评论权重", None)
        # 站上有对应条目时，曲名直接用**条目译名**、不再写 `|条目`
        # （用户 2026-11-17：Synzi 要求「本来就应该改条目译名的，也没想着要放视频原名」）。
        title = self.title
        entry = str(self.entry or "").strip()
        if entry and entry != str(title or "").strip():
            title = entry
            entry = ""
        # `翻唱` 有独立一列；旧数据 / 手写在「其他参数」里的 `翻唱 = 1` 照样认
        cover = str(self.cover or self.other.get("翻唱") or "").strip()
        known = {
            "前缀": chart_wikitext.id_prefix(self.video_id),
            "id": chart_wikitext.plain_id(self.video_id),
            "曲名": title,
            "条目": entry,
            "翻唱": cover,
            "歌姬": self.vocalist,
            "P主": self.producer,
            "时间": self.time,
            "本周": self.rank,
            "上周": chart_recognize.clean_last_rank(self.last),
            "rate": self.rate,
            "得点": self.score,
            "再生": self.view,
            "评论": self.comment,
            "收藏": self.mylist,
            "点赞": self.like,
        }
        for name, value in known.items():
            text = str(value or "").strip()
            if text:
                params[name] = text
            else:
                params.pop(name, None)
        # 角标 OP / ED 的名次永远是 `本周 = OP` / `ED`（《周刊UTAU排行榜60》的写法）。
        # 播放列表没给、旧缓存把这格丢了的时候靠这里补回来 —— 否则模板画不出这张卡
        # （用户 2026-11-19 的 #61：OP 行只剩曲名和色条）。
        badge = str(self.badge or "").strip().upper()
        if badge in ("OP", "ED"):
            params["本周"] = badge
        # 角标（PICKUP / TOPIC / 上周冠军）自动补 `|color` 与 `|bottom-column`；
        # 用户在「其他参数」里手填的 `color` 优先，不会被覆盖。
        params.update(chart_wikitext.badge_params(self.badge, params))
        return params

    def to_dict(self) -> Dict[str, object]:
        """→ 可写进 JSON 缓存的普通字典。"""
        return {item.name: (dict(self.other) if item.name == "other" else getattr(self, item.name))
                for item in fields(self)}

    @classmethod
    def from_dict(cls, data: object) -> "ChartRow":
        """JSON 缓存里的字典 → `ChartRow`（缺的字段用默认值）。"""
        row = cls()
        for item in fields(cls):
            if not isinstance(data, dict) or item.name not in data:
                continue
            value = data[item.name]
            if item.name == "other":
                row.other = {str(key): str(text) for key, text in dict(value or {}).items()
                             if str(text).strip()}
            else:
                setattr(row, item.name, "" if value is None else str(value))
        return row


    def other_text(self) -> str:
        """`其他参数` 一格的文本（`翻唱 = 1; 评论权重 = 0.97`）。"""
        return "; ".join(f"{name} = {value}" for name, value in self.other.items()
                         if str(value).strip())

    def set_other_text(self, text: str) -> None:
        self.other = parse_extra(text)

    def key(self) -> str:
        return chart_wikitext.plain_id(self.video_id)


def parse_extra(text: str) -> Dict[str, str]:
    """`翻唱 = 1; 评论权重 = 0.97` → 字典（认不出的碎片忽略）。"""
    params: Dict[str, str] = {}
    for chunk in EXTRA_SEPARATOR_RE.split(str(text or "")):
        match = EXTRA_PAIR_RE.match(chunk or "")
        if match:
            params[match.group(1).strip()] = match.group(2).strip()
    return params


@dataclass
class ChartWork:
    """一次生成的全部数据：「榜单」页与 wikitext 渲染都读它。"""
    spec: chart_nico.ChartSpec
    index: int
    video_id: str = ""
    uploader: str = ""
    publish: str = ""          # 发布时间（UTC+8）
    start: str = ""            # 起始时间（集計期間）
    end: str = ""
    rule: str = ""             # 统计规则（2008 / 2023）
    description: str = ""      # 视频简介（已经按站上的分行习惯拆好）
    bilibili: str = ""         # 转载的 BV 号
    notes: str = ""            # ==杂谈==
    rows: List[ChartRow] = field(default_factory=list)
    playlist: List[dict] = field(default_factory=list)   # 官方播放列表（这一期该有哪些行）
    frames: int = 0            # 识别时用了几帧
    source: str = ""           # 榜单视频是怎么找到的
    from_cache: bool = False   # 是不是直接沿用上次的识别结果
    # 数字自检结果（`chart_recognize.recognize` 填）。新口径：
    # `{numbered: 有数字的行数, consistent: 自洽行数, doubtful: [{title, why}],
    #   cleared: 被清空的行数, audit: {monotonic, shared, rankless, cover}}`；
    # 旧缓存里可能只有 `{checked, passed, left, repaired, reread}`，展示端两种都认。
    numbers_report: dict = field(default_factory=dict)
    # 整页排名表的逐页版式扫描结果（名次 → 数字）。用户 2026-12-06：同一期重跑时
    # 别再重跑一遍表格 OCR；识别时命中就直接用、识别完写回缓存。
    table_scan: dict = field(default_factory=dict)

    @property
    def title(self) -> str:
        return self.spec.page_title(self.index)

    def summary(self) -> str:
        """标题栏右边那行小字。"""
        parts = [f"{len(self.rows)}个名次"]
        if self.frames:
            parts.append(f"识别{self.frames}帧")
        if self.source:
            parts.append(f"视频来自{self.source}")
        if self.from_cache:
            parts.append("沿用上次识别结果")
        missing = sum(1 for row in self.rows if not row.video_id)
        if missing:
            parts.append(f"{missing}行没找到稿件")
        extra = sum(1 for row in self.rows if str(row.section or "").strip() == "番外")
        if extra:
            parts.append(f"{extra}行在番外榜")
        report = self.numbers_report or {}
        if "numbered" in report:
            # 新口径（用户 2026-12-03）：有多少行读到数字、其中多少行自洽、多少首存疑。
            # 旧报告的 `left` 只记「存疑曲名」，没有 `doubtful` 时拿它的长度兜底，
            # 这样新字段先落地、`chart_recognize` 还没改完时也能显示。
            numbered = int(report.get("numbered") or 0)
            consistent = report.get("consistent")
            if consistent is None:
                consistent = report.get("passed", 0)
            doubtful = report.get("doubtful")
            if doubtful is None:
                doubtful = report.get("left") or []
            parts.append(f"有数字 {numbered} 行 · 自洽 {int(consistent or 0)} · "
                         f"存疑 {len(doubtful)}")
        elif report.get("checked"):
            # 旧口径（旧缓存沿用）：`数字校验x/y通过`。
            parts.append(f"数字校验{report.get('passed', 0)}/{report['checked']}通过")
        return " · ".join(parts)


# ---------------------------------------------------------------- 提问

def ask_chart() -> Optional[chart_nico.ChartSpec]:
    """问要生成哪种榜单（目前只有 U 榜，以后往 `CHARTS` 里加就行）。"""
    specs = list(chart_nico.CHARTS.values())
    if len(specs) == 1:
        return specs[0]
    labels = [f"{spec.label}（{spec.page_prefix}）" for spec in specs]
    index = prompt_choices("要生成哪种榜单？", labels)
    return specs[index - 1] if 1 <= index <= len(specs) else None


def ask_index(spec: chart_nico.ChartSpec) -> int:
    """问要生成哪一期（只填数字）。"""
    while True:
        answer = prompt_response(f"要生成《{spec.label}》的哪一期？（填期数，例如52）")
        digits = re.sub(r"\D", "", str(answer or ""))
        if digits:
            return int(digits)
        logging.warning("期数要填数字（收到「%s」）", answer)


def ask_video_id(spec: chart_nico.ChartSpec, index: int) -> str:
    """站上没写、站内也搜不到时，让用户贴榜单视频链接。"""
    answer = prompt_response(
        f"没找到第{index}期《{spec.label}》的榜单视频，请贴niconico链接（sm…）；"
        "留空放弃这次生成")
    return chart_nico.normalize_id(answer)


# ---------------------------------------------------------------- 数据收集

def ask_reuse(spec: chart_nico.ChartSpec, index: int, payload: dict) -> bool:
    """有缓存时问一句：沿用上次结果（True）还是重新下载并识别（False）。

    `prompt_choices` 自己会按「图形界面 / 终端」分开问（界面上是按钮，终端里是编号菜单），
    两种都是「1 = 沿用」。
    """
    prompt = (f"{chart_cache.reuse_hint(spec, index, payload)}。"
              "沿用上次结果，还是重新下载并识别？")
    return prompt_choices(prompt, ["沿用上次结果", "重新下载并识别"]) == 1


def work_from_cache(spec: chart_nico.ChartSpec, index: int, payload: dict) -> ChartWork:
    """缓存 → `ChartWork`（一次网络请求都不发）。"""
    work = ChartWork(spec=spec, index=index, from_cache=True)
    for name in chart_cache.WORK_FIELDS:
        value = (payload or {}).get(name)
        if value not in (None, ""):
            setattr(work, name, value)
    work.rows = [ChartRow.from_dict(item) for item in (payload or {}).get("rows") or []]
    work.frames = int(payload.get("frames") or 0)
    work.source = str(payload.get("source") or "上次识别结果")
    return work


# 底部进度条：每一项任务**各自** 0~100%（用户 2026-11-16 的要求：下载的 45% 和识别的 45%
# 不是同一个 45%）。这里只留一份阶段名清单，用来把「这一句属于哪项任务」对齐好。
PROGRESS_STAGES = ("find", "playlist", "download", "extract", "recognize", "enrich", "finish")


class ProgressReporter:
    """每一项任务**各自**的 0~100% 进度，拼在「正在…」后面。

    用户 2026-11-16 的要求：进度百分比要按任务分开 —— 下载视频的 45% 和识别画面的 45%
    不是同一个 45%。所以这里不再把所有阶段塞进一条全局进度条（原来下载 5–45%、
    识别 55–85% 那种），而是 **`stage` 一变就从头计数**；同一任务内仍然只往上走
    （重试、回退都不会让数字倒退）。

    没有可测进度的步骤（找视频、搜 B站转载、收尾）调 `note()` 或 `at(..., None)`，
    只显示文字、不带百分号。
    """

    def __init__(self, notify: Callable[[str], None]) -> None:
        self._notify = notify
        self._stage = ""
        self._floor = 0.0

    def at(self, stage: str, text: str, fraction: Optional[float] = None) -> None:
        """报一句带百分比的状态：`notify("正在下载榜单视频…（32%）")`（`fraction=None` 不带百分比）。"""
        stage = str(stage or "")
        if fraction is None:
            self._notify(text)
            return
        try:
            ratio = max(0.0, min(1.0, float(fraction or 0)))
        except (TypeError, ValueError):
            ratio = 0.0
        if stage != self._stage:
            self._stage = stage
            self._floor = 0.0
        ratio = max(self._floor, ratio)
        self._floor = ratio
        self._notify(f"{text}（{int(round(ratio * 100))}%）")

    def note(self, text: str) -> None:
        """只报文字、不带百分比（用于没有可测进度的步骤）。"""
        self._notify(text)

    def done(self, text: str) -> None:
        """整段跑完：这一句是结论，不带百分比。"""
        self._notify(text)


def _apply_external(spec: chart_nico.ChartSpec, index: int,
                    rows: Sequence[ChartRow]) -> int:
    """把「站外资料」里本来就空着的数字补进行里（#68 第 1 名那种画面里没有的）。"""
    if not rows:
        return 0
    data = chart_external.load(spec, index)
    if not data.get("rows"):
        return 0
    filled = chart_external.apply(rows, data)
    if filled:
        logging.info("外部资料：这一轮补了%d处数字", filled)
    return filled


def _missing_data_note(work: ChartWork) -> str:
    """把「没找到稿件 / 画面没读到数字」的行写进页面「杂谈」，用户一眼知道要补哪几行。

    用户 2026-12-06（#68）：行里的「备注」是内部字段，不会出现在页面上，用户只能看到
    一行没有链接、没有数字的空行，不知道是没法找还是没读到。
    """
    lines: List[str] = []
    for row in work.rows or []:
        rank = str(row.rank or "").strip()
        if rank in ("OP", "ED"):
            continue
        title = str(row.title or "").strip() or "（曲名没读到）"
        if not str(row.video_id or "").strip():
            lines.append(f"* 第{rank or '？'}名 {title}：没找到稿件编号")
        elif not str(row.score or "").strip() and str(row.badge or "").upper() not in ("HISTORY", "OP", "ED"):
            lines.append(f"* 第{rank or '？'}名 {title}：画面里没读到数字")
        elif str(row.score or "").strip() and not all(
                str(value or "").strip()
                for value in (row.view, row.comment, row.mylist)):
            lines.append(f"* 第{rank or '？'}名 {title}：只有得点，分项（再生/评论/收藏）缺")
    if not lines:
        return ""
    return "下面几行这次没读到数据，需要手补：\n" + "\n".join(lines)


def _write_draft(work: ChartWork) -> Optional[Path]:
    """识别完先落一份「（草稿）」：中途关掉程序 / 后面步骤出错时，至少还有一份能改的文本。

    用户 2026-12-06（#68）：第二轮补全到一半被中断，既没有最终条目也没有任何文件，
    只能重跑。草稿和正式条目分开命名，不会覆盖最终产物。
    """
    try:
        content = chart_wikitext.render(work)
    except Exception as error:               # noqa: BLE001 - 草稿写不出来不该影响主流程
        logging.warning("写草稿失败（渲染出错）：%s", error)
        return None
    if is_empty(str(content).strip()):
        return None
    folder = get_output_path()
    path = Path(folder).joinpath(f"{safe_filename(work.title)}（草稿）.wikitext")
    try:
        Path(folder).mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    except OSError as error:
        logging.warning("写草稿失败：%s", error)
        return None
    logging.info("草稿已写出：%s（%d行）", path, len(work.rows))
    return path


def collect_work(spec: chart_nico.ChartSpec, index: int, progress=None,
                 reuse=None) -> Optional[ChartWork]:
    """找视频 → 抽帧 → 识别 → 补齐每条数据。识别不出名次也照样返回（表格里手填）。

    `reuse` 是「有缓存时问一句」的回调（签名 `(spec, index, payload) -> bool`，
    测试里可以直接传假的）；`progress` 是状态栏文字的回调。
    每个耗时步骤之间都调一次 `ui.check_run_cancelled()`：用户点了「清除对话记录」/
    切了功能就立刻抛 `RunCancelled`，不会在后台偷偷下载完 53 MB 再识别 28 批。
    """
    from utils import ui

    notify = progress or ui.status
    reporter = ProgressReporter(notify)
    cached = chart_cache.load(spec, index)
    if chart_cache.is_usable(cached):
        chooser = reuse or ask_reuse
        if chooser(spec, index, cached):
            work = work_from_cache(spec, index, cached)
            filled = fill_last_ranks(work)
            filled += _apply_external(spec, index, work.rows)
            logging.info("沿用上次识别结果：第%s期《%s》%d行（按上一期补了%d行上周名次）",
                         index, spec.label, len(work.rows), filled)
            notify(f"已沿用第{index}期上次的识别结果（{len(work.rows)}行）")
            return work
    ui.check_run_cancelled()
    reporter.at("find", f"正在找第{index}期《{spec.label}》的榜单视频…")
    video_id, source = chart_nico.find_ranking_video(spec, index)
    if not video_id:
        video_id = ask_video_id(spec, index)
        source = "手动填写"
    if not video_id:
        logging.info("没有榜单视频，已取消生成榜单条目")
        return None
    info = chart_nico.thumbinfo(video_id)
    if info is None:
        logging.error("取不到%s的niconico元数据（可能已削除或非公开）", video_id)
        ui.status(f"取不到{video_id}的元数据（视频可能已削除），换个编号或放弃")
        return None
    work = ChartWork(spec=spec, index=index, video_id=str(info.get("id") or video_id),
                     uploader=str(info.get("uploader") or ""),
                     publish=chart_nico.format_publish(info["date_jst"]),
                     rule=spec.default_rule,
                     description=chart_nico.split_description(info.get("description") or ""),
                     source=source)
    work.start, work.end = chart_nico.parse_period(info.get("description") or "")
    found_index = chart_nico.parse_index(info.get("title") or "")
    if found_index and found_index != index:
        logging.warning("榜单视频「%s」标的是第%s期，与填写的第%s期不一致",
                        info.get("title"), found_index, index)
        work.notes = (f"# 视频标题标的是 #{found_index}，请核对期数。\n")
    ui.check_run_cancelled()
    cfg = get_config().chart
    reporter.at("playlist", "正在读这一期的官方播放列表…")
    work.playlist, playlist_error = chart_playlist.fetch_playlist_ex(info.get("description") or "")
    if work.playlist:
        reporter.note(f"官方播放列表：{len(work.playlist)}条")
    else:
        # 用户 2026-11-19：第 61 期那次 FC2 回 502，程序只是安静降级，结果 PICKUP / TOPIC /
        # HISTORY / ED 全丢、番外只剩两首。播放列表是这些段的骨架，取不到必须说清楚。
        if playlist_error:
            logging.warning("播放列表没取到（%s）：这次只能按画面识别", playlist_error)
            reporter.note(f"播放列表没取到（{playlist_error}）：这次只能按画面识别，"
                          "PICKUP/TOPIC/HISTORY 可能不全，稍后可点「重新识别」再试一次")
            note = f"# 官方播放列表没取到（{playlist_error}），本期的 PICKUP/TOPIC/HISTORY " \
                   "可能不全；重跑一次通常就好。\n"
            work.notes = note + str(work.notes or "")
    reporter.at("download", "正在下载榜单视频…", 0.0)

    def report_video(stage: str, fraction: float, detail: str = "") -> None:
        suffix = f"{detail}，" if detail else ""
        if stage == "download":
            reporter.at("download", f"正在下载榜单视频…{suffix}", fraction)
        else:
            reporter.at("extract", f"正在抽取榜单画面…{suffix}", fraction)

    frames: List = []
    video_path: Optional[Path] = None
    duration = 0.0
    # 各阶段耗时（用户 2026-11-18：下次再问「为什么慢」时日志里直接能看出来）
    spent: Dict[str, float] = {}

    def mark(name: str, since: float) -> float:
        spent[name] = spent.get(name, 0.0) + (time.time() - since)
        return time.time()

    # 视频落在缓存目录里（用户 2026-11-18：同一期重跑别再从 niconico 下一遍 65MB）；
    # 抽出来的帧由 extract_frames 自己用临时目录，跑完就删。
    video_dir = chart_cache.folder() / "video"
    phase = time.time()
    frames, video_path, duration = chart_video.prepare_frames(
        work.video_id, cfg.frame_interval, cfg.max_frames, workdir=video_dir,
        cancel=ui.check_run_cancelled, progress=report_video)
    chart_video.prune_videos(video_dir, getattr(cfg, "keep_videos", 5))
    phase = mark("下载+抽帧", phase)
    if not frames:
        ui.check_run_cancelled()
        reporter.at("extract", "下载 / 抽帧没成功，改用浏览器截图…")
        frames = capture_in_browser(work.video_id)
    frames_from_bilibili = False
    if not frames:
        # 用户 2026-12-04 的 #66：niconico 这期只对日本 IP 开放（geo restriction），
        # 但B站有人搬了同一期视频 —— 用转载当取帧源，识别链路完全一样。
        reason = chart_video.last_error() or "下载 / 抽帧没成功"
        bvid = str(work.bilibili or (cached or {}).get("bilibili") or "").strip()
        if not bvid and cfg.bilibili_search:
            bvid = str(find_bilibili(spec, index,
                                     previous=str((cached or {}).get("bilibili") or "")) or "").strip()
        if bvid:
            reporter.at("extract", f"niconico 取不到（{reason}），改用B站转载 {bvid}…")
            logging.info("榜单视频%s改用B站转载%s（niconico：%s）", work.video_id, bvid, reason)
            frames, video_path, duration = chart_video.prepare_frames_from_bilibili(
                bvid, work.video_id, cfg.frame_interval, cfg.max_frames, workdir=video_dir,
                cancel=ui.check_run_cancelled, progress=report_video)
            if frames:
                frames_from_bilibili = True
                work.bilibili = bvid
                reporter.note(f"niconico 取不到（{reason}），这轮画面取自B站转载 {bvid}")
    work.frames = len(frames)
    # 用户 2026-12-06 的第二件事：B站转载的同一期视频当**第二视频源**。niconico 的画面
    # 读不清的卡片/表格页，换一路来源再读一遍；文件名带 `-bili` 后缀，不会覆盖 niconico
    # 下来的 `<sm号>.mp4`。只在已经知道 BV 号时才尝试，拿不到就静默跳过（不影响主流程）。
    alt_frames: List = []
    bvid = str(work.bilibili or (cached or {}).get("bilibili") or "").strip()
    if frames and bvid and not frames_from_bilibili and getattr(cfg, "bilibili_search", False):
        try:
            alt_frames, _alt_path, _alt_duration = chart_video.prepare_frames_from_bilibili(
                bvid, work.video_id, cfg.frame_interval, cfg.max_frames,
                workdir=video_dir, cancel=ui.check_run_cancelled,
                cache_suffix="-bili")
            if alt_frames:
                logging.info("榜单：B站转载%s的第二路帧%d张（换源交叉校验用）",
                             bvid, len(alt_frames))
        except ui.RunCancelled:
            raise
        except Exception as error:                   # noqa: BLE001 - 第二路拿不到就用主路
            logging.info("榜单：B站转载第二路帧没拿到（%s），这轮只用niconico画面", error)
            alt_frames = []
    if frames:
        ui.check_run_cancelled()
        reporter.at("recognize", f"正在识别{len(frames)}帧榜单画面…", 0.0)

        def report(done: int, total: int) -> None:
            reporter.at("recognize", f"正在识别榜单画面：第{min(done + 1, total)}/{total}批…",
                        done / total if total else 0.0)

        refetch = None
        if video_path is not None and duration:
            def refetch(start: float, end: float) -> List:
                return chart_video.resample_frames(video_path, start * duration,
                                                   end * duration, duration=duration)

        try:
            numbers_report: dict = {}
            recognized = chart_recognize.recognize(
                frames, spec, index, batch=cfg.ai_batch, extra=cfg.ai_prompt,
                progress=report, main_limit=int(cfg.main_limit or 0),
                playlist=work.playlist or None, duration=duration, refetch=refetch,
                parallel=int(getattr(cfg, "ai_parallel", 1) or 1),
                rule=str(work.rule or ""), numbers_report=numbers_report,
                alt_frames=alt_frames or None,
                cached_table_scan=work.table_scan or None,
                save_table_scan=lambda table: setattr(work, "table_scan", dict(table or {})))
            if numbers_report.get("checked") or numbers_report.get("numbered"):
                work.numbers_report = numbers_report
        except ui.RunCancelled:
            raise
        except Exception as error:                       # noqa: BLE001 - 别让整轮白跑
            # 用户 2026-11-18：第 61 期在 `align()` 里抛 ValueError，整轮结果全丢，
            # 界面只弹「预期外的错误」。识别挂了也要把播放列表骨架交出去（曲名 / id 齐全、
            # 数字空着），至少能在「榜单」页手填；原因照样写进日志。
            logging.error("榜单画面识别失败，退回播放列表骨架：%s", error, exc_info=error)
            reporter.note(f"识别出错（{error}），已按播放列表先摆好行，可在「榜单」页手填")
            recognized = chart_recognize.skeleton_rows(
                work.playlist or [], int(cfg.main_limit or 0))
        phase = mark("识别", phase)
        chart_recognize.apply_weights(recognized, str(work.rule or ""))
        work.rows = [ChartRow.from_recognized(row) for row in recognized]
        report_missing(work.rows)
    else:
        # 用户 2026-12-04 的 #66：这个稿件只对日本 IP 开放（yt-dlp 报 geo restriction），
        # 下载和浏览器截图都拿不到帧。以前这里只留空表；现在把「为什么」写进日志/备注，
        # 并按播放列表摆好骨架（曲名 / id 齐全），至少能在「榜单」页手填数字。
        reason = chart_video.last_error() or "下载 / 抽帧没成功"
        logging.error("榜单视频取不到：%s", reason)
        reporter.at("extract", f"榜单视频取不到：{reason}")
        reporter.note(f"视频取不到：{reason}")
        note = f"视频取不到：{reason}"
        work.notes = f"{work.notes}；{note}" if str(work.notes or "").strip() else note
        recognized = chart_recognize.skeleton_rows(work.playlist or [],
                                                   int(cfg.main_limit or 0))
        work.rows = [ChartRow.from_recognized(row) for row in recognized]
        report_missing(work.rows)
    ui.check_run_cancelled()
    reporter.at("enrich", "正在补全稿件编号…", 0.0)

    def report_enrich(done: int, total: int) -> None:
        reporter.at("enrich", f"正在补全稿件编号：第{done}/{total}行…",
                    done / total if total else 0.0)

    enrich_rows(work.rows, progress=report_enrich, window=search_window(work))
    reporter.at("enrich", "正在查站上条目…", 1.0)
    chart_entry.fill_entries(work.rows)
    reporter.at("enrich", "正在核对上一期的名次…", 1.0)
    fill_last_ranks(work)
    _apply_external(spec, index, work.rows)
    phase = mark("补全", phase)
    if cfg.bilibili_search:
        ui.check_run_cancelled()
        reporter.at("finish", "正在搜这一期的 bilibili 转载…")
        work.bilibili = find_bilibili(spec, index,
                                      previous=str((cached or {}).get("bilibili") or ""))
    mark("收尾", phase)
    missing_note = _missing_data_note(work)
    if missing_note:
        work.notes = f"{work.notes}\n{missing_note}" if str(work.notes or "").strip() else missing_note
        logging.info("杂谈里已列出%d行没读到数据的行", missing_note.count("\n* ") + 1)
    chart_cache.save(spec, index, work)
    _write_draft(work)
    # 一条「耗时账」：下次再问「为什么慢」，看这一行就知道钱花在哪
    logging.info("本轮耗时：%s（共%.0f秒）",
                 " / ".join(f"{name}{value:.0f}s" for name, value in spent.items()),
                 sum(spent.values()))
    reporter.done(f"第{index}期识别完成")
    return work


def report_missing(rows: Sequence[ChartRow]) -> None:
    """识别完把「缺了哪些名次」列出来（不改数据），由调用方写进日志 / 状态栏。"""
    payload = [{"本周": row.rank, "小节": row.section} for row in rows]
    gaps = chart_recognize.missing_ranks(payload, limit=main_limit())
    if not gaps:
        return
    parts = []
    for section, lacking in gaps.items():
        label = chart_recognize.NAME_OF_SECTION.get(section, section or "主榜")
        parts.append(f"{label}缺第{'、'.join(str(rank) for rank in lacking)}名")
    logging.warning("%s（可点「添加行」补）", "；".join(parts))


def main_limit() -> int:
    """配置里的「主榜只收录前几名」（读不到就当 20）。"""
    try:
        return int(get_config().chart.main_limit or 0)
    except Exception:                                  # noqa: BLE001 - 配置缺项不该崩
        return 20


def find_bilibili(spec: chart_nico.ChartSpec, index: int, previous: str = "") -> str:
    """找这一期的 B站转载：页面已有 → 搜 → 问一次 → 沿用上次填过的。

    `previous` 是缓存里存着的 BV 号：重新识别时保留它（用户上次手填的答案不该丢）。
    """
    def ask() -> str:
        # `prompt_response` 自己按「图形界面 / 终端」分开问，不用在这里分支
        return prompt_response(f"没搜到第{index}期的B站转载，贴BV号或链接（留空跳过）")
    # 上次已经填过就直接沿用，不再问一遍（用户手填的答案不该每次都重填）
    found = chart_nico.find_bilibili(spec, index, ask=None if previous else ask)
    if found:
        return found
    if previous:
        logging.info("这一期的B站转载沿用上次填的%s", previous)
        return previous
    logging.info("第%s期没有B站转载（可在「榜单」页的「B站转载」栏直接填BV号）", index)
    return ""


def capture_in_browser(video_id: str, count: int = 24) -> List[tuple]:
    """没有 yt-dlp / ffmpeg 时的退路：借浏览器拖进度条截图（见 utils/browser_fetch.py）。"""
    from utils import browser_fetch

    url = f"https://www.nicovideo.jp/watch/{video_id}"
    fractions = [index / float(count) for index in range(1, count + 1)]
    return list(browser_fetch.capture_frames(url, fractions))


def fix_row_names(rows: Sequence[ChartRow]) -> int:
    """纠正「P主」一列里被填成歌姬名 / 抄成曲名的情况（截图 5：110 / 125 / 139）。

    模型经常把卡片的歌手名抄进「P主」；核对方式是**只认名字**：只要这个值能对上
    已知歌姬（`chart_nico.vocalist_lookup()`）或者就等于本行的歌姬，就把它挪到「歌姬」、
    把「P主」清空，让后面的 `fill_row()` 用上传者名重新填。返回纠正了几行。
    """
    table = chart_nico.vocalist_lookup() or {}
    known = {str(name).strip() for name in table.values() if str(name).strip()}
    known.update(str(name).strip() for name in table if str(name).strip())
    fixed = 0
    for row in rows or []:
        producer = str(row.producer or "").strip()
        if not producer:
            continue
        normalized = chart_nico.normalize_vocalists(producer) or producer
        title = str(row.title or "").strip()
        if title and (producer == title or normalized == title):
            row.producer = ""
            fixed += 1
            continue
        vocalist = str(row.vocalist or "").strip()
        # 归一化没改动原值时不能算「认出来了」，否则任何 P主 都会被当成歌姬挪走
        is_vocalist = (producer in known
                       or (normalized != producer and normalized in known)
                       or producer == vocalist)
        if not is_vocalist:
            continue
        extra = normalized if normalized not in vocalist else ""
        if extra:
            row.vocalist = f"{vocalist}、{extra}" if vocalist else extra
        row.producer = ""
        fixed += 1
    if fixed:
        logging.info("榜单：%d行的「P主」其实是歌姬名，已挪到「歌姬」", fixed)
    return fixed


def fill_last_ranks(work: "ChartWork") -> int:
    """用**上一期条目**里的名次补 `上周`（只补空着的）→ 补了几行。

    用户 2026-11-17 报「番外 1、2、4 名明明 52 期都登场过，为什么还写成 new」：
    卡片上「上期」那一格常常没被读到，靠上一期条目反查最稳（见 `utils/chart_previous.py`）。
    """
    rows = list(getattr(work, "rows", None) or [])
    if not rows or not any(not str(getattr(row, "last", "") or "").strip() for row in rows):
        return 0
    table = chart_previous.previous_ranks(work.spec, work.index)
    if not table:
        return 0
    titles = chart_previous.previous_titles(work.spec, work.index)
    filled = chart_previous.apply_last_rank(rows, table, titles)
    if filled:
        logging.info("榜单：按第%d期条目补了%d行的上周名次", int(work.index) - 1, filled)
    return filled


def search_window(work: "ChartWork"):
    """这一期的投稿时间窗（`集計対象動画期間`），补全稿件时用它过滤候选。"""
    try:
        return chart_nico.parse_target_period(getattr(work, "description", "") or "")
    except Exception:                                  # noqa: BLE001 - 认不出就当没有窗口
        return (None, None)


def enrich_rows(rows: Sequence[ChartRow], search: bool = True, progress=None,
                window=(None, None)) -> None:
    """给每行补 `id` / `时间` / `P主` / `歌姬`（已经有值的保留），补不到的在备注里说明。

    `progress(已完成, 总数)` 逐行报进度，界面上能看出「还在跑第几行」；
    整个补全只写**一条**汇总日志（以前每行一行，日志页刷得看不清）。
    `window` 是这一期的投稿时间窗：搜索会带 `filters[startTime]`，短关键词也能用。
    每行之间会检查一次「这一轮是不是被放弃了」—— 40 多行 × 每行几次网络请求，
    不管的话用户点了取消还得等好几分钟。
    """
    total = len(list(rows))
    fix_row_names(rows)
    found = missing = ambiguous = 0
    for position, row in enumerate(rows, start=1):
        chart_nico.check_cancelled()
        if progress and (position == 1 or position == total or position % 5 == 0):
            progress(position, total)
        data = chart_nico.fill_row({"id": row.video_id, "曲名": row.title, "时间": row.time,
                                    "P主": row.producer, "歌姬": row.vocalist,
                                    "raw_title": row.raw_title,
                                    "翻唱": row.cover},
                                   search=search, window=window)
        if data.get(chart_nico.NO_INFO_KEY):
            # 削除 / 非公開：判翻唱只能靠「站上有没有同名歌曲页」这类别的线索
            setattr(row, "no_info", True)
        row.video_id = str(data.get("id") or row.video_id or "").strip()
        row.time = row.time or str(data.get("时间") or "")
        row.producer = row.producer or str(data.get("P主") or "")
        row.vocalist = row.vocalist or str(data.get("歌姬") or "")
        row.cover = row.cover or str(data.get("翻唱") or "")
        if data.get("ambiguous"):
            row.note = "同名稿多个，请选一个填进id"
            ambiguous += 1
        elif not row.video_id:
            row.note = "没找到稿件（曲名可能有乱码，建议手填id）"
            missing += 1
        elif not row.time:
            row.note = "没有投稿时间"
        elif data.get("loose"):
            row.note = "自动匹配（只按时间窗+相似度），请核对稿件"
        else:
            found += 1
    if total:
        extra = []
        if missing:
            extra.append(f"{missing}行没找到稿件")
        if ambiguous:
            extra.append(f"{ambiguous}行同名待确认")
        logging.info("榜单补全：%d/%d行拿到稿件编号%s", found, total,
                     f"（{'，'.join(extra)}）" if extra else "")



# ---------------------------------------------------------------- 生成

def remember_user_names(work: ChartWork) -> None:
    """把用户手填过的「曲名→条目」「日文歌姬→中文歌姬」记进 `user_names.yaml`。

    只记**用户真改过的**：跟程序自动算出来的 `auto_entry` / `raw_vocalist` 比，
    不一样才记 —— 这样文件里永远只有人的判断，程序升级也不会写脏。
    """
    titles = vocalists = multi_name = 0
    for row in work.rows or []:
        title = str(row.title or "").strip()
        entry = str(row.entry or "").strip()
        if title and entry and entry != title and entry != str(row.auto_entry or "").strip():
            if user_dict.remember_title(title, entry):
                titles += 1
        raw = str(row.raw_vocalist or "").strip()
        final = str(row.vocalist or "").strip()
        if raw and final and raw != final and not NAME_SEPARATOR_RE.search(raw):
            # 用户 2026-12-03（#65）：`UTAU` / `MMD` 这类通用 tag 不是歌姬，以前手填一次
            # 就被记成 `UTAU → 某歌姬`，下一期所有 【UTAU】 视频都会带上这个错名字。
            if chart_nico.is_generic_vocalist_key(raw):
                continue
            # 用户 2026-12-05（#67 复盘）：只学「一个日文名 → 一个歌姬」的映射。
            # 以前 1→N 也照记 —— 某行把误读的「重音テト」改成合唱名单后，`重音テト`
            # 就被永久记成「穂歌Sora、LOKE、重音Teto」，之后**每一期**所有重音テト
            # 的歌都被写成这三个人，用户每次都要手改、程序每次都再学一遍旧脏值。
            if len(chart_nico._split_vocalist_names(final)) != 1:
                multi_name += 1
                continue
            if user_dict.remember_vocalist(raw, final):
                vocalists += 1
    if multi_name:
        logging.info("用户词典：%d条「一个日文名对多个歌姬」的手填没记（会把整期歌姬写错）",
                     multi_name)
    if titles or vocalists:
        logging.info("已把手填的名字记进%s（曲名%d条、歌姬%d条）",
                     user_dict.path().name, titles, vocalists)


def write_page(work: ChartWork) -> Optional[Path]:
    """把榜单条目写到输出目录 → 文件路径（失败返回 None）。"""
    remember_user_names(work)
    content = chart_wikitext.render(work)
    if is_empty(str(content).strip()):
        logging.error("榜单条目渲染出来是空的")
        return None
    folder = get_output_path()
    path = Path(folder).joinpath(f"{safe_filename(work.title)}.wikitext")
    try:
        Path(folder).mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    except OSError as e:
        logging.error("写榜单条目失败：%s", e)
        return None
    logging.info("榜单条目已写出：%s（%d行）", path, len(work.rows))
    return path


def open_chart_editor(work: ChartWork) -> Optional[ChartWork]:
    """打开「榜单」页；取消返回 None。图形界面不可用时原样返回（终端模式）。"""
    from utils import ui

    if not ui.is_active():
        logging.warning("图形界面没启动，跳过榜单页。")
        return work
    return ui.open_chart_editor(work)


def generate_chart_entry() -> Optional[Path]:
    """侧栏「刊」的完整流程；返回写出的文件（中途放弃返回 None）。"""
    from utils import ui

    spec = ask_chart()
    if spec is None:
        ui.status("已取消生成榜单条目")
        return None
    index = ask_index(spec)
    work = collect_work(spec, index)
    if work is None:
        ui.status("已取消生成榜单条目")
        return None
    if ui.is_active():
        ui.status("「榜单」页已打开：核对名次 / 曲名 / 得点，改完点「生成条目」")
        edited = open_chart_editor(work)
        if edited is None:
            ui.status("已取消生成榜单条目")
            return None
        work = edited
    path = write_page(work)
    if path is None:
        ui.status("生成榜单条目失败（详见日志）")
        return None
    if ui.is_active() and _open_submit(work, path):
        return path
    ui.open_folder(path)
    return path


def _open_submit(work: ChartWork, path: Path) -> bool:
    """点亮提交页（实时预览 / 提交）；用不了就回退到「打开输出文件夹」。"""
    from utils.submit_editor import open_submit_editor

    return open_submit_editor(page_name=work.title, wikitext=path.read_text(encoding="utf-8"),
                              source_path=path)


__all__ = ["ChartRow", "ChartWork", "collect_work", "enrich_rows", "generate_chart_entry",
           "open_chart_editor", "parse_extra", "write_page", "ask_chart", "ask_index",
           "ask_reuse", "work_from_cache", "fix_row_names", "remember_user_names",
           "find_bilibili", "report_missing", "main_limit", "search_window",
           "ProgressReporter", "PROGRESS_STAGES"]

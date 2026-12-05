# -*- coding: utf-8 -*-
"""本地 OCR 读周刊卡片（数字交给 OCR，AI 只做兜底）。

为什么要有这一层（用户 2026-11-17 的建议）：周刊卡片上的东西其实很规整 ——
左上角一个名次，下面几行 `LAST WEEK` / `TOTAL` / `VIEW` / `COMMENT` / `MYLIST`，
再下面是曲名与歌姬。数字是最适合 OCR 的部分，用本地引擎读**零成本、无网络、可重复**，
比每次都把 4 张图丢给 AI 稳得多，也便宜得多。

引擎按优先级挑（都是懒加载，移动端/精简安装没有就返回不可用，调用方退回 AI）：

1. `rapidocr`（2.x，onnxruntime 版，`Rec.lang_type="japan"` 用多语种识别模型，
   日文假名 + 数字 + 拉丁标签都能读；首次用会自动下载模型，之后离线可用）；
2. `rapidocr_onnxruntime`（1.x，自带中英模型 —— 数字照样读得准，假名读不出）；
3. `pytesseract`（装了 `jpn` + `eng` 语言包时）。

对外只有三件事：`available()` / `read_card(图片字节)` / `parse_card(文本行)`。
`parse_card()` 是纯函数，测试直接喂字符串即可。
"""
import difflib
import logging
import re
import threading
from typing import Dict, List, Optional, Sequence, Tuple

# 名次：`149`、`149 位`、`149 LAST WEEK new!!` 都算；`TOTAL 164` 这种带标签的不算
DIGITS_ONLY_RE = re.compile(r"^\s*(\d{1,4})\s*位?\s*$")
LEADING_RANK_RE = re.compile(r"^\s*(\d{1,4})(?![\d])\s*(?:位)?\s*[^\d]")
RANK_WORD_RE = re.compile(r"(\d{1,4})\s*位")
# 标签 → 字段名（拉丁标签大小写不敏感；日文标签用原文）
NUMBER_LABELS = (
    (("得点", "得點", "TOTAL", "合計", "POINT", "SCORE"), "得点"),
    (("再生", "VIEW", "再生数"), "再生"),
    (("コメント", "COMMENT", "评论"), "评论"),
    (("マイリスト", "MYLIST", "收藏"), "收藏"),
)
LAST_LABELS = ("LAST WEEK", "前回", "上期", "先週", "先週順位")
NEW_WORDS = ("new", "初", "—", "---", "-", "圏外", "圈外")
MAX_RANK = 400
# 卡片 / 整页表在每个数字下面还印着补正值（`×0.94` / `×20` / `×1.0`）。
# 用户 2026-12-01：「识别的很多评论权重与视频不符」——那些值以前是**反推**出来的，
# 而画面上本来就印着，抄下来就不用猜。
WEIGHT_LABELS = (
    (("COMMENT", "コメント", "评论"), "评论权重"),
    (("MYLIST", "マイリスト", "收藏"), "收藏权重"),
    (("VIEW", "再生"), "再生权重"),
)
# `×0.94` / `x0.94` / `*20` / `X20.0%`（画面上是 `×`，OCR 常读成 x / X / *）
WEIGHT_RE = re.compile(r"[×xX*✕]\s*(\d{1,3}(?:\.\d{1,4})?)\s*%?")
# `1.32%`：卡片上「上周比」那一行，紧跟在 `×20` 之后、收藏数之前 —— 绝不能当数量
PERCENT_RE = re.compile(r"\d\s*[.．]?\s*\d*\s*%")
# 权重的合理范围：评论权重是「补正值」一般 0.5～1.0，收藏权重固定 20（2023 规则可到 30+）
WEIGHT_RANGE = {"评论权重": (0.30, 1.20), "收藏权重": (5.0, 40.0), "再生权重": (0.5, 2.0)}

_ENGINE = None
_ENGINE_TRIED = False
# rapidocr / onnxruntime 的会话不是线程安全的：两个线程同时读时实测 30 帧里 29 帧报错
# （`cannot unpack non-iterable NoneType`）。所有读取都走这把锁。
_READ_LOCK = threading.Lock()
# 连续读不出来、已经放弃的引擎名（`_note_read_failure()` 往里加，`_build_engine()` 跳过）
_SKIPPED: set = set()


def _build_engine():
    """按优先级构造引擎 → `(引擎名, 可调用对象)`；都不可用返回 `(None, None)`。

    `_SKIPPED` 里的引擎会被跳过（连续读不出来时由 `_note_read_failure()` 加进来）。
    """
    if "rapidocr" not in _SKIPPED:
        try:
            from rapidocr import RapidOCR

            engine = RapidOCR(params={"Rec.lang_type": "japan"})
            logging.info("榜单读数：用本地OCR（rapidocr日文模型）")
            return "rapidocr", engine
        except Exception as error:               # noqa: BLE001 - 没装/模型下不来就往下试
            logging.debug("rapidocr日文模型不可用：%s", error)
        try:
            from rapidocr import RapidOCR

            # 日文模型没打进包（或首次下载失败）时退回**默认中英模型**：卡片上的名次与
            # TOTAL / VIEW / COMMENT / MYLIST 都是数字，默认模型照样读得准，只是假名读不出。
            engine = RapidOCR()
            logging.info("榜单读数：用本地OCR（rapidocr默认模型，日文模型不可用）")
            return "rapidocr", engine
        except Exception as error:               # noqa: BLE001
            logging.debug("rapidocr不可用：%s", error)
    if "rapidocr_onnxruntime" not in _SKIPPED:
        try:
            from rapidocr_onnxruntime import RapidOCR as LegacyRapidOCR

            engine = LegacyRapidOCR()
            logging.info("榜单读数：用本地OCR（rapidocr_onnxruntime中英模型）")
            return "rapidocr_onnxruntime", engine
        except Exception as error:               # noqa: BLE001
            logging.debug("rapidocr_onnxruntime不可用：%s", error)
    if "pytesseract" not in _SKIPPED:
        try:
            import pytesseract  # noqa: F401

            logging.info("榜单读数：用本地OCR（pytesseract jpn）")
            return "pytesseract", None
        except Exception as error:               # noqa: BLE001
            logging.debug("pytesseract不可用：%s", error)
    return None, None


def engine():
    """引擎单例（第一次真正读数时才构造；不可用就一直返回 None，不反复重试）。"""
    global _ENGINE, _ENGINE_TRIED
    if not _ENGINE_TRIED:
        _ENGINE_TRIED = True
        name, instance = _build_engine()
        _ENGINE = (name, instance) if name else (None, None)
    return _ENGINE


def available() -> bool:
    """本地 OCR 能不能用（不能就由调用方继续用 AI）。

    这里只**探测依赖装没装**（`find_spec`），不构造引擎 —— 构造 `RapidOCR` 要加载 / 下载
    onnx 模型（几十 MB），在「一帧都不是图片」的调用里（单元测试、浏览器截图）完全没必要。
    """
    return _name_available() is not None


def _name_available():
    """按优先级返回第一个可用引擎的名字（只看装没装）。"""
    import importlib.util

    for name, module in (("rapidocr", "rapidocr"),
                         ("rapidocr_onnxruntime", "rapidocr_onnxruntime"),
                         ("pytesseract", "pytesseract")):
        try:
            if importlib.util.find_spec(module) is not None:
                return name
        except Exception as error:               # noqa: BLE001 - 坏安装就当没有
            logging.debug("%s探测失败：%s", module, error)
    return None


def reset_engine() -> None:
    """忘掉缓存的引擎（测试用）。"""
    global _ENGINE, _ENGINE_TRIED, _FAILURE_LOGGED
    _ENGINE, _ENGINE_TRIED = None, False
    _FAILURE_LOGGED = False
    _SKIPPED.clear()
    _FAILURES.clear()


def _looks_like_result(value: object) -> bool:
    """1.x 的识别结果长这样：`[[box, "文字", score], …]`（也接受空列表）。"""
    if not isinstance(value, (list, tuple)):
        return False
    if not value:
        return True
    first = value[0]
    return (isinstance(first, (list, tuple)) and len(first) > 1
            and isinstance(first[1], str))


def _texts_of(output: object) -> List[str]:
    """引擎返回值 → 文本行，**三种形态都认**（用户 2026-11-19 的 exe 里一张都读不出来的根因）：

    * `RapidOCROutput`（rapidocr 2.x / 3.x）：带 `.txts`；
    * `(result, elapse)` 元组（1.x，`result` 可能是 `[[box, text, score], …]` 也可能是 None）；
    * `None` / 别的类型：当作「这张图没有文字」。
    """
    if output is None:
        return []
    texts = getattr(output, "txts", None)
    if texts is None and isinstance(output, (tuple, list)) \
            and len(output) == 2 and not _looks_like_result(output):
        output = output[0]                       # 1.x 的 `(result, elapse)`
        if output is None:
            return []
        texts = getattr(output, "txts", None)
    if texts is None and _looks_like_result(output):
        texts = [item[1] for item in output]     # type: ignore[union-attr]
    return [str(text) for text in (texts or []) if str(text).strip()]


def read_text(image: bytes) -> List[str]:
    """一张 JPEG → OCR 文本行（按识别顺序）。引擎不可用或读不出来返回 `[]`。

    **必须串行调用**（用户 2026-12-02 的实测）：rapidocr 的 onnxruntime 会话不是线程安全的，
    两个线程同时读时 30 帧里 29 帧抛 `cannot unpack non-iterable NoneType` —— 这就是
    「很多卡片根本没读到」的真正原因。所以这里加一把模块级锁，并让上层用单线程调用。
    """
    if not image:
        return []
    name, instance = engine()
    if name is None:
        return []
    try:
        if name == "pytesseract":
            import io

            import pytesseract
            from PIL import Image

            image_file = Image.open(io.BytesIO(image))
            with _READ_LOCK:
                text = pytesseract.image_to_string(image_file, lang="jpn+eng")
            return [line.strip() for line in text.splitlines() if line.strip()]
        with _READ_LOCK:                         # 引擎不线程安全，必须串行
            lines = _texts_of(instance(image))
        _FAILURES[name] = 0
        return lines
    except Exception as error:                   # noqa: BLE001 - 单帧读失败不该拖垮整轮
        _note_read_failure(name, error)
        return []


def read_boxes(image: bytes) -> List[Tuple[Tuple[float, float, float, float], str, float]]:
    """一张图 → `[(bbox, 文字, 置信度)]`；bbox 是 `(x0, y0, x1, y1)` 的像素坐标。

    整页排名表要按「这段数字落在哪一列」判断它属于 名次 / 得点 / 再生 / 评论 / 收藏
    （用户 2026-12-05 的 #67 复盘：逐页版式扫描），`read_text()` 只给文本行、给不了位置，
    所以单独留一个带位置的入口。引擎不可用 / 读不出来返回 `[]`。
    """
    if not image:
        return []
    name, instance = engine()
    if name is None or name == "pytesseract":
        return []                       # pytesseract 没有统一 bbox，调用方退回 read_text
    try:
        with _READ_LOCK:                 # 引擎不线程安全，必须串行
            output = instance(image)
        boxes = getattr(output, "boxes", None)
        texts = getattr(output, "txts", None)
        scores = getattr(output, "scores", None)
        if boxes is None or texts is None:
            raw = output
            if isinstance(raw, (tuple, list)) and len(raw) == 2 and _looks_like_result(raw[0] or []):
                raw = raw[0]             # 1.x 的 `(result, elapse)`
            if not _looks_like_result(raw):
                return []
            result = []
            for item in raw:
                xs = [float(point[0]) for point in item[0]]
                ys = [float(point[1]) for point in item[0]]
                result.append(((min(xs), min(ys), max(xs), max(ys)), str(item[1]),
                               float(item[2]) if len(item) > 2 else 1.0))
            _FAILURES[name] = 0
            return result
        result = []
        for box, text, score in zip(boxes, texts, scores or [1.0] * len(texts)):
            xs = [float(point[0]) for point in box]
            ys = [float(point[1]) for point in box]
            result.append(((min(xs), min(ys), max(xs), max(ys)), str(text), float(score)))
        _FAILURES[name] = 0
        return result
    except Exception as error:                   # noqa: BLE001 - 单帧读失败不该拖垮整轮
        _note_read_failure(name, error)
        return []


def _number(value: str) -> Optional[int]:
    digits = re.sub(r"[^\d]", "", str(value or ""))
    return int(digits) if digits else None


# 第一次读图失败要留一条 WARNING + traceback（用户 2026-11-18：日志里 OCR 静默返回 0 行，
# 查不出原因；2026-11-19 又是这样，只有 traceback 才能指到具体是哪一行）
_FAILURE_LOGGED = False
# 每个引擎连续失败几次 → 换下一个（打包后的 exe 里 rapidocr 整批读不出来时）
ENGINE_FAIL_LIMIT = 20
_FAILURES: Dict[str, int] = {}


def _note_read_failure(name: str, error: Exception) -> None:
    """记一次失败；第一次写 WARNING（带 traceback），连败太多就把这个引擎换掉。"""
    global _ENGINE, _ENGINE_TRIED, _FAILURE_LOGGED
    count = _FAILURES.get(name, 0) + 1
    _FAILURES[name] = count
    if not _FAILURE_LOGGED:
        _FAILURE_LOGGED = True
        logging.warning("本地OCR读这张图失败（后续同类错误只记DEBUG）：%s", error,
                        exc_info=True)
    else:
        logging.debug("本地OCR读这张图失败：%s", error)
    if count >= ENGINE_FAIL_LIMIT and name not in _SKIPPED:
        _SKIPPED.add(name)
        logging.warning("本地OCR：%s连续失败%d次，换下一个引擎", name, count)
        _ENGINE, _ENGINE_TRIED = None, False


def parse_card(lines: Sequence[str]) -> Dict[str, str]:
    """OCR 文本行 → `{本周, 得点, 再生, 评论, 收藏, 上周}`（读不到的键不出现）。"""
    texts = [str(line or "").strip() for line in lines or []]
    joined = " ".join(texts)
    upper = joined.upper()
    card: Dict[str, str] = {}
    for index, line in enumerate(texts):
        rank = _rank_of(line)
        if rank is not None:
            card["本周"] = str(rank)
            break
    if "本周" not in card:
        match = RANK_WORD_RE.search(joined)
        if match and _number(match.group(1)) is not None:
            card["本周"] = match.group(1)
    for labels, name in NUMBER_LABELS:
        value = _labelled_number(texts, upper, labels)
        if value is not None:
            card[name] = str(value)
    # 标签本身也会被 OCR 读花（实测 `VIEW` 常读成 `VIEH` / `UIEH`、`MYLIST` 读成 `MVLIST`），
    # 所以标签认不全时按卡片版式兜底：`TOTAL` 之后依次是 得点 / 再生 / 评论 / 收藏。
    for name, value in zip(("得点", "再生", "评论", "收藏"), _number_sequence(texts)):
        card.setdefault(name, str(value))
    last = _last_week(upper, joined)
    if last:
        card["上周"] = last
    card.update(parse_weights(texts))
    return card


def parse_weights(lines: Sequence[str]) -> Dict[str, str]:
    """卡片 / 整页表上印着的补正值 → `{评论权重, 收藏权重, 再生权重}`。

    版式是「标签一行 + `×0.94` 一行」，OCR 也常把两行并成 `COMMENT ×0.94`。
    只认落在 `WEIGHT_RANGE` 里的值：读花的 `×20/4.26%` 这种混合串取第一个数即可。
    """
    texts = [str(line or "").strip() for line in lines or []]
    found: Dict[str, str] = {}
    for index, line in enumerate(texts):
        upper = line.upper()
        for labels, name in WEIGHT_LABELS:
            if name in found:
                continue
            label = next((word for word in labels if _label_in(upper, word)), "")
            if not label:
                continue
            tail = upper.split(label.upper(), 1)[1] if label.upper() in upper else ""
            window = [tail] + texts[index + 1:index + 3]
            value = _weight_in(window, name)
            if value is not None:
                found[name] = value
    return found


def _weight_in(candidates: Sequence[str], name: str) -> Optional[str]:
    """从几行里挑出第一个合理权重（`×0.94` → `0.94`）。"""
    low, high = WEIGHT_RANGE.get(name, (0.0, 1e9))
    for text in candidates:
        for match in WEIGHT_RE.finditer(str(text or "")):
            try:
                value = float(match.group(1))
            except ValueError:
                continue
            if low <= value <= high:
                return f"{value:.2f}".rstrip("0").rstrip(".") if value % 1 else f"{value:.0f}"
    return None



def _number_sequence(lines: Sequence[str]) -> List[int]:
    """`TOTAL`（或 `得点`）之后那串纯数字行，按出现顺序 —— 卡片版式固定，用来兜底。"""
    start = None
    for index, line in enumerate(lines or []):
        text = str(line or "").upper()
        if any(label.upper() in text for label in ("TOTAL", "得点", "合計")):
            start = index
            break
    if start is None:
        return []
    numbers: List[int] = []
    for line in lines[start:]:
        text = str(line or "").strip()
        if not re.fullmatch(r"[\d][\d,，]*", text):
            continue
        value = _number(text)
        if value is not None:
            numbers.append(value)
    return numbers[:4]


def _rank_of(line: str) -> Optional[int]:
    """这一行是不是「纯名次」（`149` / `149 位` / `149 LAST WEEK new!!`）。"""
    text = str(line or "")
    if not text or any(word in text.upper() for word in
                       ("TOTAL", "VIEW", "COMMENT", "MYLIST", "得点", "再生", "コメント",
                        "マイリスト", "LAST WEEK")):
        return None
    match = DIGITS_ONLY_RE.match(text)
    if match:
        value = _number(match.group(1))
        return value if value is not None and 1 <= value <= MAX_RANK else None
    match = LEADING_RANK_RE.match(text)
    if match:
        value = _number(match.group(1))
        return value if value is not None and 1 <= value <= MAX_RANK else None
    return None


def _plain_number(text: str) -> Optional[int]:
    """纯数字行 → 数值；补正值行（`×0.95`）与百分比行（`1.32%`）不算数量。

    用户 2026-12-02（#63 实测）：卡片上 `MVLIST` 下面依次是 `×20`、`1.32%`、`14`。
    以前只挡了 `×`，「1.32%」被 `_number()` 压成 `132` 当成收藏数 ——
    #63 的收藏整列错（14→132、41→63、2→186）就是这么来的。
    """
    raw = str(text or "")
    if WEIGHT_RE.search(raw):
        return None
    if PERCENT_RE.search(raw):
        return None
    if re.fullmatch(r"[\d,，]*[.．][\d,，]+", raw.strip()):
        return None                            # 纯小数：那是比值 / 权重，不是数量
    return _number(raw)


def _label_in(line: str, label: str) -> bool:
    """这一行是不是这个标签（容忍 OCR 读花：`MYLIST` 常被读成 `MVLIST` / `MYUST`）。"""
    text = str(line or "").upper()
    key = label.upper()
    if key in text:
        return True
    compact = re.sub(r"[^A-Z]", "", text)
    head = re.sub(r"[^A-Z]", "", key)
    if not compact or not head:
        return False
    if len(head) >= 3 and head[:4] in compact:
        return True
    # 只差一两个字母的（`MVLIST` vs `MYLIST`）也算
    return difflib.SequenceMatcher(None, head, compact[:len(head) + 2]).ratio() >= 0.7


def _labelled_number(lines: Sequence[str], upper: str, labels: Sequence[str]) -> Optional[int]:
    """`TOTAL 164` / `得点 164` / 分两行的 `TOTAL` + `164` 都要认。

    卡片上「标签 → 数字 → 补正值」是三行（`COMMENT` / `26` / `×0.95`），所以往后看数字时
    必须跳过补正值行 —— 否则 `COMMENT` 会把 `×0.95` 当成评论数（实测读成 95）。
    """
    for label in labels:
        key = label.upper()
        pattern = re.escape(key) + r"\s*[:：]?\s*([\d][\d,，]*)"
        match = re.search(pattern, upper)
        if match:
            return _number(match.group(1))
        for index, line in enumerate(lines):
            if not _label_in(line, label):
                continue
            rest = str(line).upper().split(key, 1)[1] if key in str(line).upper() else ""
            value = _plain_number(rest)
            if value is not None:
                return value
            for offset in range(index + 1, min(index + 4, len(lines))):
                candidate = lines[offset]
                if _plain_number(candidate) is None:
                    continue                         # 补正值行 / 文字行，继续往后看
                if len(str(candidate).strip()) > 8:
                    break
                return _plain_number(candidate)
    return None


def _last_week(upper: str, joined: str) -> str:
    """`LAST WEEK 22` → `22`；`LAST WEEK new!!` 或读不到 → 空串（＝新曲）。"""
    for label in LAST_LABELS:
        key = label.upper()
        position = upper.find(key)
        if position < 0:
            continue
        tail = upper[position + len(key):position + len(key) + 16]
        if any(word.upper() in tail for word in NEW_WORDS):
            return ""
        match = re.search(r"(\d{1,4})", tail)
        if match:
            value = _number(match.group(1))
            return str(value) if value is not None and value <= MAX_RANK else ""
    return ""


def is_usable(card: Dict[str, str]) -> bool:
    """够不够收成一行：**只要有名次就收**。

    用户 2026-12-02：`#63` 主榜第 11 名整行没数字，查出来是这一帧把「收藏」读成了 1600
    （`收藏 > 得点`），旧版据此把**整张卡丢掉**。而真相是单帧 OCR 一定会漏格 / 读花
    （实测同一张卡另外几帧就完全正确）—— 坏格子应该交给「多帧投票」和「整页表」去补，
    不该连累整行消失。
    """
    return bool(str(card.get("本周") or "").strip())


def is_complete(card: Dict[str, str]) -> bool:
    """这张卡读全了没有：名次 + 至少两个数字（得点/再生 其中之一必须有）。"""
    if not card.get("本周"):
        return False
    numbers = [card.get(name) for name in ("得点", "再生", "评论", "收藏") if card.get(name)]
    if len(numbers) < 2 or not (card.get("得点") or card.get("再生")):
        return False
    total = _number(card.get("得点") or "")
    if total is not None:
        for name in ("再生", "评论", "收藏"):
            value = _number(card.get(name) or "")
            if value is not None and value > total:
                return False
    return True


CARD_FIELD_ORDER = ("得点", "再生", "评论", "收藏", "上周", "评论权重")


def vote_cards(cards: Sequence[Dict[str, str]]) -> Dict[str, str]:
    """同一张卡的多帧读数 → 逐格多数投票。

    用户 2026-12-02 的实测（`sm9501157.mp4` 的 #20）：同一张卡连抽 5 帧，三帧缺「得点」、
    一帧把「收藏」读成 753、一帧只读到一半 —— **单帧永远会漏格或读花**，逐格取多数之后
    拼出来的是 `1049/406/25/31/0.94`，与站上一字不差。

    规则：每格取出现次数最多的值；票数相同就取「先出现的」（帧按时间排好）。
    名次同样投票（读花成 2 的那几帧会被正确的 20 盖掉）。
    """
    usable = [card for card in cards or [] if isinstance(card, dict)]
    if not usable:
        return {}
    if len(usable) == 1:
        return dict(usable[0])
    merged: Dict[str, str] = {}
    for name in ("本周",) + CARD_FIELD_ORDER:
        counts: Dict[str, int] = {}
        first: Dict[str, int] = {}
        for index, card in enumerate(usable):
            value = str(card.get(name) or "").strip()
            if not value:
                continue
            counts[value] = counts.get(value, 0) + 1
            first.setdefault(value, index)
        if not counts:
            continue
        best = max(counts, key=lambda value: (counts[value], -first[value]))
        merged[name] = best
    return merged


NUMERIC_FIELDS = ("得点", "再生", "评论", "收藏")


def solve_numbers(card: Dict[str, str], candidates: Optional[Dict[str, List[str]]] = None
                  ) -> Dict[str, str]:
    """用计分等式在候选值里挑出一组自洽的数字 → 修好（或原样返回）的卡片。

    `得点 = 再生 + 评论×评论权重 + 收藏×20`（2008 规则）。

    用户 2026-12-02：单帧读花（`收藏=753`）时，如果其它格子都在，等式能把错值挑出来；
    如果投票后仍有格子缺，就在该格的候选值里枚举，取唯一满足等式的那一组。
    `candidates` 形如 `{"收藏": ["31", "753"]}`（来自多帧的不同读数）。
    """
    def number(value: object) -> Optional[float]:
        text = re.sub(r"[^\d.\-]", "", str(value or ""))
        if not text or text in ("-", "."):
            return None
        try:
            return float(text)
        except ValueError:
            return None

    weight = number(card.get("评论权重"))
    weight = 1.0 if weight is None else weight
    pool: Dict[str, List[str]] = {}
    for name in NUMERIC_FIELDS:
        values = [str(value).strip() for value in (candidates or {}).get(name) or []
                  if str(value).strip()]
        current = str(card.get(name) or "").strip()
        if current and current not in values:
            values.insert(0, current)
        if values:
            pool[name] = list(dict.fromkeys(values))
    if not pool:
        return dict(card)
    if any(name not in pool for name in ("得点", "再生")):
        return dict(card)

    best: Optional[Tuple[float, Dict[str, str]]] = None
    for score_text in pool["得点"]:
        score = number(score_text)
        if score is None:
            continue
        for view_text in pool["再生"]:
            view = number(view_text)
            if view is None:
                continue
            for comment_text in pool.get("评论") or [""]:
                comment = number(comment_text) or 0.0
                for mylist_text in pool.get("收藏") or [""]:
                    mylist = number(mylist_text) or 0.0
                    expected = view + comment * weight + mylist * 20
                    gap = abs(score - expected)
                    if gap > 1.2 + 0.0055 * comment:
                        continue
                    picked = {"得点": score_text, "再生": view_text}
                    if comment_text:
                        picked["评论"] = comment_text
                    if mylist_text:
                        picked["收藏"] = mylist_text
                    if best is None or gap < best[0]:
                        best = (gap, picked)
    if best is None:
        return dict(card)
    fixed = dict(card)
    fixed.update(best[1])
    return fixed



def read_card(image: bytes) -> Dict[str, str]:
    """一张 JPEG → `parse_card(read_text(...))`。"""
    return parse_card(read_text(image))


def numbers_crop(image: bytes, scale: int = 3, box=(0.55, 0.20, 1.0, 0.85)) -> bytes:
    """把一屏右侧那一竖列（名次卡片 / 整页表的数字区）裁出来并放大 → JPEG。

    用户 2026-12-01：「不要再一次次让我重修」—— 整屏缩到 1280 宽之后，`×0.94` 这种小字
    基本读不出来；重读时只裁数字区、放大 3 倍，本地 OCR 与 AI 都能看清。
    裁不出来（Pillow 没装 / 图片坏了）就原样返回，调用方照旧整屏读。
    """
    try:
        import io

        from PIL import Image
    except Exception:                            # noqa: BLE001 - 没装 Pillow 就整屏读
        return image
    try:
        opened = Image.open(io.BytesIO(image)).convert("RGB")
    except Exception:                            # noqa: BLE001 - 不是图片
        return image
    width, height = opened.size
    left, top, right, bottom = box
    crop = opened.crop((int(width * left), int(height * top),
                        int(width * right), int(height * bottom)))
    crop = crop.resize((crop.width * scale, crop.height * scale))
    buffer = io.BytesIO()
    crop.save(buffer, format="JPEG", quality=92)
    return buffer.getvalue()


def read_card_lines(image: bytes) -> Tuple[Dict[str, str], List[str]]:
    """一张 JPEG → `(卡片数据, OCR 文本行)`（文本行用来跟播放列表标题配对）。"""
    lines = read_text(image)
    return parse_card(lines), lines


__all__ = ["available", "engine", "reset_engine", "read_text", "read_card", "read_card_lines",
           "parse_card", "parse_weights", "numbers_crop", "is_complete", "is_usable", "MAX_RANK",
           "WEIGHT_RANGE", "vote_cards", "solve_numbers"]

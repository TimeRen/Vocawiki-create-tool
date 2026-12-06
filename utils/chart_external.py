"""站外资料补全：画面里根本没有的数字，用外部资料补一次。

用户 2026-12-06 的 #68：第 1 名《Still Alive In Love》在视频里只有「今週の1位」的
口头発表页，没有 TOTAL / VIEW / COMMENT / MYLIST 的卡片；整页表也只从第 21 名开始。
也就是说这一行的 再生 / 评论 / 收藏 在视频里**不存在**，任何 OCR 都读不出来。

所以这里提供一条「补录」通道，而不是让工具去编数字：把外部资料写成一个小 JSON 放在
榜单缓存目录（`chart_cache.folder()`，即 `output/.chart_cache/`）里，

    external-utau-68.json
    {
      "source": "萌娘百科《周刊VOCAL Character & UTAU排行榜/冠军曲》",
      "rows": [
        {"id": "sm9774361", "得点": 5688},
        {"曲名": "Still Alive In Love", "评论权重": 0.97}
      ]
    }

`load()` 读它，`apply()` 只把**本来空着**的字段填进去（画面已经读到的数字谁也不许盖），
并在行备注里写「数字按外部资料补（来源），请核对」，页面「杂谈」里也会列出来。

文件名可以是 `external-<spec>-<index>.json`（只对这一期生效），也可以放
`external.json`（对所有期生效，按期数/编号匹配）。两个都读，按期生效的优先。
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

# 只有这些字段允许从外部资料补（名次/曲名/时间不出外补：它们是视频结构的一部分）
FILLABLE = ("得点", "再生", "评论", "收藏", "评论权重", "上周")

# 中文列名 → ChartRow 的属性名（页面渲染读的是属性，不是中文键）
FIELD_ATTRS = {
    "得点": "score",
    "再生": "view",
    "评论": "comment",
    "收藏": "mylist",
    "评论权重": "weight",
    "上周": "last",
}

NOTE_FLAG = "按外部资料补"


def _norm(text: Any) -> str:
    """曲名归一化：全半角/大小写/空白都不算差异。"""
    value = unicodedata.normalize("NFKC", str(text or "")).lower()
    return re.sub(r"[\s\u3000]+", "", value)


def _id_key(value: Any) -> str:
    """sm9774361 / s m 9774361 / 9774361 都算同一个编号。"""
    return re.sub(r"[^0-9]", "", str(value or ""))


def _file_candidates(spec: Any, index: int, folder: Optional[Path]) -> List[Path]:
    if folder is None:
        try:
            from utils import chart_cache
            folder = chart_cache.folder()
        except Exception:                       # noqa: BLE001 - 移动端/测试没有缓存目录
            return []
    base = Path(folder)
    key = str(getattr(spec, "key", spec) or "utau").strip() or "utau"
    return [base / f"external-{key}-{index}.json", base / "external.json"]


def _read_json(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except Exception as e:                      # noqa: BLE001 - 用户手写的文件别把整轮打挂
        logging.warning("外部资料读不了（%s）：%s", path.name, e)
        return None
    if not isinstance(data, dict):
        logging.warning("外部资料格式不对（%s）：顶层应该是对象", path.name)
        return None
    return data


def load(spec: Any, index: int, folder: Optional[Path] = None) -> Dict[str, Any]:
    """读这一期的外部资料。返回 `{"source": str, "rows": [entry, ...]}`（没有就是空表）。"""
    merged: Dict[str, Any] = {"source": "", "rows": []}
    for path in _file_candidates(spec, index, folder):
        data = _read_json(path)
        if not data:
            continue
        rows = data.get("rows") or data.get("作品") or []
        if isinstance(rows, dict):              # 允许 {"sm9774361": {...}} 的写法
            rows = [dict(value or {}, id=key) for key, value in rows.items()]
        if not isinstance(rows, list):
            continue
        merged["rows"].extend(item for item in rows if isinstance(item, dict))
        if data.get("source") and not merged["source"]:
            merged["source"] = str(data.get("source"))
    return merged


def _entry_keys(entry: Mapping[str, Any]) -> tuple:
    identifiers = (entry.get("id"), entry.get("ID"), entry.get("前缀"))
    title = entry.get("曲名") or entry.get("标题") or entry.get("title")
    return (_id_key(identifiers[0]) if identifiers[0] else "",
            _norm(title) if title else "")


def apply(rows: Iterable[Any], data: Optional[Mapping[str, Any]]) -> int:
    """把外部资料里「行本来空着」的字段填进行里，返回补了几处。

    匹配顺序：画面编号（sm/nm 号）→ 曲名（归一化后完全相等）。同一个字段已经读到
    数字就不覆盖（画面读数优先），所以这个函数可以每次跑都调用，是幂等的。
    """
    entries = list((data or {}).get("rows") or [])
    if not entries or not rows:
        return 0
    source = str((data or {}).get("source") or "外部资料").strip()
    by_id: Dict[str, Mapping[str, Any]] = {}
    by_title: Dict[str, Mapping[str, Any]] = {}
    for entry in entries:
        ident, title = _entry_keys(entry)
        if ident:
            by_id.setdefault(ident, entry)
        if title:
            by_title.setdefault(title, entry)
    filled = 0
    for row in rows:
        ident = _id_key(getattr(row, "video_id", "") or "")
        title = _norm(getattr(row, "title", "") or "")
        entry = by_id.get(ident) if ident else None
        if entry is None and title:
            entry = by_title.get(title)
        if entry is None:
            continue
        changed = 0
        for field in FILLABLE:
            if field not in entry:
                continue
            value = str(entry.get(field) or "").strip()
            if not value:
                continue
            attr = FIELD_ATTRS.get(field, field)
            if str(getattr(row, attr, "") or "").strip():
                continue                        # 画面/整页表已经读到，不覆盖
            try:
                setattr(row, attr, value)
            except Exception:                   # noqa: BLE001 - 字段不存在就跳过
                continue
            changed += 1
        if not changed:
            continue
        filled += changed
        note = str(getattr(row, "note", "") or "")
        if str(entry.get("得点") or "").strip():
            # 得点已经补上了，之前「画面里没读到」的警告就不再成立
            note = note.replace("画面里没读到这张卡的数字，请对照正片补；", "")
            note = note.replace("画面里没读到这张卡的数字，请对照正片补", "")
        if NOTE_FLAG not in note:
            extra = f"数字{NOTE_FLAG}（{source}），请核对"
            note = note.strip("； ")
            setattr(row, "note", f"{note}；{extra}" if note else extra)
        logging.info("外部资料：第%s名《%s》补了%d处数字（%s）", getattr(row, "rank", "？"),
                     getattr(row, "title", ""), changed, source)
    return filled


def save(spec: Any, index: int, rows: Iterable[Mapping[str, Any]], source: str = "",
         folder: Optional[Path] = None) -> Optional[Path]:
    """把一份外部资料写到这一期的文件名里（给「手填后重跑」用，也可当作模板）。"""
    if folder is None:
        try:
            from utils import chart_cache
            folder = chart_cache.folder()
        except Exception:                       # noqa: BLE001
            return None
    path = Path(folder) / f"external-{str(getattr(spec, 'key', spec) or 'utau')}-{index}.json"
    payload = {"source": source or "外部资料", "rows": list(rows)}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:                      # noqa: BLE001
        logging.warning("外部资料写不进去（%s）：%s", path, e)
        return None
    return path


__all__ = ["FILLABLE", "FIELD_ATTRS", "load", "apply", "save"]

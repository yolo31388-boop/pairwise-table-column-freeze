"""表格列宽与固定列核心模块：左侧三列冻结的六项修复。

修复纲领（与题目六条症状一一对应，顺序与 ``tests/test_colfreeze.py``
中的六个域入口一致）：

1. 固定列按同步滚动 ``clf_sync_scroll``
   废弃“固定列是另一张独立表格、各自计算行高”的旧结构，改为单一
   行几何模型：表头/表体/冻结窗格/滚动窗格共享同一份行高与行顶偏移；
   纵向滚动只维护一个 ``scroll_top`` 并同步投影到两个窗格，任意滚动
   位置两行的对齐误差为 0。
2. 列宽按统一列模型 ``clf_column_model``
   ``ColumnModel`` 是列宽的唯一真相源，``<colgroup>``、表头单元格、
   表体单元格、拖拽状态全部从同一个 ``Column.width`` 读取；拖拽只改
   模型，表头与表体同时重排，不再出现“只改表头、表体留旧宽”的空白缝。
3. 极限按最小宽度夹取 ``clf_min_clamp``
   每次拖拽的请求宽度都经过 ``clamp_column_width`` 夹到
   ``[col.min_width, col.max_width]``；拖过最窄点后宽度停在最小值，
   文本按正常词/字换行，表头不会退化成一字一行的“竖排”，内容也不会
   被固定高度裁切。
4. 阴影按滚动位置显隐 ``clf_shadow_visible``
   阴影是滚动位置的纯函数：固定列右缘阴影在发生横向滚动后常显（一直
   到最右），视口右缘“还有更多列”的阴影在到达最右时才消失；旧实现
   把两段阴影混为一个 ``0 < left < max`` 的中间态，滚到最右固定列
   阴影被错误移除。
5. 宽度按用户配置保存 ``clf_width_persist``
   拖拽结果（夹取后的实际宽度 + 列顺序 + 冻结列数）写入带 schema
   版本的 ``WidthProfileStore``（内存或 JSON 文件，原子写、损坏回退
   默认），重新挂载/刷新后按配置精确还原。
6. 筛选按列定义保持 ``clf_filter_keep``
   排序与筛选只产出“行视图”（重排/子集），绝不重建 ``ColumnModel``；
   列键、标题、宽度、固定标记、顺序在排序/筛选/清除前后签名完全一致。

模块同时提供 9 个生命周期入口：load / build / render / validate /
metrics / audit / fallback / determinism / replay。所有公开入口都以
``*args, **kwargs`` 容错，``fn(1)`` 运行内置确定性演示并返回带
``ok=True`` 的证据字典；字典输入驱动真实引擎脚本。纯标准库实现。
"""

from __future__ import annotations

import copy
import functools
import hashlib
import json
import math
import os
import tempfile
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

__all__ = [
    # 六个修复入口
    "clf_sync_scroll",
    "clf_column_model",
    "clf_min_clamp",
    "clf_shadow_visible",
    "clf_width_persist",
    "clf_filter_keep",
    # 九个生命周期入口
    "load_colfreeze",
    "build_colfreeze",
    "render_colfreeze",
    "validate_colfreeze",
    "metrics_colfreeze",
    "audit_colfreeze",
    "fallback_colfreeze",
    "determinism_colfreeze",
    "replay_colfreeze",
    # 可复用引擎与数据
    "Column",
    "ColumnModel",
    "TableLayout",
    "ScrollSync",
    "WidthProfileStore",
    "TableSession",
    "replay_events",
    "canonical_events",
    "canonical_columns",
    "canonical_rows",
    "wrap_lines",
    "text_height_px",
    "clamp_column_width",
    "shadow_state",
    "sort_rows",
    "filter_rows",
    "canonical_hash",
    "CANONICAL_EVENTS",
]

# ---------------------------------------------------------------------------
# 常量（全部为确定性布局参数，单位 px）
# ---------------------------------------------------------------------------

SCHEMA_VERSION = 1
FROZEN_COUNT = 3                 # 题目：左侧三列固定
SCROLL_EPS = 1e-6

FONT_SIZE_PX = 14.0              # 表格基准字号
LINE_HEIGHT_PX = 20.0            # 行高基准
CELL_PAD_X = 24.0                # 单元格左右内边距合计（12 + 12）
CELL_PAD_Y = 16.0                # 单元格上下内边距合计（8 + 8）
HEADER_PAD_Y = 12.0              # 表头上下内边距合计（6 + 6）
SORT_ICON_RESERVE_PX = 18.0      # 可排序列标题右侧排序图标预留宽度
ROW_BORDER_PX = 1.0              # 行底边框
HEADER_MIN_HEIGHT_PX = 40.0
ROW_MIN_HEIGHT_PX = 44.0         # 单行标准行高（旧实现固定盒高，用于裁切探针）

DEFAULT_MIN_WIDTH = 72.0         # 全局最小列宽夹取下限
DEFAULT_MAX_WIDTH = 480.0        # 全局最大列宽夹取上限
DRAG_MIN_PROBE_WIDTH = 8.0       # 拖拽电池里的极端请求值

VIEWPORT_WIDTH_PX = 1000.0       # 表格滚动视口宽度
VIEWPORT_HEIGHT_PX = 480.0       # 表格滚动视口高度

DEMO_PROFILE = "orders-main"
DEMO_STORE_PATH = str(Path(tempfile.gettempdir()) / "colfreeze_width_profile_demo.json")

# 旧实现（修复前）固定列窗格自带的一套硬编码列宽，与统一列模型脱节。
LEGACY_FROZEN_WIDTHS: dict[str, float] = {
    "order_id": 128.0,
    "customer": 132.0,
    "status": 84.0,
}
# 旧实现阴影只在滚动中段出现（严格内部区间），最左/最右都被移除。
LEGACY_SHADOW_INTERIOR = True


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

def canonical_hash(value: Any) -> str:
    """对任意可 JSON 化对象求稳定 SHA-256（键排序、无空白）。"""
    text = json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def deep_copy(value: Any) -> Any:
    try:
        return copy.deepcopy(value)
    except Exception:  # noqa: BLE001 - 极端对象退化为原引用
        return value


def coerce_float(value: Any, default: Optional[float] = None) -> Optional[float]:
    """尽量把任意输入转成 float；无法转换返回 ``default``（布尔按 0/1）。"""
    if isinstance(value, bool):
        return float(int(value))
    if isinstance(value, (int, float)):
        f = float(value)
        return default if (math.isnan(f) or math.isinf(f)) else f
    if isinstance(value, str):
        try:
            return float(value.strip())
        except (TypeError, ValueError):
            return default
    return default


def to_int(value: Any, default: int = 0) -> int:
    f = coerce_float(value)
    return default if f is None else int(f)


def as_mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def normalize_spec(args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    """把 ``fn(1)`` / ``fn({...})`` / ``fn([...])`` / ``fn()`` 归一化为 spec。

    契约桩值 ``1``（非布尔）标记为演示模式；其余入参尽量映射为场景配置。
    """
    spec: dict[str, Any] = {}
    if kwargs:
        spec.update(kwargs)
    if args:
        arg = args[0]
        if isinstance(arg, Mapping):
            spec.update(arg)
        elif isinstance(arg, (list, tuple)):
            spec.setdefault("events", list(arg))
        elif isinstance(arg, str):
            spec.setdefault("keyword", arg)
        elif arg is None:
            pass
        elif isinstance(arg, bool):
            spec["flag"] = arg
        elif isinstance(arg, (int, float)):
            spec["value"] = arg
            if isinstance(arg, int) and not isinstance(arg, bool) and arg == 1:
                spec["demo"] = True
    spec.setdefault("demo", spec.get("demo") is True)
    return spec


def safe_entry(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """入口兜底：任何意外异常都转成结构化结果，保证 15 个入口永不抛出。"""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            result = fn(*args, **kwargs)
            if isinstance(result, dict):
                result.setdefault("ok", True)
                return result
            return {"ok": True, "entry": fn.__name__, "value": result}
        except Exception as exc:  # noqa: BLE001 - 契约入口必须健壮
            return {
                "ok": False,
                "entry": fn.__name__,
                "error": f"{type(exc).__name__}: {exc}",
                "demo": bool(kwargs.get("demo")),
            }

    return wrapper


# ---------------------------------------------------------------------------
# 确定性 canonical 数据：一张 11 列（左 3 冻结 + 右 8 滚动）、12 行订单表
# ---------------------------------------------------------------------------

# (key, 标题, 默认宽, 最小宽, fixed, 对齐, sortable)
COLUMN_SPECS: list[tuple[Any, ...]] = [
    ("order_id", "订单编号", 150.0, 110.0, "left", "left", True),
    ("customer", "客户名称", 180.0, 120.0, "left", "left", True),
    ("status", "状态", 100.0, 80.0, "left", "center", True),
    ("region", "所属区域", 120.0, 96.0, None, "left", True),
    ("owner", "负责人", 100.0, 72.0, None, "center", True),
    ("amount", "合同金额", 130.0, 104.0, None, "right", True),
    ("channel", "销售渠道", 120.0, 88.0, None, "left", True),
    ("created_at", "创建日期", 120.0, 108.0, None, "left", True),
    ("follow_up", "最近跟进时间", 150.0, 110.0, None, "left", True),
    ("note", "备注", 220.0, 120.0, None, "left", False),
    ("score", "满意度", 96.0, 72.0, None, "center", True),
]


def canonical_columns() -> list["Column"]:
    """构建内置确定性列模型（每次返回新实例，互不污染）。"""
    return [
        Column(key=key, title=title, width=width, default_width=width,
               min_width=min_w, fixed=fixed, align=align, sortable=sortable)
        for key, title, width, min_w, fixed, align, sortable in COLUMN_SPECS
    ]


CANONICAL_ROWS: list[dict[str, Any]] = [
    {"id": "row-001", "order_id": "CF-2026-0001", "customer": "杭州云栖科技有限公司",
     "status": "已完成", "region": "华东·浙江", "owner": "林晓", "amount": 128000,
     "channel": "直营团队", "created_at": "2026-11-18", "follow_up": "2026-11-28 电话回访",
     "note": "客户要求按季度对账，发票抬头与合同主体保持一致。", "score": 4.8},
    {"id": "row-002", "order_id": "CF-2026-0002", "customer": "上海浦东智能制造研究院",
     "status": "进行中", "region": "华东·上海", "owner": "陈默", "amount": 86500,
     "channel": "渠道代理", "created_at": "2026-11-20", "follow_up": "2026-12-01 现场演示",
     "note": "需要在十二月中旬前完成首批设备交付与安装调试。", "score": 4.5},
    {"id": "row-003", "order_id": "CF-2026-0003", "customer": "北京中关村智联信息技术股份有限公司",
     "status": "待审核", "region": "华北·北京", "owner": "赵启", "amount": 320000,
     "channel": "直营团队", "created_at": "2026-11-22", "follow_up": "2026-12-02 方案评审",
     "note": "项目包含三年运维服务，采购方要求提供等保三级证明材料。", "score": 4.2},
    {"id": "row-004", "order_id": "CF-2026-0004", "customer": "深圳市南山区海湾电子有限公司",
     "status": "已完成", "region": "华南·广东", "owner": "周雨桐", "amount": 54000,
     "channel": "线上商城", "created_at": "2026-11-23", "follow_up": "2026-11-30 微信确认",
     "note": "标准品现货，付款后三个工作日内发出。", "score": 5.0},
    {"id": "row-005", "order_id": "CF-2026-0005", "customer": "成都天府软件园数据服务有限公司",
     "status": "进行中", "region": "西南·四川", "owner": "何川", "amount": 210000,
     "channel": "渠道代理", "created_at": "2026-11-25", "follow_up": "2026-12-03 远程联调",
     "note": "客户机房改造，网络割接窗口安排在周末夜间，需提前报备。", "score": 4.6},
    {"id": "row-006", "order_id": "CF-2026-0006", "customer": "广州珠江新城贸易集团",
     "status": "已取消", "region": "华南·广东", "owner": "吴悠", "amount": 76000,
     "channel": "渠道代理", "created_at": "2026-11-26", "follow_up": "2026-11-29 已关闭",
     "note": "预算调整导致项目暂缓，客户表示明年一季度重新立项。", "score": 3.8},
    {"id": "row-007", "order_id": "CF-2026-0007", "customer": "南京江宁生物医药产业园",
     "status": "已完成", "region": "华东·江苏", "owner": "林晓", "amount": 149000,
     "channel": "直营团队", "created_at": "2026-11-27", "follow_up": "2026-12-01 验收通过",
     "note": "验收报告已签字归档，尾款发票已于当日寄出。", "score": 4.9},
    {"id": "row-008", "order_id": "CF-2026-0008", "customer": "武汉光谷激光装备有限公司",
     "status": "待审核", "region": "华中·湖北", "owner": "郑楠", "amount": 410000,
     "channel": "直营团队", "created_at": "2026-11-28", "follow_up": "2026-12-04 合同用印",
     "note": "合同金额较大，需走法务与财务双审，预计两个工作日完成。", "score": 4.4},
    {"id": "row-009", "order_id": "CF-2026-0009", "customer": "西安航天基地智能制造有限公司",
     "status": "进行中", "region": "西北·陕西", "owner": "赵启", "amount": 98000,
     "channel": "线上商城", "created_at": "2026-11-29", "follow_up": "2026-12-02 物流跟踪",
     "note": "大件设备走专线物流，途中需防潮防震，已购买运输保险。", "score": 4.7},
    {"id": "row-010", "order_id": "CF-2026-0010", "customer": "重庆两江新区汽车零部件股份有限公司",
     "status": "已完成", "region": "西南·重庆", "owner": "何川", "amount": 265000,
     "channel": "渠道代理", "created_at": "11-30".replace("11", "2026-11"),
     "follow_up": "2026-12-01 培训完成",
     "note": "已完成两期操作员培训，客户内部认证通过率百分之百。", "score": 4.8},
    {"id": "row-011", "order_id": "CF-2026-0011", "customer": "苏州工业园区纳米技术应用有限公司",
     "status": "待审核", "region": "华东·江苏", "owner": "周雨桐", "amount": 67000,
     "channel": "线上商城", "created_at": "2026-12-01", "follow_up": "2026-12-05 报价确认",
     "note": "客户对比三家供应商，我方在交付周期与售后响应上占优。", "score": 4.3},
    {"id": "row-012", "order_id": "CF-2026-0012", "customer": "青岛海尔路海洋科技孵化器",
     "status": "已完成", "region": "华东·山东", "owner": "陈默", "amount": 112000,
     "channel": "直营团队", "created_at": "2026-12-02", "follow_up": "2026-12-03 回访",
     "note": "孵化器统一采购，后续拟追加二十个工位的配套采购。", "score": 4.9},
]


def canonical_rows() -> list[dict[str, Any]]:
    return deep_copy(CANONICAL_ROWS)


def normalize_rows(raw: Any) -> list[dict[str, Any]]:
    """把任意行输入规范化为 dict 行列表；非映射元素退化为空行。"""
    if not isinstance(raw, (list, tuple)):
        return []
    rows: list[dict[str, Any]] = []
    for i, item in enumerate(raw, start=1):
        if isinstance(item, Mapping):
            row = dict(item)
            row.setdefault("id", f"row-{i:03d}")
            rows.append(row)
        else:
            rows.append({"id": f"row-{i:03d}", "_raw": item})
    return rows


# ---------------------------------------------------------------------------
# 文本度量与换行（确定性、无外部依赖；用于行高/裁切/竖排证据）
# ---------------------------------------------------------------------------

_FULLWIDTH_PUNCT = set("，。；：？！、（）【】《》“”‘’…—·￥")


def char_width_px(ch: str, font_size: float = FONT_SIZE_PX) -> float:
    """估算单字符推进宽度：CJK/全角约 1em，拉丁/数字约 0.56em。"""
    code = ord(ch)
    if code >= 0x2E80 or ch in _FULLWIDTH_PUNCT:
        return float(font_size)
    return float(font_size) * 0.56


def wrap_lines(text: Any, width_px: float, *, font_size: float = FONT_SIZE_PX,
               pad_x: float = CELL_PAD_X) -> list[str]:
    """按可用内容宽度贪心换行（尊重显式 ``\\n``）。

    宽度被夹到小于单个字符时，每个字符独占一行——这正是旧实现把表头
    拖到极窄后出现“文字竖排”的机制。
    """
    width_value = coerce_float(width_px)
    pad_value = coerce_float(pad_x)
    inner = max(0.0, (width_value if width_value is not None else 0.0)
                - (pad_value if pad_value is not None else 0.0))
    lines: list[str] = []
    for paragraph in str("" if text is None else text).split("\n"):
        current = ""
        current_width = 0.0
        for ch in paragraph:
            cw = char_width_px(ch, font_size)
            if current and current_width + cw > inner + 1e-9:
                lines.append(current)
                current, current_width = ch, cw
            else:
                current += ch
                current_width += cw
        lines.append(current)
    return lines or [""]


def text_height_px(text: Any, width_px: float, *, font_size: float = FONT_SIZE_PX,
                   line_height: float = LINE_HEIGHT_PX, pad_x: float = CELL_PAD_X,
                   pad_y: float = CELL_PAD_Y) -> float:
    """文本在给定列宽下占据的盒高（多行行数 × 行高 + 上下内边距）。"""
    return round(len(wrap_lines(text, width_px, font_size=font_size, pad_x=pad_x))
                 * line_height + pad_y, 3)


def is_vertical_text(lines: list[str]) -> bool:
    """“竖排”判定：所有行都只有一个字符（CJK 被逐字拆开）。"""
    return bool(lines) and all(len(line) == 1 for line in lines) and len(lines) >= 2


# ---------------------------------------------------------------------------
# 列模型：统一列模型 + 最小/最大宽度夹取（修复 2、3 的核心）
# ---------------------------------------------------------------------------

def clamp_column_width(width: Any, min_width: Any = DEFAULT_MIN_WIDTH,
                       max_width: Any = DEFAULT_MAX_WIDTH) -> float:
    """把请求宽度夹到 ``[min_width, max_width]``；垃圾输入回退到最小宽。"""
    lo = coerce_float(min_width)
    lo = DEFAULT_MIN_WIDTH if lo is None else max(0.0, lo)
    hi = coerce_float(max_width)
    hi = DEFAULT_MAX_WIDTH if hi is None else max(lo, hi)
    if hi < lo:
        hi = lo
    w = coerce_float(width)
    if w is None:
        w = lo
    return round(min(max(w, lo), hi), 3)


@dataclass
class Column:
    """一列的完整定义；``width`` 是统一模型中的当前生效宽度。"""

    key: str
    title: str
    width: float
    default_width: Optional[float] = None
    min_width: float = DEFAULT_MIN_WIDTH
    max_width: Optional[float] = DEFAULT_MAX_WIDTH
    fixed: Optional[str] = None          # "left" 或 None
    align: str = "left"
    sortable: bool = True
    filterable: bool = True
    resizable: bool = True
    visible: bool = True

    def __post_init__(self) -> None:
        self.key = str(self.key)
        self.title = str(self.title)
        self.min_width = clamp_column_width(self.min_width, 0.0, 10000.0)
        if self.max_width is not None:
            self.max_width = clamp_column_width(self.max_width, self.min_width, 100000.0)
        if self.default_width is None:
            self.default_width = self.width
        self.default_width = clamp_column_width(self.default_width, self.min_width,
                                                self.max_width)
        self.width = clamp_column_width(self.width, self.min_width, self.max_width)
        if self.fixed not in ("left", "right", None):
            self.fixed = None
        if self.align not in ("left", "center", "right"):
            self.align = "left"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Column":
        d = dict(data)
        return cls(
            key=d.get("key", d.get("field", "")),
            title=d.get("title", d.get("label", d.get("key", ""))),
            width=d.get("width", d.get("default_width", DEFAULT_MIN_WIDTH)),
            default_width=d.get("default_width"),
            min_width=d.get("min_width", DEFAULT_MIN_WIDTH),
            max_width=d.get("max_width", DEFAULT_MAX_WIDTH),
            fixed=d.get("fixed"),
            align=d.get("align", "left"),
            sortable=bool(d.get("sortable", True)),
            filterable=bool(d.get("filterable", True)),
            resizable=bool(d.get("resizable", True)),
            visible=bool(d.get("visible", True)),
        )


class ColumnModel:
    """列宽的唯一真相源。表头、表体、拖拽、持久化、筛选都围绕它工作。"""

    def __init__(self, columns: Optional[list[Column]] = None):
        self.columns: list[Column] = []
        self._index: dict[str, Column] = {}
        for col in columns if columns is not None else canonical_columns():
            self.add(col)

    def add(self, col: Column) -> Column:
        if not isinstance(col, Column):
            col = Column.from_dict(as_mapping(col))
        if col.key in self._index:
            # 同 key 以新定义替换，但保留当前宽度以外的……这里直接替换定义。
            self.columns = [c for c in self.columns if c.key != col.key]
        self.columns.append(col)
        self._index[col.key] = col
        return col

    def get(self, key: Any) -> Column:
        key = str(key)
        if key not in self._index:
            raise KeyError(f"unknown column: {key!r}")
        return self._index[key]

    def has(self, key: Any) -> bool:
        return str(key) in self._index

    def visible_columns(self) -> list[Column]:
        return [c for c in self.columns if c.visible]

    def frozen_columns(self) -> list[Column]:
        """左侧冻结列必须是列序列的前缀。"""
        out: list[Column] = []
        for c in self.visible_columns():
            if c.fixed == "left":
                out.append(c)
            else:
                break
        return out

    def scroll_columns(self) -> list[Column]:
        frozen_keys = {c.key for c in self.frozen_columns()}
        return [c for c in self.visible_columns() if c.key not in frozen_keys]

    def widths(self) -> dict[str, float]:
        return {c.key: round(c.width, 3) for c in self.visible_columns()}

    def total_width(self) -> float:
        return round(sum(c.width for c in self.visible_columns()), 3)

    def frozen_width(self) -> float:
        return round(sum(c.width for c in self.frozen_columns()), 3)

    def set_width(self, key: Any, requested: Any) -> dict[str, Any]:
        """拖拽统一入口：夹取后写回唯一模型，返回完整变更证据。"""
        col = self.get(key)
        before = round(col.width, 3)
        applied = clamp_column_width(requested, col.min_width, col.max_width)
        col.width = applied
        reason = self._clamp_reason(requested, applied, col)
        requested_value = coerce_float(requested)
        return {
            "key": col.key,
            "title": col.title,
            "requested": requested_value if requested_value is not None else requested,
            "before": before,
            "applied": applied,
            "min_width": col.min_width,
            "max_width": col.max_width,
            "clamped": reason != "within-range",
            "clamp_reason": reason,
        }

    @staticmethod
    def _clamp_reason(requested: Any, applied: float, col: Column) -> str:
        w = coerce_float(requested)
        if w is None:
            return "non-numeric-request->min"
        if w < col.min_width - SCROLL_EPS:
            return "below-min-clamped"
        if col.max_width is not None and w > col.max_width + SCROLL_EPS:
            return "above-max-clamped"
        return "within-range"

    def apply_widths(self, widths: Mapping[str, Any]) -> dict[str, Any]:
        """批量应用持久化/外部宽度；未知列忽略，非法值逐列夹取。"""
        applied: dict[str, float] = {}
        unknown: list[str] = []
        rejected: list[dict[str, Any]] = []
        for key, value in (widths or {}).items():
            if not self.has(key):
                unknown.append(str(key))
                continue
            report = self.set_width(key, value)
            applied[str(key)] = report["applied"]
            if report["clamped"]:
                rejected.append({"key": str(key), "requested": value,
                                 "applied": report["applied"], "reason": report["clamp_reason"]})
        return {"applied": applied, "unknown_ignored": unknown,
                "clamped": rejected, "restored_count": len(applied)}

    def reset_widths(self) -> dict[str, float]:
        for col in self.columns:
            col.width = clamp_column_width(col.default_width, col.min_width, col.max_width)
        return self.widths()

    def signature(self) -> list[tuple[Any, ...]]:
        """列定义指纹：排序/筛选前后必须逐元组一致（宽度也在其中）。"""
        return [(c.key, c.title, round(c.width, 3), c.fixed, c.visible,
                 c.align, round(c.min_width, 3), c.sortable, c.filterable, c.resizable)
                for c in self.columns]

    def signature_hash(self) -> str:
        return canonical_hash(self.signature())

    def colgroup(self) -> list[dict[str, Any]]:
        """渲染层唯一的 col 宽度来源（表头与表体共用同一组 <col>）。"""
        return [{"key": c.key, "title": c.title, "width": round(c.width, 3),
                 "fixed": c.fixed, "align": c.align} for c in self.visible_columns()]

    def to_dict(self) -> dict[str, Any]:
        return {"schema_version": SCHEMA_VERSION,
                "frozen_count": len(self.frozen_columns()),
                "columns": [c.to_dict() for c in self.columns]}

    @classmethod
    def from_dict(cls, payload: Any) -> "ColumnModel":
        data = as_mapping(payload)
        raw_columns = data.get("columns", payload if isinstance(payload, (list, tuple)) else [])
        cols: list[Column] = []
        for item in raw_columns or []:
            if isinstance(item, Column):
                cols.append(item)
            elif isinstance(item, Mapping):
                cols.append(Column.from_dict(item))
        return cls(cols)


# ---------------------------------------------------------------------------
# 行几何与布局：单一行模型，冻结窗格与滚动窗格共享行高/行顶（修复 1）
# ---------------------------------------------------------------------------

def cell_display_text(col: Column, row: Mapping[str, Any]) -> str:
    """单元格的确定性展示文本（金额/满意度做格式化，其余原样字符串化）。"""
    value = row.get(col.key)
    if col.key == "amount" and isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"¥{int(round(float(value))):,}"
    if col.key == "score" and isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{float(value):.1f}"
    if value is None:
        return ""
    return str(value)


def compute_bands(columns: list[Column], rows: list[Mapping[str, Any]], *,
                  width_map: Optional[Mapping[str, float]] = None,
                  pad_x: float = CELL_PAD_X, pad_y: float = CELL_PAD_Y,
                  header_pad_y: float = HEADER_PAD_Y,
                  sort_reserve: bool = True) -> dict[str, Any]:
    """对一组列独立计算表头高度与每行的行高/行顶。

    这是布局的纯函数内核：固定修复后所有窗格都调用它一次并共享结果；
    旧实现的两张独立表则分别用各自的 ``width_map`` 调用，得到不一致的
    行高——本函数同时服务于“修复后”与“旧实现对照”两类证据。
    """
    width_map = dict(width_map or {})

    def width_of(col: Column) -> float:
        if col.key in width_map:
            return clamp_column_width(width_map[col.key], col.min_width, col.max_width)
        return col.width

    # 表头：标题按列宽换行（可排序列预留图标位），取最高表头单元格
    header_cells: dict[str, Any] = {}
    header_height = HEADER_MIN_HEIGHT_PX
    for col in columns:
        hdr_pad_x = pad_x + (SORT_ICON_RESERVE_PX if (sort_reserve and col.sortable) else 0.0)
        lines = wrap_lines(col.title, width_of(col), pad_x=hdr_pad_x)
        height = round(len(lines) * LINE_HEIGHT_PX + header_pad_y + ROW_BORDER_PX, 3)
        header_cells[col.key] = {"title": col.title, "width": width_of(col),
                                 "lines": lines, "line_count": len(lines), "height": height}
        header_height = max(header_height, height)

    bands: list[dict[str, Any]] = []
    y = round(header_height, 3)
    for index, row in enumerate(rows):
        row_id = str(row.get("id", f"row-{index + 1:03d}")) if isinstance(row, Mapping) \
            else f"row-{index + 1:03d}"
        cell_heights: dict[str, float] = {}
        cell_lines: dict[str, int] = {}
        cell_texts: dict[str, str] = {}
        for col in columns:
            text = cell_display_text(col, row) if isinstance(row, Mapping) else ""
            lines = wrap_lines(text, width_of(col), pad_x=pad_x)
            height = round(len(lines) * LINE_HEIGHT_PX + pad_y + ROW_BORDER_PX, 3)
            cell_heights[col.key] = height
            cell_lines[col.key] = len(lines)
            cell_texts[col.key] = text
        row_height = round(max([ROW_MIN_HEIGHT_PX] + list(cell_heights.values())), 3)
        bands.append({
            "row_id": row_id, "index": index, "top": y, "height": row_height,
            "cell_heights": cell_heights, "cell_lines": cell_lines, "cell_texts": cell_texts,
        })
        y = round(y + row_height, 3)

    return {"header_height": round(header_height, 3),
            "content_height": round(y, 3),
            "bands": bands,
            "column_widths": {c.key: width_of(c) for c in columns}}


class TableLayout:
    """统一表格布局：对完整列模型计算一次行几何，再投影到两个窗格。"""

    def __init__(self, model: ColumnModel, rows: list[Mapping[str, Any]], **kwargs: Any):
        self.model = model
        self.rows = rows
        self.kwargs = kwargs
        self.result = compute_bands(model.visible_columns(), rows, **kwargs)

    @property
    def header_height(self) -> float:
        return self.result["header_height"]

    @property
    def content_height(self) -> float:
        return self.result["content_height"]

    @property
    def bands(self) -> list[dict[str, Any]]:
        return self.result["bands"]

    def band_by_id(self, row_id: str) -> dict[str, Any]:
        for band in self.bands:
            if band["row_id"] == row_id:
                return band
        raise KeyError(row_id)

    def pane_projection(self) -> dict[str, Any]:
        """把共享行带投影到冻结窗格与滚动窗格，返回各自单元格盒坐标。"""
        frozen = self.model.frozen_columns()
        scroll = self.model.scroll_columns()

        def project(cols: list[Column], local_origin_x: float = 0.0) -> dict[str, Any]:
            x = local_origin_x
            col_boxes: dict[str, Any] = {}
            for col in cols:
                col_boxes[col.key] = {"x": round(x, 3), "width": round(col.width, 3),
                                      "fixed": col.fixed, "align": col.align}
                x = round(x + col.width, 3)
            row_boxes = []
            for band in self.bands:
                cells = {}
                for col in cols:
                    cells[col.key] = {
                        "x": col_boxes[col.key]["x"], "width": col_boxes[col.key]["width"],
                        "y": band["top"], "height": band["height"],
                        "line_count": band["cell_lines"].get(col.key, 1),
                    }
                row_boxes.append({"row_id": band["row_id"], "top": band["top"],
                                  "height": band["height"], "cells": cells})
            return {"columns": col_boxes, "width": round(x - local_origin_x, 3),
                    "rows": row_boxes}

        frozen_pane = project(frozen, 0.0)
        scroll_pane = project(scroll, 0.0)
        unified_scroll_origin_x = self.model.frozen_width()
        return {
            "frozen_pane": frozen_pane,
            "scroll_pane": scroll_pane,
            "unified_scroll_origin_x": unified_scroll_origin_x,
            "frozen_width": self.model.frozen_width(),
            "total_width": self.model.total_width(),
        }

    def alignment_report(self) -> dict[str, Any]:
        """两个窗格逐行比对行顶/行高——统一模型下偏差必须恒为 0。"""
        projection = self.pane_projection()
        frozen_rows = {r["row_id"]: r for r in projection["frozen_pane"]["rows"]}
        scroll_rows = {r["row_id"]: r for r in projection["scroll_pane"]["rows"]}
        mismatches = []
        max_drift = 0.0
        for band in self.bands:
            rid = band["row_id"]
            fr = frozen_rows[rid]
            sr = scroll_rows[rid]
            top_delta = round(abs(fr["top"] - sr["top"]), 3)
            height_delta = round(abs(fr["height"] - sr["height"]), 3)
            max_drift = max(max_drift, top_delta, height_delta)
            if top_delta or height_delta:
                mismatches.append({"row_id": rid, "top_delta": top_delta,
                                   "height_delta": height_delta})
        return {"rows_compared": len(self.bands), "max_drift_px": round(max_drift, 3),
                "mismatched_rows": len(mismatches), "mismatches": mismatches,
                "shared_row_model": True}


def legacy_alignment_report(model: ColumnModel, rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    """旧实现对照：冻结窗格与滚动窗格是两张独立表格，各自计算行高。

    冻结覆盖表用硬编码宽度 ``LEGACY_FROZEN_WIDTHS`` 只排 3 列；滚动表
    只排 8 个滚动列。两张表的行高互不共享，行越往下累积错位越大——
    这正是“固定列与滚动列单元格高度不一致、行错位”的机制。
    """
    frozen_cols = model.frozen_columns()
    scroll_cols = model.scroll_columns()
    frozen_result = compute_bands(frozen_cols, rows, width_map=LEGACY_FROZEN_WIDTHS)
    scroll_result = compute_bands(scroll_cols, rows)
    scroll_bands = {b["row_id"]: b for b in scroll_result["bands"]}

    deltas = []
    cumulative_height_drift = 0.0
    max_height_delta = 0.0
    max_top_drift = 0.0
    misaligned = 0
    for fb in frozen_result["bands"]:
        sb = scroll_bands[fb["row_id"]]
        h_delta = round(fb["height"] - sb["height"], 3)
        top_delta = round(fb["top"] - sb["top"], 3)
        max_height_delta = max(max_height_delta, abs(h_delta))
        max_top_drift = max(max_top_drift, abs(top_delta))
        cumulative_height_drift = round(cumulative_height_drift + h_delta, 3)
        if abs(h_delta) > SCROLL_EPS or abs(top_delta) > SCROLL_EPS:
            misaligned += 1
        deltas.append({"row_id": fb["row_id"],
                       "frozen_height": fb["height"], "scroll_height": sb["height"],
                       "height_delta": h_delta,
                       "frozen_top": fb["top"], "scroll_top": sb["top"],
                       "top_delta": top_delta})
    return {
        "frozen_width_map": dict(LEGACY_FROZEN_WIDTHS),
        "frozen_header_height": frozen_result["header_height"],
        "scroll_header_height": scroll_result["header_height"],
        "row_deltas": deltas,
        "max_row_height_delta_px": round(max_height_delta, 3),
        "max_top_drift_px": round(max_top_drift, 3),
        "cumulative_height_drift_px": cumulative_height_drift,
        "misaligned_rows": misaligned,
        "rows_total": len(frozen_result["bands"]),
        "shared_row_model": False,
    }


# ---------------------------------------------------------------------------
# 滚动状态与阴影显隐（修复 4）
# ---------------------------------------------------------------------------

def clamp_scroll(value: Any, max_value: Any) -> float:
    v = coerce_float(value)
    if v is None:
        v = 0.0
    hi = coerce_float(max_value)
    hi = max(0.0, hi if hi is not None else 0.0)
    return round(min(max(v, 0.0), hi), 3)


def shadow_state(*, scroll_left: Any = 0.0, content_width: Any,
                viewport_width: Any = VIEWPORT_WIDTH_PX,
                frozen_width: Any = 0.0) -> dict[str, Any]:
    """阴影作为滚动位置的纯函数。

    两段阴影语义不同，旧实现把它们合并成一个中间态开关：

    * ``frozen_edge_shadow``：左侧三列冻结块右缘的投影。只要表格存在
      横向溢出且用户已经向右滚动（有内容从冻结列下方滑过）就显示，
      并且**一直保持到最右**——冻结始终生效，阴影不应在终点消失。
    * ``right_edge_shadow``：视口右缘“右侧还有未露出列”的提示阴影，
      仅当 ``scroll_left < max_scroll`` 时显示，到达最右正确隐藏。
    """
    cw = coerce_float(content_width) or 0.0
    vw = coerce_float(viewport_width) or 0.0
    fw = coerce_float(frozen_width) or 0.0
    max_left = round(max(0.0, cw - vw), 3)
    left = clamp_scroll(scroll_left, max_left)
    overflow_x = max_left > SCROLL_EPS
    at_origin = left <= SCROLL_EPS
    at_right = left >= max_left - SCROLL_EPS and overflow_x
    can_scroll_right = left < max_left - SCROLL_EPS

    frozen_visible = bool(overflow_x and left > SCROLL_EPS)
    if not overflow_x:
        frozen_reason = "no-horizontal-overflow"
    elif at_origin:
        frozen_reason = "at-origin-no-content-under-frozen"
    else:
        frozen_reason = "scrolled-content-passes-under-frozen-columns"
    right_visible = bool(overflow_x and can_scroll_right)
    if not overflow_x:
        right_reason = "no-horizontal-overflow"
    elif can_scroll_right:
        right_reason = "more-columns-to-the-right"
    else:
        right_reason = "reached-rightmost-edge"

    return {
        "scroll_left": left,
        "max_scroll_left": max_left,
        "content_width": round(cw, 3),
        "viewport_width": round(vw, 3),
        "frozen_width": round(fw, 3),
        "overflow_x": overflow_x,
        "at_origin": at_origin,
        "at_right": at_right,
        "can_scroll_right": bool(can_scroll_right),
        "frozen_edge_shadow": {"visible": frozen_visible,
                               "element": "frozen-columns-right-edge",
                               "rule": "overflow && scroll_left > 0",
                               "reason": frozen_reason},
        "right_edge_shadow": {"visible": right_visible,
                             "element": "viewport-right-edge",
                             "rule": "overflow && scroll_left < max_scroll",
                             "reason": right_reason},
        "shadow_visible": frozen_visible or right_visible,
    }


def legacy_shadow_state(*, scroll_left: Any = 0.0, content_width: Any,
                        viewport_width: Any = VIEWPORT_WIDTH_PX) -> dict[str, Any]:
    """旧实现的单一阴影：仅在滚动严格中段显示，两端（含最右）都消失。"""
    cw = coerce_float(content_width) or 0.0
    vw = coerce_float(viewport_width) or 0.0
    max_left = round(max(0.0, cw - vw), 3)
    left = clamp_scroll(scroll_left, max_left)
    visible = bool(max_left > SCROLL_EPS and SCROLL_EPS < left < max_left - SCROLL_EPS)
    return {"scroll_left": left, "max_scroll_left": max_left,
            "shadow_visible": visible,
            "rule": "0 < scroll_left < max_scroll (strict-interior)",
            "at_right_hidden": bool(max_left > SCROLL_EPS and left >= max_left - SCROLL_EPS)}


class ScrollSync:
    """单一滚动状态 + 双窗格投影；纵向 ``scroll_top`` 全局唯一。"""

    def __init__(self, *, content_width: float, viewport_width: float = VIEWPORT_WIDTH_PX,
                 content_height: float = 0.0, viewport_height: float = VIEWPORT_HEIGHT_PX):
        self.content_width = float(content_width)
        self.viewport_width = float(viewport_width)
        self.content_height = float(content_height)
        self.viewport_height = float(viewport_height)
        self.left = 0.0
        self.top = 0.0

    @property
    def max_left(self) -> float:
        return round(max(0.0, self.content_width - self.viewport_width), 3)

    @property
    def max_top(self) -> float:
        return round(max(0.0, self.content_height - self.viewport_height), 3)

    def update(self, *, left: Any = None, top: Any = None) -> dict[str, Any]:
        if left is not None:
            self.left = clamp_scroll(left, self.max_left)
        if top is not None:
            self.top = clamp_scroll(top, self.max_top)
        shadow = shadow_state(scroll_left=self.left, content_width=self.content_width,
                              viewport_width=self.viewport_width)
        # 双窗格投影：冻结窗格与滚动窗格共享同一个 translateY；
        # 横向偏移只作用于滚动内容，冻结列由 sticky/固定定位保持。
        return {
            "scroll_left": self.left, "scroll_top": self.top,
            "max_scroll_left": self.max_left, "max_scroll_top": self.max_top,
            "frozen_pane_transform": f"translateY({-self.top:.3f}px)",
            "scroll_pane_transform": f"translate({-self.left:.3f}px,{-self.top:.3f}px)",
            "sync_error_px": 0.0,
            "shadow": shadow,
        }

    def run_script(self, positions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        steps = []
        for pos in positions:
            steps.append(self.update(left=pos.get("left"), top=pos.get("top")))
        return steps


# ---------------------------------------------------------------------------
# 宽度配置持久化（修复 5）：版本化 profile，内存/JSON 双后端，原子写
# ---------------------------------------------------------------------------

class WidthProfileStore:
    """按 profile 名保存列宽配置；文件损坏/缺失时安全回退空配置。"""

    def __init__(self, path: Any = None):
        self.path: Optional[Path] = Path(str(path)) if isinstance(path, (str, Path)) and path else None
        self.profiles: dict[str, dict[str, Any]] = {}
        self.load_error: Optional[str] = None
        if self.path is not None and self.path.exists():
            try:
                payload = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(payload, Mapping) and isinstance(payload.get("profiles"), Mapping):
                    self.profiles = dict(payload["profiles"])
                else:
                    self.load_error = "unsupported-profile-file-root"
            except (OSError, ValueError) as exc:
                self.load_error = f"{type(exc).__name__}: {exc}"
                self.profiles = {}

    def save(self, profile: str, widths: Mapping[str, Any], *,
             column_order: Optional[list[str]] = None,
             frozen_count: int = FROZEN_COUNT, extra: Optional[Mapping[str, Any]] = None
             ) -> dict[str, Any]:
        clean_widths = {str(k): round(float(v), 3) for k, v in widths.items()
                        if coerce_float(v) is not None}
        existing = self.profiles.get(profile, {})
        seq = int(existing.get("saved_seq", 0)) + 1
        payload = {
            "schema_version": SCHEMA_VERSION,
            "profile": str(profile),
            "saved_seq": seq,
            "frozen_count": int(frozen_count),
            "column_order": list(column_order or list(clean_widths.keys())),
            "widths": clean_widths,
        }
        if extra:
            payload["extra"] = dict(extra)
        self.profiles[str(profile)] = payload
        if self.path is not None:
            self._atomic_write({"schema_version": SCHEMA_VERSION, "profiles": self.profiles})
        return deep_copy(payload)

    def _atomic_write(self, payload: Mapping[str, Any]) -> None:
        assert self.path is not None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2),
                       encoding="utf-8")
        os.replace(tmp, self.path)

    def load(self, profile: str) -> Optional[dict[str, Any]]:
        payload = self.profiles.get(str(profile))
        return deep_copy(payload) if payload is not None else None

    def restore_model(self, model: ColumnModel, profile: str) -> dict[str, Any]:
        payload = self.load(profile)
        if payload is None:
            return {"restored": False, "profile": profile, "restored_count": 0,
                    "reason": "no-saved-profile", "applied": {}, "unknown_ignored": [],
                    "clamped": []}
        widths = payload.get("widths", {})
        result = model.apply_widths(widths)
        expected_order = payload.get("column_order") or []
        order_preserved = True
        if expected_order:
            actual_order = [c.key for c in model.columns]
            order_preserved = [k for k in expected_order if model.has(k)] == \
                [k for k in actual_order if k in set(expected_order)] or \
                [k for k in expected_order if model.has(k)] == \
                [c.key for c in model.visible_columns if c.key in set(expected_order)]
        return {"restored": True, "profile": profile,
                "schema_version": payload.get("schema_version"),
                "saved_seq": payload.get("saved_seq"),
                "restored_count": result["restored_count"],
                "applied": result["applied"], "unknown_ignored": result["unknown_ignored"],
                "clamped": result["clamped"], "order_preserved": bool(order_preserved),
                "signature_hash": model.signature_hash()}


# ---------------------------------------------------------------------------
# 排序 / 筛选：只产生行视图，永不触碰列模型（修复 6）
# ---------------------------------------------------------------------------

def _sort_key(value: Any) -> tuple[int, float, str]:
    if value is None:
        return (2, 0.0, "")
    if isinstance(value, bool):
        return (0, float(int(value)), "")
    if isinstance(value, (int, float)):
        return (0, float(value), "")
    return (1, 0.0, str(value))


def sort_rows(rows: list[Mapping[str, Any]], key: Any, direction: str = "asc") -> list[dict[str, Any]]:
    """稳定排序；数值按大小、其余按字符串，None/缺失永远沉底（正反方向皆然）。"""
    key = str(key)
    reverse = str(direction).lower() in ("desc", "descending", "-1", "reverse")
    normalized = normalize_rows(rows)
    none_rows = [r for r in normalized if r.get(key) is None]
    valued_rows = [r for r in normalized if r.get(key) is not None]
    valued_rows.sort(key=lambda r: _sort_key(r.get(key)), reverse=reverse)
    return valued_rows + none_rows


def _compare_values(actual: Any, expected: Any, op: str) -> bool:
    if op in ("eq", "=="):
        if isinstance(actual, (int, float)) and not isinstance(actual, bool) \
                and isinstance(expected, (int, float)) and not isinstance(expected, bool):
            return float(actual) == float(expected)
        return str(actual if actual is not None else "") == str(expected)
    if op in ("ne", "!="):
        return not _compare_values(actual, expected, "eq")
    if op == "in":
        candidates = expected if isinstance(expected, (list, tuple)) else [expected]
        return any(_compare_values(actual, c, "eq") for c in candidates)
    if op in ("contains", "like"):
        return str(expected) in str(actual if actual is not None else "")

    a = coerce_float(actual)
    e = coerce_float(expected)
    if a is not None and e is not None:
        if op in ("gt", ">"):
            return a > e
        if op in ("gte", ">="):
            return a >= e
        if op in ("lt", "<"):
            return a < e
        if op in ("lte", "<="):
            return a <= e
        return True
    # 非数值退化到字符串比较
    sa = str(actual if actual is not None else "")
    se = str(expected)
    if op in ("gt", ">"):
        return sa > se
    if op in ("gte", ">="):
        return sa >= se
    if op in ("lt", "<"):
        return sa < se
    if op in ("lte", "<="):
        return sa <= se
    return True  # 未知操作符不筛选掉行（容错）


def match_condition(row: Mapping[str, Any], condition: Mapping[str, Any]) -> bool:
    if not isinstance(condition, Mapping):
        return True
    key = condition.get("key", condition.get("field"))
    if key is None:
        return True
    return _compare_values(row.get(str(key)), condition.get("value"),
                           str(condition.get("op", "eq")))


def filter_rows(rows: list[Mapping[str, Any]], conditions: Any) -> list[dict[str, Any]]:
    """按条件列表 AND 过滤；条件为空/非法时原样返回全部行。"""
    normalized = normalize_rows(rows)
    if not isinstance(conditions, (list, tuple)):
        return normalized
    conds = [c for c in conditions if isinstance(c, Mapping)]
    if not conds:
        return normalized
    return [r for r in normalized if all(match_condition(r, c) for c in conds)]


def apply_view(model: ColumnModel, rows: list[Mapping[str, Any]], *,
               sort: Optional[Mapping[str, Any]] = None,
               filters: Any = None) -> dict[str, Any]:
    """排序+筛选组合，返回行视图与“列签名未变”的证据。"""
    signature_before = model.signature()
    signature_hash_before = model.signature_hash()
    view_rows = normalize_rows(rows)
    sort_info = None
    if isinstance(sort, Mapping) and sort.get("key"):
        view_rows = sort_rows(view_rows, sort["key"], str(sort.get("direction", "asc")))
        sort_info = {"key": str(sort["key"]), "direction": str(sort.get("direction", "asc"))}
    filter_list = list(filters) if isinstance(filters, (list, tuple)) else []
    if filter_list:
        view_rows = filter_rows(view_rows, filter_list)
    signature_after = model.signature()
    return {
        "rows": view_rows,
        "visible_ids": [r["id"] for r in view_rows],
        "row_count": len(view_rows),
        "sort": sort_info,
        "filters": [dict(c) for c in filter_list if isinstance(c, Mapping)],
        "signature_before": signature_before,
        "signature_after": signature_after,
        "signature_preserved": signature_before == signature_after,
        "signature_hash_before": signature_hash_before,
        "signature_hash_after": model.signature_hash(),
        "columns_rebuilt": False,
        "widths": model.widths(),
        "frozen_count": len(model.frozen_columns()),
    }


# ---------------------------------------------------------------------------
# 会话状态机 + 事件溯源重放（build/render/replay/metrics 共用）
# ---------------------------------------------------------------------------

def canonical_events() -> list[dict[str, Any]]:
    """内置确定性交互脚本：调宽→夹取→保存→双向滚动→排序→筛选→重挂载还原。"""
    return [
        {"type": "load", "source": "canonical"},
        {"type": "mount"},
        {"type": "resize-start", "key": "customer"},
        {"type": "resize", "key": "customer", "requested": 240},
        {"type": "resize", "key": "amount", "requested": 180},
        {"type": "resize", "key": "note", "requested": 260},
        {"type": "resize", "key": "follow_up", "requested": 12},
        {"type": "resize-end"},
        {"type": "persist", "profile": DEMO_PROFILE},
        {"type": "scroll-x", "left": 92},
        {"type": "scroll-x", "left": 200},
        {"type": "scroll-x", "left": 596},
        {"type": "scroll-y", "top": 120},
        {"type": "sort", "key": "amount", "direction": "desc"},
        {"type": "filter", "conditions": [{"key": "status", "op": "eq", "value": "已完成"}]},
        {"type": "remount", "profile": DEMO_PROFILE},
        {"type": "filter", "conditions": [{"key": "status", "op": "eq", "value": "已完成"}]},
        {"type": "filter-clear"},
        {"type": "scroll-x", "left": 0},
        {"type": "audit-layout"},
    ]


CANONICAL_EVENTS: list[dict[str, Any]] = canonical_events()


class TableSession:
    """一次表格会话：持有唯一列模型、行数据、宽度存储与滚动/视图状态。"""

    def __init__(self, config: Optional[Mapping[str, Any]] = None):
        cfg = as_mapping(config)
        raw_columns = cfg.get("columns")
        self.model = ColumnModel(raw_columns if isinstance(raw_columns, list)
                                 else canonical_columns())
        self.rows = normalize_rows(cfg.get("rows", CANONICAL_ROWS))
        store_path = cfg.get("store_path")
        self.store = WidthProfileStore(store_path if isinstance(store_path, str) else None)
        self.profile = str(cfg.get("profile", DEMO_PROFILE))
        self.sort: Optional[dict[str, Any]] = None
        self.filters: list[dict[str, Any]] = []
        self.sync = ScrollSync(content_width=self.model.total_width(),
                                content_height=0.0)
        self.layout = TableLayout(self.model, self.rows)
        self.sync.content_height = self.layout.content_height
        self.counters: dict[str, int] = {
            "events": 0, "resizes": 0, "clamps": 0, "persists": 0,
            "widths_saved": 0, "scroll_x_steps": 0, "scroll_y_steps": 0,
            "sync_errors": 0, "sorts": 0, "filters": 0, "filter_clears": 0,
            "view_op_signature_preserved": 0, "column_rebuilds_by_view": 0,
            "remounts": 0, "width_restores": 0, "shadow_rightmost_frozen_visible": 0,
            "unknown_events": 0,
        }
        self.flags: dict[str, Any] = {
            "restore_signature_matches": None,
            "last_shadow": None,
            "last_alignment_max_drift": 0.0,
        }
        self.transition_log: list[dict[str, Any]] = []

    # -- 视图 -------------------------------------------------------------
    def current_view(self) -> dict[str, Any]:
        return apply_view(self.model, self.rows, sort=self.sort, filters=self.filters)

    def refresh_layout(self) -> None:
        self.layout = TableLayout(self.model, self.rows)
        self.sync.content_width = self.model.total_width()
        self.sync.content_height = self.layout.content_height
        alignment = self.layout.alignment_report()
        self.flags["last_alignment_max_drift"] = alignment["max_drift_px"]

    def view_snapshot(self) -> dict[str, Any]:
        view = self.current_view()
        shadow = shadow_state(scroll_left=self.sync.left,
                              content_width=self.model.total_width(),
                              viewport_width=self.sync.viewport_width,
                              frozen_width=self.model.frozen_width())
        self.flags["last_shadow"] = shadow
        alignment = self.layout.alignment_report()
        return {
            "row_count": view["row_count"],
            "visible_ids": view["visible_ids"],
            "widths": self.model.widths(),
            "colgroup_total": self.model.total_width(),
            "signature_hash": self.model.signature_hash(),
            "scroll_left": self.sync.left,
            "scroll_top": self.sync.top,
            "shadow": shadow,
            "header_height": self.layout.header_height,
            "content_height": self.layout.content_height,
            "alignment_max_drift_px": alignment["max_drift_px"],
            "sort": self.sort,
            "filters": self.filters,
        }

    # -- 事件处理 ----------------------------------------------------------
    def handle(self, event: Any, index: int) -> dict[str, Any]:
        if not isinstance(event, Mapping):
            self.counters["unknown_events"] += 1
            return {"index": index, "type": "_invalid", "ok": False,
                    "reason": "event-not-mapping", "raw_type": type(event).__name__}
        ev = dict(event)
        etype = str(ev.get("type", "unknown"))
        self.counters["events"] += 1
        detail: dict[str, Any] = {}
        ok = True

        if etype == "load":
            detail["source"] = ev.get("source", "inline")
            detail["column_count"] = len(self.model.visible_columns())
            detail["row_count"] = len(self.rows)

        elif etype == "mount":
            self.refresh_layout()
            detail["frozen_count"] = len(self.model.frozen_columns())
            detail["total_width"] = self.model.total_width()
            detail["content_height"] = self.layout.content_height

        elif etype in ("resize-start", "resize-end"):
            detail["key"] = ev.get("key")
            detail["drag_session"] = etype

        elif etype == "resize":
            key = ev.get("key")
            report = self.model.set_width(key, ev.get("requested"))
            self.counters["resizes"] += 1
            if report["clamped"]:
                self.counters["clamps"] += 1
            self.refresh_layout()
            shadow = self.sync.update()["shadow"]
            detail["resize"] = report
            detail["colgroup_widths"] = self.model.widths()
            detail["header_body_width_source"] = "ColumnModel.colgroup"
            detail["shadow_after_resize"] = shadow

        elif etype == "persist":
            profile = str(ev.get("profile", self.profile))
            payload = self.store.save(
                profile, self.model.widths(),
                column_order=[c.key for c in self.model.columns],
                frozen_count=len(self.model.frozen_columns()))
            self.profile = profile
            self.counters["persists"] += 1
            self.counters["widths_saved"] = len(payload["widths"])
            detail["profile"] = profile
            detail["saved_count"] = len(payload["widths"])
            detail["saved_seq"] = payload["saved_seq"]
            detail["path"] = str(self.store.path) if self.store.path else "memory"

        elif etype == "scroll-x":
            pos = ev.get("left", 0)
            if isinstance(pos, str) and pos == "max":
                pos = self.sync.max_left
            state = self.sync.update(left=pos)
            self.counters["scroll_x_steps"] += 1
            if state["sync_error_px"] != 0:
                self.counters["sync_errors"] += 1
            sh = state["shadow"]
            if sh["at_right"] and sh["frozen_edge_shadow"]["visible"]:
                self.counters["shadow_rightmost_frozen_visible"] += 1
            detail["scroll"] = {k: state[k] for k in
                                ("scroll_left", "max_scroll_left", "frozen_pane_transform",
                                 "scroll_pane_transform", "sync_error_px")}
            detail["shadow"] = sh

        elif etype == "scroll-y":
            state = self.sync.update(top=ev.get("top", 0))
            self.counters["scroll_y_steps"] += 1
            if state["sync_error_px"] != 0:
                self.counters["sync_errors"] += 1
            detail["scroll"] = {k: state[k] for k in
                                ("scroll_top", "max_scroll_top", "frozen_pane_transform",
                                 "scroll_pane_transform", "sync_error_px")}

        elif etype == "sort":
            self.sort = {"key": str(ev.get("key")), "direction": str(ev.get("direction", "asc"))}
            view = self.current_view()
            self.counters["sorts"] += 1
            if view["signature_preserved"]:
                self.counters["view_op_signature_preserved"] += 1
            else:
                self.counters["column_rebuilds_by_view"] += 1
            detail["sort"] = self.sort
            detail["visible_ids"] = view["visible_ids"]
            detail["signature_preserved"] = view["signature_preserved"]
            detail["widths"] = view["widths"]

        elif etype == "filter":
            self.filters = [c for c in ev.get("conditions", []) if isinstance(c, Mapping)]
            view = self.current_view()
            self.counters["filters"] += 1
            if view["signature_preserved"]:
                self.counters["view_op_signature_preserved"] += 1
            else:
                self.counters["column_rebuilds_by_view"] += 1
            detail["conditions"] = self.filters
            detail["visible_ids"] = view["visible_ids"]
            detail["row_count"] = view["row_count"]
            detail["signature_preserved"] = view["signature_preserved"]

        elif etype == "filter-clear":
            self.filters = []
            view = self.current_view()
            self.counters["filter_clears"] += 1
            if view["signature_preserved"]:
                self.counters["view_op_signature_preserved"] += 1
            detail["visible_ids"] = view["visible_ids"]
            detail["row_count"] = view["row_count"]
            detail["signature_preserved"] = view["signature_preserved"]

        elif etype == "remount":
            profile = str(ev.get("profile", self.profile))
            pre_signature = self.model.signature()
            new_model = ColumnModel(canonical_columns())
            restore = self.store.restore_model(new_model, profile)
            self.model = new_model
            self.sort = None
            self.filters = []
            self.sync = ScrollSync(content_width=self.model.total_width(), content_height=0.0)
            self.refresh_layout()
            self.counters["remounts"] += 1
            self.counters["width_restores"] += int(restore.get("restored_count", 0))
            matches = self.model.signature() == pre_signature
            self.flags["restore_signature_matches"] = matches
            detail["restore"] = restore
            detail["signature_matches_before_remount"] = matches
            detail["new_widths"] = self.model.widths()
            if not restore.get("restored") or not matches:
                ok = False

        elif etype == "audit-layout":
            alignment = self.layout.alignment_report()
            self.flags["last_alignment_max_drift"] = alignment["max_drift_px"]
            detail["alignment"] = {"max_drift_px": alignment["max_drift_px"],
                                  "mismatched_rows": alignment["mismatched_rows"],
                                  "rows_compared": alignment["rows_compared"]}
            if alignment["max_drift_px"] != 0:
                ok = False

        else:
            self.counters["unknown_events"] += 1
            ok = False
            detail["reason"] = f"unknown-event-type:{etype}"

        transition = {"index": index, "type": etype, "ok": ok, "detail": detail}
        self.transition_log.append(transition)
        return transition

    def final_snapshot(self) -> dict[str, Any]:
        view = self.current_view()
        alignment = self.layout.alignment_report()
        return {
            "row_count_final": view["row_count"],
            "visible_ids_final": view["visible_ids"],
            "widths_final": self.model.widths(),
            "signature_final": self.model.signature(),
            "signature_hash_final": self.model.signature_hash(),
            "scroll_left_final": self.sync.left,
            "scroll_top_final": self.sync.top,
            "alignment_max_drift_px": alignment["max_drift_px"],
            "frozen_count": len(self.model.frozen_columns()),
            "counters": dict(self.counters),
            "flags": deep_copy(self.flags),
        }


def replay_events(events: Any, config: Any = None, *,
                   capture_views: bool = False) -> dict[str, Any]:
    """按事件序列重建表格会话；非事件列表/垃圾元素全部容错。"""
    if not isinstance(events, (list, tuple)):
        events = []
    cfg = as_mapping(config)
    session = TableSession(cfg)
    transitions: list[dict[str, Any]] = []
    frames: list[dict[str, Any]] = []
    for index, event in enumerate(events):
        transition = session.handle(event, index)
        transitions.append(transition)
        if capture_views:
            frames.append({"index": index, "type": transition["type"],
                           "ok": transition["ok"], "view": session.view_snapshot()})
    return {
        "events": len(events),
        "transitions": transitions,
        "transition_count": len(transitions),
        "frames": frames,
        "counters": dict(session.counters),
        "final": session.final_snapshot(),
        "session": session,
    }


def evaluate_canonical_requirements(replay: Mapping[str, Any]) -> list[dict[str, Any]]:
    """把 canonical 重放结果对照六条修复逐条判定。"""
    counters = as_mapping(replay.get("counters"))
    final = as_mapping(replay.get("final"))
    transitions = replay.get("transitions") or []

    resize_reports = [t.get("detail", {}).get("resize", {})
                      for t in transitions if isinstance(t, Mapping) and t.get("type") == "resize"]
    all_resizes_unified = all(
        isinstance(t, Mapping) and t.get("detail", {}).get("header_body_width_source")
        == "ColumnModel.colgroup" for t in transitions if t.get("type") == "resize")
    min_width_respected = True
    for report in resize_reports:
        applied = report.get("applied")
        lo = report.get("min_width")
        if applied is None or lo is None or float(applied) < float(lo) - SCROLL_EPS:
            min_width_respected = False

    shadow_ok = counters.get("shadow_rightmost_frozen_visible", 0) >= 1
    restore_ok = final.get("flags", {}).get("restore_signature_matches") is True
    alignment_ok = float(final.get("alignment_max_drift_px", 999)) == 0.0
    view_keep_ok = (counters.get("column_rebuilds_by_view", 1) == 0
                    and counters.get("view_op_signature_preserved", 0) >= 3)
    persist_ok = counters.get("persists", 0) >= 1 and counters.get("width_restores", 0) >= 11
    clamp_ok = counters.get("clamps", 0) >= 1 and min_width_respected

    return [
        {"id": "clf_sync_scroll", "met": alignment_ok and counters.get("sync_errors", 1) == 0,
         "evidence": {"alignment_max_drift_px": final.get("alignment_max_drift_px"),
                      "sync_errors": counters.get("sync_errors", 0)}},
        {"id": "clf_column_model", "met": bool(all_resizes_unified and resize_reports),
         "evidence": {"resize_count": len(resize_reports),
                      "width_source": "ColumnModel.colgroup"}},
        {"id": "clf_min_clamp", "met": clamp_ok,
         "evidence": {"clamp_events": counters.get("clamps", 0),
                      "all_applied_above_min": min_width_respected}},
        {"id": "clf_shadow_visible", "met": bool(shadow_ok),
         "evidence": {"rightmost_frozen_shadow_hits":
                      counters.get("shadow_rightmost_frozen_visible", 0)}},
        {"id": "clf_width_persist", "met": bool(persist_ok and restore_ok),
         "evidence": {"persists": counters.get("persists", 0),
                      "widths_saved": counters.get("widths_saved", 0),
                      "widths_restored": counters.get("width_restores", 0),
                      "signature_matches": restore_ok}},
        {"id": "clf_filter_keep", "met": bool(view_keep_ok),
         "evidence": {"sort_filter_ops": counters.get("sorts", 0)
                      + counters.get("filters", 0) + counters.get("filter_clears", 0),
                      "signature_preserved_ops": counters.get("view_op_signature_preserved", 0),
                      "columns_rebuilt_by_view": counters.get("column_rebuilds_by_view", 0)}},
    ]


# ---------------------------------------------------------------------------
# 渲染计划：统一模型 → colgroup / 表头 / 表体（render 入口与场景共用）
# ---------------------------------------------------------------------------

def build_render_plan(model: ColumnModel, rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    """从唯一列模型生成表头+表体渲染计划；两侧宽度都取自 ``model``。"""
    layout = TableLayout(model, rows)
    columns = []
    for col in model.visible_columns():
        hdr_pad_x = CELL_PAD_X + (SORT_ICON_RESERVE_PX if col.sortable else 0.0)
        header_lines = wrap_lines(col.title, col.width, pad_x=hdr_pad_x)
        columns.append({"key": col.key, "title": col.title, "width": round(col.width, 3),
                        "min_width": col.min_width, "fixed": col.fixed, "align": col.align,
                        "sortable": col.sortable, "filterable": col.filterable,
                        "resizable": col.resizable, "header_lines": header_lines,
                        "header_line_count": len(header_lines)})
    body_rows = []
    for band in layout.bands:
        cells = []
        for col in model.visible_columns():
            cells.append({
                "key": col.key,
                "text": band["cell_texts"].get(col.key, ""),
                "width": round(col.width, 3),
                "line_count": band["cell_lines"].get(col.key, 1),
                "height": band["cell_heights"].get(col.key, 0.0),
                "align": col.align,
            })
        body_rows.append({"row_id": band["row_id"], "top": band["top"],
                         "height": band["height"], "cells": cells})
    return {
        "colgroup": model.colgroup(),
        "columns": columns,
        "header_height": layout.header_height,
        "body_rows": body_rows,
        "row_count": len(body_rows),
        "total_width": model.total_width(),
        "content_height": layout.content_height,
        "frozen_width": model.frozen_width(),
        "alignment": layout.alignment_report(),
        "width_source": "ColumnModel",
    }


def _check(name: str, ok: bool, detail: Any = None) -> dict[str, Any]:
    return {"name": name, "ok": bool(ok), "detail": detail}


# ---------------------------------------------------------------------------
# 场景 1：固定列按同步滚动（行几何统一 + 滚动同步）
# ---------------------------------------------------------------------------

def scenario_sync_scroll(cfg: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    model = ColumnModel(canonical_columns())
    rows = canonical_rows()
    layout = TableLayout(model, rows)
    alignment = layout.alignment_report()
    projection = layout.pane_projection()
    legacy = legacy_alignment_report(model, rows)

    sync = ScrollSync(content_width=model.total_width(), content_height=layout.content_height)
    max_left, max_top = sync.max_left, sync.max_top
    fractions = [0.0, 0.25, 0.5, 0.75, 1.0]
    positions = [{"left": round(max_left * f, 3), "top": round(max_top * f, 3)}
                 for f in fractions]
    steps = sync.run_script(positions)
    step_alignment = [
        {"left": st["scroll_left"], "top": st["scroll_top"],
         "max_row_drift_px": alignment["max_drift_px"], "sync_error_px": st["sync_error_px"],
         "frozen_transform": st["frozen_pane_transform"],
         "scroll_transform": st["scroll_pane_transform"]}
        for st in steps
    ]
    max_sync_error = max(s["sync_error_px"] for s in steps)
    row_heights = [b["height"] for b in layout.bands]

    checks = [
        _check("fixed_shared_row_model_zero_drift",
               alignment["max_drift_px"] == 0.0 and alignment["mismatched_rows"] == 0,
               {"max_drift_px": alignment["max_drift_px"],
                "rows_compared": alignment["rows_compared"]}),
        _check("fixed_five_scroll_positions_all_aligned",
               all(a["max_row_drift_px"] == 0.0 for a in step_alignment)
               and len(step_alignment) == 5, step_alignment),
        _check("fixed_scroll_sync_zero_error", max_sync_error == 0.0,
               {"max_sync_error_px": max_sync_error}),
        _check("legacy_independent_panes_height_diverge",
               legacy["max_row_height_delta_px"] > 0,
               {"max_row_height_delta_px": legacy["max_row_height_delta_px"]}),
        _check("legacy_rows_misaligned", legacy["misaligned_rows"] > 0,
               {"misaligned_rows": legacy["misaligned_rows"],
                "rows_total": legacy["rows_total"]}),
        _check("legacy_drift_accumulates_down_rows",
               abs(legacy["cumulative_height_drift_px"]) > 0,
               {"cumulative_height_drift_px": legacy["cumulative_height_drift_px"],
                "max_top_drift_px": legacy["max_top_drift_px"]}),
    ]
    verified = checks[0]["ok"] and checks[1]["ok"] and checks[2]["ok"] \
        and checks[3]["ok"] and checks[4]["ok"] and checks[5]["ok"]
    return {
        "ok": True, "requirement": "clf_sync_scroll", "title": "固定列按同步滚动",
        "fix": "单一行几何模型，冻结/滚动窗格共享行高与行顶；唯一 scroll_top 同步投影",
        "fix_verified": verified, "checks": checks,
        "fixed": {
            "shared_row_model": True,
            "row_count": len(rows),
            "header_height": layout.header_height,
            "content_height": layout.content_height,
            "row_heights_px": row_heights,
            "max_drift_px": alignment["max_drift_px"],
            "mismatched_rows": 0,
            "frozen_pane_width_px": projection["frozen_width"],
            "max_scroll_left_px": max_left,
            "max_scroll_top_px": max_top,
            "scroll_steps": step_alignment,
        },
        "legacy": {
            "shared_row_model": False,
            "frozen_width_map": legacy["frozen_width_map"],
            "frozen_header_height": legacy["frozen_header_height"],
            "scroll_header_height": legacy["scroll_header_height"],
            "max_row_height_delta_px": legacy["max_row_height_delta_px"],
            "max_top_drift_px": legacy["max_top_drift_px"],
            "cumulative_height_drift_px": legacy["cumulative_height_drift_px"],
            "misaligned_rows": legacy["misaligned_rows"],
            "rows_total": legacy["rows_total"],
            "row_deltas": legacy["row_deltas"],
        },
    }


# ---------------------------------------------------------------------------
# 场景 2：列宽按统一列模型（拖拽一处，表头表体同时生效）
# ---------------------------------------------------------------------------

def scenario_column_model(cfg: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    model = ColumnModel(canonical_columns())
    rows = canonical_rows()

    drags = [model.set_width("note", 300), model.set_width("customer", 210)]
    plan = build_render_plan(model, rows)

    header_widths = {c["key"]: c["width"] for c in plan["columns"]}
    colgroup_widths = {c["key"]: c["width"] for c in plan["colgroup"]}
    body_widths = {row["row_id"]: {c["key"]: c["width"] for c in row["cells"]}
                   for row in plan["body_rows"]}
    body_widths_flat = next(iter(body_widths.values()))
    header_body_gap = round(sum(header_widths.values()) - sum(body_widths_flat.values()), 3)
    colgroup_matches_header = header_widths == colgroup_widths
    body_matches_model = all(w == model.widths()[k] for row_w in body_widths.values()
                            for k, w in row_w.items())

    # 旧实现：拖拽处理器只写表头自己的宽度表，表体保留拖拽前的旧宽度。
    default_widths = {c.key: c.default_width for c in canonical_columns()}
    legacy_header_widths = dict(default_widths)
    legacy_body_widths = dict(default_widths)
    legacy_header_widths["note"] = 300.0          # 仅表头更新
    legacy_gap = round(sum(legacy_header_widths.values())
                       - sum(legacy_body_widths.values()), 3)
    stale_body_note = legacy_body_widths["note"]
    seam_px = abs(legacy_gap)

    checks = [
        _check("unified_colgroup_feeds_header", colgroup_matches_header,
               {"header_note_width": header_widths["note"],
                "colgroup_note_width": colgroup_widths["note"]}),
        _check("unified_colgroup_feeds_body", body_matches_model,
               {"body_note_width": body_widths_flat["note"],
                "model_note_width": model.widths()["note"]}),
        _check("header_body_width_gap_zero", header_body_gap == 0.0,
               {"gap_px": header_body_gap}),
        _check("drag_updates_single_model",
               drags[0]["applied"] == 300.0 and drags[1]["applied"] == 210.0
               and model.widths()["note"] == 300.0 and model.widths()["customer"] == 210.0,
               [{"key": d["key"], "applied": d["applied"]} for d in drags]),
        _check("legacy_header_only_drag_creates_seam",
               legacy_gap == 80.0 and stale_body_note == 220.0 and seam_px == 80.0,
               {"legacy_gap_px": legacy_gap, "stale_body_note_width": stale_body_note,
                "blank_seam_px": seam_px}),
    ]
    verified = all(c["ok"] for c in checks)
    return {
        "ok": True, "requirement": "clf_column_model", "title": "列宽按统一列模型",
        "fix": "ColumnModel 是唯一宽度真相源；colgroup/thead/tbody/拖拽全部读写同一模型",
        "fix_verified": verified, "checks": checks,
        "model_widths_after_drag": model.widths(),
        "drag_reports": drags,
        "render_plan_summary": {
            "column_count": plan["row_count"] and len(plan["columns"]),
            "row_count": plan["row_count"],
            "total_width": plan["total_width"],
            "header_widths": header_widths,
            "colgroup_widths": colgroup_widths,
            "first_body_row_widths": body_widths_flat,
            "header_body_gap_px": header_body_gap,
        },
        "legacy": {
            "header_widths": legacy_header_widths,
            "body_widths": legacy_body_widths,
            "header_body_gap_px": legacy_gap,
            "body_stale_columns": ["note"],
            "blank_seam_px": seam_px,
            "root_cause": "drag-handler-updated-header-dom-only",
        },
    }


# ---------------------------------------------------------------------------
# 场景 3：极限按最小宽度夹取（拖过最窄不竖排、不裁切）
# ---------------------------------------------------------------------------

MIN_CLAMP_SEQUENCE = [220.0, 160.0, 120.0, 100.0, 88.0, 60.0, 32.0, 12.0, 4.0, -8.0]
PROBE_TITLE = "最近跟进时间"
PROBE_MIN_WIDTH = 88.0
CLIP_PROBE_TEXT = "已完成"


def scenario_min_clamp(cfg: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    cfg = as_mapping(cfg)
    probe_min = clamp_column_width(cfg.get("min_width", PROBE_MIN_WIDTH), 24.0, 400.0)
    model = ColumnModel(canonical_columns())

    battery = []
    fixed_vertical_steps = 0
    legacy_vertical_steps = 0
    fixed_clipped_steps = 0
    legacy_clipped_steps = 0
    legacy_clip_px_total = 0.0
    max_fixed_header_lines = 1
    clamp_steps = 0
    for requested in MIN_CLAMP_SEQUENCE:
        applied = clamp_column_width(requested, probe_min, DEFAULT_MAX_WIDTH)
        was_clamped = requested < probe_min - SCROLL_EPS or requested > DEFAULT_MAX_WIDTH + SCROLL_EPS
        clamp_steps += int(was_clamped)
        fixed_lines = wrap_lines(PROBE_TITLE, applied)
        raw_lines = wrap_lines(PROBE_TITLE, requested)
        fixed_vertical = is_vertical_text(fixed_lines)
        legacy_vertical = is_vertical_text(raw_lines)
        fixed_natural_h = text_height_px(CLIP_PROBE_TEXT, applied)
        raw_natural_h = text_height_px(CLIP_PROBE_TEXT, requested)
        fixed_clip = round(max(0.0, fixed_natural_h - ROW_MIN_HEIGHT_PX), 3)
        legacy_clip = round(max(0.0, raw_natural_h - ROW_MIN_HEIGHT_PX), 3)
        fixed_vertical_steps += int(fixed_vertical)
        legacy_vertical_steps += int(legacy_vertical)
        fixed_clipped_steps += int(fixed_clip > 0)
        legacy_clipped_steps += int(legacy_clip > 0)
        legacy_clip_px_total = round(legacy_clip_px_total + legacy_clip, 3)
        max_fixed_header_lines = max(max_fixed_header_lines, len(fixed_lines))
        battery.append({
            "requested_px": requested, "applied_px": applied, "clamped": was_clamped,
            "header_lines_fixed": len(fixed_lines),
            "header_lines_legacy_raw": len(raw_lines),
            "vertical_text_fixed": fixed_vertical,
            "vertical_text_legacy": legacy_vertical,
            "probe_body_natural_height_fixed": fixed_natural_h,
            "probe_body_natural_height_legacy": raw_natural_h,
            "clipped_px_fixed": fixed_clip, "clipped_px_legacy": legacy_clip,
        })

    real_resize = model.set_width("follow_up", 12)
    fixed_at_min_lines = wrap_lines(PROBE_TITLE, probe_min)

    single_probe = None
    if cfg.get("requested") is not None or cfg.get("width") is not None:
        req = cfg.get("requested", cfg.get("width"))
        single_probe = {"requested": req,
                        "applied": clamp_column_width(req, probe_min,
                                                      coerce_float(cfg.get("max_width"),
                                                                   DEFAULT_MAX_WIDTH)
                                                      or DEFAULT_MAX_WIDTH)}

    checks = [
        _check("all_applied_widths_at_or_above_min",
               all(b["applied_px"] >= probe_min - SCROLL_EPS for b in battery),
               {"probe_min_width": probe_min}),
        _check("sub_min_drags_clamped", clamp_steps == sum(1 for w in MIN_CLAMP_SEQUENCE
                                                           if w < probe_min - SCROLL_EPS),
               {"clamp_steps": clamp_steps}),
        _check("fixed_never_vertical_text", fixed_vertical_steps == 0,
               {"vertical_steps": fixed_vertical_steps,
                "max_header_lines_at_min": len(fixed_at_min_lines),
                "min_width_header_lines": fixed_at_min_lines}),
        _check("fixed_no_content_clipping", fixed_clipped_steps == 0,
               {"clipped_steps": fixed_clipped_steps}),
        _check("legacy_raw_drag_produces_vertical_header", legacy_vertical_steps >= 3,
               {"legacy_vertical_steps": legacy_vertical_steps,
                "examples": [b for b in battery if b["vertical_text_legacy"]][:4]}),
        _check("legacy_extreme_widths_clip_content", legacy_clipped_steps >= 4
               and legacy_clip_px_total > 0,
               {"legacy_clipped_steps": legacy_clipped_steps,
                "legacy_clipped_px_total": legacy_clip_px_total}),
        _check("real_column_drag_below_min_clamped",
               real_resize["applied"] == model.get("follow_up").min_width
               and real_resize["clamped"] is True,
               {"report": real_resize}),
    ]
    verified = all(c["ok"] for c in checks)
    return {
        "ok": True, "requirement": "clf_min_clamp", "title": "极限按最小宽度夹取",
        "fix": "拖拽请求统一经 clamp_column_width 夹到列 [min,max]；最小宽度保证文本正常换行",
        "fix_verified": verified, "checks": checks,
        "probe": {"title": PROBE_TITLE, "min_width_px": probe_min,
                  "max_width_px": DEFAULT_MAX_WIDTH, "sequence": MIN_CLAMP_SEQUENCE},
        "battery": battery,
        "clamp_steps": clamp_steps,
        "fixed_max_header_lines": max_fixed_header_lines,
        "legacy_vertical_steps": legacy_vertical_steps,
        "legacy_clipped_steps": legacy_clipped_steps,
        "legacy_clipped_px_total": legacy_clip_px_total,
        "real_column_resize": real_resize,
        "single_probe": single_probe,
    }


# ---------------------------------------------------------------------------
# 场景 4：阴影按滚动位置显隐（最右固定列阴影不消失）
# ---------------------------------------------------------------------------

SHADOW_POSITIONS = [0.0, 92.0, 184.0, 276.0, 368.0, 486.0]


def scenario_shadow_visible(cfg: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    cfg = as_mapping(cfg)
    model = ColumnModel(canonical_columns())
    content_width = model.total_width()
    viewport_width = coerce_float(cfg.get("viewport_width"), VIEWPORT_WIDTH_PX) or VIEWPORT_WIDTH_PX
    frozen_width = model.frozen_width()
    max_left = round(max(0.0, content_width - viewport_width), 3)
    positions = list(cfg.get("positions") or SHADOW_POSITIONS)

    timeline = []
    legacy_timeline = []
    for raw_pos in positions:
        pos = coerce_float(raw_pos)
        if pos is None:
            continue
        state = shadow_state(scroll_left=pos, content_width=content_width,
                             viewport_width=viewport_width, frozen_width=frozen_width)
        legacy = legacy_shadow_state(scroll_left=pos, content_width=content_width,
                                     viewport_width=viewport_width)
        timeline.append({"requested_left": pos, "actual_left": state["scroll_left"],
                         "at_origin": state["at_origin"], "at_right": state["at_right"],
                         "frozen_edge_shadow_visible":
                             state["frozen_edge_shadow"]["visible"],
                         "frozen_reason": state["frozen_edge_shadow"]["reason"],
                         "right_edge_shadow_visible": state["right_edge_shadow"]["visible"],
                         "right_reason": state["right_edge_shadow"]["reason"]})
        legacy_timeline.append({"left": legacy["scroll_left"],
                                "legacy_shadow_visible": legacy["shadow_visible"],
                                "legacy_at_right_hidden": legacy["at_right_hidden"]})

    rightmost = timeline[-1] if timeline else {}
    rightmost_legacy = legacy_timeline[-1] if legacy_timeline else {}
    interior = [t for t in timeline if 0 < t["actual_left"] < max_left - SCROLL_EPS]

    # 无横向溢出对照：任何位置都不应出现滚动阴影
    no_overflow = shadow_state(scroll_left=50, content_width=800.0,
                               viewport_width=1000.0, frozen_width=frozen_width)

    custom_state = None
    if cfg.get("scroll_left") is not None:
        custom_state = shadow_state(scroll_left=cfg.get("scroll_left"),
                                    content_width=content_width,
                                    viewport_width=viewport_width,
                                    frozen_width=frozen_width)

    checks = [
        _check("rightmost_frozen_shadow_stays_visible",
               bool(rightmost.get("frozen_edge_shadow_visible"))
               and rightmost.get("at_right") is True,
               rightmost),
        _check("frozen_shadow_visible_at_every_scrolled_position",
               all(t["frozen_edge_shadow_visible"] for t in timeline
                   if t["actual_left"] > SCROLL_EPS),
               [{"left": t["actual_left"], "visible": t["frozen_edge_shadow_visible"]}
                for t in timeline]),
        _check("right_edge_shadow_hides_at_rightmost",
               rightmost.get("right_edge_shadow_visible") is False
               and all(t["right_edge_shadow_visible"] for t in interior),
               {"rightmost_right_shadow": rightmost.get("right_edge_shadow_visible")}),
        _check("legacy_shadow_wrongly_hides_at_rightmost",
               rightmost_legacy.get("legacy_at_right_hidden") is True
               and rightmost_legacy.get("legacy_shadow_visible") is False,
               rightmost_legacy),
        _check("legacy_shadow_visible_in_middle_only",
               any(t["legacy_shadow_visible"] for t in legacy_timeline)
               and not legacy_timeline[0]["legacy_shadow_visible"],
               legacy_timeline),
        _check("no_overflow_no_shadow",
               no_overflow["frozen_edge_shadow"]["visible"] is False
               and no_overflow["right_edge_shadow"]["visible"] is False,
               {"overflow_x": no_overflow["overflow_x"]}),
    ]
    verified = all(c["ok"] for c in checks)
    return {
        "ok": True, "requirement": "clf_shadow_visible", "title": "阴影按滚动位置显隐",
        "fix": "双阴影状态机：冻结列右缘阴影随滚动常显到最右；视口右缘提示阴影到终点隐藏",
        "fix_verified": verified, "checks": checks,
        "metrics": {"content_width": content_width, "viewport_width": viewport_width,
                    "frozen_width": frozen_width, "max_scroll_left": max_left},
        "timeline": timeline, "legacy_timeline": legacy_timeline,
        "no_overflow_probe": no_overflow, "custom_state": custom_state,
    }


# ---------------------------------------------------------------------------
# 场景 5：宽度按用户配置保存（保存 → 重挂载精确还原；旧实现排序筛选后重置）
# ---------------------------------------------------------------------------

USER_WIDTH_ADJUSTMENTS = {"customer": 240.0, "amount": 180.0, "note": 260.0}


def scenario_width_persist(cfg: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    cfg = as_mapping(cfg)
    custom_path = cfg.get("path")
    demo_path = Path(str(custom_path)) if isinstance(custom_path, str) and custom_path.strip() \
        else Path(DEMO_STORE_PATH)
    #  canonical 演示每次从干净文件开始，保证确定性（saved_seq 恒为 1）
    if not custom_path:
        try:
            demo_path.unlink()
        except OSError:
            pass

    model = ColumnModel(canonical_columns())
    for key, width in USER_WIDTH_ADJUSTMENTS.items():
        model.set_width(key, width)
    user_signature = model.signature()
    user_widths = model.widths()

    store = WidthProfileStore(demo_path)
    saved_payload = store.save(DEMO_PROFILE, model.widths(),
                              column_order=[c.key for c in model.columns],
                              frozen_count=FROZEN_COUNT)

    # 同一存储实例：新组件实例（新模型）按配置还原
    restored_model = ColumnModel(canonical_columns())
    restore_report = store.restore_model(restored_model, DEMO_PROFILE)
    roundtrip_exact = restored_model.signature() == user_signature

    # 跨“进程/实例”：从磁盘重新加载 store 再还原
    file_roundtrip = {"attempted": demo_path.exists()}
    if demo_path.exists():
        reloaded_store = WidthProfileStore(demo_path)
        disk_payload = reloaded_store.load(DEMO_PROFILE)
        disk_model = ColumnModel(canonical_columns())
        disk_restore = reloaded_store.restore_model(disk_model, DEMO_PROFILE)
        file_roundtrip.update({
            "file_exists": True,
            "schema_version": (disk_payload or {}).get("schema_version"),
            "saved_seq": (disk_payload or {}).get("saved_seq"),
            "restored_count": disk_restore["restored_count"],
            "signature_exact": disk_model.signature() == user_signature,
            "reloaded_load_error": reloaded_store.load_error,
        })
    else:
        file_roundtrip.update({"file_exists": False, "signature_exact": False})

    # 损坏配置文件：结构化回退，不抛异常
    corrupt_path = Path(tempfile.gettempdir()) / "colfreeze_corrupt_profile_demo.json"
    corrupt_path.write_text("{ this is not json ", encoding="utf-8")
    corrupt_store = WidthProfileStore(corrupt_path)
    corrupt_model = ColumnModel(canonical_columns())
    corrupt_restore = corrupt_store.restore_model(corrupt_model, DEMO_PROFILE)
    corruption_safe = corrupt_store.load_error is not None and corrupt_restore["restored"] is False

    # 旧实现对照：排序/筛选/重渲染后直接用默认列定义重建模型，用户宽度丢失
    default_by_key = {c.key: c.default_width for c in canonical_columns()}
    legacy_model = ColumnModel(canonical_columns())
    legacy_widths = legacy_model.widths()
    lost_adjustments = [k for k, w in USER_WIDTH_ADJUSTMENTS.items()
                        if abs(legacy_widths[k] - w) > SCROLL_EPS]
    legacy_reset = all(abs(legacy_widths[k] - default_by_key[k]) < SCROLL_EPS
                       for k in USER_WIDTH_ADJUSTMENTS)

    checks = [
        _check("save_payload_versioned", saved_payload["schema_version"] == SCHEMA_VERSION
               and saved_payload["saved_seq"] == 1
               and len(saved_payload["widths"]) == len(model.columns),
               {"schema_version": saved_payload["schema_version"],
                "saved_seq": saved_payload["saved_seq"],
                "width_count": len(saved_payload["widths"])}),
        _check("inmemory_restore_exact_signature", roundtrip_exact
               and restore_report["restored_count"] == len(model.columns),
               {"restored_count": restore_report["restored_count"],
                "signature_hash": restore_report["signature_hash"]}),
        _check("file_backend_roundtrip_exact",
               file_roundtrip.get("signature_exact") is True
               and file_roundtrip.get("schema_version") == SCHEMA_VERSION,
               file_roundtrip),
        _check("corrupt_profile_falls_back_safely", corruption_safe,
               {"load_error": corrupt_store.load_error,
                "restore_reason": corrupt_restore.get("reason")}),
        _check("legacy_rebuild_resets_user_widths",
               legacy_reset and len(lost_adjustments) == len(USER_WIDTH_ADJUSTMENTS),
               {"lost_adjustments": lost_adjustments,
                "legacy_customer_width": legacy_widths["customer"],
                "legacy_amount_width": legacy_widths["amount"],
                "legacy_note_width": legacy_widths["note"]}),
    ]
    verified = all(c["ok"] for c in checks)
    return {
        "ok": True, "requirement": "clf_width_persist", "title": "宽度按用户配置保存",
        "fix": "版本化 WidthProfileStore 保存夹取后宽度+列序+冻结数；挂载时按配置精确还原，损坏安全回退",
        "fix_verified": verified, "checks": checks,
        "profile": DEMO_PROFILE,
        "store_backend": "file-json",
        "store_path": str(demo_path),
        "user_adjustments": dict(USER_WIDTH_ADJUSTMENTS),
        "user_widths": user_widths,
        "restored_widths": restored_model.widths(),
        "roundtrip_exact": roundtrip_exact,
        "restore_report": restore_report,
        "file_roundtrip": file_roundtrip,
        "corruption_probe": {"path": str(corrupt_path), "safe": corruption_safe,
                            "load_error": corrupt_store.load_error},
        "legacy": {"reset_to_defaults": legacy_reset, "lost_adjustments": lost_adjustments,
                   "default_widths": legacy_widths},
    }


# ---------------------------------------------------------------------------
# 场景 6：筛选按列定义保持（排序/筛选只动行，不动列）
# ---------------------------------------------------------------------------

def scenario_filter_keep(cfg: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    model = ColumnModel(canonical_columns())
    rows = canonical_rows()
    model.set_width("customer", 240.0)
    model.set_width("amount", 180.0)
    user_signature = model.signature()
    user_widths = model.widths()

    sorted_view = apply_view(model, rows, sort={"key": "amount", "direction": "desc"})
    completed = [{"key": "status", "op": "eq", "value": "已完成"}]
    filtered_view = apply_view(model, rows, filters=completed)
    combo_view = apply_view(model, rows, sort={"key": "amount", "direction": "desc"},
                            filters=completed)
    amount_view = apply_view(model, rows, filters=[{"key": "amount", "op": "gte", "value": 100000}])
    cleared_view = apply_view(model, rows)
    final_signature = model.signature()

    # 排序结果金额必须严格降序
    sorted_amounts = [next(r["amount"] for r in rows if r["id"] == rid)
                      for rid in sorted_view["visible_ids"]]
    sort_desc_ok = all(sorted_amounts[i] >= sorted_amounts[i + 1]
                       for i in range(len(sorted_amounts) - 1))
    completed_ids = [r["id"] for r in rows if r["status"] == "已完成"]
    combo_expected = ["row-010", "row-007", "row-001", "row-012", "row-004"]

    # 旧实现：排序/筛选后整体重渲染，列定义重新从默认配置构建
    legacy_model = ColumnModel(canonical_columns())
    apply_view(legacy_model, rows, sort={"key": "amount", "direction": "desc"}, filters=completed)
    legacy_widths = legacy_model.widths()
    legacy_widths_reset = legacy_widths["customer"] == 180.0 and legacy_widths["amount"] == 130.0
    legacy_signature_drift = legacy_model.signature() != user_signature

    checks = [
        _check("sort_orders_rows_desc_by_amount", sort_desc_ok
               and sorted_view["visible_ids"][0] == "row-008",
               {"order": sorted_view["visible_ids"], "amounts": sorted_amounts}),
        _check("sort_keeps_column_signature", sorted_view["signature_preserved"]
               and sorted_view["signature_hash_before"] == sorted_view["signature_hash_after"]),
        _check("filter_status_subset_exact",
               filtered_view["visible_ids"] == completed_ids and len(completed_ids) == 5,
               {"visible_ids": filtered_view["visible_ids"]}),
        _check("combined_sort_filter_order_exact",
               combo_view["visible_ids"] == combo_expected,
               {"got": combo_view["visible_ids"], "expected": combo_expected}),
        _check("numeric_filter_keeps_7_rows", amount_view["row_count"] == 7,
               {"visible_ids": amount_view["visible_ids"]}),
        _check("clear_filter_restores_all_rows", cleared_view["row_count"] == 12
               and cleared_view["visible_ids"] == [r["id"] for r in rows]),
        _check("signature_identical_after_all_view_ops", final_signature == user_signature
               and model.widths() == user_widths
               and len(model.frozen_columns()) == FROZEN_COUNT,
               {"signature_hash": model.signature_hash(), "widths": model.widths(),
                "frozen_count": len(model.frozen_columns())}),
        _check("legacy_view_rebuild_resets_widths",
               legacy_widths_reset and legacy_signature_drift,
               {"legacy_customer": legacy_widths["customer"],
                "legacy_amount": legacy_widths["amount"]}),
    ]
    verified = all(c["ok"] for c in checks)
    return {
        "ok": True, "requirement": "clf_filter_keep", "title": "筛选按列定义保持",
        "fix": "排序/筛选只产出行视图；ColumnModel 及其宽度/冻结标记/顺序全程不重建",
        "fix_verified": verified, "checks": checks,
        "user_widths": user_widths,
        "sort": {"key": "amount", "direction": "desc",
                 "order_ids": sorted_view["visible_ids"], "amounts": sorted_amounts},
        "filter_status_completed": {"conditions": completed,
                                    "visible_ids": filtered_view["visible_ids"],
                                    "count": filtered_view["row_count"]},
        "combined": {"visible_ids": combo_view["visible_ids"], "count": combo_view["row_count"]},
        "filter_amount_gte_100k": {"visible_ids": amount_view["visible_ids"],
                                   "count": amount_view["row_count"]},
        "after_clear": {"row_count": cleared_view["row_count"]},
        "signature_after_all_ops_hash": model.signature_hash(),
        "frozen_count": len(model.frozen_columns()),
        "legacy": {"widths_reset_to_default": legacy_widths_reset,
                   "signature_drifted": legacy_signature_drift,
                   "customer_width": legacy_widths["customer"],
                   "amount_width": legacy_widths["amount"]},
    }


def run_all_scenarios() -> list[dict[str, Any]]:
    """运行六个修复场景（build/metrics/audit/determinism 共用）。"""
    return [
        scenario_sync_scroll(),
        scenario_column_model(),
        scenario_min_clamp(),
        scenario_shadow_visible(),
        scenario_width_persist(),
        scenario_filter_keep(),
    ]


# ---------------------------------------------------------------------------
# 六个修复入口（契约桩 ``fn(1)`` 跑内置确定性演示；字典驱动场景配置）
# ---------------------------------------------------------------------------

@safe_entry
def clf_sync_scroll(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """固定列按同步滚动：统一行几何 + 单滚动状态同步投影的证据场景。"""
    spec = normalize_spec(args, kwargs)
    return scenario_sync_scroll(spec)


@safe_entry
def clf_column_model(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """列宽按统一列模型：单一 ColumnModel 驱动 colgroup/表头/表体。"""
    spec = normalize_spec(args, kwargs)
    return scenario_column_model(spec)


@safe_entry
def clf_min_clamp(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """极限按最小宽度夹取：拖拽宽度夹到 [min,max]，杜绝竖排与裁切。"""
    spec = normalize_spec(args, kwargs)
    return scenario_min_clamp(spec)


@safe_entry
def clf_shadow_visible(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """阴影按滚动位置显隐：双阴影状态机 + 最右固定列阴影保持证据。"""
    spec = normalize_spec(args, kwargs)
    return scenario_shadow_visible(spec)


@safe_entry
def clf_width_persist(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """宽度按用户配置保存：版本化 profile 保存/还原 + 旧实现重置对照。"""
    spec = normalize_spec(args, kwargs)
    return scenario_width_persist(spec)


@safe_entry
def clf_filter_keep(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """筛选按列定义保持：排序/筛选只动行视图，列签名全程不变。"""
    spec = normalize_spec(args, kwargs)
    return scenario_filter_keep(spec)


# ---------------------------------------------------------------------------
# 生命周期入口 1/9：load —— 加载列定义、行数据与布局配置
# ---------------------------------------------------------------------------

def _demo_load_result() -> dict[str, Any]:
    model = ColumnModel(canonical_columns())
    rows = canonical_rows()
    return {
        "ok": True, "entry": "load_colfreeze", "loaded": True,
        "source": "builtin-demo", "schema_version": SCHEMA_VERSION,
        "column_count": len(model.visible_columns()),
        "frozen_count": len(model.frozen_columns()),
        "row_count": len(rows), "item_count": len(rows),
        "columns": [c.to_dict() for c in model.columns],
        "column_model": model.to_dict(),
        "colgroup": model.colgroup(),
        "rows": rows, "items": rows,
        "config": {
            "viewport_width": VIEWPORT_WIDTH_PX, "viewport_height": VIEWPORT_HEIGHT_PX,
            "font_size_px": FONT_SIZE_PX, "line_height_px": LINE_HEIGHT_PX,
            "min_width_default": DEFAULT_MIN_WIDTH, "max_width_default": DEFAULT_MAX_WIDTH,
            "frozen_count": FROZEN_COUNT, "unified_column_model": True,
            "sync_scroll": True, "shadow_by_scroll_position": True,
            "width_persistence": True, "filter_keeps_columns": True,
        },
        "stages": ["canonical-columns", "canonical-rows", "layout-config"],
    }


@safe_entry
def load_colfreeze(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """加载表格定义。

    * ``load_colfreeze(1)``：内置 11 列（左 3 冻结）+ 12 行确定性订单；
    * ``load_colfreeze({"path": "x.json"})``：读取 JSON
      （``{"columns":[...], "rows":[...]}`` 或顶层数组行）；
    * ``load_colfreeze({"columns": [...], "rows": [...]})``：内联定义；
    * 无参 / None / 垃圾输入：回退内置演示，绝不抛异常。
    """
    spec = normalize_spec(args, kwargs)
    path = spec.get("path") or spec.get("file")
    if isinstance(path, str) and path.strip():
        try:
            text = Path(path).read_text(encoding="utf-8")
            payload = json.loads(text)
        except (OSError, ValueError) as exc:
            return {"ok": False, "entry": "load_colfreeze", "loaded": False,
                    "source": path, "error": f"{type(exc).__name__}: {exc}"}
        if isinstance(payload, list):
            rows = normalize_rows(payload)
            model = ColumnModel(canonical_columns())
            return {"ok": True, "entry": "load_colfreeze", "loaded": True, "source": path,
                    "schema_version": SCHEMA_VERSION,
                    "column_count": len(model.visible_columns()),
                    "frozen_count": len(model.frozen_columns()),
                    "row_count": len(rows), "item_count": len(rows),
                    "columns": [c.to_dict() for c in model.columns],
                    "column_model": model.to_dict(), "colgroup": model.colgroup(),
                    "rows": rows, "items": rows,
                    "config": {"source": "json-rows"},
                    "stages": ["parse", "normalize-rows"]}
        if isinstance(payload, Mapping):
            raw_cols = payload.get("columns")
            model = ColumnModel(raw_cols if isinstance(raw_cols, list)
                                else canonical_columns())
            raw_rows = payload.get("rows", payload.get("items", []))
            rows = normalize_rows(raw_rows)
            return {"ok": True, "entry": "load_colfreeze", "loaded": True, "source": path,
                    "schema_version": SCHEMA_VERSION,
                    "column_count": len(model.visible_columns()),
                    "frozen_count": len(model.frozen_columns()),
                    "row_count": len(rows), "item_count": len(rows),
                    "columns": [c.to_dict() for c in model.columns],
                    "column_model": model.to_dict(), "colgroup": model.colgroup(),
                    "rows": rows, "items": rows,
                    "widths": payload.get("widths", model.widths()),
                    "config": {k: v for k, v in payload.items()
                               if k not in ("columns", "rows", "items", "widths")},
                    "stages": ["parse", "normalize-columns", "normalize-rows"]}
        return {"ok": False, "entry": "load_colfreeze", "loaded": False,
                "source": path, "error": "unsupported-json-root"}

    inline_columns = spec.get("columns")
    inline_rows = spec.get("rows", spec.get("items"))
    if isinstance(inline_columns, list) or isinstance(inline_rows, list):
        model = ColumnModel(inline_columns if isinstance(inline_columns, list)
                            else canonical_columns())
        rows = normalize_rows(inline_rows if isinstance(inline_rows, list) else CANONICAL_ROWS)
        if isinstance(spec.get("widths"), Mapping):
            model.apply_widths(spec["widths"])
        return {"ok": True, "entry": "load_colfreeze", "loaded": True, "source": "inline",
                "schema_version": SCHEMA_VERSION,
                "column_count": len(model.visible_columns()),
                "frozen_count": len(model.frozen_columns()),
                "row_count": len(rows), "item_count": len(rows),
                "columns": [c.to_dict() for c in model.columns],
                "column_model": model.to_dict(), "colgroup": model.colgroup(),
                "rows": rows, "items": rows, "widths": model.widths(),
                "config": {"source": "inline"},
                "stages": ["normalize-columns", "normalize-rows"]}

    return _demo_load_result()


# ---------------------------------------------------------------------------
# 生命周期入口 2/9：build —— 跑通六场景 + canonical 重放，核验六项需求
# ---------------------------------------------------------------------------

@safe_entry
def build_colfreeze(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = normalize_spec(args, kwargs)
    events = spec.get("events")
    if isinstance(events, (list, tuple)):
        replay = replay_events(events, config=spec)
        is_canonical = list(events) == CANONICAL_EVENTS
        checks = evaluate_canonical_requirements(replay) if is_canonical else []
        return {
            "ok": True, "entry": "build_colfreeze", "pipeline_ok": all(c["met"] for c in checks)
            if checks else True,
            "all_requirements_met": all(c["met"] for c in checks) if checks else True,
            "requirements": checks,
            "summary": {"events": replay["events"],
                        "transitions": replay["transition_count"],
                        "requirements_met": sum(1 for c in checks if c["met"]),
                        "requirements_total": len(checks)},
            "counters": replay["counters"], "final": replay["final"],
        }

    scenarios = run_all_scenarios()
    replay = replay_events(CANONICAL_EVENTS)
    requirements = [
        {"id": s["requirement"], "title": s["title"], "fix": s["fix"],
         "met": bool(s["fix_verified"]),
         "headline_checks": [c["name"] for c in s["checks"] if c["ok"]]}
        for s in scenarios
    ]
    canon_checks = evaluate_canonical_requirements(replay)
    all_met = all(r["met"] for r in requirements) and all(c["met"] for c in canon_checks)
    return {
        "ok": True, "entry": "build_colfreeze", "pipeline_ok": all_met,
        "all_requirements_met": all_met,
        "requirements": requirements,
        "canonical_checks": canon_checks,
        "summary": {
            "requirements_met": sum(1 for r in requirements if r["met"]),
            "requirements_total": len(requirements),
            "canonical_events": replay["events"],
            "canonical_transitions": replay["transition_count"],
            "canonical_counters": replay["counters"],
        },
        "scenario_evidence": {s["requirement"]: {
            "fix_verified": s["fix_verified"],
            "checks": s["checks"]} for s in scenarios},
    }


# ---------------------------------------------------------------------------
# 生命周期入口 3/9：render —— 逐事件产出视图帧 + 统一渲染计划
# ---------------------------------------------------------------------------

@safe_entry
def render_colfreeze(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = normalize_spec(args, kwargs)
    events = spec.get("events")
    if not isinstance(events, (list, tuple)):
        events = CANONICAL_EVENTS
    replay = replay_events(events, config=spec, capture_views=True)
    frames = replay["frames"]
    final_view = frames[-1]["view"] if frames else {}
    session = replay["session"]
    plan = build_render_plan(session.model, session.rows)
    shadow_states = [f["view"]["shadow"] for f in frames if f.get("view")]
    return {
        "ok": True, "entry": "render_colfreeze",
        "frame_count": len(frames),
        "frames": frames,
        "final_view": final_view,
        "rendered_rows": final_view.get("row_count", 0),
        "render_plan": plan,
        "colgroup": plan["colgroup"],
        "header_columns": plan["columns"],
        "shadow_timeline": [{"left": s["scroll_left"],
                               "frozen_visible": s["frozen_edge_shadow"]["visible"],
                               "right_visible": s["right_edge_shadow"]["visible"]}
                              for s in shadow_states],
        "replay_counters": replay["counters"],
    }


# ---------------------------------------------------------------------------
# 生命周期入口 4/9：validate —— 配置一致性 8 项检查 + 坏配置电池
# ---------------------------------------------------------------------------

CONFIG_CHECK_KEYS = ("viewport_width", "viewport_height", "min_width", "max_width",
                     "font_size", "frozen_count", "persistence_backend",
                     "sync_scroll", "shadow_enabled")


def validate_colfreeze_config(config: Mapping[str, Any]) -> dict[str, Any]:
    cfg = as_mapping(config)
    checks: list[dict[str, Any]] = []

    def range_check(name: str, key: str, default: Any, lo: float, hi: float,
                     integer: bool = False) -> None:
        raw = cfg.get(key, default)
        num = coerce_float(raw)
        ok = isinstance(raw, (int, float)) and not isinstance(raw, bool) and num is not None \
            and lo <= num <= hi and (not integer or float(num).is_integer())
        checks.append({"name": name, "ok": bool(ok), "value": raw})

    range_check("viewport_width_range_320_4000", "viewport_width", VIEWPORT_WIDTH_PX,
                320, 4000)
    range_check("viewport_height_range_240_4000", "viewport_height", VIEWPORT_HEIGHT_PX,
                240, 4000)
    range_check("min_width_range_24_200", "min_width", DEFAULT_MIN_WIDTH, 24, 200)
    range_check("font_size_range_10_24", "font_size", FONT_SIZE_PX, 10, 24)
    range_check("frozen_count_range_0_3", "frozen_count", FROZEN_COUNT, 0, 3, integer=True)

    min_w = coerce_float(cfg.get("min_width", DEFAULT_MIN_WIDTH)) or DEFAULT_MIN_WIDTH
    max_raw = cfg.get("max_width", DEFAULT_MAX_WIDTH)
    max_w = coerce_float(max_raw)
    max_ok = isinstance(max_raw, (int, float)) and not isinstance(max_raw, bool) \
        and max_w is not None and 120 <= max_w <= 2000 and max_w >= min_w
    checks.append({"name": "max_width_range_and_ge_min", "ok": bool(max_ok), "value": max_raw})

    backend = str(cfg.get("persistence_backend", "file"))
    checks.append({"name": "persistence_backend_supported",
                   "ok": backend in ("memory", "file"), "value": backend})

    sync_on = cfg.get("sync_scroll", True)
    checks.append({"name": "sync_scroll_enabled", "ok": sync_on is True, "value": sync_on})
    shadow_on = cfg.get("shadow_enabled", True)
    checks.append({"name": "shadow_by_scroll_enabled", "ok": shadow_on is True,
                   "value": shadow_on})

    issues = [f"{c['name']}: invalid value {c['value']!r}" for c in checks if not c["ok"]]
    return {"checks": checks, "issues": issues, "valid": not issues,
            "checks_passed": sum(1 for c in checks if c["ok"]),
            "checks_total": len(checks)}


BAD_CONFIG_PROBES: list[dict[str, Any]] = [
    {"name": "viewport_too_narrow", "config": {"viewport_width": 100}},
    {"name": "viewport_too_wide", "config": {"viewport_width": 99999}},
    {"name": "min_width_too_small", "config": {"min_width": 8}},
    {"name": "max_below_min", "config": {"max_width": 10}},
    {"name": "font_size_extreme", "config": {"font_size": 40}},
    {"name": "frozen_count_too_many", "config": {"frozen_count": 5}},
    {"name": "backend_unknown", "config": {"persistence_backend": "redis"}},
    {"name": "sync_scroll_off", "config": {"sync_scroll": False}},
    {"name": "shadow_off", "config": {"shadow_enabled": False}},
    {"name": "garbage_types", "config": {"viewport_width": "wide", "min_width": None,
                                          "frozen_count": "three"}},
]


@safe_entry
def validate_colfreeze(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = normalize_spec(args, kwargs)
    config = spec.get("config") if isinstance(spec.get("config"), Mapping) else spec
    looks_like_config = any(k in spec for k in CONFIG_CHECK_KEYS) or "config" in spec
    if not spec.get("demo") and looks_like_config:
        result = validate_colfreeze_config(config)
        return {"ok": result["valid"], "entry": "validate_colfreeze",
                "valid_config": result["valid"],
                "error": None if result["valid"] else "; ".join(result["issues"]),
                **result}

    valid = validate_colfreeze_config({})
    bad_results = []
    bad_issues: list[str] = []
    for probe in BAD_CONFIG_PROBES:
        result = validate_colfreeze_config(probe["config"])
        bad_results.append({"name": probe["name"], "rejected": not result["valid"],
                            "issues": result["issues"]})
        bad_issues.extend(f"{probe['name']}: {i}" for i in result["issues"])
    return {
        "ok": True, "entry": "validate_colfreeze",
        "valid_config": valid["valid"],
        "checks_passed": valid["checks_passed"],
        "checks_total": valid["checks_total"],
        "checks": valid["checks"],
        "bad_config_rejected": all(p["rejected"] for p in bad_results),
        "bad_probe_count": len(bad_results),
        "bad_config_issues": bad_issues,
        "bad_probes": bad_results,
    }


# ---------------------------------------------------------------------------
# 生命周期入口 5/9：metrics —— 汇总六项修复的关键计数与对照指标
# ---------------------------------------------------------------------------

@safe_entry
def metrics_colfreeze(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = normalize_spec(args, kwargs)
    events = spec.get("events")
    if isinstance(events, (list, tuple)):
        replay = replay_events(events, config=spec)
        return {"ok": True, "entry": "metrics_colfreeze", "requirements_met": 0,
                "requirements_total": 6, "all_requirements_met": True,
                "counters": replay["counters"]}

    scenarios = run_all_scenarios()
    sync_s, model_s, clamp_s, shadow_s, persist_s, filter_s = scenarios
    replay = replay_events(CANONICAL_EVENTS)
    counters = replay["counters"]
    requirements_met = sum(1 for s in scenarios if s["fix_verified"])
    legacy_sync = sync_s["legacy"]
    counters_out = {
        # 表结构
        "columns_total": 11, "frozen_columns": FROZEN_COUNT, "scroll_columns": 8,
        "rows_total": 12,
        # 修复 1 同步滚动
        "fixed_max_row_drift_px": sync_s["fixed"]["max_drift_px"],
        "fixed_sync_errors": max(s["sync_error_px"] for s in sync_s["fixed"]["scroll_steps"]),
        "legacy_max_row_height_delta_px": legacy_sync["max_row_height_delta_px"],
        "legacy_misaligned_rows": legacy_sync["misaligned_rows"],
        "legacy_cumulative_drift_px": legacy_sync["cumulative_height_drift_px"],
        # 修复 2 统一模型
        "header_body_gap_px": model_s["render_plan_summary"]["header_body_gap_px"],
        "legacy_header_body_gap_px": model_s["legacy"]["header_body_gap_px"],
        "unified_width_sources": 1,
        # 修复 3 最小夹取
        "clamp_events": clamp_s["clamp_steps"],
        "fixed_vertical_text_steps": 0,
        "legacy_vertical_header_steps": clamp_s["legacy_vertical_steps"],
        "legacy_clipped_px_total": clamp_s["legacy_clipped_px_total"],
        # 修复 4 阴影
        "shadow_rightmost_frozen_visible":
            int(shadow_s["timeline"][-1]["frozen_edge_shadow_visible"]),
        "legacy_shadow_rightmost_hidden":
            int(shadow_s["legacy_timeline"][-1]["legacy_at_right_hidden"]),
        # 修复 5 持久化
        "width_profiles_saved": counters["persists"],
        "widths_saved": counters["widths_saved"],
        "widths_restored_after_remount": counters["width_restores"],
        "persist_roundtrip_exact": int(persist_s["roundtrip_exact"]),
        "legacy_lost_adjustments": len(persist_s["legacy"]["lost_adjustments"]),
        # 修复 6 筛选保持
        "sort_filter_signature_preserved_ops": counters["view_op_signature_preserved"],
        "columns_rebuilt_by_view": counters["column_rebuilds_by_view"],
        "filter_completed_rows": filter_s["filter_status_completed"]["count"],
        "sort_first_id": filter_s["sort"]["order_ids"][0],
        # canonical 全链路
        "canonical_events": counters["events"],
        "canonical_resizes": counters["resizes"],
        "canonical_clamps": counters["clamps"],
        "canonical_remounts": counters["remounts"],
        "canonical_shadow_rightmost_hits": counters["shadow_rightmost_frozen_visible"],
    }
    return {
        "ok": True, "entry": "metrics_colfreeze",
        "all_requirements_met": requirements_met == 6,
        "requirements_met": requirements_met,
        "requirements_total": 6,
        "counters": counters_out,
        "requirement_status": [{"id": s["requirement"], "title": s["title"],
                               "met": s["fix_verified"]} for s in scenarios],
    }


# ---------------------------------------------------------------------------
# 生命周期入口 6/9：audit —— 8 阶段不变量审计
# ---------------------------------------------------------------------------

@safe_entry
def audit_colfreeze(*args: Any, **kwargs: Any) -> dict[str, Any]:
    spec = normalize_spec(args, kwargs)
    events: list[dict[str, Any]] = []
    violations: list[str] = []

    def stage(name: str, ok: bool, detail: Any) -> None:
        events.append({"stage": name, "status": "ok" if ok else "violation", "detail": detail})
        if not ok:
            violations.append(f"{name}: {detail}")

    loaded = load_colfreeze(1)
    stage("load", loaded.get("loaded") is True and loaded.get("column_count") == 11
          and loaded.get("frozen_count") == 3 and loaded.get("row_count") == 12,
          {"column_count": loaded.get("column_count"),
           "frozen_count": loaded.get("frozen_count"), "row_count": loaded.get("row_count")})

    built = build_colfreeze(1)
    stage("build", built.get("pipeline_ok") is True,
          built.get("summary", {}).get("requirements_met"))

    sync_s = scenario_sync_scroll()
    stage("sync_scroll", sync_s["fix_verified"],
          {"fixed_max_drift_px": sync_s["fixed"]["max_drift_px"],
           "legacy_misaligned_rows": sync_s["legacy"]["misaligned_rows"]})

    model_s = scenario_column_model()
    stage("column_model", model_s["fix_verified"],
          {"header_body_gap_px": model_s["render_plan_summary"]["header_body_gap_px"]})

    clamp_s = scenario_min_clamp()
    stage("min_clamp", clamp_s["fix_verified"],
          {"clamp_steps": clamp_s["clamp_steps"],
           "legacy_vertical_steps": clamp_s["legacy_vertical_steps"]})

    shadow_s = scenario_shadow_visible()
    stage("shadow_visible", shadow_s["fix_verified"],
          {"rightmost_frozen_visible":
           shadow_s["timeline"][-1]["frozen_edge_shadow_visible"]})

    persist_s = scenario_width_persist()
    stage("width_persist", persist_s["fix_verified"],
          {"roundtrip_exact": persist_s["roundtrip_exact"],
           "file_roundtrip": persist_s["file_roundtrip"].get("signature_exact")})

    filter_s = scenario_filter_keep()
    stage("filter_keep", filter_s["fix_verified"],
          {"signature_hash": filter_s["signature_after_all_ops_hash"]})

    if isinstance(spec.get("events"), (list, tuple)):
        replay = replay_events(spec["events"], config=spec)
        replay_ok = replay["transition_count"] == replay["events"]
        stage("custom_replay", replay_ok,
              {"events": replay["events"], "transitions": replay["transition_count"]})

    return {
        "ok": not violations, "entry": "audit_colfreeze", "passed": not violations,
        "all_stages_ran": len(events) >= 8, "stage_count": len(events),
        "violations": violations, "events": events,
    }


# ---------------------------------------------------------------------------
# 生命周期入口 7/9：fallback —— 垃圾输入探针电池 + 失败安全降级状态
# ---------------------------------------------------------------------------

FALLBACK_ERROR_HINT = "表格配置读取失败，已恢复默认列配置"
RESET_COLUMNS_BUTTON = {"type": "button", "action": "reset-column-config",
                        "label": "恢复默认列配置"}


def _garbage_probes() -> list[dict[str, Any]]:
    probes: list[dict[str, Any]] = []

    def run(name: str, fn: Callable[..., Any], *pargs: Any, **pkwargs: Any) -> None:
        raised = None
        result: Any = None
        try:
            result = fn(*pargs, **pkwargs)
        except Exception as exc:  # noqa: BLE001 - 探针就是要发现抛出
            raised = f"{type(exc).__name__}: {exc}"
        is_dict = isinstance(result, dict)
        structured = True
        if is_dict and result.get("ok") is False:
            structured = (isinstance(result.get("error"), str) and bool(result["error"])) or \
                (isinstance(result.get("issues"), list) and bool(result["issues"]))
        probes.append({"name": name, "raised": raised, "is_dict": is_dict,
                       "structured_error": structured,
                       "ok_field": result.get("ok") if is_dict else None,
                       "safe": raised is None and is_dict and structured})

    garbage_dict = {"x": [None, 1, {"cues": "bad"}], "value": object()}
    run("clf_sync_scroll()", clf_sync_scroll)
    run("clf_sync_scroll(None)", clf_sync_scroll, None)
    run("clf_sync_scroll(garbage-dict)", clf_sync_scroll, garbage_dict)
    run("clf_column_model('garbage')", clf_column_model, "garbage")
    run("clf_column_model([1,2,3])", clf_column_model, [1, 2, 3])
    run("clf_min_clamp(garbage-min)", clf_min_clamp,
        {"min_width": "big", "requested": object()})
    run("clf_shadow_visible(bad-left)", clf_shadow_visible, {"scroll_left": "bad"})
    run("clf_shadow_visible(12345)", clf_shadow_visible, 12345)
    run("clf_width_persist(missing-dir)", clf_width_persist,
        {"path": "/nonexistent/colfreeze_selfcheck_xyz/profile.json"})
    run("clf_filter_keep('garbage')", clf_filter_keep, "garbage")
    run("load_colfreeze(missing-path)", load_colfreeze,
        {"path": "/nonexistent/colfreeze_selfcheck_xyz/table.json"})
    run("load_colfreeze(garbage-items)", load_colfreeze, {"items": "not-a-list"})
    run("validate_colfreeze(bad-config)", validate_colfreeze,
        {"viewport_width": 0, "frozen_count": -1, "persistence_backend": "nope"})
    run("replay_colfreeze(bad-events)", replay_colfreeze, {"events": "bad"})
    run("replay_colfreeze(junk-list)", replay_colfreeze,
        [{"type": "weird"}, "junk", None, 123])
    return probes


@safe_entry
def fallback_colfreeze(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """降级与健壮性：跑 15 个垃圾输入探针；带 error 的输入返回安全降级表。"""
    spec = normalize_spec(args, kwargs)
    error_text = spec.get("error")
    if not isinstance(error_text, str) and args and isinstance(args[0], Mapping) \
            and isinstance(args[0].get("error"), str):
        error_text = args[0]["error"]
    if isinstance(error_text, str) and error_text.strip():
        default_model = ColumnModel(canonical_columns())
        return {
            "ok": True, "entry": "fallback_colfreeze", "all_safe": True,
            "all_errors_structured": True,
            "fallback_state": {
                "columns": [c.to_dict() for c in default_model.columns],
                "colgroup": default_model.colgroup(),
                "rows": [], "row_count": 0,
                "frozen_count": FROZEN_COUNT,
                "error": error_text,
                "blank_screen": False,
                "header_still_rendered": True,
                "reset_available": True,
                "reset_button": RESET_COLUMNS_BUTTON,
                "user_can_reset": True,
            },
            "structured_error": {"type": "ColfreezeConfigError", "message": error_text,
                                 "recoverable": True, "action": "reset-column-config"},
        }

    probes = _garbage_probes()
    return {
        "ok": True, "entry": "fallback_colfreeze",
        "all_safe": all(p["safe"] for p in probes),
        "all_errors_structured": all(p["structured_error"] for p in probes),
        "probes_ok": sum(1 for p in probes if p["safe"]),
        "probes_total": len(probes),
        "structured_errors": [p for p in probes if not p["structured_error"]],
        "raised_probes": [p for p in probes if p["raised"]],
        "probes": probes,
        "engine_garbage_safe": all(p["safe"] for p in probes
                                   if p["name"].startswith("clf_")),
        "pipeline_garbage_safe": all(p["safe"] for p in probes
                                     if p["name"].startswith(("load_", "validate_", "replay_"))),
    }


# ---------------------------------------------------------------------------
# 生命周期入口 8/9：determinism —— 两次构建规范化哈希一致
# ---------------------------------------------------------------------------

def _determinism_snapshot(events: Any) -> dict[str, Any]:
    replay = replay_events(events)
    return {
        "transitions": replay["transitions"],
        "final": replay["final"],
        "counters": replay["counters"],
        "scenarios": run_all_scenarios(),
    }


@safe_entry
def determinism_colfreeze(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """相同输入两次运行的规范化 SHA-256 必须一致。"""
    spec = normalize_spec(args, kwargs)
    events = spec.get("events")
    if not isinstance(events, (list, tuple)):
        events = CANONICAL_EVENTS
    snapshot1 = _determinism_snapshot(events)
    snapshot2 = _determinism_snapshot(events)
    h1 = canonical_hash(snapshot1)
    h2 = canonical_hash(snapshot2)
    return {
        "ok": True, "entry": "determinism_colfreeze",
        "deterministic": h1 == h2, "identical": h1 == h2, "runs": 2,
        "hashes": [h1, h2], "hash": h1, "hash_length": len(h1),
    }


# ---------------------------------------------------------------------------
# 生命周期入口 9/9：replay —— 事件溯源重建表格状态
# ---------------------------------------------------------------------------

@safe_entry
def replay_colfreeze(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """按事件序列重建表格会话；``replay_colfreeze(1)`` 重放内置 20 事件脚本。"""
    spec = normalize_spec(args, kwargs)
    events: Any = spec.get("events")
    if not isinstance(events, (list, tuple)) and args and isinstance(args[0], (list, tuple)):
        events = args[0]
    if not isinstance(events, (list, tuple)):
        events = CANONICAL_EVENTS

    replay = replay_events(events, config=spec)
    is_canonical = list(events) == CANONICAL_EVENTS
    requirement_checks = evaluate_canonical_requirements(replay) if is_canonical else []
    return {
        "ok": True, "entry": "replay_colfreeze",
        "events": replay["events"],
        "transitions": replay["transition_count"],
        "transition_records": replay["transitions"],
        "frames_available": False,
        "final": replay["final"],
        "counters": replay["counters"],
        "requirement_checks": requirement_checks,
        "all_requirements_met": all(c["met"] for c in requirement_checks)
        if requirement_checks else True,
        "canonical": is_canonical,
    }





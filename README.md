# pairwise-table-column-freeze

## 领域

应用开发

## 主题

表格列宽与固定列

## 说明

左侧三列固定表格的六类缺陷修复：固定列按同步滚动、列宽按统一列模型、
极限按最小宽度夹取、阴影按滚动位置显隐、宽度按用户配置保存、筛选按
列定义保持。

## 目录

- `web/__init__.py`
- `web/colfreeze.py`：核心模块，实现 15 个入口（6 个 `clf_*` 修复场景
  入口 + load/build/render/validate/metrics/audit/fallback/determinism/
  replay 9 个生命周期入口），纯标准库、确定性、对任意垃圾入参容错。
- `tests/test_colfreeze.py`：题目自带的 15 个参数化契约用例
  （`fn(1)` 返回非 None）。
- `tests/test_colfreeze_behavior.py`：补充行为测试，对六项修复的
  确定性证据与引擎 API 做真实断言（84 个用例全部通过）。
- `conftest.py`：把仓库根目录加入 `sys.path`。

## 实现要点（与六条修复一一对应）

1. `clf_sync_scroll` —— 单一 `TableLayout` 行几何模型，冻结窗格与滚动
   窗格共享同一份行高/行顶；`ScrollSync` 维护唯一 `scroll_top/left`
   并同步投影。修复后 12 行对齐误差恒为 0；旧的双独立表对照出现
   最大 20px 行高差、10/12 行错位、累计 80px 漂移。
2. `clf_column_model` —— `ColumnModel` 是列宽唯一真相源，
   `colgroup`/表头/表体/拖拽全部读写同一 `Column.width`；拖拽后
   表头与表体宽度差为 0（旧“只改表头”对照留下 80px 空白缝）。
3. `clf_min_clamp` —— `clamp_column_width` 把每次拖拽夹到
   `[min_width, max_width]`；极端请求序列 `[220…-8]` 全部停在
   最小宽，表头不竖排、内容不裁切（旧裸宽度出现 4 步一字一行、
   累计 140px 裁切）。
4. `clf_shadow_visible` —— 双阴影状态机：固定列右缘阴影在发生横向
   滚动后常显并保持到最右；视口右缘“更多列”阴影到终点才隐藏。
   旧实现的严格中段开关在最右错误移除固定列阴影。
5. `clf_width_persist` —— `WidthProfileStore` 版本化保存夹取后的
   宽度、列顺序与冻结列数（内存/JSON 原子写，损坏回退），重挂载后
   11 列签名精确还原；旧实现排序/筛选后重建默认列，3 个调宽丢失。
6. `clf_filter_keep` —— `sort_rows/filter_rows/apply_view` 只产出行
   视图，绝不重建 `ColumnModel`；排序/筛选/清除前后列签名与用户宽度
   完全一致（canonical 脚本 20 事件重放验证）。

## 运行

```bash
python -m pytest -q
```

预期：`15` 个契约用例 + `tests/test_colfreeze_behavior.py` 共 84 个
用例全部通过。

独立行为自检（不依赖 pytest，纯标准库）：

```bash
python3 /home/zhangfeng/feedback/colfreeze_selfcheck/behavior_check.py
```

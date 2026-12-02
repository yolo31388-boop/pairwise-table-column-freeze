"""表格列宽与固定列：六项修复的仓库内行为测试。

在 ``tests/test_colfreeze.py`` 的 15 个契约用例（``fn(1) is not None``）
之外，这里对 ``web.colfreeze`` 的确定性演示证据与核心引擎做真实断言，
逐条对应题目给出的六项修复纲领：

固定列按同步滚动 / 列宽按统一列模型 / 极限按最小宽度夹取 /
阴影按滚动位置显隐 / 宽度按用户配置保存 / 筛选按列定义保持。

运行：``python -m pytest -q``
"""

import json

import pytest

import web.colfreeze as mod


ENTRIES = [
    "clf_sync_scroll", "clf_column_model", "clf_min_clamp",
    "clf_shadow_visible", "clf_width_persist", "clf_filter_keep",
    "load_colfreeze", "build_colfreeze", "render_colfreeze",
    "validate_colfreeze", "metrics_colfreeze", "audit_colfreeze",
    "fallback_colfreeze", "determinism_colfreeze", "replay_colfreeze",
]

GARBAGE = {"x": [None, 1, {"cues": "bad"}], "value": object()}


# ---------------------------------------------------------------------------
# 0. 契约健壮性
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", ENTRIES)
def test_all_entries_demo_return_ok_dict(name):
    result = getattr(mod, name)(1)
    assert isinstance(result, dict)
    assert result.get("ok") is True


@pytest.mark.parametrize("name", ENTRIES)
def test_all_entries_tolerate_empty_none_and_garbage(name):
    fn = getattr(mod, name)
    assert isinstance(fn(), dict)
    assert isinstance(fn(None), dict)
    assert isinstance(fn(GARBAGE), dict)
    assert isinstance(fn("garbage"), dict)
    assert isinstance(fn([1, 2, 3]), dict)


def test_original_contract_cases_still_pass():
    # 与 tests/test_colfreeze.py 的 15 个参数化契约同源
    for name in ENTRIES:
        assert getattr(mod, name)(1) is not None


# ---------------------------------------------------------------------------
# 1. 固定列按同步滚动
# ---------------------------------------------------------------------------

def test_sync_scroll_fixed_pane_has_zero_row_drift():
    r = mod.clf_sync_scroll(1)
    assert r["ok"] is True and r["fix_verified"] is True
    fixed = r["fixed"]
    assert fixed["shared_row_model"] is True
    assert fixed["row_count"] == 12
    assert fixed["header_height"] == 40.0
    assert fixed["content_height"] == 724.0
    assert fixed["row_heights_px"] == [57.0] * 12
    assert fixed["max_drift_px"] == 0.0
    assert fixed["mismatched_rows"] == 0
    assert fixed["frozen_pane_width_px"] == 430.0
    assert fixed["max_scroll_left_px"] == 486.0
    assert fixed["max_scroll_top_px"] == 244.0
    assert len(fixed["scroll_steps"]) == 5
    assert all(s["max_row_drift_px"] == 0.0 for s in fixed["scroll_steps"])
    assert all(s["sync_error_px"] == 0.0 for s in fixed["scroll_steps"])
    # 最末一步到达双向最大滚动，投影变换非零但对齐误差仍为 0
    last = fixed["scroll_steps"][-1]
    assert last["left"] == 486.0 and last["top"] == 244.0
    assert "translateY(-244.000px)" in last["frozen_transform"]


def test_sync_scroll_legacy_independent_panes_drift():
    r = mod.clf_sync_scroll(1)
    legacy = r["legacy"]
    assert legacy["shared_row_model"] is False
    assert legacy["max_row_height_delta_px"] == 20.0
    assert legacy["max_top_drift_px"] == 80.0
    assert legacy["cumulative_height_drift_px"] == 80.0
    assert legacy["misaligned_rows"] == 10
    assert legacy["rows_total"] == 12
    by_id = {d["row_id"]: d for d in legacy["row_deltas"]}
    # 17 字客户名在旧冻结表（宽 132）里折成 3 行，滚动窗格只有 2 行
    assert by_id["row-003"]["height_delta"] == 20.0
    # 错位沿行向下累积：最后一行行顶相差 80px
    assert by_id["row-012"]["top_delta"] == 80.0
    # 旧硬编码冻结宽度与统一模型不一致
    assert legacy["frozen_width_map"]["customer"] == 132.0


def test_sync_scroll_engine_alignment_report_invariant():
    model = mod.ColumnModel(mod.canonical_columns())
    layout = mod.TableLayout(model, mod.canonical_rows())
    report = layout.alignment_report()
    assert report["shared_row_model"] is True
    assert report["max_drift_px"] == 0.0
    assert report["mismatched_rows"] == 0
    projection = layout.pane_projection()
    assert projection["frozen_width"] == 430.0
    assert len(projection["frozen_pane"]["rows"]) == 12
    assert len(projection["scroll_pane"]["rows"]) == 12


# ---------------------------------------------------------------------------
# 2. 列宽按统一列模型
# ---------------------------------------------------------------------------

def test_column_model_drag_propagates_to_header_and_body():
    r = mod.clf_column_model(1)
    assert r["fix_verified"] is True
    summary = r["render_plan_summary"]
    assert summary["header_body_gap_px"] == 0.0
    assert summary["total_width"] == 1596.0
    assert summary["header_widths"]["note"] == 300.0
    assert summary["colgroup_widths"]["note"] == 300.0
    assert summary["first_body_row_widths"]["note"] == 300.0
    assert summary["header_widths"] == summary["colgroup_widths"]
    assert r["model_widths_after_drag"]["customer"] == 210.0
    assert r["model_widths_after_drag"]["note"] == 300.0


def test_column_model_legacy_header_only_drag_leaves_seam():
    r = mod.clf_column_model(1)
    legacy = r["legacy"]
    assert legacy["header_body_gap_px"] == 80.0
    assert legacy["blank_seam_px"] == 80.0
    assert legacy["body_widths"]["note"] == 220.0          # 表体仍是旧宽
    assert legacy["header_widths"]["note"] == 300.0         # 只有表头被拖
    assert legacy["body_stale_columns"] == ["note"]
    assert legacy["root_cause"] == "drag-handler-updated-header-dom-only"


def test_column_model_is_single_source_for_render_plan():
    model = mod.ColumnModel(mod.canonical_columns())
    model.set_width("amount", 200)
    plan = mod.build_render_plan(model, mod.canonical_rows())
    colgroup = {c["key"]: c["width"] for c in plan["colgroup"]}
    header = {c["key"]: c["width"] for c in plan["columns"]}
    first_body = {c["key"]: c["width"] for c in plan["body_rows"][0]["cells"]}
    assert colgroup["amount"] == header["amount"] == first_body["amount"] == 200.0
    assert plan["alignment"]["max_drift_px"] == 0.0


def test_column_model_signature_detects_width_change():
    model = mod.ColumnModel(mod.canonical_columns())
    h1 = model.signature_hash()
    model.set_width("score", 140)
    assert model.signature_hash() != h1
    model.reset_widths()
    assert model.signature_hash() == h1


# ---------------------------------------------------------------------------
# 3. 极限按最小宽度夹取
# ---------------------------------------------------------------------------

def test_min_clamp_battery_clamps_and_never_vertical():
    r = mod.clf_min_clamp(1)
    assert r["fix_verified"] is True
    applied = [b["applied_px"] for b in r["battery"]]
    assert applied == [220.0, 160.0, 120.0, 100.0, 88.0,
                       88.0, 88.0, 88.0, 88.0, 88.0]
    assert r["clamp_steps"] == 5
    assert all(b["vertical_text_fixed"] is False for b in r["battery"])
    assert all(b["clipped_px_fixed"] == 0.0 for b in r["battery"])
    assert r["fixed_max_header_lines"] == 2


def test_min_clamp_legacy_extreme_widths_go_vertical_and_clip():
    r = mod.clf_min_clamp(1)
    assert r["legacy_vertical_steps"] == 4
    assert r["legacy_clipped_steps"] == 5
    assert r["legacy_clipped_px_total"] == 140.0
    vertical_steps = [b for b in r["battery"] if b["vertical_text_legacy"]]
    assert [b["requested_px"] for b in vertical_steps] == [32.0, 12.0, 4.0, -8.0]
    # 真实列 follow_up（min=110）拖到 12 被夹到 110
    real = r["real_column_resize"]
    assert real["key"] == "follow_up"
    assert real["requested"] == 12.0
    assert real["applied"] == 110.0
    assert real["clamped"] is True


def test_clamp_column_width_unit_cases():
    assert mod.clamp_column_width(-5, 88, 480) == 88.0
    assert mod.clamp_column_width(0, 88, 480) == 88.0
    assert mod.clamp_column_width(9999, 72, 480) == 480.0
    assert mod.clamp_column_width(120, 88, 480) == 120.0
    assert mod.clamp_column_width("abc") == mod.DEFAULT_MIN_WIDTH
    assert mod.clamp_column_width(object()) == mod.DEFAULT_MIN_WIDTH
    assert mod.clamp_column_width(None, 80, 200) == 80.0


def test_wrap_lines_vertical_at_tiny_width():
    vertical = mod.wrap_lines("最近跟进时间", 12)
    assert mod.is_vertical_text(vertical) is True
    assert len(vertical) == 6
    normal = mod.wrap_lines("最近跟进时间", 88)
    assert mod.is_vertical_text(normal) is False
    assert len(normal) == 2


def test_min_clamp_custom_min_config():
    r = mod.clf_min_clamp({"min_width": 120})
    assert r["ok"] is True and r["fix_verified"] is True
    assert all(b["applied_px"] >= 120.0 for b in r["battery"])
    assert r["single_probe"] is None  # 未传 requested 时不产生单探针
    # 显式单探针：请求 10 被自定义最小宽 120 夹取
    r2 = mod.clf_min_clamp({"min_width": 120, "requested": 10})
    assert r2["single_probe"]["requested"] == 10
    assert r2["single_probe"]["applied"] == 120.0


# ---------------------------------------------------------------------------
# 4. 阴影按滚动位置显隐
# ---------------------------------------------------------------------------

def test_shadow_timeline_rightmost_frozen_stays_visible():
    r = mod.clf_shadow_visible(1)
    assert r["fix_verified"] is True
    assert r["metrics"] == {"content_width": 1486.0, "viewport_width": 1000.0,
                            "frozen_width": 430.0, "max_scroll_left": 486.0}
    frozen_flags = [t["frozen_edge_shadow_visible"] for t in r["timeline"]]
    right_flags = [t["right_edge_shadow_visible"] for t in r["timeline"]]
    assert frozen_flags == [False, True, True, True, True, True]
    assert right_flags == [True, True, True, True, True, False]
    rightmost = r["timeline"][-1]
    assert rightmost["actual_left"] == 486.0
    assert rightmost["at_right"] is True
    assert rightmost["frozen_edge_shadow_visible"] is True
    assert rightmost["right_edge_shadow_visible"] is False


def test_shadow_legacy_hides_at_rightmost_bug_reproduced():
    r = mod.clf_shadow_visible(1)
    legacy_flags = [t["legacy_shadow_visible"] for t in r["legacy_timeline"]]
    assert legacy_flags == [False, True, True, True, True, False]
    assert r["legacy_timeline"][-1]["legacy_at_right_hidden"] is True
    assert r["legacy_timeline"][1]["legacy_shadow_visible"] is True


def test_shadow_no_overflow_and_custom_position():
    r = mod.clf_shadow_visible(1)
    no_overflow = r["no_overflow_probe"]
    assert no_overflow["overflow_x"] is False
    assert no_overflow["frozen_edge_shadow"]["visible"] is False
    assert no_overflow["right_edge_shadow"]["visible"] is False

    state = mod.shadow_state(scroll_left=486, content_width=1486, viewport_width=1000,
                             frozen_width=430)
    assert state["at_right"] is True
    assert state["frozen_edge_shadow"]["visible"] is True
    assert state["right_edge_shadow"]["visible"] is False
    # 越界滚动值被夹回
    clamped = mod.shadow_state(scroll_left=9999, content_width=1486, viewport_width=1000)
    assert clamped["scroll_left"] == 486.0


# ---------------------------------------------------------------------------
# 5. 宽度按用户配置保存
# ---------------------------------------------------------------------------

def test_width_persist_demo_roundtrip_and_legacy_reset():
    r = mod.clf_width_persist(1)
    assert r["fix_verified"] is True
    assert r["roundtrip_exact"] is True
    assert r["restored_widths"]["customer"] == 240.0
    assert r["restored_widths"]["amount"] == 180.0
    assert r["restored_widths"]["note"] == 260.0
    file_rt = r["file_roundtrip"]
    assert file_rt["file_exists"] is True
    assert file_rt["schema_version"] == mod.SCHEMA_VERSION
    assert file_rt["saved_seq"] == 1
    assert file_rt["restored_count"] == 11
    assert file_rt["signature_exact"] is True
    assert r["corruption_probe"]["safe"] is True
    assert r["legacy"]["lost_adjustments"] == ["customer", "amount", "note"]
    assert r["legacy"]["default_widths"]["customer"] == 180.0


def test_width_store_file_roundtrip_with_tmp_path(tmp_path):
    path = tmp_path / "widths.json"
    store = mod.WidthProfileStore(path)
    model = mod.ColumnModel(mod.canonical_columns())
    model.set_width("customer", 250)
    model.set_width("note", 300)
    payload = store.save("test-profile", model.widths(),
                        column_order=[c.key for c in model.columns])
    assert path.exists()
    assert payload["schema_version"] == 1

    reloaded = mod.WidthProfileStore(path)
    assert reloaded.load("test-profile")["widths"]["customer"] == 250.0
    fresh = mod.ColumnModel(mod.canonical_columns())
    report = reloaded.restore_model(fresh, "test-profile")
    assert report["restored"] is True
    assert fresh.widths()["customer"] == 250.0
    assert fresh.widths()["note"] == 300.0
    assert fresh.signature() == model.signature()


def test_width_store_corrupt_file_falls_back(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text("not json at all", encoding="utf-8")
    store = mod.WidthProfileStore(path)
    assert store.load_error is not None
    report = store.restore_model(mod.ColumnModel(mod.canonical_columns()), "p")
    assert report["restored"] is False


def test_width_persist_entry_honors_path(tmp_path):
    path = tmp_path / "entry-widths.json"
    r = mod.clf_width_persist({"path": str(path)})
    assert r["ok"] is True and r["fix_verified"] is True
    assert path.exists()
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["profiles"][mod.DEMO_PROFILE]["widths"]["customer"] == 240.0


# ---------------------------------------------------------------------------
# 6. 筛选按列定义保持
# ---------------------------------------------------------------------------

def test_filter_keep_sort_order_and_signature():
    r = mod.clf_filter_keep(1)
    assert r["fix_verified"] is True
    assert r["sort"]["order_ids"] == [
        "row-008", "row-003", "row-010", "row-005", "row-007",
        "row-001", "row-012", "row-009", "row-002", "row-006",
        "row-011", "row-004"]
    amounts = r["sort"]["amounts"]
    assert all(amounts[i] >= amounts[i + 1] for i in range(len(amounts) - 1))
    assert r["sort"]["order_ids"][0] == "row-008"  # 410000 最大


def test_filter_keep_status_and_combined():
    r = mod.clf_filter_keep(1)
    assert r["filter_status_completed"]["visible_ids"] == [
        "row-001", "row-004", "row-007", "row-010", "row-012"]
    assert r["filter_status_completed"]["count"] == 5
    assert r["combined"]["visible_ids"] == [
        "row-010", "row-007", "row-001", "row-012", "row-004"]
    assert r["filter_amount_gte_100k"]["count"] == 7
    assert r["after_clear"]["row_count"] == 12
    # 所有视图操作后列签名与“用户调宽后的模型”完全一致
    assert r["frozen_count"] == 3
    assert r["user_widths"]["customer"] == 240.0
    assert r["user_widths"]["amount"] == 180.0
    expected_model = mod.ColumnModel(mod.canonical_columns())
    expected_model.set_width("customer", 240.0)
    expected_model.set_width("amount", 180.0)
    assert r["signature_after_all_ops_hash"] == expected_model.signature_hash()
    # 旧实现重建默认列 -> 宽度回落
    assert r["legacy"]["widths_reset_to_default"] is True
    assert r["legacy"]["customer_width"] == 180.0
    assert r["legacy"]["amount_width"] == 130.0


def test_view_operations_never_rebuild_model():
    model = mod.ColumnModel(mod.canonical_columns())
    model.set_width("customer", 240)
    signature = model.signature()
    view = mod.apply_view(
        model, mod.canonical_rows(),
        sort={"key": "amount", "direction": "desc"},
        filters=[{"key": "status", "op": "eq", "value": "已完成"}])
    assert view["signature_preserved"] is True
    assert view["columns_rebuilt"] is False
    assert model.signature() == signature
    assert len(model.frozen_columns()) == 3


def test_sort_filter_helpers_direct():
    rows = [{"id": "a", "n": 2}, {"id": "b", "n": 1}, {"id": "c", "n": 3},
            {"id": "d", "n": None}]
    assert [r["id"] for r in mod.sort_rows(rows, "n", "desc")] == ["c", "a", "b", "d"]
    assert [r["id"] for r in mod.filter_rows(rows, [{"key": "n", "op": "gte", "value": 2}])] == [
        "a", "c"]
    assert [r["id"] for r in mod.filter_rows(rows, [{"key": "id", "op": "in", "value": ["a", "c"]}])] == [
        "a", "c"]
    assert mod.filter_rows(rows, "bad") == mod.normalize_rows(rows)


# ---------------------------------------------------------------------------
# 生命周期流水线
# ---------------------------------------------------------------------------

def test_load_demo_bundle():
    r = mod.load_colfreeze(1)
    assert r["ok"] is True and r["loaded"] is True and r["source"] == "builtin-demo"
    assert r["column_count"] == 11
    assert r["frozen_count"] == 3
    assert r["row_count"] == 12
    frozen_keys = [c["key"] for c in r["columns"] if c["fixed"] == "left"]
    assert frozen_keys == ["order_id", "customer", "status"]
    assert r["config"]["unified_column_model"] is True


def test_load_json_rows_file(tmp_path):
    path = tmp_path / "rows.json"
    path.write_text(json.dumps([{"id": "z1", "v": 1}, {"id": "z2", "v": 2}]),
                    encoding="utf-8")
    r = mod.load_colfreeze({"path": str(path)})
    assert r["ok"] is True and r["row_count"] == 2
    assert [row["id"] for row in r["rows"]] == ["z1", "z2"]


def test_load_missing_path_is_structured_error():
    r = mod.load_colfreeze({"path": "/nonexistent/colfreeze_no_such_file.json"})
    assert r["ok"] is False and isinstance(r["error"], str) and r["error"]


def test_build_runs_all_six_requirements_and_canonical_replay():
    r = mod.build_colfreeze(1)
    assert r["ok"] is True
    assert r["all_requirements_met"] is True
    assert r["summary"]["requirements_met"] == 6
    assert r["summary"]["requirements_total"] == 6
    assert r["summary"]["canonical_events"] == 20
    assert r["summary"]["canonical_transitions"] == 20
    assert all(c["met"] for c in r["canonical_checks"])
    assert [req["id"] for req in r["requirements"]] == [
        "clf_sync_scroll", "clf_column_model", "clf_min_clamp",
        "clf_shadow_visible", "clf_width_persist", "clf_filter_keep"]


def test_render_produces_20_frames_and_unified_plan():
    r = mod.render_colfreeze(1)
    assert r["frame_count"] == 20
    assert r["rendered_rows"] == 12
    assert len(r["render_plan"]["columns"]) == 11
    assert r["render_plan"]["row_count"] == 12
    widths = {c["key"]: c["width"] for c in r["render_plan"]["colgroup"]}
    # canonical 脚本中的用户调宽经持久化+重挂载后仍在最终渲染计划里
    assert widths["customer"] == 240.0
    assert widths["amount"] == 180.0
    assert widths["note"] == 260.0
    assert widths["follow_up"] == 110.0   # 12px 请求被最小宽 110 夹取
    assert widths["order_id"] == 150.0
    # 最右滚动帧：固定列阴影可见、右缘提示阴影隐藏
    right_frames = [t for t in r["shadow_timeline"] if t["left"] == 596.0]
    assert right_frames and all(t["frozen_visible"] is True for t in right_frames)
    assert all(t["right_visible"] is False for t in right_frames)


def test_validate_default_and_bad_probe_battery():
    r = mod.validate_colfreeze(1)
    assert r["checks_passed"] == r["checks_total"] == 9
    assert r["valid_config"] is True
    assert r["bad_config_rejected"] is True
    assert r["bad_probe_count"] == 10
    assert all(p["rejected"] for p in r["bad_probes"])
    assert len(r["bad_config_issues"]) >= 10


def test_validate_custom_config():
    ok = mod.validate_colfreeze({"viewport_width": 1200, "frozen_count": 3,
                                 "persistence_backend": "file"})
    assert ok["ok"] is True and ok["checks_passed"] == 9
    bad = mod.validate_colfreeze({"viewport_width": 10, "frozen_count": 9})
    assert bad["ok"] is False and bad["issues"]


def test_metrics_aggregates_headline_counters():
    r = mod.metrics_colfreeze(1)
    assert r["all_requirements_met"] is True
    assert r["requirements_met"] == 6 and r["requirements_total"] == 6
    c = r["counters"]
    assert c["columns_total"] == 11 and c["frozen_columns"] == 3 and c["rows_total"] == 12
    assert c["fixed_max_row_drift_px"] == 0.0
    assert c["legacy_misaligned_rows"] == 10
    assert c["legacy_cumulative_drift_px"] == 80.0
    assert c["header_body_gap_px"] == 0.0
    assert c["legacy_header_body_gap_px"] == 80.0
    assert c["clamp_events"] == 5
    assert c["legacy_vertical_header_steps"] == 4
    assert c["legacy_clipped_px_total"] == 140.0
    assert c["shadow_rightmost_frozen_visible"] == 1
    assert c["legacy_shadow_rightmost_hidden"] == 1
    assert c["widths_restored_after_remount"] == 11
    assert c["legacy_lost_adjustments"] == 3
    assert c["columns_rebuilt_by_view"] == 0
    assert c["filter_completed_rows"] == 5
    assert c["sort_first_id"] == "row-008"
    assert c["canonical_events"] == 20


def test_audit_eight_stages_all_ok():
    r = mod.audit_colfreeze(1)
    assert r["ok"] is True and r["passed"] is True
    assert r["stage_count"] == 8
    assert r["violations"] == []
    assert all(e["status"] == "ok" for e in r["events"])
    assert [e["stage"] for e in r["events"]] == [
        "load", "build", "sync_scroll", "column_model", "min_clamp",
        "shadow_visible", "width_persist", "filter_keep"]


def test_fallback_probe_battery_all_safe():
    r = mod.fallback_colfreeze(1)
    assert r["all_safe"] is True
    assert r["probes_total"] == 15
    assert r["probes_ok"] == 15
    assert r["raised_probes"] == []
    assert r["engine_garbage_safe"] is True
    assert r["pipeline_garbage_safe"] is True


def test_fallback_error_state_is_structured_and_recoverable():
    r = mod.fallback_colfreeze({"error": "配置文件损坏"})
    assert r["ok"] is True
    state = r["fallback_state"]
    assert state["blank_screen"] is False
    assert state["header_still_rendered"] is True
    assert state["row_count"] == 0
    assert len(state["columns"]) == 11
    assert state["reset_button"]["action"] == "reset-column-config"
    assert r["structured_error"]["recoverable"] is True


def test_determinism_hashes_identical():
    r = mod.determinism_colfreeze(1)
    assert r["deterministic"] is True
    assert r["hashes"][0] == r["hashes"][1]
    assert len(r["hash"]) == 64


def test_replay_canonical_script():
    r = mod.replay_colfreeze(1)
    assert r["canonical"] is True
    assert r["events"] == 20
    assert r["transitions"] == 20
    assert len(r["transition_records"]) == 20
    assert r["all_requirements_met"] is True
    assert len(r["requirement_checks"]) == 6
    assert all(c["met"] for c in r["requirement_checks"])
    assert r["final"]["alignment_max_drift_px"] == 0.0
    assert r["final"]["counters"]["column_rebuilds_by_view"] == 0


def test_replay_tolerates_junk_events():
    r = mod.replay_colfreeze([{"type": "weird"}, "junk", None, 123])
    assert isinstance(r, dict) and r["events"] == 4
    assert r["transitions"] == 4
    assert r["counters"]["unknown_events"] >= 3


def test_canonical_hash_stable():
    assert mod.canonical_hash({"b": 1, "a": [1, 2]}) == \
        mod.canonical_hash({"a": [1, 2], "b": 1})
    assert len(mod.canonical_hash("x")) == 64

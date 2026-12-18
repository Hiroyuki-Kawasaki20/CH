# -*- coding: utf-8 -*-
"""人工データ: 2026-12-04の比較資料と同じ便・入車時刻の混載。"""

import json
from types import SimpleNamespace

import pandas as pd
import pytest

from src.models.constants import DEFAULT_HEIGHT_CAP, PROC_MAIN, PROC_OVERFLOW, PROC_RELIEF
from src.services.bin_time_rules import build_bin_time_map, unit_floor_deadline
from src.services import process_assigner
from src.services.process_assigner import (
    _adjust_start_for_breaks,
    _calc_work_end_with_breaks,
    _relief_break_times,
    _time_to_seconds,
    assign_processes_by_arrival_time,
    compute_proc_details,
)
from src.services.sorter import build_all_mountain_details, run_pipeline
from src.services.scheduler import _mountain_context


class _DataManager:
    def __init__(self, data):
        self.data = data

    def filter_shipments(self, selections):
        return self.data.copy()


def _case():
    master = pd.DataFrame([
        ("高岡", "01", "21:35", ""),
        ("高岡", "02", "06:45", "1"),
        ("高岡", "03", "11:03", ""),
        ("高岡", "04", "16:45", "1"),
        ("織機-28", "01", "23:35", ""),
        ("織機-28", "02", "01:00", ""),
        ("織機-28", "03", "08:30", ""),
        ("織機-28", "04", "10:30", ""),
        ("織機-28", "05", "12:30", ""),
        ("織機-28", "06", "15:05", ""),
        ("織機-28", "07", "18:15", ""),
        ("織機-28", "08", "20:35", ""),
    ], columns=["OData_納入先", "NONYUHIBIN", "入車時間", "セットありフラグ"])
    shipments = pd.DataFrame([
        {"HINBAN": "SYNTH-T", "サイズ種類": "1", "NONYUHIBIN": "2026120701",
         "納入先": "高岡", "SYUKKASAKI": "高岡", "UKEIRE": "K5",
         "ストア": "L12-D-8", "高さ": 700, "移動工数": 72.9, "PLANKANBANSU": 1},
        {"HINBAN": "SYNTH-O", "サイズ種類": "1", "NONYUHIBIN": "2026120701",
         "納入先": "織機", "SYUKKASAKI": "織機", "UKEIRE": "28",
         "ストア": "C12-B-6", "高さ": 700, "移動工数": 346.5003, "PLANKANBANSU": 1},
    ])
    return shipments, master


def _pipeline(shipments, master, previous_lane_end_times=None):
    _, _, _, groups, summary, mixed = run_pipeline(
        _DataManager(shipments), None, DEFAULT_HEIGHT_CAP, "UKEIRE", master_df=master,
        previous_lane_end_times=previous_lane_end_times,
    )
    return summary, build_all_mountain_details(groups, mixed)


def _assign(details, master, main, relief):
    return assign_processes_by_arrival_time(
        compute_proc_details(details), master,
        previous_lane_end_times={PROC_MAIN: main, PROC_RELIEF: relief},
    )


def _takaoka02_hino06_case(set_work=72.9, previous_takaoka_arrival="21:35"):
    shipments, master = _case()
    shipments = shipments.copy()
    shipments.loc[shipments["HINBAN"] == "SYNTH-T", [
        "NONYUHIBIN", "納入先", "SYUKKASAKI", "UKEIRE", "移動工数",
    ]] = ["2026120702", "高岡", "高岡", "K5", set_work]
    shipments.loc[shipments["HINBAN"] == "SYNTH-O", [
        "NONYUHIBIN", "納入先", "SYUKKASAKI", "UKEIRE",
    ]] = ["2026120706", "日野EH", "日野EH", "06"]
    master.loc[
        (master["OData_納入先"] == "高岡") & (master["NONYUHIBIN"] == "01"),
        "入車時間",
    ] = previous_takaoka_arrival
    master = pd.concat([
        master,
        pd.DataFrame([("日野EH", "06", "23:50", "")], columns=master.columns),
    ], ignore_index=True)
    return shipments, master


def _final_plan_and_export(shipments, master, previous):
    from src.services.exporter import build_spo_export_df
    from src.services.scheduler import rescue_overflow_splits

    _, _, _, groups, _, mixed = run_pipeline(
        _DataManager(shipments), None, DEFAULT_HEIGHT_CAP, "UKEIRE",
        master_df=master, previous_lane_end_times=previous,
    )
    display = build_all_mountain_details(groups, mixed)
    proc = compute_proc_details(display)
    assigned, lane_ends = assign_processes_by_arrival_time(
        proc, master, previous_lane_end_times=previous, return_lane_end_times=True,
    )
    display, proc, assigned, _ = rescue_overflow_splits(
        display, proc, assigned, master, previous, lane_ends,
    )
    exported = build_spo_export_df(
        proc,
        dict(zip(assigned["山通番"], assigned["山工程"])),
        dict(zip(assigned["山通番"], assigned["実開始時間"])),
        deadline_exceeded_map=dict(zip(assigned["山通番"], assigned["締切超過"])),
        overflow_yamas=set(assigned.loc[assigned["山工程"] == PROC_OVERFLOW, "山通番"]),
    )
    return display, proc, assigned, exported


def _excel_shipment_details(readback):
    return [
        (item["OData__x7d0d__x5165__x5148_"], item["NONYUHIBIN"], item["UKEIRE"])
        for raw in readback["GroupedData"]
        for item in json.loads(raw)
    ]


def test_synthetic_mixed_mountain_is_split_and_both_are_on_time():
    shipments, master = _case()
    summary, details = _pipeline(shipments, master)
    assigned = assign_processes_by_arrival_time(
        compute_proc_details(details), master,
        previous_lane_end_times={PROC_MAIN: 20 * 3600 + 36 * 60, PROC_RELIEF: 20 * 3600 + 36 * 60},
    )
    assert set(details["HINBAN"]) == {"SYNTH-T", "SYNTH-O"}
    assert len(details) == 2
    assert details["山通番"].nunique() == 2
    assert sorted(summary["引取工数"]) == [253, 526]
    assert not assigned["締切超過"].any()


def test_forced_mixed_mountain_overflows_but_manual_split_fits():
    shipments, master = _case()
    mixed = shipments.assign(山通番=1)
    main, relief = 20 * 3600 + 36 * 60, 20 * 3600 + 42 * 60
    before = _assign(mixed, master, main, relief)
    assert before.iloc[0]["山工程"] == PROC_OVERFLOW
    assert before.iloc[0]["実開始時間"] == "22:05"

    split = mixed.copy()
    split.loc[split["納入先"] == "織機", "山通番"] = 2
    after = _assign(split, master, main, relief)
    assert set(split["HINBAN"]) == set(shipments["HINBAN"])
    assert len(split) == 2
    assert not after["山工程"].eq(PROC_OVERFLOW).any()
    assert not after["締切超過"].any()


def test_overflow_split_rescue_keeps_other_schedule_and_exports(tmp_path):
    from src.services.scheduler import rescue_overflow_splits
    from src.services.exporter import build_spo_export_df

    shipments, master = _case()
    display = shipments.assign(山通番=1)
    details = compute_proc_details(display)
    previous = {PROC_MAIN: 20 * 3600 + 36 * 60, PROC_RELIEF: 20 * 3600 + 42 * 60}
    assigned, ends = assign_processes_by_arrival_time(
        details, master, previous_lane_end_times=previous, return_lane_end_times=True,
    )
    assert assigned.iloc[0]["山工程"] == PROC_OVERFLOW
    new_display, new_details, result, _ = rescue_overflow_splits(
        display, details, assigned, master, previous, ends,
    )
    assert len(new_display) == len(new_details) == 2
    assert set(new_display["HINBAN"]) == set(shipments["HINBAN"])
    assert new_display["山通番"].nunique() == 2
    assert not result["山工程"].eq(PROC_OVERFLOW).any()
    assert not result["締切超過"].any()
    joined = new_details.merge(result, on="山通番", validate="one_to_one")
    for vendor, deadline, work, expected_start, expected_end in [
        ("高岡", "21:25", 253, "20:36", "20:40"),
        ("織機", "23:25", 526, "22:05", "22:13"),
    ]:
        row = joined.loc[joined["納入先"] == vendor].iloc[0]
        assert row["山工程"] == PROC_MAIN
        assert row["実開始時間"] == expected_start
        assert row["実終了時間"] == expected_end
        start = _time_to_seconds(row["実開始時間"])
        assert _calc_work_end_with_breaks(start, work) <= _time_to_seconds(deadline)

    exported = build_spo_export_df(
        new_details,
        dict(zip(result["山通番"], result["山工程"])),
        dict(zip(result["山通番"], result["実開始時間"])),
        deadline_exceeded_map=dict(zip(result["山通番"], result["締切超過"])),
    )
    path = tmp_path / "synthetic.xlsx"
    exported.to_excel(path, index=False)
    readback = pd.read_excel(path)
    assert set(readback["グループ番号"]) == set(new_details["山通番"])
    assert readback["パレット数"].sum() == 2
    assert not readback["締切超過"].any()
    assert set(readback["引取開始時間"]) == set(result["実開始時間"])
    assert set(readback["工程"]) == {"1工程"}
    assert sorted(readback["引取工数"]) == [253, 526]
    for _, row in new_details.iterrows():
        exported_row = readback.loc[readback["グループ番号"] == row["山通番"]].iloc[0]
        group = json.loads(exported_row["GroupedData"])
        assert len(group) == 1
        assert group[0]["UKEIRE"] == row["UKEIRE"]
        assert group[0]["OData__x7d0d__x5165__x5148_"] == row["納入先"]
        assert exported_row["引取開始時間"] == result.loc[
            result["山通番"] == row["山通番"], "実開始時間"
        ].iloc[0]


def _rescue_with_fixed_work(blocked):
    from src.services.scheduler import rescue_overflow_splits

    shipments, master = _case()
    display = shipments.assign(山通番=1)
    ends = {PROC_MAIN: 20 * 3600 + 36 * 60, PROC_RELIEF: 20 * 3600 + 42 * 60}
    assigned, lane_ends = assign_processes_by_arrival_time(
        compute_proc_details(display), master, previous_lane_end_times=ends,
        return_lane_end_times=True,
    )
    fixed_rows = [(PROC_MAIN, "20:36", "20:40", 72.9),
                  (PROC_RELIEF, "20:42", "20:45", 0)] if blocked else [
                      (PROC_MAIN, "22:30", "22:34", 72.9)]
    for number, (lane, start, end, cost) in enumerate(fixed_rows, 2):
        fixed = shipments.iloc[[0]].copy()
        fixed["山通番"] = number
        fixed["HINBAN"] = f"SYNTH-FIXED-{number}"
        fixed["移動工数"] = cost
        display = pd.concat([display, fixed], ignore_index=True)
        row = assigned.iloc[0].copy()
        row.update({"山通番": number, "山工程": lane, "実開始時間": start,
                    "実終了時間": end, "照合追加180秒": False, "締切超過": False})
        assigned = pd.concat([assigned, row.to_frame().T], ignore_index=True)
        lane_ends[lane] = _time_to_seconds(end) + (13 if cost else 0)
    details = compute_proc_details(display)
    result = rescue_overflow_splits(display, details, assigned, master, ends, lane_ends)
    return display, details, assigned, lane_ends, result


@pytest.mark.parametrize("blocked", [False, True])
def test_split_rescue_keeps_existing_work_and_rejects_full_lanes(blocked):
    display, details, assigned, lane_ends, (new_display, new_details, result, new_ends) = (
        _rescue_with_fixed_work(blocked)
    )
    fixed = assigned[assigned["山通番"] != 1].sort_values("山通番").reset_index(drop=True)
    actual_fixed = result[result["山通番"].isin(fixed["山通番"])].sort_values("山通番").reset_index(drop=True)
    pd.testing.assert_frame_equal(actual_fixed, fixed, check_dtype=False)
    assert sorted(new_display["HINBAN"]) == sorted(display["HINBAN"])
    if blocked:
        pd.testing.assert_frame_equal(new_display, display)
        pd.testing.assert_frame_equal(new_details, details)
        pd.testing.assert_frame_equal(result, assigned)
        assert new_ends == lane_ends
    else:
        assert not result["山工程"].eq(PROC_OVERFLOW).any()
        assert new_display["山通番"].nunique() == display["山通番"].nunique() + 1


def test_rescue_rejection_preserves_original_plan():
    from src.services.scheduler import rescue_overflow_splits

    shipments, master = _case()
    display = shipments.assign(山通番=1)
    details = compute_proc_details(display)
    previous = {PROC_MAIN: 20 * 3600 + 36 * 60, PROC_RELIEF: 20 * 3600 + 42 * 60}
    assigned, ends = assign_processes_by_arrival_time(
        details, master, previous_lane_end_times=previous, return_lane_end_times=True,
    )
    master.loc[(master["OData_納入先"] == "織機-28") & (master["NONYUHIBIN"] == "08"),
               "入車時間"] = ""
    new_display, new_details, result, new_ends = rescue_overflow_splits(
        display, details, assigned, master, previous, ends,
    )
    pd.testing.assert_frame_equal(new_display, display)
    pd.testing.assert_frame_equal(new_details, details)
    pd.testing.assert_frame_equal(result, assigned)
    assert new_ends == ends


def test_split_rescue_never_extends_deadline_to_next_day():
    from src.services.scheduler import rescue_overflow_splits

    shipments, master = _case()
    display = shipments.assign(山通番=1)
    details = compute_proc_details(display)
    previous = {PROC_MAIN: 25 * 3600, PROC_RELIEF: 25 * 3600}
    assigned = _assign(display, master, 20 * 3600 + 36 * 60, 20 * 3600 + 42 * 60)
    ends = {PROC_MAIN: 0, PROC_RELIEF: 0, PROC_OVERFLOW: _time_to_seconds("22:14") + 41}
    new_display, new_details, result, new_ends = rescue_overflow_splits(
        display, details, assigned, master, previous, ends,
    )
    pd.testing.assert_frame_equal(new_display, display)
    pd.testing.assert_frame_equal(new_details, details)
    pd.testing.assert_frame_equal(result, assigned)
    assert new_ends == ends


@pytest.mark.parametrize("unsupported", ["same-deadline", "three-pallets", "size17"])
def test_split_rescue_skips_out_of_scope_mountains(unsupported):
    from src.services.scheduler import rescue_overflow_splits

    shipments, master = _case()
    display = shipments.assign(山通番=1)
    if unsupported == "same-deadline":
        master.loc[(master["OData_納入先"] == "織機-28") & (master["NONYUHIBIN"] == "01"),
                   "入車時間"] = "21:35"
    elif unsupported == "three-pallets":
        third = display.iloc[[0]].copy()
        third["HINBAN"] = "SYNTH-THIRD"
        display = pd.concat([display, third], ignore_index=True)
    else:
        display["サイズ種類"] = "17"
    details = compute_proc_details(display)
    previous = {PROC_MAIN: _time_to_seconds("20:36"), PROC_RELIEF: _time_to_seconds("20:42")}
    assigned, ends = assign_processes_by_arrival_time(
        details, master, previous_lane_end_times=previous, return_lane_end_times=True,
    )
    assert assigned.iloc[0]["山工程"] == PROC_OVERFLOW
    new_display, new_details, result, new_ends = rescue_overflow_splits(
        display, details, assigned, master, previous, ends,
    )
    pd.testing.assert_frame_equal(new_display, display)
    pd.testing.assert_frame_equal(new_details, details)
    pd.testing.assert_frame_equal(result, assigned)
    assert new_ends == ends


def test_split_rescue_preserves_existing_inspection_flags():
    from src.services.scheduler import rescue_overflow_splits

    display, details, assigned, lane_ends, _ = _rescue_with_fixed_work(False)
    shipments, master = _case()
    for number, start, end, inspection in [(3, "22:40", "22:44", False),
                                            (4, "22:50", "22:54", True)]:
        fixed = shipments.iloc[[0]].copy()
        fixed["山通番"] = number
        fixed["HINBAN"] = f"SYNTH-FIXED-{number}"
        display = pd.concat([display, fixed], ignore_index=True)
        row = assigned.iloc[0].copy()
        row.update({"山通番": number, "山工程": PROC_MAIN, "実開始時間": start,
                    "実終了時間": end, "照合追加180秒": inspection, "締切超過": False})
        assigned = pd.concat([assigned, row.to_frame().T], ignore_index=True)
    lane_ends[PROC_MAIN] = _time_to_seconds("22:54") + 13
    details = compute_proc_details(display)
    previous = {PROC_MAIN: _time_to_seconds("20:36"), PROC_RELIEF: _time_to_seconds("20:42")}
    new_display, new_details, result, new_ends = rescue_overflow_splits(
        display, details, assigned, master, previous, lane_ends,
    )
    pd.testing.assert_frame_equal(new_display, display)
    pd.testing.assert_frame_equal(new_details, details)
    pd.testing.assert_frame_equal(result, assigned)
    assert new_ends == lane_ends


def test_split_rescue_accounts_for_inspection_before_new_work():
    from src.services.scheduler import rescue_overflow_splits
    from src.services.exporter import build_spo_export_df

    shipments, master = _case()
    display = shipments.assign(山通番=1)
    previous = {PROC_MAIN: _time_to_seconds("20:20"), PROC_RELIEF: _time_to_seconds("20:42")}
    assigned, ends = assign_processes_by_arrival_time(
        compute_proc_details(display), master, previous_lane_end_times=previous,
        return_lane_end_times=True,
    )
    assert assigned.iloc[0]["山工程"] == PROC_OVERFLOW
    for number, start, end in [(2, "20:20", "20:23"), (3, "20:24", "20:27")]:
        fixed = shipments.iloc[[0]].copy()
        fixed["山通番"] = number
        fixed["HINBAN"] = f"SYNTH-FIXED-{number}"
        fixed["移動工数"] = 0
        display = pd.concat([display, fixed], ignore_index=True)
        row = assigned.iloc[0].copy()
        row.update({"山通番": number, "山工程": PROC_MAIN, "実開始時間": start,
                    "実終了時間": end, "照合追加180秒": False, "締切超過": False})
        assigned = pd.concat([assigned, row.to_frame().T], ignore_index=True)
    ends[PROC_MAIN] = _time_to_seconds("20:27")
    details = compute_proc_details(display)
    _, new_details, result, _ = rescue_overflow_splits(display, details, assigned, master, previous, ends)
    fixed = result[result["山通番"].isin([2, 3])].sort_values("山通番").reset_index(drop=True)
    pd.testing.assert_frame_equal(
        fixed, assigned[assigned["山通番"].isin([2, 3])].reset_index(drop=True), check_dtype=False,
    )
    high = new_details[new_details["HINBAN"] == "SYNTH-T"].iloc[0]
    high_schedule = result[result["山通番"] == high["山通番"]].iloc[0]
    assert high_schedule["照合追加180秒"]
    assert high_schedule["実開始時間"] == "20:31"
    assert not result["山工程"].eq(PROC_OVERFLOW).any()
    exported = build_spo_export_df(
        new_details,
        dict(zip(result["山通番"], result["山工程"])),
        dict(zip(result["山通番"], result["実開始時間"])),
        inspection_delay_map=dict(zip(result["山通番"], result["照合追加180秒"])),
    )
    assert exported.loc[exported["グループ番号"] == 3, "引取工数"].iloc[0] == 360


def test_rescue_does_not_split_on_time_relief():
    from src.services.scheduler import rescue_overflow_splits

    shipments, master = _case()
    master.loc[(master["OData_納入先"] == "織機-28") & (master["NONYUHIBIN"] == "08"),
               "入車時間"] = "20:20"
    display = shipments.assign(山通番=1)
    details = compute_proc_details(display)
    previous = {PROC_MAIN: 20 * 3600 + 42 * 60, PROC_RELIEF: 20 * 3600 + 30 * 60}
    assigned, ends = assign_processes_by_arrival_time(
        details, master, previous_lane_end_times=previous, return_lane_end_times=True,
    )
    assert assigned.iloc[0]["山工程"] == PROC_RELIEF
    new_display, new_details, result, new_ends = rescue_overflow_splits(
        display, details, assigned, master, previous, ends,
    )
    pd.testing.assert_frame_equal(new_display, display)
    pd.testing.assert_frame_equal(new_details, details)
    pd.testing.assert_frame_equal(result, assigned)
    assert new_ends == ends


def _mixed_gap_case(block_main):
    shipments, master = _case()
    master.loc[(master["OData_納入先"] == "織機-28") & (master["NONYUHIBIN"] == "08"),
               "入車時間"] = "20:20"
    display = shipments.assign(山通番=1)
    assigned = pd.DataFrame([{
        "山通番": 1, "山工程": PROC_OVERFLOW, "実開始時間": "22:05",
        "実終了時間": "22:14", "照合追加180秒": False, "締切超過": True, "前倒し": False,
    }])
    fixed = [(PROC_RELIEF, "22:30", "22:34", 72.9)]
    if block_main:
        fixed.append((PROC_MAIN, "20:20", "20:45", 1320.36))
    ends = {PROC_MAIN: 0, PROC_RELIEF: _time_to_seconds("22:34") + 13,
            PROC_OVERFLOW: _time_to_seconds("22:14") + 41}
    for number, (lane, start, end, cost) in enumerate(fixed, 2):
        detail = shipments.iloc[[0]].copy()
        detail["山通番"] = number
        detail["HINBAN"] = f"SYNTH-FIXED-{number}"
        detail["移動工数"] = cost
        display = pd.concat([display, detail], ignore_index=True)
        assigned = pd.concat([assigned, pd.DataFrame([{
            "山通番": number, "山工程": lane, "実開始時間": start,
            "実終了時間": end, "照合追加180秒": False, "締切超過": False, "前倒し": False,
        }])], ignore_index=True)
        if lane == PROC_MAIN:
            ends[lane] = _time_to_seconds(end)
    previous = {PROC_MAIN: _time_to_seconds("20:20"), PROC_RELIEF: 0, PROC_OVERFLOW: 0}
    return display, compute_proc_details(display), assigned, master, previous, ends


@pytest.mark.parametrize("block_main,expected_lane", [(True, PROC_RELIEF), (False, PROC_MAIN)])
def test_rescue_adopts_on_time_mixed_gap_without_splitting(tmp_path, block_main, expected_lane):
    from src.services.scheduler import rescue_overflow_splits
    from src.services.exporter import build_spo_export_df

    display, details, assigned, master, previous, ends = _mixed_gap_case(block_main)
    new_display, new_details, result, new_ends = rescue_overflow_splits(
        display, details, assigned, master, previous, ends,
    )
    target = result.loc[result["山通番"] == 1].iloc[0]
    assert target["山工程"] == expected_lane
    assert target["実開始時間"] == "20:30"
    assert target["実終了時間"] == "20:39"
    assert not target["締切超過"]
    pd.testing.assert_frame_equal(new_display, display)
    pd.testing.assert_frame_equal(new_details, details)
    pd.testing.assert_frame_equal(
        result.loc[result["山通番"] != 1].reset_index(drop=True),
        assigned.loc[assigned["山通番"] != 1].reset_index(drop=True),
    )
    assert new_ends[PROC_OVERFLOW] == 0
    assert new_ends[expected_lane] == max(ends[expected_lane], _time_to_seconds("20:39") + 41)
    exported = build_spo_export_df(
        new_details, dict(zip(result["山通番"], result["山工程"])),
        dict(zip(result["山通番"], result["実開始時間"])),
        inspection_delay_map=dict(zip(result["山通番"], result["照合追加180秒"])),
        deadline_exceeded_map=dict(zip(result["山通番"], result["締切超過"])),
    )
    path = tmp_path / "mixed-gap.xlsx"
    exported.to_excel(path, index=False)
    actual = pd.read_excel(path).set_index("グループ番号").loc[1]
    assert actual["工程"] == ("リリーフ工程" if expected_lane == PROC_RELIEF else "1工程")
    assert actual["パレット数"] == 2
    assert actual["引取工数"] == 581
    assert actual["引取開始時間"] == "20:30"
    assert not actual["締切超過"]
    assert len(json.loads(actual["GroupedData"])) == 2


def test_gui_propagates_mixed_reassignment_without_detail_changes(monkeypatch):
    from src.app import gui

    display, _, assigned, master, previous, ends = _mixed_gap_case(True)
    monkeypatch.setattr(gui, "build_all_mountain_details", lambda *args: display.copy())
    monkeypatch.setattr(gui, "select_lane_end_times", lambda *args: previous)
    monkeypatch.setattr(gui, "assign_processes_by_arrival_time",
                        lambda *args, **kwargs: (assigned.copy(), dict(ends)))
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *args: pytest.fail(str(args)))
    app = SimpleNamespace(
        enable_battery_change=SimpleNamespace(get=lambda: False),
        group_details={}, size1_mixed_details=None,
        _collect_master_from_tree=lambda: master,
        lane_end_times_history={}, selected_history_choice=SimpleNamespace(get=lambda: ""),
        _collect_late_relief_warnings=lambda _: [],
    )
    assert gui.App.recompute_process_assignment(app)
    assert app.mountain_proc_map[1] == PROC_RELIEF
    assert app.mountain_start_times[1] == "20:30"
    assert app._last_lane_end_times[PROC_OVERFLOW] == 0
    pd.testing.assert_frame_equal(app.all_mountain_details_display, display)
    assert len(app.proc_details.loc[app.proc_details["山通番"] == 1]) == 2


def test_rescue_uses_exact_fixed_seconds_instead_of_display_minutes():
    from src.services.scheduler import rescue_overflow_splits

    display, _, assigned, master, previous, ends = _mixed_gap_case(False)
    display.loc[display["山通番"] == 2, "移動工数"] = 183.36
    assigned.loc[assigned["山通番"] == 2, ["実開始時間", "実終了時間"]] = ["19:45", "19:52"]
    assigned["_start_secs"] = [_time_to_seconds("22:05"), _time_to_seconds("19:45") + 58]
    assigned["_end_secs"] = [_time_to_seconds("22:14") + 41, _time_to_seconds("19:52") + 1]
    ends[PROC_RELIEF] = _time_to_seconds("19:52") + 1
    details = compute_proc_details(display)
    new_display, new_details, result, new_ends = rescue_overflow_splits(
        display, details, assigned, master, previous, ends,
    )
    target = result.loc[result["山通番"] == 1].iloc[0]
    assert target["山工程"] == PROC_MAIN
    assert target["実開始時間"] == "20:30"
    assert target["_start_secs"] == _time_to_seconds("20:30")
    assert target["_end_secs"] == _time_to_seconds("20:39") + 41
    pd.testing.assert_frame_equal(new_display, display)
    pd.testing.assert_frame_equal(new_details, details)
    pd.testing.assert_frame_equal(
        result.loc[result["山通番"] == 2].reset_index(drop=True),
        assigned.loc[assigned["山通番"] == 2].reset_index(drop=True),
    )
    assert new_ends[PROC_RELIEF] == ends[PROC_RELIEF]


@pytest.mark.parametrize("handoff_seconds", [0, 28])
def test_rescue_keeps_fixed_lane_head_started_at_handoff_minute(handoff_seconds):
    # 最終直列化は先頭山の開始を分表示から取り直すため、秒付き引継ぎより早い内部秒になる。
    from src.services.scheduler import rescue_overflow_splits

    display, _, assigned, master, previous, ends = _mixed_gap_case(False)
    detail = display.loc[display["山通番"] == 2].copy()
    detail["山通番"] = 3
    detail["HINBAN"] = "SYNTH-FIXED-MAIN-HEAD"
    display = pd.concat([display, detail], ignore_index=True)
    assigned = pd.concat([assigned, pd.DataFrame([{
        "山通番": 3, "山工程": PROC_MAIN, "実開始時間": "20:20", "実終了時間": "20:24",
        "照合追加180秒": False, "締切超過": False, "前倒し": False,
    }])], ignore_index=True)
    assigned["_start_secs"] = [_time_to_seconds(value) for value in ["22:05", "22:30", "20:20"]]
    assigned["_end_secs"] = [_time_to_seconds("22:14") + 41,
                             _time_to_seconds("22:34") + 13, _time_to_seconds("20:24") + 13]
    previous[PROC_MAIN] = _time_to_seconds("20:20") + handoff_seconds
    ends[PROC_MAIN] = _time_to_seconds("20:24") + 13
    details = compute_proc_details(display)
    new_display, new_details, result, new_ends = rescue_overflow_splits(
        display, details, assigned, master, previous, ends,
    )
    target = result.loc[result["山通番"] == 1].iloc[0]
    assert target["山工程"] == PROC_MAIN
    assert target["_start_secs"] == _time_to_seconds("20:30")
    assert target["_end_secs"] == _time_to_seconds("20:39") + 41
    assert not target["締切超過"]
    pd.testing.assert_frame_equal(new_display, display)
    pd.testing.assert_frame_equal(new_details, details)
    pd.testing.assert_frame_equal(
        result.loc[result["山通番"] != 1].reset_index(drop=True),
        assigned.loc[assigned["山通番"] != 1].reset_index(drop=True),
    )
    assert new_ends[PROC_MAIN] == _time_to_seconds("20:39") + 41


def test_rescue_still_rejects_new_work_that_pushes_fixed_lane_head():
    from src.services.scheduler import rescue_overflow_splits

    display, _, assigned, master, previous, ends = _mixed_gap_case(False)
    detail = display.loc[display["山通番"] == 2].copy()
    detail["山通番"] = 3
    detail["HINBAN"] = "SYNTH-FIXED-MAIN-LATE"
    display = pd.concat([display, detail], ignore_index=True)
    assigned = pd.concat([assigned, pd.DataFrame([{
        "山通番": 3, "山工程": PROC_MAIN, "実開始時間": "20:35", "実終了時間": "20:39",
        "照合追加180秒": False, "締切超過": False, "前倒し": False,
    }])], ignore_index=True)
    assigned["_start_secs"] = [_time_to_seconds(value) for value in ["22:05", "22:30", "20:35"]]
    assigned["_end_secs"] = [_time_to_seconds("22:14") + 41,
                             _time_to_seconds("22:34") + 13, _time_to_seconds("20:39") + 13]
    ends[PROC_MAIN] = _time_to_seconds("20:39") + 13
    details = compute_proc_details(display)
    _, _, result, _ = rescue_overflow_splits(display, details, assigned, master, previous, ends)
    target = result.loc[result["山通番"] == 1].iloc[0]
    # 20:30〜20:39:41はメイン固定山20:35を押すため、メインでは採用しない。
    assert target["山工程"] == PROC_RELIEF
    assert target["_start_secs"] == _time_to_seconds("20:30")
    pd.testing.assert_frame_equal(
        result.loc[result["山通番"] == 3].reset_index(drop=True),
        assigned.loc[assigned["山通番"] == 3].reset_index(drop=True),
    )


def test_overflow_rescue_places_regular_before_set_only_after_completion():
    from src.services.scheduler import rescue_overflow_splits

    shipments, master = _case()
    regular = shipments.loc[shipments["HINBAN"] == "SYNTH-O"].iloc[[0]].copy()
    regular = pd.concat([regular, regular.copy()], ignore_index=True)
    regular["HINBAN"] = ["SYNTH-REGULAR-A", "SYNTH-REGULAR-B"]
    regular["NONYUHIBIN"] = ["2026120702", "2026120708"]
    regular["山通番"] = 1
    regular["移動工数"] = 126
    master.loc[(master["OData_納入先"] == "織機-28") & master["NONYUHIBIN"].eq("01"), "入車時間"] = "20:00"
    master.loc[(master["OData_納入先"] == "織機-28") & master["NONYUHIBIN"].eq("02"), "入車時間"] = "22:21"
    master.loc[(master["OData_納入先"] == "織機-28") & master["NONYUHIBIN"].eq("07"), "入車時間"] = "20:01"
    master.loc[(master["OData_納入先"] == "織機-28") & master["NONYUHIBIN"].eq("08"), "入車時間"] = "22:22"
    master.loc[(master["OData_納入先"] == "高岡") & master["NONYUHIBIN"].eq("01"), "入車時間"] = "22:01"
    master.loc[(master["OData_納入先"] == "高岡") & master["NONYUHIBIN"].eq("02"), "入車時間"] = "22:30"

    set_only = shipments.loc[shipments["HINBAN"] == "SYNTH-T"].copy()
    set_only["NONYUHIBIN"] = "2026120702"
    set_only["山通番"] = 2
    display = pd.concat([regular, set_only], ignore_index=True)
    details = compute_proc_details(display)
    previous = {
        PROC_MAIN: _time_to_seconds("22:05"),
        PROC_RELIEF: _time_to_seconds("22:05"),
        PROC_OVERFLOW: 0,
    }

    assigned, lane_ends = assign_processes_by_arrival_time(
        details, master, previous_lane_end_times=previous,
        return_lane_end_times=True, include_internal_times=True,
    )
    regular_before = assigned.loc[assigned["山通番"] == 1].iloc[0]
    set_before = assigned.loc[assigned["山通番"] == 2].iloc[0]
    assert regular_before["山工程"] == PROC_OVERFLOW
    assert set_before["_start_secs"] >= regular_before["_end_secs"]

    new_display, new_details, result, _ = rescue_overflow_splits(
        display, details, assigned, master, previous, lane_ends,
    )

    assert len(result) == len(assigned) + 1
    regular_yamas = set(new_display.loc[
        new_display["HINBAN"].str.startswith("SYNTH-REGULAR-"), "山通番",
    ].astype(int))
    assert len(regular_yamas) == 2
    regular_results = result.loc[result["山通番"].isin(regular_yamas)]
    set_yama = int(new_display.loc[new_display["HINBAN"] == "SYNTH-T", "山通番"].iloc[0])
    set_result = result.loc[result["山通番"] == set_yama].iloc[0]
    assert regular_results["山工程"].isin((PROC_MAIN, PROC_RELIEF)).all()
    assert not regular_results["締切超過"].any()
    assert set_result["山工程"] in (PROC_MAIN, PROC_RELIEF)
    assert regular_results["山工程"].ne(set_result["山工程"]).any()
    assert set_result["_start_secs"] >= regular_results["_end_secs"].max()
    assert set_result["_end_secs"] <= _mountain_context(
        new_details.loc[new_details["山通番"] == set_yama], master,
    )[0][0]["締め切り_秒"]


@pytest.mark.parametrize("valid_history", [True, False])
def test_mixed_rescue_preserves_remaining_overflow_history(valid_history):
    from src.services.scheduler import rescue_overflow_splits

    display, _, assigned, master, previous, ends = _mixed_gap_case(False)
    other = display.loc[display["山通番"] == 2].copy()
    other["山通番"] = 3
    other["HINBAN"] = "SYNTH-OTHER-OVERFLOW"
    display = pd.concat([display, other], ignore_index=True)
    assigned = pd.concat([assigned, pd.DataFrame([{
        "山通番": 3, "山工程": PROC_OVERFLOW, "実開始時間": "23:00",
        "実終了時間": "23:04", "照合追加180秒": False, "締切超過": True, "前倒し": False,
    }])], ignore_index=True)
    assigned["_start_secs"] = [_time_to_seconds(value) for value in ["22:05", "22:30", "23:00"]]
    assigned["_end_secs"] = [_time_to_seconds("22:14") + 41,
                             _time_to_seconds("22:34") + 13, _time_to_seconds("23:04") + 13]
    ends[PROC_OVERFLOW] = int(assigned.iloc[-1]["_end_secs"]) - (0 if valid_history else 1)
    details = compute_proc_details(display)
    new_display, new_details, result, new_ends = rescue_overflow_splits(
        display, details, assigned, master, previous, ends,
    )
    pd.testing.assert_frame_equal(new_display, display)
    pd.testing.assert_frame_equal(new_details, details)
    pd.testing.assert_frame_equal(
        result.loc[result["山通番"] != 1].reset_index(drop=True),
        assigned.loc[assigned["山通番"] != 1].reset_index(drop=True),
    )
    assert new_ends[PROC_OVERFLOW] == ends[PROC_OVERFLOW]
    if valid_history:
        assert result.loc[result["山通番"] == 1, "山工程"].iloc[0] == PROC_MAIN
    else:
        pd.testing.assert_frame_equal(result, assigned)
        assert new_ends == ends


@pytest.mark.parametrize("invalid", ["missing-end", "unknown-start", "inconsistent-end"])
def test_rescue_rejects_unverifiable_internal_times(invalid):
    from src.services.scheduler import rescue_overflow_splits

    display, details, assigned, master, previous, ends = _mixed_gap_case(False)
    assigned["_start_secs"] = [_time_to_seconds("22:05"), _time_to_seconds("22:30")]
    assigned["_end_secs"] = [_time_to_seconds("22:14") + 41, _time_to_seconds("22:34") + 13]
    if invalid == "missing-end":
        assigned = assigned.drop(columns="_end_secs")
    elif invalid == "unknown-start":
        assigned.loc[assigned["山通番"] == 2, "_start_secs"] = float("nan")
    else:
        assigned.loc[assigned["山通番"] == 2, "_end_secs"] += 1
    new_display, new_details, result, new_ends = rescue_overflow_splits(
        display, details, assigned, master, previous, ends,
    )
    pd.testing.assert_frame_equal(new_display, display)
    pd.testing.assert_frame_equal(new_details, details)
    pd.testing.assert_frame_equal(result, assigned)
    assert new_ends == ends


def test_gui_connects_rescue_to_final_details(monkeypatch):
    from src.app import gui

    shipments, master = _case()
    display = shipments.assign(山通番=1)
    previous = {PROC_MAIN: 20 * 3600 + 36 * 60, PROC_RELIEF: 20 * 3600 + 42 * 60}
    monkeypatch.setattr(gui, "build_all_mountain_details", lambda *args: display.copy())
    monkeypatch.setattr(gui, "select_lane_end_times", lambda *args: previous)
    errors = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *args: errors.append(args))
    app = SimpleNamespace(
        enable_battery_change=SimpleNamespace(get=lambda: False),
        group_details={}, size1_mixed_details=None,
        _collect_master_from_tree=lambda: master,
        lane_end_times_history={}, selected_history_choice=SimpleNamespace(get=lambda: ""),
        _collect_late_relief_warnings=lambda _: [],
    )
    assert gui.App.recompute_process_assignment(app)
    assert not errors
    for frame in (app.all_mountain_details, app.all_mountain_details_display,
                  app.proc_details, app.proc_details_display):
        assert len(frame) == 2
        assert frame["山通番"].nunique() == 2
        assert set(frame["HINBAN"]) == set(shipments["HINBAN"])
    assert not app.mountain_proc["山工程"].eq(PROC_OVERFLOW).any()
    assert set(app.mountain_start_times) == set(app.proc_details["山通番"])


def test_gui_does_not_run_split_rescue_with_battery(monkeypatch):
    from src.app import gui

    shipments, master = _case()
    display = shipments.assign(山通番=1)
    previous = {PROC_MAIN: 20 * 3600 + 36 * 60, PROC_RELIEF: 20 * 3600 + 42 * 60}
    monkeypatch.setattr(gui, "build_all_mountain_details", lambda *args: display.copy())
    monkeypatch.setattr(gui, "select_lane_end_times", lambda *args: previous)
    monkeypatch.setattr(gui, "rescue_overflow_splits",
                        lambda *args: pytest.fail("バッテリー交換ONで分割救済を呼んだ"))
    monkeypatch.setattr(gui, "insert_virtual_mountain_into_lane", lambda **kwargs: {"inserted": False})
    monkeypatch.setattr(gui.messagebox, "showwarning", lambda *args: None)
    errors = []
    monkeypatch.setattr(gui.messagebox, "showerror", lambda *args: errors.append(args))
    app = SimpleNamespace(
        enable_battery_change=SimpleNamespace(get=lambda: True),
        group_details={}, size1_mixed_details=None,
        _collect_master_from_tree=lambda: master,
        lane_end_times_history={}, selected_history_choice=SimpleNamespace(get=lambda: ""),
        _collect_late_relief_warnings=lambda _: [],
    )
    assert not gui.App.recompute_process_assignment(app)
    assert not errors


def test_forced_mixed_has_no_pre_deadline_slot_in_either_lane():
    shipments, master = _case()
    mixed = shipments.assign(山通番=1)
    floor = 20 * 3600 + 45 * 60
    deadline = 21 * 3600 + 25 * 60
    for previous_end, breaks in [
        (20 * 3600 + 36 * 60, None),
        (20 * 3600 + 42 * 60, _relief_break_times()),
    ]:
        start = _adjust_start_for_breaks(max(previous_end, floor), 581, break_times=breaks)
        end = _calc_work_end_with_breaks(start, 581, break_times=breaks)
        assert start == 22 * 3600 + 5 * 60
        assert end == 22 * 3600 + 14 * 60 + 41
        assert end > deadline
    assert _assign(mixed, master, 20 * 3600 + 36 * 60, 20 * 3600 + 42 * 60).iloc[0]["山工程"] == PROC_OVERFLOW


def test_break_adjustment_receives_mixed_floor_and_work(monkeypatch):
    shipments, master = _case()
    calls = []
    original = process_assigner._adjust_start_for_breaks

    def record(start_secs, work_duration_secs=0, break_times=None):
        result = original(start_secs, work_duration_secs, break_times=break_times)
        calls.append((start_secs, work_duration_secs, result))
        return result

    monkeypatch.setattr(process_assigner, "_adjust_start_for_breaks", record)
    mixed = shipments.assign(山通番=1)
    assigned = _assign(mixed, master, 20 * 3600 + 36 * 60, 20 * 3600 + 42 * 60)
    floor = 20 * 3600 + 45 * 60
    assert floor + 581 == 20 * 3600 + 54 * 60 + 41
    assert (floor, 581, 22 * 3600 + 5 * 60) in calls
    assert not assigned.iloc[0]["照合追加180秒"]


def test_scheduler_candidate_context_uses_split_vendor_previous_bin():
    shipments, master = _case()
    details = compute_proc_details(shipments.assign(山通番=[1, 2]))
    info, _, _, _ = _mountain_context(details, master, split_candidate=True)
    floors = {row["山通番"]: row["開始時間_秒"] for row in info}
    assert floors[2] == 20 * 3600 + 45 * 60


@pytest.mark.xfail(strict=True, reason="既存のバッテリー等の山情報は今回の分割候補専用修正の対象外")
def test_existing_scheduler_context_split_vendor_floor_is_unresolved():
    shipments, master = _case()
    details = compute_proc_details(shipments.assign(山通番=[1, 2]))
    info, _, _, _ = _mountain_context(details, master)
    floors = {row["山通番"]: row["開始時間_秒"] for row in info}
    assert floors[2] == 20 * 3600 + 45 * 60


@pytest.mark.parametrize("mixed", [False, True])
def test_split_candidate_floor_matches_assignment_before_break(mixed):
    shipments, master = _case()
    details = shipments.assign(山通番=1) if mixed else shipments.iloc[[1]].assign(山通番=1)
    info, _, _, _ = _mountain_context(
        compute_proc_details(details), master, split_candidate=True,
    )
    assert info[0]["開始時間_秒"] == 20 * 3600 + 45 * 60
    result = _assign(details, master, 20 * 3600 + 36 * 60, 20 * 3600 + 42 * 60)
    assert result.iloc[0]["実開始時間"] == "22:05"


def test_split_candidate_rejects_missing_previous_arrival():
    shipments, master = _case()
    master.loc[
        (master["OData_納入先"] == "織機-28") & (master["NONYUHIBIN"] == "08"),
        "入車時間",
    ] = ""
    details = compute_proc_details(shipments.iloc[[1]].assign(山通番=1))
    with pytest.raises(ValueError, match="開始下限"):
        _mountain_context(details, master, split_candidate=True)


def test_split_candidate_applies_normal_assignment_cycle_adjustment():
    shipments, master = _case()
    master.loc[
        (master["OData_納入先"] == "織機-28") & (master["NONYUHIBIN"] == "08"),
        "入車時間",
    ] = "23:50"
    details = compute_proc_details(shipments.iloc[[1]].assign(山通番=1))
    info, _, _, _ = _mountain_context(details, master, split_candidate=True)
    assert info[0]["開始時間_秒"] == 0


@pytest.mark.parametrize("unsupported", ["set", "missing-master"])
def test_split_candidate_rejects_unverified_rules(unsupported):
    shipments, master = _case()
    if unsupported == "set":
        master.loc[
            (master["OData_納入先"] == "織機-28") & (master["NONYUHIBIN"] == "01"),
            "セットありフラグ",
        ] = "1"
    else:
        master = master.iloc[0:0]
    details = compute_proc_details(shipments.iloc[[1]].assign(山通番=1))
    with pytest.raises(ValueError, match="開始下限"):
        _mountain_context(details, master, split_candidate=True)


def test_unsplit_relief_is_used_when_it_has_an_on_time_slot():
    shipments, master = _case()
    master.loc[
        (master["OData_納入先"] == "織機-28") & (master["NONYUHIBIN"] == "08"),
        "入車時間",
    ] = "20:20"
    mixed = shipments.assign(山通番=1)
    assigned = _assign(mixed, master, 20 * 3600 + 42 * 60, 20 * 3600 + 30 * 60)
    row = assigned.iloc[0]
    assert row["山工程"] == PROC_RELIEF
    assert _time_to_seconds(row["実開始時間"]) == 20 * 3600 + 30 * 60
    assert _calc_work_end_with_breaks(
        _time_to_seconds(row["実開始時間"]), 581, break_times=_relief_break_times()
    ) == 20 * 3600 + 39 * 60 + 41
    assert not row["締切超過"]


def test_synthetic_bounds_and_break():
    shipments, master = _case()
    bounds = [
        unit_floor_deadline(
            row["納入先"], row["NONYUHIBIN"], "", build_bin_time_map(master),
            ukeire=row["UKEIRE"],
        )
        for _, row in shipments.iterrows()
    ]
    assert bounds == [(16 * 3600 + 55 * 60, 21 * 3600 + 25 * 60),
                      (20 * 3600 + 45 * 60, 23 * 3600 + 25 * 60)]
    set_floor, set_deadline = unit_floor_deadline(
        "高岡", "2026120702", "06:45", build_bin_time_map(master), is_set_bin=True,
    )
    assert set_floor == 21 * 3600 + 45 * 60
    assert set_deadline == 25 * 3600 + 35 * 60
    start = _adjust_start_for_breaks(bounds[1][0], 581)
    assert start == 22 * 3600 + 5 * 60
    assert _calc_work_end_with_breaks(start, 581) == 22 * 3600 + 14 * 60 + 41


def test_synthetic_mountain_that_fits_stays_mixed():
    shipments, master = _case()
    master.loc[
        (master["OData_納入先"] == "織機-28") & (master["NONYUHIBIN"] == "08"),
        "入車時間",
    ] = "20:20"
    _, details = _pipeline(shipments, master)
    assigned = _assign(details, master, 20 * 3600 + 30 * 60, 20 * 3600 + 30 * 60)
    assert details["山通番"].nunique() == 1
    assert len(details) == 2
    assert not assigned["山工程"].eq(PROC_OVERFLOW).any()
    assert not assigned["締切超過"].any()


@pytest.mark.xfail(strict=True, reason="山組み時の救済は工程の空きと分割後の成立を検証しない")
def test_impossible_split_should_leave_original_mountain_overflowing():
    shipments, master = _case()
    ends = {PROC_MAIN: 21 * 3600, PROC_RELIEF: 21 * 3600}
    _, details = _pipeline(shipments, master, ends)
    assigned = _assign(details, master, 21 * 3600, 21 * 3600)
    assert details["山通番"].nunique() == 1
    assert assigned.iloc[0]["山工程"] == PROC_OVERFLOW


def test_congested_lanes_should_rescue_mixed_overflow():
    from src.services.scheduler import rescue_overflow_splits

    shipments, master = _case()
    master.loc[
        (master["OData_納入先"] == "織機-28") & (master["NONYUHIBIN"] == "08"),
        "入車時間",
    ] = "20:20"
    ends = {PROC_MAIN: 20 * 3600 + 36 * 60, PROC_RELIEF: 20 * 3600 + 42 * 60}
    _, details = _pipeline(shipments, master, ends)
    proc = compute_proc_details(details)
    assigned, lane_ends = assign_processes_by_arrival_time(
        proc, master, previous_lane_end_times=ends, return_lane_end_times=True,
    )
    details, proc, assigned, _ = rescue_overflow_splits(
        details, proc, assigned, master, ends, lane_ends,
    )
    assert details["山通番"].nunique() == 2
    assert not assigned["山工程"].eq(PROC_OVERFLOW).any()
    assert not assigned["締切超過"].any()


def test_takaoka_02_artificial_set_bin_overflow_matches_effective_deadline():
    shipments, master = _case()
    set_bin = shipments.iloc[[0]].copy()
    set_bin["NONYUHIBIN"] = "2026120702"
    set_bin["入車時間"] = "06:45"
    set_bin = pd.concat(
        [set_bin.assign(HINBAN=f"SYNTH-T2-{index}") for index in range(300)],
        ignore_index=True,
    )
    set_bin["山通番"] = 1
    proc = compute_proc_details(set_bin)
    previous = {PROC_MAIN: 20 * 3600 + 36 * 60, PROC_RELIEF: 20 * 3600 + 42 * 60}

    context, _, _, _ = _mountain_context(proc, master)
    assigned = assign_processes_by_arrival_time(
        proc, master, previous_lane_end_times=previous,
    )
    row = assigned.iloc[0]
    effective_deadline = context[0]["締め切り_秒"]
    start_secs = _time_to_seconds(row["実開始時間"])
    end_secs = _time_to_seconds(row["実終了時間"])
    if end_secs < start_secs:
        end_secs += 24 * 3600

    assert effective_deadline == 25 * 3600 + 35 * 60
    assert row["山工程"] == PROC_OVERFLOW
    assert row["実開始時間"] == "22:05"
    assert row["実終了時間"] == "03:05"
    assert end_secs == 27 * 3600 + 5 * 60
    assert end_secs > effective_deadline
    assert row["締切超過"]


def test_generated_safe_mixed_plan_matches_regular_baseline_through_excel(tmp_path, monkeypatch):
    from src.services import sorter
    from src.services.exporter import build_spo_export_df
    from src.services.scheduler import rescue_overflow_splits

    set_unit_lookups = []
    original_unit_floor_deadline = sorter.unit_floor_deadline

    def record_unit_floor_deadline(*args, **kwargs):
        set_unit_lookups.append((args[0], str(args[1])[-2:], kwargs.get("is_set_bin")))
        return original_unit_floor_deadline(*args, **kwargs)

    monkeypatch.setattr(sorter, "unit_floor_deadline", record_unit_floor_deadline)

    shipments, master = _case()
    master.loc[
        (master["OData_納入先"] == "高岡") & (master["NONYUHIBIN"] == "01"),
        ["セットありフラグ", "入車時間"],
    ] = ["1", "22:30"]
    previous = {PROC_MAIN: 20 * 3600 + 36 * 60, PROC_RELIEF: 20 * 3600 + 42 * 60}

    def final_plan(inputs):
        _, _, _, groups, _, mixed = run_pipeline(
            _DataManager(inputs), None, DEFAULT_HEIGHT_CAP, "UKEIRE",
            master_df=master, previous_lane_end_times=previous,
        )
        display = build_all_mountain_details(groups, mixed)
        proc = compute_proc_details(display)
        assigned, lane_ends = assign_processes_by_arrival_time(
            proc, master, previous_lane_end_times=previous, return_lane_end_times=True,
        )
        display, proc, assigned, _ = rescue_overflow_splits(
            display, proc, assigned, master, previous, lane_ends,
        )
        exported = build_spo_export_df(
            proc,
            dict(zip(assigned["山通番"], assigned["山工程"])),
            dict(zip(assigned["山通番"], assigned["実開始時間"])),
            deadline_exceeded_map=dict(zip(assigned["山通番"], assigned["締切超過"])),
        )
        return display, assigned, exported

    regular_only = shipments.loc[shipments["HINBAN"] != "SYNTH-T"].copy()
    baseline_display, baseline_assignment, _ = final_plan(regular_only)
    mixed_display, mixed_assignment, exported = final_plan(shipments)

    assert set(mixed_display["HINBAN"]) == set(shipments["HINBAN"])
    assert mixed_display["山通番"].nunique() == 1
    assert mixed_display["_is_set_bin"].astype(bool).any()
    assert (~mixed_display["_is_set_bin"].astype(bool)).any()
    assert ("高岡", "01", True) in set_unit_lookups
    assert not mixed_assignment["締切超過"].any()
    regular_yama = mixed_display.loc[~mixed_display["_is_set_bin"].astype(bool), "山通番"].iloc[0]
    baseline_yama = baseline_display["山通番"].iloc[0]
    regular_start = mixed_assignment.loc[mixed_assignment["山通番"] == regular_yama, "実開始時間"].iloc[0]
    baseline_start = baseline_assignment.loc[baseline_assignment["山通番"] == baseline_yama, "実開始時間"].iloc[0]
    assert regular_start == baseline_start == "22:05"

    output_path = tmp_path / "generated-mixed-plan.xlsx"
    exported.to_excel(output_path, index=False)
    readback = pd.read_excel(output_path)
    assert readback["パレット数"].sum() == len(shipments)
    exported_details = [
        (item["OData__x7d0d__x5165__x5148_"], item["NONYUHIBIN"], item["UKEIRE"])
        for raw in readback["GroupedData"]
        for item in json.loads(raw)
    ]
    expected_details = list(zip(shipments["納入先"], shipments["NONYUHIBIN"], shipments["UKEIRE"]))
    assert sorted(exported_details) == sorted(expected_details)
    assert not readback["締切超過"].any()
    assert set(readback["引取開始時間"]) == set(mixed_assignment["実開始時間"])

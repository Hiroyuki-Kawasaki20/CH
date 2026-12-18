# -*- coding: utf-8 -*-
"""CHかんばんセット — EDF + アイドル時間部分充填 貪欲スケジューラ。"""

from __future__ import annotations

from datetime import datetime
from typing import Dict, List, Optional, Tuple
import logging

import numpy as np
import pandas as pd

from ..models.constants import (
    BASE_ONE_TIME,
    BASE_PER_PAL,
    MIDDLE_WORK,
    PROC_MAIN,
    PROC_OVERFLOW,
    PROC_RELIEF,
    SHIFT_FIRST_TRIP_BUFFER_SECS, FIRST_BIN_RELEASE_BUFFER_SECS,
    PICKUP_DEADLINE_BUFFER_SECS,
    SPLIT_UKEIRE_ROUTES,
)
from ..utils.normalizer import _ZEN2HAN_DIGIT_COLON, _normalize_dest_name
from ..utils.master_map import build_master_map_with_duplicate_warning, resolve_with_ukeire_fallback
from .process_assigner import (
    _adjust_start_for_breaks,
    _breaks_for_proc,
    _calc_work_end_with_breaks,
    _cycle_aware_prev_floor_secs,
    _get_lane_count,
    _get_prev_bin_for_vendor,
    _is_hino_2lane_target,
    _is_truthy_flag,
    _legacy_assign_processes_by_arrival_time,
    _release_floor_secs,
    _schedule_work,
    _seconds_to_hhmm,
    _set_flag_main_limit_secs,
    _shift_index_for_secs,
    _shift_start_secs,
    _time_to_seconds,
    _to_operational_timeline_secs,
    compute_proc_details,
)

# process_assigner.py の既存値と一致
_SHIFT_START_SECS = [6 * 3600 + 25 * 60, 16 * 3600 + 40 * 60]
_ARRIVAL_BUFFER_SECS = 10 * 60
logger = logging.getLogger(__name__)


def cluster_by_store(rows: List[dict]) -> List[dict]:
    """同一束ねキーに異なるHINBANが同梱されるケースを1パレットに束ねる前処理。

    束ねルール:
    - 同一（山通番・ストア・便・受入・納入先）内でHINBANの種類が複数 → 全行を1行に束ねる（同梱）
    - 同一束ねキー内でHINBANが全て同一  → 束ねない（別行のまま維持）

    束ね時の代表値:
    - 締切・解禁・移動工数は先頭行の値をそのまま採用
    - 移動工数は1パレット=1回のみ計上（種類数ぶん二重計上しない）
    - 同梱したHINBANの一覧は _merged_hinban（list）に保持し、
      出力時に元の表現へ復元できるようにする

    Parameters
    ----------
    rows : list[dict]
        仕分けエンジンに渡す前の生行データ（list of dict）。

    Returns
    -------
    list[dict]
        クラスター化後の行データ。列名・データ型は変更しない。
    """
    if not rows:
        return list(rows)

    def _get_store(row: dict) -> str:
        return str(row.get("ストア", row.get("SYUKKASAKI", ""))).strip()

    def _get_hinban(row: dict) -> str:
        return str(row.get("HINBAN", "")).strip()

    def _norm_field(row: dict, name: str) -> str:
        v = row.get(name, "")
        if v is None or (isinstance(v, float) and pd.isna(v)):
            return ""
        return str(v).strip()

    def _bundle_key(row: dict) -> tuple:
        return (
            _norm_field(row, "山通番"),
            _get_store(row),
            _norm_field(row, "NONYUHIBIN"),
            _norm_field(row, "UKEIRE"),
            _norm_field(row, "納入先"),
        )

    # 束ねキー別にインデックスをグループ化（出現順を保持）
    bundle_indices: Dict[tuple, List[int]] = {}
    for i, row in enumerate(rows):
        bundle_key = _bundle_key(row)
        if bundle_key not in bundle_indices:
            bundle_indices[bundle_key] = []
        bundle_indices[bundle_key].append(i)

    consumed: set = set()
    result: List[dict] = []

    for i, row in enumerate(rows):
        if i in consumed:
            continue

        bundle_key = _bundle_key(row)
        group_idxs = bundle_indices[bundle_key]

        # この束ねキー内のHINBAN種類数を判定（出現順を保持した重複除去）
        hinbans_in_group = [_get_hinban(rows[j]) for j in group_idxs]
        seen_h: Dict[str, bool] = {}
        unique_hinbans: List[str] = []
        for h in hinbans_in_group:
            if h not in seen_h:
                seen_h[h] = True
                unique_hinbans.append(h)

        if len(unique_hinbans) <= 1:
            # 同一HINBAN（または空）のみ → 束ねずそのまま出力
            result.append(row)
        else:
            # 複数種のHINBAN → 先頭行（group_idxs[0]）を代表行として束ねる
            # 先頭行に到達したときだけ処理する
            if i != group_idxs[0]:
                continue
            merged = dict(rows[group_idxs[0]])  # 先頭行をコピー（移動工数は1回分のまま）
            merged["_merged_hinban"] = unique_hinbans
            # 出力時にSEBANGO等の同梱明細を復元できるよう、元行を保持する。
            merged["_merged_rows"] = [dict(rows[j]) for j in group_idxs]
            consumed.update(group_idxs)
            result.append(merged)

    return result


def _state_score(rows: List[dict], deadline_map: Dict[int, Optional[int]], work_map: Dict[int, int]) -> Tuple[int, int, int]:
    """目的関数: (ユニーク遅延山数, リリーフ遅延数, メイン遅延数)。"""
    late_main = _collect_late_yamas(rows, PROC_MAIN, deadline_map, work_map)
    late_relief = _collect_late_yamas(rows, PROC_RELIEF, deadline_map, work_map)
    return (len(set(late_main + late_relief)), len(late_relief), len(late_main))


def _lane_schedule_once(
    lane_end: int,
    lane_count: int,
    work_secs: int,
    start_floor: int,
) -> Tuple[int, int, int]:
    """単一レーンの次山開始/終了を返す（照合180秒 + 休憩補正込み）。"""
    next_idx = lane_count + 1
    inspection_delay = 180 if (next_idx >= 3 and next_idx % 2 == 1) else 0
    candidate = max(int(lane_end) + inspection_delay, int(start_floor or 0))
    start = _adjust_start_for_breaks(candidate, int(work_secs))
    end = _calc_work_end_with_breaks(start, int(work_secs))
    return start, end, inspection_delay


def _build_lane_schedule_rows(
    lane_rows: List[dict],
    work_map: Dict[int, int],
    start_floor_map: Dict[int, int],
    lane_start_secs: Optional[int] = None,
) -> List[dict]:
    """レーン順序から開始/終了時刻のシミュレーション結果を作る。"""
    start_secs = int(lane_start_secs if lane_start_secs is not None else min(_SHIFT_START_SECS))
    lane_end = start_secs
    lane_count = 0
    schedule_rows: List[dict] = []

    for idx, row in enumerate(lane_rows):
        yama_no = int(row.get("山通番", 0))
        work_secs = int(work_map.get(yama_no, row.get("引取工数_秒", 0) or 0))
        start_floor = int(start_floor_map.get(yama_no, row.get("開始時間_秒", 0) or 0))

        # 仮想山(-1)は「照合台数カウント」から除外する。
        # これにより通常山の照合判定(next_idx>=3 and 奇数)はOFF時と同じ並びになる。
        inspection_count = 0 if yama_no == -1 else lane_count
        start, end, inspection_delay = _lane_schedule_once(lane_end, inspection_count, work_secs, start_floor)
        schedule_rows.append(
            {
                "index": idx,
                "山通番": yama_no,
                "start_secs": int(start),
                "end_secs": int(end),
                "inspection_delay": int(inspection_delay),
                "row": row,
            }
        )
        lane_end = int(end)
        if yama_no != -1:
            lane_count += 1

    return schedule_rows


def _find_insertable_gaps(
    schedule_rows: List[dict],
    min_gap_secs: int,
    lane_start_secs: Optional[int] = None,
) -> List[dict]:
    """隙間探索: レーン内の空き時間から指定秒数以上の隙間を列挙する。"""
    gaps: List[dict] = []
    cursor = int(lane_start_secs if lane_start_secs is not None else min(_SHIFT_START_SECS))

    for item in schedule_rows:
        gap_start = int(cursor)
        gap_end = int(item["start_secs"])
        gap_secs = int(gap_end - gap_start)
        if gap_secs >= int(min_gap_secs):
            gaps.append(
                {
                    "insert_index": int(item["index"]),
                    "gap_start_secs": gap_start,
                    "gap_end_secs": gap_end,
                    "gap_secs": gap_secs,
                }
            )
        cursor = int(item["end_secs"])

    return gaps


def _select_first_gap_insertion(
    gaps: List[dict],
    virtual_work_secs: int,
    virtual_start_floor_secs: int,
    virtual_time_window: Optional[Tuple[int, int]] = None,
) -> Optional[dict]:
    """隙間探索: 最初に入る隙間へ仮想山を差し込む位置を返す。"""
    for gap in gaps:
        # 休憩補正と開始下限を考慮して、実際に作業開始できる時刻を決める。
        candidate_start = max(int(gap["gap_start_secs"]), int(virtual_start_floor_secs or 0))
        if virtual_time_window is not None:
            window_start, window_end = int(virtual_time_window[0]), int(virtual_time_window[1])
            candidate_start = max(candidate_start, window_start)
            if candidate_start >= window_end:
                continue

        start_secs = _adjust_start_for_breaks(candidate_start, int(virtual_work_secs))
        end_secs = _calc_work_end_with_breaks(start_secs, int(virtual_work_secs))

        if virtual_time_window is not None and end_secs > int(virtual_time_window[1]):
            continue
        if end_secs <= int(gap["gap_end_secs"]):
            return {
                "insert_index": int(gap["insert_index"]),
                "start_secs": int(start_secs),
                "end_secs": int(end_secs),
                "gap_start_secs": int(gap["gap_start_secs"]),
                "gap_end_secs": int(gap["gap_end_secs"]),
                "mode": "gap",
            }

    return None


def _select_push_insertion_by_deadline_margin(
    main_lane_rows: List[dict],
    virtual_row: dict,
    virtual_yama_no: int,
    work_map: Dict[int, int],
    start_floor_map: Dict[int, int],
    deadline_map: Dict[int, Optional[int]],
    lane_start_secs: Optional[int] = None,
) -> dict:
    """押し込み: 締切余裕が最も悪化しにくい位置を選ぶ。"""
    # 締切を持つ既存山が1つも無い場合は、後回しにせず先頭へ入れる。
    has_deadline = False
    for r in main_lane_rows:
        y = int(r.get("山通番", 0))
        if y == int(virtual_yama_no):
            continue
        if deadline_map.get(y) is not None:
            has_deadline = True
            break

    if not has_deadline:
        return {"insert_index": 0, "mode": "push_no_deadline"}

    best_idx = 0
    best_score: Optional[Tuple[int, int, int, int]] = None

    for idx in range(len(main_lane_rows) + 1):
        candidate_rows = list(main_lane_rows)
        candidate_rows.insert(idx, dict(virtual_row))
        schedule_rows = _build_lane_schedule_rows(candidate_rows, work_map, start_floor_map, lane_start_secs)

        margins: List[int] = []
        late_count = 0
        for item in schedule_rows:
            yama_no = int(item["山通番"])
            if yama_no == int(virtual_yama_no):
                continue
            ddl = deadline_map.get(yama_no)
            if ddl is None:
                continue
            margin = int(ddl) - int(item["end_secs"])
            margins.append(margin)
            if margin < 0:
                late_count += 1

        min_margin = min(margins) if margins else 10**9
        total_margin = int(sum(margins)) if margins else 10**9
        score = (int(late_count), -int(min_margin), -int(total_margin), int(idx))

        if best_score is None or score < best_score:
            best_score = score
            best_idx = idx

    return {"insert_index": int(best_idx), "mode": "push_deadline_margin"}


def _evacuate_existing_mountains_to_relief(
    main_lane_rows: List[dict],
    relief_lane_rows: List[dict],
    virtual_yama_no: int,
    work_map: Dict[int, int],
    start_floor_map: Dict[int, int],
    main_limit_end_secs: Optional[int],
    lane_start_secs: Optional[int] = None,
    relief_lane_start_secs: Optional[int] = None,
) -> dict:
    """リリーフ退避: メイン上限超過分を既存山だけ後ろから移す。"""
    current_main = list(main_lane_rows)
    current_relief = list(relief_lane_rows)
    evacuated_rows: List[dict] = []

    if main_limit_end_secs is None:
        return {
            "main_lane_rows": current_main,
            "relief_lane_rows": current_relief,
            "evacuated_rows": evacuated_rows,
            "main_schedule_rows": _build_lane_schedule_rows(current_main, work_map, start_floor_map, lane_start_secs),
            "relief_schedule_rows": _build_lane_schedule_rows(current_relief, work_map, start_floor_map, relief_lane_start_secs if relief_lane_start_secs is not None else lane_start_secs),
            "main_over_limit": False,
        }

    while True:
        main_schedule_rows = _build_lane_schedule_rows(current_main, work_map, start_floor_map, lane_start_secs)
        current_end = int(main_schedule_rows[-1]["end_secs"]) if main_schedule_rows else int(
            lane_start_secs if lane_start_secs is not None else min(_SHIFT_START_SECS)
        )
        if current_end <= int(main_limit_end_secs):
            break

        # 退避対象は「既存山のみ」。仮想山はメインに残す。
        pop_idx = None
        for i in range(len(current_main) - 1, -1, -1):
            if int(current_main[i].get("山通番", 0)) != int(virtual_yama_no):
                pop_idx = i
                break
        if pop_idx is None:
            break

        moved_row = current_main.pop(pop_idx)
        evacuated_rows.append(moved_row)
        # 後ろから抜いた順を元の時系列へ戻すため、先頭へ積む。
        current_relief.insert(0, moved_row)

    main_schedule_rows = _build_lane_schedule_rows(current_main, work_map, start_floor_map, lane_start_secs)
    relief_schedule_rows = _build_lane_schedule_rows(
        current_relief,
        work_map,
        start_floor_map,
        relief_lane_start_secs if relief_lane_start_secs is not None else lane_start_secs,
    )
    final_end = int(main_schedule_rows[-1]["end_secs"]) if main_schedule_rows else int(
        lane_start_secs if lane_start_secs is not None else min(_SHIFT_START_SECS)
    )
    over_limit = final_end > int(main_limit_end_secs)

    return {
        "main_lane_rows": current_main,
        "relief_lane_rows": current_relief,
        "evacuated_rows": evacuated_rows,
        "main_schedule_rows": main_schedule_rows,
        "relief_schedule_rows": relief_schedule_rows,
        "main_over_limit": bool(over_limit),
    }


def _revalidate_relief_deadlines(
    relief_schedule_rows: List[dict],
    deadline_map: Dict[int, Optional[int]],
) -> List[dict]:
    """リリーフ再検証: 退避した山がリリーフ工程でも締切に間に合うか確認する。"""
    checks: List[dict] = []
    for item in relief_schedule_rows:
        yama_no = int(item.get("山通番", 0))
        end_secs = int(item.get("end_secs", 0))
        ddl_secs = deadline_map.get(yama_no)
        is_on_time = True if ddl_secs is None else (end_secs <= int(ddl_secs))
        checks.append(
            {
                "山通番": yama_no,
                "実開始時間": _seconds_to_hhmm(int(item.get("start_secs", 0))),
                "実終了時間": _seconds_to_hhmm(end_secs),
                "締切時間": "" if ddl_secs is None else _seconds_to_hhmm(int(ddl_secs)),
                "締切内": bool(is_on_time),
            }
        )
    return checks


def insert_virtual_mountain_into_lane(
    main_lane_rows: List[dict],
    relief_lane_rows: Optional[List[dict]],
    virtual_row: dict,
    work_map: Dict[int, int],
    start_floor_map: Dict[int, int],
    deadline_map: Dict[int, Optional[int]],
    main_limit_end_secs: Optional[int],
    min_gap_secs: int = 10 * 60,
    virtual_time_window: Optional[Tuple[int, int]] = None,
    lane_start_secs: Optional[int] = None,
    relief_lane_start_secs: Optional[int] = None,
    latest_start_map: Optional[Dict[int, int]] = None,
    baseline_schedule_map: Optional[Dict[int, dict]] = None,
    priority_precedence_map: Optional[Dict[int, List[int]]] = None,
) -> dict:
    """Insert a virtual mountain only when the resulting plan preserves constraints."""
    current_main = [dict(row) for row in main_lane_rows]
    current_relief = [dict(row) for row in (relief_lane_rows or [])]
    virtual = dict(virtual_row)
    virtual_yama_no = int(virtual.get("山通番", -1))
    local_work_map = dict(work_map)
    local_start_floor_map = dict(start_floor_map)
    local_deadline_map = dict(deadline_map)
    local_work_map.setdefault(virtual_yama_no, int(virtual.get("引取工数_秒", 0) or 0))
    local_start_floor_map.setdefault(virtual_yama_no, int(virtual.get("開始時間_秒", 0) or 0))
    local_deadline_map.setdefault(virtual_yama_no, virtual.get("締め切り_秒"))

    relief_start = relief_lane_start_secs if relief_lane_start_secs is not None else lane_start_secs
    baseline_main = _build_lane_schedule_rows(current_main, local_work_map, local_start_floor_map, lane_start_secs)
    baseline_relief = _build_lane_schedule_rows(current_relief, local_work_map, local_start_floor_map, relief_start)
    earliest_main_start = min((int(row["start_secs"]) for row in baseline_main), default=None)
    virtual_floor = int(local_start_floor_map[virtual_yama_no])
    if earliest_main_start is not None:
        virtual_floor = max(virtual_floor, earliest_main_start)
    local_start_floor_map[virtual_yama_no] = virtual_floor

    gaps = _find_insertable_gaps(baseline_main, int(min_gap_secs), lane_start_secs)
    gap_plan = _select_first_gap_insertion(
        gaps=gaps,
        virtual_work_secs=local_work_map[virtual_yama_no],
        virtual_start_floor_secs=virtual_floor,
        virtual_time_window=virtual_time_window,
    )
    push_plan = _select_push_insertion_by_deadline_margin(
        main_lane_rows=current_main,
        virtual_row=virtual,
        virtual_yama_no=virtual_yama_no,
        work_map=local_work_map,
        start_floor_map=local_start_floor_map,
        deadline_map=local_deadline_map,
        lane_start_secs=lane_start_secs,
    )
    candidates = []
    if gap_plan is not None:
        candidates.append((int(gap_plan["insert_index"]), str(gap_plan.get("mode", "gap")), gap_plan))
    preferred_index = int(push_plan["insert_index"])
    candidates.extend(
        (index, str(push_plan.get("mode", "push")), None)
        for index in [preferred_index] + [i for i in range(len(current_main) + 1) if i != preferred_index]
    )

    baseline_lateness = {}
    baseline_end = {}
    baseline_start_lateness = {}
    latest_start_map = latest_start_map or {}
    priority_precedence_map = priority_precedence_map or {}
    baseline_schedule_provided = baseline_schedule_map is not None
    baseline_schedule_map = baseline_schedule_map or {}
    existing_yamas = {int(row["山通番"]) for row in current_main + current_relief}
    if baseline_schedule_provided and any(
        baseline_schedule_map.get(yama_no, {}).get("start_secs") is None
        or baseline_schedule_map.get(yama_no, {}).get("end_secs") is None
        for yama_no in existing_yamas
    ):
        return {
            "inserted": False,
            "insert_mode": None,
            "insert_index": None,
            "virtual_yama_no": virtual_yama_no,
            "main_lane_rows": current_main,
            "relief_lane_rows": current_relief,
            "main_schedule_rows": baseline_main,
            "relief_schedule_rows": baseline_relief,
            "evacuated_existing_rows": [],
            "main_over_limit": False,
            "relief_deadline_checks": _revalidate_relief_deadlines(baseline_relief, local_deadline_map),
        }
    for row in baseline_main + baseline_relief:
        yama_no = int(row["山通番"])
        actual_baseline = baseline_schedule_map.get(yama_no, {})
        baseline_start_secs = int(actual_baseline.get("start_secs", row["start_secs"]))
        baseline_end_secs = int(actual_baseline.get("end_secs", row["end_secs"]))
        deadline = local_deadline_map.get(yama_no)
        baseline_end[yama_no] = baseline_end_secs
        baseline_lateness[yama_no] = max(0, baseline_end_secs - int(deadline)) if deadline is not None else 0
        latest_start = latest_start_map.get(yama_no)
        baseline_start_lateness[yama_no] = (
            max(0, baseline_start_secs - int(latest_start)) if latest_start is not None else 0
        )

    for insert_index, insert_mode, selected_gap in candidates:
        candidate_main = list(current_main)
        candidate_main.insert(insert_index, virtual)
        result = _evacuate_existing_mountains_to_relief(
            main_lane_rows=candidate_main,
            relief_lane_rows=current_relief,
            virtual_yama_no=virtual_yama_no,
            work_map=local_work_map,
            start_floor_map=local_start_floor_map,
            main_limit_end_secs=main_limit_end_secs,
            lane_start_secs=lane_start_secs,
            relief_lane_start_secs=relief_start,
        )
        if result["main_over_limit"]:
            continue
        final_rows = result["main_schedule_rows"] + result["relief_schedule_rows"]
        final_by_yama = {int(row["山通番"]): row for row in final_rows}
        virtual_schedule = final_by_yama.get(virtual_yama_no)
        if virtual_schedule is None:
            continue
        if virtual_time_window is not None:
            window_start, window_end = map(int, virtual_time_window)
            if int(virtual_schedule["start_secs"]) < window_start or int(virtual_schedule["end_secs"]) > window_end:
                continue
        if selected_gap is not None and (
            int(virtual_schedule["start_secs"]) < int(selected_gap["gap_start_secs"])
            or int(virtual_schedule["end_secs"]) > int(selected_gap["gap_end_secs"])
        ):
            continue

        valid = True
        for row in final_rows:
            yama_no = int(row["山通番"])
            if yama_no == virtual_yama_no:
                continue
            deadline = local_deadline_map.get(yama_no)
            if deadline is None:
                if int(row["end_secs"]) > baseline_end.get(yama_no, int(row["end_secs"])):
                    valid = False
                    break
            else:
                lateness = max(0, int(row["end_secs"]) - int(deadline))
                if lateness > baseline_lateness.get(yama_no, 0):
                    valid = False
                    break
            latest_start = latest_start_map.get(yama_no)
            if latest_start is not None:
                start_lateness = max(0, int(row["start_secs"]) - int(latest_start))
                if start_lateness > baseline_start_lateness.get(yama_no, 0):
                    valid = False
                    break
        if not valid:
            continue
        for set_yama, prior_regular_yamas in priority_precedence_map.items():
            set_row = final_by_yama.get(int(set_yama))
            if set_row is None or set_row.get("start_secs") is None:
                valid = False
                break
            for regular_yama in prior_regular_yamas:
                regular_row = final_by_yama.get(int(regular_yama))
                if regular_row is None or regular_row.get("end_secs") is None:
                    valid = False
                    break
                if int(set_row["start_secs"]) < int(regular_row["end_secs"]):
                    valid = False
                    break
            if not valid:
                break
        if not valid:
            continue

        return {
            "inserted": True,
            "insert_mode": insert_mode,
            "insert_index": insert_index,
            "virtual_yama_no": virtual_yama_no,
            "main_lane_rows": result["main_lane_rows"],
            "relief_lane_rows": result["relief_lane_rows"],
            "main_schedule_rows": result["main_schedule_rows"],
            "relief_schedule_rows": result["relief_schedule_rows"],
            "evacuated_existing_rows": result["evacuated_rows"],
            "main_over_limit": False,
            "relief_deadline_checks": _revalidate_relief_deadlines(result["relief_schedule_rows"], local_deadline_map),
        }

    return {
        "inserted": False,
        "insert_mode": None,
        "insert_index": None,
        "virtual_yama_no": virtual_yama_no,
        "main_lane_rows": current_main,
        "relief_lane_rows": current_relief,
        "main_schedule_rows": baseline_main,
        "relief_schedule_rows": baseline_relief,
        "evacuated_existing_rows": [],
        "main_over_limit": False,
        "relief_deadline_checks": _revalidate_relief_deadlines(baseline_relief, local_deadline_map),
    }

def aggregate_proc_details_to_mountains(
    proc_details: pd.DataFrame,
    yama_set: set,
    start_time_map: Optional[Dict[int, str]] = None,
) -> List[dict]:
    """
    【案2実装】明細行を山ごとに集約し、各山の最初の1行を代表行として抽出。
    
    背景：
      - 入力proc_detailsには複数の明細行がある（山1が2行、山2が2行など）
      - スケジューラが明細行のまま処理すると、同じ山が複数回schedule_rowsに登場し、
        後勝ち上書きで時刻がずれる問題が発生していた
      - この関数で「山7行」に集約することで、各山が1行のみになり、
        後勝ちなしで正しい時刻が選ばれる
    
        入力：
      - proc_details: 明細行のDataFrame（山1が複数行あるなど）
      - yama_set: 対象とする山通番のセット（main_yamas | relief_yamas）
            - start_time_map: OFF時に確定した山ごとの実開始時間（HH:MM）
                ※ OFF時内部順（実開始時間順＋同時刻は山通番）を再現するために使用
    
    出力：
      - 山ごとに1行ずつの辞書リスト（合計N行、重複なし）
      - 実際の工数計算（work_map）は別途 _mountain_context() で集約済みなので、
        ここでは「コンテキスト」を保持するだけでよい
      - 最初の1行を代表とすることで、全ての必要な情報が保持される
    
    使用箇所：
      - gui.py Step 5-2: ON時のみ
      - OFF時は assign_processes_by_arrival_time に任せ、この関数は使わない
    """
    if proc_details is None or proc_details.empty:
        return []

    representative_rows: List[dict] = []
    safe_start_time_map = start_time_map or {}

    # ① 各山の代表行（最初の1行）を取得
    for yama_no in yama_set:
        # 各山の明細行をフィルタリング
        sub = proc_details[proc_details["山通番"] == int(yama_no)]

        if not sub.empty:
            # 最初の1行を代表行として抽出
            # （全ての必要な列が揃っているため、この1行でスケジューラに十分）
            rep = sub.iloc[0].to_dict()

            # OFF時で確定した実開始時間があれば、同じ列名「実開始時間」に反映して
            # OFF時内部計算の並びキー（実開始時間）をそのまま再現する。
            if int(yama_no) in safe_start_time_map:
                rep["実開始時間"] = str(safe_start_time_map.get(int(yama_no), ""))

            representative_rows.append(rep)

    # ② OFF時と同じキーでソート: 実開始時間（秒）昇順
    # ③ 同時刻は山通番昇順でタイブレーク
    representative_rows.sort(
        key=lambda r: (
            _time_to_seconds(str(r.get("実開始時間", ""))) is None,
            _time_to_seconds(str(r.get("実開始時間", ""))) or float("inf"),
            int(r.get("山通番", 0)),
        )
    )

    return representative_rows


def _mountain_context(
    proc_details: pd.DataFrame,
    master_df: pd.DataFrame,
    *,
    split_candidate: bool = False,
) -> Tuple[List[dict], Dict[int, int], Dict[int, int], Dict[int, Optional[int]]]:
    """既存式で山ごとの工数/締切/開始下限を構築する。"""
    if proc_details is None or proc_details.empty:
        return [], {}, {}, {}

    df = proc_details.copy()
    df["移動工数"] = pd.to_numeric(df.get("移動工数", np.nan), errors="coerce")

    if master_df is None or master_df.empty:
        if split_candidate:
            raise ValueError("分割候補の開始下限を確定できません: 入車時間マスタが空です")
        info = []
        prev_floor = {}
        for yama, sub in df.groupby("山通番", sort=True):
            pal = int(sub.shape[0])
            max_cost = float(sub["移動工数"].max()) if sub["移動工数"].notna().any() else 0.0
            work = int(np.round(max_cost + BASE_ONE_TIME + ((pal - 1) * MIDDLE_WORK) + (pal * BASE_PER_PAL), 0))
            y = int(yama)
            info.append({"山通番": y, "引取工数_秒": work, "締め切り_秒": None, "開始時間_秒": 0})
            prev_floor[y] = 0
        work_map = {m["山通番"]: int(m["引取工数_秒"]) for m in info}
        ddl_map = {m["山通番"]: m.get("締め切り_秒") for m in info}
        return info, prev_floor, work_map, ddl_map

    master = master_df.copy()
    master["OData_納入先"] = master["OData_納入先"].astype(str).str.strip().apply(_normalize_dest_name)
    master["NONYUHIBIN"] = master["NONYUHIBIN"].astype(str).str.strip().str.translate(_ZEN2HAN_DIGIT_COLON)
    master["入車時間"] = master["入車時間"].astype(str).str.strip()
    master_map = build_master_map_with_duplicate_warning(
        master.to_dict("records"), ("OData_納入先", "NONYUHIBIN"), "入車時間", logger
    )
    has_set_flag_col = "セットありフラグ" in master.columns
    set_flag_map = build_master_map_with_duplicate_warning(
        master.to_dict("records"),
        ("OData_納入先", "NONYUHIBIN"),
        "セットありフラグ",
        logger,
        value_formatter=_is_truthy_flag,
    )

    vendor_shift_first_bin: Dict[Tuple[str, int], str] = {}
    vendor_shift_first_offset: Dict[Tuple[str, int], int] = {}
    for (v, bin_no), pickup_time in master_map.items():
        ts = _to_operational_timeline_secs(_time_to_seconds(pickup_time))
        if ts is None:
            continue
        shift_idx = _shift_index_for_secs(ts)
        shift_start = _shift_start_secs(shift_idx)
        offset = (ts - shift_start) % (24 * 3600)
        key = (v, shift_idx)
        if key not in vendor_shift_first_offset or offset < vendor_shift_first_offset[key]:
            vendor_shift_first_offset[key] = offset
            vendor_shift_first_bin[key] = str(bin_no).strip()

    vendor_time_groups: Dict[str, Dict[int, List[str]]] = {}
    for (v, bin_no), pickup_time in master_map.items():
        vendor_time_groups.setdefault(v, {})
        ts = _to_operational_timeline_secs(_time_to_seconds(pickup_time))
        if ts is None:
            continue
        mins = int(ts) // 60
        vendor_time_groups[v].setdefault(mins, []).append(bin_no)

    vendor_sorted_groups: Dict[str, List[Tuple[int, List[str]]]] = {}
    for v, time_dict in vendor_time_groups.items():
        sorted_times = sorted(time_dict.keys())
        vendor_sorted_groups[v] = [(t, time_dict[t]) for t in sorted_times]

    vendor_bin_numbers: Dict[str, List[int]] = {}
    for (v, bin_no), _ in master_map.items():
        try:
            bn = int(str(bin_no).strip())
        except Exception:
            continue
        vendor_bin_numbers.setdefault(v, set()).add(bn)
    vendor_bin_numbers = {v: sorted(list(bset)) for v, bset in vendor_bin_numbers.items()}

    def _get_prev_group_time(vendor: str, current_mins: int) -> Optional[int]:
        if vendor not in vendor_sorted_groups:
            return None
        groups = vendor_sorted_groups[vendor]
        prev_time = None
        for time_mins, _ in groups:
            if time_mins >= current_mins:
                break
            prev_time = time_mins
        return prev_time

    def _calendar_arrival_order(nony: str, pickup: str) -> Optional[int]:
        try:
            delivery_day = datetime.strptime(nony[:8], "%Y%m%d").toordinal()
            return delivery_day * 24 * 3600 + _time_to_seconds(pickup)
        except (TypeError, ValueError):
            return None

    info: List[dict] = []
    prev_arrival_floor_map: Dict[int, int] = {}

    for yama, sub in df.groupby("山通番", sort=True):
        yama_int = int(yama)
        pal = int(sub.shape[0])
        max_cost = float(sub["移動工数"].max()) if sub["移動工数"].notna().any() else 0.0
        pick_cost_secs = int(np.round(max_cost + BASE_ONE_TIME + ((pal - 1) * MIDDLE_WORK) + (pal * BASE_PER_PAL), 0))

        deadline_secs = None
        start_time_secs = None
        prev_arrival_floor_secs = None
        latest_start_secs = None
        regular_arrival_secs = None
        set_arrival_secs = None
        regular_arrival_order = None
        set_arrival_order = None
        regular_arrival_order_unknown = False
        set_arrival_order_unknown = False

        for _, row in sub.iterrows():
            _dest_raw = str(row.get("納入先", "")).strip()
            if not _dest_raw:
                _dest_raw = str(row.get("OData_納入先", "")).strip()
            if not _dest_raw:
                _dest_raw = str(row.get("SYUKKASAKI", "")).strip()
            vendor = _normalize_dest_name(_dest_raw)
            nony = str(row.get("NONYUHIBIN", "")).strip().translate(_ZEN2HAN_DIGIT_COLON)
            order2 = nony[-2:] if len(nony) >= 2 else ""
            if not vendor or not order2:
                if split_candidate:
                    raise ValueError("分割候補の開始下限を確定できません: 納入先または便番号が空です")
                continue

            _ukeire = str(row.get("UKEIRE", "")).strip()
            lookup_vendor = (
                f"{vendor}-{_ukeire}" if (vendor in SPLIT_UKEIRE_ROUTES and _ukeire) else vendor
            )
            _pickup, _resolved = resolve_with_ukeire_fallback(
                master_map,
                vendor,
                lookup_vendor,
                order2,
                logger=logger,
                label="scheduler入車時間マスタ",
            )
            if _resolved is not None:
                lookup_vendor = _resolved
            pickup = _pickup or ""
            if not pickup:
                if split_candidate:
                    raise ValueError(f"分割候補の開始下限を確定できません: {lookup_vendor} {order2}")
                continue
            pickup_secs = _to_operational_timeline_secs(_time_to_seconds(pickup))
            if pickup_secs is None:
                if split_candidate:
                    raise ValueError(f"分割候補の開始下限を確定できません: {lookup_vendor} {order2}")
                continue

            arrival_order = _calendar_arrival_order(nony, pickup)
            set_flag = bool(set_flag_map.get((lookup_vendor, order2), False))
            if set_flag:
                set_arrival_secs = int(pickup_secs) if set_arrival_secs is None else min(set_arrival_secs, int(pickup_secs))
                if arrival_order is None:
                    set_arrival_order = None
                    set_arrival_order_unknown = True
                elif not set_arrival_order_unknown:
                    set_arrival_order = arrival_order if set_arrival_order is None else min(set_arrival_order, arrival_order)
            else:
                regular_arrival_secs = int(pickup_secs) if regular_arrival_secs is None else min(regular_arrival_secs, int(pickup_secs))
                if arrival_order is None:
                    regular_arrival_order = None
                    regular_arrival_order_unknown = True
                elif not regular_arrival_order_unknown:
                    regular_arrival_order = arrival_order if regular_arrival_order is None else min(regular_arrival_order, arrival_order)
            shift_idx = _shift_index_for_secs(pickup_secs)
            latest_start_secs = int(pickup_secs) if latest_start_secs is None else min(latest_start_secs, int(pickup_secs))
            strict_deadline = max(0, int(pickup_secs) - PICKUP_DEADLINE_BUFFER_SECS)
            is_first_trip_in_shift = (vendor_shift_first_bin.get((lookup_vendor, shift_idx), "") == order2)

            if split_candidate:
                if not has_set_flag_col or set_flag or _is_hino_2lane_target(vendor):
                    raise ValueError(f"分割候補の開始下限を確定できません: 未対応の便 {lookup_vendor} {order2}")
                if is_first_trip_in_shift:
                    st = _shift_start_secs(shift_idx) + SHIFT_FIRST_TRIP_BUFFER_SECS
                    st_prev = 0
                    try:
                        first_bin = int(order2)
                    except ValueError as exc:
                        raise ValueError(f"分割候補の開始下限を確定できません: {lookup_vendor} {order2}") from exc
                    prev_bin = _get_prev_bin_for_vendor(
                        lookup_vendor, first_bin, vendor_bin_numbers, allow_wrap=False, offset=1,
                    )
                    prev_pickup = master_map.get((lookup_vendor, prev_bin), "")
                    prev_secs = _to_operational_timeline_secs(_time_to_seconds(prev_pickup)) if prev_pickup else None
                    if prev_secs is not None and prev_secs < pickup_secs:
                        st_prev = prev_secs + _ARRIVAL_BUFFER_SECS
                else:
                    try:
                        current_bin = int(order2)
                    except ValueError as exc:
                        raise ValueError(f"分割候補の開始下限を確定できません: {lookup_vendor} {order2}") from exc
                    bins = vendor_bin_numbers.get(lookup_vendor, [])
                    if current_bin not in bins or len(bins) < 2:
                        raise ValueError(f"分割候補の開始下限を確定できません: 前便不明 {lookup_vendor} {order2}")
                    prev_bin = _get_prev_bin_for_vendor(
                        lookup_vendor, current_bin, vendor_bin_numbers, allow_wrap=True, offset=1,
                    )
                    prev_pickup = master_map.get((lookup_vendor, prev_bin), "")
                    prev_secs = _to_operational_timeline_secs(_time_to_seconds(prev_pickup)) if prev_pickup else None
                    if prev_secs is None:
                        raise ValueError(f"分割候補の開始下限を確定できません: 前便不明 {lookup_vendor} {order2}")
                    st = _cycle_aware_prev_floor_secs(prev_secs, pickup_secs)
                    st_prev = st
            elif not has_set_flag_col:
                if vendor == "武部":
                    mins = pickup_secs // 60
                    prev_group_time = _get_prev_group_time(vendor, mins)
                    if prev_group_time is not None:
                        st = (prev_group_time + 10) * 60
                        st_prev = st
                    else:
                        st = 0
                        st_prev = 0
                else:
                    try:
                        current_bin = int(order2)
                        lane_count = _get_lane_count(vendor)
                        prev_bin = _get_prev_bin_for_vendor(
                            vendor,
                            current_bin,
                            vendor_bin_numbers,
                            allow_wrap=False,
                            offset=lane_count if _is_hino_2lane_target(vendor) else 1,
                            lane_parity=(current_bin % 2) if _is_hino_2lane_target(vendor) and lane_count == 2 else None,
                        )
                        if prev_bin is not None:
                            prev_pickup = master_map.get((lookup_vendor, prev_bin), "")
                            prev_secs = _to_operational_timeline_secs(_time_to_seconds(prev_pickup)) if prev_pickup else None
                            if prev_secs is not None:
                                st = prev_secs + 10 * 60
                                st_prev = st
                            else:
                                st = 0
                                st_prev = 0
                        else:
                            st = 0
                            st_prev = 0
                    except (ValueError, TypeError):
                        st = 0
                        st_prev = 0
            elif set_flag:
                if vendor == "武部":
                    mins = pickup_secs // 60
                    prev_group_time = _get_prev_group_time(vendor, mins)
                    if prev_group_time is not None:
                        st = (prev_group_time + 10) * 60
                        st_prev = st
                    else:
                        st = pickup_secs + 10 * 60
                        st_prev = st
                else:
                    try:
                        current_bin = int(order2)
                        lane_count = _get_lane_count(vendor)
                        prev_bin = _get_prev_bin_for_vendor(
                            vendor,
                            current_bin,
                            vendor_bin_numbers,
                            allow_wrap=True,
                            offset=lane_count if _is_hino_2lane_target(vendor) else 1,
                            lane_parity=(current_bin % 2) if _is_hino_2lane_target(vendor) and lane_count == 2 else None,
                        )
                        if prev_bin is not None:
                            prev_pickup = master_map.get((lookup_vendor, prev_bin), "")
                            prev_secs = _to_operational_timeline_secs(_time_to_seconds(prev_pickup)) if prev_pickup else None
                            if prev_secs is not None:
                                st = prev_secs + 10 * 60
                                st_prev = st
                            else:
                                st = 0
                                st_prev = 0
                        else:
                            st = 0
                            st_prev = 0
                    except (ValueError, TypeError):
                        st = 0
                        st_prev = 0
            elif is_first_trip_in_shift:
                st = _shift_start_secs(shift_idx) + SHIFT_FIRST_TRIP_BUFFER_SECS
                try:
                    current_bin = int(order2)
                    prev_bin = _get_prev_bin_for_vendor(
                        vendor,
                        current_bin,
                        vendor_bin_numbers,
                        allow_wrap=False,
                        offset=1,
                    )
                    if prev_bin is not None:
                        prev_pickup = master_map.get((lookup_vendor, prev_bin), "")
                        prev_secs = _to_operational_timeline_secs(_time_to_seconds(prev_pickup)) if prev_pickup else None
                        st_prev = (prev_secs + 10 * 60) if prev_secs is not None else 0
                    else:
                        st_prev = 0
                except (ValueError, TypeError):
                    st_prev = 0
            elif vendor == "武部":
                mins = pickup_secs // 60
                prev_group_time = _get_prev_group_time(vendor, mins)
                if prev_group_time is not None:
                    st = (prev_group_time + 10) * 60
                    st_prev = st
                else:
                    st = pickup_secs + 10 * 60
                    st_prev = st
            else:
                try:
                    current_bin = int(order2)
                    lane_count = _get_lane_count(vendor)
                    prev_bin = _get_prev_bin_for_vendor(
                        vendor,
                        current_bin,
                        vendor_bin_numbers,
                        allow_wrap=True,
                        offset=lane_count if _is_hino_2lane_target(vendor) else 1,
                        lane_parity=(current_bin % 2) if _is_hino_2lane_target(vendor) and lane_count == 2 else None,
                    )
                    if prev_bin is not None:
                        prev_pickup = master_map.get((lookup_vendor, prev_bin), "")
                        prev_secs = _to_operational_timeline_secs(_time_to_seconds(prev_pickup)) if prev_pickup else None
                        if prev_secs is not None:
                            st = prev_secs + 10 * 60
                            st_prev = st
                        else:
                            st = 0
                            st_prev = 0
                    else:
                        st = 0
                        st_prev = 0
                except (ValueError, TypeError):
                    st = 0
                    st_prev = 0

            effective_deadline = strict_deadline
            if has_set_flag_col and set_flag:
                limit_from_st = _set_flag_main_limit_secs(_shift_index_for_secs(int(st))) if (st is not None and st > 0) else 0
                limit_from_pickup = _set_flag_main_limit_secs(shift_idx)
                effective_deadline = max(effective_deadline, limit_from_st, limit_from_pickup)

            if deadline_secs is None or effective_deadline < deadline_secs:
                deadline_secs = effective_deadline
            if start_time_secs is None or st > start_time_secs:
                start_time_secs = st
            if prev_arrival_floor_secs is None or st_prev > prev_arrival_floor_secs:
                prev_arrival_floor_secs = st_prev

        info.append(
            {
                "山通番": yama_int,
                "引取工数_秒": pick_cost_secs,
                "締め切り_秒": deadline_secs,
                "開始時間_秒": int(start_time_secs or 0),
                "入車時間_秒": latest_start_secs,
                "通常便入車_秒": regular_arrival_secs,
                "セット便入車_秒": set_arrival_secs,
                "通常便入車_日時順": regular_arrival_order,
                "セット便入車_日時順": set_arrival_order,
                "セット単独山": set_arrival_secs is not None and regular_arrival_secs is None,
            }
        )
        prev_arrival_floor_map[yama_int] = int(prev_arrival_floor_secs or 0)

    work_map = {m["山通番"]: int(m["引取工数_秒"]) for m in info}
    ddl_map = {m["山通番"]: m.get("締め切り_秒") for m in info}
    return info, prev_arrival_floor_map, work_map, ddl_map


def rescue_overflow_splits(
    display_details: pd.DataFrame,
    proc_details: pd.DataFrame,
    assigned: pd.DataFrame,
    master_df: pd.DataFrame,
    previous_lane_end_times: Optional[Dict[str, int]],
    lane_end_times: Dict[str, int],
) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, Dict[str, int]]:
    """通常割当を固定し、2パレットのあふれ山を空き枠だけで救済する。"""
    display = display_details.copy()
    details = proc_details.copy()
    result = assigned.copy()
    ends = dict(lane_end_times)
    split_adopted = False
    exact_times = "_start_secs" in result.columns or "_end_secs" in result.columns
    if result.empty or details.empty or display.empty:
        return display, details, result, ends
    if not details.index.is_unique or not display.index.is_unique:
        logger.warning("分割救済を見送りました: 明細のインデックスが重複しています")
        return display, details, result, ends

    identity_cols = ["納入先", "UKEIRE", "NONYUHIBIN", "ストア", "HINBAN"]
    if not all(c in display.columns and c in details.columns for c in identity_cols):
        logger.warning("分割救済を見送りました: 明細の対応を確認できません")
        return display, details, result, ends
    if result["山通番"].duplicated().any():
        logger.warning("分割救済を見送りました: 工程割当の山番号が重複しています")
        return display, details, result, ends
    if (set(result["山通番"]) != set(details["山通番"])
            or set(result["山通番"]) != set(display["山通番"])):
        logger.warning("分割救済を見送りました: 明細と工程割当の山番号が一致しません")
        return display, details, result, ends
    if exact_times and not all(col in result.columns for col in ("_start_secs", "_end_secs")):
        logger.warning("分割救済を見送りました: 内部開始・終了秒が揃っていません")
        return display, details, result, ends

    def row_key(row):
        return tuple(str(row[col]).strip() for col in identity_cols)

    def work_for(sub):
        costs = pd.to_numeric(sub["移動工数"], errors="coerce")
        if costs.empty or costs.isna().any() or not np.isfinite(costs).all() or (costs < 0).any():
            return None
        pal = len(sub)
        return int(np.round(costs.max() + BASE_ONE_TIME + (pal - 1) * MIDDLE_WORK + pal * BASE_PER_PAL))

    def timeline(value):
        return _to_operational_timeline_secs(_time_to_seconds(str(value)))

    def scheduled_bounds(row, work):
        if work is None:
            return None
        lane = row["山工程"]
        if exact_times:
            values = pd.to_numeric(pd.Series([row["_start_secs"], row["_end_secs"]]), errors="coerce")
            if (values.isna().any() or not np.isfinite(values).all()
                    or (values < 0).any() or not values.eq(np.floor(values)).all()):
                return None
            start, end = (int(value) for value in values)
            if (_calc_work_end_with_breaks(start, work, break_times=_breaks_for_proc(lane)) != end
                    or str(row.get("実開始時間", "")) != _seconds_to_hhmm(start % (24 * 3600))
                    or str(row.get("実終了時間", "")) != _seconds_to_hhmm(end % (24 * 3600))):
                return None
            return start, end
        start = timeline(row.get("実開始時間", ""))
        if start is None:
            return None
        end = _calc_work_end_with_breaks(start, work, break_times=_breaks_for_proc(lane))
        if str(row.get("実終了時間", "")) != _seconds_to_hhmm(end % (24 * 3600)):
            return None
        # 内部秒を持たない従来の呼び出しでは終了分の上端を使う。
        return start, end - end % 60 + 59

    def build_lanes(excluded):
        lanes = {PROC_MAIN: [], PROC_RELIEF: []}
        for _, row in result.iterrows():
            yama = int(row["山通番"])
            if yama == excluded or row["山工程"] == PROC_OVERFLOW:
                continue
            lane = row["山工程"]
            if lane not in lanes:
                return None
            sub = details[details["山通番"] == yama]
            work = work_for(sub)
            bounds = scheduled_bounds(row, work)
            if bounds is None or pd.isna(row.get("照合追加180秒")):
                logger.warning(
                    "固定山%sの時刻を検証できません: 工程=%s 表示=%s..%s 内部秒=%s..%s 工数=%s",
                    yama, lane, row.get("実開始時間"), row.get("実終了時間"),
                    row.get("_start_secs"), row.get("_end_secs"), work,
                )
                return None
            start, end = bounds
            lanes[lane].append({"existing": True, "山通番": yama, "start": start, "end": end,
                                "inspection": bool(row["照合追加180秒"])})
        for lane in lanes:
            lanes[lane].sort(key=lambda row: row["start"])
        return lanes

    def find_placement(lanes, jobs, fixed_set_starts):
        # 2件までの候補を、固定済み作業の前後と両工程へ挿入する。
        positions = [(lane, pos) for lane in (PROC_MAIN, PROC_RELIEF)
                     for pos in range(len(lanes[lane]) + 1)]
        for first in positions:
            trial = {lane: list(rows) for lane, rows in lanes.items()}
            trial[first[0]].insert(first[1], jobs[0])
            second_positions = [(lane, pos) for lane in (PROC_MAIN, PROC_RELIEF)
                                for pos in range(len(trial[lane]) + 1)]
            for second in second_positions if len(jobs) == 2 else [None]:
                ordered = {lane: list(rows) for lane, rows in trial.items()}
                if second is not None:
                    ordered[second[0]].insert(second[1], jobs[1])
                placements = {}
                valid = True
                for lane, rows in ordered.items():
                    prev_end = int((previous_lane_end_times or {}).get(lane, 0) or 0)
                    inserted_before = False
                    for index, row in enumerate(rows):
                        _, _, inspection_delay = _schedule_work(0, index, 0)
                        inspection = bool(inspection_delay)
                        earliest = prev_end + inspection_delay
                        if row.get("existing"):
                            # 追加山より前の固定山は確定時刻のまま扱う。最終直列化は先頭の開始を
                            # 分表示から取り直すため、秒付き引継ぎより最大59秒早い場合がある。
                            if (inspection != row["inspection"]
                                    or (inserted_before and earliest > row["start"])):
                                valid = False
                                break
                            prev_end = row["end"]
                            continue
                        inserted_before = True
                        start = max(earliest, _release_floor_secs(row))
                        # 出力が分単位のため、秒を切り上げても成立する場合だけ採用する。
                        start = ((start + 59) // 60) * 60
                        start = _adjust_start_for_breaks(start, row["引取工数_秒"],
                                                         break_times=_breaks_for_proc(lane))
                        end = _calc_work_end_with_breaks(start, row["引取工数_秒"],
                                                         break_times=_breaks_for_proc(lane))
                        deadline = row["締め切り_秒"]
                        if end > deadline:
                            valid = False
                            break
                        placements[row["山通番"]] = (lane, start, end, inspection)
                        prev_end = end
                    if not valid:
                        break
                if valid:
                    for yama, (_, _, end, _) in placements.items():
                        job = next((item for item in jobs if item["山通番"] == yama), None)
                        if (job is None or job.get("セット単独山") is None
                                or fixed_set_starts is None):
                            valid = False
                            break
                        if job.get("セット単独山") is False:
                            regular_arrival = job.get("通常便入車_日時順")
                            for set_start, set_arrival, set_yama in fixed_set_starts:
                                if regular_arrival is None or set_arrival is None:
                                    valid = False
                                    break
                                if regular_arrival <= set_arrival and end > set_start:
                                    valid = False
                                    break
                            if not valid:
                                break
                    if valid:
                        return placements
        return None

    for yama in result.loc[result["山工程"] == PROC_OVERFLOW, "山通番"].tolist():
        yama = int(yama)
        sub = details[details["山通番"] == yama]
        visible = display[display["山通番"] == yama]
        if len(sub) != 2 or len(visible) != 2:
            continue
        mixed_work = work_for(sub)
        if mixed_work is None:
            logger.warning("山%sの分割救済を見送りました: 工数を確定できません", yama)
            continue
        if ("サイズ種類" not in sub.columns
                or sub["サイズ種類"].astype(str).str.strip().eq("17").any()
                or sub["納入先"].map(_normalize_dest_name).eq("武部").any()):
            logger.info("山%sの分割救済を見送りました: 未対応のサイズまたは納入先です", yama)
            continue
        detail_keys = [row_key(row) for _, row in sub.iterrows()]
        display_keys = [row_key(row) for _, row in visible.iterrows()]
        if len(set(detail_keys)) != 2 or set(detail_keys) != set(display_keys):
            continue
        new_yama = int(max(result["山通番"].max(), details["山通番"].max())) + 1
        trial_details = sub.copy()
        trial_details.iloc[1, trial_details.columns.get_loc("山通番")] = new_yama
        try:
            jobs, job_prev_floors, _, _ = _mountain_context(trial_details, master_df, split_candidate=True)
            mixed, mixed_prev_floors, _, _ = _mountain_context(sub, master_df, split_candidate=True)
        except ValueError as exc:
            logger.warning("山%sの分割救済を見送りました: %s", yama, exc)
            continue
        if (len(jobs) != 2 or any(job["締め切り_秒"] is None for job in jobs)
                or jobs[0]["締め切り_秒"] == jobs[1]["締め切り_秒"]):
            continue
        for job in jobs:
            job["開始時間_秒"] = max(job["開始時間_秒"], job_prev_floors[job["山通番"]])
        for job in mixed:
            job["開始時間_秒"] = max(job["開始時間_秒"], mixed_prev_floors[job["山通番"]])
        lanes = build_lanes(yama)
        if lanes is None:
            logger.warning("山%sの分割救済を見送りました: 確定済み工程を検証できません", yama)
            continue
        fixed_set_starts = []
        for lane_rows in lanes.values():
            for fixed in lane_rows:
                fixed_details = details[details["山通番"] == fixed["山通番"]]
                try:
                    fixed_info, _, _, _ = _mountain_context(fixed_details, master_df)
                except ValueError:
                    fixed_set_starts = None
                    break
                if len(fixed_info) != 1 or fixed_info[0].get("セット単独山") is None:
                    fixed_set_starts = None
                    break
                if fixed_info[0]["セット単独山"]:
                    fixed_set_starts.append((fixed["start"], fixed_info[0].get("セット便入車_日時順"),
                                             fixed["山通番"]))
            if fixed_set_starts is None:
                break
        placements = find_placement(lanes, mixed, fixed_set_starts)
        splitting = placements is None
        if splitting:
            placements = find_placement(lanes, jobs, fixed_set_starts)
        if placements is None:
            logger.info("山%sの分割救済を見送りました: 両山が締切内に入る空き枠がありません", yama)
            continue

        remaining_overflow = result[(result["山工程"] == PROC_OVERFLOW) & (result["山通番"] != yama)]
        overflow_end = 0
        if not remaining_overflow.empty:
            target = result.loc[result["山通番"] == yama].iloc[0]
            target_bounds = scheduled_bounds(target, mixed_work)
            if target_bounds is None:
                logger.warning("山%sの分割救済を見送りました: あふれ工程の時刻を確定できません", yama)
                continue
            overflow_end = int(ends.get(PROC_OVERFLOW, 0) or 0)
            remaining_bounds = [
                scheduled_bounds(row, work_for(details[details["山通番"] == int(row["山通番"])]))
                for _, row in remaining_overflow.iterrows()
            ]
            if (any(bounds is None for bounds in remaining_bounds)
                    or overflow_end < max([target_bounds[1]] + [
                        bounds[1] for bounds in remaining_bounds if bounds is not None
                    ])):
                logger.warning("山%sの分割救済を見送りました: あふれ工程の終了秒を確定できません", yama)
                continue

        if splitting:
            moved_key = detail_keys[1]
            detail_index = sub.index[1]
            visible_index = next(index for index, row in visible.iterrows() if row_key(row) == moved_key)
            details.loc[detail_index, "山通番"] = new_yama
            display.loc[visible_index, "山通番"] = new_yama
            split_adopted = True
        original = result.loc[result["山通番"] == yama].iloc[0].to_dict()
        result = result[result["山通番"] != yama].copy()
        rows = []
        for number, (lane, start, end, inspection) in placements.items():
            row = original.copy()
            row.update({"山通番": number, "山工程": lane,
                        "実開始時間": _seconds_to_hhmm(start % (24 * 3600)),
                        "実終了時間": _seconds_to_hhmm(end % (24 * 3600)),
                        "照合追加180秒": inspection, "締切超過": False, "前倒し": False})
            if exact_times:
                row.update({"_start_secs": start, "_end_secs": end})
            rows.append(row)
            ends[lane] = max(int(ends.get(lane, 0) or 0), end)
        ends[PROC_OVERFLOW] = overflow_end
        result = pd.concat([result, pd.DataFrame(rows)], ignore_index=True).sort_values("山通番").reset_index(drop=True)
        if splitting:
            logger.info("山%sの分割救済を採用しました: 山%s", yama, new_yama)
        else:
            logger.info("山%sを混載のまま再配置しました: %s", yama, placements)
    return display, compute_proc_details(details) if split_adopted else details, result, ends


def _build_bin_clusters(
    rows: List[dict],
    master_map: Dict[Tuple[str, str], int],
) -> Dict[Tuple[str, str], List[dict]]:
    """同便 (vendor, order2) ごとに山をグルーピングする。"""
    clusters: Dict[Tuple[str, str], List[dict]] = {}
    for r in rows:
        y = int(r["山通番"])
        key = r.get("cluster_key")
        if not key:
            key = (f"__YAMA__{y}", f"{y:02d}")
        clusters.setdefault(key, []).append(r)

    for key in list(clusters.keys()):
        clusters[key].sort(
            key=lambda x: (
                x.get("締め切り_秒") is None,
                x.get("締め切り_秒") or float("inf"),
                int(x.get("pickup_秒") or 0),
                int(x.get("山通番", 0)),
            )
        )
    return clusters


def _cluster_release_time(
    cluster_key: Tuple[str, str],
    master_map: Dict[Tuple[str, str], int],
    is_first_bin: bool,
) -> int:
    """クラスターの解禁時刻を返す（前便+LUNCH_PRE_MARGIN_SECS / 1便目+FIRST_BIN_RELEASE_BUFFER_SECS）。"""
    vendor, order2 = cluster_key
    pickup = master_map.get((vendor, order2))
    if pickup is None:
        return 0

    if is_first_bin:
        return int(pickup) + FIRST_BIN_RELEASE_BUFFER_SECS

    try:
        cur = int(str(order2).strip())
    except Exception:
        return int(pickup) + 10 * 60

    bins = sorted(
        int(str(k[1]).strip())
        for k in master_map.keys()
        if str(k[0]) == str(vendor) and str(k[1]).strip().isdigit()
    )
    if not bins:
        return int(pickup) + 10 * 60

    lowers = [b for b in bins if b < cur]
    prev = max(lowers) if lowers else max(bins)
    prev_pickup = master_map.get((vendor, f"{prev:02d}"))
    if prev_pickup is None:
        return int(pickup) + 10 * 60
    return int(prev_pickup) + 10 * 60


def _fill_idle(
    idle_start: int,
    idle_end: int,
    available_yamas: List[dict],
    work_map: Dict[int, int],
) -> List[dict]:
    """アイドル区間内に完全終了可能な山を入車順で詰める。"""
    t = int(idle_start)
    selected: List[dict] = []
    candidates = sorted(
        available_yamas,
        key=lambda m: (
            m.get("pickup_秒") is None,
            m.get("pickup_秒") or float("inf"),
            int(m.get("山通番", 0)),
        ),
    )

    for m in candidates:
        y = int(m["山通番"])
        release = int(m.get("開始時間_秒") or 0)
        if t < release:
            continue
        start = _adjust_start_for_breaks(max(t, release), int(work_map.get(y, 0)))
        end = _calc_work_end_with_breaks(start, int(work_map.get(y, 0)))
        if end <= int(idle_end):
            mm = dict(m)
            mm["_idle_start"] = start
            mm["_idle_end"] = end
            selected.append(mm)
            t = end

    return selected


def _collect_late_yamas(
    rows: List[dict],
    proc_label: str,
    deadline_map: Dict[int, Optional[int]],
    work_map: Dict[int, int],
) -> List[int]:
    out: List[int] = []
    for r in rows:
        if str(r.get("山工程")) != proc_label:
            continue
        y = int(r["山通番"])
        ddl = deadline_map.get(y)
        if ddl is None:
            continue
        st = _time_to_seconds(str(r.get("実開始時間", "")))
        if st is None:
            continue
        en = _calc_work_end_with_breaks(int(st), int(work_map.get(y, 0)))
        if en > int(ddl):
            out.append(y)
    return out


def _assign_with_fallback(
    yama: dict,
    main_end: int,
    main_count: int,
    relief_end: int,
    relief_count: int,
    prev_floor_map: Dict[int, int],
) -> Tuple[dict, int, int, int, int]:
    """メイン→リリーフ→あふれの順で割当し、レーン状態を更新する。"""
    y = int(yama["山通番"])
    work = int(yama["引取工数_秒"])
    floor = int(yama.get("開始時間_秒") or 0)
    ddl = yama.get("締め切り_秒")

    m_start, m_end, m_ins = _lane_schedule_once(main_end, main_count, work, floor)
    if ddl is None or m_end <= int(ddl):
        row = {
            "山通番": y,
            "山工程": PROC_MAIN,
            "実開始時間": _seconds_to_hhmm(m_start),
            "前倒し": False,
            "照合追加180秒": bool(m_ins),
        }
        return row, m_end, main_count + 1, relief_end, relief_count

    r_start, r_end, r_ins = _lane_schedule_once(relief_end, relief_count, work, floor)
    if ddl is None or r_end <= int(ddl):
        row = {
            "山通番": y,
            "山工程": PROC_RELIEF,
            "実開始時間": _seconds_to_hhmm(r_start),
            "前倒し": False,
            "照合追加180秒": bool(r_ins),
        }
        return row, main_end, main_count, r_end, relief_count + 1

    overflow_floor = int(prev_floor_map.get(y) or floor)
    o_start = _adjust_start_for_breaks(overflow_floor, work)
    row = {
        "山通番": y,
        "山工程": PROC_OVERFLOW,
        "実開始時間": _seconds_to_hhmm(o_start),
        "前倒し": False,
        "照合追加180秒": False,
    }
    return row, main_end, main_count, relief_end, relief_count


def _edf_greedy_assign(
    clusters: Dict[Tuple[str, str], List[dict]],
    deadline_map: Dict[int, Optional[int]],
    work_map: Dict[int, int],
    release_map: Dict[Tuple[str, str], int],
    prev_floor_map: Dict[int, int],
) -> List[dict]:
    """EDF順クラスター処理 + アイドル充填 + 同便連続維持。"""
    main_end = min(_SHIFT_START_SECS)
    main_count = 0
    relief_end = min(_SHIFT_START_SECS)
    relief_count = 0
    results: List[dict] = []

    remaining: Dict[Tuple[str, str], List[dict]] = {k: list(v) for k, v in clusters.items() if v}

    def cluster_deadline(key: Tuple[str, str]) -> float:
        rows = remaining.get(key, [])
        if not rows:
            return float("inf")
        ddls = [r.get("締め切り_秒") for r in rows if r.get("締め切り_秒") is not None]
        return float(min(ddls)) if ddls else float("inf")

    while remaining:
        target_key = sorted(
            remaining.keys(),
            key=lambda k: (cluster_deadline(k), release_map.get(k, 0), str(k), int(remaining[k][0].get("山通番", 0))),
        )[0]
        target_release = int(release_map.get(target_key, 0))

        if main_end < target_release:
            # アイドル区間は他クラスターの先頭山のみを候補化（同便連続を維持）
            candidate_heads = []
            for k, rows in remaining.items():
                if k == target_key or not rows:
                    continue
                if int(release_map.get(k, 0)) > int(main_end):
                    continue
                candidate_heads.append(dict(rows[0]))

            fill_items = _fill_idle(main_end, target_release, candidate_heads, work_map)
            if not fill_items:
                main_end = target_release
            else:
                for fi in fill_items:
                    y = int(fi["山通番"])
                    row, main_end, main_count, relief_end, relief_count = _assign_with_fallback(
                        fi, main_end, main_count, relief_end, relief_count, prev_floor_map
                    )
                    row["前倒し"] = True
                    results.append(row)
                    key = fi.get("cluster_key")
                    if key in remaining:
                        remaining[key] = [r for r in remaining[key] if int(r["山通番"]) != y]
                        if not remaining[key]:
                            remaining.pop(key, None)
                if target_key not in remaining:
                    continue

        # 同便クラスター連続: target_key を空になるまで処理
        for yama in list(remaining.get(target_key, [])):
            row, main_end, main_count, relief_end, relief_count = _assign_with_fallback(
                yama, main_end, main_count, relief_end, relief_count, prev_floor_map
            )
            results.append(row)
        remaining.pop(target_key, None)

    return results


def _cluster_split_penalty(rows_df: pd.DataFrame, yama_cluster_map: Dict[int, Tuple[str, str]]) -> int:
    if rows_df is None or rows_df.empty:
        return 0
    main_rows = rows_df[rows_df["山工程"].astype(str) == PROC_MAIN].copy()
    if main_rows.empty:
        return 0
    main_rows["_start"] = main_rows["実開始時間"].astype(str).map(_time_to_seconds)
    main_rows = main_rows.sort_values(["_start", "山通番"], na_position="last")
    seq = [yama_cluster_map.get(int(y), ("", "")) for y in main_rows["山通番"].tolist()]
    if not seq:
        return 0

    segments: Dict[Tuple[str, str], int] = {}
    prev = None
    for k in seq:
        if k != prev:
            segments[k] = segments.get(k, 0) + 1
        prev = k
    return sum(max(0, c - 1) for c in segments.values())


def assign_processes_by_arrival_time_edf_greedy(proc_details: pd.DataFrame, master_df: pd.DataFrame) -> pd.DataFrame:
    """EDF + 同便クラスター連続 + アイドル部分充填で工程割付を行う。"""
    if proc_details is None or proc_details.empty:
        return pd.DataFrame(columns=["山通番", "山工程", "実開始時間", "照合追加180秒"])

    legacy_df = _legacy_assign_processes_by_arrival_time(proc_details, master_df)
    mountain_info, prev_floor_map, work_map, ddl_map = _mountain_context(proc_details, master_df)
    if not mountain_info:
        return legacy_df

    # 山ごとの主便キーを構築（vendor + order2）
    key_map: Dict[int, Tuple[str, str]] = {}
    pickup_map: Dict[int, Optional[int]] = {}

    detail_df = proc_details.copy()
    master = master_df.copy() if master_df is not None else pd.DataFrame(columns=["OData_納入先", "NONYUHIBIN", "入車時間"])
    if not master.empty:
        master["OData_納入先"] = master["OData_納入先"].astype(str).str.strip().apply(_normalize_dest_name)
        master["NONYUHIBIN"] = master["NONYUHIBIN"].astype(str).str.strip().str.translate(_ZEN2HAN_DIGIT_COLON)
        master["入車時間"] = master["入車時間"].astype(str).str.strip()
    master_secs_map: Dict[Tuple[str, str], int] = {}
    for _, r in master.iterrows():
        p = _to_operational_timeline_secs(_time_to_seconds(str(r.get("入車時間", ""))))
        if p is None:
            continue
        master_secs_map[(str(r.get("OData_納入先", "")), str(r.get("NONYUHIBIN", "")))] = int(p)

    for m in mountain_info:
        y = int(m["山通番"])
        sub = detail_df[detail_df["山通番"] == y]
        candidates = []
        for _, row in sub.iterrows():
            vendor_raw = str(row.get("納入先", "")).strip() or str(row.get("OData_納入先", "")).strip() or str(row.get("SYUKKASAKI", "")).strip()
            vendor = _normalize_dest_name(vendor_raw)
            nony = str(row.get("NONYUHIBIN", "")).strip().translate(_ZEN2HAN_DIGIT_COLON)
            order2 = nony[-2:] if len(nony) >= 2 else ""
            if not vendor or not order2:
                continue
            pickup = master_secs_map.get((vendor, order2))
            candidates.append((pickup is None, pickup or float("inf"), vendor, order2))
        if candidates:
            candidates.sort(key=lambda x: (x[0], x[1], x[2], x[3]))
            _, psec, vendor, order2 = candidates[0]
            key_map[y] = (vendor, order2)
            pickup_map[y] = None if psec == float("inf") else int(psec)
        else:
            key_map[y] = (f"__YAMA__{y}", f"{y:02d}")
            pickup_map[y] = None

    rows = []
    for m in mountain_info:
        y = int(m["山通番"])
        mm = dict(m)
        mm["cluster_key"] = key_map.get(y)
        mm["pickup_秒"] = pickup_map.get(y)
        rows.append(mm)

    clusters = _build_bin_clusters(rows, master_secs_map)
    release_map: Dict[Tuple[str, str], int] = {}
    for k, rs in clusters.items():
        floors = [int(r.get("開始時間_秒") or 0) for r in rs]
        release_map[k] = max(floors) if floors else 0

    new_rows = _edf_greedy_assign(clusters, ddl_map, work_map, release_map, prev_floor_map)
    new_df = pd.DataFrame(new_rows).sort_values("山通番").reset_index(drop=True)

    # 新旧比較（目的関数同等以上 + 同便分断ペナルティでタイブレーク）
    new_score = _state_score(new_rows, ddl_map, work_map)
    legacy_rows = legacy_df.to_dict(orient="records") if legacy_df is not None else []
    legacy_score = _state_score(legacy_rows, ddl_map, work_map)

    new_split = _cluster_split_penalty(new_df, key_map)
    legacy_split = _cluster_split_penalty(legacy_df, key_map)

    if new_score < legacy_score:
        return new_df
    if new_score == legacy_score and new_split < legacy_split:
        return new_df
    return legacy_df


def compare_scheduler_vs_legacy(proc_details: pd.DataFrame, master_df: pd.DataFrame) -> dict:
    """新旧スコアと結果を返す比較ユーティリティ。"""
    legacy_df = _legacy_assign_processes_by_arrival_time(proc_details, master_df)
    new_df = assign_processes_by_arrival_time_edf_greedy(proc_details, master_df)
    mountain_info, _, work_map, ddl_map = _mountain_context(proc_details, master_df)
    _ = mountain_info

    return {
        "new_score": _state_score(new_df.to_dict(orient="records"), ddl_map, work_map),
        "legacy_score": _state_score(legacy_df.to_dict(orient="records"), ddl_map, work_map),
        "new_result": new_df,
        "legacy_result": legacy_df,
    }

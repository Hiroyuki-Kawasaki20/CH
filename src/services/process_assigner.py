# -*- coding: utf-8 -*-
"""
CHかんばんセット — 工程割当ロジック（メイン工程 / リリーフ工程）

かんばん自動仕分けPJとの最大の相違点:
- 引取作業者が1人のみ → メイン工程は1つ
- メイン工程で入車時間に間に合わない山 → リリーフ工程に回す
"""

from typing import Optional, Dict, List, Tuple
from datetime import datetime
import copy
import logging
import pandas as pd
import numpy as np

_logger = logging.getLogger(__name__)

from ..models.constants import (
    BASE_ONE_TIME, MIDDLE_WORK, BASE_PER_PAL,
    PROC_MAIN, PROC_RELIEF, PROC_OVERFLOW, PROC_MAIN_LABEL, PROC_RELIEF_LABEL,
    BREAK_TIMES, SHORT_BREAK_PURE_SECS, is_virtual_yama,
    SHIFT_FIRST_TRIP_BUFFER_SECS, FIRST_BIN_RELEASE_BUFFER_SECS,
    LUNCH_PRE_MARGIN_SECS, LUNCH_POST_RESUME_SECS, LUNCH_POST_LOCK_SECS,
    PICKUP_DEADLINE_BUFFER_SECS,
    EDF_COMPARE_MIN_YAMAS,
    EDF_SWAP_MAX_ITERATIONS,
    SPLIT_UKEIRE_ROUTES,
    MAIN_PREFETCH_GAP_ONLY
)
from ..utils.normalizer import (
    _normalize_dest_name, _normalize_hhmm, _ZEN2HAN_DIGIT_COLON,
)
from ..utils.master_map import build_master_map_with_duplicate_warning, resolve_with_ukeire_fallback

# 各直の開始時刻（秒）: 1直=06:25, 2直=16:40
SHIFT_START_SECS = [6 * 3600 + 25 * 60, 16 * 3600 + 40 * 60]
ARRIVAL_BUFFER_SECS = 10 * 60  # 前便入車+10分の開始下限バッファ
DAY_SECS = 24 * 3600
TIMELINE_WRAP_BOUNDARY_SECS = 3 * 3600  # 時刻補正境界: 03:00 未満のみ +24h
# セットあり便のメイン工程許容上限（1直:15:20, 2直:01:35(=25:35)）
SET_FLAG_MAIN_LIMIT_SECS = [15 * 3600 + 20 * 60, DAY_SECS + 1 * 3600 + 35 * 60]

# 昼休み（長休憩）特別ルール:
# - 休憩前最後の山は休憩開始LUNCH_PRE_MARGIN_SECSまで前までに完了
# - 休憩後最初の山は休憩終了LUNCH_POST_RESUME_SECSまで後から開始
SPECIAL_LUNCH_BREAKS = {
    (10 * 3600 + 40 * 60, 11 * 3600 + 25 * 60),
    (20 * 3600 + 55 * 60, 21 * 3600 + 40 * 60),
}


def _break_policy(bs: int, be: int) -> Tuple[int, int, int]:
    """休憩ごとの (休憩前完了バッファ秒, 再開オフセット秒, 休憩後開始禁止秒) を返す。"""
    if (int(bs), int(be)) in SPECIAL_LUNCH_BREAKS:
        return LUNCH_PRE_MARGIN_SECS, LUNCH_POST_RESUME_SECS, LUNCH_POST_LOCK_SECS
    return 0, 60, 0
# ── Issue #119: リリーフ工程における短休憩の読み替え ──────────────
# BREAK_TIMES の短休憩帯(20分)は「純休憩10分 + 仕分け猶予10分」の合計値
# (docs/仕分け・割り振りルール.md §4.6。2026-09-24 現場合意で猶予を20分→10分に短縮)。
# 仕分け猶予は1工程が仕分けを
# 終えるための猶予であり、リリーフ工程は猶予中も引取を開始してよい
# (2026-08-28 現場確認)。そこでリリーフ評価時のみ短休憩を純休憩10分へ
# 読み替える。食事休憩(SPECIAL_LUNCH_BREAKS・45分)と各直朝一バッファは
# 一切変更しない。
# SHORT_BREAK_PURE_SECS の定義は src/models/constants.py へ移動(C-6)。


def _relief_break_times() -> List[Tuple[int, int]]:
    """リリーフ工程用の休憩帯を返す(短休憩のみ純休憩10分に短縮)。"""
    adjusted: List[Tuple[int, int]] = []
    for bs, be in BREAK_TIMES:
        if (int(bs), int(be)) in SPECIAL_LUNCH_BREAKS:
            adjusted.append((int(bs), int(be)))
            continue
        adjusted.append((int(bs), min(int(be), int(bs) + SHORT_BREAK_PURE_SECS)))
    return adjusted


def _breaks_for_proc(proc_label) -> List[Tuple[int, int]]:
    """工程別の休憩帯。リリーフのみ短縮版、それ以外は従来の BREAK_TIMES。"""
    if str(proc_label) == PROC_RELIEF:
        return _relief_break_times()
    return list(BREAK_TIMES)

def _is_truthy_flag(v) -> bool:
    s = str(v).strip().lower()
    return s in {"1", "true", "t", "yes", "y", "on", "〇", "○", "有", "あり"}


def _shift_index_for_secs(secs: int) -> int:
    starts = sorted(SHIFT_START_SECS)
    idx = 0
    for i, st in enumerate(starts):
        if secs >= st:
            idx = i
        else:
            break
    return idx


def _shift_start_secs(shift_idx: int) -> int:
    starts = sorted(SHIFT_START_SECS)
    return starts[max(0, min(shift_idx, len(starts) - 1))]


def _set_flag_main_limit_secs(shift_idx: int) -> int:
    limits = list(SET_FLAG_MAIN_LIMIT_SECS)
    return limits[max(0, min(shift_idx, len(limits) - 1))]


def _get_lane_count(item_name: str) -> int:
    """品目名からレーン数を返す。日野系は2、それ以外は1。"""
    name = str(item_name).strip()
    return 2 if "日野" in name else 1


def _is_hino_2lane_target(vendor: str) -> bool:
    """日野2レーンの対象判定（"日野" のみ）。"""
    return str(vendor).strip() == "日野"


def _get_prev_bin_for_vendor(
    vendor: str,
    current_bin: int,
    vendor_bin_numbers: Dict[str, List[int]],
    allow_wrap: bool = False,
    offset: int = 1,
    lane_parity: Optional[int] = None,
) -> Optional[str]:
    """納入先ごとの便一覧から、対象便の offset 個前の便番号を返す。"""
    if current_bin <= 0:
        return None

    bins = vendor_bin_numbers.get(vendor, [])
    if not bins:
        # マスタに便番号が無い場合は単純計算（循環なし）
        target = current_bin - offset
        if target > 0:
            return f"{target:02d}"
        if allow_wrap:
            # 循環許可時は最終便を返す
            return f"{max(1, current_bin):02d}"
        return None

    # bins はソート済み（ascending）。offset 個前の便を探す。
    lowers = sorted([b for b in bins if b < current_bin], reverse=True)
    if len(lowers) >= offset:
        return f"{int(lowers[offset - 1]):02d}"

    if allow_wrap and offset == 1:
        # offset=1 でかつ循環許可の場合のみ、最終便を返す（従来との互換性）
        return f"{int(max(bins)):02d}"

    if allow_wrap and offset == 2 and lane_parity in (0, 1):
        # 日野2レーン向け: 同レーン(同奇偶)内で巻き戻り、当月最終便を返す。
        parity_bins = [b for b in bins if (b % 2) == lane_parity and b != current_bin]
        if parity_bins:
            return f"{int(max(parity_bins)):02d}"

    return None


def _to_operational_timeline_secs(secs: Optional[int]) -> Optional[int]:
    """業務日タイムラインへ正規化する。

    00:00〜02:59 は「前日2直の続き」とみなし +24h へ寄せる。
    これにより 23:xx と 00:xx を同一日の連続時刻として扱える。
    """
    if secs is None:
        return None
    day_secs = int(secs)
    if day_secs < TIMELINE_WRAP_BOUNDARY_SECS:
        return day_secs + DAY_SECS
    return day_secs


def _axis_aligned_deadline_secs(
    deadline_secs: Optional[int],
    start_floor_secs: Optional[int],
) -> Optional[int]:
    """開始下限が翌日軸(24h超)の便は、当日軸の締切を+24hして同一軸の比較値を返す。

    例: 日野08便(セットあり)は開始下限24:00(86400秒)だが、締切は
    06:29-10分=22740秒(当日軸)のまま。生の値でソートすると翌日締切の
    07便(87240秒)より先と誤判定されるため、軸をそろえて比較する。
    実行可否判定(_deadline_for_eval)と同じ思想の順序決定用ヘルパー。
    """
    if deadline_secs is None:
        return None
    ddl = int(deadline_secs)
    if (
        start_floor_secs is not None
        and int(start_floor_secs) >= DAY_SECS
        and ddl < DAY_SECS
    ):
        return ddl + DAY_SECS
    return ddl


def _cycle_aware_prev_floor_secs(prev_arrival_secs: int, current_arrival_secs: int) -> int:
    """前便入車+10分の開始下限（秒）を返す。

    便番号は循環するため、01便の前便は最大便番号の便（wrap）。
    wrapで得た前便の入車が現行便の入車以降に見える場合は前サイクル
    （前日）の便とみなし、-24hで当日軸へ引き戻す。負値は0（制約なし）。
    """
    floor = int(prev_arrival_secs) + ARRIVAL_BUFFER_SECS
    if int(prev_arrival_secs) >= int(current_arrival_secs):
        floor -= DAY_SECS
    return max(0, floor)

def _prev_bin_skipping_same_truck(
    vendor: str,
    current_bin: int,
    vendor_bin_numbers: Dict[str, List[int]],
    master_map: dict,
    current_arrival_secs: int,
) -> Optional[str]:
    """セットあり便の前便を返す。自分と同じ入車時刻の便（同じトラック）は前便にしない。

    例: KVC-B7 01便(06:45)の巡回上の前便は10便(06:45)。10便と01便は同じ06:45の
    トラックに載る（2026-10-15 現場確認）ため、さらに前の09便(22:41)を前便とする。
    これで01便の床は22:51、締切は2直上限(25:35)になり、10便と同じ時間帯になる。
    一巡しても違う時刻の便が無いとき（便が1つだけ等）は、従来どおり最初の前便を返す。
    """
    first = _get_prev_bin_for_vendor(
        vendor, int(current_bin), vendor_bin_numbers, allow_wrap=True, offset=1,
    )
    prev_bin = first
    for _ in range(len(vendor_bin_numbers.get(vendor, []))):
        if prev_bin is None or int(prev_bin) == int(current_bin):
            return first
        prev_pickup = master_map.get((vendor, prev_bin), "")
        prev_secs = _to_operational_timeline_secs(_time_to_seconds(prev_pickup)) if prev_pickup else None
        if prev_secs is None or int(prev_secs) != int(current_arrival_secs):
            return prev_bin
        prev_bin = _get_prev_bin_for_vendor(
            vendor, int(prev_bin), vendor_bin_numbers, allow_wrap=True, offset=1,
        )
    return first


def _schedule_work(current_end: int, mountain_count: int, work_duration: int) -> Tuple[int, int, int]:
    """工程内の次山を開始/終了する時刻を返す（2山ごと照合+180秒を含む）。"""
    next_idx = mountain_count + 1
    # 2山集荷後に照合180秒が入るため、3山目/5山目/...開始前に加算
    inspection_delay = 180 if (next_idx >= 3 and next_idx % 2 == 1) else 0
    start = _adjust_start_for_breaks(current_end + inspection_delay, work_duration)
    end = _calc_work_end_with_breaks(start, work_duration)
    return start, end, inspection_delay


def _floored_schedule(
    current_end: int,
    mountain_count: int,
    work_duration: int,
    start_floor: Optional[int] = None,
) -> Tuple[int, int, int]:
    """前便入車+10分（start_floor）を考慮した開始/終了時刻を返す。
    照合180秒は後処理で開始時間順に付与するため、ここでは加算しない。"""
    next_idx = mountain_count + 1
    inspection_delay = 0
    floor_time = max(current_end + inspection_delay, start_floor or 0)
    start = _adjust_start_for_breaks(floor_time, work_duration)
    end = _calc_work_end_with_breaks(start, work_duration)
    return start, end, inspection_delay


def _can_keep_primary_deadline(
    main_end_time: int,
    main_mountain_count: int,
    candidate_work: int,
    primary_work: int,
    primary_deadline: Optional[int],
    candidate_start_floor: Optional[int] = None,
    primary_start_floor: Optional[int] = None,
) -> bool:
    """候補山を先に処理しても、主対象山の締切を守れるかを判定。"""
    if primary_deadline is None:
        return True
    _, candidate_end, _ = _floored_schedule(main_end_time, main_mountain_count, candidate_work, candidate_start_floor)
    primary_start, primary_end, _ = _floored_schedule(candidate_end, main_mountain_count + 1, primary_work, primary_start_floor)
    if primary_start is None:
        return False
    return primary_end <= primary_deadline


def _makes_others_newly_late(
    unscheduled: List[dict],
    main_end_time: int,
    main_mountain_count: int,
    primary: dict,
    candidate: dict,
) -> bool:
    """候補山の前倒しで、他山を新たに締切超過にするかを判定。"""
    remaining = sorted(
        [
            mountain for mountain in unscheduled
            if int(mountain["山通番"]) not in {int(primary["山通番"]), int(candidate["山通番"])}
        ],
        key=lambda mountain: (
            _axis_aligned_deadline_secs(
                mountain.get("締め切り_秒"), mountain.get("開始時間_秒")
            ) is None,
            _axis_aligned_deadline_secs(
                mountain.get("締め切り_秒"), mountain.get("開始時間_秒")
            ) or float("inf"),
            int(mountain["山通番"]),
        ),
    )
    def _late_set(order):
        current_end = main_end_time
        late_mountains = set()
        for sequence_idx, mountain in enumerate(order):
            _, end, _ = _floored_schedule(
                current_end,
                main_mountain_count + sequence_idx,
                int(mountain["引取工数_秒"]),
                mountain.get("開始時間_秒"),
            )
            deadline = _axis_aligned_deadline_secs(
                mountain.get("締め切り_秒"), mountain.get("開始時間_秒")
            )
            if deadline is not None and end > deadline:
                late_mountains.add(int(mountain["山通番"]))
            current_end = end
        return late_mountains

    before = _late_set([primary, candidate, *remaining])
    after = _late_set([candidate, primary, *remaining])
    newly_late = after - before
    if newly_late:
        _logger.info(
            "[GUARD] prefetch blocked: primary=%s candidate=%s newly_late=%s",
            primary.get("山通番"), candidate.get("山通番"), sorted(newly_late),
        )
    return bool(newly_late)


def _are_hino_interleave_forbidden(m1: dict, m2: dict) -> bool:
    """m1, m2 がともに日野山かつ便番号セットが交わらない（別便）なら入れ込み禁止。"""
    s1: set = m1.get("日野便番号セット") or set()
    s2: set = m2.get("日野便番号セット") or set()
    return bool(s1) and bool(s2) and s1.isdisjoint(s2)


def _pick_next_main_mountain(
    unscheduled: List[dict],
    main_end_time: int,
    main_mountain_count: int,
    lane_floor: int = 0,
) -> Tuple[dict, bool]:
    """
    次にメイン工程で処理する山を返す。

    方針:
    - 主対象山: 締切が最も早い山。同一締切内では引取開始時間が早い山を優先。
    - 主対象山を遅らせない範囲で、先に処理できる山があれば前倒し採用
    """
    if not unscheduled:
        raise ValueError("unscheduled is empty")

    with_deadline = [m for m in unscheduled if m.get("締め切り_秒") is not None]
    if with_deadline:
        # 同一締切内では山通番で後進（既存動作）
        primary = sorted(
            with_deadline,
            key=lambda x: (
                _axis_aligned_deadline_secs(x["締め切り_秒"], x.get("開始時間_秒")),
                x["山通番"],
            ),
        )[0]
    else:
        primary = min(unscheduled, key=lambda x: x["山通番"])

    # 通常便より遅いセット単独山が主対象になった場合だけ、先行通常便を主対象にする。
    # 通常便同士の既存締切順や、先行していないセット便の順序は変更しない。
    if primary.get("セット単独山") and primary.get("セット便入車_秒") is not None:
        earlier_regular = [
            m for m in unscheduled
            if not m.get("セット単独山")
            and m.get("通常便入車_秒") is not None
            and int(m["通常便入車_秒"]) < int(primary["セット便入車_秒"])
        ]
        if earlier_regular:
            earlier_regular_with_deadline = [
                m for m in earlier_regular if m.get("締め切り_秒") is not None
            ]
            if earlier_regular_with_deadline:
                primary = min(
                    earlier_regular_with_deadline,
                    key=lambda x: (
                        _axis_aligned_deadline_secs(
                            x["締め切り_秒"], x.get("開始時間_秒")
                        ),
                        x["山通番"],
                    ),
                )
            else:
                primary = min(earlier_regular, key=lambda x: x["山通番"])
    primary_work = int(primary["引取工数_秒"])
    primary_deadline = _axis_aligned_deadline_secs(
        primary.get("締め切り_秒"), primary.get("開始時間_秒")
    )

    # 主対象山をいま処理して間に合う見込みがない場合は、前倒しせず主対象を優先
    primary_floor = primary.get("開始時間_秒")
    primary_start_now, _, _ = _floored_schedule(main_end_time, main_mountain_count, primary_work, primary_floor)
    latest_primary_start = _latest_start_to_meet_deadline(primary_deadline, primary_work)
    if latest_primary_start is not None and primary_start_now > latest_primary_start:
        return primary, False

    # ↓↓ 追加（C-7）ここから
    # main_end_time は初回 0 のため、実際にメインが空く時刻(lane_floor)で穴埋め可否を判定する
    if MAIN_PREFETCH_GAP_ONLY:
        gap_now = max(int(main_end_time), int(lane_floor or 0))
        gap_primary_start, _, _ = _floored_schedule(
            gap_now, main_mountain_count, primary_work, primary_floor
        )
    # ↑↑ 追加（C-7）ここまで
    safe_prefetch = []
    for cand in unscheduled:
        if int(cand["山通番"]) == int(primary["山通番"]):
            continue
        if cand.get("セット単独山") and cand.get("セット便入車_秒") is not None:
            has_earlier_regular = any(
                not other.get("セット単独山")
                and other.get("通常便入車_秒") is not None
                and int(other["通常便入車_秒"]) < int(cand["セット便入車_秒"])
                for other in unscheduled
                if int(other["山通番"]) != int(cand["山通番"])
            )
            if has_earlier_regular:
                continue
        cand_work = int(cand["引取工数_秒"])
        cand_deadline = _axis_aligned_deadline_secs(
            cand.get("締め切り_秒"), cand.get("開始時間_秒")
        )
        cand_floor = cand.get("開始時間_秒")
        cand_start, cand_end, _ = _floored_schedule(main_end_time, main_mountain_count, cand_work, cand_floor)
        # ↓↓ 追加（C-7）ここから
        # 締切が違う山は、主対象の待ち時間にまるごと収まるときだけ前倒し可
        # （締切が同じ＝同じ便どうしの入れ替えは従来どおり）
        if MAIN_PREFETCH_GAP_ONLY and cand_deadline != primary_deadline:
            _, gap_cand_end, _ = _floored_schedule(
                gap_now, main_mountain_count, cand_work, cand_floor
            )
            if gap_cand_end > gap_primary_start:
                continue
        # ↑↑ 追加（C-7）ここまで
        # 候補山自身の締切を守れない前倒しは不可
        if cand_deadline is not None and cand_end > cand_deadline:
            continue

        # Issue #57: 日野別便同士の前倒し採用を禁止
        if _are_hino_interleave_forbidden(primary, cand):
            continue

        # 候補山を先に処理しても主対象山の締切を守れる場合のみ採用候補
        if _can_keep_primary_deadline(
            main_end_time=main_end_time,
            main_mountain_count=main_mountain_count,
            candidate_work=cand_work,
            primary_work=primary_work,
            primary_deadline=primary_deadline,
            candidate_start_floor=cand_floor,
            primary_start_floor=primary_floor,
        ) and not _makes_others_newly_late(
            unscheduled=unscheduled,
            main_end_time=main_end_time,
            main_mountain_count=main_mountain_count,
            primary=primary,
            candidate=cand,
        ):
            safe_prefetch.append((cand_start, cand_end, cand))

    if not safe_prefetch:
        return primary, False

    # 前倒し候補は「より早い締切」を優先。締切なしは最後に回す。
    safe_prefetch.sort(
        key=lambda x: (
            _axis_aligned_deadline_secs(x[2].get("締め切り_秒"), x[2].get("開始時間_秒")) is None,
            _axis_aligned_deadline_secs(x[2].get("締め切り_秒"), x[2].get("開始時間_秒")) or float("inf"),
            -int(x[2].get("引取工数_秒", 0)),
            int(x[2].get("山通番", 0)),
        )
    )
    chosen = safe_prefetch[0][2]
    return chosen, True


def _time_to_seconds(hhmm: str) -> Optional[int]:
    """HH:MM形式を秒に変換"""
    s = _normalize_hhmm(hhmm)
    if not s:
        return None
    try:
        hh, mm = s.split(":", 1)
        return int(hh) * 3600 + int(mm) * 60
    except Exception:
        return None


def _arrival_order_secs(nonyuhibin: str, pickup_secs: int) -> int:
    """便データの日付と入車時刻から、便間比較用の絶対時刻を返す。"""
    date_text = str(nonyuhibin).strip().translate(_ZEN2HAN_DIGIT_COLON)[:8]
    try:
        arrival_date = datetime.strptime(date_text, "%Y%m%d").date()
    except ValueError:
        return int(_to_operational_timeline_secs(int(pickup_secs)))
    return arrival_date.toordinal() * DAY_SECS + int(pickup_secs)


def _seconds_to_hhmm(secs: int) -> str:
    """秒をHH:MM形式に変換"""
    if secs < 0:
        secs = 0
    hh = secs // 3600
    mm = (secs % 3600) // 60
    return f"{hh:02d}:{mm:02d}"


def _adjust_start_for_breaks(
    start_secs: int,
    work_duration_secs: int = 0,
    break_times=None,
) -> int:
    """開始時間が休憩時間中、または作業が休憩をまたぐ場合、休憩終了1分後に調整

    break_times=None のときは BREAK_TIMES を使う(従来と完全に同一挙動)。
    リリーフ工程の評価のみ _relief_break_times() を渡す(Issue #119)。
    """
    breaks = BREAK_TIMES if break_times is None else break_times
    for bs, be in breaks:
        pre_end_buffer, resume_offset, post_start_lock = _break_policy(bs, be)
        effective_break_start = bs - pre_end_buffer
        lock_until = be + post_start_lock
        if effective_break_start <= start_secs < lock_until:
            return be + resume_offset
    if work_duration_secs > 0:
        end_secs = start_secs + work_duration_secs
        for bs, be in breaks:
            pre_end_buffer, resume_offset, _ = _break_policy(bs, be)
            effective_break_start = bs - pre_end_buffer
            if start_secs < effective_break_start < end_secs:
                return be + resume_offset
    return start_secs


def _calc_work_end_with_breaks(
    start_secs: int,
    work_duration_secs: int,
    break_times=None,
) -> int:
    """作業開始時間と作業時間から、休憩を考慮した作業終了時間を計算

    break_times=None のときは BREAK_TIMES を使う(従来と完全に同一挙動)。
    """
    breaks = BREAK_TIMES if break_times is None else break_times
    current = start_secs
    remaining = work_duration_secs
    while remaining > 0:
        next_break_start = None
        next_break_end = None
        next_resume_offset = 60
        for bs, be in breaks:
            pre_end_buffer, resume_offset, post_start_lock = _break_policy(bs, be)
            effective_break_start = bs - pre_end_buffer
            lock_until = be + post_start_lock
            if current < effective_break_start:
                if next_break_start is None or effective_break_start < next_break_start:
                    next_break_start = effective_break_start
                    next_break_end = be
                    next_resume_offset = resume_offset
            elif effective_break_start <= current < lock_until:
                current = be + resume_offset
                continue
        if next_break_start is None:
            current += remaining
            remaining = 0
        else:
            time_until_break = next_break_start - current
            if remaining <= time_until_break:
                current += remaining
                remaining = 0
            else:
                remaining -= time_until_break
                current = next_break_end + next_resume_offset
    return current


def _edf_schedule_score(schedule: dict) -> Tuple[int, int, int, int]:
    """EDF候補を比較する（小さいほど良い）。"""
    late_rows = [row for row in schedule.get("rows", []) if row.get("late")]
    late_seconds = sum(max(0, int(row["end_secs"]) - int(row["deadline_secs"])) for row in late_rows)
    finish_secs = max((int(row["end_secs"]) for row in schedule.get("rows", [])), default=0)
    used_lanes = len(schedule.get("used_lanes", []))
    return len(late_rows), late_seconds, used_lanes, finish_secs


def _schedule_edf_lane_rows(
    lane_rows: List[dict],
    lane_floor: int,
    lane_label: str = PROC_MAIN,
) -> List[dict]:
    """1レーン分を休憩・照合込みで再計算する。

    lane_label: このレーンの工程(メイン/リリーフ/あふれ)。
    Issue #119のリリーフ短縮休憩を正しく適用するために必須。
    既定値PROC_MAINは呼び出し元未対応箇所との互換のため。
    """
    result = []
    lane_end = int(lane_floor or 0)
    real_count = 0
    break_times = _breaks_for_proc(lane_label)
    for row in lane_rows:
        inspection_delay = 180 if real_count >= 2 and real_count % 2 == 0 else 0
        candidate = max(lane_end + inspection_delay, int(row.get("start_floor_secs", 0) or 0))
        start = _adjust_start_for_breaks(candidate, int(row["work_secs"]), break_times=break_times)
        end = _calc_work_end_with_breaks(start, int(row["work_secs"]), break_times=break_times)
        scheduled = dict(row)
        scheduled.update({"start_secs": int(start), "end_secs": int(end), "inspection_delay": int(inspection_delay)})
        result.append(scheduled)
        lane_end = int(end)
        real_count += 1
    return result


def _swap_repair_break_boundary(
    schedule: dict,
    boundary_secs: Optional[int] = None,
    max_iterations: int = EDF_SWAP_MAX_ITERATIONS,
) -> dict:
    """休憩前ロック境界をまたぐ山を、短い後続山との交換で修復する。"""
    repaired = copy.deepcopy(schedule)
    boundary = int(boundary_secs or (BREAK_TIMES[1][0] - LUNCH_PRE_MARGIN_SECS))
    iterations = 0
    while iterations < int(max_iterations):
        current_score = _edf_schedule_score(repaired)
        improved = False
        for lane in repaired.get("lanes", {}):
            lane_rows = repaired["lanes"][lane]
            for first_idx, first in enumerate(lane_rows):
                if int(first.get("end_secs", 0)) <= boundary:
                    continue
                for second_idx in range(first_idx + 1, len(lane_rows)):
                    second = lane_rows[second_idx]
                    if int(second["work_secs"]) >= int(first["work_secs"]):
                        continue
                    if _are_hino_interleave_forbidden(first, second):
                        continue
                    trial_lanes = copy.deepcopy(repaired["lanes"])
                    trial_rows = trial_lanes[lane]
                    trial_rows[first_idx], trial_rows[second_idx] = trial_rows[second_idx], trial_rows[first_idx]
                    trial_lanes[lane] = _schedule_edf_lane_rows(trial_rows, int(repaired["lane_floors"].get(lane, 0)), lane_label=lane)
                    trial = dict(repaired)
                    trial["lanes"] = trial_lanes
                    trial["rows"] = [row for rows in trial_lanes.values() for row in rows]
                    for row in trial["rows"]:
                        ddl = row.get("deadline_secs")
                        row["late"] = ddl is not None and int(row["end_secs"]) > int(ddl)
                    if _edf_schedule_score(trial) < current_score:
                        repaired = trial
                        improved = True
                        break
                if improved:
                    break
            if improved:
                break
        if not improved:
            # レーン間移動: 境界後へ押し出された山を別レーンの空き位置へ移す。
            lane_names = list(repaired.get("lanes", {}))
            for source_lane in lane_names:
                source_rows = repaired["lanes"][source_lane]
                for source_idx, source_row in enumerate(source_rows):
                    if int(source_row.get("end_secs", 0)) <= boundary and not source_row.get("late"):
                        continue
                    for target_lane in lane_names:
                        if target_lane == source_lane:
                            continue
                        for target_idx in range(len(repaired["lanes"][target_lane]) + 1):
                            trial_lanes = copy.deepcopy(repaired["lanes"])
                            moved = trial_lanes[source_lane].pop(source_idx)
                            trial_lanes[target_lane].insert(target_idx, moved)
                            valid = True
                            for lane_rows in trial_lanes.values():
                                if any(
                                    _are_hino_interleave_forbidden(left, right)
                                    for left, right in zip(lane_rows, lane_rows[1:])
                                ):
                                    valid = False
                                    break
                            if not valid:
                                continue
                            for candidate_lane in (source_lane, target_lane):
                                trial_lanes[candidate_lane] = _schedule_edf_lane_rows(
                                    trial_lanes[candidate_lane],
                                    int(repaired["lane_floors"].get(candidate_lane, 0)),
                                    lane_label=candidate_lane,
                                )
                            trial = dict(repaired)
                            trial["lanes"] = trial_lanes
                            trial["rows"] = [row for rows in trial_lanes.values() for row in rows]
                            for candidate_lane, candidate_rows in trial_lanes.items():
                                for candidate_row in candidate_rows:
                                    candidate_row["lane"] = candidate_lane
                                    ddl = candidate_row.get("deadline_secs")
                                    candidate_row["late"] = ddl is not None and int(candidate_row["end_secs"]) > int(ddl)
                            if _edf_schedule_score(trial) < current_score:
                                repaired = trial
                                improved = True
                                break
                        if improved:
                            break
                    if improved:
                        break
                if improved:
                    break
        if not improved:
            break
        iterations += 1
    repaired["late_count"] = sum(1 for row in repaired["rows"] if row.get("late"))
    repaired["finish_secs"] = max((int(row["end_secs"]) for row in repaired["rows"]), default=0)
    return repaired


def _edf_list_schedule(
    yamas: List[dict],
    lane_floors: Dict[str, int],
    enabled_lanes: Tuple[str, ...] = (PROC_MAIN, PROC_RELIEF, PROC_OVERFLOW),
) -> dict:
    """締切昇順（同着は工数昇順）の3レーン・リストスケジューリング。"""
    if not enabled_lanes:
        raise ValueError("enabled_lanes must not be empty")
    normalized = []
    for item in yamas:
        normalized.append({
            "yama_no": int(item.get("yama_no", item.get("山通番"))),
            "work_secs": int(item.get("work_secs", item.get("引取工数_秒", 0)) or 0),
            "deadline_secs": item.get("deadline_secs", item.get("締め切り_秒")),
            "start_floor_secs": int(item.get("start_floor_secs", item.get("開始時間_秒", 0)) or 0),
            "日野便番号セット": item.get("日野便番号セット") or set(),
        })
    normalized.sort(key=lambda row: (
        row["deadline_secs"] is None,
        row["deadline_secs"] if row["deadline_secs"] is not None else float("inf"),
        row["work_secs"], row["yama_no"],
    ))
    # EDF順を維持しつつ、早期のレーン選択が後続山を休憩後へ押し出す
    # 玉突きを避けるため、17山級では幅限定の候補を保持する。
    beam = [{lane: [] for lane in enabled_lanes}]
    boundary = BREAK_TIMES[1][0] - LUNCH_PRE_MARGIN_SECS
    for row in normalized:
        candidates = []
        for state in beam:
            for lane in enabled_lanes:
                lane_rows = state[lane]
                if lane_rows and _are_hino_interleave_forbidden(lane_rows[-1], row):
                    continue
                trial = copy.deepcopy(state)
                trial[lane].append(row)
                scheduled_rows = [
                    item
                    for candidate_lane in enabled_lanes
                    for item in _schedule_edf_lane_rows(
                        trial[candidate_lane], int(lane_floors.get(candidate_lane, 0) or 0), lane_label=candidate_lane
                    )
                ]
                late_count = sum(
                    1
                    for item in scheduled_rows
                    if item.get("deadline_secs") is not None and int(item["end_secs"]) > int(item["deadline_secs"])
                )
                late_seconds = sum(
                    max(0, int(item["end_secs"]) - int(item["deadline_secs"]))
                    for item in scheduled_rows
                    if item.get("deadline_secs") is not None
                )
                boundary_overruns = sum(
                    1
                    for item in scheduled_rows
                    if item.get("deadline_secs") is not None
                    and int(item["deadline_secs"]) <= boundary
                    and int(item["end_secs"]) > boundary
                )
                relief_overflow_count = sum(
                    len(trial[candidate_lane])
                    for candidate_lane in enabled_lanes
                    if candidate_lane != PROC_MAIN
                )
                finish_secs = max((int(item["end_secs"]) for item in scheduled_rows), default=0)
                candidates.append(
                    ((late_count, late_seconds, relief_overflow_count, boundary_overruns, finish_secs), trial)
                )
        if not candidates:
            # 全レーンが日野隣接禁止に該当する場合は、最短終了候補を残す。
            state = beam[0]
            for lane in enabled_lanes:
                trial = copy.deepcopy(state)
                trial[lane].append(row)
                scheduled_rows = [
                    item
                    for candidate_lane in enabled_lanes
                    for item in _schedule_edf_lane_rows(
                        trial[candidate_lane], int(lane_floors.get(candidate_lane, 0) or 0), lane_label=candidate_lane
                    )
                ]
                finish_secs = max((int(item["end_secs"]) for item in scheduled_rows), default=0)
                candidates.append(((0, 0, 0, 0, finish_secs), trial))
        candidates.sort(key=lambda item: item[0])
        beam = [state for _, state in candidates[:64]]
    lanes = min(
        beam,
        key=lambda state: _edf_schedule_score({
            "rows": [
                item
                for lane in enabled_lanes
                for item in _schedule_edf_lane_rows(state[lane], int(lane_floors.get(lane, 0) or 0), lane_label=lane)
            ],
            "used_lanes": [lane for lane in enabled_lanes if state[lane]],
        }),
    )
    for lane in lanes:
        lanes[lane] = _schedule_edf_lane_rows(lanes[lane], int(lane_floors.get(lane, 0)), lane_label=lane)
    rows = [row for lane_rows in lanes.values() for row in lane_rows]
    for lane, lane_rows in lanes.items():
        for row in lane_rows:
            row["lane"] = lane
            ddl = row.get("deadline_secs")
            row["late"] = ddl is not None and int(row["end_secs"]) > int(ddl)
    result = {
        "lanes": lanes,
        "lane_floors": dict(lane_floors),
        "rows": rows,
        "used_lanes": [lane for lane, lane_rows in lanes.items() if lane_rows],
    }
    result["late_count"] = sum(1 for row in rows if row["late"])
    result["finish_secs"] = max((int(row["end_secs"]) for row in rows), default=0)
    return _swap_repair_break_boundary(result)


def _latest_start_to_meet_deadline(deadline_secs: Optional[int], work_duration_secs: int) -> Optional[int]:
    """締切までに完了できる最遅開始時刻を返す（見つからなければNone）"""
    if deadline_secs is None:
        return None
    low, high = 0, max(int(deadline_secs), 0)
    best = None
    while low <= high:
        mid = (low + high) // 2
        end_secs = _calc_work_end_with_breaks(mid, work_duration_secs)
        if end_secs <= deadline_secs:
            best = mid
            low = mid + 1
        else:
            high = mid - 1
    return best


def compute_proc_details(mountain_details: pd.DataFrame) -> pd.DataFrame:
    """各行に仮の工程列を付与（CH版では初期値は全てメイン工程）"""
    if mountain_details is None or mountain_details.empty:
        return pd.DataFrame()
    df = mountain_details.copy()
    if "納入先" not in df.columns or not df["納入先"].notna().any():
        df["納入先"] = df.get("納入先コード", df.get("SYUKKASAKI", "")).astype(str)
    df["納入先"] = df["納入先"].astype(str).fillna("").map(_normalize_dest_name)
    df["工程"] = PROC_MAIN
    # 並び：山通番↑ → 移動工数↓ → 納入先↑
    sort_plan = [("山通番", True), ("移動工数", False), ("納入先", True)]
    sort_cols, ascending = [], []
    for col, asc in sort_plan:
        if col in df.columns:
            sort_cols.append(col)
            ascending.append(asc)
    if sort_cols:
        if "移動工数" in sort_cols:
            df["移動工数"] = pd.to_numeric(df["移動工数"], errors="coerce")
        df = df.sort_values(by=sort_cols, ascending=ascending)
    grp_cols = [c for c in ["山通番", "工程"] if c in df.columns]
    if grp_cols:
        df["工程内No"] = df.groupby(grp_cols).cumcount() + 1
    else:
        df["工程内No"] = 1
    return df


def _release_floor_secs(mountain: dict) -> int:
    """山の解禁下限。前便由来の下限が無い山は入車時刻が属する直の開始時刻を使う。"""
    explicit = int(mountain.get("開始時間_秒") or 0)
    if explicit > 0:
        return explicit
    deadline = mountain.get("締め切り_秒")
    pickup = (
        int(deadline) + PICKUP_DEADLINE_BUFFER_SECS
        if deadline is not None
        else _shift_start_secs(0)
    )
    return _shift_start_secs(_shift_index_for_secs(pickup))


def _legacy_assign_processes_by_arrival_time(
    proc_details: pd.DataFrame,
    master_df: pd.DataFrame,
    previous_lane_end_times: Optional[Dict[str, int]] = None,
    return_lane_end_times: bool = False,
    front_pack_diag=None,
    include_internal_times: bool = False,
) -> pd.DataFrame:
    """
    入車時間マスタを元に、メイン工程（1人）で間に合うか判定。
    間に合わない山はリリーフ工程に自動割当。

    ロジック:
    1. 各山の締め切り時間（入車時間）と引取工数を算出
    2. 締め切り時間順に山をソート
    3. メイン工程で「間に合うか」をチェック
    4. 間に合わない場合 → リリーフ工程に割当
    """
    if proc_details is None or proc_details.empty:
        empty_df = pd.DataFrame(columns=["山通番", "山工程", "実開始時間", "照合追加180秒"])
        if return_lane_end_times:
            return empty_df, {PROC_MAIN: 0, PROC_RELIEF: 0, PROC_OVERFLOW: 0}
        return empty_df

    if master_df is None or master_df.empty:
        # マスタがない場合は全てメイン工程
        yamas = sorted(proc_details["山通番"].unique())
        out_df = pd.DataFrame({
            "山通番": yamas,
            "山工程": [PROC_MAIN] * len(yamas),
            "実開始時間": [""] * len(yamas),
            # 2山集荷後に照合180秒: 3山目/5山目/...をTrue
            "照合追加180秒": [((idx + 1) >= 3 and ((idx + 1) % 2 == 1)) for idx in range(len(yamas))],
        })
        if return_lane_end_times:
            return out_df, {PROC_MAIN: 0, PROC_RELIEF: 0, PROC_OVERFLOW: 0}
        return out_df

    prev_lane_end = previous_lane_end_times or {}
    prev_main_end = int(prev_lane_end.get(PROC_MAIN, 0) or 0)
    prev_relief_end = int(prev_lane_end.get(PROC_RELIEF, 0) or 0)
    prev_overflow_end = int(prev_lane_end.get(PROC_OVERFLOW, 0) or 0)
    # Issue #83: レーン別の前回終了時刻。初期割当だけでなく、後段の
    # 再スケジュール(_schedule_proc_rows)でも開始下限として一貫参照する。
    prev_lane_floor: Dict[str, int] = {
        PROC_MAIN: prev_main_end,
        PROC_RELIEF: prev_relief_end,
        PROC_OVERFLOW: prev_overflow_end,
    }

    # 入車時間マスタからマッピングを作成
    master = master_df.copy()
    master["OData_納入先"] = master["OData_納入先"].astype(str).str.strip().apply(_normalize_dest_name)
    master["NONYUHIBIN"] = master["NONYUHIBIN"].astype(str).str.strip().str.translate(_ZEN2HAN_DIGIT_COLON)
    master["入車時間"] = master["入車時間"].astype(str).str.strip()
    master_map = build_master_map_with_duplicate_warning(
        master.to_dict("records"), ("OData_納入先", "NONYUHIBIN"), "入車時間", _logger
    )
    has_set_flag_col = "セットありフラグ" in master.columns
    set_flag_map = {
        (r["OData_納入先"], r["NONYUHIBIN"]): _is_truthy_flag(r.get("セットありフラグ", ""))
        for _, r in master.iterrows()
    }

    # 納入先×各直ごとの「1便目」を特定（セットなし便に対する開始時刻判定で使用）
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

    # 納入先ごとの入車時間グループ（武部の前グループ検索用）
    vendor_time_groups: Dict[str, Dict[int, List[str]]] = {}
    for (v, bin_no), pickup_time in master_map.items():
        if v not in vendor_time_groups:
            vendor_time_groups[v] = {}
        ts = _to_operational_timeline_secs(_time_to_seconds(pickup_time))
        if ts is None:
            continue
        mins = int(ts) // 60
        if mins not in vendor_time_groups[v]:
            vendor_time_groups[v][mins] = []
        vendor_time_groups[v][mins].append(bin_no)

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

    df = proc_details.copy()
    df["移動工数"] = pd.to_numeric(df.get("移動工数", np.nan), errors="coerce")

    # 各山の情報を集計
    mountain_info = []
    mtn_prev_arrival_floor_map: Dict[int, int] = {}
    for yama, sub in df.groupby("山通番", sort=True):
        yama_int = int(yama)
        pal = int(sub.shape[0])
        max_cost = float(sub["移動工数"].max()) if sub["移動工数"].notna().any() else 0.0
        pick_cost_secs = int(np.round(
            max_cost + BASE_ONE_TIME + ((pal - 1) * MIDDLE_WORK) + (pal * BASE_PER_PAL), 0
        ))

        # 引取開始時間を取得（最初のレコードから）
        pickup_start_time_secs = None
        first_row = sub.iloc[0]
        if "引取開始時間" in sub.columns:
            pickup_time_str = str(first_row.get("引取開始時間", "")).strip()
            if pickup_time_str:
                pickup_start_secs = _time_to_seconds(pickup_time_str)
                if pickup_start_secs is not None:
                    pickup_start_time_secs = _to_operational_timeline_secs(pickup_start_secs)

        deadline_secs = None
        start_time_secs = None
        prev_arrival_floor_secs = None
        regular_arrival_secs = None
        set_arrival_secs = None
        has_set_bin = False
        hino_bins_for_mountain: set = set()  # Issue #57

        for _, row in sub.iterrows():
            # 納入先が空の場合は OData_納入先 → SYUKKASAKI の順でフォールバック
            _dest_raw = str(row.get("納入先", "")).strip()
            if not _dest_raw:
                _dest_raw = str(row.get("OData_納入先", "")).strip()
            if not _dest_raw:
                _dest_raw = str(row.get("SYUKKASAKI", "")).strip()
            vendor = _normalize_dest_name(_dest_raw)
            nony = str(row.get("NONYUHIBIN", "")).strip().translate(_ZEN2HAN_DIGIT_COLON)
            order2 = nony[-2:] if len(nony) >= 2 else ""
            if not vendor or not order2:
                _logger.warning(
                    "山%s: 納入先または便番号が空のため明細を除外します 納入先=%r NONYUHIBIN=%r",
                    yama_int,
                    _dest_raw,
                    str(row.get("NONYUHIBIN", "")),
                )
                continue
            # Issue #57: 日野オーダーの便番号（末尾2桁）を収集
            if _is_hino_2lane_target(vendor):
                hino_bins_for_mountain.add(order2)
            # 分割対象拠点は UKEIRE を連結したマスタキーで照合する。
            if vendor in SPLIT_UKEIRE_ROUTES:
                _ukeire = str(row.get("UKEIRE", "")).strip()
                lookup_vendor = f"{vendor}-{_ukeire}" if _ukeire else vendor
            else:
                lookup_vendor = vendor
            pickup, resolved_vendor = resolve_with_ukeire_fallback(
                master_map,
                vendor,
                lookup_vendor,
                order2,
                logger=_logger,
                label=f"入車時間マスタ(山{yama_int})",
            )
            if resolved_vendor is not None:
                # 前便照合(997/1044/1076/1103/1131)とセットフラグ照合も
                # 実際にヒットしたキーで引く必要があるため差し替える。
                lookup_vendor = resolved_vendor
            pickup_secs = _to_operational_timeline_secs(_time_to_seconds(pickup)) if pickup else None
            if pickup_secs is None:
                _logger.warning(
                    "山%s: 入車時間が引けないため明細を除外します 納入先=%s UKEIRE=%s 便=%s 照合キー=%s"
                    " → この山の締切・開始下限が未確定になります",
                    yama_int,
                    vendor,
                    str(row.get("UKEIRE", "")).strip(),
                    order2,
                    (lookup_vendor, order2),
                )
                continue
            set_flag = bool(set_flag_map.get((lookup_vendor, order2), False))
            arrival_order_secs = _arrival_order_secs(nony, pickup_secs)
            if set_flag:
                has_set_bin = True
                set_arrival_secs = arrival_order_secs if set_arrival_secs is None else min(set_arrival_secs, arrival_order_secs)
            else:
                regular_arrival_secs = arrival_order_secs if regular_arrival_secs is None else min(regular_arrival_secs, arrival_order_secs)
            shift_idx = _shift_index_for_secs(pickup_secs)
            strict_deadline = max(0, int(pickup_secs) - PICKUP_DEADLINE_BUFFER_SECS)
            # 引取開始時間を計算
            is_first_trip_in_shift = (vendor_shift_first_bin.get((lookup_vendor, shift_idx), "") == order2)

            if _is_hino_2lane_target(vendor):
                # 日野2レーンは列有無/フラグ値に関わらず同レーン直前便(N-2)を参照する。
                # セットあり時のみ先頭便で同レーン最終便へ巻き戻す。
                try:
                    current_bin = int(order2)
                    lane_count = _get_lane_count(lookup_vendor)
                    prev_bin = _get_prev_bin_for_vendor(
                        lookup_vendor,
                        current_bin,
                        vendor_bin_numbers,
                        allow_wrap=bool(has_set_flag_col and set_flag),
                        offset=lane_count,
                        lane_parity=(current_bin % 2) if lane_count == 2 else None,
                    )
                    if prev_bin is not None:
                        prev_pickup = master_map.get((lookup_vendor, prev_bin), "")
                        prev_secs_raw = _time_to_seconds(prev_pickup) if prev_pickup else None
                        prev_secs = _to_operational_timeline_secs(prev_secs_raw)
                        if prev_secs is not None:
                            st = prev_secs + ARRIVAL_BUFFER_SECS
                            st_prev = st
                        else:
                            st = 0
                            st_prev = 0
                    elif is_first_trip_in_shift:
                        st = _shift_start_secs(shift_idx) + SHIFT_FIRST_TRIP_BUFFER_SECS
                        st_prev = 0
                    else:
                        st = 0
                        st_prev = 0

                    if not set_flag:
                        # セットなしは前日側(24:xx/25:xx)を直接採用せず、当日基準で下限制約を適用する。
                        if int(st) >= DAY_SECS:
                            st = int(st) - DAY_SECS
                        shift_floor = _shift_start_secs(shift_idx) + SHIFT_FIRST_TRIP_BUFFER_SECS
                        st = max(int(st), int(shift_floor))
                except (ValueError, TypeError):
                    st = 0
                    st_prev = 0
            elif not has_set_flag_col:
                # 旧マスタ（セットありフラグ列なし）は従来ルールを維持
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
                        prev_bin = _get_prev_bin_for_vendor(
                            lookup_vendor,
                            current_bin,
                            vendor_bin_numbers,
                            allow_wrap=True,
                            offset=1,
                        )
                        if prev_bin is not None:
                            prev_pickup = master_map.get((lookup_vendor, prev_bin), "")
                            prev_secs = _to_operational_timeline_secs(_time_to_seconds(prev_pickup)) if prev_pickup else None
                            st = _cycle_aware_prev_floor_secs(prev_secs, pickup_secs) if prev_secs is not None else 0
                            st_prev = st
                        else:
                            st = 0
                            st_prev = 0
                    except (ValueError, TypeError):
                        st = 0
                        st_prev = 0
            elif set_flag:
                # セットあり便は従来ルールを適用（前便入車+10分）。日野2レーンは前段で処理済み。
                if vendor == "武部":
                    mins = pickup_secs // 60
                    prev_group_time = _get_prev_group_time(vendor, mins)
                    if prev_group_time is not None:
                        st = (prev_group_time + 10) * 60
                        st_prev = st
                    else:
                        st = pickup_secs + ARRIVAL_BUFFER_SECS
                        st_prev = st
                else:
                    try:
                        current_bin = int(order2)
                        prev_bin = _prev_bin_skipping_same_truck(
                            lookup_vendor, current_bin, vendor_bin_numbers, master_map, pickup_secs,
                        )
                        if prev_bin is not None:
                            prev_pickup = master_map.get((lookup_vendor, prev_bin), "")
                            prev_secs = _to_operational_timeline_secs(_time_to_seconds(prev_pickup)) if prev_pickup else None
                            if prev_secs is not None:
                                st = prev_secs + ARRIVAL_BUFFER_SECS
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
                # セットなし × 各直1便目は納入先に関わらず各直開始+SHIFT_FIRST_TRIP_BUFFER_SECS（移動15分+仕分け10分=25分）。
                st = _shift_start_secs(shift_idx) + SHIFT_FIRST_TRIP_BUFFER_SECS
                try:
                    current_bin = int(order2)
                    prev_bin = _get_prev_bin_for_vendor(
                        lookup_vendor,
                        current_bin,
                        vendor_bin_numbers,
                        allow_wrap=False,
                        offset=1,
                    )
                    if prev_bin is not None:
                        prev_pickup = master_map.get((lookup_vendor, prev_bin), "")
                        prev_secs = _to_operational_timeline_secs(_time_to_seconds(prev_pickup)) if prev_pickup else None
                        if prev_secs is None:
                            st_prev = 0
                        elif int(prev_secs) >= int(pickup_secs):
                            # 前便が現在の便以降に見える = 前サイクル(前夜〜未明)の便で、今日の床にならない。
                            # 例: 豊鉄広久手02(11:40)の前便01は00:40入車=業務日24:40扱い → そのままだと床24:50。
                            # 制約なし(0)にすると、あふれ/再昇格では山の開始下限(各直開始+25分)が使われる。
                            st_prev = 0
                        else:
                            st_prev = prev_secs + ARRIVAL_BUFFER_SECS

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
                    st = pickup_secs + ARRIVAL_BUFFER_SECS
                    st_prev = st
            else:
                try:
                    current_bin = int(order2)
                    # 前便入車時刻 + 10分 を引取開始下限に設定（日野以外は N-1 便）
                    prev_bin = _get_prev_bin_for_vendor(
                        lookup_vendor,
                        current_bin,
                        vendor_bin_numbers,
                        allow_wrap=True,
                        offset=1,
                    )
                    if prev_bin is not None:
                        prev_pickup = master_map.get((lookup_vendor, prev_bin), "")
                        prev_secs = _to_operational_timeline_secs(_time_to_seconds(prev_pickup)) if prev_pickup else None
                        st = _cycle_aware_prev_floor_secs(prev_secs, pickup_secs) if prev_secs is not None else 0
                        st_prev = st
                    else:
                        st = 0  # 初便：前便なし → 開始制約なし
                        st_prev = 0
                except (ValueError, TypeError):
                    st = 0  # order2 解析失敗 → 開始制約なし
                    st_prev = 0

            effective_deadline = strict_deadline
            if has_set_flag_col and set_flag and not _is_hino_2lane_target(vendor):
                # 既存仕様維持: 日野以外はセットあり上限を適用。
                limit_from_st = (
                    _set_flag_main_limit_secs(_shift_index_for_secs(int(st)))
                    if (st is not None and st > 0) else 0
                )
                limit_from_pickup = _set_flag_main_limit_secs(shift_idx)
                effective_deadline = max(
                    effective_deadline,
                    limit_from_st,
                    limit_from_pickup,
                )

            if deadline_secs is None or effective_deadline < deadline_secs:
                deadline_secs = effective_deadline
            if start_time_secs is None or st > start_time_secs:
                start_time_secs = st  # 最も遅い「前便入車+10分」を開始下限にする
            if prev_arrival_floor_secs is None or st_prev > prev_arrival_floor_secs:
                prev_arrival_floor_secs = st_prev

        mountain_info.append({
            "山通番": yama_int,
            "引取工数_秒": pick_cost_secs,
            "締め切り_秒": deadline_secs,
            "開始時間_秒": start_time_secs,
            "引取開始時間_秒": pickup_start_time_secs,
            "通常便入車_秒": regular_arrival_secs,
            "セット便入車_秒": set_arrival_secs,
            "セット単独山": has_set_bin and regular_arrival_secs is None,
            "日野便番号セット": hino_bins_for_mountain,  # Issue #57
        })
        mtn_prev_arrival_floor_map[yama_int] = int(prev_arrival_floor_secs or 0)
        if deadline_secs is None:
            _logger.warning(
                "山%s: 締切が確定しませんでした（全明細がマスタ未照合）。"
                "この山は締切超過判定・EDF並べ替えの対象外になります",
                yama_int,
            )

    if not mountain_info:
        return pd.DataFrame(columns=["山通番", "山工程", "実開始時間", "照合追加180秒"])

    # 混載山の救済判定用: 納入先×便(末尾2桁)単位で仮分割した作業単位を構築
    # 実山の組み方は変えず、「分割して考えればリリーフで間に合うか」の可否判定だけに使う。
    yama_split_units_map: Dict[int, List[dict]] = {}
    for yama, sub in df.groupby("山通番", sort=True):
        units: Dict[Tuple[str, str], dict] = {}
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
                continue

            key = (vendor, order2)
            if key not in units:
                units[key] = {
                    "vendor": vendor,
                    "order2": order2,
                    "rows": [],
                    "deadline": None,
                    "start_floor": 0,
                }
            units[key]["rows"].append(row)

            # 分割対象拠点は UKEIRE を連結したマスタキーで照合する。
            if vendor in SPLIT_UKEIRE_ROUTES:
                _ukeire = str(row.get("UKEIRE", "")).strip()
                lookup_vendor = f"{vendor}-{_ukeire}" if _ukeire else vendor
            else:
                lookup_vendor = vendor
            pickup = master_map.get((lookup_vendor, order2), "")
            pickup_secs = _to_operational_timeline_secs(_time_to_seconds(pickup)) if pickup else None
            if pickup_secs is None:
                continue
            strict_deadline = max(0, int(pickup_secs) - PICKUP_DEADLINE_BUFFER_SECS)

            set_flag = bool(set_flag_map.get((lookup_vendor, order2), False))
            shift_idx = _shift_index_for_secs(pickup_secs)
            is_first_trip_in_shift = (vendor_shift_first_bin.get((lookup_vendor, shift_idx), "") == order2)

            if _is_hino_2lane_target(vendor):
                # リリーフ救済判定でも、日野2レーンは同レーン直前便(N-2)参照を使う。
                try:
                    current_bin = int(order2)
                    lane_count = _get_lane_count(lookup_vendor)
                    prev_bin = _get_prev_bin_for_vendor(
                        lookup_vendor,
                        current_bin,
                        vendor_bin_numbers,
                        allow_wrap=bool(has_set_flag_col and set_flag),
                        offset=lane_count,
                        lane_parity=(current_bin % 2) if lane_count == 2 else None,
                    )
                    if prev_bin is not None:
                        prev_pickup = master_map.get((lookup_vendor, prev_bin), "")
                        prev_secs = _to_operational_timeline_secs(_time_to_seconds(prev_pickup)) if prev_pickup else None
                        st = (prev_secs + 10 * 60) if prev_secs is not None else 0
                    elif is_first_trip_in_shift:
                        st = _shift_start_secs(shift_idx) + SHIFT_FIRST_TRIP_BUFFER_SECS
                    else:
                        st = 0

                    if not set_flag:
                        # セットなしは前日側(24:xx/25:xx)を直接採用せず、当日基準で下限制約を適用する。
                        if int(st) >= DAY_SECS:
                            st = int(st) - DAY_SECS
                        shift_floor = _shift_start_secs(shift_idx) + SHIFT_FIRST_TRIP_BUFFER_SECS
                        st = max(int(st), int(shift_floor))
                except (ValueError, TypeError):
                    st = 0
            elif not has_set_flag_col:
                if vendor == "武部":
                    mins = pickup_secs // 60
                    prev_group_time = _get_prev_group_time(vendor, mins)
                    st = ((prev_group_time + 10) * 60) if prev_group_time is not None else 0
                else:
                    try:
                        current_bin = int(order2)
                        prev_bin = _get_prev_bin_for_vendor(
                            lookup_vendor,
                            current_bin,
                            vendor_bin_numbers,
                            allow_wrap=True,
                            offset=1,
                        )
                        if prev_bin is not None:
                            prev_pickup = master_map.get((lookup_vendor, prev_bin), "")
                            prev_secs = _to_operational_timeline_secs(_time_to_seconds(prev_pickup)) if prev_pickup else None
                            st = _cycle_aware_prev_floor_secs(prev_secs, pickup_secs) if prev_secs is not None else 0
                        else:
                            st = 0
                    except (ValueError, TypeError):
                        st = 0
            elif set_flag:
                if vendor == "武部":
                    mins = pickup_secs // 60
                    prev_group_time = _get_prev_group_time(vendor, mins)
                    st = ((prev_group_time + 10) * 60) if prev_group_time is not None else (pickup_secs + 10 * 60)
                else:
                    try:
                        current_bin = int(order2)
                        prev_bin = _prev_bin_skipping_same_truck(
                            lookup_vendor, current_bin, vendor_bin_numbers, master_map, pickup_secs,
                        )
                        if prev_bin is not None:
                            prev_pickup = master_map.get((lookup_vendor, prev_bin), "")
                            prev_secs = _to_operational_timeline_secs(_time_to_seconds(prev_pickup)) if prev_pickup else None
                            st = (prev_secs + 10 * 60) if prev_secs is not None else 0
                        else:
                            st = 0
                    except (ValueError, TypeError):
                        st = 0
            elif is_first_trip_in_shift:
                st = _shift_start_secs(shift_idx) + SHIFT_FIRST_TRIP_BUFFER_SECS
            elif vendor == "武部":
                mins = pickup_secs // 60
                prev_group_time = _get_prev_group_time(vendor, mins)
                st = ((prev_group_time + 10) * 60) if prev_group_time is not None else (pickup_secs + 10 * 60)
            else:
                try:
                    current_bin = int(order2)
                    prev_bin = _get_prev_bin_for_vendor(
                        lookup_vendor,
                        current_bin,
                        vendor_bin_numbers,
                        allow_wrap=True,
                        offset=1,
                    )
                    if prev_bin is not None:
                        prev_pickup = master_map.get((lookup_vendor, prev_bin), "")
                        prev_secs = _to_operational_timeline_secs(_time_to_seconds(prev_pickup)) if prev_pickup else None
                        st = _cycle_aware_prev_floor_secs(prev_secs, pickup_secs) if prev_secs is not None else 0
                    else:
                        st = 0
                except (ValueError, TypeError):
                    st = 0

            effective_deadline = strict_deadline
            if has_set_flag_col and set_flag and not _is_hino_2lane_target(vendor):
                limit_from_st = _set_flag_main_limit_secs(_shift_index_for_secs(int(st))) if (st is not None and st > 0) else 0
                limit_from_pickup = _set_flag_main_limit_secs(shift_idx)
                effective_deadline = max(effective_deadline, limit_from_st, limit_from_pickup)

            prev_deadline = units[key]["deadline"]
            units[key]["deadline"] = effective_deadline if prev_deadline is None else min(prev_deadline, effective_deadline)
            units[key]["start_floor"] = max(int(units[key]["start_floor"]), int(st or 0))

        split_units = []
        for u in units.values():
            u_rows = pd.DataFrame(u["rows"])
            pal = int(u_rows.shape[0])
            max_cost = float(pd.to_numeric(u_rows.get("移動工数", np.nan), errors="coerce").max()) if pal > 0 else 0.0
            work_secs = int(np.round(max_cost + BASE_ONE_TIME + ((pal - 1) * MIDDLE_WORK) + (pal * BASE_PER_PAL), 0))
            split_units.append({
                "work": work_secs,
                "deadline": u.get("deadline"),
                "start_floor": int(u.get("start_floor") or 0),
            })

        yama_split_units_map[int(yama)] = split_units

    # 工程ごとの作業終了時間を追跡 + 照合時間（2山目ごとに開始時刻へ180秒加算）
    main_end_time = 0
    relief_end_time = 0
    relief_started = False
    overflow_started = False
    main_mountain_count = 0  # メイン工程の山数カウント
    relief_mountain_count = 0  # リリーフ工程の山数カウント
    main_schedule_anchored = False  # start_floorで実時刻に固定されたらTrue
    results = []

    def _deadline_for_eval(deadline_val: Optional[int], start_or_end_secs: Optional[int]) -> Optional[int]:
        if deadline_val is None:
            return None
        ddl = int(deadline_val)
        if start_or_end_secs is None:
            return ddl
        if int(start_or_end_secs) >= DAY_SECS and ddl < DAY_SECS:
            return ddl + DAY_SECS
        return ddl

    unscheduled = [dict(m) for m in mountain_info]
    while unscheduled:
        m, is_prefetch = _pick_next_main_mountain(
            unscheduled=unscheduled,
            main_end_time=main_end_time,
            main_mountain_count=main_mountain_count,
            lane_floor=prev_main_end,
        )

        yama = int(m["山通番"])
        work_duration = int(m["引取工数_秒"])
        deadline = m.get("締め切り_秒")
        start_time = m.get("開始時間_秒")

        # メイン工程へ置いた場合の可否を評価（前便入車+10分を開始下限として反映）
        next_main_idx = main_mountain_count + 1
        # A案: can_main初回判定に照合180秒を反映（3山目/5山目/...）
        main_inspection_delay = 180 if (next_main_idx >= 3 and next_main_idx % 2 == 1) else 0
        sequential_time = main_end_time + main_inspection_delay
        # start_floorが順繋時刻より遅い場合が「前便入車+10分」の拘束が発動した状態
        is_floor_binding = (
            start_time is not None and start_time > 0
            and start_time > sequential_time
        )
        if main_mountain_count == 0:
            floor_time = max(sequential_time, start_time or 0, prev_main_end)
        else:
            floor_time = max(sequential_time, start_time or 0)
        actual_start = _adjust_start_for_breaks(floor_time, work_duration)
        work_end = _calc_work_end_with_breaks(actual_start, work_duration)
        # 巻き戻り等で開始が翌日基準(24h超)の便は、締切も同軸へそろえて比較する。
        deadline_for_eval = _deadline_for_eval(deadline, actual_start)
        can_main = deadline_for_eval is None or work_end <= int(deadline_for_eval)

        if can_main:
            main_mountain_count += 1
            main_end_time = work_end
            # 実開始時間は後で締切逆算シフトを適用するため、生の秒数を保持
            results.append({
                "山通番": yama,
                "山工程": PROC_MAIN,
                "_raw_start": actual_start,
                "_raw_end": work_end,
                # start_floor固定 or それ以降の山 → 実時刻確定済み、T0加算不要
                "_is_anchored": main_schedule_anchored or is_floor_binding,
                "前倒し": bool(is_prefetch),
                "照合追加180秒": False,
                "_end_secs": int(work_end),
            })
            if is_floor_binding:
                main_schedule_anchored = True  # 以降の山も実時刻確定済みとする
            unscheduled = [u for u in unscheduled if int(u["山通番"]) != yama]
            continue

        # メインで間に合わない → リリーフ工程
        next_relief_idx = relief_mountain_count + 1
        relief_delay = 0  # 照合180秒は後処理で開始時間順に付与
        if not relief_started:
            # リリーフ1山目のみ、前回リリーフ終了時刻を開始下限へ反映する。
            if deadline is not None:
                latest_start = _latest_start_to_meet_deadline(deadline, work_duration)
                if latest_start is not None:
                    constrained_start = max(latest_start, start_time or 0, prev_relief_end)
                    relief_start = _adjust_start_for_breaks(constrained_start + relief_delay, work_duration)
                else:
                    relief_start = _adjust_start_for_breaks(max(start_time or 0, prev_relief_end) + relief_delay, work_duration)
            else:
                relief_start = _adjust_start_for_breaks(max(start_time or 0, prev_relief_end) + relief_delay, work_duration)
        else:
            relief_start = _adjust_start_for_breaks(
                max(relief_end_time, start_time or 0) + relief_delay, work_duration
            )
        relief_end = _calc_work_end_with_breaks(relief_start, work_duration)
        relief_mountain_count += 1
        relief_end_time = relief_end
        relief_started = True
        results.append({
            "山通番": yama,
            "山工程": PROC_RELIEF,
            "実開始時間": _seconds_to_hhmm(relief_start),
            "_raw_start": None,
            "_raw_end": None,
            "前倒し": False,
            "照合追加180秒": False,
            "_end_secs": int(relief_end),
        })
        unscheduled = [u for u in unscheduled if int(u["山通番"]) != yama]

    # ── メイン工程 実開始時間を入車時間マスタに紐づけてシフト ──
    # 「前便入車+10分」で実時刻に固定されていない山に限り T0 = min(締切-raw_end) でシフトする。
    # 固定済みの山（_is_anchored=True）は已に実時刻なので T0 を加算しない。
    mtn_deadline_map = {m["山通番"]: m["締め切り_秒"] for m in mountain_info}
    mtn_work_map    = {m["山通番"]: m["引取工数_秒"]  for m in mountain_info}
    mtn_start_floor_map = {m["山通番"]: m.get("開始時間_秒") for m in mountain_info}
    mtn_regular_arrival_map = {m["山通番"]: m.get("通常便入車_秒") for m in mountain_info}
    mtn_set_arrival_map = {m["山通番"]: m.get("セット便入車_秒") for m in mountain_info}
    mtn_set_only_map = {m["山通番"]: bool(m.get("セット単独山")) for m in mountain_info}
    mtn_floor_at_assign = dict(mtn_start_floor_map)  # 前詰めで書き換わる前の元の床
    mtn_hino_bins_map   = {m["山通番"]: m.get("日野便番号セット", set()) for m in mountain_info}  # Issue #57

    shift_candidates = [
        mtn_deadline_map[r["山通番"]] - r["_raw_end"]
        for r in results
        if r["山工程"] == PROC_MAIN
        and not r.get("_is_anchored")          # 固定済み山は対象外
        and r.get("_raw_end") is not None
        and mtn_deadline_map.get(r["山通番"]) is not None
    ]
    T0 = max(0, min(shift_candidates)) if shift_candidates else 0

    # T0後は「山ごとの開始下限(start_floor)」と「前山の終了時刻(seq_floor)」も同時に満たす。
    # 修正前: _raw_start + T0 を一律適用し、前詰め余地を使えないケースがあった。
    # 修正後: max(_raw_start + T0, start_floor, seq_floor) で逐次配置する。
    results_main = [r for r in results if r["山工程"] == PROC_MAIN and r.get("_raw_start") is not None]
    results_main.sort(
        key=lambda r: (
            int(r.get("_raw_start") or 0),
            int(mtn_start_floor_map.get(r["山通番"]) or 0),
            int(r["山通番"]),
        )
    )
    seq_floor = _shift_start_secs(0)
    for r in results_main:
        work_dur = int(mtn_work_map.get(r["山通番"], 0))
        if r.get("_is_anchored"):
            # _is_anchored=True は時刻固定済みのため変更せず、連続制約のみ更新。
            anchored_start = int(r["_raw_start"])
            anchored_end = int(r.get("_raw_end") or _calc_work_end_with_breaks(anchored_start, work_dur))
            r["実開始時間"] = _seconds_to_hhmm(anchored_start)
            r["実終了時間"] = _seconds_to_hhmm(anchored_end)
            r["_end_secs"] = int(anchored_end)
            seq_floor = anchored_end
            continue

        start_floor = int(mtn_start_floor_map.get(r["山通番"]) or 0)
        t0_shifted = int(r["_raw_start"]) + int(T0)
        candidate = max(t0_shifted, start_floor, seq_floor)
        new_start = _adjust_start_for_breaks(candidate, work_dur)
        new_end = _calc_work_end_with_breaks(new_start, work_dur)
        r["実開始時間"] = _seconds_to_hhmm(new_start)
        r["実終了時間"] = _seconds_to_hhmm(new_end)
        r["_end_secs"] = int(new_end)
        seq_floor = new_end

    for r in results:
        if r["山工程"] == PROC_MAIN and r.get("_raw_start") is not None and not r.get("実開始時間"):
            # フォールバック: MAIN山で未設定が残った場合のみ従来の生時刻を採用
            r["実開始時間"] = _seconds_to_hhmm(int(r["_raw_start"]))
            if r.get("_raw_end") is not None:
                r["実終了時間"] = _seconds_to_hhmm(int(r["_raw_end"]))
                r["_end_secs"] = int(r["_raw_end"])
        r.pop("_raw_start", None)
        r.pop("_raw_end",   None)

    def _schedule_proc_rows(
        proc_rows: List[dict],
        proc_label: str,
        prefer_deadline_order: bool = False,
        respect_existing_start: bool = True,
        lane_floor_secs: Optional[int] = None,
    ):
        if not proc_rows:
            return

        if prefer_deadline_order:
            proc_rows.sort(
                key=lambda r: (
                    _axis_aligned_deadline_secs(
                        mtn_deadline_map.get(int(r["山通番"])),
                        mtn_start_floor_map.get(int(r["山通番"])),
                    ) is None,
                    _axis_aligned_deadline_secs(
                        mtn_deadline_map.get(int(r["山通番"])),
                        mtn_start_floor_map.get(int(r["山通番"])),
                    ) or float("inf"),
                    int(r["山通番"]),
                )
            )
        else:
            proc_rows.sort(
                key=lambda r: (
                    _time_to_seconds(r.get("実開始時間", "99:99")) is None,
                    _time_to_seconds(r.get("実開始時間", "99:99")) or float("inf"),
                    int(r["山通番"]),
                )
            )

        # Issue #83: 前回仕分けの同一レーン終了時刻を開始下限に反映する。
        # 従来は prev_end=0 固定で、初期割当に入れた前回終了時刻が
        # T0シフト・探索(_reschedule_rows)の再計算で失われていた。
        if lane_floor_secs is None:
            lane_floor_secs = prev_lane_floor.get(proc_label, 0)
        prev_end = int(lane_floor_secs or 0)
        for order_idx, r in enumerate(proc_rows):
            yama_no = int(r["山通番"])
            work_dur = int(mtn_work_map.get(yama_no, 0))
            deadline = mtn_deadline_map.get(yama_no)
            start_floor = mtn_start_floor_map.get(yama_no) or 0
            existing_start = None

            inspection_delay = 180 if (order_idx >= 2 and order_idx % 2 == 0) else 0
            seq_floor = prev_end + inspection_delay

            # アンカー済みメイン山は後段再スケジュールで時刻を上書きしない。
            if proc_label == PROC_MAIN and r.get("_is_anchored"):
                existing_start = _time_to_seconds(r.get("実開始時間", ""))
                if existing_start is not None:
                    r["実開始時間"] = _seconds_to_hhmm(existing_start)
                    r["照合追加180秒"] = bool(inspection_delay)
                    # Issue #83: レーン床のみを下限にクランプする。旧実装はアンカー山の終了時刻へ
                    # prev_end を下方リセットしており、床0（引継ぎなし）ではその挙動を厳密に維持する
                    # 必要がある（max(prev_end, ...) は床0でも挙動を変え、issue52b の回帰を生んだ）。
                    prev_end = max(int(lane_floor_secs or 0), _calc_work_end_with_breaks(existing_start, work_dur))
                    continue

            # リリーフ先頭は、単独山を含めて最早開始（start_floor/seq_floor）を優先する。
            if proc_label == PROC_RELIEF and order_idx == 0 and deadline is not None:
                candidate_start = max(start_floor, seq_floor)
            else:
                candidate_start = max(start_floor, seq_floor)
                # メイン工程は既に確定済みの表示開始時刻を不必要に前倒ししない。
                if proc_label == PROC_MAIN and respect_existing_start:
                    existing_start = _time_to_seconds(r.get("実開始時間", ""))
                    if existing_start is not None:
                        candidate_start = max(candidate_start, existing_start)

            # メイン工程の既存開始時刻は既に休憩調整済みのため、再調整すると二重遅延になる。
            if proc_label == PROC_MAIN and respect_existing_start and existing_start is not None and candidate_start == existing_start:
                new_start = existing_start
            else:
                new_start = _adjust_start_for_breaks(candidate_start, work_dur)
            r["実開始時間"] = _seconds_to_hhmm(new_start)
            r["照合追加180秒"] = bool(inspection_delay)
            prev_end = _calc_work_end_with_breaks(new_start, work_dur)
            r["_end_secs"] = int(prev_end)

    # ── 開始時刻を再計算（リリーフは締切優先） ──
    _schedule_proc_rows([r for r in results if r["山工程"] == PROC_MAIN], PROC_MAIN)
    _schedule_proc_rows(
        [r for r in results if r["山工程"] == PROC_RELIEF],
        PROC_RELIEF,
        prefer_deadline_order=True,
    )

    # ── 安全弁: メイン工程で締切超過した山はリリーフへ再振分け ──
    late_main_yamas = []
    for r in results:
        if r.get("山工程") != PROC_MAIN:
            continue
        yama_no = int(r["山通番"])
        deadline = mtn_deadline_map.get(yama_no)
        if deadline is None:
            continue
        start_secs = _time_to_seconds(r.get("実開始時間", ""))
        if start_secs is None:
            continue
        end_secs = _calc_work_end_with_breaks(start_secs, int(mtn_work_map.get(yama_no, 0)))
        deadline_for_eval = _deadline_for_eval(deadline, start_secs)
        if deadline_for_eval is not None and end_secs > int(deadline_for_eval):
            late_main_yamas.append(yama_no)

    if late_main_yamas:
        # まずメイン工程内の並び替えで救済可能かを試す。
        # 前倒し判定は近似であるため、ここで締切優先順を再評価する。
        main_rows = [r for r in results if r["山工程"] == PROC_MAIN]
        _schedule_proc_rows(
            main_rows,
            PROC_MAIN,
            prefer_deadline_order=True,
            respect_existing_start=False,
        )

        # 締切優先で並べ直したメイン工程を、締切を守れる範囲で実時刻へシフトする。
        # これにより 00:xx 起点の仮時刻を運用時刻帯に寄せる。
        reorder_shift_candidates = []
        for r in main_rows:
            yama_no = int(r["山通番"])
            deadline = mtn_deadline_map.get(yama_no)
            start_secs = _time_to_seconds(r.get("実開始時間", ""))
            if deadline is None or start_secs is None:
                continue
            work_dur = int(mtn_work_map.get(yama_no, 0))
            end_secs = _calc_work_end_with_breaks(start_secs, work_dur)
            deadline_for_eval = _deadline_for_eval(deadline, start_secs)
            if deadline_for_eval is not None:
                reorder_shift_candidates.append(int(deadline_for_eval) - int(end_secs))
        reorder_t0 = max(0, min(reorder_shift_candidates)) if reorder_shift_candidates else 0
        if reorder_t0 > 0:
            for r in main_rows:
                yama_no = int(r["山通番"])
                work_dur = int(mtn_work_map.get(yama_no, 0))
                start_secs = _time_to_seconds(r.get("実開始時間", ""))
                if start_secs is None:
                    continue
                shifted = _adjust_start_for_breaks(int(start_secs) + int(reorder_t0), work_dur)
                r["実開始時間"] = _seconds_to_hhmm(shifted)

        late_after_reorder = []
        for r in main_rows:
            yama_no = int(r["山通番"])
            deadline = mtn_deadline_map.get(yama_no)
            if deadline is None:
                continue
            start_secs = _time_to_seconds(r.get("実開始時間", ""))
            if start_secs is None:
                continue
            end_secs = _calc_work_end_with_breaks(start_secs, int(mtn_work_map.get(yama_no, 0)))
            deadline_for_eval = _deadline_for_eval(deadline, start_secs)
            if deadline_for_eval is not None and end_secs > int(deadline_for_eval):
                late_after_reorder.append(yama_no)

        if late_after_reorder:
            late_set = set(late_after_reorder)
            for r in results:
                yama_no = int(r["山通番"])
                if yama_no in late_set:
                    r["山工程"] = PROC_RELIEF
                    r["実開始時間"] = ""

            _schedule_proc_rows([r for r in results if r["山工程"] == PROC_MAIN], PROC_MAIN)
            _schedule_proc_rows(
                [r for r in results if r["山工程"] == PROC_RELIEF],
                PROC_RELIEF,
                prefer_deadline_order=True,
            )

    # ── リリーフ最小化: メインへ戻せる山を再昇格 ──
    def _collect_late_yamas(target_rows: List[dict], proc_label: str) -> List[int]:
        late = []
        for rr in target_rows:
            if rr.get("山工程") != proc_label:
                continue
            yy = int(rr["山通番"])
            ddl = mtn_deadline_map.get(yy)
            if ddl is None:
                continue
            st = _time_to_seconds(rr.get("実開始時間", ""))
            if st is None:
                continue
            en = _calc_work_end_with_breaks(st, int(mtn_work_map.get(yy, 0)))
            ddl_for_eval = _deadline_for_eval(ddl, st)
            if ddl_for_eval is not None and en > int(ddl_for_eval):
                late.append(yy)
        return late

    def _reschedule_rows(target_rows: List[dict]):
        _schedule_proc_rows(
            [r for r in target_rows if r["山工程"] == PROC_MAIN],
            PROC_MAIN,
            prefer_deadline_order=True,
            respect_existing_start=False,
        )
        _schedule_proc_rows(
            [r for r in target_rows if r["山工程"] == PROC_RELIEF],
            PROC_RELIEF,
            prefer_deadline_order=True,
        )

    def _late_score(target_rows: List[dict]) -> Tuple[int, int, int]:
        late_main = _collect_late_yamas(target_rows, PROC_MAIN)
        late_relief = _collect_late_yamas(target_rows, PROC_RELIEF)
        return (len(set(late_main + late_relief)), len(late_relief), len(late_main))

    def _state_score(target_rows: List[dict]) -> Tuple[int, int, int, int]:
        late_total, late_relief, late_main = _late_score(target_rows)
        relief_count = sum(1 for rr in target_rows if rr.get("山工程") == PROC_RELIEF)
        return (late_total, late_main, late_relief, relief_count)
    
    def _serialized_state_score(target_rows: List[dict]) -> Tuple[int, int, int, int]:
        """探索の採点を、最終整列(_serialize_lanes_final)後の実際の締切超過で行う。

        画面に出る「締切超過」列と同じ判定基準を使うことで、探索が選んだ
        組合せが最終出力でも本当に超過ゼロであることを保証する(#124配線C)。
        """
        trial_rows = copy.deepcopy(target_rows)
        _serialize_lanes_final(trial_rows)
        late_main = sum(1 for rr in trial_rows if rr.get("山工程") == PROC_MAIN and rr.get("締切超過"))
        late_relief = sum(1 for rr in trial_rows if rr.get("山工程") == PROC_RELIEF and rr.get("締切超過"))
        late_total = sum(
            1 for rr in trial_rows
            if rr.get("締切超過") and str(rr.get("山工程")) in (PROC_MAIN, PROC_RELIEF)
        )
        relief_count = sum(1 for rr in trial_rows if rr.get("山工程") == PROC_RELIEF)
        return (late_total, late_main, late_relief, relief_count)

    def _serialize_lanes_final(target_rows: List[dict]):
        # Issue #36: 出力直前の最終直列化。探索・前詰め試行(trial_rows評価)には
        # 一切関与しない独立ステップ。山工程は不変とし、
        # 同一レーン内で重複する山だけを運用タイムライン秒上で後ろ倒しして解消する。
        #
        # Issue #166派生の nan 修正: リリーフ/あふれ生成経路は「実終了時間」キーを
        # 一度も持たないまま出力に到達することがあった(_end_secsのみ更新)。
        # 従来はEDF品質保護の復帰(selected_rows[:] = edf_result_clean)が必ず発火し、
        # キーを持つEDF側の行に丸ごと置き換わっていたため露出しなかった。
        # ここでは「キーが既にある行だけ更新する」ガードを外し、常に書き込む。
        def _row_start_secs(rr: dict):
            internal_start = rr.get("_start_secs")
            if internal_start is not None:
                try:
                    if not pd.isna(internal_start):
                        return int(internal_start)
                except (TypeError, ValueError):
                    pass
            return _to_operational_timeline_secs(
                _time_to_seconds(str(rr.get("実開始時間", "")))
            )

        def _op_start(rr: dict):
            st = _row_start_secs(rr)
            return (st is None, st if st is not None else float("inf"), int(rr.get("山通番", 0)))

        def _serialize_lane_overlaps():

            lane_labels = []
            for rr in target_rows:
                label = rr.get("山工程")
                if label not in lane_labels:
                    lane_labels.append(label)

            for proc_label in lane_labels:
                lane_rows = [rr for rr in target_rows if rr.get("山工程") == proc_label]
                lane_rows.sort(key=_op_start)
                lane_breaks = _breaks_for_proc(proc_label)
                prev_end = int(prev_lane_floor.get(proc_label, 0) or 0) or None
                valid_idx = 0
                for rr in lane_rows:
                    current_start = _row_start_secs(rr)
                    if current_start is None:
                        rr["照合追加180秒"] = False
                        rr["締切超過"] = False
                        continue
                    yama_no = int(rr["山通番"])
                    work_dur = int(mtn_work_map.get(yama_no, 0))
                    inspection_delay = 180 if (valid_idx >= 2 and valid_idx % 2 == 0) else 0
                    rr["照合追加180秒"] = bool(inspection_delay)

                    candidate = int(current_start)
                    if prev_end is not None:
                        candidate = max(candidate, int(prev_end) + inspection_delay)

                    if candidate > int(current_start):
                        new_start = int(
                            _adjust_start_for_breaks(
                                candidate, work_dur, break_times=lane_breaks
                            )
                        )
                        rr["実開始時間"] = _seconds_to_hhmm(new_start % 86400)
                        end_secs = int(
                            _calc_work_end_with_breaks(
                                new_start, work_dur, break_times=lane_breaks
                            )
                        )
                        rr["_end_secs"] = end_secs
                        rr["実終了時間"] = _seconds_to_hhmm(end_secs % 86400)
                    else:
                        new_start = int(current_start)
                        end_secs = int(
                            _calc_work_end_with_breaks(
                                new_start, work_dur, break_times=lane_breaks
                            )
                        )
                        rr["_end_secs"] = end_secs
                        rr["実終了時間"] = _seconds_to_hhmm(end_secs % 86400)

                    rr["_start_secs"] = int(new_start)
                    ddl = mtn_deadline_map.get(yama_no)
                    ddl_for_eval = _deadline_for_eval(ddl, new_start) if ddl is not None else None
                    rr["締切超過"] = bool(
                        ddl is not None
                        and ddl_for_eval is not None
                        and int(end_secs) > int(ddl_for_eval)
                    )

                    prev_end = int(end_secs)
                    valid_idx += 1

        for _ in range(max(1, len(target_rows) + 1)):
            _serialize_lane_overlaps()
            row_by_yama = {int(rr["山通番"]): rr for rr in target_rows}
            changed = False
            for set_yama, set_row in row_by_yama.items():
                if not mtn_set_only_map.get(set_yama):
                    continue
                set_arrival = mtn_set_arrival_map.get(set_yama)
                if set_arrival is None:
                    continue
                predecessor_ends = []
                for regular_yama, regular_arrival in mtn_regular_arrival_map.items():
                    if regular_arrival is None or int(regular_arrival) >= int(set_arrival):
                        continue
                    regular_row = row_by_yama.get(int(regular_yama))
                    if regular_row is None:
                        continue
                    regular_end = regular_row.get("_end_secs")
                    if regular_end is not None:
                        predecessor_ends.append(int(regular_end))
                if not predecessor_ends:
                    continue
                set_start = _row_start_secs(set_row)
                priority_floor = max(predecessor_ends)
                if set_start is None or int(set_start) >= priority_floor:
                    continue
                lane = str(set_row.get("山工程", PROC_MAIN))
                adjusted_start = int(_adjust_start_for_breaks(
                    priority_floor,
                    int(mtn_work_map.get(set_yama, 0)),
                    break_times=_breaks_for_proc(lane),
                ))
                set_row["実開始時間"] = _seconds_to_hhmm(adjusted_start % 86400)
                set_row["_start_secs"] = int(adjusted_start)
                changed = True
            if not changed:
                break

        _serialize_lane_overlaps()

    def _state_key(target_rows: List[dict]) -> Tuple[Tuple[int, str], ...]:
        return tuple(sorted((int(rr["山通番"]), str(rr.get("山工程", PROC_MAIN))) for rr in target_rows))

    def _prioritized_yamas(
        target_rows: List[dict],
        proc_label: str,
        limit: int = 8,
        late_only: bool = False,
    ) -> List[int]:
        late_set = set(_collect_late_yamas(target_rows, proc_label))
        candidates = [int(rr["山通番"]) for rr in target_rows if rr.get("山工程") == proc_label]
        if late_only:
            candidates = [y for y in candidates if y in late_set]
        ranked = sorted(
            candidates,
            key=lambda y: (
                y not in late_set,
                mtn_deadline_map.get(y) is None,
                mtn_deadline_map.get(y) or float("inf"),
                y,
            ),
        )
        if len(ranked) <= limit:
            return ranked
        return ranked[:limit]

    def _reset_row_after_lane_change(row: dict, new_label: str):
        row["山工程"] = new_label
        row["実開始時間"] = ""
        row["前倒し"] = False
        row["照合追加180秒"] = False
        row["_is_anchored"] = False

    # ── 最終最適化: 全割当パターン探索 ──
    # 山数が閾値以下なら全 2^n レーン割当を列挙し、最良解を選択。
    # 各レーン内の順序は締切優先ソート（実験で最適に近いことを確認済み）。
    EXHAUSTIVE_THRESHOLD = 14  # 2^14 = 16384 パターン

    all_yamas = sorted(set(int(r["山通番"]) for r in results))
    n_yamas = len(all_yamas)

    def _build_trial_from_assignment(assignment_bits: int) -> List[dict]:
        """ビットマスクに基づきレーン割当を行いスケジュールした試行を返す。
        bit i == 0 → メイン, bit i == 1 → リリーフ"""
        trial = copy.deepcopy(results)
        yama_to_proc = {}
        for i, yama_no in enumerate(all_yamas):
            proc = PROC_RELIEF if (assignment_bits >> i) & 1 else PROC_MAIN
            yama_to_proc[yama_no] = proc
        for r in trial:
            yno = int(r["山通番"])
            new_proc = yama_to_proc.get(yno, PROC_MAIN)
            if r.get("山工程") != new_proc:
                _reset_row_after_lane_change(r, new_proc)
        # Issue #123 検証結果(2026-09-16): 全trialで_is_anchoredを一律解除すると、
        # 探索の再スケジュール(_schedule_proc_rows)は簡易な締切順チェインへ
        # フォールバックし、元の貪欲アルゴリズム(_pick_next_main_mountain)が持つ
        # 「前倒しで他山を新たに遅延させない」等の安全策が失われる。実データ
        # (tests/test_issue_edf_integration.py)で締切超過が大幅に悪化したため、
        # 本対応は撤回し、_reset_row_after_lane_changeによる変更山のみの
        # 解除(既存動作)に戻す。
        _reschedule_rows(trial)
        return trial

    if n_yamas <= EXHAUSTIVE_THRESHOLD:
        best_snapshot = copy.deepcopy(results)
        _reschedule_rows(best_snapshot)
        best_score = _serialized_state_score(best_snapshot)

        total_patterns = 1 << n_yamas
        for bits in range(total_patterns):
            trial = _build_trial_from_assignment(bits)
            trial_score = _serialized_state_score(trial)
            if trial_score < best_score:
                best_score = trial_score
                best_snapshot = trial
                # 遅延ゼロ＆リリーフゼロなら完全解 → 即終了
                if best_score[0] == 0 and best_score[3] == 0:
                    break
    else:
        # フォールバック: ビーム探索（山数が多い場合）
        best_snapshot = copy.deepcopy(results)
        best_score = _serialized_state_score(best_snapshot)
        beam: List[List[dict]] = [best_snapshot]
        seen_scores = {_state_key(best_snapshot): best_score}

        beam_width = 6
        max_rounds = 4
        for _ in range(max_rounds):
            candidate_snapshots: List[List[dict]] = []

            for state in beam:
                main_candidates = _prioritized_yamas(state, PROC_MAIN)
                relief_candidates = _prioritized_yamas(state, PROC_RELIEF)
                late_main_candidates = _prioritized_yamas(state, PROC_MAIN, late_only=True)

                for rel_yama in relief_candidates:
                    trial = copy.deepcopy(state)
                    rel_row = next((r for r in trial if int(r["山通番"]) == rel_yama), None)
                    if rel_row is None:
                        continue
                    _reset_row_after_lane_change(rel_row, PROC_MAIN)
                    _reschedule_rows(trial)
                    candidate_snapshots.append(trial)

                for main_yama in late_main_candidates:
                    trial = copy.deepcopy(state)
                    main_row = next((r for r in trial if int(r["山通番"]) == main_yama), None)
                    if main_row is None:
                        continue
                    _reset_row_after_lane_change(main_row, PROC_RELIEF)
                    _reschedule_rows(trial)
                    candidate_snapshots.append(trial)

                for rel_yama in relief_candidates:
                    for main_yama in main_candidates:
                        trial = copy.deepcopy(state)
                        rel_row = next((r for r in trial if int(r["山通番"]) == rel_yama), None)
                        main_row = next((r for r in trial if int(r["山通番"]) == main_yama), None)
                        if rel_row is None or main_row is None:
                            continue
                        _reset_row_after_lane_change(rel_row, PROC_MAIN)
                        _reset_row_after_lane_change(main_row, PROC_RELIEF)
                        _reschedule_rows(trial)
                        candidate_snapshots.append(trial)

            if not candidate_snapshots:
                break

            unique_next = {}
            for trial in candidate_snapshots:
                key = _state_key(trial)
                trial_score = _serialized_state_score(trial)
                prev_score = seen_scores.get(key)
                if prev_score is not None and prev_score <= trial_score:
                    continue
                seen_scores[key] = trial_score
                unique_next[key] = trial
                if trial_score < best_score:
                    best_score = trial_score
                    best_snapshot = trial

            if not unique_next:
                break

            beam = sorted(unique_next.values(), key=_serialized_state_score)[:beam_width]

    results = best_snapshot

    # 大規模日では、既存の2レーン探索に加えてEDF 3レーン候補を比較する。
    # 比較は後段のあふれ再判定・最終整列まで完了した結果で行い、
    # 途中の一時的な候補置換が最終出力を悪化させないようにする。
    # Issue #87: 開始下限を持たない山（前便なしの先頭便など）は EDF 経路で深夜起点に並べられるため、
    # 通常経路と同じ解禁床（_release_floor_secs）を適用する。
    edf_input = [
        {
            "yama_no": int(m["山通番"]),
            "work_secs": int(m["引取工数_秒"]),
            "deadline_secs": m.get("締め切り_秒"),
            "start_floor_secs": _release_floor_secs(m),
            "日野便番号セット": m.get("日野便番号セット") or set(),
        }
        for m in mountain_info
    ]
    edf_candidate = _edf_list_schedule(
        edf_input,
        prev_lane_floor,
        enabled_lanes=(PROC_MAIN, PROC_RELIEF, PROC_OVERFLOW),
    )

    def _assignment_evaluation(target_rows: List[dict]) -> Tuple[int, int, int, int]:
        late_count = 0
        late_seconds = 0
        finish_secs = 0
        used_lanes = set()
        for row in target_rows:
            lane = str(row.get("山工程", ""))
            used_lanes.add(lane)
            start = _time_to_seconds(row.get("実開始時間", ""))
            if start is None:
                continue
            end = _calc_work_end_with_breaks(start, int(mtn_work_map.get(int(row["山通番"]), 0)))
            finish_secs = max(finish_secs, int(end))
            deadline = mtn_deadline_map.get(int(row["山通番"]))
            deadline_eval = _deadline_for_eval(deadline, start) if deadline is not None else None
            if deadline_eval is not None and end > deadline_eval:
                late_count += 1
                late_seconds += int(end - deadline_eval)
        return late_count, late_seconds, finish_secs, len(used_lanes)

    def _final_score_rows(target_rows: List[dict]) -> Tuple[int, int, int, int]:
        """最終結果を採点する(小さいほど良い)。

        並び順の意図(Issue #166):
          1. late_count     … 締切超過ゼロが最優先(安全側・従来どおり先頭)
          2. overflow_count … あふれ工程=3人目。1山でも減れば必ず改善とみなす
          3. relief_count   … リリーフ工程の山数
          4. finish_secs    … 全体の終了時刻

        旧実装は (late_count, finish_secs, relief_overflow_count) で、
        終了時刻が人員より優先されていた。あふれ→リリーフ/メインへの救済は
        定義上ほぼ必ず全体の終了時刻を伸ばすため、救済が成功しても
        「悪化」と判定され EDF品質保護で丸ごと巻き戻っていた。
        またリリーフとあふれを1つのカウンタで合算していたため、
        あふれ→リリーフの移動が改善として評価されなかった。
        """
        late_count = 0
        overflow_count = 0
        relief_count = 0
        finish_secs = 0
        by_yama = {int(r["山通番"]): r for r in target_rows}
        for mountain in mountain_info:
            yama_no = int(mountain["山通番"])
            row = by_yama.get(yama_no)
            if row is None:
                continue
            lane = str(row.get("山工程", ""))
            if lane == PROC_OVERFLOW:
                overflow_count += 1
            elif lane != PROC_MAIN:
                relief_count += 1
            # 実際の終了時刻を優先して使う(再計算しない)。無ければフォールバックで再計算。
            end = row.get("_end_secs")
            if end is None:
                start = _time_to_seconds(row.get("実開始時間", ""))
                if start is None:
                    continue
                end = _calc_work_end_with_breaks(
                    start, int(mtn_work_map.get(yama_no, 0)),
                    break_times=_breaks_for_proc(row.get("山工程")),
                )
            finish_secs = max(finish_secs, int(end))
            deadline = mtn_deadline_map.get(yama_no)
            if deadline is not None:
                start_for_eval = row.get("_end_secs") and _time_to_seconds(row.get("実開始時間", ""))
                deadline_eval = _deadline_for_eval(deadline, start_for_eval)
                if deadline_eval is not None and int(end) > int(deadline_eval):
                    late_count += 1
        return late_count, overflow_count, relief_count, finish_secs

    def _edf_candidate_to_rows(candidate_rows: List[dict]) -> List[dict]:
        out_rows: List[dict] = []
        for edf_row in candidate_rows:
            yama_no = int(edf_row["yama_no"])
            out_rows.append({
                "山通番": yama_no,
                "山工程": edf_row["lane"],
                "実開始時間": _seconds_to_hhmm(int(edf_row["start_secs"])),
                "実終了時間": _seconds_to_hhmm(int(edf_row["end_secs"])),
                "照合追加180秒": bool(edf_row.get("inspection_delay")),
                "_end_secs": int(edf_row["end_secs"]),
            })
        return out_rows

    # ── あふれ判定: リリーフでも締切超過する山を「あふれ」工程に振り分け ──
    # あふれ山の開始時間 = 対象便の前便入車+10分（mtn_start_floor_map）
    def _can_relief_if_split(yama_no: int, target_rows: List[dict]) -> Tuple[bool, Optional[int]]:
        units = yama_split_units_map.get(int(yama_no), [])
        if len(units) <= 1:
            return False, None

        # 既存リリーフ（対象山を除く）の末尾完了時刻を基準に、分割単位を順次評価
        base_relief = [r for r in target_rows if r.get("山工程") == PROC_RELIEF and int(r["山通番"]) != int(yama_no)]
        base_relief.sort(
            key=lambda r: (
                mtn_deadline_map.get(int(r["山通番"])) is None,
                mtn_deadline_map.get(int(r["山通番"])) or float("inf"),
                int(r["山通番"]),
            )
        )
        # Issue #83: 分割救済の基準時刻も前回リリーフ終了時刻から開始する。
        cur_end = int(prev_lane_floor.get(PROC_RELIEF, 0) or 0)
        for br in base_relief:
            y = int(br["山通番"])
            w = int(mtn_work_map.get(y, 0))
            st = _time_to_seconds(br.get("実開始時間", ""))
            if st is None:
                continue
            cur_end = max(cur_end, _calc_work_end_with_breaks(int(st), w))

        units_sorted = sorted(
            units,
            key=lambda u: (
                u.get("deadline") is None,
                u.get("deadline") or float("inf"),
                u.get("start_floor") or 0,
            )
        )

        first_start = None
        for u in units_sorted:
            candidate = max(int(cur_end), int(u.get("start_floor") or 0))
            st = _adjust_start_for_breaks(candidate, int(u.get("work") or 0))
            en = _calc_work_end_with_breaks(st, int(u.get("work") or 0))
            ddl = u.get("deadline")
            ddl_for_eval = _deadline_for_eval(ddl, st)
            if ddl_for_eval is not None and en > int(ddl_for_eval):
                return False, None
            if first_start is None:
                first_start = st
            cur_end = en

        return True, first_start

    def _apply_split_rescue_start(row: dict, yama_no: int, split_first_start: Optional[int]) -> None:
        """分割救済で得た開始時刻を、実山の床より早くせずに書き込む。

        _can_relief_if_split は「分割して引けば間に合うか」の可否判定であり、
        実山は分割されず1回で引く。そのため実際の開始は、山全体の床
        （全ユニットの「前便入車+10分」の最大）以降でなければならない。
        """
        if split_first_start is None:
            return
        floor = int(mtn_floor_at_assign.get(int(yama_no)) or 0)
        work_dur = int(mtn_work_map.get(int(yama_no), 0))
        safe_start = int(_adjust_start_for_breaks(max(int(split_first_start), floor), work_dur))
        if safe_start != int(split_first_start):
            _logger.warning(
                "山%s: 分割救済の開始 %s は山の床 %s より早いため %s に補正しました"
                "（分割せず1回で引くため。山組みで分割されていない混載です）",
                int(yama_no), _seconds_to_hhmm(int(split_first_start)),
                _seconds_to_hhmm(floor), _seconds_to_hhmm(safe_start),
            )
        row["実開始時間"] = _seconds_to_hhmm(safe_start)

    def _can_relief_at_floor(yama_no: int, target_rows: List[dict]) -> bool:
        """床以降の締切順リリーフ再配置で全リリーフ山が成立するか確認する。"""
        trial_rows = copy.deepcopy(target_rows)
        target = next(
            (rr for rr in trial_rows if int(rr["山通番"]) == int(yama_no)),
            None,
        )
        if target is None:
            return False
        _reset_row_after_lane_change(target, PROC_RELIEF)
        relief_rows = [rr for rr in trial_rows if rr.get("山工程") == PROC_RELIEF]
        _schedule_proc_rows(
            relief_rows,
            PROC_RELIEF,
            prefer_deadline_order=True,
            lane_floor_secs=prev_relief_end,
        )
        for rr in relief_rows:
            yy = int(rr["山通番"])
            ddl = mtn_deadline_map.get(yy)
            st = _time_to_seconds(rr.get("実開始時間", ""))
            if ddl is None or st is None:
                continue
            en = _calc_work_end_with_breaks(st, int(mtn_work_map.get(yy, 0)))
            ddl_for_eval = _deadline_for_eval(ddl, st)
            if ddl_for_eval is not None and en > int(ddl_for_eval):
                return False
        return True

    overflow_yama_set = set()
    for r in results:
        if r.get("山工程") != PROC_RELIEF:
            continue
        yama_no = int(r["山通番"])
        ddl = mtn_deadline_map.get(yama_no)
        if ddl is None:
            continue
        st = _time_to_seconds(r.get("実開始時間", ""))
        if st is None:
            continue
        en = _calc_work_end_with_breaks(st, int(mtn_work_map.get(yama_no, 0)))
        ddl_for_eval = _deadline_for_eval(ddl, st)
        if ddl_for_eval is not None and en > int(ddl_for_eval):
            split_ok, split_first_start = _can_relief_if_split(yama_no, results)
            if split_ok:
                # 分割前提ならリリーフで完了可能なため、あふれ化せず救済する。
                _apply_split_rescue_start(r, yama_no, split_first_start)
                continue
            overflow_yama_set.add(yama_no)

    if overflow_yama_set:
        for r in results:
            yama_no = int(r["山通番"])
            if yama_no in overflow_yama_set:
                r["山工程"] = PROC_OVERFLOW
                # あふれ開始は「前便入車+10分」を優先（未算出時は既存start_floorへフォールバック）。
                # Issue #85: 1件目だけでなく、全あふれ山が同じ床を参照して開始下限を守るべき。
                # あふれレーンは 1 山目だけでなく、全山で同じ床を起点に再スケジュールする。
                # これにより、前回あふれ終了時刻が 2 山目以降にも正しく適用される。
                floor = mtn_prev_arrival_floor_map.get(yama_no) or (mtn_start_floor_map.get(yama_no) or 0)
                floor = max(int(floor), prev_overflow_end)
                work_dur = int(mtn_work_map.get(yama_no, 0))
                overflow_start = _adjust_start_for_breaks(floor, work_dur)
                r["実開始時間"] = _seconds_to_hhmm(overflow_start)
                r["_end_secs"] = int(_calc_work_end_with_breaks(overflow_start, work_dur))

        # あふれを抜いた後のリリーフ工程を再スケジュール
        remaining_relief = [r for r in results if r.get("山工程") == PROC_RELIEF]
        if remaining_relief:
            _schedule_proc_rows(remaining_relief, PROC_RELIEF, prefer_deadline_order=True)

    # 最終結果で照合180秒フラグを再計算し、必要な山は実開始時刻にも
    # 180秒待ちを反映して表示時刻とフラグの不整合を防ぐ。
    def _finalize_inspection_delay_flags(target_rows: List[dict]):
        # Issue #35: かつてここで行っていた仕上げ再パック（時刻順ソート＋idx再計算に
        # よる照合180秒の再付与と開始時刻の詰め直し）は、探索フェーズ
        # （_schedule_proc_rows・締切順）が確定したスケジュールを上書きし、探索時に
        # 存在しなかった締切超過を自ら作り出してメイン山を誤ってリリーフへ格下げ
        # させていた（逆行現象）。照合追加180秒フラグと実開始時間は探索フェーズで
        # 整合済みのため、ここでは何も行わない。
        # 検証: 全207テストで悪化ゼロ・改善2件（詳細はIssue #35参照）。
        return

    def _reapply_overflow_for_relief(target_rows: List[dict]):
        nonlocal overflow_started
        overflow_set = set()
        for rr in target_rows:
            if rr.get("山工程") != PROC_RELIEF:
                continue
            yy = int(rr["山通番"])
            ddl = mtn_deadline_map.get(yy)
            if ddl is None:
                continue
            st = _time_to_seconds(rr.get("実開始時間", ""))
            if st is None:
                continue
            en = _calc_work_end_with_breaks(st, int(mtn_work_map.get(yy, 0)))
            ddl_for_eval = _deadline_for_eval(ddl, st)
            if ddl_for_eval is not None and en > int(ddl_for_eval):
                split_ok, split_first_start = _can_relief_if_split(yy, target_rows)
                if split_ok:
                    _apply_split_rescue_start(rr, yy, split_first_start)
                    continue
                overflow_set.add(yy)

        if not overflow_set:
            return

        for rr in target_rows:
            yy = int(rr["山通番"])
            if yy in overflow_set:
                rr["山工程"] = PROC_OVERFLOW
                # あふれ山が複数ある場合も、各山で最終の overflow 床を上限として再スケジュールする。
                floor = mtn_prev_arrival_floor_map.get(yy) or (mtn_start_floor_map.get(yy) or 0)
                floor = max(int(floor), prev_overflow_end)
                work_dur = int(mtn_work_map.get(yy, 0))
                overflow_start = _adjust_start_for_breaks(floor, work_dur)
                rr["実開始時間"] = _seconds_to_hhmm(overflow_start)
                rr["_end_secs"] = int(_calc_work_end_with_breaks(overflow_start, work_dur))

        remaining_relief = [rr for rr in target_rows if rr.get("山工程") == PROC_RELIEF]
        if remaining_relief:
            _schedule_proc_rows(remaining_relief, PROC_RELIEF, prefer_deadline_order=True)

    def _has_deadline_violation(target_rows: List[dict]) -> bool:
        for rr in target_rows:
            yy = int(rr["山通番"])
            ddl = mtn_deadline_map.get(yy)
            if ddl is None:
                continue
            st = _time_to_seconds(rr.get("実開始時間", ""))
            if st is None:
                continue
            en = _calc_work_end_with_breaks(st, int(mtn_work_map.get(yy, 0)))
            ddl_for_eval = _deadline_for_eval(ddl, st)
            if ddl_for_eval is not None and en > int(ddl_for_eval):
                return True
        return False

    def _deadline_violation_set(target_rows: List[dict]) -> set:
        violations = set()
        for rr in target_rows:
            yy = int(rr["山通番"])
            ddl = mtn_deadline_map.get(yy)
            st = _time_to_seconds(rr.get("実開始時間", ""))
            if ddl is None or st is None:
                continue
            en = _calc_work_end_with_breaks(
                st,
                int(mtn_work_map.get(yy, 0)),
                break_times=_breaks_for_proc(rr.get("山工程")),
            )
            ddl_for_eval = _deadline_for_eval(ddl, st)
            if ddl_for_eval is not None and en > int(ddl_for_eval):
                violations.add(yy)
        return violations

    def _try_repromote_overflow_to_relief(target_rows: List[dict]) -> bool:
        """あふれ山を締切順にリリーフへ戻し、全山の締切を再検証する。"""
        candidates = sorted(
            (
                int(rr["山通番"]),
                mtn_deadline_map.get(int(rr["山通番"])),
            )
            for rr in target_rows
            if rr.get("山工程") == PROC_OVERFLOW
            and mtn_deadline_map.get(int(rr["山通番"])) is not None
        )
        for yama_no, _ in candidates:
            trial_rows = copy.deepcopy(target_rows)
            existing_violations = _deadline_violation_set(target_rows)
            target = next(
                (rr for rr in trial_rows if int(rr["山通番"]) == yama_no),
                None,
            )
            if target is None:
                continue
            _reset_row_after_lane_change(target, PROC_RELIEF)
            relief_rows = [
                rr for rr in trial_rows
                if rr.get("山工程") == PROC_RELIEF and int(rr["山通番"]) != yama_no
            ]
            relief_end = int(prev_relief_end)
            for rr in sorted(
                relief_rows,
                key=lambda row: (
                    _time_to_seconds(row.get("実開始時間", "99:99")) is None,
                    _time_to_seconds(row.get("実開始時間", "99:99")) or float("inf"),
                    int(row["山通番"]),
                ),
            ):
                start = _time_to_seconds(rr.get("実開始時間", ""))
                if start is None:
                    continue
                relief_end = max(
                    relief_end,
                    int(_calc_work_end_with_breaks(start, int(mtn_work_map.get(int(rr["山通番"]), 0)))),
                )
            floor = max(
                int(mtn_prev_arrival_floor_map.get(yama_no) or 0),
                int(mtn_start_floor_map.get(yama_no) or 0),
            )
            new_start = _adjust_start_for_breaks(max(relief_end, floor), int(mtn_work_map.get(yama_no, 0)))
            target["実開始時間"] = _seconds_to_hhmm(new_start)
            new_end = int(_calc_work_end_with_breaks(new_start, int(mtn_work_map.get(yama_no, 0))))
            target["_end_secs"] = new_end

            # Issue #166 followup: 移動対象自身の締切超過が解消されない場合は
            # あふれ→リリーフの表示上の付け替えに過ぎず、3人目投入の要否という
            # 実務上の意味を損なうため採用しない。
            candidate_deadline_eval = _deadline_for_eval(mtn_deadline_map.get(yama_no), new_start)
            if candidate_deadline_eval is not None and new_end > int(candidate_deadline_eval):
                continue

            new_violations = _deadline_violation_set(trial_rows) - existing_violations
            if new_violations:
                continue
            target_rows[:] = trial_rows
            return True
        return False

    def _fits_idle_gap_on_main(
        yama_no: int,
        gap_start: int,
        gap_end: int,
        diag=None,
    ) -> Optional[Tuple[int, int]]:
        work_dur = int(mtn_work_map.get(yama_no, 0))
        shift_floor = _shift_start_secs(_shift_index_for_secs(int(gap_start)))
        break_floor = int(gap_start)
        for bs, be in BREAK_TIMES:
            if int(gap_start) < int(bs) < int(gap_end):
                _, resume_offset, _ = _break_policy(int(bs), int(be))
                break_floor = max(int(break_floor), int(be) + int(resume_offset))
        # 仕様①: max(休憩明け, 前段完了, シフト開始下限) から最速開始を試行。
        candidate_start = max(int(gap_start), int(shift_floor), int(break_floor))
        earliest_start = _adjust_start_for_breaks(candidate_start, work_dur)
        earliest_end = _calc_work_end_with_breaks(earliest_start, work_dur)
        if earliest_end <= int(gap_end):
            return int(earliest_start), int(earliest_end)
        if isinstance(diag, list):
            diag.append((yama_no, PROC_MAIN, "床・休憩調整後の開始", False,
                         f"工数={work_dur},開始={_seconds_to_hhmm(earliest_start)},終了={_seconds_to_hhmm(earliest_end)},窓終端={_seconds_to_hhmm(gap_end)}"))
        return None

    def _try_front_pack_to_main_idle_gap(target_rows: List[dict], diag=None) -> bool:
        """空き窓へ前詰めする。

        2026-08-25 作業者証言: 日野は置場2レーンのため交錯させず、近い便から
        完了させたい。#57 の交錯禁止を、先行日野便の全レーン完了と挿入後の
        便順序非減少という2条件で判定する。
        """

        def _hino_front_pack_allowed(yama_no: int, new_start: int) -> bool:
            candidate_bins = mtn_hino_bins_map.get(yama_no, set())
            if not candidate_bins:
                return True
            candidate_bin = min(int(value) for value in candidate_bins)
            hino_rows = [
                rr for rr in target_rows
                if mtn_hino_bins_map.get(int(rr["山通番"]), set())
                and int(rr["山通番"]) != yama_no
            ]
            prior_rows = [
                rr for rr in hino_rows
                if min(int(value) for value in mtn_hino_bins_map[int(rr["山通番"])]) < candidate_bin
            ]
            for rr in prior_rows:
                end = rr.get("_end_secs")
                if end is None:
                    start = _time_to_seconds(rr.get("実開始時間", ""))
                    if start is None:
                        return False
                    end = _calc_work_end_with_breaks(start, int(mtn_work_map.get(int(rr["山通番"]), 0)))
                if int(end) > int(new_start):
                    if isinstance(diag, list):
                        diag.append((yama_no, str(rr.get("山工程", "")), "日野条件(i)", False,
                                     f"先行山{int(rr['山通番'])}終了={_seconds_to_hhmm(int(end))}"))
                    return False

            main_hino_rows = [
                rr for rr in hino_rows if rr.get("山工程") == PROC_MAIN
            ]
            main_hino_rows.append({
                "山通番": yama_no,
                "山工程": PROC_MAIN,
                "実開始時間": _seconds_to_hhmm(new_start),
            })
            main_hino_rows.sort(key=lambda rr: (
                _time_to_seconds(rr.get("実開始時間", "99:99")) is None,
                _time_to_seconds(rr.get("実開始時間", "99:99")) or float("inf"),
                int(rr["山通番"]),
            ))
            bins = [
                min(int(value) for value in mtn_hino_bins_map[int(rr["山通番"])] )
                for rr in main_hino_rows
                if int(rr["山通番"]) in mtn_hino_bins_map
            ]
            if bins != sorted(bins):
                if isinstance(diag, list):
                    diag.append((yama_no, PROC_MAIN, "日野条件(ii)", False, f"便順={bins}"))
                return False
            if isinstance(diag, list):
                diag.append((yama_no, PROC_MAIN, "日野条件(i)/(ii)", True, f"便順={bins}"))
            return True
        main_rows = [rr for rr in target_rows if rr.get("山工程") == PROC_MAIN]
        main_points = []
        for rr in main_rows:
            st = _time_to_seconds(str(rr.get("実開始時間", "")))
            if st is None:
                continue
            yy = int(rr["山通番"])
            en = _calc_work_end_with_breaks(st, int(mtn_work_map.get(yy, 0)))
            main_points.append((yy, int(st), int(en)))
        if len(main_points) < 2:
            return False

        main_points.sort(key=lambda x: (x[1], x[0]))
        # gaps: (gap_start, gap_end, prev_yama_no, next_yama_no)
        gaps: List[Tuple[int, int, int, int]] = []
        for i in range(len(main_points) - 1):
            prev_end = int(main_points[i][2])
            next_start = int(main_points[i + 1][1])
            if next_start > prev_end:
                gaps.append((prev_end, next_start, main_points[i][0], main_points[i + 1][0]))
        if not gaps:
            return False

        if isinstance(diag, list):
            diag.append((None, PROC_MAIN, "窓列挙(窓一覧)", True, str([
                (_seconds_to_hhmm(start), _seconds_to_hhmm(end), prev, nxt)
                for start, end, prev, nxt in gaps
            ])))

        candidates = []
        for rr in target_rows:
            proc_label = str(rr.get("山工程", ""))
            if proc_label not in (PROC_RELIEF, PROC_OVERFLOW):
                continue
            yy = int(rr["山通番"])
            ddl = mtn_deadline_map.get(yy)
            if ddl is None:
                if isinstance(diag, list):
                    diag.append((yy, proc_label, "締切フィルタ", False, "締切なし"))
                continue
            candidates.append((yy, int(ddl)))

        # 締切の厳しい山から順に、空き窓限定の最速前詰めを試す。
        for yy, _ in sorted(candidates, key=lambda x: (x[1], x[0])):
            if isinstance(diag, list):
                diag.append((yy, str(next(rr.get("山工程", "" ) for rr in target_rows if int(rr["山通番"]) == yy)),
                             "締切フィルタ", True, f"締切={_seconds_to_hhmm(_)}"))
            for gap_start, gap_end, gap_prev_yama, gap_next_yama in gaps:
                fit = _fits_idle_gap_on_main(yy, gap_start, gap_end, diag=diag)
                if fit is None:
                    if isinstance(diag, list):
                        diag.append((yy, PROC_MAIN, "窓内判定", False,
                                     f"窓={_seconds_to_hhmm(gap_start)}-{_seconds_to_hhmm(gap_end)}"))
                    continue
                new_start, new_end = fit
                if isinstance(diag, list):
                    diag.append((yy, PROC_MAIN, "床・休憩調整後の開始", True,
                                 f"開始={_seconds_to_hhmm(new_start)},終了={_seconds_to_hhmm(new_end)}"))
                    diag.append((yy, PROC_MAIN, "窓内判定", True,
                                 f"窓={_seconds_to_hhmm(gap_start)}-{_seconds_to_hhmm(gap_end)}"))
                # Issue #101: 日野便は先行便完了かつ便順序維持の場合だけ許可
                if mtn_hino_bins_map.get(yy, set()) and not _hino_front_pack_allowed(yy, new_start):
                    continue

                trial_rows = copy.deepcopy(target_rows)
                existing_violations = _deadline_violation_set(target_rows)
                changed = False
                for tr in trial_rows:
                    if int(tr["山通番"]) != int(yy):
                        continue
                    tr["山工程"] = PROC_MAIN
                    tr["実開始時間"] = _seconds_to_hhmm(new_start)
                    tr["前倒し"] = False
                    tr["照合追加180秒"] = False
                    tr["_is_anchored"] = True
                    tr["_end_secs"] = int(new_end)
                    changed = True
                if not changed:
                    continue

                # 既存メインの時刻は固定し、リリーフのみ再スケジュールして全体締切を再検証。
                rem_relief = [tr for tr in trial_rows if tr.get("山工程") == PROC_RELIEF]
                if rem_relief:
                    _schedule_proc_rows(rem_relief, PROC_RELIEF, prefer_deadline_order=True)

                # 最終表示時刻に近い状態（照合180秒反映後）で全山締切を再検証する。
                prev_floor = int(mtn_start_floor_map.get(yy) or 0)
                mtn_start_floor_map[yy] = int(new_start) if prev_floor <= 0 else min(prev_floor, int(new_start))
                _finalize_inspection_delay_flags(trial_rows)

                if _deadline_violation_set(trial_rows) - existing_violations:
                    if isinstance(diag, list):
                        diag.append((yy, PROC_MAIN, "締切差分", False,
                                     f"追加違反={_deadline_violation_set(trial_rows) - existing_violations}"))
                    mtn_start_floor_map[yy] = prev_floor
                    continue

                target_rows[:] = trial_rows
                if isinstance(diag, list):
                    diag.append((yy, PROC_MAIN, "採用", True,
                                 f"開始={_seconds_to_hhmm(new_start)}"))
                return True

        return False

    def _enforce_main_deadline_strict(target_rows: List[dict]) -> bool:
        late_main = []
        for rr in target_rows:
            if rr.get("山工程") != PROC_MAIN:
                continue
            yy = int(rr["山通番"])
            ddl = mtn_deadline_map.get(yy)
            if ddl is None:
                continue
            st = _time_to_seconds(rr.get("実開始時間", ""))
            if st is None:
                continue
            en = _calc_work_end_with_breaks(st, int(mtn_work_map.get(yy, 0)))
            ddl_for_eval = _deadline_for_eval(ddl, st)
            if ddl_for_eval is not None and en > int(ddl_for_eval):
                late_main.append(yy)

        if not late_main:
            return False

        late_set = set(late_main)
        for rr in target_rows:
            yy = int(rr["山通番"])
            if yy in late_set and rr.get("山工程") == PROC_MAIN:
                rr["山工程"] = PROC_RELIEF
                rr["実開始時間"] = ""
                rr["前倒し"] = False
                rr["照合追加180秒"] = False
                rr["_is_anchored"] = False

        _schedule_proc_rows([rr for rr in target_rows if rr.get("山工程") == PROC_MAIN], PROC_MAIN)
        _schedule_proc_rows(
            [rr for rr in target_rows if rr.get("山工程") == PROC_RELIEF],
            PROC_RELIEF,
            prefer_deadline_order=True,
        )
        return True

    def _fits_idle_gap_on_relief(
        yama_no: int,
        gap_start: int,
        gap_end: int,
        diag=None,
    ) -> Optional[Tuple[int, int]]:
        """あふれ山をリリーフ工程の空き窓へ収められるか判定する（Issue #110 副次課題）。

        メイン版 _fits_idle_gap_on_main との差分は2点。
        入車時間由来の開始下限（床）を尊重すること、診断レーン名を PROC_RELIEF と
        すること。Issue #93 の挙動を複製しないため、床は読むだけで書き換えない。
        """
        work_dur = int(mtn_work_map.get(yama_no, 0))
        if work_dur <= 0:
            return None
        arrival_floor = max(
            int(mtn_prev_arrival_floor_map.get(yama_no) or 0),
            int(mtn_start_floor_map.get(yama_no) or 0),
        )
        # Issue #119: リリーフは仕分け猶予(10分)中も引取を開始できるため、
        # 短休憩を純休憩10分として評価する(食事休憩・朝一バッファは不変)。
        relief_breaks = _breaks_for_proc(PROC_RELIEF)
        shift_floor = _shift_start_secs(_shift_index_for_secs(int(gap_start)))
        break_floor = int(gap_start)
        for bs, be in relief_breaks:
            if int(gap_start) < int(bs) < int(gap_end):
                _, resume_offset, _ = _break_policy(int(bs), int(be))
                break_floor = max(int(break_floor), int(be) + int(resume_offset))
        candidate_start = max(
            int(gap_start),
            int(shift_floor),
            int(break_floor),
            int(arrival_floor),
        )
        earliest_start = _adjust_start_for_breaks(
            candidate_start, work_dur, break_times=relief_breaks
        )
        earliest_end = _calc_work_end_with_breaks(
            earliest_start, work_dur, break_times=relief_breaks
        )
        if earliest_end <= int(gap_end):
            return int(earliest_start), int(earliest_end)
        if isinstance(diag, list):
            diag.append((yama_no, PROC_RELIEF, "床・休憩調整後の開始", False,
                         f"工数={work_dur},床={_seconds_to_hhmm(arrival_floor)},開始={_seconds_to_hhmm(earliest_start)},終了={_seconds_to_hhmm(earliest_end)},窓終端={_seconds_to_hhmm(gap_end)}"))
        return None

    def _try_front_pack_to_relief_idle_gap(target_rows: List[dict], diag=None) -> bool:
        """あふれ山をリリーフ工程の空き窓へ前詰めする（Issue #110 副次課題）。

        メイン版 _try_front_pack_to_main_idle_gap と同型だが次の5点が異なる。
        1. 窓の母集団はリリーフ工程の山。移動候補はあふれ工程の山のみ
           （リリーフ内の並べ替えは締切退行の危険があるため対象外）。
        2. 入車時間由来の開始下限を尊重し、mtn_start_floor_map を書き換えない
           （Issue #93 の挙動を複製しない）。
        3. 日野便もリリーフ救済の対象とする（Issue #117）。
            リリーフ工程は「あふれを減らすこと」が最優先という現場方針のため、
            Issue #57 の別便交錯禁止はここでは適用しない。
            1工程（PROC_MAIN）では従来どおり厳格に維持する。
        4. リリーフ工程を再スケジュールしない。_schedule_proc_rows は PROC_MAIN の
           アンカーだけを尊重するため、リリーフに適用すると空き窓へ置いた
           開始時刻が上書きされて消える。
        5. リリーフは深夜帯に伸びるため、HH:MM の素の秒では24時をまたぐ列を
           正しく並べられない。日跨ぎを検知した場合は窓を誤認しないよう前詰めしない。
        """
        relief_rows = [rr for rr in target_rows if rr.get("山工程") == PROC_RELIEF]
        relief_points = []
        for rr in relief_rows:
            st = _time_to_seconds(str(rr.get("実開始時間", "")))
            if st is None:
                continue
            yy = int(rr["山通番"])
            en = _calc_work_end_with_breaks(st, int(mtn_work_map.get(yy, 0)))
            relief_points.append((yy, int(st), int(en)))
        if len(relief_points) < 2:
            return False

        relief_points.sort(key=lambda x: (x[1], x[0]))

        if any(int(en) > 86400 for _, _, en in relief_points):
            if isinstance(diag, list):
                diag.append((None, PROC_RELIEF, "日跨ぎ検知", False, "終了が24時超"))
            return False
        has_late = any(int(st) >= 20 * 3600 for _, st, _ in relief_points)
        has_early = any(int(st) < 6 * 3600 for _, st, _ in relief_points)
        if has_late and has_early:
            if isinstance(diag, list):
                diag.append((None, PROC_RELIEF, "日跨ぎ検知", False, "深夜と早朝が混在"))
            return False

        gaps: List[Tuple[int, int, int, int]] = []
        for i in range(len(relief_points) - 1):
            prev_end = int(relief_points[i][2])
            next_start = int(relief_points[i + 1][1])
            if next_start > prev_end:
                gaps.append((prev_end, next_start, relief_points[i][0], relief_points[i + 1][0]))
        if not gaps:
            return False

        if isinstance(diag, list):
            diag.append((None, PROC_RELIEF, "窓列挙(窓一覧)", True, str([
                (_seconds_to_hhmm(start), _seconds_to_hhmm(end), prev, nxt)
                for start, end, prev, nxt in gaps
            ])))

        candidates = []
        for rr in target_rows:
            if str(rr.get("山工程", "")) != PROC_OVERFLOW:
                continue
            yy = int(rr["山通番"])
            ddl = mtn_deadline_map.get(yy)
            if ddl is None:
                if isinstance(diag, list):
                    diag.append((yy, PROC_OVERFLOW, "締切フィルタ", False, "締切なし"))
                continue
            candidates.append((yy, int(ddl)))
        if not candidates:
            return False

        for yy, ddl in sorted(candidates, key=lambda x: (x[1], x[0])):
            if isinstance(diag, list):
                diag.append((yy, PROC_OVERFLOW, "締切フィルタ", True,
                             f"締切={_seconds_to_hhmm(ddl)}"))
            for gap_start, gap_end, gap_prev_yama, gap_next_yama in gaps:
                fit = _fits_idle_gap_on_relief(yy, gap_start, gap_end, diag=diag)
                if fit is None:
                    if isinstance(diag, list):
                        diag.append((yy, PROC_RELIEF, "窓内判定", False,
                                     f"窓={_seconds_to_hhmm(gap_start)}-{_seconds_to_hhmm(gap_end)}"))
                    continue
                new_start, new_end = fit
                if isinstance(diag, list):
                    diag.append((yy, PROC_RELIEF, "窓内判定", True,
                                 f"窓={_seconds_to_hhmm(gap_start)}-{_seconds_to_hhmm(gap_end)}"))

                trial_rows = copy.deepcopy(target_rows)
                existing_violations = _deadline_violation_set(target_rows)
                changed = False
                for tr in trial_rows:
                    if int(tr["山通番"]) != int(yy):
                        continue
                    tr["山工程"] = PROC_RELIEF
                    tr["実開始時間"] = _seconds_to_hhmm(new_start)
                    tr["前倒し"] = False
                    tr["照合追加180秒"] = False
                    tr["_is_anchored"] = True
                    tr["_end_secs"] = int(new_end)
                    changed = True
                if not changed:
                    continue

                _finalize_inspection_delay_flags(trial_rows)
                new_violations = _deadline_violation_set(trial_rows) - existing_violations
                if new_violations:
                    if isinstance(diag, list):
                        diag.append((yy, PROC_RELIEF, "締切差分", False,
                                     f"追加違反={new_violations}"))
                    continue

                target_rows[:] = trial_rows
                if isinstance(diag, list):
                    diag.append((yy, PROC_RELIEF, "採用", True,
                                 f"開始={_seconds_to_hhmm(new_start)},窓=山{gap_prev_yama}の後"))
                return True

        return False



    def _post_serialize_front_pack(target_rows: List[dict]):
        """直列化後の最終空き窓へ前詰めする（#97/#101）。

        2026-08-25 作業者証言: 日野は置場2レーンのため交錯させず、近い便から
        完了させたい。直列化後の実時刻を基準に、床と便順序を守れる候補だけを
        最大10周再評価する。1回の呼び出しで1山だけ移動するため、複数山を
        順次処理する余地を確保する。
        """
        for _ in range(10):
            snapshot = copy.deepcopy(target_rows)
            before_violations = _deadline_violation_set(target_rows)
            before = tuple(
                (int(rr["山通番"]), str(rr.get("山工程")), str(rr.get("実開始時間", "")))
                for rr in sorted(target_rows, key=lambda row: int(row["山通番"]))
            )
            moved = _try_front_pack_to_main_idle_gap(target_rows, diag=front_pack_diag)
            if not moved:
                # Issue #110 副次課題: メインの空き窓で救えないあふれ山を
                # リリーフ工程の空き窓へ前詰めする。
                moved = _try_front_pack_to_relief_idle_gap(target_rows, diag=front_pack_diag)
            if not moved:
                break
            _serialize_lanes_final(target_rows)
            after_violations = _deadline_violation_set(target_rows)
            if after_violations - before_violations:
                target_rows[:] = snapshot
                break
            after = tuple(
                (int(rr["山通番"]), str(rr.get("山工程")), str(rr.get("実開始時間", "")))
                for rr in sorted(target_rows, key=lambda row: int(row["山通番"]))
            )
            if before == after:
                break
    def _demote_main_deadline_violations(
        target_rows: List[dict],
        max_rounds: int = 5,
    ) -> List[int]:
        """【最終ガード】メイン工程に締切超過を残さない（2026-09-19 Kawasaki氏要件）。

        判定は _serialize_lanes_final が書き込む「締切超過」列を直接参照する。
        画面・出力に出る列と完全に同一基準のため、表示上メインに超過が残らない。

        背景: _enforce_main_deadline_strict は探索フェーズ内でのみ動作し、
        その後段（_serialize_lanes_final の後ろ倒し / EDF候補の採用 /
        _post_serialize_front_pack のメイン昇格）で生じたメイン超過は
        格下げされずに出力されていた。

        メイン側の時刻は動かさない（超過ゼロで確定している配置を壊さないため）。
        落とした山はリリーフへ、リリーフでも間に合わなければ
        _reapply_overflow_for_relief により あふれ へ回る。
        """
        demoted_all: List[int] = []
        for _ in range(int(max_rounds)):
            late_main = sorted({
                int(rr["山通番"])
                for rr in target_rows
                if str(rr.get("山工程", "")) == PROC_MAIN and bool(rr.get("締切超過"))
            })
            if not late_main:
                break

            late_set = set(late_main)
            for rr in target_rows:
                if int(rr["山通番"]) in late_set and str(rr.get("山工程", "")) == PROC_MAIN:
                    _reset_row_after_lane_change(rr, PROC_RELIEF)
                    rr.pop("_end_secs", None)
                    rr["締切超過"] = False

            _schedule_proc_rows(
                [rr for rr in target_rows if rr.get("山工程") == PROC_RELIEF],
                PROC_RELIEF,
                prefer_deadline_order=True,
            )
            _reapply_overflow_for_relief(target_rows)

            # 2026-09-19 追記: 格下げの再配置(prefer_deadline_order)で既存のリリーフ山が
            # 後ろへ追いやられ、新たにあふれ化することがある。本ガードはパイプラインの
            # 最後に位置するため、既存の救済策(①あふれ→リリーフ復帰 / ②空き窓前詰め)を
            # 呼び直さないと、新規あふれだけが救済されずに確定してしまう。
            # (実例: 山2が締切まで2時間超の余裕を残したまま不要にあふれ化した)
            while _try_repromote_overflow_to_relief(target_rows):
                pass
            _post_serialize_front_pack(target_rows)

            _serialize_lanes_final(target_rows)

            demoted_all.extend(late_main)
            _logger.warning(
                "最終ガード: メイン工程の締切超過山をリリーフへ格下げしました yamas=%s",
                late_main,
            )

        still_late = sorted(
            int(rr["山通番"])
            for rr in target_rows
            if str(rr.get("山工程", "")) == PROC_MAIN and bool(rr.get("締切超過"))
        )
        if still_late:
            _logger.error(
                "最終ガード: %d周でもメイン工程の締切超過が解消しませんでした yamas=%s",
                int(max_rounds), still_late,
            )
        return demoted_all

    for _ in range(3):
        _finalize_inspection_delay_flags(results)
        if not _enforce_main_deadline_strict(results):
            break
        _reapply_overflow_for_relief(results)

    _finalize_inspection_delay_flags(results)
    _serialize_lanes_final(results)

    selected_rows = list(results)
    edf_result_clean = None
    edf_was_adopted = False
    
    if n_yamas > EDF_COMPARE_MIN_YAMAS:
        existing_evaluation = _final_score_rows(results)
        edf_result = _edf_candidate_to_rows(edf_candidate["rows"])
        edf_evaluation = _final_score_rows(edf_result)
        if edf_evaluation < existing_evaluation:
            selected_rows = list(edf_result)
            edf_result_clean = copy.deepcopy(edf_result)  # EDF 検査用に保存
            edf_was_adopted = True
        _logger.info("EDF比較: existing=%s edf=%s n=%d", existing_evaluation, edf_evaluation, n_yamas)

    # Issue #101/#166: 常に cleanup 処理を実施する。
    # 全探索(n<=14)はメイン/リリーフの2値配分のみを最適化しており、
    # あふれ判定は探索後の別ステップのため、山数に関わらず再降格を試す。
    while _try_repromote_overflow_to_relief(selected_rows):
        pass
    _serialize_lanes_final(selected_rows)

    _post_serialize_front_pack(selected_rows)
    
    # EDF採用時のみ: cleanup 後がEDF original より悪ければ復帰
    if edf_was_adopted and edf_result_clean is not None:
        cleaned_score = _final_score_rows(selected_rows)
        edf_baseline_score = _final_score_rows(edf_result_clean)
        if cleaned_score > edf_baseline_score:
            selected_rows[:] = edf_result_clean
            _serialize_lanes_final(selected_rows)
            _logger.info("EDF品質保護: cleanup後(%s) > EDF基準(%s) → 復帰", cleaned_score, edf_baseline_score)
            _logger.info("EDF品質保護: 復帰後の再検証スコア=%s", _final_score_rows(selected_rows))
    # 【最終ガード】メイン工程に締切超過を残さない（2026-09-19 Kawasaki氏要件）。
    # EDF採用・cleanup・前詰め昇格の"すべての後"に置くことが必須。
    _demote_main_deadline_violations(selected_rows)

    for r in selected_rows:
        r.pop("_is_anchored", None)
    lane_end_times = {PROC_MAIN: 0, PROC_RELIEF: 0, PROC_OVERFLOW: 0}
    for r in selected_rows:
        lab = str(r.get("山工程", ""))
        end_secs = r.get("_end_secs")
        if lab in lane_end_times and end_secs is not None:
            lane_end_times[lab] = max(int(lane_end_times[lab]), int(end_secs))

    out_df = pd.DataFrame(selected_rows).sort_values("山通番").reset_index(drop=True)
    if not include_internal_times:
        internal_columns = [col for col in ("_start_secs", "_end_secs") if col in out_df.columns]
        out_df = out_df.drop(columns=internal_columns)

    if return_lane_end_times:
        return out_df, lane_end_times
    return out_df


def assign_processes_by_arrival_time(
    proc_details: pd.DataFrame,
    master_df: pd.DataFrame,
    previous_lane_end_times: Optional[Dict[str, int]] = None,
    return_lane_end_times: bool = False,
    front_pack_diag=None,
    include_internal_times: bool = False,
) -> pd.DataFrame:
    """公開エントリ。救済用に指定した場合だけ確定済みの内部開始・終了秒を残す。"""
    out_df, lane_end_times = _legacy_assign_processes_by_arrival_time(
        proc_details,
        master_df,
        previous_lane_end_times=previous_lane_end_times,
        return_lane_end_times=True,
        front_pack_diag=front_pack_diag,
        include_internal_times=include_internal_times,
    )

    if return_lane_end_times:
        return out_df, lane_end_times
    return out_df


def compute_proc_summary(proc_details: pd.DataFrame, mountain_proc_map: dict) -> pd.DataFrame:
    """山別の工程サマリ（メイン/リリーフ/あふれ）"""
    if proc_details is None or proc_details.empty:
        return pd.DataFrame(columns=["山通番", "メイン工程", "リリーフ工程", "あふれ工程", "合計"])
    out_rows = []
    # 仮想山(-1)は表示用のため、工程サマリ台数の集計対象から除外する。
    yama_nos = [int(y) for y in proc_details["山通番"].unique()]
    for yama in sorted(y for y in yama_nos if not is_virtual_yama(y)):
        lab = str(mountain_proc_map.get(int(yama), PROC_MAIN))
        row = {"山通番": int(yama), "メイン工程": 0, "リリーフ工程": 0, "あふれ工程": 0}
        if lab == PROC_MAIN:
            row["メイン工程"] = 1
        elif lab == PROC_OVERFLOW:
            row["あふれ工程"] = 1
        else:
            row["リリーフ工程"] = 1
        row["合計"] = 1
        out_rows.append(row)
    out = pd.DataFrame(out_rows)
    return out[["山通番", "メイン工程", "リリーフ工程", "あふれ工程", "合計"]].sort_values("山通番").reset_index(drop=True)

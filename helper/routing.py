"""跟随 CPA 路由编排的优先级分层、轮询、平滑加权轮询与优先填满调度器。"""

from __future__ import annotations

import threading
from typing import Any, Callable

_routing_lock = threading.Lock()
_flat_cursor = 0
_tier_cursors: dict[int, int] = {}
_weighted_currents: dict[int, dict[str, int]] = {}


def reset_routing_state() -> None:
    """重置进程内路由游标与加权状态，供单元测试隔离使用。"""
    global _flat_cursor
    with _routing_lock:
        _flat_cursor = 0
        _tier_cursors.clear()
        _weighted_currents.clear()


def _order_weighted_tier(
    tier: list[dict[str, Any]],
    priority: int,
    key_fn: Callable[[dict[str, Any]], str],
    cooling_fn: Callable[[str], bool],
) -> list[dict[str, Any]]:
    """对同优先级非冷却账号执行平滑加权轮询（SWRR），冷却账号追加在末尾。"""
    active: list[tuple[str, int, dict[str, Any]]] = []
    cooling: list[dict[str, Any]] = []
    for item in tier:
        key = key_fn(item)
        if cooling_fn(key):
            cooling.append(item)
        else:
            weight = max(1, int(item.get("weight") or 1))
            active.append((key, weight, item))
    if not active:
        return list(tier)

    state = _weighted_currents.setdefault(priority, {})
    active_keys = {key for key, _, _ in active}
    for stale in [k for k in state if k not in active_keys]:
        del state[stale]

    total_weight = sum(weight for _, weight, _ in active)
    for key, weight, _ in active:
        state[key] = state.get(key, 0) + weight

    winner_idx = max(range(len(active)), key=lambda idx: state[active[idx][0]])
    winner_key = active[winner_idx][0]
    state[winner_key] -= total_weight

    # 获胜者排第一，其余按当前权重降序排列，保证故障转移时仍尽量偏向高权重账号。
    ranked_rest = sorted(
        (idx for idx in range(len(active)) if idx != winner_idx),
        key=lambda idx: state[active[idx][0]],
        reverse=True,
    )
    return [active[winner_idx][2]] + [active[idx][2] for idx in ranked_rest] + cooling


def order_credentials(
    credentials: list[dict[str, Any]],
    offset: int,
    key_fn: Callable[[dict[str, Any]], str],
    cooling_fn: Callable[[str], bool],
    follow_cpa_routing: bool = False,
    strategy: str = "round-robin",
) -> list[dict[str, Any]]:
    """根据路由开关与策略返回本次请求的候选凭证尝试顺序。"""
    global _flat_cursor
    if not credentials:
        return []
    with _routing_lock:
        if not follow_cpa_routing:
            start = (_flat_cursor + offset) % len(credentials)
            _flat_cursor = (_flat_cursor + 1) % len(credentials)
            return credentials[start:] + credentials[:start]

        tiers: dict[int, list[dict[str, Any]]] = {}
        for item in credentials:
            priority = int(item.get("priority") or 0)
            tiers.setdefault(priority, []).append(item)

        normalized = str(strategy or "round-robin").strip().lower()
        ordered: list[dict[str, Any]] = []
        for priority in sorted(tiers.keys(), reverse=True):
            tier = tiers[priority]
            if normalized == "fill-first":
                ordered.extend(tier)
            elif normalized == "weighted-round-robin":
                ordered.extend(_order_weighted_tier(tier, priority, key_fn, cooling_fn))
            else:
                cursor = _tier_cursors.get(priority, 0)
                start = (cursor + offset) % len(tier)
                _tier_cursors[priority] = (cursor + 1) % len(tier)
                ordered.extend(tier[start:] + tier[:start])
        return ordered

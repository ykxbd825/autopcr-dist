"""纯 Python 版的整数规划辅助函数（不依赖 PuLP / CBC）。

动机：手机端（Chaquopy）无法提供 arm64 的 CBC 求解器二进制，而这几处
「凑数/分配」问题规模都很小，用不着通用 ILP 求解器：

  * ilp_solver                     —— 有界背包：求 >= target 的最小可达和（位集 DP）
  * dispatch_solver                —— 分组均衡：LPT 贪心 + 成对交换局部搜索
  * memory_use_average             —— 均匀消耗：二分答案（与原 binary_search 版同解）

对外签名与原 `util/ilp_solver.py` 完全一致，可直接替换导入。
"""
import random
from typing import Dict, List, Tuple


# ---------------------------------------------------------------- ilp_solver

def ilp_solver(ub: List[int], target: int, limit: int, effect: List[int]) -> Tuple[bool, List[int]]:
    '''
    物品数量使用确定，使效果值尽可能小，处于给定上下界内
    :param ub: 物品数量上限
    :param target: 效果值下界
    :param limit: 效果值上界，-1 表示不限制
    :param effect: 物品效果值
    :return: 是否有解，物品数量
    '''
    n = len(ub)
    assert n == len(effect), "数量上限与效果值长度需一致"
    zero = [0] * n
    if limit != -1 and limit - 1 < max(0, target):
        return False, zero
    if target <= 0:
        return True, zero

    total = sum(max(0, ub[i]) * max(0, effect[i]) for i in range(n))
    hi = limit - 1 if limit != -1 else total
    if total < target or hi < target:
        return False, zero

    # 只关心 [target, hi] 这一段，位集右端截断到 hi
    cap = min(hi, total)
    mask = (1 << (cap + 1)) - 1

    # 二进制拆分有界数量 → 0/1 分组，便于位集 DP 与回溯
    groups: List[Tuple[int, int, int]] = []   # (effect, 数量, 原下标)
    for i in range(n):
        u, e = ub[i], effect[i]
        if u <= 0 or e <= 0:
            continue
        k, rem = 1, u
        while rem > 0:
            take = min(k, rem)
            groups.append((e, take, i))
            rem -= take
            k <<= 1

    if not groups:
        return False, zero

    # 位集规模过大时退化为贪心（保持接口，结果可能略差但可用）
    if len(groups) * (cap + 1) // 8 > 96 * 1024 * 1024:
        return _ilp_greedy(ub, target, limit, effect)

    snaps: List[int] = []
    reach = 1  # bit v == 1 表示和 v 可达
    for e, c, _ in groups:
        snaps.append(reach)
        reach = (reach | (reach << (e * c))) & mask

    # 找到 >= target 的最小可达和
    shifted = reach >> target
    if shifted == 0:
        return False, zero
    lowbit = shifted & -shifted
    v = target + lowbit.bit_length() - 1

    counts = [0] * n
    for gi in range(len(groups) - 1, -1, -1):
        e, c, i = groups[gi]
        prev = snaps[gi]
        for take in range(c, -1, -1):
            rest = v - take * e
            if rest >= 0 and (prev >> rest) & 1:
                counts[i] += take
                v = rest
                break
        else:  # 位集高度冗余，理论上不会走到这里
            return _ilp_greedy(ub, target, limit, effect)
    return True, counts


def _ilp_greedy(ub: List[int], target: int, limit: int, effect: List[int]) -> Tuple[bool, List[int]]:
    """位集兜底：按效果值降序尽量贴近 target。"""
    n = len(ub)
    idx = sorted(range(n), key=lambda i: -effect[i])
    counts = [0] * n
    got = 0
    for i in idx:
        if got >= target or effect[i] <= 0 or ub[i] <= 0:
            continue
        need = target - got
        take = min(ub[i], (need + effect[i] - 1) // effect[i])
        counts[i] = take
        got += take * effect[i]
    if got < target:
        return False, [0] * n
    if limit != -1 and got > limit - 1:
        return False, [0] * n
    return True, counts


# ------------------------------------------------------------ dispatch_solver

def dispatch_solver(start: List[int], candidate: List[int], lb: List[int], choose: int) -> Tuple[bool, List[int]]:
    '''
    数字分配，使得不同组的数字和尽可能平均
    :param start: 组的初始数字和
    :param candidate: 候选数字
    :param lb: 每组数字和的下界
    :param choose: 每组选择的数字个数
    :return: 是否有解，数字分配结果（与 candidate 同序，值为组下标）
    '''
    n = len(start)
    m = len(candidate)
    assert n * choose == m, "候选数需等于安排数"
    assert len(start) == len(lb), "组数需等于组下界数"
    if n == 0:
        return True, []

    order = sorted(range(m), key=lambda j: -candidate[j])

    def score_of(psum: List[int]):
        nviol = sum(1 for i in range(n) if psum[i] < lb[i])
        viol = sum(max(0, lb[i] - psum[i]) for i in range(n))
        return (nviol, viol, max(psum) - min(psum))

    def climb(psum: List[int], used: List[int], ret: List[int]):
        """成对交换爬山：先修复下界，再缩小 (max - min)。返回最终分数。"""
        cur = score_of(psum)
        for _ in range(2000):
            best_move = None
            best_score = cur
            for a in range(m):
                for b in range(a + 1, m):
                    ga, gb = ret[a], ret[b]
                    if ga == gb:
                        continue
                    va, vb = candidate[a], candidate[b]
                    if va == vb:
                        continue
                    psum[ga] += vb - va
                    psum[gb] += va - vb
                    s = score_of(psum)
                    psum[ga] -= vb - va
                    psum[gb] -= va - vb
                    if s < best_score:
                        best_score = s
                        best_move = (a, b)
            if best_move is None:
                break
            a, b = best_move
            ga, gb = ret[a], ret[b]
            psum[ga] += candidate[b] - candidate[a]
            psum[gb] += candidate[a] - candidate[b]
            ret[a], ret[b] = gb, ga
            cur = best_score
        return cur

    best = None
    trials = 1 if m <= 7 else 24
    for t in range(trials):
        ordj = order if t == 0 else random.sample(range(m), m)
        psum = list(start)
        used = [0] * n
        ret = [0] * m
        # LPT：大的先放，放进当前总和最小的组，先把总和摊平
        for j in ordj:
            g = min((i for i in range(n) if used[i] < choose), key=lambda i: psum[i])
            ret[j] = g
            used[g] += 1
            psum[g] += candidate[j]
        s = climb(psum, used, ret)
        if best is None or s < best[0]:
            best = (s, ret, list(psum), used)
            if s[0] == 0 and s[1] == 0 and s[2] <= 200:
                break  # 已经很难更好了，提前结束

    _, ret, psum, used = best
    ok = all(psum[i] >= lb[i] for i in range(n)) and all(used[i] == choose for i in range(n))
    return ok, ret


# ------------------------------------------------------- memory_use_average

def memory_use_average_binary_search(items: List[int], target_cnt: int) -> Tuple[bool, List[int]]:
    '''
    均匀使用碎片，使得剩余碎片的最大值尽可能小，二分
    :param items: 碎片数量
    :param target_cnt: 目标数量
    :return: 是否有解，每种碎片使用数量
    '''
    if target_cnt <= 0:
        return True, [0] * len(items)
    if sum(items) < target_cnt:
        return False, []
    l, r = 0, max(items) + 1
    while l + 1 < r:  # [l, r)
        mid = (l + r) // 2
        if sum(max(0, item - mid) for item in items) >= target_cnt:
            l = mid
        else:
            r = mid
    ret = [max(0, item - l) for item in items]
    mod = sum(ret) - target_cnt
    for i in [i for i in range(len(items)) if ret[i] > 0][:max(0, mod)]:
        ret[i] -= 1
    return True, ret


def memory_use_average(items: List[int], target_cnt: int) -> Tuple[bool, List[int]]:
    '''
    均匀使用碎片，使得剩余碎片的最大值尽可能小
    与 ILP 版同目标；二分版可直接求出最优解，故直接复用。
    '''
    return memory_use_average_binary_search(items, target_cnt)

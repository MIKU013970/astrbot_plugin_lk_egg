# -*- coding: utf-8 -*-
"""遗传计算与多代推演。
按各自物种区间归一化双亲身高，以均值计算蛋档及体重中心，再由蛋档映射孵化档。
下一代从孵化档起算。声音均值向零取整。
"""
from __future__ import annotations

import json
import math
from decimal import Decimal, ROUND_HALF_UP
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

#: 奖牌阈值（来自 species.json 的 meta.rules，保持一致）
SMALL_MAX = 2.0        # 小不点：体重% ≤ 2.0
BIG_MIN = 98.0         # 大块头：体重% ≥ 98.0
VOICE_ABS = 96         # |分贝| ≥ 96
#: **P子** 的随机包络（±%）。
#:   P子 = (父身高% + 母身高%) / 2，然后 ±2%
#:   蛋重(g) = MIN − 0.5 + (MAX − MIN + 1) × P子（四舍五入，超额归两端）
#:   子代体重% 也直接取 P子（同一个值，不再有独立的体重偏移）
P_SUB_NOISE = 2.0

# ---------------------------------------------------------------- 输入字符归一
#: 用户手打「百分号」时，中文 / 日文 / 阿拉伯文输入法可能给出这些写法。
#: 不统一的话 `100％` 会过不了 `\d+%` 的数字匹配 → 整条消息静默不响应（v2.5.6 修）。
_PCT_TRANS: Dict[int, str] = {
    ord("%"): "%",
    ord("％"): "%",      # U+FF05 全角百分号（中文输入法最常见）
    ord("﹪"): "%",      # U+FE6A 小号百分号
    ord("٪"): "%",      # U+066A 阿拉伯百分号
    ord("ꝑ"): "%",      # 冷僻写法，顺手一起收
    ord("．"): ".",      # U+FF0E 全角小数点
    ord("　"): " ",      # 全角空格
}
for _d in range(10):                        # 全角数字 ０〜９ → 0~9
    _PCT_TRANS[ord("０") + _d] = str(_d)

#: 「100 %」这种数字和百分号之间夹空格的写法
_PCT_SPACE_RE = re.compile(r"(?<=\d)\s+%")
#: 「100 percent」「100pct」也认
_PCT_WORD_RE = re.compile(r"(?<=\d)\s*(?:percent|pct)\b", re.I)


def normalize_pct(text: Any) -> str:
    """把所有「百分号写法 / 全角数字」统一成半角，解析入口先过一遍。"""
    s = str(text or "")
    if not s:
        return s
    s = s.translate(_PCT_TRANS)
    s = _PCT_SPACE_RE.sub("%", s)
    s = _PCT_WORD_RE.sub("%", s)
    return s

#: 子代体重% 相对双亲平均的随机包络（±pp）。
#:
#: 依据源 skill（medal-inherit/SKILL.md 第 251 行）的实测：
#:   「436 颗蛋的『蛋% − 父母平均%』落在 ±1.9pp 内」
#: 也就是说子代体重不是定值，而是在「父母平均 ±1.9pp」这个区间里随机取。
#: 源工具默认用 1.0pp 是**保守包络**（medal.py NOISE=1.0），这里改按实测上限 1.9。
#: 想回到保守口径把下面改成 1.0 即可。



def _pct(v: Optional[float], lo: Optional[float],
         hi: Optional[float]) -> Optional[float]:
    """(值 − 下限) / (上限 − 下限)，夹到 0~1。任一缺失返回 None。"""
    if v is None or lo is None or hi is None or hi <= lo:
        return None
    return max(0.0, min(1.0, (float(v) - float(lo)) / (float(hi) - float(lo))))


def _slots(lo: float, hi: float) -> int:
    """按 0.01 切出来的档数。"""
    return int(round((hi - lo) / 0.01)) + 1


def _prob_le(mean: float, thr: float, noise: float = P_SUB_NOISE) -> float:
    """子代 = mean ± noise（均匀分布）时 P(子代 ≤ thr)。"""
    if noise <= 0:
        return 1.0 if mean <= thr else 0.0
    lo, hi = max(0.0, mean - noise), min(100.0, mean + noise)
    if hi <= lo:
        return float(mean <= thr)
    return max(0.0, min(1.0, (thr - lo) / (hi - lo)))


def _prob_ge(mean: float, thr: float, noise: float = P_SUB_NOISE) -> float:
    return _prob_le(100 - mean, 100 - thr, noise)


def egg_weight_dist(p_center: float, p_noise: float,
                    w_min_g: int, w_max_g: int,
                    min_prob: float = 0.005) -> List[Tuple[int, float]]:
    """蛋重档位概率分布（Decimal 版本，档位边界精确）。

    线性映射后按半克边界切分均匀概率。
    返回 [(克数, 概率), ...]，按克数从大到小；概率 < `min_prob` 的档位丢掉。
    """
    lo_g = int(w_min_g)
    hi_g = int(w_max_g)
    n = hi_g - lo_g + 1
    if n <= 1:
        return [(lo_g, 1.0)]
    p_lo = max(0.0, float(p_center) - float(p_noise))
    p_hi = min(1.0, float(p_center) + float(p_noise))
    if p_hi <= p_lo:
        return [(egg_weight_g(p_center, lo_g, hi_g), 1.0)]
    dp_lo = Decimal(str(p_lo))
    dp_hi = Decimal(str(p_hi))
    dn = Decimal(n)                      # 跨度 = max-min+1（0%=min-0.5, 100%=max+0.5）
    base = Decimal(lo_g) - Decimal("0.5")
    acc: Dict[int, Decimal] = {}
    for gg in range(lo_g, hi_g + 1):
        seg_lo = (Decimal(gg) - Decimal("0.5") - base) / dn
        seg_hi = (Decimal(gg) + Decimal("0.5") - base) / dn
        w = max(Decimal(0), min(dp_hi, seg_hi) - max(dp_lo, seg_lo))
        if w > 0:
            acc[gg] = w
    tot = sum(acc.values()) or Decimal(1)
    out = [(gg, float(w / tot)) for gg, w in acc.items()
           if float(w / tot) >= min_prob]
    if not out and acc:
        # 蛋尺子极宽（>200 档）时每档概率都低于 min_prob → 至少留概率最高的几档
        _top = sorted(acc.items(), key=lambda kv: -kv[1])[:3]
        out = [(gg, float(w / tot)) for gg, w in _top]
        out.sort(key=lambda x: -x[0])
        return out
    out.sort(key=lambda x: -x[0])
    return out


def egg_weight_g(p_sub: float, w_min_g: int, w_max_g: int) -> int:
    """体重区间线性映射后四舍五入到克。

    v2.8.14：按实测口径 —— 0% 对应「最低克 - 0.5」，100% 对应「最高克 + 0.5」，
    总跨度 = (max - min + 1) 克（每 1% = 跨度/100 g，逗逗 110g 档 → 1.11g/%）。
    这样 319.5~320.5g 收束为 320g、318.5~319.5g → 319g、318.28~318.5g → 318g。
    """
    lo = int(w_min_g)
    hi = int(w_max_g)
    if hi <= lo:
        return lo
    p = max(0.0, min(1.0, float(p_sub)))
    dp = Decimal(str(p))
    span = Decimal(hi - lo + 1)
    raw = Decimal(lo) - Decimal("0.5") + span * dp + Decimal("1e-9")
    g = int(raw.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return max(lo, min(hi, g))


def _medal_probability(center: float, noise: float, egg_range, big: bool) -> float:
    """体重达标概率。center 为 0～1，noise 为百分点，egg_range 单位 kg。"""
    if egg_range:
        lo, hi = (round(kg * 1000) for kg in egg_range)
        span = hi - lo
        if span > 0:
            # 显示克数 k 相对最低克的偏移按 span 判奖，随机区间有 span+1 档。
            limit = (math.ceil(BIG_MIN * span / 100) if big
                     else math.floor(SMALL_MAX * span / 100))
            if noise <= 0:
                k = egg_weight_g(center, lo, hi) - lo
                return float(k >= limit if big else k <= limit)
            # 大块头从达标档左端开始，小不点到达标档右端为止。
            threshold = (limit if big else limit + 1) / (span + 1)
            left = max(0.0, center - noise / 100)
            right = min(1.0, center + noise / 100)
            if right <= left:
                return _medal_probability(center, 0, egg_range, big)
            length = right - max(left, threshold) if big else min(right, threshold) - left
            return max(0.0, length / (right - left))
    # 没有有效蛋重区间时沿用连续百分位估计。
    return (_prob_ge(center * 100, BIG_MIN, noise) if big
            else _prob_le(center * 100, SMALL_MAX, noise))


def _height_mean(a: float, b: float, h_egg) -> float:
    """配极值时，还原表格显示到两位小数的门槛。更精细的输入按原值计算。"""
    if h_egg:
        n = _slots(*h_egg)
        if n > 1:
            low = 2 / n
            for mate, value in ((a, b), (b, a)):
                if mate in (0, 1):
                    limit = low if mate == 0 else 1 - low
                    if abs(value * 100 - round(limit * 100, 2)) < 1e-12:
                        return (mate + limit) / 2
    return (a + b) / 2


def hatch_height(p: float,
                 h_egg: Optional[Tuple[float, float]],
                 h_stage1: Optional[Tuple[float, float]]
                 ) -> Dict[str, Any]:
    """先按双亲均值落蛋档，再由蛋档百分位映射到一阶段。"""
    out: Dict[str, Any] = {"model": "exact"}
    if h_egg:
        le, ue = float(h_egg[0]), float(h_egg[1])
        n_egg = _slots(le, ue)
        k_egg = max(0, min(n_egg - 1, int(math.floor(p * n_egg + 1e-12))))
        egg_m = round(min(le + 0.01 * k_egg, ue), 3)
        egg_pct = k_egg / (n_egg - 1) if n_egg > 1 else 0.0
        out.update({"egg_h": egg_m, "egg_slot": k_egg, "egg_slots": n_egg,
                    "egg_pct": round(egg_pct * 100, 1)})
    if h_stage1:
        l1, u1 = float(h_stage1[0]), float(h_stage1[1])
        n1 = _slots(l1, u1)
        if h_egg and n_egg > 1:
            # 整数除法保留精确档位，满档时封顶。
            k1 = min(n1 - 1, k_egg * n1 // (n_egg - 1))
        else:
            k1 = max(0, min(n1 - 1, math.floor(p * n1 + 1e-12)))
        out.update({"model": "exact" if h_egg else "approx(无蛋身高区间)",
                    "hatch_h": round(min(l1 + 0.01 * k1, u1), 3),
                    "hatch_slot": k1, "hatch_slots": n1,
                    "hatch_pct": k1 / (n1 - 1) * 100 if n1 > 1 else 0.0})
    return out


class Genetics:
    """单代奖牌计算器。数据 = genetics_species.json（压缩包 species.json 的副本）。"""

    def __init__(self, data_path: Path) -> None:
        self.path = Path(data_path)
        self._species: Dict[str, Dict[str, Any]] = {}
        self.rules: Dict[str, Any] = {}
        self.aliases: Dict[str, str] = {}
        self.non_breedable = set()
        self._load()

    # ---------------------------------------------------------------- 加载
    def _load(self) -> None:
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:                                    # noqa: BLE001
            return
        self._species = doc.get("species") or {}
        meta = doc.get("meta") or {}
        self.rules = meta.get("rules") or {}
        self.aliases = dict(meta.get("aliases") or {})
        # 「阿瓦鲨（柠檬鲨的样子）」这种形态名：允许只写「阿瓦鲨」。
        # 只有短名本身不是独立物种时才补，避免盖掉真名（迪莫 / 迪莫（xx）的情况）。
        for _k in sorted(self._species):
            if "（" not in _k and "(" not in _k:
                continue
            _short = re.split(r"[（(]", _k)[0].strip()
            if _short and _short not in self._species and _short not in self.aliases:
                self.aliases[_short] = _k
        self.non_breedable = set(meta.get("non_breedable") or [])

    @property
    def ready(self) -> bool:
        return bool(self._species)

    def names(self) -> List[str]:
        return list(self._species.keys())

    def get(self, name: str) -> Optional[Dict[str, Any]]:
        """按名字取记录；剥掉「（xx的样子）」形态后缀、查别名。"""
        n = str(name or "").strip()
        if not n:
            return None
        for cand in (n, n.split("（")[0].strip(), n.split("(")[0].strip(),
                     self.aliases.get(n, "")):
            if cand and cand in self._species:
                return self._species[cand]
        return None

    def real_name(self, name: str) -> str:
        n = str(name or "").strip()
        for cand in (n, n.split("（")[0].strip(), n.split("(")[0].strip(),
                     self.aliases.get(n, "")):
            if cand and cand in self._species:
                return cand
        return n

    def breedable(self, name: str) -> bool:
        rec = self.get(name)
        if rec is None:
            return False
        if rec.get("breedable") is False:
            return False
        return self.real_name(name) not in self.non_breedable

    # ---------------------------------------------------------------- 解析
    def resolve(self, name: str, h: Optional[float] = None,
                w: Optional[float] = None,
                egg: Optional[List[str]] = None) -> Dict[str, Any]:
        """把「名字 + 身高/体重」整理成带百分比的结构。缺字段留 None，不猜。"""
        rec = self.get(name) or {}
        h_rng = rec.get("h_stage1")
        w_rng = rec.get("w_mon")
        return {
            "name": self.real_name(name),
            "rec": rec,
            "h": h, "w": w,
            "h_range": list(h_rng) if h_rng else None,
            "w_range": list(w_rng) if w_rng else None,
            "p_h": _pct(h, *(h_rng or (None, None))) if (h is not None and h_rng) else None,
            "p_w": _pct(w, *(w_rng or (None, None))) if (w is not None and w_rng) else None,
            "egg": list(egg) if egg else list(rec.get("egg") or []),
            "breedable": self.breedable(name),
        }

    # ---------------------------------------------------------------- 配对
    def pair(self, fa: Dict[str, Any], mo: Dict[str, Any],
             model: str = "auto", noise: float = P_SUB_NOISE) -> Dict[str, Any]:
        """算这一对的子代：身高档、体重%、奖牌概率。

        ⚠ 身高未知时**不能当 0%（最矮）**处理 —— 那会误触发「规则2（双亲同为极值）」，
        把体重锁到 2% 平台，算出假的「小不点 50%」。身高缺一个就走规则1（平均）。
        """
        p_fh = fa["p_h"]
        p_mh = mo["p_h"]
        h_known = (p_fh is not None) and (p_mh is not None)
        p_fh = p_fh if p_fh is not None else 0.0
        p_mh = p_mh if p_mh is not None else 0.0
        p_fw = fa["p_w"] if fa["p_w"] is not None else 0.0
        p_mw = mo["p_w"] if mo["p_w"] is not None else 0.0

        both_max = h_known and p_fh >= 0.999 and p_mh >= 0.999
        both_min = h_known and p_fh <= 0.001 and p_mh <= 0.001
        rule2 = model == "legacy" and (both_max or both_min)
        base = mo["rec"].get("base") or mo["name"]
        brec = self._species.get(base) or mo["rec"] or {}
        p_c = (_height_mean(p_fh, p_mh, brec.get("h_egg")) if h_known
               else (p_fh + p_mh) / 2.0)

        if model == "max":
            w_c = max(p_fw, p_mw)
        elif model == "avg":
            w_c = (p_fw + p_mw) / 2.0
        elif model == "legacy":
            w_c = max(0.98, p_fw, p_mw) if rule2 else (p_fw + p_mw) / 2.0
        else:
            if h_known:
                # 子代体重% = P子 = (父身高% + 母身高%)/2（用户口径）
                w_c = p_c
            else:
                # 有一方身高未知 → P子 算不出来，退回「父母体重%平均」兜底
                # （不能把未知当 0%，那会误判成小不点）
                w_c = (p_fw + p_mw) / 2.0

        hh = hatch_height(p_c, brec.get("h_egg"), brec.get("h_stage1"))
        h_at_max = h_at_min = None
        if hh.get("hatch_slot") is not None:
            h_at_max = hh["hatch_slot"] == hh["hatch_slots"] - 1
            h_at_min = hh["hatch_slot"] == 0

        _nz = max(0.0, float(noise))
        p_small = _medal_probability(w_c, _nz, brec.get("w_egg"), False) if h_at_min else 0.0
        p_big = _medal_probability(w_c, _nz, brec.get("w_egg"), True) if h_at_max else 0.0

        out: Dict[str, Any] = {
            "mother": mo["name"], "father": fa["name"],
            "dex": mo["rec"].get("dex"), "attr": mo["rec"].get("attr"),
            "child_species": base,
            "egg": mo["egg"], "shiny": mo["rec"].get("shiny"),
            "father_small": p_fh < 0.5,
            "mother_small": p_mh < 0.5,
            "father_h_pct": round(p_fh * 100, 2),
            "father_w_pct": round(p_fw * 100, 2),
            "mother_h_pct": round(p_mh * 100, 2),
            "mother_w_pct": round(p_mw * 100, 2),
            "child_h_pct_mean": round(p_c * 100, 2),
            "rule": ("规则2(双亲身高同为极值)" if rule2
                     else ("规则1(平均) · 身高未知，未判极值" if not h_known
                           else "规则1(平均)")),
            "noise": _nz,
            "child_w_pct_mean": round(w_c * 100, 2),
            "child_w_pct_lo": round(max(0.0, w_c * 100 - _nz), 2),
            "child_w_pct_hi": round(min(100.0, w_c * 100 + _nz), 2),
            "p_small": p_small,
            "p_big": p_big,
            "height_at_extreme": ("max" if h_at_max else "min" if h_at_min else "none"),
            "compatible": (bool(set(fa["egg"]) & set(mo["egg"]))
                           if (fa["egg"] and mo["egg"]) else None),
        }
        out.update(hh)
        # 声音均值向零截断。
        if fa.get("db") is not None and mo.get("db") is not None:
            _d = int(math.trunc((float(fa["db"]) + float(mo["db"])) / 2.0))
            out.update({
                "father_db": int(fa["db"]), "mother_db": int(mo["db"]),
                "child_db": _d,
                "p_voice": 1.0 if _d >= VOICE_ABS else 0.0,
                "p_rough": 1.0 if _d <= -VOICE_ABS else 0.0,
            })
        # 补一份和源 medal.py 同名的字段，方便对照/引用
        if hh.get("egg_h") is not None:
            out["child_egg_h"] = hh["egg_h"]
            out["child_egg_pct"] = hh.get("egg_pct")
            out["slots"] = hh.get("egg_slots")
        if hh.get("hatch_h") is not None:
            out["child_hatch_h"] = hh["hatch_h"]
            out["child_h_pct_slot"] = hh.get("hatch_pct")
        # 蛋重与孵出体重**共用同一个公式**（都用体重%）：
        # 蛋重按同一百分位线性映射。
        if brec.get("w_egg"):
            wl, wh = brec["w_egg"]
            _min_g = int(round(wl * 1000))
            _max_g = int(round(wh * 1000))
            _epc = w_c                                   # 0~1，= P子（父母身高%平均，规则2 时锁端）
            _epn = _nz / 100.0
            _epl = max(0.0, _epc - _epn)
            _eph = min(1.0, _epc + _epn)
            _g_c = egg_weight_g(_epc, _min_g, _max_g)
            _g_lo = egg_weight_g(_epl, _min_g, _max_g)
            _g_hi = egg_weight_g(_eph, _min_g, _max_g)
            out["child_egg_w_kg"] = round(_g_c / 1000.0, 3)
            out["egg_w_lo"] = round(_g_lo / 1000.0, 3)
            out["egg_w_hi"] = round(_g_hi / 1000.0, 3)
            out["egg_w_g"] = _g_c
            out["egg_w_g_lo"] = _g_lo
            out["egg_w_g_hi"] = _g_hi
            # 档位概率分布（P 均匀分布在 ±2% 内）
            out["egg_w_dist"] = egg_weight_dist(_epc, _epn, _min_g, _max_g)
            # 满重对应物种蛋重上限的最后半克。
            if _eph <= _epl or _max_g <= _min_g:
                out["full_rate"] = float(_g_c == _max_g)
            else:
                # 满重（max_g 这一克）覆盖 [max-0.5, max+0.5)：p >= 1 - 1/(max-min+1)
                # 逗逗 110g → 阈值 110/111，±2% 包络 [98%,100%] → 满重率 = (1/111)/0.02 = 50/111 = 45.05%
                threshold = 1 - 1.0 / (_max_g - _min_g + 1)
                out["full_rate"] = max(0.0, (_eph - max(threshold, _epl)) / (_eph - _epl))
            out["egg_g_range"] = [_min_g, _max_g]
            out["egg_pct_center"] = round(_epc * 100, 2)
            out["egg_pct_lo"] = round(_epl * 100, 2)
            out["egg_pct_hi"] = round(_eph * 100, 2)
            out["egg_w_range"] = [wl, wh]
        return out

    # ---------------------------------------------------------------- 多代推演
    def generations(self, me: Dict[str, Any], target: str = "big",
                    partner_h_pct: float = 100.0, partner_w_pct: float = 100.0,
                    max_gen: int = 20, noise: float = P_SUB_NOISE) -> Dict[str, Any]:
        """逐代模拟：每代「保留最优子代 → 配一个固定百分位的配偶」重复下去。

        各代先算蛋档，再用蛋档百分位落一阶段档。体重中心仍取双亲身高均值。
        以身高到端且体重有概率过线为第一次达标。

        ⚠ 这是**由单代公式推导**出来的模型，源 skill 本身只实测过单代；
        多代结论属于数学外推，已在此标注。
        """
        p_h = me["p_h"] if me["p_h"] is not None else 0.0
        ph_partner = max(0.0, min(1.0, float(partner_h_pct) / 100.0))
        # 子代物种 = 母本基础形态；这里用「我」的 base 当子代尺子
        base = me["rec"].get("base") or me["name"]
        brec = self._species.get(base) or me["rec"] or {}
        h_egg = brec.get("h_egg")
        h_stage1 = brec.get("h_stage1")

        steps: List[Dict[str, Any]] = []
        hit_gen = None
        for gen in range(1, max_gen + 1):
            parent_h = p_h
            # 只有输入亲本可能来自表格两位小数。后续传递实际档位。
            p_child_h = (_height_mean(parent_h, ph_partner, h_egg) if gen == 1
                         else (parent_h + ph_partner) / 2.0)
            hh = hatch_height(p_child_h, h_egg, h_stage1)
            p_h = hh.get("hatch_pct", 0.0) / 100.0 if hh.get("hatch_slot") is not None else p_child_h

            p_w = p_child_h

            at_max = (hh.get("hatch_slot") is not None
                      and hh["hatch_slot"] == hh["hatch_slots"] - 1)
            at_min = (hh.get("hatch_slot") == 0)
            w_pct = p_w * 100.0
            big = target == "big"
            edge = at_max if big else at_min
            egg_range = brec.get("w_egg")
            steps.append({
                "gen": gen,
                "h_pct": round(p_h * 100, 1),
                "hatch_h": hh.get("hatch_h"),
                "at_max": at_max, "at_min": at_min,
                "w_pct": round(w_pct, 2),
                "rule2": False,
                "ok": edge and _medal_probability(p_w, 0, egg_range, big) > 0,
                "maybe": edge and _medal_probability(p_w, noise, egg_range, big) > 0,
            })
            # 中心档未过线时，仍可能通过波动命中达标克数。
            if steps[-1]["maybe"] and hit_gen is None:
                hit_gen = gen
                break

        return {
            "target": target, "steps": steps, "gen": hit_gen,
            "partner_h_pct": partner_h_pct, "partner_w_pct": partner_w_pct,
            "base": base,
            "note": "由单代公式 p=(父+母)/2 迭代推导；源 skill 只实测过单代",
        }

    # ---------------------------------------------------------------- 声音奖牌
    @staticmethod
    def voice(fa_db: Optional[int], mo_db: Optional[int]) -> Dict[str, Any]:
        """子代分贝 = trunc((父 + 母) / 2)。

        ≥ +96 → 婉转声；≤ −96 → 粗嗓门（源 skill：478 颗蛋 474 颗吻合）。
        两个分贝都要有才给结果，缺一个就返回空 dict（不猜）。
        """
        if fa_db is None or mo_db is None:
            return {}
        child = int(math.trunc((int(fa_db) + int(mo_db)) / 2.0))
        return {
            "father_db": int(fa_db), "mother_db": int(mo_db),
            "child_db": child,
            "p_voice": 1.0 if child >= VOICE_ABS else 0.0,
            "p_rough": 1.0 if child <= -VOICE_ABS else 0.0,
        }

    @staticmethod
    def voice_need(fa_db: int, target: str = "voice") -> Dict[str, Any]:
        """反解：给定父本分贝，母本分贝要到多少才出声音奖牌。

        婉转声：⌊(父+母)/2⌋ ≥ 96  ⇔  父+母 ≥ 192  ⇔  母 ≥ 192 − 父
        粗嗓门：父+母 ≤ −192。
        """
        f = int(fa_db)
        if target == "rough":
            need = -2 * VOICE_ABS - f
            return {"target": "rough", "father_db": f, "need_max": need,
                    "thr": -VOICE_ABS}
        need = 192 - f
        return {"target": "voice", "father_db": f, "need_min": need,
                "thr": VOICE_ABS}

    # ---------------------------------------------------------------- 输入解析
    #: 默认值（用户口径：不填就是 100% / 100 / 100）
    DEFAULT_PCT = 100.0
    DEFAULT_DB = 100
    VOICE_MIN, VOICE_MAX = -100, 100

    def _stage_ranges(self, name: str) -> Tuple[List[Tuple[float, float]],
                                                List[Tuple[float, float]]]:
        """该精灵（含 base 基础形态）所有已知阶段的 (身高区间们, 体重区间们)。"""
        hs: List[Tuple[float, float]] = []
        ws: List[Tuple[float, float]] = []
        seen = set()
        for nm in (name, (self.get(name) or {}).get("base") or ""):
            if not nm or nm in seen:
                continue
            seen.add(nm)
            rec = self._species.get(nm) or {}
            for key, bucket in (("h_stage1", hs), ("h_egg", hs), ("w_mon", ws),
                                ("w_egg", ws)):
                rng = rec.get(key)
                if rng and len(rng) >= 2:
                    bucket.append((float(rng[0]), float(rng[1])))
        return hs, ws

    @staticmethod
    def _in(ranges: List[Tuple[float, float]], v: float) -> bool:
        for lo, hi in ranges:
            if lo - 1e-9 <= v <= hi + 1e-9:
                return True
        return False

    def fits_height(self, name: str, v: float) -> bool:
        hs, _ = self._stage_ranges(name)
        return self._in(hs, v)

    def fits_weight(self, name: str, v: float) -> bool:
        _, ws = self._stage_ranges(name)
        return self._in(ws, v)

    @classmethod
    def is_voice(cls, v) -> bool:
        """声音必须是 −100~100 的整数。"""
        if v is None:
            return False
        try:
            fv = float(v)
        except (TypeError, ValueError):
            return False
        if abs(fv - round(fv)) > 1e-9:
            return False
        return cls.VOICE_MIN <= fv <= cls.VOICE_MAX

    def value_to_pct(self, name: str, v: float, kind: str) -> Tuple[float, bool]:
        """把输入数值统一成百分比。

        规则：带 % 的调用方已处理；这里处理不带 % 的 ——
        若落在该精灵的真实区间（米 / kg）内，就换算成百分比；
        否则原样当百分比（并返回 False 表示「没换算」）。
        返回 (百分比 0~100, 是否发生了换算)。
        """
        hs, ws = self._stage_ranges(name)
        ranges = hs if kind == "h" else ws
        for lo, hi in ranges:
            if hi > lo and lo - 1e-9 <= v <= hi + 1e-9:
                return max(0.0, min(100.0, round((v - lo) / (hi - lo) * 100.0, 12))), True
        return float(v), False

    def height_m(self, name: str, pct: float) -> Optional[float]:
        """反推：身高% → 一阶段真实身高（米）。没有区间就返回 None。"""
        rng = (self.get(name) or {}).get("h_stage1")
        if not rng or len(rng) < 2:
            return None
        lo, hi = float(rng[0]), float(rng[1])
        p = max(0.0, min(100.0, float(pct))) / 100.0
        return round(lo + p * (hi - lo), 3)

    def _one(self, name: str, toks: List[str],
             single_as_height: bool = False) -> Dict[str, Any]:
        """解析「名字后面那串 token」→ {h, w, db, notes}。

        **带 % 的按百分比**（0~100），**不带的按真实数据**（米 / kg）去比区间。

        `single_as_height=True`（v2.5.6 新增，1 只精灵 + 1 个数字）：
        数字既不在身高区间也不在体重区间、但落在 0~100 时，按**身高%** 处理
        （「治愈兔100%」和「治愈兔100」一个意思）。两只精灵的老口径不变。
        """
        items: List[Tuple[float, bool]] = []
        for t in toks:
            s = normalize_pct(t).strip()
            if not s:                      # 空 token（换行/多余空格切出来的）直接跳过
                continue
            # 支持连写：0%1.37%  →  0% + 1.37%
            # 纯符号（#, +, /, 、 等）直接跳过，别把整条搞成错误
            if not any(ch.isalnum() or ch in ".%" or "\u4e00" <= ch <= "\u9fff" for ch in s):
                continue
            _parts = re.findall(r"-?\d+(?:\.\d+)?%?", s)
            if not _parts or "".join(_parts) != s:
                return {"error": f"「{t}」不是数字"}
            for _p in _parts:
                items.append((float(_p.rstrip("%")), _p.endswith("%")))
        if len(items) > 3:
            return {"error": "一只精灵最多跟 3 个数字（身高 体重 声音）"}
        h = w = db = None
        notes: List[str] = []

        if len(items) == 3:
            # 三个数：按顺序 身高 / 体重 / 声音
            h_v, h_pct = items[0]
            w_v, w_pct = items[1]
            db = items[2][0]
            if not h_pct:
                h_v, _conv = self.value_to_pct(name, h_v, "h")
                if _conv:
                    notes.append(f"身高 {items[0][0]:g} 米 → {h_v:.2f}%")
            if not w_pct:
                w_v, _conv = self.value_to_pct(name, w_v, "w")
                if _conv:
                    notes.append(f"体重 {items[1][0]:g} kg → {w_v:.2f}%")
            if not (0 <= h_v <= 100):
                return {"error": f"身高 {h_v:g} 超出 0~100%"}
            if not (0 <= w_v <= 100):
                return {"error": f"体重 {w_v:g} 超出 0~100%"}
            h, w = h_v, w_v
            if items[2][1] and not (0 <= db <= 100):
                return {"error": f"声音 {db:g}% 超出 0~100"}
            if not self.is_voice(db):
                return {"error": f"声音 {db:g} 超出 −100~100（且必须是整数）"}
        elif len(items) == 2:
            h = items[0][0]
            if not items[0][1]:
                h, _conv = self.value_to_pct(name, h, "h")
                if _conv:
                    notes.append(f"身高 {items[0][0]:g} 米 → {h:.2f}%")
            v, vpct = items[1]
            if vpct:
                w = v                      # 带 % → 直接当体重%
                notes.append("第2个带 % 按体重%处理")
            elif items[0][1] and 0 <= v <= 100:
                # 第 1 个带 %（身高%），第 2 个虽不带 % 但在 0~100
                # → 按体重% 处理（不当声音，声音要写第 3 个数或带 %）
                w = v
                notes.append("第2个按体重% 处理（第1个带 %）")
            elif self.fits_weight(name, v):
                w, _conv = self.value_to_pct(name, v, "w")
                if _conv:
                    notes.append(f"体重 {v:g} kg → {w:.2f}%")
            elif self.is_voice(v):
                db = v
                notes.append("第2个按声音处理")
            else:
                return {"error": f"{v:g} 既不是该精灵的合法体重，也不是合法声音"}
        elif len(items) == 1:
            v, vpct = items[0]
            if vpct:
                h = v                      # 带 % → 直接当身高%
                notes.append("带 % 按身高%处理")
            elif self.fits_height(name, v):
                h, _conv = self.value_to_pct(name, v, "h")
                if _conv:
                    notes.append(f"按身高处理（{v:g} 米 → {h:.2f}%）")
            elif self.fits_weight(name, v):
                w, _conv = self.value_to_pct(name, v, "w")
                notes.append("按体重处理" + (f"（{v:g} kg → {w:.2f}%）" if _conv else ""))
            elif 0 <= v <= 100:
                # v2.7.9：裸数字 0~100 优先按身高%（以前会被当成声音）。
                # 要写声音就放到第 3 个数，或者写负数（-30）。
                h = v
                notes.append(f"裸数字按身高%处理（{h:g}%）")
            elif self.is_voice(v):
                db = v
                notes.append("按声音处理")
            else:
                hs, ws = self._stage_ranges(name)
                return {"error": (f"{v:g} 对不上「{name}」的身高/体重，也不是合法声音\n"
                                  f"　身高区间 {hs or '缺数据'}　体重区间 {ws or '缺数据'}"
                                  f"　声音 −100~100 整数\n"
                                  f"　（想按百分比就写 50%）")}

            # 单值输入：补齐的另一半按**输入的那个百分位**补（身高% 与体重% 是同一个
            # 体型百分位）—— 不能补 100%，那样拼出来的「13.64% 身高 + 100% 体重」
            # 现实中不存在，算出来的奖牌也没意义。
            if single_as_height:
                if h is not None and w is None:
                    w = h
                    notes.append(f"体重按同一体型补齐 {w:g}%")
                elif w is not None and h is None:
                    h = w
                    notes.append(f"身高按同一体型补齐 {h:g}%")
        missing_h, missing_w = h is None, w is None
        if h is None and w is not None:
            h = w
        if w is None and h is not None:
            w = h
        return {"name": name,
                # 一律填成实际生效值（默认 100 / 100 / 100），下游不用再判 None
                "h": float(h) if h is not None else self.DEFAULT_PCT,
                "w": float(w) if w is not None else self.DEFAULT_PCT,
                "db": int(round(db)) if db is not None else self.DEFAULT_DB,
                "h_default": missing_h, "w_default": missing_w, "db_default": db is None,
                "notes": notes}

    @property
    def _names_by_len(self) -> List[str]:
        """已知精灵名，**按长度降序**（连写拆分时优先匹配长名）。"""
        cache = getattr(self, "_NBL", None)
        if cache is None:
            cache = sorted(set(self._species.keys()) | set(self.aliases.keys()),
                           key=len, reverse=True)
            self._NBL = cache
        return cache

    def _split_by_names(self, tok: str) -> List[str]:
        """把「100缇塔10%100」拆成 ['100', '缇塔', '10%', '100']。"""
        s = str(tok or "")
        if not s:
            return []
        names = self._names_by_len
        out: List[str] = []
        buf = ""
        i = 0
        n = len(s)
        while i < n:
            hit = None
            for nm in names:
                if s.startswith(nm, i):
                    hit = nm
                    break
            if hit:
                if buf:
                    out.append(buf)
                    buf = ""
                out.append(hit)
                i += len(hit)
            else:
                buf += s[i]
                i += 1
        if buf:
            out.append(buf)
        # 再把「非名字」片段按数字边界切开：0%100 → ['0%', '100']
        _ns = set(names)
        out2: List[str] = []
        for _x in out:
            if _x in _ns:
                out2.append(_x)
                continue
            _ps = re.findall(r"-?\d+(?:\.\d+)?%?", _x)
            if _ps and "".join(_ps) == _x:
                out2.extend(_ps)
            else:
                out2.append(_x)
        return out2

    def parse_pair(self, text: str, single_height: bool = True) -> Dict[str, Any]:
        """整条消息 → 两只精灵。成功 {"ok":True,"a":..,"b":..}；否则 {"error":..}。

        分段方式：从左扫 token，第一个已知精灵名 = 第一只的起点，
        下一个已知精灵名 = 第二只的起点。

        `single_height`（v2.5.6）：只写一只精灵 + 一个数字时，把这个数字按身高%
        处理（「治愈兔100%」「治愈兔0.82」），配偶按身高方向补齐。
        """
        raw = normalize_pct(str(text or "")).replace("+", " ")
        # 游戏资料卡只采用标注的两个百分位和声音，避免把等级、日期当作数值。
        profile_size = None
        if "声音" in raw and "kg" in raw.lower():
            card = re.fullmatch(
                r"\s*(?:迭代\s*)?\**([^·*\n]+?)(?:\s*·\s*[^*\n]+)?\**\s*"
                r"Lv\.?\s*\d+\s+性格\s*[:：]?\s*\S+\s+"
                r"(\d+(?:\.\d+)?)\s*m\s*·\s*(\d+(?:\.\d+)?%)\s+"
                r"(\d+(?:\.\d+)?)\s*kg\s*·\s*(\d+(?:\.\d+)?%)\s+"
                r"声音\s*[:：]?\s*(-?\d+)(?:\s+\d{4}-\d\d-\d\d\s+\d\d:\d\d:\d\d)?\s*",
                raw, re.I)
            if card and self.get(card[1].strip()):
                profile_size = (card[2], card[4])
                raw = " ".join((card[1].strip(), card[3], card[5], card[6]))
        # 多行 / 制表符 / 全角空格一律当分隔符（以前 "37% \n小黑猫" 会切出 "\n" 这个 token）
        raw = re.sub(r"[\r\n\t\u3000]+", " ", raw).strip()
        if not raw:
            return {"error": "", "looks_like": False}
        raw = re.sub(r"^迭代\s*", "", raw)
        _raw = [t for t in raw.replace("　", " ").replace("＋", "+").split(" ") if t]
        # 名字和数字连写（100缇塔10%100）→ 先按已知精灵名拆开
        toks: List[str] = []
        for _tk in _raw:
            toks.extend(self._split_by_names(_tk))
        toks = [x for x in toks if x]
        # ① 必须以**精灵名开头**：中间夹名字的句子（"我今天画精灵花了3小时"）不算
        _head = None
        for _nm in self._names_by_len:
            if raw.startswith(_nm):
                _head = _nm
                break
        if not _head:
            return {"error": "", "looks_like": False}
        # ② 最低判定：**名字 + 数字**（% 可有可无）
        #    治愈兔 100 100     → 触发（身高+体重）
        #    治愈兔 100%        → 触发（单个数字按身高%，v2.5.6 新增）
        #    治愈兔 0.82        → 触发（真实身高，反推成 %）
        #    治愈兔好可爱 / 治愈兔 火红尾 → 无数字，不触发
        _num_cnt = sum(
            1 for t in toks
            if re.fullmatch(r"-?\d+(?:\.\d+)?%?", str(t).strip()))
        _name_cnt = sum(1 for t in toks if self.get(t))
        # 1 只精灵：`single_height` 打开时 1 个数字就够（按身高%），关掉要 2 个数字
        # 2 只以上精灵：1 个数字就够（已经明确是遗传输入了）
        _need = 1 if (_name_cnt >= 2 or single_height) else 2
        if _num_cnt < _need:
            return {"error": "", "looks_like": False}
        idx = [i for i, t in enumerate(toks) if self.get(t)]
        if not idx:
            return {"error": "", "looks_like": False}
        if idx[0] > 1:
            return {"error": "", "looks_like": False}      # 前面还有别的词，别抢
        if len(idx) < 2:
            # 只认出**一只**精灵：
            #   · 后面没数字 → 交给「裸名查询」
            #   · 后面有数字 → 配偶自动补「同种精灵对应方向的极值」
            nm = self.real_name(toks[idx[0]])
            tail = toks[idx[0] + 1:]
            if not tail:
                return {"error": "", "looks_like": False}
            one = self._one(nm, tail, single_as_height=single_height)
            if one.get("error"):
                # 只有 tail 里至少有一个**数字**，才算「像遗传输入」；
                # 「治愈兔好可爱」这种纯闲聊要静默（群里乱回会被骂）
                _has_digit = any(
                    re.fullmatch(r"-?\d+(?:\.\d+)?%?", str(x).strip())
                    for x in tail)
                return {"error": one["error"], "looks_like": _has_digit}
            if profile_size:
                one["profile_size"] = profile_size
            _od = one.get("db")
            _mate_h = _mate_w = 0.0 if one["h"] < 50 else 100.0
            if _od is None:
                _mate_db = self.DEFAULT_DB
            elif _od > 0:
                _mate_db = 100
            elif _od < 0:
                _mate_db = -100
            else:
                _mate_db = 0
            mate = {
                "name": nm,
                "h": _mate_h, "w": _mate_w, "db": _mate_db,
                "h_default": True, "w_default": True, "db_default": True,
                "notes": [f"配偶按方向补极值（身高 {_mate_h:g}% / "
                          f"体重 {_mate_w:g}% / 声音 {_mate_db:+g}）"],
                "auto_mate": True,
            }
            return {"ok": True, "a": one, "b": mate, "auto_mate": True}
        name_a = self.real_name(toks[idx[0]])
        name_b = self.real_name(toks[idx[1]])
        seg_a = toks[idx[0] + 1: idx[1]]
        seg_b = toks[idx[1] + 1:]
        a = self._one(name_a, seg_a)
        if a.get("error"):
            _has_digit = any(
                re.fullmatch(r"-?\d+(?:\.\d+)?%?", str(x).strip())
                for x in seg_a)
            return {"error": f"第一只「{name_a}」：{a['error']}",
                    "looks_like": _has_digit}
        b = self._one(name_b, seg_b)
        if b.get("error"):
            _has_digit = any(
                re.fullmatch(r"-?\d+(?:\.\d+)?%?", str(x).strip())
                for x in seg_b)
            return {"error": f"第二只「{name_b}」：{b['error']}",
                    "looks_like": _has_digit}
        for parent, other in ((a, b), (b, a)):
            if parent["h_default"] and parent["w_default"]:
                parent["h"] = parent["w"] = 0.0 if other["h"] < 50 else 100.0
        return {"ok": True, "a": a, "b": b}

    @staticmethod
    def voice_reach(start_db: int, target_db: int,
                    max_gen: int = 50) -> Tuple[Optional[int], Optional[int]]:
        """从 start_db 起每代配 target_db，返回「第一次达标时的分贝值, 代数」。

        达标 = |分贝| ≥ 96。到达标那一代就停，所以拿到的就是**实际能达到的分贝**
        （从 0 起手配 +100 → 50→75→87→93→**96**，返回 (96, 5)）。
        到不了返回 (None, None)。
        """
        v = int(start_db)
        _up = int(target_db) > 0

        def _hit(x: int) -> bool:
            return x >= VOICE_ABS if _up else x <= -VOICE_ABS

        if _hit(v):
            return v, 0
        for g in range(1, max_gen + 1):
            v = int(math.trunc((v + int(target_db)) / 2.0))
            if _hit(v):
                return v, g
        return None, None

    @staticmethod
    def voice_need_gen(start_db: int, target_db: int, thr: Optional[int] = None,
                       max_gen: int = 20) -> Optional[int]:
        """从 start_db 起，每代配一个 target_db 的配偶，几代能冲到目标分贝。

        thr 默认取奖牌线（±96）；传 ±100 表示「要求真正顶到极值」。
        子代分贝均值向零截断。
        """
        v = int(start_db)
        _up = int(target_db) > 0        # 冲婉转声还是粗嗓门，判定方向不同
        _t = int(thr) if thr is not None else (VOICE_ABS if _up else -VOICE_ABS)
        def _hit(x: int) -> bool:
            return x >= _t if _up else x <= _t
        if _hit(v):
            return 0
        for g in range(1, max_gen + 1):
            v = int(math.trunc((v + int(target_db)) / 2.0))
            if _hit(v):
                return g
        return None

    @staticmethod
    def voice_iter(start_db: int, partner_db: int,
                   max_gen: int = 20) -> Tuple[Optional[int], Optional[int]]:
        """声音迭代：从 start_db 起，每代和「搭档」生一胎。

        搭档取父母中**离 0 更远**的那个（|dB| 更大），也就是说每代都用更极端的那只
        去拉子代 —— 91 + 100 生出 95，再和 100 生 → 97，再 → 98 … 收敛到 100。
        父母都是 −100 时搭档也是 −100，恒定不变。

        返回 (第一次达标时的分贝, 代数)；到不了返回 (None, None)。
        """
        v = int(start_db)
        pv = int(partner_db)
        if abs(v) >= VOICE_ABS:
            return v, 0
        for g in range(1, max_gen + 1):
            v = int(math.trunc((v + pv) / 2.0))
            if abs(v) >= VOICE_ABS:
                return v, g
        return None, None

    def partners(self, me: Dict[str, Any], gender: str = "公",
                 limit: int = 12) -> List[Dict[str, Any]]:
        """给一只精灵，列出能配的异性（蛋组有交集 + 能生蛋 + 只取基础形态）。"""
        my_egg = set(me["egg"] or [])
        out: List[Dict[str, Any]] = []
        for nm, rec in self._species.items():
            if nm == me["name"]:
                continue
            if "（" in nm or "(" in nm:            # 形态变体，不是基础形态
                continue
            if rec.get("breedable") is False:
                continue
            if rec.get("lowest") is False:
                continue
            other_egg = set(rec.get("egg") or [])
            if not (my_egg & other_egg):
                continue
            if gender == "公":
                fa, mo = me, self.resolve(nm)
            else:
                fa, mo = self.resolve(nm), me
            if not fa.get("egg") or not mo.get("egg"):
                continue
            res = self.pair(fa, mo)
            out.append(res)
        out.sort(key=lambda r: (-r.get("p_small", 0), -r.get("p_big", 0),
                                r.get("child_w_pct_mean", 999)))
        return out[:max(1, int(limit))]
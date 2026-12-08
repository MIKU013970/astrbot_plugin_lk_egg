# -*- coding: utf-8 -*-
"""洛克王国查精灵蛋（AstrBot 插件）—— 纯本地图鉴 / 查蛋 / 遗传 / 异色名单。

v2.6.0 起把「蛋神助手市集控制台」那一整套（购买推送 / 查商家 / 花种市场 /
黑白名单 / 新上架提醒 / UID 绑定 / 权限表）全部删掉了，剩下的都是不需要
联网控制台就能用的功能：

    查询 火花             图鉴（区间数 / 蛋组 / 进化链 / 身高体重 / 过线值 / 星光）
    查蛋 火花             和查询一样
    0.32 2.12 / 34/3.617  身高体重查蛋（本地匹配 + 公开孵蛋预测接口）
    治愈兔100%            遗传：单值身高 → 配偶自动按同体型补齐
    洛克 遗传 小夜 母 4.9  遗传：一只 + 体重看能配谁
    异色 s5 [页] [文字]   异色名单（网格图 / 文字版）
    查询 拟人组 / 查询 组 / 查询 水系 / 查询 火花 技能

联网只有两处，都是可关的：
    1. 公开孵蛋预测接口 https://cinene.cloud/egg/api/compute（identify_use_remote）
    2. 图标包 asset_url（GitHub Release 的 icons.zip），没有就用包内 index.json
"""
from __future__ import annotations

import asyncio
import base64
import copy
from collections import OrderedDict
import hashlib
import os
import re
import json
import urllib.parse
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

# ---------------------------------------------------------------- 出图模块
_CARD_MOD = None
_CARD_TRIED = False
_GEN_MOD = None
_GEN_TRIED = False
_GEN_INST = None

#: 文字卡缓存：内容 + 配置一致就直接复用，省掉重复渲染
#: （帮助菜单、各种格式提示这些天天发同样的内容，画一次就够了）
_CARD_CACHE: Dict[str, bytes] = {}
#: 图鉴卡缓存：同一只精灵 + 同配置重复查，直接返回上次那张（图鉴数据是静态的）
_SPECIES_CACHE: Dict[str, bytes] = {}
_SPECIES_CACHE_MAX = 128
_CARD_CACHE_MAX = 64



def _genetics():
    """按文件路径加载同目录的 genetics_helper.py（遗传计算内核）。

    和 _card() 一个套路：AstrBot 各版本加载方式不同，按 __file__ 找最稳。
    加载失败不影响别的功能，只是「洛克 遗传」会提示不可用。
    """
    global _GEN_MOD, _GEN_TRIED
    if _GEN_TRIED:
        return _GEN_MOD
    _GEN_TRIED = True
    import importlib.util
    fp = Path(__file__).with_name("genetics_helper.py")
    if not fp.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location("lk_egg_genetics", str(fp))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        _GEN_MOD = m
    except Exception as e:
        logger.warning(f"[遗传] genetics_helper.py 加载失败: {type(e).__name__}: {e}")
    return _GEN_MOD


def _genetics_instance():
    """遗传计算器实例（懒加载 + 缓存）。数据文件缺失就返回 None。"""
    global _GEN_INST
    if _GEN_INST is not None:
        return _GEN_INST
    m = _genetics()
    if m is None:
        return None
    try:
        inst = m.Genetics(Path(__file__).with_name("genetics_species.json"))
        if not inst.ready:
            logger.warning("[遗传] genetics_species.json 为空或读取失败")
            return None
        _GEN_INST = inst
    except Exception as e:
        logger.warning(f"[遗传] 计算器初始化失败: {type(e).__name__}: {e}")
        return None
    return _GEN_INST


def _card():
    """按文件路径加载同目录的 card.py。

    AstrBot 加载插件的方式各版本不同，相对导入不一定成立，
    所以直接按 __file__ 找同目录的 card.py，最稳。
    """
    global _CARD_MOD, _CARD_TRIED
    if _CARD_TRIED:
        return _CARD_MOD
    _CARD_TRIED = True
    import importlib.util
    fp = Path(__file__).with_name("card.py")
    if not fp.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location("lk_egg_card", str(fp))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        _CARD_MOD = m
    except Exception as e:
        logger.warning(f"[出图] card.py 加载失败，一律发文字: {type(e).__name__}: {e}")
        _CARD_MOD = None
    return _CARD_MOD


# ---------------------------------------------------------------- 素材仓库
_ASSET_MOD = None
_ASSET_TRIED = False


def _asset_module():
    """加载同目录的 asset_store.py（运行时图标缓存）。"""
    global _ASSET_MOD, _ASSET_TRIED
    if _ASSET_TRIED:
        return _ASSET_MOD
    _ASSET_TRIED = True
    import importlib.util
    fp = Path(__file__).with_name("asset_store.py")
    if not fp.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location("lk_egg_assets", str(fp))
        m = importlib.util.module_from_spec(spec)
        # dataclass 需要模块在 sys.modules 里注册，否则 exec_module 时 __dict__ 为 None
        import sys as _sys
        _sys.modules["lk_egg_assets"] = m
        spec.loader.exec_module(m)
        _ASSET_MOD = m
    except Exception as e:
        logger.warning(f"[素材] asset_store.py 加载失败: {type(e).__name__}: {e}")
        _ASSET_MOD = None
    return _ASSET_MOD


# ---------------------------------------------------------------- 网格图模块
_GRID_MOD = None
_GRID_TRIED = False


def _grid():
    """加载同目录的 grid.py（4 列网格图渲染器）。

    和 card.py 一样按 __file__ 找，不依赖相对导入。
    grid.py 是 templates/grid.html 的 Pillow 复刻，两条引擎吃同一份数据。
    """
    global _GRID_MOD, _GRID_TRIED
    if _GRID_TRIED:
        return _GRID_MOD
    _GRID_TRIED = True
    import importlib.util
    fp = Path(__file__).with_name("grid.py")
    if not fp.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location("lk_egg_grid", str(fp))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        _GRID_MOD = m
    except Exception as e:
        logger.warning(f"[网格图] grid.py 加载失败，退回普通卡片: {type(e).__name__}: {e}")
        _GRID_MOD = None
    return _GRID_MOD


#: emoji / 特殊符号：字体（微软雅黑）没有这些字形，画出来是小方块
_EMOJI_RE = re.compile(
    "["
    "\U0001F000-\U0001FAFF"      # 表情、符号、交通、旗帜…
    "\U00002600-\U000027BF"      # 杂项符号（☀✂✉ 等）
    "\U00002B00-\U00002BFF"      # 箭头星形
    "\U0000FE00-\U0000FE0F"      # 变体选择符
    "\U0001F1E6-\U0001F1FF"      # 区域旗帜
    "]+"
)


def _strip_emoji(text: str) -> str:
    """把 emoji 去掉，顺便把多余空格收拢，避免图片里出现豆腐块。

    ★（U+2605）要留着 —— 星光值靠它显示，别被「杂项符号」那条规则顺手删了。
    """
    s = str(text or "")
    if not s:
        return s
    # 这三个要留着：★ 是星光值，♂/♀ 是公母（card 还要按它们分段着色）
    for _ch, _ph in (("★", "\ue000"), ("♂", "\ue001"), ("♀", "\ue002")):
        s = s.replace(_ch, _ph)
    s2 = _EMOJI_RE.sub("", s)
    for _ch, _ph in (("★", "\ue000"), ("♂", "\ue001"), ("♀", "\ue002")):
        s2 = s2.replace(_ph, _ch)
    # 标签行前面留的空格清一下（"  已订阅" → "已订阅"）
    s2 = re.sub(r"[ \t]{2,}", " ", s2)
    s2 = re.sub(r"^[ \t]+", "", s2, flags=re.M)
    s2 = re.sub(r"[ \t]+$", "", s2, flags=re.M)
    return s2


_PLUGIN_DIR = Path(__file__).resolve().parent
_PLUGIN_NAME = "astrbot_plugin_lk_egg"
VERSION = "2.8.10"

#: 数据来源标注（用户要求：查出结果时能看见原站）
#: 卡片上放短名（完整 URL 太长会被截断），文字版用下面带 URL 的
SOURCE_ROCO = "洛克魔法书"
SOURCE_WIKI = "biligame wiki"
SOURCE_ROCO_URL = "洛克魔法书 https://wegame.shallow.ink"
SOURCE_WIKI_URL = "biligame wiki https://wiki.biligame.com/nrc"

#: 遗传计算的公式与实测数据出处
SOURCE_BILI_GENETICS = "B站 Glacier625"


def _g2kg(g: Any) -> str:
    """克 → kg 的显示文本（4269 → "4.269"，22048 → "22.048"）。"""
    try:
        return f"{round(float(g) / 1000.0, 3):g}"
    except (TypeError, ValueError):
        return str(g)


def _cand_dirs() -> List[Path]:
    """状态文件的候选目录（按优先级）。

    三个都写、读的时候合并 —— 这样：
      · 插件升级覆盖目录（data/ 被删）→ ① 里的还在
      · 换电脑 → 每台机器各自生成，各记各的（本来就是不同环境）
      · 某个目录不可写 → 还有别的顶上
    """
    out: List[Path] = []

    # ① AstrBot 标准数据目录（插件升级不丢，平台规范）
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path
        out.append(Path(get_astrbot_data_path()) / "plugin_data" / _PLUGIN_NAME)
    except Exception:
        pass

    # ② 插件目录下的 data（__file__ 运行时定位，换电脑自动适配；
    #    不是硬编码路径，装在哪算哪）
    try:
        out.append(Path(__file__).resolve().parent / "data")
    except Exception:
        pass

    # ③ 用户目录兜底
    try:
        out.append(Path.home() / ".astrbot" / "plugin_data" / _PLUGIN_NAME)
    except Exception:
        pass

    # 去重 + 只留能建的
    seen = set()
    ok: List[Path] = []
    for d in out:
        k = str(d)
        if k in seen:
            continue
        seen.add(k)
        try:
            d.mkdir(parents=True, exist_ok=True)
            ok.append(d)
        except Exception:
            continue
    return ok or [Path.cwd() / "data" / _PLUGIN_NAME]


def _data_dir() -> Path:
    """主目录（写这里 + 其它可写目录也同步一份）。"""
    ds = _cand_dirs()
    return ds[0] if ds else Path("data") / _PLUGIN_NAME

#: 游戏角色资料缓存（等级 / 注册时间 / 家园信息），按游戏 UID 存
_ROCOM_CACHE_PATH = _data_dir() / "rocom_roles.json"



@register(
    "astrbot_plugin_lk_egg",
    "MIKU013970 & DeepSeek",
    "洛克王国查精灵蛋 · 图鉴 / 遗传 / 异色（纯本地）",
    "2.8.10",
)
class LkEggPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig = None):
        super().__init__(context)
        self.config = config or {}
        self.ranges = self._load_ranges()
        # 运行时图标仓库：包内只有 icons/index.json，
        # PNG 首次运行从 asset_url（GitHub Release 的 icons.zip）拉一次
        self.assets = None
        try:
            am = _asset_module()
            if am is not None:
                self.assets = am.AssetStore(
                    data_root=_data_dir(), plugin_dir=_PLUGIN_DIR,
                    asset_url=str(self._cfg("asset_url", "") or ""),
                    timeout=10.0,
                    logger=logger)
        except Exception as e:
            logger.warning(f"[素材] 初始化失败: {type(e).__name__}: {e}")

    # ---------------------------------------------------------------- 配置
    def _cfg(self, key: str, default: Any = None) -> Any:
        v = self.config.get(key, default)
        return default if v is None else v

    # ---------------------------------------------------------------- 生命周期
    async def initialize(self) -> None:
        # 预生成卡片放最前面：/帮助 也得快
        try:
            self._warm_task = asyncio.create_task(self._prewarm_cards())
        except Exception as e:                      # 极端情况：没有事件循环
            logger.warning(f"[出图] 预生成启动失败: {type(e).__name__}: {e}")
            self._warm_task = None
        # 网格图预生成：蛋组 / 各赛季异色这些内容基本不变，先渲好放缓存，
        # 用户发指令时直接命中（不用等 HTML 截图或 Pillow 现画）
        try:
            # 先拉图标（只拉一次，之后命中本地），拉完再预生成网格图 ——
            # 不然预生成出来的图全是问号占位
            self._grid_warm_task = asyncio.create_task(self._assets_then_prewarm())
        except Exception as e:
            logger.warning(f"[网格图] 预生成启动失败: {type(e).__name__}: {e}")
            self._grid_warm_task = None

    async def terminate(self) -> None:
        for _name in ("_warm_task", "_grid_warm_task"):
            _t = getattr(self, _name, None)
            if _t:
                _t.cancel()
                try:
                    await _t
                except (asyncio.CancelledError, BaseException):
                    pass
                setattr(self, _name, None)
        # 异步 HTTP 会话（HTML 截图下载 / 查蛋概率接口）用一次就丢，这里收个尾
        _s = getattr(self, "_http_session", None)
        if _s is not None and not _s.closed:
            await _s.close()
        self._http_session = None


    # ---------------------------------------------------------------- 图鉴区间
    #: 官方数据里缺性别比例的，这里手工补（键写蛋名，值是标准写法）。
    #: 只在原数据是「未知」或空的时候才覆盖 —— 官方以后补齐了就以官方为准。
    GENDER_OVERRIDE = {
        "云梦豚的蛋": "雄性 50% / 雌性 50%",
        "长江豚的蛋": "雄性 50% / 雌性 50%",
        "江豚的蛋": "雄性 50% / 雌性 50%",
    }

    def _apply_gender_fix(self, data: Dict[str, Any]) -> None:
        """把 GENDER_OVERRIDE 补进 ranges（就地改）。

        ranges.json 是从官方数据导出的，官方那边少数精灵没有 genderRatio
        （petBaseData.json 里就是 null），导出后就成了「未知」。
        这里兜一层，将来就算换一份新导出的 ranges.json 也不会再丢。
        """
        if not self.GENDER_OVERRIDE:
            return
        for rec in (data.get("species") or []):
            names = [str(rec.get("精灵") or ""), str(rec.get("蛋名") or "")]
            for v in (rec.get("variants") or [rec]):
                names.append(str(v.get("蛋名") or ""))
                if str(v.get("公母") or "").strip() in ("", "未知"):
                    want = next((self.GENDER_OVERRIDE[x] for x in
                                 (str(v.get("蛋名") or ""), str(rec.get("精灵") or ""))
                                 if x in self.GENDER_OVERRIDE), None)
                    if want:
                        v["公母"] = want
            if str(rec.get("公母") or "").strip() in ("", "未知"):
                want = next((self.GENDER_OVERRIDE[x] for x in names
                             if x in self.GENDER_OVERRIDE), None)
                if want:
                    rec["公母"] = want

    def _load_ranges(self) -> Dict[str, Any]:
        """读同目录 ranges.json：蛋的体重区间 / 过线值 / 蛋组 / 进化链。"""
        try:
            p = _PLUGIN_DIR / "ranges.json"
            if p.exists():
                data = json.loads(p.read_text(encoding="utf-8"))
                self._apply_gender_fix(data)
                sp = data.get("species") or []
                return {"species": {r["精灵"]: r for r in sp},
                        "alias": data.get("alias") or {},
                        "count": len(sp)}
        except Exception as e:
            logger.warning(f"[图鉴] 读取失败: {e}")
        return {"species": {}, "alias": {}, "count": 0}

    def _synth_species(self, name: str) -> Optional[Dict[str, Any]]:
        """图鉴(206 只)里没有、但官方全量表里有的精灵，临时合成一条图鉴记录。

        这样 `查询 呆呆铃` 也能出卡（组别 / 图鉴号 / 区间 / 进化链 都从官方表+chains 补）。
        """
        nm = str(name or "").strip()
        info = (self._pets_table() or {}).get(nm)
        if not info or nm in (self.ranges.get("species") or {}):
            return None
        groups = [g for g in (info.get("groups") or []) if g]
        egg = self._egg_name_of(nm)
        chain = []
        head = self._chain_map().get(nm)
        if head:
            try:
                import json as _json
                d = _json.loads((_PLUGIN_DIR / "chains.json").read_text(encoding="utf-8-sig"))
                chain = (d.get("chains") or {}).get(head) or []
            except Exception:
                chain = []
        link = " → ".join(chain) if chain else nm
        bins = self._bins_of(nm)
        # 字段尽量补齐：下游有直接用 [] 取值的地方（身高区间 / 体重区间）
        variant = {
            "形态": nm, "形态简称": "", "蛋名": egg,
            "图鉴编号": str(info.get("no") or ""), "蛋组": " / ".join(groups),
            "公母": "未知", "进化链": link, "区间数": bins,
            "身高区间": "", "体重区间": "",
            "小块头过线值": "", "小块头极限值": "",
            "大块头过线值": "", "大块头极限值": "",
        }
        return {
            "精灵": nm, "蛋名": egg, "图鉴编号": str(info.get("no") or ""),
            "蛋组": " / ".join(groups), "公母": "未知", "进化链": link,
            "形态数": 1, "同乘": bool(info.get("ride")),
            "身高区间": "", "体重区间": "",
            "height": str(info.get("height") or ""),
            "weight": str(info.get("weight") or ""),
            "variants": [variant],
        }

    def _find_species(self, q: str, strict: bool = False) -> Optional[Dict[str, Any]]:
        """精灵名 / 蛋名 / 进化链上任意名字 / 裸名字 → 记录（含多形态）。

        strict=True 时不做模糊匹配（概率接口给的是准确名字，模糊会误伤）。
        """
        q = str(q or "").strip()
        if not q:
            return None
        alias = self.ranges.get("alias") or {}
        sp = self.ranges.get("species") or {}
        if q in sp:
            return sp[q]
        if alias.get(q) in sp:
            return sp[alias[q]]
        # 去/加「蛋」再试
        for cand in (q[:-1] if q.endswith("蛋") else q + "蛋",
                     q.replace("的蛋", ""), q + "的蛋"):
            if alias.get(cand) in sp:
                return sp[alias[cand]]
            if cand in sp:
                return sp[cand]
        if strict:
            return None
        # 模糊
        for name, rec in sp.items():
            if q in name or name in q:
                return rec
        for nm, target in alias.items():
            if (q in nm or nm in q) and target in sp:
                return sp[target]

        # 官方表里有、图鉴里没有的（呆呆铃 / 跳跳铃 / 铃兰夫人 / 伊里斯 …）→ 合成一条记录
        hit = self._synth_species(q)
        if hit is not None:
            return hit

        # ---- 下面两档是给「打缩写 / 记不全名字」用的 ----
        # ① 拼音首字母：fcsm → 翡翠水母、dle → 豆粒鹅
        hit = self._match_by_initials(q)
        if hit:
            return hit
        # ② 汉字按顺序出现：翡翠母 / 水母 → 翡翠水母
        hit = self._match_by_subsequence(q)
        if hit:
            return hit
        return None


    # ---------------------------------------------------------------- 单性别
    def _species_gender(self, name: str) -> str:
        """'female' / 'male' / ''（普通可公可母）。

        数据来自 ranges.json 的「公母」字段：只有雌性（100% ♀）/ 只有雄性（100% ♂）。
        目前图鉴里只有 6 只「只有雌性」：水蓝蓝 / 乖乖鹄 / 一窝蜂 / 甜田螺 / 小夜 / 大耳帽兜。
        """
        cache = getattr(self, "_GENDER_CACHE", None)
        if cache is None:
            cache = {}
            _sp = self.ranges.get("species") or {}
            _recs = _sp.values() if isinstance(_sp, dict) else _sp
            for rec in _recs:
                if not isinstance(rec, dict):
                    continue
                gm = str(rec.get("公母") or "")
                for v in (rec.get("variants") or []):
                    gm = gm or str(v.get("公母") or "")
                tag = ("female" if ("只有雌" in gm or "100% ♀" in gm)
                       else "male" if ("只有雄" in gm or "100% ♂" in gm) else "")
                if not tag:
                    continue
                for nm in [rec.get("精灵")] + [v.get("精灵") for v in (rec.get("variants") or [])]:
                    if nm:
                        cache[str(nm)] = tag
                for v in (rec.get("variants") or []):
                    if v.get("蛋名"):
                        cache[str(v["蛋名"])] = tag
                for nm in str(rec.get("进化链") or "").split("→"):
                    nm = nm.strip()
                    if nm:
                        cache.setdefault(nm, tag)
            self._GENDER_CACHE = cache
        return cache.get(str(name or "").strip(), "")

    RIDE_MAP: Optional[Dict[str, bool]] = None

    def _tongcheng_map(self) -> Dict[str, bool]:
        """同乘特长表（tongcheng_map.json，537 只）。同乘=特长，不是「可骑乘」。"""
        if self.RIDE_MAP is None:
            self.RIDE_MAP = {}
            try:
                d = json.loads((_PLUGIN_DIR / "tongcheng_map.json").read_text(encoding="utf-8"))
                self.RIDE_MAP = {str(k): bool(v) for k, v in (d.get("同乘") or {}).items()}
            except Exception as e:                       # noqa: BLE001
                logger.warning(f"[同乘] tongcheng_map.json 读取失败: {type(e).__name__}: {e}")
        return self.RIDE_MAP

    def _tongcheng_of(self, name: Any, rec: Any = None) -> Optional[bool]:
        """同乘：先看 ranges 的「同乘」，没有再查 pets 表的 ride（v2.8.5）。

        两个数据源覆盖范围不一样：ranges 只有图鉴里那批，赛季/异色里不少精灵
        只出现在 pets.json，不给兜底的话卡片上就没有「可同乘」标签。
        """
        nm = str(name or "").strip()
        if nm in self._tongcheng_map():           # 最新 wiki 真值优先
            return self._tongcheng_map()[nm]
        if isinstance(rec, dict) and rec.get("同乘") is not None:
            return bool(rec["同乘"])
        info = (self._pets_table() or {}).get(nm) or {}
        if info.get("ride") is not None:
            return bool(info["ride"])
        r2 = (self.ranges.get("species") or {}).get(nm) or {}
        if isinstance(r2, dict) and r2.get("同乘") is not None:
            return bool(r2["同乘"])
        return None

    @staticmethod
    def _gender_word(tag: str) -> str:
        return {"female": "雌性（100% ♀）", "male": "雄性（100% ♂）"}.get(str(tag or ""), "")

    def _single_gender_mates(self, g: Any, name: str, want: str,
                             limit: int = 4) -> List[str]:
        """单性别精灵能配谁（want='male' 要父本 / 'female' 要母本）。

        只从**同蛋组**里挑，并排掉同样单性别、方向不对的精灵；
        排序按图鉴号（稳定、可复现），名字兜底。
        """
        me = g.resolve(name)
        rows = g.partners(me, "母" if want == "male" else "公", limit=80)
        out: List[str] = []
        for r in rows:
            nm = str((r.get("father") if want == "male" else r.get("mother")) or "")
            if not nm or nm == name or nm in out:
                continue
            gd = self._species_gender(nm)
            if want == "male" and gd == "female":
                continue
            if want == "female" and gd == "male":
                continue
            out.append(nm)
        out.sort(key=lambda n: (str((g.get(n) or {}).get("dex") or "ZZZ"), n))
        return out[:max(1, limit)]

    def _fix_auto_mate(self, g: Any, res: Dict[str, Any]) -> None:
        """单值输入自动补的配偶：如果这只精灵是单性别，配偶不能还是同种。"""
        a, b = res.get("a") or {}, res.get("b") or {}
        if not a or not b or str(a.get("name")) != str(b.get("name")):
            return
        sex = self._species_gender(str(a.get("name")))
        if not sex:
            return
        want = "male" if sex == "female" else "female"
        picks = self._single_gender_mates(g, str(a["name"]), want)
        if not picks:
            return
        mate = dict(b)
        mate["name"] = picks[0]
        mate["notes"] = ["自动补的配偶（同蛋组，图鉴号靠前优先）"]
        mate["gender_note"] = (f"⚠ {a['name']} 只有{self._gender_word(sex)}，不能自己配自己 → "
                               f"配偶换成同蛋组的「{picks[0]}」"
                               + (f"（也可换：{' / '.join(picks[1:])}）" if len(picks) > 1 else ""))
        if sex == "female":                 # 只有雌性的那只必须是母本（子代跟母本走）
            res["a"], res["b"] = mate, a
        else:
            res["a"], res["b"] = a, mate
        res["auto_gender"] = True

    def _fix_genetics_roles(self, g: Any, a: Dict[str, Any], b: Dict[str, Any]):
        """按性别摆正父/母。返回 (a, b, 提示行, 还能不能算)。"""
        notes: List[str] = []
        sa = self._species_gender(str(a.get("name") or ""))
        sb = self._species_gender(str(b.get("name") or ""))
        if str(a.get("name")) == str(b.get("name")) and sa:
            picks = self._single_gender_mates(
                g, str(a["name"]), "male" if sa == "female" else "female")
            notes.append(f"⚠ {a['name']} 只有{self._gender_word(sa)}，自己配不了自己")
            if picks:
                notes.append(f"　同蛋组可用的{'父本' if sa == 'female' else '母本'}："
                             + " / ".join(picks))
                notes.append(f"　例：{a['name']} 100% {picks[0]} 100%")
            return a, b, notes, False
        if sa == "female" and sb != "female":
            notes.append(f"⚠ {a['name']} 只有雌性，已把它挪到母本（父本用 {b['name']}）")
            return b, a, notes, True
        if sb == "male" and sa != "male":
            notes.append(f"⚠ {b['name']} 只有雄性，已把它挪到父本（母本用 {a['name']}）")
            return b, a, notes, True
        if sa and sa == sb:
            notes.append(f"⚠ {a['name']}、{b['name']} 都是只有"
                         f"{'雌' if sa == 'female' else '雄'}性，配不了")
            return a, b, notes, False
        return a, b, notes, True

    # ---------------------------------------------------------------- 拼音/缩写匹配
    #: 汉字 → 拼音首字母（表由 build_pinyin_initials.py 生成，纯标准库，不依赖拼音包）
    _PY_INIT: Dict[str, str] = {}
    _PY_TRIED = False

    @classmethod
    def _py_table(cls) -> Dict[str, str]:
        if cls._PY_TRIED:
            return cls._PY_INIT
        cls._PY_TRIED = True
        try:
            fp = _PLUGIN_DIR / "pinyin_initials.json"
            cls._PY_INIT = json.loads(fp.read_text(encoding="utf-8-sig"))
        except Exception as e:
            logger.warning(f"[拼音] 首字母表加载失败: {type(e).__name__}: {e}")
            cls._PY_INIT = {}
        return cls._PY_INIT

    @classmethod
    def _initials(cls, text: str) -> str:
        """汉字串 → 拼音首字母串（非汉字原样转大写）。"""
        t = cls._py_table()
        out = []
        for c in str(text or ""):
            if "\u4e00" <= c <= "\u9fff":
                out.append(t.get(c, ""))
            elif c.isalnum():
                out.append(c.upper())
        return "".join(out)

    def _all_names(self) -> List[tuple]:
        """候选池：(名字, 记录) —— 精灵名 / 形态名 / 蛋名 / 别名。"""
        sp = self.ranges.get("species") or {}
        alias = self.ranges.get("alias") or {}
        out: List[tuple] = []
        for name, rec in sp.items():
            out.append((name, rec))
            for v in rec.get("variants") or []:
                for k in ("形态", "形态简称", "蛋名"):
                    x = str(v.get(k) or "").strip()
                    if x:
                        out.append((x, rec))
        for nm, target in alias.items():
            if target in sp:
                out.append((str(nm), sp[target]))
        return out

    def _match_by_initials(self, q: str) -> Optional[Dict[str, Any]]:
        """纯字母查询按拼音首字母匹配（fcsm → 翡翠水母）。

        完全相等 100 分 > 前缀 80 > 子序列 60，同分优先名字短的。
        """
        qq = re.sub(r"[^0-9A-Za-z]", "", str(q or "")).upper()
        if not (2 <= len(qq) <= 10):
            return None
        best = None
        best_score = -1
        for name, rec in self._all_names():
            ini = self._initials(name)
            if not ini:
                continue
            if ini == qq:
                score = 100
            elif ini.startswith(qq):
                score = 80
            else:
                it = iter(ini)
                if all(ch in it for ch in qq):
                    score = 60 - max(0, len(ini) - len(qq)) // 3
                else:
                    continue
            score -= len(name) // 4          # 同等匹配下优先短的
            if score > best_score:
                best_score = score
                best = rec
        return best

    def _match_by_subsequence(self, q: str) -> Optional[Dict[str, Any]]:
        """汉字记不全时按「字符按顺序出现」匹配：翡翠母 / 水母 → 翡翠水母。"""
        s = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", str(q or ""))
        if len(s) < 2:
            return None
        best = None
        best_key = None
        for name, rec in self._all_names():
            nm = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", name)
            if len(nm) < len(s):
                continue
            it = iter(nm)
            if not all(ch in it for ch in s):
                continue
            key = (len(nm), nm)
            if best_key is None or key < best_key:
                best_key = key
                best = rec
        return best

    # ---------------------------------------------------------------- 图鉴正文
    async def _species_payload(self, rec: Dict[str, Any], query: str = ""):
        """图鉴正文 + 图片；返回 (文字版, 图片版或 None)。"""
        text = self._render_species(rec)
        png = None
        if self._image_reply_on():
            try:
                png = await asyncio.to_thread(self._species_card_cached, rec, [], query)
            except Exception as e:
                logger.warning(f"[出图] 图鉴卡失败，退回文字: {type(e).__name__}: {e}")
        return text, png

    def _species_card_cached(self, rec: Dict[str, Any],
                             items: Optional[List[Dict[str, Any]]] = None,
                             query: str = "") -> Optional[bytes]:
        """图鉴卡带缓存：同一只精灵 + 同配置重复查，直接返回上次那张。

        图鉴数据是静态的（不像行情会变），缓存非常安全。改卡片配置会自动失效。
        """
        kw = self._card_kwargs()
        _items_sig = "|".join(str((it or {}).get("key") or "") for it in (items or []))
        raw = "\x1f".join([
            str(rec.get("精灵") or ""), str(query or ""), _items_sig,
            str(kw.get("theme") or ""), str(kw.get("font_path") or ""),
            str(kw.get("width")), str(kw.get("font_size")), VERSION,
            str(self._render_sig()),
        ])
        key = hashlib.sha1(raw.encode("utf-8")).hexdigest()
        hit = _SPECIES_CACHE.get(key)
        if hit is not None:
            return hit
        png = self._species_card(rec, items, query)
        if png:
            while len(_SPECIES_CACHE) >= _SPECIES_CACHE_MAX:
                try:
                    _SPECIES_CACHE.pop(next(iter(_SPECIES_CACHE)))
                except StopIteration:
                    break
            _SPECIES_CACHE[key] = png
        return png

    async def _render_species_quoted(self, rec: Dict[str, Any]) -> str:
        """只要文字版（兼容老调用）。"""
        text, _ = await self._species_payload(rec)
        return text

    def _render_species(self, r: Dict[str, Any]) -> str:
        """渲染图鉴。默认只显示蛋；show_body=true 时追加本体（成体）数据。"""
        show_body = bool(self._cfg("show_body", False))
        variants = r.get("variants") or []
        if not variants:                      # 兼容旧结构
            variants = [r]
        n = len(variants)
        first = variants[0]
        head = (f"{r['精灵']}（{first.get('蛋名') or r.get('蛋名') or ''}）"
                f"图鉴 {first.get('图鉴编号') or r.get('图鉴编号') or ''}")
        if n > 1:
            head += f" · {n} 种形态"
        else:
            bins = first.get("区间数")
            if bins not in (None, "", 0):
                head += f" · 区间 {bins}"

        _types = self._types_of(str(r.get("精灵") or ""))
        _ride = self._tongcheng_of(r.get("精灵"), r)
        if _ride is None and isinstance(first, dict):
            _ride = self._tongcheng_of(first.get("精灵") or r.get("精灵"), first)
        lines = [head,
                 f"蛋组：{r['蛋组']}",
                 f"公母比例：{r.get('公母') or '未知'}"]
        if _ride is not None:
            lines.append(f"同乘：{'可' if _ride else '不可'}")
        if _types:
            lines.append(f"系别：{' / '.join(_types)}")
        _star, _review = self._star_review_chain_vals(str(r.get("精灵") or ""))
        if _star is not None:
            lines.append(f"星光值：★{_star}")
        if _review is not None:
            lines.append(f"回顾：{_review}")
        lines.append(f"进化链：{r['进化链']}")

        def egg_lines(v, prefix="") -> list:
            out = []
            if prefix:
                _b = v.get('区间数')
                out.append(f"{prefix}{v.get('形态') or ''}"
                           + (f" · 区间 {_b}" if _b not in (None, '', 0) else ""))
                # 多蛋精灵：蛋名和默认形态不一样时要标出来（比如鸭吉吉的「燃了鸭」）
                egg = str(v.get("蛋名") or "")
                first_egg = str((variants[0] or {}).get("蛋名") or "")
                if egg and egg != first_egg:
                    out.append(f"   蛋名：{egg}（和其它形态不同）")
                out.append(f"   蛋：{v['身高区间']} · {v['体重区间']}")
                # 异色形态来自官方蛋数据，没有「过线值」，有才打
                if v.get("小块头过线值") and v.get("大块头过线值"):
                    out.append(f"       小块头 {v['小块头过线值']} / 大块头 {v['大块头过线值']}")
            else:
                out.append(f"身高区间：{v['身高区间']}")
                out.append(f"体重区间：{v['体重区间']}")
                if v.get("小块头过线值") is not None:
                    out.append(f"小块头：过线 {v['小块头过线值']} · 极限 {v['小块头极限值']}")
                if v.get("大块头过线值") is not None:
                    out.append(f"大块头：过线 {v['大块头过线值']} · 极限 {v['大块头极限值']}")
            return out

        def body_lines(v, prefix="") -> list:
            b = v.get("本体") or {}
            if not b:
                return []
            if prefix:
                return [f"   本体：{b.get('身高区间') or '—'} · {b.get('体重区间')}",
                        f"       小块头 {b.get('小块头过线值')} / 大块头 {b.get('大块头过线值')}"]
            return ["—— 本体（成体）——",
                    f"身高区间：{b.get('身高区间') or '—'}",
                    f"体重区间：{b.get('体重区间')}",
                    f"小块头：过线 {b.get('小块头过线值')} · 极限 {b.get('小块头极限值')}",
                    f"大块头：过线 {b.get('大块头过线值')} · 极限 {b.get('大块头极限值')}"]

        if n == 1:
            lines += egg_lines(first)
            if show_body:
                lines += body_lines(first)
        else:
            for i, v in enumerate(variants, 1):
                lines += egg_lines(v, prefix=f"{i}. ")
                if show_body:
                    lines += body_lines(v, prefix=f"{i}. ")

        # ---- 孵化：普通 / 风场 / 5 倍 / 风场+5 倍
        if bool(self._cfg("hatch_time_enabled", True)):
            _ht = self._hatch_rows(r)
            for _k, _v in _ht:
                if _k:
                    lines.append(f"{_k}　{_v}")
                else:
                    # 分组标题（—— xxx ——）顶格，普通内容缩进两格
                    lines.append(str(_v) if str(_v).startswith("——") else f"　　{_v}")
        if bool(self._cfg("chain_stages_enabled", True)):
            _stages = self._chain_stage_rows(r)
            if _stages:
                lines.append("")
                lines.append("—— 全阶段体型（过线 / 极限）——")
                for item in _stages:
                    _k = item[0] if len(item) > 0 else ""
                    _v = item[1] if len(item) > 1 else ""
                    _x = item[2] if len(item) > 2 else None
                    if isinstance(_x, dict) and _x.get("boxes"):
                        for _b in _x["boxes"]:
                            lines.append(f"　　{_b[0]}：{_b[1]}")
                        continue
                    if isinstance(_x, dict) and _x.get("facts"):
                        _bits = []
                        for _ip, _val in _x["facts"]:
                            _lbl = "星光值" if "星光" in str(_ip) else ("回顾" if "回顾" in str(_ip) else "")
                            _bits.append(f"{_lbl}：★{_val}" if _lbl == "星光值" else f"{_lbl}：{_val}")
                        lines.append("　　" + "　".join(_bits))
                        continue
                    lines.append(f"{_k}　{_v}" if _k else f"　　{_v}")

        # ---- 技能不在这里：技能走独立查询「技能 呆呆铃」


        # 数据来源（文字版给完整地址）
        lines.append("")
        lines.append("—— 来源 ——")
        lines.append(f"图鉴 / 体型 / 蛋组：{SOURCE_ROCO_URL}")
        lines.append(f"星光 / 回顾等 wiki 资料：{SOURCE_WIKI_URL}")
        return "\n".join(lines)

    # ---------------------------------------------------------------- 出图
    def _stage1_path(self, name: str, form: str = "") -> Optional[str]:
        """一阶段精灵图（查蛋结果要显示一阶段，不是最终形态）。"""
        c = _card()
        if c is None:
            return None
        return c.icon_path("pet_stage1", name, form) or c.icon_path("pet", name, form)

    def _form_own_dex(self, rec: Dict[str, Any], v: Dict[str, Any]) -> str:
        """形态自己有独立图鉴号就返回那个号（= 活动专属形态），否则返回空串。

        睡铃雪影娃娃（440）、果实立方人（466）都挂在别的精灵下面，但图鉴号是独立的，
        这类形态只能活动获取、没有市售蛋区间，卡片上不该显示「区间」。
        """
        if not isinstance(v, dict):
            return ""
        form = str(v.get("形态简称") or "").strip()
        my_dex = str(v.get("图鉴编号") or "").strip()
        if not my_dex or not form:
            return ""
        # 本体（第一个非异色形态）的图鉴号才是这条记录的号
        base_dex = ""
        for x in (rec.get("variants") or []):
            if "异色" in str(x.get("蛋名") or ""):
                continue
            base_dex = str(x.get("图鉴编号") or "").strip()
            break
        if not base_dex:
            base_dex = str(rec.get("图鉴编号") or "").strip()
        return my_dex if (base_dex and my_dex != base_dex) else ""

    def _form_label(self, v: Dict[str, Any]) -> str:
        """形态显示名：有一阶段名就用它，没有（活动形态）就用形态自己的名字。"""
        s = str((v or {}).get("形态简称") or "").strip()
        if s:
            return s
        full = str((v or {}).get("形态") or "").strip()
        return re.sub(r"^.*?[（(]", "", full).rstrip("）) ").strip() or full

    def _form_sprite_path(self, rec: Dict[str, Any], v: Dict[str, Any]) -> Optional[str]:
        """形态自己有独立图鉴号 / 独立立绘时，用形态自己的图（最高形态图）。

        睡铃雪影娃娃（图鉴 440）、果实立方人（图鉴 466）这种「活动特殊形态」其实是
        最高形态那一档的立绘，出现在 大耳帽兜 / 立方人 的图鉴里时不能再用一阶段图。
        普通形态（西瓜碧玺的样子、鸭吉吉各形态…）图鉴号跟本体一样，继续走一阶段图。
        """
        c = _card()
        if c is None or not self._form_own_dex(rec, v):
            return None
        form = str(v.get("形态简称") or "").strip()
        if not form:
            return None
        name = str(rec.get("精灵") or "")
        return (c.icon_path("pet", name, form)
                or c.icon_path("pet", form)
                or c.icon_path("pet_stage1", form))

    def _card_kwargs(self) -> Dict[str, Any]:
        """把卡片相关配置整理成 card.render_card 的参数。"""
        try:
            fs = int(self._cfg("card_font_size", 18))
        except (TypeError, ValueError):
            fs = 18
        try:
            wd = int(self._cfg("card_width", 700))
        except (TypeError, ValueError):
            wd = 700
        return {
            "card_version": VERSION,
            "theme": str(self._cfg("card_theme", "") or ""),
            "font_path": str(self._cfg("card_font_path", "") or ""),
            "width": max(320, min(1200, wd)),
            "font_size": max(10, min(40, fs)),
        }

    def _image_reply_on(self) -> bool:
        """默认出图。配置关掉、或者环境里没 Pillow / 没字体，就发文字。"""
        v = self._cfg("reply_as_image", True)
        if isinstance(v, str):
            on = v.strip().lower() not in ("", "0", "false", "no", "off")
        else:
            on = bool(v)
        if not on:
            return False
        c = _card()
        return bool(c is not None and c.available())

    def _species_card(self, rec: Dict[str, Any],
                      items: Optional[List[Dict[str, Any]]] = None,
                      query: str = "") -> Optional[bytes]:
        """图鉴卡。任何异常都往上抛，由 _species_payload 退回文字。

        query 用来在多形态里挑对形态（比如查「鸭吉吉的蛋蛋」要显示「燃了鸭」）。
        """
        c = _card()
        if c is None or not c.available():
            return None
        variants = rec.get("variants") or [rec]
        v = self._pick_variant(rec, query) if query else (variants[0] if variants else {})
        eggs = self._distinct_eggs(rec)
        dex2 = v.get("图鉴编号") or rec.get("图鉴编号") or ""
        rows = self._species_rows(rec, dex2, query)
        boxes = None
        # 只有能生蛋的形态参与「区间 / 过线」这套算法；活动获取的那种（睡铃雪影娃娃）
        # 买不到蛋，身高体重和过线值都不印，也就不参与底下的彩色框判断
        _rf = [x for x in variants
               if "异色" not in str(x.get("蛋名") or "")
               and not self._form_own_dex(rec, x)]
        # 单形态，或多形态但数据全同 → 都要出彩色框
        _bsig = {(str(x.get("身高区间") or ""), str(x.get("体重区间") or ""),
                  str(x.get("区间数") or "")) for x in _rf}
        if len(_rf) <= 1 or len(_bsig) == 1:
            _bv = _rf[0] if _rf else v          # 别覆盖 v：它决定头部图标和副标题
            boxes = [
                ("小块头",
                 f"过线 {_bv.get('小块头过线值') or '—'}  极限 {_bv.get('小块头极限值') or '—'}",
                 (78, 138, 186)),
                ("大块头",
                 f"过线 {_bv.get('大块头过线值') or '—'}  极限 {_bv.get('大块头极限值') or '—'}",
                 (194, 88, 40)),
            ]
        table = None
        # 蛋的小块头 / 大块头框：插到「体重区间」行后面（留在「蛋」这一段里），
        # 不能挂在卡片末尾 —— 那样会跑到「全阶段体型」下面，看着像是最高阶段的数据。
        if boxes:
            _ins = None
            for _i, _x in enumerate(rows):
                if _x and str(_x[0]) == "体重区间":
                    _ins = _i
            if _ins is None:
                for _i, _x in enumerate(rows):
                    if _x and str(_x[0]) == "身高区间":
                        _ins = _i
            _at = (_ins + 1) if _ins is not None else len(rows)
            rows = list(rows[:_at]) + [("", "", {"boxes": boxes})] + list(rows[_at:])
            boxes = None
        _real_v = [x for x in variants
                   if "异色" not in str(x.get("蛋名") or "")
                   and not self._form_own_dex(rec, x)]
        # 副标题的图鉴号：以「能生蛋的那只」为主；形态自己是独立号就补在后面
        _base_dex = ""
        for _x in _real_v:
            _base_dex = str(_x.get("图鉴编号") or "").strip()
            if _base_dex:
                break
        _base_dex = _base_dex or str(rec.get("图鉴编号") or "").strip()
        _own = self._form_own_dex(rec, v)
        _dex_txt = _base_dex or str(v.get("图鉴编号") or "").strip()
        if _base_dex and _own and _own != _base_dex:
            _dex_txt = f"{_base_dex}（形态 {_own}）"
        # 右上角「区间 N」：取这张图鉴**主蛋**（第一个能生蛋的形态）的区间数。
        # 每个形态行里的区间数 / 过线值 / 极限值都是**它自己那颗蛋**的数据，互相不借用；
        # 睡铃雪影娃娃 / 果实立方人 这种只能活动获取的蛋没有市售区间，那行就不印区间数。
        _stage_v = next((x for x in _real_v if not self._form_own_dex(rec, x)), None)
        if _stage_v is None:
            _stage_v = _real_v[0] if _real_v else v
        bins = _stage_v.get("区间数")
        pet_name = str(rec.get("精灵") or "")
        tiles = None
        _tile_icon = int(self._card_kwargs().get("tile_icon") or 64)
        _head_icon = 0
        _real_forms = [v for v in variants
                       if "异色" not in str(v.get("蛋名") or "")]
        # 底部图标格：只给真·多形态（>=2 个非异色形态）；纯异色/单形态不出格
        if len(_real_forms) > 1:
            # 多形态：每个形态一格，格子里是「该形态的精灵图 + 该形态的蛋图」拼起来，
            # 下面写形态名和蛋名 —— 这样每个形态都看得见，不只默认那一个
            tiles = []
            _tile_icon = 140          # 多形态的格子是一张 2×2 拼图，要放大才看得清
            _head_icon = 64           # 顶部那两个（精灵+蛋）维持原大小不变
            for _v in _real_forms[:12]:
                _f = str(_v.get("形态简称") or _v.get("形态") or "")
                _pair = self._icon_grid([
                    self._form_sprite_path(rec, _v) or self._stage1_path(pet_name, _f),
                    c.icon_path("egg", str(_v.get("蛋名") or ""), _f)],
                    cell=max(60, _tile_icon // 2))
                _cap = [x for x in (_f, str(_v.get("蛋名") or "")) if x]
                tiles.append((_pair, _cap))
        elif False:      # 多蛋图标格也停用（下面不再出现任何蛋图）
            # 多种蛋：每种蛋一格，写清蛋名和它对应的形态
            tiles = []
            for egg_name, eforms in eggs:
                cap = [egg_name, f"{len(eforms)} 种形态" if eforms else ""]
                tiles.append((c.icon_path("egg", egg_name, eforms[0] if eforms else ""),
                              [x for x in cap if x]))
        return c.render_card(
            title=_strip_emoji(str(rec.get("精灵") or "")),
            subtitle=_strip_emoji(" · ".join(x for x in (
                (f"图鉴 {_dex_txt}" if _dex_txt else ""),
                ("\x01可同乘" if rec.get("同乘") else "")) if x)),
            tag=_strip_emoji(f"区间 {bins}" if bins not in (None, "", 0) else ""),
            rows=[self._clean_row(x) for x in rows],
            boxes=boxes, table=table, tiles=tiles,
            tile_icon=_tile_icon, head_icon=_head_icon,
            type_badges=self._type_badges(pet_name),
            head_icons=self._spe_icons(rec, v), **self._card_kwargs())

    @staticmethod
    def _clean_row(item) -> tuple:
        """卡片行 → render_card 的入参；带 {"boxes": ...} 的行把第三项原样传下去。"""
        a = _strip_emoji(item[0]) if len(item) > 0 else ""
        b = _strip_emoji(item[1]) if len(item) > 1 else ""
        if len(item) > 2 and isinstance(item[2], dict):
            return (a, b, item[2])
        return (a, b)

    def _type_badges(self, pet_name: str) -> List[tuple]:
        """系别球：[(图标路径, '萌系'), ...]。图标缺了就只留文字（不报错）。"""
        c = _card()
        out: List[tuple] = []
        for t in self._types_of(pet_name):
            path = c.type_icon(t) if (c is not None and hasattr(c, "type_icon")) else None
            out.append((path or "", t))
        return [x for x in out if x[1]]

    def _icon_grid(self, paths: List[str], cell: int = 74) -> Optional[str]:
        """把最多 4 张图标拼成 2×2 一张小图（渲染器每个结果只吃一个图标路径）。

        排列按要求的顺序：普通一阶段 · 普通精灵蛋 · 异色一阶段 · 异色精灵蛋。
        """
        ps = [p for p in (paths or []) if p]
        if not ps:
            return None
        if len(ps) == 1:
            return ps[0]
        try:
            from PIL import Image as _I
            canvas = _I.new("RGBA", (cell * 2, cell * 2), (0, 0, 0, 0))
            hi_dir = Path(__file__).resolve().parent / "icons" / "hi"
            for i, p in enumerate(ps[:4]):
                # 优先用高清版（icons/hi 里 256px 的原图），否则 96px 的放大就糊
                hp = hi_dir / Path(p).name
                im = _I.open(str(hp) if hp.is_file() else p).convert("RGBA")
                im.thumbnail((cell, cell), _I.LANCZOS)
                x = (i % 2) * cell + (cell - im.width) // 2
                y = (i // 2) * cell + (cell - im.height) // 2
                canvas.paste(im, (x, y), im)
            import tempfile
            fp = Path(tempfile.gettempdir()) / "lk_egg_cards" / (
                "grid-" + hashlib.md5(f"{cell}:{ps}".encode()).hexdigest()[:12] + ".png")
            fp.parent.mkdir(parents=True, exist_ok=True)
            if not fp.is_file():
                canvas.save(fp, "PNG", optimize=True)
            return str(fp)
        except Exception as e:
            logger.warning(f"[拼图] 失败: {type(e).__name__}: {e}")
            return ps[0]

    def _identify_card(self, h: float, w: float,
                       hits: Optional[List[Dict[str, Any]]] = None,
                       note: str = "") -> Optional[bytes]:
        """身高体重查蛋的结果卡。"""
        c = _card()
        if c is None or not c.available():
            return None
        if hits is None:
            try:
                hits = self._match_species(h, w)
            except Exception:
                hits = []
        payload = []
        for x in hits[:8]:
            bins = x.get("区间数")
            payload.append({
                "name": x.get("精灵"),
                "range": (f"区间 {bins}" if bins not in (None, "", 0) else ""),
                "size": self._size_of(h, w, x),
                "egg": x.get("蛋名"),
                "groups": x.get("蛋组"),
                "sex": x.get("公母"),
                "hw": f"{x.get('身高区间')} · {x.get('体重区间')}",
            })
        hits = self._merge_hits(hits)
        hs = []
        for i, x in enumerate(hits[:6], 1):
            nm = str(x.get("精灵") or "")
            bins = x.get("区间数")
            pct = x.get("pct")
            head_v = " · ".join(y for y in (
                (f"{float(pct):.1f}%" if pct is not None else ""),
                (f"区间 {bins}" if bins not in (None, "", 0) else ""),
                str(self._size_of(h, w, x))) if y)
            subs = []
            forms = [f for f in (x.get("forms") or []) if f]
            if len(forms) > 1:
                subs.append("形态 " + " / ".join(forms))
            sub = " · ".join(y for y in (
                (f"蛋名 {x.get('蛋名')}" if x.get("蛋名") else ""),
                str(x.get("蛋组") or ""), str(x.get("公母") or "")) if y)
            if sub:
                subs.append(sub)
            hw = f"{x.get('身高区间') or ''} · {x.get('体重区间') or ''}".strip(" ·")
            if hw:
                subs.append(hw)
            form0 = (forms[0] if forms else "") or str(x.get("形态简称") or "")
            # 顺序：普通一阶段 → 普通精灵蛋 → 异色一阶段 → 异色精灵蛋
            egg_nm = str(x.get("蛋名") or "")
            four = [c.icon_path("pet", nm, form0) or self._stage1_path(nm, form0),
                    c.icon_path("egg", egg_nm, form0)]
            shiny_pet = c.icon_path("shiny", nm, form0)
            if shiny_pet:
                four.append(shiny_pet)
                # 异色蛋：蛋名带「异色」的那种（活动蛋）
                if "异色" not in egg_nm:
                    disp = self._find_species(nm)
                    for en, _fs in (self._distinct_eggs(disp) if disp else []):
                        if "异色" in en:
                            four.append(c.icon_path("egg", en, form0))
                            break
                else:
                    four.append(c.icon_path("egg", egg_nm, form0))
            hs.append((self._icon_grid(four), f"{i}. {nm}", head_v, subs))
        return c.render_card(
            title="身高体重查蛋",
            subtitle=" · ".join(y for y in (
                f"身高 {h:g} cm · 体重 {w / 1000:.3f} kg", note) if y),
            rows=([("结果", "没有匹配的精灵蛋"),
                   ("", note or "可能是输入格式不对，或者这颗蛋不是图鉴里的品种")]
                  if not hs else None),
            hits=(hs or None),
            **self._card_kwargs())

    @staticmethod
    def _sanitize_png(png: bytes, max_side: int = 3000,
                      max_bytes: int = 2_500_000) -> tuple:
        """发之前重新编码一遍，返回 (字节, 后缀)。

        为什么要重编：QQ 的 highway 上传对 PNG 的 ancillary chunk / 元数据比较挑，
        偶发 `highway upload error_code=921`（分片传完了服务器还是不收）。
        用 Pillow 读进来再存一次能把这些块洗掉；顺带把超尺寸的缩到 3000px 以内，
        过大的转 JPEG —— QQ 对 JPEG 明显更宽容。
        """
        try:
            import io as _io
            from PIL import Image
            im = Image.open(_io.BytesIO(png))
            im.load()
            w, h = im.size
            scale = min(1.0, float(max_side) / float(max(w, h) or 1))
            if scale < 1.0:
                im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))),
                               Image.LANCZOS)
            if im.mode not in ("RGB", "RGBA"):
                im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
            buf = _io.BytesIO()
            im.save(buf, "PNG", optimize=True)
            out = buf.getvalue()
            if len(out) > max_bytes:
                im2 = im.convert("RGB")
                buf2 = _io.BytesIO()
                im2.save(buf2, "JPEG", quality=88, optimize=True)
                return buf2.getvalue(), ".jpg"
            return out, ".png"
        except Exception as e:                               # noqa: BLE001
            logger.warning(f"[出图] 重编码失败，按原图发: {type(e).__name__}: {e}")
            return png, ".png"

    def _temp_png(self, png: bytes, ext: str = ".png") -> str:
        """落到临时文件（协议端要按路径读），顺手清掉 1 小时前的旧图。

        清理不用每次都做：攒够 50 次再扫一遍目录，省掉每次的 glob。
        """
        import tempfile
        d = Path(tempfile.gettempdir()) / "lk_egg_cards"
        try:
            d.mkdir(parents=True, exist_ok=True)
        except Exception:
            d = Path(tempfile.gettempdir())
        global _TEMP_CLEAN_TICK
        _TEMP_CLEAN_TICK = (globals().get("_TEMP_CLEAN_TICK") or 0) + 1
        if _TEMP_CLEAN_TICK % 50 == 1:
            try:
                now = time.time()
                for f in list(d.glob("card-*.png")) + list(d.glob("card-*.jpg")):
                    if now - f.stat().st_mtime > 3600:
                        f.unlink(missing_ok=True)
            except Exception:
                pass
        # 文件名必须唯一：以前用「毫秒 + pid」，同一毫秒连出多张（网格图分页）
        # 会互相覆盖，第二页把第一页顶掉 —— 现在加序号 + 随机尾巴
        global _TEMP_PNG_SEQ
        _TEMP_PNG_SEQ = (globals().get("_TEMP_PNG_SEQ") or 0) + 1
        _ext = ext if ext in (".png", ".jpg") else ".png"
        fp = d / (f"card-{int(time.time() * 1000)}-{os.getpid() % 999:03d}"
                  f"-{_TEMP_PNG_SEQ}-{uuid.uuid4().hex[:6]}{_ext}")
        fp.write_bytes(png)
        return str(fp)

    def _result_image(self, event: Any, png: bytes, caption: str = ""):
        """把 PNG 包成 AstrBot 的结果对象，几种写法挨个试。

        caption 非空时优先用 chain 把「图 + 一行字」一起发出去。
        """
        png, _ext = self._sanitize_png(png)
        path = self._temp_png(png, _ext)
        fn = getattr(event, "image_result", None)
        if caption:
            # 图 + 文字的链式结果（出图耗时就是这么带出来的）
            try:
                from astrbot.api.message_components import Image as _Image, Plain
                img = _Image.fromFileSystem(path)
                ch = getattr(event, "chain_result", None)
                if callable(ch):
                    return ch([img, Plain(caption)])
            except Exception as e:
                logger.warning(f"[出图] 图+耗时链式发送失败: {type(e).__name__}: {e}")
        if callable(fn):
            try:
                return fn(path)
            except Exception as e:
                logger.warning(f"[出图] image_result 不可用: {type(e).__name__}: {e}")
        try:
            from astrbot.api.message_components import Image as _Image
            img = _Image.fromFileSystem(path)
            fn = getattr(event, "chain_result", None)
            if callable(fn):
                try:
                    return fn([img])
                except Exception as e:
                    logger.warning(f"[出图] chain_result 不可用: {type(e).__name__}: {e}")
            mr = getattr(event, "make_result", None)
            if callable(mr):
                r = mr()
                for meth in ("file_image", "image"):
                    m2 = getattr(r, meth, None)
                    if callable(m2):
                        try:
                            return m2(path)
                        except Exception:
                            continue
        except Exception as e:
            logger.warning(f"[出图] 组装图片结果失败: {type(e).__name__}: {e}")
        return None

    def _result_images(self, event: Any, pngs: List[bytes], caption: str = ""):
        """一次发多张图（网格图分页时用）。能链式就链式，不行只发第一张。"""
        pics = [p for p in (pngs or []) if p]
        if not pics:
            return None
        if len(pics) == 1:
            return self._result_image(event, pics[0], caption)
        try:
            from astrbot.api.message_components import Image as _Image, Plain
            paths = []
            for p in pics:
                _b, _e = self._sanitize_png(p)
                paths.append(self._temp_png(_b, _e))
            parts: List[Any] = [_Image.fromFileSystem(p) for p in paths]
            if caption:
                parts.append(Plain(caption))
            ch = getattr(event, "chain_result", None)
            if callable(ch):
                return ch(parts)
        except Exception as e:
            logger.warning(f"[出图] 多图链式发送失败: {type(e).__name__}: {e}")
        return self._result_image(event, pics[0], caption)

    async def _reply(self, event: Any, text: str, png: Optional[bytes],
                     t0: Optional[float] = None):
        """统一出口：能出图就出图，出不了就发文字。

        t0 传入指令开始处理的时间戳，就会把「出图耗时」跟着图片一起发出来
        （配置 show_timing 控制，默认开）。
        """
        if png and self._image_reply_on():
            try:
                r = self._result_image(event, png)
                if r is not None:
                    return r
            except Exception as e:
                logger.warning(f"[出图] 发图失败，退回文字: {type(e).__name__}: {e}")
        return event.plain_result(text)

    def _card_key(self, text: str, icons=None) -> str:
        """缓存键：内容 + 图标 + 影响画面的那几个配置。改配置就不会拿到旧图。"""
        kw = self._card_kwargs()
        raw = "\x1f".join([
            str(kw.get("theme") or ""),
            str(kw.get("font_path") or ""),
            str(kw.get("width")),
            str(kw.get("font_size")),
            "|".join(str(x) for x in (icons or [])),
            str(text or ""),
        ])
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()

    def _spe_icons(self, rec: Any, v: Any = None):
        """查具体精灵时标题前的图标，顺序固定：

            普通一阶段 → 普通精灵蛋 → 异色一阶段 → 异色精灵蛋

        异色那两个**只在查精灵时**出现（查蛋结果、货架、行情都不带）。
        异色宠物图来自 wiki 的 assets/pets/<id>/shiny.png；
        异色蛋图只有活动蛋才有（目前 10 只 + 龙须派那类），没有就只出 3 个。
        """
        c = _card()
        if c is None or not c.available():
            return None
        if not isinstance(v, dict) or not v:
            # 没指定形态就默认第一个形态（否则会落到"按名字"索引，
            # 而那个索引是被最后一个形态覆盖过的 —— 蹦蹦种子就错成了象牙球）
            _vs = rec.get("variants") or []
            v = _vs[0] if _vs else {}
        pet = str(v.get("精灵") or rec.get("精灵") or "")
        egg = str(v.get("蛋名") or rec.get("蛋名") or pet)
        form0 = str(v.get("形态简称") or v.get("形态") or "")
        # 多形态精灵每个形态可能各有一颗蛋（地鼠：枯水期 107012 / 储水时 107170），
        # 这里必须把形态一起传下去，否则两个形态都会拿到同一张图
        egg_path = c.icon_path("egg", egg, form0)
        # magic_egg 是通用占位白蛋：通行证精灵官方只有异色蛋、没有普通蛋，别拿它凑数
        if egg_path and Path(egg_path).stem == "magic_egg":
            egg_path = None
        # 查询单只精灵时，标题前第一张图用「一阶段」：查红绒十字显示治愈兔
        s1 = self._stage1_path(pet, form0)
        out = [s1 or self._form_sprite_path(rec, v), egg_path]
        # 异色
        try:
            _s1n = json.loads((_PLUGIN_DIR / "stage1name.json").read_text(encoding="utf-8"))
        except Exception:
            _s1n = {}
        shiny_pet = (c.icon_path("shiny", _s1n.get(pet, pet), form0)
                     or c.icon_path("shiny", pet, form0))
        if shiny_pet:
            out.append(shiny_pet)
            shiny_egg = None
            for en, _forms in self._distinct_eggs(rec):
                if "异色" in en:
                    shiny_egg = c.icon_path("egg", en, form0)
                    break
            # 图鉴记录里没有「异色××的蛋」这种形态时（新赛季那批就是这样），
            # 直接按「异色 + 蛋名」去图标库里找 —— 不然异色蛋永远不显示
            if not shiny_egg:
                shiny_egg = (c.icon_path("egg", f"异色{egg}", form0)
                             or c.icon_path("egg", f"异色{pet}的蛋", form0))
            if shiny_egg:
                out.append(shiny_egg)
        # 同一张图不重复显示：通行证精灵的「普通蛋」和「异色蛋」官方就是同一张图，
        # 归一化到 item 数字 id 再比（蛋150701 / 异色蛋150701 视为同一张）
        def _icon_key(p):
            stem = Path(p).stem
            # ⚠ 必须带上目录：新赛季的图标命名是 nrc659 / nrc659（pet 和 shiny 同名），
            # 只按文件名判断会把异色图当成重复图丢掉 —— 这就是「异色一阶段不显示」的原因
            folder = Path(p).parent.name
            mm = re.search(r"(\d{4,})", stem)
            base = mm.group(1) if mm else stem
            if folder == "shiny" or stem.startswith("shiny"):
                return "shiny-" + base
            if folder == "pet" or stem.startswith("pet"):
                return "pet-" + base
            return folder + "-" + base

        _seen = set()
        uniq = []
        for _p in out:
            if not _p:
                continue
            _k = _icon_key(_p)
            if _k in _seen:
                continue
            _seen.add(_k)
            uniq.append(_p)
        return uniq or None

    #: 奖牌简写（货架格子窄，写全称挤不下）
    MEDAL_SHORT = {
        "大块头": "大", "小不点": "小", "婉转声": "婉", "粗嗓门": "粗",
        "大块头 MAX": "大M", "小不点 MIN": "小m",
        "婉转声 MAX": "婉M", "粗嗓门 MAX": "粗M",
    }

    def _text_card(self, text: str, icons=None) -> Optional[bytes]:
        """把任意一段文字画成卡片（和查蛋同款样式）。命中缓存直接返回。"""
        c = _card()
        if c is None or not c.available():
            return None
        text = _strip_emoji(text)
        key = self._card_key(text, icons)
        hit = _CARD_CACHE.get(key)
        if hit is not None:
            return hit
        png = c.render_text_card(text, head_icons=icons, **self._card_kwargs())
        if png:
            while len(_CARD_CACHE) >= _CARD_CACHE_MAX:
                try:
                    _CARD_CACHE.pop(next(iter(_CARD_CACHE)))
                except (StopIteration, KeyError):
                    break
            _CARD_CACHE[key] = png
        return png

    async def _prewarm_cards(self) -> None:
        """开服先把常发的那几张图渲好，第一条 /帮助 不用等。

        Pillow 的 import、字体加载、首次渲染这些一次性开销全都在这里吃掉。
        """
        if not self._image_reply_on():
            return
        warm = [self.MENU] + list(self.FORMAT_HINTS.values())
        done = 0
        for txt in warm:
            try:
                await asyncio.to_thread(self._text_card, txt)
                done += 1
            except Exception as e:
                logger.warning(f"[出图] 预生成失败: {type(e).__name__}: {e}")
                return
        logger.info(f"[出图] 预生成完成：{done} 张，缓存共 {len(_CARD_CACHE)} 张")

    async def _say(self, event: Any, text: str, icons=None):
        """所有文字回复的统一出口：能出图就出图，出不了发文字。

        渲染放到线程里跑 —— 一张卡片 30 毫秒，同步画会把整个事件循环堵住。
        """
        png = None
        if self._image_reply_on():
            try:
                png = await asyncio.to_thread(self._text_card, text, icons)
            except Exception as e:
                logger.warning(f"[出图] 文字卡失败，退回文字: {type(e).__name__}: {e}")
        return await self._reply(event, text, png)

    async def _identify_reply(self, event: Any, hw):
        """身高体重查蛋的统一出口（识别卡也放到线程里画）。

        优先用公开孵蛋预测接口的实时概率：
        概率低于 identify_min_pct 的候选直接不显示，免得把「理论上在区间内、
        实际几乎不可能出」的品种列出来误导人。接口不可用时退回本地区间匹配。
        """
        h, w = float(hw[0]), float(hw[1])
        hits, note = await self._identify_hits(h, w)
        png = None
        if self._image_reply_on():
            try:
                png = await asyncio.to_thread(self._identify_card, h, w, hits, note)
            except Exception as e:
                logger.warning(f"[出图] 识别卡失败: {type(e).__name__}: {e}")
        return await self._reply(event, self._render_identify(h, w, hits, note), png)

    #: 概率接口返回的文本行：「1. 里拉鳐 [大块头] (100.0%)」
    _ID_HEAD_RE = re.compile(r"^\s*\d+\.\s*(.+?)\s*\(([\d.]+)%\)\s*$")
    _ID_TAG_RE = re.compile(r"^(.*?)\s*\[(.+?)\]\s*$")

    @classmethod
    def _parse_identify_raw(cls, text: str) -> Dict[str, Dict[str, float]]:
        """解析孵蛋预测接口的文本结果。

        文本长这样：
            【0.44/17.3460】
            可能精灵：
            1. 里拉鳐 (100.0%)
            特殊精灵：
            1. 守夜烛 [大块头] (100.0%)
        """
        out: Dict[str, Dict[str, float]] = {"top": {}, "special": {}}
        section = "top"
        for raw in str(text or "").splitlines():
            line = raw.strip()
            if not line:
                continue
            if line.startswith("特殊精灵"):
                section = "special"
                continue
            if line.startswith("可能精灵"):
                section = "top"
                continue
            if line.startswith("未找到"):
                continue
            m = cls._ID_HEAD_RE.match(line)
            if not m:
                continue
            name = m.group(1).strip()
            try:
                pct = float(m.group(2))
            except (TypeError, ValueError):
                continue
            mt = cls._ID_TAG_RE.match(name)
            if mt:
                name = mt.group(1).strip()
            if name:
                out[section][name] = max(pct, out[section].get(name, 0.0))
        return out

    #: 孵蛋预测接口（公开计算服务，不需要登录、不用 key）
    IDENTIFY_API = "https://cinene.cloud/egg/api/compute"

    async def _identify_probs(self, h: float, w: float):
        """问孵蛋预测接口要这颗蛋的**真实孵化概率**。

        接口：POST https://cinene.cloud/egg/api/compute
            {"attribute": "孵蛋预测", "data": "0.27 3.0680"}   ← 米 + 千克
            返回 {"result": "【0.27/3.0680】\n可能精灵：\n1. 呼呼猪 (69.8%)..."}

        返回 ({"top": {名字: %}, "special": {名字: %}}, 状态)：
            "ok" / "empty" / "down" / "off"
        """
        empty = {"top": {}, "special": {}}
        if not bool(self._cfg("identify_use_remote", True)):
            return empty, "off"
        if h <= 0 or w <= 0:
            return empty, "empty"
        try:
            timeout = max(2.0, float(self._cfg("identify_timeout", 10)))
        except (TypeError, ValueError):
            timeout = 10.0
        body = {
            "attribute": "孵蛋预测",
            "data": f"{float(h) / 100:.6f} {float(w) / 1000:.6f}",
        }
        text = ""
        try:
            async with aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=timeout)) as sess:
                async with sess.post(
                        self.IDENTIFY_API, json=body,
                        headers={"User-Agent": "lk-egg/1.0"}) as resp:
                    if resp.status != 200:
                        logger.warning(f"[查蛋] 预测接口 HTTP {resp.status}")
                        return empty, "down"
                    data = await resp.json(content_type=None)
            if isinstance(data, dict):
                text = str(data.get("result") or "")
        except Exception as e:
            logger.warning(f"[查蛋] 预测接口失败: {type(e).__name__}: {e}")
            return empty, "down"
        if not text:
            return empty, "down"
        res = self._parse_identify_raw(text)
        if res["top"] or res["special"]:
            return res, "ok"
        return empty, "empty"


    def _hit_from_name(self, name: str) -> Optional[Dict[str, Any]]:
        """把概率接口给的精灵名换成本地图鉴的一条候选。

        接口给的是准确名字 → 严格匹配，本地没有就跳过（别拿模糊凑）。
        """
        rec = self._find_species(name, strict=True)
        if not rec:
            return None
        v = self._pick_variant(rec, name)
        return {
            "形态": v.get("形态") or "", "形态简称": v.get("形态简称") or "",
            "精灵": rec.get("精灵"), "蛋名": v.get("蛋名") or rec.get("蛋名"),
            "身高区间": v.get("身高区间") or "", "体重区间": v.get("体重区间") or "",
            "区间数": v.get("区间数"), "蛋组": rec.get("蛋组"),
            "公母": rec.get("公母") or v.get("公母") or "未知", "area": 0,
        }

    async def _identify_hits(self, h: float, w: float):
        """身高体重 → (候选列表, 说明文案)。有实时概率就按概率来，否则退回本地匹配。"""
        local = self._match_species(h, w)
        probs, state = await self._identify_probs(h, w)
        if state == "ok":
            try:
                min_pct = float(self._cfg("identify_min_pct", 1.0))
            except (TypeError, ValueError):
                min_pct = 1.0
            out: List[Dict[str, Any]] = []
            for nm, pct in sorted((probs.get("top") or {}).items(), key=lambda kv: -kv[1]):
                if pct < min_pct:
                    continue
                item = self._hit_from_name(nm)
                if item:
                    item["pct"] = pct
                    out.append(item)
            show_special = bool(self._cfg("identify_show_special", False))
            tail = "" if min_pct <= 0 else f" · 低于 {min_pct:g}% 的已隐藏"
            if out and show_special:
                # 开关打开：普通 + 特殊一起列
                extra2: List[Dict[str, Any]] = []
                for nm, pct in sorted((probs.get("special") or {}).items(),
                                      key=lambda kv: -kv[1]):
                    if pct < min_pct:
                        continue
                    item = self._hit_from_name(nm)
                    if item:
                        item["pct"] = pct
                        item["special"] = True
                        extra2.append(item)
                if extra2:
                    return out + extra2, f"实时孵化概率（含特殊精灵）{tail}"
                return out, f"实时孵化概率{tail}"
            if out:
                return out, f"实时孵化概率{tail}"
            if not show_special:
                return [], (f"实时概率里没有超过 {min_pct:g}% 的普通蛋候选"
                            f"（特殊精灵默认不显示，可在配置里打开 identify_show_special）")
            # 普通蛋池没有 → 看「特殊精灵」
            extra: List[Dict[str, Any]] = []
            for nm, pct in sorted((probs.get("special") or {}).items(), key=lambda kv: -kv[1]):
                if pct < min_pct:
                    continue
                item = self._hit_from_name(nm)
                if item:
                    item["pct"] = pct
                    extra.append(item)
            if extra:
                tail = "" if min_pct <= 0 else f" · 低于 {min_pct:g}% 的已隐藏"
                return extra, f"特殊精灵（不在普通蛋池）· 实时概率{tail}"
            return [], f"实时概率里没有超过 {min_pct:g}% 的候选"
        if state == "empty":
            return [], "接口没找到匹配的精灵（也可能刚好卡在区间边界，比如正好等于上限）"
        if state == "off":
            return local, "按本地区间匹配（实时概率已在配置里关闭）"
        return local, "概率接口不可用，下面是本地区间匹配（可能含低概率品种）"

    # ---------------------------------------------------------------- 身高/体重 查蛋
    def _parse_hw(self, text: str):
        """'34/3.617'、'34 3.617'、'0.34 3.617'、'34cm 3.617kg' → (34.0, 3617.0)

        分隔符用 / 空格 逗号 x 都行；带单位（cm / m / kg / g / 克）也认，
        甚至「44cm19.8kg」这种不加空格的写法。
        身高小于 4 的一律按「米」算（游戏里显示的就是 0.32 这种），×100 转成厘米；
        图鉴里最矮的蛋是 4 cm，所以这个阈值不会误伤。
        体重带小数点或 <100 按 kg，否则按克。
        """
        import re as _re
        s = str(text or "").strip()
        if not s:
            return None
        # 把单位统一去掉，但记住身高是不是「米」
        h_is_m = False
        m_h = _re.search(r"(\d+(?:\.\d+)?)\s*(m|cm|厘米|米)", s, _re.I)
        if m_h:
            h_is_m = m_h.group(2).lower() in ("m", "米")
        s = _re.sub(r"\s*(cm|m|kg|g|克|厘米|米|千克|公斤)\s*", " ", s, flags=_re.I)
        s = s.replace("／", "/").strip()
        m = _re.match(r"^\s*(\d+(?:\.\d+)?)\s*[/\s,，、x×*]?\s*(\d+(?:\.\d+)?)\s*$", s, _re.I)
        if not m:
            return None
        h = float(m.group(1))
        if h_is_m or h < 4:            # 游戏里给的是米
            h *= 100
        w_raw = float(m.group(2))
        # 带小数点 或 <100 当成 kg，否则当克
        if "." in m.group(2) or w_raw < 100:
            w = w_raw * 1000
        else:
            w = w_raw
        if not (1 <= h <= 400) or not (1 <= w <= 500000):
            return None
        return h, w

    def _match_species(self, h: float, w: float, limit: int = 8):
        """在 ranges.json 里找身高体重都落在区间内的形态"""
        out = []
        sp = self.ranges.get("species") or {}
        for rec in (sp.values() if isinstance(sp, dict) else sp):
            for v in (rec.get("variants") or [rec]):
                try:
                    hl, hh = [float(x) for x in
                              v["身高区间"].replace(" cm", "").split("~")]
                    wl, wh = [float(x) * 1000 for x in
                              v["体重区间"].replace(" kg", "").split("~")]
                except Exception:
                    continue
                if not (hl <= h <= hh and wl <= w <= wh):
                    continue
                # 位置（0=下限 1=上限）
                hp = (h - hl) / (hh - hl) if hh > hl else 0.5
                wp = (w - wl) / (wh - wl) if wh > wl else 0.5
                out.append({
                    "形态": v.get("形态") or "",
                    "形态简称": v.get("形态简称") or "",
                    "area": (hh - hl) * (wh - wl) / 1000,
                    "公母": rec.get("公母") or v.get("公母") or "未知",
                    "精灵": rec.get("精灵"), "蛋名": v.get("蛋名"),
                    "身高区间": v["身高区间"], "体重区间": v["体重区间"],
                    "区间数": v.get("区间数"), "蛋组": rec.get("蛋组"),
                    "hp": hp, "wp": wp,
                })
        # 排序：区间越窄越像（面积小的优先），其次越靠中间越可能
        out.sort(key=lambda x: (x["area"], abs(x["hp"] - 0.5) + abs(x["wp"] - 0.5)))
        return out[:limit]

    def _size_of(self, h: float, w: float, rec) -> str:
        """这颗蛋相对该形态是大块头 / 小块头 / 普通"""
        wl, wh = [float(x) * 1000 for x in rec["体重区间"].replace(" kg", "").split("~")]
        sl = round((wl * 98 + wh * 2) / 100)
        bl = round((wl * 2 + wh * 98) / 100)
        if w >= bl:
            return f"大块头（≥{bl / 1000:.3f}kg）"
        if w <= sl:
            return f"小块头（≤{sl / 1000:.3f}kg）"
        return "普通体型"

    def _render_identify(self, h: float, w: float,
                         hits: Optional[List[Dict[str, Any]]] = None,
                         note: str = "") -> str:
        if hits is None:
            hits = self._match_species(h, w)
        head = f"身高 {h:g} cm · 体重 {w / 1000:.3f} kg"
        if not hits:
            return (f"{head}\n没有匹配的精灵蛋。\n"
                    f"※ {note or '可能是输入格式不对，或者这颗蛋不是图鉴里的品种'}")
        lines = [head, f"可能孵出（{len(hits)} 种）："]
        for i, x in enumerate(self._merge_hits(hits), 1):
            size = self._size_of(h, w, x)
            bins = x.get("区间数")
            bits = []
            pct = x.get("pct")
            if pct is not None:
                bits.append(f"{float(pct):.1f}%")
            if bins not in (None, "", 0):
                bits.append(f"区间 {bins}")
            bits.append(size)
            forms = [f for f in (x.get("forms") or []) if f]
            if len(forms) > 1:
                bits.append("形态 " + " / ".join(forms))
            if x.get("special"):
                bits.append("特殊")
            lines.append(f"{i}. {x['精灵']} · " + " · ".join(bits))
            lines.append(f"   蛋名 {x['蛋名']} · 蛋组 {x['蛋组']} · {x.get('公母') or '未知'}")
            lines.append(f"   身高 {x['身高区间']} · 体重 {x['体重区间']}")
        if note:
            lines.append(f"※ {note}")
        return "\n".join(lines)

    # ---------------------------------------------------------------- 指令：异色（按赛季 + 蛋组）
    #: 赛季表：{"season": {精灵: "S5"}, "detail": {...}}（build_seasons.py 生成）
    _SEASONS: Optional[Dict[str, Any]] = None

    @classmethod
    def _season_table(cls) -> Dict[str, Any]:
        if cls._SEASONS is not None:
            return cls._SEASONS
        try:
            fp = _PLUGIN_DIR / "seasons.json"
            cls._SEASONS = json.loads(fp.read_text(encoding="utf-8-sig"))
        except Exception as e:
            logger.warning(f"[赛季] seasons.json 加载失败: {type(e).__name__}: {e}")
            cls._SEASONS = {"season": {}, "detail": {}}
        return cls._SEASONS

    def _season_of(self, name: str) -> str:
        t = self._season_table()
        return str((t.get("season") or {}).get(name) or "")

    #: 赛季花名册：{"S4": {名字: {pet_id, has_shiny, groups, no}}}（build_season_roster.py 生成）
    _ROSTER: Optional[Dict[str, Any]] = None

    @classmethod
    def _roster_table(cls) -> Dict[str, Any]:
        if cls._ROSTER is not None:
            return cls._ROSTER
        try:
            fp = _PLUGIN_DIR / "season_roster.json"
            cls._ROSTER = json.loads(fp.read_text(encoding="utf-8-sig"))
        except Exception as e:
            logger.warning(f"[赛季] season_roster.json 加载失败: {type(e).__name__}: {e}")
            cls._ROSTER = {}
        return cls._ROSTER

    #: 官方异色记录本：{"seasons":[{id,name,pets,eggs}], "pets":[{name,season,stage,types,number}]}
    _SHINY_BOOK: Optional[Dict[str, Any]] = None

    @classmethod
    def _shiny_book(cls) -> Dict[str, Any]:
        if cls._SHINY_BOOK is not None:
            return cls._SHINY_BOOK
        out: Dict[str, Any] = {"seasons": [], "pets": []}
        try:
            fp = _PLUGIN_DIR / "shiny_book.json"
            if fp.is_file():
                d = json.loads(fp.read_text(encoding="utf-8-sig"))
                out["seasons"] = d.get("seasons") or []
                out["pets"] = d.get("pets") or []
        except Exception as e:
            logger.warning(f"[异色记录本] shiny_book.json 读取失败: {type(e).__name__}: {e}")
        cls._SHINY_BOOK = out
        return out

    def _book_seasons(self) -> List[Dict[str, Any]]:
        """[{"id":"none","name":"常驻","pets":19}, {"id":"S1","name":"暗夜拾光",…}]"""
        return [s for s in (self._shiny_book().get("seasons") or []) if isinstance(s, dict)]

    def _book_season_name(self, sid: str) -> str:
        """S5 → 圣龙宝藏；none → 常驻"""
        for s in self._book_seasons():
            if str(s.get("id")) == str(sid):
                return str(s.get("name") or "")
        return ""

    _BOOK_BY_NAME: Optional[Dict[str, Dict[str, Any]]] = None

    def _book_by_name(self) -> Dict[str, Dict[str, Any]]:
        """异色记录本：名字 → 条目（查常驻/奇遇用）。"""
        cls = type(self)
        if cls._BOOK_BY_NAME is not None:
            return cls._BOOK_BY_NAME
        out: Dict[str, Dict[str, Any]] = {}
        for r in (self._shiny_book().get("pets") or []):
            nm = str((r or {}).get("name") or "")
            if nm and nm not in out:
                out[nm] = r
        cls._BOOK_BY_NAME = out
        return out

    #: 特殊精灵果实（活动 / 特殊途径的果实，不算在赛季常驻里）。配置 grid_special_pets 可覆盖
    SPECIAL_PETS: tuple = ("云梦豚", "长江豚", "火红尾", "雅丹鬃")

    def _special_pets(self) -> set:
        raw = str(self._cfg("grid_special_pets", "") or "")
        names = [x.strip() for x in re.split(r"[,，、/\s]+", raw) if x.strip()]
        return set(names) if names else set(self.SPECIAL_PETS)

    def _book_rows(self, season: str = "") -> List[Dict[str, Any]]:
        """名单行：**以官方全量表的 season_id + has_shiny 为准**，记录本只提供赛季名。

        之前直接信记录本的 "season"，结果把官方标成 S5 的精灵（锤头鹳 / 小翼龙 / 伊雷龙 …）
        当成「常驻」，S1~S5 也出现过季节不符。现在：
          · 常驻 = 官方 season_id 0 且有异色
          · S1~S5 = 官方 season_id 对应且 has_shiny
          · 特殊精灵果实（云梦豚 / 火红尾 …）不算常驻
          · 记录本里有、官方表里没有的名字，才回退用记录本的赛季
        """
        pets = self._pets_table()
        book = self._book_by_name()
        cmap = self._chain_map()
        special = self._special_pets()
        want = str(season or "").strip().upper()
        if want in ("S0", "NONE", "常驻"):
            want = "S0"

        out: List[Dict[str, Any]] = []
        seen = set()

        def sid_of(info: Dict[str, Any]) -> str:
            try:
                n = int(info.get("season") or 0)
            except (TypeError, ValueError):
                n = 0
            return f"S{n}" if n >= 1 else "S0"

        for nm, info in pets.items():
            seen.add(nm)                     # 官方表里出现过的名字，一律不再走记录本兜底
            if not info.get("has_shiny"):
                continue
            if nm in special or (cmap.get(nm) in special):
                continue
            sid = sid_of(info)
            if want and sid != want:
                continue
            out.append(self._row_of(nm, sid, info))

        # 官方表里没有的名字（老数据才有的），回退用记录本的赛季
        for nm, rec in book.items():
            if nm in seen or nm in special:
                continue
            sid = str(rec.get("season") or "none")
            sid = "S0" if sid in ("none", "S0") else sid
            if want and sid != want:
                continue
            out.append(self._row_of(nm, sid, {}))
        return out

    def _egg_name_of(self, name: str) -> str:
        """这只精灵那颗蛋叫什么：自己有 → 进化链一阶段有 → 名字+的蛋。"""
        sp = self.ranges.get("species") or {}
        nm = str(name or "").strip()
        rec = sp.get(nm) or {}
        egg = str(rec.get("蛋名") or "").strip()
        if egg:
            return egg
        head = self._chain_map().get(nm)
        for cand in (head, nm):
            if not cand:
                continue
            e2 = str((sp.get(cand) or {}).get("蛋名") or "").strip()
            if e2:
                return e2
        return f"{head or nm}的蛋"

    def _row_of(self, nm: str, sid: str, info: Dict[str, Any]) -> Dict[str, Any]:
        """造一条名单行（蛋组 / 同乘 / 蛋名 都按名字补）。"""
        sp = self.ranges.get("species") or {}
        rec = sp.get(nm) or {}
        groups = [g for g in (info.get("groups") or []) if g]
        ride = info.get("ride")
        if ride is None and rec.get("同乘") is not None:
            ride = bool(rec.get("同乘"))
        try:
            stage = int(info.get("stage") or rec.get("形态数") or 0)
        except (TypeError, ValueError):
            stage = 0
        return {
            "season": sid,
            "name": nm,
            "group": " / ".join(groups) or "未分组",
            "groups": groups,
            "marks": ["异色", "异色蛋"],
            "leader": stage >= 4 or bool((self._book_by_name().get(nm) or {}).get("leader")),
            "ride": ride,
            "no": str(info.get("no") or (self._book_by_name().get(nm) or {}).get("number") or ""),
            "stage": stage,
            "egg": self._egg_name_of(nm),
        }

    def _shiny_report(self, season: str = "") -> str:
        """异色名单的文字版（出图失败时兜底），和网格图同一份数据（官方异色记录本）。"""
        if season and season != "S0":
            rows_res, rows_enc = [], self._book_rows(season)
        elif season == "S0":
            rows_res, rows_enc = self._book_rows("S0"), []
        else:
            rows_res = self._book_rows("S0")
            rows_enc = [r for r in self._book_rows("") if r.get("season") != "S0"]
        if not rows_res and not rows_enc:
            return (f"{season} 没有登记到异色精灵" if season
                    else "没有登记到异色精灵（shiny_book.json 里没数据）")

        label = self._season_label(season)
        lines = [f"✨ 异色精灵 · {label} · 常驻 {len(rows_res)} + 奇遇 {len(rows_enc)}"]

        def dump(title: str, rows: List[Dict[str, Any]]) -> None:
            if not rows:
                return
            grouped: Dict[str, List[str]] = {}
            for r in rows:
                disp = str(r.get("name") or "")
                if r.get("leader"):
                    disp += "（首领化）"
                grouped.setdefault(str(r.get("group") or "未分组"), []).append(disp)
            lines.append("")
            lines.append(f"—————— {title} · {len(rows)} 只 ——————")
            for g in sorted(grouped, key=lambda x: (-len(grouped[x]), x)):
                items = grouped[g]
                lines.append(f"【{g}】{len(items)} 只")
                buf = "、".join(items)
                if len(buf) <= 110:
                    lines.append("  " + buf)
                else:
                    half = (len(items) + 1) // 2
                    lines.append("  " + "、".join(items[:half]))
                    lines.append("  " + "、".join(items[half:]))

        dump("常驻（S0）", rows_res)
        dump(f"奇遇（{season or 'S1~S5'}）", rows_enc)
        lines.append("")
        lines.append("名单：官方异色记录本 · 图标：wiki")
        lines.append("用法：异色 / 异色 s5 / s3 异色 / 异色 s5 2（翻页） / 异色 s5 文字")
        return "\n".join(lines)

    # ---------------------------------------------------------------- 网格图
    #: 赛季名（网格图大字旁边的副标题）。配置 grid_season_titles 可以逐行补
    SEASON_TITLE = {"S0": "常驻", "S5": "圣龙宝藏"}

    def _season_titles(self) -> Dict[str, str]:
        out = dict(self.SEASON_TITLE)
        for line in str(self._cfg("grid_season_titles", "") or "").splitlines():
            line = line.strip()
            if not line:
                continue
            for sep in ("=", "＝", ":", "："):
                if sep in line:
                    k, _, v = line.partition(sep)
                    k, v = k.strip().upper(), v.strip()
                    if k and v:
                        out[k] = v
                    break
        return out

    def _season_label(self, season: str) -> str:
        """S5 → 'S5 · 圣龙宝藏'（赛季名优先取官方异色记录本）。"""
        s = str(season or "").strip().upper()
        if not s:
            return "全部赛季"
        if s == "S0":
            return "常驻（S0）"
        t = self._book_season_name(s) or self._season_titles().get(s) or ""
        return f"{s} · {t}" if t else s

    def _int_cfg(self, key: str, default: int, lo: int, hi: int) -> int:
        try:
            v = int(float(self._cfg(key, default)))
        except (TypeError, ValueError):
            v = default
        return max(lo, min(hi, v))

    def _grid_enabled(self) -> bool:
        v = self._cfg("grid_enabled", True)
        if isinstance(v, str):
            return v.strip().lower() not in ("", "0", "false", "no", "off")
        return bool(v)

    def _grid_engine(self) -> str:
        """auto（先 HTML 再 Pillow）| html | pillow"""
        s = str(self._cfg("grid_engine", "auto") or "auto").strip().lower()
        return s if s in ("auto", "html", "pillow") else "auto"

    def _grid_theme_text(self) -> str:
        return "\n".join(x for x in (
            str(self._cfg("card_theme", "") or ""),
            str(self._cfg("grid_theme", "") or "")) if x)

    def _grid_sort_key(self, r: Dict[str, Any]):
        """同赛季内按蛋组聚在一起，组内按图鉴号 —— 图上颜色成片，好看也好找。"""
        try:
            n = int(re.sub(r"\D", "", str(r.get("no") or "")) or 0)
        except (TypeError, ValueError):
            n = 0
        return (str(r.get("season") or ""), str(r.get("group") or ""), n,
                str(r.get("name") or ""))

    #: 名字 / 形态名 → 进化链首段（一阶段名）。来自图鉴的「进化链」字段
    _CHAIN_MAP: Optional[Dict[str, str]] = None

    @classmethod
    def _chain_map_clear(cls) -> None:
        cls._CHAIN_MAP = None

    def _chain_map(self) -> Dict[str, str]:
        """名字 / 形态名 → 进化链首段（=`一阶段` 那只的名字）。

        图鉴里 `进化链` 的写法是 `地银链 → 地底银鳞 → 地绡银龙`，
        二阶段 / 三阶段（地底银鳞、地绡银龙）本身不单独收进图鉴，只有链上出现，
        所以整条链都要能从这串字里认出来。括号里的形态名去掉括号再登记一次。
        """
        cls = type(self)
        if cls._CHAIN_MAP is not None:
            return cls._CHAIN_MAP
        out: Dict[str, str] = {}
        for nm, rec in (self.ranges.get("species") or {}).items():
            chain = str(rec.get("进化链") or "").strip()
            if not chain:
                continue
            parts = [x.strip() for x in re.split(r"[→>]|/|、", chain) if x.strip()]
            if not parts:
                continue
            head = re.sub(r"[（(].*?[)）]", "", parts[0]).strip() or nm
            base = re.sub(r"[（(].*?[)）]", "", nm).strip() or nm
            out.setdefault(base, head)
            out.setdefault(nm, head)
            for tk in parts:
                t = re.sub(r"[（(].*?[)）]", "", tk).strip()
                if t:
                    out.setdefault(t, head)
        # chains.json：wiki 精灵页「进化」块里抓的链（覆盖 ranges.json 没有的新精灵，
        # 比如 缇塔 → 声波缇塔、地银链 → 地底银鳞 → 地绡银龙）
        try:
            fp = _PLUGIN_DIR / "chains.json"
            if fp.is_file():
                d = json.loads(fp.read_text(encoding="utf-8-sig"))
                for nm, head in (d.get("members") or {}).items():
                    if nm and head:
                        # wiki 的进化块最全，直接覆盖（ranges 里有「长江豚→长江豚」这种自环）
                        out[str(nm)] = str(head)
        except Exception as e:
            logger.warning(f"[进化链] chains.json 读取失败: {type(e).__name__}: {e}")
        cls._CHAIN_MAP = out
        return out

    def _shiny_grid_groups(self, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """把「同一只精灵的多个形态 / 多个进化阶段」并成一条。

        花名册是一行一个名字，所以同一只精灵会被拆成好几行：
          · 同一个图鉴号的形态   伊兰亚龙 / 伊兰龙 都是 204；月亮砣 / 满月砣 都是 238
          · 一条进化链的各个阶段 地银链 → 地底银鳞 → 地绡银龙（471/472/473）
        这两种都算同一只，并成一张卡：**只显示第一阶段**那一只。

        代表名取「一阶段」：进化链首段 > stage 最小 > 图鉴里有记录 > 花名册原顺序。
        """
        items = [r for r in (rows or []) if str(r.get("name") or "").strip()]
        if not items:
            return []
        cmap = self._chain_map()
        sp = self.ranges.get("species") or {}
        # 用「行下标」做并查集：不同赛季可以同名不同只（缇塔 S0 是 464 号、S5 是 229 号），
        # 按名字做键会把它们错并成一只
        parent: Dict[int, int] = {i: i for i in range(len(items))}

        def find(x: int) -> int:
            root = x
            while parent.get(root, root) != root:
                root = parent[root]
            while parent.get(x, x) != x:      # 路径压缩
                nxt = parent[x]
                parent[x] = root
                x = nxt
            return root

        def union(a: int, b: int) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

        # ① 同一赛季 + 同一个图鉴号 = 同一只的形态
        by_dex: Dict[tuple, List[int]] = {}
        for i, r in enumerate(items):
            no = str(r.get("no") or "").strip()
            if no:
                by_dex.setdefault((str(r.get("season") or ""), no), []).append(i)
        for idxs in by_dex.values():
            for i in idxs[1:]:
                union(idxs[0], i)
        # ② 同一赛季 + 同一条进化链 = 同一只的不同阶段
        by_chain: Dict[tuple, List[int]] = {}
        for i, r in enumerate(items):
            head = cmap.get(str(r.get("name")))
            if head:
                by_chain.setdefault((str(r.get("season") or ""), head), []).append(i)
        for idxs in by_chain.values():
            for i in idxs[1:]:
                union(idxs[0], i)

        order = {i: i for i in range(len(items))}
        buckets: Dict[int, List[Dict[str, Any]]] = {}
        for i, r in enumerate(items):
            buckets.setdefault(find(i), []).append(r)

        out: List[Dict[str, Any]] = []
        for members in buckets.values():
            def rank(r: Dict[str, Any]):
                nm = str(r.get("name") or "")
                head = cmap.get(nm)
                base = re.sub(r"[（(].*?[)）]", "", nm).strip() or nm
                return (0 if (head and head == base) else 1,      # 链首（一阶段）
                        int(r.get("stage") or 9),                 # 阶段越小越靠前
                        0 if nm in sp else 1,                     # 图鉴里有记录优先
                        order.get(nm, 0))                         # 花名册原顺序
            rep = sorted(members, key=rank)[0]
            nm = str(rep.get("name") or "")          # 链首（一阶段）：蛋名/区间按它取
            _chains = self._chains_json()
            _head = cmap.get(nm)
            _chain = _chains.get(_head or nm) or [nm]
            display = str(_chain[-1] or nm)          # 链尾（最高阶段）：卡片显示/立绘/星光按它取
            marks: List[str] = []
            for r in members:
                for k in (r.get("marks") or []):
                    if k not in marks:
                        marks.append(k)
            rec = sp.get(nm) or {}
            # 蛋名 / 同乘 只认一阶段那只（二三阶段不下蛋）
            egg = str(rec.get("蛋名") or "")
            # 同乘：**按卡片显示的那只（最高阶段）**取，其次才看链首/其它阶段。
            #   伊雷龙「暂未配置骑乘」但伊兰龙可骑乘，卡上写的是伊兰龙 → 应该标可同乘。
            ride = None
            for _nm_try in ([display] + [str(r.get("name") or "") for r in members]
                            + [nm]):
                if not _nm_try:
                    continue
                ride = self._tongcheng_of(_nm_try, sp.get(_nm_try))
                if ride is not None:
                    break
            for r in members:
                rc = sp.get(str(r.get("name") or "")) or {}
                if not egg and rc.get("蛋名"):
                    egg = str(rc["蛋名"])
            if not egg:
                egg = f"{nm}的蛋"
            groups: List[str] = []
            for r in members:
                for x in (r.get("groups") or []):
                    if x and x not in groups:
                        groups.append(x)
            no = str(rep.get("no") or "")
            if not no:
                for r in members:
                    if str(r.get("no") or ""):
                        no = str(r["no"])
                        break
            _dinfo = self._pets_table().get(display) or {}
            disp_no = str(_dinfo.get("no") or "").strip()
            out.append({
                "name": display,
                "head": nm,
                "no": disp_no or no,
                "groups": groups,
                "group": str(rep.get("group") or ""),
                "marks": marks,
                "leader": any(bool(r.get("leader")) for r in members),
                "ride": ride,
                "egg": egg,
                "members": [str(r.get("name") or "") for r in members],
                "season": str(rep.get("season") or ""),
            })
        return out

    def _grid_avatar_mode(self) -> str:
        """头像用哪个图：stage1（一阶段，默认）| shiny（异色立绘）"""
        s = str(self._cfg("grid_avatar", "stage1") or "stage1").strip().lower()
        if s == "own":          # 旧值兼容：v2.5.1~2.5.4 的 own 现在统一回到一阶段
            s = "stage1"
        return s if s in ("stage1", "shiny") else "stage1"

    def _grid_ride_mode(self) -> str:
        """同乘怎么标：yes（只标可同乘，默认）| both（可/不可都标）| off（不标）"""
        s = str(self._cfg("grid_show_ride", "yes") or "yes").strip().lower()
        return s if s in ("both", "yes", "off") else "yes"

    #: 系别表：{"colors": {系: {tone, accent}}, "pets": {名字: [系…]}}（tools/pull_wiki_elements.py 生成）
    _ELEMENTS: Optional[Dict[str, Any]] = None

    @classmethod
    def _elements_table(cls) -> Dict[str, Any]:
        if cls._ELEMENTS is not None:
            return cls._ELEMENTS
        out: Dict[str, Any] = {"colors": {}, "pets": {}, "chain": {}}
        try:
            fp = _PLUGIN_DIR / "elements.json"
            if fp.is_file():
                d = json.loads(fp.read_text(encoding="utf-8-sig"))
                for k in ("colors", "pets", "chain"):
                    out[k] = d.get(k) or {}
        except Exception as e:
            logger.warning(f"[系别] elements.json 读取失败: {type(e).__name__}: {e}")
        cls._ELEMENTS = out
        return out

    def _elem_types(self, name: str) -> List[str]:
        """精灵名 → 系别列表。

        **优先用 pets 表**：同名多条时 `_pets_table()` 已经按
        「有异色 → 正式赛季 → 有蛋组 → pet_id」排过序，能取到正确那条。

        elements.json 是按名字存的，遇到重名只会留一条 —— 比如「缇塔」有
        NO.229（机械）和 NO.464（机械/武）两个，elements.json 存的是 464 那条，
        结果查机械组时这只 229 也被标成了「机械/武」。
        """
        nm = str(name or "").strip()
        if not nm:
            return []
        # 先试 pets 表（权威，重名已排序）
        try:
            _got = self._types_of(nm)
            if _got:
                return [x[:-1] if x.endswith("系") else x for x in _got]
        except Exception:                                     # noqa: BLE001
            pass
        t = self._elements_table()
        pets = t.get("pets") or {}
        got = pets.get(nm)
        if got:
            return list(got)
        head = self._chain_map().get(nm)
        for alt in (head, (self._elements_table().get("chain") or {}).get(nm)):
            if not alt:
                continue
            if isinstance(alt, str) and pets.get(alt):
                return list(pets[alt])
            if isinstance(alt, list) and alt:
                return list(alt)
        return []

    @staticmethod
    def _elem_label(types: List[str]) -> str:
        """['龙系','翼系'] → '龙/翼'；['火系'] → '火系'。"""
        names = [str(x).replace("系", "").strip() for x in (types or [])[:2] if x]
        names = [x for x in names if x]
        if not names:
            return ""
        return names[0] + "系" if len(names) == 1 else "/".join(names)

    @staticmethod
    def _elem_key(cols: Dict[str, Any], t: str) -> Dict[str, Any]:
        """系别配色表的键两种写法都认：官方接口给「龙」，wiki CSS 给「龙系」。"""
        s = str(t or "").strip()
        if not s:
            return {}
        return (cols.get(s) or cols.get(s + "系")
                or cols.get(s[:-1] if s.endswith("系") else s) or {})

    def _elem_color(self, types: List[str]) -> str:
        """系别主色（wiki 官方 CSS 里的 --sd-class-accent）。"""
        cols = self._elements_table().get("colors") or {}
        for t in (types or []):
            c = self._elem_key(cols, t)
            if c.get("accent"):
                return str(c["accent"])
        return ""

    def _elem_tone(self, types: List[str]) -> str:
        cols = self._elements_table().get("colors") or {}
        for t in (types or []):
            c = self._elem_key(cols, t)
            if c.get("tone"):
                return str(c["tone"])
        return ""

    def _grid_elem_tint(self) -> float:
        """系别色占卡片底色的比例：1=满色，0=纯白。默认 0.80（淡淡一层系别色）。"""
        try:
            v = float(self._cfg("grid_elem_tint", 0.62))
        except (TypeError, ValueError):
            v = 0.62
        return max(0.0, min(1.0, v))

    @staticmethod
    def _mix_hex(hex_color: str, ratio: float, base: str = "#FFFFFF") -> str:
        """把 hex_color 按 ratio 混进 base（ratio 越大越接近 hex_color）。"""
        def rgb(s: str):
            s = str(s or "").strip().lstrip("#")
            if len(s) != 6:
                return None
            try:
                return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))
            except ValueError:
                return None
        a, b = rgb(hex_color), rgb(base)
        if not a or not b:
            return ""
        t = max(0.0, min(1.0, float(ratio)))
        return "#%02X%02X%02X" % tuple(int(round(a[i] * t + b[i] * (1 - t))) for i in range(3))

    _BINS_TABLE: Optional[Dict[str, int]] = None

    @classmethod
    def _bins_table(cls) -> Dict[str, int]:
        """bins.json：精灵名 / 形态名 / 蛋名 → 区间数（tools/build_bins.py 生成）。"""
        if cls._BINS_TABLE is not None:
            return cls._BINS_TABLE
        out: Dict[str, int] = {}
        try:
            fp = _PLUGIN_DIR / "bins.json"
            if fp.is_file():
                d = json.loads(fp.read_text(encoding="utf-8-sig"))
                import re as _re
                zw = _re.compile("[\u200b\u200c\u200d\u200e\u200f\ufeff]")
                for k, v in (d.get("bins") or {}).items():
                    k = zw.sub("", str(k)).strip()
                    try:
                        out[k] = int(v)
                    except (TypeError, ValueError):
                        pass
        except Exception as e:
            logger.warning(f"[区间] bins.json 读取失败: {type(e).__name__}: {e}")
        cls._BINS_TABLE = out
        return out

    def _bins_of(self, name: str) -> Optional[int]:
        """这只精灵（一阶段那颗蛋）的区间数。

        图鉴里有一批精灵是**按蛋名收的**（玳龟 → 「玳龟的蛋」、星星眼 → 「星星眼的蛋」），
        直接按精灵名查会落空，导致卡片上没区间。这里把几种写法都试一遍。
        """
        sp = self.ranges.get("species") or {}
        alias = self.ranges.get("alias") or {}
        nm = str(name or "").strip()
        cands = [nm, str(alias.get(nm) or ""), nm + "的蛋", nm + "蛋"]
        if nm.endswith("的蛋"):
            cands.append(nm[:-2])
        elif nm.endswith("蛋"):
            cands.append(nm[:-1])
        rec: Dict[str, Any] = {}
        for c in cands:
            if c and c in sp:
                rec = sp[c] or {}
                break
        for v in (rec.get("variants") or [rec]):
            if "异色" in str(v.get("蛋名") or ""):
                continue
            n = v.get("区间数")
            if n in (None, ""):
                continue
            try:
                return int(n)
            except (TypeError, ValueError):
                continue
        n = rec.get("区间数")
        if n not in (None, ""):
            try:
                return int(n)
            except (TypeError, ValueError):
                pass

        # 图鉴里没有 → 查 bins.json（精灵名 / 蛋名 / 家族成员都在里面）
        bins = self._bins_table()
        for c in cands:
            if c and c in bins:
                return bins[c]
        # 还不行就用进化链一阶段那只的区间（同一条链共用一颗蛋）
        head = self._chain_map().get(nm)
        for c in (head, *( [head + "的蛋"] if head else [] )):
            if c and c in bins:
                return bins[c]
            if c and c in sp:
                r2 = sp[c] or {}
                v2 = (r2.get("variants") or [r2])[0]
                n2 = v2.get("区间数") if isinstance(v2, dict) else None
                try:
                    if n2 not in (None, ""):
                        return int(n2)
                except (TypeError, ValueError):
                    pass
        return None

    # ---------------------------------------------------------------- 系别 / 全阶段 / 技能
    def _types_of(self, name: str) -> List[str]:
        """系别列表（统一带「系」）：['萌系', '草系']。来自官方精灵表。"""
        info = self._pets_table().get(str(name or "").strip()) or {}
        out: List[str] = []
        for t in (info.get("types") or []):
            t = str(t or "").strip()
            if not t:
                continue
            out.append(t if t.endswith("系") else t + "系")
        return out

    _CHAINS_JSON: Optional[Dict[str, List[str]]] = None

    @classmethod
    def _chains_json(cls) -> Dict[str, List[str]]:
        """chains.json → 完整进化链（比图鉴的「进化链」字段全，含没收录的二三阶段）。"""
        if cls._CHAINS_JSON is not None:
            return cls._CHAINS_JSON
        out: Dict[str, List[str]] = {}
        try:
            fp = _PLUGIN_DIR / "chains.json"
            if fp.is_file():
                d = json.loads(fp.read_text(encoding="utf-8-sig"))
                for k, v in (d.get("chains") or {}).items():
                    if not isinstance(v, list) or not v:
                        continue
                    seen, chain = set(), []
                    for x in v:
                        x = str(x or "").strip()
                        if x and x not in seen:
                            seen.add(x)
                            chain.append(x)
                    if chain:
                        out[str(k)] = chain
        except Exception as e:
            logger.warning(f"[进化链] chains.json 读取失败: {type(e).__name__}: {e}")
        cls._CHAINS_JSON = out
        return out

    def _chain_stage_list(self, rec: Dict[str, Any]) -> List[str]:
        """这条记录对应的进化链，一阶段 → 最高阶段，去重保序。"""
        nm = str(rec.get("精灵") or "").strip()
        raw = self._chains_json().get(nm)
        if not raw:
            chain = str(rec.get("进化链") or "").strip()
            if chain:
                raw = [x.strip() for x in re.split(r"→|->|>|、", chain) if x.strip()]
        names: List[str] = []
        for x in (raw or []):
            x = str(x or "").strip()
            if x and x not in names:
                names.append(x)
        if not names and nm:
            names = [nm]
        return names

    @staticmethod
    def _parse_range(text: Any) -> tuple:
        """'1.9 - 3.83' / '40~56' / '0.6650-1.5320' → (1.9, 3.83)；解析不了 → (None, None)。"""
        s = str(text or "").replace("～", "~").replace("—", "-").replace("－", "-")
        nums = re.findall(r"\d+(?:\.\d+)?", s)
        if len(nums) < 2:
            return None, None
        try:
            a, b = float(nums[0]), float(nums[1])
        except (TypeError, ValueError):
            return None, None
        if b < a:
            a, b = b, a
        return a, b

    @staticmethod
    def _fmt_num(v: float) -> str:
        """去尾零：1.9000 → 1.9，50.4000 → 50.4，18 → 18。"""
        s = f"{v:.4f}".rstrip("0").rstrip(".")
        return s or "0"

    @staticmethod
    def _fmt_cm(v: float) -> str:
        """米 → 厘米字符串：0.4 → '40'，0.88 → '88'，1.755 → '175.5'。"""
        cm = float(v) * 100.0
        if abs(cm - round(cm)) < 0.05:
            return str(int(round(cm)))
        return f"{cm:.1f}"

    def _chain_stage_rows(self, rec: Dict[str, Any]) -> List[tuple]:
        """一阶段 → 最高阶段，每一阶段的 身高/体重 + 小不点/大块头 过线值与极限值。

        格式和蛋那几行完全统一（身高一律 cm、体重一律 kg、连接符一律 ~）：
            身高：17~23 cm      体重：0.6650~1.5320 kg

        官方规律（从 206 条区间数据反推，全部命中）：
            过线偏移 Δ = (体重上限 - 体重下限) × 0.02
            小不点过线 = 下限 + Δ · 极限 = 下限
            大块头过线 = 上限 - Δ · 极限 = 上限
        """
        names = self._chain_stage_list(rec)
        pets = self._pets_table()
        rows: List[tuple] = []
        for i, n in enumerate(names, 1):
            info = pets.get(n) or {}
            if not info:
                rows.append((f"{i}. {n}", "（无体型数据）"))
                continue
            h = str(info.get("height") or "").strip()
            w = str(info.get("weight") or "").strip()
            h_lo, h_hi = self._parse_range(h)
            w_lo, w_hi = self._parse_range(w)
            bits: List[str] = []
            if h_lo is not None:
                bits.append(f"{self._fmt_cm(h_lo)}~{self._fmt_cm(h_hi)} cm")
            if w_lo is not None:
                bits.append(f"{self._fmt_num(w_lo)}~{self._fmt_num(w_hi)} kg")
            rows.append((f"{i}. {n}", " · ".join(bits) or "—"))
            # 过线值 / 极限值：和蛋数据同一套色块框
            if w_lo is not None:
                delta = (w_hi - w_lo) * 0.02
                rows.append(("", "", {"boxes": [
                    ("小块头", f"过线 ≤{self._fmt_num(w_lo + delta)}"
                               f"  极限 {self._fmt_num(w_lo)}", (78, 138, 186)),
                    ("大块头", f"过线 ≥{self._fmt_num(w_hi - delta)}"
                               f"  极限 {self._fmt_num(w_hi)}", (194, 88, 40)),
                ]}))
            # 每个阶段自己的星光值 / 回顾值（详情卡「全阶段体型」下方一行）
            _facts: List[tuple] = []
            _star, _review = self._star_review_of(n)
            if _star is not None:
                _facts.append((self._fact_icon_path("星光值"), str(_star)))
            if _review is not None:
                _facts.append((self._fact_icon_path("回顾"), str(_review)))
            if _facts:
                rows.append(("", "", {"facts": _facts}))
        return rows

    _SKILL_TABLE: Optional[Dict[str, Dict[str, List[Dict[str, Any]]]]] = None

    @classmethod
    def _skills_table(cls) -> Dict[str, Dict[str, List[Dict[str, Any]]]]:
        """skills.json：精灵名 → {level:[自学], machine:[技能石], blood:[血脉]}。"""
        if cls._SKILL_TABLE is not None:
            return cls._SKILL_TABLE
        out: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
        try:
            fp = _PLUGIN_DIR / "skills.json"
            if fp.is_file():
                d = json.loads(fp.read_text(encoding="utf-8-sig"))
                for nm, v in (d.get("skills") or {}).items():
                    if isinstance(v, dict):
                        out[str(nm)] = v
        except Exception as e:
            logger.warning(f"[技能] skills.json 读取失败: {type(e).__name__}: {e}")
        cls._SKILL_TABLE = out
        return out

    def _skills_of(self, name: str) -> Dict[str, List[Dict[str, Any]]]:
        """这只精灵的技能表；按名字查不到就退回进化链一阶段的（技能是同一套图鉴页）。"""
        tbl = self._skills_table()
        nm = str(name or "").strip()
        for cand in (nm, re.sub(r"[（(].*?[)）]", "", nm).strip()):
            if cand and cand in tbl:
                return tbl[cand] or {}
        head = self._chain_map().get(nm)
        if head and head in tbl:
            return tbl[head] or {}
        return {}

    #: 三种学习来源 → 中文名（顺序就是显示顺序）
    SKILL_SOURCES = (("level", "自学"), ("machine", "技能石"), ("blood", "血脉"))

    def _skill_sections(self, name: str) -> List[tuple]:
        """[(段名, [技能, ...]), ...]，只保留有内容的段（自学 / 技能石 / 血脉）。"""
        sk = self._skills_of(name)
        if not sk:
            return []
        out: List[tuple] = []
        for key, label in (("level", "自学"), ("machine", "技能石"), ("blood", "血脉")):
            items = [x for x in (sk.get(key) or []) if isinstance(x, dict)]
            if items:
                out.append((label, items))
        return out

    @staticmethod
    def _skill_line(it: Dict[str, Any]) -> tuple:
        """一条技能 → (左侧, 右侧)。状态技能不印威力（数据里是 -1）。"""
        label = ""
        lv = it.get("level")
        try:
            lvn = int(lv)
        except (TypeError, ValueError):
            lvn = None
        # 999 = 没有学习等级（技能石 / 血脉），不印
        if lvn is not None and lvn != 999:
            label = f"Lv.{lvn}"
        meta = " · ".join(str(x) for x in (it.get("type"), it.get("category")) if x)
        bits: List[str] = []
        pw = it.get("power")
        try:
            pwn = int(pw)
        except (TypeError, ValueError):
            pwn = 0
        if pwn and pwn > 0:
            bits.append(f"威力{pwn}")
        en = it.get("energy")
        if en not in (None, ""):
            bits.append(f"能耗{en}")
        v = str(it.get("name") or "")
        if meta:
            v += f"　{meta}"
        if bits:
            v += "　" + " ".join(bits)
        return label, v

    def _skill_rows(self, name: str) -> List[tuple]:
        """技能行（带分段标题）。分段标题会被 card.render_card 画成细分割线。"""
        rows: List[tuple] = []
        for label, items in self._skill_sections(name):
            rows.append(("", f"—— {label}（{len(items)}）——"))
            for it in items:
                rows.append(self._skill_line(it))
        return rows

    # ---------------------------------------------------------------- 星光 / 回顾 / 孵化
    _STAR_TABLE: Optional[Dict[str, Dict[str, Any]]] = None

    @classmethod
    def _star_table(cls) -> Dict[str, Dict[str, Any]]:
        """star_review.json：精灵名 → {"star": 星光值, "review": 基础回顾值}。

        这两个值官方 wiki / 开放 API 里都没有现成字段，
        所以做成独立数据文件：填了就在卡片和查询里显示，没填就整段跳过。
        """
        if cls._STAR_TABLE is not None:
            return cls._STAR_TABLE
        out: Dict[str, Dict[str, Any]] = {}
        try:
            fp = _PLUGIN_DIR / "star_review.json"
            if fp.is_file():
                d = json.loads(fp.read_text(encoding="utf-8-sig"))
                for nm, v in (d.get("pets") or {}).items():
                    if isinstance(v, dict):
                        out[str(nm)] = v
        except Exception as e:
            logger.warning(f"[星光] star_review.json 读取失败: {type(e).__name__}: {e}")
        cls._STAR_TABLE = out
        return out

    def _star_review_of(self, name: str) -> tuple:
        """(星光值, 基础回顾值)；没有就 (None, None)。"""
        v = self._star_table().get(str(name or "").strip()) or {}
        try:
            star = v.get("star")
            star = int(star) if star not in (None, "") else None
        except (TypeError, ValueError):
            star = None
        try:
            review = v.get("review")
            review = int(review) if review not in (None, "") else None
        except (TypeError, ValueError):
            review = None
        return star, review

    def _final_stage_of(self, name: str) -> str:
        """进化链最高阶段的名字；查不到链就返回自己。

        蛋组 / 系别池的卡片是按一阶段聚合的，但星光值和回顾值按**最高阶段**展示
        （幽星光 → 曜星光 → 暮星辰 取 暮星辰 的 ★40 / 3000）。
        """
        nm = str(name or "").strip()
        if not nm:
            return nm
        chains = self._chains_json()
        chain = chains.get(nm)
        if not chain:
            head = self._chain_map().get(nm) or nm
            chain = chains.get(head) or chains.get(nm)
        if chain:
            return str(chain[-1])
        return nm

    def _star_review_chain(self, name: str) -> str:
        """蛋组 / 系别池卡片用：按进化链**从最低阶段往上**取第一个有数据的星光/回顾。

        用最低阶段（一阶段）的值做默认 —— 面板一格代表的就是一阶段那只、那颗蛋。
        一阶段没有才往上看（wiki 只给部分阶段填了这两项）。
        """
        nm = str(name or "").strip()
        if not nm:
            return ""
        chains = self._chains_json()
        chain = (chains.get(nm)
                 or chains.get(self._chain_map().get(nm) or nm)
                 or [nm])
        for cand in list(chain):          # 一阶段 → 最高阶段
            s = self._star_review_short(cand)
            if s:
                return s
        return self._star_review_short(nm)

    def _star_review_chain_vals(self, name: str) -> tuple:
        """链上从最低阶段（链首）往上找第一个有值的阶段 → (星光值, 回顾值)。

        用户要求：卡片和详情都按进化链**最低一档**展示星光/回顾
        （蛋是按一阶段下的，数值也跟一阶段走）。
        """
        nm = str(name or "").strip()
        if not nm:
            return None, None
        chains = self._chains_json()
        chain = (chains.get(nm)
                 or chains.get(self._chain_map().get(nm) or nm)
                 or [nm])
        for cand in list(chain):
            s, r = self._star_review_of(cand)
            if s is not None or r is not None:
                return s, r
        return None, None

    def _star_review_short(self, name: str) -> str:
        """一行短标签：'★3 · 回顾1200'。两个都没有就空串（面板卡片用）。"""
        star, review = self._star_review_of(name)
        bits = []
        if star is not None:
            bits.append("★" + str(star))
        if review is not None:
            bits.append(f"回顾{review}")
        return " · ".join(bits)

    _HATCH_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(小时|时|h|H|分钟|分|min|秒|s|S)")

    @classmethod
    def _parse_hatch_seconds(cls, text: Any) -> Optional[int]:
        """'8小时' / '20小时' / '5 分钟' / '300秒' → 秒数。"""
        s = str(text or "")
        total = 0.0
        hit = False
        for num, unit in cls._HATCH_RE.findall(s):
            try:
                v = float(num)
            except (TypeError, ValueError):
                continue
            hit = True
            if unit in ("小时", "时", "h", "H"):
                total += v * 3600
            elif unit in ("分钟", "分", "min"):
                total += v * 60
            else:
                total += v
        return int(round(total)) if hit else None

    @staticmethod
    def _fmt_duration(sec: float) -> str:
        """秒 → '8小时' / '1小时36分' / '48分' / '30秒'。"""
        sec = max(0, int(round(sec)))
        h, rem = divmod(sec, 3600)
        m, s = divmod(rem, 60)
        if h and m:
            return f"{h}小时{m}分"
        if h:
            return f"{h}小时"
        if m:
            return f"{m}分"
        return f"{s}秒"

    @property
    def hatch_wind_mult(self) -> float:
        """风场孵化加速倍率：固定 6 倍（不再读旧配置，避免老配置里的 2 倍）。"""
        return 6.0

    def _hatch_base_seconds(self, rec: Dict[str, Any]) -> Optional[int]:
        """这只精灵的蛋基础孵化时长（秒）。

        先取本条记录第一个非异色形态的「孵蛋时间」；没有再沿进化链找
        —— 蛋是按一阶段下的，二/三阶段记录经常不重复填孵化时间
        （例如查「红绒十字」时，数据只在链首「治愈兔」上）。
        """
        def _from_record(r: Dict[str, Any]) -> Optional[int]:
            for v in (r.get("variants") or [r]):
                if "异色" in str(v.get("蛋名") or ""):
                    continue
                n = self._parse_hatch_seconds(v.get("孵蛋时间"))
                if n:
                    return n
            return self._parse_hatch_seconds(r.get("孵蛋时间"))

        n = _from_record(rec)
        if n:
            return n
        nm = str(rec.get("精灵") or "").strip()
        chains = self._chains_json()
        chain = (rec.get("_chain")
                 or chains.get(nm)
                 or chains.get(self._chain_map().get(nm) or nm)
                 or [])
        sp = self.ranges.get("species") or {}
        alias = self.ranges.get("alias") or {}
        for cand in chain:
            if not cand or cand == nm:
                continue
            # 只认精确记录/精确别名：不要用模糊匹配，否则「疾光千兽」会被
            # 模糊成「绒绒」，把别人的孵化时间套过来。
            r2 = sp.get(str(cand))
            if not r2:
                _tgt = alias.get(str(cand)) or ""
                r2 = sp.get(_tgt)
                # 别名可能串到别的链（疾光千兽 → 绒绒）；目标链里没有这个名字就不认
                if r2 and str(cand) not in str(r2.get("进化链") or "") and not any(
                        str(x) == str(cand) for x in (r2.get("_chain") or [])):
                    r2 = None
            if r2:
                n = _from_record(r2)
                if n:
                    return n
        # 再按「蛋名」找：长江豚下的是「云梦豚的蛋」，数据挂在云梦豚那条上
        egg_name = ""
        for v in (rec.get("variants") or [rec]):
            if "异色" in str(v.get("蛋名") or ""):
                continue
            egg_name = str(v.get("蛋名") or "")
            if egg_name:
                break
        for cand in (egg_name,
                     egg_name.replace("的蛋", "") if egg_name else "",
                     egg_name[:-1] if egg_name.endswith("蛋") else ""):
            if not cand:
                continue
            r2 = sp.get(cand) or sp.get(alias.get(cand) or "")
            if r2 and str(r2.get("精灵") or "") != nm:
                n = _from_record(r2)
                if n:
                    return n
        return None

    @property
    def hatch_weekend_mult(self) -> float:
        """周末（孵蛋加速日）的加速倍率：固定 5 倍。

        风场 6 倍 × 周末 5 倍 = 叠加 30 倍；不再读旧配置，避免出现 6/2。
        """
        return 5.0

    def _hatch_rows(self, rec: Dict[str, Any]) -> List[tuple]:
        """孵化时间：原始 / 风场 ×6 / 周末 ×5 / 风场＋周末 ×30。

        多形态且孵化时间不同（蹦蹦种子：海神球 8h、其它球 12h）时，
        按形态各列一行，避免整张卡只显示第一形态的错误时间。
        """
        wind = self.hatch_wind_mult
        wk = self.hatch_weekend_mult

        def four(base: int) -> List[tuple]:
            return [
                ("原始", self._fmt_duration(base)),
                (f"风场 ×{wind:g}", self._fmt_duration(base / wind)),
                (f"周末 ×{wk:g}", self._fmt_duration(base / wk)),
                (f"风场＋周末 ×{wind * wk:g}",
                 self._fmt_duration(base / (wind * wk))),
            ]

        vs = [v for v in (rec.get("variants") or [rec])
              if "异色" not in str(v.get("蛋名") or "")]
        multi_form = len(vs) > 1
        entries: List[tuple] = []
        for v in vs:
            h = self._parse_hatch_seconds(v.get("孵蛋时间"))
            if not h and not multi_form:
                # 单形态回退：沿进化链 / 按蛋名找
                h = self._hatch_base_seconds({
                    "精灵": rec.get("精灵"),
                    "蛋名": v.get("蛋名") or rec.get("蛋名"),
                    "variants": [v],
                })
            raw = str(v.get("形态") or v.get("蛋名") or "孵化")
            m = re.search(r"[（(](.+?)[)）]", raw)
            label = (m.group(1) if m else raw).strip() or "孵化"
            entries.append((label, h))
        if not entries:
            entries = [("孵化时间", self._hatch_base_seconds(rec))]

        vals = [h for _l, h in entries if h]
        if not vals:
            return [("", "—— 孵化 ——"), ("孵化时间", "暂无数据")]
        if len(entries) == 1 or (len(set(vals)) == 1 and all(h for _l, h in entries)):
            return [("", "—— 孵化 ——")] + four(int(vals[0]))

        rows: List[tuple] = [("", "—— 孵化 ——")]
        for i, (label, h) in enumerate(entries, 1):
            if not h:
                rows.append((f"{i}. {label}", "暂无数据"))
                continue
            rows.append((f"{i}. {label}",
                         f"原始 {self._fmt_duration(h)}｜风场 {self._fmt_duration(h / wind)}"
                         f"｜周末 {self._fmt_duration(h / wk)}"
                         f"｜叠加 {self._fmt_duration(h / (wind * wk))}"))
        return rows

    def _shiny_grid_cards(self, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """名单行 → 网格图卡片。

        **一只精灵一张卡**（形态 / 进化阶段已经在 `_shiny_grid_groups` 并掉了）：

            头像   = 一阶段精灵图，外圈 = 系别色，**左下角盖系别章**（龙/翼）
            底色   = 系别色调淡（龙系 → 淡红）
            环绕   = 精灵蛋、异色蛋
            标签   = 精灵组别（蛋组）+ 同乘
        """
        c, g = _card(), _grid()
        if c is None or g is None:
            return []
        avatar_mode = self._grid_avatar_mode()
        ride_mode = self._grid_ride_mode()
        out: List[Dict[str, Any]] = []
        for grp in self._shiny_grid_groups(rows):
            nm = str(grp.get("name") or "").strip()          # 链尾（最高阶段）
            if not nm:
                continue
            head = str(grp.get("head") or nm).strip()        # 链首（一阶段）
            members = [x for x in (grp.get("members") or []) if x]
            st1 = self._stage1_path(head)
            own = c.icon_path("pet", nm) or c.icon_path("pet", head)
            shiny = c.icon_path("shiny", nm) or c.icon_path("shiny", head)
            if avatar_mode == "shiny":
                main = shiny or own or st1
            elif avatar_mode == "stage1":
                main = st1 or own or shiny
            else:                                             # own（默认）：显示最高阶段本体
                main = own or st1 or shiny
            sats: List[Dict[str, Any]] = []
            # 一阶段立绘缩略图排在**最后**：卡片只取前 2 枚，前两枚必须是蛋和异色蛋
            st1_sat: Optional[Dict[str, Any]] = None
            if avatar_mode == "shiny" and st1 and main and Path(st1).name != Path(main).name:
                st1_sat = {"icon": st1}
            egg_name = str(grp.get("egg") or f"{nm}的蛋")
            egg_icon = c.icon_path("egg", egg_name)
            if egg_icon and Path(egg_icon).stem == "magic_egg":
                egg_icon = None                  # 通用占位白蛋不画进徽标
            if egg_icon:
                # 不指定 ring → 渲染器用这只精灵的系别色（整张卡颜色统一）
                sats.append({"icon": egg_icon, "text": "蛋"})
            # 异色蛋徽标：**按图标库有没有这张图来决定**，不看 marks。
            # （蛋组查询的行没有 marks，以前就会被漏掉 —— 蛋组卡片上就只剩一个蛋）
            # 图标库里的键有四种写法：异色XX的蛋 / 异色XX蛋 / 异色XX / XX的异色蛋，
            # 逐个试（只试前一种的话，大部分精灵都配不上异色蛋图）
            se = (c.icon_path("egg", f"异色{egg_name}")
                  or c.icon_path("egg", f"异色{nm}的蛋")
                  or c.icon_path("egg", f"异色{nm}蛋")
                  or c.icon_path("egg", f"异色{nm}")
                  or c.icon_path("egg", f"{nm}的异色蛋"))
            if se and (not egg_icon or Path(se).name != Path(egg_icon).name):
                sats.append({"icon": se, "text": "异色蛋"})
            # 徽标槽位**只放蛋**：一阶段立绘缩略图不再进槽位（头像本身已经区分了普通/异色立绘，
            # 放进来只会出现「蛋 + 立绘」这种不成对的组合，例如云梦豚）
            _ = st1_sat

            # 系别（左下角章 + 卡片底色）
            types = self._elem_types(nm)
            elem_txt = self._elem_label(types)
            elem_color = self._elem_color(types)
            tone = self._elem_tone(types) or "#4B5563"
            tint = self._grid_elem_tint()
            card_bg = self._mix_hex(elem_color, tint) if elem_color else ""
            card_line = self._mix_hex(elem_color, min(1.0, tint + 0.20)) if elem_color else ""
            # 卡片上了系别色，小字不能再是浅灰（看不清）：拿底色压暗当字色，对比度稳过 4.5
            sub_fg = (self._mix_hex(card_bg, 0.26, "#14110E")
                      if (card_bg and tint >= 0.30) else "")
            # 组别标签的字再压深一档（原来偏淡，看不清）
            tag_fg = (self._mix_hex(card_bg, 0.06, "#0A0806")
                      if card_bg else "")

            # 标签：精灵组别（蛋组）+ 同乘；异色 / 异色蛋 不再占标签位
            tags: List[Dict[str, str]] = []
            gs = [x for x in (grp.get("groups") or [])
                  if x and x not in ("未发现", "待定", "未分组")]
            for gp in gs[:2]:
                tags.append({"text": str(gp), "kind": "group",
                              "fg": tag_fg or sub_fg or tone, "bg": "#FFFFFF"})
            ride = grp.get("ride")
            if ride is None:
                ride = self._tongcheng_of(grp.get("name") or nm)
            if ride_mode == "both" and ride is not None:
                tags.append(g.tag("可同乘" if ride else "不可同乘",
                                  "ride" if ride else "noride"))
            elif ride_mode == "yes" and ride:
                tags.append(g.tag("可同乘", "ride"))
            if not tags:
                tags.append(g.tag(str(grp.get("group") or "未分组"), "group"))

            sub_parts: List[str] = []
            if grp.get("no"):
                sub_parts.append(f"图鉴 {grp['no']}")
            if len(members) > 1:
                # 合并进来的形态 / 阶段名字直接写出来（缇塔/声波缇塔），别让人以为漏了
                shown = [m for m in members[:3] if m]
                extra = len(members) - len(shown)
                if shown:
                    sub_parts.append("/".join(shown) + (f"+{extra}" if extra > 0 else ""))
            if grp.get("leader"):
                sub_parts.append("首领化")
            # 星光值 / 回顾值：画在精灵图左右两侧（带 wiki 图标），不再写进小字
            _sn, _rn = self._star_review_chain_vals(nm)
            _fi_star = ""
            _fi_rev = ""
            _cc = _card()
            if _cc is not None and hasattr(_cc, "fact_icon"):
                try:
                    _fi_star = _cc.fact_icon("星光值") or ""
                    _fi_rev = _cc.fact_icon("回顾") or ""
                except Exception:                            # noqa: BLE001
                    pass
            out.append(g.card(
                name=nm,
                sub=" · ".join(sub_parts),
                bins=self._bins_of(head),
                icon=main,
                ring=g.ring_color(grp.get("group") or (gs[0] if gs else "")),
                tags=tags,
                # 最多 2 枚（普通蛋 + 异色蛋）。第 3/4 枚（一阶段图）会压到左下系别胶囊，
                # layout-checker 实测压掉 57.6%，所以只画两枚
                sats=sats[:2],
                elem=elem_txt,
                elem_color=elem_color,
                bg=card_bg,
                border=card_line,
                sub_fg=sub_fg,
                star=_sn,
                review=_rn,
                star_icon=_fi_star,
                review_icon=_fi_rev,
            ))
        return out

    def _session_get_sync_hint(self) -> None:      # 占位：保持老代码引用位置不漂
        return None

    async def _session_get(self) -> aiohttp.ClientSession:
        """复用的 aiohttp 会话（HTML 截图下载用）。"""
        s = getattr(self, "_http_session", None)
        if s is None or s.closed:
            self._http_session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=60))
        return self._http_session

    async def _as_png(self, res: Any) -> Optional[bytes]:
        """html_render 的返回值统一成 PNG 字节（bytes/本地路径/file:///http/data:）。"""
        if isinstance(res, (bytes, bytearray)):
            return bytes(res) or None
        s = str(res or "").strip()
        if not s:
            return None
        if s.startswith("data:"):
            try:
                return base64.b64decode(s.split(",", 1)[1])
            except Exception:
                return None
        if s.startswith("file://"):
            try:
                s = urllib.parse.unquote(s[7:])
                if re.match(r"^/[A-Za-z]:", s):     # file:///C:/x → C:/x
                    s = s[1:]
            except Exception:
                return None
        if s.startswith(("http://", "https://")):
            try:
                sess = await self._session_get()
                async with sess.get(
                        s, timeout=aiohttp.ClientTimeout(total=20)) as r:
                    if r.status != 200:
                        return None
                    return await r.read()
            except Exception as e:
                logger.warning(f"[网格图] 截图下载失败: {type(e).__name__}: {e}")
                return None
        try:
            p = Path(s)
            if p.is_file():
                return p.read_bytes()
        except Exception:
            pass
        return None

    async def _html_grid_png(self, kw: Dict[str, Any]) -> Optional[bytes]:
        """走 AstrBot 的 html_render（Playwright 截图 templates/grid.html）。"""
        hr = getattr(self, "html_render", None)
        if not callable(hr):
            return None
        g = _grid()
        try:
            tmpl = (_PLUGIN_DIR / "templates" / "grid.html").read_text(encoding="utf-8")
        except Exception as e:
            logger.warning(f"[网格图] 模板读取失败: {type(e).__name__}: {e}")
            return None
        try:
            data = g.html_data(**kw)
        except Exception as e:
            logger.warning(f"[网格图] 模板数据整理失败: {type(e).__name__}: {e}")
            return None
        opts = {"type": "png", "full_page": True, "omit_background": False,
                "scale": "device", "animations": "disabled"}
        tmo = float(self._int_cfg("grid_timeout", 30, 5, 120))
        res = None
        # 不同 AstrBot 版本的 html_render 参数不一样，挨个试
        for call in (lambda: hr(tmpl, data, return_url=False, options=opts),
                     lambda: hr(tmpl, data, options=opts)):
            try:
                res = await asyncio.wait_for(call(), timeout=tmo)
                break
            except TypeError:
                continue
            except asyncio.TimeoutError:
                logger.warning(f"[网格图] html_render 超时（>{tmo:.0f}s）")
                return None
            except Exception as e:
                logger.warning(f"[网格图] html_render 失败: {type(e).__name__}: {e}")
                return None
        return await self._as_png(res)

    # ---------------------------------------------------------------- 网格图缓存
    #: 内存 LRU（张数）。热点图（蛋组 / 异色）反复发，命中就 0 ms
    _GRID_MEM: "OrderedDict[str, bytes]" = OrderedDict()
    _GRID_MEM_MAX = 64
    #: 磁盘缓存留在 data/grid_cache/，重启后也能直接命中（不用再渲一遍）
    _GRID_DISK_MAX = 192

    #: 卡片缓存：蛋组 / 异色的 cards 只算一次（图标路径检查很费磁盘 IO）
    _GRID_CARDS: "OrderedDict[str, Any]" = OrderedDict()
    _GRID_CARDS_MAX = 48

    @classmethod
    def _render_sig(cls) -> str:
        """渲染器指纹：grid.py / 模板改了就变，旧缓存自动失效。

        （之前漏了这个 —— 改完画法后，缓存键没变，发出去还是旧图）
        """
        # **按文件内容哈希**，不按 mtime：插件覆盖安装时 mtime 可能没变（解包/复制保留旧时间），
        # 那样改了画法还在发旧图（v2.1.18 就被这个坑过）。缓存一次算好放类变量里。
        cached = getattr(cls, "_RENDER_SIG_CACHE", None)
        if cached:
            return cached
        h = hashlib.sha1()
        for n in ("grid.py", "card.py", "main.py", "templates/grid.html"):
            try:
                h.update((_PLUGIN_DIR / n).read_bytes())
            except Exception:
                h.update(b"missing")
        sig = h.hexdigest()[:12]
        cls._RENDER_SIG_CACHE = sig
        return sig

    def _grid_sig(self) -> str:
        """影响卡片外观的配置 + 数据文件修改时间。任意一项变了，卡片缓存就失效。"""
        cfg = [
            str(self._cfg("grid_avatar", "stage1")),
            str(self._cfg("grid_show_ride", "yes")),
            str(self._cfg("grid_elem_tint", 0.62)),
            str(self._cfg("card_theme", "")),
            str(self._cfg("grid_theme", "")),
            str(self._cfg("grid_special_pets", "")),
        ]
        stamps = []
        for n in ("elements.json", "pets.json", "chains.json", "shiny_book.json",
                  "season_roster.json", "ranges.json", "star_review.json"):
            try:
                stamps.append(Path(_PLUGIN_DIR / n).stat().st_mtime)
            except Exception:
                stamps.append(0)
        raw = json.dumps([cfg, stamps, self._render_sig()],
                         ensure_ascii=False, default=str)
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()

    def _grid_cards_cache_get(self, key: str):
        cls = type(self)
        hit = cls._GRID_CARDS.get(key)
        if hit is not None:
            cls._GRID_CARDS.move_to_end(key)
        return hit

    def _grid_cards_cache_put(self, key: str, val) -> None:
        cls = type(self)
        cls._GRID_CARDS[key] = val
        cls._GRID_CARDS.move_to_end(key)
        while len(cls._GRID_CARDS) > cls._GRID_CARDS_MAX:
            cls._GRID_CARDS.popitem(last=False)

    #: 特殊形态：名字是别的精灵 / 活动皮肤，不参与「按区间拆卡」
    SPECIAL_FORMS = {"睡铃雪影娃娃", "果实立方人"}

    def _form_sigs(self, name: str) -> List[tuple]:
        """这只精灵有几种「蛋 + 区间」不同的形态。

        返回 [(形态简称, 蛋名, 区间数)]，按出现顺序去重；只有一种时返回空列表
        （说明不需要拆卡）。异色形态不算。
        """
        rec = (self.ranges.get("species") or {}).get(str(name or "")) or {}
        out: List[tuple] = []
        seen = set()
        for v in (rec.get("variants") or []):
            egg = str(v.get("蛋名") or "")
            if "异色" in egg:
                continue
            try:
                n = int(v.get("区间数"))
            except (TypeError, ValueError):
                n = None
            key = (egg, n)
            if key in seen:
                continue
            seen.add(key)
            form = str(v.get("形态简称") or "").strip()
            out.append((form, egg, n))
        # 「特殊形态」（睡铃雪影娃娃 / 果实立方人 这类另一只精灵的皮肤）不拆卡，
        # 和机械方方一样只按本体显示
        if any(f in self.SPECIAL_FORMS for f, _e, _n in out):
            return []
        # 只有「区间真的不同」才拆：梦游两个形态区间一样（都是 3），拆开就是重复
        if len({n for _f, _e, n in out}) <= 1:
            return []
        return out if len(out) > 1 else []

    def _group_cards(self, group: str) -> List[Dict[str, Any]]:
        """蛋组 → 全部卡片（一张图装完）。**多形态按「蛋 + 区间」拆成多张卡**。

        鸭吉吉 6 个形态其实有 4 种区间（27 / 40 / 44 / 40），挤成一张卡只看得到其中一个；
        拆开后每张卡显示该形态自己的区间和蛋图。
        """
        key = f"g|{group}|{self._grid_sig()}"
        hit = self._grid_cards_cache_get(key)
        if hit is not None:
            return hit
        rows = self._group_rows(group)
        merged = self._shiny_grid_cards(sorted(rows, key=self._grid_sort_key))
        val: List[Dict[str, Any]] = []
        for card in merged:
            sigs = self._form_sigs(str(card.get("name") or ""))
            if not sigs:
                val.append(card)
                continue
            for form, egg, bins in sigs:
                c2 = copy.deepcopy(card)
                c2["bins"] = bins
                # 头像换成**这个形态自己的立绘**（不然 4 张卡长得一模一样）
                if form:
                    _fi = _card().icon_path("pet", str(card.get("name") or ""), form)
                    if _fi:
                        c2["icon"] = _fi
                # 小字补形态名，否则拆开后两张卡长得一模一样
                sub = str(card.get("sub") or "")
                if form:
                    c2["sub"] = f"{sub} · {form}" if sub else form
                egg_icon = None
                c = _card()
                if c is not None and egg:
                    egg_icon = c.icon_path("egg", egg)
                if egg_icon and Path(egg_icon).stem == "magic_egg":
                    egg_icon = None
                sats = [s for s in (c2.get("sats") or []) if (s or {}).get("text") != "蛋"]
                if egg_icon:
                    sats.insert(0, {"icon": egg_icon, "text": "蛋"})
                c2["sats"] = sats
                val.append(c2)
        self._grid_cards_cache_put(key, val)
        return val

    def _grid_key(self, kw: Dict[str, Any]) -> str:
        """缓存键：内容 + 版式 + 引擎。配置一改，键就变，不会拿到旧图。"""
        payload = {k: kw.get(k) for k in (
            "header", "subtitle", "footer", "page", "total_pages", "total",
            "width", "cols", "font_size", "font_path", "theme")}
        payload["engine"] = self._grid_engine()
        payload["render"] = self._render_sig()
        payload["panels"] = kw.get("panels") or [{"cards": kw.get("cards") or []}]
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()

    def _grid_cache_path(self, key: str) -> Optional[Path]:
        try:
            return _data_dir() / "grid_cache" / f"{key}.png"
        except Exception:
            return None

    def _grid_cache_get(self, key: str) -> Optional[bytes]:
        cls = type(self)
        hit = cls._GRID_MEM.get(key)
        if hit is not None:
            cls._GRID_MEM.move_to_end(key)
            return hit
        fp = self._grid_cache_path(key)
        try:
            if fp is not None and fp.is_file():
                data = fp.read_bytes()
                if data[:8] == b"\x89PNG\r\n\x1a\n":
                    self._grid_cache_put_mem(key, data)
                    return data
        except Exception:
            pass
        return None

    @classmethod
    def _grid_cache_put_mem(cls, key: str, data: bytes) -> None:
        cls._GRID_MEM[key] = data
        cls._GRID_MEM.move_to_end(key)
        while len(cls._GRID_MEM) > cls._GRID_MEM_MAX:
            cls._GRID_MEM.popitem(last=False)

    def _grid_cache_put(self, key: str, data: bytes) -> None:
        self._grid_cache_put_mem(key, data)
        if not bool(self._cfg("grid_cache", True)):
            return
        fp = self._grid_cache_path(key)
        try:
            if fp is None:
                return
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_bytes(data)
            files = sorted(fp.parent.glob("*.png"), key=lambda x: x.stat().st_mtime)
            for old in files[:-(type(self)._GRID_DISK_MAX)]:
                try:
                    old.unlink(missing_ok=True)
                except Exception:
                    pass
        except Exception:
            pass

    async def _grid_png(self, *, header: str,
                        cards: Optional[List[Dict[str, Any]]] = None,
                        panels: Optional[List[Dict[str, Any]]] = None,
                        subtitle: str = "", footer: str = "",
                        page: int = 1, total_pages: int = 1,
                        total: int = 0, use_cache: bool = True) -> Optional[bytes]:
        """两条引擎一个出口：先查缓存，再试 HTML（CSS Grid），最后 Pillow 复刻。

        cards  —— 单栏
        panels —— 两栏（左常驻 / 右奇遇），`[{"title","color","cards"}, …]`
        """
        g = _grid()
        if g is None:
            return None
        kw: Dict[str, Any] = {
            "header": header,
            "cards": cards or [],
            "panels": panels,
            "subtitle": subtitle,
            "footer": footer,
            "page": page,
            "total_pages": total_pages,
            "total": total,
            "width": self._int_cfg("grid_width", 1080, 640, 1400),
            "cols": self._int_cfg("grid_cols", 4, 2, 6),
            "font_size": self._int_cfg("card_font_size", 18, 10, 40),
            "font_path": str(self._cfg("card_font_path", "") or ""),
            "theme": self._grid_theme_text(),
        }
        key = ""
        if use_cache and bool(self._cfg("grid_cache", True)):
            key = self._grid_key(kw)
            hit = self._grid_cache_get(key)
            if hit:
                return hit

        engine = self._grid_engine()
        png = None
        if engine in ("auto", "html"):
            try:
                png = await self._html_grid_png(kw)
            except Exception as e:
                logger.warning(f"[网格图] HTML 引擎异常: {type(e).__name__}: {e}")
                png = None
            if not png and engine == "html":
                logger.warning("[网格图] 指定 HTML 引擎但没渲染出来，改用 Pillow 复刻版")
        if not png:
            if not g.available():
                return None
            try:
                png = await asyncio.to_thread(lambda: g.render_grid(**kw))
            except Exception as e:
                logger.warning(f"[网格图] Pillow 渲染失败: {type(e).__name__}: {e}")
                return None
        if png and key:
            self._grid_cache_put(key, png)
        return png

    # ---------------------------------------------------------------- 分页 / 预生成
    def _build_page_panels(self, cards_res: List[Dict[str, Any]],
                           cards_enc: List[Dict[str, Any]], *, per: int
                           ) -> List[List[Dict[str, Any]]]:
        """把卡片排成每页的 panels。**不画栏目标题**，两栏之间只留一条竖虚线。"""
        cap2 = max(2, per // 2)                  # 两栏时每栏最多 per/2 只
        pages: List[List[Dict[str, Any]]] = []
        if cards_res and cards_enc:
            # 两栏给金色小标签（常驻 / 奇遇），一眼分得清左右
            pages.append([{"title": "常驻", "color": "#2F9E6E", "cards": cards_res[:cap2]},
                          {"title": "奇遇", "color": "#3D7FD8", "cards": cards_enc[:cap2]}])
            tail = cards_res[cap2:] + cards_enc[cap2:]
            for i in range(0, len(tail), per):
                pages.append([{"title": "", "cards": tail[i:i + per]}])
        else:
            seq = cards_enc or cards_res
            for i in range(0, max(1, len(seq)), per):
                pages.append([{"title": "", "cards": seq[i:i + per]}])
        return pages or [[{"title": "", "cards": []}]]

    async def _paginate_pngs(self, *, header: str,
                             cards_res: List[Dict[str, Any]],
                             cards_enc: List[Dict[str, Any]],
                             per: Optional[int] = None,
                             page: int = 0,
                             max_pages: Optional[int] = None,
                             all_pages: bool = False
                             ) -> Tuple[List[bytes], int, List[int], int]:
        """排页 + 渲染，返回 (png 列表, 总页数, 实际渲的页码, 总只数)。

        per 传进来就是「一页最多几张」；传 len(cards) 就强制一张图装完。
        """
        per = max(2, int(per if per else self._int_cfg("grid_per_page", 20, 4, 40)))
        total = len(cards_res) + len(cards_enc)
        pages_panels = self._build_page_panels(cards_res, cards_enc, per=per)
        pages = max(1, len(pages_panels))
        cap = self._int_cfg("grid_max_pages", 3, 0, 12) if max_pages is None else max_pages
        if page and page > 0:
            want = [min(page, pages)]
        elif all_pages:
            want = list(range(1, pages + 1))
        else:
            want = list(range(1, (pages if cap <= 0 else min(pages, cap)) + 1))

        pngs: List[bytes] = []
        for p in want:
            # 标题带里已经有「共 N 只」胶囊，这里不再重复；多页时补页码
            sub = f"第 {p} / {pages} 页" if pages > 1 else ""
            if cards_res and cards_enc:
                _pair = f"常驻 {len(cards_res)} + 奇遇 {len(cards_enc)}"
                sub = f"{sub} · {_pair}" if sub else _pair
            png = await self._grid_png(
                header=header, panels=pages_panels[p - 1],
                subtitle=sub, footer="", page=p, total_pages=pages, total=total)
            if png:
                pngs.append(png)
        return pngs, pages, want, total

    async def _emit_panels(self, event: Any, *, header: str, text: str,
                           cards_res: List[Dict[str, Any]],
                           cards_enc: List[Dict[str, Any]],
                           caption_lead: str, page: int = 0,
                           total_forms: int = 0):
        """两栏网格图出口（左常驻 / 右奇遇）。页面上不写栏目标题和底部说明。"""
        if not cards_res and not cards_enc:
            return await self._say(event, text)
        pngs, pages, want, total = await self._paginate_pngs(
            header=header, cards_res=cards_res, cards_enc=cards_enc, page=page)
        if not pngs:
            return await self._say(event, text)

        caption = f"{caption_lead}｜共 {total} 只"
        if total_forms and total_forms > total:
            caption += f"（{total_forms} 个形态）"
        if cards_res and cards_enc:
            caption += f"（常驻 {len(cards_res)} · 奇遇 {len(cards_enc)}）"
        if pages > 1:
            caption += f"｜第 {want[0]}-{want[-1]} / {pages} 页"
        r = self._result_images(event, pngs, caption)
        if r is not None:
            return r
        return event.plain_result(text)

    def _shiny_cards_pair(self, season: str = ""
                          ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """异色：常驻 / 奇遇 的卡片（名单以官方异色记录本为准）。带缓存。"""
        key = f"s|{season}|{self._grid_sig()}"
        hit = self._grid_cards_cache_get(key)
        if hit is not None:
            return hit
        # 指定赛季 → 只出这个赛季（单栏）；不指定 → 左常驻 / 右全部奇遇
        if season and season != "S0":
            rows_res: List[Dict[str, Any]] = []
            rows_enc = self._book_rows(season)
        elif season == "S0":
            rows_res, rows_enc = self._book_rows("S0"), []
        else:
            rows_res = self._book_rows("S0")
            rows_enc = [r for r in self._book_rows("")
                        if str(r.get("season")) != "S0"]
        cards_res = self._shiny_grid_cards(sorted(rows_res, key=self._grid_sort_key))
        cards_enc = self._shiny_grid_cards(sorted(rows_enc, key=self._grid_sort_key))
        self._grid_cards_cache_put(key, (cards_res, cards_enc))
        return cards_res, cards_enc

    async def _asset_sync(self, force: bool = False):
        """确保本地有图标。返回 (ok, 说明文字)。"""
        if self.assets is None:
            return False, "素材模块不可用"
        try:
            st = await self.assets.ensure(force=force)
        except Exception as e:
            logger.warning(f"[素材] 同步异常: {type(e).__name__}: {e}")
            return False, f"同步异常：{type(e).__name__}"
        if st.ok and not st.skipped:
            logger.info(f"[素材] {st.line()}")
        elif not st.ok:
            logger.warning(f"[素材] {st.line()}")
        return st.ok, st.line()

    def _apply_icon_dirs(self) -> None:
        """把运行时缓存目录登记给 card.py（包内没有再找这里）。"""
        c = _card()
        if c is None or self.assets is None:
            return
        try:
            c.set_icon_dirs(self.assets.root)
        except Exception as e:
            logger.warning(f"[素材] 登记图标目录失败: {type(e).__name__}: {e}")

    async def _assets_then_prewarm(self) -> None:
        """启动顺序：素材同步 → 登记目录 → 预生成网格图。"""
        try:
            await self._asset_sync()
            self._apply_icon_dirs()
            await self._prewarm_grids()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"[素材] 启动流程异常: {type(e).__name__}: {e}")

    @filter.command("洛克素材")
    async def cmd_roco_assets(self, event: AstrMessageEvent):
        """洛克素材 —— 看素材状态；洛克素材 更新 —— 强制重新拉一次"""
        raw = str(getattr(event, "message_str", "") or "")
        force = any(w in raw for w in ("更新", "同步", "重下", "刷新"))
        if self.assets is None:
            yield event.plain_result("素材模块没加载起来（asset_store.py 不见了？）")
            return
        ok, line = await self._asset_sync(force=force)
        self._apply_icon_dirs()
        total = self.assets.count()
        yield event.plain_result(
            f"{'✅' if ok else '⚠️'} {line}\n"
            f"本地图标：{total} 张\n"
            f"缓存目录：{self.assets.root}\n"
            f"（没有图标也不影响查蛋，只是卡片上不显示精灵图）")

    async def _prewarm_grids(self) -> None:
        """启动预生成：所有蛋组、各赛季异色图先渲好（这些内容基本不变）。"""
        if not bool(self._cfg("grid_prewarm", True)):
            return
        if not (self._grid_enabled() and self._image_reply_on() and _grid() is not None):
            logger.info("[网格图] 预生成跳过（网格图关着或没 Pillow）")
            return
        t0 = time.time()
        done = 0
        failed = 0

        # ① 所有蛋组：一张图装完（跟在线查询完全一样，才能命中缓存）
        try:
            groups = sorted(self._all_groups())
        except Exception as e:
            groups = []
            logger.warning(f"[网格图] 蛋组列表读取失败: {type(e).__name__}: {e}")
        for grp in groups:
            try:
                cards = self._group_cards(grp)
                if cards:
                    pngs, _pages, _want, _total = await self._paginate_pngs(
                        header=f"蛋组 · {grp} · {len(cards)} 只",
                        cards_res=cards, cards_enc=[], per=len(cards), all_pages=True)
                    done += len(pngs)
            except Exception as e:
                failed += 1
                logger.warning(f"[网格图] 预生成蛋组「{grp}」失败: {type(e).__name__}: {e}")
            await asyncio.sleep(0)

        # ② 异色：常驻 + S1~S5 + 全部
        for season in ("S0", "S1", "S2", "S3", "S4", "S5", ""):
            try:
                c_res, c_enc = self._shiny_cards_pair(season)
                pngs, _pages, _want, _total = await self._paginate_pngs(
                    header=f"异色精灵 · {self._season_label(season)}",
                    cards_res=c_res, cards_enc=c_enc, all_pages=True)
                done += len(pngs)
            except Exception as e:
                failed += 1
                logger.warning(f"[网格图] 预生成异色「{season or '全部'}」失败: "
                               f"{type(e).__name__}: {e}")
            await asyncio.sleep(0)

        cost = time.time() - t0
        logger.info(f"[网格图] 预生成完成：{done} 张 / {len(groups) + 7} 组 · "
                    f"用时 {cost:.1f}s · 失败 {failed}")

    def _split_resident(self, rows: List[Dict[str, Any]]):
        """按赛季把行拆成（常驻, 奇遇）。"""
        res = [r for r in rows if str(r.get("season") or "S0") == "S0"]
        enc = [r for r in rows if str(r.get("season") or "S0") != "S0"]
        return res, enc

    def _shiny_args(self, raw: str):
        """「异色 s5 2」→ (赛季, 页码, 是否强制文字)。"""
        s = str(raw or "").lstrip("/#").strip()
        want_text = bool(re.search(r"(文字|文本|纯文字)", s))
        s = re.sub(r"(纯文字|文字|文本)", " ", s)
        season = ""
        m = re.search(r"(?:[sS]\s*([1-5])|第?\s*([1-5一二三四五])\s*赛季?)", s)
        rest = s
        if m:
            g = m.group(1) or m.group(2)
            n = self.CN_NUM.get(g) or (int(g) if str(g).isdigit() else 0)
            season = f"S{n}" if n else ""
            rest = (s[:m.start()] + " " + s[m.end():]).strip()
        elif ("全部" in s) or ("所有" in s):
            rest = re.sub(r"(全部|所有)", " ", s).strip()
        pm = re.search(r"(?:第\s*)?(\d{1,3})\s*页?", rest)
        page = int(pm.group(1)) if pm else 0
        return season, page, want_text

    async def _shiny_result(self, event: Any, season: str = "", page: int = 0):
        """异色名单：左常驻 / 右奇遇的网格图，出不了就发原来的文字版。"""
        text = self._shiny_report(season)
        # 指定赛季 → **只发这个赛季**（单栏，不再把常驻塞在左边）；
        # 不指定 → 左常驻 / 右全部奇遇
        if season and season != "S0":
            rows_res, rows_enc = [], self._book_rows(season)
        elif season == "S0":
            rows_res, rows_enc = self._book_rows("S0"), []
        else:
            rows_res = self._book_rows("S0")
            rows_enc = [r for r in self._book_rows("") if str(r.get("season")) != "S0"]
        if not rows_res and not rows_enc:
            return await self._say(event, text)
        if not (self._grid_enabled() and self._image_reply_on() and _grid() is not None):
            return await self._say(event, text)

        cards_res, cards_enc = self._shiny_cards_pair(season)
        label = self._season_label(season)
        return await self._emit_panels(
            event, header=f"异色精灵 · {label}", text=text,
            cards_res=cards_res, cards_enc=cards_enc,
            caption_lead=f"异色精灵 · {label}", page=page,
            total_forms=(len(self._book_rows(season)) if season
                         else len(self._book_rows(""))))

    #: 中文数字 → 赛季号
    CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5}

    @filter.regex(r"^\s*[/#]?\s*(?:(?:查询|查)\s*)?(?:异色|闪光)\s*(?:(?:[sS]\s*[1-5]|第?\s*[1-5一二三四五]\s*赛季?)|全部|所有)?\s*(?:(?:第\s*)?\d{1,3}\s*页?)?\s*(?:纯文字|文字|文本)?\s*$")
    async def on_shiny_by_season(self, event: AstrMessageEvent):
        """异色 / 异色 s5 / 异色 s5 2 / 异色全部 3 —— 网格图看异色精灵（分页）"""
        raw = str(getattr(event, "message_str", "") or "")
        season, page, want_text = self._shiny_args(raw)
        if want_text:
            yield await self._say(event, self._shiny_report(season))
            return
        yield await self._shiny_result(event, season, page)

    @filter.regex(r"^\s*[/#]?\s*[sS]\s*[1-5]\s*(?:异色|闪光)\s*(?:(?:第\s*)?\d{1,3}\s*页?)?\s*(?:纯文字|文字|文本)?\s*$")
    async def on_shiny_by_season2(self, event: AstrMessageEvent):
        """s5 异色 / s5 异色 2（赛季写前面）"""
        raw = str(getattr(event, "message_str", "") or "")
        season, page, want_text = self._shiny_args(raw)
        if want_text:
            yield await self._say(event, self._shiny_report(season))
            return
        yield await self._shiny_result(event, season, page)

    # ---------------------------------------------------------------- 帮助菜单
    MENU_HEAD = "🥚 洛克小肥鱼 · 可用指令"

    MENU_BASIC = (
        "—————— 查蛋 ——————\n"
        "查询 火花               区间数/蛋组/进化链/身高体重/过线值\n"
        "查蛋 火花               跟「查询」完全一样\n"
        "/查询火花               不加空格也行（前面带斜线）\n"
        "查询 火神               进化链上任意名字都行\n"
        "查询 鸭吉吉             多形态会列出每种规格\n"
        "查询 拟人组             按蛋组列全部精灵（一阶段名称）\n"
        "查询 组                 看有哪些蛋组、各多少只\n"
        "查询 水系               系别池（系别 / 属性都认）\n"
        "查询 火花 技能          看技能\n"
        "0.32 2.12               身高体重查蛋（身高按米算）\n"
        "34/3.617                身高厘米 + 体重千克（斜杠也行）\n"
        "34 3617                 整数体重按克算\n"
        "（查蛋会显示真实孵化概率，低于 1% 默认隐藏）"
    )

    MENU_SHINY = (
        "—————— 异色名单（网格图）——————\n"
        "异色                     全部赛季的异色精灵\n"
        "异色 s5                  只看 S5（头像=异色立绘，四角小图标=一阶段/蛋/异色蛋）\n"
        "异色 s5 2                翻到第 2 页（一页 16 只）\n"
        "异色全部 3               全部赛季的第 3 页\n"
        "异色 s5 文字             强制发文字版名单\n"
        "（头像外圈颜色 = 蛋组；紫=异色 · 青=异色蛋 · 橙=首领化）"
    )

    MENU_GEN = (
        "—————— 遗传（子代奖牌）——————\n"
        "洛克 遗传 小夜 母 4.9    一只 + 体重，看能配谁\n"
        "治愈兔100%              单值身高（体重按同体型补齐，配偶补极值）\n"
        "治愈兔 100% 100%        身高% + 体重%\n"
        "火红尾 0% 火红尾 0%     两只都写（直接发，不用指令）\n"
        "百分号写 ％ / ﹪ / ٪ 都认\n"
        "⚠ 只有雌性的（大耳帽兜 / 小夜 / 水蓝蓝…）不能自配，父本自动换同蛋组"
    )

    MENU_TAIL = (
        "—————— 其它 ——————\n"
        "帮助 / 菜单              看这张卡片\n"
        "UID 503671642           查游戏角色（注册时间/家园/收集度）\n"
        "诊断图标 蹦蹦种子        这个形态用的是哪几张图\n"
        "回复默认都是图片         配置里关掉 reply_as_image 就发文字\n"
        f"版本                     v{VERSION}（查UID 走洛克魔法书；市集推送/查ID/花种已删）"
    )

    #: 完整版菜单（所有本地功能都在，不按权限裁剪）
    MENU = "\n".join([MENU_HEAD, MENU_BASIC, MENU_SHINY, MENU_GEN, MENU_TAIL])

    async def _menu_for(self, event: Any) -> str:
        return self.MENU

    FORMAT_HINTS = {
        "查询": ("格式：查询 火花（查蛋 也一样）\n"
                 "进化链上任意名字都行：查询 火神 / 查询 焰火\n"
                 "记不全也行：查询 翡翠母 / 查询 水母\n"
                 "打拼音首字母也行：查询 fcsm（翡翠水母）/ 查询 dle（豆粒鹅）\n"
                 "查蛋组：查询 拟人组 / 查询 拟人 / 查询 海洋"),
        "查蛋": "格式：查蛋 火花\n和「查询」完全一样，斜杠可加可不加",
    }

    # ---------------------------------------------------------------- 指令

    def _cmd_parts(self, event) -> list:
        """['/标','Z123','黑','备注'] → ['标','Z123','黑','备注']"""
        prefix = str(self._cfg("wake_prefix", "/") or "/")
        raw = (getattr(event, "message_str", "") or "").strip()
        if raw.startswith(prefix):
            raw = raw[len(prefix):].strip()
        return raw.split()

    def _cmd_args(self, event) -> str:
        """把 /查询 火花 → 返回 "火花"（去掉前缀和指令名）"""
        parts = self._cmd_parts(event)
        return " ".join(parts[1:]).strip() if len(parts) > 1 else ""

    def _is_private(self, event) -> bool:
        """当前消息是不是私聊（aiocqhttp 的 umo 里 FriendMessage / GroupMessage）"""
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if "FriendMessage" in umo or "PrivateMessage" in umo or "friend" in umo.lower():
            return True
        if "GroupMessage" in umo or "group" in umo.lower():
            return False
        # 兜底：看 message_obj 里有没有 group_id
        obj = getattr(event, "message_obj", None)
        if obj is not None and getattr(obj, "group_id", None):
            return False
        return True

    # AstrBot 在派发前已经剥掉了 / 前缀，插件这边不能再校验前缀（否则恒为 False）
    COMMAND_WORDS = ("查询", "查蛋", "帮助", "菜单", "异色", "闪光",
                     "洛克", "诊断图标")

    def _looks_like_command(self, text: str) -> bool:
        t = str(text or "").lstrip()
        return any(t.startswith(w) for w in self.COMMAND_WORDS)

    @filter.command("帮助")
    async def cmd_help(self, event: AstrMessageEvent):
        yield await self._say(event, await self._menu_for(event))

    @filter.command("菜单")
    async def cmd_menu(self, event: AstrMessageEvent):
        """和 /帮助 同一张卡片（以前只注册了「帮助」，「菜单」发出去一点反应都没有）。"""
        yield await self._say(event, await self._menu_for(event))

    # ---------------------------------------------------------------- 洛克 遗传
    GENETICS_HELP = (
        "🧬 遗传计算（子代奖牌）\n"
        "用法：洛克 遗传 <精灵> <公|母> <体重kg>\n"
        "例：  洛克 遗传 呆呆铃 公 2.08\n"
        "　　  洛克 遗传 小夜 母 4.9\n\n"
        "也可以直接发（不用指令）：\n"
        "　　  治愈兔100%          单个数字=身高%，体重按同体型补齐、配偶补极值\n"
        "　　  治愈兔0.82          写真实身高（米），自动反推成 %\n"
        "　　  治愈兔 100% 100%    身高% + 体重%\n"
        "　　  治愈兔 100% 火红尾 0%   两只一起写\n"
        "百分号写 ％ / ﹪ / ٪ 都认（自动当 %）。\n\n"
        "说明：奖牌是子代出生时按【身高档 + 体重%】判的，一次配对就能定，\n"
        "　　　这份规则里没有「繁育几代」的模型，所以算的是「这一对能不能出奖牌」。")

    #: 规则2 触发时体重锁到的位置（大块头满端 / 小不点低端）
    RULE2_TEXT = {"big": "99.17%", "small": "≤2%"}

    # ---------------------------------------------------------------- 遗传（直接发两只）
    @filter.regex(r"^[\s\S]{3,200}$")
    async def on_genetics_pair(self, event: AstrMessageEvent):
        """整条消息 = 两只已知精灵 + 可选数值 → 直接回遗传结果。

        解析不出来就**静默**（不干扰聊天）；只有明显是遗传输入但数据有错时才提示一次。
        """
        # 遗传总开关：关掉后整段遗传计算都不响应
        if not bool(self._cfg("genetics_enabled", True)):
            return
        if not bool(self._cfg("genetics_auto", True)):
            return
        raw = (getattr(event, "message_str", "") or "").strip()
        if not raw or raw[:1] in ("/", "#"):
            return
        g = _genetics_instance()
        if g is None or not g.ready:
            return
        try:
            res = g.parse_pair(
                raw, single_height=bool(self._cfg("genetics_single_height", True)))
        except Exception as e:                               # noqa: BLE001
            logger.warning(f"[遗传] 解析异常: {type(e).__name__}: {e}")
            return
        if not res.get("ok"):
            if res.get("looks_like") and res.get("error"):
                try:
                    event.stop_event()
                except Exception:                            # noqa: BLE001
                    pass
                yield await self._say(event, res["error"])
            return
        if res.get("auto_mate"):
            try:
                self._fix_auto_mate(g, res)
            except Exception as e:                           # noqa: BLE001
                logger.warning(f"[遗传] 性别校正失败: {type(e).__name__}: {e}")
        try:
            text = self._genetics_pair_text(g, res["a"], res["b"])
        except Exception as e:                               # noqa: BLE001
            logger.warning(f"[遗传] 计算异常: {type(e).__name__}: {e}")
            return
        # 已经给出遗传结果 → 阻止后续 handler（裸名字查询等）重复响应
        try:
            event.stop_event()
        except Exception:                                    # noqa: BLE001
            pass
        yield await self._say(event, text)

    def _genetics_pair_text(self, g: Any, a: Dict[str, Any],
                            b: Dict[str, Any]) -> str:
        """两只精灵 → 子代结果 + 两种父母顺序的推演。"""
        lines: List[str] = []
        # 百分比统一留 2 位（真实值换算过来会是 0.714286 这种长尾）
        _num = lambda v: f"{round(float(v), 2):g}"
        _fmt = lambda x: (f"身高 {_num(x['h'])}%{'（默认）' if x['h_default'] else ''}"
                          f"　体重 {_num(x['w'])}%{'（默认）' if x['w_default'] else ''}"
                          f"　声音 {x['db']}{'（默认）' if x['db_default'] else ''}")
        a, b, _gn, _calc_ok = self._fix_genetics_roles(g, a, b)
        lines.append(f"🧬 遗传 · {a['name']} × {b['name']}")
        lines.extend(_gn)
        if not _calc_ok:
            return "\n".join(lines)

        def _real(x: Dict[str, Any]) -> str:
            """按百分比反算成米/kg，挂在括号里方便对游戏面板。"""
            _r = g.get(x["name"]) or {}
            _h, _w = _r.get("h_stage1"), _r.get("w_mon")
            _bits = []
            if _h:
                _v = _h[0] + (float(x["h"]) / 100.0) * (_h[1] - _h[0])
                _bits.append(f"{_v:.2f}m")
            if _w:
                _v = _w[0] + (float(x["w"]) / 100.0) * (_w[1] - _w[0])
                _bits.append(f"{_v:g}kg")
            return f"（{' / '.join(_bits)}）" if _bits else ""
        lines.append(f"父 {a['name']}　{_fmt(a)}{_real(a)}")
        lines.append(f"母 {b['name']}　{_fmt(b)}{_real(b)}")
        # 输出只留「父 / 母 / 蛋组 / 子代 / 推演」，解析过程那些说明（反推行、
        # 「带 % 按身高% 处理」「体重按同一体型补齐」「配偶按方向补极值」）不再打，
        # 需要原理看 更新说明/CHANGELOG 就行（v2.6.3 按用户要求精简）。
        _nb = [x["name"] for x in (a, b) if not g.breedable(x["name"])]
        if _nb:
            lines.append(f"⚠ {'、'.join(dict.fromkeys(_nb))} 源数据标了不可繁殖")
        _ea = set(g.get(a["name"]).get("egg") or []) if g.get(a["name"]) else set()
        _eb = set(g.get(b["name"]).get("egg") or []) if g.get(b["name"]) else set()
        if _ea and _eb:
            if not (_ea & _eb):
                lines.append(f"⚠ 蛋组没有交集（{'/'.join(sorted(_ea))} vs "
                             f"{'/'.join(sorted(_eb))}），配不了")
            else:
                lines.append(f"蛋组交集　{'/'.join(sorted(_ea & _eb))}")

        r = self._gen_pair(g, a, b)
        # 反向顺序只在两边都能互换性别时才推：只有雌性的当不了父本（v2.6.5）
        r2 = None
        if a["name"] != b["name"]:
            if (self._species_gender(b["name"]) != "female"
                    and self._species_gender(a["name"]) != "male"):
                r2 = self._gen_pair(g, b, a)

        lines.append("")
        lines.append("━━━ 子代 ━━━")
        if r.get("hatch_h") is not None:
            # 「档位」才是子代**实际**孵出的身高%（游戏里量出来的那个），
            # 「父母平均」只是公式中间值 —— 量化会把它抬到满档/空档，
            # 奖牌和「等效」都按档位判，所以档位放前面（v2.6.4）。
            _ext = ("满档" if r.get("height_at_extreme") == "max"
                    else "空档" if r.get("height_at_extreme") == "min" else "")
            _tag = f"，{_ext}" if _ext else ""
            lines.append(f"身高　档位 {r.get('hatch_pct', 0):.0f}%"
                         f"（{r['hatch_h']} m{_tag}）")
        else:
            lines.append("身高　无档位数据（该物种缺一阶段身高区间）")
        lines.append(f"体重　{r['child_w_pct_mean']:.2f}%"
                     f"（{r['child_w_pct_lo']:.1f}~{r['child_w_pct_hi']:.1f}）")
        _dist = r.get("egg_w_dist")      # 母本缺蛋尺子时是 None，后面统一判空
        if _dist:
            # 概率四舍五入成 0% 的档位不列（看着像坏数据）；全滤掉就退回范围模式
            _full = list(_dist)
            _dist = [(g, p) for g, p in _full if p * 100 >= 0.5]
            if _dist and len(_dist) <= 5:
                # 档数少：逐档列概率（菇菇丁这种 3 档很适合）
                _fr = self._full_weight_rate(r)
                _fr_txt = f"　满重率 {_fr * 100:.2f}%" if _fr is not None else ""
                lines.append("蛋重　" + "　".join(
                    f"{_g2kg(g)} kg（{p * 100:.1f}%）" for g, p in _dist) + _fr_txt)
            else:
                # 档数多（蛋尺子大）或全被滤掉：只给范围 + 中心，不刷屏
                # 范围用 ±2% 包络的两个端点（egg_w_g_lo/hi），不要拿 dist 的
                # min~max —— 宽尺子时 dist 会被 min_prob 截到中心附近几克，
                # 中心值反而落在范围外面（v2.6.5 修）
                _gs = [g for g, _ in _full]
                _g_lo = r.get("egg_w_g_lo") or min(_gs)
                _g_hi = r.get("egg_w_g_hi") or max(_gs)
                _g_mid = r.get("egg_w_g")
                _fr = self._full_weight_rate(r)
                _fr_txt = f"，满重率 {_fr * 100:.2f}%" if _fr is not None else ""
                lines.append(f"蛋重　{_g2kg(_g_mid)} kg"
                             f"（{_g2kg(_g_lo)}~{_g2kg(_g_hi)} kg，"
                             f"{_g_hi - _g_lo + 1} 档{_fr_txt}）")
        else:
            _eg = r.get("egg_w_g")
            _ekg = r.get("child_egg_w_kg")
            if _eg is not None:
                lines.append(f"蛋重　{_g2kg(_eg)} kg")
            elif _ekg is not None:
                lines.append(f"蛋重　{_ekg} kg")
            else:
                # 母本基础形态没有蛋尺子（88/538 个物种）→ 明确说一声，别静悄悄少一行
                lines.append("蛋重　（母本基础形态无蛋重数据，算不了）")
        v = g.voice(a["db"], b["db"])
        if v:
            # 只显示结果数字，不print公式、不带「婉转声/粗嗓门」标签
            lines.append(f"声音　{v['child_db']}")
        _medals = []
        if r["p_small"] > 0:
            _medals.append(f"小不点 {r['p_small'] * 100:.1f}%")
        if r["p_big"] > 0:
            _medals.append(f"大块头 {r['p_big'] * 100:.1f}%")
        if _medals:
            lines.append("奖牌　" + "　".join(_medals))
        elif r2 is not None:
            # 母本决定子代物种 → 反过来配，身高尺子不一样，可能就有牌了
            _m2 = []
            if r2.get("p_small", 0) > 0:
                _m2.append(f"小不点 {r2['p_small'] * 100:.1f}%")
            if r2.get("p_big", 0) > 0:
                _m2.append(f"大块头 {r2['p_big'] * 100:.1f}%")
            if _m2:
                lines.append(f"反向（父={b['name']} 母={a['name']}）"
                             + "　".join(_m2))

        # ---- 多代推演（一行式，含声音奖牌代数）----
        if not bool(self._cfg("genetics_predict_enabled", True)):
            lines.append("")
            lines.append(f"—— 公式与实测数据：{SOURCE_BILI_GENETICS} ——")
            return "\n".join(lines)          # 关掉子代预测：只给这一胎的结果
        lines.append("")
        lines.append("━━━ 多代推演 ━━━")
        lines.append(f" 父={a['name']}　母={b['name']} ")
        _auto = bool((a or {}).get("auto_mate") or (b or {}).get("auto_mate"))
        lines.extend(self._gen_line(g, r, both=_auto))
        if r2 is not None:
            lines.append("")
            lines.append(f" 父={b['name']}　母={a['name']} ")
            lines.extend(self._gen_line(g, r2, both=_auto))

        lines.append("")
        lines.append(f"—— 公式与实测数据：{SOURCE_BILI_GENETICS} ——")
        return "\n".join(lines)

    def _gen_pair(self, g: Any, fa: Dict[str, Any],
                  mo: Dict[str, Any]) -> Dict[str, Any]:
        """按「第一只=父、第二只=母」算一次。"""
        _f = g.resolve(fa["name"])
        _f["p_h"], _f["p_w"] = fa["h"] / 100.0, fa["w"] / 100.0
        _f["db"] = fa.get("db")          # 不塞进去 pair() 就算不出子代分贝
        _m = g.resolve(mo["name"])
        _m["p_h"], _m["p_w"] = mo["h"] / 100.0, mo["w"] / 100.0
        _m["db"] = mo.get("db")
        # 包络走配置（genetics_weight_noise，默认 2.0 —— 蛋重/体重同一个公式）
        try:
            _nz = max(0.0, float(self._cfg("genetics_weight_noise", 2.0)))
        except (TypeError, ValueError):
            _nz = 3.0
        return g.pair(_f, _m, noise=_nz)

    def _gen_line(self, g: Any, r: Dict[str, Any],
                  both: bool = True) -> List[str]:
        """一行式推演（紧凑）。

        `both=True`（只发一只、自动补配偶）→ 大块头 / 小不点两行都给；
        `both=False`（显式两只）→ 只给「离得近」的那一边（代数小者，一样近取小不点）。

        格式：`小不点 5代 小婉5代 配0/0 ·四代等效`
          名称  代数  组合奖牌 默认配偶  等效提示
        """
        out: List[str] = []
        _rows: List[tuple] = []
        _db0 = int(r.get("child_db", 0) or 0)
        for _t in ("small", "big"):
            _ph, _pw = (100.0, 100.0) if _t == "big" else (0.0, 0.0)
            _base = r.get("child_species") or ""
            # 起点用**子代真实孵出的身高%**（hatch_pct），不要用父母平均的那个中间值：
            # 平均 87.5% 量化后可能就是满档 100%，拿 87.5% 往下推会把「这一胎已经满身高」
            # 的情况算慢一代，和下面「等效」的判定自相矛盾（v2.5.6 修）。
            _hpct = r.get("hatch_pct")
            _start_h = (float(_hpct) / 100.0 if _hpct is not None
                        else r["child_h_pct_mean"] / 100.0)
            start = {
                "name": _base, "rec": g.get(_base) or {},
                "p_h": _start_h,
                "p_w": r["child_w_pct_mean"] / 100.0,
                "egg": list((g.get(_base) or {}).get("egg") or []),
            }
            gi = g.generations(start, _t, partner_h_pct=_ph,
                               partner_w_pct=_pw, max_gen=20)
            # 代数口径：**这一胎本身就是第 1 代**。
            # 所以「这一胎就带牌」→ 第 1 代；再配 n 次才带牌 → 第 n+1 代。
            # 「带牌」按**有概率**算（不要求中心值达标）：
            #   体重 97.5% + 2% 包络 = 99.5 ≥ 98 → 有概率 → 算达标
            _pr_big = (r.get("height_at_extreme") == "max"
                       and (r.get("p_big") or 0) > 0)
            _pr_small = (r.get("height_at_extreme") == "min"
                         and (r.get("p_small") or 0) > 0)
            _this_ok = _pr_big if _t == "big" else _pr_small
            if _this_ok:
                _g = 1
            elif gi["gen"]:
                _g = gi["gen"] + 1
            else:
                _g = None
            # 声音单独推演（配偶固定「同种满阶」= 100 dB）：
            #   ⌊(x + 100)/2⌋ 只会往 100 收敛，几代到 96 就是声音奖牌的代数。
            #   粗嗓门：配偶是 +100，压不下来 —— 只有子代本身 ≤−96 才算（0 代）。

            # 体重奖牌代数（原有逻辑，不动）
            # gi["gen"] 为 None 有两种：① 母本 base 压根没档位数据 ② 20 代内没堆到
            _has_stage = bool((g.get(_base) or {}).get("h_stage1"))

            # 声音**跟着迭代**：每代和「离 0 更远」的那个亲本生（搭档固定）。
            #   91 + 100 → 子代 95 → 再和 100 生 97 … 收敛到 100
            #   双方 −100 → 搭档也是 −100，子代恒定 −100，不会变正。
            _fa_db = int(r.get("father_db") or 0)
            _mo_db = int(r.get("mother_db") or 0)
            # 父母一正一负时，子代声音卡在中间 —— 两种牌子都要判
            _mixed = (_fa_db > 0 > _mo_db) or (_fa_db < 0 < _mo_db)
            _pdb = _fa_db if abs(_fa_db) >= abs(_mo_db) else _mo_db

            # 组合奖牌：大块头/小不点 × 婉转声/粗嗓门 = 大婉/大粗/小婉/小粗
            _cname = ""
            _cg = None
            if _mixed:
                _vp, _gp = g.voice_iter(_db0, 100)
                _vn, _gn = g.voice_iter(_db0, -100)
                _names: List[str] = []
                _cgs: List[int] = []
                if _vp is not None:
                    _names.append("大婉" if _t == "big" else "小婉")
                    _cgs.append((_gp or 0) + 1)
                if _vn is not None:
                    _names.append("大粗" if _t == "big" else "小粗")
                    _cgs.append((_gn or 0) + 1)
                _snd_ok = bool(_names)
                if _g is not None and _names:
                    _cname = "/".join(_names)
                    _cg = max([_g] + _cgs)
            else:
                _v_snd, _sg = g.voice_iter(_db0, _pdb)
                _snd_ok = _v_snd is not None
                if _snd_ok and _g is not None:
                    _up = _v_snd >= 96
                    _cname = (("大婉" if _up else "大粗") if _t == "big"
                              else ("小婉" if _up else "小粗"))
                    _cg = max(_g, (_sg or 0) + 1)

            # 「等效达标」提示：**只有「下一代真的能出牌」才算**（v2.5.6 修）
            # 等效的那一只 = 紧挨着带牌那一代的前一代，且它自己「身高到端 + 体重没过线」。
            _this_at_edge = (r.get("height_at_extreme") == ("max" if _t == "big"
                                                           else "min"))
            _chain = [{"gen": 1, "edge": _this_at_edge, "ok": _this_ok}]
            for _s in gi["steps"]:
                _chain.append({"gen": _s["gen"] + 1,
                               "edge": bool(_s["at_max"] if _t == "big"
                                            else _s["at_min"]),
                               "ok": bool(_s.get("maybe"))})
            _eq_txt = ""
            if _g is not None and _g >= 2 and (_g - 1) < len(_chain):
                _prev = _chain[_g - 2]
                _now = _chain[_g - 1]
                if _now["ok"] and _prev["edge"] and not _prev["ok"]:
                    _cn = "一二三四五六七八九十"
                    _n = _prev["gen"]
                    _ntxt = f"{_cn[_n - 1]}代" if 1 <= _n <= 10 else f"{_n}代"
                    _eq_txt = f"{_ntxt}等效"

            # ---- 组一行（紧凑，不换行）----
            # 例：小不点 5代 小婉5代 配0/0 · 4代等效
            _bits: List[str] = []
            if _g is not None:
                _bits.append(f"{_g}代")
            else:
                _bits.append("缺档位" if not _has_stage else "20代未达")
            if _cg is not None:
                _bits.append(f"{_cname}{_cg}代")
            else:
                _bits.append("双牌✗")
            _bits.append(f"配{_ph:g}/{_pw:g}")
            if _eq_txt:
                _bits.append(f"·{_eq_txt}")
            # 离哪边近就排前面（代数小 = 更近；没达标按最远算）
            _rows.append(((_g if _g is not None else 999),
                          0 if _t == "small" else 1,
                          f"{self._gen_tname(_t)} " + " ".join(_bits)))
        _rows.sort(key=lambda x: (x[0], x[1]))
        # 显式两只：只留最近的那一边（「数据已经有一个目标」就别再列另一头）
        if not both:
            # 显式两只：按「双亲身高在哪一端」定方向（v2.7.8）
            #   都 ≥50% → 冲大块头，只留大块头
            #   都 <50% → 冲小不点，只留小不点
            #   一高一低（跨中线）→ 方向不明，两边都留
            _fh = float(r.get("father_h_pct") or 0)
            _mh = float(r.get("mother_h_pct") or 0)
            if _fh >= 50 and _mh >= 50:
                _rows = [x for x in _rows if x[1] == 1]
            elif _fh < 50 and _mh < 50:
                _rows = [x for x in _rows if x[1] == 0]
        out = [x[2] for x in _rows]
        return out

    @staticmethod
    def _gen_tname(t: str) -> str:
        return "小不点" if t == "small" else "大块头"

    def _gen_steps(self, g: Any, fa: Dict[str, Any], mo: Dict[str, Any],
                   r: Dict[str, Any], target: str) -> List[str]:
        """从「这一胎」起步，每代配一个同方向的极值配偶，推到达标。"""
        out: List[str] = []
        _ph, _pw = (0.0, 0.0) if target == "small" else (100.0, 100.0)
        _tname = self._gen_tname(target)
        _base = (g.get(mo["name"]) or {}).get("base") or mo["name"]
        out.append(f"起点：这一胎（身高 "
                   f"{r.get('hatch_pct') if r.get('hatch_pct') is not None else r['child_h_pct_mean']:.2f}% / "
                   f"体重 {r['child_w_pct_mean']:.2f}%）")
        start = {
            "name": _base,
            "rec": g.get(_base) or {},
            "p_h": ((float(r["hatch_pct"]) / 100.0)
                    if r.get("hatch_pct") is not None
                    else r["child_h_pct_mean"] / 100.0),
            "p_w": r["child_w_pct_mean"] / 100.0,
            "egg": list((g.get(_base) or {}).get("egg") or []),
        }
        gi = g.generations(start, target, partner_h_pct=_ph,
                           partner_w_pct=_pw, max_gen=20)
        out.append("代　身高%　身高　　体重%　　达标")
        for s in gi["steps"]:
            _h = s["hatch_h"] if s["hatch_h"] is not None else "—"
            out.append(f"{s['gen']}　{s['h_pct']:.0f}%　{_h}m　　"
                       f"{s['w_pct']:.1f}%　"
                       f"{'是　✓' if s['ok'] else '否'}")
        if gi["gen"]:
            out.append(f"→ 第 {gi['gen']} 代出{_tname}")
        else:
            out.append(f"→ {len(gi['steps'])} 代内没堆到线")
        return out

    @filter.command("洛克")
    async def cmd_roco(self, event: AstrMessageEvent, arg: str = ""):
        """洛克 遗传 <精灵> <公|母> <体重>

        用「主命令 + 手动分派」而不是 command_group：
        各版本 AstrBot 的 command_group 触发行为不完全一致，手动分派不会重复触发，
        效果一样（「洛克 遗传 …」照样能用，空格照常解析）。
        """
        raw = str(arg or "").strip()
        parts = [x for x in re.split(r"[\s　]+", raw) if x]
        if parts and parts[0] in ("洛克",):
            parts = parts[1:]
        if not parts or parts[0] not in ("遗传", "genetics", "Genetics"):
            yield await self._say(event, self.GENETICS_HELP)
            return
        yield await self._say(event, self._genetics_reply(parts[1:]))

    def _genetics_reply(self, args: List[str]) -> str:
        """遗传计算的文字出口。任何异常都转成提示，不往上抛。"""
        if not args:
            return self.GENETICS_HELP
        name = args[0]
        gender = ""
        weight: Optional[float] = None
        height: Optional[float] = None
        db_f: Optional[int] = None
        db_m: Optional[int] = None
        _nums: List[float] = []
        _norm = getattr(_genetics(), "normalize_pct", lambda x: str(x))
        for a in args[1:]:
            a = _norm(a).strip()
            if a in ("公", "雄", "male", "M", "m"):
                gender = "公"
            elif a in ("母", "雌", "female", "F", "f"):
                gender = "母"
            else:
                # 分贝可以写成 db=120 / 120db
                _s = str(a)
                if _s.lower().startswith("db="):
                    try:
                        db_f = int(float(_s.split("=", 1)[1]))
                    except (TypeError, ValueError):
                        pass
                    continue
                if _s.lower().endswith("db"):
                    _s = _s[:-2]
                _s = _s.replace("%", "")      # 100％ 也当 100 用（这个口子是 kg）
                try:
                    _nums.append(float(_s))
                except (TypeError, ValueError):
                    pass
        # 约定：第1个数=体重，第2个(<5)=身高，第3个(或 |x|≥10 的)=分贝
        if _nums:
            weight = _nums[0]
        for v in _nums[1:]:
            if abs(v) >= 10 and db_f is None:
                db_f = int(v)
            elif abs(v) < 5 and height is None:
                height = v
        if not gender:
            gender = "公"          # 没写就按公本算（列母本是主用法）
        try:
            g = _genetics_instance()
            if g is None or not g.ready:
                return ("遗传数据没加载起来（genetics_species.json 缺失或坏了）。\n"
                        "把压缩包里的 data/species.json 放到插件目录、改名 "
                        "genetics_species.json 就能用。")
            if not g.get(name):
                return (f"「{name}」不在这份遗传数据里（711 种）。\n"
                        f"可能是新精灵、或名字写法不同（源数据里有「（xx的样子）」这类形态名）。")
            if not g.breedable(name):
                return f"「{name}」不能生蛋（源数据标了不可繁殖），算不了子代。"
            me = g.resolve(name, h=height, w=weight)
            rn = me["name"]
            w_rng = me["w_range"]
            lines: List[str] = []
            _sex = self._species_gender(rn)
            if _sex == "female" and gender == "公":
                return (f"「{rn}」只有雌性（100% ♀），当不了公本。\n"
                        f"用「洛克 遗传 {rn} 母 <体重kg>」算它的母本侧，"
                        f"父本要换同蛋组的其它精灵（直接发「{rn}100%」也会自动帮你换）。")
            if _sex == "male" and gender == "母":
                return (f"「{rn}」只有雄性（100% ♂），当不了母本。\n"
                        f"用「洛克 遗传 {rn} 公 <体重kg>」算它的父本侧。")
            if _sex:
                lines.append(f"ℹ {rn} 只有{'雌' if _sex == 'female' else '雄'}性"
                             f"（{'100% ♀' if _sex == 'female' else '100% ♂'}）")
            if weight is None:
                if not w_rng:
                    return f"「{rn}」缺体重区间，也还没给体重，算不出来。\n用法：洛克 遗传 {rn} {gender} <体重kg>"
                lines.append(f"🧬 遗传 · {rn}（{gender}）")
                lines.append(f"没给体重 —— 用法：洛克 遗传 {rn} {gender} <体重kg>")
                lines.append(f"该物种体重区间：{w_rng[0]}~{w_rng[1]} kg")
                return "\n".join(lines)
            lines.append(f"🧬 遗传 · {rn}（{gender}）")
            if me["p_w"] is None:
                lines.append(f"体重 {weight:g} kg —— 但这份数据没有「{rn}」的体重区间，算不出体重%。")
                lines.append("（源数据里 676/711 种有体重区间；新精灵常缺，需要手工补 --f-range）")
                return "\n".join(lines)
            lines.append(f"体重 {weight:g} kg → {me['p_w'] * 100:.2f}%"
                         f"（区间 {w_rng[0]}~{w_rng[1]} kg）")
            if me.get("h_range"):
                lines.append(f"一阶段身高区间 {me['h_range'][0]}~{me['h_range'][1]} m")
            lines.append(f"蛋组 {' / '.join(me['egg']) if me['egg'] else '未知'}")
            lines.append("")
            lines.append("⚠ 奖牌不是「传」下来的：子代出生时按【身高档 + 体重%】当场判定。")
            lines.append("　但身高% 每代按 (父+母)/2 迭代，所以「几代能堆到线」是可以算的。")

            # ---- 多代推演：每代配一个「同方向的极值配偶」----
            _iter = dict(me)
            _h_note = ""
            if _iter.get("p_h") is None:
                _iter["p_h"] = 0.0           # 没给身高 → 按最低档保守推演
                _h_note = "（没给身高，按最低档 0% 保守推演）"
            # 体重在区间下半 → 冲小不点；上半 → 冲大块头
            _target = "small" if (me.get("p_w") or 0) < 0.5 else "big"
            if _target == "big":
                _ph, _pw = 100.0, 98.0
                _tname = "大块头"
            else:
                _ph, _pw = 0.0, 0.0
                _tname = "小不点"
            lines.append("")
            lines.append(f"━━━ 多代推演 · 目标 {_tname} ━━━")
            lines.append(f"前提：每代留最优子代，再配一个"
                         f"「身高{_ph:g}% + 体重{_pw:g}%」的配偶{_h_note}")
            try:
                gi = g.generations(_iter, _target, partner_h_pct=_ph,
                                   partner_w_pct=_pw, max_gen=20)
                lines.append("代　身高%　　身高　　满档/空档　体重%　　规则2　有概率/稳了")
                for s in gi["steps"]:
                    _edge = ("是" if (s["at_max"] if _target == "big" else s["at_min"])
                             else "否")
                    # 达标列按「有概率」判（和结论口径一致）：
                    #   ✓ = ±2% 包络能覆盖到线（maybe）；✓✓ = 中心值已过线（稳了）
                    _mark = ("✓✓" if s["ok"] else
                             ("✓" if s.get("maybe") else ""))
                    lines.append(
                        f"{s['gen']}　{s['h_pct']:.1f}%　"
                        f"{s['hatch_h'] if s['hatch_h'] is not None else '—'}m　"
                        f"{_edge}　{s['w_pct']:.2f}%　"
                        f"{'是' if s['rule2'] else '否'}　"
                        f"{_mark}")
                if gi["gen"]:
                    _s = gi["steps"][-1]
                    _why = (f"规则2 触发：双亲身高都到端 → 体重锁至 "
                            f"{self.RULE2_TEXT[_target]}" if _s.get("rule2")
                            else "体重逐代累积到位")
                    lines.append("")
                    _s2 = gi["steps"][-1] if gi["steps"] else {}
                    _st = ("稳了" if _s2.get("ok")
                           else "有概率（±2% 包络能覆盖到线）")
                    lines.append(f"→ 第 {gi['gen']} 代起{_st}能出{_tname}　（{_why}）")
                else:
                    lines.append("")
                    lines.append(f"→ {len(gi['steps'])} 代内没堆到线，"
                                 f"起始点离目标太远或该物种档数太少")
                lines.append("⚠ 多代是按 p=(父+母)/2 反复迭代推的；"
                             "源 skill 只实测过单代，属数学外推。")
                lines.append("　现实成本：每代都得配到那一端的极值配偶。")
            except Exception as e:                           # noqa: BLE001
                logger.warning(f"[遗传] 多代推演失败: {type(e).__name__}: {e}")
                lines.append("（多代推演失败，先看下面的单代结果）")

            rows = g.partners(me, gender, limit=8)
            # 单性别精灵不能当对面那一端（只有雌性的不能当公本，反之亦然）
            _need = "female" if gender == "公" else "male"
            rows = [r for r in rows
                    if self._species_gender(str(r.get("mother") if gender == "公"
                                                else r.get("father") or "")) != _need]
            if not rows:
                lines.append("")
                lines.append("和谁都不在同一蛋组，配不了。")
                return "\n".join(lines)
            lines.append("")
            lines.append(f"可配{'母' if gender == '公' else '公'}本（{len(rows)} 个，按奖牌概率排）：")
            for i, r in enumerate(rows, 1):
                _egg = r.get("child_egg_w_kg")
                _h = r.get("hatch_h")
                bits = [f"子代体重 {r['child_w_pct_mean']:.2f}%"
                        f"（{r['child_w_pct_lo']:.1f}~{r['child_w_pct_hi']:.1f}）"]
                if _h is not None:
                    bits.append(f"身高 {_h} m（{r.get('hatch_pct', 0):.0f}%）")
                if _egg is not None:
                    _g = r.get("egg_w_g")
                    _glo = r.get("egg_w_g_lo")
                    _ghi = r.get("egg_w_g_hi")
                    if _g is not None and _glo is not None and _ghi is not None:
                        bits.append(f"蛋重 {_g2kg(_g)} kg"
                                    f"（{_g2kg(_glo)}~{_g2kg(_ghi)} kg）")
                    elif _egg is not None:
                        bits.append(f"蛋重 {_egg} kg")
                lines.append(f"{i}. {r['mother'] if gender == '公' else r['father']}"
                             f" {r.get('dex') or ''}".rstrip())
                lines.append("   " + "｜".join(bits))
                lines.append(f"   小不点 {r['p_small'] * 100:.1f}%｜"
                             f"大块头 {r['p_big'] * 100:.1f}%｜{r['rule']}")

            # 反解：想出小不点，公本体重% 最多多少（母本按 0% 算）
            if gender == "公" and w_rng:
                p_need = 4.0     # 子代均值 ≤2 → (父% + 0)/2 ≤ 2 → 父% ≤ 4
                kg_need = w_rng[0] + (p_need / 100.0) * (w_rng[1] - w_rng[0])
                cur = weight
                lines.append("")
                if cur > kg_need:
                    lines.append(f"💡 想出小不点：公本体重% 要 ≤{p_need:g}%"
                                 f"（≈{kg_need:.2f} kg），现在 {cur:g} kg，"
                                 f"还差 {cur - kg_need:.2f} kg（母本按 0% 算）")
                else:
                    lines.append(f"💡 想出小不点：公本已经 ≤{p_need:g}%（≈{kg_need:.2f} kg 以内），"
                                 f"配 0% 的母本就有一半以上机会（±1pp 包络）")
                lines.append("💡 想出大块头：双亲身高达标（≥98.5%）时体重会被锁到 99.2 平台"
                             "（规则2），否则要双亲体重% 都 ≥98")

            # ---- 声音奖牌（子代分贝 = ⌊(父+母)/2⌋）----
            lines.append("")
            lines.append("━━━ 声音奖牌 ━━━")
            lines.append("子代分贝 = ⌊(父 + 母) / 2⌋（奇数和向下取整）"
                         "　≥96 婉转声　≤−96 粗嗓门")
            if db_f is None:
                lines.append("给个分贝我就能反解：洛克 遗传 "
                             f"{rn} {gender} {weight:g} 120")
            else:
                _v1 = g.voice_need(db_f, "voice")
                _v2 = g.voice_need(db_f, "rough")
                lines.append(f"父本分贝 {db_f} → 母本要 ≥{_v1['need_min']}"
                             f" 才出婉转声（子代 ≥{_v1['thr']}）")
                lines.append(f"　　　　　　　{db_f} → 母本要 ≤{_v2['need_max']}"
                             f" 才出粗嗓门（子代 ≤{_v2['thr']}）")
                if db_m is not None:
                    _v = g.voice(db_f, db_m)
                    if _v:
                        lines.append(f"父 {db_f} + 母 {db_m} → 子代 {_v['child_db']}"
                                     f"（婉转声 {_v['p_voice'] * 100:.0f}% / "
                                     f"粗嗓门 {_v['p_rough'] * 100:.0f}%）")
            return "\n".join(lines)
        except Exception as e:                               # noqa: BLE001
            logger.warning(f"[遗传] 计算异常: {type(e).__name__}: {e}")
            return f"遗传计算出错了：{type(e).__name__}。换个写法试试，或看 /帮助。"

    @filter.regex(r"^\s*[\u4e00-\u9fa5A-Za-z0-9·]{2,12}\s*$")
    async def on_bare_species(self, event: AstrMessageEvent):
        """私聊里直接发精灵名字也能查；群里必须带 /"""
        if not bool(self._cfg("bare_name_private", True)):
            return
        if not self._is_private(event):
            return                      # 群聊不响应
        raw = (getattr(event, "message_str", "") or "").strip()
        # 私聊里直接发「帮助」「菜单」也出菜单（群里仍然要带 /，防止刷屏）
        if raw in ("帮助", "菜单", "help", "Help", "HELP"):
            yield await self._say(event, await self._menu_for(event))
            return
        if not raw or self._looks_like_command(raw):
            return
        rec = self._find_species(raw)
        if not rec:
            grp = self._match_group(raw)      # 私聊直接发「拟人组」也能出清单
            if grp is None:
                return                    # 不是精灵名 / 组名就闭嘴
            yield await self._group_reply(event, grp)
            return
        _t, _p = await self._species_payload(rec)
        yield await self._reply(event, _t, _p)

    @filter.regex(r"^\s*/?\s*\d+(?:\.\d+)?\s*[/\s,，、x×*]\s*\d+(?:\.\d+)?\s*$")
    async def on_bare_hw(self, event: AstrMessageEvent):
        """34/3.617、34 3.617、0.34 3.617 —— 身高/体重 查蛋（也认米）"""
        raw = (getattr(event, "message_str", "") or "").strip()
        prefix = str(self._cfg("wake_prefix", "/") or "/")
        body = raw[len(prefix):].strip() if raw.startswith(prefix) else raw
        hw = self._parse_hw(body)
        if not hw:
            return
        yield await self._identify_reply(event, hw)

    # ---------------------------------------------------------------- 精灵查询
    #: 命令词：查询 / 查蛋，中间空格随便。
    _SP_CMD_RE = re.compile(r"^\s*(?:查\s*询|查\s*蛋)(.*)$")

    def _sp_arg_from_text(self, raw: str):
        """从原始消息抠出查蛋参数。

        返回 None 表示「不是查蛋指令」；否则返回 (参数, 是不是风险写法)。

        风险写法 = 命令词后面既没有空格、也没看到斜线。
        AstrBot 派发前就把 `/` 剥掉了（见 COMMAND_WORDS 上面那段注释），
        所以「/查询火花」和「查询火花」在插件里长得一模一样，区分不了。
        这种写法不直接拒绝，交给 _species_result 判断：只有认得出精灵名
        或身高体重才回话，免得把闲聊吃掉。
        """
        s = str(raw or "").strip()
        prefix = str(self._cfg("wake_prefix", "/") or "/")
        had_prefix = False
        if prefix and s.startswith(prefix):
            s = s[len(prefix):].strip()
            had_prefix = True
        elif s.startswith("#"):
            s = s.lstrip("#").strip()
            had_prefix = True
        m = self._SP_CMD_RE.match(s)
        if not m:
            return None
        tail = m.group(1)
        has_sep = tail[:1] in (" ", "\t", "\u3000")
        arg = tail.strip()
        if not arg:
            return ("", False)
        return (arg, not has_sep and not had_prefix)

    # ---------------------------------------------------------------- 蛋组
    #: 「查询 拟人组」「查询 拟人」「查询拟人蛋组」都认
    GROUP_TAILS = ("蛋组", "组别", "组")
    #: 「查询 组」这种，列全部组名
    GROUP_LIST_WORDS = {"组", "组别", "蛋组", "所有组", "全部组", "组列表", "蛋组列表"}
    #: 数据里这些不是真蛋组（空 / 占位）
    #: 「未发现」= 不能生蛋（首领化 / 活动专属），不算蛋组，列表里不单列
    GROUP_JUNK = {"", "—", "-", "－", "--", "无", "未知", "待定", "?", "？", "其他",
                  "未发现"}

    def _all_groups(self) -> Dict[str, List[Dict[str, Any]]]:
        """蛋组名 → 属于它的记录列表（一次性建好，数据是静态的）。"""
        cached = getattr(self, "_group_cache", None)
        if cached is not None:
            return cached
        out: Dict[str, List[Dict[str, Any]]] = {}
        seen_names: Dict[str, set] = {}
        for rec in (self.ranges.get("species") or {}).values():
            seen = []
            for holder in [rec] + list(rec.get("variants") or []):
                for g in re.split(r"[/／、,，]", str(holder.get("蛋组") or "")):
                    g = g.strip()
                    if g in self.GROUP_JUNK:
                        continue
                    if g and g not in seen:
                        seen.append(g)
            for g in seen:
                out.setdefault(g, []).append(rec)
                seen_names.setdefault(g, set()).add(str(rec.get("精灵") or ""))
        # 官方表里还有一批「图鉴没收、但确实在某个蛋组」的精灵（呆呆铃 → 植物组/拟人组）
        for nm, info in (self._pets_table() or {}).items():
            if not nm:
                continue
            for g in (info.get("groups") or []):
                g = str(g).strip()
                if not g or g in self.GROUP_JUNK:
                    continue
                if nm in seen_names.get(g, set()):
                    continue
                out.setdefault(g, []).append({
                    "精灵": nm, "蛋名": f"{nm}的蛋", "图鉴编号": info.get("no") or "",
                    "蛋组": " / ".join(info.get("groups") or []),
                    "进化链": "", "同乘": bool(info.get("ride")),
                    "variants": [{"形态": nm, "蛋名": f"{nm}的蛋",
                                  "图鉴编号": info.get("no") or "",
                                  "区间数": self._bins_of(nm),
                                  "蛋组": " / ".join(info.get("groups") or [])}],
                })
                seen_names.setdefault(g, set()).add(nm)
        try:
            self._group_cache = out
        except Exception:
            pass
        return out

    @staticmethod
    def _chain_head(rec: Dict[str, Any]) -> str:
        """进化链一阶段名（记录标题不一定是一阶段，比如 立方人 / 罗隐 这些形态条目）。"""
        chain = str(rec.get("进化链") or "")
        parts = [p.strip() for p in re.split(r"\s*[→>]\s*", chain) if p.strip()]
        head = re.sub(r"[（(].*?[)）]", "", parts[0]).strip() if parts else ""
        return head or str(rec.get("精灵") or "").strip()

    def _match_group(self, q: str) -> Optional[str]:
        """把查询词归一成蛋组名：拟人组 / 拟人 / 拟人蛋组 / 组别 都行。"""
        s = str(q or "").strip()
        if not s:
            return None
        groups = self._all_groups()
        if s in self.GROUP_LIST_WORDS:
            return ""                        # 空串 = 要一份组名清单
        if s in groups:
            return s
        for tail in self.GROUP_TAILS:
            if s.endswith(tail) and len(s) > len(tail):
                head = s[: -len(tail)].strip()
                if head:
                    if head in groups:
                        return head
                    if head + "组" in groups:
                        return head + "组"
        if s + "组" in groups:
            return s + "组"
        return None

    def _group_heads(self, group: str) -> Dict[str, Optional[str]]:
        """组内精灵：一阶段名 → 图鉴号（同一条进化链只留一条）。"""
        heads: Dict[str, Optional[str]] = {}
        for rec in (self._all_groups().get(group) or []):
            nm = self._chain_head(rec)
            if not nm:
                continue
            if nm not in heads:
                heads[nm] = None
            if heads[nm] is None:
                for v in rec.get("variants") or [rec]:
                    d = str(v.get("图鉴编号") or rec.get("图鉴编号") or "").strip()
                    if d:
                        heads[nm] = d
                        break
        return heads

    def _group_reply_text(self, group: str) -> str:
        """某个蛋组的全部精灵（只列进化链一阶段名称）。"""
        groups = self._all_groups()
        if group == "":
            rows = sorted(((g, len(self._group_heads(g))) for g in groups),
                          key=lambda kv: (-kv[1], kv[0]))
            body = " · ".join(f"{g} {n}" for g, n in rows)
            return (f"🧬 蛋组一共 {len(rows)} 个：\n{body}\n\n"
                    f"查法：查询 拟人组 / 查询 拟人 / 查询 海洋")
        heads = self._group_heads(group)
        if not heads:
            return f"「{group}」这个组暂时没有收录的精灵。"

        def _key(item):
            nm, d = item
            try:
                return (0, int(str(d).lstrip("0") or 0), nm)
            except (TypeError, ValueError):
                return (1, 0, nm)

        lines = [f"🧬 {group} · {len(heads)} 只（一阶段名称）"]
        for i, (nm, d) in enumerate(sorted(heads.items(), key=_key), 1):
            lines.append(f"{i:>2}. {nm}{('  ' + str(d)) if d else ''}")
        lines.append("")
        lines.append(f"发「查询 {group}」随时看这个组；发「查询 名字」看单只的蛋数据")
        return "\n".join(lines)

    #: 官方精灵表（pets.json）：名字 → 记录（赛季 / 图鉴号 / 阶段 / 异色 / 同乘 / 蛋组 / 系别）
    _PETS_TABLE: Optional[Dict[str, Dict[str, Any]]] = None

    @classmethod
    def _pets_table(cls) -> Dict[str, Dict[str, Any]]:
        if cls._PETS_TABLE is not None:
            return cls._PETS_TABLE
        out: Dict[str, Dict[str, Any]] = {}
        try:
            fp = _PLUGIN_DIR / "pets.json"
            if fp.is_file():
                d = json.loads(fp.read_text(encoding="utf-8-sig"))
                for r in (d.get("pets") or []):
                    nm = str(r.get("name") or "")
                    if not nm:
                        continue
                    cur = out.get(nm)
                    if cur is None:
                        out[nm] = r
                        continue
                    # 同名多条：优先「有异色」→ 再优先「正式赛季(≥1)」→ 再优先有蛋组 → 最后 pet_id 大
                    # （补录的常驻记录 pet_id 是 1300017x，比正式记录大，不能只按 id 比）
                    def _rank(x):
                        try:
                            s = int(x.get("season") or 0)
                        except (TypeError, ValueError):
                            s = 0
                        return (1 if x.get("has_shiny") else 0,
                                1 if s >= 1 else 0,
                                1 if (x.get("groups") or []) else 0,
                                int(x.get("pet_id") or 0))
                    if _rank(r) > _rank(cur):
                        out[nm] = r
        except Exception as e:
            logger.warning(f"[蛋组] pets.json 读取失败: {type(e).__name__}: {e}")
        cls._PETS_TABLE = out
        return out

    def _group_rows(self, group: str) -> List[Dict[str, Any]]:
        """某个蛋组的精灵 → 网格图的行（跟异色名单同一套结构，卡片画法完全一样）。"""
        heads = self._group_heads(group)
        pets = self._pets_table()
        sp = self.ranges.get("species") or {}
        out: List[Dict[str, Any]] = []
        for nm, dex in heads.items():
            info = pets.get(nm) or {}
            rec = sp.get(nm) or {}
            # 常驻 / 奇遇 以官方异色记录本为准（有记录就用记录的赛季，没有才退回官方表的 season_id）
            book_sid = str((self._book_by_name().get(nm) or {}).get("season") or "")
            if book_sid:
                sid_txt = "S0" if book_sid in ("none", "S0") else book_sid
            else:
                try:
                    sid = int(info.get("season") or 0)
                except (TypeError, ValueError):
                    sid = 0
                sid_txt = f"S{sid}" if sid >= 1 else "S0"
            out.append({
                "season": sid_txt,
                "name": nm,
                "group": group,
                "groups": [g for g in (info.get("groups") or []) if g] or [group],
                "marks": (["异色", "异色蛋"] if info.get("has_shiny")
                          else []),
                "leader": int(info.get("stage") or 0) >= 4,
                "ride": info.get("ride"),
                "no": str(info.get("no") or dex or ""),
                "stage": int(info.get("stage") or 0),
                "egg": str(rec.get("蛋名") or f"{nm}的蛋"),
            })
        return out

    async def _group_reply(self, event: Any, group: str):
        """查蛋组：**一张网格图装下这个组的全部精灵**，出不了图就发文字清单。"""
        text = ""
        try:
            text = self._group_reply_text(group)
            if not group or not (self._grid_enabled() and self._image_reply_on()
                                 and _grid() is not None):
                return await self._say(event, text)
            cards = self._group_cards(group)
            if not cards:
                return await self._say(event, text)
            pngs, _pages, _want, total = await self._paginate_pngs(
                header=f"蛋组 · {group} · {len(cards)} 只",
                cards_res=cards, cards_enc=[], per=len(cards), all_pages=True)
            if not pngs:
                return await self._say(event, text)
            r = self._result_images(event, pngs)          # 不发「蛋组 · xx｜共 N 只」这行字
            if r is not None:
                return r
            return event.plain_result(text)
        except Exception as e:                               # noqa: BLE001
            logger.warning(f"[蛋组] {group} 出图失败，退回文字: "
                           f"{type(e).__name__}: {e}")
        try:
            return await self._say(event, text or f"「{group}」查询出错了，稍后再试")
        except Exception as e2:                              # noqa: BLE001
            logger.error(f"[蛋组] 文字回复也失败: {type(e2).__name__}: {e2}")
            return None

    # ---------------------------------------------------------------- 系别池
    #: 「查询 火系」「查询 火池」「查询 火」都认；带了这些尾巴的也认
    TYPE_TAILS = ("系池", "系别", "系", "池")
    TYPE_LIST_WORDS = {"系", "系别", "系池", "属性", "所有系", "全部系", "系列表", "系别池"}

    def _main_type(self, name: str) -> str:
        """主系别（只取第一个）：'萌系'。双系精灵第二系不参与分池。"""
        ts = self._types_of(name)
        return ts[0] if ts else ""

    def _all_type_pools(self) -> Dict[str, List[str]]:
        """系别 → 主系别是该系的精灵名列表（按官方精灵表，一阶段）。"""
        cached = getattr(self, "_type_pool_cache", None)
        if cached is not None:
            return cached
        out: Dict[str, List[str]] = {}
        for nm in (self._pets_table() or {}):
            t = self._main_type(nm)
            if t:
                out.setdefault(t, []).append(nm)
        for t in out:
            out[t].sort()
        try:
            self._type_pool_cache = out
        except Exception:
            pass
        return out

    def _match_type_pool(self, q: str) -> Optional[str]:
        """把查询词归一成系别名：火系 / 火 / 火池 / 火系池 都行。"""
        s = str(q or "").strip()
        if not s:
            return None
        pools = self._all_type_pools()
        if s in self.TYPE_LIST_WORDS:
            return ""                        # 空串 = 要一份系别清单
        if s in pools:
            return s
        for tail in self.TYPE_TAILS:
            if s.endswith(tail) and len(s) > len(tail):
                head = s[: -len(tail)].strip()
                if head and (head + "系") in pools:
                    return head + "系"
        if (s + "系") in pools:
            return s + "系"
        return None

    def _type_pool_heads(self, tname: str) -> Dict[str, Optional[str]]:
        """系内精灵：一阶段名 → 图鉴号（同一条进化链只留一条）。"""
        heads: Dict[str, Optional[str]] = {}
        pets = self._pets_table()
        for nm in (self._all_type_pools().get(tname) or []):
            rec = (self.ranges.get("species") or {}).get(nm) or {}
            head = self._chain_head(rec) if rec else nm
            if not head:
                continue
            if head not in heads:
                info = pets.get(head) or pets.get(nm) or {}
                heads[head] = str(info.get("no") or "") or None
        return heads

    def _type_pool_reply_text(self, tname: str) -> str:
        if tname == "":
            pools = self._all_type_pools()
            rows = sorted(((t, len(v)) for t, v in pools.items()),
                          key=lambda kv: (-kv[1], kv[0]))
            body = " · ".join(f"{t} {n}" for t, n in rows)
            return (f"🔥 系别池一共 {len(rows)} 个（只按主系别算）：\n{body}\n\n"
                    f"查法：查询 火系 / 查询 火池 / 查询 火")
        heads = self._type_pool_heads(tname)
        if not heads:
            return f"「{tname}」这个系别池暂时没有收录的精灵。"
        lines = [f"🔥 {tname}池 · {len(heads)} 只（主系别）"]
        for i, (nm, d) in enumerate(sorted(heads.items()), 1):
            lines.append(f"{i:>2}. {nm}{(('  ' + str(d)) if d else '')}")
        lines.append("")
        lines.append(f"发「查询 {tname}」随时看这一池；发「查询 名字」看单只的蛋数据")
        return "\n".join(lines)

    def _type_pool_rows(self, tname: str) -> List[Dict[str, Any]]:
        """系别池的网格行 —— 结构和蛋组完全一样，卡片画法复用。"""
        heads = self._type_pool_heads(tname)
        pets = self._pets_table()
        sp = self.ranges.get("species") or {}
        out: List[Dict[str, Any]] = []
        for nm, dex in heads.items():
            info = pets.get(nm) or {}
            rec = sp.get(nm) or {}
            book_sid = str((self._book_by_name().get(nm) or {}).get("season") or "")
            if book_sid:
                sid_txt = "S0" if book_sid in ("none", "S0") else book_sid
            else:
                try:
                    sid = int(info.get("season") or 0)
                except (TypeError, ValueError):
                    sid = 0
                sid_txt = f"S{sid}" if sid >= 1 else "S0"
            out.append({
                "season": sid_txt,
                "name": nm,
                "group": " / ".join(info.get("groups") or []) or tname,
                "groups": [g for g in (info.get("groups") or []) if g],
                "marks": (["异色", "异色蛋"] if info.get("has_shiny") else []),
                "leader": int(info.get("stage") or 0) >= 4,
                "ride": info.get("ride"),
                "no": str(info.get("no") or dex or ""),
                "stage": int(info.get("stage") or 0),
                "egg": str(rec.get("蛋名") or f"{nm}的蛋"),
            })
        return out

    def _type_pool_cards(self, tname: str) -> List[Dict[str, Any]]:
        key = f"t|{tname}|{self._grid_sig()}"
        hit = self._grid_cards_cache_get(key)
        if hit is not None:
            return hit
        rows = self._type_pool_rows(tname)
        val = self._shiny_grid_cards(sorted(rows, key=self._grid_sort_key))
        self._grid_cards_cache_put(key, val)
        return val

    async def _type_pool_reply(self, event: Any, tname: str):
        """查系别池：一张网格图装下这一系的全部精灵，出不了图就发文字清单。

        整段用 try 包住 —— 出图链路上任何一环炸了都要退到文字，
        绝不能静默失败（不然用户发「查询 水系」看到的就是「没有任何返回」）。
        """
        text = ""
        try:
            text = self._type_pool_reply_text(tname)
            if not tname or not (self._grid_enabled() and self._image_reply_on()
                                 and _grid() is not None):
                return await self._say(event, text)
            cards = self._type_pool_cards(tname)
            if not cards:
                return await self._say(event, text)
            pngs, _pages, _want, total = await self._paginate_pngs(
                header=f"系别池 · {tname} · {len(cards)} 只",
                cards_res=cards, cards_enc=[], per=len(cards), all_pages=True)
            if not pngs:
                return await self._say(event, text)
            r = self._result_images(event, pngs)
            if r is not None:
                return r
            return event.plain_result(text)
        except Exception as e:                               # noqa: BLE001
            logger.warning(f"[系别池] {tname} 出图失败，退回文字: "
                           f"{type(e).__name__}: {e}")
        try:
            return await self._say(event, text or f"「{tname}」查询出错了，稍后再试")
        except Exception as e2:                              # noqa: BLE001
            logger.error(f"[系别池] 文字回复也失败: {type(e2).__name__}: {e2}")
            return None

    # ---------------------------------------------------------------- 技能独立查询
    #: 「技能 曜星光」「查技能 曜星光」「技能池 曜星光」
    _SKILL_PREFIX_RE = re.compile(r"^\s*[/#]?\s*(?:查|看)?(?:技能池|技能表|技能)\s*(.+?)\s*$")
    #: 「曜星光 技能」「曜星光技能」「曜星光 技能池」
    _SKILL_SUFFIX_RE = re.compile(r"^\s*[/#]?\s*(.+?)\s*(?:的)?(?:技能池|技能表|技能)\s*$")

    def _match_skill_query(self, q: str) -> Optional[str]:
        """技能独立查询 → 精灵名；不是就 None。"""
        s = str(q or "").strip()
        if not s:
            return None
        m = self._SKILL_PREFIX_RE.match(s)
        if m and m.group(1).strip() and m.group(1).strip() not in ("池", "表"):
            return m.group(1).strip()
        m = self._SKILL_SUFFIX_RE.match(s)
        if m and m.group(1).strip():
            head = m.group(1).strip()
            # 「技能池」单独一个词（不带精灵名）不算查询
            if head not in ("查", "看", "所有", "全部"):
                return head
        return None

    def _skill_reply_text(self, name: str, sections: List[tuple]) -> str:
        total = sum(len(items) for _, items in sections)
        lines = [f"📖 {name} · 技能 {total} 个"]
        for label, items in sections:
            lines.append("")
            lines.append(f"—— {label}（{len(items)}）——")
            for it in items:
                left, right = self._skill_line(it)
                lines.append(f"{left}　{right}".strip() if left else right)
        return "\n".join(lines)

    async def _skill_reply(self, event: Any, name: str):
        """技能查询：一段一页出图（自学 / 技能石 / 血脉），出不了图发文字。"""
        rec = self._find_species(name)
        nm = str((rec or {}).get("精灵") or name).strip()
        sections = self._skill_sections(nm)
        if not sections:
            alt = self._skills_table()
            near = [k for k in alt if nm and nm in k][:5]
            tip = ("\n相近的：" + " / ".join(near)) if near else ""
            return await self._say(
                event,
                f"「{nm}」暂时没有技能数据（wiki 页面可能还没建）。{tip}")

        text = self._skill_reply_text(nm, sections)
        c = _card()
        if not (self._grid_enabled() and self._image_reply_on()
                and c is not None and c.available()):
            return await self._say(event, text)
        pngs: List[bytes] = []
        try:
            for label, items in sections:
                rows = [self._skill_line(it) for it in items]
                png = await asyncio.to_thread(
                    c.render_card,
                    title=_strip_emoji(nm),
                    subtitle=_strip_emoji(f"技能 · {label}"),
                    tag=_strip_emoji(f"{len(items)} 个"),
                    rows=[(_strip_emoji(a), _strip_emoji(b)) for a, b in rows],
                    **self._card_kwargs())
                if png:
                    pngs.append(png)
        except Exception as e:                               # noqa: BLE001
            logger.warning(f"[技能] 出图失败: {type(e).__name__}: {e}")
            return await self._say(event, text)
        if not pngs:
            return await self._say(event, text)
        r = self._result_images(event, pngs)
        if r is not None:
            return r
        return event.plain_result(text)

    def _sp_split_mode(self, arg: str):
        """目前只查图鉴（「查询 xxx 最近」的成交记录功能已随市场一起删掉）。"""
        return str(arg or "").strip(), "info"

    def _sp_dedupe(self, event: Any) -> bool:
        """命令入口和宽松正则入口可能都命中同一条消息，保证只回一次。"""
        if getattr(event, "_lk_species_done", False):
            return False
        try:
            event._lk_species_done = True
        except Exception:
            pass
        return True

    def _merge_hits(self, hits) -> List[Dict[str, Any]]:
        """同种 + 同身高区间 + 同体重区间的多个形态合成一条。

        海枝枝有 4 个形态（碧蓝珊瑚 / 杏黄百合 / 洋红沙丁 / 翠绿纶布），
        数值完全一样，只有形态名不同 —— 不合并就会在查蛋结果里出现 4 行
        看着一模一样的条目。合并后形态名收进 forms 里一起展示。
        """
        out: List[Dict[str, Any]] = []
        idx: Dict[tuple, Dict[str, Any]] = {}
        for h in (hits or []):
            k = (str(h.get("精灵") or ""),
                 str(h.get("身高区间") or ""),
                 str(h.get("体重区间") or ""))
            form = str(h.get("形态简称") or h.get("形态") or "").strip()
            g = idx.get(k)
            if g is None:
                g = dict(h)
                g["forms"] = [form] if form else []
                idx[k] = g
                out.append(g)
            elif form and form not in g["forms"]:
                g["forms"].append(form)
        return out

    def _distinct_eggs(self, rec: Dict[str, Any]) -> List[tuple]:
        """这只精灵有几个**不同的蛋**，每个蛋对应哪些形态。

        鸭吉吉 6 个形态其实只有 2 个蛋名（5 个共用「鸭吉吉蛋」、燃了鸭是「鸭吉吉的蛋蛋」），
        但每个形态的蛋图标和体重区间都不一样（3012001/3036001/…）。
        查行情要按蛋分别查，不然只出一列。
        """
        order: List[str] = []
        forms_of: Dict[str, List[str]] = {}
        for v in (rec.get("variants") or [rec]):
            egg = str(v.get("蛋名") or rec.get("蛋名") or "").strip()
            if not egg:
                continue
            if egg not in forms_of:
                forms_of[egg] = []
                order.append(egg)
            fm = str(v.get("形态简称") or v.get("形态") or "").strip()
            if fm:
                forms_of[egg].append(fm)
        return [(e, forms_of[e]) for e in order]

    def _pick_variant(self, rec: Dict[str, Any], query: str) -> Dict[str, Any]:
        """多形态精灵：按查询词挑对应形态。

        有的蛋名不是默认形态的（比如「鸭吉吉的蛋蛋」对应「燃了鸭」），
        查这个蛋名时要展示那个形态，而不是第一个。
        """
        variants = rec.get("variants") or [rec]
        q = str(query or "").strip()
        if q:
            for cand in variants:
                for f in ("蛋名", "形态", "形态简称"):
                    if str(cand.get(f) or "").strip() == q:
                        return cand
            for cand in variants:
                for f in ("蛋名", "形态", "形态简称"):
                    s = str(cand.get(f) or "").strip()
                    if s and q and (q in s or s in q):
                        return cand
        return variants[0] if variants else rec

    def _species_rows(self, rec: Dict[str, Any], dex: str = "",
                      query: str = "") -> List[tuple]:
        """图鉴卡的行 = 原有行 + 系别 + 全阶段体重 + 技能。"""
        rows = self._species_rows_core(rec, dex, query)
        # 系别不在这里重复列 —— 卡片标题下面已经有系别球（type_badges）了
        rows += self._extra_species_rows(rec)
        return rows

    @staticmethod
    def _fact_icon_path(lbl: str) -> str:
        """星光值 / 回顾 的 wiki 图标路径；没有就空串（调用方据此不画空图标）。"""
        c = _card()
        if c is None or not hasattr(c, "fact_icon"):
            return ""
        try:
            return c.fact_icon(lbl) or ""
        except Exception:                                    # noqa: BLE001
            return ""

    @staticmethod
    def _full_weight_rate(r: Dict[str, Any]) -> Optional[float]:
        """精灵蛋「满重率」= 50 / D。

        D = 蛋档位（1 克一档）= MAX − MIN + 1，单位克。
        验证：菇菇丁 385~500 g → D=116 → 50/116 = 43.1%
        （正好等于之前算的 500 g 那档概率）。
        """
        rng = r.get("egg_g_range")
        if not rng or len(rng) != 2:
            return None
        lo, hi = int(rng[0]), int(rng[1])
        d = hi - lo + 1
        if d <= 0:
            return None
        return round(50.0 / d, 6)

    def _extra_species_rows(self, rec: Dict[str, Any]) -> List[tuple]:
        """星光/回顾 + 孵化时间 + 全阶段体型，追加在图鉴行末尾。

        技能不在这里 —— 技能是独立查询（「技能 呆呆铃」），
        不然一张卡塞四十多个技能，谁看谁晕。
        """
        rows: List[tuple] = []
        _nm = str(rec.get("精灵") or "")
        # 星光/回顾不在这里再列一遍 —— 下面「全阶段体型」每个阶段都有自己的
        # 图标+数值行，这里再写一次就是重复。
        # 孵化时间（普通 / 风场 / 5 倍 / 风场+5 倍）
        if bool(self._cfg("hatch_time_enabled", True)):
            rows += self._hatch_rows(rec)
        # 星光/回顾：按进化链最低一档展示（一阶段没有才往上找）
        _star, _review = self._star_review_chain_vals(_nm)
        _facts: List[tuple] = []
        if _star is not None:
            _facts.append((self._fact_icon_path("星光值"), str(_star)))
        if _review is not None:
            _facts.append((self._fact_icon_path("回顾"), str(_review)))
        if _facts:
            rows.append(("", "", {"facts": _facts}))
        # 全阶段体型 + 每个阶段各自的星光值/回顾值（这两个值逐阶段不同，不放在基础资料里）
        if bool(self._cfg("chain_stages_enabled", True)):
            st = self._chain_stage_rows(rec)
            if st:
                rows.append(("", "—— 全阶段体型（过线 / 极限）——"))
                rows += st
        # 数据来源（用户要求：查出来能看见原站）
        rows.append(("", "—— 来源 ——"))
        rows.append(("图鉴 / 体型 / 蛋组", SOURCE_ROCO))
        rows.append(("星光 / 回顾", SOURCE_WIKI))
        return rows

    def _species_rows_core(self, rec: Dict[str, Any], dex: str = "",
                           query: str = "") -> List[tuple]:
        """图鉴卡的行。多形态会列全部形态（以前只显示第一个）。"""
        variants = rec.get("variants") or [rec]
        _gd = str(rec.get("公母") or "未知")
        # 公母加性别符号：♂ 蓝 / ♀ 红（符号用颜色区分，文字保持原色）
        if ("雄性" in _gd or "雌性" in _gd) and "♂" not in _gd and "♀" not in _gd:
            _gd = _gd.replace("雄性", "♂ 雄性").replace("雌性", "♀ 雌性")
        _eg = str(rec.get("蛋组") or "")
        if "未发现" in _eg:
            # 「未发现蛋组」= 不能生蛋，不是不能孵化；活动蛋照样有孵化时间
            _eg = "无法生蛋"
        rows: List[tuple] = [("蛋组", _eg),
                             ("公母", _gd),
                             ("进化链", rec.get("进化链") or "")]
        _egg_head = ("", "—— 蛋 ——")
        if len(variants) <= 1:
            v = variants[0] if variants else {}
            rows.append(_egg_head)
            rows += [("身高区间", v.get("身高区间") or ""),
                     ("体重区间", v.get("体重区间") or "")]

            return rows
        # 底部只列「真·多形态」：
        #   - 纯异色变体不算形态（它只体现在上面第 3/4 个图标）
        #   - 只能活动获取的形态（睡铃雪影娃娃 / 果实立方人）整块不列：
        #     它们买不到蛋，身高体重区间 / 过线值 这些数据没有意义
        _real_forms = [v for v in variants
                       if "异色" not in str(v.get("蛋名") or "")
                       and not self._form_own_dex(rec, v)]
        if len(_real_forms) <= 1:
            # 只有普通（或普通+异色）：按单形态展示，别把区间/过线值丢了
            _v = _real_forms[0] if _real_forms else {}
            rows.append(_egg_head)
            rows += [("身高区间", _v.get("身高区间") or ""),
                     ("体重区间", _v.get("体重区间") or "")]
            return rows
        # 多形态但数据（身高/体重/区间数）完全一样 → 只显示一遍，另起一行列形态名
        _sigs = {(str(x.get("身高区间") or ""), str(x.get("体重区间") or ""),
                  str(x.get("区间数") or "")) for x in _real_forms}
        # 「形态」这行：3 种及以下写名字，4 种以上只写数量
        _forms_txt = (" / ".join(self._form_label(x) for x in _real_forms)
                      if len(_real_forms) <= 3 else f"{len(_real_forms)} 种")
        if len(_sigs) == 1:
            _v = _real_forms[0]
            rows += [("形态", _forms_txt),
                     ("身高区间", _v.get("身高区间") or ""),
                     ("体重区间", _v.get("体重区间") or "")]
            return rows
        rows.append(("形态", _forms_txt))
        default_egg = str(_real_forms[0].get("蛋名") or "")
        for i, cand in enumerate(_real_forms[:8], 1):
            nm = self._form_label(cand)
            bins = cand.get("区间数")
            rows.append((f"{i}. {nm}",
                         (f"区间 {bins} · " if bins not in (None, "", 0) else "")
                         + str(cand.get("身高区间") or "")
                         + (f" · {cand.get('体重区间')}" if cand.get("体重区间") else "")))
            # 每个形态的过线值 / 极限值跟在它下面（都是这颗蛋自己的数）
            for _lab, _k1, _k2 in (("小块头", "小块头过线值", "小块头极限值"),
                                   ("大块头", "大块头过线值", "大块头极限值")):
                _a, _b = str(cand.get(_k1) or "").strip(), str(cand.get(_k2) or "").strip()
                if _a or _b:
                    rows.append(("", f"{_lab} 过线 {_a or '—'} · 极限 {_b or '—'}"))
            egg = str(cand.get("蛋名") or "")
            if egg and egg != default_egg:
                rows.append(("", f"蛋名 {egg}（和其它形态不同）"))
        return rows

    async def _species_result(self, event: Any, arg: str, risky: bool = False):
        """精灵查询的统一出口。返回 None 表示「决定不吭声」。"""
        _t0 = time.perf_counter()
        q = str(arg or "").strip()
        if not q:
            return await self._say(
                event,
                "格式：查询 火花 / 查蛋 火花\n"
                "· 加空格：带不带斜线都行（查询 火花、/查询 火花）\n"
                "· 不加空格：前面最好带斜线（/查询火花）\n"
                "· 查蛋组：查询 拟人组 / 查询 拟人 / 查询 海洋")
        grp = self._match_group(q)
        if grp is not None:
            return await self._group_reply(event, grp)
        tpool = self._match_type_pool(q)
        if tpool is not None:
            return await self._type_pool_reply(event, tpool)
        _sk = self._match_skill_query(q)
        if _sk:
            return await self._skill_reply(event, _sk)
        name, mode = self._sp_split_mode(q)
        hw = self._parse_hw(q) if mode == "info" else None
        rec = None if hw else self._find_species(q)
        if risky and not hw and not rec:
            return None                     # 风险写法又认不出来 → 不吭声
        if hw:
            return await self._identify_reply(event, hw)
        if not rec:
            return await self._say(
                event,
                f"「{q}」暂未收录。\n"
                f"（传说精灵、活动限定这些官方图鉴没公开的品种查不到；"
                f"知道身高体重就直接发，比如 34/3.617 或 0.34 3.617）")
        text, png = await self._species_payload(rec, q)
        return await self._reply(event, text, png, t0=_t0)

    @filter.command("诊断图标")
    async def cmd_icon_diag(self, event: AstrMessageEvent):
        """诊断图标 蹦蹦种子 —— 列出每个形态实际用的精灵图/蛋图文件名"""
        q = self._cmd_args(event)
        if not q:
            return event.plain_result("用法：诊断图标 精灵名")
        rec = self._find_species(q)
        if not rec:
            return event.plain_result(f"「{q}」暂未收录")
        c = _card()
        lines = [f"{rec.get('精灵')} · 图鉴 {rec.get('图鉴编号') or '-'} · {len(rec.get('variants') or [])} 形态"]
        for v in (rec.get("variants") or [])[:8]:
            f = str(v.get("形态简称") or v.get("形态") or "")
            pi = c.icon_path("pet", str(rec.get("精灵") or ""), f) if c else None
            ei = c.icon_path("egg", str(v.get("蛋名") or ""), f) if c else None
            lines.append(f"{f or '默认'}：精灵={Path(pi).name if pi else '缺'} 蛋={Path(ei).name if ei else '缺'}")
        return event.plain_result("\n".join(lines))

    @filter.command("查询")
    async def cmd_species(self, event: AstrMessageEvent):
        """查询 火花 / 查询 火花 最近 —— 进化链上的名字都行"""
        if not self._sp_dedupe(event):
            return
        r = self._sp_arg_from_text(getattr(event, "message_str", ""))
        if not r:
            return
        res = await self._species_result(event, r[0], r[1])
        if res is not None:
            yield res

    @filter.command("查蛋")
    async def cmd_species_alias(self, event: AstrMessageEvent):
        """查蛋 火花 —— 和 查询 完全一样"""
        if not self._sp_dedupe(event):
            return
        r = self._sp_arg_from_text(getattr(event, "message_str", ""))
        if not r:
            return
        res = await self._species_result(event, r[0], r[1])
        if res is not None:
            yield res

    @filter.regex(r"^\s*[/#]?\s*(?:查\s*询|查\s*蛋)(?!\s*[Ii][Dd]).*$")
    async def on_species_loose(self, event: AstrMessageEvent):
        """兜底入口：/查询火花、/查蛋火花 这些 filter.command 派发不到的写法。"""
        if not self._sp_dedupe(event):
            return
        r = self._sp_arg_from_text(getattr(event, "message_str", ""))
        if not r:
            return
        res = await self._species_result(event, r[0], r[1])
        if res is not None:
            yield res

    # ---------------------------------------------------------------- UID 查角色
    #: UID 命令词：UID / 查UID / 游戏ID，后面跟纯数字
    _UID_CMD_RE = re.compile(r"^\s*(?:查\s*)?(?:[Uu][Ii][Dd]|游戏[Ii][Dd])\s*(\d{5,15})\s*$")

    # ------------------------------------------------ 自动撤回
    @staticmethod
    def _extract_msg_id(obj: Any) -> Optional[Any]:
        """从各种返回结构里挖出 message_id。"""
        if obj is None:
            return None
        # 直接属性
        for attr in ("message_id", "msg_id"):
            v = getattr(obj, attr, None)
            if v:
                return v
        # dict
        if isinstance(obj, dict):
            for k in ("message_id", "msg_id"):
                if obj.get(k):
                    return obj[k]
            for k in ("data", "result"):
                v = obj.get(k)
                if isinstance(v, dict):
                    for k2 in ("message_id", "msg_id"):
                        if v.get(k2):
                            return v[k2]
        # AstrBot 的 MessageEventResult / 包装对象
        for attr in ("raw", "message_obj", "result", "data"):
            v = getattr(obj, attr, None)
            if v is not None and v is not obj:
                got = LkEggPlugin._extract_msg_id(v)
                if got:
                    return got
        return None

    async def _send_then_recall(self, event: Any, text: str,
                                seconds: float) -> Any:
        """发一条**纯文本**消息，并在 seconds 秒后撤回。

        关键：`event.send()` 在 AstrBot 里拿不到 message_id，
        所以这里直接调 OneBot 的 `send_msg`，用返回值里的 message_id 去 `delete_msg`。
        拿不到 api / 发送失败 → 退回 `event.plain_result(text)` 交给上层 yield。
        """
        if seconds <= 0:
            return event.plain_result(text)      # 不撤回，正常 yield

        api = getattr(getattr(event, "bot", None), "api", None)
        if api is None:
            logger.warning("[撤回] 没有 event.bot.api，退回普通发送（不撤回）")
            return event.plain_result(text)

        mo = getattr(event, "message_obj", None)
        gid = getattr(mo, "group_id", None)
        sender = getattr(mo, "sender", None)
        uid = getattr(sender, "user_id", None) or getattr(mo, "sender_id", None)

        if gid:
            params = {"message_type": "group", "group_id": str(gid),
                      "message": [{"type": "text", "data": {"text": text}}]}
        elif uid:
            params = {"message_type": "private", "user_id": str(uid),
                      "message": [{"type": "text", "data": {"text": text}}]}
        else:
            logger.warning("[撤回] 认不出群/私聊，退回普通发送")
            return event.plain_result(text)

        try:
            ret = await api.call_action("send_msg", **params)
        except Exception as e:                                # noqa: BLE001
            logger.warning(f"[撤回] send_msg 失败: {type(e).__name__}: {e}")
            return event.plain_result(text)

        mid = self._extract_msg_id(ret)
        if not mid:
            logger.warning(f"[撤回] send_msg 返回里没有 message_id：{ret!r}")
            return None                        # 已经发出去了，别再 yield
        logger.info(f"[撤回] 已发出 message_id={mid}，{seconds:g} 秒后撤回")

        async def _job() -> None:
            await asyncio.sleep(float(seconds))
            try:
                await api.call_action("delete_msg", **{"message_id": mid})
                logger.info(f"[撤回] 已撤回 message_id={mid}")
            except Exception as e:                            # noqa: BLE001
                logger.warning(f"[撤回] delete_msg 失败: {type(e).__name__}: {e}")

        asyncio.create_task(_job())
        return None

    async def _uid_result(self, event: Any, gid: str):
        """用游戏 UID 查角色资料（注册时间 / 家园 / 收集度 等），能列的全列。"""
        gid = str(gid or "").strip()
        if not gid.isdigit():
            return event.plain_result(
                "格式：UID 503671642\n（游戏内的角色 UID，纯数字）")
        if not self._rocom_on():
            return event.plain_result(
                "查游戏角色要先在配置里填 rocom_api_key\n"
                "（在 https://rocom.shallow.ink 申请，填了才启用）")
        cache = self._rocom_cache()
        rec = cache.get(gid) or {}
        fresh = time.time() - float(rec.get("at") or 0) < self.ROCOM_TTL
        if not rec.get("full") or not fresh:
            payload = await self._rocom_fetch(gid)
            fields = self._rocom_fields(payload) if payload else []
            if fields:
                c = self._rocom_cache()
                # 没拿到家园数据就不算 full，下次查会再试一次
                c[gid] = {"at": time.time(), "fields": fields,
                        "full": bool(payload.get("home"))}
                self._rocom_save(c)
                rec = c[gid]
            elif rec.get("fields"):
                pass                       # 拉失败就用旧缓存
        fields = self._rocom_visible(rec.get("fields") or [])
        if not fields:
            return event.plain_result(
                f"没查到游戏 UID {gid} 的资料。\n"
                f"可能是接口排队，稍等再发一次；或者这个 UID 不存在。")
        # 用户要求：UID 查询**只发文字**，不出图
        lines = [f"UID：{gid}"]
        for k, v in fields:
            lines.append(f"{k}：{v}" if v else str(k))
        lines.append(f"数据来源：{SOURCE_ROCO}")
        _text = "\n".join(lines)
        # 配置了 uid_recall_seconds > 0 就主动发 + 延迟撤回
        try:
            _sec = float(self._cfg("uid_recall_seconds", 0) or 0)
        except (TypeError, ValueError):
            _sec = 0.0
        if _sec > 0:
            return await self._send_then_recall(event, _text, _sec)
        return event.plain_result(_text)

    @filter.command("UID")
    async def cmd_uid(self, event: AstrMessageEvent):
        """UID 503671642 —— 用游戏角色 UID 查注册信息 / 家园"""
        arg = self._cmd_args(event)
        if not arg:
            m = self._UID_CMD_RE.match(
                str(getattr(event, "message_str", "") or ""))
            arg = m.group(1) if m else ""
        yield await self._uid_result(event, arg)

    @filter.regex(r"^\s*[/#]?\s*(?:查\s*)?(?:[Uu][Ii][Dd]|游戏[Ii][Dd])\s*\d{5,15}\s*$")
    async def on_uid_loose(self, event: AstrMessageEvent):
        """兜底入口：/UID503671642 这种不加空格的写法。"""
        if not self._sp_dedupe(event):
            return
        m = self._UID_CMD_RE.match(
            str(getattr(event, "message_str", "") or "").lstrip("/#").strip())
        if not m:
            return
        yield await self._uid_result(event, m.group(1))

    ROCOM_TTL = 6 * 3600
    #: 不回显的字段（用户要求删掉）：新拉的数据不再产出，
    #: 旧缓存（rocom_roles.json）里已存的读的时候也一并过滤 —— 不然改完还得等 6 小时 TTL。
    ROCOM_HIDDEN = ("话题点", "好友", "被拉黑",
                    "时装羁绊", "炫彩精灵数", "异色精灵数", "家园精灵数")

    @staticmethod
    def _fmt_ts_hm(v: Any) -> str:
        """时间戳（秒/毫秒）→ 'YYYY-MM-DD HH:MM'，用于「上次离线」这种要看到时分的。"""
        try:
            n = float(v)
        except (TypeError, ValueError):
            return str(v or "")
        if n > 1e11:
            n /= 1000.0
        try:
            return time.strftime("%Y-%m-%d %H:%M", time.localtime(n))
        except Exception:
            return str(v or "")

    @staticmethod
    def _fmt_ts(v: Any) -> str:
        """时间戳（秒/毫秒）→ 'YYYY-MM-DD'；不是数字就原样返回。"""
        try:
            n = float(v)
        except (TypeError, ValueError):
            return str(v or "")
        if n > 1e11:
            n /= 1000.0
        try:
            return time.strftime("%Y-%m-%d", time.localtime(n))
        except Exception:
            return str(v or "")

    @staticmethod
    def _rocom_fields(payload: Any) -> List[tuple]:
        """把 rocom 能拿到的字段**尽量全**地整理成行。

        来源：POST /api/v1/games/rocom/ingame/player/card
                data.register_timestamp / online / topic_point /
                data.player_card_brief_info.card_signature /
                  card_handbook_collect_num / card_fashion_bond_collect_num /
                  card_pet_info.collected_glass_pet_count / collected_shining_pet_count
              POST /api/v1/games/rocom/ingame/home/info
                result.home_info.friend_home_brief_info.home_name / home_level /
                  room_level / home_comfort_level / home_experience / home_pet_count
        """
        p = payload if isinstance(payload, dict) else {}
        card = p.get("card") if isinstance(p.get("card"), dict) else {}
        player = p.get("player") if isinstance(p.get("player"), dict) else {}
        home = (p.get("home") if isinstance(p.get("home"), dict) else {}) or \
            (player.get("home_info") if isinstance(player.get("home_info"), dict) else {})
        brief = card.get("player_card_brief_info") if isinstance(
            card.get("player_card_brief_info"), dict) else {}
        out: List[tuple] = []

        def add(label: str, val: Any, ts: bool = False, unit: str = "") -> None:
            if val in (None, "", [], {}):
                return
            out.append((label, (LkMarketNotify._fmt_ts(val) if ts else str(val)) + unit))

        # 字段名与顺序按用户指定的面板格式
        GENDER = {1: "男", 2: "女"}
        add("昵称", player.get("nickname") or player.get("name")
            or card.get("nickname"))
        add("等级", player.get("level"))
        add("性别", GENDER.get(player.get("gender"), player.get("gender")))
        online = player.get("online")
        if online is None:
            online = card.get("online")
        if online is not None:
            out.append(("在线状态", "是" if online else "否"))
        _lo = player.get("last_logout_time")
        if _lo not in (None, "", 0):
            out.append(("最后离线时间", LkMarketNotify._fmt_ts_hm(_lo)))
        add("个性签名", player.get("signature") or brief.get("card_signature"))
        add("世界等级", player.get("world_level"))
        _reg = player.get("regist_date") or card.get("register_timestamp")
        if _reg not in (None, "", 0):
            out.append(("注册时间", LkMarketNotify._fmt_ts_hm(_reg)))
        add("图鉴收集数", brief.get("card_handbook_collect_num")
            or player.get("card_handbook_collect_num"))
        add("家园名称", home.get("home_name"))
        add("经验", home.get("home_experience") or player.get("experience"))
        add("家园等级", home.get("home_level"))
        add("房间等级", home.get("room_level"))
        add("家园舒适度", home.get("home_comfort_level"))
        # 下面这些用户格式里没有，但拿到了就附在最后，不丢信息
        # 用户要求（2026-11-26）：话题点 / 好友 / 被拉黑 这三行不显示
        return out

    def _rocom_cache(self) -> Dict[str, Any]:
        try:
            d = json.loads(_ROCOM_CACHE_PATH.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _rocom_save(self, cache: Dict[str, Any]) -> None:
        try:
            _ROCOM_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
            _ROCOM_CACHE_PATH.write_text(
                json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception as e:
            logger.warning(f"[角色资料] 缓存写盘失败: {type(e).__name__}: {e}")

    def _rocom_on(self) -> bool:
        return bool(str(self._cfg("rocom_api_key", "") or "").strip())

    async def _rocom_call(self, path: str, game_id: str,
                          key: str, base: str) -> Optional[Dict[str, Any]]:
        """打一发 rocom 接口：POST 拿 task_id → 轮询 tasks/{id} → 返回 data 层。"""
        hdr = {"X-API-Key": key, "Content-Type": "application/json"}
        url = base + path
        try:
            async with aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=12)) as s:
                async with s.post(url, json={"uid": str(game_id), "wait_ms": 6000},
                                  headers=hdr) as r:
                    if r.status not in (200, 202):
                        logger.warning(f"[角色资料] {path} {game_id} → HTTP {r.status}")
                        return None
                    env = await r.json(content_type=None)
        except Exception as e:
            logger.warning(f"[角色资料] {path} 请求失败: {type(e).__name__}: {e}")
            return None
        if not isinstance(env, dict):
            return None
        data = env.get("data")
        if not isinstance(data, dict):
            data = env if env.get("code") in (0, None) else {}
        tid = str(((data or {}).get("meta") or {}).get("task_id") or "")
        if not tid:
            return data or None
        # player/card 第一次就直接把完整资料塞在 data 里了（只是顺带带了个 task_id），
        # 这种情况别去排队轮询 —— 一轮询就只剩任务结果，图鉴收集那些字段就丢了。
        if path.endswith(("/player/card", "/player/search")) and any(
                k not in ("meta", "ret_info", "source",
                          "cache_ttl_seconds", "cached_age_seconds")
                for k in data):
            return data
        for _ in range(8):                      # 每 1.5 秒探一次，最多 ~12 秒
            await asyncio.sleep(1.5)
            try:
                async with aiohttp.ClientSession(
                        timeout=aiohttp.ClientTimeout(total=10)) as s:
                    async with s.get(
                            base + "/api/v1/games/rocom/ingame/tasks/" + tid,
                            headers=hdr) as r:
                        if r.status != 200:
                            return None
                        task = await r.json(content_type=None)
            except Exception:
                return None
            if not isinstance(task, dict):
                return None
            # 轮询返回同样是 {code, data, message} 信封，status/result 在 data 里
            body = task.get("data") if isinstance(task.get("data"), dict) else task
            st = str(body.get("status") or "").lower()
            if st in ("failed", "error", "cancelled", "canceled"):
                logger.warning(f"[角色资料] {path} 任务失败: {st}")
                return None
            res = body.get("result")
            if isinstance(res, dict):
                return res
        return None

    async def _rocom_fetch(self, game_id: str) -> Optional[Dict[str, Any]]:
        """用游戏 UID 拉角色资料。

        实测结构（2026-10，用真 key 验证过）：
          POST /ingame/player/card → data.register_timestamp / online / card_signature
          POST /ingame/home/info   → task → result.home_info.friend_home_brief_info
                                     {home_name, home_level, room_level,
                                      home_comfort_level, home_experience}
        角色等级那两个接口都没给（player/search 现在返回 502）。
        """
        key = str(self._cfg("rocom_api_key", "") or "").strip()
        if not key or not game_id:
            return None
        base = str(self._cfg("rocom_api_base", "")
                   or "https://wegame.shallow.ink").rstrip("/")
        out: Dict[str, Any] = {}
        # player/search 一次就带全：等级 / 世界等级 / 上次离线 / 性别 / 家园，
        # player/card 补 图鉴收集、炫彩·异色精灵数。
        # 两个并发打，各 1.2 秒左右；**不再调 home/info**（那个要走任务队列，慢 4 秒，
        # 而且家园数据 player/search 里已经有了）。
        search, card = await asyncio.gather(
            self._rocom_call("/api/v1/games/rocom/ingame/player/search",
                             game_id, key, base),
            self._rocom_call("/api/v1/games/rocom/ingame/player/card",
                             game_id, key, base),
            return_exceptions=True)
        if isinstance(search, Exception):
            search = None
        if isinstance(card, Exception):
            card = None
        if isinstance(search, dict):
            pi = search.get("player_info")
            if isinstance(pi, dict) and pi:
                out["player"] = pi
        if isinstance(card, dict) and card:
            out["card"] = card
        # 家园：优先用 player_info.home_info（秒回），没有再退到 home/info
        home = (out.get("player") or {}).get("home_info")
        if isinstance(home, dict) and home:
            out["home"] = home
        else:
            h = await self._rocom_call(
                "/api/v1/games/rocom/ingame/home/info", game_id, key, base)
            if isinstance(h, dict) and h:
                hi = h.get("home_info") if isinstance(h.get("home_info"), dict) else {}
                brief = (hi.get("friend_home_brief_info")
                         or hi.get("home_brief_info") or {})
                if brief:
                    out["home"] = brief
        return out or None

    async def _rocom_maybe_refresh(self, data: Dict[str, Any],
                                   wait: float = 3.0) -> None:
        """角色资料：**只同步等 player/card**（1.3 秒，拿注册时间/在线/签名），
        家园那一路（3.8 秒）转后台，下次查就有了。

        为啥这么拆：实测 home/info 要走任务队列，比 card 慢两三倍，
        为了它让用户多等 4 秒不划算。
        """
        if not self._rocom_on():
            return
        roles = [r for r in (data.get("roles") or []) if isinstance(r, dict)]
        gid = str((roles[0] if roles else {}).get("gameId") or "").strip()
        if not gid:
            return
        cache = self._rocom_cache()
        rec = cache.get(gid) or {}
        fresh = time.time() - float(rec.get("at") or 0) < self.ROCOM_TTL
        if rec.get("fields") and fresh and rec.get("full"):
            return                                  # 完整数据还热，直接用
        if not rec.get("fields") or not fresh:
            # ① 同步只拉 card（快）
            try:
                key = str(self._cfg("rocom_api_key", "") or "").strip()
                base = str(self._cfg("rocom_api_base", "")
                           or "https://wegame.shallow.ink").rstrip("/")
                card = await asyncio.wait_for(
                    self._rocom_call("/api/v1/games/rocom/ingame/player/card",
                                     gid, key, base),
                    timeout=max(2.0, float(wait)))
                if isinstance(card, dict) and card:
                    fields = self._rocom_fields({"card": card})
                    if fields:
                        c = self._rocom_cache()
                        c[gid] = {"at": time.time(), "fields": fields, "full": False}
                        self._rocom_save(c)
            except Exception as e:
                logger.info(f"[角色资料] {gid} card 没等到（{type(e).__name__}），转后台")
        if not rec.get("full"):
            self._rocom_spawn(gid)                  # ② 家园那一路后台补

    def _rocom_spawn(self, gid: str) -> None:
        """后台把完整资料（card + home）拉一遍，下次查就有家园数据了。"""
        running = getattr(self, "_rocom_running", None)
        if running is None:
            running = set()
            self._rocom_running = running
        if gid in running:
            return
        running.add(gid)

        async def _job():
            try:
                payload = await self._rocom_fetch(gid)
                fields = self._rocom_fields(payload) if payload else []
                if fields:
                    c = self._rocom_cache()
                    c[gid] = {"at": time.time(), "fields": fields, "full": True}
                    self._rocom_save(c)
                    logger.info(f"[角色资料] {gid} 后台补全 {len(fields)} 项")
            except Exception as e:
                logger.warning(f"[角色资料] 后台采集失败: {type(e).__name__}: {e}")
            finally:
                running.discard(gid)

        try:
            asyncio.create_task(_job())
        except Exception as e:
            running.discard(gid)
            logger.warning(f"[角色资料] 起任务失败: {type(e).__name__}: {e}")

    def _rocom_rows(self, game_id: str) -> List[tuple]:
        """读缓存给卡片用（这个是同步的，跑在线程里，绝不能发网络请求）。"""
        if not game_id or not self._rocom_on():
            return []
        rec = self._rocom_cache().get(str(game_id)) or {}
        fields = self._rocom_visible(rec.get("fields") or [])
        if fields:
            return [(str(k), str(v)) for k, v in fields]
        return [("角色资料", "后台采集中，稍后再查一次就有了")]

    @classmethod
    def _rocom_visible(cls, fields: Any) -> List[tuple]:
        """过滤掉用户要求不显示的字段（旧缓存里可能还留着）。"""
        out: List[tuple] = []
        for f in (fields or []):
            try:
                k, v = f[0], f[1]
            except (TypeError, IndexError):
                continue
            if str(k) in cls.ROCOM_HIDDEN:
                continue
            out.append((k, v))
        return out

    # 直接发精灵名字也能查（只认图鉴里存在的名字，不认识的直接不理）
        # EOF


#: 兼容老脚本 / 老配置里的类名
LkMarketNotify = LkEggPlugin

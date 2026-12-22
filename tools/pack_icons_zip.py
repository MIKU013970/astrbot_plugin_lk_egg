"""从作业区素材源打包并核对插件索引。可选 --publish <新标签> 通过 GitHub CLI 发布。"""
import json
import subprocess


import argparse
import shutil
import sys
import zipfile
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent
#: 素材源目录：优先 洛克王国蛋神助手/icons_src（仓库里不再放 PNG），退回插件 icons/
ICONS_CANDIDATES = (
    PLUGIN.parent / "洛克王国蛋神助手" / "icons_src",
    PLUGIN / "icons",
)


def find_icons() -> Path:
    for d in ICONS_CANDIDATES:
        if (d / "pet").is_dir():
            return d
    return ICONS_CANDIDATES[0]


ICONS = find_icons()
OUT_DEFAULT = PLUGIN.parent / "洛克王国蛋神助手" / "icons.zip"
CONSOLE_ASSETS = Path(r"C:\Users\MIKU\Desktop\蛋神助手-自动买单") / "data" / "plugin_assets"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(OUT_DEFAULT), help="输出 zip 路径")
    ap.add_argument("--copy-console", action="store_true",
                    help="同时复制到控制台 data/plugin_assets/icons.zip")
    ap.add_argument("--no-index", action="store_true", help="不把 index.json 打进包（默认打）")
    ap.add_argument("--publish", metavar="TAG", help="使用已登录的 gh 发布独立图标包")
    args = ap.parse_args()
    if args.publish and args.no_index:
        ap.error("发布必须包含 index.json")
    idx = PLUGIN / "icons" / "index.json"
    index = json.loads(idx.read_text(encoding="utf-8"))
    required = set()
    for key, kind in (("pet", "pet"), ("pet_stage1", "pet"), ("pet_form", "pet"),
                      ("egg", "egg"), ("egg_form", "egg"), ("pet_shiny", "shiny")):
        required.update(f"{kind}/{slug}.png" for slug in index[key].values())
    missing = sorted(name for name in required if not (ICONS / name).is_file())
    if missing:
        ap.error(f"缺少 {len(missing)} 张索引图片：{missing[:10]}")


    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)

    files = 0
    tmp = out.with_suffix(".tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for name in sorted(required):
            z.write(ICONS / name, name)
            files += 1
        if not args.no_index:
            z.write(idx, "index.json")
    with zipfile.ZipFile(tmp) as z:
        if z.testzip() or not required.issubset(z.namelist()):
            raise ValueError("图标包校验失败")
    tmp.replace(out)

    size = out.stat().st_size
    print(f"✅ {files} 张 + index.json → {out}")
    print(f"   {size / 1024 / 1024:.2f} MB（zip 对已压缩的 PNG 帮不上忙）")

    if args.publish:
        if out.name != "icons.zip":
            ap.error("发布文件名必须是 icons.zip")
        subprocess.run(["gh", "release", "create", args.publish, str(out.resolve()),
                        "--target", "main", "--title", "洛克王国图标包 " + args.publish,
                        "--notes", f"包含 {files} 张图标和 index.json。", "--latest=false"],
                       cwd=PLUGIN, check=True)
    if args.copy_console:
        CONSOLE_ASSETS.mkdir(parents=True, exist_ok=True)
        dst = CONSOLE_ASSETS / "icons.zip"
        shutil.copy2(out, dst)
        print(f"✅ 已放进控制台：{dst}")
        print("   控制台重启后可访问 GET /api/plugin-assets/zip 验证")
    return 0


if __name__ == "__main__":
    sys.exit(main())

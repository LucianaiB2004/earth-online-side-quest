"""把 dist 构建结果打包成一个可双击打开的单文件 HTML。

做法：
1. 读取 dist/assets 下全部 WebP，转成 data URI，注入 __EARTH_ONLINE_ASSETS__；
2. 把 public/daily-news.json 作为只在单文件版生效的日报快照注入 __EARTH_ONLINE_FEED__；
3. JS 与 CSS 直接内联进 index.html，CSS 里的 url(../assets/*.webp) 一并替换。

不改变常规构建：dist 仍是相对路径的多文件产物，可继续部署 GitHub Pages。
"""
from __future__ import annotations

import base64
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
OUT = DIST / "earth-online-single.html"

MIME = {".webp": "image/webp", ".png": "image/png", ".jpg": "image/jpeg", ".gif": "image/gif"}


def data_uri(path: Path) -> str:
    mime = MIME.get(path.suffix.lower())
    if not mime:
        raise SystemExit(f"未支持的素材格式：{path.name}")
    return f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode('ascii')}"


def main() -> None:
    html = (DIST / "index.html").read_text(encoding="utf-8")

    js_match = re.search(r'<script type="module"[^>]*src="([^"]+)"[^>]*></script>', html)
    css_match = re.search(r'<link rel="stylesheet"[^>]*href="([^"]+)"[^>]*>', html)
    if not js_match or not css_match:
        raise SystemExit("dist/index.html 里找不到脚本或样式引用，请先执行 npm run build")

    js_path = DIST / js_match.group(1).removeprefix("./")
    css_path = DIST / css_match.group(1).removeprefix("./")
    js = js_path.read_text(encoding="utf-8")
    css = css_path.read_text(encoding="utf-8")

    # 1. 素材 → data URI
    assets = {p.stem: data_uri(p) for p in sorted((DIST / "assets").glob("*.webp"))}
    if not assets:
        raise SystemExit("dist/assets 下没有找到素材")

    # 2. 日报快照 → 内联数据（单文件版无法 fetch，页面直接用这份快照）
    feed_path = ROOT / "public" / "daily-news.json"
    inline_feed = ""
    if feed_path.exists():
        feed = json.loads(feed_path.read_text(encoding="utf-8"))
        inline_feed = (
            "globalThis.__EARTH_ONLINE_FEED__="
            + json.dumps(feed, ensure_ascii=False, separators=(",", ":"))
            + ";"
        )

    # CSS 中的素材引用一并换成 data URI
    def css_asset(match: re.Match[str]) -> str:
        name = Path(match.group(1)).stem
        if name in assets:
            return f'url("{assets[name]}")'
        raise SystemExit(f"CSS 引用了未打包的素材：{match.group(1)}")

    css = re.sub(r"url\((?:\.\./)?assets/([\w-]+)\.webp\)", css_asset, css)
    css = re.sub(r"</style", r"<\\/style", css)

    # 3. 拼成单文件
    payload = (
        "<script>"
        + "globalThis.__EARTH_ONLINE_ASSETS__="
        + json.dumps(assets, ensure_ascii=False, separators=(",", ":"))
        + ";"
        + inline_feed
        + "</script>"
    )
    html = html.replace(js_match.group(0), "").replace(css_match.group(0), "")
    html = html.replace(
        "</head>",
        f"<style>{css}</style>{payload}"
        f'<script type="module">{js}</script></head>',
    )
    html = re.sub(r">\s+<", "><", html)

    OUT.write_text(html, encoding="utf-8")
    size = OUT.stat().st_size
    print(f"已生成 {OUT}")
    print(f"素材 {len(assets)} 个，单文件大小 {size / 1024 / 1024:.2f} MB")


if __name__ == "__main__":
    main()

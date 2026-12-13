"""零依赖实时单页看板资源加载器（纯标准库，无外网 CDN，离线秒开）。"""
from __future__ import annotations

from pathlib import Path

WEB_DIR = Path(__file__).resolve().parent


def load_dashboard_html() -> str:
    """将 style.css 与 app.js 内联注入 index.html，单次请求即可渲染且便于语法校验。"""
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    css = (WEB_DIR / "style.css").read_text(encoding="utf-8")
    js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
    return (html
            .replace("/*__LXREC_CSS__*/", css)
            .replace("/*__LXREC_JS__*/", js))


INDEX_HTML = load_dashboard_html()

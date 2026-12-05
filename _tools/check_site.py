#!/usr/bin/env python3
"""高知減税会サイトの公開前検査。

push の前に .githooks/pre-push から呼ばれる。手で実行してもよい。

  python -I _tools/check_site.py                    # 作業ツリーを検査（外部リンクは見ない）
  python -I _tools/check_site.py --external all     # 外部リンクも全部見る（数分かかる）
  python -I _tools/check_site.py --root DIR --external new --base REF
                                                     # DIR を検査し、REF に無かった外部リンクだけ見る

検査の内容
  1. 構文: HTML の開始・終了タグの対応、重複 id、重複属性、title と charset、
     インラインの <script> の JavaScript 構文（node があれば）、JSON/GeoJSON の構文
  2. 内部リンク: href/src と、スクリプト内の '/kochi-genzei/...' の文字列が
     公開されるファイルを指しているか。#アンカーの id があるか
  3. 外部リンク: 間隔を空けて1件ずつ確かめる。失敗は既定では警告（--external-fail で誤り扱い）
  4. 必須項目: lang、viewport、Google Analytics、topbar、選挙ウォッチページの方針文、
     子ページのパンくず、「１円の増税」の表記など（CLAUDE.md の規則）

誤りが1件でもあれば終了コード 1。警告だけなら 0。
標準ライブラリだけで動く（JavaScript の構文検査だけ node を使う）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from urllib.parse import quote, urldefrag, urlsplit, unquote

SITE_PREFIX = "/kochi-genzei/"
SITE_ORIGIN = "https://zaisei-net.github.io"
GA_ID = "G-F1PBSFFVQ5"

# 選挙ウォッチページ（CLAUDE.md「市町村選挙ウォッチページ」）
ELECTION_PAGES = ["aki", "geisei", "ochi", "muroto", "susaki", "tosashimizu"]

# サイト共通の作り（topbar、GA など）を求めないページ
#   kochi/ は gyokaku/ への転送ページ、touitsu2027/seiyaku.html は印刷用の誓約書
TEMPLATE_EXEMPT = {"kochi/index.html", "touitsu2027/seiyaku.html"}

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
        "param", "source", "track", "wbr"}
# 終了タグを省略してよい要素
OPTIONAL_END = {"html", "head", "body", "p", "li", "dt", "dd", "tr", "td", "th", "thead",
                "tbody", "tfoot", "option", "optgroup", "colgroup", "caption", "rb", "rt", "rp"}
# 開いている <p> を自動で閉じる要素
P_CLOSERS = {"address", "article", "aside", "blockquote", "details", "div", "dl", "fieldset",
             "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6",
             "header", "hgroup", "hr", "main", "menu", "nav", "ol", "p", "pre", "section",
             "table", "ul"}
# <p> を自動で閉じるときの範囲の境界（仕様の button scope）
BUTTON_SCOPE = {"html", "table", "td", "th", "caption", "template", "button", "object",
                "applet", "marquee"}

URL_ATTRS = {("a", "href"), ("link", "href"), ("script", "src"), ("img", "src"),
             ("iframe", "src"), ("source", "src"), ("video", "src"), ("audio", "src"),
             ("form", "action"), ("area", "href"), ("img", "srcset")}


class Report:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.bom: list[str] = []

    def error(self, where: str, msg: str) -> None:
        self.errors.append(f"{where}: {msg}")

    def warn(self, where: str, msg: str) -> None:
        self.warnings.append(f"{where}: {msg}")


class PageParser(HTMLParser):
    def __init__(self, rel: str, report: Report) -> None:
        super().__init__(convert_charrefs=True)
        self.rel = rel
        self.r = report
        self.stack: list[tuple[str, int]] = []
        self.ids: dict[str, int] = {}
        self.names: set[str] = set()
        self.urls: list[tuple[str, str, int]] = []   # (url, kind, line)
        self.scripts: list[tuple[str, str, int]] = []  # (type, code, line)
        self.classes: set[str] = set()
        self.titles: list[str] = []
        self.html_lang = None
        self.has_charset = False
        self.has_viewport = False
        self.meta_refresh = False
        self._in_title = False
        self._script: tuple[str, int] | None = None
        self._script_buf: list[str] = []
        self._link_rel = ""

    # 構造 -------------------------------------------------------------
    def _where(self, line: int | None = None) -> str:
        return f"{self.rel}:{line if line is not None else self.getpos()[0]}"

    def _open_index(self, tag: str, stop: set[str]) -> int:
        for i in range(len(self.stack) - 1, -1, -1):
            t = self.stack[i][0]
            if t == tag:
                return i
            if t in stop:
                return -1
        return -1

    def _pop_to(self, idx: int) -> None:
        del self.stack[idx:]

    def _implicit_close(self, tag: str) -> None:
        if tag in P_CLOSERS:
            # HTML の仕様どおり、開いている <p> はブロック要素の開始で閉じる。
            # 間に閉じていない要素があれば、それは誤りとして報告する
            i = self._open_index("p", BUTTON_SCOPE)
            if i >= 0:
                for t, line in self.stack[i + 1:]:
                    if t not in OPTIONAL_END:
                        self.r.error(self._where(line), f"<{t}> が閉じられていない（<{tag}> で <p> が閉じた）")
                self._pop_to(i)
        if tag == "li":
            i = self._open_index("li", {"ul", "ol", "menu"})
            if i >= 0:
                self._pop_to(i)
        elif tag in ("dt", "dd"):
            for t in ("dt", "dd"):
                i = self._open_index(t, {"dl"})
                if i >= 0:
                    self._pop_to(i)
                    break
        elif tag in ("td", "th"):
            for t in ("td", "th"):
                i = self._open_index(t, {"tr", "table"})
                if i >= 0:
                    self._pop_to(i)
                    break
        elif tag == "tr":
            i = self._open_index("tr", {"table", "thead", "tbody", "tfoot"})
            if i >= 0:
                self._pop_to(i)
        elif tag in ("thead", "tbody", "tfoot"):
            for t in ("thead", "tbody", "tfoot", "caption", "colgroup"):
                i = self._open_index(t, {"table"})
                if i >= 0:
                    self._pop_to(i)
                    break
        elif tag in ("option", "optgroup"):
            i = self._open_index("option", {"select", "datalist", "optgroup"})
            if i >= 0:
                self._pop_to(i)
            if tag == "optgroup":
                i = self._open_index("optgroup", {"select"})
                if i >= 0:
                    self._pop_to(i)
        elif tag in ("rb", "rt", "rp"):
            for t in ("rb", "rt", "rp"):
                i = self._open_index(t, {"ruby"})
                if i >= 0:
                    self._pop_to(i)
                    break
        elif tag == "body":
            i = self._open_index("head", set())
            if i >= 0:
                self._pop_to(i)

    def handle_starttag(self, tag, attrs):
        self._handle_attrs(tag, attrs)
        if tag in VOID:
            return
        self._implicit_close(tag)
        self.stack.append((tag, self.getpos()[0]))
        if tag == "title":
            self._in_title = True
            self.titles.append("")
        if tag == "script":
            d = dict(attrs)
            if not d.get("src"):
                self._script = ((d.get("type") or "").strip().lower(), self.getpos()[0])
                self._script_buf = []

    def handle_startendtag(self, tag, attrs):
        self._handle_attrs(tag, attrs)
        if tag not in VOID:
            self.r.error(self._where(), f"<{tag} /> の自己終了は HTML では無効（終了タグが必要）")

    def handle_endtag(self, tag):
        if tag in VOID:
            if tag != "br":
                self.r.error(self._where(), f"空要素 <{tag}> に終了タグ </{tag}> がある")
            return
        if tag == "title":
            self._in_title = False
        if tag == "script" and self._script is not None:
            self.scripts.append((self._script[0], "".join(self._script_buf), self._script[1]))
            self._script = None
        i = self._open_index(tag, set())
        if i < 0:
            self.r.error(self._where(), f"対応する開始タグのない </{tag}>")
            return
        for t, line in self.stack[i + 1:]:
            if t not in OPTIONAL_END:
                self.r.error(self._where(line), f"<{t}> が閉じられていない（</{tag}> で打ち切り）")
        self._pop_to(i)

    def handle_data(self, data):
        if self._in_title and self.titles:
            self.titles[-1] += data
        if self._script is not None:
            self._script_buf.append(data)

    def close(self):
        super().close()
        for t, line in self.stack:
            if t not in OPTIONAL_END:
                self.r.error(self._where(line), f"<{t}> が閉じられていない（ファイル末尾）")

    # 属性 -------------------------------------------------------------
    def _handle_attrs(self, tag, attrs):
        line = self.getpos()[0]
        seen = set()
        for k, _ in attrs:
            if k in seen:
                self.r.error(self._where(line), f"<{tag}> に属性 {k} が重複")
            seen.add(k)
        d = dict(attrs)
        if "id" in d and d["id"] is not None:
            if d["id"] in self.ids:
                self.r.error(self._where(line),
                             f'id="{d["id"]}" が重複（最初は {self.ids[d["id"]]} 行目）')
            else:
                self.ids[d["id"]] = line
        if tag == "a" and d.get("name"):
            self.names.add(d["name"])
        for c in (d.get("class") or "").split():
            self.classes.add(c)
        if tag == "html":
            self.html_lang = d.get("lang")
        if tag == "meta":
            if "charset" in d or (d.get("http-equiv", "").lower() == "content-type"):
                self.has_charset = True
            if d.get("name") == "viewport":
                self.has_viewport = True
            if (d.get("http-equiv") or "").lower() == "refresh":
                self.meta_refresh = True
        rel = (d.get("rel") or "").lower().split()
        if tag == "link" and ({"preconnect", "dns-prefetch"} & set(rel)):
            return
        for (t, a) in URL_ATTRS:
            if t == tag and d.get(a):
                if a == "srcset":
                    for part in d[a].split(","):
                        u = part.strip().split(" ")[0]
                        if u:
                            self.urls.append((u, f"{tag}[{a}]", line))
                else:
                    self.urls.append((d[a].strip(), f"{tag}[{a}]", line))


# ----------------------------------------------------------------------

def published_files(root: Path) -> list[Path]:
    """GitHub Pages（Jekyll）で公開されるファイル。_ と . で始まるものは公開されない。"""
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith((".", "_"))]
        for f in filenames:
            if not f.startswith((".", "_")):
                out.append(Path(dirpath) / f)
    return out


def rel_of(root: Path, p: Path) -> str:
    return p.relative_to(root).as_posix()


def resolve_internal(page_rel: str, url: str):
    """内部 URL をサイト内の相対パスに直す。外部なら None、範囲外なら ''。"""
    if url.startswith(SITE_ORIGIN + SITE_PREFIX.rstrip("/")):
        url = url[len(SITE_ORIGIN):]
    sp = urlsplit(url)
    if sp.scheme or sp.netloc:
        return None
    path = unquote(sp.path)
    if path.startswith("/"):
        if not (path + "/").startswith(SITE_PREFIX) and path != SITE_PREFIX.rstrip("/"):
            return ""
        path = path[len(SITE_PREFIX):] if len(path) >= len(SITE_PREFIX) else ""
        base = PurePosixPath("")
    else:
        base = PurePosixPath(page_rel).parent
    parts = []
    for seg in (base / path).parts if path else base.parts:
        if seg == "..":
            if not parts:
                return ""
            parts.pop()
        elif seg not in (".", ""):
            parts.append(seg)
    target = "/".join(parts)
    if path == "" and not url.startswith("/"):
        target = page_rel  # "" や "?x" は自分自身
    elif path.endswith("/") or target == "":
        target = (target + "/index.html").lstrip("/")
    return target


def check_js(scripts: list[tuple[str, str, int]], rel: str, r: Report, node: str | None,
             tmpdir: Path) -> None:
    for i, (typ, code, line) in enumerate(scripts):
        if typ in ("application/ld+json", "application/json"):
            try:
                json.loads(code)
            except json.JSONDecodeError as e:
                r.error(f"{rel}:{line}", f"<script type={typ}> の JSON 構文誤り: {e}")
            continue
        if typ not in ("", "text/javascript", "application/javascript", "module"):
            continue
        if not code.strip() or node is None:
            continue
        ext = ".mjs" if typ == "module" else ".js"
        f = tmpdir / f"s{i}{ext}"
        f.write_text(code, encoding="utf-8")
        p = subprocess.run([node, "--check", str(f)], capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        if p.returncode != 0:
            msg = [l for l in p.stderr.splitlines() if "SyntaxError" in l]
            loc = re.search(r":(\d+)\s*$", p.stderr.splitlines()[0]) if p.stderr else None
            at = line - 1 + int(loc.group(1)) if loc else line
            r.error(f"{rel}:{at}", f"JavaScript の構文誤り: {msg[0] if msg else p.stderr.strip()[:200]}")


def check_required(rel: str, text: str, pp: PageParser, r: Report, senkyo_text: str) -> None:
    w = f"{rel}:1"
    if not pp.html_lang:
        r.error(w, '<html lang="ja"> がない')
    if not pp.has_charset:
        r.error(w, "<meta charset> がない")
    if len(pp.titles) != 1 or not pp.titles[0].strip():
        r.error(w, f"<title> がない、空、または複数（{len(pp.titles)} 個）")
    if text.startswith("﻿"):
        r.bom.append(rel)

    if rel not in TEMPLATE_EXEMPT and not pp.meta_refresh:
        if not pp.has_viewport:
            r.error(w, '<meta name="viewport"> がない')
        if GA_ID not in text:
            r.error(w, f"Google Analytics（{GA_ID}）がない")
        if "topbar" not in pp.classes or "topbar-nav" not in pp.classes:
            r.error(w, '<header class="topbar"> と .topbar-nav がない')
        depth = rel.count("/")
        if depth >= 2 and "breadcrumb" not in pp.classes:
            r.error(w, "子ページなのにパンくず（.breadcrumb）がない")

    top = rel.split("/")[0]
    if rel == f"{top}/index.html" and top in ELECTION_PAGES:
        if "<strong>全ての増税に反対します。</strong>" not in text:
            r.error(w, "選挙ウォッチページに <strong>全ての増税に反対します。</strong> がない")
        if "policy-list" not in pp.classes:
            r.error(w, "選挙ウォッチページに .policy-list（基本方針）がない")
        if "eval-grid" not in pp.classes:
            r.error(w, "選挙ウォッチページに .eval-grid（行政評価）がない")
        if not re.search(r"new Date\(['\"]\d{4}-\d{2}-\d{2}", text):
            r.error(w, "選挙ウォッチページに選挙カウントダウン（new Date('YYYY-MM-DD')）がない")
        if senkyo_text and f"/{top}/" not in senkyo_text:
            r.error(w, f"senkyo/index.html の PAGES に /{top}/ が登録されていない")

    for m in re.finditer(r"(?<![0-9０-９])[一1]円の増税", text):
        line = text.count("\n", 0, m.start()) + 1
        r.error(f"{rel}:{line}", f"「{m.group(0)}」は全角数字の「１円の増税」と書く規則")


def check_site(root: Path, r: Report) -> tuple[set[str], dict[str, list[str]]]:
    files = published_files(root)
    rels = {rel_of(root, p) for p in files}
    node = shutil.which("node")
    if node is None:
        r.warn("(全体)", "node が見つからないため JavaScript の構文検査を省略")
    senkyo_p = root / "senkyo" / "index.html"
    senkyo_text = senkyo_p.read_text(encoding="utf-8", errors="replace") if senkyo_p.exists() else ""

    anchors: dict[str, set[str]] = {}
    links: list[tuple[str, str, str, int]] = []
    external: dict[str, list[str]] = {}

    with tempfile.TemporaryDirectory() as td:
        tmpdir = Path(td)
        for p in sorted(files):
            rel = rel_of(root, p)
            low = rel.lower()
            if low.endswith((".json", ".geojson")):
                try:
                    json.loads(p.read_text(encoding="utf-8-sig"))
                except (json.JSONDecodeError, UnicodeDecodeError) as e:
                    r.error(rel, f"JSON 構文誤り: {e}")
                continue
            if not low.endswith((".html", ".htm")):
                continue
            try:
                text = p.read_bytes().decode("utf-8")
            except UnicodeDecodeError as e:
                r.error(rel, f"UTF-8 として読めない: {e}")
                continue
            pp = PageParser(rel, r)
            pp.feed(text.lstrip("﻿"))
            pp.close()
            anchors[rel] = set(pp.ids) | pp.names
            check_js(pp.scripts, rel, r, node, tmpdir)
            check_required(rel, text, pp, r, senkyo_text)
            for u, kind, line in pp.urls:
                links.append((rel, u, kind, line))
            # スクリプト内のサイト内パス（fetch など）
            for m in re.finditer(r"""(['"])(/kochi-genzei/[^'"$`+\s]*)\1""", text):
                line = text.count("\n", 0, m.start()) + 1
                links.append((rel, m.group(2), "script文字列", line))

    seen_links = set()
    for rel, u, kind, line in links:
        if (rel, u, line) in seen_links:
            continue
        seen_links.add((rel, u, line))
        where = f"{rel}:{line}"
        if not u or u.startswith(("mailto:", "tel:", "javascript:", "data:", "blob:")):
            continue
        if "${" in u or "{{" in u:
            continue
        url, frag = urldefrag(u)
        if url == "" and frag:
            if frag not in anchors.get(rel, set()) and frag != "top":
                r.error(where, f"同じページ内のアンカー #{frag} が見つからない（{kind}）")
            continue
        target = resolve_internal(rel, url)
        if target is None:
            if urlsplit(url).scheme in ("http", "https"):
                external.setdefault(url, []).append(where)
            continue
        if target == "":
            r.error(where, f"サイトの外（/kochi-genzei/ の外）を指す内部パス: {u}")
            continue
        if target not in rels:
            alt = target.rstrip("/") + "/index.html"
            if alt in rels:
                target = alt
            else:
                hidden = any(seg.startswith(("_", ".")) for seg in target.split("/"))
                why = "（_ や . で始まるため公開されない）" if hidden else ""
                r.error(where, f"内部リンク切れ: {u} → {target} がない{why}")
                continue
        if frag and target.endswith((".html", ".htm")):
            if frag not in anchors.get(target, set()):
                r.error(where, f"アンカー切れ: {u}（{target} に id=\"{frag}\" がない）")
    return rels, external


def external_urls_in(root: Path) -> set[str]:
    r = Report()
    _, ext = check_site(root, r)
    return set(ext)


def tree_from_ref(repo: Path, ref: str, dest: Path) -> bool:
    """git archive で ref の内容を dest に展開する。"""
    p1 = subprocess.Popen(["git", "-C", str(repo), "archive", "--format=tar", ref],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    p2 = subprocess.run(["tar", "-x", "-C", str(dest)], stdin=p1.stdout,
                        capture_output=True)
    p1.wait()
    return p1.returncode == 0 and p2.returncode == 0


def fetch_status(url: str, timeout: float) -> tuple[int | None, str]:
    url = quote(url, safe=":/?#[]@!$&'()*+,;=%~")  # 日本語を含む URL を送れる形にする
    headers = {"User-Agent": "Mozilla/5.0 (compatible; kochi-genzei-linkcheck/1.0)",
               "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
    last = ""
    for method in ("HEAD", "GET"):
        req = urllib.request.Request(url, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, ""
        except urllib.error.HTTPError as e:
            if method == "HEAD" and e.code in (400, 403, 404, 405, 429, 500, 501, 503):
                last = f"HTTP {e.code}"
                continue  # HEAD を受け付けないサーバーがあるので GET で確かめ直す
            return e.code, f"HTTP {e.code}"
        except Exception as e:  # 接続できない、時間切れ、証明書など
            last = f"{type(e).__name__}: {e}"
            if method == "HEAD":
                continue
            return None, last
    return None, last


def check_external(urls: dict[str, list[str]], r: Report, delay: float, timeout: float,
                   fail: bool) -> None:
    items = sorted(urls)
    print(f"外部リンク {len(items)} 件を {delay:g} 秒間隔で確認します", file=sys.stderr)
    last_host_time: dict[str, float] = {}
    for n, url in enumerate(items, 1):
        host = urlsplit(url).netloc
        wait = last_host_time.get(host, 0) + delay - time.monotonic()
        if n > 1:
            time.sleep(max(wait, min(delay, 1.0)))
        status, msg = fetch_status(url, timeout)
        last_host_time[host] = time.monotonic()
        ok = status is not None and status < 400
        print(f"  [{n}/{len(items)}] {status or '---'} {url}", file=sys.stderr)
        if not ok:
            where = urls[url][0] + (f" ほか{len(urls[url]) - 1}箇所" if len(urls[url]) > 1 else "")
            note = "（ボット除けで拒否された可能性）" if status in (403, 429) else ""
            text = f"外部リンクに届かない: {url} → {msg}{note}"
            (r.error if fail else r.warn)(where, text)


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=None, help="検査するディレクトリ（既定はリポジトリの作業ツリー）")
    ap.add_argument("--external", choices=["off", "new", "all"], default="off",
                    help="外部リンクの確認: off=しない, new=--base に無かったものだけ, all=全部")
    ap.add_argument("--base", default=None, help="--external new の比較元（git の ref）")
    ap.add_argument("--delay", type=float, default=2.0, help="外部リンクの確認の間隔（秒、同じサイトへは最低この間隔）")
    ap.add_argument("--timeout", type=float, default=15.0)
    ap.add_argument("--external-fail", action="store_true", help="外部リンクの失敗を誤りとして扱う")
    args = ap.parse_args()

    repo = Path(__file__).resolve().parent.parent
    root = Path(args.root).resolve() if args.root else repo
    r = Report()
    _, external = check_site(root, r)

    if args.external == "new":
        old: set[str] = set()
        if args.base:
            with tempfile.TemporaryDirectory() as td:
                if tree_from_ref(repo, args.base, Path(td)):
                    old = external_urls_in(Path(td))
                else:
                    r.warn("(全体)", f"比較元 {args.base} を展開できず、外部リンクを全件確認します")
        external = {u: w for u, w in external.items() if u not in old}
    if args.external != "off" and external:
        check_external(external, r, args.delay, args.timeout, args.external_fail)

    if r.bom:
        r.warn("(全体)", f"UTF-8 の BOM が付いたファイル {len(r.bom)} 件（表示には影響しない）: " + ", ".join(r.bom))
    for w in r.warnings:
        print(f"警告  {w}")
    for e in r.errors:
        print(f"誤り  {e}")
    print(f"結果: 誤り {len(r.errors)} 件、警告 {len(r.warnings)} 件"
          f"（外部リンク確認: {args.external}、対象 {len(external) if args.external != 'off' else 0} 件）")
    return 1 if r.errors else 0


if __name__ == "__main__":
    sys.exit(main())

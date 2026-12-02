"""本地 Review 页面：`specify --root example_specs web`。

页面只读取项目文件，唯一的写入口是调整 change 优先级。
"""

from __future__ import annotations

import re
import webbrowser
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from difflib import unified_diff
from functools import cache
from hashlib import sha256
from html import escape
from html.parser import HTMLParser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from itertools import groupby
from json import dumps, loads
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlencode

from markdown_it.token import Token
from markdown_it.utils import EnvType, OptionsDict

from .archive import ArchiveService
from .config import load_config
from .contract import ContractIdentity
from .errors import SpecifyError
from .history import ContractHistory, ContractRef, HistoryRecord
from .index import list_specs
from .merge import apply
from .models import (
    CHANGE_PRIORITIES,
    Change,
    Contract,
    DeltaDocument,
    DeltaOperation,
    SpecDocument,
)
from .parse.delta import parse_delta_file
from .parse.spec import parse_spec_file
from .parse.tasks import parse_tasks_file
from .paths import RepoPaths, scan_changes, validate_id
from .priority import ArchivedChange, ChangeNotFound, set_change_priority
from .references import ContractLinks, reference_markdown
from .spec_metadata import SpecMetadata
from .validate.changes import read_metadata

SPEC_ACTIONS = {"create": "新增 Spec", "modify": "修改 Spec", "remove": "删除 Spec"}
CONTRACT_ACTIONS = {
    "ADDED": "新增",
    "MODIFIED": "修改",
    "REMOVED": "删除",
    "RENAMED": "重命名",
}
READ_ERRORS = (OSError, UnicodeError, SpecifyError)
DIAGRAM_LANGUAGES = {"pele", "mermaid"}
PRIORITY_ROUTE = "/change/priority"
MAX_REQUEST_BYTES = 4096
SEARCH_ICON = (
    '<svg viewBox="0 0 16 16" width="15" height="15" aria-hidden="true" focusable="false">'
    '<circle cx="6.5" cy="6.5" r="4.5" fill="none" stroke="currentColor" stroke-width="1.6"/>'
    '<path d="m10.2 10.2 4 4" fill="none" stroke="currentColor" stroke-width="1.6" '
    'stroke-linecap="round"/></svg>'
)
CLEAR_ICON = (
    '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" focusable="false">'
    '<path d="m4.5 4.5 7 7m0-7-7 7" fill="none" stroke="currentColor" stroke-width="1.6" '
    'stroke-linecap="round"/></svg>'
)
CHEVRON_ICONS = {
    "prev": (
        '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" focusable="false">'
        '<path d="M10 3 5 8l5 5" fill="none" stroke="currentColor" stroke-width="1.8" '
        'stroke-linecap="round" stroke-linejoin="round"/></svg>'
    ),
    "next": (
        '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" focusable="false">'
        '<path d="m6 3 5 5-5 5" fill="none" stroke="currentColor" stroke-width="1.8" '
        'stroke-linecap="round" stroke-linejoin="round"/></svg>'
    ),
}


@dataclass(frozen=True)
class SearchState:
    """一次查找的条件和退出地址，供查找栏与左栏命中列表共用。"""

    query: str
    use_regex: bool
    match_case: bool
    whole_word: bool
    spec_type: str
    clear_url: str
    # 当前打开的 Spec；切换查找条件时保留，避免跳回第一条命中。
    reference: str = ""

    @property
    def active(self) -> bool:
        """空查询表示普通浏览，不显示命中步进。"""

        return bool(self.query)


@dataclass(frozen=True)
class SpecMatch:
    """一个正式 Spec 的搜索结果：只保留命中的 Contract。"""

    reference: str
    contracts: list[Contract]


class ReviewPage:
    """每次导航读取当前项目，使用原生链接和折叠控件，不写任何文件。"""

    def __init__(self, paths: RepoPaths):
        """复用 CLI 的目录发现规则，避免 Web 将任意 URL 映射为文件。"""

        self.paths = paths
        self.config = load_config(paths)
        self.specs = {
            f"{kind}:{name}": paths.specs / kind / name / "spec.md"
            for kind, name in list_specs(paths, self.config)
        }
        self.changes = {change.id: change for change in scan_changes(paths)}
        self.history = ContractHistory(paths)
        self._links: ContractLinks | None = None
        # 识别 HTML 块以忽略其中的引用，但原样转义，不执行项目文档中的 HTML。
        self.markdown = reference_markdown()
        self.markdown.renderer.rules["html_block"] = self.render_inert_html
        self.markdown.renderer.rules["html_inline"] = self.render_inert_html
        self.markdown.renderer.rules["contract_reference"] = self.render_reference
        # 保留默认围栏规则，把 pele/mermaid 代码块替换成可挂载的图表容器。
        self.default_fence = self.markdown.renderer.rules["fence"]
        self.markdown.renderer.rules["fence"] = self.render_fence

    def contract_links(self) -> ContractLinks:
        """按需读取当前正式 Spec，在本次页面渲染时共用关系图。"""

        if self._links is None:
            documents = {}
            for path in self.specs.values():
                try:
                    documents[path] = parse_spec_file(path)
                except READ_ERRORS:
                    # 单份 Spec 无法读取时，直接打开它会显示原错误。
                    continue
            self._links = ContractLinks(documents)
        return self._links

    @staticmethod
    def render_inert_html(
        tokens: Sequence[Token], index: int, options: OptionsDict, env: EnvType
    ) -> str:
        """显示原始 HTML 文本，保留只读 Review 对不可信文档的限制。"""

        return escape(tokens[index].content)

    def render_reference(
        self, tokens: Sequence[Token], index: int, options: OptionsDict, env: EnvType
    ) -> str:
        """将引用链接到当前正式 Contract，缺失时明确标记。"""

        reference = tokens[index].content
        contract = self.contract_links().contracts.get(reference)
        if contract is None:
            return f'<span class="contract-reference-missing" title="目标 Contract 不存在">@[{escape(reference)}]</span>'
        spec, contract_id = reference.rsplit(":", 1)
        url = escape(urlencode({"spec": spec}))
        blocks = self.markdown.parse(contract.body)
        # 摘要取正文文本，省去 Markdown 标记和章节标题。
        snippets = [
            "".join(
                " " if child.type in {"softbreak", "hardbreak"} else child.content
                for child in block.children or []
                if child.type
                in {
                    "text",
                    "code_inline",
                    "contract_reference",
                    "softbreak",
                    "hardbreak",
                }
            )
            for position, block in enumerate(blocks)
            if block.type == "inline" and blocks[position - 1].type != "heading_open"
        ]
        summary = " ".join(" ".join(snippets).split())
        preview = summary if len(summary) <= 160 else summary[:159] + "…"
        return (
            f'<a class="contract-reference" href="/?{url}#contract-{contract_id}" '
            f'data-reference-title="{escape(contract.title)}" data-reference-preview="{escape(preview)}">'
            f"{escape(reference)}</a>"
        )

    def render_fence(
        self,
        tokens: Sequence[Token],
        index: int,
        options: OptionsDict,
        env: EnvType,
    ) -> str:
        """把图表围栏转成可挂载容器，其他语言沿用默认代码块。"""

        token = tokens[index]
        info = token.info.strip()
        language = info.split(maxsplit=1)[0].lower() if info else ""
        if language not in DIAGRAM_LANGUAGES:
            return self.default_fence(tokens, index, options, env)
        # 源码保留在 details 中：脚本不可用或渲染失败时仍可阅读和复制。
        return (
            '<figure class="diagram" data-pele>'
            '<div class="diagram-canvas" data-pele-canvas role="img" '
            'aria-label="Pele 图表，图表源码见下方">'
            '<p class="diagram-pending">正在渲染图表…</p></div>'
            '<details class="diagram-source"><summary>查看图表源码</summary>'
            f"<pre><code>{escape(token.content)}</code></pre></details>"
            "</figure>"
        )

    def render(
        self, query: dict[str, list[str]], revision: str = ""
    ) -> tuple[HTTPStatus, str]:
        """按当前 tab 生成导航和详情；未知引用不进入磁盘读取流程。"""

        self._links = None
        if "graph" in query:
            return HTTPStatus.OK, self.review_shell("graph", self.spec_graph(), revision)
        # 查找词、大小写/全字/正则开关和类型限定共同决定左栏范围与正文高亮。
        search = query.get("q", [""])[0].strip()
        use_regex = query.get("re", [""])[0] == "1"
        match_case = query.get("case", [""])[0] == "1"
        whole_word = query.get("word", [""])[0] == "1"
        spec_type = query.get("type", [""])[0]
        if spec_type not in self.config["specTypes"]:
            spec_type = ""
        pattern, search_error = search_pattern(
            search, use_regex, match_case, whole_word
        )
        searching = bool(search)
        matches: list[SpecMatch] = []
        read_errors: list[str] = []
        tab = "change" if "change" in query else "spec"
        cutoff = ""
        if searching:
            tab = "spec"
            if pattern is not None:
                matches, read_errors = self.search_specs(pattern, spec_type)
            entries = {
                match.reference: self.specs[match.reference] for match in matches
            }
            groups = (
                (ref.split(":", 1)[0], ref, ref.split(":", 1)[1], None)
                for ref in entries
            )
        elif tab == "change":
            cutoff = query.get("priority", [""])[0]
            if cutoff not in CHANGE_PRIORITIES:
                cutoff = ""
            entries = self.change_entries(cutoff)
            groups = (
                (item.status, item.id, item.id, item.priority)
                for item in entries.values()
            )
        else:
            entries = self.specs
            groups = (
                (ref.split(":", 1)[0], ref, ref.split(":", 1)[1], None)
                for ref in entries
            )

        selected = query.get(tab, [""])[0]
        filter_control = ""
        clear_url = ""
        status = HTTPStatus.OK
        if searching:
            # 右侧只保留命中的 Contract，并自动打开左栏第一条命中项。
            if selected and selected not in self.specs:
                status = HTTPStatus.NOT_FOUND
                detail = f'<p class="notice">找不到 spec：{escape(selected)}</p>'
                clear_url = "/"
            else:
                # 切换条件时保留当前 Spec；它不再命中则跳到第一条命中项。
                if selected and selected not in entries:
                    selected = ""
                selected = selected or next(iter(entries), "")
                clear_url = f"/?{urlencode({'spec': selected})}" if selected else "/"
                if search_error:
                    detail = notice(search_error)
                elif not selected:
                    detail = self.search_empty(search, spec_type, clear_url)
                else:
                    match = next(
                        (item for item in matches if item.reference == selected), None
                    )
                    only = (
                        {item.id for item in match.contracts}
                        if match is not None
                        else set()
                    )
                    try:
                        detail = self.spec_detail(
                            selected, self.specs[selected], pattern, only
                        )
                    except READ_ERRORS as error:
                        detail = notice(error)
                detail = "".join(notice(error) for error in read_errors) + detail
        else:
            # 当前 change 被筛掉时选中首条匹配项，未知 ID 仍按原规则报错。
            if tab == "change" and selected in self.changes and selected not in entries:
                selected = ""
            selected = selected or next(iter(entries), "")
            if tab == "change":
                filter_control = priority_filter(cutoff, selected)
            try:
                if selected and selected not in entries:
                    status = HTTPStatus.NOT_FOUND
                    detail = f'<p class="notice">找不到 {tab}：{escape(selected)}</p>'
                elif not selected:
                    if cutoff:
                        detail = notice("没有符合此优先级筛选的 Change。")
                    else:
                        detail = f'<p class="notice">当前项目还没有 {"Change" if tab == "change" else "正式 Spec"}。</p>'
                elif tab == "change":
                    detail = self.change_detail(self.changes[selected])
                else:
                    detail = self.spec_detail(selected, self.specs[selected])
            except READ_ERRORS as error:
                detail = notice(error)

        state = SearchState(
            search,
            use_regex,
            match_case,
            whole_word,
            spec_type,
            clear_url,
            selected if selected in self.specs else "",
        )
        if searching:
            sidebar = self.search_sidebar(state, matches, selected)
        else:
            # change 条目自带优先级按钮，spec 条目仍用普通链接。
            sidebar = filter_control + "".join(
                f"<h2>{escape(group)}</h2><ul>"
                + "".join(
                    change_item(self.changes[key], key == selected, cutoff)
                    if tab == "change"
                    else f"<li>{link(tab, key, label, key == selected, cutoff)}</li>"
                    for _, key, label, _ in items
                )
                + "</ul>"
                for group, items in groupby(groups, key=lambda item: item[0])
            )
        # 正文里的 mark 数量即查找栏的命中总数，步进和计数由脚本接管。
        findbar = self.search_form(state, detail.count("<mark>"))
        # 只有页面出现图表时才加载 Pele，避免普通阅读也下载渲染器。
        diagram_script = (
            '<script src="/pele.js" defer></script>'
            if '<figure class="diagram" data-pele>' in detail
            else ""
        )
        return status, self.review_shell(
            tab, detail, revision, findbar, sidebar, cutoff, diagram_script
        )

    def review_shell(
        self,
        tab: str,
        detail: str,
        revision: str,
        findbar: str = "",
        sidebar: str = "",
        cutoff: str = "",
        diagram_script: str = "",
    ) -> str:
        """共用顶部导航，关系图独占整行阅读区域。"""

        script = (
            '<script src="/spec-graph.js" defer></script>'
            if tab == "graph"
            else diagram_script
        )
        navigation = (
            "" if tab == "graph"
            else f'<nav class="sidebar" aria-label="项目列表">{sidebar}</nav>'
        )
        layout = "graph-layout" if tab == "graph" else "layout"
        # 优先级菜单和错误弹窗只在 change 视图出现，其他视图没有写入口。
        actions = priority_actions() if tab == "change" else ""
        return f"""<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="specify-revision" content="{escape(revision)}">
<title>Specify · Review</title><link rel="stylesheet" href="/review.css">
{script}<script src="/review.js" defer></script></head>
<body><a class="skip" href="#review">跳到详情</a>
<header><div class="frame"><h1>Specify <small>Review</small></h1>
<p>{escape(self.paths.root.name)} <span class="pill">本地 · 可调优先级</span></p>
<div class="header-bar"><nav aria-label="视图">{link("spec", "", f"正式 Spec ({len(self.specs)})", tab == "spec")}
{link("change", "", f"Changes ({len(self.changes)})", tab == "change", cutoff=cutoff)}
{link("graph", "", "Spec 图", tab == "graph")}</nav>
{findbar}</div></div></header>
<div class="frame {layout}">{navigation}
<main id="review">{detail}</main></div>{actions}</body></html>"""

    def spec_graph(self) -> str:
        """向全局关系图传入正式 Spec 节点与跨 Spec 引用。"""

        if not self.specs:
            return notice("当前项目还没有正式 Spec。")
        links = self.contract_links()
        contracts: dict[str, list[str]] = {reference: [] for reference in self.specs}
        for reference in links.contracts:
            spec, _ = reference.rsplit(":", 1)
            contracts[spec].append(reference)
        graph = {
            "nodes": list(self.specs),
            "edges": links.spec_edges(),
            "contracts": contracts,
        }
        return f"""
<section class="spec-graph" data-spec-graph="{escape(dumps(graph))}">
  <div class="spec-graph-bar">
    <h2 id="graph-title">Spec 图</h2>
    <div class="spec-graph-controls">
      <label><input type="checkbox" data-graph-isolates checked> 孤立节点</label>
      <div class="spec-graph-zoom" aria-label="缩放">
        <button type="button" data-graph-zoom="out" aria-label="缩小">−</button>
        <button type="button" data-graph-zoom="reset" aria-label="重置视图">重置</button>
        <button type="button" data-graph-zoom="in" aria-label="放大">+</button>
      </div>
    </div>
  </div>
  <div class="spec-graph-stage">
    <svg class="spec-graph-canvas" tabindex="0" aria-labelledby="graph-title"
      aria-describedby="graph-help"><g data-graph-world></g></svg>
    <aside class="spec-graph-preview" data-graph-preview hidden>
      <strong data-graph-preview-name></strong>
      <ul data-graph-preview-contracts aria-label="完整 Contract 引用"></ul>
    </aside>
  </div>
  <p id="graph-help" class="spec-graph-help">拖动空白处平移，滚轮缩放，点击节点打开 Spec</p>
</section>"""

    def search_form(self, state: SearchState, hit_total: int) -> str:
        """渲染标题栏右侧的查找栏：输入、条件开关和命中步进。"""

        # 类型选项来自项目配置，非法值已在渲染前被忽略。
        options = ['<option value="">全部类型</option>']
        for kind in self.config["specTypes"]:
            current = " selected" if kind == state.spec_type else ""
            options.append(
                f'<option value="{escape(kind)}"{current}>{escape(kind)}</option>'
            )

        def toggle(name: str, label: str, hint: str, checked: bool) -> str:
            """渲染一个用缩写显示的条件开关，具体含义放在 title 中。"""

            mark = " checked" if checked else ""
            return (
                f'<label class="find-toggle" title="{hint}">'
                f'<input type="checkbox" name="{name}" value="1"{mark} '
                f'aria-label="{hint}"><span>{label}</span></label>'
            )

        clear = (
            f' data-clear-url="{escape(state.clear_url)}"' if state.clear_url else ""
        )
        # 有查找词时左侧变成退出按钮，没有时保留可点击的搜索入口。
        if state.active:
            lead = (
                f'<a class="findbar-lead" href="{escape(state.clear_url)}" '
                f'aria-label="清除搜索" title="清除搜索（Esc）">{CLEAR_ICON}</a>'
            )
        else:
            lead = (
                '<button class="findbar-lead" type="submit" aria-label="搜索" '
                f'title="搜索">{SEARCH_ICON}</button>'
            )
        nav = ""
        if state.active and hit_total:
            nav = (
                '<div class="findbar-nav">'
                '<button type="button" class="findbar-step" data-find-prev '
                f'aria-label="上一个命中" title="上一个命中（Shift+Enter）">'
                f"{CHEVRON_ICONS['prev']}</button>"
                '<button type="button" class="findbar-step" data-find-next '
                f'aria-label="下一个命中" title="下一个命中（Enter）">'
                f"{CHEVRON_ICONS['next']}</button>"
                f'<span class="findbar-count" data-find-count aria-live="polite">'
                f"1/{hit_total}</span></div>"
            )
        # 条件开关提交时带上当前 Spec，仍命中就留在原页面。
        keep = (
            f'<input type="hidden" name="spec" value="{escape(state.reference)}">'
            if state.reference and state.active
            else ""
        )
        # 搜索页保留焦点，回车可以连续跳到下一处命中。
        autofocus = " autofocus" if state.active else ""
        return (
            f'<form class="findbar" role="search" action="/"{clear} data-spec-search '
            f'data-query="{escape(state.query)}">'
            f"{keep}{lead}"
            '<div class="findbar-field">'
            '<label class="visually-hidden" for="spec-search">搜索 Spec 内容</label>'
            f'<input id="spec-search" name="q" type="search" value="{escape(state.query)}" '
            'placeholder="搜索 Spec 内容…" autocomplete="off" spellcheck="false"'
            f"{autofocus} "
            'title="按 Enter 搜索或跳到下一个命中，Shift+Enter 返回上一个" '
            'aria-keyshortcuts="/">'
            '<div class="findbar-toggles">'
            + toggle("case", "Aa", "区分大小写", state.match_case)
            + toggle("word", "wd", "全字匹配（whole word）", state.whole_word)
            + toggle("re", ".*", "正则表达式", state.use_regex)
            + "</div></div>"
            '<label class="findbar-type" title="限定 Spec 类型">'
            '<span class="visually-hidden">限定 Spec 类型</span>'
            f'<select name="type">{"".join(options)}</select></label>'
            f"{nav}</form>"
        )

    def search_sidebar(
        self, state: SearchState, matches: list[SpecMatch], selected: str
    ) -> str:
        """左栏只列命中的 Spec，按类型分组并标出命中数量。"""

        # 命中项链接保留查找条件，方便连续查看多个 Spec。
        def item(match: SpecMatch) -> str:
            """渲染一条命中 Spec 和它命中的 Contract 数量。"""

            url = escape(search_href(match.reference, state))
            current = ' aria-current="page"' if match.reference == selected else ""
            name = match.reference.split(":", 1)[1]
            return (
                f'<li><a class="search-hit-link" href="{url}"{current}>'
                f"<span>{escape(name)}</span>"
                f'<span class="hit-count">{len(match.contracts)}</span></a></li>'
            )

        contracts = sum(len(match.contracts) for match in matches)
        status = (
            f'<p class="search-status"><span>{len(matches)} 个 Spec 命中 · '
            f"{contracts} 条 Contract</span></p>"
        )
        groups = "".join(
            f'<h2>{escape(kind)}</h2><ul class="search-hits">'
            + "".join(item(match) for match in items)
            + "</ul>"
            for kind, items in groupby(
                matches, key=lambda match: match.reference.split(":", 1)[0]
            )
        )
        return status + groups

    def search_empty(self, search: str, spec_type: str, clear_url: str) -> str:
        """没有命中时说明搜索范围，并提供清除入口。"""

        scope = f"在 {escape(spec_type)} 类型中" if spec_type else "在正式 Spec 中"
        return (
            '<section class="card search-empty"><p class="eyebrow">没有结果</p>'
            f"<h3>{scope}没有找到 “{escape(search)}”</h3>"
            "<p>搜索范围包括 Contract 的 ID、标题和正文；只保留命中 Contract 所属的 Spec。</p>"
            f'<a class="search-clear" href="{escape(clear_url)}">清除搜索</a></section>'
        )

    def search_specs(
        self, pattern: re.Pattern[str], spec_type: str = ""
    ) -> tuple[list[SpecMatch], list[str]]:
        """像 rg 一样只搜索 Contract 内容，保留命中 Contract 所属的 Spec。"""

        matches: list[SpecMatch] = []
        errors: list[str] = []
        for reference, path in self.specs.items():
            # 类型限定直接复用目录前缀，避免扫描范围外的文件。
            if spec_type and not reference.startswith(f"{spec_type}:"):
                continue
            try:
                document = parse_spec_file(path)
            except READ_ERRORS as error:
                # 单个坏文件不阻断其他 Spec 的搜索结果。
                errors.append(str(error))
                continue
            contracts = [
                contract
                for contract in document.contracts
                if matches_contract(pattern, contract)
            ]
            if contracts:
                matches.append(SpecMatch(reference, contracts))
        return matches, errors

    def change_entries(self, cutoff: str) -> dict[str, Change]:
        """按状态分组和优先级输出可见 change，同级沿用原扫描顺序。"""

        rank = CHANGE_PRIORITIES.index
        max_rank = rank(cutoff) if cutoff else len(CHANGE_PRIORITIES) - 1
        entries: dict[str, Change] = {}
        for _, changes in groupby(self.changes.values(), key=lambda item: item.status):
            group = list(changes)
            for change in group:
                try:
                    change.metadata = read_metadata(change)
                except READ_ERRORS:
                    # 保留坏草稿的导航入口，选中后由详情展示实际错误。
                    change.metadata = {}
            for change in sorted(group, key=lambda item: rank(item.priority)):
                if rank(change.priority) <= max_rank:
                    entries[change.id] = change
        return entries

    def spec_detail(
        self,
        reference: str,
        path: Path,
        pattern: re.Pattern[str] | None = None,
        only: set[str] | None = None,
    ) -> str:
        """渲染当前 Spec；搜索时只显示命中的 Contract 并标记关键词。"""

        spec = parse_spec_file(path)
        description = SpecMetadata(path).description() or ""
        contracts = [
            contract
            for contract in spec.contracts
            if only is None or contract.id in only
        ]
        if only is not None:
            # 搜索视图保留整份 Spec 的入口，方便暂时离开过滤结果。
            full = escape(urlencode({"spec": reference}))
            eyebrow = (
                f'<div class="spec-meta"><p class="eyebrow">当前正式 Spec · '
                f"命中 {len(contracts)} / {len(spec.contracts)} 条 Contract</p>"
                f'<a class="spec-full-link" href="/?{full}">查看完整 Spec</a></div>'
            )
        else:
            eyebrow = f'<p class="eyebrow">当前正式 Spec · {len(spec.contracts)} 条 Contract</p>'
        cards = "".join(
            f'<section class="card" id="contract-{escape(contract.id)}">'
            f"<code>{highlighted(contract.id, pattern)}</code>"
            f"<h3>{highlighted(contract.title, pattern)}</h3>"
            f"{self.contract_body(contract, pattern)}</section>"
            for contract in contracts
        )
        empty = (
            '<p class="notice">该 Spec 没有命中的 Contract，可能只命中了引用或简介。</p>'
            if only is not None and not contracts
            else ""
        )
        return (
            f"{eyebrow}<h2>{highlighted(reference, pattern)}</h2>"
            f"<p>{highlighted(description, pattern)}</p>{empty}{cards}"
        )

    def contract_body(
        self, contract: Contract, pattern: re.Pattern[str] | None = None
    ) -> str:
        """渲染 Contract 正文；搜索时只高亮文本节点，不改动 HTML 结构。"""

        body = self.markdown.render(contract.body)
        return highlight_html(body, pattern) if pattern is not None else body

    def change_detail(self, change: Change) -> str:
        """读取 change 说明、生命周期及声明的每个目标 Spec。"""

        metadata = change.metadata or read_metadata(change)
        change.metadata = metadata
        title = str(metadata.get("title") or change.id)
        header = (
            f'<p class="eyebrow">{escape(change.status)} · {escape(change.kind)} · {escape(change.id)}</p>'
            f"<h2>{escape(title)}</h2>"
        )
        try:
            source = (change.path / "change.md").read_text(encoding="utf-8")
            env: dict[str, object] = {}
            tokens = self.markdown.parse(source, env)
            # 总览已经展示名称，省略说明中完全相同的首个一级标题。
            if (
                change.status != "proposed"
                and len(tokens) >= 3
                and tokens[0].tag == "h1"
                and tokens[1].content.strip() == title
            ):
                tokens = tokens[3:]
            context = self.markdown.renderer.render(tokens, self.markdown.options, env)
        except READ_ERRORS as error:
            context = notice(error)

        # 需求录入只展示正文。实施准备之后才出现任务、影响树和差异。
        if change.status == "proposed":
            return (
                f'{header}<section class="card proposal-document" tabindex="0" '
                f'aria-label="需求正文">{context}</section>'
            )

        receipt = metadata.get("sync")
        history_id = receipt.get("historyId") if isinstance(receipt, dict) else None
        # 已同步或归档的 delta 不得以最新正文重放；拒绝项只展示声明。
        if change.status == "rejected":
            mode, label = "rejected", "未采纳 · 仅展示声明，未应用到正式 Spec"
        elif change.status == "archived" or receipt is not None:
            mode, label = "history", "历史差异 · 读取当次同步快照"
        else:
            mode, label = "preview", "未同步 · 按捕获的 Contract 基线预览，尚未生效"

        impact = metadata.get("specImpact")
        targets = metadata.get("affects")
        if (
            isinstance(impact, dict)
            and impact.get("kind") == "none"
            and targets is None
        ):
            affected = f'<p class="notice">不影响正式 Spec：{escape(str(impact.get("reason", "")))}</p>'
        elif isinstance(targets, list) and targets and impact is None:
            branches = "".join(
                f"<li>{self.target_detail(change, target, mode, history_id)}</li>"
                for target in targets
            )
            # 以 change 为根，右侧按 affects 分出 Spec，再连到各 Contract。
            affected = (
                f'<div class="impact-toolbar"><p class="review-mode">{label}</p>'
                '<button type="button" class="impact-toggle" data-toggle-diffs hidden>展开全部</button></div>'
                f'<section class="impact-tree" aria-label="Change 影响树">'
                '<svg class="impact-curves" aria-hidden="true"></svg>'
                f'<div class="impact-source"><strong>Change</strong><code>{escape(change.id)}</code></div>'
                f'<ul class="impact-branches" role="list">{branches}</ul>'
                '<aside id="current-spec-panel" class="spec-inspector" aria-label="当前 Spec" hidden>'
                '<button type="button" class="spec-inspector-close" aria-label="收起 Spec" '
                'title="收起 Spec" data-close-spec><span aria-hidden="true"></span></button>'
                "<div data-spec-content></div></aside></section>"
            )
        elif change.status == "processing" and targets is None and impact is None:
            affected = notice("尚未声明对正式 Spec 的影响。")
        elif change.status == "rejected" and targets is None and impact is None:
            affected = ""
        else:
            affected = notice(
                f"{change.path / 'meta-data.yaml'}：预期非空 affects 列表或 specImpact.kind: none。"
            )

        reason = metadata.get("rejectedReason")
        rejection = (
            f'<p class="notice">拒绝原因：{escape(str(reason))}</p>' if reason else ""
        )
        tasks = self.task_progress(change) if affected else ""
        return (
            f"{header}{self.change_dates(change)}{rejection}"
            f'<div class="change-overview{" with-tasks" if tasks else ""}">'
            '<section class="change-description"><h3>变更说明</h3>'
            f'<div class="description-body">{context}</div></section>{tasks}</div>'
            + (
                f'<section class="change-impact"><h3>影响的 Spec</h3>{affected}</section>'
                if affected
                else ""
            )
        )

    def change_dates(self, change: Change) -> str:
        """用元数据和回执渲染已有的时间，保留记录的时区。"""

        metadata = change.metadata
        receipt = metadata.get("sync")
        dates = [
            ("创建", metadata.get("createdAt")),
            ("更新", metadata.get("updatedAt")),
            ("同步", receipt.get("appliedAt") if isinstance(receipt, dict) else None),
        ]
        warning = ""
        if change.status == "archived":
            try:
                dates.append(("归档", ArchiveService(self.paths).archived_at(change)))
            except READ_ERRORS as error:
                # 清单读取失败时保留其余时间和 change 内容。
                warning = notice(error)

        rows = []
        for label, value in dates:
            # YAML 时间戳既可能是 datetime，也可能是加引号的字符串。
            if isinstance(value, str):
                try:
                    value = datetime.fromisoformat(value)
                except ValueError:
                    continue
            if isinstance(value, datetime) and value.utcoffset() is not None:
                timestamp = value.isoformat(timespec="seconds")
                rows.append(
                    f'<div><dt>{label}</dt><dd><time datetime="{timestamp}">'
                    f"{value:%Y-%m-%d %H:%M:%S} <span>{timestamp[19:]}</span></time></dd></div>"
                )
        metadata_html = f'<dl class="change-dates">{"".join(rows)}</dl>' if rows else ""
        return metadata_html + warning

    def task_progress(self, change: Change) -> str:
        """从 tasks.md 计算完成度并渲染每项任务的复选框状态。"""

        try:
            tasks = parse_tasks_file(change.path / "tasks.md")
        except READ_ERRORS as error:
            # 缺失或无效不等于零进度，也不应挡住下方的影响树。
            return f'<section class="task-progress"><h3>任务进度不可用</h3>{notice(error)}</section>'

        done = sum(task.done for task in tasks)
        total = len(tasks)
        percent = done * 100 // total
        # 方框只展示状态，供读屏使用的文字保留在任务描述里。
        rows = "".join(
            f'<li><span class="task-state{" complete" if task.done else ""}" aria-hidden="true"></span>'
            f'<span><span class="visually-hidden">{"已完成" if task.done else "待完成"} </span>'
            f"<code>{escape(task.number)}</code> {escape(task.text)}</span></li>"
            for task in tasks
        )
        return (
            '<section class="task-progress"><div class="task-heading"><h3>任务进度</h3>'
            f'<span class="task-count">已完成 {done} / {total} · {percent}%</span></div>'
            f'<progress aria-label="任务完成进度" value="{done}" max="{total}">{percent}%</progress>'
            f'<ul class="task-list">{rows}</ul></section>'
        )

    def target_detail(
        self, change: Change, target: object, mode: str, history_id: object
    ) -> str:
        """验证目录段，按目标渲染 Contract 操作；单个坏草稿不遮住别的目标。"""

        if not isinstance(target, dict):
            return notice(f"affects 项必须是映射，当前值：{target!r}")
        kind, name, action = target.get("type"), target.get("id"), target.get("change")
        if not (
            isinstance(kind, str)
            and kind in self.config["specTypes"]
            and isinstance(name, str)
            and validate_id(name)
            and isinstance(action, str)
            and action in SPEC_ACTIONS
        ):
            return notice(
                f"affects 项必须使用已配置类型、kebab-case ID 和 create/modify/remove，当前值：{target!r}"
            )

        reference = f"{kind}:{name}"
        path = change.path / "deltas" / kind / f"{name}.md"
        try:
            delta = parse_delta_file(path)
        except READ_ERRORS as error:
            rows = notice(error)
        else:
            current_contracts: dict[str, Contract] | None = {}
            warning = ""
            current_path = self.specs.get(reference)
            try:
                if current_path is not None and mode != "rejected":
                    current_contracts = {
                        item.id: item
                        for item in parse_spec_file(current_path).contracts
                    }
            except READ_ERRORS as error:
                current_contracts = None
                warning = notice(error)
            by_id: dict[str, list[DeltaOperation]] = {}
            for item in delta.operations:
                by_id.setdefault(item.contract_id, []).append(item)
            # 同一 Contract 只有一条边；重命名又修改时以修改色连线。
            contracts = "".join(
                f'<li class="{items[-1].operation.lower()}">'
                + self.operation_detail(
                    change,
                    (kind, name, contract_id),
                    items,
                    mode,
                    history_id,
                    current_contracts,
                )
                + "</li>"
                for contract_id, items in by_id.items()
            )
            rows = f'<ul class="impact-contracts" role="list">{contracts}</ul>{warning}'
        heading = (
            f'<span class="pill">{SPEC_ACTIONS[action]}</span> '
            f"<code>{escape(reference)}</code>"
        )
        current = reference in self.specs
        if current:
            url = escape(urlencode({"spec": reference}))
            heading = (
                f'<a class="target-current" href="/?{url}" aria-controls="current-spec-panel" '
                f'aria-expanded="false" data-open-spec>{heading}'
                '<span class="target-arrow" aria-hidden="true"></span></a>'
            )
        return (
            f'<section class="target"><div class="impact-node target-node{" has-current" if current else ""}">'
            f"<h4>{heading}</h4></div>{rows}</section>"
        )

    def operation_detail(
        self,
        change: Change,
        reference: ContractRef,
        items: list[DeltaOperation],
        mode: str,
        history_id: object,
        current_contracts: dict[str, Contract] | None,
    ) -> str:
        """合并同一 Contract 的重命名和修改，用一份 diff 展示净变化。"""

        contract_id = reference[-1]
        ref = ":".join(reference)
        badges = " ".join(
            f'<span class="pill {item.operation.lower()}">{CONTRACT_ACTIONS[item.operation]}</span>'
            for item in items
        )
        diff: str | None = None
        note = ""
        stale = False
        current = (current_contracts or {}).get(contract_id)
        baselines = change.metadata.get("baseVersions")
        digest = baselines.get(ref) if isinstance(baselines, dict) else None
        try:
            if mode == "preview":
                before = current
                if items[0].operation == "ADDED":
                    before = None
                    stale = current is not None
                elif digest:
                    # 标题用于区分正文相同、但已重命名的历史版本。
                    matches_current = matches_baseline(current, digest, items[0].title)
                    stale = current_contracts is not None and not matches_current
                    if not matches_current:
                        before = find_baseline(
                            self.history.read(reference),
                            contract_id,
                            digest,
                            items[0].title,
                        )
                    if before is None:
                        note = self.current_contract_notice(
                            "找不到与基线 hash 匹配的历史正文", ref, current
                        )
                    elif stale:
                        note = self.current_contract_notice(
                            "正文基线已变化",
                            ref,
                            current,
                            "以下显示基于原始基线的差异。",
                        )
                else:
                    note = notice(
                        f"尚未捕获正文基线：{ref}。有当前正文时按当前正文预览。"
                    )

                # 逐条使用各自的历史基线，避免当前 Spec 中的其他 Contract 干扰草稿 diff。
                if before is not None or items[0].operation == "ADDED":
                    result = apply(
                        SpecDocument([before] if before else []), DeltaDocument(items)
                    )
                    after = next(iter(result.contracts), None)
                    diff = line_diff(contract_lines(before), contract_lines(after))
            elif mode == "history" and history_id:
                records = self.history.read(reference)
                for index, record in enumerate(records):
                    # 自动回填可能共用本次回执，但它是变更前状态，不是同步结果。
                    if (
                        record["source"] == "sync"
                        and record["changeId"] == change.id
                        and record["historyId"] == history_id
                    ):
                        after = history_contract(contract_id, record)
                        stale = current_contracts is not None and after != current
                        before = (
                            history_contract(contract_id, records[index - 1])
                            if index
                            else None
                        )
                        if record["action"] == "add":
                            diff = line_diff([], contract_lines(after))
                        else:
                            # 旧历史可能缺一条紧邻快照，只在本次同步前的记录中按 hash 查找。
                            if digest and not matches_baseline(
                                before, digest, items[0].title
                            ):
                                before = find_baseline(
                                    records[:index], contract_id, digest, items[0].title
                                )
                            if before is not None:
                                diff = line_diff(
                                    contract_lines(before), contract_lines(after)
                                )
                        break
        except READ_ERRORS as error:
            note = notice(error)

        # 没有可信的前后快照时，宁可展示声明，也不用当前正式正文猜测历史。
        if diff is None:
            if mode == "history":
                note += notice(
                    f"没有可还原的当次同步快照：{ref}。下方仅展示 delta 声明。"
                )
            declared = "".join(
                (f"<p>新标题：{escape(item.new_title)}</p>" if item.new_title else "")
                + self.markdown.render(item.body)
                for item in items
            )
        else:
            declared = "".join(
                self.markdown.render(item.body)
                for item in items
                if item.operation == "REMOVED"
            )
        marker = '<span class="pill stale">已落后当前 Spec</span>' if stale else ""
        return (
            f'<details class="operation" data-review-details="{escape(ref)}">'
            f"<summary>{badges} <strong>{escape(items[0].title)}</strong> "
            f"<code>{escape(contract_id)}</code>{marker}</summary>{note}{diff or ''}{declared}</details>"
        )

    def current_contract_notice(
        self, message: str, reference: str, contract: Contract | None, suffix: str = ""
    ) -> str:
        """提示基线问题，并在当前 Contract 存在时提供正文弹窗。"""

        if contract is None:
            return notice(f"{message}：{reference}。{suffix}")

        dialog_id = escape(f"current-{reference}")
        return (
            f'<p class="notice">{escape(message)}：'
            f'<button type="button" class="contract-link" aria-haspopup="dialog" '
            f'aria-controls="{dialog_id}" data-current-contract>{escape(reference)}</button>'
            f"。{escape(suffix)}</p>"
            f'<dialog class="contract-dialog" id="{dialog_id}" aria-labelledby="{dialog_id}-title">'
            '<div class="contract-dialog-header">'
            f'<h3 id="{dialog_id}-title">当前正式 Contract</h3>'
            '<button type="button" class="contract-close" data-close-contract autofocus>关闭</button>'
            "</div>"
            f"<code>{escape(reference)}</code><h4>{escape(contract.title)}</h4>"
            f"{self.markdown.render(contract.body)}</dialog>"
        )


def search_pattern(
    query: str,
    use_regex: bool = False,
    match_case: bool = False,
    whole_word: bool = False,
) -> tuple[re.Pattern[str] | None, str]:
    """把查找词编译成正则，并按开关处理大小写和全字匹配。"""

    query = query.strip()
    if not query:
        return None, ""
    source = query if use_regex else re.escape(query)
    if whole_word:
        # 用 Unicode 单词字符边界包住整个表达式，正则模式下针对整体生效。
        source = rf"(?<!\w)(?:{source})(?!\w)"
    try:
        flags = 0 if match_case else re.IGNORECASE
        pattern = re.compile(source, flags)
    except re.error as error:
        return None, f"正则表达式无效：{error}"
    # 能匹配空串的正则会让每个位置都命中，拒绝这种没有意义的输入。
    if pattern.search("") is not None:
        return None, "正则表达式不能匹配空字符串"
    return pattern, ""


def find_match(pattern: re.Pattern[str], text: str) -> re.Match[str] | None:
    """返回第一个非空命中，忽略零宽断言产生的空标记。"""

    for match in pattern.finditer(text):
        if match.end() > match.start():
            return match
    return None


def matches_contract(pattern: re.Pattern[str], contract: Contract) -> bool:
    """Contract 的 ID、标题或正文任一命中即可纳入搜索结果。"""

    return (
        find_match(pattern, contract.id) is not None
        or find_match(pattern, contract.title) is not None
        or find_match(pattern, contract.body) is not None
    )


def highlighted(text: str, pattern: re.Pattern[str] | None = None) -> str:
    """转义文本并用 mark 标出命中，避免搜索词被当作 HTML。"""

    if pattern is None:
        return escape(text)
    parts: list[str] = []
    last = 0
    for match in pattern.finditer(text):
        # 纯断言可能没有可高亮的字符。
        if match.end() == match.start():
            continue
        parts.append(escape(text[last : match.start()]))
        parts.append(f"<mark>{escape(match.group())}</mark>")
        last = match.end()
    parts.append(escape(text[last:]))
    return "".join(parts)


class HtmlHighlighter(HTMLParser):
    """在渲染后的 HTML 文本节点中插入 mark，标签和属性保持原样。"""

    def __init__(self, pattern: re.Pattern[str]):
        """保存搜索正则并准备输出片段。"""

        super().__init__(convert_charrefs=True)
        self.pattern = pattern
        self.parts: list[str] = []
        # 图表源码默认折叠，不属于可见正文，也不参与命中计数。
        self.source_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """原样保留开始标签；进入图表源码时暂停高亮。"""

        classes = dict(attrs).get("class") or ""
        if tag == "details" and "diagram-source" in classes.split():
            self.source_depth += 1
        self.parts.append(self.get_starttag_text() or f"<{tag}>")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """原样保留自闭合标签。"""

        self.parts.append(self.get_starttag_text() or f"<{tag}/>")

    def handle_endtag(self, tag: str) -> None:
        """结束标签不需要改写，离开图表源码后恢复高亮。"""

        if tag == "details" and self.source_depth:
            self.source_depth -= 1
        self.parts.append(f"</{tag}>")

    def handle_comment(self, data: str) -> None:
        """保留注释内容，避免重新序列化时丢失。"""

        self.parts.append(f"<!--{data}-->")

    def handle_data(self, data: str) -> None:
        """文本节点先解码再高亮，图表源码只转义不标记。"""

        if self.source_depth:
            self.parts.append(escape(data))
        else:
            self.parts.append(highlighted(data, self.pattern))


def highlight_html(source: str, pattern: re.Pattern[str]) -> str:
    """遍历渲染后的 HTML，只在可见文本里标记命中。"""

    parser = HtmlHighlighter(pattern)
    parser.feed(source)
    parser.close()
    return "".join(parser.parts)


def search_href(reference: str, state: SearchState) -> str:
    """生成保留查找条件的 Spec 链接，方便连续查看命中项。"""

    params = {"spec": reference}
    if state.query:
        params["q"] = state.query
    if state.use_regex:
        params["re"] = "1"
    if state.match_case:
        params["case"] = "1"
    if state.whole_word:
        params["word"] = "1"
    if state.spec_type:
        params["type"] = state.spec_type
    return "/?" + urlencode(params)


def priority_filter(cutoff: str, change_id: str) -> str:
    """用可分享的站内链接渲染筛选菜单，并标出当前选项。"""

    options = []
    for priority in ("", *CHANGE_PRIORITIES):
        params = {"change": change_id}
        if priority:
            params["priority"] = priority
            badge = f'<span class="priority-badge {priority.lower()}">{priority}</span>'
            label = f"{badge}<span>及以上</span>"
        else:
            label = '<span class="priority-all">全部优先级</span>'
        current = ' aria-current="true"' if priority == cutoff else ""
        url = escape(urlencode(params))
        options.append(
            f'<li><a href="/?{url}"{current}>{label}'
            '<span class="priority-check" aria-hidden="true"></span></a></li>'
        )

    value = f"{cutoff} 及以上" if cutoff else "全部"
    return (
        '<details class="priority-filter" data-priority-filter>'
        '<summary><span class="priority-filter-icon" aria-hidden="true"></span>'
        f'<span>优先级</span><span class="priority-value">{value}</span>'
        '<span class="priority-chevron" aria-hidden="true"></span></summary>'
        f'<ul class="priority-options" aria-label="按优先级筛选">{"".join(options)}</ul></details>'
    )


def link(
    tab: str,
    key: str,
    label: str,
    selected: bool = False,
    cutoff: str = "",
) -> str:
    """生成站内链接，保留优先级筛选条件。"""

    current = ' aria-current="page"' if selected else ""
    params = {tab: key}
    if cutoff:
        params["priority"] = cutoff
    url = escape(urlencode(params))
    return f'<a href="/?{url}"{current}>{escape(label)}</a>'


def change_item(change: Change, selected: bool, cutoff: str) -> str:
    """渲染带类型标签的 change 条目，徽章按钮独立调整优先级。

    徽章从链接内部拆出来，既能用 Tab 聚焦，也避免交互元素嵌套在 `<a>` 里。
    已归档的 change 只显示不可点击的标记，保持“归档即冻结”的现有语义。
    """

    current = ' aria-current="page"' if selected else ""
    params = {"change": change.id}
    if cutoff:
        params["priority"] = cutoff
    url = escape(urlencode(params))
    priority = change.priority
    if change.status == "archived":
        badge = (
            f'<span class="priority-badge {priority.lower()}" '
            f'aria-label="已归档，优先级 {priority}">{priority}</span>'
        )
    else:
        badge = (
            f'<button class="priority-badge {priority.lower()}" type="button" '
            f'data-change-priority="{escape(change.id)}" data-priority="{priority}" '
            'aria-haspopup="menu" aria-expanded="false" '
            f'aria-label="{escape(change.id)} 的优先级 {priority}，可调整">{priority}</button>'
        )
    return (
        f'<li class="change-item" data-change-item="{escape(change.id)}" '
        f'data-change-status="{escape(change.status)}">{badge}'
        f'<a class="change-link" href="/?{url}"{current}>{escape(change.id)}'
        f' <span class="change-kind">{escape(change.kind)}</span></a></li>'
    )


def priority_actions() -> str:
    """渲染单例优先级菜单和写入失败弹窗，供左栏条目共用。"""

    options = "".join(
        f'<button type="button" role="menuitemradio" aria-checked="false" '
        f'data-priority-option="{priority}" aria-label="设为 {priority}">'
        f'<span class="priority-badge {priority.lower()}">{priority}</span></button>'
        for priority in CHANGE_PRIORITIES
    )
    return (
        '<div class="priority-menu" role="menu" aria-label="调整优先级" '
        "data-priority-menu hidden>"
        '<p class="priority-menu-title">调整优先级</p>'
        f"{options}</div>"
        '<dialog class="action-dialog" data-action-error '
        'aria-labelledby="action-error-title">'
        '<h3 id="action-error-title">无法调整优先级</h3>'
        "<p data-action-error-message></p>"
        '<form method="dialog"><button class="action-close">关闭</button></form>'
        "</dialog>"
    )


def notice(value: object) -> str:
    """以纯文本显示诊断，保留出错值和文件位置。"""

    return f'<p class="notice">{escape(str(value))}</p>'


def contract_lines(contract: Contract | None) -> list[str]:
    """保留标题与正文行；不存在的 Contract 对应空文件。"""

    return [f"## {contract.title}", "", *contract.body.split("\n")] if contract else []


def history_contract(contract_id: str, record: HistoryRecord) -> Contract | None:
    """读取历史快照，删除事件没有现存 Contract。"""

    if record["action"] == "remove":
        return None
    return Contract(contract_id, record["title"], record["content"])


def matches_baseline(contract: Contract | None, digest: object, title: str) -> bool:
    """按正文 hash 精确匹配，并用 delta 旧标题区分重命名。"""

    return (
        contract is not None
        and ContractIdentity.body_hash(contract.body) == digest
        and ContractIdentity.normalize_title(contract.title)
        == ContractIdentity.normalize_title(title)
    )


def find_baseline(
    records: list[HistoryRecord], contract_id: str, digest: object, title: str
) -> Contract | None:
    """从历史中取最近一份与正文 hash 和旧标题一致的快照。"""

    for record in reversed(records):
        snapshot = history_contract(contract_id, record)
        if matches_baseline(snapshot, digest, title):
            return snapshot
    return None


def line_diff(before: Iterable[str], after: Iterable[str]) -> str:
    """以带正负号的逐行差异标记新增、删除与上下文。"""

    lines = list(unified_diff(list(before), list(after), lineterm=""))[2:]
    if not lines:
        return '<p class="notice">标题与正文无差异。</p>'
    colors = {"+": "insert", "-": "delete", "@": "hunk"}
    content = "\n".join(
        f'<span class="{colors.get(line[0], "context")}">{escape(line)}</span>'
        for line in lines
    )
    return f'<pre class="diff" aria-label="逐行差异"><code>{content}</code></pre>'


def project_revision(paths: RepoPaths) -> str:
    """为 Review 读取的 Markdown、元数据和历史文件生成变更标记。"""

    digest = sha256()
    manifest = paths.changes / "archived" / "manifest.json"
    for path in sorted(paths.spec.rglob("*")):
        if path.suffix not in {".md", ".yaml", ".jsonl"} and path != manifest:
            continue
        try:
            info = path.stat()
        except FileNotFoundError:
            # 编辑器可能在扫描与读取属性之间原子替换或移动文件。
            continue
        digest.update(
            f"{path.relative_to(paths.spec)}\0{info.st_mtime_ns}\0{info.st_size}\n".encode()
        )
    return digest.hexdigest()


@cache
def review_assets() -> dict[str, tuple[str, str]]:
    """显式列出可访问的打包资源，不从请求路径读取项目文件。"""

    assets = files("specify").joinpath("assets")
    return {
        route: (assets.joinpath(route[1:]).read_text(encoding="utf-8"), media_type)
        for route, media_type in {
            "/review.css": "text/css",
            "/review.js": "text/javascript",
            "/spec-graph.js": "text/javascript",
            # Pele 以 MIT 许可证内置，避免本地 Review 依赖外部 CDN。
            "/pele.js": "text/javascript",
        }.items()
    }


class ReviewRequestError(Exception):
    """携带 HTTP 状态码的请求错误，用于把被拒绝的写入转成页面可读提示。"""

    def __init__(self, status: HTTPStatus, message: str):
        """保存状态码和已经面向用户的错误文本。"""

        super().__init__(message)
        self.status = status
        self.message = message


class ReviewHandler(BaseHTTPRequestHandler):
    """提供渲染好的 Review、打包资源和唯一的优先级写接口。"""

    server: ReviewServer

    def do_GET(self) -> None:
        """拒绝非本地 Host，避免外部站点通过 DNS 重绑定读取项目。"""

        if not self.host_is_local():
            return
        route, _, query = self.path.partition("?")
        if route == PRIORITY_ROUTE:
            # 写地址只接受 POST，避免误用查询参数触发写入。
            self.respond(
                HTTPStatus.METHOD_NOT_ALLOWED,
                "该地址只接受 POST。",
                "text/plain",
                {"Allow": "POST"},
            )
            return
        if route == "/":
            try:
                revision = project_revision(self.server.paths)
                status, body = ReviewPage(self.server.paths).render(
                    parse_qs(query, keep_blank_values=True), revision
                )
            except READ_ERRORS as error:
                self.respond(HTTPStatus.INTERNAL_SERVER_ERROR, str(error), "text/plain")
                return
            self.respond(status, body, "text/html")
        elif route == "/revision":
            self.respond(
                HTTPStatus.OK, project_revision(self.server.paths), "text/plain"
            )
        elif route in review_assets():
            self.respond(HTTPStatus.OK, *review_assets()[route])
        else:
            self.respond(HTTPStatus.NOT_FOUND, "找不到该地址。", "text/plain")

    def do_POST(self) -> None:
        """只接受本机 JSON 请求，把服务端拒绝原因原样交给页面弹窗。"""

        if not self.host_is_local():
            return
        if self.path.partition("?")[0] != PRIORITY_ROUTE:
            self.respond_json(HTTPStatus.NOT_FOUND, "未知的写入地址。")
            return
        try:
            # 先做请求形态校验，再交给共用的优先级写入服务。
            change_id, priority = self.read_priority_request()
            set_change_priority(self.server.paths, change_id, priority)
        except ReviewRequestError as error:
            self.respond_json(error.status, error.message)
            return
        except ChangeNotFound as error:
            self.respond_json(HTTPStatus.NOT_FOUND, str(error))
            return
        except ArchivedChange as error:
            self.respond_json(HTTPStatus.CONFLICT, str(error))
            return
        except SpecifyError as error:
            # 元数据损坏等可预期问题保留原文，便于用户直接定位坏草稿。
            self.respond_json(HTTPStatus.BAD_REQUEST, str(error))
            return
        except OSError as error:
            # 文件权限或磁盘错误：只回显原因，不把绝对路径带到页面。
            self.respond_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                f"写入失败：{error.strerror or '未知原因'}",
            )
            return
        self.respond_empty(HTTPStatus.NO_CONTENT)

    def read_priority_request(self) -> tuple[str, str]:
        """读取并校验 JSON 请求体，拒绝表单编码、空负载和超大负载。"""

        media_type = (
            self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        )
        if media_type != "application/json":
            raise ReviewRequestError(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "写请求必须使用 application/json。"
            )
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError as error:
            raise ReviewRequestError(
                HTTPStatus.LENGTH_REQUIRED, "缺少有效的 Content-Length。"
            ) from error
        if length <= 0 or length > MAX_REQUEST_BYTES:
            raise ReviewRequestError(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "请求体为空或过大。"
            )
        try:
            payload = loads(self.rfile.read(length))
        except (UnicodeDecodeError, ValueError) as error:
            raise ReviewRequestError(
                HTTPStatus.BAD_REQUEST, "请求体不是有效 JSON。"
            ) from error
        if not isinstance(payload, dict):
            raise ReviewRequestError(HTTPStatus.BAD_REQUEST, "请求体必须是 JSON 对象。")
        change_id = payload.get("change")
        priority = payload.get("priority")
        if not isinstance(change_id, str) or not validate_id(change_id):
            raise ReviewRequestError(
                HTTPStatus.BAD_REQUEST, "change 必须是合法的 kebab-case ID。"
            )
        if not isinstance(priority, str) or priority not in CHANGE_PRIORITIES:
            raise ReviewRequestError(
                HTTPStatus.BAD_REQUEST,
                f"priority 必须是 {', '.join(CHANGE_PRIORITIES)} 之一。",
            )
        return change_id, priority

    def host_is_local(self) -> bool:
        """只接受本机 Host，拒绝 DNS 重绑定和跨站请求。"""

        if self.headers.get_all("Host") == [f"127.0.0.1:{self.server.server_port}"]:
            return True
        self.respond(HTTPStatus.FORBIDDEN, "拒绝非本地请求。", "text/plain")
        return False

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        """定时探测不占据终端日志，正常页面请求照常记录。"""

        if self.path != "/revision" or code != HTTPStatus.OK:
            super().log_request(code, size)

    def respond(
        self,
        status: HTTPStatus,
        body: str,
        media_type: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        """只允许同源静态资源，禁止内联脚本、跨站嵌入和缓存。"""

        encoded = body.encode("utf-8")
        self.start_response(status, {"Content-Type": f"{media_type}; charset=utf-8"})
        self.send_header("Content-Length", str(len(encoded)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(encoded)

    def respond_json(self, status: HTTPStatus, message: str) -> None:
        """用稳定的 JSON 结构回传拒绝原因，页面只读 `error` 字段。"""

        self.respond(
            status, dumps({"error": message}, ensure_ascii=False), "application/json"
        )

    def respond_empty(self, status: HTTPStatus) -> None:
        """成功写入没有正文，204 不携带 Content-Length。"""

        self.start_response(status, None)
        self.end_headers()

    def start_response(
        self, status: HTTPStatus, content_type: dict[str, str] | None
    ) -> None:
        """发送所有响应共用的安全头，避免各分支漏配。"""

        self.send_response(status)
        for name, value in (content_type or {}).items():
            self.send_header(name, value)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        # Pele 的 SVG 使用内联 style 属性描述布局；脚本仍只允许本站资源。
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
        )


class ReviewServer(ThreadingHTTPServer):
    """携带项目路径的本地服务，让请求处理器不依赖闭包也能测试。"""

    def __init__(self, paths: RepoPaths, address: tuple[str, int] = ("127.0.0.1", 0)):
        """在绑定端口前保存项目路径，随后用默认处理器接管请求。"""

        self.paths = paths
        super().__init__(address, ReviewHandler)


def serve_review(paths: RepoPaths, announce: Callable[[str], None]) -> None:
    """只监听本机临时端口，打开默认浏览器；Ctrl+C 结束服务。"""

    with ReviewServer(paths) as server:
        url = f"http://127.0.0.1:{server.server_port}/"
        announce(url)
        Thread(target=webbrowser.open, args=(url,), daemon=True).start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass

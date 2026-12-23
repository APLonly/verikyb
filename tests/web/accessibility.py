"""An accessibility checker for the UI's HTML: what can be checked without a browser, for keyboard
and screen-reader users (WCAG 2.2, level A and AA, where markup alone decides it).

`page_problems` checks a whole page; `fragment_problems` checks what HTMX swaps into one. Each
returns the problems it found as sentences, empty when there are none:

- landmarks: one banner, one main (`#main`), one contentinfo; every `nav` named, and no two alike;
- a skip link to `#main`, the first thing the keyboard reaches;
- `lang`, a title, one `h1`, headings that never skip a level going down;
- a name for every control, link, button, image, table, fieldset, group and region;
- ids that are unique, and every reference (`for`, `aria-labelledby`, `aria-describedby`,
  `aria-controls`, `#fragment` links) pointing at one that exists;
- nothing clickable that the keyboard cannot reach: no `onclick`, and no HTMX request triggered
  by a click on an element that is not a link, a button or a form control; no positive tabindex;
  `autofocus` only where focus can go;
- streamed content (`sse-swap`) inside a live region, so what arrives is announced;
- a chart (`canvas`) or a drawn graph that describes itself and points at a table of the same data;
- a table in a scroll box of its own, so the page itself never scrolls sideways (WCAG 1.4.10), with
  a share of the width fixed for its columns, so it looks the same whatever is written in it.
"""

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

VOID = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"})
# Closed by the start of another of these, as the HTML parser closes them (a missing </p> or </li>).
IMPLIED_END = {"p": {"p", "div", "ul", "ol", "table", "section", "form", "h1", "h2", "h3", "h4", "h5", "h6"}, "li": {"li"}, "option": {"option"}, "tr": {"tr"}, "td": {"td", "th", "tr"}, "th": {"td", "th", "tr"}}
CONTROLS = frozenset({"input", "select", "textarea"})
UNNAMED_INPUTS = frozenset({"hidden", "submit", "reset", "button", "image"})  # hidden, or named by their value
FOCUSABLE = frozenset({"a", "button", "input", "select", "textarea", "summary"})
LIVE_ROLES = frozenset({"log", "status", "alert"})
REFERENCES = ("aria-labelledby", "aria-describedby", "aria-controls")


@dataclass
class Node:
    tag: str
    attrs: dict[str, str]
    parent: Node | None = None
    children: list[Node | str] = field(default_factory=list)

    def get(self, name: str) -> str | None:
        return self.attrs.get(name)

    def ancestors(self) -> list[Node]:
        found, node = [], self.parent
        while node is not None:
            found.append(node)
            node = node.parent
        return found

    def walk(self) -> list[Node]:
        """This node and everything inside it, in document order."""
        found = [self]
        for child in self.children:
            if isinstance(child, Node):
                found += child.walk()
        return found

    def text(self) -> str:
        """The text inside, as a screen reader would read it: images by their alt text, nothing hidden."""
        parts = []
        for child in self.children:
            if isinstance(child, str):
                parts.append(child)
            elif child.get("aria-hidden") != "true" and "hidden" not in child.attrs:
                parts.append(child.get("alt") or "" if child.tag == "img" else child.text())
        return " ".join(" ".join(parts).split())

    def describe(self) -> str:
        shown = {k: v for k, v in self.attrs.items() if k in ("id", "name", "type", "href", "class", "role") and v}
        return f"<{self.tag}{''.join(f' {k}="{v[:40]}"' for k, v in shown.items())}>"


class _Builder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node("#document", {})
        self.current = self.root
        self.raw_text = 0  # inside <script> or <style>, whose text is not content

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        closes = {t for t, starts in IMPLIED_END.items() if tag in starts}
        while self.current.tag in closes:
            self.current = self.current.parent or self.root
        node = Node(tag, {k: v or "" for k, v in attrs}, self.current)
        self.current.children.append(node)
        if tag not in VOID:
            self.current = node
        if tag in ("script", "style"):
            self.raw_text += 1

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self.raw_text = max(0, self.raw_text - 1)
        node: Node | None = self.current
        while node is not None and node.tag != tag:
            node = node.parent
        if node is not None:  # an end tag with no start is ignored, as browsers do
            self.current = node.parent or self.root

    def handle_data(self, data: str) -> None:
        if not self.raw_text and data.strip():
            self.current.children.append(data)


def parse(html: str) -> Node:
    builder = _Builder()
    builder.feed(html)
    builder.close()
    return builder.root


def page_problems(html: str) -> list[str]:
    """Everything `fragment_problems` checks, and what a whole page must also have."""
    root = parse(html)
    nodes = root.walk()
    problems = _common(nodes)
    by_tag = _by_tag(nodes)

    html_tag = by_tag.get("html", [])
    if not html_tag or not html_tag[0].get("lang"):
        problems.append("the page has no lang attribute")
    titles = by_tag.get("title", [])
    if not titles or not titles[0].text():
        problems.append("the page has no title")

    mains = by_tag.get("main", [])
    if len(mains) != 1 or mains[0].get("id") != "main":
        problems.append(f'the page needs exactly one <main id="main">, not {len(mains)}')
    for landmark in ("header", "footer"):
        top = [n for n in by_tag.get(landmark, []) if not any(a.tag in ("main", "section", "article", "aside", "nav") for a in n.ancestors())]
        if len(top) != 1:
            problems.append(f"the page needs exactly one top-level <{landmark}>, not {len(top)}")

    navs = [n.get("aria-label") or n.get("aria-labelledby") or "" for n in by_tag.get("nav", [])]
    problems += ["a <nav> has no name" for name in navs if not name]
    problems += [f"two <nav> elements are both named {name!r}" for name in {n for n in navs if n and navs.count(n) > 1}]

    focusable = [n for n in nodes if _focusable(n)]
    if not focusable or focusable[0].tag != "a" or focusable[0].get("href") != "#main":
        problems.append(f"the first thing the keyboard reaches is not a skip link to #main: {focusable[0].describe() if focusable else 'nothing'}")

    h1s = by_tag.get("h1", [])
    if len(h1s) != 1:
        problems.append(f"the page needs exactly one <h1>, not {len(h1s)}")
    level = 0
    for node in nodes:
        if re.fullmatch(r"h[1-6]", node.tag):
            new = int(node.tag[1])
            if new > level + 1:
                problems.append(f"heading level skipped: <{node.tag}> {node.text()!r} after <h{level}>" if level else f"the first heading is <{node.tag}> {node.text()!r}, not <h1>")
            level = new
    return problems


def fragment_problems(html: str, *, into_live_region: bool = False) -> list[str]:
    """What HTMX swaps into a page: names, references, keyboard use and live regions. With
    `into_live_region`, the fragment is swapped into one, as a chat message is into the log."""
    root = parse(html)
    root.attrs["aria-live"] = "polite" if into_live_region else ""
    return _common(root.walk())


def _common(nodes: list[Node]) -> list[str]:
    problems: list[str] = []
    ids: dict[str, int] = {}
    for node in nodes:
        if node_id := node.get("id"):
            ids[node_id] = ids.get(node_id, 0) + 1
    problems += [f"id {node_id!r} is used {count} times" for node_id, count in ids.items() if count > 1]
    labelled = {n.get("for") for n in nodes if n.tag == "label" and n.get("for")}

    for node in nodes:
        for attribute in REFERENCES:
            for ref in (node.get(attribute) or "").split():
                if ref not in ids:
                    problems.append(f"{node.describe()} has {attribute}={ref!r}, which is no id on the page")
        if node.tag == "label" and node.get("for") and node.get("for") not in ids:
            problems.append(f"<label for={node.get('for')!r}> labels no element")
        href = node.get("href") or ""
        if node.tag == "a" and href.startswith("#") and len(href) > 1 and href[1:] not in ids:
            problems.append(f"{node.describe()} links to #{href[1:]}, which is no id on the page")

        name = _name(node, nodes, labelled)
        if node.tag in CONTROLS and (node.get("type") or "text") not in UNNAMED_INPUTS and not name:
            problems.append(f"{node.describe()} has no label")
        if (node.tag == "button" or (node.tag == "a" and node.get("href") is not None)) and not name:
            problems.append(f"{node.describe()} has no name a screen reader can say")
        if node.tag == "img" and node.get("alt") is None:
            problems.append(f"{node.describe()} has no alt text")
        if node.tag == "table" and not (_children(node, "caption") or node.get("aria-label") or node.get("aria-labelledby")):
            problems.append(f"{node.describe()} has no caption")
        if node.tag == "table" and not [n for n in node.walk() if n.tag == "th"]:
            problems.append(f"{node.describe()} has no header cells")
        if node.tag == "table" and (problem := _layout_problem(node)):
            problems.append(f"{node.describe()} {problem}")
        if node.tag == "fieldset" and not _children(node, "legend"):
            problems.append(f"{node.describe()} has no legend")
        if node.get("role") in ("group", "region", "img", "dialog") and not (node.get("aria-label") or node.get("aria-labelledby")):
            problems.append(f"{node.describe()} has no name")
        if node.tag in ("nav", "section", "aside", "form") and node.get("aria-label") == "":
            problems.append(f"{node.describe()} has an empty aria-label")
        if node.tag == "summary" and not node.text():
            problems.append("a <summary> has no text")

        tabindex = node.get("tabindex")
        if tabindex is not None and tabindex.lstrip("-").isdigit() and int(tabindex) > 0:
            problems.append(f"{node.describe()} has tabindex {tabindex}: the keyboard order should follow the page")
        if "autofocus" in node.attrs and not (_focusable(node) or node.get("tabindex") is not None) and not _hidden(node):
            problems.append(f"{node.describe()} has autofocus but cannot take focus")
        if node.get("onclick") is not None and node.tag not in FOCUSABLE:
            problems.append(f"{node.describe()} reacts to clicks, which the keyboard cannot give it")
        if _clicked_by_htmx(node) and not _focusable(node):
            problems.append(f"{node.describe()} sends an HTMX request on a click, which the keyboard cannot give it")

        if node.get("sse-swap") and not any(_live(n) for n in [node, *node.ancestors()]):
            problems.append(f"{node.describe()} adds streamed content outside a live region, so it is not announced")
        if node.tag == "canvas" or "data-hierarchy" in node.attrs:
            if node.get("role") != "img" or not node.get("aria-label"):
                problems.append(f'{node.describe()} draws a chart or graph without role="img" and an aria-label')
            tables = {n.get("id") for n in nodes if n.tag == "table"}
            if not tables & {*(node.get("aria-describedby") or "").split(), *re.findall(r"#([\w-]+)", node.get("aria-label") or "")} and "table below" not in (node.get("aria-label") or ""):
                problems.append(f"{node.describe()} points at no table of the same data")

    return problems


def _layout_problem(table: Node) -> str | None:
    box = table.parent
    if box is None or "table-responsive" not in (box.get("class") or "").split() or len(box.children) > 1:
        return "is not in a .table-responsive of its own"
    shares = [float(share) for col in table.walk() if col.tag == "col" for share in re.findall(r"width: ([\d.]+)%", col.get("style") or "")]
    columns = len([cell for cell in next(row for row in table.walk() if row.tag == "tr").children if isinstance(cell, Node)])
    if not shares or len(shares) > columns or sum(shares) > 100 or (len(shares) == columns and sum(shares) != 100):
        return f"divides its {columns} columns as {shares}, not as 100% of its width"
    return None


def _by_tag(nodes: list[Node]) -> dict[str, list[Node]]:
    found: dict[str, list[Node]] = {}
    for node in nodes:
        found.setdefault(node.tag, []).append(node)
    return found


def _children(node: Node, tag: str) -> list[Node]:
    return [c for c in node.children if isinstance(c, Node) and c.tag == tag]


def _hidden(node: Node) -> bool:
    return any("hidden" in n.attrs or n.get("aria-hidden") == "true" or n.tag in ("template", "noscript") for n in [node, *node.ancestors()])


def _focusable(node: Node) -> bool:
    if _hidden(node) or "disabled" in node.attrs:
        return False
    tabindex = node.get("tabindex")
    if tabindex is not None:
        return not tabindex.startswith("-")
    if node.tag == "a":
        return node.get("href") is not None
    if node.tag == "input":
        return node.get("type") != "hidden"
    if node.tag == "summary":
        return node.parent is not None and node.parent.tag == "details"
    return node.tag in FOCUSABLE


def _name(node: Node, nodes: list[Node], labelled: set[str | None]) -> str:
    """The accessible name, from the places the markup can give one, or blank."""
    if label := node.get("aria-label"):
        return label
    if refs := node.get("aria-labelledby"):
        by_id = {n.get("id"): n for n in nodes if n.get("id")}
        return " ".join(by_id[r].text() for r in refs.split() if r in by_id)
    if node.get("id") in labelled:
        return next(n.text() or "label" for n in nodes if n.tag == "label" and n.get("for") == node.get("id"))
    if any(a.tag == "label" for a in node.ancestors()):
        return next(a.text() for a in node.ancestors() if a.tag == "label")
    if node.tag == "input" and (node.get("type") or "") in UNNAMED_INPUTS:
        return node.get("value") or ""
    if node.tag in ("a", "button"):
        return node.text() or node.get("title") or ""
    return node.get("title") or ""


def _clicked_by_htmx(node: Node) -> bool:
    """Sends a request on a click: hx-get and the like with a click trigger, or with none, which
    means a click everywhere but on a form (submit) and a form control (change)."""
    if not any(node.get(f"hx-{verb}") is not None for verb in ("get", "post", "put", "patch", "delete")):
        return False
    trigger = node.get("hx-trigger")
    if trigger is None:
        return node.tag not in ("form", *CONTROLS)
    return bool(re.search(r"(^|[\s,])click\b", trigger))


def _live(node: Node) -> bool:
    return node.get("aria-live") in ("polite", "assertive") or node.get("role") in LIVE_ROLES

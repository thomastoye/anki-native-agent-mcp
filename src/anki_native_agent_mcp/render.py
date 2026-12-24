"""Shape note fields for MCP responses: select, strip HTML, fit a per-card budget.

Some decks keep whole scraped web pages (styles, audio, conjugation tables) in a
field; returned verbatim, a page of cards blows past the client's result limit.
"""

import hashlib
import html
import re
from collections import Counter
from dataclasses import dataclass

from selectolax.lexbor import LexborHTMLParser

from . import parse_guard
from .errors import UserError

# Not across "[": linear on many unclosed "[sound:".
_SOUND = re.compile(r"\[sound:[^\]\[]*\]")
# Elements that separate words visually; others (b, i, span, …) are dropped in place.
_BREAKING = ", ".join(
    [
        "br",
        "p",
        "div",
        "li",
        "ul",
        "ol",
        "tr",
        "td",
        "th",
        "table",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "hr",
        "section",
        "article",
        "dd",
        "dt",
        "dl",
    ]
)
_SPACE = re.compile(r"\s+")

# Half of the ~100k chars a client typically accepts per tool result, leaving
# room for JSON overhead and the sync status line.
DEFAULT_RESPONSE_CHARS = 50_000
MIN_RESPONSE_CHARS = 500


@dataclass(frozen=True)
class FieldView:
    fields: list[str] | None = None
    exclude_fields: list[str] | None = None
    strip_html: bool = True
    max_card_chars: int = 1000
    # Response shaping (not per-field, but travels with the view for one plumbing path).
    compact: bool = False
    max_response_chars: int = DEFAULT_RESPONSE_CHARS
    # Keep only the first / last N chars of each field (after strip_html).
    head: int | None = None
    tail: int | None = None


def _fragment(text: str, scripting: bool = False):
    """`text` parsed as Anki shows a card: as the innerHTML of a <div>. Lexbor
    hands back the first top-level node; traverse() from it covers them all."""
    return LexborHTMLParser(text, is_fragment=True, scripting=scripting).root


def strip_html(text: str) -> str:
    """The text a person would read, parsed as a browser would (Lexbor): a
    field can hold a whole scraped page, or hostile markup."""
    # Not remembered: only script results must be stable, and plain text is big.
    out = parse_guard.run(strip_html_parsed, text, remember=False)
    if out is None:
        return _crude_strip(text)
    return out


_TAG_OPEN = re.compile(r"<[A-Za-z/!?]")
_RAWTEXT = re.compile(r"<(style|script)(?![\w-])", re.IGNORECASE)
_RAWTEXT_END = {
    "style": re.compile(r"</style", re.IGNORECASE),
    "script": re.compile(r"</script", re.IGNORECASE),
}
_IMG = re.compile(r"<img(?![\w-])", re.IGNORECASE)


def _crude_strip(text: str) -> str:
    """For text too slow to parse: linear (every search moves forward), and
    close enough to read. As in a browser, `<` starts a tag only before a
    letter, `/`, `!` or `?`, and an unclosed comment, style or tag runs to
    the end."""
    parts, i = [], 0
    while True:
        m = _TAG_OPEN.search(text, i)
        if m is None:
            parts.append(text[i:])
            break
        j = m.start()
        parts.append(text[i:j])
        if text.startswith("<!--", j) and not text.startswith("<!-->", j):
            k = text.find("-->", j + 4)
            if k < 0:
                break
            parts.append(" ")
            i = k + 3
            continue
        raw = _RAWTEXT.match(text, j)
        if raw:
            end = _RAWTEXT_END[raw.group(1).lower()].search(text, raw.end())
            if end is None:
                break
            j = end.start()
        k = text.find(">", j)
        if k < 0:
            break
        parts.append(" [img] " if _IMG.match(text, j) else " ")
        i = k + 1
    flat = html.unescape(_SOUND.sub(" [sound] ", "".join(parts)))
    return _SPACE.sub(" ", flat).strip()


def strip_html_parsed(text: str) -> str:
    tree = LexborHTMLParser(text, is_fragment=True)
    for node in tree.css("style, script"):
        node.decompose()
    # Keep a trace of media, so a field holding only an image or a sound does
    # not look empty (an agent "filling it in" would overwrite the reference).
    for node in tree.css("img"):
        node.replace_with(" [img] ")
    for node in tree.css(_BREAKING):
        node.insert_before(" ")
        node.insert_after(" ")
    flat = _SOUND.sub(" [sound] ", tree.text(deep=True))
    return _SPACE.sub(" ", flat).strip()


_TEMPLATE_TAG = re.compile(r"\{\{[^}]*\}\}")

# Card JavaScript runs on every device the person reviews on (desktop,
# mobile). Script is looked for in the document a browser would build: Lexbor
# parses HTML as the HTML5 spec says (quoted attribute values, entities,
# <noscript> with scripting on, <svg>/<math> content, bogus comments), so
# text like "one = 1" or "&lt;script&gt;" is not flagged. Elements that load
# or run a document or change how URLs and the page are handled count as
# script whatever their attributes.
_BLOCKED_TAGS = {
    "script", "iframe", "frame", "frameset", "object", "embed", "applet", "portal",
    "base", "meta", "foreignobject", "set", "animate", "animatemotion",
    "animatetransform", "handler", "listener",
}  # fmt: skip
# Browsers ignore ASCII whitespace and control characters inside a URL scheme.
_URL_NOISE = re.compile(r"[\x00-\x20]+")
_URL_ATTRS = {
    "href", "xlink:href", "src", "action", "formaction", "data", "background", "poster",
    "codebase", "cite", "lowsrc", "dynsrc", "ping", "manifest", "icon", "srcset",
    "values", "to", "from", "by",
}  # fmt: skip
_BAD_URL = re.compile(r"(javascript|vbscript|livescript):|data:(?!image/(png|jpe?g|gif|webp)[;,])")
_BAD_CSS = re.compile(r"url\(['\"]?(javascript|vbscript):|expression\(|-moz-binding|behavior:")
# MathJax links (\href, or one hidden behind a macro) to a script URL.
# A macro can assemble "javascript:" from parts: any mention counts.
_MATHJAX_URL = re.compile(r"javascript|vbscript|livescript|data:")
_MATHJAX_HREF = re.compile(r"\\href\b")
_MATHJAX_CMD = re.compile(r"\\(href|def|let|newcommand|renewcommand|gdef|edef)\b")
# SVG/XML media files are parsed as XML, where <style>, <title>, … have child
# elements: a second scan with those elements disarmed sees their content as
# markup. An <?xml-stylesheet?> can load an XSLT, a DTD entity expand to markup.
_RAW_OPEN = re.compile(
    r"<(?=(style|title|textarea|xmp|noembed|noframes|noscript|plaintext|iframe)\b)"
    r"|<!\[CDATA\[",
    re.IGNORECASE,
)
# (DTD: entities expand to markup, ATTLIST defaults add on…= attributes.)
_XML_ONLY = re.compile(r"<\?xml-stylesheet|<!ENTITY|<!ATTLIST|<!DOCTYPE[^>\[<]*\[", re.IGNORECASE)
_NO_TEXT = {"script", "style"}
_PAGE_TAG = re.compile(r"<(body|html|frameset)\b", re.IGNORECASE)
_TEMPLATE_EL = re.compile(r"<(/?)template\b", re.IGNORECASE)


def _squeeze(value: str) -> str:
    return _URL_NOISE.sub("", value).lower()


def _local(name: str) -> str:
    # XML namespace prefixes (svg:script, ev:onclick) do not hide anything.
    name = name.lower()
    return name if name == "xlink:href" else name.rsplit(":", 1)[-1]


def _scan(text: str, found: Counter, whole_page: bool = False) -> None:
    # A tag left open at the end is still a tag to a browser (the rest of the
    # card follows it).
    if whole_page:
        first = LexborHTMLParser(text + ">", scripting=True).root
    else:
        first = _fragment(text + ">", scripting=True)
    if first is None:
        return
    words: list[str] = []
    for node in first.traverse(include_text=True):
        if node.tag == "-text":
            if node.parent is None or _local(node.parent.tag or "") not in _NO_TEXT:
                words.append(node.text_content or "")
            continue
        if node.tag is None or node.tag.startswith("-") or node.tag.startswith("_"):
            continue
        tag = _local(node.tag)
        attrs = [(_local(k), v or "") for k, v in node.attributes.items()]
        for k, v in attrs:
            sq = _squeeze(v)
            if k.startswith("on") or k == "srcdoc":
                found[("attr", tag, k, v)] += 1
            elif k in _URL_ATTRS and _BAD_URL.match(sq):
                # Any image type is inert as an <img> source.
                if not (tag == "img" and sq.startswith("data:image/")):
                    found[("url", tag, k, v)] += 1
            elif k == "style" and _BAD_CSS.search(sq):
                found[("css", tag, v)] += 1
        if tag == "style":
            css = node.text(deep=False)
            if _BAD_CSS.search(_squeeze(css)):
                found[("css", tag, css)] += 1
        elif tag in _BLOCKED_TAGS:
            body = node.text(deep=False) if tag == "script" else ""
            found[("tag", tag, tuple(attrs), body)] += 1
        elif tag == "template":
            # Inert until a script clones it, but a template's markup is
            # still written by whoever wrote the field.
            # (Its content is a separate fragment that traverse() skips: scan
            # it with every <template> turned into a plain element.)
            _scan(_TEMPLATE_EL.sub(r"<\1_template", node.html or ""), found)
    # MathJax reads across tags and keeps macros between blocks: check all
    # the text, its markup left out, as one.
    flat = "".join(words)
    # Any \href in maths (rare in decks; \unicode{} can split "javascript"),
    # and macros next to a script-ish word.
    if _MATHJAX_HREF.search(flat) or (
        _MATHJAX_CMD.search(flat) and _MATHJAX_URL.search(_squeeze(flat))
    ):
        found[("mathjax", flat)] = max(found[("mathjax", flat)], 1)


def script_fragments(text: str) -> Counter:
    """A multiset of the script-capable pieces of `text`: a <script> with its
    body, an on…= handler with its code, a javascript: URL, an iframe with its
    src, …. A warning sign, not a sanitiser. Template tags are also removed
    first, so `<scr{{^X}}{{/X}}ipt>` still counts."""
    out = parse_guard.run(script_fragments_parsed, text)
    if out is None:
        # Too slow to check: counts as script, keyed by the text itself, so
        # any change to it needs allow_script.
        return Counter(
            {("unchecked", hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()): 1}
        )
    return out


def script_fragments_parsed(text: str) -> Counter:
    out: Counter = Counter()
    variants = [text]
    if "{{" in text:
        variants.append(_TEMPLATE_TAG.sub("", text))
    for t in variants:
        for tt in (t, _RAW_OPEN.sub("<_", t)):
            found: Counter = Counter()
            _scan(tt, found)
            out |= found
        if _PAGE_TAG.search(t):
            # A client that puts the card into a whole page (AnkiDroid) runs
            # handlers on <body>/<html>/<frameset>, which innerHTML drops.
            found = Counter()
            _scan(t, found, whole_page=True)
            out |= found
        for m in _XML_ONLY.finditer(t):
            out[("xml", m.group().lower())] = 1
    return out


def contains_script(*texts: str) -> bool:
    return any(script_fragments(t) for t in texts)


def model_css_and_templates(m: dict) -> list[str]:
    # CSS is checked as the content of a <style> element (url(javascript:…)).
    return [f"<style>{m['css']}</style>", *(t[k] for t in m["tmpls"] for k in ("qfmt", "afmt"))]


def refuse_markup_in_name(name: str, what: str) -> str:
    """Deck, note type and card type names reach the card as raw HTML through
    {{Deck}}, {{Subdeck}}, {{Type}} and {{Card}}."""
    bad = sorted(set(name) & set("<>\"'`&"))
    if bad:
        raise UserError(
            f"{what} must not contain {' '.join(bad)} (it is shown in cards as HTML, "
            "also inside attributes)."
        )
    return name


def head_tail(value: str, head: int | None, tail: int | None) -> tuple[str, bool]:
    """(value, cut): the first `head` and/or last `tail` chars, the middle
    replaced by a marker naming how much was left out."""
    if head is None and tail is None:
        return value, False
    h, t = max(0, head or 0), max(0, tail or 0)
    if h + t >= len(value):
        return value, False
    marker = f"…[+{len(value) - h - t} chars]"
    return (f"{value[:h]}{marker}…{value[len(value) - t :]}" if t else value[:h] + marker), True


def fit_values(values: dict[str, str], budget: int) -> tuple[dict[str, str], list[str]]:
    """Cut raw values (templates, CSS, rendered HTML) to share `budget` chars,
    shortest first, like render_fields does for note fields."""
    view = FieldView(fields=list(values), strip_html=False, max_card_chars=budget)
    return render_fields(values, view)


def render_fields(fields: dict[str, str], view: FieldView) -> tuple[dict[str, str], list[str]]:
    """Return (rendered fields in note order, names of fields that were cut).
    Fields that render to the empty string are left out unless the view names
    them explicitly (list_note_types has every field name)."""
    selected = {
        name: value
        for name, value in fields.items()
        if (view.fields is None or name in view.fields)
        and not (view.exclude_fields and name in view.exclude_fields)
    }
    if view.strip_html:
        selected = {name: strip_html(value) for name, value in selected.items()}
    cut_ends: set[str] = set()
    if view.head is not None or view.tail is not None:
        for name, value in selected.items():
            selected[name], was_cut = head_tail(value, view.head, view.tail)
            if was_cut:
                cut_ends.add(name)
    wanted = set(view.fields or ())
    selected = {name: value for name, value in selected.items() if value or name in wanted}

    # Water-filling: walk fields from shortest to longest; each takes at most an
    # equal share of what's left, so short fields (Word, meaning) stay whole and
    # only the big ones are cut.
    allowance: dict[str, int] = {}
    remaining = max(0, view.max_card_chars)
    by_size = sorted(selected, key=lambda n: len(selected[n]))
    for i, name in enumerate(by_size):
        share = remaining // (len(by_size) - i)
        allowance[name] = min(len(selected[name]), share)
        remaining -= allowance[name]

    out: dict[str, str] = {}
    cut: list[str] = []
    for name, value in selected.items():
        keep = allowance[name]
        if keep < len(value):
            out[name] = f"{value[:keep]}…[+{len(value) - keep} chars]"
        else:
            out[name] = value
        if keep < len(value) or name in cut_ends:
            cut.append(name)
    return out, cut

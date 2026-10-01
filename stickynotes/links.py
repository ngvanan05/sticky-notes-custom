# stickynotes/links.py
#
# Hyperlinks inside a note body: detection, applying/removing link formatting,
# and finding the link under the cursor. Links are ordinary QTextCharFormat
# anchors, so they round-trip through the note's saved HTML as <a href>.

import re

from PyQt6.QtGui import QTextCharFormat, QTextCursor, QColor

# A URL or e-mail address ending exactly at the end of `text`.
_TRAILING_LINK = re.compile(
    r"(?:(?<=\s)|^)("
    r"(?:https?://|ftp://|file://|www\.)[^\s<>\"]+"
    r"|[\w.+-]+@[\w-]+(?:\.[\w-]+)+"
    r")$"
)
# Every URL / e-mail inside a longer text (used after a paste).
_ANY_LINK = re.compile(
    r"(?:https?://|ftp://|file://|www\.)[^\s<>\"]+"
    r"|[\w.+-]+@[\w-]+(?:\.[\w-]+)+"
)
# Sentence punctuation that usually isn't part of a typed URL.
_TRAILING_PUNCT = ".,;:!?)]}'\""

LINK_COLOR_LIGHT = "#1a5fb4"
LINK_COLOR_DARK = "#8ab4f8"


def _u16(text: str) -> int:
    """Length in UTF-16 code units — the unit QTextDocument positions use.
    Differs from len() once an emoji (non-BMP character) is involved."""
    return len(text.encode("utf-16-le")) // 2


def _py_index(text: str, u16_offset: int) -> int:
    n = 0
    for i, ch in enumerate(text):
        if n >= u16_offset:
            return i
        n += 2 if ord(ch) > 0xFFFF else 1
    return len(text)


def normalize_href(text: str) -> str:
    text = text.strip()
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", text):
        return text                        # already has a scheme
    if text.startswith("www."):
        return "https://" + text
    if "@" in text and "/" not in text:
        return "mailto:" + text
    if text.startswith(("/", "~")):
        return "file://" + text
    return "https://" + text


def looks_like_url(text: str) -> bool:
    text = text.strip()
    if not text or any(c.isspace() for c in text):
        return False
    return bool(_ANY_LINK.fullmatch(text))


def _strip_punct(s: str) -> str:
    # Keep a closing paren that pairs with one inside the URL (wiki links).
    while s and s[-1] in _TRAILING_PUNCT:
        if s[-1] == ")" and s.count("(") >= s.count(")"):
            break
        s = s[:-1]
    return s


def link_format(href: str, color: str) -> QTextCharFormat:
    fmt = QTextCharFormat()
    fmt.setAnchor(True)
    fmt.setAnchorHref(href)
    fmt.setForeground(QColor(color))
    fmt.setFontUnderline(True)
    return fmt


def plain_format(fmt: QTextCharFormat) -> QTextCharFormat:
    """`fmt` with every trace of a link removed (keeps bold/italic/etc.)."""
    fmt = QTextCharFormat(fmt)
    fmt.setAnchor(False)
    fmt.clearProperty(QTextCharFormat.Property.AnchorHref)
    fmt.clearProperty(QTextCharFormat.Property.AnchorName)
    fmt.clearForeground()
    fmt.setFontUnderline(False)
    return fmt


def link_range_at(doc, pos: int):
    """(start, end, href) of the link containing document position `pos`
    (either side of the character), or None."""
    block = doc.findBlock(pos)
    if not block.isValid():
        return None
    frags = []
    it = block.begin()
    while not it.atEnd():
        f = it.fragment()
        if f.isValid():
            frags.append(f)
        it += 1
    for i, f in enumerate(frags):
        start, end = f.position(), f.position() + f.length()
        fmt = f.charFormat()
        if not (fmt.isAnchor() and fmt.anchorHref()) or not (start <= pos <= end):
            continue
        href = fmt.anchorHref()
        # Merge neighbouring fragments of the same link (e.g. a bold word
        # inside the link text splits it into several fragments).
        j = i
        while j > 0 and frags[j - 1].charFormat().anchorHref() == href:
            j -= 1
        k = i
        while k + 1 < len(frags) and frags[k + 1].charFormat().anchorHref() == href:
            k += 1
        return (frags[j].position(),
                frags[k].position() + frags[k].length(), href)
    return None


def apply_link(cursor: QTextCursor, start: int, end: int, href: str, color: str):
    c = QTextCursor(cursor.document())
    c.setPosition(start)
    c.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
    c.mergeCharFormat(link_format(href, color))


def remove_link(doc, start: int, end: int):
    """Strip link formatting from [start, end), fragment by fragment so each
    keeps its own bold/italic/etc."""
    c = QTextCursor(doc)
    c.beginEditBlock()
    pos = start
    while pos < end:
        c.setPosition(pos)
        c.movePosition(QTextCursor.MoveOperation.NextCharacter,
                       QTextCursor.MoveMode.KeepAnchor)
        c.setCharFormat(plain_format(c.charFormat()))
        pos += 1
    c.endEditBlock()


def autolink_before(cursor: QTextCursor, color: str) -> bool:
    """If the word just before `cursor` is a URL/e-mail that isn't a link yet,
    turn it into one. Called on Space/Enter/Tab, i.e. when the word ends."""
    block = cursor.block()
    text = block.text()
    before = text[:_py_index(text, cursor.position() - block.position())]
    m = _TRAILING_LINK.search(before)
    if not m:
        return False
    word = _strip_punct(m.group(1))
    if not word or not looks_like_url(word):
        return False
    start = block.position() + _u16(before[:m.start(1)])
    if link_range_at(cursor.document(), start + 1):
        return False
    apply_link(cursor, start, start + _u16(word), normalize_href(word), color)
    return True


def autolink_range(doc, start: int, end: int, color: str):
    """Link every bare URL/e-mail inside [start, end) — used after a paste."""
    c = QTextCursor(doc)
    c.setPosition(start)
    c.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
    text = c.selectedText()   # paragraph breaks become U+2029, still 1 char
    for m in _ANY_LINK.finditer(text):
        word = _strip_punct(m.group(0))
        s = start + _u16(text[:m.start()])
        if word and not link_range_at(doc, s + 1):
            apply_link(c, s, s + _u16(word), normalize_href(word), color)


def hrefs_in(doc) -> list:
    out = []
    block = doc.begin()
    while block.isValid():
        it = block.begin()
        while not it.atEnd():
            f = it.fragment()
            if f.isValid() and f.charFormat().isAnchor():
                href = f.charFormat().anchorHref()
                if href and href not in out:
                    out.append(href)
            it += 1
        block = block.next()
    return out


def recolor_links(doc, color: str):
    """Give every link the theme's link colour (dark themes need a light one)."""
    want = QColor(color)
    ranges = []   # collected first: editing while iterating fragments is unsafe
    block = doc.begin()
    while block.isValid():
        it = block.begin()
        while not it.atEnd():
            f = it.fragment()
            if (f.isValid() and f.charFormat().isAnchor()
                    and f.charFormat().foreground().color() != want):
                ranges.append((f.position(), f.position() + f.length()))
            it += 1
        block = block.next()
    fmt = QTextCharFormat()
    fmt.setForeground(want)
    c = QTextCursor(doc)
    for start, end in ranges:
        c.setPosition(start)
        c.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        c.mergeCharFormat(fmt)

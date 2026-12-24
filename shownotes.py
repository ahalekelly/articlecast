"""Episode notes in HTML, holding whole articles with their links."""

import re
from html import escape

import lxml.html
from lxml_html_clean import Cleaner

CHARACTERS = 50000  # Pocket Casts is known to keep notes of 57,000 characters whole
BLOCKS = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "blockquote", "ol", "ul"}
CLEANER = Cleaner(allow_tags=[*BLOCKS, "li", "br", "a", "b", "strong", "i", "em", "del", "code", "sub", "sup"], remove_unknown_tags=False,
                  safe_attrs={"href"})
# Control characters, as themselves or as character references; XML can't hold them, so one would break a feed.
CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]|&#(?:0*(?:[0-8]|1[124-9]|2\d|3[01])|x0*(?:[0-8bcef]|1[0-9a-f]));", re.I)


def parse(html):
    """An HTML fragment as an element."""
    return lxml.html.fragment_fromstring(CONTROLS.sub("", html), create_parent="div")


def blocks(root, url):
    """The paragraphs, headings, quotes and lists of the article at `url`, without the loose text and links between
    them, which are mostly buttons and captions. Links of images, and those within the page, lose their link."""
    root.make_links_absolute(url, handle_failures="ignore")
    kept = [element for element in CLEANER.clean_html(root) if element.tag in BLOCKS and element.text_content().strip()]
    for element in kept:
        element.tail = None
        for link in element.findall(".//a"):
            if not link.text_content().strip() or link.get("href", f"{url}#").startswith(f"{url}#"):
                link.drop_tag()
    return kept


def join(elements):
    """As many of the elements' HTML, in order, as fit in an episode's notes."""
    notes = ""
    for element in elements:
        html = lxml.html.tostring(element, encoding="unicode")
        if len(notes) + len(html) > CHARACTERS:
            return notes + "<p>The rest is at the link above.</p>"
        notes += html
    return notes


def paragraphs(text):
    """Plain text as elements, a paragraph per line."""
    return [lxml.html.fragment_fromstring(f"<p>{escape(line)}</p>") for line in text.split("\n") if line.strip()]

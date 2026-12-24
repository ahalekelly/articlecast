"""The main text of web pages."""

import copy
import re

import lxml.etree
import lxml.html
import trafilatura

import shownotes

# A footnote's mark in the text is the character this far past its number, in a private-use plane.
MARK_BASE = 0xF0000
MARK = "[\U000F0000-\U000FFFFD]"


def extract(root, url, images=False):
    """The text and metadata of the article on the page at `url`, with its images as Markdown lines if `images`. Tables
    are left out: read aloud, they are rows of pipes, and blogs often put a post's date and tags in one."""
    document = trafilatura.bare_extraction(wrap_loose_text(clean_markup(root)), url=url, favor_precision=True,
                                           include_tables=False, include_images=images, with_metadata=True)
    if not document or not document.text:
        raise ValueError(f"no article text found at {url}")
    return document


def notes(root, url):
    """The article on the page at `url`, with its links and formatting, for an episode's notes."""
    root = copy.deepcopy(root)
    root.make_links_absolute(url, handle_failures="discard")  # Trafilatura finds nothing on a page with a malformed link
    # Trafilatura makes inline code and quotes blocks of their own, which split their paragraph.
    for code in root.xpath("//code[not(ancestor::pre)]"):
        code.drop_tag()
    for quote in list(root.iter("q")):
        quote.text = f"“{quote.text or ''}"
        quote.tail = f"”{quote.tail or ''}"
        quote.drop_tag()
    html = trafilatura.extract(wrap_loose_text(clean_markup(root)), url=url, favor_precision=True, include_tables=False,
                               include_links=True, include_formatting=True, output_format="html")
    if not html:
        raise ValueError(f"no article found at {url}")
    return shownotes.join(shownotes.blocks(lxml.html.fromstring(html).find("body"), url))


def clean_markup(root):
    """Removes markup that makes trafilatura drop an article's text: it fails on the namespaced tags Word pastes in,
    such as <st1:place>, and takes any block whose style mentions a border, even `border: 0px`, for boilerplate."""
    for element in list(root.iter(lxml.etree.Element)):
        if ":" in element.tag:
            element.drop_tag()
        elif "border" in element.get("style", ""):
            del element.attrib["style"]
    return root


INLINE_TAGS = {"a", "abbr", "b", "br", "cite", "code", "em", "i", "img", "mark", "q", "s", "small", "span", "strong", "sub", "sup", "u"}


def wrap_loose_text(root):
    """Wraps each run of text and inline elements directly inside a block container in a <p>. Trafilatura
    keeps only text in blocks such as <p>, and some blogs, like jefftk.com, open each post with loose text."""
    for container in list(root.iter("article", "blockquote", "body", "div", "main", "section")):
        children = list(container)
        paragraph = None
        if container.text and container.text.strip():
            paragraph = lxml.html.Element("p")
            paragraph.text, container.text = container.text, None
            container.insert(0, paragraph)
        for child in children:
            if child.tag in INLINE_TAGS:
                if paragraph is None:
                    paragraph = lxml.html.Element("p")
                    child.addprevious(paragraph)
                paragraph.append(child)  # takes the child's tail with it
            else:
                paragraph = None
                if child.tail and child.tail.strip():
                    paragraph = lxml.html.Element("p")
                    paragraph.text, child.tail = child.tail, None
                    child.addnext(paragraph)
    return root


def insert_notes(line, notes):
    """Puts each footnote after the sentence its mark is in or follows."""
    for mark in reversed(list(re.finditer(MARK, line))):
        before, after = line[: mark.start()], line[mark.end() :]
        note = notes.get(ord(mark[0]) - MARK_BASE)
        if note is None:  # only citations, so nothing is left to read
            line = before + after
            continue
        closing = re.match(r"[\"”’)]*", after)[0]
        before, after = before + closing, after[len(closing) :]
        if not re.search(rf"[.!?][\"”’)]*{MARK}*[\"”’)]*$", before):
            # Marks inside the rest of the sentence stay in it.
            sentence = re.match(rf"(?s).*?[.!?][\"”’)]*(?=\s|{MARK}|$)", after)
            before, after = before + (sentence[0] if sentence else after), after[len(sentence[0]) :] if sentence else ""
        line = f"{before} Footnote: {re.sub(r'(?<![.!?])$', '.', note)} End of footnote. {after.strip()}".strip()
    return line

"""The main text of web pages."""

import lxml.etree
import lxml.html
import trafilatura


def extract(root, url, images=False):
    """The text and metadata of the article on the page at `url`, with its images as Markdown lines if `images`. Tables
    are left out: read aloud, they are rows of pipes, and blogs often put a post's date and tags in one."""
    document = trafilatura.bare_extraction(wrap_loose_text(clean_markup(root)), url=url, favor_precision=True,
                                           include_tables=False, include_images=images, with_metadata=True)
    if not document or not document.text:
        raise ValueError(f"no article text found at {url}")
    return document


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

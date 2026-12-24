"""The text of Matt Levine's Money Stuff newsletter, from its emails as Kill the Newsletter publishes them. Bloomberg's
RSS feed has every issue's title, date and link, but its web pages refuse the server."""

import asyncio
import logging
import re

import aiohttp
import feedparser

import articles
import pages
import shownotes

TITLE = "Money Stuff - Matt Levine"
ARTWORK = "https://assets.bwbx.io/images/users/iqjWHBFdfxIU/iNQzZYQrVPZA/v0/1400x1400.jpg"
SUBJECT = "Money Stuff: "
NOTE = re.compile(r"\[(\d+)\] ?")
TRACKING = re.compile(r"(?<=[?&])(?:cmpid|utm_\w+)=[^&#]*&?")

log = logging.getLogger("articlecast")


async def emails(http, mailbox):
    """The HTML of each issue among the recent emails to `mailbox`, a Kill the Newsletter feed id, by title."""
    async with http.get(f"https://kill-the-newsletter.com/feeds/{mailbox}.xml") as response:
        response.raise_for_status()
        entries = feedparser.parse(await response.read(), sanitize_html=False).entries
    return {entry.title.split(SUBJECT, 1)[1]: entry.content[0].value for entry in entries if SUBJECT in entry.title}


async def issue_notes(http, html):
    """An issue in HTML for its episode's notes, with its footnotes at the end, as in the email. Its links go through
    Bloomberg's click tracker, so each is replaced by the address it redirects to, or left out if that can't be found."""
    blocks = shownotes.blocks(shownotes.parse(html), "https://www.bloomberg.com/")
    footer = next((i for i, block in enumerate(blocks) if block.text_content().strip() == "Follow Us"), None)
    if footer is None:
        raise ValueError("a Money Stuff email has no 'Follow Us' footer, so its layout has changed")
    slots = asyncio.Semaphore(8)

    async def untrack(link):
        try:
            async with slots, http.get(link.get("href"), allow_redirects=False) as response:
                link.set("href", TRACKING.sub("", response.headers["Location"]).rstrip("?&"))
        except (aiohttp.ClientError, TimeoutError, KeyError) as error:
            log.error("no address for the Money Stuff link %r: %r", link.text_content(), error)
            link.drop_tag()

    await asyncio.gather(*(untrack(link) for block in blocks[:footer] for link in block.findall(".//a[@href]") if link.get("href").startswith("http")))
    return shownotes.join(blocks[:footer])


def issue_text(html):
    """An issue's paragraphs, one per line, with each footnote after the sentence it belongs to."""
    body, footer, _ = articles.speech_text(html).partition("\nFollow Us\n")
    if not footer:
        raise ValueError("a Money Stuff email has no 'Follow Us' footer, so its layout has changed")
    column, *rest = re.split(r"\n(?=\[1\] )", body)
    notes = {}
    for line in "\n".join(rest).split("\n") if rest else ():
        if marker := NOTE.match(line):
            number = int(marker[1])
            notes[number] = line[marker.end() :]
        else:
            notes[number] += " " + line  # a footnote's further paragraphs

    def with_notes(line):
        marked = re.sub(r"\[(\d+)\]", lambda m: chr(pages.MARK_BASE + int(m[1])) if int(m[1]) in notes else m[0], line)
        return pages.insert_notes(marked, notes)

    for number in sorted(notes, reverse=True):  # a footnote's own footnotes have higher numbers
        notes[number] = with_notes(notes[number])
    return "\n".join(with_notes(line) for line in column.split("\n"))

"""RSS for a podcast feed."""

from email.utils import formatdate
from xml.sax.saxutils import escape, quoteattr

import artwork


def notes(description, link):
    """An episode's notes in HTML: its link, then its description, a paragraph per line."""
    return f"<p><a href={quoteattr(link)}>{escape(link)}</a></p>" + "".join(f"<p>{escape(line)}</p>" for line in description.split("\n") if line)


def feed_xml(server, title, link, description, author, image, items):
    """A feed without an `image` gets a cover drawn by `server`. Each item has a title, description (plain text,
    possibly empty), link, guid, published time, and an enclosure url, size, and duration."""
    episodes = "".join(f"""
    <item>
      <title>{escape(i["title"])}</title>
      <description>{escape(notes(i["description"], i["link"]))}</description>
      <link>{escape(i["link"])}</link>
      <guid isPermaLink="false">{escape(i["guid"])}</guid>
      <pubDate>{formatdate(i["published"], usegmt=True)}</pubDate>
      <enclosure url="{escape(i["url"])}" length="{i["size"]}" type="audio/mpeg"/>
      <itunes:duration>{i["duration"]}</itunes:duration>
    </item>""" for i in items)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
  <channel>
    <title>{escape(title)}</title>
    <link>{escape(link)}</link>
    <description>{escape(description)}</description>
    <language>en-us</language>
    <itunes:author>{escape(author)}</itunes:author>
    <itunes:image href="{escape(image or artwork.cover_url(server, title))}"/>
    <itunes:explicit>false</itunes:explicit>{episodes}
  </channel>
</rss>
"""

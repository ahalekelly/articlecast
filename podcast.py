"""RSS for a podcast feed."""

from email.utils import formatdate
from xml.sax.saxutils import escape, quoteattr

import artwork


def feed_xml(server, private, title, link, description, author, image, items):
    """A `private` feed asks podcast directories not to list it: Pocket Casts shows anyone who finds a podcast its notes
    and its episodes' addresses, which hold the token. A feed without an `image` gets a cover drawn by `server`. Each
    item has a title, notes (HTML, possibly empty), link, guid, published time, and an enclosure url, size, and
    duration."""
    episodes = "".join(f"""
    <item>
      <title>{escape(i["title"])}</title>
      <description>{escape(f'<p><a href={quoteattr(i["link"])}>{escape(i["link"])}</a></p>{i["notes"]}')}</description>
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
    <itunes:explicit>false</itunes:explicit>
    <itunes:block>{"Yes" if private else "No"}</itunes:block>{episodes}
  </channel>
</rss>
"""

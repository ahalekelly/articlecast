"""Podcast feed of a Substack publication or author, using the text-to-speech audio Substack generates for its app.

Substack's undocumented archive API lists every post of a publication, and its profile API every post an
author wrote in any publication, each with its TTS MP3 on S3, or for podcast posts the episode's MP3. The
feed links those files directly. Requests are signed in as the owner's Substack account, so subscriber-only
posts of publications they subscribe to, and paid posts of those they pay for, come with their audio and
text. Readable posts still without audio an hour after publishing are saved as articles to read aloud, sized from their word count; their text is fetched on first
play, which keeps a first refresh to the archive pages. Posts the owner can't read often open with free
text before the paywall; for the newest few, that opening is fetched during refresh and read as a preview. Both
APIs also list posts of other publications that the publication or author restacked, which keep their original's
id, audio, and text, and are titled with that publication's name. Podcast posts, including video posts, are
titled "Pod: …". Each feed's posts are saved as JSON, and a refresh fetches only pages newer than the saved posts.
"""

import asyncio
import json
import logging
import os
import re
import time
from calendar import timegm
from datetime import datetime
from difflib import SequenceMatcher
from http.cookies import SimpleCookie
from urllib.parse import quote

import aiohttp
import feedparser
from yarl import URL
from starlette.exceptions import HTTPException

import articles
import podcast
import shownotes

ARTICLECAST = "https://github.com/ahalekelly/articlecast"
UNLISTED = {"www.asimov.press", "pauseai.substack.com"}  # Sources whose public feed asks directories not to list it
# Sources Substack no longer serves, with their successors. Their private feeds redirect to their public ones, which
# serve the successor's posts unlisted: Pocket Casts swaps the addresses of two listings when one redirects to the other's.
MOVED = {"www.chipstrat.com": "newsletter.chipstrat.com", "@thezonemaster": "@josephgeo"}
FEED_REFRESH_SECONDS = 3600
TTS_BYTES_PER_SECOND = 6000  # Substack's TTS is 48 kbps CBR
# A new free post waits this long for Substack's TTS, out of the feed, before it is read aloud instead.
TTS_WAIT_SECONDS = 3600
# The free openings of each feed's newest posts the owner can't read are read aloud when this long.
PREVIEWS = 10
PREVIEW_MIN_WORDS = 300
# The text of posts among each feed's newest is fetched for their episodes' notes, and kept.
NOTES_POSTS = 20
# A post retitled when crossposted is matched to its original by these limits.
CROSSPOST_SECONDS = 7 * 86400
CROSSPOST_SIMILARITY = 0.85

# The `substack.sid` cookie of the owner's signed-in Substack session, URL-decoded.
SUBSTACK_SID = os.environ["SUBSTACK_SID"]

log = logging.getLogger("articlecast")

# publication host or @author handle -> (time started, task refreshing its channel and posts); failed refreshes are dropped
refreshes = {}
# Substack rate-limits requests from one IP across all publications, so they go one at a time.
substack_turn = asyncio.Lock()
# Task signing in to Substack, which returns the owner's subscriptions
sign_in_task = None
# Custom domains of publications the owner subscribes to that the session is signed in to
signed_in_domains = set()


async def substack_get(http, url):
    """Returns the status and body of a GET, waiting out Substack's rate limit."""
    async with substack_turn:
        for _ in range(6):
            async with http.get(url) as response:
                if response.status != 429:
                    return response.status, await response.read()
                wait = int(response.headers.get("Retry-After", 10))
            await asyncio.sleep(wait)
    raise RuntimeError(f"{url} is still rate limited")


async def sign_in(http):
    """Gives the session the owner's Substack cookie, which covers *.substack.com, and returns their subscriptions
    by publication id."""
    cookie = SimpleCookie()
    cookie["substack.sid"] = quote(SUBSTACK_SID, safe="")
    cookie["substack.sid"]["domain"] = "substack.com"
    http.cookie_jar.update_cookies(cookie, URL("https://substack.com/"))
    status, body = await substack_get(http, "https://substack.com/api/v1/user/profile/self")
    if status != 200:
        raise RuntimeError(f"Substack profile returned {status}: SUBSTACK_SID is no longer signed in")
    subscriptions = {s["publication"]["id"]: s for s in json.loads(body)["subscriptions"]}
    log.info("signed in to Substack; paid publications: %s",
             ", ".join(s["publication"]["subdomain"] for s in subscriptions.values() if s["membership_state"] == "subscribed"))
    return subscriptions


async def owner_subscriptions(http):
    """The owner's subscriptions by publication id, signing in on first use and again after a failed sign-in."""
    global sign_in_task
    if sign_in_task is None or sign_in_task.done() and sign_in_task.exception():
        sign_in_task = asyncio.create_task(sign_in(http))
    return await asyncio.shield(sign_in_task)


def own_audio(post):
    """The URL and duration of a post's own audio: Substack's TTS, whose duration follows from its size, or its
    podcast episode, whose duration is 0 until Substack knows it. Readers who don't pay get a few minutes of a
    paid episode, so they get the whole episode, with ads, from the publication's public podcast where it has one."""
    tts = next((item["audio_url"] for item in post.get("audio_items") or []
                if item["type"] == "tts" and item["status"] == "completed" and item["audio_url"]), None)
    if tts:
        return tts, None
    public = post["podcastFields"] and post["podcastFields"]["free_podcast_url"]
    if post["podcastUpload"] and post["podcastUpload"].get("is_free_preview") and public:
        return public, int(post["podcastFields"]["free_podcast_duration"] or 0)
    if post["podcast_url"]:
        return post["podcast_url"], int(post["podcast_duration"] or 0)
    return None, None


def description(post):
    """The post's byline, which matters for publications with several authors, then its subtitle."""
    names = [byline["name"] for byline in post["publishedBylines"]]
    byline = f"By {', '.join(names[:-1])} and {names[-1]}." if len(names) > 1 else f"By {names[0]}." if names else ""
    return f"{byline} {post['subtitle'] or ''}".strip()


def readable(post, subscriptions):
    """Whether the owner can read a post: it is free, or their subscription to its publication covers its audience."""
    subscription = subscriptions.get(post["publication_id"])
    return post["audience"] == "everyone" or subscription is not None and (
        post["audience"] == "only_subscribers"
        or post["audience"] == "only_paid" and subscription["membership_state"] == "subscribed"
        or post["audience"] == "founding" and subscription["is_founding"])


def preview(post, subscriptions):
    """Whether a post's episode holds only its opening: the owner can't read it, and the episode is our reading
    of its free opening or Substack's podcast upload, of which readers who don't pay get a few minutes."""
    return not readable(post, subscriptions) and (post["audio_url"] is None or "/audio/upload/" in post["audio_url"])


def awaits_audio(post):
    return post["audio_url"] is None and time.time() - post["published"] < TTS_WAIT_SECONDS


async def archive_pages(http, host):
    """Pages of a publication's posts, newest first."""
    cursor = ""
    while True:
        status, body = await substack_get(http, f"https://{host}/api/v1/archive?sort=new&limit=25&cursor={quote(cursor)}")
        if status != 200:
            raise RuntimeError(f"{host} archive API returned {status}")
        page = json.loads(body)
        yield page["posts"]
        cursor = page["nextCursor"]
        if not cursor:
            return


async def author_pages(http, user_id):
    """Pages of the posts a user wrote in any publication, published in one they own, or restacked, newest first."""
    cursor = ""
    while True:
        status, body = await substack_get(http, f"https://substack.com/api/v1/profile/posts?profile_user_id={user_id}&limit=50&next_cursor={quote(cursor)}")
        if status != 200:
            raise RuntimeError(f"profile API returned {status} for user {user_id}")
        page = json.loads(body)
        yield page["posts"]
        cursor = page.get("nextCursor")
        if not cursor:
            return


async def refresh_posts(http, path, pages):
    """Adds posts from `pages` newer than the saved ones to the file at `path`, and returns all posts, newest first."""
    subscriptions = await owner_subscriptions(http)
    saved = {p["id"]: p for p in json.loads(path.read_text())} if path.exists() else {}
    posts = {id: dict(post) for id, post in saved.items()}
    async for page in pages:
        for post in page:
            # A restack takes its original's id, which serves its text, so a post listed with its restack, as a
            # co-author's profile does, is one episode, titled as the post.
            id = post["restacked_post_id"] or post["id"]
            if post["type"] == "restack" and id in posts and posts[id]["restacked_from"] is None:
                continue
            audio_url, duration = own_audio(post)
            old = saved.get(id)
            same_audio = old and old["audio_url"] == audio_url
            posts[id] = {
                "id": id, "restacked_from": post["restacked_pub_name"], "podcast": post["type"] == "podcast", "slug": post["slug"], "title": post["title"], "description": description(post),
                "url": post["canonical_url"], "published": timegm(datetime.fromisoformat(post["post_date"]).utctimetuple()),
                "audio_url": audio_url, "size": old["size"] if same_audio else None, "duration": old["duration"] if same_audio else duration,
                "audience": post["audience"], "article": old["article"] if old else None,
                "publication_id": post["publication_id"], "words": post["wordcount"], "opening_words": old["opening_words"] if old else None}
        if any((post["restacked_post_id"] or post["id"]) in saved for post in page):
            break
    head_slots = asyncio.Semaphore(16)

    async def measure(post):
        async with head_slots, http.head(post["audio_url"], allow_redirects=True) as response:
            # A rate-limited or failing server keeps the audio for the next refresh to measure.
            if response.status == 429 or response.status >= 500:
                log.warning("will measure %s later: its audio returned %d", post["url"], response.status)
                return
            if response.status != 200 or "Content-Length" not in response.headers:
                log.warning("leaving out %s: its audio returned %d without a size", post["url"], response.status)
                post["audio_url"] = None
                return
            post["size"] = int(response.headers["Content-Length"])
            if post["duration"] is None:
                post["duration"] = post["size"] // TTS_BYTES_PER_SECOND

    await asyncio.gather(*(measure(p) for p in posts.values() if p["audio_url"] and p["size"] is None))
    for post in posts.values():
        # A preview gives way to the whole post once the owner can read it.
        if readable(post, subscriptions) and post["words"] and post["audio_url"] is None and (post["article"] is None or post["opening_words"] is not None) and not awaits_audio(post):
            post["opening_words"] = None
            post["article"] = articles.save(post["url"], post["title"], post["published"], post["words"] + len(post["title"].split()),
                                            {"substack_post": post["id"]})
    unreadable = sorted((p for p in posts.values() if not readable(p, subscriptions) and p["audio_url"] is None), key=lambda p: p["published"], reverse=True)
    for post in unreadable[:PREVIEWS]:
        if post["opening_words"] is None:
            status, body = await substack_get(http, post_url(post["id"]))
            if status != 200:
                log.error("will retry the opening of %s: it returned %d", post["url"], status)
                continue
            text = articles.speech_text(json.loads(body)["post"]["body_html"] or "<p></p>")
            post["opening_words"] = len(text.split())
            if post["opening_words"] >= PREVIEW_MIN_WORDS:
                speech = f"{post['title']}.\n{text}\nThe rest of this post is for {'subscribers' if post['audience'] == 'only_subscribers' else 'paid subscribers'}."
                post["article"] = articles.save(post["url"], post["title"], post["published"], len(speech.split()), {"text": speech})
    if posts != saved:
        path.write_text(json.dumps(list(posts.values())))
    newest_first = sorted(posts.values(), key=lambda p: p["published"], reverse=True)
    notes, fetched = saved_notes(path), False
    for post in newest_first[:NOTES_POSTS]:
        id, whole = str(post["id"]), readable(post, subscriptions)
        if id in notes and (notes[id]["whole"] or not whole):
            continue
        try:
            status, body = await substack_get(http, post_url(id))
        except (RuntimeError, aiohttp.ClientError, TimeoutError) as error:
            log.error("will fetch the remaining notes of %s later: %r", path.stem, error)
            break
        if status not in (200, 404):  # a deleted post is 404, and keeps its description
            log.error("will retry the notes of %s: it returned %d", post["url"], status)
            continue
        notes[id] = {"whole": whole, "html": post_notes(post, json.loads(body)["post"]["body_html"] if status == 200 else None)}
        fetched = True
    if fetched:
        notes_path(path).write_text(json.dumps(notes))
    return newest_first


def notes_path(path):
    return path.parent / "notes" / path.name


def saved_notes(path):
    """The notes, by post id, of the feed whose posts are saved at `path`, each `whole` unless the owner could read
    only the post's opening. They are kept apart from the posts, which stay in memory."""
    return json.loads(notes_path(path).read_text()) if notes_path(path).exists() else {}


def post_notes(post, body_html):
    """A post's description, then its text as far as the owner can read it."""
    root = shownotes.parse(body_html or "")
    for widget in root.find_class("subscription-widget-wrap"):
        widget.drop_tree()
    for anchor in root.find_class("footnote-anchor"):
        anchor.text = f"[{anchor.text}]"
    for number in root.find_class("footnote-number"):
        paragraph = number.getparent().find(".//p")
        if paragraph is not None:
            paragraph.text = f"[{number.text}] {paragraph.text or ''}"
    return shownotes.join(shownotes.paragraphs(post["description"]) + shownotes.blocks(root, post["url"]))


def post_url(post_id):
    """A post with its text, served by substack.com, which also answers for publications whose custom domain is gone."""
    return f"https://substack.com/api/v1/posts/by-id/{post_id}"


async def post_text(http, article):
    """The text of an article saved from a Substack post, to read aloud."""
    await owner_subscriptions(http)  # signs in, for posts that need it
    status, body = await substack_get(http, post_url(article["substack_post"]))
    if status != 200:
        raise HTTPException(502, f"{article['url']} returned {status}")
    text = articles.speech_text(json.loads(body)["post"]["body_html"] or "<p></p>")
    if not text:
        raise HTTPException(404, f"{article['url']} has no text to read")
    return f"{article['title']}.\n{text}"


def episode_title(post):
    title = f"Pod: {post['title']}" if post["podcast"] else post["title"]
    return f"Restack - {post['restacked_from']}: {title}" if post["restacked_from"] else title


def episode_audio_url(audio_url, server):
    """Substack serves podcast uploads as binary/octet-stream from URLs without an extension, which iOS players
    can't stream, so episodes link to a redirect on `server` whose path ends in .mp3."""
    upload = re.fullmatch(r"https://api\.substack\.com/api/v1/audio/upload/([0-9a-f-]+)/src(\?.*)?", audio_url)
    return f"{server}/substack/podcast/{upload[1]}.mp3{upload[2] or ''}" if upload else audio_url


def artwork(image):
    """Podcast apps draw transparency black, which hides logos drawn as cut-outs, so Substack's image CDN
    serves the full-size original flattened onto white."""
    original = image.rsplit("/", 1)[1] if image.startswith("https://substackcdn.com/image/fetch/") else quote(image, safe="")
    return f"https://substackcdn.com/image/fetch/f_png,b_rgb:ffffff/{original}"


async def refresh_publication(http, path, host):
    # Substack's sign-in redirect hands signed-in readers a session on the custom domain of a publication they
    # subscribe to, without which its archive paywalls the audio of posts they can read.
    subscription = next((s for s in (await owner_subscriptions(http)).values() if s["publication"]["custom_domain"] == host), None)
    if subscription and host not in signed_in_domains:
        status, _ = await substack_get(http, f"https://substack.com/sign-in?redirect=%2F&for_pub={subscription['publication']['subdomain']}")
        if status != 200:
            raise RuntimeError(f"signing in to {host} returned {status}")
        signed_in_domains.add(host)
    status, body = await substack_get(http, f"https://{host}/feed")
    channel = feedparser.parse(body).feed if status == 200 else {}
    # The feed is public, so it only serves real Substack publications.
    if channel.get("generator") != "Substack":
        raise HTTPException(404, f"{host} is not a Substack publication")
    # The homepage embeds the publication as JSON. Publications without a logo use their owner's photo, where
    # the feed has Substack's generic logo.
    status, body = await substack_get(http, f"https://{host}/")
    preloads = re.search(rb'<script[^>]*id="preloads-json"[^>]*>(.*?)</script>', body, re.S) if status == 200 else None
    if not preloads:
        raise RuntimeError(f"the homepage of {host} returned {status} without its publication data")
    publication = json.loads(preloads[1])["pub"]
    image = publication["logo_url"] or publication["author_photo_url"]
    return ({"title": channel["title"], "link": f"https://{host}", "description": channel.get("description", ""),
             "author": channel.get("author", channel["title"]), "image": image and artwork(image)},
            await refresh_posts(http, path, archive_pages(http, host)))


async def refresh_author(http, path, handle):
    status, body = await substack_get(http, f"https://substack.com/api/v1/user/{quote(handle)}/public_profile")
    if status == 404:
        raise HTTPException(404, f"{handle} is not a Substack user")
    if status != 200:
        raise RuntimeError(f"profile API returned {status} for {handle}")
    user = json.loads(body)
    return ({"title": user["name"], "link": f"https://substack.com/@{handle}", "description": user["bio"] or "",
             "author": user["name"], "image": user["photo_url"] and artwork(user["photo_url"])},
            await refresh_posts(http, path, author_pages(http, user["id"])))


async def channel_posts(http, store, source):
    """The channel and posts of `source`, a publication host or an @ and an author's handle, refreshed hourly."""
    started, task = refreshes.get(source, (0, None))
    if time.time() - started > FEED_REFRESH_SECONDS:
        path = store / f"{source}.json"
        task = asyncio.create_task(refresh_author(http, path, source[1:]) if source.startswith("@") else refresh_publication(http, path, source))
        task.add_done_callback(lambda t: t.exception() and refreshes.pop(source))
        refreshes[source] = (time.time(), task)
    # A first refresh pages through the whole archive; shielding it keeps that work for the next request
    # if the client gives up.
    return await asyncio.shield(task)


def title_key(title):
    """A title compared across sites, which differ in case, punctuation, and spacing."""
    return re.sub(r"\W", "", title.lower())


async def crossposts(http, store, source, server, articles):
    """`source`'s artwork, and the enclosures of its posts with their own whole audio by the id of the article each
    crossposts, for a feed of `articles` published elsewhere. A post crossposts the article of the same title, or
    else of a close title published within a week of it, as crossposts are often retitled slightly."""
    channel, posts = await channel_posts(http, store, source)
    subscriptions = await owner_subscriptions(http)
    unmatched = {title_key(post["title"]): post for post in posts if post["audio_url"] and post["size"] and not preview(post, subscriptions)}
    matches = {article["id"]: unmatched.pop(title_key(article["title"])) for article in articles if title_key(article["title"]) in unmatched}
    for article in articles:
        key = title_key(article["title"])
        close = {similarity: post_key for post_key, post in unmatched.items() if article["id"] not in matches
                 and abs(post["published"] - article["published"]) < CROSSPOST_SECONDS
                 and (similarity := SequenceMatcher(None, key, post_key).ratio()) >= CROSSPOST_SIMILARITY}
        if close:
            matches[article["id"]] = unmatched.pop(close[max(close)])
    return channel["image"], {id: {"url": episode_audio_url(post["audio_url"], server), "size": post["size"], "duration": post["duration"]}
                              for id, post in matches.items()}


async def feed_xml(http, store, source, server, article_audio_base, private):
    """The feed of `source`. Unless `private`, it leaves out posts that need signing in, and posts without
    Substack audio play a notice instead of being read aloud; its notes leave out the posts' text, and it says it is
    unofficial."""
    unlisted = private or source in UNLISTED or source in MOVED
    source = MOVED.get(source, source)
    channel, posts = await channel_posts(http, store, source)
    subscriptions = await owner_subscriptions(http)
    notes = saved_notes(store / f"{source}.json") if private else {}
    # Built on every request, so episodes read aloud show their final size.
    items = [{"notes": notes[str(post["id"])]["html"] if str(post["id"]) in notes else shownotes.join(shownotes.paragraphs(post["description"])), "link": post["url"], "guid": f"substack-{post['id']}", "published": post["published"],
              **({"title": title, "url": episode_audio_url(post["audio_url"], server), "size": post["size"], "duration": post["duration"]} if post["audio_url"]
                 else articles.read_aloud_episode(title, post["article"], article_audio_base, private))}
             for post in posts if (post["size"] if post["audio_url"] else post["article"]) and (private or post["audience"] == "everyone")
             for title in [f"Preview: {episode_title(post)}" if preview(post, subscriptions) else episode_title(post)]]
    if not private:
        # Pocket Casts takes feeds with the same title, author, link and artwork for one podcast.
        substack = "" if "substack" in channel["title"].lower() else " Substack"
        channel = {**channel, "title": f"{channel['title']}{substack} (unofficial feed)", "author": f"{channel['author']}, via Articlecast",
                   "description": f"An unofficial podcast of the free posts at {channel['link']}, made with Articlecast ({ARTICLECAST}). {channel['description']}"}
        items = [{**item, "notes": f'{item["notes"]}<p>Unofficial feed made with <a href="{ARTICLECAST}">Articlecast</a></p>'} for item in items]
    return podcast.feed_xml(server, unlisted, **channel, items=items)

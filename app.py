"""Podcast feeds of articles from RSS feeds, read aloud on first download by the server's text-to-speech
model (see tts.py), of Substack publications and authors and LessWrong authors, and of readings published
finished by add_reading.py.

An RSS feed lists every article seen in its RSS feed with an estimated audio size. Nothing
is synthesized until Pocket Casts on a phone downloads an episode. The first download
streams audio as it is read, padded with silence to the size the feed promised.
Later downloads get the finished file.
"""

import asyncio
import contextlib
import datetime
import gzip
import hashlib
import json
import logging
import os
import re
import shutil
import time
from calendar import timegm
from urllib.parse import urlsplit

import aiohttp
import feedparser
import lxml.etree
import lxml.html
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.responses import FileResponse, RedirectResponse, Response, StreamingResponse
from starlette.routing import Route

import articles
import artwork
import lesswrong
import money_stuff
import pages
import podcast
import substack
import tts
from articles import BYTES_PER_SECOND, FRAME_BYTES, STORE, article_path, audio_path

TOKEN = os.environ["FEED_TOKEN"]
# Only the phone app may trigger synthesis. Pocket Casts' servers also download episodes
# (as "WordPress.com - Audio"), which would synthesize every article in the feed.
SYNTHESIS_USER_AGENTS = {"Pocket Casts"}
FEED_REFRESH_SECONDS = 600
PARALLEL_REQUESTS = 3
RETRY_DELAYS = (1, 3, 8)  # seconds before each retry of a failed chunk
LEAD_SECONDS = 600  # audio read ahead of the furthest byte requested
CHUNK_GAP_SECONDS = 0.4
PCM_BYTES_PER_SECOND = 48000  # every model returns 24 kHz 16-bit mono

log = logging.getLogger("articlecast")


def ffmpeg_args(*input_args):
    return ["ffmpeg", "-loglevel", "error", *input_args, "-ac", "1", "-c:a", "libmp3lame", "-b:a", "64k",
            "-write_xing", "0", "-id3v2_version", "0", "-f", "mp3", "pipe:1"]


async def encode_silent_frame():
    proc = await asyncio.create_subprocess_exec(
        *ffmpeg_args("-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono", "-t", "2"), stdout=asyncio.subprocess.PIPE)
    mp3, _ = await proc.communicate()
    frame = mp3[FRAME_BYTES * 20 : FRAME_BYTES * 21]
    if len(mp3) % FRAME_BYTES or frame[:2] != b"\xff\xf3":
        raise RuntimeError(f"ffmpeg output is not {FRAME_BYTES}-byte MPEG-2 frames")
    return frame


class Library:
    """Every article seen in each requested RSS feed, and any imported from the blog's archive. Each feed's
    article list is saved, so articles stay after they drop out of the RSS file."""

    def __init__(self):
        self.feeds = {}  # feed URL -> (time refreshed, channel, articles)
        self.lock = asyncio.Lock()

    async def recent(self, http, feed_url, mailbox):
        async with self.lock:
            if feed_url not in self.feeds or time.time() - self.feeds[feed_url][0] > FEED_REFRESH_SECONDS:
                self.feeds[feed_url] = (time.time(), *await self.refresh(http, feed_url, mailbox))
            return self.feeds[feed_url][1:]

    async def refresh(self, http, feed_url, mailbox):
        """With a `mailbox`, the text of articles comes from the Money Stuff emails it received, not from their pages;
        issues whose email hasn't arrived are left out until it does."""
        async with http.get(feed_url) as response:
            response.raise_for_status()
            parsed = feedparser.parse(await response.read())
        listings = saved_listings(feed_url)
        known = {a["url"] for a in listings}
        entries = {}
        for entry in parsed.entries:
            published = entry.get("published_parsed") or entry.get("updated_parsed")
            if entry.link not in known:
                entries[entry.link] = (entry.get("title", entry.link), timegm(published) if published else time.time())

        if mailbox and entries:
            emails = await money_stuff.emails(http, mailbox)
            entries = {url: (title, published) for url, (title, published) in entries.items() if title in emails}

        async def load(url):
            if saved := saved_listing(url):
                return saved
            title, published = entries[url]
            if mailbox:
                return save_article(url, title, published, money_stuff.issue_text(emails[title]), await money_stuff.issue_notes(http, emails[title]))
            document, notes = await fetch_page(http, url)
            return save_article(url, title, published, document.text, notes)

        added = await gather_logged(load, list(entries))
        if added:
            listings = sorted(listings + added, key=lambda a: a["published"], reverse=True)
            save_listings(feed_url, listings)
        return parsed.feed, listings

    async def import_archive(self, http, feed_url, archive_url, since):
        """Adds the posts linked from `archive_url`, an archive page or a sitemap, published since `since` to the
        feed. Posts are links one level inside the folder of the feed's articles; each one's text is saved, so a
        later import of older posts reads none again."""
        listings = saved_listings(feed_url)
        if not listings:
            raise HTTPException(400, f"{feed_url} has no articles yet; request its feed first")
        folder = listings[0]["url"].rstrip("/").rsplit("/", 1)[0] + "/"
        async with http.get(archive_url) as response:
            response.raise_for_status()
            body = await response.read()
        if body.lstrip().startswith(b"<?xml"):
            links = lxml.etree.fromstring(body).xpath("//*[local-name()='loc']/text()")
        else:
            page = lxml.html.fromstring(body, base_url=str(response.url))
            page.make_links_absolute()
            links = [link for _, _, link, _ in page.iterlinks()]
        known = {a["url"] for a in listings}
        urls = list(dict.fromkeys(link for link in links if link.startswith(folder) and link not in known
                                  and re.fullmatch(r"[^/?#]+/?", link[len(folder):])))

        async def load(url):
            if saved := saved_listing(url):
                return saved
            document, notes = await fetch_page(http, url)
            if not document.date or not document.title:
                raise ValueError("no title or publish date")
            # Pages often title themselves "<post> • <site>".
            title = re.sub(rf"\s+[-–—|•·:]\s+{re.escape(document.sitename)}$", "", document.title) if document.sitename else document.title
            return save_article(url, title, timegm(datetime.date.fromisoformat(document.date).timetuple()), document.text, notes)

        added = [a for a in await gather_logged(load, urls) if a["published"] >= since]
        async with self.lock:
            listings = sorted(saved_listings(feed_url) + added, key=lambda a: a["published"], reverse=True)
            save_listings(feed_url, listings)
            self.feeds.pop(feed_url, None)
        return len(added)


def listings_path(feed_url):
    return STORE / "feeds" / f"{articles.article_id(feed_url)}.json"


def saved_listings(feed_url):
    path = listings_path(feed_url)
    return json.loads(path.read_text()) if path.exists() else []


def save_listings(feed_url, listings):
    listings_path(feed_url).write_text(json.dumps(listings))


extract_slots = asyncio.Semaphore(8)


async def fetch_page(http, url):
    """The text and metadata of the article at `url`, and its episode's notes."""
    async with extract_slots, http.get(url) as response:
        response.raise_for_status()
        html = await response.text()

    def read():
        root = lxml.html.fromstring(html)
        notes = pages.notes(root, url)
        return pages.extract(root, url), notes

    return await asyncio.to_thread(read)


def save_article(url, title, published, text, notes):
    content = {"text": f"{title}.\n{text}", "notes": notes}
    return listing({**articles.save(url, title, published, len(content["text"].split()), content), **content})


def listing(article):
    """An article's entry in its feeds' lists: the article without its text."""
    return {key: article[key] for key in ("id", "url", "title", "published", "size", "notes")}


def saved_listing(url):
    """The entry of the article at `url` if an RSS feed saved it; Substack and LessWrong feeds save theirs without notes."""
    path = article_path(articles.article_id(url))
    article = json.loads(path.read_text()) if path.exists() else {}
    return listing(article) if "notes" in article else None


async def gather_logged(load, urls):
    """The results of `load` for each URL, logging and leaving out those that fail."""
    results = await asyncio.gather(*(load(url) for url in urls), return_exceptions=True)
    for url, result in zip(urls, results):
        if isinstance(result, Exception):
            log.error("skipping %s: %r", url, result)
    return [r for r in results if not isinstance(r, Exception)]


class ChunkAudio:
    """One chunk's PCM as it arrives; `taken` counts the bytes the encoder has read, always whole samples."""

    def __init__(self):
        self.pcm = bytearray()
        self.taken = 0
        self.done = False
        self.error = None
        self.changed = asyncio.Condition()

    async def update(self, pcm=b"", done=False, error=None, restart=False):
        async with self.changed:
            if restart:
                # A retry continues after what the encoder has read, which then repeats in the new attempt.
                del self.pcm[self.taken :]
            self.pcm += pcm
            self.done = self.done or done
            self.error = self.error or error
            self.changed.notify_all()

    async def take(self):
        """Returns the next PCM for the encoder, or None once the chunk is done."""
        async with self.changed:
            await self.changed.wait_for(lambda: len(self.pcm) - self.taken >= 2 or self.done or self.error)
            if self.error:
                raise self.error
            whole = len(self.pcm) & ~1
            piece = bytes(self.pcm[self.taken : whole])
            self.taken = whole
            if not piece:
                # Done and saved to its file, so a long article doesn't hold all its PCM in memory.
                self.pcm = None
            return piece or None


class Synthesis:
    """One article's audio as it is read, readable by any number of requests at once.

    Readers see exactly `size` bytes, the size the feed promised: generated audio followed
    by silent frames, or cut off if the article ran longer than estimated. `data` keeps the
    full audio for the saved file. Each finished chunk's PCM is saved, so a reading that
    restarts continues at the next chunk and encodes the same bytes as before; the chunk in
    progress is read again, so a resume inside it may skip or repeat words. Reading stays
    LEAD_SECONDS ahead of the furthest byte requested: a streaming player that stops pulling
    pauses it, and a download keeps it at full speed. Past the estimated size, which no
    player requests beyond, it runs to the end.
    """

    def __init__(self, article, silent_frame, http):
        self.article = article
        self.size = article["size"]
        self.silent_frame = silent_frame
        self.http = http
        self.data = bytearray()
        self.demand = 0  # furthest byte any reader has asked for
        self.finished = False
        self.failed = False
        self.changed = asyncio.Condition()
        self.task = asyncio.create_task(self.run())

    async def read(self, start, stop):
        position = start
        started = time.time()
        try:
            while position < stop:
                async with self.changed:
                    self.demand = max(self.demand, position)
                    self.changed.notify_all()
                    await self.changed.wait_for(lambda: len(self.data) > position or self.finished or self.failed)
                if self.failed:
                    raise RuntimeError(f"synthesis failed for {self.article['id']}")
                end = min(stop, position + 65536)
                if position < len(self.data):
                    piece = bytes(self.data[position : min(end, len(self.data))])
                else:
                    offset = (position - len(self.data)) % FRAME_BYTES
                    piece = (self.silent_frame * ((end - position) // FRAME_BYTES + 2))[offset : offset + end - position]
                yield piece
                position += len(piece)
        finally:
            log.info("%s served bytes %d-%d (%.0f s of audio) in %.0f s", self.article["id"], start, position,
                     (position - start) / BYTES_PER_SECOND, time.time() - started)

    async def append(self, piece):
        async with self.changed:
            self.data += piece
            self.changed.notify_all()

    async def fail(self):
        log.exception("synthesis failed for %s", self.article["id"])
        async with self.changed:
            self.failed = True
            self.changed.notify_all()

    async def run(self):
        started = time.time()
        if "text" not in self.article:
            try:
                self.article["text"] = await substack.post_text(self.http, self.article)
            except Exception:
                await self.fail()
                raise
            article_path(self.article["id"]).write_text(json.dumps(self.article))
        texts = tts.chunks(self.article["text"])
        chunks = [ChunkAudio() for _ in texts]
        folder = articles.chunk_dir(self.article["id"])
        folder.mkdir(parents=True, exist_ok=True)
        slots = asyncio.Semaphore(PARALLEL_REQUESTS)

        async def produce(i):
            try:
                for attempt, delay in enumerate((0, *RETRY_DELAYS)):
                    await asyncio.sleep(delay)
                    try:
                        async for pcm in tts.stream(self.http, texts[i], "en-US", tts.VOICE):
                            await chunks[i].update(pcm)
                        break
                    except Exception as error:
                        if attempt == len(RETRY_DELAYS):
                            raise
                        log.warning("%s chunk %d attempt %d failed, retrying: %r", self.article["id"], i, attempt + 1, error)
                        await chunks[i].update(restart=True)
                # Saves exactly the whole samples the encoder reads, so a restarted reading encodes the same bytes.
                (folder / f"{i}.pcm").write_bytes(chunks[i].pcm[: len(chunks[i].pcm) & ~1])
                await chunks[i].update(done=True)
            except Exception as error:
                await chunks[i].update(error=error)
            finally:
                slots.release()

        async def schedule():
            try:
                for i in range(len(texts)):
                    saved = folder / f"{i}.pcm"
                    if saved.exists():
                        await chunks[i].update(saved.read_bytes(), done=True)
                        continue
                    await slots.acquire()
                    async with self.changed:
                        await self.changed.wait_for(lambda: len(self.data) - self.demand < LEAD_SECONDS * BYTES_PER_SECOND
                                                    or len(self.data) >= self.size)
                    producers.append(asyncio.create_task(produce(i)))
            except Exception as error:
                for chunk in chunks:
                    if not chunk.done:
                        await chunk.update(error=error)

        producers = []
        scheduler = asyncio.create_task(schedule())
        try:
            encoder = await asyncio.create_subprocess_exec(
                *ffmpeg_args("-f", "s16le", "-ar", "24000", "-ac", "1", "-i", "pipe:0"),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
            collect = asyncio.create_task(self.collect(encoder.stdout))
            for i, chunk in enumerate(chunks):
                if i:
                    encoder.stdin.write(bytes(int(PCM_BYTES_PER_SECOND * CHUNK_GAP_SECONDS) // 2 * 2))
                while (pcm := await chunk.take()) is not None:
                    encoder.stdin.write(pcm)
                    await encoder.stdin.drain()
            encoder.stdin.close()
            await collect
            if await encoder.wait():
                raise RuntimeError("ffmpeg failed")
            audio_path(self.article["id"]).write_bytes(self.data)
            shutil.rmtree(folder)
            if len(self.data) > self.size:
                log.warning("%s ran %d bytes past its estimate; its first listen was cut off", self.article["id"], len(self.data) - self.size)
            async with self.changed:
                self.finished = True
                self.changed.notify_all()
            log.info("read %s with %s: %.0f s of audio in %.0f s", self.article["id"], tts.READER, len(self.data) / BYTES_PER_SECOND, time.time() - started)
        except Exception:
            await self.fail()
            raise
        finally:
            for task in (scheduler, *producers):
                task.cancel()

    async def collect(self, stdout):
        while piece := await stdout.read(FRAME_BYTES * 16):
            await self.append(piece)


def feed_xml(base, channel, listings, substack_image, substack_episodes):
    """`substack_episodes` holds the enclosures of Substack crossposts by article id, played in place of reading
    the article aloud; `substack_image` is their artwork, which blogs often lack or keep to a small icon."""
    items = [{"title": a["title"], "notes": a["notes"], "link": a["url"], "guid": a["id"], "published": a["published"],
              **(substack_episodes.get(a["id"]) or articles.enclosure(a, f"{base}/{TOKEN}/audio"))}
             for a in listings]
    # WordPress.com feeds link a 32-pixel copy of the blog's icon, or WordPress's own logo if it has none.
    icon = channel.get("image", {}).get("href", "").split("?w=")[0]
    image = substack_image or (icon if not icon.endswith("wp.com/i/webclip.png") else None)
    link = channel.get("link", base)
    title = channel["title"].strip("*") or urlsplit(link).hostname  # some titles are in Markdown emphasis
    return podcast.feed_xml(base, private=True, title=title, link=link, description=channel.get("subtitle", ""),
                            author=channel.get("author", title), image=image, items=items)


def rss(request, xml):
    """A feed, compressed if the client accepts that, or a 304 if the client has this version: Pocket Casts fetches
    each one many times a day."""
    body = xml.encode()
    etag = f'W/"{hashlib.sha256(body).hexdigest()[:16]}"'
    headers = {"Vary": "Accept-Encoding", "ETag": etag}
    if etag in request.headers.get("if-none-match", ""):
        return Response(status_code=304, headers=headers)
    if "gzip" in request.headers.get("accept-encoding", ""):
        body = gzip.compress(body, 6)
        headers["Content-Encoding"] = "gzip"
    return Response(body, media_type="application/rss+xml", headers=headers)


def check_token(request):
    if request.path_params["token"] != TOKEN:
        raise HTTPException(404)


async def feed(request):
    check_token(request)
    state = request.app.state
    base = f"https://{request.url.netloc}"
    mailbox = request.query_params.get("money_stuff")
    channel, listings = await state.library.recent(state.http, request.query_params["url"], mailbox)
    if mailbox:
        channel = {**channel, "title": money_stuff.TITLE, "image": {"href": money_stuff.ARTWORK}}
    publication = request.query_params.get("substack")
    image, episodes = await substack.crossposts(state.http, STORE / "substack", publication, base, listings) if publication else (None, {})
    return rss(request, feed_xml(base, channel, listings, image, episodes))


async def import_archive(request):
    """Adds a blog's older posts to its RSS feed; see Library.import_archive."""
    check_token(request)
    state = request.app.state
    since = request.query_params.get("since")
    added = await state.library.import_archive(state.http, request.query_params["url"], request.query_params["archive"],
                                               timegm(datetime.date.fromisoformat(since).timetuple()) if since else 0)
    return Response(f"added {added} articles\n")


def read_aloud_audio(request):
    """The audio URL base of a Substack or LessWrong feed's read-aloud episodes, and whether the feed is private,
    that is, requested with the token."""
    if "token" not in request.path_params:
        return f"https://{request.url.netloc}/audio", False
    check_token(request)
    return f"https://{request.url.netloc}/{TOKEN}/audio", True


async def substack_feed(request):
    source = request.path_params["source"]
    article_audio_base, private = read_aloud_audio(request)
    if private and source in substack.MOVED:
        return RedirectResponse(f"https://{request.url.netloc}/substack/{source}/feed.xml", 301)
    xml = await substack.feed_xml(request.app.state.http, STORE / "substack", source, f"https://{request.url.netloc}", article_audio_base, private)
    return rss(request, xml)


async def substack_podcast(request):
    """Redirects to a Substack podcast upload; see substack.episode_audio_url."""
    query = f"?{request.url.query}" if request.url.query else ""
    return RedirectResponse(f"https://api.substack.com/api/v1/audio/upload/{request.path_params['upload']}/src{query}", 307)


async def tokenless_audio(request):
    """Public feeds don't read posts aloud; their episodes play a short recording that says so."""
    return FileResponse("no-audio.mp3", media_type="audio/mpeg")


async def lesswrong_feed(request):
    xml = await lesswrong.feed_xml(request.app.state.http, STORE / "lesswrong", request.path_params["slug"], f"https://{request.url.netloc}", *read_aloud_audio(request))
    return rss(request, xml)


def readings_feed(request):
    """The podcast of the readings add_reading.py published, newest first."""
    check_token(request)
    readings = sorted((json.loads(path.read_text()) for path in (STORE / "readings").glob("*.json")), key=lambda r: r["published"], reverse=True)
    base = f"https://{request.url.netloc}/{TOKEN}/readings"
    items = [{**r, "guid": f"reading-{r['id']}", "link": r["link"] or f"{base}/{r['id']}.pdf", "url": f"{base}/{r['id']}.mp3"} for r in readings]
    return rss(request, podcast.feed_xml(f"https://{request.url.netloc}", private=True, title="Adrian's Readings", link=f"{base}/feed.xml", description="Pages and PDFs picked by hand, read aloud.",
                                     author="Articlecast", image=None, items=items))


def cover(request):
    """The cover of a podcast whose source has no artwork. Public, as public feeds have covers too."""
    title = request.path_params["title"]
    if len(title) > 200:
        raise HTTPException(404)
    return Response(artwork.cover(title), media_type="image/png", headers={"Cache-Control": "public, max-age=604800"})


def reading_file(request):
    """A reading's finished audio, or the PDF of one that was uploaded."""
    check_token(request)
    name = f"{request.path_params['id']}.{request.path_params['type']}"
    path = STORE / "readings" / name
    if not re.fullmatch(r"[0-9a-f]{16}\.(mp3|pdf)", name) or not path.exists():
        raise HTTPException(404)
    return FileResponse(path)


def byte_range(header, size):
    """Parses a single-range `bytes=` header into a half-open [start, stop) range."""
    if not header:
        return 0, size
    first, _, last = header.removeprefix("bytes=").split(",")[0].strip().partition("-")
    if not first:
        return max(0, size - int(last)), size
    return int(first), min(int(last) + 1, size) if last else size


async def audio(request):
    check_token(request)
    article_id = request.path_params["id"]
    user_agent = request.headers.get("user-agent", "")
    range_header = request.headers.get("range")
    log.info("%s %s range=%s ua=%r", request.method, article_id, range_header, user_agent)
    path = audio_path(article_id)
    if path.exists():
        return FileResponse(path, media_type="audio/mpeg")
    if not article_path(article_id).exists():
        raise HTTPException(404)
    article = json.loads(article_path(article_id).read_text())
    syntheses = request.app.state.syntheses
    synthesis = syntheses.get(article_id)
    if request.method == "GET" and synthesis is None:
        if user_agent not in SYNTHESIS_USER_AGENTS:
            log.warning("refused synthesis of %s for %r", article_id, user_agent)
            raise HTTPException(403)
        synthesis = syntheses[article_id] = Synthesis(article, request.app.state.silent_frame, request.app.state.http)
        # A finished reading is served from its file and a failed one starts afresh, so neither keeps its audio
        # in memory past the readers still streaming it.
        synthesis.task.add_done_callback(lambda _: syntheses.pop(article_id))
    size = article["size"]
    start, stop = byte_range(range_header, size)
    if not 0 <= start < stop:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
    headers = {"Content-Length": str(stop - start), "Accept-Ranges": "bytes"}
    if range_header:
        headers["Content-Range"] = f"bytes {start}-{stop - 1}/{size}"
    status = 206 if range_header else 200
    if request.method == "HEAD":
        return Response(status_code=status, headers=headers, media_type="audio/mpeg")
    return StreamingResponse(synthesis.read(start, stop), status_code=status, headers=headers, media_type="audio/mpeg")


@contextlib.asynccontextmanager
async def lifespan(app):
    (STORE / "articles").mkdir(parents=True, exist_ok=True)
    (STORE / "audio" / tts.READER).mkdir(parents=True, exist_ok=True)
    (STORE / "feeds").mkdir(parents=True, exist_ok=True)
    (STORE / "substack" / "notes").mkdir(parents=True, exist_ok=True)
    (STORE / "lesswrong").mkdir(parents=True, exist_ok=True)
    (STORE / "readings").mkdir(parents=True, exist_ok=True)
    app.state.silent_frame = await encode_silent_frame()
    app.state.library = Library()
    app.state.syntheses = {}
    # Redirects keep their URLs as sent: requoting them breaks the signatures of signed CDN URLs.
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30), requote_redirect_url=False,
                                     headers={"User-Agent": "Mozilla/5.0 (compatible; Articlecast)"}) as http:
        app.state.http = http
        yield


logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
app = Starlette(lifespan=lifespan, routes=[
    Route("/{token}/rss/feed.xml", feed),
    Route("/{token}/rss/import", import_archive, methods=["POST"]),
    Route("/{token}/readings/feed.xml", readings_feed),
    Route("/{token}/readings/{id}.{type}", reading_file, methods=["GET", "HEAD"]),
    Route("/{token}/audio/{id}.mp3", audio, methods=["GET", "HEAD"]),
    Route("/substack/{source}/feed.xml", substack_feed),
    Route("/{token}/substack/{source}/feed.xml", substack_feed),
    Route("/artwork/{title:path}.png", cover, methods=["GET", "HEAD"]),
    Route("/audio/{id}.mp3", tokenless_audio, methods=["GET", "HEAD"]),
    Route("/substack/podcast/{upload:uuid}.mp3", substack_podcast, methods=["GET", "HEAD"]),
    Route("/lesswrong/{slug}/feed.xml", lesswrong_feed),
    Route("/{token}/lesswrong/{slug}/feed.xml", lesswrong_feed),
])

"""Adds web pages and PDFs to the Adrian's Readings podcast, with each image shown as chapter artwork while its
part of the text is read.

    uv run add_reading.py extract <link or PDF path> <folder>
    uv run add_reading.py publish <link or PDF path> <folder>

`extract` writes the folder's reading.md and images, to check and correct before `publish` reads them aloud, and for
a PDF, changes.txt, the text it left out or reworded.
reading.md holds the title on its first line, then a paragraph or heading per line, in plain text. A line
`![Caption](file.jpg)` shows that image, under that chapter title, from the next paragraph until the next image.

A PDF's words come from the PDF itself, or from OCR for a scanned page. Claude Sonnet, through the Claude Code CLI,
picks the blocks of text to read, rewords notation that can't be read as written, and finds the figures. Footnotes
that do more than cite sources are read after the sentence they belong to. `publish` uses the voice,
keys and bucket of the deployed Cloud Run service, through gcloud, and keeps the audio of each request in the
folder, so publishing again after an edit or a failure only reads what changed.
"""

import asyncio
import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urljoin

import aiohttp
import lxml.html
import pymupdf
from mutagen.id3 import APIC, CHAP, CTOC, ID3, TIT2, CTOCFlags
from PIL import Image, ImageOps

import pages

GCLOUD = shutil.which("gcloud") or str(Path.home() / ".local/google-cloud-sdk/bin/gcloud")
PAGES_PER_REQUEST = 5
PAGE_PIXELS = 1400  # longest side of the page images Sonnet sees
FIGURE_SCALE = 2  # figures are cropped from pages rendered this many times larger
FIGURE_MARGIN = 8  # page image pixels kept around each figure
ARTWORK_PIXELS = 960  # Pocket Casts scales chapter artwork down to this
MIN_IMAGE_PIXELS = 100  # smaller images on web pages are icons
SCAN_CHARACTERS = 300  # a page that is mostly an image and has less text than this is a scan, perhaps stamped
IMAGE = re.compile(r"!\[(.*?)\]\((\S+?)\)")
# Trafilatura puts links with spaces or parentheses in angle brackets.
EXTRACTED_IMAGE = re.compile(r"!\[(.*?)\]\((?:<(.*?)>|(\S+?))\)")
# A footnote's mark in the text is the character this far past its block number, in a private-use plane.
MARK_BASE = 0xF0000
MARK = "[\U000F0000-\U000FFFFD]"
PCM_BYTES_PER_SECOND = 48000
PARALLEL_REQUESTS = 3

SELECT = """You prepare documents to be read aloud. You get images of a document's pages and the text blocks a program extracted from them, each with its number. The blocks you pick are read aloud exactly as extracted.

title: the document's title, or empty if these pages don't show it.

blocks: every block of the main text and its headings, in reading order, including appendices that are prose. Leave out the title, page headers and footers, page numbers, author names and affiliations, tables of contents, tables, figure labels, captions, reference lists, acknowledgements, indexes, and front matter about the publisher, series or author. Never leave out a main text paragraph, or the part of one that continues from or onto another column or page.

kind, for each block: "heading", "text", or "footnote". Include a footnote or endnote only if it explains or adds something in sentences of its own, and swap its number and its source citations for empty strings. Leave out one that only names sources, however long. A footnote that continues in another block or page has several blocks.

marked, for a footnote's first block: the words of the main text that its marker follows, with the marker, copied exactly from the block they are in, long enough to appear only once there, such as "used the dataset2" or "failed.3". Empty for every other block.

swaps, for each block: the pieces that can't be read aloud as extracted, each copied exactly from the block, with what to read instead. Swap mathematical notation and equations for the words a reader would say, going by the page image where the extracted symbols are garbled. Swap citation markers such as "[12]" or "(Smith et al., 2020)", for an empty string, and a word with a footnote marker, such as "dataset2", for the word without it, but keep punctuation, and names that are part of the sentence. Fix text the program misread from a scan. Change nothing else.

figures: each figure, photo, chart or diagram, but not tables, equations, or decoration such as logos. Give the page number, the figure's number such as "Figure 2" (empty if it has none), its caption cut to a short title, and the box that encloses the whole figure including its axis labels, legend and subfigure labels, but not the caption or body text. Box coordinates are pixels of that page's image from its top left corner. Treat subfigures that share a caption as one figure."""


def object_list(**properties):
    return {"type": "array", "items": {"type": "object", "required": list(properties), "properties": properties}}


TEXT, NUMBER = {"type": "string"}, {"type": "integer"}
BOX = ("left", "top", "right", "bottom")
SELECTION = {"type": "object", "required": ["title", "blocks", "figures"], "properties": {
    "title": TEXT,
    "blocks": object_list(block=NUMBER, kind={"enum": ["heading", "text", "footnote"]}, marked=TEXT, swaps=object_list(extracted=TEXT, read=TEXT)),
    "figures": object_list(page=NUMBER, number=TEXT, caption=TEXT, **dict.fromkeys(BOX, NUMBER))}}

sonnet_slots = asyncio.Semaphore(4)


def joined(lines):
    """The text of a block's lines on one line."""
    text = re.sub(r"[\x00-\x08\u200b\ufeff]", "", "\n".join(line.strip() for line in lines))  # invisible layout characters
    text = re.sub(r"\xad\s*(\n|$)", r"-\1", text).replace("\xad", "")  # soft hyphens show only at a line's end
    return " ".join(re.sub(r"(?<=\w)-\n(?=[a-z])", "", text).split())


def continued(text, rest):
    """`text` and the `rest` of it from the next block, rejoining a word hyphenated between them."""
    return text[:-1] + rest if re.search(r"\w-$", text) and rest[0].islower() else f"{text} {rest}"


def starts_footnote(spans):
    number = re.match(r"\s*\d{1,3}(\s*)", spans[0]["text"])
    return bool(number) and ("\t" in number[1] or (spans[0]["text"].strip().isdigit() and (
        spans[0]["flags"] & pymupdf.TEXT_FONT_SUPERSCRIPT or spans[1:] and spans[1]["text"].startswith("\t"))))


def page_blocks(page):
    """The text of each block on the page, with each footnote and item of a bulleted list as a block."""
    flags = pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_LIGATURES & ~pymupdf.TEXT_PRESERVE_IMAGES
    characters = len(page.get_text().strip())
    mostly_image = any(abs(pymupdf.Rect(image["bbox"]) & page.rect) > abs(page.rect) / 2 for image in page.get_image_info())
    scanned = characters == 0 or (characters < SCAN_CHARACTERS and mostly_image)
    textpage = page.get_textpage_ocr(flags=flags, dpi=300, full=True) if scanned else page.get_textpage(flags=flags)
    texts = []
    for block in page.get_text("dict", textpage=textpage)["blocks"]:
        parts = [[]]
        for spans in (line["spans"] for line in block.get("lines", []) if line["spans"]):
            if starts_footnote(spans):
                parts.append([])
            parts[-1].append("".join(span["text"] for span in spans))
        texts += [item.strip() for part in parts for item in re.split(r"(?=•)", joined(part))]
    return [text for text in texts if text not in ("", "•")]


def page_scale(page):
    return PAGE_PIXELS / max(page.rect.width, page.rect.height)


async def select(document, blocks, first_page):
    """Sonnet's choice of the text and figures of the pages from `first_page` on. `blocks` maps the number of each
    of the document's blocks to its page number and text. The CLI's `sonnet` alias names the newest Sonnet."""
    content = []
    for number in range(first_page, min(first_page + PAGES_PER_REQUEST, len(document) + 1)):
        page = document[number - 1]
        image = page.get_pixmap(matrix=pymupdf.Matrix(page_scale(page), page_scale(page)))
        listed = "\n".join(f"{i}: {text}" for i, (on_page, text) in blocks.items() if on_page == number)
        content += [{"type": "text", "text": f"Page {number}, {image.width} by {image.height} pixels:"},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(image.tobytes("png")).decode()}},
                    {"type": "text", "text": f"Blocks of page {number}:\n{listed}"}]
    message = {"type": "user", "message": {"role": "user", "content": content}}
    async with sonnet_slots:
        process = await asyncio.create_subprocess_exec(
            "claude", "-p", "--safe-mode", "--model", "sonnet", "--tools", "", "--no-session-persistence", "--system-prompt", SELECT,
            "--json-schema", json.dumps(SELECTION), "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        output, errors = await process.communicate(json.dumps(message).encode() + b"\n")
    if not output:
        raise RuntimeError(f"claude failed: {errors.decode()}")
    result = json.loads(output.splitlines()[-1])
    if "structured_output" not in result:
        raise RuntimeError(f"Sonnet failed on the pages from {first_page}: {result}")
    return result["structured_output"]


def place(lines, images):
    """Inserts each image, given as its wanted line index and its Markdown, before a line of its own, at or near the
    wanted one, in order. The title on line 0 stays first, and images beyond the number of lines are left out."""
    images = sorted(images, key=lambda image: image[0])
    for _, markdown in images[len(lines) - 1 :]:
        print(f"left out for lack of text to show it with: {markdown}")
    images = images[: len(lines) - 1]
    slots, last = [], 0
    for wanted, _ in images:
        last = max(wanted, last + 1)
        slots.append(last)
    limit = len(lines) - 1
    for i in reversed(range(len(slots))):
        slots[i] = min(slots[i], limit)
        limit = slots[i] - 1
    placed = dict(zip(slots, (markdown for _, markdown in images)))
    return [part for i, line in enumerate(lines) for part in ((placed[i], line) if i in placed else (line,))]


def swap_text(text, extracted, read):
    """`text` with `extracted` read as `read`, or None if it isn't there, only as part of other words or numbers, or
    is a number found more than once."""
    pattern = r"(?<!\w)" * extracted[:1].isalnum() + re.escape(extracted) + r"(?!\w)" * extracted[-1:].isalnum()
    found = len(re.findall(pattern, text)) if extracted else 0
    if not read and (marker := re.fullmatch(r"\s*\d+([.,;:])\s*", extracted)):
        read = marker[1] + " "  # punctuation after a footnote number belongs to the sentence
    return None if not found or (found > 1 and extracted.isdigit()) else re.sub(pattern, lambda _: read, text)


def insert_notes(line, notes):
    """Puts each footnote after the sentence its mark is in or follows."""
    for mark in reversed(list(re.finditer(MARK, line))):
        before, after = line[: mark.start()], line[mark.end() :]
        note = notes.get(ord(mark[0]) - MARK_BASE)
        if note is None:  # only citations, so nothing is left to read
            line = before + after
            continue
        if not re.search(rf"[.!?][\"”’)]*{MARK}*$", before):
            # Marks inside the rest of the sentence stay in it.
            sentence = re.match(rf"(?s).*?[.!?][\"”’)]*(?=\s|{MARK}|$)", after)
            before, after = before + (sentence[0] if sentence else after), after[len(sentence[0]) :] if sentence else ""
        line = f"{before} Footnote: {re.sub(r'(?<![.!?])$', '.', note)} End of footnote. {after.strip()}".strip()
    return line


async def extract_pdf(pdf, folder):
    document = pymupdf.open(stream=pdf, filetype="pdf")
    blocks = dict(enumerate(((page.number + 1, text) for page in document for text in page_blocks(page)), 1))
    selections = await asyncio.gather(*(select(document, blocks, first) for first in range(1, len(document) + 1, PAGES_PER_REQUEST)))

    title = next((selection["title"] for selection in selections if selection["title"]), "Untitled")
    lines, line_pages, changes, read, after_text = [title], [0], [], set(), False
    choices = [choice for selection in selections for choice in selection["blocks"]]
    notes, note = {}, None
    marks = {}  # block number -> the marked words and block number of each of its footnotes
    for choice in choices:
        if choice["kind"] == "footnote" and choice["marked"]:
            page = blocks[choice["block"]][0]
            places = [c["block"] for c in choices if c["kind"] != "footnote" and abs(blocks[c["block"]][0] - page) <= 1 and choice["marked"] in blocks[c["block"]][1]]
            if places:
                marks.setdefault(min(places, key=lambda block: abs(blocks[block][0] - page)), []).append((choice["marked"], choice["block"]))
            else:
                changes.append(f"page {page}, footnote left out, its mark not found: {choice['marked']}")
    for choice in choices:
        page, text = blocks[choice["block"]]
        # From the last to the first, so each position still holds.
        for position, number in sorted(((text.index(marked) + len(marked), number) for marked, number in marks.get(choice["block"], [])), reverse=True):
            text = text[:position] + chr(MARK_BASE + number) + text[position:]
        read.add(choice["block"])
        for swap in sorted(choice["swaps"], key=lambda swap: -len(swap["extracted"])):  # "√dk" before "dk"
            swapped = swap_text(text, swap["extracted"], swap["read"])
            changes.append(f"page {page}, {'could not read' if swapped is None else 'read'} as {swap['read']!r}: {swap['extracted']}")
            text = text if swapped is None else swapped
        text = " ".join(text.split())
        if not text:
            continue
        if choice["kind"] == "footnote":
            if choice["marked"]:
                note = choice["block"]
            elif note is None or re.match(r"\d{1,3}\s", blocks[choice["block"]][1]):
                changes.append(f"page {page}, footnote left out, its mark not given: {text}")
                continue
            notes[note] = continued(notes[note], text) if note in notes else text
            continue
        # Text that doesn't end a sentence continues in the next block, past a column, page or equation.
        if after_text and choice["kind"] == "text" and not re.search(rf"[.!?:][\"”’)]*{MARK}*$", lines[-1]) and not re.match(r"[-•*]\s", text):
            lines[-1] = continued(lines[-1], text)
        else:
            lines.append(text)
            line_pages.append(page)
        lines[-1] = re.sub(r"\s+([.,;:)])", r"\1", lines[-1])
        after_text = choice["kind"] == "text"
    changes += [f"page {page}, left out: {text}" for number, (page, text) in blocks.items() if number not in read]

    lines = [insert_notes(line, notes) for line in lines]
    if len(lines) == 1:
        raise SystemExit("found no main text in the PDF")

    images = []
    for count, figure in enumerate((figure for selection in selections for figure in selection["figures"]), 1):
        page = document[figure["page"] - 1]
        scale = page_scale(page)
        box = pymupdf.Rect(*(figure[side] for side in BOX)) + (-FIGURE_MARGIN, -FIGURE_MARGIN, FIGURE_MARGIN, FIGURE_MARGIN)
        name = f"figure-{count}.jpg"
        page.get_pixmap(matrix=pymupdf.Matrix(scale * FIGURE_SCALE, scale * FIGURE_SCALE), clip=box / scale).save(folder / name)
        caption = f"{figure['number']}: {figure['caption']}" if figure["number"] else figure["caption"]
        # A figure goes before the paragraph that first mentions it, or if none does, the text nearest to its page.
        wanted = min(range(1, len(lines)), key=lambda i: abs(line_pages[i] - figure["page"]))
        mentions = []
        if figure["number"]:
            mention = re.compile(rf"\bFig(ure|s?\.)\s*{re.escape(figure['number'].split()[-1])}(?!\.?\d)", re.IGNORECASE)
            mentions = [i for i, line in enumerate(lines) if i and mention.search(line)]
        if not mentions and abs(line_pages[wanted] - figure["page"]) > 1:
            changes.append(f"page {figure['page']}, left out {name}, far from any text: {caption}")
            continue
        images.append((mentions[0] if mentions else wanted, f"![{caption.replace('[', '(').replace(']', ')')}]({name})"))
    (folder / "changes.txt").write_text("\n".join(changes) + "\n")
    print(f"{len(changes)} changes to check: {folder / 'changes.txt'}")
    return place(lines, images)


async def extract_page(http, html, url, folder):
    root = lxml.html.fromstring(html)
    captions = {urljoin(url, image.get("src", "")): " ".join(caption.text_content().split())
                for figure in root.iter("figure") for caption in figure.iter("figcaption") for image in figure.iter("img")}
    for mark in [sup for sup in root.iter("sup") if re.fullmatch(r"\[.+\]", sup.text_content().strip())]:
        mark.drop_tree()  # a citation
    document = pages.extract(root, url, images=True)
    lines, images = [document.title or url], []
    for line in document.text.split("\n"):
        text = EXTRACTED_IMAGE.sub("", line).strip()
        if text and text != lines[0]:
            lines.append(text)
        for alt, bracketed, plain in EXTRACTED_IMAGE.findall(line):
            link = urljoin(url, bracketed or plain)
            name = f"image-{len(images) + 1}.jpg"
            try:
                async with http.get(link) as response:
                    response.raise_for_status()
                    image = Image.open(io.BytesIO(await response.read())).convert("RGBA")
            except (aiohttp.ClientError, TimeoutError, OSError, Image.DecompressionBombError) as error:
                print(f"left out image {link}: {error!r}")
                continue
            if min(image.size) < MIN_IMAGE_PIXELS:
                continue
            # Transparent images are drawn for a light page.
            Image.alpha_composite(Image.new("RGBA", image.size, "white"), image).convert("RGB").save(folder / name, quality=90)
            # The image belongs to the text it follows, so it shows from the next paragraph read.
            images.append((len(lines), f"![{(captions.get(link) or alt).replace('[', '(').replace(']', ')')}]({name})"))
    return place(lines, images)


async def extract(source, folder):
    folder.mkdir(parents=True, exist_ok=True)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60), headers={"User-Agent": "Articlecast/1.0"}) as http:
        if is_link(source):
            async with http.get(source) as response:
                response.raise_for_status()
                body = await response.read()
                url, encoding = str(response.url), response.get_encoding()
        else:
            body = Path(source).read_bytes()
        if body.startswith(b"%PDF"):
            lines = await extract_pdf(body, folder)
        elif is_link(source):
            lines = await extract_page(http, body.decode(encoding, "replace"), url, folder)
        else:
            raise SystemExit(f"{source} is not a PDF")
    (folder / "reading.md").write_text("\n".join(lines) + "\n")
    words = sum(len(line.split()) for line in lines if not IMAGE.fullmatch(line))
    print(f"{lines[0]}\n{words} words, {sum(bool(IMAGE.fullmatch(line)) for line in lines)} images: {folder / 'reading.md'}")


def is_link(source):
    return source.startswith(("http://", "https://"))


def gcloud(*args):
    return subprocess.run([GCLOUD, *args], check=True, stdout=subprocess.PIPE, text=True).stdout


def load_service():
    """Sets this process's environment to the deployed service's, and returns its bucket."""
    service = json.loads(gcloud("run", "services", "describe", "articlecast", "--region", "us-west1", "--format", "json"))
    spec = service["spec"]["template"]["spec"]
    for variable in spec["containers"][0]["env"]:
        if "value" in variable:
            os.environ[variable["name"]] = variable["value"]
        else:
            secret = variable["valueFrom"]["secretKeyRef"]
            os.environ[variable["name"]] = gcloud("secrets", "versions", "access", secret["key"], "--secret", secret["name"])
    return spec["volumes"][0]["csi"]["volumeAttributes"]["bucketName"]


def sections(lines, folder):
    """Splits a reading into chapters, each a title, an image path or None, and text."""
    chapters = [(lines[0], None, [lines[0]])]
    for line in lines[1:]:
        if image := IMAGE.fullmatch(line):
            chapters.append((image[1] or lines[0], folder / image[2], []))
        elif "![" in line:
            raise SystemExit(f"an image must be alone on its line, without spaces in its file name: {line}")
        else:
            chapters[-1][2].append(line)
    for title, image, text in chapters:
        if not text:
            raise SystemExit(f"{image.name} has no text before the next image; move or remove it")
        if image and not image.exists():
            raise SystemExit(f"{image} is missing")
    return [(title, image, "\n".join(text)) for title, image, text in chapters]


def artwork(path):
    """The image on a white square, so the player shows all of it."""
    with Image.open(path) as image:
        square = ImageOps.pad(image.convert("RGB"), (ARTWORK_PIXELS, ARTWORK_PIXELS), color="white")
    jpeg = io.BytesIO()
    square.save(jpeg, "JPEG", quality=85)
    return jpeg.getvalue()


def tag(mp3, title, chapters):
    """Writes the chapters, each a title, an image path or None, and start and end milliseconds, as ID3v2.3: Pocket
    Casts misreads the sizes inside ID3v2.4 chapters."""
    tags = ID3()
    tags.add(TIT2(encoding=1, text=title))
    tags.add(CTOC(element_id="toc", flags=CTOCFlags.TOP_LEVEL | CTOCFlags.ORDERED, child_element_ids=[f"chapter{i}" for i in range(len(chapters))], sub_frames=[]))
    for i, (chapter_title, image, start, end) in enumerate(chapters):
        frames = [TIT2(encoding=1, text=chapter_title)]
        if image:
            frames.append(APIC(encoding=0, mime="image/jpeg", type=0, desc="", data=artwork(image)))
        tags.add(CHAP(element_id=f"chapter{i}", start_time=start, end_time=end, sub_frames=frames))
    tags.save(mp3, v2_version=3)


async def publish(source, folder):
    bucket = load_service()
    # These read the service's environment when imported.
    import articles
    import tts

    lines = [line.strip() for line in (folder / "reading.md").read_text().split("\n") if line.strip()]
    title = lines[0]
    chapters = sections(lines, folder)
    audio = folder / "audio"
    audio.mkdir(exist_ok=True)
    slots = asyncio.Semaphore(PARALLEL_REQUESTS)

    async def read_aloud(http, text):
        """The file holding the PCM of `text`."""
        path = audio / f"{hashlib.sha1(f'{tts.READER}\n{text}'.encode()).hexdigest()}.pcm"
        async with slots:
            for delay in (1, 3, 8, None):
                if path.exists():
                    break
                try:
                    pcm = b"".join([piece async for piece in tts.stream(http, text, "en-US", tts.VOICE)])
                    path.write_bytes(pcm[: len(pcm) & ~1])
                except Exception as error:
                    if delay is None:
                        raise
                    print(f"retrying a request: {error!r}")
                    await asyncio.sleep(delay)
        return path

    async with aiohttp.ClientSession() as http:
        recordings = await asyncio.gather(*(asyncio.gather(*(read_aloud(http, chunk) for chunk in tts.chunks(text))) for _, _, text in chapters))
    mp3 = folder / "reading.mp3"
    encoder = subprocess.Popen(["ffmpeg", "-y", "-loglevel", "error", "-f", "s16le", "-ar", "24000", "-ac", "1", "-i", "pipe:0", "-c:a", "libmp3lame", "-b:a", "64k",
                                "-write_xing", "0", "-id3v2_version", "0", mp3], stdin=subprocess.PIPE)
    position, timed = 0, []
    for (chapter_title, image, _), paths in zip(chapters, recordings):
        start = position
        for path in paths:
            pcm = path.read_bytes() + bytes(PCM_BYTES_PER_SECOND * 2 // 5)  # a 0.4 s pause after each request
            encoder.stdin.write(pcm)
            position += len(pcm)
        timed.append((chapter_title, image, start * 1000 // PCM_BYTES_PER_SECOND, position * 1000 // PCM_BYTES_PER_SECOND))
    encoder.stdin.close()
    if encoder.wait():
        raise RuntimeError("ffmpeg failed")
    tag(mp3, title, timed)

    reading_id = articles.article_id(source) if is_link(source) else hashlib.sha1(Path(source).read_bytes()).hexdigest()[:16]
    record = {"id": reading_id, "title": title, "link": source if is_link(source) else None, "published": time.time(), "size": mp3.stat().st_size,
              "duration": position // PCM_BYTES_PER_SECOND, "description": articles.opening("\n".join(line for line in lines[1:] if not IMAGE.fullmatch(line)))}
    (folder / "reading.json").write_text(json.dumps(record))
    store = f"gs://{bucket}/readings/{reading_id}"
    gcloud("storage", "cp", str(mp3), f"{store}.mp3")
    if not is_link(source):
        gcloud("storage", "cp", source, f"{store}.pdf")
    gcloud("storage", "cp", str(folder / "reading.json"), f"{store}.json")  # last, since it lists the episode in the feed
    print(f"published {title!r}: {position / PCM_BYTES_PER_SECOND / 60:.0f} minutes, {len(timed) - 1} images")


if len(sys.argv) != 4 or sys.argv[1] not in ("extract", "publish"):
    raise SystemExit(__doc__)
asyncio.run({"extract": extract, "publish": publish}[sys.argv[1]](sys.argv[2], Path(sys.argv[3])))

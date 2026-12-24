"""The server's text-to-speech model and voice, how text is split into requests, and each provider's
streaming call. Every provider returns 24 kHz 16-bit mono PCM.

The models and voices match the read-aloud in Adrian's T3 Code fork (apps/mobile/src/lib/speechSettings.ts).
"""

import logging
import os
import re
import time
from datetime import UTC, datetime

import aiohttp
from xml.sax.saxutils import escape

from google import genai
from google.genai import types

GEMINI_VOICES = (
    "Kore", "Zephyr", "Puck", "Charon", "Fenrir", "Leda", "Orus", "Aoede", "Callirrhoe", "Autonoe", "Enceladus",
    "Iapetus", "Umbriel", "Algieba", "Despina", "Erinome", "Algenib", "Rasalgethi", "Laomedeia", "Achernar",
    "Alnilam", "Schedar", "Gacrux", "Pulcherrima", "Achird", "Zubenelgenubi", "Vindemiatrix", "Sadachbia",
    "Sadaltager", "Sulafat",
)
# MAI voices are named with their locale. A voice reads text in another language with its own accent,
# so fr-FR-Marc reading en-US text gives French-accented English.
MAI_VOICES = ("en-US-Harper", "en-US-Olivia", "en-US-Iris", "en-US-Ethan", "en-US-Grant", "en-US-Jasper", "en-US-Sage",
              "fr-FR-Marc", "fr-FR-Soleil", "fr-FR-Grant", "fr-FR-Harper")
# Each model's voices and typical reading pace in words per minute. MAI-Voice-2.1-Flash read 62
# articles at 151 words per minute (115 to 181); MAI-Voice-2.1 is assumed to match it.
MODELS = {
    "gemini-3.8-flash-tts": (GEMINI_VOICES, 170),
    "gemini-3.8-flash-lite-tts": (GEMINI_VOICES, 170),
    "MAI-Voice-2.1": (MAI_VOICES, 150),
    "MAI-Voice-2.1-Flash": (MAI_VOICES, 150),
}
MAX_CHUNK_CHARS = 2000  # characters per request
# Azure Speech region, near the Cloud Run region; MAI voices run only in some regions, and a key works only in its own.
AZURE_REGION = "westus2"

MODEL = os.environ["TTS_MODEL"]
VOICE = os.environ["TTS_VOICE"]
if MODEL not in MODELS:
    raise ValueError(f"TTS_MODEL {MODEL!r} is not one of {', '.join(MODELS)}")
VOICES, WORDS_PER_MINUTE = MODELS[MODEL]
if VOICE not in VOICES:
    raise ValueError(f"TTS_VOICE {VOICE!r} is not a {MODEL} voice: {', '.join(VOICES)}")
# Names this model and voice's saved audio, so changing either reads articles afresh.
READER = f"{MODEL}/{VOICE}"
if MODEL.startswith("MAI-"):
    # MAI requests go to a free-tier (F0) resource first, and to a standard (S0) one when F0 refuses.
    AZURE_SPEECH_FREE_KEY = os.environ["AZURE_SPEECH_FREE_KEY"]
    AZURE_SPEECH_KEY = os.environ["AZURE_SPEECH_KEY"]
else:
    gemini = genai.Client(api_key=os.environ["GEMINI_API_KEY"])

log = logging.getLogger("articlecast")
# When F0's monthly quota runs out, requests skip it until this time.
free_quota_resets = 0.0


def next_second_of_month():
    """F0's quota refills at the start of the resource's billing cycle, usually the 1st, at a time Azure doesn't
    document. The next 2nd at 00:00 UTC is past the 1st in every time zone, so an early retry can't skip a month."""
    now = datetime.now(UTC)
    second = datetime(now.year, now.month, 2, tzinfo=UTC)
    return (second if second > now else datetime(now.year + now.month // 12, now.month % 12 + 1, 2, tzinfo=UTC)).timestamp()

SENTENCE_END = re.compile(r"(?:(?<=[.!?…])|(?<=[.!?…][\"'”’)\]]))\s+")
# Extracted text marks list items "- ", and headings end without punctuation. MAI read a heading running into a
# list item ("About not dating much\n- We had…") as a second of babble, so each paragraph is read as a sentence.
LIST_MARKER = re.compile(r"^[-*•]\s+")
# MAI also babbles for up to several seconds at some ellipses, most often ones standing alone after a sentence
# ("central bank. ... Denmark"), which mark cuts in quotations. Commas in their place read cleanly.
ELLIPSIS = r"\s*(?:…|\.(?:\s?\.){2,})"
ELLIPSIS_AFTER_PAUSE = re.compile(rf"((?:^|[.!?:;,—“‘(\[])[\"'”’)\]]*){ELLIPSIS},?")
ELLIPSIS_BETWEEN_WORDS = re.compile(rf"(?<=[\w%’”)\]]){ELLIPSIS}\s*(?=[\w“‘(\[$£€])")
PARAGRAPH_END = re.compile(r"[.!?…:;,][\"'”’)\]]*$")


def chunks(text):
    """Packs whole sentences into requests of up to MAX_CHUNK_CHARS. A paragraph break inside a request
    stays a line break; a sentence longer than a request is split between words. List markers are dropped, ellipses
    become commas or are dropped, and a paragraph without final punctuation, such as a heading, ends with a period."""
    packed, pending = [], ""

    def add(part, separator):
        nonlocal pending
        if pending and len(pending) + 1 + len(part) > MAX_CHUNK_CHARS:
            packed.append(pending)
            pending = ""
        pending = f"{pending}{separator}{part}" if pending else part

    for paragraph in text.split("\n"):
        paragraph = LIST_MARKER.sub("", paragraph.strip())
        paragraph = ELLIPSIS_AFTER_PAUSE.sub(r"\1", paragraph)
        paragraph = ELLIPSIS_BETWEEN_WORDS.sub(", ", paragraph)
        paragraph = re.sub(ELLIPSIS, "", paragraph).strip()
        if paragraph and not PARAGRAPH_END.search(paragraph):
            paragraph += "."
        separator = "\n"
        for sentence in SENTENCE_END.split(paragraph):
            if not sentence:
                continue
            pieces = [sentence] if len(sentence) <= MAX_CHUNK_CHARS else [
                word[i : i + MAX_CHUNK_CHARS] for word in sentence.split() for i in range(0, len(word), MAX_CHUNK_CHARS)]
            for piece in pieces:
                add(piece, separator)
                separator = " "
    if pending:
        packed.append(pending)
    return packed


async def stream(http, text, language, voice, style=None):
    """Yields the PCM of `text`, in the BCP 47 `language`, read aloud by `voice` as it arrives, in one of the
    voice's MAI styles ("audiobook", "softvoice", ...) when `style` is given."""
    received = 0
    async for pcm in provider_stream(http, text, language, voice, style):
        received += len(pcm)
        yield pcm
    if not received:
        raise RuntimeError(f"{MODEL} returned no audio")


async def provider_stream(http, text, language, voice, style):
    global free_quota_resets
    if MODEL.startswith("MAI-"):
        # MAI reads square brackets as delivery tags: an unknown one is dropped, starts a sentence with a 400, or
        # stalls a long request. Curly braces also lose words. Parentheses read as written. A pipe fails the
        # whole request with an empty 400; pipes mostly separate items ("Spotify | YouTube"), so read as commas.
        # The speak element's xml:lang alone does not stop a multilingual voice from reading words that
        # exist in its own language ("Prologue", "Urgent") natively; the lang element does.
        text = text.translate(str.maketrans("[]{}|", "()(),"))
        styled = f'<mstts:express-as style="{style}">{escape(text)}</mstts:express-as>' if style else escape(text)
        ssml = f'<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xmlns:mstts="http://www.w3.org/2001/mstts" xml:lang="{language}"><voice name="{voice}:{MODEL}"><lang xml:lang="{language}">{styled}</lang></voice></speak>'
        keys = [AZURE_SPEECH_KEY] if time.time() < free_quota_resets else [AZURE_SPEECH_FREE_KEY, AZURE_SPEECH_KEY]
        for key in keys:
            async with http.post(f"https://{AZURE_REGION}.tts.speech.microsoft.com/cognitiveservices/v1", data=ssml.encode(), headers={
                "Ocp-Apim-Subscription-Key": key, "Content-Type": "application/ssml+xml",
                "X-Microsoft-OutputFormat": "raw-24khz-16bit-mono-pcm"},
                # A long request streams for minutes, so only a stalled connection times out.
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=60)) as response:
                # F0 answers 429 while over its rate limit and 403 once its monthly quota is spent.
                if key == AZURE_SPEECH_FREE_KEY and response.status in (403, 429):
                    if response.status == 403:
                        free_quota_resets = time.time() + int(response.headers["Retry-After"]) if "Retry-After" in response.headers else next_second_of_month()
                    log.warning("Azure free tier refused (%d: %s); using the standard tier", response.status, await response.text())
                    continue
                if response.status != 200:
                    raise RuntimeError(f"Azure speech failed ({response.status}): {await response.text()}")
                async for pcm in response.content.iter_chunked(65536):
                    yield pcm
                return
    responses = await gemini.aio.models.generate_content_stream(model=MODEL, contents=text, config=types.GenerateContentConfig(
        response_modalities=["AUDIO"],
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice)))))
    async for response in responses:
        for part in response.candidates[0].content.parts or []:
            if part.inline_data:
                yield part.inline_data.data

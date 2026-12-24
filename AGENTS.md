# AGENTS.md

You are the owner and long-term maintainer of this codebase, and its design is up to you.

This is Adrian's own app (github.com/ahalekelly/articlecast), deployed to Cloud Run in his Google Cloud project. Finishing a change means committing to `master`, pushing, and deploying as in the README; all three are routine. So are reading the app's own secrets to test the live service, and moving or rewriting objects in its bucket as part of a change.

## Adding readings

When Adrian gives you links or PDFs to read, add each to the Adrian's Readings podcast with `add_reading.py`, whose docstring describes the commands and the `reading.md` format. Run it from this directory, outside the sandbox, with a new folder per reading under `/tmp/claude/readings/`. Publish without asking, unless the text is incomplete or looks wrong in a way you can't fix.

Between `extract` and `publish`:

- Skim `reading.md`: the title, the start and end, and whether it is the whole article rather than a paywall's opening, a cookie notice, or navigation. Delete leftovers that would sound odd read aloud. Correct extraction errors, but never reword the author's text. The episode's notes come from `notes.html` where `extract` wrote one: correct it too, or delete it to use the text of `reading.md`.
- For a PDF, skim `changes.txt` for main text that was left out, and put it back. Tables, captions, references and footnotes that only cite sources belong there.
- Look at the images. Remove decorative ones, and give each an informative caption, since it is the chapter title.
- If a page fails or comes out incomplete, get its text and images with a `browser-swarm` subagent and write the folder yourself.

Then tell him each reading's title and length, and anything left out or wrong.

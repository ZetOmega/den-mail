# Assistant and summaries

## Assistant and summaries

*Assistant* in Preferences (off by default) points the app at a language
model: Ollama on this machine, any server that speaks the OpenAI API (LM
Studio, llama.cpp, vLLM, OpenAI, Mistral, Groq, OpenRouter …) or Anthropic.
The server, the model, a key kept in the keyring, a requests-per-day limit
and a *Test* button that reaches the server without spending a request; a
row says whether the mail text and attachments stay on this machine or leave
it for the chosen server. Thinking models are asked to skip the thinking on local
servers, so they answer instead of reasoning in silence.

![The Assistant page of Preferences](../../data/screenshots/assistant.png)

With the assistant on, the sparkle in a conversation's header (or
Ctrl+Shift+S) sums the thread up in a few lines above the messages, quoted
history left out and older messages cut first so a long thread still fits a
small model. The answer is cached per thread: a second look is free, a new
reply asks again.

Attachments go along with the summary. Each one is named with its type and
size; text, CSV, Markdown, HTML, calendar invites, PDFs, Word, Excel and
PowerPoint files (and their OpenDocument cousins) are read as text, and
images are sent as images when the model reads them (Claude, OpenAI's vision
models, Ollama models that list vision). PDFs are read with pypdf when it is
installed, else PDFKit on macOS or Poppler (`pdftotext`) on Linux. They are
downloaded only for a summary that is not cached yet, into the same cache
the attachment chips use, and within limits: eight attachments, 10 MB each,
25 MB and 10,000 characters of attachment text per summary, four images. What
is skipped is still named, with the reason, so the model knows it is there.
A new or changed attachment asks again, like a new reply. In Clean up, an expanded sender row starts with a one-line
description of their newest message, so you can decide without opening
anything.

![A conversation summarised above the messages](../../data/screenshots/summary.png)

---
[Guide index](README.md) · [Tour](../TOUR.md)

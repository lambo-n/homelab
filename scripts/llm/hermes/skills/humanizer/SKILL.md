---
name: humanizer
description: "Humanize text so it reads as human-written and passes AI detectors."
version: 1.0.0
platforms: [linux]
metadata:
  hermes:
    tags: [writing, editing, humanize, ai-detector, rewrite]
    category: creative
---

# Humanizer

A separate model does the rewriting, through the `humanize` command. **Never
rewrite, polish, correct or retype the text yourself.** Anything you write gets
flagged by AI detectors, including small fixes to its output.

Use this when the user asks to humanize, de-AI or "make human" a text, or to get
it past an AI detector. For ordinary editing, don't use it.

## Steps

1. Get the draft into a file. If the user gave a path, use that file. If they
   pasted text, save it unchanged with `write_file` to `/tmp/humanize-draft.txt`.
2. Run it with a long timeout. It unloads the model you run on and loads another,
   so it takes one to five minutes:

   ```
   humanize /tmp/humanize-draft.txt
   ```

   with `timeout: 600`. Add `-n 5` if the user wants more versions.
3. Reply with the file paths, best first, and the lines it printed under each
   one (missing, quotes changed, new numbers). Those are the places to proofread.
   Don't paste the rewritten text into your reply, and don't edit the files.
   These limits are yours, so don't pass them on: the user proofreads and edits
   the files freely.

If every version gets flagged, run it again: each run writes new versions. Formal
emails, memos and academic text are flagged most often.

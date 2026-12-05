---
name: roblox-studio
description: "Work on a Roblox game through Roblox Studio's MCP tools and Rojo: find the place, read and edit scripts and instances, playtest and check the console."
version: 1.0.0
platforms: [linux]
metadata:
  hermes:
    tags: [roblox, luau, rojo, studio, game-dev]
    category: software-development
---

# Roblox Studio

## Start

1. `list_roblox_studios`: every Studio tool needs its `studio_id`. If more than
   one place is open, name the one you picked and ask before changing it.
2. `list_roblox_skills`, then `get_roblox_skill` for each one that fits.
   Roblox APIs change faster than your training: base code on a skill or the
   docs, not memory. `http_get` reads `create.roblox.com/docs/…` pages ending
   in `.md` (pass `query` to get only the matching lines); `web_search` finds
   DevForum threads and Rojo or Luau answers.

## Where a script lives decides how to edit it

Look for `default.project.json` (or `*.project.json`) in the working
directory. If there is one, the project uses Rojo:

- Every script under one of its `$path` folders (usually `src/`) lives in
  that **file**. Edit the file with the file tools. Never `multi_edit` it:
  Rojo copies files into Studio, never the other way, so a Studio edit is
  overwritten at the next sync and is in no file.
- A file edit reaches Studio only while `rojo serve` runs and Studio's Rojo
  plugin is connected; the user runs both. After editing, `script_read` the
  script in Studio to confirm the change arrived. If it didn't, say so; don't
  copy it in with `multi_edit`.
- Scripts outside the project's tree, and places with no project file, live
  only in Studio: edit them with `multi_edit`.

Instances that aren't scripts (parts, GUIs, values, attributes): find them
with `search_game_tree`, read them with `inspect_instance`, change them with
`execute_luau`. In a Rojo project, an instance under a `$path` folder comes
from a file too; change the file instead.

## execute_luau

It runs on Studio's main thread and freezes Studio until it yields. Split big
jobs into chunks with one `task.wait()` per chunk, and build each chunk outside
the DataModel before parenting it. Return a value or `print` so the result
shows what happened.

## Verify by playing

1. `start_stop_play` with `is_start: true`; `get_studio_state` shows the play
   state and the data models (`Server`, `Client`) you can target.
2. Check behaviour, not appearance: `execute_luau` with `datamodel_type`
   `Server` or `Client` to read state, `character_navigation` to walk the
   player somewhere, `get_console_output` for errors and prints.
3. Stop play before editing again.

You can't see screenshots, so ask the user to look when the question is
visual.

## Limits

- `save_place` only when the user asks: each save to Roblox adds a place
  version. Nothing here publishes.
- Not available in this profile, on purpose: AI asset generation, Creator
  Store search and insert, Open Cloud calls, simulated keyboard and mouse.
  If a task needs one, say so and leave it to the user in Studio. Don't
  rebuild one with `execute_luau` (no `InsertService:LoadAsset` for store
  assets: free models are a common way in for backdoor scripts).

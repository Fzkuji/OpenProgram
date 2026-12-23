"""OpenProgram Artifacts: pages an agent publishes for the user, as an MCP server.

After yetone/magpie ``internal/gateway/artifacts_mcp.go``
(``artifactsMCPTools``, ``artifactsMCPCall``, ``artifactPublish``,
``artifactRead``, ``artifactList``, ``artifactOpen``, ``artifactDelete``,
``artifactNamed``, ``ArtifactRef``, ``artifactCaller``),
``artifacts_data.go`` and ``internal/artifact/guide.go`` (MIT License,
Copyright (c) yetone).

Served at ``/gateway/mcp/openprogram/artifacts`` (``mcp_serve.py``) to the
agents on this computer: ``publish_artifact`` writes an HTML page (and
the files beside it) as an artifact kept with every version
(``artifact_store.py``), and ``read_artifact``, ``list_artifacts``,
``open_artifact``, ``artifact_data``, ``delete_artifact`` and
``artifact_guide`` read, find, open, seed, delete and explain them.

A page is served at ``/gateway/artifacts/<id>/`` (``<id>@<n>/`` for one
version) by ``artifact_page.py``, with the runtime that gives it
``window.claude.use`` for each capability it declares, and the viewer's
shell around it in a tab; :data:`GUIDE` is how a page calls them, which
``artifact_guide`` hands the agent writing one.
"""
from __future__ import annotations

import asyncio
import base64
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from openprogram.host._platform.filesystem import written_file_uri_path

from ..artifacts import store
from . import serve as mcp_serve
from .memory import (
    CLIENT_HEADER,
    CLIENT_META,
    CWD_HEADER,
    ROOTS_META,
    agent_name,
    clients,
    flex_count,
    flex_flag,
    remember_client,
    root_dirs,
    roots_of,
)

NAME = "artifacts"
SERVER_NAME = "openprogram-artifacts"
TITLE = "OpenProgram Artifacts"
PUBLISH_TOOL = "publish_artifact"
GUIDE_TOOL = "artifact_guide"
READ_TOOL = "read_artifact"
LIST_TOOL = "list_artifacts"
OPEN_TOOL = "open_artifact"
DATA_TOOL = "artifact_data"
DELETE_TOOL = "delete_artifact"
TOOLS = (PUBLISH_TOOL, GUIDE_TOOL, READ_TOOL, LIST_TOOL, OPEN_TOOL, DATA_TOOL, DELETE_TOOL)
#: Where a page is: ``<id>/``, ``<id>@<n>/``, and its files after that.
PAGE_PATH = "/gateway/artifacts/"
#: The most a message to the server may be: a version's 64 MiB in base64
#: and the JSON around it (magpie ``artifactsMCPBody``).
BODY_MOST = 96 << 20
#: The most of a file read_artifact gives as text.
TEXT_MOST = 1 << 20
_REF = re.compile(r"^([a-z2-7]{26})(?:@([1-9][0-9]{0,8}))?$")


def tools() -> list[dict[str, Any]]:
    """The tools as ``tools/list`` gives them (magpie ``artifactsMCPTools``)."""
    ref = {"type": "string", "description": "The artifact: its id or its address, as a publish or list gave it"}
    return [
        {"name": PUBLISH_TOOL, "title": "Publish artifact",
         "description": "Publishes an HTML page as an artifact: a private page on this computer, kept with every "
                        "version, that the user opens in their browser. Use it whenever a page would be clearer than "
                        "text, or when the user would use the page rather than only read it: a report, a chart or "
                        "dashboard, a diagram, an explainer, a prototype, a small app or game. This is how the user "
                        "opens a page you make for them, even when they ask for an HTML file; not a project's own "
                        "source. Write the page to a file and pass file_path (or pass the page as html). The page is "
                        "self-contained HTML; a <title> of two to four words names it. Supporting files (scripts, "
                        "styles, data, images, more pages) go in files, by the relative path the page uses. To change "
                        "an artifact, pass its id: a new version is made at the same address; files left out are kept "
                        "and null removes one. Pass the version you last read or published to refuse a publish over a "
                        "newer one. Give the user the address from the answer.",
         "inputSchema": {"type": "object", "properties": {
             "file_path": {"type": "string", "description": "The page: a .html file on this computer, absolute or "
                                                            "relative to the folder you work in"},
             "html": {"type": "string", "description": "The page itself, in place of file_path"},
             "title": {"type": "string", "description": "Its name, when the page has no <title>"},
             "description": {"type": "string", "description": "One sentence on what it is"},
             "id": {"type": "string", "description": "An artifact to update (its id or address); left out, a new one "
                                                     "is made"},
             "files": {"type": "object",
                       "description": "Files beside the page, by the relative path the page references (e.g. "
                                      "\"app.js\", \"img/logo.png\"). Each is a local file's path, {\"text\": \"…\"} "
                                      "or {\"base64\": \"…\"} for content given here, or null to remove the file "
                                      "from an update.",
                       "additionalProperties": {"anyOf": [
                           {"type": "string"},
                           {"type": "object", "properties": {"from": {"type": "string"}, "text": {"type": "string"},
                                                             "base64": {"type": "string"}}},
                           {"type": "null"}]}},
             "capabilities": {"type": "object",
                              "description": "What the page may do beyond static HTML, as Claude's artifacts declare "
                                             "it: {\"db\": {}, \"user\": {}}. db keeps data outside the page, which "
                                             "the page reads and writes through `await claude.use(\"db\")` and you "
                                             f"read and seed with {DATA_TOOL}; user is who views it; artifact lets "
                                             "the page save itself as the newest version; assets keeps files people "
                                             "add; sample asks a model enabled in OpenProgram; comments pins the "
                                             "viewer's comments to the page and sends them to you; downloads hands "
                                             "the viewer a file (declared as true); tts reads aloud; dictation "
                                             "takes the viewer's speech as text; mcp calls the tools of MCP servers "
                                             "OpenProgram is connected to: {\"mcp\": {\"servers\": [{\"server\": "
                                             "\"github\", \"tools\": [\"list_issues\"]}]}}; files reads the folder "
                                             "you publish from; room is whoever has the page open now. Left out, an "
                                             "update keeps the version before's; {} clears them. Before writing a "
                                             f"page that uses one, read its calls' shapes with {GUIDE_TOOL}."},
             "label": {"type": "string", "description": "A short name for this version, at most 60 characters"},
             "version": {"type": "integer", "minimum": 1,
                         "description": "The version this publish was built on; a newer one makes it fail instead of "
                                        "being written over"}}},
         "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False,
                         "openWorldHint": False}},
        {"name": GUIDE_TOOL, "title": "Artifact capabilities guide",
         "description": "How an artifact's page calls the capabilities publish_artifact declares (db, user, artifact, "
                        "assets, sample, comments, downloads, tts, dictation, mcp, files, room, permissions): each "
                        "call's shape, what it answers and its error codes. Read it before writing a page that uses "
                        "one.",
         "inputSchema": {"type": "object", "properties": {
             "capabilities": {"type": "array", "items": {"type": "string"},
                              "description": "The ones the page uses, e.g. [\"db\", \"user\"]; left out, every one"}}},
         "annotations": {"readOnlyHint": True, "openWorldHint": False}},
        {"name": READ_TOOL, "title": "Read artifact",
         "description": "Reads an artifact: what it is, its versions and files, and its page as published (or one of "
                        "its files, with path). Read one before changing it, and build the new version on what comes "
                        "back.",
         "inputSchema": {"type": "object", "properties": {
             "id": ref, "path": {"type": "string", "description": "One of its files instead of the page"},
             "version": {"type": "integer", "minimum": 1, "description": "An earlier version; left out, the newest"}},
             "required": ["id"]},
         "annotations": {"readOnlyHint": True, "openWorldHint": False}},
        {"name": LIST_TOOL, "title": "List artifacts",
         "description": "Lists the artifacts on this computer, the most recently updated first, with their titles, "
                        "addresses and versions. Use it to find an artifact to update or open again.",
         "inputSchema": {"type": "object", "properties": {
             "query": {"type": "string", "description": "Only those whose title or description has these words"},
             "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 25}}},
         "annotations": {"readOnlyHint": True, "openWorldHint": False}},
        {"name": OPEN_TOOL, "title": "Open artifact",
         "description": "Opens an artifact in the user's browser, without changing it. Use it when the user asks to "
                        "see one; a publish needs no open unless they ask.",
         "inputSchema": {"type": "object", "properties": {"id": ref, "version": {"type": "integer", "minimum": 1}},
                         "required": ["id"]},
         "annotations": {"readOnlyHint": True, "openWorldHint": False}},
        {"name": DATA_TOOL, "title": "Artifact data",
         "description": "Reads and writes the data of an artifact whose page declares the db capability: the "
                        "documents its page reads with claude.use(\"db\"). Paths alternate collection and document: "
                        "\"tasks\" is a collection, \"tasks/t1\" a document in it; a document's body is a JSON "
                        "object. Seed a new page's data here after publishing it, never hard-coded in the page. "
                        "action: get (the document at path), list (the collections, or the documents of the "
                        "collection at path), query (the collection at path with where, order_by, desc and limit), "
                        "set (write the whole document), update (merge data into it; nested objects merge, arrays are "
                        "replaced), str_replace (replace old_str, once, in the document's JSON as get shows it), "
                        "delete (the document at path), batch (ops, together or not at all).",
         "inputSchema": {"type": "object", "properties": {
             "id": ref,
             "action": {"type": "string",
                        "enum": ["get", "list", "query", "set", "update", "str_replace", "delete", "batch"]},
             "path": {"type": "string",
                      "description": "A document's path (an even number of segments) or a collection's (odd)"},
             "data": {"type": "object", "description": "The document's body, for set and update"},
             "where": {"type": "array",
                       "description": "For query: at most 10 filters, each {field, op, value}; op is one of == != < "
                                      "<= > >= in not-in array-contains",
                       "items": {"type": "object", "properties": {"field": {"type": "string"},
                                                                  "op": {"type": "string"}, "value": {}}}},
             "order_by": {"type": "string", "description": "For query: the field to sort by; left out, by id"},
             "desc": {"type": "boolean"},
             "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
             "old_str": {"type": "string", "description": "For str_replace: text that is in the document's JSON once"},
             "new_str": {"type": "string", "description": "For str_replace: what takes its place"},
             "ops": {"type": "array",
                     "description": "For batch: at most 500 writes, each {op: set|update|delete, path, data}",
                     "items": {"type": "object", "properties": {"op": {"type": "string"}, "path": {"type": "string"},
                                                                "data": {"type": "object"}}}}},
             "required": ["id", "action"]},
         "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False,
                         "openWorldHint": False}},
        {"name": DELETE_TOOL, "title": "Delete artifact",
         "description": "Deletes an artifact and every version of it, for good: its address stops working. Only when "
                        "the user asks for that artifact to be deleted.",
         "inputSchema": {"type": "object", "properties": {"id": ref}, "required": ["id"]},
         "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True,
                         "openWorldHint": False}},
    ]


INSTRUCTIONS = ("Publish every HTML page, chart, report, diagram, dashboard, tool, game or small app you make for the "
                f"user with {PUBLISH_TOOL}, even when they ask for an HTML file; they open it in their browser. "
                "Artifacts are private pages on this computer, kept with every version. Give the user the address "
                "a publish answers with; update an artifact by its id, after reading it.")


# The guide (magpie guide.go)

GUIDE_INTRO = """How an OpenProgram Artifact page calls its capabilities.

Declare each one the page uses in publish_artifact's capabilities, then in the page:
  const db = await claude.use("db")   // the capability's calls, or null
null means this view can't run it (not declared, or a read-only copy): render the page without it and light the feature up when the promise resolves. window.claude has use() alone; the namespace is frozen, so keep the reference and wrap it, never assign to it. A call that fails rejects with an Error that has .code (below) and .message.

Who views it: a page opens on this computer, from OpenProgram, and its viewer is its owner; db, assets and sample keep their data in OpenProgram here. A paired device (another computer or a phone signed in to this OpenProgram) opens a read-only copy of the page, where every capability but permissions resolves null, so a page works without them (show the data the version embeds, or say it is read-only).

Values from db, a model's answer or a file are never markup: set them with textContent, or escape & < > " ' before they join HTML.
"""

GUIDE = {
    "db": """db: data kept outside the page, which the page reads and writes and you read and seed with artifact_data.
Declare {"db": {}} or {"db": {"rules": [{"path": "votes", "read": "view", "write": "owner"}]}}. Opened on the user's computer, a page's viewer is the owner, so rules decide nothing here.
Paths: segments joined by "/"; an odd count is a collection ("votes"), an even one a document ("votes/v1"). data/users/<id>/... is the viewer's own (id from user.id()).
  const ref = db.doc("polls/p1")          // or db.collection("polls").doc("p1"); .doc() with no id makes one
  const snap = await ref.get()            // snap.exists, snap.id, snap.data(): the object, or undefined
  await ref.set({title: "Lunch"})          // the whole document; a JSON object
  await ref.update({title: "Dinner"})      // merges into it; fails invalid_argument when it doesn't exist
  await ref.delete()
  const added = await db.collection("votes").add({choice: "a"})   // a ref with a new id
  const q = db.collection("votes").where("choice", "==", "a").orderBy("at", "desc").limit(50)
  const qs = await q.get()                // qs.docs (each like snap), qs.size, qs.empty, qs.docChanges()
  const off = q.onSnapshot((qs) => render(qs.docs.map((d) => ({id: d.id, ...d.data()}))), (err) => show(err))
  off()                                   // stop listening
  ref.onSnapshot((snap) => ..., (err) => ...)   // one document, the same way
where's ops: == != < <= > >= in not-in array-contains (in and not-in take an array). orderBy(field, "asc" | "desc").
onSnapshot calls back at once with what is there, then whenever another view or artifact_data changes it; this page's own writes show at once with snap.metadata.hasPendingWrites true. Subscribe once per query, outside render. An empty db is normal: seed what the page needs with artifact_data after publishing, never data hard-coded in the page.
Codes: invalid_argument, quota_exceeded, transform_error (data that isn't JSON), unavailable, revoked (the artifact was deleted).""",
    "user": """user: who views the page.
Declare {"user": {}} for the viewer's id: without it id() and me().id are null and profiles() is {}. isOwner(), canEdit() and can(name) need no declaration.
  const user = await claude.use("user")
  await user.id()        // an opaque id, stable for this viewer; store it, never a name
  await user.me()        // {id, name, avatarUrl, color, email, isOwner, canEdit}
  await user.isOwner()   // true here
  await user.canEdit()   // true here
  await user.can("data.write")
  await user.profiles([id1, id2])   // {id: {id, name, avatarUrl, color, isMe}}
  await user.search(q)   // people to pick: [] here
Names are "" here (there is no account to name): show name || "You" or "Someone", and tell people apart by color or avatarUrl.""",
    "artifact": """artifact: the page saves itself, as the artifact's newest version. Use it for a page that is the record (a checklist, a board, a plan edited in place); data kept apart from the page is db.
Declare {"artifact": {}} ({"artifact": {"publish": false}} keeps the page from saving itself). "self" is its former name and works the same.
  const artifact = await claude.use("artifact")
  await artifact.publish(html)   // a whole document, doctype first: every open view reloads to it
  await artifact.publish({"data.json": JSON.stringify(state)})   // files by path: the page keeps running
     // a file is a string, a Blob, {content, contentType, ifMatch: sha256 | null}, or null / {delete: true}
     // answers {version, changed?, shas?}
  await artifact.metadata([url])   // {url: {id, title, type}} of other artifacts here
Embed the state as data in the page you publish (JSON in a <script type="application/json">, each < written \\u003c) and render from it; never serialize the live DOM. Publish after a viewer's action, never on load, and batch quick edits into one publish (at most 30 a minute).
Codes: conflict (another view published first: this view reloads to it; don't retry), not_granted, invalid_content, too_large, rate_limited, revoked.""",
    "assets": """assets: files people add to the page (images, video, PDF, fonts, CSV, text; 20 MiB each).
Declare {"assets": {}}.
  const assets = await claude.use("assets")
  const a = await assets.upload(blob)   // {id, url, sizeBytes, contentType}
  await assets.list()                   // {assets: [...], usage: {files, bytes, maxFiles, maxBytes}}
  await assets.delete(id)               // {deleted}; only on a viewer's deliberate action
Keep the id in db; show it at the url upload gave ("/gateway/artifacts/_blob/" + id: <img>, <video>, <a>; an SVG only in <img> or CSS). Never run an asset as code, CSS or HTML. At most 1000 assets and 1 GiB an artifact, 60 uploads a minute.
Codes: too_large, unsupported_type, quota_or_state (the artifact's assets are full), store_unavailable, rate_limited.""",
    "sample": """sample: the page asks a model, through the models enabled in OpenProgram.
Declare {"sample": {}}, or {"sample": {"images": true}} to send images too.
  const sample = await claude.use("sample")
  const r = await sample("Summarize: " + text, {onText: ({text}) => (out.textContent = text)})
     // r.text, r.truncated; onText's text is the whole answer so far: assign it, don't append
  const v = await sample.json("Return {\\"items\\": [...]} for: " + text)   // the answer parsed
  await sample([{role: "user", content: "..."}, {role: "assistant", content: "..."}, {role: "user", content: "..."}])
  opts: {signal, modelTier: "quick" | "default" | "complex", images: [Blob], cache: false,
         tools: [{name, description, inputSchema, execute: async (input) => smallResult}]}
  await sample.limits()   // {maxPromptBytes, tools: {maxCount}, modelTiers, images?}
Each call is memoryless: send the instructions, the data and the format the page wants every time. Answers are kept 5 minutes for the same input (cache: false for a chat). Call it on a viewer's click, not on every keystroke: a page asks at most 60 times a minute, 2 at once.
Codes: rate_limited (back off; never loop), invalid_json (r.text has what came), cancelled, prompt_too_large, image_rejected, images_unavailable, sampling_disabled (no model enabled in OpenProgram), upstream_error.""",
    "comments": """comments: the viewer comments on the page, pinned to its elements, and can send a comment to you (the agent that published it), which answers in the thread. The viewer's comment mode, pins and threads are drawn by OpenProgram's viewer around the page; the page only adds ways in.
Declare {"comments": {"composer_only": true}} for openComposer and anchorFor alone, or {"comments": {}} for the calls that write too. WRITE-ONLY: never build the page's own list of comments; the viewer shows every thread.
  const comments = await claude.use("comments")   // null in a read-only copy
  await comments.openComposer({element: el})   // or {range}: the viewer's composer at el; {opened}
  const anchor = await comments.anchorFor(el)   // {path, x, y}
  const off = comments.onSendToClaude(async (req, {signal}) => ({handled: false}))
     // req: {text, anchor, label} when the viewer sends a comment; {handled: true, reply} answers it from the page
  await comments.create({anchor, text})          // {threadId, commentId}
  await comments.reply(threadId, text)           // {commentId}
  await comments.sendToClaude({anchor, text})    // or {threadId, text}: opens the composer filled in; the viewer presses Send
  await comments.canSendToClaude()               // "available", "no_session" or "off"
  await comments.resolve(threadId, true)
  await comments.delete(threadId)
A comment sent goes to the agent that published the page (Claude Code, Codex, OpenCode or Pi on this computer), in its session when it can be found. Call the writing calls on a viewer's click, never on load: nothing asks the viewer, the comment is theirs as soon as they act. Text is 1 to 4096 bytes of UTF-8, newlines and tabs but no other control characters. Mark parts that take no comments with data-uncommentable, and the element a comment should pin to with data-comment-target.
Codes: invalid, not_granted, not_found, consent_required (the page wrote straight to the server instead of through the viewer's frame; keep the draft), claude_unavailable, unavailable, capability_disabled (customAnchors isn't served here).""",
    "downloads": """downloads: the page hands the viewer a file it made (an export, a CSV, a picture of a chart). OpenProgram saves it straight to their downloads, one file at a time, without asking.
Declare {"downloads": true}.
  const downloads = await claude.use("downloads")   // null in a read-only copy: hide the button
  await downloads.save({filename: "plan.csv", data})   // {status: "saved"}
     // data: a string (saved as UTF-8), a Blob, an ArrayBuffer or a typed array; at most 64 MiB
Call it on a viewer's click. The extension decides the type and is one of gif png jpg jpeg webp mp4 webm txt json md docx pptx epub csv ttf html svg pdf xlsx zip fig. The name is cleaned (no path, no invisible characters, at most 240 bytes).
Codes: rate_limited (another file is saving), rejected_extension, not_signed (mov), too_large, bad_request, request_unknown (request isn't used here), unavailable (open the page in its own tab).""",
    "tts": """tts: the page reads text aloud to the viewer, in one of four voices, through the text-to-speech set up in OpenProgram (Settings → Voice). OpenProgram's viewer shows a Stop while it reads; Escape stops it too.
Declare {"tts": {}}.
  const t = await claude.use("tts")   // null in a read-only copy: keep the text on screen, hide the speaker
  await t.speak(text)                 // plain text, 1 to 2000 characters; resolves {playedMs} once spoken
  await t.speak(text, {voice: "airy", rate: 1.2})   // voices: buttery (default), airy, glassy, rounded; rate 0.7 to 1.5
  await t.speak([{text, voice, id}, ...])   // up to 100 lines as one reading: a paragraph or one speaker's turn each
  await t.add([...])                  // appends to the reading, or starts one
  t.onState(({state, reason}) => ...)   // "starting", "speaking", "paused", then "idle" with completed, stopped, replaced, viewer_stopped, hidden, time_limit...
  t.onLine(({line, id}) => ...)       // as each line starts
  t.onPosition(({ms, line}) => ...)
  await t.pause(); await t.resume(); await t.stop(); await t.setRate(1.1)
Call speak on a viewer's click: before they have clicked or typed in the page it rejects no_gesture. A new speak replaces the reading; when the reading stops, every pending call rejects stopped (its .reason says why), so stop adding. Speak only what the viewer asked to hear.
Codes: invalid_argument, no_gesture (.retryAfterMs after the viewer stopped one), stopped, rate_limited (.retryAfterMs), not_granted, unavailable (no text-to-speech set up in OpenProgram, or open the page in its own tab), upstream_error.""",
    "dictation": """dictation: the viewer's speech as text, through the speech-to-text engine set up in OpenProgram (Settings → Voice). OpenProgram's viewer holds the microphone and shows Listening and a Stop, without asking first; the page gets the words, never the sound.
Declare {"dictation": {}}.
  const d = await claude.use("dictation")   // null in a read-only copy or a browser that can't record: hide the mic, keep typing
  btn.onclick = () => d.start().catch(e => ...)   // on the click itself, nothing awaited first; resolves once listening
  d.start({language: "es"})                 // the speaker's language, if the page knows it
  d.onPartial(({text}) => ...)              // a live guess, replacing the last; "" once it settles
  d.onFinal(({text}) => ...)                // a settled phrase to append, with the space that joins it
  d.onState(({state, reason}) => ...)       // "starting", "listening", "finishing", then "idle" with stopped, viewer_stopped, hidden, time_limit, not_granted...
  await d.stop()                            // resolves after the last words
  d.active()
A session ends after 60 minutes (time_limit). Escape, the viewer's Stop or a hidden page ends it too.
Codes: invalid_argument, no_gesture, not_granted (the browser or the computer refused the microphone: keep typing), stopped (.reason), unavailable (no speech-to-text set up in OpenProgram, or open the page in its own tab), rate_limited, upstream_error.""",
    "mcp": """mcp: the tools of the MCP servers OpenProgram is connected to (its MCP page), called as the viewer. The manifest is the whole of what the page reaches: nothing asks the viewer, and tokens never reach the page.
Declare {"mcp": {"servers": [{"server": "github", "tools": ["list_issues", "create_issue"]}]}}: each server by its name in OpenProgram's MCP page (or "host:<name>", the name with anything outside A-Z a-z 0-9 _ - as _), and only the tools the page calls; keep it short.
  const mcp = await claude.use("mcp")       // null in a read-only copy: render the page without it
  const r = await mcp.callTool("github", "create_issue", {title: "Bug"})   // an action, once, on the viewer's click
  r.payload                                  // structuredContent, else the first text parsed as JSON, else that text; r.content has every block
  const off = mcp.watchTool("github", "list_issues", {state: "open"}, (ev) => ev.type === "data" ? render(ev.result.payload) : showError(ev.error), {refetchInterval: 60000})
  off()                                      // data to show: replays the cache at once (ev.result.cache = {storedAt, revalidating}), refreshes, polls at most every 30s
  await mcp.invalidate("github", "list_issues")   // after a write: cached reads and watches refetch
  const {servers} = await mcp.listTools()    // [{server, authStatus, tools: [{name, description, annotations}]}]
  const gh = await mcp.server("github"); await gh.list_issues({state: "open"})   // resolves the payload
  await mcp.describeTool("github", "list_issues")   // {inputSchema, outputSchema?}
Never guess a tool's input: read describeTool, or the tool's schema where you can see it, else say so when you publish.
A tool marked readOnlyHint is cached ({cache: {staleTime, gcTime, refresh}} tunes it, {cache: false} turns it off); a write is never cached and never watched. Input is plain JSON, at most 1 MiB; file arguments ($file) are not served here. A page makes at most 300 calls a minute.
A tool's failure rejects tool_error (.result is the whole result).
Codes: not_in_manifest (outside the manifest), server_not_connected (no such server in OpenProgram's MCP page), tool_error, server_unavailable (.retryable: retry a read once), upstream_error (.retryable), bad_request, cancelled (an AbortSignal fired; the tool may have run), rate_limited (.retryAfterMs), capability_disabled. Retry only .retryable errors, and a write only on a new click.""",
    "files": """files: the files of the folder you work in, read by the page on this computer. Nothing asks the viewer: the publisher names the folder, and the page never chooses it.
Declare {"files": {}}: the folder is the one you publish from, kept by the versions after it. {"files": {"project": "/abs/path"}} names another folder. Never the home folder, a disk's root or a folder holding home; .git is left out.
  const files = await claude.use("files")   // null in a read-only copy or another tab: hide it
  const {entries, cursor} = await files.list({path: "src", recursive: true})   // [{path, isDirectory, size}], 500 a page; pass cursor back for more
  const {bytes, size, revision} = await files.read("README.md", {offset: 0, length: 65536})   // bytes is a Uint8Array, at most 25 MiB a call
  new TextDecoder().decode(bytes)
  await files.download("dist/report.pdf")   // saved straight to the viewer's downloads; programs and scripts (.exe, .js, .sh, .bat …) are refused
  const tools = await files.asSampleTools()   // list_project_files and read_project_file for sample's tools (declare sample too)
Call it on a click or after load, never in a loop. Don't copy what you read into db, assets or a version unless the viewer asks: whoever opens the page reads those.
Codes: not_found (no such path, or outside the folder), changed (the file changed while it was saved: try again on a new click), rate_limited (.retryAfterMs), too_large (over 512 MiB to save), bad_request, unavailable, capability_disabled.""",
    "room": """room: whoever has the page open right now (every tab of it on this computer), for moments and presence: cursors, who is here, a move in a game, "next slide". Nothing is kept and a message can be lost, so state a late joiner needs goes in db, and the page works alone.
Declare {"room": {}} ({"room": {"topics": {"move": "interact"}}} names the level a topic's senders need; the viewer here is the owner, who sends on every topic).
  const room = await claude.use("room")   // null when the page can't connect: work without it
  await room.emit("move", {x: 3, y: 4})   // heard by everyone in the room, this page too (sameTab: true); send absolute state, not a change
  const off = room.on("move", (m) => ...)   // m.data, and who sent it: m.peer, m.by, m.isMe, m.sameTab, m.guest
  await room.presence({cursor: {x, y}})   // this page's own state, merged (a null deletes its key); cleared when it leaves
  room.onPeers(({peers, joined, left, updated}) => render(peers))   // everyone here, this page's own with sameTab: true; at most once a frame
     // a peer: {peer, by (the viewer's id, when the page declares user), kind ("viewer"), isMe, sameTab, guest, presence, updatedAt}
  room.peers(); room.connected(); room.onConnection((up) => ...)
  const r = await room.join("table-2")    // a room of its own, heard only by those who joined it: emit, on, presence, peers, onPeers, leave()
Topics and room names: ^[a-z][a-z0-9_.-]{0,47}$ (a room may start with a digit). data and the merged presence are JSON, 4096 bytes and 8 deep at most; about 40 messages a second, past which they are dropped. A page is in 16 named rooms at most.
What is heard is untrusted: presence is never authority, and set it with textContent.
Codes (on emit, presence, join, and on's and onPeers' onError): invalid_argument, not_permitted, rate_limited, limit_reached, upstream_error, revoked (the artifact was deleted).""",
    "permissions": """permissions: built in, never declared.
  const p = await claude.use("permissions")
  await p.state("db")          // "granted" for what the page declared, else "unavailable"
  await p.state("dictation")   // "granted" when declared: nothing asks the viewer
  await p.state("mcp:github")  // "granted" for a server in the manifest: OpenProgram asks no one about MCP servers
  await p.state("files")       // "granted" when declared
  await p.request(names)       // resolves each name's state; asks no one, never rejects
Everything the page may do, dictation, the project's files, comments written as the viewer and downloads included, is set when the page is published: OpenProgram asks the viewer nothing. manage() rejects unavailable, as there is nothing to allow.""",
}


def guide(names: Any) -> str:
    """The guide to the capabilities ``names`` (a list, or a declaration's
    object, whose keys they are); every one for none (magpie ``Guide``)."""
    if isinstance(names, dict):
        names = list(names)
    if names in (None, "", []):
        names = list(GUIDE)
    if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
        raise mcp_serve.ToolFailed("capabilities is a list of their names, e.g. [\"db\", \"user\"]")
    want = []
    for name in names:
        name = "artifact" if name.strip().lower() == "self" else name.strip().lower()
        if name and name not in GUIDE:
            raise mcp_serve.ToolFailed(f"{name!r} isn't a capability a page here has; they are {', '.join(GUIDE)}")
        if name and name not in want:
            want.append(name)
    return "\n\n".join([GUIDE_INTRO] + [text for name, text in GUIDE.items() if name in want])


# Who calls (magpie artifactCaller)

def _loopback_host(request: Any) -> str:
    """The request's Host when it is this computer's own name, else ``""``."""
    from openprogram.host.security.backend_endpoint import is_loopback_host
    host = (request.headers.get("host") or "").strip()
    name = host[1:host.find("]")] if host.startswith("[") and "]" in host else host.rsplit(":", 1)[0]
    return host if host and is_loopback_host(name) else ""


def base_of(request: Any) -> str:
    """Where a browser on this computer reaches the gateway: the address the
    agent called it at when that is a loopback one, else the Worker's."""
    host = _loopback_host(request) if request is not None else ""
    if host:
        scheme = getattr(getattr(request, "url", None), "scheme", "") or "http"
        return f"{scheme if scheme in ('http', 'https') else 'http'}://{host}"
    from ..address import worker_base_url
    return worker_base_url()


def path_of(ident: str, n: int = 0) -> str:
    return PAGE_PATH + (f"{ident}@{n}" if n else ident) + "/"


def link(base: str, ident: str, n: int = 0) -> str:
    """The address of artifact ``ident``'s page (version ``n``; 0, the newest)."""
    return base.rstrip("/") + path_of(ident, n)


def ref_of(text: str) -> tuple[str, int]:
    """The artifact and version an id or address names (magpie ``ArtifactRef``):
    ``("", 0)`` for neither."""
    raw = str(text or "").strip()
    if PAGE_PATH in raw:
        raw = raw.split(PAGE_PATH, 1)[1]
    raw = raw.split("?", 1)[0].split("#", 1)[0].strip("/").split("/", 1)[0]
    found = _REF.match(raw)
    if not found:
        return "", 0
    return found.group(1), int(found.group(2) or 0)


class Caller:
    """Who publishes and the folder its relative paths are in."""

    def __init__(self, agent: str = "", folder: str = "", base: str = "") -> None:
        self.agent, self.folder, self.base = agent, folder, base

    def link(self, ident: str, n: int = 0) -> str:
        return link(self.base, ident, n)

    def read_local(self, path: str, most: int) -> bytes:
        """The file ``path`` names, relative to the caller's folder (magpie ``readLocal``)."""
        raw = str(path or "").strip()
        if raw.startswith("file://"):
            raw = written_file_uri_path(raw) or raw
        where = Path(raw).expanduser()
        if not where.is_absolute():
            if not self.folder:
                raise mcp_serve.ToolFailed(f"{raw}: give its absolute path; the folder you work in isn't known here")
            where = Path(self.folder) / where
        try:
            size = where.stat().st_size
        except OSError as exc:
            raise mcp_serve.ToolFailed(f"{where}: {exc.strerror or exc}") from None
        if where.is_dir():
            raise mcp_serve.ToolFailed(f"{where} is a folder, not a file")
        if size > most:
            raise mcp_serve.ToolFailed(f"{where} is {size} bytes; the most is {most}")
        return where.read_bytes()


async def caller_of(call: mcp_serve.Call, meta: dict[str, Any]) -> Caller:
    """Who ``call`` is from (magpie ``newArtifactCaller``, ``dir``)."""
    agent = ""
    for name in (meta.get(CLIENT_META), call.headers.get(CLIENT_HEADER), call.agent):
        if not agent and isinstance(name, str) and agent_name(name):
            agent = agent_name(name)
    agent = agent or clients.of(call.session)
    if isinstance(meta.get(ROOTS_META), list):
        dirs = root_dirs(meta[ROOTS_META])
    elif (cwd := (call.headers.get(CWD_HEADER) or "").strip()):
        dirs = [cwd]
    else:
        dirs = root_dirs(await roots_of(call, meta))
    return Caller(agent, dirs[0] if dirs else "", base_of(call.request))


# The tools

def _named(args: dict[str, Any]) -> tuple[store.Artifact, int]:
    """The artifact the arguments name, and the version (magpie ``artifactNamed``)."""
    raw = str(args.get("id") or "").strip()
    if not raw:
        raise mcp_serve.ToolFailed("name the artifact: its id or address")
    ident, n = ref_of(raw)
    if not ident:
        raise mcp_serve.ToolFailed(f"{raw!r} isn't an artifact's id or address")
    if flex_count(args.get("version")) > 0:
        n = flex_count(args.get("version"))
    try:
        a = store.get(ident)
    except store.NotFound:
        raise mcp_serve.ToolFailed(f"there is no artifact {ident} on this computer ({LIST_TOOL} lists them)") from None
    if n and a.version(n) is None:
        raise mcp_serve.ToolFailed(f"artifact {ident} has versions 1 to {a.latest().n}, not {n}")
    return a, n


def _caps_line(v: store.Version) -> str:
    caps = v.capabilities or {}
    if not caps:
        return ""
    line = "capabilities: " + ", ".join(caps)
    if v.files_dir:
        line += f" (files reads {v.files_dir})"
    return line


def publish(c: Caller, args: dict[str, Any]) -> str:
    """``publish_artifact`` (magpie ``artifactPublish``)."""
    try:
        caps = store.parse_capabilities(args.get("capabilities"))
    except store.Refused as exc:
        raise mcp_serve.ToolFailed(str(exc)) from None
    ident = ""
    if str(args.get("id") or "").strip():
        ident, _ = ref_of(str(args["id"]))
        if not ident:
            raise mcp_serve.ToolFailed(f"{args['id']!r} isn't an artifact's id or address")
    html, file_path = args.get("html"), str(args.get("file_path") or "").strip()
    if html is not None and file_path:
        raise mcp_serve.ToolFailed("give the page as file_path or as html, not both")
    page: Optional[bytes] = None
    if html is not None:
        page = str(html).encode("utf-8")
    elif file_path:
        page = c.read_local(file_path, store.MAX_PAGE)
    elif not ident:
        raise mcp_serve.ToolFailed("give the page: file_path (a local .html file) or html")
    files: dict[str, Optional[bytes]] = {}
    given = args.get("files")
    if given is not None and not isinstance(given, dict):
        raise mcp_serve.ToolFailed("files is an object: {\"path the page uses\": a local file's path, {\"text\": …}, "
                                   "{\"base64\": …} or null}")
    for name, source in (given or {}).items():
        if source is None:
            files[name] = None
        elif isinstance(source, str):
            files[name] = c.read_local(source, store.MAX_FILE)
        elif isinstance(source, dict) and isinstance(source.get("base64"), str):
            try:
                files[name] = base64.b64decode(source["base64"], validate=True)
            except ValueError as exc:
                raise mcp_serve.ToolFailed(f"{name}: the base64 doesn't read: {exc}") from None
        elif isinstance(source, dict) and isinstance(source.get("text"), str):
            files[name] = source["text"].encode("utf-8")
        elif isinstance(source, dict) and isinstance(source.get("from"), str):
            files[name] = c.read_local(source["from"], store.MAX_FILE)
        else:
            raise mcp_serve.ToolFailed(f"{name}: a file is a path, {{\"text\": …}}, {{\"base64\": …}} or null")
    try:
        a = store.publish(ident=ident, page=page, files=files, title=str(args.get("title") or ""),
                          description=str(args.get("description") or ""), label=str(args.get("label") or ""),
                          agent=c.agent, cwd=c.folder, base=flex_count(args.get("version")), capabilities=caps)
    except store.NotFound:
        raise mcp_serve.ToolFailed(f"there is no artifact {ident} on this computer ({LIST_TOOL} lists them); leave id "
                                   "out to make a new one") from None
    except store.Conflict as exc:
        raise mcp_serve.ToolFailed(f"{exc}: read it again with {READ_TOOL}, make your change on what comes back, and "
                                   "publish with that version") from None
    except store.Refused as exc:
        raise mcp_serve.ToolFailed(str(exc)) from None
    v = a.latest()
    head = (f"Published {json.dumps(a.title, ensure_ascii=False)}" if v.n == 1
            else f"Published version {v.n} of {json.dumps(a.title, ensure_ascii=False)}")
    lines = [f"{head}: {c.link(a.id)}",
             f"id: {a.id}, version {v.n}" + (f", with {', '.join(v.files)}" if v.files else "") + "."]
    caps_said = _caps_line(v)
    if caps_said:
        lines.append(caps_said)
        if "db" in (v.capabilities or {}) and store.stats(a.id)[0] == 0:
            lines.append(f"Its data is empty: seed what the page needs with {DATA_TOOL}.")
    lines.append("It is private to this computer: give the user the address.")
    return "\n".join(lines)


def read(c: Caller, args: dict[str, Any]) -> str:
    """``read_artifact`` (magpie ``artifactRead``)."""
    a, n = _named(args)
    v = a.version(n) or a.latest()
    lines = [a.title, f"address: {c.link(a.id)}", f"id: {a.id}, version {v.n} of {a.latest().n}"]
    if a.description:
        lines.append(f"description: {a.description}")
    if v.files:
        lines.append(f"files: {', '.join(v.files)}")
    caps_said = _caps_line(v)
    if caps_said:
        lines.append(caps_said)
        if "db" in (v.capabilities or {}):
            docs, size = store.stats(a.id)
            lines.append(f"data: {docs} documents, {size} bytes ({DATA_TOOL} reads them)")
    name = str(args.get("path") or "").strip()
    try:
        where, _ = store.file(a.id, v.n, name)
    except store.NotFound as exc:
        raise mcp_serve.ToolFailed(f"{exc} (its files: {', '.join([store.PAGE, *v.files])})") from None
    name = name or store.PAGE
    size = where.stat().st_size
    if size > TEXT_MOST and name != store.PAGE:
        return "\n".join(lines) + f"\n\n{name} is {size} bytes, at {where}"
    body = where.read_bytes()
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        return "\n".join(lines) + f"\n\n{name} is {len(body)} bytes of binary data, at {where}"
    return "\n".join(lines) + f"\n\n{name}:\n{text}"


def _stamp(at: float) -> str:
    try:
        return datetime.fromtimestamp(at).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return ""


def list_artifacts(c: Caller, args: dict[str, Any]) -> str:
    """``list_artifacts`` (magpie ``artifactList``)."""
    limit = min(flex_count(args.get("limit")) or 25, 200)
    words = str(args.get("query") or "").lower().split()
    out, shown = [], 0
    for a in store.all_artifacts():
        hay = (a.title + " " + a.description).lower()
        if not all(w in hay for w in words):
            continue
        if shown == limit:
            out.append("… and more: ask for a higher limit")
            break
        shown += 1
        line = f"- {a.title} — {c.link(a.id)} (id {a.id}, version {a.latest().n}, updated {_stamp(a.updated)})"
        out.append(line + (f": {a.description}" if a.description else ""))
    if not shown:
        return ("No artifact's title or description has those words." if words
                else "There are no artifacts on this computer yet.")
    return "\n".join(out)


def open_artifact(c: Caller, args: dict[str, Any]) -> str:
    """``open_artifact`` (magpie ``artifactOpen``): in this computer's browser."""
    a, n = _named(args)
    address = c.link(a.id, n)
    from openprogram.host._platform.environment import open_browser_url
    if not open_browser_url(address):
        raise mcp_serve.ToolFailed(f"the browser didn't open; the address is {address}")
    return f"Opened {json.dumps(a.title, ensure_ascii=False)} in the browser: {address}"


def delete(c: Caller, args: dict[str, Any]) -> str:
    """``delete_artifact`` (magpie ``artifactDelete``)."""
    a, _ = _named(args)
    store.delete(a.id)
    return (f"Deleted {json.dumps(a.title, ensure_ascii=False)} and its {a.latest().n} versions; "
            f"{c.link(a.id)} no longer opens.")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)


def data(c: Caller, args: dict[str, Any]) -> str:
    """``artifact_data`` (magpie ``artifacts_data.go``)."""
    del c
    a, _ = _named({"id": args.get("id")})
    if "db" not in (a.latest().capabilities or {}):
        raise mcp_serve.ToolFailed(f"{a.title} ({a.id}) doesn't declare the db capability: publish it with "
                                   "capabilities {\"db\": {}} first")
    action, path = str(args.get("action") or ""), str(args.get("path") or "").strip()
    try:
        if action == "get":
            found = store.doc(a.id, path)
            return _json(found) if found else f"There is no document at {path}."
        if action == "list":
            if path and len(path.strip("/").split("/")) % 2:
                docs = store.query(a.id, path, limit=flex_count(args.get("limit")))
                return _json({"collection": path, "docs": [{"id": d["id"], "data": d["data"]} for d in docs]})
            return _json({"collections": store.collections(a.id, path)})
        if action == "query":
            where = args.get("where") or []
            if not isinstance(where, list):
                raise store.Refused("where is a list of {field, op, value}")
            docs = store.query(a.id, path, where=where, order_by=str(args.get("order_by") or ""),
                               desc=flex_flag(args.get("desc")), limit=flex_count(args.get("limit")))
            return _json({"collection": path, "docs": [{"id": d["id"], "data": d["data"]} for d in docs]})
        if action in ("set", "update"):
            store.batch(a.id, [{"op": action, "path": path, "data": args.get("data")}])
            return f"{'Set' if action == 'set' else 'Updated'} {path}."
        if action == "delete":
            store.batch(a.id, [{"op": "delete", "path": path}])
            return f"Deleted {path}."
        if action == "str_replace":
            old, new = args.get("old_str"), args.get("new_str")
            if not isinstance(old, str) or not old or not isinstance(new, str):
                raise store.Refused("str_replace takes old_str (text in the document's JSON once) and new_str")
            found = store.doc(a.id, path)
            if not found:
                raise store.Refused(f"there is no document at {path}")
            text = _json(found["data"])
            count = text.count(old)
            if count != 1:
                raise store.Refused(f"old_str is in the document's JSON {count} times, not once")
            try:
                changed = json.loads(text.replace(old, new, 1))
            except ValueError as exc:
                raise store.Refused(f"the document isn't JSON after the replace: {exc}") from None
            store.batch(a.id, [{"op": "set", "path": path, "data": changed}])
            return f"Replaced it in {path}."
        if action == "batch":
            ops = args.get("ops")
            if not isinstance(ops, list) or not ops:
                raise store.Refused("ops is a list of {op: set|update|delete, path, data}")
            written = store.batch(a.id, ops)
            return f"Wrote {len(written)} documents: {', '.join(written)}."
    except store.Refused as exc:
        raise mcp_serve.ToolFailed(str(exc)) from None
    raise mcp_serve.ToolFailed("action is get, list, query, set, update, str_replace, delete or batch")


async def handle(call: mcp_serve.Call) -> mcp_serve.Result:
    """One request (magpie ``artifactsMCPCall``)."""
    if call.method == "initialize":
        remember_client(call)
        return mcp_serve.initialize(call, SERVER_NAME, TITLE, INSTRUCTIONS), None
    if call.method == "ping":
        return {}, None
    if call.method == "tools/list":
        return {"tools": tools()}, None
    if call.method != "tools/call":
        return mcp_serve.not_found(call.method)
    if not call.local:
        # the pages are this computer's, and so are the files a publish reads
        return mcp_serve.tool_result("OpenProgram's artifacts MCP server answers the agents on this computer alone",
                                     True), None
    name, args = call.tool, call.arguments
    if name not in TOOLS:
        return mcp_serve.invalid(f"unknown tool {name}: this server has {', '.join(TOOLS)}")
    if name == GUIDE_TOOL:
        return mcp_serve.tool_result(guide(args.get("capabilities"))), None
    meta = call.params.get("_meta") if isinstance(call.params.get("_meta"), dict) else {}
    c = await caller_of(call, meta) if name == PUBLISH_TOOL else Caller(base=base_of(call.request))
    run = {PUBLISH_TOOL: publish, READ_TOOL: read, LIST_TOOL: list_artifacts, OPEN_TOOL: open_artifact,
           DATA_TOOL: data, DELETE_TOOL: delete}[name]
    return mcp_serve.tool_result(await asyncio.to_thread(run, c, args)), None


SERVER = mcp_serve.register(mcp_serve.Server(NAME, "OpenProgram's artifacts", handle, limit=BODY_MOST))


__all__ = ["GUIDE", "NAME", "PAGE_PATH", "SERVER", "TOOLS", "base_of", "data", "delete", "guide", "handle", "link",
           "list_artifacts", "open_artifact", "path_of", "publish", "read", "ref_of", "tools"]

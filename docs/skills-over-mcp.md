# Design: serving a skill over MCP

Status: proposal, nothing implemented. Written 2026-12-19 against server version 1.6.0.

This document covers what the server needs in order to ship a skill to clients through the
MCP Skills extension (`io.modelcontextprotocol/skills`). It covers the protocol changes,
where the skill files live, how the build bundles them, how to test with Claude Code, and
what the skill itself should say.

Claims marked **[unconfirmed]** could not be checked against a primary source. The
[Open questions](#open-questions) section lists them all. Sources are at the end.

## Summary

1. **Protocol revision first.** The Skills extension needs MCP revision **2026-07-28** or
   later. The server tops out at **2025-06-18** (`PROTOCOL_VERSIONS`,
   `server/mcp_server.py:16`). Revision 2026-07-28 drops the `initialize` handshake, adds
   `server/discover` and per-request `_meta`, and requires new result fields. Most of the
   work is here, not in the skill methods.
2. **Then the extension.** Advertise `resources` and
   `extensions["io.modelcontextprotocol/skills"]`, then implement `skills/list`,
   `skills/get`, `resources/list` and `resources/read` over `skill://` URIs, with SHA-256
   digests of the raw file bytes.
3. **The skill files** live in `skills/` at the repo root. A new stdlib-only module,
   `server/skills.py`, reads them, and `scripts/build.sh` adds the folder to the `.mcpb`.
4. **Claude Desktop won't pick the skill up from the `.mcpb`.** Claude Code's docs list
   "Desktop extensions" among the setups where MCP skills **aren't supported**. The path
   that works is a stdio server registered with `claude mcp add`. Bundling the skill into
   the `.mcpb` still matters for other hosts and later releases, but it won't show up in
   Claude Desktop today.

## 1. Protocol: going dual-era

The server should keep answering clients on 2025-06-18 exactly as it does now, and add
revision 2026-07-28 alongside. The versioning page explicitly allows a server to "implement
both behaviors". The stdio client sends `server/discover` first and falls back to
`initialize` when the error says the server doesn't support the modern era.

### Changes the 2026-07-28 changelog requires of this server

| Change in 2026-07-28 | What `server/mcp_server.py` does today | Needed |
|---|---|---|
| Servers MUST implement `server/discover` (supported versions, capabilities, identity) | Not handled: `METHOD_NOT_FOUND` (line 154) | New handler |
| No `initialize` / `notifications/initialized`. Every request carries `io.modelcontextprotocol/protocolVersion` and `io.modelcontextprotocol/clientCapabilities` in `params._meta` | Version is fixed once in `initialize` (line 103) | Read the version per request. Keep `initialize` for legacy clients |
| Unsupported version → error `-32022` with `data: {supported, requested}` | n/a | New error path |
| Every result carries `"resultType": "complete"` | Not sent | Add it to modern-era results only |
| `tools/list` results MUST carry `ttlMs` and `cacheScope` (`"public"` or `"private"`) | Not sent | Add them to modern-era results |
| `ping` removed | Handled (line 117) | Keep for legacy. Harmless in modern |
| Logging moved to per-request `_meta` `io.modelcontextprotocol/logLevel` | Server has no logging capability | Nothing |
| `tools/list` SHOULD be in deterministic order | Dict insertion order, already stable | Nothing |
| Resource not-found code changes from -32002 to -32602 | n/a | Use -32602 |

Already fine: JSON-RPC batches are rejected (line 197), and the HTTP-only changes
(`Mcp-Session-Id`, `Mcp-Method` headers) don't apply to stdio.

**[unconfirmed]** The fetched pages don't say whether 2026-07-28 changes batching or stdio
framing. Check the basic-protocol and stdio transport pages before implementing.

**[unconfirmed]** Is 2026-07-28 stable or a release candidate? None of the fetched pages
says. `/specification/latest/changelog` served the same text as the 2026-07-28 changelog,
which suggests it is the current revision.

### Proposed structure in `server/mcp_server.py`

Keep the module stdlib-only.

- `PROTOCOL_VERSIONS` becomes two tuples:
  - `MODERN_VERSIONS = ("2026-07-28",)`
  - `LEGACY_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")`
- `_handle(method, params)` works out the era for each request:
  - **Modern:** `params._meta["io.modelcontextprotocol/protocolVersion"]` is present.
    Check it against `MODERN_VERSIONS`. If it isn't listed, raise `-32022` with
    `data = {"supported": [...all versions...], "requested": v}`. For that, `JsonRpcError`
    needs an optional `data` field, and `run()` must include it in the error object.
  - **Legacy:** the request has no such `_meta` key. Use the version negotiated in
    `initialize`, and keep today's behavior byte-for-byte.
- **New `server/discover` handler.** Return supported versions, capabilities and server
  identity. The only fragment the versioning page shows is
  `{"capabilities": {"tools": {}, "extensions": {"io.modelcontextprotocol/tasks": {}}}}`.
  The proposed result, with all field names other than `capabilities` **[unconfirmed]**
  until checked against the `server/discover` page or `schema.ts`:

  ```json
  {
    "resultType": "complete",
    "supportedVersions": ["2026-07-28", "2025-06-18", "2025-03-26", "2024-11-05"],
    "capabilities": {
      "tools": {},
      "resources": {},
      "extensions": { "io.modelcontextprotocol/skills": {} }
    },
    "serverInfo": { "name": "linux-computer-use", "version": "1.6.0" },
    "instructions": "..."
  }
  ```

  **[unconfirmed]** Whether `instructions` still lives in the discover result in
  2026-07-28. The legacy `initialize` result keeps it either way.
- **A `_modern(result, ttl_ms, scope)` helper.** It adds `resultType`, `ttlMs` and
  `cacheScope` to modern-era results. Values:
  - `tools/list`: `cacheScope: "private"`, because the tool set depends on the user's
    `LCU_ALLOW_*` settings, plus a modest `ttlMs` such as 300000.
  - Skill and resource results: `cacheScope: "public"`, because their content is fixed per
    server version, with a long `ttlMs` such as 3600000.
- **Advertise the extension only in the modern era.** `initialize` keeps returning
  `{"tools": {"listChanged": false}}` alone, so a 2025-06-18 client never sees
  `skill://` resources it can't use.

  **[unconfirmed]** The versioning page says a party that supports an extension when the
  other doesn't "MUST either revert to core protocol behavior or reject the request". A
  client that sends `skills/list` without declaring the extension in `clientCapabilities`
  should probably still be served: the method only exists for clients that know it, and
  `resources/*` is core.

### The Skills extension itself

From the extension spec (beta):

- **Capabilities:** `capabilities.resources` is REQUIRED alongside
  `capabilities.extensions["io.modelcontextprotocol/skills"]`.
  - The extension has one setting, `directoryRead` (default `false`). It means the server
    implements `resources/directory/read`.
  - This design advertises `{}` and doesn't implement directory reads. Each skill's file
    list already comes back with the skill entry. Clients MUST NOT call
    `resources/directory/read` unless `directoryRead` is `true`.
- **`skills/list`** (paginated):
  - Result: `{resultType, skills: [Skill], nextCursor?, ttlMs, cacheScope}`.
  - With one or two skills, the whole list fits on one page and `nextCursor` is never sent.
- **`skills/get`:**
  - Params: `{uri}`, the SKILL.md URI.
  - Result: `{resultType, skill: Skill, ttlMs, cacheScope}`.
  - Unknown URI → `-32602`.
- **`Skill` entry:**
  - `uri`: the SKILL.md URI.
  - `frontmatter`: the parsed frontmatter as JSON. `name` and `description` are always
    present, and other author fields are passed through unchanged.
  - `resources`: an array of `{uri, digest, size}` covering **every** file, SKILL.md
    included. The alternative is the string `"dynamic"`; don't use it here.
- **`digest`:** `"sha256:" + 64 lowercase hex`, hashed over the file's raw bytes. `size` is
  the byte length. Hosts MUST verify both on every read and MUST NOT use unverified content.
- **URIs:** `skill://<skill-path>/<file-path>`.
  - The final segment of `<skill-path>` MUST equal `frontmatter.name`.
  - SKILL.md is required at the skill root.
  - The first segment is an authority and is never resolved over the network.
- **Reading:** files are fetched with plain `resources/read`, and reading SKILL.md doesn't
  activate the skill.
  - SKILL.md's `mimeType` SHOULD be `text/markdown`.
  - In `resources/list`, SKILL.md's `name` and `description` SHOULD be taken from its
    frontmatter.
- **Limits:** at most 512 files and 16 MiB per skill. Hosts MUST NOT prefetch files.
- **No notifications.** The page defines no `list_changed` for skills. Hosts detect change
  when a digest fails to match. That suits this server, whose skills only change between
  releases.

**[unconfirmed]** Whether supporting files must come back as `text` or `blob`. The resources
page shows both forms and the skills page doesn't say. Proposal:
- Return `text` when the bytes decode as UTF-8; otherwise return base64 `blob`.
- Keep the skill files UTF-8, LF line endings, no BOM, so the decoded text re-encodes to
  exactly the hashed bytes.

### Proposed `skill://` layout

| File | URI |
|---|---|
| `skills/desktop-control/SKILL.md` | `skill://linux-computer-use/desktop-control/SKILL.md` |
| `skills/desktop-control/references/waiting.md` | `skill://linux-computer-use/desktop-control/references/waiting.md` |
| `skills/desktop-control/references/troubleshooting.md` | `skill://linux-computer-use/desktop-control/references/troubleshooting.md` |

`linux-computer-use` is the authority and `desktop-control` is the skill name. Claude Code
would show the skill as `linux-computer-use:desktop-control` (its naming is
`<server>:<skill>`), using whatever name the user registered the server under.

## 2. New module: `server/skills.py`

Stdlib only: `hashlib`, `pathlib`, `mimetypes`, `base64`, `re`.

- `SKILLS_ROOT = Path(__file__).resolve().parent.parent / "skills"`. This works from a
  checkout and from the unpacked `.mcpb`, because `${__dirname}` is the bundle root and
  `main.py` sits in `server/`.
- `load()` runs once at startup and caches the result. For each `skills/<name>/SKILL.md`:
  - Read the raw bytes of every file under the skill folder.
  - Compute `sha256` and `size`.
  - Parse the frontmatter.
  - Build the `Skill` entry.

  Files are read once, so the digests always match what `resources/read` returns, even if
  someone edits a file while the server runs. An edit takes effect on restart.
- **Frontmatter parsing.** The stdlib has no YAML parser, so support only the subset the
  skill needs: a leading `---` block of flat `key: value` lines (optionally quoted scalars).
  Reject anything else at build time (section 3) rather than half-parse it at runtime.
  - This is a deliberate restriction, not a general YAML reader.
  - **[unconfirmed]** Whether hosts accept a frontmatter object containing only `name`,
    `description` and plain strings. The extension says the field is the frontmatter
    "converted to JSON unmodified", so a flat subset should be safe.
- `list_entries()`, `get_entry(uri)` and `read(uri)`:
  - `read` resolves the URI **only by exact lookup in the cached table**, never by joining
    it to a filesystem path. That rules out `..` and symlink tricks.
  - Unknown URIs raise `JsonRpcError(INVALID_PARAMS)`, i.e. `-32602`.
- **MIME types:** `text/markdown` for `.md`. Otherwise use `mimetypes.guess_type`, falling
  back to `application/octet-stream`.

Changes in `mcp_server.py`:
- Add `MCPServer.skills` (set from `main.py`).
- Add four handlers: `skills/list`, `skills/get`, `resources/list` and `resources/read`.
  They're served in the modern era only; legacy requests keep getting `METHOD_NOT_FOUND`.
- **`resources/list`** returns one entry per file, SKILL.md included. Entries carry:
  - `uri`, `mimeType` and `size`;
  - for SKILL.md, also `name` and `description` taken from the frontmatter.

  **[unconfirmed]** Whether skill files must appear in `resources/list` at all, or may be
  readable without being listed. Listing them is the conservative choice.

If `skills/` is missing or empty (a stripped-down install), don't advertise the extension
or the resources capability at all. Advertising either with nothing behind it would be
misleading.

## 3. Packaging: `scripts/build.sh` and `manifest.json`

- Add `skills` to the `zip -r` list in `scripts/build.sh`.
- Add a validation step next to the existing manifest check. It's plain Python, like the
  rest of the build. For each skill:
  - SKILL.md exists, and its frontmatter matches the supported subset;
  - `name` and `description` are present, and `name` equals the folder name;
  - every file is UTF-8 text with LF line endings and no BOM (or is intentionally binary);
  - there are 512 files or fewer, totaling 16 MiB or less.

  Fail the build on any violation.

  **[unconfirmed]** The Agent Skills naming rules (character set and length of `name`) are
  defined at agentskills.io, which I didn't fetch. The validator should enforce whatever
  that spec says. Lowercase letters, digits and hyphens is the safe assumption.
- `manifest.json`: the `.mcpb` manifest (version `0.2`) has no field for skills that I could
  find, so nothing changes there. **[unconfirmed]** whether a later manifest version adds
  one.
- Remember the limitation in the [summary](#summary): Claude Desktop won't use the bundled
  skill today. The build's closing message should keep suggesting `claude mcp add …` for
  Claude Code.

## 4. What the skill should say

The server already sends usage guidance as `INSTRUCTIONS` (`server/main.py:85`) on every
connection. The skill shouldn't just copy that. It's for task-level know-how that is too
long to send on every connection and is only needed while Claude is actually driving the
desktop.

Keep `INSTRUCTIONS` as it is for now: legacy clients, and every host that doesn't load MCP
skills, still need it. Once skill support is widespread, it can shrink to a pointer at the
skill.

Claude Code **ignores** `allowed-tools`, `hooks`, `model`, `context`, `!` commands and `@`
file references in MCP-served skills. The skill must work as plain instructions, with
supporting files read on demand.

### Draft `skills/desktop-control/SKILL.md`

```markdown
---
name: desktop-control
description: How to operate the user's Linux desktop with the linux-computer-use tools efficiently and safely - finding controls, batching steps, waiting for the UI, and avoiding input going to the wrong window. Use before any multi-step task in a desktop application.
---

# Operating the Linux desktop

## Prefer the accessibility tools
They work on background windows and never touch the user's mouse or keyboard.
1. `list_elements` on the window to see its controls.
2. `click_element`, `menu_select` ("File > Save As" in one call), `type_element`,
   `read_element_text` to act and read back.
3. Only when an app has no accessibility tree: `find_text` / `read_screen_text` (OCR),
   then coordinates. An image is the most expensive way to find something.

## Don't screenshot to check
Every action already returns which window has focus, any window or dialog that opened or
closed, and an image of only what changed. Read that before reaching for `screenshot`.

## Batch known steps
When the next several steps are known, send them as one `batch`. Use `origin_window` or
`origin_element` for coordinates relative to a window or canvas, and `path` steps to draw
a stroke in one go.

## Guard input
Give pointer and keyboard steps `window` or `expect_window`. A covered or unfocused window
then stops the batch instead of receiving the keystrokes. A result whose input method is
`pointer` or `keyboard` drove the user's own devices; if the user moves the mouse, the
batch stops - don't fight them for it.

## Wait on conditions, not time
Use `wait_for` (`element_exists`, `dialog`, `window_exists`, `text_equals`,
`screen_stable`...) rather than `wait`. It returns as soon as the UI is ready.
See references/waiting.md for settle behavior and tuning.

## Coordinates
Desktop pixels, (0,0) at the top-left of the whole multi-monitor desktop. Screenshots are
downscaled; the coordinates you pass are always full-resolution (see `get_desktop_info`).

## Safety
- Never type passwords, card numbers or other secrets; ask the user to do it.
- Confirm with the user before anything irreversible: sending, deleting, submitting,
  closing a window with unsaved work.
- If a tool says a component is missing, tell the user before running `setup`: installing
  can raise a password dialog on their screen. See references/troubleshooting.md.
```

### Supporting files

Each of these is loaded only when SKILL.md points to it.

- **`references/waiting.md`**:
  - what `settle_ms` and `quiet_ms` do;
  - when `screen_changed` is better than `screen_stable`;
  - that a long-running animation uses up the whole wait budget.
- **`references/troubleshooting.md`**:
  - the GNOME helper extension and reloading it;
  - focus being refused by the compositor;
  - what to do when `click_element` reports a coordinate mismatch between the
    accessibility tree and the window manager;
  - what each `setup` component installs.

## 5. Testing

### Unit tests, stdlib `unittest`, in `tests/`

Drive `MCPServer._handle` directly, the same way `tests/test_logic.py` tests other logic,
or pipe JSON lines through a subprocess running `server/main.py`.

1. **Legacy path unchanged.** `initialize` with `2025-06-18` returns exactly today's
   capabilities (no `resources`, no `extensions`). `skills/list` without the modern `_meta`
   returns `-32601`.
2. **Discover.**
   - `server/discover` advertises `resources` and `extensions["io.modelcontextprotocol/skills"]`.
   - A request carrying protocol version `1900-01-01` gets `-32022` with
     `data.supported` and `data.requested`.
3. **Digests.**
   - For each entry in `skills/list`, the `digest` equals the SHA-256 of the file on disk,
     and the `size` equals its byte length.
   - The first `resources` entry is SKILL.md.
   - The final segment of the URI matches `frontmatter.name`.
4. **Round trip.**
   - `resources/read` on every listed URI returns content whose UTF-8 encoding hashes to
     the listed digest. This catches a stray BOM or CRLF.
   - The SKILL.md `mimeType` is `text/markdown`.
5. **Errors.**
   - `skills/get` and `resources/read` on an unknown URI return `-32602`.
   - So do `..`-style URIs such as `skill://linux-computer-use/desktop-control/../../server/main.py`.
6. **Modern result fields.** Every modern-era result has `resultType: "complete"`, and
   `tools/list`, `skills/list` and `skills/get` also carry `ttlMs` and `cacheScope`.
7. **Build validator.**
   - It rejects: a name that doesn't match its folder, missing `description`, nested YAML,
     CRLF line endings.
   - It accepts the real skill.

### Manual check that Claude Code picks the skill up

Requirements from the Claude Code MCP docs:
- Claude Code **v2.1.331+**; **v2.1.332+** for the "View skills" item in `/mcp`.
- A plan or login where MCP skills are on: Pro, Max and Ultra by default. Team and
  Enterprise need an Owner to turn on "Skills over MCP".
- A supported model.

Skills aren't available in `claude -p`, GitHub Actions or the Agent SDK, so this check is
interactive. If the server was added before skill support existed, unset or set
`MCP_PROTOCOL_NEGOTIATION=auto`. **[unconfirmed]** The docs (seen only through a summary)
say that without it Claude Code may skip re-asking a stdio server for the newer revision
for 7 days.

1. Register the checkout as a stdio server:
   ```bash
   claude mcp add linux-computer-use -- python3 /path/to/linux-computer-use/server/main.py
   ```
2. Start with MCP debug logging:
   ```bash
   claude --debug=mcp
   ```
3. In `/mcp`, open `linux-computer-use`:
   - The **Protocol** row should show 2026-07-28. If the row is missing, the client fell
     back to the legacy handshake.
   - **View skills** should list `desktop-control`.
4. Type `/` at the prompt (or run `/skills`): `linux-computer-use:desktop-control` should
   appear.
   - **[unconfirmed]** whether `/skills` itself lists MCP skills or only the `/` menu does.
5. Ask for a desktop task, such as "open gedit and type hello". In the default permission
   mode Claude should ask before loading the skill. Approve it, then check `/context` for
   the skill.
6. Edit a skill file and restart the server: the new digest should trigger a fresh approval
   (approval is bound to the resource set).
7. If something fails, read `~/.claude/debug/<session-id>.txt`:
   - the server's stderr from `log()` lands there;
   - search for `[names]` if Claude Code rejected the skill name.
   - **[unconfirmed]** The `[names]` hint came from a summary of the skills page.

Negative check: install the built `.mcpb` in Claude Desktop. The tools should keep working,
and the skill is expected **not** to appear (see the [summary](#summary)).

## 6. Order of work

1. Dual-era protocol in `mcp_server.py`, with tests 1, 2 and 6, and no skill yet. This
   alone is worth shipping: it gives modern clients the right protocol.
2. `server/skills.py`, the four handlers, the skill files, and tests 3–5.
3. Build validation and bundling (test 7).
4. The manual Claude Code check. Then consider trimming `INSTRUCTIONS`.

## Open questions

All items marked **[unconfirmed]** above, collected:

- Full `server/discover` result shape (field names other than `capabilities`), and whether
  `instructions` lives there.
- Whether 2026-07-28 is final or a release candidate, and whether it changes JSON-RPC
  batching or stdio framing.
- Whether the server may serve `skills/*` to a client that didn't declare the extension in
  `clientCapabilities`.
- Text vs. blob for skill supporting files.
- Whether skill files must be listed in `resources/list`.
- The Agent Skills `name` rules (agentskills.io, not fetched).
- Whether a later `.mcpb` manifest version declares skills, and whether Claude Desktop will
  support MCP skills from extensions.
- From Claude Code docs read partly through a summary:
  - the `MCP_PROTOCOL_NEGOTIATION` 7-day behavior;
  - whether `/skills` lists MCP skills;
  - the `[names]` debug-log hint.
- Release status:
  - The Nov 24, 2026 public-beta date comes from third-party coverage; no Anthropic page I
    read states it.
  - The extension spec page is labeled **Beta**, while some coverage calls SEP-2640 Final.
  - This design treats the extension as beta.

## Sources

Primary, read directly:
- MCP Skills extension spec (Beta): https://skills.extensions.modelcontextprotocol.io/specification/beta/skills
- MCP 2026-07-28 changelog: https://modelcontextprotocol.io/specification/2026-07-28/changelog
- MCP latest changelog (same content as 2026-07-28): https://modelcontextprotocol.io/specification/latest/changelog
- MCP 2026-07-28 versioning and compatibility: https://modelcontextprotocol.io/specification/2026-07-28/basic/lifecycle
- MCP 2026-07-28 resources: https://modelcontextprotocol.io/specification/2026-07-28/server/resources
- MCP 2025-11-25 changelog: https://modelcontextprotocol.io/specification/2025-11-25/changelog
- Claude Code, MCP: https://code.claude.com/docs/en/mcp
- Claude Code, skills: https://code.claude.com/docs/en/skills
- Claude Code, debugging configuration: https://code.claude.com/docs/en/debug-your-config

Secondary, for cross-checking only:
- "Skills over MCP: the wire format behind the new extension" (dev.to): https://dev.to/dani_avila7/skills-over-mcp-the-wire-format-behind-the-new-extension-10mm
- "Anthropic Launches Skills Over MCP Beta" (dev.to): https://dev.to/jimclydegm/anthropic-launches-skills-over-mcp-beta-7hm
- "Skills over MCP (SEP-2640) explained": https://www.algomindset.com/blog/skills-over-mcp-sep-2640-explained

Not fetched, but referenced by the spec:
- SEP-2640: https://modelcontextprotocol.io/seps/2640-skills-extension
- Agent Skills spec: https://agentskills.io/specification
- Extension repo: https://github.com/modelcontextprotocol/ext-skills

# Narrator

Claude Code already has a native screen-reader mode (`--ax-screen-reader`, v2.1.181+),
and it is good: labeled linear text, numbered permission menus, tables read as
sentences, a bell when Claude needs you. Narrator exists for what that mode's own
documentation and its most vocal blind users say is still missing:

- **Navigation.** A long session is one flat scrollback. Narrator serves a local web
  page with one heading per turn, so you jump 40 turns with your screen reader's
  heading key instead of reading through everything. (Native OSC 133 jump markers
  don't work in macOS Terminal or WezTerm at all.)
- **Review.** Native mode prints raw tool activity. Narrator renders each tool call as
  one plain sentence ("Edited server.py: +12 −3 lines") with the full diff underneath
  as navigable, textual hunks, and command output in collapsible sections.
- **Distinct sounds.** The native bell is one sound for three meanings. Narrator plays
  three different earcons: done, needs input, error. When native mode's bell is
  active, Narrator suppresses only its duplicate "done" cue.

Evidence for these gaps: Anthropic's accessibility docs (Known limitations),
[issue #70425](https://github.com/anthropics/claude-code/issues/70425), and
arXiv:2506.13270 (16 screen-reader users; they asked for a unified view, real
headings, and optional sound cues).

Prior art, credited gladly: [claude-sonar](https://github.com/vylasaven/claude-sonar)
and [RaivisDejus/claude-code-plugins](https://github.com/RaivisDejus/claude-code-plugins)
both built hook-based TTS layers. Narrator's differences: the navigable review page,
announcement discipline (one announcement per state transition, never per token or
block), and honest failure states (a dead server says "Disconnected", it never
silently shows "Working").

## Scope, stated plainly

v1 is macOS + VoiceOver tested, single machine, local only. Windows screen readers
(NVDA 65.6% usage share, JAWS 40.5% primary) are the majority reality and are NOT yet
tested; an NVDA pass gates any public listing. The transcript format Narrator tails is
undocumented and may drift; the parser is tolerant by design and hook payloads carry
the essentials.

## Install

Requires macOS, Python 3.9+, and Claude Code with hooks support.

Option A, plugin directory (newer Claude Code versions):

```bash
claude --plugin-dir /path/to/narrator
```

Option B, project hooks (works on any hooks-era version): merge the seven hook
entries from `hooks/hooks.json` into your project's `.claude/settings.json`,
replacing `${CLAUDE_PLUGIN_ROOT}` with the absolute path to this directory.

Then start a Claude Code session. Narrator prints one line:

```
Narrator accessible page: http://127.0.0.1:4649/s/<session>?t=<token>
```

Open it in your browser. The token is per-boot, stored at `~/.narrator/token`
(0600). Without it, every page and API returns 403.

## What your screen reader gets

- `role="status"`: a single state word: Ready / Working / Needs input / Done /
  Error / Stalled / Ended. "Updated Ns ago" text sits outside every live region.
- One visually-hidden `aria-live="polite"` announcer, written exactly once per state
  transition (turn complete with the reply's first line, needs-input with the prompt
  text, error, stalled, reconnected). Content updates never touch it.
- The conversation history has no live semantics at all: navigate it on your terms
  with headings (`VO+Cmd+H`, or `H` in NVDA browse mode).
- Turn articles are append-only; only the newest turn's node ever updates, so your
  reading position in older turns survives refreshes.

## Configuration

`~/.narrator/config.json`:

```json
{ "sounds": true }
```

Set `"sounds": false` to disable earcons. `NARRATOR_PORT` changes the port (default
4649). Sounds are synthesized to `~/.narrator/sounds/` at first boot.

## Security notes

Localhost-only (127.0.0.1 bind), per-boot bearer token on every route except
`/health`, all transcript- and hook-derived text HTML-escaped server-side, strict
CSP (`default-src 'none'`), 512KB payload cap, no external requests, no telemetry.

## Failure honesty

If hooks stop arriving and the transcript stops growing for 45s while status says
Working, status flips to Stalled and announces once. If the page loses the server
for 30s, it announces "Narrator lost contact" and shows Disconnected. Every hook
run re-checks the server and respawns it if dead.

## Roadmap

- v1.1: NVDA-on-Windows smoke test (gates listing), multi-session index polish,
  question-option rendering from AskUserQuestion dialogs, accessible install flow.
- v2: Windows for real (packaging + SAPI/winsound audio), humanized MCP tool names,
  steering from the page behind a two-step explicit confirm (free text is never
  parsed as approval; zero unintended approvals is a stop-ship metric).
- v3: upstream the gaps to Claude Code itself (humanized summaries, per-channel
  bells, turn separators). If native mode absorbs Narrator's features, that is the
  goal state, not a defeat.

## Test protocol

See `VOICEOVER-TEST.md` for the seven-step acceptance run, and `tests/` for the
automated suite (state machine, summaries, escaping). Automated checks verify the
DOM contract; they do not verify announcements. Only screen-reader runs and, above
all, blind developers doing real work validate this project.

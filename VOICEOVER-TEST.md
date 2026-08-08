# Narrator acceptance test: VoiceOver, screen curtain on

Run all seven steps, twice, before calling v1 done. Turn on VoiceOver (Cmd+F5) and
screen curtain (VO+Shift+F11) so the display is black: if a step needs your eyes,
it fails.

Setup: Safari open, a terminal running Claude Code with the Narrator hooks active.

0. **Cold start, unaided.** Start `claude` in a project. Read the terminal with
   VoiceOver until you find the "Narrator accessible page" line. Open that URL in
   Safari. You should land on a page titled Narrator and hear the session named.
   PASS = you reached the page without sighted help.

1. **One announcement per turn.** In the terminal, ask Claude something real
   ("summarize this repo"). Switch to Safari. You should hear exactly one
   announcement when the turn completes ("Claude finished. ..."), and the status
   word should read Working then Done. PASS = no mid-turn chatter, exactly one
   completion announcement.

2. **Heading navigation.** After a few turns, use VO+Cmd+H to jump between turn
   headings ("Turn 3: Claude"). PASS = each press lands on the next turn, newest
   last.

3. **Diff review.** Ask Claude to edit a file. On the page, find the tool sentence
   ("Edited x: +N −M lines"), expand its details disclosure, and read the diff
   hunks line by line with VO reading commands. PASS = plus and minus lines are
   read as text, no color needed.

4. **Needs input.** Trigger a permission prompt (ask Claude to run a command that
   needs approval). PASS = you hear the needs-input earcon and one announcement
   containing the permission text, and status reads "Needs input", all without
   touching the terminal.

5. **Failure honesty.** Kill the server: `pkill -f narrator_server`. Within ~30s
   the page must announce lost contact and status must read Disconnected; it must
   NOT keep saying Working. Send Claude another prompt: the hook respawns the
   server; the page should announce reconnection on its next successful poll.

6. **Terminal-only awareness.** Put focus in the terminal and leave it there for a
   full task. PASS = the earcons alone told you when Claude finished and when it
   needed you; you never had to check the page to know the state.

Log results per step, per run. Any FAIL is a fix-before-demo item. Remember what
this proves and what it does not: a sighted person with VoiceOver validates the
mechanism; only blind developers doing real work validate the product.

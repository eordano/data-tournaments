# bugsweep-aug27 — multi-source campaign, window 2026-08-19 .. 2026-08-27 (window 1 of the "last two weeks" ask)

**Pin:** unity-explorer `dev` @ `1bc78c0fac7bcd838a9a8a3a9c2658410a6848f4` (2026-09-03, "fix: anr pulse host resolution (#9940)").
Same pin as the sibling campaign `~/workspaces/bugsweep-sep04` (window 2026-08-28..09-03, IN FLIGHT in another
session — never touch its worktrees, its `wt-compile/`, its lock `~/.bugsweep-sep04-compile-lock`, or its
`~/.dcl-rig/bugsweep-sep04-*` logs). This campaign's lock: `~/.bugsweep-aug27-compile-lock`; its worktrees:
`~/workspaces/bugsweep-aug27/wt-<slug>` on branch `bugsweep/<slug>` from the pin.

Cite mirror files at the pin (`git -C ~/github.com-decentraland/unity-explorer show <pin>:<path>`,
`git -C ~/github.com-decentraland/unity-explorer grep -n <pat> <pin> -- <glob>`). The mirror is READ-ONLY (never
commit / checkout / stash in it). Other repos are read at their mirror HEAD (record the sha per row):
launcher-rust `07bfd46` (2026-09-02) · creator-hub `0d42d055` (2026-09-03) · places `752d335` (2026-09-02) ·

---
name: polish
description: Make Stealth's interface feel polished. Tests the real interface from the demo with several kinds of tester, keeps one list of problems with proof, fixes the worst first, and repeats with fresh testers until a round finds nothing a normal user would notice. Use when asked to polish, smooth, tidy or "make it feel finished".
---

# Polish

A loop of test, list, fix, check, repeated with fresh eyes. It finds and fixes what a normal
person would notice. It does not redesign anything.

## Limits (never cross these)

- Keep the current design: colours, layout, type, wording style. Don't invent changes.
- One quick, consistent motion style: most movement under 250 ms; nothing that makes moving
  between pages feel slower; everything respects reduced motion.
- Don't touch sending rules, letters, encryption, signing or the updater. A bug found there is
  reported, not fixed.
- Demo or a throwaway `STEALTH_HOME` only (`tools/polish_lab.py` does this). Never the real
  profile, never a real email.
- Strict Content-Security-Policy: no inline styles or scripts, no CDN, no web fonts.
- Work on a branch; finish with a **draft** pull request. Don't merge or release.
- No paid credits. If a usage limit is hit, save progress in HANDOFF.md and carry on when it resets.

## Before the loop

1. Read `CLAUDE.md` (the interface checklist) and `HANDOFF.md`.
2. New branch from the latest work. Run the checks so you start green.
3. Film "before" clips of the theme switch and a page change (`film` in `tools/polish_lab.py`).
4. If the person named things to start with, do those first and test them.

## The loop (up to 5 rounds)

1. **Test.** Start separate testers, each a fresh agent that has not seen any earlier list, each
   driving the demo in a real browser through `tools/polish_lab.py`:
   - a first-time user who isn't technical;
   - a daily user in a hurry;
   - a keyboard and screen reader user (`tab_order`, roles, names, focus rings, live regions);
   - someone on a small or 150% scaled screen (`width=1024, height=640, scale=1.5`, and smaller);
   - someone on a slow laptop (`slow=4`);
   - a picky designer (alignment, spacing, consistency, light and dark).
   Codex tests and reviews independently as well (`AI_TEAM_WORKER=1 codex exec ...`, read-only).
   Each tester clicks everything on their route in dark and light, films animations and checks
   them frame by frame, and reports problems only: what, where, severity
   (blocker / major / minor / nit), and proof (a frame, a measurement, an error line).
2. **List.** One list for the round: merge duplicates, drop anything that is taste rather than
   a fault, drop anything outside the limits (report those separately).
3. **Fix.** Worst first. Add a test where it makes sense (`tests/test_motion.py`,
   `tests/test_visual.py`, page tests). Check each fix in the browser again, not just in tests.
4. **Checks.** `pytest -W ignore`, `ruff check .`, `ruff format --check .`, `mypy`. Commit.
   Update HANDOFF.md.
5. **Again**, with fresh testers. **Stop** when a full round finds nothing a normal user would
   notice, or after 5 rounds.

## At the end

A draft pull request that shows: what each round found and fixed, short before and after clips
of the theme switch and page changes, the decisions made, and anything left.

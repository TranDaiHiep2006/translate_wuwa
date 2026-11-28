# P4 - Fix real-game bugs: stale overlays, missing dialogue translation, garbage translations, overlay style

## Context
Repo: D:\translate_wuwa. GitHub: https://github.com/TranDaiHiep2006/translate_wuwa
P3 is done and pushed (HEAD 814a643, 15 commits, pytest 178 passed).
P4 fixes ONLY bugs found in the first real-game test on 2026-11-28. No new features.
Read PROJECT_CONTEXT.md and REPORT.md first. Reply in English only, always.

## Evidence - the three real-game screenshots
The user copied them here (local only, they contain the player's User ID):
  tests/fixtures/real/real_1_open_world.png
  tests/fixtures/real/real_2_dialogue_mulan.png
  tests/fixtures/real/real_3_stale_overlays.png
NEVER commit these three files to GitHub. Add tests/fixtures/real/ to .gitignore
if it is not there already. For committed regression tests, recreate the failing
cases as Pillow fixtures (like the P1/P2 fixtures) or as unit tests on the
offending strings, never by committing the real screenshots.

What the screenshots show:
1. real_1: two black overlay boxes in the middle of the screen showing
   "User ID: 906042256" - the game's permanent watermark from the bottom-right
   corner, OCR'd and drawn at the wrong position, and never removed.
2. real_2: dialogue with Mulan, "Hello, welcome to Jinzhou City." - NO
   translation overlay at all, while TRANSLATING is on.
3. real_3: stale blocks from the Terminal menu screen still visible during
   gameplay ("User ID: Team Resonator Bank", "Rank 7", "Thang 26 7"), garbage
   translations ("MAX Ca ngoi Acent Hallowed reach Expration: 100%",
   "Lahai-Roi: Bang tai cac tu cuoi", "Tran That"), and the dialogue line
   "Last but not least, thank you for choosing our services." still in English
   with no translation.

## Baseline first
Run python -m pytest -q. Expect 178 passed, 0 failed. Record the count.
Do not change code until the baseline is green.

## A. Stale overlays never disappear (highest priority)
Suspected root cause, VERIFY in code before fixing: P3 replaced the periodic
full-frame OCR with the tiled refresh, so _merge_with_known_blocks in
src/pipeline.py never receives a full-screen confirmation, and old blocks are
kept forever (a block is removed only after two confirmations from a refresh
that knows the whole screen).
Fix the real mechanism, in this order of preference:
  1. Make the tiled refresh also confirm absence: a tile that contains no text
     confirms that the blocks inside it are gone, so the same two-confirmation
     removal applies per tile.
  2. If that is not reachable, add a time-based removal: a block that has not
     been re-confirmed for more than 3 seconds is removed, and log the removal.
Do not just clear all overlays on every frame (that would flicker).
Regression test: build the scenario from real_3 (Terminal blocks, then a frame
without them) and assert the Terminal blocks are gone after the refresh cycle.
The test must fail on the P3 code and pass after the fix.

## B. Dialogue is not translated (the main use case)
Diagnose on real_2 before fixing. For that image, log every pipeline stage:
how many lines the OCR found and their confidences, how many the filter kept
and dropped and why, how the lines were grouped, whether the dialogue block
reached the translator, and what the overlay received.
Check these suspects in order: the debounce against the typing effect, the
dialogue area being outside the ROI/per-region mapping, the confidence
threshold on white text over a dark translucent dialogue box, the speaker
grouping swallowing the line.
Fix the real cause found by that diagnosis, not all suspects at once.
Regression test: a fixture with the same layout (speaker name above, one
dialogue line below, white text on a dark translucent box) must produce a
Vietnamese overlay for the dialogue line.

## C. Overlay style - white text on a semi-transparent background
The user explicitly asked for this: the current fully opaque black background
(text #FFD54F, background #000000, background_alpha 255) looks bad.
Change the config defaults in config/config.yaml: text_color #FFFFFF,
background_alpha 160 (semi-transparent), speaker color kept distinct from the
body text but readable on a translucent background.
Keep the old opaque look reachable by config only (background_alpha 255).
Verify with scripts/render_overlay_demo.py and inspect the demo image.
Update README.md section 6 with the new defaults.

## D. Permanent on-screen noise must never be translated or overlaid
Add an ignore-pattern list in config (new key, e.g. ignore_patterns) with
regexes, and drop matching OCR lines before grouping:
  User ID: \d+          (the game watermark, bottom-right, always on screen)
  Activate Windows
  Go to Settings to activate Windows
A dropped line is never translated, never overlaid, never written to history.
Add unit tests for each pattern, including "User ID: 906042256".

## E. Do not translate short UI fragments, protect dates
The garbage in real_3 comes from translating fragments: "MAX Ca ngoi Acent
Hallowed reach Expration: 100%", "Tran That", "Comment", "Thang 26 7".
  1. Generalise the UI-label rule: a block of 1-2 words with no sentence
     structure is kept in English, not only the words in config/ui_labels.yaml.
     The existing _is_ui_label check stays, this is an additional rule.
  2. Date protection: "May 26" must never become "Thang 26 7". Extend the
     number placeholder protection to month names, so a date is translated as
     a whole ("26 thang 5") or kept as "May 26".
Add tests with the exact offending strings from real_3.

## F. Speed - measure on the real frames, then optimise only what is slow
The user reports the speed is not good but sent no HUD numbers, so measure
first. Add a persistent timing log: append one line per cycle to
data/timings.log with diff/ocr/translate/total in ms and kept/dropped counts,
so the next real-game test can send numbers instead of impressions. Keep the
F9 HUD as it is.
Measure the OCR + pipeline on the three real screenshots (median of 5 runs)
and report the table. Optimise the slowest stage ONLY if it measures slower
than the P3 fixture numbers (in-game ROI median 104.5 ms, tiled median
478.3 ms). Do not optimise blindly.

## Out of scope
No new features. No engine change (Argos stays), no capture change (dxcam
first, mss fallback), no GPU OCR, no real second-monitor test.

## Finish
Run the full suite: at least 186 passed (178 kept + at least 8 new), 0 failed.
Update PROJECT_CONTEXT.md and README.md for every behaviour change.
Append the P4 REPORT to REPORT.md in English and paste it in chat in English
only, never Chinese. The report must contain: the baseline pytest count, the
verified root cause of the stale overlays, the per-stage diagnosis of the
missing dialogue translation, before/after evidence for each of A-E, the timing
table on the real screenshots, the new tests, the files changed and the
commits. Commit and push to main.

## Acceptance criteria
- Blocks from a previous screen are gone after the refresh cycle (real_3 case).
- The dialogue fixture translates: a Vietnamese overlay appears over the line.
- "User ID: 906042256", "Activate Windows" and "Go to Settings to activate
  Windows" never appear as overlays and never enter the history file.
- The exact strings "MAX Ca ngoi Acent Hallowed reach Expration: 100%",
  "Tran That" and "Thang 26 7" no longer appear; "May 26" is handled correctly.
- Overlay demo shows white text on a semi-transparent background.
- data/timings.log exists and records per-cycle stage timings.
- pytest passes fully with no regression from the 178 P3 tests.
- The tool still translates offline and still reads only the screen (no game
  memory, no injection, no DLL, no game file modification).
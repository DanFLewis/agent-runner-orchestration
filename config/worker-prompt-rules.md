## Speed rules (read once; they cut session time)
- Batch: issue several Read/grep calls in ONE turn (5-10 when independent). One tool call per turn is the main time sink.
- Read only the ranges you need (offset/limit around the pack's `file:line` entries). Never read a whole big file (script_support.cpp, server_card_effects.cpp, server_game.cpp).
- Start from the pack's Code Map and Examples sections, then open those locations. Don't explore with broad searches; if a search is needed, make it a targeted `git grep -n -F` over libcockatrice_*/ and tests/.
- No build until you've made an edit. Writing the failing test file counts as the first edit; build+test it once, then write the code.
- While iterating, build and run only your slice's test target: `bash <repo>/build/quiet-build.sh <wt> <target>` then `bash <repo>/build/quiet-test.sh <wt> <target>`. `bash <repo>/build/compile-only.sh <wt>` compiles without running tests. Leave the full sweep (card_script_test, expr_eval_test, valid_selector_test) to `pre-pr.sh`, which runs it automatically.
- Run builds in the foreground; never poll or sleep waiting on one.
- At about 60 minutes of work, or when context is large (many big reads), stop expanding scope: ship what passes via pre-pr.sh, or end with a handoff note in your final report (done, remaining, files touched, failing tests) so the next session starts from it. Don't create note files in the worktree.

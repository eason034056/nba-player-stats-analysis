# SPO-159 post-merge follow-ups

## Summary

`train_baseline` now writes the command that was actually run, the git SHA, and the `build_dataset` command that produced the input file. Passwords in those strings are masked. The trainer still does not query a database. The JSON says the numbers come from the input file, and whether that file was a database export, instead of a permanent `PENDING`. `ablation_injury` records its own command and git SHA the same way. `render_report` raises `AblationError` and names the key when a key is missing.

The checked-in files `docs/decisions/SPO-158/baseline_metrics_synthetic.json`, `docs/decisions/SPO-158/baseline_metrics_real.json`, and the SPO-155 decision files were not regenerated.

## Changes

| File | Change |
| --- | --- |
| `backend/app/ml/train_baseline.py` | `command` is rebuilt from argv. `code_version` is `--code-version`, else `git rev-parse --short HEAD`, else `unknown`. `dataset_export_command` comes from the Parquet sidecar `command` / `argv` (or `dataset_export_command` / `export_command`), else `--dataset-export-command`, else null. `ran_against_database` stays false. New `input_from_database_export` is true, false, or null. |
| `backend/app/ml/ablation_injury.py` | Same `command` and `code_version` on the ablation payload. `render_report` raises `AblationError` for a missing key. |
| `backend/tests/test_spo158_ml_baseline.py` | The fresh-run assertion no longer expects `PENDING`. |
| `backend/tests/test_spo159_post_merge_followups.py` | Behaviour tests for the new fields and the missing-key error. |

`build_dataset.py`, `sources.py`, and `game_odds.py` were not edited. `build_dataset` still does not write a `command` or `argv` key. The trainer reads those keys when a sidecar has them.

## Why

A library call with no argv still stores `DOCUMENTED_COMMAND`. A real CLI run used to store that same sample command, and `real_database_metrics` stayed `PENDING`, so a real run had to be edited by hand. The trainer never opens a database, so the honest statement is that the numbers come from the input file. `render_report` indexed the payload directly, so a missing key was a bare `KeyError`.

## Tests

Updated assertion: `test_synthetic_run_matches_the_hand_calculation` in `backend/tests/test_spo158_ml_baseline.py`. It no longer expects `metrics["real_database_metrics"] == "PENDING"`. It expects `ran_against_database` false, `input_from_database_export` null, and no `PENDING` in the fresh-run status text.

Left as-is: `test_committed_metrics_file_matches_a_fresh_run` still expects `committed["real_database_metrics"] == "PENDING"`, because the committed synthetic file was not edited.

Full backend suite, from `backend/`, against a throwaway Postgres 16 on `127.0.0.1:5441` with `DATABASE_URL` set to that server and `psql` on `PATH`: **2181 passed, 17 skipped, 4 xfailed, 0 failed** (159.58s). Docker was not available, so Postgres 16.15 from the Ubuntu packages was started on port 5441 instead of a `postgres:16-alpine` container. `TestVpcIdConsole` (3 tests) skipped because `terraform` is not on `PATH`. Those three fail on a machine where terraform is installed, including a clean `origin/dev`.

## Mutation check

Each fix was broken on purpose, the guarding test went red, and the file was restored. `cmp` against the pre-mutation copies matched.

| Broken behaviour | Test that went red |
| --- | --- |
| `command` forced back to `DOCUMENTED_COMMAND` | `test_cli_command_reflects_the_args_and_masks_a_dsn` |
| `mask_argv` returned the raw argv | that test, and `test_a_password_flag_value_is_removed_from_the_command` |
| missing git returned `git-broken` instead of `unknown` | `test_code_version_uses_git_and_falls_back_when_git_is_absent` |
| sidecar `command` ignored | `test_sidecar_command_wins_over_the_cli_option` |
| `--dataset-export-command` ignored | `test_cli_option_is_used_when_the_sidecar_has_no_command` |
| status text forced back to `PENDING` | `test_library_call_keeps_the_documented_command` and `test_synthetic_run_matches_the_hand_calculation` |
| ablation `command` forced back to the sample | `test_ablation_command_and_code_version_follow_the_argv` |
| ablation `--code-version` ignored | same test (`abc1234` vs the git SHA) |
| missing report key raised `KeyError` again | `test_render_report_names_a_missing_key` |

## Blast radius

No frontend, script, or notebook reads these keys. Writers and readers:

- `backend/app/ml/train_baseline.py` writes `command`, `code_version`, `dataset_export_command`, `ran_against_database`, `input_from_database_export`, `real_database_metrics`, `dataset_kind_note`.
- `backend/app/ml/ablation_injury.py` writes `command`, `code_version`, `ran_against_database`, `dataset_kind_note`. `render_report` reads the report keys.
- `backend/tests/test_spo158_ml_baseline.py` reads the fresh-run status and the committed synthetic file.
- `backend/tests/test_spo155_injury_feature_ablation.py` calls `render_report` for the existing type errors.
- `backend/tests/test_spo159_post_merge_followups.py` covers the new behaviour.
- `docs/decisions/SPO-158/baseline_metrics_synthetic.json` and `baseline_metrics_real.json` are historical outputs. They were not edited. The real file already has hand-written `dataset_export_command` and `code_version` keys.

## Follow-ups

- When `build_dataset` writes `command` or `argv` into `<file>.meta.json`, the trainer will pick it up. Until then, pass `--dataset-export-command`.
- Do not edit `docs/progress.md` in this PR.

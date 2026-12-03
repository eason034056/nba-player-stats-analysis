# SPO-166 post-merge follow-ups

## Summary

A failed `--out` write no longer prints `user:password@host` when the path has no `://`. The host stays. A clock (`12:30@venue`), a jersey (`player:23@team`), and an address (`Alice:bob@example.com`) stay. `str(path)` still equals the path that is opened. The file is still written to that path.

`--code-version` strips the same whitespace in the JSON field and in the recorded command. `v1.2.3` plus a newline is `v1.2.3` in both. A rejected value is still `unknown` in the field and `***` in the command.

Env names whose `_` parts are plural secret words are masked. `MY_API_KEYS`, `MY_PASSWORDS`, `MY_TOKENS`, and `MY_SECRETS` lose the value. `PRIMARY_KEY`, `PRIMARY_KEYS`, `DONKEY`, `HOCKEY`, `MY_TOKENIZER`, and `PASSWORDLESS` do not. `pass = 3` stays.

`split_two_seasons` raises `RetrainError` when any row's `league` is not `nba`. NBA rows still split the same way. `as_date` converts an aware datetime to UTC and returns that calendar day. A naive datetime, a `date`, or a `YYYY-MM-DD` string keeps the written day, which is how `build_dataset` stores `games.date`. No metrics JSON file was rewritten.

`_assert_shared_values` in `ablation_openers.py` already raised `OpenerAblationError` and named the missing column. That path is now tested. The helper's behaviour was not changed.

## Changes

| File | Change |
| --- | --- |
| `backend/app/dsn.py` | `redact_secrets` also masks a careful scheme-less `user:password@host`. New `redact_scheme_secrets` is the old scheme-URL and `password=` redactor. `str()` of `--out` uses that, so the opened path and `str(path)` still agree. |
| `backend/app/ml/train_baseline.py` | Failed `--out` stderr uses `_redact_provenance`. `--code-version` strips whitespace before the command token is judged. Plural secret parts and the `API` + `KEYS` compound are masked. |
| `backend/app/ml/ablation_injury.py` | Failed `--out` stderr uses `_redact_provenance`. |
| `backend/app/ml/retrain_two_seasons.py` | Same stderr redaction. `split_two_seasons` requires league `nba`. `as_date` documents and applies the UTC day for an aware datetime. |
| `backend/tests/test_pr144_provenance_qa4.py` | QA patch A. The newline hold now expects `v1.2.3` in the command, because the field and the command strip the same way. |
| `backend/tests/test_spo161_qa3_both_flags.py` | QA patch B, applied as written. |
| `backend/tests/test_spo166_post_merge_followups.py` | Tests for the newline, plural env names, the stderr call, the opener helper, league `nba`, and the UTC day. |

## Why

`redact_secrets` masked `postgresql://user:password@host` and left `user:password@host` in the `Not a directory` text. Putting that same mask on `str(path)` would have made `str(path)` differ from the file that is opened, which the third-pass hold forbids. Error text uses the wider redactor. `str(path)` keeps the narrow one.

The field stripped `v1.2.3\n` and the command did not, so the JSON said `v1.2.3` and the command said `***`. Both strip now.

`MY_API_KEYS` is `MY`, `API`, `KEYS`. `KEYS` is not a bare part, because `PRIMARY_KEYS` is not a secret. The pair `API` + `KEYS` is.

## Tests

From `backend/`, `DATABASE_URL=postgresql://novig:novig@127.0.0.1:5441/novig_nba`, `PGHOST` and `PGHOSTADDR` unset, `/tmp/spo159-venv`:

**2295 passed, 17 skipped, 4 xfailed, 0 failed** (157.41s).

`ruff check backend --select E9,F63,F7,F82` passed.

`TestVpcIdConsole` (3 tests) skipped because `terraform` is not on `PATH`. Those three fail on a machine where terraform is installed, including a clean `origin/dev`. They are not part of this change.

Focused run before the full suite: 142 passed (qa, qa2, qa3, qa4, SPO-166, SPO-161 flag parse, placeholder openers, two-season retrain, RDS mask).

## Mutation check

Each break was restored before the full suite. The two tests passed again after the restore.

| Broken behaviour | Test that went red |
| --- | --- |
| `redact_secrets` returned only the scheme-URL redactor | `test_leak4_error_text_prints_a_schemeless_password` (`qa-url-sentinel` still in the errno text) |
| Removed the `API` + `KEYS` compound | `test_plural_secret_env_names_are_masked` (`qa-env-sentinel` still in `MY_API_KEYS=...`) |

## Skipped patch hunks

None. Patch A (`test_pr144_provenance_qa4.py`) applied. One hold line was edited after the patch: `v1.2.3\n` must appear in the recorded command, because item 2 makes the field and the command agree. The file's opening note no longer says that leak test is expected to fail. Patch B (`test_spo161_qa3_both_flags.py`) applied with no edit.

`ablation_openers.py` was not edited. SPO-164 was not on `origin/dev` (`19b7725`), so the league check is new here.

No metrics JSON was regenerated. The string and naive-date paths of `as_date` are unchanged, so existing exports split on the same written day.

## Follow-ups

None for this ticket. `pass=` and `token=` are still not masked by `redact_secrets`. Recorded commands and failed-write stderr mask them through `_redact_provenance`.

## Progress notes (for the docs PR)

SPO-166 is a small follow-up on `dev` after #144 and #145. Failed output writes hide a scheme-less password without changing the path that is opened. Code version text agrees after a newline. Plural secret env names are masked. The two-season split requires league `nba`, and an aware datetime uses the UTC day. Full backend suite: 2295 passed, 17 skipped, 4 xfailed.

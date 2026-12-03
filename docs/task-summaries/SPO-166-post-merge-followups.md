# SPO-166 post-merge follow-ups

## Summary

A failed `--out` write no longer prints `user:password@host` when the path has no `://`. The host stays. A clock (`12:30@venue`) and a one- or two-digit jersey (`player:23@team`) stay. `mailto:user@example.com` stays. `mailto:user@localhost` is masked, because `localhost` has no dot. `Alice:bob@example.com` is masked: it is the same shape as a letter password on a dotted host. A plain `alice@example.com` has no colon and stays. `str(path)` still equals the path that is opened. The file is still written to that path.

`--code-version` strips the same whitespace in the JSON field and in the recorded command. `v1.2.3` plus a newline is `v1.2.3` in both. A rejected value is still `unknown` in the field and `***` in the command.

Env names whose `_` parts are plural secret words are masked. `MY_API_KEYS`, `MY_PASSWORDS`, `MY_TOKENS`, and `MY_SECRETS` lose the value. `PRIMARY_KEY`, `PRIMARY_KEYS`, `DONKEY`, `HOCKEY`, `MY_TOKENIZER`, and `PASSWORDLESS` do not. `pass = 3` stays.

`split_two_seasons` raises `RetrainError` when any row's `league` is not `nba`. NBA rows still split the same way. `as_date` converts an aware datetime to UTC and returns that calendar day. A naive datetime, a `date`, or a `YYYY-MM-DD` string keeps the written day, which is how `build_dataset` stores `games.date`. Call sites read the `date` column, not `datetime_utc`. An aware tip at 19:00 in New York is the next UTC day, so a tip instant must not be passed in. No metrics JSON file was rewritten.

`_assert_shared_values` in `ablation_openers.py` already raised `OpenerAblationError` and named the missing column. That path is now tested. The helper's behaviour was not changed.

## Changes

| File | Change |
| --- | --- |
| `backend/app/dsn.py` | `redact_secrets` masks a scheme-less `user:password@host`. Kept text is only a 1–2 digit jersey on a host with no dot, or `mailto:` letters on a dotted host with no port, path, query, or fragment. A tail of `:`, `/`, `?`, or `#` is masked first, including a password that contains `@` or `:`. `str()` of `--out` still uses the scheme-only redactor. |
| `backend/app/ml/train_baseline.py` | Failed `--out` stderr uses `_redact_provenance`. `--code-version` strips whitespace before the command token is judged. Plural secret parts and the `API` + `KEYS` compound are masked. |
| `backend/app/ml/ablation_injury.py` | Failed `--out` stderr uses `_redact_provenance`. |
| `backend/app/ml/retrain_two_seasons.py` | Same stderr redaction. `split_two_seasons` requires league `nba`. `as_date` documents and applies the UTC day for an aware datetime. |
| `backend/tests/test_pr144_provenance_qa4.py` | QA patch A. The newline hold now expects `v1.2.3` in the command, because the field and the command strip the same way. |
| `backend/tests/test_spo161_qa3_both_flags.py` | QA patch B, applied as written. |
| `backend/tests/test_spo166_post_merge_followups.py` | Tests for the newline, plural env names, the stderr call, the opener helper, league `nba`, the UTC day, and that `as_date` is not called on `datetime_utc`. |
| `backend/tests/test_pr149_qa.py` | QA probes. `Alice:bob@example.com` is in the masked list, not the keep list, because that shape is a letter password on a dotted host. |
| `backend/tests/test_pr144_provenance_qa2.py` | The old keep of `Alice:bob@example.com` now expects `Alice:***@example.com`. |

## Why

`redact_secrets` masked `postgresql://user:password@host` and left `user:password@host` in the `Not a directory` text. Putting that same mask on `str(path)` would have made `str(path)` differ from the file that is opened, which the third-pass hold forbids. Error text uses the wider redactor. `str(path)` keeps the narrow one.

The field stripped `v1.2.3\n` and the command did not, so the JSON said `v1.2.3` and the command said `***`. Both strip now.

`MY_API_KEYS` is `MY`, `API`, `KEYS`. `KEYS` is not a bare part, because `PRIMARY_KEYS` is not a secret. The pair `API` + `KEYS` is.

## Tests

From `backend/`, `DATABASE_URL=postgresql://novig:novig@127.0.0.1:5441/novig_nba`, `PGHOST` and `PGHOSTADDR` unset, `/tmp/spo159-venv`:

First run, before the dotted-host fix: **2295 passed, 17 skipped, 4 xfailed, 0 failed** (157.41s).

After the dotted-host keep-rule fix, same command: **2309 passed, 17 skipped, 4 xfailed, 0 failed** (157.76s). `tests/test_pr149_qa.py` is 13 passed.

`ruff check backend --select E9,F63,F7,F82` passed.

`TestVpcIdConsole` (3 tests) skipped because `terraform` is not on `PATH`. Those three fail on a machine where terraform is installed, including a clean `origin/dev`. They are not part of this change.

Focused run before the full suite: 142 passed (qa, qa2, qa3, qa4, SPO-166, SPO-161 flag parse, placeholder openers, two-season retrain, RDS mask).

## Mutation check

Each break was restored before the full suite. The two tests passed again after the restore.

| Broken behaviour | Test that went red |
| --- | --- |
| `redact_secrets` returned only the scheme-URL redactor | `test_leak4_error_text_prints_a_schemeless_password` (`qa-url-sentinel` still in the errno text) |
| Removed the `API` + `KEYS` compound | `test_plural_secret_env_names_are_masked` (`qa-env-sentinel` still in `MY_API_KEYS=...`) |
| `_keep_schemeless` again kept an all-letter password on a dotted host | `test_all_letter_password_on_a_dotted_host_is_masked` and `test_oserror_all_letter_password_stays_out_of_the_redactors` |

## Skipped patch hunks

None. Patch A (`test_pr144_provenance_qa4.py`) applied. One hold line was edited after the patch: `v1.2.3\n` must appear in the recorded command, because item 2 makes the field and the command agree. The file's opening note no longer says that leak test is expected to fail. Patch B (`test_spo161_qa3_both_flags.py`) applied with no edit.

`ablation_openers.py` was not edited. SPO-164 was not on `origin/dev` (`19b7725`), so the league check is new here.

No metrics JSON was regenerated. The string and naive-date paths of `as_date` are unchanged, so existing exports split on the same written day.

## QA round on cd8fba9

The first keep rule left `user:letters@db.example.com` visible, including the real `Not a directory` text when the character after the host is a quote. The new keep is only:

- `user:NN@host` where `NN` is 1 or 2 digits, the host has no dot, and no `:`, `/`, `?`, or `#` follows
- `mailto:letters@dotted.host` with that same tail absent

Everything else is masked. A port, path, query, or fragment is masked before the jersey exception, so a long numeric password plus a port does not stay. A password that contains `@` or `:` is one match when that tail follows, so neither half remains. `mailto:user@localhost` stays masked.

`test_pr149_qa.py` was applied with one edit. The pasted test kept `Alice:bob@example.com`. That conflicts with the keep rule above, so the case is in the masked list. Plain `alice@example.com` is still kept.

`as_date` still converts an aware datetime to the UTC day. The docstring says not to pass `datetime_utc`. A test reads the module source and requires every `as_date` call to use the `date` column.

## Follow-ups

None for this ticket. `pass=` and `token=` are still not masked by `redact_secrets`. Recorded commands and failed-write stderr mask them through `_redact_provenance`.

## Merge with dev

`origin/dev` at `2b6cea3` already had a public `assert_nba_league` (`edge_vs_line` imports it). The only conflict was `retrain_two_seasons.py`. Dev's function stayed: it names the role, returns on an empty frame, and rejects a missing league column. `split_two_seasons` calls `assert_nba_league(frame, role="dataset")`. The private helper from this branch was not kept. The failed-write redactor, the UTC-day `as_date` note, and the `date`-column call sites stayed. The SPO-166 test now matches dev's message `league == 'nba'`.

Affected tests with `DATABASE_URL=""`: 222 passed. Full backend suite with `DATABASE_URL=""`: 2162 passed, 388 skipped, 3 xfailed, 3 failed. Those three read `DATABASE_URL` and open a database (`test_cli_twice_prints_coverage_and_writes_zero_on_the_rerun`, `test_cli_dry_run_alone_does_not_fetch_and_dry_run_fetch_does`, `test_pause_cli_exits_1_and_prints_the_pause`). An empty value makes the client use `127.0.0.1:5432`, where nothing is listening. The same three passed against the throwaway server on `127.0.0.1:5441`. Full backend suite on that server: 2535 passed, 17 skipped, 4 xfailed, 0 failed. `TestVpcIdConsole` still skips because `terraform` is not on `PATH`.

## Progress notes (for the docs PR)

SPO-166 is a small follow-up on `dev` after #144 and #145. Failed output writes hide a scheme-less password, including a letter password on a dotted host, without changing the path that is opened. Code version text agrees after a newline. Plural secret env names are masked. The two-season split requires league `nba`. `as_date` uses the UTC day for an aware datetime and is only called on the stored `date` column. Full backend suite after the dotted-host fix: 2309 passed, 17 skipped, 4 xfailed.

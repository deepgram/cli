# Replay cases for the pull request reviewer

`.github/workflows/review.yml` reviews pull requests with two model passes.
Whether that review can be trusted is a question about evidence, and this
directory is where the evidence is kept: past changes to this repository
whose bugs are now known, to run the reviewer on again whenever its prompts,
its rules or its model change.

`cases.json` lists them. Each case names two commits and, in `expect`, a bug
the change introduced that a later commit had to fix. The expectation was
written down before any review was run. A case with `expect: null` is a
control: a change with no known bug, to see how much the reviewer reports
when there is nothing known to find.

## Scoring a case

- A run counts only if `coverage.complete` is true. A review that read part
  of the change says nothing about a reviewer that reads all of it.
- Note `coverage.compactions`. Above 0, the pass ran out of room part of the
  way through and answered with some of what it read held only as a summary.
  Such a run can still find the bug, but it is a weaker one to rely on.
- The case is **found** only if a finding describes the bug in `expect`. A
  different true finding does not count for the case.
- Check each finding of a control by hand. "No known bug" is not proof of
  none.
- Record the second pass as well: a wrong finding it confirmed is a worse
  result than a missed bug, because a person will be asked to act on it.

Add the run to `runs` in `cases.json`: the date, the model, what changed
since the last run, and the result for each case.

## What these cases cannot show

- There are three bugs and one control. That is enough to notice a reviewer
  that has stopped working, not to measure one.
- The cases were chosen because their bugs can be seen in the diff. A bug
  that needs the program to be run would not be found this way.
- `REVIEW.md` and `AGENTS.md` were written after these bugs were fixed. For
  the cases marked `hinted_by_rules`, a rule now names the kind of mistake.
- The rules under test are today's, not the ones in force when the change
  was made. A replay asks "would today's reviewer catch this", which is the
  useful question, and not "would it have been caught then".

## Replaying a case by hand

`prepare` builds the directory the agents work in, the same way the workflow
does: the change's files under `pr/`, its diff and description under
`review/`, and this checkout's rules and prompts beside them.

```sh
python scripts/review_pr.py prepare --base bf5da46 --head 15526ac \
    --title "feat(speak): Flux TTS" --workspace /tmp/replay
cd /tmp/replay
```

Then run the two passes there with the arguments the workflow gives them,
recording each answer before the next step. `REPO` is this checkout.

```sh
SETTINGS='{"permissions":{"blockReadsOutsideWorkingDirectories":true},"claudeMdExcludes":["**/pr/**"]}'

claude -p "Follow the instructions in .github/prompts/review-find.md." \
    --model claude-fable-5-2 --permission-mode default \
    --tools "Read,Grep,Glob" --disallowedTools "mcp__*" \
    --settings "$SETTINGS" --output-format stream-json --verbose \
    --json-schema "$(python "$REPO/scripts/review_pr.py" schema findings)" > review/find-log.json
python "$REPO/scripts/review_pr.py" findings --log review/find-log.json

claude -p "Follow the instructions in .github/prompts/review-verify.md." \
    --model claude-fable-5-2 --permission-mode default \
    --tools "Read,Grep,Glob" --disallowedTools "mcp__*" \
    --settings "$SETTINGS" --output-format stream-json --verbose \
    --json-schema "$(python "$REPO/scripts/review_pr.py" schema verdicts)" > review/verify-log.json
python "$REPO/scripts/review_pr.py" verdicts --log review/verify-log.json

python "$REPO/scripts/review_pr.py" report \
    --find-log review/find-log.json --verify-log review/verify-log.json
```

`review/report.json` then holds every finding with its verdict, and under
`coverage` how much of the change the first pass read. `review/comment.md` is
the comment the workflow would post: the confirmed findings and nothing else.
A replay posts nothing. The logs hold every
tool call of each pass, which is where that number comes from.

A replay differs from the workflow in two ways. It has no `deps/`, so the
agents cannot read third-party packages. And it runs with your Claude Code
settings and sign-in, not the workflow's API key.

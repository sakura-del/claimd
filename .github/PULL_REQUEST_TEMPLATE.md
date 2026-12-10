## Linked issue

Closes #

## Root cause / change summary

<!-- Why did this bug happen, and what is the minimal fix? -->

## Local validation

- [ ] `python -m unittest discover -s tests -v`
- [ ] `python -m py_compile src/claimd/*.py`
- [ ] Agent gate run (`claimd run` or repository test command)
- [ ] Manual CLI smoke check

## Human review & merge checklist

- [ ] I read the diff and it only touches the intended scope.
- [ ] No secrets, tokens or internal hostnames were added.
- [ ] CI is green on the exact head commit.
- [ ] A human will perform the merge (claimd never merges automatically).

## Notes

<!-- Anything reviewers should know: follow-ups, risks, screenshots. -->

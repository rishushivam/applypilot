# Working process (mandatory)

One step at a time. A step is finished only when all four gates pass and the user has said go.

1. **Code**: tests first or alongside; stay inside the step's scope; anything else goes to `docs/ideas.md`.
2. **Review**: read the whole diff as a reviewer. Check: correctness, edge cases, error handling, safety rules in
   spec section 9 (approval hash, sensitive fields, provenance, private networks, no secrets in logs), duplication,
   naming, and that tests actually assert behaviour (not just that code runs). Fix findings; record any that are
   deferred, with a reason.
3. **QA**: exercise the real thing, not only mocks: live endpoints, real files, the CLI as a user would run it, and
   at least the unhappy paths (network error, empty input, bad file, rate limit). Record what was observed.
4. **Checks**: `make check` green (ruff, mypy strict, pytest with coverage gates), committed with a clear message.

Then report to the user as a pass/fail list per gate and **stop**. The next step starts only after the user approves.
A phase is accepted only when its acceptance criteria are measured and shown to the user.

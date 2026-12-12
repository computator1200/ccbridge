## Summary

<!-- What does this change, and why? -->

## Changes

-

## Testing

<!-- Commands you ran, with the result. CI runs the same on ubuntu-latest and windows-latest. -->

- [ ] `ruff check .`
- [ ] `python -m pytest -q` (48 tests before this change)

## Notes

<!-- Breaking changes, config or env changes, doc updates, anything unverified. -->

---

Reminder: sessions run with `--permission-mode bypassPermissions`, so anyone holding
`CCBRIDGE_TOKEN` can execute code as the daemon's account. Do not add code that exposes the
port beyond localhost or a private network by default. Status: early, working, tested locally.

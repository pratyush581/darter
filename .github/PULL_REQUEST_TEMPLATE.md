<!-- Thanks! Small, focused PRs merge fastest. See CONTRIBUTING.md. -->

## What & why

<!-- One behaviour change per PR. What does this do, and why? Link the issue. -->

## Checklist

- [ ] Tests added/updated in `tests/` (real sockets where behaviour is on the wire)
- [ ] `python -m pytest -q` passes
- [ ] `ruff check darter tests` and `mypy darter` pass
- [ ] Rust touched? `cargo test --workspace --all-targets` and
      `cargo clippy --workspace --all-targets -- -D warnings` pass
- [ ] Both engines considered — feature works (or is labelled partial in
      `docs/status.md`) on Rust core *and* pure-Python fallback; engine
      differences noted below
- [ ] `docs/status.md` updated if shipped/partial/planned status moved
- [ ] Docs snippets added/touched were **executed** against the current API
- [ ] `docs/api.md` + `llms.txt`/`docs/llms.txt` updated if signatures changed
- [ ] `CHANGELOG.md` updated under **Unreleased** (breaking changes marked)
- [ ] Benchmarks quoted? Method attached (box, workers, tool, conns,
      duration, warmup, access log off) — no number without its method
- [ ] No new runtime dependencies (or justified in the description)

## Engine / compatibility notes

<!-- Rust vs Python differences, breaking changes + migration, anything reviewers must verify by hand. -->

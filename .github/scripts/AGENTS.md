# CI script guidance

The TypeScript files in this directory are small, dependency-pinned GitHub
Actions helpers. Keep them deterministic and safe for untrusted pull-request
input:

- Pass external values through environment variables or argument arrays; do not
  interpolate pull-request text into shell commands.
- Keep the scripts free of credentials and internal service calls beyond the
  GitHub metadata needed by their workflow.
- Add or update Vitest coverage in `src/lib/__tests__` for parser and validation
  behavior.
- Run `npm ci`, `npm run tsc`, and `npm test` from this directory after changes.

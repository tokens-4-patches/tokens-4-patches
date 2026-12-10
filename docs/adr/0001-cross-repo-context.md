# ADR 0001: Related repositories are context, not a second advisory target

## Status

Accepted.

## Context

Many scanned repositories are not self-contained. A frontend or BFF calls a
backend in another repository; an application is fronted by an auth proxy such
as Wonderwall; several services share token validation or deployment
libraries. A single-repository scan can miss a vulnerability that only exists at
the seam, reject a real one because the mitigation lives on the other side, or
file the fix against the wrong repository.

The existing model is deliberately simple and is used by submission, patch
discovery, purging and the findings index:

- one target in `config/repos.txt`;
- one checkout under `runs/<target>/src/`;
- one `repo#CC-xxxx` finding key;
- one advisory or patch per repository.

## Decision

Add an operator-visible relation graph (`config/relations.json`) that is
inferred from known repositories and can be overridden by hand.

For each run:

1. Resolve the graph, applying declared overrides and remembered suppressions.
2. Shallow-clone the direct neighbours at their current commits into
   `runs/<target>/context/<owner>/<name>/`.
3. Write `itemdb/notes/related-repositories.md` and point `PROMPT_EXTRA_FILE` at
   it. The prompt says that `src/` is the only auditable tree and that related
   paths are cited as `context/<owner>/<name>/path:line`.
4. Record the resolved neighbours in `meta.json`.
5. For edges that opt into runtime validation, start the related service on a
   shared Docker network before phases 4–5 and stop it when the run finishes.

Findings remain owned by the scanned repository. A boundary-crossing finding
adds `related_repos`, `cross_repo` and optionally `suggested_owner`; it does not
change the advisory repository. Source links may point at the related
repository at the recorded commit.

## Consequences

- The agent can check both sides of a seam without changing finding identity,
  submission, patch or purge semantics.
- False positives are reduced by inspecting the related side's validation and
  authorization during counter-analysis.
- Misattribution is surfaced for the operator but never applied automatically.
- Cost and disk use grow with the number of related repositories and with
  opt-in runtime services; the graph is capped and inference only accepts
  repositories the operator already knows about.
- Related repositories outside the pool are usable as context but are never
  submitted to or patched.

## Alternatives considered

- **Merge related repositories into `src/` and scan them as one project.**
  Stronger reasoning, but it changes finding identity, source links,
  submission, patching and purging at once, and risks filing findings against a
  repository the operator did not intend to scan.
- **Runtime validation only, without source context.** Proves some seams, but
  phases 1–3 still lack the information needed to find or attribute them.
- **Automatic inference without an allowlist.** Less upkeep, but would clone
  arbitrary repositories found in documentation and make false edges likely.

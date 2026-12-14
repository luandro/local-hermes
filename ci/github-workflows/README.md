# Workflows waiting to be installed

Claude's GitHub App can't write to `.github/workflows/`, so these files are staged here. To activate them, run this once from the repo root and push:

```sh
git mv -f ci/github-workflows/*.yml .github/workflows/ && git rm -q ci/github-workflows/README.md && git commit -m "Install CI workflows" && git push
```

- `ci.yml`: the existing fast CI, plus the community dataset and grader tests and the matrix planner check.
- `model-eval.yml`: real small-model evals on CPU runners (PR, nightly, manual). See `eval/COMMUNITY_EVALS.md`.
- `vm-test.yml`: HERMES-02 VM acceptance under KVM, gated against `deploy/vm-test/results/baseline.json`.

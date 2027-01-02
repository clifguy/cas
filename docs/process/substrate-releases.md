# Releasing the Formal Substrate

A release is an annotated `vMAJOR.MINOR.0` tag (CAS-ADR-008). It changes no file,
so it needs no branch, pull request, or CI run of its own. `PATCH` is the commit
distance from the tag. Every change is a patch unless it crosses a minor
boundary, and a change that crosses one is followed by a new minor release,
unless a declared major release carries it.
Record format and authoring rules are in `docs/fs/changes/README.md`. Which
changes cross which boundary is enumerated in *CAS Release Classification* (CAS
vault, steering document).

## Is a release due?

```sh
.venv/bin/python -m scripts.substrate_changes status --ref origin/main
```

`status` lists the unreleased change records and says whether a minor release is
due, which is the case when any of them is `minor` and names no major release. A
record that names one waits for that release, and `status` shows which. It also
compares the contract with the last release tag. Minor changes that land before a
release is made share it. A patch needs no release.

## Making a release

Look at the tag and its notes:

```sh
.venv/bin/python -m scripts.substrate_changes release
```

Then publish them:

```sh
.venv/bin/python -m scripts.substrate_changes release --push
```

The command fetches the default branch and its tags, and works on what origin
has, whatever is checked out. It derives the next version from the last tag and
writes the notes from the records' `for_callers` text. It needs an authenticated
`gh`. `--ref` releases an earlier commit of the default branch, leaving later
changes for the next release. Once the default branch holds a change a declared
major release carries, a minor release is made this way, from a commit before it.
`--major` makes a major release, which is an owner decision and never the
consequence of a category. It takes the next major number and does not compare
that with the release the records name, so read the tag it prints before
publishing it.

It refuses, and creates no tag, when:

- the commit contains a change a declared major release carries, unless `--major`
  is given;
- no minor release is due, unless `--major` is given;
- the contract comparison finds minor-level change that no `minor` record covers;
- a change record is invalid;
- the commit is not on the default branch, or a later commit is already released;
- a record it would publish has since been corrected on the default branch;
- CI has not passed for the commit. A pull request's CI run counts when it
  tested exactly the content that landed, which is the rule a deployment uses.

## Releasing and deploying

A deployment derives its version when it builds, so tag first and then deploy the
tagged commit. A commit deployed before it was tagged keeps the version it was
deployed with, and can still be rolled back to.

## What a tag decides

A tag decides which records are released and when a deprecation's window opened.
Never move or delete a release tag. `release` fetches the tags before it decides
anything, and CI checks out all of them. `check` and `status` use the tags your clone
has, so run `git fetch --tags` first when a release may have been made elsewhere.

The manifest's `revision_history` lists the releases made before records stayed
in place. It is closed.

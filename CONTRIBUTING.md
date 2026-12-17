# Contributing to Rooms

For bug reports and feature requests, describe what you expected and what
happened. Use fictional room names and sample messages. Keep private data,
invitation links and credentials out of public issues and pull requests.

## Propose a change

1. Fork the repository and create a branch from the latest `main`.
2. Keep the change focused. For code changes, add a regression test where
   appropriate and run `uv run pytest -q` with Python 3.12 or newer.
3. Open a pull request. Explain how to try the change and include test results.
   For a visual change, show the result using sample data.
4. Identify any third-party code or assets, their sources and licenses.
   Flag employer-owned work and contributions from other authors.
5. Read the [Rooms contributor license agreement](CLA.md) on the base branch.
   Each individual contributor must follow its acceptance steps for this pull
   request before merge. The agreement allows separate commercial licensing.
   You retain your copyright.

If you lack authority to grant rights, pause and contact the maintainer.
An authorized representative must arrange separate written terms for
organization-owned work. Reports, questions and ordinary feedback need no
agreement. The agreement applies only to submissions for inclusion upstream.

## Maintainer review

Review the code and tests, check third-party terms for both licensing paths
and confirm acceptance by each rights holder. Save the acceptance links,
dates, account names, agreement revision and final pull request commit.
Request fresh acceptance after changes. This is a manual check before merge.

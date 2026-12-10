# Euno CI/CD impact analysis

Reports what a code change affects downstream, in a merge request or pull request comment, and fails the job when a
critical resource is affected. It works in GitLab CI/CD and GitHub Actions, and has two checks:

- **Code analysis** (Python, SQL and other pipeline code): the job asks Euno's code analysis service which tables and
  columns the change removes, changes or adds, comparing the source branch with the target branch. Euno reads the
  repository through the account's GitLab or GitHub integration, which must be able to read it.
- **dbt**: your pipeline builds the proposed version against a staging environment (`dbt build --empty` and
  `dbt docs generate`), and the job compares the resulting `manifest.json` and `catalog.json` with the production
  models Euno has for the same dbt project. No artifacts need to be saved in Git.

Either way, the job matches each changed output to the table or column it refers to in Euno, runs Euno impact
analysis on it, and sorts the affected resources by the EQL settings below. It uses only Euno's public API.

## GitLab

Code analysis:

```yaml
include:
  - remote: https://raw.githubusercontent.com/euno-ai/ci-cd-impact-analysis/1.0.0/templates/ci-cd-impact-analysis.yml
    inputs:
      euno_api_key: $EUNO_API_KEY
      gitlab_token: $EUNO_GITLAB_TOKEN
      persona: admin
      fail_on_impact_to_eql: "tags in ('critical')"
      comment_on_impact_to_eql: "type = 'looker_dashboard'"
      deployment_context: "Runs as `prefect deployment run orders/prod` with WAREHOUSE_DB=PROD_DW"
```

dbt, after a job that builds the proposed version into staging:

```yaml
stages: [build, test]

build-dbt:
  stage: build
  image: python:3.12
  rules:
    - if: $CI_PIPELINE_SOURCE == "merge_request_event"
  script:
    - pip install dbt-snowflake
    - dbt deps
    - dbt build --empty --target staging
    - dbt docs generate --target staging
  artifacts:
    paths: [target/manifest.json, target/catalog.json]
    expire_in: 1 day

include:
  - remote: https://raw.githubusercontent.com/euno-ai/ci-cd-impact-analysis/1.0.0/templates/dbt-impact-analysis.yml
    inputs:
      stage: test
      euno_api_key: $EUNO_API_KEY
      gitlab_token: $EUNO_GITLAB_TOKEN
      fail_on_impact_to_eql: "tags in ('critical')"
```

The URL names a release, so the job changes only when you change the version in it. If your GitLab cannot reach
GitHub, copy the template into your project and include it with `local:` instead; the inputs are the same.

`gitlab_token` comments on the merge request: a project or group access token with the `api` scope and the Reporter
role (GitLab Premium), or on GitLab Free a personal access token with the `api` scope, ideally of a dedicated bot user
so the comment is not posted under a person's name. Keep `EUNO_API_KEY` and `EUNO_GITLAB_TOKEN` masked and not
protected, since merge request pipelines for unprotected branches cannot read protected variables.

## GitHub

Code analysis:

```yaml
on: pull_request
permissions:
  contents: read
  pull-requests: write
jobs:
  impact-analysis:
    runs-on: ubuntu-latest
    steps:
      - uses: euno-ai/ci-cd-impact-analysis@1.0.0
        with:
          euno_api_key: ${{ secrets.EUNO_API_KEY }}
          fail_on_impact_to_eql: "tags in ('critical')"
          warn_on_impact_to_eql: "tags in ('high_priority')"
          comment_on_impact_to_eql: "type = 'looker_dashboard'"
```

dbt:

```yaml
on: pull_request
permissions:
  contents: read
  pull-requests: write
jobs:
  impact-analysis:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: |
          pip install dbt-snowflake
          dbt deps
          dbt build --empty --target staging
          dbt docs generate --target staging
      - uses: euno-ai/ci-cd-impact-analysis/dbt@1.0.0
        with:
          euno_api_key: ${{ secrets.EUNO_API_KEY }}
          fail_on_impact_to_eql: "tags in ('critical')"
```

On GitHub, resources matching `warn_on_impact_to_eql` are also shown as warnings on the run. A change that could not
be checked passes the step with a warning.

## Comments

The job keeps one comment on the merge request or pull request and updates it on every run. The comment names the
analyzed commit; a run for an older commit that finishes after a newer push leaves the comment alone.

## Settings

| Variable | Required | Meaning |
| --- | --- | --- |
| `EUNO_API_KEY` | yes | An Euno API key |
| `EUNO_ACCOUNT_ID` | no | The Euno account (default: the only account the key can use) |
| `EUNO_API_URL` | no | The Euno API address (default `https://api.app.euno.ai`; EU: `https://api.app.eu.euno.ai`) |
| `EUNO_APP_URL` | no | The Euno web app address for links in the comment (default: the API address without `api.`) |
| `EUNO_PERSONA` | no | The persona to act as (sent as `X-Euno-Persona`) |
| `FAIL_ON_IMPACT_TO_EQL` | no | Affected resources matching this EQL fail the job |
| `WARN_ON_IMPACT_TO_EQL` | no | Affected resources matching this EQL are listed as important |
| `COMMENT_ON_IMPACT_TO_EQL` | no | Affected resources matching this EQL are listed for review |
| `FAIL_ON_UNRESOLVED_OUTPUTS` | no | `yes` fails the job when a changed output cannot be matched to Euno (default `no`) |
| `GITLAB_TOKEN` | no | Comments on the merge request with this token; without it the report is only in the job log |
| `GITHUB_TOKEN` | no | Comments on the pull request with this token (the action passes the workflow's token) |
| `DEPLOYMENT_CONTEXT` | no | Free text added to the code analysis prompt to identify the deployed tables |
| `TIMEOUT_SECONDS` | no | How long to wait for the code analysis (default 1560; Euno ends an analysis within 25 minutes) |
| `DEFAULT_DATABASE` | no | The database to assume when the analysis cannot tell a table's database; never overrides one it identified |
| `DEFAULT_SCHEMA` | no | The schema to assume when the analysis cannot tell a table's schema; never overrides one it identified |

With no EQL set, every affected resource is listed and the job passes. With EQL set, the comment lists the resources
each setting selects and counts the rest, with a link to them in Euno; only `FAIL_ON_IMPACT_TO_EQL` decides
whether the job fails. A table is matched to Euno by its database, schema and name (or by the OpenLineage job that
writes it), never by its name alone. An output that cannot be matched is reported as unknown, never as no impact.

When the analysis times out, fails or returns nothing, or Euno cannot be reached, the comment says the change has
not been checked and why, and the job passes with a warning.

## How the dbt check compares

The staging build names staging databases and schemas, so models are matched to Euno by their dbt unique ID, not by
table name. For each model of the project (ephemeral models have no table and are skipped):

- A model Euno has that the build does not is a removed table.
- A column of the production table that the build's catalog does not have is a removed column, and its impact is
  traced through Euno's column lineage.
- A model whose code differs from production (ignoring whitespace) is a changed table: its values may change.
- A model that now builds a differently named table is a removed table.
- A model the build has that Euno does not is a new output.

Euno's side is as of its last crawl of the production project. When Euno has no production table or no code for a
model, or the build left a model out of its catalog, the comment says what could not be compared; unknown is never
reported as no impact. `DEPLOYMENT_CONTEXT`, `DEFAULT_DATABASE`, `DEFAULT_SCHEMA` and `TIMEOUT_SECONDS` apply to
the code analysis only.

## Run

```bash
euno-impact gitlab                                                # in a GitLab merge request pipeline
euno-impact gitlab --manifest target/manifest.json --catalog target/catalog.json   # the dbt check
euno-impact github                                                # in a GitHub pull request workflow
euno-impact report --report analysis.json --comment-out comment.md   # from a saved code analysis result
```

Exit codes: 0 passed, 1 failed, 3 not checked (the GitLab job allows 3 to fail, so the job shows a warning).

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest
```

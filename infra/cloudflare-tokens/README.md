# Cloudflare tokens for GitHub Actions

OpenTofu config that makes narrow Cloudflare API tokens per repo, writes
each into a GitHub Environment secret of that repo (the deploy token into
`production`, 0509's staging token into `staging`, the preview token into
`preview`), and replaces them every 30 days.
The one token whose consumer is not a GitHub Actions job is written to a 0600
file on the VPS instead (`vps-grafana`, the Grafana Cloudflare data source).

The key that makes keys (the minter token) stays on the VPS. **It must never go
to GitHub**: not as a repo, org or environment secret, not in a workflow, not in
a variable. GitHub only ever holds the narrow tokens this config writes.

Providers: `cloudflare/cloudflare` v5, `integrations/github`, `hashicorp/time`
(`time_rotating`), `hashicorp/local` (`local_sensitive_file`, for the VPS file).
Account: the `account_id` default in `variables.tf`.

Status: applied for the 10 repos that were in the list on 2026-10-09 with the
minter token (`~/.config/cloudflare/token-minter.env`); the plan resolved every
permission group name against the live API. Which jobs have run on the new
tokens is in the PR body. A weekly timer renews them (see "Renewal").
`fleet_console` (fleet-console-worker) was applied by hand on 2026-10-20 and is
now in `main.tf`, so the weekly apply no longer destroys it; `seo-fix-kit` is new and is created by the next apply.
`0509-preview` is new and is created by the next apply. The entries it
supersedes (`0509-reports`, the read-only repo token whose read jobs 0509
deleted; `0509-settings`, whose only reader is gone) are out of `main.tf`, so
that apply also revokes their tokens and deletes their repo-level secrets.
`vps-grafana` is new and is created by the next apply, together with the
`~/.config/cloudflare/deploy-ci.env` file it writes (fleet-ops#10169).
`fleet-db-backups` (the R2 bucket and its 90-day lifecycle rule) is new and is
created by the next apply, and the four weekly database export tokens gain
object write on that bucket only (fleet-ops#11895). The same apply moves every
deploy secret except fleet-console-worker's from the repo level into the
repo's `production` environment and
creates the per-repo preview tokens (see "Environments" for what must exist
first, and "State encryption" for the key the apply now requires).

## What it creates

| Token key | Repo | Secret written | Account permissions | Zone permissions (only the zones named) | Runs on | IP lock |
|---|---|---|---|---|---|---|
| `drive` | drive | `CLOUDFLARE_API_TOKEN` (environment `production`) | Workers Scripts Write, D1 Write, Queues Write, Account Settings Read, Workers R2 Storage Bucket Item Write (`fleet-db-backups` only) | none | GitHub-hosted (`deploy-production.yml`, `d1-export.yml`) | none |
| `0509-deploy` | 0509 | `CLOUDFLARE_API_TOKEN` (environment `production`) | Workers Scripts Write, D1 Write, Queues Write, Account Settings Read | Zone Read, Workers Routes Write (0509.io) | GitHub-hosted (`deploy-production.yml`) | none |
| `0509-preview` | 0509 | `CLOUDFLARE_API_TOKEN` (environment `preview`) | Workers Scripts Write, Account Settings Read | none | GitHub-hosted (the pull request preview job, which names the `preview` environment) | none |
| `0509-staging` | 0509 | `CLOUDFLARE_API_TOKEN` (environment `staging`) | Workers Scripts Write, D1 Write, Queues Write, Account Settings Read | Zone Read, Workers Routes Write (0509.io) | GitHub-hosted (`deploy-staging.yml`) | none |
| `0509-support-inbox` | mailbox | `CLOUDFLARE_API_TOKEN` (environment `production`) | Workers Scripts Write, Account Settings Read | none | GitHub-hosted (`deploy-production.yml`) | none |
| `siterep-public` | siterep-public | `CLOUDFLARE_API_TOKEN` (environment `production`) | Workers Scripts Write, D1 Write, Account Settings Read, Workers R2 Storage Bucket Item Write (`fleet-db-backups` only) | Zone Read, Workers Routes Write (siterep.net) | GitHub-hosted (`deploy-production.yml`, `d1-export.yml`) | none |
| `TinyStudio.io-public` | TinyStudio.io-public | `CLOUDFLARE_API_TOKEN` (environment `production`) | Workers Scripts Write, Workers R2 Storage Write, D1 Write, Account Settings Read | Zone Read, Workers Routes Write (tinystudio.io) | GitHub-hosted (`deploy-production.yml`, `d1-export.yml`) | none |
| `inish-site` | inish-site | `CLOUDFLARE_API_TOKEN` (environment `production`) | Workers Scripts Write, Account Settings Read | Zone Read, Workers Routes Write (nish.sh, inish.in) | GitHub-hosted (`ci.yml` deploy job) | none |
| `aiconverter-app` | aiconverter-app | `CLOUDFLARE_API_TOKEN` (environment `production`) | Pages Write, D1 Write, Account Settings Read, Workers R2 Storage Bucket Item Write (`fleet-db-backups` only) | none | GitHub-hosted (`deploy.yml`, `d1-export.yml`) | none |
| `rera-report-card` | rera-report-card | `CLOUDFLARE_API_TOKEN` (environment `production`) | Workers Scripts Write, D1 Write, Account Settings Read | none | GitHub-hosted (`deploy.yml`) | none |
| `seo-fix-kit` | seo-fix-kit | `CLOUDFLARE_API_TOKEN` (environment `production`) | Workers Scripts Write, D1 Write, Queues Write, Pages Write, Account Settings Read, Workers R2 Storage Bucket Item Write (`fleet-db-backups` only) | Zone Read, Workers Routes Write, DNS Write (seofixkit.com) | GitHub-hosted (`deploy-production.yml`: D1 migrations apply, `wrangler deploy` with custom domains and a queue consumer; `pages-edge.yml`: `wrangler pages deploy`) | none |
| `fleet_console` | fleet-console-worker | `CLOUDFLARE_API_TOKEN` (repo secret), plus a repo `CLOUDFLARE_ACCOUNT_ID` | Workers Scripts Write, Account Settings Read | Zone Read, Workers Routes Write (nish.sh) | GitHub-hosted (`deploy-production.yml`) | none |
| `<repo>-preview` for drive, siterep-public, TinyStudio.io-public, inish-site, rera-report-card, seo-fix-kit | that repo | `CLOUDFLARE_API_TOKEN` (environment `preview`) | Workers Scripts Write | none | GitHub-hosted (`ci.yml` preview job: `wrangler preview` or `cf previews deploy`) | none |
| `aiconverter-app-preview` | aiconverter-app | `CLOUDFLARE_API_TOKEN` (environment `preview`) | Pages Write | none | GitHub-hosted (`ci.yml` preview job: Pages branch deploy) | none |
| `vps-grafana` | the VPS (no repo) | `CLOUDFLARE_API_TOKEN` in `~/.config/cloudflare/deploy-ci.env`, a 0600 file (no GitHub secret) | Account Analytics Read, Billing Read | none | the VPS host: Grafana's `fleet-cloudflare` data source, the Cloudflare cost alarm (fleet-ops#9355) | VPS addresses (`vps_only`) |

The `0509-support-inbox` entry writes to `mailbox`, the same repo under its new
name. The key keeps its old name so the Cloudflare token is not replaced; the
repo secret is deleted and written again once, because the repo name changed.

## The database backup bucket

`cloudflare_r2_bucket.db_backups` creates one private R2 bucket,
`fleet-db-backups`, and `cloudflare_r2_bucket_lifecycle.db_backups` puts
Cloudflare's own object lifecycle on it: one enabled rule with an empty prefix
that deletes objects at `max_age = 7776000` seconds (90 days). No object is
public: no public-development domain and no CORS rule is added, and buckets are
private unless one is. The bucket is Standard storage class, set explicitly, so
no object is ever moved to Infrequent Access.

The four weekly database export tokens (`drive`, `aiconverter-app`,
`siterep-public`, `seo-fix-kit`) carry `Workers R2 Storage Bucket Item Write`,
the bucket-scoped group, with exactly one resource:
`com.cloudflare.edge.r2.bucket.<account_id>_default_fleet-db-backups`. They do
**not** get the account-wide `Workers R2 Storage Write`, which can also create
and delete buckets. The bucket-scoped group is not in the account-scope
permission list (Cloudflare scopes it to `com.cloudflare.edge.r2.bucket`), so
`data.cloudflare_api_token_permission_groups_list.r2_bucket` resolves it, and a
name the API does not return still fails plan closed with "Invalid index".

Because Cloudflare only lets a token mint a token whose permissions are a
subset of its own, the minter token needs `Workers R2 Storage Write` too: that
is the group that creates the bucket and writes its lifecycle rule. The export
jobs themselves write objects with the bucket-scoped group only.

`tinystudio-in` is archived, so no workflow runs there and nothing reads its
secret. Its entry is gone: the next apply revokes its Cloudflare token. Its repo
secret was dropped from the state first (`tofu state rm`), because an archived
repo is read-only and the App is not installed on it, so a delete would fail.

`vps-grafana` is the one token that is not a GitHub secret. It is written by
`local_sensitive_file.token` to `~/.config/cloudflare/deploy-ci.env`, mode 0600,
as the single line `CLOUDFLARE_API_TOKEN=<value>`: the same key and the same file
`ansible/host.yml` already reads to build the `grafana-cloudflare-api-token`
Podman secret that the `fleet-cloudflare` data source uses. Nothing downstream
changes, and the value never enters a GitHub secret, a log line or argv.

**One token is IP-locked.** `vps-grafana` is: every read of it is a Cloudflare
GraphQL analytics or billable-usage query from the VPS host, which has a fixed address, and the
lock is the config's own `vps_only = true` (see "VPS-only tokens" below). Every
other token is not, because its consumer job runs on `ubuntu-latest` and
GitHub-hosted runners have no fixed address (an IP-locked deploy token failed on
them with Cloudflare error 9109).

`CLOUDFLARE_ACCOUNT_ID` is an identifier, not a credential, and stays as it is
(org secret, plus repo secrets in drive, 0509-support-inbox and the 0509
`production` environment). The one in fleet-console-worker is managed by
`github_actions_secret.account_id_fleet_console`; the state already holds it
under that address, so the next plan shows no destroy for it, and `tofu destroy`
would delete it.

Permission groups are looked up by name from the
`cloudflare_api_token_permission_groups_list` data source (one lookup each for
the account, zone and R2 bucket scopes), never by hard-coded id. A name Cloudflare
does not know fails `tofu plan` with an "Invalid index" error instead of minting
a weaker token. To change what a repo may do, edit its `account`, `zone`,
`zones` and `r2_buckets` entries in `main.tf`.

Existing org secrets `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID` are
visible to all Nishfleet repos. A repo or environment secret of the same name wins
over the org secret, so the new tokens take over. Every token secret this config
writes lives in an environment except fleet-console-worker's, which stays at the
repo level (see "Environments"), and the next apply deletes the other repo-level
token secrets it used to write.
`vps-grafana` closes the last gap the org fallback covered: the VPS consumer now
has a token of its own, so the org `CLOUDFLARE_API_TOKEN` has no consumer left.
Delete it by hand in the GitHub org settings once the first apply has run and
the cost alarm still evaluates. The repos that still pass the org secret in a
workflow (`codex-workspace`, `tiny-studio-vps-infra`, `vps-control-tower`,
`memory-compound`, `agent-governor`, `egress-probe`) are all archived, so no
workflow runs there and nothing reads it.

## Environments

GitHub releases an environment secret only to a job that declares that
environment, and a deployment-branch policy keeps every other branch out
(https://docs.github.com/en/actions/deployment/targeting-different-environments/managing-environments-for-deployment).
So a pull request job can read the preview token and never the deploy token.
The environments and their policies are repo settings, not part of this config,
because the nishfleet-secrets App writes secrets only. Each repo in the table
needs, before the apply that writes into them:

- `production`: Deployment branches and tags = "Selected branches and tags",
  one rule, branch `main`.
- `preview` (repos with a preview token): no branch rule, because PR branches
  deploy there. It holds only the preview token.

Each workflow job that reads `CLOUDFLARE_API_TOKEN` declares an environment;
the checked list below says which and what each environment holds.

Checked 2026-11-16 against the live repos (environments read through the GitHub
API, workflows read from each repo's `main`) — the per-repo list this apply
depends on:

- Every repo in `main.tf` has both environments: `production` with the one
  `main` branch rule, and `preview` with no branch rule. 0509 also has
  `staging`, with the one `main` branch rule.
- Every workflow job that reads `CLOUDFLARE_API_TOKEN` declares an environment,
  and each one's environment holds that job's token: `production` for the
  deploy jobs (`deploy-production.yml` or `deploy.yml`, plus the deploy job in
  `ci.yml` for inish-site and seo-fix-kit) and the weekly `d1-export.yml`
  jobs in drive, aiconverter-app, siterep-public, seo-fix-kit and
  TinyStudio.io-public; `preview` for the PR preview jobs; `staging` for 0509's
  `deploy-staging.yml` job, which names neither `production` nor `preview` and
  would otherwise have read the org `CLOUDFLARE_API_TOKEN` fallback that the
  owner deletes after the apply — the `0509-staging` token fills it (see
  "What it creates").
- mailbox has a `preview` environment but no job that reads a token there, so
  it gets no preview token; one is added when a preview job appears.

fleet-console-worker is the exception: the repo is private and this lane has no
GitHub credential, so its environments and its `deploy-production.yml` could
not be checked from here. Its token therefore stays a repo-level secret
(`environment = null` in `main.tf`) until a follow-up confirms the repo's
`production` environment and its workflow's `environment:` declaration and
moves it. Nothing else is written at the repo level.

## Retirement of the hand-made keys

The tokens this config replaced were made by hand and held the same repo and
environment secret slots before 2026-10-09. The retirement is decided
(fleet-ops#9504: Nish approved the deletions on 2026-10-29):

- Retired: the hand-made per-repo tokens. This config rewrote every repo and
  environment secret it covers on 2026-10-09 (and created `seo-fix-kit`'s on
  2026-10-22), so nothing reads the old values. They are deleted in the
  Cloudflare dashboard by the owner, because the key-maker token may not delete
  standing tokens (repo rules) and no runner lane can reach the token list.
  Nishfleet/drive's deploy run on 2026-10-29 (dispatch of main head, run
  40838134670) is the proof the minted token carries a full production deploy:
  migrations, both Workers, queues, custom domains.
- Retired: the hand-made VPS `deploy-ci` token (analytics from the VPS), replaced
  by `vps-grafana` in `main.tf` (fleet-ops#10169). It was a user token with no
  expiry, no IP lock, and Workers, D1, KV and Zone read permissions for a
  consumer that needs one read-only group. **Not yet revoked**: its value still
  sits in `~/.config/cloudflare/deploy-ci.env` until the first apply rewrites
  that file with the minted token, and that file then holds exactly one line, so
  a copy of the old value has to be taken out of it before that apply. The old
  token stays valid in Cloudflare
  until the owner deletes it in the dashboard. That delete is the one step this
  config cannot do, unlike the per-repo tokens, which the apply destroys itself
  once it has minted their replacements. Until that delete, a leaked copy of the
  old value still works, so the revocation is the last step of the rotation and
  is not implied by this PR. A
  preview upload or an analytics query from a hand session takes a 24-hour
  `job-*` token from the mint gate (`docs/cloudflare-credentials.md`), not a
  standing one.
- Retired: the disabled account-admin token from 2026-09-25, deleted the same
  way. The expired token that used to live in the VPS `deploy.env` file died on
  its expiry date; only the file was ever deleted.
- Kept: the VPS `email` token (Email Routing and Sending, R2, Turnstile,
  locked to the VPS IPs) and the key-maker token itself. Moving the `email`
  token under this config is a separate task; the org
  `CLOUDFLARE_API_TOKEN` fallback is now deletable (see above).

## State

State holds every token value in plain text, so it never sits in the repo. The
backend is `local` with the path

    ~/.local/state/fleet-ops/cloudflare-tokens/terraform.tfstate

(written out as `/home/nish/...` in `versions.tf`, because a backend block cannot
expand `~` or read variables). Create the directory private before the first run
and keep the umask tight so the state file and its `.backup` are `0600`:

    umask 077
    mkdir -p -m 700 ~/.local/state/fleet-ops/cloudflare-tokens

`.gitignore` also ignores `.terraform/`, `*.tfstate*`, `*.tfplan`, `*.tfvars` and
`crash.log`, as a second lock. Never copy the state into a PR, issue or comment,
and never run `tofu show`, `tofu state show` or `tofu output -json` in a shared
transcript. The outputs in this config are dates only. The `.terraform.lock.hcl`
file is committed on purpose: it pins the provider versions.

The state file is the only record of the live tokens' values. The directory is
in `config/restic/include.txt` (installed to `/etc/restic/include.txt` by
`ansible/host.yml`), so the nightly restic backup carries it. Known gap: until
that include reaches the box (the next `fleet-host-config` run after merge) the
state is not backed up, and `/etc/restic/` itself is root-owned, so this repo
cannot prove what the live list holds; check with
`grep cloudflare-tokens /etc/restic/include.txt`. If the state is lost, delete
the old tokens in the Cloudflare dashboard (names start `gha-`, and
`vps-grafana-` for the host token, which is not a GitHub secret) and apply again
to mint fresh ones.

### State encryption

The state file holds the token values, so it is encrypted with OpenTofu's own
state encryption (https://opentofu.org/docs/language/state/encryption/):
AES-GCM with a key derived (PBKDF2) from a passphrase. The `encryption` block is
in `versions.tf`. The passphrase is the sensitive variable `state_passphrase`,
set as `TF_VAR_state_passphrase` from the private env file
`cloudflare-tokens-apply.service` loads (see its `EnvironmentFile=` line),
mode 0600. The unit requires that file, so without it the apply fails before
tofu runs instead of writing a plain state. The file sits
next to the other Cloudflare env files, so the nightly backup carries it with
the state. Without the passphrase the state cannot be read: treat that like a
lost state (see above).

Place the key once, by hand, before the first apply of this config. `KEYFILE`
is the path in the unit's `EnvironmentFile=` line (`%h` in a unit is the
user's home):

    (umask 077; printf 'TF_VAR_state_passphrase=%s\n' "$(openssl rand -base64 32)" > "$KEYFILE")

The first apply reads the plain state through the `fallback` block and writes it
encrypted. Check that
`grep -c '"resources"' ~/.local/state/fleet-ops/cloudflare-tokens/terraform.tfstate`
prints 0. OpenTofu writes `.backup` only when the state changes, so the old
`.backup` stays a plain copy: delete that one `terraform.tfstate.backup`. Then
delete the `fallback` block and the `unencrypted` method from `versions.tf` in a
PR, so a plain state is refused from then on.

A hand run of `tofu` needs the same variable, from the same file the unit
loads (`KEYFILE` is still set from the step above):
`systemd-run --user --wait --pipe -p EnvironmentFile="$KEYFILE" -p WorkingDirectory=/var/lib/fleet-ops/repo ~/.local/bin/tofu -chdir=infra/cloudflare-tokens plan`.

## Apply

Install: OpenTofu `1.13.1` is installed by `ansible/host.yml` (pinned release,
sha256 checked) into `~/.local/bin/tofu`.

    cd infra/cloudflare-tokens
    set -a; . ~/.config/cloudflare/token-minter.env; set +a
    TF_VAR_github_app_pem="$(cat ~/.config/cloudflare/nishfleet-secrets.private-key.pem)" sh -c 'tofu init && tofu plan && tofu apply'

The key is set for that one command only, so it does not stay in the shell.

Run it from an interactive session of the admin login, not from a jailed worker:
the worker jails hide `~/.config/cloudflare`, which holds the minter token and
the App key, on purpose (AGENTS.md, "Cloudflare credentials on this host"). The
GitHub secrets are written by the App, not by the `gh` login.

`~/.config/cloudflare/token-minter.env` holds `CLOUDFLARE_API_TOKEN=<minter>`: a
user token with `API Tokens Write` plus every permission group listed above
(Cloudflare only lets a token create tokens whose permissions are a subset of its
own), and, for the backup bucket, `Workers R2 Storage Write` (it creates the
bucket and its lifecycle rule). Lock it to the VPS addresses. It is `0600`, it
is read by this directory only, and it is not a GitHub secret.

### First apply

Read the plan before applying. The plan resolves every permission group name
against the live API, so it is the first real proof of the names. After the
apply, run one workflow per repo (a `workflow_dispatch` of the deploy or
export job) and add any permission group a job reports as missing to that
repo's list in `main.tf`. Permissions here were derived by reading each workflow
and `wrangler` config, not by running them.

## VPS-only tokens

`vps_cidrs` defaults to `[]` (the addresses are not kept in git). `vps-grafana`
sets `vps_only = true`, so the apply needs the addresses on every run. They live
in the gitignored `~/.config/cloudflare/vps-cidrs.tfvars`, which
`cloudflare-tokens-apply.service` passes with `-var-file=`, so the weekly
rotation supplies them with no hand step. The file holds one line:

```hcl
vps_cidrs = ["<ipv4>/32", "<ipv6>/128"]
```

Read the addresses on the box with `curl -4 -s ifconfig.me` and
`curl -6 -s ifconfig.me`. Place the file before the first apply that includes
`vps-grafana`.

**The apply checks the file against the host.** The unit's `ExecStartPre` reads
the host's current addresses from the same two sources and fails the unit
before the apply when a current address is not in the file: an address change
otherwise leaves the apply succeeding with a token locked to dead addresses
(fleet-ops#10969), and Grafana's Cloudflare queries fail while the renewal
stays green. When the check fails, refresh the file in one command and start
the unit again:

```sh
printf 'vps_cidrs = ["%s/32", "%s/128"]\n' "$(curl -4 -s ifconfig.me)" "$(curl -6 -s ifconfig.me)" > ~/.config/cloudflare/vps-cidrs.tfvars
```

If the host's egress address changes for good, this one command is the whole
fix: a changed `vps_cidrs` is a change to the token resource, so the next apply
mints `vps-grafana` locked to the fresh addresses, and an unchanged file
changes nothing on a healthy apply.

The `precondition` on the token resource stays: with `vps_only =
true` and an empty `vps_cidrs`, the plan fails (fail-closed) instead of minting
an unlocked token. That failure stops the whole apply, so no other token is
renewed either; it is loud (the unit shows in
`systemctl --user list-units --state=failed`) and the tokens keep working until
45 days after their last rotation, which
leaves about two weeks to place the file after the first failed weekly run.

## Rotation

Each token has a `time_rotating` resource (30 days, `rotation_days`) and
expires 45 days after it was made (`expiry_days`). When 30 days have passed, the
next `tofu apply` replaces the `time_rotating` resource, which replaces the token
(`replace_triggered_by`) and rewrites the GitHub secret, or the VPS file for
`vps-grafana`. The new token is created first and the old one deleted after the
secret is rewritten (`create_before_destroy`), so a running deploy never sees a
dead token. Token names end in the creation date, so the old and new tokens can
coexist.

`vps-grafana` has a second consumer that a rewritten file does not reach:
Grafana mounts a **copy** of the file as the `grafana-cloudflare-api-token`
Podman secret, and `ansible/tasks/secrets.yml` recreates that copy on a
host-config run. So the apply's `ExecStartPost` starts
`fleet-host-config.service`, the writer that already does that, instead of
writing the secret a second time: it replaces the copy only when the value
changed and restarts `fleet-grafana.service` only then. Without that step the
window between a rotation and the next host-config run would leave Grafana
holding a token the apply had just deleted, and the Cloudflare spend watch
(fleet-ops#9355) would read nothing meanwhile. There is no host-config timer,
so that window has no other bound. polkit grants user `nish` the verb `start` on
that unit and nothing else (`rootfs/etc/polkit-1/rules.d/50-fleet-host-config.rules`).

Rotation happens only when `tofu apply` runs. If no apply happens within 45
days of the last one, the tokens expire and the deploys that read them fail. The
renewal timer below is what runs it.

## Renewal

Rotation is time-driven: Cloudflare keys expire on a date, so a schedule is the
right trigger (not an event).

| Unit | File | What |
|---|---|---|
| `cloudflare-tokens-apply.service` | `systemd/cloudflare-tokens-apply.service` | oneshot: `tofu -chdir=infra/cloudflare-tokens apply -auto-approve -input=false`, run from `/var/lib/fleet-ops/repo` |
| `cloudflare-tokens-apply.timer` | `systemd/cloudflare-tokens-apply.timer` | `OnCalendar=weekly`, `Persistent=true`, `RandomizedDelaySec=1h` |

Weekly, because tokens rotate at 30 days and expire at 45: the apply does nothing
for three weeks, then replaces them, and two missed weeks still leave slack.

- Credentials: `EnvironmentFile=%h/.config/cloudflare/token-minter.env` for Cloudflare. GitHub
  secrets are written by the `nishfleet-secrets` GitHub App (Secrets and Environments write only,
  installed on the repos in `main.tf`); its key is `~/.config/cloudflare/nishfleet-secrets.private-key.pem`, mode 0600,
  in the directory every worker jail hides.
  When a repo is added to `main.tf`, add it to the App's installation too.
- State: the unit sets no state path. It uses the `backend "local"` path in
  `versions.tf` (`~/.local/state/fleet-ops/cloudflare-tokens/terraform.tfstate`),
  the same file as a hand apply. The provider cache goes to
  `~/.cache/fleet-ops/cloudflare-tokens-tofu` (`TF_DATA_DIR`) because the root-owned checkout is read-only to nish.
  `ExecStartPre` runs `tofu init`.
- Failure is loud: the unit shows in
  `systemctl --user list-units --state=failed` (a user unit is not scraped, so
  no alert fires on it). Logs:
  `journalctl --user -u cloudflare-tokens-apply.service`.
- `tofu` is installed to `~/.local/bin/tofu` by `ansible/host.yml` (root, on the
  `fleet-host-config` run after merge). Until then the unit fails on a missing
  binary.

The deploy copies both units (`ansible/tasks/user-files.yml`). Enable once:

    systemctl --user enable --now cloudflare-tokens-apply.timer
    systemctl --user start cloudflare-tokens-apply.service   # first run now, then read the journal

The user units live in `systemd/`, not in `ansible/host.yml`: that playbook is
the root-owned half (it installs `tofu` and the restic list).

Switch the renewal off: `systemctl --user disable --now cloudflare-tokens-apply.timer`.
To retire it for good, also `systemctl --user unlink` both unit names and delete
`systemd/cloudflare-tokens-apply.service` and `.timer` from the repo. The tokens
then keep working until their expiry date (at most 45 days after the last apply).

## Switch it off and delete it

1. `tofu destroy` (same environment as apply). It deletes every Cloudflare token
   this config made and every GitHub secret it wrote, and it deletes the VPS
   file `~/.config/cloudflare/deploy-ci.env` too, because that file is a
   resource of this config (`local_sensitive_file.token`). Delete
   `~/.config/cloudflare/vps-cidrs.tfvars` by hand.
2. The workflows then read nothing (or fall back to the org secret). Recreate
   whichever secrets you still want by hand.
3. Remove `infra/cloudflare-tokens/`, the renewal units in `systemd/`, the
   `cloudflare-tokens-tofu` job and the tofu stub step in
   `.github/workflows/ci.yml`, the OpenTofu tasks in `ansible/host.yml` (in the
   same step: destroy deletes `deploy-ci.env`, so a `grafana_secrets` entry left
   pointing at it fails the next host-config run), and the state line in
   `config/restic/include.txt`.
4. Delete `~/.local/state/fleet-ops/cloudflare-tokens/` and
   `~/.config/cloudflare/token-minter.env`, and revoke the minter token in the
   Cloudflare dashboard.

To pause rotation without deleting anything, switch the timer off (see
"Renewal"); the tokens keep working until their expiry date.

## CI

`cloudflare-tokens-tofu` in `.github/workflows/ci.yml` runs `tofu fmt -check`,
`tofu init -backend=false` and `tofu validate` with `opentofu/setup-opentofu`
pinned by SHA. It has no Cloudflare or GitHub credential and never plans.

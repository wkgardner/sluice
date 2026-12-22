# Deploying sluice on CHTC

A first-install checklist for standing sluice up on a CHTC login node, in order.

This is the deployment-shaped subset only. Once it is running, **[OPERATING.md](OPERATING.md)
is the guide** — day-to-day commands, what to do when a run is stuck, and how to let
colleagues operate it are all there and are not repeated here.

Budget an hour, most of it spent finding the paths in step 6.

---

## What you are building

One daemon, in a `screen` session, on **one** CHTC login node, with its state database on
your shared home directory. That shape is not incidental — it is the decision recorded in
[ADR-0007](adr/0007-shared-operations-on-one-host.md), and two consequences matter before you
start:

- **Pick one login node and always use it.** The daemon claims the database for the host it
  starts on. Commands from any other node are refused by name — that refusal is the feature,
  because two login nodes writing one SQLite file over NFS corrupts it silently.
- **CHTC has no scratch.** Every working path in the config is one you choose explicitly.
  sluice has no temp-directory default to fall back on, deliberately: a missing path is a
  load-time error rather than data written somewhere nobody looks.

---

## 1. Check that what you want is actually published

sluice is deployed by cloning it, so **whatever is on the branch you clone is what you get.**
Unpushed work does not exist as far as CHTC is concerned. From your dev machine:

```bash
git status -sb                    # "ahead N" means N commits CHTC will not get
git log --oneline origin/main -1  # what a default clone would land on
```

If the fixes you want are still local, push them before cloning — and note which **branch**
they are on. Installing from a branch that predates them gives you a sluice missing its most
recent production fixes, and nothing in the install will warn you.

## 2. Get pixi

sluice runs inside a pixi environment; `pixi.lock` covers `linux-64`, so the CHTC side is
already solved for.

```bash
curl -fsSL https://pixi.sh/install.sh | bash
```

Open a new shell afterwards so `pixi` is on your PATH.

## 3. Clone the repo

```bash
git clone <repo-url> ~/sluice
cd ~/sluice
git checkout <branch>   # only if the work you need is not on main yet — see step 1
```

To upgrade later, `git pull` in this directory and re-run steps 4, 5 and 7.

## 4. Put `sluice` on your PATH

```bash
./install.sh
```

It writes one wrapper into `~/.local/bin`, needs no sudo, and verifies the wrapper runs
before reporting success. If `~/.local/bin` is not on your PATH it prints the exact line to
add. Skipping this is fine, but then every command below is
`pixi run --manifest-path ~/sluice/pixi.toml sluice ...` instead of `sluice ...`.

## 5. Create the installation

```bash
sluice setup
```

This writes `~/.sluice/config.toml` containing **every** config key — the ones it can fill,
filled; the ones only you know, present and empty — plus the `state/`, `logs/` and `secrets/`
directories. Re-run it safely after every upgrade.

**If colleagues need to operate sluice**, add the group now:

```bash
sluice setup --shared-group <unix-group>
```

That widens the config and state directory to the group and leaves `secrets/` at 0700. They
get to see state, hold runs and clear errors; they never get the credentials, because
operating sluice does not require them.

## 6. Write the secrets, then fill in the config

**Secrets are files, never config values.** Create them by hand, readable only by you:

```bash
umask 077
printf '%s' '<rsync-password>'   > ~/.sluice/secrets/remote_password
printf '%s' '<labkey-api-key>'   > ~/.sluice/secrets/labkey_api_key
```

Slack is optional; if you want it, `secrets/slack_bot_token` and `secrets/slack_mentions`
follow the same pattern and `slack_enabled` turns it on.

Then open `~/.sluice/config.toml` and fill in every empty key. Each one is explained in place
in the file. These are the ones only you can answer:

| Group | Keys |
|---|---|
| **detection** | `remote_user`, `remote_host`, `remote_source_path` |
| **storage** | `local_staging_dir`, `disk_quota_root` |
| **labkey** | `labkey_server`, `labkey_experiments_project`, `labkey_query` |
| **sample registration** | `labkey_sample_registry_project`, `labkey_sample_registry_list`, `labkey_sample_authority_list` |
| **remv import** | `labkey_remv_project`, `labkey_remv_assay`, `labkey_remv_api_key_file` |
| **nvd** | `nvd_repo_dir`, `nvd_results_base` |
| **nvd reference data** | `nvd_blast_db`, `nvd_blast_db_prefix`, `nvd_blast_db_version`, `nvd_taxonomy_dir`, `nvd_virus_index`, `nvd_virus_index_version` |
| **nvd labkey upload** | `nvd_labkey_server`, `nvd_labkey_project_name`, `nvd_labkey_blast_fasta_list`, `nvd_labkey_blast_meta_hits_list`, `nvd_labkey_exp_id_guard_list` |
| **profiling** | `profiling_repo_dir`, `profiling_params_file`, `profiling_site_config`, `profiling_results_base` (leave `profiling_profile` empty) |

The **profiling** gate runs REMV (`~/rapid-ww-metagenomics`) before NVD, on the same
samplesheet. sluice launches it as

```
pixi run --manifest-path <repo>/pixi.toml nextflow run <repo> -c <site config> \
    -params-file <params.yaml> -work-dir <results_base>/<exp>/remv-work \
    -with-trace <results_base>/<exp>/remv-results/pipeline_info/execution_trace.txt \
    --input <samplesheet> --outdir <results_base>/<exp>/remv-results \
    --run_id rww_<sequencing date>_<exp> -resume
```

so the operator supplies two files:

- **`params.yaml`** (in `~/.sluice/profiling/`) — a copy of a run's REMV params YAML (such as
  `rww_32824.yaml`) **minus** `input`, `outdir` and `run_id`: the reference paths,
  `ospool_accounting_group`, and `ospool_staging_root`. Point `ospool_staging_root` at **one
  shared folder** on /staging, not a per-experiment one: its `containers/` must already hold
  `rww_helpers_v1.sif` (built from REMV's `ospool-local/containers/rww_helpers.def`, never
  pulled), and the BioContainers images cached there are reused across runs. sluice overrides
  the `workDir` it implies with a per-experiment `-work-dir`.
- **`site.config`** — REMV's `ospool-local/ospool.config` (git-ignored in that repo, so point at it
  or copy it). Keep its `requirements = … (Target.HasCHTCStaging == true)` expression and
  `transfer_output_files = ""`, and no `tower {}` block.

REMV pins its own Nextflow (≥ 26.04.0) in `pixi.toml`, so pixi on the host is all sluice needs.

**BLAST from execute-point local disk** is optional and needs no new profile: it changes how the
`nvd` gate launches, not which gates run. When the cluster keeps a copy of the BLAST database on
each execute point's local disk (bind-mounted into containers by the admins), set
`nvd_local_blast_db` to that path and `nvd_staging_mount` to the shared mount `nvd_blast_db` sits
under (`/staging`), then restart the daemon. Leave `nvd_blast_db` on the shared path: the pipeline
checks it on this machine. At each launch the gate writes `nvd-local-blast.config` next to the
run's `nvd-params.yaml` and hands it to Nextflow last.

A missed redirect is silent: BLAST still works, just slowly from the shared copy. On the first
run, check both:

```bash
# every BLAST task's wrapper points at the local copy (must equal the BLAST task count)
grep -l '<nvd_local_blast_db>' <nvd work dir>/*/*/.command.run | wc -l
# BLAST %cpu in the trace: about 2600 when it waits on storage, about 12700 when it computes
```

**Switching live runs onto profiling** is a separate, deliberate step: deploy, fill in and
`sluice doctor` the profiling keys, then `sluice set-default-profile production-v3.2`. Only runs
detected after that get the new gate.

**Switching live runs onto registration** means `production-v3.3`, which also includes profiling,
so finish profiling's setup first. `sluice doctor` checks the newest profile's keys, so it reports
the sample registration and profiling keys as missing until they are filled in, even while the live
database is on an older profile. Then:

1. Fill in the sample registration keys, pointing `labkey_sample_registry_list` at a test list, and
   leave `labkey_register_dry_run = true`.
2. `sluice set-default-profile production-v3.3`, and read the `[DRY-RUN]` report on the next run.
3. Set `labkey_register_dry_run = false`, still on the test list, and restart the daemon. Check that
   the next run's rows really landed in the test list.
4. Point `labkey_sample_registry_list` at the production list and restart the daemon again.

The daemon reads the config only at startup, so an edit does nothing until it restarts. Registration
uses the LabKey API key throughout; step 3 is when it first writes to a list, and step 4 is when it
writes to the production one.

**Switching live runs onto the REMV import** means `production-v3.4`, which includes registration
and profiling, so finish their setup first. The import writes to LabKey from its first run: it has
no dry-run setting, because a gate may not count itself done without doing its work.

1. Fill in the **remv import** keys. `labkey_remv_project` is the LabKey folder holding the REMV
   assay and `labkey_remv_assay` the assay's name. `labkey_remv_api_key_file` is a key file
   (mode 600) whose account may **insert** in that folder. It can be the same file as
   `labkey_api_key_file` if that key has the permission. `sluice doctor` checks the file is there,
   not the permission.
2. Dry-run the import on a finished run's results, from the daemon's host:
   `sluice import-remv-run --results <results_base>/<exp>/remv-results --experiment <exp> --sequencing-run <run folder>`.
   It checks everything and contacts no one.
3. Import one run by hand with `--import`, and look at it in LabKey under its plate's batch.
4. `sluice set-default-profile production-v3.4` and restart the daemon. Every run detected after
   that imports automatically.

Two of these are worth extra care on CHTC:

- **`local_staging_dir` and `nvd_results_base` are where the data actually lands.** Point
  them at real, existing, writable paths with room for sequencing runs. There is no scratch
  to absorb a wrong guess.
- **`disk_quota_root` is the directory whose CephFS quota is checked before a download.**
  Point it at the quota root covering `local_staging_dir`, or the check measures the wrong
  filesystem. Note that this check **fails open**: on a filesystem that does not report quota
  xattrs it warns and proceeds, so on CHTC it may be doing nothing for you. Do not treat a
  clean `doctor` as proof you have disk space.

`remote_source_path` must point at the folder *containing* run directories, not at a run —
[OPERATING.md](OPERATING.md#pointing-sluice-at-your-data) has the worked example. The
trailing slash is added for you.

## 7. Prove the installation works before starting anything

```bash
sluice doctor
```

This is the gate, not a formality — it is the difference between finding a wrong path now and
finding it when the first real run half-completes. Fix what it reports, then re-run it until
it is clean. See "Checking the installation" in [OPERATING.md](OPERATING.md) for how to read
the output.

## 8. Start the daemon

```bash
screen -S sluice
sluice daemon
```

Detach with `Ctrl-A D`. Confirm it took:

```bash
sluice status
```

The first line reports `daemon  running, last look <timestamp>` — a real check against the
lock file, not a guess. If it says `NOT RUNNING`, it is not running.

---

## After a reboot, nothing brings it back

A login node reboot leaves you with no daemon and no notification. Restarting it is manual:
reattach or recreate the screen session and run `sluice daemon` again.

If manual restarts prove annoying, the untested option on the table is two `cron` lines — an
`@reboot` start plus a `*/5 * * * *` guarded restart. That works because a second daemon
fails instantly on the lock, so a repeating restart is harmless when one is already up. It
needs no root and no service manager. **Nobody has built or tested this yet**; treat it as a
proposal, not instructions.

## What `git clone` does not bring

Everything sluice needs to *run* is tracked. Personal development tooling (editor and agent
settings, design notes) is not, so if you intend to develop on CHTC rather than only run there,
copy that over separately.

"""The declared config surface — what ``sluice setup`` knows how to create and upgrade.

**This is not load-time validation.** ``load_config`` deliberately does not check the key set;
every consumer reads what it needs by subscript at the point of use, so a missing key fails loudly
inside the component that needed it. This schema serves a different job: it is what lets setup
*generate* a config, *upgrade* one across a release, and explain each key to whoever is filling it
in.

**It cannot drift.** ``tests/test_config_schema.py`` extracts every ``config["key"]`` and
``config.get("key")`` from the source tree and asserts this schema covers them. A new key added to
a gate without a schema entry fails that test, so the two cannot silently diverge — the same
technique as the predicate-twin guard.

**Keys arrive with their feature.** Only what the code reads today is declared. Configuration for
unbuilt gates (the Globus pair, registration) lands with those gates, exactly as their migrations
and profile entries do. That is why this list is shorter than ``config.example.json``, which still
carries entries from the original design of record that nothing reads.
"""

import dataclasses
import enum

__all__ = [
    "CONFIG_FIELDS",
    "ConfigField",
    "FieldKind",
    "ProbeKind",
    "fields_by_group",
]


class FieldKind(enum.Enum):
    """How ``sluice setup`` should treat a field.

    The distinction that matters is who owns the path. ``MANAGED_PATH`` is
    sluice's own working state, so setup picks a sensible location under the
    sluice home and creates it. ``EXTERNAL_PATH`` points at something that already
    exists in the world — a mount, a reference database, a watch directory — so
    setup can only ask, never invent.
    """

    MANAGED_PATH = "managed_path"
    EXTERNAL_PATH = "external_path"
    SECRET_FILE = "secret_file"
    VALUE = "value"


class ProbeKind(enum.Enum):
    """How ``sluice doctor`` can verify a config key — its *verifiability*.

    Distinct from ``FieldKind``, which answers who supplies the value and whether
    ``sluice setup`` can invent it; the two deliberately do not line up (design
    spec §5). ``NONE`` means "nothing to verify **beyond** presence" — doctor
    still requires the key to be set, because nothing else does: ``load_config``
    declines to validate the key set and the schema guard only checks the source
    tree. That is why ``ConfigField.probe`` has no default.
    """

    PATH_EXISTS = "path_exists"  # a directory or file that must be there
    SECRET_READABLE = "secret_readable"  # a credential file: present and non-empty
    HOST_REACHABLE = "host_reachable"  # part of a connection to another machine
    ENDPOINT = "endpoint"  # names a service or a container within one
    TOOLCHAIN = "toolchain"  # a command run through a pinned environment
    NONE = "none"  # a tuning value; presence is the whole check


@dataclasses.dataclass(frozen=True)
class ConfigField:
    """One config key: what it is, who supplies it, and what it defaults to."""

    name: str
    kind: FieldKind
    group: str
    help: str
    # No default, deliberately (design spec D5): adding a config key must be
    # impossible without answering "can doctor check this?". Declared before the
    # defaulted fields below because a non-default field cannot follow a
    # defaulted one in a dataclass.
    probe: ProbeKind
    default: object = None
    # Relative to the sluice home, for MANAGED_PATH and SECRET_FILE fields.
    home_relative: str | None = None
    required: bool = True

    @property
    def is_operator_supplied(self) -> bool:
        """Whether a human has to provide this — setup cannot invent it."""
        return self.kind in (FieldKind.EXTERNAL_PATH, FieldKind.SECRET_FILE) or (
            self.kind is FieldKind.VALUE and self.default is None
        )


CONFIG_FIELDS: tuple[ConfigField, ...] = (
    # -- sluice's own state -------------------------------------------------
    ConfigField(
        "state_file",
        FieldKind.MANAGED_PATH,
        "sluice state",
        "The SQLite database holding all run state. sluice's source of truth.",
        probe=ProbeKind.PATH_EXISTS,
        home_relative="state/sluice_state.db",
    ),
    ConfigField(
        "events_file",
        FieldKind.MANAGED_PATH,
        "sluice state",
        "The rotating structured event log (one JSON object per line).",
        probe=ProbeKind.PATH_EXISTS,
        home_relative="logs/events.jsonl",
    ),
    ConfigField(
        "run_events_dir",
        FieldKind.MANAGED_PATH,
        "sluice state",
        "Per-run event logs, one file per run — the fastest way to read one run's history.",
        probe=ProbeKind.PATH_EXISTS,
        home_relative="logs/runs",
    ),
    ConfigField(
        "events_max_mb",
        FieldKind.VALUE,
        "sluice state",
        "Rotate the event log once it reaches this many megabytes.",
        probe=ProbeKind.NONE,
        default=50,
    ),
    ConfigField(
        "events_backup_count",
        FieldKind.VALUE,
        "sluice state",
        "How many rotated event logs to keep.",
        probe=ProbeKind.NONE,
        default=10,
    ),
    ConfigField(
        "poll_interval_minutes",
        FieldKind.VALUE,
        "sluice state",
        "How long the daemon sleeps between looks. Also the worst-case delay "
        "before an operator command takes effect.",
        probe=ProbeKind.NONE,
        default=10,
    ),
    # -- where the data comes from -----------------------------------------
    ConfigField(
        "watch_dir",
        FieldKind.EXTERNAL_PATH,
        "detection",
        "Local directory scanned for new runs. Used only in local-source mode.",
        probe=ProbeKind.PATH_EXISTS,
        required=False,
    ),
    ConfigField(
        "remote_user",
        FieldKind.VALUE,
        "detection",
        "SSH user on the sequencing server.",
        probe=ProbeKind.HOST_REACHABLE,
    ),
    ConfigField(
        "remote_host",
        FieldKind.VALUE,
        "detection",
        "Hostname of the sequencing server.",
        probe=ProbeKind.HOST_REACHABLE,
    ),
    ConfigField(
        "remote_source_path",
        FieldKind.VALUE,
        "detection",
        "Path on the sequencing server holding run directories. Must point at "
        "the folder CONTAINING the run directories, not at a run or a delivery "
        "inside one. A trailing slash is added for you if you leave it off. "
        "Relative paths are relative to the SSH user's home.",
        probe=ProbeKind.HOST_REACHABLE,
    ),
    ConfigField(
        "password_file",
        FieldKind.SECRET_FILE,
        "detection",
        "File containing the SSH password. Never stored in config itself.",
        probe=ProbeKind.SECRET_READABLE,
        home_relative="secrets/remote_password",
    ),
    ConfigField(
        "local_source_dir",
        FieldKind.EXTERNAL_PATH,
        "detection",
        "Local directory to transfer FROM instead of over SSH. Set this to "
        "rehearse the whole pipeline with no credentials at all; leave empty for "
        "normal operation.",
        probe=ProbeKind.PATH_EXISTS,
        required=False,
    ),
    # -- staging and disk ---------------------------------------------------
    ConfigField(
        "local_staging_dir",
        FieldKind.EXTERNAL_PATH,
        "storage",
        "Where run data is staged, keyed by experiment id. Usually the shared "
        "CephFS tree — large, and NOT where NVD launches from.",
        probe=ProbeKind.PATH_EXISTS,
    ),
    ConfigField(
        "disk_quota_root",
        FieldKind.EXTERNAL_PATH,
        "storage",
        "Directory the CephFS quota is set on. Read for free space before a "
        "download starts.",
        probe=ProbeKind.PATH_EXISTS,
    ),
    ConfigField(
        "disk_headroom_multiplier",
        FieldKind.VALUE,
        "storage",
        "Require this many times a run's size free before downloading it.",
        probe=ProbeKind.NONE,
        default=2,
    ),
    # -- download behaviour -------------------------------------------------
    ConfigField(
        "parallel_downloads",
        FieldKind.VALUE,
        "download",
        "Maximum simultaneous file transfers.",
        probe=ProbeKind.NONE,
        default=4,
    ),
    ConfigField(
        "download_wave_size",
        FieldKind.VALUE,
        "download",
        "How many transfers to add at a time while ramping up.",
        probe=ProbeKind.NONE,
        default=4,
    ),
    ConfigField(
        "download_ramp_delay_seconds",
        FieldKind.VALUE,
        "download",
        "Pause between ramp waves, to avoid tripping the server's connection limit.",
        probe=ProbeKind.NONE,
        default=2,
    ),
    # -- LabKey -------------------------------------------------------------
    ConfigField(
        "labkey_server",
        FieldKind.VALUE,
        "labkey",
        "LabKey server hostname.",
        probe=ProbeKind.ENDPOINT,
    ),
    ConfigField(
        "labkey_experiments_project",
        FieldKind.VALUE,
        "labkey",
        "LabKey project path that experiments are created under.",
        probe=ProbeKind.ENDPOINT,
    ),
    ConfigField(
        "labkey_schema",
        FieldKind.VALUE,
        "labkey",
        "LabKey schema holding the experiments list.",
        probe=ProbeKind.ENDPOINT,
        default="lists",
    ),
    ConfigField(
        "labkey_query",
        FieldKind.VALUE,
        "labkey",
        "LabKey query (list) name for experiments.",
        probe=ProbeKind.ENDPOINT,
    ),
    ConfigField(
        "labkey_api_key_file",
        FieldKind.SECRET_FILE,
        "labkey",
        "File containing the LabKey API key. Never stored in config itself.",
        probe=ProbeKind.SECRET_READABLE,
        home_relative="secrets/labkey_api_key",
    ),
    # -- Sample registration -------------------------------------------------
    # The ``registration`` gate's LabKey lists. Same server and API key as the
    # experiment gate, but a different project: the sample-metadata lists live
    # with the lab's metagenomics project, not with the experiments.
    ConfigField(
        "labkey_sample_registry_project",
        FieldKind.VALUE,
        "sample registration",
        "LabKey project path holding the sample-metadata and authority lists.",
        probe=ProbeKind.ENDPOINT,
    ),
    ConfigField(
        "labkey_sample_registry_list",
        FieldKind.VALUE,
        "sample registration",
        "LabKey list that new samples are registered into, one row per sample "
        "label. Point it at a test list while shaking down.",
        probe=ProbeKind.ENDPOINT,
    ),
    ConfigField(
        "labkey_sample_authority_list",
        FieldKind.VALUE,
        "sample registration",
        "LabKey list of known sample-name prefixes and their sewershed name and "
        "location. Samples whose prefix is not on it are skipped and reported.",
        probe=ProbeKind.ENDPOINT,
    ),
    ConfigField(
        "labkey_register_dry_run",
        FieldKind.VALUE,
        "sample registration",
        "When true, registration reads LabKey and reports what it would insert, "
        "but inserts nothing — and still counts the step as done. Re-run those runs "
        "for real with `sluice reset-gate <run> registration` after setting false.",
        probe=ProbeKind.NONE,
        default=True,
    ),
    # -- NVD ----------------------------------------------------------------
    ConfigField(
        "nvd_repo_dir",
        FieldKind.EXTERNAL_PATH,
        "nvd",
        "The NVD repository checkout. Its pyproject.toml pins the tool version "
        "sluice runs, so keeping this on the intended ref is a deployment step.",
        probe=ProbeKind.PATH_EXISTS,
    ),
    ConfigField(
        "nvd_command",
        FieldKind.VALUE,
        "nvd",
        "The nvd executable name inside that environment.",
        probe=ProbeKind.TOOLCHAIN,
        default="nvd",
    ),
    ConfigField(
        "nvd_launch_base",
        FieldKind.MANAGED_PATH,
        "nvd",
        "Where Nextflow launches from. MUST be local disk, never the shared "
        "staging tree — on shared storage --resume silently does nothing and an "
        "interrupted run restarts from zero (errata D2).",
        probe=ProbeKind.PATH_EXISTS,
        home_relative="nvd-launch",
    ),
    ConfigField(
        "nvd_log_dir",
        FieldKind.MANAGED_PATH,
        "nvd",
        "Per-experiment NVD pipeline logs, appended across retries.",
        probe=ProbeKind.PATH_EXISTS,
        home_relative="logs/nvd",
    ),
    ConfigField(
        "nvd_results_base",
        FieldKind.EXTERNAL_PATH,
        "nvd",
        "Base directory for NVD results and work trees. Large.",
        probe=ProbeKind.PATH_EXISTS,
    ),
    ConfigField(
        "nvd_profile",
        FieldKind.VALUE,
        "nvd",
        "Nextflow profile to run under, if any. Leave empty for the default.",
        probe=ProbeKind.NONE,
        required=False,
    ),
    ConfigField(
        "nvd_blast_db",
        FieldKind.EXTERNAL_PATH,
        "nvd reference data",
        "Directory holding the BLAST database.",
        probe=ProbeKind.PATH_EXISTS,
    ),
    ConfigField(
        "nvd_local_blast_db",
        FieldKind.VALUE,
        "nvd reference data",
        "The same BLAST database on each execute point's local disk (for example "
        "/data/core_nt). When set, BLAST reads it there instead of from nvd_blast_db, "
        "which stays the access-point path. Leave empty to read nvd_blast_db.",
        # Lives on the execute points, not this machine, so doctor cannot look at it.
        probe=ProbeKind.NONE,
        required=False,
    ),
    ConfigField(
        "nvd_staging_mount",
        FieldKind.EXTERNAL_PATH,
        "nvd reference data",
        "The symlinked mount nvd_blast_db sits under (for example /staging). Needed "
        "with nvd_local_blast_db: the BLAST redirect restates the mapping user.config "
        "gives this mount, resolving where it points at each launch.",
        probe=ProbeKind.PATH_EXISTS,
        required=False,
    ),
    ConfigField(
        "nvd_blast_db_prefix",
        FieldKind.VALUE,
        "nvd reference data",
        "BLAST database file prefix.",
        probe=ProbeKind.NONE,
    ),
    ConfigField(
        "nvd_blast_db_version",
        FieldKind.VALUE,
        "nvd reference data",
        "BLAST database version, recorded in results for provenance.",
        probe=ProbeKind.NONE,
    ),
    ConfigField(
        "nvd_taxonomy_dir",
        FieldKind.EXTERNAL_PATH,
        "nvd reference data",
        "Directory holding the NCBI taxonomy dump.",
        probe=ProbeKind.PATH_EXISTS,
    ),
    ConfigField(
        "nvd_virus_index",
        FieldKind.EXTERNAL_PATH,
        "nvd reference data",
        "The virus index file.",
        probe=ProbeKind.PATH_EXISTS,
    ),
    ConfigField(
        "nvd_virus_index_version",
        FieldKind.VALUE,
        "nvd reference data",
        "Virus index version, recorded in results for provenance.",
        probe=ProbeKind.NONE,
    ),
    ConfigField(
        "nvd_cutoff_percent",
        FieldKind.VALUE,
        "nvd analysis",
        "Abundance cutoff below which hits are discarded.",
        probe=ProbeKind.NONE,
        default=0.001,
    ),
    ConfigField(
        "nvd_entropy",
        FieldKind.VALUE,
        "nvd analysis",
        "Entropy filter threshold.",
        probe=ProbeKind.NONE,
        default=0.9,
    ),
    ConfigField(
        "nvd_tax_stringency",
        FieldKind.VALUE,
        "nvd analysis",
        "Taxonomic assignment stringency.",
        probe=ProbeKind.NONE,
        default=0.7,
    ),
    ConfigField(
        "nvd_max_blast_targets",
        FieldKind.VALUE,
        "nvd analysis",
        "Maximum BLAST targets per query.",
        probe=ProbeKind.NONE,
        default=100,
    ),
    ConfigField(
        "nvd_dedup",
        FieldKind.VALUE,
        "nvd analysis",
        "Whether to deduplicate reads.",
        probe=ProbeKind.NONE,
        default=True,
    ),
    ConfigField(
        "nvd_experimental",
        FieldKind.VALUE,
        "nvd analysis",
        "Whether to enable NVD's experimental release-candidate features. "
        "Production has always run true.",
        probe=ProbeKind.NONE,
        default=True,
    ),
    ConfigField(
        "nvd_filter_low_complexity_reads",
        FieldKind.VALUE,
        "nvd analysis",
        "Whether to filter reads below NVD's minimum 5-mer entropy. "
        "Production has always run true.",
        probe=ProbeKind.NONE,
        default=True,
    ),
    ConfigField(
        "nvd_trim_adapters",
        FieldKind.VALUE,
        "nvd analysis",
        "Whether to trim sequencing adapters before analysis.",
        probe=ProbeKind.NONE,
        default=True,
    ),
    # -- NVD's own LabKey upload --------------------------------------------
    # Distinct from the `labkey` group above, which is where sluice creates the
    # experiment. These say where NVD puts its *results*, and they are a separate
    # container on purpose — production uploads hits to a project the experiments
    # do not live in. Every one of them must be emitted into the params file:
    # NVD defaults anything absent to the production list compiled into its own
    # repo, so an omitted key uploads real results rather than failing.
    ConfigField(
        "nvd_labkey",
        FieldKind.VALUE,
        "nvd labkey upload",
        "Whether NVD uploads its results to LabKey at all.",
        probe=ProbeKind.NONE,
        default=True,
    ),
    ConfigField(
        "nvd_labkey_server",
        FieldKind.VALUE,
        "nvd labkey upload",
        "LabKey server NVD uploads results to. Usually the same host as "
        "labkey_server, but kept separate so results can be sent elsewhere.",
        probe=ProbeKind.ENDPOINT,
    ),
    ConfigField(
        "nvd_labkey_project_name",
        FieldKind.VALUE,
        "nvd labkey upload",
        "LabKey project path holding the hit lists NVD writes into.",
        probe=ProbeKind.ENDPOINT,
    ),
    ConfigField(
        "nvd_labkey_schema",
        FieldKind.VALUE,
        "nvd labkey upload",
        "LabKey schema holding the hit lists.",
        probe=ProbeKind.ENDPOINT,
        default="lists",
    ),
    ConfigField(
        "nvd_labkey_blast_fasta_list",
        FieldKind.VALUE,
        "nvd labkey upload",
        "LabKey list receiving the per-hit FASTA records.",
        probe=ProbeKind.ENDPOINT,
    ),
    ConfigField(
        "nvd_labkey_blast_meta_hits_list",
        FieldKind.VALUE,
        "nvd labkey upload",
        "LabKey list receiving the expanded metagenomic BLAST hits.",
        probe=ProbeKind.ENDPOINT,
    ),
    # -- Profiling (REMV, before NVD) ---------------------------------------
    ConfigField(
        "profiling_repo_dir",
        FieldKind.EXTERNAL_PATH,
        "profiling",
        "The REMV (rapid-ww-metagenomics) pipeline checkout. Its pixi.toml "
        "pins the Nextflow (>=26.04.0) the pipeline requires.",
        probe=ProbeKind.PATH_EXISTS,
    ),
    ConfigField(
        "profiling_params_file",
        FieldKind.EXTERNAL_PATH,
        "profiling",
        "The operator's REMV params YAML: reference paths, a shared "
        "ospool_staging_root (holding containers/) and ospool_accounting_group. "
        "Must NOT set input, outdir or run_id — sluice passes those per run. "
        "Keep it in ~/.sluice/profiling/.",
        probe=ProbeKind.PATH_EXISTS,
    ),
    ConfigField(
        "profiling_site_config",
        FieldKind.EXTERNAL_PATH,
        "profiling",
        "The Nextflow site config: the OSPool config file that ships with "
        "REMV (CHTC executor and the container each process runs in). No tower "
        "block or other secrets.",
        probe=ProbeKind.PATH_EXISTS,
    ),
    ConfigField(
        "profiling_results_base",
        FieldKind.EXTERNAL_PATH,
        "profiling",
        "Base directory for per-experiment profiling results and work trees: "
        "REMV writes <base>/<experiment id>/remv-results and remv-work. Set it "
        "to the same directory as nvd_results_base so both pipelines' folders "
        "sit side by side under each experiment. Must be on the shared staging "
        "tree so compute nodes can reach it.",
        probe=ProbeKind.PATH_EXISTS,
    ),
    ConfigField(
        "profiling_launch_base",
        FieldKind.MANAGED_PATH,
        "profiling",
        "Where the profiling Nextflow run launches from. MUST be local disk, "
        "never the shared staging tree — --resume depends on it and HTCondor "
        "cannot submit from staging (errata D2).",
        probe=ProbeKind.PATH_EXISTS,
        home_relative="profiling-launch",
    ),
    ConfigField(
        "profiling_log_dir",
        FieldKind.MANAGED_PATH,
        "profiling",
        "Per-experiment profiling pipeline logs, appended across retries.",
        probe=ProbeKind.PATH_EXISTS,
        home_relative="logs/profiling",
    ),
    ConfigField(
        "profiling_profile",
        FieldKind.VALUE,
        "profiling",
        "Nextflow profile from the site config to run under. REMV's OSPool "
        "config has none, so leave it empty.",
        probe=ProbeKind.NONE,
        required=False,
    ),
    # -- REMV import ------------------------------------------------------
    # The ``profiling_import`` gate's LabKey assay. Same server as the other LabKey
    # gates, but its own folder and its own key: the assay lives in a different
    # folder from the experiments, and the key must be allowed to insert there.
    ConfigField(
        "labkey_remv_project",
        FieldKind.VALUE,
        "remv import",
        "LabKey folder path holding the REMV assay that REMV results are imported into.",
        probe=ProbeKind.ENDPOINT,
    ),
    ConfigField(
        "labkey_remv_assay",
        FieldKind.VALUE,
        "remv import",
        "Name of the REMV assay design in that folder.",
        probe=ProbeKind.ENDPOINT,
    ),
    ConfigField(
        "labkey_remv_api_key_file",
        FieldKind.SECRET_FILE,
        "remv import",
        "File containing a LabKey API key that may insert into the REMV assay's "
        "folder. May be the same file as labkey_api_key_file if that key can.",
        probe=ProbeKind.SECRET_READABLE,
        home_relative="secrets/labkey_remv_api_key",
    ),
    # -- Slack --------------------------------------------------------------
    ConfigField(
        "slack_enabled",
        FieldKind.VALUE,
        "slack",
        "Whether to post run notifications to Slack.",
        probe=ProbeKind.NONE,
        default=False,
    ),
    ConfigField(
        "slack_channel",
        FieldKind.VALUE,
        "slack",
        "Channel id to post into.",
        probe=ProbeKind.ENDPOINT,
        required=False,
    ),
    ConfigField(
        "slack_bot_token_file",
        FieldKind.SECRET_FILE,
        "slack",
        "File containing the Slack bot token. Never stored in config itself.",
        probe=ProbeKind.SECRET_READABLE,
        home_relative="secrets/slack_bot_token",
        required=False,
    ),
    ConfigField(
        "slack_user_id_file",
        FieldKind.SECRET_FILE,
        "slack",
        "File listing Slack user ids to @-mention when a run needs a human, one "
        "per line.",
        probe=ProbeKind.SECRET_READABLE,
        home_relative="secrets/slack_mentions",
        required=False,
    ),
)


def fields_by_group() -> dict[str, list[ConfigField]]:
    """The fields grouped for display, preserving declaration order within a group."""
    grouped: dict[str, list[ConfigField]] = {}
    for field in CONFIG_FIELDS:
        grouped.setdefault(field.group, []).append(field)
    return grouped

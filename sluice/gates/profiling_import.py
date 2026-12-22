"""The ``profiling_import`` gate — order 6: put a run's REMV results into the LabKey REMV assay.

Runs after ``profiling`` (REMV) has finished. Reads the run's REMV results folder
(``results_dir_for`` from ``profiling.py``, so both gates agree where it is) and imports ONE assay
run, holding every sample's EsViritu detections, into the REMV assay, in the batch named after the
run's sequencing-run folder (one batch per plate).

The rules (user, 2026-12-02: "all or nothing, atomic, fail hard"):

- Every check of the results finishes before LabKey is contacted, so a bad run never reaches it.
- Any problem refuses the WHOLE run. Nothing is skipped, retried, filled in (an empty value is
  sent as null, never 0) or imported "as far as it goes".
- The import is a single ``importRun`` call, which LabKey saves in one transaction.
- A run whose ``run_id`` is already in the assay is SUCCESS with nothing sent, so a re-run of this
  gate is safe. (The assay is its own ledger.)

What a FAILURE means operationally: the run quarantines and NVD waits. A refusal of the results
says "nothing sent to LabKey"; fix the cause and ``clear-error``. One case needs a hand step: a
read-back mismatch means the run IS in LabKey with the wrong row count, so delete that LabKey run
before clearing, or the retry will find it and succeed.

Ported from ``~/lims-helpers/import_remv_run.py`` (2026-12-10, user: move it into sluice). Layer 1
is that script's checks and transforms, unchanged but for the exception's home. Deviations: no
command-line ``main``. The gate and ``sluice import-remv-run`` (for runs the gate never sees) both
call ``prepare_import`` then ``send_import``. Lab-specific names come from config
(``remv_assay.py``).
"""

import csv
import math
import re
from pathlib import Path
from typing import Any, NamedTuple

import structlog
import yaml

from sluice.core.gate import Gate, GateOutcome, GateResult, no_op_invalidate
from sluice.gates.profiling import results_dir_for
from sluice.gates.remv_assay import (
    ImportRefused,
    RemvAssay,
    count_imported_rows,
    find_or_create_batch,
    find_remv_assay_id,
    import_run,
    make_labkey_api_factory,
    run_already_imported,
)

__all__ = [
    "PROFILING_IMPORT",
    "RESULT_COLUMN_TYPES",
    "ImportOutcome",
    "ImportRefused",
    "PreparedImport",
    "assay_from_config",
    "build_run_fields",
    "check_sequencing_run",
    "find_detection_files",
    "format_start_time",
    "prepare_import",
    "read_mapping_statuses",
    "read_run_metadata",
    "run_profiling_import_gate",
    "send_import",
    "stack_detection_tables",
]

log = structlog.get_logger("sluice.gates.profiling_import")

MAPPING_STEP = "genome_mapping_based_calling"
# Mapping statuses that mean "this sample was called and has nothing to report", so it has no
# detection file and contributes no rows. Any status other than these and "ok" refuses the run.
STATUSES_WITHOUT_DETECTIONS = {"no_detections", "skipped_no_reads"}

# EsViritu's detected_virus.info.tsv columns, in file order, with the type each value must parse
# as. Names and types match the REMV assay design's result fields, which were set from profiling
# all 191 real files on staging.
RESULT_COLUMN_TYPES = {
    "sample_ID": "text",
    "Name": "text",
    "description": "text",
    "Length": "integer",
    "Segment": "text",
    "Accession": "text",
    "Assembly": "text",
    "Asm_length": "integer",
    "kingdom": "text",
    "phylum": "text",
    "tclass": "text",
    "order": "text",
    "family": "text",
    "genus": "text",
    "species": "text",
    "subspecies": "text",
    "adj_taxonomy": "boolean",
    "RPKMF": "decimal",
    "read_count": "integer",
    "covered_bases": "integer",
    "mean_coverage": "decimal",
    "avg_read_identity": "decimal",
    "consensus_ref_identity": "decimal",
    "Pi": "decimal",
    "filtered_reads_in_sample": "integer",
}
REQUIRED_RESULT_COLUMNS = ("sample_ID", "Accession")

# Strict number shapes. Python's int()/float() also accept "1_000", "nan" and "inf", which are
# not numbers EsViritu writes and would either corrupt a value or break the JSON sent to LabKey.
INTEGER_PATTERN = re.compile(r"-?\d+")
DECIMAL_PATTERN = re.compile(r"-?(\d+(\.\d*)?|\.\d+)([eE][-+]?\d+)?")
# An instrument run folder: date_instrument_counter_flowcell, e.g. 20260101_LH01234_0123_A22ABCDEF3
# (NovaSeq X) or 240101_M01234_0123_000000000-ABCDE (MiSeq). It names the run's LabKey batch, so a
# typo would quietly start a new batch: anything else is refused.
SEQUENCING_RUN_PATTERN = re.compile(r"\d{6,8}_[A-Za-z0-9]+_\d+_[A-Za-z0-9-]+")
START_TIME_PATTERN = re.compile(
    r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?([+-]\d\d:\d\d|Z)"
)


# ---- Layer 1: plain functions. Reading the REMV run; no network. ---------------------


def read_run_metadata(results_directory: Path) -> tuple[dict, str]:
    """Return the run's run_metadata.yaml, parsed, and its exact text.

    Parsed with YAML's BaseLoader, which keeps every value as text: a plain load would turn a VPD
    release such as 3.10 into the number 3.1. The text itself is stored verbatim on the run.
    """
    metadata_files = sorted(
        (results_directory / "05_run_summary").glob("*.run_metadata.yaml")
    )
    if len(metadata_files) != 1:
        raise ImportRefused(
            f"expected exactly one 05_run_summary/*.run_metadata.yaml in {results_directory}, "
            f"found {len(metadata_files)}"
        )
    run_metadata_text = metadata_files[0].read_text()
    run_metadata = yaml.load(run_metadata_text, Loader=yaml.BaseLoader)
    if not isinstance(run_metadata, dict):
        raise ImportRefused(f"{metadata_files[0]} is not a YAML mapping")
    return run_metadata, run_metadata_text


def metadata_value(run_metadata: dict, dotted_key: str) -> str | None:
    """Look up 'references.vpd_version'-style keys; None when absent, empty or null."""
    value: object = run_metadata
    for key in dotted_key.split("."):
        if not isinstance(value, dict) or key not in value:
            return None
        value = value[key]
    if not isinstance(value, str) or value.strip() in {"", "null", "~", "Null", "NULL"}:
        return None
    return value


def format_start_time(start_time_text: str) -> str:
    """REMV's start_time, cut to milliseconds (what LabKey parses), keeping its UTC offset.

    REMV writes '2026-11-11T17:01:13.288581932-06:00'. LabKey honours an explicit offset
    (DateUtil.java:399); without one it would assume the server's zone. "Newest run" is decided on
    this value, so a start_time without an offset is refused rather than guessed.
    """
    match = START_TIME_PATTERN.fullmatch(start_time_text.strip())
    if not match:
        raise ImportRefused(
            f"start_time {start_time_text!r} is not an ISO time with a UTC offset"
        )
    whole_seconds, fraction, utc_offset = match.groups()
    milliseconds = (fraction or "").ljust(3, "0")[:3]
    return f"{whole_seconds}.{milliseconds}{utc_offset}"


def build_run_fields(
    run_metadata: dict, run_metadata_text: str, experiment: int
) -> dict:
    """The REMV assay's run fields for this run, in the design's column order.

    The sequencing run is not a run field: it names the run's batch (find_or_create_batch).

    Refuses if a required value is missing. Only the settings people filter and compare runs on
    get a column of their own; everything else stays in `run_metadata` (the whole YAML, verbatim).
    """
    required_values = {
        "run_id": metadata_value(run_metadata, "run_id"),
        "start_time": metadata_value(run_metadata, "start_time"),
        "vpd_version": metadata_value(run_metadata, "references.vpd_version"),
    }
    missing_keys = [key for key, value in required_values.items() if value is None]
    if missing_keys:
        raise ImportRefused(
            f"run_metadata.yaml has no value for: {', '.join(missing_keys)}"
        )

    return {
        "run_id": required_values["run_id"],
        "experiment": experiment,
        "vpd_version": required_values["vpd_version"],
        **build_reference_filter_fields(run_metadata),
        "start_time": format_start_time(required_values["start_time"]),
        "remv_version": metadata_value(run_metadata, "pipeline_version"),
        "esviritu_version": metadata_value(
            run_metadata, f"steps.{MAPPING_STEP}.version"
        ),
        "run_metadata": run_metadata_text,
    }


def build_reference_filter_fields(run_metadata: dict) -> dict:
    """How REMV filtered the reads before calling them: mode, index and thresholds.

    These settings change what EsViritu sees, and they differ between runs (one depleted with
    abs threshold 2, others with 1, another extracted against a VPD index), so each is a
    column. Names are REMV's own params (params.reference_filter_*). The index is recorded by file
    name; its full path stays in run_metadata.

    With --skip_reference_filter REMV still writes these params, unused. Such a run is recorded as
    mode 'skipped' with no settings, never as a filter that did not run.
    """
    if metadata_value(run_metadata, "params.skip_reference_filter") == "true":
        return {
            "reference_filter_mode": "skipped",
            "reference_filter_index": None,
            "reference_filter_abs_threshold": None,
            "reference_filter_rel_threshold": None,
            "reference_filter_complexity_threshold": None,
        }

    setting_texts = {
        setting: metadata_value(run_metadata, f"params.{setting}")
        for setting in (
            "reference_filter_mode",
            "reference_filter_index",
            "reference_filter_abs_threshold",
            "reference_filter_rel_threshold",
            "reference_filter_complexity_threshold",  # null when the setting is off
        )
    }
    missing_settings = [
        setting
        for setting, setting_text in setting_texts.items()
        if setting_text is None and setting != "reference_filter_complexity_threshold"
    ]
    if missing_settings:
        raise ImportRefused(
            f"run_metadata.yaml has no value for: {', '.join(missing_settings)}"
        )

    def as_number(setting: str, column_type: str):
        setting_text = setting_texts[setting]
        if setting_text is None:
            return None
        try:
            return convert_value(setting_text, column_type)
        except ValueError as error:
            raise ImportRefused(
                f"run_metadata.yaml params.{setting}: {error}"
            ) from error

    return {
        # deplete (host + rRNA removed) or extract (only reads matching the index kept).
        "reference_filter_mode": setting_texts["reference_filter_mode"],
        "reference_filter_index": Path(setting_texts["reference_filter_index"]).name,
        "reference_filter_abs_threshold": as_number(
            "reference_filter_abs_threshold", "integer"
        ),
        "reference_filter_rel_threshold": as_number(
            "reference_filter_rel_threshold", "decimal"
        ),
        "reference_filter_complexity_threshold": as_number(
            "reference_filter_complexity_threshold", "decimal"
        ),
    }


def check_sequencing_run(sequencing_run: str) -> str:
    """The sequencing run folder name, unchanged, if it looks like one; refuses otherwise."""
    if not SEQUENCING_RUN_PATTERN.fullmatch(sequencing_run):
        raise ImportRefused(
            f"sequencing run {sequencing_run!r} is not a sequencing run folder name "
            "(date_instrument_counter_flowcell, e.g. 20260101_LH01234_0123_A22ABCDEF3)"
        )
    return sequencing_run


def read_mapping_statuses(results_directory: Path, run_id: str) -> dict[str, str]:
    """Each sample's REMV status for the mapping-based calling step. Refuses on any problem.

    Problems (all reported together):
    - a status file from another run (a mixed-up results folder)
    - a mapping status other than ok / no_detections / skipped_no_reads (e.g. failed): importing
      would drop that sample silently, and "newest run" would then hide its earlier results
    - a sample with a preprocessing status but no mapping status (the run stopped partway)
    """
    status_files = sorted(
        (results_directory / "05_run_summary" / "sample_status").glob("*.tsv")
    )
    if not status_files:
        raise ImportRefused(
            f"no sample status files under {results_directory}/05_run_summary/sample_status"
        )

    status_by_sample_and_step: dict[tuple[str, str], str] = {}
    problems: list[str] = []
    for status_file in status_files:
        with status_file.open(newline="") as status_handle:
            for status_row in csv.DictReader(status_handle, delimiter="\t"):
                if status_row["run_id"] != run_id:
                    problems.append(
                        f"{status_file.name} belongs to run {status_row['run_id']}, not {run_id}"
                    )
                status_by_sample_and_step[
                    (status_row["sample_id"], status_row["step"])
                ] = status_row["status"]

    all_samples = sorted({sample_id for sample_id, _ in status_by_sample_and_step})
    mapping_status_by_sample: dict[str, str] = {}
    for sample_id in all_samples:
        mapping_status = status_by_sample_and_step.get((sample_id, MAPPING_STEP))
        if mapping_status is None:
            problems.append(
                f"sample {sample_id} has no {MAPPING_STEP} status (run stopped partway?)"
            )
        elif (
            mapping_status != "ok" and mapping_status not in STATUSES_WITHOUT_DETECTIONS
        ):
            problems.append(
                f"sample {sample_id}: {MAPPING_STEP} status is {mapping_status}"
            )
        else:
            mapping_status_by_sample[sample_id] = mapping_status

    if problems:
        raise ImportRefused("sample status problems:\n  " + "\n  ".join(problems))
    return mapping_status_by_sample


def find_detection_files(
    results_directory: Path, mapping_status_by_sample: dict[str, str]
) -> list[Path]:
    """Every sample's detected_virus.info.tsv. Refuses if one is missing or unexpected.

    An 'ok' sample must have its file; a no_detections / skipped_no_reads sample has none.
    """
    esviritu_results_directory = (
        results_directory / "03_genome_mapping_based_calling" / "esviritu_results"
    )
    detection_files = sorted(
        esviritu_results_directory.glob("*/*.detected_virus.info.tsv")
    )
    if not detection_files:
        raise ImportRefused(
            f"no detection files under {esviritu_results_directory} (wrong path or broken run?)"
        )

    samples_with_files = {
        detection_file.parent.name for detection_file in detection_files
    }
    problems = [
        f"sample {sample_id} is ok but has no detected_virus.info.tsv"
        for sample_id, mapping_status in sorted(mapping_status_by_sample.items())
        if mapping_status == "ok" and sample_id not in samples_with_files
    ]
    problems += [
        f"detection file for sample {sample_id} but the sample has no mapping status"
        for sample_id in sorted(samples_with_files - set(mapping_status_by_sample))
    ]
    if problems:
        raise ImportRefused("detection file problems:\n  " + "\n  ".join(problems))
    return detection_files


def convert_value(value_text: str, column_type: str) -> object:
    """One TSV value as the type LabKey stores. Empty is null. Raises ValueError if it does not fit."""
    if value_text == "":
        return None
    if column_type == "text":
        return value_text
    if column_type == "integer":
        if not INTEGER_PATTERN.fullmatch(value_text):
            raise ValueError(f"{value_text!r} is not an integer")
        return int(value_text)
    if column_type == "decimal":
        if not DECIMAL_PATTERN.fullmatch(value_text) or not math.isfinite(
            float(value_text)
        ):
            raise ValueError(f"{value_text!r} is not a decimal number")
        return float(value_text)
    if column_type == "boolean":
        if value_text.lower() not in {"true", "false"}:
            raise ValueError(f"{value_text!r} is not true/false")
        return value_text.lower() == "true"
    raise ValueError(f"unknown column type {column_type!r}")


def stack_detection_tables(detection_files: list[Path]) -> list[dict]:
    """All detection rows of the run, typed, in one list. Refuses at the first bad file or value.

    Every file must carry exactly EsViritu's 25 columns, in order; every row must name the sample
    whose folder it sits in and carry sample_ID and Accession.
    """
    expected_header = list(RESULT_COLUMN_TYPES)
    result_rows: list[dict] = []
    for detection_file in detection_files:
        sample_id = detection_file.parent.name
        with detection_file.open(newline="") as detection_handle:
            # QUOTE_NONE: a description containing a quote character is text, not CSV quoting.
            reader = csv.reader(
                detection_handle, delimiter="\t", quoting=csv.QUOTE_NONE
            )
            header = next(reader, None)
            if header != expected_header:
                raise ImportRefused(
                    f"{detection_file}: header differs from EsViritu's 25 columns: {header}"
                )
            for line_number, values in enumerate(reader, start=2):
                where = f"{detection_file}:{line_number}"
                if len(values) != len(expected_header):
                    raise ImportRefused(
                        f"{where}: {len(values)} values, expected {len(expected_header)}"
                    )
                typed_row: dict[str, object] = {}
                for column_name, value_text in zip(
                    expected_header, values, strict=True
                ):
                    try:
                        typed_row[column_name] = convert_value(
                            value_text, RESULT_COLUMN_TYPES[column_name]
                        )
                    except ValueError as error:
                        raise ImportRefused(
                            f"{where}: column {column_name}: {error}"
                        ) from error
                missing_columns = [
                    column
                    for column in REQUIRED_RESULT_COLUMNS
                    if typed_row[column] is None
                ]
                if missing_columns:
                    raise ImportRefused(f"{where}: empty {', '.join(missing_columns)}")
                if typed_row["sample_ID"] != sample_id:
                    raise ImportRefused(
                        f"{where}: sample_ID {typed_row['sample_ID']} in sample {sample_id}'s file"
                    )
                result_rows.append(typed_row)
    return result_rows


# ---- The two halves the gate and the CLI command share. --------------------------------


class PreparedImport(NamedTuple):
    """A REMV run that passed every check, ready to send. Built without touching LabKey."""

    run_id: str
    batch_name: str
    run_fields: dict
    result_rows: list[dict]
    mapping_status_by_sample: dict[str, str]


class ImportOutcome(NamedTuple):
    """What LabKey holds for the run after ``send_import``."""

    already_imported: bool
    run_row_id: int | None  # None when the run was already there
    imported_row_count: int | None  # None when the run was already there


def prepare_import(
    results_directory: Path, experiment: int, sequencing_run: str
) -> PreparedImport:
    """Run every check on one REMV results folder. Refuses at the first problem; no network."""
    results_directory = Path(results_directory)
    if not results_directory.is_dir():
        raise ImportRefused(f"no REMV results folder at {results_directory}")
    batch_name = check_sequencing_run(sequencing_run)
    run_metadata, run_metadata_text = read_run_metadata(results_directory)
    run_fields = build_run_fields(run_metadata, run_metadata_text, experiment)
    mapping_status_by_sample = read_mapping_statuses(
        results_directory, run_fields["run_id"]
    )
    detection_files = find_detection_files(results_directory, mapping_status_by_sample)
    return PreparedImport(
        run_id=run_fields["run_id"],
        batch_name=batch_name,
        run_fields=run_fields,
        result_rows=stack_detection_tables(detection_files),
        mapping_status_by_sample=mapping_status_by_sample,
    )


def send_import(
    prepared: PreparedImport, labkey_api, assay: RemvAssay
) -> ImportOutcome:
    """Ledger check, the plate's batch, the one import call, then read the row count back.

    A run already in the assay is returned as ``already_imported`` with nothing sent, and no
    empty batch is made for it.
    """
    assay_id = find_remv_assay_id(labkey_api, assay)
    if run_already_imported(labkey_api, assay, prepared.run_id):
        return ImportOutcome(
            already_imported=True, run_row_id=None, imported_row_count=None
        )
    batch_id = find_or_create_batch(labkey_api, assay, assay_id, prepared.batch_name)
    run_row_id = import_run(
        labkey_api, assay_id, batch_id, prepared.run_fields, prepared.result_rows
    )

    # The import is one transaction, so a mismatch means something unexpected happened.
    imported_row_count = count_imported_rows(labkey_api, assay, run_row_id)
    if imported_row_count != len(prepared.result_rows):
        raise ImportRefused(
            f"run {prepared.run_id} imported as RowId {run_row_id} but LabKey holds "
            f"{imported_row_count} result rows, not {len(prepared.result_rows)}. "
            "Delete that run in LabKey before re-running."
        )
    return ImportOutcome(
        already_imported=False,
        run_row_id=run_row_id,
        imported_row_count=imported_row_count,
    )


def assay_from_config(config) -> RemvAssay:
    """The REMV assay's folder and name, from config."""
    return RemvAssay(
        project=config["labkey_remv_project"], assay_name=config["labkey_remv_assay"]
    )


# ---- Layer 2: the orchestrator. Reads the context, returns a result. ------------------


def run_profiling_import_gate(context: Any, make_labkey_api) -> GateResult:
    """Import this run's REMV results into the REMV assay, all or nothing.

    ``make_labkey_api`` is a zero-argument callable returning an ``APIWrapper``-shaped object; it
    is called only after every check of the results has passed, so a refused run never touches
    LabKey or reads the key.

    Reads ``context.run_row["name"]`` (the sequencing-run folder, which names the batch) and
    ``["experiment_id"]``, and ``context.config``. Returns; never writes run state.
    """
    run_name = context.run_row["name"]
    experiment_id = context.run_row["experiment_id"]
    config = context.config  # bound by name so the schema guard sees the reads
    if experiment_id is None:
        return GateResult(
            GateOutcome.FAILURE,
            reason=f"profiling_import: run {run_name!r} has no experiment_id",
        )

    results_directory = results_dir_for(config, experiment_id)
    assay = assay_from_config(config)

    try:
        prepared = prepare_import(results_directory, experiment_id, run_name)
    except ImportRefused as refusal:
        return GateResult(
            GateOutcome.FAILURE,
            reason=(
                f"profiling_import: run {run_name!r}: REMV results refused, "
                f"nothing sent to LabKey: {refusal}"
            ),
        )

    try:
        outcome = send_import(prepared, make_labkey_api(), assay)
    except ImportRefused as refusal:
        return GateResult(
            GateOutcome.FAILURE,
            reason=f"profiling_import: run {run_name!r}: LabKey import refused: {refusal}",
        )

    log.info(
        "profiling_import.done",
        **{
            "run.name": run_name,
            "remv.run_id": prepared.run_id,
            "import.already_imported": outcome.already_imported,
            "import.result_rows": len(prepared.result_rows),
        },
    )
    return GateResult(
        GateOutcome.SUCCESS,
        metadata={
            "remv_run_id": prepared.run_id,
            "already_imported": outcome.already_imported,
            "labkey_run_row_id": outcome.run_row_id,
            "result_rows": len(prepared.result_rows),
            "samples": len(prepared.mapping_status_by_sample),
        },
    )


def _run_profiling_import(context: Any) -> GateResult:
    """Production wiring: defer api construction behind the zero-arg seam."""
    return run_profiling_import_gate(context, make_labkey_api_factory(context.config))


# ---- Layer 3: the task object. ----------------------------------------------------------

PROFILING_IMPORT = Gate(
    id="profiling_import",
    name="REMV results to LabKey",
    satisfied_column="profiling_imported",  # migration 014
    order=6,  # TRUE execution order: right after profiling (5), before nvd (7), in v3.4
    needs=("profiling",),  # reads the results folder profiling wrote
    # Non-empty on purpose: `sluice set-gate` then refuses to mark this done by hand without
    # --force, because that would skip the import silently.
    produces=("LabKey REMV assay run",),
    run=_run_profiling_import,
    # Never deletes a LabKey run (ADR-0005): a reset re-runs the gate, and a run already in the
    # assay is found by run_id and left alone.
    invalidate=no_op_invalidate,
    terminate=None,  # seconds-long; each LabKey request has the client's 300 s timeout
    persists={},  # the run lives in LabKey; its RowId goes to the event log
)
"""The ``profiling_import`` gate: REMV results into the LabKey REMV assay, order 6."""

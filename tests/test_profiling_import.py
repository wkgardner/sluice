"""Tests for the ``profiling_import`` gate and its LabKey adapter.

Ported from ``~/lims-helpers/test_import_remv_run.py`` (the standalone importer this gate
replaces): every "refuse" rule, the run fields, and the LabKey calls against small fakes that
record what they were sent. The importer's ``main()`` tests became gate tests: the gate is now
what runs the checks, then the import.

Nothing here touches LabKey or reads an API key.
"""

import types
from pathlib import Path

import pytest

from sluice.core.gate import GateOutcome, no_op_invalidate
from sluice.gates import remv_assay
from sluice.gates.profiling_import import (
    PROFILING_IMPORT,
    RESULT_COLUMN_TYPES,
    ImportRefused,
    build_run_fields,
    check_sequencing_run,
    find_detection_files,
    format_start_time,
    prepare_import,
    read_mapping_statuses,
    read_run_metadata,
    run_profiling_import_gate,
    send_import,
    stack_detection_tables,
)
from sluice.gates.remv_assay import RemvAssay

RUN_ID = "rww_20260101_4471"
EXPERIMENT_ID = 4471
SEQUENCING_RUN = "20260101_LH01234_0123_A22ABCDEF3"  # the plate: the run's LabKey batch
LABKEY_RUN_NAME = "remv_20260101_4471"  # the run's name in LabKey: remv_<date>_<experiment>
ASSAY = RemvAssay(project="lab/wastewater", assay_name="REMV")

RUN_METADATA_TEMPLATE = """\
run_id: {run_id}
pipeline_version: 1.0.0dev
start_time: '{start_time}'
references:
  vpd_version: {vpd_version}
  vpd_mask_version: vector_only
steps:
  genome_mapping_based_calling:
    tool: esviritu
    version: 1.3.5
params:
  skip_reference_filter: {skip_reference_filter}
  reference_filter_mode: {reference_filter_mode}
  reference_filter_index: {reference_filter_index}
  reference_filter_abs_threshold: {reference_filter_abs_threshold}
  reference_filter_rel_threshold: {reference_filter_rel_threshold}
  reference_filter_complexity_threshold: {reference_filter_complexity_threshold}
"""

# Values as REMV wrote them for a depletion run.
DEFAULT_RUN_METADATA_VALUES = {
    "run_id": RUN_ID,
    "start_time": "2026-11-11T17:01:13.288581932-06:00",
    "vpd_version": "3.2.4",
    "skip_reference_filter": "false",
    "reference_filter_mode": "deplete",
    "reference_filter_index": "/staging/refs/deacon-indexes/panhuman-1_silva144_ssu_silva138.2_lsu_rfam15.1_rrna.k31w15.idx",
    "reference_filter_abs_threshold": "2",
    "reference_filter_rel_threshold": "0.01",
    "reference_filter_complexity_threshold": "null",
}


def detection_row(sample_id: str, accession: str, **overrides: str) -> dict[str, str]:
    """One realistic EsViritu detection row (values from a real extraction run), as text."""
    row = {
        "sample_ID": sample_id,
        "Name": "Human mastadenovirus F",
        "description": "Human mastadenovirus F isolate Hannover_2022_10",
        "Length": "34237",
        "Segment": "",
        "Accession": accession,
        "Assembly": f"acc:{accession}",
        "Asm_length": "34237",
        "kingdom": "k__Viruses",
        "phylum": "p__Preplasmiviricota",
        "tclass": "c__Tectiliviricetes",
        "order": "o__Rowavirales",
        "family": "f__Adenoviridae",
        "genus": "g__Mastadenovirus",
        "species": "s__Human mastadenovirus F",
        "subspecies": "t__Human mastadenovirus F",
        "adj_taxonomy": "false",
        "RPKMF": "0.082189834018716",
        "read_count": "9",
        "covered_bases": "681",
        "mean_coverage": "0.03513742442386891",
        "avg_read_identity": "0.987310063706624",
        "consensus_ref_identity": "0.9953560371517027",
        "Pi": "0.001",
        "filtered_reads_in_sample": "3198370",
    }
    row.update(overrides)
    return row


def write_run_metadata(results_directory: Path, **overrides: str) -> None:
    values = {**DEFAULT_RUN_METADATA_VALUES, **overrides}
    run_summary_directory = results_directory / "05_run_summary"
    run_summary_directory.mkdir(parents=True, exist_ok=True)
    (run_summary_directory / f"{RUN_ID}.run_metadata.yaml").write_text(
        RUN_METADATA_TEMPLATE.format(**values)
    )


def write_sample_status(
    results_directory: Path, sample_id: str, step: str, status: str
) -> None:
    status_directory = results_directory / "05_run_summary" / "sample_status"
    status_directory.mkdir(parents=True, exist_ok=True)
    (status_directory / f"{RUN_ID}_{sample_id}_{step}.sample_status.tsv").write_text(
        f"run_id\tsample_id\tstep\tstatus\n{RUN_ID}\t{sample_id}\t{step}\t{status}\n"
    )


def write_detection_file(
    results_directory: Path,
    sample_id: str,
    rows: list[dict[str, str]],
    header: list[str] | None = None,
) -> Path:
    sample_directory = (
        results_directory
        / "03_genome_mapping_based_calling"
        / "esviritu_results"
        / sample_id
    )
    sample_directory.mkdir(parents=True, exist_ok=True)
    columns = header or list(RESULT_COLUMN_TYPES)
    lines = ["\t".join(columns)] + [
        "\t".join(row[column] for column in columns) for row in rows
    ]
    detection_file = sample_directory / f"{sample_id}.detected_virus.info.tsv"
    detection_file.write_text("\n".join(lines) + "\n")
    return detection_file


def write_fake_results(results_directory: Path) -> Path:
    """Two samples: S1 'ok' with 2 detections, S2 'no_detections' with no file."""
    write_run_metadata(results_directory)
    for sample_id, mapping_status in [("S1", "ok"), ("S2", "no_detections")]:
        write_sample_status(results_directory, sample_id, "preprocessing", "ok")
        write_sample_status(
            results_directory, sample_id, "genome_mapping_based_calling", mapping_status
        )
    write_detection_file(
        results_directory,
        "S1",
        [
            detection_row("S1", "ON815883.1"),
            # Empty consensus_ref_identity (68 real rows have this) and Segment "NA" (kept as text).
            detection_row(
                "S1",
                "MN908947.3",
                consensus_ref_identity="",
                Segment="NA",
                adj_taxonomy="true",
            ),
        ],
    )
    return results_directory


# ---- layer 1: run metadata -> run fields --------------------------------------------


def test_run_fields_come_from_run_metadata_and_the_caller(tmp_path):
    results_directory = write_fake_results(tmp_path / "results")
    run_metadata, run_metadata_text = read_run_metadata(results_directory)

    run_fields = build_run_fields(run_metadata, run_metadata_text, experiment=4471)

    assert (
        run_fields
        == {
            "run_id": RUN_ID,
            "experiment": 4471,
            "vpd_version": "3.2.4",
            "reference_filter_mode": "deplete",
            # The index's file name: the full path stays in run_metadata.
            "reference_filter_index": "panhuman-1_silva144_ssu_silva138.2_lsu_rfam15.1_rrna.k31w15.idx",
            "reference_filter_abs_threshold": 2,
            "reference_filter_rel_threshold": 0.01,
            "reference_filter_complexity_threshold": None,  # REMV's null: the setting was off
            "start_time": "2026-11-11T17:01:13.288-06:00",
            "remv_version": "1.0.0dev",  # run_metadata.yaml: pipeline_version
            "esviritu_version": "1.3.5",
            "run_metadata": run_metadata_text,
        }
    )


def test_extraction_run_settings_become_numbers(tmp_path):
    """Values as REMV wrote them for an extraction run."""
    results_directory = write_fake_results(tmp_path / "results")
    write_run_metadata(
        results_directory,
        reference_filter_mode="extract",
        reference_filter_index="/staging/refs/deacon-indexes/vpd_3.2.4_dustmasked.k31w15.idx",
        reference_filter_abs_threshold="1",
        reference_filter_rel_threshold="0.0",
        reference_filter_complexity_threshold="0.1",
    )

    run_fields = build_run_fields(*read_run_metadata(results_directory), 4472)

    assert run_fields["reference_filter_mode"] == "extract"
    assert run_fields["reference_filter_index"] == "vpd_3.2.4_dustmasked.k31w15.idx"
    assert run_fields["reference_filter_abs_threshold"] == 1
    assert run_fields["reference_filter_rel_threshold"] == 0.0
    assert run_fields["reference_filter_complexity_threshold"] == 0.1


def test_a_run_that_skipped_the_reference_filter_says_so(tmp_path):
    """With --skip_reference_filter REMV still writes the (unused) filter params; never report them as applied."""
    results_directory = write_fake_results(tmp_path / "results")
    write_run_metadata(results_directory, skip_reference_filter="true")

    run_fields = build_run_fields(*read_run_metadata(results_directory), 4471)

    assert run_fields["reference_filter_mode"] == "skipped"
    assert run_fields["reference_filter_index"] is None
    assert run_fields["reference_filter_abs_threshold"] is None
    assert run_fields["reference_filter_rel_threshold"] is None
    assert run_fields["reference_filter_complexity_threshold"] is None


@pytest.mark.parametrize(
    ("setting", "bad_value"),
    [
        ("reference_filter_abs_threshold", "two"),
        ("reference_filter_abs_threshold", "1.5"),
        ("reference_filter_rel_threshold", "nan"),
    ],
)
def test_a_reference_filter_setting_that_is_not_a_number_is_refused(
    tmp_path, setting, bad_value
):
    results_directory = write_fake_results(tmp_path / "results")
    write_run_metadata(results_directory, **{setting: bad_value})

    with pytest.raises(ImportRefused, match=setting):
        build_run_fields(*read_run_metadata(results_directory), 4471)


def test_vpd_version_stays_text(tmp_path):
    """A plain YAML load turns 3.10 into the float 3.1; the VPD release must stay '3.10'."""
    results_directory = write_fake_results(tmp_path / "results")
    write_run_metadata(results_directory, vpd_version="3.10")

    run_metadata, _ = read_run_metadata(results_directory)

    assert build_run_fields(run_metadata, "", 1)["vpd_version"] == "3.10"


@pytest.mark.parametrize(
    "required_key",
    [
        "run_id",
        "start_time",
        "vpd_version",
        "reference_filter_mode",
        "reference_filter_index",
        "reference_filter_abs_threshold",
        "reference_filter_rel_threshold",
    ],
)
def test_run_metadata_without_a_required_value_is_refused(tmp_path, required_key):
    results_directory = write_fake_results(tmp_path / "results")
    write_run_metadata(results_directory, **{required_key: "null"})

    run_metadata, run_metadata_text = read_run_metadata(results_directory)
    with pytest.raises(ImportRefused, match=required_key):
        build_run_fields(run_metadata, run_metadata_text, 4471)


def test_missing_run_metadata_is_refused(tmp_path):
    with pytest.raises(ImportRefused, match="run_metadata.yaml"):
        read_run_metadata(tmp_path)


@pytest.mark.parametrize(
    ("remv_start_time", "labkey_start_time"),
    [
        (
            "2026-11-11T17:01:13.288581932-06:00",
            "2026-11-11T17:01:13.288-06:00",
        ),  # REMV's nanoseconds
        ("2026-11-11T17:01:13-06:00", "2026-11-11T17:01:13.000-06:00"),
        ("2026-11-11T23:01:13.5Z", "2026-11-11T23:01:13.500Z"),
    ],
)
def test_start_time_is_cut_to_milliseconds_and_keeps_its_offset(
    remv_start_time, labkey_start_time
):
    assert format_start_time(remv_start_time) == labkey_start_time


def test_start_time_without_an_offset_is_refused():
    """Without an offset LabKey would assume the server's zone; 'newest' depends on this value."""
    with pytest.raises(ImportRefused, match="start_time"):
        format_start_time("2026-11-11T17:01:13")


# ---- layer 1: sample statuses --------------------------------------------------------


def test_mapping_statuses_are_read_per_sample(tmp_path):
    results_directory = write_fake_results(tmp_path / "results")

    assert read_mapping_statuses(results_directory, RUN_ID) == {
        "S1": "ok",
        "S2": "no_detections",
    }


@pytest.mark.parametrize("bad_status", ["failed", "skipped"])
def test_a_sample_whose_mapping_step_did_not_run_is_refused(tmp_path, bad_status):
    results_directory = write_fake_results(tmp_path / "results")
    write_sample_status(
        results_directory, "S2", "genome_mapping_based_calling", bad_status
    )

    with pytest.raises(ImportRefused, match=f"S2.*{bad_status}"):
        read_mapping_statuses(results_directory, RUN_ID)


def test_a_sample_with_preprocessing_but_no_mapping_status_is_refused(tmp_path):
    results_directory = write_fake_results(tmp_path / "results")
    write_sample_status(results_directory, "S3", "preprocessing", "ok")

    with pytest.raises(ImportRefused, match="S3"):
        read_mapping_statuses(results_directory, RUN_ID)


def test_status_files_from_another_run_are_refused(tmp_path):
    results_directory = write_fake_results(tmp_path / "results")

    with pytest.raises(ImportRefused, match="rww_other"):
        read_mapping_statuses(results_directory, "rww_other")


# ---- layer 1: detection files --------------------------------------------------------


def test_samples_without_detections_contribute_no_file(tmp_path):
    results_directory = write_fake_results(tmp_path / "results")
    mapping_status_by_sample = {
        "S1": "ok",
        "S2": "no_detections",
        "S3": "skipped_no_reads",
    }

    detection_files = find_detection_files(results_directory, mapping_status_by_sample)

    assert [detection_file.parent.name for detection_file in detection_files] == ["S1"]


def test_an_ok_sample_without_its_detection_file_is_refused(tmp_path):
    results_directory = write_fake_results(tmp_path / "results")

    with pytest.raises(ImportRefused, match="S2"):
        find_detection_files(results_directory, {"S1": "ok", "S2": "ok"})


def test_a_detection_file_for_an_unknown_sample_is_refused(tmp_path):
    results_directory = write_fake_results(tmp_path / "results")

    with pytest.raises(ImportRefused, match="S1"):
        find_detection_files(results_directory, {"S2": "no_detections"})


def test_a_run_with_no_detection_files_at_all_is_refused(tmp_path):
    results_directory = tmp_path / "results"
    results_directory.mkdir()

    with pytest.raises(ImportRefused, match="no detection files"):
        find_detection_files(results_directory, {"S1": "no_detections"})


# ---- layer 1: stacking and typing the rows -------------------------------------------


def test_rows_are_stacked_with_their_field_types(tmp_path):
    results_directory = write_fake_results(tmp_path / "results")
    detection_files = find_detection_files(
        results_directory, {"S1": "ok", "S2": "no_detections"}
    )

    result_rows = stack_detection_tables(detection_files)

    assert len(result_rows) == 2
    first_row, second_row = result_rows
    assert first_row["Length"] == 34237
    assert first_row["RPKMF"] == pytest.approx(0.082189834018716)
    assert first_row["adj_taxonomy"] is False
    assert first_row["Segment"] is None  # empty text is sent as null
    assert (
        second_row["consensus_ref_identity"] is None
    )  # empty decimal is null, never 0
    assert second_row["Segment"] == "NA"
    assert second_row["adj_taxonomy"] is True


def test_a_header_that_differs_from_esviritus_is_refused(tmp_path):
    results_directory = write_fake_results(tmp_path / "results")
    detection_file = write_detection_file(
        results_directory, "S1", [detection_row("S1", "X1")]
    )
    # The first column renamed sample_ID -> sample_id: a renamed column must never load quietly.
    detection_file.write_text(
        detection_file.read_text().replace("sample_ID", "sample_id", 1)
    )

    with pytest.raises(ImportRefused, match="header"):
        stack_detection_tables([detection_file])


@pytest.mark.parametrize(
    ("column", "bad_value"),
    [
        ("read_count", "12.5"),
        ("read_count", "1_000"),
        ("Pi", "nan"),
        ("Pi", "abc"),
        ("adj_taxonomy", "maybe"),
    ],
)
def test_a_value_that_does_not_fit_its_type_is_refused(tmp_path, column, bad_value):
    results_directory = write_fake_results(tmp_path / "results")
    detection_file = write_detection_file(
        results_directory, "S1", [detection_row("S1", "X1", **{column: bad_value})]
    )

    with pytest.raises(ImportRefused, match=column):
        stack_detection_tables([detection_file])


def test_a_row_without_its_accession_is_refused(tmp_path):
    results_directory = write_fake_results(tmp_path / "results")
    detection_file = write_detection_file(
        results_directory, "S1", [detection_row("S1", "")]
    )

    with pytest.raises(ImportRefused, match="Accession"):
        stack_detection_tables([detection_file])


def test_a_row_naming_another_sample_is_refused(tmp_path):
    results_directory = write_fake_results(tmp_path / "results")
    detection_file = write_detection_file(
        results_directory, "S1", [detection_row("S9", "X1")]
    )

    with pytest.raises(ImportRefused, match="S9"):
        stack_detection_tables([detection_file])


@pytest.mark.parametrize(
    "sequencing_run",
    ["20260101_LH01234_0123_A22ABCDEF3", "240101_M01234_0123_000000000-ABCDE"],
)
def test_sequencing_run_folder_names_are_accepted(sequencing_run):
    assert check_sequencing_run(sequencing_run) == sequencing_run


@pytest.mark.parametrize(
    "sequencing_run",
    [
        "4471",
        "FLOWCELL_A",
        "",
        "20260101_LH01234_0123_A22ABCDEF3/",
        " 20260101_LH01234_0123_A22ABCDEF3",
    ],
)
def test_a_sequencing_run_that_is_not_a_run_folder_name_is_refused(sequencing_run):
    with pytest.raises(ImportRefused, match="sequencing run"):
        check_sequencing_run(sequencing_run)


# ---- prepare_import: every check, no LabKey ------------------------------------------


def test_prepare_import_gathers_the_whole_run(tmp_path):
    results_directory = write_fake_results(tmp_path / "results")

    prepared = prepare_import(results_directory, EXPERIMENT_ID, SEQUENCING_RUN)

    assert prepared.run_id == RUN_ID
    assert prepared.batch_name == SEQUENCING_RUN
    assert prepared.run_fields["experiment"] == EXPERIMENT_ID
    assert len(prepared.result_rows) == 2
    assert prepared.mapping_status_by_sample == {"S1": "ok", "S2": "no_detections"}


def test_prepare_import_refuses_a_missing_results_folder(tmp_path):
    with pytest.raises(ImportRefused, match="no REMV results folder"):
        prepare_import(tmp_path / "nowhere", EXPERIMENT_ID, SEQUENCING_RUN)


# ---- the LabKey adapter, against fakes -----------------------------------------------


class FakeQueryApi:
    """Records select_rows calls and answers with the rows it was given (like NVD's _FakeQuery)."""

    def __init__(self, rows: list[dict] | None = None, row_count: int | None = None):
        self.rows = rows or []
        self.row_count = len(self.rows) if row_count is None else row_count
        self.select_calls: list[dict] = []

    def select_rows(self, **kwargs):
        self.select_calls.append(kwargs)
        return {"rows": self.rows, "rowCount": self.row_count}


class FakeExperimentApi:
    """Records save_batch calls; answers like LabKey with the new batch's id."""

    def __init__(self):
        self.saved_batches: list[tuple[int, object]] = []

    def save_batch(self, assay_id, batch):
        self.saved_batches.append((assay_id, batch))
        from labkey.experiment import Batch

        return Batch(id=77, name=batch.name)


class FakeServerContext:
    """Records make_request calls (assayList.api, importRun.api) and gives LabKey's answers."""

    def __init__(self, import_answer: dict | None = None, assay_definitions=None):
        self.import_answer = (
            import_answer
            if import_answer is not None
            else {"success": True, "runId": 501, "batchId": 77}
        )
        self.assay_definitions = (
            assay_definitions
            if assay_definitions is not None
            else [{"id": 397, "containerPath": "/" + ASSAY.project}]
        )
        self.requests: list[tuple[str, dict]] = []

    def build_url(self, controller, action):
        return f"https://labkey.example/{controller}-{action}"

    def make_request(self, url, json=None, **kwargs):
        self.requests.append((url, json))
        if url.endswith("assayList.api"):
            return {"definitions": self.assay_definitions}
        return self.import_answer


class FakeLabKeyApi:
    def __init__(self, query=None, experiment=None, server_context=None):
        self.query = query or FakeQueryApi()
        self.experiment = experiment or FakeExperimentApi()
        self.server_context = server_context or FakeServerContext()


def test_the_assay_is_found_only_in_its_own_folder():
    """A folder's assay list also shows parent folders' designs; only our folder's counts."""
    labkey_api = FakeLabKeyApi(
        server_context=FakeServerContext(
            assay_definitions=[
                {"id": 1, "containerPath": "/lab"},
                {"id": 397, "containerPath": "/lab/wastewater"},
            ]
        )
    )

    assert remv_assay.find_remv_assay_id(labkey_api, ASSAY) == 397


def test_no_assay_in_the_folder_is_refused():
    labkey_api = FakeLabKeyApi(server_context=FakeServerContext(assay_definitions=[]))

    with pytest.raises(ImportRefused, match="expected one assay"):
        remv_assay.find_remv_assay_id(labkey_api, ASSAY)


def test_run_already_imported_asks_the_runs_table_for_this_run_id():
    labkey_api = FakeLabKeyApi(query=FakeQueryApi(rows=[{"RowId": 7}]))

    assert remv_assay.run_already_imported(labkey_api, ASSAY, RUN_ID) is True
    (select_call,) = labkey_api.query.select_calls
    assert select_call["schema_name"] == "assay.General.REMV"
    assert select_call["query_name"] == "Runs"
    assert RUN_ID in str(select_call["filter_array"])


def test_import_run_sends_one_run_with_its_fields_rows_and_batch():
    labkey_api = FakeLabKeyApi()
    run_fields = {"run_id": RUN_ID, "experiment": 4471}
    result_rows = [{"sample_ID": "S1"}, {"sample_ID": "S1"}]

    new_run_row_id = remv_assay.import_run(labkey_api, 391, 77, run_fields, result_rows)

    assert new_run_row_id == 501
    ((url, payload),) = labkey_api.server_context.requests
    assert url.endswith("assay-importRun.api")
    assert payload == {
        "assayId": 391,
        "batchId": 77,
        "name": LABKEY_RUN_NAME,
        "properties": run_fields,
        "dataRows": result_rows,
    }


def test_labkey_run_name_swaps_the_rww_prefix_for_remv():
    assert remv_assay.labkey_run_name(RUN_ID) == LABKEY_RUN_NAME


def test_labkey_run_name_keeps_a_re_run_suffix():
    """Two REMV runs of one plate share a batch; the suffix keeps their names apart."""
    assert (
        remv_assay.labkey_run_name("rww_20261117_4472_vpd_extract")
        == "remv_20261117_4472_vpd_extract"
    )


def test_import_run_refuses_an_answer_without_a_run_id():
    """With background upload on, LabKey answers with a job id instead of a run: not imported yet."""
    labkey_api = FakeLabKeyApi(
        server_context=FakeServerContext(import_answer={"success": True, "jobId": 12})
    )

    with pytest.raises(ImportRefused, match="runId"):
        remv_assay.import_run(labkey_api, 391, 77, {"run_id": RUN_ID}, [])


def test_import_run_refuses_a_run_put_in_another_batch():
    labkey_api = FakeLabKeyApi(
        server_context=FakeServerContext(
            import_answer={"success": True, "runId": 501, "batchId": 78}
        )
    )

    with pytest.raises(ImportRefused, match="batch"):
        remv_assay.import_run(labkey_api, 391, 77, {"run_id": RUN_ID}, [])


def test_an_existing_batch_for_the_sequencing_run_is_reused():
    labkey_api = FakeLabKeyApi(
        query=FakeQueryApi(rows=[{"RowId": 12, "Name": SEQUENCING_RUN}])
    )

    assert remv_assay.find_or_create_batch(labkey_api, ASSAY, 391, SEQUENCING_RUN) == 12
    assert labkey_api.experiment.saved_batches == []
    (select_call,) = labkey_api.query.select_calls
    assert select_call["query_name"] == "Batches"
    assert SEQUENCING_RUN in str(select_call["filter_array"])


def test_a_new_sequencing_run_gets_a_batch_named_after_it():
    labkey_api = FakeLabKeyApi()

    assert remv_assay.find_or_create_batch(labkey_api, ASSAY, 391, SEQUENCING_RUN) == 77
    ((assay_id, batch),) = labkey_api.experiment.saved_batches
    assert assay_id == 391
    assert batch.name == SEQUENCING_RUN
    assert (
        batch.to_json()["runs"] == []
    )  # created empty; the run goes in through importRun


def test_two_batches_with_the_same_name_are_refused():
    labkey_api = FakeLabKeyApi(query=FakeQueryApi(rows=[{"RowId": 12}, {"RowId": 13}]))

    with pytest.raises(ImportRefused, match="2 batches"):
        remv_assay.find_or_create_batch(labkey_api, ASSAY, 391, SEQUENCING_RUN)


def test_building_the_api_factory_reads_no_key(tmp_path):
    """The key is read only when the gate first needs LabKey, never at wiring time."""
    config = {
        "labkey_server": "labkey.example",
        "labkey_remv_project": ASSAY.project,
        "labkey_remv_api_key_file": str(tmp_path / "missing_key"),
    }

    factory = remv_assay.make_labkey_api_factory(config)

    assert callable(factory)


# ---- send_import: ledger check, batch, one import, read back --------------------------


class RecordingLabKeyApi(FakeLabKeyApi):
    """A fake whose Runs / Batches / Data answers are set per test."""

    def __init__(self, *, already_imported=False, imported_row_count=None):
        super().__init__()
        self.already_imported = already_imported
        self.imported_row_count = imported_row_count
        self.query = self  # select_rows below answers for every table

    def select_rows(self, **kwargs):
        query_name = kwargs["query_name"]
        if query_name == "Runs":
            return {
                "rows": [{"RowId": 9}] if self.already_imported else [],
                "rowCount": 0,
            }
        if query_name == "Batches":
            return {"rows": [], "rowCount": 0}
        # Data: the read-back count.
        imported_payload = self.server_context.requests[-1][1]
        count = (
            len(imported_payload["dataRows"])
            if self.imported_row_count is None
            else self.imported_row_count
        )
        return {"rows": [], "rowCount": count}

    def import_calls(self):
        return [
            payload
            for url, payload in self.server_context.requests
            if url.endswith("importRun.api")
        ]


def test_send_import_sends_the_run_once_and_reads_it_back(tmp_path):
    prepared = prepare_import(
        write_fake_results(tmp_path / "results"), EXPERIMENT_ID, SEQUENCING_RUN
    )
    labkey_api = RecordingLabKeyApi()

    outcome = send_import(prepared, labkey_api, ASSAY)

    assert outcome.already_imported is False
    assert outcome.run_row_id == 501
    assert outcome.imported_row_count == 2
    (payload,) = labkey_api.import_calls()
    assert payload["assayId"] == 397
    assert payload["batchId"] == 77
    assert payload["name"] == LABKEY_RUN_NAME


def test_send_import_skips_a_run_already_in_the_assay(tmp_path):
    prepared = prepare_import(
        write_fake_results(tmp_path / "results"), EXPERIMENT_ID, SEQUENCING_RUN
    )
    labkey_api = RecordingLabKeyApi(already_imported=True)

    outcome = send_import(prepared, labkey_api, ASSAY)

    assert outcome.already_imported is True
    assert labkey_api.import_calls() == []
    assert (
        labkey_api.experiment.saved_batches == []
    )  # no empty batch for a run already there


def test_send_import_refuses_a_row_count_that_does_not_read_back(tmp_path):
    prepared = prepare_import(
        write_fake_results(tmp_path / "results"), EXPERIMENT_ID, SEQUENCING_RUN
    )
    labkey_api = RecordingLabKeyApi(imported_row_count=1)

    with pytest.raises(ImportRefused, match="holds 1 result rows, not 2"):
        send_import(prepared, labkey_api, ASSAY)


# ---- layer 2: the gate ---------------------------------------------------------------


def make_context(tmp_path, *, experiment_id=EXPERIMENT_ID, run_name=SEQUENCING_RUN):
    """A RunContext-shaped stand-in whose profiling gate has finished."""
    config = {
        "profiling_results_base": str(tmp_path / "profiling-results"),
        "labkey_remv_project": ASSAY.project,
        "labkey_remv_assay": ASSAY.assay_name,
    }
    return types.SimpleNamespace(
        workdir=tmp_path / "staging",
        config=config,
        run_row={"name": run_name, "experiment_id": experiment_id},
    )


def results_directory_for(tmp_path, experiment_id=EXPERIMENT_ID) -> Path:
    return tmp_path / "profiling-results" / str(experiment_id) / "remv-results"


def test_the_gate_imports_a_finished_run(tmp_path):
    write_fake_results(results_directory_for(tmp_path))
    labkey_api = RecordingLabKeyApi()

    result = run_profiling_import_gate(make_context(tmp_path), lambda: labkey_api)

    assert result.outcome is GateOutcome.SUCCESS
    assert result.metadata == {
        "remv_run_id": RUN_ID,
        "already_imported": False,
        "labkey_run_row_id": 501,
        "result_rows": 2,
        "samples": 2,
    }
    assert len(labkey_api.import_calls()) == 1


def test_running_the_gate_twice_is_safe(tmp_path):
    """The second look finds the run in the assay: SUCCESS, nothing sent."""
    write_fake_results(results_directory_for(tmp_path))
    labkey_api = RecordingLabKeyApi(already_imported=True)

    result = run_profiling_import_gate(make_context(tmp_path), lambda: labkey_api)

    assert result.outcome is GateOutcome.SUCCESS
    assert result.metadata["already_imported"] is True
    assert labkey_api.import_calls() == []


def test_refused_results_fail_without_contacting_labkey(tmp_path):
    results_directory = write_fake_results(results_directory_for(tmp_path))
    write_sample_status(
        results_directory, "S2", "genome_mapping_based_calling", "failed"
    )
    labkey_calls = []

    result = run_profiling_import_gate(
        make_context(tmp_path), lambda: labkey_calls.append("called")
    )

    assert result.outcome is GateOutcome.FAILURE
    assert "nothing sent to LabKey" in result.reason
    assert "S2" in result.reason
    assert labkey_calls == []


def test_missing_results_fail_with_the_folder_named(tmp_path):
    result = run_profiling_import_gate(make_context(tmp_path), lambda: None)

    assert result.outcome is GateOutcome.FAILURE
    assert str(results_directory_for(tmp_path)) in result.reason


def test_a_run_without_an_experiment_id_fails(tmp_path):
    result = run_profiling_import_gate(
        make_context(tmp_path, experiment_id=None), lambda: None
    )

    assert result.outcome is GateOutcome.FAILURE
    assert "experiment_id" in result.reason


def test_a_labkey_refusal_after_the_checks_fails_and_says_so(tmp_path):
    write_fake_results(results_directory_for(tmp_path))
    labkey_api = RecordingLabKeyApi(imported_row_count=1)

    result = run_profiling_import_gate(make_context(tmp_path), lambda: labkey_api)

    assert result.outcome is GateOutcome.FAILURE
    assert "LabKey" in result.reason
    assert "Delete that run in LabKey" in result.reason


# ---- layer 3: the gate record ---------------------------------------------------------


def test_the_gate_record_follows_profiling_and_never_deletes():
    assert PROFILING_IMPORT.id == "profiling_import"
    assert PROFILING_IMPORT.satisfied_column == "profiling_imported"
    assert PROFILING_IMPORT.needs == ("profiling",)
    assert (
        PROFILING_IMPORT.invalidate is no_op_invalidate
    )  # ADR-0005: never delete a LabKey run
    assert PROFILING_IMPORT.persists == {}


# ---- the hand-run command: sluice import-remv-run -------------------------------------


def write_import_config(tmp_path) -> Path:
    """Just the keys the command reads, written the way ``sluice setup`` writes them."""
    from sluice.config.setup import render_config_toml

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        render_config_toml(
            {
                "labkey_server": "labkey.example",
                "labkey_remv_project": ASSAY.project,
                "labkey_remv_assay": ASSAY.assay_name,
                "labkey_remv_api_key_file": str(tmp_path / "key"),
            }
        ),
        encoding="utf-8",
    )
    return config_path


def import_command(tmp_path, results_directory, *extra) -> list[str]:
    return [
        "--config",
        str(write_import_config(tmp_path)),
        "import-remv-run",
        "--results",
        str(results_directory),
        "--experiment",
        str(EXPERIMENT_ID),
        "--sequencing-run",
        SEQUENCING_RUN,
        *extra,
    ]


@pytest.fixture
def labkey_for_cli(monkeypatch):
    """Point the command's api factory at a recording fake; ``calls`` counts constructions."""
    import sluice.cli

    state = {"api": RecordingLabKeyApi(), "calls": 0}

    def fake_factory(config):
        def factory():
            state["calls"] += 1
            return state["api"]

        return factory

    monkeypatch.setattr(sluice.cli, "make_labkey_api_factory", fake_factory)
    return state


def test_the_command_is_a_dry_run_by_default(tmp_path, capsys, labkey_for_cli):
    from sluice.cli import main

    results_directory = write_fake_results(tmp_path / "results")

    exit_code = main(import_command(tmp_path, results_directory))

    output = capsys.readouterr().out
    assert exit_code == 0, output
    assert RUN_ID in output
    assert "Dry run" in output
    assert labkey_for_cli["calls"] == 0


def test_the_command_imports_with_the_import_flag(tmp_path, capsys, labkey_for_cli):
    from sluice.cli import main

    results_directory = write_fake_results(tmp_path / "results")

    exit_code = main(import_command(tmp_path, results_directory, "--import"))

    output = capsys.readouterr().out
    assert exit_code == 0, output
    assert "Imported" in output
    assert len(labkey_for_cli["api"].import_calls()) == 1


def test_the_command_says_when_a_run_is_already_imported(
    tmp_path, capsys, labkey_for_cli
):
    from sluice.cli import main

    labkey_for_cli["api"] = RecordingLabKeyApi(already_imported=True)
    results_directory = write_fake_results(tmp_path / "results")

    exit_code = main(import_command(tmp_path, results_directory, "--import"))

    assert exit_code == 0
    assert "Already imported" in capsys.readouterr().out
    assert labkey_for_cli["api"].import_calls() == []


def test_the_command_refuses_bad_results_before_labkey(
    tmp_path, capsys, labkey_for_cli
):
    from sluice.cli import main

    results_directory = write_fake_results(tmp_path / "results")
    write_sample_status(
        results_directory, "S2", "genome_mapping_based_calling", "failed"
    )

    exit_code = main(import_command(tmp_path, results_directory, "--import"))

    assert exit_code == 1
    assert "S2" in capsys.readouterr().err
    assert labkey_for_cli["calls"] == 0

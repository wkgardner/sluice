"""LabKey REMV-assay world adapter — the network half of the ``profiling_import`` gate.

A **world adapter** injected into the ``profiling_import`` gate; it is **NOT a ``Gate``** and
appears in no profile. Like ``labkey.py`` and ``sample_registry.py`` it imports nothing from
``sluice.core`` and imports the ``labkey`` package **lazily**, inside the functions that call it,
so the suite exercises everything here with fakes.

Ported from ``~/lims-helpers/import_remv_run.py`` (the standalone importer this gate replaces).
Deliberate deviations:

- the LabKey folder and assay name come from config (``labkey_remv_project``,
  ``labkey_remv_assay``) instead of constants, because sluice is a public repo and names no lab
  folders in code (the ``labkey_sample_registry_project`` precedent);
- the API key is read the sluice way (``labkey.py``): the whole file, stripped, only when the gate
  first needs LabKey.

Every function takes an ``APIWrapper``-shaped object, so tests pass a fake that records calls.
Unexpected errors from the ``labkey`` client are NOT caught here: the daemon turns any exception a
gate raises into a quarantine carrying its type and message, which is the "fail hard, with
LabKey's own message" rule the importer followed.
"""

from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

__all__ = [
    "ImportRefused",
    "RemvAssay",
    "count_imported_rows",
    "find_or_create_batch",
    "find_remv_assay_id",
    "import_run",
    "make_labkey_api_factory",
    "run_already_imported",
]


class ImportRefused(Exception):
    """The run cannot be imported as a whole. The message says exactly why.

    Raised both by the gate's checks of the REMV results (nothing has reached LabKey) and by the
    calls below (LabKey answered in a way the all-or-nothing rule cannot accept). Lives here, not
    in the gate module, so this adapter needs nothing from the gate.
    """


class RemvAssay(NamedTuple):
    """Where the REMV assay lives: a LabKey folder path and the assay design's name."""

    project: str
    assay_name: str

    @property
    def schema_name(self) -> str:
        """The schema LabKey serves a General assay's tables under."""
        return f"assay.General.{self.assay_name}"


def make_labkey_api_factory(config) -> Callable[[], Any]:
    """A zero-argument closure that reads the key and builds the api only when called.

    Nothing external is touched here, so wiring the gate is network- and secret-free
    (the ``sample_registry._default_api_factory`` precedent).
    """
    server = config["labkey_server"]
    project = config["labkey_remv_project"]
    api_key_file = config["labkey_remv_api_key_file"]

    def factory():
        from labkey.api_wrapper import APIWrapper  # lazy: keeps the suite import-free

        api_key = Path(api_key_file).expanduser().read_text(encoding="utf-8").strip()
        return APIWrapper(server, project, api_key=api_key, use_ssl=True)

    return factory


def find_remv_assay_id(labkey_api, assay: RemvAssay) -> int:
    """The REMV assay design's id in its folder; refuses unless exactly one exists there."""
    server_context = labkey_api.server_context
    assay_list = server_context.make_request(
        server_context.build_url("assay", "assayList.api"),
        json={"name": assay.assay_name},
    )
    # A folder's assay list also shows designs defined in parent folders: only a design that
    # lives in the folder itself is ours.
    definitions = [
        definition
        for definition in assay_list.get("definitions") or []
        if definition.get("containerPath") == "/" + assay.project
    ]
    if len(definitions) != 1:
        raise ImportRefused(
            f"expected one assay named {assay.assay_name!r} in /{assay.project}, "
            f"found {len(definitions)}"
        )
    return definitions[0]["id"]


def run_already_imported(labkey_api, assay: RemvAssay, run_id: str) -> bool:
    """True if the assay already holds a run with this run_id (the assay is its own ledger)."""
    from labkey.query import QueryFilter

    response = labkey_api.query.select_rows(
        schema_name=assay.schema_name,
        query_name="Runs",
        filter_array=[QueryFilter("run_id", run_id, "eq")],
        max_rows=1,
    )
    return bool(response.get("rows"))


def find_or_create_batch(
    labkey_api, assay: RemvAssay, assay_id: int, batch_name: str
) -> int:
    """The id of the batch named after this sequencing run (plate); made, empty, if new.

    One batch per plate holds every REMV run of it (re-runs with another VPD release or read
    filter included). importRun.api can only put a run in an existing batch, or in a new one with
    an automatic name ("2026-12-03 batch"), so a new plate's batch is made first, by name, with
    saveAssayBatch.api. Refuses if two batches already carry the name.
    """
    from labkey.experiment import Batch
    from labkey.query import QueryFilter

    response = labkey_api.query.select_rows(
        schema_name=assay.schema_name,
        query_name="Batches",
        columns="RowId,Name",
        filter_array=[QueryFilter("Name", batch_name, "eq")],
        container_filter="Current",
    )
    matching_batches = response["rows"]
    if len(matching_batches) > 1:
        raise ImportRefused(
            f"{len(matching_batches)} batches are named {batch_name!r}; merge them in LabKey first"
        )
    if matching_batches:
        return matching_batches[0]["RowId"]
    new_batch = labkey_api.experiment.save_batch(assay_id, Batch(name=batch_name))
    if new_batch is None or new_batch.id is None:
        raise ImportRefused(f"LabKey did not create batch {batch_name!r}")
    return new_batch.id


def labkey_run_name(remv_run_id: str) -> str:
    """The run's name in LabKey: REMV's run_id with ``rww_`` swapped for ``remv_``.

    ``rww_20260101_4471`` becomes ``remv_20260101_4471`` (remv_<date>_<experiment>). A re-run
    suffix such as ``_vpd_extract`` is kept, so two runs of one plate (one batch) stay apart.
    Only the display name changes: the ``run_id`` field keeps REMV's id for the ledger check.
    """
    return "remv_" + remv_run_id.removeprefix("rww_")


def import_run(
    labkey_api, assay_id: int, batch_id: int, run_fields: dict, result_rows: list[dict]
) -> int:
    """Create the run, in its batch, with all its result rows: one importRun call (one transaction).

    Sent as JSON, rows as ``dataRows``, the same body the labkey client's import_run sends plus
    the ``batchId`` it cannot send. (The client's ``data_file`` upload sends run properties as
    plain form fields, which importRun.api does not read, so the run fields would be lost.)
    LabKey saves the call in one database transaction (DefaultAssayRunCreator.java:268-306), so
    the run lands whole or not at all. Returns the new run's RowId.
    """
    from labkey.experiment import Run

    run = Run(
        name=labkey_run_name(run_fields["run_id"]), properties=run_fields, data_rows=result_rows
    )
    server_context = labkey_api.server_context
    response = server_context.make_request(
        server_context.build_url("assay", "importRun.api"),
        json={"assayId": assay_id, "batchId": batch_id, **run.to_json()},
    )
    if "runId" not in response:
        # A jobId instead means LabKey queued it in the background (assay "background upload" on):
        # the outcome would then be unknown here, which the all-or-nothing rule does not allow.
        raise ImportRefused(
            f"LabKey's answer has no runId (background import?): {response}"
        )
    if response.get("batchId") != batch_id:
        raise ImportRefused(
            f"LabKey put run {response['runId']} in batch {response.get('batchId')}, "
            f"not {batch_id}"
        )
    return response["runId"]


def count_imported_rows(labkey_api, assay: RemvAssay, run_row_id: int) -> int:
    """How many result rows the assay holds for this run."""
    from labkey.query import QueryFilter

    response = labkey_api.query.select_rows(
        schema_name=assay.schema_name,
        query_name="Data",
        filter_array=[QueryFilter("Run", run_row_id, "eq")],
        max_rows=1,
    )
    return response["rowCount"]

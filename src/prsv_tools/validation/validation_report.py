import csv
import logging
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from prsv_tools.validation.validation_core import ValidationResult

LOG_LOCK = threading.Lock()


def setup_logging(log_file: Path, is_verbose: bool):
    """Configures root logger, summary list_logger, and verbose manifest_logger."""
    logger = logging.getLogger()
    logger.setLevel(logging.INFO)
    if logger.hasHandlers():
        logger.handlers.clear()

    log_file.parent.mkdir(parents=True, exist_ok=True)
    fh = logging.FileHandler(str(log_file), mode="a")
    fh.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
    logger.addHandler(fh)

    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(logging.Formatter("%(levelname)s - %(message)s"))
    logger.addHandler(ch)

    basic_formatter = logging.Formatter("%(message)s")

    list_logger = logging.getLogger("list_logger")
    list_logger.setLevel(logging.INFO)
    list_logger.propagate = False
    if list_logger.hasHandlers():
        list_logger.handlers.clear()

    for handler in (logging.StreamHandler(sys.stdout), logging.FileHandler(str(log_file), mode="a")):
        handler.setFormatter(basic_formatter)
        list_logger.addHandler(handler)

    manifest_logger = logging.getLogger("manifest_logger")
    manifest_logger.setLevel(logging.INFO)
    manifest_logger.propagate = False
    if manifest_logger.hasHandlers():
        manifest_logger.handlers.clear()

    mh = logging.FileHandler(str(log_file), mode="a")
    mh.setFormatter(basic_formatter)
    manifest_logger.addHandler(mh)

    if is_verbose:
        mch = logging.StreamHandler(sys.stdout)
        mch.setFormatter(basic_formatter)
        manifest_logger.addHandler(mch)

    return logger, list_logger, manifest_logger


def log_verbose_manifest(
    pkg_id: str,
    cats: dict,
    local_files: dict,
    preservica_files: dict,
    local_checksums: dict,
    manifest_logger: logging.Logger,
    files_checked: list[str],
    files_ignored: list[str],
    recalculated_matches: set | None = None,
    fuzzy_results: dict | None = None,
):
    """Writes a thread-safe side-by-side manifest comparison table to the log."""
    recalculated_matches = recalculated_matches or set()
    fuzzy_results = fuzzy_results or {}

    with LOG_LOCK:
        manifest_logger.info(f"Checking package: {pkg_id}")
        manifest_logger.info(f"Checking: {', '.join(files_checked)}")
        manifest_logger.info(f"Ignoring: {', '.join(files_ignored) if files_ignored else '--'}")
        header = f"{'LOCAL':<55} {'PRESERVICA STATUS'}"
        separator = f"{'-'*55} {'-'*40}"
        output = [f"\n{pkg_id} VERBOSE MANIFEST:", header, separator]
        print_files = set(local_files.keys()).union(cats["missing_local"])

        for f in sorted(print_files):
            if f in cats["matching"]:
                p_name = cats["name_mapping"][f]
                l_size = local_files[f]
                p_info = preservica_files.get(p_name, {})
                p_size = p_info.get("size")
                l_md5 = local_checksums.get(f)
                p_md5 = p_info.get("md5")

                if f != p_name:
                    src_ext = Path(f).suffix.lstrip(".").upper()
                    dst_ext = Path(p_name).suffix.lstrip(".").upper()
                    if src_ext and dst_ext:
                        status_msg = f"{p_name} [{src_ext} TO {dst_ext} MATCH]"
                    else:
                        status_msg = f"{p_name} [TRANSCODED FILE MATCH]"
                elif p_size == 0:
                    status_msg = f"{f} [0 BYTES IN PRESERVICA]"
                elif l_size != p_size:
                    status_msg = f"{f} [SIZE MISMATCH: L={l_size} vs P={p_size}]"
                elif l_md5 and p_md5 and l_md5 != p_md5:
                    if f in recalculated_matches:
                        status_msg = f"{f} [MD5 in local manifest-md5.txt was incorrect but calculated local MD5 matches Preservica]"
                    else:
                        status_msg = f"{f} [MD5 MISMATCH: L={l_md5[:6]}... vs P={p_md5[:6]}...]"
                else:
                    md5_str = "MD5 MATCH" if l_md5 and p_md5 else "NO MD5"
                    status_msg = f"{f} ({l_size} bytes | {md5_str})"

                if f in fuzzy_results:
                    status_msg += " [**FUZZY MATCH SUCCESSFUL**]" if fuzzy_results[f] else " [**FUZZY MATCH FAILED**]"

                output.append(f"{f:<55} --------> {status_msg}")
            elif f in cats["found_as_io"]:
                output.append(f"{f:<55} --------> [FOUND AS IO TITLE ONLY]")
            elif f in cats["truly_missing"]:
                output.append(f"{f:<55} --------> [TRULY MISSING IN PRESERVICA]")
            elif f in cats["missing_local"]:
                output.append(f"{'[MISSING LOCALLY]':<55} --------> {f}")

        output.append("")
        manifest_logger.info("\n".join(output))


def write_validation_summary(
    results: list["ValidationResult"],
    batch_name: str,
    target_folder_label: str,
    pkg_type_label: str,
    icacheck: bool,
    opex_dir: Path | None,
    logger: logging.Logger,
    list_logger: logging.Logger,
):
    """Prints and logs the final validation summary, duplicate CSV report, and folder breakdowns."""
    total_pkgs = len(results)
    in_process_results = [r for r in results if r.status.value == "in_process"]
    processed_results = [r for r in results if r.status.value != "in_process"]
    res_by_id = {r.pkg_id: r for r in processed_results}

    list_logger.info(f"\n{'='*60}")
    list_logger.info(f"FINAL VALIDATION SUMMARY [Batch / Package: {batch_name}]")

    summary_valid_ids = []
    summary_invalid_ids = []
    for res in processed_results:
        valid_target_count = sum(1 for inst in res.matching_instances if inst.location == target_folder_label)
        if valid_target_count == 1:
            summary_valid_ids.append(res.pkg_id)
        else:
            summary_invalid_ids.append(res.pkg_id)

    # CSV Duplicate Report
    dupe_csv_rows = []
    duplicate_package_count = 0

    for pkg_id in sorted(summary_valid_ids):
        match_insts = res_by_id[pkg_id].matching_instances
        if len(match_insts) > 1:
            duplicate_package_count += 1
            for inst in match_insts:
                dupe_csv_rows.append([inst.uuid, pkg_id, "VALID", inst.location, inst.date])
            dupe_csv_rows.append([])

    for pkg_id in sorted(summary_invalid_ids):
        res = res_by_id[pkg_id]
        if (len(res.matching_instances) + len(res.invalid_instances)) > 1:
            duplicate_package_count += 1
            for inst in res.matching_instances:
                dupe_csv_rows.append([inst.uuid, pkg_id, "VALID", inst.location, inst.date])
            for inst in res.invalid_instances:
                dupe_csv_rows.append([inst.uuid, pkg_id, "INVALID", inst.location, inst.date])
            dupe_csv_rows.append([])

    export_dupes_to_csv = duplicate_package_count > 5
    if export_dupes_to_csv:
        csv_filename = f"{batch_name}_DupeReport_{datetime.now().strftime('%Y-%m-%d')}.csv"
        csv_path = Path.home() / "Downloads" / csv_filename
        try:
            with open(csv_path, mode="w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(["UUID", "Package ID", "VALID/INVALID", "LOCATION", "Ingest Date"])
                writer.writerows(dupe_csv_rows)
            list_logger.info(
                f"\n[NOTE: {duplicate_package_count} duplicate packages found. Detailed instances exported to {csv_filename}]"
            )
        except Exception as e:
            logger.error(f"Failed to write duplicate report CSV: {e}")
            export_dupes_to_csv = False

    def _log_wf_alerts(res: "ValidationResult", indent: str = "    -> "):
        for alert in res.workflow_alerts:
            if alert.uuid:
                loc_str = f" ({alert.location})" if alert.location else ""
                uuid_display = f"{alert.uuid}{loc_str}"
            else:
                uuid_display = "None (no SO created / matched)"
            list_logger.info(
                f"{indent}[INGEST WORKFLOW: {alert.status}] Package UUID: {uuid_display} | Process Monitor ID: {alert.monitor_id}"
            )

    # 1. In Process Section
    if in_process_results:
        list_logger.info(f"\nIN PROCESS PACKAGES ({len(in_process_results)}/{total_pkgs}):")
        for res in sorted(in_process_results, key=lambda r: r.pkg_id):
            alert = res.workflow_alerts[0] if res.workflow_alerts else None
            wf_st = alert.status if alert else "Running"
            mon_id = alert.monitor_id if alert else "Unknown"
            list_logger.info(
                f"- {res.source_path} | In Process (Workflow Status: {wf_st} | Process Monitor ID: {mon_id})"
            )

    # 2. Valid Packages Section
    list_logger.info(f"\nVALID PACKAGES ({len(summary_valid_ids)}/{total_pkgs}):")
    for pkg_id in sorted(summary_valid_ids):
        res = res_by_id[pkg_id]
        has_alerts = bool(res.workflow_alerts)
        if res.invalid_instances:
            total_instances = len(res.matching_instances) + len(res.invalid_instances)
            list_logger.info(
                f"- {pkg_id} | [VALID] ({total_instances} Instances, duplicate/invalid routed to deletion)"
            )
            if has_alerts:
                _log_wf_alerts(res)
        elif has_alerts:
            valid_uuid_note = f" (Valid UUID: {res.matching_instances[0].uuid})" if res.matching_instances else ""
            list_logger.info(f"- {pkg_id} | [VALID]{valid_uuid_note}")
            _log_wf_alerts(res)

    # 3. Invalid Packages Section
    list_logger.info(f"\nINVALID PACKAGES ({len(summary_invalid_ids)}/{total_pkgs}):")
    has_flagged_wf = any(bool(res_by_id[p].workflow_alerts) for p in summary_invalid_ids)
    all_not_found = False
    opex_label = opex_dir.name.upper() if opex_dir else "OPEX"

    if not summary_valid_ids and not in_process_results and summary_invalid_ids and not has_flagged_wf:
        if all(res_by_id[p].reason == "Not found in Preservica" for p in summary_invalid_ids):
            found_any_in_opex = False
            if icacheck and opex_dir and opex_dir.exists():
                try:
                    found_any_in_opex = any(
                        f"_{pkg_id}" in f.name
                        for pkg_id in summary_invalid_ids
                        for f in opex_dir.iterdir()
                    )
                except Exception as e:
                    logger.error(f"Failed to check {opex_dir.name} for queued packages: {e}")
            if not found_any_in_opex:
                all_not_found = True

    if all_not_found:
        list_logger.info("All submitted packages are invalid, not found in Preservica.")
    else:
        for pkg_id in sorted(summary_invalid_ids):
            res = res_by_id[pkg_id]
            total_instances = len(res.matching_instances) + len(res.invalid_instances)

            if total_instances > 1:
                if export_dupes_to_csv:
                    list_logger.info(
                        f"- {pkg_id} | {len(res.matching_instances)} VALID, {len(res.invalid_instances)} INVALID ({total_instances} Instances) -> [See CSV]"
                    )
                else:
                    list_logger.info(
                        f"- {pkg_id} | {len(res.matching_instances)} VALID, {len(res.invalid_instances)} INVALID ({total_instances} Instances)"
                    )
                    for inst in res.matching_instances:
                        list_logger.info(
                            f"                 -[VALID] UUID: {inst.uuid} | Location: {inst.location} | Ingest date: {inst.date}"
                        )
                    for inst in res.invalid_instances:
                        list_logger.info(
                            f"                 -[INVALID] UUID: {inst.uuid} | Location: {inst.location} | Ingest date: {inst.date} | Errors: {inst.reasons}"
                        )
                _log_wf_alerts(res)
            else:
                reason = res.reason or "Unknown error"
                del_note = " [FOUND IN DELETION FOLDER]" if res.in_deletion_folder else ""
                prefix = "-"
                ica_note = ""

                if icacheck and reason == "Not found in Preservica" and opex_dir and opex_dir.exists():
                    try:
                        found_items = [f.name for f in opex_dir.iterdir() if f"_{pkg_id}" in f.name]
                        if found_items:
                            prefix = "^ -"
                            ica_note = f" [FOUND IN {opex_label}: {', '.join(found_items)}]"
                    except Exception as e:
                        logger.error(f"Failed to check {opex_dir.name} for {pkg_id}: {e}")

                single_uuid_note = ""
                if res.invalid_instances:
                    single_uuid_note = f" [UUID: {res.invalid_instances[0].uuid}]"
                elif res.matching_instances:
                    single_uuid_note = f" [UUID: {res.matching_instances[0].uuid}]"

                list_logger.info(
                    f"{prefix} {res.source_path}{single_uuid_note} | (FAILED DUE TO: {reason}){del_note}{ica_note}"
                )
                _log_wf_alerts(res)

    # 4. Folder Breakdown Footers
    deletions_valid = {
        r.pkg_id for r in processed_results if r.in_deletion_folder and r.status.value == "valid"
    }
    deletions_invalid = {
        r.pkg_id for r in processed_results if r.in_deletion_folder and r.status.value == "invalid"
    }

    transient_single_invalid = {
        r.pkg_id
        for r in processed_results
        if r.status.value == "invalid"
        and not r.matching_instances
        and r.invalid_instances
        and all(inst.location == "Transient Folders" for inst in r.invalid_instances)
    }

    target_invalid_ids = [
        r.pkg_id
        for r in processed_results
        if r.status.value == "invalid"
        and r.pkg_id not in deletions_invalid
        and r.pkg_id not in transient_single_invalid
        and r.reason != "Not found in Preservica"
    ]

    list_logger.info(f"\nINVALID {pkg_type_label} IDs in {target_folder_label}:\n{' '.join(sorted(target_invalid_ids))}")
    list_logger.info(
        f"\n*VALID* IN DELETION FOLDER ({len(deletions_valid)}/{total_pkgs}): \n{' '.join(sorted(deletions_valid))}"
    )
    list_logger.info(
        f"\nINVALID IN DELETION FOLDER ({len(deletions_invalid)}/{total_pkgs}): \n{' '.join(sorted(deletions_invalid))}"
    )

    transient_lines = []
    for res in processed_results:
        for inst in res.matching_instances:
            if inst.location == "Transient Folders":
                transient_lines.append(
                    f"[VALID (in Transient Folders, can move)]   {res.pkg_id} | UUID: {inst.uuid} | Ingest Date: {inst.date}"
                )
        for inst in res.invalid_instances:
            if inst.location == "Transient Folders":
                transient_lines.append(
                    f"[INVALID] {res.pkg_id} | UUID: {inst.uuid} | Ingest Date: {inst.date} | Errors: {inst.reasons}"
                )

    list_logger.info(f"\nINSTANCES IN TRANSIENT FOLDERS ({len(transient_lines)}):")
    if transient_lines:
        for line in sorted(transient_lines):
            list_logger.info(f"- {line}")
    else:
        list_logger.info("None")

    list_logger.info(f"\n{'='*60}")
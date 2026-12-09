import concurrent.futures
import json
import logging
import os
import shutil
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Callable

import requests

import prsv_tools.ingest.move_ami_linted_issues as mv_issues
import prsv_tools.manage.create_pkg_report as create_pkg_report
import prsv_tools.manage.prsv_move as prsv_move
import prsv_tools.utility.api as prsvapi
import prsv_tools.utility.cli as prsvcli
import prsv_tools.utility.fuzzy_match as fuzzy_match
from prsv_tools.validation.validation_report import (
    log_verbose_manifest,
    setup_logging,
    write_validation_summary,
)
from prsv_tools.utility.api import (
    fetch_ingest_date,
    get_auth_token,
    get_thread_session,
    get_uuids_for_title,
    is_already_in_parent,
    refresh_auth_token,
)
from prsv_tools.utility.get_md5 import calculate_md5
from prsv_tools.validation.validation_db import ValidationDB

DEFAULT_IGNORED_FILES = frozenset({
    ".ds_store",
    "premis-events.json",
    "thumbs.db",
    "manifest-md5.txt",
    "tagmanifest-md5.txt",
    "bagit.txt",
    "bag-info.txt",
    "bag-info.txt.biltemp.biltemp",
})

AMI_TRANSCODE_PAIRS = (
    (".wav", ".flac"),
    (".mov", ".mkv"),
    (".mp4", ".m4a"),
)
AMI_ALLOWED_MISSING_FROM_PRSV = frozenset({"bad-service-copies-note.rtf"})

DEFAULT_DELETION_SEARCH_UUID = "836a114b-839a-4af8-a4e1-001f200d6d40"
DEFAULT_TRANSIENT_SEARCH_UUID = "380c6d78-0a8a-4843-b472-2199ba7fad72"


# --- Data Models & Configuration ---

class PackageStatus(Enum):
    VALID = "valid"
    INVALID = "invalid"
    IN_PROCESS = "in_process"


@dataclass
class InstanceRecord:
    uuid: str
    location: str
    date: str = "Unknown Date"
    transcoded: bool = False
    reasons: str = ""


@dataclass
class WorkflowAlert:
    status: str
    monitor_id: str
    monitor_name: str = ""
    uuid: str | None = None
    location: str | None = None


@dataclass
class ValidationResult:
    pkg_id: str
    source_path: str
    status: PackageStatus
    reason: str = ""
    in_deletion_folder: bool = False
    broken_syms: dict[str, str] = field(default_factory=dict)
    matching_instances: list[InstanceRecord] = field(default_factory=list)
    invalid_instances: list[InstanceRecord] = field(default_factory=list)
    workflow_alerts: list[WorkflowAlert] = field(default_factory=list)

    @property
    def ami_id(self) -> str:
        """Backwards-compatible alias for `pkg_id`."""
        return self.pkg_id


JsonDiffEvaluator = Callable[[str, dict, dict, list[str], logging.Logger], bool]


@dataclass
class ValidatorConfig:
    """Defines package-type rules for AMI, BDAMI, or DigArch validators."""
    pkg_type: str                                          # e.g. "AMI", "BDAMI", "DigArch"
    target_folder_label: str                               # e.g. "DigAMI", "BDAMI", "DigArch"
    prod_parent_uuid: str
    test_parent_uuid: str
    is_pkg_dir: Callable[[Path], bool]                     # receives Path; returns True if directory is a package root
    deletion_search_uuid: str = DEFAULT_DELETION_SEARCH_UUID
    transient_search_uuid: str = DEFAULT_TRANSIENT_SEARCH_UUID
    required_reps: tuple[str, ...] = ("Access", "Preservation")
    transcode_pairs: tuple[tuple[str, str], ...] = ()
    ignored_files: frozenset[str] = DEFAULT_IGNORED_FILES
    allowed_missing_from_prsv: frozenset[str] = frozenset()
    category_subfolders: frozenset[str] = frozenset({"Film", "Audio", "Data", "Video"})
    opex_dir: Path | None = None
    json_diff_evaluator: JsonDiffEvaluator | None = None


def is_acceptable_ami_json_diff(
    fname: str,
    local_data: dict,
    prsv_data: dict,
    diffs: list[str],
    logger: logging.Logger,
) -> bool:
    """
    Shared AMI & BDAMI technical JSON fuzzy comparison rules:
      1. Accepts JSON if Preservica's `technical.dateCreated` is newer and no keys are missing.
      2. Accepts BWF -> FLAC audio transcode variations (fileFormat, audioCodec, duration).
    """
    is_missing_keys_in_prsv = any("Keys missing in second file" in d for d in diffs)
    l_date_str = local_data.get("technical", {}).get("dateCreated")
    p_date_str = prsv_data.get("technical", {}).get("dateCreated")

    prsv_is_later = False
    if l_date_str and p_date_str:
        try:
            l_date = datetime.fromisoformat(l_date_str.replace("Z", "+00:00"))
            p_date = datetime.fromisoformat(p_date_str.replace("Z", "+00:00"))
            prsv_is_later = p_date > l_date
        except ValueError:
            prsv_is_later = p_date_str > l_date_str

    if prsv_is_later and not is_missing_keys_in_prsv:
        logger.info(
            f"JSON logically matches for {fname} (Preservica 'dateCreated' is newer and no keys missing). Ignoring strict mismatch."
        )
        return True

    if not any("technical.fileFormat: 'BWF' vs 'FLAC'" in d for d in diffs):
        return False

    for d in diffs:
        if "technical.fileFormat: 'BWF' vs 'FLAC'" in d or "technical.audioCodec: 'PCM' vs 'FLAC'" in d:
            continue
        if "technical.durationMilli.measure:" in d:
            try:
                v1, v2 = d.split("durationMilli.measure:")[-1].strip().split(" vs ")
                if float(v2) >= float(v1):
                    continue
            except Exception:
                pass
            return False
        if "technical.durationHuman:" in d:
            try:
                v1, v2 = [v.strip().strip("'") for v in d.split("durationHuman:")[-1].strip().split(" vs ")]
                if v2.startswith(v1):
                    continue
            except Exception:
                pass
            return False
        return False

    return True


# --- Shared CLI Argument Parser ---

def parse_validation_args(description: str = "Validate ingested packages against Preservica."):
    """Shared CLI argument parser across AMI, BDAMI, and DigArch validation scripts."""
    filtered_argv = []
    is_directory_arg = False

    for arg in sys.argv:
        if arg in ["-d", "--directory"]:
            is_directory_arg = True
            filtered_argv.append(arg)
            continue
        if arg.startswith("-") and not arg.startswith("--directory="):
            is_directory_arg = False

        if is_directory_arg and not arg.startswith("-"):
            dir_path = Path(arg)
            if dir_path.is_dir():
                try:
                    if not any(child.is_dir() for child in dir_path.iterdir()):
                        print(f"WARNING: Skipping '{dir_path}' (does not contain child directories).")
                        sys.exit()
                except Exception as e:
                    print(f"WARNING: Skipping '{dir_path}' (Error checking contents: {e}).")
                    sys.exit()
        elif arg.startswith("--directory="):
            dir_path = Path(arg.split("=", 1)[1])
            if dir_path.is_dir():
                try:
                    if not any(child.is_dir() for child in dir_path.iterdir()):
                        print(f"WARNING: Skipping '{dir_path}' (does not contain child directories).")
                        continue
                except Exception as e:
                    print(f"WARNING: Skipping '{dir_path}' (Error checking contents: {e}).")
                    continue

        filtered_argv.append(arg)

    if filtered_argv and filtered_argv[-1] in ["-d", "--directory"]:
        filtered_argv.pop()
    for i in range(len(filtered_argv) - 1, 0, -1):
        if filtered_argv[i - 1] in ["-d", "--directory"] and filtered_argv[i].startswith("-"):
            filtered_argv.pop(i - 1)

    sys.argv = filtered_argv

    parser = prsvcli.Parser(description=description)
    parser.add_package()
    parser.add_packagedirectory()
    parser.add_argument(
        "--destination",
        type=Path,
        help="[Optional] Path to sort valid & invalid packages to. (Top level directories containing multiple packages)",
    )
    parser.add_argument(
        "--credentials", "-c",
        required=True,
        help="Credentials set name to use (default: prod-ingest).",
    )
    parser.add_argument(
        "--log_path", "-l",
        required=False,
        default=Path("logs"),
        type=Path,
        help="Directory to save the log file (default: ./logs).",
    )
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Print verbose output.",
    )
    parser.add_argument(
        "--threads", "-t",
        type=int,
        default=5,
        help="Number of concurrent threads to use (default: 5).",
    )
    parser.add_argument(
        "--move", "--deletion-parent-ref", "-dpf",
        dest="move",
        type=str,
        metavar="DELETION_UUID",
        help="[Optional] Orchestrate moves: moves invalid & duplicate instances to DELETION_UUID, and ensures valid instances are in the target Preservica folder.",
    )
    parser.add_argument(
        "--skip-db",
        action="store_true",
        help="[Optional] Skip the database update.",
    )
    parser.add_argument(
        "--icacheck",
        action="store_true",
        help="[Optional] Check the OPEX source folder for packages not found in Preservica (packages in queue for ingest).",
    )
    return parser.parse_args()


# --- Package Discovery & Local File Scanning ---

def discover_packages(
    packages_list: list[Path],
    config: ValidatorConfig,
) -> tuple[dict[str, list[str]], str]:
    """Walks input paths using `config.is_pkg_dir` to collect package directories and infer batch name."""
    first_source = packages_list[0]
    is_directory_mode = any(arg in sys.argv for arg in ["--directory", "-d"])
    initial_path = first_source.parent if is_directory_mode else first_source

    parts = [initial_path.name]
    current = initial_path

    while True:
        name = current.name
        is_pkg = config.is_pkg_dir(current)
        is_category = name in config.category_subfolders and "NYPL" not in name

        if (is_pkg or is_category) and current.parent.name not in ["", "Volumes", "/"]:
            current = current.parent
            parts.insert(0, current.name)
        else:
            break

    batch_name = "_".join(parts)
    discovered: dict[str, list[str]] = {}

    for source_path in packages_list:
        if config.is_pkg_dir(source_path):
            discovered.setdefault(source_path.name, []).append(str(source_path))

        for root, dirs, _ in os.walk(source_path, followlinks=True):
            for d in sorted(dirs):
                candidate = Path(root) / d
                if config.is_pkg_dir(candidate):
                    full_dir = str(candidate)
                    paths = discovered.setdefault(d, [])
                    if full_dir not in paths:
                        paths.append(full_dir)

    return discovered, batch_name


def get_local_files(pkg_path: Path, ignored_files: frozenset[str] = DEFAULT_IGNORED_FILES):
    """Returns ({filename: size}, {filename: full_path}, broken_syms, checked_list, ignored_list)."""
    files = {}
    local_paths = {}
    broken_syms = {}
    files_to_check = []
    files_to_ignore = []

    for root, dirs, filenames in os.walk(pkg_path, followlinks=True):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in filenames:
            if name.startswith(".") or name.endswith(".old") or name.lower() in ignored_files:
                files_to_ignore.append(name)
                continue

            files_to_check.append(name)
            full_path = Path(root) / name

            if full_path.is_symlink():
                resolved_target = full_path.resolve()
                if not resolved_target.exists():
                    resolved_target = Path(str(resolved_target).replace("/source/", "/Volumes/"))

                if resolved_target.exists() and resolved_target.is_file():
                    files[name] = resolved_target.stat().st_size
                    local_paths[name] = str(resolved_target)
                else:
                    logging.error(f"Target missing or unmounted for: {name} -> {resolved_target}")
                    broken_syms[name] = str(resolved_target)
            elif full_path.exists() and full_path.is_file():
                files[name] = full_path.stat().st_size
                local_paths[name] = str(full_path.absolute())
            else:
                logging.error(f"File does not exist: {full_path}")

    return files, local_paths, broken_syms, files_to_check, files_to_ignore


def get_local_checksums(pkg_path: Path) -> dict[str, str]:
    """Parses manifest-md5.txt into {filename: md5_hex}."""
    checksums = {}
    manifest_path = Path(pkg_path) / "manifest-md5.txt"
    if manifest_path.exists():
        with manifest_path.open("r", encoding="utf-8") as f:
            for line in f:
                parts = line.strip().split()
                if len(parts) >= 2:
                    filename = Path(parts[-1]).name
                    for part in parts:
                        if len(part) == 32 and part.isalnum():
                            checksums[filename] = part.lower()
                            break
    return checksums


# --- Preservica Entity Traversal & File Categorization ---

def get_preservica_objects(token: str, version: str, package_uuid: str, session: requests.Session):
    file_data = {}
    io_titles = set()
    found_reps = set()
    namespaces = {
        "xip": f"http://preservica.com/XIP/v{version}",
        "entity": f"http://preservica.com/EntityAPI/v{version}",
    }

    child_so_refs = []
    io_info_list = []

    try:
        create_pkg_report.find_all_children(token, version, package_uuid, child_so_refs, io_info_list, session, namespaces)
    except Exception as e:
        raise RuntimeError(f"Failed finding children: {e}") from e

    for io_info in io_info_list:
        io_ref = io_info["ref"]
        if title := io_info.get("title"):
            io_titles.add(title)

        reps = create_pkg_report.get_representation_details(token, version, io_ref, session, namespaces)
        for rep in reps:
            found_reps.add(rep["type"].split("_")[0])
            co_refs = create_pkg_report.get_generation_details(token, version, io_ref, rep["type"], session, namespaces)
            for co_ref in co_refs:
                generations = create_pkg_report.get_generation_numbers(token, version, co_ref, session, namespaces)
                for generation in generations:
                    bitstreams = create_pkg_report.get_bitstream_details(token, version, co_ref, generation, session, namespaces)
                    for bitstream in bitstreams:
                        file_data[bitstream["filename"]] = {
                            "size": bitstream.get("filesize"),
                            "md5": bitstream.get("fixity", {}).get("MD5", "").lower(),
                            "url": bitstream.get("bitstream_url"),
                            "co_ref": co_ref,
                        }

    return file_data, io_titles, found_reps


def categorize_files(
    local_filenames,
    prsv_filenames,
    preservica_io_titles,
    transcode_pairs: tuple[tuple[str, str], ...] = (),
) -> dict:
    local_set = set(local_filenames)
    prsv_set = set(prsv_filenames)

    matching_files = local_set & prsv_set
    local_to_prsv_name = {f: f for f in matching_files}
    use_transcode_match = False

    if transcode_pairs:
        for f in local_set - matching_files:
            f_lower = f.lower()
            for src_ext, dst_ext in transcode_pairs:
                if f_lower.endswith(src_ext):
                    p_name = f[: -len(src_ext)] + dst_ext
                    if p_name in prsv_set:
                        matching_files.add(f)
                        local_to_prsv_name[f] = p_name
                        use_transcode_match = True
                        break

    missing_from_local = prsv_set - set(local_to_prsv_name.values())
    missing_from_preservica = local_set - matching_files
    found_as_io = missing_from_preservica & preservica_io_titles
    truly_missing = missing_from_preservica - found_as_io

    return {
        "matching": matching_files,
        "missing_local": missing_from_local,
        "truly_missing": truly_missing,
        "found_as_io": found_as_io,
        "name_mapping": local_to_prsv_name,
        "transcoded": use_transcode_match,
    }


# --- Checksum, Size, and JSON Fuzzy Verification ---

def _download_json_bitstream(
    co_ref: str,
    fname: str,
    token: str,
    session: requests.Session,
    credentials_name: str | None,
    logger: logging.Logger,
) -> dict:
    content_url = f"https://nypl.preservica.com/api/entity/content-objects/{co_ref}/generations/latest-active/bitstreams/1/content"
    headers = {"Preservica-Access-Token": token, "Accept": "application/octet-stream"}

    try:
        response = session.get(content_url, headers=headers, timeout=(60, 60))
        response.raise_for_status()
    except requests.exceptions.HTTPError as err:
        if err.response is not None and err.response.status_code == 401 and credentials_name:
            logger.warning(f"401 Unauthorized for {fname}. Refreshing token and retrying download...")
            new_token, _ = refresh_auth_token(credentials_name, token)
            headers["Preservica-Access-Token"] = new_token
            response = session.get(content_url, headers=headers, timeout=(60, 60))
            response.raise_for_status()
        else:
            raise

    return json.loads(response.content.decode("utf-8-sig"))


def _recalc_md5_matches(
    fname: str,
    local_file_path: str,
    prsv_md5: str,
    logger: logging.Logger,
    context_msg: str,
) -> bool:
    logger.warning(context_msg)
    new_md5 = calculate_md5(Path(local_file_path))
    if new_md5 == prsv_md5:
        logger.warning(f"Recalculated MD5 for {fname} matches Preservica. Marking as valid.")
        return True
    logger.error(f"Recalculated MD5 for {fname} ({new_md5}) still does not match Preservica ({prsv_md5})")
    return False


def _verify_json_file(
    fname: str,
    local_json_path: str,
    co_ref: str,
    prsv_md5: str,
    size_mismatch_found: bool,
    checksum_mismatch_found: bool,
    token: str | None,
    session: requests.Session | None,
    credentials_name: str | None,
    logger: logging.Logger,
    json_diff_evaluator: JsonDiffEvaluator | None = None,
) -> tuple[bool, bool, bool | None, bool]:
    try:
        with open(local_json_path, "r", encoding="utf-8-sig") as f:
            local_data = json.load(f)
        logger.info(f"Successfully read local JSON: {fname}")

        if not (token and session):
            return size_mismatch_found, checksum_mismatch_found, None, False

        prsv_data = _download_json_bitstream(co_ref, fname, token, session, credentials_name, logger)
        try:
            diffs, _ = fuzzy_match.fuzzy_compare(local_data, prsv_data)
        except Exception as e:
            logger.error(f"Failed to compare JSON for {fname}: {e}")
            diffs = []

        if not diffs:
            logger.info(f"JSON logically matches for {fname}. Ignoring strict checksum/size mismatch.")
            return False, False, True, False

        logger.error(f"JSON files do NOT match for {fname}. Found {len(diffs)} difference(s):")
        for d in diffs:
            logger.error(f" - {d}")

        if json_diff_evaluator and json_diff_evaluator(fname, local_data, prsv_data, diffs, logger):
            return False, False, True, False

        recalc_ok = False
        if checksum_mismatch_found:
            recalc_ok = _recalc_md5_matches(
                fname, local_json_path, prsv_md5, logger,
                f"Fuzzy match failed for {fname}. Recalculating local MD5...",
            )
            if recalc_ok:
                checksum_mismatch_found = False

        return size_mismatch_found, checksum_mismatch_found, False, recalc_ok

    except Exception as e:
        logger.error(f"Failed to read local or download Preservica JSON for {fname}: {e}")
        recalc_ok = False
        if checksum_mismatch_found:
            recalc_ok = _recalc_md5_matches(
                fname, local_json_path, prsv_md5, logger,
                f"Fuzzy match error for {fname}. Falling back to MD5 recalculation...",
            )
            if recalc_ok:
                checksum_mismatch_found = False
        return size_mismatch_found, checksum_mismatch_found, None, recalc_ok


def check_sizes(
    cats: dict,
    local_files: dict,
    preservica_files: dict,
    local_checksums: dict,
    logger: logging.Logger,
    token: str | None = None,
    session: requests.Session | None = None,
    local_paths: dict | None = None,
    credentials_name: str | None = None,
    transcode_pairs: tuple[tuple[str, str], ...] = (),
    json_diff_evaluator: JsonDiffEvaluator | None = None,
):
    size_mismatch = []
    zero_byte_files = []
    checksum_mismatch = []
    fuzzy_results = {}
    recalculated_matches = set()

    for fname in cats["matching"]:
        p_name = cats["name_mapping"][fname]
        local_size = local_files[fname]
        prsv_file_info = preservica_files.get(p_name, {})

        prsv_size = prsv_file_info.get("size", -1)
        prsv_md5 = prsv_file_info.get("md5")
        local_md5 = local_checksums.get(fname)

        if not local_md5 and local_paths and fname in local_paths:
            try:
                local_md5 = calculate_md5(Path(local_paths[fname]))
                local_checksums[fname] = local_md5
            except Exception as e:
                logger.error(f"Failed to calculate missing MD5 for {fname}: {e}")

        if prsv_size == 0:
            zero_byte_files.append(fname)
            continue

        is_transcoded_file = any(
            fname.lower().endswith(src_ext) and p_name.lower().endswith(dst_ext)
            for src_ext, dst_ext in transcode_pairs
        )
        if is_transcoded_file:
            continue

        size_mismatch_found = local_size != prsv_size
        checksum_mismatch_found = bool(local_md5 and prsv_md5 and local_md5 != prsv_md5)

        if not (size_mismatch_found or checksum_mismatch_found):
            continue

        has_local_path = bool(local_paths and fname in local_paths)
        co_ref = prsv_file_info.get("co_ref")

        if fname.lower().endswith(".json") and co_ref and has_local_path:
            size_mismatch_found, checksum_mismatch_found, fuzzy_ok, recalc_ok = _verify_json_file(
                fname=fname,
                local_json_path=local_paths[fname],
                co_ref=co_ref,
                prsv_md5=prsv_md5,
                size_mismatch_found=size_mismatch_found,
                checksum_mismatch_found=checksum_mismatch_found,
                token=token,
                session=session,
                credentials_name=credentials_name,
                logger=logger,
                json_diff_evaluator=json_diff_evaluator,
            )
            if fuzzy_ok is not None:
                fuzzy_results[fname] = fuzzy_ok
            if recalc_ok:
                recalculated_matches.add(fname)
        elif checksum_mismatch_found and has_local_path:
            if _recalc_md5_matches(
                fname,
                local_paths[fname],
                prsv_md5,
                logger,
                f"MD5 mismatch for {fname} (Manifest: {local_md5}, Prsv: {prsv_md5}). Recalculating local MD5...",
            ):
                recalculated_matches.add(fname)
                checksum_mismatch_found = False

        if size_mismatch_found:
            size_mismatch.append((fname, local_size, prsv_size))
        if checksum_mismatch_found:
            checksum_mismatch.append((fname, local_md5, prsv_md5))

    return zero_byte_files, size_mismatch, checksum_mismatch, fuzzy_results, recalculated_matches


def match_monitors_to_instances(
    monitors: list[dict],
    matching_instances: list[InstanceRecord],
    invalid_instances: list[InstanceRecord],
) -> list[WorkflowAlert]:
    flagged_monitors = [m for m in monitors if m.get("status") in ("Failed", "Recoverable")]
    if not flagged_monitors:
        return []

    ordered_candidates = [(inst, False) for inst in invalid_instances] + [(inst, True) for inst in matching_instances]
    used_uuids = set()
    alerts: list[WorkflowAlert] = []

    for mon in flagged_monitors:
        mon_id = mon.get("mappedId", "Unknown")
        mon_day = (mon.get("started") or "")[:10]
        matched_inst: InstanceRecord | None = None

        if mon_day:
            for inst, _ in ordered_candidates:
                if inst.uuid not in used_uuids and (inst.date or "")[:10] == mon_day:
                    matched_inst = inst
                    break

        if matched_inst is None:
            unmatched_invalids = [inst for inst, is_val in ordered_candidates if not is_val and inst.uuid not in used_uuids]
            if len(unmatched_invalids) == 1:
                matched_inst = unmatched_invalids[0]

        if matched_inst is not None:
            used_uuids.add(matched_inst.uuid)

        alerts.append(
            WorkflowAlert(
                status=mon.get("status", "Unknown"),
                monitor_id=mon_id,
                monitor_name=mon.get("name", ""),
                uuid=matched_inst.uuid if matched_inst else None,
                location=matched_inst.location if matched_inst else None,
            )
        )

    return alerts


# --- Core Package Validation Worker ---

def validate_package(
    pkg_id: str,
    pkg_paths: list[str],
    credentials_name: str,
    parent_uuid: str,
    config: ValidatorConfig,
    logger: logging.Logger,
    list_logger: logging.Logger,
    manifest_logger: logging.Logger,
    is_previously_valid: bool = False,
    ingest_monitors: list[dict] | None = None,
) -> ValidationResult:
    session = get_thread_session()
    primary_source_path = pkg_paths[0]
    target_label = config.target_folder_label

    # 1. Fast-path check for packages already marked 'valid' in DB (skips Process Monitor)
    if is_previously_valid:
        try:
            token, version = get_auth_token(credentials_name)
            target_uuids = get_uuids_for_title(token, pkg_id, parent_uuid, session)
            deletion_uuids = get_uuids_for_title(token, pkg_id, config.deletion_search_uuid, session)
            transient_uuids = (
                get_uuids_for_title(token, pkg_id, config.transient_search_uuid, session)
                if config.transient_search_uuid
                else []
            )
            all_insts = (
                [(u, target_label) for u in target_uuids]
                + [(u, "Deletion Folder") for u in deletion_uuids]
                + [(u, "Transient Folders") for u in transient_uuids]
            )

            if len(all_insts) == 1:
                uuid, loc = all_insts[0]
                logger.info(f"Skipping {pkg_id}: Marked 'valid' in database and exactly 1 instance found ({loc}).")
                ingest_date = fetch_ingest_date(token, version, uuid, session)
                return ValidationResult(
                    pkg_id=pkg_id,
                    source_path=primary_source_path,
                    status=PackageStatus.VALID,
                    reason="Valid in DB (No Duplicates)",
                    in_deletion_folder=bool(deletion_uuids and not target_uuids),
                    matching_instances=[InstanceRecord(uuid=uuid, location=loc, date=ingest_date)],
                )
            elif len(all_insts) > 1:
                logger.warning(
                    f"{pkg_id} marked 'valid' in database but has {len(all_insts)} instances. Proceeding with full validation to map duplicates."
                )
        except Exception as e:
            logger.warning(f"Fast duplicate check failed for {pkg_id}: {e}. Falling back to full validation.")

    # 2. Check Preservica Process Monitor (ONLY if package is not previously valid in DB)
    pkg_monitors = []
    if not is_previously_valid and ingest_monitors is not None:
        pkg_monitors = prsvapi.find_package_ingest_monitors(pkg_id, ingest_monitors)
        if pkg_monitors:
            active_monitors = [m for m in pkg_monitors if m.get("status") in ("Running", "Pending")]
            if active_monitors:
                active_m = active_monitors[0]
                wf_status = active_m.get("status", "Running")
                wf_name = active_m.get("name", "")
                mon_id = active_m.get("mappedId", "Unknown")
                progress = active_m.get("progressText")
                progress_note = f" | Progress: {progress}" if progress else ""
                logger.info(
                    f"IN PROCESS: {pkg_id} ingest workflow '{wf_name}' (Monitor ID: {mon_id}) is currently '{wf_status}'{progress_note}. Skipping validation."
                )
                return ValidationResult(
                    pkg_id=pkg_id,
                    source_path=primary_source_path,
                    status=PackageStatus.IN_PROCESS,
                    reason=f"Ingest workflow {wf_status}",
                    workflow_alerts=[WorkflowAlert(status=wf_status, monitor_id=mon_id, monitor_name=wf_name)],
                )

            for m in pkg_monitors:
                m_status = m.get("status")
                m_name = m.get("name")
                m_id = m.get("mappedId", "Unknown")
                progress = m.get("progressText")
                progress_note = f" | Progress: {progress}" if progress else ""
                if m_status in ("Failed", "Recoverable"):
                    logger.warning(
                        f"WORKFLOW {m_status.upper()}: {pkg_id} ingest workflow '{m_name}' (Monitor ID: {m_id}) has status '{m_status}'{progress_note}. Continuing validation."
                    )
                elif m_status == "Succeeded":
                    logger.info(
                        f"WORKFLOW SUCCEEDED: {pkg_id} ingest workflow '{m_name}' (Monitor ID: {m_id}) status is 'Succeeded'. Continuing validation."
                    )
        else:
            logger.info(
                f"WORKFLOW STATUS: No active or recent ingest workflow monitor found for {pkg_id}. Continuing validation."
            )

    # 3. Inspect Local Files
    pkg_path = Path(pkg_paths[0])
    if len(pkg_paths) > 1:
        if Path(pkg_paths[0]).name == Path(pkg_paths[1]).name:
            pkg_path = Path(pkg_paths[1])
        logger.warning(
            f"Multiple local folders found for {pkg_id}, checking content of: {pkg_path}\n   -- All paths: {', '.join(pkg_paths)}"
        )

    local_files, local_paths, broken_syms, files_checked, files_ignored = get_local_files(
        pkg_path, config.ignored_files
    )
    local_checksums = get_local_checksums(pkg_path)

    if not local_files:
        logger.warning(f"Skipping {pkg_id}: No local files found.")
        return ValidationResult(
            pkg_id=pkg_id,
            source_path=primary_source_path,
            status=PackageStatus.INVALID,
            reason="No local files found",
            broken_syms=broken_syms,
            workflow_alerts=match_monitors_to_instances(pkg_monitors, [], []),
        )

    # 4. Compare Against Preservica Instances
    in_deletion_folder = False
    matching_instances: list[InstanceRecord] = []
    invalid_instances: list[InstanceRecord] = []
    all_package_instances: list[tuple[str, str]] = []
    api_success = False
    max_retries = 1

    for attempt in range(max_retries + 1):
        try:
            token, version = get_auth_token(credentials_name)

            target_uuids = get_uuids_for_title(token, pkg_id, parent_uuid, session)
            deletion_uuids = get_uuids_for_title(token, pkg_id, config.deletion_search_uuid, session)
            transient_uuids = (
                get_uuids_for_title(token, pkg_id, config.transient_search_uuid, session)
                if config.transient_search_uuid
                else []
            )

            all_package_instances = (
                [(u, target_label) for u in target_uuids]
                + [(u, "Deletion Folder") for u in deletion_uuids]
                + [(u, "Transient Folders") for u in transient_uuids]
            )

            if not all_package_instances:
                logger.error(f"{pkg_id} not found in Preservica")
                return ValidationResult(
                    pkg_id=pkg_id,
                    source_path=primary_source_path,
                    status=PackageStatus.INVALID,
                    reason="Not found in Preservica",
                    broken_syms=broken_syms,
                    workflow_alerts=match_monitors_to_instances(pkg_monitors, [], []),
                )

            in_deletion_folder = bool(deletion_uuids and not target_uuids)
            if in_deletion_folder:
                deletion_folder_name = create_pkg_report.get_parent_so_title(token, deletion_uuids[0], version, session)
                logger.warning(f"{pkg_id} found in Deletion Folder: '{deletion_folder_name}'")

            if transient_uuids:
                logger.warning(f"{pkg_id} instance found in Transient Folder.")

            if len(all_package_instances) > 1:
                logger.warning(f"Multiple Preservica instances found for {pkg_id}. Comparing local to ALL instances.")

            matching_instances.clear()
            invalid_instances.clear()

            for uuid, location in all_package_instances:
                ingest_date = fetch_ingest_date(token, version, uuid, session)
                preservica_files, preservica_io_titles, found_reps = get_preservica_objects(token, version, uuid, session)
                cats = categorize_files(
                    local_files.keys(),
                    preservica_files.keys(),
                    preservica_io_titles,
                    transcode_pairs=config.transcode_pairs,
                )

                zero_byte_files, size_mismatch, checksum_mismatch, fuzzy_results, recalculated_matches = check_sizes(
                    cats=cats,
                    local_files=local_files,
                    preservica_files=preservica_files,
                    local_checksums=local_checksums,
                    logger=logger,
                    token=token,
                    session=session,
                    local_paths=local_paths,
                    credentials_name=credentials_name,
                    transcode_pairs=config.transcode_pairs,
                    json_diff_evaluator=config.json_diff_evaluator,
                )

                reasons = []
                for req_rep in config.required_reps:
                    if req_rep not in found_reps:
                        reasons.append(f"Missing '{req_rep}' representation in Preservica")

                for missing_file in list(cats["truly_missing"]):
                    if missing_file.lower() in config.allowed_missing_from_prsv:
                        logger.warning(
                            f"Package {pkg_id}: '{missing_file}' found locally but missing from Preservica. Package will not be marked invalid for this."
                        )
                        cats["truly_missing"].remove(missing_file)

                if cats["truly_missing"]:
                    missing_files = ", ".join(sorted(cats["truly_missing"]))
                    reasons.append(f"Missing {len(cats['truly_missing'])} files from Preservica ({missing_files})")

                if cats["missing_local"]:
                    missing_local = ", ".join(sorted(cats["missing_local"]))
                    logger.warning(
                        f"Package {pkg_id}: Missing {len(cats['missing_local'])} files from Local ({missing_local}). Package will not be marked invalid for this."
                    )

                if cats["found_as_io"]:
                    io_files = ", ".join(sorted(cats["found_as_io"]))
                    reasons.append(f"Bitstream mismatch - IO Title match only ({io_files})")
                if zero_byte_files:
                    reasons.append(f"0-byte files ({', '.join(sorted(zero_byte_files))})")
                if size_mismatch:
                    reasons.append("Size mismatch")
                if checksum_mismatch:
                    reasons.append("Checksum mismatch")

                is_valid = len(reasons) == 0

                if (is_valid and not matching_instances) or (not is_valid and not matching_instances and not invalid_instances):
                    log_verbose_manifest(
                        pkg_id, cats, local_files, preservica_files, local_checksums, manifest_logger,
                        files_checked, files_ignored, recalculated_matches, fuzzy_results,
                    )

                if is_valid:
                    matching_instances.append(
                        InstanceRecord(uuid=uuid, location=location, date=ingest_date, transcoded=cats["transcoded"])
                    )
                else:
                    invalid_instances.append(
                        InstanceRecord(uuid=uuid, location=location, date=ingest_date, reasons=", ".join(reasons))
                    )

            api_success = True
            break

        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code == 401 and attempt < max_retries:
                logger.warning(f"401 error for {pkg_id}. Refreshing token and retrying package...")
                refresh_auth_token(credentials_name, token)
                continue
            logger.error(f"HTTP Error retrieving {pkg_id}: {e}")
            return ValidationResult(
                pkg_id=pkg_id,
                source_path=primary_source_path,
                status=PackageStatus.INVALID,
                reason="HTTP Error retrieving files",
                in_deletion_folder=in_deletion_folder,
                broken_syms=broken_syms,
                workflow_alerts=match_monitors_to_instances(pkg_monitors, [], []),
            )
        except Exception as e:
            if "401" in str(e) and attempt < max_retries:
                logger.warning(f"401 error for {pkg_id}. Refreshing token and retrying package...")
                refresh_auth_token(credentials_name, token)
                continue
            logger.error(f"Error retrieving files for {pkg_id}: {e}")
            return ValidationResult(
                pkg_id=pkg_id,
                source_path=primary_source_path,
                status=PackageStatus.INVALID,
                reason="Error retrieving files from Preservica",
                in_deletion_folder=in_deletion_folder,
                broken_syms=broken_syms,
                workflow_alerts=match_monitors_to_instances(pkg_monitors, [], []),
            )

    if not api_success:
        return ValidationResult(
            pkg_id=pkg_id,
            source_path=primary_source_path,
            status=PackageStatus.INVALID,
            reason="Failed to connect to Preservica",
            in_deletion_folder=in_deletion_folder,
            broken_syms=broken_syms,
            workflow_alerts=match_monitors_to_instances(pkg_monitors, [], []),
        )

    wf_alerts = match_monitors_to_instances(pkg_monitors, matching_instances, invalid_instances)

    # 5. Log Duplicate & Validation Outcomes
    if len(all_package_instances) > 1:
        valid_target_count = sum(1 for inst in matching_instances if inst.location == target_label)
        valid_deletion_count = sum(1 for inst in matching_instances if inst.location == "Deletion Folder")
        invalids_are_deletion = all(inst.location == "Deletion Folder" for inst in invalid_instances)
        is_routine_duplicate = valid_target_count == 1 and valid_deletion_count == 0 and invalid_instances and invalids_are_deletion

        report_logger = manifest_logger if is_routine_duplicate else list_logger
        report_logger.info(f"\n--- DUPLICATE INSTANCES REPORT: {pkg_id} ---")
        if matching_instances:
            report_logger.info("MATCHING INSTANCES (Valid against local):")
            for inst in matching_instances:
                report_logger.info(f" -> UUID: {inst.uuid} | Location: {inst.location} | Ingested: {inst.date}")
        if invalid_instances:
            report_logger.info("INVALID INSTANCES (Mismatch against local):")
            for inst in invalid_instances:
                report_logger.info(f" -> UUID: {inst.uuid} | Location: {inst.location} | Ingested: {inst.date} | Errors: {inst.reasons}")
        report_logger.info("--------------------------------------------\n")

    if matching_instances:
        transcode_note = " - [Transcoded file matching]" if matching_instances[0].transcoded else ""
        count_note = f" - ({len(matching_instances)} valid instances found)" if len(matching_instances) > 1 else ""
        logger.info(f"SUCCESS: {pkg_id} fully validated ({len(local_files)} files){transcode_note}{count_note}.")
        return ValidationResult(
            pkg_id=pkg_id,
            source_path=primary_source_path,
            status=PackageStatus.VALID,
            in_deletion_folder=in_deletion_folder,
            broken_syms=broken_syms,
            matching_instances=matching_instances,
            invalid_instances=invalid_instances,
            workflow_alerts=wf_alerts,
        )

    if len(invalid_instances) > 1:
        logger.error(f"FAILED: {pkg_id} has {len(invalid_instances)} Preservica instances, but NONE match the local files.")
    else:
        logger.error(f"FAILED: {pkg_id} has a Preservica instance, but it does not match the local files.")

    for inst in invalid_instances:
        logger.error(f" - {inst.uuid} failed due to: {inst.reasons}")

    return ValidationResult(
        pkg_id=pkg_id,
        source_path=primary_source_path,
        status=PackageStatus.INVALID,
        reason="No Preservica instances matched local files",
        in_deletion_folder=in_deletion_folder,
        broken_syms=broken_syms,
        matching_instances=matching_instances,
        invalid_instances=invalid_instances,
        workflow_alerts=wf_alerts,
    )


# --- Local & Preservica Move Orchestration ---

def move_local_pkg(
    source_path: Path,
    destination_path: Path,
    category_subfolders: frozenset[str] = frozenset({"Audio", "Film", "Video"}),
):
    try:
        parent_name = source_path.parent.name
        if parent_name in category_subfolders:
            target_path = destination_path / source_path.parent.parent.name / source_path.name
        else:
            target_path = destination_path / parent_name / source_path.name

        target_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source_path), str(target_path))
        logging.info(f"Moved '{source_path}' to '{target_path}'")
    except Exception as e:
        logging.error(f"Error moving '{source_path}' to '{destination_path}': {e}")


def candidate_sort_key(inst: InstanceRecord) -> tuple[int, str]:
    transcoded_rank = 0 if inst.transcoded else 1
    date_key = "9999-99-99T99:99:99" if (not inst.date or inst.date == "Unknown Date") else inst.date
    return (transcoded_rank, date_key)


def reconcile_preservica_folders(
    processed_results: list[ValidationResult],
    target_deletion_uuid: str,
    target_parent_uuid: str,
    target_folder_label: str,
    credentials: str,
    logger: logging.Logger,
    ingest_monitors: list[dict] | None = None,
):
    session = get_thread_session()
    uuids_to_move_to_target = []
    uuids_to_move_to_deletion = []

    logger.info("\nEvaluating instances for Preservica move workflow...")
    logger.info(f" -> Target {target_folder_label} Folder: {target_parent_uuid}")
    logger.info(f" -> Target Deletion Folder: {target_deletion_uuid}")

    def has_active_workflow(pkg_id: str) -> bool:
        if ingest_monitors is None:
            return False
        pkg_mons = prsvapi.find_package_ingest_monitors(pkg_id, ingest_monitors)
        return any(m.get("status") in ("Running", "Pending") for m in pkg_mons)

    def is_moveable(pkg_id: str, inst: InstanceRecord) -> bool:
        if inst.location != "Transient Folders":
            return True

        # if no pending/running wf, treat the Transient Folder pkg as failed and skip the time check (15day)
        if ingest_monitors is not None and not has_active_workflow(pkg_id):
            logger.info(
                f"Package {pkg_id}: Transient Folder instance {inst.uuid} has no active ingest workflow. Bypassing 15-day age check."
            )
            return True

        if not inst.date or inst.date == "Unknown Date":
            return False
        try:
            inst_date = datetime.fromisoformat(inst.date.replace("Z", "+00:00"))
            now = datetime.now(timezone.utc) if inst_date.tzinfo else datetime.now()
            return (now - inst_date) > timedelta(days=15)
        except Exception as e:
            logger.debug(f"Failed to parse date for age check ({inst.uuid}): {e}")
            return False

    for res in sorted(processed_results, key=lambda r: r.pkg_id):
        pkg_id = res.pkg_id
        movable_match = [i for i in res.matching_instances if is_moveable(pkg_id, i)]
        movable_inv = [i for i in res.invalid_instances if is_moveable(pkg_id, i)]

        for i in res.matching_instances:
            if i not in movable_match:
                logger.info(f"Package {pkg_id}: Valid instance {i.uuid} in Transient Folders is <= 2 weeks old. Skipping move.")
        for i in res.invalid_instances:
            if i not in movable_inv:
                logger.info(f"Package {pkg_id}: Invalid instance {i.uuid} in Transient Folders is <= 2 weeks old. Skipping move.")

        if movable_match:
            target_valid = [inst for inst in movable_match if inst.location == target_folder_label]
            if target_valid:
                keeper = min(target_valid, key=candidate_sort_key)
            else:
                keeper = min(movable_match, key=candidate_sort_key)
                if not is_already_in_parent(keeper.uuid, target_parent_uuid, credentials, session):
                    uuids_to_move_to_target.append(keeper.uuid)
                    logger.info(
                        f"Package {pkg_id}: Valid instance {keeper.uuid} ({keeper.location}) selected to move to {target_folder_label} folder."
                    )
                else:
                    logger.info(f"Package {pkg_id}: Valid instance {keeper.uuid} already in {target_folder_label} folder.")

            for inst in movable_match:
                if inst.uuid != keeper.uuid:
                    if not is_already_in_parent(inst.uuid, target_deletion_uuid, credentials, session):
                        if inst.location == "Deletion Folder":
                            logger.info(f"Package {pkg_id}: Duplicate valid instance {inst.uuid} already in a deletion folder.")
                        else:
                            uuids_to_move_to_deletion.append(inst.uuid)
                            logger.info(
                                f"Package {pkg_id}: Duplicate valid instance {inst.uuid} ({inst.location}) marked to move to deletion."
                            )
                    else:
                        logger.info(f"Package {pkg_id}: Duplicate valid instance {inst.uuid} already in deletion folder.")

        for inst in movable_inv:
            if not is_already_in_parent(inst.uuid, target_deletion_uuid, credentials, session):
                if inst.location == "Deletion Folder":
                    logger.info(f"Package {pkg_id}: Invalid instance {inst.uuid} already in a deletion folder.")
                else:
                    uuids_to_move_to_deletion.append(inst.uuid)
                    logger.info(f"Package {pkg_id}: Invalid instance {inst.uuid} ({inst.location}) marked to move to deletion.")
            else:
                logger.info(f"Package {pkg_id}: Invalid instance {inst.uuid} already in deletion folder.")

    if uuids_to_move_to_target:
        logger.info(
            f"\nMoving {len(uuids_to_move_to_target)} valid package instance(s) to {target_folder_label} folder ({target_parent_uuid})..."
        )
        try:
            prsv_move.process_move_list(
                credentials=credentials,
                uuid_list=uuids_to_move_to_target,
                new_parent_ref=target_parent_uuid,
                logger=logger,
            )
            moved_set = set(uuids_to_move_to_target)
            for res in processed_results:
                for inst in res.matching_instances:
                    if inst.uuid in moved_set:
                        inst.location = target_folder_label
                for alert in res.workflow_alerts:
                    if alert.uuid in moved_set:
                        alert.location = target_folder_label
        except Exception as e:
            logger.error(f"Failed to move valid instances to {target_folder_label} folder: {e}")
    else:
        logger.info(f"No valid package instances required moving to {target_folder_label} folder.")

    if uuids_to_move_to_deletion:
        logger.info(
            f"\nMoving {len(uuids_to_move_to_deletion)} invalid/duplicate package instance(s) to deletion folder ({target_deletion_uuid})..."
        )
        try:
            prsv_move.process_move_list(
                credentials=credentials,
                uuid_list=uuids_to_move_to_deletion,
                new_parent_ref=target_deletion_uuid,
                logger=logger,
            )
            moved_del_set = set(uuids_to_move_to_deletion)
            for res in processed_results:
                for inst in res.matching_instances + res.invalid_instances:
                    if inst.uuid in moved_del_set:
                        inst.location = "Deletion Folder"
                for alert in res.workflow_alerts:
                    if alert.uuid in moved_del_set:
                        alert.location = "Deletion Folder"
        except Exception as e:
            logger.error(f"Failed to move instances to deletion folder: {e}")
    else:
        logger.info("No package instances required moving to deletion folder.")


# --- Shared CLI Orchestrator ---

def run_validation_cli(config: ValidatorConfig, args=None):
    if args is None:
        args = parse_validation_args(
            description=f"Validate {config.pkg_type} packages against Preservica."
        )

    packages_list = sorted(list(args.packages))
    if not packages_list:
        sys.exit(0)

    discovered_packages, batch_name = discover_packages(packages_list, config)
    log_name = f"ingest_validation_{batch_name}_{datetime.now().strftime('%Y-%m-%d')}.log"
    log_path = Path(args.log_path) / log_name if args.log_path else Path(f"logs/{log_name}")
    logger, list_logger, manifest_logger = setup_logging(log_path, args.verbose)

    if len(packages_list) < 25:
        logger.info(f"Scanning input directories: {', '.join(str(p) for p in packages_list)}")
    else:
        logger.info(f"Scanning {len(packages_list)} input directories...")

    if not discovered_packages:
        logger.warning(f"No {config.pkg_type} packages found to process.")
        log_path.unlink(missing_ok=True)
        sys.exit(0)

    logger.info(f"Found {len(discovered_packages)} {config.pkg_type} packages.")

    db_path = log_path.parent.parent / "validation_db" / "validation_database.db"
    db = ValidationDB(db_path)
    previously_valid = db.get_valid_ids()

    try:
        init_token, _ = get_auth_token(args.credentials)
    except Exception as e:
        logger.error(f"Fatal auth error before starting: {e}")
        log_path.unlink(missing_ok=True)
        sys.exit(1)

    ingest_monitors = None
    has_unvalidated_pkgs = any(pkg_id not in previously_valid for pkg_id in discovered_packages)

    if has_unvalidated_pkgs:
        try:
            logger.info("Checking Preservica Process Monitor for active and recent Ingest workflows...")
            ingest_monitors = prsvapi.get_ingest_monitors(init_token, session=get_thread_session())
            logger.info(f"Retrieved {len(ingest_monitors)} Ingest workflow monitor record(s).")
        except Exception as e:
            logger.error(f"Could not retrieve Preservica Process Monitor status (continuing without monitor check): {e}")
    elif args.move:
        try:
            logger.info("All packages valid in DB; checking active Process Monitor workflows for --move Transient Folder evaluation...")
            ingest_monitors = prsvapi.get_ingest_monitors(
                init_token,
                statuses=("Running", "Pending"),
                session=get_thread_session(),
            )
            logger.info(f"Retrieved {len(ingest_monitors)} active Ingest workflow monitor record(s).")
        except Exception as e:
            logger.error(f"Could not retrieve active Process Monitor status (falling back to 15-day age check): {e}")
    else:
        logger.info("All packages in batch are already marked 'valid' in database; skipping Process Monitor check.")

    parent_uuid = config.test_parent_uuid if "test" in args.credentials else config.prod_parent_uuid
    results: list[ValidationResult] = []

    logger.info(f"Starting validation with {args.threads} threads...")
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.threads) as executor:
        future_to_pkg = {
            executor.submit(
                validate_package,
                pkg_id,
                paths,
                args.credentials,
                parent_uuid,
                config,
                logger,
                list_logger,
                manifest_logger,
                pkg_id in previously_valid,
                ingest_monitors,
            ): (pkg_id, paths)
            for pkg_id, paths in discovered_packages.items()
        }

        for future in concurrent.futures.as_completed(future_to_pkg):
            pkg_id, paths = future_to_pkg[future]
            try:
                results.append(future.result())
            except Exception as e:
                logger.error(f"Exception generated for {pkg_id}: {e}")
                results.append(
                    ValidationResult(
                        pkg_id=pkg_id,
                        source_path=paths[0],
                        status=PackageStatus.INVALID,
                        reason=f"Exception during validation: {e}",
                    )
                )

    logger.info("Validation complete.")

    valid_results = [r for r in results if r.status == PackageStatus.VALID]
    invalid_results = [r for r in results if r.status == PackageStatus.INVALID]
    processed_results = valid_results + invalid_results

    if not args.skip_db and processed_results:
        db_entries = [
            (
                r.pkg_id,
                r.source_path,
                r.status.value,
                "" if r.status == PackageStatus.VALID else r.reason,
            )
            for r in processed_results
        ]
        db.record_results(db_entries, log_name=log_path.name, pkg_type=config.pkg_type)

    if args.destination and processed_results:
        destination_path = Path(args.destination)
        logger.info(f"\nMoving packages to destination: {destination_path}")
        move_subfolders = config.category_subfolders - {"Data"}
        for res in sorted(valid_results, key=lambda r: r.pkg_id):
            for src in discovered_packages[res.pkg_id]:
                move_local_pkg(Path(src), destination_path / "_valid", move_subfolders)
        for res in sorted(invalid_results, key=lambda r: r.pkg_id):
            for src in discovered_packages[res.pkg_id]:
                move_local_pkg(Path(src), destination_path / "_validation_failed", move_subfolders)

    all_parents = {Path(paths[0]).parent for paths in discovered_packages.values()}
    for parent in sorted(all_parents):
        mv_issues.delete_empty_dir(parent)

    if args.move and processed_results:
        reconcile_preservica_folders(
            processed_results=processed_results,
            target_deletion_uuid=args.move.strip(),
            target_parent_uuid=parent_uuid,
            target_folder_label=config.target_folder_label,
            credentials=args.credentials,
            logger=logger,
            ingest_monitors=ingest_monitors,
        )

    write_validation_summary(
        results=results,
        batch_name=batch_name,
        target_folder_label=config.target_folder_label,
        pkg_type_label=config.pkg_type,
        icacheck=args.icacheck,
        opex_dir=config.opex_dir,
        logger=logger,
        list_logger=list_logger,
    )
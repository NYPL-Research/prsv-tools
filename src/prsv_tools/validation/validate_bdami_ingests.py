import os
from pathlib import Path

from prsv_tools.validation.validation_core import (
    AMI_ALLOWED_MISSING_FROM_PRSV,
    AMI_TRANSCODE_PAIRS,
    DEFAULT_IGNORED_FILES,
    ValidatorConfig,
    is_acceptable_ami_json_diff,
    parse_validation_args,
    run_validation_cli,
)

BDAMI_UUID_PROD = "3e70b062-6e58-4dcd-84e8-e24194f3467d"
BDAMI_UUID_TEST = "ec66e1e0-ac76-4c1a-a90f-417f82f9cfab"
BDAMI_OPEX_DIR = Path("/Users/emileebuytkins/VM/pvm25/ifs/preservica/production/source/opex_BDAMI/")


def is_bdami_pkg_dir(path: Path) -> bool:
    """Detects BDAMI package directories by BagIt structure (manifest-md5.txt + data/)."""
    return (path / "manifest-md5.txt").is_file() and (path / "data").is_dir()


BDAMI_CONFIG = ValidatorConfig(
    pkg_type="BDAMI",
    target_folder_label="BDAMI",
    prod_parent_uuid=BDAMI_UUID_PROD,
    test_parent_uuid=BDAMI_UUID_TEST,
    is_pkg_dir=is_bdami_pkg_dir,
    required_reps=(),  # Set to ("Preservation",) or ("Access", "Preservation") if BDAMI enforces specific reps
    transcode_pairs=AMI_TRANSCODE_PAIRS,
    ignored_files=DEFAULT_IGNORED_FILES,
    allowed_missing_from_prsv=AMI_ALLOWED_MISSING_FROM_PRSV,
    opex_dir=BDAMI_OPEX_DIR,
    json_diff_evaluator=is_acceptable_ami_json_diff,
)


def main():
    args = parse_validation_args(description="Validate BDAMI packages against Preservica.")
    run_validation_cli(BDAMI_CONFIG, args=args)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nForce quitting.")
        os._exit(1)
import os
from pathlib import Path

import prsv_tools.manage.prsv_move as prsv_move
from prsv_tools.validation.validation_core import (
    AMI_ALLOWED_MISSING_FROM_PRSV,
    AMI_TRANSCODE_PAIRS,
    DEFAULT_IGNORED_FILES,
    ValidatorConfig,
    is_acceptable_ami_json_diff,
    parse_validation_args,
    run_validation_cli,
)
# Re-exported so `move_ami_linted_issues.py` continues working without edits
from prsv_tools.utility.api import get_auth_token, get_uuids_for_title  # noqa: F401

AMI_OPEX_DIR = Path("/Users/emileebuytkins/VM/pvm25/ifs/preservica/production/source/opex_AMI/")


def is_ami_pkg_dir(path: Path) -> bool:
    """Matches 6-digit numeric AMI container directories (e.g. '423054')."""
    return len(path.name) == 6 and path.name.isdigit()


AMI_CONFIG = ValidatorConfig(
    pkg_type="AMI",
    target_folder_label="DigAMI",
    prod_parent_uuid=prsv_move.AMI_UUID,
    test_parent_uuid=prsv_move.AMI_TEST,
    is_pkg_dir=is_ami_pkg_dir,
    required_reps=("Access", "Preservation"),
    transcode_pairs=AMI_TRANSCODE_PAIRS,
    ignored_files=DEFAULT_IGNORED_FILES,
    allowed_missing_from_prsv=AMI_ALLOWED_MISSING_FROM_PRSV,
    opex_dir=AMI_OPEX_DIR,
    json_diff_evaluator=is_acceptable_ami_json_diff,
)


def main():
    args = parse_validation_args(description="Validate AMI packages against Preservica.")
    run_validation_cli(AMI_CONFIG, args=args)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nForce quitting.")
        os._exit(1)
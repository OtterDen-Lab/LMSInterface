"""Deprecated compatibility module.

The helper logic now lives in topic modules (``cleanup``, ``downloads``,
``quiz_reports``) and the CLI in ``lms_interface.cli``. Old imports keep working
for one release.
"""

from lms_interface.cleanup import (  # noqa: F401
    _parse_canvas_datetime,
    cleanup_missing_by_due_date,
    delete_empty_folders,
    deprecate_assignment,
)
from lms_interface.cli import main  # noqa: F401
from lms_interface.downloads import (  # noqa: F401
    download_all_feedback,
    download_assignment_submissions,
)
from lms_interface.quiz_reports import get_quiz_results  # noqa: F401

if __name__ == "__main__":
    raise SystemExit(main())

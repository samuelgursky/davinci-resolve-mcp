"""A temporary analysis folder whose database is closed before the folder is removed."""
import contextlib
import tempfile

from src.utils import timeline_brain_db


@contextlib.contextmanager
def analysis_folder():
    with tempfile.TemporaryDirectory() as root:
        try:
            yield root
        finally:
            timeline_brain_db.close_all()  # Windows cannot delete an open file

import os
import tempfile

# Uploaded files are stored on disk: keep test blobs out of the repository.
os.environ.setdefault("FILE_MANAGER_BLOB_DIR", tempfile.mkdtemp(prefix="fm-blobs-"))
# The readable tree is rebuilt by a background task; tests drive it directly (test_file_tree_mirror.py).
os.environ.setdefault("FILE_MANAGER_MIRROR_ENABLED", "false")

"""Process ownership shared by workers using the same BlueMap config directory."""

import errno
import os

from django.conf import settings

if os.name == "nt":
    import msvcrt
else:
    import fcntl


class RenderJobLock:
    def __init__(self, job_id):
        self.path = settings.BLUEMAP_CONFIG_DIR / ".render-job-locks" / f"job-{job_id}.lock"
        self.file = None

    def acquire(self):
        if self.file is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        try:
            if os.name == "nt":
                # Windows permits locking a byte beyond EOF; the lock file stays empty.
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                return False
            raise
        self.file = handle
        return True

    def close(self):
        if self.file is None:
            return
        try:
            if os.name == "nt":
                self.file.seek(0)
                msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(self.file.fileno(), fcntl.LOCK_UN)
        finally:
            self.file.close()
            self.file = None

    def inherited_fds(self):
        # A surviving Linux child must keep the ownership lock if its worker crashes.
        return (self.file.fileno(),) if os.name == "posix" and self.file is not None else ()


class RenderExecutionLock(RenderJobLock):
    """Different jobs must never mutate the same Render's runtime concurrently."""

    def __init__(self, render_id):
        super().__init__(render_id)
        self.path = self.path.with_name(f"render-{render_id}.lock")

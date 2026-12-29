"""Errors used by the Synex Immutable command line interface."""


class SynexError(Exception):
    """Expected operational error that can be shown without a traceback."""


class ArchitectureError(SynexError):
    """The running system does not satisfy the immutable layout contract."""


class UsageError(SynexError):
    """A valid command cannot be performed with the supplied arguments."""


class ExternalCommandError(SynexError):
    """An external system command returned a non-zero status."""

    def __init__(self, argv, returncode, stderr="", stdout=""):
        self.argv = tuple(argv)
        self.returncode = returncode
        self.stderr = (stderr or "").strip()
        self.stdout = (stdout or "").strip()
        command = " ".join(self.argv)
        details = f"command failed: {command} (exit status {returncode})"
        if self.stderr:
            details += f": {self.stderr}"
        super().__init__(details)


class MountCleanupError(SynexError):
    """A temporary mount could not be unmounted safely."""

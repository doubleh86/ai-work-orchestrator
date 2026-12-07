"""Git error and local command budget without loading the adapter."""


class GitError(RuntimeError):
    pass


class GitPreCommitRejected(GitError):
    """A pre-commit hook rejected the staged changes and reported a diagnostic."""


LOCAL_GIT_TIMEOUT_SECONDS = 30

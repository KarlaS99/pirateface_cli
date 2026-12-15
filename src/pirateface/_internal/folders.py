"""The author--model folder convention: both the Hugging Face cache (models--<author>--<model>) and
pf's own seed folders (<author>--<model>) encode a repo as author--model."""


def repo_folder(repo):
    """The author--model folder name for a repo (the HF cache and the seed folder's shared naming)."""
    return repo.replace("/", "--")


def folder_repo(folder):
    """The author/model repo an HF cache folder name (models--<author>--<model>) names. The models-- prefix is
    stripped first, then only the first -- is a separator (so an author named "models" parses correctly)."""
    return folder.removeprefix("models--").replace("--", "/", 1)


def packing_name(repo, revision):
    """The torrent root name for a repo@revision pack: <org>--<repo>@<commit_12>.

    commit_12 is the first 12 lowercase hex chars of the 40-character commit id. A repo without a namespace
    (no "/") keeps its bare repo name, still with the commit suffix.
    """
    head, _, name = repo.rpartition("/")
    short = revision.lower()[:12]
    return f"{head}--{name}@{short}" if head else f"{name}@{short}"

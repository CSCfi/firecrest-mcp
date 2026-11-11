"""Tests of the tools with a mock client: that every tool checks its arguments, and
the behaviour of submit, read_file and chgrp.
"""

import inspect
import io
import os
import tarfile
from pathlib import Path
from unittest.mock import create_autospec

import pytest
from fastmcp.exceptions import ToolError
from firecrest.v2 import Firecrest

from firecrest_mcp.tools.compute import FirecrestComputeToolsMixin
from firecrest_mcp.tools.filesystem import FirecrestFilesystemToolsMixin

# Allowed and denied by the default CONFIG in conftest.py.
ALLOWED = "/scratch/project_1/x"
DENIED = "/etc/x"
ALLOWED_LOCAL = "data/x"
DENIED_LOCAL = "x"

# Each tool with its remote path arguments, local path arguments and its other
# arguments (besides system_name). Every path argument must be checked.
TOOL_CALLS = [
    ("list_files", ["path"], [], {}),
    ("read_file", ["path"], [], {}),
    ("checksum", ["path"], [], {}),
    ("chmod", ["path"], [], {"mode": "700"}),
    ("chgrp", ["path"], [], {"group": "project_1"}),
    ("stat", ["path"], [], {}),
    ("symlink", ["source_path", "link_path"], [], {}),
    ("mkdir", ["path"], [], {}),
    ("mv", ["source_path", "target_path"], [], {}),
    ("compress", ["source_path", "target_path"], [], {}),
    ("extract", ["source_path", "target_path"], [], {}),
    ("cp", ["source_path", "target_path"], [], {}),
    ("rm", ["path"], [], {}),
    ("upload", ["directory"], ["local_file"], {"filename": "f"}),
    ("download", ["source_path"], ["target_path"], {}),
    ("submit", ["working_dir", "script_remote_path"], [], {}),
    ("submit", ["working_dir"], ["script_local_path"], {}),
    # pull extracts into a directory, so its allowed target is "data" (a directory),
    # not ALLOWED_LOCAL (a file).
    ("pull", ["source_path"], ["target_path"], {"target_path": "data"}),
    # Likewise push uploads a directory.
    ("push", ["target_path"], ["source_path"], {"source_path": "data"}),
]

# Tools with an account argument, which defaults to default_account.
ACCOUNT_TOOLS = [
    (name, remote, local, other)
    for name, remote, local, other in TOOL_CALLS
    if name
    in {"mv", "compress", "extract", "cp", "rm", "upload", "download", "pull", "push"}
]

# The client method a tool calls, where it differs from the tool's name.
CLIENT_METHODS = {
    "read_file": "view",
    "chgrp": "chown",
    "pull": "compress",
    "push": "upload",
}


def tool_call(name, *args):
    """Return the entry of TOOL_CALLS for a tool, with the given arguments."""
    return next(c for c in TOOL_CALLS if c[0] == name and set(args) <= {*c[1], *c[2]})


# The tools with a mock FirecREST client, so no real system is contacted. The mock
# has the client's signatures, so a call with a wrong argument name fails.
class Tools(FirecrestFilesystemToolsMixin, FirecrestComputeToolsMixin):
    def __init__(self):
        self.client = create_autospec(Firecrest, instance=True)
        self.client.view.return_value = "#!/bin/bash\n"
        self.client.download.side_effect = fake_download({"d/f": "data"})


def write_archive(path, files=None, entries=()):
    """Write a gzipped tar archive with the given files (name: text) and raw
    TarInfo entries."""
    with tarfile.open(path, "w:gz") as tar:
        for name, text in (files or {}).items():
            info = tarfile.TarInfo(name)
            info.size = len(text.encode())
            tar.addfile(info, io.BytesIO(text.encode()))
        for info in entries:
            tar.addfile(info)


def fake_download(files=None, entries=()):
    """Return a side effect for the client's download that writes an archive to the
    target path, as the archive of pull's remote directory would be downloaded."""

    def download(*args, target_path, **kwargs):
        write_archive(target_path, files, entries)

    return download


@pytest.fixture
def tools(config, tmp_path):
    """Tools with the default config and an allowed local job script."""
    config()
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "x").write_text("#!/bin/bash\n")
    return Tools()


def call(tools, name, remote_args, local_args, other_args, **overrides):
    kwargs = (
        dict.fromkeys(remote_args, ALLOWED)
        | dict.fromkeys(local_args, ALLOWED_LOCAL)
        | other_args
        | overrides
    )
    return getattr(tools, name)("lumi", **kwargs)


def client_method(tools, name):
    """Return the client method a tool calls, which differs for some tools."""
    return getattr(tools.client, CLIENT_METHODS.get(name, name))


def client_args(tools, method):
    """Return the arguments of the last call to a client method by parameter name,
    with defaults filled in."""
    call = getattr(tools.client, method).call_args
    bound = inspect.signature(getattr(Firecrest, method)).bind(
        None, *call.args, **call.kwargs
    )
    bound.apply_defaults()
    return bound.arguments


def ids(calls):
    return [f"{c[0]}-{'-'.join(c[1] + c[2])}" for c in calls]


@pytest.mark.parametrize(
    ("name", "remote_args", "local_args", "other_args"), TOOL_CALLS, ids=ids(TOOL_CALLS)
)
def test_tool_with_allowed_arguments_calls_client(
    tools, name, remote_args, local_args, other_args
):
    """Each tool calls the client when its arguments are allowed."""
    call(tools, name, remote_args, local_args, other_args)
    client_method(tools, name).assert_called_once()


@pytest.mark.parametrize(
    ("name", "remote_args", "local_args", "other_args", "denied"),
    [
        pytest.param(name, remote, local, other, {arg: value}, id=f"{name}-{arg}")
        for name, remote, local, other in TOOL_CALLS
        for args, value in [(remote, DENIED), (local, DENIED_LOCAL)]
        for arg in args
    ]
    + [
        pytest.param(name, remote, local, other, {"account": "x"}, id=f"{name}-account")
        for name, remote, local, other in ACCOUNT_TOOLS + [tool_call("submit")]
    ]
    + [
        pytest.param(*tool_call("chgrp"), {"group": "other"}, id="chgrp-group"),
        pytest.param(*tool_call("submit"), {"partition": "x"}, id="submit-partition"),
        pytest.param(
            *tool_call("submit"), {"reservation": "x"}, id="submit-reservation"
        ),
    ],
)
def test_tool_with_denied_argument_does_not_call_client(
    tools, name, remote_args, local_args, other_args, denied
):
    """Any denied argument stops the tool before it calls the client."""
    with pytest.raises(ToolError, match="is not in"):
        call(tools, name, remote_args, local_args, other_args, **denied)
    client_method(tools, name).assert_not_called()


@pytest.mark.parametrize(
    ("name", "remote_args", "local_args", "other_args"),
    ACCOUNT_TOOLS,
    ids=ids(ACCOUNT_TOOLS),
)
def test_tool_uses_default_account(tools, name, remote_args, local_args, other_args):
    """A tool called without an account passes the default account as the client's
    account argument."""
    call(tools, name, remote_args, local_args, other_args)
    assert client_args(tools, CLIENT_METHODS.get(name, name))["account"] == "project_1"


def test_upload_filename_cannot_escape_directory(tools):
    """A filename with '..' cannot move an upload out of its directory."""
    with pytest.raises(ToolError):
        tools.upload("lumi", "data/x", "/scratch/project_1", "../project_2/f")
    tools.client.upload.assert_not_called()


def submit(tools, script, **kwargs):
    """Submit a script and return the arguments the client got, by name."""
    tools.submit("lumi", kwargs.pop("working_dir", None), script_str=script, **kwargs)
    return client_args(tools, "submit")


@pytest.mark.parametrize(
    ("script", "options"),
    [
        # Without a working directory or remote script, a job is not blocked, and it
        # gets the default account and partition.
        ("#!/bin/bash", ("project_1", "small", None)),
        # Options set in the script are checked and left to the script.
        ("#SBATCH -A project_2 -p debug --reservation training", (None, None, None)),
    ],
)
def test_submit_options(tools, script, options):
    """The client gets the job's account, partition and reservation."""
    args = submit(tools, script)
    assert (args["account"], args["partition"], args["reservation"]) == options


@pytest.mark.parametrize(
    ("script", "kwargs", "error"),
    [
        ("#SBATCH -A project_3", {}, "Account 'project_3' is not in"),
        ("#SBATCH -p standard", {}, "Partition 'standard' is not in"),
        ("#SBATCH -p small,standard", {}, "Partition 'standard' is not in"),
        ("#SBATCH --reservation=other", {}, "Reservation 'other' is not in"),
        ("#SBATCH --chdir=/etc", {}, "Remote path '/etc' is not in"),
        ("#SBATCH -o /etc/out", {}, "Remote path '/etc/out' is not in"),
        ("#SBATCH -e ../project_2/err", {}, "must not contain '..'"),
        # A directive the parser can't read stops the job.
        ("#SBATCH -A", {}, "Job script: "),
        # Environment variables that set Slurm options, in any letter case.
        ("", {"env_vars": {"SBATCH_ACCOUNT": "x"}}, "could change job options"),
        ("", {"env_vars": {"slurm_partition": "x"}}, "could change job options"),
        # An empty argument is not left to FirecREST's or Slurm's default.
        ("", {"account": ""}, "is not in"),
        ("", {"partition": ""}, "is not in"),
        ("", {"reservation": ""}, "is not in"),
    ],
)
def test_submit_denied(tools, script, kwargs, error):
    """Denied directives, arguments and environment variables, and unreadable
    directives, stop the job."""
    with pytest.raises(ToolError, match=error):
        submit(
            tools,
            f"#!/bin/bash\n{script}\n",
            working_dir="/scratch/project_1",
            **kwargs,
        )
    tools.client.submit.assert_not_called()


def test_submit_relative_output(tools):
    """Relative output paths are resolved against the working directory."""
    submit(tools, "#SBATCH -o out\n", working_dir="/scratch/project_1")
    with pytest.raises(ToolError, match="needs a working directory"):
        submit(tools, "#SBATCH -o out\n")
    with pytest.raises(ToolError, match="is not in"):
        submit(tools, "#SBATCH -D /etc\n#SBATCH -o out\n")


def test_submit_remote_script_checked(tools):
    """A remote script is read and its directives are checked."""
    tools.client.view.return_value = "#SBATCH -A project_3\n"
    with pytest.raises(ToolError, match="Account 'project_3'"):
        tools.submit("lumi", None, script_remote_path=ALLOWED)
    tools.client.submit.assert_not_called()


def test_submit_sends_checked_script(tools):
    """The script that was checked is submitted as a string."""
    tools.submit("lumi", None, script_local_path=ALLOWED_LOCAL)
    args = client_args(tools, "submit")
    assert args["script_str"] == "#!/bin/bash\n"
    assert args["script_local_path"] is None
    assert args["script_remote_path"] is None


def test_submit_needs_exactly_one_script(tools):
    """Exactly one of the three script arguments must be given."""
    with pytest.raises(ToolError, match="Exactly one"):
        tools.submit("lumi", None)
    with pytest.raises(ToolError, match="Exactly one"):
        tools.submit("lumi", None, script_str="x", script_local_path=ALLOWED_LOCAL)
    tools.client.submit.assert_not_called()


def test_submit_without_default_partition(config):
    """Without default_partition, a partition must be given somewhere."""
    config('[lumi]\naccounts = ["p"]\ndefault_account = "p"\npartitions = ["small"]\n')
    tools = Tools()
    with pytest.raises(ToolError, match="No partition given"):
        tools.submit("lumi", None, script_str="#!/bin/bash")
    tools.submit("lumi", None, script_str="#SBATCH -p small")
    tools.client.submit.assert_called_once()


def test_submit_paths_use_lumi_alias(tools):
    """The /project alias also applies to paths in #SBATCH directives."""
    submit(tools, "#SBATCH -D /project/project_1\n#SBATCH -o out\n")
    tools.client.submit.assert_called_once()


@pytest.mark.parametrize(
    ("kwargs", "method", "expected"),
    [
        ({}, "view", "all"),
        ({"first_lines": 2}, "head", "first"),
        ({"last_lines": 2}, "tail", "last"),
    ],
)
def test_read_file(tools, kwargs, method, expected):
    """read_file reads the whole file, or its first or last lines, as text."""
    tools.client.view.return_value = "all"
    tools.client.head.return_value = {"content": "first", "startPosition": 0}
    tools.client.tail.return_value = {"content": "last", "startPosition": 0}
    assert tools.read_file("lumi", ALLOWED, **kwargs) == expected
    getattr(tools.client, method).assert_called_once()


def test_read_file_first_and_last_lines(tools):
    """Asking for both the first and the last lines is an error."""
    with pytest.raises(ToolError, match="at most one"):
        tools.read_file("lumi", ALLOWED, first_lines=1, last_lines=1)
    assert not tools.client.method_calls


def test_chgrp_keeps_owner(tools):
    """chgrp changes only the group: an empty owner leaves the owner as it is."""
    tools.chgrp("lumi", ALLOWED, "project_1")
    tools.client.chown.assert_called_once_with(
        "lumi", path=ALLOWED, owner="", group="project_1"
    )


@pytest.mark.parametrize("mode", ["u+x", "700'; rm -rf ~; '", "7000a", "75", ""])
def test_chmod_mode_must_be_numeric(tools, mode):
    """Only an octal mode is passed on, as FirecREST doesn't escape it."""
    with pytest.raises(ToolError, match="is not a numeric mode"):
        tools.chmod("lumi", ALLOWED, mode)
    tools.client.chmod.assert_not_called()


def test_pull_extracts_directory(tools):
    """pull extracts the downloaded archive into the target directory, removes the
    local archive and returns the target's contents."""
    tools.client.download.side_effect = fake_download({"d/f": "data", "d/e/g": "g"})
    assert tools.pull("lumi", ALLOWED, "data") == sorted(
        p.name for p in Path("data").iterdir()
    )
    assert Path("data/d/f").read_text() == "data"
    assert Path("data/d/e/g").read_text() == "g"
    assert not list(Path("data").glob(".fc_pull_*"))


def test_pull_archive_is_inside_source(tools):
    """The remote archive is written inside the source directory, so the remote
    path check covers it, and the same archive is downloaded and then removed."""
    tools.pull("lumi", ALLOWED, "data")
    archive = client_args(tools, "compress")["target_path"]
    assert archive.startswith(f"{ALLOWED}/.fc_pull_")
    assert archive.endswith(".tar.gz")
    assert client_args(tools, "compress")["source_path"] == ALLOWED
    assert client_args(tools, "download")["source_path"] == archive
    assert client_args(tools, "rm")["path"] == archive


def test_pull_archive_names_are_unique(tools):
    """Each pull uses a new remote archive name, so pulls don't overwrite each
    other's archives or an existing file."""
    tools.pull("lumi", ALLOWED, "data")
    first = client_args(tools, "compress")["target_path"]
    tools.pull("lumi", ALLOWED, "data")
    assert client_args(tools, "compress")["target_path"] != first


@pytest.mark.parametrize("failing", ["compress", "download"])
def test_pull_removes_remote_archive_on_failure(tools, failing):
    """The remote archive is removed even if compressing or downloading fails, and
    the error is not hidden."""
    getattr(tools.client, failing).side_effect = RuntimeError("failed")
    with pytest.raises(RuntimeError, match="failed"):
        tools.pull("lumi", ALLOWED, "data")
    tools.client.rm.assert_called_once()


def unsafe_entries():
    escape = tarfile.TarInfo("../escape")
    link = tarfile.TarInfo("link")
    link.type = tarfile.SYMTYPE
    link.linkname = "/etc/passwd"
    up_link = tarfile.TarInfo("up")
    up_link.type = tarfile.SYMTYPE
    up_link.linkname = "../.."
    return {"escape": escape, "link": link, "up": up_link}


@pytest.mark.parametrize("entry", unsafe_entries().keys())
def test_pull_rejects_unsafe_archive(tools, entry):
    """An archive entry that would be written or point outside the target directory
    stops the extraction, and the local archive is still removed."""
    tools.client.download.side_effect = fake_download(entries=[unsafe_entries()[entry]])
    with pytest.raises(tarfile.FilterError):
        tools.pull("lumi", ALLOWED, "data")
    assert not Path("escape").exists()
    assert not list(Path("data").glob(".fc_pull_*"))


def test_pull_keeps_absolute_entries_inside_target(tools):
    """An absolute entry name is extracted below the target directory, not at its
    absolute path."""
    tools.client.download.side_effect = fake_download({"/tmp/absolute": "x"})
    tools.pull("lumi", ALLOWED, "data")
    assert Path("data/tmp/absolute").read_text() == "x"


@pytest.fixture
def uploaded(tools):
    """Record the member names of each archive that push uploads, and the archive's
    local path, before the archive is removed."""
    archives = []

    def upload(*args, local_file, **kwargs):
        with tarfile.open(local_file) as tar:
            archives.append((local_file, sorted(tar.getnames())))

    tools.client.upload.side_effect = upload
    return archives


def test_push_uploads_directory_contents(tools, uploaded):
    """push uploads the directory's files and subdirectories, named relative to it,
    returns their names and removes the local archive."""
    Path("data/src/sub").mkdir(parents=True)
    Path("data/src/a").write_text("a")
    Path("data/src/sub/b").write_text("b")
    assert sorted(tools.push("lumi", "data/src", ALLOWED)) == ["a", "sub", "sub/b"]
    [(archive, names)] = uploaded
    assert names == ["a", "sub", "sub/b"]
    assert not Path(archive).exists()


def test_push_remote_calls(tools, uploaded):
    """The target directory is created, and the archive is uploaded into it,
    extracted there and then removed."""
    Path("data/src").mkdir()
    tools.push("lumi", "data/src", ALLOWED)
    assert [c[0] for c in tools.client.method_calls] == [
        "mkdir",
        "upload",
        "extract",
        "rm",
    ]
    assert client_args(tools, "mkdir")["path"] == ALLOWED
    assert client_args(tools, "mkdir")["create_parents"]
    upload = client_args(tools, "upload")
    assert upload["directory"] == ALLOWED
    assert upload["filename"].startswith(".fc_push_")
    archive = f"{ALLOWED}/{upload['filename']}"
    assert client_args(tools, "extract")["source_path"] == archive
    assert client_args(tools, "extract")["target_path"] == ALLOWED
    assert client_args(tools, "rm")["path"] == archive


def test_push_leaves_out_links_and_special_files(tools, uploaded):
    """Symbolic links are left out, not followed, and so are special files."""
    Path("data/src/dir").mkdir(parents=True)
    Path("data/src/f").write_text("f")
    Path("data/src/file_link").symlink_to("/etc/passwd")
    Path("data/src/dir_link").symlink_to("..", target_is_directory=True)
    os.mkfifo("data/src/fifo")
    assert sorted(tools.push("lumi", "data/src", ALLOWED)) == ["dir", "f"]
    assert uploaded[0][1] == ["dir", "f"]


@pytest.mark.parametrize("protected", [".git/config", ".claude", "token"])
def test_push_stops_at_protected_path(config, monkeypatch, protected):
    """A protected local path or the token file inside the source directory stops
    push before it calls the client."""
    config(
        'local_paths = ["."]\n[lumi]\nremote_paths = ["/scratch/project_1"]\n'
        'accounts = ["project_1"]\ndefault_account = "project_1"\n'
    )
    monkeypatch.setenv("FIRECREST_TOKEN_PATH", str(Path("token").resolve()))
    Path("f").write_text("f")
    Path(protected).parent.mkdir(exist_ok=True)
    Path(protected).write_text("x")
    tools = Tools()
    with pytest.raises(ToolError, match="is protected"):
        tools.push("lumi", ".", ALLOWED)
    assert not tools.client.method_calls


def test_push_source_must_be_directory(tools):
    """A source that isn't a directory stops push before it calls the client."""
    with pytest.raises(ToolError, match="is not a directory"):
        tools.push("lumi", ALLOWED_LOCAL, ALLOWED)
    assert not tools.client.method_calls


def test_push_keeps_archive_if_upload_fails(tools):
    """If the upload fails, there is no remote archive to remove, so the upload's
    error is raised as it is."""
    Path("data/src").mkdir()
    tools.client.upload.side_effect = RuntimeError("failed")
    with pytest.raises(RuntimeError, match="failed"):
        tools.push("lumi", "data/src", ALLOWED)
    tools.client.rm.assert_not_called()


def test_push_removes_remote_archive_if_extract_fails(tools, uploaded):
    """If the extraction fails, the uploaded archive is still removed and the error
    is not hidden."""
    Path("data/src").mkdir()
    tools.client.extract.side_effect = RuntimeError("failed")
    with pytest.raises(RuntimeError, match="failed"):
        tools.push("lumi", "data/src", ALLOWED)
    tools.client.rm.assert_called_once()

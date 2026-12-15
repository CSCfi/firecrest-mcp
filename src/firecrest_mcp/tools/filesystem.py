"""Tools for files on the system, and for uploading and downloading them."""

import contextlib
import os
import pathlib
import posixpath
import re
import tarfile
import tempfile
import uuid
from collections.abc import Generator
from stat import S_ISDIR
from typing import Annotated

from fastmcp.exceptions import ToolError
from fastmcp.tools import tool
from firecrest.v2 import Firecrest

from firecrest_mcp.config import is_protected_local_path, load_config
from firecrest_mcp.tools.params import (
    Blocking,
    Compression,
    RemotePath,
    SystemName,
    Timeout,
    TransferAccount,
)


def contents_filter(source_path: str, pulled: list[str], skipped: list[str]):
    """Return a tarfile extraction filter for an archive that FirecREST's compress
    made of source_path. Its entries start with the directory's name, which the
    filter removes, so the contents are extracted without the directory itself. An
    entry whose path is protected or already exists in the destination is left out,
    so local files are never overwritten, and its path is added to skipped. The
    other entries are checked with tarfile's "data" filter, and their paths are added
    to pulled."""
    top = posixpath.basename(posixpath.normpath(source_path))
    prefix = top + "/"

    def strip_top(member: tarfile.TarInfo, dest: str) -> tarfile.TarInfo | None:
        if member.name.rstrip("/") == top:
            return None
        member = member.replace(name=member.name.removeprefix(prefix), deep=False)
        # A hard link's target is another entry of the archive.
        if member.islnk():
            member = member.replace(
                linkname=member.linkname.removeprefix(prefix), deep=False
            )
            # Tar extraction goes in order real files then links
            # so we can check if the link target is in pulled
            # to see if it is safe to pull the link.
            if member.linkname not in pulled:
                skipped.append(member.name)
                return None
        local = os.path.join(dest, member.name)
        # The destination being allowed doesn't make everything in it allowed: a
        # new file in .git, such as a hook, would run commands.
        if is_protected_local_path(local):
            skipped.append(member.name)
            return None
        # lexists, as tarfile would write a file through a dangling symbolic link.
        if os.path.lexists(local):
            # An existing directory is no conflict: the entries in it are checked
            # on their own.
            if not (member.isdir() and os.path.isdir(local)):
                skipped.append(member.name)
            return None
        try:
            member = tarfile.data_filter(member, dest)
        except tarfile.FilterError:
            skipped.append(member.name)
            return None
        pulled.append(member.name)
        return member

    return strip_top


class FirecrestFilesystemToolsMixin:
    client: Firecrest

    def _use_direct_transfer_limit(self, system_name: str) -> None:
        """Set the size under which pyfirecrest uploads or downloads a file in one
        request to the system's limit for that.

        pyfirecrest's own limit is 1 MiB, while a system's FirecREST may allow more.
        The limit stays unchanged if the system isn't in the list of systems.
        """
        for system in self.client.systems():
            if system["name"] == system_name:
                limit = system["dataOperation"]["max_ops_file_size"]
                self.client.MAX_DIRECT_UPLOAD_SIZE = limit
                return

    @contextlib.contextmanager
    def _remote_temp_file(
        self, system_name: str, path: str, account: str
    ) -> Generator[None]:
        """Remove the remote file at path when the block ends, however it ends. A
        failed step may have left the file partly written or not created it at all,
        so after a failure an error from the removal is ignored and the step's own
        error is raised."""
        try:
            yield
        except BaseException:
            with contextlib.suppress(Exception):
                self.client.rm(system_name, path=path, account=account)
            raise
        self.client.rm(system_name, path=path, account=account)

    @tool()
    def list_files(
        self,
        system_name: SystemName,
        path: RemotePath,
        show_hidden: Annotated[bool, "show hidden files"] = False,
        recursive: Annotated[bool, "list subdirectories recursively"] = False,
        dereference: Annotated[
            bool, "show the files that symbolic links point to, not the links"
        ] = False,
    ) -> list[dict]:
        """Returns a list of files in a directory."""
        load_config().check_remote_paths(path)
        return self.client.list_files(
            system_name,
            path=path,
            show_hidden=show_hidden,
            recursive=recursive,
            dereference=dereference,
        )

    @tool()
    def read_file(
        self,
        system_name: SystemName,
        path: RemotePath,
        first_lines: Annotated[int | None, "return only the first N lines"] = None,
        last_lines: Annotated[int | None, "return only the last N lines"] = None,
    ) -> str:
        """Read a text file: the whole file, up to the system's max_ops_file_size from
        the systems tool, or only its first or last lines.
        """
        load_config().check_remote_paths(path)
        if first_lines is not None and last_lines is not None:
            raise ToolError("Give at most one of first_lines and last_lines.")
        if first_lines is not None:
            output = self.client.head(system_name, path=path, num_lines=first_lines)
        elif last_lines is not None:
            output = self.client.tail(system_name, path=path, num_lines=last_lines)
        else:
            return self.client.view(system_name, path=path)
        # head and tail also report positions, but only the text is of use here.
        # FirecREST's schema allows a null output.
        return output["content"] if output else ""

    @tool()
    def checksum(self, system_name: SystemName, path: RemotePath) -> dict:
        """Calculate the SHA256 (256-bit) checksum of a specified file."""
        load_config().check_remote_paths(path)
        return self.client.checksum(system_name, path=path)

    @tool()
    def chmod(
        self,
        system_name: SystemName,
        path: RemotePath,
        mode: Annotated[str, "a numeric mode, as for chmod, e.g. 750"],
    ) -> dict:
        """Changes the file mod bits of a given file according to the specified mode."""
        load_config().check_remote_paths(path)
        # FirecREST puts the mode into a shell command without escaping it, so only
        # an octal number is passed on.
        if not re.fullmatch("[0-7]{3,4}", mode):
            raise ToolError(f"Mode {mode!r} is not a numeric mode such as 750.")
        return self.client.chmod(system_name, path=path, mode=mode)

    @tool()
    def chgrp(
        self,
        system_name: SystemName,
        path: RemotePath,
        group: Annotated[str, "the new group, e.g. a project group"],
    ) -> dict:
        """Change the group of a file, e.g. to share it with a project. Its owner is
        not changed.
        """
        config = load_config()
        config.check_remote_paths(path)
        config.check_group(group)
        # An empty owner leaves the owner as it is.
        return self.client.chown(system_name, path=path, owner="", group=group)

    @tool()
    def stat(
        self,
        system_name: SystemName,
        path: RemotePath,
        dereference: Annotated[bool, "follow symbolic links"] = False,
    ) -> dict:
        """Uses the stat linux application to determine the status of a file on the
        system's filesystem. The result follows:
        https://docs.python.org/3/library/os.html#os.stat_result.
        """
        load_config().check_remote_paths(path)
        return self.client.stat(system_name, path=path, dereference=dereference)

    @tool()
    def symlink(
        self,
        system_name: SystemName,
        source_path: Annotated[str, "the absolute path that the link points to"],
        link_path: Annotated[str, "the absolute path of the new link"],
    ) -> dict:
        """Create a symbolic link."""
        load_config().check_remote_paths(source_path, link_path)
        return self.client.symlink(
            system_name, source_path=source_path, link_path=link_path
        )

    @tool()
    def mkdir(
        self,
        system_name: SystemName,
        path: RemotePath,
        create_parents: Annotated[bool, "create missing parent directories"] = False,
    ) -> dict:
        """Create a directory."""
        load_config().check_remote_paths(path)
        return self.client.mkdir(system_name, path=path, create_parents=create_parents)

    @tool()
    def mv(
        self,
        system_name: SystemName,
        source_path: RemotePath,
        target_path: RemotePath,
        account: TransferAccount = None,
        blocking: Blocking = True,
        timeout: Timeout = None,
    ) -> dict:
        """Move or rename a file, directory or symlink from source_path to target_path.
        The move runs in a transfer job, and the tool returns the job's information.
        Unless blocking is false, the tool call doesn't finish until the job has
        succeeded, including the job's time in the Slurm queue. If blocking is false,
        the call finishes as soon as the job is submitted.
        """
        account = load_config().checked_transfer(account, source_path, target_path)
        return self.client.mv(
            system_name,
            source_path=source_path,
            target_path=target_path,
            account=account,
            blocking=blocking,
            timeout=timeout,
        )

    @tool()
    def compress(
        self,
        system_name: SystemName,
        source_path: Annotated[str, "the absolute path of the file or directory"],
        target_path: Annotated[str, "the absolute path of the new archive"],
        dereference: Annotated[bool, "follow symbolic links"] = False,
        compression: Compression = "gzip",
        account: TransferAccount = None,
    ) -> None:
        """Compress a directory or file. FirecREST compresses it directly, or in a
        transfer job if that takes longer than the time limit that the systems tool
        shows as ssh.timeout.commandExecution. The tool call doesn't finish until the
        archive is complete, including a transfer job's time in the Slurm queue.
        """
        account = load_config().checked_transfer(account, source_path, target_path)
        # match_pattern is left out: FirecREST puts it into a shell command without
        # escaping it.
        # pyfirecrest 3.10.0 starts the transfer job only when the direct request
        # returns 408. FirecREST 2.6.0 and later return 504, so on those versions a
        # compression over the time limit fails instead. pyfirecrest's commit 031566d
        # accepts both, and tests/test_pyfirecrest_timeout.py fails once a release
        # with it is installed.
        self.client.compress(
            system_name,
            source_path=source_path,
            target_path=target_path,
            dereference=dereference,
            compression=compression,
            account=account,
            # If the direct request times out, pyfirecrest starts a transfer job but
            # returns None instead of the job. Without waiting, the agent couldn't
            # follow the job.
            blocking=True,
        )

    @tool()
    def extract(
        self,
        system_name: SystemName,
        source_path: Annotated[str, "the absolute path of the archive"],
        target_path: Annotated[str, "the absolute path of the target directory"],
        compression: Compression = "gzip",
        account: TransferAccount = None,
    ) -> None:
        """Extract a compressed archive. FirecREST extracts it directly, or in a
        transfer job if that takes longer than the time limit that the systems tool
        shows as ssh.timeout.commandExecution. The tool call doesn't finish until the
        files are extracted, including a transfer job's time in the Slurm queue.
        """
        account = load_config().checked_transfer(account, source_path, target_path)
        # An extraction over the time limit fails on FirecREST 2.6.0 and later, as in
        # compress.
        self.client.extract(
            system_name,
            source_path=source_path,
            target_path=target_path,
            compression=compression,
            account=account,
            # pyfirecrest returns None instead of the transfer job, as in compress.
            blocking=True,
        )

    @tool()
    def cp(
        self,
        system_name: SystemName,
        source_path: RemotePath,
        target_path: RemotePath,
        dereference: Annotated[bool, "follow symbolic links"] = False,
        blocking: Blocking = True,
        account: TransferAccount = None,
        timeout: Timeout = None,
    ) -> dict:
        """Copy a file or a directory with its contents from source_path to target_path,
        replacing an existing target. The copy runs in a transfer job, and the tool
        returns the job's information. Unless blocking is false, the tool call doesn't
        finish until the job has succeeded, including the job's time in the Slurm queue.
        If blocking is false, the call finishes as soon as the job is submitted.
        """
        account = load_config().checked_transfer(account, source_path, target_path)
        return self.client.cp(
            system_name,
            source_path=source_path,
            target_path=target_path,
            dereference=dereference,
            account=account,
            blocking=blocking,
            timeout=timeout,
        )

    @tool()
    def rm(
        self,
        system_name: SystemName,
        path: RemotePath,
        recursive: Annotated[
            bool, "must be true to delete a directory, which deletes everything in it"
        ] = False,
        account: TransferAccount = None,
        blocking: Blocking = True,
        timeout: Timeout = None,
    ) -> dict | None:
        """Delete a file, or a directory with everything in it if recursive is true.
        FirecREST deletes it directly, or in a transfer job if that takes longer than
        the time limit that the systems tool shows as ssh.timeout.commandExecution. The
        tool returns None for a direct delete and the transfer job's information for a
        transfer job. Unless blocking is false, the tool call doesn't finish until a
        transfer job has succeeded, including the job's time in the Slurm queue. If
        blocking is false, the call finishes as soon as the job is submitted.
        """
        account = load_config().checked_transfer(account, path)
        # FirecREST always deletes a directory with everything in it, so a directory
        # needs recursive=True. With dereference=False, a symlink counts as a file,
        # and rm deletes the link, not what it points to.
        file_stat = self.client.stat(system_name, path=path, dereference=False)
        if S_ISDIR(file_stat["mode"]) and not recursive:
            raise ToolError(
                f"{path!r} is a directory. Pass recursive=True to delete it with"
                " everything in it."
            )
        # A delete over the time limit fails on FirecREST 2.6.0 and later, as in
        # compress.
        return self.client.rm(
            system_name,
            path=path,
            account=account,
            blocking=blocking,
            timeout=timeout,
        )

    @tool()
    def upload(
        self,
        system_name: SystemName,
        local_file: Annotated[
            str,
            "the local path of the file, absolute or relative to the server's working"
            " directory",
        ],
        directory: Annotated[str, "the absolute path of the target directory"],
        filename: Annotated[str, "the name of the file in the target directory"],
        account: TransferAccount = None,
    ) -> dict | None:
        """Upload a file to the system and return when it has arrived. A file under
        the system's limit for direct uploads is uploaded in one request and None is
        returned. A larger file is moved by a transfer job, and the job's information
        is returned.
        """
        # FirecREST writes the file at the directory joined with the file name, so that
        # joined path is what is checked. posixpath.join drops the directory if the
        # file name starts with "/", and the directory would then go unchecked. An
        # empty file name would make the directory itself the target.
        if filename == "" or "/" in filename:
            raise ToolError(f"Filename {filename!r} must not be empty or contain '/'.")
        config = load_config()
        real_local_file = config.checked_local_path(local_file)
        account = config.checked_transfer(account, posixpath.join(directory, filename))
        self._use_direct_transfer_limit(system_name)
        transfer = self.client.upload(
            system_name,
            local_file=real_local_file,
            directory=directory,
            filename=filename,
            account=account,
            # With False, pyfirecrest leaves the transfer of a file too large for a
            # direct transfer unfinished. It returns an object to finish it with,
            # which this tool doesn't keep. See "External transfers" in
            # https://pyfirecrest.readthedocs.io/en/latest/tutorial_basic_v2.html
            blocking=True,
        )
        if transfer is None:
            return None
        # Only the job. The transfer directives hold signed URLs, which nothing here
        # uses.
        return transfer.transfer_data["transferJob"]

    @tool()
    def download(
        self,
        system_name: SystemName,
        source_path: RemotePath,
        target_path: Annotated[
            str,
            "the local path to save the file to, absolute or relative to the server's"
            " working directory",
        ],
        account: TransferAccount = None,
    ) -> dict | None:
        """Download a file from the system and return when it has arrived. A file
        under the system's limit for direct downloads is downloaded in one request and
        None is returned. A larger file is moved by a transfer job, and the job's
        information is returned.
        """
        config = load_config()
        real_target_path = config.checked_local_path(target_path)
        account = config.checked_transfer(account, source_path)
        self._use_direct_transfer_limit(system_name)
        transfer = self.client.download(
            system_name,
            source_path=source_path,
            target_path=real_target_path,
            account=account,
            # With False, pyfirecrest leaves the transfer of a file too large for a
            # direct transfer unfinished, as in upload.
            blocking=True,
        )
        if transfer is None:
            return None
        # Only the job. The transfer directives hold a signed URL, which nothing here
        # uses.
        return transfer.transfer_data["transferJob"]

    @tool()
    def pull(
        self,
        system_name: SystemName,
        source_path: Annotated[
            str,
            "the absolute path of the remote directory to download; the temporary"
            " archive is written into its parent directory, so that must be writable",
        ],
        target_path: Annotated[
            str,
            "the local directory to save the contents to, absolute or relative to the"
            " server's working directory; it is created if it doesn't exist",
        ],
        account: TransferAccount = None,
    ) -> dict[str, list[str]]:
        """Download the contents of a remote directory into a local directory. Paths
        that already exist locally are left unchanged, and protected local paths,
        such as .git or the config file, are left out. Returns the downloaded paths
        under "pulled" and the paths left unchanged under "skipped", both relative to
        target_path.
        """
        config = load_config()
        real_target_path = config.checked_local_path(target_path)
        # An archive inside source_path would be compressed into itself, so it is
        # written next to source_path, which must be allowed too.
        name = f".fc_pull_{uuid.uuid4()}.tar.gz"
        parent = posixpath.dirname(posixpath.normpath(source_path))
        arch_remote = posixpath.join(parent, name)
        account = config.checked_transfer(account, source_path, arch_remote)
        if os.path.exists(real_target_path) and not os.path.isdir(real_target_path):
            raise ToolError(f"Local path {target_path!r} is not a directory.")
        source_stat = self.client.stat(system_name, path=source_path, dereference=True)
        if not S_ISDIR(source_stat["mode"]):
            raise ToolError(f"Remote path {source_path!r} is not a directory.")
        self._use_direct_transfer_limit(system_name)

        pulled: list[str] = []
        skipped: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            arch_local = pathlib.Path(tmp, name)
            with self._remote_temp_file(system_name, arch_remote, account):
                self.client.compress(
                    system_name,
                    source_path=source_path,
                    target_path=arch_remote,
                    dereference=False,
                    compression="gzip",
                    account=account,
                    blocking=True,
                )
                self.client.download(
                    system_name,
                    source_path=arch_remote,
                    target_path=str(arch_local),
                    account=account,
                    blocking=True,
                )
            # An empty directory's archive has no entry left to extract, which
            # would create target_path.
            os.makedirs(real_target_path, exist_ok=True)
            with tarfile.open(arch_local) as tar:
                tar.extractall(
                    real_target_path,
                    filter=contents_filter(source_path, pulled, skipped),
                )
        return {"pulled": sorted(pulled), "skipped": sorted(skipped)}

    @tool()
    def push(
        self,
        system_name: SystemName,
        source_path: Annotated[
            str,
            "the local directory to upload, absolute or relative to the server's"
            " working directory",
        ],
        target_path: Annotated[
            str,
            "the absolute path of the remote directory to upload into; the temporary"
            " archive is written into it, so it must be writable",
        ],
        account: TransferAccount = None,
    ) -> dict[str, list[str]]:
        """Upload the contents of a local directory into a remote directory, which is
        created if it doesn't exist. Only regular files and directories are uploaded:
        symbolic links and special files are left out, and so are protected local
        paths, such as .git or the config file. Returns the uploaded paths under
        "uploaded" and the paths that were left out under "skipped", both relative to
        target_path. Overwrites files of the same name in the target.
        """
        config = load_config()
        root = config.checked_local_path(source_path)
        account = config.checked_transfer(account, target_path)

        if not root.is_dir():
            raise ToolError(f"Local path {source_path!r} is not a directory.")
        added = []
        skipped = []

        def keep(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
            # Links are added if the link target is added.
            if info.islnk():
                if info.linkname in added:
                    added.append(info.name)
                    return info
                skipped.append(info.name)
                return None
            # Symbolic links and special files are dropped rather than followed.
            if not (info.isfile() or info.isdir()):
                skipped.append(info.name)
                return None
            # source_path being allowed doesn't make everything in it allowed: it
            # may contain a protected path, such as .git or the token file. Those
            # are left out unread, and a directory's contents with it.
            if is_protected_local_path(root / info.name):
                skipped.append(info.name)
                return None
            added.append(info.name)
            return info

        name = f".fc_push_{uuid.uuid4()}.tar.gz"
        arch_remote = posixpath.join(target_path, name)
        self._use_direct_transfer_limit(system_name)
        with tempfile.TemporaryDirectory() as tmp:
            arch_local = pathlib.Path(tmp, name)
            with tarfile.open(arch_local, "w:gz") as tar:
                for child in sorted(root.iterdir()):
                    tar.add(child, arcname=child.name, filter=keep)

            self.client.mkdir(system_name, path=target_path, create_parents=True)
            with self._remote_temp_file(system_name, arch_remote, account):
                self.client.upload(
                    system_name,
                    local_file=arch_local,
                    directory=target_path,
                    filename=name,
                    account=account,
                    blocking=True,
                )
                self.client.extract(
                    system_name,
                    source_path=arch_remote,
                    target_path=target_path,
                    compression="gzip",
                    account=account,
                    blocking=True,
                )
        return {"uploaded": added, "skipped": skipped}

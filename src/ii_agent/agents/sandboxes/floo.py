"""Floo Sandbox provider implementation.

Pure provider, modeled on :class:`E2BSandbox`: all database persistence is
handled by :class:`SandboxService`.

Uses the ``floo-sandbox`` Python SDK (PyPI, version 0.2.0 read for this
integration). The SDK is synchronous and Modal-shaped
(``App.lookup`` / ``Sandbox.create`` / ``Sandbox.from_id`` / ``exec`` /
``filesystem`` / ``tunnels``), so every SDK call is run with
``asyncio.to_thread`` to fit this module's async interface. The SDK reads
its key from ``FLOO_API_KEY``; this provider bridges the configured Floo
key (``SANDBOX_FLOO_API_KEY``, falling back to ``FLOO_KEY``) into that
variable before creating or connecting a sandbox.
"""

import asyncio
import os
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import IO, Any, AsyncIterator, Dict, List, Literal, Optional

from fastmcp import Client
from floo_sandbox import App as FlooApp
from floo_sandbox import Image as FlooImage
from floo_sandbox import Sandbox as FlooSdkSandbox
from floo_sandbox.types import FileType as FlooFileType

from ii_agent.agents.sandboxes.base import Sandbox
from ii_agent.agents.sandboxes.exceptions import (
    SandboxNotInitializedError,
    SandboxOperationError,
)
from ii_agent.agents.sandboxes.schemas import (
    EXCLUDED_DIRS,
    INLINE_CONTENT_MAX_SIZE,
    INLINE_CONTENT_TOTAL_MAX,
    MAX_FILE_CONTENT_SIZE,
    FileContentResponse,
    FileTreeNode,
    FileUpload,
    SandboxFileInfo,
    SandboxInfo,
    detect_language,
    guess_mime_type,
    is_binary_file_path,
    is_image_file_path,
)
from ii_agent.agents.sandboxes.terminal import LiveTerminalHandle, TerminalDataCallback
from ii_agent.agents.sandboxes.types import SandboxProviderType, SandboxStatus
from ii_agent.core.config.settings import Settings, get_settings
from ii_agent.core.logger import logger


def floo_exception_handler(func):
    """Decorator converting SDK errors to sandbox exceptions, like E2B's."""

    @wraps(func)
    async def wrapper(*args, **kwargs):
        try:
            return await func(*args, **kwargs)
        except (SandboxNotInitializedError, SandboxOperationError):
            raise
        except Exception as e:
            raise SandboxOperationError(func.__name__, str(e)) from e

    return wrapper


def _bridge_api_key(config: Settings) -> None:
    """Expose the configured Floo key to the SDK as ``FLOO_API_KEY``."""
    key = config.sandbox.floo_api_key or os.environ.get("FLOO_KEY")
    if key:
        os.environ.setdefault("FLOO_API_KEY", key)


class FlooSandbox(Sandbox):
    """Floo cloud sandbox implementation.

    Handles only provider-level operations (create, connect, pause,
    run commands, file I/O). No database awareness.
    """

    PROVIDER: SandboxProviderType = SandboxProviderType.FLOO

    def __init__(
        self,
        sandbox_id: str,
        session_id: str,
        provider_sandbox_id: str,
        status: SandboxStatus = SandboxStatus.NOT_INITIALIZED,
        metadata: Optional[Dict[str, Any]] = None,
        sandbox: Optional[Any] = None,
        expired_at: Optional[datetime] = None,
        config: Optional[Settings] = None,
    ):
        super().__init__(
            sandbox_id=sandbox_id,
            session_id=session_id,
            provider_sandbox_id=provider_sandbox_id,
            status=status,
            metadata=metadata,
            expired_at=expired_at,
        )
        self.sandbox = sandbox
        self.mcp_client: Optional[Client] = None
        self._config = config or get_settings()

    # Info

    def get_provider_id(self) -> str:
        return self.provider_sandbox_id

    @property
    def upload_path(self) -> str:
        return self._config.workspace_upload_path

    async def get_info(self) -> SandboxInfo:
        vscode_url = None
        if self.status == SandboxStatus.RUNNING and self.sandbox:
            try:
                vscode_url = await self.expose_port(self._config.vscode_port)
            except Exception:
                pass
        return SandboxInfo(
            id=self.sandbox_id,
            session_id=self.session_id,
            status=self.status,
            expired_at=self.expired_at,
            provider=SandboxProviderType.FLOO,
            vscode_url=vscode_url,
        )

    async def get_status(self) -> SandboxStatus:
        # floo-sandbox 0.2.0 exposes no lifecycle-info call equivalent to
        # E2B's get_info, so the last known local status is authoritative
        # until a live-key check can verify provider-side state.
        if self.sandbox is None:
            return SandboxStatus.INITIALIZING
        return self.status

    # Lifecycle

    @classmethod
    async def create(
        cls,
        sandbox_id: str,
        session_id: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> "FlooSandbox":
        """Provision a new Floo sandbox."""
        cfg = get_settings()
        _bridge_api_key(cfg)

        sandbox_metadata = {
            "ii_sandbox_id": sandbox_id,
            "session_id": session_id,
            "env": cfg.environment,
        }
        if metadata:
            sandbox_metadata.update(metadata)

        expired_at = datetime.now(timezone.utc) + timedelta(seconds=cfg.sandbox.timeout_seconds)

        def _create() -> Any:
            app = FlooApp.lookup(cfg.sandbox.floo_app_name, create_if_missing=True)
            return FlooSdkSandbox.create(
                app=app,
                image=FlooImage.debian_slim(),
                timeout=cfg.sandbox.timeout_seconds,
                encrypted_ports=[cfg.vscode_port, cfg.mcp.port],
                _experimental_persistent=cfg.sandbox.auto_pause,
            )

        sandbox = await asyncio.to_thread(_create)
        provider_id = sandbox.object_id
        if sandbox_metadata:
            try:
                await asyncio.to_thread(sandbox.set_tags, sandbox_metadata)
            except Exception:
                logger.debug("Floo sandbox tags not set for %s", sandbox_id)

        instance = cls(
            sandbox_id=sandbox_id,
            session_id=session_id,
            provider_sandbox_id=provider_id,
            sandbox=sandbox,
            metadata=sandbox_metadata,
            status=SandboxStatus.RUNNING,
            expired_at=expired_at,
            config=cfg,
        )
        logger.info(
            f"Created Floo sandbox {sandbox_id} (provider: {provider_id}) "
            f"with timeout {cfg.sandbox.timeout_seconds}s"
        )
        return instance

    @classmethod
    async def connect(
        cls,
        sandbox_id: str,
        session_id: str,
        provider_sandbox_id: str,
    ) -> "FlooSandbox":
        """Connect to an existing Floo sandbox."""
        cfg = get_settings()
        _bridge_api_key(cfg)
        sandbox = await asyncio.to_thread(FlooSdkSandbox.from_id, provider_sandbox_id)
        return cls(
            sandbox_id=sandbox_id,
            session_id=session_id,
            provider_sandbox_id=sandbox.object_id,
            sandbox=sandbox,
            status=SandboxStatus.RUNNING,
            config=cfg,
        )

    @floo_exception_handler
    async def pause(self) -> None:
        await self._ensure_sandbox_connection()
        await asyncio.to_thread(self.sandbox._experimental_pause)
        self.status = SandboxStatus.PAUSED
        logger.info(f"Paused sandbox {self.sandbox_id} (provider: {self.provider_sandbox_id})")

    @floo_exception_handler
    async def set_timeout(self, timeout_seconds: int) -> None:
        # floo-sandbox 0.2.0 has no set-timeout call; the expiry tracked by
        # the service layer is extended, as on the E2B provider.
        if self.expired_at is not None:
            self.expired_at = self.expired_at + timedelta(seconds=timeout_seconds)

    # Command execution

    @floo_exception_handler
    async def run_command(
        self,
        command: str,
        background: bool = False,
        timeout: Optional[int] = None,
        cwd: Optional[str] = None,
        **kwargs,
    ) -> str:
        await self._ensure_sandbox_connection()
        if background:
            raise SandboxOperationError(
                "run_command", "Background commands are not supported by the Floo provider yet"
            )

        def _run() -> str:
            process = self.sandbox.exec(
                "bash", "-lc", command, timeout=timeout, workdir=cwd
            )
            stdout = process.stdout.read()
            stderr = process.stderr.read()
            exit_code = process.wait()
            if exit_code != 0:
                raise SandboxOperationError(
                    "run_command", f"Command failed: {stderr or stdout or exit_code}"
                )
            return stdout

        return await asyncio.to_thread(_run)

    @floo_exception_handler
    async def run_python_code(self, code: str, timeout: int = 120) -> str:
        return await self.run_command(
            "python3 -c " + _shell_quote(code), timeout=timeout
        )

    async def create_live_terminal(
        self,
        *,
        cols: int,
        rows: int,
        cwd: str,
        on_data: TerminalDataCallback,
        envs: dict[str, str] | None = None,
        timeout: float | None = 0,
    ) -> LiveTerminalHandle:
        # floo-sandbox 0.2.0 exec supports a pty flag but exposes no
        # resize/send-stdin handle matching LiveTerminalHandle; the
        # persistent-shell capability (Sandbox.shell) likewise stays None.
        raise SandboxOperationError(
            "create_live_terminal", "Live terminals are not supported by the Floo provider yet"
        )

    # File operations (SDK filesystem calls are synchronous)

    def _fs(self) -> Any:
        return self.sandbox.filesystem

    @floo_exception_handler
    async def read_file(self, file_path: str) -> str:
        await self._ensure_sandbox_connection()
        return await asyncio.to_thread(self._fs().read_text, file_path)

    @floo_exception_handler
    async def write_file(
        self,
        file_path: str,
        content: str | bytes | IO,
    ) -> SandboxFileInfo:
        await self._ensure_sandbox_connection()
        data = content.read() if hasattr(content, "read") else content
        if isinstance(data, str):
            await asyncio.to_thread(self._fs().write_text, data, file_path)
        else:
            await asyncio.to_thread(self._fs().write_bytes, data, file_path)
        return SandboxFileInfo(name=os.path.basename(file_path), type="file", path=file_path)

    @floo_exception_handler
    async def write_files(self, files: List[FileUpload]) -> List[SandboxFileInfo]:
        results = []
        for file in files:
            results.append(await self.write_file(file.path, file.content))
        return results

    @floo_exception_handler
    async def upload_file(
        self,
        file_content: str | bytes | IO,
        remote_file_path: str,
    ) -> bool:
        await self.write_file(remote_file_path, file_content)
        return True

    @floo_exception_handler
    async def download_file(
        self,
        remote_file_path: str,
        format: Literal["text", "bytes"] = "text",
    ) -> Optional[str | bytes]:
        await self._ensure_sandbox_connection()
        if format == "bytes":
            return await asyncio.to_thread(self._fs().read_bytes, remote_file_path)
        return await asyncio.to_thread(self._fs().read_text, remote_file_path)

    async def download_file_stream(
        self,
        remote_file_path: str,
    ) -> AsyncIterator[bytes]:
        data = await self.download_file(remote_file_path, format="bytes")

        async def _stream() -> AsyncIterator[bytes]:
            yield data or b""

        return _stream()

    @floo_exception_handler
    async def delete_file(self, file_path: str) -> bool:
        await self._ensure_sandbox_connection()
        await asyncio.to_thread(self._fs().remove, file_path)
        return True

    @floo_exception_handler
    async def create_directory(
        self,
        directory_path: str,
        exist_ok: bool = False,
    ) -> bool:
        await self._ensure_sandbox_connection()
        try:
            await asyncio.to_thread(self._fs().make_directory, directory_path)
        except Exception:
            if not exist_ok:
                raise
        return True

    @floo_exception_handler
    async def file_exists(self, file_path: str) -> bool:
        await self._ensure_sandbox_connection()
        try:
            await asyncio.to_thread(self._fs().stat, file_path)
            return True
        except Exception:
            return False

    # File tree and content

    async def list_files_recursive(
        self,
        path: str,
        max_depth: int = 10,
        _current_depth: int = 0,
    ) -> FileTreeNode:
        await self._ensure_sandbox_connection()
        basename = os.path.basename(path.rstrip("/")) or path
        entries = await asyncio.to_thread(self._fs().list_files, path)
        children: list[FileTreeNode] = []
        for entry in entries:
            is_dir = entry.type == FlooFileType.DIRECTORY
            if is_dir:
                if entry.name in EXCLUDED_DIRS:
                    continue
                if _current_depth < max_depth:
                    try:
                        children.append(
                            await self.list_files_recursive(
                                entry.path,
                                max_depth=max_depth,
                                _current_depth=_current_depth + 1,
                            )
                        )
                    except Exception:
                        children.append(
                            FileTreeNode(
                                name=entry.name, path=entry.path, type="directory", children=[]
                            )
                        )
                else:
                    children.append(
                        FileTreeNode(name=entry.name, path=entry.path, type="directory", children=[])
                    )
            else:
                children.append(
                    FileTreeNode(name=entry.name, path=entry.path, type="file", size=entry.size)
                )
        children.sort(key=lambda n: (0 if n.type == "directory" else 1, n.name.lower()))
        return FileTreeNode(name=basename, path=path, type="directory", children=children)

    @floo_exception_handler
    async def list_files_with_contents(
        self,
        path: str,
        max_depth: int = 10,
        inline_content_max_depth: int | None = None,
    ) -> tuple[FileTreeNode, dict[str, dict[str, str]]]:
        contents: dict[str, dict[str, str]] = {}
        total_bytes = 0

        async def _collect(node: FileTreeNode, *, current_depth: int) -> None:
            nonlocal total_bytes
            if node.type == "directory" and node.children:
                for child in node.children:
                    await _collect(child, current_depth=current_depth + 1)
            elif node.type == "file":
                if inline_content_max_depth is not None and current_depth > inline_content_max_depth:
                    return
                if is_binary_file_path(node.path):
                    return
                file_size = node.size if node.size is not None else INLINE_CONTENT_MAX_SIZE + 1
                if file_size > INLINE_CONTENT_MAX_SIZE:
                    return
                if total_bytes + file_size > INLINE_CONTENT_TOTAL_MAX:
                    return
                try:
                    text = await self.read_file(node.path)
                    total_bytes += len(text.encode("utf-8"))
                    contents[node.path] = {"content": text, "language": detect_language(node.path)}
                except Exception:
                    pass

        tree = await self.list_files_recursive(path, max_depth=max_depth)
        await _collect(tree, current_depth=0)
        return tree, contents

    @floo_exception_handler
    async def read_file_content(
        self,
        file_path: str,
        *,
        skip_metadata_check: bool = False,
    ) -> FileContentResponse:
        await self._ensure_sandbox_connection()
        mime_type = guess_mime_type(file_path)
        entry_size: int | None = None
        if not skip_metadata_check:
            try:
                info = await asyncio.to_thread(self._fs().stat, file_path)
                if info.type == FlooFileType.DIRECTORY:
                    raise SandboxOperationError(
                        "read_file_content", f"path '{file_path}' is a directory"
                    )
                entry_size = int(info.size) if info.size else None
            except SandboxOperationError:
                raise
            except Exception:
                pass

        if is_image_file_path(file_path, include_svg=False):
            return FileContentResponse(
                path=file_path, file_kind="image", mime_type=mime_type or "application/octet-stream"
            )
        if entry_size is not None and entry_size > MAX_FILE_CONTENT_SIZE:
            return FileContentResponse(
                path=file_path,
                file_kind="binary",
                mime_type=mime_type,
                message="File too big. Open VS Code to view.",
                too_big=True,
            )
        if is_binary_file_path(file_path):
            return FileContentResponse(
                path=file_path,
                file_kind="binary",
                mime_type=mime_type,
                message="Binary preview is not supported here. Open VS Code to view.",
            )
        content = await self.read_file(file_path)
        if len(content) > MAX_FILE_CONTENT_SIZE:
            return FileContentResponse(
                path=file_path,
                file_kind="binary",
                mime_type=mime_type,
                message="File too big. Open VS Code to view.",
                too_big=True,
            )
        return FileContentResponse(
            path=file_path, content=content, language=detect_language(file_path), mime_type=mime_type
        )

    async def watch_dir(
        self,
        path: str,
        on_event: Any,
        on_exit: Any,
        *,
        timeout: int = 0,
        recursive: bool = True,
    ) -> Any:
        raise SandboxOperationError(
            "watch_dir", "Directory watching is not supported by the Floo provider yet"
        )

    # Networking

    async def expose_port(self, port: int) -> str:
        await self._ensure_sandbox_connection()
        tunnels = await asyncio.to_thread(self.sandbox.tunnels)
        tunnel = tunnels.get(port)
        if tunnel is None:
            raise SandboxOperationError("expose_port", f"No Floo tunnel for port {port}")
        return tunnel.url

    async def get_host(self) -> str:
        return self.provider_sandbox_id

    def get_mcp_client(self, sandbox_url: str) -> Client:
        mcp_url = sandbox_url + "/mcp/"
        if self.mcp_client is None:
            self.mcp_client = Client(mcp_url, timeout=self._config.mcp.timeout)
        return self.mcp_client

    # Internal helpers

    async def _ensure_sandbox_connection(self) -> None:
        if self.sandbox is None:
            raise SandboxNotInitializedError(
                f"Sandbox not yet initialized provider = {self.provider}, "
                f"provider_id = {self.provider_sandbox_id}"
            )


def _shell_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"

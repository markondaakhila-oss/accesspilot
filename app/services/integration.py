"""Approval-bound local source integration with atomic backup and rollback."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path

from app.schemas import ApprovalDecision, ApprovalRecord, TargetKind, WorkflowState
from app.settings import AccessPilotSettings, get_settings

from .errors import AccessPilotError, ApprovalRequired
from .safety import safe_path, validate_editable_path
from .verification import verification_fingerprint


class LocalIntegrationService:
    """Safely integrate approved working-copy repairs into a local source target."""

    def __init__(self, settings: AccessPilotSettings | None = None) -> None:
        self._settings = settings

    @property
    def settings(self) -> AccessPilotSettings:
        return self._settings or get_settings()

    def integrate(
        self,
        state: WorkflowState,
        approval: ApprovalRecord,
    ) -> ApprovalRecord:
        if approval.decision != ApprovalDecision.APPROVE:
            raise ApprovalRequired("Local integration requires explicit approval")
        if not state.verification or not state.verification.passed:
            raise ApprovalRequired("Local integration requires passing verification")
        if approval.diff_sha256 != state.verification.diff_sha256:
            raise ApprovalRequired("Approval diff hash does not match verification")
        if approval.verification_fingerprint != verification_fingerprint(
            state.verification
        ):
            raise ApprovalRequired("Verification state changed after approval")

        workspace = state.workspace()
        if not workspace or not state.changes:
            raise AccessPilotError("No reviewed source changes are available")
        if not state.target or state.target.kind != TargetKind.LOCAL_REPOSITORY:
            raise AccessPilotError(
                "Local source integration is only available for local repository targets"
            )
        if state.target.original == "sample://vulnerable-app" or state.request.demo_mode:
            raise ApprovalRequired(
                "Bundled demo source files are protected; use the isolated copy or preview"
            )

        target_root = Path(state.target.original).expanduser().resolve()
        if not target_root.is_dir():
            raise AccessPilotError("Original local target directory no longer exists")
        if not any(
            _is_within(target_root, allowed)
            for allowed in self.settings.allowed_source_root_paths
        ):
            raise ApprovalRequired(
                "Original local target is outside ACCESSPILOT_ALLOWED_SOURCE_ROOTS"
            )

        # Validate both workspace changes and original target paths before any write.
        validated_pairs: list[tuple[str, Path, Path, str, str]] = []
        for change in state.changes:
            ws_file = validate_editable_path(workspace, change.path)
            ws_sha = _sha256_file(ws_file)
            if ws_sha != change.after_sha256:
                raise ApprovalRequired(
                    f"Reviewed workspace file changed after verification: {change.path}"
                )
            dest_file = validate_editable_path(target_root, change.path)
            dest_sha = _sha256_file(dest_file)
            if dest_sha != change.before_sha256:
                raise ApprovalRequired(
                    f"Original file modified externally since scan: {change.path}"
                )
            validated_pairs.append(
                (change.path, ws_file, dest_file, change.before_sha256, change.after_sha256)
            )

        backup_dir = (self.settings.backup_root / state.run_id).resolve()
        if backup_dir.exists():
            shutil.rmtree(backup_dir)
        backup_dir.mkdir(parents=True, exist_ok=True)
        manifest: list[dict[str, str]] = []
        applied: list[tuple[Path, Path, str]] = []

        try:
            for relative, _ws_file, dest_file, before_sha, after_sha in validated_pairs:
                backup_file = safe_path(backup_dir / "files", relative)
                backup_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dest_file, backup_file)
                manifest.append(
                    {
                        "path": relative,
                        "target_root": str(target_root),
                        "backup_file": str(backup_file),
                        "before_sha256": before_sha,
                        "after_sha256": after_sha,
                    }
                )
            (backup_dir / "manifest.json").write_text(
                json.dumps(manifest, indent=2),
                encoding="utf-8",
                newline="\n",
            )

            for _relative, ws_file, dest_file, _before_sha, after_sha in validated_pairs:
                content = ws_file.read_bytes()
                _atomic_write_bytes(dest_file, content)
                if _sha256_file(dest_file) != after_sha:
                    raise AccessPilotError(
                        f"Post-integration hash mismatch on {dest_file.name}"
                    )
                applied.append((dest_file, safe_path(backup_dir / "files", _relative), _before_sha))
        except Exception as exc:
            for dest_file, backup_file, _before_sha in reversed(applied):
                if backup_file.exists():
                    _atomic_write_bytes(dest_file, backup_file.read_bytes())
            raise AccessPilotError(
                f"Local integration failed and was rolled back safely: {exc}"
            ) from exc

        return approval.model_copy(
            update={
                "integration_mode": "local_source",
                "integration_status": "integrated",
                "backup_path": str(backup_dir),
                "rollback_available": True,
                "rolled_back": False,
            }
        )

    def rollback(self, state: WorkflowState) -> ApprovalRecord:
        approval = state.approval
        if not approval or not approval.backup_path or not approval.rollback_available:
            raise AccessPilotError("No backup is available to roll back")
        if approval.rolled_back:
            raise AccessPilotError("Approved local integration was already rolled back")
        backup_dir = Path(approval.backup_path).resolve()
        manifest_path = backup_dir / "manifest.json"
        if not manifest_path.is_file():
            raise AccessPilotError("Integration backup manifest is missing")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for entry in manifest:
            target_root = Path(entry["target_root"]).resolve()
            dest_file = validate_editable_path(target_root, entry["path"])
            backup_file = Path(entry["backup_file"]).resolve()
            if not backup_file.is_file():
                raise AccessPilotError(f"Backup file missing for {entry['path']}")
            _atomic_write_bytes(dest_file, backup_file.read_bytes())
            if _sha256_file(dest_file) != entry["before_sha256"]:
                raise AccessPilotError(
                    f"Rollback hash verification failed for {entry['path']}"
                )
        return approval.model_copy(
            update={
                "integration_status": "rolled_back",
                "rolled_back": True,
            }
        )


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=".accesspilot-int-")
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


local_integration_service = LocalIntegrationService()

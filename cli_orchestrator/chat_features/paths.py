from __future__ import annotations

import os
import re


class WorkedPathMixin:
    _WORKED_PATH_ALIAS_RE = re.compile(r"^p(\d+)$", re.IGNORECASE)

    @staticmethod
    def _normalize_worked_path(path: str) -> str:
        expanded = os.path.expanduser(path.strip())
        if not os.path.isabs(expanded):
            expanded = os.path.abspath(expanded)
        return os.path.normpath(expanded)

    def _get_worked_paths(self) -> list[str]:
        raw_paths = self.cfg.get("worked_path")
        if not isinstance(raw_paths, list):
            raw_paths = []

        normalized_paths: list[str] = []
        seen: set[str] = set()
        for raw_path in raw_paths:
            if not isinstance(raw_path, str) or not raw_path.strip():
                continue
            normalized = self._normalize_worked_path(raw_path)
            if normalized in seen:
                continue
            seen.add(normalized)
            normalized_paths.append(normalized)

        if normalized_paths != raw_paths:
            self.cfg["worked_path"] = normalized_paths
            self._save_config()
        else:
            self.cfg["worked_path"] = normalized_paths
        return normalized_paths

    def _add_worked_path(self, path: str) -> tuple[str, bool]:
        normalized = self._normalize_worked_path(path)
        worked_paths = self._get_worked_paths()
        if normalized in worked_paths:
            return normalized, False
        self.cfg["worked_path"] = [*worked_paths, normalized]
        self._save_config()
        return normalized, True

    def _ensure_worked_path(self, path: str) -> None:
        self._add_worked_path(path)

    def _resolve_worked_path_alias(self, raw_path: str) -> str | None:
        match = self._WORKED_PATH_ALIAS_RE.fullmatch(raw_path.strip())
        if not match:
            return None
        index = int(match.group(1)) - 1
        worked_paths = self._get_worked_paths()
        if 0 <= index < len(worked_paths):
            return worked_paths[index]
        raise ValueError(f"Unknown path alias: {raw_path}")

    def _resolve_worked_path_index(self, raw_alias: str) -> int:
        match = self._WORKED_PATH_ALIAS_RE.fullmatch(raw_alias.strip())
        if not match:
            raise ValueError(f"Invalid path alias: {raw_alias}. Use p1, p2, ...")
        index = int(match.group(1)) - 1
        worked_paths = self._get_worked_paths()
        if 0 <= index < len(worked_paths):
            return index
        raise ValueError(f"Unknown path alias: {raw_alias}")

    def _delete_worked_path(self, raw_alias: str) -> str:
        index = self._resolve_worked_path_index(raw_alias)
        worked_paths = self._get_worked_paths()
        removed = worked_paths.pop(index)
        self.cfg["worked_path"] = worked_paths
        self._save_config()
        return removed

    def _clear_worked_paths(self) -> int:
        worked_paths = self._get_worked_paths()
        removed_count = len(worked_paths)
        self.cfg["worked_path"] = []
        self._save_config()
        return removed_count

    @staticmethod
    def _is_tool_channel(channel_key: str) -> bool:
        return channel_key.startswith("tool:")

    def _resolve_dir_path(self, raw_path: str | None) -> str:
        target = raw_path or self._work_dir
        alias_target = self._resolve_worked_path_alias(target)
        if alias_target is not None:
            return alias_target
        target = os.path.expanduser(target)
        if not os.path.isabs(target):
            target = os.path.join(self._work_dir, target)
        return os.path.normpath(target)

    def _resolve_file_path(self, raw_path: str) -> str:
        raw = raw_path.strip()
        if not raw:
            raise ValueError("文件路径不能为空")
        parts = raw.split("/", 1)
        alias = self._resolve_worked_path_alias(parts[0])
        if alias is not None:
            if len(parts) > 1:
                return os.path.normpath(os.path.join(alias, parts[1]))
            return alias
        expanded = os.path.expanduser(raw)
        if not os.path.isabs(expanded):
            expanded = os.path.join(self._work_dir, expanded)
        return os.path.normpath(expanded)

    def _reply_worked_paths(self, reply_fn, is_tg: bool) -> None:
        worked_paths = self._get_worked_paths()
        if not worked_paths:
            reply_fn("No worked_path entries yet.")
            return

        if is_tg:
            lines = [self._tg_bold("Worked Paths")]
            lines.extend(
                f"{self._tg_code(f'p{index}')}: {self._tg_code(path)}"
                for index, path in enumerate(worked_paths, start=1)
            )
            lines.append("Use <code>pN</code> with <code>/claude</code>, <code>/cd</code>, <code>/ls</code>, <code>/start --cwd</code>.")
            reply_fn("\n".join(lines), parse_mode="HTML")
            return

        lines = ["Worked paths:"]
        lines.extend(f"p{index}: {path}" for index, path in enumerate(worked_paths, start=1))
        lines.append("Use pN with /claude, /cd, /ls, /start --cwd.")
        reply_fn("\n".join(lines))

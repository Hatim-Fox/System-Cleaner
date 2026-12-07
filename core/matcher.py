"""Fuzzy matching engine and confidence scoring between folders and installed apps."""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Iterable, Optional

from rapidfuzz import fuzz

from core.models import (
    ACTIVE_CONFIDENCE_THRESHOLD,
    AuditedFolder,
    FolderStatus,
    InstalledApp,
    ORPHAN_INACTIVITY_DAYS,
    ScannedFolder,
    TargetLocation,
    UserFolderMetadata,
    UserStatusChoice,
    days_since_timestamp,
    is_hardcoded_protected,
    normalize_path,
)

# Generic folder names that should never fuzzy-match arbitrary installed apps
GENERIC_NON_APP_NAMES: frozenset[str] = frozenset(
    {
        "cache",
        "caches",
        "thumbnails",
        "logs",
        "log",
        "temp",
        "tmp",
        "backup",
        "backups",
        "config",
        "data",
        "local",
        "default",
        "common",
        "shared",
        "public",
        "crashdumps",
        "dumps",
        "extensions",
        "plugins",
        "updates",
        "downloads",
        "storage",
        "sessions",
        "crashreportclient",
        "cefsharp",
        "webview2",
        "ebwebview",
    }
)

# Well-known AppData/dot-folder aliases (still requires the target app to actually be installed)
KNOWN_FOLDER_ALIASES: dict[str, tuple[str, ...]] = {
    "code": ("visual studio code", "vscode"),
    "vscode": ("visual studio code", "vscode"),
    "mozilla": ("firefox", "thunderbird", "mozilla"),
    "google": ("google chrome", "chrome", "android studio", "google"),
    "bravesoftware": ("brave",),
    "opera software": ("opera",),
    "valve": ("steam",),
    "blizzard": ("battle.net",),
    "epic": ("epic games launcher",),
    "epicgameslauncher": ("epic games launcher",),
    "riot games": ("riot client", "valorant", "league of legends"),
    "jetbrains": (
        "intellij",
        "pycharm",
        "webstorm",
        "clion",
        "rider",
        "goland",
        "datagrip",
        "jetbrains",
    ),
    "android": ("android studio",),
    "gradle": ("android studio", "gradle"),
    "unity": ("unity", "unity hub"),
    "unityhub": ("unity hub",),
    "unitymcp": ("unity", "unity hub"),
    "unrealengine": ("unreal engine",),
    "unrealbuildtool": ("unreal engine",),
    "obs-studio": ("obs studio",),
    "squirreltemp": ("discord", "slack", "microsoft teams", "github desktop"),
    "python": ("python",),
    "git": ("git",),
    "antigravity": ("antigravity",),
    "antigravity-ide": ("antigravity",),
    "win.rar": ("winrar",),
}

_CAMEL_SPLIT_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_SEPARATORS_RE = re.compile(r"[._\-+/\\]+")
_VERSION_TAIL_RE = re.compile(
    r"\b(v?\d+(?:\.\d+)+|\d{4}|x64|x86|64-bit|32-bit|64bit|32bit|en-us)\b",
    re.IGNORECASE,
)
_NOISE_WORDS: frozenset[str] = frozenset(
    {
        "inc",
        "incorporated",
        "llc",
        "ltd",
        "corp",
        "corporation",
        "company",
        "co",
        "gmbh",
        "software",
        "technologies",
        "technology",
        "systems",
        "solutions",
        "studios",
        "studio",
        "foundation",
        "community",
        "development",
        "the",
        "app",
        "client",
        "desktop",
        "updater",
        "installer",
        "lts",
    }
)
_GENERIC_PUBLISHERS: frozenset[str] = frozenset(
    {
        "microsoft",
        "microsoft corporation",
        "unknown",
        "publisher",
        "developer",
        "open source",
    }
)
_GENERIC_APP_TOKENS: frozenset[str] = frozenset(
    {
        "windows",
        "microsoft",
        "common",
        "common files",
        "program",
        "programs",
        "contents",
        "support files",
        "editor",
        "system",
        "bin",
        "app",
        "data",
        "files",
    }
)


def normalize_match_text(text: str, strip_noise: bool = False) -> str:
    """Normalize app or folder name for fuzzy matching."""
    if not text:
        return ""
    cleaned = text.strip().lstrip(".")
    cleaned = _CAMEL_SPLIT_RE.sub(" ", cleaned)
    cleaned = _SEPARATORS_RE.sub(" ", cleaned)
    cleaned = _VERSION_TAIL_RE.sub(" ", cleaned)
    cleaned = re.sub(r"[^\w\s]+", " ", cleaned)
    tokens = [tok.lower() for tok in cleaned.split() if tok]
    if strip_noise:
        stripped = [tok for tok in tokens if tok not in _NOISE_WORDS]
        if stripped:
            tokens = stripped
    return " ".join(tokens)


def extract_folder_query_variants(folder_name: str) -> list[str]:
    """Generate clean matching variants from a folder name (dot-folders, reverse-DNS, etc.)."""
    variants: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        v = val.strip()
        if v and v not in seen:
            seen.add(v)
            variants.append(v)

    raw_clean = folder_name.strip().lstrip(".")
    _add(normalize_match_text(raw_clean, strip_noise=False))
    _add(normalize_match_text(raw_clean, strip_noise=True))

    # Reverse-DNS style folder names like `com.squirrel.Discord.Discord` or `org.mozilla.firefox`
    if "." in raw_clean:
        parts = [p for p in raw_clean.split(".") if p and p.lower() not in {"com", "org", "net", "io", "app", "squirrel"}]
        for part in parts:
            _add(normalize_match_text(part, strip_noise=False))
            _add(normalize_match_text(part, strip_noise=True))

    # Add aliases if registered
    lower_key = raw_clean.lower()
    for alias_target in KNOWN_FOLDER_ALIASES.get(lower_key, ()):
        _add(normalize_match_text(alias_target, strip_noise=False))

    return variants


class _IndexedApp:
    """Precomputed normalized matching tokens for an InstalledApp."""

    __slots__ = (
        "app",
        "norm_install_path",
        "norm_icon_dir",
        "package_family_lower",
        "package_name_lower",
        "display_tokens",
        "direct_tokens",
        "exact_tokens",
        "fuzzy_tokens",
    )

    def __init__(self, app: InstalledApp) -> None:
        self.app = app
        self.norm_install_path = normalize_path(app.install_location) if app.install_location else ""
        self.norm_icon_dir = (
            normalize_path(Path(app.icon_path).parent) if app.icon_path else ""
        )
        self.package_family_lower = app.package_family_name.strip().lower()
        self.package_name_lower = app.package_name.strip().lower()

        display_toks: set[str] = set()
        direct: set[str] = set()
        exact: set[str] = set()
        fuzzy: list[str] = []

        display_sources = [app.display_name]
        if " - " in app.display_name:
            prefix = app.display_name.split(" - ", 1)[0].strip()
            if len(prefix) >= 5:
                display_sources.append(prefix)

        for raw_val in display_sources:
            if not raw_val:
                continue
            for norm_val in (
                normalize_match_text(raw_val, strip_noise=False),
                normalize_match_text(raw_val, strip_noise=True),
            ):
                if not norm_val or norm_val in _GENERIC_APP_TOKENS:
                    continue
                display_toks.add(norm_val)
                display_toks.add(norm_val.replace(" ", ""))
                direct.add(norm_val)
                direct.add(norm_val.replace(" ", ""))
                exact.add(norm_val)
                exact.add(norm_val.replace(" ", ""))
                if len(norm_val) >= 4 and norm_val not in fuzzy:
                    fuzzy.append(norm_val)

        for raw_val in (app.install_folder_name, app.executable_name):
            if not raw_val:
                continue
            for norm_val in (
                normalize_match_text(raw_val, strip_noise=False),
                normalize_match_text(raw_val, strip_noise=True),
            ):
                if not norm_val or norm_val in _GENERIC_APP_TOKENS:
                    continue
                direct.add(norm_val)
                direct.add(norm_val.replace(" ", ""))
                exact.add(norm_val)
                exact.add(norm_val.replace(" ", ""))
                if len(norm_val) >= 4 and norm_val not in fuzzy:
                    fuzzy.append(norm_val)

        if app.publisher and app.publisher.strip().lower() not in _GENERIC_PUBLISHERS:
            full_pub = normalize_match_text(app.publisher, strip_noise=False)
            core_pub = normalize_match_text(app.publisher, strip_noise=True)
            for norm_val in (full_pub, core_pub):
                if not norm_val or norm_val in _GENERIC_APP_TOKENS:
                    continue
                if len(norm_val) >= 4:
                    exact.add(norm_val)
                    exact.add(norm_val.replace(" ", ""))
                    if norm_val not in fuzzy:
                        fuzzy.append(norm_val)

        self.display_tokens = frozenset(display_toks)
        self.direct_tokens = frozenset(direct)
        self.exact_tokens = frozenset(exact)
        self.fuzzy_tokens = tuple(fuzzy)


_SOURCE_PRIORITY: dict[str, int] = {
    "registry": 5,
    "msix": 4,
    "unity_hub": 3,
    "start_menu": 2,
    "path": 1,
    "program_files": 0,
}


class FolderMatcher:
    """Matches scanned directories against installed apps and user metadata."""

    def __init__(
        self,
        installed_apps: Iterable[InstalledApp],
        active_threshold: float = ACTIVE_CONFIDENCE_THRESHOLD,
        orphan_days: int = ORPHAN_INACTIVITY_DAYS,
    ) -> None:
        sorted_apps = sorted(
            installed_apps,
            key=lambda a: (
                -_SOURCE_PRIORITY.get(a.source, 0),
                0 if a.icon_path else 1,
            ),
        )
        self._apps = sorted_apps
        self._indexed = [_IndexedApp(app) for app in self._apps]
        self._active_threshold = active_threshold
        self._orphan_days = orphan_days

    def find_best_app_match(
        self,
        folder: ScannedFolder,
    ) -> tuple[Optional[InstalledApp], float, str]:
        """Return (best_app, confidence, reason) for a ScannedFolder."""
        norm_folder_path = folder.normalized_path
        folder_lower_clean = folder.name.strip().lstrip(".").lower()
        is_program_dir_target = folder.location in (
            TargetLocation.PROGRAM_FILES,
            TargetLocation.PROGRAM_FILES_X86,
        )

        # 0. Exact Microsoft Store / MSIX PackageFamilyName matching inside Store Packages
        if folder.location == TargetLocation.STORE_PACKAGES:
            folder_pkg_family = folder.name.strip().lower()
            folder_pkg_name = folder_pkg_family.split("_", 1)[0]
            for item in self._indexed:
                if item.package_family_lower and item.package_family_lower == folder_pkg_family:
                    return item.app, 100.0, f"Store Package matches '{item.app.display_name}'"
            for item in self._indexed:
                if item.package_name_lower and item.package_name_lower == folder_pkg_name:
                    return item.app, 98.0, f"Store Package name matches '{item.app.display_name}'"

        # 1. Exact path containment check (install location or icon directory matches folder)
        # Check authoritative sources first; defer source=="path" CLI shims until after
        # direct higher-priority matches so a console wrapper in AppData\...\bin doesn't shadow the real app.
        best_containment: Optional[tuple[InstalledApp, float, str]] = None
        path_containment_match: Optional[tuple[InstalledApp, float, str]] = None
        for item in self._indexed:
            if is_program_dir_target and item.app.source == "program_files":
                continue
            if item.norm_install_path:
                if item.app.source == "path":
                    if path_containment_match is None:
                        inst_p = Path(item.norm_install_path)
                        path_matches = (
                            item.norm_install_path == norm_folder_path
                            or (
                                normalize_path(inst_p.parent) == norm_folder_path
                                and inst_p.name in {"bin", "cmd", "cli", "php"}
                            )
                        )
                        if path_matches:
                            path_containment_match = (
                                item.app,
                                94.0,
                                f"PATH executable resides in '{item.app.install_location}'",
                            )
                elif item.norm_install_path == norm_folder_path:
                    return item.app, 100.0, f"Install location matches '{item.app.display_name}'"
                elif (
                    item.norm_install_path.startswith(norm_folder_path + os.sep)
                    or norm_folder_path.startswith(item.norm_install_path + os.sep)
                ):
                    candidate = (
                        item.app,
                        99.0,
                        f"Install location matches '{item.app.display_name}'",
                    )
                    if best_containment is None or candidate[1] > best_containment[1]:
                        best_containment = candidate
            if item.norm_icon_dir and item.app.source != "path":
                # Only treat icon directory as folder ownership if install_location isn't in an unrelated folder
                install_elsewhere = bool(
                    item.norm_install_path
                    and not item.norm_install_path.startswith(norm_folder_path + os.sep)
                    and item.norm_install_path != norm_folder_path
                )
                if not install_elsewhere and (
                    item.norm_icon_dir == norm_folder_path
                    or item.norm_icon_dir.startswith(norm_folder_path + os.sep)
                ):
                    score = 98.0 if item.norm_icon_dir == norm_folder_path else 96.0
                    candidate = (
                        item.app,
                        score,
                        f"App executable resides inside folder ({item.app.display_name})",
                    )
                    if best_containment is None or candidate[1] > best_containment[1]:
                        best_containment = candidate

        if best_containment is not None:
            return best_containment

        if folder_lower_clean in GENERIC_NON_APP_NAMES:
            return path_containment_match or (
                None,
                0.0,
                "Generic folder name; skipped fuzzy matching",
            )

        variants = extract_folder_query_variants(folder.name)
        if not variants:
            return path_containment_match or (None, 0.0, "No valid name tokens")

        best_app: Optional[InstalledApp] = None
        best_score = 0.0
        best_reason = ""

        # 2. Exact normalized token checks (display_name > executable/folder > publisher)
        raw_norm = normalize_match_text(folder.name, False)
        for variant in variants:
            compact_variant = variant.replace(" ", "")
            is_primary = variant == raw_norm
            for item in self._indexed:
                if is_program_dir_target and item.app.source == "program_files":
                    continue
                if variant in item.display_tokens or compact_variant in item.display_tokens:
                    score = 99.0 if is_primary else 95.0
                elif variant in item.direct_tokens or compact_variant in item.direct_tokens:
                    score = 96.0 if is_primary else 92.0
                elif variant in item.exact_tokens or compact_variant in item.exact_tokens:
                    score = 94.0 if is_primary else 90.0
                else:
                    continue
                if item.app.source == "path":
                    score -= 3.0
                if score > best_score:
                    best_score = score
                    best_app = item.app
                    best_reason = f"Matched installed app '{item.app.display_name}' ({item.app.source})"

        if best_score >= 99.0:
            return best_app, best_score, best_reason

        if path_containment_match is not None and path_containment_match[1] > best_score:
            return path_containment_match

        # 3. Fuzzy matching using rapidfuzz (only for names >= 4 chars to avoid false positives)
        for variant in variants:
            if len(variant.replace(" ", "")) < 4:
                continue
            for item in self._indexed:
                if is_program_dir_target and item.app.source == "program_files":
                    continue
                for token in item.fuzzy_tokens:
                    if len(token.replace(" ", "")) < 4:
                        continue
                    ratio_score = fuzz.ratio(variant, token)
                    wratio_score = fuzz.WRatio(variant, token)
                    token_sort_score = fuzz.token_sort_ratio(variant, token)

                    # Blend direct similarity and WRatio; penalize huge length mismatches
                    len_ratio = min(len(variant), len(token)) / max(len(variant), len(token))
                    if len_ratio < 0.45 and variant not in token.split() and token not in variant.split():
                        score = ratio_score * 0.7 + token_sort_score * 0.3
                    else:
                        score = max(
                            0.55 * ratio_score + 0.45 * wratio_score,
                            0.5 * token_sort_score + 0.5 * wratio_score,
                        )

                    if score > best_score:
                        best_score = float(score)
                        best_app = item.app
                        best_reason = (
                            f"Fuzzy matched '{item.app.display_name}' "
                            f"({best_score:.0f}% confidence, {item.app.source})"
                        )

        if best_app is not None and best_score >= self._active_threshold:
            return best_app, best_score, best_reason

        return best_app if best_score >= 55.0 else None, best_score, best_reason

    def evaluate_folder(
        self,
        folder: ScannedFolder,
        user_meta: Optional[UserFolderMetadata] = None,
        now_timestamp: Optional[float] = None,
    ) -> AuditedFolder:
        """Combine scan metrics, installed app matches, whitelist, and user metadata."""
        now_ts = now_timestamp if now_timestamp is not None else time.time()
        days_inactive = days_since_timestamp(folder.last_modified, now=now_ts)

        hardcoded_protected = is_hardcoded_protected(folder.name, folder.path)
        user_whitelisted = bool(user_meta and user_meta.is_whitelisted)
        user_status = user_meta.status.strip() if user_meta else ""

        # System / Protected & Whitelisted folders bypass fuzzy/app matching completely
        # and never inherit third-party app icons.
        if hardcoded_protected or user_whitelisted or user_status == UserStatusChoice.SYSTEM.value:
            manual_linked_app = user_meta.linked_app.strip() if user_meta else ""
            if hardcoded_protected:
                reason = "Critical Windows/system directory (hardcoded safety protection)"
            elif user_whitelisted:
                reason = "Protected via user whitelist"
            else:
                reason = "Manually marked as System / Protected"
            return AuditedFolder(
                folder=folder,
                status=FolderStatus.SYSTEM_PROTECTED,
                linked_app=manual_linked_app,
                publisher="",
                confidence=100.0 if hardcoded_protected else 0.0,
                match_reason=reason,
                matched_icon_path="",
                user_meta=user_meta,
                is_hardcoded_protected=hardcoded_protected,
                is_user_whitelisted=user_whitelisted,
                days_inactive=days_inactive,
            )

        matched_app, confidence, match_reason = self.find_best_app_match(folder)

        linked_app = ""
        publisher = ""
        matched_icon_path = ""

        if matched_app and confidence >= self._active_threshold:
            linked_app = matched_app.display_name
            publisher = matched_app.publisher
            matched_icon_path = matched_app.icon_path

        # User-linked app overrides automatic linked app display if specified
        if user_meta and user_meta.linked_app.strip():
            linked_app = user_meta.linked_app.strip()
            # Try to resolve icon from installed apps if user typed an app name
            if not matched_icon_path:
                lower_linked = linked_app.lower()
                for app in self._apps:
                    if app.display_name.lower() == lower_linked and app.icon_path:
                        matched_icon_path = app.icon_path
                        publisher = app.publisher
                        break

        if user_status == UserStatusChoice.ACTIVE.value:
            return AuditedFolder(
                folder=folder,
                status=FolderStatus.ACTIVE,
                linked_app=linked_app or (user_meta.custom_name if user_meta else ""),
                publisher=publisher,
                confidence=100.0,
                match_reason="Manually marked as Active by user",
                matched_icon_path=matched_icon_path,
                user_meta=user_meta,
                is_hardcoded_protected=False,
                is_user_whitelisted=False,
                days_inactive=days_inactive,
            )

        if user_status == UserStatusChoice.ORPHAN.value:
            return AuditedFolder(
                folder=folder,
                status=FolderStatus.LIKELY_ORPHAN,
                linked_app=linked_app,
                publisher=publisher,
                confidence=confidence,
                match_reason="Manually marked as Orphan by user",
                matched_icon_path=matched_icon_path,
                user_meta=user_meta,
                is_hardcoded_protected=False,
                is_user_whitelisted=False,
                days_inactive=days_inactive,
            )

        if (
            user_status in (UserStatusChoice.IGNORE.value, UserStatusChoice.VERIFIED.value)
            or (user_meta is not None and user_meta.has_customization)
        ):
            reason = (
                "Manually tagged: Ignore"
                if user_status == UserStatusChoice.IGNORE.value
                else "Manually identified and verified by user"
            )
            return AuditedFolder(
                folder=folder,
                status=FolderStatus.CUSTOM_VERIFIED,
                linked_app=linked_app,
                publisher=publisher,
                confidence=100.0,
                match_reason=reason,
                matched_icon_path=matched_icon_path,
                user_meta=user_meta,
                is_hardcoded_protected=False,
                is_user_whitelisted=False,
                days_inactive=days_inactive,
            )

        # Automatic classification
        if matched_app and confidence >= self._active_threshold:
            return AuditedFolder(
                folder=folder,
                status=FolderStatus.ACTIVE,
                linked_app=linked_app,
                publisher=publisher,
                confidence=confidence,
                match_reason=match_reason,
                matched_icon_path=matched_icon_path,
                user_meta=user_meta,
                is_hardcoded_protected=False,
                is_user_whitelisted=False,
                days_inactive=days_inactive,
            )

        if days_inactive > self._orphan_days:
            reason = f"No installed app match and inactive for {days_inactive} days (> {self._orphan_days}d)"
            if matched_app and confidence >= 55.0:
                reason += f"; closest weak match: '{matched_app.display_name}' ({confidence:.0f}%)"
            return AuditedFolder(
                folder=folder,
                status=FolderStatus.LIKELY_ORPHAN,
                linked_app="",
                publisher="",
                confidence=confidence,
                match_reason=reason,
                matched_icon_path="",
                user_meta=user_meta,
                is_hardcoded_protected=False,
                is_user_whitelisted=False,
                days_inactive=days_inactive,
            )

        unknown_reason = f"No strong app match found (last modified {days_inactive}d ago)"
        if matched_app and confidence >= 55.0:
            unknown_reason += f"; closest candidate: '{matched_app.display_name}' ({confidence:.0f}%)"
        return AuditedFolder(
            folder=folder,
            status=FolderStatus.UNKNOWN,
            linked_app="",
            publisher="",
            confidence=confidence,
            match_reason=unknown_reason,
            matched_icon_path="",
            user_meta=user_meta,
            is_hardcoded_protected=False,
            is_user_whitelisted=False,
            days_inactive=days_inactive,
        )

    def evaluate_all(
        self,
        folders: Iterable[ScannedFolder],
        metadata_map: Optional[dict[str, UserFolderMetadata]] = None,
        now_timestamp: Optional[float] = None,
    ) -> list[AuditedFolder]:
        """Evaluate all scanned folders and preserve order."""
        meta_lookup = metadata_map or {}
        now_ts = now_timestamp if now_timestamp is not None else time.time()
        return [
            self.evaluate_folder(
                folder,
                user_meta=meta_lookup.get(folder.normalized_path),
                now_timestamp=now_ts,
            )
            for folder in folders
        ]

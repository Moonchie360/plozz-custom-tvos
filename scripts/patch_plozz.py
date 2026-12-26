#!/usr/bin/env python3
"""Idempotently patch an upstream Plozz checkout for custom tvOS sideloading.

Applies:
1. AetherEngine package traits from config/traits.json in Package.swift (and optionally
   inside a local AetherEngine checkout so Xcode forwards all trait defines and links LibTrueHD).
2. Swift feature gates for object audio rendering (TrueHD Atmos / DTS:X), optional
   dual-layer Dolby Vision FEL, and Dolby Vision P7 FEL -> P8.1 curve folding on non-beta builds.
3. CloudKit / CKContainer capability guards so a free Apple ID sideload without iCloud
   entitlements can never SIGTRAP on launch or block Trakt/tracker token refresh.
4. Entitlement key stripping across all *.entitlements files.

Fails loudly if any expected anchor is missing.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import plistlib
import re
import sys

DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / "config" / "traits.json"

LAYOUT_TO_SWIFT = {
    "5.1.2": ".l512",
    "5.1.4": ".l514",
    "7.1.2": ".l712",
    "7.1.4": ".l714",
    "9.1.6": ".l916",
}

CLOUDKIT_ENTITLEMENT_KEYS = {
    "com.apple.developer.icloud-container-identifiers",
    "com.apple.developer.icloud-services",
}


class PatchError(RuntimeError):
    """Raised when an expected upstream anchor cannot be found."""


def compute_active_traits(config: dict) -> list[str]:
    traits: list[str] = []
    for trait in config.get("aether_traits", []):
        if trait not in traits:
            traits.append(trait)
    enable_dual_layer = bool(config.get("enable_dual_layer_fel", False))
    if enable_dual_layer:
        if "DualLayerDolbyVision" not in traits:
            traits.append("DualLayerDolbyVision")
    else:
        traits = [t for t in traits if t != "DualLayerDolbyVision"]
    return traits


def format_swift_string_array(values: list[str]) -> str:
    return "[" + ", ".join(f'"{value}"' for value in values) + "]"


def extract_aether_pin(package_swift: Path) -> dict[str, str]:
    text = package_swift.read_text(encoding="utf-8")
    pattern = re.compile(
        r'\.package\(\s*'
        r'url:\s*"(?P<url>https://github\.com/[^"]+/AetherEngine(?:\.git)?)"\s*,\s*'
        r'revision:\s*"(?P<revision>[0-9a-f]{40})"',
        re.MULTILINE,
    )
    match = pattern.search(text)
    if not match:
        raise PatchError(
            f"Could not locate pinned AetherEngine URL + revision in {package_swift}"
        )
    return {"url": match.group("url"), "revision": match.group("revision")}


def replace_once(
    text: str,
    pattern: re.Pattern[str],
    replacement: str,
    *,
    description: str,
    already_patched_pattern: re.Pattern[str] | None = None,
) -> tuple[str, bool]:
    matches = list(pattern.finditer(text))
    if len(matches) == 1:
        updated = pattern.sub(lambda _: replacement, text, count=1)
        return updated, updated != text
    if len(matches) > 1:
        raise PatchError(
            f"Ambiguous anchor ({len(matches)} matches) for {description}"
        )
    if already_patched_pattern is not None and already_patched_pattern.search(text):
        return text, False
    raise PatchError(f"Missing expected anchor for {description}")


def patch_root_package_swift(
    repo: Path,
    active_traits: list[str],
    aether_dir: Path | None,
) -> list[str]:
    package_swift = repo / "Package.swift"
    if not package_swift.is_file():
        raise PatchError(f"Missing {package_swift}")

    text = package_swift.read_text(encoding="utf-8")
    traits_literal = format_swift_string_array(active_traits)
    changes: list[str] = []

    # 1) Patch the localASSEngine branch if present (Plozz 079.5 uses localASSEngine.map { ... } ?? .package(...)).
    local_ass_pattern = re.compile(
        r'(localASSEngine\.map\s*\{\s*\.package\(\s*path:\s*\$0\s*,\s*traits:\s*)\[[^\]]*\](\s*\)\s*\})'
    )
    if local_ass_pattern.search(text):
        new_text = local_ass_pattern.sub(rf"\g<1>{traits_literal}\g<2>", text, count=1)
        if new_text != text:
            text = new_text
            changes.append("Package.swift: updated localASSEngine AetherEngine traits")

    # 2) Patch the primary AetherEngine package dependency.
    remote_pattern = re.compile(
        r'(\.package\(\s*'
        r'url:\s*"https://github\.com/[^"]+/AetherEngine(?:\.git)?"\s*,\s*'
        r'revision:\s*"[0-9a-f]{40}"\s*,\s*'
        r'traits:\s*)\[[^\]]*\](\s*\))',
        re.MULTILINE,
    )
    local_custom_pattern = re.compile(
        r'\.package\(\s*'
        r'path:\s*"[^"]*AetherEngine"\s*,\s*'
        r'traits:\s*\[[^\]]*\]\s*'
        r'\)\s*/\*\s*plozz-custom:\s*local AetherEngine\s*\*/',
        re.MULTILINE,
    )

    if aether_dir is not None:
        resolved_repo = repo.resolve()
        resolved_aether = aether_dir.resolve()
        rel_aether = os.path.relpath(resolved_aether, resolved_repo).replace(os.sep, "/")
        local_decl = (
            f'.package(\n'
            f'            path: "{rel_aether}",\n'
            f'            traits: {traits_literal}\n'
            f'        ) /* plozz-custom: local AetherEngine */'
        )
        if remote_pattern.search(text):
            text = remote_pattern.sub(lambda _: local_decl, text, count=1)
            changes.append(
                f"Package.swift: switched AetherEngine to local patched checkout {rel_aether} with traits {traits_literal}"
            )
        elif local_custom_pattern.search(text):
            new_text = local_custom_pattern.sub(lambda _: local_decl, text, count=1)
            if new_text != text:
                text = new_text
                changes.append(
                    f"Package.swift: refreshed local AetherEngine checkout {rel_aether} traits {traits_literal}"
                )
        else:
            raise PatchError(
                f"Missing AetherEngine dependency anchor in {package_swift}"
            )
    else:
        if remote_pattern.search(text):
            new_text = remote_pattern.sub(rf"\g<1>{traits_literal}\g<2>", text, count=1)
            if new_text != text:
                text = new_text
                changes.append(
                    f"Package.swift: updated remote AetherEngine traits to {traits_literal}"
                )
        else:
            raise PatchError(
                f"Missing remote AetherEngine dependency anchor in {package_swift}"
            )

    package_swift.write_text(text, encoding="utf-8")
    return changes


def patch_aether_package_swift(aether_dir: Path, active_traits: list[str]) -> list[str]:
    """Patch a local AetherEngine checkout so Xcode compiles all traits and links LibTrueHD.

    Plozz's Xcode project consumes AetherEngine through a local wrapper Swift package, and
    Xcode's package graph does not reliably forward transitive SwiftPM trait defines.
    """
    package_swift = aether_dir / "Package.swift"
    if not package_swift.is_file():
        raise PatchError(f"Missing AetherEngine manifest: {package_swift}")

    text = package_swift.read_text(encoding="utf-8")
    traits_literal = format_swift_string_array(active_traits)
    defines_literal = "[" + ", ".join(f'.define("{trait}")' for trait in active_traits) + "]"
    changes: list[str] = []

    # 1) Set default enabled traits.
    default_traits_pattern = re.compile(r"\.default\(enabledTraits:\s*\[[^\]]*\]\)")
    text, changed = replace_once(
        text,
        default_traits_pattern,
        f".default(enabledTraits: {traits_literal})",
        description=f"AetherEngine default enabledTraits in {package_swift}",
    )
    if changed:
        changes.append(f"AetherEngine/Package.swift: set default enabledTraits to {traits_literal}")

    # 2) Ensure LibTrueHD is unconditionally linked when TrueHDObjectAudio is requested.
    if "TrueHDObjectAudio" in active_traits:
        truehd_cond_pattern = re.compile(
            r'\.product\(name:\s*"TrueHD",\s*package:\s*"LibTrueHD",\s*condition:\s*\.when\(traits:\s*\["TrueHDObjectAudio"\]\)\)'
        )
        truehd_uncond_pattern = re.compile(
            r'\.product\(name:\s*"TrueHD",\s*package:\s*"LibTrueHD"\)\s*/\*\s*plozz-custom: TrueHDObjectAudio\s*\*/'
        )
        text, changed = replace_once(
            text,
            truehd_cond_pattern,
            '.product(name: "TrueHD", package: "LibTrueHD") /* plozz-custom: TrueHDObjectAudio */',
            description=f"AetherEngine LibTrueHD conditional dependency in {package_swift}",
            already_patched_pattern=truehd_uncond_pattern,
        )
        if changed:
            changes.append("AetherEngine/Package.swift: unconditionally linked LibTrueHD product")

    # 3) Forward all active trait defines via swiftSettings on AetherEngine targets.
    swift_settings_pattern = re.compile(r"swiftSettings:\s*\[\.define\([^\]]+\)\]")
    matches = list(swift_settings_pattern.finditer(text))
    if not matches:
        raise PatchError(
            f"Missing expected swiftSettings anchor in {package_swift}"
        )
    new_text = swift_settings_pattern.sub(f"swiftSettings: {defines_literal}", text)
    if new_text != text:
        text = new_text
        changes.append(
            f"AetherEngine/Package.swift: updated swiftSettings defines to {defines_literal}"
        )

    package_swift.write_text(text, encoding="utf-8")
    return changes


def patch_swift_feature_gates(
    repo: Path,
    active_traits: list[str],
    enable_dual_layer_fel: bool,
    object_audio_layout: str,
) -> list[str]:
    changes: list[str] = []

    engine_file = repo / "Sources" / "EnginePlozzigen" / "PlozzigenVideoEngine.swift"
    if not engine_file.is_file():
        raise PatchError(f"Missing {engine_file}")
    engine_text = engine_file.read_text(encoding="utf-8")

    # 1) Object audio rendering (TrueHD Atmos / DTS:X -> Dolby MAT LPCM/APAC)
    wants_object_audio = any(
        t in active_traits for t in ("TrueHDObjectAudio", "DTSXObjectAudio")
    )
    if wants_object_audio:
        swift_layout = LAYOUT_TO_SWIFT.get(object_audio_layout)
        if not swift_layout:
            raise PatchError(
                f"Unsupported object_audio_layout {object_audio_layout!r}; "
                f"expected one of {sorted(LAYOUT_TO_SWIFT)}"
            )
        target_value = f".render({swift_layout})"
    else:
        target_value = ".off"

    object_audio_pattern = re.compile(
        r"(options\.objectAudioRendering\s*=\s*)(?:\.off|\.render\(\.l\d+\))(?:\s*/\*\s*plozz-custom:[^*]*\*/)?"
    )
    engine_text, changed = replace_once(
        engine_text,
        object_audio_pattern,
        f"options.objectAudioRendering = {target_value} /* plozz-custom: object audio */",
        description=f"options.objectAudioRendering in {engine_file}",
    )
    if changed:
        changes.append(
            f"PlozzigenVideoEngine.swift: set options.objectAudioRendering = {target_value}"
        )

    # 2) Dual-layer Dolby Vision FEL (keep off by default to preserve native AVPlayer/PiP/MAT Atmos)
    dual_layer_literal = "true" if enable_dual_layer_fel else "false"
    dual_layer_pattern = re.compile(
        r"(options\.preferDualLayerDolbyVision\s*=\s*)(?:false|true)(?:\s*/\*\s*plozz-custom:[^*]*\*/)?"
    )
    engine_text, changed = replace_once(
        engine_text,
        dual_layer_pattern,
        f"options.preferDualLayerDolbyVision = {dual_layer_literal}",
        description=f"options.preferDualLayerDolbyVision in {engine_file}",
    )
    if changed:
        changes.append(
            f"PlozzigenVideoEngine.swift: set options.preferDualLayerDolbyVision = {dual_layer_literal}"
        )

    # 3) Unlock Dolby Vision P7 FEL -> P8.1 curve folding on non-beta Release sideloads.
    if "DolbyVisionFelCurves" in active_traits:
        can_change_pattern = re.compile(
            r"allowsFELConversionOverride\s*&&\s*AppReleaseChannel\.current\.isBeta"
        )
        can_change_patched = re.compile(
            r"allowsFELConversionOverride\s*/\*\s*plozz-custom: unlocked for sideload\s*\*/"
        )
        engine_text, changed = replace_once(
            engine_text,
            can_change_pattern,
            "allowsFELConversionOverride /* plozz-custom: unlocked for sideload */",
            description=f"canChangeDolbyVisionFELConversion beta gate in {engine_file}",
            already_patched_pattern=can_change_patched,
        )
        if changed:
            changes.append(
                "PlozzigenVideoEngine.swift: unlocked in-player P7 FEL -> P8.1 override for non-beta builds"
            )

        converts_fel_pattern = re.compile(
            r"let convertsFEL = dolbyVisionFELConversion\s*&&\s*AppReleaseChannel\.current\.isBeta"
        )
        converts_fel_patched = re.compile(
            r"let convertsFEL = dolbyVisionFELConversion\s*/\*\s*plozz-custom: unlocked for sideload\s*\*/"
        )
        engine_text, changed = replace_once(
            engine_text,
            converts_fel_pattern,
            "let convertsFEL = dolbyVisionFELConversion /* plozz-custom: unlocked for sideload */",
            description=f"onDemandLoadOptions convertsFEL beta gate in {engine_file}",
            already_patched_pattern=converts_fel_patched,
        )
        if changed:
            changes.append(
                "PlozzigenVideoEngine.swift: unlocked P7 FEL -> P8.1 curve folding for non-beta builds"
            )

        prefs_file = repo / "Sources" / "FeatureSettings" / "PreferenceDetailViews.swift"
        if not prefs_file.is_file():
            raise PatchError(f"Missing {prefs_file}")
        prefs_text = prefs_file.read_text(encoding="utf-8")
        prefs_pattern = re.compile(
            r"(\}\.labeledControl\(\)\]\s*\+\s*\()AppReleaseChannel\.current\.isBeta(\s*\?\s*\[\s*\n\s*SettingsSplitRow\(id:\s*\"dolby-vision-fel\")"
        )
        prefs_patched = re.compile(
            r"\}\.labeledControl\(\)\]\s*\+\s*\(true\s*/\*\s*plozz-custom: unlocked for sideload\s*\*/\s*\?\s*\[\s*\n\s*SettingsSplitRow\(id:\s*\"dolby-vision-fel\""
        )
        if prefs_pattern.search(prefs_text):
            prefs_text = prefs_pattern.sub(
                r"\g<1>true /* plozz-custom: unlocked for sideload */\g<2>",
                prefs_text,
                count=1,
            )
            prefs_file.write_text(prefs_text, encoding="utf-8")
            changes.append(
                "PreferenceDetailViews.swift: unlocked P7 FEL -> P8.1 settings toggle for non-beta builds"
            )
        elif not prefs_patched.search(prefs_text):
            raise PatchError(
                f"Missing dolby-vision-fel Settings beta gate anchor in {prefs_file}"
            )

    engine_file.write_text(engine_text, encoding="utf-8")
    return changes


def patch_cloudkit_guards(repo: Path, stripped_entitlements: list[str]) -> list[str]:
    if not (set(stripped_entitlements) & CLOUDKIT_ENTITLEMENT_KEYS):
        return []

    changes: list[str] = []

    # 1) CloudSyncEntitlementPolicy.swift: never return true when mobileprovision is absent/unreadable.
    policy_file = (
        repo / "Sources" / "FeatureSyncCloud" / "CloudSyncEntitlementPolicy.swift"
    )
    if not policy_file.is_file():
        raise PatchError(f"Missing {policy_file}")
    policy_text = policy_file.read_text(encoding="utf-8")
    policy_pattern = re.compile(r"return !requiresProof")
    policy_patched = re.compile(
        r"return false // plozz-custom: CloudKit entitlements stripped for free Apple ID"
    )
    policy_text, changed = replace_once(
        policy_text,
        policy_pattern,
        "return false // plozz-custom: CloudKit entitlements stripped for free Apple ID",
        description=f"CloudSyncEntitlementPolicy fallback in {policy_file}",
        already_patched_pattern=policy_patched,
    )
    if changed:
        policy_file.write_text(policy_text, encoding="utf-8")
        changes.append(
            "CloudSyncEntitlementPolicy.swift: disabled profileless CloudKit fallback to prevent CKContainer SIGTRAP"
        )

    # 2) CloudTraktRefreshTransport.swift: never fall back to canonical CloudKit or require CloudKit coordination.
    trakt_file = (
        repo / "Sources" / "FeatureSyncCloud" / "CloudTraktRefreshTransport.swift"
    )
    if not trakt_file.is_file():
        raise PatchError(f"Missing {trakt_file}")
    trakt_text = trakt_file.read_text(encoding="utf-8")

    permits_pattern = re.compile(
        r'return containerIdentifier == "iCloud\.com\.thatcube\.Plozz"\s*\n'
        r'\s*&& bundle\.bundleIdentifier == "com\.thatcube\.Plozz"'
    )
    permits_patched = re.compile(
        r"return false // plozz-custom: CloudKit disabled in permitsCloudKit"
    )
    trakt_text, changed = replace_once(
        trakt_text,
        permits_pattern,
        "return false // plozz-custom: CloudKit disabled in permitsCloudKit",
        description=f"CloudTraktRefreshTransport.permitsCloudKit fallback in {trakt_file}",
        already_patched_pattern=permits_patched,
    )
    if changed:
        changes.append(
            "CloudTraktRefreshTransport.swift: disabled profileless CloudKit fallback in permitsCloudKit"
        )

    coord_pattern = re.compile(
        r'return bundle\.bundleIdentifier == "com\.thatcube\.Plozz"\s*&&\s*provisionedContainers\(bundle\)\s*==\s*nil'
    )
    coord_patched = re.compile(
        r"return false // plozz-custom: CloudKit coordination disabled for free Apple ID"
    )
    trakt_text, changed = replace_once(
        trakt_text,
        coord_pattern,
        "return false // plozz-custom: CloudKit coordination disabled for free Apple ID",
        description=f"CloudTraktRefreshTransport.requiresCoordination fallback in {trakt_file}",
        already_patched_pattern=coord_patched,
    )
    if changed:
        changes.append(
            "CloudTraktRefreshTransport.swift: disabled CloudKit coordination requirement for free Apple ID"
        )

    trakt_file.write_text(trakt_text, encoding="utf-8")
    return changes


def _load_entitlements_plist(raw: bytes, path: Path) -> dict:
    # Upstream branded entitlements contain `--branded` inside XML comments, which
    # Apple's plutil accepts but Python's strict Expat XML 1.0 parser rejects.
    sanitized = re.sub(rb"<!--.*?-->", b"", raw, flags=re.DOTALL)
    try:
        data = plistlib.loads(sanitized)
    except Exception as exc:
        raise PatchError(f"Failed to parse entitlements plist {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise PatchError(f"Entitlements plist is not a dictionary: {path}")
    return data


def strip_entitlements(repo: Path, keys_to_strip: list[str]) -> list[str]:
    tvos_entitlements = repo / "App" / "Resources" / "Plozz.entitlements"
    if not tvos_entitlements.is_file():
        raise PatchError(f"Missing expected tvOS entitlements file: {tvos_entitlements}")

    entitlement_files = sorted(
        path
        for path in repo.rglob("*.entitlements")
        if ".git" not in path.parts and ".build" not in path.parts
    )
    if not entitlement_files:
        raise PatchError(f"No *.entitlements files found under {repo}")

    strip_set = set(keys_to_strip)
    changes: list[str] = []

    for path in entitlement_files:
        raw = path.read_bytes()
        data = _load_entitlements_plist(raw, path)

        removed = [key for key in list(data.keys()) if key in strip_set]
        if removed:
            for key in removed:
                del data[key]
            updated = plistlib.dumps(data, fmt=plistlib.FMT_XML, sort_keys=False)
            path.write_bytes(updated)
            rel = path.relative_to(repo).as_posix()
            changes.append(f"{rel}: stripped {', '.join(removed)}")

    # Post-condition check: no stripped key may remain in any entitlements file.
    for path in entitlement_files:
        data = _load_entitlements_plist(path.read_bytes(), path)
        lingering = sorted(set(data.keys()) & strip_set)
        if lingering:
            raise PatchError(
                f"Failed to strip entitlements {lingering} from {path}"
            )

    return changes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "repo",
        type=Path,
        help="Path to the checked-out brandomoore/Plozz repository",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG,
        help="Path to config/traits.json",
    )
    parser.add_argument(
        "--aether-dir",
        type=Path,
        default=None,
        help="Optional path to a local brandomoore/AetherEngine checkout to patch and wire into Package.swift",
    )
    parser.add_argument(
        "--print-aether-pin",
        action="store_true",
        help="Print the pinned AetherEngine URL and revision from Package.swift as JSON and exit",
    )
    args = parser.parse_args()

    repo = args.repo.resolve()
    if not repo.is_dir():
        raise PatchError(f"Plozz repository directory does not exist: {repo}")

    if args.print_aether_pin:
        pin = extract_aether_pin(repo / "Package.swift")
        print(json.dumps(pin))
        return 0

    config = json.loads(args.config.read_text(encoding="utf-8"))
    active_traits = compute_active_traits(config)
    enable_dual_layer_fel = bool(config.get("enable_dual_layer_fel", False))
    object_audio_layout = str(config.get("object_audio_layout", "9.1.6"))
    stripped_entitlements = list(config.get("strip_entitlements_for_free_apple_id", []))

    all_changes: list[str] = []
    all_changes.extend(patch_root_package_swift(repo, active_traits, args.aether_dir))
    if args.aether_dir is not None:
        all_changes.extend(patch_aether_package_swift(args.aether_dir.resolve(), active_traits))
    all_changes.extend(
        patch_swift_feature_gates(
            repo, active_traits, enable_dual_layer_fel, object_audio_layout
        )
    )
    all_changes.extend(patch_cloudkit_guards(repo, stripped_entitlements))
    all_changes.extend(strip_entitlements(repo, stripped_entitlements))

    print(f"Active AetherEngine traits: {', '.join(active_traits)}")
    print(f"Dual-layer FEL enabled:     {enable_dual_layer_fel}")
    print(f"Object audio layout:        {object_audio_layout}")
    if all_changes:
        print("Applied patches:")
        for item in all_changes:
            print(f"  - {item}")
    else:
        print("No changes needed (repository already patched).")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except PatchError as exc:
        print(f"PATCH ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)

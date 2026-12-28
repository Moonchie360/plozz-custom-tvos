#!/usr/bin/env python3
"""Check whether the target upstream Plozz release is ready to build."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

GITHUB_API_BASE = "https://api.github.com"
DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / "config" / "traits.json"
LATEST_IPA_FILENAME = "Plozz-Custom-tvOS-latest.ipa"


def github_get_json(url: str, token: str | None) -> tuple[int, object | None]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "plozz-custom-tvos-builder",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read().decode("utf-8")
            return response.status, json.loads(body) if body else None
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        if exc.code == 404:
            return 404, None
        raise RuntimeError(f"GitHub API GET {url} failed with HTTP {exc.code}: {body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"GitHub API GET {url} failed: {exc.reason}") from exc


def parse_iso8601(timestamp: str) -> datetime:
    normalized = timestamp.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def sanitize_tag_for_filename(tag: str) -> str:
    sanitized = re.sub(r"[^A-Za-z0-9._-]+", "-", tag).strip("-")
    if not sanitized:
        raise ValueError(f"Tag {tag!r} produced an empty sanitized filename component")
    return sanitized


def fetch_release_by_tag(upstream_repo: str, tag: str, token: str | None) -> dict:
    encoded_tag = urllib.parse.quote(tag, safe="")
    url = f"{GITHUB_API_BASE}/repos/{upstream_repo}/releases/tags/{encoded_tag}"
    status, payload = github_get_json(url, token)
    if status == 404 or not isinstance(payload, dict):
        raise RuntimeError(
            f"Requested upstream release tag {tag!r} was not found in {upstream_repo}"
        )
    return payload


def find_latest_eligible_release(
    upstream_repo: str, include_prereleases: bool, token: str | None
) -> dict:
    page = 1
    while page <= 5:
        url = f"{GITHUB_API_BASE}/repos/{upstream_repo}/releases?per_page=30&page={page}"
        status, payload = github_get_json(url, token)
        if status != 200 or not isinstance(payload, list):
            raise RuntimeError(
                f"Unexpected response querying releases for {upstream_repo}: HTTP {status}"
            )
        if not payload:
            break
        eligible = [
            rel
            for rel in payload
            if not rel.get("draft", False)
            and (include_prereleases or not rel.get("prerelease", False))
            and rel.get("tag_name")
            and rel.get("published_at")
        ]
        if eligible:
            eligible.sort(
                key=lambda rel: parse_iso8601(rel["published_at"]),
                reverse=True,
            )
            return eligible[0]
        page += 1

    raise RuntimeError(
        f"No eligible release found in {upstream_repo} "
        f"(include_prereleases={include_prereleases})"
    )


def release_tag_exists(target_repo: str, tag: str, token: str | None) -> bool:
    encoded_tag = urllib.parse.quote(tag, safe="")
    url = f"{GITHUB_API_BASE}/repos/{target_repo}/releases/tags/{encoded_tag}"
    status, _ = github_get_json(url, token)
    return status == 200


def write_github_outputs(outputs: dict[str, str]) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        return
    with open(output_path, "a", encoding="utf-8") as handle:
        for key, value in outputs.items():
            if "\n" in value or "\r" in value:
                raise ValueError(f"Output value for {key!r} must be single-line: {value!r}")
            handle.write(f"{key}={value}\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG,
        help="Path to config/traits.json",
    )
    parser.add_argument(
        "--target-repo",
        default=os.environ.get("GITHUB_REPOSITORY", ""),
        help="Target owner/repo to check for existing custom-<tag> releases (defaults to GITHUB_REPOSITORY)",
    )
    parser.add_argument(
        "--upstream-tag",
        default=os.environ.get("UPSTREAM_TAG", ""),
        help="Optional explicit upstream release tag to build or roll back to (bypasses cooldown)",
    )
    args = parser.parse_args()

    config = json.loads(args.config.read_text(encoding="utf-8"))
    upstream_repo = config["upstream_repo"]
    cooldown_hours = float(config["cooldown_hours"])
    include_prereleases = bool(config.get("include_prereleases", False))

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or None
    force_build = os.environ.get("FORCE_BUILD", "false").strip().lower() == "true"
    requested_tag = args.upstream_tag.strip()

    if requested_tag:
        selected = fetch_release_by_tag(upstream_repo, requested_tag, token)
    else:
        selected = find_latest_eligible_release(upstream_repo, include_prereleases, token)

    upstream_tag = str(selected["tag_name"])
    custom_tag = f"custom-{upstream_tag}"
    safe_tag = sanitize_tag_for_filename(upstream_tag)
    ipa_filename = f"Plozz-Custom-tvOS-{safe_tag}.ipa"
    published_raw = selected.get("published_at") or selected.get("created_at")
    if not published_raw:
        raise RuntimeError(f"Upstream release {upstream_tag!r} has no published_at timestamp")
    published_at = parse_iso8601(str(published_raw))
    now = datetime.now(timezone.utc)
    age_hours = (now - published_at).total_seconds() / 3600.0

    already_published = False
    if args.target_repo:
        already_published = release_tag_exists(args.target_repo, custom_tag, token)
    else:
        print(
            "Warning: GITHUB_REPOSITORY / --target-repo not set; skipping existing-release check.",
            file=sys.stderr,
        )

    cooldown_met = bool(requested_tag) or (age_hours >= cooldown_hours)
    should_build = force_build or (not already_published and cooldown_met)

    outputs = {
        "should_build": "true" if should_build else "false",
        "upstream_tag": upstream_tag,
        "custom_tag": custom_tag,
        "ipa_filename": ipa_filename,
        "latest_ipa_filename": LATEST_IPA_FILENAME,
    }
    write_github_outputs(outputs)

    selection_mode = (
        "explicit tag"
        if requested_tag
        else ("latest release (incl. prereleases)" if include_prereleases else "latest stable")
    )
    print(f"Upstream repo:       {upstream_repo}")
    print(f"Selection mode:      {selection_mode}")
    print(f"Selected tag:        {upstream_tag}")
    print(f"Custom release tag:  {custom_tag}")
    print(f"IPA filename:        {ipa_filename}")
    print(f"Latest IPA alias:    {LATEST_IPA_FILENAME}")
    print(f"Published at (UTC):  {published_at.isoformat()}")
    print(f"Release age (hours): {age_hours:.2f} (cooldown: {cooldown_hours:.0f}h)")
    print(f"Already published:   {already_published}")
    print(f"Force build:         {force_build}")
    print(f"Should build:        {outputs['should_build']}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)

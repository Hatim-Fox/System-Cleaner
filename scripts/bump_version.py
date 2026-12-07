#!/usr/bin/env python3
import os
import re
import argparse
import sys

def bump_version(file_path, pattern):
    if not os.path.exists(file_path):
        print(f"[Error] File not found: {file_path}")
        sys.exit(1)

    with open(file_path, "r", encoding="utf-8") as f:
        content = f.read()

    # The pattern should have 3 capture groups for (major, minor, patch)
    # Example: r'VERSION\s*=\s*"(\d+)\.(\d+)\.(\d+)"'
    match = re.search(pattern, content)
    if not match:
        print(f"[Error] Could not find version matching pattern in {file_path}")
        sys.exit(1)

    major, minor, patch = match.groups()
    new_patch = int(patch) + 1
    old_version_str = f'"{major}.{minor}.{patch}"'
    new_version_str = f'"{major}.{minor}.{new_patch}"'
    
    full_match = match.group(0)
    new_full_match = full_match.replace(old_version_str, new_version_str)
    new_content = content.replace(full_match, new_full_match)
    
    with open(file_path, "w", encoding="utf-8") as f:
        f.write(new_content)
    
    print(f"Version bumped: v{major}.{minor}.{patch} -> v{major}.{minor}.{new_patch}")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Auto-increment patch version in a file.")
    parser.add_argument("file", help="Path to the file containing the version")
    parser.add_argument("--pattern", default=r'version\s*=\s*"(\d+)\.(\d+)\.(\d+)"', 
                        help="Regex pattern to find the version. Must contain 3 capture groups for major, minor, patch.")
    
    args = parser.parse_args()
    bump_version(args.file, args.pattern)

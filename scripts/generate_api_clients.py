#!/usr/bin/env python3
"""
generate_api_clients.py

Generates typed API clients from OpenAPI specs using openapi-generator-cli.
Supports multiple generator targets: dart-dio, typescript-axios, javascript, etc.

Reads specs from api-specs/*_openapi.json in the parent project by default, or
from the repeatable --spec-dir DIR option (which replaces the default lookup;
every given directory must exist). Relative --spec-dir and --output-dir paths
resolve against the current working directory.
Generates into generated/{language}/{domain}/ (gitignored, never committed),
or into {language}/{domain}/ under --output-dir DIR when given. Existing output
directories for the generated domains are replaced on each run.
dart-dio packages are generated with pubName={domain}_api so multiple domains
can coexist as path dependencies, and are finished in place (SDK floor, enum
fixes, build_runner) so they compile without manual patches.

Usage:
    python3 scripts/generate_api_clients.py                     # all generators, all specs
    python3 scripts/generate_api_clients.py -g typescript-axios # specific generator
    python3 scripts/generate_api_clients.py -g dart-dio -s gsm  # specific generator + spec
    python3 scripts/generate_api_clients.py -g dart-dio \
        --output-dir ../generated \
        --spec-dir ../api-specs \
        --spec-dir ../backend/json
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path


# Generator configurations — add new targets here.
# Additional properties are str.format-ed with the domain name.
GENERATORS = {
    "dart-dio": {
        "output_dir": "dart",
        "additional_properties": [
            "serializationLibrary=json_serializable",
            "pubName={domain}_api",
        ],
    },
    "typescript-axios": {
        "output_dir": "typescript",
        "additional_properties": [
            "npmName=@geniusventures/api-client",
            "supportsES6=true",
        ],
    },
    "javascript": {
        "output_dir": "javascript",
        "additional_properties": [
            "usePromises=true",
            "emitModelMethods=true",
        ],
    },
    "python": {
        "output_dir": "python",
        "additional_properties": [
            "packageName={domain}_api",
        ],
    },
}

# Generators that turn the domain into a package name (dart-dio pubName,
# python packageName); runs including one of them enforce identifier-safe
# domains.
PACKAGE_NAME_GENERATORS = {"dart-dio", "python"}


def find_openapi_generator():
    """Find openapi-generator-cli on the system."""
    if shutil.which("openapi-generator-cli"):
        return "openapi-generator-cli"
    candidates = [
        Path.home() / "Library" / "pnpm" / "bin" / "openapi-generator-cli",
        Path.home() / ".local" / "bin" / "openapi-generator-cli",
        Path.home() / "node_modules" / ".bin" / "openapi-generator-cli",
    ]
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def collect_specs(spec_dirs, require_package_names, explicit_dirs):
    """Discover (domain, path) pairs for *_openapi.json specs under spec_dirs.

    Directories are scanned in the order given, sorted within each; a spec
    reached through more than one directory is yielded once. Exits with an
    error naming the directory when one is missing, and naming the file on
    an empty domain, on a dot-only domain ("." or "..", which would escape
    the output directory), on a domain that is not a valid package name when
    require_package_names is set (the domain becomes the dart-dio pubName or
    the python packageName), and when two specs resolve to the same domain.
    """
    for directory in spec_dirs:
        if not directory.is_dir():
            if explicit_dirs:
                print(f"ERROR: --spec-dir not found: {directory}", file=sys.stderr)
            else:
                print(f"ERROR: Spec directory not found at {directory}", file=sys.stderr)
                print("Create api-specs/ in the parent project or pass --spec-dir DIR.", file=sys.stderr)
            sys.exit(1)

    spec_files = []
    seen_paths = set()
    for directory in spec_dirs:
        for path in sorted(directory.glob("*_openapi.json")):
            resolved = path.resolve()
            if resolved not in seen_paths:
                seen_paths.add(resolved)
                spec_files.append(path)

    domain_sources = {}
    for path in spec_files:
        domain = path.stem.replace("_openapi", "")
        if not domain:
            print(f"ERROR: empty domain from spec filename: {path}", file=sys.stderr)
            sys.exit(1)
        if domain in (".", ".."):
            print(f"ERROR: invalid domain '{domain}' from spec filename: {path} "
                  "(dot-only domains would escape the output directory)",
                  file=sys.stderr)
            sys.exit(1)
        if require_package_names and not re.fullmatch(r"[a-z][a-z0-9_]*", domain):
            print(f"ERROR: invalid domain '{domain}' from spec filename: {path} "
                  "(dart-dio and python turn the domain into a package name "
                  "(pubName/packageName), so it must be lowercase letters, digits "
                  "and underscores, starting with a letter)",
                  file=sys.stderr)
            sys.exit(1)
        if domain in domain_sources:
            print(f"ERROR: duplicate domain '{domain}': "
                  f"{domain_sources[domain]} and {path}", file=sys.stderr)
            sys.exit(1)
        domain_sources[domain] = path
    return list(domain_sources.items())


# openapi-generator's dart-dio template pins an SDK floor older than what
# the json_serializable output requires; bump it to that floor.
SDK_CONSTRAINT = re.compile(r"sdk: '>=3\.[0-8]\.[0-9]* <4\.0\.0'")
SDK_CONSTRAINT_FIX = "sdk: '>=3.9.0 <4.0.0'"
# The dart-dio template calls a private enum constructor it never emits;
# the enum member itself is the constant.
ENUM_CONSTRUCTOR = re.compile(r"const ([A-Za-z0-9_]*)\._\('([A-Za-z0-9_]*)'\)")
# json_serializable falls back to the raw wire value for nullable enum
# defaults; the decode map identifies the enum constant.
ENUM_DEFAULT = re.compile(
    r"(\$enumDecodeNullable\(\s*_\$(\w+)EnumMap,\s*v,?\s*\))\s*\?\?\s*'(\w+)'"
)


def postprocess_dart_package(output_dir):
    """Finish a freshly generated dart-dio package in place so it compiles.

    Fixes the two generator defects above, builds the serialized models with
    build_runner, then fixes the json_serializable defect in the .g.dart
    files that build run wrote. Returns True on success; on failure prints
    the failing command's stderr and returns False.
    """
    pubspec = output_dir / "pubspec.yaml"
    pubspec.write_text("".join(
        SDK_CONSTRAINT.sub(SDK_CONSTRAINT_FIX, line, count=1)
        for line in pubspec.read_text().splitlines(keepends=True)
    ))

    model_dir = output_dir / "lib" / "src" / "model"

    def rewrite(pattern, replacement):
        for dart_file in model_dir.glob("*.dart"):
            source = dart_file.read_text()
            fixed = pattern.sub(replacement, source)
            if fixed != source:
                dart_file.write_text(fixed)

    rewrite(ENUM_CONSTRUCTOR, r"\1.\2")

    for command in (
        ["dart", "pub", "get"],
        ["dart", "run", "build_runner", "build", "--delete-conflicting-outputs"],
    ):
        result = subprocess.run(command, cwd=output_dir, capture_output=True, text=True)
        if result.returncode != 0:
            print(f"ERROR: {' '.join(command)} failed:\n{result.stderr.strip()}",
                  file=sys.stderr)
            return False

    # The *.dart glob now also matches the .g.dart files build_runner wrote,
    # which is where this defect lives.
    rewrite(ENUM_DEFAULT, r"\1 ?? \2.\3")
    return True


def main():
    parser = argparse.ArgumentParser(
        description="Generate typed API clients from OpenAPI specs"
    )
    parser.add_argument(
        "-g", "--generator",
        choices=list(GENERATORS.keys()),
        help="Specific generator to run (default: all)"
    )
    parser.add_argument(
        "-s", "--spec",
        help="Specific spec to generate (without _openapi.json suffix, e.g. 'gsm')"
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Write clients to DIR/{language}/{domain}/ instead of generated/ inside the scaffold root"
    )
    parser.add_argument(
        "--spec-dir",
        action="append",
        type=Path,
        default=None,
        metavar="DIR",
        help="Read OpenAPI specs from DIR (repeatable; replaces the default parent-project api-specs lookup)"
    )
    args = parser.parse_args()

    script_dir = Path(__file__).resolve().parent
    scaffold_root = script_dir.parent  # frontend/ submodule root
    project_root = scaffold_root.parent  # parent project root

    if args.spec_dir:
        spec_dirs = args.spec_dir
    else:
        spec_dirs = [project_root / "api-specs"]
    output_base = args.output_dir if args.output_dir is not None else scaffold_root / "generated"

    openapi_gen = find_openapi_generator()
    if openapi_gen is None:
        print("ERROR: openapi-generator-cli not found.", file=sys.stderr)
        print("Install with: pnpm install -g @openapitools/openapi-generator-cli", file=sys.stderr)
        sys.exit(1)

    generators_to_run = [args.generator] if args.generator else list(GENERATORS.keys())
    # dart-dio and python turn the domain into a package name (pubName /
    # packageName); other generators only use the domain as a directory
    # name, so the identifier rule is imposed only when one of them runs.
    require_package_names = bool(PACKAGE_NAME_GENERATORS.intersection(generators_to_run))
    if "dart-dio" in generators_to_run and shutil.which("dart") is None:
        print("ERROR: dart not found on PATH; it is required to finish dart-dio packages.",
              file=sys.stderr)
        sys.exit(1)

    specs = collect_specs(spec_dirs, require_package_names, explicit_dirs=bool(args.spec_dir))

    print(f"Using openapi-generator-cli: {openapi_gen}")
    for directory in spec_dirs:
        print(f"Spec directory: {directory}")
    print(f"Output directory: {output_base}")
    print()

    if args.spec:
        specs = [(domain, path) for domain, path in specs if domain == args.spec]

    if not specs:
        if args.spec:
            print(f"ERROR: No *_openapi.json spec matches -s {args.spec} "
                  f"(expected {args.spec}_openapi.json among the discovered specs).",
                  file=sys.stderr)
        else:
            print("ERROR: No *_openapi.json specs found.", file=sys.stderr)
        sys.exit(1)

    total_count = 0
    failed_domains = []
    for gen_name in generators_to_run:
        gen_config = GENERATORS[gen_name]
        gen_output_dir = output_base / gen_config["output_dir"]

        for domain, spec in specs:
            output_dir = gen_output_dir / domain

            print(f"[{gen_name}] Generating {domain}...")

            if output_dir.exists():
                shutil.rmtree(output_dir)

            cmd = [
                openapi_gen, "generate",
                "-i", str(spec),
                "-g", gen_name,
                "-o", str(output_dir),
                "--skip-validate-spec",
            ]
            for prop in gen_config["additional_properties"]:
                cmd.extend(["--additional-properties", prop.format(domain=domain)])

            result = subprocess.run(cmd, capture_output=True, text=True)

            if result.returncode != 0:
                print(f"  ERROR: Generation failed for {domain}: {result.stderr.strip()}", file=sys.stderr)
                failed_domains.append(f"{gen_name}/{domain}")
                continue

            if gen_name == "dart-dio" and not postprocess_dart_package(output_dir):
                failed_domains.append(f"{gen_name}/{domain}")
                continue

            total_count += 1
            print(f"  ✓ {gen_name}/{domain}")

    if failed_domains:
        print(f"\nGenerated {total_count} client(s); failed: {', '.join(failed_domains)}", file=sys.stderr)
        sys.exit(1)
    print(f"\nGenerated {total_count} client(s).")


if __name__ == "__main__":
    main()

"""Fail closed when externally sourced container images are not digest pinned."""

import re
import shlex
from pathlib import Path

import yaml

PINNED = re.compile(r"[^\s@]+@sha256:[0-9a-f]{64}\Z")
LOCAL_IMAGE = re.compile(r"shapeops(?::[^\s@]+)?\Z")
RUN_OPTIONS_WITH_VALUE = {
    "-e", "--env", "--entrypoint", "-l", "--label", "--mount", "--name",
    "--network", "-p", "--publish", "--platform", "-u", "--user", "-v",
    "--volume", "-w", "--workdir",
}


class ComposeLoader(yaml.SafeLoader):
    """Ignore Compose-specific merge tags while retaining their YAML values."""


def _construct_compose_tag(loader: ComposeLoader, _tag: str, node: yaml.Node) -> object:
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node)
    return loader.construct_scalar(node)


ComposeLoader.add_multi_constructor("!", _construct_compose_tag)


def load_compose(path: Path) -> dict:
    return yaml.load(path.read_text(), Loader=ComposeLoader)


def image_violations(dockerfile: str, compose_files: dict[str, dict], workflow: str) -> list[str]:
    """Return source locations that use mutable remote image references."""
    errors: list[str] = []
    for line_number, line in enumerate(dockerfile.splitlines(), start=1):
        words = shlex.split(line, comments=True)
        if not words or words[0].upper() != "FROM":
            continue
        image = next((word for word in words[1:] if not word.startswith("--")), "")
        if image.lower() != "scratch" and not PINNED.fullmatch(image):
            errors.append(f"Dockerfile:{line_number}: remote base image must include an immutable sha256 digest: {image}")

    for compose_path, compose in compose_files.items():
        for service, config in compose.get("services", {}).items():
            image = config.get("image")
            if image and not LOCAL_IMAGE.fullmatch(image) and not PINNED.fullmatch(image):
                errors.append(f"{compose_path}: service {service} image must include an immutable sha256 digest: {image}")

    for line_number, line in enumerate(workflow.splitlines(), start=1):
        match = re.search(r"\bdocker\s+run\b", line)
        if not match:
            continue
        try:
            words = shlex.split(line[match.start():])
        except ValueError:
            errors.append(f"quality workflow:{line_number}: cannot parse docker run command")
            continue
        index = 2
        image = ""
        while index < len(words):
            word = words[index]
            if word.startswith("-"):
                option, separator, _ = word.partition("=")
                index += 1
                if not separator and option in RUN_OPTIONS_WITH_VALUE:
                    index += 1
                continue
            image = word
            break
        if image and not LOCAL_IMAGE.fullmatch(image) and not PINNED.fullmatch(image):
            errors.append(f"quality workflow:{line_number}: docker run image must include an immutable sha256 digest: {image}")
    return errors


def main() -> int:
    errors = image_violations(
        Path("Dockerfile").read_text(),
        {
            path.as_posix(): load_compose(path)
            for path in (Path("compose.yaml"), *Path("monitoring").glob("compose*.yaml"))
        },
        Path(".github/workflows/quality.yml").read_text(),
    )
    for error in errors:
        print(error)
    if not errors:
        print("Dockerfile, Compose and CI remote images are digest pinned")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())

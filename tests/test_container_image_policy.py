from copy import deepcopy
from pathlib import Path

import pytest

from scripts.container_image_policy import image_violations, load_compose


@pytest.fixture
def sources():
    return (
        Path("Dockerfile").read_text(),
        {
            path.as_posix(): load_compose(path)
            for path in (Path("compose.yaml"), *Path("monitoring").glob("compose*.yaml"))
        },
        Path(".github/workflows/quality.yml").read_text(),
    )


def test_all_remote_container_images_are_digest_pinned(sources):
    assert image_violations(*sources) == []


@pytest.mark.parametrize("reference", ["node:22-bookworm-slim", "ubuntu:26.04", "node:latest"])
def test_unpinned_dockerfile_base_is_rejected(sources, reference):
    dockerfile, compose, workflow = sources
    dockerfile = dockerfile.replace(dockerfile.splitlines()[0].split()[1], reference, 1)
    assert any("Dockerfile:1" in error for error in image_violations(dockerfile, compose, workflow))


def test_unpinned_compose_image_is_rejected(sources):
    dockerfile, compose, workflow = sources
    compose = deepcopy(compose)
    compose["compose.yaml"]["services"]["prometheus"]["image"] = "prom/prometheus:v3.5.0"
    assert any("service prometheus" in error for error in image_violations(dockerfile, compose, workflow))


def test_unpinned_monitoring_compose_image_is_rejected(sources):
    dockerfile, compose, workflow = sources
    compose = deepcopy(compose)
    compose["monitoring/compose.ci.yaml"]["services"]["shapeops"]["image"] = "grafana/grafana:latest"
    assert any("monitoring/compose.ci.yaml" in error for error in image_violations(dockerfile, compose, workflow))


def test_unpinned_docker_run_image_is_rejected(sources):
    dockerfile, compose, workflow = sources
    workflow = workflow.replace("aquasec/trivy:0.76.0@sha256:", "aquasec/trivy:0.76.0")
    assert any("docker run image" in error for error in image_violations(dockerfile, compose, workflow))


def test_local_build_tags_are_allowed(sources):
    dockerfile, compose, workflow = sources
    workflow += "\n      - run: docker run shapeops:ci image"
    compose["compose.yaml"]["services"]["shapeops"]["image"] = "shapeops:local"
    assert image_violations(dockerfile, compose, workflow) == []

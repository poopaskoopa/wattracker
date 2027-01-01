#!/usr/bin/env python3
"""Check that the deployed cloud image was published from the intended commit."""

import argparse
import hashlib
import http.client
import importlib.util
import json
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

IMAGE = "ghcr.io/poopaskoopa/wattracker-cloud"
REPOSITORY = "poopaskoopa/wattracker"
WORKFLOW = "cloud-publish.yml"
_IMAGE_RE = re.compile(rf"^{re.escape(IMAGE)}@sha256:([0-9a-fA-F]{{64}})$")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_REGISTRY, _, _IMAGE_NAME = IMAGE.partition("/")
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
_BUILDER_RE = re.compile(
    rf"https://github\.com/{re.escape(REPOSITORY)}/actions/runs/([0-9]+)/attempts/([0-9]+)"
)
_PROVENANCE_TYPE = "https://slsa.dev/provenance/v1"
_MANIFEST_TYPES = (
    "application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json"
)
_MAX_REGISTRY_BYTES = 4 * 1024 * 1024


class DriftError(Exception):
    """A safe, user-facing checker failure."""


def _load_cloud_parameters():
    """The module beside this file, however this file itself was loaded."""

    path = Path(__file__).resolve().parent / "cloud_parameters.py"
    spec = importlib.util.spec_from_file_location("cloud_parameters", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cloud_parameters = _load_cloud_parameters()


def run_gh(args):
    try:
        result = subprocess.run(
            ["gh", *args], capture_output=True, text=True, check=False
        )
    except OSError as exc:
        raise DriftError("could not run gh; install and authenticate GitHub CLI") from exc
    if result.returncode:
        raise DriftError(f"gh failed while running {args[0]}")
    return result.stdout


def read_image_reference(parameter_file):
    try:
        parameters = cloud_parameters.load(parameter_file)
    except cloud_parameters.ParameterError as exc:
        raise DriftError(f"cannot use the parameter file: {exc}") from None
    if parameters.read_image is None or parameters.sync_image is None:
        raise DriftError("parameter file must define readImage and syncImage")
    if parameters.read_image != parameters.sync_image:
        raise DriftError("readImage and syncImage must be the same image reference")
    match = _IMAGE_RE.fullmatch(parameters.read_image)
    if not match:
        raise DriftError("image reference must be the exact GHCR image with a full sha256 digest")
    return parameters.read_image, match.group(1).lower()


def _run_records():
    try:
        records = json.loads(run_gh([
            "run", "list", "--workflow", WORKFLOW, "--branch", "main",
            "--status", "success", "--limit", "1000", "--json", "databaseId,headSha",
        ]))
    except json.JSONDecodeError as exc:
        raise DriftError("gh returned invalid workflow-run data") from exc
    if not isinstance(records, list):
        raise DriftError("gh returned invalid workflow-run data")
    return records


class _HttpsOnlyRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://"):
            raise DriftError("the image registry redirected to an insecure address")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch(url, *, token=None, accept=None):
    """GET a public registry URL. Only an anonymous pull token is ever sent."""
    request = urllib.request.Request(url)
    if accept:
        request.add_header("Accept", accept)
    if token:
        # Unredirected: blob downloads redirect to a storage host.
        request.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.build_opener(_HttpsOnlyRedirects).open(request, timeout=30) as response:
            body = response.read(_MAX_REGISTRY_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise DriftError("pinned digest was not found in the image registry") from exc
        raise DriftError(f"the image registry answered HTTP {exc.code}; try again later") from exc
    except (OSError, http.client.HTTPException) as exc:
        raise DriftError("could not reach the image registry; try again later") from exc
    if len(body) > _MAX_REGISTRY_BYTES:
        raise DriftError("the image registry returned an oversized document")
    return body


def _fetch_verified(kind, digest, token):
    """Fetch content-addressed JSON and check that it is what the digest names."""
    if not isinstance(digest, str) or not _DIGEST_RE.fullmatch(digest):
        raise DriftError("the pinned image has invalid build provenance")
    body = _fetch(
        f"https://{_REGISTRY}/v2/{_IMAGE_NAME}/{kind}/{digest}",
        token=token,
        accept=_MANIFEST_TYPES if kind == "manifests" else None,
    )
    if f"sha256:{hashlib.sha256(body).hexdigest()}" != digest:
        raise DriftError("the image registry returned content that does not match its digest")
    return json.loads(body)


def _only(items):
    (item,) = items
    return item


def _image_provenance(digest):
    """Return the run ID, attempt and commits the pinned image says built it.

    Everything is reached by hash from the pinned digest, so a moved or rebuilt
    tag cannot change the answer.
    """
    try:
        token = json.loads(_fetch(
            f"https://{_REGISTRY}/token?service={_REGISTRY}&scope=repository:{_IMAGE_NAME}:pull"
        ))["token"]
        index = _fetch_verified("manifests", f"sha256:{digest}", token)
        attestation = _only(
            entry for entry in index["manifests"]
            if entry.get("annotations", {}).get("vnd.docker.reference.type")
            == "attestation-manifest"
        )
        image = attestation["annotations"]["vnd.docker.reference.digest"]
        if image not in [entry["digest"] for entry in index["manifests"]]:
            raise ValueError
        layer = _only(
            entry for entry in _fetch_verified("manifests", attestation["digest"], token)["layers"]
            if entry.get("annotations", {}).get("in-toto.io/predicate-type") == _PROVENANCE_TYPE
        )
        statement = _fetch_verified("blobs", layer["digest"], token)
        if statement["predicateType"] != _PROVENANCE_TYPE or image not in [
            f"sha256:{subject['digest']['sha256']}" for subject in statement["subject"]
        ]:
            raise ValueError
        predicate = statement["predicate"]
        run = _BUILDER_RE.fullmatch(predicate["runDetails"]["builder"]["id"])
        if run is None:
            raise ValueError
        # The checked-out revision, and the commit baked into the image. The
        # first published images predate the build argument.
        claimed = {
            predicate["runDetails"]["metadata"]["buildkit_metadata"]["vcs"]["revision"],
        }
        arguments = predicate["buildDefinition"]["externalParameters"]["request"].get("args", {})
        if "build-arg:WATTRACKER_CLOUD_COMMIT" in arguments:
            claimed.add(arguments["build-arg:WATTRACKER_CLOUD_COMMIT"])
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise DriftError("the pinned image has invalid build provenance") from exc
    return int(run.group(1)), int(run.group(2)), claimed


def resolve_published_run(digest):
    """Map a pinned digest to the successful main publishing run that built it.

    This reads the image's provenance and the run's metadata, never its log:
    logs expire after 90 days while the image is still deployed. The commit
    comes from the run; the image only has to agree with it. Provenance is not
    a signature check, which stays with the cosign command in DEPLOY.md.
    """
    run_id, attempt, claimed = _image_provenance(digest)
    # The exact attempt: a re-run has its own result and its own digest.
    try:
        run = json.loads(run_gh([
            "api", f"repos/{REPOSITORY}/actions/runs/{run_id}/attempts/{attempt}",
        ]))
        genuine = (
            run["id"] == run_id
            and run["run_attempt"] == attempt
            and run["path"] == f".github/workflows/{WORKFLOW}"
            and run["head_branch"] == "main"
            and run["event"] in {"push", "workflow_dispatch"}
            and run["repository"]["full_name"] == REPOSITORY
            and run["head_repository"]["full_name"] == REPOSITORY
            and run["status"] == "completed"
            and run["conclusion"] == "success"
        )
        head_sha = run["head_sha"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise DriftError("gh returned invalid workflow-run data") from exc
    if not genuine:
        raise DriftError("pinned digest was not built by a successful main publishing run")
    if not isinstance(head_sha, str) or not _SHA_RE.fullmatch(head_sha) or claimed != {head_sha}:
        raise DriftError("the pinned image and its publishing run name different commits")
    return run_id, head_sha.lower()


def compare_to_main(published_sha):
    try:
        main_sha = json.loads(run_gh(["api", f"repos/{REPOSITORY}/commits/main"]))["sha"]
        comparison = json.loads(run_gh(["api", f"repos/{REPOSITORY}/compare/{published_sha}...main"]))
        ahead, behind = comparison["ahead_by"], comparison["behind_by"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise DriftError("gh returned invalid commit comparison data") from exc
    if not isinstance(main_sha, str) or not _SHA_RE.fullmatch(main_sha):
        raise DriftError("gh returned an invalid main commit")
    if not isinstance(ahead, int) or not isinstance(behind, int):
        raise DriftError("gh returned invalid commit comparison data")
    return main_sha.lower(), ahead, behind


def check(parameter_file, deployment_commit=None):
    image_ref, digest = read_image_reference(parameter_file)
    if deployment_commit is not None and not _SHA_RE.fullmatch(deployment_commit):
        raise DriftError("deployment commit must be a full 40-character commit SHA")
    run_id, published_sha = resolve_published_run(digest)
    if deployment_commit is not None:
        if published_sha != deployment_commit.lower():
            raise DriftError("pinned digest was published from a different commit")
    main_sha, main_ahead, main_behind = compare_to_main(published_sha)
    return {"image_ref": image_ref, "run_id": run_id, "published_sha": published_sha,
            "main_sha": main_sha, "main_ahead": main_ahead, "main_behind": main_behind}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("parameter_file", type=Path)
    parser.add_argument("--deployment-commit", help="full 40-character commit SHA")
    args = parser.parse_args(argv)
    try:
        result = check(args.parameter_file, args.deployment_commit)
    except DriftError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"image: {result['image_ref']}")
    print(f"published commit: {result['published_sha']}")
    print(f"main commit: {result['main_sha']}")
    print(f"publishing run: {result['run_id']}")
    print(f"main ahead: {result['main_ahead']}; main behind: {result['main_behind']}")
    print("status: drift" if result["main_ahead"] or result["main_behind"] else "status: current")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

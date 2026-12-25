#!/usr/bin/env python3
"""Check that the parameter file names the images Azure is set to run.

For the emergency deployment in docs/cloudflare-front-door.md, which skips
scripts/deploy_cloud.py.  It needs `az login` only: not GitHub, and not a working
app.  It only reads: its one Azure command is `az containerapp show`.
"""

import argparse
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

# The app and the setting that holds its image.
APPS = (("wattracker-read", "readImage"), ("wattracker-sync", "syncImage"))
_AZURE_TIMEOUT_SECONDS = 120


class CheckError(Exception):
    """A safe, user-facing refusal."""


def _load_drift_checker():
    path = Path(__file__).resolve().parent / "check_cloud_image_drift.py"
    spec = importlib.util.spec_from_file_location("cloud_image_drift", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


drift_checker = _load_drift_checker()


def azure_image(app, resource_group):
    """The one image an app is set to run, or an error.  Never raw output."""

    try:
        result = subprocess.run(
            [
                "az", "containerapp", "show", "--name", app,
                "--resource-group", resource_group,
                "--query", "properties.template.containers[].image", "--output", "tsv",
            ],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
            timeout=_AZURE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise CheckError(f"Azure did not answer in time about {app}") from None
    except (OSError, UnicodeDecodeError):
        raise CheckError("could not run the Azure CLI (az)") from None
    if result.returncode:
        raise CheckError(
            f"could not ask Azure about {app}; check `az login` and the resource group"
        )
    lines = result.stdout.splitlines()
    if len(lines) != 1 or not drift_checker._IMAGE_RE.fullmatch(lines[0]):
        raise CheckError(f"Azure did not name exactly one published image for {app}")
    return lines[0]


def check(parameter_file, resource_group):
    """Compare read with read and sync with sync; raise unless both are the same."""

    if (
        not resource_group
        or resource_group.startswith("-")
        or any(ord(char) < 0x21 for char in resource_group)
    ):
        raise CheckError("set RESOURCE_GROUP, or pass a valid --resource-group")
    try:
        before = drift_checker.cloud_parameters.read(parameter_file)
        wanted, _digest = drift_checker.read_image_reference(parameter_file)
    except drift_checker.cloud_parameters.ParameterError as exc:
        raise CheckError(f"cannot use the parameter file: {exc}") from None
    except drift_checker.DriftError as exc:
        raise CheckError(str(exc)) from None
    # read_image_reference() refuses a file whose two images are not the same one.
    in_file = {"readImage": wanted, "syncImage": wanted}
    in_azure = {setting: azure_image(app, resource_group) for app, setting in APPS}
    try:
        edited = drift_checker.cloud_parameters.read(parameter_file) != before
    except drift_checker.cloud_parameters.ParameterError:
        edited = True
    if edited:
        raise CheckError("the parameter file was edited during the check; run it again")
    if in_azure == in_file:
        return
    found = "\n".join(f"  {app}: {in_azure[setting]}" for app, setting in APPS)
    if in_azure["readImage"] != in_azure["syncImage"]:
        raise CheckError(
            f"the two apps run different images:\n{found}\n"
            "Do not copy one to the other. Follow \"The two apps run different images\" "
            "in docs/cloudflare-front-door.md"
        )
    raise CheckError(f"the parameter file names another image than Azure runs:\n{found}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("parameter_file", type=Path)
    parser.add_argument("--resource-group", default=os.environ.get("RESOURCE_GROUP", ""))
    args = parser.parse_args(argv)
    try:
        check(args.parameter_file, args.resource_group)
    except CheckError as exc:
        print(f"error: {exc}\nSTOP: do not deploy this file with az.", file=sys.stderr)
        return 1
    print("Azure is set to run the images in readImage and syncImage.")
    print("match")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

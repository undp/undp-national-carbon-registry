#!/usr/bin/env python3
"""Prepare explicit build inputs and build registry images without network access."""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import tarfile
import tempfile
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SERVICES = {"web": Path("web"), "backend": Path("backend/services")}
DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def hashes(root):
    result = {}
    for path in sorted(root.rglob("*")):
        require(not path.is_symlink() and not getattr(path, "is_junction", lambda: False)(), "Links are not allowed in the input bundle")
        if path.is_file() and path != root / "manifest.json":
            result[path.relative_to(root).as_posix()] = sha(path)
        else:
            require(path.is_dir() or path == root / "manifest.json", "Unexpected bundle entry")
    return result


def dependency_hashes(source):
    return {str(p / name).replace("\\", "/"): sha(source / p / name)
            for p in SERVICES.values() for name in ("package.json", "yarn.lock", "Dockerfile.offline")}


def verify_bundle(kit, source):
    require(kit.is_dir() and not kit.is_symlink(), "Expected a local input bundle")
    require((kit / "manifest.json").is_file() and not (kit / "manifest.json").is_symlink(),
            "Missing bundle manifest")
    manifest = read_json(kit / "manifest.json")
    require(manifest.get("schema") == 1 and manifest.get("platform") == "linux/amd64",
            "Unsupported bundle format or platform")
    require(hashes(kit) == manifest.get("files"), "Bundle checksum mismatch")
    require(dependency_hashes(source) == manifest.get("dependencies"),
            "Dependency manifests, lockfiles or offline Dockerfiles changed; prepare a new bundle")
    images = manifest.get("images", {})
    require(set(images) == {"node", "nginx"}, "Missing base image descriptors")
    for name, digest in images.items():
        require(isinstance(digest, str) and DIGEST.fullmatch(digest), "Invalid OCI digest")
        index = read_json(kit / (name + "-oci") / "index.json")
        require(len(index["manifests"]) == 1 and index["manifests"][0]["digest"] == digest,
                "OCI index differs from manifest")
    return manifest


def export_oci(archive, dest):
    """Select Linux/amd64 from a Docker image save archive containing OCI data."""
    blobs = dest / "blobs" / "sha256"
    blobs.mkdir(parents=True)
    with tarfile.open(archive) as tar:
        members = {}
        for member in tar:
            if member.isfile():
                name = member.name.removeprefix("./")
                require(name not in members, "Duplicate OCI archive member")
                members[name] = member

        def metadata(name):
            return json.load(tar.extractfile(members[name]))

        def blob(descriptor, as_json=False):
            digest = descriptor["digest"]
            require(DIGEST.fullmatch(digest), "Unsupported OCI digest")
            target = blobs / digest[7:]
            if not target.exists():
                with tar.extractfile(members["blobs/sha256/" + digest[7:]]) as src, target.open("wb") as out:
                    shutil.copyfileobj(src, out)
            require(target.stat().st_size == descriptor["size"] and sha(target) == digest[7:],
                    "Corrupt OCI blob")
            return read_json(target) if as_json else None

        require(metadata("oci-layout")["imageLayoutVersion"] == "1.0.0", "Expected OCI layout")
        found = {}

        def visit(descriptor, ancestors=()):
            platform = descriptor.get("platform", {})
            if platform.get("os") not in (None, "linux") or platform.get("architecture") not in (None, "amd64"):
                return
            digest = descriptor["digest"]
            require(digest not in ancestors, "OCI index cycle")
            obj = blob(descriptor, True)
            if "manifests" in obj:
                for child in obj["manifests"]:
                    visit(child, ancestors + (digest,))
            elif "config" in obj and "layers" in obj:
                config = blob(obj["config"], True)
                if (config.get("os"), config.get("architecture")) == ("linux", "amd64"):
                    require(config.get("rootfs", {}).get("type") == "layers", "Invalid image configuration")
                    for layer in obj["layers"]:
                        blob(layer)
                    found[digest] = descriptor

        for descriptor in metadata("index.json")["manifests"]:
            visit(descriptor)
    require(len(found) == 1, "Expected exactly one Linux/amd64 image")
    digest, descriptor = next(iter(found.items()))
    descriptor = dict(descriptor, annotations={"org.opencontainers.image.ref.name": "input"})
    write_json(dest / "index.json", {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json",
                                    "manifests": [descriptor]})
    write_json(dest / "oci-layout", {"imageLayoutVersion": "1.0.0"})
    return digest


def docker(context, *args, cwd=None, capture=False):
    return subprocess.run(["docker", "--context", context, *map(str, args)], cwd=cwd, check=True,
                          stdout=subprocess.PIPE if capture else None, text=capture).stdout


def preflight(context):
    data = json.loads(docker(context, "context", "inspect", context, capture=True))[0]
    endpoint = data["Endpoints"]["docker"]["Host"]
    require(endpoint.startswith(("unix://", "npipe:////./pipe/")), "A local Docker engine is required")
    info = json.loads(docker(context, "info", "--format", "{{json .}}", capture=True))
    require(info["OSType"] == "linux" and info["Architecture"] in ("amd64", "x86_64"),
            "A Linux/amd64 engine is required")


def snapshot(source, archive):
    # Only committed files: do not copy local .env files, caches or working-tree artifacts.
    subprocess.run(["git", "-C", str(ROOT), "archive", "--format=tar", "-o", str(archive),
                    "HEAD", "web", "backend/services", ".dockerignore"], check=True)
    source.mkdir()
    with tarfile.open(archive) as tar:
        names = set()
        for member in tar.getmembers():
            require(member.isfile() or member.isdir(), "Unexpected non-regular source archive entry")
            key = member.name.casefold().rstrip("/")
            require(key not in names, "Case-insensitive source archive collision")
            names.add(key)
        tar.extractall(source, filter="data")
    for service in SERVICES.values():
        for name in ("node_modules", "dist"):
            require(not (source / service / name).exists(), "Source includes prebuilt files")


PREPARE_YARN = """set -eu
mkdir /tmp/app
cp /tmp/package.json /tmp/yarn.lock /tmp/app/
cd /tmp/app
before=$(sha256sum yarn.lock)
yarn install --frozen-lockfile --non-interactive --network-timeout 120000 --cache-folder /tmp/yarn-cache
test "$before" = "$(sha256sum yarn.lock)"
cache=$(yarn cache dir --cache-folder /tmp/yarn-cache)
test "$(basename "$cache")" = v6
tar -C "$(dirname "$cache")" -czf /tmp/yarn-cache.tar.gz v6
"""
FETCH_APK = """apk update
apk fetch --recursive --output /tmp/apk python3 make g++
"""
VERIFY_APK = """apk verify /tmp/apk/*.apk
apk --no-network --repositories-file /dev/null add /tmp/apk/*.apk
tar -C /tmp/apk -czf /tmp/apk.tar.gz .
"""


def prepare_packages(context, image, source, service, dest, apk_dir=None):
    name = "registry-inputs-" + uuid.uuid4().hex[:12]
    dest.mkdir()
    script = PREPARE_YARN
    if service == "web":
        acquisition = "tar -xzf /tmp/prepared-apk.tar.gz -C /tmp/apk\n" if apk_dir else FETCH_APK
        script = "set -eu\nmkdir /tmp/apk\n" + acquisition + VERIFY_APK + "export CI=false\n" + script
    docker(context, "create", "--pull=never", "--network", "bridge", "--name", name,
           "--entrypoint", "/bin/sh", image, "-c", script)
    try:
        for filename in ("package.json", "yarn.lock"):
            docker(context, "cp", source / SERVICES[service] / filename, name + ":/tmp/" + filename)
        if service == "web" and apk_dir:
            packages = sorted(apk_dir.glob("*.apk"))
            require(packages and all(p.is_file() and not p.is_symlink() for p in packages),
                    "Expected regular signed APK files")
            archive = dest / "prepared-apk.tar.gz"
            with tarfile.open(archive, "w:gz") as tar:
                for package in packages:
                    tar.add(package, arcname=package.name, recursive=False)
            docker(context, "cp", archive, name + ":/tmp/prepared-apk.tar.gz")
            archive.unlink()
        docker(context, "start", "--attach", name)
        require(docker(context, "inspect", "--format", "{{.State.Status}} {{.State.ExitCode}}", name,
                       capture=True).strip() == "exited 0", "Package preparation did not complete")
        for filename in (["apk.tar.gz"] if service == "web" else []) + ["yarn-cache.tar.gz"]:
            docker(context, "cp", name + ":/tmp/" + filename, dest / filename)
    finally:
        docker(context, "rm", "-f", name)


def prepare(context, source, kit, refs, scratch, apk_dir):
    require(not kit.exists(), "Input bundle already exists; choose a new path")
    staging = scratch / "bundle"
    staging.mkdir()
    images = {}
    for name, ref in refs.items():
        require("@" in ref and DIGEST.fullmatch(ref.rsplit("@", 1)[1]), "Use digest-pinned base images")
        docker(context, "pull", "--platform", "linux/amd64", ref)
        archive = scratch / (name + ".tar")
        info = json.loads(docker(context, "image", "inspect", ref, capture=True))[0]
        require((info["Os"], info["Architecture"]) == ("linux", "amd64"), "Wrong base image platform")
        docker(context, "image", "save", "--platform=linux/amd64", "-o", archive, info["Id"])
        images[name] = export_oci(archive, staging / (name + "-oci"))
        archive.unlink()
    for service in SERVICES:
        prepare_packages(context, refs["node"], source, service, staging / service, apk_dir)
    write_json(staging / "manifest.json", {"schema": 1, "platform": "linux/amd64", "images": images,
                                          "base_refs": refs, "dependencies": dependency_hashes(source),
                                          "files": hashes(staging)})
    verify_bundle(staging, source)
    staging.rename(kit)
    print("Prepared input bundle; preserve it and its manifest together.")


def isolation(context, builder):
    name = "buildx_buildkit_" + builder + "0"
    mode = docker(context, "inspect", "--format", "{{.HostConfig.NetworkMode}}", name, capture=True)
    interfaces = docker(context, "exec", name, "ls", "-1", "/sys/class/net", capture=True)
    routes = docker(context, "exec", name, "cat", "/proc/net/route", capture=True)
    require(mode.strip() == "none" and interfaces.split() == ["lo"] and len(routes.splitlines()) == 1,
            "BuildKit is not isolated from external networking")


def build(context, source, kit, service, tag, build_args):
    manifest = verify_bundle(kit, source)
    builder = "registry-offline-" + uuid.uuid4().hex[:12]
    docker(context, "buildx", "create", "--name", builder, "--driver", "docker-container",
           "--driver-opt", "network=none")
    try:
        # Bootstrap may need the BuildKit image; it is outside the offline build boundary.
        docker(context, "buildx", "inspect", "--bootstrap", builder)
        isolation(context, builder)
        args = ["buildx", "build", "--builder", builder, "--platform", "linux/amd64", "--progress", "plain",
                "--no-cache", "--network=none", "--pull=false", "--load", "--tag=" + tag,
                "--file", source / SERVICES[service] / "Dockerfile.offline",
                "--build-context", "offlinenode=oci-layout://./node-oci@" + manifest["images"]["node"],
                "--build-context", "offlineinputs=./" + service]
        if service == "web":
            args += ["--build-context", "offlinenginx=oci-layout://./nginx-oci@" + manifest["images"]["nginx"]]
        allowed = set(re.findall(r"^ARG ([A-Z_0-9]+)(?:=.*)?$",
                                 (source / SERVICES[service] / "Dockerfile.offline").read_text(), re.M))
        for arg in build_args:
            key, sep, _ = arg.partition("=")
            require(sep and key in allowed, "Only explicit public Dockerfile build arguments are allowed")
            args += ["--build-arg", arg]
        docker(context, *args, source, cwd=kit)
        isolation(context, builder)
    finally:
        docker(context, "buildx", "rm", builder)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", required=True, help="Local Docker context (for example default or desktop-linux)")
    parser.add_argument("--kit", required=True, type=Path, help="Input bundle outside the checkout")
    commands = parser.add_subparsers(dest="command", required=True)
    prep = commands.add_parser("prepare")
    prep.add_argument("--node", required=True, help="Digest-pinned node:20-alpine reference")
    prep.add_argument("--nginx", required=True, help="Digest-pinned nginx:stable-alpine reference")
    prep.add_argument("--apk-dir", type=Path, help="Optional directory of previously prepared signed APK files")
    cold = commands.add_parser("build")
    cold.add_argument("service", choices=SERVICES)
    cold.add_argument("--tag", required=True)
    cold.add_argument("--build-arg", action="append", default=[])
    args = parser.parse_args()
    kit = args.kit.absolute()
    require(not kit.is_symlink() and not kit.resolve().is_relative_to(ROOT), "Keep the bundle outside the checkout")
    kit = kit.resolve()
    require(kit.parent.is_dir(), "Bundle parent directory must exist")
    preflight(args.context)
    with tempfile.TemporaryDirectory(prefix="registry-offline-", dir=kit.parent) as tmp:
        scratch = Path(tmp)
        source = scratch / "source"
        snapshot(source, scratch / "source.tar")
        if args.command == "prepare":
            prepare(args.context, source, kit, {"node": args.node, "nginx": args.nginx}, scratch, args.apk_dir)
        else:
            build(args.context, source, kit, args.service, args.tag, args.build_arg)


if __name__ == "__main__":
    main()

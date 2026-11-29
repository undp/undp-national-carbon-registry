# Optional offline container builds

This opt-in workflow separates connected dependency preparation from network-isolated
frontend and backend builds. It does not change the default Dockerfiles or Compose
workflow, and it does not implement configurable registry mirrors (#373).

## Requirements and trust boundary

Use a trusted Git checkout, Python 3.12+, Git, and a local Linux/amd64 Docker engine
with Buildx supporting OCI-layout named contexts and an OCI-formatted `docker image
save` archive. The prototype was exercised with Docker Engine 29.9.3 and Buildx
0.38.1 on Docker Desktop. Other architectures and older engines are not validated.
Allow enough disk space for the base images, APK archives, Yarn Classic v6 package
caches and build outputs. Keep the bundle outside the repository; do not commit it.

Use only trusted base images, source code and dependency inputs. APK signatures are
checked against the keys in the selected Node image. Yarn uses the committed lockfile
and its integrity metadata, with `--offline --frozen-lockfile` in the cold build.
The SHA-256 manifest detects corruption or drift against the prepared bundle; it is
not a signature or a substitute for publisher authentication. Do not build untrusted
bundles or use this workflow to distribute private packages or credentials. The build
arguments are public configuration only (in particular, Vite arguments are embedded
in the frontend). Do not pass secrets as build arguments.

## 1. Prepare inputs on a connected machine

Run from a Git checkout containing this contribution. Set the Docker context to your
local engine (`default` or `desktop-linux`, for example). The following example uses
the base image digests from the prototype. Use trusted, compatible digest-pinned
images and prepare a new bundle if you change them.

```sh
python scripts/offline/build.py --context default --kit ../registry-inputs prepare \
  --node node:20-alpine@sha256:fb4cd12c85ee03686f6af5362a0b0d56d50c58a04632e6c0fb8363f609372293 \
  --nginx nginx:stable-alpine@sha256:8eb04fe3b385090e9aa02961f77398ad09b6bf33ab07f6669a5bb7acce22c0d3
```

The connected preparation resolves Alpine packages against the selected base's
repositories. If exact signed APK files were already collected for that base, add
`--apk-dir /path/to/apk-files` to use them instead. The package directory must contain
only the intended APK inputs. The exact APK bytes and base image descriptors are
recorded in the bundle, not re-resolved during the cold build. A new preparation
can select different Alpine versions as upstream repositories evolve. A failed
preparation does not publish a bundle; the optional APK directory can be reused.

The script exports local OCI images and the two Yarn package caches, not a previously
installed project `node_modules` tree or a BuildKit layer cache. Preparation needs
network access and a working Docker bridge network. It uses only committed source
files (`git archive HEAD`), not untracked files or local environment files. The
frontend lockfile in this contribution includes previously missing entries for
`elkjs` and `reactflow` and their dependencies; existing entries are retained.

## 2. Build from the prepared inputs

```sh
python scripts/offline/build.py --context default --kit ../registry-inputs build web \
  --tag registry-web:offline --build-arg PORT=3030 \
  --build-arg VITE_APP_BACKEND=http://localhost:3000 \
  --build-arg VITE_APP_COUNTRY_NAME=CountryX

python scripts/offline/build.py --context default --kit ../registry-inputs build backend \
  --tag registry-backend:offline
```

Each command verifies the bundle and the committed dependency manifests, lockfiles
and optional Dockerfiles. It creates a dedicated `docker-container` builder with
`network=none`, checks its network mode, loopback-only interfaces and IPv4 routes,
and invokes Buildx with `--no-cache --network=none --pull=false`. All base images and
package inputs are named local contexts. The optional Dockerfiles mount the input
archives read-only during installation and remove extracted caches in the same RUN.
The temporary builder is removed afterwards; no global pruning or changes to the
selected builder are required. The caller chooses the image tags.

BuildKit bootstrap may still require access to the BuildKit image. Preload that image
where necessary; bootstrap is outside the measured isolated build boundary. Transfer
to a second completely disconnected machine and full deployment are not yet verified.
Source-only changes can reuse the bundle once committed. Changes to either dependency
manifest, lockfile or optional Dockerfile require a new bundle. If an input is missing
or an install script needs network access, the cold build must fail rather than fall
back to an online registry.

## 3. Validation

Helper unit tests (no Docker needed):

```sh
python -m unittest discover -s scripts/offline -v
```

Suggested local smoke checks after building:

```sh
docker run --rm --pull=never --network none registry-web:offline nginx -t
docker run --rm --pull=never --network none registry-backend:offline node --check dist/main.js
docker run --rm --pull=never --network none registry-backend:offline node -e 'const b=require("bcrypt"); if(!b.compareSync("test", b.hashSync("test",4))) process.exit(1)'
```

Use the project's documented local configuration and a disposable PostgreSQL instance
for an API startup test. Building images offline does not imply that every runtime
integration works offline.

### Prototype results and remaining verification

The local prototype used upstream commit `e317d00f94036c40afc08598b63cff9006c76ddb`,
a controlled repaired frontend lockfile, and separate pinned base images and inputs.
With fresh network-disabled builders and no cached build layers:

- Frontend: 30 signed APK files, 47 installed APK records, 831 installed Node package
  entries; 145 extracted runtime files matched the controlled reference. A
  source copy with a test marker rebuilt successfully; Nginx configuration and
  loopback HTTP checks passed.
- Backend: 2,046 installed Node package entries and 29 compiled files matched the
  controlled reference; the native bcrypt check passed. A source-change rebuild
  produced the expected changed main.js.
- Backend Jest: 951 passed, 24 failed, 17 skipped in each environment (992 total),
  with identical compared outcomes. This is no detected regression, not a passing
  full test suite. The reference used a clean container executing the upstream recipe
  with a prepared package cache, not an unchanged Docker image build.
- A National API startup smoke test returned HTTP 200 for its OpenAPI document with
  PostgreSQL in a shared loopback-only network namespace. A test-user creation failure
  was recorded; application workflows and all API endpoints were not validated.

The checked-in workflow is a cleaned-up implementation of the prototype, including
new preparation/packaging logic and read-only named-context mounts. Its helper unit
tests have been run locally, but this exact checked-in workflow still needs a full
Docker run before it can be considered ready to merge. The figures above describe the
prototype, not a new test of this contribution. No raw logs, local paths, credentials,
prebuilt images or package archives are included.

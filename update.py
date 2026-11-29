#!/usr/bin/env python3
"""Import unchanged stable APKs, then build a signed binary F-Droid repo."""
import argparse
from datetime import datetime
import hashlib
import html
import importlib.metadata
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

PACKAGE_ID = "com.askingmeric.tailmate"
SIGNER_SHA256 = "3e3238fa4a9ecbcfb5c4bb6b3e7166ad5af3b6e667b02b2015e3cc966d9cd089"
# Stable tags carry the bundled engine: v4.0.1_tailscale1.104.7 (no "-": prereleases).
STABLE_TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)(?:_tailscale\d+\.\d+\.\d+)?$")
# 4.0.1 is the first release signed with the TailMate key. Older releases used
# another package or the previous signing key and are not part of this repository.
FIRST_VERSION = (4, 0, 1)
# Published here once, signed with the previous key; dropped deliberately when the
# signing key changed. Only these exact version/hash pairs may disappear.
RETIRED = {"4.0.0_tailscale1.104.7": "2bca4cdf831546cffdd7d944cd843423c23e47e1574ce2175791ad1bd3d1ff85"}
SHA256 = re.compile(r"^[0-9a-f]{64}$")
ROOT = Path(__file__).resolve().parent
# Companion package used by KernelSU-Tailscaled (< 4.0.0); only for the one-time switch.
PREDECESSOR_PACKAGE = "io.github.bioluks.tailscaled"
STORKY_ID = "com.askingmeric.storky"
STORKY_SIGNER = "d8397a18056b26686d2d8b1f3a08dce0a8b70f16998bc8d713c51844a8bace1b"
STORKY_TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
STORKY_ABIS = {"armeabi-v7a": 1000, "arm64-v8a": 2000, "x86_64": 4000}
STORKY_APPROVED = {
    ("0.1.0", 1001): "fd99138e81d9006de976ed5638ed2662290428df7bed2bb00dccb437e306d785",
    ("0.1.0", 2001): "2eeb1fee3b50240338f943d3d2ed3f4be1e5b6d3d9021b5799294bb34c1296e8",
    ("0.1.0", 4001): "d09e1f8281660bb95ad50f4b7cfa88248e08444fb68a3b67d88bcad9c697a226",
}


def storky_source(source_type):
    if source_type == "github":
        return "https://github.com/bioluks/storky"
    return "https://git.dreamscape.one/execd/storky"


def https_url(value):
    url = urllib.parse.urlsplit(value)
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
        raise ValueError("Expected a plain HTTPS URL without credentials, query or fragment")
    return url


def source_api(source_type, source_url):
    url = https_url(source_url)
    parts = url.path.strip("/").split("/")
    if len(parts) != 2 or not all(re.fullmatch(r"[A-Za-z0-9_.-]+", part) for part in parts):
        raise ValueError("Source URL must identify one owner/repository")
    if source_type == "github":
        if url.netloc != "github.com":
            raise ValueError("GitHub source must use github.com")
        return f"https://api.github.com/repos/{'/'.join(parts)}/releases"
    if source_type != "forgejo":
        raise ValueError("Unsupported source type")
    return f"https://{url.netloc}/api/v1/repos/{'/'.join(parts)}/releases"


def request(url, *, api=False):
    headers = {"User-Agent": "TailMate-FDroid/1", "Accept": "application/json" if api else "*/*"}
    # Never send the GitHub token to APK/CDN/Forgejo URLs.
    if api and urllib.parse.urlsplit(url).netloc == "api.github.com" and os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["GITHUB_TOKEN"]
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60)


def download(url, destination):
    https_url(url)
    digest = hashlib.sha256()
    size = 0
    with request(url) as response, destination.open("wb") as output:
        while chunk := response.read(1024 * 1024):
            output.write(chunk)
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def fetch_releases(api_url):
    releases = []
    page = 1
    while True:
        with request(f"{api_url}?page={page}&per_page=50&limit=50", api=True) as response:
            batch = json.load(response)
        if not isinstance(batch, list):
            raise ValueError("Release API did not return an array")
        releases.extend(batch)
        if not batch:
            return releases
        page += 1


def published_timestamp(release, tag):
    # Index "added" dates come from the APK file mtime (--use-date-from-apk);
    # the release's publication time keeps them stable across daily rebuilds.
    value = release.get("published_at")
    if not isinstance(value, str):
        raise ValueError(f"Missing publication date in {tag}")
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"Invalid publication date in {tag}") from None
    if moment.tzinfo is None:
        raise ValueError(f"Publication date without timezone in {tag}")
    return moment.timestamp()


def release_assets(releases, *, storky=False):
    assets = []
    seen = set()
    for release in releases:
        if not isinstance(release, dict):
            raise ValueError("Invalid release record")
        tag = release.get("tag_name", "")
        match = (STORKY_TAG if storky else STABLE_TAG).fullmatch(tag)
        if release.get("draft") is not False or release.get("prerelease") is not False or not match:
            continue
        version = tuple(map(int, match.groups()))
        if version < ((0, 1, 0) if storky else FIRST_VERSION):
            continue
        if tag in seen:
            raise ValueError(f"Duplicate stable release: {tag}")
        seen.add(tag)
        names = ({f"storky-{tag[1:]}-{abi}.apk": abi for abi in STORKY_ABIS} if storky
                 else {f"TailMate-companion-{tag}.apk": None})
        apks = [asset for asset in release.get("assets", []) if asset.get("name", "").endswith(".apk")]
        if len(apks) != len(names) or {asset["name"] for asset in apks} != set(names):
            raise ValueError(f"Unexpected APK assets in {tag}: expected {', '.join(names)}")
        published = published_timestamp(release, tag)
        for asset in apks:
            size = asset.get("size")
            if type(size) is not int or size <= 0:
                raise ValueError(f"Invalid APK size in {tag}")
            supplied = asset.get("digest")
            if supplied is not None and (not isinstance(supplied, str) or not supplied.startswith("sha256:")
                                         or not SHA256.fullmatch(supplied[7:])):
                raise ValueError(f"Unsupported APK digest in {tag}")
            url = asset.get("browser_download_url", "")
            https_url(url)
            name = asset["name"]
            assets.append({"tag": tag, "version": version, "url": url, "size": size,
                           "digest": supplied[7:] if supplied else None, "asset": name,
                           "published": published, "abi": names[name]})
    if not assets:
        raise ValueError("No supported stable APK releases found")
    return sorted(assets, key=lambda asset: asset["version"])


def check_immutable(pins, version, digest):
    if version in pins and pins[version] != digest:
        raise ValueError(f"Changed bytes for existing release {version}")


def check_apk_identity(identity, signer, tag, *, abi=None):
    package, code, version = identity
    expected_id, expected_signer = (STORKY_ID, STORKY_SIGNER) if abi else (PACKAGE_ID, SIGNER_SHA256)
    if package != expected_id or signer != expected_signer:
        raise ValueError(f"Unexpected package/signing certificate in {tag}")
    if type(code) is not int or code <= 0 or version != tag[1:]:
        raise ValueError(f"APK version does not match stable release {tag}")
    if abi is not None and not 1 <= code - STORKY_ABIS[abi] < 1000:
        raise ValueError(f"APK versionCode does not match {abi} in {tag}")


def previous_pins(repo_url, fingerprint, bootstrap, work):
    from fdroidserver import index

    manifest_url = repo_url + "/releases.json"
    try:
        with request(manifest_url) as response:
            manifest = json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404 and bootstrap:
            # Bootstrap is explicitly opt-in, and only valid for an absent repo.
            try:
                with request(repo_url + "/entry.jar"):
                    pass
            except urllib.error.HTTPError as entry_error:
                if entry_error.code == 404:
                    return {}, {}
                raise
            raise ValueError("Refusing bootstrap: signed repository already exists")
        raise
    if manifest.get("package") == PREDECESSOR_PACKAGE and manifest.get("repo_url") == repo_url:
        # One-time switch from the KernelSU-Tailscaled companion: prove this run
        # holds the same repository key, then start the new package without pins.
        signed, _ = index.download_repo_index_v2(repo_url + "?fingerprint=" + fingerprint)
        if set(signed.get("packages", {})) != {PREDECESSOR_PACKAGE}:
            raise ValueError("Previous index package identity mismatch")
        return {}, {}
    if (manifest.get("package") != PACKAGE_ID or manifest.get("source_url") != work["source_url"]
            or manifest.get("repo_url") != repo_url or not isinstance(manifest.get("releases"), list)):
        raise ValueError("Previous release manifest identity mismatch")
    # The public manifest records tag identity; a verified signed index authorizes
    # every hash. A modified web manifest cannot silently bless replacement bytes.
    signed, _ = index.download_repo_index_v2(repo_url + "?fingerprint=" + fingerprint)
    storky = manifest.get("storky")
    if storky is not None and (not isinstance(storky, dict) or storky.get("source_url") != work["storky_source"]
                               or not isinstance(storky.get("releases"), list)):
        raise ValueError("Previous Storky manifest identity mismatch")
    packages = signed.get("packages", {})
    expected = {PACKAGE_ID, STORKY_ID} if storky is not None else {PACKAGE_ID}
    if set(packages) != expected:
        raise ValueError("Previous index package identity mismatch")
    pins = signed_pins(manifest["releases"], packages[PACKAGE_ID]["versions"])
    pins = {version: digest for version, digest in pins.items() if RETIRED.get(version) != digest}
    storky_pins = signed_pins(storky["releases"], packages[STORKY_ID]["versions"], by_code=True) if storky is not None else {}
    return pins, storky_pins


def signed_pins(releases, versions, *, by_code=False):
    pins = {}
    for release in releases:
        digest = release["sha256"]
        version = release["version_name"]
        code = release["version_code"]
        entry = versions.get(digest)
        if (not entry or entry["manifest"]["versionName"] != version
                or entry["manifest"]["versionCode"] != code or entry["file"]["sha256"] != digest):
            raise ValueError("Previous manifest does not match signed index")
        key = (version, code) if by_code else version
        if key in pins:
            raise ValueError("Duplicate previous version")
        pins[key] = digest
    if set(pins.values()) != set(versions):
        raise ValueError("Incomplete previous release manifest")
    return pins


def import_apks(common, repo, source_type, source_url, pins, *, storky=False):
    package, signer = (STORKY_ID, STORKY_SIGNER) if storky else (PACKAGE_ID, SIGNER_SHA256)
    records, codes, observed, latest = [], set(), set(), {}
    for asset in release_assets(fetch_releases(source_api(source_type, source_url)), storky=storky):
        apk = repo / asset["asset"]
        if asset["url"] != f"{source_url}/releases/download/{asset['tag']}/{asset['asset']}":
            raise ValueError("APK download URL is not the expected release asset")
        digest, size = download(asset["url"], apk)
        if size != asset["size"] or (asset["digest"] and digest != asset["digest"]):
            raise ValueError(f"Release size/digest mismatch: {asset['tag']}")
        if not common.verify_apk_signature(str(apk)):
            raise ValueError(f"Invalid APK signature: {asset['tag']}")
        identity = common.get_apk_id(str(apk))
        abi = asset["abi"]
        check_apk_identity(identity, common.apk_signer_fingerprint(str(apk)), asset["tag"], abi=abi)
        _, code, version = identity
        key = (version, code) if storky else version
        check_immutable(pins, key, digest)
        if code in codes or code <= latest.get(abi, 0):
            raise ValueError(f"Repeated or non-increasing versionCode for {package}: {code}")
        codes.add(code)
        latest[abi] = code
        apk = apk.rename(repo / f"{package}_{code}.apk")
        os.utime(apk, (asset["published"], asset["published"]))
        observed.add(key)
        records.append({"tag": asset["tag"], "version_name": version, "version_code": code,
                        "asset": asset["asset"], "source_url": asset["url"], "sha256": digest,
                        "size": size, "signer_sha256": signer, **({"abi": abi} if abi else {})})
    if not set(pins).issubset(observed):
        raise ValueError(f"Previously approved/published releases disappeared: {package}")
    return records


def build(args):
    if importlib.metadata.version("fdroidserver") != "2.4.5":
        raise ValueError("Install exactly fdroidserver==2.4.5")
    from fdroidserver import common
    import yaml

    args.source_url = args.source_url.rstrip("/")
    args.repo_url = args.repo_url.rstrip("/")
    storky_url = storky_source(args.source_type)
    if not https_url(args.repo_url).path.endswith("/repo"):
        raise ValueError("Repository URL must end in /repo")
    output = args.output.resolve()
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise ValueError("Output must be absent or an empty directory; publish it only after success")
    keystore = Path(os.environ["FDROID_KEYSTORE"]).expanduser().resolve(strict=True)
    if keystore.is_relative_to(output):
        raise ValueError("Signing key must not be inside public output")
    if keystore.stat().st_mode & 0o077:
        raise ValueError("Signing key must have private permissions (0600)")
    if not os.environ.get("FDROID_KEYSTORE_PASSWORD") or not os.environ.get("FDROID_KEY_ALIAS"):
        raise ValueError("FDROID_KEYSTORE_PASSWORD and FDROID_KEY_ALIAS must be set")
    keytool = str(Path(os.environ["JAVA_HOME"]) / "bin/keytool") if os.environ.get("JAVA_HOME") else "keytool"
    certificate = subprocess.run([keytool, "-exportcert", "-keystore", str(keystore),
                                  "-alias", os.environ["FDROID_KEY_ALIAS"],
                                  "-storepass:env", "FDROID_KEYSTORE_PASSWORD"],
                                 check=True, capture_output=True).stdout
    fingerprint = hashlib.sha256(certificate).hexdigest().upper()
    with tempfile.TemporaryDirectory(prefix="fdroid-private-") as temporary:
        work = Path(temporary)
        config = yaml.safe_load((ROOT / "config.template.yml").read_text())
        config.update(repo_url=args.repo_url, keystore=str(keystore),
                      repo_keyalias=os.environ["FDROID_KEY_ALIAS"])
        sdk = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
        if sdk:
            config["sdk_path"] = sdk
        with (work / "config.yml").open("x") as config_file:
            os.chmod(config_file.name, 0o600)
            yaml.safe_dump(config, config_file)
        old_cwd = Path.cwd()
        os.chdir(work)
        try:
            common.config = None
            common.options = argparse.Namespace(verbose=False, quiet=False)
            common.read_config()
            # Set an explicit apksigner: a jarsigner-only fallback is not acceptable.
            common.config["apksigner"] = common.find_sdk_tools_cmd("apksigner")
            if not common.config["apksigner"]:
                raise ValueError("Android SDK apksigner is required")
            pins, storky_pins = previous_pins(args.repo_url, fingerprint, args.bootstrap, {
                "source_url": args.source_url, "storky_source": storky_url,
            })
            seed = json.loads((ROOT / "approved-releases.json").read_text())
            for known, approved in ((pins, seed), (storky_pins, STORKY_APPROVED)):
                for key, digest in approved.items():
                    check_immutable(known, key, digest)
                known.update(approved)
            repo = work / "repo"
            repo.mkdir()
            records = import_apks(common, repo, args.source_type, args.source_url, pins)
            storky_records = import_apks(common, repo, args.source_type, storky_url, storky_pins, storky=True)
            metadata_dir = work / "metadata"
            metadata_dir.mkdir()
            for package, source, versions in ((PACKAGE_ID, args.source_url, records),
                                              (STORKY_ID, storky_url, storky_records)):
                latest = max(versions, key=lambda release: release["version_code"])
                metadata = yaml.safe_load((ROOT / "metadata" / f"{package}.yml").read_text())
                metadata.update(SourceCode=source, WebSite=source, IssueTracker=source + "/issues",
                                CurrentVersion=latest["version_name"], CurrentVersionCode=latest["version_code"])
                (metadata_dir / f"{package}.yml").write_text(yaml.safe_dump(metadata, sort_keys=False))
            # fdroid update signs v1 plus v2 entry.jar, without touching APK signatures.
            # https://f-droid.org/en/docs/Setup_an_F-Droid_App_Repo/
            subprocess.run([sys.executable, "-m", "fdroidserver", "update", "--pretty", "--use-date-from-apk"], check=True)
            for required in ("index-v1.jar", "entry.jar", "index-v2.json"):
                if not (repo / required).is_file():
                    raise ValueError(f"fdroidserver did not generate {required}")
            # Catch accidental filtering by metadata/signature policy before publishing.
            generated = json.loads((repo / "index-v2.json").read_text())
            packages = generated.get("packages", {})
            expected = {PACKAGE_ID: records, STORKY_ID: storky_records}
            if set(packages) != set(expected):
                raise ValueError("Generated index is missing expected packages")
            for package, versions in expected.items():
                indexed = packages[package]["versions"]
                if set(indexed) != {record["sha256"] for record in versions}:
                    raise ValueError(f"Generated index does not contain all approved APKs: {package}")
                for record in versions:
                    if record.get("abi") and indexed[record["sha256"]]["manifest"].get("nativecode") != [record["abi"]]:
                        raise ValueError(f"Generated index has wrong architecture for {record['asset']}")
            manifest = {"package": PACKAGE_ID, "source_type": args.source_type, "source_url": args.source_url,
                        "repo_url": args.repo_url, "repo_fingerprint": fingerprint, "releases": records,
                        "storky": {"source_url": storky_url, "releases": storky_records}}
            (repo / "releases.json").write_text(json.dumps(manifest, indent=2) + "\n")
            (repo / "fingerprint.txt").write_text(fingerprint + "\n")
            site = work / "site"
            site.mkdir()
            shutil.copytree(repo, site / "repo")
            add_url = args.repo_url + "?fingerprint=" + fingerprint
            (site / "index.html").write_text(
                '<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
                '<title>Independent F-Droid repository</title><h1>TailMate and Storky</h1>'
                '<p>Independent, stable-only binary repository. Not the official F-Droid repository.</p>'
                '<p>TailMate requires root and the separately installed module. Storky is an ISC Stork client and does not require root.</p>'
                f'<p><a href="{html.escape(add_url, quote=True)}">Add repository to F-Droid</a></p>'
                f'<p>Repository SHA-256 fingerprint: <code>{fingerprint}</code></p>'
                f'<p><a href="{html.escape(args.source_url, quote=True)}">TailMate source</a> · '
                f'<a href="{html.escape(storky_url, quote=True)}">Storky source</a> · '
                '<a href="repo/releases.json">Imported release hashes</a></p></html>\n')
            if output.exists():
                output.rmdir()  # It was checked empty; never replace an existing deployment.
            shutil.copytree(site, output)
        finally:
            os.chdir(old_cwd)
    print(f"Built {len(records) + len(storky_records)} stable APKs in {output}; repository fingerprint {fingerprint}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-type", choices=("github", "forgejo"), default="github")
    parser.add_argument("--source-url", default="https://github.com/bioluks/TailMate")
    parser.add_argument("--repo-url", default="https://bioluks.github.io/fdroid/repo")
    parser.add_argument("--output", type=Path, default=Path("_site"), help="Absent/empty public output directory")
    parser.add_argument("--bootstrap", action="store_true", help="Allow absent prior indexes on FIRST publication only")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    try:
        build(args)
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as error:
        # CalledProcessError can contain command details, never the secret environment.
        print(f"Update refused: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

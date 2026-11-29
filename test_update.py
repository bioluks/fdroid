"""Run with: python -m unittest -v"""
import unittest

from update import (
    PACKAGE_ID, RETIRED, SIGNER_SHA256, STORKY_ABIS, STORKY_ID, STORKY_SIGNER,
    check_apk_identity, check_immutable, release_assets, signed_pins, source_api,
)

TAG = "v4.0.1_tailscale1.104.7"


class UpdatePolicyTests(unittest.TestCase):
    def release(self, tag=TAG, **changes):
        release = {
            "tag_name": tag, "draft": False, "prerelease": False, "published_at": "2026-11-25T16:31:39Z",
            "assets": [{"name": f"TailMate-companion-{tag}.apk",
                        "size": 82335, "digest": "sha256:" + "a" * 64,
                        "browser_download_url": f"https://github.com/bioluks/TailMate/releases/download/{tag}/TailMate-companion-{tag}.apk"}],
        }
        release.update(changes)
        return release

    def test_stable_only_from_the_first_tailmate_key_release(self):
        releases = [self.release(), self.release("v4.1.0"), self.release("v4.2.0-rc1"),
                    self.release("v4.2.0", prerelease=True), self.release("v4.3.0", draft=True),
                    self.release("v4.0.0_tailscale1.104.7"),
                    self.release("v3.6.0_tailscale1.104.7", assets=[])]
        self.assertEqual([asset["tag"] for asset in release_assets(releases)], [TAG, "v4.1.0"])

    def test_only_the_old_key_4_0_0_release_is_retired(self):
        self.assertEqual(set(RETIRED), {"4.0.0_tailscale1.104.7"})

    def test_added_date_is_the_release_publication_time(self):
        self.assertEqual(release_assets([self.release()])[0]["published"], 1795624299.0)

    def test_release_without_publication_date_fails(self):
        with self.assertRaisesRegex(ValueError, "publication date"):
            release_assets([self.release(published_at=None)])

    def test_duplicate_release_identity_fails(self):
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            release_assets([self.release(), self.release()])

    def test_unexpected_digest_algorithm_fails(self):
        release = self.release()
        release["assets"][0]["digest"] = "sha512:" + "a" * 128
        with self.assertRaisesRegex(ValueError, "digest"):
            release_assets([release])

    def test_replaced_release_bytes_fail(self):
        with self.assertRaisesRegex(ValueError, "Changed"):
            check_immutable({TAG[1:]: "a" * 64}, TAG[1:], "b" * 64)

    def test_package_signer_and_version_are_pinned(self):
        check_apk_identity((PACKAGE_ID, 40000100, TAG[1:]), SIGNER_SHA256, TAG)
        old_key = "0924bb045985c248e9ddf9e9139e090aeac72446ae94cf41d8896af5dc626ae3"
        for identity, signer in [(("io.github.bioluks.tailscaled", 40000100, TAG[1:]), SIGNER_SHA256),
                                 ((PACKAGE_ID, 40000100, TAG[1:]), old_key),
                                 ((PACKAGE_ID, 40000100, "4.0.2"), SIGNER_SHA256)]:
            with self.assertRaises(ValueError):
                check_apk_identity(identity, signer, TAG)

    def test_http_and_non_repository_urls_fail(self):
        for url in ("http://github.com/a/b", "https://github.com/a/b?token=secret", "https://github.com/a/b/c"):
            with self.assertRaises(ValueError):
                source_api("github", url)


class StorkyPolicyTests(unittest.TestCase):
    def release(self):
        return {
            "tag_name": "v0.1.0", "draft": False, "prerelease": False,
            "published_at": "2026-11-28T21:31:39Z",
            "assets": [
                {"name": f"storky-0.1.0-{abi}.apk", "size": 20000000,
                 "browser_download_url": f"https://github.com/bioluks/storky/releases/download/v0.1.0/storky-0.1.0-{abi}.apk"}
                for abi in STORKY_ABIS
            ],
        }

    def test_requires_one_apk_per_supported_abi(self):
        release = self.release()
        self.assertEqual({a["abi"] for a in release_assets([release], storky=True)}, set(STORKY_ABIS))
        release["assets"][-1] = release["assets"][0]
        with self.assertRaisesRegex(ValueError, "Unexpected APK assets"):
            release_assets([release], storky=True)

    def test_rejects_swapped_abi_version_codes(self):
        with self.assertRaisesRegex(ValueError, "versionCode"):
            check_apk_identity((STORKY_ID, 4001, "0.1.0"), STORKY_SIGNER, "v0.1.0", abi="arm64-v8a")

    def test_signed_history_authenticates_every_variant(self):
        variants = [(1001, "a" * 64), (2001, "b" * 64), (4001, "c" * 64)]
        signed = {digest: {"manifest": {"versionName": "0.1.0", "versionCode": code},
                           "file": {"sha256": digest}} for code, digest in variants}
        releases = [{"version_name": "0.1.0", "version_code": code, "sha256": digest}
                    for code, digest in variants]
        self.assertEqual(signed_pins(releases, signed, by_code=True)[("0.1.0", 2001)], "b" * 64)
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            signed_pins(releases[:-1], signed, by_code=True)
        releases[0]["version_code"] = 2001
        with self.assertRaisesRegex(ValueError, "does not match signed index"):
            signed_pins(releases, signed, by_code=True)


if __name__ == "__main__":
    unittest.main()

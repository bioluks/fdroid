"""Run with: python -m unittest -v"""
import unittest

from update import PACKAGE_ID, RETIRED, SIGNER_SHA256, check_apk_identity, check_immutable, release_assets, source_api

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


if __name__ == "__main__":
    unittest.main()

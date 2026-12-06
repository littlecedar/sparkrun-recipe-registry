"""Download authorization signatures and public-URL helpers (PROFILE table)."""

from __future__ import annotations

import unittest

from autofactory.models import (
    DOWNLOAD_LICENSE_SIGNATURES,
    LicenseStatus,
    classify_download_failure,
    http_urls,
    model_card_url,
)


class UrlHelperTests(unittest.TestCase):
    def test_model_card_url_only_for_hugging_face_repo_ids(self) -> None:
        self.assertEqual(model_card_url("org/model"), "https://huggingface.co/org/model")
        self.assertEqual(model_card_url(""), "")
        self.assertEqual(model_card_url("not a repo"), "")
        self.assertEqual(model_card_url("https://github.com/o/r"), "")
        self.assertEqual(model_card_url("org/model/extra"), "")

    def test_http_urls_filters_and_dedupes(self) -> None:
        self.assertEqual(
            http_urls(
                [
                    "https://example.com/a",
                    "ftp://example.com/b",
                    "javascript:alert(1)",
                    "https://example.com/a",
                    "http://example.com/c",
                ]
            ),
            ("https://example.com/a", "http://example.com/c"),
        )
        self.assertEqual(http_urls(None), ())


class ClassifierTests(unittest.TestCase):
    def classify(self, error_class: str, returncode: int | None, detail: str):
        return classify_download_failure(error_class, returncode, detail)

    def test_profile_is_data_driven_and_ordered(self) -> None:
        self.assertEqual(
            [signature.id for signature in DOWNLOAD_LICENSE_SIGNATURES],
            ["gated-repo", "license-agreement", "permission-denied", "http-403", "http-401"],
        )

    def test_license_signatures(self) -> None:
        cases = [
            (
                "GatedRepoError",
                255,
                "GatedRepoError: repository org/model is gated",
                "gated-repo",
                LicenseStatus.GATED,
            ),
            (
                "AssetAcquisitionError",
                255,
                "hf download failed: Access to model org/model is restricted",
                "gated-repo",
                LicenseStatus.GATED,
            ),
            (
                "RepositoryNotFoundError",
                404,
                "RepositoryNotFoundError: org/model is gated/restricted",
                "gated-repo",
                LicenseStatus.GATED,
            ),
            (
                "AssetAcquisitionError",
                255,
                "hf download failed: You must be authenticated to access this model",
                "license-agreement",
                LicenseStatus.GATED,
            ),
            (
                "AssetAcquisitionError",
                255,
                "hf download failed: agree to share your contact information with the model owner",
                "license-agreement",
                LicenseStatus.GATED,
            ),
            (
                "AssetAcquisitionError",
                255,
                "hf download failed: accept the license to continue",
                "license-agreement",
                LicenseStatus.GATED,
            ),
            (
                "AssetAcquisitionError",
                255,
                "hf download failed: PermissionDenied for huggingface.co/org/model",
                "permission-denied",
                None,
            ),
            (
                "HTTPError",
                403,
                "403 Client Error: Forbidden for url: https://huggingface.co/org/model (hf download)",
                "http-403",
                None,
            ),
            (
                "HTTPError",
                401,
                "401 Client Error: Unauthorized for url: https://huggingface.co/org/model (hf download)",
                "http-401",
                None,
            ),
        ]
        for error_class, returncode, detail, signature, status in cases:
            with self.subTest(signature=signature, detail=detail[:40]):
                verdict = self.classify(error_class, returncode, detail)
                self.assertEqual(verdict.kind, "license")
                self.assertEqual(verdict.signature, signature)
                self.assertEqual(verdict.license_status, status)

    def test_hard_negatives_stay_other(self) -> None:
        cases = [
            ("HTTPError", 404, "404 Client Error: Repository Not Found for url: https://huggingface.co/org/missing (hf download)"),
            ("RepositoryNotFoundError", 404, "RepositoryNotFoundError: org/missing not found"),
            ("HTTPError", 500, "500 Server Error for url: https://huggingface.co/org/model (hf download)"),
            ("HTTPError", 502, "502 Server Error for url: https://huggingface.co/org/model"),
            ("HTTPError", 503, "503 Server Error for url: https://huggingface.co/org/model"),
            ("HTTPError", 504, "504 Server Error for url: https://huggingface.co/org/model"),
            ("TimeoutError", None, "TimeoutError: timed out while downloading from huggingface.co"),
            ("ConnectionResetError", None, "ConnectionResetError: connection reset by peer"),
            ("OSError", None, "OSError: [Errno 28] No space left on device"),
            ("AssetAcquisitionError", 255, "checksum mismatch for model.safetensors"),
            ("PermissionError", 13, "PermissionError: [Errno 13] Permission denied: '/mnt/beegfs/huggingface/hub'"),
            ("AssetAcquisitionError", 255, "Too many open files: '/home/siv/.local/share/autofactory/workspaces/x'"),
            (
                "AssetAcquisitionError",
                255,
                "hf download failed on head (rc=255):\nStill waiting to acquire lock on "
                "/mnt/beegfs/huggingface/hub/.locks/models--ggml-org--Qwen4-35B-A3B-GGUF/x.lock "
                "(elapsed: 230.1 seconds)",
            ),
            (
                "AssetAcquisitionError",
                255,
                "arm64 container builds are not automated; build and publish the image, record it on the item",
            ),
            ("HTTPError", 401, "401 Unauthorized for https://ghcr.io/v2/org/image/tags/list"),
        ]
        for error_class, returncode, detail in cases:
            with self.subTest(detail=detail[:50]):
                verdict = self.classify(error_class, returncode, detail)
                self.assertEqual(verdict.kind, "other", detail)
                self.assertEqual(verdict.signature, "")

    def test_specific_license_phrase_beats_cooccurring_transport_error(self) -> None:
        verdict = self.classify(
            "AssetAcquisitionError",
            255,
            "hf download failed: access to model org/model is restricted; connection reset by peer",
        )
        self.assertEqual(verdict.kind, "license")
        self.assertEqual(verdict.signature, "gated-repo")
        verdict = self.classify(
            "HTTPError",
            403,
            "403 Client Error: Forbidden for url: https://huggingface.co/org/model "
            "(hf download) GatedRepoError: repository is gated",
        )
        self.assertEqual(verdict.kind, "license")
        self.assertEqual(verdict.signature, "gated-repo")

    def test_returncode_alone_is_never_a_license_signal(self) -> None:
        self.assertEqual(self.classify("AssetAcquisitionError", 255, "").kind, "other")
        self.assertEqual(self.classify("AssetAcquisitionError", 255, "hf download failed").kind, "other")


if __name__ == "__main__":
    unittest.main()

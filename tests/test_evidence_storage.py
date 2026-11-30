import os
from unittest.mock import Mock, patch

import pytest

from evidence_storage import create_evidence_download_url, upload_customer_evidence


def test_existing_s3_evidence_uses_legacy_download_path_even_on_azure():
    key = "customer-cases/legacy/evidence/receipt.png"
    with (
        patch.dict(os.environ, {"AZURE_EVIDENCE_STORAGE_URL": "https://example.blob.core.windows.net"}),
        patch("evidence_storage.create_s3_download_url", return_value="legacy-link") as sign,
    ):
        assert create_evidence_download_url(key) == "legacy-link"
    sign.assert_called_once_with(key)


def test_azure_upload_and_download_use_a_private_blob_reference():
    pytest.importorskip("azure.storage.blob")
    service = Mock(account_name="example")
    blob = service.get_blob_client.return_value
    blob.url = "https://example.blob.core.windows.net/customer-evidence/blob"
    with (
        patch.dict(os.environ, {"AZURE_EVIDENCE_STORAGE_URL": "https://example.blob.core.windows.net"}),
        patch("evidence_storage._azure_blob_service", return_value=service),
        patch("azure.storage.blob.generate_blob_sas", return_value="read-token") as sign,
    ):
        key = upload_customer_evidence(b"example", "receipt.png", "CASE-TEST")
        assert key.startswith("azure-blob:customer-cases/CASE-TEST/evidence/")
        assert key.endswith("-receipt.png")
        assert blob.upload_blob.call_args.kwargs["overwrite"] is False
        assert create_evidence_download_url(key) == blob.url + "?read-token"
    assert sign.call_args.kwargs["blob_name"] == key.removeprefix("azure-blob:")
    assert sign.call_args.kwargs["permission"].read is True
    assert sign.call_args.kwargs["permission"].write is False

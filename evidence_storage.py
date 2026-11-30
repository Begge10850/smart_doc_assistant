"""Private attachment storage for customer claims."""

from datetime import datetime, timedelta, timezone
from functools import lru_cache
import mimetypes
import os
from pathlib import Path
from uuid import uuid4

from evidence_config import EVIDENCE_DOWNLOAD_EXPIRY_SECONDS
from s3_upload import (
    create_private_evidence_download_url as create_s3_download_url,
    upload_evidence_to_s3,
)


AZURE_REFERENCE_PREFIX = "azure-blob:"
AZURE_EVIDENCE_CONTAINER = "customer-evidence"


@lru_cache(maxsize=1)
def _azure_blob_service(account_url):
    from azure.identity import ManagedIdentityCredential
    from azure.storage.blob import BlobServiceClient

    credential = ManagedIdentityCredential(client_id=os.getenv("AZURE_CLIENT_ID"))
    return BlobServiceClient(account_url=account_url, credential=credential)


def upload_customer_evidence(file_data, file_name, case_reference):
    account_url = os.getenv("AZURE_EVIDENCE_STORAGE_URL")
    if not account_url:
        return upload_evidence_to_s3(file_data, file_name, case_reference)
    if not file_data:
        raise ValueError("The selected evidence file is empty.")

    from azure.storage.blob import ContentSettings

    safe_name = Path(file_name).name
    blob_name = f"customer-cases/{case_reference}/evidence/{uuid4().hex}-{safe_name}"
    content_type = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
    blob = _azure_blob_service(account_url).get_blob_client(AZURE_EVIDENCE_CONTAINER, blob_name)
    blob.upload_blob(
        file_data,
        overwrite=False,
        content_settings=ContentSettings(content_type=content_type, content_disposition="attachment"),
    )
    return AZURE_REFERENCE_PREFIX + blob_name


def create_evidence_download_url(object_key):
    if not isinstance(object_key, str):
        raise ValueError("The evidence object key is invalid.")
    if not object_key.startswith(AZURE_REFERENCE_PREFIX):
        return create_s3_download_url(object_key)

    from azure.storage.blob import BlobSasPermissions, generate_blob_sas

    account_url = os.environ["AZURE_EVIDENCE_STORAGE_URL"]
    blob_name = object_key.removeprefix(AZURE_REFERENCE_PREFIX)
    if not blob_name.startswith("customer-cases/"):
        raise ValueError("The evidence object key is invalid.")

    service = _azure_blob_service(account_url)
    now = datetime.now(timezone.utc)
    expiry = now + timedelta(seconds=EVIDENCE_DOWNLOAD_EXPIRY_SECONDS)
    delegation_key = service.get_user_delegation_key(
        key_start_time=now - timedelta(minutes=5), key_expiry_time=expiry,
    )
    sas = generate_blob_sas(
        account_name=service.account_name,
        container_name=AZURE_EVIDENCE_CONTAINER,
        blob_name=blob_name,
        user_delegation_key=delegation_key,
        permission=BlobSasPermissions(read=True),
        expiry=expiry,
        protocol="https",
    )
    blob = service.get_blob_client(AZURE_EVIDENCE_CONTAINER, blob_name)
    return f"{blob.url}?{sas}"

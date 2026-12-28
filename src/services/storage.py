import logging
import math
from typing import Any, cast
import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from src.config import settings

logger = logging.getLogger(__name__)

# Buckets already verified by this process, so the create call happens once, not per request.
_ensured_buckets: set[str] = set()

# Size of every multipart part except the last. The presign response advertises this
# value and the client slices files with it, so both sides must use the same number.
UPLOAD_CHUNK_SIZE_BYTES = 8 * 1024 * 1024


class R2StorageService:
    def __init__(self) -> None:
        self.s3_client = boto3.client(
            "s3",
            endpoint_url=settings.R2_ENDPOINT_URL,
            aws_access_key_id=settings.R2_ACCESS_KEY_ID,
            aws_secret_access_key=settings.R2_SECRET_ACCESS_KEY,
            config=Config(signature_version="s3v4"),
        )
        self.bucket_name = settings.R2_BUCKET_NAME
        self._ensure_bucket_exists()

    def _ensure_bucket_exists(self) -> None:
        if self.bucket_name in _ensured_buckets:
            return
        try:
            self.s3_client.create_bucket(Bucket=self.bucket_name)
        except ClientError as e:
            # Bucket might already exist or be owned by you
            error_code = e.response.get("Error", {}).get("Code")
            if error_code not in ("BucketAlreadyExists", "BucketAlreadyOwnedByYou"):
                raise
        _ensured_buckets.add(self.bucket_name)

    def generate_presigned_upload_url(
        self, object_key: str, expires_in: int = 3600
    ) -> str:
        """
        Generates a presigned URL for a single put_object upload.
        """
        return cast(
            str,
            self.s3_client.generate_presigned_url(
                ClientMethod="put_object",
                Params={
                    "Bucket": self.bucket_name,
                    "Key": object_key,
                },
                ExpiresIn=expires_in,
            ),
        )

    def generate_presigned_multipart_upload_urls(
        self, object_key: str, file_size: int, expires_in: int = 3600
    ) -> tuple[str, list[dict[str, Any]]]:
        """
        Initiates a multipart upload and generates one presigned URL per chunk.

        Parts are UPLOAD_CHUNK_SIZE_BYTES each (the last may be smaller); clients
        must slice the file at exactly that size.
        """
        # 1. Initiate multipart upload
        response = self.s3_client.create_multipart_upload(
            Bucket=self.bucket_name,
            Key=object_key,
        )
        upload_id = response["UploadId"]

        # 2. Calculate chunk/part URLs
        num_parts = math.ceil(file_size / UPLOAD_CHUNK_SIZE_BYTES)

        part_urls = []
        for part_number in range(1, num_parts + 1):
            url = self.s3_client.generate_presigned_url(
                ClientMethod="upload_part",
                Params={
                    "Bucket": self.bucket_name,
                    "Key": object_key,
                    "UploadId": upload_id,
                    "PartNumber": part_number,
                },
                ExpiresIn=expires_in,
            )
            part_urls.append(
                {
                    "part_number": part_number,
                    "url": url,
                }
            )

        return upload_id, part_urls

    def complete_multipart_upload(
        self, object_key: str, upload_id: str
    ) -> dict[str, Any]:
        """
        Completes a multipart upload by listing all uploaded parts and sending the complete call.
        """
        parts_response = self.s3_client.list_parts(
            Bucket=self.bucket_name,
            Key=object_key,
            UploadId=upload_id,
        )
        parts = []
        for part in parts_response.get("Parts", []):
            parts.append(
                {
                    "PartNumber": part["PartNumber"],
                    "ETag": part["ETag"],
                }
            )

        # S3 requires the parts list to be sorted by PartNumber
        parts.sort(key=lambda p: p["PartNumber"])

        return cast(
            dict[str, Any],
            self.s3_client.complete_multipart_upload(
                Bucket=self.bucket_name,
                Key=object_key,
                UploadId=upload_id,
                MultipartUpload={"Parts": parts},
            ),
        )

    def head_object(self, object_key: str) -> dict[str, Any]:
        """
        Gets metadata (headers) for the object in S3/R2.
        """
        return cast(
            dict[str, Any],
            self.s3_client.head_object(
                Bucket=self.bucket_name,
                Key=object_key,
            ),
        )

    def get_object_body(self, object_key: str) -> bytes:
        """
        Downloads and returns the bytes of the object in S3/R2.
        """
        response = self.s3_client.get_object(
            Bucket=self.bucket_name,
            Key=object_key,
        )
        return cast(bytes, response["Body"].read())

    def upload_bytes(self, data: bytes, object_key: str, content_type: str) -> None:
        """
        Uploads raw bytes to the specified key in S3/R2.
        """
        self.s3_client.put_object(
            Bucket=self.bucket_name,
            Key=object_key,
            Body=data,
            ContentType=content_type,
        )

    def generate_presigned_download_url(
        self, object_key: str, expires_in: int = 3600
    ) -> str:
        """
        Generates a presigned URL for downloading an object.
        """
        return cast(
            str,
            self.s3_client.generate_presigned_url(
                ClientMethod="get_object",
                Params={
                    "Bucket": self.bucket_name,
                    "Key": object_key,
                },
                ExpiresIn=expires_in,
            ),
        )

    def delete_object(self, object_key: str) -> None:
        """
        Deletes a single object from S3/R2 storage.
        """
        if not object_key:
            return
        try:
            self.s3_client.delete_object(
                Bucket=self.bucket_name,
                Key=object_key,
            )
            logger.info("Deleted object %s from bucket %s", object_key, self.bucket_name)
        except ClientError as e:
            logger.warning("Failed to delete object %s from R2: %s", object_key, e)

    def delete_objects(self, object_keys: list[str], *, strict: bool = False) -> None:
        """
        Deletes multiple objects from S3/R2 storage in batches.

        By default a failed batch is logged and skipped. With ``strict=True`` the
        error is raised instead, for callers that must not drop their own record of
        a file that is still there.
        """
        valid_keys = [k for k in object_keys if k]
        if not valid_keys:
            return

        chunk_size = 1000
        for i in range(0, len(valid_keys), chunk_size):
            chunk = valid_keys[i : i + chunk_size]
            try:
                self.s3_client.delete_objects(
                    Bucket=self.bucket_name,
                    Delete={"Objects": [{"Key": k} for k in chunk], "Quiet": True},
                )
                logger.info(
                    "Deleted %d objects from bucket %s (batch %d)",
                    len(chunk),
                    self.bucket_name,
                    i // chunk_size + 1,
                )
            except ClientError as e:
                logger.warning("Failed to batch delete objects from R2: %s", e)
                if strict:
                    raise

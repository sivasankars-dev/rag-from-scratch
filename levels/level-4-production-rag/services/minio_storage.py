from typing import BinaryIO
from functools import wraps

from botocore.client import BaseClient
from botocore.exceptions import ClientError

from services.document_storage import ObjectMissing, ObjectAccessDenied
from services.upload_logging import log_upload_event


def _observe_storage(operation):
    def decorate(method):
        @wraps(method)
        def observed(*args, **kwargs):
            try:
                return method(*args, **kwargs)
            except ObjectMissing:
                # Missing historical objects are an expected recovery branch.
                raise
            except Exception:
                log_upload_event("minio_operation_failed", outcome="failed",
                                 reason=operation)
                raise
        return observed
    return decorate


class MinIOStorage:
    def __init__(self, client: BaseClient, bucket: str):
        self.client = client
        self.bucket = bucket

    @_observe_storage("put_failed_outcome_unknown")
    def save(self, *, key: str, source: BinaryIO) -> None:
        self.client.upload_fileobj(
            Fileobj=source,
            Bucket=self.bucket,
            Key=key,
            ExtraArgs={
                "ContentType": "application/pdf",
            },
        )

    @_observe_storage("delete_failed")
    def delete(self, *, key) -> None:
        self.client.delete_object(
            Bucket=self.bucket,
            Key=key,
        )

    @_observe_storage("get_failed")
    def open(self, *, key) -> BinaryIO:
        try:
            response = self.client.get_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            if code == "NoSuchKey":
                raise ObjectMissing("Object key does not exist") from exc
            if code in {"AccessDenied", "InvalidAccessKeyId", "SignatureDoesNotMatch"}:
                raise ObjectAccessDenied("Object access denied") from exc
            # Missing bucket, generic 404, network/service errors remain errors.
            raise
        return response["Body"]


    def create_artifact(self, *, key: str, content: bytes) -> bool:
        """Single conditional PUT; never emulate atomic creation with HEAD + PUT."""
        try:
            self.client.put_object(Bucket=self.bucket, Key=key, Body=content,
                                   ContentType="application/json", IfNoneMatch="*")
        except ClientError as exc:
            if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 412:
                return False
            # 409, transport errors and lost acknowledgements remain uncertain.
            raise
        return True

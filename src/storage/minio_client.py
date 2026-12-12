import json
import os

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError


class MinIOStorageClient:
    def __init__(self) -> None:
        self.bucket = os.getenv("MINIO_BUCKET_RAW", "raw-jobs")
        port = os.getenv("MINIO_API_PORT", "9000")
        endpoint = os.getenv("MINIO_ENDPOINT") or f"http://127.0.0.1:{port}"
        self.s3_client = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=os.environ["MINIO_ACCESS_KEY"],
            aws_secret_access_key=os.environ["MINIO_SECRET_KEY"],
            region_name="us-east-1",
            config=Config(
                s3={"addressing_style": "path"},
                connect_timeout=5,
                read_timeout=30,
            ),
        )
        self.ensure_bucket_exists()

    def ensure_bucket_exists(self) -> None:
        try:
            self.s3_client.head_bucket(Bucket=self.bucket)
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
                raise

            try:
                self.s3_client.create_bucket(Bucket=self.bucket)
            except ClientError as creation_error:
                if creation_error.response["Error"]["Code"] != "BucketAlreadyOwnedByYou":
                    raise

    def download_json(self, object_key: str) -> object:
        response = self.s3_client.get_object(Bucket=self.bucket, Key=object_key)
        with response["Body"] as body:
            return json.load(body)

    def upload_json(self, object_key: str, records: list[dict[str, object]] | dict[str, object]) -> str:
        body = json.dumps(records, ensure_ascii=False, indent=2).encode("utf-8")
        self.s3_client.put_object(
            Bucket=self.bucket,
            Key=object_key,
            Body=body,
            ContentType="application/json",
        )
        return f"s3://{self.bucket}/{object_key}"

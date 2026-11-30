import logging
import boto3
import uuid
from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.core.mail import send_mail
from django.utils.crypto import get_random_string

logger = logging.getLogger(__name__)


def upload_transfer_receipt_to_s3(file_obj, user_id: int, ext: str) -> str:
    """
    將轉帳截圖上傳至 AWS S3 並回傳公開圖片 URL。
    ext 預期為 'jpg' 或 'png'。
    """
    content_type_map = {
        "jpg": "image/jpeg",
        "png": "image/png",
    }
    clean_ext = ext.lower().lstrip(".")
    content_type = content_type_map.get(clean_ext, "application/octet-stream")

    object_key = f"transfer_receipts/user_{user_id}/{uuid.uuid4().hex}.{clean_ext}"

    s3_client = boto3.client(
        "s3",
        aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
        aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY,
        region_name=getattr(settings, "AWS_S3_REGION_NAME", "ap-east-2"),
    )

    if hasattr(file_obj, "seek"):
        file_obj.seek(0)

    s3_client.upload_fileobj(
        Fileobj=file_obj,
        Bucket=settings.AWS_STORAGE_BUCKET_NAME,
        Key=object_key,
        ExtraArgs={"ContentType": content_type},
    )
    # https://timmy-blog-bucket-taipei.s3.ap-east-2.amazonaws.com/transfer_receipts/user_1/29579d7f3f3e43fd8abd35bf736a6327.jpg
    return f"https://{settings.AWS_STORAGE_BUCKET_NAME}.s3.{settings.AWS_S3_REGION_NAME}.amazonaws.com/{object_key}"


def generate_community_promo_code() -> str:
    return get_random_string(
        length=6, allowed_chars="ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    )


def send_sns_otp_sms(phone_number: str, code: str) -> bool:
    """
    使用 AWS SNS 發送手機 OTP 驗證碼。
    :param phone_number: 台灣門號，格式預期為 '09xxxxxxxx'
    :param code: 6 位數驗證碼
    :return: bool 表示是否成功呼叫 AWS API
    """
    if phone_number.startswith("09") and len(phone_number) == 10:
        e164_number = f"+886{phone_number[1:]}"
    else:
        e164_number = phone_number

    message = f"【Timmy 部落格】您的驗證碼為：{code}，請在 10 分鐘內輸入。請勿將此驗證碼告訴任何人。"

    try:
        sns_client = boto3.client(
            "sns",
            aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
            aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY,
            region_name=getattr(settings, "AWS_S3_REGION_NAME", "ap-east-2"),
        )

        response = sns_client.publish(
            PhoneNumber=e164_number,
            Message=message,
            MessageAttributes={
                "AWS.SNS.SMS.SMSType": {
                    "DataType": "String",
                    "StringValue": "Transactional",
                }
            },
        )

        logger.info(
            f"SNS SMS sent to {e164_number} successfully. MessageId: {response.get('MessageId')}"
        )
        return True

    except (BotoCoreError, ClientError) as e:
        logger.error(f"Failed to send SNS SMS to {e164_number}. AWS Error: {str(e)}")
        return False


def send_otp_email(email_address: str, code: str) -> bool:
    """使用 Django 內建 SMTP 發送 Email OTP 驗證碼"""
    subject = "【Timmy 部落格】註冊驗證碼"
    message = (
        f"歡迎加入 Timmy 部落格！\n\n"
        f"您的 Email 驗證碼為：{code}\n\n"
        f"請在 10 分鐘內回到網站輸入此驗證碼。若您並未請求此驗證碼，請忽略這封信。"
    )
    try:
        send_mail(
            subject=subject,
            message=message,
            from_email="no-reply@timmycapital.com.tw",
            recipient_list=[email_address],
            fail_silently=False,
        )
        logger.info(f"OTP Email sent to {email_address} successfully.")
        return True
    except Exception as e:
        logger.error(f"Failed to send OTP Email to {email_address}. Error: {str(e)}")
        return False

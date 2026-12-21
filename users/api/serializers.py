import re
from django.db import transaction
from rest_framework import serializers
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from users.models import (
    UserInvoiceProfile,
    InvoiceType,
    SubscriptionPayment,
    SubscriptionPeriod,
)
from users.services import generate_community_promo_code
from datetime import datetime
from zoneinfo import ZoneInfo
from django.utils import timezone

User = get_user_model()

ALLOWED_EMAIL_DOMAINS = {
    "gmail.com",
    "hotmail.com",
    "yahoo.com.tw",
    "yahoo.com",
    "kimo.com",
}

USERNAME_REGEX = re.compile(
    r"^(?![\u3000\uff00-\uffef])[\x20-\x7e\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]{1,15}$"
)
COMMUNITY_NAME_REGEX = re.compile(
    r"^(?![\u3000\uff00-\uffef])[\x20-\x7e\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]{1,15}$"
)

TAIPEI_TZ = ZoneInfo("Asia/Taipei")
COMMUNITY_PROMO_DEADLINE = datetime(2027, 1, 1, 0, 0, 0, tzinfo=TAIPEI_TZ)

now_taipei = timezone.now().astimezone(TAIPEI_TZ)

if now_taipei < COMMUNITY_PROMO_DEADLINE:
    ALLOWED_AMOUNTS = {
        (True, SubscriptionPeriod.MONTHLY): 1000,
        (True, SubscriptionPeriod.TRIMONTHLY): 3000,
        (True, SubscriptionPeriod.YEARLY): 12000,
        (False, SubscriptionPeriod.MONTHLY): 299,
        (False, SubscriptionPeriod.TRIMONTHLY): 897,
        (False, SubscriptionPeriod.YEARLY): 3299,
    }
else:
    ALLOWED_AMOUNTS = {
        (True, SubscriptionPeriod.MONTHLY): 1199,
        (True, SubscriptionPeriod.TRIMONTHLY): 3597,
        (True, SubscriptionPeriod.YEARLY): 13999,
        (False, SubscriptionPeriod.MONTHLY): 299,
        (False, SubscriptionPeriod.TRIMONTHLY): 897,
        (False, SubscriptionPeriod.YEARLY): 3299,
    }


class UserRegistrationSerializer(serializers.ModelSerializer):
    """
    外部使用者的註冊 Serializer
    """

    password = serializers.CharField(
        write_only=True, min_length=8, style={"input_type": "password"}
    )
    phone_number = serializers.CharField(required=True)
    username = serializers.CharField(required=True)

    class Meta:
        model = User
        fields = ["email", "username", "phone_number", "password"]

    def validate_email(self, value):
        normalized = (value or "").strip().lower()
        parts = normalized.split("@")
        if len(parts) != 2 or not parts[0] or parts[1] not in ALLOWED_EMAIL_DOMAINS:
            raise serializers.ValidationError("目前僅開放指定信箱網域註冊。")

        if User.objects.filter(email=normalized).exists():
            raise serializers.ValidationError("此信箱已被註冊。")

        return normalized

    def validate_phone_number(self, value):
        cleaned = (value or "").strip()
        if not re.match(r"^09\d{8}$", cleaned):
            raise serializers.ValidationError(
                "手機門號格式錯誤，請輸入 09 開頭的 10 碼數字。"
            )

        if User.objects.filter(phone_number=cleaned).exists():
            raise serializers.ValidationError("此手機門號已被註冊。")

        return cleaned

    def create(self, validated_data):
        validated_data["password"] = make_password(validated_data["password"])
        validated_data["is_email_verified"] = False
        validated_data["is_phone_verified"] = False
        validated_data["is_subscriber"] = False

        return super().create(validated_data)


class OTPVerificationSerializer(serializers.Serializer):
    """
    用於接收與驗證 OTP 碼的 Serializer：
    - 一般帳號（未驗證信箱且非 Google OAuth）：同時需要 email_code 與 phone_code
    - Google OAuth 或已驗證信箱帳號：只需 phone_code（email_code 可省略）
    """

    email = serializers.EmailField(required=True)
    phone_number = serializers.CharField(required=True)

    email_code = serializers.CharField(
        max_length=6, min_length=6, required=False, allow_blank=True
    )
    phone_code = serializers.CharField(max_length=6, min_length=6, required=True)

    def validate(self, attrs):
        email = (attrs.get("email") or "").strip().lower()
        phone_number = (attrs.get("phone_number") or "").strip()
        email_code = (attrs.get("email_code") or "").strip()

        user = User.objects.filter(email=email).first()
        skip_email_otp = bool(user and (user.is_google_oauth or user.is_email_verified))

        if not skip_email_otp and not email_code:
            raise serializers.ValidationError({"email_code": "請輸入信箱驗證碼。"})

        attrs["email"] = email
        attrs["phone_number"] = phone_number
        attrs["email_code"] = email_code
        return attrs

class SubscriptionPaymentSerializer(serializers.ModelSerializer):
    remember_invoice = serializers.BooleanField(write_only=True, default=False)
    customer_community_name = serializers.CharField(
        write_only=True, required=False, allow_blank=True, max_length=15
    )

    class Meta:
        model = SubscriptionPayment
        fields = [
            "id",
            "account_last_5",
            "is_community",
            "customer_fullname",
            "customer_community_name",
            "subscription_period",
            "amount",
            "invoice_type",
            "invoice_buyer_name",
            "invoice_mobile_barcode",
            "invoice_company_name",
            "invoice_tax_id",
            "remember_invoice",
            "status",
            "created_at",
        ]
        read_only_fields = ["id", "status", "created_at"]

    def validate_customer_fullname(self, value):
        cleaned = value.strip() if isinstance(value, str) else ""
        if not cleaned:
            raise serializers.ValidationError("請輸入全名。")
        if len(cleaned) > 255:
            raise serializers.ValidationError("全名不可超過 255 個字元。")
        return cleaned

    def validate_customer_community_name(self, value):
        if value is None or value == "":
            return ""
        if not isinstance(value, str):
            raise serializers.ValidationError("社群名稱格式錯誤。")
        if not value.strip():
            raise serializers.ValidationError("選擇訂閱社群時必須填寫社群名稱。")
        if not COMMUNITY_NAME_REGEX.match(value):
            raise serializers.ValidationError(
                "社群名稱限 1～15 個字元，可含空白與特殊符號，但不可包含全形字元。"
            )
        return value

    def validate_account_last_5(self, value):
        cleaned = value.strip() if isinstance(value, str) else ""
        if not re.match(r"^\d{5}$", cleaned):
            raise serializers.ValidationError("請輸入正確的帳號後五碼 (5位數字)。")
        return cleaned

    def validate_subscription_period(self, value):
        if value not in (
            SubscriptionPeriod.MONTHLY,
            SubscriptionPeriod.TRIMONTHLY,
            SubscriptionPeriod.YEARLY,
        ):
            raise serializers.ValidationError(
                "訂閱週期僅支援一個月 (1)、三個月 (3) 或一年 (2)。"
            )
        return value

    def validate_invoice_type(self, value):
        if value not in (InvoiceType.B2C, InvoiceType.B2B):
            raise serializers.ValidationError("發票類型僅支援二聯式 (2) 或三聯式 (3)。")
        return value

    def validate_invoice_mobile_barcode(self, value):
        cleaned = value.strip().upper() if isinstance(value, str) else ""
        if cleaned and not re.match(r"^\/[0-9A-Z.+\-]{7}$", cleaned):
            raise serializers.ValidationError(
                "手機條碼載具格式錯誤 (應為 / 開頭加上 7 碼英數字)。"
            )
        return cleaned

    def validate_invoice_company_name(self, value):
        cleaned = value.strip() if isinstance(value, str) else ""
        if len(cleaned) > 100:
            raise serializers.ValidationError("公司抬頭不可超過 100 個字元。")
        return cleaned

    def validate_invoice_tax_id(self, value):
        cleaned = value.strip() if isinstance(value, str) else ""
        if cleaned and not re.match(r"^\d{8}$", cleaned):
            raise serializers.ValidationError("統一編號必須為 8 碼數字。")
        return cleaned

    def validate(self, data):
        if "invoice_buyer_name" in data:
            data["invoice_buyer_name"] = (data.get("invoice_buyer_name") or "").strip()

        is_community = bool(data.get("is_community", False))
        period = data.get("subscription_period", SubscriptionPeriod.MONTHLY)
        amount = data.get("amount")

        expected_amount = ALLOWED_AMOUNTS.get((is_community, period))
        if expected_amount is not None and amount is not None:
            if int(amount) != expected_amount:
                raise serializers.ValidationError(
                    {"amount": f"所選方案應繳金額為 NT$ {expected_amount}。"}
                )

        if is_community:
            comm_name = (data.get("customer_community_name") or "").strip()
            if not comm_name:
                raise serializers.ValidationError(
                    {"customer_community_name": "選擇訂閱社群時必須填寫社群名稱。"}
                )

        invoice_type = data.get("invoice_type", InvoiceType.B2C)
        if invoice_type == InvoiceType.B2B:
            if not (data.get("invoice_company_name") or "").strip():
                raise serializers.ValidationError(
                    {"invoice_company_name": "三聯式發票必須填寫公司抬頭。"}
                )

            tax_id = (data.get("invoice_tax_id") or "").strip()
            if not re.match(r"^\d{8}$", tax_id):
                raise serializers.ValidationError(
                    {"invoice_tax_id": "三聯式發票必須填寫 8 碼統一編號。"}
                )

        return data

    @transaction.atomic
    def create(self, validated_data):
        remember_invoice = validated_data.pop("remember_invoice", False)
        customer_community_name = validated_data.pop("customer_community_name", "")
        payment = super().create(validated_data)
        user = payment.user

        user_update_fields = []
        if (
            payment.invoice_buyer_name
            and payment.invoice_buyer_name != user.invoice_buyer_name
        ):
            user.invoice_buyer_name = payment.invoice_buyer_name
            user_update_fields.append("invoice_buyer_name")

        if remember_invoice:
            UserInvoiceProfile.objects.update_or_create(
                user=user,
                defaults={
                    "invoice_type": payment.invoice_type,
                    "buyer_name": payment.invoice_buyer_name
                    or user.invoice_buyer_name
                    or user.username,
                    "mobile_barcode": payment.invoice_mobile_barcode,
                    "company_name": payment.invoice_company_name,
                    "tax_id": payment.invoice_tax_id,
                },
            )

        if payment.is_community:
            code = generate_community_promo_code()
            while User.objects.filter(community_code=code).exists():
                code = generate_community_promo_code()
            user.community_code = code
            user.community_name = customer_community_name
            user_update_fields.extend(["community_code", "community_name"])

        if user_update_fields:
            user.save(update_fields=list(dict.fromkeys(user_update_fields)))

        return payment


class UserInvoiceProfileSerializer(serializers.ModelSerializer):
    class Meta:
        model = UserInvoiceProfile
        fields = [
            "invoice_type",
            "buyer_name",
            "mobile_barcode",
            "company_name",
            "tax_id",
        ]


class RequestPasswordResetOTPSerializer(serializers.Serializer):
    email = serializers.EmailField(required=True)


class VerifyPasswordResetOTPSerializer(serializers.Serializer):
    email = serializers.EmailField(required=True)
    code = serializers.CharField(min_length=6, max_length=6, required=True)


class ConfirmPasswordResetSerializer(serializers.Serializer):
    email = serializers.EmailField(required=True)
    code = serializers.CharField(min_length=6, max_length=6, required=True)
    new_password = serializers.CharField(min_length=8, write_only=True, required=True)
    confirm_password = serializers.CharField(
        min_length=8, write_only=True, required=True
    )

    def validate(self, attrs):
        if attrs["new_password"] != attrs["confirm_password"]:
            raise serializers.ValidationError(
                {"confirm_password": "兩次輸入的新密碼不一致。"}
            )
        return attrs


class ProfileUsernameUpdateSerializer(serializers.Serializer):
    username = serializers.CharField(required=True, allow_blank=False, max_length=15)

    def validate_username(self, value):
        if not isinstance(value, str) or not value:
            raise serializers.ValidationError("使用者名稱為必填，限 1～15 個字元。")
        if not USERNAME_REGEX.match(value):
            raise serializers.ValidationError(
                "使用者名稱限 1～15 個字元，可含半形空白與特殊符號，不可使用全形字元或 Emoji。"
            )
        return value


class ProfileBillingUpdateSerializer(serializers.Serializer):
    """更新使用者地址與發票抬頭"""

    address = serializers.CharField(required=False, allow_blank=True, max_length=255)
    invoice_buyer_name = serializers.CharField(
        required=False, allow_blank=True, max_length=100
    )

    def validate_address(self, value):
        return (value or "").strip()

    def validate_invoice_buyer_name(self, value):
        cleaned = (value or "").strip()
        if len(cleaned) > 100:
            raise serializers.ValidationError("發票抬頭不可超過 100 個字元。")
        return cleaned

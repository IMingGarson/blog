from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from django.contrib.auth import authenticate, login, logout
from django.db import transaction
from django.utils.crypto import get_random_string
from django.utils import timezone
from rest_framework.parsers import MultiPartParser, FormParser
from users.models import User, VerificationCode, SubscriptionPayment, TransferReceipt
from .serializers import (
    UserRegistrationSerializer,
    OTPVerificationSerializer,
    UserInvoiceProfileSerializer,
    SubscriptionPaymentSerializer,
)
from users.services import (
    send_sns_otp_sms,
    send_otp_email,
    upload_to_s3,
)
from django.shortcuts import redirect
from rest_framework.permissions import IsAuthenticated
import os


# ==========================================
# Rate Limit
# ==========================================
class RegisterThrottle(AnonRateThrottle):
    """註冊頻率限制：防護惡意註冊攻擊"""

    rate = "1/m"

    def parse_rate(self, rate):
        return (1, 600)


class ReceiptUploadThrottle(AnonRateThrottle):
    """轉帳截圖上傳頻率限制：每小時最多 1 張"""

    rate = "1/h"

    def parse_rate(self, rate):
        return (1, 3600)


class OTPRequestThrottle(AnonRateThrottle):
    """OTP 請求頻率限制：防護簡訊/發信成本與洗錢風險"""

    rate = "1/m"

    def parse_rate(self, rate):
        return (2, 600)


# ==========================================
# 業務邏輯 API Views
# ==========================================
class RegisterAPIView(APIView):
    permission_classes = []
    throttle_classes = [RegisterThrottle]

    @transaction.atomic
    def post(self, request):
        serializer = UserRegistrationSerializer(data=request.data)
        if serializer.is_valid():
            _ = serializer.save()
            return Response(
                {"message": "註冊成功，請前往驗證信箱與手機門號。"},
                status=status.HTTP_201_CREATED,
            )
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class OTPTestAPIView(APIView):
    permission_classes = []

    def get(self, request):
        phone_number = "0938883215"
        phone_code = get_random_string(length=6, allowed_chars="0123456789")
        sms_sent = send_sns_otp_sms(phone_number=phone_number, code=phone_code)

        return Response(
            {"message": f"驗證碼已成功發送至您的信箱與手機: RES {sms_sent}"},
            status=status.HTTP_200_OK,
        )


class RequestOTPAPIView(APIView):
    """請求發送 OTP (同時發送 Email 與 Phone 驗證碼)"""

    permission_classes = []
    throttle_classes = [OTPRequestThrottle]

    @transaction.atomic
    def post(self, request):
        email = request.data.get("email")
        phone_number = request.data.get("phone_number")

        if not email or not phone_number:
            return Response(
                {"error": "必須同時提供信箱與手機門號"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = User.objects.filter(email=email, phone_number=phone_number).first()
        if not user:
            return Response(
                {"error": "找不到符合此信箱與手機的帳號資料"},
                status=status.HTTP_404_NOT_FOUND,
            )

        if user.is_email_verified and user.is_phone_verified:
            return Response(
                {"error": "此帳號已經完成雙重驗證，無需再次發送。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # 產生兩組 6 位數驗證碼
        email_code = get_random_string(length=6, allowed_chars="0123456789")
        phone_code = get_random_string(length=6, allowed_chars="0123456789")

        # 寫入資料庫
        if not user.is_email_verified:
            VerificationCode.objects.create(
                user=user, target_type="EMAIL", code=email_code
            )
        if not user.is_phone_verified:
            VerificationCode.objects.create(
                user=user, target_type="PHONE", code=phone_code
            )

        # ==========================================
        # 呼叫 Service 寄發真實的信件與簡訊
        # ==========================================
        email_sent = False
        sms_sent = False

        if not user.is_email_verified:
            email_sent = send_otp_email(email_address=email, code=email_code)

        if not user.is_phone_verified:
            sms_sent = send_sns_otp_sms(phone_number=phone_number, code=phone_code)

        # 防呆檢查：如果第三方服務異常，告知使用者
        if not email_sent or not sms_sent:
            return Response(
                {"error": "驗證碼發送部分失敗，請稍後再試或聯繫客服。"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response(
            {"message": "驗證碼已成功發送至您的信箱與手機"}, status=status.HTTP_200_OK
        )


class VerifyOTPAPIView(APIView):
    """合併驗證 OTP (一次驗證兩組)"""

    permission_classes = []

    @transaction.atomic
    def post(self, request):
        serializer = OTPVerificationSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        data = serializer.validated_data
        user = User.objects.filter(
            email=data["email"], phone_number=data["phone_number"]
        ).first()

        if not user:
            return Response(
                {"error": "驗證失敗，帳號資料不符"}, status=status.HTTP_404_NOT_FOUND
            )

        now = timezone.now()
        email_record = (
            VerificationCode.objects.filter(
                user=user,
                target_type="EMAIL",
                code=data["email_code"],
                expires_at__gte=now,
            )
            .order_by("-created_at")
            .first()
        )

        phone_record = (
            VerificationCode.objects.filter(
                user=user,
                target_type="PHONE",
                code=data["phone_code"],
                expires_at__gte=now,
            )
            .order_by("-created_at")
            .first()
        )

        if not email_record or not phone_record:
            return Response(
                {"error": "驗證碼錯誤或已過期，請重新請求"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # 雙重驗證皆通過，更新狀態
        user.is_email_verified = True
        user.is_phone_verified = True
        user.save(update_fields=["is_email_verified", "is_phone_verified"])

        # 資安：提早作廢這兩筆驗證碼 (防重放攻擊)
        email_record.expires_at = now
        phone_record.expires_at = now
        VerificationCode.objects.bulk_update(
            [email_record, phone_record], ["expires_at"]
        )

        return Response(
            {"message": "雙重驗證成功！您現在可以登入了。"}, status=status.HTTP_200_OK
        )


class ExternalLoginAPIView(APIView):
    """C端使用者登入"""

    permission_classes = []

    def post(self, request):
        email = request.data.get("email")
        password = request.data.get("password")

        user = authenticate(request, email=email, password=password)

        if user is not None:
            if not (user.is_email_verified and user.is_phone_verified):
                return Response(
                    {"error": "請先完成雙重驗證才能登入。"},
                    status=status.HTTP_403_FORBIDDEN,
                )

            if (
                user.is_subscriber
                and user.subscription_end_date
                and user.subscription_end_date < timezone.now()
            ):
                user.is_subscriber = False
                user.save(update_fields=["is_subscriber"])

            login(request, user)
            return Response(
                {
                    "message": "登入成功",
                    "username": user.username,
                    "is_subscriber": user.has_active_subscription(),
                },
                status=status.HTTP_200_OK,
            )

        return Response(
            {"error": "信箱或密碼錯誤"}, status=status.HTTP_401_UNAUTHORIZED
        )


class ExternalLogoutAPIView(APIView):
    """C端使用者登出"""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        is_internal = bool(request.user.is_staff or request.user.is_superuser)

        logout(request)

        if is_internal:
            return redirect("/internal/login")

        return redirect("/")


class InvoiceProfileAPIView(APIView):
    """取得使用者預設發票設定 (供前端結帳頁自動帶入)"""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        profile = getattr(request.user, "invoice_profile", None)
        if profile:
            serializer = UserInvoiceProfileSerializer(profile)
            return Response(serializer.data, status=status.HTTP_200_OK)

        return Response({}, status=status.HTTP_200_OK)


class SubscriptionPaymentAPIView(APIView):
    """提交手動轉帳與發票資料"""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        has_pending = SubscriptionPayment.objects.filter(
            user=request.user, status=SubscriptionPayment.Status.PENDING
        ).exists()

        if has_pending:
            return Response(
                {"error": "您目前已經有一筆待審核的訂閱紀錄，請等候管理員確認。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = SubscriptionPaymentSerializer(data=request.data)
        if serializer.is_valid():
            payment = serializer.save(user=request.user)
            community_code = (
                payment.user.community_code if payment.is_community else None
            )
            message = (
                "訂閱申請已提交，請持您的專屬號碼私訊 IG 粉專，並等候管理員審核。"
                if community_code
                else "訂閱申請已提交，請等候管理員審核。"
            )
            return Response(
                {
                    "message": message,
                    "community_code": community_code,
                },
                status=status.HTTP_201_CREATED,
            )
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class UploadTransferReceiptAPIView(APIView):
    """使用者上傳轉帳截圖（僅限 jpg / png，每小時 1 張）"""

    permission_classes = [IsAuthenticated]
    throttle_classes = [ReceiptUploadThrottle]
    parser_classes = [MultiPartParser, FormParser]

    ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png"}
    ALLOWED_CONTENT_TYPES = {"image/jpeg", "image/png"}
    MAX_FILE_SIZE = 5 * 1024 * 1024  # 5MB

    @transaction.atomic
    def post(self, request):
        uploaded_file = request.FILES.get("file") or request.FILES.get("image")
        if not uploaded_file:
            return Response(
                {"error": "請選擇要上傳的轉帳截圖（jpg 或 png）。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if uploaded_file.size > self.MAX_FILE_SIZE:
            return Response(
                {"error": "圖片大小不得超過 5MB。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            ext = os.path.splitext(uploaded_file.name or "")[1].lower()
            content_type = (uploaded_file.content_type or "").lower()

            if (
                ext not in self.ALLOWED_EXTENSIONS
                or content_type not in self.ALLOWED_CONTENT_TYPES
            ):
                return Response(
                    {"error": "僅支援 JPG 或 PNG 格式的圖片。"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            normalized_ext = "png" if ext == ".png" else "jpg"

            image_url = upload_to_s3(
                file_obj=uploaded_file,
                user_id=request.user.id,
                ext=normalized_ext,
                target_folder="transfer_receipts",
            )

            receipt = TransferReceipt.objects.create(
                user=request.user,
                image_url=image_url,
            )

            return Response(
                {
                    "message": "轉帳資訊上傳成功。",
                    "id": receipt.id,
                    "image_url": receipt.image_url,
                    "created_at": receipt.created_at,
                },
                status=status.HTTP_201_CREATED,
            )

        except Exception as exc:
            return Response(
                {"error": f"上傳至 S3 失敗：{str(exc)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

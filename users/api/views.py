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
    ConfirmPasswordResetSerializer,
    VerifyPasswordResetOTPSerializer,
    RequestPasswordResetOTPSerializer,
    ProfileUsernameUpdateSerializer,
    ProfileBillingUpdateSerializer,
)
from users.services import (
    send_sns_otp_sms,
    send_otp_email,
    upload_to_s3,
)
from django.shortcuts import redirect
from rest_framework.permissions import IsAuthenticated
import os, re
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token
from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
import logging

logger = logging.getLogger(__name__)


# ==========================================
# Rate Limit
# ==========================================
class RegisterThrottle(AnonRateThrottle):
    """註冊頻率限制：防護惡意註冊攻擊"""

    rate = "1/m"

    def parse_rate(self, rate):
        return (1, 60)


class ReceiptUploadThrottle(AnonRateThrottle):
    """轉帳截圖上傳頻率限制：每小時最多 1 張"""

    rate = "1/h"

    def parse_rate(self, rate):
        return (1, 3600)


class OTPRequestThrottle(AnonRateThrottle):
    """OTP 請求頻率限制：防護簡訊/發信成本與洗錢風險"""

    rate = "1/m"

    def parse_rate(self, rate):
        return (2, 60)


class GoogleOAuthLoginAPIView(APIView):
    """使用 Google OAuth 2.0 (id_token) 登入/註冊，Email 視為已驗證，後續仍需完成手機驗證"""

    permission_classes = []

    @transaction.atomic
    def post(self, request):
        token = request.data.get("id_token") or request.data.get("credential")
        if not token:
            return Response(
                {"error": "缺少資料"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not settings.GOOGLE_OAUTH_CLIENT_ID:
            return Response(
                {"error": "伺服器尚未設定資料"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        try:
            idinfo = id_token.verify_oauth2_token(
                token,
                google_requests.Request(),
                settings.GOOGLE_OAUTH_CLIENT_ID,
            )
        except ValueError:
            return Response(
                {"error": "無效或已過期的憑證"},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        email = (idinfo.get("email") or "").strip().lower()
        email_verified = bool(idinfo.get("email_verified", False))
        username = (idinfo.get("name") or "").strip()

        if not email or not email_verified or not username:
            return Response(
                {"error": "Google 帳號信箱資料有誤，請重新嘗試。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = User.objects.filter(email=email).first()
        created = False

        if user is None:
            user = User.objects.create_user(
                username=username,
                email=email,
                password=None,
                is_email_verified=True,
                is_google_oauth=True,
            )
            created = True
        else:
            update_fields = []
            if not user.is_email_verified:
                user.is_email_verified = True
                update_fields.append("is_email_verified")
            if not user.is_google_oauth:
                user.is_google_oauth = True
                update_fields.append("is_google_oauth")
            if update_fields:
                user.save(update_fields=update_fields)

        if not user.is_phone_verified:
            return Response(
                {
                    "message": "Google 帳號驗證成功，請完成手機門號驗證。",
                    "is_new_user": created,
                    "email": user.email,
                    "username": user.username,
                    "is_email_verified": user.is_email_verified,
                    "is_phone_verified": user.is_phone_verified,
                    "phone_number": user.phone_number,
                    "requires_phone_verification": True,
                },
                status=status.HTTP_200_OK,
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
                "email": user.email,
                "is_subscriber": user.has_active_subscription(),
                "requires_phone_verification": False,
            },
            status=status.HTTP_200_OK,
        )


class RegisterAPIView(APIView):
    permission_classes = []

    @transaction.atomic
    def post(self, request):
        serializer = UserRegistrationSerializer(data=request.data)
        if serializer.is_valid():
            user = serializer.save()
            logger.info(
                "Register 201: email=%s phone=%s user_id=%s",
                user.email,
                user.phone_number,
                user.pk,
            )
            return Response(
                {"message": "註冊成功，請前往驗證信箱與手機門號。"},
                status=status.HTTP_201_CREATED,
            )

        logger.warning(
            "Register 400: email=%s phone=%s errors=%s",
            request.data.get("email"),
            request.data.get("phone_number"),
            serializer.errors,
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
    """
    請求發送 OTP：
    - 若為 Google OAuth 帳號 (is_google_oauth=True)：
      略過 Email 驗證碼，僅針對尚未驗證的手機發送簡訊驗證碼；
      若尚無 phone_number，則綁定傳入的手機門號。
    - 一般帳號 (is_google_oauth=False)：
      維持原本依 email + phone_number 查詢並發送驗證碼。
    """

    permission_classes = []

    @transaction.atomic
    def post(self, request):
        email = (request.data.get("email") or "").strip().lower()
        phone_number = (request.data.get("phone_number") or "").strip()

        if not email or not phone_number:
            logger.warning(
                "RequestOTP 400 missing fields: email=%s phone=%s",
                email,
                phone_number,
            )
            return Response(
                {"error": "必須同時提供信箱與手機門號"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not re.match(r"^09\d{8}$", phone_number):
            logger.warning(
                "RequestOTP 400 invalid phone: email=%s phone=%s",
                email,
                phone_number,
            )
            return Response(
                {"error": "手機門號格式錯誤，請輸入 09 開頭的 10 碼數字。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = User.objects.filter(email=email).first()
        if not user:
            logger.warning(
                "RequestOTP 404 user not found: email=%s phone=%s",
                email,
                phone_number,
            )
            return Response(
                {"error": "信箱有誤"},
                status=status.HTTP_404_NOT_FOUND,
            )

        if user.phone_number != phone_number:
            logger.warning(
                "RequestOTP 404 phone mismatch: email=%s input_phone=%s db_phone=%s",
                email,
                phone_number,
                user.phone_number,
            )
            return Response(
                {"error": "手機號碼有誤。"},
                status=status.HTTP_404_NOT_FOUND,
            )

        skip_email_otp = user.is_google_oauth or user.is_email_verified
        email_sent = True
        sms_sent = True

        if not skip_email_otp:
            email_code = get_random_string(length=6, allowed_chars="0123456789")
            VerificationCode.objects.create(
                user=user, target_type="EMAIL", code=email_code
            )
            email_sent = send_otp_email(email_address=user.email, code=email_code)

        if not user.is_phone_verified:
            phone_code = get_random_string(length=6, allowed_chars="0123456789")
            VerificationCode.objects.create(
                user=user, target_type="PHONE", code=phone_code
            )
            sms_sent = send_sns_otp_sms(phone_number=phone_number, code=phone_code)

        if not email_sent or not sms_sent:
            logger.warning(
                "RequestOTP 500 verify code issue: email=%s phone_number=%s email_sent=%s sms_sent=%s",
                email,
                phone_number,
                str(email_sent),
                str(sms_sent),
            )
            return Response(
                {"error": "驗證碼發送部分失敗，請稍後再試或聯繫客服。"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        message = (
            "驗證碼已成功發送至您的手機"
            if skip_email_otp
            else "驗證碼已成功發送至您的信箱與手機"
        )
        return Response({"message": message}, status=status.HTTP_200_OK)


class VerifyOTPAPIView(APIView):
    """
    驗證 OTP 並在通過後直接建立登入 Session：
    - 若為 Google OAuth 帳號 (is_google_oauth=True) 或信箱已驗證：
      僅驗證 PHONE 驗證碼，並將 is_phone_verified 設為 True（is_email_verified 維持 True）。
    - 一般帳號：
      同時驗證 EMAIL 與 PHONE 驗證碼，通過後兩者皆設為 True。
    """

    permission_classes = []

    @transaction.atomic
    def post(self, request):
        serializer = OTPVerificationSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        data = serializer.validated_data
        email = data["email"]
        phone_number = data["phone_number"]

        user = User.objects.filter(email=email).first()
        if not user:
            return Response(
                {"error": "驗證失敗，帳號資料不符"},
                status=status.HTTP_404_NOT_FOUND,
            )

        # 非 Google OAuth 帳號需同時比對 phone_number
        if not user.is_google_oauth and user.phone_number != phone_number:
            return Response(
                {"error": "驗證失敗，帳號資料不符"},
                status=status.HTTP_404_NOT_FOUND,
            )

        update_fields = []
        # Google OAuth 帳號若尚未寫入 phone_number，比對通過後一併綁定
        if user.is_google_oauth and not user.phone_number:
            if (
                User.objects.exclude(pk=user.pk)
                .filter(phone_number=phone_number)
                .exists()
            ):
                return Response(
                    {"error": "此手機門號已被其他帳號綁定。"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            user.phone_number = phone_number
            update_fields.append("phone_number")
        elif user.phone_number and user.phone_number != phone_number:
            return Response(
                {"error": "驗證失敗，手機門號與帳號資料不符"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        now = timezone.now()
        skip_email_otp = bool(user.is_google_oauth or user.is_email_verified)
        records_to_expire = []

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

        if skip_email_otp:
            if not phone_record:
                return Response(
                    {"error": "手機驗證碼錯誤或已過期，請重新請求"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if not user.is_email_verified:
                user.is_email_verified = True
                update_fields.append("is_email_verified")
            if not user.is_phone_verified:
                user.is_phone_verified = True
                update_fields.append("is_phone_verified")

            records_to_expire.append(phone_record)
        else:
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

            if not email_record or not phone_record:
                return Response(
                    {"error": "驗證碼錯誤或已過期，請重新請求"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if not user.is_email_verified:
                user.is_email_verified = True
                update_fields.append("is_email_verified")
            if not user.is_phone_verified:
                user.is_phone_verified = True
                update_fields.append("is_phone_verified")

            records_to_expire.extend([email_record, phone_record])

        if (
            user.is_subscriber
            and user.subscription_end_date
            and user.subscription_end_date < now
        ):
            user.is_subscriber = False
            if "is_subscriber" not in update_fields:
                update_fields.append("is_subscriber")

        if update_fields:
            user.save(update_fields=update_fields)

        for rec in records_to_expire:
            rec.expires_at = now
        if records_to_expire:
            VerificationCode.objects.bulk_update(records_to_expire, ["expires_at"])

        login(request, user)

        return Response(
            {
                "message": "驗證成功！已為您登入。",
                "username": user.username,
                "email": user.email,
                "is_phone_verified": user.is_phone_verified,
                "is_subscriber": user.has_active_subscription(),
            },
            status=status.HTTP_200_OK,
        )


class ReverifyOTPAPIView(APIView):
    """
    重新驗證帳號：
    驗證 Email 與手機 OTP 碼後更新 is_email_verified 與 is_phone_verified，
    成功後不自動登入，由前端導回 /login 重新登入。
    """

    permission_classes = []

    @transaction.atomic
    def post(self, request):
        email = (request.data.get("email") or "").strip().lower()
        phone_number = (request.data.get("phone_number") or "").strip()
        email_code = (request.data.get("email_code") or "").strip()
        phone_code = (request.data.get("phone_code") or "").strip()

        # 1. 輸入資料檢查環節
        if not email:
            return Response(
                {"stage": "輸入資料環節", "error": "【輸入資料環節】請輸入 Email。"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not phone_number or not re.match(r"^09\d{8}$", phone_number):
            return Response(
                {
                    "stage": "輸入資料環節",
                    "error": "【輸入資料環節】手機門號格式錯誤，請輸入 09 開頭的 10 碼數字。",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not phone_code or not re.match(r"^\d{6}$", phone_code):
            return Response(
                {
                    "stage": "驗證碼輸入環節",
                    "error": "【驗證碼輸入環節】請輸入 6 碼手機驗證碼。",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # 2. 帳號查詢與比對環節
        user = User.objects.filter(email=email).first()
        if not user:
            return Response(
                {
                    "stage": "帳號查詢環節",
                    "error": "【帳號查詢環節】找不到此 Email 對應的帳號。",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        if user.is_email_verified and user.is_phone_verified:
            return Response(
                {
                    "stage": "驗證環節",
                    "error": "已驗證成功，請直接登入",
                },
                status=status.HTTP_200_OK,
            )

        if not user.is_google_oauth and user.phone_number != phone_number:
            return Response(
                {
                    "stage": "帳號比對環節",
                    "error": "【帳號比對環節】輸入的手機門號與該 Email 帳號資料不符。",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        skip_email_otp = bool(user.is_google_oauth or user.is_email_verified)
        if not skip_email_otp and not re.match(r"^\d{6}$", email_code):
            return Response(
                {
                    "stage": "驗證碼輸入環節",
                    "error": "【驗證碼輸入環節】請輸入 6 碼 Email 驗證碼。",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        now = timezone.now()
        records_to_expire = []

        # 3. Email 驗證碼比對環節
        email_record = None
        if not skip_email_otp:
            email_record = (
                VerificationCode.objects.filter(
                    user=user,
                    target_type="EMAIL",
                    code=email_code,
                    expires_at__gte=now,
                )
                .order_by("-created_at")
                .first()
            )
            if not email_record:
                return Response(
                    {
                        "stage": "Email 驗證碼比對環節",
                        "error": "【Email 驗證碼比對環節】Email 驗證碼錯誤或已過期，請重新發送。",
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            records_to_expire.append(email_record)

        # 4. 手機驗證碼比對環節
        phone_record = (
            VerificationCode.objects.filter(
                user=user,
                target_type="PHONE",
                code=phone_code,
                expires_at__gte=now,
            )
            .order_by("-created_at")
            .first()
        )
        if not phone_record:
            return Response(
                {
                    "stage": "手機驗證碼比對環節",
                    "error": "【手機驗證碼比對環節】手機簡訊驗證碼錯誤或已過期，請重新發送。",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        records_to_expire.append(phone_record)

        # 5. 帳號驗證狀態更新環節
        try:
            update_fields = []
            if user.is_google_oauth and not user.phone_number:
                user.phone_number = phone_number
                update_fields.append("phone_number")
            if not user.is_email_verified:
                user.is_email_verified = True
                update_fields.append("is_email_verified")
            if not user.is_phone_verified:
                user.is_phone_verified = True
                update_fields.append("is_phone_verified")

            if update_fields:
                user.save(update_fields=update_fields)

            for rec in records_to_expire:
                rec.expires_at = now
            VerificationCode.objects.bulk_update(records_to_expire, ["expires_at"])
        except Exception as exc:
            return Response(
                {
                    "stage": "資料庫更新環節",
                    "error": f"【資料庫更新環節】更新驗證狀態失敗：{str(exc)}",
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response(
            {
                "message": "帳號重新驗證完成（Email 與手機皆已驗證），請回到登入頁重新登入。",
                "is_email_verified": user.is_email_verified,
                "is_phone_verified": user.is_phone_verified,
            },
            status=status.HTTP_200_OK,
        )


class ExternalLoginAPIView(APIView):
    """C端使用者登入（帳密登入）"""

    permission_classes = []

    def post(self, request):
        email = (request.data.get("email") or "").strip().lower()
        password = request.data.get("password") or ""

        if not email or not password:
            return Response(
                {"error": "請輸入信箱與密碼"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        existing_user = User.objects.filter(email=email).first()
        if (
            existing_user
            and existing_user.is_google_oauth
            and not existing_user.has_usable_password()
        ):
            return Response(
                {
                    "error": "請直接使用 Google 登入。",
                    "use_google_oauth": True,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = authenticate(request, email=email, password=password)

        if user is not None:
            if not user.is_email_verified and not user.is_phone_verified:
                return Response(
                    {
                        "error": "請先完成信箱與手機驗證才能登入。",
                        "requires_email_verification": True,
                        "requires_phone_verification": True,
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )
            if not user.is_email_verified:
                return Response(
                    {
                        "error": "請先完成信箱驗證才能登入。",
                        "requires_email_verification": True,
                        "requires_phone_verification": False,
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )
            if not user.is_phone_verified:
                return Response(
                    {
                        "error": "請先完成手機門號驗證才能登入。",
                        "requires_email_verification": False,
                        "requires_phone_verification": True,
                    },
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
                    "email": user.email,
                    "is_phone_verified": user.is_phone_verified,
                    "is_subscriber": user.has_active_subscription(),
                },
                status=status.HTTP_200_OK,
            )

        return Response(
            {"error": "信箱或密碼錯誤"},
            status=status.HTTP_401_UNAUTHORIZED,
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
    """取得使用者預設發票與帳單設定 (供前端結帳頁自動帶入)"""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        profile = getattr(user, "invoice_profile", None)
        if profile:
            data = dict(UserInvoiceProfileSerializer(profile).data)
            data["address"] = user.address or ""
            if not data.get("buyer_name"):
                data["buyer_name"] = user.invoice_buyer_name or user.username or ""
            return Response(data, status=status.HTTP_200_OK)

        return Response(
            {
                "address": user.address or "",
                "buyer_name": user.invoice_buyer_name or user.username or "",
            },
            status=status.HTTP_200_OK,
        )


class ProfileBillingAPIView(APIView):
    """更新使用者的地址與發票抬頭"""

    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def patch(self, request):
        serializer = ProfileBillingUpdateSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        user = request.user
        update_fields = []

        if "address" in serializer.validated_data:
            user.address = serializer.validated_data["address"]
            update_fields.append("address")

        if "invoice_buyer_name" in serializer.validated_data:
            user.invoice_buyer_name = serializer.validated_data["invoice_buyer_name"]
            update_fields.append("invoice_buyer_name")

        if update_fields:
            user.save(update_fields=update_fields)

            profile = getattr(user, "invoice_profile", None)
            if profile and "invoice_buyer_name" in serializer.validated_data:
                profile.buyer_name = user.invoice_buyer_name
                profile.save(update_fields=["buyer_name"])

        return Response(
            {
                "message": "地址與發票抬頭已更新。",
                "address": user.address or "",
                "invoice_buyer_name": user.invoice_buyer_name or "",
            },
            status=status.HTTP_200_OK,
        )

    def post(self, request):
        return self.patch(request)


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
    # throttle_classes = [ReceiptUploadThrottle]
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


import urllib.parse
import requests


class GoogleOAuthStartAPIView(APIView):
    """導向 Google OAuth 2.0 授權頁（傳統 Redirect 流程）"""

    permission_classes = []

    def get(self, request):
        if (
            not settings.GOOGLE_OAUTH_CLIENT_ID
            or not settings.GOOGLE_OAUTH_CLIENT_SECRET
        ):
            return Response(
                {"error": "伺服器尚未設定 Google OAuth 憑證"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        state = get_random_string(32)
        request.session["google_oauth_state"] = state

        params = {
            "client_id": settings.GOOGLE_OAUTH_CLIENT_ID,
            "redirect_uri": settings.GOOGLE_OAUTH_REDIRECT_URI,
            "response_type": "code",
            "scope": "openid email profile",
            "state": state,
            "prompt": "select_account",
        }
        auth_url = (
            "https://accounts.google.com/o/oauth2/v2/auth?"
            + urllib.parse.urlencode(params)
        )
        return redirect(auth_url)


class GoogleOAuthCallbackAPIView(APIView):
    """Google OAuth 2.0 Callback URI：用 code 換 token、建立/更新使用者，並導向手機驗證或首頁"""

    permission_classes = []

    @transaction.atomic
    def get(self, request):
        if request.GET.get("error"):
            return redirect("/login?oauth_error=cancelled")

        code = request.GET.get("code")
        state = request.GET.get("state")
        expected_state = request.session.pop("google_oauth_state", None)

        if not code or not state or not expected_state or state != expected_state:
            return redirect("/login?oauth_error=invalid_state")

        try:
            token_res = requests.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "code": code,
                    "client_id": settings.GOOGLE_OAUTH_CLIENT_ID,
                    "client_secret": settings.GOOGLE_OAUTH_CLIENT_SECRET,
                    "redirect_uri": settings.GOOGLE_OAUTH_REDIRECT_URI,
                    "grant_type": "authorization_code",
                },
                timeout=10,
            )
            token_res.raise_for_status()
            token_data = token_res.json()

            raw_id_token = token_data.get("id_token")
            if not raw_id_token:
                return redirect("/login?oauth_error=missing_id_token")

            idinfo = id_token.verify_oauth2_token(
                raw_id_token,
                google_requests.Request(),
                settings.GOOGLE_OAUTH_CLIENT_ID,
            )
        except Exception:
            return redirect("/login?oauth_error=token_exchange_failed")

        email = (idinfo.get("email") or "").strip().lower()
        email_verified = bool(idinfo.get("email_verified", False))
        username = (idinfo.get("name") or "").strip() or email.split("@")[0]

        if not email or not email_verified:
            return redirect("/login?oauth_error=unverified_email")

        user = User.objects.filter(email=email).first()

        if user is None:
            user = User.objects.create_user(
                username=username,
                email=email,
                password=None,
                is_email_verified=True,
                is_google_oauth=True,
            )
        else:
            update_fields = []
            if not user.is_email_verified:
                user.is_email_verified = True
                update_fields.append("is_email_verified")
            if not user.is_google_oauth:
                user.is_google_oauth = True
                update_fields.append("is_google_oauth")
            if update_fields:
                user.save(update_fields=update_fields)

        if not user.is_phone_verified:
            request.session["pending_oauth_email"] = user.email
            request.session.modified = True
            query = urllib.parse.urlencode({"oauth_phone_verify": "1"})
            return redirect(f"/login?{query}")

        if (
            user.is_subscriber
            and user.subscription_end_date
            and user.subscription_end_date < timezone.now()
        ):
            user.is_subscriber = False
            user.save(update_fields=["is_subscriber"])

        request.session.pop("pending_oauth_email", None)
        login(request, user)
        return redirect("/")


class RequestPasswordResetOTPAPIView(APIView):
    """發送重設密碼 6 碼驗證碼（10 分鐘過期）；Google OAuth 帳號直接提示改用 Google 登入"""

    permission_classes = []
    # throttle_classes = [OTPRequestThrottle]

    @transaction.atomic
    def post(self, request):
        serializer = RequestPasswordResetOTPSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        email = serializer.validated_data["email"].strip().lower()
        user = User.objects.filter(email=email).first()
        if not user:
            return Response(
                {"error": "找不到此信箱的帳號資料。"},
                status=status.HTTP_404_NOT_FOUND,
            )

        if user.is_google_oauth and not user.has_usable_password():
            return Response(
                {
                    "error": "此帳號為 Google 登入帳號，請直接使用 Google 登入。",
                    "use_google_oauth": True,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        code = get_random_string(length=6, allowed_chars="0123456789")
        VerificationCode.objects.create(
            user=user,
            target_type="EMAIL",
            code=code,
        )

        sent = send_otp_email(email_address=user.email, code=code, t="RESET")
        if not sent:
            return Response(
                {"error": "驗證碼發送失敗，請稍後再試或聯繫客服。"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response(
            {"message": "重設密碼驗證碼已寄出，請於 10 分鐘內輸入。"},
            status=status.HTTP_200_OK,
        )


class VerifyPasswordResetOTPAPIView(APIView):
    """驗證重設密碼 6 碼驗證碼"""

    permission_classes = []

    def post(self, request):
        serializer = VerifyPasswordResetOTPSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        email = serializer.validated_data["email"].strip().lower()
        code = serializer.validated_data["code"].strip()

        user = User.objects.filter(email=email).first()
        if not user:
            return Response(
                {"error": "找不到此信箱的帳號資料。"},
                status=status.HTTP_404_NOT_FOUND,
            )

        if user.is_google_oauth and not user.has_usable_password():
            return Response(
                {
                    "error": "此帳號為 Google 登入帳號，請直接使用 Google 登入。",
                    "use_google_oauth": True,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        now = timezone.now()
        record = (
            VerificationCode.objects.filter(
                user=user,
                target_type="EMAIL",
                code=code,
                expires_at__gte=now,
            )
            .order_by("-created_at")
            .first()
        )

        if not record:
            return Response(
                {"error": "驗證碼錯誤或已過期，請重新請求。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(
            {"message": "驗證碼正確，請輸入新密碼。"},
            status=status.HTTP_200_OK,
        )


class ConfirmPasswordResetAPIView(APIView):
    """確認驗證碼並重設新密碼，完成後需回到登入頁重新登入"""

    permission_classes = []

    @transaction.atomic
    def post(self, request):
        serializer = ConfirmPasswordResetSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        email = serializer.validated_data["email"].strip().lower()
        code = serializer.validated_data["code"].strip()
        new_password = serializer.validated_data["new_password"]

        user = User.objects.filter(email=email).first()
        if not user:
            return Response(
                {"error": "找不到此信箱的帳號資料。"},
                status=status.HTTP_404_NOT_FOUND,
            )

        if user.is_google_oauth and not user.has_usable_password():
            return Response(
                {
                    "error": "此帳號為 Google 登入帳號，請直接使用 Google 登入。",
                    "use_google_oauth": True,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        now = timezone.now()
        record = (
            VerificationCode.objects.filter(
                user=user,
                target_type="EMAIL",
                code=code,
                expires_at__gte=now,
            )
            .order_by("-created_at")
            .first()
        )

        if not record:
            return Response(
                {"error": "驗證碼錯誤或已過期，請重新請求。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            validate_password(new_password, user=user)
        except DjangoValidationError as exc:
            return Response(
                {"error": "；".join(exc.messages)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user.set_password(new_password)
        user.save(update_fields=["password"])

        record.expires_at = now
        record.save(update_fields=["expires_at"])

        return Response(
            {"message": "密碼設定完成，請回到登入頁重新登入。"},
            status=status.HTTP_200_OK,
        )


class ProfileUsernameAPIView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def patch(self, request):
        serializer = ProfileUsernameUpdateSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        new_username = serializer.validated_data["username"]
        user = request.user
        user.username = new_username
        user.save(update_fields=["username"])

        return Response(
            {
                "message": "使用者名稱已更新。",
                "username": user.username,
            },
            status=status.HTTP_200_OK,
        )

    def post(self, request):
        return self.patch(request)

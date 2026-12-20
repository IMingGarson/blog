from django.urls import path
from users.views import (
    ExternalSignupView,
    ExternalLoginView,
    UserProfileView,
    ExternalDisclaimerView,
    ExternalResetPasswordView,
    ExternalReverifyOTPView,
)
from users.api.views import (
    RegisterAPIView,
    RequestOTPAPIView,
    VerifyOTPAPIView,
    ExternalLoginAPIView,
    ExternalLogoutAPIView,
    InvoiceProfileAPIView,
    SubscriptionPaymentAPIView,
    UploadTransferReceiptAPIView,
    GoogleOAuthLoginAPIView,
    GoogleOAuthStartAPIView,
    GoogleOAuthCallbackAPIView,
    RequestPasswordResetOTPAPIView,
    VerifyPasswordResetOTPAPIView,
    ConfirmPasswordResetAPIView,
    ReverifyOTPAPIView,
    ProfileUsernameAPIView,
    ProfileUsernameAPIView,
    ProfileBillingAPIView,
    # OTPTestAPIView,
)

app_name = "users"

urlpatterns = [
    path("signup", ExternalSignupView.as_view(), name="signup"),
    path("login", ExternalLoginView.as_view(), name="login"),
    path("profile", UserProfileView.as_view(), name="profile"),
    path("disclaimer", ExternalDisclaimerView.as_view(), name="disclaimer"),
    path("reset-password", ExternalResetPasswordView.as_view(), name="reset_password"),
    path("reverify-me", ExternalReverifyOTPView.as_view(), name="re_verify"),
    path("api/users/register", RegisterAPIView.as_view(), name="api_register"),
    path("api/users/request-otp", RequestOTPAPIView.as_view(), name="api_request_otp"),
    path("api/users/verify-otp", VerifyOTPAPIView.as_view(), name="api_verify_otp"),
    path("api/users/login", ExternalLoginAPIView.as_view(), name="api_login"),
    path("api/users/logout", ExternalLogoutAPIView.as_view(), name="api_logout"),
    path(
        "api/users/invoice-profile",
        InvoiceProfileAPIView.as_view(),
        name="api_invoice_profile",
    ),
    path(
        "api/users/payments",
        SubscriptionPaymentAPIView.as_view(),
        name="api_subscription_payment",
    ),
    path(
        "api/users/upload_transfer_record",
        UploadTransferReceiptAPIView.as_view(),
        name="user-upload-transfer-record",
    ),
    path(
        "api/users/google-login",
        GoogleOAuthLoginAPIView.as_view(),
        name="api-google-login",
    ),
    path(
        "api/users/google/login",
        GoogleOAuthStartAPIView.as_view(),
        name="api_google_oauth_start",
    ),
    path(
        "api/users/google/callback",
        GoogleOAuthCallbackAPIView.as_view(),
        name="api_google_oauth_callback",
    ),
    path(
        "api/users/request-password-reset-otp",
        RequestPasswordResetOTPAPIView.as_view(),
        name="api_request_password_reset_otp",
    ),
    path(
        "api/users/verify-password-reset-otp",
        VerifyPasswordResetOTPAPIView.as_view(),
        name="api_verify_password_reset_otp",
    ),
    path(
        "api/users/confirm-password-reset",
        ConfirmPasswordResetAPIView.as_view(),
        name="api_confirm_password_reset",
    ),
    path("api/users/reverify-otp", ReverifyOTPAPIView.as_view(), name="reverify_otp"),
    path(
        "api/users/profile/username",
        ProfileUsernameAPIView.as_view(),
        name="update_username",
    ),
    path(
        "api/users/profile/username",
        ProfileUsernameAPIView.as_view(),
        name="update_username",
    ),
    path(
        "api/users/profile/billing",
        ProfileBillingAPIView.as_view(),
        name="update_billing",
    ),
    # path("api/users/sms_test", OTPTestAPIView.as_view(), name="test-sms"),
]

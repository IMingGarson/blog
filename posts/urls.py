from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import (
    PostViewSet,
    ExternalPostListView,
    ExternalPostDetailView,
    AdminUserActionAPIView,
    InternalSendPaymentReminderAPIView,
    InternalClearPostCacheAPIView,
    InternalClearAllPostCacheAPIView,
    InternalImageUploadAPIView,
    InternalMediaListView,
    InternalChangePasswordAPIView,
    InternalPasswordResetPageView,
    InternalAdminUserPasswordResetPageView,
    InternalAdminSetUserPasswordAPIView,
    InternalPurchaseHistoryView,
    InternalPurchaseHistoryAPIView,
    InternalPaymentInvoiceSentAPIView,
    InternalUpdateUserSubscriptionAPIView,
)


app_name = "posts"

# ==========================================
# DRF Router (專供後台 Internal API 使用)
# ==========================================
router = DefaultRouter(trailing_slash=False)
router.register(r"posts", PostViewSet, basename="post")

urlpatterns = [
    # ------------------------------------------
    # External API / HTML
    # ------------------------------------------
    # 網站 Home Page
    path("", ExternalPostListView.as_view(), name="post_list"),
    # 單篇文章閱讀頁
    path("post/<int:pk>", ExternalPostDetailView.as_view(), name="post_detail"),
    # ------------------------------------------
    # Internal API
    # ------------------------------------------
    path(
        "api/internal/users/<int:pk>/subscription",
        InternalUpdateUserSubscriptionAPIView.as_view(),
        name="user_subscription_update",
    ),
    # 使用者操作
    path(
        "api/internal/users/<int:pk>/<str:action>",
        AdminUserActionAPIView.as_view(),
        name="user_action",
    ),
    path(
        "api/internal/send_reminder_email",
        InternalSendPaymentReminderAPIView.as_view(),
        name="send-reminder-email",
    ),
    path(
        "api/internal/posts/<int:pk>/clear_cache",
        InternalClearPostCacheAPIView.as_view(),
        name="post-clear-cache",
    ),
    path(
        "api/internal/posts/clear_all_cache",
        InternalClearAllPostCacheAPIView.as_view(),
        name="post-clear-all-cache",
    ),
    path(
        "api/internal/media/upload",
        InternalImageUploadAPIView.as_view(),
        name="media-upload",
    ),
    path(
        "internal/media",
        InternalMediaListView.as_view(),
        name="internal_media_list",
    ),
    path(
        "api/internal/change-password",
        InternalChangePasswordAPIView.as_view(),
        name="internal_change_password",
    ),
    path(
        "internal/password-reset",
        InternalPasswordResetPageView.as_view(),
        name="internal_password_reset",
    ),
    path(
        "internal/account-password-reset",
        InternalAdminUserPasswordResetPageView.as_view(),
        name="internal_account_password_reset",
    ),
    path(
        "api/internal/admin/reset-user-password",
        InternalAdminSetUserPasswordAPIView.as_view(),
        name="internal_admin_reset_user_password",
    ),
    path(
        "internal/purchase-history",
        InternalPurchaseHistoryView.as_view(),
        name="internal_purchase_history",
    ),
    path(
        "api/internal/purchase-history",
        InternalPurchaseHistoryAPIView.as_view(),
        name="api_internal_purchase_history",
    ),
    path(
        "api/internal/payments/<int:pk>/invoice-sent",
        InternalPaymentInvoiceSentAPIView.as_view(),
        name="api_internal_payment_invoice_sent",
    ),
    path("api/internal/", include(router.urls)),
]

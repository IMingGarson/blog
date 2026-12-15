from django.db import transaction
from rest_framework import viewsets, permissions
from posts.models import Post, S3URL
from users.models import User, SubscriptionPayment, SubscriptionPeriod, TransferReceipt
from .serializers import PostSerializer
from rest_framework import status
from django.db.models import (
    Case,
    Exists,
    IntegerField,
    OuterRef,
    Prefetch,
    Q,
    Value,
    When,
    Max,
)
from django.utils import timezone
from django.views.generic import TemplateView, ListView, DetailView
from django.contrib.auth.mixins import UserPassesTestMixin
from django.utils.decorators import method_decorator
from django.utils.html import strip_tags
from rest_framework.decorators import action
from rest_framework.response import Response
from django.shortcuts import get_object_or_404
from rest_framework.views import APIView
from django.views.decorators.cache import never_cache
from datetime import timedelta
from django.core.cache import cache
from types import SimpleNamespace
from django.core.mail import send_mail
from django.conf import settings
from rest_framework.parsers import MultiPartParser, FormParser
from users.services import upload_to_s3
import os
import hashlib
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError

POST_CACHE_TTL = 60 * 60 * 72
SUB_PERIOD_MAP = {
    SubscriptionPeriod.MONTHLY: 30,
    SubscriptionPeriod.TRIMONTHLY: 90,
    SubscriptionPeriod.YEARLY: 365,
}
VIEW_COOLDOWN_SECONDS = 600
POST_LIST_CACHE_KEY = "external:post_list:published"


def post_detail_cache_key(post_id: int) -> str:
    return f"external:post_detail:{post_id}"


def post_daily_view_cache_key(post_id: int, target_date=None) -> str:
    day = target_date or timezone.localdate()
    return f"{day.strftime('%Y%m%d')}:{post_id}"


def increment_post_view_count(post_id: int) -> int:
    key = post_daily_view_cache_key(post_id)
    cache.add(key, 0, timeout=60 * 60 * 48)
    try:
        return cache.incr(key)
    except ValueError:
        cache.set(key, 1, timeout=60 * 60 * 48)
        return 1


def get_today_cached_view_count(post_id: int) -> int:
    key = post_daily_view_cache_key(post_id)
    val = cache.get(key)
    return int(val) if val is not None else 0


def get_client_ip(request) -> str:
    xff = request.META.get("HTTP_X_FORWARDED_FOR")
    if xff:
        return xff.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "")


def build_visitor_key_part(request) -> str:
    if request.user.is_authenticated:
        return f"u:{request.user.id}"
    ip = get_client_ip(request)
    ua = request.META.get("HTTP_USER_AGENT", "")
    raw = f"{ip}|{ua}"
    return "g:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def try_increment_post_view(
    request, post_id: int, cooldown_seconds: int = VIEW_COOLDOWN_SECONDS
) -> int:
    day_str = timezone.localdate().strftime("%Y%m%d")
    visitor_part = build_visitor_key_part(request)
    lock_key = f"view_lock:{day_str}:{post_id}:{visitor_part}"

    if cache.add(lock_key, 1, timeout=cooldown_seconds):
        return increment_post_view_count(post_id)

    return get_today_cached_view_count(post_id)


class AdminRequiredMixin(UserPassesTestMixin):
    """保護 HTML 頁面，未登入或非 Admin 一律導回登入頁"""

    login_url = "/internal/login"

    def test_func(self):
        return (
            self.request.user.is_authenticated
            and self.request.user.is_staff
            and self.request.user.is_active
        )


class InternalAPICRUDPermission(permissions.BasePermission):
    def has_permission(self, request, view):
        if not (request.user and request.user.is_staff and request.user.is_active):
            return False
        if request.method not in permissions.SAFE_METHODS:
            return request.user.is_superuser
        return True


class EditorJSContentMixin:
    def extract_text_from_editorjs(self, content_json):
        if not isinstance(content_json, dict) or "blocks" not in content_json:
            return ""

        text_parts = []
        for block in content_json["blocks"]:
            data = block.get("data", {})
            if block["type"] in ["paragraph", "header", "quote"]:
                text_parts.append(strip_tags(data.get("text", "")))
            elif block["type"] == "list":
                for item in data.get("items", []):
                    if isinstance(item, dict):
                        text_parts.append(strip_tags(item.get("content", "")))

        return " ".join(text_parts)

    def _build_post_namespace(self, data):
        pk_val = data.get("pk") if data.get("pk") is not None else data.get("id")
        seo = data.get("seo_data") or {}
        author = data.get("author") or {}
        return SimpleNamespace(
            id=pk_val,
            pk=pk_val,
            title=data.get("title", ""),
            content=data.get("content", ""),
            view_count=int(data.get("view_count", 0)),
            visibility=int(data.get("visibility", 0)),
            created_at=data.get("created_at"),
            updated_at=data.get("updated_at"),
            seo_data=SimpleNamespace(
                meta_title=seo.get("meta_title", ""),
                meta_description=seo.get("meta_description", ""),
                keywords=seo.get("keywords", ""),
                canonical_url=seo.get("canonical_url", ""),
            ),
            author=SimpleNamespace(
                id=author.get("id"),
                username=author.get("username", ""),
                email=author.get("email", ""),
            ),
        )

    def _extract_seo_dict(self, post):
        raw_seo = getattr(post, "seo_data", None) or {}
        if not isinstance(raw_seo, dict):
            raw_seo = {}
        return {
            "meta_title": raw_seo.get("meta_title", ""),
            "meta_description": raw_seo.get("meta_description", ""),
            "keywords": raw_seo.get("keywords", ""),
            "canonical_url": raw_seo.get("canonical_url", ""),
        }


class InternalDraftPreviewView(AdminRequiredMixin, TemplateView):
    """B端後台：純草稿預覽頁 (依賴前端 sessionStorage 傳遞資料)"""

    template_name = "internal/post_preview.html"


class InternalPostPreviewView(AdminRequiredMixin, DetailView):
    """B端後台：文章預覽頁 (無條件顯示完整內容，供所見即所得與 S3 圖片確認)"""

    model = Post
    template_name = "internal/post_preview.html"
    context_object_name = "post"

    def get_queryset(self):
        return Post.objects.all().select_related("author")


class InternalPostEditView(AdminRequiredMixin, DetailView):
    """B端後台：文章編輯頁 (僅限 Superuser 修改)"""

    model = Post
    template_name = "internal/post_edit.html"
    context_object_name = "post"

    def get_queryset(self):
        return Post.objects.filter(deleted_at__isnull=True)


class InternalDashboardView(AdminRequiredMixin, ListView):
    model = Post
    template_name = "internal/dashboard.html"
    context_object_name = "posts"
    paginate_by = 20

    def get_queryset(self):
        return Post.objects.all().select_related("author").order_by("-created_at")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user

        if not user.is_superuser and not getattr(user, "is_subscriber", False):
            for post in context["posts"]:
                if int(post.visibility) == 2:
                    post.content = "【系統提示：您無權限檢視此訂閱者專屬內容】"

        return context


class InternalUserListView(AdminRequiredMixin, ListView):
    """B端後台：會員管理列表"""

    model = User
    template_name = "internal/user_list.html"
    context_object_name = "users"
    paginate_by = 20

    def get_queryset(self):
        latest_payments = Prefetch(
            "subscription_payments",
            queryset=SubscriptionPayment.objects.order_by("-created_at"),
            to_attr="latest_payments",
        )
        receipts_prefetch = Prefetch(
            "transfer_receipts",
            queryset=TransferReceipt.objects.order_by("-created_at"),
            to_attr="receipts",
        )

        now = timezone.now()
        active_sub_q = Q(is_subscriber=True) & (
            Q(subscription_end_date__isnull=True) | Q(subscription_end_date__gte=now)
        )
        article_verified_q = Q(is_email_verified=True, is_phone_verified=True) | Q(
            is_google_oauth=True, is_phone_verified=True
        )

        # 最新一筆付款為 PENDING 的子查詢條件
        newest_payment_qs = SubscriptionPayment.objects.filter(
            user=OuterRef("pk")
        ).order_by("-created_at")
        has_pending_payment_q = Exists(
            newest_payment_qs.filter(status=SubscriptionPayment.Status.PENDING)
        )

        # 社群訂閱者：包含已生效社群訂閱者，以及尚未給權限（最新付款 PENDING）的社群訂閱者
        community_subscribers_q = (
            active_sub_q & Q(community_code__isnull=False) & ~Q(community_code="")
        ) | (
            ~Q(is_subscriber=True)
            & has_pending_payment_q
            & (
                Q(community_code__isnull=False) & ~Q(community_code="")
                | Exists(
                    newest_payment_qs.filter(
                        status=SubscriptionPayment.Status.PENDING,
                        is_community=True,
                    )
                )
            )
        )

        queryset = (
            User.objects.filter(is_superuser=False)
            .only(
                "id",
                "username",
                "email",
                "phone_number",
                "is_active",
                "is_subscriber",
                "subscription_end_date",
                "is_email_verified",
                "is_phone_verified",
                "is_google_oauth",
                "community_code",
                "community_name",
                "community_seq",
                "date_joined",
            )
            .prefetch_related(latest_payments, receipts_prefetch)
        )

        current_filter = self.request.GET.get("filter", "")
        only_ungranted = self.request.GET.get("ungranted") == "1"
        seq_sort = (self.request.GET.get("seq_sort") or "asc").lower()
        if seq_sort not in ("asc", "desc"):
            seq_sort = "asc"

        if current_filter == "article":
            queryset = (
                queryset.filter(article_verified_q)
                .exclude(
                    active_sub_q
                    & Q(community_code__isnull=False)
                    & ~Q(community_code="")
                )
                .order_by("-date_joined")
            )
        elif current_filter == "community":
            queryset = queryset.filter(community_subscribers_q)
            if only_ungranted:
                queryset = queryset.filter(
                    ~Q(is_subscriber=True) & has_pending_payment_q
                )

            # 有 community_seq 排在前面（group=0），尚未升級/無 seq 排在後面（group=1）
            queryset = queryset.annotate(
                seq_group=Case(
                    When(community_seq__isnull=False, then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField(),
                )
            )
            if seq_sort == "desc":
                queryset = queryset.order_by(
                    "seq_group", "-community_seq", "-date_joined"
                )
            else:
                queryset = queryset.order_by(
                    "seq_group", "community_seq", "-date_joined"
                )
        else:
            queryset = queryset.order_by("-date_joined")

        search_query = (self.request.GET.get("q") or "").strip()
        if search_query:
            queryset = queryset.filter(
                Q(email__icontains=search_query)
                | Q(phone_number__icontains=search_query)
                | Q(subscription_payments__customer_fullname__icontains=search_query)
            ).distinct()

        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["current_filter"] = self.request.GET.get("filter", "")
        context["search_query"] = (self.request.GET.get("q") or "").strip()

        now = timezone.now()
        page_users = context.get("users") or context.get("object_list") or []
        for u in page_users:
            u.formatted_community_name = f"【非社群會員】 {u.username}"
            u.remaining_days = None
            if u.is_subscriber:
                cleaned_community_name = (u.community_name or "").strip()
                u.formatted_community_name = (
                    f"【社群會員】 {u.community_seq}-{cleaned_community_name}"
                    if cleaned_community_name
                    else None
                )
                diff = u.subscription_end_date - now
                if diff.total_seconds() > 0:
                    total_seconds = int(diff.total_seconds())
                    u.remaining_days = (total_seconds + 86399) // 86400
                else:
                    u.remaining_days = -int(abs(diff.total_seconds()) // 86400)

        active_sub_q = Q(is_subscriber=True) & (
            Q(subscription_end_date__isnull=True) | Q(subscription_end_date__gte=now)
        )
        article_verified_q = Q(is_email_verified=True, is_phone_verified=True) | Q(
            is_google_oauth=True, is_phone_verified=True
        )
        community_subscribers_q = (
            active_sub_q & Q(community_code__isnull=False) & ~Q(community_code="")
        )

        base_qs = User.objects.filter(is_superuser=False)

        community_subscribers_count = base_qs.filter(community_subscribers_q).count()
        article_subscribers_count = (
            base_qs.filter(article_verified_q).exclude(community_subscribers_q).count()
        )
        total_subscribers_count = (
            article_subscribers_count + community_subscribers_count
        )

        context["total_subscribers_count"] = total_subscribers_count
        context["article_subscribers_count"] = article_subscribers_count
        context["community_subscribers_count"] = community_subscribers_count

        return context


class AdminUserActionAPIView(AdminRequiredMixin, APIView):
    """B端後台：處理會員升級、停權、復原的 API"""

    permission_classes = [InternalAPICRUDPermission]

    @transaction.atomic
    def post(self, request, pk, action):
        now = timezone.now()
        user = get_object_or_404(User, pk=pk)

        if action == "upgrade":
            pending_payment = user.subscription_payments.filter(
                status=SubscriptionPayment.Status.PENDING
            ).first()
            last_seq = (
                User.objects.select_for_update().aggregate(
                    max_seq=Max("community_seq")
                )["max_seq"]
                or 0
            )

            if pending_payment:
                period = pending_payment.subscription_period
                add_days = SUB_PERIOD_MAP.get(period, 1) + 1
                base_time = (
                    user.subscription_end_date
                    if user.subscription_end_date and user.subscription_end_date > now
                    else now
                )
                user.is_subscriber = True
                user.community_seq = (
                    last_seq + 1
                    if pending_payment.is_community and user.community_code
                    else None
                )
                user.subscription_end_date = base_time + timedelta(days=add_days)
                user.save(
                    update_fields=[
                        "is_subscriber",
                        "subscription_end_date",
                        "community_seq",
                    ]
                )

                pending_payment.status = SubscriptionPayment.Status.COMPLETED
                invoice_number = request.data.get("invoice_number", None)
                if invoice_number:
                    pending_payment.invoice_number = invoice_number
                pending_payment.save(update_fields=["status", "invoice_number"])

            # Send notification email to user
            end_date_str = (
                user.subscription_end_date.strftime("%Y-%m-%d")
                if user.subscription_end_date
                else ""
            )
            subject = "【Timmy 部落格】會員升級通知"
            community_number = last_seq + 1
            community_fullname = f"{community_number}-{user.username}"
            community_section = (
                f"【專屬社群加入方式】\n"
                f"您的專屬驗證碼為：{user.community_code}\n"
                f"請攜帶此驗證碼私訊 IG 粉專，我們將協助您加入會員專屬社群。\n\n"
                f"系統自動分派給您的順位為：{community_number}。\n當管理員邀請您加入群組後，請將您的使用者名稱改為：「{community_fullname}」方便管理員辨識\n\n"
                if pending_payment.is_community and user.community_code
                else "\n\n"
            )
            message = (
                f"歡迎加入 Timmy 部落格！\n\n"
                f"謝謝您的支持！您的訂閱申請已通過審核，現在您可以閱讀所有訂閱專屬文章。\n"
                f"・訂閱方案：{pending_payment.get_subscription_period_display()}\n"
                f"・訂閱有效期限至：{end_date_str}\n\n"
                f"{community_section}"
                f"立即前往閱讀：https://timmycapital.com.tw\n\n"
                f"粉專連結：\nhttps://www.instagram.com/timmyl_stock?knvt=MTZzNGd5cXVuOGc4bA==\n\n"
                f"若有任何問題，歡迎隨時回信與我們聯繫。\n\n"
                f"非常感謝您的支持\nTimmy 部落格管理團隊 敬上\n"
            )

            try:
                send_mail(
                    subject=subject,
                    message=message,
                    from_email="no-reply@timmycapital.com.tw",
                    recipient_list=[user.email],
                    fail_silently=False,
                )
            except Exception:
                pass

            return Response({"message": "開通權限成功"}, status=status.HTTP_200_OK)

        elif action == "suspend":
            user.is_active = False
            user.save(update_fields=["is_active"])
            return Response({"message": "停權成功"}, status=status.HTTP_200_OK)

        elif action == "restore":
            user.is_active = True
            user.save(update_fields=["is_active"])
            return Response({"message": "復原成功"}, status=status.HTTP_200_OK)

        return Response({"error": "無效的操作"}, status=status.HTTP_400_BAD_REQUEST)


class PostCreateView(AdminRequiredMixin, TemplateView):
    template_name = "internal/post_create.html"


class PostViewSet(viewsets.ModelViewSet):
    serializer_class = PostSerializer
    permission_classes = [InternalAPICRUDPermission]

    def get_queryset(self):
        return Post.objects.all().select_related("author")

    @transaction.atomic
    def perform_create(self, serializer):
        serializer.save(author=self.request.user)

    @transaction.atomic
    def perform_update(self, serializer):
        serializer.save()

    @transaction.atomic
    def perform_destroy(self, instance):
        instance.soft_delete()

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def restore(self, request, pk=None):
        post = self.get_object()
        post.deleted_at = None
        post.save(update_fields=["deleted_at"])
        return Response({"status": "restored"})


class InternalClearPostCacheAPIView(AdminRequiredMixin, APIView):
    """B端後台：清除單一文章快取"""

    permission_classes = [InternalAPICRUDPermission]

    def post(self, request, pk):
        post = get_object_or_404(Post, pk=pk)
        cache.delete(post_detail_cache_key(post.id))
        return Response(
            {"message": f"已清除文章「{post.title}」的快取。"},
            status=status.HTTP_200_OK,
        )


class InternalClearAllPostCacheAPIView(AdminRequiredMixin, APIView):
    """B端後台：清除全部文章列表快取"""

    permission_classes = [InternalAPICRUDPermission]

    def post(self, request):
        cache.delete(POST_LIST_CACHE_KEY)
        return Response(
            {"message": "已清除全部文章列表快取。"},
            status=status.HTTP_200_OK,
        )


class ExternalPostListView(EditorJSContentMixin, ListView):
    """C端前台首頁：文章列表 (SSR 渲染以利 SEO)"""

    model = Post
    template_name = "external/post_list.html"
    context_object_name = "posts"
    paginate_by = 10

    @method_decorator(never_cache)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def _with_today_views(self, items):
        result = []
        for item in items:
            merged = dict(item)
            post_id = int(merged["id"])
            merged["view_count"] = int(
                merged.get("view_count", 0)
            ) + get_today_cached_view_count(post_id)
            result.append(self._build_post_namespace(merged))
        return result

    def get_queryset(self):
        cached_posts = cache.get(POST_LIST_CACHE_KEY)

        if cached_posts is not None:
            return self._with_today_views(cached_posts)

        qs = (
            Post.objects.filter(is_published=True, deleted_at__isnull=True)
            .select_related("author")
            .order_by("-created_at")
        )

        serialized_posts = []
        for post in qs:
            raw_text = self.extract_text_from_editorjs(post.content)
            serialized_posts.append(
                {
                    "id": post.id,
                    "title": post.title,
                    "content": raw_text[:150] + "...",
                    "visibility": int(post.visibility),
                    "view_count": int(post.view_count),
                    "created_at": post.created_at,
                    "updated_at": post.updated_at,
                    "seo_data": self._extract_seo_dict(post),
                    "author": {
                        "id": post.author.id,
                        "username": getattr(post.author, "username", ""),
                        "email": getattr(post.author, "email", ""),
                    },
                }
            )

        cache.set(POST_LIST_CACHE_KEY, serialized_posts, timeout=POST_CACHE_TTL)

        return self._with_today_views(serialized_posts)


class ExternalPostDetailView(EditorJSContentMixin, DetailView):
    """C端前台：文章閱讀頁 (Server-side 截斷)"""

    model = Post
    template_name = "external/post_detail.html"
    context_object_name = "post"

    def get(self, request, *args, **kwargs):
        post_id = self.kwargs.get(self.pk_url_kwarg)
        if post_id and not (
            request.user.is_authenticated
            and (request.user.is_staff or request.user.is_superuser)
        ):
            try_increment_post_view(request, int(post_id))
        return super().get(request, *args, **kwargs)

    def get_object(self, queryset=None):
        post_id = self.kwargs.get(self.pk_url_kwarg)
        cache_key = post_detail_cache_key(post_id)
        cached_data = cache.get(cache_key)

        if cached_data is None:
            post = get_object_or_404(
                Post.objects.filter(
                    is_published=True, deleted_at__isnull=True
                ).select_related("author"),
                pk=post_id,
            )
            cached_data = {
                "id": post.id,
                "title": post.title,
                "content": post.content,
                "visibility": int(post.visibility),
                "view_count": int(post.view_count),
                "created_at": post.created_at,
                "updated_at": post.updated_at,
                "seo_data": self._extract_seo_dict(post),
                "author": {
                    "id": post.author.id,
                    "username": getattr(post.author, "username", ""),
                    "email": getattr(post.author, "email", ""),
                },
            }
            cache.set(cache_key, cached_data, timeout=POST_CACHE_TTL)

        merged_data = dict(cached_data)
        merged_data["view_count"] = int(
            cached_data.get("view_count", 0)
        ) + get_today_cached_view_count(int(post_id))
        return self._build_post_namespace(merged_data)

    def get_queryset(self):
        return Post.objects.filter(
            is_published=True, deleted_at__isnull=True
        ).select_related("author")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        post = self.object
        user = self.request.user

        has_access = True
        visibility = int(post.visibility)

        if user.is_authenticated and (user.is_staff or user.is_superuser):
            has_access = True
        else:
            # 僅限註冊會員 (REGISTERED)
            if visibility == 1:
                if not user.is_authenticated:
                    has_access = False

            # 僅限訂閱者 (SUBSCRIBER)
            elif visibility == 2:
                if (
                    not user.is_authenticated
                    or getattr(user, "is_subscriber", False) is False
                ):
                    has_access = False

        if not has_access:
            raw_text = self.extract_text_from_editorjs(post.content)
            context["teaser_content"] = raw_text[:150] + "..."
            post.content = ""

        context["has_access"] = has_access
        return context


class InternalSendPaymentReminderAPIView(AdminRequiredMixin, APIView):
    permission_classes = [InternalAPICRUDPermission]

    def post(self, request):
        user_id = request.data.get("user_id", None)
        if not user_id:
            return Response(
                {"error": "錯誤的User ID。"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        target_user = get_object_or_404(User, id=user_id, is_superuser=False)

        if not target_user.email:
            return Response(
                {"error": "此會員尚未設定 Email，無法寄送通知。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        latest_payment = (
            SubscriptionPayment.objects.filter(user=target_user)
            .order_by("-created_at")
            .first()
        )

        is_community = bool(
            target_user.community_code
            or (latest_payment and latest_payment.is_community)
        )
        period = (
            latest_payment.subscription_period
            if latest_payment and latest_payment.subscription_period
            else SubscriptionPeriod.MONTHLY
        )

        price_map = {
            (True, SubscriptionPeriod.MONTHLY): 1199,
            (True, SubscriptionPeriod.TRIMONTHLY): 3597,
            (True, SubscriptionPeriod.YEARLY): 13999,
            (False, SubscriptionPeriod.MONTHLY): 299,
            (False, SubscriptionPeriod.TRIMONTHLY): 897,
            (False, SubscriptionPeriod.YEARLY): 3299,
        }
        amount = (
            int(latest_payment.amount)
            if latest_payment and latest_payment.amount
            else price_map[(is_community, period)]
        )

        plan_name = "社群訂閱" if is_community else "文章訂閱"
        if period == SubscriptionPeriod.YEARLY:
            period_label = "一年"
        elif period == SubscriptionPeriod.TRIMONTHLY:
            period_label = "三個月"
        else:
            period_label = "一個月"

        fullname = (
            (latest_payment.customer_fullname if latest_payment else "")
            or getattr(target_user, "customer_fullname", "")
            or target_user.username
        )

        end_date_line = (
            f"・目前訂閱到期日：{target_user.subscription_end_date:%Y-%m-%d}"
            if target_user.subscription_end_date
            else ""
        )

        community_line = (
            f"・專屬社群驗證碼：{target_user.community_code}"
            if is_community and target_user.community_code
            else ""
        )

        subject = f"【Timmy 部落格】{plan_name}繳費提醒通知"
        message = (
            f"{fullname} 您好：\n\n"
            f"提醒您進行 Timmy 部落格 {plan_name}（{period_label}）轉帳繳費，款項確認後將為您續約權限。\n\n"
            f"【訂閱與匯款資訊】\n"
            f"・訂閱方案：{plan_name}（{period_label}）\n"
            f"・應轉帳金額：NT$ {amount:,}\n"
            f"{end_date_line}\n"
            f"{community_line}\n\n"
            f"・匯款銀行：中國信託商業銀行 (822)\n"
            f"・匯款戶名：踢思數位文創有限公司\n"
            f"・銀行帳號：370541000875\n\n"
            f"若您需繼續續約，請至帳號頁面填寫資訊後轉帳。\n"
            f"https://timmycapital.com.tw/profile\n\n"
            f"若有任何問題，請私訊 IG 粉專詢問。\n"
            f"粉專連結：\nhttps://www.instagram.com/timmyl_stock?knvt=MTZzNGd5cXVuOGc4bA==\n\n"
            f"Timmy 部落格管理團隊 敬上"
        )

        try:
            send_mail(
                subject=subject,
                message=message,
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[target_user.email],
                fail_silently=False,
            )
        except Exception as exc:
            return Response(
                {"error": f"寄信失敗：{str(exc)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response(
            {
                "message": f"已寄出通知繳費 Email 至 {target_user.email}。",
                "sent_at": timezone.now().isoformat(),
            },
            status=status.HTTP_200_OK,
        )


class InternalImageUploadAPIView(AdminRequiredMixin, APIView):
    """B端後台：上傳 PNG / JPG 圖片至 S3 並寫入 S3URL"""

    permission_classes = [InternalAPICRUDPermission]
    parser_classes = [MultiPartParser, FormParser]
    ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png"}
    ALLOWED_CONTENT_TYPES = {"image/jpeg", "image/png"}
    MAX_FILE_SIZE = 5 * 1024 * 1024  # 5MB

    @transaction.atomic
    def post(self, request):
        uploaded_file = request.FILES.get("file") or request.FILES.get("image")
        if not uploaded_file:
            return Response(
                {"error": "請選擇要上傳的圖片檔案（限 PNG / JPG）。"},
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
                target_folder="posts",
            )
            record = S3URL.objects.create(
                url=image_url,
                uploaded_by=request.user,
            )

            uploader_name = (
                getattr(record.uploaded_by, "email", None)
                or getattr(record.uploaded_by, "username", "")
                if record.uploaded_by
                else ""
            )

            return Response(
                {
                    "id": record.id,
                    "url": record.url,
                    "uploaded_by": uploader_name,
                    "created_at": record.created_at.isoformat(),
                },
                status=status.HTTP_201_CREATED,
            )
        except Exception as exc:
            return Response(
                {"error": f"上傳至 S3 失敗：{str(exc)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class InternalMediaListView(AdminRequiredMixin, ListView):
    """B端後台：圖片管理列表"""

    model = S3URL
    template_name = "internal/media_list.html"
    context_object_name = "images"
    paginate_by = 20

    def get_queryset(self):
        return S3URL.objects.select_related("uploaded_by").order_by("-created_at")


class InternalChangePasswordAPIView(AdminRequiredMixin, APIView):
    """B端後台：管理員直接輸入舊密碼與新密碼修改密碼（免 OTP 驗證）"""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        user = request.user
        if not (user.is_staff and user.is_active):
            return Response(
                {"error": "無後台操作權限。"},
                status=status.HTTP_403_FORBIDDEN,
            )

        current_password = request.data.get("current_password") or ""
        new_password = request.data.get("new_password") or ""
        confirm_password = request.data.get("confirm_password") or ""

        if not current_password or not new_password or not confirm_password:
            return Response(
                {"error": "請完整填寫目前密碼、新密碼與確認新密碼。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not user.check_password(current_password):
            return Response(
                {"error": "目前密碼輸入錯誤。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if new_password != confirm_password:
            return Response(
                {"error": "兩次輸入的新密碼不一致。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if current_password == new_password:
            return Response(
                {"error": "新密碼不可與目前密碼相同。"},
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
        update_session_auth_hash(request, user)

        return Response(
            {"message": "密碼修改成功。"},
            status=status.HTTP_200_OK,
        )


class InternalPasswordResetPageView(AdminRequiredMixin, TemplateView):
    """B端後台：修改密碼頁面（免 OTP 驗證，輸入目前密碼與新密碼即可修改）"""

    template_name = "internal/pass_reset.html"


class InternalAdminUserPasswordResetPageView(AdminRequiredMixin, TemplateView):
    """B端後台（Superuser 專屬）：指定會員 Email 直接重設密碼頁面"""

    template_name = "internal/reset_user_pass.html"

    def dispatch(self, request, *args, **kwargs):
        if not (request.user.is_authenticated and request.user.is_superuser):
            return Response(
                {"error": "僅限 Superuser 使用此功能。"},
                status=status.HTTP_403_FORBIDDEN,
            )
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["user_accounts"] = (
            User.objects.exclude(email="")
            .order_by("email")
            .values("id", "email", "username", "is_superuser", "is_staff")
        )
        return context


class InternalAdminSetUserPasswordAPIView(AdminRequiredMixin, APIView):
    """B端後台（Superuser 專屬）：依 Email 直接更新目標帳號密碼"""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        if not (request.user.is_authenticated and request.user.is_superuser):
            return Response(
                {"error": "僅限 Superuser 執行此操作。"},
                status=status.HTTP_403_FORBIDDEN,
            )

        target_email = (request.data.get("email") or "").strip().lower()
        new_password = request.data.get("new_password") or ""

        if not target_email:
            return Response(
                {"error": "請選擇或輸入目標帳號的 Email。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not new_password:
            return Response(
                {"error": "請輸入新密碼。"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        target_user = User.objects.filter(email__iexact=target_email).first()
        if not target_user:
            return Response(
                {"error": f"找不到 Email 為「{target_email}」的帳號。"},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            validate_password(new_password, user=target_user)
        except DjangoValidationError as exc:
            return Response(
                {"error": "；".join(exc.messages)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        target_user.set_password(new_password)
        target_user.save(update_fields=["password"])

        if target_user.pk == request.user.pk:
            update_session_auth_hash(request, request.user)

        return Response(
            {"message": f"已成功更新「{target_user.email}」的密碼。"},
            status=status.HTTP_200_OK,
        )

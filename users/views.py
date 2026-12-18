from django.views.generic import TemplateView
from django.contrib.auth.mixins import LoginRequiredMixin
from django.shortcuts import redirect
from .models import SubscriptionPayment
from django.conf import settings


class ExternalLoginRequiredMixin(LoginRequiredMixin):
    """
    外部頁面專用的權限驗證 Mixin
    如果未登入，強制導向外部的 /login，而不是後台的 /internal/login
    """

    login_url = "/login"


class ExternalDisclaimerView(TemplateView):
    template_name = "external/disclaimer.html"


class ExternalSignupView(TemplateView):
    """C端註冊頁面"""

    template_name = "external/signup.html"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            return redirect("/")
        return super().dispatch(request, *args, **kwargs)


class ExternalLoginView(TemplateView):
    template_name = "external/login.html"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            return redirect("/")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["google_oauth_client_id"] = settings.GOOGLE_OAUTH_CLIENT_ID
        context["pending_oauth_email"] = self.request.session.get(
            "pending_oauth_email", ""
        )
        return context


class UserProfileView(ExternalLoginRequiredMixin, TemplateView):
    """
    C端個人頁面 (管理訂閱內容)
    必須登入才能存取，未登入會被 Mixin 踢回 /login
    """

    template_name = "external/profile.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user

        pending_payment = (
            SubscriptionPayment.objects.filter(
                user=user,
                status=SubscriptionPayment.Status.PENDING,
            )
            .order_by("-created_at")
            .first()
        )

        latest_completed_payment = (
            SubscriptionPayment.objects.filter(
                user=user,
                status=SubscriptionPayment.Status.COMPLETED,
            )
            .order_by("-created_at")
            .first()
        )

        context["has_pending_payment"] = pending_payment is not None
        context["pending_payment"] = pending_payment
        context["latest_completed_payment"] = latest_completed_payment
        context["subscription_end_date"] = user.subscription_end_date

        if pending_payment is not None:
            context["pending_message"] = (
                "訂閱申請審核中，請持您的專屬號碼私訊 IG 粉專，並等候管理員確認款項與開立發票。"
                if user.community_code or pending_payment.is_community
                else "訂閱申請審核中，請等候管理員確認款項與開立發票，完成後將為您開通權限。"
            )

        return context


class ExternalResetPasswordView(TemplateView):
    template_name = "external/reset_pass.html"


class ExternalReverifyOTPView(TemplateView):
    template_name = "external/reverify_me.html"

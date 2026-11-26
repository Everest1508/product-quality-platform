from django.contrib import messages
from apps.core.pagination import paginate
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views import View

from apps.core.mixins import CompanyMemberRequiredMixin
from apps.dashboards.service import log_activity
from apps.feedback import service
from apps.feedback.forms import SurveyCreateForm, SurveyResponseForm
from apps.feedback.models import SentimentRecord, Survey, SurveyResponse
from apps.products.access import accessible_surveys


class SurveyListView(CompanyMemberRequiredMixin, View):
    def get(self, request):
        qs = accessible_surveys(request.user, request.company).select_related("product", "created_by")
        status = request.GET.get("status")
        survey_type = request.GET.get("type")
        search = request.GET.get("q", "").strip()
        sort = request.GET.get("sort", "-created")
        qs = service.sort_surveys(request, service.filter_surveys(request, qs))

        page = paginate(request, qs)

        if request.headers.get("HX-Request") == "true":
            return render(request, "feedback/partials/_survey_list_body.html", {
                "page": page,
            })

        return render(request, "feedback/survey_list.html", {
            "page": page,
            "current_status": status,
            "current_type": survey_type,
            "search": search,
            "current_sort": sort,
        })


class SurveyCreateView(CompanyMemberRequiredMixin, View):
    def get(self, request):
        form = SurveyCreateForm(company=request.company, user=request.user)
        return render(request, "feedback/survey_form.html", {"form": form, "editing": False})

    def post(self, request):
        form = SurveyCreateForm(request.POST, company=request.company, user=request.user)
        if form.is_valid():
            survey = service.create_survey(form, request.company, request.user)
            messages.success(request, f"Survey '{survey.name}' created.")
            return redirect("feedback:survey_detail", pk=survey.pk)
        return render(request, "feedback/survey_form.html", {"form": form, "editing": False})


def _survey(request, pk):
    return get_object_or_404(
        accessible_surveys(request.user, request.company).select_related("product", "created_by"), pk=pk)


class SurveyDetailView(CompanyMemberRequiredMixin, View):
    def get(self, request, pk):
        survey = _survey(request, pk)
        context = {"survey": survey, **service.results(survey)}
        if request.headers.get("HX-Request") == "true":
            return render(request, "feedback/partials/_survey_detail_content.html", context)
        return render(request, "feedback/survey_detail.html", context)


class SurveyToggleView(CompanyMemberRequiredMixin, View):
    def post(self, request, pk):
        survey = _survey(request, pk)
        following = {"draft": "active", "active": "closed"}
        service.set_status(survey, following.get(survey.status, "draft"), request.user)
        messages.success(request, f"Survey status changed to '{survey.get_status_display()}'.")
        return redirect("feedback:survey_detail", pk=survey.pk)


class SurveyDeleteView(CompanyMemberRequiredMixin, View):
    def post(self, request, pk):
        survey = _survey(request, pk)
        name = survey.name
        service.delete_survey(survey, request.user)
        messages.success(request, f"Survey '{name}' deleted.")
        return redirect("feedback:survey_list")


class PublicSurveyView(View):
    def get(self, request, pk):
        survey = get_object_or_404(
            Survey.objects.select_related("product"),
            pk=pk,
            status="active",
        )
        form = SurveyResponseForm(initial={"score": 5})
        return render(request, "feedback/survey/public_survey.html", {
            "survey": survey,
            "form": form,
            "score_range": survey.score_range(),
        })

    def post(self, request, pk):
        survey = get_object_or_404(Survey, pk=pk, status="active")
        form = SurveyResponseForm(request.POST)
        if form.is_valid() and form.cleaned_data["score"] not in survey.score_range():
            # The form allows 0-10; a 1-5 survey must not take a 10 and bend its average.
            form.add_error("score", "Choose one of the scores shown.")

        if form.is_valid():
            response = SurveyResponse.objects.create(
                survey=survey,
                company=survey.company,
                score=form.cleaned_data["score"],
                comment=form.cleaned_data.get("comment", ""),
                contact_name=form.cleaned_data.get("contact_name", ""),
                contact_email=form.cleaned_data.get("contact_email", ""),
            )
            log_activity(
                survey.company, "survey_response",
                f"Survey response received: {response.score}",
                description=f"Response to '{survey.name}'",
                target_content_type="survey_response",
                target_object_id=response.pk,
                metadata={"survey_id": survey.pk, "product_id": survey.product_id, "score": response.score},
            )
            return render(request, "feedback/survey/survey_thankyou.html", {
                "survey": survey,
            })

        return render(request, "feedback/survey/public_survey.html", {
            "survey": survey,
            "form": form,
            "score_range": survey.score_range(),
        })


class CustomerSuccessHubView(CompanyMemberRequiredMixin, View):
    def get(self, request):
        company = request.company
        totals = service.hub_totals(request.user, company)
        products, surveys, product_stats = totals["products"], totals["surveys"], totals["product_stats"]
        total_responses, avg_all = totals["total_responses"], totals["avg_all"]

        sentiment_records = SentimentRecord.objects.filter(
            company=company, product__in=products
        ).select_related("product").order_by("-recorded_at")
        active_surveys = surveys.filter(status="active")
        closed_surveys = surveys.filter(status="closed")

        sentiment_by_product = {}
        for product in products:
            records = sentiment_records.filter(product=product)
            if records.exists():
                sentiment_by_product[product.pk] = [
                    {"date": r.recorded_at.isoformat(), "score": float(r.score), "source": r.source}
                    for r in records[:30]
                ]

        if request.headers.get("HX-Request") == "true":
            return render(request, "feedback/partials/_cs_hub_content.html", {
                "products": products,
                "product_stats": product_stats,
                "active_surveys": active_surveys,
                "sentiment_by_product": sentiment_by_product,
                "total_responses": total_responses,
                "avg_all": avg_all,
            })

        return render(request, "feedback/cs_hub.html", {
            "products": products,
            "product_stats": product_stats,
            "active_surveys": active_surveys,
            "closed_surveys": closed_surveys,
            "sentiment_records": sentiment_records,
            "sentiment_by_product": sentiment_by_product,
            "total_responses": total_responses,
            "avg_all": avg_all,
        })

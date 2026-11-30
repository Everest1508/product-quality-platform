"""Survey rules and changes, shared by the HTML pages and the web API.

Which surveys a person may open comes from `apps.products.access.accessible_surveys`.
"""
from django.db.models import Avg, Count

from apps.core.ids import row_id
from apps.dashboards.service import log_activity
from apps.feedback.models import Survey, SurveyResponse
from apps.products.access import accessible_products

SORT_MAP = {
    "created": "created_at",
    "-created": "-created_at",
    "name": "name",
    "-name": "-name",
    "responses": "answers",
    "-responses": "-answers",
}


def filter_surveys(request, qs):
    product = request.GET.get("product")
    if product:  # junk must give nothing: filtering by None would list the rows that have no product
        qs = qs.filter(product_id=row_id(product)) if row_id(product) else qs.none()
    status = request.GET.get("status")
    if status:
        qs = qs.filter(status=status)
    survey_type = request.GET.get("type")
    if survey_type:
        qs = qs.filter(survey_type=survey_type)
    search = request.GET.get("q", "").strip()
    if search:
        qs = qs.filter(name__icontains=search)
    return qs


def sort_surveys(request, qs):
    order = SORT_MAP.get(request.GET.get("sort", "-created"), "-created_at")
    # `response_count` is a property on the model, so sorting needs its own count.
    return qs.annotate(answers=Count("responses")).order_by(order, "-pk")


def _log(survey, event, title, actor, description="", **extra):
    log_activity(survey.company, event, title, description=description, actor=actor, target_content_type="survey",
                 target_object_id=survey.pk, metadata={"product_id": survey.product_id, **extra})


def create_survey(form, company, actor):
    survey = form.save(commit=False)
    survey.company = company
    survey.created_by = actor
    survey.save()
    _log(survey, "survey_created", f"Survey '{survey.name}' created", actor)
    return survey


def set_status(survey, status, actor):
    survey.status = status
    survey.save(update_fields=["status", "updated_at"])
    _log(survey, "survey_toggled", f"Survey '{survey.name}' status changed", actor,
         description=survey.get_status_display(), status=survey.status)


def delete_survey(survey, actor):
    pk, name, company = survey.pk, survey.name, survey.company
    survey.delete()
    log_activity(company, "survey_deleted", f"Survey '{name}' deleted", actor=actor,
                 target_content_type="survey", target_object_id=pk)


def results(survey):
    """The figures on a survey's page."""
    counts = dict(survey.responses.values_list("score").annotate(n=Count("pk")).order_by())
    return {
        "responses": survey.responses.all()[:50],
        "avg_score": survey.compute_avg_score(),
        "nps_score": survey.compute_nps(),
        "response_count": survey.response_count,
        "response_distribution": {score: counts.get(score, 0) for score in survey.score_range()},
    }


def hub_totals(user, company):
    """Customer success: one row per product the person can open, and the totals across them."""
    products = accessible_products(user, company)
    surveys = Survey.objects.filter(company=company, product__in=products).select_related("product")
    visible = SurveyResponse.objects.filter(company=company, survey__product__in=products)
    average = visible.aggregate(avg=Avg("score"))["avg"]
    rows = []
    for product in products:
        answers = SurveyResponse.objects.filter(survey__product=product)
        avg = answers.aggregate(avg=Avg("score"))["avg"]
        rows.append({
            "product": product, "survey_count": surveys.filter(product=product).count(),
            "response_count": answers.count(), "avg_score": round(avg, 1) if avg else None,
        })
    return {
        "products": products, "surveys": surveys, "product_stats": rows,
        "total_responses": visible.count(), "avg_all": round(average, 1) if average else None,
    }

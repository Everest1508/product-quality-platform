from django.urls import path

from apps.accounts import views

app_name = "accounts"

# Only Server Operator's sign-in is left. The rest of the old website moved to the new app.
urlpatterns = [
    path("oauth/authorize/", views.OAuthAuthorizeView.as_view(), name="oauth_authorize"),
    path("oauth/token/", views.OAuthTokenView.as_view(), name="oauth_token"),
    path("oauth/me/", views.OAuthMeView.as_view(), name="oauth_me"),
]

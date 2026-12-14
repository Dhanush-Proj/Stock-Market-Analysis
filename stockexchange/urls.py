from django.urls import path
from . import views

urlpatterns = [
    path('', views.home, name='home'),
    path("dashboard/", views.dashboard, name="dashboard"),
    path("overview/", views.overview, name="overview"),
    path("login/", views.login_view, name="login"),
    path("signup/", views.signup_view, name="signup"),
    path("logout/", views.logout_view, name="logout"),
    path("profile/", views.profile_view, name="profile"),
    path("signals/", views.signals_view, name="signals"),
    path("signals/alerts/add/", views.create_price_alert, name="create_price_alert"),
    path("signals/alerts/<int:pk>/delete/", views.delete_price_alert, name="delete_price_alert"),
    path("trades/", views.trades_view, name="trades"),
    path("trades/add/", views.add_trade_view, name="add_trade"),
    path("compare/", views.compare_view, name="compare"),
    path("news/", views.news_view, name="news"),
    path("follow/", views.follow_company, name="follow_company"),
    path("follow/<int:pk>/update/", views.update_followed_company, name="update_followed_company"),
    path("follow/<int:pk>/remove/", views.unfollow_company, name="unfollow_company"),
    path("api/stock/", views.stock_api, name="stock_api"),
    path("api/search/", views.search_tickers, name="search_tickers"),
    path("api/overview/", views.overview_api, name="overview_api"),
    path("api/followed/", views.followed_api, name="followed_api"),
    path("api/follow/toggle/", views.follow_toggle_api, name="follow_toggle_api"),
    path("api/compare/", views.compare_api, name="compare_api"),
]

from django.contrib import admin
from .models import FollowedCompany, PriceAlert, TradeLog, UserProfile


@admin.register(FollowedCompany)
class FollowedCompanyAdmin(admin.ModelAdmin):
    list_display = ("user", "symbol", "company_name", "shares", "entry_price", "created_at")
    search_fields = ("user__username", "symbol", "company_name")


@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = ("user", "display_name", "default_ticker", "default_period", "refresh_interval_seconds", "updated_at")
    search_fields = ("user__username", "display_name", "default_ticker")


@admin.register(PriceAlert)
class PriceAlertAdmin(admin.ModelAdmin):
    list_display = ("user", "symbol", "condition", "target_price", "is_active", "triggered_at")
    search_fields = ("user__username", "symbol")


@admin.register(TradeLog)
class TradeLogAdmin(admin.ModelAdmin):
    list_display = ("user", "side", "symbol", "shares", "price", "executed_at")
    search_fields = ("user__username", "symbol", "company_name")
